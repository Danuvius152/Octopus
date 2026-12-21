"""Facts bound to the original AGY process before it can receive input."""

import asyncio
import ctypes
import hashlib
import os
import re
import stat
import struct
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from ._agy_mcp_config import MAX_CONFIG_BYTES, file_revision
from .events import HarnessPreparationError
from .profile import ExecutionBinding, PreparedExecutable

_FILE_ATTEMPTS = 3

HOST_CONFIG = ".gemini/antigravity-cli"
HOST_LOGIN_MATERIAL = f"{HOST_CONFIG}/antigravity-oauth-token"
NATIVE_CONFIG = ".gemini/config/config.json"
_NATIVE_DEFAULT = re.compile(
    rb'[ \t\r\n]*\{[ \t\r\n]*"plugins"[ \t\r\n]*:[ \t\r\n]*'
    rb'\{[ \t\r\n]*"swarm"[ \t\r\n]*:[ \t\r\n]*'
    rb'\{[ \t\r\n]*"enabled"[ \t\r\n]*:[ \t\r\n]*true'
    rb'[ \t\r\n]*\}[ \t\r\n]*\}[ \t\r\n]*\}[ \t\r\n]*'
)
HOST_SETTINGS = (f"{HOST_CONFIG}/settings.json", f"{HOST_CONFIG}/cli/settings.json",
                 f"{HOST_CONFIG}/secplugins/config.json", NATIVE_CONFIG)
_CUSTOMIZATION_ENTRIES = ("agents", "agents.json", "hooks.json", "plugins.json", "mcp_config.json")
_INSTRUCTIONS = ("AGENTS.md", "GEMINI.md")
# Linux inotify watches both the settings files and their directory entries.
_ENTRY_EVENTS = 0x00000FC4  # attrib, rename, create, delete, move-self, delete-self
_CONFIG_EVENTS = _ENTRY_EVENTS | 0xA  # modify, close-write
_ONLY_DIR = 0x01000000
_DONT_FOLLOW = 0x02000000
_EVENT_HEADER = struct.Struct("iIII")
_EVENT_BUFFER = 65536
_MAX_EVENT_BYTES = _EVENT_HEADER.size + 256  # Linux NAME_MAX plus terminator and padding


def project_directories(cwd: Path, has_marker: Callable[[Path], bool] = Path.exists) -> tuple[Path, ...]:
    """AGY 1.5.31 discovers customizations up to the nearest Git root, or just cwd."""
    roots = (cwd, *cwd.parents)
    for index, root in enumerate(roots):
        if has_marker(root / ".git"):
            return roots[:index + 1]
    return (cwd,)


def project_settings(cwd: Path, root: Path) -> tuple[Path, ...]:
    return (cwd / ".agents/settings.json", cwd / ".gemini/settings.json",
            cwd / ".gemini/antigravity-cli/settings.json", root / ".gemini/config.json")


class _Metadata(NamedTuple):
    mode: int
    uid: int
    gid: int
    revision: tuple[int, int, int, int, int]


def _metadata(info: os.stat_result) -> _Metadata:
    return _Metadata(info.st_mode, info.st_uid, info.st_gid, file_revision(info))


def native_initial_settings(path: Path, revision: tuple[int, ...]) -> bool:
    # 1.5.31 materializes its built-in swarm default even on a catalog probe.
    # Only that exact document is equivalent to an uninitialized model source.
    if revision[2] > 256:
        return False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or file_revision(info) != revision or info.st_uid != os.geteuid():
                return False
            data = os.read(fd, 257)
            return (len(data) == info.st_size and file_revision(path.lstat()) == revision
                    and _NATIVE_DEFAULT.fullmatch(data) is not None)
        finally:
            os.close(fd)
    except OSError:
        return False


@dataclass(frozen=True)
class _ConfigFile:
    path: Path
    metadata: _Metadata | None
    digest: bytes | None

    @property
    def identity(self) -> tuple[Path, tuple[int, int, int] | None, bytes | None]:
        permissions = self.metadata[:3] if self.metadata is not None else None
        return self.path, permissions, self.digest


def _location(path: Path, project: Path | None) -> Path:
    resolved = path.resolve()
    if project is not None and resolved.is_relative_to(project):
        return resolved.relative_to(project)
    return resolved


def _read_config(
    path: Path, project: Path | None, prepared: _ConfigFile | None,
) -> _ConfigFile:
    for _ in range(_FILE_ATTEMPTS):
        location = _location(path, project)
        try:
            info = path.stat()
        except FileNotFoundError:
            if _location(path, project) == location and not path.exists():
                return _ConfigFile(location, None, None)
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
            raise ValueError("Unsupported settings file")
        metadata = _metadata(info)
        if prepared is not None and (location, metadata) == (prepared.path, prepared.metadata):
            return prepared
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as file:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or opened.st_size > MAX_CONFIG_BYTES:
                raise ValueError("Unsupported settings file")
            if _metadata(opened) != metadata:
                continue
            content = file.read(MAX_CONFIG_BYTES + 1)
            if len(content) > MAX_CONFIG_BYTES:
                raise ValueError("Settings file exceeds the read limit")
            if _metadata(os.fstat(fd)) != metadata:
                continue
            try:
                if _location(path, project) == location and _metadata(path.stat()) == metadata:
                    return _ConfigFile(location, metadata, hashlib.sha256(content).digest())
            except FileNotFoundError:
                continue
    raise ValueError("Settings file did not stabilize")


def _executable(path: str) -> tuple[str, Path, _Metadata, _Metadata]:
    selected = Path(path)
    entry = _metadata(selected.lstat())
    resolved = selected.resolve(strict=True)
    info = resolved.stat()
    if (not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK, effective_ids=True)
            or _metadata(selected.stat()) != _metadata(info) or _metadata(selected.lstat()) != entry
            or selected.resolve(strict=True) != resolved):
        raise ValueError("Executable object is unavailable")
    return path, resolved, entry, _metadata(info)


def executable_changed(*, before_mount: bool = False) -> HarnessPreparationError:
    reason = "changed before mount" if before_mount else "changed or is unavailable"
    return HarnessPreparationError.pre_send(f"The selected Antigravity executable {reason}.", "executable_changed")


class AcpExecutionObservation:
    """Targeted change notifications for effective settings and native routes."""

    def __init__(self, on_change: Callable[[], None],
                 read: Callable[[Callable[[], Any], Callable[[], None]], Awaitable[Any]]) -> None:
        self.loop = asyncio.get_running_loop()
        self.on_change = on_change
        self._read = read
        self._scanning = False
        self._closing = False
        self.directories: dict[Path, int] = {}
        libc = ctypes.CDLL(None, use_errno=True)
        self.add_watch = libc.inotify_add_watch
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "Cannot observe ACP settings changes")
        self.fd = fd
        self.entries: dict[int, set[bytes]] = {}

    def _watch_entries(self, location: Path, names: set[bytes], mask: int) -> int:
        descriptor = self.add_watch(self.fd, os.fsencode(location), mask | _DONT_FOLLOW)
        if descriptor < 0:
            raise OSError(ctypes.get_errno(), "Cannot observe ACP settings path")
        self.entries.setdefault(descriptor, set()).update(names)
        return descriptor

    def confirm(self) -> bool:
        if self.fd < 0:
            return False
        # Fail closed if a burst leaves unexamined events in the kernel queue.
        try:
            events = os.read(self.fd, _EVENT_BUFFER)
            offset = 0
            while offset < len(events):
                descriptor, _, _, length = _EVENT_HEADER.unpack_from(events, offset)
                offset += _EVENT_HEADER.size
                name = events[offset:offset + length].split(b"\0", 1)[0]
                offset += length
                if descriptor < 0 or not name or name in self.entries[descriptor]:
                    break
            else:
                if 0 < len(events) <= _EVENT_BUFFER - _MAX_EVENT_BYTES:
                    return True
        except BlockingIOError:
            return True
        except (OSError, KeyError, struct.error):
            pass
        self._invalidate()
        return False

    def _invalidate(self) -> None:
        if self.fd < 0:
            return
        self.close()
        self.on_change()

    def close(self) -> None:
        if self._scanning:
            self._closing = True
            return
        if self.fd >= 0:
            self.loop.remove_reader(self.fd)
            try:
                os.close(self.fd)
            except OSError:
                pass  # A lost descriptor invalidates this attempt as well.
            self.fd = -1

    async def collect[T](self, operation: Callable[[], T]) -> T:
        # The Run joins the worker before the loop can drain events or reuse
        # the descriptor. Kernel subscriptions stay active during collection.
        if not self.confirm():
            raise ValueError
        self.loop.remove_reader(self.fd)
        self._scanning = True
        return await self._read(operation, self._finish_collection)

    def _finish_collection(self) -> None:
        self._scanning = False
        if self._closing:
            self.close()
        else:
            self.loop.add_reader(self.fd, self.confirm)
            self.confirm()

    def _directory(self, path: Path) -> int:
        if path not in self.directories:
            self.directories[path] = self._watch_entries(path, set(), _ENTRY_EVENTS | _ONLY_DIR)
        return self.directories[path]

    def _resolve(self, path: Path) -> Path | None:
        # Subscribe before looking up each component, including the intermediate
        # targets of chains such as a -> b/../file where b is itself a link.
        if path.anchor != "/":
            raise ValueError
        directory = Path("/")
        pending = deque(path.parts[1:])
        links = 0
        while pending:
            part = pending.popleft()
            if part == "..":
                directory = directory.parent
                continue
            self.entries[self._directory(directory)].add(os.fsencode(part))
            entry = directory / part
            try:
                mode = entry.lstat().st_mode
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(mode):
                links += 1
                if links > 40:
                    raise ValueError
                target = entry.readlink()
                if target.is_absolute():
                    directory = Path("/")
                    target = target.relative_to("/")
                pending.extendleft(reversed(target.parts))
            else:
                directory = entry
        return directory

    def _source(self, path: Path) -> None:
        source = self._resolve(path)
        if source is None:
            return
        info = source.lstat()
        if stat.S_ISDIR(info.st_mode):
            self._directory(source)
        elif stat.S_ISREG(info.st_mode):
            self._watch_entries(source, {b""}, _CONFIG_EVENTS)
        else:
            raise ValueError("Unsupported ACP settings source")

    def _git_marker(self, path: Path) -> bool:
        marker = self._resolve(path)
        if marker is None:
            return False
        # A partially initialized .git can become valid in place.
        if marker.is_dir():
            self.entries[self._directory(marker)].update({b"objects", b"refs", b"HEAD", b"commondir"})
            head = self._resolve(marker / "HEAD")
            if head is not None:
                self._watch_entries(head, {b""}, _CONFIG_EVENTS)
        else:
            self._watch_entries(marker, {b""}, _CONFIG_EVENTS)
        return True

    def observe(self, home: Path, cwd: Path, executable: Path, *, private_ask: bool = False) -> list[Path]:
        """Subscribe before assembly reads the selected native MCP sources."""
        self._source(executable)
        native = home / HOST_CONFIG
        physical = self._resolve(cwd)
        if physical is None:
            raise ValueError
        for name in (*HOST_SETTINGS, HOST_LOGIN_MATERIAL):
            self._source(home / name)
        for name in ("installation_id", "brain", "conversations"):
            self._source(native / name)
        gemini = home / ".gemini"
        for name in (*_INSTRUCTIONS, "settings.json"):
            self._source(gemini / name)
        for name in (*_CUSTOMIZATION_ENTRIES, ".migrated"):
            self._source(gemini / "config" / name)
        sources = [] if private_ask else [gemini / "config/mcp_config.json"]
        roots = project_directories(physical, self._git_marker)
        for path in project_settings(physical, roots[-1]):
            self._source(path)
        for root in roots:
            for name in _INSTRUCTIONS:
                self._source(root / name)
            for directory in (".agents", ".agent", "_agents", "_agent"):
                for name in _CUSTOMIZATION_ENTRIES:
                    self._source(root / directory / name)
                sources.append(root / directory / "mcp_config.json")
        return sources

    def mounted(self, pid: int, root: Path, *, stdio: bool) -> None:
        """Observe the effective private files as well as their host sources."""
        if stdio:
            self._source(root / "ask.json")
        config = Path(f"/proc/{pid}/root") / root.relative_to("/") / "gemini/config"
        names = {os.fsencode(name) for name in (*_CUSTOMIZATION_ENTRIES, "config.json", ".migrated")}
        self._watch_entries(config, names, _CONFIG_EVENTS | _ONLY_DIR)
        self._watch_entries(config / "mcp_config.json", {b""}, _CONFIG_EVENTS)


def process_matches(program: PreparedExecutable, group: int, pid: int, cwd: Path, script_fd: int | None) -> bool:
    """Bind the actual peer, not just the name resolved by the parent."""
    proc = Path(f"/proc/{pid}")
    try:
        if os.getpgid(pid) != group or not (proc / "cwd").samefile(cwd):
            return False
        with (proc / "status").open("rb") as status:
            uid = next((line.split() for line in status if line.startswith(b"Uid:")), [])
        if len(uid) != 5 or int(uid[2]) != os.geteuid():
            return False
        actual = file_revision((proc / "exe").stat())
        if program.interpreter is None:
            return actual == program.revision
        interpreter, expected = program.interpreter
        with (proc / "cmdline").open("rb") as args:
            argv = args.read(8192).split(b"\0")
        if actual != expected or len(argv) < 3 or argv[0] != os.fsencode(interpreter):
            return False
        if script_fd is not None:
            script = proc / "fd" / str(script_fd)
            if argv[1] != f"/dev/fd/{script_fd}".encode():
                return False
        else:
            script = Path(os.fsdecode(argv[1]))
            if not script.is_absolute() or script.resolve() != Path(program.path):
                return False
        return file_revision(script.stat()) == program.revision
    except (OSError, RuntimeError, ValueError):
        return False


def capture_execution_binding(working_dir: str, executable: str) -> ExecutionBinding:
    def read_executable(path: str) -> tuple[str, Path, _Metadata, _Metadata]:
        try:
            return _executable(path)
        except (OSError, ValueError, RuntimeError):
            raise executable_changed() from None

    def directory(path: str) -> tuple[Path, tuple[int, int]]:
        try:
            resolved = Path(path).resolve(strict=True)
            info = resolved.stat()
            if not stat.S_ISDIR(info.st_mode) or not os.path.samestat(info, os.stat(path)):
                raise ValueError
            return resolved, (info.st_dev, info.st_ino)
        except (OSError, ValueError, RuntimeError):
            raise HarnessPreparationError.pre_send("The Antigravity working directory changed or is unavailable.",
                                                   "working_directory_changed") from None

    def read_settings(
        cwd: Path, prepared: tuple[_ConfigFile, ...] | None = None,
    ) -> tuple[_ConfigFile, ...]:
        home = Path.home()
        paths = project_settings(cwd, project_directories(cwd)[-1])
        files = (
            *((path, cwd, "Project settings", "project_settings_changed") for path in paths),
            *((home / name, None, "Host settings", "configuration_changed") for name in HOST_SETTINGS),
            (home / HOST_LOGIN_MATERIAL, None, "Host login material", "host_login_changed"),
        )
        snapshots = []
        for index, (path, project, label, code) in enumerate(files):
            baseline = prepared[index] if prepared is not None else None
            try:
                current = _read_config(path, project, baseline)
                if baseline is not None and current.identity != baseline.identity:
                    if not (path == home / NATIVE_CONFIG and baseline.metadata is None
                            and baseline.path == current.path and current.metadata is not None
                            and native_initial_settings(path, current.metadata.revision)):
                        raise ValueError
            except (OSError, ValueError, RuntimeError):
                raise HarnessPreparationError.pre_send(
                    f"Antigravity {label.lower()} changed or could not be verified.", code,
                ) from None
            snapshots.append(current)
        return tuple(snapshots)

    cwd, cwd_id = directory(working_dir)
    selected = read_executable(executable)
    _, resolved, _, metadata = selected
    interpreter = None
    try:
        try:
            fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except PermissionError:
            # Direct execution can still use an execute-only binary. A private
            # launch must independently prove the opened program in its mount.
            header = b""
        else:
            try:
                if _metadata(os.fstat(fd)) != metadata:
                    raise executable_changed()
                header = os.read(fd, 256).partition(b"\n")[0]
                if _metadata(os.fstat(fd)) != metadata:
                    raise executable_changed()
            finally:
                os.close(fd)
        if header.startswith(b"#!"):
            parts = header[2:].split()
            if len(parts) == 1 and os.path.isabs(parts[0]):
                interpreter = os.fsdecode(parts[0]), file_revision(os.stat(parts[0]))
    except (OSError, ValueError):
        raise executable_changed() from None
    snapshots = read_settings(cwd)
    uid = os.geteuid()

    def verify(path: str, current_executable: str) -> None:
        nonlocal snapshots
        current_dir, current_id = directory(path)
        if current_id != cwd_id:
            raise HarnessPreparationError.pre_send("The Antigravity working directory changed.",
                                                   "working_directory_changed")
        if current_executable != executable or read_executable(executable) != selected:
            raise executable_changed()
        if interpreter is not None:
            try:
                if file_revision(os.stat(interpreter[0])) != interpreter[1]:
                    raise executable_changed()
            except OSError:
                raise executable_changed() from None
        if os.geteuid() != uid:
            raise HarnessPreparationError.pre_send("Antigravity execution permissions changed.", "configuration_changed")
        # Bind the actual file after native initialization. Subsequent removal
        # or any different settings must fail the same way as a warm launch.
        snapshots = read_settings(current_dir, snapshots)

    return ExecutionBinding(
        (cwd_id, selected, uid, interpreter, tuple(item.identity for item in snapshots)),
        verify, PreparedExecutable(str(resolved), metadata.revision, interpreter),
    )
