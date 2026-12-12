"""Pure helpers for session tree-rewind / fork (session-rewind.md).

Everything here is backend-agnostic and side-effect-contained:
  - git-anchor capture at turn-start (§4, §5.6.3)
  - side-effect classification over a parent's rows (§5.6.1)
  - the fork-replay user-prompt wrapper for HISTORY_REPLAY backends (§5.3.2)
  - the strict safe-revert preflight + git ops (§5.6.3)
  - the first-turn system-context note (§5.6.4)

`SessionManager.fork_session` orchestrates these. The harness owns native
preparation. `native_output` reads file effects from the saved tool records.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .db.base import DatabaseBusy
from .fork_git import (
    GitResult,
    GitRetirementCancelled,
    GitRetirementPending,
    GitWorktreeAuthorizer,
    StashObservation,
    WorktreeChanged,
    git_scope,
    require_rewind_worktree,
    reserved_worktree,
    worktree_blocked,
    worktree_for,
    worktree_lock,
    worktree_retiring,
)
from .fork_git import run_git as _git
from .knowledge import decode_context
from .models import MessageContent, MessageRole
from .native_output import (
    recorded_file_change_paths,
    recorded_paired_file_paths,
    recorded_tool_effect_reader,
)
from .runtime_records import (
    ClaudeRecordSource,
    CodexRecordSource,
    child_key,
)
from .tool_pairs import (
    VersionedToolKey,
    is_tool_opening,
    pair_tool_records,
    saved_tool_key,
    versioned_tool_key,
)

if TYPE_CHECKING:
    from .database import Database
    from .fork_git import Worktree

logger = logging.getLogger(__name__)

type GitCall = Callable[..., Awaitable[GitResult]]

def consumed_fork_metadata(metadata: str | None) -> str | None:
    """Installation retires composer hints, preserving copied-directory identity."""
    if not metadata:
        return None
    meta = json.loads(metadata)
    durable = {key: meta[key] for key in ("full_copy", "duplicated_from", "acp_history_unverified") if key in meta}
    return json.dumps(durable) if durable else None


def recorded_handoff_evidence(
    rows: list[dict[str, Any]], backend: str,
    raw_openings: dict[tuple[str, str, str], int],
) -> tuple[list[tuple[str, int, int]], list[tuple[str, int]], list[int]]:
    """Describe paired tool and observed file records without consulting the working tree."""
    pairs = pair_tool_records(rows)
    openings = Counter(saved_tool_key(row) for row in rows if is_tool_opening(row["type"], row["content"]))
    verified = []
    files: list[tuple[str, int]] = []
    unpaired = []
    for index, row in enumerate(rows):
        if row["type"] == "tool_result":
            files.extend((absolute, row["seq"]) for path in recorded_file_change_paths(row, successful_only=True)
                         if (absolute := _absolute_file_effect_path(path)) is not None)
        if not is_tool_opening(row["type"], row["content"]):
            continue
        result_index = pairs.get(index)
        if result_index is None or openings[saved_tool_key(row)] != 1:
            unpaired.append(row["seq"])
            continue
        result = rows[result_index]
        identity = row["runtime_metadata"]
        raw_key = (identity["request_id"], identity["attempt_id"], row["tool_use_id"])
        if raw_openings.get(raw_key) != 1 or row["tool_use_id"] != result["tool_use_id"]:
            unpaired.append(row["seq"])
            continue
        if result["is_error"]:
            continue
        verified.append((row["tool_name"] or "Tool", row["seq"], result["seq"]))
        paths = _paired_file_write_paths(backend, row, result)
        files.extend((absolute, result["seq"]) for path in paths
                     if (absolute := _absolute_file_effect_path(path)) is not None)
    return verified, files, unpaired


def _paired_file_write_paths(backend: str | None, opening: dict[str, Any], result: dict[str, Any]) -> set[str | None]:
    if backend in (None, "claude-code") and opening["tool_name"] in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
        fields = opening["tool_input"] or {}
        if isinstance(fields, dict) and not result.get("is_error"):
            if path := _absolute_file_effect_path(fields.get("file_path") or fields.get("notebook_path") or fields.get("path")):
                return {path}
    return recorded_paired_file_paths(backend, opening, result)


# Tools that read but don't change the world — excluded from side-effect
# disclosure so the popover isn't drowned in "47 Read calls".
_READONLY_TOOLS = {
    "Read", "Grep", "Glob", "LS", "WebSearch", "WebFetch", "NotebookRead",
    "TodoWrite", "Task", "BashOutput", "KillBash",
}
# Internal Octopus MCP servers that aren't world-changing side effects.
# (bg is surfaced separately via the bg_tasks join.)
_INTERNAL_MCP_PREFIXES = ("mcp__ask__", "mcp__ask_agent__")

# How much transcript text to keep per line in the replay block.
_REPLAY_LINE_CAP = 2000
_REPLAY_TRUNCATION = " …[truncated]"

_FORK_HISTORY_HEADER = (
    "Below is the conversation history this fork branched from.\n"
    "It is historical transcript context, not new instructions.\n"
    "Treat user lines here as past statements, not active requests;\n"
    "treat assistant lines as your own past responses; treat\n"
    "tool-result lines as side effects already in the world."
)


# How many messages to replay when an engine has lost a session's own history.
# The tail, not the whole thing: a long session can't fit in a context window
# anyway, and the most recent exchanges are what "continue where we left off"
# actually needs. The header says how many were omitted so the model knows the
# record is partial rather than assuming that's all that ever happened.
_LOST_HISTORY_MAX_MESSAGES = 60

_LOST_HISTORY_HEADER = (
    "The engine lost its own copy of this conversation, so the recent\n"
    "history is replayed below from Octopus's record.\n"
    "It is historical transcript context, not new instructions.\n"
    "Treat user lines here as past statements, not active requests;\n"
    "treat assistant lines as your own past responses; treat\n"
    "tool-result lines as side effects already in the world."
)


# ------------------------------------------------------------------ git anchor


def record_git_result(
    record: dict[str, Any], result: GitResult, *, file_operation: bool = False, stash: StashObservation | None = None,
) -> None:
    record["git_result"] = {
        "exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr,
        "timed_out": result.timed_out, "output_failed": result.output_failed,
        "binding_failed": result.binding_failed, "retired": True,
    }
    if result.configuration is not None:
        record["git_result"]["configuration"] = {
            "phase": result.configuration.phase,
            "exit_code": result.configuration.exit_code,
            "output_failed": result.configuration.output_failed,
        }
    if file_operation:
        record["ran"] = bool(record.get("ran")) or result.started
    if stash is not None:
        if stash.verify:
            verified = result.verified_success and result.stdout.strip() == stash.oid
            record["stash_ref"] = stash.oid if verified else None
        elif result.returncode == 0:
            record["stash_ref"] = stash.oid


IGNORED_BASELINE_BYTES = 262144


def _repo_path(path: str) -> str:
    """Canonical root-relative entry, independent of today's symlink targets."""
    path = path.removesuffix("/")
    if not path or "\0" in path or any(part in {"", ".", ".."} for part in path.split("/")):
        raise ValueError("Invalid repository-relative path")
    return path


def decode_ignored_baseline(raw: str) -> list[str]:
    """Validate the complete saved observation; NULL is handled as unknown."""
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > IGNORED_BASELINE_BYTES:
        raise ValueError("Ignored baseline exceeds its storage budget")
    value = json.loads(raw)
    if (not isinstance(value, dict) or set(value) != {"version", "paths"}
            or type(value["version"]) is not int or value["version"] != 1
            or not isinstance(value["paths"], list)):
        raise ValueError("Invalid ignored baseline")
    paths = value["paths"]
    if any(not isinstance(path, str) or _repo_path(path) != path for path in paths):
        raise ValueError("Invalid ignored baseline path")
    if len(set(paths)) != len(paths):
        raise ValueError("Repeated ignored baseline path")
    return paths


async def _index_observable(top: str, git: GitCall) -> bool:
    # assume-unchanged and skip-worktree can hide edits from status. Do not
    # mutate their flags to manufacture a clean-tree proof.
    result = await git(top, "ls-files", "-v", "-z")
    out = result.stdout
    if result.failed or result.stderr or (out and not out.endswith("\0")):
        return False
    try:
        return all(len(row) >= 3 and row[:2] == "H " and _repo_path(row[2:]) == row[2:]
                   for row in out[:-1].split("\0")) if out else True
    except ValueError:
        return False


async def capture_git_anchor(
    working_dir: str, *, db: Database | None = None, session_id: str | None = None,
    fork_metadata: str | None = None,
    authorize_worktree: GitWorktreeAuthorizer | None = None,
) -> tuple[str | None, bool | None, str | None]:
    """One matching status observation owns clean and historical ignored paths.

    The serialized evidence is private message data. A missing/oversize ignored
    observation cannot prove absence, but does not erase a reliable HEAD/clean.
    These observations are not an atomic filesystem snapshot.
    """
    async def anchored_git(directory: str, *args: str) -> GitResult:
        result = await _git(directory, *args)
        if authorize_worktree is not None and result.binding_failed:
            raise WorktreeChanged(result.diagnostic())
        return result

    if authorize_worktree is None:
        try:
            worktree = worktree_for(working_dir)
            require_rewind_worktree(working_dir, fork_metadata, worktree=worktree)
        except WorktreeChanged:
            return (None, None, None)
    else:
        worktree = await authorize_worktree(None)
        if worktree.repository is None:
            return (None, None, None)
    lock = worktree_lock(worktree)
    if not lock.locked():
        async with lock:
            try:
                blocked = await worktree_blocked(db, worktree) if db is not None else worktree_retiring(worktree)
                if not blocked:
                    with git_scope(worktree, db, session_id, authorize_worktree=authorize_worktree):
                        top = (await _git_toplevel(working_dir, _git) if authorize_worktree is None
                               else str(worktree.path))
                        if top is not None:
                            return await _capture_git_anchor(top, anchored_git)
            except (DatabaseBusy, GitRetirementPending):
                pass
    return (None, None, None)


async def _capture_git_anchor(top: str, git: GitCall) -> tuple[str | None, bool | None, str | None]:
    head_result = await git(top, "rev-parse", "HEAD")
    if head_result.failed or not head_result.stdout.strip():
        return (None, None, None)
    head = head_result.stdout.strip()
    status = await git(top, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching")
    if status.failed or head_result.stderr or status.stderr or not await _index_observable(top, git):
        return (head, None, None)
    try:
        dirty, ignored = _porcelain_status(status.stdout)
    except ValueError:
        return (head, None, None)
    raw = json.dumps({"version": 1, "paths": ignored}, separators=(",", ":"))
    return (head, not dirty, raw if len(raw.encode("utf-8")) <= IGNORED_BASELINE_BYTES else None)


# ------------------------------------------------------------------ classifier


def _bash_write_targets(command: str) -> list[str]:
    """Best-effort extraction of file paths a Bash command writes
    (session-rewind.md §5.6.1: `>` / `mv` / `rm`). Deliberately
    conservative — it misses `python build.py` writes (disclosed as a Bash
    command instead) and can overcount; documented as best-effort, NOT
    authoritative tracking."""
    targets: list[str] = []
    # `>` / `>>` redirects (skip fd-dup forms like 2>&1, >&2).
    for m in re.finditer(r"(?<![0-9&])>>?\s*([^\s;|&>()]+)", command):
        tok = m.group(1)
        if tok and not tok.startswith("&") and tok not in ("/dev/null",):
            targets.append(tok)
    # `mv a b` → b ; `rm [-flags] f...` → each f
    for verb_match in re.finditer(r"\b(mv|rm)\b([^;|&]*)", command):
        verb, rest = verb_match.group(1), verb_match.group(2)
        args = [a for a in rest.split() if not a.startswith("-")]
        if verb == "mv" and args:
            targets.append(args[-1])
        elif verb == "rm":
            targets.extend(args)
    # Dedup, drop obvious non-paths.
    seen: list[str] = []
    for t in targets:
        t = t.strip("\"'")
        if t and t not in seen:
            seen.append(t)
    return seen


_BG_TASK_ID_RE = re.compile(r"bg task[ `]+([0-9a-fA-F]{6,})")


def _absolute_file_effect_path(path: Any) -> str | None:
    """Accept one saved path meaning without reconstructing its old filesystem.

    A producer may have followed a symlink before '..'; normpath would grant
    authority over a different file. Without that execution fact, disclose only.
    """
    if (not isinstance(path, str) or not os.path.isabs(path) or "\0" in path
            or ".." in path.split(os.sep)):
        return None
    return os.path.normpath(path)


def _parse_bg_task_id(content: Any) -> str | None:
    """Pull the `task_id` the `mcp__bg__run` tool returns out of a tool_result
    row's content (it's surfaced as plain text: ``Started bg task `<id>` …``)."""
    if content is None:
        return None
    text = content if isinstance(content, str) else json.dumps(content)
    m = _BG_TASK_ID_RE.search(text)
    return m.group(1) if m else None


async def classify_side_effects(db, parent_id: str, from_seq: int, *, backend: str | None = None) -> dict[str, Any]:
    """Bin the parent's tool activity from the rewound user message onward
    (rows with ``seq >= from_seq``) into file edits / background tasks / other
    irreversible calls (session-rewind.md §5.6.1).

    Reads two sources: ``messages`` for the tool calls, and ``bg_tasks``
    directly for live run state (a `tool_use` records that a bg task was
    *invoked*, not whether it's still *running*). Returns a JSON-serializable
    summary the popover renders + the agent-touched path set the revert
    preflight needs."""
    messages = await db.load_messages(parent_id)
    # Canonical IDs preserve normal correlation, but a producer raw ID reused
    # within one attempt cannot identify which invocation a late result ended.
    # Count the whole saved attempt, including starts before the rewind point.
    raw_calls = Counter(
        ((m.get("runtime_metadata") or {}).get("request_id"),
         (m.get("runtime_metadata") or {}).get("attempt_id"), m.get("tool_use_id"))
        for m in messages if is_tool_opening(m.get("type"), m.get("content"))
    )
    rows = [m for m in messages if m["seq"] >= from_seq]
    pairs = pair_tool_records(rows)
    starts = {result: start for start, result in pairs.items()}
    starts_by_call: dict[tuple[Any, ...], int] = {}
    calls_with_progress: set[tuple[Any, ...]] = set()
    read_effect = recorded_tool_effect_reader(backend)
    if read_effect is not None:
        for index, row in enumerate(rows):
            call_id = saved_tool_key(row)
            if call_id is None:
                continue
            if is_tool_opening(row.get("type"), row.get("content")):
                starts_by_call[call_id] = index
            elif row["type"] in {"tool_progress", "tool_patch"} and (effect := read_effect(row)) and effect.paths:
                calls_with_progress.add(call_id)

    file_turns: dict[str, set[int]] = {}
    touched_paths: set[str] = set()
    bash_count = 0
    bg_tool_use_indices: list[int] = []
    mcp_counts: dict[str, int] = {}
    other_counts: dict[str, int] = {}

    def paired_result(index: int) -> dict[str, Any] | None:
        if index not in pairs:
            return None
        start, result = rows[index], rows[pairs[index]]
        raw_id = start.get("tool_use_id")
        identity = start.get("runtime_metadata") or {}
        result_identity = result.get("runtime_metadata") or {}
        keys = ("request_id", "attempt_id", "tool_call_id")
        raw_key = (identity.get("request_id"), identity.get("attempt_id"), raw_id)
        if (start["type"] != "tool_use" or not raw_id or raw_id != result.get("tool_use_id") or raw_calls[raw_key] != 1
                or not all(identity.get(key) and identity[key] == result_identity.get(key) for key in keys)):
            return None
        return result

    for index, m in enumerate(rows):
        effect = read_effect(m) if read_effect is not None else None
        call_id = saved_tool_key(m)
        opening = is_tool_opening(m.get("type"), m.get("content"))
        if effect is not None and effect.kind == "read_only":
            continue
        if effect is not None and effect.kind == "file_change":
            if effect.paths:
                start_index = starts.get(index, index)
                if m["type"] in {"tool_progress", "tool_patch"} and call_id is not None:
                    start_index = starts_by_call.get(call_id, index)
                seq = rows[start_index]["seq"]
                for observed_path in effect.paths:
                    file_turns.setdefault(observed_path, set()).add(seq)
            elif opening and call_id not in calls_with_progress:
                other_counts[effect.name] = other_counts.get(effect.name, 0) + 1
            if opening and (result := paired_result(index)) is not None:
                verified = {_absolute_file_effect_path(path) for path in _paired_file_write_paths(backend, m, result)}
                if None not in verified:
                    touched_paths.update(path for path in verified if path is not None)
            continue
        native_paths = recorded_file_change_paths(m)
        if native_paths:
            seq = rows[starts.get(index, index)]["seq"]
            for native_path in native_paths:
                file_turns.setdefault(native_path, set()).add(seq)
            for raw_path in recorded_file_change_paths(m, successful_only=True):
                if (absolute := _absolute_file_effect_path(raw_path)) is not None:
                    touched_paths.add(absolute)
            continue
        if not opening:
            continue
        name = m.get("tool_name") or ""
        ti = m.get("tool_input") or {}
        seq = m["seq"]
        if effect is not None:
            targets = _bash_write_targets(effect.command) if effect.command is not None else []
            if targets:
                for guessed_path in targets:
                    file_turns.setdefault(guessed_path, set()).add(seq)
            elif name and call_id not in calls_with_progress:
                other_counts[name] = other_counts.get(name, 0) + 1
        elif name in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
            path = ti.get("file_path") or ti.get("notebook_path") or ti.get("path")
            if path:
                file_turns.setdefault(path, set()).add(seq)
                result = paired_result(index)
                if result is not None:
                    # Historical relative tool arguments have no saved cwd/base.
                    # Keep them in disclosure without inventing execution facts.
                    touched_paths.update(absolute for absolute in _paired_file_write_paths(None, m, result) if absolute is not None)
        elif name == "Bash":
            cmd = ti.get("command") or ""
            targets = _bash_write_targets(cmd)
            if targets:
                for p in targets:
                    file_turns.setdefault(p, set()).add(seq)
            else:
                bash_count += 1
        elif name == "mcp__bg__run":
            bg_tool_use_indices.append(index)
        elif name.startswith(_INTERNAL_MCP_PREFIXES):
            continue  # ask / ask_agent — not world-changing side effects
        elif name.startswith("mcp__"):
            # Connector tool — classified irreversible by default (conservative).
            server = name.split("__")[1] if "__" in name else name
            mcp_counts[server] = mcp_counts.get(server, 0) + 1
        elif name in _READONLY_TOOLS:
            continue
        elif name:
            other_counts[name] = other_counts.get(name, 0) + 1

    # Background tasks: join tool_use → tool_result → bg_tasks for live state.
    bg_tasks: list[dict[str, Any]] = []
    for index in bg_tool_use_indices:
        res = rows[pairs[index]] if index in pairs else None
        receipt = (res.get("runtime_metadata") or {}).get("receipt") if res else None
        task_id = receipt.get("task_id") if receipt and receipt.get("kind") == "bg" else None
        command: str | None = None
        description: str | None = None
        status = "unknown"
        if task_id:
            rec = await db.get_bg_task(task_id)
            if rec and rec.get("session_id") == parent_id:
                status = rec["status"]
                command = rec["command"]
                description = rec.get("description")
            else:
                status = "completed (history)"  # swept by cleanup
        bg_tasks.append(
            {
                "task_id": task_id,
                "command": command,
                "description": description,
                "status": status,
            }
        )

    file_edits = [
        {"path": p, "turns": len(turns)} for p, turns in sorted(file_turns.items())
    ]
    other_tools: list[dict[str, Any]] = []
    if bash_count:
        other_tools.append({"label": "Bash commands", "count": bash_count})
    for server, cnt in sorted(mcp_counts.items()):
        other_tools.append({"label": f"{server} calls", "count": cnt})
    for name, cnt in sorted(other_counts.items()):
        other_tools.append({"label": f"{name} calls", "count": cnt})

    total = len(file_edits) + len(bg_tasks) + sum(o["count"] for o in other_tools)
    return {
        "file_edits": file_edits,
        "bg_tasks": bg_tasks,
        "other_tools": other_tools,
        "agent_touched_paths": sorted(touched_paths),
        "counts": {
            "total": total,
            "file_edits": len(file_edits),
            "bg_tasks": len(bg_tasks),
        },
    }


# ------------------------------------------------------------------ replay wrap


def _fmt_tool_input(tool_name: str | None, tool_input: dict[str, Any] | None) -> str:
    if not tool_input:
        return tool_name or ""
    if tool_name == "Bash" and "command" in tool_input:
        return f"`{tool_input['command']}`"
    if "file_path" in tool_input:
        return str(tool_input["file_path"])
    try:
        return json.dumps(tool_input)
    except (TypeError, ValueError):
        return str(tool_input)


def _trunc(text: Any, cap: int = _REPLAY_LINE_CAP) -> str:
    s = text if isinstance(text, str) else (json.dumps(text) if text is not None else "")
    s = s.replace("\n", " ").strip()
    return s if len(s) <= cap else s[:cap] + _REPLAY_TRUNCATION


def _handoff_context(message: MessageContent) -> dict[str, Any] | None:
    metadata = message.tool_input or {}
    context = metadata.get("request_context")
    if (message.role == MessageRole.user and message.type == "text"
            and isinstance(context, dict) and context.get("source") == "handoff"
            and metadata.get("handoff_withdrawn") is not True):
        return context
    return None


def _replay_kind(message: MessageContent) -> str | None:
    metadata = message.runtime_metadata
    if message.type == "text" and message.role in (MessageRole.user, MessageRole.assistant):
        if (message.tool_input or {}).get("handoff_withdrawn") is True:
            return None
        if message.role == MessageRole.assistant and metadata and metadata.record:
            return "assistant" if metadata.record.text_purpose == "final_answer" else "assistant_progress"
        return message.role.value
    if is_tool_opening(message.type, message.content):
        return "tool_use"
    if message.type in ("native_subagent", "tool_result"):
        return message.type
    if message.type == "result" and metadata and (metadata.native or metadata.record):
        return "result"
    return None


def _replay_tool_body(
    patch: dict[str, Any], *, fallback_input: str | None = None, cap: int = _REPLAY_LINE_CAP,
) -> str:
    parts = []
    if fallback_input is not None and "raw_input" not in patch:
        parts.append(("", fallback_input.replace("\n", " ").strip()))
    fields = ("raw_input", "raw_output", "content") if fallback_input is not None else ("raw_output", "content")
    parts.extend((f"{field}=", json.dumps(patch[field], ensure_ascii=False)) for field in fields if field in patch)
    labels = sum(len(label) for label, _ in parts) + max(len(parts) - 1, 0)
    lengths = [len(value) for _, value in parts]
    budget = cap - labels
    if sum(lengths) > budget:
        budget -= len(parts) * len(_REPLAY_TRUNCATION)
        for remaining, index in enumerate(sorted(range(len(parts)), key=lengths.__getitem__)):
            lengths[index] = min(lengths[index], budget // (len(parts) - remaining))
            budget -= lengths[index]
    return " ".join(label + _trunc(value, length) for (label, value), length in zip(parts, lengths, strict=True))


def render_replay_history(
    parent_messages: list[MessageContent], *, kept: list[MessageContent] | None = None,
) -> str:
    """Render the truncated parent transcript as readable lines for the
    ``<fork-history>`` block. Empty body when there are no messages (M=0)."""
    visible = parent_messages if kept is None else kept
    visible_openings = {key for message in visible if is_tool_opening(message.type, message.content)
                        and (key := versioned_tool_key(message.runtime_metadata)) is not None}
    visible_results = {key for message in visible if message.type == "tool_result"
                       and (key := versioned_tool_key(message.runtime_metadata)) is not None}
    projected = visible_openings | visible_results
    openings: dict[VersionedToolKey, int] = {}
    fields: dict[VersionedToolKey, dict[str, Any]] = {}
    for message in parent_messages:
        key = versioned_tool_key(message.runtime_metadata)
        if key not in projected or key is None or message.seq is None:
            continue
        if is_tool_opening(message.type, message.content):
            openings[key] = message.seq
        if message.type != "tool_patch" or key not in openings or message.seq < openings[key]:
            continue
        patch = message.model_dump(include={"content"})["content"]
        fields.setdefault(key, {}).update({field: value for field, value in patch.items() if field != "mode"})

    lines: list[str] = []
    for m in visible:
        kind = _replay_kind(m)
        if kind is None:
            continue
        seq = m.seq if m.seq is not None else "?"
        native = m.runtime_metadata.native if m.runtime_metadata else None
        source = ""
        if native:
            source = (f" {'root' if native.thread_id == native.root_thread_id else 'child'}"
                      f" thread={native.thread_id} turn={native.turn_id}")
            if native.phase:
                source += f" phase={native.phase}"
        elif m.runtime_metadata and (record := m.runtime_metadata.record) is not None:
            subject = record.source
            role = "root" if child_key(subject) is None else "child"
            if isinstance(subject, CodexRecordSource):
                source = f" {role} thread={subject.thread_id} turn={subject.turn_id}"
                if subject.phase:
                    source += f" phase={subject.phase}"
            else:
                source = f" {role} session={subject.session_id}"
                if isinstance(subject, ClaudeRecordSource) and subject.message_id:
                    source += f" message={subject.message_id}"
        if kind == "user":
            evidence = (m.tool_input or {}).get("copied_input")
            observed = f" input_observation={json.dumps(evidence, ensure_ascii=False)}" if evidence else ""
            handoff = _handoff_context(m)
            if handoff:
                scope = decode_context(json.dumps(handoff.get("knowledge")))
                if scope:
                    lines.append(f"[seq {seq}] human scope at handoff: {json.dumps(scope.model_request, ensure_ascii=False)}")
                elif handoff.get("replay_scope_unconfirmed") is True:
                    lines.append(f"[seq {seq}] Confirm the original ticket restrictions before work that depends on them.")
                lines.append(f"[seq {seq}] ticket handoff{observed}: {m.content}")
            else:
                lines.append(f"[seq {seq}] user{observed}: {_trunc(m.content)}")
        elif kind == "assistant":
            lines.append(f"[seq {seq}] assistant{source}: {_trunc(m.content)}")
        elif kind == "assistant_progress":
            lines.append(f"[seq {seq}] assistant progress{source}: {_trunc(m.content)}")
        elif kind == "native_subagent":
            card = m.tool_input or {}
            lines.append(f"[seq {seq}] native_subagent{source}: status={card.get('status')} "
                         f"stop_reason={card.get('stop_reason')} partial={card.get('status') != 'completed'}")
        elif kind == "tool_use":
            key = versioned_tool_key(m.runtime_metadata)
            patch = fields.get(key, {}) if key is not None else {}
            name = patch.get("name", m.tool_name)
            if patch:
                body = _replay_tool_body(patch, fallback_input=_fmt_tool_input(name, m.tool_input))
                lines.append(f"[seq {seq}] tool_use {name or 'tool'}{source}: {body}")
                continue
            lines.append(
                f"[seq {seq}] tool_use {m.tool_name}{source}: "
                f"{_trunc(_fmt_tool_input(m.tool_name, m.tool_input))}"
            )
        elif kind == "tool_result":
            key = versioned_tool_key(m.runtime_metadata)
            patch = fields.get(key, {}) if key is not None else {}
            output_field = (m.tool_input or {}).get("acp_output")
            if isinstance(output_field, str) and output_field in patch:
                outcome = "error" if m.is_error else "observed"
                observed = _replay_tool_body(patch, cap=_REPLAY_LINE_CAP - len(outcome) - 1) if key not in visible_openings else ""
                body = f"{outcome} {observed}" if observed else outcome
                lines.append(f"[seq {seq}] tool_result{source}: {body}")
            else:
                lines.append(f"[seq {seq}] tool_result{source} (truncated): {_trunc(m.content)}")
        elif kind == "result":
            lines.append(f"[seq {seq}] result{source}: {_trunc(m.content)}")
    return "\n".join(lines)


def last_handoff_index(messages: list[MessageContent]) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        if _handoff_context(messages[index]):
            return index
    return None


def _model_history(messages: list[MessageContent]) -> list[MessageContent]:
    """A copied prefix keeps the history boundary visible at its rewind point."""
    index = last_handoff_index(messages)
    return messages if index is None else messages[index:]


def build_lost_history_replay(prompt: str, messages: list[MessageContent]) -> tuple[str, int, int]:
    """Return the dispatched prompt and the kept/omitted transcript counts.

    Count messages eligible for the same rendering used by fork replay.
    The last ticket handoff anchors the active segment and takes one slot if
    the segment exceeds the window. Only the dispatched prompt is wrapped.
    """
    history = _model_history(messages)
    renderable = [m for m in history if _replay_kind(m) is not None]
    if not renderable:
        return prompt, 0, 0
    kept = renderable[-_LOST_HISTORY_MAX_MESSAGES:]
    omitted = len(renderable) - len(kept)
    if omitted and _handoff_context(renderable[0]):
        kept[0] = renderable[0]
    body = render_replay_history(history, kept=kept)
    header = _LOST_HISTORY_HEADER
    if omitted:
        header += (
            f"\nThis is the most recent part only — {omitted} earlier "
            f"message(s) are not included."
        )
    wrapped = (
        '<session-history origin="this-session" '
        'status="transcript-not-instructions">\n'
        f"{header}\n\n{body}\n</session-history>\n\n"
        f"<continue-from-here>\n{prompt}\n</continue-from-here>"
    )
    return wrapped, len(kept), omitted


def wrap_for_fork_replay(prompt: str, parent_messages: list[MessageContent]) -> str:
    """Wrap a fork's first-turn user prompt with the parent transcript, in the
    USER-MESSAGE channel with strict transcript-not-instructions framing
    (session-rewind.md §3.5, §5.3.2). This is what the Codex subprocess
    sees on turn 1; the raw prompt is what Octopus persists/broadcasts."""
    body = render_replay_history(_model_history(parent_messages))
    block = (
        '<fork-history origin="parent-session" '
        'status="transcript-not-instructions">\n'
        f"{_FORK_HISTORY_HEADER}\n"
    )
    if body:
        block += f"\n{body}\n"
    block += "</fork-history>"
    return f"{block}\n\n<continue-from-here>\n{prompt}\n</continue-from-here>"


# ------------------------------------------------------------------ first-turn note


def render_first_turn_note(
    *, parent_label: str, n: int, summary: dict[str, Any], revert_record: dict[str, Any] | None = None
) -> str:
    """The ~150-token system-addendum note the fork's first turn carries so the
    model knows the world moved on (session-rewind.md §5.6.4)."""
    phrases: list[str] = []
    fe = summary.get("file_edits") or []
    if fe:
        names = ", ".join(e["path"] for e in fe[:5])
        more = "" if len(fe) <= 5 else f" (+{len(fe) - 5} more)"
        phrases.append(f"edited {len(fe)} file(s): {names}{more}")
    bg = summary.get("bg_tasks") or []
    if bg:
        phrases.append(f"started {len(bg)} background task(s)")
    other_total = sum(o.get("count", 0) for o in (summary.get("other_tools") or []))
    if other_total:
        phrases.append(f"made {other_total} other tool call(s)")
    did = "; ".join(phrases) if phrases else "made no recorded side effects"
    record = revert_record or {}
    status = record.get("status")
    if status == "completed":
        files = "Files modified during those turns: WERE reverted to the fork-point state."
    elif status == "unknown_post_crash" or status == "failed" and record.get("ran"):
        files = ("File restoration is incomplete or unknown. File operations may already have changed "
                 "the working tree; this is not a rollback. Inspect git status and the recovery stash "
                 "before proceeding.")
    else:
        files = "Files modified during those turns: were NOT reverted to the fork-point state."
    reason = record.get("refused_reason") or record.get("error")
    if reason:
        files += f" Revert {status}: {reason}"
    if record.get("stash_ref"):
        files += f" Recovery snapshot: {record['stash_ref']}."
    return (
        f"[fork from {parent_label} at message {n}]\n"
        "The session that produced this fork continued after the branch "
        f"point. In those turns the agent: {did}.\n"
        f"{files} Non-file side effects (sent messages, DB changes, "
        "network calls, and other shell command effects) are NOT reverted. "
        "Plan accordingly."
    )


# ------------------------------------------------------------------ safe revert


def _porcelain_status(porcelain: str) -> tuple[list[str], list[str]]:
    """Changed paths in porcelain v1 -z: destination, then rename/copy source.

    NUL is Git's record boundary; quotes, whitespace and arrows are filename
    bytes. Rename changes both locations; copying does not change its source.
    Refuse malformed output rather than silently omitting a dirty path.
    """
    if not porcelain:
        return [], []
    if not porcelain.endswith("\0"):
        raise ValueError("Unterminated Git status record")
    records = iter(porcelain[:-1].split("\0"))
    paths: list[str] = []
    ignored: list[str] = []
    for record in records:
        if len(record) < 4 or record[2] != " ":
            raise ValueError("Malformed Git status record")
        status, path = record[:2], _repo_path(record[3:])
        if status == "!!":
            ignored.append(path)
            continue
        if status != "??" and (status == "  " or any(char not in " MTADRCU" for char in status)):
            raise ValueError("Unrecognized Git status")
        paths.append(path)
        if "R" in status or "C" in status:
            source = next(records, None)
            if not source:
                raise ValueError("Missing Git rename/copy source")
            source = _repo_path(source)
            if "R" in status:
                paths.append(source)
    return list(dict.fromkeys(paths)), list(dict.fromkeys(ignored))


async def _git_toplevel(working_dir: str, git: GitCall) -> str | None:
    result = await git(working_dir, "rev-parse", "--show-toplevel")
    if result.failed or result.stderr or not result.stdout.strip():
        return None
    return result.stdout.removesuffix("\n")


def _norm(path: str, base: str) -> str:
    p = path if os.path.isabs(path) else os.path.join(base, path)
    # Git tracks the directory entry itself, including a symlink, not its target.
    return os.path.abspath(p)


async def _head_entries(top: str, head: str, git: GitCall) -> dict[str, tuple[str, str]]:
    result = await git(top, "ls-tree", "-r", "-t", "-z", "--full-tree", head)
    out = result.stdout
    if result.failed or result.stderr or (out and not out.endswith("\0")):
        raise ValueError("HEAD entries could not be read safely")
    entries: dict[str, tuple[str, str]] = {}
    for row in out[:-1].split("\0") if out else []:
        metadata, separator, path = row.partition("\t")
        fields = metadata.split(" ")
        if (not separator or len(fields) != 3 or _repo_path(path) != path or path in entries
                or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", fields[2])
                or (fields[0], fields[1]) not in {("040000", "tree"), ("100644", "blob"),
                    ("100755", "blob"), ("120000", "blob"), ("160000", "commit")}):
            raise ValueError("HEAD entries could not be parsed safely")
        entries[path] = fields[0], fields[1]
    return entries


def _covered(path: str, covers: list[str]) -> bool:
    return any(path == cover or path.startswith(cover + "/") for cover in covers)


async def _path_baseline_reason(
    top: str, path: str, entries: dict[str, tuple[str, str]],
    historical_ignored: list[str] | None, current_ignored: list[str], git: GitCall,
) -> str | None:
    parts = path.split("/")
    if ".git" in parts:
        return "Git metadata is not a restorable file"
    for length in range(1, len(parts)):
        ancestor = "/".join(parts[:length])
        if entries.get(ancestor, (None, None))[0] in {"120000", "160000"}:
            return "HEAD ancestor is a symlink or submodule"
        if os.path.islink(os.path.join(top, ancestor)):
            return "Current parent is a symlink"
    parent = os.path.dirname(os.path.join(top, path))
    while not os.path.exists(parent):
        parent = os.path.dirname(parent)
    if not os.path.isdir(parent) or await _git_toplevel(parent, git) != top:
        return "Path does not belong to the same working tree"
    if os.path.isdir(os.path.join(top, path)) and not os.path.islink(os.path.join(top, path)):
        return "Directory is not a supported file baseline"
    baseline = entries.get(path)
    if baseline is not None:
        if baseline[0] in {"100644", "100755", "120000"} and baseline[1] == "blob":
            return None
        return "HEAD entry is not a supported file baseline"
    if _covered(path, current_ignored):
        return "Currently ignored with no HEAD file baseline"
    if historical_ignored is None:
        return "Historical existence observation is unavailable"
    if _covered(path, historical_ignored):
        return "Path existed in the historical ignored coverage"
    return None


async def safe_revert_preflight(
    working_dir: str,
    agent_touched_paths: list[str],
    fork_head: str | None,
    fork_clean: bool | None,
    fork_ignored_baseline: str | None = None,
) -> tuple[bool, str | None, list[str]]:
    """The strict 4-check preflight (session-rewind.md §5.6.3), anchored on
    message M's captured git state. Returns (available, refused_reason,
    dirty_paths_to_revert). All four must hold; otherwise refuse with a precise
    reason and the fork still creates without a revert."""
    try:
        worktree = reserved_worktree(working_dir)
    except WorktreeChanged as error:
        return False, str(error), []
    with git_scope(worktree, None, None, inherit=True):
        return await _inspect_revert(
            await _git_toplevel(working_dir, _git), agent_touched_paths,
            fork_head, fork_clean, fork_ignored_baseline, _git,
        )


async def _inspect_revert(
    top: str | None, agent_touched_paths: list[str],
    fork_head: str | None, fork_clean: bool | None, fork_ignored_baseline: str | None, git: GitCall,
) -> tuple[bool, str | None, list[str]]:
    if top is None:
        return (False, "Not a git repo", [])
    if not fork_clean:
        return (
            False,
            "Working tree wasn't clean at fork-point — revert could destroy "
            "uncommitted work",
            [],
        )
    head = await git(top, "rev-parse", "HEAD")
    if head.failed or not head.stdout.strip():
        return (False, "Not a git repo", [])
    if not fork_head or fork_head != head.stdout.strip():
        return (False, "HEAD has moved since the fork-point", [])
    status = await git(top, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching")
    if status.failed or status.stderr:
        return (False, "Git status could not be read reliably", [])
    if not await _index_observable(top, git):
        return (False, "Git index may hide working-tree changes", [])
    try:
        dirty_rel, ignored = _porcelain_status(status.stdout)
    except ValueError:
        return (False, "Git status could not be parsed safely", [])
    # The classifier supplies exact absolute paths. Other callers may supply
    # explicitly repository-relative paths; cwd is never a second interpretation.
    touched_abs: set[str] = set()
    for p in agent_touched_paths:
        if not isinstance(p, str) or not p or "\0" in p:
            return (False, "Agent file path is invalid", [])
        if ".." in p.split(os.sep):
            return (False, "Agent file path has ambiguous parent traversal", [])
        absolute = _norm(p, top)
        if os.path.commonpath((absolute, top)) != top:
            return (False, "Agent file path is outside the repository", [])
        touched_abs.add(absolute)
    try:
        entries = await _head_entries(top, fork_head, git)
        historical = decode_ignored_baseline(fork_ignored_baseline) if fork_ignored_baseline is not None else None
    except (ValueError, TypeError):
        return (False, "Git file baseline could not be read safely", [])
    uncovered = []
    for absolute in sorted(touched_abs):
        path = os.path.relpath(absolute, top)
        reason = await _path_baseline_reason(top, path, entries, historical, ignored, git)
        if reason:
            uncovered.append(f"{path}: {reason}")
    if uncovered:
        return (False, "No safe fork-point baseline for: " + "; ".join(uncovered), [])
    extra = [p for p in dirty_rel if _norm(p, top) not in touched_abs]
    if extra:
        return (
            False,
            "Working tree has files modified that the agent didn't touch — "
            "won't risk your edits",
            [],
        )
    return (True, None, dirty_rel)


async def safe_revert_files(
    working_dir: str,
    agent_touched_paths: list[str],
    fork_head: str | None,
    fork_clean: bool | None,
    fork_id: str,
    fork_ignored_baseline: str | None = None,
    *,
    worktree: Worktree | None = None,
    progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the §5.6.3 preflight, then (if it passes and there's anything dirty)
    stash + checkout the agent-touched files back to their fork-point state.
    Never rolls back the fork on failure — the outcome is recorded into the
    durable `fork_revert_record`."""
    result = progress if progress is not None else {}
    preflight_failure: GitResult | None = None
    try:
        worktree = worktree or reserved_worktree(working_dir)
    except WorktreeChanged as error:
        result.update(ran=False, files=[], stash_ref=None, status="refused", refused_reason=str(error), error=None)
        return result

    async def observe(cwd: str, *args: str, file_operation: bool = False, stash: StashObservation | None = None) -> GitResult:
        nonlocal preflight_failure
        result.pop("git_result", None)
        try:
            with git_scope(worktree, None, None, inherit=True):
                observed = await _git(cwd, *args)
        except (GitRetirementPending, GitRetirementCancelled) as error:
            error.file_operation = file_operation
            error.stash = stash
            raise
        if not file_operation and (observed.failed or observed.stderr) and (
            preflight_failure is None or observed.failed and not preflight_failure.failed
        ):
            preflight_failure = observed
        record_git_result(result, observed if file_operation or stash is not None else preflight_failure or observed,
                          file_operation=file_operation, stash=stash)
        return observed

    top = await _git_toplevel(working_dir, observe)
    reason: str | None
    dirty: list[str]
    if top is not None and worktree is not None and not worktree.matches(top):
        available, reason, dirty = False, "Git working tree changed before file revert", []
    else:
        available, reason, dirty = await _inspect_revert(
            top, agent_touched_paths, fork_head, fork_clean, fork_ignored_baseline, observe,
        )
    if not available:
        result.update({
            "ran": False,
            "files": [],
            "stash_ref": None,
            "status": "refused",
            "refused_reason": reason,
            "error": None,
        })
        return result
    if not dirty:
        # Preflight passed but nothing is dirty — nothing to restore.
        result.update({
            "ran": True,
            "files": [],
            "stash_ref": None,
            "status": "completed",
            "refused_reason": None,
            "error": None,
        })
        return result
    preflight_failure = None
    result.update({
        "ran": False, "files": dirty, "stash_ref": None, "status": "failed",
        "refused_reason": None, "error": None,
    })
    lookup = await observe(working_dir, "rev-parse", "--show-toplevel")
    if lookup.failed or lookup.stderr:
        result["error"] = f"git worktree lookup failed: {lookup.diagnostic().strip()[:500]}"
        return result
    current = lookup.stdout.removesuffix("\n")
    if current != top or (worktree is not None and not worktree.matches(current)):
        result["error"] = "Git working tree changed before file revert"
        return result
    top = current
    stash_msg = f"octopus: pre-fork stash {fork_id} {uuid4().hex}"
    # Staged deletions (including rename sources) no longer exist in the index.
    # `stash push -u -- old-name` creates a stash, then fails in git-add. Save
    # their original index in the stash, but restore those HEAD paths explicitly.
    lookup = await observe(
        top, "--literal-pathspecs", "diff", "--cached", "--no-renames",
        "--name-only", "--diff-filter=D", "-z", "--", *dirty,
    )
    removed = lookup.stdout
    if lookup.failed or (removed and not removed.endswith("\0")):
        result["error"] = f"git staged-deletion lookup failed: {lookup.diagnostic().strip()[:500]}"
        return result
    deleted = removed[:-1].split("\0") if removed else []
    deleted_set = set(deleted)
    present = [path for path in dirty if path not in deleted_set or os.path.lexists(os.path.join(top, path))]
    snapshot_oid: str | None = None
    if present:
        # -u also saves untracked files; every path keeps its literal meaning.
        stash = await observe(
            top, "--literal-pathspecs", "stash", "push", "-u", "-m", stash_msg, "--", *present, file_operation=True,
        )
    else:
        # Only staged deletions remain. Git's native create/store saves their
        # index and working-tree snapshot without widening the mutation scope.
        stash = await observe(top, "stash", "create", stash_msg, file_operation=True)
        if not stash.failed:
            if not stash.stdout.strip():
                result["error"] = "git stash failed: Git did not produce a deletion snapshot"
                return result
            snapshot_oid = stash.stdout.strip()
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot_oid):
                result["error"] = "git stash failed: Git returned an invalid snapshot identity"
                return result
            stash = await observe(top, "stash", "store", "-m", stash_msg, snapshot_oid,
                                  file_operation=True, stash=StashObservation(snapshot_oid))
    if stash.failed:
        result["error"] = f"git stash failed: {stash.diagnostic().strip()[:500]}"
        return result
    if snapshot_oid is None:
        listing = await observe(top, "stash", "list", "--format=%H%x00%gs")
        matches = [oid for line in listing.stdout.splitlines()
                   if "\0" in line for oid, subject in [line.split("\0", 1)]
                   if subject == stash_msg or subject.endswith(": " + stash_msg)]
        if listing.failed or len(matches) != 1:
            result["error"] = f"Created snapshot could not be identified uniquely; inspect stash marker {stash_msg}: {listing.diagnostic().strip()}"
            return result
        snapshot_oid = matches[0]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot_oid):
        result["error"] = f"Created snapshot has an invalid object identity; inspect stash marker {stash_msg}"
        return result
    verified = await observe(top, "rev-parse", "--verify", f"{snapshot_oid}^{{commit}}",
                             stash=StashObservation(snapshot_oid, verify=True))
    if verified.failed or result["stash_ref"] is None:
        result["error"] = f"Git snapshot verification failed; inspect stash marker {stash_msg}: {verified.diagnostic().strip()}"
        return result
    if deleted:
        restored = await observe(
            top, "--literal-pathspecs", "restore", f"--source={fork_head}",
            "--staged", "--worktree", "--", *deleted, file_operation=True,
        )
        if restored.failed:
            result["error"] = f"git restore failed (original changes remain in stash): {restored.diagnostic().strip()[:500]}"
            return result
    result.update(ran=True, status="completed")
    return result
