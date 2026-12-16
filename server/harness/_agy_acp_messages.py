"""Original ACP session-message patches, independent of tools and prompts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from ..runtime_records import AcpRecordSource, NativeWorkRef
from ._agy_acp_codec import activity_content_block, object_fields
from .antigravity_redaction import AcpOutputRedactor, AcpTextFrame
from .events import (
    EVENT_BUFFER_BYTES,
    HarnessEvent,
    NativeFramePosition,
    event_payload_size,
)

if TYPE_CHECKING:
    from _hashlib import HASH

_STREAM_LIMIT = 64
# Bound identity and fixed-size content hashes separately from retained details.
_ACTIVITY_LIMIT = 4 * _STREAM_LIMIT
# Participant-only frames need identity space independent of body activity.
_OWNER_LIMIT = _ACTIVITY_LIMIT + _STREAM_LIMIT
_PATCH_BYTES = EVENT_BUFFER_BYTES // _STREAM_LIMIT
_PARTICIPANTS = {
    "senderSessionId": "sender_session_id", "recipientSessionId": "recipient_session_id",
    "senderMessageId": "sender_message_id", "recipientMessageId": "recipient_message_id",
}


def _message_text(events: list[HarnessEvent]) -> list[HarnessEvent]:
    return [replace(event, type="text") for event in events]


class _MessageBody:
    def __init__(self) -> None:
        self._blocks = hashlib.sha256()
        self._text: HASH | None = None

    def append(self, content: list[tuple[str, str]]) -> None:
        for kind, body in content:
            if kind == "text":
                if self._text is None:
                    self._text = hashlib.sha256()
                self._text.update(body.encode(errors="surrogatepass"))
            else:
                if self._text is not None:
                    self._blocks.update(b"T" + self._text.digest())
                    self._text = None
                self._blocks.update(b"B" + json.dumps((kind, body)).encode() + b"\x00")

    def digest(self) -> tuple[bytes, bytes | None]:
        return self._blocks.digest(), self._text.digest() if self._text is not None else None


@dataclass
class _MessageProgress:
    source: AcpRecordSource
    body: _MessageBody = field(default_factory=_MessageBody)


@dataclass
class _MessageProjection:
    source: AcpRecordSource
    redactor: AcpOutputRedactor | None
    work: NativeWorkRef | None

    def break_continuity(self) -> list[HarnessEvent]:
        redactor, self.redactor = self.redactor, None
        return _message_text(redactor.finish(complete=False)) if redactor is not None else []


@dataclass(frozen=True)
class AcpMessageFrame:
    identifier: str
    source: AcpRecordSource
    work: NativeWorkRef | None
    mode: Literal["append", "replace", "patch"]
    blocks: list[Any]
    activity: bool
    activity_limited: bool

    @property
    def key(self) -> tuple[str, str]:
        return self.source.session_id, self.identifier


class AcpSessionMessages:
    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        self._secrets = secrets
        self._progress: dict[tuple[str, str], _MessageProgress] = {}
        self._projected: dict[tuple[str, str], _MessageProjection] = {}
        # The first child source owns activity even without a display card.
        # Keep it through promotion and never evict it for a later segment.
        self._owners: dict[tuple[str, str], tuple[AcpRecordSource, NativeWorkRef | None]] = {}
        self.owner_limit_reached = False
        # An overflow means there may be a gap in any stream. A full snapshot
        # can establish continuity for any individual projected stream again.
        self._staging_gaps: set[tuple[str, str]] | None = set()

    def add_secret(self, secret: str) -> None:
        self._secrets += (secret,)
        for stream in self._projected.values():
            if stream.redactor is not None:
                stream.redactor.add_secret(secret)

    def observe(
        self, update: dict[str, Any], source: AcpRecordSource, mask: Callable[[str], str],
        work: NativeWorkRef | None = None,
    ) -> AcpMessageFrame | None:
        identifier = update.get("messageId")
        if not isinstance(identifier, str) or not identifier or len(identifier) > 1024 or identifier != mask(identifier):
            return None
        mode: Literal["append", "replace", "patch"] = "patch"
        raw = update.get("content")
        blocks: list[Any] = []
        if update.get("sessionUpdate") == "session_message_chunk":
            mode, blocks = "append", [raw]
        elif "content" in update and (raw is None or isinstance(raw, list)):
            mode, blocks = "replace", raw or []
        bodies = [activity_content_block(block) for block in blocks]
        if any(body is None for body in bodies):
            if mode == "append":
                return None
            mode, blocks, bodies = "patch", [], []
        if mode == "append" and bodies == [("text", "")]:
            return None
        if mode == "patch" and not _PARTICIPANTS.keys() & update.keys():
            return None

        key = source.session_id, identifier
        progress = self._progress.get(key)
        if key in self._owners:
            source, work = self._owners[key]
        elif source.session_id != source.root_session_id:
            if len(self._owners) >= _OWNER_LIMIT:
                # An unknown ID could be a continuation dropped on any
                # earlier work. Neither display nor count it as new activity.
                self.owner_limit_reached = True
                return None
            self._owners[key] = source, work
        elif origin := self._projected.get(key) or progress:
            source = origin.source
        content = [body for body in bodies if body is not None and body[1]]
        if progress is None and content and len(self._progress) < _ACTIVITY_LIMIT:
            progress = self._progress[key] = _MessageProgress(source)
        activity = False
        if progress is not None:
            if mode == "append":
                progress.body.append(content)
                activity = bool(content)
            elif mode == "replace":
                replacement = _MessageBody()
                replacement.append(content)
                activity = bool(content) and replacement.digest() != progress.body.digest()
                progress.body = replacement
        return AcpMessageFrame(identifier, source, work, mode, blocks, activity, bool(content) and progress is None)

    def discard_staged_frame(self, frame: AcpMessageFrame) -> None:
        gaps = self._staging_gaps
        if frame.mode == "patch" or gaps is None or frame.key in gaps:
            return
        if len(gaps) < _ACTIVITY_LIMIT:
            gaps.add(frame.key)
        else:
            self._staging_gaps = None

    def _has_staging_gap(self, key: tuple[str, str]) -> bool:
        return self._staging_gaps is None or key in self._staging_gaps

    def reject_projection(self, frame: AcpMessageFrame) -> None:
        # The queued tail depends on a patch that did not reach history.
        if (stream := self._projected.get(frame.key)) is not None:
            stream.redactor = None

    def finish_staging(
        self, *, truncated_cards: Collection[str | None] = (),
    ) -> Iterator[tuple[NativeWorkRef | None, list[HarnessEvent]]]:
        for key, stream in self._projected.items():
            if (stream.work and stream.work.card_id in truncated_cards) or self._has_staging_gap(key):
                yield stream.work, stream.break_continuity()

    def project(
        self, update: dict[str, Any], frame: AcpMessageFrame, *,
        position: NativeFramePosition, staged: bool,
        mask: Callable[[str], str], redact: Callable[[Any], Any],
    ) -> tuple[list[HarnessEvent], bool]:
        stream = self._projected.get(frame.key)
        append = frame.mode == "append"
        if stream is None:
            if len(self._projected) >= _STREAM_LIMIT:
                return [], True
            gapped = not staged and self._has_staging_gap(frame.key)
            if gapped and append:
                return [], False
            redactor = None if gapped else AcpOutputRedactor(self._secrets, max_events=16, max_bytes=_PATCH_BYTES)
            stream = self._projected[frame.key] = _MessageProjection(frame.source, redactor, frame.work)
        if append and stream.redactor is None:
            return [], False
        prefix: list[HarnessEvent] = []
        patch: dict[str, Any] = {"message_id": frame.identifier, "mode": "append" if append else "patch"}
        if not append:
            for wire, stored in _PARTICIPANTS.items():
                if wire in update:
                    value = update[wire]
                    if value is None or isinstance(value, str) and 0 < len(value) <= 1024:
                        patch[stored] = mask(value) if isinstance(value, str) else None
            if frame.mode == "replace":
                patch["replace_content"] = True
                prefix = stream.break_continuity()
                stream.redactor = AcpOutputRedactor(self._secrets, max_events=16, max_bytes=_PATCH_BYTES)
        content: list[str] = []
        other = []
        for value in frame.blocks:
            block = object_fields(value)
            if block.get("type") == "text" and isinstance(text := block.get("text"), str):
                content.append(text)
            elif block:
                other.append(redact(block))
        if other:
            patch["blocks"] = other
        text = "".join(content)
        event = HarnessEvent(type="text_delta" if text else "text", content=text, text_purpose="child",
                            observation_source=stream.source, observation_work=stream.work, tool_input={"acp_session_message": patch},
                            frame_position=position)
        redactor = stream.redactor
        if event_payload_size(event) > _PATCH_BYTES:
            if frame.mode != "patch":
                prefix.extend(stream.break_continuity())
            return prefix, True
        if redactor is None:
            return [*prefix, event], False
        # The matcher can release portions of one original frame in separate
        # calls. Keep a replacement together so its clear applies only once.
        replacement = AcpTextFrame(_PATCH_BYTES) if text and patch.get("replace_content") else None
        events = redactor.feed(event, frame=replacement)
        if events is None:
            return [*prefix, *stream.break_continuity()], True
        return [*prefix, *_message_text(events)], False

    def finish(self, *, complete: Callable[[NativeWorkRef | None], bool]) -> Iterator[tuple[NativeWorkRef | None, list[HarnessEvent]]]:
        for stream in self._projected.values():
            if stream.redactor is not None:
                events = stream.redactor.finish(complete=complete(stream.work))
                if events:
                    yield stream.work, _message_text(events)
        self._progress.clear()
        self._projected.clear()
        self._owners.clear()
        self.owner_limit_reached = False
        self._staging_gaps = set()
