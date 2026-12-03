"""One Antigravity ACP connection and its owned conversation attempt."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Literal

from ..acp_form import (
    AcpFormInfo,
    AcpFormSource,
    SensitiveAcpForm,
    form_schema_numbers_are_lossless,
    validate_form_request,
)
from ..aio import complete_cleanup
from ..config import settings
from ..diagnostics import diagnostic_text, safe_diagnostic
from ..mcp_identity import McpInputBinding
from ..runtime_records import (
    MAX_ACP_STEER_WRITE_ORDER,
    AcpAnswerSource,
    AcpRecordSource,
    AcpResumeExit,
    AcpResumeSteerTail,
)
from ..session_operations import CompactResult
from ..submission_models import AcpNativeInputEvidence
from ._agy_acp_children import (
    AcpChild,
    AcpChildCapacityExceeded,
    AcpChildren,
)
from ._agy_acp_codec import (
    PROMPT_STOP_REASONS,
    AcpCapabilities,
    AcpConnection,
    AcpProtocolError,
    AcpRpcError,
    activity_content_block,
    encode_frame,
    initialize_params,
    new_rpc_id,
    object_fields,
    require_envelope,
)
from ._agy_acp_compaction import COMPACTION_UPDATES, AcpCompactions
from ._agy_acp_messages import AcpMessageFrame, AcpSessionMessages
from .antigravity_mcp import AntigravityAskSettings
from .antigravity_output import (
    ACP_FILE_KINDS,
    ACP_TOOL_TERMINAL,
    ACP_UNNAMED_TOOL,
    acp_file_path_groups,
    is_acp_command_observation,
    is_acp_subagent_invocation,
)
from .antigravity_redaction import AcpOutputRedactor, AcpTextFrame, sensitive_field
from .driver import (
    MAX_PENDING_STEERS,
    InputDispatch,
    InputTarget,
    RunDriver,
    SteerNotAccepted,
)
from .driver_host import (
    BusinessInputScope,
    DriverHost,
    NativeInputRecorder,
    NativeReply,
    NativeReplyEvidence,
    NativeRequest,
)
from .events import (
    EVENT_BUFFER_BYTES,
    EVENT_BUFFER_COUNT,
    WORK_OBSERVATION_LIMIT,
    AcpFormQuestionRef,
    HarnessDeadlineExceeded,
    HarnessEvent,
    HarnessOneshotError,
    HarnessPreparationError,
    SubagentUpdate,
)
from .model_settings import (
    ModelControlError,
    NativeModelDefaults,
    resolve_antigravity_effort,
    resolve_antigravity_model,
)
from .profile import McpServerEntry, ParseOutput, RuntimeProfile, TurnContext

logger = logging.getLogger(__name__)

CONTROL_TIMEOUT = 20.0
COMPACT_ADVERTISEMENT_TIMEOUT = 1.0
METHOD_NOT_FOUND = -32601
RPC_ID_RESERVE = "octopus:" + "0" * 32
SESSION_ID_RESERVE = "0" * 256
CHALLENGE_RESERVE = "0" * 48
ACP_INPUT_FIELD = "octopus_input_token"


def _tool_call_id(update: dict[str, Any]) -> str:
    identifier = update.get("toolCallId")
    if not isinstance(identifier, str) or not identifier:
        raise AcpProtocolError("ACP tool update lacks its original call identity")
    return identifier


def _config_option_list(update: dict[str, Any]) -> list[Any]:
    options = update.get("configOptions", [])
    if not isinstance(options, list):
        raise AcpProtocolError("ACP configOptions is not a list")
    return options


_OUTPUT_CHUNKS = ("agent_message_chunk", "agent_thought_chunk")
_MESSAGE_CHUNKS = ("user_message_chunk", *_OUTPUT_CHUNKS)
_TOOL_UPDATES = ("tool_call", "tool_call_update")
_SESSION_MESSAGE_UPDATES = ("session_message", "session_message_chunk")
_TOOL_TERMINAL = ACP_TOOL_TERMINAL
_TOOL_STATUSES = ("pending", "in_progress", *_TOOL_TERMINAL)
_TOOL_PATCH_FIELDS = {"name": "name", "rawInput": "raw_input", "rawOutput": "raw_output", "content": "content"}
_TOOL_FILE_KINDS = (*ACP_FILE_KINDS, "read")
_TOOL_PROGRESS_PATH_LIMIT = 32
_THINKING_BLOCK_BYTES = 16 * 1024
_CHILD_TEXT_CHARS = 2048
# Bound reassembled child text before JSON escaping and Harness handoff.
_CHILD_ANSWER_FRAME_CHARS = 64 * 1024


@dataclass
class _OutputStream:
    redactor: AcpOutputRedactor | None
    thinking: HarnessEvent | None = None
    child_session_id: str | None = None


def _output_text(update: dict[str, Any]) -> str | None:
    if update.get("sessionUpdate") not in _OUTPUT_CHUNKS:
        return None
    content = object_fields(update.get("content"))
    text = content.get("text")
    return text if content.get("type") == "text" and isinstance(text, str) else None


def _require_replay_update(update: dict[str, Any]) -> str:
    kind = update.get("sessionUpdate")
    if not isinstance(kind, str) or not kind:
        raise AcpProtocolError("ACP replay update lacks its type")
    if kind in _TOOL_UPDATES:
        _tool_call_id(update)
    elif kind in _MESSAGE_CHUNKS:
        content = object_fields(update.get("content"))
        block_type = content.get("type")
        if not isinstance(block_type, str) or not block_type or (
            block_type == "text" and not isinstance(content.get("text"), str)
        ):
            raise AcpProtocolError("ACP replay message lacks a valid content block")
    elif kind == "config_option_update":
        _config_option_list(update)
    return kind


def _text_diagnostic(text: str) -> str | None:
    text = text.lstrip()
    if text.startswith("⚠ failed to construct executor: tool name conflict:"):
        return "antigravity_executor_failed"
    if text.startswith("⚠ Individual quota reached."):
        return "quota_exceeded"
    return None


@dataclass
class _OpeningReplay:
    """Match the sent text blocks before the provider's first assistant record."""

    session_id: str
    expected: tuple[str, ...]
    phase: Literal["live", "closing", "closed", "loading", "verified"] = "live"
    matched: int = 0
    boundary: bool = False
    mismatch: bool = False

    def update(self, params: dict[str, Any]) -> None:
        if self.phase != "loading" or self.mismatch:
            return
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            self.mismatch = True
            return
        if session_id != self.session_id:
            return
        update = object_fields(params.get("update"))
        try:
            kind = _require_replay_update(update)
        except AcpProtocolError:
            self.mismatch = True
            return
        if self.boundary:
            return
        if kind == "user_message_chunk":
            content = object_fields(update.get("content"))
            if (self.matched >= len(self.expected) or content.get("type") != "text"
                    or content.get("text") != self.expected[self.matched]):
                self.mismatch = True
            else:
                self.matched += 1
        elif kind in ("agent_message_chunk", "agent_thought_chunk"):
            content = object_fields(update.get("content"))
            text = content.get("text")
            self.boundary = content.get("type") == "text" and isinstance(text, str) and bool(text)
            self.mismatch = not self.boundary
        elif kind == "tool_call":
            self.boundary = True

    def finish(self, result: dict[str, Any]) -> None:
        valid = (self.phase == "loading" and self.boundary and not self.mismatch and self.matched == len(self.expected)
                 and result.get("sessionId") == self.session_id)
        if not valid:
            raise AcpProtocolError("ACP load did not return the complete first user message in the original session")
        self.phase = "verified"


@dataclass
class _AcpToolCall:
    id: str
    name: str
    fields: dict[str, Any]
    observed_paths: set[str]
    ambiguous_paths: bool
    size: int

    @property
    def complete(self) -> bool:
        return self.fields.get("status") in _TOOL_TERMINAL


def _tool_output_content(blocks: list[Any]) -> list[tuple[Any, ...]]:
    """Keep output for activity comparison. Display fields stay in the wire patch."""
    output: list[tuple[Any, ...]] = []
    for value in blocks:
        block = object_fields(value)
        kind = block.get("type")
        if kind == "diff":
            old, new = block.get("oldText"), block.get("newText")
            if isinstance(new, str) and (old is None or isinstance(old, str)) and (old or new):
                output.append(("diff", old, new))
        if kind != "content":
            continue
        if (content := activity_content_block(block.get("content"))) is not None and content[1]:
            output.append(content)
    return output


def _file_path_claims(groups: tuple[tuple[str | None, ...], ...]) -> tuple[set[str], bool]:
    paths = {path for group in groups for path in group if path is not None}
    return paths, any(set(group) != paths for group in groups if group)


@dataclass
class _AcpToolProgress:
    source: AcpRecordSource
    status: str = "pending"
    outputs: dict[str, bytes] = field(default_factory=dict)
    file_kind: str | Literal[False] | None = None
    paths: set[bytes] = field(default_factory=set)
    reused: bool = False
    projected: bool = False
    last_progress_at: float = 0

    def advance(self, update: dict[str, Any], scope_paths: Callable[[set[str]], set[Path] | None]) -> bool:
        if self.reused:
            return False
        kind = update.get("kind")
        # Conflicting claims can revoke an established attribution even when
        # their status regresses. First attribution requires a compatible update.
        if self.file_kind and kind is not None and kind != self.file_kind:
            self.file_kind = False
        status = update.get("status")
        if status is not None and (
            status not in _TOOL_STATUSES or self.status in _TOOL_TERMINAL and status != self.status
            or self.status == "in_progress" and status == "pending"
        ):
            return False
        if self.file_kind is None and kind is not None:
            self.file_kind = kind if kind in _TOOL_FILE_KINDS else False
        progress = status is not None and status != self.status
        if status is not None:
            self.status = status
        content = _tool_output_content(update.get("content") or [])
        for key, value in (("rawOutput", update.get("rawOutput")), ("content", content or None)):
            if value is not None:
                digest = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).digest()
                if self.outputs.get(key) != digest:
                    self.outputs[key] = digest
                    progress = True
        if self.file_kind and len(self.paths) < _TOOL_PROGRESS_PATH_LIMIT:
            claims, ambiguous = _file_path_claims(acp_file_path_groups(update))
            if claims and not ambiguous:
                paths = scope_paths(claims)
                for path in sorted(paths or ()):
                    digest = hashlib.sha256(str(path).encode()).digest()
                    if digest not in self.paths:
                        self.paths.add(digest)
                        progress = True
                        if len(self.paths) == _TOOL_PROGRESS_PATH_LIMIT:
                            break
        return progress


@dataclass(frozen=True)
class _AcpToolFrame:
    key: tuple[str, str]
    source: AcpRecordSource
    complete_snapshot: bool
    reused: bool
    activity: bool


class _AcpToolIndex:
    """Bound optional snapshots and the longer-lived original tool identities."""

    def __init__(self, count: int, size: int) -> None:
        self.calls: dict[tuple[str, str], _AcpToolCall] = {}
        self.progress_by_call: dict[tuple[str, str], _AcpToolProgress] = {}
        self._max_count = count
        self._max_bytes = size
        self._bytes = 0
        self._identity_bytes = 0

    def register(self, key: tuple[str, str], source: AcpRecordSource) -> _AcpToolProgress | None:
        size = self._identity_bytes + sum(len(value.encode()) for value in key)
        if len(self.progress_by_call) >= 16 * self._max_count or size > self._max_bytes // 4:
            return None
        self._identity_bytes = size
        progress = _AcpToolProgress(source)
        self.progress_by_call[key] = progress
        return progress

    def discard_provisional_activity(self) -> None:
        self.progress_by_call.clear()
        self._identity_bytes = 0

    def _fits(self, call: _AcpToolCall) -> bool:
        return len(self.calls) < self._max_count and self._bytes + call.size <= self._max_bytes

    def remember(self, key: tuple[str, str], current: _AcpToolCall) -> bool:
        if (prior := self.calls.pop(key, None)) is not None:
            self._bytes -= prior.size
        if not self._fits(current):
            for stored_key, call in tuple(self.calls.items()):
                if self._fits(current):
                    break
                if call.complete:
                    del self.calls[stored_key]
                    self._bytes -= call.size
        if not self._fits(current):
            return False
        self.calls[key] = current
        self._bytes += current.size
        return True


def _mcp_servers(entries: list[McpServerEntry]) -> list[dict[str, Any]]:
    rendered = []
    for entry in entries:
        if entry.is_http:
            rendered.append({"type": "http", "name": entry.key, "url": entry.url, "headers": [
                {"name": "Authorization", "value": f"Bearer {entry.credential}"},
            ]})
        else:
            rendered.append({"name": entry.key, "command": entry.command, "args": entry.args,
                             "env": [{"name": name, "value": value} for name, value in entry.env.items()]})
    return rendered


def _session_params(context: TurnContext, working_dir: str, *, native_mcp: McpServerEntry | None = None) -> dict[str, Any]:
    params = {
        "cwd": working_dir, "mcpServers": _mcp_servers([entry for entry in context.mcp_servers if entry is not native_mcp]),
        "_meta": {"antigravity": {"systemPrompt": {"append": context.system_prompt}}},
    }
    if context.resume_id:
        params["sessionId"] = context.resume_id
    return params


def _prompt_params(session_id: str, text: str, challenge: str | None = None) -> dict[str, Any]:
    blocks = [{"type": "text", "text": text}]
    if challenge is not None:
        blocks.append({"type": "text", "text": (
            f"For Octopus HTTP MCP calls initiated by this input, pass {ACP_INPUT_FIELD}={challenge}. "
            "Use this token only for the current input. Do not include it in your reply."
        )})
    return {"sessionId": session_id, "prompt": blocks}


async def _tool_identities(entries: list[McpServerEntry]) -> dict[str, tuple[str, str]]:
    from ..mcp_http import mounted_tool_names

    names: set[str] = set()
    identities: dict[str, tuple[str, str]] = {}
    for entry in entries:
        if entry.key in names:
            raise AcpProtocolError(f"Duplicate Antigravity MCP namespace: {entry.key}")
        names.add(entry.key)
        if not entry.is_http:
            continue
        for tool in await mounted_tool_names(entry.url):
            flattened = f"mcp_{entry.key}_{tool}"
            if flattened in identities and identities[flattened] != (entry.key, tool):
                raise AcpProtocolError(f"Ambiguous Antigravity MCP tool name: {flattened}")
            identities[flattened] = (entry.key, tool)
    return identities


def _conversation_client_capabilities() -> dict[str, Any]:
    return {}


def _legacy_subagent(io: DriverHost, fields: dict[str, Any], identifier: str, call_id: str) -> HarnessEvent:
    reported = fields.get("status")
    status = "failed" if reported == "failed" else "unknown" if reported == "completed" else "running"
    request, attempt = io.input_identity
    title = fields.get("title")
    return HarnessEvent(type="subagent", runtime_metadata={"request_id": request, "attempt_id": attempt, "native": None},
        tool_input={"acp_subagent_invocation": True},
        subagent=SubagentUpdate(task_id=call_id, card_id=call_id, tool_use_id=identifier, tool_call_id=call_id,
                               status=status, description=title if isinstance(title, str) else "",
                               name="Antigravity sub-agent"))


@dataclass
class _SteerPrompt:
    evidence: AcpNativeInputEvidence
    may_have_written: bool = False
    response: dict[str, Any] | None = None


@dataclass(frozen=True)
class _PromptResponse:
    write_order: int
    frame: dict[str, Any]
    steer_input_id: str | None = None


@dataclass(frozen=True)
class _SessionTarget:
    session_id: str


@dataclass(frozen=True)
class AcpChildCancelTarget:
    connection_generation: str
    session_id: str
    foreground_revision: int


class AntigravityDriver(RunDriver):
    input_in_argv = False
    multiplexed = True
    retire_on_result = True
    accepts_retirement_requests = True
    strict_json = True
    strict_event_budget = True
    requires_live_history_commit = True
    closes_observations_without_exit_proof = True
    prompt_finishes_execution = True  # ordinary process-per-session recipe
    child_cancel_enabled = False

    def __init__(self, profile: RuntimeProfile) -> None:
        super().__init__(profile)
        self._ask_settings: AntigravityAskSettings | None = None
        self.mcp_input_binding = McpInputBinding(ACP_INPUT_FIELD, secrets.token_hex(24))
        self._connection = AcpConnection()
        self._reply_identity_key = secrets.token_bytes(32)
        self._business_scope: BusinessInputScope | None = None
        self._record_input: NativeInputRecorder
        self._capabilities: AcpCapabilities | None = None
        self._input: AcpNativeInputEvidence | None = None
        self._working_dir: str | None = None
        self._proof: asyncio.Task[None] | None = None
        self._opening_observation: asyncio.Task[None] | None = None
        self._input_proofs: set[asyncio.Task[None]] = set()
        self._opening: tuple[str, ...] = ()
        self._replay: _OpeningReplay | None = None
        self._replay_validation: asyncio.Task[None] | None = None
        self._verified_history: str | None = None
        self._session_id: str | None = None
        self._resuming_root: str | None = None
        self._compact_advertisement_seen = asyncio.Event()
        self._compact_advertised: bool | None = None
        self._compact_may_have_written = False
        self._compact_return_committed = False
        self._compact_tool_activity: Literal["observed", "unattributed"] | None = None
        self._resumed = False
        self._resume_updates: list[tuple[dict[str, Any], _AcpToolFrame | AcpMessageFrame | None]] = []
        self._resume_cancellations: set[NativeRequest] = set()
        self._resume_usage: dict[bool, tuple[int, int]] = {}
        self._resume_detail_gaps: set[str] = set()
        self._resume_compaction_gaps: set[str] = set()
        self._resume_root_text_gap = False
        self._resume_root_redactor: AcpOutputRedactor | None = None
        self._standard_children = False
        self._form_capable = False
        self._children = AcpChildren()
        self._root_messages = AcpSessionMessages()
        self._child_messages = AcpSessionMessages()
        self._compactions = AcpCompactions()
        self._root_message_limit_reached = False
        self._child_presentation_limit_reached = False
        self._retirement_close_confirmed = False
        self._prompt_id: str | None = None
        self._tail_response: _PromptResponse | None = None
        self._main_stop_reason: str | None = None
        self._terminal_stop_reason: str | None = None
        self._resume_steer_tail: AcpResumeSteerTail | None = None
        self._steers: dict[tuple[str, str], _SteerPrompt] = {}
        self._steer_write_order = 0
        self._possibly_joined_steers = 0
        self._pending_response_tasks: set[asyncio.Task[None]] = set()
        self._overlapping_input = False
        self._opening_observed_before_overlap = False
        self._status: str | None = None
        self._config_options: list[Any] = []
        self._text: list[str] = []
        self._text_bytes = 0
        self._text_group: int | None = None
        self._answer_group = 0
        self._answer_group_observed = False
        self._answer_sealed = False
        self._opening_answer_group: int | None = None
        self._written_steers: dict[str, int] = {}
        self._output: _OutputStream | None = None
        self._child_output: dict[str, _OutputStream] = {}
        self._root_tools = _AcpToolIndex(256, EVENT_BUFFER_BYTES)
        self._child_tools = _AcpToolIndex(64, EVENT_BUFFER_BYTES // 4)
        self._command_tools_observed = False
        self._tool_names: dict[str, tuple[str, str]] = {}
        self._secrets: tuple[str, ...] = ()
        self._activity_scope: Literal["root", "child"] | None = None
        self._activity_coverage_limited = False

    @property
    def native_terminal_status(self) -> str | None:
        return self._status

    def resume_exit(self, *, observations_complete: bool, host_dispatched: bool,
                    host_effects_settled: bool) -> AcpResumeExit | None:
        item = self._input
        tail = self._resume_steer_tail
        reason = self._terminal_stop_reason if tail is not None else self._main_stop_reason
        if (item is None or item.rpc_id is None or self._session_id is None or reason is None
                or self._possibly_joined_steers and tail is None):
            return None
        observations_complete = (
            observations_complete and not self._activity_coverage_limited and not self._child_presentation_limit_reached
            and not any(child.details_truncated for child in self._children.nodes.values())
        )
        unsettled_tools = any(
            progress.reused or progress.status not in _TOOL_TERMINAL
            for index in (self._root_tools, self._child_tools)
            for progress in index.progress_by_call.values() if progress.source.input_group_id == item.rpc_id
        )
        unsettled_children = any(
            child.foreground_pending or (child.work is not None and child.confirmed_stop_reason is None)
            for child in self._children.nodes.values()
        )
        return AcpResumeExit(
            version=1, root_session_id=self._session_id, connection_generation=self._connection.generation,
            rpc_id=item.rpc_id, stop_reason=reason,
            steer_tail=tail, steer_writes=self._written_steers or None, observations_complete=observations_complete,
            host_dispatched=host_dispatched,
            effects_settled=(host_effects_settled and not unsettled_tools and not unsettled_children
                             and self._compact_tool_activity != "unattributed"),
        )

    @property
    def activity_scope(self) -> str | None:
        return self._activity_scope

    def activity_observation(self) -> dict[str, Any]:
        return {
            "acp_session_observed": self._session_id is not None,
            "acp_child_observation_enabled": self._standard_children,
            "activity_coverage_limited": self._activity_coverage_limited,
            "native_stop_reason": self._terminal_stop_reason or self._main_stop_reason,
        }

    @property
    def in_flight_work(self) -> str | None:
        latest = 0.0
        label: str | None = None
        for child in self._children.nodes.values():
            if child.foreground_pending and child.last_progress_at > latest:
                latest, label = child.last_progress_at, f"Child · {child.title}"
        for index in (self._root_tools, self._child_tools):
            for key, progress in index.progress_by_call.items():
                if progress.reused or progress.status in _TOOL_TERMINAL or not progress.last_progress_at:
                    continue
                if progress.last_progress_at < latest:
                    continue
                tool_child = self._children.get(progress.source.session_id)
                if tool_child is not None and not tool_child.foreground_pending:
                    continue
                call = index.calls.get(key)
                latest, label = progress.last_progress_at, f"Tool · {call.name}" if call is not None else "Tool in progress"
        return safe_diagnostic(" ".join(label.split()), limit=96) if label else None

    @property
    def completion_candidate(self) -> bool:
        return (self.prompt_finishes_execution and self._prompt_group_finished()
                and not self._child_work_pending())

    def _prompt_group_finished(self) -> bool:
        return self._tail_response is not None and self._prompt_id is None and not self._steers

    def _child_work_pending(self) -> bool:
        return any(child.foreground_pending for child in self._children.nodes.values())

    def complete_candidate(self, io: DriverHost) -> ParseOutput:
        return self._maybe_finalize(io)

    def end_candidate_questions(self, io: DriverHost) -> None:
        if self._form_capable and self._session_id is not None:
            io.cancel_native_responses(self._session_id, method="elicitation/create", reason="native_resolved")

    @property
    def can_seal_retirement_prefix_when_idle(self) -> bool:
        return not self.retains_retirement_output or self._retirement_close_confirmed

    def child_cancel_target(self, session_id: str) -> AcpChildCancelTarget | None:
        if not self.child_cancel_enabled or self._connection.closed or self._session_id is None or self._replay is not None:
            return None
        child = self._children.get(session_id)
        if child is None or not child.can_cancel or child.confirmed_foreground == "idle":
            return None
        return AcpChildCancelTarget(self._connection.generation, session_id, child.foreground_revision)

    async def cancel_child(self, io: DriverHost, target: AcpChildCancelTarget) -> None:
        scope = self._business_scope
        if scope is None:
            raise AcpProtocolError("The ACP child has no active connection")

        def verify() -> None:
            if self.child_cancel_target(target.session_id) != target:
                raise AcpProtocolError("The ACP child cancellation target changed")

        async with asyncio.timeout(CONTROL_TIMEOUT):
            await io.write_active_control(scope, encode_frame(method="session/cancel", params={"sessionId": target.session_id}),
                                          verify=verify, on_write=lambda: io.cancel_native_responses(target.session_id))

    async def cancel_parent_work(self, io: DriverHost) -> None:
        """Cancel the native parent's work while keeping the execution open."""
        scope, root = self._business_scope, self._session_id
        if scope is None or root is None or not self._standard_children:
            raise AcpProtocolError("The ACP parent has no cancellable execution")

        def verify() -> None:
            if self._session_id != root or self._status is not None or self._replay is not None or not io.input_may_have_run:
                raise AcpProtocolError("The ACP parent cancellation target changed")

        async with asyncio.timeout(CONTROL_TIMEOUT):
            await io.write_active_control(scope, encode_frame(method="session/cancel", params={"sessionId": root}),
                                          verify=verify, on_write=lambda: io.cancel_native_responses(root))

    @property
    def active_input_target(self) -> InputTarget | None:
        if (not self.profile.can_steer or self._connection.closed or self._session_id is None or self._input is None
                or self._prompt_id is None and not any(
                    prompt.may_have_written and prompt.response is None for prompt in self._steers.values()
                )):
            return None
        # The opening binds one root session to this attempt and connection.
        return InputTarget(self._input.input_id, self._input.attempt_id, self._connection.generation,
                           _SessionTarget(self._session_id), "session_scoped")

    @property
    def steering_open(self) -> bool:
        return self.active_input_target is not None

    @property
    def pending_steer_inputs(self) -> frozenset[str]:
        return frozenset(prompt.evidence.input_id for prompt in self._steers.values())

    def diagnostic_secrets(self, context: TurnContext) -> tuple[str, ...]:
        self._secrets = tuple(filter(None, (settings.auth_token, *(
            entry.credential for entry in context.mcp_servers
        ), *(value for entry in context.mcp_servers for name, value in entry.env.items()
             if any(word in name.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "API_KEY"))))))
        assert self.mcp_input_binding is not None
        self._secrets += (self.mcp_input_binding.challenge,)
        return self._secrets

    def validate_replay(self, context: TurnContext) -> None:
        encode_frame(id=RPC_ID_RESERVE, method="session/new", params=_session_params(context, context.working_dir))
        encode_frame(id=RPC_ID_RESERVE, method="session/prompt", params=_prompt_params(
            SESSION_ID_RESERVE, context.prompt, CHALLENGE_RESERVE))

    def build_argv(self, context: TurnContext) -> tuple[list[str], dict[str, Any]]:
        argv, options = super().build_argv(context)
        self._ask_settings = AntigravityAskSettings.for_turn(settings.antigravity_mcp_bwrap_binary, context)
        if self._ask_settings is not None:
            options["private_settings"] = self._ask_settings
        return argv, options

    def installed_input_history(self, *, should_stop: Callable[[], bool] | None = None) -> str | None:
        return self._verified_history

    async def begin_input(self, io: DriverHost, resume_id: str | None, *, operation: Literal["message", "compact"]) -> None:
        request_id, attempt_id = io.input_identity
        self._input = AcpNativeInputEvidence(
            input_id=request_id, attempt_id=attempt_id, connection_generation=self._connection.generation,
            kind="compact" if operation == "compact" else "start",
        )
        self._record_input = io.capture_input_recorder()
        await self._record_input(self._input)
        if operation == "compact":
            io.restrict_mcp_input()

    async def _request(
        self, io: DriverHost, method: str, params: dict[str, Any] | Callable[[str], dict[str, Any]], *,
        on_result: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        scope = self._business_scope
        assert scope is not None
        request = self._connection.request(method, params, on_result=on_result, on_error=on_error)
        async with asyncio.timeout(CONTROL_TIMEOUT), request as (data, response):
            await io.write_active_control(scope, data, on_write=on_write)
            return await response

    async def _request_in_directory(
        self, io: DriverHost, method: str, params: Callable[[str], dict[str, Any]], *,
        on_result: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        cwd: str | None = None

        def bind_directory(path: str) -> dict[str, Any]:
            nonlocal cwd
            cwd = path
            return params(path)

        def written() -> None:
            assert cwd is not None
            self._working_dir = cwd
            if on_write is not None:
                on_write()

        return await self._request(io, method, bind_directory, on_result=on_result, on_error=on_error, on_write=written)

    async def _close_session(
        self, params: dict[str, Any], write: Callable[[bytes], Awaitable[None]], *,
        on_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        request = self._connection.request("session/close", params, on_result=on_result)
        async with asyncio.timeout(CONTROL_TIMEOUT), request as (data, response):
            assert isinstance(data, bytes)
            await write(data)
            await response

    def _replace_config(self, result: dict[str, Any]) -> None:
        self._config_options = _config_option_list(result)

    def _config_value(self, identifier: str) -> Any:
        return next((option.get("currentValue") for option in self._config_options
                     if isinstance(option, dict) and option.get("id") == identifier), None)

    def _discard_resume(self) -> None:
        if self._resuming_root is None:
            return
        self._resuming_root = None
        self._compact_advertised = None
        self._compact_advertisement_seen.clear()
        self._children = AcpChildren()
        self._resume_updates.clear()
        self._resume_cancellations.clear()
        self._resume_detail_gaps.clear()
        self._resume_compaction_gaps.clear()
        self._resume_usage.clear()
        self._resume_root_text_gap = False
        self._resume_root_redactor = None
        self._root_tools.discard_provisional_activity()
        self._child_tools.discard_provisional_activity()
        self._root_messages = AcpSessionMessages()
        self._child_messages = AcpSessionMessages()

    @property
    def compaction_available(self) -> bool:
        return self.profile.can_compact and self._compact_advertised is not False

    @property
    def compact_result(self) -> CompactResult:
        if not self._compact_may_have_written:
            return super().compact_result
        return CompactResult(
            effect="unknown",
            reason=("Antigravity reported tool activity during the compaction request."
                    if self._compact_tool_activity else None),
            connection_generation=self._connection.generation,
            thread_id=self._session_id,
            request_returned=True if self._compact_return_committed else None,
        )

    async def start_compact(self, io: DriverHost, context: TurnContext) -> None:
        await self.start_input(io, context)

    def _require_compact_advertisement(self) -> None:
        if not self._compact_advertised:
            raise HarnessPreparationError(
                "Antigravity did not advertise /compact for this native history.",
                error_code="compact_unavailable",
            )

    async def start_input(self, io: DriverHost, context: TurnContext) -> None:
        from .antigravity_models import AcpModelOptions, InvalidAcpControl

        def control_failure(error: ModelControlError, rpc: AcpRpcError | None = None) -> HarnessPreparationError:
            source = context.setting_sources.get(error.field, "session" if getattr(context, error.field) else "host")
            return HarnessPreparationError(
                self._mask(error.describe_session("antigravity-cli", source)),
                error_code=rpc.error_code if rpc is not None else None,
                error_details=self._redact(rpc.details) if rpc is not None else None,
            )

        assert self._input is not None and self.mcp_input_binding is not None
        compact = context.operation == "compact"
        scope = self._business_scope = io.capture_business_input()
        try:
            if context.service_tier is not None:
                label = "fast speed" if context.service_tier == "fast" else "speed"
                raise ModelControlError("service_tier", f"This backend does not offer {label} controls.")
            self._tool_names = await _tool_identities(context.mcp_servers)
            challenge = self.mcp_input_binding.challenge if not compact and io.mcp_input_available else None
            client_capabilities = _conversation_client_capabilities()
            client_capabilities = {
                **client_capabilities,
                "session": {**object_fields(client_capabilities.get("session")), "compaction": {}},
            }
            self._standard_children = isinstance(client_capabilities.get("subagents"), dict)
            self._form_capable = isinstance(object_fields(client_capabilities.get("elicitation")).get("form"), dict)
            self.retains_retirement_output = self._standard_children
            response = await self._request(io, "initialize", initialize_params(client_capabilities))
            capabilities = self._capabilities = AcpCapabilities.read(response)
            if (not capabilities.http_mcp or not capabilities.append_system_prompt
                    or (context.resume_id and not capabilities.resume)):
                raise AcpProtocolError("Antigravity lacks the required ACP v1 conversation capabilities")
            method = "session/resume" if context.resume_id else "session/new"
            # Bind the wire identity and initial options in the reader. Later
            # notifications must stay newer even while SQLite commits the ID.
            def opened(session: dict[str, Any]) -> None:
                identifier = session.get("sessionId", context.resume_id)
                if not isinstance(identifier, str) or not identifier or (context.resume_id and identifier != context.resume_id):
                    raise AcpProtocolError(f"ACP {method} returned a different or invalid session identity")
                self._replace_config(session)
                self._session_id = identifier
                self._resumed = self._resuming_root is not None
                self._resuming_root = None
                if self._resumed and self._standard_children:
                    self._output = _OutputStream(AcpOutputRedactor(self._secrets))

            def opening_written() -> None:
                self._resuming_root = context.resume_id

            ask = self._ask_settings
            native_mcp = ask.entry if ask is not None and ask.materialized else None
            try:
                initial = AcpModelOptions.read(await self._request_in_directory(
                    io, method, lambda cwd: _session_params(context, cwd, native_mcp=native_mcp),
                    on_result=opened, on_error=self._discard_resume, on_write=opening_written,
                ))
            finally:
                self._discard_resume()
            working_dir = self._working_dir
            assert working_dir is not None
            defaults = None
            evidence = None
            uses_defaults = False
            if context.resume_id is None:
                defaults = initial.native_defaults()
                evidence = io.observe_model_defaults(working_dir, defaults)

            async def native_defaults() -> NativeModelDefaults | None:
                nonlocal defaults, evidence, uses_defaults
                uses_defaults = True
                if defaults is None:
                    evidence = await io.discover_native_defaults(working_dir)
                    defaults = evidence.defaults if evidence is not None else None
                return defaults

            async def configure(field: Literal["model", "reasoning_effort"], value: str) -> AcpModelOptions:
                control = "model" if field == "model" else "thought_level"
                try:
                    result = await self._request(io, "session/set_config_option", {
                        "sessionId": self._session_id, "configId": control, "value": value,
                    }, on_result=self._replace_config)
                except AcpRpcError as error:
                    # Invalid parameters is a known control refusal. Preserve
                    # auth and protocol errors under their original category.
                    if error.error_code == "-32602":
                        raise control_failure(ModelControlError(field, str(error)), error) from error
                    raise
                return AcpModelOptions.read(result)

            identifier = self._session_id
            assert identifier is not None
            self._input = self._input.model_copy(update={"thread_id": identifier})
            await self._record_input(self._input)
            model = resolve_antigravity_model(
                context.model, await native_defaults() if context.model is None else None, initial.model.labels,
            )
            selected = initial
            if initial.model.current != model or self._config_value("model") != model:
                selected = await configure("model", model)
            if selected.model.current != model:
                raise ModelControlError("model", "Antigravity did not confirm the selected model.")
            if selected.thought is not None and context.reasoning_effort is None and not uses_defaults:
                await native_defaults()
            effort = resolve_antigravity_effort(model, context.reasoning_effort, selected.selected_option(defaults))
            if effort is not None and selected.thought is not None:
                if selected.thought.current != effort or self._config_value("thought_level") != effort:
                    selected = await configure("reasoning_effort", effort)
                if selected.model.current != model:
                    raise ModelControlError("model", "Antigravity changed the selected model while applying the reasoning effort.")
                if selected.thought is None or selected.thought.current != effort:
                    raise ModelControlError("reasoning_effort", "Antigravity did not confirm the selected reasoning effort.")
            if compact:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._compact_advertisement_seen.wait(), COMPACT_ADVERTISEMENT_TIMEOUT)
                self._require_compact_advertisement()
            if self._output is None:
                self._output = _OutputStream(AcpOutputRedactor(self._secrets))
            rpc_id = new_rpc_id()
            prompt = _prompt_params(identifier, "/compact" if compact else context.prompt, challenge)
            data = encode_frame(id=rpc_id, method="session/prompt", params=prompt)
            self._input = self._input.model_copy(update={"rpc_id": rpc_id, "state": "unknown"})
            await io.authorize_input()
        except ModelControlError as error:
            raise control_failure(error) from error
        except InvalidAcpControl as error:
            raise control_failure(ModelControlError(error.field, str(error))) from error
        except HarnessDeadlineExceeded:
            raise
        except (AcpProtocolError, HarnessOneshotError, TimeoutError, ValueError) as error:
            details = self._redact(error.details) if isinstance(error, AcpRpcError) else None
            raise HarnessPreparationError(self._mask(str(error)), error_code=getattr(error, "error_code", None),
                                          error_details=details) from error

        def verify_config() -> None:
            if compact:
                self._require_compact_advertisement()
            io.verify_model_revision(working_dir)
            if uses_defaults and evidence is not None:
                try:
                    evidence.verify()
                except HarnessOneshotError as error:
                    raise HarnessPreparationError(str(error), error_code="configuration_changed") from error
            try:
                current = AcpModelOptions.read({"configOptions": self._config_options})
            except InvalidAcpControl as error:
                raise control_failure(ModelControlError(error.field, f"{error}.")) from error
            except AcpProtocolError as error:
                raise control_failure(ModelControlError(
                    "model", "Antigravity changed the selected model controls before sending the prompt.",
                )) from error
            if current.model.current != model:
                raise control_failure(ModelControlError(
                    "model", "Antigravity changed the selected model before sending the prompt.",
                ))
            if (current.thought.current if current.thought else None) != effort:
                raise control_failure(ModelControlError(
                    "reasoning_effort", "Antigravity changed the selected reasoning effort before sending the prompt.",
                ))

        def mark_write() -> None:
            self._prompt_id = rpc_id
            self._compact_may_have_written = compact
            self._resume_root_text_gap = False
            if io.needs_input_history_proof:
                self._opening = tuple(block["text"] for block in prompt["prompt"])

        try:
            await self._record_input(self._input)
            await io.write_business_input(scope, data, working_dir=working_dir, verify=verify_config, on_write=mark_write)
            if self._standard_children:
                await io.deliver_driver_output(lambda: ParseOutput(self._present_announcements(io), activity=False))
        except (Exception, asyncio.CancelledError):
            if not io.input_may_have_run:
                # A cancelled wait may have committed the reservation.
                # The original writer still knows that stdin was untouched.
                await self._record_input(self._input.model_copy(update={"state": "rejected"}), only_if_reserved=True)
            raise

    async def steer(self, io: DriverHost, text: str, *, input_id: str | None,
                    target: InputTarget | None) -> InputDispatch:
        scope = io.capture_business_input()
        if (target is None or not isinstance(target.provider, _SessionTarget) or input_id is None
                or scope is not self._business_scope or target != self.active_input_target):
            raise SteerNotAccepted("The original ACP target is closed")
        if input_id in self.pending_steer_inputs:
            raise SteerNotAccepted("The ACP target cannot reserve another input")
        if len(self._steers) >= MAX_PENDING_STEERS:
            raise SteerNotAccepted("The ACP target has too many pending inputs", reason_code="steer_pending_limit")
        if self._steer_write_order >= MAX_ACP_STEER_WRITE_ORDER:
            raise SteerNotAccepted("The ACP execution reached its input retention limit", reason_code="steer_retention_limit")
        rpc_id = new_rpc_id()
        session_id = target.provider.session_id
        challenge = secrets.token_hex(24) if io.mcp_input_available else None
        try:
            data = encode_frame(id=rpc_id, method="session/prompt", params=_prompt_params(session_id, text, challenge))
        except ValueError as error:
            raise SteerNotAccepted(str(error)) from error
        reserved = AcpNativeInputEvidence(
            input_id=input_id, attempt_id=target.attempt_id, owner_request_id=target.owner_request_id,
            kind="steer", connection_generation=target.connection_generation, thread_id=session_id,
        )
        prompt = _SteerPrompt(reserved.model_copy(update={"rpc_id": rpc_id, "state": "unknown"}))
        correlation = (target.connection_generation, rpc_id)
        self._steers[correlation] = prompt
        marking_send = False

        def verify_target() -> None:
            if target != self.active_input_target:
                raise SteerNotAccepted("The original ACP target is closed")

        def verify_write() -> None:
            verify_target()
            if challenge is not None:
                if not io.mcp_input_available:
                    raise SteerNotAccepted("The ACP execution no longer permits its input binding")
                self._retain_input_secret(io, challenge)

        def register_binding() -> None:
            if challenge is not None:
                io.activate_mcp_steer(scope, input_id, challenge)

        def mark_write() -> None:
            if not self._overlapping_input:
                self._opening_observed_before_overlap = io.mcp_opening_input_observed
            self._overlapping_input = prompt.may_have_written = True
            self._possibly_joined_steers += 1
            assert prompt.evidence.write_order is not None
            self._written_steers[input_id] = prompt.evidence.write_order

        async def prepare_write() -> None:
            nonlocal marking_send
            verify_target()
            if self._steer_write_order >= MAX_ACP_STEER_WRITE_ORDER:
                raise SteerNotAccepted("The ACP execution reached its input retention limit", reason_code="steer_retention_limit")
            self._steer_write_order += 1
            prompt.evidence = prompt.evidence.model_copy(update={"write_order": self._steer_write_order})
            marking_send = True
            await self._record_input(prompt.evidence)

        try:
            await self._record_input(reserved)
            await io.write_steering_input(scope, data, working_dir=self._working_dir, prepare=prepare_write,
                                          verify=verify_write, before_write=register_binding, on_write=mark_write)
        except (Exception, asyncio.CancelledError) as error:
            if prompt.may_have_written:
                if not isinstance(error, asyncio.CancelledError):
                    io.fail_stream("native_input_write_failed", io.format_exception(error))
            else:
                try:
                    if marking_send:
                        rejected = prompt.evidence.model_copy(update={"state": "rejected"})
                        # The protected commit may finish under repeated Stop.
                        # Owner verifies the durable marker again before requeue.
                        with suppress(asyncio.CancelledError):
                            await self._record_input(rejected, only_if_reserved=True)
                finally:
                    self._steers.pop(correlation, None)
                    if self._tail_response is not None:
                        with suppress(asyncio.CancelledError):
                            await complete_cleanup(io.deliver_driver_output(lambda: self._observe_prompt_group(io)))
                        io.recheck_completion_candidate()
                if isinstance(error, SteerNotAccepted):
                    raise
                raise SteerNotAccepted("ACP steer ended before writing") from error
        return InputDispatch(input_id, rpc_id, "pending")

    def _retain_input_secret(self, io: DriverHost, challenge: str) -> None:
        self._secrets += (challenge,)
        io.redact_mcp_input_challenge(challenge)
        for stream in (self._output, *self._child_output.values()):
            if stream is not None and stream.redactor is not None:
                stream.redactor.add_secret(challenge)
        if self._resume_root_redactor is not None:
            self._resume_root_redactor.add_secret(challenge)
        self._compactions.add_secret(challenge)

    def _mask(self, text: str) -> str:
        return diagnostic_text(text, secrets=self._secrets)

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._mask(value)
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        if isinstance(value, dict):
            header_name = value.get("name")
            sensitive_header = isinstance(header_name, str) and sensitive_field(header_name)
            return {
                self._mask(key): "[redacted]" if sensitive_field(key) or (sensitive_header and key == "value")
                else self._redact(item)
                for key, item in value.items() if key != ACP_INPUT_FIELD
            }
        return value

    def _flush_text(self) -> list[HarnessEvent]:
        if not self._text:
            return []
        text = "".join(self._text)
        self._text.clear()
        self._text_bytes = 0
        if diagnostic := _text_diagnostic(text):
            logger.debug("Antigravity output contains diagnostic prefix: %s", diagnostic)
        return [HarnessEvent(type="text", content=text, answer_source=self._answer_source(),
                             answer_group=self._text_group)]

    def _answer_source(self) -> AcpAnswerSource | None:
        if self._session_id is None or self._input is None or self._input.rpc_id is None:
            return None
        return AcpAnswerSource(kind="acp", session_id=self._session_id, root_session_id=self._session_id,
                               input_group_id=self._input.rpc_id)

    def _root_observation_source(self, io: DriverHost) -> AcpRecordSource | None:
        if io.input_may_have_run:
            return self._answer_source()
        if self._resumed and self._standard_children and self._session_id is not None:
            return AcpRecordSource(kind="acp", session_id=self._session_id, root_session_id=self._session_id)
        return None

    def _project_output(self, stream: _OutputStream, events: list[HarnessEvent], *, interrupted: bool = False) -> list[HarnessEvent]:
        projected: list[HarnessEvent] = []
        for event in events:
            if event.type == "thinking":
                if stream is self._output:
                    projected.extend(self._flush_text())
                self._project_thinking(stream, event, projected)
                continue
            self._seal_thinking(stream, projected, truncated=interrupted)
            if stream is not self._output:
                projected.append(replace(event, type="text", text_purpose="child") if event.type == "text_delta" else event)
                continue
            if event.type == "text_delta":
                assert event.content
                if event.answer_group is None:
                    projected.extend(self._flush_text())
                    projected.append(replace(event, type="text"))
                    continue
                if self._text_group != event.answer_group:
                    projected.extend(self._flush_text())
                    self._text_group = event.answer_group
                self._text.append(event.content)
                self._text_bytes += len(event.content.encode())
                projected.append(event)
                if self._text_bytes >= 256 * 1024:
                    projected.extend(self._flush_text())
            elif event.type != "native_empty_answer_chunk":
                projected.extend(self._flush_text())
                projected.append(event)
        return projected

    def _project_thinking(self, stream: _OutputStream, event: HarnessEvent, projected: list[HarnessEvent]) -> None:
        assert event.content is not None
        remaining = event.content.encode()
        while remaining:
            block = stream.thinking
            if block is None:
                block = replace(event, content="", tool_input={
                    **(event.tool_input or {}),
                    "thinking_block_id": secrets.token_hex(16),
                })
            text = block.content or ""
            budget = _THINKING_BLOCK_BYTES - len(text.encode())
            piece = remaining[:budget].decode(errors="ignore")
            size = len(piece.encode())
            if piece:
                remaining = remaining[size:]
                block = replace(block, content=text + piece)
                stream.thinking = block
                preview = replace(block, type="thinking_delta")
                if (projected and projected[-1].type == "thinking_delta"
                        and projected[-1].tool_input == preview.tool_input):
                    projected[-1] = preview
                else:
                    projected.append(preview)
            if remaining or size == budget:
                self._seal_thinking(stream, projected)

    def _seal_thinking(self, stream: _OutputStream, projected: list[HarnessEvent], *, truncated: bool = False) -> None:
        block, stream.thinking = stream.thinking, None
        if block is not None:
            if truncated:
                block = replace(block, tool_input={**(block.tool_input or {}), "thinking_truncated": True})
            projected.append(block)

    def _ordered_output(self, io: DriverHost, events: list[HarnessEvent], *,
                        activity: bool = True, retain: bool = True) -> ParseOutput:
        activity = activity and not self._answer_sealed
        projected: list[HarnessEvent] = []
        for event in events:
            stream = self._stream_for(event)
            if stream is None or (redactor := stream.redactor) is None:
                continue
            source = event.observation_source
            if stream is self._output and not self._answer_sealed and (
                event.type == "native_empty_answer_chunk"
                or isinstance(source, AcpRecordSource) and source.input_group_id is not None
            ):
                if event.type in {"text_delta", "native_empty_answer_chunk"}:
                    self._answer_group_observed = True
                    event = replace(event, answer_group=self._answer_group)
                elif event.type == "tool_use" or (event.tool_patch or {}).get("mode") == "snapshot":
                    self._answer_group += 1
                    self._answer_group_observed = False
            content = event.content
            # A text frame can exceed a child's queue allowance even when no
            # undecided text is buffered. Feed Unicode slices through the same
            # redactor, with room for worst-case JSON escaping and the envelope.
            split = stream is not self._output and event.type in {"thinking", "text_delta"} and bool(content)
            frame = AcpTextFrame(_CHILD_ANSWER_FRAME_CHARS) if split and event.type == "text_delta" else None
            pieces = (
                ((replace(event, content=content[index:index + _CHILD_TEXT_CHARS]), index + _CHILD_TEXT_CHARS >= len(content))
                 for index in range(0, len(content), _CHILD_TEXT_CHARS))
                if split and content is not None else iter(((event, True),))
            )
            batches = (
                (redactor.feed(piece, frame=frame, final_piece=final_piece) for piece, final_piece in pieces)
                if retain else redactor.scan_omitted_text(content or "")
            )
            for safe in batches:
                if safe is None:
                    if stream is self._output:
                        projected.extend(self._finish_output(complete=False))
                        io.fail_stream("native_output_overflow", "Antigravity output exceeded the bounded handoff capacity")
                        return ParseOutput(projected, activity=activity)
                    child = self._children.get(stream.child_session_id) if stream.child_session_id is not None else None
                    if child is not None:
                        child.record_detail_loss()
                    interrupted = self._finish_stream(stream, complete=False)
                    if event.type == "thinking" and not any(item.type == "thinking" for item in interrupted):
                        self._project_thinking(stream, replace(event, content="Further thinking was not collected."), interrupted)
                        self._seal_thinking(stream, interrupted, truncated=True)
                    projected.extend(interrupted)
                    if frame is not None:
                        incomplete: list[HarnessEvent] = []
                        frame.publish(event, incomplete, truncated=True)
                        projected.extend(self._project_output(stream, incomplete))
                    break
                projected.extend(self._project_output(stream, safe))
        return ParseOutput(projected, activity=activity)

    def _stream_for(self, event: HarnessEvent) -> _OutputStream | None:
        source = event.observation_source
        if event.observation_work is None:
            if isinstance(source, AcpRecordSource) and source.session_id != source.root_session_id:
                return None
            return self._output
        # Only the already bound observation can address a child stream.
        if (not isinstance(source, AcpRecordSource)
                or source.root_session_id != self._session_id or source.session_id == source.root_session_id):
            return None
        card = event.observation_work.card_id
        if (stream := self._child_output.get(card)) is not None:
            return stream if stream.child_session_id == source.session_id else None
        if len(self._child_output) >= WORK_OBSERVATION_LIMIT:
            return None
        stream = _OutputStream(AcpOutputRedactor(self._secrets,
            max_events=EVENT_BUFFER_COUNT // WORK_OBSERVATION_LIMIT,
            max_bytes=EVENT_BUFFER_BYTES // WORK_OBSERVATION_LIMIT), child_session_id=source.session_id)
        self._child_output[card] = stream
        return stream

    def _finish_stream(self, stream: _OutputStream, *, complete: bool,
                       answer_complete: bool = False) -> list[HarnessEvent]:
        redactor, stream.redactor = stream.redactor, None
        events = self._project_output(
            stream, redactor.finish(complete=complete, answer_complete=answer_complete), interrupted=not complete,
        ) if redactor else []
        self._seal_thinking(stream, events, truncated=not complete)
        return events

    def _seal_answer(self) -> list[HarnessEvent]:
        stream = self._output
        events = self._flush_text()
        if stream is not None:
            self._seal_thinking(stream, events)
            if stream.redactor is not None:
                stream.redactor.seal_answer()
        # Already observed deltas keep their answer group even if the matcher
        # needs later bytes to decide which suffix can be saved.
        self._answer_sealed = True
        return events

    def _finish_output(self, *, complete: bool, answer_complete: bool = False,
                       disconnected: bool = False) -> list[HarnessEvent]:
        events = self._finish_stream(
            self._output, complete=complete, answer_complete=answer_complete,
        ) if self._output is not None else []
        self._output = None
        for _, messages in self._root_messages.finish(complete=lambda _: complete):
            events.extend(messages)
        events.extend(self._finish_child_output(complete=complete, disconnected=disconnected))
        return [*events, *self._flush_text()]

    def _finish_child_output(self, *, complete: bool, disconnected: bool = False) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []

        def child_complete(child: AcpChild) -> bool:
            return complete and not child.details_truncated and not (disconnected and child.foreground_pending)

        for stream in self._child_output.values():
            session = stream.child_session_id
            assert session is not None
            child = self._children.nodes[session]
            events.extend(self._admit_child_details(child, self._finish_stream(
                stream, complete=child_complete(child),
            )))
        self._child_output.clear()

        def complete_message(source: AcpRecordSource) -> bool:
            return child_complete(self._children.nodes[source.session_id])

        for source, messages in self._child_messages.finish(complete=complete_message):
            child = self._children.nodes[source.session_id]
            events.extend(self._admit_child_message_prefix(child, messages))
        return events

    def _finish_compactions(self) -> list[HarnessEvent]:
        events = []
        for event in self._compactions.finish():
            source = event.observation_source
            child = self._children.get(source.session_id) if isinstance(source, AcpRecordSource) else None
            events.extend(self._admit_child_details(child, [event]))
        return events

    def _update(self, io: DriverHost, params: dict[str, Any], *,
                staged: _AcpToolFrame | AcpMessageFrame | None = None, replayed: bool = False) -> ParseOutput:
        session = params.get("sessionId")
        root_id = self._session_id or self._resuming_root
        if root_id is None or not isinstance(session, str):
            return ParseOutput()
        root = session == root_id
        child = self._children.get(session) if not root else None
        if not root and child is None:
            return ParseOutput()
        update = object_fields(params.get("update"))
        kind = update.get("sessionUpdate")
        source = self._root_observation_source(io)
        if kind == "subagent_update" and self._standard_children:
            subject = update.get("sessionId")
            previous = self._children.get(subject) if isinstance(subject, str) else None
            prior_state = (previous.state, previous.stop_reason) if previous is not None else (None, None)
            prior_confirmed = (previous.confirmed_foreground, previous.confirmed_stop_reason) if previous else (None, None)
            prior_labels = (previous.title, previous.description) if previous is not None else None
            historical = self._replay is not None and self._replay.phase == "loading"
            try:
                announced = self._children.announce(root_id, session, update, self._mask,
                                                    original_directory=self._working_dir,
                                                    historical=historical,
                                                    accept_labels=isinstance(subject, str)
                                                    and subject not in self._resume_detail_gaps)
            except AcpChildCapacityExceeded as error:
                io.fail_stream("native_control_overflow", str(error))
                return ParseOutput()
            if announced is None or historical:
                return ParseOutput()
            confirmed_changed = (announced.confirmed_foreground, announced.confirmed_stop_reason) != prior_confirmed
            if confirmed_changed and announced.confirmed_stop_reason == "cancelled":
                if self._resuming_root is not None:
                    self._resume_cancellations.update(io.pending_native_responses(announced.session_id))
                else:
                    io.cancel_native_responses(announced.session_id)
            elif confirmed_changed and prior_confirmed[0] in {"running", "requires_action"} and not announced.foreground_pending:
                io.cancel_native_responses(announced.session_id, method="elicitation/create", reason="native_resolved")
            if source is None:
                return ParseOutput()
            state_changed = (announced.state, announced.stop_reason) != prior_state
            activity = not self._answer_sealed and confirmed_changed
            if announced.work is None:
                return ParseOutput(self._child_presentation_gap(), activity=activity)
            events = self._present_work(announced, source)
            if not events:
                if state_changed:
                    events.append(announced.observe(root_id, source.input_group_id))
                if (announced.title, announced.description) != prior_labels:
                    events.extend(self._children.admit_labels(announced, source))
            return ParseOutput(events, activity=activity)
        if root and kind == "available_commands_update":
            commands = update.get("availableCommands")
            if isinstance(commands, list) and all(
                isinstance(command, dict) and isinstance(command.get("name"), str) and command["name"]
                for command in commands
            ):
                self._compact_advertised = any(command["name"] == "compact" for command in commands)
                self._compact_advertisement_seen.set()
            else:
                self._compact_advertised = False
                self._compact_advertisement_seen.clear()
            return ParseOutput(activity=False)
        if self._session_id is None:
            return ParseOutput()
        if kind in COMPACTION_UPDATES:
            if self._retirement_close_confirmed or child is not None and not child.accepts_details:
                return ParseOutput(activity=False)
            origin = child.source(root_id, None) if child is not None else AcpRecordSource(
                kind="acp", session_id=root_id, root_session_id=root_id,
            )
            origin = origin.model_copy(update={"connection_generation": self._connection.generation})
            events = list(self._compactions.observe(
                update, origin, child.work if child is not None else None,
                during_resume=replayed or self._resumed and not io.input_may_have_run,
                secrets=self._secrets, mask=self._mask, redact=self._redact,
            ))
            if child is not None:
                collected = []
                for event in events:
                    if event.type == "collection_error":
                        child.record_detail_loss(stop=False)
                    else:
                        collected.extend(self._admit_child_details(child, [event]))
                events = collected
            if self._output is not None:
                return self._ordered_output(io, events, activity=False)
            return ParseOutput(events, activity=False)
        if root and kind == "config_option_update":
            self._replace_config(update)
            event = HarnessEvent(type="config_options", raw=self._redact({
                "configOptions": self._config_options,
            }))
            if not io.input_may_have_run:
                return ParseOutput([event], activity=False)
            if self._output is not None:
                return self._ordered_output(io, [event], activity=False)
            return ParseOutput()
        if source is None or child is None and self._output is None:
            return ParseOutput()
        observation_source = child.source(root_id, source.input_group_id) if child else source
        if kind in _TOOL_UPDATES:
            tool_frame = staged if isinstance(staged, _AcpToolFrame) else self._observe_tool(io, update, observation_source, child)
            if tool_frame is None:
                return ParseOutput(activity=False)
            return self._tool_update(io, update, child, tool_frame)
        if self._standard_children and kind in _SESSION_MESSAGE_UPDATES:
            frame = staged if isinstance(staged, AcpMessageFrame) else None
            return self._message_update(io, update, observation_source, child, frame)
        text = _output_text(update)
        if child is not None and not child.accepts_details:
            events = self._child_presentation_gap() if child.work is None else []
            return ParseOutput(events, activity=not self._answer_sealed and bool(text))
        if text is not None:
            if not text:
                if root and io.input_may_have_run and kind == "agent_message_chunk":
                    return self._ordered_output(io, [HarnessEvent(type="native_empty_answer_chunk")], activity=False)
                return ParseOutput(activity=False)
            if kind == "agent_thought_chunk":
                event = HarnessEvent(type="thinking", content=text, tool_input={"provider": "antigravity-cli"},
                                     observation_source=observation_source, observation_work=child.work if child else None)
            else:
                event = HarnessEvent(type="text_delta", content=text, observation_source=observation_source,
                                     observation_work=child.work if child else None, answer_source=source if root else None)
            retain = not root or not self._resume_root_text_gap
            return self._ordered_output(io, [event], activity=retain, retain=retain)
        return ParseOutput(activity=False)

    def _message_update(self, io: DriverHost, update: dict[str, Any], source: AcpRecordSource, child: AcpChild | None,
                        frame: AcpMessageFrame | None) -> ParseOutput:
        messages = self._root_messages if child is None else self._child_messages
        staged = frame is not None
        if frame is None:
            frame = messages.observe(update, source, self._mask)
            if (frame is not None and frame.activity_limited and not self._answer_sealed
                    and io.admission_closed_at is None):
                self._activity_coverage_limited = True
        activity = frame is not None and frame.activity and not self._answer_sealed
        if child is not None and not child.accepts_details:
            events = self._child_presentation_gap() if child.work is None else []
            return ParseOutput(events, activity=activity)
        if frame is None:
            return ParseOutput(activity=False)
        events, truncated = messages.project(update, frame, child.work if child else None, staged=staged,
                                             secrets=self._secrets, mask=self._mask, redact=self._redact)
        if child is not None and events:
            events = self._admit_child_message_prefix(child, events)
            if not child.accepts_details:
                messages.reject_projection(frame)
        if truncated:
            if child is not None:
                child.record_detail_loss()
            elif not self._root_message_limit_reached:
                self._root_message_limit_reached = True
                events.append(HarnessEvent(type="collection_error", error_code="native_observation_truncated",
                                           observation_budget="coverage",
                                           content="Additional Antigravity root communications were not collected."))
        return ParseOutput(events, activity=activity)

    def _present_announcements(self, io: DriverHost) -> list[HarnessEvent]:
        source = self._root_observation_source(io)
        if source is None or self._replay is not None:
            return []
        events = []
        for child in self._children.nodes.values():
            if child.announced and not child.presented:
                events.extend(self._child_presentation_gap() if child.work is None else self._present_work(child, source))
        return events

    def _child_presentation_gap(self) -> list[HarnessEvent]:
        if self._child_presentation_limit_reached:
            return []
        self._child_presentation_limit_reached = True
        return [HarnessEvent(type="collection_error", error_code="native_observation_truncated",
                             observation_budget="coverage",
                             content="Some Antigravity child observations could not be collected.")]

    def _present_work(self, child: AcpChild, source: AcpRecordSource) -> list[HarnessEvent]:
        branch = []
        current: AcpChild | None = child
        while current is not None and current.work is not None and not current.presented:
            branch.append(current)
            current = self._children.get(current.parent_id)
        for member in branch:
            member.presented = True
        return [event for member in reversed(branch) for event in self._children.present(member, source)]

    def _admit_child_details(self, child: AcpChild | None, events: list[HarnessEvent]) -> list[HarnessEvent]:
        if child is not None and any((event.tool_input or {}).get("text_truncated") is True for event in events):
            child.record_detail_loss(stop=False)
        events = self._children.admit_details(child, events)
        if child is None or not events:
            return events
        source = events[0].observation_source
        assert isinstance(source, AcpRecordSource)
        return [*self._present_work(child, source), *events]

    def _admit_child_message_prefix(self, child: AcpChild, messages: list[HarnessEvent]) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []
        for message in messages:
            admitted = self._admit_child_details(child, [message])
            if not admitted:
                # An append after a missing replacement or body fragment
                # would attach to an unrelated or incomplete saved prefix.
                break
            events.extend(admitted)
        return events

    def _stage_resume_update(self, io: DriverHost, params: dict[str, Any], update: dict[str, Any]) -> None:
        session = params.get("sessionId")
        root_id = self._resuming_root
        if root_id is None or not isinstance(session, str):
            return
        child = self._children.get(session)
        root = session == root_id
        if not root and child is None:
            return
        # Keep activity evidence even when the observation cannot be staged.
        # The matched resume response publishes no activity.
        staged: _AcpToolFrame | AcpMessageFrame | None = None
        messages = self._root_messages if root else self._child_messages
        kind = update.get("sessionUpdate")
        text = _output_text(update)
        if kind in _OUTPUT_CHUNKS and not text:
            return
        if kind in (*_TOOL_UPDATES, *_SESSION_MESSAGE_UPDATES):
            source = child.source(root_id, None) if child else AcpRecordSource(
                kind="acp", session_id=root_id, root_session_id=root_id,
            )
            if kind in _TOOL_UPDATES:
                staged = self._observe_tool(io, update, source, child)
            else:
                staged = messages.observe(update, source, self._mask)
            if staged is None:
                return
        if child is not None and not child.accepts_details:
            return
        if session not in self._resume_detail_gaps:
            count, used = self._resume_usage.get(root, (0, 0))
            size = len(json.dumps(params))
            if count < EVENT_BUFFER_COUNT // 4 and used + size <= EVENT_BUFFER_BYTES // 4:
                self._resume_updates.append((params, staged))
                self._resume_usage[root] = count + 1, used + size
                return
            self._resume_detail_gaps.add(session)
        if kind in COMPACTION_UPDATES:
            self._resume_compaction_gaps.add(session)
        if root:
            if isinstance(staged, AcpMessageFrame):
                messages.discard_staged_frame(staged)
            elif text:
                self._retain_resume_root_redaction(root_id, text)

    def _retain_resume_root_redaction(self, root_id: str, text: str) -> None:
        chunks = [text]
        if not self._resume_root_text_gap:
            self._resume_root_text_gap = True
            self._resume_root_redactor = AcpOutputRedactor(self._secrets)
            # Rebuild only the matcher state. The staged prefix is projected
            # once, with its original attribution, on the matched response.
            chunks[:0] = [
                prefix for params, _ in self._resume_updates
                if params.get("sessionId") == root_id and (prefix := _output_text(params["update"]))
            ]
        if (redactor := self._resume_root_redactor) is None:
            return
        for chunk in chunks:
            for safe in redactor.scan_omitted_text(chunk):
                if safe is None:
                    self._resume_root_redactor = None
                    return

    def _promote_resume_updates(self, io: DriverHost) -> ParseOutput:
        io.cancel_pending_native_responses(self._resume_cancellations)
        self._resume_cancellations.clear()
        events = self._present_announcements(io)
        root_text_gap = self._resume_root_text_gap
        self._resume_root_text_gap = False
        for params, staged in self._resume_updates:
            events.extend(self._receive_update(io, params, staged=staged, replayed=True).events)
        for event in self._compactions.break_resume_continuity(self._resume_compaction_gaps):
            source = event.observation_source
            assert isinstance(source, AcpRecordSource)
            events.extend(self._admit_child_details(self._children.get(source.session_id), [event]))
        self._resume_compaction_gaps.clear()
        self._resume_root_text_gap = root_text_gap
        if root_text_gap and (stream := self._output) is not None:
            events.extend(self._finish_stream(stream, complete=False))
            stream.redactor, self._resume_root_redactor = self._resume_root_redactor, None
            if stream.redactor is None:
                io.fail_stream("native_output_overflow", "Antigravity resume redaction exceeded the bounded capacity")
        for _, messages in self._root_messages.finish_staging():
            events.extend(messages)
        for source, messages in self._child_messages.finish_staging(truncated_sessions=self._resume_detail_gaps):
            events.extend(self._admit_child_message_prefix(self._children.nodes[source.session_id], messages))
        root_source = self._root_observation_source(io)
        for session in self._resume_detail_gaps:
            if (truncated := self._children.get(session)) is not None:
                if truncated.work and (child_stream := self._child_output.get(truncated.work.card_id)):
                    events.extend(self._admit_child_details(truncated, self._finish_stream(child_stream, complete=False)))
                truncated.record_detail_loss()
                if coverage := truncated.report_truncation(root_source):
                    events.append(coverage)
            elif session == self._session_id:
                events.append(HarnessEvent(type="collection_error", error_code="native_observation_truncated",
                                           observation_budget="coverage",
                                           content="Additional Antigravity root observations during resume were not collected."))
        self._resume_updates.clear()
        self._resume_detail_gaps.clear()
        self._resume_usage.clear()
        return ParseOutput(events, activity=False)

    def _receive_update(self, io: DriverHost, params: dict[str, Any], *,
                        staged: _AcpToolFrame | AcpMessageFrame | None = None, replayed: bool = False) -> ParseOutput:
        update = object_fields(params.get("update"))
        kind = update.get("sessionUpdate")
        if self._replay is not None and self._replay.phase == "closed":
            return ParseOutput()
        if self._replay is not None and self._replay.phase == "loading":
            self._replay.update(params)
            if kind != "subagent_update":
                return ParseOutput()
        if self._replay is not None and self._replay.phase == "verified" and kind in COMPACTION_UPDATES:
            # Untagged load-tail frames can follow the matched response.
            return ParseOutput(activity=False)
        if self._resuming_root is not None and (
            kind in COMPACTION_UPDATES or self._standard_children and
            kind in (*_TOOL_UPDATES, *_SESSION_MESSAGE_UPDATES, *_OUTPUT_CHUNKS)
        ):
            self._stage_resume_update(io, params, update)
            return ParseOutput()
        opening = self._present_announcements(io) if self._standard_children else []
        output = self._update(io, params, staged=staged, replayed=replayed)
        session = params.get("sessionId")
        if kind not in _SESSION_MESSAGE_UPDATES and kind not in COMPACTION_UPDATES and isinstance(session, str) and output.events and all(
            event.type not in {"subagent", "collection_error"} for event in output.events
        ):
            output.events = self._admit_child_details(self._children.get(session), output.events)
        subject = update.get("sessionId") if kind == "subagent_update" else session
        if isinstance(subject, str) and (child := self._children.get(subject)) is not None:
            if coverage := child.report_truncation(self._root_observation_source(io)):
                output.events.append(coverage)
        if output.activity and staged is None and self._resuming_root is None:
            progress_at = time.monotonic()
            child = self._children.get(subject) if isinstance(subject, str) else None
            self._activity_scope = "child" if child is not None else "root"
            if child is not None:
                child.last_progress_at = progress_at
            if kind in _TOOL_UPDATES and isinstance(session, str):
                index = self._child_tools if child is not None else self._root_tools
                if (progress := index.progress_by_call.get((session, _tool_call_id(update)))) is not None:
                    progress.last_progress_at = progress_at
        if opening and not output.events and output.activity is None:
            output.activity = False
        output.events[:0] = opening
        return output

    def _observe_tool(self, io: DriverHost, update: dict[str, Any], source: AcpRecordSource,
                      child: AcpChild | None) -> _AcpToolFrame | None:
        key = source.session_id, _tool_call_id(update)
        start = update.get("sessionUpdate") == "tool_call"
        index = self._root_tools if child is None else self._child_tools
        prior = index.progress_by_call.get(key)
        segment = child.work_segment if child is not None and child.foreground_pending else None
        source = source.model_copy(update={"connection_generation": self._connection.generation,
                                           "child_work_segment": segment})
        name, content = update.get("name"), update.get("content")
        if (name is not None and (not isinstance(name, str) or not name)
                or content is not None and not isinstance(content, list)):
            raise AcpProtocolError("ACP tool update contains an invalid name or content")
        complete = (name is not None and update.get("status") in _TOOL_TERMINAL
                    and (update.get("rawOutput") is not None or content is not None))
        unattributed = not start and prior is None and not complete
        if self._compact_may_have_written and self._prompt_id is not None:
            if unattributed:
                self._compact_tool_activity = "unattributed"
                self._activity_coverage_limited = True
            elif self._compact_tool_activity is None:
                self._compact_tool_activity = "observed"
        if unattributed:
            if is_acp_command_observation(name or ACP_UNNAMED_TOOL, update.get("rawOutput")):
                self._activity_coverage_limited = True
            return None
        progress = prior if prior is not None else index.register(key, source)
        if progress is None:
            if not self._answer_sealed and self._resuming_root is None and io.admission_closed_at is None:
                self._activity_coverage_limited = True
            if self._resuming_root is not None:
                self._resume_detail_gaps.add(source.session_id)
            elif child is None:
                io.fail_stream("native_output_overflow", "Antigravity tool identities exceeded the bounded handoff capacity")
            else:
                child.record_detail_loss()
            return None
        if start and prior is not None:
            # A later update to a reused ID cannot identify its invocation.
            progress.reused = True
            progressed = False
        else:
            progressed = progress.advance(update, partial(self._children.scoped_file_paths, child, self._working_dir)) or prior is None
        if self._form_capable and prior is not None and (progress.reused or progress.status in _TOOL_TERMINAL):
            io.cancel_native_responses(source.session_id, method="elicitation/create", reason="native_resolved",
                                       form_target=("tool", key[1]))
        complete_snapshot = complete and update.get("status") == progress.status
        return _AcpToolFrame(key, source if start else progress.source, complete_snapshot, progress.reused, progressed)

    def _tool_update(self, io: DriverHost, update: dict[str, Any], child: AcpChild | None, frame: _AcpToolFrame) -> ParseOutput:
        start = update.get("sessionUpdate") == "tool_call"
        activity = frame.activity and not self._answer_sealed
        if child is not None and not child.accepts_details:
            gap = self._child_presentation_gap() if child.work is None else []
            return ParseOutput(gap, activity=activity)

        work = child.work if child else None
        namespace = work.card_id if work is not None else self._connection.generation
        identifier = f"{namespace}:{self._mask(frame.key[1])}"
        index = self._root_tools if child is None else self._child_tools
        raw_paths = acp_file_path_groups(update)
        update = self._redact(update)
        previous = index.calls.get(frame.key) if not start else None
        if previous is not None and (frame.reused or previous.complete
                                     and update.get("status") not in (None, previous.fields["status"])):
            return ParseOutput(activity=activity)
        record_source = frame.source
        snapshot = not start and previous is None
        progress = index.progress_by_call[frame.key]
        if snapshot and (progress.projected or frame.reused or not frame.complete_snapshot):
            return ParseOutput(activity=activity)
        reported = {field: update[field] for field in _TOOL_PATCH_FIELDS if update.get(field) is not None}
        call_id = previous.id if previous is not None else secrets.token_hex(16)
        for key_name in _TOOL_PATCH_FIELDS:
            if key_name not in reported:
                update.pop(key_name, None)
        if update.get("status") is None:
            update.pop("status", None)
        fields = {**(previous.fields if previous is not None else {}), **update}
        path_groups = acp_file_path_groups(update)
        observed_paths, conflicting_paths = _file_path_claims(path_groups)
        ambiguous_paths = raw_paths != path_groups or conflicting_paths
        if child is not None and observed_paths:
            ambiguous_paths |= self._children.scoped_file_paths(child, self._working_dir, observed_paths) is None
        if previous is not None:
            old_kind = previous.fields.get("kind")
            ambiguous_paths |= (
                previous.ambiguous_paths
                or bool(previous.observed_paths and observed_paths and previous.observed_paths != observed_paths)
                or (old_kind is not None and old_kind != fields.get("kind"))
            )
            observed_paths.update(previous.observed_paths)
        raw_input = object_fields(fields.get("rawInput", fields.get("args")))
        name = fields.get("name")
        tool_name = name if isinstance(name, str) else ACP_UNNAMED_TOOL
        identity = self._tool_names.get(tool_name)
        if name == "call_mcp_tool":
            server, tool = raw_input.get("ServerName"), raw_input.get("ToolName")
            if isinstance(server, str) and isinstance(tool, str) and self._tool_names.get(f"mcp_{server}_{tool}") == (server, tool):
                identity = (server, tool)
                raw_input = object_fields(raw_input.get("Arguments"))
        if identity is not None:
            tool_name = f"mcp__{identity[0]}__{identity[1]}"
        if is_acp_command_observation(tool_name, fields.get("rawOutput")):
            self._command_tools_observed = True
            self.retains_retirement_output = True
        events: list[HarnessEvent] = []
        metadata: dict[str, Any] = {
            **{key: fields[key] for key in ("kind", "locations", "content", "status") if key in fields},
            "version": 1, "ambiguous_paths": ambiguous_paths, "observed_paths": sorted(observed_paths),
        }
        if start:
            events.append(HarnessEvent(type="tool_use", tool_use_id=identifier, tool_name=tool_name,
                                       tool_input={**raw_input, "_acp": metadata}, raw=fields,
                                       tool_call_id=call_id, observation_source=record_source, observation_work=work))
        changes = {
            stored: reported[field]
            for field, stored in _TOOL_PATCH_FIELDS.items()
            if field != "name" and field in reported and (previous is None or field not in previous.fields
                                      or json.dumps(reported[field], sort_keys=True) !=
                                      json.dumps(previous.fields[field], sort_keys=True))
        }
        if (snapshot and "name" in reported) or (previous is not None and tool_name != previous.name):
            changes["name"] = tool_name
        patch = bool(changes)
        if patch:
            mode = "snapshot" if snapshot else "update"
            events.append(HarnessEvent(type="tool_patch", tool_use_id=identifier, tool_name=tool_name,
                                       tool_call_id=call_id, observation_source=record_source, observation_work=work,
                                       tool_patch={"mode": mode, **changes}, tool_input={"_acp": metadata}))
        status = fields.get("status")
        if status in _TOOL_TERMINAL and (previous is None or not previous.complete):
            output = fields.get("rawOutput", fields.get("content", ""))
            content = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            result_input = {"_acp": metadata, "acp_output": "raw_output" if "rawOutput" in fields else "content"}
            events.append(HarnessEvent(type="tool_result", tool_use_id=identifier, tool_name=tool_name,
                                       content=content, is_error=status != "completed", raw=fields,
                                       tool_input=result_input, tool_call_id=call_id,
                                       observation_source=record_source, observation_work=work))
        if (previous is not None and (previous.complete or status not in _TOOL_TERMINAL)
                and fields.get("kind") in _TOOL_FILE_KINDS):
            new_paths = (observed_paths - previous.observed_paths
                         if previous.fields.get("kind") in _TOOL_FILE_KINDS else observed_paths)
            if new_paths and not patch:
                events.append(HarnessEvent(type="tool_progress", tool_use_id=identifier, tool_name=tool_name,
                    tool_call_id=call_id, observation_source=record_source, observation_work=work,
                    tool_input={"_acp": {"kind": fields["kind"], "observed_paths": sorted(new_paths)}}))
        size = len(json.dumps(fields)) + len(json.dumps(metadata["observed_paths"]))
        current = _AcpToolCall(call_id, tool_name, fields, observed_paths, ambiguous_paths, size)
        if not index.remember(frame.key, current):
            if child is not None:
                child.record_detail_loss()
                return ParseOutput(activity=activity)
            if not current.complete:
                io.fail_stream("native_output_overflow", "Antigravity tool observations exceeded the bounded handoff capacity")
        legacy_subagent = is_acp_subagent_invocation(fields.get("name"))
        if child is None and legacy_subagent and not self._standard_children:
            events.append(_legacy_subagent(io, fields, identifier, call_id))
        progress.projected = True
        return self._ordered_output(io, events, activity=activity)

    def _save_opening_proof(self, io: DriverHost, reason: str) -> None:
        if self._proof is not None:
            return
        assert self._input is not None
        proof = self._input.model_copy(update={
            "state": "accepted", "acceptance_source": "prompt_response", "stop_reason": reason,
        })
        self._proof = self._save_input_proof(io, proof, after=self._opening_observation)

    def _corroborate_opening_response(self, io: DriverHost) -> None:
        reason = self._main_stop_reason
        if reason is not None and (
            self._opening_observed_before_overlap or (not self._possibly_joined_steers and reason != "cancelled")
        ):
            self._save_opening_proof(io, reason)

    def _save_input_proof(self, io: DriverHost, proof: AcpNativeInputEvidence, *,
                          after: asyncio.Task[None] | None = None) -> asyncio.Task[None]:
        async def save() -> None:
            try:
                if after is not None:
                    await asyncio.shield(after)
                await self._record_input(proof)
                if proof.kind == "compact" and proof.state == "accepted" and proof.stop_reason == "end_turn":
                    self._compact_return_committed = True
            except Exception as error:
                io.fail_stream("native_input_recording_failed", io.format_exception(error))

        task = asyncio.create_task(save(), name="antigravity-input-proof")
        self._input_proofs.add(task)
        task.add_done_callback(self._input_proofs.discard)
        return task

    async def _validate_installed_opening(
        self, io: DriverHost, replay: _OpeningReplay, reason: str, terminal: HarnessEvent,
    ) -> None:
        params = {"sessionId": replay.session_id}
        events = [terminal]
        try:
            scope = self._business_scope
            assert scope is not None

            def close_written() -> None:
                replay.phase = "closing"
                io.cancel_native_responses(replay.session_id)
                for child in self._children.nodes.values():
                    if child.announced:
                        io.cancel_native_responses(child.session_id)

            def close_confirmed(_result: dict[str, Any]) -> None:
                replay.phase = "closed"

            await self._close_session(params, partial(io.write_active_control, scope, on_write=close_written),
                                      on_result=close_confirmed)

            def load_started() -> None:
                self._children.reset_binding()
                replay.phase = "loading"

            def load_failed() -> None:
                self._children.reset_binding()
                replay.phase = "closed"

            await self._request_in_directory(io, "session/load", lambda cwd: {**params, "mcpServers": [], "cwd": cwd},
                                             on_write=load_started, on_result=replay.finish, on_error=load_failed)
            # Installation and RPC acceptance are distinct facts. The exact
            # replay can corroborate which opening was accepted during overlap.
            if self._opening_observation is not None:
                await asyncio.shield(self._opening_observation)
            self._save_opening_proof(io, reason)
            assert self._proof is not None
            await asyncio.shield(self._proof)
            io.require_live_input_history_commit()
            self._verified_history = replay.session_id
            await io.record_installed_input()
        except asyncio.CancelledError:
            self._verified_history = None
            raise
        except Exception as error:
            self._verified_history = None
            if io.admission_closed_at is not None:
                return
            details = self._redact(error.details) if isinstance(error, AcpRpcError) else None
            diagnostic = HarnessEvent(type="error", content=self._mask(str(error)), is_error=True,
                                      error_code=getattr(error, "error_code", None), error_details=details)
            terminal = replace(
                terminal, is_error=True,
                error_code="replay_installation_unknown", content="Antigravity could not verify the installed opening.",
            )
            events = [diagnostic, terminal]
        finally:
            self._opening = ()
            replay.expected = ()
        self._status = "failed" if terminal.is_error else "completed"
        try:
            await io.deliver_driver_output(lambda: ParseOutput(events, end_of_stream=True))
        except Exception as error:
            io.fail_stream("native_collection_incomplete", io.format_exception(error))

    def _maybe_finalize(self, io: DriverHost, *, connected: bool = True) -> ParseOutput:
        if not self._prompt_group_finished():
            return ParseOutput()
        response, self._tail_response = self._tail_response, None
        assert self._input is not None and response is not None
        frame = response.frame
        reason = object_fields(frame.get("result")).get("stopReason")
        already_closed = io.admission_closed_at is not None
        complete = reason == "end_turn" and not already_closed
        incomplete_child_work = complete and not connected and self._child_work_pending()
        answer_proved = complete and not self._compact_may_have_written and not self._possibly_joined_steers and self._output is not None
        collect_remaining = already_closed and connected and self.retains_retirement_output
        if collect_remaining:
            events = []
        elif connected and self.retains_retirement_output:
            events = self._seal_answer()
        else:
            events = self._finish_output(complete=complete, disconnected=not connected)
        if not connected:
            events.extend(self._finish_compactions())
        answer_group = self._opening_answer_group if answer_proved else None
        source = None if self._compact_may_have_written else self._answer_source()
        if "error" in frame:
            error = AcpRpcError("session/prompt", frame["error"])
            self._status = "failed"
            events.append(HarnessEvent(type="result", is_error=True, error_code=error.error_code, answer_source=source,
                                       content=self._mask(str(error)), error_details=self._redact(error.details)))
        else:
            assert isinstance(reason, str)
            self._terminal_stop_reason = reason
            if (response.steer_input_id is not None and self._main_stop_reason is not None
                    and io.mcp_input_observed(response.steer_input_id)):
                self._resume_steer_tail = AcpResumeSteerTail(
                    input_id=response.steer_input_id, rpc_id=frame["id"], write_order=response.write_order,
                    opening_stop_reason=self._main_stop_reason,
                )
            code: str | None
            if reason == "cancelled":
                self._status = "interrupted"
                code, content = "native_turn_interrupted", "Antigravity cancelled the prompt."
            elif incomplete_child_work:
                self._status = "failed"
                code = "native_collection_incomplete"
                content = "Antigravity disconnected before the foreground child work stopped."
            else:
                self._status = "completed" if reason == "end_turn" else "failed"
                code, content = None, f"Antigravity prompt ended: {reason}"
            terminal = HarnessEvent(type="result", session_id=self._session_id, is_error=self._status != "completed",
                                    error_code=code, content=None if self._status == "completed" else content,
                                    answer_source=source, answer_group=answer_group, native_stop_reason=reason)
            if io.needs_input_history_proof and not already_closed and reason != "cancelled" and not incomplete_child_work:
                capabilities = self._capabilities
                opening_reason = self._main_stop_reason
                if opening_reason is None or opening_reason == "cancelled":
                    self._status = "failed"
                    terminal = replace(terminal, is_error=True, error_code="replay_installation_unknown",
                                       content="Antigravity did not verify the opening independently of steering.")
                elif connected and capabilities is not None and capabilities.close and capabilities.load:
                    assert self._session_id is not None and self._opening
                    # The group is finished. Keep the run lease only for the original control work.
                    io.restrict_mcp_input()
                    self._status = None
                    replay = self._replay = _OpeningReplay(self._session_id, self._opening)
                    self._replay_validation = asyncio.create_task(
                        self._validate_installed_opening(io, replay, opening_reason, terminal),
                        name="antigravity-opening-replay",
                    )
                    return ParseOutput(events)
                else:
                    self._status = "failed"
                    terminal = replace(
                        terminal, is_error=True, error_code="replay_installation_unknown",
                        content=("Antigravity did not negotiate ACP close and load for opening verification." if connected
                                 else "Antigravity disconnected before verifying the installed opening."),
                    )
            events.append(terminal)
        io.close_admission()
        return ParseOutput(events, end_of_stream=not collect_remaining)

    def _observe_prompt_group(self, io: DriverHost) -> ParseOutput:
        # Stop already selected the product outcome. A matched native result
        # can still carry evidence for the interrupted execution's inputs.
        if io.admission_closed_at is not None or (not io.has_completion_owner and self.completion_candidate):
            return self._maybe_finalize(io)
        return ParseOutput()

    def _record_steer_response(self, io: DriverHost, correlation: tuple[str, str], steer: _SteerPrompt) -> None:
        assert steer.response is not None and steer.evidence.write_order is not None
        del self._steers[correlation]
        frame = steer.response
        reason = object_fields(frame.get("result")).get("stopReason")
        error_code = object_fields(frame.get("error")).get("code")
        input_id = steer.evidence.input_id
        observed = io.mcp_input_observed(input_id)
        # A dispatcher rejection excludes the input only when no authorized
        # observation conflicts with it.
        rejected = error_code == METHOD_NOT_FOUND and not observed
        accepted = observed and isinstance(reason, str)
        proof = steer.evidence.model_copy(update={
            "state": "accepted" if accepted else "rejected" if rejected else "unknown",
            "acceptance_source": "prompt_response" if accepted else None,
            "stop_reason": reason, "response_error_code": error_code,
        })
        saved = self._save_input_proof(io, proof)
        if not observed and isinstance(reason, str):
            corroborated = proof.model_copy(update={"state": "accepted", "acceptance_source": "prompt_response"})

            def corroborate() -> None:
                self._save_input_proof(io, corroborated, after=saved)

            io.when_mcp_input_observed(input_id, corroborate)
        if rejected:
            io.reject_mcp_input(input_id)
            self._possibly_joined_steers -= 1
            self._corroborate_opening_response(io)
        elif self._tail_response is None or self._tail_response.write_order < steer.evidence.write_order:
            self._tail_response = _PromptResponse(steer.evidence.write_order, frame, input_id)

    async def _resolve_steer_authorization(self, io: DriverHost, correlation: tuple[str, str],
                                           steer: _SteerPrompt, pending: asyncio.Future[None]) -> None:
        await asyncio.shield(pending)

        def resolve() -> ParseOutput:
            if self._steers.get(correlation) is not steer:
                return ParseOutput()
            self._record_steer_response(io, correlation, steer)
            return self._observe_prompt_group(io)

        try:
            await io.deliver_driver_output(resolve)
        except Exception as error:
            io.fail_stream("native_collection_incomplete", io.format_exception(error))
        io.recheck_completion_candidate()

    def encode_form_reply(self, request: NativeRequest, result: dict[str, Any]) -> NativeReply:
        return NativeReply(result["action"], encode_frame(id=request.request_id, result=result))

    def _reply_evidence(self, request: NativeRequest, method: str, origin: str | None,
                        choice: str, *, reason: str | None = None,
                        question_id: str | None = None) -> NativeReplyEvidence:
        identifier = request.request_id
        return NativeReplyEvidence(
            connection_generation=self._connection.generation,
            session_id=self._mask(origin) if origin else None,
            rpc_id=self._mask(identifier) if isinstance(identifier, str) else identifier,
            rpc_key=hmac.digest(self._reply_identity_key, json.dumps(identifier).encode(), "sha256").hex(),
            method=method, local_choice=choice, question_id=question_id, reason=reason,
        )

    def _form_source(self, origin: str, tool: object) -> AcpFormSource | None:
        child = self._children.get(origin) if origin != self._session_id else None
        if child is not None and not child.foreground_pending:
            return None
        if tool is not None:
            if not isinstance(tool, str) or not tool:
                return None
            index = self._child_tools if child is not None else self._root_tools
            progress = index.progress_by_call.get((origin, tool))
            if progress is None or progress.reused or progress.status in _TOOL_TERMINAL:
                return None
            if child is not None and progress.source.child_work_segment != child.work_segment:
                return None
            if child is None:
                prefix, separator, _ = tool.partition(":")
                if separator:
                    try:
                        uuid.UUID(prefix)
                    except ValueError:
                        pass
                    else:
                        # AGY can put child calls on the root route. A prefix
                        # alone cannot establish the originating work.
                        return None
        return AcpFormSource(scope="child" if child is not None else "root", session_id=self._mask(origin),
                             tool_call_id=self._mask(tool) if isinstance(tool, str) else None,
                             label=self._mask(child.title) if child is not None else "Antigravity")

    def _register_form(self, io: DriverHost, request: NativeRequest, origin: str,
                       params: dict[str, Any], cancelled: NativeReply) -> str | None:
        if (io.admission_closed_at is not None or self._replay is not None or self._input is None
                or not io.input_may_have_run or self._status is not None or self._resuming_root is not None):
            return "attempt_ended"
        source: AcpFormSource | None
        target: tuple[Literal["request", "tool"], str | int] | None = None
        if "requestId" in params:
            rpc = params["requestId"]
            if ("sessionId" in params or "toolCallId" in params or self._prompt_id is None
                    or rpc != self._prompt_id or origin != self._session_id):
                return "unsupported_scope"
            source = AcpFormSource(scope="request", request_id=self._mask(self._prompt_id), label="Antigravity")
            target = ("request", self._prompt_id)
        else:
            if origin == self._session_id and self.completion_candidate:
                return "native_resolved"
            tool = params.get("toolCallId")
            source = self._form_source(origin, tool)
            if isinstance(tool, str):
                target = ("tool", tool)
        if source is None:
            return "unsupported_scope"
        schema, message = params.get("requestedSchema"), params.get("message")
        if not isinstance(schema, dict) or not isinstance(message, str) or not message.strip():
            return "unsupported_schema"
        try:
            validate_form_request(message, schema)
            if self._redact(schema) != schema or self._mask(message) != message:
                return "sensitive_input"
        except SensitiveAcpForm:
            return "sensitive_input"
        except (RecursionError, TypeError, ValueError, OverflowError):
            return "unsupported_schema"
        ref = AcpFormQuestionRef(uuid.uuid4().hex, self._connection.generation, request.request_id,
                                 self._input.input_id, self._input.attempt_id)
        form = AcpFormInfo(message=message, requested_schema=schema, source=source)
        evidence = self._reply_evidence(request, "elicitation/create", origin, "cancel", question_id=ref.question_id)
        if io.defer_native_disposition(request, cancelled, evidence, form_target=target):
            io.offer_question(HarnessEvent(type="question_request", tool_use_id=ref.question_id,
                tool_input={"questions": [], "form": form.model_dump(mode="json"), "native_question": {
                    "version": 1, "kind": "acp_form", "question_id": ref.question_id,
                    "connection_generation": ref.connection_generation, "server_request_id": evidence.rpc_id,
                    "rpc_key": evidence.rpc_key,
                }}, native_question=ref))
        return None

    def _reply_to_server_request(self, io: DriverHost, request: NativeRequest,
                                 method: str, origin: str, params: dict[str, Any], *, exact_schema: bool = True) -> None:
        identifier = request.request_id
        reason = None
        if method == "session/request_permission":
            cancelled = NativeReply("cancelled", encode_frame(id=identifier, result={"outcome": {"outcome": "cancelled"}}))
            active, choice = cancelled, "cancelled"
        else:
            cancelled = self.encode_form_reply(request, {"action": "cancel"})
            choice = "unsupported"
            mode = params.get("mode")
            if self._form_capable and mode == "form":
                reason = self._register_form(io, request, origin, params, cancelled) if exact_schema else "unsupported_schema"
                if reason is None:
                    return
                active = cancelled
            else:
                active = NativeReply("error", encode_frame(id=identifier, error={
                    "code": -32601 if mode is None and not self._form_capable else -32602,
                    "message": "Unsupported ACP elicitation mode",
                }))
        io.queue_native_disposition(request, active, cancelled,
                                     self._reply_evidence(request, method, origin, choice, reason=reason))

    def recover_json_number_overflow(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        params = object_fields(obj.get("params"))
        if (obj.get("method") != "elicitation/create" or "id" not in obj or params.get("mode") != "form"
                or not isinstance(params.get("requestedSchema"), dict)):
            return None
        # Keep the RPC identity. The original schema is unrepresentable and will be cancelled.
        return {**obj, "params": {**params, "requestedSchema": None}}

    def receive_frame(self, io: DriverHost, obj: dict[str, Any], *, raw: str | None = None) -> ParseOutput:
        require_envelope(obj)
        method = obj.get("method")
        if method is None:
            correlation = (self._connection.generation, obj["id"])
            steer = self._steers.get(correlation)
            main = obj["id"] == self._prompt_id
            order = 0 if main else steer.evidence.write_order if steer is not None and steer.may_have_written else None
            if order is not None and steer is not None and steer.response is not None:
                return ParseOutput(diagnostics=[(logging.DEBUG, "Ignored a duplicate ACP response")])
            if order is not None:
                reason = object_fields(obj.get("result")).get("stopReason")
                if "result" in obj and reason not in PROMPT_STOP_REASONS:
                    raise AcpProtocolError("ACP PromptResponse has an invalid stopReason")
                error_code = object_fields(obj.get("error")).get("code")
                if main:
                    self._prompt_id = None
                    if self._form_capable and self._session_id is not None:
                        io.cancel_native_responses(self._session_id, method="elicitation/create", reason="native_resolved",
                                                   form_target=("request", obj["id"]))
                    if self._answer_group == 0 or self._answer_group_observed:
                        self._opening_answer_group = self._answer_group
                    # Later session-only text remains visible and stays out
                    # of the answer matched to this RPC.
                    self._answer_group += 1
                    if isinstance(reason, str):
                        self._main_stop_reason = reason
                        self._corroborate_opening_response(io)
                    if self._proof is None:
                        assert self._input is not None
                        observation = self._input.model_copy(update={"stop_reason": reason, "response_error_code": error_code})
                        self._opening_observation = self._save_input_proof(io, observation)
                    if self._tail_response is None:
                        self._tail_response = _PromptResponse(order, obj)
                else:
                    assert steer is not None
                    steer.response = obj
                    pending = io.pending_mcp_input_authorization(steer.evidence.input_id)
                    if pending is None:
                        self._record_steer_response(io, correlation, steer)
                    else:
                        task = asyncio.create_task(self._resolve_steer_authorization(io, correlation, steer, pending),
                                                   name="antigravity-steer-authorization")
                        self._pending_response_tasks.add(task)
                        task.add_done_callback(self._pending_response_tasks.discard)
                output = self._observe_prompt_group(io)
                output.activity = True
                self._activity_scope = "root"
                return output
            resuming = self._resuming_root is not None
            replay = self._replay
            closing = replay is not None and replay.phase == "closing"
            if not self._connection.resolve(obj):
                return ParseOutput(diagnostics=[(logging.DEBUG, "Ignored an unmatched ACP response")])
            if resuming and self._resumed:
                return self._promote_resume_updates(io)
            if closing and replay is not None and replay.phase == "closed":
                events = []
                if self.retains_retirement_output:
                    events.extend(self._finish_output(complete=True, answer_complete=True) if self._command_tools_observed
                                  else self._finish_child_output(complete=True))
                events.extend(self._finish_compactions())
                if self.retains_retirement_output:
                    events.extend(self.retirement_events("native_session_closed"))
                return ParseOutput(events, activity=False)
        elif "id" in obj:
            connection = io.connection
            params = object_fields(obj.get("params"))
            session = params.get("sessionId")
            origin = session if isinstance(session, str) else None
            if method == "elicitation/create" and "sessionId" not in params and "requestId" in params:
                origin = self._session_id
            params_digest = None
            exact_schema = True
            if method == "elicitation/create":
                identity = json.dumps(obj.get("params"), ensure_ascii=True, sort_keys=True).encode("ascii")
                if raw is not None and self._form_capable and params.get("mode") == "form":
                    exact_schema = form_schema_numbers_are_lossless(raw)
                    if not exact_schema:
                        # A rejected raw schema must never deduplicate a different, representable schema.
                        identity = b"\x00" + raw.encode("utf-8")
                params_digest = hmac.digest(self._reply_identity_key, identity, "sha256").hex()
            request = io.register_native_request(connection, obj["id"], origin=origin, fingerprint=method,
                                                 params_digest=params_digest) if connection is not None else None
            if method in {"session/request_permission", "elicitation/create"}:
                if request is not None:
                    target = origin is not None and (origin in {self._session_id, self._resuming_root}
                                                     or self._children.get(origin) is not None)
                    if target and origin is not None:
                        if (method == "session/request_permission" and self._compact_may_have_written
                                and self._prompt_id is not None and self._compact_tool_activity is None):
                            self._compact_tool_activity = "observed"
                        if self._replay is not None and self._replay.phase in {"closing", "closed"}:
                            io.cancel_native_responses(origin)
                        self._reply_to_server_request(io, request, method, origin, params, exact_schema=exact_schema)
                    elif method == "elicitation/create":
                        io.queue_native_disposition(request, NativeReply("error", encode_frame(
                            id=obj["id"], error={"code": -32602, "message": "Unknown ACP session"},
                        )), self.encode_form_reply(request, {"action": "cancel"}),
                            self._reply_evidence(request, method, origin, "unsupported", reason="unsupported_scope"))
                    else:
                        io.queue_native_reply(request, encode_frame(
                            id=obj["id"], error={"code": -32602, "message": "Unknown ACP session"},
                        ), terminal=True)
            else:
                if request is not None:
                    io.queue_native_reply(request,
                        encode_frame(id=obj["id"], error={"code": -32601, "message": "Method not found"}), terminal=True)
                io.fail_stream("native_protocol_failed", "Antigravity sent an unsupported ACP request")
        elif method == "session/update":
            return self._receive_update(io, object_fields(obj.get("params")))
        elif method == "$/cancel_request" and (connection := io.connection) is not None:
            request_id = object_fields(obj.get("params")).get("requestId")
            if isinstance(request_id, (str, int)) and not isinstance(request_id, bool):
                io.cancel_native_response(connection, request_id, method="elicitation/create")
        return ParseOutput()

    def begin_retirement(self) -> None:
        if self._replay_validation is not None and self._verified_history is None:
            self._replay_validation.cancel()

    async def interrupt(self, io: DriverHost) -> None:
        connection = io.connection
        if self._session_id is None or connection is None:
            return
        params = {"sessionId": self._session_id}
        write = partial(io.write_retirement_control, connection)
        if self._replay_validation is None and io.input_may_have_run and self._status is None:
            with suppress(OSError, RuntimeError):
                await write(encode_frame(method="session/cancel", params=params))
        if self._capabilities is not None and self._capabilities.close:
            def closed(_result: dict[str, Any]) -> None:
                # Stop admitting compaction frames. The original closeout
                # drains ordered output before the remaining summary tails.
                self._retirement_close_confirmed = True

            await self._close_session(params, write, on_result=closed)

    def _close_connection(self) -> None:
        self._connection.close()
        self._prompt_id = None
        self._tail_response = None
        self._steers.clear()

    def flush_retirement_output(self) -> list[HarnessEvent]:
        return [*self._finish_output(complete=False), *self._finish_compactions()]

    def retirement_events(self, reason: str, *, reconcile: bool = False) -> list[HarnessEvent]:
        root = self._session_id
        if root is None:
            return []
        source = self._answer_source()
        events = []
        for child in self._children.nodes.values():
            if child.presented:
                events.append(child.observe(root, source.input_group_id if source is not None else None, close_reason=reason))
                child.presented = False
        if self._command_tools_observed:
            events.append(HarnessEvent(type="command_observations_closed", content=reason))
        return events

    def connection_eof(self, io: DriverHost, *, clean: bool) -> ParseOutput:
        io.restrict_mcp_input()
        for correlation, steer in list(self._steers.items()):
            if steer.response is not None:
                self._record_steer_response(io, correlation, steer)
        tail = self._tail_response
        if (clean and io.admission_closed_at is None and tail is not None
                and not any(prompt.may_have_written and (prompt.evidence.write_order or 0) > tail.write_order
                            for prompt in self._steers.values())):
            # EOF preserves a matched tail and leaves the other inputs without new proof.
            self._connection.close()
            self._prompt_id = None
            self._steers.clear()
            return self._maybe_finalize(io, connected=False)
        self._close_connection()
        io.close_admission()
        answer_complete = clean and self._answer_sealed and self._status == "completed"
        events = self._finish_output(complete=answer_complete and self._retirement_close_confirmed,
                                     answer_complete=answer_complete)
        events.extend(self._finish_compactions())
        return ParseOutput(events, activity=False)

    async def close_observations(self, *, retired: bool) -> None:
        if not retired and self._input_proofs:
            await asyncio.wait(tuple(self._input_proofs))

    async def finish_observations(self) -> None:
        validation = self._replay_validation
        if validation is not None:
            try:
                await asyncio.shield(validation)
            except asyncio.CancelledError:
                if not validation.cancelled():
                    raise
        if self._input_proofs:
            await asyncio.wait(tuple(self._input_proofs))
