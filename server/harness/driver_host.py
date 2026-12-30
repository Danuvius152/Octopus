"""The controlled I/O and recording operations available to a Run driver."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Hashable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from ..session_operations import SteeringReason, SteeringStage
from ..submission_models import AcpHistoryInstallation, NativeInputEvidence
from ..usage.measurement import UsageBinding
from .events import HarnessEvent, NativeFramePosition, NativeQuestionRef

if TYPE_CHECKING:
    import asyncio

    from .model_settings import NativeModelDefaults, NativeModelEvidence
    from .profile import ParseOutput


@dataclass(frozen=True, eq=False)
class HostConnection:
    run_lease_id: str


@dataclass(frozen=True, eq=False)
class BusinessInputScope:
    connection: HostConnection
    identity: tuple[str, str] | None


@dataclass(frozen=True, eq=False)
class ObservationBinding:
    """A captured input's recording scope, with no business input authority."""

    connection: HostConnection
    identity: tuple[str, str] | None
    usage: UsageBinding | None = field(default=None, kw_only=True)


@dataclass(eq=False)
class NativeRequest:
    connection: HostConnection
    request_id: str | int
    origin: str | None = None
    fingerprint: str | None = None
    params_digest: str | None = None
    abort_observation: Callable[[], None] | None = field(default=None, kw_only=True, repr=False)
    _reply_offered: bool = field(default=False, init=False)
    _reply_deadline: float | None = field(default=None, init=False)
    _may_have_written: bool = field(default=False, init=False)
    _resolved: bool = field(default=False, init=False)
    _work_cancelled: bool = field(default=False, init=False)
    _reply_plan: NativeReplyPlan | None = field(default=None, init=False)

    @property
    def may_have_written(self) -> bool:
        return self._may_have_written


@dataclass(frozen=True)
class NativeReply:
    action: str
    frame: bytes


@dataclass
class NativeReplyEvidence:
    connection_generation: str
    session_id: str | None
    rpc_id: str | int
    rpc_key: str
    method: str
    local_choice: str
    protocol_action: str | None = None
    delivery: Literal["not_written", "may_have_written", "drained"] = "not_written"
    question_id: str | None = None
    reason: str | None = None


@dataclass
class NativeReplyPlan:
    cancelled: NativeReply
    evidence: NativeReplyEvidence
    form_target: tuple[Literal["request", "tool"], str | int] | None = None


class NativeInputRecorder(Protocol):
    async def __call__(self, evidence: NativeInputEvidence, *, only_if_reserved: bool = False,
                       history: AcpHistoryInstallation | None = None) -> None: ...


class DriverHost(Protocol):
    """Protocol codecs encode frames and supply targets; the host authorizes writes."""

    @property
    def connection(self) -> HostConnection | None: ...

    @property
    def input_identity(self) -> tuple[str, str]: ...

    @property
    def started_at(self) -> float | None: ...

    @property
    def spawned_at(self) -> float | None: ...

    @property
    def admission_closed_at(self) -> float | None: ...

    @property
    def native_end_reason(self) -> str: ...

    @property
    def retirement_phases(self) -> list[dict[str, Any]]: ...

    @property
    def process_exit_code(self) -> int | None: ...

    @property
    def input_may_have_run(self) -> bool: ...

    @property
    def protocol_stream_intact(self) -> bool: ...

    def steering_changed(self) -> None: ...

    def record_steering_failure(self, reason: SteeringReason) -> None: ...

    def steering_check(self, stage: SteeringStage) -> AbstractContextManager[None]: ...

    @property
    def has_completion_owner(self) -> bool: ...

    def recheck_completion_candidate(self) -> None: ...

    def finish_process_attempt(self, binding: ObservationBinding, *, hold: bool) -> None: ...

    def capture_business_input(self) -> BusinessInputScope: ...

    def capture_observation(self, scope: BusinessInputScope) -> ObservationBinding: ...

    async def write_business_input(
        self, scope: BusinessInputScope, data: bytes, *, working_dir: str | None = None,
        verify: Callable[[], None] | None = None, on_write: Callable[[], None] | None = None,
    ) -> None: ...

    async def write_steering_input(
        self, scope: BusinessInputScope, data: bytes, *, verify: Callable[[], None],
        prepare: Callable[[], Awaitable[None]] | None = None,
        working_dir: str | None = None, before_write: Callable[[], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> None: ...

    async def write_active_control(
        self, scope: BusinessInputScope, data: bytes | Callable[[str], bytes], *,
        on_write: Callable[[], None] | None = None, prepare: Callable[[], Awaitable[None]] | None = None,
        verify: Callable[[], None] | None = None,
    ) -> None: ...

    async def write_retirement_control(
        self, connection: HostConnection, data: bytes, *, on_write: Callable[[], None] | None = None,
    ) -> None: ...

    async def write_question(self, request: NativeRequest, data: bytes, ref: NativeQuestionRef) -> None: ...

    def offer_question(self, event: HarnessEvent) -> None: ...

    def questions_changed(self) -> None: ...

    def register_native_request(self, connection: HostConnection, request_id: str | int, *,
                                origin: str | None = None, fingerprint: str | None = None,
                                params_digest: str | None = None) -> NativeRequest | None: ...

    def resolve_native_request(self, connection: HostConnection, request_id: str | int, *, origin: str) -> None: ...

    def queue_native_reply(self, request: NativeRequest, data: bytes, *, terminal: bool) -> bool: ...

    def queue_native_disposition(self, request: NativeRequest, active: NativeReply, cancelled: NativeReply,
                                 evidence: NativeReplyEvidence) -> bool: ...

    def defer_native_disposition(self, request: NativeRequest, cancelled: NativeReply,
                                 evidence: NativeReplyEvidence, *,
                                 form_target: tuple[Literal["request", "tool"], str | int] | None = None) -> bool: ...

    def cancel_native_responses(self, session_id: str, *, method: str | None = None,
                                reason: str = "native_cancelled",
                                form_target: tuple[Literal["request", "tool"], str | int] | None = None) -> None: ...

    def cancel_native_response(self, connection: HostConnection, request_id: str | int, *, method: str) -> None: ...

    def pending_native_responses(self, session_id: str) -> tuple[NativeRequest, ...]: ...

    def cancel_pending_native_responses(self, requests: Iterable[NativeRequest]) -> None: ...

    def capture_input_recorder(self) -> NativeInputRecorder: ...

    async def authorize_input(self) -> None: ...

    @property
    def needs_input_history_proof(self) -> bool: ...

    @property
    def verifies_handoff_input_group(self) -> bool: ...

    async def record_handoff_input_group(self, root: str, members: dict[str, AcpHistoryInstallation]) -> None: ...

    def require_live_input_history_commit(self) -> None: ...

    async def record_installed_input(self, *, deadline: float | None = None) -> None: ...

    def observe_model_defaults(self, working_dir: str, defaults: NativeModelDefaults) -> NativeModelEvidence | None: ...

    async def discover_native_defaults(self, working_dir: str) -> NativeModelEvidence | None: ...

    def verify_execution_binding(self, working_dir: str) -> Hashable | None: ...

    def acp_configuration_current(self) -> bool: ...

    @property
    def mcp_input_available(self) -> bool: ...

    def recognizes_mcp_input_challenge(self, challenge: object) -> bool: ...

    @property
    def mcp_opening_input_observed(self) -> bool: ...

    def mcp_input_observed(self, input_id: str) -> bool: ...

    def pending_mcp_input_authorization(self, input_id: str, *, for_rejection: bool = False) -> asyncio.Future[None] | None: ...

    def when_mcp_input_observed(self, input_id: str, notify: Callable[[], None]) -> None: ...

    def try_reject_mcp_input(self, input_id: str) -> bool: ...

    def redact_mcp_input_challenge(self, challenge: str) -> None: ...

    def activate_mcp_steer(self, scope: BusinessInputScope, input_id: str, challenge: str) -> None: ...

    def restrict_mcp_input(self) -> None: ...

    def close_admission(self) -> None: ...

    async def deliver_driver_output(self, produce: Callable[[], ParseOutput]) -> None: ...

    def reserve_history_details(self, events: list[HarnessEvent], *, replaces: HarnessEvent | None) -> bool: ...

    async def emit_event(self, event: HarnessEvent) -> None: ...

    def record_measurement(self, event: HarnessEvent, *, request_id: str, attempt_id: str,
                           include_attempt_clock: bool = False, origin: ObservationBinding | None = None) -> None: ...

    def format_exception(self, error: BaseException) -> str: ...

    def format_provider_error(self, details: dict[str, Any]) -> dict[str, Any]: ...

    def format_diagnostic(self, parts: Iterable[str]) -> str | None: ...

    @property
    def stdout_frame_position(self) -> NativeFramePosition: ...

    @property
    def collection_error(self) -> HarnessEvent | None: ...

    @property
    def output_overflow_after_matched_terminal(self) -> bool: ...

    def note_protocol_issue(self, kind: str, line: str, *, error: Exception | None = None,
                            context: dict[str, Any] | None = None) -> None: ...

    def fail_stream(self, code: str, detail: str | BaseException, *, context: dict[str, Any] | None = None) -> None: ...

    def retire(self, reason: str | None = None) -> None: ...

    def close_stdin(self) -> None: ...
