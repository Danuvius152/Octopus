"""Harness ownership of short-lived model and probe subprocesses."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import tempfile
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

import anyio

from .. import process_groups
from ..aio import await_owned_task
from ..diagnostics import diagnostic_text, exception_diagnostic
from .events import HarnessOneshotError
from .launch_limits import LaunchConfigurationError, validate_launch
from .profile import OneshotLaunch, PreparedOneshot, SpawnAuthorizer
from .spawn import prepare_spawn

logger = logging.getLogger(__name__)

DEFAULT_STREAM_LIMIT = 64 * 1024
_MAX_STREAM_LIMIT = 4 * 1024 * 1024
type ProbeLaunchCheck = Callable[[str, Mapping[str, str], bool], None]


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
    oneshot: bool = False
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
    def admit(self, timeout: float | None, *, probe_resource: Hashable | None = None,
              oneshot: bool = False) -> Iterator[ManagedOperation]:
        if self.closing:
            raise HarnessOneshotError("unavailable", "Harness is shutting down")
        waiter = asyncio.current_task()
        assert waiter is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if timeout is not None else None
        self.require_probe_available(probe_resource)
        operation = ManagedOperation(waiter, deadline, loop.create_future(), waiter.cancelling(), probe_resource, oneshot)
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
        before_spawn: ProbeLaunchCheck | None = None,
        discard_stderr: bool = False,
        control_argv: list[str] | None = None,
        offload_preparation: bool = False,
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
            if offload_preparation:
                async with execution_budget(asyncio.timeout_at(operation.deadline)):
                    argv, options = await asyncio.to_thread(prepare_spawn, argv, options, create_cwd=False)
                operation.check_launch()
            else:
                argv, options = prepare_spawn(argv, options, create_cwd=False)
            if control_argv is not None:
                validate_launch(control_argv, options["env"])
        except LaunchConfigurationError as error:
            raise HarnessOneshotError("configuration", str(error)) from error

        launch_open = True
        # Authorization errors retain caller semantics. Setup already handles
        # credentials, but only OS submission can require proof of process exit.
        phase: Literal["authorization", "setup", "submitted"] = "authorization"
        captured: asyncio.subprocess.Process | None = None
        control: asyncio.subprocess.Process | None = None
        control_dir: tempfile.TemporaryDirectory[str] | None = None

        async def authorized_cwd(stack: ExitStack) -> str | None:
            operation.check_launch()
            try:
                directory = await authorize() if authorize is not None else None
            except ValueError as error:
                raise HarnessOneshotError("unauthorized", str(error)) from error
            if not launch_open or waiter.cancelling() > initial_cancellations:
                raise asyncio.CancelledError
            operation.check_launch()
            cwd = options.get("cwd")
            if directory is not None:
                return f"/proc/self/fd/{stack.enter_context(directory)}"
            if cwd is not None and require_cwd_authorization:
                raise HarnessOneshotError("unauthorized", "The launch working directory has no authorization")
            if cwd and cwd != "/":
                os.makedirs(cwd, exist_ok=True)
            return cwd

        async def spawn_process() -> asyncio.subprocess.Process | None:
            nonlocal phase, captured, control, control_dir
            with ExitStack() as stack:
                stdin = asyncio.subprocess.PIPE if interactive else asyncio.subprocess.DEVNULL
                if control_argv is not None:
                    try:
                        await authorized_cwd(stack)
                    except asyncio.CancelledError:
                        return None
                    # The worker may be killed in a blocking HTTP call. Keep
                    # both groups in this owner, with no credential relay.
                    phase = "setup"
                    control_dir = tempfile.TemporaryDirectory(prefix="octopus-text-control-")
                    worker_end, control_end = socket.socketpair()
                    stdin = stack.enter_context(worker_end).fileno()
                    with control_end:
                        phase = "submitted"
                        control = await asyncio.create_subprocess_exec(
                            *control_argv, cwd=control_dir.name, env=options["env"], start_new_session=True,
                            stdin=control_end.fileno(), stdout=control_end.fileno(), stderr=asyncio.subprocess.DEVNULL,
                        )
                    phase = "authorization"
                try:
                    cwd = await authorized_cwd(stack)
                except asyncio.CancelledError:
                    return None
                phase = "setup"
                launch_argv = private_settings.materialize(argv) if private_settings else argv
                try:
                    validate_launch(launch_argv, options["env"])
                except LaunchConfigurationError as error:
                    raise HarnessOneshotError("configuration", str(error)) from error
                if prepared is not None:
                    settings_path = None
                    if private_settings:
                        # The prepared one-shot contract verifies one settings input.
                        index, = private_settings.files
                        settings_path = launch_argv[index]
                    launch = OneshotLaunch(tuple(launch_argv), MappingProxyType(options["env"]),
                                           os.fspath(cwd or os.getcwd()), settings_path)
                    try:
                        valid = prepared.verify_launch(launch)
                    except (OSError, ValueError) as error:
                        raise HarnessOneshotError("isolation_unavailable", "Launch isolation could not be verified") from error
                    if valid is not True:
                        raise HarnessOneshotError("isolation_unavailable", "Launch isolation did not match its prepared recipe")
                operation.check_launch()
                self.require_probe_available(operation.probe_resource)
                if before_spawn is not None:
                    before_spawn(launch_argv[0], options["env"], interactive)
                # A directory context can fail during exit after OS submission.
                # Publish the handle to retirement before that cleanup runs.
                phase = "submitted"
                captured = await asyncio.create_subprocess_exec(
                    *launch_argv,
                    stdin=stdin,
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

        async def retire_worker() -> None:
            if phase != "submitted" and not spawn.done():
                # Only authorization can be waiting here. A late return
                # cannot submit another command after admission closed.
                spawn.cancel()
                if control is None:
                    spawn.add_done_callback(observe_closed_authorization)
                    return
                # During the second authorization the launch stack owns
                # the first directory and the worker socket. Join its exit.
            try:
                await await_owned_task(spawn)
            except asyncio.CancelledError:
                if captured is None and (phase == "submitted" or not spawn.cancelled()):
                    raise
            except ManagedExecutionTimeout:
                pass
            except Exception as error:
                report_spawn_failure(error)
            if captured is not None:
                await _retire_command(captured)

        async def retire_control() -> None:
            try:
                if control is not None:
                    await _retire_command(control)
            finally:
                if control_dir is not None:
                    control_dir.cleanup()

        async def retire() -> None:
            # A submitted second spawn can deliver its handle arbitrarily
            # late. The first group owns its directory independently.
            stopping = asyncio.create_task(retire_control()) if control is not None else None
            try:
                await retire_worker()
            finally:
                try:
                    if stopping is not None:
                        await stopping
                    elif control_dir is not None:
                        # The first submission itself was late or failed.
                        await retire_control()
                finally:
                    if private_settings is not None:
                        private_settings.close()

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
        except (HarnessOneshotError, FileNotFoundError):
            raise
        except Exception as error:
            # Authorization failures belong to the caller (e.g. a revoked
            # directory or a busy database). During launch only this owner
            # knows which credentials the text worker could have echoed.
            if not operation.oneshot or phase == "authorization":
                raise
            if spawn.exception() is None:
                logger.error("Harness one-shot collection failed provider=%s error_type=%s\n%s",
                             self._backend, type(error).__name__,
                             exception_diagnostic(error, secrets=diagnostic_secrets))
            # Retirement reports startup failures, including late ones.
            raise HarnessOneshotError("process_failed", "The text helper failed.") from None
        finally:
            launch_open = False
            await self.retire_child(operation, retire(), interruption, diagnostic_secrets=diagnostic_secrets)

    async def retire_child(
        self, operation: ManagedOperation, cleanup: Coroutine[Any, Any, None],
        interruption: ManagedExecutionTimeout | asyncio.CancelledError | None,
        *, timeout: float = 2.0, diagnostic_secrets: tuple[str, ...] = (),
    ) -> None:
        """Keep the child's receipt even if its observer cancels or times out."""
        def retirement_finished(done: asyncio.Task[None]) -> None:
            operation.children -= 1
            error = asyncio.CancelledError() if done.cancelled() else done.exception()
            if error is not None:
                # Shutdown can observe the same failure after the caller has
                # left. Keep permission and I/O failures distinguishable, but
                # leave the original traceback only in the redacted log.
                operation.retirement_error = error
                if operation.oneshot and isinstance(error, Exception):
                    detail = diagnostic_text(str(error), secrets=diagnostic_secrets)
                    if isinstance(error, PermissionError):
                        operation.retirement_error = PermissionError(detail)
                    elif isinstance(error, OSError):
                        operation.retirement_error = OSError(detail)
                    else:
                        operation.retirement_error = RuntimeError(f"{type(error).__name__}: {detail}")
                logger.error("Harness short process retirement failed provider=%s error_type=%s\n%s",
                             self._backend, type(error).__name__,
                             exception_diagnostic(error, secrets=diagnostic_secrets))
            self._finished(operation)

        retirement = asyncio.create_task(cleanup, name="harness-short-process-retirement")
        retirement.add_done_callback(retirement_finished)
        cleanup_deadline = asyncio.get_running_loop().time() + timeout

        # Repeated observer cancellation cannot shorten or extend this
        # operation's original cleanup budget.
        with anyio.CancelScope(shield=True):
            while not retirement.done():
                try:
                    async with asyncio.timeout_at(cleanup_deadline):
                        await asyncio.wait({retirement})
                except asyncio.CancelledError as cancellation:
                    if not isinstance(interruption, asyncio.CancelledError):
                        interruption = cancellation
                except TimeoutError as error:
                    raise RetirementUnconfirmed(interruption) from error
        try:
            retirement.result()
        except (asyncio.CancelledError, Exception) as error:
            raise RetirementUnconfirmed(interruption) from error
        if isinstance(interruption, asyncio.CancelledError):
            raise interruption


async def _retire_command(proc: asyncio.subprocess.Process) -> None:
    async def drain() -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        finally:
            async with asyncio.timeout(process_groups.PIPE_DRAIN_TIMEOUT):
                await process_groups.drain_process_pipes(proc)

    try:
        async with process_groups.observe_signal_failure(proc.pid):
            killed = process_groups.signal_process_group(proc, signal.SIGKILL)
    except OSError as refused:
        try:
            await drain()
        finally:
            raise refused

    # Group confirmation is the last exit receipt observed by catalog
    # readers. A failed pipe join must still reach that check.
    try:
        await drain()
    finally:
        await process_groups.wait_group_exit(proc.pid, timeout=2.0, after_kill=killed)
