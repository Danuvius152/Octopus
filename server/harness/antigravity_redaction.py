"""Mask ACP text without changing which event owns each visible fragment."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass, field, replace
from json.encoder import encode_basestring_ascii

from ..diagnostics import (
    COOKIE_HEADER_NAME,
    COOKIE_HEADER_VALUE,
    SENSITIVE_NAMES,
    URL_USERINFO_PATTERN,
)
from .events import (
    EVENT_BUFFER_BYTES,
    EVENT_BUFFER_COUNT,
    HarnessEvent,
    event_payload_size,
)

_FIELD_WORDS = {word for name in SENSITIVE_NAMES for word in name.split()}
_FIELD = r"\b(?:" + "|".join(name.replace(" ", "[-_ ]?") for name in SENSITIVE_NAMES) + ")"
_FIELD_END = r"""[ \t"']*"""
_MARKERS = (
    rf"(?i:(?P<field>{_FIELD}{_FIELD_END}[:=])|(?P<bearer>\bbearer\s)|"
    rf"(?P<key>\b(?:sk-|ghp_|github_pat_))|(?P<url>{URL_USERINFO_PATTERN}))"
)
_OPEN_MARKER = re.compile(rf"{_FIELD}{_FIELD_END}$|https?://[^\s/@]*$", re.I)
_LEADS = ("bearer", "http://", "https://", "sk-", "ghp_", "github_pat_", *(
    name.replace(" ", sep) for name in SENSITIVE_NAMES for sep in ("", "_", "-", " ")
))
_PREFIXES = {lead[:size] for lead in _LEADS for size in range(1, len(lead) + 1)}
_PREFIX_LENGTH = max(map(len, _PREFIXES))
_COOKIE_VALUE = re.compile(COOKIE_HEADER_VALUE)
_BARE_VALUE = {
    "bearer": re.compile(r"[A-Za-z0-9._~+/=-]*"),
    "key": re.compile(r"[A-Za-z0-9_-]*"),
    "field": re.compile(r"""[^\s"'&,}\]]*"""),
    "header": re.compile(r"[^\r\n&,}\]]*"),
    "cookie": _COOKIE_VALUE,
}
_QUOTED_VALUE = {
    quote: re.compile(rf"(?:[^{quote}\\]|\\[\s\S])*") for quote in "\"'"
}
_BEARER = re.compile(r"(?i)bearer\s")
_HEADER = re.compile(rf"(?i)(?P<header>(?:proxy[-_ ]?)?authorization\b)|(?P<cookie>{COOKIE_HEADER_NAME})")
_SPACES = re.compile(r"[ \t]*")
_WHITESPACE = re.compile(r"\s*")
_TEXT_TYPES = {"thinking", "text_delta"}
_OMITTED_TEXT_CHARS = 2048


def json_text_bytes(text: str) -> int:
    return len(encode_basestring_ascii(text)) - 2


@dataclass
class AcpTextFrame:
    """Reassemble the safe pieces of one wire frame within its display allowance."""

    limit: int
    parts: list[str] = field(default_factory=list)
    size: int = 0
    truncated: bool = False

    def append(self, fragment: str) -> None:
        take = min(self.limit - self.size, len(fragment))
        if take:
            self.parts.append(fragment[:take])
            self.size += take
        self.truncated |= take < len(fragment)

    def publish(self, event: HarnessEvent, output: list[HarnessEvent], *, truncated: bool = False) -> None:
        content = "".join(self.parts)
        if self.truncated or truncated:
            input_fields = {**(event.tool_input or {}), "text_truncated": True}
            output.append(replace(event, content=content + "…", tool_input=input_fields))
        elif content:
            output.append(replace(event, content=content))


@dataclass
class _Fragment:
    event: HarnessEvent
    size: int
    offset: int = 0
    visible: list[str] = field(default_factory=list)
    frame: AcpTextFrame | None = None
    final_piece: bool = True
    retain: bool = True
    text_overhead: int | None = None

    def publish(self, output: list[HarnessEvent]) -> None:
        visible = "".join(self.visible)
        if self.frame is not None:
            self.frame.append(visible)
            if self.final_piece:
                self.frame.publish(self.event, output)
        elif visible:
            output.append(replace(self.event, content=visible))
        self.visible.clear()


class AcpOutputRedactor:
    """Match across chunks and keep intervening events in wire order.

    Only undecided raw text and the events behind it are queued. A recognized
    credential is suppressed through its delimiter without buffering its value.
    """

    def __init__(self, secrets: tuple[str, ...], *, max_events: int = EVENT_BUFFER_COUNT,
                 max_bytes: int = EVENT_BUFFER_BYTES) -> None:
        self._set_secrets(secrets)
        self._max_events = max_events
        self._max_bytes = max_bytes
        self._queue: deque[_Fragment] = deque()
        self._bytes = 0
        self._history_count = 0
        self._pending = ""
        self._pending_before_seal = 0
        self._previous = " "
        self._value_start: str | None = None
        self._value: re.Pattern[str] | None = None
        self._quote = ""
        self.rejection: dict[str, int] | None = None

    def _set_secrets(self, secrets: tuple[str, ...]) -> None:
        self._secrets = tuple(sorted(set(secrets) - {""}, key=len, reverse=True))
        known = "|".join(map(re.escape, self._secrets))
        self._markers = re.compile(f"(?P<known>{known})|{_MARKERS}" if known else _MARKERS)

    def add_secret(self, secret: str) -> None:
        self._set_secrets((*self._secrets, secret))

    def feed(
        self, event: HarnessEvent, *, frame: AcpTextFrame | None = None, final_piece: bool = True,
        retain: bool = True, text_overhead: int | None = None,
    ) -> list[HarnessEvent] | None:
        if event.observation_budget == "history":
            # Already charged until dequeue. Keep wire order behind undecided
            # text without consuming any of the live matcher's allowance.
            if not self._queue:
                return [event]
            self._queue.append(_Fragment(event, 0))
            self._history_count += 1
            return []
        size = (event_payload_size(event) if text_overhead is None
                else text_overhead + json_text_bytes(event.content or ""))
        count = len(self._queue) - self._history_count
        if count >= self._max_events or self._bytes + size > self._max_bytes:
            self.rejection = {
                "redactor_count": count, "redactor_bytes": self._bytes,
                "incoming_event_bytes": size, "limit_count": self._max_events, "limit_bytes": self._max_bytes,
            }
            return None
        if event.type in _TEXT_TYPES:
            assert event.content
            self._pending += event.content
        self._queue.append(_Fragment(event, size, frame=frame, final_piece=final_piece, retain=retain,
                                     text_overhead=text_overhead))
        self._bytes += size
        return self._drain()

    def seal_answer(self) -> None:
        self._pending_before_seal = len(self._pending)

    @property
    def has_literal_prefix(self) -> bool:
        return self._literal_start(self._pending, 0) < len(self._pending)

    def _public_summary_label(self, *, closed: bool) -> bool:
        if self._value_start is not None or self._value is not None:
            return False
        # Only the label must be inside the prompt. Padding may arrive
        # during retirement and still participates in credential matching.
        label = self._pending.rstrip(" \t\"'")
        if label.lower() not in _PREFIXES or (closed and len(label) > self._pending_before_seal):
            return False
        literal = self._literal_start(self._pending, 0)
        if literal == len(self._pending):
            return True
        # Only at verified closure can the final letter of a whole field
        # word (e.g. "id") coincide with a random credential's first letter.
        # Standalone prefixes and longer overlaps stay masked.
        return closed and self._pending.lower() in _FIELD_WORDS and literal == len(self._pending) - 1

    def snapshot_tail(self, *, completed: bool) -> list[HarnessEvent]:
        """Project a whole summary without consuming its context for later appends."""
        return deepcopy(self).finish(complete=completed and self._public_summary_label(closed=False))

    def finish_summary(self, *, prompt_complete: bool) -> list[HarnessEvent]:
        """Close only a public label wholly inside the sealed prompt."""
        return self.finish(complete=prompt_complete and self._public_summary_label(closed=True))

    def scan_omitted_text(self, text: str) -> Iterator[list[HarnessEvent] | None]:
        """Advance across omitted text under the same bound on either side of resume."""
        for offset in range(0, len(text), _OMITTED_TEXT_CHARS):
            piece = HarnessEvent(type="text_delta", content=text[offset:offset + _OMITTED_TEXT_CHARS])
            safe = self.feed(piece, retain=False)
            yield safe
            if safe is None:
                return

    def finish(self, *, complete: bool, answer_complete: bool = False) -> list[HarnessEvent]:
        if complete:
            return self._drain(final=True)
        # Match the entire observed tail before resolving text from the
        # completed prefix. Only the remaining late ambiguity is masked.
        events = self._drain(complete_prefix=self._pending_before_seal) if answer_complete else []
        self._consume(len(self._pending), events, "[redacted]")
        self._pending = ""
        return events

    def _consume(self, count: int, output: list[HarnessEvent], replacement: str | None = None) -> None:
        while self._queue:
            fragment = self._queue[0]
            event = fragment.event
            if event.type in _TEXT_TYPES:
                if not count:
                    break
                assert event.content
                end = min(fragment.offset + count, len(event.content))
                visible = event.content[fragment.offset:end] if replacement is None else replacement
                if visible and fragment.retain:
                    fragment.visible.append(visible)
                if replacement is not None:
                    replacement = ""
                count -= end - fragment.offset
                fragment.offset = end
                if end < len(event.content):
                    break
                fragment.publish(output)
            else:
                output.append(event)
            self._queue.popleft()
            if event.observation_budget == "history":
                self._history_count -= 1
            self._bytes -= fragment.size

    def _literal_start(self, text: str, start: int) -> int:
        boundary = len(text)
        for secret in self._secrets:
            for size in range(min(len(text) - start, len(secret) - 1), len(text) - boundary, -1):
                if secret.startswith(text[-size:]):
                    boundary = len(text) - size
                    break
        return boundary

    def _uncertain_start(self, text: str, start: int) -> int:
        boundary = self._literal_start(text, start)
        if marker := _OPEN_MARKER.search(text, start):
            boundary = min(boundary, marker.start())
        for size in range(min(len(text) - start, _PREFIX_LENGTH), len(text) - boundary, -1):
            if text[-size:].lower() in _PREFIXES and not (prior := text[-size - 1]).isalnum() and prior != "_":
                return len(text) - size
        return boundary

    def _drain(self, *, final: bool = False, complete_prefix: int = 0) -> list[HarnessEvent]:
        output: list[HarnessEvent] = []
        text = self._previous + self._pending
        cursor = 1
        safe = len(text) if final else max(1 + complete_prefix, self._uncertain_start(text, cursor))
        self._consume(0, output)
        while cursor < len(text):
            if self._value_start is not None:
                spaces = _WHITESPACE if self._value_start == "bearer" else _SPACES
                space = spaces.match(text, cursor)
                assert space is not None
                if space.end() > cursor:
                    self._consume(space.end() - cursor, output, "")
                    cursor = space.end()
                    continue
                if self._value_start == "field":
                    bearer = _BEARER.match(text, cursor)
                    if bearer is not None:
                        self._consume(bearer.end() - cursor, output, "")
                        cursor = bearer.end()
                        self._value_start = "bearer"
                        continue
                    if not final and len(text) - cursor <= 6 and "bearer".startswith(text[cursor:].lower()):
                        break
                self._quote = text[cursor] if text[cursor] in _QUOTED_VALUE else ""
                self._value = _QUOTED_VALUE[self._quote] if self._quote else _BARE_VALUE[self._value_start]
                self._value_start = None
                if self._quote:
                    self._consume(1, output, "")
                    cursor += 1
                    continue
            if self._value is not None:
                value = self._value.match(text, cursor)
                assert value is not None
                end = value.end()
                if end == len(text) or (self._quote and text[end] == "\\"):
                    # A backslash at the end of this frame may escape the next byte.
                    consumed = len(text) if final else end
                    self._consume(consumed - cursor, output, "")
                    cursor = consumed
                    break
                end += bool(self._quote)
                self._consume(end - cursor, output, "")
                cursor = end
                self._value = None
                continue

            if safe < cursor:
                safe = self._uncertain_start(text, cursor)
            marker = self._markers.search(text, cursor)
            if marker is not None and marker.start() < safe:
                self._consume(marker.start() - cursor, output)
                self._consume(marker.end() - marker.start(), output, "[redacted]")
                cursor = marker.end()
                if marker.lastgroup == "key":
                    self._value, self._quote = _BARE_VALUE["key"], ""
                elif marker.lastgroup == "bearer":
                    self._value_start = "bearer"
                elif marker.lastgroup == "field":
                    header = _HEADER.match(text, marker.start())
                    mode = header.lastgroup if header is not None else "field"
                    if mode == "cookie" and not ('"' in marker[0] or "'" in marker[0]):
                        # A plain Cookie line extends to CR/LF even if a
                        # portion of its value is quoted.
                        self._value, self._quote = _COOKIE_VALUE, ""
                    else:
                        self._value_start = mode
            else:
                self._consume(safe - cursor, output)
                cursor = safe
                break
        self._previous = text[cursor - 1]
        self._pending = text[cursor:]
        self._pending_before_seal = max(0, self._pending_before_seal - cursor + 1)
        if self._queue:
            fragment = self._queue[0]
            if fragment.frame is None:
                fragment.publish(output)
            if fragment.offset:
                event = fragment.event
                assert event.content
                fragment.event = replace(event, content=event.content[fragment.offset:])
                size = (event_payload_size(fragment.event) if fragment.text_overhead is None
                        else fragment.text_overhead + json_text_bytes(fragment.event.content or ""))
                self._bytes += size - fragment.size
                fragment.size = size
                fragment.offset = 0
        return output
