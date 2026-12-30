"""Disposable browser views; the message store and internal bus stay complete."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel
from pydantic_core import to_json

from .models import (
    BrowserMessageContent,
    BrowserMessagePage,
    BrowserNativeDetailPage,
    BrowserPendingQuestionInfo,
    BrowserSessionDetail,
    BrowserSubagentRun,
    BrowserToolContextRef,
    BrowserToolHistory,
    MessageContent,
    MessagePage,
    MessageRole,
    NativeDetailPage,
    PendingQuestionInfo,
    RootTextBlock,
    RootTextCommit,
    RootTextPreview,
    RootTextRange,
    SessionDetail,
    SubagentRun,
)
from .runtime_output_capture import COMMAND_OUTPUT_NOTICE, is_tool_patch_capture
from .runtime_record_reads import (
    RuntimeRecordReadBudgetExceeded,
    SavedToolContext,
    claims_acp_input_group,
    claims_acp_resume_exit,
)
from .runtime_records import child_key
from .session_operations import is_managed_terminal_return, source_submission_client_id

MESSAGE_BYTES = 64 * 1024
EVENT_BYTES = 256 * 1024
COLLECTION_BYTES = 2 * 1024 * 1024
_STRUCTURED = "Structured content omitted from preview. Open the full saved message."
_TOOL_TYPES = {"tool_use", "tool_result", "tool_patch"}
_TOOL_PATCH_FIELDS = ("name", "raw_input", "raw_output", "content")
_ACP_MESSAGE_PARTICIPANTS = ("sender_session_id", "recipient_session_id", "sender_message_id", "recipient_message_id")


def _control_note(kind: str | None, body: Any) -> str:
    if kind in {"result", "recovery"} and isinstance(body, dict):
        status = body.get("status")
        if status in ("success", "failed", "interrupted", "needs_input", "unknown"):
            return f" Original {kind} status: {status}."
    return ""


def _patch_omissions(source: Any, preview: Any) -> list[str] | None:
    if not isinstance(source, dict):
        return None
    fields = [key for key in _TOOL_PATCH_FIELDS
              if key in source and (not isinstance(preview, dict) or key not in preview)]
    return fields or None


def encoded_size(value: Any) -> int:
    # FastAPI serializes typed responses with Pydantic's JSON encoder.
    return len(to_json(value))


def encode_browser_event(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _message_size(message: BaseModel) -> int:
    return len(message.model_dump_json().encode("utf-8"))


def _without_tool_audit_id(session_id: str, view: BrowserMessageContent) -> BrowserMessageContent:
    metadata = view.runtime_metadata
    if (view.type not in _TOOL_TYPES or view.tool_use_id is None or view.seq is None or not metadata
            or not metadata.record or metadata.record.source.kind not in {"acp", "agy_transcript"}):
        return view
    # The scoped product identity still binds the call. The redundant
    # protocol ID stays available in the exact, authorized saved record.
    return view.model_copy(update={"tool_use_id": None, "body_state": "preview",
        "detail_ref": f"/api/sessions/{quote(session_id, safe='')}/messages/{view.seq}"})


def text_preview(value: str, budget: int, *, omitted: bool = False) -> str:
    if not omitted and encoded_size(value) <= budget:
        return value
    low, high = 0, min(len(value), budget)
    while low < high:
        middle = (low + high + 1) // 2
        if encoded_size(value[:middle] + "…") <= budget:
            low = middle
        else:
            high = middle - 1
    return value[:low] + "…"


def root_text_range(block: RootTextBlock, visible: str, *, start: int, end: int, truncated: bool) -> RootTextRange:
    prefix = visible[:-1] if truncated else visible
    return RootTextRange(request_id=block.request_id, attempt_id=block.attempt_id, block_seq=block.block_seq,
                         start=start, end=end, prefix_bytes=len(prefix.encode()), truncated=truncated)


def saved_root_block(message: MessageContent) -> RootTextBlock | None:
    metadata = message.runtime_metadata
    number = (message.tool_input or {}).get("root_block_seq")
    if (type(number) is not int or not 0 <= number < 2**53 or message.type != "text"
            or message.role != MessageRole.assistant or not isinstance(message.content, str)
            or not metadata or not metadata.record or not metadata.record.text_purpose):
        return None
    source = metadata.record.source
    if source.kind != "acp" or source.session_id != source.root_session_id or not source.input_group_id:
        return None
    return RootTextBlock(request_id=metadata.request_id, attempt_id=metadata.attempt_id, block_seq=number)


def _small_fields(value: dict[str, Any], budget: int) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in value.items():
        if encoded_size({**result, key: item}) <= budget:
            result[key] = item
    return result


def _body_view(body: Any, kind: str, *, minimal: bool, text_budget: int) -> Any:
    if isinstance(body, str):
        return text_preview(body, 512 if minimal else text_budget)
    if not minimal and encoded_size(body) <= 24 * 1024:
        return body
    if isinstance(body, dict) and kind == "tool_patch":
        display = _small_fields({key: body[key] for key in _TOOL_PATCH_FIELDS if key in body},
                                512 if minimal else 23 * 1024)
        if body.get("mode") in ("update", "snapshot"):
            return {"mode": body.get("mode"), **display}
    if isinstance(body, dict) and kind == "native_compaction":
        limit = 512 if minimal else 8 * 1024
        preview = {key: body[key] for key in ("compaction_id", "during_resume", "mode", "status") if key in body}
        if "error" in body:
            preview["error"] = text_preview(body["error"], limit) if isinstance(body["error"], str) else None
        if "summary" in body:
            summary = body["summary"]
            preview["summary"] = (summary if encoded_size(summary) <= limit else
                                  [{"type": "text", "text": "Retained summary is available in the saved message."}])
        if body.get("summary_incomplete") is True:
            preview["summary_incomplete"] = True
        if isinstance(block := body.get("block"), dict):
            block_type = block.get("type")
            preview["block"] = {"type": block_type}
            if block_type == "text":
                preview["block"]["text"] = text_preview(block.get("text", ""), limit)
            elif encoded_size(block) <= limit:
                preview["block"] = block
        return preview
    if isinstance(body, dict) and kind in {"result", "recovery"}:
        # Preserve the control structure, including future fields. Only these
        # known diagnostics are externalizable; size never selects the facts.
        result = dict(body)
        if isinstance(body.get("message"), str):
            result["message"] = text_preview(body["message"], 512 if minimal else 8 * 1024)
        if encoded_size(body.get("recording_locations")) > 4 * 1024:
            result.pop("recording_locations", None)
        if isinstance(body.get("compact"), dict):
            compact = body["compact"]
            result["compact"] = dict(compact)
            if isinstance(compact.get("reason"), str):
                result["compact"]["reason"] = text_preview(compact["reason"], 512 if minimal else 4 * 1024)
        return result
    return None if body is None else _STRUCTURED


_CARD_TEXT = ("name", "agent_path", "description", "prompt", "summary", "stop_reason")
_CONTROL_INPUT_TYPES = {"result", "recovery", "question_request", "question_answer", "question_closed", "question_snoozed", "native_subagent"}


def _has_form_replies(evidence: Any) -> bool:
    if not isinstance(evidence, dict) or type(version := evidence.get("version")) is not int or version != 1:
        return False
    current, prior = evidence.get("current", []), evidence.get("prior", [])
    if not isinstance(current, list) or not isinstance(prior, list):
        return False
    groups = [current, *(attempt.get("replies") for attempt in prior if isinstance(attempt, dict))]
    return any(isinstance(reply, dict) and reply.get("method") == "elicitation/create"
               for group in groups if isinstance(group, list) for reply in group)


def _card_display(values: dict[str, Any], *, minimal: bool = False) -> dict[str, Any]:
    result = dict(values)
    for key in _CARD_TEXT:
        if isinstance(result.get(key), str):
            result[key] = text_preview(result[key], 512 if minimal else 4 * 1024)
    if isinstance(result.get("steps"), list):
        result["steps"] = [text_preview(step, 512 if minimal else 1024) for step in result["steps"][-(1 if minimal else 12):]]
    return result


def _input_parts(
    value: dict[str, Any] | None, kind: str, *, acp: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Separate control facts once; later passes only spend display bytes."""
    if value is None:
        return None, {}
    if acp and kind == "tool_use":
        # ACP openers carry arbitrary business arguments. Their association
        # is in runtime_metadata, even for keys used by other message kinds.
        return {}, value
    result = dict(value)
    if isinstance(result.get("request_context"), dict):
        context = result["request_context"]
        public_context = result["request_context"] = {key: context[key] for key in (
            "source", "request_id", "attempt_id", "work_id", "delivery_id",
        ) if key in context}
        source, delivery_id, request = (context.get(key) for key in ("source", "delivery_id", "request_id"))
        if (kind == "text" and isinstance(request, str) and isinstance(source, str)
                and isinstance(delivery_id, str) and is_managed_terminal_return(source, delivery_id)):
            copied = result.get("copied_input")
            if isinstance(copied, dict) and copied.get("request_id") == request:
                public_context["copied_return"] = {
                    "state": copied.get("execution_state", "unknown"), "delivery_state": copied.get("delivery_state"),
                }
            else:
                public_context["return_client_id"] = source_submission_client_id(source, delivery_id)
    if isinstance(result.get("native_item"), dict):
        result["native_item"] = {key: item for key, item in result["native_item"].items()
            if key not in {"text", "content", "arguments", "output", "aggregatedOutput", "result"}}
    if kind in _CONTROL_INPUT_TYPES:
        display_keys: tuple[str, ...] = (
            (*_CARD_TEXT, "steps") if kind == "native_subagent" else ("questions", "rejected_input")
        )
        if kind == "result" and _has_form_replies(result.get("native_response_evidence")):
            display_keys += ("native_response_evidence",)
        display = {key: result.pop(key) for key in display_keys if key in result}
        controls = result
        if isinstance(controls.get("question_resolution"), dict):
            # The canonical answer is content. Resolution identity/disposition
            # remains complete even when its duplicate answer body is large.
            controls["question_resolution"] = {key: item for key, item in controls["question_resolution"].items() if key != "answers"}
    else:
        controls = {key: result.pop(key) for key in (
            "request_context", "attempt_context", "native_steer", "native_steer_group", "async_questions_preview",
        ) if key in result}
        if acp and kind == "text" and type(result.get("root_block_seq")) is int:
            controls["root_block_seq"] = result.pop("root_block_seq")
        if acp and kind == "tool_result" and result.get("acp_output") in ("raw_output", "content"):
            controls["acp_output"] = result.pop("acp_output")
        if acp and kind == "tool_patch" and is_tool_patch_capture(result.get("output_capture")):
            controls["output_capture"] = result.pop("output_capture")
        display = result
    native = value.get("native_item")
    questions = native.get("questions") if isinstance(native, dict) and native.get("type") == "agentMessage" else None
    if isinstance(questions, list) and questions and all(
            isinstance(item, dict) and isinstance(item.get("title"), str) and item["title"].strip() for item in questions):
        controls["async_questions_preview"] = True
    return controls, display


def _input_view(
    controls: dict[str, Any] | None, display: dict[str, Any], kind: str, body: Any, *, minimal: bool = False,
    versioned_tool: bool = False, native_item_id: str | None = None,
) -> dict[str, Any] | None:
    if controls is None:
        return None
    if kind == "native_subagent":
        shown = _card_display(display, minimal=minimal)
        return {**shown, **controls, "display_truncated": shown != display or bool(controls.get("display_truncated"))}
    budget = 512 if minimal else 16 * 1024
    shown = display
    if encoded_size(display) > budget:
        # Preserve the observed action before dropping oversized arguments.
        # The full saved record remains the authority for the entire prompt.
        if native_item_id and kind in ("tool_use", "tool_result"):
            field = "native_item" if "native_item" in display else "item"
            candidate = display.get(field)
            item = candidate if isinstance(candidate, dict) and candidate.get("id") == native_item_id else {}
            if kind == "tool_use" and item.get("type") == "fileChange":
                # A single diff can exceed the entire preview budget. Retain
                # the opening's first path while the full read owns the diff.
                changes = item.get("changes")
                if isinstance(changes, list) and changes and isinstance(changes[0], dict):
                    path = changes[0].get("path")
                    if isinstance(path, str):
                        display = {**display, field: {"type": "fileChange", "id": native_item_id,
                            "changes": [{"path": text_preview(path, budget // 4)}]}}
            elif item.get("type") in ("collabAgentToolCall", "subAgentActivity"):
                compact = {key: item[key] for key in ("type", "id", "tool", "kind", "senderThreadId",
                           "receiverThreadIds") if key in item}
                if isinstance(item.get("prompt"), str):
                    compact["prompt"] = text_preview(item["prompt"], budget // 4)
                display = {**display, field: _small_fields(compact, budget // 2)}
        shown = _small_fields(display, budget if versioned_tool else budget - 256)
        if not versioned_tool:
            shown["preview"] = _STRUCTURED
    if (kind == "result" and isinstance(body, dict) and body.get("status") == "failed"
            and "rejected_input" in display and "rejected_input" not in shown):
        shown["rejected_input_preview"] = True
    if "native_response_evidence" in display and "native_response_evidence" not in shown:
        shown["form_replies_deferred"] = True
    return {**shown, **controls}


def record_view(message: MessageContent) -> MessageContent:
    """Derive browser-only text/arguments before spending preview bytes."""
    inputs = message.tool_input
    if message.type == "result" and (inputs or message.terminal_request_id is not None):
        visible = dict(inputs or {})
        if claims_acp_resume_exit(message.type, message.terminal_request_id, inputs):
            visible.pop("acp_resume_exit", None)
        if claims_acp_input_group(message.type, message.terminal_request_id, inputs):
            visible.pop("acp_input_group", None)
        return message.model_copy(update={"tool_input": visible or None, "terminal_request_id": None})
    capture = inputs.get("output_capture") if inputs else None
    if (message.type == "tool_result" and isinstance(capture, dict) and capture.get("state") == "head_tail"
            and isinstance(message.content, str) and message.content.startswith(COMMAND_OUTPUT_NOTICE)):
        return message.model_copy(update={"content": message.content[len(COMMAND_OUTPUT_NOTICE):]})
    native = message.runtime_metadata.native if message.runtime_metadata else None
    item = inputs.get("native_item") if inputs else None
    if message.type == "tool_use" and inputs and native and native.item_id and isinstance(item, dict) and item.get("id") == native.item_id:
        parameters = {key: value for key, value in inputs.items() if key != "native_item"}
        # A native-only record may be the sole business payload.
        if parameters:
            return message.model_copy(update={"tool_input": parameters})
    return message


def _acp_message_input(inputs: dict[str, Any], *, minimal: bool) -> dict[str, Any] | None:
    patch = inputs["acp_session_message"]
    if not isinstance(patch, dict):
        return None
    message_id = patch.get("message_id")
    if not isinstance(message_id, str) or not 0 < len(message_id) <= 1024:
        return None
    if patch.get("mode") not in ("append", "patch"):
        return None
    if "replace_content" in patch and (type(patch["replace_content"]) is not bool or
                                       patch["replace_content"] and patch["mode"] != "patch"):
        return None
    for key in _ACP_MESSAGE_PARTICIPANTS:
        participant = patch.get(key)
        if participant is not None and (not isinstance(participant, str) or not 0 < len(participant) <= 1024):
            return None
    if "blocks" in patch and encoded_size(patch["blocks"]) > (512 if minimal else 16 * 1024):
        return {**inputs, "acp_session_message": {key: item for key, item in patch.items() if key != "blocks"}}
    return inputs


def hidden_record(message: MessageContent) -> bool:
    """Only these saved positions need no display payload or detail link."""
    if message.type == "tool_progress":
        return True
    if message.type != "thinking" or (message.tool_input or {}).get("provider") == "antigravity-cli":
        return False
    metadata = message.runtime_metadata
    if metadata and metadata.record:
        record = metadata.record
        return record.work is None and child_key(record.source) is None
    native = metadata.native if metadata else None
    return native is None or native.thread_id == native.root_thread_id


def message_view(session_id: str, message: MessageContent, *, minimal: bool = False) -> BrowserMessageContent:
    return _project_message(session_id, message, minimal=minimal)[0]


def _project_message(
    session_id: str, message: MessageContent, *, minimal: bool = False,
) -> tuple[BrowserMessageContent, int | None]:
    """Return the exact size only when the per-row check encoded the returned view."""
    if hidden_record(message):
        return BrowserMessageContent(role=message.role, type=message.type, seq=message.seq, body_state="inline"), None
    source = record_view(message).model_dump(mode="json")
    values = dict(source)
    record = message.runtime_metadata.record if message.runtime_metadata else None
    versioned_tool = message.type in _TOOL_TYPES and record is not None
    acp = record is not None and record.source.kind == "acp"
    inputs = source["tool_input"]
    native = message.runtime_metadata.native if message.runtime_metadata else None
    acp_message = acp and message.type == "text" and isinstance(inputs, dict) and "acp_session_message" in inputs
    if acp_message and inputs is not None:
        values["tool_input"] = _acp_message_input(inputs, minimal=minimal)
        if values["tool_input"] is None:
            return _unavailable_message(session_id, message), None
    else:
        input_parts = _input_parts(inputs, message.type, acp=acp)
        values["tool_input"] = _input_view(*input_parts, message.type, source["content"],
                                         minimal=minimal, versioned_tool=versioned_tool,
                                         native_item_id=native.item_id if native else None)
    # Keep diagnostics and native JSON actions intact. Only successful,
    # saved plain text can safely defer the rest of its output to expansion.
    plain_result = (message.type == "tool_result" and message.is_error is False
                    and message.seq is not None and not inputs and not native
                    and (not record or record.source.kind == "claude")
                    and not (message.runtime_metadata and message.runtime_metadata.receipt))
    values["content"] = _body_view(values["content"], message.type, minimal=minimal,
                                   text_budget=8 * 1024 if plain_result else 24 * 1024)
    if message.type in _TOOL_TYPES and message.tool_name is not None:
        values["tool_name"] = text_preview(message.tool_name, 512 if minimal else 4 * 1024)
    compared = dict(values)
    if values["tool_input"] is not None:
        compared["tool_input"] = dict(values["tool_input"])
        for derived in ("async_questions_preview", "display_truncated"):
            if derived not in (source["tool_input"] or {}):
                compared["tool_input"].pop(derived, None)
    preview = compared != source
    if block := saved_root_block(message):
        values["root_text"] = root_text_range(block, values["content"], start=0, end=len(source["content"].encode()),
                                              truncated=values["content"] != source["content"])
    values.update(body_state="preview" if preview else "inline", detail_ref=None)
    if message.type == "tool_patch":
        values["tool_patch_omitted"] = _patch_omissions(source["content"], values["content"])
    elif versioned_tool:
        omitted = []
        if not isinstance(source["content"], str) and values["content"] == _STRUCTURED:
            omitted.append("content")
        if compared["tool_input"] != source["tool_input"]:
            omitted.append("tool_input")
        values["tool_preview_omitted"] = omitted or None
    item = message.tool_input.get("native_item") if message.tool_input else None
    if (message.type == "tool_result" and native and native.item_id and isinstance(item, dict)
            and item.get("type") == "fileChange" and item.get("id") == native.item_id):
        # Preserve the verified producer type independently of the display
        # budget for tool_input. The original ID stays in runtime_metadata.
        values["native_item_type"] = "fileChange"
    if preview and message.seq is not None:
        values["detail_ref"] = f"/api/sessions/{quote(session_id, safe='')}/messages/{message.seq}"
    view = BrowserMessageContent.model_validate(values)
    size = _message_size(view)
    if size <= MESSAGE_BYTES:
        return view, size
    if not minimal:
        return _project_message(session_id, message, minimal=True)
    if acp_message and view.tool_input is not None:
        patch = view.tool_input["acp_session_message"]
        controls = {**view.tool_input, "acp_session_message": {key: item for key, item in patch.items() if key != "blocks"}}
        # Control fields can consume the full budget. Spend only their
        # remainder on the preview body, even below the minimal preview size.
        reduced = view.model_copy(update={"content": "", "tool_input": controls, "body_state": "preview",
            "detail_ref": f"/api/sessions/{quote(session_id, safe='')}/messages/{view.seq}" if view.seq is not None else None})
        remaining = MESSAGE_BYTES - _message_size(reduced)
        if remaining >= 0:
            if isinstance(view.content, str) and remaining >= 3:
                reduced = reduced.model_copy(update={"content": text_preview(view.content, remaining + 2)})
            return reduced, None
    reduced = _without_tool_audit_id(session_id, view)
    if reduced is not view and (size := _message_size(reduced)) <= MESSAGE_BYTES:
        return reduced, size
    if view.type == "tool_result" and versioned_tool and view.seq is not None:
        for candidate in (view, reduced):
            metadata = candidate.runtime_metadata
            if metadata and metadata.receipt:
                deferred = candidate.model_copy(update={"runtime_metadata": metadata.model_copy(update={"receipt": None}),
                    "tool_receipt_deferred": True, "body_state": "preview",
                    "detail_ref": f"/api/sessions/{quote(session_id, safe='')}/messages/{view.seq}"})
                if (size := _message_size(deferred)) <= MESSAGE_BYTES:
                    return deferred, size
    return _unavailable_message(session_id, message, view.root_text), None


def _unavailable_message(
    session_id: str, message: MessageContent, root: RootTextRange | None = None,
) -> BrowserMessageContent:
    # Provider IDs have no size invariant. Retain the original saved reference
    # when its associations cannot fit within the browser message budget.
    notice = BrowserMessageContent(role=message.role, type="notice", seq=message.seq,
        body_state="preview", identity_unavailable=True,
        content="This message's identity exceeds browser capacity. Open the full saved message to inspect it."
            + _control_note(message.type, message.content),
        detail_ref=f"/api/sessions/{quote(session_id, safe='')}/messages/{message.seq}" if message.seq is not None else None)
    if root and message.seq is not None:
        # Octopus block identity can close the live row even when the ACP
        # source does not fit. No original bytes were delivered here.
        notice.root_text = root.model_copy(update={"prefix_bytes": 0, "truncated": True})
        if _message_size(notice) > MESSAGE_BYTES:
            notice.root_text = None
    return notice


def _with_tool_context(
    session_id: str, message: MessageContent, view: BrowserMessageContent, dependencies: Sequence[MessageContent],
) -> BrowserMessageContent:
    if not dependencies:
        return view
    rows = [message_view(session_id, row) for row in dependencies]
    full = view.model_copy(update={"tool_context": rows})
    if all(not row.identity_unavailable for row in rows) and _message_size(full) <= MESSAGE_BYTES:
        return full
    context = [message_view(session_id, row, minimal=True) for row in dependencies]
    minimal = message_view(session_id, message, minimal=True)
    for primary in (view, minimal):
        compact = primary.model_copy(update={"tool_context": context})
        if (not compact.identity_unavailable and all(not row.identity_unavailable for row in context)
                and _message_size(compact) <= MESSAGE_BYTES):
            return compact
    # Partial dependencies can expose an older value as current. Reserve the
    # whole set of references before spending bytes on any saved preview.
    refs = [_tool_context_ref(session_id, source) for source in dependencies]
    opening = refs[0] if refs[0].type == "tool_use" or refs[0].patch_mode == "snapshot" else None
    best: BrowserMessageContent | None = None
    for primary in (view, minimal):
        if primary.identity_unavailable:
            continue
        projected = primary.model_copy(update={"tool_context_refs": refs})
        if _message_size(projected) > MESSAGE_BYTES:
            continue
        remaining = list(refs)
        included: list[BrowserMessageContent] = []
        for row, ref in zip(context, refs, strict=True):
            if row.identity_unavailable:
                continue
            pending = [item for item in remaining if item is not ref]
            candidate = primary.model_copy(update={"tool_context": [*included, row], "tool_context_refs": pending or None})
            if _message_size(candidate) <= MESSAGE_BYTES:
                included.append(row)
                remaining = pending
                projected = candidate
        if opening is None or opening not in remaining:
            return projected
        if best is None:
            best = projected
    if best is not None:
        return best
    for primary in (view, minimal, _without_tool_audit_id(session_id, minimal)):
        deferred = primary.model_copy(update={"tool_context_deferred": True})
        if not deferred.identity_unavailable and _message_size(deferred) <= MESSAGE_BYTES:
            return deferred
    return _unavailable_message(session_id, message)


def _tool_context_ref(session_id: str, row: MessageContent) -> BrowserToolContextRef:
    patch = row.model_dump(mode="json")["content"] if row.type == "tool_patch" else {}
    reference = BrowserToolContextRef.model_validate({
        "seq": row.seq, "type": row.type, "detail_ref": f"/api/sessions/{quote(session_id, safe='')}/messages/{row.seq}",
        "patch_mode": patch.get("mode"), "tool_patch_omitted": _patch_omissions(patch, {}),
        **({"is_error": row.is_error, "receipt": row.runtime_metadata.receipt if row.runtime_metadata else None}
           if row.type == "tool_result" else {}),
    })
    if _message_size(reference) <= MESSAGE_BYTES:
        return reference
    if reference.receipt:
        reference = reference.model_copy(update={"receipt": None, "receipt_deferred": True})
        if _message_size(reference) <= MESSAGE_BYTES:
            return reference
    raise RuntimeRecordReadBudgetExceeded()


def tool_history_view(session_id: str, message: MessageContent, tool_context: SavedToolContext) -> BrowserToolHistory:
    metadata = message.runtime_metadata
    dependencies = tool_context.get((metadata.request_id, metadata.attempt_id, metadata.tool_call_id), []) \
        if metadata and metadata.tool_call_id else []
    predecessors = []
    references = []
    for row in dependencies:
        if row.seq == message.seq:
            continue
        shown = message_view(session_id, row)
        if shown.identity_unavailable:
            references.append(_tool_context_ref(session_id, row))
        else:
            predecessors.append(shown)
    # The anchor is only used to verify the context's original source.
    history = BrowserToolHistory(
        message=message_view(session_id, message.model_copy(update={"tool_use_id": None}), minimal=True),
        predecessors=predecessors, references=references,
    )
    if _message_size(history) > COLLECTION_BYTES:
        raise RuntimeRecordReadBudgetExceeded()
    return history


def _window(
    session_id: str, messages: Sequence[MessageContent], *, newest: bool,
    tool_context: SavedToolContext | None = None,
    acp_invocations: set[int] | None = None,
) -> tuple[list[BrowserMessageContent], bool]:
    candidates: list[tuple[MessageContent, BrowserMessageContent, int]] = []
    size = 1  # One bracket, plus one comma or final bracket per row.
    for message in reversed(messages) if newest else messages:
        view, message_size = _project_message(session_id, message)
        if message_size is None:
            message_size = _message_size(view)
        if acp_invocations and view.seq in acp_invocations:
            marked = view.model_copy(update={"acp_subagent_invocation": True})
            marked_size = _message_size(marked)
            if marked_size <= MESSAGE_BYTES:
                view, message_size = marked, marked_size
        cost = message_size + 1
        if size + cost > COLLECTION_BYTES:
            break
        size += cost
        candidates.append((message, view, cost))

    # Select contiguous actual rows first. Only charge dependencies that stay
    # outside that page. If an edge leaves the page, it can become a dependency.
    cache: dict[tuple[int, tuple[int | None, ...]], tuple[BrowserMessageContent, int]] = {}
    while candidates:
        visible = {view.seq for _, view, _ in candidates if view.type in _TOOL_TYPES}
        calls: set[tuple[str, str, str]] = set()
        result: list[BrowserMessageContent] = []
        page_size = size
        for message, view, cost in candidates:
            metadata = view.runtime_metadata
            if (tool_context and view.type in _TOOL_TYPES and view.seq is not None and metadata is not None
                    and metadata.record is not None and metadata.tool_call_id is not None):
                key = metadata.request_id, metadata.attempt_id, metadata.tool_call_id
                if key not in calls and (dependencies := tool_context.get(key)):
                    calls.add(key)
                    missing = [row for row in dependencies if row.seq is not None and row.seq < view.seq and row.seq not in visible]
                    if missing:
                        cache_key = view.seq, tuple(row.seq for row in missing)
                        if cache_key not in cache:
                            projected = _with_tool_context(session_id, message, view, missing)
                            cache[cache_key] = projected, _message_size(projected) + 1
                        view, cost_with_context = cache[cache_key]
                        page_size += cost_with_context - cost
            result.append(view)
        if page_size <= COLLECTION_BYTES:
            break
        size -= candidates.pop()[2]
    else:
        return [], bool(messages)
    if newest:
        result.reverse()
    return result, len(result) < len(messages)


def session_view(
    detail: SessionDetail, tool_context: SavedToolContext | None = None, *, acp_invocations: set[int] | None = None,
    root_text_preview: RootTextPreview | None = None, root_text_commit: RootTextCommit | None = None,
    root_text_recheck: bool = False,
) -> BrowserSessionDetail:
    messages, clipped = _window(detail.id, detail.messages, newest=True, tool_context=tool_context,
                                acp_invocations=acp_invocations)
    fields = detail.model_dump(exclude={
        "messages", "pending_questions", "subagents", "oldest_loaded_seq", "has_more_messages",
    })
    return BrowserSessionDetail(
        **fields,
        root_text_preview=root_text_preview,
        root_text_commit=root_text_commit,
        root_text_recheck=root_text_recheck,
        messages=messages,
        pending_questions=[question_view(detail.id, question) for question in detail.pending_questions],
        subagents=[subagent_view(child) for child in detail.subagents],
        oldest_loaded_seq=messages[0].seq if messages else None,
        has_more_messages=detail.has_more_messages or clipped,
    )


def question_view(session_id: str, question: PendingQuestionInfo) -> BrowserPendingQuestionInfo:
    preview = encoded_size(question.questions) > 24 * 1024
    return BrowserPendingQuestionInfo(**{**question.model_dump(), "body_state": "preview" if preview else "inline",
        "questions": [] if preview else question.questions,
        "detail_ref": f"/api/sessions/{quote(session_id, safe='')}/messages/{question.message_seq}"
        if preview and question.message_seq is not None else None})


def subagent_view(child: SubagentRun) -> BrowserSubagentRun:
    original = child.model_dump(mode="json")
    display = _card_display(original)
    display["display_truncated"] = display != original
    return BrowserSubagentRun.model_validate(display)


def page_view(
    session_id: str, page: MessagePage, tool_context: SavedToolContext | None = None, *,
    acp_invocations: set[int] | None = None,
) -> BrowserMessagePage:
    messages, clipped = _window(session_id, page.messages, newest=True, tool_context=tool_context,
                                acp_invocations=acp_invocations)
    return BrowserMessagePage(messages=messages, oldest_loaded_seq=messages[0].seq if messages else None,
        has_more_messages=page.has_more_messages or clipped)


def native_view(
    session_id: str, page: NativeDetailPage, tool_context: SavedToolContext | None = None,
) -> BrowserNativeDetailPage:
    messages, clipped = _window(session_id, page.messages, newest=False, tool_context=tool_context)
    fields = page.model_dump(exclude={"messages", "child", "next_after_seq", "has_more"})
    return BrowserNativeDetailPage(
        **fields,
        messages=messages,
        child=subagent_view(page.child),
        next_after_seq=messages[-1].seq if messages else None,
        has_more=page.has_more or clipped,
    )


def unavailable_event(
    event: dict[str, Any], detail_ref: str | None = None, root: RootTextRange | None = None,
) -> dict[str, Any]:
    sid, seq = event.get("session_id"), event.get("seq")
    # Committed questions and root text can exceed the event budget even
    # with an inline body. Keep their saved references in either case.
    if (detail_ref is None and (event.get("type") == "question_request" or root is not None)
            and isinstance(sid, str) and type(seq) is int and seq >= 0):
        detail_ref = f"/api/sessions/{quote(sid, safe='')}/messages/{seq}"
    result: dict[str, Any] = {"type": "browser_unavailable", **({"session_id": sid} if isinstance(sid, str) else {}),
        "seq": seq if type(seq) is int and seq >= 0 else None,
        "message": "Some event data could not fit this browser view. Read the saved message or refresh session state; unsaved live data is unavailable."
            + _control_note(event.get("type"), event.get("content")),
        "detail_ref": detail_ref, "identity_unavailable": True}
    if root is not None and detail_ref is not None:
        result["root_text"] = {**root.model_dump(), "prefix_bytes": 0, "truncated": True}
        if len(encode_browser_event(result).encode("utf-8")) <= EVENT_BYTES:
            return result
        del result["root_text"]
    if len(encode_browser_event(result).encode("utf-8")) > EVENT_BYTES:
        return {"type": "error", "message": "Event identity exceeds browser capacity. Refresh session state to inspect saved data."}
    return result


def event_view(event: dict[str, Any]) -> dict[str, Any]:
    """Called only by the browser subscription, never by the shared bus."""
    result = _event_view(event)
    if len(encode_browser_event(result).encode("utf-8")) <= EVENT_BYTES:
        return result
    if event.get("type") == "session_created":
        return {"type": "session_created", "session_id": event["session_id"]}
    root = (RootTextRange.model_validate(result["root_text"])
            if result.get("type") == "assistant_text" and result.get("root_text") else None)
    return unavailable_event(event, result.get("detail_ref"), root)


def _event_view(event: dict[str, Any]) -> dict[str, Any]:
    if event.get("type") == "hidden_record":
        # Keep the position budget through publication, then expose the same
        # saved-record fallback as a history row whose identity did not fit.
        if event.get("detail_ref"):
            return unavailable_event(event, event["detail_ref"])
        # Owner routing fields on the internal bus are not part of the proof.
        return {key: event[key] for key in ("type", "session_id", "seq", "record_type", "role", "runtime_metadata")
                if key in event}
    if event.get("_dispatch_observation"):
        return {key: value for key, value in event.items() if key != "_dispatch_observation"}
    if event.get("type") == "assistant_delta":
        original = event.get("content", "")
        visible = text_preview(original, 32 * 1024)
        result = {**event, "content": visible}
        if "root_text" in event and visible != original:
            span = RootTextRange.model_validate(event["root_text"])
            result["root_text"] = root_text_range(span, visible, start=span.start, end=span.end, truncated=True).model_dump()
        return result
    if event.get("type") == "question_snoozed":
        # The existing pending identity already owns the question body. This
        # event only changes its live control facts, never its answer options.
        return {key: value for key, value in event.items() if key != "questions"}
    if event.get("type") == "question_request":
        pending = PendingQuestionInfo.model_validate({**event, "message_seq": event.get("seq")})
        return {**event, **question_view(event["session_id"], pending).model_dump(mode="json")}
    if event.get("type") == "subagent":
        result = _card_display(event)
        result["display_truncated"] = result != event
        if event.get("seq") is None:
            result.pop("acp_subagent_invocation", None)
        # Prompt/summary are live hints, not part of the saved card at seq.
        # No detail_ref can claim to recover their omitted bytes.
        return result
    shapes = {
        "assistant_text": (MessageRole.assistant, "text", "content", "tool_input"),
        "assistant_thinking": (MessageRole.assistant, "thinking", "content", "tool_input"),
        "native_compaction": (MessageRole.system, "native_compaction", "content", "tool_input"),
        "user_message": (MessageRole.user, "text", "content", "tool_input"),
        "steered": (MessageRole.user, "text", "content", "tool_input"),
        "tool_use": (MessageRole.assistant, "tool_use", "content", "input"),
        "tool_result": (MessageRole.tool, "tool_result", "output", "tool_input"),
        "tool_patch": (MessageRole.tool, "tool_patch", "content", "tool_input"),
        "result": (MessageRole.system, "result", "content", "tool_input"),
        "recovery": (MessageRole.system, "recovery", "content", "tool_input"),
        "question_answer": (MessageRole.user, "question_answer", "content", "tool_input"),
        "question_closed": (MessageRole.system, "question_closed", "message", "tool_input"),
    }
    shape = shapes.get(event.get("type", ""))
    if shape is None:
        return event
    role, kind, body_field, input_field = shape
    view = message_view(event["session_id"], MessageContent(
        role=role, type=kind, content=event.get(body_field), seq=event.get("seq"),
        is_error=event.get("is_error") if kind == "tool_result" else None,
        tool_name=event.get("tool"), tool_use_id=event.get("tool_use_id"),
        tool_input=event.get(input_field), runtime_metadata=event.get("runtime_metadata"),
        created_at=event.get("created_at"),
        terminal_request_id=event.get("request_id") if kind == "result" and event.get("terminal") is True else None,
    ))
    if view.identity_unavailable:
        return unavailable_event(event, view.detail_ref, view.root_text)
    projected = {**event, body_field: view.content, input_field: view.tool_input,
        "runtime_metadata": view.runtime_metadata.model_dump() if view.runtime_metadata else None,
        "body_state": view.body_state, "detail_ref": view.detail_ref, "identity_unavailable": view.identity_unavailable}
    if view.root_text is not None:
        projected["root_text"] = view.root_text.model_dump()
    if "tool" in event:
        projected["tool"] = view.tool_name
    if "tool_use_id" in event:
        projected["tool_use_id"] = view.tool_use_id
    if view.native_item_type is None:
        projected.pop("native_item_type", None)
    else:
        projected["native_item_type"] = view.native_item_type
    if view.tool_patch_omitted:
        projected["tool_patch_omitted"] = view.tool_patch_omitted
    if view.tool_preview_omitted:
        projected["tool_preview_omitted"] = view.tool_preview_omitted
    if view.tool_receipt_deferred:
        projected["tool_receipt_deferred"] = True
    return projected
