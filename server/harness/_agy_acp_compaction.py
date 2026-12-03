"""ACP timeline patches. These observations do not attest prompt completion."""

import json
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import replace
from typing import Any

from ..runtime_records import (
    AcpCompactionChunk,
    AcpCompactionStatePatch,
    AcpRecordSource,
    NativeWorkRef,
)
from ._agy_acp_codec import activity_content_block
from .antigravity_redaction import AcpOutputRedactor, AcpTextFrame
from .events import EVENT_BUFFER_BYTES, HarnessEvent, event_payload_size

COMPACTION_UPDATES = ("compaction_update", "compaction_summary_chunk")
_STREAM_LIMIT = 64
_PATCH_BYTES = EVENT_BUFFER_BYTES // _STREAM_LIMIT


class AcpCompactions:
    def __init__(self) -> None:
        # A known key with no matcher has a gap. Appends resume only after a
        # complete replacement establishes the redaction context again.
        self._streams: dict[tuple[str, str], AcpOutputRedactor | None] = {}
        self._resume_gaps: set[str] = set()

    def add_secret(self, secret: str) -> None:
        for stream in self._streams.values():
            if stream is not None:
                stream.add_secret(secret)

    def observe(
        self, update: dict[str, Any], source: AcpRecordSource, work: NativeWorkRef | None, *,
        during_resume: bool, secrets: tuple[str, ...], mask: Callable[[str], str], redact: Callable[[Any], Any],
    ) -> Iterator[HarnessEvent]:
        identifier = update.get("compactionId")
        if (not isinstance(identifier, str) or not 0 < len(identifier) <= 1024
                or identifier != mask(identifier)):
            return
        key = source.session_id, identifier
        if update["sessionUpdate"] == "compaction_summary_chunk":
            block = update.get("content")
            if not isinstance(block, dict) or activity_content_block(block) is None:
                yield from self._break_stream(key)
                yield self._coverage_gap()
                return
            shown, text = self._block(block, redact)
            patch = AcpCompactionChunk(mode="append", compaction_id=identifier, during_resume=during_resume, block=shown).model_dump()
            yield from self._feed(key, HarnessEvent(
                type="text_delta" if text else "native_compaction", content=text,
                observation_source=source, observation_work=work, raw=patch,
            ), secrets)
            return

        status = update.get("status")
        if not isinstance(status, str) or not status:
            if "summary" in update:
                yield from self._break_stream(key)
                yield self._coverage_gap()
            return
        body: dict[str, Any] = {
            "mode": "update", "compaction_id": identifier, "during_resume": during_resume, "status": mask(status),
        }
        event = HarnessEvent(type="native_compaction", observation_source=source, observation_work=work)

        def fits(fields: dict[str, Any]) -> bool:
            return event_payload_size(replace(event, raw=fields)) <= _PATCH_BYTES

        if not fits(body):
            if "summary" in update:
                yield from self._break_stream(key)
            yield self._coverage_gap()
            return
        gap = False
        if "summary" in update:
            yield from self._break_stream(key)
            summary = update["summary"]
            matcher = AcpOutputRedactor(secrets, max_events=16, max_bytes=_PATCH_BYTES)
            if summary is None:
                body["summary"] = None
            elif isinstance(summary, list) and all(activity_content_block(block) is not None for block in summary):
                projected = self._summary(summary, matcher, redact)
                if projected is not None and fits({**body, "summary": projected}):
                    body["summary"] = projected
            if "summary" not in body:
                body.update(summary=None, summary_incomplete=True)
                gap = True
            elif key in self._streams:
                self._streams[key] = matcher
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
        if "summary" in body:
            # Publish this whole replacement once. Its matcher survives for
            # the next append, including an undecided credential prefix.
            yield patch_event
        else:
            yield from self._feed(key, patch_event, secrets)

    @staticmethod
    def _block(block: dict[str, Any], redact: Callable[[Any], Any]) -> tuple[dict[str, Any], str | None]:
        text = block["text"] if block.get("type") == "text" else None
        if not text:
            return redact(block), None
        shown = redact({key: value for key, value in block.items() if key != "text"})
        return {**shown, "text": ""}, text

    def _summary(
        self, blocks: list[dict[str, Any]], stream: AcpOutputRedactor, redact: Callable[[Any], Any],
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
        # Mask the undecided tail in the atomic snapshot while allowing its
        # original matcher to decide that tail when more wire text arrives.
        for part in deepcopy(stream).finish(complete=False):
            assert part.raw is not None
            summary[part.raw["summary_index"]]["text"] = part.content
        return summary

    def _feed(
        self, key: tuple[str, str], event: HarnessEvent, secrets: tuple[str, ...],
    ) -> Iterator[HarnessEvent]:
        assert event.raw is not None
        append = event.raw["mode"] == "append"
        stream = self._streams.get(key)
        if append and stream is None and (key in self._streams or key[0] in self._resume_gaps):
            return
        first_text = stream is None and event.type == "text_delta"
        if event_payload_size(event) > _PATCH_BYTES:
            yield from self._break_stream(key)
            yield self._coverage_gap()
            return
        if stream is None:
            if not append:
                yield event
                return
            if len(self._streams) >= _STREAM_LIMIT:
                yield self._coverage_gap()
                return
            stream = self._streams[key] = AcpOutputRedactor(secrets, max_events=16, max_bytes=_PATCH_BYTES)
        frame = AcpTextFrame(_PATCH_BYTES) if event.type == "text_delta" else None
        safe = stream.feed(event, frame=frame)
        if first_text and safe == []:
            # Establish the position even if the first text doubles as the
            # prefix of a secret whose remainder has not arrived.
            yield replace(event, type="native_compaction", content=None)
        if safe is None:
            yield from self._break_stream(key)
            yield self._coverage_gap()
            if not append:
                yield event
        else:
            yield from self._patches(safe)

    def _break_stream(self, key: tuple[str, str]) -> Iterator[HarnessEvent]:
        if (stream := self._streams.get(key)) is not None:
            yield from self._patches(stream.finish(complete=False))
        if key in self._streams or len(self._streams) < _STREAM_LIMIT:
            self._streams[key] = None

    def break_resume_continuity(self, sessions: set[str]) -> Iterator[HarnessEvent]:
        self._resume_gaps.update(sessions)
        for key in self._streams:
            if key[0] in sessions:
                yield from self._break_stream(key)

    def finish(self) -> Iterator[HarnessEvent]:
        for key in tuple(self._streams):
            yield from self._break_stream(key)
        self._streams.clear()
        self._resume_gaps.clear()

    @staticmethod
    def _patches(events: list[HarnessEvent]) -> Iterator[HarnessEvent]:
        for event in events:
            if event.type == "text_delta":
                assert event.raw is not None
                if "summary_index" in event.raw:
                    continue
                body = {**event.raw, "block": {**event.raw["block"], "text": event.content}}
                yield replace(event, type="native_compaction", content=None, raw=body)
            else:
                yield event

    @staticmethod
    def _coverage_gap() -> HarnessEvent:
        return HarnessEvent(type="collection_error", error_code="native_observation_truncated",
                            observation_budget="coverage", content="Some Antigravity compaction details were not collected.")
