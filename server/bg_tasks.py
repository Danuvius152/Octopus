"""Cross-turn background tasks.

The model calls `mcp__bg__run(command, description?)` to fire-and-forget
a shell command. The MCP tool POSTs into this manager, which:

  1. Inserts a `bg_tasks` row (status=running)
  2. Spawns an asyncio.Task that runs the subprocess to completion in
     the FastAPI process — independent of any `claude --print` lifetime
  3. Returns the task_id to the model immediately, so the model's turn
     can end while the subprocess keeps running

When the subprocess completes (success / failure / cancel / timeout):

  4. The row is updated with exit_code + captured output
  5. A `bg_completed` WS event is broadcast (so the chip animates)
  6. A synthesized user_message is injected into the session via
     SessionManager so the model gets a turn to react to the result

Why a FastAPI-process worker instead of letting the SDK's Bash
run_in_background handle it: that bg lives inside the per-turn `claude`
subprocess and dies with it. We need a persistent owner.

Output capping: each stream is held at MAX_STREAM_BYTES; once exceeded,
we keep the *most recent* bytes and tag the row `truncated=True`. The
synthesized prompt explains the truncation so the model can ask the
user if it needs the head bytes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import signal
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .aio import await_owned_task, complete_cleanup, drain_cancelled
from .app_writers import WriterHandle, writer_directory
from .database import Database
from .diagnostics import exception_diagnostic, safe_diagnostic
from .knowledge import OwnedTaskContext, RequestRef, capture_entry, derive, encode
from .mcp_identity import McpScope, require_live_scope, work_is_open
from .process_groups import child_environment, drain_process_pipes
from .process_groups import group_exists as _group_exists
from .process_groups import (
    group_has_live_members_after_kill as _group_has_live_members_after_kill,
)
from .service_health import ServiceUnavailable
from .sessions.configuration import SessionConfigurationError
from .sessions.publication import WorkPublication, WorkPublications
from .sessions.return_retry import ReturnRetry, record_return
from .sessions.runtime_types import AdmissionIntegrityError
from .sessions.submission import (
    ReturnAdmission,
    ReturnRefused,
    ReturnUnconfirmed,
    SubmissionReceipt,
)
from .submission_models import SubmissionConflict

if TYPE_CHECKING:
    from .sessions import SessionManager
    from .sessions.base import Session

logger = logging.getLogger(__name__)


# 200 KB per stream is plenty for typical script output without
# blowing up the SQLite row size. Higher cap → bigger row → slower
# WS broadcasts and DB reads. If a user really needs giant output
# they can redirect to a file inside working_dir and `/showme` it.
MAX_STREAM_BYTES = 200 * 1024

# Total stdout+stderr excerpt budget injected into the model's auto-turn
# `[bg-task-result]` message. The UI continues to display the full 200 KiB
# retained tail per stream stored on the task record.
MAX_MODEL_OUTPUT_BYTES = 16 * 1024
_MODEL_EXCERPT_MARKER = (
    "[... earlier output omitted from model prompt; "
    "the UI retains up to 200 KiB per stream, or redirect long commands to a file ...]\n"
)

# A task always has a positive wall-clock cap, even when it explicitly
# disables idle checks. SIGTERM at the limit, then SIGKILL after a grace.
DEFAULT_TIMEOUT_SECONDS = 30 * 60  # 30 min
# Limits are persisted as SQLite INTEGER values.
MAX_TIMEOUT_SECONDS = 2**63 - 1

# The user's default: stop after output followed by 60s of silence on both
# streams. Legitimately quiet tests/builds must select their own idle limit.
IDLE_AFTER_OUTPUT_TIMEOUT_SECS = 60
# How often the watchdog checks the idle clock. Small enough that
# detection is prompt once the threshold is crossed, large enough to
# avoid wakeup churn on a busy event loop.
IDLE_CHECK_INTERVAL_SECS = 5
_TERM_GRACE_SECONDS = 5.0
_STARTUP_DRAIN_SECONDS = 6.0
_ORCHESTRATION_DRAIN_SECONDS = 5.0


# Callback type the manager invokes when a task reaches a terminal state.
# Wired up by main.py lifespan; lets bg_tasks stay decoupled from
# session_manager / WS layer for testability.
DeliveryCallback = Callable[["BgTaskRecord"], Awaitable[ReturnAdmission]]
BroadcastCallback = Callable[[dict[str, Any]], Awaitable[None]]


class BgTaskLimits(BaseModel):
    """The effective, immutable limits selected when a task starts."""

    model_config = ConfigDict(frozen=True)
    idle_timeout_seconds: int = Field(
        default=IDLE_AFTER_OUTPUT_TIMEOUT_SECS, strict=True, ge=0, le=MAX_TIMEOUT_SECONDS,
    )
    timeout_seconds: int = Field(
        default=DEFAULT_TIMEOUT_SECONDS, strict=True, gt=0, le=MAX_TIMEOUT_SECONDS,
    )


@dataclass
class BgTaskRecord:
    """Snapshot of a bg_tasks row, as the manager hands it to callbacks.

    Kept as a plain dataclass (not a Pydantic model) because callers
    just read fields — there's no validation surface to defend.
    """

    id: str
    session_id: str
    command: str
    description: str | None
    working_dir: str
    status: str  # 'running' | 'completed' | 'failed' | 'cancelled' | 'interrupted'
    exit_code: int | None
    stdout: str
    stderr: str
    truncated: bool
    started_at: str
    completed_at: str | None
    # NULL for records written before limits and stop causes were recorded.
    idle_timeout_seconds: int | None = None
    timeout_seconds: int | None = None
    stop_reason: str | None = None
    work_id: str | None = None
    knowledge_context: str | None = None
    delivery_disposition: Literal["stopped", "unknown"] | None = None
    delivery_error: str | None = None
    _return_attempt_id: str | None = None
    _caller: RequestRef | None = None
    _return_retry: ReturnRetry = field(default_factory=ReturnRetry, repr=False, compare=False)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def describe_limits(idle: int | None, total: int | None) -> str:
    """The same limits description in the tool receipt and result delivery."""
    idle_text = "unknown" if idle is None else "disabled" if idle == 0 else f"{idle}s"
    total_text = "unknown" if total is None else f"{total}s"
    return f"idle timeout: {idle_text}; total timeout: {total_text}"


def _short_id() -> str:
    """Short hex id (12 chars). Long enough to not collide in a single
    session's task list, short enough to type by hand if needed."""
    return uuid.uuid4().hex[:12]


_TRUNC_MARKER = b"\xe2\x80\xa6[truncated; tail bytes shown]\n"


def _finalize_stream(buf: bytearray, truncated: bool) -> bytes:
    """Prepend a marker if any bytes were dropped during capture.

    Cap-enforcement happens *in the reader* (which trims head bytes as
    they arrive); this is just the cosmetic finalization that tells
    the model "what you see is the tail, not the full output." Keeps
    the on-the-wire byte count predictable — marker + remaining bytes
    is still ≤ MAX_STREAM_BYTES, because we shave the marker length
    off when the buffer is right at the cap.
    """
    if not truncated:
        return bytes(buf)
    # If adding the marker would push us back over the cap, drop the
    # leading marker-length bytes to make room. Worst case the user
    # sees a 30-byte indent instead of 30 bytes of "xxxxx".
    if len(buf) + len(_TRUNC_MARKER) > MAX_STREAM_BYTES:
        drop = len(buf) + len(_TRUNC_MARKER) - MAX_STREAM_BYTES
        if drop < len(buf):
            del buf[:drop]
    return _TRUNC_MARKER + bytes(buf)


class _RunningTask:
    """Per-task state held in memory while the subprocess is alive.

    DB has the persistent copy; this class holds the live process
    handle + the asyncio.Task we await + buffers we're filling.
    """

    def __init__(
        self, record: BgTaskRecord, proc: asyncio.subprocess.Process, limits: BgTaskLimits,
        started_monotonic: float, publication: WorkPublication,
    ) -> None:
        self.record = record
        self.proc = proc
        self.account_launch_in_delegate = False
        # start_new_session makes the spawn pid its process-group identity.
        # Keep it even if that leader exits before descendants close the pipes.
        self.pgid = proc.pid
        self.limits = limits
        self.started_monotonic = started_monotonic
        self.started_notice = asyncio.Event()
        self.publication = publication
        self.stop_reason: str | None = None
        self.termination: asyncio.Task[None] | None = None
        self.group_retired = False
        self.writer_retired = False
        self.handle: WriterHandle | None = None
        self.recorded = False
        self.notified = False
        self.delivery_saved = (record.delivery_disposition, record.delivery_error)
        self.stdout_buf = bytearray()
        self.stderr_buf = bytearray()
        self.stdout_truncated = False
        self.stderr_truncated = False
        # The asyncio.Task running the orchestration coroutine; held so
        # shutdown() can cancel it.
        self.task: asyncio.Task[None] | None = None


@dataclass
class _StartingTask:
    task_id: str
    work_id: str | None
    session_id: str
    caller: RequestRef
    account_launch_in_delegate: bool = False
    stop_reason: str | None = None
    running: _RunningTask | None = None
    handle: WriterHandle | None = None
    owner: asyncio.Task[Any] | None = None
    preflight_waiter: asyncio.Task[Any] | None = None
    cleanup: asyncio.Task[None] | None = None
    terminal_fields: dict[str, Any] | None = None
    # The caller can continue unrelated work after start_task returns/raises.
    # Retirement joins only registration or compensation handoff, not its life.
    handoff: asyncio.Future[None] = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    @property
    def writer_retired(self) -> bool:
        if self.running is not None:
            return self.running.writer_retired
        return self.terminal_fields is not None  # Compensation confirmed no launch.

    def cancel_preflight_wait(self) -> None:
        # Cancellation is safe only before the launch coroutine enters OS creation.
        if self.preflight_waiter is not None:
            self.preflight_waiter.cancel()

    def request_stop(self, reason: str) -> None:
        self.stop_reason = self.stop_reason or reason
        self.cancel_preflight_wait()


class BgTaskManager:
    """Singleton manager for cross-turn background tasks.

    Lifecycle:
        - `bind(db, deliver_cb, broadcast_cb)` once at startup
        - `start()` to flip orphaned 'running' rows to 'interrupted'
        - `start_task(...)` per model call
        - `cancel_task(...)` from MCP tool or REST UI
        - `shutdown()` on app teardown — cancels all in-flight tasks
    """

    def __init__(self) -> None:
        self._db: Database | None = None
        self._session_mgr: SessionManager | None = None
        self._deliver_cb: DeliveryCallback | None = None
        self._broadcast_cb: BroadcastCallback | None = None
        self._running: dict[str, _RunningTask] = {}
        self._starting: dict[str, _StartingTask] = {}
        self._started: bool = False
        self._shutting_down = False
        self._cleanup_tasks: set[asyncio.Task[None]] = set()
        self._publications = WorkPublications()
        self._closed_sessions: set[str] = set()
        self._work_retired_listeners: dict[str, Callable[[str | None], None]] = {}

    def on_work_retired(self, key: str, callback: Callable[[str | None], None]) -> None:
        self._work_retired_listeners[key] = callback

    def remove_work_retired(self, key: str) -> None:
        self._work_retired_listeners.pop(key, None)

    def _notify_work_retired(self, work_id: str | None) -> None:
        for callback in tuple(self._work_retired_listeners.values()):
            try:
                callback(work_id)
            except Exception:
                logger.exception("bg_task work retired listener failed for work_id=%s", work_id)

    def has_active_writers(self, work_ids: set[str], caller: RequestRef) -> bool:
        # Both registries retain recording and delivery long after writes end.
        return (
            any(not item.writer_retired and (item.work_id in work_ids or item.caller == caller)
                for item in self._starting.values())
            or any(not rt.writer_retired and (rt.record.work_id in work_ids or rt.record._caller == caller)
                   for rt in self._running.values())
        )

    def _confirm_writer_exit(self, rt: _RunningTask) -> None:
        # Group disappearance and the original leader's wait can arrive in
        # either order. Retrying a failed terminal write must not notify twice.
        if rt.group_retired and rt.proc.returncode is not None and not rt.writer_retired:
            rt.writer_retired = True
            self._notify_work_retired(rt.record.work_id)

    def require_delegated_account_tasks_finished(self, session_ids: set[str]) -> None:
        """App deletion owns the delegated round, but not a later human launch.

        Check both sides of spawn handoff. Aborted starts and terminal tasks
        still need the usual retirement path to retry failed settlement.
        """
        if any(
            item.account_launch_in_delegate and item.session_id in session_ids and item.cleanup is None
            for item in self._starting.values()
        ) or any(
            rt.account_launch_in_delegate and rt.record.session_id in session_ids and rt.record.status == "running"
            for rt in self._running.values()
        ):
            raise BgTaskError("An independent background task in a delegated session is still active")

    # ------------------------------------------------------------------ wiring

    def bind(
        self,
        db: Database,
        deliver_cb: DeliveryCallback,
        broadcast_cb: BroadcastCallback,
        *, session_mgr: SessionManager | None = None,
    ) -> None:
        """Wire up dependencies. Called once from main.py lifespan."""
        self._shutting_down = False
        self._closed_sessions.clear()
        self._db = db
        self._session_mgr = session_mgr
        self._deliver_cb = deliver_cb
        self._broadcast_cb = broadcast_cb

    async def start(self) -> None:
        """Mark orphaned DB rows as interrupted. Called once after bind()."""
        assert self._db is not None, "bind(db, ...) before start()"
        if self._started:
            return
        affected = await self._db.mark_in_flight_bg_tasks_interrupted(_now_iso())
        if affected:
            logger.info(
                "Marked %d bg_tasks as interrupted (left over from prior process)",
                affected,
            )
        self._started = True

    def drain_blockers(self) -> tuple[str, ...]:
        if self._starting or self._running or self._cleanup_tasks or self._publications.pending:
            return ("startup, execution, terminal delivery or cleanup",)
        return ()

    def begin_shutdown(self) -> None:
        """Seal admission and cancel startup waiters while retaining owners."""
        self._shutting_down = True
        for rt in self._running.values():
            rt.record._return_retry.stop("Automatic return stopped during shutdown")
        current = asyncio.current_task()
        for item in self._starting.values():
            item.request_stop("server_shutdown")
            # Once spawned, registration may already be committing its row.
            # Signal that captured process and join the registration owner;
            # cancelling the writer here would make its acknowledgement unknown.
            if item.running is None and item.owner is not None and item.owner is not current and not item.owner.done() and not item.owner.cancelling():
                item.owner.cancel()

    async def shutdown(self) -> None:
        """Graceful teardown: SIGTERM all running subprocesses and await
        their orchestration tasks. The DB-update path in `_run_task`
        will fire `status=interrupted` for each one so chat history is
        consistent."""
        self.begin_shutdown()
        starting = list(self._starting.values())
        for item in starting:
            if item.running is not None:
                await self._terminate_proc(item.running, reason="server_shutdown")
        if starting:
            await asyncio.wait({item.handoff for item in starting}, timeout=_STARTUP_DRAIN_SECONDS)
        for item in starting:
            self._resume_startup_recording(item)
        running = list(self._running.values())
        for rt in running:
            await self._terminate_proc(rt, reason="server_shutdown")
            self._resume_settlement(rt)
        # Termination creates kill fallbacks, and cancelled startup creates
        # compensating cleanup. Drain the current collection after stopping,
        # including any fallback registered while another cleanup unwinds.
        deadline = asyncio.get_running_loop().time() + _STARTUP_DRAIN_SECONDS
        while self._cleanup_tasks:
            captured = set(self._cleanup_tasks)
            done, pending = await asyncio.wait(
                captured, timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
            )
            for cleanup in done:
                if not cleanup.cancelled() and cleanup.exception() is None:
                    self._cleanup_tasks.discard(cleanup)
            if pending or any(task in self._cleanup_tasks for task in done):
                break
        tasks = {rt.task for rt in running if rt.task is not None}
        if tasks:
            await asyncio.wait(tasks, timeout=_ORCHESTRATION_DRAIN_SECONDS)
        if self._publications.pending:
            await asyncio.wait(tuple(self._publications.pending), timeout=_ORCHESTRATION_DRAIN_SECONDS)
        # A timeout leaves the original task/process reachable for a retry.
        # In particular, do not let lifespan close the database underneath it.
        incomplete = bool(self._starting or self._running or self._cleanup_tasks or self._publications.pending)
        incomplete |= any(rt.proc.returncode is None or (rt.task and not rt.task.done()) for rt in running)
        if incomplete:
            raise RuntimeError("Background task shutdown incomplete: startup, process, recording or cleanup exit unconfirmed")

    # ------------------------------------------------------------------ public API (called by MCP / REST)

    async def start_task(
        self,
        *,
        session_id: str,
        command: str,
        working_dir: str,
        description: str | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        idle_timeout_seconds: int = IDLE_AFTER_OUTPUT_TIMEOUT_SECS,
        work_id: str | None = None,
        scope: McpScope | None = None,
        owned_context: OwnedTaskContext | None = None,
        parent_session: Session | None = None,
    ) -> BgTaskRecord:
        """Create the row, spawn the process, return immediately.

        Returns the BgTaskRecord *as it was at creation*. The
        orchestration task will update the row in the DB later; callers
        that need the latest state should re-fetch via get_task().
        """
        assert self._db is not None, "BgTaskManager not bound"
        session_mgr = self._session_mgr
        if session_mgr is not None and parent_session is None:
            parent_session = session_mgr.get_session(session_id, scope.user_id if scope is not None else None)
            if parent_session is None:
                raise SessionConfigurationError("Session not found", 404)
        def require_run() -> None:
            try:
                require_live_scope(scope, session_id)
            except ValueError as exc:
                raise BgTaskError(str(exc)) from exc

        require_run()
        if scope is not None:
            work_id = scope.work_id
            if owned_context is None:
                raise BgTaskError("The original request context is required")
        if owned_context is None:
            # A separately authenticated internal API action is a fresh root,
            # never a guess at the session's latest model request.
            binding = await self._db.get_session_binding(session_id)
            if binding is None:
                raise BgTaskError("Background task session no longer exists")
            parent = await capture_entry(SimpleNamespace(
                id=session_id, user_id=binding["user_id"], agent_id=binding["agent_id"],
                _next_message_seq=await self._db.next_message_sequence(session_id),
            ), None, prompt=command)
            owned_context = derive(parent, command)
        if owned_context.return_binding.reference.session_id != session_id:
            raise BgTaskError("Background task request belongs to a different session")
        if scope is not None and owned_context.return_binding.reference.user_id != scope.user_id:
            raise BgTaskError("Background task request belongs to a different account")
        if (scope is not None or work_id is not None) and owned_context.return_binding.work_id != work_id:
            raise BgTaskError("Background task request belongs to a different work")
        from .wiki.tasks import confirm_selection

        await confirm_selection(command, owned_context.execution)
        require_run()
        work_id = owned_context.return_binding.work_id
        if not work_is_open(work_id):
            raise BgTaskError("Delegated work is closed")
        try:
            limits = BgTaskLimits(
                idle_timeout_seconds=idle_timeout_seconds,
                timeout_seconds=timeout_seconds,
            )
        except ValidationError as exc:
            raise BgTaskError(
                "idle_timeout_seconds must be a non-negative integer; "
                "timeout_seconds must be a positive integer"
            ) from exc
        task_id = _short_id()
        started_at = _now_iso()
        started_monotonic = time.monotonic()
        deadline = started_monotonic + limits.timeout_seconds
        record = BgTaskRecord(
            id=task_id,
            session_id=session_id,
            command=command,
            description=description,
            working_dir=working_dir,
            status="running",
            exit_code=None,
            stdout="",
            stderr="",
            truncated=False,
            started_at=started_at,
            completed_at=None,
            idle_timeout_seconds=limits.idle_timeout_seconds,
            timeout_seconds=limits.timeout_seconds,
            work_id=work_id,
            knowledge_context=encode(owned_context),
            _return_attempt_id=owned_context.return_binding.attempt_id,
            _caller=owned_context.return_binding.reference,
        )
        if session_mgr is not None:
            assert parent_session is not None
            session_mgr.require_independent_session_admission(parent_session)
        if self._shutting_down:
            raise BgTaskError("Background task manager is shutting down")
        if session_id in self._closed_sessions:
            raise BgTaskError("Background task session admission is closed")
        reservation = _StartingTask(
            task_id, work_id, session_id, owned_context.return_binding.reference,
            account_launch_in_delegate=scope is None and parent_session is not None and parent_session.origin == "delegation",
            owner=asyncio.current_task(),
        )
        self._starting[task_id] = reservation

        # Model calls already share the invoking request's write lease. An
        # account action is an independent writer, even in the same session.
        if scope is None and session_mgr is not None and session_mgr._application_manager is not None:
            from .app_backends import BackendPauseError
            from .applications import ApplicationError

            assert parent_session is not None
            try:
                await session_mgr._application_manager.admit_background_write(parent_session, reservation.caller)
                session_mgr.require_independent_session_admission(parent_session)
            except BaseException as exc:
                # Neither a row nor a launch exists at this boundary.
                self._starting.pop(task_id)
                reservation.handoff.set_result(None)
                self._notify_work_retired(work_id)
                if isinstance(exc, (ApplicationError, BackendPauseError)):
                    raise SessionConfigurationError(str(exc), 409) from exc
                raise

        def startup_outcome() -> tuple[str, str]:
            reason = reservation.stop_reason or "startup_failed"
            status = ("cancelled" if reason in {"user_cancel", "work_cancelled"}
                      else "interrupted" if reason == "server_shutdown" else "failed")
            return status, reason

        async def reap_aborted_start(spawn: asyncio.Task[asyncio.subprocess.Process | None] | None) -> None:
            diagnostic = ""
            abandoned = None
            if spawn is not None:
                try:
                    abandoned = await await_owned_task(spawn)
                except Exception as error:
                    # Only this completed original launch proves no process was
                    # created. Its error remains diagnostic, not an exit failure.
                    diagnostic = exception_diagnostic(error)
                    logger.error("Background task %s startup failed\n%s", task_id, diagnostic)
            if abandoned is not None:
                running = _RunningTask(record, abandoned, limits, started_monotonic,
                                       self._publications.create_scope(task_id))
                reservation.running = running
                await self._terminate_proc(running, reason=reservation.stop_reason or "startup_failed")
                if running.termination is not None:
                    await await_owned_task(running.termination)
                if not running.group_retired:
                    raise BgTaskError(f"aborted bg startup {task_id} group exit unconfirmed")
                async with asyncio.timeout(_STARTUP_DRAIN_SECONDS):
                    await drain_process_pipes(abandoned)
                self._confirm_writer_exit(running)
                if not running.writer_retired:
                    raise BgTaskError(f"aborted bg startup {task_id} leader exit unconfirmed")
            status, reason = startup_outcome()
            reservation.terminal_fields = dict(status=status, completed_at=_now_iso(), stop_reason=reason, stderr=diagnostic)
            if abandoned is None:
                self._notify_work_retired(work_id)
            await self._record_aborted_start(reservation)

        def compensate_start(spawn: asyncio.Task[asyncio.subprocess.Process | None] | None) -> asyncio.Task[None]:
            # None is supplied only by the pre-OS handler below, before any
            # spawn was scheduled. Both phases retain terminal-write ownership.
            cleanup = self._own_startup_cleanup(reservation, reap_aborted_start(spawn))
            reservation.owner = None
            reservation.handoff.set_result(None)
            return cleanup

        # Capture and commit ownership before any OS process can execute.
        # A failed/uncertain commit never falls through to process creation.
        try:
            application = await self._db.create_bg_task(
                task_id=task_id, session_id=session_id, command=command,
                description=description, working_dir=working_dir, started_at=started_at,
                idle_timeout_seconds=limits.idle_timeout_seconds,
                timeout_seconds=limits.timeout_seconds, work_id=work_id,
                knowledge_context=record.knowledge_context,
                before_commit=require_run if scope is not None else None,
            )
            if application is not None:
                app_id, app_dir = application
                directory = writer_directory(self._db.installation_runtime, app_id, app_dir)
                reservation.handle = WriterHandle(directory / "bg", app_id, "bg", task_id,
                                                  session_mgr._git_writer_scope if session_mgr else None)
        except BaseException:
            await await_owned_task(compensate_start(None))
            raise

        # Spawn through /bin/sh -c so the model can use shell syntax
        # (pipes, redirects, &&) — same trust model as the SDK's Bash
        # tool. working_dir confines blast radius the same way.
        async def spawn_process() -> asyncio.subprocess.Process | None:
            if self._shutting_down or reservation.stop_reason:
                return None
            if session_mgr is not None:
                reservation.preflight_waiter = asyncio.current_task()
                try:
                    async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                        await session_mgr.await_session_deletion_preflight(session_id)
                except TimeoutError:
                    # Work may have closed before its BG cancellation arrived.
                    # Use the same admission checks when the wait uses up the budget.
                    pass
                except asyncio.CancelledError:
                    return None
                finally:
                    reservation.preflight_waiter = None
            if session_id in self._closed_sessions or not work_is_open(work_id):
                reservation.stop_reason = reservation.stop_reason or "work_cancelled"
            if self._shutting_down or reservation.stop_reason:
                return None
            # The committed startup still owns compensation. Once launched,
            # an ordinary background task can outlive its requesting turn.
            try:
                require_run()
            except BgTaskError:
                reservation.stop_reason = "work_cancelled"
                return None
            if time.monotonic() >= deadline:
                reservation.stop_reason = "total_timeout"
                return None
            launch = reservation.handle.spawn if reservation.handle else asyncio.create_subprocess_exec
            return await launch(
                "/bin/sh",
                "-c",
                command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=working_dir,
                env=dict(child_environment(os.environ, backend="background")),
                start_new_session=True,  # isolate process group so we can SIGTERM cleanly
            )

        spawn = asyncio.create_task(spawn_process())
        try:
            proc = await await_owned_task(spawn)
        except asyncio.CancelledError:
            # Cancellation only withdraws this observer. Original compensation
            # owns the pending spawn, group, pipes and terminal commit.
            reservation.cancel_preflight_wait()
            compensate_start(spawn)
            raise
        except Exception as e:
            await await_owned_task(compensate_start(spawn))
            raise BgTaskError(f"failed to spawn bg task: {e}") from e

        if proc is None:
            await await_owned_task(compensate_start(spawn))
            if reservation.stop_reason == "total_timeout":
                raise BgTaskError("Background task total timeout elapsed before process launch")
            raise BgTaskError("Background task admission closed before process launch")

        creation = replace(record)
        rt = _RunningTask(record, proc, limits, started_monotonic, self._publications.create_scope(task_id))
        rt.account_launch_in_delegate = reservation.account_launch_in_delegate
        rt.handle = reservation.handle
        reservation.running = rt
        self._running[task_id] = rt
        rt.task = asyncio.create_task(self._run_task(rt), name=f"bg-task-{task_id}")
        rt.task.add_done_callback(self._orchestration_done)
        self._starting.pop(task_id, None)
        reservation.owner = None
        reservation.handoff.set_result(None)
        # The process is supervised from spawn, independently of listeners.
        try:
            if reservation.stop_reason or not work_is_open(work_id):
                await self._terminate_proc(rt, reason=reservation.stop_reason or "work_cancelled")
            await self._broadcast(rt, {
                "type": "bg_started", "session_id": session_id,
                "task_id": task_id, "command": command, "description": description,
                "started_at": started_at, **limits.model_dump(),
                "work_id": work_id,
            })
        except Exception:
            logger.exception("bg_started broadcast failed for %s", task_id)
        finally:
            rt.started_notice.set()
        return creation

    async def cancel_task(self, task_id: str) -> bool:
        """Initiate/join cancellation of an original startup or running task."""
        starting = self._starting.get(task_id)
        if starting is not None:
            starting.request_stop("user_cancel")
            if starting.running is not None:
                await self._terminate_proc(starting.running, reason="user_cancel")
            owner = starting.owner
            if owner is not None and owner is not asyncio.current_task() and not owner.done() and not owner.cancelling():
                owner.cancel()
            return True
        rt = self._running.get(task_id)
        if rt is None:
            return False
        signalled = await self._terminate_proc(rt, reason="user_cancel")
        self._resume_settlement(rt)
        return signalled

    async def cancel_work(self, work_id: str) -> None:
        """Retire captured processes and startup reservations owned by a round."""
        starting = [item for item in self._starting.values() if item.work_id == work_id]
        running = [item for item in self._running.values() if item.record.work_id == work_id]
        await self._retire_captured(starting, running)

    def close_session(self, session_id: str) -> None:
        """Seal startup before a session loses its resource relationship."""
        self._closed_sessions.add(session_id)
        for rt in self._running.values():
            if rt.record.session_id == session_id:
                rt.record._return_retry.stop("The original session is closing")

    def reopen_session(self, session_id: str) -> None:
        self._closed_sessions.discard(session_id)

    async def retire_session(self, session_id: str) -> None:
        self.close_session(session_id)
        await self._retire_captured(
            [item for item in self._starting.values() if item.session_id == session_id],
            [item for item in self._running.values() if item.record.session_id == session_id],
        )

    async def _retire_captured(
        self, starting: list[_StartingTask], running: list[_RunningTask],
    ) -> None:
        for item in starting:
            item.request_stop("work_cancelled")
        # A cancelled request may have handed its not-yet-returned process to
        # compensating cleanup. Keep that exact reservation until handoff ends.
        await asyncio.gather(*(asyncio.shield(item.handoff) for item in starting))
        running.extend(item.running for item in starting if item.running is not None)
        captured = set(running)
        for task in captured:
            task.publication.release()
        for item in starting:
            self._resume_startup_recording(item)
        # Stop every captured process before joining. A failed compensation or
        # terminal recording must not skip another process or its original task.
        results: list[object] = list(await asyncio.gather(
            *(self._terminate_proc(task, reason="work_cancelled") for task in captured),
            return_exceptions=True,
        ))
        for task in captured:
            self._resume_settlement(task)
        results.extend(await asyncio.gather(
            *(asyncio.shield(item.cleanup) for item in starting if item.cleanup is not None),
            *(asyncio.shield(task.task) for task in captured if task.task is not None),
            return_exceptions=True,
        ))
        errors = [result for result in results if isinstance(result, BaseException)]
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Original background resource retirement failed", errors)

    async def list_task_summaries(self, session_id: str) -> list[dict[str, Any]]:
        assert self._db is not None
        return await self._db.list_bg_task_summaries(session_id)

    async def get_task_summary(self, session_id: str, task_id: str) -> dict[str, Any] | None:
        assert self._db is not None
        return await self._db.get_bg_task_summary(session_id, task_id)

    async def list_tasks(self, session_id: str) -> list[BgTaskRecord]:
        assert self._db is not None
        rows = await self._db.list_bg_tasks_for_session(session_id)
        return [
            BgTaskRecord(
                id=r["id"],
                session_id=r["session_id"],
                command=r["command"],
                description=r["description"],
                working_dir=r["working_dir"],
                status=r["status"],
                exit_code=r["exit_code"],
                stdout=r["stdout"],
                stderr=r["stderr"],
                truncated=r["truncated"],
                started_at=r["started_at"],
                completed_at=r["completed_at"],
                idle_timeout_seconds=r["idle_timeout_seconds"],
                timeout_seconds=r["timeout_seconds"],
                stop_reason=r["stop_reason"],
                work_id=r["work_id"],
                knowledge_context=r["knowledge_context"],
                delivery_disposition=r["delivery_disposition"],
                delivery_error=r["delivery_error"],
            )
            for r in rows
        ]

    async def get_task(self, task_id: str) -> BgTaskRecord | None:
        assert self._db is not None
        r = await self._db.get_bg_task(task_id)
        if r is None:
            return None
        return BgTaskRecord(
            id=r["id"],
            session_id=r["session_id"],
            command=r["command"],
            description=r["description"],
            working_dir=r["working_dir"],
            status=r["status"],
            exit_code=r["exit_code"],
            stdout=r["stdout"],
            stderr=r["stderr"],
            truncated=r["truncated"],
            started_at=r["started_at"],
            completed_at=r["completed_at"],
            idle_timeout_seconds=r["idle_timeout_seconds"],
            timeout_seconds=r["timeout_seconds"],
            stop_reason=r["stop_reason"],
            work_id=r["work_id"],
            knowledge_context=r["knowledge_context"],
            delivery_disposition=r["delivery_disposition"],
            delivery_error=r["delivery_error"],
        )

    # ------------------------------------------------------------------ orchestration

    def _record(self, rt, *, ok: bool, error_code: str | None = None,
                duration_ms: float | None = None) -> None:
        from .monitor import Event, record

        record(Event(
            kind="bg_task",
            session_id=getattr(rt.record, "session_id", None),
            duration_ms=duration_ms,
            ok=ok,
            error_code=error_code,
            detail={"exit_code": getattr(rt.record, "exit_code", None)},
        ))

    async def _run_task(self, rt: _RunningTask) -> None:
        """Read stdout/stderr concurrently, enforce timeout, persist on exit."""
        assert self._db is not None
        proc = rt.proc
        timeout_seconds = rt.limits.timeout_seconds
        idle_timeout_seconds = rt.limits.idle_timeout_seconds

        # Tracks the wall-clock time of the most recent byte we read
        # on either stdio pipe. Read by the idle watchdog below to
        # decide whether the command has gone quiet for too long. We
        # set `first_byte_seen` on the first byte so commands that
        # legitimately produce no output (e.g. `sleep 300`) are not
        # killed by the idle rule.
        last_byte_at = time.monotonic()
        first_byte_seen = False

        # Track truncation on rt directly — the reader fires concurrently,
        # may be cancelled mid-flight, and we'd lose a local return value
        # in those paths. Setting on rt is the load-bearing channel.
        async def reader(stream, buf: bytearray, which: str) -> None:
            nonlocal last_byte_at, first_byte_seen
            while True:
                # Read in chunks so we can keep buf bounded without
                # waiting for EOF. 8 KB is the typical pipe block size.
                chunk = await stream.read(8192)
                if not chunk:
                    return
                buf.extend(chunk)
                last_byte_at = time.monotonic()
                first_byte_seen = True
                if len(buf) > MAX_STREAM_BYTES:
                    # Drop the oldest bytes; keep the tail.
                    drop = len(buf) - MAX_STREAM_BYTES
                    del buf[:drop]
                    if which == "stdout":
                        rt.stdout_truncated = True
                    else:
                        rt.stderr_truncated = True

        readers = [
            asyncio.create_task(reader(proc.stdout, rt.stdout_buf, "stdout")),
            asyncio.create_task(reader(proc.stderr, rt.stderr_buf, "stderr")),
        ]

        # The default remains first output followed by 60s of silence on
        # BOTH streams. A caller can explicitly select a longer interval or
        # disable this check for a task with legitimate quiet phases.
        async def idle_watchdog() -> None:
            tick = min(IDLE_CHECK_INTERVAL_SECS, max(0.05, idle_timeout_seconds / 4))
            while True:
                await asyncio.sleep(tick)
                if not first_byte_seen:
                    # The command may legitimately be quiet (e.g.
                    # `sleep 60` with no output). Don't apply the
                    # idle rule until we've seen at least one byte.
                    continue
                idle_for = time.monotonic() - last_byte_at
                if idle_for > idle_timeout_seconds:
                    logger.warning(
                        "bg task %s: idle watchdog tripped — proc silent "
                        "for %.1fs after producing output (>%.0fs threshold), "
                        "SIGTERMing pgid",
                        rt.record.id, idle_for, idle_timeout_seconds,
                    )
                    await self._terminate_proc(rt, reason="idle_timeout")
                    return

        idle_task = asyncio.create_task(
            idle_watchdog(), name=f"bg-{rt.record.id}-idle-watchdog"
        ) if idle_timeout_seconds > 0 else None

        timed_out = False
        async def process_and_output() -> None:
            await proc.wait()
            await asyncio.gather(*readers)

        completion = asyncio.create_task(process_and_output(), name=f"bg-{rt.record.id}-completion")
        try:
            try:
                remaining = max(0.0, timeout_seconds - (time.monotonic() - rt.started_monotonic))
                await asyncio.wait_for(asyncio.shield(completion), timeout=remaining)
            except TimeoutError:
                timed_out = True
                logger.warning(
                    "bg task %s timed out after %ds", rt.record.id, timeout_seconds
                )
                await self._terminate_proc(rt, reason="total_timeout")
                try:
                    await asyncio.wait_for(asyncio.shield(completion), timeout=6.0)
                except TimeoutError:
                    pass

        except asyncio.CancelledError:
            # Shutdown path. Make sure proc is gone.
            await self._terminate_proc(rt, reason="server_shutdown")
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                pass
            raise

        finally:
            # A second cancellation must not skip a reader or lose the
            # command's terminal outcome before settlement has taken over.
            cancellation = None
            for task, label in (
                (idle_task, "idle watchdog"), (completion, "completion"),
                *((reader_task, "reader") for reader_task in readers),
            ):
                try:
                    await drain_cancelled(task, f"bg task {rt.record.id} {label}")
                except asyncio.CancelledError as error:
                    cancellation = cancellation or error

            # No command outcome is selected until the captured leader exits.
            # Shutdown can time out while retaining this original waiter.
            if proc.returncode is None:
                await proc.wait()

            # The reader set {stdout,stderr}_truncated when it had to
            # drop head bytes — finalize stamps a visible marker on
            # those streams so the model knows it's seeing the tail.
            stdout_bytes = _finalize_stream(rt.stdout_buf, rt.stdout_truncated)
            stderr_bytes = _finalize_stream(rt.stderr_buf, rt.stderr_truncated)

            exit_code = proc.returncode
            # Negative returncode == process was killed by signal
            # (|returncode| is the signal number). Tells us whether
            # we should distinguish "interrupted by an outside force"
            # from "the command itself ran and exited non-zero", since
            # those are very different user-facing things.
            killed_by_signal = exit_code is not None and exit_code < 0
            if rt.stop_reason is None and killed_by_signal:
                rt.stop_reason = "external_signal"
            if rt.stop_reason in {"user_cancel", "work_cancelled"}:
                status = "cancelled"
            elif rt.stop_reason in {"idle_timeout", "total_timeout"}:
                status = "failed"
            elif rt.stop_reason in {"server_shutdown", "external_signal"}:
                status = "interrupted"
            elif exit_code == 0:
                status = "completed"
            else:
                status = "failed"
                rt.stop_reason = "exit_nonzero"
            # Persistent breadcrumb — next time this fires, the log
            # tells us exactly which branch we hit and why.
            logger.info(
                "bg task %s terminal state: status=%s exit_code=%s "
                "timed_out=%s killed_by_signal=%s stop_reason=%s "
                "stdout_bytes=%d stderr_bytes=%d",
                rt.record.id, status, exit_code,
                timed_out, killed_by_signal, rt.stop_reason,
                len(stdout_bytes), len(stderr_bytes),
            )

            stdout_str = stdout_bytes.decode("utf-8", errors="replace")
            stderr_str = stderr_bytes.decode("utf-8", errors="replace")
            completed_at = _now_iso()
            truncated = rt.stdout_truncated or rt.stderr_truncated

            # Freeze the command's outcome before retiring descendants.
            # Later cancellation joins cleanup without relabelling success.
            rt.record.status = status
            rt.record.exit_code = exit_code
            rt.record.stdout = stdout_str
            rt.record.stderr = stderr_str
            rt.record.truncated = truncated
            rt.record.completed_at = completed_at
            rt.record.stop_reason = rt.stop_reason
            await self._settle_task(rt)
            if cancellation is not None:
                raise cancellation

    def _resume_settlement(self, rt: _RunningTask) -> None:
        """Retry failed retirement/recording/delivery, using the original result."""
        if rt.task is not None and rt.task.done() and rt.record.status != "running":
            if not rt.task.cancelled():
                error = rt.task.exception()
                if error is not None:
                    logger.error("Retrying bg settlement for %s\n%s", rt.record.id, exception_diagnostic(error))
            rt.task = asyncio.create_task(self._settle_task(rt), name=f"bg-settle-{rt.record.id}")
            rt.task.add_done_callback(self._orchestration_done)

    def _orchestration_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Background task settlement incomplete\n%s", exception_diagnostic(error))

    async def _settle_task(self, rt: _RunningTask) -> None:
        # Retirement precedes storage and notification, so a failed DB write
        # cannot abandon a writer and no ordinary completion returns early.
        await self._terminate_proc(rt, reason=None)
        if rt.termination is not None:
            await asyncio.shield(rt.termination)
        self._confirm_writer_exit(rt)
        if not rt.writer_retired:
            raise BgTaskError(f"Background task {rt.record.id} retirement unconfirmed")
        await self._publish_terminal(rt)
        self._running.pop(rt.record.id, None)

    def _cleanup_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is None:
            self._cleanup_tasks.discard(task)
        elif not task.cancelled():
            logger.error("Background cleanup failed", exc_info=task.exception())

    def _own_startup_cleanup(self, item: _StartingTask, operation: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(operation, name=f"bg-startup-cleanup-{item.task_id}")
        item.cleanup = task
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_done)
        return task

    async def _record_aborted_start(self, item: _StartingTask) -> None:
        assert self._db is not None and item.terminal_fields is not None
        await self._db.update_bg_task(item.task_id, **item.terminal_fields)
        # Only a returned process transferred its published handle to us.
        # A rejected launch may have collided with another writer's file.
        if item.running is not None and item.handle is not None:
            item.handle.retired()
        self._starting.pop(item.task_id)

    def _resume_startup_recording(self, item: _StartingTask) -> None:
        cleanup = item.cleanup
        if item.terminal_fields is None or cleanup is None or not cleanup.done():
            return
        if not cleanup.cancelled() and cleanup.exception() is None:
            return
        assert self._db is not None
        self._db.health.require_healthy()
        self._own_startup_cleanup(item, self._record_aborted_start(item))
        self._cleanup_tasks.discard(cleanup)

    async def _broadcast(self, rt: _RunningTask, event: dict[str, Any]) -> None:
        callback = self._broadcast_cb
        if callback is None:
            return

        await self._publications.publish(rt.publication, lambda: callback(event), required=False)

    async def _publish_terminal(self, rt: _RunningTask) -> None:
        assert self._db is not None
        if not rt.recorded:
            await self._db.update_bg_task(
                rt.record.id,
                status=rt.record.status,
                exit_code=rt.record.exit_code,
                stdout=rt.record.stdout,
                stderr=rt.record.stderr,
                truncated=rt.record.truncated,
                completed_at=rt.record.completed_at,
                stop_reason=rt.record.stop_reason,
            )
            rt.recorded = True
        if rt.handle is not None:
            rt.handle.retired()
            rt.handle = None

        # Preserve started/completed event order while allowing the
        # process and its watchdogs to run independently of notification.
        await rt.started_notice.wait()

        if not rt.notified:
            await self._broadcast(rt, {
                "type": "bg_completed",
                "session_id": rt.record.session_id,
                "task_id": rt.record.id,
                "status": rt.record.status,
                "exit_code": rt.record.exit_code,
                "truncated": rt.record.truncated,
                "completed_at": rt.record.completed_at,
                "idle_timeout_seconds": rt.record.idle_timeout_seconds,
                "timeout_seconds": rt.record.timeout_seconds,
                "stop_reason": rt.record.stop_reason,
                "work_id": rt.record.work_id,
            })
            rt.notified = True

        # Remember disposition before writing: settlement reentry may finish
        # that write or observe the original receipt, but cannot resubmit.
        await self._publish_delivery(rt)
        if rt.record.delivery_disposition == "stopped":
            return
        retry = rt.record._return_retry
        if self._shutting_down:
            retry.stop("Automatic return stopped during shutdown")
        if rt.record.session_id in self._closed_sessions:
            retry.stop("The original session is closing")
        while self._deliver_cb:
            observing = rt.record.delivery_disposition == "unknown"
            try:
                result = await self._deliver_cb(rt.record)
            except AdmissionIntegrityError as error:
                self._remember_delivery(rt, "stopped", error)
                await self._publish_delivery(rt)
                return
            except ServiceUnavailable:
                raise  # Authoritative storage failure forbids reconciliation.
            except SubmissionConflict as error:
                self._remember_delivery(rt, "stopped", error)
                await self._publish_delivery(rt)
                raise
            except (Exception, asyncio.CancelledError) as error:
                self._remember_delivery(rt, "unknown", error)
                await complete_cleanup(self._publish_delivery(rt))
                raise
            else:
                if isinstance(result, ReturnRefused):
                    # A later refusal cannot disprove an earlier uncertain
                    # acceptance. Only its original receipt can clear unknown.
                    if observing:
                        return
                    if result.retryable:
                        reason = await retry.wait(result, rt.record.work_id)
                        if reason is None:
                            continue
                        self._remember_delivery(rt, "stopped", BgTaskError(reason))
                    else:
                        self._remember_delivery(rt, "stopped", result.cause or BgTaskError(
                            f"Automatic return refused: {result.reason}; output retained in the task record",
                        ))
                elif isinstance(result, ReturnUnconfirmed):
                    self._remember_delivery(rt, "unknown", result.cause)
                    await self._publish_delivery(rt)
                    # Admission already reconciled the handoff once. Only an
                    # existing settlement reentry may observe this identity again.
                    return
                elif isinstance(result, SubmissionReceipt) and result.accepted:
                    rt.record.delivery_disposition = None
                    rt.record.delivery_error = None
                else:
                    raise TypeError("Background delivery must return an admission receipt, refusal or uncertainty")
                await self._publish_delivery(rt)
                return

    def _remember_delivery(
        self, rt: _RunningTask, disposition: Literal["stopped", "unknown"], error: BaseException,
    ) -> None:
        if rt.record.delivery_disposition is None:
            rt.record.delivery_disposition = disposition
            rt.record.delivery_error = safe_diagnostic(f"{type(error).__name__}: {error}")
        logger.warning("Background return diagnostic task=%s disposition=%s\n%s",
                       rt.record.id, rt.record.delivery_disposition, exception_diagnostic(error))

    async def _publish_delivery(self, rt: _RunningTask) -> None:
        assert self._db is not None
        diagnostic = (rt.record.delivery_disposition, rt.record.delivery_error)
        if diagnostic == rt.delivery_saved:
            return
        update = self._db.update_bg_task
        await record_return(lambda: update(
            rt.record.id, delivery_disposition=diagnostic[0], delivery_error=diagnostic[1],
        ))
        rt.delivery_saved = diagnostic
        await self._broadcast(rt, {
            "type": "bg_delivery", "session_id": rt.record.session_id, "task_id": rt.record.id,
            "delivery_disposition": diagnostic[0], "delivery_error": diagnostic[1],
        })

    async def _terminate_proc(self, rt: _RunningTask, *, reason: str | None) -> bool:
        """SIGTERM the whole process group; 5s grace; SIGKILL if needed.

        We spawned with start_new_session=True, so killing the group
        sweeps up any children the model's shell command forked off
        (e.g. `bash -c "long_running &"`).
        """
        if rt.group_retired:
            return False
        if rt.termination is not None:
            if not rt.termination.done():
                return True
            if not rt.termination.cancelled() and rt.termination.exception() is None:
                return False
            # The original owner retains failures until an explicit retry.
            self._cleanup_tasks.discard(rt.termination)
            rt.termination = None
        pgid = rt.pgid
        try:
            # The first stopping action owns the cause. A later cancel or
            # deadline cannot relabel a task already being terminated.
            # Audit trail: which path called the SIGTERM, and on what
            # task. Pairs with the terminal-state log line so the
            # forensics for an "exit -15" task are local to this file.
            logger.info(
                "bg task %s: SIGTERM pgid=%s stop_reason=%s",
                rt.record.id, pgid, reason,
            )
            os.killpg(pgid, signal.SIGTERM)
            if rt.record.status == "running" and rt.stop_reason is None:
                rt.stop_reason = reason
        except ProcessLookupError:
            rt.group_retired = True
            self._confirm_writer_exit(rt)
            if rt.record.status == "running" and reason in {"idle_timeout", "total_timeout"}:
                rt.stop_reason = reason
            return False
        except PermissionError:
            logger.exception("bg task %s: signal denied for pgid=%s", rt.record.id, pgid)
            if rt.record.status == "running" and reason in {"idle_timeout", "total_timeout"}:
                rt.stop_reason = reason
            return False
        # Don't await here — let the wait_for in _run_task notice the exit.
        # Schedule a SIGKILL fallback if the process resists SIGTERM.
        async def _kill_later() -> None:
            deadline = asyncio.get_running_loop().time() + _TERM_GRACE_SECONDS
            while True:
                if not await asyncio.to_thread(_group_exists, pgid):
                    rt.group_retired = True
                    self._confirm_writer_exit(rt)
                    return
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.05, remaining))
            # The shell may have exited while a descendant ignores TERM and
            # still holds the output pipes. Reap the captured GROUP, not the
            # shell's current pid/returncode (which no longer identifies it).
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                logger.exception("bg task %s: SIGKILL denied for pgid=%s", rt.record.id, pgid)
                raise
            # SIGKILL delivery is asynchronous. Ignore unreapable orphan
            # zombies, but retain ownership if any group member is still live.
            async with asyncio.timeout(1.0):
                while await asyncio.to_thread(_group_has_live_members_after_kill, pgid):
                    await asyncio.sleep(0.01)
            rt.group_retired = True
            self._confirm_writer_exit(rt)
        cleanup = asyncio.create_task(_kill_later(), name=f"bg-kill-{rt.record.id}")
        rt.termination = cleanup
        self._cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(self._cleanup_done)
        return True


class BgTaskError(Exception):
    """Raised by manager methods on user-fixable problems (bad working_dir,
    spawn failure). The MCP tool turns this into a text error the model
    can read and adjust."""


def _tail_excerpt(text: str, budget_bytes: int) -> tuple[str, bool]:
    """Return a UTF-8 tail excerpt bounded to `budget_bytes` (including marker)."""
    raw = text.encode("utf-8")
    if len(raw) <= budget_bytes:
        return text, False
    marker_bytes = _MODEL_EXCERPT_MARKER.encode("utf-8")
    keep = max(0, budget_bytes - len(marker_bytes))
    if keep == 0:
        return _MODEL_EXCERPT_MARKER.rstrip("\n"), True
    tail = raw[-keep:]
    # Drop leading UTF-8 continuation bytes so decoding stays clean.
    start = 0
    while start < len(tail) and (tail[start] & 0xC0) == 0x80:
        start += 1
    return _MODEL_EXCERPT_MARKER + tail[start:].decode("utf-8", errors="replace"), True


def _bounded_model_streams(stdout: str, stderr: str, budget: int = MAX_MODEL_OUTPUT_BYTES) -> tuple[str, str, bool]:
    """Bound combined stdout+stderr bytes for model prompt injection, favoring tails and stderr."""
    out_text = stdout.rstrip() if stdout else ""
    err_text = stderr.rstrip() if stderr else ""
    out_len = len(out_text.encode("utf-8"))
    err_len = len(err_text.encode("utf-8"))
    if out_len + err_len <= budget:
        return out_text, err_text, False
    if out_text and err_text:
        err_budget = min(err_len, budget // 2)
        out_budget = budget - err_budget
        if out_len < out_budget:
            err_budget = budget - out_len
            out_budget = out_len
        out_excerpt, out_cut = _tail_excerpt(out_text, out_budget)
        err_excerpt, err_cut = _tail_excerpt(err_text, err_budget)
        return out_excerpt, err_excerpt, out_cut or err_cut
    if out_text:
        out_excerpt, out_cut = _tail_excerpt(out_text, budget)
        return out_excerpt, "", out_cut
    err_excerpt, err_cut = _tail_excerpt(err_text, budget)
    return "", err_excerpt, err_cut


def render_delivery_prompt(rec: BgTaskRecord) -> str:
    """Synthesize the user-message text we inject into the session when
    a bg task completes. Format is chosen to be unambiguous to the
    model: explicit status line, clear sections, marked truncation.

    The model is taught (via the system prompt addendum in
    claude_code.py) that messages prefixed with "[bg-task-result]"
    are auto-injected, not user-typed."""
    lines: list[str] = []
    desc = f" ({rec.description})" if rec.description else ""
    lines.append(
        f"[bg-task-result] Background task `{rec.id}`{desc} finished with "
        f"status `{rec.status}` (exit code {rec.exit_code})."
    )
    lines.append(f"Limits: {describe_limits(rec.idle_timeout_seconds, rec.timeout_seconds)}.")
    if rec.stop_reason is not None:
        lines.append(f"Stop reason: {rec.stop_reason}.")
    # Show the literal command so the model has full context even if
    # the original tool_use is far up the chat history.
    lines.append("")
    lines.append("Command:")
    lines.append(f"  {shlex.quote(rec.command) if ' ' in rec.command else rec.command}")
    stdout_text, stderr_text, prompt_excerpted = _bounded_model_streams(rec.stdout, rec.stderr)
    if rec.truncated:
        lines.append("")
        lines.append("Note: output was truncated (head bytes dropped, tail preserved).")
    elif prompt_excerpted:
        lines.append("")
        lines.append(
            "Note: model prompt shows a compact tail excerpt; the UI retains up to 200 KiB per stream."
        )
    if stdout_text:
        lines.append("")
        lines.append("stdout:")
        lines.append("```")
        lines.append(stdout_text)
        lines.append("```")
    if stderr_text:
        lines.append("")
        lines.append("stderr:")
        lines.append("```")
        lines.append(stderr_text)
        lines.append("```")
    if not stdout_text and not stderr_text:
        lines.append("")
        lines.append("(no output)")
    lines.append("")
    lines.append(
        "Respond to the user with what you learned from this result. "
        "Don't re-quote the entire output — summarize. If this was an "
        "intermediate step toward a larger goal, continue with the next "
        "step."
    )
    return "\n".join(lines)


# Singleton
bg_task_manager = BgTaskManager()
