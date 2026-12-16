"""JSONL peer for offline subprocess and historical event fixtures."""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import replace
from typing import Any

from server.harness.codex import CODEX, _mcp_result_text
from server.harness.driver import ArgvDriver
from server.harness.events import ChildToolCall, HarnessEvent, SubagentUpdate
from server.harness.profile import EventParser, ParseOutput, RuntimeProfile

logger = logging.getLogger(__name__)


# What each collaboration tool is doing, in words a card can show.
_COLLAB_DESCRIPTIONS = {
    "spawn_agent": "starting",
    "wait": "working",
    "wait_agent": "working",
    "send_input": "given more input",
    "resume_agent": "resumed",
    "close_agent": "closing",
}

_COLLAB_STATUSES = {
    "pending_init": ("running", None),
    "running": ("running", None),
    "completed": ("completed", None),
    "failed": ("failed", None),
    "error": ("failed", None),
    "errored": ("failed", None),
    "interrupted": ("interrupted", "native_interrupted"),
    "shutdown": ("interrupted", "native_shutdown"),
    "not_found": ("unknown", "native_not_found"),
    "cancelled": ("cancelled", "native_cancelled"),
}


def _short_thread(thread_id: str) -> str:
    """Codex names a sub-agent by its thread uuid; the card shows a handle."""
    return f"agent {thread_id[:8]}" if thread_id else ""


def _provider_code(error: Any) -> str | None:
    if not isinstance(error, dict):
        return None
    code = error.get("codex_error_info") or error.get("code")
    if isinstance(code, str):
        return code
    if isinstance(code, dict) and len(code) == 1:
        return next(iter(code))
    return None


class CodexEventParser(EventParser):
    """Normalize `codex exec --json` into HarnessEvents. Holds the captured
    thread id (the resume id), surfaced early on `session_started`."""

    def __init__(self) -> None:
        self._captured_thread_id: str | None = None
        self._activity_last_item = -1
        self._activity_open_items: set[int] = set()
        self._activity_turn_started = False
        self._activity_schema_warned = False
        self._activity_web_items: dict[str, str] = {}
        self._activity_terminal = False
        self._started_at: float | None = None

    def begin_turn(self) -> None:
        self._started_at = time.monotonic()

    def _duration_ms(self) -> int | None:
        return round((time.monotonic() - self._started_at) * 1000) if self._started_at is not None else None

    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        kind = obj.get("type")

        if kind == "thread.started":
            tid = obj.get("thread_id")
            first = self._captured_thread_id is None
            self._captured_thread_id = tid
            if tid:
                return ParseOutput(
                    events=[HarnessEvent(type="session_started", session_id=tid)],
                    activity=first,
                )
            return ParseOutput()

        if kind == "turn.started":
            if self._started_at is None:
                self.begin_turn()
            first = not self._activity_turn_started
            self._activity_turn_started = True
            return ParseOutput(activity=first)

        if kind == "turn.completed":
            self._activity_open_items.clear()
            self._activity_terminal = True
            usage = obj.get("usage") or {}
            return ParseOutput(
                events=[
                    HarnessEvent(
                        type="result",
                        session_id=self._captured_thread_id,
                        cost=None,  # Codex reports tokens, not USD
                        num_turns=1,
                        duration_ms=self._duration_ms(),
                        raw={"usage": usage},
                    )
                ],
                end_of_stream=True,
            )

        if kind == "turn.failed":
            self._activity_open_items.clear()
            self._activity_terminal = True
            err = obj.get("error")
            msg = err if isinstance(err, str) else (
                (err or {}).get("message") if isinstance(err, dict) else None
            )
            return ParseOutput(
                events=[
                    HarnessEvent(
                        type="result",
                        session_id=self._captured_thread_id,
                        is_error=True,
                        duration_ms=self._duration_ms(),
                        error_code=_provider_code(err),
                        content=msg or "Turn failed",
                        raw=obj,
                    )
                ],
                end_of_stream=True,
            )

        if kind == "error":
            return ParseOutput(
                events=[
                    HarnessEvent(
                        type="error",
                        is_error=True,
                        content=obj.get("message") or obj.get("error") or "Unknown error",
                        error_code=_provider_code(obj),
                        raw=obj,
                    )
                ]
            )

        if kind in ("item.started", "item.updated", "item.completed"):
            item = obj.get("item")
            return ParseOutput(
                events=self._item_events(kind, obj), activity=self._item_activity(kind, item),
            )

        return ParseOutput(diagnostics=[(logging.DEBUG, f"Unhandled codex event type: {kind}")])

    def _item_activity(self, kind: str, item: Any) -> bool | None:
        if self._activity_terminal:
            return False
        if not isinstance(item, dict) or not isinstance(item.get("type"), str) or item["type"] not in {
            "reasoning", "agent_message", "mcp_tool_call", "command_execution",
            "collab_tool_call", "file_edit", "file_write", "file_read", "file_change",
            "web_search", "todo_list",
        }:
            return False
        # Updates carry no revision or event time. Keep rendering them, but
        # only provably new lifecycle events may extend the idle clock.
        if kind == "item.updated":
            return False
        identifier = item.get("id")
        # Codex 0.162 emits native Web identities alongside numeric item ids.
        # UUIDs have no ordering; track each lifecycle within this attempt.
        if item["type"] == "web_search" and isinstance(identifier, str) and identifier.startswith("exec-"):
            try:
                valid = str(uuid.UUID(identifier[5:])) == identifier[5:]
            except ValueError:
                valid = False
            if valid:
                previous = self._activity_web_items.get(identifier)
                if previous == "item.completed" or previous == kind:
                    return False
                self._activity_web_items[identifier] = kind
                return True
        number = identifier[5:] if isinstance(identifier, str) and identifier.startswith("item_") else ""
        ordinal = int(number) if len(number) <= 20 and number.isascii() and number.isdecimal() else None
        if ordinal is None or identifier != f"item_{ordinal}" or ordinal >= 2**64:
            if not self._activity_schema_warned:
                self._activity_schema_warned = True
                logger.warning("Codex stdout activity identity unsupported; using display activity")
            return None
        if ordinal > self._activity_last_item:
            self._activity_last_item = ordinal
            if kind == "item.started":
                self._activity_open_items.add(ordinal)
            return True
        if kind == "item.completed" and ordinal in self._activity_open_items:
            self._activity_open_items.remove(ordinal)
            return True
        return False

    def _collab_events(
        self, item: dict[str, Any], *, started: bool, completed: bool
    ) -> list[HarnessEvent]:
        """`collab_tool_call` → a tool call plus normalized sub-agent updates.

        Codex narrates multi-agent work as a sequence of tool calls against
        *child threads*: `spawn_agent` creates one, `wait` blocks on it,
        `send_input` talks to it. Several items therefore describe the same
        sub-agent. Its exact child thread is the task identity, and maps back
        to the spawning tool call for the card (native-subagents.md §3).
        """
        item_id = str(item.get("id") or "")
        tool = str(item.get("tool") or "agent")
        prompt = str(item.get("prompt") or "")
        raw_receivers = item.get("receiver_thread_ids")
        receivers = (
            [tid for tid in raw_receivers if isinstance(tid, str) and tid]
            if isinstance(raw_receivers, list) else []
        )
        states = item.get("agents_states")
        states = states if isinstance(states, dict) else {}

        events: list[HarnessEvent] = []
        spawning = tool == "spawn_agent"
        observes_children = tool in {"wait", "wait_agent", "close_agent"}
        continues_work = tool in {"send_input", "resume_agent"}
        accepted = completed and bool(item_id) and item.get("status") == "completed"
        state_targets = tuple(
            child for child, state in states.items()
            if isinstance(child, str) and child and isinstance(state, dict)
            and any(isinstance(value, str) and value for value in (state.get("status"), state.get("message")))
        ) if completed else ()
        call = ChildToolCall(item_id, f"subagent:{tool}", tuple(receivers), completed, state_targets)
        continuations = tuple(
            child for child in receivers
            if isinstance(state := states.get(child, {}), dict)
            and state.get("status") in (None, "", "pending_init", "running", "completed")
        ) if accepted and continues_work else ()

        # The tool call itself, so the transcript shows the work and the card
        # has something to attach to (Claude's `Task` is a real tool call;
        # this makes Codex's equivalent one too).
        if started:
            events.append(
                HarnessEvent(
                    type="tool_use",
                    tool_name=call.name,
                    tool_use_id=item_id,
                    tool_input={"prompt": prompt, "agents": receivers} if prompt or receivers else {},
                    opens_child=spawning,
                    opened_children=call.targets if spawning else (),
                    child_tool=call,
                    raw=item,
                )
            )
        tool_result = None
        if completed:
            done = [
                str(st.get("message") or "")
                for st in states.values()
                if isinstance(st, dict) and st.get("message")
            ]
            tool_result = HarnessEvent(
                type="tool_result",
                tool_name=call.name,
                tool_use_id=item_id,
                content="\n\n".join(done) if done else tool,
                is_error=item.get("status") == "failed",
                child_tool=call,
                opened_children=call.targets if spawning and accepted else (),
                continued_children=continuations,
                raw=item,
            )
            events.append(tool_result)

        for tid in dict.fromkeys(receivers):
            raw_state = states.get(tid)
            state = raw_state if isinstance(raw_state, dict) else {}
            raw_status = str(state.get("status") or "")
            status, stop_reason = _COLLAB_STATUSES.get(raw_status, ("unknown", None))
            unavailable = raw_status == "not_found" or status in {"failed", "interrupted", "cancelled"}
            if spawning and accepted and not raw_status:
                status = "running"
            status_observed = bool(raw_status) or (spawning and accepted) or tid in continuations
            if not spawning and not status_observed:
                continue
            events.append(
                HarnessEvent(
                    type="subagent",
                    child_tool=call,
                    opens_child=spawning,
                    opened_children=call.targets if spawning else (),
                    observes_child=observes_children or (completed and continues_work and unavailable),
                    subagent_status_observed=status_observed,
                    continues_child=tid in continuations,
                    subagent=SubagentUpdate(
                        task_id=tid,
                        tool_use_id=item_id if spawning else None,
                        status=status,
                        stop_reason=stop_reason,
                        name=_short_thread(tid),
                        description=_COLLAB_DESCRIPTIONS.get(tool, tool),
                        prompt=prompt if spawning else "",
                        summary=str(state.get("message") or ""),
                    ),
                    raw=item,
                )
            )
        if tool_result is not None:
            tool_result.observed_children = tuple(event.subagent.task_id for event in events if event.subagent is not None)
        return events

    def _item_events(self, kind: str, obj: dict[str, Any]) -> list[HarnessEvent]:
        item = obj.get("item")
        if not isinstance(item, dict):
            return []
        item_type = item.get("type")
        item_id = item.get("id")
        started = kind == "item.started"
        completed = kind == "item.completed"

        if item_type == "collab_tool_call":
            return self._collab_events(item, started=started, completed=completed)

        if item_type == "agent_message":
            text = item.get("text")
            if completed and text:
                return [HarnessEvent(type="text", content=text, raw=item)]
            return []

        if item_type == "reasoning":
            text = item.get("text")
            if completed and text:
                return [HarnessEvent(type="thinking", content=text, raw=item)]
            return []

        if item_type == "mcp_tool_call":
            server = item.get("server") or ""
            tool = item.get("tool") or ""
            tool_name = f"mcp__{server}__{tool}"
            if started:
                return [
                    HarnessEvent(
                        type="tool_use",
                        tool_name=tool_name,
                        tool_use_id=item_id,
                        tool_input=item.get("arguments") or {},
                        raw=item,
                    )
                ]
            if completed:
                err = item.get("error")
                return [
                    HarnessEvent(
                        type="tool_result",
                        tool_use_id=item_id,
                        content=(str(err) if err is not None else _mcp_result_text(item.get("result"))),
                        is_error=err is not None,
                        raw=item,
                    )
                ]
            return []

        if item_type == "command_execution":
            if started and item.get("command") is not None:
                return [
                    HarnessEvent(
                        type="tool_use",
                        tool_name="Bash",
                        tool_use_id=item_id,
                        tool_input={"command": item.get("command")},
                        raw=item,
                    )
                ]
            if completed:
                output = item.get("aggregated_output")
                if output is None:
                    output = item.get("output") or ""
                return [
                    HarnessEvent(
                        type="tool_result",
                        tool_use_id=item_id,
                        content=output,
                        is_error=item.get("exit_code") not in (0, None),
                        raw=item,
                    )
                ]
            return []

        if item_type in ("file_edit", "file_write", "file_read"):
            tool = {"file_edit": "Edit", "file_write": "Write", "file_read": "Read"}[item_type]
            if started and item.get("path") is not None:
                return [
                    HarnessEvent(
                        type="tool_use",
                        tool_name=tool,
                        tool_use_id=item_id,
                        tool_input={"file_path": item.get("path")},
                        raw=item,
                    )
                ]
            if completed:
                return [
                    HarnessEvent(
                        type="tool_result",
                        tool_use_id=item_id,
                        content=item.get("diff") or "File operation completed",
                        is_error=False,
                        raw=item,
                    )
                ]
            return []

        if item_type == "file_change":
            changes = item.get("changes")
            if kind == "item.completed" and isinstance(changes, list) and changes:
                summary = "\n".join(
                    f"{c.get('kind', 'change')}: {c.get('path', '')}" for c in changes
                )
                return [HarnessEvent(type="text", content=summary, raw=item)]
            return []

        return []


# Phrases Codex / the OpenAI backend emit when the stored ChatGPT auth has
# expired or been revoked (harness-credential-reauth.md §3). Codex surfaces
# these in `turn.failed` / `error` event text; we also scan its stderr.
_CODEX_AUTH_ERROR_PATTERNS = (
    "401 unauthorized",
    "error 401",
    "invalid authentication credentials",
    "invalid api key",
    "incorrect api key",
    "your authentication token has expired",
    "please run `codex login`",
    "please run codex login",
    "not logged in",
    # What a lapsed ChatGPT login actually says, verbatim, in `turn.failed`:
    # "Your access token could not be refreshed. Please log out and sign in
    # again." Without these the message only matched via the CLI's stderr
    # (which happens to carry a websocket "401 Unauthorized"), so the
    # structured error alone read as a generic failure and the user got no
    # Re-authorize prompt. Both phrases are auth-specific, per the note below.
    "access token could not be refreshed",
    "log out and sign in again",
    # NB: deliberately NOT a bare "unauthorized" / "token has expired" — those
    # appear in non-auth failures (an MCP/connector 401, a tool's "GitHub
    # Unauthorized") that escalate to a Codex `error`/`turn.failed`, and would
    # wrongly flag the harness credential dead. Patterns must be auth-specific.
)

class JsonlDriver(ArgvDriver):
    def __init__(self, profile: RuntimeProfile) -> None:
        super().__init__(profile, CodexEventParser())


CODEX_JSONL = replace(
    CODEX, new_driver=JsonlDriver, select_transport=None, native_input_transport=None,
    auth_error_patterns=_CODEX_AUTH_ERROR_PATTERNS, transient_error_codes=("server_overloaded",),
    can_steer=False, can_continue=False, can_compact=False, can_observe_context=False,
    inline_large_inputs=False, injects_memory_prompt=False, fork_copy=None, fork_cleanup=None,
)
