"""ACP timeline patches. These observations do not attest prompt completion."""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from typing import Any

from ..runtime_records import (
    AcpCompactionChunk,
    AcpCompactionStatePatch,
    AcpRecordSource,
    NativeWorkRef,
)
from ._agy_acp_codec import activity_content_block
from .antigravity_redaction import AcpOutputRedactor, AcpTextFrame
from .events import (
    EVENT_BUFFER_BYTES,
    HarnessEvent,
    NativeFramePosition,
    event_payload_size,
)

COMPACTION_UPDATES = ("compaction_update", "compaction_summary_chunk")
_STREAM_LIMIT = 64
_PATCH_BYTES = EVENT_BUFFER_BYTES // _STREAM_LIMIT


def _identifier(update: dict[str, Any], mask: Callable[[str], str]) -> str | None:
    value = update.get("compactionId")
    if isinstance(value, str) and 0 < len(value) <= 1024 and value == mask(value):
        return value
    return None


def _gap_patch(event: HarnessEvent, identifier: str, *, during_resume: bool) -> HarnessEvent:
    # A non-text block marks the hole in place. A later replacement removes
    # it along with the old prefix, without inventing a native status.
    patch = AcpCompactionChunk(mode="append", compaction_id=identifier, during_resume=during_resume,
                               block={"type": "summary_gap", "name": "Part of this summary could not be collected."})
    return replace(event, type="native_compaction", content=None, raw=patch.model_dump())


class AcpCompactionGaps:
    """Retain bounded loss and interruption evidence until resume confirms the session."""

    def __init__(self) -> None:
        self.dropped: dict[tuple[str, str], HarnessEvent] = {}
        self.notices: dict[tuple[str, str], tuple[bool, HarnessEvent]] = {}
        # Sessions are limited to the root and admitted child index.
        self.unidentified: dict[str, HarnessEvent] = {}
        self.overflow: set[str] = set()
        self.unindexed_notices: dict[str, bool] = {}

    def record(self, update: dict[str, Any], source: AcpRecordSource, work: NativeWorkRef | None,
               position: NativeFramePosition, mask: Callable[[str], str]) -> None:
        session = source.session_id
        event = HarnessEvent(type="native_compaction", observation_source=source, observation_work=work,
                             frame_position=position)
        identifier = _identifier(update, mask)
        if update["sessionUpdate"] == "compaction_update" and "summary" not in update:
            status = update.get("status")
            if not isinstance(status, str) or not status:
                return
            interrupted = status in ("cancelled", "failed")
            if identifier is None or (len(self.notices) >= _STREAM_LIMIT and (session, identifier) not in self.notices):
                self.unindexed_notices[session] = interrupted or self.unindexed_notices.get(session, False)
                return
            # Retain identity even if the status itself exceeds the patch
            # budget. Dropped metadata cannot undo an observed interruption.
            key = session, identifier
            if key in self.notices:
                interrupted |= self.notices[key][0]
            if len(status) <= _PATCH_BYTES:
                patch = AcpCompactionStatePatch(mode="update", compaction_id=identifier,
                                                during_resume=True, status=mask(status))
                notice = replace(event, raw=patch.model_dump())
                if event_payload_size(notice) <= _PATCH_BYTES:
                    event = notice
            self.notices[key] = interrupted, event
            return
        if identifier is None:
            self.unidentified.setdefault(session, event)
        elif (session, identifier) not in self.dropped:
            if len(self.dropped) < _STREAM_LIMIT:
                self.dropped[session, identifier] = event
            else:
                self.overflow.add(session)
                self.unidentified.setdefault(session, event)


@dataclass
class _SummaryStream:
    # Only a valid replacement can restart a matcher after a gap.
    matcher: AcpOutputRedactor | None
    interrupted: bool = False
    pending_snapshot: HarnessEvent | None = None

    def publish_snapshot(self) -> Iterator[HarnessEvent]:
        if self.pending_snapshot is not None:
            snapshot, self.pending_snapshot = self.pending_snapshot, None
            yield snapshot

    def patches(self, events: list[HarnessEvent]) -> Iterator[HarnessEvent]:
        for event in events:
            if event.type == "text_delta" and event.raw is not None and "summary_index" in event.raw:
                # The original matcher owns cross-block and cross-append
                # decisions. Never revise a snapshot already published.
                snapshot = self.pending_snapshot
                if snapshot is not None:
                    assert snapshot.raw is not None
                    block = snapshot.raw["summary"][event.raw["summary_index"]]
                    previous = block["text"]
                    block["text"] = event.content
                    if event_payload_size(snapshot) > _PATCH_BYTES:
                        block["text"] = previous
                continue
            yield from self.publish_snapshot()
            if event.type == "text_delta":
                assert event.raw is not None
                body = {**event.raw, "block": {**event.raw["block"], "text": event.content}}
                yield replace(event, type="native_compaction", content=None, raw=body)
            else:
                yield event

    def finish(self, *, prompt_complete: bool = False) -> Iterator[HarnessEvent]:
        if self.matcher is not None:
            yield from self.patches(self.matcher.finish_summary(prompt_complete=prompt_complete and not self.interrupted))
            yield from self.publish_snapshot()
            self.matcher = None


class AcpCompactions:
    def __init__(self) -> None:
        # Session-local IDs outlive one foreground work. Keep ownership for
        # both full streams and status-only notices, even after matcher eviction.
        self._owners: dict[tuple[str, str], NativeWorkRef] = {}
        self._streams: dict[tuple[str, str], _SummaryStream] = {}
        # Status-only cards and snapshots beyond matcher capacity still
        # need an identity for loss reporting.
        self._notices: dict[tuple[str, str], bool] = {}
        self._unindexed_notices: dict[str, bool] = {}
        self._resume_gaps: set[tuple[str, str]] = set()
        self._gap_overflow: set[str] = set()

    def bind_work(self, session: str, update: dict[str, Any], current: NativeWorkRef | None,
                  mask: Callable[[str], str]) -> NativeWorkRef | None:
        identifier = _identifier(update, mask)
        if identifier is None:
            return current
        key = session, identifier
        if key in self._owners:
            return self._owners[key]
        if current is None or len(self._owners) >= 2 * _STREAM_LIMIT:
            return None
        self._owners[key] = current
        return current

    def _remember_notice(self, key: tuple[str, str], interrupted: bool, *, replacement: bool = False) -> None:
        if not replacement and (key in self._resume_gaps or key[0] in self._gap_overflow):
            # A status cannot re-arm a gap already reported on this card.
            return
        if key in self._notices or len(self._notices) < _STREAM_LIMIT:
            self._notices[key] = interrupted or self._notices.get(key, False)
            return
        if replacement:
            # Retain the newest whole snapshot so its first lost append
            # can mark the card even when all three indexes are full.
            oldest = next(iter(self._notices))
            previous = self._notices.pop(oldest)
            self._notices[key] = interrupted
            key, interrupted = oldest, previous
        # A full status index alone does not imply missing text.
        session = key[0]
        self._unindexed_notices[session] = interrupted or self._unindexed_notices.get(session, False)

    def _remember_gap(self, key: tuple[str, str]) -> None:
        self._notices.pop(key, None)
        if key in self._resume_gaps or len(self._resume_gaps) < _STREAM_LIMIT:
            self._resume_gaps.add(key)
        else:
            self._gap_overflow.add(key[0])

    def _mark_gap(self, key: tuple[str, str], event: HarnessEvent, *, during_resume: bool) -> list[HarnessEvent]:
        # A staged update can already have marked this prefix before resume
        # promotes a dropped chunk. Only a replacement clears either record.
        stream = self._streams.get(key)
        if stream is None:
            if key in self._resume_gaps:
                return []
            self._remember_gap(key)
            pending = []
        else:
            if stream.matcher is None:
                return []
            pending = list(stream.finish())
        if key in self._owners:
            event = replace(event, observation_work=self._owners[key])
        pending.append(_gap_patch(event, key[1], during_resume=during_resume))
        return pending

    def add_secret(self, secret: str) -> None:
        for stream in self._streams.values():
            if stream.matcher is not None:
                stream.matcher.add_secret(secret)

    def observe(
        self, update: dict[str, Any], source: AcpRecordSource, work: NativeWorkRef | None, *,
        position: NativeFramePosition, during_resume: bool, secrets: tuple[str, ...],
        mask: Callable[[str], str], redact: Callable[[Any], Any],
    ) -> Iterator[HarnessEvent]:
        append = update["sessionUpdate"] == "compaction_summary_chunk"
        event = HarnessEvent(type="native_compaction", observation_source=source, observation_work=work,
                             frame_position=position)
        identifier = _identifier(update, mask)
        if identifier is None:
            if append or "summary" in update:
                yield from self._unidentified_gap(source.session_id, event, during_resume=during_resume)
                yield self._coverage_gap()
            return
        key = source.session_id, identifier
        stream = self._streams.get(key)
        gapped = key in self._resume_gaps or source.session_id in self._gap_overflow

        def lost_fragment() -> Iterator[HarnessEvent]:
            if stream is None and source.session_id in self._gap_overflow and key not in self._notices:
                return
            if patches := self._mark_gap(key, event, during_resume=during_resume):
                yield from patches
                yield self._coverage_gap()

        if append:
            block = update.get("content")
            if not isinstance(block, dict) or activity_content_block(block) is None:
                yield from lost_fragment()
                return
            first = stream is None
            if stream is None:
                if len(self._streams) >= _STREAM_LIMIT:
                    yield from lost_fragment()
                    return
                if gapped:
                    return
                matcher = AcpOutputRedactor(secrets, max_events=16, max_bytes=_PATCH_BYTES)
                stream = _SummaryStream(matcher, self._notices.pop(key, self._unindexed_notices.get(key[0], False)))
                self._streams[key] = stream
            if stream.matcher is None:
                return
            shown, text = self._block(block, redact)
            patch = AcpCompactionChunk(mode="append", compaction_id=identifier, during_resume=during_resume, block=shown).model_dump()
            chunk = replace(event, type="text_delta" if text else "native_compaction", content=text, raw=patch)
            frame = AcpTextFrame(_PATCH_BYTES) if text else None
            safe = stream.matcher.feed(chunk, frame=frame)
            if safe is None:
                yield from lost_fragment()
            elif first and text and not safe:
                # Anchor the stream while the matcher's first text is pending.
                yield replace(event, raw=patch)
            else:
                yield from stream.patches(safe)
            return

        status = update.get("status")
        if not isinstance(status, str) or not status:
            if "summary" in update:
                yield from lost_fragment()
            return
        interrupted = status in ("cancelled", "failed")
        if "summary" not in update:
            if stream is None:
                self._remember_notice(key, interrupted)
            else:
                stream.interrupted |= interrupted
        body: dict[str, Any] = {
            "mode": "update", "compaction_id": identifier, "during_resume": during_resume, "status": mask(status),
        }

        def fits(fields: dict[str, Any]) -> bool:
            return event_payload_size(replace(event, raw=fields)) <= _PATCH_BYTES

        if not fits(body):
            if "summary" in update:
                yield from lost_fragment()
            else:
                yield self._coverage_gap()
            return
        gap = False
        if "summary" in update:
            if stream is not None:
                yield from stream.finish()
            summary = update["summary"]
            matcher = AcpOutputRedactor(secrets, max_events=16, max_bytes=_PATCH_BYTES)
            if summary is None:
                body["summary"] = None
            elif isinstance(summary, list) and all(activity_content_block(block) is not None for block in summary):
                projected = self._summary(summary, matcher, redact, completed=status == "completed")
                if projected is not None and fits({**body, "summary": projected}):
                    body["summary"] = projected
            if "summary" not in body:
                body.update(summary=None, summary_incomplete=True)
                if stream is None:
                    # This patch already marks the loss on the card.
                    self._remember_gap(key)
                gap = True
            else:
                # Only a validated whole replacement can take over the
                # old identity or clear an existing interruption.
                self._resume_gaps.discard(key)
                self._notices.pop(key, None)
                if stream is not None or len(self._streams) < _STREAM_LIMIT:
                    stream = _SummaryStream(matcher, interrupted)
                    self._streams[key] = stream
                else:
                    self._remember_notice(key, interrupted, replacement=True)
        for wire, field, shape in (("error", "error", str), ("_meta", "meta", dict)):
            if wire not in update:
                continue
            value = update[wire]
            if value is None or isinstance(value, shape):
                candidate = {**body, field: redact(value)}
                if fits(candidate):
                    body = candidate
                else:
                    gap = True
        patch_event = replace(event, raw=AcpCompactionStatePatch.model_validate(body).model_dump())
        if gap:
            yield self._coverage_gap()
        # Keep one bounded, conservatively masked snapshot only if a later
        # chunk can resolve a literal collision. Never hold a newer status.
        if stream is not None:
            yield from stream.publish_snapshot()
            if ("summary" in body and status == "completed" and stream.matcher is not None
                    and stream.matcher.has_literal_prefix):
                stream.pending_snapshot = patch_event
                return
        yield patch_event

    @staticmethod
    def _block(block: dict[str, Any], redact: Callable[[Any], Any]) -> tuple[dict[str, Any], str | None]:
        text = block["text"] if block.get("type") == "text" else None
        if not text:
            return redact(block), None
        shown = redact({key: value for key, value in block.items() if key != "text"})
        return {**shown, "text": ""}, text

    def _summary(
        self, blocks: list[dict[str, Any]], stream: AcpOutputRedactor, redact: Callable[[Any], Any], *, completed: bool,
    ) -> list[dict[str, Any]] | None:
        if len(json.dumps(blocks)) > _PATCH_BYTES:
            return None
        summary: list[dict[str, Any]] = []
        for index, block in enumerate(blocks):
            shown, text = self._block(block, redact)
            summary.append(shown)
            if text is None:
                continue
            safe = stream.feed(HarnessEvent(type="text_delta", content=text, raw={"summary_index": index}),
                               frame=AcpTextFrame(_PATCH_BYTES))
            if safe is None:
                return None
            for part in safe:
                assert part.raw is not None
                summary[part.raw["summary_index"]]["text"] = part.content
        for part in stream.snapshot_tail(completed=completed):
            assert part.raw is not None
            summary[part.raw["summary_index"]]["text"] = part.content
        return summary

    def _unidentified_gap(self, session: str, event: HarnessEvent, *, during_resume: bool) -> Iterator[HarnessEvent]:
        # Missing identity only implicates streams already seen in this session.
        if session in self._unindexed_notices:
            self._gap_overflow.add(session)
        for key in (*self._notices, *self._streams):
            if key[0] == session:
                yield from self._mark_gap(key, event, during_resume=during_resume)

    def break_resume_continuity(self, gaps: AcpCompactionGaps) -> Iterator[HarnessEvent]:
        for session, interrupted in gaps.unindexed_notices.items():
            self._unindexed_notices[session] = interrupted or self._unindexed_notices.get(session, False)
            if interrupted:
                for (owner, _), active in self._streams.items():
                    if owner == session:
                        active.interrupted = True
                for key in self._notices:
                    if key[0] == session:
                        self._notices[key] = True
        for key, (interrupted, event) in gaps.notices.items():
            if stream := self._streams.get(key):
                stream.interrupted |= interrupted
                yield from stream.publish_snapshot()
            else:
                self._remember_notice(key, interrupted)
            if event.raw is not None:
                yield event
        # When the index overflowed, an unseen ID may also have lost text.
        self._gap_overflow.update(gaps.overflow)
        for key, event in gaps.dropped.items():
            yield from self._mark_gap(key, event, during_resume=True)
        for session, event in gaps.unidentified.items():
            yield from self._unidentified_gap(session, event, during_resume=True)

    def note_omission(self, session: str, update: dict[str, Any], mask: Callable[[str], str]) -> None:
        # A stopped child cannot start another stream. Missing text and
        # interruptions still invalidate completion of its buffered prefix.
        identifier = _identifier(update, mask)
        if update["sessionUpdate"] == "compaction_update" and "summary" not in update:
            # As in observe(), only missing content can implicate every
            # stream when a live notice has no usable identity.
            if identifier is None or update.get("status") not in ("cancelled", "failed"):
                return
        for (owner, key), stream in self._streams.items():
            if owner == session and (identifier is None or identifier == key):
                stream.interrupted = True

    def seal_prompt(self) -> None:
        # Keep the boundary on the original matcher. Replacements start
        # with no sealed prefix, even if their compaction ID is reused.
        for stream in self._streams.values():
            if stream.matcher is not None and not stream.interrupted:
                stream.matcher.seal_answer()

    def finish(self, *, prompt_complete: bool) -> Iterator[HarnessEvent]:
        for stream in self._streams.values():
            yield from stream.finish(prompt_complete=prompt_complete)
        self._streams.clear()
        self._owners.clear()
        self._notices.clear()
        self._unindexed_notices.clear()
        self._resume_gaps.clear()
        self._gap_overflow.clear()

    @staticmethod
    def _coverage_gap() -> HarnessEvent:
        return HarnessEvent(type="collection_error", error_code="native_observation_truncated",
                            observation_budget="coverage", content="Some Antigravity compaction details were not collected.")
