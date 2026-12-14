"""Public browser submission status and manual input recovery contracts."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .models import AttachmentMetadata, BackendKind, TurnOutcome
from .runtime_records import (
    MAX_ACP_STEER_WRITE_ORDER,
    AcpInputGroup,
    AcpResumeExit,
    AcpSteerContract,
)
from .session_operations import (
    CompactOperation,
    ConversationHandoffSource,
    MessageOperation,
    OperationKind,
    ResumeAssessment,
    SessionOperation,
    TicketExecutionBinding,
    Utf8Text,
)

if TYPE_CHECKING:
    from .runtime_record_reads import RuntimeHistory


class SubmissionConflict(ValueError):
    code = "submission_conflict"


class SubmissionEngineChanged(ValueError):
    code = "engine_changed"


class InputRecoveryUnavailable(ValueError):
    code = "recovery_unavailable"


class InputAdmissionNotReady(ValueError):
    code = "service_not_ready"

    def __init__(self, phase: str):
        super().__init__(f"Service input admission is not ready ({phase}). Your input was not accepted; retry after initialization succeeds.")


class CompactUnavailable(ValueError):
    code = "compact_unavailable"


class CompactInProgress(ValueError):
    code = "compact_in_progress"

    def __init__(self, request_id: str, client_id: str):
        super().__init__("A compaction request is already pending or running in this conversation.")
        self.request_id, self.client_id = request_id, client_id


class ClientSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_request_id: Utf8Text = Field(min_length=1, max_length=128)
    content: Utf8Text = ""
    attachment_ids: list[Utf8Text] = Field(default_factory=list)
    wiki_mode: Literal["auto", "read", "maintain"] | None = None
    recovery_of_client_id: Utf8Text | None = Field(default=None, min_length=1, max_length=128)
    operation: SessionOperation | None = None
    expected_backend: BackendKind | None = None
    handoff_source: ConversationHandoffSource | None = None

    @model_validator(mode="after")
    def validate_operation(self) -> "ClientSubmissionRequest":
        operation = self.operation
        if operation is not None:
            if self.model_fields_set & {"content", "attachment_ids", "wiki_mode"}:
                raise ValueError("Supply either an operation or message fields")
            if operation.kind == "compact":
                if self.recovery_of_client_id is not None or self.handoff_source is not None:
                    raise ValueError("Compaction cannot replay an input or open a handoff")
                return self
        message = operation if operation is not None else self
        if not message.content.strip() and not message.attachment_ids:
            raise ValueError("Supply message content or attachments")
        return self

    def session_operation(self) -> MessageOperation | CompactOperation:
        return self.operation or MessageOperation(kind="message", content=self.content,
            attachment_ids=self.attachment_ids, wiki_mode=self.wiki_mode)


class ClientSubmissionRefusal(BaseModel):
    session_id: str
    client_request_id: str
    accepted: Literal[False] = False
    message: str
    code: str | None = None
    disposition: str | None = None
    state: Literal["unknown"] | None = None
    canonical_request_id: str | None = None
    canonical_client_request_id: str | None = None


class SavedAttachment(AttachmentMetadata):
    sha256: str


class SubmissionInput(MessageOperation):
    attachments: list[SavedAttachment]


class CodexNativeInputEvidence(BaseModel):
    """Protocol facts for one original input attempt, never proof of consumption."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    transport: Literal["codex-app-server"] = "codex-app-server"
    attempt_id: str = Field(min_length=1)
    input_id: str = Field(min_length=1)
    kind: Literal["start", "steer", "compact"] = "start"
    connection_generation: str | None = Field(default=None, min_length=1)
    target_turn_id: str | None = Field(default=None, min_length=1)
    rpc_id: str | None = Field(default=None, min_length=1)
    thread_id: str | None = Field(default=None, min_length=1)
    turn_id: str | None = Field(default=None, min_length=1)
    state: Literal["not_sent", "unknown", "accepted", "rejected"] = "not_sent"
    acceptance_source: Literal["start_response", "user_message", "steer_response", "compact_response", "compact_started"] | None = None
    # compact's empty ACK and its native root can arrive in either order.
    acknowledged: bool = False
    controller: Literal["not_needed", "unknown", "confirmed"] = "not_needed"

    @property
    def is_send_marker(self) -> bool:
        return self.state == "unknown"

    @property
    def ticket_execution(self) -> None:
        return None

    @property
    def inline_owner(self) -> None:
        return None

    @model_validator(mode="after")
    def require_evidence(self) -> "CodexNativeInputEvidence":
        if self.kind == "steer" and (not self.connection_generation or not self.target_turn_id or not self.thread_id):
            raise ValueError("Native steer requires its original connection and target")
        if self.kind == "steer" and self.state == "accepted" and self.turn_id != self.target_turn_id:
            raise ValueError("Native steer acceptance must name its original target")
        if self.state == "not_sent" and self.rpc_id is not None:
            raise ValueError("An unsent native input cannot claim a submitted RPC")
        if self.state != "not_sent" and (self.rpc_id is None or self.thread_id is None):
            raise ValueError("A possibly submitted native input requires its RPC and thread identities")
        if self.kind == "compact":
            if self.state != "not_sent" and not self.connection_generation:
                raise ValueError("A submitted compaction requires its original connection")
            if self.target_turn_id is not None or self.controller != "not_needed":
                raise ValueError("Compaction cannot steer or inject message instructions")
            if self.state == "accepted":
                if self.acceptance_source not in {"compact_response", "compact_started"}:
                    raise ValueError("Compaction requires its own native acceptance proof")
                if self.acceptance_source == "compact_started" and self.turn_id is None:
                    raise ValueError("Compaction root proof requires the original turn")
                if self.acceptance_source == "compact_response" and not self.acknowledged:
                    raise ValueError("Compaction ACK proof requires its original response")
            elif self.turn_id is not None or self.acceptance_source is not None or self.acknowledged:
                raise ValueError("An unaccepted compaction cannot claim native execution")
            return self
        if self.acknowledged:
            raise ValueError("Separate ACK evidence is only used for compaction")
        if self.acceptance_source in {"compact_response", "compact_started"}:
            raise ValueError("Ordinary input cannot claim compaction acceptance")
        if self.state == "accepted":
            if self.turn_id is None or self.acceptance_source is None:
                raise ValueError("Native acceptance requires a correlated root and proof source")
        elif self.turn_id is not None or self.acceptance_source is not None:
            raise ValueError("An unaccepted native input cannot claim a root")
        return self


class AcpNativeInputEvidence(BaseModel):
    """Facts about a single input on its original ACP session and connection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    transport: Literal["antigravity-acp"] = "antigravity-acp"
    attempt_id: str = Field(min_length=1)
    input_id: str = Field(min_length=1)
    kind: Literal["start", "steer", "compact"] = "start"
    connection_generation: str | None = Field(default=None, min_length=1)
    rpc_id: str | None = Field(default=None, min_length=1)
    # Preserve the stored native history key for existing projections.
    thread_id: str | None = Field(default=None, min_length=1)
    owner_request_id: str | None = Field(default=None, min_length=1)
    state: Literal["not_sent", "unknown", "accepted", "rejected"] = "not_sent"
    acceptance_source: Literal["prompt_response"] | None = None
    stop_reason: str | None = Field(default=None, min_length=1)
    write_order: int | None = Field(default=None, ge=1, le=MAX_ACP_STEER_WRITE_ORDER, strict=True)
    response_error_code: int | None = Field(default=None, strict=True)
    steer_contract: AcpSteerContract | None = Field(default=None, exclude_if=lambda contract: contract is None)

    @property
    def has_response(self) -> bool:
        return self.stop_reason is not None or self.response_error_code is not None

    @property
    def is_send_marker(self) -> bool:
        return self.state == "unknown" and not self.has_response

    @property
    def is_dispatcher_rejection(self) -> bool:
        return self.state == "rejected" and self.response_error_code == -32601

    @property
    def ordered_slot(self) -> tuple[str, str, int] | None:
        if self.owner_request_id is None or self.write_order is None:
            return None
        return self.owner_request_id, self.attempt_id, self.write_order

    @property
    def native_session_id(self) -> str | None:
        return self.thread_id

    @property
    def ticket_execution(self) -> TicketExecutionBinding | None:
        if self.thread_id is None or self.connection_generation is None:
            return None
        return TicketExecutionBinding(request_id=self.owner_request_id or self.input_id, attempt_id=self.attempt_id,
                                      connection_generation=self.connection_generation, native_session_id=self.thread_id)

    @property
    def inline_owner(self) -> str | None:
        return self.owner_request_id if self.kind == "steer" else None

    @model_validator(mode="after")
    def require_evidence(self) -> "AcpNativeInputEvidence":
        if self.kind == "steer" and not (self.owner_request_id and self.connection_generation and self.thread_id):
            raise ValueError("ACP steer requires its original owner, connection and session")
        if self.kind != "steer" and self.owner_request_id not in (None, self.input_id):
            raise ValueError("Opening ACP input must belong to its own execution")
        if self.kind != "steer" and self.write_order is not None:
            raise ValueError("ACP steer order follows the opening input")
        if self.steer_contract is not None and (self.kind == "compact" or self.rpc_id is None):
            raise ValueError("ACP steering contract must identify a prompt write")
        if self.response_error_code is not None and self.stop_reason is not None:
            raise ValueError("An ACP error cannot also claim a stop reason")
        if self.state == "not_sent":
            if self.rpc_id is not None or self.has_response or self.write_order is not None:
                raise ValueError("An unsent ACP input cannot claim a submitted RPC or response")
        elif not (self.rpc_id and self.thread_id and self.connection_generation):
            raise ValueError("A possibly submitted ACP input requires its RPC, session and connection")
        if self.state == "accepted":
            if self.acceptance_source != "prompt_response" or self.stop_reason is None:
                raise ValueError("ACP acceptance requires a correlated prompt response")
        elif self.acceptance_source is not None:
            raise ValueError("An unaccepted ACP input cannot claim acceptance evidence")
        return self


NativeInputTransport = Literal["codex-app-server", "antigravity-acp"]


class AcpHistoryInstallation(BaseModel):
    """Original wire input commitment and independent replay observation."""

    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    attempt_id: str = Field(min_length=1)
    owner_request_id: str = Field(min_length=1)
    opening_rpc_id: str = Field(min_length=1)
    native_session_id: str = Field(min_length=1)
    connection_generation: str = Field(min_length=1)
    rpc_id: str = Field(min_length=1)
    write_order: int = Field(ge=0, le=MAX_ACP_STEER_WRITE_ORDER)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    marker_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    state: Literal["unknown", "confirmed"]

    def matches(self, evidence: object) -> bool:
        return (isinstance(evidence, AcpNativeInputEvidence) and evidence.kind in {"start", "steer"}
                and evidence.steer_contract is not None
                and (evidence.owner_request_id or evidence.input_id) == self.owner_request_id
                and ((evidence.rpc_id == self.opening_rpc_id) == (evidence.kind == "start"))
                and (evidence.attempt_id, evidence.thread_id, evidence.connection_generation,
                     evidence.rpc_id, evidence.write_order or 0)
                == (self.attempt_id, self.native_session_id, self.connection_generation, self.rpc_id, self.write_order)
                and (self.state == "unknown" or evidence.state in {"accepted", "unknown"} and evidence.stop_reason is not None))


def read_acp_history_installation(
    raw_payload: str, entries: list["NativeInputEvidence"],
) -> AcpHistoryInstallation | None:
    from .runtime_record_reads import _runtime_json

    try:
        payload = _runtime_json(raw_payload)
        if not isinstance(payload, dict):
            raise ValueError("Invalid ACP submission payload")
        if "acp_history_installation" not in payload:
            return None
        installation = AcpHistoryInstallation.model_validate(payload["acp_history_installation"])
        if sum(installation.matches(item) for item in entries) == 1:
            return installation
    except ValueError:
        pass
    raise ValueError("Invalid ACP history installation evidence")


@dataclass(frozen=True)
class AcpHistoryMember:
    owner: str
    attempt_id: str
    installation: AcpHistoryInstallation | None
    retained: bool
    response_observed: bool


class AcpHistoryObservation(BaseModel):
    """History-only projection. It carries neither the digest nor authority."""

    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["antigravity_history_installation"] = "antigravity_history_installation"
    version: Literal[1]
    source_session_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    state: Literal["unknown", "confirmed"]


def acp_history_observation(fields: dict[str, Any] | None) -> AcpHistoryObservation | None:
    observation = fields.get("acp_history_observation") if isinstance(fields, dict) else None
    if isinstance(observation, dict) and observation.get("kind") == "antigravity_history_installation":
        return AcpHistoryObservation.model_validate(observation)
    return None


def require_acp_history_group(
    installation: AcpHistoryInstallation, group: AcpInputGroup, attempt: str, item: AcpNativeInputEvidence,
) -> None:
    if (not installation.matches(item) or item.steer_contract != group.contract
            or installation.attempt_id != attempt
            or (installation.native_session_id, installation.connection_generation)
            != (group.root_session_id, group.connection_generation)
            or installation.opening_rpc_id != group.rpc_id
            or (item.kind == "steer" and group.steer_writes.get(item.input_id) != installation.write_order)):
        raise ValueError("ACP history evidence is outside its original input group")


def require_acp_history_opening(
    installation: AcpHistoryInstallation, item: AcpNativeInputEvidence, openings: list["NativeInputEvidence"],
) -> None:
    if not any(isinstance(opening, AcpNativeInputEvidence) and opening.kind == "start"
               and opening.state in {"unknown", "accepted"} and opening.steer_contract == item.steer_contract
               and (opening.input_id, opening.attempt_id, opening.thread_id, opening.connection_generation, opening.rpc_id)
               == (installation.owner_request_id, installation.attempt_id, installation.native_session_id,
                   installation.connection_generation, installation.opening_rpc_id)
               for opening in openings):
        raise ValueError("ACP history installation has no original opening write")


@dataclass(frozen=True)
class SavedResumeInput:
    request_id: str
    operation: str
    delivery_state: str
    installation_required: bool
    input: AcpNativeInputEvidence
    terminal: dict[str, Any] | None
    resume_exit: AcpResumeExit | None = None
    input_group: AcpInputGroup | None = None


@dataclass(frozen=True)
class ResumeAuditScope:
    request_id: str
    attempt_id: str
    terminal_seq: int
    root: str
    rpc: str
    connection: str


class ResumeInputProof(Protocol):
    transport: NativeInputTransport

    def assess(self, history_id: str, saved: SavedResumeInput) -> ResumeAssessment | ResumeAuditScope: ...

    def assess_audit(
        self, scope: ResumeAuditScope, audit: "RuntimeHistory | None", bg_starts: set[str],
        delegation_starts: set[tuple[str, str]],
    ) -> tuple[ResumeAssessment, set[tuple[str, str]]]: ...


NATIVE_INPUT_BACKENDS: dict[NativeInputTransport, str] = {
    "codex-app-server": "codex",
    "antigravity-acp": "antigravity-cli",
}
NativeInputEvidence = Annotated[
    CodexNativeInputEvidence | AcpNativeInputEvidence, Field(discriminator="transport"),
]
_native_input = TypeAdapter(NativeInputEvidence)


def decode_native_input(value: Any) -> NativeInputEvidence:
    if isinstance(value, dict) and "transport" not in value:
        return CodexNativeInputEvidence.model_validate(value)
    return _native_input.validate_python(value)


def native_input_allows_requeue(evidence: NativeInputEvidence) -> bool:
    return evidence.state in {"not_sent", "rejected"} and (
        not isinstance(evidence, AcpNativeInputEvidence) or not evidence.has_response
    )


def bound_execution_input(row: dict[str, Any], binding: TicketExecutionBinding, kind: str,
                          state: str) -> dict[str, Any] | None:
    """Find saved input evidence tied to the same original execution."""
    for item in row["native_inputs"]:
        evidence = decode_native_input(item)
        if (evidence.kind != kind or evidence.state != state or evidence.input_id != row["request_id"]
                or (original := evidence.ticket_execution) is None):
            continue
        if (original.request_id == binding.request_id and original.attempt_id == binding.attempt_id
                and original.native_session_id == binding.native_session_id
                and original.connection_generation == binding.connection_generation):
            return item
    return None


def opening_execution_binding(row: dict[str, Any], attempt_id: str, native_id: str) -> TicketExecutionBinding | None:
    for item in row["native_inputs"]:
        evidence = decode_native_input(item)
        if (evidence.kind == "start" and evidence.state in {"unknown", "accepted"}
                and evidence.input_id == row["request_id"] and evidence.attempt_id == attempt_id
                and (binding := evidence.ticket_execution) is not None and binding.native_session_id == native_id):
            return binding
    return None


def new_native_input(transport: NativeInputTransport, *, input_id: str, attempt_id: str,
                     kind: Literal["start", "compact"]) -> NativeInputEvidence:
    if transport == "codex-app-server":
        return CodexNativeInputEvidence(input_id=input_id, attempt_id=attempt_id, kind=kind)
    return AcpNativeInputEvidence(input_id=input_id, attempt_id=attempt_id, kind=kind)


class SubmissionExecution(BaseModel):
    state: Literal["pending", "running", "done", "withdrawn", "unknown"]
    delivery_state: Literal["none", "confirmed", "unknown"] = "none"
    reason_code: str | None = None
    state_version: int
    updated_at: str | None = None
    execution_owner_request_id: str
    recoverable_input: bool
    native_inputs: list[NativeInputEvidence] = Field(default_factory=list)


class ClientSubmissionStatus(BaseModel):
    session_id: str
    client_request_id: str
    request_id: str
    operation: OperationKind
    accepted: bool
    disposition: str | None = None
    execution: SubmissionExecution
    input: SubmissionInput | CompactOperation | None = None
    outcome: TurnOutcome | None = None
    message: str | None = None
    code: str | None = None
    state: Literal["unknown"] | None = None
    recovery_of_client_id: str | None = None
    recovered_by_client_id: str | None = None


class ClientSubmissionSummary(BaseModel):
    client_request_id: str
    request_id: str
    operation: OperationKind
    execution: SubmissionExecution
    preview: str
    attachment_count: int


class SubmissionRecoveryPage(BaseModel):
    items: list[ClientSubmissionSummary]
    next_cursor: int | None = None
