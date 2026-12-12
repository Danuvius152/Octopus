"""Save live overrides and capture request defaults at one short boundary."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from typing import Any

from ..aio import complete_cleanup
from ..context_models import align_context, context_target, invalidate_context
from ..credential_bindings import validate_credential_binding
from ..database import Database
from ..db.base import DatabaseBusy
from ..db.credentials import CredentialOwnerUnavailable
from ..harness import all_backends, get_harness, has_backend, model_settings
from ..harness.events import HarnessOneshotError
from ..models import SessionDefaultsSource, SessionInfo
from ..workspace import WorkspaceError
from .base import Session, SessionManagerBase
from .presentation import session_info
from .runtime_types import SessionOwnerUnavailable

CONFIGURATION_FIELDS = {"backend", "defaults_source", *model_settings.SESSION_OVERRIDE_FIELDS}


class SessionConfigurationError(ValueError):
    def __init__(self, message: str, status_code: int = 400, *, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class SessionConfigurationConflict(SessionConfigurationError):
    def __init__(self) -> None:
        super().__init__(
            "The conversation settings changed. Review the current settings before saving.", 409,
            code="configuration_version_conflict",
        )


@dataclass(frozen=True)
class ConfigurationSnapshot:
    user_id: str | None
    backend: str
    working_dir: str
    defaults_source: SessionDefaultsSource
    model: str | None
    reasoning_effort: str | None
    service_tier: str | None
    credential_id: str | None
    defaults_backend: str | None
    discovery_revision: Hashable | None


def configuration_snapshot(candidate: Session, agent: dict[str, Any] | None) -> ConfigurationSnapshot:
    effective = model_settings.effective_settings(candidate, agent)
    return ConfigurationSnapshot(
        candidate.user_id, candidate.backend, candidate.working_dir, candidate.defaults_source,
        effective["model"], effective["reasoning_effort"], effective["service_tier"], effective["credential_id"],
        (agent or {}).get("backend") if candidate.backend == "antigravity-cli" and candidate.defaults_source == "agent" else None,
        model_settings.model_discovery_revision(
            candidate.backend, candidate.user_id, candidate.working_dir, effective["reasoning_effort"],
            model=effective["model"],
        ),
    )


async def validate_session_settings(
    db: Database, candidate: Session, agent: dict[str, Any] | None, *, bearer: str | None,
    require_live: model_settings.ModelAdmission | None = None,
) -> Callable[[], None] | None:
    effective, sources = model_settings.settings_with_sources(candidate, agent)
    try:
        verify = await model_settings.validate_saved_controls(
            db, candidate.backend, effective["credential_id"], candidate.user_id, working_dir=candidate.working_dir,
            model=effective["model"], effort=effective["reasoning_effort"], tier=effective["service_tier"],
            account_bearer=bearer, require_live=require_live,
        )
    except model_settings.ModelControlError as error:
        if candidate.backend == "antigravity-cli":
            raise SessionConfigurationError(error.describe_session(candidate.backend, sources[error.field])) from error
        raise SessionConfigurationError(error.describe(
            candidate.backend, inherited=not bool(getattr(candidate, error.field)),
        )) from error
    except (HarnessOneshotError, WorkspaceError) as error:
        raise SessionConfigurationError(f"Model settings cannot be verified right now. {error}") from error

    if verify is None:
        return None

    def verify_commit() -> None:
        try:
            verify()
        except HarnessOneshotError as error:
            raise SessionConfigurationConflict() from error

    return verify_commit


def validate_session_tool_policy(backend: str, agent: dict[str, Any] | None) -> None:
    settings = agent or {}
    try:
        get_harness(backend).profile.tool_policy.validate(backend, settings.get("tool_allow"), settings.get("tool_deny"))
    except ValueError as error:
        raise SessionConfigurationError(str(error)) from error


class ConfigurationMixin(SessionManagerBase):
    @property
    def configuration_lock(self) -> asyncio.Lock:
        assert self.db is not None
        return self.db.configuration_lock

    def _configuration_boundary(self, session: Session) -> AbstractAsyncContextManager[None]:
        lock = self.configuration_lock
        owner = self._session_owners.get(id(session))
        if owner is not None and asyncio.current_task() is owner.task:
            return owner.runtime.configuration_boundary(lock)
        return lock

    def agent_configuration_committed(self, previous: dict[str, Any], updated: dict[str, Any]) -> None:
        """Revoke changed inherited settings while Agent commits still serialize with native writes."""
        for session in self.sessions.values():
            if (session.agent_id != updated["id"] or session.user_id != updated["user_id"]
                    or session.defaults_source != "agent"):
                continue
            owner = self._session_owners.get(id(session))
            if (owner is not None and model_settings.settings_with_sources(session, previous)
                    != model_settings.settings_with_sources(session, updated)):
                owner.runtime.invalidate_steering()

    def require_independent_session_admission(self, session: Session) -> None:
        """Recheck that an independent request can still start on its original session."""
        if self.get_session(session.id, session.user_id) is not session:
            raise SessionConfigurationError("Session not found", 404)
        if session._archive_reservation is not None or self.session_owner_failed(session.id):
            raise SessionOwnerUnavailable("Session owner is unavailable; retained input requires review")
        if self._admission_closed or session._admission_closed or self.session_deleting(session.id):
            raise SessionConfigurationError("Session admission is closed", 409)
        if session.agent_id is not None and session.agent_id in self._closed_agents:
            raise SessionConfigurationError("Agent admission is closed", 409)
        owner = self._session_owners.get(id(session))
        if owner is not None:
            owner.require_available()

    async def capture_request_configuration(self, context: Session) -> tuple[Session, dict[str, Any] | None]:
        """Read a consistent configuration without blocking the execution writer."""
        defaults = self.get_session(context.id, context.user_id)
        if defaults is None:
            raise SessionConfigurationError("Session not found", 404)
        if defaults._archive_reservation is not None or self.session_owner_failed(defaults.id):
            raise SessionOwnerUnavailable("Session owner is unavailable; retained input requires review")
        owner = self._session_owners.get(id(defaults))
        if owner is not None:
            owner.require_available()
        async with self.configuration_lock:
            agent = await self._load_agent(defaults)
            if self.get_session(context.id, context.user_id) is not defaults:
                raise SessionConfigurationError("Session not found", 404)
            if defaults._admission_closed:
                raise SessionConfigurationError("Session admission is closed", 409)
            if owner is not None:
                owner.require_available()
            # Adopt the same binding the Owner will compare when accepting
            # an observation. Only the Owner persists live context changes.
            state = align_context(defaults.context_state, context_target(defaults, agent))
            return replace(context, backend=defaults.backend, credential_id=defaults.credential_id,
                           model=defaults.model, reasoning_effort=defaults.reasoning_effort,
                           service_tier=defaults.service_tier, defaults_source=defaults.defaults_source,
                           context_state=state), agent

    async def update_session_configuration(
        self, session_id: str, fields: dict[str, Any], user_id: str | None = None,
        *, bearer: str | None = None,
    ) -> SessionInfo:
        from .owner_runtime import UpdateConfiguration

        session = self.get_session(session_id, user_id)
        if session is None:
            raise SessionConfigurationError("Session not found", 404)
        fields = dict(fields)
        snapshot = None
        preflight_error = None
        verify_evidence = None
        if CONFIGURATION_FIELDS & fields.keys():
            assert self.db is not None
            def ensure_current() -> None:
                self.require_independent_session_admission(session)

            ensure_current()
            try:
                async with self.configuration_lock:
                    updates, agent, _, _ = await self._configuration_candidate(session, fields, user_id)
                    candidate = replace(session, **updates)
                    snapshot = configuration_snapshot(candidate, agent)
                try:
                    verify_evidence = await validate_session_settings(
                        self.db, candidate, agent, bearer=bearer,
                        require_live=model_settings.ModelAdmission(("Session", id(session)), ensure_current),
                    )
                except ValueError as error:
                    # The Owner first checks the candidate that this verdict describes.
                    preflight_error = error
            except DatabaseBusy as error:
                self.input_database().health.require_healthy()
                raise SessionConfigurationError("Storage is busy. Try saving again shortly.", 503) from error
        if self.get_session(session_id, user_id) is not session:
            raise SessionConfigurationError("Session not found", 404)
        return await self._session_owner(session).call_runtime(
            UpdateConfiguration(fields, user_id, snapshot, preflight_error, verify_evidence)
        )

    async def _configuration_candidate(
        self, session: Session, fields: dict[str, Any], user_id: str | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, tuple[str, int] | None, bool | None]:
        assert self.db is not None
        precondition = None
        if CONFIGURATION_FIELDS & fields.keys():
            expected = fields.get("expected_backend")
            version = fields.get("expected_configuration_version")
            if expected is None or version is None:
                raise SessionConfigurationError("Reload the conversation before changing its settings.", 428)
            if version != session.configuration_version:
                raise SessionConfigurationConflict()
            if expected != session.backend:
                raise SessionConfigurationError(
                    "The conversation engine changed. Reload its settings.", 409, code="engine_changed",
                )
            precondition = expected, version
        backend = fields.get("backend") or session.backend
        switching = backend != session.backend
        updates: dict[str, Any] = {
            field: fields[field] or None for field in model_settings.SESSION_OVERRIDE_FIELDS if field in fields
        }
        if updates.get("model"):
            updates["model"] = str(updates["model"]).strip() or None
        has_inputs = None
        if switching:
            get_harness(backend)
            if any(field not in updates for field in model_settings.SESSION_OVERRIDE_FIELDS):
                raise SessionConfigurationError("Changing engines requires model, reasoning effort, speed, and sign-in settings.")
            if (session._forking or session._archive_reservation is not None or session._admission_closed
                    or self.session_deleting(session.id)):
                raise SessionConfigurationError("The conversation is busy. Try again shortly.", 409, code="conversation_busy")
            has_inputs = await self.db.session_has_inputs(session.id)
            if session.claude_session_id or self.session_is_executing(session) or has_inputs:
                raise SessionConfigurationError(
                    "This conversation already has input. Start a new conversation to change engines.", 409,
                    code="conversation_started",
                )
            updates["backend"] = backend
        agent = None
        if precondition is not None:
            agent = await self.db.get_agent(session.agent_id, user_id) if session.agent_id else None
            if switching:
                validate_session_tool_policy(backend, agent)
                updates["defaults_source"] = "agent" if agent is not None and agent["backend"] == backend else "backend"
            if "defaults_source" in fields:
                source = fields["defaults_source"]
                if backend != "antigravity-cli" or source not in ("agent", "backend"):
                    raise SessionConfigurationError("Select Agent defaults or host defaults for Antigravity.")
                updates["defaults_source"] = source
        return updates, agent, precondition, has_inputs

    async def _save_session_configuration(
        self, session_id: str, fields: dict[str, Any], user_id: str | None,
        snapshot: ConfigurationSnapshot | None, preflight_error: ValueError | None,
        verify_evidence: Callable[[], None] | None = None,
    ) -> SessionInfo:
        session = self.get_session(session_id, user_id)
        if session is None:
            raise SessionConfigurationError("Session not found", 404)
        assert self.db is not None
        updates, agent, precondition, has_inputs = await self._configuration_candidate(session, fields, user_id)
        state = session.context_state
        changes_execution = False
        if precondition is not None:
            candidate = replace(session, **updates)
            if snapshot != configuration_snapshot(candidate, agent):
                raise SessionConfigurationConflict()
            await validate_credential_binding(
                self.db, model_settings.effective_settings(candidate, agent)["credential_id"], candidate.backend, candidate.user_id,
            )
            if preflight_error is not None:
                raise preflight_error
            changes_execution = (
                (session.backend, session.defaults_source) != (candidate.backend, candidate.defaults_source)
                or model_settings.settings_with_sources(session, agent) != model_settings.settings_with_sources(candidate, agent)
            )
            if updates:
                target = context_target(candidate, agent)
                state = align_context(state, target)
                if state is None and candidate.backend != "antigravity-cli" and context_target(session, agent) != target:
                    state = invalidate_context(None, target, "configuration_changed", binding=True)
        if fields.get("name") is not None:
            name = str(fields["name"]).strip()
            if not name:
                raise SessionConfigurationError("Session name cannot be empty")
            updates["name"] = name
        if has_inputs is None:
            has_inputs = await self.db.session_has_inputs(session.id)
        if updates or precondition is not None:
            owner = self._require_session_writer(session)
            if state != session.context_state:
                updates["context_state"] = state.model_dump_json() if state else None
            if precondition is None:
                await self.db.update_session_field(session_id, **updates)
            else:
                saved_version = await self.db.update_session_field(
                    session_id, configuration_precondition=precondition,
                    verify_configuration=verify_evidence,
                    **updates,
                )
                if saved_version is None:
                    raise SessionConfigurationConflict()
                session.configuration_version = saved_version
            for key, value in updates.items():
                if key != "context_state":
                    setattr(session, key, value)
            if changes_execution and owner is not None:
                owner.runtime.invalidate_steering()
            if state != session.context_state:
                session.context_state = state
                if owner is not None:
                    owner.runtime.context_changed()
        return session_info(session, has_inputs=has_inputs)

    async def delete_credential_binding(self, credential_id: str, user_id: str | None) -> dict[str, Any] | None:
        """Propagate only a committed deletion; captured runs remain revocable."""
        assert self.db is not None
        async def remove() -> dict[str, Any] | None:
            assert self.db is not None
            row = await self.db.get_credential(credential_id, user_id)
            if row is None:
                driver = next((login for backend in all_backends()
                               if (login := get_harness(backend).login) is not None
                               and login.owns_credential(credential_id, user_id)), None)
                if driver is None:
                    return None
            else:
                driver = get_harness(row["backend"]).login if has_backend(row["backend"]) else None
            if driver is not None:
                return await driver.delete_credential(credential_id, user_id, remove_binding)
            return await remove_binding()

        async def remove_binding() -> dict[str, Any] | None:
            assert self.db is not None
            async with self.configuration_lock:
                try:
                    deleted = await self.db.delete_owned_credential(credential_id, user_id)
                except CredentialOwnerUnavailable as error:
                    raise SessionConfigurationError(str(error), 403) from error
                if deleted is None:
                    return None
                row, unbound = deleted
                for session_id, version in unbound.items():
                    live = self.sessions.get(session_id)
                    if live is not None:
                        live.credential_id = None
                        live.configuration_version = version
            self.wake_contexts(None, user_id)
            return row

        return await complete_cleanup(remove())
