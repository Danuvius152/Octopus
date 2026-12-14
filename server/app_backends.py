"""Supervised backend processes for Applications (application-backends.md).

An Application declares a backend by shipping an executable `start.sh` at its
root. There is no manifest: Octopus allocates a port, sets a handful of
environment variables, runs the script, waits for the port to accept, and
proxies `/apps/{id}/api/…` to it. It never learns what Python or Node is —
`install.sh` does that, and the agent that wrote the app wrote it.

This module owns install, lazy start, readiness, idle stop, restart on rebuild,
crash reporting and logs. Routing lives in `routers/applications.py`; directory
ownership and the host trust boundary are in docs/implemented/application-backends.md.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import logging
import os
import signal
import socket
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TextIO

import httpx

from .aio import await_owned_task, complete_cleanup, drain_cancelled
from .applications import (
    app_scope_token,
    backend_script,
    data_dir_for,
    runtime_dir_for,
)
from .config import settings
from .process_groups import drain_process_pipes, wait_group_exit

logger = logging.getLogger(__name__)

# Backend state is independent of build status: a completed build may have a
# failed backend, and an old backend may still serve during a rebuild.
ABSENT = "absent"
INSTALLING = "installing"
STOPPED = "stopped"
STARTING = "starting"
RUNNING = "running"
FAILED = "failed"

# How long a backend may take to bind its port before we call it broken. A
# daemonizing `start.sh` looks exactly like this from the outside, which is the
# most likely way for an agent to get the contract wrong.
READY_TIMEOUT_S = 30.0
# Dependency installs pull from the network; give them room, but not forever.
INSTALL_TIMEOUT_S = 600.0
# Idle backends are stopped. The next request starts one again — same bargain
# as the held-CLI reaper, and the same reason: a workspace with a dozen apps
# shouldn't be a workspace with a dozen idle servers.
IDLE_TIMEOUT_S = 15 * 60.0
REAP_INTERVAL_S = 60.0
# Hard cap on concurrently running backends, least-recently-used evicted first.
MAX_RUNNING = 4
# Display fragments and their tail are bounded independently of the disk log.
LOG_TAIL_LINES = 200
LOG_FRAGMENT_CHARS = 4096
_LOG_READ_BYTES = 4096
# A crashed backend is retried, but not in a tight loop.
RETRY_BACKOFF_S = 30.0
_TERM_TIMEOUT_SECONDS = 5.0
_KILL_TIMEOUT_SECONDS = 5.0
_TASK_DRAIN_SECONDS = 5.0


def _process_stop_timeout() -> float:
    # TERM and KILL each wait for both leader and group; readers get an EOF
    # window followed by a cancellation window. Outer owners must allow both.
    return 2 * (_TERM_TIMEOUT_SECONDS + _KILL_TIMEOUT_SECONDS + _TASK_DRAIN_SECONDS)


def _free_port() -> int:
    """Ask the OS for an unused port, then hand the number to the child.

    There is an unavoidable gap between closing this socket and the child
    binding it. Binding in the parent and passing the fd would close that gap
    but would force every backend to accept an inherited descriptor — a much
    worse contract for a shell script. A collision here is rare, and shows up
    as a start failure with the child's own "address in use" in the log.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _port_accepts(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) == 0


def script_env(app_id: str, app_dir: str, *, port: int | None = None) -> dict[str, str]:
    """The environment a backend script runs with.

    Only the listed variables are passed. The server's auth, credentials and
    tunnel configuration stay out of the child environment. This limits secret
    inheritance; backend processes still run with the host user's OS authority.
    """
    env = {
        "APP_ID": app_id,
        "APP_DIR": app_dir,
        "APP_DATA_DIR": data_dir_for(app_dir),
        "APP_RUNTIME_DIR": runtime_dir_for(app_dir),
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        # How a backend talks to the Octopus agents (app-agent-access.md §4).
        # The token is scoped to this one application, so handing it to app
        # code doesn't hand over Octopus; the URL is the loopback origin, not
        # the tunnel, because the backend is on this machine.
        "OCTOPUS_AGENT_API": f"http://127.0.0.1:{settings.port}/apps/{app_id}/agent",
        "OCTOPUS_APP_TOKEN": app_scope_token(app_id),
    }
    if port is not None:
        env["PORT"] = str(port)
    return env


@dataclass(frozen=True)
class BackendTarget:
    """The original listening process, captured before body or writer-lock waits."""

    port: int
    process: asyncio.subprocess.Process | None


class BackendUse:
    """One original request, including transport cleanup or a Wiki follower.

    The supervisor owns the registration; the current consumer owns execution.
    A returned, unstarted response has no executing task but still owns cleanup.
    """

    def __init__(self, supervisor: BackendSupervisor, state: BackendState, target: BackendTarget):
        self.supervisor, self.state, self.target = supervisor, state, target
        self.owner = asyncio.current_task()
        self._cleanups: list[Callable[[], Awaitable[None]]] = []
        self._finishing: asyncio.Task[None] | None = None

    def require_running(self) -> None:
        self.supervisor.require_running(self.state.app_id, self.target)

    def proxy_transport(self) -> httpx.AsyncHTTPTransport:
        """Instance-scoped HTTP connection pool shared across visitors without cookies."""
        self.require_running()
        transport = self.state._proxy_transport
        if transport is None:
            transport = httpx.AsyncHTTPTransport(
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
            self.state._proxy_transport = transport
        return transport

    def attach(self) -> None:
        # Consuming the captured response sends nothing to the backend port.
        # Its bytes remain valid even if that original process has exited.
        if self not in self.state._uses or self._finishing is not None or self.state._retiring:
            raise BackendCapacityError("Application request has retired")
        self.owner = asyncio.current_task()

    def detach(self) -> None:
        self.owner = None

    @property
    def retired(self) -> bool:
        return self not in self.state._uses

    def add_cleanup(self, cleanup: Callable[[], Awaitable[None]]) -> None:
        self._cleanups.append(cleanup)

    async def release_cleanup(self, cleanup: Callable[[], Awaitable[None]]) -> None:
        """Retire one confirmed transport without ending the original job use."""
        await cleanup()
        if cleanup in self._cleanups:
            self._cleanups.remove(cleanup)

    async def finish(self) -> None:
        self._start_finish()
        await complete_cleanup(self._join_finish())

    def _start_finish(self) -> asyncio.Task[None]:
        if self._finishing is None:
            self._finishing = asyncio.create_task(self._finish(), name=f"app-{self.state.app_id}-request-cleanup")
        return self._finishing

    async def _join_finish(self) -> None:
        assert self._finishing is not None
        await asyncio.shield(self._finishing)

    async def _finish(self) -> None:
        errors = []
        for cleanup in reversed(self._cleanups[:]):
            try:
                await self.release_cleanup(cleanup)
            except BaseException as error:
                errors.append(error)
        self.owner = None
        if errors:
            raise errors[0]
        self.state._uses.discard(self)
        self.state.last_used = time.monotonic()

    async def interrupt(self) -> None:
        owner = self.owner
        # Cleanup already owns the exit. Cancelling its caller here would
        # replace an original transport/receipt error with our own cancellation.
        if self._finishing is None and owner is not None and not owner.done():
            if not owner.cancelling():
                owner.cancel("Application backend stopped")
            done, _ = await asyncio.wait({owner}, timeout=_TASK_DRAIN_SECONDS)
            if not done:
                raise RuntimeError(f"Application {self.state.app_id} request did not exit")
        cleanup = self._start_finish()
        done, _ = await asyncio.wait({cleanup}, timeout=_TASK_DRAIN_SECONDS)
        if not done:
            raise RuntimeError(f"Application {self.state.app_id} request cleanup did not exit")
        cleanup.result()

    async def abort(self) -> None:
        """Confirm the original process exit without waiting on this consumer.

        Full retirement joins consumers afterwards. This ordering also applies
        when the consumer's cleanup runs in complete_cleanup's separate task.
        """
        self.supervisor._begin_retirement(self.state)
        assert self.state._process_retirement is not None
        await asyncio.shield(self.state._process_retirement)


@dataclass
class BackendState:
    """Live state for one application's backend."""

    app_id: str
    app_dir: str
    state: str = ABSENT
    port: int | None = None
    pid: int | None = None
    error: str | None = None
    started_at: float | None = None
    last_used: float = field(default_factory=time.monotonic)
    # Set once install has succeeded for the current code; cleared by a rebuild.
    installed: bool = False
    failed_at: float | None = None
    process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    log: deque[str] = field(default_factory=lambda: deque(maxlen=LOG_TAIL_LINES), repr=False)
    _log_truncated: bool = field(default=False, repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # Serialize this app's admission while its lifecycle lock is released
    # for another app's retirement. Stop/install never acquire this lock.
    _admission: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _readers: list[asyncio.Task[None]] = field(default_factory=list, repr=False)
    _waiter: asyncio.Task[int] | None = field(default=None, repr=False)
    _operation: asyncio.Task[Any] | None = field(default=None, repr=False)
    _spawn: asyncio.Task[asyncio.subprocess.Process] | None = field(default=None, repr=False)
    _uses: set[BackendUse] = field(default_factory=set, repr=False)
    _retiring: bool = field(default=False, repr=False)
    _retirement: asyncio.Task[None] | None = field(default=None, repr=False)
    _process_retirement: asyncio.Task[None] | None = field(default=None, repr=False)
    _rebuild_dir: str | None = field(default=None, repr=False)
    # One install/start/process lifecycle, retained through its retirement.
    # Temporary operation/spawn tasks cannot identify it after startup exits.
    _resource_identity: object | None = field(default=None, repr=False)
    _proxy_transport: httpx.AsyncHTTPTransport | None = field(default=None, repr=False)
    _proxy_close: asyncio.Task[None] | None = field(default=None, repr=False)

    def public(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "port": self.port,
            "error": self.error,
            "uptime_s": (
                round(time.monotonic() - self.started_at, 1)
                if self.started_at and self.state == RUNNING
                else None
            ),
            "log_tail": (["[earlier output omitted from display]", *list(self.log)[1:]]
                         if self._log_truncated else list(self.log)),
        }


@dataclass(frozen=True)
class BackendRebuildTarget:
    state: BackendState
    identity: object


class BackendSupervisor:
    """App-lifetime singleton owning every application's backend process."""

    def __init__(self) -> None:
        self._backends: dict[str, BackendState] = {}
        self._reaper: asyncio.Task[None] | None = None
        self._shutting_down = False
        self._blocked_apps: set[str] = set()
        # Event-loop-owned reservations. Selection/insertion/release contain
        # no await; each original state keeps its slot until cleanup confirms
        # its process, readers, requests and proxy pool have all retired.
        self._slots: dict[int, BackendState] = {}

    # ---------------------------------------------------------------- state

    def get(self, app_id: str) -> BackendState | None:
        return self._backends.get(app_id)

    def require_running(self, app_id: str, target: BackendTarget) -> BackendState:
        """Readmit the original backend after a managed writer waits for its lock."""
        state = self.get(app_id)
        if (self._shutting_down or app_id in self._blocked_apps or state is None
                or state._retiring or state.state != RUNNING or state.port != target.port or state.process is not target.process
                or target.process is None or target.process.returncode is not None):
            raise BackendCapacityError("Application backend stopped or changed while waiting for write admission")
        return state

    async def acquire(self, app_id: str, app_dir: str) -> BackendUse:
        """Select and register without yielding between the two facts."""
        state = await self.ensure_running(app_id, app_dir)
        if state.state == ABSENT:
            raise BackendAbsentError("This application has no backend (no executable start.sh)")
        if state.state != RUNNING or state.port is None:
            raise BackendCapacityError(state.error or f"backend is {state.state}")
        target = BackendTarget(state.port, state.process)
        self.require_running(app_id, target)
        use = BackendUse(self, state, target)
        state._uses.add(use)
        return use

    def describe(self, app_id: str, app_dir: str) -> dict[str, Any]:
        """Public backend status for the API, without starting anything."""
        st = self._backends.get(app_id)
        if st is not None:
            return st.public()
        absent = BackendState(app_id=app_id, app_dir=app_dir)
        absent.state = STOPPED if backend_script(app_dir, "start.sh") else ABSENT
        return absent.public()

    def _state_for(self, app_id: str, app_dir: str) -> BackendState:
        st = self._backends.get(app_id)
        if st is None or st.app_dir != app_dir:
            st = BackendState(app_id=app_id, app_dir=app_dir)
            self._backends[app_id] = st
        return st

    # -------------------------------------------------------------- logging

    def _log(self, st: BackendState, line: str) -> None:
        with contextlib.suppress(OSError):
            with self._open_log(st) as disk_log:
                disk_log.write(line + "\n")
        for start in range(0, max(1, len(line)), LOG_FRAGMENT_CHARS):
            fragment = line[start:start + LOG_FRAGMENT_CHARS]
            if start + LOG_FRAGMENT_CHARS < len(line):
                fragment += " [continued]"
            self._log_tail(st, fragment)

    def _log_tail(self, st: BackendState, fragment: str) -> None:
        if len(st.log) == LOG_TAIL_LINES:
            st._log_truncated = True
        st.log.append(fragment)

    def _open_log(self, st: BackendState) -> TextIO:
        path = os.path.join(runtime_dir_for(st.app_dir), "logs")
        os.makedirs(path, exist_ok=True)
        return open(os.path.join(path, "backend.log"), "a", encoding="utf-8")

    async def _pump(self, st: BackendState, stream: asyncio.StreamReader, tag: str) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        disk_log: TextIO | None = None
        try:
            while True:
                raw = await stream.read(_LOG_READ_BYTES)
                text = decoder.decode(raw, final=not raw)
                if text:
                    try:
                        if disk_log is None:
                            disk_log = self._open_log(st)
                        disk_log.write(text)
                        disk_log.flush()
                    except OSError:
                        # Keep displaying output and allow the next chunk to
                        # recover a disk log after a transient failure.
                        if disk_log is not None:
                            with contextlib.suppress(OSError):
                                disk_log.close()
                            disk_log = None
                pending += text
                while pending:
                    newline = pending.find("\n", 0, LOG_FRAGMENT_CHARS + 1)
                    if newline >= 0:
                        line = pending[:newline].removesuffix("\r")
                        self._log_tail(st, f"[{tag}] {line}")
                        pending = pending[newline + 1:]
                    elif len(pending) >= LOG_FRAGMENT_CHARS:
                        self._log_tail(st, f"[{tag}] {pending[:LOG_FRAGMENT_CHARS]} [continued]")
                        pending = pending[LOG_FRAGMENT_CHARS:]
                    elif not raw:
                        self._log_tail(st, f"[{tag}] {pending}")
                        pending = ""
                    else:
                        break
                if not raw:
                    break
        except asyncio.CancelledError:
            pass  # the backend is being stopped; the pump goes with it
        except Exception:
            logger.debug("%s pump for %s failed", tag, st.app_id, exc_info=True)
        finally:
            if disk_log is not None:
                with contextlib.suppress(OSError):
                    disk_log.close()

    # -------------------------------------------------------------- install

    async def install(self, app_id: str, app_dir: str) -> bool:
        """Run `install.sh` if the app ships one. True if the app is ready to start.

        A failed install is a state, not an exception: the app reports
        `failed` with the tail of the output, because "it doesn't work" with no
        log is the exact failure this feature exists to avoid.
        """
        if self._shutting_down or app_id in self._blocked_apps:
            raise RuntimeError("Application backend supervisor is shutting down")
        st = self._state_for(app_id, app_dir)
        async with st.lock:
            if self._shutting_down or app_id in self._blocked_apps or st._retiring:
                raise RuntimeError("Application backend supervisor is shutting down")
            st._operation = asyncio.current_task()
            try:
                return await self._install(st)
            except asyncio.CancelledError:
                await complete_cleanup(self._stop_state(st))
                raise
            finally:
                st._operation = None

    async def _spawn_owned(self, st: BackendState, *argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(*argv, **kwargs))
        st._spawn = spawn
        adopted = False
        try:
            try:
                proc = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                # Spawn may have created the child before its handle arrives.
                # Keep this owner alive until the captured child can be stopped.
                proc = await asyncio.shield(spawn)
                st.process = proc
                st.pid = proc.pid
                adopted = True
                await self._stop_state(st)
                raise
            st.process = proc
            st.pid = proc.pid
            adopted = True
            return proc
        finally:
            # A completed spawn can still precede cancellation of its waiter.
            # Release it only after adopting the handle, or confirmed failure.
            failed = spawn.done() and not spawn.cancelled() and spawn.exception() is not None
            if (adopted or failed) and st._spawn is spawn:
                st._spawn = None

    async def _install(self, st: BackendState) -> bool:
        app_dir = st.app_dir
        script = backend_script(app_dir, "install.sh")
        if script is None:
            st.installed = True
            return True

        st.state = INSTALLING
        st.error = None
        self._log(st, "--- install.sh ---")
        os.makedirs(runtime_dir_for(app_dir), exist_ok=True)
        os.makedirs(data_dir_for(app_dir), exist_ok=True)
        try:
            proc = await self._spawn_owned(
                st,
                script,
                cwd=app_dir,
                env=script_env(st.app_id, app_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            st.state = FAILED
            st.error = f"install.sh could not be run: {exc}"
            self._log(st, st.error)
            return False

        assert proc.stdout is not None  # spawned with stdout=PIPE
        pump = asyncio.create_task(self._pump(st, proc.stdout, "install"))
        st._readers = [pump]
        st._waiter = asyncio.create_task(proc.wait(), name=f"app-{st.app_id}-install-exit")
        done, _ = await asyncio.wait({st._waiter}, timeout=INSTALL_TIMEOUT_S)
        if not done:
            st.state = FAILED
            st.error = f"install.sh timed out after {INSTALL_TIMEOUT_S:.0f}s"
            self._log(st, st.error)
            await self._stop_state(st)
            return False
        code = st._waiter.result()
        await self._stop_state(st)

        if code != 0:
            st.state = FAILED
            st.error = f"install.sh exited {code}"
            self._log(st, st.error)
            return False
        st.installed = True
        st.state = STOPPED
        self._log(st, "install.sh ok")
        return True

    # ---------------------------------------------------------------- start

    async def ensure_running(self, app_id: str, app_dir: str) -> BackendState:
        """Start the backend if it isn't up. Returns its state either way.

        Lazy by design: called from the proxy, so a backend exists only once
        something actually asks it for something.
        """
        if self._shutting_down or app_id in self._blocked_apps:
            raise RuntimeError("Application backend supervisor is shutting down")
        st = self._state_for(app_id, app_dir)
        if st._retiring:
            raise BackendCapacityError("Application backend is retiring")
        st.last_used = time.monotonic()
        resource_identity = object()

        async with st._admission:
            while True:
                retirement = None
                async with st.lock:
                    if st._retiring:
                        raise BackendCapacityError("Application backend is retiring")
                    if self._shutting_down or app_id in self._blocked_apps:
                        raise RuntimeError("Application backend supervisor is shutting down")
                    if backend_script(app_dir, "start.sh") is None:
                        if st.process is not None or st._readers or st._spawn is not None or st._uses or id(st) in self._slots:
                            retirement = self._begin_retirement(st, rebuild_dir=app_dir)
                        else:
                            st.state = ABSENT
                            st.installed = False
                            return st
                    elif st.state == RUNNING and st.process is not None and st.process.returncode is None:
                        return st
                    elif st._uses:
                        raise BackendCapacityError("Original application requests have not retired")
                    elif st.process is not None or st._readers or st._spawn is not None:
                        # A crashed instance still owns its identity and pool.
                        # Retire it before accepting a replacement lifecycle.
                        retirement = self._begin_retirement(st)
                    else:
                        st._operation = asyncio.current_task()
                        try:
                            result = await self._ensure_running(st, resource_identity)
                            if result is not None:
                                return result
                        except BaseException:
                            await complete_cleanup(self._stop_state(st))
                            raise
                        finally:
                            st._operation = None
                if retirement is not None:
                    # The original owner outlives this observer. Process exit
                    # precedes use cleanup, and neither waits under st.lock.
                    await self._join_retirement(retirement)
                    continue  # Recheck admission and script validity.
                # Never hold A's lifecycle lock while stopping B. A different
                # app may take the freed slot, so recheck under A's lock.
                await self._evict_one()

    async def _ensure_running(self, st: BackendState, resource_identity: object) -> BackendState | None:
        if (
            st.state == FAILED
            and st.failed_at
            and time.monotonic() - st.failed_at < RETRY_BACKOFF_S
        ):
            return st  # don't retry a crash in a tight loop

        st._resource_identity = resource_identity
        if not st.installed and not await self._install(st):
            st.failed_at = time.monotonic()
            return st

        if len(self._slots) >= MAX_RUNNING:
            return None
        self._slots[id(st)] = st
        await self._start_locked(st)
        return st

    async def _start_locked(self, st: BackendState) -> None:
        script = backend_script(st.app_dir, "start.sh")
        if script is None:
            st.state = ABSENT
            self._slots.pop(id(st), None)
            return
        port = _free_port()
        st.state = STARTING
        st.error = None
        st.port = port
        self._log(st, f"--- start.sh (port {port}) ---")
        os.makedirs(data_dir_for(st.app_dir), exist_ok=True)
        try:
            proc = await self._spawn_owned(
                st,
                script,
                cwd=st.app_dir,
                env=script_env(st.app_id, st.app_dir, port=port),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                # Its own group: a backend that spawns children (a git process,
                # a worker) must not outlive its app, and only a group signal
                # reaches them.
                start_new_session=True,
            )
        except OSError as exc:
            st.state = FAILED
            st.error = f"start.sh could not be run: {exc}"
            st.failed_at = time.monotonic()
            self._log(st, st.error)
            await self._stop_state(st)
            return

        st.process = proc
        st.pid = proc.pid
        assert proc.stdout is not None  # spawned with stdout=PIPE
        st._readers = [asyncio.create_task(self._pump(st, proc.stdout, "app"))]

        deadline = time.monotonic() + READY_TIMEOUT_S
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                st.state = FAILED
                st.error = f"start.sh exited {proc.returncode} before binding port {port}"
                st.failed_at = time.monotonic()
                self._log(st, st.error)
                await self._stop_state(st)
                return
            if await asyncio.to_thread(_port_accepts, port):
                st.state = RUNNING
                st.started_at = time.monotonic()
                self._log(st, f"backend ready on port {port}")
                return
            await asyncio.sleep(0.2)

        st.state = FAILED
        st.error = (
            f"backend did not accept a connection on port {port} within "
            f"{READY_TIMEOUT_S:.0f}s — start.sh must run the server in the "
            f"FOREGROUND (use exec), not background it"
        )
        st.failed_at = time.monotonic()
        self._log(st, st.error)
        await self._stop_state(st)

    # ----------------------------------------------------------------- stop

    async def stop(self, app_id: str) -> None:
        st = self._backends.get(app_id)
        if st is None:
            return
        await complete_cleanup(self._join_retirement(self._begin_retirement(st)))

    async def _join_retirement(self, task: asyncio.Task[None]) -> None:
        await asyncio.shield(task)

    def _begin_retirement(self, st: BackendState, *, rebuild_dir: str | None = None) -> asyncio.Task[None]:
        already_retiring = st._retiring
        st._retiring = True
        if rebuild_dir is not None:
            st._rebuild_dir = rebuild_dir
        if st._retirement is None or st._retirement.done():
            operation = st._operation
            if operation is not None and operation is not asyncio.current_task() and not operation.done() and not operation.cancelling():
                operation.cancel()
            process = st._process_retirement
            if (not already_retiring or process is None or process.cancelled()
                    or (process.done() and process.exception() is not None)):
                st._process_retirement = asyncio.create_task(self._retire_process(st))
            st._retirement = asyncio.create_task(self._retire(st), name=f"app-{st.app_id}-retire")
            st._retirement.add_done_callback(self._observe_retirement)
        return st._retirement

    @staticmethod
    def _observe_retirement(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Application retirement remains unconfirmed", exc_info=(type(error), error, error.__traceback__))

    async def _retire_process(self, st: BackendState) -> None:
        try:
            # Allow the previous lock owner its process and reader cleanup windows.
            await asyncio.wait_for(st.lock.acquire(), timeout=_process_stop_timeout())
        except TimeoutError as error:
            raise RuntimeError(f"Application {st.app_id} stop lock did not become available") from error
        try:
            await self._stop_process(st)
        finally:
            st.lock.release()

    async def _retire(self, st: BackendState) -> None:
        assert st._process_retirement is not None
        process_error = None
        try:
            await asyncio.shield(st._process_retirement)
        except Exception as error:
            process_error = error
        # No lifecycle lock spans consumer cleanup: Wiki consumers may need
        # the original process-exit proof before finishing their journal.
        results = await asyncio.gather(*(use.interrupt() for use in tuple(st._uses)), return_exceptions=True)
        errors = [result for result in results if isinstance(result, BaseException)]
        if process_error is not None:
            raise process_error
        if errors or st._uses:
            raise RuntimeError(f"Application {st.app_id} request cleanup unconfirmed") from (errors[0] if errors else None)
        await self._close_transport(st)
        self._release_process(st)
        if st._rebuild_dir is not None:
            st.installed = False
            st.state = STOPPED if backend_script(st._rebuild_dir, "start.sh") else ABSENT
            st.error = None
            st.failed_at = None
            st._rebuild_dir = None
        st._retiring = False

    def close_application(self, app_id: str) -> None:
        """Seal install/start before joining their original state in stop()."""
        self._blocked_apps.add(app_id)

    async def _stop_state(self, st: BackendState) -> None:
        already_retiring = st._retiring
        st._retiring = True
        await self._stop_process(st)
        if st._uses:
            raise RuntimeError(f"Application {st.app_id} requests have not retired")
        await self._close_transport(st)
        self._release_process(st)
        if not already_retiring and (st._retirement is None or st._retirement.done()):
            st._retiring = False

    async def _stop_process(self, st: BackendState) -> None:
        if st._spawn is not None:
            spawn = st._spawn
            try:
                spawned = await asyncio.shield(spawn)
            except Exception:
                if not spawn.done() or spawn.cancelled():
                    raise
                # A confirmed spawn failure created no process.
            else:
                st.process = spawned
                st.pid = spawned.pid
            st._spawn = None
        proc = st.process
        if proc is not None:
            if not st._readers:
                # A late startup handle has no normal output pump. Adopt its
                # pipes before waiting: transport backpressure can delay the
                # original wait even after the captured group has exited.
                st._readers = [asyncio.create_task(
                    drain_process_pipes(proc), name=f"app-{st.app_id}-startup-pipes",
                )]
            _kill_group(proc, signal.SIGTERM)
            if st._waiter is None or st._waiter.cancelled():
                st._waiter = asyncio.create_task(proc.wait(), name=f"app-{st.app_id}-process-exit")
            process_done, _ = await asyncio.wait({st._waiter}, timeout=_TERM_TIMEOUT_SECONDS)
            group_exited = False
            try:
                await wait_group_exit(proc.pid, timeout=_TERM_TIMEOUT_SECONDS if process_done else 0.01)
                group_exited = True
            except TimeoutError:
                pass
            if not process_done or proc.returncode is None or not group_exited:
                _kill_group(proc, signal.SIGKILL)
                process_done, _ = await asyncio.wait({st._waiter}, timeout=_KILL_TIMEOUT_SECONDS)
                try:
                    await wait_group_exit(proc.pid, timeout=_KILL_TIMEOUT_SECONDS, after_kill=True)
                    group_exited = True
                except TimeoutError:
                    group_exited = False
            if proc.returncode is None or not group_exited:
                for task in st._readers:
                    if not task.done() and not task.cancelling():
                        task.cancel()
                raise RuntimeError(f"Application {st.app_id} process exit unconfirmed")
        # Confirmed process exit can precede consumption of buffered output.
        # Give readers their EOF window before requesting cancellation.
        if st._readers:
            readers_done, pending = await asyncio.wait(st._readers, timeout=_TASK_DRAIN_SECONDS)
            if pending:
                diagnostic = "backend output EOF drain timed out; remaining output may be truncated"
                self._log(st, diagnostic)
                logger.warning("Application %s: %s", st.app_id, diagnostic)
                for task in pending:
                    if not task.cancelling():
                        task.cancel()
                cancelled, pending = await asyncio.wait(pending, timeout=_TASK_DRAIN_SECONDS)
                readers_done |= cancelled
            for task in readers_done:
                await drain_cancelled(task, f"application {st.app_id} backend output")
            st._readers = list(pending)
            if pending:
                raise RuntimeError(f"Application {st.app_id} output readers did not exit")
        if proc is not None:
            # A retired/cancelled pump may leave buffered bytes behind. Group
            # exit permits single-reader handover; pipe EOF then completes the
            # original wait, rather than being gated on that wait in advance.
            async with asyncio.timeout(_TASK_DRAIN_SECONDS):
                await drain_process_pipes(proc)
                assert st._waiter is not None
                await await_owned_task(st._waiter)

    async def _close_transport(self, st: BackendState) -> None:
        transport = st._proxy_transport
        if transport is None:
            return
        # HTTPcore detaches the connections before awaiting their closes.
        # Only this first task can confirm that the original pool retired.
        if st._proxy_close is None:
            st._proxy_close = asyncio.create_task(transport.aclose(), name=f"app-{st.app_id}-proxy-close")
        close = st._proxy_close
        done, _ = await asyncio.wait({close}, timeout=_TASK_DRAIN_SECONDS)
        if not done:
            raise BackendCapacityError(f"Application {st.app_id} proxy pool close timed out")
        if close.cancelled():
            raise BackendCapacityError(f"Application {st.app_id} proxy pool close cancelled")
        if (error := close.exception()) is not None:
            raise BackendCapacityError(f"Application {st.app_id} proxy pool close failed") from error
        st._proxy_close = None
        st._proxy_transport = None

    def _release_process(self, st: BackendState) -> None:
        # Process, readers and consumers finish before ownership is released.
        st.process = None
        st.pid = None
        st.port = None
        st.started_at = None
        st._waiter = None
        self._slots.pop(id(st), None)
        if st.state not in (FAILED, ABSENT):
            st.state = STOPPED

    def capture_rebuild(self, app_id: str) -> BackendRebuildTarget | None:
        st = self._backends.get(app_id)
        if st is None or st._resource_identity is None:
            return None
        return BackendRebuildTarget(st, st._resource_identity)

    async def on_rebuild(self, app_id: str, app_dir: str, *, target: BackendRebuildTarget | None) -> None:
        """A build turn rewrote the code; the running process is still executing
        the old one, and its dependencies may have changed."""
        if target is None:
            return
        st = target.state
        # No await between the identity check and sealing admission. Waiting
        # for st.lock first would let an installation run for its full timeout.
        if self._backends.get(app_id) is not st or st._resource_identity is not target.identity:
            return
        await complete_cleanup(self._join_retirement(self._begin_retirement(st, rebuild_dir=app_dir)))

    async def stop_all(self) -> int:
        stopped = 0
        for app_id in list(self._backends):
            st = self._backends[app_id]
            if st.process is not None:
                stopped += 1
            await self.stop(app_id)
        return stopped

    # ---------------------------------------------------------------- reaper

    async def _evict_one(self) -> None:
        # Selection and sealing do not suspend. Keep the requesting app's
        # admission lock through this bounded retirement even on cancellation,
        # so another opener for that app cannot evict a second victim.
        candidates = [st for st in self._slots.values() if st.state == RUNNING and not st.lock.locked()
                      and not st._uses and not st._retiring]
        if not candidates:
            raise BackendCapacityError("Application backend capacity is unavailable; all slots are starting or retiring")
        st = min(candidates, key=lambda item: item.last_used)
        self._log(st, "stopping to stay under the running-backend cap")
        try:
            await complete_cleanup(self._join_retirement(self._begin_retirement(st)))
        except Exception as exc:
            raise BackendCapacityError("Application backend capacity is unavailable; retirement unconfirmed") from exc

    async def reap_idle(self) -> int:
        now = time.monotonic()
        stopped = 0
        for st in list(self._backends.values()):
            if st.state != RUNNING or st._uses or st._retiring or st.lock.locked():
                continue
            if now - st.last_used < IDLE_TIMEOUT_S:
                continue
            self._log(st, "stopping after idle timeout")
            await self._join_retirement(self._begin_retirement(st))
            stopped += 1
        return stopped

    async def _reap_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(REAP_INTERVAL_S)
                await self.reap_idle()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("backend reaper iteration failed")

    def start_reaper(self) -> None:
        if self._shutting_down:
            raise RuntimeError("Application backend supervisor is shutting down")
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(
                self._reap_loop(), name="app-backend-reaper"
            )

    def drain_blockers(self) -> tuple[str, ...]:
        # Running idle servers remain resources for normal shutdown to retire.
        states = self._owned_states()
        if any(st._proxy_close is not None for st in states):
            return ("backend proxy pool retirement unconfirmed",)
        if any(st._uses or st._retiring or st.lock.locked() or st._admission.locked() or st._spawn is not None
               or st._operation is not None for st in states):
            return ("backend start, stop or spawn cleanup",)
        return ()

    def begin_shutdown(self) -> None:
        self._shutting_down = True
        if self._reaper is not None and not self._reaper.done() and not self._reaper.cancelling():
            self._reaper.cancel()
        current = asyncio.current_task()
        for st in self._owned_states():
            task = st._operation
            if task is not None and task is not current and not task.done() and not task.cancelling():
                task.cancel()

    async def shutdown(self) -> None:
        self.begin_shutdown()
        task = self._reaper
        failures: list[str] = []
        if task is not None:
            done, _ = await asyncio.wait({task}, timeout=_TASK_DRAIN_SECONDS)
            if done:
                await drain_cancelled(task, "application backend reaper")
                self._reaper = None
            else:
                failures.append("application backend reaper did not exit")
        states = self._owned_states()
        operations = {st._operation for st in states if st._operation is not None}
        spawns = {st._spawn for st in states if st._spawn is not None}
        owners = operations | spawns
        pending: set[asyncio.Task[Any]] = set()
        if owners:
            _, pending = await asyncio.wait(
                owners, timeout=_process_stop_timeout(),
            )
        for st in states:
            app_id = st.app_id
            if st._operation in pending or st._spawn in pending:
                failures.append(f"Application {app_id} startup cleanup did not exit")
                continue
            if st._spawn is not None:
                # A second cancellation can retire its waiter before the
                # process handle arrives. The state still owns that spawn.
                if st._spawn.cancelled():
                    failures.append(f"Application {app_id} spawn exit unconfirmed")
                    continue
                try:
                    st.process = st._spawn.result()
                    st.pid = st.process.pid
                except Exception as exc:
                    failures.append(f"Application {app_id} spawn failed: {exc}")
                    continue
                st._spawn = None
            try:
                await self._join_retirement(self._begin_retirement(st))
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            raise RuntimeError("Application backend shutdown incomplete: " + "; ".join(failures))

    def _owned_states(self) -> list[BackendState]:
        return list({id(st): st for st in (*self._backends.values(), *self._slots.values())}.values())


class BackendCapacityError(RuntimeError):
    """This request did not obtain a backend slot; the application did not fail."""


class BackendAbsentError(RuntimeError):
    """The application does not declare a backend."""


def _kill_group(proc: asyncio.subprocess.Process, sig: int = signal.SIGKILL) -> None:
    """Signal the child's whole process group.

    `start_new_session=True` made the child a group leader, so this reaches
    anything it spawned. Signalling just the pid leaves a `git clone` or a
    worker running with no parent.
    """
    with contextlib.suppress(Exception):
        # The captured pid is also its group id, even after the leader exits.
        os.killpg(proc.pid, sig)


backend_supervisor = BackendSupervisor()
