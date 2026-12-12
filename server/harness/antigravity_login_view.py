"""Prepare the private login view used by a sealed ACP launch recipe."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import secrets
import select
import shutil
import socket
import stat
import struct
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from ._agy_login_holder import LOGIN_FD, LOGIN_SEALS
from ._agy_mcp_config import file_revision
from .antigravity_execution import (
    HOST_CONFIG,
    HOST_LOGIN_MATERIAL,
    AcpConfigObservation,
)
from .events import HarnessPreparationError, HarnessPreSendError

if TYPE_CHECKING:
    from .managed_process import ManagedProcesses
    from .profile import PreparedExecutable

_HOLDER = Path(__file__).with_name("_agy_login_holder.py")
_HISTORY = ("brain", "conversations")
_INSTALLATION = "installation_id"
_RUNTIME_CACHES = ("bin", "mcp")
_LIMIT = 1024 * 1024
_PREPARATION_SECONDS = 15.0


class AntigravityLoginWrapperExited(HarnessPreSendError):
    """The launch wrapper exited before receiving any login material."""

    def __init__(self) -> None:
        super().__init__("Antigravity's private login wrapper exited before permission.", error_code="agy_login_view_unavailable")


def _unavailable() -> HarnessPreparationError:
    return HarnessPreparationError.pre_send(
        "Antigravity's private login view could not be verified.", "agy_login_view_unavailable",
    )


def _sealed_snapshot(path: Path, limit: int, *, expected_digest: bytes | None = None) -> int:
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags), "rb") as stream:
        source = os.fstat(stream.fileno())
        if not stat.S_ISREG(source.st_mode) or not 0 < source.st_size <= limit:
            raise ValueError("Invalid private launch input")
        material = stream.read(limit + 1)
        if not 0 < len(material) <= limit or file_revision(path.lstat()) != file_revision(source):
            raise ValueError("Private launch input changed")
        if expected_digest is not None and hashlib.sha256(material).digest() != expected_digest:
            raise ValueError("Authorized login material changed")
    fd = os.memfd_create("octopus-agy-view", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with os.fdopen(os.dup(fd), "wb") as snapshot:
            snapshot.write(material)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, LOGIN_SEALS)
        os.lseek(fd, 0, os.SEEK_SET)
        return fd
    except BaseException:
        os.close(fd)
        raise


class AntigravityLoginView:
    """Own the ACP launch reservation. The holder owns the sealed fd through retirement."""

    def __init__(self, wrapper: str, home: Path, invalidate: Callable[[], None] | None = None) -> None:
        self.wrapper = wrapper
        self.home = home
        self.native = home / HOST_CONFIG
        self.invalidate = invalidate
        self.source_digest: bytes | None = None
        self.approved_configurations: frozenset[tuple[str | None, ...]] = frozenset()
        self._channel: socket.socket | None = None
        self._mount_fds: list[int] = []
        self._child_fds: list[int] = []
        self._deadline = 0.0
        self._cwd: os.stat_result | None = None
        self._history: dict[str, os.stat_result] = {}
        self._history_observation: AcpConfigObservation | None = None
        self._runtime_mounts: dict[str, os.stat_result] = {}
        self._executable: PreparedExecutable | None = None
        self._holder: int | None = None
        self.pid: int | None = None
        self._login: os.stat_result | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @classmethod
    def available(cls, home: str) -> AntigravityLoginView | None:
        if not os.path.isabs(home) or not hasattr(os, "pidfd_open"):
            return None
        wrapper = shutil.which("bwrap", path=os.defpath)
        if wrapper is None:
            return None
        view = cls(wrapper, Path(home))
        try:
            if (view.native.resolve(strict=True) != view.native or (view.native / "settings.json").exists()
                    or (view.native / "settings.json").is_symlink()):
                return None
            for name in (*_HISTORY, _INSTALLATION, HOST_LOGIN_MATERIAL):
                if (view.native / name).resolve(strict=True) != view.native / name:
                    return None
        except (OSError, RuntimeError):
            return None
        return view

    async def prepare(self, *, deadline: float | None, track_retirement: Callable[[asyncio.Future[None]], None],
                      processes: ManagedProcesses | None) -> None:
        now = time.monotonic()
        self._deadline = min(deadline, now + _PREPARATION_SECONDS) if deadline is not None else now + _PREPARATION_SECONDS

    def materialize(self, argv: list[str], *, working_dir: str, executable: PreparedExecutable | None = None) -> list[str]:
        try:
            if executable is None or self.native.resolve(strict=True) != self.native:
                raise ValueError
            self._cwd = os.stat(working_dir)
            self._executable = executable
            address = f"octopus-agy-view-{secrets.token_hex(16)}"
            self._channel = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            self._channel.bind("\0" + address)
            self._channel.listen(2)
            self._channel.setblocking(False)
            installation = _sealed_snapshot(self.native / _INSTALLATION, 4096)
            self._mount_fds.append(installation)
            history_observation = self._history_observation = AcpConfigObservation(self.invalidate or (lambda: None))
            history_observation.watch(self.native / name for name in _HISTORY)
            mount = [self.wrapper, "--dev-bind", "/", "/", "--unshare-pid", "--as-pid-1", "--die-with-parent",
                     "--proc", "/proc", "--tmpfs", str(self.native),
                     "--file", str(installation), str(self.native / _INSTALLATION),
                     "--symlink", f"/proc/1/fd/{LOGIN_FD}", str(self.native / HOST_LOGIN_MATERIAL)]
            for name in _HISTORY:
                directory = self.native / name
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                self._mount_fds.append(fd)
                self._history[name] = os.fstat(fd)
                mount.extend(("--bind-fd", str(fd), str(directory)))
            history_observation.start()
            # AGY writes command helpers and MCP tool schemas on demand. The
            # caches belong to this launch, including lazy connector schemas.
            for name in _RUNTIME_CACHES:
                mount.extend(("--tmpfs", str(self.native / name)))
            return [*mount, "--remount-ro", str(self.native), "--chdir", working_dir,
                    "--", sys.executable, "-I", str(_HOLDER), "hold", address, executable.path, *argv[1:]]
        except (OSError, RuntimeError, ValueError):
            self.close()
            raise _unavailable() from None

    @property
    def spawn_fds(self) -> tuple[int, ...]:
        return tuple(self._mount_fds)

    def finish_spawn(self) -> None:
        for fd in self._mount_fds:
            os.close(fd)
        self._mount_fds.clear()

    @staticmethod
    def _peer(channel: socket.socket, group: int) -> int:
        pid, uid, _ = struct.unpack("iII", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII")))
        if pid <= 0 or uid != os.geteuid() or os.getpgid(pid) != group:
            raise ValueError("Launch peer is outside the reserved process group")
        return pid

    async def _accept_peer(self, listener: socket.socket, group: int) -> tuple[socket.socket, int]:
        loop = asyncio.get_running_loop()
        while True:
            channel, _ = await loop.sock_accept(listener)
            try:
                return channel, self._peer(channel, group)
            except (OSError, ValueError):
                channel.close()

    def _mounted_native(self, pid: int) -> Path:
        return Path(f"/proc/{pid}/root") / self.native.relative_to("/")

    def _mount_matches(self, pid: int) -> bool:
        native = self._mounted_native(pid)
        native_device = native.stat().st_dev
        for name in _RUNTIME_CACHES:
            cache = native / name
            info = cache.lstat()
            expected = self._runtime_mounts.get(name)
            if (expected is None or not os.path.samestat(info, expected)
                    or not stat.S_ISDIR(info.st_mode) or info.st_dev == native_device
                    or os.statvfs(cache).f_flag & os.ST_RDONLY):
                return False
        return (self._cwd is not None and os.path.samestat(Path(f"/proc/{pid}/cwd").stat(), self._cwd)
                and bool(os.statvfs(native).f_flag & os.ST_RDONLY)
                and os.readlink(native / HOST_LOGIN_MATERIAL) == f"/proc/1/fd/{LOGIN_FD}"
                and all(os.path.samestat((native / name).stat(), info) and os.path.samestat((self.native / name).stat(), info)
                        for name, info in self._history.items())
                and self._history_observation is not None and self._history_observation.confirm())

    async def confirm_launch(self, process: asyncio.subprocess.Process,
                             admit: Callable[[Callable[[], None]], Awaitable[None]]) -> None:
        listener = self._channel
        assert listener is not None
        handshake = asyncio.create_task(self._confirm_peers(listener, process, admit))
        exited = asyncio.create_task(self._wait_for_wrapper_exit(process))
        try:
            async with asyncio.timeout_at(self._deadline):
                await asyncio.wait((handshake, exited), return_when=asyncio.FIRST_COMPLETED)
                if handshake.done():
                    handshake.result()
                else:
                    exited.result()
                    if self._login is None:
                        raise AntigravityLoginWrapperExited()
                    raise _unavailable()
        except HarnessPreparationError:
            raise
        except (OSError, RuntimeError, TimeoutError, ValueError):
            raise _unavailable() from None
        finally:
            handshake.cancel()
            exited.cancel()
            try:
                await asyncio.gather(handshake, exited, return_exceptions=True)
            finally:
                listener.close()
                self._channel = None

    @staticmethod
    async def _wait_for_wrapper_exit(process: asyncio.subprocess.Process) -> None:
        # The subprocess records exit even while wait() is joining paused pipes.
        while process.returncode is None:
            await asyncio.sleep(0.01)

    async def _confirm_peers(
        self, listener: socket.socket, process: asyncio.subprocess.Process,
        admit: Callable[[Callable[[], None]], Awaitable[None]],
    ) -> None:
        loop = self._loop = asyncio.get_running_loop()
        holder, self._holder = await self._accept_peer(listener, process.pid)
        with closing(holder):
            self._watch_process(self._holder)

            def permit() -> None:
                assert self._holder is not None
                native = self._mounted_native(self._holder)
                self._runtime_mounts = {name: (native / name).lstat() for name in _RUNTIME_CACHES}
                if time.monotonic() >= self._deadline or not self._mount_matches(self._holder):
                    raise ValueError("Private mount changed before launch permission")
                fd = _sealed_snapshot(self.native / HOST_LOGIN_MATERIAL, _LIMIT, expected_digest=self.source_digest)
                try:
                    self._login = os.fstat(fd)
                    holder.sendmsg([b"L"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", fd))])
                finally:
                    os.close(fd)

            await admit(permit)
        peer, self.pid = await self._accept_peer(listener, process.pid)
        with closing(peer):
            if self.pid == self._holder:
                raise ValueError("The holder is not the ACP peer")
            self._watch_process(self.pid)
            if await loop.sock_recv(peer, 1):
                raise ValueError("The ACP peer did not exec")
        if not self.verify():
            raise ValueError("The resulting ACP execution did not match")

    def _watch_process(self, pid: int) -> None:
        assert self._loop is not None
        fd = os.pidfd_open(pid)
        self._child_fds.append(fd)
        self._loop.add_reader(fd, self._process_exited, fd)

    def _process_exited(self, fd: int) -> None:
        assert self._loop is not None
        self._loop.remove_reader(fd)
        if self.invalidate is not None:
            self.invalidate()

    def verify(self) -> bool:
        if self.pid is None or self._holder is None or self._login is None or self._executable is None:
            return False
        try:
            poll = select.poll()
            for fd in self._child_fds:
                poll.register(fd, select.POLLIN)
            if poll.poll(0):
                return False
            with open(f"/proc/{self._holder}/fd/{LOGIN_FD}", "rb") as login:
                if not os.path.samestat(os.fstat(login.fileno()), self._login) or fcntl.fcntl(login, fcntl.F_GET_SEALS) & LOGIN_SEALS != LOGIN_SEALS:
                    return False
            return (file_revision(os.stat(f"/proc/{self.pid}/exe")) == self._executable.revision
                    and self._mount_matches(self.pid))
        except (OSError, ValueError):
            return False

    def close(self) -> None:
        self.finish_spawn()
        if self._history_observation is not None:
            self._history_observation.close()
            self._history_observation = None
        if self._channel is not None:
            self._channel.close()
            self._channel = None
        for fd in self._child_fds:
            if self._loop is not None:
                self._loop.remove_reader(fd)
            os.close(fd)
        self._child_fds.clear()
        self.pid = None

    def require_valid(self) -> None:
        if not self.verify():
            raise _unavailable()
