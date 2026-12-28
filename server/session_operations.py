"""Submitted session operations, separate from the effective execution context."""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    TypeAdapter,
    model_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError

OperationKind = Literal["message", "compact"]
SteeringReason = Literal[
    "capability_missing", "route_mismatch", "assembly_mismatch",
    "configuration_changed", "tools_changed", "authority_revoked",
]
SteeringStage = Literal["assembly", "negotiation", "active", "write", "settlement"]
TicketPhase = Literal["ticket", "final_acceptance"]
TicketSupplementStatus = Literal["adopted", "not_applied"]
ResumeRisk = Literal["input_unconfirmed", "retirement_unconfirmed", "effects_unconfirmed"]
ResumeEvidence = Literal[
    "input_delivery", "execution_retirement", "observations", "effect_settlement", "recording_integrity", "completed_audit",
]
HANDOFF_ADMISSION_CLOSED = "handoff_admission_closed"


@dataclass(frozen=True)
class ResumeAssessment:
    """Saved history candidate and the first independently unresolved input."""

    history_id: str | None
    risk: ResumeRisk | None = None
    blocking_request_id: str | None = None
    blocking_attempt_id: str | None = None
    missing_evidence: tuple[ResumeEvidence, ...] = ()
    read_budget_exceeded: bool = False

_SURROGATE = re.compile(r"[\ud800-\udfff]")


def is_utf8_text(value: str) -> bool:
    return value.isascii() or _SURROGATE.search(value) is None


def _require_utf8_text(value: str) -> str:
    if not is_utf8_text(value):
        raise PydanticCustomError("string_unicode", "Input must be valid Unicode text")
    return value


Utf8Text = Annotated[str, AfterValidator(_require_utf8_text)]


class MessageOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["message"]
    content: Utf8Text
    attachment_ids: list[Utf8Text]
    wiki_mode: Literal["auto", "read", "maintain"] | None = None


class CompactOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["compact"]


SessionOperation = Annotated[MessageOperation | CompactOperation, Field(discriminator="kind")]
_operation = TypeAdapter(SessionOperation)


class NativeCompactCommand(BaseModel):
    """Original Claude command facts; opaque provider fields retain their shape."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_uuid: str = Field(min_length=1)
    local_command_run: dict[str, Any] | None = None
    local_command_outcome: dict[str, Any] | None = None


class CompactResult(BaseModel):
    """Native command completion and history effects are independent facts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect: Literal["applied", "not_applied", "unknown"]
    reason: str | None = None
    connection_generation: str | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    item_ids: list[str] = Field(default_factory=list)
    native_command: NativeCompactCommand | None = None
    command_completed: bool | None = Field(default=None, strict=True)
    command_source: str | None = Field(default=None, strict=True)
    request_returned: bool | None = Field(default=None, strict=True, exclude_if=lambda value: value is None)

    @property
    def unconfirmed(self) -> bool:
        return self.effect == "unknown" and self.command_completed is not True

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        result = handler(self)
        if self.command_completed is None:
            result.pop("command_completed", None)
        if self.command_source is None:
            result.pop("command_source", None)
        return result


class ConversationHandoffSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: Utf8Text = Field(min_length=1, max_length=128)
    request_id: Utf8Text | None = Field(default=None, min_length=1, max_length=256)
    attempt_id: Utf8Text | None = Field(default=None, min_length=1, max_length=256)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


def validate_compact_effect(result: CompactResult | None, status: str) -> None:
    # No enabled engine supplies independently verified command completion.
    if result is not None and (result.command_completed is True or result.command_source is not None):
        raise ValueError("Compact command completion has no supported native source")
    if result is not None and result.request_returned and not (result.connection_generation and result.thread_id):
        raise ValueError("A returned compact request requires its native connection and session")
    if status == "success" and (result is None or result.unconfirmed):
        raise ValueError("Compact success requires a confirmed effect or command completion")


class HandoffScopeClause(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: Annotated[str, StringConstraints(min_length=1)]
    scope: Literal["batch", "next"]
    start: int | None = Field(default=None, ge=0, strict=True, description="Zero-based Unicode character offset in message")
    hold: bool = Field(default=False, strict=True, description="Quote naming an operation to defer under an applicable restriction")


HandoffHumanScope = dict[str, tuple[HandoffScopeClause, ...]]
_handoff_scope = TypeAdapter(HandoffHumanScope)

Pointer = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]
ProgressQuestion = Annotated[str, StringConstraints(min_length=1)]
TicketIdentity = Annotated[str, StringConstraints(min_length=1)]


class HumanScopeSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    message: ProgressQuestion
    carry: tuple[HandoffScopeClause, ...]
    request_id: str | None = Field(default=None, min_length=1, description="Saved message ID for a scope selection")


class HandoffProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    spec: Pointer
    accepted_ticket: Pointer
    candidate: Pointer
    next_work: Pointer
    next_phase: TicketPhase = "ticket"
    answered_progress_questions: tuple[ProgressQuestion, ...] = ()
    human_scope: tuple[HumanScopeSelection, ...] = ()


class TicketExecutionBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: TicketIdentity
    attempt_id: TicketIdentity
    connection_generation: TicketIdentity
    native_session_id: TicketIdentity


class HandoffIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: TicketExecutionBinding
    batch_id: TicketIdentity
    input_ids: tuple[TicketIdentity, ...] = Field(min_length=1)
    pointers: HandoffProposal
    state: Literal["pending_validation", "validated", "activated", "withdrawn"] = "pending_validation"
    reason: str | None = None

    @model_validator(mode="after")
    def validate_intent(self) -> "HandoffIntent":
        if (self.source.request_id not in self.input_ids or len(set(self.input_ids)) != len(self.input_ids)
                or (self.state == "withdrawn") != bool(self.reason)):
            raise ValueError("Invalid ticket handoff intent")
        return self


class HandoffStartReceipt(TicketExecutionBinding):
    handoff_id: TicketIdentity
    rpc_id: TicketIdentity


class TicketSupplementReceipt(BaseModel):
    """The terminal's read-only proof for the supplement result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["applied", "discarded"]
    attempt_id: TicketIdentity

    @property
    def status(self) -> TicketSupplementStatus:
        return "adopted" if self.state == "applied" else "not_applied"


class TicketInstructionIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: TicketExecutionBinding
    batch_id: TicketIdentity
    input_id: TicketIdentity
    message: Utf8Text
    scope_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    kind: Literal["limit", "adopt", "progress"]
    state: Literal["pending_confirmation", "applied", "discarded"] = "pending_confirmation"
    reason: str | None = None
    terminal_attempt_id: TicketIdentity | None = None

    @model_validator(mode="after")
    def validate_intent(self) -> "TicketInstructionIntent":
        if ((self.state == "discarded") != bool(self.reason)
                or self.state == "pending_confirmation" and self.terminal_attempt_id is not None
                or self.state == "applied" and self.terminal_attempt_id != self.source.attempt_id):
            raise ValueError("Invalid ticket instruction intent")
        return self

    @staticmethod
    def scope_digest(encoded: str) -> str:
        return hashlib.sha256(encoded.encode()).hexdigest()

    def supplement_receipt(self, payload: dict[str, Any]) -> TicketSupplementReceipt | None:
        if (self.kind == "progress" or payload.get("ticket_batch_progress_only")
                or payload.get("ticket_batch_candidate_for") != self.batch_id or self.state == "pending_confirmation"
                or self.terminal_attempt_id is None):
            return None
        return TicketSupplementReceipt(state=self.state, attempt_id=self.terminal_attempt_id)


def handoff_start(payload: dict[str, Any]) -> HandoffStartReceipt | None:
    value = payload.get("handoff_start")
    return HandoffStartReceipt.model_validate(value) if value is not None else None


def ticket_started_native_id(payload: dict[str, Any]) -> str | None:
    if fresh := payload.get("fresh_native_id"):
        return fresh
    receipt = handoff_start(payload)
    return receipt.native_session_id if receipt is not None else None


@dataclass(frozen=True)
class SavedHandoffSelection:
    clauses: tuple[HandoffScopeClause, ...]
    next_expired: bool


def handoff_human_scope(payload: dict[str, Any]) -> HandoffHumanScope:
    """An empty selection closes the update with the ticket that received it."""
    decisions: HandoffHumanScope = dict.fromkeys(payload.get("answered_progress_request_ids", ()), ())
    decisions.update(_handoff_scope.validate_python(payload.get("handoff_human_scope", {})))
    if any(not request_id.strip() or any(not clause.text.strip() for clause in clauses)
           for request_id, clauses in decisions.items()):
        raise ValueError("Ticket handoff has an empty human input ID or scope clause")
    return decisions


def adopted_ticket_batch(payload: dict[str, Any]) -> str | None:
    return payload.get("ticket_batch_update_for", payload.get("finish_ticket_batch_for"))


def permits_input_recovery(payload: dict[str, Any]) -> bool:
    """Keep historical receipts readable without turning them into new work."""
    # A saved build brief belongs to its original project checks. Only Iterate
    # can compose a new one from the current application and directory.
    return payload.get("source") not in {"application", "handoff", "research"} and payload["operation"]["kind"] == "message"


def source_submission_client_id(source: str, delivery_id: str) -> str:
    """The retained client key used to look up an original source receipt."""
    return f"{source}:{delivery_id}"


def is_managed_terminal_return(source: str, delivery_id: str | None) -> bool:
    return bool(delivery_id and (
        source == "bg" and delivery_id.startswith("bg:")
        or source == "delegation" and delivery_id.startswith("agent-terminal:")
    ))


def is_compact_submission(raw: str) -> bool:
    """Only a decodable compact operation can be skipped in a build history."""
    try:
        value = json.loads(raw)
        return isinstance(value, dict) and decode_payload(value)["operation"]["kind"] == "compact"
    except (KeyError, TypeError, ValueError, RecursionError):
        return False


def decode_payload(value: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy flat messages only at the retained-input boundary.

    A present operation must validate as such; a malformed or unknown kind
    must never fall back to treating arbitrary data as a user message.
    """
    if "operation" in value:
        operation = _operation.validate_python(value["operation"])
        if operation.kind == "compact" and any(value.get(key) for key in (
                "content", "attachment_ids", "wiki_mode", "attachments", "knowledge", "trusted_request", "recovery_of_client_id")):
            raise ValueError("Compaction cannot carry message input or recovery context")
    else:
        operation = MessageOperation(
            kind="message", content=value["content"], attachment_ids=value["attachment_ids"], wiki_mode=value.get("wiki_mode"),
        )
    if "handoff_source" in value:
        if operation.kind != "message" or value.get("source") != "human":
            raise ValueError("A conversation handoff requires a new human message")
        ConversationHandoffSource.model_validate(value["handoff_source"])
    if "ticket_batch_candidate_for" in value or "finish_ticket_batch_for" in value:
        batch = value.get("ticket_batch_candidate_for")
        if (value.get("source") != "human" or operation.kind != "message"
                or not isinstance(batch, str) or not batch.strip() or value.get("finish_ticket_batch_for", batch) != batch):
            raise ValueError("The ticket acceptance limit has no valid original human binding")
    if "finish_ticket_batch_instruction_id" in value:
        instruction_id = value["finish_ticket_batch_instruction_id"]
        if "finish_ticket_batch_for" not in value or not isinstance(instruction_id, str) or not instruction_id.strip():
            raise ValueError("The adopted ticket input has no valid instruction binding")
    if "ticket_batch_update_for" in value:
        batch = value.get("ticket_batch_candidate_for")
        if (not isinstance(batch, str) or value["ticket_batch_update_for"] != batch
                or "finish_ticket_batch_for" in value or "ticket_batch" in value):
            raise ValueError("The adopted ticket update has no valid original human binding")
    if "ticket_batch_progress_only" in value and (
            value["ticket_batch_progress_only"] is not True or "ticket_batch_update_for" not in value
            or operation.kind != "message" or operation.attachment_ids or operation.content.lstrip().startswith("/")):
        raise ValueError("The ticket progress question has no valid adoption binding")
    if "ticket_instruction_intent" in value:
        instruction = TicketInstructionIntent.model_validate(value["ticket_instruction_intent"])
        if operation.kind != "message" or not instruction.message:
            raise ValueError("Ticket instruction requires an original message execution")
    if "return_handoff_parent" in value and (value.get("batch_return") is not True or operation.kind != "message"
            or not isinstance(value["return_handoff_parent"], str) or not value["return_handoff_parent"]):
        raise ValueError("The ticket return has no valid original opening")
    if "return_attempt_id" in value and (
            operation.kind != "message" or value.get("batch_return") or value.get("question_id") is not None
            or not isinstance(value["return_attempt_id"], str) or not value["return_attempt_id"]
            or not isinstance(value.get("delivery_id"), str)
            or not is_managed_terminal_return(value.get("source", ""), value["delivery_id"])):
        raise ValueError("The inline return has no valid original attempt")
    if value.get("source") == "handoff":
        from .models import BackendKind

        if (operation.kind != "message" or operation.attachment_ids or value.get("recovery_of_client_id")
                or value.get("handoff_backend") not in tuple(BackendKind)
                or not all(isinstance(value.get(key), str) and value[key] for key in (
                    "delivery_id", "handoff_from", "previous_native_id", "knowledge", "trusted_request"))):
            raise ValueError("Ticket handoff has no complete original binding")
        fresh = value.get("fresh_native_id")
        if fresh is not None and (not isinstance(fresh, str) or not fresh or fresh == value["previous_native_id"]):
            raise ValueError("Ticket handoff has no distinct fresh native history")
        if value.get("handoff_phase", "ticket") not in ("ticket", "final_acceptance"):
            raise ValueError("Ticket handoff has an invalid receiving phase")
        progress = value.get("answered_progress_request_ids", [])
        if (not isinstance(progress, list)
                or any(not isinstance(request_id, str) or not request_id.strip() for request_id in progress)
                or len(set(progress)) != len(progress)):
            raise ValueError("Ticket handoff contains invalid answered progress input IDs")
        handoff_human_scope(value)
        if "handoff_intent" in value:
            intent = HandoffIntent.model_validate(value["handoff_intent"])
            if (value["handoff_backend"] != "antigravity-cli" or intent.source.request_id != value["handoff_from"]
                    or intent.source.native_session_id != value["previous_native_id"]):
                raise ValueError("Ticket handoff intent has no matching original execution")
        if "handoff_start" in value:
            receipt = HandoffStartReceipt.model_validate(value["handoff_start"])
            if (value["handoff_backend"] != "antigravity-cli" or receipt.handoff_id != value["delivery_id"]
                    or receipt.native_session_id == value["previous_native_id"]
                    or fresh not in (None, receipt.native_session_id)):
                raise ValueError("Ticket handoff start has no matching fresh history")
    elif "handoff_intent" in value or "handoff_start" in value:
        raise ValueError("Ticket handoff proof requires a handoff submission")
    return {**{key: item for key, item in value.items() if key not in {"content", "attachment_ids", "wiki_mode"}},
            "operation": operation.model_dump()}
