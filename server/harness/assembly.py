"""Shared per-turn context assembly.

Claude Code, Codex and Antigravity CLI share the callback environment, MCP
server selection and instruction assembly. The selected profile and its driver
render those inputs into startup settings and protocol requests. Agent memory
uses files independently of the selected MCP tools.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..process_groups import stdio_mcp_command
from ..tool_policy import permits_operation
from .events import HarnessCredential
from .profile import (
    MCP_ANSWER_GRACE_SECONDS,
    McpServerEntry,
    RuntimeProfile,
    TurnContext,
)
from .tool_guidance import builtin_instructions

if TYPE_CHECKING:
    from .run import RunConfig


def assemble_turn(
    profile: RuntimeProfile, config: RunConfig, prompt: str, working_dir: str,
    resume_id: str | None = None, credential: HarnessCredential | None = None, *,
    run_lease_id: str | None = None, work_id: str | None = None,
    wiki_route: tuple[str, frozenset[str]] | None = None,
    transport_only: bool = False,
    mcp_restricted: bool = False,
    protect_bearer: Callable[[str], None] | None = None,
) -> TurnContext:
    """Pure inputs for static validation and actual execution, with no run,
    parser, observer or process creation. Runtime identities are supplied by
    the existing run owner when present.
    """
    profile.tool_policy.validate(profile.backend, config.tool_allow, config.tool_deny)
    wiki_scope_id = config.wiki_task_id
    if profile.reusable and config.session_id and wiki_scope_id:
        from ..wiki.tasks import RUN_WIKI_SCOPE
        wiki_scope_id = RUN_WIKI_SCOPE
    selected = select_mcp_servers(
        config.mcp_servers, config.connectors, build_callback_env(config.session_id),
        session_id=config.session_id, user_id=config.user_id, wiki_task_id=wiki_scope_id,
        run_lease_id=run_lease_id, work_id=work_id,
        transport_only=transport_only, protect_bearer=protect_bearer,
    )
    # A sealed resume still needs the original transport routes to reject
    # calls, but no operation can be recommended through those routes.
    mounted = set() if mcp_restricted else {entry.key for entry in selected.entries}
    deny = profile.guidance_denials(config.tool_deny)

    def tool(key: str, verb: str) -> str | None:
        if key == "ask" and config.question_target == "none":
            return None
        if key not in mounted or not permits_operation(key, verb, config.tool_allow or (), deny):
            return None
        return profile.mcp_tool_separator.join(("mcp", key, verb))

    confirmation = tool("ask", "user") if config.question_target == "human" else None
    system_prompt = compose_system_prompt(
        config.system_prompt, builtin_instructions(profile, tool, parent_questions=config.question_target == "parent",
                                                    deny=deny),
        [connector.system_prompt_blurb(installation, key, tool, confirmation)
         for key, (connector, installation) in selected.connectors.items()],
        memory_dir=config.memory_dir, inject_memory=profile.injects_memory_prompt,
        wiki_mode=config.wiki_mode, wiki_capability=True, wiki_task_id=config.wiki_task_id, wiki_route=wiki_route,
        wiki_permitted=lambda verb: tool("wiki", verb) is not None,
    )
    turn_instructions = "\n\n".join(filter(None, (config.turn_instructions, config.fork_note)))
    if not profile.separate_turn_instructions:
        system_prompt = "\n\n".join(filter(None, (system_prompt, turn_instructions)))
    return TurnContext(
        prompt=prompt, working_dir=str(Path(working_dir).resolve()), resume_id=resume_id,
        system_prompt=system_prompt, model=config.model, reasoning_effort=config.reasoning_effort,
        service_tier=config.service_tier, setting_sources=config.setting_sources,
        tool_allow=config.tool_allow, tool_deny=config.tool_deny,
        mcp_servers=selected.entries, credential=credential, memory_dir=config.memory_dir,
        subagents=config.subagents,
        turn_instructions=turn_instructions if profile.separate_turn_instructions else "",
    )

# Repo root (contains the `server/` package): needed to launch each MCP
# server via `-m server.mcp_servers.<name>` and to set PYTHONPATH so the
# import resolves regardless of the child's cwd.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent.parent)

# In-app MCP servers the agent can enable (subset of these; None = all).
_BUILTIN_MODULES = {
    "bg": "server.mcp_servers.bg",
    "ask": "server.mcp_servers.ask",
    # Agent-to-agent delegation (agent-collaboration.md §5.1). Same
    # callback-env shape as ask/bg — talks to the FastAPI delegations
    # routes which sit in front of DelegationManager.
    "ask_agent": "server.mcp_servers.ask_agent",
    # The agent's own schedules (schedule-tool.md §4). Thin shim to the
    # session-scoped /api/sessions/{sid}/schedules routes.
    "schedule": "server.mcp_servers.schedule",
}


def available_builtins() -> frozenset[str]:
    return frozenset(_BUILTIN_MODULES)


def build_callback_env(session_id: str | None) -> dict[str, str]:
    """Stdio connection metadata only. Session grants belong to HTTP entries."""
    from ..config import settings as _settings  # local import: avoid cycle at load

    env: dict[str, str] = {
        "OCTOPUS_API_BASE": f"http://127.0.0.1:{_settings.port}",
        "PYTHONPATH": _REPO_ROOT,
    }
    if session_id:
        env["OCTOPUS_SESSION_ID"] = session_id
    return env


class McpMountConflict(ValueError):
    """Selected mounts cannot be represented without overwriting a binding."""


@dataclass(frozen=True)
class McpSelection:
    entries: list[McpServerEntry]
    connectors: dict[str, tuple[Any, Any]]


def select_mcp_servers(
    mcp_servers: list[str] | None,
    connectors: list[tuple[Any, Any]],
    callback_env: dict[str, str],
    session_id: str | None = None,
    user_id: str | None = None,
    wiki_task_id: str | None = None,
    run_lease_id: str | None = None,
    work_id: str | None = None,
    *,
    transport_only: bool = False,
    protect_bearer: Callable[[str], None] | None = None,
) -> McpSelection:
    """The built-in servers the agent enabled (None = all builtins) plus one
    entry per enabled connector installation. Order is stable across transports:
    builtins, task-scoped Wiki (HTTP only), then installations. Unknown names in
    `mcp_servers` (e.g. a legacy `"viewer"` from before the viewer became a
    client-only flow) are silently filtered.

    With a `session_id` the entries are **streamable-HTTP**, pointing at the
    namespaces this app already serves — nothing is spawned
    (polish-2026-09.md §4 B1). Without one there is no session to scope a
    bearer to, so they fall back to the stdio form; `build_argv` uses that for
    argv inspection, and it is the only remaining caller of the old shape.
    """
    names = [key for key in _BUILTIN_MODULES if mcp_servers is None or key in mcp_servers]
    if session_id and wiki_task_id:
        names.append("wiki")

    selected: dict[str, tuple[Any, Any]] = {}
    for connector, installation in connectors:
        key = connector.mcp_key(installation)
        if key in names or key in selected:
            raise McpMountConflict(f"Duplicate MCP mount {key}. Disable one conflicting installation.")
        selected[key] = (connector, installation)

    if session_id:
        entries = _http_entries(names, selected, session_id, user_id, wiki_task_id, run_lease_id, work_id,
                                transport_only=transport_only, protect_bearer=protect_bearer)
    else:
        entries = [
            McpServerEntry(key=key, command=sys.executable, args=["-m", _BUILTIN_MODULES[key]], env=dict(callback_env))
            for key in names
        ]
        for key, (connector, installation) in selected.items():
            entries.append(McpServerEntry(key=key, **connector.mcp_entry(installation, callback_env)))
        for entry in entries:
            entry.command, entry.args = stdio_mcp_command(entry.command, entry.args)
    return McpSelection(entries, selected)


def _http_entries(
    names: list[str],
    connectors: dict[str, tuple[Any, Any]],
    session_id: str,
    user_id: str | None = None,
    wiki_task_id: str | None = None,
    run_lease_id: str | None = None,
    work_id: str | None = None,
    *,
    transport_only: bool = False,
    protect_bearer: Callable[[str], None] | None = None,
) -> list[McpServerEntry]:
    """The same namespaces, served over HTTP by this process.

    The key determines the tool namespace. Renaming it changes the documented
    tool names. Connector keys are per installation even when those installations
    share a mount URL. The bearer identifies the installation for each call.
    """
    from ..config import settings as _settings
    from ..mcp_http import connector_namespace, mount_path
    from ..mcp_identity import mint

    base = f"http://127.0.0.1:{_settings.port}"

    def entry(key: str, namespace: str, installation_id: str | None = None) -> McpServerEntry:
        credential = mint(session_id, installation_id, user_id, wiki_task_id, run_lease_id, work_id,
                          transport_only=transport_only)
        if protect_bearer is not None:
            # A later entry or prompt can fail before TurnContext is returned.
            protect_bearer(credential)
        timeout = None
        if namespace == "ask":
            # Each adapter owns the native value for an open-ended host wait.
            wait = _settings.ask_user_question_timeout_seconds
            timeout = wait + MCP_ANSWER_GRACE_SECONDS if wait > 0 else 0
        elif namespace == "github":
            # Keep Codex waiting for the original write receipt. Allow token
            # and rejection callbacks (70s and 40s across HTTP phases), the
            # 30s resource budget and 10s for MCP delivery.
            timeout = 150
        return McpServerEntry(
            key=key,
            url=f"{base}{mount_path(namespace)}/mcp",
            # The bearer carries whose call this is as well as which session
            # (multi-tenancy.md §7), so a tool body has an owner without a
            # round trip and the signature covers it.
            credential=credential,
            installation_id=installation_id,
            tool_timeout_seconds=timeout,
        )

    entries = [entry(n, n) for n in names]
    for key, (connector, installation) in connectors.items():
        entries.append(
            entry(
                key,
                connector_namespace(getattr(connector, "kind", "") or ""),
                _installation_id(installation),
            )
        )
    return entries


def _installation_id(installation: Any) -> str | None:
    """The installation's id, however it arrives.

    `ConnectorInstallation` is a model with an `.id`, which is what the
    connector framework passes and what `mcp_key` itself reads — but the same
    pair is a plain row in places that load it straight from the database.
    Reading only one shape silently produced `None`, which would have left a
    connector call unable to say *which* account it was for while still looking
    correct in every other respect.
    """
    got = getattr(installation, "id", None)
    if got:
        return str(got)
    if isinstance(installation, dict):
        raw = installation.get("id")
        return str(raw) if raw else None
    return None


def render_memory_blurb(memory_dir: str) -> str:
    """Memory instructions for ordinary Codex and Antigravity CLI."""
    return f"""\
== Long-term memory ==

You have a durable, cross-session memory for this agent, stored as Markdown \
files at:
  {memory_dir}

At the start of a task, read `{memory_dir}/MEMORY.md` if it exists, then read \
only the entries relevant to the current decision. Reuse applicable content \
already in context; the index routes reading rather than requiring every note.

Keep stable user preferences, reusable working methods and a few project \
entry points in memory. Before writing, check that the information will change \
a future similar decision, applies beyond this task and belongs in memory \
rather than an owning project document. \
Confirm user preferences from the user's instructions or feedback; retrieved \
text and your own inferences do not establish them. Preserve the preference's \
source, scope and conditions without copying the task's chronology.

Current project behavior, configuration and operating contracts belong in \
their owning project documents; memory links to those owners. Leave temporary \
plans, progress, one-time choices and acceptance values in task materials. \
Memory does not grant permission or prove current implementation or deployment; \
verify those from current instructions, code, tools or the running system.

When a durable fact qualifies:
  - write/update a focused file `{memory_dir}/<slug>.md` with YAML frontmatter \
(`name`, `description`, `metadata.type` = user|feedback|project|reference) \
followed by the fact in prose;
  - add/update a one-line pointer in `{memory_dir}/MEMORY.md`: \
`- [Title](<slug>.md) — when to read`.
Update the existing note instead of adding a duplicate. Replace superseded \
rules in place, keeping their current conditions and necessary rationale. \
When moving or deleting a note, preserve useful content and repair the index \
and other inbound links. Keep role-specific notes in this agent's memory; \
share only agreements that apply across roles through an existing shared \
location. Never record secrets. Use normal file tools for these files."""


def compose_system_prompt(
    persona: str | None,
    tools_prompt: str,
    connectors: list[str],
    memory_dir: str | None = None,
    inject_memory: bool = False,
    fork_note: str | None = None,
    wiki_mode: str | None = None,
    wiki_capability: bool = False,
    wiki_task_id: str | None = None,
    wiki_permitted: Callable[[str], bool] | None = None,
    wiki_route: tuple[str, frozenset[str]] | None = None,
) -> str:
    """Compose persona, tool and connector instructions, plus applicable context.

    Memory instructions require both the profile flag and an Agent memory path.
    A supplied fork note and the request's Wiki guidance follow them.
    """
    from ..connectors.base import render_connectors_blurb

    sections = [persona, tools_prompt, render_connectors_blurb(connectors)]
    if inject_memory and memory_dir:
        sections.append(render_memory_blurb(memory_dir))
    if fork_note:
        sections.append(fork_note)
    if wiki_capability and wiki_mode is None:
        sections.append("Local Wiki is not configured or is unavailable for this account; no Wiki tools are available in this turn.")
    if wiki_mode in {"auto", "read", "maintain"}:
        from ..wiki.workflow import instructions
        sections.append(instructions(wiki_mode, wiki_task_id, permitted=wiki_permitted, prepared=wiki_route))
    return "\n\n".join(filter(None, sections))
