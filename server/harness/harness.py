"""`Harness` — the single front door for all model/runtime interaction.

One concrete class, parameterized by a `RuntimeProfile`. Feature code goes
through it for everything: creating per-turn runs, lean one-shot model
calls, login, and transcript export/import. Per-framework behavior is the
profile's data + collaborators — there are no harness subclasses.

Capabilities are *derived* from what the profile provides (e.g.
`can_export` ⇐ a transcript codec is present), not a hand-maintained flag
matrix.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from ..config import settings
from ..diagnostics import diagnostic_text
from .assembly import assemble_turn
from .events import HarnessCredential, HarnessOneshotError
from .fork import ForkArtifact, ForkCheckpoint, ForkHooks
from .launch_limits import LaunchConfigurationError, validate_launch
from .login import LoginDriver
from .managed_process import (
    ManagedExecutionTimeout,
    ManagedOperation,
    ManagedProcesses,
    execution_budget,
)
from .model_settings import ModelOption, ModelSettings, NativeModelDefaults
from .profile import (
    ManagedProbeRunner,
    OneShotContext,
    OneshotIsolation,
    RuntimeProfile,
    SpawnAuthorizer,
)
from .run import (
    HarnessRun,
    RunConfig,
    _which_with_fallback,
)

logger = logging.getLogger(__name__)

_MODEL_CACHE_TTL = 60.0
_MODEL_CACHE_SIZE = 128
type _ModelKey = tuple[Hashable, str | None, Hashable, str | None]


def _remember[K, V](cache: dict[K, tuple[float, V]], key: K, value: V, *, observed_at: float) -> None:
    cache.pop(key, None)
    if len(cache) >= _MODEL_CACHE_SIZE:
        del cache[next(iter(cache))]
    cache[key] = observed_at + _MODEL_CACHE_TTL, value


@dataclass
class _ModelDiscoveryFlight:
    task: asyncio.Task[ModelSettings]
    refresh: bool
    waiters: int = 0


class Harness:
    """Kind-level adapter, owning short-lived processes until confirmed retirement."""

    def __init__(self, profile: RuntimeProfile) -> None:
        self.profile = profile
        self._processes = ManagedProcesses(profile.backend)
        self._model_settings_cache: dict[_ModelKey, tuple[float, ModelSettings]] = {}
        self._native_model_defaults: dict[tuple[Hashable, str | None, Hashable], tuple[float, NativeModelDefaults]] = {}
        self._model_discoveries: dict[tuple[_ModelKey, Hashable, object], _ModelDiscoveryFlight] = {}
        self._model_generations: dict[_ModelKey, object] = {}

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

    def model_settings(self, credential: HarnessCredential | None = None) -> ModelSettings:
        if self.profile.model_settings:
            return self.profile.model_settings(credential)
        return ModelSettings(models=[ModelOption(m, m) for m in self.profile.models])

    async def discover_model_settings(
        self, credential: HarnessCredential | None = None, *, working_dir: str | None = None,
        model: str | None = None, authorize_spawn: SpawnAuthorizer | None = None, timeout: float = 15.0,
        scope: Hashable | None = None, refresh: bool = False, cached_only: bool = False,
        native_defaults_only: bool = False, directory_fd: int | None = None,
        flight_authority: Hashable = None,
        track_retirement: Callable[[asyncio.Future[None]], None] | None = None,
    ) -> ModelSettings:
        discover = self.profile.discover_model_settings
        if discover is None:
            return self.model_settings(credential)

        async def collect() -> ModelSettings:
            try:
                with self._processes.admit(timeout) as operation:
                    if track_retirement is not None:
                        track_retirement(operation.retired)
                    probe = self._probe_runner(operation, authorize_spawn, working_dir, credential)
                    async with execution_budget(asyncio.timeout_at(operation.deadline)):
                        return await discover(credential, working_dir, model, probe)
            except ManagedExecutionTimeout as error:
                raise HarnessOneshotError("timeout", "Model discovery timed out") from error

        identity = self.profile.model_discovery_identity
        if cached_only and (identity is None or scope is None):
            return self.model_settings(credential)
        if identity is None or scope is None:
            return await collect()
        if self._processes.closing:
            raise HarnessOneshotError("unavailable", "Harness is shutting down")
        context = (scope, working_dir, identity(working_dir))
        key = (*context, model)
        if refresh:
            self._model_settings_cache.pop(key, None)
            current = self._model_generations.get(key)
            flight = self._model_discoveries.get((key, flight_authority, current)) if current is not None else None
            if current is not None and (
                flight is None or not flight.refresh or flight.task.done() or flight.task.cancelling()
            ):
                self._model_generations[key] = object()
        if native_defaults_only:
            native = self._native_model_defaults.get(context)
            if native is not None and native[0] > time.monotonic():
                defaults = native[1]
                return ModelSettings(default_model=defaults.model, default_reasoning_effort=defaults.reasoning_effort)
        cached = self._model_settings_cache.get(key)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        if cached_only:
            return self.model_settings(credential)

        async def publish() -> ModelSettings:
            started = time.monotonic()
            catalog = await collect()
            if identity(working_dir) != context[2]:
                raise HarnessOneshotError("unavailable", "The runtime settings changed during model discovery. Try again.")
            if self._model_generations.get(key) is generation:
                if catalog.default_model:
                    defaults = NativeModelDefaults(catalog.default_model, catalog.default_reasoning_effort)
                    self._remember_native_model_defaults(context, started, defaults)
                previous = self._model_settings_cache.get(key)
                if catalog.catalog_error is None and (previous is None or started + _MODEL_CACHE_TTL >= previous[0]):
                    _remember(self._model_settings_cache, key, catalog, observed_at=started)
            return catalog

        while True:
            generation = self._model_generations.get(key) or object()
            flight_key = (key, flight_authority, generation)
            flight = self._model_discoveries.get(flight_key)
            if flight is None or not flight.task.cancelling():
                break
            await asyncio.wait((flight.task,))
            if self._model_discoveries.get(flight_key) is flight:
                del self._model_discoveries[flight_key]
        if flight is None:
            if len(self._model_discoveries) >= 32:
                raise HarnessOneshotError("unavailable", "Model discovery is busy. Try again shortly.")
            # The producer enters ManagedProcesses in its own task. Cancelling
            # a caller only detaches that caller from the result.
            held_fd = os.dup(directory_fd) if directory_fd is not None else None
            self._model_generations[key] = generation
            pending = asyncio.create_task(publish(), name=f"{self.backend}-model-discovery")
            flight = _ModelDiscoveryFlight(pending, refresh=refresh)
            self._model_discoveries[flight_key] = flight

            def finished(task: asyncio.Task[ModelSettings]) -> None:
                if held_fd is not None:
                    os.close(held_fd)
                current = self._model_discoveries.get(flight_key)
                if current is not None and current.task is task:
                    del self._model_discoveries[flight_key]
                if not any(other[0] == key for other in self._model_discoveries):
                    self._model_generations.pop(key, None)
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

    def _remember_native_model_defaults(
        self, context: tuple[Hashable, str | None, Hashable], started: float, defaults: NativeModelDefaults,
    ) -> None:
        previous = self._native_model_defaults.get(context)
        # A slower target-model probe can complete after a more recent new.
        if previous is None or started + _MODEL_CACHE_TTL >= previous[0]:
            _remember(self._native_model_defaults, context, defaults, observed_at=started)

    def _probe_runner(self, operation: ManagedOperation, authorize: SpawnAuthorizer | None,
                      working_dir: str | None, credential: HarnessCredential | None) -> ManagedProbeRunner:
        async def probe[T](
            argv: list[str], options: dict[str, Any], collect: Callable[[asyncio.subprocess.Process], Awaitable[T]],
            /, *, interactive: bool = False,
        ) -> T:
            if authorize is None:
                raise HarnessOneshotError("unauthorized", "A subprocess probe requires a captured launch authorization")
            return await self._processes.run(operation, argv, self._bind_working_dir(options, working_dir), collect,
                authorize=authorize, diagnostic_secrets=(settings.auth_token, credential.secret if credential else ""),
                interactive=interactive, require_cwd_authorization=True)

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
        return _which_with_fallback(binary) is not None

    # ------------------------------------------------------------------ turns

    def create_run(self, config: RunConfig | None = None) -> HarnessRun:
        """Build the per-turn streaming run engine for this harness."""
        profile = self.runtime_profile(config)
        capture = None
        if config is not None and config.user_id is not None and profile.model_discovery_identity is not None:
            capture = partial(self._capture_model_defaults, owner=config.user_id, credential=config.credential_id)
        return HarnessRun(profile, config, capture_model_defaults=capture)

    def _capture_model_defaults(
        self, working_dir: str, process_id: int, *, owner: str, credential: str | None,
    ) -> Callable[[NativeModelDefaults], None] | None:
        identify = self.profile.model_discovery_identity
        if identify is None:
            return None
        directory = Path(working_dir)
        try:
            expected = directory.stat()
            if directory.resolve() != directory or not os.path.samestat(expected, os.stat(f"/proc/{process_id}/cwd")):
                return None
        except OSError:
            return None
        scope = owner, credential, expected.st_dev, expected.st_ino
        identity = identify(working_dir)
        started = time.monotonic()

        def publish(defaults: NativeModelDefaults) -> None:
            try:
                current = directory.stat()
            except OSError:
                return
            if (current.st_dev, current.st_ino) == scope[2:] and identify(working_dir) == identity:
                self._remember_native_model_defaults((scope, working_dir, identity), started, defaults)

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
        """Classify provider failure evidence using typed codes first, then
        the profile's case-insensitive auth text patterns. Callers supply a
        failed execution's provider error/stderr, not arbitrary tool content.
        See docs/implemented/harness-credential-reauth.md; pure, no I/O.
        """
        if code in {"unauthorized", "auth_error"}:
            return True
        if code in self.profile.transient_error_codes or code in {
            "usage_limit_reached", "usage_limit_exceeded", "quota_exceeded", "permission_denied",
        }:
            return False
        if not text or not self.profile.auth_error_patterns:
            return False
        low = text.lower()
        return any(p in low for p in self.profile.auth_error_patterns)

    def is_stale_session_error(self, text: str) -> bool:
        """Whether `text` says the engine has no such conversation — i.e. the
        session's stored resume id is dangling. Same case-insensitive
        substring match as the other predicates; pure, no I/O. Callers gate on
        the turn having failed AND a resume id being set, so a tool echoing
        the phrase can't trip it."""
        if not text or not self.profile.stale_session_patterns:
            return False
        low = text.lower()
        return any(p in low for p in self.profile.stale_session_patterns)

    def is_transient_error(self, text: str, *, code: str | None = None) -> bool:
        """Classify owned provider failure facts under the selected profile.

        Typed auth/quota/permission refusals veto reliability codes and phrases.
        Callers supply source-qualified text and gate on an actual failed attempt;
        native stderr/tool/child text is not root failure evidence. Continuation
        also requires the Owner's captured identity and retirement evidence.
        """
        if code in {"usage_limit_reached", "usage_limit_exceeded", "quota_exceeded", "unauthorized", "auth_error", "permission_denied"}:
            return False
        if code and code in self.profile.transient_error_codes:
            return True
        if not text or not self.profile.transient_error_patterns:
            return False
        low = text.lower()
        return any(p in low for p in self.profile.transient_error_patterns)

    @property
    def premature_exit_recovery(self) -> bool:
        """Whether the session_manager run loop should apply the Claude-CLI
        premature-exit respawn (internal quirk, not a product capability)."""
        return self.profile.premature_exit_recovery

    # ------------------------------------------------------------------ derived predicates

    @property
    def can_export(self) -> bool:
        return self.profile.transcript_codec is not None

    @property
    def can_import(self) -> bool:
        return self.profile.transcript_codec is not None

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
        diagnostic_secrets = (settings.auth_token, ctx.credential.secret if ctx.credential else "")

        async def collect(process: asyncio.subprocess.Process) -> tuple[int, str, str]:
            out, err = await process.communicate()
            assert process.returncode is not None
            return process.returncode, out.decode(errors="replace"), err.decode(errors="replace")

        try:
            # Existing adapters without preparation budget their output wait.
            # Prepared adapters share one deadline from admission through output.
            with self._processes.admit(timeout if adapter.prepare is not None else None) as operation:
                prepared = None
                if adapter.prepare is not None:
                    probe = self._probe_runner(operation, ctx.authorize_spawn, ctx.working_dir, ctx.credential)
                    async with execution_budget(asyncio.timeout_at(operation.deadline)):
                        prepared = await adapter.prepare(ctx, probe)
                    if prepared is None:
                        raise HarnessOneshotError("isolation_unavailable", "Text preparation returned no launch recipe")
                operation.check_launch()
                argv, options = adapter.build_argv(ctx, prepared)
                if prepared is not None:
                    options = self._bind_working_dir(options, ctx.working_dir)
                returncode, stdout, stderr = await self._processes.run(
                    operation, argv, options, collect, authorize=ctx.authorize_spawn,
                    diagnostic_secrets=diagnostic_secrets, prepared=prepared,
                    collection_timeout=timeout if adapter.prepare is None else None,
                    require_cwd_authorization=prepared is not None,
                )
        except FileNotFoundError as error:
            raise HarnessOneshotError("not_found", f"{binary} CLI not found") from error
        except LaunchConfigurationError as error:
            raise HarnessOneshotError("configuration", str(error)) from error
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
        return result
