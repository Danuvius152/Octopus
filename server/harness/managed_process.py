"""Harness ownership of short-lived model and probe subprocesses."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Hashable,
    Iterable,
    Iterator,
)
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .. import process_groups
from ..aio import await_owned_task
from ..diagnostics import exception_diagnostic
from .events import HarnessOneshotError
from .launch_limits import LaunchConfigurationError, validate_launch
from .profile import OneshotLaunch, PreparedOneshot, SpawnAuthorizer
from .spawn import prepare_spawn

logger = logging.getLogger(__name__)

DEFAULT_STREAM_LIMIT = 64 * 1024
_MAX_STREAM_LIMIT = 4 * 1024 * 1024


class ManagedExecutionTimeout(TimeoutError):
    """A managed execution or collection budget expired."""


class RetirementUnconfirmed(RuntimeError):
    """The original operation still owns its exit proof."""

    def __init__(self, interruption: ManagedExecutionTimeout | asyncio.CancelledError | None) -> None:
        super().__init__("Harness process retirement remains unconfirmed")
        self.cancellation = interruption if isinstance(interruption, asyncio.CancelledError) else None

    def propagate_cancellation(self, operation: ManagedOperation) -> None:
        # Check after the execution timer withdraws its own cancellation.
        # A cancelled exit proof alone says nothing about the caller.
        observer = asyncio.current_task()
        assert observer is not None
        if self.cancellation is not None and observer.cancelling() > operation.initial_cancellations:
            raise self.cancellation


class ProbeExitError(HarnessOneshotError):
    """A safe explanation for catalog readers and sign-in deletion."""


def retirement_failure(proof: asyncio.Future[None]) -> BaseException | None:
    """A cancelled proof is a resource failure, not cancellation of its observer."""
    error = asyncio.CancelledError() if proof.cancelled() else proof.exception()
    if isinstance(error, asyncio.CancelledError):
        return RuntimeError("Harness process retirement was cancelled")
    return error


def probe_exit_error(proofs: Iterable[asyncio.Future[None]]) -> ProbeExitError | None:
    pending = False
    for proof in proofs:
        if not proof.done():
            pending = True
        elif retirement_failure(proof) is not None:
            return ProbeExitError("exit_failed", "Model probe exit could not be confirmed. Contact the administrator.")
    if pending:
        return ProbeExitError("exit_pending", "Waiting for model probe exit. Retry after cleanup.")
    return None


async def wait_for_retirement(proofs: Iterable[asyncio.Future[None]], timeout: float) -> None:
    """Wait only while success is possible. The caller inspects the original proofs at the deadline."""
    deadline = asyncio.get_running_loop().time() + timeout
    pending = set(proofs)
    while pending:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return
        done, pending = await asyncio.wait(pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        if not done or any(retirement_failure(proof) is not None for proof in done):
            return


@asynccontextmanager
async def execution_budget(timer: asyncio.Timeout) -> AsyncIterator[None]:
    """Distinguish this timer's expiry from TimeoutError raised by the work."""
    timeout_from_work = False
    try:
        async with timer:
            try:
                yield
            except TimeoutError:
                timeout_from_work = True
                raise
    except TimeoutError as error:
        if timeout_from_work:
            raise
        raise ManagedExecutionTimeout from error


@dataclass(eq=False)
class ManagedOperation:
    waiter: asyncio.Task[Any] | None
    deadline: float | None
    retired: asyncio.Future[None]
    initial_cancellations: int
    probe_resource: Hashable | None = None
    admitting: bool = True
    children: int = 0
    retirement_error: BaseException | None = None

    @property
    def has_reader(self) -> bool:
        return (self.waiter is not None and self.waiter.cancelling() <= self.initial_cancellations
                and self.retirement_error is None and not self.retired.done())

    def check_launch(self) -> None:
        if (not self.admitting or self.waiter is None
                or self.waiter.cancelling() > self.initial_cancellations):
            raise asyncio.CancelledError
        if self.deadline is not None and asyncio.get_running_loop().time() >= self.deadline:
            raise ManagedExecutionTimeout


class ManagedProcesses:
    """Admission and retirement shared by discovery and one-shot operations."""

    def __init__(self, backend: str) -> None:
        self._backend = backend
        self._operations: set[ManagedOperation] = set()
        self.closing = False

    def open_admission(self) -> None:
        if self._operations:
            raise RuntimeError("Cannot reopen Harness with unretired short-lived resources")
        self.closing = False

    def drain_blockers(self) -> tuple[str, ...]:
        return ("short-lived Harness process or private configuration retirement",) if self._operations else ()

    def begin_shutdown(self) -> None:
        self.closing = True
        for operation in self._operations:
            operation.admitting = False
            waiter = operation.waiter
            if waiter is not None and not waiter.done() and waiter.cancelling() <= operation.initial_cancellations:
                waiter.cancel("Harness shutting down")

    async def shutdown(self, timeout: float) -> None:
        self.begin_shutdown()
        owned = {operation.retired for operation in self._operations}
        if owned:
            await asyncio.wait(owned, timeout=timeout)
        for retired in owned:
            if retired.done() and (failure := retirement_failure(retired)) is not None:
                raise failure
        if any(not proof.done() for proof in owned):
            raise RuntimeError("Harness process retirement remains unconfirmed during shutdown")

    def require_probe_available(self, key: Hashable | None) -> None:
        if key is None:
            return
        # Refresh can overlap a live reader, but not its abandoned cleanup.
        blocked = (prior.retired for prior in self._operations if prior.probe_resource == key and not prior.has_reader)
        if error := probe_exit_error(blocked):
            raise error

    @contextmanager
    def admit(self, timeout: float | None, *, probe_resource: Hashable | None = None) -> Iterator[ManagedOperation]:
        if self.closing:
            raise HarnessOneshotError("unavailable", "Harness is shutting down")
        waiter = asyncio.current_task()
        assert waiter is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if timeout is not None else None
        self.require_probe_available(probe_resource)
        operation = ManagedOperation(waiter, deadline, loop.create_future(), waiter.cancelling(), probe_resource)
        self._operations.add(operation)
        operation.retired.add_done_callback(retirement_failure)
        try:
            yield operation
        finally:
            operation.admitting = False
            operation.waiter = None
            self._finished(operation)

    def _finished(self, operation: ManagedOperation) -> None:
        if operation.waiter is not None or operation.children or operation.retired.done():
            return
        if operation.retirement_error is None:
            self._operations.discard(operation)
            operation.retired.set_result(None)
        else:
            operation.retired.set_exception(operation.retirement_error)

    async def run[T](
        self, operation: ManagedOperation, argv: list[str], options: dict[str, Any],
        collect: Callable[[asyncio.subprocess.Process], Awaitable[T]], *,
        authorize: SpawnAuthorizer | None, diagnostic_secrets: tuple[str, ...],
        interactive: bool = False, prepared: PreparedOneshot | None = None,
        stream_limit: int = DEFAULT_STREAM_LIMIT,
        collection_timeout: float | None = None,
        require_cwd_authorization: bool = False,
        before_spawn: Callable[[str], None] | None = None,
        discard_stderr: bool = False,
    ) -> T:
        operation.check_launch()
        if type(stream_limit) is not int or not 0 < stream_limit <= _MAX_STREAM_LIMIT:
            raise HarnessOneshotError("configuration", f"Stream limit must be an integer from 1 to {_MAX_STREAM_LIMIT} bytes")
        waiter = asyncio.current_task()
        assert waiter is not None
        initial_cancellations = waiter.cancelling()
        if options.keys() - {"cwd", "env", "private_settings"}:
            raise HarnessOneshotError("isolation_unavailable" if prepared is not None else "configuration",
                                      "Short-lived commands only accept cwd, environment and private settings")
        options = dict(options)
        private_settings = options.pop("private_settings", None)
        try:
            if options.get("env") is not None:
                options["env"] = dict(options["env"])
            argv, options = prepare_spawn(argv, options, create_cwd=False)
        except LaunchConfigurationError as error:
            raise HarnessOneshotError("configuration", str(error)) from error

        launch_open = True
        submitted = False
        captured: asyncio.subprocess.Process | None = None

        async def spawn_process() -> asyncio.subprocess.Process | None:
            nonlocal submitted, captured
            operation.check_launch()
            directory = None
            if authorize is not None:
                try:
                    directory = await authorize()
                except asyncio.CancelledError:
                    return None  # No OS submission took place.
                except ValueError as error:
                    raise HarnessOneshotError("unauthorized", str(error)) from error
            if not launch_open or waiter.cancelling() > initial_cancellations:
                return None
            operation.check_launch()
            with ExitStack() as stack:
                cwd = options.get("cwd")
                if directory is not None:
                    cwd = f"/proc/self/fd/{stack.enter_context(directory)}"
                elif cwd is not None and require_cwd_authorization:
                    raise HarnessOneshotError("unauthorized", "The launch working directory has no authorization")
                elif cwd:
                    os.makedirs(cwd, exist_ok=True)
                launch_argv = private_settings.materialize(argv) if private_settings else argv
                try:
                    validate_launch(launch_argv, options["env"])
                except LaunchConfigurationError as error:
                    raise HarnessOneshotError("configuration", str(error)) from error
                if prepared is not None:
                    launch = OneshotLaunch(tuple(launch_argv), MappingProxyType(options["env"]),
                                           os.fspath(cwd or os.getcwd()),
                                           launch_argv[private_settings.argument_index] if private_settings else None)
                    try:
                        valid = prepared.verify_launch(launch)
                    except (OSError, ValueError) as error:
                        raise HarnessOneshotError("isolation_unavailable", "Launch isolation could not be verified") from error
                    if valid is not True:
                        raise HarnessOneshotError("isolation_unavailable", "Launch isolation did not match its prepared recipe")
                operation.check_launch()
                self.require_probe_available(operation.probe_resource)
                if before_spawn is not None:
                    before_spawn(launch_argv[0])
                submitted = True
                # A directory context can fail during exit after OS submission.
                # Publish the handle to retirement before that cleanup runs.
                captured = await asyncio.create_subprocess_exec(
                    *launch_argv,
                    stdin=asyncio.subprocess.PIPE if interactive else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL if discard_stderr else asyncio.subprocess.PIPE,
                    cwd=cwd, env=options["env"], start_new_session=options["start_new_session"], limit=stream_limit,
                )
            return captured

        operation.children += 1
        spawn = asyncio.create_task(spawn_process(), name="harness-short-process-startup")

        def report_spawn_failure(error: BaseException) -> None:
            logger.error("Harness short process spawn failed provider=%s error_type=%s\n%s",
                         self._backend, type(error).__name__,
                         exception_diagnostic(error, secrets=diagnostic_secrets))

        def observe_closed_authorization(done: asyncio.Task[asyncio.subprocess.Process | None]) -> None:
            if not done.cancelled() and (error := done.exception()) is not None:
                report_spawn_failure(error)

        async def retire() -> None:
            if not submitted and not spawn.done():
                # Only authorization can be waiting here. Admission was
                # closed before retirement started, so a late return has no
                # authority to enter the OS or create private settings.
                spawn.cancel()
                spawn.add_done_callback(observe_closed_authorization)
                return
            try:
                await await_owned_task(spawn)
            except asyncio.CancelledError:
                if captured is None and (submitted or not spawn.cancelled()):
                    raise
            except ManagedExecutionTimeout:
                pass
            except Exception as error:
                report_spawn_failure(error)
            if captured is not None:
                process_groups.signal_process_group(captured, signal.SIGKILL)
                if captured.stdin is not None:
                    captured.stdin.close()
                await process_groups.drain_process_pipes(captured)
                await process_groups.wait_group_exit(captured.pid, timeout=2.0, after_kill=True)
            if private_settings is not None:
                private_settings.close()

        def retirement_finished(done: asyncio.Task[None]) -> None:
            operation.children -= 1
            error = asyncio.CancelledError() if done.cancelled() else done.exception()
            if error is not None:
                operation.retirement_error = error
                logger.error("Harness short process retirement failed provider=%s error_type=%s\n%s",
                             self._backend, type(error).__name__,
                             exception_diagnostic(error, secrets=diagnostic_secrets))
            self._finished(operation)

        interruption: ManagedExecutionTimeout | asyncio.CancelledError | None = None
        try:
            async with execution_budget(asyncio.timeout_at(operation.deadline)):
                process = await await_owned_task(spawn)
                if process is None:
                    operation.check_launch()
                    raise asyncio.CancelledError
                async with execution_budget(asyncio.timeout(collection_timeout)):
                    return await collect(process)
        except (ManagedExecutionTimeout, asyncio.CancelledError) as interrupted:
            interruption = interrupted
            raise
        finally:
            launch_open = False
            retirement = asyncio.create_task(retire(), name="harness-short-process-retirement")
            retirement.add_done_callback(retirement_finished)
            await self._await_retirement(retirement, interruption)

    @staticmethod
    async def _await_retirement(
        retirement: asyncio.Task[None], interruption: ManagedExecutionTimeout | asyncio.CancelledError | None,
    ) -> None:
        cleanup_deadline = asyncio.get_running_loop().time() + 2.0

        async def confirm() -> None:
            async with asyncio.timeout_at(cleanup_deadline):
                await await_owned_task(retirement)

        try:
            await confirm()
        except asyncio.CancelledError as cancellation:
            if interruption is not None or retirement.cancelled():
                first = interruption if isinstance(interruption, asyncio.CancelledError) else cancellation
                raise RetirementUnconfirmed(first) from cancellation
            # The first interruption can arrive after collection completed, for
            # example when a discovery budget expires during probe retirement.
            try:
                await confirm()
            except (asyncio.CancelledError, Exception) as error:
                raise RetirementUnconfirmed(cancellation) from error
            raise
        except Exception as error:
            raise RetirementUnconfirmed(interruption) from error
