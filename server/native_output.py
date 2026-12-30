"""Offline dispatch of saved provider tool records to product facts."""

from collections.abc import Callable
from typing import Any

from .antigravity_output import (
    RecordedToolEffect,
    paired_file_paths,
    recorded_acp_file_paths,
    recorded_tool_effect,
)
from .codex_records import missing_summary_finals
from .codex_records import recorded_file_change_paths as recorded_file_change_paths
from .unicode_text import record_path

CLAUDE_EDIT_TOOLS = ("Edit", "Write", "NotebookEdit", "MultiEdit")
_CONTEXT_PATH_KEYS = ("path", "file_path")


def claude_edit_path_key(fields: dict[str, Any]) -> str:
    """Select the same native argument when recording, disclosing and verifying an edit."""
    if fields.get("file_path"):
        return "file_path"
    return "notebook_path" if fields.get("notebook_path") else "path"


def record_tool_paths(name: str | None, fields: dict[str, Any]) -> dict[str, Any]:
    """Retain loss information before the ordinary tool arguments become display text."""
    if name in CLAUDE_EDIT_TOOLS:
        return record_path(fields, claude_edit_path_key(fields))
    for key in _CONTEXT_PATH_KEYS:
        fields = record_path(fields, key)
    return fields


def recorded_tool_effect_reader(backend: str | None) -> Callable[[dict[str, Any]], RecordedToolEffect | None] | None:
    if backend == "antigravity-cli":
        return recorded_tool_effect
    return None


def recorded_paired_file_paths(backend: str | None, start: dict[str, Any], result: dict[str, Any]) -> set[str | None]:
    if backend == "antigravity-cli":
        return paired_file_paths(start, result)
    return set()


def recorded_context_file_paths(message: dict[str, Any]) -> list[str]:
    """Only lossless path claims can locate a file, even when an edit is unfinished."""
    name = message.get("tool_name")
    if name == "fileChange":
        return recorded_file_change_paths(message, purpose="context")
    fields = message.get("tool_input")
    if not isinstance(fields, dict):
        return []
    if "_acp" in fields or message.get("type") == "tool_result":
        return recorded_acp_file_paths(message, for_context=True)
    if message.get("type") != "tool_use" or fields.get("_octopus_lossy_path"):
        return []
    keys = (claude_edit_path_key(fields),) if name in CLAUDE_EDIT_TOOLS else _CONTEXT_PATH_KEYS
    return [path for key in keys if isinstance(path := fields.get(key), str) and path]


def missing_recorded_final_outputs(backend: str, rows: list[dict[str, Any]], *, references: set[int],
                                   attempt_id: str, root: dict[str, Any], expected: dict[str, str | None]) -> list[str]:
    if backend == "codex":
        return missing_summary_finals(rows, references=references, attempt_id=attempt_id, root=root, expected=expected)
    return list(expected)
