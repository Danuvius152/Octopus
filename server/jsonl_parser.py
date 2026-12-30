"""Parse Claude Code JSONL session files into Octopus MessageContent format."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ConfigDict, JsonValue, TypeAdapter

from .harness.fork import is_executable_native_session_id
from .models import MessageContent, MessageRole
from .native_output import record_tool_paths
from .tool_pairs import pair_tool_records
from .unicode_text import display_json, display_text

_IMPORT_JSON = TypeAdapter(JsonValue, config=ConfigDict(strict=True, allow_inf_nan=False))


@dataclass
class SessionMetadata:
    session_id: str | None = None
    cwd: str | None = None
    first_user_message: str | None = None
    timestamp: str | None = None


@dataclass
class ParsedSession:
    metadata: SessionMetadata = field(default_factory=SessionMetadata)
    messages: list[MessageContent] = field(default_factory=list)


def _valid_block(block: object) -> bool:
    if not isinstance(block, dict) or not isinstance(kind := block.get("type"), str) or not kind:
        return False
    if kind in ("text", "thinking"):
        return isinstance(block.get(kind), str)
    if kind == "redacted_thinking":
        return isinstance(block.get("data"), str)
    if kind in ("image", "document"):
        source = block.get("source")
        if not isinstance(source, dict):
            return False
        match source.get("type"):
            case "url":
                return isinstance(source.get("url"), str) and bool(source["url"])
            case "file":
                return isinstance(source.get("file_id"), str) and bool(source["file_id"])
            case "base64":
                if not isinstance(source.get("data"), str):
                    return False
                media = source.get("media_type")
                if kind == "image":
                    return media in ("image/jpeg", "image/png", "image/gif", "image/webp")
                return media == "application/pdf"
            case "text" if kind == "document":
                return source.get("media_type") == "text/plain" and isinstance(source.get("data"), str)
            case "content" if kind == "document":
                # A document is a string or a list of text and image blocks.
                # Reject the whole document if any member is malformed.
                content = source.get("content")
                return isinstance(content, str) or (
                    isinstance(content, list) and all(
                        isinstance(part, dict) and part.get("type") in ("text", "image") and _valid_block(part)
                        for part in content
                    )
                )
        return False
    return kind in ("tool_use", "tool_result")


def _valid_browser_change(change: object) -> bool:
    match change:
        case {"type": "tab_opened", "tab_id": str()}:
            return True
        case {"type": "download_started" | "download_completed" | "download_failed", "download_id": str(), "url": str()}:
            return True
    return False


def _valid_result_part(part: object) -> bool:
    """A result can contain references and data, but not another tool operation."""
    if not isinstance(part, dict):
        return False
    match part.get("type"):
        case "text" | "image" | "document":
            return _valid_block(part)
        case "tool_reference":
            return isinstance(part.get("tool_name"), str) and bool(part["tool_name"])
        case "search_result":
            content = part.get("content")
            return (
                isinstance(part.get("title"), str) and isinstance(part.get("source"), str)
                and isinstance(content, list) and all(
                    isinstance(item, dict) and item.get("type") == "text" and _valid_block(item)
                    for item in content
                )
            )
        case "browser_state":
            tabs, changes = part.get("tabs"), part.get("state_changes", [])
            return (
                isinstance(tabs, list) and all(
                    isinstance(tab, dict) and all(isinstance(tab.get(k), str) for k in ("tab_id", "title", "url"))
                    and isinstance(tab.get("active", False), bool) for tab in tabs
                )
                and isinstance(changes, list) and all(map(_valid_browser_change, changes))
            )
    return False


def _convert_tool(data: dict[str, Any], block: dict[str, Any]) -> MessageContent | None:
    # Check one block in its list envelope before it can claim a result.
    # Import requires finite JSON and must serialize the entire message list.
    _IMPORT_JSON.validate_python([block])
    # Only a missing block field can inherit the row's identity. A broken
    # runtime key must never be paired on the provider's reusable raw ID.
    runtime = block.get("octopusRuntime", data.get("octopusRuntime"))
    if "octopusRuntime" in block or "octopusRuntime" in data:
        if (not isinstance(runtime, dict) or not all(runtime.get(k) for k in ("request_id", "attempt_id", "tool_call_id"))
                or display_json(runtime) != runtime):
            return None
    is_result = block["type"] == "tool_result"
    id_field, body_field = ("tool_use_id", "content") if is_result else ("id", "input")
    raw_id = block.get(id_field)
    if raw_id is None:
        # Without a pairing key, only accept the writer's explicit ID and body fields.
        if runtime is None and (id_field not in block or body_field not in block):
            return None
    elif not isinstance(raw_id, str) or not raw_id or display_text(raw_id) != raw_id:
        return None
    if is_result:
        if data["type"] != "user" or not isinstance(block.get("is_error", False), bool):
            return None
        # Claude can omit an empty body. Our writer emits null for the same result.
        body = block.get("content")
        if body is not None and not isinstance(body, str) and not (
            isinstance(body, list) and all(map(_valid_result_part, body))
        ):
            return None
        return MessageContent(
            role=MessageRole.tool, type="tool_result", content=display_json(body),
            tool_use_id=raw_id, is_error=block.get("is_error") or None,
            runtime_metadata=runtime,
        )
    name = block.get("name")
    if data["type"] != "assistant" or not isinstance(name, str) or not name or display_text(name) != name:
        return None
    fields = None
    if "input" in block:
        if not isinstance(block["input"], dict):
            return None
        fields = display_json(record_tool_paths(name, block["input"]))
    return MessageContent(
        role=MessageRole.assistant, type="tool_use", tool_name=name,
        tool_input=fields, tool_use_id=raw_id,
        runtime_metadata=runtime,
    )


def _convert_line(data: dict[str, Any]) -> list[MessageContent] | None:
    """Convert a single JSONL line to Octopus MessageContent list.

    None rejects the record. Valid non-display blocks still identify their session.
    """
    line_type = data.get("type")
    message = data.get("message")

    if line_type not in ("user", "assistant") or not isinstance(message, dict) or message.get("role") != line_type:
        return None
    content = message.get("content")
    if line_type == "user" and isinstance(content, str):
        return [MessageContent(role=MessageRole.user, type="text", content=display_text(content))]
    if not isinstance(content, list) or not content:
        return None

    results = []
    non_display = False
    for block in content:
        if not _valid_block(block):
            continue
        kind = block["type"]
        if kind == "text":
            results.append(MessageContent(role=MessageRole(line_type), type="text", content=display_text(block["text"])))
        elif kind in ("tool_result", "tool_use"):
            try:
                tool = _convert_tool(data, block)
            except (ValueError, RecursionError):
                # Keep valid siblings, especially user text delimiting the next turn.
                continue
            if tool is not None:
                results.append(tool)
        elif line_type == "assistant" and kind in ("thinking", "redacted_thinking"):
            non_display = True
        elif kind in ("image", "document"):
            non_display = True
    return results if results or non_display else None


def _consolidate_messages(messages: list[MessageContent]) -> list[MessageContent]:
    """Merge consecutive same-role text blocks and collapse tool call pairs.

    Produces a cleaner conversation view:
    - Consecutive assistant text messages are merged into one
    - tool_use + its matching tool_result are collapsed into a single tool_use
      with a summary (keeps the conversation readable without losing context)
    - Consecutive user text messages are merged into one
    """
    if not messages:
        return []

    pairs = pair_tool_records([msg.model_dump() for msg in messages], native=True)
    folded_results = set(pairs.values())

    consolidated: list[MessageContent] = []
    for index, msg in enumerate(messages):
        # Skip only results attached to a matching tool use below.
        if index in folded_results:
            continue

        # For tool_use, attach a content summary from its result
        if index in pairs:
            result = messages[pairs[index]]
            result_preview = None
            if result.content is not None:
                preview = str(result.content)[:200]
                if result.is_error:
                    result_preview = f"[error] {preview}"
                else:
                    result_preview = preview
            consolidated.append(msg.model_copy(update={
                "content": result_preview,
                "runtime_metadata": result.runtime_metadata or msg.runtime_metadata,
            }))
            continue

        # Merge consecutive text messages with the same role
        if (
            msg.type == "text"
            and consolidated
            and consolidated[-1].type == "text"
            and consolidated[-1].role == msg.role
        ):
            prev = consolidated[-1]
            merged = (prev.content or "") + "\n\n" + (msg.content or "")
            consolidated[-1] = MessageContent(
                role=prev.role,
                type="text",
                content=merged,
                # The merged block started when its first part did.
                created_at=prev.created_at,
            )
            continue

        consolidated.append(msg)

    return consolidated


def parse_jsonl_lines(
    lines: Iterable[str | bytes], session_id_hint: str | None = None
) -> ParsedSession:
    """Decode each record independently so a damaged line cannot hide its neighbors."""
    sessions: defaultdict[str | None, ParsedSession] = defaultdict(ParsedSession)
    counts: Counter[str] = Counter()
    for line in lines:
        if not line.strip():
            continue
        try:
            data = json.loads(line.decode("utf-8") if isinstance(line, bytes) else line)
            if not isinstance(data, dict):
                continue
            sid = data.get("sessionId")
            if sid not in (None, "") and not is_executable_native_session_id(sid):
                continue
            converted = _convert_line(data)
        except (ValueError, RecursionError):
            continue
        if converted is None:
            continue

        # Only accepted records can choose the session or supply its metadata.
        if sid:
            counts[sid] += 1
        session = sessions[sid or None]
        meta = session.metadata
        cwd, when = data.get("cwd"), data.get("timestamp")
        if not meta.cwd and isinstance(cwd, str) and cwd and display_text(cwd) == cwd:
            meta.cwd = cwd
        if isinstance(when, str) and when and display_text(when) == when:
            meta.timestamp = meta.timestamp or when
            for msg in converted:
                msg.created_at = when
        if meta.first_user_message is None:
            for msg in converted:
                if msg.role == MessageRole.user and msg.type == "text":
                    meta.first_user_message = msg.content[:200]
                    break
        session.messages.extend(converted)

    # A resumed transcript can include records from other sessions.
    primary = session_id_hint
    if primary not in counts:
        primary = counts.most_common(1)[0][0] if counts else None
    result = sessions[primary]
    result.metadata.session_id = primary
    result.messages = _consolidate_messages(result.messages)
    return result


def parse_jsonl_file(path: Path | str) -> ParsedSession:
    """Read a JSONL file and parse it into a ParsedSession."""
    path = Path(path)
    with path.open("rb") as f:
        return parse_jsonl_lines(f, session_id_hint=path.stem)
