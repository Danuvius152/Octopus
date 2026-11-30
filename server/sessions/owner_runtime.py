"""One Session's execution decisions and the results of its captured I/O.

Only SessionOwner invokes the transition methods below. Resource operations
retain their results in the original task; their callbacks merely wake that
owner. A stream has one outstanding read, so publication backpressure reaches
the Harness producer rather than creating a second event buffer.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, cast

from .. import fork_helpers
from ..attachments import AttachmentUnavailable, validate_message_attachments
from ..config import settings
from ..context_models import ContextBinding, context_binding, context_target
from ..credential_bindings import CredentialBindingError
from ..db.base import DatabaseBusy
from ..db.schedules import OneShotFire
from ..db.sessions import TicketHandoffActivationClosed
from ..diagnostics import diagnostic_text, exception_diagnostic, safe_diagnostic
from ..fork_git import WorktreeChanged, require_rewind_worktree
from ..harness import Harness, HarnessCredential, HarnessEvent, HarnessRun, get_harness
from ..harness.driver import (
    AcpSessionTarget,
    InputDispatch,
    InputTarget,
    SteerNotAccepted,
)
from ..harness.events import HarnessDeadlineExceeded, HarnessPreparationError
from ..harness.model_settings import (
    ModelControlError,
    effective_settings,
    model_settings_for,
    validate_controls,
)
from ..large_prompts import spill_if_large
from ..models import (
    AttachmentMetadata,
    FinalAnswerRef,
    MessageContent,
    MessageRole,
    SessionStatus,
    TurnOutcome,
)
from ..session_operations import (
    CompactResult,
    HandoffIntent,
    TicketInstructionIntent,
    ticket_started_native_id,
)
from ..submission_models import NativeInputEvidence, new_native_input
from .base import (
    _MAX_PENDING_STEERS,
    TICKET_BATCH_ORIGINS,
    ActiveRun,
    BackendRetirement,
    ForkError,
    PendingInput,
    QueuedPrompt,
    Session,
    SessionRequest,
    _augment_prompt_with_attachments,
    logger,
)
from .client_submissions import (
    claim_input,
    load_pending_input,
    require_retired_writers,
    saved_context,
    validate_claimed_attachments,
)
from .commands import CorrelatedControl, _process_owned_command, current_interrupt
from .observation import AttemptResource
from .owner_questions import (
    BeginQuestionAttempt,
    CloseSessionQuestions,
    EndQuestionAttempt,
)
from .publication import Publication
from .runtime_types import (
    AdmissionIntegrityError,
    QuotaExceeded,
    SessionAdmissionBusy,
    SessionAdmissionClosed,
    SessionMailboxFull,
    SessionOwnerUnavailable,
    _Attempt,
    _Settlement,
    _Turn,
)
from .submission import RequestCompletion, SubmissionReceipt, TemporaryScheduleReceipt

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from ..knowledge import AdmittedRequest
    from ..mcp_identity import McpScope
    from ..wiki.tasks import WikiTask
    from .configuration import ConfigurationSnapshot
    from .handoff import HandoffPointers
    from .owner import SessionOwner


@dataclass(frozen=True)
class Submit:
    request: SessionRequest
    steerable: bool = False
    client_id: str | None = None
    attachments: tuple[dict[str, Any], ...] = ()
    recovery_of: str | None = None
    schedule: OneShotFire | None = None
    handoff: tuple[McpScope, HandoffPointers] | None = None
    return_parent: AdmittedRequest | None = None
    expected_backend: str | None = None


@dataclass(frozen=True)
class RegisterTicketBatch:
    scope: McpScope


@dataclass(frozen=True)
class FinishTicketBatch:
    scope: McpScope


@dataclass(frozen=True)
class StartTicketHandoff:
    scope: McpScope
    handoff_id: str
    request_id: str


@dataclass(frozen=True)
class ApplyTicketBatchInstruction:
    scope: McpScope
    message: str
    limit: bool
    progress_only: bool = False
    input_id: str | None = None


@dataclass(frozen=True)
class CommitBatchReturn:
    request_id: str
    attempt_id: str


@dataclass(frozen=True)
class Resume:
    resume_queue: bool = True


@dataclass(frozen=True)
class Interrupt:
    cause: Literal["user", "shutdown"] = "user"


@dataclass(frozen=True)
class CancelRequest:
    request_id: str
    cause: Literal["user", "shutdown"] = "user"
    pending_only: bool = False


@dataclass(frozen=True)
class Reset:
    pass


@dataclass(frozen=True)
class ReadContext:
    pass


@dataclass(frozen=True)
class UpdateConfiguration:
    fields: dict[str, Any]
    user_id: str | None
    snapshot: ConfigurationSnapshot | None
    preflight_error: ValueError | None


@dataclass(frozen=True)
class RecoveryDismissed:
    """The durable recovery row was already dismissed by its database owner."""

    client_id: str


@dataclass(frozen=True)
class CloseWork:
    work_id: str


@dataclass(frozen=True)
class WorkRetirement:
    resources: tuple[asyncio.Future[Any], ...]


@dataclass(frozen=True)
class RetireProcess:
    backend: HarnessRun
    reason: str = "process_ended"


@dataclass(frozen=True)
class RetireHeldProcess:
    backend: HarnessRun
    held_since: float


@dataclass(frozen=True)
class CloseExecution:
    reason: str
    reservation: object | None = None
    only_request_id: str | None = None
    only_empty_application: str | None = None


@dataclass(frozen=True)
class ReleaseApplication:
    """The application row was removed; retain the development conversation."""

    rewind_metadata: str | None


@dataclass(frozen=True)
class ReserveFork:
    reserve: bool


@dataclass(frozen=True)
class OwnForkProcess:
    backend: HarnessRun



@dataclass(frozen=True)
class ReleaseArchive:
    reservation: object


@dataclass(frozen=True)
class AutoArchive:
    operation: asyncio.Task[bool]


@dataclass(frozen=True)
class FinishAutoArchive:
    reservation: object
    revision: int
    retirement: asyncio.Task[None] | None


@dataclass(frozen=True)
class IdleEvent:
    backend: HarnessRun
    event: HarnessEvent
    request_id: str | None
    attempt_id: str | None
    run_lease_id: str | None
    work_id: str | None


@dataclass
class IdlePublication:
    """The original stdout reader's one accepted, not-yet-offered frame.

    The reader waits for this handoff, so it cannot produce a second frame.
    Resource retirement can cancel that waiter without cancelling the frame
    already captured by the owner or joining its calling subscriber.
    """

    original: IdleEvent
    frame: dict[str, Any]
    audience: str | None
    reply: asyncio.Future[bool] | None = None


RuntimeCommand = (Submit | Resume | Interrupt | CancelRequest | Reset | ReadContext | UpdateConfiguration | CloseWork | RetireProcess | RetireHeldProcess
                  | CloseExecution | ReleaseApplication | ReserveFork | OwnForkProcess | ReleaseArchive | AutoArchive | FinishAutoArchive
                  | IdleEvent | CorrelatedControl | RecoveryDismissed | RegisterTicketBatch | FinishTicketBatch | ApplyTicketBatchInstruction
                  | CommitBatchReturn | StartTicketHandoff)


@dataclass(frozen=True)
class _PreparedInput:
    attachments: tuple[AttachmentMetadata, ...]
    paths: tuple[str, ...]
    git_head: str | None
    git_clean: bool | None
    git_ignored_baseline: str | None


@dataclass(frozen=True)
class _PreparedRun:
    configured: Session
    agent: dict[str, Any] | None
    credential: HarnessCredential | None
    connectors: list[tuple[Any, Any]]
    backend: HarnessRun
    prompt: str
    context_binding: ContextBinding


@dataclass
class PreparationDiagnostic:
    """The original preparation retains its own credential, even on failure."""

    credential: HarnessCredential | None = None

    def format_exception(self, error: BaseException) -> str:
        return exception_diagnostic(error, secrets=(settings.auth_token, self.credential.secret if self.credential else ""))


@dataclass
class _Activity:
    """Observations belong to this operation, not to the shared attempt."""

    latest: float = 0.0
    consumed: float = 0.0

    def observe(self, timestamp: float | None = None) -> None:
        self.latest = max(self.latest, time.monotonic() if timestamp is None else timestamp)


@dataclass
class RuntimeReader:
    """The original reader's one offered frame, with captured provenance."""

    backend: HarnessRun
    request_id: str
    attempt_id: str
    run_lease_id: str | None
    work_id: str | None
    event: HarnessEvent | None = None
    ready: bool = False
    consumed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None

    async def read(self, stream: AsyncIterator[HarnessEvent], wake: Any) -> None:
        async for event in stream:
            if event.content is not None and not isinstance(event.content, str):
                # A malformed provider frame fails this captured stream, not
                # the owner which consumes normalized text from the Harness.
                raise TypeError(f"Invalid {event.type} content ({type(event.content).__name__}): {event.content!r}")
            self.consumed.clear()
            self.event, self.ready = event, True
            wake()
            await self.consumed.wait()

    def take(self) -> HarnessEvent:
        assert self.ready and self.event is not None
        event = self.event
        self.event, self.ready = None, False
        self.consumed.set()
        return event


@dataclass
class RuntimeDeadline:
    when: float | None = None
    expired: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None

    async def wait(self, wake: Any) -> None:
        while True:
            self.changed.clear()
            when = self.when
            if when is None:
                await self.changed.wait()
                continue
            try:
                async with asyncio.timeout(max(0, when - time.monotonic())):
                    await self.changed.wait()
            except TimeoutError:
                self.expired = True
                wake()
                await self.changed.wait()

    def cancel(self) -> None:
        if self.task is not None:
            self.task.cancel()


@dataclass
class Execution:
    request: SessionRequest
    settlement: _Settlement
    completed: asyncio.Future[None]
    retired: asyncio.Future[None]
    phase: Literal["claim", "input", "prepare", "resume", "start", "stream", "retire", "retry", "terminal"] = "claim"
    operation: asyncio.Task[Any] | None = None
    turn: _Turn | None = None
    attempt: _Attempt | None = None
    prepared: _PreparedRun | None = None
    deferred_return_input: _PreparedInput | None = None
    preparation_diagnostic: PreparationDiagnostic | None = None
    reader: RuntimeReader | None = None
    activity: _Activity | None = None
    activity_token: int | None = None
    deadline: RuntimeDeadline | None = None
    interrupted: bool = False
    human_message_claimed: bool = False
    stream_ended: bool = False
    start_ended: bool = False
    frames: deque[dict[str, Any]] = field(default_factory=deque)
    prefix: list[Publication] = field(default_factory=list)
    terminal: Publication | None = None
    retirement: asyncio.Task[None] | None = None
    publication_failed: bool = False
    input_changed: asyncio.Event = field(default_factory=asyncio.Event)
    inline_dispatch_states: dict[str, Literal["pending", "accepted", "rejected", "unknown"]] = field(default_factory=dict)
    committed_inline_proofs: deque[tuple[str, Literal["accepted", "rejected"]]] = field(default_factory=deque)
    input_history: asyncio.Task[tuple[str | None, bool, str | None]] | None = None
    input_history_dirty: bool = False
    completion_reason: Literal["expired", "handoff_authorization_changed"] | None = None

    def note_inline_dispatch(self, request_id: str, state: Literal["pending", "accepted", "rejected", "unknown"]) -> None:
        previous = self.inline_dispatch_states.get(request_id)
        if previous == "accepted" or previous == "rejected":
            if (state == "accepted" or state == "rejected") and previous != state:
                raise ValueError("Inline input acceptance evidence conflicts")
        elif previous is None or state != "pending":
            self.inline_dispatch_states[request_id] = state

    def apply_inline_proofs(self) -> None:
        while self.committed_inline_proofs:
            self.note_inline_dispatch(*self.committed_inline_proofs.popleft())

    def format_exception(self, error: BaseException) -> str:
        backend = self.attempt.backend if self.attempt is not None else None
        diagnostic = self.preparation_diagnostic
        detail = backend.format_exception(error) if backend is not None else exception_diagnostic(error)
        credential = self.prepared.credential if self.prepared is not None else diagnostic.credential if diagnostic is not None else None
        return diagnostic_text(detail, secrets=(settings.auth_token, credential.secret if credential else ""))

    def has_unwritten_batch_return(self) -> bool:
        return self.request.batch_return and (
            self.phase in {"claim", "input"} or self.deferred_return_input is not None
        )


@dataclass
class _Steer:
    request: QueuedPrompt
    execution: Execution
    backend: HarnessRun
    previous: Any
    prepared: asyncio.Task[Any]
    target: InputTarget | None = None
    write: asyncio.Task[InputDispatch | None] | None = None
    # The I/O task owns this monotonic observation. A task cancelled before
    # entry proves the native writer never ran, even without a send marker.
    write_entered: bool = False
    message: MessageContent | None = None
    seq: int | None = None
    merged: Any = None
    wiki_task_id: str | None = None
    previous_wiki_task: WikiTask | None = None
    installed_wiki_task: WikiTask | None = None


def capture_configuration(session: Session) -> Session:
    """Capture configuration without retaining live maps, locks or run state."""
    return Session(
        id=session.id, name=session.name, working_dir=session.working_dir,
        claude_session_id=session.claude_session_id, credential_id=session.credential_id,
        agent_id=session.agent_id, origin=session.origin, backend=session.backend,
        model=session.model, reasoning_effort=session.reasoning_effort,
        service_tier=session.service_tier, defaults_source=session.defaults_source, user_id=session.user_id,
        parent_session_id=session.parent_session_id, app_id=session.app_id,
        forked_from_session_id=session.forked_from_session_id, fork_after_seq=session.fork_after_seq,
        fork_needs_replay=session.fork_needs_replay, fork_metadata=session.fork_metadata,
        _run=ActiveRun(knowledge_context=session._run.knowledge_context,
                       wiki_task_id=session._run.wiki_task_id, wiki_mode=session._run.wiki_mode,
                       settlement=replace(session._run.settlement) if session._run.settlement is not None else None),
    )


class OwnerRuntime:
    def __init__(self, owner: SessionOwner) -> None:
        self.owner = owner
        self.current: Execution | None = None
        self.steer: _Steer | None = None
        self.dispatch_notice: dict[str, Any] | None = None
        self.status_notice: dict[str, Any] | None = None
        self.context_notice: dict[str, Any] | None = None
        self._idle_action: asyncio.Task[Any] | None = None
        self._auto_archive_operation: asyncio.Task[bool] | None = None
        self._idle_publication: IdlePublication | None = None

    @property
    def busy(self) -> bool:
        return self.current is not None or bool(self.owner.session._run.retirements)

    @property
    def idle(self) -> bool:
        return (not self.busy and self.steer is None and self.dispatch_notice is None
                and self.status_notice is None and self.context_notice is None and self._idle_action is None
                and self._auto_archive_operation is None and self._idle_publication is None)

    def task(self, operation: Any, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(operation, name=name)
        # A result is retained in this exact task until the owner consumes it.
        task.add_done_callback(lambda _done: self.owner.wake())
        return task

    def native_control_matches(self, command: RuntimeCommand) -> bool:
        execution = self.current
        if execution is None or execution.attempt is None:
            return False
        return bool(execution.attempt.backend.captures_retirement_output and (
            isinstance(command, Interrupt)
            or isinstance(command, CancelRequest) and not command.pending_only
            and command.request_id == execution.request.request_id
            or isinstance(command, CorrelatedControl)
            and current_interrupt(self.owner.manager, self.owner.session, command.data, command.user_id)))

    def freeze_native_control(self, command: RuntimeCommand) -> None:
        """An accepted, validated Stop seals resource writes before storage I/O.

        Product settlement remains the serialized command's responsibility.
        This changes only the original host's send/retirement boundary.
        """
        if not self.native_control_matches(command):
            return
        execution = self.current
        assert execution is not None and execution.attempt is not None
        backend = execution.attempt.backend
        if backend.native_end_reason == "process_ended":
            backend.native_end_reason = "service_shutdown" if getattr(command, "cause", "user") == "shutdown" else "user_stop"
        backend.retire()

    def changed(self) -> None:
        self.dispatch_notice = self.owner.manager._dispatch_event(self.owner.session)
        self.owner.wake()

    def context_changed(self) -> None:
        session = self.owner.session
        self.context_notice = {"type": "context_state", "session_id": session.id,
                               "generation": self.owner.manager._dispatch_generation,
                               "context_state": session.context_state.model_dump() if session.context_state else None}
        self.owner.wake()

    def notify_status(self, value: SessionStatus) -> None:
        session = self.owner.session
        session.status = value
        self.status_notice = {"type": "status", "session_id": session.id, "status": value.value,
                              "operation": self.current.request.operation if self.current is not None else None}

    def _clear_replaced_ticket_batch(self) -> None:
        session, execution = self.owner.session, self.current
        batch = session._ticket_batch_request_id
        if (batch is not None and execution is not None and execution.human_message_claimed
                and batch != execution.request.request_id):
            session._ticket_batch_request_id = None

    def can_handle(self, command: RuntimeCommand) -> bool:
        if isinstance(command, IdleEvent):
            return self._idle_publication is None
        return True

    async def handle(self, command: RuntimeCommand) -> Any:
        session, manager = self.owner.session, self.owner.manager
        if isinstance(command, ReadContext):
            return await manager._read_context_owned(session)
        if isinstance(command, UpdateConfiguration):
            from .configuration import SessionConfigurationError

            try:
                async with manager._configuration_boundary(session):
                    return await manager._save_session_configuration(
                        session.id, command.fields, command.user_id, command.snapshot, command.preflight_error,
                    )
            except DatabaseBusy as error:
                manager.input_database().health.require_healthy()
                raise SessionConfigurationError("Storage is busy. Try saving again shortly.", 503) from error
            except sqlite3.IntegrityError as error:
                manager.input_database().health.require_healthy()
                raise SessionConfigurationError(
                    "The conversation settings were not saved.", 500, code="configuration_not_saved",
                ) from error
        if isinstance(command, Submit):
            try:
                return await self._submit(command)
            except DatabaseBusy as error:
                if command.schedule is None:
                    raise
                manager.input_database().health.require_healthy()
                raise SessionAdmissionBusy("Schedule admission is waiting for storage") from error
        if isinstance(command, ApplyTicketBatchInstruction):
            return await self._apply_ticket_batch_instruction(command)
        if isinstance(command, StartTicketHandoff):
            from ..knowledge import capture

            execution = self.current

            def require_live() -> None:
                caller = capture(session, command.scope, prompt="")
                if (execution is None or self.current is not execution or caller.reference.request_id != command.request_id
                        or execution.request.source != "handoff" or execution.request.delivery_id != command.handoff_id
                        or execution.interrupted or execution.settlement.outcome is not None or session._dispatch_paused):
                    raise ValueError("The handoff's original execution is no longer active")

            require_live()
            assert execution is not None
            attempt_id = execution.settlement.attempt_id
            if attempt_id is None:
                raise ValueError("The handoff has not entered its native input path")
            return await manager.input_database().record_handoff_start(
                session.id, session.user_id, command.handoff_id, command.request_id, attempt_id, manager._dispatch_generation,
                require_live=require_live,
            )
        if isinstance(command, CommitBatchReturn):
            execution = self.current
            if (execution is None or execution.request.request_id != command.request_id
                    or execution.settlement.attempt_id != command.attempt_id):
                raise SessionAdmissionClosed("The original ticket return no longer has input authority")
            await self._commit_batch_return(execution)
            return None
        if isinstance(command, (RegisterTicketBatch, FinishTicketBatch)):
            from ..knowledge import capture

            parent = capture(session, command.scope, prompt="")
            origin = parent.context.origin
            database = manager.input_database()
            if (session.origin not in TICKET_BATCH_ORIGINS or self.current is None
                    or self.current.request.request_id != parent.reference.request_id
                    or self.current.interrupted or session._dispatch_paused
                    or origin.session_id != session.id or origin.user_id != session.user_id):
                raise ValueError("Control the batch from its current human authorization in the main chat")
            if (session.backend == "antigravity-cli" and (session._steer_queue or self.steer is not None
                    or "pending" in self.current.inline_dispatch_states.values())):
                raise ValueError("Wait for pending human input before changing the ticket batch")
            if await database.handoff_human_executions(session.id, origin.request_id) is None:
                raise ValueError("Control the batch from its current human authorization in the main chat")
            if isinstance(command, FinishTicketBatch):
                return await self._finish_ticket_batch(origin.request_id)
            if not await database.register_ticket_batch(session.id, origin.request_id):
                raise ValueError("The ticket batch is finishing or stopped. Further tickets require a new human request")
            session._ticket_batch_request_id = origin.request_id
            return {"state": "registered", "original_request_id": origin.request_id}
        if isinstance(command, RecoveryDismissed):
            self.changed()
            return True
        if isinstance(command, Resume):
            if session._pending_queue:
                manager._check_turn_quota(session)
            if command.resume_queue:
                session._dispatch_paused = False
            self.changed()
            return True
        if isinstance(command, Interrupt):
            session._dispatch_paused = True
            for request in (*session._pending_queue, *session._steer_queue):
                request.priority = False
            retain = not (self.current is not None
                          and (self.current.request.source == "handoff" or self.current.request.batch_return))
            self._clear_replaced_ticket_batch()
            batch_request_id = None
            if command.cause == "user":
                batch_request_id = session._ticket_batch_request_id
                if batch_request_id is None and self.current is not None:
                    batch_request_id = self.current.request.ticket_batch_candidate_for
                if batch_request_id is None:
                    batch_request_id = next((item.ticket_batch_candidate_for for item in reversed(session._pending_queue)
                                             if item.ticket_batch_candidate_for is not None), None)
            interrupted = await self._interrupt(command.cause, retain_unstarted=retain, batch_request_id=batch_request_id)
            await self._withdraw_batch_work(withdraw_returns=True)
            for compact_pending in tuple(session._pending_queue):
                if compact_pending.operation == "compact":
                    session._pending_queue.remove(compact_pending)
                    await self.complete(compact_pending, reason="withdrawn")
            # A queued unattended solver has one opportunity, bounded by Stop.
            # Settle its original input; the child observes that same receipt.
            for queued_input in tuple(session._pending_queue):
                if queued_input.source != "delegation":
                    continue
                question_return = await load_pending_input(manager, session.id, queued_input)
                if self._unattended_question_return(question_return):
                    session._pending_queue.remove(queued_input)
                    await self.complete(question_return, reason="expired")
            return interrupted
        if isinstance(command, CancelRequest):
            removed = [item for item in (*session._pending_queue, *session._steer_queue)
                       if item.request_id == command.request_id and (not command.pending_only or item.operation == "compact")]
            if command.pending_only and not removed:
                return False, None
            session._pending_queue[:] = [item for item in session._pending_queue if item not in removed]
            session._steer_queue[:] = [item for item in session._steer_queue if item not in removed]
            for request in removed:
                await self.complete(request, reason="shutdown" if command.cause == "shutdown" else "withdrawn")
            if not command.pending_only and self.current is not None and self.current.request.request_id == command.request_id:
                original = self.current
                await self._interrupt(command.cause)
                return True, original.retired
            self.changed()
            return bool(removed), None
        if isinstance(command, CloseWork):
            captured = self.current if self.current is not None and self.current.request.work_id == command.work_id else None
            removed = [item for item in (*session._pending_queue, *session._steer_queue)
                       if item.work_id == command.work_id]
            session._pending_queue[:] = [item for item in session._pending_queue if item not in removed]
            session._steer_queue[:] = [item for item in session._steer_queue if item not in removed]
            for request in removed:
                await self.complete(request, reason="withdrawn")
            steer = self.steer if self.steer is not None and self.steer.request.work_id == command.work_id else None
            if self.current is not None and self.current.request.work_id == command.work_id:
                await self._interrupt("user", code="work_cancelled", message="(delegated work cancelled)")
            backend = session._run.backend
            if backend is not None and backend.work_id == command.work_id:
                self.retire(backend, "work_cancelled")
            self.changed()
            resources: tuple[asyncio.Future[Any], ...] = (
                (captured.retired,) if captured is not None else ()
            ) + tuple(resource.task for resource in session._run.retirements.values()
                      if resource.backend.work_id == command.work_id) + (
                (asyncio.gather(
                    steer.prepared, *((steer.write,) if steer.write is not None else ()),
                    return_exceptions=True,
                ),) if steer is not None else ()
            )
            # The original Owner classifies an uncertain input write. Work
            # retirement only joins its I/O; that input error cannot stop a
            # different work's active request or poison cancellation drain.
            return WorkRetirement(resources)
        if isinstance(command, (Reset, CloseExecution)):
            if isinstance(command, CloseExecution):
                if command.reason == "archived" and manager.session_deleting(session.id):
                    raise ValueError(f"Session {session.id} is being deleted")
                if command.only_empty_application is not None:
                    # The original Owner serializes this proof with Submit.
                    # Once closed, no later input can race session deletion.
                    if (session.origin != "application" or session.app_id != command.only_empty_application
                            or self.current is not None or session._pending_queue or session._steer_queue
                            or await manager.input_database().session_has_inputs(session.id)):
                        return False
                if command.reason == "application_deleted":
                    # A conflicting lifecycle operation still owns its resources,
                    # but unfinished application deletion already forbids dispatch.
                    session._admission_closed = True
                    session._dispatch_paused = True
                if (session._forking and command.reason in {"archived", "deleted", "application_deleted"}
                        or command.reason in {"deleted", "application_deleted"} and session._archive_reservation is not None):
                    self.changed()
                    raise ForkError("A fork or archive is still using this session; retry deletion when it completes",
                                    reason="session_lifecycle_busy", status_code=409)
                if not self.can_close_request(command.only_request_id):
                    return False
                if command.reservation is not None:
                    if session._archive_reservation is not None or session._admission_closed:
                        raise ValueError(f"Session {session.id} is already being archived")
                    session._archive_reservation = command.reservation
                if command.reason != "shutdown":
                    session._admission_closed = True
            reason = command.reason if isinstance(command, CloseExecution) else "reset"
            pending = [*session._pending_queue, *session._steer_queue]
            session._pending_queue.clear()
            session._steer_queue.clear()
            for request in pending:
                await self.complete(request, reason=reason)
            if reason != "archived":
                session._dispatch_paused = isinstance(command, CloseExecution)
            await self._interrupt("shutdown" if reason == "shutdown" else "user")
            await self.owner.questions.handle(CloseSessionQuestions(reason, tuple(session._questions.values())))
            if isinstance(command, Reset):
                await manager._reset_context_owned(session)
            self.changed()
            return True
        if isinstance(command, RetireProcess):
            return self.retire(command.backend, command.reason)
        if isinstance(command, RetireHeldProcess):
            if (self.busy or session._run.backend is not command.backend
                    or session._run.held_since != command.held_since):
                return None
            return self.retire(command.backend, "held_process_reaped")
        if isinstance(command, ReleaseApplication):
            manager._release_application_admission(session, rewind_metadata=command.rewind_metadata)
            return True
        if isinstance(command, OwnForkProcess):
            if (not (session._forking or session.fork_status == "initializing") or self.current is not None
                    or session._run.backend is not None or session._run.retirements):
                raise RuntimeError("Native fork host requires its original exclusive lifecycle reservation")
            session._run.backend = command.backend
            return True
        if isinstance(command, ReserveFork):
            if command.reserve:
                from ..delegations import delegation_manager
                from ..harness import BackendForkNotSupported
                if not get_harness(session.backend).can_fork:
                    raise BackendForkNotSupported(session.backend)
                if (session._admission_closed or session._archive_reservation is not None
                        or manager.sessions.get(session.id) is not session or manager.session_deleting(session.id)):
                    raise ForkError("Parent session admission is closed", reason="fork_blocked_parent_turn_active", status_code=409)
                if session._dispatch_paused:
                    raise ForkError("Parent session dispatch is paused; resume it before forking", reason="fork_blocked_parent_turn_active", status_code=409)
                if self.busy or session._dispatch_paused or session._pending_queue or session._forking:
                    raise ForkError("Parent session has active work", reason="fork_blocked_parent_turn_active", status_code=409)
                if delegation_manager.has_active_delegation_for_parent(session.id):
                    raise ForkError("Parent session has an active delegation", reason="fork_blocked_parent_turn_active", status_code=409)
                session._forking = True
                return capture_configuration(session)
            else:
                session._forking = False
            return True
        if isinstance(command, ReleaseArchive):
            if session._archive_reservation is command.reservation:
                session._archive_reservation = None
                if manager.sessions.get(session.id) is session:
                    session._admission_closed = False
            return True
        if isinstance(command, AutoArchive):
            if (self.current is not None or session._dispatch_paused or session._pending_queue
                    or session._archive_reservation is not None
                    or session._forking or manager.sessions.get(session.id) is not session
                    or manager.session_deleting(session.id)):
                return None
            reservation = session._archive_reservation = object()
            self._auto_archive_operation = command.operation
            command.operation.add_done_callback(lambda _done: self.owner.wake())
            backend = session._run.backend
            retirement = self.retire(backend, "auto_archive") if backend is not None else None
            return FinishAutoArchive(reservation, session._dispatch_revision, retirement)
        if isinstance(command, FinishAutoArchive):
            if (session._archive_reservation is not command.reservation
                    or self.current is not None or session._dispatch_paused or session._pending_queue
                    or session._dispatch_revision != command.revision
                    or manager.sessions.get(session.id) is not session):
                return False
            session._admission_closed = True
            session._archive_reservation = None
            manager.sessions.pop(session.id)
            manager._session_removed(session)
            return True
        if isinstance(command, IdleEvent):
            return await self._idle_event(command)
        if isinstance(command, CorrelatedControl):
            return await _process_owned_command(manager, session, command.data, command.user_id, command.source)
        raise AssertionError(f"Unknown Session command: {type(command).__name__}")

    @asynccontextmanager
    async def configuration_boundary(self, lock: asyncio.Lock) -> AsyncIterator[None]:
        execution = self.current
        deadline = (execution.settlement.overall_deadline
                    if execution is not None and execution.settlement.outcome is None else None)
        if deadline is None:
            async with lock:
                yield
            return

        assert execution is not None
        # Keep the original place in the lock queue and leave the commit with
        # this Owner. A configuration wait cannot defer the turn deadline.
        waiter = asyncio.create_task(lock.acquire(), name=f"configuration-lock-{self.owner.session.id}")
        try:
            while not waiter.done() and (remaining := deadline - time.monotonic()) > 0:
                await asyncio.wait({waiter}, timeout=remaining)
            if execution.settlement.overall_expired_at(time.monotonic()):
                await self._deadline(execution)
                self._flush(execution)
            await asyncio.shield(waiter)
            yield
        finally:
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if not waiter.cancelled() and waiter.exception() is None and waiter.result():
                lock.release()

    def can_close_request(self, request_id: str | None) -> bool:
        """The same original-input boundary survives a failed writer."""
        session = self.owner.session
        return request_id is None or all(request.request_id == request_id for request in (
            *session._pending_queue, *session._steer_queue,
            *((session._run.request,) if session._run.request is not None else ()),
        ))

    def owns_work(self, work_id: str) -> bool:
        """Retain ownership until original resource cleanup is proven.

        A failed Owner keeps diagnostic references after cleanup; only its
        successful cleanup task can stop those references counting as work.
        """
        cleanup = self.owner.resource_cleanup
        if (self.owner.failed and cleanup is not None and cleanup.done()
                and not cleanup.cancelled() and cleanup.exception() is None):
            return False
        session = self.owner.session
        return (any(request.work_id == work_id for request in (*session._pending_queue, *session._steer_queue))
                or self.current is not None and self.current.request.work_id == work_id
                or self.steer is not None and self.steer.request.work_id == work_id
                or session._run.backend is not None and session._run.backend.work_id == work_id
                or any(resource.backend.work_id == work_id for resource in session._run.retirements.values()))

    @staticmethod
    def _unattended_question_return(request: SessionRequest) -> bool:
        return bool(request.operation == "message" and request.question_session_id and request.question_id and request.knowledge_context is not None
                    and request.knowledge_context.interaction_policy == "unattended")

    async def _finish_ticket_batch(self, origin_id: str) -> dict[str, str]:
        session = self.owner.session
        database = self.owner.manager.input_database()
        state = await database.ticket_batch_state(session.id, origin_id)
        receipt = {"state": "stopped", "original_request_id": origin_id}
        if state == "stopped":
            return receipt
        if state == "registered":
            if session._steer_queue or self.steer is not None:
                raise ValueError("Wait for pending human input before closing the ticket batch")
            assert self.current is not None
            request = self.current.request
            stage = await database.ticket_batch_stage(
                session.id, origin_id,
                opening_request_id=request.request_id if request.source == "handoff" else None,
            )
            if stage is None or stage[1] != "final_acceptance":
                raise ValueError("Normal close requires confirmed final acceptance")
        if state not in {"registered", "finishing"}:
            raise ValueError("The original ticket batch is no longer current")
        expected: Literal["registered", "finishing"] = "registered" if state == "registered" else "finishing"
        if not await database.finish_ticket_batch(session.id, origin_id, expected):
            raise ValueError("The original ticket batch is no longer current")
        session._ticket_batch_request_id = None
        await self._withdraw_batch_work(withdraw_returns=True)
        self.changed()
        return receipt

    async def _apply_ticket_batch_instruction(self, command: ApplyTicketBatchInstruction) -> dict[str, Any]:
        from ..knowledge import capture
        from ..wiki.tasks import tasks
        from .client_submissions import (
            acp_execution_binding,
            acp_proposal_input,
            confirmed_execution_from_inputs,
            ticket_proposal_inputs,
        )
        from .handoff import (
            FINISH_TICKET_INSTRUCTIONS,
            TICKET_BATCH_RETURN_STATES,
            pending_ticket_instruction,
            updated_batch_context,
        )

        session, manager, execution = self.owner.session, self.owner.manager, self.current
        caller = capture(session, command.scope, prompt="")
        if (execution is None or execution.interrupted or execution.request.operation != "message"
                or caller.reference.request_id != execution.request.request_id or session._dispatch_paused
                or caller.context.origin.session_id != session.id
                or session._steer_queue or self.steer is not None):
            raise ValueError("Wait for the current human input to settle before changing the ticket batch")
        request = execution.request
        database = manager.input_database()
        original_id = request.ticket_batch_candidate_for or caller.context.origin.request_id
        snapshot = await database.execution_context_inputs(session.id, request.request_id)
        if snapshot is None:
            raise ValueError("The current human input has unconfirmed delivery")
        row = snapshot["original"]
        kind: Literal["limit", "adopt", "progress"] = "limit" if command.limit else "progress" if command.progress_only else "adopt"
        if raw_intent := row["payload"].get("ticket_instruction_intent"):
            intent = TicketInstructionIntent.model_validate(raw_intent)
            if (intent.state != "pending_confirmation" or intent.batch_id != original_id or intent.kind != kind
                    or intent.message != command.message or command.input_id not in (None, intent.input_id)
                    or intent.source.attempt_id != execution.settlement.attempt_id):
                raise ValueError("The current input already has a different ticket instruction")
            return pending_ticket_instruction(intent)
        binding = None
        if session.backend == "antigravity-cli" and session.claude_session_id and execution.settlement.attempt_id:
            binding = acp_execution_binding(row, execution.settlement.attempt_id, session.claude_session_id)
        confirmed = confirmed_execution_from_inputs(session.id, snapshot, require_terminal=False)
        human = confirmed if binding is None or confirmed is not None else ticket_proposal_inputs(session.id, snapshot, binding)
        if human is None:
            raise ValueError("The current human input has unconfirmed delivery")
        candidate = request.ticket_batch_candidate_for is not None
        matches = []
        if human.primary is not None and command.message == human.primary[1].context.trusted_request:
            matches.append(request.request_id)
        if command.limit:
            matches.extend(edit.reference.request_id for _, edit in human.steers if command.message == edit.context.trusted_request)
        elif not candidate:
            raise ValueError("Adoption requires the queued human supplement")
        if command.input_id is not None:
            matches = [item for item in matches if item == command.input_id]
        if not matches:
            raise ValueError("The scope instruction must match the current human input verbatim")
        if len(matches) > 1 and confirmed is None:
            return {"state": "ambiguous_input", "input_ids": matches, "instructions": "Pass the intended input_id."}
        input_id = matches[-1]
        if command.limit and input_id == request.request_id and human.progress_only:
            raise ValueError("A progress question cannot limit the ticket batch")
        if command.progress_only and (request.attachment_ids or command.message.lstrip().startswith("/")):
            raise ValueError("A progress-only question cannot contain a command or attachments")
        if not command.limit and human.adopted_for is not None and human.progress_only != command.progress_only:
            raise ValueError("The ticket batch input already has a different classification")
        state = await database.ticket_batch_state(session.id, original_id)
        if state not in TICKET_BATCH_RETURN_STATES:
            raise ValueError("The original ticket batch is no longer current")
        is_primary = input_id == request.request_id
        selected = row if is_primary else next(member for member in snapshot["inputs"] if member["request_id"] == input_id)
        if binding is not None and acp_proposal_input(selected, binding, "start" if is_primary else "steer"):
            intent = TicketInstructionIntent(source=binding, batch_id=original_id, input_id=input_id, kind=kind,
                                             message=command.message,
                                             scope_sha256=TicketInstructionIntent.scope_digest(row["payload"]["knowledge"]))

            def require_live() -> None:
                capture(session, command.scope, prompt="")

            await database.register_ticket_instruction(session.id, intent, generation=manager._dispatch_generation,
                                                       require_live=require_live)
            if command.limit:
                await self._withdraw_batch_work(withdraw_returns=False)
            return pending_ticket_instruction(intent)
        if confirmed is None:
            raise ValueError("The current human input has unconfirmed delivery")
        if command.limit:
            # Persist a confirmed limit even if earlier input still prevents
            # rebuilding the scope for returns.
            await database.limit_ticket_batch(session.id, original_id, request.request_id, input_id,
                                             adopt_input=candidate and human.adopted_for is None)
            state = "finishing"

        updated = None
        if candidate:
            root = await database.get_submission_for_request(session.id, original_id)
            original = saved_context(session.id, root) if root else None
            if original is not None:
                updated = await updated_batch_context(manager, session, original, amending=request.request_id)
        if not command.limit:
            # Verify the amended scope before claiming the input for this batch.
            if updated is None:
                raise ValueError("The original ticket batch has unconfirmed human input")
            state = await database.adopt_ticket_batch_update(session.id, original_id, request.request_id,
                                                            progress_only=command.progress_only)
        session._ticket_batch_request_id = original_id
        execution.human_message_claimed = False
        await self._withdraw_batch_work(withdraw_returns=False)
        # A classified progress carrier keeps its own execution, even when a
        # confirmed steer in that execution limits the batch.
        binds_batch = candidate and not (human.progress_only or command.progress_only)
        if binds_batch:
            session._steer_open = False
        if binds_batch and updated is not None:
            # Keep the recorded human turn intact and bind its subsequent work
            # to the amended batch.
            limits = updated.maintenance.restrict(caller.context.maintenance)
            mode = "read" if caller.context.mode == "read" or not limits.may_submit else updated.mode
            updated = replace(updated, maintenance=limits, mode=mode)
            session._run.knowledge_context, session._run.wiki_mode = updated, mode
            if (token := session._run.wiki_task_id) and (task := tasks.active.get(token)):
                tasks.active[token] = replace(task, request=updated.trusted_request, knowledge=updated, mode=mode)
        self.changed()
        if command.limit:
            return {"state": "finishing", "original_request_id": original_id, "instructions": FINISH_TICKET_INSTRUCTIONS}
        return {"state": state, "original_request_id": original_id}

    async def _submit(self, command: Submit) -> SubmissionReceipt:
        from ..knowledge import for_entry
        from ..mcp_identity import work_is_open
        from ..session_operations import CompactOperation, MessageOperation
        from .client_submissions import input_digest
        from .handoff import TICKET_BATCH_RETURN_STATES

        session, manager, request = self.owner.session, self.owner.manager, command.request
        database = manager.input_database()
        human_message = request.source == "human" and request.operation == "message"
        submitted: dict[str, Any] = ({"content": request.prompt, "attachment_ids": request.attachment_ids,
                                     "wiki_mode": request.wiki_mode} if request.operation == "message" else {"kind": "compact"})
        operation = (MessageOperation.model_validate({"kind": request.operation, **submitted})
                     if request.operation == "message" else CompactOperation(kind="compact"))
        if command.recovery_of:
            submitted["recovery_of_client_id"] = command.recovery_of
        pointers = command.handoff[1] if command.handoff else None
        digest = pointers.digest() if pointers is not None else input_digest(submitted)
        payload: dict[str, Any] = {"operation": operation.model_dump()}
        if request.operation == "message":
            payload["attachments"] = list(command.attachments)
        if command.recovery_of:
            payload["recovery_of_client_id"] = command.recovery_of
        client_id = command.client_id or (
            f"{request.source}:{request.delivery_id}" if request.delivery_id else request.request_id
        )
        existing = await database.get_client_submission(session.id, client_id)
        if existing is not None:
            if request.source == "handoff" and (existing["payload"] or {}).get("source") != "handoff":
                raise ValueError("This identifier belongs to a different input")
            return self._existing_input(existing, digest, pointers)
        if command.expected_backend is not None and command.expected_backend != session.backend:
            from ..submission_models import SubmissionEngineChanged

            raise SubmissionEngineChanged("Refresh the conversation to confirm its engine. Your input was not accepted.")
        new_session = command.schedule is not None and session.origin == "schedule" and session.id not in manager.sessions
        if not new_session and manager.sessions.get(session.id) is not session:
            raise SessionAdmissionClosed(f"Session {session.id} not found")
        await manager.require_active_agent(session.agent_id)
        agent = await database.get_live_agent_configuration(session.agent_id, session.user_id) if session.agent_id else None
        if agent is None or session.agent_id in manager._closed_agents:
            raise SessionAdmissionClosed("Agent admission is closed")
        if session._transcript_integrity != "ok":
            raise AdmissionIntegrityError("Transcript has duplicate sequences; export and review it before continuing")
        closed = (manager._admission_closed or session._admission_closed or manager.session_deleting(session.id)
                  or session.agent_id in manager._closed_agents or not work_is_open(request.work_id))
        if closed:
            return SubmissionReceipt.closed(request.request_id, "shutdown" if manager._admission_closed else "withdrawn")
        await require_retired_writers(manager, session.id)
        if session._forking or (session._archive_reservation is not None
                and not (session._dispatch_paused and self._auto_archive_operation is not None)):
            raise SessionAdmissionBusy(f"Session {session.id} is busy (forking or archiving)")
        require_live = None
        if request.source == "handoff":
            from ..knowledge import capture
            from .client_submissions import (
                acp_execution_binding,
                acp_proposal_input,
                ticket_proposal_inputs,
            )
            from .handoff import resolve_handoff_human_scope

            if command.handoff is None or request.operation != "message":
                raise ValueError("A handoff needs its original execution scope")
            scope, pointers = command.handoff
            parent = capture(session, scope, prompt="")
            execution = self.current
            if execution is None or execution.request.request_id != parent.reference.request_id:
                raise ValueError("The original ticket execution has ended")
            origin = parent.context.origin
            batch_state = await database.ticket_batch_state(session.id, origin.request_id) if origin.session_id == session.id else None
            if batch_state == "finishing":
                raise ValueError("The user has limited this batch to acceptance of the current ticket")
            if await database.has_pending_ticket_limit(session.id, origin.request_id):
                raise ValueError("Wait for the current ticket limit to be confirmed before requesting handoff")
            if batch_state != "registered":
                raise ValueError("Register the authorized ticket batch before requesting handoff")
            intent = None
            if (session.backend == "antigravity-cli" and execution.settlement.attempt_id is not None
                    and session.claude_session_id):
                snapshot = await database.execution_context_inputs(session.id, parent.reference.request_id)
                if snapshot is None:
                    raise ValueError("The original ACP ticket execution has no saved input")
                original = snapshot["original"]
                binding = acp_execution_binding(original, execution.settlement.attempt_id, session.claude_session_id)
                if binding is None:
                    raise ValueError("The original ACP ticket execution has no submitted native input")
                pending = frozenset(member["request_id"] for member in snapshot["inputs"]
                                    if acp_proposal_input(member, binding, "steer"))
                if pending or acp_proposal_input(original, binding, "start"):
                    if ticket_proposal_inputs(session.id, snapshot, binding) is None:
                        raise ValueError("The ticket batch has unconfirmed human input from another execution")
                    intent = HandoffIntent(source=binding, batch_id=origin.request_id,
                                           input_ids=(binding.request_id, *sorted(pending)),
                                           pointers=pointers)
            previous = await database.conflicting_handoff(
                session.id, origin.request_id, parent.reference.request_id, session.claude_session_id,
                proposing_from_opening=intent is not None,
            )
            if previous is not None:
                raise ValueError(f"Existing handoff {previous} blocks this decision")
            if (session._dispatch_paused or any(item.operation != "compact" for item in session._pending_queue)
                    or session._steer_queue or self.steer is not None
                    or not session.claude_session_id or session.fork_needs_replay or execution.interrupted):
                raise ValueError("Handle existing inputs and confirm the original native history before handoff")
            carriers = await database.handoff_human_executions(
                session.id, origin.request_id,
                proposing_from=(intent.source.request_id, frozenset(intent.input_ids)) if intent else None,
            )
            if carriers is None:
                raise ValueError("The ticket batch's human authorization has changed or is unconfirmed")
            request.knowledge_context = parent.context
            request.work_id = parent.work_id
            decisions = await resolve_handoff_human_scope(manager, session, parent, carriers, pointers,
                                                           proposal=intent.source if intent else None)
            payload.update(handoff_from=parent.reference.request_id, previous_native_id=session.claude_session_id,
                           handoff_backend=session.backend)
            if intent is not None:
                payload["handoff_intent"] = intent.model_dump(mode="json")

                def require_live() -> None:
                    capture(session, scope, prompt="")

            else:
                payload["handoff_human_scope"] = {key: [clause.model_dump(exclude_defaults=True) for clause in clauses]
                                                  for key, clauses in decisions.items()}
            if pointers.next_phase != "ticket":
                payload["handoff_phase"] = pointers.next_phase
        if command.return_parent is not None:
            assert request.operation == "message"
            parent_binding = command.return_parent
            if not await database.request_in_model_history(session.id, parent_binding.reference.request_id,
                                                           parent_binding.captured_after_seq):
                raise SessionAdmissionClosed("The calling ticket has handed off its model context")
            origin = parent_binding.context.origin
            if origin.session_id == session.id and await database.ticket_input_has_joined_batch(session.id, origin.request_id):
                raise SessionAdmissionClosed("The original input joined a ticket batch")
            batch = await database.ticket_batch_state(session.id, origin.request_id) if origin.session_id == session.id else None
            if batch is not None and (batch not in TICKET_BATCH_RETURN_STATES or session._dispatch_paused):
                raise SessionAdmissionClosed("The calling ticket batch is paused")
            switching = self.current is not None and self.current.request.source == "handoff"
            if switching or any(item.source == "handoff" for item in session._pending_queue):
                raise SessionAdmissionBusy("The calling ticket has a pending model context handoff")
            if batch is not None and session.backend == "antigravity-cli":
                from .handoff import confirmed_handoff_opening

                parent_id = parent_binding.reference.request_id
                caller_row = await database.get_submission_for_request(session.id, parent_id)
                if caller_row and caller_row["payload"].get("source") == "handoff":
                    if not confirmed_handoff_opening(caller_row):
                        raise SessionAdmissionClosed("The calling ticket's native opening did not finish successfully")
                    request.return_handoff_parent = parent_id
                    payload["return_handoff_parent"] = parent_id
            if batch is not None:
                from .handoff import updated_batch_context

                if self.current is not None or session._pending_queue:
                    raise SessionAdmissionBusy("Wait for the calling ticket batch's current inputs to settle")
                context = await updated_batch_context(manager, session, parent_binding.context)
                if context is None:
                    raise SessionAdmissionClosed("The calling ticket batch's human authorization has changed or is unconfirmed")
                request.knowledge_context = context
                request.batch_return = True
                payload["batch_return"] = True
        unconfirmed_handoff = False
        confirmed_handoff_history = False
        if ((human_message or request.operation == "compact") and self.current is not None
                and self.current.request.source == "handoff"):
            boundary = await database.get_submission_for_request(session.id, self.current.request.request_id)
            unconfirmed_handoff = not (boundary and ticket_started_native_id(boundary["payload"]))
            confirmed_handoff_history = bool(boundary and boundary["payload"].get("fresh_native_id"))
        if request.operation == "compact":
            from ..submission_models import CompactInProgress, CompactUnavailable

            active = next((item for item in (
                *((self.current.request,) if self.current is not None else ()), *session._pending_queue,
            ) if item.operation == "compact"), None)
            if active is not None:
                original = await database.get_submission_for_request(session.id, active.request_id)
                assert original is not None
                raise CompactInProgress(active.request_id, original["client_id"])
            if not get_harness(session.backend).runtime_profile(None).can_compact:
                raise CompactUnavailable("This runtime does not support native compaction.")
            held = session._run.backend
            if held is not None and not held.can_compact:
                raise CompactUnavailable("This native environment does not advertise compaction.")
            if self.current is not None and self.current.request.source == "handoff" and not confirmed_handoff_history:
                raise CompactUnavailable("Wait for the ticket handoff's new native history before compacting.")
            if not session.claude_session_id or session.fork_needs_replay:
                raise CompactUnavailable("No resumable native history is available to compact.")
            request.native_session_id = session.claude_session_id
            payload["native_session_id"] = request.native_session_id
        else:
            request.knowledge_context = request.knowledge_context or for_entry(
                session, request.prompt if request.trusted_request is None else request.trusted_request,
                request_id=request.request_id, selected=request.wiki_mode,
                interaction_policy="human" if request.source == "human" else
                    "unattended" if request.source in {"schedule", "wiki"} else None,
            )
            if request.source == "schedule":
                # A fire retains its original unattended policy.
                request.knowledge_context = replace(request.knowledge_context, interaction_policy="unattended")
            if request.knowledge_context.origin.user_id != session.user_id:
                raise ValueError("Request knowledge belongs to another account")
            if command.recovery_of:
                from ..submission_models import InputRecoveryUnavailable

                original = await database.get_client_submission(session.id, command.recovery_of)
                context = saved_context(session.id, original) if original else None
                if context is None or context.origin.user_id != session.user_id:
                    raise InputRecoveryUnavailable("The original input has no verifiable request context; it cannot be recovered.")
                limits = request.knowledge_context.maintenance.restrict(context.maintenance)
                request.knowledge_context = replace(
                    request.knowledge_context, maintenance=limits,
                    mode=request.knowledge_context.mode if limits.may_submit else "read",
                )
            request.wiki_mode = request.knowledge_context.mode
            request.trusted_request = request.knowledge_context.trusted_request
            if session._dispatch_paused and self._unattended_question_return(request):
                return SubmissionReceipt.closed(request.request_id, "withdrawn")
        request.priority = session._dispatch_paused and request.source == "human"
        if request.source == "human":
            manager._check_turn_quota(session)
        supersedes_handoff = human_message and unconfirmed_handoff
        steering = (command.steerable and request.operation == "message" and request.source == "human" and self.current is not None
                and not supersedes_handoff
                and self.current.request.operation == "message"
                and session._steer_open and not request.attachment_ids
                and self.current.attempt is not None
                and await self._steer_configuration_matches(session, agent)
                and self.current.attempt.backend.steering_open
                and request.wiki_mode in {None, "auto"} and session._run.wiki_mode in {None, "auto"}
                and (not session._dispatch_paused or self.current.request.priority)
                and not any(item.operation == "compact" for item in session._pending_queue)
                and not any(item.source == "human" and (not session._dispatch_paused or item.priority)
                            for item in session._pending_queue)
                and self._pending_steer_count(self.current.attempt.backend) < _MAX_PENDING_STEERS)
        if human_message and not steering and not supersedes_handoff and not session._dispatch_paused:
            request.ticket_batch_candidate_for = session._ticket_batch_request_id
            if (request.ticket_batch_candidate_for is None and self.current is not None
                    and self.current.human_message_claimed):
                request.ticket_batch_candidate_for = self.current.request.ticket_batch_candidate_for
        if request.ticket_batch_candidate_for is not None:
            payload["ticket_batch_candidate_for"] = request.ticket_batch_candidate_for
        # An accepted input owns its notification too. At most the current
        # handoff can wait outside the publisher's budget; a slow subscriber
        # must not create a full queue snapshot on every pending request.
        if (self.owner.questions.has_waiting_notifications
                or any(item.queued_event is not None for item in session._pending_queue)):
            raise SessionMailboxFull("Session notification capacity is full; retry this input later")
        snapshot = manager._session_dispatch_snapshot(session)
        snapshot["revision"] += 1
        if not steering:
            snapshot["items"].append({
                "request_id": request.request_id, "source": request.source, "operation": request.operation,
                "summary": request.summary, "priority": request.priority,
            })
        queued = not steering and (self.current is not None or session._dispatch_paused)
        notification = ({
            "type": "queued", "session_id": session.id, "content": request.summary,
            "request_id": request.request_id, "queue_length": len(session._pending_queue) + 1,
            "dispatch_state": snapshot,
        } if queued else {"type": "dispatch_state", "session_id": session.id, "dispatch_state": snapshot})
        if not self.owner.publisher.can_offer(notification):
            raise SessionMailboxFull("Session notification capacity is full; retry this input later")
        request.order = session._dispatch_order + 1
        disposition = "accepted"
        if steering:
            disposition = "steered"
        from ..knowledge import encode

        payload.update(source=request.source, delivery_id=request.delivery_id, work_id=request.work_id,
                       question_session_id=request.question_session_id, question_id=request.question_id,
                       priority=request.priority, order=request.order)
        if request.operation == "message":
            assert request.knowledge_context is not None
            payload.update(trusted_request=request.trusted_request, knowledge=encode(request.knowledge_context))
        superseded_handoff = None
        if (supersedes_handoff and self.current is not None and session._ticket_batch_request_id is not None
                and not session._dispatch_paused):
            superseded_handoff = (self.current.request.request_id, session._ticket_batch_request_id)
        if manager.session_deleting(session.id) or not work_is_open(request.work_id):
            return SubmissionReceipt.closed(request.request_id, "withdrawn")
        created, row = await database.admit_client_submission(
            session.id, client_id, digest, request.request_id, payload=payload,
            receipt={"accepted": True, "disposition": disposition}, recovery_of=command.recovery_of,
            schedule=command.schedule,
            new_session={key: getattr(session, key) for key in (
                "id", "name", "working_dir", "created_at", "credential_id", "agent_id", "origin", "backend", "user_id",
                "defaults_source",
            )} if new_session else None,
            superseded_handoff=superseded_handoff,
            require_live=require_live,
        )
        if not created:
            return self._existing_input(row, digest, pointers)
        restored_handoff_history = row.get("restored_handoff_history")
        if restored_handoff_history is not None:
            request.ticket_batch_candidate_for = row["payload"]["ticket_batch_candidate_for"]
        if new_session:
            manager.sessions[session.id] = session
        if queued:
            request.queued_event = notification
        session._dispatch_order = request.order
        if steering:
            session._steer_queue.append(self._pending_input(request))
        else:
            session._pending_queue.append(self._pending_input(request))
        receipt = manager._new_receipt(session, request, disposition)
        if human_message:
            try:
                candidate = request.ticket_batch_candidate_for is not None
                replaces_batch = not steering and not candidate
                if replaces_batch:
                    session._ticket_batch_request_id = None
                await self._withdraw_batch_work(withdraw_returns=replaces_batch)
                if candidate and self.current is not None and self.current.request.batch_return:
                    if self.current.has_unwritten_batch_return():
                        await self._interrupt("user", retain_unstarted=True)
                elif supersedes_handoff or (replaces_batch and self.current is not None and self.current.request.batch_return):
                    await self._interrupt("user", restored_handoff_history=restored_handoff_history)
            except (ValueError, QuotaExceeded) as error:
                # Admission committed before the prior-work settlement. End
                # this Owner instead of reporting a refusal for the new input.
                raise RuntimeError("Could not settle prior work after accepting input") from error
        if request.delivery_id:
            session._delivery_receipts[request.delivery_id] = receipt
        self.changed()
        if new_session:
            async def retire_target() -> None:
                try:
                    completion = await receipt.wait()
                    assert receipt.execution is not None
                    await receipt.execution.wait_driver()
                    if completion.state != "completed" or completion.recording_state != "committed":
                        logger.error("Schedule completion is %s, recording is %s (session=%s request=%s)",
                                     completion.state, completion.recording_state, session.id, completion.request_id)
                finally:
                    try:
                        await manager.auto_archive_scheduled_session(session.id, expected_session=session)
                    finally:
                        session._one_shot_owns_retirement = False

            retirement = asyncio.create_task(retire_target(), name=f"one-shot-retirement-{session.id}")
            session._one_shot_owns_retirement = True
            manager._own_task(retirement)
            return TemporaryScheduleReceipt(disposition=receipt.disposition, request_id=receipt.request_id,
                                            _completion=receipt._completion, execution=receipt.execution,
                                            operation=receipt.operation, retirement=retirement)
        return receipt

    async def _withdraw_batch_work(self, *, withdraw_returns: bool) -> None:
        session = self.owner.session
        for pending in tuple(session._pending_queue):
            if pending.source == "handoff" or (withdraw_returns and pending.batch_return):
                session._pending_queue.remove(pending)
                await self.complete(pending, reason="withdrawn")

    @staticmethod
    def _pending_input(request: SessionRequest) -> PendingInput:
        return PendingInput(request.request_id, request.source, request.summary, request.work_id,
                            request.priority, request.order, request.queued_event, operation=request.operation,
                            batch_return=request.batch_return, ticket_batch_candidate_for=request.ticket_batch_candidate_for)

    async def _steer_configuration_matches(self, session: Session, agent: dict[str, Any] | None) -> bool:
        execution = self.current
        if execution is None or execution.prepared is None:
            return False
        prepared = execution.prepared
        if session.backend != prepared.configured.backend:
            return False
        connectors = await self.owner.manager._load_connectors(agent)
        config = self.owner.manager._run_config(session, agent, connectors)
        return prepared.backend.matches_configuration(config, session.working_dir, prepared.credential)

    def _existing_input(self, row: dict[str, Any], digest: str, pointers: HandoffPointers | None) -> SubmissionReceipt:
        """A duplicate observes the original input; it never queues it again."""
        if row["payload_sha256"] != digest and not (pointers and pointers.matches_legacy(row["payload"])):
            from ..submission_models import SubmissionConflict

            raise SubmissionConflict("This submission identity already belongs to different input.")
        from .submission import observed_input_receipt

        return observed_input_receipt(row, self.owner.session)

    async def settle(
        self, execution: Execution, *,
        status: Literal["success", "failed", "interrupted"],
        message: str | None = None, code: str | None = None,
        result: HarnessEvent | None = None, metadata: dict[str, Any] | None = None,
        provider_code: str | None = None,
        rejected_input: dict[str, Any] | None = None,
        defer_recording: bool = False,
    ) -> dict[str, Any]:
        """The single writer selects once and retains its commit observation."""
        if asyncio.current_task() is not self.owner.task:
            raise RuntimeError("Only the original Session owner may settle an execution")
        session, settlement = self.owner.session, execution.settlement
        if settlement.outcome is not None:
            assert settlement.event is not None
            return settlement.event
        if self.current is not execution:
            raise SessionOwnerUnavailable("The original execution is no longer owned")
        outcome = TurnOutcome(
            request_id=settlement.request_id, status=status, operation=execution.request.operation,
            message=safe_diagnostic(message), code=code,
            provider_code=getattr(result, "error_code", None) or provider_code,
            recovery=dict(settlement.recovery),
            recording_integrity="incomplete" if settlement.protocol_issues else "complete",
            recording_issues=dict(settlement.protocol_issues),
            recording_locations=list(settlement.protocol_locations),
            compact=CompactResult(effect="not_applied") if execution.request.operation == "compact" else None,
        )
        settlement.outcome = outcome
        settlement.stored = MessageContent(
            role=MessageRole.system, type="result", content=outcome.model_dump(),
            tool_input={"rejected_input": rejected_input} if rejected_input is not None else None,
            is_error=status != "success",
            session_id=result.session_id if result else session.claude_session_id,
            cost=settlement.cost, created_at=datetime.now(UTC).isoformat(),
        )
        if settlement.attempt_id:
            settlement.stored.tool_input = {
                **(settlement.stored.tool_input or {}),
                "attempt_context": {"request_id": settlement.request_id, "attempt_id": settlement.attempt_id},
            }
        event = {
            "type": "result", "session_id": session.id,
            "request_id": settlement.request_id, "work_id": settlement.work_id,
            "attempt_id": settlement.attempt_id,
            "claude_session_id": settlement.stored.session_id,
            "content": outcome.model_dump(), "is_error": status != "success",
            "cost": settlement.cost, "code": code, "message": outcome.message,
            "terminal": True, "turns": result.num_turns if result else None,
            # Logical request latency includes retries and their waits.
            "duration_ms": round((time.monotonic() - settlement.started_at) * 1000)
            if settlement.started_at is not None else None,
        }
        if metadata:
            for key in ("credential_id", "backend"):
                if key in metadata:
                    event[key] = metadata[key]
        if settlement.stored.tool_input is not None:
            event["tool_input"] = settlement.stored.tool_input
        settlement.event = event
        if defer_recording:
            # Stop has selected the business outcome. The original bounded
            # reader still owns the necessary prefix preceding its record.
            return event
        return await self._record_terminal(execution)

    async def _record_terminal(self, execution: Execution) -> dict[str, Any]:
        """The owner awaits the original bounded transaction, then offers I/O."""
        session, settlement = self.owner.session, execution.settlement
        assert settlement.stored is not None and settlement.event is not None
        stored = settlement.stored
        if settlement.seq is None:
            attempt = execution.attempt
            if attempt is not None:
                self._capture_recording(execution)
                root = attempt.backend.observed_root
                if execution.request.operation == "message" and attempt.final_answer is None and root is not None:
                    attempt.final_answer = FinalAnswerRef(thread_id=root.thread_id, turn_id=root.turn_id)
                assert settlement.outcome is not None
                settlement.outcome.final_answer = attempt.final_answer.model_copy(deep=True) if attempt.final_answer is not None else None
                if execution.request.operation == "compact":
                    settlement.outcome.final_answer = None
                    settlement.outcome.compact = attempt.backend.compact_result
                    if settlement.outcome.compact.effect == "unknown":
                        await self.owner.manager._unconfirmed_context_owned(session)
                native_status = attempt.backend.native_terminal_status
                if native_status in {"completed", "failed", "interrupted"}:
                    settlement.outcome.native_status = cast(Literal["completed", "failed", "interrupted"], native_status)
                settlement.outcome.recording_integrity = "incomplete" if settlement.protocol_issues else "complete"
                settlement.outcome.recording_issues = dict(settlement.protocol_issues)
                settlement.outcome.recording_locations = list(settlement.protocol_locations)
                stored.content = settlement.outcome.model_dump()
                settlement.event["content"] = stored.content
            settlement.seq = session._next_message_seq
            session._next_message_seq += 1
            self.owner.manager._tag_persisted(settlement.event, settlement.seq, stored)
        database = self.owner.manager.db
        assert database is not None
        try:
            commit = await database.record_terminal(
                request_id=settlement.request_id, session_id=session.id,
                seq=settlement.seq, role=stored.role.value, type=stored.type,
                content=stored.content, is_error=stored.is_error,
                session_id_ref=stored.session_id, cost=stored.cost,
                created_at=stored.created_at,
                restore_unsent_handoff=execution.request.source == "handoff",
                attempt_id=settlement.attempt_id, execution_generation=self.owner.manager._dispatch_generation,
                **({"tool_input": stored.tool_input} if stored.tool_input is not None else {}),
            )
        except ValueError as error:
            if str(error) != "terminal record conflict":
                raise
            settlement.recording_state = "failed"
            event = {"type": "recording_failed", "session_id": session.id,
                     "request_id": settlement.request_id, "recording_state": "failed",
                     "terminal": False, "message": "This request conflicts with an already recorded outcome."}
            settlement.event = event
            execution.frames.append(event)
            self.owner.wake()
            return event
        # Original commit acknowledgement precedes projection and publication.
        settlement.recording_state = "committed"
        if commit.restored_history is not None:
            self._restore_handoff_history(execution, commit.restored_history)
        if commit.ticket_batch_id is not None:
            session._ticket_batch_request_id = commit.ticket_batch_id
            execution.human_message_claimed = False
        stored.content = settlement.event["content"] = commit.content
        if settlement.outcome is not None and isinstance(commit.content, dict):
            settlement.outcome.ticket_supplement = commit.content.get("ticket_supplement")
        session.restore_message_state(*await database.message_sequence_state(session.id))
        execution.frames.append(deepcopy(settlement.event))
        self.owner.wake()
        return settlement.event

    def _restore_handoff_history(self, execution: Execution, native_id: str) -> None:
        session = self.owner.session
        if session.claude_session_id != native_id:
            session.claude_session_id, session.context_state = native_id, None
            self.context_changed()
        execution.input_changed.set()

    async def _interrupt(
        self, cause: Literal["user", "shutdown"], *, retain_unstarted: bool = False,
        code: str | None = None, message: str | None = None,
        batch_request_id: str | None = None, restored_handoff_history: str | None = None,
    ) -> bool:
        session, execution = self.owner.session, self.current
        session._steer_open = False
        if self.steer is not None:
            if self.steer.write is not None:
                self.steer.write.cancel()
        if session._steer_queue:
            session._pending_queue.extend(session._steer_queue)
            session._pending_queue.sort(key=lambda request: request.order)
            session._steer_queue.clear()
        was_interrupted = execution is not None and execution.interrupted
        if execution is not None and not was_interrupted:
            execution.interrupted = True
            if execution.deadline is not None:
                execution.deadline.cancel()
            execution.settlement.request_interruption(cause)
            if execution.attempt is not None:
                # Seal the captured writer before the Owner waits for storage.
                backend = execution.attempt.backend
                backend.close_admission()
                if backend.captures_retirement_output:
                    if backend.native_end_reason == "process_ended":
                        backend.native_end_reason = "service_shutdown" if cause == "shutdown" else "user_stop"
                    backend.retire()
            if execution.request.source == "handoff":
                database = self.owner.manager.input_database()
                reason = "shutdown" if cause == "shutdown" else "withdrawn"
                if restored_handoff_history is None:
                    restored_handoff_history = await database.withdraw_unsent_handoff(session.id, execution.request.request_id, reason)
                if restored_handoff_history is not None:
                    self._restore_handoff_history(execution, restored_handoff_history)
                    execution.request.started = False
        if batch_request_id is not None:
            await self.owner.manager.input_database().stop_ticket_batch(session.id, batch_request_id)
            session._ticket_batch_request_id = None
        if execution is None:
            if session._run.backend is not None:
                self.retire(session._run.backend, "service_shutdown" if cause == "shutdown" else "user_stop")
            await self.owner.questions.handle(CloseSessionQuestions("interrupted", tuple(session._questions.values())))
            self.changed()
            return False
        if was_interrupted:
            self.changed()
            return True
        before_return_input = execution.has_unwritten_batch_return()
        if retain_unstarted and execution.request.operation == "message" and (not execution.request.started or before_return_input):
            # A pending scope decision can retain a return whose input has not
            # reached transcript recording or any native write.
            execution.request.started = False
            execution.request.priority = False
            session._pending_queue.append(self._pending_input(execution.request))
            session._pending_queue.sort(key=lambda request: request.order)
        elif execution.request.started:
            original_message, original_code = execution.settlement.interruption()
            await self.settle(
                execution, status="interrupted",
                message=message or original_message, code=code or original_code,
                defer_recording=bool(execution.attempt is not None
                                     and execution.attempt.backend.captures_retirement_output),
            )
        else:
            await self.complete(execution.request, reason="shutdown" if cause == "shutdown" else "withdrawn", execution=execution)
        if (execution.phase in {"start", "stream", "retry"}
                and execution.operation is not None and not execution.operation.done()):
            execution.operation.cancel()
        if (not (execution.attempt is not None and execution.attempt.backend.captures_retirement_output)
                and execution.reader is not None and execution.reader.task is not None and not execution.reader.task.done()):
            execution.reader.task.cancel()
        if execution.attempt is not None:
            execution.retirement = self.retire(execution.attempt.backend, "service_shutdown" if cause == "shutdown" else "user_stop")
        await self._end_questions(execution, "interrupted")
        self.changed()
        return True

    async def _end_questions(self, execution: Execution, reason: str | None = None) -> None:
        attempt = execution.attempt
        if attempt is not None:
            captured = tuple(question for question in self.owner.session._questions.values()
                             if question.attempt_id == attempt.attempt_id)
            await self.owner.questions.handle(EndQuestionAttempt(
                attempt.attempt_id, reason or (self.owner.questions.closure_reason(captured[0]) if captured else "attempt_ended"),
                captured,
            ))

    def retire(self, backend: HarnessRun, reason: str) -> asyncio.Task[None]:
        session, manager = self.owner.session, self.owner.manager
        existing = session._run.retirements.get(id(backend))
        if existing is not None and existing.backend is backend:
            return existing.task
        if backend.captures_retirement_output:
            backend.retire(reason=reason)
        backend.invalidate_activity()
        frames = manager._forget_backend(session, backend, reason=reason)
        if self.current is not None:
            self.current.frames.extend(frames)
        session_id = session.id
        async def retire_original() -> None:
            try:
                await backend.interrupt()
            except Exception as error:
                logger.warning("Backend interrupt failed session=%s error=%s\n%s",
                               session_id, type(error).__name__, backend.format_exception(error))
            await backend.stop()
        task = self.task(retire_original(), f"backend-retirement-{session.id}")
        session._run.retirements[id(backend)] = BackendRetirement(
            backend, task, deque(frames if self.current is None else ()), session.user_id,
        )
        return task

    def completion(
        self, request: SessionRequest | PendingInput, *, settlement: _Settlement | None = None,
        reason: str | None = None, actual_request_id: str | None = None,
        notification_state: Literal["delivered", "failed", "unavailable"] = "delivered",
        owner_ended: bool = False,
        execution: Execution | None = None,
    ) -> RequestCompletion:
        """Classify original input evidence, also after its writer has ended."""
        uncertain = request.started and settlement is None
        unsent = False
        steer = self.steer
        write = steer.write if steer is not None and steer.request is request else None
        error = write.exception() if write is not None and write.done() and not write.cancelled() else None
        if execution is not None:
            execution.apply_inline_proofs()
        inline = execution.inline_dispatch_states.get(request.request_id) if execution is not None else None
        if (steer is not None and steer.target is not None and write is not None and write.done()
                and self._steer_proved_unsent(steer, error)):
            settlement, uncertain, unsent = None, False, True
            actual_request_id = request.request_id
        elif inline == "rejected":
            settlement, uncertain, unsent = None, False, True
            reason = "native_input_rejected"
        elif inline == "pending" or inline == "unknown":
            settlement, uncertain = None, True
            reason = reason or "steer_delivery_unknown"
        elif inline is None and write is not None:
            if not write.done() or write.cancelled() or error is not None:
                settlement, uncertain = None, True
            elif (dispatch := write.result()) is None:
                settlement, uncertain, unsent = None, False, True
                actual_request_id = request.request_id
            elif dispatch.state != "accepted":
                settlement, uncertain = None, True
        outcome = settlement.outcome if settlement is not None else None
        if owner_ended and settlement is not None and settlement.recording_state != "committed":
            outcome = None
        recording: Literal["committed", "failed", "unconfirmed", "none"] = "none"
        if outcome is not None and settlement is not None:
            recording = "unconfirmed" if settlement.recording_state == "selected" else settlement.recording_state
        state: Literal["completed", "recording_failed", "withdrawn", "expired", "deleted", "shutdown", "unavailable"]
        if outcome is not None:
            state = "completed"
        elif inline == "rejected":
            state = "withdrawn"
        elif uncertain or owner_ended and not unsent:
            state = "unavailable"
        elif reason == "deleted":
            state = "deleted"
        elif reason == "shutdown":
            state = "shutdown"
        elif reason == "expired":
            state = "expired"
        else:
            state = "withdrawn"
        if outcome is not None and recording != "committed":
            state = "recording_failed"
            if reason is None and settlement is not None and settlement.event is not None:
                reason = settlement.event.get("message")
        if uncertain and notification_state == "delivered":
            notification_state = "unavailable"
        return RequestCompletion(
            input_request_id=request.request_id, request_id=actual_request_id or request.request_id,
            state=state, outcome=outcome, recording_state=recording, reason=reason,
            notification_state=notification_state, operation=request.operation,
        )

    def notification_state(self, execution: Execution) -> Literal["delivered", "failed", "unavailable"]:
        prefix = (*execution.settlement.question_prefix,
                  *self.owner.questions.capture_prefix(execution.request.request_id))
        publications = (*execution.prefix, *((execution.terminal,) if execution.terminal is not None else ()))
        if (execution.publication_failed or any(item.error is not None for item in publications)
                or any(notice.publication is not None and notice.publication.error is not None for notice in prefix)):
            return "failed"
        if execution.settlement.outcome is None:
            return "unavailable"
        if (execution.frames or any(not item.delivered for item in publications)
                or any(notice.publication is None or not notice.publication.delivered for notice in prefix)
                or execution.settlement.event is not None and execution.terminal is None):
            return "unavailable"
        return "delivered"

    def end_completions(self) -> tuple[str, ...]:
        """Manager takes over only the ended writer's original observations."""
        session, manager, execution = self.owner.session, self.owner.manager, self.current
        inputs: dict[str, PendingInput | SessionRequest] = {
            request.request_id: request for request in (*session._pending_queue, *session._steer_queue)
        }
        if execution is not None:
            inputs[execution.request.request_id] = execution.request
            inputs.update((request.request_id, request) for request in
                          session._inline_requests.get(execution.request.request_id, ()))
        preparing = self._unwritten_native_steer(execution)
        if preparing is not None:
            inputs[preparing.request_id] = preparing
        ended_inputs = tuple(session._request_completions)
        steer = self._active_native_steer(execution)
        deferred = steer.request.request_id if steer is not None and steer.write is not None else None
        for request_id in ended_inputs:
            if request_id == deferred:
                # The original writer's cancellation can still prove this
                # input never reached stdin. Its one-shot receipt waits.
                continue
            request = inputs.get(request_id)
            carrying = None
            if request is None:
                completion = RequestCompletion(request_id, request_id, "unavailable",
                    reason="Session owner failed; retained input requires review", notification_state="unavailable")
            elif request is preparing:
                carrying = execution
                completion = RequestCompletion(request_id, request_id, "withdrawn",
                    reason="session_owner_ended", notification_state="unavailable", operation=request.operation)
            else:
                carrying = execution if execution is not None and (
                    request is execution.request or any(request is inline for inline in
                        session._inline_requests.get(execution.request.request_id, ()))
                ) else None
                completion = self.completion(request,
                    settlement=carrying.settlement if carrying is not None else None,
                    actual_request_id=carrying.request.request_id if carrying is not None else None,
                    notification_state=self.notification_state(carrying) if carrying is not None else "unavailable",
                    reason="Session owner failed; retained input requires review", owner_ended=True, execution=carrying)
            self._finish_observation(request_id, carrying, unavailable=request is None)
            manager._finish_receipt(session, replace(completion, ended_owner_inputs=ended_inputs))
        return ended_inputs if deferred in ended_inputs else ()

    def _active_native_steer(self, execution: Execution | None) -> _Steer | None:
        steer = self.steer
        if steer is not None and steer.execution is execution and steer.target is not None:
            return steer
        return None

    def _unwritten_native_steer(self, execution: Execution | None) -> SessionRequest | None:
        steer = self._active_native_steer(execution)
        return steer.request if steer is not None and steer.write is None else None

    @staticmethod
    def _steer_proved_unsent(steer: _Steer, error: BaseException | None) -> bool:
        return not steer.write_entered or isinstance(error, SteerNotAccepted) and not error.submitted

    @staticmethod
    def _submission_completion_state(completion: RequestCompletion) -> Literal["done", "unknown", "withdrawn"]:
        if completion.state == "completed" and completion.recording_state == "committed":
            return "done"
        if completion.state in {"unavailable", "recording_failed"}:
            return "unknown"
        return "withdrawn"

    async def record_ended_native_steers(self, ended_inputs: tuple[str, ...]) -> bool:
        """Project original inputs after a failed Owner's writer has retired."""
        execution = self.current
        if (execution is None or execution.attempt is None or not execution.retired.done()
                or execution.attempt.backend.profile.native_input_transport is None):
            return False
        session = self.owner.session
        inputs = session._inline_requests.get(execution.request.request_id, ())
        preparing = self._unwritten_native_steer(execution)
        if not inputs and preparing is None:
            return False
        database = self.owner.manager.input_database()
        if preparing is not None:
            state = await database.complete_client_submission(
                session.id, preparing.request_id, owner=execution.request.request_id,
                state="withdrawn", reason="session_owner_ended",
            )
            if state == "withdrawn":
                for queue in (session._pending_queue, session._steer_queue):
                    queue[:] = [item for item in queue if item.request_id != preparing.request_id]
        execution.apply_inline_proofs()
        for request in inputs:
            completion = self.completion(request, settlement=execution.settlement,
                actual_request_id=execution.request.request_id, owner_ended=True, execution=execution,
                notification_state=self.notification_state(execution))
            state = await database.complete_client_submission(
                session.id, request.request_id, owner=execution.request.request_id,
                state=self._submission_completion_state(completion),
                reason=completion.reason or "session_owner_ended",
            )
            if request.request_id in ended_inputs and request.request_id in session._request_completions:
                if state is None or (completion.state == "withdrawn" and state != "withdrawn"):
                    continue  # The fallback preserves uncertainty if storage did not confirm withdrawal.
                self._finish_observation(request.request_id, execution)
                self.owner.manager._finish_receipt(session, replace(completion, ended_owner_inputs=ended_inputs))
        return True

    def finish_unconfirmed_ended_steer(self, ended_inputs: tuple[str, ...]) -> None:
        steer = self._active_native_steer(self.current)
        session, manager = self.owner.session, self.owner.manager
        if steer is None or steer.request.request_id not in ended_inputs or steer.request.request_id not in session._request_completions:
            return
        request = steer.request
        self._finish_observation(request.request_id, steer.execution)
        manager._finish_receipt(session, RequestCompletion(
            request.request_id, steer.execution.request.request_id, "unavailable",
            reason="Session owner failed; retained input requires review", notification_state="unavailable",
            ended_owner_inputs=ended_inputs, operation=request.operation,
        ))

    def _finish_observation(self, request_id: str, execution: Execution | None, *, unavailable: bool = False) -> None:
        observation = self.owner.session._request_observations.pop(request_id, None)
        if observation is None or observation._driver.done():
            return
        if execution is not None:
            observation.follow_driver(execution.retired)
        elif unavailable:
            observation._driver.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            observation._driver.set_exception(SessionOwnerUnavailable("Original request driver evidence is unavailable"))
        else:
            # Withdrawing an unstarted input has no driver/resource to join.
            observation._driver.set_result(None)

    async def complete(
        self, request: SessionRequest | PendingInput, *, settlement: _Settlement | None = None,
        reason: str | None = None, actual_request_id: str | None = None,
        published: bool = True,
        execution: Execution | None = None,
    ) -> None:

        session, manager = self.owner.session, self.owner.manager
        future = session._request_completions.get(request.request_id)
        if future is None or future.done():
            return
        completion = self.completion(request, settlement=settlement, reason=reason,
            actual_request_id=actual_request_id, notification_state="delivered" if published else "failed",
            execution=execution)
        if not (
            completion.state == "completed" and completion.recording_state == "committed"
            and completion.request_id == request.request_id
        ):
            steer = self.steer
            storage_owner = actual_request_id or request.request_id
            if (actual_request_id is None and steer is not None and steer.request.request_id == request.request_id
                    and (steer.write is None or not request.started)):
                # The preparation claim can already belong to the carrier even
                # though this input was cancelled before any native write.
                storage_owner = steer.execution.request.request_id
            assert manager.db is not None
            state = await manager.db.complete_client_submission(
                session.id, request.request_id, owner=storage_owner,
                state=self._submission_completion_state(completion),
                reason=reason or completion.state,
            )
            if (execution is not None and state in {"done", "withdrawn"}
                    and execution.inline_dispatch_states.get(request.request_id) in {"pending", "unknown"}):
                execution.note_inline_dispatch(request.request_id, "accepted" if state == "done" else "rejected")
                completion = self.completion(request, settlement=settlement, actual_request_id=actual_request_id,
                    notification_state="delivered" if published else "failed", execution=execution)
            self.changed()
        self._finish_observation(request.request_id, execution)
        manager._finish_receipt(session, completion)

    def _offer_idle_publication(self) -> bool:
        if self.owner.questions.has_waiting_notifications:
            return False
        pending = self._idle_publication
        if pending is not None:
            if self.owner.publisher.offer(pending.frame, pending.audience, marker=pending.original) is None:
                return False
            self._idle_publication = None
            if pending.reply is not None and not pending.reply.done():
                pending.reply.set_result(True)
        return True

    def _offer_notice(self, attribute: Literal["context_notice", "status_notice", "dispatch_notice"]) -> bool:
        event = getattr(self, attribute)
        if event is None:
            return True
        if self.owner.publisher.offer(event, self.owner.session.user_id) is None:
            return False
        setattr(self, attribute, None)
        return True

    def _flush(self, execution: Execution | None) -> bool:
        if not self._offer_idle_publication():
            return False
        if execution is not None:
            while execution.frames:
                event = execution.frames[0]
                if event.get("terminal"):
                    prefix = (*execution.settlement.question_prefix,
                              *self.owner.questions.capture_prefix(execution.request.request_id))
                    if any(not notice.completed for notice in prefix):
                        return False
                    failed = execution.publication_failed or any(
                        notice.publication is not None and notice.publication.error is not None for notice in prefix
                    )
                    if failed:
                        execution.publication_failed = True
                        execution.frames.popleft()
                        continue
                    outcome = execution.settlement.outcome
                    # Publish the committed invalidation before reporting the compact terminal.
                    if (outcome is not None and outcome.compact is not None and outcome.compact.effect == "unknown"
                            and not self._offer_notice("context_notice")):
                        return False
                publication = self.owner.publisher.offer(event, self.owner.session.user_id, marker=execution)
                if publication is None:
                    return False
                execution.frames.popleft()
                execution.prefix.append(publication)
                if event.get("terminal") or event.get("type") == "recording_failed":
                    execution.terminal = publication
        for request in self.owner.session._pending_queue:
            if request.queued_event is not None:
                if self.owner.publisher.offer(request.queued_event, self.owner.session.user_id) is None:
                    return False
                request.queued_event = None
        for attribute in ("context_notice", "status_notice", "dispatch_notice"):
            if not self._offer_notice(attribute):
                return False
        return True

    def flush_ready(self) -> None:
        self._flush(self.current)

    def _refresh_input_history(self, execution: Execution) -> None:
        session, database = self.owner.session, self.owner.manager.db
        if execution.input_changed.is_set():
            execution.input_changed.clear()
            execution.apply_inline_proofs()
            execution.input_history_dirty = True
            # Saved-input observers follow the committed evidence. The history
            # read refreshes the Owner's projection independently.
            self.changed()
        history = execution.input_history
        if history is not None:
            if not history.done():
                return
            execution.input_history = None
            if not execution.input_history_dirty:
                session.claude_session_id, session.fork_needs_replay, session.fork_metadata = history.result()
            else:
                history.exception()
        if execution.input_history_dirty:
            execution.input_history_dirty = False
            if database is not None:
                request_id = execution.request.request_id
                execution.input_history = self.task(database.session_input_history(session.id, request_id),
                                                    f"input-history-{request_id}")

    async def advance(self) -> None:
        """Consume a bounded amount of ready evidence before the next command."""
        session, manager = self.owner.session, self.owner.manager
        self._clear_replaced_ticket_batch()
        execution = self.current
        if execution is not None:
            self._refresh_input_history(execution)
        idle_prefix_ready = self._offer_idle_publication()
        for key, resource in tuple(session._run.retirements.items()):
            # Real output already handed off by the original reader precedes
            # synthetic native endings captured when that backend retires.
            while idle_prefix_ready and resource.notifications:
                publication = self.owner.publisher.offer(resource.notifications[0], resource.audience, marker=resource)
                if publication is None:
                    break
                resource.notifications.popleft()
            task = resource.task
            if task.done():
                # Idle resources have the same original owner as an active
                # attempt. Preserve a failed reference and let Manager's
                # cleanup confirm it or enter the existing fatal boundary.
                failed = task.cancelled() or task.exception() is not None
                execution = self.current
                if failed:
                    if (execution is None or execution.attempt is None
                            or execution.attempt.backend is not resource.backend):
                        task.result()
                    # The active original attempt still selects its failed
                    # terminal at the existing retirement decision below.
                elif not resource.notifications:
                    session._run.retirements.pop(key)
                    for other in manager._session_owners.values():
                        other.wake()
        if self._idle_action is not None and self._idle_action.done():
            self._idle_action.result()
            self._idle_action = None
        if self._auto_archive_operation is not None and self._auto_archive_operation.done():
            self._auto_archive_operation.result()
            self._auto_archive_operation = None
        execution = self.current
        if execution is not None and self.steer is not None and execution.phase in {"retire", "terminal"}:
            await self._steering(execution)
        publication_ready = self._flush(execution)
        if execution is None:
            if not publication_ready:
                return
            eligible = manager._eligible_request(session)
            if (eligible is None or manager._admission_closed or manager.session_deleting(session.id)
                    or session._forking or session._archive_reservation is not None or session._run.retirements
                    or self._idle_action is not None):
                return
            pending = session._pending_queue[eligible]
            if pending.source == "handoff" and session._run.backend is not None:
                self.retire(session._run.backend, "ticket_handoff")
                return
            request = await load_pending_input(manager, session.id, pending)
            if request.source == "handoff" and isinstance(request, QueuedPrompt):
                from .handoff import continuation_context

                context = await continuation_context(manager, session, request.request_id)
                if context is None:
                    session._pending_queue.pop(eligible)
                    await self.complete(request, reason="handoff_parent_unconfirmed")
                    return
                request.knowledge_context = context
                request.trusted_request = context.trusted_request
                request.wiki_mode = context.mode
            # Retain the projection while loading. An awaited database read
            # must not make admitted work disappear or leave a stale quota
            # decision in force before this Owner reserves its active slot.
            if manager._admission_closed or manager.session_deleting(session.id):
                return
            try:
                manager._check_turn_quota(session)
            except QuotaExceeded:
                return
            session._pending_queue.pop(eligible)
            settlement = _Settlement(request_id=request.request_id, work_id=request.work_id)
            execution = Execution(request, settlement, asyncio.get_running_loop().create_future(),
                                  asyncio.get_running_loop().create_future())
            self.current = execution
            session._run.request, session._run.settlement = request, settlement
            state = manager._dispatch_event(session)
            execution.frames.extend([state, {
                "type": "dequeued", "session_id": session.id, "request_id": request.request_id,
                "queue_length": len(session._pending_queue), "dispatch_state": state["dispatch_state"],
            }])
            self.owner.wake()
            return
        await self._deadline(execution)
        if execution.interrupted or (execution.settlement.outcome is not None and execution.phase != "terminal"):
            if (execution.attempt is not None and execution.attempt.backend.captures_retirement_output
                    and not execution.stream_ended):
                await self._consume_runtime(execution)
            if self.steer is not None:
                await self._steering(execution)
            await self._finish_selected(execution)
            return
        if not publication_ready:
            if execution.phase in {"start", "stream"}:
                await self._consume_runtime(execution, consume_events=False)
                await self._steering(execution)
            return
        if execution.phase == "claim":
            # Claim publication precedes actual execution; a subscriber can
            # pause and retain this unstarted request without self-cancellation.
            if not all(item.delivered or item.error is not None for item in execution.prefix):
                return
            from ..mcp_identity import work_is_open
            if not work_is_open(execution.request.work_id):
                await self._interrupt("user")
                return
            original = execution.request
            if (original.question_session_id and original.question_id
                    and not manager.has_pending_question(original.question_session_id, original.question_id)):
                notice = MessageContent(
                    role=MessageRole.system, type="text",
                    content=f"[agent-question-expired] Question {original.question_id} is already closed; no answer turn was started.",
                    tool_input={"request_context": {"request_id": original.request_id, "source": original.source}},
                )
                seq = await manager._persist_message(session, notice)
                execution.frames.append(manager._tag_persisted({
                    "type": "delivery_notice", "session_id": session.id,
                    "content": notice.content, "request_id": original.request_id,
                }, seq, notice))
                execution.completion_reason = "expired"
                execution.phase = "terminal"
                self.owner.wake()
                return
            configured = capture_configuration(session)
            request = replace(execution.request)
            execution.settlement.started_at = time.monotonic()
            execution.settlement.overall_limit = settings.turn_max_seconds
            transport = get_harness(configured.backend).runtime_profile(None).native_input_transport
            if transport is not None:
                native_input = new_native_input(transport, input_id=request.request_id, attempt_id=uuid.uuid4().hex,
                    kind="compact" if request.operation == "compact" else "start")
                # Establish preparation evidence before Stop may settle this
                # input. Later protocol observations refine the same attempt.
                await manager.input_database().record_native_input(session.id, request.request_id, native_input,
                    execution_identity=(request.request_id, native_input.attempt_id))
                execution.settlement.attempt_id = native_input.attempt_id
            execution.request.started = True
            execution.phase = "input"
            if await self._overall_expired(execution):
                return
            execution.operation = self.task(self._prepare_input(configured, request, execution),
                                            f"request-input-{request.request_id}")
            self._arm_deadline(execution)
            return
        if execution.phase == "input":
            operation = execution.operation
            assert operation is not None
            if not operation.done():
                return
            try:
                prepared = operation.result()
            except Exception as error:
                code = error.error_code if isinstance(error, HarnessPreparationError) else None
                await self._failed(execution, error, code or "initialization_error")
                return
            if prepared is None:
                await self._interrupt("user")
                return
            await self._input_ready(execution, prepared)
            return
        if execution.phase in {"prepare", "resume"}:
            operation = execution.operation
            assert operation is not None
            if not operation.done():
                return
            try:
                result = operation.result()
            except Exception as error:
                self._retire_resume_candidate(execution)
                code = error.error_code if isinstance(error, HarnessPreparationError) else None
                await self._failed(execution, error, code or "backend_exception")
                return
            if execution.phase == "prepare":
                execution.prepared = result
                await self._prepare_attempt(execution, result)
            else:
                prepared = execution.prepared
                assert prepared is not None
                resume_id, mcp_safe = result
                if not mcp_safe:
                    prepared.backend.block_acp_mcp_for_history()
                await self._begin_attempt(execution, prepared, prepared.backend, reused=False, resume_id=resume_id)
            return
        if execution.phase in {"start", "stream"}:
            await self._consume_runtime(execution)
            await self._steering(execution)
            return
        if execution.phase == "retire":
            if any(not resource.task.done() for resource in session._run.retirements.values()):
                return
            if (execution.deadline is not None and execution.deadline.task is not None
                    and not execution.deadline.task.done()):
                return
            # A retry may rearm the same overall limit with a new timer.
            # The retired attempt's cancelled timer can no longer wake it.
            execution.deadline = None
            try:
                for resource in session._run.retirements.values():
                    resource.task.result()
            except Exception as error:
                await self._failed(execution, error, "backend_exception")
                return
            await self._decide(execution)
            return
        if execution.phase == "retry":
            if execution.operation is not None and not execution.operation.done():
                return
            assert execution.prepared is not None and execution.turn is not None
            configured = capture_configuration(execution.prepared.configured)
            configured.claude_session_id = session.claude_session_id
            execution.operation = self.task(self._prepare_retry(configured, execution.prepared, execution.turn.current_prompt),
                                            f"request-retry-{execution.request.request_id}")
            execution.phase = "prepare"
            return
        if execution.phase == "terminal":
            if not self._confirm_retired(execution):
                return
            if execution.completion_reason is not None and not execution.frames and not execution.prefix:
                await self._finish(execution)
                return
            if execution.publication_failed and not execution.frames and not execution.prefix:
                await self._finish(execution)
                return
            if execution.terminal is not None and (execution.terminal.delivered or execution.terminal.error is not None):
                await self._finish(execution)

    async def _prepare_input(self, configured: Session, request: SessionRequest, execution: Execution) -> _PreparedInput | None:
        manager = self.owner.manager
        if not await claim_input(manager, configured.id, request.request_id):
            return None
        if request.source == "human" and request.operation == "message":
            # Publish the claim observation before attachment or Git work.
            execution.human_message_claimed = True
            self.owner.wake()
        await validate_claimed_attachments(manager, configured.id, request.request_id)
        await require_retired_writers(manager, configured.id)
        try:
            require_rewind_worktree(configured.working_dir, configured.fork_metadata)
        except WorktreeChanged as error:
            raise HarnessPreparationError(str(error), error_code="fork_worktree_changed") from error
        if request.operation == "compact":
            if not request.native_session_id or configured.claude_session_id != request.native_session_id:
                raise ValueError("The original native history is no longer available to compact")
            return _PreparedInput((), (), None, None, None)
        if configured.user_id is None:
            raise AttachmentUnavailable()
        files = await asyncio.to_thread(validate_message_attachments, configured.id, request.attachment_ids,
                                        user_id=configured.user_id)
        head, clean, ignored = await fork_helpers.capture_git_anchor(
            configured.working_dir, db=manager.db, session_id=configured.id, fork_metadata=configured.fork_metadata,
        )
        return _PreparedInput(
            tuple(AttachmentMetadata(id=item.id, filename=item.filename, size=item.size, mime_type=item.mime_type) for item in files),
            tuple(str(item.path) for item in files), head, clean, ignored,
        )

    async def _input_ready(self, execution: Execution, prepared: _PreparedInput) -> None:
        from ..knowledge import render
        from ..wiki.tasks import command_prompt, tasks
        from .handoff import (
            FINISH_TICKET_INSTRUCTIONS,
            TICKET_BATCH_CANDIDATE_INSTRUCTIONS,
            TICKET_BATCH_RETURN_STATES,
            updated_batch_context,
        )

        session, manager, request = self.owner.session, self.owner.manager, execution.request
        if request.operation == "compact":
            self.notify_status(SessionStatus.running)
            diagnostic = execution.preparation_diagnostic = PreparationDiagnostic()
            execution.operation = self.task(self._prepare_run(capture_configuration(session), "", diagnostic,
                request_id=request.request_id, compact=True), f"request-prepare-{request.request_id}")
            execution.phase = "prepare"
            self.owner.wake()
            return
        knowledge = request.knowledge_context
        assert knowledge is not None
        batch_state = None
        if request.batch_return:
            batch_state = await manager.input_database().ticket_batch_state(session.id, knowledge.origin.request_id)
            updated = await updated_batch_context(manager, session, knowledge) if batch_state in TICKET_BATCH_RETURN_STATES else None
            if updated is None:
                request.started = False
                await self._interrupt("user")
                return
            request.knowledge_context = knowledge = updated
        mode = tasks.mode_for(session, knowledge.mode, request_id=request.request_id)
        assignment = tasks.assignments.get(session.id)
        worker = assignment and assignment.get("assigned_request_id") in {None, request.request_id}
        if mode == "maintain" and not knowledge.maintenance.may_submit and not worker:
            mode = "read"
        if request.batch_return:
            # A pending human scope decision can still take priority while
            # preparation runs. Publish at the original business-write boundary.
            execution.deferred_return_input = prepared
        else:
            try:
                await self._record_message_input(execution, prepared)
            except TicketHandoffActivationClosed:
                execution.completion_reason = "handoff_authorization_changed"
                execution.phase = "terminal"
                self.owner.wake()
                return
        self._bind_message_context(request, mode)
        execution.phase = "prepare"
        self.notify_status(SessionStatus.running)
        prompt = command_prompt(request.prompt, mode)
        scope_message = ""
        if request.ticket_batch_candidate_for and prompt != request.prompt:
            scope_message = (
                "\n\nThe exact human message for scope confirmation follows as a JSON string.\n"
                + json.dumps(request.prompt, ensure_ascii=False)
            )
        if knowledge.origin.request_id != request.request_id:
            prompt = render(knowledge) + "\n\n" + prompt
        if request.ticket_batch_candidate_for:
            prompt = TICKET_BATCH_CANDIDATE_INSTRUCTIONS + scope_message + "\n\n" + prompt
        if batch_state == "finishing":
            prompt = FINISH_TICKET_INSTRUCTIONS + "\n\n" + prompt
        prompt = _augment_prompt_with_attachments(prompt, list(prepared.paths))
        configured = capture_configuration(session)
        if await self._overall_expired(execution):
            return
        diagnostic = execution.preparation_diagnostic = PreparationDiagnostic()
        execution.operation = self.task(self._prepare_run(configured, prompt, diagnostic, request_id=request.request_id),
                                        f"request-prepare-{request.request_id}")
        self.owner.wake()

    def _bind_message_context(self, request: QueuedPrompt, mode: str | None) -> None:
        from ..wiki.tasks import tasks

        session, knowledge = self.owner.session, request.knowledge_context
        assert knowledge is not None
        session._run.knowledge_context, session._run.wiki_mode = knowledge, mode
        session._run.wiki_task_id = tasks.open(session, mode, knowledge.trusted_request,
                                              request_id=request.request_id, knowledge=knowledge) if mode in {"auto", "read", "maintain"} else None

    async def _commit_batch_return(self, execution: Execution) -> None:
        from ..mcp_identity import work_is_open
        from .handoff import confirmed_handoff_opening

        if self.current is not execution or execution.interrupted or not work_is_open(execution.request.work_id):
            raise SessionAdmissionClosed("The original ticket return no longer has input authority")
        if execution.deferred_return_input is not None:
            if opening := execution.request.return_handoff_parent:
                database = self.owner.manager.input_database()
                row = await database.get_submission_for_request(self.owner.session.id, opening)
                if row is None or not confirmed_handoff_opening(row):
                    raise SessionAdmissionClosed("The calling ticket's native opening did not finish successfully")
            await self._record_message_input(execution, execution.deferred_return_input)
            execution.deferred_return_input = None
            self.owner.wake()

    async def _record_message_input(self, execution: Execution, prepared: _PreparedInput) -> None:
        from ..knowledge import encode

        session, manager, request = self.owner.session, self.owner.manager, execution.request
        assert isinstance(request, QueuedPrompt) and request.knowledge_context is not None
        knowledge = request.knowledge_context
        message = MessageContent(role=MessageRole.user, type="text", content=request.prompt,
                                 attachments=list(prepared.attachments), tool_input={"request_context": {
                                     "request_id": request.request_id, "source": request.source,
                                     "work_id": request.work_id, "knowledge": json.loads(encode(knowledge)),
                                 }})
        assert message.tool_input is not None
        if request.source == "handoff":
            message.tool_input["handoff_id"] = request.delivery_id
            message.tool_input["request_context"]["handoff_scope_verified"] = True
        if request.batch_return:
            message.tool_input["request_context"]["batch_return"] = True
        seq = await manager._persist_message(session, message, git_head=prepared.git_head,
            git_status_clean=prepared.git_clean, git_ignored_baseline=prepared.git_ignored_baseline)
        if request.source == "handoff":
            session.claude_session_id = None
            session.context_state = None
            self.context_changed()
        event: dict[str, Any] = {"type": "user_message", "session_id": session.id, "content": request.prompt, "tool_input": message.tool_input}
        if prepared.attachments:
            event["attachments"] = [item.model_dump() for item in prepared.attachments]
        execution.frames.append(manager._tag_persisted(event, seq, message))

    async def _prepare_run(self, configured: Session, prompt: str, diagnostic: PreparationDiagnostic,
                           *, request_id: str, compact: bool = False) -> _PreparedRun:
        manager = self.owner.manager
        if not compact:
            database = manager.input_database()
            try:
                configured.claude_session_id, configured.fork_needs_replay, configured.fork_metadata = (
                    await database.session_input_history(configured.id, request_id))
            except ValueError as error:
                raise HarnessPreparationError(str(error), error_code="replay_installation_unknown") from error
            try:
                require_rewind_worktree(configured.working_dir, configured.fork_metadata)
            except WorktreeChanged as error:
                raise HarnessPreparationError(str(error), error_code="fork_worktree_changed") from error
            if configured.fork_needs_replay:
                from .handoff import recheck_replay_scope

                cutoff = configured.fork_after_seq if configured.fork_after_seq is not None else -1
                copied = await database.load_messages(configured.id, max_seq=cutoff)
                replay = await recheck_replay_scope(database, [MessageContent(**row) for row in copied],
                                                    user_id=configured.user_id)
                prompt = fork_helpers.wrap_for_fork_replay(prompt, replay)
        configured, agent = await manager.capture_request_configuration(configured)
        harness = get_harness(configured.backend)
        try:
            credential = await manager._resolve_credential(configured, agent, harness)
        except CredentialBindingError as error:
            source = 'session override' if configured.credential_id else 'Agent default'
            entry = 'Sign-in in the conversation settings'
            if not configured.credential_id:
                entry = f'Agent settings or {entry}'
            raise ValueError(f'{configured.backend}: credential_id from {source}. {error} Use {entry}.') from error
        diagnostic.credential = credential
        effective = effective_settings(configured, agent)
        effort, tier, model = effective["reasoning_effort"], effective["service_tier"], effective["model"]
        catalog = await model_settings_for(
            manager.input_database(), configured.backend, effective["credential_id"], configured.user_id,
            working_dir=configured.working_dir, model=model or "", cached_only=True,
        ) if harness.profile.discover_model_settings is not None else await harness.discover_model_settings(credential)
        try:
            validate_controls(catalog, model, effort, tier, allow_unknown=True)
        except ModelControlError as error:
            raise ValueError(error.describe(
                configured.backend, inherited=not bool(getattr(configured, error.field)),
            )) from error
        connectors = await manager._load_connectors(agent)
        if configured.user_id is None:
            raise ValueError("The session has no file owner")
        backend = manager._make_run(configured, agent, connectors)
        prompt = await self._prepare_backend_input(configured, backend, prompt, compact=compact)
        return _PreparedRun(configured, agent, credential, connectors, backend, prompt,
                            context_binding(context_target(configured, agent), configured.context_state))

    async def _prepare_retry(self, captured: Session, prepared: _PreparedRun, prompt: str) -> _PreparedRun:
        backend = self.owner.manager._make_run(captured, prepared.agent, prepared.connectors)
        backend.continue_configuration(prepared.backend)
        prompt = await self._prepare_backend_input(captured, backend, prompt)
        return replace(prepared, configured=captured, backend=backend, prompt=prompt)

    async def _prepare_backend_input(
        self, configured: Session, backend: HarnessRun, prompt: str, *, compact: bool = False,
    ) -> str:
        if configured.user_id is None:
            raise ValueError("The session has no file owner")
        if not compact and not backend.profile.inline_large_inputs:
            prompt = await asyncio.to_thread(spill_if_large, configured.id, prompt, user_id=configured.user_id)
        if configured.agent_id:
            from ..agent_memory import ensure_agent_dirs
            await asyncio.to_thread(ensure_agent_dirs, configured.agent_id, configured.user_id)
        return prompt

    async def _prepare_attempt(self, execution: Execution, prepared: _PreparedRun) -> None:
        if await self._overall_expired(execution):
            return
        session = self.owner.session
        backend, reused = prepared.backend, False
        held = session._run.backend
        if held is not None:
            if (execution.request.operation == "message" and held.reusable and held.is_alive()
                    and held.spawn_signature(session.working_dir, prepared.credential)
                    == backend.spawn_signature(session.working_dir, prepared.credential)):
                backend, reused = held, True
            else:
                self.retire(held, "configuration_changed")
                # The completed preparation remains the original result; do
                # not replace an unretired writer with its candidate.
                return
        if session._run.retirements:
            return
        if not reused:
            # A preceding writer can commit a newer history before it exits.
            # Keep the candidate owned while waiting for the post-exit read.
            database = self.owner.manager.input_database()

            async def read_resume() -> tuple[str | None, bool]:
                if backend.profile.native_input_transport == "antigravity-acp":
                    return await database.get_acp_resume(session.id)
                return await database.get_session_resume_id(session.id), True

            execution.operation = self.task(read_resume(), f"request-resume-{execution.request.request_id}")
            execution.phase = "resume"
            return
        await self._begin_attempt(execution, prepared, backend, reused=reused)

    async def _begin_attempt(
        self, execution: Execution, prepared: _PreparedRun, backend: HarnessRun, *, reused: bool, resume_id: str | None = None,
    ) -> None:
        if await self._overall_expired(execution):
            return
        session = self.owner.session
        harness = Harness(backend.profile)
        if execution.turn is None:
            execution.turn = _Turn(
                prepared.prompt, harness,
                effective_settings(prepared.configured, prepared.agent)["credential_id"],
                execution.settlement,
                operation=execution.request.operation,
            )
        else:
            execution.turn.harness = harness
        # Native preparation already owns its first attempt identity. A retry
        # after an actual attempt still gets a fresh identity.
        attempt_id = execution.settlement.attempt_id if execution.attempt is None else None
        attempt = _Attempt(backend, prepared.prompt, reused, attempt_id=attempt_id or uuid.uuid4().hex)
        attempt.credential = backend.credential if reused else prepared.credential
        attempt.context_binding = prepared.context_binding
        if not reused:
            session.claude_session_id = resume_id
        if execution.request.operation == "compact" and session.claude_session_id != execution.request.native_session_id:
            execution.attempt = attempt
            await self._failed(execution, ValueError("The original native history changed before compaction"), "native_history_changed")
            return

        await self.owner.questions.handle(BeginQuestionAttempt(attempt.attempt_id, attempt.watchdog))
        if await self._overall_expired(execution):
            await self.owner.questions.handle(EndQuestionAttempt(attempt.attempt_id, "hard_cap", ()))
            return
        if execution.attempt is None and execution.request.operation == "message":
            session.fork_needs_replay = prepared.configured.fork_needs_replay
            session.fork_metadata = prepared.configured.fork_metadata
        execution.attempt = attempt
        backend.bind_turn_deadline(execution.settlement.overall_deadline)
        database = self.owner.manager.input_database()
        input_changed, wake = execution.input_changed, self.owner.wake
        inline_proofs = execution.committed_inline_proofs
        request_id, history_attempt_id = execution.request.request_id, attempt.attempt_id
        backend_name = backend.profile.backend
        return_input = CommitBatchReturn(request_id, history_attempt_id) if execution.deferred_return_input is not None else None

        async def record_input(evidence: NativeInputEvidence, *, only_if_reserved: bool = False) -> None:
            if return_input is not None and evidence.kind == "start" and evidence.state == "unknown":
                await self.owner.call_runtime(return_input)
            await database.record_native_input(session.id, evidence.input_id, evidence,
                                               process_group=backend.process_group_id,
                                               execution_identity=(request_id, history_attempt_id),
                                               only_if_reserved=only_if_reserved)
            if (evidence.transport == "antigravity-acp" and evidence.kind == "steer"
                    and (evidence.state == "accepted" or evidence.state == "rejected")):
                inline_proofs.append((evidence.input_id, evidence.state))
            # Report a committed read-model change to the original Owner.
            # Coalescing notifications does not replace the saved evidence.
            input_changed.set()
            wake()

        backend.bind_input_recorder(record_input)
        generation = self.owner.manager._dispatch_generation
        record_history_effect = session.fork_needs_replay or (
            execution.request.source == "handoff" and backend_name == "claude-code")

        async def record_history(native_id: str | None, may_have_run: bool) -> None:
            if return_input is not None and native_id is None and may_have_run:
                await self.owner.call_runtime(return_input)
            if not record_history_effect:
                return
            if native_id is not None and backend.profile.native_input_transport == "antigravity-acp":
                await database.record_input_history(session.id, request_id, history_attempt_id,
                    generation, backend_name, native_id, may_have_run,
                    require_live=backend.require_live_input_history_commit)
            else:
                await database.record_input_history(session.id, request_id, history_attempt_id,
                    generation, backend_name, native_id, may_have_run)
            input_changed.set()
            wake()

        backend.bind_input_history_recorder(
            record_history if record_history_effect or (return_input is not None and backend.profile.native_input_transport is None)
            else None)
        backend.bind_questions(self.owner.wake)
        observation = session._request_observations.get(execution.request.request_id)
        if observation is not None:
            observation._attempts.append(AttemptResource(execution.request.request_id, attempt.attempt_id,
                execution.request.work_id, backend.run_lease_id, backend.retirement_observation))
        execution.settlement.attempt_id = attempt.attempt_id
        session._run.backend, session._run.held_since = backend, None
        backend.bind_tool_context(execution.request.request_id, attempt.attempt_id)
        backend.set_idle_handler(partial(
            self.owner.manager._handle_idle_event, session.id, backend=backend,
            request_id=execution.request.request_id, attempt_id=attempt.attempt_id,
            run_lease_id=backend.run_lease_id, work_id=execution.request.work_id,
        ))
        activity = execution.activity = _Activity()
        execution.activity_token = backend.bind_activity(activity.observe)
        started_at, watchdog = execution.settlement.started_at, attempt.watchdog
        assert started_at is not None
        overall_limit = execution.settlement.overall_limit
        backend.bind_observation_clock(lambda at: {
            "overall_elapsed_ms": max(0, at - started_at) * 1000,
            "idle_elapsed_ms": max(0, at - watchdog["last"]) * 1000,
            "overall_limit_ms": overall_limit * 1000 if overall_limit > 0 else None,
            "idle_limit_ms": settings.turn_idle_timeout_seconds * 1000 if settings.turn_idle_timeout_seconds > 0 else None,
            "idle_suspended": bool(watchdog.get("waiting_questions")),
        })
        execution.frames.append({"type": "attempt_started", "session_id": session.id,
                                 "request_id": execution.request.request_id, "attempt_id": attempt.attempt_id})
        execution.start_ended, execution.stream_ended = False, False
        if reused:
            backend.prepare_turn_stream()
        # A new Harness stream is readable before spawn/stdin finishes. A
        # reused stream was synchronously reset above before this read begins.
        reader = execution.reader = RuntimeReader(backend, execution.request.request_id, attempt.attempt_id,
            backend.run_lease_id, execution.request.work_id)
        reader.task = self.task(reader.read(backend.stream(), self.owner.wake), f"runtime-read-{attempt.attempt_id}")
        execution.operation = self.task(self._start_original(
            backend, prepared.prompt, reused, prepared.configured.working_dir,
            session.claude_session_id, prepared.credential, session._run.wiki_task_id,
            compact=execution.request.operation == "compact", overall_deadline=execution.settlement.overall_deadline,
        ), f"runtime-start-{attempt.attempt_id}")
        execution.phase = "start"
        self._arm_deadline(execution)

    async def _start_original(
        self, backend: HarnessRun, prompt: str, reused: bool, working_dir: str,
        resume_id: str | None, credential: HarnessCredential | None, wiki_task_id: str | None,
        *, compact: bool, overall_deadline: float | None,
    ) -> None:
        if overall_deadline is not None and time.monotonic() >= overall_deadline:
            return  # The task completion wakes the Owner to apply the original deadline.
        backend.bind_wiki_task(wiki_task_id)
        if compact:
            await backend.start_compact(working_dir, resume_id, credential=credential)
        elif reused:
            await backend.write_turn_input(prompt)
        else:
            await backend.start(prompt, working_dir, resume_id, credential=credential)

    def _arm_deadline(self, execution: Execution) -> None:
        if execution.interrupted or execution.settlement.outcome is not None:
            return
        attempt = execution.attempt if execution.phase in {"start", "stream"} else None
        if attempt is not None and attempt.backend.captures_retirement_output and not attempt.backend.question_admission_open:
            # The original run has frozen execution and started its bounded
            # retirement. Late records cannot restart the active root's clock.
            if execution.deadline is not None:
                execution.deadline.cancel()
                execution.deadline = None
            return
        overall = execution.settlement.overall_deadline
        deadlines = [overall] if overall is not None else []
        if attempt is not None and settings.turn_idle_timeout_seconds > 0 and not attempt.watchdog.get("waiting_questions"):
            deadlines.append(attempt.watchdog["last"] + settings.turn_idle_timeout_seconds)
        if execution.deadline is None:
            if not deadlines and attempt is None:
                return
            deadline = execution.deadline = RuntimeDeadline()
            deadline.task = self.task(deadline.wait(self.owner.wake), f"runtime-deadline-{execution.request.request_id}")
        execution.deadline.when = min(deadlines) if deadlines else None
        execution.deadline.expired = False
        execution.deadline.changed.set()

    async def _deadline(self, execution: Execution) -> None:
        if execution.interrupted or execution.settlement.outcome is not None:
            return
        if execution.phase in {"input", "prepare", "resume", "retry"}:
            await self._overall_expired(execution)
            return
        attempt = execution.attempt
        if execution.phase not in {"start", "stream"} or attempt is None or attempt.timeout is not None:
            return
        activity = execution.activity
        if activity is not None and activity.latest > activity.consumed:
            activity.consumed = activity.latest
            attempt.touch(activity.latest)
            self._arm_deadline(execution)
        if attempt.backend.captures_retirement_output and not attempt.backend.question_admission_open:
            self._arm_deadline(execution)
            return
        deadline = execution.deadline
        now = time.monotonic()
        if execution.settlement.overall_expired_at(now):
            reason = ("overall", execution.settlement.overall_limit)
        elif deadline is None or not deadline.expired:
            return
        elif (settings.turn_idle_timeout_seconds > 0 and not attempt.watchdog.get("waiting_questions")
              and now - attempt.watchdog["last"] >= settings.turn_idle_timeout_seconds):
            reason = ("idle", settings.turn_idle_timeout_seconds)
        else:
            self._arm_deadline(execution)
            return
        await self._stop_timed_out_attempt(execution, reason)

    async def _stop_timed_out_attempt(self, execution: Execution, reason: tuple[str, int]) -> None:
        attempt = execution.attempt
        assert attempt is not None
        attempt.watchdog["tripped"] = reason
        if execution.deadline is not None:
            execution.deadline.cancel()
        self.owner.session._steer_open = False
        execution.retirement = self.retire(attempt.backend, "parent_timeout")
        if execution.operation is not None:
            if not execution.start_ended:
                # The start may finish at the same deadline the Owner selected.
                execution.operation.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            if not execution.operation.done():
                execution.operation.cancel()
        execution.start_ended = True
        if attempt.backend.captures_retirement_output:
            # Budget cancellation freezes execution, but the original reader
            # still records its finite shutdown prefix under the old identity.
            execution.phase = "stream"
        else:
            if execution.reader is not None and execution.reader.task is not None and not execution.reader.task.done():
                execution.reader.task.cancel()
            execution.stream_ended = True
            execution.phase = "retire"
        await self._end_questions(execution, "hard_cap" if reason[0] == "overall" else "idle_timeout")

    async def _consume_runtime(self, execution: Execution, *, consume_events: bool = True) -> None:
        session, manager, attempt = self.owner.session, self.owner.manager, execution.attempt
        assert attempt is not None
        if attempt.backend.captures_retirement_output and attempt.backend.retirement_state == "failed":
            # The original failed resource must reach Manager takeover even
            # when its product reader is held by a slow notification prefix.
            await attempt.backend.wait_retirement()
        if not execution.start_ended and execution.operation is not None and execution.operation.done():
            execution.start_ended = True
            try:
                execution.operation.result()
            except HarnessDeadlineExceeded:
                if not execution.interrupted:
                    await self._stop_timed_out_attempt(execution, ("overall", execution.settlement.overall_limit))
                    return
            except HarnessPreparationError as error:
                attempt.preparation_failed = True
                preparation_event = HarnessEvent(type="error", content=str(error), error_code=error.error_code,
                                                 error_details=error.error_details)
                if error.error_details is not None:
                    frames = await manager._handle_stream_event(session, attempt, preparation_event)
                    for frame in frames:
                        frame.setdefault("request_id", execution.request.request_id)
                        frame.setdefault("work_id", execution.request.work_id)
                        frame["attempt_id"] = attempt.attempt_id
                    execution.frames.extend(frames)
                else:
                    manager._capture_error_text(attempt, preparation_event)
                execution.stream_ended = True
                if execution.reader is not None:
                    assert execution.reader.task is not None
                    execution.reader.task.cancel()
            except asyncio.CancelledError:
                from ..mcp_identity import work_is_open
                if not work_is_open(execution.request.work_id):
                    # Revocation can abort spawn before CloseWork reaches this
                    # Owner. Settle and retire the original execution here.
                    await self._interrupt("user")
                    return
                if attempt.timeout is None and not execution.interrupted:
                    raise
            except Exception as error:
                if execution.interrupted:
                    # A start waiter can finish with a real refusal while Stop
                    # records its already selected outcome. Retain that proof
                    # and keep draining the original reader; ordinary failure
                    # cleanup would cancel the finite prefix Stop still owns.
                    manager._capture_error_text(attempt, HarnessEvent(type="error", content=str(error)))
                    logger.info("Backend start ended after interruption session=%s request=%s error_type=%s\n%s",
                                session.id, execution.request.request_id, type(error).__name__, attempt.backend.format_exception(error))
                else:
                    await self._failed(execution, error, "backend_exception")
                    return
            else:
                session._steer_open = bool(execution.request.operation == "message" and attempt.backend.can_steer and attempt.result is None)
                execution.phase = "stream"
                group = attempt.backend.process_group_id
                if group is not None and manager.db is not None:
                    await manager.db.note_submission_process(session.id, execution.request.request_id, group)
        reader = execution.reader
        if (consume_events and not execution.stream_ended and reader is not None
                and (reader.ready or reader.task is not None and reader.task.done())):
            try:
                if reader.ready:
                    event = reader.take()
                else:
                    assert reader.task is not None
                    reader.task.result()
                    event = None
            except Exception as error:
                await self._failed(execution, error, "backend_exception")
                return
            if event is None:
                execution.stream_ended = True
                session._steer_open = False
                await self._end_questions(execution)
            else:
                frames = await manager._handle_stream_event(session, attempt, event)
                for frame in frames:
                    frame.setdefault("request_id", execution.request.request_id)
                    frame.setdefault("work_id", execution.request.work_id)
                    frame["attempt_id"] = attempt.attempt_id
                execution.frames.extend(frames)
                self._arm_deadline(execution)
                self.owner.wake()
        if execution.stream_ended and execution.start_ended and self.steer is None:
            if execution.activity_token is not None:
                attempt.backend.unbind_activity(execution.activity_token)
                execution.activity_token = None
            if execution.deadline is not None:
                execution.deadline.cancel()
                execution.deadline = None
            session._steer_open = False
            if session._steer_queue:
                session._pending_queue.extend(session._steer_queue)
                session._pending_queue.sort(key=lambda request: request.order)
                session._steer_queue.clear()
            if manager._turn_ended_cleanly(attempt) and session._run.backend is attempt.backend:
                session._run.held_since = time.monotonic()
            else:
                execution.retirement = self.retire(attempt.backend, "parent_error" if attempt.failed else "parent_done")
            execution.phase = "retire"
            self.owner.wake()

    async def _decide(self, execution: Execution) -> None:
        session, manager, turn, attempt = self.owner.session, self.owner.manager, execution.turn, execution.attempt
        assert turn is not None and attempt is not None
        if self.owner.questions.mcp_calls:
            return
        settlement = execution.settlement
        timeout = attempt.timeout
        overall_timeout = (timeout is not None and timeout[0] == "overall") or attempt.overall_expired_at_end(settlement)
        overall_timeout_before_input = overall_timeout and not attempt.backend.input_may_have_run
        # The retired writer's unsent-input proof is enough to settle its hard
        # cap. A pending history projection still belongs to this execution.
        if execution.input_history is not None and not overall_timeout_before_input:
            return
        if execution.request.source == "handoff":
            turn.continuation_id = session.claude_session_id
        elif attempt.conversation_id is not None:
            turn.continuation_id = attempt.conversation_id
        if attempt.result is not None and attempt.result.cost is not None:
            settlement.cost = (settlement.cost or 0) + attempt.result.cost
        if session.fork_needs_replay and manager.db is not None and not overall_timeout_before_input:
            # A retry needs the committed installation fact too. Its generic
            # continuation cannot stand in for the original replay input.
            session.claude_session_id, session.fork_needs_replay, session.fork_metadata = await manager.db.session_input_history(
                session.id, execution.request.request_id)
        handoff_unconfirmed = False
        handoff_started = False
        if execution.request.source == "handoff" and attempt.backend.input_may_have_run:
            original = await manager.input_database().get_submission_for_request(session.id, execution.request.request_id)
            handoff_unconfirmed = not (original and original["payload"].get("fresh_native_id"))
            handoff_started = bool(original and ticket_started_native_id(original["payload"]))
        if handoff_unconfirmed:
            from .runtime_types import _Decision
            unconfirmed_message = ("The receiving ticket started. Native input delivery remains unconfirmed." if handoff_started else
                                   "The fresh native history has not confirmed this handoff input.")
            decision = _Decision.stop({"code": "handoff_input_unconfirmed", "message":
                                       f"{unconfirmed_message} Check the original handoff ID before continuing."})
        else:
            decision = await manager._after_attempt(session, turn, attempt)
        if decision.retry:
            self._capture_recording(execution)
            if attempt.failed and attempt.error_text:
                execution.frames.append(await manager._recovery_frame(
                    session, code="attempt_failed", phase="diagnostic", message=attempt.error_text,
                ))
            execution.frames.extend({**event, "retrying": True} for event in decision.events)
            if decision.prompt is not None:
                turn.current_prompt = decision.prompt
            execution.operation = self.task(asyncio.sleep(decision.delay), f"runtime-retry-{attempt.attempt_id}")
            execution.phase = "retry"
            self._arm_deadline(execution)
            self.owner.wake()
            return
        detail = decision.events[-1] if decision.events else {}
        issues = {**settlement.protocol_issues, **attempt.backend.protocol_issues}
        from .mcp_questions import resolved_input_gap
        input_only = not settlement.protocol_issues and resolved_input_gap(attempt)
        recording_failed = (bool(issues) and not input_only
                            if attempt.backend.profile.native_input_transport is not None
                            else bool(issues.get("fatal_protocol_error")))
        compact_unconfirmed = execution.request.operation == "compact" and attempt.backend.compact_result.unconfirmed
        failed = attempt.failed or attempt.timeout is not None or recording_failed or compact_unconfirmed or handoff_unconfirmed
        reason = detail.get("message")
        if compact_unconfirmed and not reason:
            reason = "Native compaction effects could not be confirmed; this operation will not run again automatically."
        raw = attempt.result.content if attempt.result else attempt.error_text
        if failed and raw:
            reason = f"{reason}\n{raw}" if reason else raw
        if failed and not reason:
            if attempt.result is None:
                reason = "Backend ended without a terminal result; process diagnostics are available in the server log"
            elif attempt.result.error_code == "native_turn_interrupted":
                reason = "The backend interrupted the model turn."
            elif recording_failed and not attempt.result.is_error:
                reason = ("The model turn completed, but declared final output was not confirmed in the saved transcript."
                          if issues.get("native_final_missing") else
                          "The model turn completed, but required tool results were not confirmed."
                          if issues.get("native_collection_incomplete") else
                          "The model turn completed, but required protocol records could not be validated.")
            else:
                reason = "The backend reported a failed terminal result."
        status: Literal["success", "failed", "interrupted"] = "failed" if failed else "success"
        if (attempt.result is not None and attempt.result.error_code == "native_turn_interrupted"
                and attempt.timeout is None and not attempt.backend.collection_preceded_terminal):
            status = "interrupted"
        await self.settle(execution, status=status,
                                   message=reason, code=detail.get("code"), result=attempt.result,
                                   metadata=detail, provider_code=attempt.failure_code)
        execution.phase = "terminal"
        self.owner.wake()

    @staticmethod
    def _capture_recording(execution: Execution) -> None:
        attempt, settlement = execution.attempt, execution.settlement
        assert attempt is not None
        for kind, count in attempt.backend.protocol_issues.items():
            settlement.protocol_issues[kind] = settlement.protocol_issues.get(kind, 0) + count
        from .mcp_questions import input_gap_receipts
        settlement.protocol_locations.extend({**location, "attempt_id": attempt.attempt_id,
            **({"local_input_cleanup": proofs} if (proofs := input_gap_receipts(attempt, location)) else {})}
            for location in attempt.backend.protocol_locations[:max(0, 8 - len(settlement.protocol_locations))])

    async def _overall_expired(self, execution: Execution) -> bool:
        if not execution.settlement.overall_expired_at(time.monotonic()):
            return False
        if execution.deadline is not None:
            execution.deadline.cancel()
        if execution.phase == "retry" and execution.operation is not None:
            execution.operation.cancel()
        session, manager = self.owner.session, self.owner.manager
        event = await manager._surface_turn_timeout(
            session, reason="overall", limit=execution.settlement.overall_limit,
            backend=session.backend, retries=execution.settlement.recovery["idle"],
        )
        request = execution.request
        rejected_input = None
        if (execution.phase == "input" and execution.settlement.attempt_id is None
                and isinstance(request, QueuedPrompt) and request.source == "human"):
            rejected_input = {"content": request.prompt, "attachment_ids": request.attachment_ids}
        await self.settle(
            execution, status="failed",
            message=event["message"], code=event["code"],
            rejected_input=rejected_input,
        )
        # Keep the preparation phase until the selected outcome's cleanup
        # joins the original task and retires any candidate it returns.
        return True

    async def _failed(self, execution: Execution, error: Exception, code: str) -> None:
        session = self.owner.session
        session._steer_open = False
        backend = execution.attempt.backend if execution.attempt is not None else None
        native = backend is not None and backend.captures_retirement_output
        if not native and execution.reader is not None and execution.reader.task is not None:
            execution.reader.task.cancel()
        if execution.deadline is not None:
            execution.deadline.cancel()
        if self.steer is not None and self.steer.execution is execution and self.steer.write is not None:
            self.steer.write.cancel()
        credential = execution.prepared.credential if execution.prepared is not None else None
        if credential is None and execution.preparation_diagnostic is not None:
            credential = execution.preparation_diagnostic.credential
        detail = (backend.format_exception(error) if backend is not None else
                  execution.preparation_diagnostic.format_exception(error) if execution.preparation_diagnostic is not None else
                  exception_diagnostic(error, secrets=(settings.auth_token, credential.secret if credential else "")))
        logger.error("Request failed session=%s request=%s error=%s\n%s", session.id,
                     execution.request.request_id, type(error).__name__, detail)
        if backend is not None:
            execution.retirement = self.retire(backend, "parent_error")
        await self._end_questions(execution)
        await self.settle(
            execution, status="failed",
            message=diagnostic_text(str(error), secrets=(settings.auth_token, credential.secret if credential else "")),
            code=error.code if isinstance(error, AttachmentUnavailable) else code,
            rejected_input={"content": execution.request.prompt, "attachment_ids": execution.request.attachment_ids}
                if isinstance(error, AttachmentUnavailable) and execution.request.operation == "message" else None,
            defer_recording=native,
        )
        if native:
            execution.start_ended = True
            if execution.operation is not None and not execution.operation.done():
                execution.operation.cancel()
            if execution.reader is not None and execution.reader.task is not None and execution.reader.task.done():
                execution.stream_ended = True
            execution.phase = "stream"
        else:
            execution.phase = "terminal"
        self.owner.wake()

    def _retire_resume_candidate(self, execution: Execution) -> None:
        if execution.phase == "resume" and execution.prepared is not None:
            execution.retirement = self.retire(execution.prepared.backend, "late_preparation")
            execution.prepared = None

    async def _finish_selected(self, execution: Execution) -> None:
        if self.steer is not None and self.steer.execution is execution:
            return
        for task in (execution.operation, execution.reader.task if execution.reader is not None else None):
            if task is not None and not task.done():
                return
            if task is not None and not task.cancelled():
                try:
                    result = task.result()
                except Exception:
                    pass  # The interrupted resource remains explicitly retired below.
                else:
                    if isinstance(result, _PreparedRun):
                        execution.retirement = self.retire(result.backend, "late_preparation")
                        execution.operation = None
        self._retire_resume_candidate(execution)
        if execution.interrupted and execution.attempt is not None and execution.retirement is None:
            execution.retirement = self.retire(execution.attempt.backend, "user_stop")
        if execution.retirement is not None:
            if not execution.retirement.done():
                return
            execution.retirement.result()
        if any(not resource.task.done() for resource in self.owner.session._run.retirements.values()):
            return
        if not self._confirm_retired(execution):
            return
        if execution.request.started and execution.settlement.event is not None:
            if execution.settlement.seq is None:
                await self._record_terminal(execution)
            execution.phase = "terminal"
            if execution.publication_failed and not execution.frames and not execution.prefix:
                await self._finish(execution)
                return
            if execution.terminal is None:
                return
            if not (execution.terminal.delivered or execution.terminal.error is not None):
                return
        await self._finish(execution)

    def _confirm_retired(self, execution: Execution) -> bool:
        if execution.retired.done():
            return True
        # Every registry entry is a resource of this original Session Owner.
        # Unknown native association denies the business exemption; it cannot
        # make a still-owned runner disappear from execution retirement.
        if self.owner.questions.mcp_calls:
            return False
        if execution.attempt is not None and execution.attempt.backend.has_question_events:
            self.owner.wake()
            return False
        if self.steer is not None and self.steer.execution is execution:
            return False
        for operation in (execution.operation, execution.input_history, execution.reader.task if execution.reader is not None else None,
                          execution.deadline.task if execution.deadline is not None else None):
            if operation is not None and not operation.done():
                return False
        for resource in self.owner.session._run.retirements.values():
            if not resource.task.done():
                return False
            resource.task.result()
        execution.retired.set_result(None)
        if self.owner.session.status is not SessionStatus.idle:
            self.notify_status(SessionStatus.idle)
        return True

    async def _finish(self, execution: Execution) -> None:
        session, manager = self.owner.session, self.owner.manager
        assert self._confirm_retired(execution), "Execution resources must retire before completion"
        if execution.deadline is not None:
            execution.deadline.cancel()
        self._retire_request_context(execution)
        prefix = (*execution.settlement.question_prefix, *self.owner.questions.capture_prefix(execution.request.request_id))
        published = not execution.publication_failed and all(
            notice.publication is not None and notice.publication.delivered for notice in prefix
        ) and all(item.delivered for item in execution.prefix)
        # A stopped, unstarted claim remains in the original pending queue.
        if execution.request.started or not any(item.request_id == execution.request.request_id for item in session._pending_queue):
            await self.complete(execution.request, settlement=execution.settlement,
                                reason=execution.completion_reason or ("request_not_executed" if execution.settlement.outcome is None else None),
                                published=published, execution=execution)
        for inline in session._inline_requests.get(execution.request.request_id, ()):
            await self.complete(inline, settlement=execution.settlement,
                                actual_request_id=execution.request.request_id, published=published, execution=execution)
        session._inline_requests.pop(execution.request.request_id, None)
        session._run.request = None
        self.current = None
        self.notify_status(SessionStatus.idle)
        self.changed()
        if not execution.completed.done():
            execution.completed.set_result(None)
        for other in manager._session_owners.values():
            other.wake()
        if not session._dispatch_paused and not session._pending_queue and not session._admission_closed:
            captured = capture_configuration(session)
            self._idle_action = self.task(manager._enforce_held_cap(keep_session_id=captured.id),
                                          f"session-held-cap-{session.id}")
            manager._start_idle_delivery(session, captured, self._idle_action,
                                         notify=execution.request.operation == "message")

    def _retire_request_context(self, execution: Execution) -> None:
        """Release the original request's grants after its resources retire."""
        from ..wiki.tasks import tasks

        if execution.attempt is not None and execution.activity_token is not None:
            execution.attempt.backend.unbind_activity(execution.activity_token)
            execution.activity_token = None
        session = self.owner.session
        tasks.close(session._run.wiki_task_id)
        session._run.wiki_task_id = session._run.wiki_mode = session._run.knowledge_context = None

    async def _steering(self, execution: Execution) -> None:
        session, manager, attempt = self.owner.session, self.owner.manager, execution.attempt
        assert attempt is not None
        steer = self.steer
        if steer is None:
            if (not session._steer_open or not session._steer_queue or not execution.start_ended
                    or not attempt.backend.steering_open):
                return
            target = attempt.backend.active_input_target
            request = await load_pending_input(manager, session.id, session._steer_queue[0])
            assert request.operation == "message"
            prepared = self.task(self._prepare_steer(
                capture_configuration(session), replace(request), session._run.knowledge_context,
                execution.request.request_id,
            ), f"steer-input-{request.request_id}")
            self.steer = _Steer(request, execution, attempt.backend, session._run.knowledge_context, prepared,
                                target=target)
            return
        acp = steer.target is not None and isinstance(steer.target.provider, AcpSessionTarget)
        if steer.write is None:
            if not steer.prepared.done():
                return
            still_queued = any(request.request_id == steer.request.request_id for request in session._steer_queue)
            retained = still_queued or any(
                request.request_id == steer.request.request_id for request in session._pending_queue
            )
            if (not session._steer_open or self.current is not steer.execution
                    or session._run.backend is not steer.backend
                    or not still_queued or (acp and steer.backend.active_input_target != steer.target)):
                if not steer.prepared.cancelled():
                    steer.prepared.exception()
                if acp and retained:
                    await self._return_steer_to_queue(steer)
                self.steer = None
                self.owner.wake()
                return
            try:
                merged, prepared = steer.prepared.result()
                steer.merged = merged
                request = steer.request
                request.knowledge_context, request.trusted_request, request.wiki_mode = merged, merged.trusted_request, merged.mode
                from ..knowledge import encode
                steer.message = MessageContent(role=MessageRole.user, type="text", content=request.prompt,
                    tool_input={"request_context": {"request_id": request.request_id, "source": request.source,
                        "work_id": request.work_id, "knowledge": json.loads(encode(merged))}})
                if steer.target is not None:
                    assert steer.message.tool_input is not None
                    steer.message.tool_input["native_steer"] = True
                else:
                    steer.seq = await manager._persist_message(
                        session, steer.message, git_head=prepared.git_head, git_status_clean=prepared.git_clean,
                        git_ignored_baseline=prepared.git_ignored_baseline)
                # Constraints are installed before frame I/O can expose them to
                # tools. The original owner restores them if no frame is sent.
                session._run.knowledge_context = merged
                from ..wiki.tasks import tasks
                token = session._run.wiki_task_id
                if token and token in tasks.active:
                    steer.wiki_task_id = token
                    steer.previous_wiki_task = tasks.active[token]
                    steer.installed_wiki_task = replace(tasks.active[token], request=merged.trusted_request, knowledge=merged)
                    tasks.active[token] = steer.installed_wiki_task
                # The original record owns the writer. Native send evidence
                # and entry of the I/O task distinguish uncertainty from an
                # operation cancelled before it could write anything.
                request.started = True
                session._steer_queue[:] = [item for item in session._steer_queue if item.request_id != request.request_id]
                session._inline_requests.setdefault(execution.request.request_id, []).append(request)
                if steer.target is None:
                    session._request_observations[request.request_id].follow(
                        session._request_observations[execution.request.request_id])
                write_args = (steer.backend, request.prompt, session.id, session.user_id,
                              request.request_id, execution.request.request_id, steer.target)

                async def write_original() -> InputDispatch | None:
                    steer.write_entered = True
                    return await self._write_steer(*write_args)

                steer.write = self.task(write_original(), f"steer-write-{request.request_id}")
            except (asyncio.CancelledError, Exception) as error:
                if isinstance(error, Exception):
                    logger.error("Steer preparation failed session=%s error=%s\n%s", session.id,
                                 type(error).__name__, attempt.backend.format_exception(error))
                if acp and retained:
                    await self._return_steer_to_queue(steer)
                self.steer = None
                session._steer_open = False
                self.owner.wake()
            return
        if not steer.write.done():
            return
        request = steer.request
        uncertain = False
        dispatch = None
        try:
            dispatch = steer.write.result()
            delivered = dispatch is not None and dispatch.state == "accepted"
            uncertain = dispatch is not None and dispatch.state != "accepted"
        except (asyncio.CancelledError, Exception) as error:
            # The committed send marker is authoritative even if cancellation
            # happened before the driver coroutine ever began. No marker (or
            # explicit rejection) proves this native input can safely requeue.
            # Stop can seal this host while the Owner is finishing a read.
            stopping = execution.interrupted or steer.backend.native_end_reason in {"user_stop", "service_shutdown"}
            before_write = self._steer_proved_unsent(steer, error)
            if (steer.target is not None and (before_write or not (acp or stopping))
                    and await self._return_steer_to_queue(steer)):
                return
            delivered = False
            uncertain = True
            logger.error("Steer delivery unconfirmed session=%s request=%s error=%s\n%s",
                         session.id, request.request_id, type(error).__name__, steer.backend.format_exception(error))
        if steer.target is not None and (delivered or uncertain):
            assert steer.message is not None
            _, prepared = steer.prepared.result()
            steer.seq = await manager._persist_message(session, steer.message,
                git_head=prepared.git_head, git_status_clean=prepared.git_clean,
                git_ignored_baseline=prepared.git_ignored_baseline)
            session._request_observations[request.request_id].follow(
                session._request_observations[execution.request.request_id])
        if uncertain:
            if steer.target is not None:
                assert steer.message is not None
                execution.frames.append(manager._tag_persisted({"type": "user_message", "session_id": session.id,
                    "content": request.prompt, "tool_input": steer.message.tool_input}, steer.seq, steer.message))
            if acp:
                # The recorder may already have committed a proof for this
                # request. A returned pending dispatch cannot overwrite it.
                execution.apply_inline_proofs()
                waiting = dispatch is not None and dispatch.state == "pending"
                execution.note_inline_dispatch(request.request_id, "pending" if waiting else "unknown")
                self.steer = None
                self.changed()
                return
            await self.complete(request, reason="steer_delivery_unknown", actual_request_id=execution.request.request_id,
                                execution=execution)
        if delivered:
            execution.note_inline_dispatch(request.request_id, "accepted")
            request.started = True
            session._steer_queue[:] = [item for item in session._steer_queue if item.request_id != request.request_id]
            assert steer.message is not None
            execution.frames.append(manager._tag_persisted({"type": "steered", "session_id": session.id,
                "content": request.prompt, "tool_input": steer.message.tool_input}, steer.seq, steer.message))
        else:
            if steer.target is None or not uncertain and not steer.write.cancelled() and steer.write.exception() is None:
                self._restore_steer_context(steer)
            if not uncertain and not steer.write.cancelled() and steer.write.exception() is None:
                request.started = False
                await self.complete(request, reason="account_unavailable")
            session._steer_queue[:] = [item for item in session._steer_queue if item.request_id != request.request_id]
            session._steer_open = False
        self.steer = None
        self.owner.wake()

    async def _return_steer_to_queue(self, steer: _Steer) -> bool:
        session = self.owner.session
        request, execution = steer.request, steer.execution
        if not await self.owner.manager.input_database().requeue_unaccepted_input(session.id, request.request_id):
            return False
        request.started = False
        session._ticket_batch_request_id = None
        if execution.interrupted:
            request.priority = False
        inline = session._inline_requests.get(execution.request.request_id)
        if inline is not None and request in inline:
            inline.remove(request)
        execution.apply_inline_proofs()
        execution.inline_dispatch_states.pop(request.request_id, None)
        if not any(item.request_id == request.request_id for item in (*session._pending_queue, *session._steer_queue)):
            session._pending_queue.append(self._pending_input(request))
        session._pending_queue.extend(session._steer_queue)
        session._pending_queue.sort(key=lambda item: item.order)
        session._steer_queue.clear()
        session._steer_open = False
        if steer.merged is not None:
            self._restore_steer_context(steer)
        self.steer = None
        self.changed()
        return True

    def _pending_steer_count(self, backend: HarnessRun) -> int:
        active = backend.pending_steer_inputs
        steer = self.steer
        writing = steer is not None and steer.write is not None and steer.request.request_id not in active
        return len(self.owner.session._steer_queue) + len(active) + int(writing)

    def _restore_steer_context(self, steer: _Steer) -> None:
        from ..wiki.tasks import tasks

        session = self.owner.session
        if session._run.knowledge_context is steer.merged:
            session._run.knowledge_context = steer.previous
        if (steer.wiki_task_id is not None and steer.previous_wiki_task is not None
                and tasks.active.get(steer.wiki_task_id) is steer.installed_wiki_task):
            tasks.active[steer.wiki_task_id] = steer.previous_wiki_task

    async def _prepare_steer(self, configured: Session, request: QueuedPrompt, previous: Any, owner: str) -> tuple[Any, _PreparedInput]:
        from ..knowledge import AdmittedRequest, RequestRef, revise
        if not await claim_input(self.owner.manager, configured.id, request.request_id, owner=owner):
            raise ValueError("Steer input could not be claimed")
        await validate_claimed_attachments(self.owner.manager, configured.id, request.request_id)
        assert request.knowledge_context is not None
        merged = revise(previous, AdmittedRequest(RequestRef(configured.id, request.request_id, configured.user_id),
                                                 request.knowledge_context, request.work_id),
                        {"prompt": request.prompt if request.trusted_request is None else request.trusted_request}, human=True)
        head, clean, ignored = await fork_helpers.capture_git_anchor(
            configured.working_dir, db=self.owner.manager.db, session_id=configured.id,
            fork_metadata=configured.fork_metadata,
        )
        return merged, _PreparedInput((), (), head, clean, ignored)

    async def _write_steer(
        self, backend: HarnessRun, prompt: str, session_id: str, user_id: str | None,
        request_id: str, owner_request_id: str,
        target: InputTarget | None = None,
    ) -> InputDispatch | None:
        from ..mcp_identity import McpScope, scope_is_live
        database = self.owner.manager.db
        assert database is not None
        group = backend.process_group_id
        if group is not None:
            try:
                await database.note_submission_process(session_id, owner_request_id, group)
            except asyncio.CancelledError as error:
                if target is not None:
                    raise SteerNotAccepted("Native input was cancelled before entering its writer") from error
                raise
        if target is not None and backend.active_input_target != target:
            raise SteerNotAccepted("The original native target ended before writing")
        available = True if target is not None else await database.set_steer_delivery(session_id, request_id, confirmed=False)
        # This check is at actual frame submission, after the final DB await.
        # It captures the original run lease; no current Session is consulted.
        if not available or not scope_is_live(McpScope(session_id, user_id=user_id,
                    run_lease_id=backend.run_lease_id, work_id=backend.work_id)):
            if target is not None and isinstance(target.provider, AcpSessionTarget):
                raise SteerNotAccepted("The original ACP input lease closed before writing")
            return None
        if target is not None:
            return await backend.steer(prompt, input_id=request_id, target=target)
        dispatch = await backend.steer(prompt)
        if dispatch.state == "accepted":
            await database.set_steer_delivery(session_id, request_id, confirmed=True)
        return dispatch

    async def _idle_event(self, command: IdleEvent) -> bool | IdlePublication:
        from ..mcp_identity import McpScope, scope_is_live
        session, manager, backend, event = self.owner.session, self.owner.manager, command.backend, command.event
        if session._run.backend is not backend or not scope_is_live(McpScope(
            session.id, user_id=session.user_id, run_lease_id=command.run_lease_id, work_id=command.work_id,
        )):
            return False
        if event.type == "text_delta":
            return True
        if event.type == "session_started" and event.session_id:
            await manager._remember_resume_id(session, event.session_id)
            return True
        if event.type == "subagent" and event.subagent is not None:
            manager._record_subagent(session, event.subagent)
        message = manager._event_to_message_content(event)
        frame = manager._event_to_ws_message(session.id, event)
        if message is not None:
            seq = await manager._persist_message(session, message)
            if frame is not None:
                manager._tag_persisted(frame, seq, message)
        if frame is not None:
            frame["work_id"] = command.work_id
            frame["request_id"] = command.request_id
            frame["attempt_id"] = command.attempt_id
            pending = IdlePublication(command, frame, session.user_id)
            assert self._idle_publication is None, "The original stdout reader already has a pending frame"
            self._idle_publication = pending
            return pending
        return True

    def end_reports(self, error: BaseException) -> None:
        pending = self._idle_publication
        if pending is not None and pending.reply is not None and not pending.reply.done():
            pending.reply.set_exception(error)

    def published(self, publication: Publication) -> None:
        execution = publication.marker
        if isinstance(execution, Execution):
            if publication.error is not None:
                execution.publication_failed = True
            execution.prefix[:] = [item for item in execution.prefix if item is not publication]
        self.owner.wake()

    async def cleanup(self) -> None:
        """Manager invokes this only after the original owner has ended."""
        execution = self.current
        operations: set[asyncio.Task[Any]] = set()
        if execution is not None:
            if execution.operation is not None:
                operations.add(execution.operation)
                if execution.phase not in {"input", "prepare", "resume"} and not execution.operation.done():
                    execution.operation.cancel()
            for task in (execution.input_history, execution.reader.task if execution.reader is not None else None,
                         execution.deadline.task if execution.deadline is not None else None):
                if task is not None:
                    operations.add(task)
                    if not task.done():
                        task.cancel()
        if self.steer is not None:
            operations.add(self.steer.prepared)
            if self.steer.write is not None:
                operations.add(self.steer.write)
                if not self.steer.write.done():
                    self.steer.write.cancel()
        if self._idle_action is not None:
            operations.add(self._idle_action)
            self._idle_action.cancel()
        # The lifecycle command can itself be waiting for these resources.
        # Its database effect is joined by Manager's full cleanup, afterwards.
        if operations:
            results = await asyncio.gather(*operations, return_exceptions=True)
            for result in results:
                if isinstance(result, _PreparedRun):
                    await result.backend.stop()
        if execution is not None and execution.phase == "resume" and execution.prepared is not None:
            await execution.prepared.backend.stop()
        backend = self.owner.session._run.backend
        if backend is not None:
            await backend.stop()
        for resource in tuple(self.owner.session._run.retirements.values()):
            await asyncio.shield(resource.task)
        if execution is not None:
            self._retire_request_context(execution)
            if not execution.retired.done():
                execution.retired.set_result(None)
            if not execution.completed.done():
                execution.completed.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                execution.completed.set_exception(SessionOwnerUnavailable("Session owner failed"))
