"""Read representations for versioned native runtime facts."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise
from math import isfinite
from typing import Annotated, Any, Literal, NotRequired, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    ValidateAs,
    field_validator,
    model_serializer,
    model_validator,
    with_config,
)
from typing_extensions import TypedDict

NativeId = Annotated[str, Field(min_length=1)]
REQUIRED_VERSIONED_MESSAGE_TYPES = ("tool_patch", "native_compaction")


def has_versioned_record(kind: object, content: Any, metadata: Any) -> bool:
    if kind in REQUIRED_VERSIONED_MESSAGE_TYPES or isinstance(metadata, dict) and "record" in metadata:
        return True
    answer = content.get("final_answer") if kind == "result" and isinstance(content, dict) else None
    return isinstance(answer, dict) and "version" in answer


class _RecordSource(BaseModel):
    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        return {key: value for key, value in handler(self).items() if key in self.model_fields_set}


class CodexRecordSource(_RecordSource):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["codex"]
    thread_id: NativeId
    turn_id: NativeId
    root_thread_id: NativeId
    root_turn_id: NativeId
    item_id: NativeId | None = None
    parent_thread_id: NativeId | None = None
    phase: NativeId | None = None

    @model_validator(mode="after")
    def _check_root(self) -> CodexRecordSource:
        if self.thread_id == self.root_thread_id and (self.turn_id != self.root_turn_id or self.parent_thread_id is not None):
            raise ValueError("Invalid Codex root identity")
        if self.parent_thread_id == self.thread_id:
            raise ValueError("A Codex thread cannot parent itself")
        return self


class ClaudeRecordSource(_RecordSource):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["claude"]
    session_id: NativeId
    message_id: NativeId | None = None
    agent_id: NativeId | None = None
    parent_agent_id: NativeId | None = None

    @model_validator(mode="after")
    def _check_parent(self) -> ClaudeRecordSource:
        if self.parent_agent_id is not None and (self.agent_id is None or self.parent_agent_id == self.agent_id):
            raise ValueError("Invalid Claude agent parent")
        return self


def _no_synthetic_turn(schema: dict[str, Any]) -> None:
    schema["properties"]["turn_id"] = False


class AcpRecordSource(_RecordSource):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra=_no_synthetic_turn)

    kind: Literal["acp"]
    session_id: NativeId
    root_session_id: NativeId
    parent_session_id: NativeId | None = None
    input_group_id: NativeId | None = None
    connection_generation: NativeId | None = None
    child_work_segment: int | None = Field(default=None, ge=0)

    @property
    def command_scope_proven(self) -> bool:
        return self.connection_generation is not None and self.input_group_id is not None and (
            self.session_id == self.root_session_id or
            self.parent_session_id is not None and (self.child_work_segment or 0) > 0
        )

    @model_validator(mode="after")
    def _check_parent(self) -> AcpRecordSource:
        if self.parent_session_id is not None and (
            self.session_id == self.root_session_id or self.parent_session_id == self.session_id
        ):
            raise ValueError("Invalid ACP session parent")
        if self.child_work_segment is not None and (
            self.session_id == self.root_session_id or self.connection_generation is None
        ):
            raise ValueError("A child work segment needs its ACP connection and child session")
        return self


class AgyTranscriptRecordSource(_RecordSource):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra=_no_synthetic_turn)

    kind: Literal["agy_transcript"]
    session_id: NativeId
    root_session_id: NativeId
    record_id: NativeId
    input_group_id: NativeId | None = None


RecordSource = Annotated[
    CodexRecordSource | ClaudeRecordSource | AcpRecordSource | AgyTranscriptRecordSource,
    Field(discriminator="kind"),
]


NativeWorkStatus = Literal["running", "completed", "failed", "cancelled", "interrupted", "unknown"]


class NativeWorkRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    card_id: NativeId
    parent_card_id: NativeId | None = Field(default=None, exclude_if=lambda value: value is None)
    trigger_tool_call_id: NativeId | None = Field(default=None, exclude_if=lambda value: value is None)
    kind: Literal["command"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _check_parent(self) -> NativeWorkRef:
        if self.parent_card_id == self.card_id:
            raise ValueError("A work card cannot parent itself")
        return self


@with_config(ConfigDict(extra="forbid", strict=True))
class NativeWorkPresentation(TypedDict):
    # Omitted fields retain the prior label. An empty string clears it.
    name: NotRequired[str]
    description: NotRequired[str]


class NativeWorkObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra={"allOf": [
        {"anyOf": [
            {"required": ["observation_status"], "properties": {
                "observation_status": {"const": "open"}, "close_reason": {"type": "null"},
            }},
            {"required": ["observation_status", "status"], "properties": {
                "observation_status": {"const": "closed"},
                "status": {"enum": [status for status in get_args(NativeWorkStatus) if status != "running"]},
            }},
        ]},
        {"anyOf": [
            {"required": ["coverage"], "properties": {
                "coverage": {"const": "complete"}, "truncated": {"const": False},
            }},
            {"required": ["coverage"], "properties": {"coverage": {"enum": ["partial", "unavailable"]}}},
        ]},
    ]})

    status: NativeWorkStatus
    stop_reason: NativeId | None = Field(default=None, exclude_if=lambda value: value is None)
    observation_status: Literal["open", "closed"]
    coverage: Literal["complete", "partial", "unavailable"]
    close_reason: NativeId | None = Field(default=None, exclude_if=lambda value: value is None)
    last_activity_at: NativeId | None = Field(default=None, exclude_if=lambda value: value is None)
    truncated: bool = False
    presentation: NativeWorkPresentation | None = Field(default=None, exclude_if=lambda value: value is None)
    audit_tool_call_id: NativeId | None = Field(default=None, exclude_if=lambda value: value is None)
    audit_evidence_seq: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    exit_code: int | None = Field(default=None, ge=-(2**31), le=2**31 - 1, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _check_coverage(self) -> NativeWorkObservation:
        if self.observation_status == "closed" and self.status == "running":
            raise ValueError("Closed observation must report the task disposition or unknown")
        if self.observation_status == "open" and self.close_reason is not None:
            raise ValueError("Open observation cannot have a close reason")
        if self.coverage == "complete" and self.truncated:
            raise ValueError("Truncated observations cannot have complete coverage")
        if self.exit_code is not None and self.status != ("completed" if self.exit_code == 0 else "failed"):
            raise ValueError("Command disposition must match its exit code")
        return self


class _ToolPatchFields(BaseModel):
    """Omitted fields are retained. Explicit null clears scalar fields."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    raw_input: JsonValue = None
    raw_output: JsonValue = None
    content: list[JsonValue] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_payload(self) -> _ToolPatchFields:
        values: list[JsonValue] = [self.raw_input, self.raw_output, self.content]
        while values:
            value = values.pop()
            if isinstance(value, float) and not isfinite(value):
                raise ValueError("Tool patch values must be finite JSON numbers")
            if isinstance(value, dict):
                values.extend(value.values())
            elif isinstance(value, list):
                values.extend(value)
        return self


def _require_update_payload(schema: dict[str, Any]) -> None:
    schema["allOf"] = [{"anyOf": [
        {"required": [field], "properties": {field: shape}}
        for field, shape in schema["properties"].items() if field != "mode"
    ]}]


class ToolPatchUpdate(_ToolPatchFields):
    model_config = ConfigDict(json_schema_extra=_require_update_payload)

    mode: Literal["update"]
    name: NativeId | None = None

    @model_validator(mode="after")
    def _check_change(self) -> ToolPatchUpdate:
        if self.model_fields_set == {"mode"}:
            raise ValueError("Tool patch must carry a change")
        return self


class ToolPatchSnapshot(_ToolPatchFields):
    mode: Literal["snapshot"]
    name: NativeId


ToolPatch = Annotated[ToolPatchUpdate | ToolPatchSnapshot, Field(discriminator="mode")]


class VersionOneRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]

    @field_validator("version", mode="before")
    @classmethod
    def _check_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Runtime record version must be an integer")
        return value


class _AcpCompactionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    compaction_id: str = Field(min_length=1, max_length=1024)
    during_resume: bool


def _check_compaction_block(block: dict[str, Any]) -> dict[str, Any]:
    kind = block.get("type")
    if not isinstance(kind, str) or not kind or kind == "text" and not isinstance(block.get("text"), str):
        raise ValueError("A compaction chunk requires a content block")
    return block


AcpCompactionBlock = Annotated[dict[str, Any], AfterValidator(_check_compaction_block)]


class AcpCompactionStatePatch(_AcpCompactionPatch):
    mode: Literal["update"]
    status: NativeId
    summary: list[AcpCompactionBlock] | None = None
    summary_incomplete: Literal[True] | None = None
    error: str | None = None
    meta: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _check_incomplete_replacement(self) -> AcpCompactionStatePatch:
        if self.summary_incomplete is True and ("summary" not in self.model_fields_set or self.summary is not None):
            raise ValueError("An uncollected compaction replacement must clear the preceding summary")
        return self

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        return {name: value for name, value in handler(self).items() if name in self.model_fields_set}


class AcpCompactionChunk(_AcpCompactionPatch):
    mode: Literal["append"]
    block: AcpCompactionBlock


AcpCompactionPatch = Annotated[AcpCompactionStatePatch | AcpCompactionChunk, Field(discriminator="mode")]


def root_key(source: RecordSource) -> tuple[str, ...]:
    if isinstance(source, CodexRecordSource):
        return source.kind, source.root_thread_id, source.root_turn_id
    if isinstance(source, ClaudeRecordSource):
        return source.kind, source.session_id
    return "acp", source.root_session_id, source.input_group_id or ""


def matches_answer_source(source: RecordSource, expected: RecordSource) -> bool:
    """Match the saved root and any finer message or connection identity."""
    if isinstance(expected, ClaudeRecordSource) and expected.message_id is not None:
        if not isinstance(source, ClaudeRecordSource) or source.message_id != expected.message_id:
            return False
    if isinstance(expected, AcpRecordSource) and expected.connection_generation is not None:
        if not isinstance(source, AcpRecordSource) or source.connection_generation != expected.connection_generation:
            return False
    return root_key(source) == root_key(expected)


def child_key(source: RecordSource) -> tuple[str, ...] | None:
    if isinstance(source, CodexRecordSource):
        return (source.thread_id, source.turn_id) if source.thread_id != source.root_thread_id else None
    if isinstance(source, ClaudeRecordSource):
        return (source.agent_id,) if source.agent_id is not None else None
    return (source.session_id,) if source.session_id != source.root_session_id else None


def is_answer_root(source: RecordSource) -> bool:
    return child_key(source) is None and (
        not isinstance(source, (AcpRecordSource, AgyTranscriptRecordSource)) or source.input_group_id is not None
    )


_ANSWER_ROOT_SCHEMA: dict[str, JsonValue] = {
    "properties": {
        "parent_thread_id": {"type": "null"}, "parent_session_id": {"type": "null"},
        "agent_id": {"type": "null"}, "parent_agent_id": {"type": "null"},
    },
    "if": {"properties": {"kind": {"enum": ["acp", "agy_transcript"]}}},
    "then": {"required": ["input_group_id"], "properties": {"input_group_id": {"type": "string"}}},
}


class CodexAnswerSource(CodexRecordSource):
    parent_thread_id: None = None


class CodexAnswerTextSource(CodexAnswerSource):
    item_id: NativeId = Field()
    phase: Literal["final_answer"] = Field()


class ClaudeAnswerSource(ClaudeRecordSource):
    agent_id: None = None
    parent_agent_id: None = None


class AcpRootSource(AcpRecordSource):
    parent_session_id: None = None


class AcpAnswerSource(AcpRootSource):
    input_group_id: NativeId = Field()


class AgyTranscriptAnswerSource(AgyTranscriptRecordSource):
    input_group_id: NativeId = Field()


AnswerSource = Annotated[
    CodexAnswerSource | ClaudeAnswerSource | AcpAnswerSource | AgyTranscriptAnswerSource,
    Field(discriminator="kind"),
]
AnswerTextSource = Annotated[
    CodexAnswerTextSource | ClaudeAnswerSource | AcpAnswerSource | AgyTranscriptAnswerSource,
    Field(discriminator="kind"),
]


class RuntimeRecord(VersionOneRecord):
    model_config = ConfigDict(json_schema_extra={
        "allOf": [{
            "if": {"required": ["observation"], "properties": {"observation": {"type": "object"}}},
            "then": {"required": ["work"], "properties": {"work": {"type": "object"}}},
        }],
        "if": {"required": ["text_purpose"], "properties": {"text_purpose": {"const": "final_answer"}}},
        "then": {"properties": {
            "work": {"type": "null"},
            "source": {"allOf": [
                _ANSWER_ROOT_SCHEMA,
                {
                    "if": {"properties": {"kind": {"const": "codex"}}},
                    "then": {"required": ["item_id", "phase"],
                             "properties": {"item_id": {"type": "string"}, "phase": {"const": "final_answer"}}},
                },
            ]},
        }},
    })

    source: RecordSource
    work: NativeWorkRef | None = Field(default=None, exclude_if=lambda value: value is None)
    observation: NativeWorkObservation | None = Field(default=None, exclude_if=lambda value: value is None)
    text_purpose: Literal["progress", "final_answer"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _check_evidence(self) -> RuntimeRecord:
        if self.observation is not None and self.work is None:
            raise ValueError("A work observation needs its original card")
        command = self.work is not None and self.work.kind == "command"
        if command:
            if (not isinstance(self.source, AcpRecordSource) or self.observation is None or self.work is None
                    or self.work.trigger_tool_call_id is None):
                raise ValueError("A command work card needs an ACP observation and its original call")
            if not self.source.command_scope_proven or (
                (self.source.child_work_segment is not None) != (self.work.parent_card_id is not None)
            ):
                raise ValueError("A command needs its captured ACP connection and work segment")
            if (self.observation.observation_status == "open") != (self.observation.audit_evidence_seq is not None):
                raise ValueError("Open command observations need a saved audit evidence row")
            if self.observation.exit_code is None and self.observation.status != "unknown":
                raise ValueError("An ACP command disposition requires exit evidence")
        elif self.observation is not None and (
            self.observation.audit_tool_call_id is not None or self.observation.audit_evidence_seq is not None
            or self.observation.exit_code is not None
        ):
            raise ValueError("Only command observations can carry command evidence")
        if self.text_purpose == "final_answer" and (
            self.work is not None or not is_answer_root(self.source) or
            isinstance(self.source, CodexRecordSource) and (not self.source.item_id or self.source.phase != "final_answer")
        ):
            raise ValueError("Final answer text requires native root body evidence")
        return self

    @property
    def backend(self) -> str:
        return {
            "codex": "codex",
            "claude": "claude-code",
            "acp": "antigravity-cli",
            "agy_transcript": "antigravity-cli",
        }[self.source.kind]


@dataclass(frozen=True)
class ToolSourceKey:
    root: tuple[str, ...]
    child: tuple[str, ...] | None
    item: str | None
    card: str | None
    connection_generation: str | None = None
    child_work_segment: int | None = None

    @classmethod
    def from_record(cls, record: RuntimeRecord) -> ToolSourceKey:
        source = record.source
        return cls(root_key(source), child_key(source),
                   source.item_id if isinstance(source, CodexRecordSource) else None,
                   record.work.card_id if record.work else None,
                   source.connection_generation if isinstance(source, AcpRecordSource) else None,
                   source.child_work_segment if isinstance(source, AcpRecordSource) else None)

    def codex_item(self) -> tuple[str, str, str] | None:
        if self.root[0] != "codex" or self.item is None:
            return None
        thread, turn = self.child or self.root[1:]
        return thread, turn, self.item


class RuntimeAttachedWorkRecord(RuntimeRecord):
    """An ordinary activity may carry work only for a proven child subject."""

    # Claude identifies a child by field presence. Other sources prove a
    # child by comparing their IDs with those of the root.
    model_config = ConfigDict(json_schema_extra={"allOf": [{"anyOf": [
        {"properties": {"work": {"type": "null"}}},
        {"required": ["source"], "properties": {"source": {"anyOf": [
            {"type": "object", "required": ["kind", "agent_id"], "properties": {
                "kind": {"const": "claude"}, "agent_id": {"type": "string"},
            }},
            {"type": "object", "required": ["kind"], "properties": {
                "kind": {"enum": ["codex", "acp", "agy_transcript"]},
            }},
        ]}}},
    ]}]})

    @model_validator(mode="after")
    def _check_work_subject(self) -> RuntimeAttachedWorkRecord:
        if self.work is not None and child_key(self.source) is None:
            raise ValueError("A work attachment needs its native child subject")
        return self


class RuntimeProgressRecord(RuntimeAttachedWorkRecord):
    observation: None = Field(default=None, exclude_if=lambda value: value is None)
    text_purpose: Literal["progress"] = Field()


class RuntimeFinalTextRecord(RuntimeRecord):
    source: AnswerTextSource
    work: None = Field(default=None, exclude_if=lambda value: value is None)
    observation: None = Field(default=None, exclude_if=lambda value: value is None)
    text_purpose: Literal["final_answer"] = Field()


class RuntimePlainRecord(RuntimeAttachedWorkRecord):
    text_purpose: None = Field(default=None, exclude_if=lambda value: value is None)
    observation: None = Field(default=None, exclude_if=lambda value: value is None)


class CodexToolSource(CodexRecordSource):
    item_id: NativeId = Field()


class CodexWorkObservationSource(CodexRecordSource):
    item_id: None = None


class RuntimeToolRecord(RuntimePlainRecord):
    source: Annotated[
        CodexToolSource | ClaudeRecordSource | AcpRecordSource | AgyTranscriptRecordSource,
        Field(discriminator="kind"),
    ]


class RuntimeTerminalRecord(RuntimePlainRecord):
    model_config = ConfigDict(json_schema_extra=None)

    source: Annotated[
        CodexAnswerSource | ClaudeAnswerSource | AcpRootSource | AgyTranscriptRecordSource,
        Field(discriminator="kind"),
    ]
    work: None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _check_terminal_subject(self) -> RuntimeTerminalRecord:
        if child_key(self.source) is not None:
            raise ValueError("A terminal record needs its native root subject")
        return self


class RuntimeWorkRecord(RuntimeRecord):
    text_purpose: None = Field(default=None, exclude_if=lambda value: value is None)
    work: NativeWorkRef = Field()


class RuntimeObservedWorkRecord(RuntimeWorkRecord):
    source: Annotated[
        CodexWorkObservationSource | ClaudeRecordSource | AcpRecordSource | AgyTranscriptRecordSource,
        Field(discriminator="kind"),
    ]


class RuntimePendingWorkRecord(RuntimeWorkRecord):
    source: CodexToolSource


@with_config(ConfigDict(extra="allow", strict=True))
class CodexPendingWorkInput(TypedDict):
    native_thread_id: NativeId
    parent_thread_id: NativeId
    native_turn_id: NotRequired[None]


@with_config(ConfigDict(extra="allow", strict=True))
class RuntimeAttemptContext(TypedDict):
    request_id: NativeId
    attempt_id: NativeId


class NativeResponseFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    attempt_id: NativeId
    connection_generation: NativeId
    session_id: NativeId | None
    rpc_id: str | int
    rpc_key: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    method: Literal["session/request_permission", "elicitation/create"]
    local_choice: Literal["cancelled", "unsupported", "accept", "decline", "cancel"]
    protocol_action: Literal["cancelled", "cancel", "error", "accept", "decline"] | None
    delivery: Literal["not_written", "may_have_written", "drained"]
    question_id: NativeId | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _check_disposition(self) -> NativeResponseFact:
        if (self.delivery == "not_written") != (self.protocol_action is None):
            raise ValueError("Native reply action requires evidence of entering the original write")
        permission = self.method == "session/request_permission"
        if self.session_id is None and (permission or self.local_choice != "unsupported" or self.reason != "unsupported_scope"):
            raise ValueError("Missing session for a bound native reply")
        if permission and (self.local_choice != "cancelled" or self.protocol_action not in {None, "cancelled"}):
            raise ValueError("Invalid permission disposition")
        if not permission and (self.local_choice == "cancelled" or self.protocol_action == "cancelled"
                or (self.local_choice == "unsupported" and self.protocol_action not in {None, "cancel", "error"})
                or (self.local_choice != "unsupported" and self.protocol_action not in {None, "cancel", self.local_choice})):
            raise ValueError("Invalid elicitation disposition")
        return self


class PriorNativeResponseAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: NativeId
    attempt_id: NativeId
    replies: list[NativeResponseFact] = Field(min_length=1)


MAX_ACP_STEER_WRITE_ORDER = 255


class AcpGroupOpening(VersionOneRecord):
    """Retain the original session of an opening cited by a failed group terminal."""

    owner_session_id: NativeId


class AcpAnswerGroup(VersionOneRecord):
    """The original possible writes used to prove a committed group answer."""

    owner_session_id: NativeId | None = None
    tail_input_id: NativeId
    steer_writes: dict[NativeId, Annotated[int, Field(ge=1, le=MAX_ACP_STEER_WRITE_ORDER)]] = Field(
        max_length=MAX_ACP_STEER_WRITE_ORDER,
    )

    @model_validator(mode="after")
    def check_writes(self) -> AcpAnswerGroup:
        if self.tail_input_id not in self.steer_writes or len(set(self.steer_writes.values())) != len(self.steer_writes):
            raise ValueError("ACP answer group must identify its distinct writes and effective tail")
        return self


class AcpResumeSteerTail(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    input_id: NativeId
    rpc_id: NativeId
    write_order: int = Field(ge=1, le=MAX_ACP_STEER_WRITE_ORDER)
    opening_stop_reason: NativeId


class AcpSteerContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    protocol: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")
    recipe: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")


ACP_CONFIGURATION_CONTRACT = AcpSteerContract(protocol="acp-v1", recipe="agy-configuration-v2")


class AcpInputGroup(VersionOneRecord):
    """The original writer's possible writes, retained independently of its exit proof."""

    owner_session_id: NativeId
    root_session_id: NativeId
    connection_generation: NativeId
    rpc_id: NativeId
    contract: AcpSteerContract
    coverage: Literal["covered", "configuration_covered", "invalidated"]
    agent_name: str | None = Field(default=None, min_length=1, max_length=96)
    agent_version: str | None = Field(default=None, min_length=1, max_length=96)
    steer_writes: dict[NativeId, Annotated[int, Field(ge=1, le=MAX_ACP_STEER_WRITE_ORDER)]] = Field(
        min_length=1, max_length=MAX_ACP_STEER_WRITE_ORDER,
    )

    @model_validator(mode="after")
    def check_writes(self) -> AcpInputGroup:
        if len(set(self.steer_writes.values())) != len(self.steer_writes):
            raise ValueError("ACP input group must identify distinct writes")
        return self

    @property
    def has_resume_coverage(self) -> bool:
        # Keep unrecognized contracts readable as history without using
        # agreement among their members as proof of a known guarantee.
        if self.contract == ACP_CONFIGURATION_CONTRACT:
            return self.coverage == "configuration_covered"
        return (self.contract.protocol == "acp-v1" and self.coverage == "covered"
                and self.contract.recipe in {"agy-1.5.29-linux-x86_64-bg-new", "agy-negotiated-v1"})


class AcpResumeExit(VersionOneRecord):
    """Retired ACP writer's assessment inputs, scoped by terminal attempt context."""

    owner_session_id: NativeId | None = None
    root_session_id: NativeId
    connection_generation: NativeId
    rpc_id: NativeId
    stop_reason: NativeId
    observations_complete: bool
    host_dispatched: bool
    effects_settled: bool
    steer_tail: AcpResumeSteerTail | None = None
    steer_writes: dict[NativeId, Annotated[int, Field(ge=1, le=MAX_ACP_STEER_WRITE_ORDER)]] | None = Field(
        default=None, max_length=MAX_ACP_STEER_WRITE_ORDER,
    )

    @model_validator(mode="after")
    def check_steer_order(self) -> AcpResumeExit:
        writes = self.steer_writes or {}
        if (len(set(writes.values())) != len(writes)
                or self.steer_tail is not None and writes.get(self.steer_tail.input_id) != self.steer_tail.write_order):
            raise ValueError("ACP exit must identify its actual steer writes and tail order")
        return self


class NativeResponseEvidence(VersionOneRecord):
    current: list[NativeResponseFact] = Field(default_factory=list)
    prior: list[PriorNativeResponseAttempt] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_replies(self) -> NativeResponseEvidence:
        if not self.current and not self.prior:
            raise ValueError("Native response evidence requires a recorded reply")
        return self


@with_config(ConfigDict(extra="allow", strict=True))
class RuntimeTerminalInput(TypedDict):
    attempt_context: RuntimeAttemptContext


# The response keeps the original input dictionaries, including extension fields.
CodexPendingWorkPayload = Annotated[dict[str, Any], ValidateAs(CodexPendingWorkInput, dict)]
RuntimeTerminalPayload = Annotated[dict[str, Any], ValidateAs(RuntimeTerminalInput, dict)]


class VersionedFinalAnswerRef(VersionOneRecord):
    attempt_id: NativeId
    source: AnswerSource
    message_seqs: list[Annotated[int, Field(ge=0, le=9007199254740991)]] = Field(json_schema_extra={"uniqueItems": True})

    @model_validator(mode="after")
    def _check_selection(self) -> VersionedFinalAnswerRef:
        if not is_answer_root(self.source) or any(before >= after for before, after in pairwise(self.message_seqs)):
            raise ValueError("Final answer needs a proven native root and ordered unique sequences")
        return self
