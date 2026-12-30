"""Metadata-only client response windows, never server decoder timings.

See docs/implemented/codex-performance-monitor.md. Usage can be written after a tool
finishes: the last generated item, not the usage timestamp, ends the window.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from datetime import datetime
from typing import Any

from ..session_operations import is_utf8_text
from ..usage import count
from ..usage.measurement import Measurement
from .events import HarnessEvent

_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_PRIMITIVE = re.compile(r'(?:true|false|null|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)')
_TOKENS = dict.fromkeys(("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                         "output_tokens", "reasoning_output_tokens", "total_tokens"))
_PAYLOAD = {**dict.fromkeys(("type", "role", "thread_id", "turn_id", "response_id", "model", "effort", "service_tier", "time_to_first_token_ms")),
            "duration_ms": None, "usage": _TOKENS,
            # Validate snapshot keys so malformed metadata breaks the timing window.
            # Only token_usage_record supplies response counts.
            "info": {"last_token_usage": _TOKENS, "total_token_usage": _TOKENS}}
_FIELDS = {"type": None, "timestamp": None, "payload": _PAYLOAD}
_DECODER = json.JSONDecoder()
_INPUTS = {"function_call_output", "custom_tool_call_output", "local_shell_call_output", "tool_search_output", "agent_message"}


def _skip(text: str, position: int) -> int:
    """Skip opaque JSON without decoding strings, arguments or message bodies."""
    stack: list[str] = []
    while position < len(text):
        char = text[position]
        if char == '"':
            match = _STRING.match(text, position)
            if match is None:
                raise ValueError("incomplete string")
            position = match.end()
        elif char in "[{":
            stack.append("}" if char == "{" else "]")
            if len(stack) > 128:
                raise ValueError("metadata nesting")
            position += 1
        elif char in "]}":
            if not stack or stack.pop() != char:
                raise ValueError("invalid container")
            position += 1
        elif stack:
            position += 1
        else:
            match = _PRIMITIVE.match(text, position)
            if match is None:
                raise ValueError("invalid value")
            position = match.end()
        if not stack:
            return position
    raise ValueError("incomplete value")


def _project(text: str, fields: dict, position: int = 0) -> tuple[dict[str, Any], int]:
    while position < len(text) and text[position].isspace():
        position += 1
    if position >= len(text) or text[position] != "{":
        raise ValueError("expected object")
    position += 1
    result: dict[str, Any] = {}
    seen: set[str] = set()
    while position < len(text):
        while position < len(text) and text[position].isspace():
            position += 1
        if text[position:position + 1] == "}":
            return result, position + 1
        key, position = _DECODER.raw_decode(text, position)
        if not isinstance(key, str) or key in seen:
            raise ValueError("invalid metadata key")
        seen.add(key)
        while position < len(text) and text[position].isspace():
            position += 1
        if text[position:position + 1] != ":":
            raise ValueError("expected colon")
        position += 1
        while position < len(text) and text[position].isspace():
            position += 1
        if key not in fields:
            position = _skip(text, position)
        elif isinstance(fields[key], dict) and text[position:position + 1] == "{":
            result[key], position = _project(text, fields[key], position)
        elif text[position:position + 1] not in ("{", "["):
            result[key], position = _DECODER.raw_decode(text, position)
        else:
            if key == "service_tier":
                # Keep presence without retaining content. Context ignores non-strings,
                # while response accounting rejects an explicit malformed tier.
                result[key] = object()
            position = _skip(text, position)
        while position < len(text) and text[position].isspace():
            position += 1
        if text[position:position + 1] == "}":
            return result, position + 1
        if text[position:position + 1] != ",":
            raise ValueError("expected comma")
        position += 1
    raise ValueError("incomplete object")


def rollout_timestamp(value: object, now: float) -> float:
    if not isinstance(value, str):
        raise ValueError("Missing rollout timestamp")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("Missing rollout time zone")
    ts = stamp.timestamp()
    if not math.isfinite(ts) or ts > now:
        raise ValueError("Invalid rollout time")
    return ts


class CodexResponseMetrics:
    """One verified native turn; callers own file and subprocess identity."""

    def __init__(self, thread_id: str, turn_id: str, started: float) -> None:
        self.thread_id, self.turn_id, self.started = thread_id, turn_id, started
        self.model: str | None = None
        self.effort: str | None = None
        self.tier: str | None = None
        self._active = False
        self._start: float | None = None
        self._end: float | None = None
        self._next_start: float | None = None
        self._pending: tuple[Measurement, str, float] | None = None
        self._seen: set[str] = set()

    def feed_line(self, line: bytes, now: float) -> list[HarnessEvent]:
        try:
            obj, _ = _project(line.decode("utf-8"), _FIELDS)
            payload = obj.get("payload")
            if isinstance(payload, dict) and (payload.get("thread_id", self.thread_id) != self.thread_id
                                              or payload.get("turn_id", self.turn_id) != self.turn_id):
                return []
            ts = rollout_timestamp(obj.get("timestamp"), now)
            if ts < self.started or not isinstance(payload, dict):
                return []
            return self._feed(obj.get("type"), payload, ts)
        except (ValueError, KeyError, TypeError, AttributeError, UnicodeError, RecursionError, OverflowError):
            # A broken metadata record invalidates its window, not the turn.
            self.missing_boundary()
            return []

    def missing_boundary(self) -> None:
        """An oversized or unavailable record may hide an input boundary."""
        self._start = self._end = self._next_start = None

    def _reset(self, start: float | None) -> None:
        self._start, self._end, self._next_start, self._pending = start, None, None, None

    def _flush(self) -> list[HarnessEvent]:
        if self._pending is None:
            return []
        measurement, response_id, ts = self._pending
        output = measurement.output_tokens
        if not measurement.has_counts():
            self._reset(self._next_start or ts)
            return []
        end = self._end
        duration = (end - self._start) * 1000 if end is not None and self._start is not None and end > self._start else None
        raw: dict[str, Any] = {
            # Legacy response diagnostics only count samples with output.
            "kind": "codex_response" if output is not None else None, "model": self.model or "unknown",
            "native_thread_id": self.thread_id, "native_turn_id": self.turn_id,
            "response_id": response_id,
            "completed_at": end or ts, "output_tokens": output,
            "input_tokens": measurement.input_tokens, "cached_input_tokens": measurement.cache_read_tokens,
            "reasoning_tokens": measurement.reasoning_tokens,
            "effort": self.effort, "service_tier": self.tier,
            "timing_source": "client_response_window", "timing_status": "measured" if duration else "missing_boundary",
        }
        # A malformed reasoning subset invalidates legacy TPS. Personal usage
        # can still pair the observed output with its independent time window.
        elapsed = round(duration, 3) if output is not None and duration else None
        diagnostic_ms = elapsed
        if output is None or (raw["reasoning_tokens"] is not None and raw["reasoning_tokens"] > output):
            diagnostic_ms = None
            raw["timing_status"] = "invalid_usage"
        event = HarnessEvent(type="model_measurement", duration_ms=diagnostic_ms, raw=raw,
                             measurement=replace(measurement, response_ms=elapsed))
        self._reset(self._next_start or ts)
        return [event]

    def finish(self) -> list[HarnessEvent]:
        """Retain a completed response even when its native turn was interrupted."""
        return self._flush()

    def _feed(self, record_type: Any, payload: dict, ts: float) -> list[HarnessEvent]:
        kind = payload.get("type")
        if record_type == "event_msg" and kind == "task_started":
            if payload.get("turn_id") == self.turn_id:
                self._active = True
                self._reset(ts)
            return []
        if not self._active:
            return []
        if record_type == "turn_context":
            if payload.get("turn_id") != self.turn_id:
                return []
            model = payload.get("model")
            if isinstance(model, str) and 0 < len(model) <= 200:
                self.model = model
            for field, attribute in (("effort", "effort"), ("service_tier", "tier")):
                value = payload.get(field)
                if isinstance(value, str) and len(value) <= 100:
                    setattr(self, attribute, value)
            return []
        if record_type == "event_msg" and kind == "task_complete":
            events = self._flush()
            self._active = False

            def clock(value: object) -> float | None:
                if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e12:
                    return value
                return None

            ttft = clock(payload.get("time_to_first_token_ms"))
            duration = clock(payload.get("duration_ms"))
            if ttft is not None or duration is not None:
                timing = Measurement(
                    source_identity=json.dumps(["codex", self.thread_id, self.turn_id], separators=(",", ":")),
                    unit="turn", first_output_ms=ttft, turn_ms=duration,
                ) if payload.get("turn_id") == self.turn_id else None
                events.append(HarnessEvent(type="model_measurement", duration_ms=ttft, measurement=timing, raw={
                    "kind": "codex_turn_latency" if ttft is not None else None,
                    "model": self.model or "unknown", "completed_at": ts,
                    "native_thread_id": self.thread_id, "native_turn_id": self.turn_id,
                }))
            return events
        if record_type == "response_item":
            generated = kind == "reasoning" or (kind == "message" and payload.get("role") == "assistant") or (isinstance(kind, str) and kind.endswith("_call"))
            incoming = kind in _INPUTS or (kind == "message" and payload.get("role") in {"user", "system", "developer"})
            if generated:
                # Usage may precede items, or arrive after a tool result.
                # Close the previous response before its successor's items.
                events = self._flush() if self._next_start is not None else []
                if self._next_start is not None:
                    # Missing usage crossed a response boundary: assigning
                    # the next usage to this combined span would be a guess.
                    self.missing_boundary()
                self._end = ts
                return events
            elif incoming:
                events = self._flush()
                if self._end is None:
                    self._start = ts
                else:
                    self._next_start = ts
                return events
            return []
        if record_type != "token_usage_record":
            return []
        identifier = payload.get("response_id")
        if not isinstance(identifier, str) or not identifier or len(identifier) > 300 or identifier in self._seen:
            return []
        self._seen.add(identifier)
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return []
        if self._pending is not None:
            # Distinct usage without an intervening input is ambiguous.
            # Retain counts with missing timing rather than combine spans.
            self.missing_boundary()
            events = self._flush()
            self.missing_boundary()
        else:
            events = []
        # Turn context remains diagnostic only. It does not prove which model
        # served a response, nor whether a request for Fast was downgraded.
        model, tier = payload.get("model"), payload.get("service_tier")
        writes = usage.get("cache_write_input_tokens")
        reason = None
        if tier is not None and not (isinstance(tier, str) and 0 < len(tier) <= 100 and is_utf8_text(tier)):
            tier = None
            reason = "unsupported_tier"
        if writes is not None and count(writes) is None:
            reason = "invalid_counts"
        measurement = Measurement(
            source_identity=json.dumps(["codex", self.thread_id, self.turn_id, identifier], separators=(",", ":")),
            unit="response", model=model if isinstance(model, str) and 0 < len(model) <= 200 and is_utf8_text(model) else None,
            service_tier=tier,
            input_tokens=count(usage.get("input_tokens")), output_tokens=count(usage.get("output_tokens")),
            total_tokens=count(usage.get("total_tokens")), reasoning_tokens=count(usage.get("reasoning_output_tokens")),
            cache_read_tokens=count(usage.get("cached_input_tokens")), cache_write_tokens=count(writes),
            unpriced_reason=reason,
        )
        self._pending = (measurement, identifier, ts)
        return events
