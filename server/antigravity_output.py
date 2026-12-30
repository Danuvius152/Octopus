"""Read Antigravity's saved ACP tool evidence, including legacy path claims."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

ACP_FILE_KINDS = ("edit", "delete", "move")
ACP_PATH_ARGUMENTS = ("Path", "path", "file_path")
ACP_READ_ONLY_KINDS = ("read", "search", "think")
ACP_SUBAGENT_TOOL_NAMES = ("run_subagent", "invoke_subagent")
ACP_COMMAND_TOOLS = ("run_command", "command_status")
ACP_COMMAND_CARD_NAME = "Antigravity native command"
ACP_UNNAMED_TOOL = "ACP tool"
ACP_TOOL_TERMINAL = ("completed", "failed", "cancelled")


class AcpCommandDelta(TypedDict, total=False):
    name: str
    line: str
    target_id: str | None
    command_id: str | None
    exit_code: int | None
    completed: bool
    settled: bool


def _command_id(fields: dict[str, Any], key: str) -> str | None:
    if key not in fields:
        return None
    value = fields[key]
    return value if isinstance(value, str) and 0 < len(value) <= 1024 and "[redacted]" not in value else ""


def is_acp_command_observation(name: str, output: object) -> bool:
    return name in ACP_COMMAND_TOOLS or (
        name == ACP_UNNAMED_TOOL and isinstance(output, dict) and _command_id(output, "command_id") is not None
    )


def _command_input(value: object) -> AcpCommandDelta:
    fields = value if isinstance(value, dict) else {}
    line = fields.get("CommandLine")
    preview = line if isinstance(line, str) else ""
    if len(preview) > 256:
        preview = preview[:255] + "…"
    return {"line": preview, "target_id": _command_id(fields, "CommandId")}


def acp_command_delta(kind: str, name: object, content: object, inputs: object, is_error: object) -> AcpCommandDelta:
    """Project just the ACP fields needed to prove a command from saved calls."""
    if kind == "tool_use":
        return {**_command_input(inputs), "name": name if name in (*ACP_COMMAND_TOOLS, ACP_UNNAMED_TOOL) else ""}
    if kind == "tool_result":
        metadata = inputs.get("_acp") if isinstance(inputs, dict) else None
        status = metadata.get("status") if isinstance(metadata, dict) else None
        return {"completed": is_error is False and status == "completed", "settled": status in ACP_TOOL_TERMINAL}
    delta: AcpCommandDelta = {}
    if kind == "tool_patch" and isinstance(content, dict):
        if "name" in content:
            patched_name = content["name"]
            delta["name"] = patched_name if patched_name in (*ACP_COMMAND_TOOLS, ACP_UNNAMED_TOOL) else ""
        if "raw_input" in content:
            delta.update(_command_input(content["raw_input"]))
        if "raw_output" in content:
            fields = content["raw_output"] if isinstance(content["raw_output"], dict) else {}
            exit_code = fields.get("exit_code")
            if "command_id" in fields:
                delta["command_id"] = _command_id(fields, "command_id")
            delta["exit_code"] = exit_code if type(exit_code) is int and -(2**31) <= exit_code < 2**31 else None
    return delta


@dataclass
class AcpCommandCall:
    """Only committed tool openings, patches and settlements advance this call."""

    name: str = ""
    line: str = ""
    target_id: str | None = None
    command_id: str | None = None
    exit_code: int | None = None
    completed: bool = False
    settled: bool = False
    launch_id: str | None = None
    # The v1 card projection above keeps the display fields. Retirement
    # evidence below only consumes output under a command's own tool name.
    launch_observed: bool = False
    observed_launch_id: str | None = None
    launch_conflict: bool = False
    proof_id: str | None = None
    proof_target: str | None = None
    proof_exit_code: int | None = None
    proof_completed: bool = False

    def apply(self, delta: AcpCommandDelta) -> None:
        previous = self.name
        self.name = delta.get("name", self.name)
        self.line = delta.get("line", self.line)
        self.target_id = delta.get("target_id", self.target_id)
        self.command_id = delta.get("command_id", self.command_id)
        self.exit_code = delta.get("exit_code", self.exit_code)
        self.completed = delta.get("completed", self.completed)
        self.settled = delta.get("settled", self.settled)
        if self.name == "run_command" and self.command_id and self.launch_id is None:
            self.launch_id = self.command_id
        same_launch = previous in ("run_command", ACP_UNNAMED_TOOL) and self.name in ("run_command", ACP_UNNAMED_TOOL)
        if self.name != previous and not same_launch:
            self.proof_id = self.proof_target = None
            self.proof_exit_code = None
            self.proof_completed = False
        if self.name not in (*ACP_COMMAND_TOOLS, ACP_UNNAMED_TOOL):
            return
        if self.name == "command_status":
            target = delta.get("target_id", self.proof_target)
            reported = delta.get("command_id", self.proof_id)
            if (target != self.proof_target and (self.proof_target is not None or target != self.proof_id)
                    or self.proof_id is not None and reported != self.proof_id):
                # A replacement target cannot inherit the previous query's reply.
                self.proof_id = None
                self.proof_exit_code = None
                self.proof_completed = False
        self.proof_id = delta.get("command_id", self.proof_id)
        self.proof_target = delta.get("target_id", self.proof_target)
        self.proof_exit_code = delta.get("exit_code", self.proof_exit_code)
        self.proof_completed = delta.get("completed", self.proof_completed)
        if self.name == "run_command" or self.name == ACP_UNNAMED_TOOL and self.proof_id is not None:
            self.launch_observed = True
            if self.proof_id is not None:
                self.launch_conflict |= not self.proof_id or self.observed_launch_id not in (None, self.proof_id)
                self.observed_launch_id = self.observed_launch_id or self.proof_id

    def could_launch(self, command_id: str) -> bool:
        return self.name == ACP_UNNAMED_TOOL or (
            self.name == "run_command" and self.launch_id in (None, command_id)
        )

    @property
    def may_have_launched(self) -> bool:
        return self.launch_observed

    def identity(self, bound: str | None) -> str | None:
        if self.name not in ACP_COMMAND_TOOLS:
            return None
        target = self.target_id if self.name == "command_status" else None
        candidate = bound or self.command_id or (target if self.completed else None)
        if not candidate or self.command_id not in (None, candidate) or target not in (None, candidate):
            return None
        return candidate

    @property
    def disposition(self) -> int | None:
        return self.exit_code if self.completed else None

    def proves_exit(self, command_id: str | None) -> bool:
        if not self.proof_completed or self.proof_exit_code is None or self.launch_conflict:
            return False
        if self.name == "command_status":
            return (command_id is not None and self.proof_id in (None, command_id)
                    and self.proof_target in (None, command_id) and command_id in (self.proof_id, self.proof_target)
                    and (not self.launch_observed or command_id == self.observed_launch_id))
        if self.name == "run_command" or self.name == ACP_UNNAMED_TOOL and self.proof_id is not None:
            return self.proof_id == command_id and self.observed_launch_id == command_id
        return False

    @property
    def description(self) -> str:
        return self.line if self.name == "run_command" else ""


@dataclass(frozen=True)
class AcpCommandOrder:
    """Original call openings that can share one proved command identity."""

    anchor_opening: int
    launch_opening: int | None = None

    @property
    def query_boundary(self) -> int:
        return self.launch_opening if self.launch_opening is not None else self.anchor_opening

    def accepts(self, name: str, opening: int) -> bool:
        if name == "run_command":
            return self.launch_opening is None and opening < self.anchor_opening
        return name == "command_status" and (self.launch_opening is None or opening > self.launch_opening)

    def include(self, name: str, opening: int) -> AcpCommandOrder:
        if self.launch_opening is not None:
            return self
        if name == "run_command":
            return AcpCommandOrder(self.anchor_opening, opening)
        return AcpCommandOrder(min(self.anchor_opening, opening))


def query_has_competing_launch(
    launches: Iterable[tuple[int, AcpCommandCall]],
    command_id: str,
    query_opening: int,
    launch_opening: int | None,
) -> bool:
    lower = launch_opening if launch_opening is not None else -1
    return any(lower < opening < query_opening and call.could_launch(command_id) for opening, call in launches)


def is_acp_subagent_invocation(tool_name: object) -> bool:
    return tool_name in ACP_SUBAGENT_TOOL_NAMES


def acp_file_path_groups(fields: dict[str, Any]) -> tuple[tuple[str | None, ...], tuple[str | None, ...]]:
    """Read path claims only from ACP locations and diff blocks."""
    def path(item: Any) -> str | None:
        value = item.get("path") if isinstance(item, dict) else None
        return value if isinstance(value, str) and value else None

    locations = fields.get("locations", [])
    content = fields.get("content", [])
    return (
        tuple(map(path, locations)) if isinstance(locations, list) else (None,),
        tuple(path(item) for item in content if isinstance(item, dict) and item.get("type") == "diff")
        if isinstance(content, list) else (None,),
    )


def recorded_acp_tool_metadata(message: dict[str, Any]) -> dict[str, Any]:
    tool_input = message.get("tool_input")
    if not isinstance(tool_input, dict):
        return {}
    value = tool_input.get("_acp")
    if isinstance(value, dict):
        return value
    if message.get("type") == "tool_result":
        # Earlier ACP tool results stored these fields directly. They can
        # disclose paths but lack authoritative producer observations.
        return {key: tool_input[key] for key in ("kind", "locations", "content") if key in tool_input}
    return {}


def recorded_acp_file_paths(message: dict[str, Any], *, for_context: bool = False) -> list[str]:
    """Expose ACP path claims for disclosure and optional read context."""
    fields = recorded_acp_tool_metadata(message)
    kind = fields.get("kind")
    if for_context and fields.get("ambiguous_paths"):
        return []
    paths: list[str] = []
    if kind in ACP_FILE_KINDS or (for_context and kind == "read"):
        locations, diffs = acp_file_path_groups(fields)
        observed = fields.get("observed_paths")
        if isinstance(observed, list):
            paths.extend(path for path in observed if isinstance(path, str) and path)
        paths.extend(path for path in (*locations, *diffs) if path is not None)
    elif not for_context:
        return []
    # An opening can provide a location hint before the tool declares its kind.
    if not paths and message.get("type") == "tool_use":
        raw = message["tool_input"]
        if for_context and raw.get("_octopus_lossy_path"):
            return []
        paths.extend(raw[key] for key in ACP_PATH_ARGUMENTS
                     if isinstance(raw.get(key), str) and raw[key])
    return list(dict.fromkeys(paths))


@dataclass(frozen=True)
class RecordedToolEffect:
    kind: Literal["file_change", "read_only", "other"]
    name: str
    paths: tuple[str, ...] = ()
    command: str | None = None


def recorded_tool_effect(message: dict[str, Any]) -> RecordedToolEffect | None:
    kind = recorded_acp_tool_metadata(message).get("kind")
    name = message.get("tool_name") or ""
    if kind in ACP_READ_ONLY_KINDS:
        return RecordedToolEffect("read_only", name)
    if kind in ACP_FILE_KINDS:
        return RecordedToolEffect("file_change", name or "ACP file tool", tuple(recorded_acp_file_paths(message)))
    if name.startswith("mcp__"):
        return None
    fields = message.get("tool_input")
    command = fields.get("CommandLine") if isinstance(fields, dict) and (kind == "execute" or name == "run_command") else None
    return RecordedToolEffect("other", name, command=command if isinstance(command, str) else None)


def paired_file_paths(start: dict[str, Any], result: dict[str, Any]) -> set[str | None]:
    opening, terminal = recorded_acp_tool_metadata(start), recorded_acp_tool_metadata(result)
    if (opening.get("kind") not in ACP_FILE_KINDS or opening["kind"] != terminal.get("kind")
            or terminal.get("status") != "completed" or result.get("is_error") is not False):
        return set()
    for row in (start, result):
        name = row.get("tool_name") or ""
        if name in ("run_command", "call_mcp_tool") or name.startswith("mcp__"):
            return set()
    for metadata in (opening, terminal):
        if metadata.get("version") != 1 or metadata.get("ambiguous_paths") is not False:
            return set()
    # Compare before normalization. Conflicting claims grant no file authority.
    groups = [set(group) for metadata in (opening, terminal) for group in acp_file_path_groups(metadata) if group]
    return groups[0] if groups and all(group == groups[0] for group in groups[1:]) else set()
