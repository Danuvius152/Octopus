"""Offline dispatch of saved provider tool records to product facts."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class RecordedToolEffect:
    kind: Literal["file_change", "read_only", "other"]
    name: str
    paths: tuple[str, ...] = ()
    command: str | None = None


def recorded_tool_effect_reader(backend: str | None) -> Callable[[dict[str, Any]], RecordedToolEffect | None] | None:
    if backend == "antigravity-cli":
        from .antigravity_output import recorded_tool_effect

        return recorded_tool_effect
    return None


def recorded_paired_file_paths(backend: str | None, start: dict[str, Any], result: dict[str, Any]) -> set[str | None]:
    if backend == "antigravity-cli":
        from .antigravity_output import paired_file_paths

        return paired_file_paths(start, result)
    return set()


def recorded_context_file_paths(message: dict[str, Any]) -> list[str]:
    from .antigravity_output import recorded_acp_file_paths

    return recorded_file_change_paths(message) or recorded_acp_file_paths(message, include_reads=True)


def recorded_file_change_paths(message: dict[str, Any], *, successful_only: bool = False) -> list[str]:
    from .codex_output import recorded_file_change_paths as read

    return read(message, successful_only=successful_only)


def missing_recorded_final_outputs(backend: str, rows: list[dict[str, Any]], *, references: set[int],
                                   attempt_id: str, root: dict[str, Any], expected: dict[str, str]) -> list[str]:
    if backend == "codex":
        from .codex_output import missing_summary_finals

        return missing_summary_finals(rows, references=references, attempt_id=attempt_id, root=root, expected=expected)
    return list(expected)
