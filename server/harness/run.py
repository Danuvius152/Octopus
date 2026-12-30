"""Shared subprocess lifecycle for Claude Code, Codex and Antigravity CLI.

`HarnessRun` owns process I/O, the bounded normalized event queue and resource
retirement. Each `RuntimeProfile` selects a driver that builds argv, prepares
the protocol, encodes input and interprets native frames.
"""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import logging
import math
import os
import re
import signal
import threading
import time
import uuid as uuid_module
from collections import deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Hashable,
    Iterable,
    Iterator,
)
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from ..aio import await_owned_task as _await_owned_task
from ..aio import complete_cleanup
from ..config import settings
from ..db.tool_grants import ToolGrant
from ..diagnostics import (
    DiagnosticStream,
    compose_diagnostic,
    credential_literals,
    diagnostic_command,
    diagnostic_data,
    diagnostic_text,
    exception_diagnostic,
)
from ..mcp_identity import McpInputGate
from ..models import RuntimeMetadata, ToolReceipt
from ..process_groups import (
    confirm_group_and_drain,
    drain_process_pipes,
    group_exists,
    observe_signal_failure,
    signal_process_group,
    wait_group_exit,
)
from ..runtime_records import AcpAnswerSource, AcpInputGroup, AcpResumeExit
from ..session_operations import CompactResult, SteeringReason, SteeringStage
from ..submission_models import (
    AcpHistoryInstallation,
    AcpNativeInputEvidence,
    NativeInputEvidence,
)
from ..unicode_text import evidence_bytes
from ..usage.measurement import UsageBinding, observation
from . import assembly
from .antigravity_execution import AcpExecutionObservation, process_matches
from .antigravity_mcp import AntigravityAskSettings
from .antigravity_steering import check_native_namespaces
from .driver import (
    ActiveTurnRef,
    InputDispatch,
    InputTarget,
    SteeringBlock,
    SteerNotAccepted,
)
from .driver_host import (
    BusinessInputScope,
    HostConnection,
    NativeInputRecorder,
    NativeReply,
    NativeReplyEvidence,
    NativeReplyPlan,
    NativeRequest,
    ObservationBinding,
)
from .events import (
    EVENT_BUFFER_BYTES as _EVENT_BUFFER_BYTES,
)
from .events import (
    EVENT_BUFFER_COUNT as _EVENT_BUFFER_COUNT,
)
from .events import (
    WORK_OBSERVATION_LIMIT,
    WORK_STATE_EVENT_BYTES,
    AcpFormQuestionRef,
    AcpPromptResult,
    HarnessCredential,
    HarnessDeadlineExceeded,
    HarnessEvent,
    HarnessPreparationError,
    NativeFramePosition,
    NativeQuestionRef,
    ObservationQueueBudget,
    QuestionCleanupTarget,
    QuestionRef,
    event_payload_size,
    shared_opening_bytes,
)
from .launch_limits import validate_launch
from .model_settings import (
    ModelAdmission,
    NativeDefaultsPublisher,
    NativeModelDefaults,
    NativeModelEvidence,
    SettingSource,
)
from .private_settings import PrivateLaunchSettings
from .profile import (
    ExecutionBinding,
    ParseOutput,
    RuntimeProfile,
    TurnContext,
)
from .spawn import (
    launch_environment,
    prepare_spawn,
    require_process_working_directory,
    which_with_fallback,
)

if TYPE_CHECKING:
    from .tool_identity import ToolIdentityTracker

logger = logging.getLogger(__name__)

# Per-line buffer cap for the asyncio StreamReader wrapping the CLI's
# stdout. asyncio's 64 KiB default is easily exceeded by a single
# stream-json event (e.g. a tool_result carrying a big Read output);
# overrun raises LimitOverrunError and crashes the reader. 4 MiB lets
# anything short of pathological emit cleanly; pipe backpressure keeps
# memory bounded.
_STDOUT_LINE_LIMIT_BYTES = 4 * 1024 * 1024
_NATIVE_REQUEST_COUNT = 1024
_RETAINED_TOOL_IDENTITY_LIMIT = 256
_PREVIEW_EVENTS = frozenset({"text_delta", "thinking_delta"})
_ROOT_TEXT_EVENTS = _PREVIEW_EVENTS | {"text", "thinking"}
_WORK_DETAIL_BUFFER_COUNT = _EVENT_BUFFER_COUNT // 4
_WORK_DETAIL_BUFFER_BYTES = _EVENT_BUFFER_BYTES
_WORK_STATE_BUFFER_COUNT = 4 * WORK_OBSERVATION_LIMIT
_WORK_STATE_BUFFER_BYTES = _WORK_STATE_BUFFER_COUNT * WORK_STATE_EVENT_BYTES
# Child presentation, root communications, root resume and history details.
_COVERAGE_BUFFER_COUNT = 4
_COVERAGE_EVENT_BYTES = 2 * 1024
_REPLY_GRACE = 0.6
_INTERRUPT_GRACE = 0.5
_NATIVE_COLLECTION_GRACE = 2.0


def _event_budget(event: HarnessEvent) -> ObservationQueueBudget | None:
    return "work_state" if event.observation_budget == "work_anchor" else event.observation_budget


def _work_state_key(event: HarnessEvent) -> tuple[str, bool] | None:
    observation = event.work_observation
    if (event.observation_budget != "work_state" or event.observation_work is None or observation is None
            or observation.observation_status == "closed"):
        return None
    known_outcome = observation.status in {"completed", "failed", "cancelled", "interrupted"}
    return event.observation_work.card_id, known_outcome


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON object key")
    return obj


class _JsonNumberOverflow(ValueError):
    pass


def _finite_json_number(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise _JsonNumberOverflow("Non-finite JSON number")
    return value


def _bounded_json_integer(raw: str) -> int:
    try:
        return int(raw)
    except ValueError as error:
        raise _JsonNumberOverflow("JSON integer exceeds the decoder limit") from error


def _recover_json_integer(raw: str) -> int | float:
    try:
        return _bounded_json_integer(raw)
    except _JsonNumberOverflow:
        return math.inf


def parse_json_line(line: str, *, strict: bool = False,
                    recover_overflow: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None) -> dict[str, Any] | None:
    """Parse a JSONL object; the run owns diagnostics and credential masking."""
    try:
        try:
            obj = (json.loads(line, object_pairs_hook=_unique_object, parse_int=_bounded_json_integer,
                              parse_float=_finite_json_number, parse_constant=_finite_json_number)
                   if strict else json.loads(line))
        except _JsonNumberOverflow:
            if recover_overflow is None:
                return None
            decoded = json.loads(line, object_pairs_hook=_unique_object, parse_int=_recover_json_integer,
                                 parse_constant=_finite_json_number)
            if not isinstance(decoded, dict):
                return None
            obj = recover_overflow(decoded)
            # All numbers outside the driver's refused payload still have to be finite.
            json.dumps(obj, allow_nan=False)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    return obj


@dataclass
class RunConfig:
    """Agent-derived per-run configuration (resolved fresh each turn by
    session_manager). Distinct from the start() args (prompt/working_dir/
    resume_id/credential), which arrive per invocation."""

    session_id: str | None = None
    transport: str | None = None
    # Whose turn this is (multi-tenancy.md §7). Travels into the MCP bearer, so
    # a tool call carries an owner without a round trip and the signature
    # covers it.
    user_id: str | None = None
    usage: UsageBinding | None = field(default=None, kw_only=True)
    wiki_task_id: str | None = None
    wiki_mode: str | None = None
    question_target: Literal["human", "parent", "none"] = field(default="human", kw_only=True)
    work_id: str | None = None
    system_prompt: str | None = None   # agent persona
    turn_instructions: str = ""
    model: str | None = None
    reasoning_effort: str | None = None
    service_tier: str | None = None
    setting_sources: dict[str, SettingSource] = field(default_factory=dict)
    mcp_servers: list[str] | None = None
    tool_allow: list[str] | None = None
    tool_deny: list[str] | None = None
    connectors: list[tuple[Any, Any]] = field(default_factory=list)
    # Per-agent native memory (docs/implemented/memory.md). None when there's no
    # owning agent (legacy/tests) → memory wiring is fully inert.
    memory_dir: str | None = None
    # Fork first-turn context note (session-rewind.md §5.6.4): framing
    # delivered as trusted context on a fork's first turn only. None
    # otherwise. NOT the replay transcript (that lives in the user channel).
    fork_note: str | None = None
    # Sub-agents the owning agent brings with it (native-subagents.md §6).
    # Rendered by the profile if it has a surface for them; ignored otherwise,
    # so an agent that defines some still works on a harness that can't take
    # them (the CLI's built-in sub-agents remain available either way).
    subagents: list[dict[str, Any]] = field(default_factory=list)
    credential_id: str | None = None
    # Resolved by the request owner, after asynchronous resume/observer work.
    # Current authority before OS spawn and every input frame, including a
    # held process's next turn. Captured configuration is not an authorization.
    authorize_spawn: Callable[[], Awaitable[None]] | None = None
    discover_native_defaults: Callable[
        [str, os.stat_result, ModelAdmission, float], Awaitable[NativeModelEvidence | None]
    ] | None = None


class RetirementObservation:
    """Read-only exit proof from the original task, without owning its Run."""

    def __init__(self) -> None:
        self._started = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._process_exit_code: int | None = None

    @property
    def state(self) -> Literal["pending", "proven", "failed"]:
        task = self._task
        if task is None or not task.done():
            return "pending"
        return "failed" if task.cancelled() or task.exception() is not None else "proven"

    async def wait(self) -> None:
        await self._started.wait()
        assert self._task is not None
        await asyncio.shield(self._task)


@dataclass(frozen=True, eq=False)
class _ObservationWriter(ObservationBinding):
    offer: Callable[[HarnessEvent], None] | None
    tools: ToolIdentityTracker | None


@dataclass(frozen=True)
class AttemptSeal:
    at: float
    source: Literal["backend", "disconnect", "stop"]


class HarnessRun:
    """One streamed turn. Lifecycle: `start()`, iterate `stream()` until a
    terminal event closes it, then `stop()`. `interrupt()` cancels in-flight."""

    def __init__(
        self, profile: RuntimeProfile, config: RunConfig | None = None, *,
        capture_model_defaults: Callable[[os.stat_result, Hashable, Hashable | None, float], NativeDefaultsPublisher] | None = None,
    ) -> None:
        self._profile = profile
        self._tool_identity_tracker: Any | None = None
        self._tool_context: tuple[str, str] | None = None
        self._config = config or RunConfig()
        self._capture_model_defaults = capture_model_defaults
        self._execution_binding: ExecutionBinding | None = None
        self._acp_config_observation: AcpExecutionObservation | None = None
        self._acp_cwd: Path | None = None
        self._acp_reader_exit: asyncio.Task[None] | None = None
        self._private_launch_guard: Callable[[Callable[[], None]], Awaitable[None]] | None = None
        self._history_write: Callable[[str | None, Callable[[], None]], Awaitable[None]] | None = None
        self._publish_model_defaults: NativeDefaultsPublisher | None = None
        self._configuration_write: Callable[[], AbstractAsyncContextManager[None]] = nullcontext
        self.run_lease_id = uuid_module.uuid4().hex
        self.work_id = self._config.work_id
        self._lease_closed = False
        self._turn_deadline: float | None = None
        self.admission_closed_at: float | None = None
        self.native_attempt_ended_at: float | None = None
        self.native_output_collected_at: float | None = None
        # Harness owns this local submission boundary. False proves that no
        # business input was submitted by this attempt; True is uncertainty,
        # not a provider acknowledgment. Reset only before a reused turn.
        self.input_may_have_run = False
        self._business_write_guard: Callable[[Callable[[], None]], Awaitable[None]] | None = None
        self._steer_write_guard: Callable[[Callable[[], None]], Awaitable[None]] | None = None
        self._tools: ToolGrant | None = None
        self._spawn_task: asyncio.Task[None] | None = None
        self._preparation_task: asyncio.Task[Any] | None = None
        self._model_probe_retired: asyncio.Future[None] | None = None
        self._retirement = RetirementObservation()
        self._retirement_started = self._retirement._started
        self._retirement_phases: list[dict[str, Any]] = []
        self._driver = profile.new_driver(profile)
        binding = self._driver.mcp_input_binding
        self._mcp_input_gate = McpInputGate(binding, self.authorize_input) if binding and self._config.session_id else None
        self._mcp_resume_notice: str | None = None
        self._sealed_steering_qualification: str | None = None
        self._steering_failure: tuple[SteeringStage, SteeringReason] | None = None
        self._steering_check: SteeringStage | None = None
        self._write_lock = asyncio.Lock()
        self._connection: HostConnection | None = None
        self._business_input: BusinessInputScope | None = None
        self._retirement_control_until: float | None = None
        self._driver_output_lock = asyncio.Lock()
        self._pending_driver_batch: deque[tuple[HarnessEvent, ObservationBinding | HostConnection | None]] | None = None
        self._question_events: deque[HarnessEvent] = deque()
        self._question_bytes = 0
        self._question_wake: Callable[[], None] | None = None
        self.has_completion_owner = False
        self._completion_read: asyncio.Task[bytes] | None = None
        self._question_replies: dict[asyncio.Task[None], Callable[[str], None]] = {}
        self._native_requests: dict[str | int, NativeRequest] = {}
        self._native_request_id_bytes = 0
        self._native_reply_facts: list[NativeReplyEvidence] = []
        self._input_recorder: NativeInputRecorder | None = None
        self._handoff_group_recorder: Callable[[str, dict[str, AcpHistoryInstallation]], Awaitable[None]] | None = None
        self._input_history_recorder: Callable[[str | None, bool], Awaitable[None]] | None = None
        self._input_history_lock = asyncio.Lock()
        self._input_history_scan: tuple[asyncio.Task[str | None], threading.Event] | None = None
        self._input_history_sealed = False
        self._process: asyncio.subprocess.Process | None = None
        self._working_directory: tuple[int, Callable[[], Awaitable[str]]] | None = None
        self._private_settings: PrivateLaunchSettings | None = None
        self._spawn_identity: str | None = None
        self._reuse_candidate: TurnContext | None = None
        self._wiki_route: tuple[str, frozenset[str]] | None = None
        self._started_at: float | None = None
        self._spawned_at: float | None = None
        self._event_queue: deque[tuple[HarnessEvent, int]] = deque()
        self._event_bytes = 0
        self._observation_queue_usage: dict[ObservationQueueBudget, tuple[int, int]] = {}
        self._history_reserved = (0, 0)
        self._event_changed = asyncio.Event()
        self._stdout_task: asyncio.Task[None] | None = None
        self._stdout_read_wait: asyncio.Timeout | None = None
        self._stdout_cutoff: asyncio.Future[bool] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = ""
        self._diagnostic_secrets: tuple[str, ...] = ()
        self._stderr_masking: DiagnosticStream | None = None
        self._protect(settings.auth_token, binding.challenge if binding else "")
        self.credential: HarnessCredential | None = None
        self.protocol_issues: dict[str, int] = {}
        self.protocol_locations: list[dict[str, Any]] = []
        self._stdout_line_number = 0
        self._stream_closed: bool = False
        self._closed_observations: tuple[HarnessEvent, ...] | None = None
        self._output_released = False
        self._retirement_output: bool | None = None
        self._stream_failure: HarnessEvent | None = None
        self._root_output_cutoff = False
        self._stdout_frame_bytes = 0
        self._max_native_event_bytes = 0
        self._peak_output_count = 0
        self._peak_output_bytes = 0
        self._terminal_before_collection_error = False
        self._terminal_before_output_overflow = False
        # A bound provider terminal must survive presentation overflow too.
        # It is delivered once, after the accepted finite output prefix.
        self._provider_terminal: HarnessEvent | None = None
        self._provider_terminal_needs_input_proof = False
        self.collection_preceded_terminal = False
        self._failure_delivered = False
        self.native_end_reason = "process_ended"
        self._activity_generation = 0
        self._activity_callback: Callable[[float | None], None] | None = None
        self._admission_close_callback: Callable[[AttemptSeal], None] | None = None
        self._steering_wake: Callable[[], None] | None = None
        self._observation_clock: Callable[[float], dict[str, Any]] | None = None
        # Events that arrive with no turn in flight (native-subagents.md §7):
        # an asynchronous sub-agent finishing, the follow-up turn the CLI
        # wakes to report it, a native cron tick. Without a handler they are
        # dropped, which is what the CLI's own "Async agent launched
        # successfully" path used to look like from the UI: a card that never
        # finished and an answer that never arrived.
        self._idle_handler: Callable[[HarnessEvent], Awaitable[None]] | None = None
        self._observation_handler: Callable[[HarnessEvent], None] | None = None
        self._connection_observation_handler: Callable[[HarnessEvent], None] | None = None
        self._held_connection: HostConnection | None = None

    @property
    def profile(self) -> RuntimeProfile:
        return self._profile

    def observe_model_defaults(self, working_dir: str, defaults: NativeModelDefaults) -> NativeModelEvidence | None:
        publish = self._publish_model_defaults
        if publish is None:
            return None
        self._publish_model_defaults = None
        self.verify_execution_binding(working_dir)
        return publish(working_dir, self.require_working_directory(working_dir), defaults)

    def verify_execution_binding(self, working_dir: str) -> Hashable | None:
        if self._profile.capture_execution_binding is None:
            return None
        binding = self._execution_binding
        if binding is None:
            raise HarnessPreparationError.pre_send(
                f"The original {self._profile.display_name} execution could not be verified.", "configuration_changed",
            )
        binary = self._profile.turn_binary() if self._profile.turn_binary else self._profile.binary
        binding.verify(working_dir, which_with_fallback(binary) or binary)
        return binding.identity

    def acp_configuration_current(self) -> bool:
        process, binding = self._process, self._execution_binding
        # The last input may have been written before a tool grant was
        # revoked. Its group also needs the original grant at settlement.
        if process is None or binding is None or self._acp_cwd is None or not self.tools_current:
            return False
        private = self._private_settings
        pid, script_fd = process.pid, None
        if isinstance(private, AntigravityAskSettings):
            if private.pid is None:
                return False
            pid, script_fd = private.pid, private.script_fd
        watch = self._acp_config_observation
        return (process_matches(binding.executable, process.pid, pid, self._acp_cwd, script_fd)
                and (watch is None or watch.confirm()))

    async def _read_acp_configuration[T](self, read: Callable[[], T], release: Callable[[], None]) -> T:
        # Cancellation must let retirement stop the waiting wrapper immediately.
        # Only the original reader's exit permits reuse of the watch descriptor.
        try:
            return await self._read_before_launch(read)
        finally:
            reader = self._acp_reader_exit
            if reader is not None and not reader.done():
                reader.add_done_callback(lambda _: release())
            else:
                release()

    async def _read_before_launch[T](self, read: Callable[[], T]) -> T:
        def check() -> None:
            self._check_preparation_open()
            self._check_turn_deadline()

        check()
        if self._acp_reader_exit is not None:
            raise RuntimeError("An ACP configuration read is already active")
        # Process-group retirement needs the default executor even while
        # every active configuration read is blocked in filesystem I/O.
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="acp-config")
        result = asyncio.get_running_loop().run_in_executor(pool, copy_context().run, read)

        async def retire_reader() -> None:
            try:
                await asyncio.wait({result})
                result.exception()  # Retrieve late errors even if startup was cancelled.
            finally:
                await asyncio.to_thread(pool.shutdown)

        self._acp_reader_exit = asyncio.create_task(retire_reader(), name="acp-reader-exit")
        budget = asyncio.timeout_at(self._turn_deadline)
        try:
            async with budget:
                await self._join_acp_reader()
        except TimeoutError as error:
            if budget.expired():
                raise HarnessDeadlineExceeded("The original turn deadline passed") from error
            raise
        check()
        return result.result()

    async def _join_acp_reader(self) -> None:
        if self._acp_reader_exit is not None:
            await _await_owned_task(self._acp_reader_exit)
            self._acp_reader_exit = None

    def bind_private_launch(self, guard: Callable[[Callable[[], None]], Awaitable[None]]) -> None:
        self._private_launch_guard = guard

    def bind_history_write(self, guard: Callable[[str | None, Callable[[], None]], Awaitable[None]]) -> None:
        self._history_write = guard

    def bind_configuration_write(self, boundary: Callable[[], AbstractAsyncContextManager[None]]) -> None:
        self._configuration_write = boundary

    def bind_working_directory(self, fd: int, authorize: Callable[[], Awaitable[str]]) -> None:
        """Borrow the request's open directory until the request retires."""
        self._working_directory = (fd, authorize)

    def unbind_working_directory(self, fd: int) -> None:
        if self._working_directory is not None and self._working_directory[0] == fd:
            self._working_directory = None

    def _working_directory_changed(self, message: str) -> HarnessPreparationError:
        if self._execution_binding is not None:
            return HarnessPreparationError.pre_send(message, "working_directory_changed")
        return HarnessPreparationError(message, error_code="working_directory_changed")

    async def _physical_working_directory(self) -> str:
        if self._working_directory is not None:
            return await self._working_directory[1]()
        try:
            process_id = self.process_group_id
            if process_id is None:
                raise OSError("The runtime has not started")
            return os.readlink(f"/proc/{process_id}/cwd")
        except OSError as error:
            if self._execution_binding is not None:
                raise self._working_directory_changed("The runtime working directory is unavailable.") from error
            raise HarnessPreparationError("The runtime working directory is unavailable") from error

    def require_working_directory(self, path: str) -> os.stat_result:
        try:
            process_id = self.process_group_id
            if process_id is None:
                raise OSError("The runtime has not started")
            expected = os.stat(path) if self._working_directory is None else os.fstat(self._working_directory[0])
            require_process_working_directory(process_id, path, expected)
            return expected
        except OSError as error:
            raise self._working_directory_changed("The runtime working directory changed or is unavailable") from error

    async def discover_native_defaults(self, working_dir: str) -> NativeModelEvidence | None:
        discover = self._config.discover_native_defaults
        if discover is None:
            return None
        deadline = self._turn_deadline
        budget = asyncio.timeout_at(deadline)
        try:
            async with budget:
                self._check_input_admission()
                if await self._physical_working_directory() != working_dir:
                    raise self._working_directory_changed(
                        f"The {self._profile.display_name} working directory moved before model discovery",
                    )
                directory = self.require_working_directory(working_dir)
                timeout = min(15.0, deadline - time.monotonic()) if deadline is not None else 15.0
                admission = ModelAdmission(
                    self, self._check_input_admission, self._config.authorize_spawn, self._track_model_probe,
                    execution_binding=self._execution_binding,
                )
                return await discover(working_dir, directory, admission, timeout)
        except TimeoutError as error:
            if budget.expired():
                raise HarnessDeadlineExceeded("The original turn deadline passed") from error
            raise

    @property
    def captures_retirement_output(self) -> bool:
        if self._retirement_output is not None:
            return self._retirement_output
        return self._driver.multiplexed or bool(
            self._driver.retains_retirement_output and self.input_may_have_run and not self._output_released)

    @property
    def process_group_id(self) -> int | None:
        """prepare_spawn creates a group led by the CLI's PID."""
        return self._process.pid if self._process is not None else None

    def _protect(self, *values: str) -> None:
        for literal in credential_literals(*values):
            if literal in self._diagnostic_secrets:
                continue
            self._diagnostic_secrets += (literal,)
            if self._stderr_masking is not None:
                self._stderr_masking.add_secret(literal)

    def bind_diagnostic_credential(self, credential: HarnessCredential | None) -> None:
        """Preparation and signature checks can fail before start."""
        self._protect(settings.auth_token, credential.secret if credential else "")

    def format_exception(self, error: BaseException) -> str:
        """Format full local details using this run's captured credentials."""
        if self._driver.private_protocol_diagnostics:
            return "Private native history observation failed"
        return exception_diagnostic(error, secrets=self._diagnostic_secrets)

    def exception_message(self, error: BaseException) -> str:
        if self._driver.private_protocol_diagnostics:
            return "Private native history observation failed"
        return self.format_diagnostic((str(error),)) or type(error).__name__

    def format_provider_error(self, details: dict[str, Any]) -> dict[str, Any]:
        return diagnostic_data(details, secrets=self._diagnostic_secrets)

    def format_diagnostic(self, parts: Iterable[str]) -> str | None:
        """Check both original fields and the composed message before truncating."""
        fields = [part for part in parts if part]
        return compose_diagnostic(fields, secrets=self._diagnostic_secrets)

    # ------------------------------------------------------------------ lifecycle

    async def _prepare_wiki_route(self) -> None:
        if self._config.wiki_mode is not None:
            from ..wiki.registry import registry
            from ..wiki.workflow import launch_route

            self._wiki_route = await registry.run_sync(launch_route, self._config.wiki_mode, self._config.wiki_task_id)
            self._check_preparation_open()

    def _make_context(
        self,
        prompt: str,
        working_dir: str,
        resume_id: str | None,
        credential: HarnessCredential | None,
    ) -> TurnContext:
        """Run the shared assembly (MCP selection, system-prompt composition,
        working-dir absolutization) into a neutral TurnContext. Side-effect
        free outside this Run, including during argv inspection."""
        self.bind_diagnostic_credential(credential)
        context = assembly.assemble_turn(
            self._profile, self._config, prompt, working_dir, resume_id, credential,
            run_lease_id=self.run_lease_id, work_id=self.work_id,
            mcp_restricted=self._mcp_resume_notice is not None, wiki_route=self._wiki_route,
            transport_only=self._mcp_input_gate is not None, protect_bearer=self._protect,
        )
        self._protect(*context.mcp_diagnostic_secrets())
        context.turn_deadline = self._turn_deadline
        return context

    def build_argv(
        self,
        prompt: str,
        working_dir: str,
        resume_id: str | None = None,
        credential: HarnessCredential | None = None,
    ) -> tuple[list[str], dict[str, Any]]:
        """The pre-spawn half of a turn: assemble the context and let the
        profile render the argv. Returns `(argv, kwargs)` without spawning and
        without FS side effects — `start()` calls this then spawns; tests call
        it to inspect the command/env a turn would use."""
        ctx = self._make_context(prompt, working_dir, resume_id, credential)
        return self._driver.build_argv(ctx)

    async def start(
        self,
        prompt: str,
        working_dir: str,
        resume_id: str | None = None,
        credential: HarnessCredential | None = None,
        *, operation: Literal["message", "compact"] = "message",
    ) -> None:
        if self._started_at is not None:
            raise RuntimeError("HarnessRun already started")
        if self._lease_closed:
            raise RuntimeError("HarnessRun has been retired")
        if operation == "compact" and (not self.profile.can_compact or not resume_id):
            raise ValueError("Native compaction requires a supported runtime and exact history")

        self.bind_diagnostic_credential(credential)
        self.credential = credential
        self._started_at = time.monotonic()
        self._driver.begin_turn()

        from ..mcp_identity import work_is_open

        if not work_is_open(self.work_id):
            raise RuntimeError("Delegated work is closed")

        async def prepare() -> tuple[TurnContext, list[str], dict[str, Any]]:
            await self._driver.begin_input(self, resume_id, operation=operation)
            candidate, self._reuse_candidate = self._reuse_candidate, None
            if candidate is None:
                await self._prepare_wiki_route()
                context = self._make_context(prompt, working_dir, resume_id, credential)
            else:
                context = replace(candidate, prompt=prompt, resume_id=resume_id, turn_deadline=self._turn_deadline)
            context.operation = operation
            if self._mcp_resume_notice is not None:
                context.system_prompt = "\n\n".join((context.system_prompt, self._mcp_resume_notice))
            argv, kwargs = self._driver.build_argv(context)
            kwargs["env"] = launch_environment(kwargs.get("env"))
            self._protect(*self._driver.bind_launch(context, kwargs["env"]))
            argv, kwargs = prepare_spawn(
                argv, kwargs, create_cwd=self._working_directory is None and not self._profile.binds_working_directory,
            )
            if self._driver.observes_acp_configuration and operation == "message" and self.mcp_input_available:
                try:
                    observer = AcpExecutionObservation(self.invalidate_steering, self._read_acp_configuration)
                    self._acp_config_observation = observer

                    def check_assembly() -> None:
                        sources = observer.observe(
                            Path(kwargs["env"].get("HOME", "")), Path(context.working_dir), Path(argv[0]),
                            private_ask=isinstance(kwargs.get("private_settings"), AntigravityAskSettings),
                        )
                        check_native_namespaces(sources, frozenset(server.key for server in context.mcp_servers))

                    await observer.collect(check_assembly)
                except HarnessDeadlineExceeded:
                    raise
                except (OSError, RuntimeError, ValueError):
                    if self._acp_config_observation is not None:
                        self._acp_config_observation.close()
                    self.invalidate_steering("assembly_mismatch")
            if capture := self._profile.capture_execution_binding:
                directory = f"/proc/self/fd/{self._working_directory[0]}" if self._working_directory else context.working_dir
                binding = await self._read_before_launch(lambda: capture(directory, argv[0]))
                self._execution_binding = replace(binding, usage=self._config.usage)
            self._private_settings = kwargs.pop("private_settings", None)
            if self._private_settings is not None:
                self._check_turn_deadline()
                await self._private_settings.prepare(deadline=self._turn_deadline, read=self._read_before_launch)
            return context, argv, kwargs

        preparation = asyncio.create_task(prepare(), name="harness-preparation")
        self._preparation_task = preparation
        try:
            ctx, argv, kwargs = await preparation
        except BaseException:
            self._begin_retirement()
            raise
        finally:
            if preparation.done():
                self._preparation_task = None
        self._check_preparation_open()
        spawn_identity = self._context_signature(ctx)
        # Freeze the actual HTTP selection before spawn, including any private ask relay.
        input_routes = frozenset(
            (urlsplit(entry.url).path, entry.installation_id)
            for entry in ctx.mcp_servers if entry.is_http
        )
        if self._lease_closed:
            raise asyncio.CancelledError

        request_id, attempt_id = self._tool_context or (None, None)
        physical_dir = ctx.working_dir

        def bind_model_observation(directory: str, binding: Hashable | None) -> None:
            identify = self._profile.model_discovery_identity
            if identify is not None and resume_id is None and self._capture_model_defaults is not None:
                expected = os.fstat(self._working_directory[0]) if self._working_directory else os.stat(directory)
                self._publish_model_defaults = self._capture_model_defaults(
                    expected, identify(directory, executable=argv[0], env=kwargs["env"]), binding, time.monotonic(),
                )

        async def authorize_launch() -> bool:
            nonlocal physical_dir
            if self._config.authorize_spawn is not None:
                try:
                    await self._config.authorize_spawn()
                except asyncio.CancelledError:
                    return False  # No OS spawn has been submitted.
            if self._working_directory is not None:
                fd, authorize_directory = self._working_directory
                physical_dir = await authorize_directory()
                kwargs["cwd"] = f"/proc/self/fd/{fd}"
            return not self._lease_closed and work_is_open(self.work_id)

        async def spawn_process() -> None:
            if not await authorize_launch():
                return
            from ..mcp_identity import register_run
            if self._config.session_id:
                register_run(self.run_lease_id, self._config.session_id, self._config.user_id, self.work_id,
                             input_gate=self._mcp_input_gate, input_routes=input_routes, tools=self._tools)
            binding = self._execution_binding
            if self._driver.observes_acp_configuration:
                self._acp_cwd = Path(physical_dir)
            launch_argv = self._private_settings.materialize(
                argv, working_dir=physical_dir, executable=binding.executable if binding is not None else None,
            ) if self._private_settings else argv
            logger.info("Harness spawn provider=%s run=%s request=%s attempt=%s argv=%s cwd=%s",
                        self._profile.backend, self.run_lease_id, request_id, attempt_id,
                        [diagnostic_text(str(arg), secrets=self._diagnostic_secrets) for arg in launch_argv],
                        diagnostic_text(str(kwargs.get("cwd")), secrets=self._diagnostic_secrets))
            try:
                # No await separates current authority from submitting the spawn.
                validate_launch(launch_argv, kwargs.get("env"))
                self._check_turn_deadline()
                identity = self.verify_execution_binding(physical_dir)
                if binding is not None:
                    binding.verify_environment(kwargs["env"])
                if self._private_settings is None:
                    bind_model_observation(physical_dir, identity)
                if self._driver.input_in_argv:
                    self.input_may_have_run = True
                # Retirement joins the original spawn even when the startup
                # caller has already withdrawn.
                self._process = await asyncio.create_subprocess_exec(
                    *launch_argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=self._driver.stdout_line_limit_bytes or _STDOUT_LINE_LIMIT_BYTES,
                    **kwargs,
                )
            except BaseException:
                if self._acp_config_observation is not None:
                    self._acp_config_observation.close()
                if self._private_settings is not None:
                    self._private_settings.close()
                raise

        async def launch_process() -> asyncio.subprocess.Process:
            spawn = asyncio.create_task(spawn_process())
            self._spawn_task = spawn
            try:
                await _await_owned_task(spawn)
                self._spawned_at = time.monotonic()
            except HarnessDeadlineExceeded:
                self._spawn_task = None
                self._begin_retirement()
                raise
            except asyncio.CancelledError:
                # Retirement joins the original submission before reading its handle.
                self._begin_retirement()
                raise
            except Exception as error:
                logger.error("Harness spawn failed provider=%s run=%s request=%s attempt=%s error_type=%s errno=%s elapsed_ms=%s\n%s",
                             self._profile.backend, self.run_lease_id, request_id, attempt_id,
                             type(error).__name__, error.errno if isinstance(error, OSError) else None,
                             int((time.monotonic() - started_at) * 1000),
                             self.format_exception(error))
                self._spawn_task = None
                self._begin_retirement()
                raise
            self._spawn_task = None
            process = self._process
            if process is None or self._lease_closed or not work_is_open(self.work_id):
                self._begin_retirement()
                raise asyncio.CancelledError
            return process

        started_at = self._started_at
        process = await launch_process()
        private = self._private_settings
        if private is not None:
            async def admit_private_launch(permit: Callable[[], None]) -> None:
                observer = self._acp_config_observation
                if (isinstance(private, AntigravityAskSettings) and observer is not None
                        and observer.confirm()):
                    try:
                        await observer.collect(lambda: private.observe_config(observer))
                    except HarnessDeadlineExceeded:
                        raise
                    except (OSError, RuntimeError, ValueError):
                        observer.close()
                        self.invalidate_steering("assembly_mismatch")
                directory = await self._physical_working_directory()

                def write_permit() -> None:
                    if directory != physical_dir:
                        raise self._working_directory_changed("The runtime directory moved before launch")
                    binding = self.verify_execution_binding(directory)
                    self.require_working_directory(directory)
                    self._check_input_admission()
                    bind_model_observation(directory, binding)
                    permit()

                if self._private_launch_guard is not None:
                    await self._private_launch_guard(write_permit)
                else:
                    write_permit()

            confirmation = private.confirm_launch(process, admit_private_launch)
            if confirmation is not None:
                confirming = asyncio.create_task(confirmation, name="harness-private-launch")
                self._preparation_task = confirming
                try:
                    await confirming
                    if self._lease_closed:
                        raise asyncio.CancelledError
                except BaseException:
                    self._begin_retirement()
                    raise
                finally:
                    if confirming.done():
                        self._preparation_task = None
        self._connection = HostConnection(self.run_lease_id)
        self._business_input = BusinessInputScope(self._connection, self._tool_context)
        self._spawn_identity = spawn_identity
        self._stdout_task = asyncio.create_task(
            self._read_stdout(), name=f"{self._profile.backend}-stdout"
        )
        self._stderr_task = asyncio.create_task(
            self._read_stderr(), name=f"{self._profile.backend}-stderr"
        )

        if operation == "compact":
            await self._driver.start_compact(self, ctx)
        else:
            await self._driver.start_input(self, ctx)

    async def start_compact(self, working_dir: str, resume_id: str | None,
                            credential: HarnessCredential | None = None) -> None:
        await self.start("", working_dir, resume_id, credential, operation="compact")

    @property
    def compact_result(self) -> CompactResult:
        result = self._driver.compact_result
        # Classify the native command before masking the Owner's saved and live copies.
        update: dict[str, Any] = {}
        if result.reason:
            update["reason"] = diagnostic_text(result.reason, secrets=self._diagnostic_secrets)
        if command := result.native_command:
            update["native_command"] = command.model_copy(update=diagnostic_command(
                command.model_dump(), secrets=self._diagnostic_secrets))
        return result.model_copy(update=update) if update else result

    @property
    def can_compact(self) -> bool:
        return self._driver.compaction_available

    def close_stdin(self) -> None:
        """Give the captured process EOF; the run retains retirement ownership."""
        if self._process is not None and self._process.stdin is not None and not self._process.stdin.is_closing():
            try:
                self._process.stdin.close()
            except Exception as error:
                logger.debug("Harness stdin close failed provider=%s run=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, type(error).__name__,
                             self.format_exception(error))

    async def send_input(self, text: str, *, input_id: str | None = None) -> str:
        """Ask the driver to encode input; return is local delivery evidence."""
        return await self._driver.send_input(self, text, input_id=input_id)

    @property
    def connection(self) -> HostConnection | None:
        return self._connection

    @property
    def started_at(self) -> float | None:
        return self._started_at

    @property
    def spawned_at(self) -> float | None:
        return self._spawned_at

    @property
    def protocol_stream_intact(self) -> bool:
        return not self.protocol_issues

    def finish_process_attempt(self, binding: ObservationBinding, *, hold: bool) -> None:
        """Apply the Driver's resource request when the original Owner settles."""
        if (binding.connection is self._connection and binding.identity == self._tool_context
                and not self._lease_closed):
            if self.native_attempt_ended_at is None:
                self.native_attempt_ended_at = time.monotonic()
                self._notify_attempt_seal(self.native_attempt_ended_at, "backend")
                self.steering_changed()
            self._held_connection = binding.connection if hold else None

    @property
    def native_completion_deadline(self) -> float | None:
        ended_at = self.native_attempt_ended_at
        return ended_at + _NATIVE_COLLECTION_GRACE if ended_at is not None else None

    def capture_business_input(self) -> BusinessInputScope:
        scope = self._business_input
        if scope is None:
            raise SteerNotAccepted("The original input scope is closed")
        self._require_business_scope(scope)
        return scope

    def _require_business_scope(self, scope: BusinessInputScope) -> None:
        if (scope is not self._business_input or scope.connection is not self._connection
                or scope.identity != self._tool_context or self._lease_closed):
            raise SteerNotAccepted("The original input scope is closed")

    def capture_observation(self, scope: BusinessInputScope) -> ObservationBinding:
        self._require_business_scope(scope)
        return _ObservationWriter(scope.connection, scope.identity, self._observation_handler, self._tool_identity_tracker,
                                  usage=self._config.usage)

    async def write_business_input(
        self, scope: BusinessInputScope, data: bytes, *, working_dir: str | None = None,
        verify: Callable[[], None] | None = None, on_write: Callable[[], None] | None = None,
    ) -> None:
        await self._write_business_input(scope, data, working_dir=working_dir, verify=verify, on_write=on_write)

    async def write_steering_input(
        self, scope: BusinessInputScope, data: bytes, *, verify: Callable[[], None],
        prepare: Callable[[], Awaitable[None]] | None = None,
        working_dir: str | None = None, before_write: Callable[[], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> None:
        await self._write_business_input(scope, data, working_dir=working_dir, verify=verify,
                                         on_write=on_write, native_steer=True, prepare=prepare, before_write=before_write)

    async def _write_business_input(
        self, scope: BusinessInputScope, data: bytes, *, working_dir: str | None,
        verify: Callable[[], None] | None, on_write: Callable[[], None] | None, native_steer: bool = False,
        prepare: Callable[[], Awaitable[None]] | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> None:
        recorder = self._input_history_recorder
        try:
            await self._write_lock.acquire()
        except asyncio.CancelledError as error:
            if native_steer:
                raise SteerNotAccepted("Native input was cancelled before writing") from error
            raise
        try:
            write_started = False
            try:
                self._require_business_scope(scope)
                if prepare is not None:
                    await prepare()
                if recorder is not None and not self.input_may_have_run:
                    # A crash after this commit is conservative uncertainty.
                    # Recheck authority after storage, before the actual write.
                    await recorder(None, True)
                await self.authorize_input()
                async with self._configuration_write():
                    if working_dir is None and self._working_directory is not None:
                        # A retained process must still target this request's pinned directory.
                        working_dir = await self._physical_working_directory()
                    elif working_dir is not None and await self._physical_working_directory() != working_dir:
                        raise self._working_directory_changed("The runtime session directory moved before input was written")
                    proc = self._process
                    stdin = proc.stdin if proc is not None else None
                    if stdin is None:
                        self._require_business_scope(scope)
                        raise RuntimeError("CLI stdin is not open")

                    def write() -> None:
                        nonlocal write_started
                        if native_steer and not self.tools_current:
                            self.invalidate_steering("authority_revoked", "write")
                            raise SteerNotAccepted("The original tool selection changed")
                        if stdin.is_closing():
                            # A terminal may have revoked this scope while the
                            # write guard waited, before the peer closed stdin.
                            self._require_business_scope(scope)
                            raise RuntimeError("CLI stdin is not open")
                        if verify is not None:
                            with self.steering_check("write"):
                                verify()
                        if working_dir is not None:
                            self.require_working_directory(working_dir)
                        self._require_business_scope(scope)
                        try:
                            self._check_input_admission()
                        except Exception:
                            self.invalidate_steering("authority_revoked", "write")
                            raise
                        if self._mcp_input_gate is not None and not native_steer:
                            owner, attempt = self.input_identity
                            self._mcp_input_gate.input_written(owner, attempt, owner)
                        if before_write is not None:
                            before_write()
                        self.input_may_have_run = True
                        write_started = True
                        try:
                            stdin.write(data)
                        finally:
                            if on_write is not None:
                                on_write()

                    guard = self._steer_write_guard if native_steer else self._business_write_guard
                    if guard is None:
                        write()
                    else:
                        await guard(write)
            except (Exception, asyncio.CancelledError) as error:
                if native_steer and not write_started:
                    if isinstance(error, HarnessPreparationError):
                        self.invalidate_steering("configuration_changed", "write")
                    raise SteerNotAccepted(str(error)) from error
                raise
            await stdin.drain()
        except (asyncio.CancelledError, TimeoutError):
            if write_started:
                self._incomplete_write()
            raise
        finally:
            self._write_lock.release()

    def _incomplete_write(self) -> None:
        if self._driver.retire_on_incomplete_write:
            # Close under the lock, including to retirement control traffic.
            self.close_stdin()
            self.retire(reason="parent_error")
            self._retirement_control_until = None

    async def authorize_input(self) -> None:
        try:
            if self._config.authorize_spawn is not None:
                await self._config.authorize_spawn()
            self._check_input_admission()
        except Exception:
            self.invalidate_steering("authority_revoked", "write")
            raise

    def _track_model_probe(self, retired: asyncio.Future[None]) -> None:
        self._check_input_admission()
        self._model_probe_retired = retired

    def _check_preparation_open(self) -> None:
        from ..mcp_identity import work_is_open

        # Delegation revocation can precede the Owner's cancellation command.
        if self._lease_closed or not work_is_open(self.work_id):
            raise asyncio.CancelledError

    def _check_input_admission(self) -> None:
        from ..mcp_identity import McpScope, scope_is_live, work_is_open

        if self._lease_closed:
            raise RuntimeError("HarnessRun has been retired")
        if not work_is_open(self.work_id):
            raise RuntimeError("Delegated work is closed")
        if self._config.session_id and not scope_is_live(McpScope(
            self._config.session_id, user_id=self._config.user_id,
            run_lease_id=self.run_lease_id, work_id=self.work_id,
        )):
            raise RuntimeError("HarnessRun lease is no longer active")
        self._check_turn_deadline()

    def bind_turn_deadline(self, deadline: float | None) -> None:
        self._turn_deadline = deadline

    def restrict_mcp_input(self, notice: str | None = None) -> None:
        if self._mcp_input_gate is not None:
            if notice is not None:
                self._mcp_resume_notice = notice
            # History collection and EOF revoke direct input even on a healthy launch.
            self._sealed_steering_qualification = self.steering_qualification
            self._mcp_input_gate.seal()
            if self._driver.observes_acp_configuration:
                self.invalidate_steering()

    @property
    def mcp_input_available(self) -> bool:
        return self._mcp_input_gate is not None and not self._mcp_input_gate.sealed

    def recognizes_mcp_input_challenge(self, challenge: object) -> bool:
        return self._mcp_input_gate is not None and self._mcp_input_gate.recognizes_challenge(challenge)

    @property
    def mcp_opening_input_observed(self) -> bool:
        return self._mcp_input_gate is not None and self._mcp_input_gate.opening_input_seen

    def mcp_input_observed(self, input_id: str) -> bool:
        return self._mcp_input_gate is not None and self._mcp_input_gate.input_seen(input_id)

    def pending_mcp_input_authorization(self, input_id: str, *, for_rejection: bool = False) -> asyncio.Future[None] | None:
        gate = self._mcp_input_gate
        return gate.pending_authorization(input_id, for_rejection=for_rejection) if gate is not None else None

    def when_mcp_input_observed(self, input_id: str, notify: Callable[[], None]) -> None:
        if self._mcp_input_gate is not None:
            self._mcp_input_gate.when_input_observed(input_id, notify)

    def try_reject_mcp_input(self, input_id: str) -> bool:
        gate = self._mcp_input_gate
        return gate is None or gate.try_reject_input(input_id)

    def redact_mcp_input_challenge(self, challenge: str) -> None:
        self._protect(challenge)

    def activate_mcp_steer(self, scope: BusinessInputScope, input_id: str, challenge: str) -> None:
        self._require_business_scope(scope)
        if self._mcp_input_gate is not None:
            owner, attempt = self.input_identity
            self._mcp_input_gate.input_written(owner, attempt, input_id, challenge)

    def _take_mcp_input_receipt(self, tool: str, receipt: ToolReceipt) -> bool:
        return self._mcp_input_gate is not None and self._mcp_input_gate.take_receipt(tool, receipt)

    def _check_turn_deadline(self) -> None:
        if self._turn_deadline is not None and time.monotonic() >= self._turn_deadline:
            raise HarnessDeadlineExceeded("The original turn deadline passed")

    def bind_input_recorder(self, recorder: NativeInputRecorder) -> None:
        self._input_recorder = recorder

    def bind_business_write(self, guard: Callable[[Callable[[], None]], Awaitable[None]] | None) -> None:
        self._business_write_guard = guard

    def bind_steering_write(self, guard: Callable[[Callable[[], None]], Awaitable[None]]) -> None:
        self._steer_write_guard = guard

    def bind_input_history_recorder(self, recorder: Callable[[str | None, bool], Awaitable[None]] | None) -> None:
        self._input_history_recorder = recorder

    @property
    def needs_input_history_proof(self) -> bool:
        return self._input_history_recorder is not None

    def bind_handoff_input_group(
        self, recorder: Callable[[str, dict[str, AcpHistoryInstallation]], Awaitable[None]],
    ) -> None:
        self._handoff_group_recorder = recorder

    @property
    def verifies_handoff_input_group(self) -> bool:
        return self._handoff_group_recorder is not None

    async def record_handoff_input_group(self, root: str, members: dict[str, AcpHistoryInstallation]) -> None:
        recorder = self._handoff_group_recorder
        if recorder is not None and members:
            await recorder(root, members)

    def require_live_input_history_commit(self) -> None:
        """Check the original run immediately before committing an active replay proof."""
        self._check_input_admission()
        deadline = self._driver.history_deadline
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise HarnessDeadlineExceeded("History verification deadline expired")

    @property
    def history_deadline(self) -> float | None:
        return self._driver.history_deadline

    @property
    def requires_live_history_commit(self) -> bool:
        return self._driver.requires_live_history_commit

    @property
    def installed_acp_history(self) -> tuple[AcpNativeInputEvidence | None, dict[str, AcpHistoryInstallation]]:
        return self._driver.installed_acp_history()

    async def record_installed_input(self, *, deadline: float | None = None) -> None:
        """Settle the original recorder from the driver's exact opening input."""
        recorder = self._input_history_recorder
        if recorder is None or self._input_history_sealed:
            return
        bounded = self._driver.requests_process_hold
        collection_end = deadline
        if bounded and collection_end is None:
            collection_end = time.monotonic() + _NATIVE_COLLECTION_GRACE
        budget = asyncio.timeout_at(collection_end)
        recording = False
        try:
            async with budget, self._input_history_lock if bounded else nullcontext():
                if recorder is not self._input_history_recorder or self._input_history_sealed:
                    return
                may_have_run = self.input_may_have_run
                identity = None
                if may_have_run:
                    identity = await self._scan_installed_history(collection_end if bounded else None)
                if (not self._input_history_sealed and recorder is self._input_history_recorder
                        and (identity is not None or not may_have_run)):
                    recording = True
                    await recorder(identity, may_have_run)
                    if recorder is self._input_history_recorder:
                        self._input_history_recorder = None
        except TimeoutError:
            if deadline is not None or recording or not budget.expired():
                raise
            # An exhausted optional read leaves installation unknown. The
            # original worker still belongs to this Run's exit proof.

    async def _scan_installed_history(self, deadline: float | None) -> str | None:
        scan = self._driver.installed_input_history
        if deadline is None:
            return await asyncio.to_thread(scan)
        await self._join_input_history_scan()
        if self._input_history_sealed:
            return None
        stopped = threading.Event()

        def should_stop() -> bool:
            return stopped.is_set() or time.monotonic() >= deadline

        worker = asyncio.create_task(asyncio.to_thread(scan, should_stop=should_stop), name="input-history-scan")
        self._input_history_scan = (worker, stopped)
        try:
            identity = await _await_owned_task(worker)
            return None if should_stop() else identity
        finally:
            stopped.set()
            if worker.done() and not worker.cancelled():
                self._input_history_scan = None

    async def _join_input_history_scan(self) -> None:
        # Cancelling an asyncio waiter cannot stop a filesystem read already
        # running on a worker. Keep its actual completion in the Run proof.
        captured = self._input_history_scan
        if captured is None:
            return
        worker, stopped = captured
        stopped.set()
        if not worker.done():
            _, pending = await asyncio.wait({worker}, timeout=_NATIVE_COLLECTION_GRACE)
            if pending:
                raise RuntimeError("The original input history reader did not retire")
        if worker.cancelled():
            raise RuntimeError("The original input history reader has no exit proof")
        worker.exception()
        if self._input_history_scan is captured:
            self._input_history_scan = None

    @property
    def input_identity(self) -> tuple[str, str]:
        if self._tool_context is None:
            raise RuntimeError("Native input requires an original request and attempt")
        return self._tool_context

    def capture_input_recorder(self) -> NativeInputRecorder:
        recorder = self._input_recorder
        if recorder is None:
            raise RuntimeError("Native input requires its original submission recorder")

        async def record(evidence: NativeInputEvidence, *, only_if_reserved: bool = False,
                         history: AcpHistoryInstallation | None = None) -> None:
            if evidence.state in {"accepted", "rejected"}:
                # An observed proof outlives cancellation of its reader.
                save = recorder(evidence, only_if_reserved=True) if only_if_reserved else recorder(evidence)
                await complete_cleanup(save)
            elif history is not None:
                await recorder(evidence, history=history)
            else:
                await recorder(evidence)

        return record

    async def write_active_control(
        self, scope: BusinessInputScope, data: bytes | Callable[[str], bytes], *,
        on_write: Callable[[], None] | None = None, prepare: Callable[[], Awaitable[None]] | None = None,
        verify: Callable[[], None] | None = None,
    ) -> None:
        async with self._write_lock:
            self._require_business_scope(scope)
            await self.authorize_input()
            if prepare is not None:
                await prepare()
                await self.authorize_input()
            if callable(data):
                working_dir = await self._physical_working_directory()
                data = data(working_dir)
                self.require_working_directory(working_dir)
            def claim() -> None:
                self._require_business_scope(scope)
                self._check_input_admission()
                if verify is not None:
                    verify()

            await self._write_control_frame(data, on_write=on_write, claim=claim, active=True)

    def _retirement_control_open(self) -> bool:
        until = self._retirement_control_until
        return self._lease_closed and until is not None and asyncio.get_running_loop().time() < until

    async def write_retirement_control(
        self, connection: HostConnection, data: bytes, *, on_write: Callable[[], None] | None = None,
    ) -> None:
        async with self._write_lock:
            if (connection is not self.connection or not self._retirement_started.is_set()
                    or not self._retirement_control_open()):
                raise RuntimeError("The original CLI retirement control is closed")
            await self._write_control_frame(data, on_write=on_write)

    async def _write_control_frame(
        self, data: bytes, *, on_write: Callable[[], None] | None = None,
        claim: Callable[[], None] | None = None, active: bool = False,
    ) -> None:
        proc = self._process
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise RuntimeError("CLI stdin is not open")
        stdin = proc.stdin
        write_started = False

        def write() -> None:
            nonlocal write_started
            if claim is not None:
                claim()
            write_started = True
            stdin.write(data)
            if on_write is not None:
                on_write()

        try:
            if active and self._history_write is not None:
                await self._history_write(self._driver.history_root, write)
            else:
                write()
            await stdin.drain()
        except (asyncio.CancelledError, TimeoutError):
            if write_started:
                self._incomplete_write()
            raise

    def bind_questions(self, wake: Callable[[], None]) -> None:
        self._question_wake = wake

    def offer_question(self, event: HarnessEvent) -> None:
        size = len(json.dumps(event.tool_input, ensure_ascii=True).encode())
        if len(self._question_events) >= 64 or self._question_bytes + size > _EVENT_BUFFER_BYTES:
            raise RuntimeError("Native question handoff exceeded capacity")
        self._question_events.append(event)
        self._question_bytes += size
        self.questions_changed()

    def questions_changed(self) -> None:
        if self._question_wake is not None:
            self._question_wake()

    def bind_completion_owner(self) -> None:
        self.has_completion_owner = True

    @property
    def native_completion_pending(self) -> bool:
        return self._completion_read is not None

    def recheck_completion_candidate(self) -> None:
        wait = self._stdout_read_wait
        if (wait is not None and not self._lease_closed and self._completion_read is None
                and self._driver.completion_candidate):
            wait.reschedule(asyncio.get_running_loop().time())

    async def complete_owner_candidate(self) -> None:
        """Only the original Owner calls after processing its required prefix."""
        read = self._completion_read
        if (read is None or read.done() or self._driver_output_lock.locked() or self._lease_closed
                or self._event_queue or self._question_events or self._question_replies
                or any(self._native_request_pending(request) for request in self._native_requests.values())
                or not self._driver.completion_candidate):
            return
        await self.deliver_driver_output(lambda: self._driver.complete_candidate(self))

    def take_question(self) -> HarnessEvent | None:
        if not self._question_events:
            return None
        event = self._question_events.popleft()
        self._question_bytes -= len(json.dumps(event.tool_input, ensure_ascii=True).encode())
        return event

    @property
    def has_question_events(self) -> bool:
        return bool(self._question_events)

    def _form_request(self, ref: AcpFormQuestionRef) -> NativeRequest | None:
        request = self._native_requests.get(ref.server_request_id)
        if (request is None or (plan := request._reply_plan) is None
                or plan.evidence.question_id != ref.question_id
                or plan.evidence.connection_generation != ref.connection_generation):
            return None
        return request

    def question_open(self, ref: QuestionRef) -> bool:
        if isinstance(ref, AcpFormQuestionRef):
            request = self._form_request(ref)
            return (request is not None and not request._work_cancelled and not request._reply_offered
                    and self._native_reply_open(request, terminal=False))
        return self.question_admission_open and self._driver.question_open(ref)

    @property
    def question_admission_open(self) -> bool:
        return not self._lease_closed

    @staticmethod
    def _claim_reply(request: NativeRequest) -> None:
        if request._reply_deadline is None or asyncio.get_running_loop().time() >= request._reply_deadline:
            raise TimeoutError("Native reply timed out before writing")
        request._may_have_written = True

    async def write_question(self, request: NativeRequest, data: bytes, ref: NativeQuestionRef) -> None:
        def claim() -> None:
            self._claim_reply(request)
            self._driver.question_sent(ref)

        async with self._write_lock:
            # Final eligibility check and write share event-loop serialization.
            # A persisted answer is not permission to answer a resolved request.
            if (request.request_id != ref.server_request_id or not self._native_reply_open(request, terminal=False)
                    or not self.question_open(ref)):
                return
            await self._write_control_frame(data, claim=claim)

    def reply_question(self, ref: NativeQuestionRef, answers: list[dict[str, Any]] | None) -> None:
        request = self._native_requests.get(ref.server_request_id)
        if request is None or not self._native_reply_open(request, terminal=False) or not self.question_open(ref):
            return

        def incomplete() -> bool:
            return request.may_have_written or self.question_open(ref) and not request._resolved

        self._control_reply(request, lambda: self._driver.answer_question(self, ref, answers), incomplete=incomplete)

    def register_native_request(self, connection: HostConnection, request_id: str | int, *,
                                origin: str | None = None, fingerprint: str | None = None,
                                params_digest: str | None = None) -> NativeRequest | None:
        if connection is not self.connection or self._lease_closed and not self._retirement_control_open():
            return None
        original = self._native_requests.get(request_id)
        if original is not None:
            if (original.origin, original.fingerprint, original.params_digest) != (origin, fingerprint, params_digest):
                raise ValueError("Conflicting native server request identity")
            return None
        size = len(request_id) * 4 if isinstance(request_id, str) else (request_id.bit_length() + 7) // 8
        if origin is not None:
            size += len(origin) * 4
        if fingerprint is not None:
            size += len(fingerprint) * 4
        if params_digest is not None:
            size += len(params_digest)
        # Keep completed IDs until EOF. Evicting one could authorize a replay.
        if (len(self._native_requests) >= _NATIVE_REQUEST_COUNT
                or self._native_request_id_bytes + size > _EVENT_BUFFER_BYTES):
            self.fail_stream("native_control_overflow", "Native request registry exceeded capacity")
            return None
        original = NativeRequest(connection, request_id, origin, fingerprint, params_digest,
                                 abort_observation=self._driver.abort_stdout_observation)
        self._native_requests[request_id] = original
        self._native_request_id_bytes += size
        return original

    def resolve_native_request(self, connection: HostConnection, request_id: str | int, *, origin: str) -> None:
        request = self._native_requests.get(request_id)
        if request is not None and request.connection is connection and request.origin == origin:
            request._resolved = True

    def _native_request_pending(self, request: NativeRequest) -> bool:
        return (request.connection is self.connection and not request.may_have_written and not request._resolved
                and self._native_requests.get(request.request_id) is request)

    def _native_reply_open(self, request: NativeRequest, *, terminal: bool) -> bool:
        return self._native_request_pending(request) and (
            not self._lease_closed or terminal and self._retirement_control_open())

    def queue_native_disposition(self, request: NativeRequest, active: NativeReply, cancelled: NativeReply,
                                 evidence: NativeReplyEvidence) -> bool:
        if not self.defer_native_disposition(request, cancelled, evidence):
            return False
        return self.queue_native_reply(request, active, terminal=True)

    def defer_native_disposition(self, request: NativeRequest, cancelled: NativeReply,
                                 evidence: NativeReplyEvidence, *,
                                 form_target: tuple[Literal["request", "tool"], str | int] | None = None) -> bool:
        if request._reply_plan is not None or request._reply_offered or not self._native_request_pending(request):
            return False
        request._reply_plan = NativeReplyPlan(cancelled, evidence, form_target)
        self._native_reply_facts.append(evidence)
        return True

    def reply_form_question(self, ref: AcpFormQuestionRef, result: dict[str, Any], *, reason: str | None = None) -> None:
        request = self._form_request(ref)
        plan = request._reply_plan if request is not None else None
        evidence = plan.evidence if plan is not None else next((fact for fact in self._native_reply_facts
            if fact.question_id == ref.question_id and fact.connection_generation == ref.connection_generation), None)
        if evidence is None:
            return
        evidence.local_choice = result["action"]
        evidence.reason = evidence.reason or reason
        if request is not None and not request._reply_offered and self._native_request_pending(request):
            self.queue_native_reply(request, self._driver.encode_form_reply(request, result), terminal=True)

    def cancel_native_responses(self, session_id: str, *, method: str | None = None,
                                reason: str = "native_cancelled",
                                form_target: tuple[Literal["request", "tool"], str | int] | None = None) -> None:
        self.cancel_pending_native_responses((request for request in self.pending_native_responses(session_id)
            if (method is None or request.fingerprint == method) and (form_target is None or (
                request._reply_plan is not None and request._reply_plan.form_target == form_target))), reason=reason)

    def cancel_native_response(self, connection: HostConnection, request_id: str | int, *, method: str) -> None:
        request = self._native_requests.get(request_id)
        if request is not None and request.connection is connection and request.fingerprint == method:
            self.cancel_pending_native_responses((request,))

    def pending_native_responses(self, session_id: str) -> tuple[NativeRequest, ...]:
        return tuple(request for request in self._native_requests.values()
                     if request.origin == session_id and self._native_request_pending(request))

    def cancel_pending_native_responses(self, requests: Iterable[NativeRequest], *, reason: str = "native_cancelled") -> None:
        changed = False
        for request in requests:
            if self._native_request_pending(request) and not request._work_cancelled:
                request._work_cancelled = True
                changed = True
                if (plan := request._reply_plan) is not None and plan.evidence.question_id is not None:
                    plan.evidence.reason = reason
                    if not request._reply_offered:
                        self.queue_native_reply(request, plan.cancelled, terminal=True)
        if changed:
            self.questions_changed()

    def native_reply_facts(self) -> list[dict[str, Any]]:
        return [{key: value for key, value in asdict(fact).items()
                 if value is not None or key not in {"question_id", "reason"}} for fact in self._native_reply_facts]

    def queue_native_reply(self, request: NativeRequest, data: bytes | NativeReply, *, terminal: bool) -> bool:
        if request._reply_offered or not self._native_request_pending(request) or self._lease_closed and not terminal:
            return False
        # The original registered request owns one disposition even if the
        # clock expires before a task can be admitted or a write can begin.
        request._reply_offered = True

        def incomplete() -> bool:
            return request.may_have_written or not request._resolved and (terminal or not self._lease_closed)

        async def send() -> None:
            async with self._write_lock:
                if self._native_reply_open(request, terminal=terminal):
                    if isinstance(data, NativeReply):
                        plan = request._reply_plan
                        assert plan is not None
                        selected = plan.cancelled if self._lease_closed or request._work_cancelled else data
                        frame, action, evidence = selected.frame, selected.action, plan.evidence
                    else:
                        frame, action, evidence = data, None, None

                    def claim() -> None:
                        self._claim_reply(request)
                        if evidence is not None:
                            evidence.protocol_action = action
                            evidence.delivery = "may_have_written"

                    await self._write_control_frame(frame, claim=claim)
                    if evidence is not None:
                        evidence.delivery = "drained"
                elif not request.may_have_written and incomplete():
                    self._report_failed_reply(request, "A required native reply lost its original write scope")

        queued = self._control_reply(request, send, incomplete=incomplete)
        if not queued:
            request._reply_plan = None
        return queued

    def _report_failed_reply(self, request: NativeRequest, detail: str) -> None:
        # A reply may outlive the observation that requested it. Keep its write
        # evidence, but only interrupt that same observation while it is live.
        if (abort := request.abort_observation) is not None:
            if abort is self._driver.abort_stdout_observation:
                abort()
            return
        # The Owner aggregates counts across attempts even after its location
        # samples fill. Count each write disposition before sampling details.
        kind = ("native_response_failed_may_have_written" if request.may_have_written
                else "native_response_failed_not_written")
        self.protocol_issues[kind] = self.protocol_issues.get(kind, 0) + 1
        context = {"reply_may_have_written": request.may_have_written}
        if self._stream_failure is None:
            self.fail_stream("native_response_failed", detail, context=context)
        else:
            self.note_protocol_issue("native_response_failed", detail, context=context)

    def _control_reply(
        self, request: NativeRequest, operation: Callable[[], Awaitable[None]], *, incomplete: Callable[[], bool],
    ) -> bool:
        def record_if_incomplete(detail: str) -> None:
            if incomplete():
                self._report_failed_reply(request, detail)

        if self._lease_closed and not self._retirement_control_open():
            record_if_incomplete("A required native reply missed its admission deadline")
            return False
        if len(self._question_replies) >= 64:
            # Both callers check eligibility before handing off the reply.
            # The overflow closes admission, but the eligible reply was already refused.
            self.fail_stream("native_control_overflow", "Native response handoff exceeded capacity")
            self._report_failed_reply(request, "A required native reply exceeded the response handoff capacity")
            return False
        deadline = asyncio.get_running_loop().time() + self._driver.reply_timeout
        request._reply_deadline = deadline

        async def send() -> None:
            try:
                async with asyncio.timeout_at(deadline):
                    await operation()
            except Exception as error:
                if not isinstance(error, TimeoutError) or incomplete():
                    logger.warning("Native response failed run=%s\n%s", self.run_lease_id, self.format_exception(error))
                    self._report_failed_reply(request, self.exception_message(error))
        task = asyncio.create_task(send(), name="native-control-response")
        self._question_replies[task] = record_if_incomplete

        def replied(finished: asyncio.Task[None]) -> None:
            request._reply_plan = None
            self._question_replies.pop(finished, None)
            if self._completion_read is not None:
                self.questions_changed()

        task.add_done_callback(replied)
        return True

    async def _finish_control_replies(self) -> None:
        pending = {task: record for task, record in self._question_replies.items() if not task.done()}
        if not pending:
            return
        for task, record in pending.items():
            record("A required native reply did not complete before retirement")
            task.cancel()
        _, stalled = await asyncio.wait(pending, timeout=_REPLY_GRACE)
        if stalled:
            raise TimeoutError("Native control replies did not retire")

    def retire(self, reason: str | None = None) -> None:
        """Freeze admission and start the existing owned retirement immediately."""
        if reason is not None and self.native_end_reason == "process_ended":
            self.native_end_reason = reason
        self._begin_retirement()

    @property
    def _steering_available(self) -> bool:
        return not self._lease_closed and self._mcp_resume_notice is None and self.tools_current

    @property
    def can_steer(self) -> bool:
        return self._steering_available and self._driver.can_steer

    @property
    def steering_block(self) -> SteeringBlock | None:
        if self._mcp_resume_notice is not None:
            return "restricted"
        if not self.tools_current:
            self.record_steering_failure("authority_revoked")
            return "configuration_changed"
        return self._driver.steering_block

    @property
    def steering_qualification(self) -> str:
        return self._sealed_steering_qualification or self.steering_block or "eligible"

    def bind_tools(self, tools: ToolGrant) -> None:
        self._tools = tools

    @property
    def tools_current(self) -> bool:
        return self._tools is None or self._tools.can_steer

    @contextmanager
    def steering_check(self, stage: SteeringStage) -> Iterator[None]:
        """Attribute synchronous invalidations from the driver or its watch to the check in progress."""
        previous, self._steering_check = self._steering_check, stage
        try:
            yield
        finally:
            self._steering_check = previous

    def record_steering_failure(self, reason: SteeringReason, stage: SteeringStage | None = None) -> None:
        # Later cleanup and configuration changes must not overwrite the
        # first cause or turn normal retirement into a qualification failure.
        if self._steering_failure is not None or self._sealed_steering_qualification is not None:
            return
        if self._tools is not None and self._tools.steering_loss is not None:
            reason = self._tools.steering_loss
        elif self._mcp_input_gate is not None and self._mcp_input_gate.sealed:
            reason = "authority_revoked"
        stage = stage or self._steering_check
        if stage is None:
            stage = ("assembly" if self._connection is None else
                     "active" if self.input_may_have_run else "negotiation")
        self._steering_failure = stage, reason

    @property
    def steering_reason(self) -> SteeringReason | None:
        return self._steering_failure[1] if self._steering_failure else None

    @property
    def steering_failure_stage(self) -> SteeringStage | None:
        return self._steering_failure[0] if self._steering_failure else None

    def invalidate_steering(self, reason: SteeringReason = "configuration_changed",
                            stage: SteeringStage | None = None) -> None:
        self.record_steering_failure(reason, stage)
        if self._tools is not None:
            self._tools.close_steering(reason)
        self._driver.invalidate_steering()

    def bind_steering_wake(self, wake: Callable[[], None]) -> None:
        self._steering_wake = wake

    def steering_changed(self) -> None:
        if self._steering_wake is not None:
            self._steering_wake()

    @property
    def active_turn(self) -> ActiveTurnRef | None:
        return None if self._lease_closed else self._driver.active_turn

    @property
    def active_input_target(self) -> InputTarget | None:
        if not self._steering_available:
            return None
        return self._driver.active_input_target

    @property
    def managed_return_target(self) -> InputTarget | None:
        # A session-only prompt can start a new turn after the peer has
        # already finished the original, before we read its final response.
        target = self.active_input_target
        return target if target is not None and target.guarantee == "active_turn_checked" else None

    @property
    def observed_root(self) -> ActiveTurnRef | None:
        return self._driver.observed_root

    def mcp_question_cleanup_target(self, identity: dict[str, Any], attempt_id: str) -> QuestionCleanupTarget | None:
        if self._lease_closed:
            return None
        return self._driver.mcp_question_cleanup_target(identity, attempt_id)

    def mcp_question_cleanup_gaps(self, location: dict[str, Any]) -> tuple[QuestionCleanupTarget, ...]:
        return self._driver.mcp_question_cleanup_gaps(location)

    def continue_configuration(self, previous: HarnessRun) -> None:
        self._driver.continue_configuration(previous._driver)

    @property
    def native_terminal_status(self) -> str | None:
        return self._driver.native_terminal_status

    @property
    def native_cancel_observed(self) -> bool:
        return self._driver.native_cancel_observed

    def recorded_acp_opening_response_source(self) -> AcpAnswerSource | None:
        return self._driver.recorded_acp_opening_response_source()

    @property
    def in_flight_work(self) -> str | None:
        return self._driver.in_flight_work

    @property
    def activity_scope(self) -> str | None:
        return self._driver.activity_scope

    @property
    def unconfirmed_calls(self) -> int | None:
        return self._driver.unconfirmed_calls

    def activity_observation(self) -> dict[str, Any]:
        return self._driver.activity_observation()

    @property
    def steering_open(self) -> bool:
        return (not self._lease_closed and self.native_attempt_ended_at is None
                and self.tools_current and self._driver.steering_open)

    @property
    def pending_steer_inputs(self) -> frozenset[str]:
        return self._driver.pending_steer_inputs

    def steer_retention_full(self, reservations: set[str]) -> bool:
        return self._driver.steer_retention_full(reservations)

    async def steer(self, text: str, *, input_id: str | None = None,
                    target: InputTarget | None = None) -> InputDispatch:
        """Deliver to the captured target with the driver's native evidence."""
        session_scoped = self._profile.session_scoped_steering
        if target is None and session_scoped:
            raise SteerNotAccepted("The original session target was not captured")
        # The session driver verifies qualification together with the
        # captured target on entry, before its first persistence await.
        if not self._steering_available or (not session_scoped and not self._driver.can_steer):
            if target is not None or not self.tools_current:
                raise SteerNotAccepted("The original native target closed before writing")
            raise RuntimeError(f"{self._profile.backend} does not support steering")
        return await self._driver.steer(self, text, input_id=input_id, target=target)

    async def prepare_reuse_candidate(self, working_dir: str, credential: HarnessCredential | None) -> None:
        """Assemble inside request preparation. If the held host differs, this
        same Run launches after retirement and the resume-history read."""
        await self._prepare_wiki_route()
        self._reuse_candidate = self._make_context("", working_dir, None, credential)

    def spawn_signature(
        self, working_dir: str, credential: HarnessCredential | None
    ) -> str:
        """Actual spawn identity, or the prospective identity before spawn.

        Everything a `STREAM_JSON` process bakes in at spawn — system prompt,
        model, tool policy, MCP set, memory dir, credential, working dir —
        lives in argv or env and cannot be changed afterwards. A held process
        may therefore only be reused for a turn whose signature matches;
        edit the agent's persona or swap its credential and the next turn
        must respawn, or it would silently run under the old configuration.

        `resume_id` is deliberately absent: a live process already holds the
        conversation, and that's what makes reuse worth having.
        A started process keeps its original hash; a caller's new credential
        cannot change which configuration that process actually captured.
        """
        if self._spawn_identity is not None:
            return self._spawn_identity
        return self._context_signature(self._reuse_candidate or self._make_context("", working_dir, None, credential))

    def matches_configuration(self, config: RunConfig, working_dir: str,
                              credential: HarnessCredential | None) -> bool:
        """Compare the requested assembly with what this process captured."""

        # Human additions revise request instructions through the existing
        # steer contract; they do not replace spawn-time configuration.
        config = replace(config, turn_instructions=self._config.turn_instructions, fork_note=self._config.fork_note)
        # Steering compares the prompt baked into this process. Reuse across
        # turns gets a separately prepared route from the prospective Run.
        if config.wiki_mode != self._config.wiki_mode or (config.wiki_mode and self._wiki_route is None):
            return False
        context = assembly.assemble_turn(self._profile, config, "", working_dir, credential=credential,
                                        wiki_route=self._wiki_route,
                                        run_lease_id=self.run_lease_id, work_id=config.work_id,
                                        transport_only=self._mcp_input_gate is not None, protect_bearer=self._protect)
        return self.spawn_signature(working_dir, credential) == self._context_signature(context, config)

    def _context_signature(self, ctx: TurnContext, config: RunConfig | None = None) -> str:
        """Hash the same assembled inputs the renderer receives. Prompt/resume
        and separately delivered instructions are per request. Minted HTTP
        bearers/leases vary without changing the process configuration.
        """
        config = config or self._config
        parts = {
            "backend": self._profile.backend,
            "transport": config.transport,
            "session_id": config.session_id,
            "user_id": config.user_id,
            "work_id": config.work_id,
            "credential_id": config.credential_id,
            "wiki_scope": "run-bound-wiki" if self.reusable and config.session_id and config.wiki_task_id else config.wiki_task_id,
            "system_prompt": ctx.system_prompt,
            "model": ctx.model,
            "reasoning_effort": ctx.reasoning_effort,
            "service_tier": ctx.service_tier or "default",
            "tool_allow": sorted(ctx.tool_allow or []),
            "tool_deny": sorted(ctx.tool_deny or []),
            "subagents": ctx.subagents,
            "mcp_servers": [{key: value for key, value in asdict(entry).items() if key != "credential"} for entry in ctx.mcp_servers],
            "memory_dir": ctx.memory_dir,
            "working_dir": ctx.working_dir,
            "credential": {key: value for key, value in asdict(ctx.credential).items()
                           if key != "use"} if ctx.credential else None,
        }
        return hashlib.sha256(evidence_bytes(json.dumps(parts, sort_keys=True, ensure_ascii=False))).hexdigest()

    def is_alive(self) -> bool:
        """Whether the original subprocess is still running."""
        return self._process is not None and self._process.returncode is None

    @property
    def reusable(self) -> bool:
        """Whether the adapter supports another request on the same host."""
        return self._profile.reusable

    @property
    def held_work(self) -> tuple[str, str, object] | None:
        work = self._driver.held_work
        if (work is None or self._lease_closed or self._held_connection is None
                or self.connection is not self._held_connection or work[0].connection is not self._held_connection
                or work[0].identity is None or not self.is_alive()):
            return None
        return *work[0].identity, work[1]

    @property
    def can_reuse(self) -> bool:
        connection = self.connection
        return (self.reusable and self._driver.can_reuse_connection and self.tools_current
                and connection is not None and not self._lease_closed and self.is_alive()
                and (not self._driver.requests_process_hold or self._held_connection is connection))

    def prepare_turn_stream(self) -> None:
        """Open this turn's reader before its initial stdin operation waits."""
        if not self.reusable:
            raise RuntimeError(f"{self._profile.backend} cannot reuse a process")
        connection = self.connection
        if connection is None or not self.can_reuse:
            raise RuntimeError("Original CLI connection is unavailable")
        self._sealed_steering_qualification = None
        self._steering_failure = None
        # A fresh queue rather than draining the old one: anything still in it
        # belongs to the turn that just ended, and replaying that into the new
        # turn would duplicate messages.
        self._event_queue = deque()
        self._event_bytes = 0
        self._observation_queue_usage.clear()
        self._history_reserved = (0, 0)
        self._stream_closed = False
        self._closed_observations = None
        self._output_released = False
        self._event_changed.set()
        self.protocol_issues.clear()
        self._provider_terminal = None
        self._provider_terminal_needs_input_proof = False
        self.collection_preceded_terminal = False
        self.protocol_locations.clear()
        self._root_output_cutoff = False
        self._terminal_before_output_overflow = False
        self._max_native_event_bytes = self._peak_output_count = self._peak_output_bytes = 0
        self._driver.begin_turn()
        if self._driver.requests_process_hold and self._tool_identity_tracker is not None:
            from .tool_identity import ToolIdentityTracker
            self._tool_identity_tracker.bound_retained_calls(_RETAINED_TOOL_IDENTITY_LIMIT)
            self._tool_identity_tracker = ToolIdentityTracker()
        self._held_connection = None
        self.native_attempt_ended_at = None
        self.native_output_collected_at = None
        self.input_may_have_run = False
        self._business_input = BusinessInputScope(connection, self._tool_context)

    async def write_turn_input(self, prompt: str) -> None:
        """Write the initial input after the owner has opened its reader."""
        await self.send_input(prompt)

    def bind_wiki_task(self, task_id: str | None) -> None:
        if self.reusable and self._config.session_id:
            from ..wiki.tasks import tasks
            if self._lease_closed:
                raise RuntimeError("A retired process cannot bind Wiki authority")
            tasks.bind_run(self.run_lease_id, task_id, self._config.session_id, self._config.user_id)

    async def stream(self) -> AsyncIterator[HarnessEvent]:
        while True:
            if self._event_queue:
                event, size = self._event_queue.popleft()
                self._charge_event(event, size, delta=-1)
                if event.observation_budget == "history":
                    count, used = self._history_reserved
                    self._history_reserved = count - 1, used - size
                self._event_changed.set()
                for observation in self._driver.stream_events(event):
                    yield observation
            elif self._stream_closed:
                # The bounded closure snapshot follows the original saved prefix.
                for event in self._closed_observations or ():
                    for observation in self._driver.stream_events(event):
                        yield observation
                if self._stream_failure is not None and not self._failure_delivered:
                    self._failure_delivered = True
                    yield self._stream_failure
                # Keep the public terminal last. Internal closure/summary
                # observations still follow all accepted items and their saves.
                if self._provider_terminal is not None:
                    terminal, self._provider_terminal = self._provider_terminal, None
                    if not self._provider_terminal_needs_input_proof:
                        yield terminal
                if self._driver.multiplexed:
                    self._tool_context = None
                    self._tool_identity_tracker = None
                # Parser closure can precede the Owner's consumption by many
                # frames. Only returning from the original ordered handoff
                # releases the finite-prefix collection obligation.
                self._output_released = True
                self._driver.release_output()
                return
            else:
                self._event_changed.clear()
                await self._event_changed.wait()

    def close_admission(self, *, stopped: bool = False) -> None:
        """Revoke new tool/input authority while retaining original proof readers.

        Stop uses this before settlement can await storage; owned cleanup still
        starts at its existing boundary so late native input evidence survives.
        """
        if not self._lease_closed:
            # Capture this original input's collection obligation once. An
            # unstarted spawn or a consumed held stream has no active prefix;
            # parser closure cannot revoke the original consumer's join.
            self._retirement_output = self.captures_retirement_output
            self.admission_closed_at = time.monotonic()
            self._notify_attempt_seal(self.admission_closed_at, "stop" if stopped else "backend")
            self._retirement_control_until = asyncio.get_running_loop().time() + _REPLY_GRACE + _INTERRUPT_GRACE
            self._lease_closed = True
            self._event_changed.set()
            if self._acp_config_observation is not None:
                self._acp_config_observation.close()
            self.steering_changed()
            self._steering_wake = None
            reason = {"user_stop": "parent_stopped", "parent_stop": "parent_stopped",
                      "service_shutdown": "service_shutdown"}.get(self.native_end_reason, "attempt_ended")
            for request in self._native_requests.values():
                plan = request._reply_plan
                if plan is None or plan.evidence.question_id is None or not self._native_request_pending(request):
                    continue
                if not request._work_cancelled:
                    plan.evidence.reason = reason
                if not request._reply_offered:
                    self.queue_native_reply(request, plan.cancelled, terminal=True)
        self._business_input = None
        if self._question_wake is not None:
            self._question_wake()
        if not self.captures_retirement_output:
            self._tool_context = None
        self.invalidate_activity()
        from ..mcp_identity import revoke_run
        revoke_run(self.run_lease_id)
        from ..wiki.tasks import tasks
        tasks.unbind_run(self.run_lease_id)

    def _begin_retirement(self) -> asyncio.Task[None]:
        self.close_admission()
        task = self._retirement._task
        if task is None:
            task = self._retirement._task = asyncio.create_task(self._stop(), name="harness-retirement")
            task.add_done_callback(self._retirement_finished)
            self._retirement_started.set()
        return task

    def _retirement_finished(self, task: asyncio.Task[None]) -> None:
        # The original task has one completion even when several callers
        # await it, or when every waiter has already withdrawn.
        error = None if task.cancelled() else task.exception()
        if error is not None:
            logger.error("Harness retirement failed provider=%s run=%s error_type=%s\n%s",
                         self._profile.backend, self.run_lease_id, type(error).__name__,
                         self.format_exception(error))
        if not self.captures_retirement_output:
            return
        if task.cancelled() or error is not None:
            self.fail_stream("native_retirement_failed",
                             self.exception_message(error) if error is not None else "Native retirement was cancelled")
            # A failed original retirement is an explicit collection cutoff,
            # never proof of exit. Let the Owner take over the failed resource
            # instead of leaving its reader and completion pending forever.
            self._close_stream()
            self.questions_changed()

    @property
    def retirement_observation(self) -> RetirementObservation:
        return self._retirement

    @property
    def retirement_state(self) -> str:
        """Only the original cleanup task proves exit; observing never stops it."""
        return self._retirement.state

    def retired_resume_evidence(self) -> AcpResumeExit | None:
        if self._retirement.state != "proven":
            return None
        gate = self._mcp_input_gate
        return self._driver.resume_exit(
            observations_complete=self.protocol_stream_intact,
            process_exit_code=self._retirement._process_exit_code,
            host_dispatched=gate is not None and gate.input_seen_in_run,
            host_effects_settled=gate is None or gate.effects_settled,
        )

    def recorded_acp_input_group(self, owner_session_id: str, *, recording_complete: bool) -> AcpInputGroup | None:
        return self._driver.recorded_acp_input_group(
            owner_session_id, observations_complete=recording_complete and self.protocol_stream_intact,
        )

    @property
    def closes_observations_without_exit_proof(self) -> bool:
        return self._driver.closes_observations_without_exit_proof

    async def wait_retirement(self) -> None:
        """Cancellation withdraws this observer, leaving retirement owned here."""
        await self._retirement.wait()

    async def stop(self) -> None:
        """Owned retirement includes a late spawn; caller cancellation cannot orphan it."""
        await _await_owned_task(self._begin_retirement())

    async def _stop(self) -> None:
        retired = False
        try:
            try:
                await self._stop_process()
            finally:
                self._input_history_sealed = True
                if self._input_history_scan is not None:
                    with self._retirement_phase("input_history_scan", _NATIVE_COLLECTION_GRACE):
                        await self._join_input_history_scan()
            if self._model_probe_retired is not None:
                await asyncio.shield(self._model_probe_retired)
            # A timed-out filesystem read still owns its thread and any watch
            # descriptor. Its exit task keeps joining after the Owner learns
            # that retirement could not be confirmed within the budget.
            reader = self._acp_reader_exit
            if reader is not None:
                with self._retirement_phase("acp_configuration", _NATIVE_COLLECTION_GRACE) as grace:
                    _, pending = await asyncio.wait({reader}, timeout=grace)
                    if pending:
                        raise RuntimeError("The original ACP configuration reader did not retire")
                    await self._join_acp_reader()
            retired = True
        except (Exception, asyncio.CancelledError) as error:
            if self.closes_observations_without_exit_proof:
                self.fail_stream("native_retirement_failed",
                                 "Native retirement was cancelled" if isinstance(error, asyncio.CancelledError)
                                 else self.exception_message(error))
                self._freeze_retirement_prefix()
                self._retirement_control_until = None
            raise
        finally:
            try:
                if not retired and self.closes_observations_without_exit_proof:
                    with self._retirement_phase("native_input_proof", _NATIVE_COLLECTION_GRACE) as grace:
                        try:
                            async with asyncio.timeout(grace):
                                await self._driver.close_observations(retired=False)
                        except TimeoutError:
                            self.note_protocol_issue("native_input_recording_failed", "Original input proof did not finish at retirement")
                else:
                    await self._driver.close_observations(retired=retired)
            except Exception as error:
                logger.warning("Supplementary observation cleanup failed provider=%s run=%s\n%s",
                               self._profile.backend, self.run_lease_id, self.format_exception(error))
            finally:
                self._observation_clock = None
        self._close_stream(retirement_proven=True)

    @contextmanager
    def _retirement_phase(self, phase: str, grace: float) -> Iterator[float]:
        """Observe the exact timeout used by this owner, without another clock."""
        observed: dict[str, Any] = {"phase": phase, "grace_ms": grace * 1000}
        self._retirement_phases.append(observed)
        clock = asyncio.get_running_loop().time
        began = clock()
        try:
            yield grace
        finally:
            observed["elapsed_ms"] = round((clock() - began) * 1000, 3)

    @contextmanager
    def _retirement_control_phase(self, phase: str, limit: float | None = None) -> Iterator[float]:
        until = self._retirement_control_until
        assert until is not None
        now = asyncio.get_running_loop().time()
        remaining = max(0.0, until - now)
        grace = min(remaining, limit) if limit is not None else remaining
        deadline = now + limit if limit is not None and limit < remaining else until
        with self._retirement_phase(phase, grace):
            yield deadline

    @property
    def retirement_phases(self) -> list[dict[str, Any]]:
        return [dict(phase) for phase in self._retirement_phases]

    @property
    def process_exit_code(self) -> int | None:
        return self._retirement._process_exit_code

    async def _stop_process(self) -> None:
        self._driver.begin_retirement()
        if self._preparation_task is not None:
            preparation = self._preparation_task
            if not preparation.done() and not preparation.cancelling():
                preparation.cancel()
            try:
                await _await_owned_task(preparation)
            except asyncio.CancelledError:
                pass  # the preparation owns and confirms its subprocess cleanup
            except Exception as error:
                logger.debug("Harness controller preparation failed during retirement provider=%s run=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, type(error).__name__,
                             self.format_exception(error))
            self._preparation_task = None
        self._publish_model_defaults = None
        if self._spawn_task is not None:
            try:
                await _await_owned_task(self._spawn_task)
            except Exception as error:
                # A launch can fail during cleanup after publishing a handle.
                logger.error("Harness spawn failed during retirement provider=%s run=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, type(error).__name__,
                             self.format_exception(error))
            self._spawn_task = None
        proc = self._process
        try:
            if proc is None:
                await self.record_installed_input()
                return
            unread = self._stdout_task is None and self._stderr_task is None
            try:
                await self._stop_protocol(unread)
            finally:
                await confirm_group_and_drain(self._stop_group(proc, unread), self._stop_readers(proc))
        finally:
            if self._private_settings is not None:
                self._private_settings.close()

        self._retirement._process_exit_code = proc.returncode
        logger.info("Harness exit provider=%s run=%s elapsed_ms=%s exit_code=%s",
                    self._profile.backend, self.run_lease_id,
                    int((time.monotonic() - self._started_at) * 1000) if self._started_at is not None else None,
                    proc.returncode)

        await self._driver.finish_observations()
        await self.record_installed_input()
        if not self.needs_input_history_proof:
            self._provider_terminal_needs_input_proof = False
        self._process = None
        self._stdout_task = None
        self._stderr_task = None

    async def _stop_protocol(self, unread: bool) -> None:
        try:
            if self._driver.multiplexed and self._question_replies and self._retirement_control_open():
                with self._retirement_control_phase("question_replies", _REPLY_GRACE) as deadline:
                    try:
                        async with asyncio.timeout_at(deadline):
                            await asyncio.wait(tuple(self._question_replies))
                    except TimeoutError:
                        pass
            try:
                if not unread and self._retirement_control_open():
                    with self._retirement_control_phase("protocol_interrupt", _INTERRUPT_GRACE) as deadline:
                        async with asyncio.timeout_at(deadline):
                            await self._driver.interrupt(self)
            except Exception as error:
                logger.debug("Harness protocol interrupt failed: %s", self.format_exception(error))
            if (self._driver.accepts_retirement_requests and self.connection is not None
                    and self._retirement_control_open()):
                await self._collect_retirement_requests()
        finally:
            self._retirement_control_until = None
            self.close_stdin()
            await self._finish_control_replies()
        if not self._driver.multiplexed:
            self._driver.connection_closed()

    async def _stop_group(self, proc: asyncio.subprocess.Process, unread: bool) -> None:
        if unread:
            async with observe_signal_failure(proc.pid):
                killed = signal_process_group(proc, signal.SIGKILL)
            await wait_group_exit(proc.pid, timeout=2.0, after_kill=killed)
            return
        wait_error = None
        if proc.returncode is None:
            try:
                with self._retirement_phase("graceful_exit", 2.0) as grace:
                    await asyncio.wait_for(proc.wait(), timeout=grace)
            except TimeoutError:
                pass
            except Exception as error:
                wait_error = error
        # The leader's wait and pipe EOF cannot prove its redirected children
        # stopped. Keep the captured group until every writer has retired.
        # Like the signals below, the initial probe is one killpg syscall.
        # Never queue it behind executor work before we can stop the group.
        # Polling and procfs inspection stay in the bounded exit waits.
        if group_exists(proc.pid):
            def escalate(sig: signal.Signals) -> bool:
                logger.warning("Harness retirement escalation provider=%s run=%s signal=%s",
                               self._profile.backend, self.run_lease_id, sig.name)
                # The leader can close stdout early, or a child can inherit
                # it. Only after both boundaries is this purely child cleanup.
                observation_pending = proc.returncode is None or self._connection is not None
                sent = signal_process_group(proc, sig)
                if sent and observation_pending:
                    self._driver.retirement_escalated()
                return sent

            async with observe_signal_failure(proc.pid):
                escalate(signal.SIGTERM)
            try:
                with self._retirement_phase("term_exit", 2.0) as grace:
                    await wait_group_exit(proc.pid, timeout=grace)
            except TimeoutError:
                async with observe_signal_failure(proc.pid):
                    killed = escalate(signal.SIGKILL)
                with self._retirement_phase("kill_exit", 2.0) as grace:
                    await wait_group_exit(proc.pid, timeout=grace, after_kill=killed)
        if wait_error is not None:
            raise wait_error

    async def _stop_readers(self, proc: asyncio.subprocess.Process) -> None:
        readers = {task: (name, pipe) for task, name, pipe in (
            (self._stdout_task, "stdout reader", proc.stdout),
            (self._stderr_task, "stderr reader", proc.stderr),
        ) if task is not None}
        # Both decoders may still own the last buffered bytes after leader
        # exit. In particular, stderr flushes its masking overlap only at EOF.
        collecting = {task for task in readers if not task.done()
                      and (task is self._stderr_task or self.captures_retirement_output)}
        try:
            if collecting:
                with self._retirement_phase("native_collection", _NATIVE_COLLECTION_GRACE) as grace:
                    _, unfinished = await asyncio.wait(collecting, timeout=grace)
                if self._stdout_task in unfinished:
                    self.fail_stream("native_collection_incomplete", "Native reader did not record the complete shutdown prefix")
                    if self.closes_observations_without_exit_proof:
                        self._freeze_retirement_prefix()
        finally:
            def observe(task: asyncio.Task[None]) -> None:
                if not task.cancelled() and (error := task.exception()) is not None:
                    logger.error("Harness reader retirement failed provider=%s run=%s reader=%s error_type=%s\n%s",
                                 self._profile.backend, self.run_lease_id, readers[task][0],
                                 type(error).__name__, self.format_exception(error))

            for task in readers:
                task.add_done_callback(observe)
                if not task.done():
                    task.cancel()
            if readers:
                with self._retirement_phase("reader_exit", _NATIVE_COLLECTION_GRACE) as grace:
                    _, pending = await asyncio.wait(readers, timeout=grace)
            else:
                pending = set()
            # A paused transport can keep Process.wait pending after leader
            # exit. Never start a second reader on a pipe still in use.
            with self._retirement_phase("pipe_drain", 2.0) as grace:
                async with asyncio.timeout(grace):
                    if pending:
                        await drain_process_pipes(proc, exclude=tuple(readers[task][1] for task in pending))
                        raise TimeoutError("Failed to retire " + ", ".join(readers[task][0] for task in pending))
                    await drain_process_pipes(proc)

    async def _collect_retirement_requests(self) -> None:
        loop = asyncio.get_running_loop()
        with self._retirement_control_phase("terminal_replies") as deadline:
            try:
                async with asyncio.timeout_at(deadline):
                    if not self._driver.can_seal_retirement_prefix_when_idle and self._stdout_task is not None:
                        await asyncio.shield(self._stdout_task)
                        return
                    while True:
                        pending = {task for task in self._question_replies if not task.done()}
                        if pending:
                            await asyncio.wait(pending)
                            continue
                        if self.connection is None:
                            return
                        cutoff = self._stdout_cutoff = loop.create_future()
                        try:
                            if self._stdout_read_wait is not None:
                                self._stdout_read_wait.reschedule(loop.time())
                            if await cutoff:
                                return
                        finally:
                            self._stdout_cutoff = None
            except TimeoutError:
                pass  # The original resource owner continues with stdin close and process exit.

    async def interrupt(self) -> None:
        """Best-effort cancel of the in-flight turn. stop() does
        stdin-close → SIGTERM → SIGKILL escalation, which is sufficient;
        MCP-server children die with their parent."""
        await self.stop()

    # ------------------------------------------------------------------ helpers

    def record_measurement(self, event: HarnessEvent, *, request_id: str, attempt_id: str,
                           include_attempt_clock: bool = False, origin: ObservationBinding | None = None) -> None:
        """Disposable metadata bypasses necessary-output capacity and activity."""
        try:
            self._record_measurement(event, request_id=request_id, attempt_id=attempt_id,
                                     include_attempt_clock=include_attempt_clock, origin=origin)
        except Exception as error:
            logger.warning("Supplementary measurement unavailable provider=%s run=%s\n%s",
                           self._profile.backend, self.run_lease_id, self.format_exception(error))

    def _record_measurement(self, event: HarnessEvent, *, request_id: str, attempt_id: str,
                            include_attempt_clock: bool, origin: ObservationBinding | None) -> None:
        from .. import monitor
        from ..monitor import Event

        binding = self._config.usage
        if origin is not None:
            if (not isinstance(origin, _ObservationWriter) or origin.connection is not self._connection
                    or origin.identity != (request_id, attempt_id)):
                return
            binding = origin.usage
            include_attempt_clock &= origin.identity == self._tool_context
        detail = dict(event.raw or {})
        kind, completed = detail.pop("kind", None), detail.pop("completed_at", None)
        # The adapter may have a bound increment without a diagnostic, or vice versa.
        if isinstance(kind, str) and kind:
            detail.update(request_id=request_id, attempt_id=attempt_id, work_id=self.work_id,
                          run_lease_id=self.run_lease_id)
            if include_attempt_clock and self._observation_clock is not None:
                detail.update(self._observation_clock(self.admission_closed_at or time.monotonic()))
            monitor.record(Event(kind=kind, ts=completed if isinstance(completed, (int, float)) else time.time(),
                session_id=self._config.session_id, backend=self._profile.backend,
                duration_ms=event.duration_ms, detail=detail))
        if binding is None or (request_id, attempt_id) != (binding.request_id, binding.attempt_id):
            return
        if group := event.result_measurements:
            rows = []
            for item in group.items:
                row = observation(binding, item, completed)
                if row is None:
                    return
                rows.append(row)
            if rows:
                monitor.record(monitor.UsageGroup(group.identity, tuple(rows)))
        elif event.measurement is not None:
            sample = observation(binding, event.measurement, completed)
            if sample is not None:
                monitor.record(sample)

    def bind_observation_clock(self, clock: Callable[[float], dict[str, Any]]) -> None:
        """Read the Owner's existing clocks without creating another deadline."""
        self._observation_clock = clock

    def _charge_event(self, event: HarnessEvent, size: int, *, delta: int) -> None:
        self._event_bytes += delta * size
        if (budget := _event_budget(event)) is not None:
            count, used = self._observation_queue_usage.get(budget, (0, 0))
            self._observation_queue_usage[budget] = count + delta, used + delta * size

    def reserve_history_details(self, events: list[HarnessEvent], *, replaces: HarnessEvent | None) -> bool:
        """Reserve through redaction, delayed settlement and queueing until the consumer reads the record."""
        count, used = self._history_reserved
        if replaces is not None:
            count -= 1
            used -= event_payload_size(replaces)
        for event in events:
            # Original history carries its own call ID. It must not consume
            # a live tool's identity or verify a receipt against this input.
            if self._tool_context is not None:
                request, attempt = self._tool_context
                event.runtime_metadata = RuntimeMetadata(
                    request_id=request, attempt_id=attempt, tool_call_id=event.tool_call_id,
                ).model_dump()
            event.identity_checked = True
            event.observation_budget = "history"
            used += event_payload_size(event)
        count += len(events)
        if count > _WORK_DETAIL_BUFFER_COUNT or used > _WORK_DETAIL_BUFFER_BYTES:
            return False
        self._history_reserved = count, used
        return True

    def _event_fits(self, size: int, *, preview: bool = False, budget: ObservationQueueBudget | None = None) -> bool:
        if budget is not None:
            count, used = self._observation_queue_usage.get(budget, (0, 0))
            if budget == "work_state":
                return count < _WORK_STATE_BUFFER_COUNT and used + size <= _WORK_STATE_BUFFER_BYTES
            if budget == "coverage":
                return count < _COVERAGE_BUFFER_COUNT and size <= _COVERAGE_EVENT_BYTES
            return count < _WORK_DETAIL_BUFFER_COUNT and used + size <= _WORK_DETAIL_BUFFER_BYTES
        count, used = self._shared_queue_usage()
        # Drivers with a strict budget must fit each normalized observation.
        fits_alone = not self._event_queue and not preview and not self._driver.strict_event_budget
        return count < _EVENT_BUFFER_COUNT and (fits_alone or used + size <= _EVENT_BUFFER_BYTES)

    def _shared_queue_usage(self) -> tuple[int, int]:
        return (len(self._event_queue) - sum(count for count, _ in self._observation_queue_usage.values()),
                self._event_bytes - sum(used for _, used in self._observation_queue_usage.values()))

    def _compact_work_states(self, incoming: HarnessEvent) -> None:
        # Keep each anchor and closed observation, and retain the last known
        # outcome and current state in their original order with label patches.
        seen = {_work_state_key(incoming)}
        retained: deque[tuple[HarnessEvent, int]] = deque()
        for event, size in reversed(self._event_queue):
            key = _work_state_key(event)
            if key is not None and key in seen:
                self._charge_event(event, size, delta=-1)
            else:
                seen.add(key)
                retained.appendleft((event, size))
        self._event_queue = retained

    def _fits_native_event(self, event: HarnessEvent, size: int) -> bool:
        if not self._driver.strict_event_budget:
            return True
        self._max_native_event_bytes = max(self._max_native_event_bytes, size)
        budget = _event_budget(event)
        if budget == "coverage":
            return size <= _COVERAGE_EVENT_BYTES
        limit = WORK_STATE_EVENT_BYTES if budget == "work_state" else _EVENT_BUFFER_BYTES
        if size <= limit:
            return True
        if event.type not in _PREVIEW_EVENTS:
            if budget is None and event.type != "result":
                self._root_output_cutoff = True
            position = event.frame_position or self.stdout_frame_position
            self.fail_stream("native_output_overflow", "Necessary native output exceeded the event capacity", context={
                "capacity": "single_event", "event_bytes": size, "limit_bytes": limit,
                "line": position.line, "wire_bytes": position.wire_bytes,
            })
        return False

    def _past_root_output_cutoff(self, event: HarnessEvent) -> bool:
        return self._root_output_cutoff and event.type in _ROOT_TEXT_EVENTS and event.observation_work is None

    def _hold_acp_terminal(self, event: AcpPromptResult) -> bool:
        if self._provider_terminal is not None or not self._fits_native_event(event, event_payload_size(event)):
            return False
        self._provider_terminal = event
        self._provider_terminal_needs_input_proof = True
        return True

    async def emit_event(self, event: HarnessEvent) -> None:
        """Admit an event to the original managed stream, including provider results."""
        # Admission updates the queue and its ledger atomically. Give ready
        # consumers a turn only after that decision, including early returns.
        try:
            await self._admit_event(event)
        finally:
            if self._driver.multiplexed:
                await asyncio.sleep(0)

    async def emit_terminal(self, event: HarnessEvent) -> None:
        """Admit an externally settled multiplexed result and begin owned retirement."""
        if not self._driver.multiplexed or event.type != "result":
            raise ValueError("An asynchronously settled terminal must be a multiplexed result")
        await self._admit_event(event)
        self.retire()

    async def _admit_event(self, event: HarnessEvent) -> None:
        if self._stream_closed or self._past_root_output_cutoff(event):
            return
        if self._closed_observations is not None:
            if isinstance(event, AcpPromptResult) and self.output_overflow_after_matched_terminal:
                self._hold_acp_terminal(event)
            return
        acp_terminal = event if isinstance(event, AcpPromptResult) else None
        # The reader can be cancelled with the dequeued result in hand.
        # Stage it before proof I/O so retirement can still finish the handoff.
        if acp_terminal is not None and not self._hold_acp_terminal(acp_terminal):
            return
        if event.type == "result":
            deadline = self.native_completion_deadline
            recorder = self._input_history_recorder
            try:
                if deadline is None:
                    await self.record_installed_input()
                else:
                    await self.record_installed_input(deadline=deadline)
            except Exception as error:
                if deadline is None:
                    raise
                if recorder is self._input_history_recorder:
                    self._input_history_recorder = None
                if acp_terminal is not None:
                    self._provider_terminal = None
                self.fail_stream("native_collection_incomplete", error)
                return
            if acp_terminal is not None:
                if self._closed_observations is None or not self.needs_input_history_proof:
                    self._provider_terminal_needs_input_proof = False
                return
            if self._stream_closed or self._closed_observations is not None:
                return
        if self._driver.multiplexed and event.type == "result":
            if self._driver.strict_event_budget and not self._fits_native_event(event, event_payload_size(event)):
                return
            if self._provider_terminal is None:
                self._provider_terminal = event
            return
        # Include raw protocol data and normalized fields. This is a payload
        # budget, not an RSS claim; the count cap bounds small-event overhead.
        size = event_payload_size(event)
        if self._driver.multiplexed:
            preview = event.type in _PREVIEW_EVENTS
            budget = _event_budget(event)
            if not self._fits_native_event(event, size):
                return
            shared = shared_opening_bytes(self._event_queue[-1][0], event) if self._event_queue else 0
            if not self._event_fits(size - shared, preview=preview, budget=budget):
                if preview or budget == "coverage":
                    return
                if budget == "work_state":
                    self._compact_work_states(event)
                else:
                    # Reclaim only disposable previews from this allowance.
                    retained: deque[tuple[HarnessEvent, int]] = deque()
                    for queued, charged in self._event_queue:
                        if queued.type in _PREVIEW_EVENTS and _event_budget(queued) == budget:
                            self._charge_event(queued, charged, delta=-1)
                        else:
                            retained.append((queued, charged))
                    self._event_queue = retained
                if not self._event_fits(size - shared, budget=budget):
                    if budget is None:
                        if self._driver.strict_event_budget:
                            self._root_output_cutoff = True
                        count, used = self._shared_queue_usage()
                        count_limit, byte_limit = _EVENT_BUFFER_COUNT, _EVENT_BUFFER_BYTES
                    else:
                        count, used = self._observation_queue_usage.get(budget, (0, 0))
                        count_limit, byte_limit = (
                            (_WORK_STATE_BUFFER_COUNT, _WORK_STATE_BUFFER_BYTES) if budget == "work_state"
                            else (_WORK_DETAIL_BUFFER_COUNT, _WORK_DETAIL_BUFFER_BYTES)
                        )
                    position = event.frame_position or self.stdout_frame_position
                    self.fail_stream("native_output_overflow", "Necessary native output exceeded the bounded handoff capacity", context={
                        "capacity": "queue_count" if count >= count_limit else "queue_bytes",
                        "event_bytes": size, "queue_count": count, "queue_bytes": used,
                        "limit_count": count_limit, "limit_bytes": byte_limit,
                        "line": position.line, "wire_bytes": position.wire_bytes,
                        **({"observation_budget": budget} if budget is not None else {}),
                    })
                    return
            if shared:
                # Keep the charge on the patch until it too leaves the queue.
                opening, charged = self._event_queue[-1]
                self._event_queue[-1] = opening, charged - shared
                self._event_bytes -= shared
        else:
            while not self._stream_closed and not self._event_fits(size):
                # Claude's consumer may have withdrawn. Preserve the queued
                # prefix and never wait for space, including the EOF suffix.
                if self._lease_closed:
                    return
                self._event_changed.clear()
                await self._event_changed.wait()
                if self._lease_closed:
                    return
        if self._stream_closed:
            return
        self._event_queue.append((event, size))
        self._charge_event(event, size, delta=1)
        if self._driver.strict_event_budget and _event_budget(event) is None:
            count, used = self._shared_queue_usage()
            self._peak_output_count = max(self._peak_output_count, count)
            self._peak_output_bytes = max(self._peak_output_bytes, used)
        self._event_changed.set()

    def fail_stream(self, code: str, detail: str | BaseException, *, context: dict[str, Any] | None = None) -> None:
        """One reliable failure slot outside the bounded accepted prefix.

        A saturated queue cannot carry its own failure notification. Consumers
        read its accepted prefix first, then this failure after reader closure.
        """
        if isinstance(detail, BaseException):
            logger.warning("Harness stream failed run=%s code=%s\n%s", self.run_lease_id, code, self.format_exception(detail))
            detail = self.exception_message(detail)
        # A protocol refusal inside the reader belongs to its active observation,
        # including refusals reported by a nested control registry. Unwind the
        # frame just like a parser exception, before recording a business error.
        if (self._driver.abort_stdout_observation is not None and self._stdout_task is asyncio.current_task()
                and code in {"native_protocol_failed", "native_control_overflow"}):
            raise RuntimeError(detail)
        if self._stream_failure is None:
            # Preserve the existing business decision while recording when the
            # matching RPC was received, even if Owner has yet to settle it.
            self.collection_preceded_terminal = self.native_terminal_status is None
            self._terminal_before_collection_error = self._driver.native_terminal_received
            self._stream_failure = HarnessEvent(type="collection_error", is_error=True, error_code=code, content=detail)
            if code != "native_output_overflow":
                self.note_protocol_issue(code, detail, context=context)
        if code == "native_output_overflow" and code not in self.protocol_issues:
            request_id, attempt_id = self._tool_context or (None, None)
            self._terminal_before_output_overflow = self._driver.native_terminal_received
            self.note_protocol_issue(code, detail, context={
                "wire_bytes": self._stdout_frame_bytes,
                "max_event_bytes": self._max_native_event_bytes,
                "peak_queue_count": self._peak_output_count, "peak_queue_bytes": self._peak_output_bytes,
                "native_terminal_before_overflow": self._terminal_before_output_overflow,
                "native_terminal_before_first_error": self._terminal_before_collection_error,
                "first_collection_error": self._stream_failure.error_code,
                "request_id": request_id, "attempt_id": attempt_id,
                **self._driver.output_capacity_observation(), **(context or {}),
            })
        self.retire(reason="parent_error")

    def _freeze_retirement_prefix(self) -> None:
        if self._closed_observations is not None:
            return
        pending = self._pending_driver_batch
        accepted: list[HarnessEvent] = []
        if pending is not None:
            # Bound observations keep their own writer. Results still require
            # their original input recording boundary.
            accepted.extend(event for event, binding in pending
                            if binding is None and event.type not in _PREVIEW_EVENTS and event.type != "result"
                            and not self._past_root_output_cutoff(event)
                            and self._fits_native_event(event, event_payload_size(event)))
            if self.output_overflow_after_matched_terminal:
                for event, binding in pending:
                    if binding is None and isinstance(event, AcpPromptResult):
                        self._hold_acp_terminal(event)
            pending.clear()
        suffix = ParseOutput(self._driver.flush_retirement_output())
        aliases = self._normalize_driver_events(suffix, self._tool_context)
        accepted.extend(event for index, event in enumerate(suffix.events)
                        if index not in aliases and event.type not in _PREVIEW_EVENTS
                        and not self._past_root_output_cutoff(event)
                        and self._fits_native_event(event, event_payload_size(event)))
        self._closed_observations = (*accepted, *self._driver.retirement_events(
            self.native_end_reason, reconcile=self._stream_failure is not None,
        ))

    def _close_stream(self, *, retirement_proven: bool = False) -> None:
        """Seal the original ordered handoff after cleanup, or hand over a failed exit."""
        if self._stream_closed:
            return
        if not self._driver.multiplexed or retirement_proven or self.closes_observations_without_exit_proof:
            self._freeze_retirement_prefix()
        self._stream_closed = True
        if self._driver.multiplexed:
            self._retirement_control_until = None
        from ..wiki.tasks import tasks
        tasks.unbind_run(self.run_lease_id)
        self._event_changed.set()

    @property
    def stderr_text(self) -> str:
        return self._stderr_tail.rstrip("\r\n")

    @property
    def collection_error(self) -> HarnessEvent | None:
        """The reliable recording diagnostic, separate from provider failure."""
        return self._stream_failure

    @property
    def output_overflow_after_matched_terminal(self) -> bool:
        return self._terminal_before_output_overflow

    @property
    def stdout_frame_position(self) -> NativeFramePosition:
        return NativeFramePosition(line=self._stdout_line_number, wire_bytes=self._stdout_frame_bytes)

    # ------------------------------------------------------------------ readers

    def set_idle_handler(
        self, handler: Callable[[HarnessEvent], Awaitable[None]] | None
    ) -> None:
        """Where events go when no turn is in flight.

        A held process keeps working after a turn ends — an async sub-agent
        is still running, and the CLI wakes the agent to report it when it
        lands. Those events belong to the session, not to the turn that
        happened to be open, so the session manager takes them here.
        """
        self._idle_handler = handler

    def set_observation_handler(
        self, handler: Callable[[HarnessEvent], None], *, connection_handler: Callable[[HarnessEvent], None],
    ) -> None:
        self._observation_handler = handler
        if self._connection_observation_handler is None:
            self._connection_observation_handler = connection_handler

    def bind_tool_context(self, request_id: str, attempt_id: str, *, usage: UsageBinding | None = None) -> None:
        self._ensure_tool_identity_tracker()
        self._tool_context = (request_id, attempt_id)
        # A retained host takes the new attempt without changing earlier observation writers.
        self._config = replace(self._config, usage=usage)

    def _ensure_tool_identity_tracker(self) -> None:
        from .tool_identity import ToolIdentityTracker
        if self._tool_identity_tracker is None:
            verify = self._take_mcp_input_receipt if self._driver.mcp_input_binding is not None else None
            self._tool_identity_tracker = ToolIdentityTracker(verify_receipt=verify)

    def bind_activity(
        self, callback: Callable[[float | None], None], *, on_end: Callable[[AttemptSeal], None] | None = None,
    ) -> int:
        """Attach one attempt clock; no display, database or network awaits."""
        self._activity_generation += 1
        self._activity_callback = callback
        self._admission_close_callback = on_end
        return self._activity_generation

    def _notify_attempt_seal(self, at: float, source: Literal["backend", "disconnect", "stop"]) -> None:
        self._sealed_steering_qualification = self.steering_qualification
        callback = self._admission_close_callback
        self._admission_close_callback = None
        if callback is not None:
            callback(AttemptSeal(at, source))

    def unbind_activity(self, token: int) -> None:
        if token == self._activity_generation:
            self.invalidate_activity()

    def invalidate_activity(self) -> None:
        """Revoke liveness synchronously, before cancellation can await cleanup."""
        self._activity_generation += 1
        self._activity_callback = None
        # The original clock still needs its single close notification when
        # a deferred retirement seals the backend after activity is revoked.

    def _activity(self) -> None:
        if self._lease_closed or self._stream_closed:
            return
        callback = self._activity_callback
        if callback is not None:
            callback(None)

    async def _handle_line(self, line: str) -> None:
        self._stdout_line_number += 1
        obj = parse_json_line(line, strict=self._driver.strict_json,
                              recover_overflow=self._driver.recover_json_number_overflow)
        if obj is None:
            if self._driver.abort_stdout_observation is not None:
                raise ValueError("Unreadable JSONL observation frame")
            # Known diagnostic prefixes carry no protocol record. Unknown
            # JSON objects remain legal extensions; malformed records do not.
            if not self._driver.strict_json and re.match(r"^(?:DEBUG|INFO|WARN(?:ING)?|ERROR)(?::|\s)", line):
                logger.debug("Harness CLI stdout diagnostic provider=%s run=%s line=%s: %s",
                             self._profile.backend, self.run_lease_id, self._stdout_line_number,
                             diagnostic_text(line, secrets=self._diagnostic_secrets))
            else:
                self.note_protocol_issue("invalid_json", line)
                if self._driver.multiplexed:
                    self.fail_stream("native_protocol_failed", "Native stdout contained an unreadable protocol record")
            return
        wire_bytes = 0
        if self._driver.strict_event_budget:
            wire_bytes = len(line) if line.isascii() else len(evidence_bytes(line))
        await self.deliver_driver_output(
            lambda: () if self._driver.multiplexed and (
                self._stream_closed or self._closed_observations is not None
            ) else self._driver.receive_frame_batches(self, obj, raw=line),
            wire_bytes=wire_bytes,
        )

    async def deliver_driver_output(self, produce: Callable[[], ParseOutput | Iterable[ParseOutput]], *,
                                    wire_bytes: int = 0) -> None:
        """Serialize parser output and a writer's deferred terminal on one stream."""
        async with self._driver_output_lock:
            # A terminal can revoke the lease while releasing an accepted prefix.
            # Capture its original context before letting the driver settle it.
            context = self._tool_context
            self._stdout_frame_bytes = wire_bytes
            try:
                produced = produce()
                batches = (produced,) if isinstance(produced, ParseOutput) else produced
                for batch in batches:
                    await self._deliver_output(batch, context)
                    if self._root_output_cutoff or self._stream_closed or self._closed_observations is not None:
                        break
            finally:
                self._stdout_frame_bytes = 0

    async def _deliver_output(self, out: ParseOutput, context: tuple[str, str] | None) -> None:
        request_id, attempt_id = context or (None, None)
        for level, message in out.diagnostics:
            logger.log(level, "Harness parser diagnostic provider=%s run=%s request=%s attempt=%s: %s",
                       self._profile.backend, self.run_lease_id, request_id, attempt_id,
                       diagnostic_text(message, secrets=self._diagnostic_secrets))
        if out.activity is True or (out.activity is None and len(out.events) > len(out.observations)):
            self._activity()
        if out.end_of_stream and not self._driver.multiplexed:
            self._business_input = None
            self.steering_changed()
        aliases = self._normalize_driver_events(out, context)
        if out.end_of_stream and not self._driver.multiplexed:
            self._tool_context = None
            self.invalidate_activity()
        batch = deque((event, out.observations.get(index)) for index, event in enumerate(out.events)
                      if index not in aliases and (index not in out.observations or out.observations[index] is not None))
        if self._driver.multiplexed:
            self._pending_driver_batch = batch
        try:
            while batch:
                event, observation = batch.popleft()
                if observation is not None:
                    await self._deliver_bound_observation(observation, event)
                elif (self._lease_closed and event.type == "subagent" and not self._driver.multiplexed
                      and not self.captures_retirement_output):
                    continue
                elif self._stream_closed and self._idle_handler is not None and not self._driver.multiplexed:
                    await self._notify_idle_event(event)
                elif event.type == "result" and self._driver.retire_on_result:
                    await self.emit_terminal(event)
                else:
                    await self.emit_event(event)
        finally:
            self._pending_driver_batch = None
        if out.end_of_stream and not self._driver.multiplexed:
            if self.native_attempt_ended_at is not None and self.native_output_collected_at is None:
                self.native_output_collected_at = time.monotonic()
            self._close_stream()

    def _normalize_driver_events(self, out: ParseOutput, context: tuple[str, str] | None) -> set[int]:
        aliases = set()
        if self._tool_identity_tracker is None and any(event.child_tool is not None for event in out.events):
            self._ensure_tool_identity_tracker()
        if self._tool_identity_tracker is not None:
            for index, event in enumerate(out.events):
                if index in out.observations:
                    continue
                if context is not None:
                    if not self._tool_identity_tracker.normalize(event, *context):
                        aliases.add(index)
                elif not self._tool_identity_tracker.normalize_idle(event):
                    aliases.add(index)
        return aliases

    async def _notify_idle_event(self, event: HarnessEvent) -> None:
        if self._idle_handler is not None:
            try:
                await self._idle_handler(event)
            except Exception as error:
                logger.error("Harness idle event handler failed provider=%s run=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, type(error).__name__,
                             self.format_exception(error))

    async def _deliver_bound_observation(self, binding: ObservationBinding | HostConnection, event: HarnessEvent) -> None:
        if isinstance(binding, HostConnection):
            if binding is self._connection:
                if self._connection_observation_handler is None:
                    await self._notify_idle_event(event)
                else:
                    self._connection_observation_handler(event)
            return
        if not isinstance(binding, _ObservationWriter) or binding.connection is not self._connection or event.type in _PREVIEW_EVENTS:
            return
        if binding.tools is not None and binding.identity is not None:
            if not binding.tools.normalize(event, *binding.identity):
                return
            binding.tools.bound_retained_calls(_RETAINED_TOOL_IDENTITY_LIMIT)
        if binding.offer is None:
            await self._notify_idle_event(event)  # Direct Harness use keeps the raw observation contract.
        elif event.type != "result" and binding.identity is not None:
            request_id, attempt_id = binding.identity
            if event.runtime_metadata is None:
                event.runtime_metadata = RuntimeMetadata(request_id=request_id, attempt_id=attempt_id).model_dump()
            binding.offer(event)

    def note_protocol_issue(self, kind: str, line: str = "", *, error: Exception | None = None,
                             context: dict[str, Any] | None = None) -> None:
        context = context or {}
        line_number = context.get("line", self._stdout_line_number)
        self.protocol_issues[kind] = self.protocol_issues.get(kind, 0) + 1
        if kind == "native_output_overflow" and len(self.protocol_locations) == 8:
            self.protocol_locations.pop()
        if len(self.protocol_locations) < 8:
            self.protocol_locations.append({"kind": kind, "line": line_number,
                                            "characters": len(line),
                                            "sha256": hashlib.sha256(evidence_bytes(line)).hexdigest(), **context})
        request_id, attempt_id = self._tool_context or (None, None)
        logger.warning("Harness protocol issue provider=%s run=%s request=%s attempt=%s kind=%s line=%s characters=%s error_type=%s content=%s%s",
                       self._profile.backend, self.run_lease_id, request_id, attempt_id,
                       kind, line_number, len(line), type(error).__name__ if error else None,
                       "" if self._driver.strict_json or self._driver.private_protocol_diagnostics
                       else diagnostic_text(line, secrets=self._diagnostic_secrets),
                       "\n" + self.format_exception(error) if error else "")

    async def _read_stdout_line(self, stdout: asyncio.StreamReader) -> bytes:
        if not self._driver.accepts_retirement_requests:
            return await stdout.readline()
        while True:
            cutoff = self._stdout_cutoff
            if cutoff is not None and not cutoff.done():
                if any(not task.done() for task in self._question_replies):
                    cutoff.set_result(False)
                else:
                    # A readline that needs more bytes suspends during eager
                    # start. Seal here, before another transport callback can
                    # buffer data. A buffered line is still the reader's work.
                    read = asyncio.Task(stdout.readline(), loop=asyncio.get_running_loop(), eager_start=True)
                    if read.done():
                        return read.result()
                    self._retirement_control_until = None
                    cutoff.set_result(True)
                    return await read
            # Retirement can wake an idle reader for a fresh check. The
            # interrupted readline has consumed no line and can be retried.
            wait = self._stdout_read_wait = asyncio.timeout(None)
            try:
                async with wait:
                    if self.has_completion_owner and not self._lease_closed and self._driver.completion_candidate:
                        # Buffered complete frames still belong to the original read prefix.
                        read = asyncio.Task(stdout.readline(), loop=asyncio.get_running_loop(), eager_start=True)
                        if not read.done():
                            self._completion_read = read
                            self._driver.end_candidate_questions(self)
                            self.questions_changed()
                        try:
                            return await read
                        except asyncio.CancelledError:
                            if wait.expired() and read.done() and not read.cancelled():
                                return read.result()
                            raise
                    return await stdout.readline()
            except TimeoutError:
                if not wait.expired():
                    raise
            finally:
                self._stdout_read_wait = None
                self._completion_read = None

    async def _read_stdout(self) -> None:
        assert self._process and self._process.stdout
        stdout = self._process.stdout
        clean_eof = False
        try:
            while True:
                raw = await self._read_stdout_line(stdout)
                if not raw:
                    clean_eof = True
                    break
                charge = self._driver.charge_stdout_frame
                if charge is not None:
                    charge(len(raw))
                if self._driver.strict_json and not raw.endswith(b"\n"):
                    self.fail_stream("native_protocol_failed", "Native stdout ended with an incomplete JSONL frame")
                    break
                line = raw.decode(errors="strict" if self._driver.strict_json else "replace").rstrip("\r\n")
                if not line and self._driver.abort_stdout_observation is None:
                    continue
                try:
                    await self._handle_line(line)
                except Exception as error:
                    if self._driver.abort_stdout_observation is not None:
                        raise
                    self.note_protocol_issue("parser_exception", line, error=error)
                    if self._driver.multiplexed:
                        self.fail_stream("native_protocol_failed", self.exception_message(error))
                # Yield between buffered frames, never between an observation
                # error and its abort while the owner can still change.
                if self._driver.multiplexed:
                    await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            abort = self._driver.abort_stdout_observation
            if abort is not None:
                # Wake the failed observation before EOF revokes the lease. Its
                # owner decides whether the matched result requires this proof.
                abort()
                await self._driver.finish_observations()
            else:
                self.note_protocol_issue("stdout_interrupted", error=error)
                if self._driver.multiplexed:
                    self.fail_stream("native_collection_incomplete", self.exception_message(error))
        finally:
            self._connection = None
            self.steering_changed()
            self._business_input = None
            # The reader has revoked the original connection. Its final
            # observations and process retirement can finish much later.
            self._notify_attempt_seal(time.monotonic(), "disconnect")
            # A delayed response can already be waiting for the output lock.
            if self._mcp_input_gate is not None:
                self._mcp_input_gate.seal()
            self._native_requests.clear()
            self._native_request_id_bytes = 0
            if self._stdout_cutoff is not None and not self._stdout_cutoff.done():
                self._stdout_cutoff.set_result(False)

            def closed() -> ParseOutput:
                out = self._driver.connection_eof(
                    self, clean=clean_eof and self._stream_failure is None,
                )
                if self._driver.multiplexed:
                    self.close_admission()
                return out

            # The final parser suffix joins the same ordered stream.
            try:
                await self.deliver_driver_output(closed)
            except Exception as error:
                self.fail_stream("native_collection_incomplete", error)
            if self._driver.multiplexed:
                # The bounded reader finishes collecting frames at EOF.
                # Retirement joins the proof tasks separately before closing the stream.
                self.retire()
            else:
                try:
                    await self._driver.finish_observations()
                    await self.record_installed_input()
                except Exception as error:
                    self.fail_stream("native_collection_incomplete", error)
                if not self._stream_closed:
                    self._tool_context = None
                    self.invalidate_activity()
                    self._close_stream()

    async def _read_stderr(self) -> None:
        assert self._process and self._process.stderr
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        masking = DiagnosticStream(self._diagnostic_secrets)
        self._stderr_masking = masking

        def retain(text: str, *, final: bool = False) -> None:
            for chunk in masking.feed(text, final=final):
                self._stderr_tail = (self._stderr_tail + chunk)[-16384:]
                logger.info("Harness CLI stderr provider=%s run=%s: %s",
                            self._profile.backend, self.run_lease_id, chunk)

        try:
            while raw := await self._process.stderr.read(8192):
                if self._driver.private_protocol_diagnostics:
                    # A load may replay secrets from another connection,
                    # including in provider error diagnostics.
                    continue
                retain(decoder.decode(raw))
            if not self._driver.private_protocol_diagnostics:
                retain(decoder.decode(b"", final=True), final=True)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error("Harness stderr reader failed provider=%s run=%s error_type=%s\n%s",
                         self._profile.backend, self.run_lease_id, type(error).__name__,
                         self.format_exception(error))
        finally:
            self._stderr_masking = None
