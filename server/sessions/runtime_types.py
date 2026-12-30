"""Concrete execution evidence and command errors, without manager dependencies."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from ..config import settings
from ..context_models import ContextBinding
from ..db.transaction import CommitReceipt
from ..harness import Harness, HarnessCredential, HarnessEvent, HarnessRun
from ..harness.events import FailureClassification
from ..models import (
    AttemptActivity,
    IdlePolicySource,
    MessageContent,
    RuntimeMetadata,
    TurnOutcome,
    WatchdogReason,
)
from ..runtime_records import NativeResponseFact
from ..session_operations import OperationKind
from .native_commands import AcpCommandRecording

if TYPE_CHECKING:
    from ..harness.profile import RuntimeProfile
    from ..harness.run import AttemptSeal
    from .mcp_questions import InputCleanup
    from .owner_questions import QuestionNotification


WorkPhase = Literal[
    "queued", "queued_quota", "queued_paused", "queued_busy", "starting",
    "executing", "waiting_answer", "finishing",
]


@dataclass
class _Settlement:
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    work_id: str | None = None
    attempt_id: str | None = None
    activity: AttemptActivity | None = None
    protocol_issues: dict[str, int] = field(default_factory=dict)
    protocol_locations: list[dict[str, Any]] = field(default_factory=list)
    native_responses: dict[str, list[NativeResponseFact]] = field(default_factory=dict)
    started_at: float | None = None
    request_backend: str | None = None
    outcome_offered: bool = False
    terminal_insert_rejected: bool = False
    withdrawal: CommitReceipt = field(default_factory=CommitReceipt)
    overall_limit: int = 0
    # Per-logical-turn retry budgets, also captured in the terminal outcome.
    recovery: dict[str, int] = field(default_factory=lambda: {
        "transient": 0, "idle": 0, "stale_session": 0, "premature_exit": 0,
    })
    cost: float | None = None
    outcome: TurnOutcome | None = None
    recording_state: Literal["selected", "committed", "failed"] = "selected"
    stored: MessageContent | None = None
    seq: int | None = None
    event: dict[str, Any] | None = None
    answer_promotions: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Original notification resources can outlive the question attempt/record.
    question_prefix: tuple[QuestionNotification, ...] = ()
    interruption_cause: Literal["user", "shutdown"] | None = None
    conversation_opening_unsent: bool = False

    @property
    def overall_deadline(self) -> float | None:
        if self.started_at is not None and self.overall_limit > 0:
            return self.started_at + self.overall_limit
        return None

    def overall_expired_at(self, when: float) -> bool:
        deadline = self.overall_deadline
        return deadline is not None and when >= deadline

    def request_interruption(self, cause: Literal["user", "shutdown"]) -> None:
        if self.outcome is None and self.interruption_cause is None:
            self.interruption_cause = cause

    def interruption(self) -> tuple[str, str]:
        if self.interruption_cause == "shutdown":
            return "(interrupted by service shutdown)", "service_shutdown"
        return "(interrupted by user)", "interrupted"


@dataclass(frozen=True)
class IdlePolicy:
    hard: int
    soft: int | None
    source: IdlePolicySource
    global_below_profile: bool

    @classmethod
    def capture(cls, profile: RuntimeProfile) -> IdlePolicy:
        overrides = settings.turn_idle_timeout_by_backend
        source: IdlePolicySource
        if profile.backend in overrides:
            hard, source = overrides[profile.backend], "backend"
        elif settings.turn_idle_timeout_seconds is not None:
            hard, source = settings.turn_idle_timeout_seconds, "global"
        elif profile.idle_timeout_seconds is not None:
            hard, source = profile.idle_timeout_seconds, "profile"
        else:
            hard, source = 300, "default"
        soft = profile.idle_warning_seconds
        global_below_profile = (source == "global" and profile.idle_timeout_seconds is not None
                                and hard < profile.idle_timeout_seconds)
        return cls(hard, soft if soft is not None and 0 < soft < hard else None, source, global_below_profile)


@dataclass
class AttemptClock:
    """The current attempt's validated activity and original question pauses."""

    policy: IdlePolicy
    baseline: float
    last_progress: float | None = None
    last_progress_scope: str | None = None
    closure: AttemptSeal | None = None
    timeout: tuple[WatchdogReason, int] | None = None
    cancel_requested: bool = False
    waiting_questions: set[str] = field(default_factory=set)
    warned_baseline: float | None = None

    @property
    def closed_at(self) -> float | None:
        return self.closure.at if self.closure is not None else None

    @property
    def idle_deadline(self) -> float | None:
        if self.policy.hard > 0 and not self.waiting_questions:
            return self.baseline + self.policy.hard
        return None

    def idle_expired_at(self, when: float) -> bool:
        deadline = self.idle_deadline
        return deadline is not None and when >= deadline

    @property
    def warning_deadline(self) -> float | None:
        soft = self.policy.soft
        if (soft is not None and self.closed_at is None and not self.waiting_questions
                and self.warned_baseline != self.baseline):
            return self.baseline + soft
        return None

    def advance(self, at: float | None, scope: str | None) -> bool:
        now = time.monotonic()
        at = now if at is None else at
        if self.closed_at is not None or not self.baseline < at <= now or self.idle_expired_at(at):
            return False
        self.baseline = self.last_progress = at
        self.last_progress_scope = scope
        return True

    def pause(self, question_id: str) -> bool:
        if self.closed_at is not None or self.idle_expired_at(time.monotonic()):
            return False
        first = not self.waiting_questions
        self.waiting_questions.add(question_id)
        return first

    def resume(self, question_id: str) -> None:
        if self.closed_at is None and question_id in self.waiting_questions:
            self.waiting_questions.remove(question_id)
            if not self.waiting_questions:
                self.baseline = time.monotonic()

    def seal(self, closure: AttemptSeal) -> None:
        if self.closure is None:
            self.closure = closure


@dataclass
class _Attempt:
    """Owner-held evidence from one Harness invocation in a logical turn."""

    backend: HarnessRun
    # The prompt THIS invocation ran — the original on the first pass, and
    # whatever the retry decided on later ones.
    prompt: str
    # True when the process was already holding this conversation, so the
    # prompt goes in as the next message rather than a fresh invocation.
    reused: bool
    clock: AttemptClock
    attempt_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    attempt_metric_recorded: bool = False
    credential: HarnessCredential | None = None
    context_binding: ContextBinding | None = None
    context_observation_seq: int = 0
    result: HarnessEvent | None = None
    retired_answer_scope: HarnessEvent | None = None
    answer_rows: dict[int, tuple[int, RuntimeMetadata]] = field(default_factory=dict)
    acp_commands: AcpCommandRecording = field(default_factory=AcpCommandRecording)
    # Consumed by this original Owner only after the actual MCP runner exits.
    input_cleanup: list[InputCleanup] = field(default_factory=list)
    saw_tool_use: bool = False
    # Observed on this attempt, rather than inherited from an earlier request.
    conversation_id: str | None = None
    # Error notifications are diagnostic until the final result is known.
    error_code: str | None = None
    failure: FailureClassification = "unclassified"
    error_diagnostic: str = ""  # Visible error events if no terminal arrives.
    preparation_failed: bool = False
    pre_send_refusal: bool = False
    # Streaming-text coalescing (inline-steering.md §4 S1). The CLI emits one
    # delta per token; forwarding each as its own WS frame would be a frame
    # per token and a React render per token. We batch them into at most one
    # frame every _DELTA_FLUSH_SECONDS, which is still far below the threshold
    # where a human sees stepping, and flush before any non-delta event so
    # ordering with tool calls and the final block is exact.
    delta_buf: list[str] = field(default_factory=list)
    delta_metadata: dict[str, Any] | None = None
    delta_last_flush: float = 0.0
    @property
    def timeout(self) -> tuple[WatchdogReason, int] | None:
        """The deadline selected by the watchdog or original close evidence."""
        return self.clock.timeout

    def timeout_at_end(
        self, settlement: _Settlement, *, observed_at: float | None = None,
    ) -> tuple[WatchdogReason, int] | None:
        """Prefer the original seal to a later observation of stream completion."""
        if self.clock.closure is not None and self.clock.closure.source == "stop":
            return self.timeout
        closed_at = self.clock.closed_at
        ended_at = closed_at if closed_at is not None else observed_at
        if ended_at is not None and settlement.overall_expired_at(ended_at):
            return "overall", settlement.overall_limit
        if self.timeout is not None:
            return self.timeout
        if closed_at is not None and self.clock.idle_expired_at(closed_at):
            return "idle", self.clock.policy.hard
        return None

    @property
    def failed(self) -> bool:
        """A turn that errored, or ended without ever saying it was done."""
        return self.result is None or self.result.is_error

    @property
    def native_interrupted(self) -> bool:
        """Only the bound root status or its terminal result can prove interruption."""
        return (self.backend.native_terminal_status == "interrupted"
                or (self.result is not None and self.result.error_code == "native_turn_interrupted"))

    @property
    def failure_code(self) -> str | None:
        return (self.result.error_code if self.result else None) or self.error_code

    @property
    def public_failure_code(self) -> str | None:
        """Provider codes may be arbitrary strings. Only classifiers use the original."""
        code = self.failure_code
        return self.backend.format_diagnostic((code,)) if code else None

    @property
    def failure_message(self) -> str | None:
        """An accepted terminal owns the diagnostic even if it supplied no text."""
        text = self.result.content if self.result is not None else self.error_diagnostic
        return self.backend.format_diagnostic((text,)) if text else None

@dataclass
class _Turn:
    """What survives across the CLI invocations of one logical turn.

    The retry budgets and captured continuation survive individual attempts.
    """

    # The input selected for the next attempt: replay an unsubmitted
    # attempt, continue the conversation, or rebuild lost history.
    current_prompt: str
    harness: Harness
    # The effective credential id (session override, else the agent's). Used
    # to flag the right row needs_reconnect on a mid-turn 401
    # (harness-credential-reauth.md §4). None = host-default CLI auth.
    cred_id: str | None
    settlement: _Settlement
    # A conversation observed during this logical turn, usable only by a
    # protocol that supports continuation. It is not proof of safe replay.
    continuation_id: str | None = None
    operation: OperationKind = "message"


@dataclass
class _Decision:
    """What one finished CLI invocation means: stop, or run it again.

    `events` are the frames the user sees before either happens — the
    explanation for whichever it is. Returning this rather than yielding in
    place is what lets each classifier be an ordinary method instead of a
    branch inside an async generator.
    """

    retry: bool
    events: list[dict[str, Any]] = field(default_factory=list)
    # The prompt the retry runs; None keeps whatever the turn already had.
    prompt: str | None = None
    delay: float = 0.0

    @classmethod
    def stop(cls, *events: dict[str, Any]) -> _Decision:
        return cls(retry=False, events=list(events))

    @classmethod
    def again(
        cls, prompt: str, *events: dict[str, Any], delay: float = 0.0
    ) -> _Decision:
        return cls(retry=True, events=list(events), prompt=prompt, delay=delay)


class QuotaExceeded(Exception):
    """Too many turns at once for one account (multi-tenancy.md §8).

    Its own type rather than a ValueError because the router answers it with
    429 — "try again shortly" — and that is a different thing from the 400 a
    malformed request gets.
    """

    code = "quota_exceeded"


class SessionOwnerUnavailable(RuntimeError):
    """The original owner ended; its commands must not be replayed."""


class SessionMailboxFull(ValueError):
    """This command was refused before taking ownership of any effects."""

    code = "mailbox_full"


class AdmissionIntegrityError(ValueError):
    """A permanent integrity refusal before this input takes effect."""


class PreviousWriterUnconfirmed(ValueError):
    """A previous execution's writer has no confirmed exit for this session."""


class SessionAdmissionBusy(ValueError):
    """A lifecycle reservation refused input before it could take effect."""


class TicketReturnPending(SessionAdmissionBusy):
    """The same ticket may accept its return once current inputs settle."""

    def __init__(self, message: str, changed: asyncio.Event, *, since: float, settled: asyncio.Future[float]) -> None:
        super().__init__(message)
        self.changed = changed
        self.since = since
        self.settled = settled


class SessionAdmissionClosed(ValueError):
    """The original account, agent or session cannot admit new work."""
