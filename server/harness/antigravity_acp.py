"""One Antigravity ACP connection and its owned conversation attempt."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import cached_property, partial
from pathlib import Path
from typing import Any, Literal

from ..acp_form import (
    AcpFormInfo,
    AcpFormSource,
    SensitiveAcpForm,
    form_schema_numbers_are_lossless,
    validate_form_request,
)
from ..acp_stop_reasons import acp_prompt_stop
from ..aio import complete_cleanup
from ..antigravity_output import (
    ACP_FILE_KINDS,
    ACP_PATH_ARGUMENTS,
    ACP_READ_ONLY_KINDS,
    ACP_TOOL_TERMINAL,
    ACP_UNNAMED_TOOL,
    acp_file_path_groups,
    is_acp_command_observation,
    is_acp_subagent_invocation,
)
from ..config import settings
from ..diagnostics import (
    credential_literals,
    diagnostic_data,
    diagnostic_text,
    safe_diagnostic,
)
from ..mcp_identity import McpInputBinding
from ..models import THINKING_PREVIEW_CHARS, ToolReceipt
from ..runtime_output_capture import COMMAND_OUTPUT_BYTES, CapturedText
from ..runtime_records import (
    ACP_CONFIGURATION_CONTRACT,
    MAX_ACP_STEER_WRITE_ORDER,
    AcpAnswerGroup,
    AcpAnswerSource,
    AcpInputGroup,
    AcpRecordSource,
    AcpResumeExit,
    AcpResumeSteerTail,
    AcpSteerContract,
    NativeWorkRef,
)
from ..session_operations import CompactResult
from ..submission_models import AcpHistoryInstallation, AcpNativeInputEvidence
from ..unicode_text import evidence_bytes
from ..usage import count
from ..usage.measurement import Measurement
from ._agy_acp_children import (
    AcpChild,
    AcpChildCapacityExceeded,
    AcpChildren,
    AcpInvocationPreview,
    scoped_file_paths,
)
from ._agy_acp_codec import (
    AcpCapabilities,
    AcpConnection,
    AcpProtocolError,
    AcpRpcError,
    activity_content_block,
    encode_frame,
    initialize_params,
    new_rpc_id,
    object_fields,
    prompt_stop_reason,
    require_envelope,
)
from ._agy_acp_compaction import COMPACTION_UPDATES, AcpCompactionGaps, AcpCompactions
from ._agy_acp_messages import AcpMessageFrame, AcpSessionMessages
from .antigravity_history import (
    HISTORY_LOAD_TIMEOUT,
    AcpHistoryBudget,
    AcpHistoryReplay,
    history_commitment,
    private_input_block,
)
from .antigravity_mcp import AntigravityAskSettings
from .antigravity_redaction import (
    AcpOutputRedactor,
    AcpTextFrame,
    json_text_bytes,
    redact_tool_update,
)
from .antigravity_steering import bound_mcp_routes
from .driver import (
    MAX_PENDING_STEERS,
    InputDispatch,
    InputTarget,
    RunDriver,
    SteeringBlock,
    SteerNotAccepted,
)
from .driver_host import (
    BusinessInputScope,
    DriverHost,
    NativeInputRecorder,
    NativeReply,
    NativeReplyEvidence,
    NativeRequest,
)
from .events import (
    EVENT_BUFFER_BYTES,
    EVENT_BUFFER_COUNT,
    WORK_OBSERVATION_LIMIT,
    AcpFormQuestionRef,
    AcpPromptResult,
    AcpToolSettlement,
    HarnessDeadlineExceeded,
    HarnessEvent,
    HarnessOneshotError,
    HarnessPreparationError,
    NativeFramePosition,
    SubagentUpdate,
    event_payload_size,
)
from .model_settings import (
    ModelControlError,
    NativeModelDefaults,
    resolve_antigravity_effort,
    resolve_antigravity_model,
)
from .profile import (
    McpServerEntry,
    ParseOutput,
    RuntimeProfile,
    TurnContext,
)
from .tool_identity import RECEIPT_TOOLS, AcpReceiptEvidence, acp_receipt_candidates

logger = logging.getLogger(__name__)

CONTROL_TIMEOUT = 20.0
COMPACT_ADVERTISEMENT_TIMEOUT = 1.0
METHOD_NOT_FOUND = -32601
RPC_ID_RESERVE = "octopus:" + "0" * 32
SESSION_ID_RESERVE = "0" * 256
CHALLENGE_RESERVE = "0" * 48
ACP_INPUT_FIELD = "octopus_input_token"


def _tool_call_id(update: dict[str, Any]) -> str:
    identifier = update.get("toolCallId")
    if not isinstance(identifier, str) or not identifier:
        raise AcpProtocolError("ACP tool update lacks its original call identity")
    return identifier


def _config_option_list(update: dict[str, Any]) -> list[Any]:
    options = update.get("configOptions", [])
    if not isinstance(options, list):
        raise AcpProtocolError("ACP configOptions is not a list")
    return options


_OUTPUT_CHUNKS = ("agent_message_chunk", "agent_thought_chunk")
_MESSAGE_CHUNKS = ("user_message_chunk", *_OUTPUT_CHUNKS)
_TOOL_UPDATES = ("tool_call", "tool_call_update")
_SESSION_MESSAGE_UPDATES = ("session_message", "session_message_chunk")
_TOOL_TERMINAL = ACP_TOOL_TERMINAL
_TOOL_STATUSES = ("pending", "in_progress", *_TOOL_TERMINAL)
_TOOL_PATCH_FIELDS = {"name": "name", "rawInput": "raw_input", "rawOutput": "raw_output", "content": "content"}
_TOOL_FILE_KINDS = (*ACP_FILE_KINDS, "read")
_PLAIN_TOOL_OUTPUT_BYTES = 64 * 1024
_TOOL_PROGRESS_PATH_LIMIT = 32
_THINKING_BLOCK_BYTES = 16 * 1024
_ROOT_TEXT_CHARS = 4 * 1024
_ROOT_TEXT_BLOCK_BYTES = 256 * 1024
_ROOT_WIRE_BATCH_CHARS = 64 * 1024
_TEXT_CHUNK_EVENTS = {"thinking", "text_delta", "native_empty_answer_chunk"}
_TEXT_EVENT_MARGIN = 64
_MAX_ESCAPED_CHAR_BYTES = 12
_CHILD_TEXT_CHARS = 2048
# Bound reassembled child text before JSON escaping and Harness handoff.
_CHILD_ANSWER_FRAME_CHARS = 64 * 1024


@dataclass
class _OutputStream:
    redactor: AcpOutputRedactor | None
    thinking: HarnessEvent | None = None
    child_session_id: str | None = None
    thinking_bytes: int = 0
    thinking_json_bytes: int = 0
    thinking_capacity: int = 0
    thinking_preview_capacity: int = 0


def _text_prefix(text: str, *, json_bytes: int, utf8_bytes: int | None = None) -> str:
    """Fit whole characters from one bounded matcher slice."""
    low, high = 0, min(len(text), json_bytes)
    while low < high:
        end = (low + high + 1) // 2
        prefix = text[:end]
        if json_text_bytes(prefix) <= json_bytes and (utf8_bytes is None or len(evidence_bytes(prefix)) <= utf8_bytes):
            low = end
        else:
            high = end - 1
    return text[:low]


def _thinking_block(event: HarnessEvent, *, truncated: bool = False) -> HarnessEvent:
    return replace(event, content="", tool_input={
        **(event.tool_input or {}), "thinking_block_id": secrets.token_hex(16),
        **({"thinking_truncated": True} if truncated else {}),
    })


def _content_capacity(envelope: int, *, target: int = EVENT_BUFFER_BYTES) -> int:
    available = EVENT_BUFFER_BYTES - envelope
    # Keep room for a whole escaped Unicode scalar even with a large source.
    margin = min(_TEXT_EVENT_MARGIN, max(0, available - _MAX_ESCAPED_CHAR_BYTES))
    return min(available - margin, max(target // 2, target - envelope))


def _output_text(update: dict[str, Any]) -> str | None:
    if update.get("sessionUpdate") not in _OUTPUT_CHUNKS:
        return None
    content = object_fields(update.get("content"))
    text = content.get("text")
    return text if content.get("type") == "text" and isinstance(text, str) else None


def _chunk_event(kind: str, text: str, source: AcpRecordSource, child: AcpChild | None = None) -> HarnessEvent:
    if kind == "agent_thought_chunk":
        return HarnessEvent(type="thinking", content=text, tool_input={"provider": "antigravity-cli"},
                            observation_source=source, observation_work=child.work if child else None,
                            identity_checked=child is None)
    return HarnessEvent(type="text_delta", content=text, observation_source=source,
                        observation_work=child.work if child else None, answer_source=source if child is None else None,
                        identity_checked=child is None)


def _require_replay_update(update: dict[str, Any]) -> str:
    kind = update.get("sessionUpdate")
    if not isinstance(kind, str) or not kind:
        raise AcpProtocolError("ACP replay update lacks its type")
    if kind in _TOOL_UPDATES:
        _tool_call_id(update)
    elif kind in _MESSAGE_CHUNKS:
        content = object_fields(update.get("content"))
        block_type = content.get("type")
        if not isinstance(block_type, str) or not block_type or (
            block_type == "text" and not isinstance(content.get("text"), str)
        ):
            raise AcpProtocolError("ACP replay message lacks a valid content block")
    elif kind == "config_option_update":
        _config_option_list(update)
    return kind


def _text_diagnostic(text: str) -> str | None:
    text = text.lstrip()
    if text.startswith("⚠ failed to construct executor: tool name conflict:"):
        return "antigravity_executor_failed"
    if text.startswith("⚠ Individual quota reached."):
        return "quota_exceeded"
    return None


@dataclass
class _OpeningReplay:
    """Match the sent text blocks before the provider's first assistant record."""

    session_id: str
    expected: tuple[str, ...]
    phase: Literal["live", "closing", "closed", "loading", "verified"] = "live"
    matched: int = 0
    boundary: bool = False
    mismatch: bool = False
    joined_inputs: bool = False
    uncontested_refusals: set[str] = field(default_factory=set)

    def update(self, params: dict[str, Any], *, grouped_opening: bool = False) -> None:
        if self.phase != "loading" or self.mismatch:
            return
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            self.mismatch = True
            return
        if session_id != self.session_id:
            return
        update = object_fields(params.get("update"))
        try:
            kind = _require_replay_update(update)
        except AcpProtocolError:
            self.mismatch = True
            return
        if self.boundary:
            return
        if kind == "user_message_chunk":
            content = object_fields(update.get("content"))
            if grouped_opening:
                return
            if (self.matched >= len(self.expected) or content.get("type") != "text"
                    or content.get("text") != self.expected[self.matched]):
                self.mismatch = True
            else:
                self.matched += 1
        elif kind in ("agent_message_chunk", "agent_thought_chunk"):
            content = object_fields(update.get("content"))
            text = content.get("text")
            self.boundary = content.get("type") == "text" and isinstance(text, str) and bool(text)
            self.mismatch = not self.boundary
        elif kind == "tool_call":
            self.boundary = True

    def finish(self, result: dict[str, Any], *, grouped_opening: bool | None = None) -> None:
        matched = self.matched == len(self.expected) if grouped_opening is None else grouped_opening
        valid = (self.phase == "loading" and self.boundary and not self.mismatch and matched
                 and result.get("sessionId") == self.session_id)
        if not valid:
            raise AcpProtocolError("ACP load did not return the complete first user message in the original session")
        self.phase = "verified"


@dataclass(frozen=True)
class _AcpToolDisplay:
    capture: dict[str, Any] = field(default_factory=dict)
    raw_budget: int | None = None
    content_budget: int | None = None
    raw_text_digest: bytes | None = None
    raw_text_capture: CapturedText | None = None
    raw_echo_decoded: bool = False
    captured_blocks: dict[int, _CapturedToolBlock] = field(default_factory=dict)
    echo_positions: tuple[int, ...] = ()


@dataclass(frozen=True)
class _AcpToolObservation:
    fields: dict[str, Any]
    display: _AcpToolDisplay


@dataclass
class _AcpToolCall:
    id: str
    name: str
    fields: dict[str, Any]
    observed_paths: set[str]
    ambiguous_paths: bool
    display: _AcpToolDisplay
    size: int
    unclassified: _AcpToolObservation | None = None
    receipts: dict[str, AcpReceiptEvidence] = field(default_factory=dict)
    pending_settlement: AcpToolSettlement | None = None
    input_digest: bytes | None = None
    preview: AcpInvocationPreview | None = None
    # Both tool patches and late dispatch evidence can publish this call.
    last_invocation: bytes | None = None

    @property
    def complete(self) -> bool:
        return self.fields.get("status") in _TOOL_TERMINAL


def _tool_output_content(blocks: list[Any]) -> list[tuple[Any, ...]]:
    """Keep output for activity comparison. Display fields stay in the wire patch."""
    output: list[tuple[Any, ...]] = []
    for value in blocks:
        block = object_fields(value)
        kind = block.get("type")
        if kind == "diff":
            old, new = block.get("oldText"), block.get("newText")
            if isinstance(new, str) and (old is None or isinstance(old, str)) and (old or new):
                output.append(("diff", old, new))
        if kind != "content":
            continue
        if (content := activity_content_block(block.get("content"))) is not None and content[1]:
            output.append(content)
    return output


def _file_path_claims(groups: tuple[tuple[str | None, ...], ...]) -> tuple[set[str], bool]:
    paths = {path for group in groups for path in group if path is not None}
    return paths, any(set(group) != paths for group in groups if group)


def _plain_tool_text(value: Any) -> str | None:
    if not isinstance(value, dict) or value.keys() != {"type", "content"} or value["type"] != "content":
        return None
    block = value["content"]
    if (isinstance(block, dict) and block.keys() == {"type", "text"}
            and block["type"] == "text" and isinstance(block["text"], str)):
        return block["text"]
    return None


def _text_digest(text: str) -> bytes:
    return hashlib.sha256(evidence_bytes(text)).digest()


def _tool_echo_text(output: Any, *, decode: bool) -> str | None:
    if isinstance(output, dict):
        text = output.get("output")
        return text if isinstance(text, str) else None
    if not isinstance(output, str):
        return None
    # MCP can serialize its text block into rawOutput and also send the
    # decoded text through ACP content. Keep the original JSON display body.
    if decode and output.lstrip().startswith(("[", "{")):
        try:
            body = json.loads(output)
        except (ValueError, RecursionError):
            return output
        items = body.get("content") if isinstance(body, dict) else body
        if isinstance(items, list) and len(items) == 1:
            echo = _plain_tool_text({"type": "content", "content": items[0]})
            if echo is not None:
                return echo
    return output


@dataclass(frozen=True)
class _CapturedToolBlock:
    digest: bytes
    capture: CapturedText


def _capture_tool_blocks(
    blocks: list[Any], budget: int, prior: dict[int, _CapturedToolBlock],
) -> tuple[list[Any], dict[int, _CapturedToolBlock]]:
    text_blocks = [(index, text) for index, block in enumerate(blocks) if (text := _plain_tool_text(block)) is not None]
    if not text_blocks:
        return blocks, {}
    # Quotes and block envelopes are structural bytes. Split the text
    # allowance even when there are too many blocks for a notice in each one.
    single = len(text_blocks) == 1
    allowance = budget if single else budget // len(text_blocks) + 2
    saved = list(blocks)
    captures = {}
    for index, text in text_blocks:
        block = prior.get(index)
        source = CapturedText(text, len(text)) if block is None else block.capture
        capture = source.fit(allowance, inline_notice=single)
        captures[index] = _CapturedToolBlock(_text_digest(text) if block is None else block.digest, capture)
        saved[index] = {"type": "content", "content": {"type": "text", "text": capture.body}}
    return saved, captures


def _restore_content_echoes(previous: _AcpToolObservation) -> tuple[list[Any], dict[int, _CapturedToolBlock]]:
    saved = previous.fields["content"]
    prior = previous.display
    output = previous.fields["rawOutput"]
    raw_capture = prior.raw_text_capture
    text = raw_capture.body if raw_capture else _tool_echo_text(output, decode=prior.raw_echo_decoded)
    assert text is not None and prior.raw_text_digest is not None
    echo = {"type": "content", "content": {"type": "text", "text": text}}
    echo_capture = _CapturedToolBlock(prior.raw_text_digest, raw_capture) if raw_capture else None
    positions = set(prior.echo_positions)
    blocks: list[Any] = []
    captures: dict[int, _CapturedToolBlock] = {}
    stored_index = 0
    for index in range(len(saved) + len(positions)):
        if index in positions:
            blocks.append(echo)
            item = echo_capture
        else:
            blocks.append(saved[stored_index])
            item = prior.captured_blocks.get(stored_index)
            stored_index += 1
        if item is not None:
            captures[index] = item
    return blocks, captures


def _capture_tool_display(
    fields: dict[str, Any], update: dict[str, Any], previous: _AcpToolObservation | None, *, command: bool, budget: int | None,
) -> _AcpToolDisplay:
    """Keep one safe body per field and retain the digest of its full text."""
    prior = previous.display if previous is not None else _AcpToolDisplay()
    capture = dict(prior.capture)
    digest = prior.raw_text_digest
    raw_capture = prior.raw_text_capture
    decoded_echo = prior.raw_echo_decoded
    raw_changed = "rawOutput" in update
    content_changed = "content" in update
    # Each retained field carries its own display budget. A first
    # classification can apply to an already observed value.
    raw_budget = None
    if "rawOutput" in fields:
        raw_budget = budget if raw_changed or prior.raw_budget is None else prior.raw_budget
    project_raw = (raw_changed or (raw_budget is not None and prior.raw_budget is None)
                   or (content_changed and raw_budget is None and isinstance(fields.get("rawOutput"), str)))
    content_budget = budget if content_changed or prior.content_budget is None else prior.content_budget
    captured_blocks = {} if content_changed else prior.captured_blocks
    echoes = () if content_changed or project_raw else prior.echo_positions
    if project_raw and not content_changed and previous is not None and prior.echo_positions:
        fields["content"], captured_blocks = _restore_content_echoes(previous)
        content_changed = True
    if project_raw:
        output = fields["rawOutput"]
        command_fields = output if command and isinstance(output, dict) else None
        text_fields, text_key = (command_fields, "output") if command_fields is not None else (fields, "rawOutput")
        text = text_fields.get(text_key)
        compared = None
        if isinstance(output, str):
            # A raw string from a classified native tool is literal text.
            # Elsewhere an exact ACP text block also proves literal equality.
            blocks = fields.get("content")
            decode = raw_budget is None and not (
                isinstance(blocks, list) and any(_plain_tool_text(block) == output for block in blocks)
            )
            compared = _tool_echo_text(output, decode=decode)
        elif command_fields is not None:
            compared = text
        decoded_echo = isinstance(output, str) and compared != output
        digest = _text_digest(compared) if isinstance(compared, str) else None
        capture.pop("raw_output", None)
        raw_capture = None
        if raw_budget is not None:
            if isinstance(text, str):
                raw_capture = CapturedText(text, len(text)).fit(raw_budget)
                capture["raw_output"] = raw_capture.metadata
                fields["rawOutput"] = raw_capture.body if command_fields is None else {**command_fields, "output": raw_capture.body}
            elif text is None:
                capture["raw_output"] = {"state": "null" if text_key in text_fields else "absent"}
    if ((project_raw or content_changed) and digest is not None
            and isinstance(blocks := fields.get("content"), list)):
        unique: list[Any] = []
        retained = {}
        redundant = []
        for index, block in enumerate(blocks):
            captured = captured_blocks.get(index)
            plain = _plain_tool_text(block)
            if plain is not None and (captured.digest if captured is not None else _text_digest(plain)) == digest:
                redundant.append(index)
                continue
            if captured is not None:
                retained[len(unique)] = captured
            unique.append(block)
        fields["content"], captured_blocks = unique, retained
        echoes = tuple(redundant)
    if content_budget is not None and (content_changed or prior.content_budget is None):
        if isinstance(blocks := fields.get("content"), list):
            fields["content"], captured_blocks = _capture_tool_blocks(blocks, content_budget, captured_blocks)
    capture.pop("content", None)
    if captured_blocks:
        omitted = sum(block.capture.omitted for block in captured_blocks.values())
        capture["content"] = {"state": "head_tail" if omitted else "inline",
                              "received_chars": sum(block.capture.received for block in captured_blocks.values()),
                              "omitted_chars": omitted}
    return _AcpToolDisplay(capture=capture, raw_budget=raw_budget, content_budget=content_budget,
                           raw_text_digest=digest, raw_text_capture=raw_capture,
                           raw_echo_decoded=decoded_echo, captured_blocks=captured_blocks, echo_positions=echoes)


def _changes_to_tool_fields(fields: dict[str, Any], display: _AcpToolDisplay, previous: _AcpToolCall | None) -> dict[str, Any]:
    changes = {}
    for wire_field, stored_field in _TOOL_PATCH_FIELDS.items():
        if wire_field == "name" or wire_field not in fields:
            continue
        value = fields[wire_field]
        if previous is None or wire_field not in previous.fields:
            changes[stored_field] = value
            continue
        old_value = previous.fields[wire_field]
        # The Reader selects one last writer per field, including when only
        # the counts change and the retained text has identical bytes.
        if (display.capture.get(stored_field) != previous.display.capture.get(stored_field)
                or value is not old_value and json.dumps(value, sort_keys=True) != json.dumps(old_value, sort_keys=True)):
            changes[stored_field] = value
    return changes


def _unnamed_command_log(fields: dict[str, Any], inputs: dict[str, Any]) -> bool:
    if (fields.get("name") is not None or fields.get("kind") not in (None, "execute")
            or {"ServerName", "ToolName"} & inputs.keys()):
        return False
    output = fields.get("rawOutput")
    if (not isinstance(output, dict) or not isinstance(output.get("output"), str)
            or "exit_code" not in output or {"content", "structuredContent"} & output.keys()):
        return False
    exit_code = output["exit_code"]
    if type(exit_code) is int:
        return True
    return exit_code is None and any(isinstance(value := inputs.get(key), str) and value.strip()
                                     for key in ("CommandLine", "CommandId"))


def _observe_tool_receipts(
    update: dict[str, Any], previous: _AcpToolCall | None, *, inspect: bool, mask: Callable[[str], str],
) -> dict[str, AcpReceiptEvidence]:
    receipts = previous.receipts.copy() if previous is not None else {}
    # Raw output and ACP content are independent replacements. Only the
    # provider observation can change effect evidence, even if display
    # normalization moves or replaces a matching body.
    outputs = {key: update[key] for key in ("rawOutput", "content") if key in update}
    if isinstance(content := update.get("content"), list):
        outputs["content"] = [block["content"] for block in content if isinstance(block, dict)
                              and block.get("type") == "content" and "content" in block]
    for key, output in outputs.items():
        if inspect:
            evidence = acp_receipt_candidates(output, mask=mask)
        else:
            # A field written under a native classification has not been
            # examined as MCP evidence. A later name alone cannot clear that
            # uncertainty or restore a truncated original.
            evidence = AcpReceiptEvidence(complete=not (isinstance(output, (str, list, dict)) and output))
        if evidence.candidates or evidence.blocked_tools or not evidence.complete:
            receipts[key] = evidence
        else:
            receipts.pop(key, None)
    return receipts


def _tool_receipt(tool_name: str, receipts: dict[str, AcpReceiptEvidence]) -> ToolReceipt | None:
    first = None
    for evidence in receipts.values():
        if not evidence.complete or tool_name in evidence.blocked_tools:
            return None
        if (candidate := evidence.candidates.get(tool_name)) is None:
            continue
        if first is not None and first != candidate:
            return None
        first = candidate
    return first


@dataclass
class _AcpToolProgress:
    source: AcpRecordSource
    child: AcpChild | None = None
    status: str = "pending"
    outputs: dict[str, bytes] = field(default_factory=dict)
    file_kind: str | Literal[False] | None = None
    paths: set[bytes] = field(default_factory=set)
    reused: bool = False
    projected: bool = False
    has_mcp_input: bool = False
    subagent_invocation: bool = False
    last_progress_at: float = 0

    def advance(self, update: dict[str, Any], scope_paths: Callable[[set[str]], set[Path] | None]) -> bool:
        if self.reused or self.status in _TOOL_TERMINAL:
            return False
        kind = update.get("kind")
        # Conflicting claims can revoke an established attribution even when
        # their status regresses. First attribution requires a compatible update.
        if self.file_kind and kind is not None and kind != self.file_kind:
            self.file_kind = False
        status = update.get("status")
        if status is not None and (
            status not in _TOOL_STATUSES
            or self.status == "in_progress" and status == "pending"
        ):
            return False
        if self.file_kind is None and kind is not None:
            self.file_kind = kind if kind in _TOOL_FILE_KINDS else False
        progress = status is not None and status != self.status
        if status is not None:
            self.status = status
        # A historical root call retains its original status and identity,
        # including late patches. Its output can never renew a live deadline.
        if self.child is None and self.source.input_group_id is None:
            return False
        content = _tool_output_content(update.get("content") or [])
        for key, value in (("rawOutput", update.get("rawOutput")), ("content", content or None)):
            if value is not None:
                digest = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).digest()
                if self.outputs.get(key) != digest:
                    self.outputs[key] = digest
                    progress = True
        if self.file_kind and len(self.paths) < _TOOL_PROGRESS_PATH_LIMIT:
            claims, ambiguous = _file_path_claims(acp_file_path_groups(update))
            if claims and not ambiguous:
                paths = scope_paths(claims)
                for path in sorted(paths or ()):
                    digest = hashlib.sha256(evidence_bytes(str(path))).digest()
                    if digest not in self.paths:
                        self.paths.add(digest)
                        progress = True
                        if len(self.paths) == _TOOL_PROGRESS_PATH_LIMIT:
                            break
        return progress


@dataclass(frozen=True)
class _AcpToolFrame:
    key: tuple[str, str]
    index: _AcpToolIndex
    source: AcpRecordSource
    complete_snapshot: bool
    reused: bool
    activity: bool


class _AcpToolIndex:
    """Bound optional snapshots and the longer-lived original tool identities."""

    def __init__(self, count: int, size: int) -> None:
        self.calls: dict[tuple[str, str], _AcpToolCall] = {}
        self.progress_by_call: dict[tuple[str, str], _AcpToolProgress] = {}
        self._max_count = count
        self._max_bytes = size
        self._bytes = 0
        self._identity_bytes = 0

    def register(self, key: tuple[str, str], source: AcpRecordSource) -> _AcpToolProgress | None:
        size = self._identity_bytes + sum(len(evidence_bytes(value)) for value in key)
        if len(self.progress_by_call) >= 16 * self._max_count or size > self._max_bytes // 4:
            return None
        self._identity_bytes = size
        progress = _AcpToolProgress(source)
        self.progress_by_call[key] = progress
        return progress

    def discard_provisional_activity(self) -> None:
        self.progress_by_call.clear()
        self._identity_bytes = 0

    def memory_observation(self) -> dict[str, int]:
        return {
            "resident_tools": len(self.calls), "resident_tool_bytes": self._bytes,
            "tool_identity_count": len(self.progress_by_call), "tool_identity_bytes": self._identity_bytes,
        }

    def rejection_context(self, incoming_bytes: int, *, identity: bool = False) -> dict[str, int | str]:
        return {
            "capacity": "tool_memory", "tool_index": "identity" if identity else "observation",
            "incoming_tool_bytes": incoming_bytes,
            "limit_count": 16 * self._max_count if identity else self._max_count,
            "limit_bytes": self._max_bytes // 4 if identity else self._max_bytes,
        }

    def remember(self, key: tuple[str, str], current: _AcpToolCall, *,
                 reserve: Callable[[], bool] | None = None) -> bool:
        prior = self.calls.get(key)
        count = len(self.calls) + int(prior is None)
        size = self._bytes + current.size - (prior.size if prior is not None else 0)
        evictions = []
        if count > self._max_count or size > self._max_bytes:
            for stored_key, call in self.calls.items():
                if stored_key != key and call.complete and call.unclassified is None and call.pending_settlement is None:
                    evictions.append(stored_key)
                    count -= 1
                    size -= call.size
                    if count <= self._max_count and size <= self._max_bytes:
                        break
        if count > self._max_count or size > self._max_bytes:
            return False
        if reserve is not None and not reserve():
            return False
        # Commit the replacements only after verifying the full admission.
        # The old entry can still hold a terminal observation needed at cutoff.
        for stored_key in evictions:
            del self.calls[stored_key]
        self.calls.pop(key, None)
        self.calls[key] = current
        self._bytes = size
        return True

    def finish_settlements(self) -> list[AcpToolSettlement]:
        settlements = []
        for call in self.calls.values():
            if call.pending_settlement is not None:
                settlements.append(call.pending_settlement)
                call.pending_settlement = None
        return settlements


def _mcp_servers(entries: list[McpServerEntry]) -> list[dict[str, Any]]:
    rendered = []
    for entry in entries:
        if entry.is_http:
            rendered.append({"type": "http", "name": entry.key, "url": entry.url, "headers": [
                {"name": "Authorization", "value": f"Bearer {entry.credential}"},
            ]})
        else:
            rendered.append({"name": entry.key, "command": entry.command, "args": entry.args,
                             "env": [{"name": name, "value": value} for name, value in entry.env.items()]})
    return rendered


def _session_params(
    context: TurnContext, working_dir: str, *,
    native_mcp: McpServerEntry | None = None, eager_builtins: bool = False,
) -> dict[str, Any]:
    entries = [entry for entry in context.mcp_servers if entry is not native_mcp]
    antigravity: dict[str, Any] = {"systemPrompt": {"append": context.system_prompt}}
    if eager_builtins:
        antigravity["eagerMcpServers"] = [
            entry.key for entry in entries if entry.is_http and entry.installation_id is None
        ]
    params = {
        "cwd": working_dir, "mcpServers": _mcp_servers(entries),
        "_meta": {"antigravity": antigravity},
    }
    if context.resume_id:
        params["sessionId"] = context.resume_id
    return params


def _prompt_params(session_id: str, text: str, challenge: str | None = None) -> dict[str, Any]:
    blocks = [{"type": "text", "text": text}]
    if challenge is not None:
        blocks.append({"type": "text", "text": private_input_block(ACP_INPUT_FIELD, challenge)})
    return {"sessionId": session_id, "prompt": blocks}


async def _tool_identities(entries: list[McpServerEntry]) -> dict[str, tuple[str, str]]:
    from ..mcp_http import mounted_tool_names

    names: set[str] = set()
    identities: dict[str, tuple[str, str]] = {}
    for entry in entries:
        if entry.key in names:
            raise AcpProtocolError(f"Duplicate Antigravity MCP namespace: {entry.key}")
        names.add(entry.key)
        if not entry.is_http:
            continue
        for tool in await mounted_tool_names(entry.url):
            flattened = f"mcp_{entry.key}_{tool}"
            if flattened in identities and identities[flattened] != (entry.key, tool):
                raise AcpProtocolError(f"Ambiguous Antigravity MCP tool name: {flattened}")
            identities[flattened] = (entry.key, tool)
    return identities


def _conversation_client_capabilities() -> dict[str, Any]:
    return {}


_DISPATCH_META = "octopus.dev/dispatch"


def _invocation_changes(io: DriverHost, call: _AcpToolCall, identifier: str, root: str,
                        dispatched: list[str]) -> list[HarnessEvent]:
    fields, call_id = call.fields, call.id
    reported = fields.get("status")
    status = reported if reported in ("failed", "cancelled") else "unknown" if reported == "completed" else "running"
    request, attempt = io.input_identity
    labels = call.preview.labels if call.preview else {}
    title = fields.get("title")
    fallback = title.strip()[:256] if isinstance(title, str) else ""
    if fallback in (fields.get("name"), f"Run {fields.get('name')}"):
        fallback = ""
    kind = labels.get("TypeName", "")
    name = labels.get("Role") or kind or fallback or "Antigravity sub-agent"
    description = labels.get("Prompt") or (fallback if name != fallback else "")
    # A late dispatch replaces this precharged digest, never a growing list.
    card = hashlib.sha256(json.dumps((status, name, kind, description, root, dispatched)).encode()).digest()
    if call.last_invocation == card:
        return []
    call.last_invocation = card
    return [HarnessEvent(type="subagent", runtime_metadata={"request_id": request, "attempt_id": attempt, "native": None},
        tool_input={"acp_subagent_invocation": True, "acp_type": kind, "acp_dispatch": dispatched,
                    **({"acp_root": root} if dispatched else {})},
        subagent=SubagentUpdate(task_id=call_id, card_id=call_id, tool_use_id=identifier, tool_call_id=call_id,
                               status=status, description=description, name=name))]


@dataclass
class _SteerPrompt:
    evidence: AcpNativeInputEvidence
    may_have_written: bool = False
    response: _PromptResponse | None = None
    pending_error_proof: asyncio.Task[None] | None = None
    authorization_waiter: asyncio.Task[None] | None = None


@dataclass
class _SteerReply:
    """Keep correlation after releasing the in-flight slot, without retaining the frame."""

    write_order: int
    digest: bytes
    intact_refusal: bool
    conflict: bool = False
    pending_exclusion: tuple[AcpNativeInputEvidence, asyncio.Task[None]] | None = None

    @property
    def can_exclude(self) -> bool:
        return self.intact_refusal and not self.conflict


@dataclass(frozen=True)
class _PromptResponse:
    write_order: int
    frame: dict[str, Any]
    position: NativeFramePosition
    steer_input_id: str | None = None
    answer_groups: tuple[int, int] | None = None


@dataclass
class _PromptUsage:
    """The first matching response remains provisional until the reader drains."""
    source_identity: str
    model: str | None
    issue: str | None
    completed_at: float | None = None
    evidence: tuple[bool, str | None, dict[str, int]] | None = None
    stream_complete: bool = False
    sample: Measurement | None = None

    def observe(self, frame: dict[str, Any], *, main: bool) -> None:
        if main:
            self.completed_at = time.time()
        # A reply without a total still has to agree with later replies.
        if self.issue not in (None, "missing_usage") or (not main and self.evidence is None):
            return
        result = object_fields(frame.get("result"))
        reason = result.get("stopReason")
        if "result" in frame and acp_prompt_stop(reason) is None:
            self.issue = "invalid_usage"
            return
        # Keep only semantic evidence. Validate before comparison so booleans
        # and floats cannot match integers, and absent fields stay absent.
        usage = object_fields(result.get("usage"))
        parts: dict[str, int] = {}
        for key in ("totalTokens", "inputTokens", "cachedReadTokens", "cachedWriteTokens",
                    "outputTokens", "thoughtTokens"):
            if key in usage:
                value = count(usage[key])
                if value is None:
                    self.issue = "invalid_usage"
                    return
                parts[key] = value
        evidence = ("result" in frame, reason, parts)
        if not main:
            if self.evidence != evidence:
                self.issue = "invalid_usage"
            return
        self.evidence = evidence
        if "totalTokens" not in parts:
            self.issue = "missing_usage"
            return
        self.sample = self._counts(parts)
        if self.sample is None:
            self.issue = "invalid_usage"

    def _counts(self, parts: dict[str, int]) -> Measurement | None:
        # AGY 1.6.4 reports disjoint input categories per prompt. Thought
        # tokens are a subset of output, never another summand.
        total = parts["totalTokens"]
        ordinary, reads, writes = parts.get("inputTokens"), parts.get("cachedReadTokens"), parts.get("cachedWriteTokens")
        output, thought = parts.get("outputTokens"), parts.get("thoughtTokens")
        if output is not None and thought is not None and thought > output:
            return None
        minimum_output = output if output is not None else thought
        if sum(n for n in (ordinary, reads, writes, minimum_output) if n is not None) > total:
            return None
        sample = Measurement(source_identity=self.source_identity, unit="prompt", model=self.model, total_tokens=total)
        if ordinary is not None and reads is not None and writes is not None and output is not None:
            if ordinary + reads + writes + output != total:
                return None
            sample = replace(sample, input_tokens=ordinary + reads + writes, output_tokens=output,
                             cache_read_tokens=reads, cache_write_tokens=writes,
                             reasoning_tokens=thought)
        return sample


@dataclass(frozen=True)
class _SessionTarget:
    session_id: str
    qualification_revision: int


@dataclass(frozen=True)
class AcpChildCancelTarget:
    connection_generation: str
    session_id: str
    foreground_revision: int


class _AcpSubagents(AcpChildren):
    """Connection-local streams and budgets for the negotiated subagents protocol."""

    def __init__(self, literals: tuple[str, ...]) -> None:
        super().__init__()
        self.root_messages = AcpSessionMessages(literals)
        self.messages = AcpSessionMessages(literals)
        self.output: dict[str, _OutputStream] = {}
        self.tools = _AcpToolIndex(64, EVENT_BUFFER_BYTES // 4)


class AntigravityDriver(RunDriver):
    input_in_argv = False
    multiplexed = True
    retire_on_result = True
    accepts_retirement_requests = True
    strict_json = True
    strict_event_budget = True
    requires_live_history_commit = True
    closes_observations_without_exit_proof = True
    prompt_finishes_execution = True  # ordinary process-per-session recipe
    child_cancel_enabled = False

    def __init__(self, profile: RuntimeProfile) -> None:
        super().__init__(profile)
        self._steer_host: DriverHost | None = None
        self._steer_interval_covered: bool | None = None
        self._steer_contract: AcpSteerContract | None = None
        self._steer_configuration: dict[str, str] | None = None
        self._selecting: tuple[str, str] | None = None
        self._steer_revision = 0
        self._steer_closed = False
        self._steer_invalidated = False
        self._agent_name: str | None = None
        self._agent_version: str | None = None
        self._ask_settings: AntigravityAskSettings | None = None
        self.mcp_input_binding = McpInputBinding(ACP_INPUT_FIELD, secrets.token_hex(24))
        self._connection = AcpConnection()
        self._reply_identity_key = secrets.token_bytes(32)
        self._business_scope: BusinessInputScope | None = None
        self._record_input: NativeInputRecorder
        self._capabilities: AcpCapabilities | None = None
        self._input: AcpNativeInputEvidence | None = None
        self._working_dir: str | None = None
        self._proof: asyncio.Task[None] | None = None
        self._opening_observation: asyncio.Task[None] | None = None
        self._opening_response_recorded = False
        self._input_proofs: set[asyncio.Task[None]] = set()
        self._opening: tuple[str, ...] = ()
        self._replay: _OpeningReplay | None = None
        self._replay_validation: asyncio.Task[None] | None = None
        self._pending_group_result: AcpPromptResult | None = None
        self._group_replay: AcpHistoryReplay | None = None
        self._history_commitments: dict[str, AcpHistoryInstallation] = {}
        self._verified_members: dict[str, AcpHistoryInstallation] = {}
        self._verified_history: str | None = None
        self._session_id: str | None = None
        self._resuming_root: str | None = None
        self._compact_advertisement_seen = asyncio.Event()
        self._compact_advertised: bool | None = None
        self._compact_may_have_written = False
        self._compact_return_committed = False
        self._compact_tool_activity: Literal["observed", "unattributed"] | None = None
        self._resumed = False
        self._resume_updates: list[tuple[dict[str, Any], _AcpToolFrame | AcpMessageFrame | None,
                                         NativeFramePosition, AcpChild | None]] = []
        self._resume_cancellations: set[NativeRequest] = set()
        self._resume_usage: dict[bool, tuple[int, int]] = {}
        # None identifies the root. Child gaps belong to one work, including
        # after another segment takes control of the same session.
        self._resume_detail_gaps: set[str | None] = set()
        self._resume_compaction_gaps = AcpCompactionGaps()
        self._resume_root_text_gap = False
        self._resume_root_redactor: AcpOutputRedactor | None = None
        self._resume_redaction_rejection: dict[str, int] | None = None
        self._standard_children = False
        self._dispatch_evidence = False
        self._form_capable = False
        self._compactions = AcpCompactions()
        self._root_message_limit_reached = False
        self._child_presentation_limit_reached = False
        self._retirement_close_confirmed = False
        self._forced_before_close = False
        self._stdout_eof_clean = False
        self._prompt_id: str | None = None
        self._prompt_usage: _PromptUsage | None = None
        self._tail_response: _PromptResponse | None = None
        self._main_stop_reason: str | None = None
        self._terminal_stop_reason: str | None = None
        self._resume_steer_tail: AcpResumeSteerTail | None = None
        self._steers: dict[tuple[str, str], _SteerPrompt] = {}
        self._steer_replies: dict[tuple[str, str], _SteerReply] = {}
        self._steer_write_order = 0
        self._possibly_joined_steers = 0
        self._group_response_incomplete = False
        self._group_answer_stops_valid = True
        self._pending_response_tasks: set[asyncio.Task[None]] = set()
        self._steer_responses_sealed = False
        self._overlapping_input = False
        self._opening_observed_before_overlap = False
        self._status: str | None = None
        self._terminal_received = False
        self._config_options: list[Any] = []
        self._text: list[str] = []
        self._text_json_bytes = 0
        self._text_event: HarnessEvent | None = None
        self._text_capacity = 0
        self._text_preview_capacity = 0
        self._answer_group = 0
        self._answer_group_observed = False
        self._answer_segment_start = 0
        self._steer_segment_observed = False
        self._answer_sealed = False
        self._opening_answer_group: int | None = None
        self._written_steers: dict[str, int] = {}
        self._output: _OutputStream | None = None
        self._root_tools = _AcpToolIndex(256, EVENT_BUFFER_BYTES)
        # Unbound resume calls may have readable tail patches. They never
        # reserve a live identity or evict a tool from the current prompt.
        self._history_tools = _AcpToolIndex(256, EVENT_BUFFER_BYTES)
        self._history_incomplete = False
        self._history_detail_omitted = False
        self._subagent_invocations = 0
        self._command_tools_observed = False
        self._tool_names: dict[str, tuple[str, str]] = {}
        self._secrets: tuple[str, ...] = ()
        self._activity_scope: Literal["root", "child"] | None = None
        self._activity_coverage_limited = False

    @cached_property
    def _children(self) -> _AcpSubagents:
        assert self._standard_children
        return _AcpSubagents(self._secrets)

    def _child(self, session: str) -> AcpChild | None:
        return self._children.get(session) if self._standard_children else None

    def _live_tool_indexes(self) -> tuple[_AcpToolIndex, ...]:
        return (self._root_tools, self._children.tools) if self._standard_children else (self._root_tools,)

    @property
    def native_terminal_status(self) -> str | None:
        return self._status

    @property
    def native_terminal_received(self) -> bool:
        return self._terminal_received

    @property
    def native_cancel_observed(self) -> bool:
        return (self._terminal_stop_reason or self._main_stop_reason) == "cancelled"

    def output_capacity_observation(self) -> dict[str, int]:
        return self._root_tools.memory_observation()

    def recorded_acp_opening_response_source(self) -> AcpAnswerSource | None:
        if self._opening_response_recorded and self._overlapping_input and not self._compact_may_have_written:
            source = self._answer_source()
            if source is not None:
                return source.model_copy(update={"connection_generation": self._connection.generation})
        return None

    def resume_exit(self, *, observations_complete: bool, process_exit_code: int | None, host_dispatched: bool,
                    host_effects_settled: bool) -> AcpResumeExit | None:
        item = self._input
        tail = self._resume_steer_tail
        reason = self._terminal_stop_reason if tail is not None else self._main_stop_reason
        if (item is None or item.rpc_id is None or self._session_id is None or reason is None
                or self._possibly_joined_steers and tail is None):
            return None
        works = self._children.works.values() if self._standard_children else ()
        observations_complete = (
            observations_complete and not self._activity_coverage_limited and not self._child_presentation_limit_reached
            and not any(child.details_truncated for child in works)
        )
        if reason == "cancelled":
            # The cancellation response belongs to the prompt. The session's
            # remaining observations end at close or at a clean process exit.
            close_supported = self._capabilities is not None and self._capabilities.close
            observation_closed = (self._retirement_close_confirmed if close_supported
                                  else self._stdout_eof_clean and process_exit_code == 0)
            observations_complete = observations_complete and observation_closed
        unsettled_tools = any(
            progress.reused or progress.status not in _TOOL_TERMINAL
            for index in self._live_tool_indexes()
            for progress in index.progress_by_call.values() if progress.source.input_group_id == item.rpc_id
        )
        unsettled_children = any(
            child.foreground_pending or (child.work is not None and child.confirmed_stop_reason is None)
            for child in works
        ) or self._child_work_pending()
        return AcpResumeExit(
            version=1, root_session_id=self._session_id, connection_generation=self._connection.generation,
            rpc_id=item.rpc_id, stop_reason=reason,
            steer_tail=tail, steer_writes=self._written_steers or None, observations_complete=observations_complete,
            host_dispatched=host_dispatched,
            effects_settled=(host_effects_settled and not unsettled_tools and not unsettled_children
                             and self._compact_tool_activity != "unattributed"),
        )

    def recorded_acp_input_group(self, owner_session_id: str, *, observations_complete: bool) -> AcpInputGroup | None:
        item = self._input
        contract = self._steer_contract
        if not self._written_steers or item is None or contract is None:
            return None
        assert item.rpc_id is not None and item.thread_id is not None
        covered = observations_complete and self._steer_interval_covered is True
        return AcpInputGroup(
            version=1, owner_session_id=owner_session_id, root_session_id=item.thread_id, rpc_id=item.rpc_id,
            connection_generation=self._connection.generation, steer_writes=self._written_steers,
            contract=contract, coverage="configuration_covered" if covered else "invalidated",
            agent_name=self._agent_name, agent_version=self._agent_version,
        )

    @property
    def activity_scope(self) -> str | None:
        return self._activity_scope

    @property
    def unconfirmed_calls(self) -> int:
        return self._subagent_invocations

    def activity_observation(self) -> dict[str, Any]:
        return {
            "acp_session_observed": self._session_id is not None,
            "acp_subagent_invocations": self.unconfirmed_calls,
            "acp_child_observation_enabled": self._standard_children,
            "activity_coverage_limited": self._activity_coverage_limited,
            "native_stop_reason": self._terminal_stop_reason or self._main_stop_reason,
        }

    @property
    def in_flight_work(self) -> str | None:
        latest = 0.0
        label: str | None = None
        for child in self._children.nodes.values() if self._standard_children else ():
            if child.foreground_pending and child.last_progress_at > latest:
                latest, label = child.last_progress_at, f"Child · {child.title}"
        for index in self._live_tool_indexes():
            for key, progress in index.progress_by_call.items():
                if progress.reused or progress.status in _TOOL_TERMINAL or not progress.last_progress_at:
                    continue
                if progress.last_progress_at < latest:
                    continue
                tool_child = self._child(progress.source.session_id)
                if tool_child is not None and not tool_child.foreground_pending:
                    continue
                call = index.calls.get(key)
                latest, label = progress.last_progress_at, f"Tool · {call.name}" if call is not None else "Tool in progress"
        return safe_diagnostic(" ".join(label.split()), limit=96) if label else None

    @property
    def completion_candidate(self) -> bool:
        return (self.prompt_finishes_execution and self._prompt_group_finished()
                and not self._child_work_pending())

    def _prompt_group_finished(self) -> bool:
        return self._tail_response is not None and self._prompt_id is None and not self._steers

    def _child_work_pending(self) -> bool:
        return self._standard_children and any(child.foreground_pending for child in self._children.nodes.values())

    def complete_candidate(self, io: DriverHost) -> ParseOutput:
        return self._maybe_finalize(io)

    def end_candidate_questions(self, io: DriverHost) -> None:
        if self._form_capable and self._session_id is not None:
            io.cancel_native_responses(self._session_id, method="elicitation/create", reason="native_resolved")

    @property
    def can_seal_retirement_prefix_when_idle(self) -> bool:
        return not self.retains_retirement_output or self._retirement_close_confirmed

    def child_cancel_target(self, session_id: str) -> AcpChildCancelTarget | None:
        if not self.child_cancel_enabled or self._connection.closed or self._session_id is None or self._replay is not None:
            return None
        child = self._child(session_id)
        if child is None or not child.can_cancel or child.confirmed_foreground == "idle":
            return None
        return AcpChildCancelTarget(self._connection.generation, session_id, child.foreground_revision)

    async def cancel_child(self, io: DriverHost, target: AcpChildCancelTarget) -> None:
        scope = self._business_scope
        if scope is None:
            raise AcpProtocolError("The ACP child has no active connection")

        def verify() -> None:
            if self.child_cancel_target(target.session_id) != target:
                raise AcpProtocolError("The ACP child cancellation target changed")

        async with asyncio.timeout(CONTROL_TIMEOUT):
            await io.write_active_control(scope, encode_frame(method="session/cancel", params={"sessionId": target.session_id}),
                                          verify=verify, on_write=lambda: io.cancel_native_responses(target.session_id))

    async def cancel_parent_work(self, io: DriverHost) -> None:
        """Cancel the native parent's work while keeping the execution open."""
        scope, root = self._business_scope, self._session_id
        if scope is None or root is None or not self._standard_children:
            raise AcpProtocolError("The ACP parent has no cancellable execution")

        def verify() -> None:
            if self._session_id != root or self._status is not None or self._replay is not None or not io.input_may_have_run:
                raise AcpProtocolError("The ACP parent cancellation target changed")

        async with asyncio.timeout(CONTROL_TIMEOUT):
            await io.write_active_control(scope, encode_frame(method="session/cancel", params={"sessionId": root}),
                                          verify=verify, on_write=lambda: io.cancel_native_responses(root))

    @property
    def observes_acp_configuration(self) -> bool:
        return True

    @property
    def can_steer(self) -> bool:
        if self._steer_contract is None:
            return False
        host = self._steer_host
        if host is not None and not self._steer_closed:
            self._verify_steer_binding(host)
        return (host is not None and host.input_may_have_run
                and not (self._steer_closed or self._connection.closed))

    @property
    def steering_block(self) -> SteeringBlock | None:
        if self._steer_invalidated:
            return "configuration_changed"
        if self._steer_contract is None:
            return "resume" if self._resumed else "unsupported"
        return None

    def invalidate_steering(self) -> None:
        if self._steer_host is not None:
            self._steer_host.record_steering_failure("configuration_changed")
        self._steer_invalidated = True
        self._close_steering()

    def _close_steering(self) -> None:
        if not self._steer_closed:
            self._steer_closed = True
            self._steer_revision += 1
            if self._steer_host is not None:
                self._steer_host.steering_changed()

    def _verify_steer_binding(self, io: DriverHost) -> None:
        assert self._working_dir is not None
        try:
            io.verify_execution_binding(self._working_dir)
        except HarnessPreparationError:
            self.invalidate_steering()
            return
        if not self._configuration_current(io):
            self.invalidate_steering()

    def _configuration_current(self, io: DriverHost) -> bool:
        return io.protocol_stream_intact and io.mcp_input_available and io.acp_configuration_current()

    @property
    def active_input_target(self) -> InputTarget | None:
        if (not self.can_steer or self._session_id is None or self._input is None
                or self._prompt_id is None and not any(
                    prompt.may_have_written and prompt.response is None for prompt in self._steers.values()
                )):
            return None
        # The opening binds one root session to this attempt and connection.
        return InputTarget(self._input.input_id, self._input.attempt_id, self._connection.generation,
                           _SessionTarget(self._session_id, self._steer_revision), "session_scoped")

    @property
    def steering_open(self) -> bool:
        return self.active_input_target is not None

    @property
    def pending_steer_inputs(self) -> frozenset[str]:
        return frozenset(prompt.evidence.input_id for prompt in self._steers.values())

    def steer_retention_full(self, reservations: set[str]) -> bool:
        # Write order is allocated before the durable send marker. A writer
        # crossing that await already owns its slot even before stdin.write.
        unassigned = reservations.difference(self._written_steers)
        unassigned.difference_update(prompt.evidence.input_id for prompt in self._steers.values()
                                     if prompt.evidence.write_order is not None)
        return self._steer_write_order + len(unassigned) >= MAX_ACP_STEER_WRITE_ORDER

    def bind_launch(self, context: TurnContext, env: dict[str, str]) -> tuple[str, ...]:
        assert self.mcp_input_binding is not None
        values = (settings.auth_token, context.credential.secret if context.credential else "",
                  *super().bind_launch(context, env), self.mcp_input_binding.challenge)
        self._secrets = credential_literals(*values)
        return values

    def validate_replay(self, context: TurnContext) -> None:
        encode_frame(id=RPC_ID_RESERVE, method="session/new", params=_session_params(context, context.working_dir))
        encode_frame(id=RPC_ID_RESERVE, method="session/prompt", params=_prompt_params(
            SESSION_ID_RESERVE, context.prompt, CHALLENGE_RESERVE))

    def build_argv(self, context: TurnContext) -> tuple[list[str], dict[str, Any]]:
        argv, options = super().build_argv(context)
        self._ask_settings = AntigravityAskSettings.for_turn(settings.antigravity_mcp_bwrap_binary, context)
        if self._ask_settings is not None:
            options["private_settings"] = self._ask_settings
        return argv, options

    def installed_input_history(self, *, should_stop: Callable[[], bool] | None = None) -> str | None:
        return self._verified_history

    def installed_acp_history(self) -> tuple[AcpNativeInputEvidence | None, dict[str, AcpHistoryInstallation]]:
        opening = None
        if self._verified_history is not None and self._proof is None:
            assert self._input is not None
            opening = self._input.model_copy(update={"stop_reason": self._main_stop_reason})
        return opening, self._verified_members

    @property
    def private_protocol_diagnostics(self) -> bool:
        return self._replay is not None and self._replay.joined_inputs

    async def begin_input(self, io: DriverHost, resume_id: str | None, *, operation: Literal["message", "compact"]) -> None:
        self.history_root = resume_id
        request_id, attempt_id = io.input_identity
        self._input = AcpNativeInputEvidence(
            input_id=request_id, attempt_id=attempt_id, connection_generation=self._connection.generation,
            kind="compact" if operation == "compact" else "start",
        )
        self._record_input = io.capture_input_recorder()
        await self._record_input(self._input)
        if operation == "compact":
            io.restrict_mcp_input()

    async def _request(
        self, io: DriverHost, method: str, params: dict[str, Any] | Callable[[str], dict[str, Any]], *,
        on_result: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        scope = self._business_scope
        assert scope is not None
        request = self._connection.request(method, params, on_result=on_result, on_error=on_error)
        async with asyncio.timeout(CONTROL_TIMEOUT), request as (data, response):
            await io.write_active_control(scope, data, on_write=on_write)
            return await response

    async def _request_in_directory(
        self, io: DriverHost, method: str, params: Callable[[str], dict[str, Any]], *,
        on_result: Callable[[dict[str, Any]], None] | None = None,
        on_error: Callable[[], None] | None = None,
        on_write: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        cwd: str | None = None

        def bind_directory(path: str) -> dict[str, Any]:
            nonlocal cwd
            cwd = path
            return params(path)

        def written() -> None:
            assert cwd is not None
            self._working_dir = cwd
            if on_write is not None:
                on_write()

        return await self._request(io, method, bind_directory, on_result=on_result, on_error=on_error, on_write=written)

    async def _close_session(
        self, params: dict[str, Any], write: Callable[[bytes], Awaitable[None]], *,
        on_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        request = self._connection.request("session/close", params, on_result=on_result)
        async with asyncio.timeout(CONTROL_TIMEOUT), request as (data, response):
            assert isinstance(data, bytes)
            await write(data)
            await response

    def _replace_config(self, result: dict[str, Any]) -> None:
        self._config_options = _config_option_list(result)
        current = self._configuration_values()
        if self._prompt_id is not None and self._prompt_usage is not None:
            if current is None or current["model"] != self._prompt_usage.model:
                self._prompt_usage.model = None
        if self._steer_closed:
            return
        previous = self._steer_configuration
        self._steer_configuration = current
        if current is None:
            self.invalidate_steering()
        elif previous is not None and current != previous:
            # A set_config_option notification can precede its RPC reply.
            # Selecting a model can also replace its effort control.
            if self._selecting is not None:
                key, value = self._selecting
                expected = {**previous, key: value}
                if key == "model" and previous["model"] != value:
                    expected.pop("thought_level", None)
                    current = {k: v for k, v in current.items() if k != "thought_level"}
                if current == expected:
                    return
            self.invalidate_steering()

    def _configuration_values(self) -> dict[str, str] | None:
        from .antigravity_models import AcpModelOptions

        try:
            controls = AcpModelOptions.read({"configOptions": self._config_options})
        except AcpProtocolError:
            return None
        values = {"model": controls.model.current}
        if controls.thought is not None:
            values["thought_level"] = controls.thought.current
        for option in self._config_options:
            if option["id"] != "mode":
                continue
            mode = option.get("currentValue")
            if not isinstance(mode, str) or not mode:
                return None
            if "options" in option or option.get("type") == "select":
                choices = option.get("options")
                if not isinstance(choices, list):
                    return None
                labels = [object_fields(choice).get("value") for choice in choices]
                if (any(not isinstance(label, str) or not label for label in labels)
                        or len(set(labels)) != len(labels) or mode not in labels):
                    return None
            values["mode"] = mode
        return values

    def _config_value(self, identifier: str) -> Any:
        return next((option.get("currentValue") for option in self._config_options
                     if isinstance(option, dict) and option.get("id") == identifier), None)

    def _discard_resume(self) -> None:
        if self._resuming_root is None:
            return
        self._resuming_root = None
        self._compact_advertised = None
        self._compact_advertisement_seen.clear()
        if self._standard_children:
            self._children = _AcpSubagents(self._secrets)
        self._resume_updates.clear()
        self._resume_cancellations.clear()
        self._resume_detail_gaps.clear()
        self._resume_compaction_gaps = AcpCompactionGaps()
        self._resume_usage.clear()
        self._resume_root_text_gap = False
        self._resume_root_redactor = None
        self._resume_redaction_rejection = None
        self._history_tools.discard_provisional_activity()
        self._history_incomplete = False
        self._history_detail_omitted = False

    @property
    def compaction_available(self) -> bool:
        return self.profile.can_compact and self._compact_advertised is not False

    @property
    def compact_result(self) -> CompactResult:
        if not self._compact_may_have_written:
            return super().compact_result
        return CompactResult(
            effect="unknown",
            reason=("Antigravity reported tool activity during the compaction request."
                    if self._compact_tool_activity else None),
            connection_generation=self._connection.generation,
            thread_id=self._session_id,
            request_returned=True if self._compact_return_committed else None,
        )

    async def start_compact(self, io: DriverHost, context: TurnContext) -> None:
        await self.start_input(io, context)

    def _require_compact_advertisement(self) -> None:
        if not self._compact_advertised:
            raise HarnessPreparationError(
                "Antigravity did not advertise /compact for this native history.",
                error_code="compact_unavailable",
            )

    async def start_input(self, io: DriverHost, context: TurnContext) -> None:
        from .antigravity_models import AcpModelOptions, InvalidAcpControl

        def control_failure(error: ModelControlError, rpc: AcpRpcError | None = None) -> HarnessPreparationError:
            source = context.setting_sources.get(error.field, "session" if getattr(context, error.field) else "host")
            return HarnessPreparationError(
                self._mask(error.describe_session("antigravity-cli", source)),
                error_code=rpc.error_code if rpc is not None else None,
                error_details=self._redact(rpc.details) if rpc is not None else None,
            )

        def changed_control(error: ModelControlError) -> HarnessPreparationError:
            return HarnessPreparationError.pre_send(str(control_failure(error)), "configuration_changed")

        assert self._input is not None and self.mcp_input_binding is not None
        compact = context.operation == "compact"
        scope = self._business_scope = io.capture_business_input()
        if not compact:
            self._steer_host = io
        try:
            if context.service_tier is not None:
                label = "fast speed" if context.service_tier == "fast" else "speed"
                raise ModelControlError("service_tier", f"This backend does not offer {label} controls.")
            self._tool_names = await _tool_identities(context.mcp_servers)
            challenge = self.mcp_input_binding.challenge if not compact and io.mcp_input_available else None
            client_capabilities = _conversation_client_capabilities()
            client_capabilities = {
                **client_capabilities,
                "session": {**object_fields(client_capabilities.get("session")), "compaction": {}},
            }
            self._standard_children = isinstance(client_capabilities.get("subagents"), dict)
            self._dispatch_evidence = self._standard_children and object_fields(
                client_capabilities.get("_meta")).get(_DISPATCH_META) is True
            self._form_capable = isinstance(object_fields(client_capabilities.get("elicitation")).get("form"), dict)
            self.retains_retirement_output = self._standard_children
            response = await self._request(io, "initialize", initialize_params(client_capabilities))
            try:
                capabilities = self._capabilities = AcpCapabilities.read(response)
            except AcpProtocolError:
                io.record_steering_failure("capability_missing")
                raise
            agent = object_fields(response.get("agentInfo"))
            # Only this peer version has been verified across successive
            # prompts. Older peers can return a context snapshot in usage.
            incremental_usage = agent.get("version") == "1.6.4"
            for field, attribute in (("name", "_agent_name"), ("version", "_agent_version")):
                if isinstance(value := agent.get(field), str):
                    label = " ".join((safe_diagnostic(self._mask(value), limit=96) or "").split())
                    setattr(self, attribute, label[:96] or None)
            if (not capabilities.http_mcp or not capabilities.append_system_prompt
                    or (context.resume_id and not capabilities.resume)):
                io.record_steering_failure("capability_missing")
                raise AcpProtocolError("Antigravity lacks the required ACP v1 conversation capabilities")
            method: Literal["session/new", "session/resume"] = "session/resume" if context.resume_id else "session/new"
            # Bind the wire identity and initial options in the reader. Later
            # notifications must stay newer even while SQLite commits the ID.
            def opened(session: dict[str, Any]) -> None:
                identifier = session.get("sessionId", context.resume_id)
                if not isinstance(identifier, str) or not identifier or (context.resume_id and identifier != context.resume_id):
                    raise AcpProtocolError(f"ACP {method} returned a different or invalid session identity")
                self._replace_config(session)
                self._session_id = identifier
                self._resumed = self._resuming_root is not None
                self._resuming_root = None
                if self._resumed and self._standard_children:
                    self._output = _OutputStream(AcpOutputRedactor(self._secrets))

            def opening_written() -> None:
                self._resuming_root = context.resume_id

            ask = self._ask_settings
            native_mcp = ask.entry if ask is not None and ask.materialized else None
            routes_bound = False

            def session_params(cwd: str) -> dict[str, Any]:
                nonlocal routes_bound
                eager = not compact and challenge is not None and not self._steer_closed
                params = _session_params(context, cwd, native_mcp=native_mcp, eager_builtins=eager)
                routes_bound = eager and bound_mcp_routes(params, context.mcp_servers, native_mcp, scope.connection.run_lease_id)
                if eager and not routes_bound:
                    io.record_steering_failure("route_mismatch")
                return params

            try:
                initial = AcpModelOptions.read(await self._request_in_directory(
                    io, method, session_params,
                    on_result=opened, on_error=self._discard_resume, on_write=opening_written,
                ))
            finally:
                self._discard_resume()
            working_dir = self._working_dir
            assert working_dir is not None
            defaults = None
            evidence = None
            uses_defaults = False
            if context.resume_id is None:
                defaults = initial.native_defaults()
                evidence = io.observe_model_defaults(working_dir, defaults)

            async def native_defaults() -> NativeModelDefaults | None:
                nonlocal defaults, evidence, uses_defaults
                uses_defaults = True
                if defaults is None:
                    evidence = await io.discover_native_defaults(working_dir)
                    defaults = evidence.defaults if evidence is not None else None
                return defaults

            async def configure(field: Literal["model", "reasoning_effort"], value: str) -> AcpModelOptions:
                control = "model" if field == "model" else "thought_level"
                try:
                    self._selecting = control, value
                    result = await self._request(io, "session/set_config_option", {
                        "sessionId": self._session_id, "configId": control, "value": value,
                    }, on_result=self._replace_config)
                except AcpRpcError as error:
                    # Invalid parameters is a known control refusal. Preserve
                    # auth and protocol errors under their original category.
                    if error.error_code == "-32602":
                        raise control_failure(ModelControlError(field, str(error)), error) from error
                    raise
                finally:
                    self._selecting = None
                return AcpModelOptions.read(result)

            identifier = self._session_id
            assert identifier is not None
            self._input = self._input.model_copy(update={"thread_id": identifier})
            await self._record_input(self._input)
            # Subsequent controls must match the root that just committed, including
            # model and effort selection before the first business prompt.
            self.history_root = identifier
            model = resolve_antigravity_model(
                context.model, await native_defaults() if context.model is None else None, initial.model.labels,
            )
            selected = initial
            if initial.model.current != model or self._config_value("model") != model:
                selected = await configure("model", model)
            if selected.model.current != model:
                raise ModelControlError("model", "Antigravity did not confirm the selected model.")
            if selected.thought is not None and context.reasoning_effort is None and not uses_defaults:
                await native_defaults()
            effort = resolve_antigravity_effort(model, context.reasoning_effort, selected.selected_option(defaults))
            if effort is not None and selected.thought is not None:
                if selected.thought.current != effort or self._config_value("thought_level") != effort:
                    selected = await configure("reasoning_effort", effort)
                if selected.model.current != model:
                    raise ModelControlError("model", "Antigravity changed the selected model while applying the reasoning effort.")
                if selected.thought is None or selected.thought.current != effort:
                    raise ModelControlError("reasoning_effort", "Antigravity did not confirm the selected reasoning effort.")
            if compact:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._compact_advertisement_seen.wait(), COMPACT_ADVERTISEMENT_TIMEOUT)
                self._require_compact_advertisement()
            if self._output is None:
                self._output = _OutputStream(AcpOutputRedactor(self._secrets))
            rpc_id = new_rpc_id()
            prompt = _prompt_params(identifier, "/compact" if compact else context.prompt, challenge)
            data = encode_frame(id=rpc_id, method="session/prompt", params=prompt)
            contract = None
            # Rewind requires proof that the opening was installed. An optional
            # handoff observation does not change ordinary chat eligibility.
            history_ready = not io.needs_input_history_proof or (capabilities.close and capabilities.load)
            if not history_ready:
                io.record_steering_failure("capability_missing")
            if routes_bound and history_ready and not self._steer_closed:
                configuration = self._steer_configuration
                if configuration is not None and self._configuration_current(io):
                    contract = ACP_CONFIGURATION_CONTRACT
                    self._steer_revision += 1
                    self._steer_contract = contract
                else:
                    self.invalidate_steering()
            opening = self._input = self._input.model_copy(update={
                "rpc_id": rpc_id, "state": "unknown", "steer_contract": contract,
            })
            await io.authorize_input()
        except ModelControlError as error:
            raise control_failure(error) from error
        except InvalidAcpControl as error:
            raise control_failure(ModelControlError(error.field, str(error))) from error
        except HarnessDeadlineExceeded:
            raise
        except (AcpProtocolError, HarnessOneshotError, TimeoutError, ValueError) as error:
            details = self._redact(error.details) if isinstance(error, AcpRpcError) else None
            raise HarnessPreparationError(self._mask(str(error)), error_code=getattr(error, "error_code", None),
                                          error_details=details) from error

        def verify_config() -> None:
            if (scope is not self._business_scope or self._connection.closed or self._session_id != identifier
                    or self._input is not opening or self._prompt_id is not None or self._status is not None):
                raise HarnessPreparationError.pre_send(
                    "The original Antigravity session no longer accepts the prompt.", "configuration_changed",
                )
            if compact:
                self._require_compact_advertisement()
            binding = io.verify_execution_binding(working_dir)
            if not self._configuration_current(io):
                self.invalidate_steering()
            if uses_defaults and evidence is not None:
                try:
                    evidence.verify(binding)
                except HarnessOneshotError as error:
                    raise HarnessPreparationError.pre_send(str(error), "configuration_changed") from error
            try:
                current = AcpModelOptions.read({"configOptions": self._config_options})
            except InvalidAcpControl as error:
                raise changed_control(ModelControlError(error.field, f"{error}.")) from error
            except AcpProtocolError as error:
                raise changed_control(ModelControlError(
                    "model", "Antigravity changed the selected model controls before sending the prompt.",
                )) from error
            if current.model.current != model:
                raise changed_control(ModelControlError(
                    "model", "Antigravity changed the selected model before sending the prompt.",
                ))
            if (current.thought.current if current.thought else None) != effort:
                raise changed_control(ModelControlError(
                    "reasoning_effort", "Antigravity changed the selected reasoning effort before sending the prompt.",
                ))

        def mark_write() -> None:
            self._prompt_id = rpc_id
            if not compact:
                # Publish only simple model keys, never a peer-supplied
                # address, free-form label or masked credential.
                model_key = re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", model)
                safe_model = model if model_key and self._mask(model) == model else None
                # Native session IDs are opaque peer input. Keep only the
                # stable digest needed to disambiguate the local RPC.
                source = json.dumps(["antigravity-cli", _text_digest(identifier).hex(), rpc_id])
                self._prompt_usage = _PromptUsage(source, safe_model, None if incremental_usage else "unverified_version")
            self._compact_may_have_written = compact
            self._resume_root_text_gap = False
            if io.needs_input_history_proof or io.verifies_handoff_input_group:
                self._opening = opening_blocks
            if commitment is not None:
                self._history_commitments[opening.input_id] = commitment

        try:
            opening_blocks = tuple(block["text"] for block in prompt["prompt"])
            commitment = history_commitment(opening, rpc_id, opening_blocks) if contract is not None else None
            if commitment is not None:
                await self._record_input(opening, history=commitment)
            else:
                await self._record_input(opening)
            await io.write_business_input(scope, data, working_dir=working_dir, verify=verify_config, on_write=mark_write)
            if self._standard_children:
                await io.deliver_driver_output(lambda: ParseOutput(self._present_announcements(io), activity=False))
        except (Exception, asyncio.CancelledError) as error:
            if not io.input_may_have_run:
                # A cancelled wait may have committed the reservation.
                # The original writer still knows that stdin was untouched.
                try:
                    await self._record_input(opening.model_copy(update={"state": "rejected"}), only_if_reserved=True)
                except Exception as recording_error:
                    if not isinstance(error, HarnessPreparationError):
                        raise
                    error.add_note(f"Original input rejection recording failed ({type(recording_error).__name__})")
            raise

    async def steer(self, io: DriverHost, text: str, *, input_id: str | None,
                    target: InputTarget | None) -> InputDispatch:
        scope = io.capture_business_input()
        if (target is None or not isinstance(target.provider, _SessionTarget) or input_id is None
                or scope is not self._business_scope or target != self.active_input_target):
            raise SteerNotAccepted("The original ACP target is closed")
        if input_id in self.pending_steer_inputs:
            raise SteerNotAccepted("The ACP target cannot reserve another input")
        if len(self._steers) >= MAX_PENDING_STEERS:
            raise SteerNotAccepted("The ACP target has too many pending inputs", reason_code="steer_pending_limit")
        if self._steer_write_order >= MAX_ACP_STEER_WRITE_ORDER:
            raise SteerNotAccepted("The ACP execution reached its input retention limit", reason_code="steer_retention_limit")
        rpc_id = new_rpc_id()
        session_id = target.provider.session_id
        challenge = secrets.token_hex(24)
        try:
            wire_prompt = _prompt_params(session_id, text, challenge)
            data = encode_frame(id=rpc_id, method="session/prompt", params=wire_prompt)
        except Exception as error:
            # An encoding refusal has no write slot. Keep the challenge local
            # until the bounded writer accepts responsibility for this input.
            secret = (challenge,)
            logger.warning("ACP prompt preparation failed\n%s",
                           diagnostic_text(io.format_exception(error), secrets=secret))
            message = diagnostic_text(str(error), secrets=secret)
            raise SteerNotAccepted(io.format_diagnostic((message,)) or "ACP prompt preparation failed") from None
        reserved = AcpNativeInputEvidence(
            input_id=input_id, attempt_id=target.attempt_id, owner_request_id=target.owner_request_id,
            kind="steer", connection_generation=target.connection_generation, thread_id=session_id,
        )
        prompt = _SteerPrompt(reserved.model_copy(update={"rpc_id": rpc_id, "state": "unknown"}))
        correlation = (target.connection_generation, rpc_id)
        self._steers[correlation] = prompt
        marking_send = False
        commitment = None

        def verify_target() -> None:
            # Reading the target checks the current binding and challenge gate
            # once, synchronously. Re-evaluate it on both sides of persistence.
            if (self._steers.get(correlation) is not prompt or prompt.evidence.input_id != input_id
                    or prompt.may_have_written or target != self.active_input_target):
                raise SteerNotAccepted("The original ACP target is closed")

        def register_binding() -> None:
            io.activate_mcp_steer(scope, input_id, challenge)

        def mark_write() -> None:
            if not self._overlapping_input:
                self._opening_observed_before_overlap = io.mcp_opening_input_observed
            self._overlapping_input = prompt.may_have_written = True
            self._possibly_joined_steers += 1
            assert prompt.evidence.write_order is not None
            self._written_steers[input_id] = prompt.evidence.write_order
            if commitment is not None:
                self._history_commitments[input_id] = commitment

        async def prepare_write() -> None:
            nonlocal marking_send, commitment
            verify_target()
            if self._steer_write_order >= MAX_ACP_STEER_WRITE_ORDER:
                raise SteerNotAccepted("The ACP execution reached its input retention limit", reason_code="steer_retention_limit")
            self._steer_write_order += 1
            self._retain_input_secret(io, challenge)
            prompt.evidence = prompt.evidence.model_copy(update={
                "write_order": self._steer_write_order, "steer_contract": self._steer_contract,
            })
            marking_send = True
            assert self._input is not None and self._input.rpc_id is not None
            commitment = history_commitment(
                prompt.evidence, self._input.rpc_id, tuple(block["text"] for block in wire_prompt["prompt"]),
            )
            if commitment is not None:
                await self._record_input(prompt.evidence, history=commitment)
            else:
                await self._record_input(prompt.evidence)

        try:
            await self._record_input(reserved)
            await io.write_steering_input(scope, data, working_dir=self._working_dir, prepare=prepare_write,
                                          verify=verify_target, before_write=register_binding, on_write=mark_write)
        except (Exception, asyncio.CancelledError) as error:
            if prompt.may_have_written:
                if not isinstance(error, asyncio.CancelledError):
                    io.fail_stream("native_input_write_failed", error)
            else:
                try:
                    if marking_send:
                        rejected = prompt.evidence.model_copy(update={"state": "rejected"})
                        # The protected commit may finish under repeated Stop.
                        # Owner verifies the durable marker again before requeue.
                        with suppress(asyncio.CancelledError):
                            await self._record_input(rejected, only_if_reserved=True)
                finally:
                    self._steers.pop(correlation, None)
                    if self._tail_response is not None:
                        with suppress(asyncio.CancelledError):
                            await complete_cleanup(io.deliver_driver_output(lambda: self._observe_prompt_group(io)))
                        io.recheck_completion_candidate()
                if isinstance(error, SteerNotAccepted):
                    raise
                raise SteerNotAccepted("ACP steer ended before writing") from error
        assert self._input is not None and self._input.rpc_id is not None
        return InputDispatch(input_id, rpc_id, "pending", input_group_id=self._input.rpc_id)

    def _retain_input_secret(self, io: DriverHost, challenge: str) -> None:
        self._secrets += (challenge,)
        io.redact_mcp_input_challenge(challenge)
        child_streams = self._children.output.values() if self._standard_children else ()
        for stream in (self._output, *child_streams):
            if stream is not None and stream.redactor is not None:
                stream.redactor.add_secret(challenge)
        if self._resume_root_redactor is not None:
            self._resume_root_redactor.add_secret(challenge)
        self._compactions.add_secret(challenge)
        if self._standard_children:
            self._children.root_messages.add_secret(challenge)
            self._children.messages.add_secret(challenge)

    def _mask(self, text: str) -> str:
        return diagnostic_text(text, secrets=self._secrets)

    def _redact(self, value: Any) -> Any:
        return diagnostic_data(value, secrets=self._secrets, omit=ACP_INPUT_FIELD)

    def _flush_text(self) -> list[HarnessEvent]:
        if not self._text:
            return []
        event = self._text_event
        assert event is not None
        text = "".join(self._text)
        self._text.clear()
        self._text_json_bytes = 0
        if diagnostic := _text_diagnostic(text):
            logger.debug("Antigravity output contains diagnostic prefix: %s", diagnostic)
        return [replace(event, content=text)]

    def _answer_source(self) -> AcpAnswerSource | None:
        if self._session_id is None or self._input is None or self._input.rpc_id is None:
            return None
        return AcpAnswerSource(kind="acp", session_id=self._session_id, root_session_id=self._session_id,
                               input_group_id=self._input.rpc_id)

    def _root_observation_source(self, io: DriverHost) -> AcpRecordSource | None:
        if io.input_may_have_run:
            return self._answer_source()
        if self._resumed and self._standard_children and self._session_id is not None:
            return AcpRecordSource(kind="acp", session_id=self._session_id, root_session_id=self._session_id)
        return None

    def _answer_text_source(self, kind: str, source: AcpRecordSource) -> AcpRecordSource:
        # Output belongs to the recipe that opened this attempt, even when
        # a later configuration update permanently closes new inline writes.
        if kind == "agent_message_chunk" and self._steer_contract is not None:
            return source.model_copy(update={"connection_generation": self._connection.generation})
        return source

    def _project_output(self, stream: _OutputStream, events: list[HarnessEvent],
                        projected: list[HarnessEvent], *, interrupted: bool = False) -> bool:
        root = stream is self._output
        prefix_intact = True
        for event in events:
            if event.type == "thinking":
                if not prefix_intact:
                    continue
                if root:
                    projected.extend(self._flush_text())
                prefix_intact = self._project_thinking(stream, event, projected)
                continue
            if prefix_intact:
                prefix_intact = self._seal_thinking(stream, projected, truncated=interrupted)
            if not root:
                if not prefix_intact:
                    return False
                projected.append(replace(event, type="text", text_purpose="child") if event.type == "text_delta" else event)
                continue
            if event.type == "text_delta":
                if prefix_intact:
                    prefix_intact = self._project_text(event, projected)
            elif event.type != "native_empty_answer_chunk":
                # Independent records may follow the first rejected text
                # fragment in the same released matcher batch.
                projected.extend(self._flush_text())
                projected.append(event)
        return prefix_intact

    def _project_text(self, event: HarnessEvent, projected: list[HarnessEvent]) -> bool:
        text = event.content
        assert text
        template = replace(event, type="text", content="")
        if self._text_event != template:
            projected.extend(self._flush_text())
            self._text_event = template
            self._text_capacity = _content_capacity(event_payload_size(template), target=_ROOT_TEXT_BLOCK_BYTES)
            self._text_preview_capacity = EVENT_BUFFER_BYTES - event_payload_size(replace(event, content=""))
        offset = 0
        while offset < len(text):
            room = self._text_capacity - self._text_json_bytes
            piece = text[offset:offset + max(0, room)]
            size = json_text_bytes(piece)
            if size > room:
                piece = _text_prefix(piece, json_bytes=room)
                size = json_text_bytes(piece)
            if not piece:
                if self._text:
                    projected.extend(self._flush_text())
                    continue
                # The Harness owns rejection. Measure the actual required
                # event with its first indivisible character at that boundary.
                projected.append(replace(template, content=text[offset:offset + 1]))
                return False
            offset += len(piece)
            if not self._text:
                # Aggregation uses the first fragment's origin for each block.
                self._text_event = template
            self._text.append(piece)
            self._text_json_bytes += size
            if event.answer_group is not None and size <= self._text_preview_capacity:
                projected.append(replace(event, content=piece))
            if offset < len(text) or self._text_json_bytes == self._text_capacity:
                projected.extend(self._flush_text())
        return True

    def _project_thinking(self, stream: _OutputStream, event: HarnessEvent, projected: list[HarnessEvent]) -> bool:
        assert event.content is not None
        root = stream is self._output
        remaining = event.content
        while remaining:
            block = stream.thinking
            if block is not None and event.observation_source != block.observation_source:
                self._seal_thinking(stream, projected)
                block = None
            if block is None:
                block = _thinking_block(event)
                stream.thinking_capacity = _content_capacity(
                    event_payload_size(block), target=_ROOT_TEXT_BLOCK_BYTES if root else EVENT_BUFFER_BYTES,
                )
                stream.thinking_preview_capacity = EVENT_BUFFER_BYTES - event_payload_size(replace(block, type="thinking_delta"))
            budget = _THINKING_BLOCK_BYTES - stream.thinking_bytes
            json_room = stream.thinking_capacity - stream.thinking_json_bytes
            chars = max(0, min(THINKING_PREVIEW_CHARS - len(block.content or ""), json_room))
            piece = remaining[:chars]
            size, json_size = len(evidence_bytes(piece)), json_text_bytes(piece)
            if size > budget or json_size > json_room:
                piece = _text_prefix(piece, json_bytes=json_room, utf8_bytes=budget)
                size, json_size = len(evidence_bytes(piece)), json_text_bytes(piece)
            if not piece and stream.thinking is None:
                projected.append(replace(block, content=remaining[:1]))
                return False
            if piece:
                remaining = remaining[len(piece):]
                stream.thinking_bytes += size
                stream.thinking_json_bytes += json_size
                block = replace(block, content=(block.content or "") + piece)
                stream.thinking = block
                if stream.thinking_json_bytes <= stream.thinking_preview_capacity:
                    preview = replace(block, type="thinking_delta")
                    if (projected and projected[-1].type == "thinking_delta"
                            and projected[-1].tool_input == preview.tool_input):
                        projected[-1] = preview
                    else:
                        projected.append(preview)
            if (remaining or stream.thinking_bytes == _THINKING_BLOCK_BYTES
                    or stream.thinking_json_bytes == stream.thinking_capacity
                    or len(block.content or "") == THINKING_PREVIEW_CHARS):
                self._seal_thinking(stream, projected)
        return True

    def _seal_thinking(self, stream: _OutputStream, projected: list[HarnessEvent], *, truncated: bool = False) -> bool:
        block, stream.thinking = stream.thinking, None
        size = stream.thinking_json_bytes
        stream.thinking_bytes = stream.thinking_json_bytes = 0
        if block is None:
            return True
        if not truncated:
            projected.append(block)
            return True
        block = replace(block, tool_input={**(block.tool_input or {}), "thinking_truncated": True})
        room = EVENT_BUFFER_BYTES - event_payload_size(replace(block, content=""))
        if size <= room:
            projected.append(block)
            return True
        # An interruption adds a control field. Refit only that boundary block.
        remaining = block.content or ""
        assert remaining
        while remaining:
            piece = _text_prefix(remaining, json_bytes=room)
            if not piece:
                projected.append(replace(block, content=remaining[:1]))
                return False
            projected.append(replace(block, content=piece))
            remaining = remaining[len(piece):]
            if remaining:
                block = _thinking_block(block, truncated=True)
        return True

    def _ordered_output(self, io: DriverHost, events: list[HarnessEvent], *, position: NativeFramePosition,
                        child: AcpChild | None = None, activity: bool = True, retain: bool = True) -> ParseOutput:
        activity = activity and not self._answer_sealed
        projected: list[HarnessEvent] = []
        for event in events:
            if event.frame_position is None:
                event.frame_position = position
            stream = self._stream_for(event)
            if stream is None:
                continue
            redactor = stream.redactor
            if redactor is None:
                # A root text gap closes that matcher. Structurally redacted
                # records still have their own identity and handoff checks.
                if stream is self._output and event.type not in _TEXT_CHUNK_EVENTS:
                    projected.append(event)
                elif child is not None:
                    child.reject_dependents(event)
                continue
            source = event.observation_source
            if stream is self._output and not self._answer_sealed and (
                event.type == "native_empty_answer_chunk"
                or isinstance(source, AcpRecordSource) and source.input_group_id is not None
            ):
                if event.type in {"text_delta", "native_empty_answer_chunk"}:
                    self._answer_group_observed = True
                    self._steer_segment_observed |= self._possibly_joined_steers > 0
                    event = replace(event, answer_group=self._answer_group)
                elif event.type == "tool_use" or (event.tool_patch or {}).get("mode") == "snapshot":
                    self._answer_group += 1
                    self._answer_group_observed = False
                    self._answer_segment_start = self._answer_group
                    self._steer_segment_observed = False
            content = event.content
            root = stream is self._output
            split = event.type in {"thinking", "text_delta"} and bool(content)
            frame = AcpTextFrame(_CHILD_ANSWER_FRAME_CHARS) if split and not root and event.type == "text_delta" else None
            chars = _ROOT_TEXT_CHARS if root else _CHILD_TEXT_CHARS
            # Root source identities belong to this attempt and are shared by
            # the pieces. Charge undecided text and its own envelope here, then
            # charge the full sourced event at projection and Harness admission.
            overhead = (
                event_payload_size(replace(event, content="", observation_source=None, answer_source=None))
                if root and split else None
            )
            # Slice strings before redaction and keep one matcher across cuts.
            pieces = (
                ((replace(event, content=content[index:index + chars]), index + chars >= len(content))
                 for index in range(0, len(content), chars))
                if split and content is not None else iter(((event, True),))
            )
            batches = (
                (redactor.feed(piece, frame=frame, final_piece=final_piece, text_overhead=overhead) for piece, final_piece in pieces)
                if retain else redactor.scan_omitted_text(content or "")
            )
            for safe in batches:
                if safe is None:
                    if root:
                        rejection = redactor.rejection or {}
                        projected.extend(self._finish_root_text())
                        if (event.type not in _TEXT_CHUNK_EVENTS
                                and rejection.get("incoming_event_bytes", 0) > EVENT_BUFFER_BYTES):
                            # The complete structured event cannot fit as a
                            # single frame. Let the Harness measure its final
                            # envelope with the normalized tool identity.
                            projected.append(event)
                        else:
                            io.fail_stream("native_output_overflow", "Antigravity output exceeded the redaction capacity",
                                           context={"capacity": "redactor", "line": position.line,
                                                    "wire_bytes": position.wire_bytes, **rejection})
                        return ParseOutput(projected, activity=activity)
                    assert child is not None
                    child.record_detail_loss()
                    interrupted = self._finish_stream(stream, complete=False)
                    if event.type == "thinking" and not any(item.type == "thinking" for item in interrupted):
                        self._project_thinking(stream, replace(event, content="Further thinking was not collected."), interrupted)
                        self._seal_thinking(stream, interrupted, truncated=True)
                    projected.extend(interrupted)
                    if frame is not None:
                        incomplete: list[HarnessEvent] = []
                        frame.publish(event, incomplete, truncated=True)
                        self._project_output(stream, incomplete, projected)
                    # A queued replacement may precede this missing append.
                    # Admit that prefix before recording the broken dependency.
                    prefix = self._admit_child_details(child, projected)
                    child.reject_dependents(event)
                    return ParseOutput(prefix, activity=activity)
                if not self._project_output(stream, safe, projected):
                    stream.redactor = None
                    if not root:
                        return ParseOutput(self._admit_child_details(child, projected), activity=activity)
                    # Text held beyond the gap is withheld. Finishing the
                    # matcher still releases its pending independent records.
                    projected.extend(item for item in redactor.finish(complete=False)
                                     if item.type not in _TEXT_CHUNK_EVENTS)
                    break
        if child is not None:
            return ParseOutput(self._admit_child_details(child, projected), activity=activity)
        if self._text_event is not None and self._text_event.answer_group is None:
            projected.extend(self._flush_text())
        return ParseOutput(projected, activity=activity)

    def _stream_for(self, event: HarnessEvent) -> _OutputStream | None:
        source = event.observation_source
        if event.observation_work is None:
            if isinstance(source, AcpRecordSource) and source.session_id != source.root_session_id:
                return None
            return self._output
        # Only the already bound observation can address a child stream.
        if (not isinstance(source, AcpRecordSource)
                or source.root_session_id != self._session_id or source.session_id == source.root_session_id):
            return None
        card = event.observation_work.card_id
        if (stream := self._children.output.get(card)) is not None:
            return stream if stream.child_session_id == source.session_id else None
        if len(self._children.output) >= WORK_OBSERVATION_LIMIT:
            return None
        stream = _OutputStream(AcpOutputRedactor(self._secrets,
            max_events=EVENT_BUFFER_COUNT // WORK_OBSERVATION_LIMIT,
            max_bytes=EVENT_BUFFER_BYTES // WORK_OBSERVATION_LIMIT), child_session_id=source.session_id)
        self._children.output[card] = stream
        return stream

    def _finish_stream(self, stream: _OutputStream, *, complete: bool,
                       answer_complete: bool = False) -> list[HarnessEvent]:
        redactor, stream.redactor = stream.redactor, None
        events: list[HarnessEvent] = []
        if redactor is not None:
            self._project_output(stream, redactor.finish(complete=complete, answer_complete=answer_complete),
                                 events, interrupted=not complete)
        if stream is self._output and self._text_event is not None and self._text_event.answer_group is None:
            events.extend(self._flush_text())
        self._seal_thinking(stream, events, truncated=not complete)
        return events

    def _seal_answer(self) -> list[HarnessEvent]:
        stream = self._output
        events = self._flush_text()
        if stream is not None:
            self._seal_thinking(stream, events)
            if stream.redactor is not None:
                stream.redactor.seal_answer()
        # Already observed deltas keep their answer group even if the matcher
        # needs later bytes to decide which suffix can be saved.
        self._answer_sealed = True
        return events

    def _finish_output(self, *, complete: bool, answer_complete: bool = False,
                       disconnected: bool = False) -> list[HarnessEvent]:
        events = self._finish_stream(
            self._output, complete=complete, answer_complete=answer_complete,
        ) if self._output is not None else []
        self._output = None
        if self._standard_children:
            for _, messages in self._children.root_messages.finish(complete=lambda _: complete):
                events.extend(messages)
        events.extend(self._history_tools.finish_settlements())
        events.extend(self._root_tools.finish_settlements())
        if self._standard_children:
            events.extend(self._finish_child_output(complete=complete, disconnected=disconnected))
        return [*events, *self._flush_text()]

    def _finish_root_text(self) -> list[HarnessEvent]:
        stream = self._output
        events = self._finish_stream(stream, complete=False) if stream is not None else []
        return [*events, *self._flush_text()]

    def _root_tool_overflow(self, io: DriverHost, detail: str, context: dict[str, Any], *,
                            position: NativeFramePosition) -> ParseOutput:
        prefix = self._finish_root_text()
        io.fail_stream("native_output_overflow", detail, context={
            **context, "line": position.line, "wire_bytes": position.wire_bytes,
        })
        return ParseOutput(prefix, activity=False)

    def _finish_child_output(self, *, complete: bool, disconnected: bool = False) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []

        def child_complete(child: AcpChild) -> bool:
            return complete and not child.details_truncated and not (disconnected and child.foreground_pending)

        for card, stream in self._children.output.items():
            child = self._children.works[card]
            events.extend(self._admit_child_details(child, self._finish_stream(
                stream, complete=child_complete(child),
            )))
        self._children.output.clear()

        def complete_message(work: NativeWorkRef | None) -> bool:
            return work is not None and child_complete(self._children.works[work.card_id])

        for work, messages in self._children.messages.finish(complete=complete_message):
            assert work is not None
            child = self._children.works[work.card_id]
            events.extend(self._admit_child_message_prefix(child, messages))
        for settlement in self._children.tools.finish_settlements():
            assert settlement.observation_work is not None
            events.extend(self._admit_child_details(self._children.works[settlement.observation_work.card_id], [settlement]))
        return events

    def _ordered_compaction(self, io: DriverHost, event: HarnessEvent) -> list[HarnessEvent]:
        assert event.frame_position is not None
        child = self._children.works[event.observation_work.card_id] if event.observation_work else None
        if child is None and self._output is None:
            return [event]
        # Only the patch waits behind pending text. Charge released details and
        # introduce any missing cards after the matcher has decided their order.
        return self._ordered_output(io, [event], position=event.frame_position, child=child, activity=False).events

    def _finish_compactions(self, *, observation_complete: bool) -> list[HarnessEvent]:
        events = []
        complete = observation_complete and self._terminal_stop_reason == "end_turn"
        for event in self._compactions.finish(prompt_complete=complete):
            child = self._children.works[event.observation_work.card_id] if event.observation_work else None
            events.extend(self._admit_child_details(child, [event]))
        return events

    def _compaction_source(self, root_id: str, child: AcpChild | None) -> AcpRecordSource:
        origin = child.source(root_id, None) if child is not None else AcpRecordSource(
            kind="acp", session_id=root_id, root_session_id=root_id,
        )
        return origin.model_copy(update={"connection_generation": self._connection.generation})

    def _update(self, io: DriverHost, params: dict[str, Any], *, position: NativeFramePosition,
                staged_child: AcpChild | None = None,
                staged: _AcpToolFrame | AcpMessageFrame | None = None, replayed: bool = False) -> ParseOutput:
        session = params.get("sessionId")
        root_id = self._session_id or self._resuming_root
        if root_id is None or not isinstance(session, str):
            return ParseOutput()
        root = session == root_id
        child = staged_child or (self._child(session) if not root else None)
        if not root and child is None:
            return ParseOutput()
        update = object_fields(params.get("update"))
        kind = update.get("sessionUpdate")
        source = self._root_observation_source(io)
        if kind == "subagent_update" and self._standard_children:
            subject = update.get("sessionId")
            previous = self._children.get(subject) if isinstance(subject, str) else None
            was_pending = previous is not None and previous.foreground_pending
            prior_state = (previous.state, previous.stop_reason) if previous is not None else (None, None)
            prior_confirmed = (previous.confirmed_foreground, previous.confirmed_stop_reason) if previous else (None, None)
            prior_labels = (previous.title, previous.description) if previous is not None else None
            historical = self._replay is not None and self._replay.phase == "loading"
            try:
                announced = self._children.announce(root_id, session, update, self._mask,
                                                    original_directory=self._working_dir,
                                                    historical=historical,
                                                    truncated_cards=self._resume_detail_gaps)
            except AcpChildCapacityExceeded as error:
                io.fail_stream("native_control_overflow", str(error))
                return ParseOutput()
            if announced is None or historical:
                return ParseOutput()
            confirmed_changed = (announced.confirmed_foreground, announced.confirmed_stop_reason) != prior_confirmed
            if confirmed_changed and announced.confirmed_stop_reason == "cancelled":
                if self._resuming_root is not None:
                    self._resume_cancellations.update(io.pending_native_responses(announced.session_id))
                else:
                    io.cancel_native_responses(announced.session_id)
            elif confirmed_changed and was_pending and not announced.foreground_pending:
                io.cancel_native_responses(announced.session_id, method="elicitation/create", reason="native_resolved")
            if source is None:
                return ParseOutput()
            state_changed = (announced.state, announced.stop_reason) != prior_state
            activity = not self._answer_sealed and confirmed_changed and (was_pending or announced.foreground_pending)
            if announced.work is None:
                return ParseOutput(self._child_presentation_gap(), activity=activity)
            events = self._present_work(announced, source)
            if not events:
                if state_changed:
                    events.append(announced.observe(root_id, source.input_group_id))
                if (announced.title, announced.description) != prior_labels:
                    events.extend(self._children.admit_labels(announced, source))
            if self._dispatch_evidence and root and source.input_group_id is not None:
                events.extend(self._observe_dispatch(io, announced, update, source, position))
            return ParseOutput(events, activity=activity)
        if root and kind == "available_commands_update":
            commands = update.get("availableCommands")
            if isinstance(commands, list) and all(
                isinstance(command, dict) and isinstance(command.get("name"), str) and command["name"]
                for command in commands
            ):
                self._compact_advertised = any(command["name"] == "compact" for command in commands)
                self._compact_advertisement_seen.set()
            else:
                self._compact_advertised = False
                self._compact_advertisement_seen.clear()
            return ParseOutput(activity=False)
        if self._session_id is None:
            return ParseOutput()
        if kind in COMPACTION_UPDATES:
            if root and not replayed and self._prompt_usage is not None:
                self._prompt_usage.issue = "ambiguous_prompt"
            if child is not None:
                owner = self._compactions.bind_work(session, update, child.work, self._mask)
                if owner is not None:
                    child = self._children.works[owner.card_id]
                elif child.work is not None:
                    child.record_detail_loss(stop=False)
                    return ParseOutput(activity=False)
            if child is not None and not child.accepts_details:
                self._compactions.note_omission(child.session_id, update, self._mask)
                return ParseOutput(activity=False)
            events = []
            for patch in self._compactions.observe(
                update, self._compaction_source(root_id, child), child.work if child is not None else None,
                position=position, during_resume=replayed or self._resumed and not io.input_may_have_run,
                secrets=self._secrets, mask=self._mask, redact=self._redact,
            ):
                if patch.type == "collection_error":
                    if child is not None:
                        child.record_detail_loss(stop=False)
                        continue
                    patch.frame_position = position
                events.extend(self._ordered_compaction(io, patch))
            return ParseOutput(events, activity=False)
        if root and kind == "config_option_update":
            self._replace_config(update)
            event = HarnessEvent(type="config_options", raw=self._redact({
                "configOptions": self._config_options,
            }))
            if not io.input_may_have_run:
                return ParseOutput([event], activity=False)
            if self._output is not None:
                return self._ordered_output(io, [event], position=position, activity=False)
            return ParseOutput()
        if source is None or child is None and self._output is None:
            return ParseOutput()
        observation_source = child.source(root_id, source.input_group_id) if child else source
        if kind in _TOOL_UPDATES:
            tool_frame = staged if isinstance(staged, _AcpToolFrame) else self._observe_tool(io, update, observation_source, child)
            if isinstance(tool_frame, ParseOutput):
                return tool_frame
            if tool_frame is None:
                return ParseOutput(activity=False)
            return self._tool_update(io, update, child, tool_frame, position=position)
        if self._standard_children and kind in _SESSION_MESSAGE_UPDATES:
            frame = staged if isinstance(staged, AcpMessageFrame) else None
            return self._message_update(io, update, observation_source, child, frame, position=position)
        text = _output_text(update)
        if child is not None and not child.accepts_details:
            events = self._child_presentation_gap() if child.work is None else []
            return ParseOutput(events, activity=not self._answer_sealed and bool(text))
        if text is not None:
            if not text:
                if root and io.input_may_have_run and kind == "agent_message_chunk":
                    return self._ordered_output(io, [HarnessEvent(type="native_empty_answer_chunk")],
                                                position=position, activity=False)
                return ParseOutput(activity=False)
            assert isinstance(kind, str)
            if root:
                observation_source = self._answer_text_source(kind, observation_source)
            event = _chunk_event(kind, text, observation_source, child)
            retain = not root or not self._resume_root_text_gap
            return self._ordered_output(io, [event], position=position, child=child, activity=retain, retain=retain)
        return ParseOutput(activity=False)

    def _dispatch_cards(self, key: tuple[str, str], fields: dict[str, Any]) -> list[str]:
        # A session reference is display-only. The controlled peer also has
        # to identify this invocation from the specific child's work.
        if not self._dispatch_evidence or self._root_tools.progress_by_call[key].reused:
            return []
        root, call = key
        references = {item["sessionId"] for item in fields.get("content", [])
                      if isinstance(item, dict) and item.get("type") == "session"
                      and isinstance(item.get("sessionId"), str)}
        return [card for card, child in self._children.works.items()
                if child.parent_id == root and child.session_id in references
                and child.dispatch_call == call and not child.dispatch_conflict]

    def _dispatch_changes(self, key: tuple[str, str], call_id: str, cards: list[str],
                          group: str) -> list[HarnessEvent]:
        # Keep the work's independent witness. A caller's list alone must
        # never redirect a saved invocation to another turn on import.
        root, call = key
        events = []
        for card, child in self._children.works.items():
            if child.parent_id != root or child.dispatch_call != call:
                continue
            confirmed = call_id if card in cards else None
            if child.dispatch_id != confirmed:
                child.dispatch_id = confirmed
                events.append(child.observe(root, group))
        return events

    def _observe_dispatch(self, io: DriverHost, child: AcpChild, update: dict[str, Any], source: AcpRecordSource,
                          position: NativeFramePosition) -> list[HarnessEvent]:
        proof = object_fields(object_fields(update.get("_meta")).get(_DISPATCH_META))
        call, segment = proof.get("toolCallId"), proof.get("segment")
        if (not child.foreground_pending or type(segment) is not int or segment != child.work_segment
                or not isinstance(call, str) or not 0 < len(call) <= 1024 or self._mask(call) != call
                or child.dispatch_conflict or child.dispatch_call == call):
            return []
        if child.dispatch_call is not None:
            child.dispatch_conflict = True
        else:
            child.dispatch_call = call
        # When the call came first, append a display observation. A saved
        # NativeWorkRef is immutable, including its original trigger.
        key = source.root_session_id, child.dispatch_call
        prior = self._root_tools.calls.get(key)
        if prior is None or not is_acp_subagent_invocation(prior.name):
            return []
        progress = self._root_tools.progress_by_call[key]
        if progress.reused or source.input_group_id is None or progress.source.input_group_id != source.input_group_id:
            return []
        cards = self._dispatch_cards(key, prior.fields)
        if not child.dispatch_conflict and (child.work is None or child.work.card_id not in cards):
            return []
        changes = _invocation_changes(io, prior, f"{self._connection.generation}:{key[1]}", key[0], cards)
        events = self._ordered_output(io, changes, position=position, activity=False).events
        events.extend(self._dispatch_changes(key, prior.id, cards, source.input_group_id))
        return events

    def _progress_source(self, source: AcpRecordSource, child: AcpChild | None) -> AcpRecordSource:
        segment = child.work_segment if child is not None and child.foreground_pending else None
        return source.model_copy(update={"connection_generation": self._connection.generation,
                                         "child_work_segment": segment})

    def _current_progress(self, source: AcpRecordSource, child: AcpChild | None) -> bool:
        if self._answer_sealed:
            return False
        if child is not None:
            # A running child can span resume, but a later segment cannot inherit its patches.
            return child.foreground_pending and source.child_work_segment == child.work_segment
        return self._input is not None and source.input_group_id is not None and source.input_group_id == self._input.rpc_id

    def _message_update(self, io: DriverHost, update: dict[str, Any], source: AcpRecordSource, child: AcpChild | None,
                        frame: AcpMessageFrame | None, *, position: NativeFramePosition) -> ParseOutput:
        messages = self._children.root_messages if child is None else self._children.messages
        staged = frame is not None
        if frame is None:
            frame = messages.observe(update, self._progress_source(source, child), self._mask, child.work if child else None)
            limited = frame.activity_limited if frame is not None else messages.owner_limit_reached
            if limited and not self._answer_sealed and io.admission_closed_at is None:
                self._activity_coverage_limited = True
            if frame is None and messages.owner_limit_reached:
                return ParseOutput(self._child_presentation_gap(), activity=False)
        activity = frame is not None and frame.activity and self._current_progress(frame.source, child)
        if frame is not None and frame.work is not None:
            child = self._children.works[frame.work.card_id]
        if child is not None and not child.accepts_details:
            events = self._child_presentation_gap() if child.work is None else []
            return ParseOutput(events, activity=activity)
        if frame is None:
            return ParseOutput(activity=False)
        events, truncated = messages.project(update, frame, position=position, staged=staged,
                                             mask=self._mask, redact=self._redact)
        if child is not None and events:
            events = self._admit_child_message_prefix(child, events)
            if not child.accepts_details:
                messages.reject_projection(frame)
                truncated = True
        if truncated:
            if child is not None:
                child.record_detail_loss()
                if coverage := child.report_truncation(self._root_observation_source(io)):
                    events.append(coverage)
            elif not self._root_message_limit_reached:
                self._root_message_limit_reached = True
                events.append(HarnessEvent(type="collection_error", error_code="native_observation_truncated",
                                           observation_budget="coverage",
                                           content="Additional Antigravity root communications were not collected."))
        return ParseOutput(events, activity=activity)

    def _present_announcements(self, io: DriverHost) -> list[HarnessEvent]:
        source = self._root_observation_source(io)
        if source is None or self._replay is not None:
            return []
        events = []
        for child in self._children.works.values():
            if child.announced and not child.presented:
                events.extend(self._present_work(child, source))
        if self._children.messages.owner_limit_reached or any(
                child.announced and child.work is None for child in self._children.nodes.values()):
            events.extend(self._child_presentation_gap())
        return events

    def _child_presentation_gap(self) -> list[HarnessEvent]:
        if self._child_presentation_limit_reached:
            return []
        self._child_presentation_limit_reached = True
        return [HarnessEvent(type="collection_error", error_code="native_observation_truncated",
                             observation_budget="coverage",
                             content="Some Antigravity child observations could not be collected.")]

    def _present_work(self, child: AcpChild, source: AcpRecordSource) -> list[HarnessEvent]:
        branch = []
        current: AcpChild | None = child
        while current is not None and current.work is not None and not current.presented:
            branch.append(current)
            current = self._children.works.get(current.work.parent_card_id or "")
        for member in branch:
            member.presented = True
        return [event for member in reversed(branch) for event in self._children.present(member, source)]

    def _admit_child_details(self, child: AcpChild | None, events: list[HarnessEvent]) -> list[HarnessEvent]:
        if child is None:
            return events
        if any((event.tool_input or {}).get("text_truncated") is True for event in events):
            child.record_detail_loss(stop=False)
        events = self._children.admit_details(child, events)
        if not events:
            return events
        source = events[0].observation_source
        assert isinstance(source, AcpRecordSource)
        return [*self._present_work(child, source), *events]

    def _admit_child_message_prefix(self, child: AcpChild, messages: list[HarnessEvent]) -> list[HarnessEvent]:
        events: list[HarnessEvent] = []
        for message in messages:
            admitted = self._admit_child_details(child, [message])
            if not admitted:
                # An append after a missing replacement or body fragment
                # would attach to an unrelated or incomplete saved prefix.
                break
            events.extend(admitted)
        return events

    def _stage_resume_update(self, io: DriverHost, params: dict[str, Any], update: dict[str, Any]) -> None:
        session = params.get("sessionId")
        root_id = self._resuming_root
        if root_id is None or not isinstance(session, str):
            return
        child = self._child(session)
        root = session == root_id
        if not root and child is None:
            return
        # Keep activity evidence even when the observation cannot be staged.
        # The matched resume response publishes no activity.
        staged: _AcpToolFrame | AcpMessageFrame | None = None
        kind = update.get("sessionUpdate")
        text = _output_text(update)
        if kind in _OUTPUT_CHUNKS and not text:
            return
        if kind in (*_TOOL_UPDATES, *_SESSION_MESSAGE_UPDATES):
            source = child.source(root_id, None) if child else AcpRecordSource(
                kind="acp", session_id=root_id, root_session_id=root_id,
            )
            if kind in _TOOL_UPDATES:
                tool = self._observe_tool(io, update, source, child)
                assert not isinstance(tool, ParseOutput)
                staged = tool
            else:
                messages = self._children.root_messages if root else self._children.messages
                staged = messages.observe(update, self._progress_source(source, child), self._mask, child.work if child else None)
            if staged is None:
                return
            if isinstance(staged, AcpMessageFrame):
                if staged.work is not None:
                    child = self._children.works[staged.work.card_id]
            elif kind != "tool_call":
                child = staged.index.progress_by_call[staged.key].child
        elif child is not None and kind in COMPACTION_UPDATES:
            owner = self._compactions.bind_work(session, update, child.work, self._mask)
            if owner is not None:
                child = self._children.works[owner.card_id]
        if child is not None and not child.accepts_details:
            return
        card = child.work.card_id if child and child.work else None
        if card not in self._resume_detail_gaps:
            count, used = self._resume_usage.get(root, (0, 0))
            size = len(json.dumps(params))
            if count < EVENT_BUFFER_COUNT // 4 and used + size <= EVENT_BUFFER_BYTES // 4:
                self._resume_updates.append((params, staged, io.stdout_frame_position, child))
                self._resume_usage[root] = count + 1, used + size
                return
            self._resume_detail_gaps.add(card)
        if kind in COMPACTION_UPDATES:
            self._resume_compaction_gaps.record(
                update, self._compaction_source(root_id, child), child.work if child is not None else None,
                io.stdout_frame_position, self._mask,
            )
        if root:
            if isinstance(staged, AcpMessageFrame):
                self._children.root_messages.discard_staged_frame(staged)
            elif text:
                self._retain_resume_root_redaction(root_id, text, io.stdout_frame_position)

    def _retain_resume_root_redaction(self, root_id: str, text: str, position: NativeFramePosition) -> None:
        chunks = [(text, position)]
        if not self._resume_root_text_gap:
            self._resume_root_text_gap = True
            self._resume_root_redactor = AcpOutputRedactor(self._secrets)
            # Rebuild only the matcher state. The staged prefix is projected
            # once, with its original attribution, on the matched response.
            chunks[:0] = [
                (prefix, origin) for params, _, origin, _ in self._resume_updates
                if params.get("sessionId") == root_id and (prefix := _output_text(params["update"]))
            ]
        if (redactor := self._resume_root_redactor) is None:
            return
        for chunk, origin in chunks:
            for safe in redactor.scan_omitted_text(chunk):
                if safe is None:
                    self._resume_redaction_rejection = {
                        "line": origin.line, "wire_bytes": origin.wire_bytes, **(redactor.rejection or {}),
                    }
                    self._resume_root_redactor = None
                    return

    def _promote_resume_updates(self, io: DriverHost) -> ParseOutput:
        io.cancel_pending_native_responses(self._resume_cancellations)
        self._resume_cancellations.clear()
        events = self._present_announcements(io)
        root_text_gap = self._resume_root_text_gap
        self._resume_root_text_gap = False
        for params, staged, position, owner in self._resume_updates:
            events.extend(self._receive_update(io, params, staged=staged, replay_position=position, staged_child=owner).events)
        for event in self._compactions.break_resume_continuity(self._resume_compaction_gaps):
            events.extend(self._ordered_compaction(io, event))
        self._resume_compaction_gaps = AcpCompactionGaps()
        self._resume_root_text_gap = root_text_gap
        if root_text_gap and (stream := self._output) is not None:
            events.extend(self._finish_stream(stream, complete=False))
            stream.redactor, self._resume_root_redactor = self._resume_root_redactor, None
            if stream.redactor is None:
                io.fail_stream("native_output_overflow", "Antigravity resume redaction exceeded the bounded capacity",
                               context={"capacity": "redactor", **(self._resume_redaction_rejection or {})})
            self._resume_redaction_rejection = None
        if self._standard_children:
            for _, messages in self._children.root_messages.finish_staging():
                events.extend(messages)
            for work, messages in self._children.messages.finish_staging(truncated_cards=self._resume_detail_gaps):
                assert work is not None
                events.extend(self._admit_child_message_prefix(self._children.works[work.card_id], messages))
        root_source = self._root_observation_source(io)
        for card in self._resume_detail_gaps:
            if card is not None:
                truncated = self._children.works[card]
                if child_stream := self._children.output.get(card):
                    events.extend(self._admit_child_details(truncated, self._finish_stream(child_stream, complete=False)))
                truncated.record_detail_loss()
                if coverage := truncated.report_truncation(root_source):
                    events.append(coverage)
            else:
                events.append(HarnessEvent(type="collection_error", error_code="native_observation_truncated",
                                           observation_budget="coverage",
                                           content="Additional Antigravity root observations during resume were not collected."))
        self._resume_updates.clear()
        self._resume_detail_gaps.clear()
        self._resume_usage.clear()
        return ParseOutput(events, activity=False)

    def _receive_update(self, io: DriverHost, params: dict[str, Any], *,
                        staged_child: AcpChild | None = None,
                        staged: _AcpToolFrame | AcpMessageFrame | None = None,
                        replay_position: NativeFramePosition | None = None) -> ParseOutput:
        update = object_fields(params.get("update"))
        kind = update.get("sessionUpdate")
        if self._retirement_close_confirmed or self._replay is not None and self._replay.phase == "closed":
            return ParseOutput(activity=False)
        if self._replay is not None and self._replay.phase == "loading":
            self._replay.update(params, grouped_opening=self._group_replay is not None and self._group_replay.opening_id is not None)
            if kind != "subagent_update":
                return ParseOutput()
        if self._replay is not None and self._replay.phase == "verified" and kind in COMPACTION_UPDATES:
            # Untagged load-tail frames can follow the matched response.
            return ParseOutput(activity=False)
        root = self._resuming_root or self._session_id
        if (not self._standard_children and not io.input_may_have_run and root is not None
                and params.get("sessionId") == root and kind in _TOOL_UPDATES):
            # Ordinary connections don't present history during resume.
            source = AcpRecordSource(kind="acp", session_id=root, root_session_id=root)
            self._observe_tool(io, update, source, None)
            return ParseOutput(activity=False)
        if self._resuming_root is not None and (
            kind in COMPACTION_UPDATES or self._standard_children and
            kind in (*_TOOL_UPDATES, *_SESSION_MESSAGE_UPDATES, *_OUTPUT_CHUNKS)
        ):
            self._stage_resume_update(io, params, update)
            return ParseOutput()
        opening = self._present_announcements(io) if self._standard_children else []
        output = self._update(io, params, staged=staged, position=replay_position or io.stdout_frame_position,
                              replayed=replay_position is not None, staged_child=staged_child)
        session = params.get("sessionId")
        subject = update.get("sessionId") if kind == "subagent_update" else session
        child = self._child(subject) if isinstance(subject, str) else None
        if child is not None:
            if coverage := child.report_truncation(self._root_observation_source(io)):
                output.events.append(coverage)
        # Resume observations and trailing child details remain readable.
        # Only the state transition itself may close an active child's window.
        if (not io.input_may_have_run or replay_position is not None
                or child is not None and kind != "subagent_update" and not child.foreground_pending):
            output.activity = False
        if output.activity:
            progress_at = time.monotonic()
            self._activity_scope = "child" if child is not None else "root"
            if child is not None:
                child.last_progress_at = progress_at
            if kind in _TOOL_UPDATES and isinstance(session, str):
                index = self._children.tools if child is not None else self._root_tools
                if (progress := index.progress_by_call.get((session, _tool_call_id(update)))) is not None:
                    progress.last_progress_at = progress_at
        if opening and not output.events and output.activity is None:
            output.activity = False
        output.events[:0] = opening
        return output

    def _observe_tool(self, io: DriverHost, update: dict[str, Any], source: AcpRecordSource,
                      child: AcpChild | None) -> _AcpToolFrame | ParseOutput | None:
        key = source.session_id, _tool_call_id(update)
        start = update.get("sessionUpdate") == "tool_call"
        index = self._root_tools if child is None else self._children.tools
        if child is None and (source.input_group_id is None or key in self._history_tools.progress_by_call):
            index = self._history_tools
        prior = index.progress_by_call.get(key)
        source = prior.source if prior and index is self._history_tools else self._progress_source(source, child)
        name, content = update.get("name"), update.get("content")
        if (name is not None and (not isinstance(name, str) or not name)
                or content is not None and not isinstance(content, list)):
            raise AcpProtocolError("ACP tool update contains an invalid name or content")
        complete = (name is not None and update.get("status") in _TOOL_TERMINAL
                    and (update.get("rawOutput") is not None or content is not None))
        # A command report can precede further evidence through session/close.
        # Keep collecting even if this particular report is historical or
        # cannot be displayed. Only bound calls participate in settlement.
        command = is_acp_command_observation(name or ACP_UNNAMED_TOOL, update.get("rawOutput"))
        if io.input_may_have_run and command:
            self.retains_retirement_output = True
        # Once history is incomplete even a full patch may be old. Keep
        # unproven command evidence conservative, but admit new tool starts.
        ambiguous = index is self._root_tools and self._history_incomplete
        unattributed = (not start and prior is None and index is not self._history_tools
                        and (not complete or ambiguous))
        # A complete unbound status poll can neither launch work nor prove
        # that a current command exited, including during compaction.
        if unattributed and complete and name == "command_status":
            return None
        if index is not self._history_tools and self._compact_may_have_written and self._prompt_id is not None:
            if unattributed:
                self._compact_tool_activity = "unattributed"
                self._activity_coverage_limited = True
            elif self._compact_tool_activity is None:
                self._compact_tool_activity = "observed"
        if unattributed:
            if command:
                self._activity_coverage_limited = True
            return None
        progress = prior if prior is not None else index.register(key, source)
        if progress is None:
            if index is self._history_tools:
                self._history_incomplete = True
                if self._resuming_root is not None and self._standard_children:
                    self._resume_detail_gaps.add(None)
                return None
            if not self._answer_sealed and self._resuming_root is None and io.admission_closed_at is None:
                self._activity_coverage_limited = True
            if self._resuming_root is not None:
                if child is None:
                    self._resume_detail_gaps.add(None)
                elif child.work is not None:
                    self._resume_detail_gaps.add(child.work.card_id)
            elif child is None:
                return self._root_tool_overflow(
                    io, "Antigravity tool identities exceeded the bounded handoff capacity",
                    index.rejection_context(sum(len(evidence_bytes(value)) for value in key), identity=True),
                    position=io.stdout_frame_position,
                )
            else:
                child.record_detail_loss()
            return None
        if prior is None:
            progress.child = child
        if start and prior is not None:
            # A later update to a reused ID cannot identify its invocation.
            progress.reused = True
            progressed = False
        else:
            inputs = object_fields(update.get("rawInput", update.get("args")))
            challenge = inputs.get(ACP_INPUT_FIELD, object_fields(inputs.get("Arguments")).get(ACP_INPUT_FIELD))
            if challenge is not None and io.recognizes_mcp_input_challenge(challenge):
                progress.has_mcp_input = True
            progressed = progress.advance(update, partial(scoped_file_paths, self._child, child, self._working_dir)) or prior is None
        if self._form_capable and prior is not None and (progress.reused or progress.status in _TOOL_TERMINAL):
            io.cancel_native_responses(source.session_id, method="elicitation/create", reason="native_resolved",
                                       form_target=("tool", key[1]))
        complete_snapshot = complete and update.get("status") == progress.status
        return _AcpToolFrame(key, index, source if start else progress.source, complete_snapshot, progress.reused, progressed)

    def _omit_history_detail(self) -> ParseOutput:
        self._history_detail_omitted = True
        notice = HarnessEvent(type="delivery_notice", observation_budget="coverage",
                              content="Some earlier Antigravity tool details exceeded the history limit.")
        return ParseOutput([notice], activity=False)

    def _mcp_tool_identity(self, fields: dict[str, Any]) -> tuple[str, str] | None:
        name = fields.get("name")
        if name != "call_mcp_tool":
            return self._tool_names.get(name) if isinstance(name, str) else None
        inputs = object_fields(fields.get("rawInput", fields.get("args")))
        server, tool = inputs.get("ServerName"), inputs.get("ToolName")
        if isinstance(server, str) and isinstance(tool, str):
            identity = self._tool_names.get(f"mcp_{server}_{tool}")
            if identity == (server, tool):
                return identity
        return None

    def _tool_update(self, io: DriverHost, update: dict[str, Any], child: AcpChild | None, frame: _AcpToolFrame, *,
                     position: NativeFramePosition) -> ParseOutput:
        start = update.get("sessionUpdate") == "tool_call"
        activity = frame.activity and self._current_progress(frame.source, child)
        if child is not None and not start:
            child = frame.index.progress_by_call[frame.key].child
            assert child is not None
        if child is not None and not child.accepts_details:
            gap = self._child_presentation_gap() if child.work is None else []
            return ParseOutput(gap, activity=activity)

        work = child.work if child else None
        namespace = work.card_id if work is not None else self._connection.generation
        identifier = f"{namespace}:{self._mask(frame.key[1])}"
        index = frame.index
        if index is self._history_tools and self._history_detail_omitted:
            return ParseOutput(activity=False)
        previous = index.calls.get(frame.key) if not start else None
        if previous is not None and (frame.reused or previous.complete
                                     and update.get("status") not in (None, previous.fields["status"])):
            return ParseOutput(activity=activity)
        record_source = frame.source
        snapshot = not start and previous is None
        progress = index.progress_by_call[frame.key]
        if snapshot and (progress.projected or frame.reused or not frame.complete_snapshot):
            return ParseOutput(activity=activity)
        wire = update
        raw_paths = acp_file_path_groups(update)
        # A native null is no new value. A first null is still an observable
        # empty output, and cannot clear prior command or receipt evidence.
        first_output_null = ("rawOutput" in update and update["rawOutput"] is None
                             and (previous is None or "rawOutput" not in previous.fields))
        patch_fields = {key: update[key] for key in (*_TOOL_PATCH_FIELDS, "args", "kind", "locations", "status", "title")
                        if key in update and (update[key] is not None or key == "rawOutput" and first_output_null)}
        # Inspect replacements before masking can collapse a key, conceal
        # a conflicting receipt or change which input the tool received.
        prior = previous.fields if previous else {}
        original = {**prior, **patch_fields}
        name = original.get("name")
        identity = self._mcp_tool_identity(original)
        normalized = f"mcp__{identity[0]}__{identity[1]}" if identity else None
        if normalized and self._mask(normalized) != normalized:
            identity = normalized = None
        native_kind = original.get("kind") in (*ACP_FILE_KINDS, *ACP_READ_ONLY_KINDS)
        mcp_call = name == "call_mcp_tool" or name is None and not native_kind and progress.has_mcp_input
        unresolved_name = name is None or name == "call_mcp_tool" and identity is None
        may_have_mcp_receipt = unresolved_name and (mcp_call or not native_kind)
        receipts = _observe_tool_receipts(
            patch_fields, previous, inspect=may_have_mcp_receipt or normalized in RECEIPT_TOOLS, mask=self._mask,
        )
        update, input_digest = redact_tool_update(
            patch_fields, prior, previous.input_digest if previous else None, self._redact,
        )
        call_id = previous.id if previous is not None else secrets.token_hex(16)
        observed = None
        fields = dict(prior)
        if previous is not None:
            observed = previous.unclassified or _AcpToolObservation(previous.fields, previous.display)
            if previous.unclassified is not None:
                fields.update(observed.fields)
        fields.update(update)
        shared_input = input_digest is not None and "args" in fields and "rawInput" in fields
        path_groups = acp_file_path_groups(update)
        observed_paths, conflicting_paths = _file_path_claims(path_groups)
        ambiguous_paths = raw_paths != path_groups or conflicting_paths
        if child is not None and observed_paths:
            ambiguous_paths |= scoped_file_paths(self._child, child, self._working_dir, observed_paths) is None
        if previous is not None:
            old_kind = previous.fields.get("kind")
            ambiguous_paths |= (
                previous.ambiguous_paths
                or bool(previous.observed_paths and observed_paths and previous.observed_paths != observed_paths)
                or (old_kind is not None and old_kind != fields.get("kind"))
            )
            observed_paths.update(previous.observed_paths)
        raw_input = object_fields(fields.get("rawInput", fields.get("args")))
        name = fields.get("name")
        tool_name = normalized or (name if isinstance(name, str) else ACP_UNNAMED_TOOL)
        if identity is not None and name == "call_mcp_tool":
            raw_input = object_fields(raw_input.get("Arguments"))
        raw_output = fields.get("rawOutput")
        command = is_acp_command_observation(tool_name, raw_output)
        if command and index is not self._history_tools:
            self._command_tools_observed = True
            self.retains_retirement_output = True
        # A native log envelope supports early display capture. Bare command
        # arguments also occur in connectors whose name is still unavailable.
        ordinary = fields.get("kind") in ("read", "search", "edit") and identity is None and not mcp_call
        command_output = command or _unnamed_command_log(fields, raw_input)
        budget = COMMAND_OUTPUT_BYTES if command_output else _PLAIN_TOOL_OUTPUT_BYTES if ordinary else None
        unclassified = None
        if name is None and command_output:
            # Keep the exact redacted observation in the existing charged
            # call index while the saved body is a provisional log preview.
            # A later name may identify an eager connector with the same shape.
            exact = _capture_tool_display(fields, update, observed, command=True, budget=None)
            exact_output = _AcpToolObservation({key: fields[key] for key in ("rawOutput", "content") if key in fields}, exact)
            display = _capture_tool_display(fields, {}, exact_output, command=True, budget=budget)
            if any(item["state"] == "head_tail" for item in display.capture.values()):
                unclassified = exact_output
            else:
                display = exact
        else:
            display = _capture_tool_display(fields, update, observed, command=command_output, budget=budget)
        events: list[HarnessEvent] = []
        metadata: dict[str, Any] = {
            **{key: fields[key] for key in ("kind", "locations", "status") if key in fields},
            "version": 1, "ambiguous_paths": ambiguous_paths, "observed_paths": sorted(observed_paths),
        }
        if diffs := acp_file_path_groups(fields)[1]:
            metadata["content"] = [{"type": "diff", "path": path} for path in diffs]
        if start:
            # The opening can supply a path before any locations or diffs arrive.
            # Compare here because the saved arguments have already been redacted.
            original_input = object_fields(original.get("rawInput", original.get("args")))
            if identity is not None and name == "call_mcp_tool":
                original_input = object_fields(original_input.get("Arguments"))
            inputs = {**raw_input, "_acp": metadata}
            if any(isinstance(raw_input.get(key), str) and raw_input[key] != original_input.get(key)
                   for key in ACP_PATH_ARGUMENTS):
                inputs["_octopus_lossy_path"] = True
            events.append(HarnessEvent(type="tool_use", tool_use_id=identifier, tool_name=tool_name,
                                       tool_input=inputs,
                                       tool_call_id=call_id, observation_source=record_source, observation_work=work))
        changes = _changes_to_tool_fields(fields, display, previous)
        if snapshot or (previous is not None and tool_name != previous.name):
            changes["name"] = tool_name
        patch = bool(changes)
        if patch:
            mode = "snapshot" if snapshot else "update"
            patch_input = {"_acp": metadata}
            if captured := {key: display.capture[key] for key in changes if key in display.capture}:
                patch_input["output_capture"] = captured
            shared_bytes = 0
            if start and index is self._root_tools and shared_input:
                # The opening shallow-copies the patch's raw input or its
                # Arguments. Only copied entries overlap, never the wrapper
                # or the metadata that replaces any provider _acp field.
                copied = raw_input if "_acp" not in raw_input else {k: v for k, v in raw_input.items() if k != "_acp"}
                shared_bytes = len(json.dumps(copied)) - 2
            events.append(HarnessEvent(type="tool_patch", tool_use_id=identifier, tool_name=tool_name,
                                       shared_input_bytes=shared_bytes,
                                       tool_call_id=call_id, observation_source=record_source, observation_work=work,
                                       tool_patch={"mode": mode, **changes}, tool_input=patch_input))
        status = fields.get("status")
        pending = previous.pending_settlement if previous is not None else None
        if status in _TOOL_TERMINAL and (previous is None or not previous.complete or pending is not None):
            receipt = (_tool_receipt(tool_name, receipts)
                       if index is not self._history_tools and identity is not None and status == "completed" else None)
            result_input = {"_acp": metadata, "acp_output": "raw_output" if "rawOutput" in fields else "content"}
            settlement = AcpToolSettlement(type="tool_result", tool_use_id=identifier, tool_name=tool_name,
                                           content="", is_error=status != "completed", receipt_candidate=receipt,
                                           tool_input=result_input, tool_call_id=call_id,
                                           observation_source=record_source, observation_work=work,
                                           frame_position=pending.frame_position if pending is not None else position)
            waits_for_name = unresolved_name and (
                pending is not None or mcp_call or any(item.saw_bounded_receipt for item in receipts.values())
            )
            if status == "completed" and waits_for_name:
                # A pending terminal observation waits for identity or cutoff.
                # Later body replacements affect verification, not that wait.
                pending = settlement
            else:
                pending = None
                events.append(settlement)
                receipts = {}
        if (previous is not None and (previous.complete or status not in _TOOL_TERMINAL)
                and fields.get("kind") in _TOOL_FILE_KINDS):
            new_paths = (observed_paths - previous.observed_paths
                         if previous.fields.get("kind") in _TOOL_FILE_KINDS else observed_paths)
            if new_paths and not patch:
                events.append(HarnessEvent(type="tool_progress", tool_use_id=identifier, tool_name=tool_name,
                    tool_call_id=call_id, observation_source=record_source, observation_work=work,
                    tool_input={"_acp": {"kind": fields["kind"], "observed_paths": sorted(new_paths),
                                         "ambiguous_paths": ambiguous_paths}}))
        # Charge both source keys but never expand the shared body twice.
        charged = {**fields, "args": None} if shared_input else fields
        size = (len(json.dumps(charged)) + len(input_digest or b"")
                + len(json.dumps(metadata["observed_paths"])) + len(json.dumps(display.capture))
                + 8 * (int(display.raw_budget is not None) + int(display.content_budget is not None))
                + 64 * (len(display.captured_blocks) + int(display.raw_text_digest is not None)) + 16 * len(display.echo_positions))
        if unclassified is not None:
            shortened = {key: value for key, value in unclassified.fields.items()
                         if display.capture.get(_TOOL_PATCH_FIELDS[key], {}).get("state") == "head_tail"}
            size += len(json.dumps(shortened)) + 16 * len(unclassified.display.echo_positions)
        if receipts:
            for evidence in receipts.values():
                size += 16 * (1 + len(evidence.blocked_tools)) + 1  # bounded receipt flag
                size += sum(len(candidate.model_dump_json()) for candidate in evidence.candidates.values())
        if pending is not None:
            size += event_payload_size(pending)
        invocation = is_acp_subagent_invocation(fields.get("name"))
        group = progress.source.input_group_id
        preview = previous.preview if previous else None
        last_invocation = previous.last_invocation if previous else None
        if child is None and group is not None:
            if "args" in update or "rawInput" in update:
                preview = (preview or AcpInvocationPreview()).updated(wire, update)
            if preview is not None:
                size += preview.size
            if invocation or last_invocation is not None:
                size += 32
        current = _AcpToolCall(call_id, tool_name, fields, observed_paths, ambiguous_paths, display, size,
                               unclassified, receipts, pending, input_digest=input_digest, preview=preview,
                               last_invocation=last_invocation)
        reserve = None
        if index is self._history_tools:
            # Before replacing a snapshot or splitting live text, reserve
            # every normalized event, including the result held until close.
            for event in events:
                if event.frame_position is None:
                    event.frame_position = position
            batch = events if pending is None else [*events, pending]
            reserve = partial(io.reserve_history_details, batch,
                              replaces=previous.pending_settlement if previous is not None else None)
        retained = index.remember(frame.key, current, reserve=reserve)
        if not retained:
            if index is self._history_tools:
                # Keep previously accepted snapshots and their settlements.
                # Losing optional history cannot seal the current stream.
                return self._omit_history_detail()
            if child is not None:
                child.record_detail_loss()
                return ParseOutput(activity=activity)
            if previous is not None or not current.complete or unclassified is not None or pending is not None:
                return self._root_tool_overflow(
                    io, "Antigravity tool observations exceeded the bounded handoff capacity",
                    index.rejection_context(current.size),
                    position=position,
                )
        if (child is None and invocation and not progress.subagent_invocation and not frame.reused
                and io.admission_closed_at is None and self._current_progress(progress.source, child)):
            progress.subagent_invocation = True
            self._subagent_invocations += 1
        dispatch_events: list[HarnessEvent] = []
        if retained and child is None and group is not None:
            cards = self._dispatch_cards(frame.key, fields) if invocation else []
            if invocation:
                events.extend(_invocation_changes(io, current, identifier, frame.key[0], cards))
            if self._dispatch_evidence:
                dispatch_events = self._dispatch_changes(frame.key, call_id, cards, group)
        progress.projected = True
        output = self._ordered_output(io, events, position=position, child=child, activity=activity)
        output.events.extend(dispatch_events)
        return output

    def _save_opening_proof(self, io: DriverHost, reason: str) -> None:
        if self._proof is not None:
            return
        assert self._input is not None
        proof = self._input.model_copy(update={
            "state": "accepted", "acceptance_source": "prompt_response", "stop_reason": reason,
        })
        self._proof = self._save_input_proof(io, proof, after=self._opening_observation)

    def _corroborate_opening_response(self, io: DriverHost) -> None:
        reason = self._main_stop_reason
        stop = acp_prompt_stop(reason)
        if reason is not None and stop is not None and (
            self._opening_observed_before_overlap or (not self._possibly_joined_steers and stop.accepts_uncontested_input)
        ):
            self._save_opening_proof(io, reason)

    def _save_input_proof(self, io: DriverHost, proof: AcpNativeInputEvidence, *,
                          after: asyncio.Task[None] | None = None) -> asyncio.Task[None]:
        async def save() -> None:
            try:
                if after is not None:
                    await asyncio.shield(after)
                await self._record_input(proof)
                if proof.stop_reason == "end_turn":
                    if proof.kind == "start":
                        self._opening_response_recorded = True
                    elif proof.kind == "compact" and proof.state == "accepted":
                        self._compact_return_committed = True
            except Exception as error:
                io.fail_stream("native_input_recording_failed", error)

        task = asyncio.create_task(save(), name="antigravity-input-proof")
        self._input_proofs.add(task)
        task.add_done_callback(self._input_proofs.discard)
        return task

    async def _validate_installed_opening(
        self, io: DriverHost, replay: _OpeningReplay, terminal: HarnessEvent,
    ) -> None:
        params = {"sessionId": replay.session_id}
        events = [terminal]
        group = self._group_replay
        required = io.needs_input_history_proof
        try:
            scope = self._business_scope
            assert scope is not None

            def close_written() -> None:
                replay.phase = "closing"
                io.cancel_native_responses(replay.session_id)
                for child in self._children.nodes.values() if self._standard_children else ():
                    if child.announced:
                        io.cancel_native_responses(child.session_id)

            def close_confirmed(_result: dict[str, Any]) -> None:
                replay.phase = "closed"

            def load_started() -> None:
                if self._standard_children:
                    self._children.reset_binding()
                replay.phase = "loading"
                self.charge_stdout_frame = AcpHistoryBudget(deadline).charge

            def load_failed() -> None:
                self.charge_stdout_frame = None
                if self._standard_children:
                    self._children.reset_binding()
                replay.phase = "closed"

            def load_finished(result: dict[str, Any]) -> None:
                self.charge_stdout_frame = None
                if group is not None:
                    self._verified_members = {input_id: group.members[input_id] for input_id in group.finish(result)}
                    replay.uncontested_refusals = group.uncontested_refusals
                replay.finish(result, grouped_opening=group.opening_matched if group and group.opening_id else None)

            deadline = asyncio.get_running_loop().time() + HISTORY_LOAD_TIMEOUT
            self.history_deadline = deadline
            async with asyncio.timeout_at(deadline):
                await self._close_session(params, partial(io.write_active_control, scope, on_write=close_written),
                                          on_result=close_confirmed)
                await self._request_in_directory(io, "session/load", lambda cwd: {**params, "mcpServers": [], "cwd": cwd},
                                                 on_write=load_started, on_result=load_finished, on_error=load_failed)
                # Installation and RPC acceptance are distinct facts. The exact
                # replay can corroborate which opening was accepted during overlap.
                io.require_live_input_history_commit()
                if group is not None and self._input_proofs:
                    await asyncio.wait(tuple(self._input_proofs))
                if required:
                    if self._opening_observation is not None:
                        await asyncio.shield(self._opening_observation)
                    if self._proof is not None:
                        await asyncio.shield(self._proof)
            # The database rechecks this deadline at COMMIT. Do not cancel a
            # queued commit while its acknowledgement is still in flight.
            io.require_live_input_history_commit()
            if required:
                self._verified_history = replay.session_id
                await io.record_installed_input()
            else:
                await io.record_handoff_input_group(replay.session_id, self._verified_members)
        except asyncio.CancelledError:
            self._verified_history = None
            self._verified_members.clear()
            raise
        except Exception as error:
            self._verified_history = None
            self._verified_members.clear()
            if io.admission_closed_at is not None:
                return
            details = self._redact(error.details) if group is None and isinstance(error, AcpRpcError) else None
            diagnostic = HarnessEvent(
                type="error", content=self._mask(str(error)) if group is None else "Antigravity group history was not verified.",
                is_error=True, error_code=getattr(error, "error_code", None), error_details=details,
            )
            if required:
                if terminal.error_code != "native_turn_interrupted":
                    terminal = replace(
                        terminal, is_error=True,
                        error_code="replay_installation_unknown", content="Antigravity could not verify the installed opening.",
                    )
                events = [diagnostic, terminal]
        finally:
            self.charge_stdout_frame = self.abort_stdout_observation = None
            self._opening = ()
            replay.expected = ()
            self._group_replay = None

        def finish() -> ParseOutput:
            if not required:
                if self._pending_group_result is None:
                    return ParseOutput()
                self._pending_group_result = None
            stop = acp_prompt_stop(getattr(terminal, "native_stop_reason", None))
            self._status = ("failed" if terminal.is_error and terminal.error_code != "native_turn_interrupted"
                            else stop.status if stop is not None else "completed")
            return ParseOutput(events, end_of_stream=True)

        try:
            await io.deliver_driver_output(finish)
        except Exception as error:
            io.fail_stream("native_collection_incomplete", error)

    def _maybe_finalize(self, io: DriverHost, *, connected: bool = True) -> ParseOutput:
        if not self._prompt_group_finished():
            return ParseOutput()
        self._terminal_received = True
        response, self._tail_response = self._tail_response, None
        assert self._input is not None and response is not None
        frame = response.frame
        reason = object_fields(frame.get("result")).get("stopReason")
        stop = acp_prompt_stop(reason)
        succeeded = stop is not None and stop.can_produce_answer
        already_closed = io.admission_closed_at is not None
        if self._written_steers and connected and not already_closed:
            # The lease and the process still exist at the matched end of the
            # original group. Normal retirement closes both before storage.
            with io.steering_check("settlement"):
                self._verify_steer_binding(io)
            self._steer_interval_covered = not self._steer_invalidated
        complete = succeeded and not already_closed
        incomplete_child_work = complete and not connected and self._child_work_pending()
        answer_proved = (
            succeeded and (complete and self._output is not None or io.output_overflow_after_matched_terminal)
            and not self._compact_may_have_written
        )
        group_answer_start = None
        answer_group_proof = None
        group_responses_incomplete = bool(self._written_steers) and (
            self._main_stop_reason is None or self._group_response_incomplete
        )
        answer_group = self._opening_answer_group if answer_proved else None
        # The terminal can precede EOF. Only uncontested refusals can
        # provisionally move the tail while the reader still owns the RPCs.
        excluded = {reply.pending_exclusion[0].input_id for reply in self._steer_replies.values()
                    if reply.pending_exclusion is not None and not reply.conflict}
        if self._possibly_joined_steers > len(excluded):
            answer_group = None
            if (complete and self._output is not None and not self._compact_may_have_written
                    and not group_responses_incomplete and self._group_answer_stops_valid
                    and self._main_stop_reason == "end_turn" and response.answer_groups is not None):
                group_answer_start, answer_group = response.answer_groups
                assert response.steer_input_id is not None
                answer_group_proof = AcpAnswerGroup(version=1, tail_input_id=response.steer_input_id,
                                                    steer_writes=self._written_steers)
        collect_remaining = already_closed and connected and self.retains_retirement_output
        if collect_remaining:
            events = []
        elif connected and self.retains_retirement_output:
            events = self._seal_answer()
        else:
            events = self._finish_output(complete=complete, disconnected=not connected)
        if not connected:
            events.extend(self._finish_compactions(observation_complete=False))
        elif not already_closed:
            # Retained child or command output does not move the prompt
            # boundary. Later chunks can still disambiguate a sealed label.
            self._compactions.seal_prompt()
        source = None if self._compact_may_have_written else self._answer_source()
        if group_answer_start is not None and source is not None:
            source = source.model_copy(update={"connection_generation": self._connection.generation})
        if "error" in frame:
            error = AcpRpcError("session/prompt", frame["error"])
            self._status = "failed"
            events.append(AcpPromptResult(type="result", is_error=True, error_code=error.error_code, answer_source=source,
                                          content=self._mask(str(error)), error_details=self._redact(error.details),
                                          group_responses_incomplete=group_responses_incomplete,
                                          frame_position=response.position))
        else:
            assert isinstance(reason, str) and stop is not None
            self._terminal_stop_reason = reason
            if (response.steer_input_id is not None and self._main_stop_reason is not None
                    and not group_responses_incomplete):
                self._resume_steer_tail = AcpResumeSteerTail(
                    input_id=response.steer_input_id, rpc_id=frame["id"], write_order=response.write_order,
                    opening_stop_reason=self._main_stop_reason,
                )
            code: str | None
            if stop.status == "interrupted":
                self._status = stop.status
                code, content = "native_turn_interrupted", "Antigravity cancelled the prompt."
            elif incomplete_child_work:
                self._status = "failed"
                code = "native_collection_incomplete"
                content = "Antigravity disconnected before the foreground child work stopped."
            else:
                self._status = stop.status
                code, content = None, f"Antigravity prompt ended: {reason}"
            terminal = AcpPromptResult(type="result", session_id=self._session_id, is_error=self._status != "completed",
                                       error_code=code, content=None if self._status == "completed" else content,
                                       answer_source=source, answer_group=answer_group, native_stop_reason=reason,
                                       group_answer_start=group_answer_start, group_responses_incomplete=group_responses_incomplete,
                                       answer_group_proof=answer_group_proof,
                                       frame_position=response.position)
            if ((io.needs_input_history_proof or io.verifies_handoff_input_group and self._written_steers)
                    and not already_closed and not incomplete_child_work
                    and (reason != "cancelled" or self._written_steers and self._main_stop_reason == "end_turn")):
                capabilities = self._capabilities
                opening_reason = self._main_stop_reason
                if (opening_reason is None or opening_reason == "cancelled") and io.needs_input_history_proof:
                    self._status = "failed"
                    terminal = replace(terminal, is_error=True, error_code="replay_installation_unknown",
                                       content="Antigravity did not verify the opening independently of steering.")
                elif (opening_reason is not None and opening_reason != "cancelled" and connected
                      and capabilities is not None and capabilities.close and capabilities.load):
                    assert self._session_id is not None and self._opening
                    # The group is finished. Keep the run lease only for the original control work.
                    io.restrict_mcp_input()
                    # An interrupted tail is final even if the opening cannot
                    # be verified. The Owner checks installation independently.
                    if stop.status != "interrupted":
                        self._status = None
                    joined = bool(self._written_steers)
                    replay = self._replay = _OpeningReplay(self._session_id, self._opening, joined_inputs=joined)
                    self.abort_stdout_observation = self._connection.close
                    if joined:
                        self._group_replay = AcpHistoryReplay(
                            self._session_id, self._history_commitments, opening_id=self._input.input_id,
                            refused=frozenset(excluded),
                        )
                    if not io.needs_input_history_proof:
                        # The optional observation owns no part of the matched business result.
                        # EOF and validation consume it under the same driver output lock.
                        self._pending_group_result = terminal
                    self._replay_validation = asyncio.create_task(
                        self._validate_installed_opening(io, replay, terminal),
                        name="antigravity-opening-replay",
                    )
                    return ParseOutput(events)
                elif io.needs_input_history_proof and stop.status != "interrupted":
                    self._status = "failed"
                    terminal = replace(
                        terminal, is_error=True, error_code="replay_installation_unknown",
                        content=("Antigravity did not negotiate ACP close and load for opening verification." if connected
                                 else "Antigravity disconnected before verifying the installed opening."),
                    )
            events.append(terminal)
        io.close_admission()
        return ParseOutput(events, end_of_stream=not collect_remaining)

    def _observe_prompt_group(self, io: DriverHost) -> ParseOutput:
        # Stop already selected the product outcome. A matched native result
        # can still carry evidence for the interrupted execution's inputs.
        if self._prompt_group_finished():
            self._terminal_received = True
        if io.admission_closed_at is not None or (not io.has_completion_owner and self.completion_candidate):
            return self._maybe_finalize(io)
        return ParseOutput()

    def _save_pending_refusal(self, io: DriverHost, steer: _SteerPrompt) -> None:
        # Retirement may cut off the waiter, but the matched RPC is already known.
        proof = steer.evidence.model_copy(update={"response_error_code": METHOD_NOT_FOUND})
        steer.pending_error_proof = self._save_input_proof(io, proof)

    def _finish_steer_refusals(self, io: DriverHost, *, complete: bool) -> None:
        # A frozen prefix can omit a frame already queued on the output lock.
        # A private replay can also refute the RPC without another response.
        for reply in self._steer_replies.values():
            if reply.pending_exclusion is None:
                continue
            proof, saved = reply.pending_exclusion
            reply.pending_exclusion = None
            if reply.conflict:
                continue
            if not complete or self._forced_before_close or self._replay is not None and (
                self._replay.phase != "verified" or proof.input_id not in self._replay.uncontested_refusals
            ):
                self._group_response_incomplete = True
                io.note_protocol_issue("unconfirmed_steer_refusal", "", context={"write_order": reply.write_order})
                continue
            self._save_input_proof(io, proof.model_copy(update={"state": "rejected"}), after=saved)
            self._possibly_joined_steers -= 1
            if not self._possibly_joined_steers:
                self._corroborate_opening_response(io)

    def _record_steer_response(self, io: DriverHost, correlation: tuple[str, str], steer: _SteerPrompt) -> None:
        assert steer.response is not None and steer.evidence.write_order is not None
        del self._steers[correlation]
        io.steering_changed()
        response = steer.response
        frame = response.frame
        reason = object_fields(frame.get("result")).get("stopReason")
        error_code = object_fields(frame.get("error")).get("code")
        input_id = steer.evidence.input_id
        observed = io.mcp_input_observed(input_id)
        reply = self._steer_replies[correlation]
        accepted = observed and isinstance(reason, str)
        proof = steer.evidence.model_copy(update={
            "state": "accepted" if accepted else "unknown",
            "acceptance_source": "prompt_response" if accepted else None,
            "stop_reason": reason, "response_error_code": error_code,
        })
        saved = steer.pending_error_proof or self._save_input_proof(io, proof)
        if reply.can_exclude and io.try_reject_mcp_input(input_id):
            reply.pending_exclusion = (proof, saved)
            return
        if not observed and isinstance(reason, str):
            corroborated = proof.model_copy(update={"state": "accepted", "acceptance_source": "prompt_response"})

            def corroborate() -> None:
                if not reply.conflict:
                    self._save_input_proof(io, corroborated, after=saved)

            io.when_mcp_input_observed(input_id, corroborate)
        self._group_response_incomplete |= acp_prompt_stop(reason) is None
        self._group_answer_stops_valid &= reason == "end_turn"
        if self._tail_response is None or self._tail_response.write_order < steer.evidence.write_order:
            self._tail_response = response

    async def _resolve_steer_authorization(self, io: DriverHost, correlation: tuple[str, str],
                                           steer: _SteerPrompt, pending: asyncio.Future[None]) -> None:
        waiting: asyncio.Future[None] | None = pending

        def resolve() -> ParseOutput:
            nonlocal waiting
            waiting = None
            if self._steer_responses_sealed or self._steers.get(correlation) is not steer:
                return ParseOutput()
            # Only exclusion depends on the absence of a new authorization
            # started while the response was waiting for the output lock.
            if self._steer_replies[correlation].can_exclude:
                waiting = io.pending_mcp_input_authorization(steer.evidence.input_id, for_rejection=True)
                if waiting is not None:
                    return ParseOutput()
            self._record_steer_response(io, correlation, steer)
            return self._observe_prompt_group(io)

        try:
            while waiting is not None:
                await asyncio.shield(waiting)
                await io.deliver_driver_output(resolve)
        except Exception as error:
            io.fail_stream("native_collection_incomplete", error)
        io.recheck_completion_candidate()

    def encode_form_reply(self, request: NativeRequest, result: dict[str, Any]) -> NativeReply:
        return NativeReply(result["action"], encode_frame(id=request.request_id, result=result))

    def _reply_evidence(self, request: NativeRequest, method: str, origin: str | None,
                        choice: str, *, reason: str | None = None,
                        question_id: str | None = None) -> NativeReplyEvidence:
        identifier = request.request_id
        return NativeReplyEvidence(
            connection_generation=self._connection.generation,
            session_id=self._mask(origin) if origin else None,
            rpc_id=self._mask(identifier) if isinstance(identifier, str) else identifier,
            rpc_key=hmac.digest(self._reply_identity_key, json.dumps(identifier).encode(), "sha256").hex(),
            method=method, local_choice=choice, question_id=question_id, reason=reason,
        )

    def _form_source(self, origin: str, tool: object) -> AcpFormSource | None:
        child = self._child(origin) if origin != self._session_id else None
        if child is not None and not child.foreground_pending:
            return None
        if tool is not None:
            if not isinstance(tool, str) or not tool:
                return None
            index = self._children.tools if child is not None else self._root_tools
            progress = index.progress_by_call.get((origin, tool))
            if progress is None or progress.reused or progress.status in _TOOL_TERMINAL:
                return None
            if child is not None and progress.source.child_work_segment != child.work_segment:
                return None
            if child is None:
                prefix, separator, _ = tool.partition(":")
                if separator:
                    try:
                        uuid.UUID(prefix)
                    except ValueError:
                        pass
                    else:
                        # AGY can put child calls on the root route. A prefix
                        # alone cannot establish the originating work.
                        return None
        return AcpFormSource(scope="child" if child is not None else "root", session_id=self._mask(origin),
                             tool_call_id=self._mask(tool) if isinstance(tool, str) else None,
                             label=self._mask(child.title) if child is not None else "Antigravity")

    def _register_form(self, io: DriverHost, request: NativeRequest, origin: str,
                       params: dict[str, Any], cancelled: NativeReply) -> str | None:
        if (io.admission_closed_at is not None or self._replay is not None or self._input is None
                or not io.input_may_have_run or self._status is not None or self._resuming_root is not None):
            return "attempt_ended"
        source: AcpFormSource | None
        target: tuple[Literal["request", "tool"], str | int] | None = None
        if "requestId" in params:
            rpc = params["requestId"]
            if ("sessionId" in params or "toolCallId" in params or self._prompt_id is None
                    or rpc != self._prompt_id or origin != self._session_id):
                return "unsupported_scope"
            source = AcpFormSource(scope="request", request_id=self._mask(self._prompt_id), label="Antigravity")
            target = ("request", self._prompt_id)
        else:
            if origin == self._session_id and self.completion_candidate:
                return "native_resolved"
            tool = params.get("toolCallId")
            source = self._form_source(origin, tool)
            if isinstance(tool, str):
                target = ("tool", tool)
        if source is None:
            return "unsupported_scope"
        schema, message = params.get("requestedSchema"), params.get("message")
        if not isinstance(schema, dict) or not isinstance(message, str) or not message.strip():
            return "unsupported_schema"
        try:
            validate_form_request(message, schema)
            if self._redact(schema) != schema or self._mask(message) != message:
                return "sensitive_input"
        except SensitiveAcpForm:
            return "sensitive_input"
        except (RecursionError, TypeError, ValueError, OverflowError):
            return "unsupported_schema"
        ref = AcpFormQuestionRef(uuid.uuid4().hex, self._connection.generation, request.request_id,
                                 self._input.input_id, self._input.attempt_id)
        form = AcpFormInfo(message=message, requested_schema=schema, source=source)
        evidence = self._reply_evidence(request, "elicitation/create", origin, "cancel", question_id=ref.question_id)
        if io.defer_native_disposition(request, cancelled, evidence, form_target=target):
            io.offer_question(HarnessEvent(type="question_request", tool_use_id=ref.question_id,
                tool_input={"questions": [], "form": form.model_dump(mode="json"), "native_question": {
                    "version": 1, "kind": "acp_form", "question_id": ref.question_id,
                    "connection_generation": ref.connection_generation, "server_request_id": evidence.rpc_id,
                    "rpc_key": evidence.rpc_key,
                }}, native_question=ref))
        return None

    def _reply_to_server_request(self, io: DriverHost, request: NativeRequest,
                                 method: str, origin: str, params: dict[str, Any], *, exact_schema: bool = True) -> None:
        identifier = request.request_id
        reason = None
        if method == "session/request_permission":
            cancelled = NativeReply("cancelled", encode_frame(id=identifier, result={"outcome": {"outcome": "cancelled"}}))
            active, choice = cancelled, "cancelled"
        else:
            cancelled = self.encode_form_reply(request, {"action": "cancel"})
            choice = "unsupported"
            mode = params.get("mode")
            if self._form_capable and mode == "form":
                reason = self._register_form(io, request, origin, params, cancelled) if exact_schema else "unsupported_schema"
                if reason is None:
                    return
                active = cancelled
            else:
                active = NativeReply("error", encode_frame(id=identifier, error={
                    "code": -32601 if mode is None and not self._form_capable else -32602,
                    "message": "Unsupported ACP elicitation mode",
                }))
        io.queue_native_disposition(request, active, cancelled,
                                     self._reply_evidence(request, method, origin, choice, reason=reason))

    def recover_json_number_overflow(self, obj: dict[str, Any]) -> dict[str, Any] | None:
        params = object_fields(obj.get("params"))
        if (obj.get("method") != "elicitation/create" or "id" not in obj or params.get("mode") != "form"
                or not isinstance(params.get("requestedSchema"), dict)):
            return None
        # Keep the RPC identity. The original schema is unrepresentable and will be cancelled.
        return {**obj, "params": {**params, "requestedSchema": None}}

    def receive_frame_batches(self, io: DriverHost, obj: dict[str, Any], *, raw: str) -> Iterator[ParseOutput]:
        params = object_fields(obj.get("params"))
        update = object_fields(params.get("update"))
        text = _output_text(update) if obj.get("method") == "session/update" else None
        if (not text or self._session_id is None or params.get("sessionId") != self._session_id or self._output is None
                or self._resuming_root is not None or self._replay is not None
                or max(len(text), len(self._session_id)) <= _ROOT_TEXT_CHARS
                or (source := self._root_observation_source(io)) is None):
            yield self.receive_frame(io, obj, raw=raw)
            return
        kind = update["sessionUpdate"]
        template = _chunk_event(kind, "", self._answer_text_source(kind, source))
        if kind == "agent_thought_chunk":
            template = _thinking_block(template)
        else:
            group = self._answer_group if not self._answer_sealed and source.input_group_id is not None else None
            template = replace(template, type="text", answer_group=group)
        available = _content_capacity(event_payload_size(template), target=_ROOT_TEXT_BLOCK_BYTES)
        # Release the normalizer between bounded slices of one JSON line. A
        # large identity can make even a short body produce many small frames.
        chars = max(1, min(_ROOT_WIRE_BATCH_CHARS, 4 * (available // _MAX_ESCAPED_CHAR_BYTES)))
        if len(text) <= chars:
            yield self.receive_frame(io, obj, raw=raw)
            return
        for index in range(0, len(text), chars):
            piece = {**update, "content": {**update["content"], "text": text[index:index + chars]}}
            yield self.receive_frame(io, {**obj, "params": {**params, "update": piece}}, raw=raw)
            if self._output is None or self._output.redactor is None:
                return

    def receive_frame(self, io: DriverHost, obj: dict[str, Any], *, raw: str | None = None) -> ParseOutput:
        try:
            require_envelope(obj)
        except AcpProtocolError:
            if "method" not in obj and isinstance(rpc := obj.get("id"), str):
                damaged = self._steer_replies.get((self._connection.generation, rpc))
                if damaged is not None:
                    damaged.conflict = True
                    self._group_response_incomplete = True
                    io.note_protocol_issue("conflicting_steer_response", raw or "", context={"write_order": damaged.write_order})
            raise
        if self._group_replay is not None and self._replay is not None and self._replay.phase == "loading":
            self._group_replay.observe(obj)
        method = obj.get("method")
        if method is None:
            correlation = (self._connection.generation, obj["id"])
            steer = self._steers.get(correlation)
            main = obj["id"] == self._prompt_id
            # The pending RPC is released on its first reply. The original
            # input still identifies late replies through close and reader EOF.
            opening = self._input
            if (self._prompt_usage is not None and opening is not None
                    and correlation == (opening.connection_generation, opening.rpc_id)):
                self._prompt_usage.observe(obj, main=main)
            order = 0 if main else steer.evidence.write_order if steer is not None and steer.may_have_written else None
            if previous := self._steer_replies.get(correlation):
                if previous.digest == _text_digest(json.dumps(obj, sort_keys=True)):
                    return ParseOutput(diagnostics=[(logging.DEBUG, "Ignored a duplicate ACP response")])
                previous.conflict = True
                self._group_response_incomplete = True
                context = {"write_order": previous.write_order}
                issue = "conflicting_steer_response"
                if object_fields(obj.get("error")).get("code") == METHOD_NOT_FOUND:
                    io.record_steering_failure("capability_missing")
                    self._close_steering()
                    # The issue count survives even when all location samples are occupied.
                    issue = "conflicting_steer_method_not_found"
                    context["response_error_code"] = METHOD_NOT_FOUND
                    if steer is not None and steer.pending_error_proof is None:
                        steer.response = _PromptResponse(
                            previous.write_order, obj, io.stdout_frame_position, steer.evidence.input_id,
                        )
                        self._save_pending_refusal(io, steer)
                # A committed stop reason cannot be replaced by a second RPC
                # outcome. Record the conflict on the original group instead.
                io.note_protocol_issue(issue, raw or "", context=context)
                if steer is not None and steer.pending_error_proof is not None:
                    # Neither a pending denial nor a success can resolve a
                    # contradictory RPC. Release even an ordinary reply waiter.
                    if steer.authorization_waiter is not None:
                        steer.authorization_waiter.cancel()
                    self._record_steer_response(io, correlation, steer)
                    return self._observe_prompt_group(io)
                return ParseOutput()
            if order is not None:
                reason = prompt_stop_reason(object_fields(obj["result"]).get("stopReason")) if "result" in obj else None
                error_code = object_fields(obj.get("error")).get("code")
                answer_groups = None
                if not main and reason == "end_turn":
                    if self._steer_segment_observed:
                        answer_groups = (self._answer_segment_start, self._answer_group)
                    # The original group may still wait for earlier replies.
                    # Give later text its own segment beyond this RPC's cutoff.
                    self._answer_group += 1
                    self._answer_group_observed = False
                response = _PromptResponse(order, obj, io.stdout_frame_position,
                                           steer.evidence.input_id if not main and steer is not None else None,
                                           answer_groups)
                if main:
                    self._prompt_id = None
                    if self._form_capable and self._session_id is not None:
                        io.cancel_native_responses(self._session_id, method="elicitation/create", reason="native_resolved",
                                                   form_target=("request", obj["id"]))
                    if self._answer_group == 0 or self._answer_group_observed:
                        self._opening_answer_group = self._answer_group
                    # Later session-only text remains visible and stays out
                    # of the answer matched to this RPC.
                    self._answer_group += 1
                    self._answer_group_observed = False
                    if isinstance(reason, str):
                        self._main_stop_reason = reason
                        self._corroborate_opening_response(io)
                    if self._proof is None:
                        assert self._input is not None
                        observation = self._input.model_copy(update={"stop_reason": reason, "response_error_code": error_code})
                        self._opening_observation = self._save_input_proof(io, observation)
                    if self._tail_response is None:
                        self._tail_response = response
                else:
                    assert steer is not None
                    steer.response = response
                    # Only written RPCs enter this index, bounded by the per-run input limit.
                    self._steer_replies[correlation] = _SteerReply(
                        order, _text_digest(json.dumps(obj, sort_keys=True)),
                        error_code == METHOD_NOT_FOUND and io.protocol_stream_intact,
                    )
                    if error_code == METHOD_NOT_FOUND:
                        io.record_steering_failure("capability_missing")
                        self._close_steering()
                    pending = io.pending_mcp_input_authorization(
                        steer.evidence.input_id, for_rejection=error_code == METHOD_NOT_FOUND,
                    )
                    if pending is None:
                        self._record_steer_response(io, correlation, steer)
                    else:
                        if error_code == METHOD_NOT_FOUND:
                            self._save_pending_refusal(io, steer)
                        task = asyncio.create_task(self._resolve_steer_authorization(io, correlation, steer, pending),
                                                   name="antigravity-steer-authorization")
                        steer.authorization_waiter = task
                        self._pending_response_tasks.add(task)
                        task.add_done_callback(self._pending_response_tasks.discard)
                output = self._observe_prompt_group(io)
                output.activity = True
                self._activity_scope = "root"
                return output
            resuming = self._resuming_root is not None
            replay = self._replay
            closing = replay is not None and replay.phase == "closing"
            close_was_confirmed = self._retirement_close_confirmed
            if not self._connection.resolve(obj):
                return ParseOutput(diagnostics=[(logging.DEBUG, "Ignored an unmatched ACP response")])
            if resuming and self._resumed:
                return self._promote_resume_updates(io)
            if closing and replay is not None and replay.phase == "closed":
                # Load rebinds the same native IDs. Drain the original streams
                # before publishing any of their closing observations.
                complete = self._terminal_stop_reason == "end_turn" and io.admission_closed_at is None
                events = self._finish_output(complete=complete, answer_complete=complete)
                events.extend(self._finish_compactions(observation_complete=complete))
                events.extend(self.retirement_events("native_session_closed"))
                return ParseOutput(events, activity=False)
            if not close_was_confirmed and self._retirement_close_confirmed:
                # No more session updates can enter. Summary tails still need
                # the reader's clean EOF before a sealed label can be released.
                # A matched response cannot repair a gap already seen by
                # the reader. Use the same collection evidence as at EOF.
                complete = self._answer_sealed and self._status == "completed" and io.collection_error is None
                return ParseOutput(self._finish_output(complete=complete, answer_complete=complete), activity=False)
        elif "id" in obj:
            connection = io.connection
            params = object_fields(obj.get("params"))
            session = params.get("sessionId")
            origin = session if isinstance(session, str) else None
            if method == "elicitation/create" and "sessionId" not in params and "requestId" in params:
                origin = self._session_id
            params_digest = None
            exact_schema = True
            if method == "elicitation/create":
                identity = json.dumps(obj.get("params"), ensure_ascii=True, sort_keys=True).encode("ascii")
                if raw is not None and self._form_capable and params.get("mode") == "form":
                    exact_schema = form_schema_numbers_are_lossless(raw)
                    if not exact_schema:
                        # A rejected raw schema must never deduplicate a different, representable schema.
                        identity = b"\x00" + evidence_bytes(raw)
                params_digest = hmac.digest(self._reply_identity_key, identity, "sha256").hex()
            request = io.register_native_request(connection, obj["id"], origin=origin, fingerprint=method,
                                                 params_digest=params_digest) if connection is not None else None
            if method in {"session/request_permission", "elicitation/create"}:
                if request is not None:
                    target = origin is not None and (origin in {self._session_id, self._resuming_root}
                                                     or self._child(origin) is not None)
                    if target and origin is not None:
                        if (method == "session/request_permission" and self._compact_may_have_written
                                and self._prompt_id is not None and self._compact_tool_activity is None):
                            self._compact_tool_activity = "observed"
                        if self._replay is not None and self._replay.phase in {"closing", "closed"}:
                            io.cancel_native_responses(origin)
                        self._reply_to_server_request(io, request, method, origin, params, exact_schema=exact_schema)
                    elif method == "elicitation/create":
                        io.queue_native_disposition(request, NativeReply("error", encode_frame(
                            id=obj["id"], error={"code": -32602, "message": "Unknown ACP session"},
                        )), self.encode_form_reply(request, {"action": "cancel"}),
                            self._reply_evidence(request, method, origin, "unsupported", reason="unsupported_scope"))
                    else:
                        io.queue_native_reply(request, encode_frame(
                            id=obj["id"], error={"code": -32602, "message": "Unknown ACP session"},
                        ), terminal=True)
            else:
                if self.abort_stdout_observation is not None:
                    raise AcpProtocolError("Unsupported ACP request during history verification")
                if request is not None:
                    io.queue_native_reply(request,
                        encode_frame(id=obj["id"], error={"code": -32601, "message": "Method not found"}), terminal=True)
                io.fail_stream("native_protocol_failed", "Antigravity sent an unsupported ACP request")
        elif method == "session/update":
            return self._receive_update(io, object_fields(obj.get("params")))
        elif method == "$/cancel_request" and (connection := io.connection) is not None:
            request_id = object_fields(obj.get("params")).get("requestId")
            if isinstance(request_id, (str, int)) and not isinstance(request_id, bool):
                io.cancel_native_response(connection, request_id, method="elicitation/create")
        return ParseOutput()

    def begin_retirement(self) -> None:
        if self._replay_validation is not None and self._verified_history is None:
            self._replay_validation.cancel()

    def _input_close_confirmed(self) -> bool:
        if self._retirement_close_confirmed:
            return True
        replay = self._replay
        if replay is None:
            return False
        # A private load starts only after the original close ACK. Its
        # failure cannot undo that ACK for a single prompt. A joined group
        # still needs replay verification to rule out a disputed refusal.
        if replay.joined_inputs:
            return replay.phase == "verified"
        return replay.phase in ("closed", "loading", "verified")

    def retirement_escalated(self) -> None:
        # A signal handler can exit with code zero or reply after escalation.
        # Keep only a close already witnessed on the original connection.
        if not self._input_close_confirmed():
            self._forced_before_close = True

    async def interrupt(self, io: DriverHost) -> None:
        connection = io.connection
        if self._session_id is None or connection is None:
            return
        params = {"sessionId": self._session_id}
        write = partial(io.write_retirement_control, connection)
        if self._replay_validation is None and io.input_may_have_run and self._status is None:
            with suppress(OSError, RuntimeError):
                await write(encode_frame(method="session/cancel", params=params))
        if self._capabilities is not None and self._capabilities.close:
            def closed(_result: dict[str, Any]) -> None:
                self._retirement_close_confirmed = True

            await self._close_session(params, write, on_result=closed)

    def _close_connection(self) -> None:
        self._connection.close()
        self._prompt_id = None
        self._tail_response = None
        self._steers.clear()

    def flush_retirement_output(self) -> list[HarnessEvent]:
        # The reader may still enter EOF cleanup after the collection cutoff.
        self._seal_steer_responses()
        # Every matched refusal already has an ordered unknown/error write.
        if self._steer_host is not None:
            self._finish_steer_refusals(self._steer_host, complete=False)
        return [*self._finish_output(complete=False), *self._finish_compactions(observation_complete=False)]

    def retirement_events(self, reason: str, *, reconcile: bool = False) -> list[HarnessEvent]:
        root = self._session_id
        if root is None:
            return []
        source = self._answer_source()
        events = []
        for child in self._children.works.values() if self._standard_children else ():
            if child.presented:
                events.append(child.observe(root, source.input_group_id if source is not None else None, close_reason=reason))
                child.presented = False
        if self._command_tools_observed:
            events.append(HarnessEvent(type="command_observations_closed", content=reason))
            self._command_tools_observed = False
        return events

    def connection_eof(self, io: DriverHost, *, clean: bool) -> ParseOutput:
        output = self._finish_connection(io, clean=clean)
        # Later resource cleanup can fail and add protocol diagnostics.
        # Seal the observation only after the original parser finished.
        if self._prompt_usage is not None:
            self._prompt_usage.stream_complete = clean and io.protocol_stream_intact
        return output

    def _finish_connection(self, io: DriverHost, *, clean: bool) -> ParseOutput:
        self._stdout_eof_clean = clean
        io.restrict_mcp_input()
        if not self._steer_responses_sealed:
            for correlation, steer in list(self._steers.items()):
                if steer.response is not None:
                    self._record_steer_response(io, correlation, steer)
        # A frame boundary alone cannot distinguish an orderly exit from a
        # crash. Without a protocol close, wait for the original process result.
        if not clean or self._retirement_close_confirmed or self._replay is not None:
            self._finish_steer_refusals(io, complete=clean)
        tail = self._tail_response
        keep_matched = (
            clean and io.admission_closed_at is None
            or io.output_overflow_after_matched_terminal
        )
        missing_response = self._prompt_id is not None or any(
            prompt.may_have_written for prompt in self._steers.values()
        )
        if (keep_matched and tail is not None
                and not any(prompt.may_have_written and (prompt.evidence.write_order or 0) > tail.write_order
                            for prompt in self._steers.values())):
            # EOF preserves a matched tail and leaves the other inputs without new proof.
            self._group_response_incomplete |= missing_response
            self._connection.close()
            self._prompt_id = None
            self._steers.clear()
            return self._maybe_finalize(io, connected=False)
        if not self._terminal_received and self._written_steers and missing_response:
            io.note_protocol_issue("native_input_group_incomplete", "Antigravity disconnected with an unsettled input group")
        self._close_connection()
        io.close_admission()
        pending, self._pending_group_result = self._pending_group_result, None
        if keep_matched and pending is not None:
            stop = acp_prompt_stop(pending.native_stop_reason)
            assert stop is not None
            self._status = stop.status
        answer_complete = clean and self._answer_sealed and self._status == "completed"
        events = self._finish_output(complete=answer_complete and self._retirement_close_confirmed,
                                     answer_complete=answer_complete)
        # A frame boundary proves the reader drained, not that a peer
        # advertising session/close finished its compaction observations.
        close_required = self._capabilities is not None and self._capabilities.close
        events.extend(self._finish_compactions(
            observation_complete=clean and (not close_required or self._retirement_close_confirmed),
        ))
        if keep_matched and pending is not None:
            events.append(pending)
            return ParseOutput(events, end_of_stream=True)
        return ParseOutput(events, activity=False)

    def _seal_steer_responses(self) -> tuple[asyncio.Task[None], ...]:
        self._steer_responses_sealed = True
        pending = tuple(self._pending_response_tasks)
        for task in pending:
            if not task.cancelling():
                task.cancel()
        return pending

    async def _finish_pending_responses(self) -> None:
        pending = self._seal_steer_responses()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _record_prompt_usage(self) -> None:
        # Consume once even on failed retirement. A failed private load can
        # call finish_observations before the original reader reaches EOF.
        usage, self._prompt_usage = self._prompt_usage, None
        prompt, io = self._input, self._steer_host
        if usage is None or prompt is None or io is None or self._written_steers:
            return
        # Without close capability only an unforced clean exit can seal observations.
        closed = self._input_close_confirmed()
        if self._capabilities is not None and not self._capabilities.close:
            closed = io.process_exit_code == 0
        if usage.issue != "invalid_usage" and (
            not usage.stream_complete or not closed or self._forced_before_close
            or not self._terminal_received or self._group_response_incomplete
            or self._child_work_pending()
        ):
            usage.issue = "incomplete_prompt"
        sample = usage.sample
        if usage.issue is not None or sample is None:
            sample = Measurement(unit="gap", source_identity=usage.source_identity,
                                 scope=usage.issue or "incomplete_prompt")
        event = HarnessEvent(type="model_measurement", raw={"completed_at": usage.completed_at or time.time()},
                             measurement=sample)
        io.record_measurement(event, request_id=prompt.input_id, attempt_id=prompt.attempt_id)

    async def close_observations(self, *, retired: bool) -> None:
        await self._finish_pending_responses()
        self._record_prompt_usage()
        if not retired and self._input_proofs:
            await asyncio.wait(tuple(self._input_proofs))

    async def finish_observations(self) -> None:
        await self._finish_pending_responses()
        if self._steer_host is not None and self._stdout_eof_clean:
            self._finish_steer_refusals(self._steer_host, complete=self._steer_host.process_exit_code == 0)
        validation = self._replay_validation
        if validation is not None:
            try:
                await asyncio.shield(validation)
            except asyncio.CancelledError:
                if not validation.cancelled():
                    raise
        if self._input_proofs:
            await asyncio.wait(tuple(self._input_proofs))
