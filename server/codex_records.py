"""Read final answers and file changes from saved Codex items."""

import hashlib
import json
from typing import Any, Literal


def _saved_source(metadata: dict[str, Any]) -> dict[str, Any]:
    record = metadata.get("record")
    if not isinstance(record, dict):
        return metadata.get("native") or {}
    source = record.get("source")
    return source if isinstance(source, dict) and source.get("kind") == "codex" else {}


def missing_summary_finals(rows: list[dict[str, Any]], *, references: set[int], attempt_id: str,
                           root: dict[str, Any], expected: dict[str, str | None]) -> list[str]:
    """Verify the saved Codex items named by the original root's summary."""
    recorded = {}
    for row in rows:
        metadata = row.get("runtime_metadata") or {}
        native = _saved_source(metadata)
        if (row["seq"] in references and metadata.get("attempt_id") == attempt_id
                and native.get("thread_id") == root["thread_id"] and native.get("turn_id") == root["turn_id"]
                and native.get("root_thread_id") == root["thread_id"] and native.get("root_turn_id") == root["turn_id"]
                and native.get("phase") == "final_answer" and row["type"] == "text" and isinstance(row.get("content"), str)):
            recorded[native.get("item_id")] = hashlib.sha256(row["content"].encode()).hexdigest()
    return [identifier for identifier, digest in expected.items() if digest is None or recorded.get(identifier) != digest]


def recorded_file_change_paths(
    message: dict[str, Any], *, purpose: Literal["disclosure", "context", "evidence"],
) -> list[str]:
    """Read saved native patch facts, including a completion without a start.

    The wire payload stays in its original tool record. Consumers never infer
    paths from model text or mistake an arbitrary tool's JSON output for a patch.
    """
    native = _saved_source(message.get("runtime_metadata") or {})
    if not native or message.get("tool_name") != "fileChange":
        return []
    if message.get("type") == "tool_use":
        params = message.get("tool_input")
    elif message.get("type") == "tool_result" and isinstance(message.get("content"), str):
        try:
            params = json.loads(message["content"])
        except (ValueError, TypeError):
            return []
    else:
        return []
    if not isinstance(params, dict):
        return []
    item = params.get("item")
    if (not isinstance(item, dict) or item.get("type") != "fileChange"
            or (params.get("threadId"), params.get("turnId"), item.get("id"))
            != (native.get("thread_id"), native.get("turn_id"), native.get("item_id"))):
        return []
    if purpose == "evidence" and (message.get("type") != "tool_result" or message.get("is_error")
                                  or item.get("status") != "completed"):
        return []
    changes = item.get("changes")
    if not isinstance(changes, list):
        return []
    paths = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        if (isinstance(change.get("path"), str) and change["path"]
                and (purpose == "disclosure" or not change.get("_octopus_lossy_path"))):
            paths.append(change["path"])
        kind = change.get("kind")
        if (isinstance(kind, dict) and kind.get("type") == "update"
                and isinstance(kind.get("move_path"), str) and kind["move_path"]
                and (purpose == "disclosure" or not kind.get("_octopus_lossy_path"))):
            paths.append(kind["move_path"])
    return paths
