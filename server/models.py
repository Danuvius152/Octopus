from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    SerializerFunctionWrapHandler,
    Tag,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from .acp_form import AcpFormInfo
from .config import settings
from .context_models import ContextState
from .file_viewer import FileKind, ResourceDirectory
from .runtime_records import (
    AcpCompactionPatch,
    AcpRecordSource,
    CodexPendingWorkPayload,
    CodexRecordSource,
    NativeId,
    NativeWorkStatus,
    RuntimeFinalTextRecord,
    RuntimeObservedWorkRecord,
    RuntimePendingWorkRecord,
    RuntimePlainRecord,
    RuntimeProgressRecord,
    RuntimeRecord,
    RuntimeTerminalPayload,
    RuntimeTerminalRecord,
    RuntimeToolRecord,
    ToolPatch,
    VersionedFinalAnswerRef,
    has_versioned_record,
)
from .session_operations import (
    CompactResult,
    ConversationHandoffSource,
    OperationKind,
    ResumeEvidence,
    ResumeRisk,
    SteeringReason,
    TicketSupplementStatus,
)


class SessionStatus(str, Enum):
    idle = "idle"
    running = "running"


SessionArchiveFailureStage = Literal["successor_creation", "schedule_rebinding"]


class SessionArchiveResult(BaseModel):
    old_session_id: str
    archived: Literal[True] = True
    new_session_id: str | None
    failure_stage: SessionArchiveFailureStage
    message: str


class SessionPresence(BaseModel):
    archived: bool | None
    deletion_pending: bool


class SessionRestoreRequest(BaseModel):
    operation_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    service_generation: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")


class SessionRestoreStatus(BaseModel):
    service_generation: str
    operation_id: str | None = None
    state: Literal["idle", "not_registered", "running", "finished", "sealed", "generation_retired", "generation_unknown"]
    status_code: int | None = None
    message: str | None = None


class MeasurementStatus(StrEnum):
    measured = "measured"
    partial = "partial"
    missing = "missing"
    unavailable = "unavailable"
    unsupported = "unsupported"
    stale = "stale"
    expired = "expired"


class BackendKind(str, Enum):
    claude_code = "claude-code"
    codex = "codex"
    antigravity_cli = "antigravity-cli"


SessionDefaultsSource = Literal["agent", "backend"]


class OAuthCancelResponse(BaseModel):
    status: Literal["cancelled", "already_completed", "already_failed"]


class CreateAgentSessionRequest(BaseModel):
    name: str | None = None
    working_dir: str | None = None
    credential_id: str | None = None
    # Which AI backend drives this session (codex-backend.md §4.1). None =
    # inherit the owning agent's default backend (resolved in the route).
    backend: BackendKind | None = None
    defaults_source: SessionDefaultsSource | None = None
    model: str | None = None
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=32)
    service_tier: Literal["default", "fast"] | None = None
    handoff_source: ConversationHandoffSource | None = None


class CreateSessionRequest(CreateAgentSessionRequest):
    agent_id: str = Field(min_length=1)


class ConversationHandoffDraft(BaseModel):
    source: ConversationHandoffSource
    working_dir: str
    prompt: str
    acp_history_unverified: list[str] | None = None


class SessionUpdate(BaseModel):
    """Change conversation settings under the observed engine and configuration."""

    expected_backend: BackendKind | None = None
    expected_configuration_version: int | None = Field(default=None, ge=0, le=9007199254740991, strict=True)
    backend: BackendKind | None = None
    defaults_source: SessionDefaultsSource | None = None
    credential_id: str | None = Field(default=None)
    name: str | None = None
    # Null restores the saved default source for each override.
    model: str | None = Field(default=None)
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=32)
    # Explicit default means normal speed, fast opts in.
    service_tier: Literal["default", "fast"] | None = None


def _reject_boolean(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("Expected an integer")
    return value


_IntegerInput = Annotated[int, BeforeValidator(_reject_boolean)]


class ForkSessionRequest(BaseModel):
    """Body for `POST /api/sessions/{id}/fork` (session-rewind.md §5.1).
    Rewind to *before* the user message at `rewind_to_msg_seq` and re-spawn."""

    rewind_to_msg_seq: _IntegerInput
    revert_files: bool = False
    label: str | None = None


class DuplicateSessionRequest(BaseModel):
    """Body for `POST /api/sessions/{id}/duplicate` (session-fork.md).
    Fork the whole session onto an independent full copy of its working dir."""

    label: str | None = None


class ImportSessionRequest(BaseModel):
    name: str = "Imported Session"
    working_dir: str | None = None
    claude_session_id: str | None = None
    credential_id: str | None = None
    agent_id: str | None = None  # owner; Default Agent when omitted
    backend: BackendKind = BackendKind.claude_code
    messages: list[ToolPatchMessage | MessageContent] = []
    typed_transcript: bool = Field(default=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def _require_typed_sequences(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("typed_transcript") is True and isinstance(value.get("messages"), list):
            for message in value["messages"]:
                seq = message.get("seq") if isinstance(message, dict) else getattr(message, "seq", None)
                if type(seq) is not int or not 0 <= seq < 9007199254740991:
                    raise ValueError("A typed transcript needs original integer message sequences")
        return value


class ForkRevertRecord(BaseModel):
    """Durable record of a fork's safe-revert outcome (session-rewind.md
    §5.6.5). Mirrors the `fork_revert_record` JSON column; surfaced on
    SessionInfo so the UI can render "files were restored / revert refused".
    """

    ran: bool = Field(default=False, description=(
        "A mutating Git operation started, or preflight verified a completed no-op. "
        "A failed operation may already have changed files. With unknown_post_crash, "
        "true also covers a write that may have started before evidence could be saved."
    ))
    files: list[str] = []
    stash_ref: str | None = Field(default=None, description=(
        "New snapshots use a verified full commit OID. Legacy stash@{n} selectors "
        "are unstable historical references and must not identify today's snapshot. "
        "An OID does not guarantee retention after deletion or Git garbage collection."
    ))
    # completed | refused | failed | unknown_post_crash
    status: str
    refused_reason: str | None = None
    error: str | None = None


InputAction = Literal[
    "send", "steer", "paused", "queued", "compact", "wiki", "preparing", "retiring",
    "no_target", "unsupported", "resume", "restricted", "configuration_changed",
    "steer_pending_limit", "steer_retention_limit",
]
InputReason = Literal[SteeringReason, "earlier_delegation", "earlier_background", "earlier_message", "earlier_compact"]


class SessionInfo(BaseModel):
    id: str
    name: str
    working_dir: str
    status: SessionStatus
    created_at: str
    message_count: int = 0
    transcript_integrity: Literal["ok", "duplicate_seq"] = "ok"
    claude_session_id: str | None = None
    credential_id: str | None = None
    # Owning agent + who created the session ('user' | 'schedule' |
    # 'delegation' | 'fork' | 'application' | 'app').
    agent_id: str | None = None
    origin: str = "user"
    # Which AI backend drives this session.
    backend: BackendKind = BackendKind.claude_code
    defaults_source: SessionDefaultsSource | None = None
    configuration_version: int
    handoff_source: ConversationHandoffSource | None = None
    has_inputs: bool | None = None
    # Per-session override; null selects the saved default source.
    model: str | None = None
    reasoning_effort: str | None = None
    service_tier: Literal["default", "fast"] | None = None
    # Agent-to-agent: set on delegation sessions to point at the parent
    # session that spawned them; NULL elsewhere. The verbatim original
    # delegation prompt is kept alongside for UI display.
    # (agent-collaboration.md §4.1)
    parent_session_id: str | None = None
    delegation_request: str | None = None
    # Set on an application's build session and on the conversations the
    # running app holds with an agent (origin='app'). The sidebar hides the
    # latter — an app that talks to an agent all day must not bury the
    # user's own sessions. (app-agent-access.md §3/§7)
    app_id: str | None = None
    # Idle summaries retain the profile capability. For an active request
    # the Owner's dispatch decision determines both fields.
    input_action: InputAction | None = None
    input_reason: InputReason | None = Field(default=None, exclude_if=lambda value: value is None)
    can_steer: bool = False
    can_observe_context: bool = False
    can_compact: bool = False
    compact_unavailable_reason: str | None = None
    # Session tree-rewind / fork (session-rewind.md §4). Exactly five
    # fork-related fields are exposed; fork_status, fork_needs_replay and the
    # raw fork_metadata blob are server-internal.
    #   - can_fork: backend capability flag (harness profile)
    #   - forked_from_session_id / fork_after_seq: tree linkage
    #   - fork_prefilled_prompt: rewound user message text (from
    #     fork_metadata.prefilled_prompt while non-null) — populates the
    #     fork's chat input on open
    #   - fork_revert_record: durable safe-revert outcome
    #   - fork_is_full_copy: True for a /fork copy-dir duplicate (carries the
    #     whole history onto an independent working-dir copy), False for a
    #     /rewind branch — the UI renders the banner/badge differently
    can_fork: bool = False
    forked_from_session_id: str | None = None
    fork_after_seq: int | None = None
    fork_prefilled_prompt: str | None = None
    fork_revert_record: ForkRevertRecord | None = None
    fork_is_full_copy: bool = False
    acp_history_unverified: list[str] | None = None
    # Hidden from the default `GET /api/sessions` list; surfaced only
    # when the caller passes `?include_archived=true` (or for individual
    # GETs by id, which always work). The `/archive` flow sets this;
    # `/unarchive` clears it.
    archived: bool = False


class MessageRole(str, Enum):
    user = "user"
    assistant = "assistant"
    system = "system"
    tool = "tool"


class AttachmentMetadata(BaseModel):
    """Metadata for a user-uploaded file attached to a message.

    Only what clients need to render the chip / fetch the file. The
    on-disk path lives in `server.attachments` and is derivable from
    `session_id + id` — we don't ship it to the client.
    """

    id: str
    filename: str
    size: int
    mime_type: str


IdlePolicySource = Literal["backend", "global", "profile", "default"]


class AttemptActivity(BaseModel):
    """An observation of one attempt. Parent calls do not establish child status."""

    model_config = ConfigDict(frozen=True)
    attempt_id: str
    idle_limit_seconds: int
    warning_seconds: int | None
    idle_policy_source: IdlePolicySource
    overall_limit_seconds: int
    coverage: Literal["root", "root_and_child"]
    unconfirmed_calls: int | None
    last_activity_scope: Literal["root", "child"] | None = None
    last_activity_at: str | None = None


class TurnRecovery(BaseModel):
    kind: Literal["recovery"] = "recovery"
    request_id: str
    phase: Literal["diagnostic", "retrying", "recovered"]
    activity: AttemptActivity | None = Field(default=None, exclude_if=lambda value: value is None)
    code: str
    message: str
    attempt: int | None = None
    maximum: int | None = None
    delay: float | None = None
    risk: ResumeRisk | None = None
    blocking_request_id: str | None = None
    blocking_attempt_id: str | None = None
    missing_evidence: tuple[ResumeEvidence, ...] = ()
    read_budget_exceeded: bool = False


class FinalAnswerRef(BaseModel):
    """Ordered original message rows selected from one bound native root."""

    model_config = ConfigDict(json_schema_extra={"not": {"required": ["version"]}})

    thread_id: str
    turn_id: str
    message_seqs: list[int] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _legacy_only(cls, value: Any) -> Any:
        if isinstance(value, dict) and "version" in value:
            raise ValueError("Versioned final answer cannot use the legacy codec")
        return value


WatchdogReason = Literal["idle", "overall"]


class TurnWatchdogTimeout(BaseModel):
    reason: WatchdogReason
    limit_seconds: float
    idle_policy_source: IdlePolicySource | None = None
    cancel_requested: bool = Field(default=False, description="The watchdog requested local cancellation of this attempt.")
    native_cancel_observed: bool = Field(default=False, description="An attributed native terminal reported cancellation.")
    retirement: Literal["proven", "failed", "unconfirmed"] | None = Field(
        default=None, description="Original backend retirement evidence. Null means no attempt is associated.")


class TurnOutcome(BaseModel):
    kind: Literal["outcome"] = "outcome"
    operation: OperationKind = "message"
    request_id: str
    status: Literal["success", "failed", "interrupted"]
    message: str | None = None
    code: str | None = None
    watchdog: TurnWatchdogTimeout | None = Field(default=None, exclude_if=lambda value: value is None)
    activity: AttemptActivity | None = Field(default=None, exclude_if=lambda value: value is None)
    provider_code: str | None = None
    error_details: dict[str, Any] | None = Field(default=None, exclude_if=lambda value: value is None)
    recovery: dict[str, int] = Field(default_factory=dict)
    recording_integrity: Literal["complete", "incomplete"] = "complete"
    recording_issues: dict[str, int] = Field(default_factory=dict)
    recording_locations: list[dict[str, Any]] = Field(default_factory=list, max_length=8)
    final_answer: VersionedFinalAnswerRef | FinalAnswerRef | None = None
    native_status: Literal["completed", "failed", "interrupted"] | None = None
    native_stop_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)
    compact: CompactResult | None = None
    ticket_supplement: TicketSupplementStatus | None = Field(default=None, exclude_if=lambda value: value is None)


class VersionedTurnOutcome(TurnOutcome):
    model_config = ConfigDict(extra="allow")

    kind: Literal["outcome"] = Field()
    operation: OperationKind = Field(default_factory=lambda: "message")
    recording_integrity: Literal["complete", "incomplete"] = Field(default_factory=lambda: "complete")
    final_answer: VersionedFinalAnswerRef | None = None
    ticket_supplement: TicketSupplementStatus | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        row = handler(self)
        return {key: value for key, value in row.items() if key in self.model_fields_set}


class ToolReceipt(BaseModel):
    kind: Literal["bg", "delegation"]
    task_id: str | None = None
    delegation_id: str | None = None
    work_id: str | None = None


class NativeSource(BaseModel):
    thread_id: str
    turn_id: str
    item_id: str | None = None
    root_thread_id: str
    root_turn_id: str
    parent_thread_id: str | None = None
    phase: str | None = None


class RuntimeMetadata(BaseModel):
    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["record"]},
        "then": {"properties": {
            "request_id": {"minLength": 1}, "attempt_id": {"minLength": 1}, "native": {"type": "null"},
        }},
    })

    request_id: str
    attempt_id: str
    tool_call_id: str | None = None
    receipt: ToolReceipt | None = None
    native: NativeSource | None = None
    record: RuntimeRecord | SkipJsonSchema[None] = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="before")
    @classmethod
    def _check_record_fields(cls, value: Any) -> Any:
        if isinstance(value, dict) and "record" in value:
            if value["record"] is None:
                raise ValueError("Versioned runtime metadata requires a record object")
            if value.keys() - cls.model_fields.keys():
                raise ValueError("Versioned runtime metadata contains unexpected fields")
        return value

    @model_validator(mode="after")
    def _check_record_scope(self) -> RuntimeMetadata:
        if self.record is not None and (self.native is not None or not self.request_id or not self.attempt_id):
            raise ValueError("Versioned records require one source and an original request and attempt")
        return self


class MessageContent(BaseModel):
    model_config = ConfigDict(json_schema_extra={
        "if": {
            "required": ["runtime_metadata"],
            "properties": {"runtime_metadata": {
                "type": "object", "required": ["record"],
                "properties": {"record": {
                    "type": "object", "required": ["text_purpose"],
                    "properties": {"text_purpose": {"enum": ["progress", "final_answer"]}},
                }},
            }},
        },
        "then": {"required": ["content"], "properties": {
            "type": {"const": "text"}, "role": {"const": "assistant"}, "content": {"type": "string"},
        }},
    })

    role: MessageRole
    type: str = Field(json_schema_extra={"not": {"const": "tool_patch"}})
    content: Any = None
    tool_name: str | None = None
    tool_input: dict[str, Any] | None = None
    tool_use_id: str | None = None
    runtime_metadata: RuntimeMetadata | None = None
    is_error: bool | None = None
    session_id: str | None = None
    cost: float | None = None
    # User-uploaded attachments associated with this message (only ever
    # set on user-role messages today). Persisted as JSON in the DB and
    # round-trips back via load_messages.
    attachments: list[AttachmentMetadata] = []
    # Per-session monotonic sequence. Set when the message is loaded from
    # DB or persisted; clients use it to dedupe WebSocket events against
    # the snapshot returned by `GET /api/sessions/{id}` after a reconnect.
    seq: int | None = None
    # When the row was written, ISO-8601 UTC. The UI reveals it on hover, which
    # is what makes a long-running turn legible after the fact. None for
    # messages written before the column existed — there was nothing to backfill
    # it from, and a made-up time is worse than no time.
    created_at: str | None = None
    terminal_request_id: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _check_runtime_text(self) -> MessageContent:
        record = self.runtime_metadata.record if self.runtime_metadata else None
        if record is not None and record.text_purpose is not None and (
            self.type != "text" or self.role != MessageRole.assistant or not isinstance(self.content, str)
        ):
            raise ValueError("A versioned text purpose requires an assistant text body")
        return self


def _legacy_runtime_metadata_schema(schema: dict[str, Any]) -> None:
    schema["properties"]["record"] = False


class LegacyRuntimeMetadata(RuntimeMetadata):
    model_config = ConfigDict(json_schema_extra=_legacy_runtime_metadata_schema)

    record: None = Field(default=None, exclude_if=lambda value: value is None)


class LegacyMessageContent(MessageContent):
    model_config = ConfigDict(json_schema_extra={"not": {
        "required": ["type", "content"],
        "properties": {"type": {"const": "result"}, "content": {
            "type": "object", "required": ["final_answer"],
            "properties": {"final_answer": {"type": "object", "required": ["version"]}},
        }},
    }})
    runtime_metadata: LegacyRuntimeMetadata | None = None


class VersionedRuntimeMetadata(RuntimeMetadata):
    request_id: NativeId = Field()
    attempt_id: NativeId = Field()
    native: None = None
    record: RuntimeRecord = Field()


class RuntimeTextMetadata(VersionedRuntimeMetadata):
    record: Annotated[RuntimeProgressRecord | RuntimeFinalTextRecord, Field(discriminator="text_purpose")] = Field()


class RuntimeNonTextMetadata(VersionedRuntimeMetadata):
    record: RuntimePlainRecord = Field()


class RuntimeWorkMetadata(VersionedRuntimeMetadata):
    record: RuntimeObservedWorkRecord = Field()


class RuntimePendingWorkMetadata(VersionedRuntimeMetadata):
    record: RuntimePendingWorkRecord = Field()


class RuntimeTerminalMetadata(RuntimeNonTextMetadata):
    record: RuntimeTerminalRecord = Field()


# The persisted v1 message vocabulary. Legacy history can retain other kinds.
RuntimePlainMessageKind = Literal[
    "text", "thinking", "tool_progress",
    "question_request", "question_answer", "question_snoozed", "question_closed", "delivery_notice", "recovery",
]
RuntimeMessageKind = Literal[RuntimePlainMessageKind, "tool_use", "tool_result", "native_subagent", "native_compaction", "result"]


class RuntimeMessageContent(MessageContent):
    type: RuntimePlainMessageKind = Field()
    runtime_metadata: RuntimeNonTextMetadata


class RuntimeCompactionMessage(MessageContent):
    role: Literal[MessageRole.system]
    type: Literal["native_compaction"] = Field()
    content: AcpCompactionPatch
    runtime_metadata: RuntimeNonTextMetadata

    @model_validator(mode="after")
    def _check_compaction_source(self) -> RuntimeCompactionMessage:
        source = self.runtime_metadata.record.source
        if (not isinstance(source, AcpRecordSource) or source.connection_generation is None
                or source.input_group_id is not None or self.runtime_metadata.tool_call_id is not None
                or self.runtime_metadata.receipt is not None):
            raise ValueError("A compaction observation requires its native session and connection")
        return self


class RuntimeTextMessage(MessageContent):
    role: Literal[MessageRole.assistant]
    type: Literal["text"] = Field()
    content: str = Field()
    runtime_metadata: RuntimeTextMetadata


class RuntimeWorkMessage(MessageContent):
    role: Literal[MessageRole.system]
    type: Literal["native_subagent"] = Field()
    runtime_metadata: RuntimeWorkMetadata


class RuntimePendingWorkMessage(MessageContent):
    role: Literal[MessageRole.system]
    type: Literal["native_subagent"] = Field()
    runtime_metadata: RuntimePendingWorkMetadata
    tool_input: CodexPendingWorkPayload = Field()


class RuntimeTerminalMessage(MessageContent):
    role: Literal[MessageRole.system]
    type: Literal["result"] = Field()
    content: VersionedTurnOutcome
    runtime_metadata: RuntimeTerminalMetadata
    tool_input: RuntimeTerminalPayload = Field()


class RuntimeToolMetadata(RuntimeNonTextMetadata):
    record: RuntimeToolRecord = Field()
    tool_call_id: NativeId = Field()


class RuntimeToolEnvelope(MessageContent):
    runtime_metadata: RuntimeToolMetadata


class RuntimeToolUseMessage(RuntimeToolEnvelope):
    role: Literal[MessageRole.assistant]
    type: Literal["tool_use"] = Field()


class RuntimeToolResultMessage(RuntimeToolEnvelope):
    role: Literal[MessageRole.tool]
    type: Literal["tool_result"] = Field()


class ToolPatchMetadata(RuntimeToolMetadata):
    receipt: None = None


class ToolPatchEnvelope(RuntimeToolEnvelope):
    """Tool patch identity, also checked when its body is outside the page."""

    role: Literal[MessageRole.tool]
    type: Literal["tool_patch"] = Field()
    runtime_metadata: ToolPatchMetadata


class ToolPatchMessage(ToolPatchEnvelope):
    """The complete structured body for a tool update or first snapshot."""

    content: ToolPatch

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        row = handler(self)
        row["content"] = {key: value for key, value in row["content"].items() if key in self.content.model_fields_set}
        return row


def _read_message_tag(value: Any) -> str:
    kind = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    if kind == "tool_patch":
        return "tool_patch"
    if kind == "native_compaction":
        return "native_compaction"
    metadata = value.get("runtime_metadata") if isinstance(value, dict) else getattr(value, "runtime_metadata", None)
    content = value.get("content") if isinstance(value, dict) else getattr(value, "content", None)
    record = metadata.get("record") if isinstance(metadata, dict) else getattr(metadata, "record", None)
    if record is None and not has_versioned_record(kind, content, metadata):
        return "legacy"
    if kind in ("tool_use", "tool_result"):
        return kind
    if kind == "result":
        return "runtime_terminal"
    if kind == "native_subagent":
        source = record.get("source") if isinstance(record, dict) else getattr(record, "source", None)
        if isinstance(source, dict):
            if source.get("kind") == "codex" and source.get("item_id") is not None:
                return "runtime_pending_work"
        elif isinstance(source, CodexRecordSource) and source.item_id is not None:
            return "runtime_pending_work"
        return "runtime_work"
    purpose = record.get("text_purpose") if isinstance(record, dict) else getattr(record, "text_purpose", None)
    return "runtime_text" if purpose is not None else "runtime"


MessageRead = Annotated[
    Annotated[ToolPatchMessage, Tag("tool_patch")]
    | Annotated[RuntimeCompactionMessage, Tag("native_compaction")]
    | Annotated[LegacyMessageContent, Tag("legacy")]
    | Annotated[RuntimeToolUseMessage, Tag("tool_use")]
    | Annotated[RuntimeToolResultMessage, Tag("tool_result")]
    | Annotated[RuntimeMessageContent, Tag("runtime")]
    | Annotated[RuntimeTerminalMessage, Tag("runtime_terminal")]
    | Annotated[RuntimeWorkMessage, Tag("runtime_work")]
    | Annotated[RuntimePendingWorkMessage, Tag("runtime_pending_work")]
    | Annotated[RuntimeTextMessage, Tag("runtime_text")],
    Discriminator(_read_message_tag),
]


class BrowserToolContextRef(BaseModel):
    seq: int
    type: Literal["tool_use", "tool_result", "tool_patch"]
    detail_ref: str
    patch_mode: Literal["snapshot", "update"] | None = None
    tool_patch_omitted: list[Literal["name", "raw_input", "raw_output", "content"]] | None = None
    is_error: bool | None = None
    receipt: ToolReceipt | None = None
    receipt_deferred: Literal[True] | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        result = handler(self)
        if self.receipt_deferred is None:
            result.pop("receipt_deferred", None)
        return result


class RootTextBlock(BaseModel):
    request_id: NativeId
    attempt_id: NativeId
    block_seq: int = Field(ge=0)


class RootTextRange(RootTextBlock):
    """Safe UTF-8 interval and its delivered prefix, excluding a display ellipsis."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)
    prefix_bytes: int = Field(ge=0)
    truncated: bool


class RootTextPreview(BaseModel):
    content: str
    root_text: RootTextRange


class RootTextCommit(RootTextBlock):
    committed_seq: int = Field(ge=0)


class BrowserMessageContent(MessageContent):
    """A disposable browser representation of an original committed row."""

    type: str = Field()
    body_state: Literal["inline", "preview"]
    root_text: RootTextRange | None = Field(default=None, exclude_if=lambda value: value is None)
    detail_ref: str | None = None
    identity_unavailable: bool = False
    native_item_type: Literal["fileChange"] | None = None
    acp_subagent_invocation: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    tool_patch_omitted: list[Literal["name", "raw_input", "raw_output", "content"]] | None = None
    tool_preview_omitted: list[Literal["content", "tool_input"]] | None = None
    tool_context: list[BrowserMessageContent] | None = None
    tool_context_refs: list[BrowserToolContextRef] | None = None
    tool_context_deferred: bool | None = None
    tool_receipt_deferred: Literal[True] | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        # Keep the model's field schema and omit only the absent browser hint.
        result = handler(self)
        if self.native_item_type is None:
            result.pop("native_item_type", None)
        if self.tool_patch_omitted is None:
            result.pop("tool_patch_omitted", None)
        if self.tool_preview_omitted is None:
            result.pop("tool_preview_omitted", None)
        if self.tool_context is None:
            result.pop("tool_context", None)
        if self.tool_context_refs is None:
            result.pop("tool_context_refs", None)
        if not self.tool_context_deferred:
            result.pop("tool_context_deferred", None)
        if self.tool_receipt_deferred is None:
            result.pop("tool_receipt_deferred", None)
        return result


class BrowserToolHistory(BaseModel):
    message: BrowserMessageContent
    predecessors: list[BrowserMessageContent] = Field(max_length=6)
    references: list[BrowserToolContextRef] = Field(max_length=6)


class PendingQuestionInfo(BaseModel):
    question_id: str
    questions: list[dict[str, Any]]
    form: AcpFormInfo | None = Field(default=None, exclude_if=lambda value: value is None)
    message_seq: int | None = None
    deadline: str | None = None
    request_id: str | None = None
    attempt_id: str | None = None
    interaction_policy: Literal["human", "unattended"] | None = None
    wait_mode: Literal["blocking", "optional", "mcp"] | None = None
    snoozed: bool | None = None


class BrowserPendingQuestionInfo(PendingQuestionInfo):
    body_state: Literal["inline", "preview"]
    detail_ref: str | None = None


class DispatchQueueItem(BaseModel):
    request_id: str
    operation: OperationKind
    source: str
    summary: str
    priority: bool = False
    reason_code: str | None = Field(default=None, exclude_if=lambda value: value is None)


class IdleWarning(BaseModel):
    attempt_id: str
    after_seconds: int = Field(description="The attempt's soft warning threshold.")
    idle_seconds: int = Field(description="Elapsed idle seconds when the warning was issued.")
    idle_limit_seconds: int
    idle_policy_source: IdlePolicySource
    in_flight: str | None


class StopTarget(BaseModel):
    kind: Literal["request", "claude_host"]
    request_id: str
    attempt_id: str | None
    revision: int


class DispatchState(BaseModel):
    generation: str
    input_action: InputAction = "send"
    input_reason: InputReason | None = Field(default=None, exclude_if=lambda value: value is None)
    revision: int = 0
    paused: bool = False
    active_request_id: str | None = None
    active_operation: OperationKind | None = None
    stop_target: StopTarget | None = Field(default=None, exclude_if=lambda value: value is None)
    stop_status: Literal["stopping", "unconfirmed"] | None = Field(default=None, exclude_if=lambda value: value is None)
    idle_warning: IdleWarning | None = Field(default=None, exclude_if=lambda value: value is None)
    activity: AttemptActivity | None = Field(default=None, exclude_if=lambda value: value is None)
    items: list[DispatchQueueItem] = []


class SubagentRun(BaseModel):
    """A sub-agent the model spawned inside a turn (native-subagents.md).

    Live UI state, not history: the durable record is the `Task` /
    `collab_tool_call` tool call already in `messages`. Carried on the
    snapshot so a browser reload mid-run doesn't blank the card.
    """

    task_id: str
    tool_use_id: str | None = None
    tool_call_id: str | None = None
    card_id: str | None = None
    native_thread_id: str | None = None
    native_turn_id: str | None = None
    parent_thread_id: str | None = None
    runtime_metadata: RuntimeMetadata | None = None
    status: NativeWorkStatus = "running"
    stop_reason: str | None = None
    # Sequence of the saved App Server status supporting this snapshot.
    status_seq: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    agent_path: str | None = Field(default=None, exclude_if=lambda value: value is None)
    name: str = ""
    description: str = ""
    prompt: str = ""
    summary: str = ""
    tokens: int | None = None
    tool_uses: int | None = None
    duration_ms: int | None = None
    # What it has been doing, newest last (native-subagents.md §5). Carried on
    # the snapshot so a reload mid-run restores the trail, not just the
    # current line.
    steps: list[str] = []


class BrowserSubagentRun(SubagentRun):
    # Derived browser display only; live prompt/summary are not saved bodies.
    display_truncated: bool


class _MessagePageFields(BaseModel):
    """A page of older transcript, oldest-first (polish-2026-09.md §4 B2).

    `oldest_loaded_seq` is the lowest seq in this page and the cursor for the
    next one; `has_more_messages` says whether anything is left before it, so a
    client never has to guess from a short page.
    """

    oldest_loaded_seq: int | None = None
    has_more_messages: bool = False


class MessagePage(_MessagePageFields):
    messages: Sequence[MessageRead] = []


class MessageExportSnapshot(BaseModel):
    """First-read membership and codec inputs, never an authorization grant."""

    model_config = ConfigDict(extra="forbid")
    session_id: str
    user_id: str | None
    through_id: int = Field(ge=0, strict=True)
    expected_count: int = Field(ge=0, strict=True)
    max_seq: int | None = Field(ge=0, strict=True)
    backend: BackendKind
    claude_session_id: str | None
    working_dir: str | None


class MessageExportPage(BaseModel):
    """Complete typed records in ascending sequence within fixed membership."""

    model_config = ConfigDict(extra="forbid")
    snapshot: MessageExportSnapshot
    messages: list[MessageRead]
    next_after_seq: int | None = Field(ge=0, strict=True)
    has_more: bool = Field(strict=True)


class _NativeDetailPageFields(BaseModel):
    """Collected items for the work resolved from a product transcript reference."""

    anchor_seq: int
    child: SubagentRun
    availability: Literal["available", "not_collected"]
    next_after_seq: int | None = None
    has_more: bool = False
    audit_through_seq: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)


class NativeDetailPage(_NativeDetailPageFields):
    messages: Sequence[MessageRead] = []


class ThinkingPreviewInput(BaseModel):
    provider: Literal["antigravity-cli"]
    thinking_block_id: NativeId


THINKING_PREVIEW_CHARS = 16 * 1024


class ThinkingPreview(BaseModel):
    content: str = Field(max_length=THINKING_PREVIEW_CHARS)
    tool_input: ThinkingPreviewInput
    runtime_metadata: RuntimeNonTextMetadata


class _SessionDetailFields(SessionInfo):
    context_state: ContextState | None = None
    context_generation: str | None = None
    context_pending: bool = False
    active_attempt: dict[str, str] | None = None
    thinking_previews: list[ThinkingPreview] = []
    # The transcript is windowed to the most recent MESSAGE_WINDOW messages:
    # 46,000 rows live in this database and the largest single session holds
    # 4,873, which the client used to be handed in full on every open. These two
    # fields are how it asks for the rest (`GET …/messages?before_seq=`).
    oldest_loaded_seq: int | None = None
    has_more_messages: bool = False
    dispatch_state: DispatchState | None = None
    pending_questions: Sequence[PendingQuestionInfo] = []
    # Sub-agents still on screen for this session (native-subagents.md §4).
    subagents: Sequence[SubagentRun] = []
    # High-water mark of the exact returned rows, independent of the sequence
    # allocator and its unconfirmed reservations. Frontends set their dedup
    # baseline so any subsequently-broadcast event with seq <=
    # next_message_seq-1 is treated as already applied.
    next_message_seq: int = 0


class SessionDetail(_SessionDetailFields):
    messages: Sequence[MessageRead] = []


class BrowserSessionDetail(_SessionDetailFields):
    root_text_preview: RootTextPreview | None = None
    root_text_commit: RootTextCommit | None = None
    root_text_recheck: bool = False
    messages: list[BrowserMessageContent] = []
    pending_questions: list[BrowserPendingQuestionInfo] = []
    subagents: list[BrowserSubagentRun] = []


class BrowserMessagePage(_MessagePageFields):
    messages: list[BrowserMessageContent] = []


class BrowserNativeDetailPage(_NativeDetailPageFields):
    messages: list[BrowserMessageContent] = []
    child: BrowserSubagentRun


# Schedules

ScheduleRunOutcome = Literal["success", "failed", "interrupted", "withdrawn", "cancelled_before_start", "legacy/unknown"]


class CancelScheduleFireRequest(BaseModel):
    fire_id: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=64)


class ScheduleInfo(BaseModel):
    invalid_reason: str | None = None
    # The API derives recurrence_label from interval_seconds, cron or run_at.
    # Timezone defines the cron clock and the display zone of one-time runs.
    id: str
    agent_id: str | None = None
    wiki_mode: Literal["auto", "read", "maintain"] | None = None

    name: str
    prompt: str
    interval_seconds: int | None = None
    cron: str | None = None
    timezone: str | None = None
    recurrence_label: str = ""
    enabled: bool
    created_at: str
    # The session the `/schedule` command was created in. When set and still
    # live, each fire appends into that conversation; otherwise a fresh
    # schedule-origin session is materialized. Null for agent/API-created ones.
    origin_session_id: str | None = None
    # One-time schedule: fire once at this ISO datetime then auto-delete.
    # Null for recurring schedules (interval or cron).
    run_at: str | None = None
    active_fire_id: str | None = None
    active_request_id: str | None = None
    active_session_id: str | None = None
    active_session_available: bool | None = None
    active_fired_at: str | None = None
    active_reconciliation_pending: bool = False
    last_completed_fire_id: str | None = None
    last_fired_at: str | None = None
    last_completed_at: str | None = None
    last_run_session_id: str | None = None
    last_run_session_available: bool | None = None
    last_run_outcome: ScheduleRunOutcome | None = None
    last_run_reason: str | None = None
    last_unknown_fire_id: str | None = None
    last_unknown_fired_at: str | None = None
    last_unknown_session_id: str | None = None
    last_unknown_session_available: bool | None = None
    # When this schedule fires next, read from APScheduler's live trigger
    # state. Null when disabled (no job registered). The UI shows it in the
    # sidebar summary row and the Schedules page header.
    next_run_at: str | None = None


class CreateAgentScheduleRequest(BaseModel):
    wiki_mode: Literal["auto", "read", "maintain"] | None = None

    name: str
    prompt: str
    interval_seconds: int = Field(ge=60)
    # Optional execution target; ownership comes from the authorized agent.
    session_id: str | None = None


class CreateScheduleRequest(CreateAgentScheduleRequest):
    agent_id: str = Field(min_length=1)


class ScheduleFromTextRequest(BaseModel):
    """Natural-language schedule: `text` is parsed (rigid fast-path, else AI)
    into a recurrence + prompt. `timezone` is the user's IANA tz (browser-
    detected) so "9am" means their local 9am; `now` lets tests pin the clock."""

    wiki_mode: Literal["auto", "read", "maintain"] | None = None

    text: str = Field(min_length=1)
    timezone: str | None = None
    now: str | None = None
    # The session the command was typed in. Stored on the schedule so each fire
    # appends the run into that same conversation (rather than a throwaway one).
    session_id: str | None = None


@dataclass(frozen=True)
class FileViewerMetadata:
    source: str
    path: str
    absolute_path: str
    canonical_path_id: str
    canonical_directory: ResourceDirectory
    kind: FileKind
    mime_type: str
    size: int


@dataclass(frozen=True)
class FilePickerSources:
    cwd: str | None
    roots: list[str]


class ShowMeResolveRequest(BaseModel):
    # The command argument can be a path or a description.
    text: str = Field(min_length=1)
    mode: Literal["command", "description"] | None = None


class FileLinePosition(BaseModel):
    kind: Literal["lines"]
    start: int
    end: int | None = None


class FileHeadingPosition(BaseModel):
    kind: Literal["heading"]
    slug: str


class InvalidFilePosition(BaseModel):
    kind: Literal["invalid"]
    suffix: str


FilePosition = Annotated[FileLinePosition | FileHeadingPosition | InvalidFilePosition, Field(discriminator="kind")]


class ShowMeEditTarget(BaseModel):
    path: str
    position: FilePosition | None = None
    source: str | None = None


class ShowMeFileResponse(BaseModel):
    metadata: FileViewerMetadata
    target: ShowMeEditTarget
    description: str | None = None


class ShowMeClarificationResponse(BaseModel):
    message: str
    description: str


ShowMeResolveResponse = ShowMeFileResponse | ShowMeClarificationResponse


class ShowMeFileErrorResponse(BaseModel):
    detail: str
    target: ShowMeEditTarget | None = None
    description: str | None = None
    can_search_description: Literal[True] | None = None
    code: Literal[
        "working_directory_unavailable", "target_changed", "source_directory_changed",
        "unsupported", "isolation_unavailable", "auth_required", "auth_probe_unavailable",
    ] | None = None


class AgentScheduleRequest(BaseModel):
    """A schedule an agent sets for itself (schedule-tool.md §3).

    Recurrence is stated outright — exactly one of `cron` (+`timezone`),
    `interval_seconds`, or `run_at` (ISO datetime, fires once). Bounds are
    checked in `schedule_ai.build_explicit_schedule` rather than here, so the
    caller gets one sentence explaining what to pass instead of a pydantic
    constraint dump.
    """

    prompt: str = Field(min_length=1)
    wiki_mode: Literal["auto", "read", "maintain"] | None = None

    name: str | None = None
    cron: str | None = None
    interval_seconds: int | None = None
    run_at: str | None = None
    timezone: str | None = None
    # True: fires append into the conversation the agent asked from, so the
    # run shows up where the schedule was set up. False: each fire gets a
    # throwaway session (continuity comes from agent memory).
    in_session: bool = True


class UpdateScheduleRequest(BaseModel):
    """A change to an existing schedule. Recurrence fields are mutually
    exclusive — setting one clears the other two (a schedule has exactly one
    recurrence), and `timezone` alone re-reads the existing cron in the new
    zone."""

    wiki_mode: Literal["auto", "read", "maintain"] | None = None

    name: str | None = None
    prompt: str | None = None
    interval_seconds: int | None = None
    cron: str | None = None
    run_at: str | None = None
    timezone: str | None = None
    enabled: bool | None = None


# Agents — the durable definition of an assistant (agent-refactor.md §4).


class AgentRead(BaseModel):
    # use_enum_values keeps `backend` as the plain string ("claude-code")
    # both when built from a DB row and when serialized — matches the TEXT
    # column and avoids enum/value juggling at the storage layer.
    model_config = {"use_enum_values": True}

    id: str
    name: str
    description: str = ""
    avatar: str | None = None
    system_prompt: str = ""
    model: str | None = None
    reasoning_effort: str | None = None
    service_tier: Literal["default", "fast"] | None = None
    credential_id: str | None = None
    # Default AI backend for this agent's new sessions (codex-backend.md §4.1).
    # Per-session overrides still win; this is the inherited default.
    backend: BackendKind = BackendKind.claude_code
    mcp_servers: list[str] = []
    # Newline-separated tool/MCP name lists. Empty `tool_allow` = allow all;
    # `tool_deny` wins on conflict.
    tool_allow: str = ""
    tool_deny: str = ""
    # Sub-agents this agent brings with it (native-subagents.md §6), rendered
    # as Claude Code's `--agents` JSON. Empty = the CLI's built-ins only.
    subagents: list[SubagentDefinition] = []
    is_system: bool = False
    archived: bool = False
    # A sidebar shortcut (sidebar-pins.md) and its place among the pinned.
    # Unpinned agents are just as live; the sidebar doesn't list them.
    pinned: bool = True
    pin_order: int | None = None
    created_at: str
    updated_at: str
    active_session_count: int = 0


class PinOrderRequest(BaseModel):
    """The sidebar order of the pinned agents or applications, top first.
    Pinned rows it doesn't name keep their order after the named ones."""

    ids: list[str]


class SubagentDefinition(BaseModel):
    """One sub-agent an Octopus agent can hand to the CLI.

    Mirrors Claude Code's `--agents` JSON: a name the model addresses, a
    description telling it when to reach for this one, the sub-agent's own
    system prompt, and optional tool/model narrowing.
    """

    name: str = Field(min_length=1, max_length=64)
    description: str = ""
    prompt: str = ""
    model: str | None = None
    # Empty = inherit the parent's tools.
    tools: list[str] = []


class AgentCreate(BaseModel):
    model_config = {"use_enum_values": True}

    name: str = Field(min_length=1)
    description: str = ""
    avatar: str | None = None
    system_prompt: str = ""
    model: str | None = None
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=32)
    service_tier: Literal["default", "fast"] | None = None
    credential_id: str | None = None
    backend: BackendKind = Field(
        default_factory=lambda: BackendKind(settings.default_backend),
        validate_default=True,
    )
    # Legacy default for API callers that don't name a set. The UI sends the
    # full built-in list (AgentFormPage's BUILTIN_MCP); a brand-new row that
    # names nothing gets the DB default instead.
    mcp_servers: list[str] = ["ask", "bg"]
    tool_allow: str = ""
    tool_deny: str = ""
    subagents: list[SubagentDefinition] = []


class AgentUpdate(BaseModel):
    # All optional; the route applies only the fields explicitly provided
    # (model_dump(exclude_unset=True)), so passing null clears a nullable
    # field while omitting it leaves the field untouched.
    model_config = {"use_enum_values": True}

    name: str | None = None
    description: str | None = None
    avatar: str | None = None
    system_prompt: str | None = None
    model: str | None = None
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=32)
    service_tier: Literal["default", "fast"] | None = None
    credential_id: str | None = None
    backend: BackendKind | None = None
    mcp_servers: list[str] | None = None
    tool_allow: str | None = None
    tool_deny: str | None = None
    subagents: list[SubagentDefinition] | None = None


class IdentityResponse(BaseModel):
    """Who the account row says you are — a label, deliberately not the token.

    `label` is `OCTOPUS_USER_LABEL` before accounts exist, then the signed-in
    account's username (multi-tenancy.md §3).
    """

    label: str
    user_id: str | None = None
    is_admin: bool = False


class AuthStateResponse(BaseModel):
    """Which era this install is in, for the sign-in screen.

    Before the first account there is no username to ask for, and the way in
    is the install's own token; after it, there is (multi-tenancy.md §9). The
    screen has to know which question to ask, and this is the only thing it may
    learn without being signed in.
    """

    accounts_exist: bool






class LoginRequest(BaseModel):
    username: str
    password: str


class SetupRequest(LoginRequest):
    """Credentials for the first account, exchanged with a setup-only proof."""


class RegisterRequest(BaseModel):
    invite_code: str
    username: str
    password: str


class LoginResponse(BaseModel):
    """The bearer, and who it belongs to.

    The token is readable exactly once — here. The row keeps a digest, so this
    reply is the only opportunity to store it, which is why it comes back with
    the identity rather than needing a second call to find out who you are.
    """

    token: str
    user_id: str
    username: str
    is_admin: bool = False


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class InviteCreateRequest(BaseModel):
    max_uses: _IntegerInput = 1
    ttl_days: _IntegerInput | None = 14


class InviteInfo(BaseModel):
    code: str
    created_at: str
    expires_at: str | None = None
    max_uses: int
    used_count: int
    revoked_at: str | None = None


class WorkspaceInfo(BaseModel):
    """Where this account may put a session's working directory.

    `confined` is False for an install with no accounts, which has never
    restricted anything and must not start (multi-tenancy.md §6).
    """

    workspace: str
    extra_roots: list[str] = []
    confined: bool = True


class WorkspaceFlowRequest(BaseModel):
    flow_id: str = Field(min_length=1, max_length=128)


class WorkspaceSequenceRequest(WorkspaceFlowRequest):
    service_generation: str = Field(min_length=1, max_length=128)
    sequence: int = Field(ge=1, le=9007199254740991, strict=True)


class WorkspaceEditReceipt(BaseModel):
    flow_id: str
    service_generation: str
    sealed_through: int
    previous_generation_retired: bool = False
    workspace: WorkspaceInfo


class ExtraRootsRequest(WorkspaceSequenceRequest):
    """The whole list, not a delta.

    Replacing rather than appending because the list *is* the boundary: a
    caller that can only add can only ever widen it, and reading back what you
    just set is then the only way to know what it says.
    """

    extra_roots: list[str]


class UserDisabledRequest(BaseModel):
    """Disable or restore an account — a body, not a query string.

    A state change reads better as something you send than as something you
    append to a URL, and it keeps this route the same shape as every other
    write on the auth router.
    """

    disabled: bool


class UserInfo(BaseModel):
    id: str
    username: str
    is_admin: bool
    created_at: str
    disabled_at: str | None = None


# Backend credentials


class AuthType(str, Enum):
    api_key = "api_key"
    oauth = "oauth"


class CredentialStatus(str, Enum):
    active = "active"
    needs_reconnect = "needs_reconnect"


class ModelProbeUnavailable(BaseModel):
    """Exit errors retain a text detail. Existing scope conflicts have structured details."""

    code: Literal["exit_pending", "exit_failed"] | None = None
    detail: str | dict[str, str]


class CredentialInfo(BaseModel):
    """Credential metadata returned to clients — never includes the secret.

    Refresh-state fields (Steal Plan B-4 / B-5) are populated for OAuth
    providers that issue short-lived access tokens. Claude Code's
    long-lived `sk-ant-` key leaves them null today; they're here so the
    UI can render "needs reconnect" once a refresh-token provider lands
    without another schema/contract pump.
    """

    id: str
    backend: BackendKind
    label: str
    auth_type: AuthType
    created_at: str
    status: CredentialStatus = CredentialStatus.active
    token_expires_at: str | None = None
    needs_reconnect: bool = False
    last_refresh_error_code: str | None = None


class CreateCredentialRequest(BaseModel):
    backend: BackendKind
    label: str
    auth_type: AuthType = AuthType.api_key
    secret: str = Field(min_length=1)


class UpdateCredentialRequest(BaseModel):
    label: str | None = None
    secret: str | None = Field(default=None, min_length=1)


# Connectors (connectors.md). Installations are global; enablement is
# agent-scoped (the agent_connectors join). Secrets are never returned.


class ConnectorCatalogEntry(BaseModel):
    kind: str
    display_name: str
    category: str
    allows_multiple: bool
    available: bool  # OAuth client id + secret configured (in-app or env)
    scopes: list[str] = []  # OAuth scopes requested at sign-in
    custom: bool = False  # user-defined (deletable) vs built-in
    authorize_url: str | None = None  # configured OAuth authorize endpoint
    setup_url: str | None = None  # provider's app-registration page
    setup_steps: list[str] = []  # in-app "how to register" guidance
    definition_version: str | None = None  # opaque generation token for custom kinds


class ConnectorAffectedAgent(BaseModel):
    id: str
    name: str
    archived: bool


class CustomConnectorImpactResponse(BaseModel):
    kind: str
    definition_version: str
    installation_count: int


class CustomConnectorCreateRequest(BaseModel):
    """Define a brand-new connector kind from the browser (connectors.md
    custom-connectors). Client creds are stored alongside built-in config."""

    kind: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    authorize_url: str = Field(min_length=1)
    token_url: str = Field(min_length=1)
    scopes: list[str] = []
    pkce: bool = False
    api_base: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1)


class ConnectorOAuthClientInfo(BaseModel):
    """Non-secret view of a kind's OAuth client config (for the setup dialog)."""

    kind: str
    configured: bool
    client_id: str | None = None
    source: str | None = None  # "db" | "env" | None
    redirect_uri: str


class SetConnectorOAuthClientRequest(BaseModel):
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1)


class ConnectorInstallationInfo(BaseModel):
    id: str
    kind: str
    label: str
    auth_type: AuthType = AuthType.oauth
    external_account_id: str | None = None
    scopes: list[str] = []
    enable_by_default: bool = False
    needs_reconnect: bool = False
    token_expires_at: str | None = None
    last_refresh_error_code: str | None = None
    created_at: str


class ConnectorOAuthStartRequest(BaseModel):
    kind: str
    label: str | None = None
    installation_id: str | None = Field(default=None, min_length=1)


class ConnectorOAuthStartResponse(BaseModel):
    login_id: str
    authorize_url: str


class ConnectorOAuthStatusResponse(BaseModel):
    status: str  # ConnectorLoginState value
    installation_id: str | None = None
    message: str | None = None


class ConnectorOAuthCancelRequest(BaseModel):
    login_id: str


class UpdateConnectorRequest(BaseModel):
    label: str | None = None
    enable_by_default: bool | None = None


class ConnectorTokenResponse(BaseModel):
    """Internal — returned only to the connector MCP subprocess."""

    access_token: str
    expires_at_epoch: float
    api_base: str | None = None
    grant_stamp: str


class ConnectorRejectionRequest(BaseModel):
    grant_stamp: str = Field(min_length=64, max_length=64)


class ConnectorRejectionResponse(BaseModel):
    disposition: Literal["applied", "obsolete", "gone", "rotation_unconfirmed"]


class AgentConnectorsResponse(BaseModel):
    installation_ids: list[str]


class AgentConnectorBindingsResponse(AgentConnectorsResponse):
    pending_operations: dict[str, UUID]


class SetAgentConnectorsRequest(BaseModel):
    installation_ids: list[str]


class ToggleAgentConnectorRequest(BaseModel):
    # An operation ID selects the prepared request, even if its value is null.
    model_config = ConfigDict(json_schema_extra={"allOf": [{"properties": {"operation_id": False}}]})

    enabled: bool

    @model_validator(mode="before")
    @classmethod
    def legacy_request(cls, data: Any) -> Any:
        if isinstance(data, dict) and "operation_id" in data:
            raise ValueError("An operation ID requires the Connector operation request")
        return data


class ReserveAgentConnectorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    intent_id: UUID


class ApplyAgentConnectorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: UUID
    intent_id: UUID


class AgentConnectorSettlement(BaseModel):
    disposition: Literal["applied", "retired", "unavailable"]
    enabled: bool


class AgentConnectorReservation(BaseModel):
    operation_id: UUID
    reserved: bool
    settlement: AgentConnectorSettlement | None = None


# Notifiers


class NotifierType(str, Enum):
    webhook = "webhook"


class NotifierInfo(BaseModel):
    """Notifier metadata returned to clients.

    `config` is type-specific (e.g. webhook: `{"url": "..."}`). Clients
    treat it as opaque except for the keys they know how to render.
    """

    id: str
    type: NotifierType
    label: str
    config: dict[str, Any] = {}
    enabled: bool = True
    created_at: str


class CreateNotifierRequest(BaseModel):
    type: NotifierType
    label: str = Field(min_length=1)
    config: dict[str, Any] = {}


class UpdateNotifierRequest(BaseModel):
    label: str | None = None
    config: dict[str, Any] | None = None
    enabled: bool | None = None


# Applications (docs/implemented/applications.md §2/§5) — agent-built static web
# apps that Octopus serves under /apps/{id}/ and renders in the main pane.


class ApplicationStatus(str, Enum):
    building = "building"
    ready = "ready"
    failed = "failed"


class ApplicationBackend(BaseModel):
    """Runtime state of an application's own server process.

    A second axis alongside `status`, not folded into it: an app can be
    perfectly built with a crashed backend, or mid-rebuild while the old
    backend still serves (application-backends.md §9).
    """

    #: absent | installing | stopped | starting | running | failed
    state: str = "absent"
    port: int | None = None
    error: str | None = None
    uptime_s: float | None = None
    #: Last lines of install/start output — a dead backend with no log is the
    #: failure this feature exists to avoid.
    log_tail: list[str] = Field(default_factory=list)


class ApplicationDeletion(BaseModel):
    phase: Literal["retiring", "files"]
    keep_files: bool
    error: str | None = None


ApplicationBuildState = Literal[
    "building", "succeeded", "failed", "interrupted", "unconfirmed", "unknown"
]


class ApplicationLatestBuild(BaseModel):
    """Read-only projection of the latest admitted independent request."""

    state: ApplicationBuildState = "unknown"
    request_id: str | None = None
    error: str | None = None


class ApplicationRead(BaseModel):
    model_config = {"use_enum_values": True}

    id: str
    name: str
    description: str = ""
    icon: str | None = None
    # The app's own icon, discovered from its files after each build: either a
    # path relative to the app dir (served via `/apps/{id}/…`) or a `data:`
    # URI to use verbatim. **Server-owned** — absent from Create and Update, so
    # a rebuild can refresh it and a removed icon can clear it without ever
    # overwriting the emoji a user typed. The UI prefers `icon` when set.
    icon_src: str | None = None
    # Present for every application; `state: "absent"` when it ships no
    # executable start.sh.
    backend: ApplicationBackend = Field(default_factory=ApplicationBackend)
    # The agent that built it and the session its build turns run in. Both
    # nullable: an application outlives the agent and the conversation
    # (ON DELETE SET NULL), it just can't be rebuilt without a new one.
    agent_id: str | None = None
    session_id: str | None = None
    app_dir: str
    entrypoint: str = "index.html"
    status: ApplicationStatus = ApplicationStatus.building
    error: str | None = None
    deletion: ApplicationDeletion | None = None
    writer_exit_unconfirmed: bool = False
    latest_build: ApplicationLatestBuild
    # Archived applications keep their row and files but can't be opened;
    # the Applications page lists them with a Restore.
    archived: bool = False
    created_at: str
    updated_at: str
    last_built_at: str | None = None
    # A sidebar shortcut (sidebar-pins.md) and its place among the pinned.
    # An unpinned application still serves; the sidebar doesn't list it.
    pinned: bool = True
    pin_order: int | None = None


class ApplicationCreate(BaseModel):
    name: str = Field(min_length=1)
    # Required: the description IS the brief the agent builds from.
    description: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    icon: str | None = None
    # Free-form extra steer appended to the brief ("use a dark theme", "no
    # emoji"). Optional — the description alone is a valid brief.
    instructions: str = ""
    entrypoint: str = "index.html"


class ApplicationUpdate(BaseModel):
    # All optional; the route applies only explicitly-provided fields.
    name: str | None = None
    description: str | None = None
    icon: str | None = None
    entrypoint: str | None = None


class ApplicationBuildRequest(BaseModel):
    """Another build turn — "add a dark mode", "the header should stick"."""

    prompt: str = Field(min_length=1)


# --------------------------------------------------------------------------
# An application talking to an agent (app-agent-access.md §2). These are the
# app's API, not the SPA's: the caller is a page in the iframe or the app's
# own backend script.
# --------------------------------------------------------------------------


class AppAgentTurnRequest(BaseModel):
    """One message from an application to an agent."""

    message: str = Field(min_length=1)
    wiki_mode: Literal["auto", "read", "maintain"] | None = None
    # What the app wants the agent to look at — the article, the selection,
    # the row. Kept separate from `message` so the agent can be told it's
    # material rather than instructions.
    context: str | None = None
    # Agent name. Omitted → the application's own agent, so the common case
    # needs no configuration.
    agent: str | None = None
    # Omitted → a new conversation; the id comes back in the response.
    conversation_id: str | None = None
    # Names a new conversation (ignored when continuing one).
    title: str | None = None


class AppAgentReply(BaseModel):
    conversation_id: str
    request_id: str
    reply: str
    cost: float | None = None


class AppAgentInfo(BaseModel):
    """An agent as an application sees it: addressable by name, with nothing
    about how it's wired up."""

    name: str
    description: str = ""
    avatar: str = ""
    is_default: bool = False


class AppConversationMessage(BaseModel):
    role: str
    text: str | None = None
    seq: int


class AppConversation(BaseModel):
    id: str
    title: str
    agent_id: str | None = None
    created_at: str
    message_count: int = 0
    running: bool = False


class AppConversationDetail(AppConversation):
    messages: list[AppConversationMessage] = []
