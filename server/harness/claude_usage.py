"""Claude stream-json result intervals, scoped to one driver process."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from ..usage import UsageGroup, count
from ..usage.measurement import Measurement
from .driver_host import DriverHost, ObservationBinding
from .events import HarnessEvent

if TYPE_CHECKING:
    from .claude_code import _ClaudeTask

# Bound the retained replay window and the fan-out of a single queue entry.
_MAX_SOURCES = 1024
_MAX_MODELS = 64


def _completed_at(value: object) -> float:
    if isinstance(value, str):
        try:
            written = datetime.fromisoformat(value)
            if written.tzinfo is not None:
                return written.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return time.time()


def _clock(value: object) -> float | None:
    if isinstance(value, (float, int)) and not isinstance(value, bool) and 0 <= value < 1e12:
        return value
    return None


@dataclass(frozen=True)
class _Tokens:
    ordinary: int | None
    read: int | None
    write: int | None
    output: int | None
    thinking: int | None
    short: int | None
    hourly: int | None

    @property
    def inputs(self) -> int | None:
        if self.ordinary is None or self.read is None or self.write is None:
            return None
        return count(self.ordinary + self.read + self.write)

    def same_counts(self, other: _Tokens) -> bool:
        return (self.ordinary, self.read, self.write, self.output) == (
            other.ordinary, other.read, other.write, other.output)

    def supplemented(self, main: _Tokens) -> _Tokens:
        # Only supplement the model proven to cover exactly the main loop.
        ttl = (main.short, main.hourly) if self.short is self.hourly is None else (self.short, self.hourly)
        return replace(self, short=ttl[0], hourly=ttl[1],
                       thinking=main.thinking if self.thinking is None else self.thinking)

    def measure(self, key: list[str], model: str | None, scope: str, tier: str | None) -> Measurement:
        if model is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/\[\]-]{0,199}", model):
            model = None
        return Measurement(
            source_identity=json.dumps(key), unit="result", model=model, scope=scope, service_tier=tier,
            input_tokens=self.inputs, output_tokens=self.output, reasoning_tokens=self.thinking,
            cache_read_tokens=self.read, cache_write_tokens=self.write,
            cache_write_5m_tokens=self.short, cache_write_1h_tokens=self.hourly,
        )


def _main(usage: dict[str, Any]) -> _Tokens:
    ttl = usage.get("cache_creation")
    details = usage.get("output_tokens_details")
    return _Tokens(
        count(usage.get("input_tokens")), count(usage.get("cache_read_input_tokens")),
        count(usage.get("cache_creation_input_tokens")), count(usage.get("output_tokens")),
        count(details.get("thinking_tokens")) if isinstance(details, dict) else None,
        count(ttl.get("ephemeral_5m_input_tokens")) if isinstance(ttl, dict) else None,
        count(ttl.get("ephemeral_1h_input_tokens")) if isinstance(ttl, dict) else None,
    )


def _increments(value: object, main: _Tokens) -> dict[str, _Tokens]:
    if not isinstance(value, dict) or len(value) > _MAX_MODELS:
        return {}
    parts: dict[str, _Tokens] = {}
    for name, part in value.items():
        if not isinstance(part, dict):
            return {}
        model = part.get("canonicalModel") or name
        if not isinstance(model, str) or not model or model in ("default", "haiku", "opus", "sonnet", "<synthetic>"):
            return {}
        tokens = _Tokens(
            count(part.get("inputTokens")), count(part.get("cacheReadInputTokens")),
            count(part.get("cacheCreationInputTokens")), count(part.get("outputTokens")),
            count(part.get("thinkingTokens")), count(part.get("cacheCreationEphemeral5mInputTokens")),
            count(part.get("cacheCreationEphemeral1hInputTokens")),
        )
        if tokens.inputs is None or tokens.output is None or parts.setdefault(model, tokens) != tokens:
            return {}
    # Even a well-formed delta cannot cover less than the bound main loop.
    for field in ("ordinary", "read", "write", "output"):
        known = getattr(main, field)
        if known is not None and sum(getattr(item, field) for item in parts.values()) < known:
            return {}
    return parts


def _tier(usage: dict[str, Any]) -> str | None:
    speed = usage.get("speed")
    tier = usage.get("service_tier")
    if speed == "fast":
        return "fast"
    if isinstance(tier, str) and tier:
        return tier if tier in ("standard", "priority", "fast") else "unknown"
    return None


@dataclass(frozen=True)
class _ChildSource:
    attempt: tuple[str, str]
    task: str
    tool: str | None
    run: str | None

    def belongs_to(self, task: _ClaudeTask) -> bool:
        if task.scope is None or task.scope.identity != self.attempt or task.task != self.task:
            return False
        if self.run is not None:
            return self.run == task.run and (not self.tool or self.tool == task.tool)
        # A task alias alone is not unique, even within one attempt.
        return self.tool is not None and self.tool == task.tool


_ChildState = Literal["observed", "foreground", "background"]


class ClaudeUsage:
    def __init__(self) -> None:
        self._next = 0
        self._seen: dict[str, None] = {}
        self._calls: set[tuple[tuple[str, str], str]] = set()
        # The parser owns identity. Its task object stays the same when
        # later accepted frames supply a missing run or tool ID.
        self._children: dict[_ClaudeTask, _ChildState] = {}
        self._settled: dict[_ClaudeTask, None] = {}
        self._partial_frames: dict[tuple[tuple[str, str], str, str, str], None] = {}
        self._outputs: set[_ChildSource] = set()
        self._notification_owner: ObservationBinding | None = None
        self._work_since_result = False
        self._mixed = False
        self._untracked = False

    def open_input(self) -> None:
        # The native delta spans results, not input writes. An earlier
        # contribution or a still-pending follow-up can overlap this root.
        self._mixed = self._work_since_result or self._untracked or bool(self._children or self._calls or self._outputs)
        self._work_since_result = True
        self._notification_owner = None

    def observe_held_work(self, binding: ObservationBinding | None) -> None:
        # An unlabelled response between inputs proves work, not ownership.
        # Only an independently linked notification can close it in isolation.
        self._work_since_result = True
        if binding is not None and binding is not self._notification_owner:
            self._mixed = True

    def unbound_child_work(self, *, reused: bool) -> None:
        # Before the first root there is no earlier input to mix with it.
        # Without an owner we cannot know when this work stops contributing.
        self._untracked = True
        self._mixed |= reused

    def agent_call(self, attempt: tuple[str, str], tool: str) -> None:
        # A task may not announce its native run until a later input.
        # Short tool IDs are only unique within the original attempt.
        if len(self._calls) < _MAX_SOURCES:
            self._calls.add((attempt, tool))
        else:
            self._untracked = True

    def _release_sources(self, child: _ClaudeTask) -> None:
        if child.scope and child.scope.identity and child.tool:
            self._calls.discard((child.scope.identity, child.tool))
        self._outputs = {output for output in self._outputs if not output.belongs_to(child)}

    def _settle(self, child: _ClaudeTask) -> None:
        del self._children[child]
        self._release_sources(child)
        self._settled[child] = None
        if len(self._settled) > _MAX_SOURCES:
            self._settled.pop(next(iter(self._settled)))

    def child_output(self, attempt: tuple[str, str], obj: dict[str, Any]) -> None:
        task, tool, run = obj.get("agent_id"), obj.get("parent_tool_use_id"), obj.get("run_id")
        if not isinstance(task, str) or not task:
            self._untracked = True
            return
        output = _ChildSource(attempt, task, tool if isinstance(tool, str) and tool else None,
                              run if isinstance(run, str) and run else None)
        # A late response still contributes to the interval in which it
        # arrived, but cannot make a completed task pending again.
        if any(output.belongs_to(item) for item in self._settled):
            return
        if len(self._outputs) < _MAX_SOURCES:
            self._outputs.add(output)
        else:
            self._untracked = True

    def task_update(self, child: _ClaudeTask, obj: dict[str, Any], *,
                    held: bool, written: bool) -> None:
        binding = child.scope
        assert binding is not None and binding.identity
        # The parser can fill in missing aliases on first delivery but
        # lose them on replay. Remember the native frame in that case,
        # without letting task traffic evict result UUIDs.
        frame_id = obj.get("uuid")
        if (obj["subtype"] != "task_started" and not obj.get("run_id") and not obj.get("tool_use_id")
                and isinstance(frame_id, str) and frame_id):
            key = (binding.identity, child.task, obj["subtype"], frame_id)
            if key in self._partial_frames:
                return
            self._partial_frames[key] = None
            if len(self._partial_frames) > _MAX_SOURCES:
                self._partial_frames.pop(next(iter(self._partial_frames)))
        # A later status can complete the identity even after settlement.
        # Release matching evidence without reopening the result interval.
        if child in self._settled:
            self._release_sources(child)
            return
        # After summary eviction a replay can have a new parser object.
        # Match its source before touching the interval. A terminal background
        # task can still be waiting for its independent notification result.
        if child not in self._children and obj.get("subtype") != "task_started":
            source = _ChildSource(binding.identity, child.task, child.tool, child.run)
            if (any(source.belongs_to(item) for item in self._settled)
                    or any(item.terminal and source.belongs_to(item) for item in self._children)):
                return
        if held:
            self.observe_held_work(binding)
        if child not in self._children and len(self._children) >= _MAX_SOURCES:
            self._untracked = True
            return
        state = self._children.setdefault(child, "observed")
        call = (binding.identity, child.tool or "")
        if state == "observed" and obj.get("subtype") == "task_started" and (written or call in self._calls):
            state = "foreground" if obj.get("is_backgrounded") is False else "background"
            self._children[child] = state
        if state != "observed":
            self._calls.discard(call)
        # Only an explicitly foreground task ends at its native terminal.
        # A background terminal can precede another model response.
        if state == "foreground" and child.terminal:
            self._settle(child)

    def record(self, io: DriverHost, obj: dict[str, Any], binding: ObservationBinding,
               root_model: str | None) -> None:
        result_id = obj.get("uuid")
        if (not binding.identity or not binding.usage or obj.get("local_command") is not None
                or count(obj.get("num_turns", 1)) in (None, 0)
                or not isinstance(result_id, str) or not result_id or result_id in self._seen):
            return

        index = count(obj.get("result_index"))
        expected = index == self._next
        contiguous = expected and not self._mixed
        origin = obj.get("origin")
        notification = isinstance(origin, dict) and origin.get("kind") == "task-notification"
        if isinstance(origin, dict):
            run = origin.get("runId")
            if not expected or not isinstance(run, str):
                return
            matches = [item for item, state in self._children.items()
                       if state == "background" and item.run == run and item.scope is binding]
            if len(matches) != 1:
                return
            self._settle(matches[0])
        else:
            # A missing native run cannot be retired by guessing which later
            # notification closed it. Only a fresh process clears that doubt.
            stats = obj.get("subagent_stats")
            started = sum(state == "background" and item.scope is binding
                          for item, state in self._children.items())
            if isinstance(stats, dict) and (count(stats.get("started_in_background")) or 0) > started:
                self._untracked = True
        # Only admitted native results own IDs. A skipped interval will
        # surface as an index gap without consuming a later valid UUID.
        self._seen[result_id] = None
        if len(self._seen) > _MAX_SOURCES:
            self._seen.pop(next(iter(self._seen)))
        if index is not None:
            self._next = max(self._next, index + 1)
        self._work_since_result = False
        if notification and (not contiguous or binding is not self._notification_owner):
            self._mixed = True
            return
        request, attempt = binding.identity
        key = ("claude-code", obj["session_id"], result_id)
        completed = _completed_at(obj.get("written_at"))

        samples: list[Measurement] = []
        duration, ttft = _clock(obj.get("duration_ms")), _clock(obj.get("ttft_ms"))
        if not notification and (duration is not None or ttft is not None):
            samples.append(Measurement(source_identity="turn", unit="turn",
                                       turn_ms=duration, first_output_ms=ttft))
        usage = obj.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        main = _main(usage)
        parts = _increments(obj.get("model_usage_since_last_result"), main) if contiguous else {}
        tier = _tier(usage)
        if not notification and parts:
            self._notification_owner = binding
        if not notification and not parts:
            fallback = main.measure(["main"], root_model, "main_only", tier)
            if fallback.has_counts():
                samples.append(fallback)
        # Establish which item accounts for the full main loop before
        # deciding that any other item can be priced independently.
        exact_main = None if notification else root_model
        if len(parts) == 1:
            exact_main = next(iter(parts))
        if not exact_main or exact_main not in parts or not parts[exact_main].same_counts(main):
            exact_main = None
        for index, (model, item) in enumerate(parts.items()):
            same = model == exact_main
            if same:
                item = item.supplemented(main)
            sample = item.measure(["model", model], model, "model_increment", tier if same else None)
            if sample.model is None:
                sample = replace(sample, source_identity=json.dumps(["unknown", index]))
            if exact_main is None and tier not in (None, "standard"):
                # Any of these rows could include the non-standard root.
                sample = replace(sample, unpriced_reason="unsupported_tier")
            samples.append(sample)
        if samples:
            event = HarnessEvent(type="model_measurement", result_measurements=UsageGroup(key, tuple(samples)),
                                 raw={"completed_at": completed})
            io.record_measurement(event, request_id=request, attempt_id=attempt, origin=binding)
