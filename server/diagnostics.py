"""Credential masking for detailed local logs and bounded UI diagnostics."""

import json
import re
import traceback
from array import array
from bisect import bisect_right
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from heapq import merge
from itertools import accumulate
from typing import Any, Literal

from .unicode_text import display_text, unique_display_label

SENSITIVE_NAMES = (
    "api key", "authorization", "proxy authorization", "cookie", "set cookie",
    "access token", "refresh token", "id token", "auth token", "bearer token",
    "password", "client secret", "secret", "token",
)
KEY_PREFIXES = ("sk-", "ghp_", "github_pat_")
AUTH_SCHEMES = ("basic", "bearer")
_NORMAL_NAMES = {name.replace(" ", "") for name in SENSITIVE_NAMES}

_BOUNDARY = r"(?<![A-Za-z0-9])"
_SEP = r"[-_ \t]{0,4}"
COOKIE_HEADER_NAME = rf"{_BOUNDARY}(?:set{_SEP})?cookie\b"
AUTHORIZATION_HEADER_NAME = rf"{_BOUNDARY}(?:proxy{_SEP})?authorization\b"
_SECRET_NAMES = (
    rf"(?:api{_SEP}key|{_BOUNDARY}(?:access{_SEP}token|refresh{_SEP}token|id{_SEP}token|"
    rf"auth{_SEP}token|bearer{_SEP}token|client{_SEP}secret|password|secret|token))"
)
_AUTH_SCHEME = "(?:" + "|".join(AUTH_SCHEMES) + ")"
SENSITIVE_FIELD_PATTERN = rf"(?:{AUTHORIZATION_HEADER_NAME}|{COOKIE_HEADER_NAME}|{_SECRET_NAMES})"
_SENSITIVE_HEADER = re.compile(rf"{SENSITIVE_FIELD_PATTERN}\Z", re.I)
_AUTH_HEADER = re.compile(rf"{AUTHORIZATION_HEADER_NAME}\Z", re.I)

# Fast C-level prefilter: every free-text pattern below contains at least one
# of these literal triggers. Ordinary logs without secrets skip all heavier scans.
MAYBE_SENSITIVE = re.compile(
    rf"api{_SEP}key|authorization|cookie|token|password|secret|bearer|://|"
    + "|".join(map(re.escape, KEY_PREFIXES)),
    re.I,
)

_SECRETS = re.compile(
    rf"""(?i)({AUTHORIZATION_HEADER_NAME}[\s"']*[:=][\s"']*(?:{_AUTH_SCHEME}\s+)?|"""
    rf"""{_SECRET_NAMES}[\s"']*[:=][\s"']*(?:bearer\s+)?)(\[redacted\]|[^\s"'&,}}\]]+)"""
)
_BEARER = re.compile(r"(?i)\bbearer\s+(\[redacted\]|[A-Za-z0-9._~+/=-]+)")
_KEY = re.compile(r"\b(?:" + "|".join(map(re.escape, KEY_PREFIXES)) + r")[A-Za-z0-9_-]{8,}")
COOKIE_HEADER_VALUE = r"[^\r\n]*"
_COOKIE_VALUE = re.compile(COOKIE_HEADER_VALUE)

# The first colon separates user and password. Leaving it in both
# character classes makes a missing @ repeatedly rescan the authority.
URL_USERINFO_PATTERN = r"(https?://)[^\s/@:]*:[^\s/@]*@"
_URL_AUTH = re.compile(URL_USERINFO_PATTERN, re.I)
# Until a URL authority closes, its text may still become userinfo. Retaining
# only a fixed suffix would publish a long password before its trailing @.
_OPEN_URL_AUTHORITY = re.compile(r"https?://[^\s/@]*$", re.I)

_AUTH_SCHEME_OR_PREFIX = rf"(?:\[redacted\]|{_AUTH_SCHEME}(?:\s|\Z)|b(?:a(?:s(?:i)?)?|e(?:a(?:r(?:e)?)?)?)\Z)"
_HEADER_NAME = rf"(?:{COOKIE_HEADER_NAME}|{AUTHORIZATION_HEADER_NAME})"
_VENDOR = r"[\w.+-]{0,64}"
_PAIR_LABEL = rf"{_VENDOR}{SENSITIVE_FIELD_PATTERN}"
# Start draining a quoted value as soon as its header label is known.
_PAIR_START = (
    rf"""(?P<pair>(?P<array>\[\s*(?P<aq>\\"|["']){_PAIR_LABEL}(?P=aq))"""
    rf"""|(?P<oq>\\"|["'])(?:name|key)(?P=oq)\s*:\s*(?P=oq){_PAIR_LABEL}(?P=oq)\s*,\s*(?P=oq)value(?P=oq))"""
    r"""\s*(?P<pair_sep>(?(array),|:))\s*(?P<pair_quote>\\"|["'])"""
)
_DELIMITED_FIELD = re.compile(
    rf"""(?i){_PAIR_START}|(?:(?P<quoted_name>(?P<key_quote>["']){_VENDOR}{_HEADER_NAME}(?P=key_quote))[ \t\r\n]*"""
    rf"""|(?P<line_name>{COOKIE_HEADER_NAME}|{AUTHORIZATION_HEADER_NAME}"""
    rf"""(?=[ \t]*[:=][ \t]*(?!{_AUTH_SCHEME_OR_PREFIX})[^\s"']))[ \t]*)(?P<separator>[:=]|\Z)"""
    rf"""|(?:(?P<field>(?P<auth>{AUTHORIZATION_HEADER_NAME})["']?|{_SECRET_NAMES}["']?)\s*(?P<operator>[:=])\s*"""
    rf"""(?(auth)(?:{_AUTH_SCHEME}\s+)?)|(?P<bearer>\bbearer)(?P<gap>\s)\s*)(?P<quote>\\"|["'])"""
)

_QUOTE_BOUNDARY = {quote: re.compile(rf"[{quote}\\]") for quote in "\"'"}
_NESTED_BOUNDARY = re.compile(r"""[\\'"\r\n]""")
_HORIZONTAL_SPACE = re.compile(r"[ \t]*")
_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_JSON_VALUE_START = re.compile(r'[\[{:,\r\n][ \t\r\n]*(?:"|\Z)')
_JSON_BOUNDARY = re.compile(r'["\\\r\n]')
_ESCAPED_SPACE = re.compile(r"\\(?:[trnf]|u[0-9a-fA-F]{4})")
_PARTIAL_DELIMITER = re.compile(r"""(?:\\(?:u[0-9a-fA-F]{0,3}|")?|')\Z""")
_OPEN_SECRET_FIELD = re.compile(
    rf"""(?i)(?P<name>{AUTHORIZATION_HEADER_NAME}|{_SECRET_NAMES}|\bbearer)"""
    r"""[\s"']*(?:(?P<separator>[:=])[\s"']*)?$"""
)
JsonStringState = Literal["outside", "value", "string", "escaped"]


def credential_literals(*values: str) -> tuple[str, ...]:
    """Include the forms a peer can echo in a rendered argument, JSON record or exception."""
    return tuple(dict.fromkeys(
        literal for value in values if value
        for literal in (value, repr(value)[1:-1], json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1])
    ))


def sensitive_name(name: str) -> bool:
    """Identify sensitive structured fields and vendor-prefixed headers."""
    cleaned = name.strip()
    if not cleaned:
        return False
    normalized = re.sub(r"[-_\s]+", "", cleaned).casefold()
    return (
        normalized in _NORMAL_NAMES
        or normalized.endswith("apikey")
        or _SENSITIVE_HEADER.search(cleaned) is not None
    )


def header_secrets(headers: str) -> Iterator[str]:
    """Recognize credentials even if the peer later prints just the header value."""
    for line in headers.splitlines():
        name, _, value = line.partition(":")
        value = value.strip()
        if value and sensitive_name(name):
            yield value
            if match := re.fullmatch(r"(\S+)\s+(.+)", value):
                if _AUTH_HEADER.search(name.strip()) or match[1].lower() in AUTH_SCHEMES:
                    yield match[2]


def json_string_state(text: str, state: JsonStringState, start: int, stop: int) -> JsonStringState:
    """Track only string boundaries in embedded JSON, without retaining its contents."""
    if state in ("outside", "value") and '"' not in text[start:stop]:
        trimmed = text[start:stop].rstrip(" \t")
        if not trimmed:
            return state
        return "value" if trimmed[-1] in "[{:,\r\n" else "outside"
    while start < stop:
        if state == "outside":
            opening = _JSON_VALUE_START.search(text, start, stop)
            if opening is None:
                break
            start = opening.end()
            state = "string" if text[start - 1] == '"' else "value"
        elif state == "value":
            gap = _JSON_SPACE.match(text, start, stop)
            assert gap is not None
            start = gap.end()
            if start < stop:
                state = "string" if text[start] == '"' else "outside"
                start += state == "string"
        elif state == "escaped":
            start += 1
            state = "string"
        else:
            boundary = _JSON_BOUNDARY.search(text, start, stop)
            if boundary is None:
                break
            start = boundary.end()
            if boundary[0] == "\\":
                state = "escaped"
            else:
                state = "outside" if boundary[0] == '"' else "value"
    return state


def _field_view(text: str, initial: JsonStringState) -> str:
    """Recognize JSON whitespace at raw offsets. Quoting and output use the original text."""
    if "\\" not in text:
        return text
    state = initial
    scanned = 0

    def space(match: re.Match[str]) -> str:
        nonlocal state, scanned
        state = json_string_state(text, state, scanned, match.start())
        scanned = match.start()
        if state != "string" or (match[0][1] == "u" and not chr(int(match[0][2:], 16)).isspace()):
            return match[0]
        return " " * len(match[0])

    return _ESCAPED_SPACE.sub(space, text)


@dataclass
class _DelimitedField:
    """Retain a field's syntax while dropping its whitespace and value."""

    name: str
    structured: bool
    separator: str
    quote: str | None = None
    embedded: bool = False
    pair: bool = False
    backslashes: int = 0

    @property
    def encoded(self) -> bool:
        return self.embedded or self.quote == '\\"'

    @property
    def output_quote(self) -> str:
        # A serialized pair needs its string delimiters. In prose the
        # enclosing JSON string already supplies the display boundary.
        return "" if self.encoded and not self.pair else self.quote or ""

    def consume(self, text: str, start: int = 0) -> int | None:
        spaces = _JSON_SPACE if self.structured else _HORIZONTAL_SPACE
        if not self.separator:
            whitespace = spaces.match(text, start)
            assert whitespace is not None
            start = whitespace.end()
            if start == len(text):
                return None
            if text[start] not in ":=":
                return start
            self.separator = text[start]
            start += 1
        if self.quote is None:
            whitespace = spaces.match(text, start)
            assert whitespace is not None
            start = whitespace.end()
            if start == len(text):
                return None
            self.quote = text[start] if self.structured and text[start] in _QUOTE_BOUNDARY else ""
            start += bool(self.quote)
        if not self.quote and not self.embedded:
            value = _COOKIE_VALUE.match(text, start)
            assert value is not None
            return value.end() if value.end() < len(text) else None
        # A JSON string owns its unescaped closing quote even when an
        # embedded header is malformed. Decode one escape layer for the
        # inner delimiter without buffering the string or its credential.
        boundaries = _NESTED_BOUNDARY if self.encoded else _QUOTE_BOUNDARY[self.quote]
        while boundary := boundaries.search(text, start):
            if boundary.start() != start:
                if self.embedded and not self.quote and self.backslashes % 2 == 1 and text[start] in "rn":
                    self.backslashes = 0
                    return start - 1
                self.backslashes = 0
            start = boundary.end()
            char = boundary[0]
            if char == "\\":
                self.backslashes = (self.backslashes + 1) % 4
                continue
            slashes, self.backslashes = self.backslashes, 0
            if self.encoded:
                if char in "\r\n" or (char == '"' and slashes % 2 == 0):
                    return boundary.start()
                slashes //= 2
            if char == self.quote[-1:] and slashes % 2 == 0:
                return boundary.end()
        if start < len(text):
            if self.embedded and not self.quote and self.backslashes % 2 == 1 and text[start] in "rn":
                self.backslashes = 0
                return start - 1
            self.backslashes = 0
        return None

    def redacted(self) -> str:
        if not self.separator:
            return self.name + " "
        quote = self.output_quote
        separator = self.separator.rstrip() + " "
        return f"{self.name}{separator}{quote}[redacted]{quote}"


def _delimited_fields(text: str, view: str, initial: JsonStringState) -> Iterator[tuple[int, int | None, _DelimitedField]]:
    """A label inside a quoted value or cookie cannot start another field."""
    start = scanned = 0
    state = initial
    while match := _DELIMITED_FIELD.search(view, start):
        position = match.start("quote") if match["quote"] else match.start()
        state = json_string_state(text, state, scanned, position)
        scanned = position
        embedded = state == "string"
        if match["pair"]:
            field = _DelimitedField(match["pair"], True, match["pair_sep"], match["pair_quote"],
                                    embedded=embedded, pair=True)
        elif match["quote"]:
            if embedded and (match["quote"] == '"' or match["bearer"] and text.startswith('"', match.end())):
                # A trailing scheme or lone apostrophe carries no value.
                start = match.end()
                continue
            field = _DelimitedField(match["field"] or match["bearer"], True,
                                    match["operator"] or match["gap"], match["quote"], embedded=embedded)
        else:
            name = match["quoted_name"] or match["line_name"]
            field = _DelimitedField(name, match["quoted_name"] is not None, match["separator"],
                                    embedded=embedded)
        end = field.consume(text, match.end())
        if match["array"] and end is not None:
            gap = _JSON_SPACE.match(text, end)
            assert gap is not None
            if text.startswith(",", gap.end()):
                start = match.end()
                continue
        yield match.start(), end, field
        if end is None:
            return
        start = end


_FieldPhase = Literal["separator", "auth_separator", "scheme", "bearer_scheme", "json_bearer", "value"]
_StreamSpan = tuple[int, int, re.Pattern[str] | _DelimitedField | None, _FieldPhase | None]


def _merge_stream_spans(spans: list[_StreamSpan]) -> list[_StreamSpan]:
    """A safe cut must be outside the entire chain of overlapping matches.

    Only unfinished fields carry a continuation and they all reach the end
    of the buffer. Keep the first one's delimiter when matches are nested.
    """
    merged: list[_StreamSpan] = []
    for span in sorted(spans, key=lambda item: item[0]):
        if not merged or span[0] >= merged[-1][1]:
            merged.append(span)
            continue
        start, end, continuation, phase = merged[-1]
        if continuation is None and phase is None:
            merged[-1] = (start, max(end, span[1]), span[2], span[3])
    return merged


class DiagnosticStream:
    """Bounded masking before stderr is retained or sent to the existing log.

    Keep enough raw overlap for captured secrets and field prefixes. Long
    credential values are masked once, then drained until their delimiter;
    ordinary long lines continue to be logged in full in bounded pieces.
    """

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        self.secrets = tuple(secret for secret in secrets if secret)
        self._keep = max([256, *(len(secret) for secret in self.secrets)])
        self._buffer = ""
        # A completed match can extend into the lookbehind needed by the
        # next read. Its raw suffix is for recognition only.
        self._published = 0
        self._json: JsonStringState = "value"
        self._pending_delimiter = ""
        self._continuation: re.Pattern[str] | _DelimitedField | None = None
        self._field_phase: _FieldPhase | None = None

    def add_secret(self, secret: str) -> None:
        if not secret or secret in self.secrets:
            return
        self.secrets += (secret,)
        self._keep = max(self._keep, len(secret))

    def _render(self, stop: int) -> str:
        if stop <= self._published:
            return ""
        text = self._buffer[:stop]
        if not self._published:
            return _diagnostic_text(text, self.secrets, self._json)
        # Match on both sides of the boundary, then emit only the new text.
        masked = next(_mask_fragments([text], self.secrets, display=False, cursor=self._published, initial=self._json))
        return _diagnostic_text(masked, (), json_string_state(text, self._json, 0, self._published))

    def _consume_pending(self, text: str, output: list[str], *, final: bool) -> str | None:
        """Advance an in-progress cross-chunk credential value. Return remaining text or None if still waiting."""
        if self._field_phase == "json_bearer":
            gap = _HORIZONTAL_SPACE.match(_field_view(text, self._json))
            assert gap is not None
            if gap.end():
                output.append(text[:gap.end()])
                text = text[gap.end():]
            if not text:
                return None
            self._field_phase = None
            if not text.startswith(('"', "'\"", '\\""')):
                output.append("[redacted]")
                self._field_phase = "value"
        if self._field_phase is not None:
            text, self._buffer = self._buffer + text, ""
            view = _field_view(text, self._json).lstrip()
            if self._field_phase in ("separator", "auth_separator"):
                view = re.sub(r"^[\s\"']*", "", view)
                if not view:
                    return None
                if view[0] in ":=":
                    self._field_phase = "scheme" if self._field_phase == "auth_separator" else "bearer_scheme"
                    view = view[1:].lstrip()
                else:
                    self._field_phase = None
            if self._field_phase in ("scheme", "bearer_scheme"):
                schemes = AUTH_SCHEMES if self._field_phase == "scheme" else ("bearer",)
                if not final and any(scheme.startswith(view.lower()) for scheme in schemes):
                    self._buffer = view
                    return None
                if (prefix := re.match(_AUTH_SCHEME + r"\s+", view, re.I)) and prefix[0].strip().lower() in schemes:
                    view = view[prefix.end():]
                    self._field_phase = "value"
                elif self._field_phase == "scheme":
                    # Non-Basic/Bearer authorization scheme (e.g. Token, Digest): mask until line/JSON end.
                    self._continuation = _DelimitedField("", False, ":", embedded=self._json == "string")
                    self._field_phase = None
                else:
                    self._field_phase = "value"
            text = text[len(text) - len(view):]
            if self._field_phase == "value":
                if not text:
                    return None
                if text[0] == '"' and self._json == "string":
                    self._continuation = None
                elif text.startswith('\\"'):
                    self._continuation = _DelimitedField("", True, "=", '\\"', embedded=self._json == "string")
                    text = text[2:]
                elif text[0] in "\"'":
                    self._continuation = _DelimitedField("", True, "=", text[0], embedded=self._json == "string")
                    text = text[1:]
                else:
                    self._continuation = re.compile(r"[^\s\"'&,}\]]*")
                self._field_phase = None
        if isinstance(self._continuation, _DelimitedField):
            field = self._continuation
            end = field.consume(text)
            if end is None and not final:
                return None
            if field.name:
                output.append(diagnostic_text(field.redacted(), secrets=self.secrets))
            text = text[end:] if end is not None else ""
            self._continuation = None
        elif self._continuation is not None:
            consumed = self._continuation.match(_field_view(text, self._json))
            assert consumed is not None
            self._json = json_string_state(text, self._json, 0, consumed.end())
            text = text[consumed.end():]
            if not text and not final:
                return None
            self._continuation = None
        return text

    def _collect_spans(self, *, final: bool) -> tuple[list[_StreamSpan], str, str]:
        buf = self._buffer
        size = len(buf)
        spans: list[_StreamSpan] = []
        for secret in self.secrets:
            start = buf.find(secret)
            while start >= 0:
                spans.append((start, start + len(secret), None, None))
                start = buf.find(secret, start + 1)
        known_spans = len(spans)
        view = _field_view(buf, self._json)
        for match in _OPEN_SECRET_FIELD.finditer(view):
            phase: _FieldPhase
            if _AUTH_HEADER.search(match["name"]):
                phase = "scheme" if match["separator"] else "auth_separator"
            elif match["name"].lower() == "bearer":
                if (match[0].rstrip().endswith('"')
                        and json_string_state(buf, self._json, 0, match.start()) == "string"):
                    continue
                phase = "value"
            else:
                phase = "bearer_scheme" if match["separator"] else "separator"
            spans.append((match.start(), size, None, phase))
        pending_scheme = ""
        for pattern, group, token_chars in (
            (_SECRETS, 0, r"[^\s\"'&,}\]]*"),
            (_BEARER, 0, r"[A-Za-z0-9._~+/=-]*"),
            (_KEY, 0, r"[A-Za-z0-9_-]*"),
            (_URL_AUTH, 0, ""),
            (_OPEN_URL_AUTHORITY, 0, r"[^\s/@]*"),
        ):
            target = view if pattern in (_SECRETS, _BEARER) else buf
            for match in pattern.finditer(target):
                start, end = match.span(group)
                if pattern is _SECRETS:
                    head = match[1].split(":", 1)[0].split("=", 1)[0].strip(" \t\"'")
                    auth = bool(_AUTH_HEADER.search(head))
                    schemes = AUTH_SCHEMES if auth else ("bearer",)
                    if end == size and any(s.startswith(match[2].lower()) for s in schemes):
                        pending_scheme = match[2]
                        spans.append((start, size, None, "scheme" if auth else "bearer_scheme"))
                        continue
                    if match[2].lower() in schemes and view[end:].isspace():
                        spans.append((start, size, None, "value"))
                        continue
                spans.append((start, end, re.compile(token_chars) if end == size and token_chars else None, None))
        fields = [
            (start, end if end is not None else size, field if end is None else None, None)
            for start, end, field in _delimited_fields(buf, view, self._json)
            if not final or field.separator
        ]
        if fields:
            starts = [field_span[0] for field_span in fields]
            public_spans = []
            for span in spans[known_spans:]:
                index = bisect_right(starts, span[0]) - 1
                if index < 0 or span[0] >= fields[index][1]:
                    public_spans.append(span)
            spans[known_spans:] = public_spans
            spans.extend(fields)
        return _merge_stream_spans(spans), pending_scheme, view

    def feed(self, text: str, *, final: bool = False) -> list[str]:
        return [display_text(part) for part in self._feed(text, final=final)]

    def _feed(self, text: str, *, final: bool) -> list[str]:
        output: list[str] = []
        # Hold back at most 5 trailing bytes if the read ends mid-escape or on a lone quote.
        text, self._pending_delimiter = self._pending_delimiter + text, ""
        if not final and (partial := _PARTIAL_DELIMITER.search(text, max(0, len(text) - 5))):
            text, self._pending_delimiter = text[:partial.start()], partial[0]
            if not text:
                return output
        remaining = self._consume_pending(text, output, final=final)
        if remaining is None:
            return output
        self._buffer += remaining
        while self._buffer:
            size = len(self._buffer)
            if not final and size <= self._keep:
                break
            cut = size if final else min(8192, size - self._keep)
            newline = self._buffer.rfind("\n", 0, cut)
            if newline >= 0:
                cut = newline + 1
            # Fast path: when no registered secret or trigger keyword exists in the buffer,
            # emit the safe prefix directly without running pattern scans twice.
            if (
                not any(secret in self._buffer for secret in self.secrets)
                and MAYBE_SENSITIVE.search(self._buffer) is None
            ):
                discard = cut if final else min(cut, size - self._keep)
                if not discard:
                    break
                if cut > self._published:
                    output.append(self._buffer[self._published:cut])
                self._json = json_string_state(self._buffer, self._json, 0, discard)
                self._published = max(self._published, cut) - discard
                self._buffer = self._buffer[discard:]
                continue
            spans, pending_scheme, view = self._collect_spans(final=final)
            if final and spans and (spans[-1][2] is not None or spans[-1][3] is not None):
                start, _, continuation, _ = spans[-1]
                replacement = (diagnostic_text(continuation.redacted(), secrets=self.secrets)
                               if isinstance(continuation, _DelimitedField) else "[redacted]")
                output.append(self._render(start) + replacement)
                self._published = 0
                self._buffer = ""
                break
            if crossing := next((span for span in spans if span[0] < cut < span[1]), None):
                start, end, continuing, field_phase = crossing
                if start:
                    cut = start
                elif end == size and (continuing is not None or field_phase is not None):
                    if (field_phase == "value" and self._json == "string"
                            and re.fullmatch(r"(?i)bearer[ \t]+", view)):
                        output.append(self._render(size))
                        field_phase = "json_bearer"
                    elif not isinstance(continuing, _DelimitedField):
                        output.append("[redacted]")
                    self._continuation = continuing
                    self._field_phase = field_phase
                    self._published = 0
                    self._json = (("string" if continuing.embedded else "outside")
                                  if isinstance(continuing, _DelimitedField)
                                  else json_string_state(self._buffer, self._json, 0, size))
                    self._buffer = pending_scheme if field_phase in ("scheme", "bearer_scheme") else ""
                    break
                else:
                    cut = end
            discard = cut if final else min(cut, size - self._keep)
            if not discard:
                break
            if cut > self._published:
                if not spans:
                    output.append(self._buffer[self._published:cut])
                elif rendered := self._render(cut):
                    output.append(rendered)
            self._json = json_string_state(self._buffer, self._json, 0, discard)
            self._published = max(self._published, cut) - discard
            self._buffer = self._buffer[discard:]
        return output


def diagnostic_text(text: str, *, secrets: tuple[str, ...] = ()) -> str:
    """Mask credential values without shortening or flattening local detail."""
    return display_text(_diagnostic_text(text, secrets, "value"))


def _mask_delimited_fields(text: str, initial: JsonStringState) -> str:
    chunks: list[str] = []
    cursor = 0
    for start, end, field in _delimited_fields(text, _field_view(text, initial), initial):
        if not field.separator:
            break
        chunks.extend((text[cursor:start], field.redacted()))
        cursor = end if end is not None else len(text)
    return "".join((*chunks, text[cursor:])) if chunks else text


def _mask_patterns(value: str, initial: JsonStringState) -> str:
    if MAYBE_SENSITIVE.search(value) is None:
        return value
    value = _mask_delimited_fields(value, initial)
    for pattern, group, replacement in ((_SECRETS, 2, "[redacted]"), (_BEARER, 0, "Bearer [redacted]")):
        view = _field_view(value, initial)
        parts: list[str] = []
        cursor = 0
        for match in pattern.finditer(view):
            parts.extend((value[cursor:match.start(group)], replacement))
            cursor = match.end()
        if parts:
            value = "".join((*parts, value[cursor:]))
    value = _KEY.sub("[redacted]", value)
    return _URL_AUTH.sub(r"\1[redacted]@", value)


def _diagnostic_text(text: str, secrets: tuple[str, ...], initial: JsonStringState) -> str:
    has_secret = any(secret and secret in text for secret in secrets)
    if not has_secret and MAYBE_SENSITIVE.search(text) is None:
        return text
    value = next(_mask_fragments([text], secrets, display=False, initial=initial)) if has_secret else text
    return _mask_patterns(value, initial)


def diagnostic_data(value: Any, *, secrets: tuple[str, ...], omit: str | None = None) -> Any:
    """Copy provider JSON without changing the event used for classification."""
    def copy(item: Any) -> Any:
        if isinstance(item, str):
            return diagnostic_text(item, secrets=secrets)
        if isinstance(item, list):
            if len(item) == 2 and isinstance(item[0], str) and sensitive_name(item[0]):
                return [copy(item[0]), "[redacted]"]
            return [copy(child) for child in item]
        if isinstance(item, dict):
            header = any(
                isinstance(name, str) and sensitive_name(name)
                for name in (item.get("name"), item.get("key"))
            )
            # Preserve literal names first. For keys that all need masking,
            # keep the last value under the original display name (ACP updates).
            used = set(item)
            renamed = {}
            for index, key in enumerate(reversed(item)):
                if key == omit:
                    continue
                masked = diagnostic_text(key, secrets=secrets)
                if key != masked:
                    renamed[key] = unique_display_label(key, index, used, projected=masked)
                    used.add(renamed[key])
            return {
                renamed.get(key, key): (
                    "[redacted]" if sensitive_name(key) or (header and key == "value") else copy(child)
                )
                for key, child in item.items() if key != omit
            }
        return item

    return copy(value)


def diagnostic_command(command: dict[str, Any], *, secrets: tuple[str, ...] = ()) -> dict[str, Any]:
    """Project opaque native diagnostics while retaining the submitted command identity."""
    return {**command, **{
        key: diagnostic_data(command[key], secrets=secrets)
        for key in ("local_command_run", "local_command_outcome") if key in command
    }}


def diagnostic_content(data: dict[str, Any]) -> dict[str, Any]:
    """Project saved diagnostics for both transcript reads and submission receipts."""
    fields = ("message", "code", "provider_code", "error_details", "error")
    safe = {**data, **{key: diagnostic_data(data[key], secrets=()) for key in fields if key in data}}
    compact = data.get("compact")
    if isinstance(compact, dict):
        saved = compact.copy()
        if isinstance(compact.get("reason"), str):
            saved["reason"] = diagnostic_text(compact["reason"])
        if isinstance(command := compact.get("native_command"), dict):
            saved["native_command"] = diagnostic_command(command)
        safe["compact"] = saved
    return safe


def history_diagnostics(row: Mapping[str, Any], *, encoded: bool = False) -> Mapping[str, Any]:
    """Filter only outward diagnostic copies. Keep input, answer and replay identities intact."""
    if row.get("type") not in ("result", "recovery", "error"):
        return row
    result = dict(row)
    for column in ("content", "tool_input"):
        original = row.get(column)
        if original is None:
            continue
        try:
            data = json.loads(original) if encoded else original
        except (ValueError, RecursionError):
            result[column] = diagnostic_text(original)
            continue
        safe: dict[str, Any] | str
        if column == "content" and isinstance(data, dict):
            safe = diagnostic_content(data)
        elif column == "tool_input" and isinstance(data, dict) and "provider_error" in data:
            safe = {**data, "provider_error": diagnostic_data(data["provider_error"], secrets=())}
        elif column == "content" and isinstance(data, str):
            safe = diagnostic_text(data)
        else:
            continue
        if safe != data:
            result[column] = json.dumps(safe) if encoded else safe
    return result


def exception_diagnostic(error: BaseException, *, secrets: tuple[str, ...] = ()) -> str:
    """Preserve the standard traceback and exception chain, masking credentials."""
    return diagnostic_text("".join(traceback.format_exception(error)), secrets=secrets)


_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f]")
_CONTROLS_AND_NEWLINES = re.compile(r"[\x00-\x08\x0a-\x1f]")
_Position = tuple[int, int]  # field index, character index


def _clean_field(text: str) -> str:
    return _CONTROLS.sub("", text).strip()


def _pattern_spans(text: str, initial: JsonStringState) -> Iterator[tuple[int, int]]:
    """Locate values while the labels and separators are still intact."""
    if MAYBE_SENSITIVE.search(text) is None:
        return
    view = _field_view(text, initial)

    def values(start: int, stop: int) -> Iterator[tuple[int, int]]:
        yield from merge(
            (m.span(2) for m in _SECRETS.finditer(view, start, stop)),
            (m.span(1) for m in _BEARER.finditer(view, start, stop)),
            (m.span() for m in _KEY.finditer(text, start, stop)),
            ((m.end(1), m.end() - 1) for m in _URL_AUTH.finditer(text, start, stop)),
        )

    cursor = 0
    for start, end, field in _delimited_fields(text, view, initial):
        if not field.separator:
            break
        yield from values(cursor, start)
        left = view.index(field.separator, start + len(field.name)) + 1
        if field.separator.isspace():
            while left < len(view) and view[left].isspace():
                left += 1
        cursor = right = end if end is not None else len(text)
        if quote := field.output_quote:
            left = text.index(quote, left) + len(quote)
            if end is not None and text.endswith(quote, left, end):
                right -= len(quote)
        yield left, right
    yield from values(cursor, len(text))


def _secret_spans(
    fields: list[str], secrets: tuple[str, ...], *, clean: bool, patterns: bool, initial: JsonStringState,
) -> Iterator[tuple[_Position, _Position]]:
    """Map matches back to the original fields before making any replacements."""
    hidden = _CONTROLS if patterns else _CONTROLS_AND_NEWLINES
    separator = "\n" if patterns else ""
    view = [hidden.sub("", s).strip() for s in fields] if clean else fields
    text = separator.join(view)
    starts = list(accumulate((len(s) + len(separator) for s in view), initial=0))
    offsets: dict[int, array[int]] = {}

    def locate(position: int) -> tuple[int, int]:
        index = bisect_right(starts, position) - 1
        offset = position - starts[index]
        if offset == len(view[index]):
            return index, len(fields[index])
        if view[index] == fields[index]:
            return index, offset
        if index not in offsets:
            raw = fields[index]
            visible = (i for i, char in enumerate(raw) if not hidden.fullmatch(char))
            first = next(i for i in visible if not raw[i].isspace())
            offsets[index] = array("I", [first])
            offsets[index].extend(visible)
        return index, offsets[index][offset]

    def matches(value: str) -> Iterator[tuple[_Position, _Position]]:
        start = text.find(value)
        while start >= 0:
            yield locate(start), locate(start + len(value) - 1)
            start = text.find(value, start + 1)

    if patterns:
        for start, end in _pattern_spans(text, initial):
            if end > start:
                yield locate(start), locate(end - 1)
    else:
        literals = {hidden.sub("", s) if clean else s for s in secrets} - {""}
        yield from merge(*(matches(value) for value in literals))


def _mask_fragments(fields: list[str], secrets: tuple[str, ...], *, display: bool, cursor: int = 0,
                    initial: JsonStringState = "value") -> Iterator[str]:
    """An exact value can overlap a label, or a pattern can match only a prefix."""
    spans = merge(*(_secret_spans(fields, secrets, clean=clean, patterns=patterns, initial=initial)
                    for clean in ([False, True] if display else [False]) for patterns in (False, True)))
    index = 0
    fragments: list[str] = []
    for (first, left), (last, right) in spans:
        if (first, left) < (index, cursor):
            index, cursor = max((index, cursor), (last, right + 1))
            continue
        if first != index:
            yield "".join(fragments) + fields[index][cursor:]
            yield from fields[index + 1:first]
            fragments = []
            cursor = 0
        fragments.extend((fields[first][cursor:left], "[redacted]"))
        index, cursor = last, right + 1
    if fields:
        yield "".join(fragments) + fields[index][cursor:]
        yield from fields[index + 1:]


def compose_diagnostic(fields: list[str], *, secrets: tuple[str, ...]) -> str | None:
    """Protect original values and values reconstructed by display cleanup."""
    masked = _mask_fragments(fields, secrets, display=True)
    cleaned = (_clean_field(diagnostic_text(part)) for part in masked)
    text = "\n".join(part for part in cleaned if part)
    return safe_diagnostic(diagnostic_text(text, secrets=secrets))


def safe_diagnostic(text: str | None, *, limit: int = 2000) -> str | None:
    """Keep the existing bounded, control-character-free UI diagnostic contract."""
    if not text:
        return None
    value = _clean_field(diagnostic_text(text))
    return value[:limit] + ("…" if len(value) > limit else "")
