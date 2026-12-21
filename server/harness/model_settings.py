"""Model metadata advertised by a runtime, without credentials or config contents."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Hashable, Iterator, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from ..database import Database
    from ..db.base import ConfigurationGuard
    from ..db.transaction import Transaction
    from .profile import ExecutionBinding


@dataclass(frozen=True)
class ModelAdmission:
    """The original admission checked around the final database read."""

    key: Hashable
    check: Callable[[], None]
    prepare: Callable[[], Awaitable[None]] | None = None
    track_retirement: Callable[[asyncio.Future[None]], None] | None = None
    execution_binding: ExecutionBinding | None = None


async def model_settings_for(
    database: Database, backend: str, credential_id: str | None, user_id: str | None,
    *, working_dir: str | None = None, model: str | None = None, refresh: bool = False,
    cached_only: bool = False, candidates_only: bool = False, account_bearer: str | None = None,
    native_defaults_only: bool = False, require_live: ModelAdmission | None = None,
    expected_cwd: os.stat_result | None = None, timeout: float = 15.0,
    publish_under: Callable[[], AbstractAsyncContextManager[None]] = nullcontext,
) -> ModelSettings:
    """Read the selected runtime's catalog under its account and launch authority."""
    from ..credential_bindings import validate_credential_binding
    from .events import HarnessCredential, HarnessOneshotError, HarnessPreparationError
    from .registry import get_harness

    await validate_credential_binding(database, credential_id, backend, user_id)
    harness = get_harness(backend)
    credential = None
    if credential_id and harness.profile.credential_style == "home_dir":
        from ..codex_login import codex_home_for

        credential = HarnessCredential(backend=backend, auth_type="oauth", home_dir=codex_home_for(credential_id))
    if harness.profile.discover_model_settings is None:
        return await harness.discover_model_settings(credential)
    track_retirement = require_live.track_retirement if require_live is not None else None
    check_login: Callable[[], None] | None = None
    if backend == "codex":
        if cached_only or user_id is None:
            return harness.model_settings(credential)
        if not credential_id:
            local = harness.model_settings()
            if not local.catalog_error:
                return local
        else:
            from ..codex_login import codex_login_manager

            login = codex_login_manager.require_catalog_login(credential_id)

            def check_login() -> None:
                if codex_login_manager.require_catalog_login(credential_id) != login:
                    raise HarnessOneshotError("unavailable", "The Codex sign-in changed. Try again.")

            def track_retirement(retired: asyncio.Future[None]) -> None:
                codex_login_manager.track_catalog_read(credential_id, retired)
                if require_live is not None and require_live.track_retirement is not None:
                    require_live.track_retirement(retired)

    from ..file_viewer import (
        WorkingDirectoryUnavailable,
        open_session_working_directory,
    )
    from ..users import token_digest
    from ..workspace import WorkspaceError, confine, decode_extra_roots, paths_for

    if user_id is None:
        raise HarnessOneshotError("unauthorized", "Model discovery requires an account")
    owner = user_id
    workspace = paths_for(owner).workspace
    bearer_hash = token_digest(account_bearer) if account_bearer is not None else None
    execution_binding = require_live.execution_binding if native_defaults_only and require_live is not None else None

    async def account_roots() -> list[str]:
        if account_bearer is not None:
            from ..deps import resolve_viewer_run_authority

            authority = await resolve_viewer_run_authority(account_bearer, owner, credential_id, backend, None)
            if authority is None:
                raise HarnessOneshotError("unauthorized", "Account is unavailable")
            return authority.extra_roots
        user = await database.get_viewer_run_user(owner, credential_id, backend, token_hash=None, credential_use=None)
        if user is None:
            if execution_binding is not None:
                raise HarnessPreparationError.pre_send(
                    "The account or selected credential no longer authorizes this input.", "configuration_changed",
                )
            raise HarnessOneshotError("unauthorized", "Account is unavailable")
        return decode_extra_roots(user["extra_roots"])

    async def grants() -> list[str]:
        if require_live is not None and require_live.prepare is not None:
            await require_live.prepare()
        try:
            roots = await account_roots()
        except ValueError as error:
            raise HarnessOneshotError("unauthorized", "The sign-in is unavailable.") from error
        if require_live is not None:
            require_live.check()
        if check_login is not None:
            check_login()
        return roots

    def directory_refused() -> HarnessPreparationError:
        return HarnessPreparationError.pre_send(
            "The authorized working directory changed or is unavailable.", "working_directory_changed",
        )

    roots = await grants()
    try:
        directory = confine(working_dir, user_id=owner, extra_roots=roots)
    except WorkspaceError as error:
        if execution_binding is not None:
            raise directory_refused() from error
        raise
    if working_dir is not None and directory != working_dir:
        if execution_binding is not None:
            raise directory_refused()
        raise HarnessOneshotError("unauthorized", "The discovery working directory changed")

    @contextmanager
    def open_directory(roots: list[str], expected: os.stat_result | None) -> Iterator[int]:
        try:
            with open_session_working_directory(directory, workspace, roots, expected=expected) as fd:
                yield fd
        except WorkingDirectoryUnavailable as error:
            if execution_binding is not None:
                raise directory_refused() from error
            raise

    try:
        with open_directory(roots, expected_cwd) as fd:
            expected = os.fstat(fd)

            async def authorize() -> AbstractContextManager[int]:
                return open_directory(await grants(), expected)

            catalog = await harness.discover_model_settings(
                credential, working_dir=directory, model=model, authorize_spawn=authorize, directory_fd=fd,
                scope=(owner, credential_id, expected.st_dev, expected.st_ino), refresh=refresh, cached_only=cached_only,
                candidates_only=candidates_only,
                native_defaults_only=native_defaults_only,
                flight_authority=(bearer_hash, require_live.key if require_live is not None else None), timeout=timeout,
                track_retirement=track_retirement,
                execution_binding=execution_binding,
            )
            if check_login is not None:
                def project_login() -> ModelSettings:
                    check_login()
                    return catalog

                catalog.current_projection = project_login
            async with publish_under():
                with open_directory(await grants(), expected):
                    return catalog.check_current()
    except WorkingDirectoryUnavailable as error:
        raise HarnessOneshotError("unauthorized", str(error)) from error


def model_discovery_revision(
    backend: str, owner: str | None, working_dir: str | None, effort: str | None, *, model: str | None = None,
) -> Hashable | None:
    """Check the context of a previously validated control without discovery."""
    if effort is None and (backend != "antigravity-cli" or model is None):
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
SettingSource = Literal["session", "agent", "host"]


def settings_with_sources(
    session: Any, agent: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, SettingSource]]:
    """Resolve overrides using the source saved when the engine was chosen."""
    read = session.get if isinstance(session, Mapping) else lambda field, default=None: getattr(session, field, default)
    defaults = (agent or {}) if read("defaults_source", "agent") == "agent" else {}
    ignored: tuple[str, ...] = ()
    if read("backend") == "antigravity-cli" and defaults.get("backend") not in (None, "antigravity-cli"):
        ignored = ("credential_id", "service_tier")
    effective: dict[str, Any] = {}
    sources: dict[str, SettingSource] = {}
    for name in SESSION_OVERRIDE_FIELDS:
        override = read(name)
        inherited = defaults.get(name) if name not in ignored else None
        effective[name] = override or inherited
        sources[name] = "session" if override else "agent" if inherited else "host"
    return effective, sources


def effective_settings(session: Any, agent: Mapping[str, Any] | None) -> dict[str, Any]:
    return settings_with_sources(session, agent)[0]


ControlSupport = Literal["unknown", "supported", "unsupported"]


@dataclass(frozen=True)
class NativeModelDefaults:
    model: str
    reasoning_effort: str | None

    def effort_for(self, model: str) -> str | None:
        return self.reasoning_effort if model == self.model else None


@dataclass(frozen=True)
class NativeModelEvidence:
    defaults: NativeModelDefaults
    verify: Callable[[Hashable | None], None]


type NativeDefaultsPublisher = Callable[[str, os.stat_result, NativeModelDefaults], NativeModelEvidence]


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


@dataclass(frozen=True)
class ConfigurationValue:
    value: str | None
    source: SettingSource


@dataclass(frozen=True)
class ConfigurationIssue:
    field: Literal["model", "reasoning_effort", "service_tier", "credential_id"]
    message: str


@dataclass(frozen=True)
class ConfigurationPreview:
    model: ConfigurationValue
    reasoning_effort: ConfigurationValue
    service_tier: ConfigurationValue
    credential_id: ConfigurationValue
    issue: ConfigurationIssue | None = None


class CatalogCapacityMessage(str):
    """Local capacity diagnosis safe to use in both control validation and the public catalog."""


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
    effective_configuration: ConfigurationPreview | None = None

    def __post_init__(self) -> None:
        # Hidden models constrain validation. Only explicitly requested saved
        # IDs are projected for editing; they stay out of the picker.
        self._known_models = {model.id: model for model in self.models}
        self.remaining_ms: Callable[[], int] | None = None
        self.observed_at: float | None = None
        self.directory_revision: str | None = None
        self.current_projection: Callable[[], ModelSettings] | None = None
        self.native_evidence: NativeModelEvidence | None = None
        # The same probe may have verified a different model at session/new.
        # Harness consumes this separately, never as controls for the target.
        self.initial_catalog: ModelSettings | None = None
        self.withdrawn_default = False
        self.unverified_control: Literal["model", "reasoning_effort"] | None = None

    def check_current(self) -> ModelSettings:
        return self.current_projection() if self.current_projection is not None else self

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

    def __init__(self, field: Literal["model", "reasoning_effort", "service_tier"], detail: str) -> None:
        super().__init__(detail)
        self.field = field

    def describe(self, backend: str, *, inherited: bool) -> str:
        source, entry = ('Agent default', 'Agent settings') if inherited else ('session override', 'session /model settings')
        return f'{backend}: {self.field} from {source}. {self} Edit {entry}.'

    def describe_session(self, backend: str, source: SettingSource) -> str:
        label = {"agent": "Agent default", "session": "session override", "host": "host defaults"}[source]
        return f"{backend}: {self.field} from {label}. {self} Edit session /model settings."


def resolve_antigravity_model(
    selected: str | None, defaults: NativeModelDefaults | None, models: Mapping[str, object],
) -> str:
    model = selected or (defaults.model if defaults is not None else None)
    if model is None:
        raise ModelControlError("model", "Antigravity's native model defaults cannot be verified right now.")
    if model not in models:
        raise ModelControlError("model", f"Antigravity does not offer the selected model {model!r}.")
    return model


def resolve_antigravity_effort(
    model: str, effort: str | None, option: ModelOption | None,
) -> str | None:
    if option is None or option.reasoning_effort_support == "unknown":
        raise ModelControlError("reasoning_effort", f"Reasoning effort cannot be verified for model {model!r} right now.")
    allowed = option.reasoning_efforts
    if not allowed:
        if effort is None:
            return None
        raise ModelControlError("reasoning_effort", f"This backend does not offer reasoning effort controls for model {model!r}.")
    value = effort or option.default_reasoning_effort
    if value in allowed:
        return value
    choices = ", ".join(allowed)
    if effort is None:
        raise ModelControlError("reasoning_effort", f"No default reasoning effort is verified for model {model!r}. Choose one of: {choices}.")
    raise ModelControlError("reasoning_effort", f"Reasoning effort {effort!r} is unavailable for model {model!r}. Choose one of: {choices}.")


def resolve_antigravity_catalog_model(catalog: ModelSettings, model: str | None, effort: str | None) -> str:
    if catalog.selected_model_verified is False:
        raise ModelControlError("model", "Antigravity could not verify the selected model.")
    if not catalog.models_verified:
        field = catalog.unverified_control or ("reasoning_effort" if effort is not None else "model")
        if isinstance(catalog.catalog_error, CatalogCapacityMessage):
            raise ModelControlError(field, catalog.catalog_error)
        raise ModelControlError(field, "Antigravity model settings cannot be verified right now.")
    defaults = NativeModelDefaults(catalog.default_model, catalog.default_reasoning_effort) if catalog.default_model else None
    return resolve_antigravity_model(model, defaults, catalog._known_models)


def antigravity_configuration_preview(
    catalog: ModelSettings, effective: Mapping[str, Any], sources: Mapping[str, SettingSource], *, cached_only: bool,
) -> ConfigurationPreview:
    model, effort = effective["model"], effective["reasoning_effort"]
    issue = None
    try:
        if effective["credential_id"] is not None:
            issue = ConfigurationIssue("credential_id", "Clear the conversation sign-in override to use Antigravity host sign-in.")
        else:
            validate_controls(ModelSettings(), model, None, effective["service_tier"])
            if cached_only and not catalog.models_verified and catalog.selected_model_verified is not False:
                defaults = catalog.native_evidence.defaults if catalog.native_evidence is not None else None
                if defaults is not None:
                    model = model or defaults.model
                    effort = effort or defaults.effort_for(model)
            else:
                model = resolve_antigravity_catalog_model(catalog, model, effort)
                effort = resolve_antigravity_effort(model, effort, catalog._known_models.get(model))
    except ModelControlError as error:
        issue = ConfigurationIssue(error.field, error.describe_session("antigravity-cli", sources[error.field]))

    return ConfigurationPreview(
        ConfigurationValue(model, sources["model"]),
        ConfigurationValue(effort, sources["reasoning_effort"]),
        ConfigurationValue(effective["service_tier"], sources["service_tier"]),
        ConfigurationValue(effective["credential_id"], sources["credential_id"]),
        issue,
    )


def _antigravity_save_guard(
    db: Database, owner: str, bearer: str | None, directory: str | None,
    admission: ModelAdmission | None, catalog: ModelSettings | None, conflict: Callable[[], Exception],
) -> ConfigurationGuard:
    from ..db.base import ConfigurationGuard
    from ..mcp_identity import scope_is_live, verify
    from ..users import token_digest
    from ..workspace import WorkspaceError, confine, decode_extra_roots
    from .events import HarnessOneshotError

    scope = verify(bearer)
    digest = token_digest(bearer) if bearer is not None and scope is None else None
    grant: Callable[[], dict[str, Any] | None] | None = None

    async def authorize(tx: Transaction) -> None:
        nonlocal grant
        grant = await db.viewer_run_grant_in(tx, owner, digest)
        check()

    def check() -> None:
        if scope is not None and (scope.user_id != owner or not scope_is_live(scope)):
            raise conflict()
        if admission is not None:
            admission.check()
        try:
            # Some creation paths also check the runtime before opening the
            # write transaction. The transaction itself owns the final grants.
            if grant is not None:
                user = grant()
                if user is None:
                    raise conflict()
                if directory is not None and confine(
                    directory, user_id=owner, extra_roots=decode_extra_roots(user["extra_roots"]),
                ) != directory:
                    raise conflict()
            if catalog is not None:
                catalog.check_current()
        except (HarnessOneshotError, WorkspaceError, OSError) as error:
            raise conflict() from error

    return ConfigurationGuard(check, authorize)


async def validate_saved_controls(
    db: Database, backend: str, credential: str | None, user_id: str | None,
    *, model: str | None, effort: str | None, tier: str | None, working_dir: str | None = None,
    account_bearer: str | None = None, require_live: ModelAdmission | None = None,
    conflict: Callable[[], Exception],
) -> ConfigurationGuard | None:
    from ..db.base import ConfigurationGuard
    from .events import HarnessOneshotError

    antigravity = backend == "antigravity-cli"
    if effort is None and tier is None and (not antigravity or model is None):
        if antigravity and user_id is not None and account_bearer is not None:
            return _antigravity_save_guard(db, user_id, account_bearer, working_dir, require_live, None, conflict)
        return None
    from .registry import get_harness

    harness = get_harness(backend)
    if tier is not None and antigravity:
        # Dynamic effort has separate evidence. AGY's static settings
        # establish that its account plan is independent of inference speed.
        validate_controls(harness.model_settings(), model, None, tier)
    catalog = await model_settings_for(
        db, backend, credential, user_id, working_dir=working_dir, model=model or "",
        account_bearer=account_bearer, require_live=require_live,
    )
    if antigravity:
        selected = resolve_antigravity_catalog_model(catalog, model, effort)
        resolve_antigravity_effort(selected, effort, catalog._known_models.get(selected))
        if user_id is not None:
            return _antigravity_save_guard(db, user_id, account_bearer, working_dir, require_live, catalog, conflict)
    else:
        validate_controls(catalog, model, effort, tier)
    if catalog.current_projection is None:
        return None

    def check() -> None:
        try:
            catalog.check_current()
        except HarnessOneshotError as error:
            raise conflict() from error

    async def authorize(tx: Transaction) -> None:
        try:
            await db.require_run_authority_in(tx, user_id, credential, backend)
        except ValueError as error:
            raise conflict() from error

    return ConfigurationGuard(check, authorize if credential else None)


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
