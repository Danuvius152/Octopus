"""`Harness` — the single front door for all model/runtime interaction.

One concrete class, parameterized by a `RuntimeProfile`. Feature code goes
through it for everything: creating per-turn runs, lean one-shot model
calls, login, and transcript export/import. Per-framework behavior is the
profile's data + collaborators — there are no harness subclasses.

Callers use the profile's optional transcript codec for native handoff and pull.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import secrets
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Hashable,
    Iterable,
    Mapping,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import Any
from weakref import WeakValueDictionary

from ..config import settings
from ..diagnostics import credential_literals, diagnostic_text
from ..process_groups import BACKEND_RETIRE_TIMEOUT, child_environment
from ..unicode_text import display_text
from .assembly import assemble_turn
from .events import (
    FailureClassification,
    HarnessCredential,
    HarnessOneshotError,
    HarnessPreparationError,
)
from .fork import ForkArtifact, ForkCheckpoint, ForkHooks
from .launch_limits import LaunchConfigurationError, validate_launch
from .login import LoginDriver
from .managed_process import (
    DEFAULT_STREAM_LIMIT,
    ManagedExecutionTimeout,
    ManagedOperation,
    ManagedProcesses,
    ProbeLaunchCheck,
    RetirementUnconfirmed,
    execution_budget,
    probe_exit_error,
)
from .model_settings import (
    ModelOption,
    ModelSettings,
    NativeDefaultsPublisher,
    NativeModelDefaults,
    NativeModelEvidence,
)
from .profile import (
    ExecutionBinding,
    ManagedProbeRunner,
    OneShotContext,
    OneshotIsolation,
    RuntimeProfile,
    SpawnAuthorizer,
)
from .quota import LIMIT, Login, Reading, Unverified
from .run import HarnessRun, RunConfig
from .spawn import launch_environment, launch_secrets, which_with_fallback

logger = logging.getLogger(__name__)

_MODEL_CACHE_TTL = 60.0
_MODEL_CACHE_SIZE = 128
_ONESHOT_PIPE_BYTES = 4 * 1024 * 1024
type _ModelKey = tuple[Hashable, str | None, Hashable, str | None]
type _NativeModelScope = tuple[Hashable, Hashable]


@dataclass
class _ModelDiscoveryFlight:
    task: asyncio.Task[ModelSettings]
    refresh: bool
    waiters: int = 0


@dataclass
class _ModelDiscoveryState:
    # Readers join only their authority's current producer. Publication
    # order, in contrast, belongs to the shared native target.
    generations: dict[Hashable, object] = field(default_factory=dict)
    published_at: float = float("-inf")
    # A host lookup may only learn which target it observed at completion.
    observed_targets: dict[str, _ModelTargetState] = field(default_factory=dict)


@dataclass(frozen=True)
class _ModelObservation:
    catalog: ModelSettings
    launched_at: float
    expires_at: float
    model: str | None
    target: _ModelTargetState | None
    # Keep startup control changes available to overlapping observations.
    startup_target: _ModelTargetState | None

    @property
    def refused(self) -> bool:
        return self.catalog.models_verified is True and self.catalog.selected_model_verified is False

    @property
    def superseded(self) -> bool:
        if self.target is None:
            return False
        if self.refused:
            return self.target.confirmed_at > self.launched_at
        if self.catalog.selected_model_verified is not True:
            return False
        return self.target.unavailable_at > self.launched_at or (
            self.target.startup_conflict_at(tuple(self.catalog.efforts_for(self.model))) > self.launched_at
        )


@dataclass
class _ModelTargetState:
    confirmed_at: float = float("-inf")
    unavailable_at: float = float("-inf")
    latest_startup: tuple[float, tuple[str, ...]] | None = None
    other_startup_at: float = float("-inf")

    def observe_startup(self, launched_at: float, efforts: tuple[str, ...]) -> None:
        latest = self.latest_startup
        if latest is None:
            self.latest_startup = (launched_at, efforts)
        elif launched_at >= latest[0]:
            # Retain the most recent launch with efforts different from the
            # latest list, so restored values cannot revive an older proof.
            if efforts != latest[1]:
                self.other_startup_at = latest[0]
            self.latest_startup = (launched_at, efforts)
        elif efforts != latest[1]:
            self.other_startup_at = max(self.other_startup_at, launched_at)

    def startup_conflict_at(self, efforts: tuple[str, ...]) -> float:
        latest = self.latest_startup
        return latest[0] if latest is not None and efforts != latest[1] else self.other_startup_at


@dataclass
class _ExecutionModelState:
    identity: Hashable
    current: tuple[float, NativeModelDefaults] | None = None

    def observe(self, started: float, defaults: NativeModelDefaults) -> None:
        if self.current is None or started >= self.current[0]:
            self.current = (started, defaults)


@dataclass
class _NativeModelState:
    scope: _NativeModelScope
    directory_revision: str
    current: tuple[float, NativeModelDefaults] | None = None
    execution: _ExecutionModelState | None = None
    # Retain selection history while an observation or producer can still use it.
    targets: WeakValueDictionary[str, _ModelTargetState] = field(default_factory=WeakValueDictionary)

    def target(self, model: str) -> _ModelTargetState:
        state = self.targets.get(model)
        if state is None:
            state = _ModelTargetState()
            self.targets[model] = state
        return state


_REFUSAL_CODES = {
    "invalid_request", "invalid_request_error", "bad_request", "model_not_found", "model_unavailable", "not_found_error",
    "unsupported_model", "permission_denied", "permission_error", "usage_limit_reached",
    "usage_limit_exceeded", "quota_exceeded", "insufficient_quota", "billing_error",
}
PERSONAL_QUOTA_PHRASES = (
    "insufficient quota",
    "insufficient credits", "credit balance is too low", "usage limit reached", "usage limit exceeded",
    "reached your usage limit", "hit your usage limit", "exceeded your quota", "exceeded your current quota",
    "insufficient_quota", "out of credits",
)
_REFUSAL_PHRASES = (
    "api error: 400", "invalid_request_error", "invalid request", "model not found", "model is unavailable",
    "model unavailable", "model is not available", "unsupported model", "does not exist or you do not have access",
    "api error: 403", "permission denied", "permission_error", *PERSONAL_QUOTA_PHRASES,
)


def classify_failure(profile: RuntimeProfile, messages: Iterable[str | None], *,
                     code: str | None = None) -> FailureClassification:
    """Classify one owned provider failure before display formatting or truncation."""
    if code in {"unauthorized", "auth_error", "authentication_error", "authentication_failed"}:
        return "auth"
    if code in _REFUSAL_CODES:
        return "refused"
    if code in profile.transient_error_codes:
        return "transient"
    # Evaluate each original string in isolation. Never join fragments into evidence.
    result: FailureClassification = "checked_no_evidence"
    for message in messages:
        if not message:
            continue
        low = message.lower()
        if any(p in low for p in profile.auth_error_patterns):
            return "auth"
        if any(p in low for p in _REFUSAL_PHRASES):
            result = "refused"
        elif result != "refused" and any(p in low for p in profile.stale_session_patterns):
            result = "stale_session"
        elif result == "checked_no_evidence" and any(p in low for p in profile.transient_error_patterns):
            result = "transient"
    return result


class Harness:
    """Kind-level adapter, owning short-lived processes until confirmed retirement."""

    def __init__(self, profile: RuntimeProfile) -> None:
        self.profile = profile
        self._processes = ManagedProcesses(profile.backend)
        self._model_settings_cache: dict[_ModelKey, _ModelObservation] = {}
        self._native_model_defaults: dict[_NativeModelScope, _NativeModelState] = {}
        self._revision_key = secrets.token_bytes(32)
        # The cache and outstanding producers/evidence own these states. A
        # cache eviction cannot erase an observation an older producer needs.
        self._native_model_states: WeakValueDictionary[_NativeModelScope, _NativeModelState] = WeakValueDictionary()
        self._execution_model_states: WeakValueDictionary[_NativeModelScope, _ExecutionModelState] = WeakValueDictionary()
        self._model_discoveries: dict[tuple[_ModelKey, Hashable, object], _ModelDiscoveryFlight] = {}
        self._model_discovery_states: dict[_ModelKey, _ModelDiscoveryState] = {}

    def open_admission(self) -> None:
        if any(not flight.task.done() for flight in self._model_discoveries.values()):
            raise RuntimeError("Cannot reopen Harness with pending model discovery")
        self._processes.open_admission()

    def drain_blockers(self) -> tuple[str, ...]:
        blockers = self._processes.drain_blockers()
        if not blockers and any(not flight.task.done() for flight in self._model_discoveries.values()):
            return ("model discovery",)
        return blockers

    def begin_shutdown(self) -> None:
        self._processes.begin_shutdown()

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        await self._processes.shutdown(timeout)
        if self._model_discoveries:
            await asyncio.gather(*(flight.task for flight in self._model_discoveries.values()), return_exceptions=True)

    @asynccontextmanager
    async def own_control_session(self, retire: Callable[[], Coroutine[Any, Any, None]]) -> AsyncIterator[None]:
        """Track a direct native session through graceful shutdown and escalation."""
        with self._processes.admit(None) as operation:
            operation.children += 1
            cancellation = None
            try:
                yield
            except asyncio.CancelledError as error:
                cancellation = error
                raise
            finally:
                try:
                    await self._processes.retire_child(operation, retire(), cancellation, timeout=BACKEND_RETIRE_TIMEOUT)
                except RetirementUnconfirmed as failure:
                    failure.propagate_cancellation(operation)
                    if operation.retirement_error is not None:
                        raise operation.retirement_error
                    raise

    def require_quota_available(self, login: Login) -> None:
        """Check abandoned native writers before consuming a quota slot."""
        self._processes.require_probe_available(login.probe_resource)

    async def read_quota(
        self, login: Login, timeout: float, authorize: SpawnAuthorizer,
        track: Callable[[asyncio.Future[None]], None], on_unverified: Callable[[], None],
    ) -> Reading:
        if login.backend != self.backend:
            raise ValueError("Incorrect quota backend")

        async def collect(process: asyncio.subprocess.Process) -> Reading:
            try:
                return await login.read(process)
            except Unverified:
                # Retirement may outlast the probe or mask the protocol error.
                on_unverified()
                raise

        with self._processes.admit(timeout, probe_resource=login.probe_resource) as operation:
            track(operation.retired)
            argv, options = login.command()
            return await self._processes.run(
                operation, argv, options, collect, authorize=authorize, interactive=self.backend == "codex",
                diagnostic_secrets=(str(login.home),), discard_stderr=True, stream_limit=LIMIT, offload_preparation=True,
            )

    def validate_resume_id(self, resume_id: str | None) -> None:
        """Check a native identity before persistence. None clears the binding."""
        if resume_id is not None and self.profile.validate_resume_id is not None:
            self.profile.validate_resume_id(resume_id)

    def model_settings(self, credential: HarnessCredential | None = None) -> ModelSettings:
        if self.profile.model_settings:
            return self.profile.model_settings(credential)
        return ModelSettings(models=[ModelOption(m, m) for m in self.profile.models])

    async def discover_model_settings(
        self, credential: HarnessCredential | None = None, *, working_dir: str | None = None,
        model: str | None = None, authorize_spawn: SpawnAuthorizer | None = None, timeout: float = 15.0,
        scope: Hashable | None = None, refresh: bool = False, cached_only: bool = False,
        native_defaults_only: bool = False, directory_fd: int | None = None, candidates_only: bool = False,
        flight_authority: Hashable = None,
        track_retirement: Callable[[asyncio.Future[None]], None] | None = None,
        execution_binding: ExecutionBinding | None = None,
    ) -> ModelSettings:
        discover = self.profile.discover_model_settings
        if discover is None:
            return self.model_settings(credential)

        # Only admission depends on other probes' retirement. Codex shares
        # one host home across queries and a separate home per explicit login.
        # Its readers remain independent. AGY keeps its native query scope.
        probe_resource: Hashable | None = None
        if self.backend == "codex":
            home = credential.home_dir if credential else None
            probe_resource = os.path.realpath(home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
        elif self.backend == "antigravity-cli":
            probe_resource = (scope, working_dir, model)
        if not cached_only and not candidates_only:
            self._processes.require_probe_available(probe_resource)

        async def collect(before_spawn: ProbeLaunchCheck | None = None) -> ModelSettings:
            try:
                with self._processes.admit(timeout, probe_resource=probe_resource) as operation:
                    if track_retirement is not None:
                        track_retirement(operation.retired)
                    probe = self._probe_runner(operation, authorize_spawn, working_dir, credential, before_spawn=before_spawn)
                    async with execution_budget(asyncio.timeout_at(operation.deadline)):
                        if native_defaults_only:
                            catalog = await discover(credential, working_dir, model, probe, authorize_spawn, defaults_only=True)
                        else:
                            catalog = await discover(credential, working_dir, model, probe, authorize_spawn)
                if failure := probe_exit_error((operation.retired,)):
                    raise failure
                return catalog
            except RetirementUnconfirmed as error:
                error.propagate_cancellation(operation)
                if failure := probe_exit_error((operation.retired,)):
                    raise failure from error
                raise HarnessOneshotError("timeout", "The model probe exited at the cleanup deadline. Retry now.") from error
            except ManagedExecutionTimeout as error:
                raise HarnessOneshotError("timeout", "Model discovery timed out") from error

        if native_defaults_only and execution_binding is not None and working_dir is not None and scope is not None:
            return await self._discover_execution_defaults(
                scope, working_dir, execution_binding, collect,
                flight_authority=flight_authority, directory_fd=directory_fd,
            )

        identity = self.profile.model_discovery_identity
        if (cached_only or candidates_only) and (identity is None or scope is None):
            return self.model_settings(credential)
        if identity is None or scope is None:
            return await collect()
        if self._processes.closing:
            raise HarnessOneshotError("unavailable", "Harness is shutting down")
        revision = identity(working_dir)
        context = (scope, working_dir, revision)
        native = self._native_model_state((scope, revision))
        requested_target = native.target(model) if model else None
        expected = os.fstat(directory_fd) if directory_fd is not None else None

        def verify_revision(executable: str | None = None, env: Mapping[str, str] | None = None) -> None:
            try:
                if expected is not None and (working_dir is None or not os.path.samestat(os.stat(working_dir), expected)):
                    raise OSError("Model discovery directory identity changed")
                if identity(working_dir) != revision or (
                    executable is not None and identity(working_dir, executable=executable, env=env) != revision
                ):
                    raise OSError("Runtime settings changed")
            except OSError as error:
                raise HarnessOneshotError(
                    "model_scope_changed", "The runtime settings changed during model discovery. Try again.",
                ) from error

        key = (*context, model)

        def host_pair_matches(catalog: ModelSettings) -> bool:
            return (catalog.native_evidence is None or native.current is None
                    or catalog.native_evidence.defaults == native.current[1])

        def remaining_ms(expires: float) -> int:
            return max(0, int((expires - time.monotonic()) * 1000))

        if candidates_only:
            def visible_names() -> ModelSettings:
                verify_revision()
                now = time.monotonic()
                # Read the latest authoritative directory at publication.
                # Neither target controls nor a fresh lifetime travel with it.
                latest = max((
                    item for cached_key, item in self._model_settings_cache.items()
                    if cached_key[:3] == context and item.expires_at > now and item.catalog.models_verified is True
                    and host_pair_matches(item.catalog)
                ), key=lambda item: item.launched_at, default=None)
                names = ModelSettings()
                names.directory_revision = native.directory_revision
                if latest is not None:
                    for model_option in latest.catalog.models:
                        names.add_model(ModelOption(model_option.id, model_option.name), visible=True)
                    names.observed_at = latest.launched_at
                    names.remaining_ms = lambda: remaining_ms(latest.expires_at)
                return names

            projection = ModelSettings()
            projection.current_projection = visible_names
            return projection

        def with_cached_defaults(result: ModelSettings) -> ModelSettings:
            if cached_defaults is not None:
                result.native_evidence = self._native_evidence(native.execution, *cached_defaults)

            def project() -> ModelSettings:
                verify_revision()
                if cached_defaults is not None:
                    self._verify_native_pair(native, *cached_defaults)
                return result

            result.current_projection = project
            return result

        cached_defaults = native.current if native.scope in self._native_model_defaults else None
        if native_defaults_only and cached_defaults is not None:
            return with_cached_defaults(ModelSettings())
        # An ACP default request and an explicit selection of that model
        # must see the same controls, including a reduced effort list.
        host_lookup = self.backend == "antigravity-cli" and model == ""
        lookup_key = (*context, native.current[1].model) if host_lookup and native.current else key
        observed = self._model_settings_cache.get(lookup_key)
        if not refresh and observed is not None and observed.expires_at > time.monotonic() and not observed.superseded:
            if observed.refused:
                if not host_lookup:
                    return observed.catalog
            elif host_pair_matches(observed.catalog):
                return observed.catalog
        if cached_only:
            return with_cached_defaults(self.model_settings(credential))

        def retain_for_host(model: str, target: _ModelTargetState) -> None:
            if host := self._model_discovery_states.get((*context, "")):
                host.observed_targets[model] = target

        async def publish(active: _ModelDiscoveryState) -> ModelSettings:
            launched_at = time.monotonic()
            execution = None

            def capture_probe_launch(executable: str, env: Mapping[str, str], interactive: bool) -> None:
                nonlocal launched_at, execution
                verify_revision(executable, env)
                if not interactive:
                    return  # CLI candidates carry no execution defaults.
                if working_dir is not None and (capture := self.profile.capture_execution_binding):
                    try:
                        binding = capture(working_dir, executable)
                    except HarnessPreparationError:
                        # Directory display and settings validation still use the stat revision.
                        pass
                    else:
                        binding.verify_environment(env)
                        execution = self._execution_model_state(scope, binding.identity)
                launched_at = time.monotonic()

            catalog = await collect(capture_probe_launch)
            verify_revision()
            if catalog.default_model:
                defaults = NativeModelDefaults(catalog.default_model, catalog.default_reasoning_effort)
                self._remember_native_model_defaults(native, launched_at, defaults, execution=execution)
                catalog.native_evidence = self._native_evidence(execution, launched_at, defaults)
            if (catalog.default_model and (catalog.withdrawn_default or catalog.startup_efforts is not None)
                    and time.monotonic() < launched_at + _MODEL_CACHE_TTL):
                default_target = native.target(catalog.default_model)
                retain_for_host(catalog.default_model, default_target)
                if catalog.withdrawn_default:
                    default_target.unavailable_at = max(default_target.unavailable_at, launched_at)
                elif catalog.startup_efforts is not None:
                    default_target.observe_startup(launched_at, catalog.startup_efforts)
            target_key = (*context, catalog.default_model) if host_lookup and catalog.default_model else key
            record(target_key, catalog, launched_at, active)
            return catalog

        def record(target_key: _ModelKey, catalog: ModelSettings, launched_at: float,
                   active: _ModelDiscoveryState) -> None:
            target_model = target_key[3]
            target = requested_target
            if target_key != key and target_model:
                target = native.target(target_model)
            startup_target = native.target(catalog.default_model) if catalog.default_model else None
            observation = _ModelObservation(catalog, launched_at, launched_at + _MODEL_CACHE_TTL,
                                            target_model, target, startup_target)
            catalog.directory_revision = native.directory_revision
            # An incomplete effort can explain a failed preview, but cannot
            # replace good controls. A complete target refusal can.
            authoritative = catalog.unverified_control is None and (
                catalog.models_verified is True or catalog.catalog_error is None
            )
            if authoritative:
                catalog.observed_at = observation.launched_at
                catalog.remaining_ms = lambda: remaining_ms(observation.expires_at)

            def project() -> ModelSettings:
                verify_revision()
                if authoritative and time.monotonic() >= observation.expires_at:
                    raise HarnessOneshotError("unavailable", "Model verification expired. Check the current settings again.")
                refusal_projection = bool(target_key[3]) and observation.refused and not host_pair_matches(catalog)
                if catalog.native_evidence is not None and not refusal_projection:
                    self._verify_native_pair(native, launched_at, catalog.native_evidence.defaults)
                latest = self._model_settings_cache.get(target_key)
                if (authoritative and catalog.models_verified is True and latest is None
                        or (latest is not None and latest.launched_at > observation.launched_at and latest.catalog != catalog)
                        or observation.superseded):
                    raise HarnessOneshotError("unavailable", "The model directory changed during verification. Try again.")
                if refusal_projection:
                    # The refusal still applies to the explicit target. Its
                    # model list and options belong to a superseded snapshot.
                    assert native.current is not None
                    _, current = native.current
                    refusal = ModelSettings(
                        default_model=current.model, default_reasoning_effort=current.reasoning_effort,
                        reasoning_effort_support="unknown", models_verified=False,
                        selected_model_verified=False, catalog_error=catalog.catalog_error,
                    )
                    refusal.directory_revision = native.directory_revision
                    refusal.observed_at = catalog.observed_at
                    refusal.remaining_ms = catalog.remaining_ms
                    refusal.current_projection = project
                    return refusal
                return catalog

            catalog.current_projection = project
            if not authoritative or time.monotonic() >= observation.expires_at:
                return
            if observation.refused and target is not None and target_model is not None:
                target.unavailable_at = max(target.unavailable_at, launched_at)
                retain_for_host(target_model, target)
            if (observation.superseded or launched_at < active.published_at
                    or (catalog.selected_model_verified is True and not host_pair_matches(catalog))):
                return
            # The two request forms have separate producers. Preserve
            # ordering if this cache entry is evicted during another probe.
            active.published_at = launched_at
            if self.backend == "antigravity-cli" and target_model == catalog.default_model and catalog.default_model:
                alias = target_key if host_lookup else (*context, "")
                if other := self._model_discovery_states.get(alias):
                    other.published_at = max(other.published_at, launched_at)
            previous = self._model_settings_cache.get(target_key)
            if previous is not None and launched_at < previous.launched_at:
                return
            if target is not None and catalog.selected_model_verified is True:
                target.confirmed_at = max(target.confirmed_at, launched_at)
            self._model_settings_cache.pop(target_key, None)
            if len(self._model_settings_cache) >= _MODEL_CACHE_SIZE:
                del self._model_settings_cache[next(iter(self._model_settings_cache))]
            self._model_settings_cache[target_key] = observation

        return await self._model_discovery_flight(
            key, (flight_authority, native_defaults_only), publish, refresh=refresh, directory_fd=directory_fd,
        )

    async def _model_discovery_flight(
        self, key: _ModelKey, authority: Hashable,
        publish: Callable[[_ModelDiscoveryState], Coroutine[Any, Any, ModelSettings]],
        *, refresh: bool, directory_fd: int | None,
    ) -> ModelSettings:
        while True:
            active = self._model_discovery_states.get(key) or _ModelDiscoveryState()
            generation = active.generations.get(authority)
            flight_key = (key, authority, generation)
            flight = self._model_discoveries.get(flight_key)
            if refresh and flight is not None and (not flight.refresh or flight.task.done() or flight.task.cancelling()):
                flight = None
            if flight is None or not flight.task.cancelling():
                break
            await asyncio.wait((flight.task,))
            if self._model_discoveries.get(flight_key) is flight:
                del self._model_discoveries[flight_key]
        if flight is None:
            if self._processes.closing:
                raise HarnessOneshotError("unavailable", "Harness is shutting down")
            if len(self._model_discoveries) >= 32:
                raise HarnessOneshotError("unavailable", "Model discovery is busy. Try again shortly.")
            # The producer enters ManagedProcesses in its own task. Cancelling
            # a caller only detaches that caller from the result.
            held_fd = os.dup(directory_fd) if directory_fd is not None else None
            self._model_discovery_states[key] = active
            generation = active.generations[authority] = object()
            flight_key = (key, authority, generation)
            pending = asyncio.create_task(publish(active), name=f"{self.backend}-model-discovery")
            flight = _ModelDiscoveryFlight(pending, refresh=refresh)
            self._model_discoveries[flight_key] = flight

            def finished(task: asyncio.Task[ModelSettings]) -> None:
                if held_fd is not None:
                    os.close(held_fd)
                current = self._model_discoveries.get(flight_key)
                if current is not None and current.task is task:
                    del self._model_discoveries[flight_key]
                if active.generations.get(authority) is generation:
                    del active.generations[authority]
                if not any(other[0] == key for other in self._model_discoveries):
                    self._model_discovery_states.pop(key, None)
                if not task.cancelled():
                    task.exception()

            pending.add_done_callback(finished)
        flight.waiters += 1
        try:
            return await asyncio.shield(flight.task)
        finally:
            flight.waiters -= 1
            if not flight.waiters and not flight.task.done() and not flight.task.cancelling():
                flight.task.cancel()

    def _native_model_state(self, scope: _NativeModelScope) -> _NativeModelState:
        state = self._native_model_states.get(scope)
        if state is None:
            # A read-only miss can release the weak state before the first
            # probe. Keep the initial revision stable without retaining misses
            # or exposing account, directory or environment details.
            revision = hashlib.blake2b(
                repr(scope).encode("utf-8", "backslashreplace"), key=self._revision_key, digest_size=12,
            ).hexdigest()
            state = _NativeModelState(scope, revision)
            self._native_model_states[scope] = state
        return state

    async def _discover_execution_defaults(
        self, scope: Hashable, working_dir: str, binding: ExecutionBinding,
        collect: Callable[[ProbeLaunchCheck], Awaitable[ModelSettings]],
        *, flight_authority: Hashable, directory_fd: int | None,
    ) -> ModelSettings:
        if self._processes.closing:
            raise HarnessOneshotError("unavailable", "Harness is shutting down")
        state = self._execution_model_state(scope, binding.identity)

        def verify_current() -> None:
            binary = self.profile.turn_binary() if self.profile.turn_binary else self.profile.binary
            binding.verify(working_dir, which_with_fallback(binary) or binary)

        def project() -> ModelSettings:
            verify_current()
            assert state.current is not None
            started, defaults = state.current
            result = ModelSettings()
            result.native_evidence = self._native_evidence(state, started, defaults)
            result.current_projection = project
            return result

        async def publish(_: _ModelDiscoveryState) -> ModelSettings:
            launched_at = time.monotonic()

            def bind_probe(executable: str, env: Mapping[str, str], interactive: bool) -> None:
                nonlocal launched_at
                binding.verify(working_dir, executable)
                binding.verify_environment(env)
                launched_at = time.monotonic()

            catalog = await collect(bind_probe)
            identify = self.profile.model_discovery_identity
            revision = identify(working_dir) if identify is not None else None
            verify_current()
            if not catalog.default_model:
                return catalog
            defaults = NativeModelDefaults(catalog.default_model, catalog.default_reasoning_effort)
            if identify is not None and identify(working_dir) == revision:
                native = self._native_model_state((scope, revision))
                self._remember_native_model_defaults(native, launched_at, defaults, execution=state)
            else:
                state.observe(launched_at, defaults)
            return project()

        if state.current is not None:
            return project()
        key = (scope, working_dir, ("execution", binding.identity), "")
        return await self._model_discovery_flight(
            key, flight_authority, publish, refresh=False, directory_fd=directory_fd,
        )

    def _execution_model_state(self, scope: Hashable, identity: Hashable) -> _ExecutionModelState:
        key = scope, identity
        state = self._execution_model_states.get(key)
        if state is None:
            state = _ExecutionModelState(identity)
            self._execution_model_states[key] = state
        return state

    def _remember_native_model_defaults(
        self, state: _NativeModelState, started: float, defaults: NativeModelDefaults, *,
        execution: _ExecutionModelState | None,
    ) -> None:
        if execution is not None:
            execution.observe(started, defaults)
        previous = state.current
        # A slower target-model probe can complete after a more recent new.
        if previous is not None and started < previous[0]:
            return
        # Revision-scoped evidence stays usable after the picker cache expires.
        if previous is not None and previous[1] != defaults:
            state.directory_revision = secrets.token_hex(12)
        state.current = (started, defaults)
        state.execution = execution
        self._native_model_defaults.pop(state.scope, None)
        if len(self._native_model_defaults) >= _MODEL_CACHE_SIZE:
            del self._native_model_defaults[next(iter(self._native_model_defaults))]
        self._native_model_defaults[state.scope] = state

    @staticmethod
    def _verify_native_pair(state: _NativeModelState, started: float, defaults: NativeModelDefaults) -> None:
        current = state.current
        if current is not None and current[0] > started and current[1] != defaults:
            raise HarnessOneshotError("model_scope_changed", "Antigravity's native model defaults changed. Try again.")

    @staticmethod
    def _native_evidence(
        state: _ExecutionModelState | None, started: float, defaults: NativeModelDefaults,
    ) -> NativeModelEvidence:
        def verify(identity: Hashable | None) -> None:
            if state is None or state.identity != identity:
                raise HarnessOneshotError("unavailable", "Antigravity's native model defaults changed. Try again.")
            current = state.current
            if current is not None and current[0] > started and current[1] != defaults:
                raise HarnessOneshotError("unavailable", "Antigravity's native model defaults changed. Try again.")

        return NativeModelEvidence(defaults, verify)

    def _probe_runner(self, operation: ManagedOperation, authorize: SpawnAuthorizer | None,
                      working_dir: str | None, credential: HarnessCredential | None, *,
                      before_spawn: ProbeLaunchCheck | None = None) -> ManagedProbeRunner:
        async def probe[T](
            argv: list[str], options: dict[str, Any], collect: Callable[[asyncio.subprocess.Process], Awaitable[T]],
            /, *, interactive: bool = False, stream_limit: int = DEFAULT_STREAM_LIMIT, discard_stderr: bool = False,
        ) -> T:
            if authorize is None:
                raise HarnessOneshotError("unauthorized", "A subprocess probe requires a captured launch authorization")
            source = options.get("env")
            env = (child_environment(os.environ, backend=self.backend)
                   if source is None else launch_environment(source))
            if self.backend == "codex" and operation.probe_resource is not None:
                # The catalog process must use the home admitted before the
                # authorization await, even if a configured alias moves.
                env["CODEX_HOME"] = str(operation.probe_resource)
            options = {**options, "env": env}
            secrets = credential_literals(settings.auth_token, credential.secret if credential else "",
                                          *launch_secrets(env))
            return await self._processes.run(operation, argv, self._bind_working_dir(options, working_dir), collect,
                authorize=authorize, diagnostic_secrets=secrets,
                interactive=interactive, stream_limit=stream_limit, require_cwd_authorization=True,
                before_spawn=before_spawn, discard_stderr=discard_stderr)

        return probe

    @staticmethod
    def _bind_working_dir(options: dict[str, Any], working_dir: str | None) -> dict[str, Any]:
        if options.get("cwd") not in (None, working_dir):
            raise HarnessOneshotError("unauthorized", "The launch working directory changed")
        return {**options, "cwd": working_dir}

    @property
    def backend(self) -> str:
        return self.profile.backend

    # ------------------------------------------------------------------ availability

    def is_available(self) -> bool:
        """Whether the ordinary invocation's executable resolves on this host.

        Authentication, protocol pins and independent one-shot/leaf commands
        are checked by their own invocation boundaries.
        """
        binary = self.profile.turn_binary() if self.profile.turn_binary else self.profile.binary
        return which_with_fallback(binary) is not None

    # ------------------------------------------------------------------ turns

    def create_run(self, config: RunConfig | None = None) -> HarnessRun:
        """Build the per-turn streaming run engine for this harness."""
        profile = self.runtime_profile(config)
        capture = None
        if config is not None and config.user_id is not None and profile.model_discovery_identity is not None:
            capture = partial(self._capture_model_defaults, owner=config.user_id, credential=config.credential_id)
        return HarnessRun(profile, config, capture_model_defaults=capture)

    def _capture_model_defaults(
        self, directory: os.stat_result, identity: Hashable, binding: Hashable | None, started: float, *,
        owner: str, credential: str | None,
    ) -> NativeDefaultsPublisher:
        identify = self.profile.model_discovery_identity
        assert identify is not None
        scope = owner, credential, directory.st_dev, directory.st_ino
        state = self._native_model_state((scope, identity))
        execution = self._execution_model_state(scope, binding) if binding is not None else None

        def publish(working_dir: str, current: os.stat_result, defaults: NativeModelDefaults) -> NativeModelEvidence:
            if not os.path.samestat(directory, current):
                raise HarnessPreparationError("The runtime working directory changed", error_code="working_directory_changed")
            if identify(working_dir) == identity:
                self._remember_native_model_defaults(state, started, defaults, execution=execution)
            elif execution is not None:
                # Equivalent execution observations remain useful when the
                # lightweight catalog revision has already gone stale.
                execution.observe(started, defaults)
            return self._native_evidence(execution, started, defaults)

        return publish

    def runtime_profile(self, config: RunConfig | None) -> RuntimeProfile:
        """Select the same capabilities for runtime creation and API views."""
        profile = self.profile
        if config is not None and config.transport is not None:
            if profile.select_transport is None:
                raise ValueError(f"{profile.backend} does not select transports")
            profile = profile.select_transport(profile, config.transport)
        return profile

    def validate_configuration(self, config: RunConfig) -> None:
        """Validate the known static render without resolving or launching a CLI.
        Final dynamic instructions, MCP entries and environment are checked again
        by prepare_spawn with the actual invocation.
        """
        profile = self.runtime_profile(config)
        ctx = assemble_turn(profile, config, "", ".", work_id=config.work_id)
        argv, kwargs = profile.new_driver(profile).build_argv(ctx)
        validate_launch(argv, kwargs.get("env"))

    def validate_replay(self, config: RunConfig, prompt: str, working_dir: str,
                        credential: HarnessCredential | None = None) -> None:
        """Validate a known replay plus caller-supplied input reserve, without I/O.

        Unknown native defaults remain conditional; real preparation resolves
        them and the bound send checks its actual identities and bytes again.
        """
        profile = self.runtime_profile(config)
        ctx = assemble_turn(profile, config, prompt, working_dir, credential=credential,
                            run_lease_id="0" * 32, work_id=config.work_id)
        driver = profile.new_driver(profile)
        argv, kwargs = driver.build_argv(ctx)
        validate_launch(argv, kwargs.get("env"))
        driver.validate_replay(ctx)

    def is_auth_error(self, text: str, *, code: str | None = None) -> bool:
        return classify_failure(self.profile, (text,), code=code) == "auth"

    def is_stale_session_error(self, text: str) -> bool:
        return classify_failure(self.profile, (text,)) == "stale_session"

    def is_transient_error(self, text: str, *, code: str | None = None) -> bool:
        return classify_failure(self.profile, (text,), code=code) == "transient"

    @property
    def premature_exit_recovery(self) -> bool:
        """Whether the session_manager run loop should apply the Claude-CLI
        premature-exit respawn (internal quirk, not a product capability)."""
        return self.profile.premature_exit_recovery

    # ------------------------------------------------------------------ login and transcripts

    @property
    def login(self) -> LoginDriver | None:
        return self.profile.login

    @property
    def transcript_codec(self):
        return self.profile.transcript_codec

    # ------------------------------------------------------------------ fork

    @property
    def can_fork(self) -> bool:
        return self.profile.can_fork

    async def prepare_fork_copy(
        self,
        *,
        parent_working_dir: str,
        parent_resume_id: str | None,
        parent_credential: HarnessCredential | None = None,
        dest_working_dir: str,
        new_resume_id: str,
        hooks: ForkHooks | None = None,
    ) -> ForkArtifact:
        """Prepare an independent native history without executing a turn.

        File-copy adapters use `new_resume_id`; an API adapter returns its
        allocated identity and uses the original saga's hooks for checkpoints
        and host ownership. Returns a `ForkArtifact`. Falls back to
        `needs_replay=True` when the backend has no native-copy strategy or the
        parent has no transcript yet (e.g. it never ran a turn)."""
        from .fork import BackendForkNotSupported

        if not self.profile.can_fork:
            raise BackendForkNotSupported(self.backend)
        profile = self.profile
        if profile.fork_copy is None:
            return ForkArtifact(resume_id=None, needs_replay=True)
        return await profile.fork_copy(
            parent_working_dir=parent_working_dir,
            parent_resume_id=parent_resume_id,
            parent_credential=parent_credential,
            dest_working_dir=dest_working_dir,
            new_resume_id=new_resume_id,
            hooks=hooks,
        )

    async def cleanup_incomplete_fork_artifacts(
        self,
        working_dir: str,
        resume_id_hint: str | None,
        fork_id: str,
        *,
        credential: HarnessCredential | None = None,
        artifact: ForkCheckpoint | None = None,
        hooks: ForkHooks | None = None,
    ) -> None:
        """Sweep any backend-specific files a fork strategy may have left when a
        saga didn't complete (session-rewind.md §3.1, session-fork.md).
        An unknown API creation retains its row instead of guessing an identity.
        Known artifacts use their saved strategy, independent of current transport.
        No-op when the backend has no on-disk fork artifacts. `credential` lets a
        directory-backed backend (Codex / CODEX_HOME) locate its rollout store."""
        profile = self.runtime_profile(RunConfig(transport=artifact["transport"])) if artifact is not None else self.profile
        if profile.fork_cleanup is None:
            return
        await profile.fork_cleanup(working_dir, resume_id_hint, fork_id,
                                   credential=credential, artifact=artifact, hooks=hooks)

    # ------------------------------------------------------------------ one-shot

    @property
    def can_oneshot(self) -> bool:
        return self.profile.oneshot is not None

    @property
    def oneshot_isolation(self) -> OneshotIsolation | None:
        adapter = self.profile.oneshot
        return adapter.isolation if adapter is not None else None

    def require_oneshot_isolation(self, accepted: frozenset[OneshotIsolation]) -> None:
        """Check caller policy without admitting work or starting a probe."""
        if self.oneshot_isolation in accepted:
            return
        if self.profile.unavailable_oneshot_isolation in accepted:
            raise HarnessOneshotError("isolation_unavailable", "No verified launch isolation is available for this backend")
        raise HarnessOneshotError("unsupported", "The backend does not offer an accepted text isolation")

    async def run_oneshot(self, ctx: OneShotContext, *, timeout: float = 90.0) -> str:
        """Run one text operation under the caller's isolation and execution limits."""
        self.require_oneshot_isolation(ctx.accepted_isolations)
        adapter = self.profile.oneshot
        assert adapter is not None
        if adapter.isolation == "permission_denied_headless" and (adapter.prepare is None or ctx.authorize_spawn is None):
            raise HarnessOneshotError("isolation_unavailable", "The headless launch has no authorized isolation recipe")

        binary, backend = self.profile.binary, self.profile.backend
        started_at = time.monotonic()

        async def read_pipe(stream: asyncio.StreamReader, name: str) -> str:
            try:
                await stream.readexactly(_ONESHOT_PIPE_BYTES + 1)
            except asyncio.IncompleteReadError as eof:
                # Preserve undecodable bytes through the provider's JSON envelope
                # so a parser can distinguish them from a literal U+FFFD.
                preserve = name == "stdout" and ctx.output_mode == "verbatim"
                return eof.partial.decode(errors="surrogateescape" if preserve else "replace")
            raise HarnessOneshotError("bad_output", f"one-shot {name} exceeded {_ONESHOT_PIPE_BYTES} bytes")

        async def collect(process: asyncio.subprocess.Process) -> tuple[int, str, str]:
            assert process.stdout is not None and process.stderr is not None
            # Join both readers before managed retirement takes over the pipes.
            try:
                async with asyncio.TaskGroup() as readers:
                    out = readers.create_task(read_pipe(process.stdout, "stdout"))
                    err = readers.create_task(read_pipe(process.stderr, "stderr"))
            except* HarnessOneshotError as errors:
                detail = ", ".join(map(str, errors.exceptions))
                logger.warning("Harness one-shot failed provider=%s reason=%s", backend, detail)
                raise HarnessOneshotError("bad_output", detail) from errors
            return await process.wait(), out.result(), err.result()

        try:
            # Single unprepared commands budget their output wait. Preparation
            # and multi-process launches share one deadline through output.
            with self._processes.admit(timeout if adapter.prepare is not None else None, oneshot=True) as operation:
                prepared = None
                if adapter.prepare is not None:
                    probe = self._probe_runner(operation, ctx.authorize_spawn, ctx.working_dir, ctx.credential)
                    async with execution_budget(asyncio.timeout_at(operation.deadline)):
                        prepared = await adapter.prepare(ctx, probe)
                    if prepared is None:
                        raise HarnessOneshotError("isolation_unavailable", "Text preparation returned no launch recipe")
                operation.check_launch()
                argv, options = adapter.build_argv(ctx, prepared)
                env = launch_environment(options.get("env"))
                options = {**options, "env": env}
                diagnostic_secrets = credential_literals(
                    settings.auth_token, ctx.credential.secret if ctx.credential else "", *launch_secrets(env),
                )
                control_argv = None
                if prepared is not None:
                    options = self._bind_working_dir(options, ctx.working_dir)
                elif "control_argv" in options:
                    options = dict(options)
                    control_argv = options.pop("control_argv")
                    operation.deadline = asyncio.get_running_loop().time() + timeout
                returncode, stdout, stderr = await self._processes.run(
                    operation, argv, options, collect, authorize=ctx.authorize_spawn,
                    control_argv=control_argv,
                    diagnostic_secrets=diagnostic_secrets, prepared=prepared,
                    collection_timeout=timeout if operation.deadline is None else None,
                    require_cwd_authorization=prepared is not None,
                )
        except FileNotFoundError:
            raise HarnessOneshotError("not_found", f"{binary} CLI not found") from None
        except LaunchConfigurationError as error:
            raise HarnessOneshotError("configuration", str(error)) from error
        except RetirementUnconfirmed as error:
            error.propagate_cancellation(operation)
            raise HarnessOneshotError(
                "exit_unconfirmed", "Could not confirm that the text helper stopped.",
            ) from None
        except ManagedExecutionTimeout as error:
            raise HarnessOneshotError("timeout", "one-shot call timed out") from error

        if returncode >= 0 and adapter.classify_failure is not None:
            failure = adapter.classify_failure(returncode, stdout, stderr)
            if failure is not None:
                raise HarnessOneshotError(failure)
        if returncode != 0:
            logger.warning(
                "Harness one-shot failed provider=%s exit_code=%s elapsed_ms=%s stderr=%s",
                backend, returncode, int((time.monotonic() - started_at) * 1000),
                diagnostic_text(stderr, secrets=diagnostic_secrets),
            )
            raise HarnessOneshotError("failed", "one-shot call failed")
        result = adapter.parse_stdout(stdout)
        if not result or not result.strip():
            raise HarnessOneshotError("empty", "one-shot returned an empty response")
        return result if ctx.output_mode == "verbatim" else display_text(result)
