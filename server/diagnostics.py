"""Credential masking for detailed local logs and bounded UI diagnostics."""

import re
import traceback
from array import array
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import merge
from itertools import accumulate
from typing import Any, Literal

SENSITIVE_NAMES = (
    "api key", "authorization", "proxy authorization", "cookie", "set cookie",
    "access token", "refresh token", "id token", "auth token", "bearer token",
    "password", "client secret", "secret", "token",
)
_SENSITIVE_FIELDS = {name.replace(" ", "") for name in SENSITIVE_NAMES}

_SECRET_NAMES = r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret|token)"
_AUTH_SCHEMES = ("basic", "bearer")
_AUTH_SCHEME = "(?:" + "|".join(_AUTH_SCHEMES) + ")"
_SECRETS = re.compile(
    r"(?i)(authorization[\s\"']*[:=][\s\"']*(?:" + _AUTH_SCHEME + r"\s+)?|"
    + _SECRET_NAMES + r"[\s\"']*[:=][\s\"']*(?:bearer\s+)?)(\[redacted\]|[^\s\"'&,}\]]+)"
)
_BEARER = re.compile(r"(?i)\bbearer\s+(\[redacted\]|[A-Za-z0-9._~+/=-]+)")
_KEY = re.compile(r"\b(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{8,}")
COOKIE_HEADER_NAME = r"\b(?:set[-_ ]?)?cookie\b"
_SENSITIVE_HEADER = re.compile(rf"(?:authorization|{COOKIE_HEADER_NAME}|{_SECRET_NAMES})$", re.I)
COOKIE_HEADER_VALUE = r"[^\r\n]*"
_COOKIE_VALUE = re.compile(COOKIE_HEADER_VALUE)
_DELIMITED_FIELD = re.compile(
    rf"""(?i)(?:(?P<quoted_name>(?P<key_quote>["']){COOKIE_HEADER_NAME}(?P=key_quote))[ \t\r\n]*"""
    rf"""|(?P<line_name>{COOKIE_HEADER_NAME})[ \t]*)(?P<separator>[:=]|\Z)"""
    rf"""|(?:(?P<field>(?P<auth>authorization)["']?|{_SECRET_NAMES}["']?)\s*(?P<operator>[:=])\s*"""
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
_JsonState = Literal["outside", "value", "string", "escaped"]


def _json_state(text: str, state: _JsonState, start: int, stop: int) -> _JsonState:
    """Track only string boundaries in embedded JSON, without retaining its contents."""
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


def _field_view(text: str, initial: _JsonState) -> str:
    """Recognize JSON whitespace at raw offsets. Quoting and output use the original text."""
    if "\\" not in text:
        return text
    state = initial
    scanned = 0

    def space(match: re.Match[str]) -> str:
        nonlocal state, scanned
        state = _json_state(text, state, scanned, match.start())
        scanned = match.start()
        if state != "string" or (match[0][1] == "u" and not chr(int(match[0][2:], 16)).isspace()):
            return match[0]
        return " " * len(match[0])

    return _ESCAPED_SPACE.sub(space, text)


# The first colon separates user and password. Leaving it in both
# character classes makes a missing @ repeatedly rescan the authority.
URL_USERINFO_PATTERN = r"(https?://)[^\s/@:]*:[^\s/@]*@"
_URL_AUTH = re.compile(URL_USERINFO_PATTERN, re.I)
# Until a URL authority closes, its text may still become userinfo. Retaining
# only a fixed suffix would publish a long password before its trailing @.
_OPEN_URL_AUTHORITY = re.compile(r"https?://[^\s/@]*$", re.I)
_OPEN_SECRET_FIELD = re.compile(
    r"(?i)(?P<name>authorization|" + _SECRET_NAMES + r"|\bbearer)"
    r"[\s\"']*(?:(?P<separator>[:=])[\s\"']*)?$"
)


@dataclass
class _DelimitedField:
    """Retain a field's syntax while dropping its whitespace and value."""

    name: str
    structured: bool
    separator: str
    quote: str | None = None
    embedded: bool = False
    backslashes: int = 0

    @property
    def encoded(self) -> bool:
        return self.embedded or self.quote == '\\"'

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
            self.backslashes = 0
        return None

    def redacted(self) -> str:
        if not self.separator:
            return self.name + " "
        quote = "" if self.encoded else self.quote or ""
        separator = self.separator.rstrip() + " "
        return f"{self.name}{separator}{quote}[redacted]{quote}"


def _delimited_fields(text: str, view: str, initial: _JsonState) -> Iterator[tuple[int, int | None, _DelimitedField]]:
    """A label inside a quoted value or cookie cannot start another field."""
    start = scanned = 0
    state = initial
    while match := _DELIMITED_FIELD.search(view, start):
        if match["quote"]:
            state = _json_state(text, state, scanned, match.start("quote"))
            scanned = match.start("quote")
            embedded = state == "string"
            if embedded and (match["quote"] == '"' or match["bearer"] and text.startswith('"', match.end())):
                # A trailing scheme or lone apostrophe carries no value.
                start = match.end()
                continue
            field = _DelimitedField(match["field"] or match["bearer"], True,
                                    match["operator"] or match["gap"], match["quote"], embedded=embedded)
        else:
            name = match["quoted_name"] or match["line_name"]
            state = _json_state(text, state, scanned, match.start())
            scanned = match.start()
            field = _DelimitedField(name, match["quoted_name"] is not None, match["separator"],
                                    embedded=state == "string")
        end = field.consume(text, match.end())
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
        self._json: _JsonState = "value"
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
        return _diagnostic_text(masked, (), _json_state(text, self._json, 0, self._published))

    def feed(self, text: str, *, final: bool = False) -> list[str]:
        output: list[str] = []
        # Never commit a long field prefix while the read ends halfway
        # through a JSON-encoded delimiter. One following character also
        # distinguishes a lone trailing quote from a credential opener.
        # The longest incomplete escape is a backslash, u and three digits.
        text, self._pending_delimiter = self._pending_delimiter + text, ""
        if not final and (partial := _PARTIAL_DELIMITER.search(text, max(0, len(text) - 5))):
            text, self._pending_delimiter = text[:partial.start()], partial[0]
            if not text:
                return output
        if self._field_phase == "json_bearer":
            # Retain ordinary JSON whitespace as it arrives. Only an actual
            # value following the scheme needs a replacement.
            gap = _HORIZONTAL_SPACE.match(_field_view(text, self._json))
            assert gap is not None
            if gap.end():
                output.append(text[:gap.end()])
                text = text[gap.end():]
            if not text:
                return output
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
                    return []
                if view[0] in ":=":
                    self._field_phase = "scheme" if self._field_phase == "auth_separator" else "bearer_scheme"
                    view = view[1:].lstrip()
                else:
                    self._field_phase = None
            if self._field_phase in ("scheme", "bearer_scheme"):
                # A scheme can be split at any character, even after a long gap.
                schemes = _AUTH_SCHEMES if self._field_phase == "scheme" else ("bearer",)
                if not final and any(scheme.startswith(view.lower()) for scheme in schemes):
                    self._buffer = view
                    return []
                if (prefix := re.match(_AUTH_SCHEME + r"\s+", view, re.I)) and prefix[0].strip().lower() in schemes:
                    view = view[prefix.end():]
                self._field_phase = "value"
            text = text[len(text) - len(view):]
            if self._field_phase == "value":
                if not text:
                    return output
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
                return output
            if field.name:
                output.append(diagnostic_text(field.redacted(), secrets=self.secrets))
            text = text[end:] if end is not None else ""
            self._continuation = None
        elif self._continuation is not None:
            consumed = self._continuation.match(_field_view(text, self._json))
            assert consumed is not None
            # Even discarded text can end halfway through a JSON escape.
            self._json = _json_state(text, self._json, 0, consumed.end())
            text = text[consumed.end():]
            if not text and not final:
                return output
            self._continuation = None
        self._buffer += text
        while self._buffer:
            size = len(self._buffer)
            if not final and size <= self._keep:
                break
            cut = size if final else min(8192, size - self._keep)
            newline = self._buffer.rfind("\n", 0, cut)
            if newline >= 0:
                cut = newline + 1
            spans: list[_StreamSpan] = []
            for secret in self.secrets:
                start = self._buffer.find(secret)
                while start >= 0:
                    spans.append((start, start + len(secret), None, None))
                    start = self._buffer.find(secret, start + 1)
            known_spans = len(spans)
            view = _field_view(self._buffer, self._json)
            for match in _OPEN_SECRET_FIELD.finditer(view):
                phase: _FieldPhase
                if match["name"].lower() == "authorization":
                    phase = "scheme" if match["separator"] else "auth_separator"
                elif match["name"].lower() == "bearer":
                    if (match[0].rstrip().endswith('"')
                            and _json_state(self._buffer, self._json, 0, match.start()) == "string"):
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
                for match in pattern.finditer(view if pattern in (_SECRETS, _BEARER) else self._buffer):
                    start, end = match.span(group)
                    if pattern is _SECRETS:
                        auth = match[1].lower().startswith("authorization")
                        schemes = _AUTH_SCHEMES if auth else ("bearer",)
                        # A literal can overlap the label before the scheme
                        # is complete. Let the normal value reader decide.
                        if end == size and any(s.startswith(match[2].lower()) for s in schemes):
                            pending_scheme = match[2]
                            spans.append((start, size, None, "scheme" if auth else "bearer_scheme"))
                            continue
                        if match[2].lower() in schemes and view[end:].isspace():
                            spans.append((start, size, None, "value"))
                            continue
                    spans.append((start, end, re.compile(token_chars) if end == size and token_chars else None, None))
            fields = [(start, end if end is not None else size, field if end is None else None, None)
                      for start, end, field in _delimited_fields(self._buffer, view, self._json) if not final or field.separator]
            if fields:
                starts = [field_span[0] for field_span in fields]
                public_spans = []
                for span in spans[known_spans:]:
                    index = bisect_right(starts, span[0]) - 1
                    if index < 0 or span[0] >= fields[index][1]:
                        public_spans.append(span)
                spans[known_spans:] = public_spans
                spans.extend(fields)
            spans = _merge_stream_spans(spans)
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
                    if isinstance(continuing, _DelimitedField):
                        self._json = "string" if continuing.embedded else "outside"
                    else:
                        self._json = _json_state(self._buffer, self._json, 0, size)
                    self._buffer = pending_scheme if field_phase in ("scheme", "bearer_scheme") else ""
                    break
                else:
                    cut = end
            if rendered := self._render(cut):
                output.append(rendered)
            # Never discard the overlap window to finish a chain of matches.
            # Even a chain spanning arbitrarily many reads keeps at most _keep.
            discard = cut if final else min(cut, size - self._keep)
            self._json = _json_state(self._buffer, self._json, 0, discard)
            self._published = max(self._published, cut) - discard
            self._buffer = self._buffer[discard:]
        return output


def _mask_delimited_fields(text: str, initial: _JsonState) -> str:
    chunks: list[str] = []
    cursor = 0
    for start, end, field in _delimited_fields(text, _field_view(text, initial), initial):
        if not field.separator:
            break
        chunks.extend((text[cursor:start], field.redacted()))
        cursor = end if end is not None else len(text)
    return "".join((*chunks, text[cursor:])) if chunks else text


def header_secrets(headers: str) -> Iterator[str]:
    """Recognize credentials even if the peer later prints just the header value."""
    for line in headers.splitlines():
        name, _, value = line.partition(":")
        value = value.strip()
        if value and _SENSITIVE_HEADER.search(name.strip()):
            yield value
            if match := re.fullmatch(r"(?i)(?:bearer|basic)\s+(.+)", value):
                yield match[1]


def diagnostic_text(text: str, *, secrets: tuple[str, ...] = ()) -> str:
    """Mask credential values without shortening or flattening local detail."""
    return _diagnostic_text(text, secrets, "value")


def _diagnostic_text(text: str, secrets: tuple[str, ...], initial: _JsonState) -> str:
    value = text
    if any(secret and secret in text for secret in secrets):
        value = next(_mask_fragments([text], secrets, display=False, initial=initial))
    value = _mask_delimited_fields(value, initial)
    # Normalize the Bearer separator before display cleanup removes controls.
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


def diagnostic_data(value: Any, *, secrets: tuple[str, ...], omit: str | None = None) -> Any:
    """Copy provider JSON without changing the event used for classification."""
    def sensitive(name: str) -> bool:
        return re.sub(r"[-_\s]", "", name).casefold() in _SENSITIVE_FIELDS

    def copy(item: Any) -> Any:
        if isinstance(item, str):
            return diagnostic_text(item, secrets=secrets)
        if isinstance(item, list):
            if len(item) == 2 and isinstance(item[0], str) and sensitive(item[0]):
                return [copy(item[0]), "[redacted]"]
            return [copy(child) for child in item]
        if isinstance(item, dict):
            name = item.get("name")
            header = isinstance(name, str) and sensitive(name)
            return {
                diagnostic_text(key, secrets=secrets): "[redacted]" if sensitive(key) or (header and key == "value")
                else copy(child)
                for key, child in item.items() if key != omit
            }
        return item

    return copy(value)


def exception_diagnostic(error: BaseException, *, secrets: tuple[str, ...] = ()) -> str:
    """Preserve the standard traceback and exception chain, masking credentials."""
    return diagnostic_text("".join(traceback.format_exception(error)), secrets=secrets)


_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f]")
_CONTROLS_AND_NEWLINES = re.compile(r"[\x00-\x08\x0a-\x1f]")
_Position = tuple[int, int]  # field index, character index


def _clean_field(text: str) -> str:
    return _CONTROLS.sub("", text).strip()


def _pattern_spans(text: str, initial: _JsonState) -> Iterator[tuple[int, int]]:
    """Locate values while the labels and separators are still intact."""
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
        left = view.index(field.separator, start) + 1
        if field.separator.isspace():
            while left < len(view) and view[left].isspace():
                left += 1
        cursor = right = end if end is not None else len(text)
        if field.quote and not field.encoded:
            left = text.index(field.quote, left) + 1
            if end is not None:
                right -= 1
        yield left, right
    yield from values(cursor, len(text))


def _secret_spans(
    fields: list[str], secrets: tuple[str, ...], *, clean: bool, patterns: bool, initial: _JsonState,
) -> Iterator[tuple[_Position, _Position]]:
    """Map matches back to the original fields before making any replacements.

    Field boundaries can split a value anywhere, including at its own newline.
    Ignore those separators in the search view only. Preserve raw delimiters
    outside matches for the subsequent header and Bearer rules.
    """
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
                    initial: _JsonState = "value") -> Iterator[str]:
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
