"""Converting a HarnessEvent into what gets persisted and what gets broadcast.

One slice of `SessionManager`, which was a single 4,017-line class with 84
methods (docs/post-mortems/2026-09-25-polish-pass.md). Split by responsibility; the
methods are unchanged and still reached through one `session_manager` object,
so no call site moved.
"""

from __future__ import annotations

import logging
from typing import Any

from ..browser_messages import hidden_record, message_view
from ..harness import HarnessEvent
from ..models import MessageContent, MessageRole, RuntimeMetadata
from ..native_output import record_tool_paths
from ..runtime_records import RuntimeRecord
from ..unicode_text import display_identifier, display_json, display_text
from .base import (
    _MAX_SUBAGENTS_PER_SESSION,
    Session,
    SessionManagerBase,
)

logger = logging.getLogger(__name__)


def hidden_record_frame(session_id: str, seq: int | None, message: MessageContent) -> dict[str, Any] | None:
    if seq is None:
        return None
    frame: dict[str, Any] = {"type": "hidden_record", "session_id": session_id, "seq": seq,
                             "record_type": message.type, "role": message.role.value}
    if hidden_record(message):
        return frame
    # A child item may be the only anchor for its saved log in this window.
    # Keep the work identity on the socket, and the body in native_view.
    metadata = message.runtime_metadata
    if (message.type != "thinking" or (message.tool_input or {}).get("provider") == "antigravity-cli"
            or not metadata or not metadata.request_id or not metadata.attempt_id):
        return None
    source = metadata.native
    if (source and source.thread_id != source.root_thread_id
            and source.thread_id and source.turn_id and source.root_thread_id and source.root_turn_id):
        # Test the committed row before dropping the item ID. A history notice
        # breaks command groups even when the smaller card identity would fit.
        try:
            view = message_view(session_id, message.model_copy(update={"seq": seq}))
            if view.identity_unavailable:
                frame["detail_ref"] = view.detail_ref
            else:
                frame["runtime_metadata"] = metadata.model_dump(exclude_none=True, include={
                    "request_id": True, "attempt_id": True,
                    "native": {"thread_id", "turn_id", "root_thread_id", "root_turn_id", "parent_thread_id"},
                })
        except Exception as error:
            # The row is committed. A failed browser projection cannot prove
            # continuity or prevent the Owner from settling the original turn.
            logger.warning("Skipped child thinking position session=%s seq=%s error=%s",
                           session_id, seq, type(error).__name__)
            return None
        return frame
    return None


def _invocation_display(event: HarnessEvent) -> dict[str, Any]:
    inputs = event.tool_input or {}
    if event.observation_work is not None and isinstance(inputs.get("acp_dispatch_call"), str):
        return {"acp_dispatch_call": inputs["acp_dispatch_call"]}
    if inputs.get("acp_subagent_invocation") is not True:
        return {}
    return {key: inputs[key] for key in ("acp_root", "acp_type", "acp_dispatch") if key in inputs}


def unbound_answer_text(event: HarnessEvent, *, source_required: bool) -> bool:
    """An unbound completed block cannot become an answer or replay row."""
    return source_required and event.type == "text" and event.answer_source is None


def prepare_stream_observation(event: HarnessEvent, request_id: str | None, attempt_id: str | None) -> bool:
    """Bind an observation to its original request and attempt before recording."""
    if isinstance(event.content, str):
        event.content = display_text(event.content)
    if event.tool_name:
        event.tool_name = display_text(event.tool_name)
    event.tool_use_id = display_identifier(event.tool_use_id)
    if event.type == "tool_use" and isinstance(event.tool_input, dict):
        event.tool_input = record_tool_paths(event.tool_name, event.tool_input)
    event.tool_input = display_json(event.tool_input)
    event.tool_patch = display_json(event.tool_patch)
    if (update := event.subagent) is not None:
        update.tool_use_id = display_identifier(update.tool_use_id)
        update.task_id = display_identifier(update.task_id)
        update.name = display_text(update.name)
        update.description = display_text(update.description)
        update.prompt = display_text(update.prompt)
        update.summary = display_text(update.summary)
        update.steps = display_json(update.steps)
        update.agent_path = display_json(update.agent_path)
        update.stop_reason = display_json(update.stop_reason)
    if event.observation_source is None or not request_id or not attempt_id:
        if event.subagent is not None:
            observed_metadata = event.runtime_metadata or event.subagent.runtime_metadata
            event.runtime_metadata = event.subagent.runtime_metadata = observed_metadata
        return event.type not in {"tool_patch", "thinking_delta", "native_compaction"}
    metadata = (RuntimeMetadata.model_validate(event.runtime_metadata) if event.runtime_metadata is not None else
                RuntimeMetadata(request_id=request_id, attempt_id=attempt_id))
    event.runtime_metadata = metadata.model_copy(update={
        "record": RuntimeRecord(version=1, source=event.observation_source, work=event.observation_work,
                                observation=event.work_observation),
    }).model_dump()
    if event.subagent is not None:
        event.subagent.runtime_metadata = event.runtime_metadata
    return True


class EventsMixin(SessionManagerBase):

    @staticmethod
    def _event_to_message_content(event: HarnessEvent) -> MessageContent | None:
        if event.type == "native_compaction":
            return MessageContent(
                role=MessageRole.system, type=event.type, content=event.raw,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata),
            )
        if event.type == "text":
            if event.content is None or not event.content.strip() and not (
                (event.runtime_metadata or {}).get("native") or (event.runtime_metadata or {}).get("record")
            ):
                return None
            return MessageContent(
                role=MessageRole.system if (event.tool_input or {}).get("acp_session_message") else MessageRole.assistant,
                type="text", content=event.content,
                tool_input=event.tool_input,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata) if event.runtime_metadata else None,
            )
        if event.type == "thinking":
            # Persist thinking as a typed message; the UI can choose to hide
            # it. Don't filter at the persistence layer.
            return MessageContent(
                role=MessageRole.assistant,
                type="thinking",
                content=event.content,
                tool_input=event.tool_input,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata) if event.runtime_metadata else None,
            )
        if event.type == "subagent" and event.subagent is not None and event.subagent.card_id:
            from dataclasses import asdict
            details = asdict(event.subagent)
            details.pop("status_seq", None)  # The saved row already owns its sequence.
            if event.subagent.agent_path is None:
                details.pop("agent_path")
            details.pop("summary", None)
            details.pop("prompt", None)
            details.pop("runtime_metadata", None)  # The typed message field owns this source.
            details.update(_invocation_display(event))
            if event.raw is not None and "acp_state" in event.raw:
                details["acp_state"] = event.raw["acp_state"]
            return MessageContent(role=MessageRole.system, type="native_subagent", tool_input=details,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata))
        if event.type == "tool_use":
            return MessageContent(
                role=MessageRole.assistant,
                type="tool_use",
                tool_name=event.tool_name,
                tool_input=event.tool_input,
                tool_use_id=event.tool_use_id,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata) if event.runtime_metadata else None,
            )
        if event.type == "tool_progress" and event.runtime_metadata:
            return MessageContent(
                role=MessageRole.tool, type="tool_progress", tool_name=event.tool_name,
                tool_input=event.tool_input, tool_use_id=event.tool_use_id,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata),
            )
        if event.type == "tool_patch":
            return MessageContent(
                role=MessageRole.tool, type="tool_patch", content=event.tool_patch,
                tool_name=event.tool_name, tool_input=event.tool_input, tool_use_id=event.tool_use_id,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata),
            )
        if event.type == "delivery_notice":
            return MessageContent(role=MessageRole.system, type=event.type, content=event.content,
                tool_input=event.tool_input,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata) if event.runtime_metadata else None)
        if event.type == "tool_result":
            return MessageContent(
                role=MessageRole.tool,
                type="tool_result",
                content=event.content,
                tool_name=event.tool_name,
                tool_input=event.tool_input,
                tool_use_id=event.tool_use_id,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata) if event.runtime_metadata else None,
                is_error=event.is_error,
            )
        if event.type == "question_request":
            return MessageContent(
                role=MessageRole.assistant,
                type="question_request",
                tool_name="AskUserQuestion",
                tool_input=event.tool_input,
                tool_use_id=event.tool_use_id,
                runtime_metadata=RuntimeMetadata.model_validate(event.runtime_metadata) if event.runtime_metadata else None,
            )
        if event.type == "result":
            return MessageContent(
                role=MessageRole.system,
                type="result",
                content=event.content,
                is_error=event.is_error,
                session_id=event.session_id,
                cost=event.cost,
            )
        return None

    @staticmethod
    def _record_subagent(session: Session, update: Any, *, host: str | None = None) -> None:
        """Merge one sub-agent observation into the session's live map.

        Every harness reports sub-agents in partial shapes — a status patch
        with no name, a summary with no counters — so each observation is
        merged onto the last (`SubagentUpdate.merged_with`). Bounded, oldest
        first: a long session can spawn many, and this is UI state, not
        history.
        """
        card, call = update.card_id, update.tool_call_id
        if not (card or call):
            return
        metadata = update.runtime_metadata or {}
        request, attempt = metadata.get("request_id"), metadata.get("attempt_id")
        key = (request, attempt, card or call, None if card else update.task_id) if request and attempt else card or call
        # Only Claude reports progress in the description. App Server
        # identifies steps by item, while ACP supplies assignments or labels.
        session._subagents[key] = update.merged_with(session._subagents.get(key),
                                                     description_is_step=session.backend == "claude-code")
        if host and not card:
            session._subagent_hosts[key] = host
        while len(session._subagents) > _MAX_SUBAGENTS_PER_SESSION:
            oldest = next(iter(session._subagents))
            session._subagents.pop(oldest)
            session._subagent_hosts.pop(oldest, None)

    def _flush_text_deltas(
        self, session_id: str, buf: list[str], metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Drain the coalescing buffer into one `assistant_delta` frame.

        Empties `buf` in place and returns None when there was nothing to send,
        so callers can flush unconditionally. The frame shape comes from
        `_event_to_ws_message` rather than being rebuilt here — one definition
        of the wire format, not two.
        """
        if not buf:
            return None
        text = "".join(buf)
        buf.clear()
        return self._event_to_ws_message(
            session_id, HarnessEvent(type="text_delta", content=text, runtime_metadata=metadata)
        )

    @staticmethod
    def _event_to_ws_message(session_id: str, event: HarnessEvent) -> dict[str, Any] | None:
        if event.type == "native_compaction":
            return {"type": event.type, "session_id": session_id, "content": event.raw}
        if event.type == "text_delta":
            # Broadcast-only (never persisted — `_event_to_message_content`
            # has no branch for it). The client appends these to a scratch
            # buffer and drops the buffer when the real `assistant_text`
            # lands, so losing one costs a flicker, not a message.
            if not event.content:
                return None
            return {
                "type": "assistant_delta",
                "session_id": session_id,
                "content": event.content,
                **({"runtime_metadata": event.runtime_metadata} if event.runtime_metadata else {}),
            }
        if event.type == "text":
            if event.content is None or not event.content.strip() and not (
                (event.runtime_metadata or {}).get("native") or (event.runtime_metadata or {}).get("record")
            ):
                return None
            return {
                "type": "assistant_text",
                "session_id": session_id,
                "content": event.content,
                **({"observation_only": True} if event.text_purpose == "child"
                   and not (event.runtime_metadata or {}).get("native") else {}),
                **({"tool_input": event.tool_input} if event.tool_input else {}),
                **({"runtime_metadata": event.runtime_metadata} if event.runtime_metadata else {}),
            }
        if event.type == "delivery_notice":
            return {"type": event.type, "session_id": session_id,
                    "content": event.content, "tool_input": event.tool_input}
        if event.type in {"thinking", "thinking_delta"}:
            if event.tool_input and event.tool_input.get("provider") == "antigravity-cli":
                return {"type": f"assistant_{event.type}", "session_id": session_id,
                        "content": event.content, "tool_input": event.tool_input, "runtime_metadata": event.runtime_metadata}
            return None
        if event.type == "tool_use":
            return {
                "type": "tool_use",
                "session_id": session_id,
                "tool": event.tool_name,
                "input": event.tool_input,
                "tool_use_id": event.tool_use_id,
            }
        if event.type == "tool_result":
            return {
                "type": "tool_result",
                "session_id": session_id,
                "tool_use_id": event.tool_use_id,
                "output": event.content,
                "is_error": event.is_error,
                **({"tool": event.child_tool.name} if event.child_tool else {}),
                **({"tool_input": event.tool_input} if event.tool_input else {}),
            }
        if event.type == "tool_patch":
            return {"type": "tool_patch", "session_id": session_id, "content": event.tool_patch,
                    "tool": event.tool_name, "tool_use_id": event.tool_use_id, "tool_input": event.tool_input}
        if event.type == "subagent" and event.subagent is not None:
            u = event.subagent
            return {
                "type": "subagent",
                "session_id": session_id,
                "task_id": u.task_id,
                "tool_use_id": u.tool_use_id,
                "tool_call_id": u.tool_call_id,
                "card_id": u.card_id,
                "native_thread_id": u.native_thread_id,
                "native_turn_id": u.native_turn_id,
                "parent_thread_id": u.parent_thread_id,
                "runtime_metadata": event.runtime_metadata or u.runtime_metadata,
                **_invocation_display(event),
                **({"acp_subagent_invocation": True}
                   if (event.tool_input or {}).get("acp_subagent_invocation") is True else {}),
                "status": u.status,
                "stop_reason": u.stop_reason,
                "name": u.name,
                **({"agent_path": u.agent_path} if u.agent_path else {}),
                "description": u.description,
                **({"steps": u.steps} if u.native_thread_id else {}),
                "prompt": u.prompt,
                "summary": u.summary,
                "tokens": u.tokens,
                "tool_uses": u.tool_uses,
                "duration_ms": u.duration_ms,
            }
        if event.type == "question_request":
            return {
                "type": "question_request",
                "session_id": session_id,
                "question_id": event.tool_use_id,
                "questions": (event.tool_input or {}).get("questions") or [],
            }
        if event.type == "result":
            return {
                "type": "result",
                "session_id": session_id,
                "claude_session_id": event.session_id,
                "cost": event.cost,
                "turns": event.num_turns,
                "duration_ms": event.duration_ms,
                "is_error": event.is_error,
                "content": event.content,
            }
        return None
