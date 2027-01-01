from __future__ import annotations

import asyncio
import json
import logging
import uuid
import weakref
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from concurrent.futures import Future
from contextlib import AbstractAsyncContextManager, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ..application_resources import BuildDirectory
from ..config import settings
from ..context_models import ContextState
from ..credential_use import CredentialUse
from ..database import Database
from ..db.applications import ApplicationDeleting
from ..db.base import DatabaseBusy, DatabaseLockAdmission
from ..db.forks import RestoreTarget, RewindBinding
from ..db.sessions import PendingInputHistory, live_fork_metadata
from ..db.tool_grants import ToolGrant
from ..diagnostics import exception_diagnostic
from ..fork_git import (
    DirectoryIdentity,
    GitRepositoryIdentity,
    Worktree,
    WorktreeChanged,
    require_rewind_worktree,
)
from ..harness import (
    HarnessCredential,
    HarnessEvent,
    HarnessRun,
    RunConfig,
    get_harness,
)
from ..harness.driver import MAX_PENDING_STEERS, InputTarget
from ..models import (
    IdlePolicySource,
    IdleWarning,
    MessageContent,
    SessionDefaultsSource,
    SessionStatus,
    ThinkingPreview,
    WatchdogReason,
)
from ..process_groups import BACKEND_RETIRE_TIMEOUT
from ..session_operations import ConversationHandoffSource, OperationKind
from .fork_directory import ForkDirectoryError, require_saved_copy
from .observation import RequestObservation
from .restoration import RestoreOperation
from .root_text import RootTextStream
from .runtime_types import SessionAdmissionClosed
from .submission import (
    RequestCompletion,
    ReturnAdmission,
    ReturnBody,
    ReturnRefused,
    ReturnSkipped,
    ReturnTarget,
    SubmissionReceipt,
)

if TYPE_CHECKING:
    from ..acp_form import AcpFormInfo
    from ..applications import ApplicationManager
    from ..db.schedules import ScheduleFire
    from ..harness.events import QuestionRef
    from ..knowledge import KnowledgeContext, OwnedTaskContext
    from ..service_scope import GitWriterScope
    from .owner import SessionOwner
    from .owner_questions import QuestionNotification
    from .owner_runtime import ReleaseArchive, ReserveFork
    from .publication import DispatchClearance
    from .runtime_types import AttemptClock, _Attempt, _Settlement

logger = logging.getLogger(__name__)


def rewind_restore_marker(metadata: dict[str, Any]) -> str | bool | None:
    marker = metadata.get("rewind_restore_pending")
    return marker if isinstance(marker, (str, bool)) and marker else None


TICKET_BATCH_ORIGINS = frozenset({"user", "fork"})

# How often streamed token deltas are flushed to the client as one WS frame
# (inline-steering.md §4 S1). 50ms is ~20 updates/second: below the rate at
# which a reader perceives stepping, and ~10x fewer frames and renders than
# forwarding every token individually.
_DELTA_FLUSH_SECONDS = 0.05

# How many sub-agent cards a session keeps live state for. They're UI state
# (the transcript holds the durable record), so this only stops a session that
# fans out all day from growing a map forever.
_MAX_SUBAGENTS_PER_SESSION = 64

# Holding a finished CLI process makes the next turn ~1.5s faster and keeps its
# prompt cache warm, but costs ~255MB of RSS for as long as it's held
# (inline-steering.md §7). Two bounds keep that honest: a process is dropped
# after this long without a turn, and only this many are held at once (the
# least-recently-used goes first). A dropped process is never a broken
# session — the next turn spawns and `--resume`s, which is what every turn did
# before reuse existed.
_HELD_PROCESS_IDLE_SECONDS = 600.0
_MAX_HELD_PROCESSES = 4
_REAPER_INTERVAL_SECONDS = 30.0
# How long to wait for one held process to die before giving up on it.
_HELD_STOP_TIMEOUT = 2.0
# The complete stdin/TERM/KILL retirement, including late spawn compensation.
_BACKEND_RETIRE_TIMEOUT = BACKEND_RETIRE_TIMEOUT
# Overflow joins the ordinary queue rather than opening more inline writers.
_MAX_PENDING_STEERS = MAX_PENDING_STEERS


class ForkError(Exception):
    """A fork request was rejected for a reason the route maps to a status
    code (session-rewind.md §5.1). `reason` is a stable machine token;
    `status_code` is the HTTP status the route should return."""

    def __init__(self, message: str, *, reason: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


def resolve_working_dir(working_dir: str | None) -> str:
    """Freeze a session's working directory to an ABSOLUTE path at creation.

    A session's conversation + memory live under a path Claude derives from
    its working directory (``projects/<cwd-slug>/``). If we stored the dir
    relative (``.``, ``Octopus``), the slug would be re-resolved against the
    *server process's* cwd on every turn — so the storage location would
    depend on where/how the server happens to be launched. That ambient
    coupling silently relocates (and orphans) a session's history whenever
    the server's cwd differs: a manual launch from another dir, an edited
    systemd unit, or a cloud deployment with a different pwd.

    Resolving to absolute once, here, removes ``os.getcwd()`` from the
    equation forever after: the slug becomes a pure function of session-owned
    data. Relative input is interpreted against the server cwd this one time
    (the natural meaning of a path the caller typed), then frozen.
    """
    raw = working_dir or settings.default_working_dir
    return str(Path(raw).expanduser().resolve())


def _session_fork_kwargs(row: dict[str, Any]) -> dict[str, Any]:
    """Extract persisted fork fields from a `load_sessions` row dict
    into Session(**…) kwargs. Centralised so every Session-from-row site stays
    in lock-step (session-rewind.md §4)."""
    return {
        "forked_from_session_id": row.get("forked_from_session_id"),
        "fork_after_seq": row.get("fork_after_seq"),
        "fork_needs_replay": bool(row.get("fork_needs_replay")),
        "fork_metadata": live_fork_metadata(row.get("fork_metadata")),
        "fork_revert_record": row.get("fork_revert_record"),
        "fork_status": row.get("fork_status"),
        "rewind_binding": row.get("rewind_binding"),
    }


def _session_from_row(row: dict[str, Any]) -> Session:
    """Restore persisted settings; execution state always starts fresh.

    Empty optional settings use the same None normalization on startup and
    unarchive. Sequence recovery and publication remain owned by the caller.
    """
    return Session(
        id=row["id"],
        name=row["name"],
        working_dir=row["working_dir"],
        created_at=row["created_at"],
        claude_session_id=row["claude_session_id"],
        credential_id=row.get("credential_id"),
        agent_id=row.get("agent_id"),
        origin=row.get("origin") or "user",
        backend=row.get("backend") or "claude-code",
        defaults_source=row.get("defaults_source", "agent"),
        configuration_version=row["configuration_version"],
        model=row.get("model") or None,
        reasoning_effort=row.get("reasoning_effort") or None,
        service_tier=row.get("service_tier") or None,
        user_id=row.get("user_id") or None,
        context_state=ContextState.model_validate_json(row["context_state"]) if row.get("context_state") else None,
        parent_session_id=row.get("parent_session_id"),
        delegation_request=row.get("delegation_request"),
        app_id=row.get("app_id"),
        _ticket_batch_request_id=row.get("ticket_batch_request_id"),
        **_session_fork_kwargs(row),
    )


def fork_info_fields(
    *,
    backend: str,
    forked_from_session_id: str | None,
    fork_after_seq: int | None,
    fork_metadata: str | None,
    fork_revert_record: str | None,
) -> dict[str, Any]:
    """The fork-related fields exposed on `SessionInfo`
    (session-rewind.md §4). `can_fork` comes from the harness profile;
    `fork_prefilled_prompt` is read out of the ephemeral `fork_metadata` blob
    (while non-null); `fork_revert_record` is the durable revert outcome.
    fork_status / fork_needs_replay / the raw blob stay server-internal."""
    try:
        can_fork = get_harness(backend).profile.can_fork
    except Exception:
        can_fork = False
    prefilled: str | None = None
    handoff_source = None
    unverified_history = None
    full_copy = False
    if fork_metadata:
        try:
            meta = json.loads(fork_metadata)
            prefilled = meta.get("prefilled_prompt")
            handoff_source = meta.get("handoff_source")
            unverified_history = meta.get("acp_history_unverified")
            full_copy = bool(meta.get("full_copy"))
        except (json.JSONDecodeError, AttributeError):
            prefilled = None
    revert: dict[str, Any] | None = None
    if fork_revert_record:
        try:
            revert = json.loads(fork_revert_record)
        except json.JSONDecodeError:
            revert = None
    return {
        "can_fork": can_fork,
        "forked_from_session_id": forked_from_session_id,
        "fork_after_seq": fork_after_seq,
        "fork_prefilled_prompt": prefilled,
        "handoff_source": handoff_source,
        "acp_history_unverified": unverified_history,
        "fork_revert_record": revert,
        # A /fork copy-dir duplicate vs a /rewind branch — the UI renders the
        # fork banner / sidebar badge differently (session-fork.md).
        "fork_is_full_copy": full_copy,
    }


@dataclass(kw_only=True)
class RequestIdentity:
    source: str = "human"
    priority: bool = False
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    delivery_id: str | None = None
    started: bool = False
    work_id: str | None = None
    order: int = 0
    question_session_id: str | None = None
    question_id: str | None = None
    batch_return: bool = False
    return_handoff_parent: str | None = None
    ticket_batch_candidate_for: str | None = None


@dataclass(frozen=True)
class QueuedGitAnchor:
    directory: DirectoryIdentity
    worktree_root: DirectoryIdentity
    repository: GitRepositoryIdentity | None
    head: str | None
    clean: bool | None
    ignored_baseline: str | None
    # A local steer may already have published its one durable message.
    recorded: tuple[int, str] | None = None

    def matches(self, directory: DirectoryIdentity, worktree: Worktree) -> bool:
        """Ignored paths are relative to the root, even if the same .git moves."""
        return (directory == self.directory and worktree.identity == self.worktree_root
                and worktree.repository == self.repository)


@dataclass
class QueuedPrompt(RequestIdentity):
    """A user turn waiting to run.

    Carries both the raw prompt text and any attachments the user
    uploaded with it. Admission validates every session-owned file; execution
    validates again after queueing and resolves the absolute paths. A missing
    required file fails the complete input before any model starts.
    """

    prompt: str
    attachment_ids: list[str]
    operation: Literal["message"] = field(default="message", init=False)
    wiki_mode: str | None = None
    trusted_request: str | None = None
    knowledge_context: KnowledgeContext | None = None
    return_attempt_id: str | None = None
    handoff_source: ConversationHandoffSource | None = None
    handoff_client_id: str | None = None
    git_anchor: QueuedGitAnchor | None = None
    build_directory: BuildDirectory | None = None

    @property
    def summary(self) -> str:
        return self.prompt[:1000]


@dataclass
class CompactRequest(RequestIdentity):
    operation: Literal["compact"] = field(default="compact", init=False)
    native_session_id: str | None = None

    @property
    def summary(self) -> str:
        return "/compact"


SessionRequest = QueuedPrompt | CompactRequest


@dataclass
class PendingInput:
    """Owner's queue projection; execution reloads the durable input by ID."""

    request_id: str
    source: str
    summary: str
    work_id: str | None
    priority: bool
    order: int
    queued_event: dict[str, Any] | None = field(default=None, repr=False)
    operation: OperationKind = "message"
    batch_return: bool = False
    ticket_batch_candidate_for: str | None = None
    reason_code: str | None = None
    delivery_id: str | None = None
    git_anchor: QueuedGitAnchor | None = None
    return_target: InputTarget | None = None
    build_directory: BuildDirectory | None = None

    @property
    def started(self) -> bool:
        return False


@dataclass
class PendingQuestion:
    """One question's form, answer delivery and publication lifetime.

    Answered records remain readable by late polls until their attempt ends.
    A closed record stays owned while its closure is still being published.
    """

    question_id: str
    questions: list[dict[str, Any]]
    message_seq: int | None = None
    deadline: str | None = None
    expires_at: float | None = None
    request_id: str | None = None
    attempt_id: str | None = None
    work_id: str | None = None
    state: Literal["pending", "answered", "closed"] = "pending"
    answer: str | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    timer: asyncio.Task[None] | None = field(default=None, repr=False)
    request_publication: QuestionNotification | None = field(default=None, repr=False)
    snooze_publication: QuestionNotification | None = field(default=None, repr=False)
    publication: QuestionNotification | None = field(default=None, repr=False)
    retirement_requested: bool = False
    backend: HarnessRun | None = field(default=None, repr=False)
    native_ref: QuestionRef | None = field(default=None, repr=False)
    form: AcpFormInfo | None = None
    resolution: dict[str, Any] | None = None
    interaction_policy: Literal["human", "unattended"] | None = None
    wait_mode: Literal["blocking", "optional", "mcp"] = "mcp"
    snoozed: bool | None = None
    answer_target: Literal["human", "parent", "none"] = "human"
    parent_receipt: SubmissionReceipt | None = field(default=None, repr=False)
    waiters: int = 0
    waiters_released: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    @property
    def notifications(self) -> tuple[QuestionNotification | None, ...]:
        """The original bounded request, interaction and resolution slots."""
        return self.request_publication, self.snooze_publication, self.publication

    def is_current(self, attempt_id: str | None) -> bool:
        """Read original attempt eligibility; callers own state and expiry."""
        if self.attempt_id is not None and self.attempt_id != attempt_id:
            return False
        backend = self.backend
        if backend is not None and backend.captures_retirement_output and not backend.question_admission_open:
            return False
        if self.native_ref is not None:
            assert backend is not None
            return backend.question_open(self.native_ref)
        return True


@dataclass
class BackendRetirement:
    """One original resource and the bounded native cards its owner ended."""

    backend: HarnessRun
    task: asyncio.Task[None]
    notifications: deque[dict[str, Any]] = field(default_factory=deque)
    audience: str | None = None
    legacy_cards_reason: str | None = None


@dataclass
class ActiveRun:
    """The session's execution resources, retained for their actual lifetimes.

    Dispatch, result selection, question admission and backend retirement end
    separately. Replacing a request never drops a held or retiring handle.
    Identities come from the existing request, settlement, attempt and backend.
    """

    request: SessionRequest | None = None
    # Preparation snapshots retain only the source, not the live request.
    captured_source: str | None = None
    # Selected before backend initialization and retained for terminal identity.
    settlement: _Settlement | None = None
    backend: HarnessRun | None = field(default=None, repr=False)
    # The reaper's clock only applies while a finished process is held.
    held_since: float | None = None
    # A later claim can end before it ever binds this host.
    held_settlement: _Settlement | None = field(default=None, repr=False)
    retirements: dict[int, BackendRetirement] = field(default_factory=dict, repr=False)
    # Question admission closes before the settlement loses its last attempt.
    question_attempt_id: str | None = None
    thinking_previews: dict[str | None, ThinkingPreview] = field(default_factory=dict, repr=False)
    root_text: RootTextStream = field(default_factory=RootTextStream, repr=False)
    question_clock: AttemptClock | None = field(default=None, repr=False)
    idle_warning: IdleWarning | None = None
    knowledge_context: KnowledgeContext | None = None
    wiki_task_id: str | None = None
    wiki_mode: str | None = None

    @property
    def request_source(self) -> str | None:
        return self.request.source if self.request is not None else self.captured_source

    @property
    def work_id(self) -> str | None:
        return self.settlement.work_id if self.settlement is not None else None


@dataclass
class Session:
    id: str
    name: str
    working_dir: str
    status: SessionStatus = SessionStatus.idle
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    claude_session_id: str | None = None
    credential_id: str | None = None
    # Owning agent (agent-refactor.md). agent_id is required for any session
    # created post-refactor; left optional on the dataclass so legacy
    # in-memory construction paths don't break mid-migration.
    agent_id: str | None = None
    # Who created this session: 'user' | 'schedule' | 'delegation' | 'fork' |
    # 'application' | 'app'. Scheduler fires auto-archive on idle (§5.6); user
    # sessions
    # persist. 'delegation' sessions auto-archive on idle too — they're a
    # transient child spawned by an agent-to-agent ask_agent call
    # (agent-collaboration.md §5.2).
    origin: str = "user"
    # Which AI backend drives this session ('claude-code' | 'codex').
    backend: str = "claude-code"
    defaults_source: SessionDefaultsSource = "agent"
    configuration_version: int = 0
    # Each missing override follows the saved default source.
    model: str | None = None
    reasoning_effort: str | None = None
    service_tier: str | None = None
    context_state: ContextState | None = None
    # Who owns this conversation (multi-tenancy.md §5). Denormalised from the
    # agent on purpose: `agent_id` is nullable, and the WebSocket fan-out has
    # to route by owner on every frame.
    user_id: str | None = None
    # Agent-to-agent: parent session that spawned this delegation, or None
    # for every non-delegation session. Used by the delegation listener to
    # route replies/questions/errors back to the parent and by guards to
    # walk the caller chain (cycle + depth). (agent-collaboration.md §4.1)
    parent_session_id: str | None = None
    # The original delegation prompt, kept verbatim for UI display on
    # delegation sessions. NULL elsewhere.
    delegation_request: str | None = None
    # The application that owns this session — its build session, or a
    # conversation the running app is holding with an agent (origin='app').
    # NULL on every ordinary session. (app-agent-access.md §3)
    app_id: str | None = None
    # Live sub-agent runs, keyed by the tool call that spawned them
    # (native-subagents.md §4). Broadcast-only state: the durable record is
    # the Task / collab tool call already in the transcript, so this exists
    # to keep a card alive across a browser reload, not across a restart.
    _subagents: dict[str | tuple[str, str, str, str | None], Any] = field(default_factory=dict, repr=False)
    _subagent_hosts: dict[str | tuple[str, str, str, str | None], str] = field(default_factory=dict, repr=False)
    # Session tree-rewind / fork (session-rewind.md §4). All NULL/False
    # on non-fork sessions. fork_metadata / fork_revert_record hold raw JSON
    # strings (parsed lazily); fork_status drives crash recovery.
    forked_from_session_id: str | None = None
    fork_after_seq: int | None = None
    fork_needs_replay: bool = False
    _pending_input_history: PendingInputHistory | None = None
    fork_metadata: str | None = None
    fork_revert_record: str | None = None
    fork_status: str | None = None
    rewind_binding: RewindBinding | None = None
    # Stored rows and reserved sequence numbers are deliberately separate.
    _message_count: int = field(default=0, repr=False)
    _next_message_seq: int = field(default=0, repr=False)
    _transcript_integrity: Literal["ok", "duplicate_seq"] = field(default="ok", repr=False)

    @property
    def question_target(self) -> Literal["human", "parent", "none"]:
        context = self._run.knowledge_context
        if context is None or context.interaction_policy != "unattended":
            return "human"
        if self.parent_session_id and self._run.request_source == "delegation":
            return "parent"
        return "none"

    def restore_message_state(self, count: int, next_seq: int, duplicates: int) -> None:
        self._message_count = count
        fork_floor = self.fork_after_seq + 1 if self.fork_after_seq is not None else 0
        self._next_message_seq = max(self._next_message_seq, next_seq, fork_floor)
        self._transcript_integrity = "duplicate_seq" if duplicates else "ok"
    # Set True for the lifetime of a fork-create saga against this session as
    # the PARENT (session-rewind.md §5.4). start_message() refuses while
    # set; the original owner installs and releases this lifecycle reservation.
    _forking: bool = field(default=False, repr=False)
    # Stop revokes history observation for the rest of the source reservation.
    _fork_history_source: Session | None = field(default=None, repr=False)
    _run: ActiveRun = field(default_factory=ActiveRun, repr=False)
    _deletion_task: asyncio.Task[bool] | None = field(default=None, repr=False)
    _command_receipts: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict, repr=False)
    _questions: dict[str, PendingQuestion] = field(default_factory=dict, repr=False)
    _pending_queue: list[PendingInput] = field(default_factory=list, repr=False)
    _dispatch_paused: bool = field(default=False, repr=False)
    _ticket_batch_request_id: str | None = field(default=None, repr=False)
    _ticket_return_wait: asyncio.Event | None = field(default=None, repr=False)
    _admission_closed: bool = field(default=False, repr=False)
    _archive_reservation: object | None = field(default=None, repr=False)
    _dispatch_revision: int = field(default=0, repr=False)
    _dispatch_projection: dict[str, Any] | None = field(default=None, repr=False)
    _dispatch_order: int = field(default=0, repr=False)
    _delivery_receipts: dict[str, SubmissionReceipt] = field(default_factory=dict, repr=False)
    _schedule_owns_retirement: bool = field(default=False, repr=False)
    _request_completions: dict[str, asyncio.Future[RequestCompletion]] = field(default_factory=dict, repr=False)
    _request_observations: dict[str, RequestObservation] = field(default_factory=dict, repr=False)
    _inline_requests: dict[str, list[QueuedPrompt]] = field(default_factory=dict, repr=False)
    _delivery_notice_ids: set[str] = field(default_factory=set, repr=False)
    # Steers: messages typed while THIS turn is running, to be handed to the
    # CLI mid-turn rather than queued behind the turn (inline-steering.md §8).
    # The owner captures one prepared/write operation at a time and receives
    # its result independently of the backend's stdout progress.
    _steer_queue: list[PendingInput] = field(default_factory=list, repr=False)
    # Set while a turn can still accept a steer: from the moment the stream
    # starts after the initial input completes until `result` is seen. Only
    # the owner accepts steers or changes this window.
    _steer_open: bool = field(default=False, repr=False)

    def ticket_return_change(self) -> asyncio.Event:
        """Capture the next dispatch change before checking return eligibility."""
        if self._ticket_return_wait is None:
            self._ticket_return_wait = asyncio.Event()
        return self._ticket_return_wait


class SessionRelationship:
    """The original operations that can change a session's schedule binding."""

    def __init__(self) -> None:
        self.version = 0
        self._pending: set[asyncio.Future[None]] = set()

    @contextmanager
    def changing(self) -> Iterator[Callable[[], None]]:
        phase = asyncio.get_running_loop().create_future()
        self._pending.add(phase)
        self.version += 1

        def settle() -> None:
            if not phase.done():
                self._pending.remove(phase)
                phase.set_result(None)

        try:
            yield settle
        finally:
            settle()

    async def wait_for_pending_changes(self) -> bool:
        """Report whether any operation was pending, regardless of the outcome."""
        waited = bool(self._pending)
        while self._pending:
            await asyncio.shield(next(iter(self._pending)))
        return waited


class SessionManagerBase:
    """Shared state and the broadcast bus every other slice stands on.

    Holds the session map, the subscriber list, the injected collaborators and
    the tuning constants. A mixin inherits this rather than declaring the
    attributes it borrows, so the type checker knows what it may touch — the
    lesson from the database split, where a method-only partition silently
    dropped the class constants and `Database` ended up with no `initialize`.
    """

    # ---------------------------------------------------------------- contracts
    #
    # What one slice calls on another. Declared here rather than left implicit
    # because the split makes the dependency real: `turns` in particular reaches
    # into credentials, processes, events, outcomes and questions, which is the
    # honest shape of driving a turn and worth being able to see in one place.
    #
    # Every one is overridden by the mixin that owns it — the mixins precede
    # this class in the MRO — so these bodies never run. They exist so the type
    # checker can verify the calls, which is the check that caught the database
    # split dropping its class constants.

    def _session_owner(self, session: Session) -> SessionOwner:
        raise NotImplementedError  # provided by a mixin

    def session_owner_failed(self, session_id: str) -> bool:
        raise NotImplementedError  # provided by a mixin

    def _require_session_writer(self, session: Session) -> SessionOwner | None:
        raise NotImplementedError  # provided by a mixin

    def _configuration_boundary(self, session: Session) -> AbstractAsyncContextManager[None]:
        raise NotImplementedError  # provided by a mixin

    def _session_removed(self, session: Session) -> None:
        raise NotImplementedError  # provided by a mixin

    def _forget_deleted_owners(self, session_id: str) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _join_session_owner_commands(self, session: Session, *, timeout: float | None = _BACKEND_RETIRE_TIMEOUT) -> None:
        raise NotImplementedError  # provided by a mixin

    async def close_session_owners(self, deadline: float | None = None) -> None:
        raise NotImplementedError  # provided by a mixin

    async def join_browser_restorations(self) -> None:
        raise NotImplementedError  # provided by a mixin

    async def join_mcp_question_calls(self) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _blit_attachments_to_descendant_forks(self, session_id: str) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _fork_attachment_source(self, session_id: str, attachment_id: str, *, user_id: str) -> Path | None:
        raise NotImplementedError  # provided by a mixin

    async def require_active_agent(self, agent_id: str | None) -> None:
        raise NotImplementedError

    async def _owner_extra_roots(self, user_id: str | None) -> list[str]:
        raise NotImplementedError

    async def _create_session(self, agent_id: str | None, *, origin: str = "user", persist: bool = True) -> Session:
        raise NotImplementedError

    def agent_operation(self, agent_id: str | None, *, creates_session: bool = True,
                        wait_for_lifecycle: bool = True) -> AbstractAsyncContextManager[None]:
        raise NotImplementedError

    async def _run_agent_operation[T](
        self, agent_id: str | None, command: Callable[[], Awaitable[T]], *, creates_session: bool = True,
        wait_for_lifecycle: bool = True,
    ) -> T:
        raise NotImplementedError

    def _own_task(self, task: asyncio.Task[Any]) -> None:
        raise NotImplementedError

    def session_is_executing(self, session: Session) -> bool:
        raise NotImplementedError

    async def await_session_execution(self, session_id: str, *, timeout: float | None = None) -> None:
        raise NotImplementedError


    async def _retire_backend(self, session: Session, backend: HarnessRun, *, reason: str = "process_ended") -> asyncio.Task[None]:
        raise NotImplementedError

    async def _await_backend_retirement(self, session: Session, *, timeout: float | None = None) -> None:
        raise NotImplementedError

    async def cancel_request(
        self, session_id: str, request_id: str, *, cause: Literal["user", "shutdown"] = "user",
        schedule_fire: ScheduleFire | None = None,
    ) -> bool:
        raise NotImplementedError


    async def drain_turns(self, timeout: float = 5.0) -> int:
        raise NotImplementedError  # provided by a mixin

    async def drain_turns_until(self, deadline: float) -> int:
        raise NotImplementedError  # provided by a mixin

    def dispatch_snapshot(self, session_id: str) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    def has_pending_question(self, session_id: str, question_id: str) -> bool:
        raise NotImplementedError  # provided by a mixin

    def get_pending_questions(self, session_id: str) -> tuple[PendingQuestion, ...]:
        raise NotImplementedError  # provided by a mixin

    async def resume_dispatch(self, session_id: str, *, resume_queue: bool = True) -> bool:
        raise NotImplementedError  # provided by a mixin

    async def _record_native_question(
        self, session: Session, question_id: str, questions: list[dict[str, Any]], *, attempt_id: str,
    ) -> PendingQuestion | None:
        raise NotImplementedError

    async def _enforce_held_cap(self, *, keep_session_id: str | None = None) -> int:
        raise NotImplementedError  # provided by a mixin

    @staticmethod
    def _event_to_message_content(event: HarnessEvent) -> MessageContent | None:
        raise NotImplementedError  # provided by a mixin

    @staticmethod
    def _event_to_ws_message(session_id: str, event: HarnessEvent) -> dict[str, Any] | None:
        raise NotImplementedError  # provided by a mixin

    @staticmethod
    def _tag_persisted(
        event: dict[str, Any], seq: int | None, msg: MessageContent
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    def _flush_text_deltas(
        self, session_id: str, buf: list[str], metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        raise NotImplementedError  # provided by a mixin

    def _forget_backend(self, session: Session, expected: HarnessRun | None = None, *, reason: str = "process_ended",
                        defer_legacy_cards: bool = False) -> list[dict[str, Any]]:
        raise NotImplementedError  # provided by a mixin

    def _interrupt_legacy_subagents(self, session: Session, reason: str, *, host: str | None = None) -> list[dict[str, Any]]:
        raise NotImplementedError  # provided by a mixin

    async def _load_agent(self, session: Session) -> dict[str, Any] | None:
        raise NotImplementedError  # provided by a mixin

    async def capture_request_configuration(
        self, context: Session, *, tools: ToolGrant | None = None,
    ) -> tuple[Session, dict[str, Any] | None]:
        raise NotImplementedError  # provided by a mixin

    async def _accept_context(self, session: Session, attempt: _Attempt, event: HarnessEvent) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _reset_context_owned(self, session: Session) -> None:
        raise NotImplementedError  # provided by a mixin

    def wake_contexts(self, agent_id: str | None, user_id: str | None) -> None:
        raise NotImplementedError  # provided by a mixin

    def _make_run(
        self,
        session: Session,
        agent: dict[str, Any] | None = None,
        connectors: list[tuple[Any, Any]] | None = None,
    ) -> HarnessRun:
        raise NotImplementedError  # provided by a mixin

    def _run_config(self, session: Session, agent: dict[str, Any] | None = None,
                    connectors: list[tuple[Any, Any]] | None = None) -> RunConfig:
        raise NotImplementedError  # provided by a mixin

    async def drain_credential_refreshes(self) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _persist_message(
        self,
        session: Session,
        msg: MessageContent,
        *,
        git_head: str | None = None,
        git_status_clean: bool | None = None,
        git_ignored_baseline: str | None = None,
    ) -> int | None:
        raise NotImplementedError  # provided by a mixin

    @staticmethod
    def _record_subagent(session: Session, update: Any, *, host: str | None = None) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _recover_incomplete_forks(self) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _resolve_credential(
        self, session: Session, agent: dict[str, Any] | None, harness
    ) -> HarnessCredential | None:
        raise NotImplementedError  # provided by a mixin

    async def read_credential_for_validation(self, cred_id: str | None, *, backend: str,
                                             user_id: str | None) -> HarnessCredential | None:
        raise NotImplementedError  # provided by a mixin

    async def prepare_schedule_credential(
        self, cred_id: str | None, *, backend: str, user_id: str | None,
    ) -> tuple[CredentialUse | None, Callable[[], None]]:
        raise NotImplementedError  # provided by a mixin

    async def _load_connectors(self, agent: dict[str, Any] | None) -> list[tuple[Any, Any]]:
        raise NotImplementedError  # provided by a mixin




    async def _surface_auth_expiry(
        self, session: Session, *, cred_id: str | None, backend: str,
        use: CredentialUse | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_stale_session(
        self, session: Session, *, backend: str, replayed: int = 0, omitted: int = 0
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_transient_exhausted(
        self, session: Session, *, backend: str, attempts: int
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_transient_retry(
        self, session: Session, *, attempt: int, max_attempts: int, delay: float
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _recovery_frame(
        self, session: Session, *, code: str, message: str,
        phase: Literal["diagnostic", "retrying", "recovered"] = "retrying",
        attempt: int | None = None, maximum: int | None = None,
        delay: float | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_turn_timeout(
        self, session: Session, *, reason: WatchdogReason, limit: int, backend: str, retries: int = 0,
        idle_policy_source: IdlePolicySource | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def _surface_idle_retry(
        self, session: Session, *, limit: int, attempt: int, max_attempts: int
    ) -> dict[str, Any]:
        raise NotImplementedError  # provided by a mixin

    async def auto_archive_scheduled_session(
        self, session_id: str, *, expected_session: Session | None = None, release_notice: asyncio.Future[None] | None = None,
    ) -> bool:
        raise NotImplementedError  # provided by a mixin

    async def _restore_task_return(
        self, owned: OwnedTaskContext | None, *, session_id: str, work_id: str | None,
        wait_for_lifecycle: bool = True,
    ) -> tuple[Session, KnowledgeContext] | None:
        raise NotImplementedError  # provided by lifecycle

    def _require_task_return(self, owned: OwnedTaskContext, session_id: str, user_id: str | None) -> None:
        raise NotImplementedError  # provided by lifecycle

    async def _task_return_eligibility(
        self, owned: OwnedTaskContext | None, *, session_id: str, work_id: str | None,
        on_agent_bound: Callable[[str | None], None] | None = None,
    ) -> tuple[str | None, KnowledgeContext] | ReturnRefused:
        raise NotImplementedError  # provided by lifecycle

    async def admit_return(
        self, target: ReturnTarget, *, prepare: Callable[[], Awaitable[ReturnBody | ReturnSkipped]],
        wait_for_lifecycle: bool = True, before_submit: Callable[[], None] | None = None,
    ) -> ReturnAdmission:
        raise NotImplementedError  # provided by turns

    def _session_dispatch_snapshot(self, session: Session) -> dict[str, Any]:
        raise NotImplementedError  # provided by turns

    def _session_relationship(self, session_id: str) -> SessionRelationship:
        relationship = self._session_relationships.get(session_id)
        if relationship is None:
            relationship = self._session_relationships[session_id] = SessionRelationship()
        return relationship

    async def _archive_original(
        self, session: Session, *, replace: bool = False, successor: Session | None = None,
        only_request_id: str | None = None, automatic: bool = False,
        release_notice: asyncio.Future[None] | None = None,
        settle_relationship: Callable[[], None] | None = None,
    ) -> tuple[bool, Session | None]:
        raise NotImplementedError  # provided by lifecycle

    async def _release_session_reservation(self, owner: SessionOwner, command: ReleaseArchive | ReserveFork) -> None:
        raise NotImplementedError  # provided by a mixin

    async def _failed_owner_retirement(self, owner: SessionOwner) -> asyncio.Task[None] | None:
        raise NotImplementedError  # provided by ownership

    def has_unretired_writer(self, session_id: str) -> bool:
        raise NotImplementedError  # provided by ownership

    async def interrupt(self, session_id: str) -> bool:
        raise NotImplementedError  # provided by a mixin

    async def resolve_credential_by_id(
        self,
        cred_id: str | None,
        *,
        backend: str,
        context: str = "",
        require_auth: bool = True,
        user_id: str | None = None,
    ) -> HarnessCredential | None:
        raise NotImplementedError  # provided by a mixin

    _AUTO_ARCHIVE_ORIGINS = ("schedule",)
    _AUTO_ARCHIVE_ELIGIBLE = ("schedule", "delegation")
    _MAX_RECOVERY_ATTEMPTS = 1
    _MAX_TRANSIENT_RETRIES = 2
    _TRANSIENT_RETRY_BASE_DELAY = 1.0  # seconds; doubles each attempt
    _OAUTH_REFRESH_LEEWAY_SEC = 300
    _BACKEND_DISPLAY = {"claude-code": "Claude Code", "codex": "Codex", "antigravity-cli": "Antigravity"}
    AUTO_ANSWER_TEXT = (
        "The question expired without a user answer. No choice or new authorization was received. "
        "Continue only where existing facts, authorization and agreed defaults already permit it. "
        "For steps that depend on this missing decision, stop and report the completed work and the decision needed."
    )

    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self._recovered_copy_deliveries: list[tuple[Session, dict[str, Any]]] = []
        self._session_owners: dict[int, SessionOwner] = {}
        self._application_manager: ApplicationManager | None = None
        # Serialize archive/restoration without retaining historical sessions.
        # A single permit stays reserved while a woken waiter is resuming.
        # Non-queuing returns must treat that interval as busy too.
        self._session_lifecycle_locks: weakref.WeakValueDictionary[str, asyncio.BoundedSemaphore] = weakref.WeakValueDictionary()
        # A pending permanent deletion can outlive its original live Session.
        self._session_deletion_preflights: dict[str, asyncio.Event] = {}
        # Serialize planning through allocation of the shared fork parent.
        self._fork_allocation_locks: weakref.WeakValueDictionary[str | None, asyncio.Lock] = weakref.WeakValueDictionary()
        self._git_writer_scope: GitWriterScope | None = None
        # The phase survives live-instance replacement while an operation or fire observes it.
        self._session_relationships: weakref.WeakValueDictionary[str, SessionRelationship] = weakref.WeakValueDictionary()
        # Archived sessions need their original audience even if a post-commit hook fails.
        self._archived_deletions: dict[str, tuple[str, asyncio.Task[bool]]] = {}
        # Carry Stop and dispatch ordering to the next live owner in this
        # service generation. No input or execution is retained here.
        self._archived_dispatch: dict[str, tuple[bool, int, int]] = {}
        self._unavailable_rewind_archives: set[str] = set()
        self._dispatch_generation = uuid.uuid4().hex
        self._retired_dispatch_generations: frozenset[str] = frozenset()
        # Only browser restoration identities survive their original task.
        self._browser_restorations: dict[str, RestoreOperation] = {}
        self._restore_counts: Counter[str | None] = Counter()
        self._active_browser_restorations: dict[tuple[str | None, str], str] = {}
        self._restore_previous_writers_retired = False
        self._admission_closed = False
        self._return_shutdown = asyncio.Event()
        self._input_state: Literal["uninitialized", "initializing", "ready", "failed"] = "uninitialized"
        self._owned_tasks: set[asyncio.Task[Any]] = set()
        # Only external notification waits may be cancelled at shutdown.
        # Coordinators and any started lifecycle effects stay in _owned_tasks.
        self._notification_tasks: set[asyncio.Task[None]] = set()
        # Resolution owns refresh through provider completion and conditional writeback.
        self._credential_refreshes: dict[tuple[str | None, str], asyncio.Task[HarnessCredential | None]] = {}
        self._credential_refresh_closed = False
        self._agent_lifecycle_lock = asyncio.BoundedSemaphore(1)
        self._agent_restore_lock = asyncio.Lock()
        self._wiki_dispatch_locks: dict[str | None, asyncio.Lock] = {}
        self._closed_agents: set[str] = set()
        # Model previews and independent returns observe the same Agent seal.
        self._agent_admissions: weakref.WeakValueDictionary[str | None, asyncio.Event] = weakref.WeakValueDictionary()
        self._agent_bindings: dict[str, set[Future[None]]] = {}
        self._agent_operations: dict[str | None, set[asyncio.Future[None]]] = {}
        self._agent_lifecycle_tasks: dict[str, tuple[Literal["archive", "restore", "delete"],
                                                    asyncio.Task[dict[str, Any]], str | None]] = {}
        # Audience and delivery responsibility are independent registration facts.
        self._broadcast_callbacks: dict[str, tuple[Callable, str | None, bool, bool]] = {}
        # Business observers receive the same completion value as the receipt;
        # subscriber delivery is an independent fact in that value.
        self._completion_callbacks: dict[str, Callable[[str, RequestCompletion], Coroutine[Any, Any, None]]] = {}
        self.completion_storage_admission = DatabaseLockAdmission()
        self.db: Database | None = None
        # Background task that drops idle held CLI processes.
        self._reaper_task: asyncio.Task[None] | None = None
        # Wired in by main.py once the manager is constructed. Kept as
        # an opaque object — we only call `.fire(event)` on it — so the
        # session manager doesn't take a hard dependency on the
        # notifiers package's import surface.
        self._notifier_manager: Any = None
        # Likewise wired in by main.py — the ScheduleRunner suspends/restores
        # agent-owned triggers with the agent's lifecycle.
        self._schedule_runner: Any = None

    def set_notifier_manager(self, mgr: Any) -> None:
        self._notifier_manager = mgr

    def set_schedule_runner(self, runner: Any) -> None:
        self._schedule_runner = runner

    async def _settle_rewind_restore(
        self, db: Database, session_id: str, target: RestoreTarget, marker: str | bool,
    ) -> str:
        """Settle the original operation before projecting a restored session."""

        def require_directory() -> None:
            require_rewind_worktree(target.working_dir, target.binding)

        try:
            metadata = await self._retry_rewind_restore(lambda: db.settle_bound_archive_restore(
                session_id, marker, archived=False, target=target, require_current_directory=require_directory,
            ))
        except (WorktreeChanged, ApplicationDeleting):
            await self._retry_rewind_restore(lambda: db.settle_bound_archive_restore(
                session_id, marker, archived=True, target=target,
            ))
            raise
        if metadata is None:
            raise SessionAdmissionClosed("The original archive restore was superseded")
        return metadata

    async def _retry_rewind_restore[T](self, operation: Callable[[], Awaitable[T]]) -> T:
        while True:
            try:
                return await operation()
            except DatabaseBusy:
                await asyncio.sleep(0.05)

    async def initialize(self, db: Database, *, previous_writers_retired: bool = False,
                         git_writer_scope: GitWriterScope | None = None,
                         defer_copy_delivery: bool = False) -> None:
        if self._input_state == "initializing":
            raise RuntimeError("SessionManager initialization is already in progress")
        self._input_state = "initializing"
        self._admission_closed = False
        self._return_shutdown = asyncio.Event()
        self.completion_storage_admission = DatabaseLockAdmission()
        self._git_writer_scope = git_writer_scope
        try:
            await self._initialize_storage(db, previous_writers_retired=previous_writers_retired)
            if not defer_copy_delivery:
                self.admit_recovered_copies()
        except BaseException:
            self._input_state = "failed"
            raise
        self._input_state = "ready"

    def admit_recovered_copies(self) -> None:
        """Admit recovered copies synchronously without recording early delivery."""
        for session, metadata in self._recovered_copy_deliveries:
            try:
                require_saved_copy(session.working_dir, session.user_id, session.id, metadata)
            except ForkDirectoryError as error:
                # A committed ready row may already have been observed. An
                # uncertain binding can withhold admission, never authorize cleanup.
                logger.warning("fork %s: retained copy awaiting delivery: %s", session.id, error)
                continue
            self.sessions[session.id] = session
        self._recovered_copy_deliveries.clear()

    def input_database(self) -> Database:
        """Only completed initialization/recovery authorizes input operations."""
        from ..submission_models import InputAdmissionNotReady

        if self._input_state != "ready":
            raise InputAdmissionNotReady(self._input_state)
        if self.db is None:
            raise InputAdmissionNotReady("failed")
        self.db.health.require_healthy()
        return self.db

    def session_deleting(self, session_id: str) -> bool:
        session = self.sessions.get(session_id)
        return session._deletion_task is not None if session is not None else session_id in self._archived_deletions

    async def _initialize_storage(self, db: Database, *, previous_writers_retired: bool) -> None:
        await self.join_browser_restorations()
        await self.drain_credential_refreshes()
        self._credential_refresh_closed = False
        if self._session_owners:
            await self.close_session_owners()
            self._session_owners.clear()
        if self.db is not db:
            # Lifespan binds a new runner after initialization. Retirement
            # must never query a runner that still owns an earlier database.
            self._schedule_runner = None
            self._archived_deletions.clear()
        self._agent_lifecycle_lock = asyncio.BoundedSemaphore(1)
        self._agent_restore_lock = asyncio.Lock()
        self._closed_agents.clear()
        for admission in self._agent_admissions.values():
            admission.set()
        self._agent_admissions.clear()
        self._wiki_dispatch_locks.clear()
        for bindings in self._agent_bindings.values():
            for binding in bindings:
                binding.cancel()
        self._agent_bindings.clear()
        self._agent_operations.clear()
        self._agent_lifecycle_tasks.clear()
        self._archived_dispatch.clear()
        self._unavailable_rewind_archives.clear()
        self.db = db
        self._dispatch_generation = uuid.uuid4().hex
        self._browser_restorations.clear()
        self._restore_counts.clear()
        self._active_browser_restorations.clear()
        self._restore_previous_writers_retired = previous_writers_retired
        self._retired_dispatch_generations = frozenset()
        await db.verify_ticket_acceptance_limits()
        previous_generations = await db.recover_client_submissions(previous_writers_retired=previous_writers_retired)
        # Only the verified startup boundary can prove retirement of these
        # pre-existing generations. Current work always retains its Owner and
        # exact resources; later unknown inputs cannot inherit this proof.
        if previous_writers_retired:
            self._retired_dispatch_generations = previous_generations
        # Turns in flight unwind before this connection does (see
        # `drain_turns`). Registered here rather than in the lifespan so a test
        # that builds its own manager gets it too — which is where the hang it
        # prevents actually showed up.
        db.add_drain_hook(self.close_session_owners)
        db.add_drain_hook(self.drain_turns_until)
        db.add_close_hook(self.drain_credential_refreshes)
        self._recovered_copy_deliveries.clear()
        # Resolve incomplete forks before registering executable sessions.
        await self._recover_incomplete_forks()
        rows = await db.load_sessions()
        for row in rows:
            session = _session_from_row(row)
            if session.fork_status not in {None, "ready"}:
                self.sessions.pop(session.id, None)
                continue
            if session.context_state is not None:
                from ..context_models import align_context
                from .context import read_session_context_target

                async with db.configuration_lock:
                    target = await read_session_context_target(db, session)
                    state = align_context(session.context_state, target) if target is not None else session.context_state
                    if state != session.context_state:
                        await db.update_session_field(session.id, context_state=state.model_dump_json() if state else None)
                        session.context_state = state
            try:
                await db.require_application_session_writable(session.id)
            except ApplicationDeleting:
                session._admission_closed = True
            session.restore_message_state(*await db.message_sequence_state(session.id))
            if session.fork_status == "ready" and (session.fork_metadata or session.rewind_binding):
                try:
                    metadata = json.loads(row["fork_metadata"] or "{}")
                except json.JSONDecodeError:
                    metadata = None
                if isinstance(metadata, dict):
                    marker = rewind_restore_marker(metadata)
                    try:
                        if marker is None:
                            require_rewind_worktree(session.working_dir, session.rewind_binding)
                        elif session._admission_closed:
                            # Application deletion will settle this before publication.
                            self.sessions.pop(session.id, None)
                            continue
                        else:
                            restore_target = RestoreTarget.from_row(row)
                            settled = await self._settle_rewind_restore(db, session.id, restore_target, marker)
                            try:
                                require_rewind_worktree(session.working_dir, session.rewind_binding)
                            except WorktreeChanged:
                                await self._retry_rewind_restore(
                                    partial(db.rearchive_confirmed_bound_restore, session.id, settled, restore_target),
                                )
                                raise
                            session.fork_metadata = settled
                    except (WorktreeChanged, ApplicationDeleting, SessionAdmissionClosed):
                        self.sessions.pop(session.id, None)
                        if marker is None:
                            self._unavailable_rewind_archives.add(session.id)
                        continue
                    if metadata.get("copy_delivery_pending") is True and not await db.full_copy_has_admitted_input(session.id):
                        self.sessions.pop(session.id, None)
                        self._recovered_copy_deliveries.append((session, metadata))
                        continue
            self.sessions[session.id] = session
        logger.info("Loaded %d sessions from database", len(rows))

    def on_broadcast(
        self, key: str, callback: Callable, user_id: str | None = None, *, required: bool = False, browser: bool = False,
    ) -> None:
        """Subscribe to the bus.

        `user_id=None` means *internal*: the delegation manager, the
        application manager and the notifier all need every frame, because
        their job is to react to other people's sessions on the server's
        behalf. A browser connection passes its account and sees only that
        account's frames (multi-tenancy.md §7).

        Required business consumers participate in publication completion;
        observer failures are logged without invalidating another consumer.
        Browser callbacks also receive the original dispatch warning source.
        """
        self._broadcast_callbacks[key] = (callback, user_id, required, browser)

    def remove_broadcast(self, key: str) -> None:
        self._broadcast_callbacks.pop(key, None)

    def on_request_complete(self, key: str, callback: Callable[[str, RequestCompletion], Coroutine[Any, Any, None]]) -> None:
        self._completion_callbacks[key] = callback

    def remove_request_complete(self, key: str) -> None:
        self._completion_callbacks.pop(key, None)

    def _audience(self, message: dict, user_id: str | None) -> str | None:
        """Whose frame this is, or None for one that belongs to the install.

        Told explicitly when the caller knows (an agent, application or
        schedule owner), otherwise derived from the session the frame is about.
        A frame with neither goes to everyone (used only for install-wide
        events or single-user mode before accounts exist).
        """
        if user_id is not None:
            return user_id
        sid = message.get("session_id") or message.get("old_session_id")
        if isinstance(sid, str):
            session = self.sessions.get(sid)
            if session is not None:
                return session.user_id
        return None

    async def _broadcast(
        self, message: dict, *, user_id: str | None = None,
        format_error: Callable[[BaseException], str] | None = None,
        wrap_required_cancellation: bool = False,
        warning_source: DispatchClearance | None = None,
    ) -> None:
        """Deliver to the subscribers entitled to see it.

        Callers that combine ordinary failures can wrap a required subscriber's
        own cancellation while retaining its cause. Task cancellation still propagates.

        Before accounts this was a fan-out to every callback, which with
        accounts would stream one person's assistant text into another
        person's browser — the quietest possible way to get multi-tenancy
        wrong, since nothing errors and both tabs look plausible.
        """
        audience = self._audience(message, user_id)
        sid = message.get("session_id") or message.get("old_session_id")
        for cb, subscriber, required, browser in list(self._broadcast_callbacks.values()):
            if subscriber is not None and audience is None and isinstance(sid, str):
                # An await in an earlier callback can cross account adoption.
                # Unknown session ownership never becomes install-wide access.
                audience = self._audience(message, user_id)
                if audience is None and self.db and await self.db.count_users() > 0:
                    audience = await self.db.get_session_owner(sid)
                    if audience is None:
                        continue
            if subscriber is not None and audience is not None and subscriber != audience:
                continue
            caller = asyncio.current_task()
            cancellations = caller.cancelling() if caller is not None else 0
            try:
                # A callback may retain or edit nested fields. Keep both the
                # original publication and later subscribers independent.
                payload = deepcopy(message)
                if browser:
                    await cb(payload, warning_source=warning_source)
                else:
                    await cb(payload)
            except (asyncio.CancelledError, Exception) as error:
                # A subscriber's cancellation is a delivery fact. A new cancel
                # of the task invoking this bus still belongs to its original
                # operation, not the observer.
                is_cancellation = isinstance(error, asyncio.CancelledError)
                if is_cancellation and caller is not None and caller.cancelling() > cancellations:
                    raise
                if required:
                    if wrap_required_cancellation and is_cancellation:
                        raise RuntimeError("Required broadcast subscriber cancelled") from error
                    raise
                else:
                    detail = (format_error(error) if format_error is not None else
                              exception_diagnostic(error, secrets=(settings.auth_token,)))
                    logger.error("Broadcast observer error\n%s", detail)

    def list_sessions(self, user_id: str | None = None) -> list[Session]:
        """Every live session, or only one account's (multi-tenancy.md §5).

        `user_id=None` means "no scoping asked for", which is what the
        background paths want — the scheduler firing everyone's jobs, the
        delegation manager walking a chain, the recovery sweeps at boot. A
        *request* must always pass one, and `deps.Ctx` is what makes that the
        path of least resistance rather than a thing to remember.
        """
        rows = list(self.sessions.values())
        if user_id is None:
            return rows
        return [s for s in rows if s.user_id == user_id]

    async def session_belongs_to(
        self, session_id: str, user_id: str | None
    ) -> bool:
        """Does this account own the session — live or archived?

        For the routes that deliberately serve an archived session: an
        attachment's thumbnail has to keep rendering after the conversation is
        put away, so they cannot resolve ownership through the in-memory map
        alone. `user_id=None` is the pre-accounts install, where nobody owns
        anything and everybody who got past `verify_token` is the operator.
        """
        if user_id is None:
            return True
        if self.get_session(session_id, user_id) is not None:
            return True
        binding = await self.input_database().get_session_binding(session_id)
        return binding is not None and binding["user_id"] == user_id

    def get_session(
        self, session_id: str, user_id: str | None = None
    ) -> Session | None:
        """One session, or None — including when it exists but belongs to
        someone else, which a caller must not be able to tell apart from
        "no such session"."""
        session = self.sessions.get(session_id)
        if session is None:
            return None
        if user_id is not None and session.user_id != user_id:
            return None
        return session

    def _start_idle_delivery(self, original: Session, captured: Session, resources: asyncio.Task[Any], *, notify: bool) -> None:
        auto_archive = captured.origin in self._AUTO_ARCHIVE_ORIGINS and not original._schedule_owns_retirement
        if not auto_archive and (not notify or self._notifier_manager is None):
            return
        async def deliver() -> None:
            # Ownership is registered before this first await, including when
            # shutdown begins while held-cap retirement is still pending.
            await asyncio.shield(resources)
            if self._admission_closed:
                return
            if notify and self._notifier_manager is not None:
                notification = asyncio.create_task(self._fire_session_idle_notification(captured),
                                                   name=f"session-notify-{original.id}")
                self._notification_tasks.add(notification)
                notification.add_done_callback(self._notification_tasks.discard)
                self._own_task(notification)
                try:
                    await asyncio.shield(notification)
                except asyncio.CancelledError:
                    if not notification.cancelled():
                        raise
            if not self._admission_closed and auto_archive:
                await self.auto_archive_scheduled_session(original.id, expected_session=original)

        self._own_task(asyncio.create_task(deliver(), name=f"session-idle-{original.id}"))

    async def _fire_session_idle_notification(self, session: Session) -> None:
        """Notify async targets that this session just went fully idle.

        Best-effort: any failure inside a notifier is logged by the
        manager. Skipped if no manager is wired (tests, etc.).
        """
        if self._notifier_manager is None or session._dispatch_paused or session._pending_queue:
            return
        try:
            from ..notifiers import NotifierEvent

            await self._notifier_manager.fire(
                NotifierEvent(
                    type="session_idle",
                    title=session.name or "Session idle",
                    message=(
                        f"Session '{session.name}' finished its work and is idle."
                    ),
                    session_id=session.id,
                    session_name=session.name,
                ),
                session.user_id,
            )
        except Exception:
            logger.exception(
                "notifier_manager.fire raised for session %s", session.id
            )




def _split_tool_list(raw: str | None) -> list[str] | None:
    """Parse an agent's newline-separated tool/MCP name list.

    Empty / whitespace-only → None (meaning "no restriction" for allow,
    "nothing extra" for deny). Order preserved, blanks dropped.
    """
    if not raw:
        return None
    items = [line.strip() for line in raw.splitlines() if line.strip()]
    return items or None


def _augment_prompt_with_attachments(prompt: str, paths: list[str]) -> str:
    """Prepend an `<attachments>` block listing absolute paths.

    The agent (Claude Code, Codex, anything with a Read tool) sees the
    paths in its input and can open them on demand. Format kept terse
    and obvious — one path per line so the model doesn't have to parse
    anything clever.
    """
    if not paths:
        return prompt
    lines = ["<attachments>"]
    lines.extend(f"- {p}" for p in paths)
    lines.append("</attachments>")
    lines.append("")
    lines.append(prompt)
    return "\n".join(lines)


# Singleton
