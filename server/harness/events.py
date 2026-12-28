"""Backend-neutral DTOs + errors for the harness layer.

`HarnessEvent` is the normalized event every harness run emits. The session
manager consumes this vocabulary; model_measurement is internal metadata,
never a transcript or WebSocket message. `HarnessCredential` is a resolved
credential ready for a profile to apply at spawn, in one of two shapes selected
by the profile's `credential_style`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from ..context_models import ContextObservation
from ..credential_use import CredentialUse
from ..models import ToolReceipt
from ..runtime_records import (
    AcpAnswerGroup,
    NativeWorkObservation,
    NativeWorkRef,
    RecordSource,
)
from ..usage import UsageGroup
from ..usage.measurement import Measurement

# Bound both retained object overhead and serialized output payload.
EVENT_BUFFER_COUNT = 256
EVENT_BUFFER_BYTES = 1024 * 1024
WORK_OBSERVATION_LIMIT = 32
# Four bounded original identities, the raw state and two copies of the
# stop reason can coexist in a normalized work event under ASCII escaping.
WORK_STATE_EVENT_BYTES = 96 * 1024
ObservationQueueBudget = Literal["work_anchor", "work_state", "work_detail", "history", "coverage"]


@dataclass(frozen=True)
class NativeQuestionRef:
    """Immutable destination; neither a product answer nor a new execution grant."""

    question_id: str
    connection_generation: str
    server_request_id: str | int
    request_id: str
    attempt_id: str
    thread_id: str
    turn_id: str
    item_id: str
    question_ids: tuple[str, ...]
    blocking: bool


@dataclass(frozen=True)
class AcpFormQuestionRef:
    """The original server RPC and its captured execution."""

    question_id: str
    connection_generation: str
    server_request_id: str | int
    request_id: str
    attempt_id: str
    blocking: Literal[True] = True


QuestionRef = NativeQuestionRef | AcpFormQuestionRef


@dataclass(frozen=True)
class QuestionCleanupTarget:
    """The driver's correlation of a local question with one root tool item."""

    thread_id: str
    turn_id: str
    item_id: str
    type: str
    server: str
    tool: str


class HarnessPreparationError(RuntimeError):
    """Preparation failed before model execution; no prompt was dispatched."""

    def __init__(self, message: str, *, error_code: str | None = None,
                 error_details: dict[str, Any] | None = None, failure: FailureClassification = "unclassified") -> None:
        super().__init__(message)
        self.error_code = error_code
        self.error_details = error_details
        self.failure = failure

    @staticmethod
    def pre_send(message: str, code: str) -> HarnessPreSendError:
        return HarnessPreSendError(message, error_code=code)


class HarnessPreSendError(HarnessPreparationError):
    """A locally classified refusal at the original input's write boundary."""


class HarnessDeadlineExceeded(RuntimeError):
    """The captured turn deadline passed before submitting new work."""


@dataclass
class HarnessCredential:
    """Resolved credential, ready for a profile to apply to its subprocess.

    Two shapes, picked by the harness profile's `credential_style`:
      - ``env_secret`` (Claude): ``secret`` is a plaintext API key / OAuth
        token, applied as an env var (ANTHROPIC_API_KEY / CLAUDE_CODE_OAUTH_TOKEN).
      - ``home_dir`` (Codex): ``home_dir`` is a CODEX_HOME directory holding
        ``auth.json``; ``secret`` is unused.

    ``secret`` is plaintext at this point — decrypted upstream by the
    credential resolver. The profile is responsible for never logging it.
    """

    backend: str            # "claude-code" | "codex"
    auth_type: str          # "api_key" | "oauth"
    secret: str = ""        # plaintext key/token (env_secret style)
    home_dir: str | None = None   # CODEX_HOME dir (home_dir style)
    use: CredentialUse | None = field(default=None, repr=False, compare=False)


@dataclass
class SubagentUpdate:
    """One observation of a sub-agent the model spawned inside a turn.

    Claude Code reports `system/task_*` events. Codex reports native
    collaboration items and App Server child events. Antigravity CLI can report
    a saved invocation against an ACP tool call while the child outcome remains
    unknown. Capture and provenance rules are in native-subagents.md.

    Observations describe work owned by the native runtime. Delegations use
    separate Octopus sessions (agent-collaboration.md).
    """

    task_id: str                     # the harness's own id for the run
    tool_use_id: str | None = None   # the parent tool call it belongs to
    tool_call_id: str | None = None
    card_id: str | None = None
    native_thread_id: str | None = None
    native_turn_id: str | None = None
    parent_thread_id: str | None = None
    runtime_metadata: dict[str, Any] | None = None
    status: str = "running"          # running | completed | failed | cancelled | interrupted | unknown
    stop_reason: str | None = None
    name: str = ""                   # "Explore", "general-purpose", a thread id…
    description: str = ""            # what it is doing right now
    prompt: str = ""                 # the brief (first observation only)
    summary: str = ""                # final text (terminal observation)
    tokens: int | None = None
    tool_uses: int | None = None
    duration_ms: int | None = None
    # What it has been doing, newest last — one entry per distinct step the
    # harness reported ("Searching for …", "Fetching https://…"). The card's
    # answer to "what is it doing?", which a single current description can't
    # give for a run that makes eighty tool calls.
    steps: list[str] = field(default_factory=list)
    status_seq: int | None = None  # Session snapshot only, assigned after persistence.
    agent_path: str | None = None  # App Server creation label, independent of the role and task.

    def merged_with(self, older: SubagentUpdate | None, *, description_is_step: bool = False) -> SubagentUpdate:
        """This observation, carrying forward anything it doesn't restate.

        Progress events are partial by design — `task_updated` is only a
        status patch, and `task_notification` doesn't repeat the name. The
        card needs the union, so the merge happens once here rather than in
        every consumer.
        """
        step = self.description if description_is_step else ""
        if older is None:
            return SubagentUpdate(
                **{
                    **self.__dict__,
                    "steps": self.steps or ([step] if step else []),
                }
            )
        record = (self.runtime_metadata or {}).get("record") or {}
        observation = record.get("observation")
        presentation = (observation or {}).get("presentation") or {}
        reason = self.stop_reason or older.stop_reason
        if observation is not None:
            reason = observation.get("stop_reason")
        elif self.native_turn_id and (self.runtime_metadata or {}).get("native"):
            # An App Server child terminal can correct a wait interruption.
            reason = self.stop_reason
        return SubagentUpdate(
            task_id=self.task_id or older.task_id,
            tool_use_id=self.tool_use_id or older.tool_use_id,
            tool_call_id=self.tool_call_id or older.tool_call_id,
            card_id=self.card_id or older.card_id,
            native_thread_id=self.native_thread_id or older.native_thread_id,
            native_turn_id=self.native_turn_id or older.native_turn_id,
            parent_thread_id=self.parent_thread_id or older.parent_thread_id,
            runtime_metadata=self.runtime_metadata or older.runtime_metadata,
            status=self.status or older.status,
            status_seq=self.status_seq,
            stop_reason=reason,
            name=presentation.get("name", self.name or older.name),
            agent_path=self.agent_path or older.agent_path,
            description=presentation.get("description", self.description or older.description),
            prompt=self.prompt or older.prompt,
            summary=self.summary or older.summary,
            tokens=self.tokens if self.tokens is not None else older.tokens,
            tool_uses=(
                self.tool_uses if self.tool_uses is not None else older.tool_uses
            ),
            duration_ms=(
                self.duration_ms
                if self.duration_ms is not None
                else older.duration_ms
            ),
            steps=self.steps or _extend_steps(older.steps, step),
        )


# How many steps a run remembers. Long enough to read the shape of an
# eighty-tool-call research run, short enough that the snapshot stays small.
MAX_SUBAGENT_STEPS = 40


def _extend_steps(steps: list[str], description: str) -> list[str]:
    """The trail with `description` appended, if it is actually new.

    Progress events repeat the current step while a single tool call runs, so
    appending blindly would fill the trail with the same line.
    """
    if not description or (steps and steps[-1] == description):
        return list(steps)
    return [*steps, description][-MAX_SUBAGENT_STEPS:]


@dataclass(frozen=True)
class ChildToolCall:
    """One decoded child tool frame shared by the events it produces."""

    key: str
    name: str
    targets: tuple[str, ...]
    completed: bool
    state_targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class NativeFramePosition:
    line: int
    wire_bytes: int


# Only unclassified events permit the consumer to examine provider fields.
type FailureKind = Literal["auth", "refused", "stale_session", "transient"]
type FailureClassification = Literal["unclassified", "checked_no_evidence"] | FailureKind


@dataclass(slots=True, kw_only=True)
class _EventProvenance:
    """Keep internal source evidence outside the serialized event dictionary."""

    frame_position: NativeFramePosition | None = field(default=None, repr=False, compare=False)
    measurement: Measurement | None = field(default=None, repr=False)
    # A result and its breakdown must win or lose replay admission together.
    result_measurements: UsageGroup[Measurement] | None = field(default=None, repr=False)
    failure: FailureClassification = field(default="unclassified", repr=False, compare=False)
    # ACP can share the opening input's values with its adjacent patch.
    shared_input_bytes: int = field(default=0, repr=False, compare=False)


@dataclass
class HarnessEvent(_EventProvenance):
    """Normalized event emitted by any harness run.

    The vocabulary mirrors what session_manager already broadcasts on WS,
    so the front-end doesn't change when we swap the underlying CLI.
    """

    # text_delta is broadcast-only: a partial chunk of the text block still
    # being written. The completed `text` event always follows and is what
    # gets persisted (inline-steering.md §4 S1).
    # `subagent` is broadcast-only too: the durable record of a sub-agent is
    # the Task/collab tool call and its result, already persisted
    # (native-subagents.md §4).
    type: str  # text | text_delta | thinking | tool_use | tool_result | result | error | question_request | session_started | subagent
    context: ContextObservation | None = field(default=None, repr=False, kw_only=True)
    content: str | None = None
    tool_name: str | None = None
    tool_input: dict[str, Any] | None = None
    tool_use_id: str | None = None
    tool_call_id: str | None = field(default=None, kw_only=True)
    observation_source: RecordSource | None = field(default=None, kw_only=True, repr=False)
    observation_work: NativeWorkRef | None = field(default=None, kw_only=True, repr=False)
    work_observation: NativeWorkObservation | None = field(default=None, kw_only=True, repr=False)
    # The driver bounds optional work details before handing them off.
    # Card anchors and state changes use their own reliable reserve.
    observation_budget: ObservationQueueBudget | None = field(default=None, kw_only=True, repr=False)
    tool_patch: dict[str, Any] | None = field(default=None, kw_only=True)
    host_tool_key: tuple[str, str, str, str, str | None] | None = field(default=None, kw_only=True)
    child_tool: ChildToolCall | None = field(default=None, kw_only=True)
    opens_child: bool = field(default=False, kw_only=True)
    opened_children: tuple[str, ...] = field(default=(), kw_only=True, repr=False)
    # A result lists the targets of its accompanying child observations.
    observed_children: tuple[str, ...] = field(default=(), kw_only=True)
    continued_children: tuple[str, ...] = field(default=(), kw_only=True)
    observes_child: bool = field(default=False, kw_only=True)
    subagent_status_observed: bool = field(default=True, kw_only=True)
    continues_child: bool = field(default=False, kw_only=True)
    runtime_metadata: dict[str, Any] | None = None
    # Runtime-only classification of a completed text block. Drivers that
    # distinguish child output and final answers set it before publication.
    text_purpose: Literal["root_final", "child"] | None = field(default=None, kw_only=True)
    # Text and terminal facts share a driver-owned group only when the driver
    # can prove which already observed root text belongs to the reply.
    answer_source: RecordSource | None = field(default=None, kw_only=True, repr=False)
    answer_group: int | None = field(default=None, kw_only=True, repr=False)
    native_stop_reason: str | None = field(default=None, kw_only=True, repr=False)
    native_question: QuestionRef | None = None
    identity_checked: bool = field(default=False, repr=False)
    is_error: bool = False
    error_code: str | None = None
    cost: float | None = None
    session_id: str | None = None  # backend's resume id (carried on `result`)
    duration_ms: float | None = None
    num_turns: int | None = None
    # Set only on `subagent` events.
    subagent: SubagentUpdate | None = None
    child_identity: str | None = field(default=None, kw_only=True)
    raw: dict[str, Any] | None = field(default=None, repr=False)
    # Provider error payload, interpreted by the driver and retained as a
    # diagnostic even when the business outcome was selected before it arrived.
    error_details: dict[str, Any] | None = field(default=None, repr=False)


@dataclass(kw_only=True)
class AcpToolSettlement(HarnessEvent):
    """Carry evidence for the tracker when the output lives in a tool patch."""

    receipt_candidate: ToolReceipt | None = field(default=None, repr=False)


@dataclass
class AcpPromptResult(HarnessEvent):
    """A matched ACP prompt result subject to the original input proof."""

    group_answer_start: int | None = field(default=None, kw_only=True, repr=False)
    answer_group_proof: AcpAnswerGroup | None = field(default=None, kw_only=True, repr=False)
    group_responses_incomplete: bool = field(default=False, kw_only=True, repr=False)


def event_payload_size(event: HarnessEvent) -> int:
    return sum(len(part) for part in json.JSONEncoder(ensure_ascii=True, default=vars).iterencode(event))


def shared_opening_bytes(opening: HarnessEvent, patch: HarnessEvent) -> int:
    if (patch.shared_input_bytes and opening.type == "tool_use" and opening.tool_call_id == patch.tool_call_id
            and opening.frame_position is patch.frame_position and opening.observation_budget is None):
        return patch.shared_input_bytes
    return 0


class HarnessOneshotError(Exception):
    """A one-shot (`run_oneshot`) model call failed. `code` is a stable
    machine token (``not_found`` | ``timeout`` | ``failed`` | ``bad_output``
    | ``empty``) the caller maps to a domain-specific, user-facing message
    (e.g. schedule parsing → ScheduleParseError)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
