"""`HarnessRun` — the single subprocess + JSONL streaming engine.

One concrete class for both harnesses (no per-framework subclasses). It
owns the subprocess lifecycle, stdout/stderr readers, the normalized
event queue, and graceful shutdown — exactly the machinery that used to
live in `SubprocessJsonlBackend`. The two things that differ per harness
come from the `RuntimeProfile` it's constructed with: how to build argv
(`profile.build_turn_argv`) and how to normalize a stdout line
(`profile.new_event_parser()`), plus whether to close stdin after spawn.
"""

from __future__ import annotations

import asyncio
import codecs
import glob
import hashlib
import json
import logging
import math
import os
import re
import shutil
import signal
import time
import uuid as uuid_module
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol

from ..aio import await_owned_task as _await_owned_task
from ..aio import complete_cleanup
from ..config import settings
from ..diagnostics import DiagnosticStream, diagnostic_text, exception_diagnostic
from ..mcp_identity import AcpMcpInput
from ..models import ToolReceipt
from ..process_groups import drain_process_pipes, group_exists, wait_group_exit
from ..session_operations import CompactResult
from ..submission_models import NativeInputEvidence
from . import assembly
from .driver import ActiveTurnRef, InputDispatch, InputTarget, SteerNotAccepted
from .events import (
    EVENT_BUFFER_BYTES as _EVENT_BUFFER_BYTES,
)
from .events import (
    EVENT_BUFFER_COUNT as _EVENT_BUFFER_COUNT,
)
from .events import (
    HarnessCredential,
    HarnessDeadlineExceeded,
    HarnessEvent,
    HarnessPreparationError,
    NativeQuestionRef,
    event_payload_size,
)
from .launch_limits import validate_launch
from .model_settings import ModelAdmission, NativeModelDefaults
from .private_settings import PrivateSettings
from .profile import ActivityObserver, ParseOutput, RuntimeProfile, TurnContext

logger = logging.getLogger(__name__)

# Per-line buffer cap for the asyncio StreamReader wrapping the CLI's
# stdout. asyncio's 64 KiB default is easily exceeded by a single
# stream-json event (e.g. a tool_result carrying a big Read output);
# overrun raises LimitOverrunError and crashes the reader. 4 MiB lets
# anything short of pathological emit cleanly; pipe backpressure keeps
# memory bounded.
_STDOUT_LINE_LIMIT_BYTES = 4 * 1024 * 1024


class NativeInputRecorder(Protocol):
    async def __call__(self, evidence: NativeInputEvidence, *, only_if_reserved: bool = False) -> None: ...


def _fallback_path_dirs() -> list[str]:
    """Per-user install dirs a systemd-style service PATH typically strips:
    ~/.local/bin, npm-global, Homebrew, and every nvm node version's bin."""
    home = os.path.expanduser("~")
    extras = [
        os.path.join(home, ".local/bin"),
        os.path.join(home, ".npm-global/bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
    ]
    extras += sorted(glob.glob(os.path.join(home, ".nvm/versions/node/*/bin")))
    return extras


def _which_with_fallback(binary: str) -> str | None:
    """shutil.which, then retry against PATH + common per-user install dirs.

    systemd's default PATH excludes ~/.local/bin and node/npm global bins,
    so a CLI installed for the invoking user is invisible to the service
    unless we add those dirs ourselves."""
    found = shutil.which(binary)
    if found is not None:
        return found
    extra_path = os.pathsep.join(_fallback_path_dirs())
    full_path = os.pathsep.join(p for p in (os.environ.get("PATH", ""), extra_path) if p)
    return shutil.which(binary, path=full_path)


def augmented_path(base: str | None = None, extra_dir: str | None = None) -> str:
    """A PATH that includes the per-user install dirs (and optionally the
    resolved CLI's own dir) ahead of the base PATH. Critical for node-based
    CLIs: `claude`/`codex` are `#!/usr/bin/env node` scripts, so the child
    must find `node` at exec time; the service PATH usually omits the nvm
    bin where node lives (else: exit 127)."""
    if base is None:
        base = os.environ.get("PATH", "")
    dirs = ([extra_dir] if extra_dir else []) + _fallback_path_dirs()
    return os.pathsep.join([d for d in dirs if d] + ([base] if base else []))


def prepare_spawn(
    argv: list[str], kwargs: dict[str, Any], *, create_cwd: bool = True,
) -> tuple[list[str], dict[str, Any]]:
    """Resolve a bare binary name to an absolute path (PATH + per-user
    fallback dirs) and augment the child's PATH so its node shebang resolves.
    Shared by the streaming engine and `Harness.run_oneshot`."""
    if argv and not os.path.isabs(argv[0]):
        resolved = _which_with_fallback(argv[0])
        if resolved is None:
            raise FileNotFoundError(
                f"{argv[0]} not found on PATH — install the CLI first"
            )
        argv = [resolved, *argv[1:]]
    # The working directory must exist, or `create_subprocess_exec` raises
    # FileNotFoundError on the *cwd* — a failure that reads like "the CLI is
    # missing" but is not. An account is provisioned with its workspace when it
    # is created (users._insert), so in normal operation it already exists; this
    # is the safety net for every other way it could be absent (a dir removed
    # under a live session, an older account created before provisioning), so a
    # turn never dies on a missing directory. Confinement has already vetted the
    # path by the time it reaches here.
    cwd = kwargs.get("cwd")
    if create_cwd and cwd:
        os.makedirs(cwd, exist_ok=True)
    env = kwargs.get("env") or os.environ.copy()
    cli_dir = os.path.dirname(argv[0]) if argv and os.path.isabs(argv[0]) else None
    env["PATH"] = augmented_path(env.get("PATH"), cli_dir)
    validate_launch(argv, env)
    # Own process group (session leader) so the whole tree the CLI spawns —
    # MCP servers, nested subagents (Claude `Task`/Workflow) — is reapable as a
    # unit via killpg, instead of orphaning on stop()/interrupt()
    # (turn-safety.md §2). Shared by the streaming engine and run_oneshot.
    # bg_tasks / codex_login already do this.
    return argv, {**kwargs, "env": env, "start_new_session": True}


def _terminate_process_group(proc: asyncio.subprocess.Process, sig: int) -> bool:
    """Signal the captured group, including after its leader has exited."""
    try:
        os.killpg(proc.pid, sig)
        return True
    except ProcessLookupError:
        return False


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON object key")
    return obj


def _finite_json_number(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def parse_json_line(line: str, *, strict: bool = False) -> dict[str, Any] | None:
    """Parse a JSONL object; the run owns diagnostics and credential masking."""
    try:
        obj = json.loads(line, object_pairs_hook=_unique_object, parse_float=_finite_json_number,
                         parse_constant=_finite_json_number) if strict else json.loads(line)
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
    wiki_task_id: str | None = None
    wiki_mode: str | None = None
    work_id: str | None = None
    system_prompt: str | None = None   # agent persona
    turn_instructions: str = ""
    model: str | None = None
    reasoning_effort: str | None = None
    service_tier: str | None = None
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
    # Native-deep-research web leaf (native-deep-research.md §4): render a
    # scoped web-enabled turn (Codex exec read-only; Claude tool restrictions).
    web_research: bool = False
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
        [os.stat_result, ModelAdmission, float], Awaitable[NativeModelDefaults | None]
    ] | None = None


class RetirementObservation:
    """Read-only exit proof from the original task, without owning its Run."""

    def __init__(self) -> None:
        self._started = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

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


class HarnessRun:
    """One streamed turn. Lifecycle: `start()`, iterate `stream()` until a
    terminal event closes it, then `stop()`. `interrupt()` cancels in-flight."""

    def __init__(
        self, profile: RuntimeProfile, config: RunConfig | None = None, *,
        capture_model_defaults: Callable[[str, int], Callable[[NativeModelDefaults], None] | None] | None = None,
    ) -> None:
        self._profile = profile
        self._tool_identity_tracker: Any | None = None
        self._tool_context: tuple[str, str] | None = None
        self._config = config or RunConfig()
        self._capture_model_defaults = capture_model_defaults
        self.run_lease_id = uuid_module.uuid4().hex
        self.work_id = self._config.work_id
        self._lease_closed = False
        self._turn_deadline: float | None = None
        self._acp_mcp = AcpMcpInput(self.authorize_input) if (
            profile.native_input_transport == "antigravity-acp" and self._config.session_id
        ) else None
        self._acp_mcp_history_safe = True
        self.admission_closed_at: float | None = None
        # Harness owns this local submission boundary. False proves that no
        # business input was submitted by this attempt; True is uncertainty,
        # not a provider acknowledgment. Reset only before a reused turn.
        self.input_may_have_run = False
        self._spawn_task: asyncio.Task[asyncio.subprocess.Process | None] | None = None
        self._preparation_task: asyncio.Task[tuple[TurnContext, list[str], dict[str, Any]]] | None = None
        self._model_probe_retired: asyncio.Future[None] | None = None
        self._retirement = RetirementObservation()
        self._retirement_started = self._retirement._started
        self._retirement_phases: list[dict[str, Any]] = []
        self._activity_observer: ActivityObserver | None = None
        self._driver = profile.new_driver(profile)
        self._write_lock = asyncio.Lock()
        self._driver_output_lock = asyncio.Lock()
        self._question_events: deque[HarnessEvent] = deque()
        self._question_bytes = 0
        self._question_wake: Callable[[], None] | None = None
        self._question_replies: set[asyncio.Task[None]] = set()
        self._input_recorder: NativeInputRecorder | None = None
        self._input_history_recorder: Callable[[str | None, bool], Awaitable[None]] | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._private_settings: PrivateSettings | None = None
        self._spawn_identity: str | None = None
        self._started_at: float | None = None
        self._spawned_at: float | None = None
        self._event_queue: deque[tuple[HarnessEvent, int]] = deque()
        self._event_bytes = 0
        self._event_changed = asyncio.Event()
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = ""
        self._diagnostic_secrets: tuple[str, ...] = ()
        self.credential: HarnessCredential | None = None
        self.protocol_issues: dict[str, int] = {}
        self.protocol_locations: list[dict[str, Any]] = []
        self._stdout_line_number = 0
        self._stream_closed: bool = False
        self._output_released = False
        self._retirement_output: bool | None = None
        self._stream_failure: HarnessEvent | None = None
        # A bound provider terminal must survive presentation overflow too.
        # It is delivered once, after the accepted finite output prefix.
        self._provider_terminal: HarnessEvent | None = None
        self.collection_preceded_terminal = False
        self._failure_delivered = False
        self.native_end_reason = "process_ended"
        self._activity_generation = 0
        self._activity_callback: Callable[[float | None], None] | None = None
        self._observation_clock: Callable[[float], dict[str, Any]] | None = None
        # Events that arrive with no turn in flight (native-subagents.md §7):
        # an asynchronous sub-agent finishing, the follow-up turn the CLI
        # wakes to report it, a native cron tick. Without a handler they are
        # dropped, which is what the CLI's own "Async agent launched
        # successfully" path used to look like from the UI: a card that never
        # finished and an answer that never arrived.
        self._idle_handler: Callable[[HarnessEvent], Awaitable[None]] | None = None

    @property
    def profile(self) -> RuntimeProfile:
        return self._profile

    def capture_model_defaults(self, working_dir: str) -> Callable[[NativeModelDefaults], None] | None:
        capture = self._capture_model_defaults
        process_id = self.process_group_id
        return capture(working_dir, process_id) if capture is not None and process_id is not None else None

    def model_directory(self) -> os.stat_result:
        process_id = self.process_group_id
        if process_id is None:
            raise HarnessPreparationError("The runtime working directory is unavailable")
        try:
            return os.stat(f"/proc/{process_id}/cwd")
        except OSError as error:
            raise HarnessPreparationError("The runtime working directory is unavailable") from error

    async def discover_native_defaults(self, directory: os.stat_result) -> NativeModelDefaults | None:
        discover = self._config.discover_native_defaults
        if discover is None:
            return None
        deadline = self._turn_deadline
        budget = asyncio.timeout_at(deadline)
        try:
            async with budget:
                self._check_input_admission()
                timeout = min(15.0, deadline - time.monotonic()) if deadline is not None else 15.0
                admission = ModelAdmission(
                    self, self._check_input_admission, self._config.authorize_spawn, self._track_model_probe,
                )
                return await discover(directory, admission, timeout)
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

    def format_exception(self, error: BaseException) -> str:
        """Format full local details using this run's captured credentials."""
        return exception_diagnostic(error, secrets=self._diagnostic_secrets)

    # ------------------------------------------------------------------ lifecycle

    def _make_context(
        self,
        prompt: str,
        working_dir: str,
        resume_id: str | None,
        credential: HarnessCredential | None,
    ) -> TurnContext:
        """Run the shared assembly (MCP selection, system-prompt composition,
        working-dir absolutization) into a neutral TurnContext. Side-effect
        free, so both `build_argv` (argv inspection) and `start()` use it."""
        return assembly.assemble_turn(
            self._profile, self._config, prompt, working_dir, resume_id, credential,
            run_lease_id=self.run_lease_id, work_id=self.work_id,
        )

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
        if self._process is not None:
            raise RuntimeError("HarnessRun already started")
        if self._lease_closed:
            raise RuntimeError("HarnessRun has been retired")
        if operation == "compact" and (not self.profile.can_compact or not resume_id):
            raise ValueError("Native compaction requires a supported runtime and exact history")
        self.operation = operation

        self._diagnostic_secrets = (settings.auth_token, credential.secret if credential else "")
        self.credential = credential
        self._started_at = time.monotonic()
        self._driver.begin_turn()

        from ..mcp_identity import work_is_open
        if not work_is_open(self.work_id):
            raise RuntimeError("Delegated work is closed")

        async def prepare() -> tuple[TurnContext, list[str], dict[str, Any]]:
            await self._driver.begin_input(self, resume_id)
            context = self._make_context(prompt, working_dir, resume_id, credential)
            context.operation = operation
            argv, kwargs = self._driver.build_argv(context)
            self._private_settings = kwargs.pop("private_settings", None)
            argv, kwargs = prepare_spawn(argv, kwargs)
            try:
                await self._driver.prepare(self, context, argv, kwargs)
            except Exception as exc:
                raise HarnessPreparationError(str(exc), error_code=getattr(exc, "error_code", None)) from exc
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
        if self._lease_closed or not work_is_open(self.work_id):
            raise asyncio.CancelledError
        self._diagnostic_secrets += self._driver.diagnostic_secrets(ctx)
        if self._acp_mcp is not None:
            self._diagnostic_secrets += (self._acp_mcp.challenge,)
        spawn_identity = self._context_signature(ctx)
        if self._profile.activity_observer is not None:
            generation = self._activity_generation
            self._activity_observer = self._profile.activity_observer(
                kwargs.get("env") or os.environ,
                lambda timestamp: self._activity(timestamp, generation=generation),
                resume_id=resume_id,
            )
            self._activity_observer.set_event_handler(
                lambda events: self._publish_observations(events, generation=generation))
            if self._activity_callback is not None or self._tool_context is not None:
                try:
                    await self._activity_observer.start()
                except BaseException:
                    self._begin_retirement()
                    raise
        if self._lease_closed:
            raise asyncio.CancelledError

        request_id, attempt_id = self._tool_context or (None, None)

        async def spawn_process() -> asyncio.subprocess.Process | None:
            if self._config.authorize_spawn is not None:
                try:
                    await self._config.authorize_spawn()
                except asyncio.CancelledError:
                    return None  # No OS spawn has been submitted.
            if self._lease_closed or not work_is_open(self.work_id):
                return None
            from ..mcp_identity import register_run
            if self._config.session_id:
                register_run(self.run_lease_id, self._config.session_id, self._config.user_id, self.work_id,
                             acp_input=self._acp_mcp)
            launch_argv = self._private_settings.materialize(argv) if self._private_settings else argv
            logger.info("Harness spawn provider=%s run=%s request=%s attempt=%s argv=%s cwd=%s",
                        self._profile.backend, self.run_lease_id, request_id, attempt_id,
                        diagnostic_text(str(launch_argv), secrets=self._diagnostic_secrets),
                        diagnostic_text(str(kwargs.get("cwd")), secrets=self._diagnostic_secrets))
            # No await separates current authority from submitting the spawn.
            try:
                validate_launch(launch_argv, kwargs.get("env"))
                self._check_turn_deadline()
                if self._driver.input_in_argv:
                    self.input_may_have_run = True
                return await asyncio.create_subprocess_exec(
                    *launch_argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=self._driver.stdout_line_limit_bytes or _STDOUT_LINE_LIMIT_BYTES,
                    **kwargs,
                )
            except BaseException:
                if self._private_settings is not None:
                    self._private_settings.close()
                raise

        spawn = asyncio.create_task(spawn_process())
        self._spawn_task = spawn
        try:
            process = await _await_owned_task(spawn)
            self._spawned_at = time.monotonic()
        except HarnessDeadlineExceeded:
            self._spawn_task = None
            self._begin_retirement()
            raise
        except asyncio.CancelledError:
            # A transport can have spawned the process before returning its
            # handle. Keep that reservation alive until the captured group is
            # reaped; cancellation must not lose the process reference.
            self._begin_retirement()
            raise
        except Exception as error:
            logger.error("Harness spawn failed provider=%s run=%s request=%s attempt=%s error_type=%s errno=%s elapsed_ms=%s\n%s",
                         self._profile.backend, self.run_lease_id, request_id, attempt_id,
                         type(error).__name__, error.errno if isinstance(error, OSError) else None,
                         int((time.monotonic() - self._started_at) * 1000),
                         exception_diagnostic(error, secrets=self._diagnostic_secrets))
            self._spawn_task = None  # The original spawn has definitively failed.
            self._begin_retirement()
            raise
        if process is None:
            self._spawn_task = None
            self._begin_retirement()
            raise asyncio.CancelledError
        if self._lease_closed or not work_is_open(self.work_id):
            # Only the original retirement adopts this unconsumed handle.
            # A concurrent stop may already be waiting on the same spawn.
            self._begin_retirement()
            raise asyncio.CancelledError
        self._process = process
        self._spawn_task = None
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
        return self._driver.compact_result

    @property
    def can_compact(self) -> bool:
        return self._driver.compaction_available

    def close_stdin(self) -> None:
        """Give the captured process EOF; the run retains retirement ownership."""
        if self._process is not None and self._process.stdin is not None:
            try:
                self._process.stdin.close()
            except Exception as error:
                logger.debug("Harness stdin close failed provider=%s run=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, type(error).__name__,
                             exception_diagnostic(error, secrets=self._diagnostic_secrets))

    async def send_input(self, text: str, *, input_id: str | None = None) -> str:
        """Ask the driver to encode input; return is local delivery evidence."""
        return await self._driver.send_input(self, text, input_id=input_id)

    async def write_input(self, data: bytes, *, target: InputTarget | None = None,
                          verify: Callable[[], None] | None = None,
                          on_write: Callable[[], None] | None = None) -> None:
        """Check authority immediately before a driver's business write.

        Write/drain is not an ACK; a failed write can have delivered input.
        """
        try:
            await self._write_lock.acquire()
        except asyncio.CancelledError as error:
            if target is not None:
                raise SteerNotAccepted("Native input was cancelled before writing") from error
            raise
        try:
            try:
                if self._input_history_recorder is not None and not self.input_may_have_run:
                    # A crash after this commit is conservative uncertainty.
                    # Recheck authority after storage, before the actual write.
                    await self._input_history_recorder(None, True)
                await self.authorize_input()
                proc = self._process
                if target is not None and self.active_input_target != target:
                    raise SteerNotAccepted("The original native target is closed")
                if proc is None or proc.stdin is None or proc.stdin.is_closing():
                    raise RuntimeError("CLI stdin is not open")
                if verify is not None:
                    verify()
            except (Exception, asyncio.CancelledError) as error:
                if target is not None:
                    raise SteerNotAccepted(str(error)) from error
                raise
            self.input_may_have_run = True
            # No await between the final target/lease check and write. Close
            # and terminal observation share this event-loop serialization.
            if on_write is not None:
                on_write()
            proc.stdin.write(data)
            if self._acp_mcp is not None and self._acp_mcp_history_safe:
                self._acp_mcp.open = True
            await proc.stdin.drain()
        finally:
            self._write_lock.release()

    async def authorize_input(self) -> None:
        if self._config.authorize_spawn is not None:
            await self._config.authorize_spawn()
        self._check_input_admission()

    def _track_model_probe(self, retired: asyncio.Future[None]) -> None:
        self._check_input_admission()
        self._model_probe_retired = retired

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

    def block_acp_mcp_for_history(self) -> None:
        self._acp_mcp_history_safe = False

    def close_acp_mcp_input(self) -> None:
        if self._acp_mcp is not None:
            self._acp_mcp.open = False

    @property
    def acp_mcp_challenge(self) -> str | None:
        if self._acp_mcp is None or not self._acp_mcp_history_safe:
            return None
        return self._acp_mcp.challenge

    @property
    def acp_opening_input_observed(self) -> bool:
        return self._acp_mcp is not None and self._acp_mcp.opening_input_seen

    def take_acp_mcp_receipt(self, tool: str, receipt: ToolReceipt) -> bool:
        return self._acp_mcp is not None and self._acp_mcp.take_receipt(tool, receipt)

    def _check_turn_deadline(self) -> None:
        if self._turn_deadline is not None and time.monotonic() >= self._turn_deadline:
            raise HarnessDeadlineExceeded("The original turn deadline passed")

    def bind_input_recorder(self, recorder: NativeInputRecorder) -> None:
        self._input_recorder = recorder

    def bind_input_history_recorder(self, recorder: Callable[[str | None, bool], Awaitable[None]] | None) -> None:
        self._input_history_recorder = recorder

    @property
    def needs_input_history_proof(self) -> bool:
        return self._input_history_recorder is not None

    def require_live_input_history_commit(self) -> None:
        """Check the original run immediately before committing an active replay proof."""
        self._check_input_admission()

    async def record_installed_input(self) -> None:
        """Settle the original recorder from the driver's exact opening input."""
        recorder = self._input_history_recorder
        if recorder is None:
            return
        identity = await asyncio.to_thread(self._driver.installed_input_history) if self.input_may_have_run else None
        if recorder is self._input_history_recorder and (identity is not None or not self.input_may_have_run):
            await recorder(identity, self.input_may_have_run)
            if recorder is self._input_history_recorder:
                self._input_history_recorder = None

    @property
    def input_identity(self) -> tuple[str, str]:
        if self._tool_context is None:
            raise RuntimeError("Native input requires an original request and attempt")
        return self._tool_context

    async def record_input(self, evidence: NativeInputEvidence, *, only_if_reserved: bool = False) -> None:
        recorder = self._input_recorder
        if recorder is None:
            raise RuntimeError("Native input requires its original submission recorder")
        if evidence.state in {"accepted", "rejected"}:
            # An already observed proof outlives cancellation of its reader.
            # Database transactions retain their own existing total deadline;
            # process retirement starts independently of this commit.
            async def commit_proof() -> None:
                if only_if_reserved:
                    await recorder(evidence, only_if_reserved=True)
                else:
                    await recorder(evidence)
            await complete_cleanup(commit_proof())
        else:
            await recorder(evidence)

    async def write_authorized_control(self, data: bytes, *, on_write: Callable[[], None] | None = None) -> None:
        """Write a work frame under the original authority without recording business input."""
        process = self._process
        async with self._write_lock:
            await self.authorize_input()
            if process is not self._process:
                raise RuntimeError("The original CLI connection closed")
            await self._write_control_frame(data, on_write=on_write)

    async def write_control(self, data: bytes) -> None:
        """Drain a protocol reply or cleanup on the existing connection."""
        async with self._write_lock:
            await self._write_control_frame(data)

    async def _write_control_frame(self, data: bytes, *, on_write: Callable[[], None] | None = None) -> None:
        proc = self._process
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise RuntimeError("CLI stdin is not open")
        proc.stdin.write(data)
        if on_write is not None:
            on_write()
        await proc.stdin.drain()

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

    def take_question(self) -> HarnessEvent | None:
        if not self._question_events:
            return None
        event = self._question_events.popleft()
        self._question_bytes -= len(json.dumps(event.tool_input, ensure_ascii=True).encode())
        return event

    @property
    def has_question_events(self) -> bool:
        return bool(self._question_events)

    def question_open(self, ref: NativeQuestionRef) -> bool:
        return self.question_admission_open and self._driver.question_open(ref)

    @property
    def question_admission_open(self) -> bool:
        return not self._lease_closed

    async def write_question(self, data: bytes, ref: NativeQuestionRef) -> None:
        async with self._write_lock:
            # Final eligibility check and write share event-loop serialization.
            # A persisted answer is not permission to answer a resolved request.
            if not self.question_open(ref):
                return
            proc = self._process
            if proc is None or proc.stdin is None or proc.stdin.is_closing():
                return
            self._driver.question_sent(ref)
            proc.stdin.write(data)
            await proc.stdin.drain()

    def reply_question(self, ref: NativeQuestionRef, answers: list[dict[str, Any]] | None) -> None:
        self._control_reply(lambda: self._driver.answer_question(self, ref, answers))

    def reply_control(self, data: bytes) -> None:
        self._control_reply(lambda: self.write_control(data))

    def _control_reply(self, operation: Callable[[], Awaitable[None]]) -> None:
        if len(self._question_replies) >= 64:
            self.fail_stream("native_control_overflow", "Native response handoff exceeded capacity")
            return
        async def send() -> None:
            try:
                async with asyncio.timeout(0.5):
                    await operation()
            except Exception as error:
                self.fail_stream("native_response_failed", self.format_exception(error))
        task = asyncio.create_task(send(), name="native-control-response")
        self._question_replies.add(task)
        task.add_done_callback(self._question_replies.discard)

    def retire(self, reason: str | None = None) -> None:
        """Freeze admission and start the existing owned retirement immediately."""
        if reason is not None and self.native_end_reason == "process_ended":
            self.native_end_reason = reason
        self._begin_retirement()

    @property
    def can_steer(self) -> bool:
        return self._profile.can_steer

    @property
    def active_turn(self) -> ActiveTurnRef | None:
        return None if self._lease_closed else self._driver.active_turn

    @property
    def active_input_target(self) -> InputTarget | None:
        return None if self._lease_closed else self._driver.active_input_target

    @property
    def observed_root(self) -> ActiveTurnRef | None:
        return self._driver.observed_root

    def continue_configuration(self, previous: HarnessRun) -> None:
        self._driver.continue_configuration(previous._driver)

    @property
    def native_terminal_status(self) -> str | None:
        return self._driver.native_terminal_status

    @property
    def steering_open(self) -> bool:
        return not self._lease_closed and self._driver.steering_open

    @property
    def pending_steer_inputs(self) -> frozenset[str]:
        return self._driver.pending_steer_inputs

    async def steer(self, text: str, *, input_id: str | None = None,
                    target: InputTarget | None = None) -> InputDispatch:
        """Deliver to the captured target with the driver's native evidence."""
        if not self.can_steer:
            raise RuntimeError(f"{self._profile.backend} does not support steering")
        return await self._driver.steer(self, text, input_id=input_id, target=target)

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
        return self._context_signature(self._make_context("", working_dir, None, credential))

    def matches_configuration(self, config: RunConfig, working_dir: str,
                              credential: HarnessCredential | None) -> bool:
        """Compare the requested assembly with what this process captured."""
        from dataclasses import replace

        # Human additions revise request instructions through the existing
        # steer contract; they do not replace spawn-time configuration.
        config = replace(config, turn_instructions=self._config.turn_instructions, fork_note=self._config.fork_note)
        context = assembly.assemble_turn(self._profile, config, "", working_dir, credential=credential,
                                        run_lease_id=self.run_lease_id, work_id=config.work_id)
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
            # A rotated installation token invalidates existing signed bearers.
            "callback_env": assembly.build_callback_env(config.session_id),
            "memory_dir": ctx.memory_dir,
            "web_research": ctx.web_research,
            "working_dir": ctx.working_dir,
            "credential": {key: value for key, value in asdict(ctx.credential).items()
                           if key != "use"} if ctx.credential else None,
        }
        return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def is_alive(self) -> bool:
        """Whether the subprocess is up and could serve another turn."""
        return self._process is not None and self._process.returncode is None

    @property
    def reusable(self) -> bool:
        """Whether the adapter supports another request on the same host."""
        return self._profile.reusable

    async def send_turn(self, prompt: str) -> None:
        """Run another turn on the process already up.

        This is the whole point of keeping it: spawning the CLI costs ~1.5s
        that a live process doesn't pay, and its prompt cache stays warm
        (inline-steering.md §3). The per-turn stream state is reset so
        `stream()` can be iterated again; the process, its parser (which holds
        the engine's session id) and its MCP children all carry over.
        """
        self.prepare_turn_stream()
        await self.write_turn_input(prompt)

    def prepare_turn_stream(self) -> None:
        """Open this turn's reader before its initial stdin operation waits."""
        if not self.reusable:
            raise RuntimeError(f"{self._profile.backend} cannot reuse a process")
        if not self.is_alive():
            raise RuntimeError("CLI process is not running")
        # A fresh queue rather than draining the old one: anything still in it
        # belongs to the turn that just ended, and replaying that into the new
        # turn would duplicate messages.
        self._event_queue = deque()
        self._event_bytes = 0
        self._stream_closed = False
        self._output_released = False
        self._event_changed.set()
        self.protocol_issues.clear()
        self._provider_terminal = None
        self.collection_preceded_terminal = False
        self.protocol_locations.clear()
        self._driver.begin_turn()
        self.input_may_have_run = False

    async def write_turn_input(self, prompt: str) -> None:
        """Write the initial input after the owner has opened its reader."""
        self.operation = "message"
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
                self._event_bytes -= size
                self._event_changed.set()
                yield event
            elif self._stream_closed:
                # The original projection already bounds these identities.
                # Derive retirement facts only after the accepted output prefix
                # and proven shutdown, without sending them through a saturated
                # presentation queue or dropping them with its failure marker.
                if not self._driver.multiplexed or self.retirement_state == "proven":
                    for event in self._driver.retirement_events(
                        self.native_end_reason, reconcile=self._stream_failure is not None,
                    ):
                        yield event
                if self._stream_failure is not None and not self._failure_delivered:
                    self._failure_delivered = True
                    yield self._stream_failure
                # Keep the public terminal last. Internal closure/summary
                # observations still follow all accepted items and their saves.
                if self._provider_terminal is not None:
                    terminal, self._provider_terminal = self._provider_terminal, None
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

    def close_admission(self) -> None:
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
        self._lease_closed = True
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
        if not self.captures_retirement_output:
            return
        error = None if task.cancelled() else task.exception()
        if task.cancelled() or error is not None:
            detail = self.format_exception(error) if error is not None else "Native retirement was cancelled"
            self.fail_stream("native_retirement_failed", detail)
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

    async def wait_retirement(self) -> None:
        """Cancellation withdraws this observer, leaving retirement owned here."""
        await self._retirement.wait()

    async def stop(self) -> None:
        """Owned retirement includes a late spawn; caller cancellation cannot orphan it."""
        try:
            await _await_owned_task(self._begin_retirement())
        except Exception as error:
            logger.error("Harness retirement failed provider=%s run=%s error_type=%s\n%s",
                         self._profile.backend, self.run_lease_id, type(error).__name__,
                         self.format_exception(error))
            raise

    async def _stop(self) -> None:
        retired = False
        try:
            await self._stop_process()
            if self._model_probe_retired is not None:
                await asyncio.shield(self._model_probe_retired)
            retired = True
        finally:
            try:
                await self._driver.close_observations(retired=retired)
            except Exception:
                logger.warning("Supplementary observation cleanup failed provider=%s run=%s",
                               self._profile.backend, self.run_lease_id, exc_info=True)
            finally:
                self._observation_clock = None
        self._close_stream()

    @contextmanager
    def _retirement_phase(self, phase: str, grace: float) -> Iterator[float]:
        """Observe the exact timeout used by this owner, without another clock."""
        observed: dict[str, Any] = {"phase": phase, "grace_ms": grace * 1000}
        self._retirement_phases.append(observed)
        began = time.monotonic()
        try:
            yield grace
        finally:
            observed["elapsed_ms"] = round((time.monotonic() - began) * 1000, 3)

    @property
    def retirement_phases(self) -> list[dict[str, Any]]:
        return [dict(phase) for phase in self._retirement_phases]

    async def _stop_process(self) -> None:
        if self._preparation_task is not None:
            preparation = self._preparation_task
            if not preparation.done():
                preparation.cancel()
            try:
                await _await_owned_task(preparation)
            except asyncio.CancelledError:
                pass  # the preparation owns and confirms its subprocess cleanup
            except Exception as error:
                logger.debug("Harness controller preparation failed during retirement provider=%s run=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, type(error).__name__,
                             exception_diagnostic(error, secrets=self._diagnostic_secrets))
            self._preparation_task = None
        if self._spawn_task is not None:
            try:
                pending = await _await_owned_task(self._spawn_task)
            except Exception as error:
                # This is the original launch's completed result, not an
                # inference from an exception class or a missing process field.
                logger.error("Harness spawn failed during retirement provider=%s run=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, type(error).__name__,
                             self.format_exception(error))
                pending = None
            self._spawn_task = None
            if pending is not None and self._process is None:
                self._process = pending
        proc = self._process
        if proc is None:
            await self.record_installed_input()
            if self._private_settings is not None:
                self._private_settings.close()
            if self._activity_observer is not None:
                await self._activity_observer.close()
            return

        if self._driver.multiplexed and self._question_replies:
            with self._retirement_phase("question_replies", 0.6) as grace:
                await asyncio.wait(tuple(self._question_replies), timeout=grace)
        unread = self._stdout_task is None and self._stderr_task is None
        if unread:
            # Startup never installed protocol readers. Stop the captured
            # group immediately; the common pipe drain below owns both pipes.
            _terminate_process_group(proc, signal.SIGKILL)
            await wait_group_exit(proc.pid, timeout=2.0, after_kill=True)
        try:
            with self._retirement_phase("protocol_interrupt", 0.5) as grace:
                async with asyncio.timeout(grace):
                    if not unread:
                        await self._driver.interrupt(self)
        except Exception as error:
            logger.debug("Harness protocol interrupt failed: %s", self.format_exception(error))
        if not self._driver.multiplexed:
            self._driver.connection_closed()
        # Closing stdin lets the CLI exit gracefully (flush its result first).
        if proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except (OSError, RuntimeError, ValueError) as error:
                # A transport that is already gone, or an event loop that has
                # closed under us during interpreter shutdown. Neither is worth
                # failing a teardown over, but neither is worth hiding either.
                logger.debug("Harness stdin close failed provider=%s run=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, type(error).__name__,
                             exception_diagnostic(error, secrets=self._diagnostic_secrets))

        if not unread and proc.returncode is None:
            try:
                with self._retirement_phase("graceful_exit", 2.0) as grace:
                    await asyncio.wait_for(proc.wait(), timeout=grace)
            except TimeoutError:
                pass
        # The leader's wait and pipe EOF cannot prove its redirected children
        # stopped. Keep the captured group until every writer has retired.
        if not unread and await asyncio.to_thread(group_exists, proc.pid):
            logger.warning("Harness retirement escalation provider=%s run=%s signal=SIGTERM",
                           self._profile.backend, self.run_lease_id)
            _terminate_process_group(proc, signal.SIGTERM)
            try:
                with self._retirement_phase("term_exit", 2.0) as grace:
                    await wait_group_exit(proc.pid, timeout=grace)
            except TimeoutError:
                logger.warning("Harness retirement escalation provider=%s run=%s signal=SIGKILL",
                               self._profile.backend, self.run_lease_id)
                _terminate_process_group(proc, signal.SIGKILL)
                with self._retirement_phase("kill_exit", 2.0) as grace:
                    await wait_group_exit(proc.pid, timeout=grace, after_kill=True)
        if self._private_settings is not None:
            self._private_settings.close()
        for task, name in (
            (self._stdout_task, "stdout reader"),
            (self._stderr_task, "stderr reader"),
        ):
            if task is None:
                continue
            if self.captures_retirement_output and name == "stdout reader" and not task.done():
                # Native delivery never waits for presentation. Let the original
                # reader parse the finite pipe prefix after execution admission
                # is revoked; raw drain below is only descriptor cleanup.
                with self._retirement_phase("native_collection", 2.0) as grace:
                    done, _ = await asyncio.wait({task}, timeout=grace)
                if not done:
                    self.fail_stream("native_collection_incomplete", "Native reader did not record the complete shutdown prefix")
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as error:
                logger.error("Harness reader retirement failed provider=%s run=%s reader=%s error_type=%s\n%s",
                             self._profile.backend, self.run_lease_id, name, type(error).__name__,
                             exception_diagnostic(error, secrets=self._diagnostic_secrets))

        # A reader blocked on delivery, or one that exited on an oversized
        # line, can leave its transport paused at asyncio's buffer cap. The
        # Drain both captured pipes in bounded chunks: a pending process wait
        # can need pipe EOF even after the child has exited. Confirm both the
        # descriptors and the actual process exit before retirement returns.
        with self._retirement_phase("pipe_drain", 2.0) as grace:
            async with asyncio.timeout(grace):
                await drain_process_pipes(proc)

        logger.info("Harness exit provider=%s run=%s elapsed_ms=%s exit_code=%s",
                    self._profile.backend, self.run_lease_id,
                    int((time.monotonic() - self._started_at) * 1000) if self._started_at is not None else None,
                    proc.returncode)

        await self._driver.finish_observations()
        await self.record_installed_input()
        self._process = None
        self._stdout_task = None
        self._stderr_task = None
        if self._activity_observer is not None:
            await self._activity_observer.close()

    async def interrupt(self) -> None:
        """Best-effort cancel of the in-flight turn. stop() does
        stdin-close → SIGTERM → SIGKILL escalation, which is sufficient;
        MCP-server children die with their parent."""
        await self.stop()

    # ------------------------------------------------------------------ helpers

    def record_measurement(self, event: HarnessEvent, *, request_id: str, attempt_id: str) -> None:
        """Disposable metadata bypasses necessary-output capacity and activity."""
        try:
            self._record_measurement(event, request_id=request_id, attempt_id=attempt_id)
        except Exception:
            logger.warning("Supplementary measurement unavailable provider=%s run=%s",
                           self._profile.backend, self.run_lease_id, exc_info=True)

    def _record_measurement(self, event: HarnessEvent, *, request_id: str, attempt_id: str) -> None:
        from .. import monitor
        from ..monitor import Event

        detail = dict(event.raw or {})
        kind, completed = detail.pop("kind", None), detail.pop("completed_at", None)
        if kind not in {"codex_response", "codex_turn_latency", "codex_native_usage", "codex_run", "codex_steer"}:
            return
        detail.update(request_id=request_id, attempt_id=attempt_id, work_id=self.work_id,
                      run_lease_id=self.run_lease_id)
        if kind == "codex_run" and self._observation_clock is not None:
            detail.update(self._observation_clock(self.admission_closed_at or time.monotonic()))
        monitor.record(Event(kind=kind, ts=completed if isinstance(completed, (int, float)) else time.time(),
            session_id=self._config.session_id, backend=self._profile.backend,
            duration_ms=event.duration_ms, detail=detail))

    def bind_observation_clock(self, clock: Callable[[float], dict[str, Any]]) -> None:
        """Read the Owner's existing clocks without creating another deadline."""
        self._observation_clock = clock

    def _event_fits(self, size: int, *, preview: bool = False) -> bool:
        # Drivers with a strict budget must fit each normalized observation.
        fits_alone = not self._event_queue and not preview and not self._driver.strict_event_budget
        return (len(self._event_queue) < _EVENT_BUFFER_COUNT
                and (fits_alone or self._event_bytes + size <= _EVENT_BUFFER_BYTES))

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
        if self._stream_closed:
            return
        if event.type == "result":
            await self.record_installed_input()
        if self._driver.multiplexed and event.type == "result":
            if self._driver.strict_event_budget and event_payload_size(event) > _EVENT_BUFFER_BYTES:
                self.fail_stream("native_output_overflow", "Native terminal exceeded the bounded handoff capacity")
                return
            if self._provider_terminal is None:
                self._provider_terminal = event
            return
        # Include raw protocol data and normalized fields. This is a payload
        # budget, not an RSS claim; the count cap bounds small-event overhead.
        size = event_payload_size(event)
        if self._driver.multiplexed:
            preview = event.type == "text_delta"
            if not self._event_fits(size, preview=preview):
                if preview:
                    return
                # Reclaim disposable previews once, atomically, preserving
                # every necessary event's original order and charged size.
                retained: deque[tuple[HarnessEvent, int]] = deque()
                for queued, charged in self._event_queue:
                    if queued.type == "text_delta":
                        self._event_bytes -= charged
                    else:
                        retained.append((queued, charged))
                self._event_queue = retained
                if not self._event_fits(size):
                    self.fail_stream("native_output_overflow", "Necessary native output exceeded the bounded handoff capacity")
                    return
        else:
            while not self._stream_closed and not self._event_fits(size):
                self._event_changed.clear()
                await self._event_changed.wait()
        if self._stream_closed:
            return
        self._event_queue.append((event, size))
        self._event_bytes += size
        self._event_changed.set()

    def fail_stream(self, code: str, detail: str, *, context: dict[str, Any] | None = None) -> None:
        """One reliable failure slot outside the bounded accepted prefix.

        A saturated queue cannot carry its own failure notification. Consumers
        read its accepted prefix first, then this failure after reader closure.
        """
        if self._stream_failure is None:
            # Retain whether collection failure initiated cleanup before a
            # provider terminal existed. Cleanup's later interrupted terminal
            # is evidence, not permission to replace that earlier failure.
            self.collection_preceded_terminal = self.native_terminal_status is None
            self._stream_failure = HarnessEvent(type="collection_error", is_error=True, error_code=code, content=detail)
            self._note_protocol_issue(code, detail, context=context)
        self.retire(reason="parent_error")

    def _close_stream(self) -> None:
        """Close delivery; native runs reach this only after proven retirement."""
        if self._stream_closed:
            return
        self._stream_closed = True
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

    def bind_tool_context(self, request_id: str, attempt_id: str) -> None:
        from .tool_identity import ToolIdentityTracker
        if self._tool_identity_tracker is None:
            verify = self.take_acp_mcp_receipt if self._profile.native_input_transport == "antigravity-acp" else None
            self._tool_identity_tracker = ToolIdentityTracker(verify_receipt=verify)
        self._tool_context = (request_id, attempt_id)

    def bind_activity(self, callback: Callable[[float | None], None]) -> int:
        """Attach one attempt clock; no display, database or network awaits."""
        self._activity_generation += 1
        self._activity_callback = callback
        return self._activity_generation

    def unbind_activity(self, token: int) -> None:
        if token == self._activity_generation:
            self.invalidate_activity()

    def invalidate_activity(self) -> None:
        """Revoke liveness synchronously, before cancellation can await cleanup."""
        self._activity_generation += 1
        self._activity_callback = None
        if self._activity_observer is not None:
            self._activity_observer.invalidate()

    def _activity(self, timestamp: float | None = None, *, generation: int | None = None) -> None:
        if (self._lease_closed or self._stream_closed
                or (generation is not None and generation != self._activity_generation)):
            return
        callback = self._activity_callback
        if callback is not None:
            callback(timestamp)

    async def _publish_observations(self, events: list[HarnessEvent], *, generation: int) -> None:
        """Adapter observations share the current run's captured tool context."""
        context = self._tool_context
        if (self._lease_closed or self._stream_closed or context is None
                or generation != self._activity_generation or self._tool_identity_tracker is None):
            return
        for event in events:
            if event.type == "model_measurement":
                await self.emit_event(event)
        for event in self._tool_identity_tracker.normalize_observations(events, *context):
            await self.emit_event(event)

    async def _drain_observations(self) -> None:
        if self._activity_observer is not None and not self._lease_closed:
            await self._activity_observer.drain_observations()

    async def _handle_line(self, line: str) -> None:
        self._stdout_line_number += 1
        obj = parse_json_line(line, strict=self._driver.strict_json)
        if obj is None:
            # Known diagnostic prefixes carry no protocol record. Unknown
            # JSON objects remain legal extensions; malformed records do not.
            if not self._driver.strict_json and re.match(r"^(?:DEBUG|INFO|WARN(?:ING)?|ERROR)(?::|\s)", line):
                logger.debug("Harness CLI stdout diagnostic provider=%s run=%s line=%s: %s",
                             self._profile.backend, self.run_lease_id, self._stdout_line_number,
                             diagnostic_text(line, secrets=self._diagnostic_secrets))
            else:
                self._note_protocol_issue("invalid_json", line)
                if self._driver.multiplexed:
                    self.fail_stream("native_protocol_failed", "Native stdout contained an unreadable protocol record")
            return
        if self._activity_observer is not None:
            self._activity_observer.observe_stdout(obj)
        await self.deliver_driver_output(lambda: self._driver.receive_frame(self, obj))

    async def deliver_driver_output(self, produce: Callable[[], ParseOutput]) -> None:
        """Serialize parser output and a writer's deferred terminal on one stream."""
        async with self._driver_output_lock:
            # A terminal can revoke the lease while releasing an accepted prefix.
            # Capture its original context before letting the driver settle it.
            context = self._tool_context
            await self._deliver_output(produce(), context)

    async def _deliver_output(self, out: ParseOutput, context: tuple[str, str] | None) -> None:
        request_id, attempt_id = context or (None, None)
        for level, message in out.diagnostics:
            logger.log(level, "Harness parser diagnostic provider=%s run=%s request=%s attempt=%s: %s",
                       self._profile.backend, self.run_lease_id, request_id, attempt_id,
                       diagnostic_text(message, secrets=self._diagnostic_secrets))
        if out.activity is True or (out.activity is None and out.events):
            self._activity()
        if out.end_of_stream:
            # Consume the adapter's finite, already-written native prefix
            # before revoking the attempt and publishing the parent result.
            await self._drain_observations()
        if self._tool_identity_tracker is not None:
            for event in out.events:
                if context is not None:
                    self._tool_identity_tracker.normalize(event, *context)
                else:
                    self._tool_identity_tracker.normalize_idle(event)
        if out.end_of_stream and not self._driver.multiplexed:
            self._tool_context = None
            self.invalidate_activity()
        for event in out.events:
            if self._lease_closed and event.type == "subagent" and not self._driver.multiplexed:
                continue
            if self._stream_closed and self._idle_handler is not None and not self._driver.multiplexed:
                # Out of turn: hand it to the session rather than dropping it.
                try:
                    await self._idle_handler(event)
                except Exception as error:
                    logger.error("Harness idle event handler failed provider=%s run=%s error_type=%s\n%s",
                                 self._profile.backend, self.run_lease_id, type(error).__name__,
                                 exception_diagnostic(error, secrets=self._diagnostic_secrets))
            elif event.type == "result" and self._driver.retire_on_result:
                await self.emit_terminal(event)
            else:
                await self.emit_event(event)
        if out.end_of_stream and not self._driver.multiplexed:
            self._close_stream()

    def _note_protocol_issue(self, kind: str, line: str = "", *, error: Exception | None = None,
                             context: dict[str, Any] | None = None) -> None:
        self.protocol_issues[kind] = self.protocol_issues.get(kind, 0) + 1
        if len(self.protocol_locations) < 8:
            self.protocol_locations.append({"kind": kind, "line": self._stdout_line_number,
                                            "characters": len(line),
                                            "sha256": hashlib.sha256(line.encode()).hexdigest(), **(context or {})})
        request_id, attempt_id = self._tool_context or (None, None)
        logger.warning("Harness protocol issue provider=%s run=%s request=%s attempt=%s kind=%s line=%s characters=%s error_type=%s content=%s%s",
                       self._profile.backend, self.run_lease_id, request_id, attempt_id,
                       kind, self._stdout_line_number, len(line), type(error).__name__ if error else None,
                       "" if self._driver.strict_json else diagnostic_text(line, secrets=self._diagnostic_secrets),
                       "\n" + exception_diagnostic(error, secrets=self._diagnostic_secrets) if error else "")

    async def _read_stdout(self) -> None:
        assert self._process and self._process.stdout
        clean_eof = False
        try:
            async for raw in self._process.stdout:
                if self._driver.strict_json and not raw.endswith(b"\n"):
                    self.fail_stream("native_protocol_failed", "Native stdout ended with an incomplete JSONL frame")
                    break
                line = raw.decode(errors="strict" if self._driver.strict_json else "replace").rstrip("\r\n")
                if not line:
                    continue
                try:
                    await self._handle_line(line)
                except Exception as error:
                    self._note_protocol_issue("parser_exception", line, error=error)
                    if self._driver.multiplexed:
                        self.fail_stream("native_protocol_failed", self.format_exception(error))
                finally:
                    # RPCs, ignored notifications and diagnostic-only frames
                    # can emit no events, including an already-buffered burst.
                    if self._driver.multiplexed:
                        await asyncio.sleep(0)
            else:
                clean_eof = True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._note_protocol_issue("stdout_interrupted", error=error)
            if self._driver.multiplexed:
                self.fail_stream("native_collection_incomplete", self.format_exception(error))
        finally:
            def closed() -> ParseOutput:
                out = self._driver.connection_eof(
                    self, clean=clean_eof and not self._lease_closed and self._stream_failure is None,
                )
                if self._driver.multiplexed:
                    self.close_admission()
                return out

            # The final parser suffix joins the same ordered stream.
            try:
                await self.deliver_driver_output(closed)
            except Exception as error:
                self.fail_stream("native_collection_incomplete", self.format_exception(error))
            if self._driver.multiplexed:
                # The bounded reader finishes collecting frames at EOF.
                # Retirement joins the proof tasks separately before closing the stream.
                self.retire()
            else:
                await self._driver.finish_observations()
                await self.record_installed_input()
                if not self._stream_closed:
                    try:
                        await self._drain_observations()
                    finally:
                        self._tool_context = None
                        self.invalidate_activity()
                        self._close_stream()

    async def _read_stderr(self) -> None:
        assert self._process and self._process.stderr
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        masking = DiagnosticStream(self._diagnostic_secrets)

        def retain(text: str, *, final: bool = False) -> None:
            for chunk in masking.feed(text, final=final):
                self._stderr_tail = (self._stderr_tail + chunk)[-16384:]
                logger.info("Harness CLI stderr provider=%s run=%s: %s",
                            self._profile.backend, self.run_lease_id, chunk)

        try:
            pending = ""
            while raw := await self._process.stderr.read(8192):
                text = decoder.decode(raw)
                retain(text)
                if self._activity_observer is not None:
                    pending += text
                    while "\n" in pending:
                        line, pending = pending.split("\n", 1)
                        self._activity_observer.consume_stderr(line)
                    # Supplementary observation is line-based, not an authority.
                    # Oversize diagnostics must still drain and remain bounded.
                    pending = pending[-8192:]
            retain(decoder.decode(b"", final=True), final=True)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error("Harness stderr reader failed provider=%s run=%s error_type=%s\n%s",
                         self._profile.backend, self.run_lease_id, type(error).__name__,
                         exception_diagnostic(error, secrets=self._diagnostic_secrets))
