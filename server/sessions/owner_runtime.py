"""One Session's execution decisions and the results of its captured I/O.

Only SessionOwner invokes the transition methods below. Resource operations
retain their results in the original task; their callbacks merely wake that
owner. A stream has one outstanding read. A reusable process can keep saving
its active output under a bounded notification backlog when delivery stalls.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from .. import fork_helpers
from ..application_resources import BuildDirectory, BuildRefused
from ..attachments import AttachmentUnavailable, validate_message_attachments
from ..config import settings
from ..context_models import ContextBinding, context_binding, context_target
from ..conversation_handoff import (
    HANDOFF_REFUSALS,
    ConversationHandoffAuthorityChanged,
    check_opening_handoff,
    conversation_handoff_source,
)
from ..credential_bindings import CredentialBindingError, CredentialReconnectRequired
from ..db.applications import (
    ApplicationDeleting,
    BuildAdmission,
    require_application_writable,
)
from ..db.base import ConfigurationGuard, DatabaseAdmissionExpired, DatabaseBusy
from ..db.forks import RewindBinding
from ..db.schedules import (
    ScheduleAdmission,
    ScheduleAdmissionInterrupted,
    ScheduleCancellationBusy,
    ScheduleFire,
)
from ..db.sessions import (
    PendingInputHistory,
    SavedTerminal,
    TerminalConflict,
    TerminalInsertRejected,
    TicketHandoffActivationClosed,
)
from ..db.tool_grants import ToolGrant
from ..db.transaction import CommitReceipt, Transaction
from ..diagnostics import diagnostic_text, exception_diagnostic, safe_diagnostic
from ..execution_inputs import (
    confirmed_execution_from_inputs,
    confirmed_handoff_opening,
    pending_proposal_input,
    saved_context,
    ticket_proposal_inputs,
)
from ..file_viewer import (
    WorkingDirectoryUnavailable,
    open_session_working_directory,
    session_working_directory_path,
)
from ..fork_git import (
    DirectoryIdentity,
    Worktree,
    WorktreeChanged,
    require_rewind_worktree,
    worktree_for,
)
from ..harness import (
    Harness,
    HarnessCredential,
    HarnessEvent,
    HarnessRun,
    get_harness,
)
from ..harness.driver import InputDispatch, InputTarget, SteerNotAccepted
from ..harness.events import (
    AcpPromptResult,
    HarnessDeadlineExceeded,
    HarnessPreparationError,
    HarnessPreSendError,
)
from ..harness.model_settings import (
    ModelControlError,
    effective_settings,
    settings_with_sources,
    validate_controls,
)
from ..harness.run import AttemptSeal
from ..large_prompts import spill_if_large
from ..models import (
    AttachmentMetadata,
    AttemptActivity,
    IdleWarning,
    InputAction,
    InputReason,
    MessageContent,
    MessageRole,
    RuntimeMetadata,
    SessionStatus,
    TurnOutcome,
    VersionedTurnOutcome,
    WatchdogReason,
)
from ..runtime_records import (
    AcpGroupOpening,
    RuntimeRecord,
    VersionedFinalAnswerRef,
    child_key,
    matches_answer_source,
)
from ..session_operations import (
    CompactResult,
    HandoffIntent,
    TicketInstructionIntent,
    is_managed_terminal_return,
    source_submission_client_id,
    ticket_started_native_id,
)
from ..session_results import NATIVE_ANSWER_SOURCE_MISSING
from ..submission_models import (
    AcpHistoryInstallation,
    NativeInputEvidence,
    new_native_input,
    opening_execution_binding,
)
from ..usage.measurement import UsageBinding, UsageOwner
from ..workspace import WorkspaceError, confine, decode_extra_roots, paths_for
from . import return_retry
from .base import (
    _MAX_PENDING_STEERS,
    TICKET_BATCH_ORIGINS,
    ActiveRun,
    BackendRetirement,
    ForkError,
    PendingInput,
    QueuedGitAnchor,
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
    validate_claimed_attachments,
)
from .commands import CorrelatedControl, _process_owned_command, current_interrupt
from .events import hidden_record_frame, prepare_stream_observation, unbound_answer_text
from .observation import AttemptResource, RequestObservation
from .owner_questions import (
    BeginQuestionAttempt,
    CloseSessionQuestions,
    EndQuestionAttempt,
)
from .publication import Publication, publication_bytes
from .runtime_types import (
    AdmissionIntegrityError,
    AttemptClock,
    IdlePolicy,
    QuotaExceeded,
    SessionAdmissionBusy,
    SessionAdmissionClosed,
    SessionMailboxFull,
    SessionOwnerUnavailable,
    TicketReturnPending,
    _Attempt,
    _Decision,
    _Settlement,
    _Turn,
)
from .submission import RequestCompletion, SubmissionReceipt, TemporaryScheduleReceipt

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from ..knowledge import AdmittedRequest, KnowledgeContext
    from ..mcp_identity import McpScope
    from ..monitor import Event
    from ..wiki.tasks import WikiTask
    from .configuration import ConfigurationSnapshot
    from .handoff import HandoffPointers
    from .owner import SessionOwner

_MAX_DEFERRED_STREAM_FRAMES = 256
_MAX_DEFERRED_STREAM_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Submit:
    request: SessionRequest
    steerable: bool = False
    client_id: str | None = None
    attachments: tuple[dict[str, Any], ...] = ()
    recovery_of: str | None = None
    schedule: ScheduleAdmission | None = None
    handoff: tuple[McpScope, HandoffPointers] | None = None
    return_parent: AdmittedRequest | None = None
    expected_backend: str | None = None
    expected_wiki_registration: tuple[str, str] | None = None
    build: BuildAdmission | None = None
    entry: asyncio.Task[KnowledgeContext] | None = None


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
    schedule_fire: ScheduleFire | None = None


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
    verify_evidence: ConfigurationGuard | None = None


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
    only_empty_application: tuple[str, str] | None = None
    may_close: Callable[[], bool] | None = None


@dataclass(frozen=True)
class ReleaseApplication:
    """The application row was removed; retain the development conversation."""

    binding_released: bool


@dataclass(frozen=True)
class CheckRewindHistory:
    pass


@dataclass(frozen=True)
class ReserveFork:
    reserve: bool


@dataclass(frozen=True)
class OwnForkProcess:
    backend: HarnessRun


@dataclass
class OwnHistoryProbe:
    backend: HarnessRun
    request_id: str | None
    authorize_claim: Callable[[Callable[[], None]], Awaitable[bool]]
    claimed: bool = False
    revoked: bool = False


@dataclass(frozen=True)
class ReleaseHistoryProbe:
    observation: OwnHistoryProbe



@dataclass(frozen=True)
class ReleaseArchive:
    reservation: object


@dataclass
class AutoArchive:
    operation: asyncio.Task[tuple[bool, Session | None]]
    write_started: bool = False
    refusal: Exception | None = None
    projected: bool = False

    def before_update(self) -> None:
        self.write_started = True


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
    captured: bool = False


@dataclass
class IdlePublication:
    """An original observation waiting to be offered after its storage write.

    Only the legacy idle reader waits for this handoff. Captured observations
    hold their mailbox capacity through publication without blocking the reader.
    """

    original: IdleEvent
    frame: dict[str, Any]
    audience: str | None
    reply: asyncio.Future[bool] | None = None
    observation_bytes: int | None = None


@dataclass(frozen=True)
class PublicationOrigin:
    """Delivery belongs to the request, diagnostics to the producing attempt."""

    execution: Execution
    diagnostic: PreparationDiagnostic | HarnessRun


@dataclass(frozen=True)
class ExecutionPublication:
    origin: PublicationOrigin
    frame: dict[str, Any]
    stream_bytes: int | None = None

    def release(self) -> None:
        execution = self.origin.execution
        execution.pending_publications -= 1
        if self.stream_bytes is not None:
            execution.stream_publications -= 1
            execution.stream_publication_bytes -= self.stream_bytes


RuntimeCommand = (Submit | Resume | Interrupt | CancelRequest | Reset | ReadContext | UpdateConfiguration | CloseWork | RetireProcess | RetireHeldProcess
                  | CloseExecution | ReleaseApplication | CheckRewindHistory | ReserveFork | OwnForkProcess | OwnHistoryProbe | ReleaseHistoryProbe
                  | ReleaseArchive | AutoArchive | FinishAutoArchive
                  | IdleEvent | CorrelatedControl | RecoveryDismissed | RegisterTicketBatch | FinishTicketBatch | ApplyTicketBatchInstruction
                  | CommitBatchReturn | StartTicketHandoff)


@dataclass(frozen=True)
class _PreparedInput:
    attachments: tuple[AttachmentMetadata, ...]
    paths: tuple[str, ...]
    git_head: str | None
    git_clean: bool | None
    git_ignored_baseline: str | None
    anchor: QueuedGitAnchor | None = None
    wiki_policy: tuple[str | None, bool] | None = None


class _AccountUnavailable(HarnessPreparationError):
    """The owning account was disabled before this step could run."""


class _SteerAccountUnavailable(Exception):
    def __init__(self, merged: KnowledgeContext) -> None:
        super().__init__("Account is unavailable")
        self.merged = merged


def _bind_steer_message(
    request: QueuedPrompt, merged: KnowledgeContext, *, managed: bool, native_steer: bool,
) -> MessageContent:
    from ..knowledge import encode
    request.knowledge_context, request.trusted_request, request.wiki_mode = (
        merged, merged.trusted_request, merged.mode,
    )
    tool_input: dict[str, Any] = {
        "request_context": {
            "request_id": request.request_id,
            "source": request.source,
            "work_id": request.work_id,
            "knowledge": json.loads(encode(merged)),
        },
    }
    if managed:
        tool_input["request_context"]["delivery_id"] = request.delivery_id
    if native_steer:
        tool_input["native_steer"] = True
    return MessageContent(role=MessageRole.user, type="text", content=request.prompt, tool_input=tool_input)


@dataclass(frozen=True)
class _RequestDirectory:
    fd: int
    original: str
    worktree: Worktree | None
    build_directory: BuildDirectory | None = None

    @property
    def identity(self) -> DirectoryIdentity:
        stat = os.fstat(self.fd)
        return stat.st_dev, stat.st_ino

    def resolve(self, configured: Session, roots: list[str]) -> str:
        return self._resolve(configured, roots)[0]

    def git_worktree(self, configured: Session, roots: list[str]) -> tuple[str, Worktree]:
        assert self.worktree is not None
        path, ancestry, depth = self._resolve(configured, roots)
        root = Path(path).parents[depth - 1] if depth else Path(path)
        return path, replace(self.worktree, path=root, ancestors=ancestry)

    def _resolve(self, configured: Session, roots: list[str]) -> tuple[str, tuple[DirectoryIdentity, ...], int | None]:
        try:
            ancestry, depth = self.worktree.require_open_directory(self.fd) if self.worktree else ((), None)
            require_rewind_worktree(self.original, configured.rewind_binding, worktree=self.worktree)
            path = session_working_directory_path(self.fd, self.original, paths_for(configured.user_id).workspace, roots)
            if self.build_directory is not None:
                self.build_directory.require_current(self.original)
            return path, ancestry, depth
        except (BuildRefused, WorkingDirectoryUnavailable, WorktreeChanged, OSError) as error:
            raise HarnessPreparationError("The authorized working directory changed or is unavailable",
                                          error_code="working_directory_changed") from error


@dataclass(frozen=True)
class _PreparedRun:
    configured: Session
    agent: dict[str, Any] | None
    credential: HarnessCredential | None
    tools: ToolGrant
    backend: HarnessRun
    prompt: str
    context_binding: ContextBinding

    def matches_settings(self, session: Session, agent: dict[str, Any] | None) -> bool:
        return (
            session.backend == self.configured.backend
            and session.defaults_source == self.configured.defaults_source
            and settings_with_sources(session, agent) == settings_with_sources(self.configured, self.agent)
        )


@dataclass
class PreparationDiagnostic:
    """The original preparation retains its own credential, even on failure."""

    credential: HarnessCredential | None = field(default=None, repr=False)
    installation: str = field(default_factory=lambda: settings.auth_token, repr=False)
    backend: HarnessRun | None = None

    def bind(self, backend: HarnessRun) -> None:
        backend.bind_diagnostic_credential(self.credential)
        self.backend = backend

    def format_exception(self, error: BaseException) -> str:
        if self.backend is not None:
            return self.backend.format_exception(error)
        return exception_diagnostic(error, secrets=(self.installation, self.credential.secret if self.credential else ""))

    def message(self, error: BaseException) -> str | None:
        if self.backend is not None:
            return self.backend.exception_message(error)
        return diagnostic_text(str(error), secrets=(self.installation, self.credential.secret if self.credential else ""))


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
    phase: Literal["claim", "input", "prepare", "resume", "start", "stream", "retire", "retry", "terminal", "finishing"] = "claim"
    directory: _RequestDirectory | None = None
    operation: asyncio.Task[Any] | None = None
    turn: _Turn | None = None
    attempt: _Attempt | None = None
    costed_attempt_id: str | None = None
    usage_owner: UsageOwner | None = None
    prepared: _PreparedRun | None = None
    # A commit can race the interval between Agent capture and preparation returning.
    agent_during_prepare: dict[str, Any] | None = field(default=None, repr=False)
    deferred_return_input: _PreparedInput | None = None
    diagnostic: PreparationDiagnostic = field(default_factory=PreparationDiagnostic)
    reader: RuntimeReader | None = None
    activity_token: int | None = None
    deadline: RuntimeDeadline | None = None
    interrupted: bool = False
    stop_admitted: bool = False
    human_message_claimed: bool = False
    conversation_handoff_written: bool = False
    stream_ended: bool = False
    start_ended: bool = False
    start_finished_at: float | None = None
    steer_finished_at: float | None = None
    pending_publications: int = 0
    prefix: deque[Publication] = field(default_factory=deque)
    terminal: Publication | None = None
    retirement: asyncio.Task[None] | None = None
    publication_failed: bool = False
    stream_publications: int = 0
    stream_publication_bytes: int = 0
    stream_publication_lost: bool = False
    input_changed: asyncio.Event = field(default_factory=asyncio.Event)
    inline_dispatch_states: dict[str, Literal["pending", "accepted", "rejected", "unknown"]] = field(default_factory=dict)
    committed_inline_proofs: deque[tuple[str, Literal["accepted", "rejected"]]] = field(default_factory=deque)
    input_history: asyncio.Task[tuple[str | None, bool, str | None, RewindBinding | None] | None] | None = None
    input_history_dirty: bool = False
    installed_replay: tuple[str, str | None] | None = None
    stop_history_checked: bool = False
    completion_reason: Literal["expired", "handoff_authorization_changed"] | None = None
    schedule_stop_reason: str | None = None
    app_write_holder: Any = None
    app_write_release: asyncio.Task[None] | None = None

    @property
    def finishing(self) -> bool:
        return self.phase in {"retire", "terminal", "finishing"}

    def record_attempt_cost(self) -> None:
        # Backoff still points at the previous attempt. A Stop can settle
        # before or after the retry decision has counted that same result.
        attempt = self.attempt
        if not attempt or self.costed_attempt_id == attempt.attempt_id:
            return
        if attempt.result is not None and attempt.result.cost is not None:
            self.settlement.cost = (self.settlement.cost or 0) + attempt.result.cost
            self.costed_attempt_id = attempt.attempt_id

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
        return self.diagnostic.format_exception(error)

    def has_unwritten_batch_return(self) -> bool:
        return self.request.batch_return and (
            self.phase in {"claim", "input"} or self.deferred_return_input is not None
        )

    def owns_completion(self, session: Session) -> bool:
        # Stop can return the claim to the queue while this execution still owns cleanup.
        return self.request.started or not any(item.request_id == self.request.request_id for item in session._pending_queue)


@dataclass(frozen=True)
class AdmittedStop:
    execution: Execution | None
    backend: HarnessRun | None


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
    # Capture exact queue entries until the Owner observes the release commit.


@dataclass(frozen=True)
class EndedOwnerInputs:
    request_ids: tuple[str, ...]
    execution: Execution | None
    inline: tuple[QueuedPrompt, ...]
    preparing: QueuedPrompt | None
    waiting_steers: tuple[PendingInput, ...]
    carrier: RequestObservation | None


def capture_configuration(session: Session) -> Session:
    """Capture configuration without retaining live maps, locks or run state."""
    return Session(
        id=session.id, name=session.name, working_dir=session.working_dir,
        configuration_version=session.configuration_version,
        claude_session_id=session.claude_session_id, credential_id=session.credential_id,
        agent_id=session.agent_id, origin=session.origin, backend=session.backend,
        model=session.model, reasoning_effort=session.reasoning_effort,
        service_tier=session.service_tier, defaults_source=session.defaults_source, user_id=session.user_id,
        parent_session_id=session.parent_session_id, app_id=session.app_id,
        forked_from_session_id=session.forked_from_session_id, fork_after_seq=session.fork_after_seq,
        fork_needs_replay=session.fork_needs_replay, fork_metadata=session.fork_metadata,
        rewind_binding=session.rewind_binding,
        _run=ActiveRun(knowledge_context=session._run.knowledge_context, captured_source=session._run.request_source,
                       wiki_task_id=session._run.wiki_task_id, wiki_mode=session._run.wiki_mode,
                       settlement=replace(session._run.settlement) if session._run.settlement is not None else None),
    )


_INPUT_HISTORY_BUSY_MESSAGE = "Native history is temporarily unavailable. Try again after storage is available."


@dataclass(frozen=True)
class _InputHistoryFailure:
    message: str
    busy: bool = False


class OwnerRuntime:
    def __init__(self, owner: SessionOwner) -> None:
        self.owner = owner
        self.current: Execution | None = None
        self._ticket_waits: dict[Literal["handoff", "inputs"], asyncio.Future[float]] = {}
        self._published_stop: tuple[str, str, str | None, object] | None = None
        self._stopping_host: HarnessRun | None = None
        self._unconfirmed_queue_admission: tuple[PendingInput, bool] | None = None
        self._unconfirmed_steer_admission: str | None = None
        self._steer_requeue: tuple[PendingInput, ...] = ()
        self.steer: _Steer | None = None
        self.dispatch_notice: dict[str, Any] | None = None
        self.status_notice: dict[str, Any] | None = None
        self._published_input_decision: tuple[InputAction, InputReason | None] | None = None
        self.context_notice: dict[str, Any] | None = None
        self._idle_action: asyncio.Task[Any] | None = None
        self._auto_archive_operation: AutoArchive | None = None
        self._history_probe: OwnHistoryProbe | None = None
        self._publications: deque[IdlePublication | ExecutionPublication] = deque()

    @property
    def busy(self) -> bool:
        return self.current is not None or bool(self.owner.session._run.retirements)

    @property
    def idle(self) -> bool:
        return (not self.busy and self.steer is None and self.dispatch_notice is None
                and self.status_notice is None and self.context_notice is None and self._idle_action is None
                and self._auto_archive_operation is None and not self._publications)

    def task(self, operation: Any, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(operation, name=name)
        # A result is retained in this exact task until the owner consumes it.
        task.add_done_callback(lambda _done: self.owner.wake())
        return task

    def _stop_identity(self) -> tuple[str, str, str | None, object] | None:
        run = self.owner.session._run
        execution = self.current
        if self.owner.failed or self._stopping_host is not None:
            return None
        if execution is not None:
            if execution.stop_admitted or execution.interrupted or execution.settlement.outcome is not None:
                return None
            attempt = execution.attempt
            # The original request is still cancellable between attempts.
            # Its new null-attempt interval must not inherit the opening click.
            if attempt and run.question_attempt_id is None:
                # The Owner may still be awaiting classification of a failed
                # or idle-timed-out attempt. Stop can already veto its retry.
                deciding = execution.phase == "retire" and (
                    attempt.timeout[0] == "idle" if attempt.timeout else attempt.failed
                )
                if deciding or execution.phase in {"retry", "prepare", "resume"}:
                    return "request", execution.request.request_id, None, attempt.attempt_id
            if attempt and (run.question_attempt_id != attempt.attempt_id or
                            attempt.backend.native_attempt_ended_at is not None):
                return None
            return "request", execution.request.request_id, run.question_attempt_id, None
        if (run.backend is None or run.held_since is None
                or not run.held_settlement or not run.held_settlement.outcome
                or run.held_settlement.outcome.status != "success"
                or self.owner.session.backend != run.backend.profile.backend):
            return None
        work = run.backend.held_work
        return ("claude_host", *work) if work else None

    def stop_current(self) -> bool:
        return self._published_stop == self._stop_identity()

    def project_stop(self, snapshot: dict[str, Any]) -> None:
        identity = self._stop_identity()
        previous = (self.owner.session._dispatch_projection or {}).get("stop_target")
        if identity is not None:
            kind, request_id, attempt_id, _ = identity
            snapshot["stop_target"] = previous if previous and identity == self._published_stop else {
                "kind": kind, "request_id": request_id, "attempt_id": attempt_id, "revision": snapshot["revision"]}
        self._published_stop = identity
        if self._stopping_host is not None:
            snapshot["stop_status"] = "unconfirmed" if self.owner.failed else "stopping"

    def admit_stop(self, command: RuntimeCommand) -> AdmittedStop | None:
        """Capture the validated target and revoke its authority at admission."""
        session, execution = self.owner.session, self.current
        if not (isinstance(command, Interrupt)
                or isinstance(command, CancelRequest) and not command.pending_only and command.schedule_fire is None
                and execution is not None and command.request_id == execution.request.request_id
                or isinstance(command, CorrelatedControl)
                and current_interrupt(self.owner.manager, session, command.data, command.user_id)):
            return None
        # A preparing execution has no claim on the previous held Run yet.
        if execution is not None:
            execution.stop_admitted = True
        backend = (session._run.backend if execution is None else
                   execution.attempt.backend if execution.attempt is not None else None)
        if execution is None and isinstance(command, CorrelatedControl):
            self._stopping_host = backend
            self._publish_activity()
        if session._forking:
            session._fork_history_source = None
        if self._history_probe is not None:
            self._history_probe.revoked = True
            observer = self._history_probe.backend
            # The grant remains revocable through the commit after process exit.
            if observer.retirement_state != "proven":
                observer.retire(reason="user_stop")
        session._steer_open = False
        if backend is not None:
            self._seal_stop_host(backend, "user" if isinstance(command, CorrelatedControl) else command.cause)
        return AdmittedStop(execution, backend)

    @staticmethod
    def _seal_stop_host(backend: HarnessRun, cause: Literal["user", "shutdown"]) -> None:
        if backend.native_end_reason == "process_ended":
            backend.native_end_reason = "service_shutdown" if cause == "shutdown" else "user_stop"
        backend.close_admission(stopped=True)
        if backend.captures_retirement_output:
            backend.retire()

    def changed(self) -> None:
        session = self.owner.session
        # Resume and queue edits also wake observers. Only the Owner can
        # confirm when the condition that paused their budgets actually ends.
        for kind in tuple(self._ticket_waits):
            if not self._ticket_blocked(kind):
                self._ticket_waits.pop(kind).set_result(return_retry.monotonic())
        if session._ticket_return_wait is not None:
            session._ticket_return_wait.set()
            session._ticket_return_wait = None
        self.dispatch_notice = self.owner.manager._dispatch_event(self.owner.session)
        self.owner.wake()

    def _ticket_blocked(self, kind: Literal["handoff", "inputs"]) -> bool:
        queue = self.owner.session._pending_queue
        if kind == "inputs":
            return self.current is not None or bool(queue)
        return ((self.current is not None and self.current.request.source == "handoff")
                or any(item.source == "handoff" for item in queue))

    def _ticket_return_pending(self, kind: Literal["handoff", "inputs"], message: str) -> TicketReturnPending:
        if kind not in self._ticket_waits:
            self._ticket_waits[kind] = asyncio.get_running_loop().create_future()
        return TicketReturnPending(message, self.owner.session.ticket_return_change(),
                                   since=return_retry.monotonic(), settled=self._ticket_waits[kind])

    def invalidate_steering(self) -> None:
        """Keep revocation attached to the original attempt through retirement recording."""
        if self.current is not None and self.current.attempt is not None:
            self.current.attempt.backend.invalidate_steering()

    def check_agent_configuration(self, updated: dict[str, Any]) -> None:
        execution = self.current
        if execution is None or execution.request.operation != "message":
            return
        prepared = execution.prepared
        if prepared is None:
            if execution.phase == "prepare":
                execution.agent_during_prepare = updated
            return
        if prepared.tools.can_steer and not self._steer_configuration_matches(self.owner.session, updated):
            prepared.tools.close_steering()
            self.invalidate_steering()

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
        if isinstance(command, Submit) and command.entry is not None:
            return command.entry.done()
        if isinstance(command, IdleEvent):
            return command.captured or not any(isinstance(pending, IdlePublication) for pending in self._publications)
        return True

    async def handle(self, command: RuntimeCommand, *, stop: AdmittedStop | None = None) -> Any:
        session, manager = self.owner.session, self.owner.manager
        if isinstance(command, ReadContext):
            return await manager._read_context_owned(session)
        if isinstance(command, UpdateConfiguration):
            from .configuration import SessionConfigurationError

            try:
                async with manager._configuration_boundary(session):
                    return await manager._save_session_configuration(
                        session.id, command.fields, command.user_id, command.snapshot, command.preflight_error,
                        command.verify_evidence,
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
                if command.return_parent is not None:
                    manager.input_database().health.require_healthy()
                    raise SessionAdmissionBusy("Return admission is waiting for storage") from error
                if command.request.source == "app":
                    # The same Owner must still arbitrate conditional cleanup
                    # of a newly created conversation against competing input.
                    manager.input_database().health.require_healthy()
                    raise SessionAdmissionBusy("Application admission is waiting for storage") from error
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
            if (get_harness(session.backend).profile.handoff_opening == "submitted_input"
                    and (session._steer_queue or self.steer is not None
                    or "pending" in self.current.inline_dispatch_states.values())):
                raise ValueError("Wait for pending human input before changing the ticket batch")
            if isinstance(command, RegisterTicketBatch) and (
                any(is_managed_terminal_return(item.source, item.delivery_id) for item in session._steer_queue)
                or self.steer is not None and self.steer.request.return_attempt_id is not None
            ):
                raise ValueError("Wait for the pending managed return before registering the ticket batch")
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
            interrupted = False
            assert stop is not None
            if self.current is stop.execution and (stop.execution is not None or session._run.backend is stop.backend):
                interrupted = await self._interrupt(command.cause, retain_unstarted=retain, batch_request_id=batch_request_id)
            elif stop.backend is not None and session._run.backend is stop.backend:
                self.retire(stop.backend, "service_shutdown" if command.cause == "shutdown" else "user_stop")
            await self._withdraw_batch_work(withdraw_returns=True)
            for compact_pending in tuple(session._pending_queue):
                if compact_pending.operation == "compact":
                    await self.complete(compact_pending, reason="withdrawn")
            # A queued unattended solver has one opportunity, bounded by Stop.
            # Settle its original input; the child observes that same receipt.
            for queued_input in tuple(session._pending_queue):
                if queued_input.source != "delegation":
                    continue
                question_return = await load_pending_input(manager, session.id, queued_input)
                if self._unattended_question_return(question_return):
                    await self.complete(queued_input, reason="expired")
            return interrupted
        if isinstance(command, CancelRequest):
            if command.schedule_fire is not None:
                return await self._cancel_schedule_fire(command.schedule_fire)
            removed = [item for item in (*session._pending_queue, *session._steer_queue)
                       if item.request_id == command.request_id and (not command.pending_only or item.operation == "compact")]
            if command.pending_only and not removed:
                return False, None
            for request in removed:
                await self.complete(request, reason="shutdown" if command.cause == "shutdown" else "withdrawn")
            if stop is not None and stop.execution is not None and self.current is stop.execution:
                original = stop.execution
                await self._interrupt(command.cause)
                return True, original.retired
            self.changed()
            return bool(removed), None
        if isinstance(command, CloseWork):
            captured = self.current if self.current is not None and self.current.request.work_id == command.work_id else None
            removed = [item for item in (*session._pending_queue, *session._steer_queue)
                       if item.work_id == command.work_id]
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
                    if (session._archive_reservation is not None or session._forking
                            or (session.origin, session.app_id) != command.only_empty_application
                            or self.current is not None or session._pending_queue or session._steer_queue):
                        return False
                    try:
                        if await manager.input_database().session_has_inputs(session.id):
                            return False
                    except DatabaseBusy as error:
                        # No close has been committed. Keep the Owner available
                        # to arbitrate a later proof against intervening input.
                        manager.input_database().health.require_healthy()
                        raise SessionAdmissionBusy("Empty session check is waiting for storage") from error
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
                if not self.can_close_request(command):
                    return False
                if command.reservation is not None:
                    if session._archive_reservation is not None or session._admission_closed:
                        raise ValueError(f"Session {session.id} is already being archived")
                    session._archive_reservation = command.reservation
                if command.reason != "shutdown":
                    session._admission_closed = True
            reason = command.reason if isinstance(command, CloseExecution) else "reset"
            for request in (*session._pending_queue, *session._steer_queue):
                await self.complete(request, reason=reason)
            if reason != "archived":
                session._dispatch_paused = isinstance(command, CloseExecution)
            await self._interrupt("shutdown" if reason == "shutdown" else "user", withdrawal_reason=reason)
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
            manager._release_application_admission(session, binding_released=command.binding_released)
            return True
        if isinstance(command, OwnForkProcess):
            if (not (session._forking or session.fork_status == "initializing") or self.current is not None
                    or session._run.backend is not None or session._run.retirements):
                raise RuntimeError("Native fork host requires its original exclusive lifecycle reservation")
            session._run.backend = command.backend
            return True
        if isinstance(command, OwnHistoryProbe):
            current = self.current
            ticket = (current is not None and current.request.request_id == command.request_id
                      and current.request.source == "handoff" and current.phase == "prepare"
                      and not current.interrupted and current.settlement.outcome is None)
            fork = current is None and command.request_id is None and session._forking
            if (not (ticket or fork) or self._history_probe is not None or session._run.backend is not None
                    or session._run.retirements or session._dispatch_paused or session._admission_closed):
                return False

            def claim() -> None:
                command.claimed = True
                self._history_probe = command
                session._run.backend = command.backend

            return await command.authorize_claim(claim)
        if isinstance(command, ReleaseHistoryProbe):
            if self._history_probe is command.observation:
                command.observation.revoked = True
                self._history_probe = None
            return True
        if isinstance(command, CheckRewindHistory):
            if session._pending_input_history is None and not session.fork_needs_replay:
                return True
            if self.busy:
                raise ForkError("Parent session has an active turn; wait for it to finish and retry",
                                reason="fork_blocked_parent_turn_active", status_code=409)
            await self._require_fork_history()
            return True
        if isinstance(command, ReserveFork):
            if command.reserve:
                from ..delegations import delegation_manager
                from ..harness import BackendForkNotSupported
                if not get_harness(session.backend).can_fork:
                    raise BackendForkNotSupported(session.backend)
                if session._dispatch_paused:
                    raise ForkError("Parent session dispatch is paused; resume it before forking", reason="fork_blocked_parent_turn_active", status_code=409)
                if self.busy or session._pending_queue or session._forking:
                    raise ForkError("Parent session has active work", reason="fork_blocked_parent_turn_active", status_code=409)
                if (session._admission_closed or session._archive_reservation is not None
                        or manager.sessions.get(session.id) is not session or manager.session_deleting(session.id)):
                    raise ForkError("Parent session admission is closed", reason="fork_blocked_parent_turn_active", status_code=409)
                await self._require_fork_history()
                # Deletion and delegation can gain admission during the read.
                # Reserve without yielding after checking their current state.
                if (session._admission_closed or session._archive_reservation is not None
                        or manager.sessions.get(session.id) is not session or manager.session_deleting(session.id)):
                    raise ForkError("Parent session admission is closed", reason="fork_blocked_parent_turn_active", status_code=409)
                if delegation_manager.has_active_delegation_for_parent(session.id):
                    raise ForkError("Parent session has an active delegation", reason="fork_blocked_parent_turn_active", status_code=409)
                session._forking = True
                session._fork_history_source = capture_configuration(session)
                return session._fork_history_source
            else:
                session._forking = False
                session._fork_history_source = None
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
            self._auto_archive_operation = command
            command.operation.add_done_callback(lambda _done: self.owner.wake())
            backend = session._run.backend
            retirement = self.retire(backend, "auto_archive") if backend is not None else None
            # Capture the revision after announcing the reservation. Finishing
            # our own process retirement must not invalidate this decision.
            self.changed()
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
            interrupt = partial(self.handle, Interrupt(), stop=stop) if stop is not None else None
            return await _process_owned_command(manager, session, command.data, command.user_id, command.source,
                                                interrupt=interrupt)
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
                self._flush()
            await asyncio.shield(waiter)
            yield
        finally:
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if not waiter.cancelled() and waiter.exception() is None and waiter.result():
                lock.release()

    def can_close_request(self, command: CloseExecution) -> bool:
        """A superseded close is a no-op even if its permission was revoked."""
        session = self.owner.session
        if command.only_request_id is not None and any(request.request_id != command.only_request_id for request in (
            *session._pending_queue, *session._steer_queue,
            *((session._run.request,) if session._run.request is not None else ()),
        )):
            return False
        return command.may_close is None or command.may_close()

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
        if (get_harness(session.backend).profile.handoff_opening == "submitted_input"
                and session.claude_session_id and execution.settlement.attempt_id):
            binding = opening_execution_binding(row, execution.settlement.attempt_id, session.claude_session_id)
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
        if binding is not None and pending_proposal_input(selected, binding, "start" if is_primary else "steer"):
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
            if token := session._run.wiki_task_id:
                tasks.amend(token, request=updated.trusted_request, knowledge=updated, mode=mode)
        self.changed()
        if command.limit:
            return {"state": "finishing", "original_request_id": original_id, "instructions": FINISH_TICKET_INSTRUCTIONS}
        return {"state": state, "original_request_id": original_id}

    async def _prepare_entry(self, command: Submit) -> KnowledgeContext:
        from ..knowledge import for_entry
        from ..wiki.registry import registry
        from ..wiki.tasks import SplitWikiCommand, confirm_selection

        request = command.request
        assert request.operation == "message"
        prompt = request.prompt if request.trusted_request is None else request.trusted_request
        context = await registry.run_sync(
            for_entry,
            self.owner.session, prompt, request_id=request.request_id, selected=request.wiki_mode,
            interaction_policy="human" if request.source == "human" else
                "unattended" if request.source in {"schedule", "wiki"} else None,
        )
        if command.expected_wiki_registration is not None and command.expected_wiki_registration != context.registration:
            raise SplitWikiCommand()
        await confirm_selection(prompt, context)
        return context

    async def _submit(self, command: Submit) -> SubmissionReceipt | Submit:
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
        handoff_source = request.handoff_source if isinstance(request, QueuedPrompt) else None
        handoff_data = handoff_source.model_dump() if handoff_source is not None else None
        if handoff_data is not None:
            submitted["handoff_source"] = handoff_data
        pointers = command.handoff[1] if command.handoff else None
        digest = pointers.digest() if pointers is not None else input_digest(submitted)
        payload: dict[str, Any] = {"operation": operation.model_dump()}
        if request.operation == "message":
            payload["attachments"] = list(command.attachments)
        if command.recovery_of:
            payload["recovery_of_client_id"] = command.recovery_of
        if handoff_data is not None:
            payload["handoff_source"] = handoff_data
        client_id = command.client_id or (
            source_submission_client_id(request.source, request.delivery_id) if request.delivery_id else request.request_id
        )
        existing = await database.get_client_submission(session.id, client_id)
        if existing is not None:
            if command.schedule is not None and not command.schedule.matches_input(existing):
                from ..submission_models import SubmissionConflict

                raise SubmissionConflict("This submission identity belongs to another input")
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
        if (request.operation == "message" and request.source != "handoff"
                and request.knowledge_context is None and command.entry is None):
            # Keep the original mailbox slot. Replay identity and admission
            # checks after controls have had a chance to retire this work.
            entry = self.task(self._prepare_entry(command), f"wiki-entry-{request.request_id}")
            return replace(command, entry=entry)
        await require_retired_writers(manager, session.id)
        if session._forking or (session._archive_reservation is not None
                and not (session._dispatch_paused and self._auto_archive_operation is not None)):
            raise SessionAdmissionBusy(f"Session {session.id} is busy (forking or archiving)")
        require_live = None
        if request.source == "handoff":
            from ..knowledge import capture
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
            if (get_harness(session.backend).profile.handoff_opening == "submitted_input"
                    and execution.settlement.attempt_id is not None
                    and session.claude_session_id):
                snapshot = await database.execution_context_inputs(session.id, parent.reference.request_id)
                if snapshot is None:
                    raise ValueError("The original ticket execution has no saved input")
                original = snapshot["original"]
                binding = opening_execution_binding(original, execution.settlement.attempt_id, session.claude_session_id)
                if binding is None:
                    raise ValueError("The original ticket execution has no submitted native input")
                pending = frozenset(member["request_id"] for member in snapshot["inputs"]
                                    if pending_proposal_input(member, binding, "steer"))
                if pending or pending_proposal_input(original, binding, "start"):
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
            if parent_binding.work_id is not None:
                # A parent cancellation can revoke work while SQLite is busy.
                def require_live() -> None:
                    if not work_is_open(parent_binding.work_id):
                        raise SessionAdmissionClosed("The calling work closed before return admission")

            if not await database.request_in_model_history(session.id, parent_binding.reference.request_id,
                                                           parent_binding.captured_after_seq):
                raise SessionAdmissionClosed("The calling ticket has handed off its model context")
            origin = parent_binding.context.origin
            if origin.session_id == session.id and await database.ticket_input_has_joined_batch(session.id, origin.request_id):
                raise SessionAdmissionClosed("The original input joined a ticket batch")
            batch = await database.ticket_batch_state(session.id, origin.request_id) if origin.session_id == session.id else None
            if batch is not None and (batch not in TICKET_BATCH_RETURN_STATES or session._dispatch_paused):
                raise SessionAdmissionClosed("The calling ticket batch is paused")
            if self._ticket_blocked("handoff"):
                raise self._ticket_return_pending("inputs" if batch is not None else "handoff",
                                                  "The calling ticket has a pending model context handoff")
            if batch is not None and get_harness(session.backend).profile.handoff_opening == "submitted_input":
                parent_id = parent_binding.reference.request_id
                caller_row = await database.get_submission_for_request(session.id, parent_id)
                if caller_row and caller_row["payload"].get("source") == "handoff":
                    if not confirmed_handoff_opening(caller_row):
                        raise SessionAdmissionClosed("The calling ticket's native opening did not finish successfully")
                    request.return_handoff_parent = parent_id
                    payload["return_handoff_parent"] = parent_id
            if batch is not None:
                from .handoff import updated_batch_context

                if self._ticket_blocked("inputs"):
                    raise self._ticket_return_pending("inputs", "Wait for the calling ticket batch's current inputs to settle")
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
            if failure := await self._reconcile_input_history():
                raise CompactUnavailable(failure.message)
            if not session.claude_session_id or session.fork_needs_replay:
                raise CompactUnavailable("No resumable native history is available to compact.")
            request.native_session_id = session.claude_session_id
            payload["native_session_id"] = request.native_session_id
        else:
            if request.knowledge_context is None:
                assert command.entry is not None
                request.knowledge_context = command.entry.result()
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
        app_mgr = manager._application_manager
        queue_app_id = (
            await app_mgr.queue_app_id(session) if app_mgr is not None and request.operation == "message" else None
        )
        request.priority = session._dispatch_paused and request.source == "human"
        if request.source == "human":
            manager._check_turn_quota(session)
        supersedes_handoff = human_message and unconfirmed_handoff
        current = self.current
        backend = current.attempt.backend if current is not None and current.attempt is not None else None
        managed_target = backend.managed_return_target if backend is not None else None
        return_binding = command.return_parent
        managed_steer = (
            current is not None and current.phase == "stream" and not current.interrupted
            and return_binding is not None and return_binding.attempt_id is not None and managed_target is not None
            and current.request.request_id == return_binding.reference.request_id == managed_target.owner_request_id
            and current.request.work_id == return_binding.work_id == request.work_id
            and current.settlement.attempt_id == return_binding.attempt_id == managed_target.attempt_id
            and is_managed_terminal_return(request.source, request.delivery_id)
            and not request.batch_return and request.question_id is None
            and not session._dispatch_paused and not session._pending_queue
            and isinstance(request, QueuedPrompt)
            and self._return_context_fits(session._run.knowledge_context, request.knowledge_context)
        )
        eligible = command.steerable and isinstance(request, QueuedPrompt) and not request.attachment_ids
        action: InputAction = "queued"
        if (eligible and human_message and not supersedes_handoff and isinstance(request, QueuedPrompt)
                and request.wiki_mode in {None, "auto"}):
            action, _ = self.input_decision(agent)
        elif (eligible and managed_steer and current is not None and current.request.operation == "message"
              and session._steer_open and backend is not None and backend.steering_open
              and self._steer_configuration_matches(session, agent)):
            action = self._steer_limit(backend) or "steer"
        steering = action == "steer"
        reason_code = action if action in {"steer_pending_limit", "steer_retention_limit"} else None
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
        if not steering or managed_steer:
            queue_reason = "managed_return_inline" if steering else reason_code
            snapshot["items"].append({
                "request_id": request.request_id, "source": request.source, "operation": request.operation,
                "summary": request.summary, "priority": request.priority,
                **({"reason_code": queue_reason} if queue_reason is not None else {}),
            })
        queued = not steering and (self.current is not None or session._dispatch_paused)
        notification = (self._queued_event(request, snapshot, reason_code=reason_code) if queued
                        else {"type": "dispatch_state", "session_id": session.id, "dispatch_state": snapshot})
        if not self.owner.publisher.can_offer(notification):
            raise SessionMailboxFull("Session notification capacity is full; retry this input later")
        request.order = session._dispatch_order + 1
        disposition = "accepted"
        if steering:
            disposition = "steered"
            if managed_steer:
                assert isinstance(request, QueuedPrompt) and return_binding is not None
                request.return_attempt_id = return_binding.attempt_id
                payload["return_attempt_id"] = request.return_attempt_id
        from ..knowledge import encode

        payload.update(source=request.source, delivery_id=request.delivery_id, work_id=request.work_id,
                       question_session_id=request.question_session_id, question_id=request.question_id,
                       priority=request.priority, order=request.order)
        if request.operation == "message":
            assert request.knowledge_context is not None
            payload.update(trusted_request=request.trusted_request, knowledge=encode(request.knowledge_context))
        superseded_handoff = None
        handoff_withdrawal = None
        if (supersedes_handoff and self.current is not None and session._ticket_batch_request_id is not None
                and not session._dispatch_paused):
            superseded_handoff = (self.current.request.request_id, session._ticket_batch_request_id)
            handoff_withdrawal = self.current.settlement.withdrawal
        if manager.session_deleting(session.id) or not work_is_open(request.work_id):
            return SubmissionReceipt.closed(request.request_id, "withdrawn")
        bound_source = conversation_handoff_source(session.fork_metadata)
        updated_handoff = None

        async def check_handoff(tx: Transaction) -> None:
            nonlocal updated_handoff
            raw, _ = await check_opening_handoff(tx, manager, session, handoff_source, human_opening=human_message)
            metadata = json.loads(raw)
            metadata.pop("prefilled_prompt", None)  # From admission, the edited text belongs to its saved input.
            metadata["handoff_source"] = handoff_data
            updated_handoff = json.dumps(metadata)
            await tx.execute("UPDATE sessions SET fork_metadata=? WHERE id=?", (updated_handoff, session.id))

        admission = (
            app_mgr.track_write_admission(queue_app_id, session, request.request_id)
            if app_mgr is not None and queue_app_id is not None and not steering else nullcontext()
        )
        with admission:
            try:
                created, row = await database.admit_client_submission(
                    session.id, client_id, digest, request.request_id, payload=payload,
                    receipt={"accepted": True, "disposition": disposition}, recovery_of=command.recovery_of,
                    schedule=command.schedule,
                    new_session={key: getattr(session, key) for key in (
                        "id", "name", "working_dir", "created_at", "credential_id", "agent_id", "origin", "backend", "user_id",
                        "defaults_source",
                    )} if new_session else None,
                    superseded_handoff=superseded_handoff,
                    handoff_withdrawal=handoff_withdrawal,
                    reason_code=reason_code,
                    require_live=require_live,
                    check_handoff=check_handoff if bound_source is not None or handoff_source is not None else None,
                    build=command.build,
                )
            except ScheduleAdmissionInterrupted as error:
                raise asyncio.CancelledError from error
            except asyncio.CancelledError:
                # A durable COMMIT can finish before cancellation returns to us.
                # Failure takeover verifies this exact input before projecting it.
                if steering:
                    self._unconfirmed_steer_admission = request.request_id
                else:
                    self._unconfirmed_queue_admission = self._pending_input(request, reason_code=reason_code), new_session
                raise
            if not created:
                return self._existing_input(row, digest, pointers)
            if updated_handoff is not None:
                session.fork_metadata = updated_handoff
            restored_handoff_history = row.get("restored_handoff_history")
            if restored_handoff_history is not None:
                request.ticket_batch_candidate_for = row["payload"]["ticket_batch_candidate_for"]
            if new_session:
                manager.sessions[session.id] = session
            session._dispatch_order = request.order
            queue_entry = self._pending_input(request, reason_code=reason_code)
            if steering:
                if managed_steer:
                    queue_entry.return_target = managed_target
                session._steer_queue.append(queue_entry)
            else:
                session._pending_queue.append(queue_entry)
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
        if queued and queue_entry in session._pending_queue:
            assert self.dispatch_notice is not None
            queue_entry.queued_event = self._queued_event(request, self.dispatch_notice["dispatch_state"], reason_code=reason_code)
        if new_session:
            async def retire_target() -> None:
                try:
                    completion = await receipt.wait()
                    assert receipt.execution is not None
                    await receipt.execution.wait_driver()
                    if (not receipt.execution.schedule_withdrawal_confirmed
                            and (completion.state != "completed" or completion.recording_state != "committed")):
                        logger.error("Schedule completion is %s, recording is %s (session=%s request=%s)",
                                     completion.state, completion.recording_state, session.id, completion.request_id)
                finally:
                    try:
                        while True:
                            revision = session._dispatch_revision
                            if await manager.auto_archive_scheduled_session(session.id, expected_session=session):
                                break
                            # Idle delivery may have deferred to this task
                            # while the archive decision was in flight.
                            if (session._dispatch_revision == revision or self.current is not None
                                    or session._dispatch_paused or session._pending_queue):
                                break
                    finally:
                        session._schedule_owns_retirement = False

            retirement = asyncio.create_task(retire_target(), name=f"schedule-retirement-{session.id}")
            session._schedule_owns_retirement = True
            manager._own_task(retirement)
            return TemporaryScheduleReceipt(disposition=receipt.disposition, request_id=receipt.request_id,
                                            _completion=receipt._completion, execution=receipt.execution,
                                            operation=receipt.operation, retirement=retirement)
        return receipt

    async def _withdraw_batch_work(self, *, withdraw_returns: bool) -> None:
        session = self.owner.session
        for pending in tuple(session._pending_queue):
            if pending.source == "handoff" or (withdraw_returns and pending.batch_return):
                await self.complete(pending, reason="withdrawn")

    @staticmethod
    def _pending_input(request: SessionRequest, *, reason_code: str | None = None) -> PendingInput:
        return PendingInput(request.request_id, request.source, request.summary, request.work_id,
                            request.priority, request.order, operation=request.operation,
                            batch_return=request.batch_return, ticket_batch_candidate_for=request.ticket_batch_candidate_for,
                            reason_code=reason_code, delivery_id=request.delivery_id,
                            build_directory=request.build_directory if isinstance(request, QueuedPrompt) else None,
                            git_anchor=request.git_anchor if isinstance(request, QueuedPrompt) else None)

    def _queued_event(
        self, request: SessionRequest | PendingInput, snapshot: dict[str, Any], *, reason_code: str | None = None,
    ) -> dict[str, Any]:
        return {
            "type": "queued", "session_id": self.owner.session.id, "content": request.summary,
            "request_id": request.request_id, "queue_length": len(snapshot["items"]),
            "dispatch_state": snapshot,
            **({"reason_code": reason_code} if reason_code is not None else {}),
        }

    def _steer_configuration_matches(self, session: Session, agent: dict[str, Any] | None) -> bool:
        execution = self.current
        if execution is None or execution.prepared is None:
            return False
        prepared = execution.prepared
        if not prepared.tools.can_steer or not prepared.matches_settings(session, agent):
            return False
        try:
            config = self.owner.manager._run_config(session, agent, prepared.tools.connectors)
            return prepared.backend.matches_configuration(config, session.working_dir, prepared.credential)
        except (OSError, ValueError):
            # The committed Agent can target a different runtime, or its directory may have moved.
            return False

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
        error_details: dict[str, Any] | None = None,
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
        request, attempt = execution.request, execution.attempt
        if (status != "success" and isinstance(request, QueuedPrompt) and request.handoff_source is not None
                and not execution.conversation_handoff_written and (attempt is None or (
                    attempt.backend.profile.native_input_transport is None and not attempt.backend.input_may_have_run))):
            # Finalize the local write boundary before persistence can yield.
            # Stop, timeout and failure have the same proof if no frame began.
            if attempt is not None:
                attempt.backend.close_admission()
            settlement.conversation_opening_unsent = True
            rejected_input = {"content": request.prompt, "attachment_ids": request.attachment_ids}
            if request.handoff_client_id is not None:
                rejected_input["client_request_id"] = request.handoff_client_id
        outcome = TurnOutcome(
            request_id=settlement.request_id, status=status, operation=execution.request.operation,
            message=safe_diagnostic(message), code=code,
            watchdog=metadata.get("watchdog") if metadata else None,
            activity=settlement.activity,
            provider_code=provider_code,
            error_details=error_details,
            recovery=dict(settlement.recovery),
            recording_integrity="incomplete" if settlement.protocol_issues else "complete",
            recording_issues=dict(settlement.protocol_issues),
            recording_locations=list(settlement.protocol_locations),
            compact=CompactResult(effect="not_applied") if execution.request.operation == "compact" else None,
        )
        execution.record_attempt_cost()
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

    def _observe_request(
        self, execution: Execution, *, saved: SavedTerminal | None = None,
        fallback: Literal["record_failed", "unconfirmed", "not_executed"] = "unconfirmed",
    ) -> None:
        """Offer once at commit, definite rejection or the end of original verification."""
        from .. import monitor

        settlement = execution.settlement
        if settlement.outcome_offered or execution.request.operation != "message":
            return
        settlement.outcome_offered = True
        stored = settlement.stored
        selected_at = stored.created_at if stored is not None else None
        backend = settlement.request_backend
        committed = settlement.outcome if settlement.recording_state == "committed" else None
        if settlement.terminal_insert_rejected:
            fallback = "record_failed"
        elif fallback == "unconfirmed" and settlement.withdrawal.confirmed:
            fallback = "not_executed"
        duration = (settlement.event or {}).get("duration_ms")
        if saved is not None:
            committed = TurnOutcome.model_validate(saved.outcome)
            if committed.operation != "message" or committed.request_id != settlement.request_id:
                return
            # The original transaction can finalize the ticket receipt after selection.
            selected = stored.content if stored is not None else None
            if isinstance(selected, dict) and selected.get("ticket_supplement") is None and "ticket_supplement" in saved.outcome:
                selected = {**selected, "ticket_supplement": saved.outcome["ticket_supplement"]}
            if selected_at != saved.created_at or settlement.seq != saved.seq or selected != saved.outcome:
                backend = duration = None
            selected_at = saved.created_at
        try:
            timestamp = datetime.fromisoformat(selected_at).timestamp() if selected_at else None
        except (ValueError, OSError, OverflowError):
            timestamp = None
        from ..monitor.store import FailureKind

        category: FailureKind | None = None
        if committed is not None and committed.status == "failed":
            if committed.watchdog is not None or committed.code == "turn_timeout":
                category = "timeout"
            elif committed.code in {"preparation_failed", "initialization_error", "working_directory_changed", "fork_worktree_changed"}:
                category = "preparation"
            elif committed.code in {"auth_error", "auth_expired", "auth_failed"}:
                category = "authentication"
            else:
                category = "unclassified"
        result = monitor.RequestOutcome(
            session_id=self.owner.session.id, request_id=settlement.request_id, backend=backend,
            completed_at=timestamp if timestamp is not None else time.time(),
            time_basis="selected" if timestamp is not None else "observed",
            outcome=fallback if committed is None else "failure" if committed.status == "failed" else committed.status,
            duration_ms=duration if committed is not None else None,
            failure_kind=category,
        )
        monitor.record(result)

    async def _record_terminal(self, execution: Execution) -> dict[str, Any]:
        """The owner awaits the original bounded transaction, then offers I/O."""
        session, settlement = self.owner.session, execution.settlement
        assert settlement.stored is not None and settlement.event is not None
        stored = settlement.stored
        attempt = execution.attempt
        if settlement.seq is None:
            if attempt is not None:
                self._capture_recording(execution)
                assert settlement.outcome is not None
                if execution.request.operation == "compact":
                    settlement.outcome.compact = attempt.backend.compact_result
                    if settlement.outcome.compact.effect == "unknown":
                        await self.owner.manager._unconfirmed_context_owned(session)
                native_status = attempt.backend.native_terminal_status
                if native_status in {"completed", "failed", "interrupted"}:
                    settlement.outcome.native_status = cast(Literal["completed", "failed", "interrupted"], native_status)
                result = attempt.result
                if isinstance(result, AcpPromptResult) and result.group_responses_incomplete:
                    settlement.protocol_issues["native_input_group_incomplete"] = 1
                if (attempt.backend.profile.requires_native_answer_source
                        and settlement.outcome.operation == "message" and settlement.outcome.status == "success"
                        and result is not None and result.answer_source is None):
                    settlement.protocol_issues[NATIVE_ANSWER_SOURCE_MISSING] = 1
                settlement.outcome.recording_integrity = "incomplete" if settlement.protocol_issues else "complete"
                settlement.outcome.recording_issues = dict(settlement.protocol_issues)
                settlement.outcome.recording_locations = list(settlement.protocol_locations)
                watchdog = settlement.outcome.watchdog
                if watchdog is not None and watchdog.idle_policy_source is not None:
                    watchdog.cancel_requested = attempt.clock.cancel_requested
                    watchdog.native_cancel_observed = attempt.backend.native_cancel_observed
                    state = attempt.backend.retirement_observation.state
                    watchdog.retirement = "unconfirmed" if state == "pending" else state
                    notes = ["Any output saved from this attempt remains in the transcript."]
                    if settlement.outcome.recording_integrity == "incomplete":
                        notes.append("Some required output could not be verified.")
                    if watchdog.native_cancel_observed:
                        notes.append("The backend reported cancellation.")
                    if watchdog.retirement == "proven":
                        notes.append("Backend retirement was confirmed.")
                    else:
                        notes.append("Backend retirement could not be confirmed.")
                    summary, _, diagnostic = (settlement.outcome.message or "").partition("\n")
                    settlement.outcome.message = attempt.backend.format_diagnostic(
                        (" ".join([summary, *notes]), diagnostic))
                    settlement.event["message"] = settlement.outcome.message
                input_group = attempt.backend.recorded_acp_input_group(
                    session.id, recording_complete=not settlement.protocol_issues,
                )
                answer_scope = result
                if result is None and settlement.outcome.status == "failed":
                    answer_scope = attempt.retired_answer_scope
                if (execution.request.operation == "message"
                        and answer_scope is not None and answer_scope.answer_source is not None):
                    source = answer_scope.answer_source
                    answer = None
                    group_end = answer_scope.answer_group
                    group_start = answer_scope.group_answer_start if isinstance(answer_scope, AcpPromptResult) else None
                    # Falling back to the opening still requires the rejected
                    # writes to have been recorded before promoting any text.
                    group_complete = (group_start is None and input_group is None) or (
                        settlement.outcome.status == "success" and not settlement.protocol_issues
                    )
                    if group_end is not None and group_complete and "native_final_missing" not in settlement.protocol_issues:
                        first_group = group_end if group_start is None else group_start
                        seqs = []
                        for seq, (group, metadata) in attempt.answer_rows.items():
                            record = metadata.record
                            assert record is not None
                            if (first_group <= group <= group_end and child_key(record.source) is None
                                    and matches_answer_source(record.source, source)):
                                seqs.append(seq)
                                if record.text_purpose == "progress":
                                    settlement.answer_promotions[seq] = metadata.model_dump()
                        if seqs or answer_scope is result:
                            answer = VersionedFinalAnswerRef.model_validate({"version": 1, "attempt_id": attempt.attempt_id,
                                "source": source.model_dump(), "message_seqs": seqs})
                            if isinstance(answer_scope, AcpPromptResult) and (proof := answer_scope.answer_group_proof) is not None:
                                stored.tool_input = {**(stored.tool_input or {}), "acp_answer_group": {
                                    **proof.model_dump(), "owner_session_id": session.id,
                                }}
                    if answer is not None or answer_scope is result:
                        settlement.outcome = VersionedTurnOutcome.model_validate({**settlement.outcome.model_dump(),
                            "final_answer": answer, **({"native_stop_reason": answer_scope.native_stop_reason}
                                                      if answer_scope.native_stop_reason else {})})
                        if answer is not None or group_start is None:
                            stored.runtime_metadata = RuntimeMetadata(request_id=settlement.request_id,
                                attempt_id=attempt.attempt_id, record=RuntimeRecord(version=1, source=source))
                if (execution.request.operation == "message" and settlement.outcome.status == "failed"
                        and settlement.outcome.final_answer is None
                        and (opening_source := attempt.backend.recorded_acp_opening_response_source()) is not None):
                    # A proof write can close collection before a native result is offered.
                    stored.runtime_metadata = RuntimeMetadata(request_id=settlement.request_id,
                        attempt_id=attempt.attempt_id, record=RuntimeRecord(version=1, source=opening_source))
                    stored.tool_input = {**(stored.tool_input or {}), "acp_group_opening":
                        AcpGroupOpening(version=1, owner_session_id=session.id).model_dump()}
                stored.content = settlement.outcome.model_dump()
                settlement.event["content"] = stored.content
                if input_group is not None:
                    stored.tool_input = {**(stored.tool_input or {}), "acp_input_group": input_group.model_dump(exclude_none=True)}
                if ((resume_exit := attempt.backend.retired_resume_evidence()) is not None
                        and not (resume_exit.steer_writes and settlement.protocol_issues)):
                    exit_fields = resume_exit.model_dump(exclude_none=True)
                    exit_fields["owner_session_id"] = session.id
                    if not attempt.acp_commands.effects_settled:
                        exit_fields["effects_settled"] = False
                    stored.tool_input = {**(stored.tool_input or {}), "acp_resume_exit": exit_fields}
            if settlement.native_responses:
                from ..runtime_records import (
                    NativeResponseEvidence,
                    PriorNativeResponseAttempt,
                )

                prior = [PriorNativeResponseAttempt(
                    request_id=settlement.request_id, attempt_id=attempt_id, replies=replies,
                ) for attempt_id, replies in settlement.native_responses.items()
                    if attempt_id != settlement.attempt_id]
                evidence = NativeResponseEvidence(version=1, prior=prior,
                    current=settlement.native_responses.get(settlement.attempt_id or "", []))
                stored.tool_input = {**(stored.tool_input or {}), "native_response_evidence": evidence.model_dump()}
            if stored.tool_input is not None:
                settlement.event["tool_input"] = stored.tool_input
        database = self.owner.manager.db
        assert database is not None
        settlement.seq = session._next_message_seq
        session._next_message_seq += 1
        withdrawal = settlement.outcome.code if settlement.outcome and settlement.outcome.code in HANDOFF_REFUSALS else None
        if withdrawal is None and settlement.conversation_opening_unsent:
            withdrawal = "handoff_opening_unsent"
        opening = isinstance(execution.request, QueuedPrompt) and execution.request.handoff_source is not None
        try:
            commit = await database.record_terminal(
                request_id=settlement.request_id, session_id=session.id,
                seq=settlement.seq, role=stored.role.value, type=stored.type,
                content=stored.content, is_error=stored.is_error,
                session_id_ref=stored.session_id, cost=stored.cost,
                created_at=stored.created_at,
                restore_unsent_handoff=execution.request.source == "handoff",
                schedule_stop_reason=execution.schedule_stop_reason,
                conversation_opening=opening,
                conversation_opening_withdrawal=withdrawal,
                conversation_opening_unsent=settlement.conversation_opening_unsent,
                attempt_id=settlement.attempt_id, execution_generation=self.owner.manager._dispatch_generation,
                answer_promotions=settlement.answer_promotions or None,
                **({"runtime_metadata": stored.runtime_metadata.model_dump()} if stored.runtime_metadata is not None else {}),
                **({"tool_input": stored.tool_input} if stored.tool_input is not None else {}),
            )
        except DatabaseBusy:
            if execution.schedule_stop_reason is None:
                raise
            # No SQL ran. Release the reservation before processing subsequent
            # commands, and reserve the current sequence when retrying.
            session._next_message_seq = settlement.seq
            # Stop already sealed the original writer. Retry its selected record after contention.
            database.health.require_healthy()
            self.owner.wake()
            return settlement.event
        except TerminalInsertRejected:
            # The transaction rolled back. Preserve the original Owner failure
            # and let its existing confirmation read take precedence.
            settlement.terminal_insert_rejected = True
            raise
        except TerminalConflict as error:
            settlement.recording_state = "failed"
            self._observe_request(execution, saved=error.existing, fallback="record_failed")
            event = {"type": "recording_failed", "session_id": session.id,
                     "request_id": settlement.request_id, "recording_state": "failed",
                     "terminal": False, "message": "This request conflicts with an already recorded outcome."}
            settlement.event = event
            self._queue_publication(execution, event)
            self.owner.wake()
            return event
        # Original commit acknowledgement precedes projection and publication.
        settlement.recording_state = "committed"
        self._observe_request(execution)
        if commit.conversation_opening_confirmed:
            session.fork_metadata = fork_helpers.consumed_fork_metadata(session.fork_metadata)
            if execution.input_history is not None:
                execution.input_history_dirty = True
        self.owner.manager._tag_persisted(settlement.event, settlement.seq, stored)
        if commit.restored_history is not None:
            self._restore_handoff_history(execution, commit.restored_history)
        if commit.ticket_batch_id is not None:
            session._ticket_batch_request_id = commit.ticket_batch_id
            execution.human_message_claimed = False
        stored.content = settlement.event["content"] = commit.content
        if commit.answer_promotions:
            settlement.event["answer_promotions"] = list(commit.answer_promotions)
        if settlement.outcome is not None and isinstance(commit.content, dict) and "ticket_supplement" in commit.content:
            settlement.outcome.ticket_supplement = commit.content["ticket_supplement"]
        if commit.schedule_withdrawn:
            self._confirm_schedule_withdrawal(execution.request.request_id)
        session.restore_message_state(*await database.message_sequence_state(session.id))
        self._queue_publication(execution, deepcopy(settlement.event))
        self.owner.wake()
        return settlement.event

    def _restore_handoff_history(self, execution: Execution, native_id: str) -> None:
        session = self.owner.session
        if session.claude_session_id != native_id:
            session.claude_session_id, session.context_state = native_id, None
            self.context_changed()
        execution.input_changed.set()

    async def _cancel_schedule_fire(self, fire: ScheduleFire) -> tuple[bool, asyncio.Future[None] | None]:
        session, manager = self.owner.session, self.owner.manager
        database = manager.input_database()
        original = None
        try:
            row = await database.get_schedule_definition(fire.schedule_id, user_id=session.user_id)
            if row is None or row["active_session_id"] != session.id or ScheduleFire.from_active(row) != fire:
                return False, None
            identity = (fire.request_id, "schedule", fire.delivery_id)
            for pending in session._pending_queue:
                if (pending.request_id, pending.source, pending.delivery_id) == identity:
                    await self.complete(pending, reason="cancelled_before_start")
                    return True, None
            original = self.current
            if (original is None or original.interrupted or original.settlement.outcome is not None
                    or (original.request.request_id, original.request.source, original.request.delivery_id) != identity):
                return False, None
            # The Owner has verified this slot before sealing its writer.
            observation = session._request_observations.get(fire.request_id)
            await self._interrupt("user", withdrawal_reason="cancelled_before_start", retry_withdrawal=False)
        except DatabaseBusy as error:
            if original is not None and original.interrupted:
                raise
            database.health.require_healthy()
            raise ScheduleCancellationBusy("Storage is busy. Try cancelling the fire again.") from error

        withdrawn = observation is not None and observation.schedule_withdrawal_confirmed
        return True, None if withdrawn else original.retired

    async def _withdraw_schedule_execution(self, execution: Execution, reason: str) -> bool:
        session, manager, request = self.owner.session, self.owner.manager, execution.request
        attempt = execution.attempt
        if attempt is not None and attempt.backend.profile.native_input_transport is None:
            return False
        withdrawn = await manager.input_database().withdraw_unsent_schedule_input(
            session.id, request.request_id, reason=reason, before_first_attempt=attempt is None,
            withdrawal=execution.settlement.withdrawal,
        )
        if withdrawn:
            self._observe_request(execution)
            # The committed guard rules out both an existing and a later send reservation.
            request.started = False
            self._confirm_schedule_withdrawal(request.request_id)
            self._finish_observation(request.request_id, execution)
            manager._finish_receipt(session, self.completion(request, reason=reason, execution=execution))
        return withdrawn

    async def _interrupt(
        self, cause: Literal["user", "shutdown"], *, retain_unstarted: bool = False,
        code: str | None = None, message: str | None = None,
        batch_request_id: str | None = None, restored_handoff_history: str | None = None,
        withdrawal_reason: str | None = None, retry_withdrawal: bool = True,
    ) -> bool:
        session, execution = self.owner.session, self.current
        was_interrupted = execution is not None and execution.interrupted
        schedule_withdrawn = False
        if execution is not None and execution.request.source == "schedule" and not was_interrupted:
            reason = withdrawal_reason or code or ("shutdown" if cause == "shutdown" else "withdrawn")
            if execution.settlement.outcome is None and not retain_unstarted:
                # Commit before changing execution state. Preparation still belongs to this Owner.
                while True:
                    try:
                        schedule_withdrawn = await self._withdraw_schedule_execution(execution, reason)
                        break
                    except DatabaseBusy:
                        if not retry_withdrawal:
                            raise
                        self.owner.manager.input_database().health.require_healthy()
                        # The stop has been accepted. Seal the captured writer
                        # while waiting to commit its original withdrawal decision.
                        if execution.attempt is not None:
                            self._seal_stop_host(execution.attempt.backend, cause)
                        await asyncio.sleep(0.05)
            if not schedule_withdrawn:
                execution.schedule_stop_reason = reason

        session._steer_open = False
        if self.steer is not None:
            if self.steer.write is not None:
                self.steer.write.cancel()
        if execution is not None and not was_interrupted:
            execution.interrupted = True
            # Discard a pre-Stop snapshot. Retirement itself may still produce
            # a committed installation proof for this same execution.
            if execution.input_history is not None:
                execution.input_history_dirty = True
            self._set_idle_warning(None)
            if execution.deadline is not None:
                execution.deadline.cancel()
            execution.settlement.request_interruption(cause)
            if execution.attempt is not None:
                # Seal the captured writer before the Owner waits for storage.
                self._seal_stop_host(execution.attempt.backend, cause)
            if execution.request.source == "handoff":
                database = self.owner.manager.input_database()
                reason = "shutdown" if cause == "shutdown" else "withdrawn"
                if restored_handoff_history is None:
                    restored_handoff_history = await database.withdraw_unsent_handoff(
                        session.id, execution.request.request_id, reason, withdrawal=execution.settlement.withdrawal,
                    )
                if restored_handoff_history is not None:
                    self._restore_handoff_history(execution, restored_handoff_history)
                    execution.request.started = False
        if batch_request_id is not None:
            await self.owner.manager.input_database().stop_ticket_batch(session.id, batch_request_id)
            session._ticket_batch_request_id = None
        await self._requeue_waiting_steers()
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
            attempt = execution.attempt
            settlement = execution.settlement
            # A retry in backoff or preparation has already left the prior attempt.
            timeout = (attempt.timeout_at_end(settlement)
                       if attempt is not None and execution.phase in {"start", "stream", "retire"} else None)
            if attempt is not None and timeout is not None:
                # Let the original reader and retirement settle before the
                # normal attempt classifier records the terminal outcome.
                attempt.clock.timeout = timeout
            else:
                original_message, original_code = settlement.interruption()
                await self.settle(
                    execution, status="interrupted",
                    message=message or original_message, code=code or original_code,
                    defer_recording=bool(attempt is not None and attempt.backend.captures_retirement_output),
                )
        elif not schedule_withdrawn:
            await self.complete(execution.request,
                                reason="shutdown" if cause == "shutdown" else "withdrawn",
                                execution=execution)
        if ((execution.phase in {"start", "stream", "retry"}
                or execution.phase == "prepare" and execution.request.source == "handoff"
                and get_harness(session.backend).profile.handoff_opening == "submitted_input")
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
        # A held process can have accepted observations after its attempt's
        # main consumer has released output.
        defer_legacy_cards = backend.reusable and session._run.backend is backend
        if backend.captures_retirement_output:
            backend.retire(reason=reason)
        backend.invalidate_activity()
        frames = manager._forget_backend(session, backend, reason=reason, defer_legacy_cards=defer_legacy_cards)
        if self.current is not None:
            for frame in frames:
                self._queue_publication(self.current, frame, backend=backend)
        session_id = session.id
        async def retire_original() -> None:
            try:
                await backend.interrupt()
            except Exception as error:
                logger.warning("Backend interrupt failed session=%s error=%s\n%s",
                               session_id, type(error).__name__, backend.format_exception(error))
            try:
                await backend.stop()
            except Exception as error:
                # The Run retains the original exit proof and logs its chain.
                # Cross-session waiters only own this retirement task.
                raise RuntimeError(backend.exception_message(error)) from None
        task = self.task(retire_original(), f"backend-retirement-{session.id}")
        session._run.retirements[id(backend)] = BackendRetirement(
            backend, task, deque(frames if self.current is None else ()), session.user_id,
            legacy_cards_reason=reason if defer_legacy_cards else None,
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
        if (steer is not None and write is not None and write.done()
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
        if (execution.pending_publications or any(not item.delivered for item in publications)
                or any(notice.publication is None or not notice.publication.delivered for notice in prefix)
                or execution.settlement.event is not None and execution.terminal is None):
            return "unavailable"
        return "delivered"

    def end_completions(self) -> EndedOwnerInputs:
        """Manager takes over only the ended writer's original observations."""
        session, manager, execution = self.owner.session, self.owner.manager, self.current
        inline = tuple(session._inline_requests.get(execution.request.request_id, ())) if execution is not None else ()
        steer = self.steer
        if steer is not None and steer.execution is not execution:
            steer = None
        preparing = steer.request if steer is not None and steer.write is None else None
        waiting = tuple(item for item in session._steer_queue
                        if preparing is None or item.request_id != preparing.request_id)
        carrier = session._request_observations.get(execution.request.request_id) if execution is not None else None
        ended = EndedOwnerInputs(tuple(session._request_completions), execution, inline, preparing, waiting, carrier)
        inline_ids = {request.request_id for request in inline}
        inputs: dict[str, PendingInput | SessionRequest] = {
            request.request_id: request for request in (*session._pending_queue, *session._steer_queue)
        }
        deferred = {item.request_id for item in waiting}
        if execution is not None:
            attempt, settlement = execution.attempt, execution.settlement
            if attempt is not None and settlement.outcome is None:
                # Only a seal from the original execution can classify its
                # deadline. Manager cleanup may close an otherwise open run.
                attempt.clock.timeout = attempt.timeout_at_end(settlement)
            inputs[execution.request.request_id] = execution.request
            inputs.update((request.request_id, request) for request in inline)
            needs_confirmation = self._terminal_needs_confirmation(execution)
            local = execution.attempt is not None and execution.attempt.backend.profile.native_input_transport is None
            if needs_confirmation:
                deferred.add(execution.request.request_id)
            elif execution.request.request_id in ended.request_ids and execution.owns_completion(session):
                self._observe_request(execution)
            if needs_confirmation or local:
                deferred.update(inline_ids)
            if steer is not None:
                deferred.add(steer.request.request_id)
        for request_id in ended.request_ids:
            if request_id in deferred:
                # The original writer and storage can still settle delivery.
                continue
            request = inputs.get(request_id)
            carrying = None
            if request is None:
                completion = RequestCompletion(request_id, request_id, "unavailable",
                    reason="Session owner failed; retained input requires review", notification_state="unavailable")
            else:
                carrying = execution if execution is not None and (
                    request is execution.request or request_id in inline_ids
                ) else None
                completion = self.completion(request,
                    settlement=carrying.settlement if carrying is not None else None,
                    actual_request_id=carrying.request.request_id if carrying is not None else None,
                    notification_state=self.notification_state(carrying) if carrying is not None else "unavailable",
                    reason="Session owner failed; retained input requires review", owner_ended=True, execution=carrying)
            self._finish_observation(request_id, carrying, unavailable=request is None)
            manager._finish_receipt(session, replace(completion, ended_owner_inputs=ended.request_ids))
        return ended

    @staticmethod
    def _terminal_needs_confirmation(execution: Execution) -> bool:
        settlement = execution.settlement
        return settlement.seq is not None and settlement.recording_state == "selected"

    async def confirm_ended_terminal(self, ended: EndedOwnerInputs, *, lock_timeout: float = 1.0) -> None:
        execution = ended.execution
        if execution is None or not ended.request_ids or not self._terminal_needs_confirmation(execution):
            return
        session, manager, request = self.owner.session, self.owner.manager, execution.request
        terminal = await manager.input_database().get_terminal_record(session.id, request.request_id, lock_timeout=lock_timeout)
        if terminal is not None:
            execution.settlement.outcome = TurnOutcome.model_validate(terminal.outcome)
            execution.settlement.recording_state = "committed"
        self._observe_request(execution, saved=terminal)
        if request.request_id in ended.request_ids:
            completion = self.completion(request, settlement=execution.settlement, owner_ended=True,
                notification_state=self.notification_state(execution), execution=execution)
            self._finish_ended_receipt(completion, execution, ended)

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

    async def settle_ended_inputs(self, ended: EndedOwnerInputs, requeued: set[str]) -> bool:
        """Settle inputs that reached their original writer after checking the carrier."""
        execution = ended.execution
        if execution is None or not execution.retired.done() or not ended.inline:
            return False
        session = self.owner.session
        local = execution.attempt is not None and execution.attempt.backend.profile.native_input_transport is None
        carrier = execution.request.request_id
        database = self.owner.manager.input_database()
        execution.apply_inline_proofs()
        for request in ended.inline:
            if request.request_id in requeued:
                continue
            if local and request.request_id not in session._request_completions:
                continue
            # The carrier's committed terminal is immutable. Release the
            # connection after each input to keep its SQL deadline independent.
            async with database.transaction(write=True, lock_timeout=5.0) as tx:
                inline_settlement: _Settlement | None = execution.settlement
                unsent = False
                reason = None
                if local:
                    delivery = await self._local_steer_delivery(request, execution, transaction=tx)
                    unsent = delivery == "not_sent"
                    if delivery == "not_sent":
                        reason = "steer_not_sent"
                    elif delivery == "confirmed":
                        execution.note_inline_dispatch(request.request_id, "accepted")
                    else:
                        inline_settlement = None
                        reason = "steer_delivery_unknown"
                completion = self.completion(request, settlement=inline_settlement, reason=reason,
                    actual_request_id=carrier, owner_ended=True, execution=execution,
                    notification_state=self.notification_state(execution))
                state, completion = await self._persist_completion(
                    completion, carrier, reason=completion.reason or "session_owner_ended",
                    unsent_steer=unsent, transaction=tx,
                )
            if state is None or (completion.state == "withdrawn" and state != "withdrawn"):
                continue  # Preserve uncertainty when storage did not confirm withdrawal.
            if (local or completion.state == "completed") and state != self._submission_completion_state(completion):
                continue
            if request.request_id in ended.request_ids and request.request_id in session._request_completions:
                self._finish_ended_receipt(completion, execution, ended)
        return True

    async def recover_ended_steer_requeue(self, ended: EndedOwnerInputs) -> set[str]:
        """Confirm which inputs the original transaction released before settling the remaining inputs."""
        inputs = self._steer_requeue
        if not inputs:
            return set()
        session = self.owner.session
        database = self.owner.manager.input_database()
        request_ids = tuple(item.request_id for item in inputs)
        while True:
            try:
                reasons = await database.requeued_steer_reasons(session.id, request_ids)
                break
            except (DatabaseBusy, DatabaseAdmissionExpired):
                # Until the read succeeds, input settlement could withdraw a
                # request the original transaction released to ordinary dispatch.
                logger.warning("Original steer requeue is awaiting storage session=%s", session.id)
                await asyncio.sleep(.1)
        for item in inputs:
            if item.request_id not in reasons:
                continue
            item.reason_code = reasons[item.request_id]
            if item not in session._pending_queue:
                session._pending_queue.append(item)
            if item.request_id in session._request_completions:
                completion = RequestCompletion(item.request_id, item.request_id, "unavailable",
                    reason="Session owner failed; retained input requires review",
                    notification_state="unavailable", operation=item.operation)
                self._finish_ended_receipt(completion, None, ended)
        session._steer_queue[:] = [item for item in session._steer_queue if item.request_id not in reasons]
        session._pending_queue.sort(key=lambda item: item.order)
        self._steer_requeue = ()
        return set(reasons)

    async def reconcile_ended_queue(self, ended: EndedOwnerInputs, requeued: set[str]) -> bool:
        """Reconcile unwritten inputs and update the paused projection."""
        session, manager = self.owner.session, self.owner.manager
        queued = session._pending_queue
        previously_visible = manager._session_dispatch_snapshot(session)["items"]
        uncertain, temporary = self._unconfirmed_queue_admission or (None, False)
        candidates = (*queued, uncertain) if uncertain is not None else tuple(queued)
        retained, unsent = await manager.input_database().ended_queue_inputs(
            session.id, tuple(item.request_id for item in candidates),
        ) if candidates else (set(), set())
        waiting = tuple(item.request_id for item in ended.waiting_steers if item.request_id not in requeued)
        if self._unconfirmed_steer_admission is not None:
            waiting = (*waiting, self._unconfirmed_steer_admission)
        preparing, execution = ended.preparing, ended.execution
        preparation = None
        if preparing is not None and preparing.request_id not in requeued:
            assert execution is not None
            preparation = (preparing.request_id, execution.request.request_id)
        withdrawn = await manager.input_database().settle_ended_queued_steers(
            session.id, waiting, preparation=preparation,
        ) if waiting or preparation is not None else {}

        # Preserve the observations and projection until storage confirms both.
        if candidates:
            for pending in queued:
                if pending.request_id in unsent and pending.operation == "message":
                    self._observe_queued(pending, "not_executed")
            queued[:] = [item for item in candidates if item.request_id in retained and item.request_id not in withdrawn]
            if uncertain is not None and uncertain.request_id in retained:
                # A commit can outlive receipt registration. Only this Owner's
                # exact admission, now confirmed by storage, joins its retirement.
                if uncertain.request_id not in self.owner.ended_input_ids:
                    self.owner.ended_input_ids += (uncertain.request_id,)
                session._dispatch_order = max(session._dispatch_order, uncertain.order)
                if temporary:
                    # The same transaction created the target and consumed
                    # the fire. Make that retained input visible for review.
                    manager.sessions[session.id] = session
        self._unconfirmed_queue_admission = None
        self._unconfirmed_steer_admission = None
        if withdrawn:
            session._steer_queue[:] = [item for item in session._steer_queue if item.request_id not in withdrawn]
            unwritten: tuple[PendingInput | QueuedPrompt, ...] = (
                ended.waiting_steers if preparing is None else (*ended.waiting_steers, preparing)
            )
            for item in unwritten:
                if item.request_id in withdrawn and item.request_id in session._request_completions:
                    completion = self.completion(item, reason=withdrawn[item.request_id], notification_state="unavailable")
                    self._finish_ended_receipt(completion, execution if item is preparing else None, ended)
        # The final revision also refreshes the browser's saved-input list.
        return bool(withdrawn) or [(item["request_id"], item.get("reason_code")) for item in previously_visible] != [
            (item.request_id, item.reason_code) for item in queued
        ]

    def _observe_queued(self, item: PendingInput, result: Literal["not_executed", "unconfirmed"]) -> None:
        from .. import monitor

        monitor.record(monitor.RequestOutcome(
            session_id=self.owner.session.id, request_id=item.request_id, backend=None,
            completed_at=time.time(), outcome=result, time_basis="observed",
        ))

    def finish_terminal_observation(self, ended: EndedOwnerInputs) -> None:
        # Only a pending terminal read deferred an execution observation.
        # A returned claim may already have left the queue during reconciliation.
        execution = ended.execution
        if (execution is not None and execution.request.request_id in ended.request_ids
                and self._terminal_needs_confirmation(execution)):
            self._observe_request(execution)

    def finish_unconfirmed_ended_requests(self, ended: EndedOwnerInputs) -> None:
        self.finish_terminal_observation(ended)
        if not ended.request_ids:
            return
        execution = ended.execution
        session = self.owner.session
        requests: tuple[SessionRequest | PendingInput, ...] = (
            ((execution.request, *ended.inline) if execution is not None else ())
            + ended.waiting_steers
            + ((ended.preparing,) if ended.preparing is not None else ())
        )
        for request in requests:
            if request.request_id not in ended.request_ids or request.request_id not in session._request_completions:
                continue
            carrying = None if isinstance(request, PendingInput) else execution
            self._finish_ended_receipt(RequestCompletion(
                request.request_id, carrying.request.request_id if carrying is not None else request.request_id, "unavailable",
                reason="Session owner failed; retained input requires review", notification_state="unavailable",
                operation=request.operation,
            ), carrying, ended)

    def _finish_ended_receipt(
        self, completion: RequestCompletion, execution: Execution | None, ended: EndedOwnerInputs,
    ) -> None:
        # A storage timeout changes the receipt, not which attempt could have
        # received the frame. Requeued inputs have no carrying execution.
        steer = self.steer
        if (execution is not None and ended.carrier is not None and steer is not None
                and steer.request.request_id == completion.input_request_id and steer.write is not None
                and not self._writer_returned_unsent(steer)):
            self.owner.session._request_observations[completion.input_request_id].follow(ended.carrier)
        self._finish_observation(completion.input_request_id, execution)
        self.owner.manager._finish_receipt(self.owner.session, replace(completion, ended_owner_inputs=ended.request_ids))

    def _writer_returned_unsent(self, steer: _Steer) -> bool:
        write = steer.write
        if write is None or not write.done():
            return False
        error = None if write.cancelled() else write.exception()
        return self._steer_proved_unsent(steer, error) or (
            not write.cancelled() and error is None and write.result() is None)

    async def _local_steer_delivery(
        self, request: QueuedPrompt, execution: Execution, *, transaction: Transaction | None = None,
    ) -> Literal["not_sent", "confirmed", "unknown"]:
        steer = self.steer
        if steer is not None and steer.request is request and self._writer_returned_unsent(steer):
            return "not_sent"
        row = await self.owner.manager.input_database().get_submission_for_request(
            self.owner.session.id, request.request_id, **({"transaction": transaction} if transaction is not None else {}),
        )
        if row is not None and row["execution_owner"] == execution.request.request_id and row["delivery_state"] == "confirmed":
            return "confirmed"
        return "unknown"

    async def _persist_completion(
        self, completion: RequestCompletion, owner: str, *, reason: str, unsent_steer: bool,
        transaction: Transaction | None = None, withdrawal: CommitReceipt | None = None,
    ) -> tuple[str | None, RequestCompletion]:
        database = self.owner.manager.input_database()
        session_id, request_id = self.owner.session.id, completion.input_request_id
        options = {"transaction": transaction} if transaction is not None else {}
        if unsent_steer:
            committed = await database.withdraw_unsent_steer(session_id, request_id, owner, reason=reason, **options)
            return "withdrawn", replace(completion, reason=committed)
        state = await database.complete_client_submission(
            session_id, request_id, owner=owner, state=self._submission_completion_state(completion), reason=reason,
            withdrawal=withdrawal, **options,
        )
        return state, completion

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

    def _confirm_schedule_withdrawal(self, request_id: str) -> None:
        if observation := self.owner.session._request_observations.get(request_id):
            observation.confirm_schedule_withdrawal()

    async def complete(
        self, request: SessionRequest | PendingInput, *, settlement: _Settlement | None = None,
        reason: str | None = None, actual_request_id: str | None = None,
        published: bool = True,
        execution: Execution | None = None,
        unsent_steer: bool = False,
    ) -> None:

        session, manager = self.owner.session, self.owner.manager
        queued = request if isinstance(request, PendingInput) else None
        future = session._request_completions.get(request.request_id)
        if future is None or future.done():
            if queued is not None:
                self._forget_queued(queued)
                self.changed()
            return
        completion = self.completion(request, settlement=settlement, reason=reason,
            actual_request_id=actual_request_id, notification_state="delivered" if published else "failed",
            execution=execution)
        persist = not (
            completion.state == "completed" and completion.recording_state == "committed"
            and completion.request_id == request.request_id
        )
        if persist:
            steer = self.steer
            storage_owner = actual_request_id or request.request_id
            if (actual_request_id is None and steer is not None and steer.request.request_id == request.request_id
                    and (steer.write is None or not request.started)):
                # The preparation claim can already belong to the carrier even
                # though this input was cancelled before any native write.
                storage_owner = steer.execution.request.request_id
            original = execution if execution is not None and execution.request is request else None
            state, completion = await self._persist_completion(
                completion, storage_owner, reason=reason or completion.state, unsent_steer=unsent_steer,
                withdrawal=original.settlement.withdrawal if original is not None else None,
            )
            if request.operation == "message":
                if original is not None:
                    self._observe_request(original)
                elif queued is not None and queued in session._pending_queue:
                    self._observe_queued(queued, "not_executed" if state == "withdrawn" else "unconfirmed")
            if state == "withdrawn" and request.source == "schedule":
                self._confirm_schedule_withdrawal(request.request_id)
            if (execution is not None and state in {"done", "withdrawn"}
                    and execution.inline_dispatch_states.get(request.request_id) in {"pending", "unknown"}):
                execution.note_inline_dispatch(request.request_id, "accepted" if state == "done" else "rejected")
                completion = self.completion(request, settlement=settlement, actual_request_id=actual_request_id,
                    notification_state="delivered" if published else "failed", execution=execution)
        if queued is not None:
            # Publish each durable removal before notifying its receipt or
            # awaiting another removal in the same command.
            self._forget_queued(queued)
        if persist or queued is not None:
            self.changed()
        self._finish_observation(request.request_id, execution)
        manager._finish_receipt(session, completion)

    def _forget_queued(self, queued: PendingInput) -> None:
        session = self.owner.session
        if queued in session._pending_queue:
            session._pending_queue.remove(queued)
        elif queued in session._steer_queue:
            session._steer_queue.remove(queued)
        app_mgr = self.owner.manager._application_manager
        if app_mgr is not None:
            app_mgr.cancel_write_waiter_for_session(
                session.id, request_id=queued.request_id, session=session,
            )

    def _offer_observation_publication(self, pending: IdlePublication) -> bool:
        if (self.owner.publisher.offer(pending.frame, pending.audience, marker=pending.original) is None
                and pending.frame.get("type") != "hidden_record"):
            return False
        if pending.observation_bytes is not None:
            self.owner.release_observation(pending.original, pending.observation_bytes)
        if pending.reply is not None and not pending.reply.done():
            pending.reply.set_result(True)
        return True

    def _queue_publication(self, execution: Execution, frame: dict[str, Any], *, stream_bytes: int | None = None,
                           backend: HarnessRun | None = None) -> None:
        origin = PublicationOrigin(execution, backend or execution.diagnostic.backend or execution.diagnostic)
        self._publications.append(ExecutionPublication(origin, frame, stream_bytes))
        execution.pending_publications += 1

    def _queue_publications(self, execution: Execution, frames: Iterable[dict[str, Any]]) -> None:
        for frame in frames:
            self._queue_publication(execution, frame)

    def _defer_stream_publications(self, execution: Execution, frames: list[dict[str, Any]]) -> None:
        def full(size: int) -> bool:
            return (execution.stream_publications >= _MAX_DEFERRED_STREAM_FRAMES or
                    execution.stream_publications > 0 and execution.stream_publication_bytes + size > _MAX_DEFERRED_STREAM_BYTES)

        for frame in frames:
            if execution.stream_publication_lost:
                return
            size = publication_bytes(frame)
            if full(size):
                # A committed hidden position can be recovered from history.
                # It must not cost the visible stream its delivery receipt.
                if frame["type"] == "hidden_record":
                    continue
                for pending in tuple(self._publications):
                    if (isinstance(pending, ExecutionPublication) and pending.origin.execution is execution
                            and pending.stream_bytes is not None and pending.frame["type"] == "hidden_record"):
                        self._publications.remove(pending)
                        pending.release()
                        if not full(size):
                            break
            if full(size):
                # Recording has already committed. Give the original receipt
                # the existing failed-notification outcome, keeping its saved reply.
                execution.stream_publication_lost = execution.publication_failed = True
                return
            self._queue_publication(execution, frame, stream_bytes=size)
            execution.stream_publications += 1
            execution.stream_publication_bytes += size

    def _offer_notice(self, attribute: Literal["context_notice", "status_notice", "dispatch_notice"]) -> bool:
        event = getattr(self, attribute)
        if event is None:
            return True
        if self.owner.publisher.offer(event, self.owner.session.user_id) is None:
            return False
        setattr(self, attribute, None)
        return True

    def _offer_publications(self) -> bool:
        if self.owner.questions.has_waiting_notifications:
            return False
        while self._publications:
            pending = self._publications[0]
            if isinstance(pending, IdlePublication):
                if not self._offer_observation_publication(pending):
                    return False
                self._publications.popleft()
                continue
            execution, event = pending.origin.execution, pending.frame
            if event.get("terminal"):
                prefix = (*execution.settlement.question_prefix,
                          *self.owner.questions.capture_prefix(execution.request.request_id))
                if any(not notice.completed for notice in prefix):
                    return False
                execution.publication_failed |= any(
                    notice.publication is not None and notice.publication.error is not None for notice in prefix
                )
                outcome = execution.settlement.outcome
                # Publish the committed invalidation before reporting the compact terminal.
                if (not execution.publication_failed and outcome is not None and outcome.compact is not None
                        and outcome.compact.effect == "unknown" and not self._offer_notice("context_notice")):
                    return False
            if not (event.get("terminal") and execution.publication_failed):
                publication = self.owner.publisher.offer(event, self.owner.session.user_id, marker=pending.origin)
                if publication is None:
                    # A saturated position budget must not stall later notifications.
                    if event.get("type") != "hidden_record":
                        return False
                else:
                    execution.prefix.append(publication)
                    if event.get("terminal") or event.get("type") == "recording_failed":
                        execution.terminal = publication
            self._publications.popleft()
            pending.release()
        return True

    def _flush(self) -> bool:
        session = self.owner.session
        decision = self.input_decision()
        snapshot = session._dispatch_projection
        if snapshot is not None and (
            (snapshot["input_action"], snapshot.get("input_reason")) != decision or not self.stop_current()
        ):
            observation_only = self.dispatch_notice is None
            self.changed()
            if observation_only:
                assert self.dispatch_notice is not None
                self.dispatch_notice["_dispatch_observation"] = True
            snapshot = session._dispatch_projection
        if snapshot is not None and (self.status_notice is not None or self._published_input_decision != decision):
            if self.status_notice is None:
                self.notify_status(session.status)
                assert self.status_notice is not None
                self.status_notice["_dispatch_observation"] = True
            assert self.status_notice is not None
            # Use the confirmed projection, including any loss detected while publishing it.
            action, reason = snapshot["input_action"], snapshot.get("input_reason")
            self.status_notice.update(input_action=action, can_steer=action == "steer",
                                      generation=snapshot["generation"], revision=snapshot["revision"])
            if reason is not None:
                self.status_notice["input_reason"] = reason
            else:
                self.status_notice.pop("input_reason", None)
            self._published_input_decision = action, reason
        if not self._offer_publications():
            return False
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
        self._flush()

    def _closing_history(self, execution: Execution) -> bool:
        return self.owner.manager._admission_closed or execution.settlement.interruption_cause == "shutdown"

    async def _require_fork_history(self) -> None:
        if failure := await self._reconcile_input_history(fork=True):
            raise ForkError(failure.message,
                            reason="storage_busy" if failure.busy else "input_history_unconfirmed",
                            status_code=503 if failure.busy else 409)

    async def _reconcile_input_history(self, *, stopping: bool = False, fork: bool = False) -> _InputHistoryFailure | None:
        session = self.owner.session
        original = session._pending_input_history
        if original is None and not (fork and session.fork_needs_replay):
            return None
        manager = self.owner.manager
        database = manager.input_database()
        # One transient refusal must not decide a stopped timeout. Later
        # consumers can surface contention immediately and retain the original.
        while True:
            try:
                result = await database.session_input_history(
                    session.id, original.request_id if original else None, check_replay=original is None, stopped=original)
                break
            except ValueError as error:
                return _InputHistoryFailure(str(error), busy=False)
            except (DatabaseBusy, DatabaseAdmissionExpired):
                database.health.require_healthy()
                if not stopping or manager._admission_closed:
                    return _InputHistoryFailure(_INPUT_HISTORY_BUSY_MESSAGE, busy=True)
                stopping = False
        if manager.sessions.get(session.id) is not session or session._pending_input_history is not original:
            return _InputHistoryFailure("The original session changed while checking input history.", busy=False)
        session.claude_session_id, session.fork_needs_replay, session.fork_metadata, session.rewind_binding = result
        session._pending_input_history = None
        return None

    def _defer_input_history(self, execution: Execution) -> None:
        self.owner.manager.input_database()
        if self._closing_history(execution):
            execution.input_history_dirty = False
            return
        # The same execution owns either one read or its wakeup. Coalesce
        # input notifications during the delay without blocking commands.
        execution.input_history_dirty = True
        execution.input_history = self.task(asyncio.sleep(.05), f"input-history-delay-{execution.request.request_id}")

    def _refresh_input_history(self, execution: Execution) -> None:
        session, database = self.owner.session, self.owner.manager.db
        if execution.input_changed.is_set():
            execution.input_changed.clear()
            execution.apply_inline_proofs()
            execution.input_history_dirty = True
            if execution.installed_replay is not None:
                native_id, metadata = execution.installed_replay
                if session.fork_needs_replay and session.claude_session_id in (None, native_id):
                    session.claude_session_id, session.fork_metadata = native_id, metadata
                    session.fork_needs_replay, session.rewind_binding = False, None
            # Saved-input observers follow the committed evidence. The history
            # read refreshes the Owner's projection independently.
            self.changed()
        history = execution.input_history
        # Join a pre-Stop projection without publishing it. The retired
        # writer's receipt or the bounded read below owns the final binding.
        stopping = execution.interrupted and not self._closing_history(execution)
        if history is not None:
            if not history.done():
                return
            execution.input_history = None
            try:
                result = history.result()
            except DatabaseBusy:
                if stopping:
                    self.owner.manager.input_database()
                else:
                    self._defer_input_history(execution)
                return
            if result is not None and not stopping and not execution.input_history_dirty:
                session.claude_session_id, session.fork_needs_replay, session.fork_metadata, session.rewind_binding = result
        if execution.input_history_dirty and not stopping:
            execution.input_history_dirty = False
            if database is not None:
                request_id = execution.request.request_id
                execution.input_history = self.task(database.session_input_history(session.id, request_id, check_replay=False),
                                                    f"input-history-{request_id}")

    async def advance(self) -> None:
        """Consume a bounded amount of ready evidence before the next command."""
        if self.owner.stop_waiting:
            return
        session, manager = self.owner.session, self.owner.manager
        self._clear_replaced_ticket_batch()
        execution = self.current
        if execution is not None:
            self._refresh_input_history(execution)
        publication_prefix_ready = self._offer_publications()
        for key, resource in tuple(session._run.retirements.items()):
            task = resource.task
            proven = task.done() and not task.cancelled() and task.exception() is None
            matching = execution if execution is not None and execution.attempt is not None and (
                execution.attempt.backend is resource.backend) else None
            if (proven and resource.legacy_cards_reason is not None
                    and (matching is None or matching.stream_ended or not resource.backend.captures_retirement_output)
                    and not self.owner.has_queued_observations(resource.backend)):
                frames = manager._interrupt_legacy_subagents(session, resource.legacy_cards_reason,
                                                             host=resource.backend.run_lease_id)
                if matching is not None:
                    self._queue_publications(matching, frames)
                else:
                    resource.notifications.extend(frames)
                resource.legacy_cards_reason = None
            # Real output already handed off by the original reader precedes
            # synthetic native endings captured when that backend retires.
            while publication_prefix_ready and resource.notifications:
                publication = self.owner.publisher.offer(resource.notifications[0], resource.audience, marker=resource)
                if publication is None:
                    break
                resource.notifications.popleft()
            if task.done():
                # Idle resources have the same original owner as an active
                # attempt. Preserve a failed reference and let Manager's
                # cleanup confirm it or enter the existing fatal boundary.
                if not proven:
                    if matching is None:
                        task.result()
                    # The active original attempt still selects its failed
                    # terminal at the existing retirement decision below.
                elif not resource.notifications and resource.legacy_cards_reason is None:
                    session._run.retirements.pop(key)
                    if resource.backend is self._stopping_host:
                        self._stopping_host = None
                        self.changed()
                    self.owner.wake()
                    if not self.busy:
                        manager._wake_turn_waiters(session)
        if self._idle_action is not None and self._idle_action.done():
            self._idle_action.result()
            self._idle_action = None
        archive = self._auto_archive_operation
        if archive is not None and archive.operation.done():
            # After removal and projection, only the originating caller and
            # Manager's owned task observe publication failures.
            if not archive.projected:
                archive.operation.result()
            self._auto_archive_operation = None
        execution = self.current
        if execution is not None and self.steer is not None and execution.phase in {"retire", "terminal"}:
            await self._steering(execution)
        if self.owner.stop_waiting:
            return
        publication_ready = self._flush()
        if execution is None:
            if not publication_ready:
                return
            eligible = manager._eligible_request(session)
            if (eligible is None or manager._admission_closed or manager.session_deleting(session.id)
                    or session._forking or session._archive_reservation is not None or session._run.retirements
                    or self._idle_action is not None):
                if (manager._application_manager is not None
                        and (eligible is None or manager._admission_closed or manager.session_deleting(session.id)
                             or session._forking or session._archive_reservation is not None)):
                    manager._application_manager.cancel_write_waiter_for_session(session.id, session=session)
                return
            pending = session._pending_queue[eligible]
            if self.owner.input_claim_blocked(pending):
                if manager._application_manager is not None:
                    manager._application_manager.cancel_write_waiter_for_session(session.id, session=session)
                return
            if pending.source == "handoff" and session._run.backend is not None:
                self.retire(session._run.backend, "ticket_handoff")
                return
            request = await load_pending_input(manager, session.id, pending)
            if self.owner.input_claim_blocked(pending):
                return
            if request.source == "handoff" and isinstance(request, QueuedPrompt):
                from .handoff import continuation_context

                context = await continuation_context(manager, session, request.request_id)
                if self.owner.input_claim_blocked(pending):
                    return
                if context is None:
                    await self.complete(pending, reason="handoff_parent_unconfirmed")
                    return
                request.knowledge_context = context
                request.trusted_request = context.trusted_request
                request.wiki_mode = context.mode
            # Retain the projection while loading. An awaited database read
            # must not make admitted work disappear or leave a stale quota
            # decision in force before this Owner reserves its active slot.
            app_mgr = manager._application_manager
            writable_app_id = (
                await app_mgr.resolve_writable_app_id(session)
                if app_mgr is not None and request.operation == "message"
                else None
            )
            if (self.owner.input_claim_blocked(pending)
                    or manager._admission_closed
                    or manager.session_deleting(session.id)
                    or manager._eligible_request(session) != eligible
                    or session._pending_queue[eligible] is not pending
                    or session._forking
                    or session._archive_reservation is not None
                    or session._run.retirements
                    or self._idle_action is not None):
                if app_mgr is not None and writable_app_id is not None:
                    app_mgr.cancel_write_waiter_for_session(
                        session.id, request_id=request.request_id, session=session,
                    )
                return
            try:
                manager._check_turn_quota(session)
            except QuotaExceeded:
                if app_mgr is not None and writable_app_id is not None:
                    app_mgr.cancel_write_waiter_for_session(session.id, session=session)
                return
            app_write_holder = None
            if app_mgr is not None and writable_app_id is not None:
                app_write_holder = app_mgr.try_claim_write_turn(
                    writable_app_id, session, request.request_id, request.work_id,
                )
                if app_write_holder is None:
                    return
            session._pending_queue.pop(eligible)
            settlement = _Settlement(request_id=request.request_id, work_id=request.work_id)
            execution = Execution(request, settlement, asyncio.get_running_loop().create_future(),
                                  asyncio.get_running_loop().create_future(),
                                  app_write_holder=app_write_holder)
            self.current = execution
            session._run.request, session._run.settlement = request, settlement
            state = manager._dispatch_event(session)
            self._queue_publications(execution, [state, {
                "type": "dequeued", "session_id": session.id, "request_id": request.request_id,
                "queue_length": len(session._pending_queue), "dispatch_state": state["dispatch_state"],
            }])
            self.owner.wake()
            return
        if execution.phase == "finishing":
            assert execution.app_write_release is not None
            if execution.app_write_release.done():
                await self._finish(execution)
            return
        await self._deadline(execution)
        if self.owner.stop_waiting:
            return
        if execution.interrupted or (execution.settlement.outcome is not None and execution.phase != "terminal"):
            if (execution.attempt is not None and execution.attempt.backend.captures_retirement_output
                    and not execution.stream_ended):
                await self._consume_runtime(execution)
            if self.steer is not None:
                await self._steering(execution)
            await self._finish_selected(execution)
            return
        if not publication_ready:
            attempt = execution.attempt
            reusable = attempt is not None and attempt.backend.reusable
            if execution.phase in {"start", "stream"}:
                collect_cutoff = (attempt is not None and attempt.backend.captures_retirement_output
                                  and attempt.backend.closes_observations_without_exit_proof
                                  and attempt.backend.retirement_state == "failed")
                await self._consume_runtime(execution, consume_events=reusable or collect_cutoff)
                await self._steering(execution)
                return
            if execution.phase != "terminal" and not (reusable and execution.phase == "retire"):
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
                self._queue_publication(execution, manager._tag_persisted({
                    "type": "delivery_notice", "session_id": session.id,
                    "content": notice.content, "request_id": original.request_id,
                }, seq, notice))
                execution.completion_reason = "expired"
                execution.phase = "terminal"
                self.owner.wake()
                return
            configured = capture_configuration(session)
            request = replace(execution.request)
            if configured.user_id:
                execution.usage_owner = UsageOwner(configured.user_id, configured.agent_id, configured.backend,
                                                   configured.id, request.request_id)
            execution.settlement.started_at = time.monotonic()
            execution.settlement.request_backend = configured.backend
            execution.settlement.overall_limit = settings.effective_turn_max_seconds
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
            if self.owner.stop_waiting or await self._overall_expired(execution):
                return
            if session._pending_input_history is not None:
                if failure := await self._reconcile_input_history():
                    failure_code = "storage_busy" if failure.busy else "replay_installation_unknown"
                    await self._failed(execution, HarnessPreparationError(failure.message, error_code=failure_code), failure_code)
                    return
                configured = capture_configuration(session)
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
                if execution.agent_during_prepare is not None:
                    self.check_agent_configuration(execution.agent_during_prepare)
                    execution.agent_during_prepare = None
                await self._prepare_attempt(execution, result)
            else:
                prepared = execution.prepared
                assert prepared is not None
                if result.risk is not None or result.read_budget_exceeded:
                    reason = {
                        None: "The history audit did not finish within its read budget.",
                        "input_unconfirmed": "An earlier input may have been sent to this native history and its delivery is unconfirmed.",
                        "retirement_unconfirmed": "The end of an earlier execution in this native history could not be verified.",
                        "effects_unconfirmed": "Earlier tools or child work in this native history may have unresolved effects.",
                    }[result.risk]
                    resume_notice = (
                        f"Octopus HTTP MCP tools are restricted for this resumed conversation. {reason} "
                        "Native file and terminal tools follow their own permissions. "
                        "You can prepare a reviewed handoff in the same working directory."
                    )
                    prepared.backend.restrict_mcp_input(resume_notice)
                    self._queue_publication(execution, await self.owner.manager._recovery_frame(
                        session, phase="diagnostic", code="resume_tools_restricted", message=resume_notice, resume=result,
                    ))
                await self._begin_attempt(execution, prepared, prepared.backend, reused=False, resume_id=result.history_id)
            return
        if execution.phase in {"start", "stream"}:
            await self._consume_runtime(execution)
            await self._steering(execution)
            return
        if execution.phase == "retire":
            if self._retirement_pending(execution):
                return
            if execution.operation is not None and not execution.operation.done():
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
            execution.diagnostic = PreparationDiagnostic(execution.prepared.credential)
            execution.operation = self.task(self._prepare_retry(configured, execution.prepared, execution.turn.current_prompt,
                                                                execution.diagnostic),
                                            f"request-retry-{execution.request.request_id}")
            execution.phase = "prepare"
            return
        if execution.phase == "terminal":
            if not self._confirm_retired(execution) or execution.pending_publications:
                return
            if execution.completion_reason is not None and not execution.prefix:
                await self._finish(execution)
                return
            if execution.publication_failed and not execution.prefix:
                await self._finish(execution)
                return
            if execution.terminal is not None and (execution.terminal.delivered or execution.terminal.error is not None):
                await self._finish(execution)

    async def _prepare_input(self, configured: Session, request: SessionRequest, execution: Execution) -> _PreparedInput | None:
        manager = self.owner.manager
        if not await claim_input(manager, configured.id, request.request_id):
            return None
        if execution.app_write_holder is not None and manager._application_manager is not None:
            try:
                await manager._application_manager.prepare_write_lease(execution.app_write_holder)
            except Exception as error:
                raise HarnessPreparationError(
                    f"Could not pause application backend before writing: {error}",
                    error_code="backend_pause_failed",
                ) from error
        if request.source == "human" and request.operation == "message":
            # Publish the claim observation before attachment or Git work.
            execution.human_message_claimed = True
            self.owner.wake()
        working_dir = configured.working_dir
        build_directory = request.build_directory if isinstance(request, QueuedPrompt) else None
        bind_worktree = (get_harness(configured.backend).profile.binds_working_directory
                         or isinstance(request, QueuedPrompt) and request.git_anchor is not None)
        if configured.user_id is not None and (bind_worktree or build_directory is not None):
            roots = await self._request_directory_roots(configured)
            try:
                if build_directory is not None:
                    build_directory.require_current(working_dir)
                with open_session_working_directory(
                    working_dir, paths_for(configured.user_id).workspace, roots,
                    expected=build_directory.identity if build_directory else None,
                ) as fd:
                    worktree = worktree_for(working_dir) if bind_worktree else None
                    if worktree is not None:
                        worktree.require_open_directory(fd)
                    require_rewind_worktree(working_dir, configured.rewind_binding, worktree=worktree)
                    execution.directory = _RequestDirectory(os.dup(fd), working_dir, worktree, build_directory)
            except (BuildRefused, WorkingDirectoryUnavailable, WorktreeChanged, OSError) as error:
                raise HarnessPreparationError("The authorized working directory changed or is unavailable",
                                              error_code="working_directory_changed") from error
        await validate_claimed_attachments(manager, configured.id, request.request_id)
        await require_retired_writers(manager, configured.id)
        directory = execution.directory
        if directory is None:
            try:
                require_rewind_worktree(working_dir, configured.rewind_binding)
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
        anchor = request.git_anchor
        if anchor is None:
            head, clean, ignored = await self._capture_input_git_anchor(configured, execution)
        else:
            if (directory is None or directory.worktree is None
                    or not anchor.matches(directory.identity, directory.worktree)):
                raise HarnessPreparationError("The original input's authorized Git directory changed",
                                              error_code="working_directory_changed")
            directory.resolve(configured, await self._request_directory_roots(configured))
            head, clean, ignored = anchor.head, anchor.clean, anchor.ignored_baseline
        from ..wiki.registry import registry
        from ..wiki.tasks import tasks

        assert request.knowledge_context is not None
        policy = await registry.run_sync(tasks.entry_policy, configured, request.knowledge_context.mode,
                                         request_id=request.request_id)
        return _PreparedInput(
            tuple(AttachmentMetadata(id=item.id, filename=item.filename, size=item.size, mime_type=item.mime_type) for item in files),
            tuple(str(item.path) for item in files), head, clean, ignored, wiki_policy=policy,
        )

    async def _request_directory_roots(self, configured: Session, credential_id: str | None = None) -> list[str]:
        assert configured.user_id is not None
        user = await self.owner.manager.input_database().get_viewer_run_user(
            configured.user_id, credential_id, configured.backend, token_hash=None, credential_use=None,
        )
        if user is None:
            raise _AccountUnavailable("Account is unavailable")
        return decode_extra_roots(user["extra_roots"])

    async def _capture_input_git_anchor(
        self, configured: Session, execution: Execution,
    ) -> tuple[str | None, bool | None, str | None]:
        db = self.owner.manager.db
        project = execution.directory
        if project is None:
            return await fork_helpers.capture_git_anchor(
                configured.working_dir, db=db, session_id=configured.id, rewind_binding=configured.rewind_binding,
            )
        # An ordinary build pins the project for execution. Bind its Git
        # repository only during anchor capture, which can be unavailable.
        try:
            anchor = await self._capture_bound_git_anchor(configured, execution, project)
        except WorktreeChanged as error:
            if project.worktree is None and not execution.interrupted:
                project.resolve(configured, await self._request_directory_roots(configured))
                return None, None, None
            raise HarnessPreparationError(str(error), error_code="working_directory_changed") from error
        return anchor.head, anchor.clean, anchor.ignored_baseline

    async def _capture_bound_git_anchor(
        self, configured: Session, execution: Execution, project: _RequestDirectory,
    ) -> QueuedGitAnchor:
        """Keep repository identity and all Rewind evidence under one reservation."""
        reserved = project.worktree or worktree_for(project.original)
        directory = replace(project, worktree=reserved)
        authorized_path: str | None = None
        account_unavailable = False

        async def authorize_worktree(stopping: asyncio.Event | None) -> Worktree:
            nonlocal authorized_path, account_unavailable
            account_unavailable = False
            try:
                roots = await self._request_directory_roots(configured)
                # The request may be stopped while preparation still runs,
                # or may release the borrowed fd while Git is retiring.
                if execution.interrupted or (stopping is not None and stopping.is_set()):
                    raise WorktreeChanged("Git was stopped before launch")
                path, worktree = directory.git_worktree(configured, roots)
            except _AccountUnavailable as error:
                account_unavailable = True
                raise WorktreeChanged(str(error)) from error
            except HarnessPreparationError as error:
                raise WorktreeChanged(str(error)) from error
            if authorized_path is not None and path != authorized_path:
                raise WorktreeChanged("The working directory moved while capturing its Git anchor")
            authorized_path = path
            return worktree

        try:
            anchor = await fork_helpers.capture_git_anchor(
                configured.working_dir, db=self.owner.manager.db, session_id=configured.id,
                rewind_binding=configured.rewind_binding, authorize_worktree=authorize_worktree,
            )
            await authorize_worktree(None)
        except WorktreeChanged as error:
            if account_unavailable:
                raise _AccountUnavailable("Account is unavailable") from error
            raise
        assert reserved.identity is not None  # Verified against the open directory.
        return QueuedGitAnchor(directory.identity, reserved.identity, reserved.repository, *anchor)

    async def _input_ready(self, execution: Execution, prepared: _PreparedInput) -> None:
        from ..knowledge import render
        from ..wiki.tasks import command_prompt
        from .handoff import (
            FINISH_TICKET_INSTRUCTIONS,
            TICKET_BATCH_CANDIDATE_INSTRUCTIONS,
            TICKET_BATCH_RETURN_STATES,
            updated_batch_context,
        )

        session, manager, request = self.owner.session, self.owner.manager, execution.request
        if request.operation == "compact":
            self.notify_status(SessionStatus.running)
            execution.operation = self.task(self._prepare_run(capture_configuration(session), "", execution.diagnostic,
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
        assert prepared.wiki_policy is not None
        mode, worker = prepared.wiki_policy
        # A confirmed batch update during preparation can still restrict this turn.
        if knowledge.mode == "read":
            mode = "read"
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
        if self.owner.stop_waiting:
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
        execution.operation = self.task(self._prepare_run(configured, prompt, execution.diagnostic, request_id=request.request_id),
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
        if is_managed_terminal_return(request.source, request.delivery_id):
            message.tool_input["request_context"]["delivery_id"] = request.delivery_id
        seq: int | None
        if request.git_anchor is not None and request.git_anchor.recorded is not None:
            seq, message.created_at = request.git_anchor.recorded
        else:
            seq = await manager._persist_message(session, message, git_head=prepared.git_head,
                git_status_clean=prepared.git_clean, git_ignored_baseline=prepared.git_ignored_baseline)
        if request.source == "handoff":
            session.claude_session_id = None
            session.context_state = None
            self.context_changed()
        event: dict[str, Any] = {"type": "user_message", "session_id": session.id, "content": request.prompt, "tool_input": message.tool_input}
        if prepared.attachments:
            event["attachments"] = [item.model_dump() for item in prepared.attachments]
        self._queue_publication(execution, manager._tag_persisted(event, seq, message))

    async def _prepare_run(self, configured: Session, prompt: str, diagnostic: PreparationDiagnostic,
                           *, request_id: str, compact: bool = False) -> _PreparedRun:
        manager = self.owner.manager
        profile = get_harness(configured.backend).profile
        if not compact:
            database = manager.input_database()
            execution = self.current
            if (profile.handoff_opening == "submitted_input" and execution is not None
                    and execution.request.source == "handoff" and execution.request.request_id == request_id):
                await self._observe_previous_ticket_history(configured, execution)
            try:
                configured.claude_session_id, configured.fork_needs_replay, configured.fork_metadata, configured.rewind_binding = (
                    await database.session_input_history(configured.id, request_id))
            except (DatabaseBusy, DatabaseAdmissionExpired) as error:
                database.health.require_healthy()
                raise HarnessPreparationError(_INPUT_HISTORY_BUSY_MESSAGE, error_code="storage_busy") from error
            except ValueError as error:
                raise HarnessPreparationError(str(error), error_code="replay_installation_unknown") from error
            if not profile.binds_working_directory:
                try:
                    require_rewind_worktree(configured.working_dir, configured.rewind_binding)
                except WorktreeChanged as error:
                    raise HarnessPreparationError(str(error), error_code="fork_worktree_changed") from error
            if configured.fork_needs_replay:
                from .handoff import recheck_replay_scope

                cutoff = configured.fork_after_seq if configured.fork_after_seq is not None else -1
                copied = await database.load_messages(configured.id, max_seq=cutoff)
                replay = await recheck_replay_scope(database, [MessageContent(**row) for row in copied],
                                                    user_id=configured.user_id)
                prompt = fork_helpers.wrap_for_fork_replay(prompt, replay)
        from ..harness.assembly import available_builtins

        database = manager.input_database()
        generation = manager._dispatch_generation
        tools = ToolGrant(database, configured.agent_id, configured.user_id,
                          available_builtins(), self.owner.wake,
                          lambda: manager.db is database and manager._dispatch_generation == generation)
        configured, agent = await manager.capture_request_configuration(configured, tools=tools)
        harness = get_harness(configured.backend)
        try:
            credential = await manager._resolve_credential(configured, agent, harness)
        except CredentialBindingError as error:
            source = 'session override' if configured.credential_id else 'Agent default'
            message = f'{configured.backend}: credential_id from {source}. {error}'
            if isinstance(error, CredentialReconnectRequired):
                message += ' Go to Manage → Harness → Re-authorize.'
            raise ValueError(message) from error
        diagnostic.credential = credential
        if not harness.profile.validates_model_on_connection:
            effective = effective_settings(configured, agent)
            try:
                catalog = harness.model_settings(credential)
                validate_controls(catalog, effective["model"], effective["reasoning_effort"], effective["service_tier"],
                                  allow_unknown=True)
            except ModelControlError as error:
                raise ValueError(error.describe(
                    configured.backend, inherited=not bool(getattr(configured, error.field)),
                )) from error
        if configured.user_id is None:
            raise ValueError("The session has no file owner")
        backend = manager._make_run(configured, agent, tools.connectors)
        diagnostic.bind(backend)
        prompt = await self._prepare_backend_input(configured, backend, prompt, compact=compact)
        if not compact and backend.reusable and self.owner.session._run.backend is not None:
            await backend.prepare_reuse_candidate(configured.working_dir, credential)
        return _PreparedRun(configured, agent, credential, tools, backend, prompt,
                            context_binding(context_target(configured, agent), configured.context_state))

    async def _observe_previous_ticket_history(self, source: Session, execution: Execution) -> None:
        from .agy_history import verify_acp_history

        manager, session = self.owner.manager, self.owner.session
        db = manager.input_database()
        request_id = execution.request.request_id
        row = await db.get_submission_for_request(source.id, request_id)
        if row is None or not isinstance(root := row["payload"].get("previous_native_id"), str):
            return
        deadline = execution.settlement.overall_deadline

        def require_current() -> None:
            if (self.current is not execution or execution.phase != "prepare" or execution.interrupted or self.owner.stop_waiting
                    or execution.settlement.outcome is not None or deadline is not None and time.monotonic() >= deadline
                    or manager._admission_closed or session._admission_closed or manager.session_deleting(session.id)
                    or session.claude_session_id is not None or session.backend != source.backend
                    or session.working_dir != source.working_dir
                    or session.configuration_version != source.configuration_version):
                raise HarnessPreparationError("The original ticket history is no longer available for observation")

        unverified = await verify_acp_history(
            manager, self.owner, source, root, None, require_current=require_current,
            request_id=request_id, deadline=deadline,
        )
        if unverified is not None:
            await db.record_handoff_history_observation(source.id, request_id, root, unverified, require_current=require_current)

    async def _prepare_retry(self, captured: Session, prepared: _PreparedRun, prompt: str,
                             diagnostic: PreparationDiagnostic) -> _PreparedRun:
        backend = self.owner.manager._make_run(captured, prepared.agent, prepared.tools.connectors)
        diagnostic.bind(backend)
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
        if self.owner.stop_waiting or await self._overall_expired(execution):
            return
        session = self.owner.session
        backend, reused = prepared.backend, False
        held = session._run.backend
        if held is not None:
            if (execution.request.operation == "message" and backend.reusable and held.can_reuse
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

            profile = backend.profile
            execution.operation = self.task(database.read_resume_facts(
                session.id, proof=profile.resume_input_proof,
            ), f"request-resume-{execution.request.request_id}")
            execution.phase = "resume"
            return
        await self._begin_attempt(execution, prepared, backend, reused=reused)

    async def _begin_attempt(
        self, execution: Execution, prepared: _PreparedRun, backend: HarnessRun, *, reused: bool, resume_id: str | None = None,
    ) -> None:
        if self.owner.stop_waiting or await self._overall_expired(execution):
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
        clock = AttemptClock(IdlePolicy.capture(backend.profile), time.monotonic())
        attempt = _Attempt(backend, prepared.prompt, reused, clock, attempt_id=attempt_id or uuid.uuid4().hex)
        attempt.credential = backend.credential if reused else prepared.credential
        attempt.context_binding = prepared.context_binding
        native_history = session.claude_session_id if reused else resume_id
        if execution.request.operation == "compact" and native_history != execution.request.native_session_id:
            execution.attempt = attempt
            await self._failed(execution, ValueError("The original native history changed before compaction"), "native_history_changed")
            return

        await self.owner.questions.handle(BeginQuestionAttempt(attempt.attempt_id, clock))
        if self.owner.stop_waiting:
            await self.owner.questions.handle(EndQuestionAttempt(attempt.attempt_id, "interrupted", ()))
            return
        if await self._overall_expired(execution):
            await self.owner.questions.handle(EndQuestionAttempt(attempt.attempt_id, "hard_cap", ()))
            return
        if reused and not backend.can_reuse:
            self.retire(backend, "process_ended")
            await self.owner.questions.handle(EndQuestionAttempt(attempt.attempt_id, "attempt_ended", ()))
            return
        if not reused:
            session.claude_session_id = resume_id
        if execution.attempt is None and execution.request.operation == "message":
            session.fork_needs_replay = prepared.configured.fork_needs_replay
            session.fork_metadata = prepared.configured.fork_metadata
            session.rewind_binding = prepared.configured.rewind_binding
        # Any previous retirement was joined before preparing this attempt.
        execution.retirement = None
        execution.attempt = attempt
        execution.installed_replay = None
        execution.diagnostic.backend = backend
        backend.bind_tools(prepared.tools)
        # A session PATCH can commit during preparation or resume before there
        # is an attempt to revoke. Keep the captured launch, but close steering.
        if execution.request.operation == "message" and not prepared.matches_settings(session, prepared.agent):
            backend.invalidate_steering()
        backend.bind_turn_deadline(execution.settlement.overall_deadline)
        database = self.owner.manager.input_database()
        input_changed, wake = execution.input_changed, self.owner.wake
        inline_proofs = execution.committed_inline_proofs
        request_id, history_attempt_id = execution.request.request_id, attempt.attempt_id
        backend_name = backend.profile.backend
        return_input = CommitBatchReturn(request_id, history_attempt_id) if execution.deferred_return_input is not None else None

        async def record_input(evidence: NativeInputEvidence, *, only_if_reserved: bool = False,
                               history: AcpHistoryInstallation | None = None) -> None:
            if return_input is not None and evidence.kind == "start" and evidence.is_send_marker:
                await self.owner.call_runtime(return_input)
            await database.record_native_input(session.id, evidence.input_id, evidence,
                                               process_group=backend.process_group_id,
                                               execution_identity=(request_id, history_attempt_id),
                                               only_if_reserved=only_if_reserved, **({"history": history} if history else {}))
            if evidence.kind == "steer" and (evidence.state == "accepted" or evidence.state == "rejected"):
                inline_proofs.append((evidence.input_id, evidence.state))
            # Report a committed read-model change to the original Owner.
            # Coalescing notifications does not replace the saved evidence.
            input_changed.set()
            wake()

        backend.bind_input_recorder(record_input)
        handoff_source = execution.request.handoff_source if isinstance(execution.request, QueuedPrompt) else None
        configured = prepared.configured
        credential_id = effective_settings(configured, prepared.agent)["credential_id"]
        binds_execution = backend.profile.capture_execution_binding is not None

        async def guarded_write(write: Callable[[], None], *, private_launch: bool = False, steering: bool = False) -> None:
            from ..mcp_identity import work_is_open

            # Only the opening consumes a handoff. Execution authority covers every prompt.
            check_handoff = (handoff_source is not None and not execution.conversation_handoff_written
                             and not private_launch and not steering)
            steer = self.steer if steering else None
            if steering and (steer is None or steer.write is not asyncio.current_task()):
                raise SteerNotAccepted("The original steer no longer owns the writer")
            failure = None
            try:
                async with database.transaction(write=True) as tx:
                    try:
                        await database.require_run_authority_in(tx, session.user_id, credential_id, backend_name,
                            use=attempt.credential.use if attempt.credential else None)
                        if binds_execution or steering:
                            await require_application_writable(tx, session.id)
                        roots = []
                        if session.user_id is not None:
                            user = await tx.fetch_one("SELECT extra_roots FROM users WHERE id=?", (session.user_id,))
                            assert user is not None
                            roots = decode_extra_roots(user[0])
                    except ValueError as error:
                        if steer is not None:
                            backend.invalidate_steering("authority_revoked", "write")
                        if check_handoff:
                            raise ConversationHandoffAuthorityChanged() from error
                        message = ("The application no longer authorizes this input while deletion is in progress."
                                   if isinstance(error, ApplicationDeleting)
                                   else "The account or selected credential no longer authorizes this input.")
                        raise HarnessPreparationError.pre_send(
                            message, "configuration_changed",
                        ) from error
                    reviewed_directory = None
                    if check_handoff:
                        _, reviewed_directory = await check_opening_handoff(
                            tx, self.owner.manager, session, handoff_source, human_opening=True, executing_request=request_id,
                        )
                    if steer is not None:
                        tools = prepared.tools
                        selection = await tools.read(tx) if tools.can_steer and tools.db is database else None
                        if selection is None or selection != tools.original:
                            backend.invalidate_steering("authority_revoked" if selection is None else "tools_changed", "write")
                            raise SteerNotAccepted("The original tool selection changed")
                        if not await tx.fetch_one(
                            "SELECT 1 FROM client_submissions i JOIN sessions s ON s.id=i.session_id "
                            "WHERE s.id=? AND s.user_id IS ? AND s.agent_id IS ? AND s.backend=? "
                            "AND i.request_id=? AND i.execution_owner=? AND i.execution_generation=? "
                            "AND i.execution_state='running' AND i.delivery_state='unknown'",
                            (session.id, session.user_id, session.agent_id, backend_name,
                             steer.request.request_id, request_id, generation),
                        ):
                            raise SteerNotAccepted("The original steer no longer owns its send intent")
                    try:
                        directory = execution.directory
                        if directory is not None or check_handoff or steering:
                            working_dir = directory.resolve(session, roots) if directory is not None else confine(
                                session.working_dir, user_id=session.user_id, extra_roots=roots,
                            )
                            physical = backend.require_working_directory(working_dir)
                            if reviewed_directory is not None and not os.path.samestat(physical, reviewed_directory):
                                raise ConversationHandoffAuthorityChanged()
                            if steer is not None:
                                anchor = steer.prepared.result()[1].anchor
                                # resolve() verified a carrier's bound worktree.
                                # Other carriers only pinned the project directory.
                                tree = directory.worktree if directory is not None else None
                                if anchor is None or not anchor.matches(
                                    (physical.st_dev, physical.st_ino), tree or worktree_for(working_dir),
                                ):
                                    raise HarnessPreparationError("The original input directory changed")
                    except (HarnessPreparationError, WorkspaceError, WorktreeChanged) as error:
                        if check_handoff:
                            raise ConversationHandoffAuthorityChanged() from error
                        raise HarnessPreparationError.pre_send(
                            "The authorized working directory changed or is unavailable.", "working_directory_changed",
                        ) from error
                    # The transaction defers cancellation while waiting for SQLite.
                    # Honor it before the write, even if the Run is still live.
                    if tx.cancelled is not None:
                        raise tx.cancelled
                    if steer is not None and (
                        self.current is not execution or self.steer is not steer or steer.execution is not execution
                        or execution.attempt is not attempt or steer.backend is not backend
                        or session._run.backend is not backend or self.owner.manager.db is not database
                        or execution.interrupted or self.owner.stop_waiting or not session._steer_open
                        or not work_is_open(steer.request.work_id) or not backend.tools_current
                        or self._predecessor_reason(order=steer.request.order) is not None
                        or (steer.request.return_attempt_id is not None and (
                            session._dispatch_paused or steer.request.work_id != execution.request.work_id
                            or session._run.knowledge_context is not steer.previous
                            or backend.managed_return_target != steer.target
                        ))
                        or steer.write is None or steer.write.cancelling()
                    ):
                        raise SteerNotAccepted("The original steer admission closed")
                    try:
                        write()
                    except Exception as error:
                        # Transport errors must not be classified as SQLite failures.
                        failure = error
                    finally:
                        if check_handoff:
                            execution.conversation_handoff_written = backend.input_may_have_run
            except asyncio.CancelledError as cancelled:
                # SQLite can finish under cancellation after stdin.write failed.
                # Preserve the transport cause for the Run's redacted diagnostic.
                if failure is not None:
                    raise cancelled from failure
                raise
            except ValueError as error:
                code = getattr(error, "code", None)
                if code not in HANDOFF_REFUSALS:
                    raise
                raise HarnessPreparationError(str(error), error_code=code) from error
            if failure is not None:
                raise failure

        backend.bind_business_write(guarded_write if handoff_source is not None or binds_execution else None)
        backend.bind_steering_write(partial(guarded_write, steering=True))
        if binds_execution:
            backend.bind_private_launch(partial(guarded_write, private_launch=True))
        generation = self.owner.manager._dispatch_generation
        record_history_effect = session.fork_needs_replay or (
            backend.profile.handoff_opening == "installed_history"
            and (execution.request.source == "handoff" or handoff_source is not None))

        observes_history = backend.requires_live_history_commit and (record_history_effect or execution.request.source == "handoff")

        def live_history_guard(root: str | None, *, launching: bool = False) -> ConfigurationGuard:
            from .agy_history import history_guard

            async def require_owner(tx: Transaction) -> None:
                await database.require_run_authority_in(tx, session.user_id, credential_id, backend_name,
                    use=attempt.credential.use if attempt.credential else None)
                if not await tx.fetch_one(
                    "SELECT 1 FROM client_submissions i JOIN sessions s ON s.id=i.session_id "
                    "WHERE s.id=? AND s.claude_session_id IS ? AND i.request_id=? AND i.execution_owner=i.request_id "
                    "AND i.execution_generation=? AND i.execution_state='running'",
                    (session.id, root, request_id, generation),
                ):
                    raise ValueError("History verification lost its original execution")

            def require_directory(roots: list[str]) -> None:
                directory = execution.directory
                if directory is None:
                    raise ValueError("History verification lost its original directory")
                path = directory.resolve(configured, roots)
                if not launching:
                    backend.require_working_directory(path)

            def require_current() -> None:
                if (self.current is not execution or execution.attempt is not attempt or execution.interrupted
                        or self.owner.failed or self.owner.stop_waiting or session._run.backend is not backend
                        or execution.settlement.outcome is not None):
                    raise ValueError("History verification lost its original attempt")
                if not launching:
                    backend.require_live_input_history_commit()

            return history_guard(self.owner.manager, configured, root, deadline=backend.history_deadline, require_current=require_current,
                                 require_directory=require_directory, require_owner=require_owner)

        if observes_history:
            async def write_history(root: str | None, write: Callable[[], None]) -> None:
                from .agy_history import write_history_control

                await write_history_control(self.owner.manager, live_history_guard(root), write)

            backend.bind_history_write(write_history)

        async def record_history(native_id: str | None, may_have_run: bool) -> None:
            if return_input is not None and native_id is None and may_have_run:
                await self.owner.call_runtime(return_input)
            if not record_history_effect:
                return
            if native_id is not None and backend.requires_live_history_commit:
                opening, members = backend.installed_acp_history
                installed = await database.record_input_history(session.id, request_id, history_attempt_id,
                    generation, backend_name, native_id, may_have_run,
                    require_live=live_history_guard(native_id), members=members, replay_opening=opening)
            else:
                installed = await database.record_input_history(session.id, request_id, history_attempt_id,
                    generation, backend_name, native_id, may_have_run)
            if installed is not None and execution.attempt is attempt:
                execution.installed_replay = installed
            input_changed.set()
            wake()

        backend.bind_input_history_recorder(
            record_history if record_history_effect or (return_input is not None and backend.profile.native_input_transport is None)
            else None)
        if backend.profile.handoff_opening == "submitted_input" and execution.request.source == "handoff":
            async def record_handoff_group(root: str, members: dict[str, AcpHistoryInstallation]) -> None:
                await database.record_live_handoff_input_group(session.id, request_id, history_attempt_id, root,
                                                               generation, members, require_live=live_history_guard(root))

            backend.bind_handoff_input_group(record_handoff_group)
        backend.bind_questions(self.owner.wake)
        backend.bind_steering_wake(self.owner.wake)
        backend.bind_completion_owner()
        observation = session._request_observations.get(execution.request.request_id)
        if observation is not None:
            observation._attempts.append(AttemptResource(execution.request.request_id, attempt.attempt_id,
                execution.request.work_id, backend.run_lease_id, backend.retirement_observation))
        execution.settlement.attempt_id = attempt.attempt_id
        session._run.backend, session._run.held_since = backend, None
        session._run.held_settlement = None
        owner = execution.usage_owner
        usage = UsageBinding(**vars(owner), attempt_id=attempt.attempt_id) if owner else None
        backend.bind_tool_context(execution.request.request_id, attempt.attempt_id, usage=usage)
        if backend.profile.validates_model_on_connection:
            manager = self.owner.manager
            captured = prepared.configured
            expected = settings_with_sources(captured, prepared.agent)

            @asynccontextmanager
            async def configuration_write():
                async with manager.configuration_lock:
                    current_agent = await manager._load_agent(session)
                    if (session.backend != captured.backend or session.defaults_source != captured.defaults_source
                            or settings_with_sources(session, current_agent) != expected):
                        raise HarnessPreparationError.pre_send(
                            f"{backend.profile.display_name or backend_name} conversation or Agent defaults changed "
                            "before sending the prompt. Review session /model settings.",
                            "configuration_changed",
                        )
                    yield

            backend.bind_configuration_write(configuration_write)
        if (directory := execution.directory) is not None:
            async def authorize_directory() -> str:
                try:
                    path = directory.resolve(session, await self._request_directory_roots(configured, credential_id))
                    if observes_history and backend.process_group_id is None:
                        launch = live_history_guard(native_history, launching=True)
                        async with database.configuration_write(launch):
                            pass
                        launch.check()
                    return path
                except HarnessPreparationError as error:
                    if not binds_execution:
                        raise
                    raise HarnessPreparationError.pre_send(
                        str(error), error.error_code or "configuration_changed",
                    ) from error

            backend.bind_working_directory(directory.fd, authorize_directory)
        backend.set_idle_handler(partial(
            self.owner.manager._handle_idle_event, session.id, backend=backend,
            request_id=execution.request.request_id, attempt_id=attempt.attempt_id,
            run_lease_id=backend.run_lease_id, work_id=execution.request.work_id,
        ))
        request_id, attempt_id, work_id = execution.request.request_id, attempt.attempt_id, execution.request.work_id

        def observation_writer(
            request_id: str | None, attempt_id: str | None, work_id: str | None,
        ) -> Callable[[HarnessEvent], None]:
            reported_truncation = False

            def offer_observation(event: HarnessEvent) -> None:
                nonlocal reported_truncation
                captured = IdleEvent(backend, event, request_id, attempt_id, backend.run_lease_id, work_id, captured=True)
                if self.owner.offer_observation(captured) or reported_truncation:
                    return
                reported_truncation = True
                source = RuntimeMetadata(request_id=request_id, attempt_id=attempt_id).model_dump() if (
                    request_id is not None and attempt_id is not None) else None
                notice = replace(captured, event=HarnessEvent(type="delivery_notice",
                    content="Some late native observations were omitted because the session observation queue was full.",
                    tool_input={"reason": "native_observations_truncated"}, runtime_metadata=source))
                if not self.owner.offer_observation(notice):
                    logger.warning("Could not retain the late native observation gap session=%s request=%s attempt=%s",
                                   session.id, request_id, attempt_id)

            return offer_observation

        backend.set_observation_handler(observation_writer(request_id, attempt_id, work_id),
                                        connection_handler=observation_writer(None, None, None))

        settlement = execution.settlement
        initial_calls = backend.unconfirmed_calls
        settlement.activity = (AttemptActivity(
            attempt_id=attempt_id, idle_limit_seconds=clock.policy.hard, warning_seconds=clock.policy.soft,
            idle_policy_source=clock.policy.source, overall_limit_seconds=settlement.overall_limit,
            coverage="root", unconfirmed_calls=initial_calls,
        ) if initial_calls is not None else None)

        def observe_activity(timestamp: float | None) -> None:
            at = time.monotonic() if timestamp is None else timestamp
            scope = backend.activity_scope
            if (execution.attempt is not attempt or settlement.outcome is not None or clock.timeout is not None
                    or settlement.overall_expired_at(at) or not clock.advance(at, scope)):
                return
            previous = settlement.activity
            if previous is not None and scope in ("root", "child"):
                children = scope == "child" or previous.coverage == "root_and_child"
                calls = None if children else backend.unconfirmed_calls
                settlement.activity = previous.model_copy(update={
                    "coverage": "root_and_child" if children else "root", "unconfirmed_calls": calls,
                    "last_activity_scope": scope, "last_activity_at": datetime.now(UTC).isoformat(),
                })
                if session._run.idle_warning is None:
                    self._publish_activity()
            self.clear_idle_warning(attempt_id)
            wake()

        def end_activity(closure: AttemptSeal) -> None:
            if (execution.attempt is attempt and settlement.outcome is None and clock.timeout is None
                    and not settlement.overall_expired_at(closure.at) and not clock.idle_expired_at(closure.at)):
                self._refresh_call_count(execution, attempt)
            clock.seal(closure)
            self.clear_idle_warning(attempt_id)
            wake()

        execution.activity_token = backend.bind_activity(observe_activity, on_end=end_activity)
        started_at = execution.settlement.started_at
        assert started_at is not None
        overall_limit = execution.settlement.overall_limit
        backend.bind_observation_clock(lambda at: {
            "overall_elapsed_ms": max(0, at - started_at) * 1000,
            "idle_elapsed_ms": max(0, at - clock.baseline) * 1000,
            "overall_limit_ms": overall_limit * 1000 if overall_limit > 0 else None,
            "idle_limit_ms": clock.policy.hard * 1000 or None,
            "idle_suspended": bool(clock.waiting_questions),
        })
        start: dict[str, Any] = {"type": "attempt_started", "session_id": session.id,
                                 "request_id": execution.request.request_id, "attempt_id": attempt.attempt_id}
        if reused:
            backend.prepare_turn_stream()
        # Reuse clears the previous native seal before publishing this attempt.
        snapshot = self._publish_activity()
        start["dispatch_order"] = {"generation": snapshot["generation"], "revision": snapshot["revision"]}
        self._queue_publication(execution, start)
        execution.start_ended, execution.stream_ended = False, False
        # A new Harness stream is readable before spawn/stdin finishes. A
        # reused stream was synchronously reset above before this read begins.
        reader = execution.reader = RuntimeReader(backend, execution.request.request_id, attempt.attempt_id,
            backend.run_lease_id, execution.request.work_id)
        reader.task = self.task(reader.read(backend.stream(), self.owner.wake), f"runtime-read-{attempt.attempt_id}")
        execution.start_finished_at = execution.steer_finished_at = None
        execution.operation = self.task(self._start_original(
            execution, backend, prepared.prompt, reused, prepared.configured.working_dir,
            session.claude_session_id, prepared.credential, session._run.wiki_task_id,
        ), f"runtime-start-{attempt.attempt_id}")
        execution.phase = "start"
        self._arm_deadline(execution)

    async def _start_original(
        self, execution: Execution, backend: HarnessRun, prompt: str, reused: bool, working_dir: str,
        resume_id: str | None, credential: HarnessCredential | None, wiki_task_id: str | None,
    ) -> None:
        try:
            if execution.settlement.overall_expired_at(time.monotonic()):
                return  # The task completion wakes the Owner to apply the original deadline.
            backend.bind_wiki_task(wiki_task_id)
            if execution.request.operation == "compact":
                await backend.start_compact(working_dir, resume_id, credential=credential)
            elif reused:
                await backend.write_turn_input(prompt)
            else:
                await backend.start(prompt, working_dir, resume_id, credential=credential)
        finally:
            execution.start_finished_at = time.monotonic()

    def _arm_deadline(self, execution: Execution) -> None:
        if execution.interrupted or execution.settlement.outcome is not None:
            return
        attempt = execution.attempt if execution.phase in {"start", "stream"} else None
        native_deadline = attempt.backend.native_completion_deadline if attempt is not None else None
        sealed = attempt is not None and attempt.clock.closure is not None
        completed = self._native_completion_at(execution, attempt) if native_deadline is not None else None
        timely = (native_deadline is not None and completed is not None
                  and self._native_completion_timeout(execution.settlement, native_deadline, completed) is None)
        if timely or native_deadline is None and sealed:
            if execution.deadline is not None:
                execution.deadline.cancel()
                execution.deadline = None
            return
        overall = execution.settlement.overall_deadline
        deadlines = [overall] if overall is not None else []
        if native_deadline is not None:
            deadlines.append(native_deadline)
        elif attempt is not None and (idle := attempt.clock.idle_deadline) is not None:
            deadlines.append(idle)
            if (soft := attempt.clock.warning_deadline) is not None:
                deadlines.append(soft)
        if execution.deadline is None:
            if not deadlines and attempt is None:
                return
            deadline = execution.deadline = RuntimeDeadline()
            deadline.task = self.task(deadline.wait(self.owner.wake), f"runtime-deadline-{execution.request.request_id}")
        when = min(deadlines) if deadlines else None
        if execution.deadline.when == when and not execution.deadline.expired:
            return
        execution.deadline.when = when
        execution.deadline.expired = False
        execution.deadline.changed.set()

    def _native_completion_at(self, execution: Execution, attempt: _Attempt | None) -> float | None:
        if attempt is None or execution.start_finished_at is None:
            return None
        collected_at = attempt.backend.native_output_collected_at
        if collected_at is None:
            return None
        if (self.steer is not None and self.steer.execution is execution and self.steer.write is not None
                and not self.steer.write.done()):
            return None
        return max(collected_at, execution.start_finished_at, execution.steer_finished_at or 0)

    @staticmethod
    def _native_completion_timeout(
        settlement: _Settlement, collection_deadline: float, observed_at: float,
    ) -> Literal["overall", "collection"] | None:
        if settlement.overall_expired_at(observed_at):
            return "overall"
        if observed_at >= collection_deadline:
            return "collection"
        return None

    async def _deadline(self, execution: Execution) -> None:
        if execution.interrupted or execution.settlement.outcome is not None:
            self._set_idle_warning(None)
            return
        if execution.phase in {"input", "prepare", "resume", "retry"}:
            await self._overall_expired(execution)
            return
        attempt = execution.attempt
        if execution.phase not in {"start", "stream"} or attempt is None or attempt.timeout is not None:
            return
        now = time.monotonic()
        if (native_deadline := attempt.backend.native_completion_deadline) is not None:
            self._set_idle_warning(None)
            settlement = execution.settlement
            completed = self._native_completion_at(execution, attempt)
            boundary = now if completed is None else completed
            timeout = self._native_completion_timeout(settlement, native_deadline, boundary)
            if timeout == "overall":
                await self._stop_timed_out_attempt(execution, ("overall", settlement.overall_limit))
            elif timeout == "collection":
                if execution.operation is not None and not execution.operation.done():
                    execution.operation.cancel()
                await self._failed(execution, TimeoutError("Native completion I/O did not finish"), "native_collection_incomplete")
            else:
                self._arm_deadline(execution)
            return
        if attempt.clock.closure is not None:
            # The original reader can still have output to consume. Its
            # settlement classifies the recorded seal, even after a late wake.
            self._arm_deadline(execution)
            return
        reason: tuple[WatchdogReason, int]
        if execution.settlement.overall_expired_at(now):
            reason = ("overall", execution.settlement.overall_limit)
        elif attempt.clock.idle_expired_at(now):
            reason = ("idle", attempt.clock.policy.hard)
        else:
            self._refresh_call_count(execution, attempt)
            self._refresh_idle_warning(attempt, now)
            self._arm_deadline(execution)
            return
        await self._stop_timed_out_attempt(execution, reason)

    def _refresh_call_count(self, execution: Execution, attempt: _Attempt) -> None:
        # A tool name can arrive without progress, even just before the seal.
        # Preserve the warning, last activity time and original deadline.
        activity = execution.settlement.activity
        if activity is not None and activity.coverage == "root":
            calls = attempt.backend.unconfirmed_calls
            if calls != activity.unconfirmed_calls:
                execution.settlement.activity = activity.model_copy(update={"unconfirmed_calls": calls})
                self._publish_activity()

    def _publish_activity(self) -> dict[str, Any]:
        session = self.owner.session
        event = self.owner.manager._dispatch_event(session, observation="activity")
        self.owner.publisher.offer_dispatch_observation(event, session.user_id)
        return event["dispatch_state"]

    def _set_idle_warning(self, warning: IdleWarning | None) -> None:
        session = self.owner.session
        run = session._run
        if warning != run.idle_warning:
            run.idle_warning = warning
            event = self.owner.manager._dispatch_event(session, observation="warning")
            self.owner.publisher.offer_dispatch_observation(event, session.user_id)

    def clear_idle_warning(self, attempt_id: str | None) -> None:
        warning = self.owner.session._run.idle_warning
        if warning is not None and warning.attempt_id == attempt_id:
            self._set_idle_warning(None)

    def _refresh_idle_warning(self, attempt: _Attempt, now: float) -> None:
        clock = attempt.clock
        if clock.waiting_questions or clock.warned_baseline != clock.baseline:
            self._set_idle_warning(None)
        if (deadline := clock.warning_deadline) is not None and now >= deadline:
            assert clock.policy.soft is not None
            clock.warned_baseline = clock.baseline
            self._set_idle_warning(IdleWarning(attempt_id=attempt.attempt_id,
                                               after_seconds=clock.policy.soft,
                                               idle_seconds=int(now - clock.baseline),
                                               idle_limit_seconds=clock.policy.hard,
                                               idle_policy_source=clock.policy.source,
                                               in_flight=attempt.backend.in_flight_work))

    def _retire_attempt_io(self, execution: Execution, reason: str) -> None:
        attempt = execution.attempt
        assert attempt is not None
        self.owner.session._steer_open = False
        execution.retirement = self.retire(attempt.backend, reason)
        steer = self.steer
        if steer is not None and steer.execution is execution:
            operation = steer.write if steer.write is not None else steer.prepared
            if not operation.done():
                operation.cancel()
        if execution.operation is not None:
            if not execution.start_ended:
                # The start may finish as the Owner retires the original I/O.
                execution.operation.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
            if not execution.operation.done():
                execution.operation.cancel()
        execution.start_ended = True

    async def _stop_timed_out_attempt(self, execution: Execution, reason: tuple[WatchdogReason, int]) -> None:
        attempt = execution.attempt
        assert attempt is not None
        attempt.clock.timeout = reason
        attempt.clock.cancel_requested = True
        self._set_idle_warning(None)
        if execution.deadline is not None:
            execution.deadline.cancel()
        self._retire_attempt_io(execution, "parent_timeout")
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

    async def _check_retirement_failure(self, execution: Execution, attempt: _Attempt) -> None:
        if (attempt.backend.captures_retirement_output and attempt.backend.retirement_state == "failed"
                and (not attempt.backend.closes_observations_without_exit_proof or execution.stream_ended)):
            # The original failed resource must reach Manager takeover even
            # when its product reader is held by a slow notification prefix.
            await attempt.backend.wait_retirement()

    async def _consume_runtime(self, execution: Execution, *, consume_events: bool = True) -> None:
        session, manager, attempt = self.owner.session, self.owner.manager, execution.attempt
        assert attempt is not None
        await self._check_retirement_failure(execution, attempt)
        if not execution.start_ended and execution.operation is not None and execution.operation.done():
            execution.start_ended = True
            try:
                execution.operation.result()
            except HarnessDeadlineExceeded:
                if not execution.interrupted:
                    await self._stop_timed_out_attempt(execution, ("overall", execution.settlement.overall_limit))
                    return
            except HarnessPreparationError as error:
                if error.error_code in HANDOFF_REFUSALS:
                    assert error.error_code is not None
                    await self._failed(execution, error, error.error_code)
                    return
                attempt.preparation_failed = True
                logger.warning("Backend preparation failed session=%s request=%s attempt=%s\n%s",
                               session.id, execution.request.request_id, attempt.attempt_id, attempt.backend.format_exception(error))
                attempt.pre_send_refusal = isinstance(error, HarnessPreSendError)
                preparation_event = HarnessEvent(type="error", content=str(error), error_code=error.error_code,
                                                 error_details=error.error_details, failure=error.failure)
                if error.error_details is not None:
                    frames = await manager._handle_stream_event(session, attempt, preparation_event)
                    for frame in frames:
                        frame.setdefault("request_id", execution.request.request_id)
                        frame.setdefault("work_id", execution.request.work_id)
                        frame["attempt_id"] = attempt.attempt_id
                    self._queue_publications(execution, frames)
                else:
                    manager._capture_failure(attempt, preparation_event)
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
                    manager._capture_failure(attempt, HarnessEvent(type="error", content=str(error),
                                                                   failure="checked_no_evidence"))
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
        if self.owner.stop_waiting:
            return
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
                if (not execution.interrupted and execution.settlement.outcome is None
                        and execution.retirement is None and attempt.clock.closure is not None
                        and attempt.clock.closure.source == "disconnect"
                        and (not execution.start_ended or self.steer is not None)):
                    # The disconnected reader has delivered its prefix.
                    # Retire the original writer before settling the EOF.
                    self._retire_attempt_io(execution, "process_ended")
                await self._end_questions(execution)
            else:
                frames = await manager._handle_stream_event(session, attempt, event)
                for frame in frames:
                    frame.setdefault("request_id", execution.request.request_id)
                    frame.setdefault("work_id", execution.request.work_id)
                    frame["attempt_id"] = attempt.attempt_id
                if attempt.backend.reusable or attempt.backend.retirement_state == "failed":
                    self._defer_stream_publications(execution, frames)
                else:
                    self._queue_publications(execution, frames)
                self._arm_deadline(execution)
                self.owner.wake()
        if (consume_events and attempt.backend.native_completion_pending and execution.start_ended
                and not execution.stream_ended and reader is not None and not reader.ready
                and not execution.interrupted and not self.owner.stop_waiting
                and not execution.settlement.overall_expired_at(time.monotonic()) and not self.owner.questions.mcp_calls
                and not any(question.attempt_id == attempt.attempt_id and question.state == "pending"
                            for question in session._questions.values())):
            await attempt.backend.complete_owner_candidate()
        if execution.stream_ended and execution.start_ended and self.steer is None:
            self._set_idle_warning(None)
            await self._check_retirement_failure(execution, attempt)
            if attempt.timeout is None and attempt.backend.native_completion_deadline is not None:
                await self._deadline(execution)
                if attempt.timeout is not None or execution.settlement.outcome is not None:
                    self.owner.wake()
                    return
            # The closed clock owns this decision even when the watchdog
            # could not run before a late native terminal was collected.
            if not execution.interrupted:
                attempt.clock.timeout = attempt.timeout_at_end(execution.settlement, observed_at=time.monotonic())
            if execution.activity_token is not None:
                attempt.backend.unbind_activity(execution.activity_token)
                execution.activity_token = None
            if execution.deadline is not None:
                execution.deadline.cancel()
                execution.deadline = None
            session._steer_open = False
            await self._requeue_waiting_steers()
            if manager._turn_ended_cleanly(attempt) and session._run.backend is attempt.backend:
                session._run.held_since = time.monotonic()
                session._run.held_settlement = execution.settlement
            elif execution.retirement is None:
                reason = "parent_timeout" if attempt.timeout is not None else (
                    "parent_error" if attempt.failed else "parent_done"
                )
                execution.retirement = self.retire(attempt.backend, reason)
            execution.phase = "retire"
            self.owner.wake()

    async def _decide(self, execution: Execution) -> None:
        session, manager, turn, attempt = self.owner.session, self.owner.manager, execution.turn, execution.attempt
        assert turn is not None and attempt is not None
        if self.owner.questions.mcp_calls:
            return
        settlement = execution.settlement
        if not execution.interrupted:
            # The watchdog can enter retirement directly; its chosen action
            # and the deadline at the subsequent seal can differ.
            attempt.clock.timeout = attempt.timeout_at_end(settlement)
        timeout = attempt.timeout
        overall_timeout = timeout is not None and timeout[0] == "overall"
        overall_timeout_before_input = overall_timeout and not attempt.backend.input_may_have_run
        # The retired writer's unsent-input proof is enough to settle its hard
        # cap. A pending history projection still belongs to this execution.
        if execution.input_history is not None and not overall_timeout_before_input:
            return
        if execution.request.source == "handoff":
            turn.continuation_id = session.claude_session_id
        elif attempt.conversation_id is not None:
            turn.continuation_id = attempt.conversation_id
        if (session.fork_needs_replay and manager.db is not None
                and not overall_timeout_before_input and not self._closing_history(execution)
                and not execution.stop_history_checked):
            # A retry needs the committed installation fact too. Its generic
            # continuation cannot stand in for the original replay input.
            try:
                session.claude_session_id, session.fork_needs_replay, session.fork_metadata, session.rewind_binding = await manager.db.session_input_history(
                    session.id, execution.request.request_id, check_replay=False)
            except DatabaseBusy:
                self._defer_input_history(execution)
                return
        handoff_unconfirmed = False
        handoff_started = False
        if execution.request.source == "handoff" and attempt.backend.input_may_have_run:
            original = await manager.input_database().get_submission_for_request(session.id, execution.request.request_id)
            handoff_unconfirmed = not (original and original["payload"].get("fresh_native_id"))
            handoff_started = bool(original and ticket_started_native_id(original["payload"]))
        if handoff_unconfirmed:
            unconfirmed_message = ("The receiving ticket started. Native input delivery remains unconfirmed." if handoff_started else
                                   "The fresh native history has not confirmed this handoff input.")
            decision = _Decision.stop({"code": "handoff_input_unconfirmed", "message":
                                       f"{unconfirmed_message} Check the original handoff ID before continuing."})
        else:
            decision = await manager._after_attempt(session, turn, attempt)
        if self.owner.stop_waiting and not execution.interrupted:
            if timeout is None:
                return
            if decision.retry:
                # The original seal already classified the timeout. A Stop
                # admitted during classification vetoes only its retry.
                timeout_reason, timeout_limit = timeout
                decision = _Decision.stop(await manager._surface_turn_timeout(
                    session, reason=timeout_reason, limit=timeout_limit, backend=turn.harness.backend,
                    retries=settlement.recovery["idle"], idle_policy_source=attempt.clock.policy.source,
                ))
        if decision.retry:
            execution.record_attempt_cost()
            idle_retry_limit = timeout[1] if timeout is not None and timeout[0] == "idle" else None
            if idle_retry_limit is not None:
                settlement.recovery["idle"] += 1
            self._record_attempt_metric(execution, retrying=True)
            self._capture_recording(execution)
            if decision.prompt is not None:
                turn.current_prompt = decision.prompt
            execution.operation = self.task(asyncio.sleep(decision.delay), f"runtime-retry-{attempt.attempt_id}")
            execution.phase = "retry"
            self._arm_deadline(execution)
            if attempt.failed and (diagnostic := attempt.failure_message):
                self._queue_publication(execution, await manager._recovery_frame(
                    session, code="attempt_failed", phase="diagnostic", message=diagnostic,
                ))
            if idle_retry_limit is not None:
                self._queue_publication(execution, await manager._surface_idle_retry(
                    session, limit=idle_retry_limit, attempt=settlement.recovery["idle"],
                    max_attempts=max(0, settings.turn_idle_max_retries),
                ))
            self._queue_publications(execution, ({**event, "retrying": True} for event in decision.events))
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
        # A successful native reply does not prove the copied history was installed.
        failed = (attempt.failed or attempt.timeout is not None or recording_failed or compact_unconfirmed
                  or handoff_unconfirmed or detail.get("code") == "replay_installation_unknown")
        reason = detail.get("message")
        if compact_unconfirmed and not reason:
            reason = "Native compaction effects could not be confirmed; this operation will not run again automatically."
        diagnostic = attempt.failure_message
        if failed and diagnostic:
            # Preparation decisions can already carry this attempt's diagnostic.
            if detail.get("code") != "preparation_failed" or reason != safe_diagnostic(diagnostic):
                reason = attempt.backend.format_diagnostic((reason, diagnostic)) if reason else diagnostic
        if failed and not reason:
            if attempt.native_interrupted:
                reason = "The backend interrupted the model turn."
            elif attempt.result is None:
                reason = "Backend ended without a terminal result; process diagnostics are available in the server log"
            elif recording_failed and not attempt.result.is_error:
                reason = ("The model turn completed, but declared final output was not confirmed in the saved transcript."
                          if issues.get("native_final_missing") else
                          "The model turn completed, but required tool results were not confirmed."
                          if issues.get("native_collection_incomplete") else
                          "The model turn completed, but required protocol records could not be validated.")
            else:
                reason = "The backend reported a failed terminal result."
        proves_unsent = attempt.backend.profile.proves_unsent_input
        if failed and attempt.pre_send_refusal and not attempt.backend.input_may_have_run and proves_unsent is not None:
            attempt.backend.close_admission()
            try:
                submitted = await manager.input_database().get_submission_for_request(session.id, execution.request.request_id)
            except DatabaseBusy:
                submitted = None
            if submitted is not None and proves_unsent(submitted, attempt.attempt_id):
                reason = f"{reason}\nThis input was not sent. It is safe to retry."
        status: Literal["success", "failed", "interrupted"] = "failed" if failed else "success"
        if attempt.native_interrupted and attempt.timeout is None and not attempt.backend.collection_preceded_terminal:
            status = "interrupted"
        # A clean native terminal only provisionally holds the writer. A
        # failed settlement (e.g. unconfirmed replay) cannot own a held Stop
        # target. Keep the decision while the original host drains its tail.
        retire_held = status != "success" and session._run.held_settlement is settlement
        if retire_held:
            execution.retirement = self.retire(attempt.backend, "parent_error")
        await self.settle(execution, status=status,
                                   message=reason, code=detail.get("code"), result=attempt.result,
                                   metadata=detail, provider_code=attempt.public_failure_code,
                                   defer_recording=retire_held,
                                   error_details={"phase": "pre_send"} if attempt.pre_send_refusal else None)
        if not retire_held:
            execution.phase = "terminal"
        self.owner.wake()

    @staticmethod
    def _capture_recording(execution: Execution) -> None:
        attempt, settlement = execution.attempt, execution.settlement
        assert attempt is not None
        for kind, count in attempt.backend.protocol_issues.items():
            settlement.protocol_issues[kind] = settlement.protocol_issues.get(kind, 0) + count
        if replies := attempt.backend.native_reply_facts():
            from ..runtime_records import NativeResponseFact

            settlement.native_responses[attempt.attempt_id] = [
                NativeResponseFact.model_validate({**reply, "attempt_id": attempt.attempt_id})
                for reply in replies
            ]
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
            metadata=event, rejected_input=rejected_input,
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
        detail = execution.format_exception(error)
        message = execution.diagnostic.message(error)
        logger.error("Request failed session=%s request=%s error=%s\n%s", session.id,
                     execution.request.request_id, type(error).__name__, detail)
        if backend is not None:
            execution.retirement = self.retire(backend, "parent_error")
        await self._end_questions(execution)
        rejected_input = None
        request = execution.request
        if isinstance(request, QueuedPrompt) and (isinstance(error, AttachmentUnavailable) or code in HANDOFF_REFUSALS):
            rejected_input = {"content": request.prompt, "attachment_ids": request.attachment_ids}
            if code in HANDOFF_REFUSALS and request.handoff_client_id is not None:
                rejected_input["client_request_id"] = request.handoff_client_id
        await self.settle(
            execution, status="failed",
            message=message,
            code=error.code if isinstance(error, AttachmentUnavailable) else code,
            rejected_input=rejected_input,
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

    def _retirement_pending(self, execution: Execution) -> bool:
        # Process exit seals the finite prefix, but its captured observations
        # may still be queued. Yield to the Owner to record them in order
        # before deciding a retry or committing an already selected terminal.
        for resource in self.owner.session._run.retirements.values():
            if not resource.task.done():
                return True
            if (execution.attempt is not None and resource.backend is execution.attempt.backend
                    and self.owner.has_queued_observations(resource.backend)):
                return True
        return False

    async def _finish_selected(self, execution: Execution) -> None:
        if self.steer is not None and self.steer.execution is execution:
            return
        for task in (execution.operation, execution.reader.task if execution.reader is not None else None):
            if task is not None and not task.done():
                return
            if task is not None and not task.cancelled():
                try:
                    result = task.result()
                except Exception as error:
                    if task is execution.operation and execution.phase in {"input", "prepare", "resume"}:
                        # Stop already selected the outcome. Consume the original
                        # operation once, even if retirement takes more turns.
                        execution.operation = None
                        logger.error("Late preparation failed session=%s request=%s phase=%s\n%s",
                                     self.owner.session.id, execution.request.request_id, execution.phase,
                                     execution.format_exception(error))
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
        if self._retirement_pending(execution):
            return
        # Retirement can deliver the last installation while advance awaits output.
        if execution.input_changed.is_set():
            self._refresh_input_history(execution)
        if execution.interrupted and not execution.stop_history_checked and not self._closing_history(execution):
            if execution.input_history is not None:
                return
            execution.stop_history_checked = True
            session = self.owner.session
            attempt = execution.attempt
            installed = (execution.installed_replay == (session.claude_session_id, session.fork_metadata)
                         and session.rewind_binding is None and not session.fork_needs_replay)
            if attempt is not None and not installed and (
                attempt.backend.input_may_have_run if session.fork_needs_replay else execution.input_history_dirty
            ):
                session._pending_input_history = PendingInputHistory(
                    execution.request.request_id, self.owner.manager._dispatch_generation, attempt.backend.profile.backend,
                    attempt.attempt_id if session.fork_needs_replay else None)
                await self._reconcile_input_history(stopping=True)
        if (execution.interrupted and execution.request.started and execution.settlement.outcome is None
                and execution.attempt is not None and execution.attempt.timeout is not None):
            await self._decide(execution)
            return
        if not self._confirm_retired(execution):
            return
        if execution.request.started and execution.settlement.event is not None:
            if execution.settlement.recording_state == "selected":
                await self._record_terminal(execution)
                if execution.settlement.recording_state == "selected":
                    return
            execution.phase = "terminal"
            if execution.pending_publications:
                return
            if execution.publication_failed and not execution.prefix:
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

    def release_retired_writer(self, execution: Execution) -> asyncio.Task[None] | None:
        """App deletion and completion join the same release, independently of publication."""
        execution.retired.result()
        manager = self.owner.manager
        holder = execution.app_write_holder
        if holder is not None and manager._application_manager is not None:
            execution.app_write_release = self.task(
                manager._application_manager.release_write_holder(holder),
                f"app-write-release-{execution.request.request_id}",
            )
            execution.app_write_holder = None
            manager._own_task(execution.app_write_release)
        return execution.app_write_release

    async def _finish(self, execution: Execution) -> None:
        session, manager = self.owner.session, self.owner.manager
        assert self._confirm_retired(execution), "Execution resources must retire before completion"
        if execution.phase != "finishing":
            await self._requeue_waiting_steers()
            if execution.deadline is not None:
                execution.deadline.cancel()
            self._retire_request_context(execution)
            self._record_attempt_metric(execution)
            release = self.release_retired_writer(execution)
            if release is not None and not release.done():
                # Keep completion behind the pause decision, but let the Owner
                # accept new input while the final dependency scan is running.
                execution.phase = "finishing"
                return
        prefix = (*execution.settlement.question_prefix, *self.owner.questions.capture_prefix(execution.request.request_id))
        published = not execution.publication_failed and all(
            notice.publication is not None and notice.publication.delivered for notice in prefix
        ) and all(item.delivered for item in execution.prefix)
        if execution.owns_completion(session):
            await self.complete(execution.request, settlement=execution.settlement,
                                reason=execution.completion_reason or ("request_not_executed" if execution.settlement.outcome is None else None),
                                published=published, execution=execution)
        for inline in session._inline_requests.get(execution.request.request_id, ()):
            await self.complete(inline, settlement=execution.settlement,
                                actual_request_id=execution.request.request_id, published=published, execution=execution)
        session._inline_requests.pop(execution.request.request_id, None)
        session._run.thinking_previews.clear()
        session._run.root_text.retire()
        session._run.request = None
        self.current = None
        self.notify_status(SessionStatus.idle)
        self.changed()
        if not execution.completed.done():
            execution.completed.set_result(None)
        if not self.busy:
            manager._wake_turn_waiters(session)
        if not session._dispatch_paused and not session._pending_queue and not session._admission_closed:
            captured = capture_configuration(session)
            self._idle_action = self.task(manager._enforce_held_cap(keep_session_id=captured.id),
                                          f"session-held-cap-{session.id}")
            manager._start_idle_delivery(session, captured, self._idle_action,
                                         notify=execution.request.operation == "message")

    def _record_attempt_metric(self, execution: Execution, *, retrying: bool = False) -> None:
        from .. import monitor

        if (event := self._attempt_metric(execution, retrying=retrying)) is not None:
            monitor.record(event)

    def _attempt_metric(
        self, execution: Execution, *, retrying: bool = False, owner_failed: bool = False,
    ) -> Event | None:
        attempt = execution.attempt
        if attempt is None or attempt.attempt_metric_recorded:
            return None
        kind = attempt.backend.profile.attempt_metric_kind
        if kind is None:
            return None
        attempt.attempt_metric_recorded = True
        from ..monitor import Event

        session, clock = self.owner.session, attempt.clock
        settlement = execution.settlement
        outcome = settlement.outcome
        ended = clock.closed_at or time.monotonic()
        reason, limit = clock.timeout or (None, None)
        resource_state = attempt.backend.retirement_state
        if owner_failed and resource_state == "pending":
            resource_state = "unconfirmed"
        if outcome is not None:
            error = outcome.code or outcome.provider_code
        else:
            error = "turn_timeout" if reason is not None else attempt.public_failure_code
        if error is None and owner_failed:
            error = "native_retirement_failed" if resource_state == "failed" else "session_owner_failed"
        end_reason = reason if error == "turn_timeout" else error
        started = attempt.backend.started_at
        return Event(kind=kind, session_id=session.id, agent_id=session.agent_id,
            backend=attempt.backend.profile.backend,
            ok=not owner_failed and outcome is not None and outcome.status == "success",
            error_code=error, duration_ms=(ended - started) * 1000 if started is not None else None, detail={
                "request_id": settlement.request_id, "attempt_id": attempt.attempt_id, "duration_scope": "attempt",
                "request_source": execution.request.source,
                "idle_policy_source": clock.policy.source, "idle_limit_ms": clock.policy.hard * 1000 or None,
                "idle_warning_ms": clock.policy.soft * 1000 if clock.policy.soft is not None else None,
                "overall_limit_ms": settlement.overall_limit * 1000 or None, "idle_suspended": bool(clock.waiting_questions),
                "last_activity_scope": clock.last_progress_scope,
                "last_activity_age_ms": (ended - clock.last_progress) * 1000 if clock.last_progress is not None else None,
                "observations_intact": attempt.backend.protocol_stream_intact, "resource_state": resource_state,
                "steering_qualification": attempt.backend.steering_qualification,
                **({"steering_reason": attempt.backend.steering_reason,
                    "steering_failure_stage": attempt.backend.steering_failure_stage}
                   if attempt.backend.steering_reason is not None else {}),
                "owner_failed": owner_failed,
                "end_reason": end_reason or attempt.backend.native_end_reason,
                "cancel_requested": clock.cancel_requested,
                "terminal_recording": ("none" if retrying or not execution.request.started
                                       else "unconfirmed" if settlement.recording_state == "selected"
                                       else settlement.recording_state),
                "recording_integrity": outcome.recording_integrity if settlement.recording_state == "committed"
                                       and outcome is not None else None,
                "timeout_limit_seconds": limit, "retrying": retrying, **attempt.backend.activity_observation(),
            })

    def failed_attempt_event(self) -> Event | None:
        return self._attempt_metric(self.current, owner_failed=True) if self.current is not None else None

    def _retire_request_context(self, execution: Execution) -> None:
        """Release the original request's grants after its resources retire."""
        from ..wiki.tasks import tasks

        self._set_idle_warning(None)
        if (directory := execution.directory) is not None:
            execution.directory = None
            if execution.attempt is not None:
                execution.attempt.backend.unbind_working_directory(directory.fd)
            os.close(directory.fd)
        if execution.attempt is not None and execution.activity_token is not None:
            execution.attempt.backend.unbind_activity(execution.activity_token)
            execution.activity_token = None
        session = self.owner.session
        tasks.close(session._run.wiki_task_id)
        session._run.wiki_task_id = session._run.wiki_mode = session._run.knowledge_context = None

    def _preserve_steered(self, execution: Execution | None, *, writer_created: bool = False) -> bool:
        # Local reservations without a writer keep the original build owner
        # until independent claim, including when preparation ended before claim.
        attempt = execution.attempt if execution is not None else None
        local = attempt is not None and attempt.backend.profile.native_input_transport is None
        return self.owner.session._ticket_batch_request_id is not None or (local and not writer_created)

    async def _requeue_waiting_steers(self) -> None:
        session = self.owner.session
        # Preparation can already own a running claim. Its original task
        # releases that claim and the following reservations together.
        if not session._steer_queue or self.steer is not None and self.steer.write is None:
            return
        self._steer_requeue = tuple(session._steer_queue)
        await self.owner.manager.input_database().requeue_waiting_steers(
            session.id, tuple(item.request_id for item in self._steer_requeue),
            preserve_steered=self._preserve_steered(self.current),
        )
        session._pending_queue.extend(session._steer_queue)
        session._pending_queue.sort(key=lambda item: item.order)
        session._steer_queue.clear()
        self._steer_requeue = ()
        session._steer_open = False
        self.changed()

    async def _steering(self, execution: Execution) -> None:
        session, manager, attempt = self.owner.session, self.owner.manager, execution.attempt
        assert attempt is not None
        steer = self.steer
        if steer is None:
            if not session._steer_open or not session._steer_queue:
                return
            backend = attempt.backend
            session_scoped = backend.profile.session_scoped_steering
            target = backend.active_input_target if session_scoped else None
            if not backend.tools_current or session_scoped and target is None and not backend.can_steer:
                await self._requeue_waiting_steers()
                return
            if not execution.start_ended:
                return
            if session_scoped:
                if target is None:
                    return
            elif backend.steering_open:
                target = backend.active_input_target
            else:
                return
            pending = session._steer_queue[0]
            if pending.return_target is not None:
                if backend.managed_return_target != pending.return_target:
                    await self._requeue_waiting_steers()
                    return
                target = pending.return_target
            request = await load_pending_input(manager, session.id, pending)
            if not session._steer_open:
                return
            assert request.operation == "message"
            prepared = self.task(self._prepare_steer(
                capture_configuration(session), replace(request), session._run.knowledge_context,
                execution, target,
            ), f"steer-input-{request.request_id}")
            self.steer = _Steer(request, execution, attempt.backend, session._run.knowledge_context, prepared,
                                target=target)
            return
        session_scoped = steer.target is not None and steer.target.guarantee == "session_scoped"
        managed = steer.request.return_attempt_id is not None
        if steer.write is None:
            root_ended = steer.backend.native_attempt_ended_at is not None
            if not steer.prepared.done():
                if root_ended and not steer.prepared.cancelling():
                    steer.prepared.cancel()
                return
            still_queued = any(request.request_id == steer.request.request_id for request in session._steer_queue)
            retained = still_queued or any(
                request.request_id == steer.request.request_id for request in session._pending_queue
            )
            prepared_error = None if steer.prepared.cancelled() else steer.prepared.exception()
            if isinstance(prepared_error, _SteerAccountUnavailable) and steer.target is None and still_queued:
                request = steer.request
                steer.message = _bind_steer_message(request, prepared_error.merged, managed=managed, native_steer=False)
                if steer.seq is None:
                    steer.seq = await manager._persist_message(session, steer.message)
                request.started = False
                await self.complete(request, reason="account_unavailable")
                session._steer_queue[:] = [item for item in session._steer_queue if item.request_id != request.request_id]
                self.steer = None
                session._steer_open = False
                self.changed()
                self.owner.wake()
                return
            # A local writer must still record a claimed message and classify
            # account withdrawal. It checks steering again before any frame.
            if (root_ended or not session._steer_open or self.current is not steer.execution
                    or (steer.target is not None and not steer.backend.tools_current)
                    or session._run.backend is not steer.backend
                    or not still_queued
                    or (managed and session._run.knowledge_context is not steer.previous)
                    or ((session_scoped or managed) and steer.backend.active_input_target != steer.target)):
                if retained:
                    await self._return_steer_to_queue(steer)
                self.steer = None
                self.owner.wake()
                return
            try:
                merged, prepared = steer.prepared.result()
                steer.merged = merged
                request = steer.request
                steer.message = _bind_steer_message(
                    request, merged, managed=managed, native_steer=steer.target is not None,
                )
                if steer.target is None:
                    steer.seq = await manager._persist_message(
                        session, steer.message, git_head=prepared.git_head, git_status_clean=prepared.git_clean,
                        git_ignored_baseline=prepared.git_ignored_baseline)
                # Constraints are installed before frame I/O can expose them to
                # tools. The original owner restores them if no frame is sent.
                if not managed:
                    session._run.knowledge_context = merged
                    from ..wiki.tasks import tasks
                    token = session._run.wiki_task_id
                    if token and (amended := tasks.amend(token, request=merged.trusted_request, knowledge=merged)):
                        steer.wiki_task_id = token
                        steer.previous_wiki_task, steer.installed_wiki_task = amended
                # The original record owns the writer. Native send evidence
                # and entry of the I/O task distinguish uncertainty from an
                # operation cancelled before it could write anything.
                request.started = True
                session._steer_queue[:] = [item for item in session._steer_queue if item.request_id != request.request_id]
                session._inline_requests.setdefault(execution.request.request_id, []).append(request)
                write_args = (steer.backend, request.prompt, session.id, session.user_id,
                              request.request_id, execution.request.request_id, steer.target)

                async def write_original() -> InputDispatch | None:
                    steer.write_entered = True
                    try:
                        return await self._write_steer(*write_args)
                    finally:
                        execution.steer_finished_at = time.monotonic()

                steer.write = self.task(write_original(), f"steer-write-{request.request_id}")
            except (asyncio.CancelledError, Exception) as error:
                if isinstance(error, asyncio.CancelledError) and not steer.prepared.cancelled():
                    # Only the child preparation's cancellation is a refusal.
                    # Manager needs this claim if the Owner lost the message transaction's return.
                    raise
                if isinstance(error, Exception) and not isinstance(error, _SteerAccountUnavailable):
                    logger.error("Steer preparation failed session=%s error=%s\n%s", session.id,
                                 type(error).__name__, attempt.backend.format_exception(error))
                if retained:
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
            reason_code = error.reason_code if isinstance(error, SteerNotAccepted) and not error.submitted else None
            # A timed-out managed write can receive a rejection after the RPC
            # closes. That proof classifies the receipt without replaying it.
            waiting_for_late_proof = managed and isinstance(error, TimeoutError)
            if (steer.target is not None
                    and (self._steer_proved_unsent(steer, error) or not (session_scoped or stopping or waiting_for_late_proof))
                    and await self._return_steer_to_queue(steer, reason_code=reason_code)):
                return
            delivery = await self._local_steer_delivery(request, execution) if steer.target is None else "unknown"
            delivered = delivery == "confirmed"
            if delivery == "not_sent":
                from ..mcp_identity import work_is_open
                # A normal result closes the inline target, but it does not
                # withdraw a separate input whose writer never reached stdin.
                completed = (attempt.result is not None and not attempt.result.is_error
                             and attempt.timeout is None and execution.retirement is None)
                if (self._steer_proved_unsent(steer, error) and work_is_open(request.work_id)
                        and (session._steer_open or stopping or completed)
                        and await self._return_steer_to_queue(steer)):
                    return
                unavailable = execution.prepared is not None and execution.prepared.tools.current is None
                await self.complete(request, reason="account_unavailable" if unavailable else "steer_not_sent",
                                    actual_request_id=execution.request.request_id,
                                    execution=execution, unsent_steer=True)
            else:
                uncertain = not delivered
                if uncertain:
                    logger.error("Steer delivery unconfirmed session=%s request=%s error=%s\n%s",
                                 session.id, request.request_id, type(error).__name__, steer.backend.format_exception(error))
        if steer.target is not None and (delivered or uncertain):
            assert steer.message is not None
            if dispatch is not None and dispatch.input_group_id is not None:
                assert steer.message.tool_input is not None
                steer.message.tool_input["native_steer_group"] = {
                    "request_id": steer.target.owner_request_id,
                    "attempt_id": steer.target.attempt_id,
                    "input_group_id": dispatch.input_group_id,
                }
            _, prepared = steer.prepared.result()
            steer.seq = await manager._persist_message(session, steer.message,
                git_head=prepared.git_head, git_status_clean=prepared.git_clean,
                git_ignored_baseline=prepared.git_ignored_baseline)
        if delivered or uncertain:
            session._request_observations[request.request_id].follow(
                session._request_observations[execution.request.request_id])
        if uncertain:
            if steer.target is not None:
                assert steer.message is not None
                self._queue_publication(execution, manager._tag_persisted({"type": "user_message", "session_id": session.id,
                    "content": request.prompt, "tool_input": steer.message.tool_input}, steer.seq, steer.message))
            if session_scoped or managed:
                # The recorder may already have committed a proof for this
                # request. A returned pending dispatch cannot overwrite it.
                # A managed return's receipt also observes its original
                # carrier. Keep delivery uncertainty separate until the
                # carrier retires and both facts can be classified.
                execution.apply_inline_proofs()
                waiting = dispatch is not None and dispatch.state == "pending"
                execution.note_inline_dispatch(request.request_id, "pending" if waiting else "unknown")
                self.steer = None
                if not session_scoped:
                    session._steer_open = False
                self.changed()
                return
            await self.complete(request, reason="steer_delivery_unknown", actual_request_id=execution.request.request_id,
                                execution=execution)
        if delivered:
            execution.note_inline_dispatch(request.request_id, "accepted")
            request.started = True
            session._steer_queue[:] = [item for item in session._steer_queue if item.request_id != request.request_id]
            assert steer.message is not None
            self._queue_publication(execution, manager._tag_persisted({"type": "steered", "session_id": session.id,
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

    async def _return_steer_to_queue(self, steer: _Steer, *, reason_code: str | None = None) -> bool:
        session = self.owner.session
        request, execution = steer.request, steer.execution
        if execution.prepared is None or not execution.prepared.tools.writer_current:
            return False
        overflow = [item for item in session._steer_queue if item.request_id != request.request_id]
        queued = next((item for item in (*session._pending_queue, *session._steer_queue)
                       if item.request_id == request.request_id), None)
        if queued is None:
            queued = self._pending_input(request)
            queued.priority = request.priority and not execution.interrupted
        if steer.prepared.done() and not steer.prepared.cancelled() and steer.prepared.exception() is None:
            _, prepared = steer.prepared.result()
            queued.git_anchor = prepared.anchor
            if steer.seq is not None:
                assert steer.message is not None and steer.message.created_at and queued.git_anchor is not None
                queued.git_anchor = replace(queued.git_anchor, recorded=(steer.seq, steer.message.created_at))
        inputs = (queued, *overflow)
        self._steer_requeue = inputs
        if not await self.owner.manager.input_database().requeue_unaccepted_input(
            session.id, request.request_id, reason_code=reason_code,
            carrier=(execution.request.request_id, self.owner.manager._dispatch_generation), local_seq=steer.seq,
            waiting_steers=tuple(item.request_id for item in overflow),
            preserve_steered=self._preserve_steered(execution, writer_created=steer.write is not None),
        ):
            self._steer_requeue = ()
            return False
        request.started = False
        if execution.interrupted:
            request.priority = False
        inline = session._inline_requests.get(execution.request.request_id)
        if inline is not None and request in inline:
            inline.remove(request)
        execution.apply_inline_proofs()
        execution.inline_dispatch_states.pop(request.request_id, None)
        if queued not in session._pending_queue and queued not in session._steer_queue:
            session._pending_queue.append(queued)
        if reason_code is not None:
            for item in inputs:
                item.reason_code = reason_code
        session._pending_queue.extend(session._steer_queue)
        session._pending_queue.sort(key=lambda item: item.order)
        session._steer_queue.clear()
        session._steer_open = False
        if steer.merged is not None:
            self._restore_steer_context(steer)
        self.steer = None
        self._steer_requeue = ()
        self.changed()
        if reason_code is not None:
            assert self.dispatch_notice is not None
            snapshot = self.dispatch_notice["dispatch_state"]
            for item in inputs:
                item.queued_event = self._queued_event(item, snapshot, reason_code=reason_code)
        return True

    def _predecessor_reason(self, *, order: int | None = None) -> InputReason | None:
        session = self.owner.session
        first: InputReason | None = None
        # Losing the target does not change admission order. Only Stop
        # pauses the backlog, and compaction runs before queued messages.
        for item in session._pending_queue:
            if (order is not None and item.order >= order) or (session._dispatch_paused and not item.priority):
                continue
            if item.operation == "compact":
                return "earlier_compact"
            if first is None:
                if item.source == "human":
                    first = "earlier_message"
                elif is_managed_terminal_return(item.source, item.delivery_id):
                    first = "earlier_background" if item.source == "bg" else "earlier_delegation"
        return first

    def input_decision(self, agent: dict[str, Any] | None = None) -> tuple[InputAction, InputReason | None]:
        """Decide for a new plain human message. Admission supplies fresh agent settings."""
        session, current = self.owner.session, self.current
        if self.owner.failed:
            return "paused", None
        if current is None:
            if session._archive_reservation is not None and self._auto_archive_operation is not None:
                return ("paused" if session._dispatch_paused else "retiring"), None
            if session._run.retirements:
                return "retiring", None
            if self.owner.manager._eligible_request(session) is not None:
                return "queued", self._predecessor_reason()
            return ("paused" if session._dispatch_paused else "send"), None
        if current.interrupted or self.owner.stop_waiting or current.finishing:
            return ("paused" if session._dispatch_paused else "retiring"), None
        if current.request.operation == "compact":
            return "compact", None
        if session._dispatch_paused and not current.request.priority:
            return "paused", None
        if current.attempt is None or current.phase != "stream":
            return "preparing", None
        backend = current.attempt.backend
        if reason := self._predecessor_reason():
            return "queued", reason
        if session._run.wiki_mode not in {None, "auto"}:
            return "wiki", None
        if block := backend.steering_block:
            return block, backend.steering_reason
        if not session._steer_open or not backend.steering_open:
            return backend.steering_block or "no_target", backend.steering_reason
        if agent is not None and not self._steer_configuration_matches(session, agent):
            return "configuration_changed", "configuration_changed"
        return self._steer_limit(backend) or "steer", None

    def _steer_limit(self, backend: HarnessRun) -> Literal["steer_pending_limit", "steer_retention_limit"] | None:
        reservations = {item.request_id for item in self.owner.session._steer_queue}
        if self.steer is not None:
            reservations.add(self.steer.request.request_id)
        reservations.update(backend.pending_steer_inputs)
        if len(reservations) >= _MAX_PENDING_STEERS:
            return "steer_pending_limit"
        if backend.steer_retention_full(reservations):
            return "steer_retention_limit"
        return None

    def _restore_steer_context(self, steer: _Steer) -> None:
        from ..wiki.tasks import tasks

        session = self.owner.session
        if session._run.knowledge_context is steer.merged:
            session._run.knowledge_context = steer.previous
        if steer.wiki_task_id is not None and steer.previous_wiki_task is not None:
            tasks.restore(steer.wiki_task_id, steer.installed_wiki_task, steer.previous_wiki_task)

    async def _prepare_steer(
        self, configured: Session, request: QueuedPrompt, previous: KnowledgeContext | None, execution: Execution,
        target: InputTarget | None,
    ) -> tuple[KnowledgeContext, _PreparedInput]:
        from ..knowledge import AdmittedRequest, RequestRef, revise
        if not await claim_input(self.owner.manager, configured.id, request.request_id, owner=execution.request.request_id):
            raise ValueError("Steer input could not be claimed")
        await validate_claimed_attachments(self.owner.manager, configured.id, request.request_id)
        assert request.knowledge_context is not None
        if request.source == "human":
            merged = revise(previous, AdmittedRequest(RequestRef(configured.id, request.request_id, configured.user_id),
                                                     request.knowledge_context, request.work_id),
                            {"prompt": request.prompt if request.trusted_request is None else request.trusted_request}, human=True)
        else:
            assert execution.attempt is not None
            if (request.return_attempt_id is None or target is None
                    or execution.attempt.backend.managed_return_target != target
                    or target.attempt_id != request.return_attempt_id
                    or target.owner_request_id != execution.request.request_id
                    or not self._return_context_fits(previous, request.knowledge_context)):
                raise SteerNotAccepted("The original managed return scope cannot be carried by this input")
            assert previous is not None
            merged = previous
        directory = execution.directory
        try:
            if directory is not None:
                anchor = await self._capture_bound_git_anchor(configured, execution, directory)
            else:
                # A steer can become a separate queued turn even when its carrier
                # did not need a pinned directory. Borrow one for this observation.
                roots = await self._request_directory_roots(configured)
                with open_session_working_directory(
                    configured.working_dir, paths_for(configured.user_id).workspace, roots,
                ) as fd:
                    anchor = await self._capture_bound_git_anchor(
                        configured, execution, _RequestDirectory(fd, configured.working_dir, None),
                    )
        except _AccountUnavailable as error:
            raise _SteerAccountUnavailable(merged) from error
        return merged, _PreparedInput((), (), anchor.head, anchor.clean, anchor.ignored_baseline, anchor)

    @staticmethod
    def _return_context_fits(live: KnowledgeContext | None, original: KnowledgeContext | None) -> bool:
        return (
            live is not None and original is not None and live.origin == original.origin
            and live.registration == original.registration and live.interaction_policy == original.interaction_policy
            and (live.mode == original.mode or live.mode == "read")
            and live.maintenance.restrict(original.maintenance) == live.maintenance
            and live.trusted_request.startswith(original.trusted_request)
            and set(original.sources).issubset(live.sources)
            and set(original.task_requirements).issubset(live.task_requirements)
        )

    async def _write_steer(
        self, backend: HarnessRun, prompt: str, session_id: str, user_id: str | None,
        request_id: str, owner_request_id: str,
        target: InputTarget | None = None,
    ) -> InputDispatch | None:
        from ..mcp_identity import McpScope, scope_is_live
        database = self.owner.manager.db
        assert database is not None
        group = backend.process_group_id
        try:
            if group is not None:
                await database.note_submission_process(session_id, owner_request_id, group)
            available = True if target is not None else await database.set_steer_delivery(session_id, request_id, confirmed=False)
        except asyncio.CancelledError as error:
            raise SteerNotAccepted("Native input was cancelled before entering its writer") from error
        # Session-scoped dispatch checks the target and its live binding
        # together inside the driver, synchronously after this lease check.
        if target is not None and not backend.profile.session_scoped_steering and backend.active_input_target != target:
            raise SteerNotAccepted("The original native target ended before writing")
        # Check the original Run lease before dispatch. The writer checks it
        # again after asynchronous preparation, just before submitting the frame.
        if not available:
            return None
        if not scope_is_live(McpScope(session_id, user_id=user_id,
                    run_lease_id=backend.run_lease_id, work_id=backend.work_id)):
            if target is None or target.guarantee == "session_scoped":
                raise SteerNotAccepted("The original input lease closed before writing")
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
        if not command.captured and (session._run.backend is not backend or not scope_is_live(McpScope(
            session.id, user_id=session.user_id, run_lease_id=command.run_lease_id, work_id=command.work_id,
        ))):
            return False
        if (event.type in {"text_delta", "thinking_delta"}
                or unbound_answer_text(event, source_required=backend.profile.requires_native_answer_source)
                or not prepare_stream_observation(event, command.request_id, command.attempt_id)):
            return True
        if event.type == "session_started" and event.session_id:
            await manager._remember_resume_id(session, event.session_id)
            return True
        if event.type == "subagent" and event.subagent is not None:
            manager._record_subagent(session, event.subagent, host=backend.run_lease_id)
        if (event.type == "text" and event.answer_source is not None
                and command.request_id and command.attempt_id):
            event.runtime_metadata = RuntimeMetadata(request_id=command.request_id, attempt_id=command.attempt_id,
                record=RuntimeRecord(version=1, source=event.answer_source, text_purpose="progress")).model_dump()
        message = manager._event_to_message_content(event)
        frame = manager._event_to_ws_message(session.id, event)
        if message is not None:
            seq = await manager._persist_message(session, message)
            if frame is not None:
                manager._tag_persisted(frame, seq, message)
            else:
                frame = hidden_record_frame(session.id, seq, message)
        if frame is not None:
            if command.captured:
                frame["observation_only"] = True
            frame["work_id"] = command.work_id
            frame["request_id"] = command.request_id
            frame["attempt_id"] = command.attempt_id
            pending = IdlePublication(command, frame, session.user_id)
            self._publications.append(pending)
            return pending
        return True

    def end_reports(self, error: BaseException) -> None:
        for pending in self._publications:
            if isinstance(pending, IdlePublication) and pending.reply is not None and not pending.reply.done():
                pending.reply.set_exception(error)

    def published(self, publication: Publication) -> None:
        if isinstance(publication.marker, PublicationOrigin):
            execution = publication.marker.execution
            if publication.error is not None:
                execution.publication_failed = True
            # take_completed releases a FIFO prefix, also within each execution.
            if execution.prefix.popleft() is not publication:
                raise RuntimeError("Publication completed out of order")
        self.owner.wake()

    async def cleanup(self) -> None:
        """Manager invokes this only after the original owner has ended."""
        execution = self.current
        operations: set[asyncio.Task[Any]] = set()
        if entry := self.owner.take_failed_preparation():
            operations.add(entry)
            entry.cancel()
        if execution is not None:
            if execution.app_write_release is not None:
                await asyncio.shield(asyncio.gather(execution.app_write_release, return_exceptions=True))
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
            elif self.steer.target is None and not self.steer.prepared.done():
                self.steer.prepared.cancel()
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
