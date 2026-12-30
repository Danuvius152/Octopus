"""Protocol operations for an owned HarnessRun.

Drivers own protocol state, never processes, leases or product conclusions.
The profile remains the authority for capabilities; the run supplies checked
I/O and owns cancellation/retirement even when its caller has gone away.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from ..session_operations import CompactResult
from .driver_host import DriverHost
from .profile import EventParser, ParseOutput, RuntimeProfile, TurnContext
from .spawn import launch_secrets

if TYPE_CHECKING:
    from ..mcp_identity import McpInputBinding
    from ..runtime_records import AcpAnswerSource, AcpInputGroup, AcpResumeExit
    from ..submission_models import AcpHistoryInstallation, AcpNativeInputEvidence
    from .driver_host import NativeReply, NativeRequest, ObservationBinding
    from .events import HarnessEvent, NativeQuestionRef, QuestionCleanupTarget

MAX_PENDING_STEERS = 8
SteeringBlock = Literal["unsupported", "resume", "restricted", "configuration_changed"]


@dataclass(frozen=True)
class ActiveTurnRef:
    connection_generation: str
    attempt_id: str
    thread_id: str
    turn_id: str


@dataclass(frozen=True)
class InputTarget:
    owner_request_id: str
    attempt_id: str
    connection_generation: str
    provider: object
    guarantee: Literal["active_turn_checked", "session_scoped"]


@dataclass(frozen=True)
class InputDispatch:
    input_id: str
    rpc_id: str | None
    state: Literal["pending", "accepted", "unknown"]
    input_group_id: str | None = None


class SteerNotAccepted(RuntimeError):
    """Proof that this input was not sent or was explicitly refused."""

    def __init__(self, message: str, *, submitted: bool = False, reason_code: str | None = None) -> None:
        super().__init__(message)
        self.submitted = submitted
        self.reason_code = reason_code


class RunDriver(ABC):
    """Per-run protocol state. No input operation implies provider acceptance."""

    input_in_argv: bool
    multiplexed = False
    retire_on_result = False
    requests_process_hold = False
    accepts_retirement_requests = False
    retire_on_incomplete_write = False
    strict_json = False
    strict_event_budget = False
    # Some JSONL runtimes also report irreversible history changes while
    # retiring. Their finite reader must outlive Stop without adopting RPC.
    retains_retirement_output = False
    closes_observations_without_exit_proof = False
    stdout_line_limit_bytes: int | None = None
    # An observation can span several RPCs while only its replay is metered.
    abort_stdout_observation: Callable[[], None] | None = None
    charge_stdout_frame: Callable[[int], None] | None = None
    history_root: str | None = None
    history_deadline: float | None = None
    requires_live_history_commit = False
    mcp_input_binding: McpInputBinding | None = None

    def __init__(self, profile: RuntimeProfile) -> None:
        self.profile = profile

    def build_argv(self, context: TurnContext) -> tuple[list[str], dict[str, Any]]:
        return self.profile.build_turn_argv(context)

    def validate_replay(self, context: TurnContext) -> None:
        """Check known input costs without I/O; argv/env are checked by Harness.

        Stream-JSON has no Codex frame budget. Its existing runtime spill and
        actual launch/write checks remain responsible for materialization.
        """
        return None

    def installed_input_history(self, *, should_stop: Callable[[], bool] | None = None) -> str | None:
        """Return the exact resumable identity only with saved opening-input proof."""
        return None

    def installed_acp_history(self) -> tuple[AcpNativeInputEvidence | None, dict[str, AcpHistoryInstallation]]:
        """Return any opening response corroborated only by this load, and verified members."""
        return None, {}

    def continue_configuration(self, previous: RunDriver) -> None:
        """Carry native-resolved defaults across an Owner-authorized recovery.

        Argv protocols already receive the request's captured configuration.
        Native protocols may resolve additional defaults during preparation.
        This operation grants no input or retry authority.
        """
        return None

    async def begin_input(self, io: DriverHost, resume_id: str | None, *, operation: Literal["message", "compact"]) -> None:
        """Register original input facts before fallible command preparation."""
        return None

    @abstractmethod
    async def start_input(self, io: DriverHost, context: TurnContext) -> None: ...

    async def start_compact(self, io: DriverHost, context: TurnContext) -> None:
        raise RuntimeError(f"{self.profile.backend} does not support native compaction")

    @property
    def compaction_available(self) -> bool:
        return self.profile.can_compact

    @property
    def compact_result(self) -> CompactResult:
        return CompactResult(effect="not_applied", reason="No native compaction was sent")

    async def send_input(self, io: DriverHost, text: str, *, input_id: str | None = None) -> str:
        raise RuntimeError(f"{self.profile.backend} does not take input on stdin")

    @property
    def can_reuse_connection(self) -> bool:
        """Whether protocol state permits another turn on this connection."""
        return True

    @property
    def held_work(self) -> tuple[ObservationBinding, object] | None:
        """Original source and lifetime of unfinished work on a retained connection."""
        return None

    @property
    def active_turn(self) -> ActiveTurnRef | None:
        return None

    @property
    def active_input_target(self) -> InputTarget | None:
        return None

    @property
    def observed_root(self) -> ActiveTurnRef | None:
        """Original accepted identity for recording; grants no execution right."""
        return None

    @property
    def native_terminal_status(self) -> str | None:
        return None

    @property
    def native_terminal_received(self) -> bool:
        return self.native_terminal_status is not None

    @property
    def native_cancel_observed(self) -> bool:
        """Whether this driver's original native attempt provides cancellation evidence."""
        return False

    def output_capacity_observation(self) -> dict[str, int]:
        return {}

    def recorded_acp_opening_response_source(self) -> AcpAnswerSource | None:
        """Identify the recorded overlapping opening independently of the group reply."""
        return None

    def recorded_acp_input_group(self, owner_session_id: str, *, observations_complete: bool) -> AcpInputGroup | None:
        return None

    def resume_exit(self, *, observations_complete: bool, process_exit_code: int | None, host_dispatched: bool,
                    host_effects_settled: bool) -> AcpResumeExit | None:
        return None

    @property
    def in_flight_work(self) -> str | None:
        return None

    @property
    def activity_scope(self) -> str | None:
        return None

    @property
    def unconfirmed_calls(self) -> int | None:
        """Root calls without child visibility. None means no scoped activity reporting for this attempt."""
        return None

    def activity_observation(self) -> dict[str, Any]:
        return {}

    @property
    def completion_candidate(self) -> bool:
        return False

    def complete_candidate(self, io: DriverHost) -> ParseOutput:
        raise RuntimeError("This protocol does not have Owner-approved completion")

    def end_candidate_questions(self, io: DriverHost) -> None:
        """Retire questions whose target ended at the observed completion prefix."""
        return None

    @property
    def can_seal_retirement_prefix_when_idle(self) -> bool:
        return True

    @property
    def can_steer(self) -> bool:
        return self.profile.can_steer

    @property
    def steering_block(self) -> SteeringBlock | None:
        return None if self.can_steer else "unsupported"

    @property
    def observes_acp_configuration(self) -> bool:
        return False

    def invalidate_steering(self) -> None:
        """Invalidate any execution-specific qualification held by this driver."""
        return None

    @property
    def steering_open(self) -> bool:
        return True

    @property
    def pending_steer_inputs(self) -> frozenset[str]:
        """Original inputs still owned by an asynchronous steer writer or RPC."""
        return frozenset()

    def steer_retention_full(self, reservations: set[str]) -> bool:
        """Whether another input would exceed this attempt's retained history."""
        return False

    async def steer(self, io: DriverHost, text: str, *, input_id: str | None,
                    target: InputTarget | None) -> InputDispatch:
        return InputDispatch(await self.send_input(io, text, input_id=input_id), None, "accepted")

    def begin_turn(self) -> None:
        return None

    def receive(self, obj: dict[str, Any]) -> ParseOutput:
        """Consume one frame without waiting on I/O or product recording."""
        raise NotImplementedError

    def recover_json_number_overflow(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        """Return a bounded dispatch object when a payload needs an ordinary refusal."""
        return None

    def receive_frame(self, io: DriverHost, obj: dict[str, Any], *, raw: str | None = None) -> ParseOutput:
        """Dispatch with the original run's I/O and JSON spelling available."""
        return self.receive(obj)

    def receive_frame_batches(self, io: DriverHost, obj: dict[str, Any], *, raw: str) -> Iterable[ParseOutput]:
        output = self.receive_frame(io, obj, raw=raw)
        if output.protocol_issue is not None:
            io.note_protocol_issue(output.protocol_issue, raw)
        return (output,)

    def bind_launch(self, context: TurnContext, env: dict[str, str]) -> tuple[str, ...]:
        """Capture per-launch observations and return secrets to mask before validation.

        Command previews and replay validation do not bind a running driver.
        """
        return (*context.mcp_diagnostic_secrets(), *launch_secrets(env))

    @property
    def private_protocol_diagnostics(self) -> bool:
        return False

    def begin_retirement(self) -> None:
        """Cancel provisional local work while keeping established evidence."""
        return None

    def retirement_escalated(self) -> None:
        """The Run signalled the group while leader exit or reader closure was pending."""
        return None

    async def interrupt(self, io: DriverHost) -> None:
        """Existing JSONL transports retire by EOF and process-group signals."""
        return None

    def connection_closed(self) -> list[HarnessEvent] | None:
        """Release protocol waiters and return any final reader observations."""
        return None

    def connection_eof(self, io: DriverHost, *, clean: bool) -> ParseOutput:
        """Release observations at reader exit; clean marks unbroken stdout EOF."""
        return ParseOutput(self.connection_closed() or [])

    async def finish_observations(self) -> None:
        """Join already observed evidence before closing this stream."""
        return None

    async def close_observations(self, *, retired: bool) -> None:
        """Retirement closes supplementary readers even when process cleanup fails."""
        return None

    def flush_retirement_output(self) -> list[HarnessEvent]:
        """Seal already accepted parser output at the original collection cutoff."""
        return []

    def retirement_events(self, reason: str, *, reconcile: bool = False) -> list[Any]:
        return []

    def stream_events(self, event: HarnessEvent) -> Iterable[HarnessEvent]:
        """Project one admitted fact at its position in the original consumer's stream."""
        return (event,)

    def release_output(self) -> None:
        """The original consumer has finished its finite collection."""
        return None

    @property
    def reply_timeout(self) -> float:
        return 0.5

    def question_open(self, ref: NativeQuestionRef) -> bool:
        return False

    async def answer_question(self, io: DriverHost, ref: NativeQuestionRef,
                              answers: list[dict[str, Any]] | None) -> None:
        raise RuntimeError("This protocol has no native question response")

    def question_sent(self, ref: NativeQuestionRef) -> None:
        return None

    def encode_form_reply(self, request: NativeRequest, result: dict[str, Any]) -> NativeReply:
        raise RuntimeError("This protocol has no native form response")

    def mcp_question_cleanup_target(self, identity: dict[str, Any], attempt_id: str) -> QuestionCleanupTarget | None:
        return None

    def mcp_question_cleanup_gaps(self, location: dict[str, Any]) -> tuple[QuestionCleanupTarget, ...]:
        return ()


class StreamJsonDriver(RunDriver):
    """Line-oriented runtimes with a dedicated event parser per host."""

    def __init__(self, profile: RuntimeProfile, parser: EventParser) -> None:
        super().__init__(profile)
        self.parser = parser

    def begin_turn(self) -> None:
        self.parser.begin_turn()

    def receive(self, obj: dict[str, Any]) -> ParseOutput:
        return self.parser.parse(obj)


class ArgvDriver(StreamJsonDriver):
    """Existing exec protocol: spawning can submit input; stdin must get EOF."""

    input_in_argv = True

    async def start_input(self, io: DriverHost, context: TurnContext) -> None:
        io.close_stdin()
