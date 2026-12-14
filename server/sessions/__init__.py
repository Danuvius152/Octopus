"""The turn engine.

`SessionManager` was one 4,017-line class with 84 methods carrying at least
eight separable responsibilities — driving a turn, forking, session lifecycle,
credential resolution, the held-process pool, questions, failure
presentation, and event conversion. It is now one file per responsibility
(docs/post-mortems/2026-09-25-polish-pass.md).

Composed the same way the database was (§3 A4): every method still hangs off
one object; requests enter through `session_manager.start_message(...)`.
The module-level `session_manager` singleton is still exported from
`server.session_manager`, which is where 18 modules import it from.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, Literal

from ..harness.model_settings import (
    ModelAdmission,
    ModelSettings,
    SettingSource,
    antigravity_configuration_preview,
    model_settings_for,
    settings_with_sources,
)
from ..models import SessionUpdate
from .base import (
    _DELTA_FLUSH_SECONDS,
    _HELD_PROCESS_IDLE_SECONDS,
    _HELD_STOP_TIMEOUT,
    _MAX_HELD_PROCESSES,
    _MAX_PENDING_STEERS,
    _MAX_SUBAGENTS_PER_SESSION,
    _REAPER_INTERVAL_SECONDS,
    ActiveRun,
    ForkError,
    PendingQuestion,
    QueuedPrompt,
    Session,
    SessionManagerBase,
    fork_info_fields,
    resolve_working_dir,
)
from .configuration import (
    ConfigurationMixin,
    SessionConfigurationConflict,
    SessionConfigurationError,
)
from .context import ContextMixin
from .credentials import CredentialsMixin
from .events import EventsMixin
from .forking import ForkingMixin
from .lifecycle import LifecycleMixin
from .outcomes import OutcomesMixin
from .ownership import OwnershipMixin
from .processes import ProcessesMixin
from .questions import QuestionsMixin
from .turns import TurnsMixin


class SessionManager(
    ContextMixin,
    ConfigurationMixin,
    OwnershipMixin,
    TurnsMixin,
    ForkingMixin,
    LifecycleMixin,
    CredentialsMixin,
    ProcessesMixin,
    QuestionsMixin,
    OutcomesMixin,
    EventsMixin,
    SessionManagerBase,
):
    """Owns every live `Session` and drives each turn through the Harness.

    Mixins are ordered by how central they are to reading the class, with the
    base last so it sits at the end of the MRO.
    """

    async def preview_model_settings(
        self, session: Session, backend: str, mode: Literal["saved", "update", "create"], settings: SessionUpdate,
        *, bearer: str, refresh: bool, candidates_only: bool = False,
    ) -> ModelSettings:
        async with self.configuration_lock:
            values, sources = await self._read_model_preview(session, backend, mode, settings)
            directory = session.working_dir

        @asynccontextmanager
        async def check_configuration() -> AsyncIterator[None]:
            async with self.configuration_lock:
                current = await self._read_model_preview(session, backend, mode, settings)
                if current != (values, sources) or session.working_dir != directory:
                    raise SessionConfigurationConflict()
                yield

        saved = mode == "saved"
        assert self.db is not None
        catalog = await model_settings_for(
            self.db, backend, None, session.user_id, working_dir=directory, model=values["model"] or "",
            refresh=refresh, account_bearer=bearer, cached_only=saved, candidates_only=candidates_only,
            require_live=ModelAdmission(("Session", id(session)), lambda: self.require_independent_session_admission(session)),
            publish_under=check_configuration,
        )
        if candidates_only:
            return catalog
        preview = replace(catalog, effective_configuration=antigravity_configuration_preview(
            catalog, values, sources, cached_only=saved,
        ))
        preview.remaining_ms = catalog.remaining_ms
        preview.observed_at = catalog.observed_at
        preview.directory_revision = catalog.directory_revision
        return preview

    async def _read_model_preview(
        self, session: Session, backend: str, mode: Literal["saved", "update", "create"], settings: SessionUpdate,
    ) -> tuple[dict[str, Any], dict[str, SettingSource]]:
        """Read the save candidate under the configuration lock."""
        def require_current() -> None:
            self.require_independent_session_admission(session)
            if (settings.expected_backend != session.backend
                    or settings.expected_configuration_version != session.configuration_version):
                raise SessionConfigurationConflict()

        require_current()
        if mode == "saved":
            candidate = session
            agent = await self._load_agent(session)
        elif mode == "create":
            candidate, agent = await self._new_session_candidate(
                session.agent_id, working_dir=session.working_dir, backend=backend,
                model=settings.model, reasoning_effort=settings.reasoning_effort,
                service_tier=settings.service_tier, credential_id=settings.credential_id,
            )
            if settings.defaults_source is not None:
                candidate.defaults_source = settings.defaults_source
        else:
            fields = settings.model_dump(exclude_unset=True, mode="json")
            updates, agent, precondition, _ = await self._configuration_candidate(session, fields, session.user_id)
            if precondition is None:
                agent = await self._load_agent(session)
            candidate = replace(session, **updates)
        require_current()
        if candidate.backend != backend:
            raise SessionConfigurationError("The requested engine differs from the preview engine.")
        return settings_with_sources(candidate, agent)

# One process-wide instance. Imported directly by 18 modules, so it stays a
# module-level singleton rather than becoming a factory — that change belongs
# with A2, which makes routers take it as a dependency.
session_manager = SessionManager()


# The tuning constants, re-exported because tests read them to assert against
# the real bound rather than a copy of the number — which is the right way to
# write those tests, and means this module is part of their contract too.
__all__ = [
    "_DELTA_FLUSH_SECONDS",
    "_HELD_PROCESS_IDLE_SECONDS",
    "_HELD_STOP_TIMEOUT",
    "_MAX_HELD_PROCESSES",
    "_MAX_PENDING_STEERS",
    "_MAX_SUBAGENTS_PER_SESSION",
    "_REAPER_INTERVAL_SECONDS",

    "ActiveRun",
    "ForkError",
    "PendingQuestion",
    "QueuedPrompt",
    "Session",
    "SessionManager",
    "fork_info_fields",
    "resolve_working_dir",
    "session_manager",
]
