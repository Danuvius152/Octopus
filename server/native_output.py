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


def recorded_tool_effect_reader(backend: str | None) -> Callable[[dict[str, Any]], RecordedToolEffect | None] | None:
    if backend == "antigravity-cli":
        return recorded_tool_effect
    return None


def recorded_paired_file_paths(backend: str | None, start: dict[str, Any], result: dict[str, Any]) -> set[str | None]:
    if backend == "antigravity-cli":
        return paired_file_paths(start, result)
    return set()


def recorded_context_file_paths(message: dict[str, Any]) -> list[str]:
    return recorded_file_change_paths(message) or recorded_acp_file_paths(message, include_reads=True)


def missing_recorded_final_outputs(backend: str, rows: list[dict[str, Any]], *, references: set[int],
                                   attempt_id: str, root: dict[str, Any], expected: dict[str, str]) -> list[str]:
    if backend == "codex":
        return missing_summary_finals(rows, references=references, attempt_id=attempt_id, root=root, expected=expected)
    return list(expected)
