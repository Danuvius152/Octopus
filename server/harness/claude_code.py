"""The Claude Code runtime profile.

Everything Claude-specific lives here as data + collaborators referenced by
the `CLAUDE_CODE` `RuntimeProfile`: how to render a turn into a `claude
--print` command, how to normalize its stream-json output, the lean
one-shot call, the JSONL transcript codec (handoff/pull), and — wired in
Phase 4 with the credentials router — the OAuth login driver.

Ported faithfully from the former `backends/claude_code.py` (turn argv +
event normalization) and `schedule_ai.run_claude_oneshot` (one-shot). The
shared per-turn assembly (MCP selection, system-prompt composition,
working-dir absolutization) happens upstream in `assembly.py`, so
`build_turn_argv` only renders the already-neutral `TurnContext`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from ..aio import complete_cleanup
from ..backend_metadata import BACKEND_CREDENTIAL_STYLES
from ..context_models import (
    ContextObservation,
    ContextObservationKind,
    ContextReading,
    ContextSource,
)
from ..diagnostics import header_secrets
from ..runtime_records import ClaudeRecordSource
from ..session_operations import CompactResult, NativeCompactCommand
from .claude_usage import ClaudeUsage
from .driver import InputDispatch, InputTarget, SteerNotAccepted, StreamJsonDriver
from .driver_host import DriverHost, HostConnection, ObservationBinding
from .events import (
    HarnessCredential,
    HarnessEvent,
    HarnessOneshotError,
    SubagentUpdate,
)
from .fork import (
    ForkArtifact,
    ForkCheckpoint,
    ForkHooks,
    is_executable_native_session_id,
    require_executable_native_session_id,
    require_safe_native_session_id,
)
from .harness import Harness
from .input_history import read_complete_records
from .login import LoginMethod, OAuthCompletion, OAuthCredentialWriter
from .model_settings import ModelOption, ModelSettings
from .private_settings import PrivateSettings
from .profile import (
    EventParser,
    McpServerEntry,
    OneshotAdapter,
    OneShotContext,
    ParseOutput,
    RuntimeProfile,
    ToolPolicySupport,
    TurnContext,
)
from .registry import register

logger = logging.getLogger(__name__)

_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def model_settings(credential: HarnessCredential | None) -> ModelSettings:
    """Advertise CLI request levels; aliases may target third-party models."""
    return ModelSettings(
        models=[ModelOption(id=name, name=name, reasoning_efforts=list(_EFFORTS),
                            reasoning_effort_support="supported", service_tier_support="unsupported")
                for name in ("opus", "sonnet", "haiku")],
        reasoning_efforts=list(_EFFORTS),
    )


def _apply_effort(argv: list[str], env: dict[str, str], effort: str | None) -> None:
    if effort:
        argv += ["--effort", effort]
        # Claude prioritizes the environment over --effort. Override only this
        # child process so an explicit selection wins over the host default.
        env["CLAUDE_CODE_EFFORT_LEVEL"] = effort


# System-prompt addendum teaching the model about our in-process MCP tools
# (bg + ask). Appended via --append-system-prompt every turn so it survives
# --resume.
_OCTOPUS_SYSTEM_PROMPT = """\
== Octopus in-app tools ==

You have access to extra tools injected by the Octopus controller. \
They are first-class — call them whenever appropriate, not as a \
fallback.

[1] `mcp__bg__run(command, description?, idle_timeout_seconds?, timeout_seconds?)` — fire-and-forget a shell \
command that runs in the BACKGROUND across turns. Returns a task_id \
immediately. When the bg task finishes, Octopus injects a follow-up \
turn into this session with the captured output, and you respond \
then.

When to use bg_run vs Bash — bright lines, not heuristics:

  **Use bg_run unconditionally for any of these, no matter how fast \
you think it will be**: test suites (`pytest`, `bun run test`, \
`bun run test:e2e`, `vitest`, `cargo test`, etc.), builds \
(`bun run build`, `cargo build`, `npm run build`, `tsc`, …), \
package installs (`pip install`, `bun install`, `npm install`, …), \
sleeps, large fetches/curls, anything that hits the network with \
unpredictable latency, anything you'd start with `&` in a shell. \
For these, *never* reach for Bash — even synchronously. The \
Claude Code harness will auto-background long Bash commands and \
those often get killed silently with empty captured output, which \
wastes minutes and confuses the user. bg_run is the only safe path.

  **Use Bash only for**: definitely-sub-10s things — `ls`, \
`git status`, `git log -n 5`, a single Edit's verification grep, \
one quick file read, a config dump. If you find yourself piping \
through `| tail -N` because you expect lots of output, that's \
already the wrong call — switch to bg_run and let the chip render \
the full output.

Pattern when you use bg_run:
  1. Call `bg_run("the command", description="what it is")` — pass a \
short human description so the user's UI chip is informative.
  2. In your reply, tell the user briefly what you started ("Running \
the test suite in the background — I'll report back when it \
finishes.") — do NOT wait.
  3. End your turn. A new turn will arrive automatically with the \
result, prefixed `[bg-task-result]`. Treat that prefix as a signal it \
was auto-injected, not user-typed.

Related: `mcp__bg__cancel(task_id)` to abort a running task, and \
`mcp__bg__list()` to see recent bg tasks for this session (useful if \
the chat history is too long to scroll for the task_id).

Background commands stop by default after 60 seconds of silence following \
output. For long quiet tests or model calls, explicitly pass \
`idle_timeout_seconds=0`; a positive value sets this task's silence limit. \
`timeout_seconds` is a positive total time limit, default 1800 seconds. \
These task-level choices do not disable cancellation or the total limit.

[2] `mcp__ask__user(questions: list[QuestionSpec])` — ask the user \
one or more clarification questions and BLOCK until they answer. Use \
this whenever you'd otherwise have called the built-in \
`AskUserQuestion` tool — that built-in is DISABLED in this \
environment; this is its drop-in replacement.

Each question is `{question, header?, multiSelect?, options: \
[{label, description}]}` — same schema as the legacy tool. Pass 1-4 \
questions per call. 2-4 options per question (the UI auto-adds an \
"Other" free-text option). Returns the user's answers as a single \
formatted text string you can read like a tool result.

When to use it: when a real choice depends on the user (auth method, \
library pick, naming, scope decisions) AND there isn't an obviously \
right answer. Don't use it for things you can decide yourself or \
verify from the codebase. Don't use it as a substitute for \
ExitPlanMode.

[3] `mcp__ask_agent__ask(request, name=…, delegation_id=…, files=…)` \
— delegate work to another Octopus agent. Bimodal: pass `name` to \
start a fresh delegation under a target agent, or pass \
`delegation_id` (from a prior reply) to continue a previous \
delegation in the same child session — exactly one of the two must \
be set. Use a fresh delegation when another agent is better placed \
for the job (different skills, different tool access, a fresh \
context). Returns a `delegation_id` IMMEDIATELY; the other agent \
runs in the background and Octopus auto-injects a follow-up turn \
here when they reply — prefixed `[agent-reply:<name> delegation=<id>]` \
for a normal reply, `[agent-question:<name> delegation=<id> \
question_id=<qid>]` if they need an answer, or `[agent-error:<name> \
delegation=<id> reason=<r>]` on failure / cancel.

When the user says things like "ask <name> to …", "have <name> \
review …", "delegate this to <name>", or "get <name>'s take on …" \
— that is a direct call to invoke `mcp__ask_agent__ask`. Do not \
paraphrase the request yourself, do not try to do the other agent's \
work; just call the tool with `name="<them>"` and a self-contained \
`request` string (the other agent does NOT see this session's \
transcript — write the request as if briefing a teammate who walked \
in cold). Optionally pass `files=["…"]` to point them at specific \
files in this session's working directory.

Dispatch independent tasks first and continue work that needs no reply. \
When waiting, update the user and end your turn to release your slot. \
Before delivery, read each required `[agent-reply:…]`, even for a completed \
receipt. End the turn immediately after registering a ticket handoff.

When a `[agent-question:…]` turn arrives, decide: answer directly \
via `mcp__ask_agent__answer(delegation_id, choice)` if you know \
the answer; ask the user via `mcp__ask__user` if you don't; cancel \
via `mcp__ask_agent__cancel` as a last resort. The other agent \
never talks to anyone except you — questions and replies travel \
one hop, to the caller.

**Continuing the same line of work with the same agent** (review \
rounds, iterations on the same artifact, "now apply the same review \
to file Y") — don't omit the prior delegation_id and start over from \
scratch. Instead call `mcp__ask_agent__ask` again but pass the \
PRIOR `delegation_id` (and omit `name`): it reuses the same child \
session, so the other agent still has the previous turn in their \
transcript and can build on it without re-reading anything. Use the \
`name`-only form for fresh / unrelated / parallel work — multiple \
in-flight delegations to one target need separate sessions to run \
concurrently. Exactly one of (`name`, `delegation_id`) must be set.

Related: `mcp__ask_agent__cancel(delegation_id, work_id=…)` to stop \
one round, `mcp__ask_agent__list()` to see all active rounds and the \
latest 25 terminal rounds from this session.

[4] `mcp__schedule__create(prompt, cron=…|interval_seconds=…|run_at=…, name=…, timezone=…, in_session=True)` — give yourself a schedule. Octopus keeps it durably (it survives restarts) and sends you `prompt` as a new turn each time it fires, prefixed `[scheduled:<name> — <recurrence>]`.

When the user says "every morning…", "every Monday…", "check this hourly", "remind me in two hours", "from now on, at 9am…" — that is this tool, not something to promise and forget. You cannot stay awake between turns: a `sleep`, a bg task that waits, or "I'll check back later" are all ways of not doing it. Set the schedule.

Pass exactly one recurrence: `cron="0 9 * * 1-5"` (5-field crontab, the right choice for clock times), `interval_seconds=1800` (every N seconds, min 60), or `run_at="2026-09-22T15:00"` (once, then it deletes itself). Timezone defaults to the host's; pass `timezone` when the user names another. Write `prompt` self-contained — when it fires, this conversation's context is long gone and nobody is waiting to answer questions.

Related: `mcp__schedule__list()` (ids, next fire times — call it before changing anything), `mcp__schedule__update(schedule_id, enabled=False | cron=… | prompt=…)` (pausing is usually what "stop doing X for now" means), `mcp__schedule__delete(schedule_id)`."""


_AUTH_TOKENS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


def _apply_env_credential(argv: list[str], env: dict[str, str], credential: HarnessCredential | None) -> PrivateSettings | None:
    """Select one auth source for this invocation, including settings.env.

    Claude reloads settings after spawn, so environment injection alone cannot
    override host credentials. Keep the selected secret and clear competing
    sources in both places; no credential keeps the host's default behavior.
    The engine owns the private settings file; its secret never enters argv.
    """
    if credential is None:
        return None
    selected = {"api_key": "ANTHROPIC_API_KEY", "oauth": "CLAUDE_CODE_OAUTH_TOKEN"}[credential.auth_type]
    auth = {name: credential.secret if name == selected else "" for name in (
        *_AUTH_TOKENS,
        "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "ANTHROPIC_CUSTOM_HEADERS",
    )}
    env.update(auth)
    argv += ["--settings", "<private-settings>"]
    return PrivateSettings(len(argv) - 1, {"env": auth, "apiKeyHelper": ""})


# Where the prompt goes, and therefore what stdin is for. Referenced by both
def _render_subagents(defs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Octopus's sub-agent definitions as Claude Code's `--agents` JSON.

    Shape: `{"<name>": {"description": …, "prompt": …, "tools": [...],
    "model": …}}`. Entries without a name are dropped rather than sent as
    `""`, and empty optional fields are omitted so the CLI applies its own
    defaults instead of an explicit blank.
    """
    out: dict[str, dict[str, Any]] = {}
    for entry in defs:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        spec: dict[str, Any] = {
            "description": str(entry.get("description") or "").strip(),
            "prompt": str(entry.get("prompt") or "").strip(),
        }
        tools = entry.get("tools")
        if isinstance(tools, list) and tools:
            spec["tools"] = [str(t) for t in tools]
        model = entry.get("model")
        if model:
            spec["model"] = str(model)
        out[name] = spec
    return out


# The `system` subtypes Claude Code uses to narrate a sub-agent (`Task`) run.
# `task_updated` is the anonymous one — see `_task_event`.
_TASK_SUBTYPES = frozenset(
    {"task_started", "task_progress", "task_updated", "task_notification"}
)

# Inactive summaries and live claims have independent connection budgets.
_MAX_TRACKED_TASKS = 64
_MAX_ACTIVE_TASKS = 1024
_MAX_REPLAY_SOURCES = 3 * _MAX_ACTIVE_TASKS  # task, run and tool aliases on one connection
_MAX_TRACKED_INPUTS = 1024
_MAX_TRACKED_SOURCES = 1024
# Preserve the transcript proof budget for historical streams with large blocks.
_INPUT_HISTORY_LINE_BYTES = 48_933_548
_INPUT_HISTORY_TAIL_BYTES = 96 * 1024 * 1024

ClaudeSourceKey = tuple[str, str, str]

class ClaudeDriver(StreamJsonDriver):
    """Claude's stream-json input, including held turns and steering."""

    input_in_argv = False
    retains_retirement_output = True
    requests_process_hold = True

    def __init__(self, profile: RuntimeProfile, parser: EventParser | None = None) -> None:
        super().__init__(profile, parser if parser is not None else ClaudeEventParser())
        self._generation = str(uuid.uuid4())
        self._usage = ClaudeUsage()
        self._root_model: str | None = None
        self._session_id: str | None = None
        self._input_observations: dict[str, ObservationBinding | None] = {}
        self._source_observations: dict[ClaudeSourceKey, ObservationBinding | None] = {}
        self._assistant_frames: dict[tuple[str, str], None] = {}
        self._preview_frames: dict[tuple[str, str], None] = {}
        # One connection can learn its history after earlier anonymous results.
        # Their UUIDs remain consumed for the same bounded replay window.
        self._root_results: dict[str, None] = {}
        self._has_bound_root_results = False
        self._answer_group = 0
        self._answer_message_id: str | None = None
        self._answer_digest = hashlib.sha256()
        self._answer_has_text = False
        self._answer_has_tool = False
        self._answer_needs_stream = False
        self._answer_stream: str | None = None
        self._answer_stream_closed = False
        self._observation: ObservationBinding | None = None
        self._opening_id: str | None = None
        self._history_opening: tuple[str, str, str] | None = None
        self._history_working_dir = ""
        self._context_seq = 0
        self._sample: ContextObservation | None = None
        self._last_message_id: str | None = None
        self._message_ids: deque[str] = deque(maxlen=256)
        self._boundaries: deque[str] = deque(maxlen=256)
        self._compacting = False
        self._compact_started = False
        self._compact_items: list[str] = []
        self._compact_command: NativeCompactCommand | None = None
        self._compact_reason: str | None = None
        self._compact_terminal: str | None = None
        self._compact_host: DriverHost | None = None
        self._slash_commands: set[str] | None = None
        self._compact_binding_rejected = False

    def bind_launch(self, context: TurnContext, env: dict[str, str]) -> tuple[str, ...]:
        values = [env[name] for name in _AUTH_TOKENS if env.get(name)]
        values.extend(header_secrets(env.get("ANTHROPIC_CUSTOM_HEADERS", "")))
        return (*context.mcp_diagnostic_secrets(), *values)

    def begin_turn(self) -> None:
        super().begin_turn()
        self._root_model = None
        self._observation = None
        self._opening_id = None
        self._history_opening = None
        self._answer_group = 0
        self._answer_message_id = None
        self._answer_digest = hashlib.sha256()
        self._answer_has_text = False
        self._answer_has_tool = False
        self._answer_needs_stream = False
        self._answer_stream = None
        self._answer_stream_closed = False
        self._context_seq = 0
        self._sample = None
        self._last_message_id = None
        self._message_ids.clear()
        self._compacting = False
        self._compact_started = False
        self._compact_items.clear()
        self._compact_command = None
        self._compact_reason = None
        self._compact_terminal = None
        self._compact_host = None
        self._compact_binding_rejected = False

    async def begin_input(self, io: DriverHost, resume_id: str | None, *, operation: Literal["message", "compact"]) -> None:
        if resume_id is not None:
            resume_id = require_executable_native_session_id(resume_id, label="Claude resume_id")
        self._session_id = resume_id

    def installed_input_history(self, *, should_stop: Callable[[], bool] | None = None) -> str | None:
        session_id, opening = self._session_id, self._history_opening
        if not is_executable_native_session_id(session_id) or opening is None:
            return None
        input_id, text, working_dir = opening
        path = _claude_project_dir(working_dir) / f"{session_id}.jsonl"
        try:
            if any(isinstance(row, dict) and row.get("type") == "user" and row.get("uuid") == input_id
                   and row.get("sessionId") == session_id and row.get("isSidechain") is False
                   and row.get("message") == {"role": "user", "content": text}
                   for row in read_complete_records(path, _INPUT_HISTORY_LINE_BYTES,
                                                     tail_bytes=_INPUT_HISTORY_TAIL_BYTES, should_stop=should_stop)):
                if should_stop is not None and should_stop():
                    return None
                return session_id
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            pass
        return None

    async def start_input(self, io: DriverHost, context: TurnContext) -> None:
        self._history_working_dir = context.working_dir
        await self.send_input(io, context.prompt)

    async def start_compact(self, io: DriverHost, context: TurnContext) -> None:
        if not context.resume_id or context.resume_id != self._session_id or context.operation != "compact":
            raise ValueError("Compaction requires its exact original Claude history")
        if not self.compaction_available:
            raise ValueError("This Claude environment does not advertise native compact")
        self._history_working_dir = context.working_dir
        self._compact_host = io
        self._compact_command = NativeCompactCommand(input_uuid=str(uuid.uuid4()))
        await self.send_input(io, "/compact", input_id=self._compact_command.input_uuid)

    @property
    def steering_open(self) -> bool:
        return self._compact_command is None

    @property
    def compact_result(self) -> CompactResult:
        sent = (self._compact_command is not None and self._history_opening is not None
                and self._compact_command.input_uuid == self._history_opening[0])
        return CompactResult(effect="applied" if self._compact_items else "unknown"
            if sent and not self._confirmed_noop() else "not_applied",
            connection_generation=self._generation, thread_id=self._session_id,
            reason=self._compact_reason, item_ids=list(self._compact_items), native_command=self._compact_command)

    @property
    def compaction_available(self) -> bool:
        return self.profile.can_compact and (self._slash_commands is None or "compact" in self._slash_commands)

    def _confirmed_noop(self) -> bool:
        # The fixed producer did not demonstrate a successful no-op. This
        # conditional contract combines command/source/complete-stream proof
        # with the official command documentation's affirmative reason.
        return bool(self._compact_terminal == "completed" and self._compact_started and not self._compact_items
                    and self._slash_commands is not None and "compact" in self._slash_commands
                    and self._compact_host is not None and self._compact_host.protocol_stream_intact
                    and self._compact_reason == "Not enough messages to compact.")

    @property
    def native_terminal_status(self) -> str | None:
        return self._compact_terminal

    def _local_command(self, obj: dict[str, Any]) -> None:
        run, outcome = obj.get("local_command_run"), obj.get("local_command_outcome")
        if (not self._compact_started or self._compact_command is None or obj.get("session_id") != self._session_id
                or obj.get("parent_tool_use_id") or not isinstance(run, dict)
                or run.get("command") != "compact" or run.get("args") != ""
                or ("user_message_uuid" in obj or "user_message_uuids" in obj) and not self._matches_input(obj)):
            return
        previous = self._compact_command.local_command_outcome
        if previous is not None and previous.get("kind") == "failed":
            # Later command text or the outer success envelope cannot revoke
            # an already observed native failure of this original command.
            return
        self._compact_command = self._compact_command.model_copy(update={
            "local_command_run": run, "local_command_outcome": outcome if isinstance(outcome, dict) else None})
        message = obj.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            text = "\n".join(block["text"] for block in message["content"]
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str))
            self._compact_reason = text or self._compact_reason

    def _compact_end(self, obj: dict[str, Any], out: ParseOutput) -> None:
        local = self._compact_command.local_command_outcome if self._compact_command else None
        local_failed = isinstance(local, dict) and local.get("kind") == "failed"
        associated = self._matches_input(obj)
        recognized = associated and self._compact_started and self.compaction_available and obj.get("local_command") == "compact"
        success = recognized and obj.get("subtype") == "success" and not obj.get("is_error") and not local_failed
        if associated:
            self._compact_terminal = "completed" if success else "failed"
            reason = obj.get("result")
            if not isinstance(reason, str) or not reason:
                errors = obj.get("errors")
                reason = "\n".join(errors) if isinstance(errors, list) and all(isinstance(error, str) for error in errors) else None
            if isinstance(reason, str) and reason and (not local_failed or not self._compact_reason):
                self._compact_reason = reason
        else:
            diagnostic = "Native compaction terminal could not be associated with the original input."
            self._compact_reason = self._compact_reason or diagnostic
            out.events.insert(0, HarnessEvent(type="collection_error", is_error=True,
                content=diagnostic, error_code="native_compact_unassociated", raw=obj))
        for event in out.events:
            if event.type == "result":
                if not associated:
                    # Failure evidence has no permission to redirect the
                    # admitted history through the common result consumer.
                    event.session_id = None
                event.is_error = not success
                event.content = self._compact_reason
                if not success:
                    event.error_code = "native_compact_failed"

    async def send_input(self, io: DriverHost, text: str, *, input_id: str | None = None,
                         steering: bool = False) -> str:
        # Claude deduplicates command UUIDs. Every frame, including a held
        # process's next opening input, needs a fresh identity.
        scope = io.capture_business_input()
        input_id = input_id or str(uuid.uuid4())
        observation = self._observation or io.capture_observation(scope)

        def written() -> None:
            if self._observation is None:
                self._observation = observation
                self._usage.open_input()
                self._opening_id = input_id
                self._history_opening = (input_id, text, self._history_working_dir)
            original = self._input_observations.get(input_id, self._observation)
            self._input_observations[input_id] = self._observation if original is self._observation else None
            if len(self._input_observations) > _MAX_TRACKED_INPUTS:
                self._input_observations.pop(next(iter(self._input_observations)))

        line = json.dumps({
            "type": "user", "uuid": input_id, "parent_tool_use_id": None,
            "message": {"role": "user", "content": text},
        }) + "\n"
        if steering:
            def verify() -> None:
                if not self.steering_open or io.admission_closed_at is not None:
                    raise SteerNotAccepted("The original Claude input is closed")

            await io.write_steering_input(scope, line.encode(), verify=verify, on_write=written)
        else:
            await io.write_business_input(scope, line.encode(), on_write=written)
        return input_id

    async def steer(self, io: DriverHost, text: str, *, input_id: str | None,
                    target: InputTarget | None) -> InputDispatch:
        written = await self.send_input(io, text, input_id=input_id, steering=True)
        return InputDispatch(written, None, "accepted")  # Successful local write and drain.

    @staticmethod
    def _supplied_inputs(obj: dict[str, Any]) -> set[str] | None:
        if "user_message_uuid" not in obj and "user_message_uuids" not in obj:
            return None
        ids = obj.get("user_message_uuids")
        if "user_message_uuids" in obj and (not isinstance(ids, list) or not all(isinstance(x, str) and x for x in ids)):
            return set()
        supplied = set(ids or [])
        single = obj.get("user_message_uuid")
        if "user_message_uuid" in obj and single is not None and not isinstance(single, str):
            return set()
        if isinstance(single, str):
            supplied.add(single)
        return supplied

    def _matches_input(self, obj: dict[str, Any]) -> bool:
        supplied = self._supplied_inputs(obj)
        return bool(supplied and self._observation is not None and not obj.get("parent_tool_use_id")
                    and self._input_observation(obj, supplied) is self._observation)

    def _input_observation(self, obj: dict[str, Any], supplied: set[str]) -> ObservationBinding | None:
        if self._session_id is None or obj.get("session_id") != self._session_id:
            return None
        return self._written_observation(supplied)

    def _written_observation(self, supplied: set[str]) -> ObservationBinding | None:
        bindings = {self._input_observations.get(input_id) for input_id in supplied}
        return next(iter(bindings)) if len(bindings) == 1 else None

    @staticmethod
    def _source_keys(obj: dict[str, Any]) -> list[ClaudeSourceKey]:
        parent = obj.get("parent_tool_use_id")
        parent = parent if isinstance(parent, str) else ""
        keys: list[ClaudeSourceKey] = [("tool", "", parent)] if parent else []
        kind = obj.get("type")
        if kind == "assistant":
            agent = obj.get("agent_id")
            if parent and isinstance(agent, str) and agent:
                keys.append(("task", "", agent))
            message = obj.get("message")
            mid = message.get("id") if isinstance(message, dict) else None
            if isinstance(mid, str) and mid:
                keys.append(("message", parent, mid))
        elif kind == "stream_event":
            mid = obj.get("api_message_id")
            wire_event = obj.get("event")
            if mid is None and isinstance(wire_event, dict) and wire_event.get("type") == "message_start":
                message = wire_event.get("message")
                mid = message.get("id") if isinstance(message, dict) else None
            if isinstance(mid, str) and mid:
                keys.append(("message", parent, mid))
        elif kind == "system" and obj.get("subtype") in _TASK_SUBTYPES:
            for field, category in (("tool_use_id", "tool"), ("task_id", "task"), ("run_id", "task_run")):
                value = obj.get(field)
                if isinstance(value, str) and value:
                    keys.append((category, "", value))
        elif kind == "result":
            origin = obj.get("origin")
            run_id = origin.get("runId") if isinstance(origin, dict) and origin.get("kind") == "task-notification" else None
            if isinstance(run_id, str) and run_id:
                keys.append(("task_run", "", run_id))
        return keys

    def _remember_source(self, key: ClaudeSourceKey, binding: ObservationBinding) -> None:
        # A repeated native ID can confirm its source or make it ambiguous.
        # It cannot transfer an old observation to the newly active attempt.
        if self._source_observations.get(key, binding) is not binding:
            self._source_observations[key] = None
        else:
            self._source_observations[key] = binding
        # Keep task provenance separate from the rolling window. Even after
        # completion, a repeated short ID must remain ambiguous across inputs.
        pinned = self.parser.task_sources if isinstance(self.parser, ClaudeEventParser) else {}
        while len(self._source_observations) > _MAX_TRACKED_SOURCES + len(pinned):
            expired = next(source for source in self._source_observations if source not in pinned)
            del self._source_observations[expired]

    def _source_claims(self, obj: dict[str, Any], keys: list[ClaudeSourceKey]) -> set[ObservationBinding | None]:
        if self._session_id is None or obj.get("session_id") != self._session_id:
            return set()
        return {self._source_observations[key] for key in keys if key in self._source_observations}

    def _frame_claims(self, obj: dict[str, Any], keys: list[ClaudeSourceKey], *, task: bool,
                      binding: ObservationBinding | None) -> set[ObservationBinding | None]:
        claims = self._source_claims(obj, keys)
        if task:
            runs = [key for key in keys if key[0] == "task_run"]
            exact = self._source_claims(obj, runs)
            if exact:
                return exact
            # A held process may reuse both short IDs. Only the written
            # input and its own Agent call together disambiguate the tool.
            tool = obj.get("tool_use_id")
            if (binding and binding.identity and isinstance(tool, str)
                    and self._source_observations.get(("agent", binding.identity[1], tool)) is binding):
                return {binding}
            tools = self._source_claims(obj, [key for key in keys if key[0] == "tool"])
            if (runs or obj.get("subtype") == "task_started") and (
                    tools - {None} or runs and obj.get("subtype") == "task_started"):
                return tools  # A new run can reuse a task alias.
            # A notification can be the first frame to supply a legacy task's run ID.
        if claims - {None}:
            # An ambiguous alias contributes no owner. The remaining independent
            # claims must still agree before selecting an attempt.
            claims.discard(None)
        return claims

    def _is_held_observation(self, binding: ObservationBinding | None) -> bool:
        return self._opening_id is None or (binding is not None and binding is not self._observation)

    @staticmethod
    def _as_observation(out: ParseOutput, binding: ObservationBinding) -> ParseOutput:
        return ParseOutput(events=out.events, activity=False,
                           observations=dict.fromkeys(range(len(out.events)), binding))

    def _tool_results(
        self, obj: dict[str, Any], keys: list[ClaudeSourceKey], input_binding: ObservationBinding | None,
        connection: HostConnection | None,
    ) -> ParseOutput:
        out = super().receive(obj)
        if self._compact_command is not None:
            out.events.clear()
        for index, event in enumerate(out.events):
            block_key: ClaudeSourceKey = ("tool", "", event.tool_use_id or "")
            claims = self._source_claims(obj, [*keys, block_key])
            concrete = claims - {None}
            if (len(concrete) > 1 or input_binding is not None and concrete and input_binding not in concrete
                    or None in claims and input_binding is None):
                out.observations[index] = connection
            elif (binding := input_binding or next(iter(concrete), None)) is not None and self._is_held_observation(binding):
                out.observations[index] = binding
        return out

    def _remember_output_sources(
        self, obj: dict[str, Any], keys: list[ClaudeSourceKey], out: ParseOutput, binding: ObservationBinding | None,
    ) -> None:
        if self._session_id is None or obj.get("session_id") != self._session_id:
            return
        task = obj.get("type") == "system" and obj.get("subtype") in _TASK_SUBTYPES
        if task and not out.events:
            return
        assistant = obj.get("type") == "assistant"
        if assistant and self._is_held_observation(binding):
            self._usage.observe_held_work(binding)
        child_output = assistant and (obj.get("parent_tool_use_id") or obj.get("agent_id"))
        if binding is None and (task or child_output):
            self._usage.unbound_child_work(reused=self._has_bound_root_results)
        if binding is not None:
            if child_output and binding.identity:
                self._usage.child_output(binding.identity, obj)
            if task:
                # A written input can prove a task after its Agent call has
                # left the rolling window. Retain the merged tool binding too,
                # so a later reuse cannot become its only recorded owner.
                child = out.events[0].subagent
                if child and child.tool_use_id:
                    self._remember_source(("tool", "", child.tool_use_id), binding)
            for key in keys:
                if key[0] != "tool":
                    self._remember_source(key, binding)
        tool_binding = binding or (self._observation if self._opening_id is not None else None)
        for event in out.events:
            if event.type != "tool_use" or not event.tool_use_id:
                continue
            if tool_binding is not None:
                self._remember_source(("tool", "", event.tool_use_id), tool_binding)
                if (assistant and not child_output and tool_binding.identity
                        and event.tool_name in ("Read", "Glob", "Grep", "Bash")):
                    event.observation_source = ClaudeRecordSource(kind="claude", session_id=self._session_id)
            if event.tool_name in ("Agent", "Task"):
                if tool_binding and tool_binding.identity:
                    self._remember_source(("agent", tool_binding.identity[1], event.tool_use_id), tool_binding)
                # Later blocks of a root message can omit the input UUID.
                # receive() also resolves them by the already bound message ID.
                # A child tool alias or the active input alone is insufficient.
                root_block = assistant and not child_output and not self._is_held_observation(binding)
                if binding and binding.identity and (root_block or self._supplied_inputs(obj)):
                    self._usage.agent_call(binding.identity, event.tool_use_id)
                else:
                    self._usage.unbound_child_work(reused=self._has_bound_root_results)

    @property
    def _identity(self) -> tuple[str, str] | None:
        return self._observation.identity if self._opening_id is not None and self._observation is not None else None

    def _context_event(self, reading: ContextReading | None, model: str | None, message_id: str | None,
                       *, reading_source: ContextSource | None = None,
                       kind: ContextObservationKind = "sample", raw: dict[str, Any] | None = None) -> HarnessEvent:
        identity = self._identity
        assert identity is not None and self._session_id is not None
        self._context_seq += 1
        source = ContextSource(request_id=identity[0], attempt_id=identity[1],
            connection_generation=self._generation, native_turn_id=self._opening_id,
            native_sample_id=message_id, observation_seq=self._context_seq)
        return HarnessEvent(type="context_observation", raw=raw, context=ContextObservation(
            backend="claude-code", native_session_id=self._session_id, actual_model=model,
            source=source, reading=reading, reading_source=reading_source, kind=kind,
            compacting=self._compacting))

    def _input_sample(self, obj: dict[str, Any]) -> list[HarnessEvent]:
        if self._compact_command is not None or self._identity is None or not self._matches_input(obj):
            return []
        message = obj.get("message") or {}
        if not isinstance(message, dict):
            return []
        model, mid, usage = message.get("model"), message.get("id"), message.get("usage")
        if not isinstance(model, str) or not model or model == "<synthetic>":
            return []
        if model not in ("default", *self.profile.models):
            self._root_model = model if self._root_model in (None, model) else ""
        mid = mid if isinstance(mid, str) and mid else None
        if mid is not None and mid in self._message_ids and self._last_message_id != mid:
            return []
        if mid is not None and mid not in self._message_ids:
            self._message_ids.append(mid)
        self._last_message_id = mid
        if self._compacting:
            return []
        previous = self._sample
        if previous is not None and previous.actual_model != model:
            self._sample = None
        # A proven root model change is meaningful even without a usable
        # numeric reading. The Owner compares it to the durable prior sample,
        # including one restored before this host existed.
        if mid is None or not isinstance(usage, dict):
            return [self._context_event(None, model, mid)]
        values = [usage.get("input_tokens"), usage.get("cache_read_input_tokens", 0),
                  usage.get("cache_creation_input_tokens", 0)]
        if any(type(value) is not int or not 0 <= value <= 9007199254740991 for value in values):
            return [self._context_event(None, model, mid)]
        used = sum(values)
        if used > 9007199254740991:
            return [self._context_event(None, model, mid)]
        reading = ContextReading(used_tokens=used, basis="claude_last_request_input")
        if (previous is not None and previous.source.native_sample_id == mid
                and previous.actual_model == model and previous.reading == reading):
            return []
        event = self._context_event(reading, model, mid)
        self._sample = event.context
        return [event]

    def _complete_sample(self, obj: dict[str, Any]) -> list[HarnessEvent]:
        sample = self._sample
        if (self._compacting or sample is None or not self._matches_input(obj)
                or sample.actual_model in {"default", *self.profile.models}):
            return []
        models = obj.get("modelUsage")
        usage = models.get(sample.actual_model) if isinstance(models, dict) else None
        capacity = usage.get("contextWindow") if isinstance(usage, dict) else None
        if type(capacity) is not int or not 0 < capacity <= 9007199254740991:
            return []
        assert sample.reading is not None and sample.actual_model is not None
        reading = sample.reading.model_copy(update={"capacity_tokens": capacity, "capacity_basis": "runtime_model_window"})
        return [self._context_event(reading, sample.actual_model, sample.source.native_sample_id or "",
                                   reading_source=sample.source)]

    def _context_boundary(self, obj: dict[str, Any]) -> list[HarnessEvent]:
        if (self._identity is None or obj.get("session_id") != self._session_id
                or obj.get("parent_tool_use_id")
                or ("user_message_uuid" in obj or "user_message_uuids" in obj) and not self._matches_input(obj)):
            return []
        subtype = obj.get("subtype")
        if subtype == "status" and obj.get("status") == "compacting" and not self._compacting:
            self._sample = None
            self._compacting = True
            return [self._context_event(None, None, obj.get("uuid"), kind="compaction_started", raw=obj)]
        if subtype == "compact_boundary":
            identifier, metadata = obj.get("uuid"), obj.get("compact_metadata")
            if (not isinstance(identifier, str) or not identifier or identifier in self._boundaries
                    or not isinstance(metadata, dict) or metadata.get("trigger") not in {"auto", "manual"}):
                return []
            self._boundaries.append(identifier)
            if self._compact_command is not None and self._compact_started and metadata["trigger"] == "manual":
                self._compact_items.append(identifier)
            self._sample = None
            self._last_message_id = None
            self._compacting = False
            return [self._context_event(None, None, identifier, kind="compacted", raw=obj)]
        return []

    def _finish_context(self) -> list[HarnessEvent]:
        if not self._compacting or self._identity is None or self._session_id is None:
            return []
        self._compacting = False
        self._sample = None
        return [self._context_event(None, None, None,
            kind="compaction_finished" if self._confirmed_noop() else "invalidated")]

    def retirement_events(self, reason: str, *, reconcile: bool = False) -> list[HarnessEvent]:
        # This is observation of the original input, never another request.
        return self._finish_context()

    @staticmethod
    def _failure_diagnostic(io: DriverHost, obj: dict[str, Any]) -> str | None:
        errors = obj.get("errors")
        if isinstance(errors, list):
            if message := io.format_diagnostic(error for error in errors if isinstance(error, str)):
                return message
        result = obj.get("result")
        return io.format_diagnostic((result,)) if isinstance(result, str) else None

    def receive_frame(self, io: DriverHost, obj: dict[str, Any], *, raw: str | None = None) -> ParseOutput:
        previous = self.held_work
        opening = self._opening_id
        out = self.receive(obj, connection=io.connection)
        if self.held_work != previous:
            io.steering_changed()
        if out.end_of_stream and self._observation is not None:
            # Seal the native arrival before spending collection time on display.
            hold = any(event.type == "result" and not event.is_error for event in out.events)
            io.finish_process_attempt(self._observation, hold=hold)
        if (obj.get("type") == "result" and self._session_id and obj.get("session_id") == self._session_id
                and obj.get("parent_tool_use_id") is None):
            self._measure_result(io, obj, opening, out)
        if not out.end_of_stream:
            return out
        for event in out.events:
            if event.type == "error" and event.content:
                # A rejected api_retry can arrive before the first input write.
                # Preserve the parser's 401 explanation for classification.
                event.classification_text = event.content
                event.content = io.format_diagnostic((event.content,))
            elif (event.type == "result" and event.is_error and self._observation is not None
                  and self._compact_command is None):
                # Cleaning display text can join words that the original
                # frame never presented as a credential rejection.
                event.classification_text = ""
                event.content = self._failure_diagnostic(io, obj)
        return out

    def _measure_result(self, io: DriverHost, obj: dict[str, Any], opening: str | None, out: ParseOutput) -> None:
        supplied = self._supplied_inputs(obj)
        binding = None
        if (out.end_of_stream and self._compact_command is None and opening and supplied
                and opening in supplied and self._matches_input(obj) and obj.get("origin") is None):
            binding = self._observation
        elif (keys := self._source_keys(obj)):
            # A held result may also be routed by an input ID alone. Require
            # the independently admitted native run to agree with that route.
            task = self._source_observations.get(keys[0])
            if task is not None and out.observations.get(0) is task:
                binding = task
        if binding is not None:
            self._usage.record(io, obj, binding, self._root_model or None)

    def _init_session(self, obj: dict[str, Any], supplied: set[str] | None) -> ParseOutput | None:
        sid = obj.get("session_id")
        if supplied is not None and (self._opening_id is None or self._opening_id not in supplied
                or self._written_observation(supplied) is not self._observation or obj.get("parent_tool_use_id")):
            return ParseOutput(activity=False)
        if self._compact_command is not None and sid != self._session_id:
            # A contradictory resume invalidates the command's original history.
            self._compact_binding_rejected = True
            self._compact_reason = "Claude resumed a different native session; compaction effects are unconfirmed."
            return ParseOutput(events=[*self._finish_context(), HarnessEvent(type="result", is_error=True,
                content=self._compact_reason, error_code="native_history_changed", raw=obj)], end_of_stream=True)
        if self._session_id is None and is_executable_native_session_id(sid):
            self._session_id = sid
        commands = obj.get("slash_commands")
        if sid == self._session_id and isinstance(commands, list) and all(isinstance(x, str) for x in commands):
            self._slash_commands = set(commands)
        return None

    def _remember_root_result(self, key: str | None) -> None:
        if key is not None:
            self._root_results[key] = None
            if len(self._root_results) > _MAX_TRACKED_SOURCES:
                self._root_results.pop(next(iter(self._root_results)))

    @property
    def can_reuse_connection(self) -> bool:
        return not isinstance(self.parser, ClaudeEventParser) or not self.parser.retire_after_drain

    @property
    def held_work(self) -> tuple[ObservationBinding, object] | None:
        return self.parser.held_work if isinstance(self.parser, ClaudeEventParser) else None

    def _parse_task(self, obj: dict[str, Any], binding: ObservationBinding | None) -> ParseOutput:
        written = self._supplied_inputs(obj) is not None
        out, task = cast(ClaudeEventParser, self.parser)._task_event(
            obj["subtype"], obj, scope=binding, written_input=written)
        if (task is not None and binding is not None and binding.identity
                and self._session_id is not None and obj.get("session_id") == self._session_id):
            self._usage.task_update(task, obj, held=self._is_held_observation(binding), written=written)
        # A competing start can contradict a pinned short ID even without a
        # session label. Mark the route ambiguous without needing another
        # replay slot. A progress update alone does not prove another start.
        if (binding is None and obj["subtype"] == "task_started" and out.events
                and (child := out.events[0].subagent) is not None):
            short_ids: list[ClaudeSourceKey] = [("task", "", child.task_id)]
            if child.tool_use_id:
                short_ids.append(("tool", "", child.tool_use_id))
            for key in short_ids:
                if key in self._source_observations:
                    self._source_observations[key] = None
        return out

    def _observe_answer_stream(self, obj: dict[str, Any], out: ParseOutput) -> None:
        if self._identity is None or self._session_id is None or obj.get("session_id") != self._session_id:
            return
        event = obj.get("event")
        if not isinstance(event, dict):
            return
        if event.get("type") == "message_start":
            message = event.get("message")
            identifier = message.get("id") if isinstance(message, dict) else None
            self._answer_stream = (identifier if isinstance(identifier, str) and identifier
                                   and obj.get("api_message_id", identifier) == identifier else None)
            self._answer_stream_closed = False
        elif (event.get("type") == "message_stop" and self._answer_stream is not None
              and obj.get("api_message_id") == self._answer_stream):
            self._answer_stream_closed = True
        for preview in out.events:
            if preview.type == "text_delta":
                identifier = obj.get("api_message_id")
                preview.answer_source = ClaudeRecordSource(kind="claude", session_id=self._session_id,
                    message_id=identifier if isinstance(identifier, str) and identifier else None)

    def _answer_text(self, obj: dict[str, Any], out: ParseOutput, *, bound: bool, historical: bool = False) -> None:
        if self._session_id is None or obj.get("session_id") != self._session_id:
            return
        message = obj.get("message")
        identifier = message.get("id") if isinstance(message, dict) else None
        message_id = identifier if isinstance(identifier, str) and identifier else None
        child = bool(obj.get("parent_tool_use_id"))
        agent_id = obj.get("agent_id")
        source = ClaudeRecordSource(kind="claude", session_id=self._session_id, message_id=message_id,
            agent_id=agent_id if child and isinstance(agent_id, str) and agent_id else None)
        if not child and not historical:
            if message_id is None or message_id != self._answer_message_id:
                self._answer_group += 1
                self._answer_message_id = message_id
                self._answer_digest = hashlib.sha256()
                self._answer_has_text = self._answer_has_tool = False
                self._answer_needs_stream = False
            self._answer_has_tool |= any(event.type == "tool_use" for event in out.events)
            self._answer_needs_stream |= not bound or message_id is None
        for event in out.events:
            if event.type != "text":
                continue
            event.answer_source = source
            if child:
                event.text_purpose = "child"
            elif not historical and not self._answer_has_tool and self._answer_message_id is not None:
                assert event.content is not None
                if self._answer_has_text:
                    self._answer_digest.update(b"\n\n")
                self._answer_digest.update(event.content.encode())
                self._answer_has_text = True
                event.answer_group = self._answer_group

    def _answer_result(self, obj: dict[str, Any], out: ParseOutput, *, bound: bool) -> None:
        if self._session_id is None or obj.get("session_id") != self._session_id:
            return
        body = obj.get("result")
        for event in out.events:
            if event.type != "result":
                continue
            # Captured wire frames can omit the input UUID on final assistant
            # messages. A complete native message and its matching bound
            # result certify the stored text together.
            message_id = self._answer_message_id
            complete_stream = message_id is not None and self._answer_stream == message_id and self._answer_stream_closed
            if (bound and not event.is_error and obj.get("subtype") == "success" and isinstance(body, str)
                    and (not self._answer_needs_stream or complete_stream) and not self._answer_has_tool
                    and hashlib.sha256(body.encode()).digest() == self._answer_digest.digest()):
                event.answer_group = self._answer_group
                if message_id is not None and self._observation is not None:
                    self._remember_source(("message", "", message_id), self._observation)
            event.answer_source = ClaudeRecordSource(kind="claude", session_id=self._session_id,
                message_id=message_id if event.answer_group is not None else None)

    def receive(self, obj: dict[str, Any], *, connection: HostConnection | None = None) -> ParseOutput:
        if self._compact_binding_rejected:
            return ParseOutput(activity=False)
        kind = obj.get("type")
        sid = obj.get("session_id")
        # Even unlabelled legacy frames must respect the connection's history.
        # Compaction reports contradictory history as an unconfirmed effect.
        if self._compact_command is None and sid is not None and sid != "":
            if not is_executable_native_session_id(sid) or self._session_id is not None and sid != self._session_id:
                return ParseOutput(activity=False)
        supplied = self._supplied_inputs(obj)
        if kind == "system" and obj.get("subtype") == "init":
            if (rejected := self._init_session(obj, supplied)) is not None:
                return rejected
        frame_id = obj.get("uuid")
        result_key = None
        background_result = False
        if kind == "result":
            origin = obj.get("origin")
            background_result = isinstance(origin, dict) and origin.get("kind") == "task-notification"
            if not background_result and not obj.get("parent_tool_use_id") and isinstance(frame_id, str) and frame_id:
                result_key = frame_id
                if result_key in self._root_results:
                    return ParseOutput(activity=False)
        keys = self._source_keys(obj)
        task = kind == "system" and obj.get("subtype") in _TASK_SUBTYPES
        binding = self._input_observation(obj, supplied) if supplied is not None else None
        claims = self._frame_claims(obj, keys, task=task, binding=binding)
        if supplied is not None:
            root_output = kind in {"assistant", "stream_event"} and not obj.get("parent_tool_use_id")
            if (binding is None or task and claims - {None, binding}
                    or root_output and claims - {binding}):
                return ParseOutput(activity=False)
        # Before falling back to short IDs, isolate a competing native run.
        # Its observations may affect drain but cannot update the first card.
        if task and isinstance(self.parser, ClaudeEventParser):
            run = obj.get("run_id")
            if (isinstance(run, str) and run and ("task_run", "", run) not in self._source_observations
                    and self.parser.competing_run(obj, run, binding)):
                out = self._parse_task(obj, None)
                self._remember_output_sources(obj, keys, out, None)
                return ParseOutput(activity=False)
        if kind == "user":
            return self._tool_results(obj, keys, binding, connection)
        if supplied is None and claims:
            if len(claims) != 1 or None in claims:
                return ParseOutput(activity=False)
            binding = next(iter(claims))
        if (kind in {"assistant", "stream_event"} and self._session_id is not None and obj.get("session_id") == self._session_id
                and isinstance(frame_id, str) and frame_id):
            # Frequent previews have their own window so they cannot evict
            # the accepted identities of completed assistant frames.
            frames = self._assistant_frames if kind == "assistant" else self._preview_frames
            frame_key = self._session_id, frame_id
            if frame_key in frames:
                return ParseOutput(activity=False)
            frames[frame_key] = None
            if len(frames) > _MAX_TRACKED_SOURCES:
                frames.pop(next(iter(frames)))
        if binding is not None and self._is_held_observation(binding):
            if kind in {"assistant", "result"} or task:
                self._remember_root_result(result_key)
                out = self._parse_task(obj, binding) if task else super().receive(obj)
                if kind == "assistant":
                    self._answer_text(obj, out, bound=True, historical=True)
                self._remember_output_sources(obj, keys, out, binding)
                return self._as_observation(out, binding)
            return ParseOutput(activity=False)
        awaiting_input = self._opening_id is None and bool(self._input_observations)
        if awaiting_input:
            self._remember_root_result(result_key)
        if kind == "result" and awaiting_input and self._observation is not None:
            return self._as_observation(super().receive(obj), self._observation)
        if kind == "result" and (obj.get("parent_tool_use_id")
                or background_result or awaiting_input or supplied is not None and not self._matches_input(obj)):
            return ParseOutput(activity=False)
        bound_result = kind == "result" and self._matches_input(obj)
        if kind == "result" and self._compact_command is None and self._has_bound_root_results and not bound_result:
            # This held producer already identifies its root results. A new
            # unbound callback cannot end the next input on the same process.
            return ParseOutput(activity=False)
        if kind == "system" and obj.get("subtype") == "api_retry" and (awaiting_input or obj.get("parent_tool_use_id")):
            return ParseOutput(activity=False)
        if kind == "stream_event" and obj.get("parent_tool_use_id"):
            return ParseOutput(activity=False)  # Child previews have no separate live text buffer.
        if (kind == "command_lifecycle" and self._compact_command is not None and obj.get("session_id") == self._session_id
                and obj.get("command_uuid") == self._compact_command.input_uuid and obj.get("state") == "started"):
            self._compact_started = True
            return ParseOutput()
        out = self._parse_task(obj, binding) if task else super().receive(obj)
        self._remember_output_sources(obj, keys, out, binding)
        if kind == "assistant" and obj.get("parent_tool_use_id"):
            for event in out.events:
                if event.type == "text":
                    event.text_purpose = "child"
        if kind == "system":
            out.events.extend(self._context_boundary(obj))
        elif kind == "assistant":
            if self._compact_command is not None:
                self._local_command(obj)
                out.events.clear()
            else:
                self._answer_text(obj, out, bound=binding is not None and binding is self._observation)
                out.events.extend(self._input_sample(obj))
        elif kind == "stream_event":
            if self._compact_command is None:
                self._observe_answer_stream(obj, out)
            else:
                out.events.clear()
        elif kind == "result":
            self._remember_root_result(result_key)
            if self._compact_command is not None:
                self._compact_end(obj, out)
            else:
                self._has_bound_root_results |= bound_result
                self._answer_result(obj, out, bound=bound_result)
                # A legacy process may first identify itself at the terminal.
                # Constrain reuse without certifying an unlabelled answer.
                if self._session_id is None and is_executable_native_session_id(sid):
                    self._session_id = sid
            out.events[:0] = self._complete_sample(obj) + self._finish_context()
            self._opening_id = None
            self._sample = None
        return out


# ------------------------------------------------------------------ turn argv


def _mcp_entry(e: McpServerEntry) -> dict[str, Any]:
    """One `mcpServers` value, in whichever shape the entry's transport needs.

    Claude Code accepts arbitrary per-server `headers`, which is where the
    session bearer goes for an HTTP entry. (Codex has no equivalent — see
    `codex._mcp_config_args` — which is why the credential, not a custom
    header, carries the identity.)"""
    if e.is_http:
        return {
            "type": "http",
            "url": e.url,
            "headers": {"Authorization": f"Bearer {e.credential}"},
        }
    return {"command": e.command, "args": e.args, "env": e.env}


def build_turn_argv(ctx: TurnContext) -> tuple[list[str], dict[str, Any]]:
    """Render a `claude --print` command for one turn (VM0 shape).

    Flags: `--print` one-shot mode; `--output-format=stream-json` + `--verbose`
    for parseable events; `--dangerously-skip-permissions` (the host is the
    only thing spawning this); `--disallowedTools AskUserQuestion` (force the
    `mcp__ask__user` replacement) plus any agent denies; `--mcp-config` JSON
    for the in-process servers; `--append-system-prompt`; optional
    `--model`/`--resume`; `--` then the prompt. Auto-approval flags do not
    enforce an allow list; unsupported policies are refused by the harness."""
    mcp_config = json.dumps({"mcpServers": {e.key: _mcp_entry(e) for e in ctx.mcp_servers}})
    disallowed = ["AskUserQuestion", *(ctx.tool_deny or [])]

    argv = [
        "claude",
        "--print",
        "--output-format=stream-json",
        "--verbose",
        # Token deltas as they arrive. Without this the UI can't paint a word
        # until the whole block is done — measured 3.95s to first visible text
        # versus 1.68s with it, on the same turn (inline-steering.md §3).
        "--include-partial-messages",
        "--dangerously-skip-permissions",
        "--disallowedTools",
        ",".join(disallowed),
        "--mcp-config",
        mcp_config,
        # …and ONLY those. Without this the CLI also loads whatever MCP servers
        # the host has configured for itself — on this box that meant three
        # remote `claude.ai` servers in every agent's startup, none of which
        # Octopus knows about. Two costs, both real: the per-agent MCP toggles
        # in the UI stop describing the agent's actual tool surface, and every
        # turn pays a network handshake it did not ask for. A slow one takes the
        # whole namespace set down with it — the CLI reports *all* servers as
        # failed when its startup budget blows, which is how this was found.
        "--strict-mcp-config",
        "--append-system-prompt",
        ctx.system_prompt,
    ]
    if ctx.subagents:
        # Session-scoped sub-agent definitions (native-subagents.md §6). The
        # CLI's own built-ins (Explore, Plan, general-purpose…) stay available
        # alongside these; `--agents` adds, it doesn't replace.
        argv += ["--agents", json.dumps(_render_subagents(ctx.subagents))]
    if ctx.model:
        argv += ["--model", ctx.model]
    if ctx.resume_id:
        argv += ["--resume", require_executable_native_session_id(ctx.resume_id, label="Claude resume_id")]
    # The driver writes the first frame as soon as the process is ready.
    argv += ["--input-format", "stream-json"]

    env = os.environ.copy()
    private_settings = _apply_env_credential(argv, env, ctx.credential)
    _apply_effort(argv, env, ctx.reasoning_effort)
    # Per-agent memory (docs/implemented/memory.md §3): point Claude's auto-memory
    # dir at the agent's canonical store via the dedicated override. We do NOT
    # touch CLAUDE_CONFIG_DIR — that's the root of Claude's *session transcript*
    # store, so moving it would orphan every session's `--resume` data. The
    # override relocates only the memory dir; transcripts and auth stay in the
    # host config dir untouched.
    if ctx.memory_dir:
        env["CLAUDE_COWORK_MEMORY_PATH_OVERRIDE"] = ctx.memory_dir
    kwargs: dict[str, Any] = {"cwd": ctx.working_dir, "env": env}
    if private_settings is not None:
        kwargs["private_settings"] = private_settings
    return argv, kwargs


# ------------------------------------------------------------------ event parsing


class _TaskIdentity(NamedTuple):
    task: str
    run: str | None
    tool: str | None


@dataclass(eq=False)
class _ClaudeTask:
    scope: ObservationBinding | None
    task: str
    run: str | None
    tool: str | None
    name: str = ""
    ambiguous: bool = False
    requires_run: bool = False
    terminal: str | None = None
    awaiting_terminal: bool = False

    def note_collision(self, other: _ClaudeTask) -> None:
        # Preserve the strongest evidence needed even after the peer is
        # evicted. Distinct spawning tools can still identify legacy tasks.
        if self.tool and other.tool and self.tool != other.tool:
            self.ambiguous = True
        else:
            self.requires_run = True

    def matches_run(self, run: str | None, tool: str | None, written_scope: ObservationBinding | None) -> bool:
        # When short IDs are disputed, only the original input together
        # with its spawning tool can supply a missing native run ID.
        if run is None:
            return False
        if self.run is not None:
            return self.run == run
        return (written_scope is not None and written_scope is self.scope
                and self.tool is not None and self.tool == tool)

    def sources(self) -> list[ClaudeSourceKey]:
        keys: list[ClaudeSourceKey] = [("task", "", self.task)]
        if self.run:
            keys.append(("task_run", "", self.run))
        if self.tool:
            keys.append(("tool", "", self.tool))
        return keys


class ClaudeEventParser(EventParser):
    """Normalize `claude` stream-json into HarnessEvents. Holds the captured
    init session id so we can attach it to `result` (and surface it early on
    `session_started`, before the premature-exit recovery might need it)."""

    def __init__(self) -> None:
        self._captured_session_id: str | None = None
        # The summary window can evict inactive aliases. Live tasks belong
        # to this connection until their terminal, independently of display.
        self._tasks: deque[_ClaudeTask] = deque(maxlen=_MAX_TRACKED_TASKS)
        # Membership keeps the host alive. Only a start with complete replay
        # evidence can additionally authorize Stop.
        self._active: dict[_ClaudeTask, bool] = {}
        self._drain_unknown = False
        # Completed and overflowed starts cannot acquire Stop on replay.
        # This evidence outlives both the summary and its written input.
        # For an unattributed task ID, retain only the run/tool values
        # shared by all its observations, to rule out late completions.
        self._spent_sources: dict[tuple[ObservationBinding | None, ClaudeSourceKey], _TaskIdentity] = {}
        self._history_incomplete = False
        self._short_history_lost = False
        # Each live record (including overflow awaiting a terminal) and
        # each replay entry independently pin their driver routing keys.
        self.task_sources: Counter[ClaudeSourceKey] = Counter()
        self.held_work: tuple[ObservationBinding, object] | None = None

    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        kind = obj.get("type")

        if kind == "system":
            subtype = obj.get("subtype")
            if subtype == "init":
                diagnostic = self._mcp_status(obj)
                raw_sid = obj.get("session_id")
                sid = raw_sid if is_executable_native_session_id(raw_sid) else None
                self._captured_session_id = sid
                return ParseOutput(
                    events=[HarnessEvent(type="session_started", session_id=sid)] if sid else [],
                    diagnostics=[(logging.WARNING, diagnostic)] if diagnostic else [],
                )
            if subtype == "api_retry":
                return self._api_retry(obj)
            if subtype in _TASK_SUBTYPES:
                out, _ = self._task_event(subtype, obj)
                return out
            return ParseOutput()

        if kind == "stream_event":
            return self._stream_delta(obj)

        # Rate-limit notices / vestigial control protocol — nothing to surface.
        if kind in ("rate_limit_event", "control_response", "control_request"):
            return ParseOutput()

        if kind == "assistant":
            return ParseOutput(events=self._assistant_blocks(obj.get("message", {})))

        if kind == "user":
            return ParseOutput(events=self._user_blocks(obj.get("message", {})))

        if kind == "result":
            return ParseOutput(events=[self._result(obj)], end_of_stream=True)

        return ParseOutput(diagnostics=[(logging.DEBUG, f"Unhandled CLI event type: {kind}")])

    def _stream_delta(self, obj: dict[str, Any]) -> ParseOutput:
        """`--include-partial-messages` token deltas (inline-steering.md §4 S1).

        Only `content_block_delta` carries new characters; every other envelope
        frame (`message_start`/`_stop`, `content_block_start`/`_stop`,
        `message_delta`) describes structure the completed `assistant` event
        already gives us.

        These are **broadcast-only**: the authoritative text is the finished
        block, which still arrives and is what gets persisted. A dropped delta
        therefore costs a flicker, never a message — which is why the UI
        *replaces* its buffer with the final block rather than appending to it
        (§12).

        `thinking_delta` is deliberately not emitted: thinking is persisted but
        never broadcast (`_event_to_ws_message`), so streaming it would put text
        on screen that the completed turn then hides.
        """
        event = obj.get("event") or {}
        if event.get("type") != "content_block_delta":
            return ParseOutput()
        delta = event.get("delta") or {}
        if delta.get("type") != "text_delta":
            return ParseOutput()
        text = delta.get("text")
        if not text:
            return ParseOutput()
        return ParseOutput(events=[HarnessEvent(type="text_delta", content=text)])

    @staticmethod
    def _mcp_status(obj: dict[str, Any]) -> str | None:
        """Report when the CLI could not reach one of our tool namespaces.

        The init event lists every MCP server with its status, and we ignored
        it — so a namespace that failed to connect left no trace on our side at
        all. The only evidence was the model mentioning it in prose, inside its
        reply, where nothing greps and nobody looks until a test fails for a
        reason that reads like the model being uncooperative. Since these
        namespaces are served by this very process (polish-2026-09.md §4 B1),
        a connection failure is ours to know about.
        """
        servers = obj.get("mcp_servers")
        if not isinstance(servers, list):
            return None
        broken = [
            f"{s.get('name')}={s.get('status')}"
            for s in servers
            if isinstance(s, dict) and s.get("status") not in (None, "connected")
        ]
        if broken:
            return f"MCP namespaces not connected count={len(broken)}: {', '.join(broken)}"
        return None

    @property
    def retire_after_drain(self) -> bool:
        # A full history requests rotation, never cancellation. An unbound
        # or excess start can veto rotation, but cannot authorize Stop.
        return (len(self._spent_sources) >= _MAX_REPLAY_SOURCES
                and not self._active and not self._drain_unknown
                and not any(task.awaiting_terminal for task in self._tasks))

    def competing_run(self, obj: dict[str, Any], run: str, binding: ObservationBinding | None) -> bool:
        task, tool = obj.get("task_id"), obj.get("tool_use_id")
        for item in self._tasks:
            if item.scope is None and item.task == task and item.run == run:
                return item.awaiting_terminal
        if obj.get("subtype") != "task_started" or not tool:
            return False
        if (None, ("task_run", "", run)) in self._spent_sources:
            return False  # A replay cannot create a new competing start.
        for item in (*self._active, *self._tasks):
            if (item.scope is not None and (binding is None or binding is item.scope)
                    and item.task == task and item.tool == tool and not item.matches_run(run, tool, binding)
                    and (item in self._active or item.awaiting_terminal)):
                # A second start can reuse both short IDs before the first
                # task reports its run. Do not assign it the competing ID.
                item.requires_run = True
                return True
        return False

    def _prevent_restart(self, task: _ClaudeTask) -> None:
        # A start without trusted input provenance can only veto reuse of
        # its aliases. It cannot assign them to a later input.
        identity = _TaskIdentity(task.task, task.run, task.tool)
        for key in task.sources():
            source = (task.scope, key)
            if source in self._spent_sources:
                if task.scope is None and key[0] == "task":
                    prior = self._spent_sources[source]
                    self._spent_sources[source] = _TaskIdentity(
                        task.task, prior.run if prior.run == task.run else None,
                        prior.tool if prior.tool == task.tool else None,
                    )
                continue
            if len(self._spent_sources) >= _MAX_REPLAY_SOURCES:
                self._history_incomplete = True
                # This identity can no longer be checked in the replay
                # table. Protect live peers before the summary can vanish.
                for peer in (*self._active, *self._tasks):
                    if (peer is not task and peer.task == task.task
                            and (peer in self._active or peer.awaiting_terminal)):
                        peer.note_collision(task)
                break
            self._spent_sources[source] = identity
            self.task_sources[key] += 1

    def _can_claim_sources(
        self, frame: _ClaudeTask, known: _ClaudeTask | None,
        *, starting: bool, written_input: bool, has_aliases: bool,
    ) -> bool:
        sources = frame.sources()
        # Provenance survives overflow even when Stop authority does not.
        # Only an ID supplied on this frame can identify the original run.
        independent = written_input
        if frame.run is not None and not starting:
            recorded = self._spent_sources.get((frame.scope, ("task_run", "", frame.run)))
            if recorded is not None and recorded.task != frame.task:
                return False
            if recorded is not None or (known is not None and known.run == frame.run
                                        and (known in self._active or known.awaiting_terminal)):
                independent = True
        # The driver can have a single mapped input even when the same
        # short IDs were previously seen without a binding. Only evidence
        # carried by this frame can distinguish that earlier task.
        unbound = self._spent_sources.get((None, sources[0]))
        if not independent and unbound is not None:
            if not (unbound.run and frame.run and unbound.run != frame.run
                    or unbound.tool and frame.tool and unbound.tool != frame.tool):
                return False
        previous = known.sources() if known is not None else []
        # Check the whole identity on admission. Every frame can also
        # propose *new* aliases for a task already in flight.
        if starting:
            claims = sources[1:] + previous[1:] or sources
        else:
            claims = [key for key in sources[1:] if key not in previous]
        for key in claims:
            if (frame.scope, key) in self._spent_sources:
                # A task whose summary was evicted can still report its
                # own completion. It cannot seed a start or relabel a peer.
                if not has_aliases and not starting:
                    continue
                return False
            # Native runs identify one execution. Short aliases may be
            # reused across inputs only with independent provenance.
            if key in self.task_sources and (key[0] == "task_run" or not independent):
                return False
        return True

    def _missing_history(self, task: _ClaudeTask) -> bool:
        return (self._history_incomplete and (task.terminal is not None or task.awaiting_terminal)
                and any((task.scope, key) not in self._spent_sources for key in task.sources()))

    def _release_task_sources(self, task: _ClaudeTask) -> None:
        for key in task.sources():
            self.task_sources[key] -= 1
            if not self.task_sources[key]:
                del self.task_sources[key]

    def _remember_task(self, task: _ClaudeTask) -> None:
        if task in self._tasks:
            return
        if len(self._tasks) == self._tasks.maxlen:
            # Prefer summaries over pending starts when choosing a victim.
            victim = next((item for item in self._tasks if not item.awaiting_terminal),
                          self._tasks[0] if task.awaiting_terminal else task)
            if victim.awaiting_terminal:
                self._release_task_sources(victim)
                self._drain_unknown = True
            if self._missing_history(victim):
                # Neither bounded store can now prove uniqueness. Subsequent
                # starts cannot rely on either short ID for completion.
                self._short_history_lost = True
            if victim is task:
                return
            self._tasks.remove(victim)
        self._tasks.append(task)

    def _task_event(self, subtype: str, obj: dict[str, Any], *, scope: ObservationBinding | None = None,
                    written_input: bool = False) -> tuple[ParseOutput, _ClaudeTask | None]:
        """Return the normalized event and its admitted task, if any.

        The CLI reports a sub-agent in four shapes (started / progress /
        updated / notification), each partial. They are merged downstream; the
        job here is only to name the run, say what it is doing, and carry
        whatever counters this particular shape happens to include.
        """
        task_id = str(obj.get("task_id") or "")
        if not task_id:
            return ParseOutput(), None

        run = obj.get("run_id")
        run_id = run if isinstance(run, str) and run else None
        tool = obj.get("tool_use_id")
        tool_use_id = tool if isinstance(tool, str) and tool else None
        aliases = [entry for entry in self._active if entry.scope is scope and entry.task == task_id]
        aliases.extend(entry for entry in self._tasks if entry.scope is scope and entry.task == task_id)
        matches = [entry for entry in aliases if (run_id and entry.run == run_id)
                   or (tool_use_id and entry.tool == tool_use_id)]
        if len(matches) > 1:
            return ParseOutput(activity=False), None
        known = matches[0] if matches else None
        if known is not None:
            if (run_id and known.run and known.run != run_id or
                    tool_use_id and known.tool and known.tool != tool_use_id):
                return ParseOutput(activity=False), None
        elif aliases and not tool_use_id and aliases[0].ambiguous and subtype != "task_started":
            return ParseOutput(activity=False), None
        elif len(aliases) == 1 and not aliases[0].ambiguous and (
            (not tool_use_id or not aliases[0].tool) and (not run_id or not aliases[0].run)
        ):
            known = aliases[0]
        # Check proposed identities before merging aliases. A rejected replay
        # must not mark a current task ambiguous or assign it an old run ID.
        starting = subtype == "task_started" and (
            known is None or known not in self._active and not known.awaiting_terminal and not known.terminal
        )
        if known is not None and known.requires_run and not known.matches_run(
            run_id, tool_use_id, scope if written_input else None,
        ):
            return ParseOutput(activity=False), None
        bound = bool(scope and scope.identity and isinstance(obj.get("task_id"), str))
        frame = _ClaudeTask(scope, task_id, run_id, tool_use_id)
        if scope is not None and scope.identity:
            if not self._can_claim_sources(
                frame, known, starting=starting, written_input=written_input, has_aliases=bool(aliases),
            ):
                return ParseOutput(activity=False), None
        if known is None:
            if aliases and not tool_use_id and not run_id:
                return ParseOutput(activity=False), None
            # Eviction of one colliding task must not make the other unique.
            for entry in aliases:
                entry.ambiguous = True
            known = frame
            # Reuse within one input is invisible to the driver's binding
            # map. Evicting an older summary cannot make a short ID unique.
            known.ambiguous = bool(aliases) or (scope, ("task", "", task_id)) in self._spent_sources
        if known in self._active or known.awaiting_terminal:
            # This frame can supply a previously absent run or tool ID.
            self._release_task_sources(known)
        known.run = run_id or known.run
        known.tool = tool_use_id or known.tool
        known.name = obj.get("subagent_type") or known.name
        # The tool tracker must distinguish reused aliases too. A later run ID
        # does not change the identity already assigned to the spawning tool.
        child_identity = json.dumps([scope.identity if scope else None, task_id, known.tool, known.run if not known.tool else None])

        raw_usage, raw_patch = obj.get("usage"), obj.get("patch")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        patch = raw_patch if isinstance(raw_patch, dict) else {}
        status = str(obj.get("status") or patch.get("status") or "running")
        # The CLI's terminal words are "completed" / "failed" / "cancelled";
        # anything else is still in flight.
        if status in ("completed", "failed", "cancelled"):
            known.terminal = status
        else:
            status = known.terminal or "running"

        # Update before handing observations to the bounded Owner mailbox.
        # A gap between tasks invalidates even a click from this same attempt.
        # A progress patch for an evicted task cannot prove it never ended.
        if known.terminal:
            known.awaiting_terminal = False
            self._active.pop(known, None)
        elif starting:
            # If the live task arrives second, retain the same conflict on
            # admission, even if this start itself displaces the summary.
            if self._short_history_lost:
                known.requires_run = True
            elif self._history_incomplete:
                for peer in self._tasks:
                    if peer is not known and peer.task == task_id and self._missing_history(peer):
                        known.note_collision(peer)
            if not bound or len(self._active) >= _MAX_ACTIVE_TASKS:
                known.awaiting_terminal = True
            else:
                if known in self._tasks:
                    self._tasks.remove(known)
                self._active[known] = not self._history_incomplete
        if known not in self._active:
            # Pin overflow aliases before summary eviction. A task-only
            # terminal cannot reconstruct the original tool or run later.
            if known.terminal or known.awaiting_terminal:
                self._prevent_restart(known)
            self._remember_task(known)
        if known in self._active or known.awaiting_terminal:
            self.task_sources.update(known.sources())
        active = next((task.scope for task, verified in self._active.items() if verified), None)
        if active is None:
            self.held_work = None
        elif self.held_work is None or self.held_work[0] is not active:
            self.held_work = active, object()

        update = SubagentUpdate(
            task_id=task_id,
            tool_use_id=known.tool,
            status=status,
            name=known.name,
            description=str(obj.get("description") or ""),
            prompt=str(obj.get("prompt") or "") if subtype == "task_started" else "",
            summary=str(obj.get("summary") or ""),
            tokens=usage.get("total_tokens"),
            tool_uses=usage.get("tool_uses"),
            duration_ms=usage.get("duration_ms"),
        )
        return ParseOutput(
            events=[HarnessEvent(type="subagent", subagent=update, raw=obj, child_identity=child_identity)]
        ), known

    def _api_retry(self, obj: dict[str, Any]) -> ParseOutput:
        """`system/api_retry` — the CLI retrying a failed API call itself.

        Retryable statuses (429/5xx/overloaded) are the CLI's business: stay
        quiet and let it work, and let the terminal failure fall through to
        the transient-retry path (harness-transient-retry.md).

        A **401 is different**. The credential is rejected, and no amount of
        retrying fixes that — but the CLI backs off exponentially across 10
        attempts, so the turn would sit there for roughly ten minutes before
        failing, long enough for the idle watchdog to mis-report it as a
        timeout. Surface it as an auth error immediately and end the stream;
        the session manager's reactive auth-expiry path then flags the
        credential `needs_reconnect` and prompts a re-authorize
        (harness-credential-reauth.md §4). The text deliberately contains
        "API error: 401" so `is_auth_error` matches it.
        """
        status = obj.get("error_status")
        reason = str(obj.get("error") or "")
        if status != 401 and reason.strip() != "authentication_failed":
            return ParseOutput()
        detail = f" ({reason})" if reason.strip() else ""
        return ParseOutput(
            events=[
                HarnessEvent(
                    type="error",
                    content=(
                        f"Claude API error: 401 authentication failed{detail} — "
                        f"the credential was rejected."
                    ),
                    is_error=True,
                    raw=obj,
                )
            ],
            end_of_stream=True,
        )

    def _assistant_blocks(self, message: dict[str, Any]) -> list[HarnessEvent]:
        out: list[HarnessEvent] = []
        for block in message.get("content", []):
            btype = block.get("type")
            if btype == "text":
                text = block.get("text", "")
                if not text.strip():
                    continue
                out.append(HarnessEvent(type="text", content=text, raw=block))
            elif btype == "thinking":
                out.append(
                    HarnessEvent(type="thinking", content=block.get("thinking", ""), raw=block)
                )
            elif btype == "tool_use":
                name = block.get("name")
                out.append(
                    HarnessEvent(
                        type="tool_use",
                        tool_name=name,
                        tool_input=block.get("input"),
                        tool_use_id=block.get("id"),
                        opens_child=name in ("Task", "Agent"),
                        raw=block,
                    )
                )
        return out

    def _user_blocks(self, message: dict[str, Any]) -> list[HarnessEvent]:
        content = message.get("content", [])
        if not isinstance(content, list):
            return []
        out: list[HarnessEvent] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                raw_content = block.get("content")
                if isinstance(raw_content, list):
                    raw_content = json.dumps(raw_content)
                out.append(
                    HarnessEvent(
                        type="tool_result",
                        content=raw_content,
                        tool_use_id=block.get("tool_use_id"),
                        is_error=bool(block.get("is_error")),
                        raw=block,
                    )
                )
        return out

    def _result(self, obj: dict[str, Any]) -> HarnessEvent:
        raw_sid = obj.get("session_id")
        if raw_sid is None or raw_sid == "":
            sid = self._captured_session_id
        elif is_executable_native_session_id(raw_sid):
            sid = raw_sid
        else:
            sid = None
        return HarnessEvent(
            type="result",
            session_id=sid,
            cost=obj.get("total_cost_usd"),
            duration_ms=obj.get("duration_ms"),
            num_turns=obj.get("num_turns"),
            is_error=bool(obj.get("is_error")),
            raw=obj,
        )


# ------------------------------------------------------------------ one-shot


def build_oneshot_argv(ctx: OneShotContext) -> tuple[list[str], dict[str, Any]]:
    """A lean, tool-free `claude --print --output-format=json` call."""
    # Safe mode keeps normal login handling while skipping project hooks and MCP discovery.
    argv = ["claude", "--print", "--output-format=json", "--safe-mode", "--tools", ""]
    if ctx.model:
        argv += ["--model", ctx.model]
    env = os.environ.copy()
    private_settings = _apply_env_credential(argv, env, ctx.credential)
    _apply_effort(argv, env, ctx.reasoning_effort)
    argv += ["--", ctx.prompt]
    kwargs: dict[str, Any] = {"cwd": ctx.working_dir or os.getcwd(), "env": env}
    if private_settings is not None:
        kwargs["private_settings"] = private_settings
    return argv, kwargs


def parse_oneshot_stdout(stdout: str) -> str:
    """Pull the model's text out of `--output-format=json` (the `result`
    field). Malformed JSON is a hard failure; an empty result is left for
    `run_oneshot` to flag as `empty`."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        raise HarnessOneshotError("bad_output", "unexpected one-shot response")
    text = data.get("result")
    return text if isinstance(text, str) else ""


# ------------------------------------------------------------------ transcript codec


class _JsonlTranscriptCodec:
    """Claude Code JSONL handoff/pull format (the only transcript codec)."""

    def parse_file(self, path: str) -> Any:
        from ..jsonl_parser import parse_jsonl_file

        return parse_jsonl_file(path)

    def write_file(
        self,
        path: str,
        messages: Iterable[Any],
        session_id: str | None,
        working_dir: str | None,
    ) -> None:
        from ..jsonl_writer import write_jsonl_file

        write_jsonl_file(Path(path), messages, session_id or "", working_dir or "")


# ------------------------------------------------------------------ native full-copy history


def _claude_project_dir(working_dir: str) -> Path:
    """Claude stores each session transcript under
    ``~/.claude/projects/<cwd-slug>/<session_id>.jsonl``, where the slug is the
    absolute cwd with EVERY non-alphanumeric character replaced by ``-`` —
    verified against the real CLI: ``/`` ``\\`` ``.`` ``_`` etc. all map to ``-``
    (``/home/u/.octopus/fork/my_proj`` -> ``-home-u--octopus-fork-my-proj``),
    with no run-collapsing. Honors CLAUDE_CONFIG_DIR if set, else ~/.claude."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", working_dir)
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(cfg) if cfg else Path.home() / ".claude"
    return base / "projects" / slug


def _copy_claude_transcript(
    src: Path,
    dest: Path,
    parent_resume_id: str,
    new_resume_id: str,
    dest_working_dir: str,
) -> bool:
    if not src.is_file():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Write to a temp file then atomically rename, so a crash mid-copy can't
    # leave a half-written transcript that later looks resumable (Vera review).
    tmp = dest.with_suffix(".jsonl.tmp")
    try:
        with src.open("r", encoding="utf-8") as fin, tmp.open("w", encoding="utf-8") as fout:
            for line in fin:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    fout.write(line + "\n")
                    continue
                if isinstance(d, dict):
                    if d.get("sessionId") == parent_resume_id:
                        d["sessionId"] = new_resume_id
                    if d.get("cwd"):
                        d["cwd"] = dest_working_dir
                fout.write(json.dumps(d) + "\n")
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)  # don't leave partial temp junk behind
        raise
    return True


async def _fork_copy(
    *,
    parent_working_dir: str,
    parent_resume_id: str | None,
    parent_credential: HarnessCredential | None = None,  # Claude uses ~/.claude
    dest_working_dir: str,
    new_resume_id: str,
    hooks: ForkHooks | None = None,
) -> ForkArtifact:
    """Full-copy fork (session-fork.md): copy the parent's REAL transcript
    into the fork's project slug under `new_resume_id`, rewriting each line's
    `cwd` -> dest and `sessionId` -> new id. The fork then resumes natively with
    the whole conversation as real context — no history replay. Verified: the
    CLI resumes such a copied (own-format) transcript reliably; the earlier
    'No conversation found' was specific to SYNTHESIZED transcripts. Falls back
    to replay when the parent has no transcript yet (never ran a turn)."""
    new_resume_id = require_executable_native_session_id(new_resume_id, label="Claude new_resume_id")
    if not parent_resume_id:
        return ForkArtifact(resume_id=None, needs_replay=True)
    parent_resume_id = require_executable_native_session_id(parent_resume_id, label="Claude parent_resume_id")
    src = _claude_project_dir(parent_working_dir) / f"{parent_resume_id}.jsonl"
    dest = _claude_project_dir(dest_working_dir) / f"{new_resume_id}.jsonl"
    copied = await complete_cleanup(
        asyncio.to_thread(
            _copy_claude_transcript, src, dest, parent_resume_id, new_resume_id, dest_working_dir
        )
    )
    if not copied:
        return ForkArtifact(resume_id=None, needs_replay=True)
    return ForkArtifact(resume_id=new_resume_id, needs_replay=False)


async def _fork_cleanup(
    working_dir: str,
    resume_id_hint: str | None,
    fork_id: str,
    *,
    credential: HarnessCredential | None = None,
    artifact: ForkCheckpoint | None = None,
    hooks: ForkHooks | None = None,
) -> None:
    """Remove a copied transcript left by an incomplete full-copy saga
    (session-fork.md). The transcript lives under ~/.claude/projects, NOT
    inside the working dir, so removing the fork's copied dir doesn't reach it —
    this does. No-op for /rewind (replay leaves no transcript: the file named by
    the unused hint doesn't exist)."""
    if artifact is not None:
        raise ValueError("Claude cannot clean a native fork checkpoint; retain recovery material")
    if not resume_id_hint:
        return
    safe_hint = require_safe_native_session_id(resume_id_hint, label="Claude resume_id_hint")
    f = _claude_project_dir(working_dir) / f"{safe_hint}.jsonl"
    try:
        f.unlink()
    except FileNotFoundError:
        pass  # already gone — idempotent
    except OSError:
        # RE-RAISE: callers (compensation / startup sweep) treat a returning
        # cleanup as success and then delete the DB row, which would strand this
        # transcript forever. Surfacing keeps the row for a later retry (Vera).
        logger.exception("fork %s: failed to remove copied transcript %s", fork_id, f)
        raise


# ------------------------------------------------------------------ login driver


class _OAuthLoginDriver:
    """Claude's OAuth-redirect login, wrapping the OAuthLoginManager singleton.
    The user opens an authorize URL and pastes the returned code back."""

    method = LoginMethod.oauth_redirect

    async def start(
        self,
        label: str | None = None,
        *,
        reauth_credential_id: str | None = None,
        user_id: str | None = None,
    ):
        # Claude re-auth targets the existing credential on the `complete`
        # route (it carries `credential_id`), so the redirect start itself is
        # identical for fresh and re-auth logins — nothing to thread here.
        from ..oauth_login import oauth_login_manager

        return await oauth_login_manager.start(user_id=user_id)

    async def complete_oauth(self, request: OAuthCompletion, credentials: OAuthCredentialWriter):
        from ..oauth_login import oauth_login_manager

        return await oauth_login_manager.complete(request, credentials)

    def get(self, login_id: str):
        """The login record, or None.

        It used to raise, on the grounds that a redirect login is completed by
        `complete_oauth` rather than polled. But the record is also how a route
        asks *whose* login this is — only the account that started a sign-in may
        finish or cancel it (multi-tenancy.md §5) — so looking one up is a
        reasonable thing to want. Polling it for a result still gets you
        nowhere: the state only moves when a code is submitted.
        """
        from ..oauth_login import oauth_login_manager

        return oauth_login_manager.get(login_id)

    async def cancel(self, login_id: str):
        from ..oauth_login import oauth_login_manager

        return await oauth_login_manager.cancel(login_id)

    async def delete_credential(self, credential_id, user_id, remove):
        # Claude credentials are a secret blob in the DB — nothing on disk to
        # revoke; row deletion is sufficient.
        return await remove()

    def owns_credential(self, credential_id: str, user_id: str | None) -> bool:
        return False  # Redirect completion has no unpublished directory target.


# ------------------------------------------------------------------ profile


# Phrases the Claude CLI / Anthropic API emit when the credential is bad —
# a revoked/rotated key or an expired OAuth token (harness-credential-reauth.md
# §3). Specific enough to not fire on an unrelated 401 a *tool* surfaces.
# What the CLI prints on stderr when `--resume <id>` names a conversation it
# doesn't have: "No conversation found with session ID: <uuid>". It exits 1
# with a `result` of subtype `error_during_execution`, zero turns and zero
# cost — a silent, permanent failure for that session until the id is cleared.
_CLAUDE_STALE_SESSION_PATTERNS = (
    "no conversation found with session id",
    "no conversation found with session_id",
)

_CLAUDE_AUTH_ERROR_PATTERNS = (
    "invalid authentication credentials",
    "authentication_error",
    "invalid x-api-key",
    "invalid api key",
    "oauth token has expired",
    "oauth token is invalid",
    "api error: 401",
    "401 unauthorized",
    "please run /login",
    "invalid_grant",
)

# Transient provider-reliability failures worth an automatic retry
# (harness-transient-retry.md §3). Server-side 5xx / overload / dropped
# connection — plus Anthropic's SERVER-side throttle, which the CLI annotates
# "(not your usage limit)". We still must NOT retry the user's OWN quota/usage
# limit, so we match the throttle by its specific phrasing ("temporarily
# limiting requests", "not your usage limit") rather than a bare "rate limit"
# (which also appears in the user's-limit message). No auth phrases here.
_CLAUDE_TRANSIENT_ERROR_PATTERNS = (
    "overloaded",
    "api error: 500",
    "api error: 502",
    "api error: 503",
    "api error: 504",
    "api error: 529",
    "internal server error",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "connection error",
    "connection reset",
    "connection refused",
    "request timed out",
    "timed out",
    "the server had an error",
    "stream disconnected",
    # Server-side throttle (NOT the user's usage limit) — retryable.
    "temporarily limiting requests",
    "not your usage limit",
)


def _validate_resume_id(value: str) -> None:
    require_executable_native_session_id(value, label="Claude session_id")


CLAUDE_CODE = RuntimeProfile(
    validate_resume_id=_validate_resume_id,
    model_settings=model_settings,
    tool_policy=ToolPolicySupport(deny=True),
    # The aliases `claude --model` documents. Aliases rather than pinned ids on
    # purpose: they keep meaning the newest model of each tier, so this list
    # does not go stale every release.
    models=("opus", "sonnet", "haiku"),
    backend="claude-code",
    binary="claude",
    tools_prompt=_OCTOPUS_SYSTEM_PROMPT,
    credential_style=BACKEND_CREDENTIAL_STYLES["claude-code"],
    premature_exit_recovery=True,
    requires_native_answer_source=True,
    auth_error_patterns=_CLAUDE_AUTH_ERROR_PATTERNS,
    stale_session_patterns=_CLAUDE_STALE_SESSION_PATTERNS,
    transient_error_patterns=_CLAUDE_TRANSIENT_ERROR_PATTERNS,
    # The prompt is a JSON frame on stdin, which therefore stays open for the
    # life of the process — that open pipe is what lets one process serve
    # several turns, and (S3) take a steer mid-turn.
    #
    # Stdin used to be closed right after spawn, because an open-but-idle pipe
    # made the CLI wait ~3s ("no stdin data received in 3s") on every turn AND
    # made `--resume` of a freshly-synthesized fork transcript fail with "No
    # conversation found" (a discovery race the wait widened). STREAM_JSON
    # removes the wait by construction: the frame is written the instant the
    # process is up, so the CLI never waits for input that isn't coming
    # (measured 2.39s vs a 2.04s bare spawn). Neither failure reproduced —
    # inline-steering.md §10, with the fork suites as the standing gate.
    new_driver=ClaudeDriver,
    handoff_opening="installed_history",
    can_steer=True,
    can_observe_context=True,
    can_compact=True,
    reusable=True,
    can_continue=True,
    build_turn_argv=build_turn_argv,
    oneshot=OneshotAdapter.strict(build_oneshot_argv, parse_oneshot_stdout),
    display_name="Claude Code",
    # Claude has native memory (auto-injects MEMORY.md); we point it at the
    # canonical per-agent dir via CLAUDE_COWORK_MEMORY_PATH_OVERRIDE in
    # build_turn_argv, so no system-prompt blurb is needed.
    injects_memory_prompt=False,
    can_fork=True,  # /rewind: HISTORY_REPLAY; /fork: native transcript copy
    fork_copy=_fork_copy,
    fork_cleanup=_fork_cleanup,
    login=_OAuthLoginDriver(),
    transcript_codec=_JsonlTranscriptCodec(),
)

register(Harness(CLAUDE_CODE))
