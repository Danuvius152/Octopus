"""AgentManager — stateless CRUD + business rules over the `agents` table.

Agents are the durable definition of an assistant (agent-refactor.md §5.1):
pure DB rows, no in-memory subprocess. This layer enforces name uniqueness,
`is_system` protection, and the delete/archive guards for the routes.
SessionManager reads agent rows directly through the Database at spawn time
(so editing an agent affects its open sessions on their next turn); it does
not go through this manager.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from collections.abc import Callable, Hashable
from datetime import UTC, datetime
from functools import wraps
from typing import Any

from . import agent_memory
from .agent_configuration import AgentConfigurationError
from .aio import complete_cleanup
from .config import settings
from .credential_bindings import (
    CredentialBindingError,
    validate_credential_binding,
    validate_failed_credential_write,
)
from .database import Database
from .db.agents import AgentDeleteRefused, AgentDeletionPending
from .db.base import DatabaseBusy
from .harness import RunConfig, get_harness, has_backend, model_settings
from .session_operations import is_utf8_text


def _validate_runtime_configuration(backend: str, fields: dict[str, Any]) -> None:
    harness = get_harness(backend)
    allow, deny = fields.get("tool_allow"), fields.get("tool_deny")
    harness.profile.tool_policy.validate(backend, allow, deny)
    harness.validate_configuration(RunConfig(
        system_prompt=fields.get("system_prompt"), model=fields.get("model"),
        reasoning_effort=fields.get("reasoning_effort"), service_tier=fields.get("service_tier"),
        subagents=fields.get("subagents") or [], mcp_servers=[],
        tool_allow=[line.strip() for line in (allow or "").splitlines() if line.strip()],
        tool_deny=[line.strip() for line in (deny or "").splitlines() if line.strip()],
    ))


class AgentError(Exception):
    """Agent business-rule violation. Routes map this to a 400/409."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class AgentDeleteRetry(AgentError):
    """Deletion did not settle, and can be retried using the original ID."""


class AgentConfigurationConflict(AgentError):
    """An Agent's defaults changed while validating an edit."""


def _memory_mutation(operation):
    """Own create, restore and deletion through their database and file effects."""
    @wraps(operation)
    async def mutate(self, *args, **kwargs):
        async def command():
            self.db.health.require_healthy()
            try:
                # Refuse a competing memory operation before either mutates
                # the same agent, including a released lock with a waiter.
                async with asyncio.timeout(0):
                    await self.db._agent_memory_lock.acquire()
            except TimeoutError as error:
                raise AgentError("Agent memory is busy with another memory operation; retry") from error
            try:
                return await operation(self, *args, **kwargs)
            finally:
                self.db._agent_memory_lock.release()

        return await complete_cleanup(command())

    return mutate


class AgentManager:
    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _model_revision(backend: str, fields: dict[str, Any], user_id: str | None) -> Hashable | None:
        return model_settings.model_discovery_revision(
            backend, user_id, None, fields.get("reasoning_effort"), model=fields.get("model"),
        )

    async def _validate_controls(
        self, backend: str, fields: dict[str, Any], user_id: str | None, bearer: str | None,
    ) -> Callable[[], None] | None:
        from .harness.events import HarnessOneshotError
        from .workspace import WorkspaceError

        try:
            guard = await model_settings.validate_saved_controls(
                self.db, backend, fields.get("credential_id"), user_id, model=fields.get("model"),
                effort=fields.get("reasoning_effort"), tier=fields.get("service_tier"),
                account_bearer=bearer,
            )
        except model_settings.ModelControlError as error:
            raise AgentError(error.describe(backend, inherited=True), field=error.field) from error
        except (HarnessOneshotError, WorkspaceError) as error:
            raise AgentError(f"Model settings cannot be verified right now. {error}") from error
        if guard is None:
            return None

        def verify() -> None:
            try:
                guard()
            except HarnessOneshotError as error:
                raise AgentConfigurationConflict("The model directory changed. Review the settings before saving.") from error

        return verify

    async def list_agents(
        self, *, include_archived: bool = False, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        return await self.db.load_agents_for_display(
            include_archived=include_archived, user_id=user_id
        )

    async def get_agent(
        self, agent_id: str, user_id: str | None = None
    ) -> dict[str, Any] | None:
        """One agent, scoped when a scope is given. `None` covers "belongs to
        someone else" as well as "does not exist", which a caller must not be
        able to tell apart."""
        return await self.db.get_agent(agent_id, user_id=user_id)

    async def get_default_agent(
        self, user_id: str | None = None
    ) -> dict[str, Any] | None:
        """This account's protected Default Agent (is_system=1)."""
        return await self.db.get_system_agent(user_id)

    async def create_agent(
        self,
        *,
        name: str,
        description: str = "",
        avatar: str | None = None,
        system_prompt: str = "",
        model: str | None = None,
        reasoning_effort: str | None = None,
        service_tier: str | None = None,
        credential_id: str | None = None,
        user_id: str | None = None,
        backend: str | None = None,
        mcp_servers: list[str] | None = None,
        tool_allow: str = "",
        tool_deny: str = "",
        subagents: list[dict[str, Any]] | None = None,
        bearer: str | None = None,
    ) -> dict[str, Any]:
        name = (name or "").strip()
        if not name:
            raise AgentError("Agent name is required")
        if not is_utf8_text(name):
            raise AgentError("Agent name must be valid Unicode text")
        backend = settings.default_backend if backend is None else backend
        credential_id = credential_id or None
        fields = dict(
            name=name, description=description, avatar=avatar, system_prompt=system_prompt, model=model,
            reasoning_effort=reasoning_effort, service_tier=service_tier, credential_id=credential_id,
            backend=backend, mcp_servers=mcp_servers, tool_allow=tool_allow, tool_deny=tool_deny, subagents=subagents,
        )
        revision = self._model_revision(backend, fields, user_id)
        try:
            _validate_runtime_configuration(backend, fields)
            await validate_credential_binding(self.db, credential_id, backend, user_id)
            verify_evidence = await self._validate_controls(backend, fields, user_id, bearer)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
        return await self._save_new_agent(user_id, fields, revision, verify_evidence)

    @_memory_mutation
    async def _save_new_agent(
        self, user_id: str | None, fields: dict[str, Any], revision: Hashable | None,
        verify_evidence: Callable[[], None] | None,
    ) -> dict[str, Any]:
        name, backend, credential_id = fields["name"], fields["backend"], fields["credential_id"]
        if revision != self._model_revision(backend, fields, user_id):
            raise AgentConfigurationConflict("The model directory changed. Review the settings before saving.")
        if await self.db.find_live_agent_id(name, user_id) is not None:
            raise AgentError(f"An agent named {name!r} already exists")
        agent_id = uuid.uuid4().hex[:12]
        now = datetime.now(UTC).isoformat()
        try:
            await self.db.save_agent(
                agent_id=agent_id,
                created_at=now,
                updated_at=now,
                is_system=False,
                user_id=user_id,
                verify_configuration=verify_evidence,
                **fields,
            )
        except AgentConfigurationError as exc:
            raise AgentError(str(exc)) from exc
        except sqlite3.IntegrityError as exc:
            try:
                await validate_failed_credential_write(
                    self.db, exc, credential_id, backend, user_id
                )
            except CredentialBindingError as binding_error:
                raise AgentError(str(binding_error)) from exc
            raise
        agent = await self.db.get_agent(agent_id)
        assert agent is not None
        # Provision the agent's canonical memory/ dir up front; also ensured
        # lazily per turn. Under the owner's root (multi-tenancy.md §6), so two
        # accounts' agents cannot read each other's memory.
        agent_memory.ensure_agent_dirs(agent_id, user_id)
        return agent

    async def update_agent(
        self, agent_id: str, user_id: str | None = None, *, bearer: str | None = None,
        configuration_committed: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        fields = self.db.normalize_agent_update(fields)
        if "credential_id" in fields:
            fields["credential_id"] = fields["credential_id"] or None
        control_fields = ("backend", *model_settings.SESSION_OVERRIDE_FIELDS)
        validates_controls = not fields.keys().isdisjoint(control_fields)
        checked = None
        checked_live = False
        preflight_error: AgentError | ValueError | None = None
        verify_evidence = None
        while True:
            async with self.db.configuration_lock:
                agent = await self.db.get_agent(agent_id, user_id=user_id)
                if agent is None:
                    raise AgentError("Agent not found")
                if not validates_controls:
                    return await complete_cleanup(self._update_agent(agent, fields))
                candidate = {**agent, **fields}
                backend, owner = candidate["backend"], candidate["user_id"]
                revision = self._model_revision(backend, candidate, owner)
                snapshot = (*(candidate.get(field) for field in control_fields), owner, revision)
                if checked == snapshot:
                    if isinstance(preflight_error, AgentError):
                        raise preflight_error
                    if preflight_error is not None:
                        raise AgentError(str(preflight_error)) from preflight_error
                    return await complete_cleanup(self._update_agent(
                        agent, fields, verify_evidence=verify_evidence, configuration_committed=configuration_committed,
                    ))
                live = has_backend(backend) and get_harness(backend).profile.discover_model_settings is not None
                if checked is not None and (checked_live or live):
                    raise AgentConfigurationConflict("The Agent defaults or model directory changed. Review the current settings before saving.")

            # Legacy catalogs can revalidate the new merge if a concurrent
            # edit commits while the local preflight is in progress.
            checked, checked_live = snapshot, live
            preflight_error = None
            try:
                verify_evidence = await self._validate_controls(backend, candidate, owner, bearer)
            except (AgentError, ValueError) as error:
                preflight_error = error

    async def _update_agent(
        self, agent: dict[str, Any], fields: dict[str, Any], *, verify_evidence: Callable[[], None] | None = None,
        configuration_committed: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        agent_id = agent["id"]
        credential_id = fields.get("credential_id", agent.get("credential_id"))
        backend = fields.get("backend")
        if backend is None:
            backend = agent["backend"]
        owner_id = agent.get("user_id")
        try:
            _validate_runtime_configuration(backend, {**agent, **fields})
            await validate_credential_binding(
                self.db, credential_id, backend, owner_id
            )
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
        if "name" in fields and fields["name"] is not None:
            new_name = fields["name"].strip()
            if not new_name:
                raise AgentError("Agent name cannot be empty")
            if not is_utf8_text(new_name):
                raise AgentError("Agent name must be valid Unicode text")
            clash = await self.db.find_live_agent_id(new_name, agent.get("user_id"))
            if clash is not None and clash != agent_id:
                raise AgentError(f"An agent named {new_name!r} already exists")
            fields["name"] = new_name
        try:
            await self.db.update_agent(agent_id, verify_configuration=verify_evidence, **fields)
        except AgentConfigurationError as exc:
            raise AgentError(str(exc)) from exc
        except sqlite3.IntegrityError as exc:
            try:
                await validate_failed_credential_write(
                    self.db, exc, credential_id, backend, owner_id
                )
            except CredentialBindingError as binding_error:
                raise AgentError(str(binding_error)) from exc
            raise
        if configuration_committed is not None:
            configuration_committed(agent, {**agent, **fields})
        updated = await self.db.get_agent(agent_id)
        assert updated is not None
        return updated

    async def archive_agent(self, agent_id: str) -> None:
        agent = await self.db.get_agent_identity(agent_id)
        if agent is None:
            raise AgentError("Agent not found")
        if agent["is_system"]:
            raise AgentError("The Default Agent cannot be archived")
        await self.db.archive_agent(agent_id)

    @_memory_mutation
    async def unarchive_agent(
        self, agent_id: str, user_id: str | None = None
    ) -> dict[str, Any]:
        """Bring an archived agent back. Refuses if a live agent has taken the
        name in the meantime — the unique index only covers live rows, so two
        live agents could otherwise share one."""
        agent = await self.db.get_agent(agent_id, user_id=user_id)
        if agent is None:
            raise AgentError("Agent not found")
        if agent["deletion_pending"]:
            raise AgentDeletionPending("Agent deletion is unfinished; retry deletion")
        if not agent["archived"]:
            return agent
        clash = await self.db.find_live_agent_id(agent["name"], agent.get("user_id"))
        if clash is not None and clash != agent_id:
            raise AgentError(
                f"An agent named {agent['name']!r} already exists — rename it "
                f"before restoring this one"
            )
        # Prepare the private directory before making the Agent discoverable.
        agent_memory.ensure_agent_dirs(agent_id, agent.get("user_id"))
        restored = await self.db.unarchive_agent(agent_id)
        if restored is None:
            raise AgentError("Agent not found")
        return restored

    async def set_pinned(
        self, agent_id: str, pinned: bool, user_id: str | None = None
    ) -> dict[str, Any]:
        """Pin an agent to the sidebar or unpin it (sidebar-pins.md).

        Only where it is *shown* changes: an unpinned agent is still listed
        on the Agents page, still reachable by delegation, and its schedules
        still fire. The Default Agent stays pinned — it is where a fresh
        session goes when nothing else is chosen, so it can't go missing.
        """
        agent = await self.db.get_agent(agent_id, user_id=user_id)
        if agent is None:
            raise AgentError("Agent not found")
        if agent["archived"]:
            raise AgentError("Restore the agent before pinning it")
        if agent["is_system"] and not pinned:
            raise AgentError("The Default Agent is always pinned")
        await self.db.set_agent_pinned(agent_id, pinned)
        updated = await self.db.get_agent(agent_id)
        assert updated is not None
        return updated

    async def reorder_pins(
        self, ordered_ids: list[str], user_id: str | None = None
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Set the sidebar order of the pinned agents; returns every live
        agent. Every id must name a pinned, live agent of this account's,
        once — an id from another account is "not a pinned agent" rather than
        a row this reorders."""
        if len(set(ordered_ids)) != len(ordered_ids):
            raise AgentError("An agent appears twice in the order")
        try:
            return await self.db.reorder_agent_pins(ordered_ids, user_id=user_id)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc

    @_memory_mutation
    async def delete_agent(
        self, agent_id: str, *, user_id: str | None
    ) -> dict[str, Any]:
        if user_id is None:
            raise AgentError("Agent not found")
        try:
            agent = await self.db.claim_agent_deletion(agent_id, user_id=user_id)
            try:
                await asyncio.to_thread(agent_memory.remove_agent_dir, agent["id"], agent["user_id"])
            except OSError as error:
                raise AgentDeleteRetry("Agent private files could not be cleared; retry deletion") from error
            await self.db.delete_agent(agent["id"], user_id=agent["user_id"])
        except AgentDeleteRefused as error:
            raise AgentError(str(error)) from error
        except (DatabaseBusy, sqlite3.IntegrityError) as error:
            raise AgentDeleteRetry("Agent deletion could not commit; retry deletion") from error
        return agent
