"""Facts bound to the original AGY process before it can receive input."""

import asyncio
import ctypes
import fcntl
import hashlib
import os
import shutil
import stat
import struct
import sys
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from ._agy_mcp_config import LAUNCH_PERMIT, file_revision, parse_mcp_config
from .events import HarnessDeadlineExceeded, HarnessPreparationError
from .profile import ExecutionBinding, PreparedExecutable

# These are CLI JSON settings and OAuth metadata, not data or executable files.
_MAX_CONFIG_BYTES = 1024 * 1024
_MAX_CONFIG_MEMBERS = 1024
_MAX_CONFIG_MOUNTS = 256
_MAX_CONFIG_TOTAL_BYTES = 16 * _MAX_CONFIG_BYTES
_FILE_ATTEMPTS = 3
_MOUNT_READY_TIMEOUT = 15.0

PROJECT_SETTINGS = (".agents/settings.json", ".gemini/settings.json", ".gemini/antigravity-cli/settings.json")
HOST_LOGIN_MATERIAL = "antigravity-oauth-token"
HOST_SETTINGS = ("settings.json", HOST_LOGIN_MATERIAL)
HOST_CONFIG = ".gemini/antigravity-cli"
_CUSTOMIZATION_ENTRIES = ("agents", "agents.json", "hooks.json", "plugins", "plugins.json")
# Linux inotify watches both the settings files and their directory entries.
_ENTRY_EVENTS = 0x00000FC4  # attrib, rename, create, delete, move-self, delete-self
_CONFIG_EVENTS = _ENTRY_EVENTS | 0xA  # modify, close-write
_ONLY_DIR = 0x01000000
_DONT_FOLLOW = 0x02000000
_EVENT_HEADER = struct.Struct("iIII")
_EVENT_BUFFER = 65536
_MAX_EVENT_BYTES = _EVENT_HEADER.size + 256  # Linux NAME_MAX plus terminator and padding


class _Metadata(NamedTuple):
    mode: int
    uid: int
    gid: int
    revision: tuple[int, int, int, int, int]


def _metadata(info: os.stat_result) -> _Metadata:
    return _Metadata(info.st_mode, info.st_uid, info.st_gid, file_revision(info))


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
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CONFIG_BYTES:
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
            if not stat.S_ISREG(opened.st_mode) or opened.st_size > _MAX_CONFIG_BYTES:
                raise ValueError("Unsupported settings file")
            if _metadata(opened) != metadata:
                continue
            content = file.read(_MAX_CONFIG_BYTES + 1)
            if len(content) > _MAX_CONFIG_BYTES:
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


class AcpConfigObservation:
    """Watch the original effective settings from before exec until admission closes."""

    def __init__(self, on_change: Callable[[], None]) -> None:
        self.loop = asyncio.get_running_loop()
        self.on_change = on_change
        libc = ctypes.CDLL(None, use_errno=True)
        self.add_watch = libc.inotify_add_watch
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "Cannot observe ACP settings changes")
        self.fd = fd
        self.entries: dict[int, set[bytes]] = {}
        self.all_members: set[int] = set()

    def _watch_entries(self, location: Path, names: set[bytes], mask: int) -> int:
        descriptor = self.add_watch(self.fd, os.fsencode(location), mask | _DONT_FOLLOW)
        if descriptor < 0:
            raise OSError(ctypes.get_errno(), "Cannot observe ACP settings path")
        self.entries.setdefault(descriptor, set()).update(names)
        return descriptor

    def start(self) -> None:
        self.loop.add_reader(self.fd, self.confirm)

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
                if descriptor < 0 or not name or descriptor in self.all_members or name in self.entries[descriptor]:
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
        if self.fd >= 0:
            self.loop.remove_reader(self.fd)
            try:
                os.close(self.fd)
            except OSError:
                pass  # A lost descriptor invalidates this attempt as well.
            self.fd = -1


_CUSTOMIZATIONS = (*_CUSTOMIZATION_ENTRIES, "mcp_config.json", "skills", "rules", "workflows")
_INSTRUCTIONS = ("AGENTS.md", "GEMINI.md")
_HOST_CUSTOMIZATIONS = (*_INSTRUCTIONS, "skills", "plugins")
_PRIVATE_HOST_SOURCES = (*_HOST_CUSTOMIZATIONS, "settings.json")


def sealed_input(material: bytes) -> int:
    """Hand the mount helper exactly the verified bytes, independent of host aliases."""
    fd = os.memfd_create("octopus-agy-view", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with os.fdopen(os.dup(fd), "wb") as snapshot:
            snapshot.write(material)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        os.lseek(fd, 0, os.SEEK_SET)
        return fd
    except BaseException:
        os.close(fd)
        raise


class ObservationMountUnavailable(Exception):
    """No execution permit was sent. The Run must still prove wrapper exit."""


class AcpExecutionObservation(AcpConfigObservation):
    """Run-owned source watches and the read-only inputs of the same CLI."""

    def __init__(self, on_change: Callable[[], None],
                 read: Callable[[Callable[[], Any], Callable[[], None]], Awaitable[Any]]) -> None:
        super().__init__(on_change)
        self._read = read
        self._scanning = False
        self._closing = False
        self._members = 0
        self._bytes = 0
        self.directories: dict[Path, int] = {}
        self.sources: dict[Path, _Metadata] = {}
        self._unmerged_mcp: dict[Path, frozenset[str]] = {}
        self.bound_directories: dict[Path, os.stat_result] = {}
        self.cwd: os.stat_result | None = None
        self.copies: dict[Path, bytes] = {}
        self.spawn_fds: list[int] = []
        self.pid: int | None = None
        self.program: Path
        self.image: _Metadata
        self.uid: int
        self.interpreter: tuple[bytes, _Metadata] | None = None
        self.private_config: tuple[Path, Path] | None = None

    async def collect[T](self, operation: Callable[[], T]) -> T:
        # The Run joins the worker before the loop can drain events or reuse
        # the descriptor. Kernel subscriptions stay active during collection.
        # Drain events against the previous plan before adding names such
        # as the just-created private directory to an existing subscription.
        if not self.confirm():
            raise ValueError
        self.loop.remove_reader(self.fd)
        self._scanning = True
        return await self._read(operation, self._finish_collection)

    def _finish_collection(self) -> None:
        self._scanning = False
        if self._closing:
            super().close()
        else:
            self.start()
            self.confirm()

    def close(self) -> None:
        if self._scanning:
            self._closing = True
        else:
            super().close()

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

    def _source(self, path: Path, *, reserved: frozenset[str] = frozenset()) -> None:
        pending = [path]
        while pending:
            entry = pending.pop()
            source = self._resolve(entry)
            if source is None:
                continue
            if reserved and entry == path:
                self._unmerged_mcp[source] = reserved
            if source in self.sources:
                continue
            info = source.lstat()
            if stat.S_ISDIR(info.st_mode):
                wd = self._directory(source)
                if wd not in self.all_members:
                    self.all_members.add(wd)
                    with os.scandir(source) as members:
                        for member in members:
                            self._members += 1
                            if self._members > _MAX_CONFIG_MEMBERS:
                                raise ValueError
                            pending.append(source / member.name)
            elif stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_CONFIG_BYTES:
                self._watch_entries(source, {b""}, _CONFIG_EVENTS)
                self.sources[source] = _metadata(info)
            else:
                raise ValueError

    def observe(self, home: Path, cwd: Path, executable: Path, *,
                mcp_keys: frozenset[str] = frozenset(), private_ask: bool = False) -> None:
        program = self._resolve(executable)
        if program is None:
            raise ValueError
        self._watch_entries(program, {b""}, _CONFIG_EVENTS)
        self.program = executable
        self.image = _metadata(program.stat())
        self.uid = os.geteuid()
        # For a directly named script the kernel reports the interpreter as
        # /proc/PID/exe. Bind both objects and the script argument in that case.
        with os.fdopen(os.open(program, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            header = stream.readline(256)
        if header.startswith(b"#!"):
            interpreter, = header[2:].strip().split()
            target = self._resolve(Path(os.fsdecode(interpreter)))
            if target is None or not header.endswith(b"\n"):
                raise ValueError
            self._watch_entries(target, {b""}, _CONFIG_EVENTS)
            self.interpreter = interpreter, _metadata(target.stat())
        native = home / HOST_CONFIG
        physical = self._resolve(cwd)
        if physical is None:
            raise ValueError
        self.cwd = physical.stat()
        for root in (native / "brain", native / "conversations"):
            target = self._resolve(root)
            if target is not None:
                self._directory(target)
                self.bound_directories[root] = target.stat()
        for name in (*HOST_SETTINGS, "installation_id", "builtin/plugins", "builtin/skills"):
            self._source(native / name)
        gemini = home / ".gemini"
        # The private Gemini view also exposes the general settings entry.
        # Bind its target separately from the CLI app-data settings.
        for name in (_PRIVATE_HOST_SOURCES if private_ask else _HOST_CUSTOMIZATIONS):
            self._source(gemini / name)
        for name in (*_CUSTOMIZATIONS, "config.json", ".migrated"):
            self._source(gemini / "config" / name,
                         reserved=mcp_keys if name == "mcp_config.json" and not private_ask else frozenset())
        # A partially initialized .git can become valid without replacing
        # the directory. Cover candidate roots and watch only discovery
        # entries there, leaving ordinary commits and object writes alone.
        project = physical
        for root in (physical, *physical.parents):
            marker = self._resolve(root / ".git")
            if marker is None:
                continue
            project = root
            if marker.is_dir():
                self.entries[self._directory(marker)].update({b"objects", b"refs", b"HEAD", b"commondir"})
                head = self._resolve(marker / "HEAD")
                if head is not None:
                    self._watch_entries(head, {b""}, _CONFIG_EVENTS)
            else:
                self._watch_entries(marker, {b""}, _CONFIG_EVENTS)
        for root in (physical, *physical.parents):
            for name in (*_INSTRUCTIONS, *PROJECT_SETTINGS, ".gemini/config.json"):
                self._source(root / name)
            for directory in (".agents", ".agent", "_agents", "_agent"):
                for name in _CUSTOMIZATIONS:
                    self._source(root / directory / name, reserved=mcp_keys if name == "mcp_config.json" else frozenset())
            if root == project:
                break

    def mount(self, argv: list[str], *, private: tuple[Path, Path] | None = None) -> list[str]:
        options: list[str] = []
        if private is not None:
            root, native = private
            config = root / "gemini/config"
            self.private_config = native, config
            merged = root / "overlay/mcp_config.json"
            self._source(merged)
            self._source(root / "ask.json")
            for source, expected in self.sources.items():
                if source == merged:
                    self._copy(merged, expected, options, config / merged.name)
                elif source.is_relative_to(native) and source != native / merged.name:
                    self._copy(source, expected, options, source, config / source.relative_to(native))
                else:
                    self._copy(source, expected, options, source)
            boundary = argv.index("--")
            return [*argv[:boundary], *options, *argv[boundary:]]
        if not self.sources:
            return argv
        wrapper = shutil.which("bwrap", path=os.defpath)
        if wrapper is None:
            raise ValueError
        for path, expected in self.sources.items():
            self._copy(path, expected, options, path)
        return [wrapper, "--dev-bind", "/", "/", *options, "--",
                sys.executable, "-I", str(Path(__file__).with_name("_agy_mcp_config.py")), "--observed", *argv]

    async def confirm_launch(self, process: asyncio.subprocess.Process,
                             admit: Callable[[Callable[[], None]], Awaitable[None]]) -> None:
        assert process.stdout is not None and process.stdin is not None
        deadline = asyncio.get_running_loop().time() + _MOUNT_READY_TIMEOUT
        stdin = process.stdin
        try:
            async with asyncio.timeout_at(deadline):
                ready = await process.stdout.readline()
                if not ready:
                    raise ObservationMountUnavailable
                pid = int(ready)
                await self.collect(lambda: self.mounted(process.pid, pid))
        except HarnessDeadlineExceeded:
            raise
        except (OSError, RuntimeError, ValueError) as error:
            # The helper cannot execute the CLI before admission. This includes
            # a timeout while reading or verifying the reported mount.
            stdin.close()
            self._invalidate()
            raise ObservationMountUnavailable from error
        # An admission timeout is never permission to launch a second time.
        async with asyncio.timeout_at(deadline):
            await admit(lambda: stdin.write(LAUNCH_PERMIT))

    @staticmethod
    def _member_names(directory: Path) -> set[str]:
        names: set[str] = set()
        with os.scandir(directory) as entries:
            for entry in entries:
                if len(names) >= _MAX_CONFIG_MEMBERS:
                    raise ValueError
                names.add(entry.name)
        return names

    def mounted(self, group: int, pid: int) -> None:
        """The checked mount helper waits for these subscriptions before exec."""
        if os.getpgid(pid) != group:
            raise ValueError
        if self.private_config is None:
            self._bind(pid)
            return
        native, destination = self.private_config
        config = Path(f"/proc/{pid}/root") / destination.relative_to("/")
        if config.samefile(destination):
            raise ValueError
        names = {b"config", *map(os.fsencode, _PRIVATE_HOST_SOURCES)}
        self._watch_entries(config.parent, names, _ENTRY_EVENTS | _ONLY_DIR)
        # Replay the physical directory plan in the overlay. A link such
        # as plugins -> installed also exposes changes under installed/.
        for source, wd in self.directories.items():
            if not source.is_relative_to(native):
                continue
            path = config / source.relative_to(native)
            mounted = self._watch_entries(path, self.entries[wd], _ENTRY_EVENTS | _ONLY_DIR)
            if wd in self.all_members:
                self.all_members.add(mounted)
                if self._member_names(path) != self._member_names(source):
                    raise ValueError
            else:
                for entry in self.entries[wd]:
                    name = os.fsdecode(entry)
                    if path == config and name == "mcp_config.json":
                        continue  # Replaced by the verified Run copy.
                    if os.path.lexists(path / name) != os.path.lexists(source / name):
                        raise ValueError
        self._bind(pid)

    def _copy(self, path: Path, expected: _Metadata, options: list[str], *destinations: Path) -> None:
        # Shared-mapping writes can evade inotify. Read once for every alias
        # of this source, including paths in the private overlay.
        size = expected.revision[2]
        self._bytes += size * len(destinations)
        if len(self.spawn_fds) + len(destinations) > _MAX_CONFIG_MOUNTS or self._bytes > _MAX_CONFIG_TOTAL_BYTES:
            raise ValueError
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            if _metadata(os.fstat(stream.fileno())) != expected:
                raise ValueError
            data = stream.read(size + 1)
            if len(data) != size or _metadata(os.fstat(stream.fileno())) != expected:
                raise ValueError
        # Check the exact bytes selected for the CLI, including symlink
        # targets. Only the private host overlay can resolve collisions.
        if reserved := self._unmerged_mcp.get(path):
            try:
                config = parse_mcp_config(data)
            except RecursionError as error:
                raise ValueError from error
            if not reserved.isdisjoint(config.get("mcpServers", {})):
                raise ValueError("Ambiguous Antigravity MCP configuration")
        digest = hashlib.sha256(data).digest()
        for destination in destinations:
            fd = sealed_input(data)
            self.spawn_fds.append(fd)
            self.copies[destination] = digest
            options.extend(("--perms", f"{expected.mode & 0o777:o}", "--ro-bind-data", str(fd), str(destination)))

    def finish_spawn(self) -> None:
        with ExitStack() as cleanup:
            for fd in self.spawn_fds:
                cleanup.callback(os.close, fd)
            self.spawn_fds.clear()

    def _bind(self, pid: int) -> None:
        root = Path(f"/proc/{pid}/root")
        if self.private_config is not None:
            program = root / self.program.relative_to("/")
            info = program.stat()
            if info.st_nlink or not os.statvfs(program).f_flag & os.ST_RDONLY:
                raise ValueError
            self.image = _metadata(info)
        for destination, digest in self.copies.items():
            mounted = root / destination.relative_to("/")
            if (mounted.stat().st_nlink or not os.statvfs(mounted).f_flag & os.ST_RDONLY
                    or _read_config(mounted, None, None).digest != digest):
                raise ValueError
        self.pid = pid

    def _process_matches(self, proc: Path) -> bool:
        with (proc / "status").open("rb") as status:
            uid = next((line.split() for line in status if line.startswith(b"Uid:")), [])
        if len(uid) != 5 or int(uid[2]) != self.uid:
            return False
        actual = _metadata((proc / "exe").stat())
        if self.interpreter is None:
            return actual == self.image
        interpreter, expected = self.interpreter
        prefix = interpreter + b"\0" + os.fsencode(self.program) + b"\0"
        with (proc / "cmdline").open("rb") as args:
            return (actual == expected and args.read(len(prefix)) == prefix
                    and _metadata((proc / "root" / self.program.relative_to("/")).stat()) == self.image)

    def current(self, group: int) -> bool:
        if not self.confirm():
            return False
        try:
            if self.pid is None:
                if self.copies or self.private_config is not None:
                    raise ValueError
                self._bind(group)
            assert self.pid is not None
            if (os.getpgid(self.pid) != group or self.cwd is None
                    or not self._process_matches(Path(f"/proc/{self.pid}"))
                    or not os.path.samestat(os.stat(f"/proc/{self.pid}/cwd"), self.cwd)
                    or any(not os.path.samestat(path.stat(), info) for path, info in self.bound_directories.items())):
                raise ValueError
            return self.confirm()
        except (OSError, RuntimeError, ValueError):
            self._invalidate()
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
        host = Path.home() / HOST_CONFIG
        files = tuple((cwd / name, cwd, "Project settings", "project_settings_changed") for name in PROJECT_SETTINGS) + (
            (host / HOST_SETTINGS[0], None, "Host settings", "configuration_changed"),
            (host / HOST_SETTINGS[1], None, "Host login material", "host_login_changed"),
        )
        snapshots = []
        for index, (path, project, label, code) in enumerate(files):
            baseline = prepared[index] if prepared is not None else None
            try:
                current = _read_config(path, project, baseline)
                if baseline is not None and current.identity != baseline.identity:
                    raise ValueError
            except (OSError, ValueError, RuntimeError):
                raise HarnessPreparationError.pre_send(
                    f"Antigravity {label.lower()} changed or could not be verified.", code,
                ) from None
            snapshots.append(current)
        return tuple(snapshots)

    cwd, cwd_id = directory(working_dir)
    selected = read_executable(executable)
    snapshots = read_settings(cwd)
    uid = os.geteuid()

    def verify(path: str, current_executable: str) -> None:
        current_dir, current_id = directory(path)
        if current_id != cwd_id:
            raise HarnessPreparationError.pre_send("The Antigravity working directory changed.",
                                                   "working_directory_changed")
        if current_executable != executable or read_executable(executable) != selected:
            raise executable_changed()
        if os.geteuid() != uid:
            raise HarnessPreparationError.pre_send("Antigravity execution permissions changed.", "configuration_changed")
        read_settings(current_dir, snapshots)

    _, resolved, _, metadata = selected
    return ExecutionBinding(
        (cwd_id, selected, uid, tuple(item.identity for item in snapshots)),
        verify, PreparedExecutable(str(resolved), metadata.revision),
    )
