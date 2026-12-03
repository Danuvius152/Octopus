"""Exact runtime pairing and ordered native transcript consolidation."""

from __future__ import annotations

from typing import Any

from .models import RuntimeMetadata
from .runtime_records import ToolPatchSnapshot, ToolSourceKey

VersionedToolKey = tuple[str, str, str, ToolSourceKey]


def is_tool_opening(kind: str | None, content: Any) -> bool:
    return kind == "tool_use" or (
        kind == "tool_patch" and (isinstance(content, ToolPatchSnapshot)
                                  or isinstance(content, dict) and content.get("mode") == "snapshot")
    )


def versioned_tool_key(metadata: RuntimeMetadata | None) -> VersionedToolKey | None:
    if metadata and metadata.record and metadata.request_id and metadata.attempt_id and metadata.tool_call_id:
        return metadata.request_id, metadata.attempt_id, metadata.tool_call_id, ToolSourceKey.from_record(metadata.record)
    return None


def saved_tool_key(row: dict[str, Any]) -> tuple[Any, ...] | None:
    metadata = row.get("runtime_metadata")
    if not isinstance(metadata, dict) or not (call := metadata.get("tool_call_id")) or not isinstance(call, str):
        return None
    key = metadata.get("request_id"), metadata.get("attempt_id"), call
    if "record" not in metadata:
        return "legacy", *key
    versioned = versioned_tool_key(RuntimeMetadata.model_validate(metadata))
    assert versioned is not None
    return "versioned", *versioned


def pair_tool_records(rows: list[dict[str, Any]], *, native: bool = False) -> dict[int, int]:
    pending: dict[tuple[Any, ...], dict[str | None, int | None]] = {}
    pairs: dict[int, int] = {}
    for index, row in enumerate(rows):
        raw_id = row.get("tool_use_id") or None
        key = saved_tool_key(row) or (("native", raw_id) if native and raw_id else None)
        if native and row.get("role") == "user" and row.get("type") == "text":
            pending.clear()
        if not key:
            continue
        if is_tool_opening(row.get("type"), row.get("content")):
            starts = pending.setdefault(key, {})
            starts[raw_id] = None if raw_id in starts else index
        elif row.get("type") == "tool_result" and (unpaired := pending.get(key)):
            # Two sources can describe one call. Keep each result with its
            # own raw start and allow missing IDs only for an unambiguous pair.
            if raw_id is None and len(unpaired) > 1:
                continue
            if len(unpaired) == 1 and raw_id not in unpaired:
                old_id = next(iter(unpaired))
                if raw_id is None or old_id is None:
                    raw_id = old_id
            start = unpaired.get(raw_id)
            if start is not None:
                del unpaired[raw_id]
                pairs[start] = index
            if not unpaired:
                del pending[key]
    return pairs
