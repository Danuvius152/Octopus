"""Model metadata advertised by a runtime, without credentials or config contents."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Hashable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from ..database import Database


@dataclass(frozen=True)
class ModelAdmission:
    """The original admission checked around the final database read."""

    key: Hashable
    check: Callable[[], None]
    prepare: Callable[[], Awaitable[None]] | None = None
    track_retirement: Callable[[asyncio.Future[None]], None] | None = None


async def model_settings_for(
    database: Database, backend: str, credential_id: str | None, user_id: str | None,
    *, working_dir: str | None = None, model: str | None = None, refresh: bool = False,
    cached_only: bool = False, account_bearer: str | None = None,
    native_defaults_only: bool = False, require_live: ModelAdmission | None = None,
    expected_cwd: os.stat_result | None = None, timeout: float = 15.0,
) -> ModelSettings:
    """Read the selected runtime's local catalog without login or refresh."""
    from ..credential_bindings import validate_credential_binding
    from .events import HarnessCredential
    from .registry import get_harness

    await validate_credential_binding(database, credential_id, backend, user_id)
    harness = get_harness(backend)
    credential = None
    if credential_id and harness.profile.credential_style == "home_dir":
        from ..codex_login import codex_home_for

        credential = HarnessCredential(backend=backend, auth_type="oauth", home_dir=codex_home_for(credential_id))
    if harness.profile.discover_model_settings is None:
        return await harness.discover_model_settings(credential)

    from ..file_viewer import (
        WorkingDirectoryUnavailable,
        open_session_working_directory,
    )
    from ..users import token_digest
    from ..workspace import confine, decode_extra_roots, paths_for
    from .events import HarnessOneshotError

    if user_id is None:
        raise HarnessOneshotError("unauthorized", "Model discovery requires an account")
    owner = user_id
    workspace = paths_for(owner).workspace
    bearer_hash = token_digest(account_bearer) if account_bearer is not None else None

    async def grants() -> list[str]:
        if require_live is not None and require_live.prepare is not None:
            await require_live.prepare()
        if account_bearer is not None:
            from ..deps import resolve_viewer_run_authority

            authority = await resolve_viewer_run_authority(account_bearer, owner, credential_id, backend, None)
            if authority is None:
                raise HarnessOneshotError("unauthorized", "Account is unavailable")
            roots = authority.extra_roots
        else:
            user = await database.get_viewer_run_user(owner, credential_id, backend, token_hash=None, credential_use=None)
            if user is None:
                raise HarnessOneshotError("unauthorized", "Account is unavailable")
            roots = decode_extra_roots(user["extra_roots"])
        if require_live is not None:
            require_live.check()
        return roots

    roots = await grants()
    directory = confine(working_dir, user_id=owner, extra_roots=roots)
    if working_dir is not None and directory != working_dir:
        raise HarnessOneshotError("unauthorized", "The discovery working directory changed")
    try:
        with open_session_working_directory(directory, workspace, roots, expected=expected_cwd) as fd:
            expected = os.fstat(fd)

            async def authorize() -> AbstractContextManager[int]:
                return open_session_working_directory(directory, workspace, await grants(), expected=expected)

            catalog = await harness.discover_model_settings(
                credential, working_dir=directory, model=model, authorize_spawn=authorize, directory_fd=fd,
                scope=(owner, credential_id, expected.st_dev, expected.st_ino), refresh=refresh, cached_only=cached_only,
                native_defaults_only=native_defaults_only,
                flight_authority=(bearer_hash, require_live.key if require_live is not None else None), timeout=timeout,
                track_retirement=require_live.track_retirement if require_live is not None else None,
            )
            with open_session_working_directory(directory, workspace, await grants(), expected=expected):
                return catalog
    except WorkingDirectoryUnavailable as error:
        if cached_only:
            return harness.model_settings(credential)
        raise HarnessOneshotError("unauthorized", str(error)) from error


def model_discovery_revision(
    backend: str, owner: str | None, working_dir: str | None, effort: str | None,
) -> Hashable | None:
    """Check the context of a previously validated control without discovery."""
    if effort is None:
        return None
    from ..workspace import paths_for
    from .registry import get_harness, has_backend

    if not has_backend(backend):
        return None
    identity = get_harness(backend).profile.model_discovery_identity
    if identity is None:
        return None
    directory = Path(working_dir) if working_dir is not None else paths_for(owner).workspace.resolve()
    try:
        stat = directory.stat()
        inode = stat.st_dev, stat.st_ino
    except OSError:
        inode = None
    return str(directory), inode, identity(str(directory))


SESSION_OVERRIDE_FIELDS = ("model", "reasoning_effort", "service_tier", "credential_id")


def effective_settings(session: Any, agent: Mapping[str, Any] | None) -> dict[str, Any]:
    """Resolve overrides using the source saved when the engine was chosen."""
    read = session.get if isinstance(session, Mapping) else lambda field, default=None: getattr(session, field, default)
    defaults = (agent or {}) if read("defaults_source", "agent") == "agent" else {}
    return {field: read(field) or defaults.get(field) for field in SESSION_OVERRIDE_FIELDS}


ControlSupport = Literal["unknown", "supported", "unsupported"]


@dataclass(frozen=True)
class NativeModelDefaults:
    model: str
    reasoning_effort: str | None


@dataclass
class ModelOption:
    id: str
    name: str
    reasoning_efforts: list[str] = field(default_factory=list)
    default_reasoning_effort: str | None = None
    service_tiers: list[str] = field(default_factory=list)
    reasoning_effort_support: ControlSupport = "unknown"
    service_tier_support: ControlSupport = "unknown"
    reasoning_effort_labels: dict[str, str] = field(default_factory=dict)


@dataclass
class ModelSettings:
    models: list[ModelOption] = field(default_factory=list)
    reasoning_efforts: list[str] = field(default_factory=list)
    default_model: str | None = None
    default_reasoning_effort: str | None = None
    service_tiers: list[str] = field(default_factory=list)
    default_service_tier: str | None = None
    catalog_error: str | None = None
    saved_model_options: list[ModelOption] = field(default_factory=list)
    reasoning_effort_support: ControlSupport | None = None
    models_verified: bool | None = None
    selected_model_verified: bool | None = None

    def __post_init__(self) -> None:
        # Hidden models constrain validation. Only explicitly requested saved
        # IDs are projected for editing; they stay out of the picker.
        self._known_models = {model.id: model for model in self.models}

    def add_model(self, option: ModelOption, *, visible: bool) -> None:
        self._known_models[option.id] = option
        if visible:
            self.models.append(option)

    def options_for_saved_models(self, model_ids: list[str]) -> list[ModelOption]:
        visible = {model.id for model in self.models}
        return [self._known_models[model_id] for model_id in dict.fromkeys(model_ids)
                if model_id in self._known_models and model_id not in visible]

    def efforts_for(self, model: str | None) -> list[str]:
        selected = model or self.default_model
        option = self._known_models.get(selected) if selected else None
        return option.reasoning_efforts if option else self.reasoning_efforts

    def tiers_for(self, model: str | None) -> list[str]:
        selected = model or self.default_model
        option = self._known_models.get(selected) if selected else None
        return option.service_tiers if option else self.service_tiers


class ModelControlError(ValueError):
    """A nonempty control cannot be honored by the selected runtime/model."""

    def __init__(self, field: Literal['reasoning_effort', 'service_tier'], detail: str) -> None:
        super().__init__(detail)
        self.field = field

    def describe(self, backend: str, *, inherited: bool) -> str:
        source, entry = ('Agent default', 'Agent settings') if inherited else ('session override', 'session /model settings')
        return f'{backend}: {self.field} from {source}. {self} Edit {entry}.'


async def validate_saved_controls(
    db: Database, backend: str, credential: str | None, user_id: str | None,
    *, model: str | None, effort: str | None, tier: str | None, working_dir: str | None = None,
    account_bearer: str | None = None, require_live: ModelAdmission | None = None,
) -> None:
    if effort is None and tier is None:
        return
    from .registry import get_harness

    harness = get_harness(backend)
    if tier is not None and harness.profile.discover_model_settings is not None:
        # Dynamic effort has separate evidence. AGY's static settings
        # establish that its account plan is independent of inference speed.
        validate_controls(harness.model_settings(), model, None, tier)
    catalog = await model_settings_for(
        db, backend, credential, user_id, working_dir=working_dir, model=model or "",
        account_bearer=account_bearer, require_live=require_live,
    )
    validate_controls(catalog, model, effort, tier)


def validate_controls(
    settings: ModelSettings, model: str | None, effort: str | None, tier: str | None, *, allow_unknown: bool = False,
) -> None:
    """Validate saved controls, deferring incomplete evidence only during run preparation."""
    selected = model or settings.default_model or 'runtime default'
    option = settings._known_models.get(selected)
    # Synchronous profiles retain their existing runtime fallback for custom
    # model IDs. An asynchronous catalog explicitly marks incomplete evidence.
    support = option.reasoning_effort_support if option else settings.reasoning_effort_support
    if effort and support == "unknown":
        if not allow_unknown:
            raise ModelControlError('reasoning_effort', f'Reasoning effort cannot be verified for model {selected!r} right now.')
        effort = None
    controls: tuple[tuple[Literal['reasoning_effort', 'service_tier'], str | None, list[str], str], ...] = (
        ('reasoning_effort', effort, settings.efforts_for(model), 'Reasoning effort'),
        ('service_tier', tier, settings.tiers_for(model), 'Fast speed' if tier == 'fast' else 'Speed'),
    )
    for control_field, value, allowed, label in controls:
        if value and value not in allowed:
            detail = (
                f'{label} {value!r} is unavailable for model {selected!r}. Choose one of: {", ".join(allowed)}.'
                if allowed else f'This backend does not offer {label.lower()} controls for model {selected!r}.'
            )
            raise ModelControlError(control_field, detail)
