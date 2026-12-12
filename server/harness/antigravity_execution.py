"""Facts bound to the original AGY process before it can receive input."""

import asyncio
import ctypes
import fcntl
import hashlib
import os
import stat
import struct
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from ._agy_mcp_config import file_revision
from .driver_host import DirectAcpLaunch
from .events import HarnessPreparationError
from .profile import ExecutionBinding, PreparedExecutable

# These are CLI JSON settings and OAuth metadata, not data or executable files.
_MAX_CONFIG_BYTES = 1024 * 1024
_FILE_ATTEMPTS = 3

PROJECT_SETTINGS = (".agents/settings.json", ".gemini/settings.json", ".gemini/antigravity-cli/settings.json")
HOST_LOGIN_MATERIAL = "antigravity-oauth-token"
HOST_SETTINGS = ("settings.json", HOST_LOGIN_MATERIAL)
HOST_CONFIG = ".gemini/antigravity-cli"
# Keep the existing release digest slots. Uncovered customization sources
# also have to stay absent for the entire observation window.
STEER_CONFIG = (
    *PROJECT_SETTINGS, ".agents/agents", ".agents/hooks.json",
    "~/.gemini/config/agents", "~/.gemini/config/hooks.json",
    "~/.gemini/antigravity-cli/settings.json", "~/.gemini/config/mcp_config.json",
)
_CUSTOMIZATION_ENTRIES = ("agents", "agents.json", "hooks.json", "plugins", "plugins.json")
_OTHER_PROJECT_CUSTOMIZATIONS = (".agent", "_agents", "_agent", ".gemini/config.json")
_MAX_STEER_EXECUTABLE_BYTES = 512 * 1024 * 1024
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
    path: Path, project: Path | None, prepared: _ConfigFile | None, *, require_immutable: bool = False,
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
            if require_immutable:
                # Inotify cannot see writes through an existing shared mapping.
                # These seals protect this inode through every open alias.
                required = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK
                seals = fcntl.fcntl(file, fcntl.F_GET_SEALS)
                if seals & required != required:
                    raise ValueError("ACP configuration contents are mutable")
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


@dataclass(frozen=True)
class AcpReleaseProcess:
    executable_sha256: str
    config_sha256: tuple[str | None, ...]
    verify: Callable[[], bool]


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
        self.files: tuple[_ConfigFile, ...] = ()

    @property
    def config_sha256(self) -> tuple[str | None, ...]:
        return tuple(file.digest.hex() if file.digest is not None else None for file in self.files[:len(STEER_CONFIG)])

    def watch(self, paths: Iterable[Path]) -> None:
        directories: dict[Path, set[str]] = {}
        for path in paths:
            if path.anchor != "/" or ".." in path.parts:
                raise ValueError("ACP settings must have a directly observable path")
            while path != path.parent:
                parent = path.parent
                names = directories.setdefault(parent, set())
                if path.name in names:
                    break  # This entry's ancestors are already in the plan.
                names.add(path.name)
                path = parent

        pending = [Path("/")] if directories else []
        while pending:
            directory = pending.pop()
            names = directories[directory]
            self._watch_entries(directory, {os.fsencode(name) for name in names}, _ENTRY_EVENTS | _ONLY_DIR)
            # Subscribe to names before inspecting them. A missing path is
            # covered by its nearest existing ancestor's entry subscription.
            for name in names:
                path = directory / name
                try:
                    mode = path.lstat().st_mode
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(mode):
                    raise ValueError("ACP settings must have a directly observable path")
                if path in directories:
                    if not stat.S_ISDIR(mode):
                        raise ValueError("ACP settings require a directory ancestor")
                    pending.append(path)
                elif stat.S_ISREG(mode):
                    self._watch_entries(path, {b""}, _CONFIG_EVENTS)

    def _watch_entries(self, location: Path, names: set[bytes], mask: int) -> None:
        descriptor = self.add_watch(self.fd, os.fsencode(location), mask | _DONT_FOLLOW)
        if descriptor < 0:
            raise OSError(ctypes.get_errno(), "Cannot observe ACP settings path")
        self.entries.setdefault(descriptor, set()).update(names)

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
        self.close()
        self.on_change()

    def close(self) -> None:
        if self.fd >= 0:
            self.loop.remove_reader(self.fd)
            os.close(self.fd)
            self.fd = -1


def _release_bound_paths(home: Path, cwd: Path, *, sealed_login: bool) -> tuple[Path, ...]:
    recipe = tuple(home / name[2:] if name.startswith("~/") else cwd / name for name in STEER_CONFIG)
    # Login material shares the lifetime check without entering the release recipe digest.
    return recipe if sealed_login else (*recipe, home / HOST_CONFIG / HOST_LOGIN_MATERIAL)


def _uncovered_customization_paths(home: Path, cwd: Path) -> tuple[Path, ...]:
    # Cover any repository boundary without depending on a mutable Git marker.
    project_entries = tuple(f".agents/{entry}" for entry in (*_CUSTOMIZATION_ENTRIES, "mcp_config.json"))
    project_paths = tuple(
        root / name for root in (cwd, *cwd.parents) for name in (*_OTHER_PROJECT_CUSTOMIZATIONS, *project_entries)
    )
    parent_settings = tuple(root / ".agents/settings.json" for root in cwd.parents)
    personal_paths = tuple(home / ".gemini/config" / entry for entry in _CUSTOMIZATION_ENTRIES)
    return (*project_paths, *parent_settings, *personal_paths)


def _require_absent(paths: tuple[Path, ...]) -> None:
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise ValueError("ACP release has an uncovered customization source")


def observe_release_configuration(
    home: str, working_dir: str, on_change: Callable[[], None], *, executable: str | None = None,
    sealed_login: bool = False,
) -> AcpConfigObservation | None:
    if not os.path.isabs(home):
        return None
    observer = None
    try:
        cwd, native_home = Path(working_dir).resolve(strict=True), Path(home).resolve(strict=True)
        if Path(home) != native_home or Path(working_dir) != cwd:
            return None
        observer = AcpConfigObservation(on_change)
        paths = _release_bound_paths(native_home, cwd, sealed_login=sealed_login)
        uncovered = _uncovered_customization_paths(native_home, cwd)
        watched = [*paths, *uncovered]
        if sealed_login:
            watched.append(native_home / HOST_CONFIG / HOST_LOGIN_MATERIAL)
        if executable is not None:
            watched.append(Path(executable))
        observer.watch(watched)
        _require_absent(uncovered)
        observer.files = tuple(
            _read_config(path, cwd if path.is_relative_to(cwd) else None, None, require_immutable=True)
            for path in paths
        )
        observer.start()
        if observer.confirm():
            return observer
    except (AttributeError, OSError, RuntimeError, ValueError):
        pass
    if observer is not None:
        observer.close()
    return None


def identify_release_process(
    launch: DirectAcpLaunch, executable: PreparedExecutable, working_dir: str,
) -> AcpReleaseProcess | None:
    """Observe the executable of the process that owns stdin and its config files."""
    observation = launch.config_observation
    if observation is None:
        return None
    proc_executable = Path(f"/proc/{launch.pid}/exe")
    cwd = Path(working_dir).resolve()
    home = Path(launch.home).resolve()
    files = _release_bound_paths(home, cwd, sealed_login=launch.verify_login_view is not None)
    uncovered = _uncovered_customization_paths(home, cwd)
    digest = release_executable_digest(proc_executable, executable)
    if digest is None:
        return None

    def verify() -> bool:
        try:
            if (not observation.confirm() or file_revision(proc_executable.stat()) != executable.revision
                    or Path(launch.home).resolve(strict=True) != home
                    or Path(working_dir).resolve(strict=True) != cwd
                    or (launch.verify_login_view is not None and not launch.verify_login_view())):
                return False
            _require_absent(uncovered)
            unchanged = all(
                _read_config(
                    path, cwd if path.is_relative_to(cwd) else None, saved, require_immutable=True,
                ).metadata == saved.metadata
                and _location(path, cwd if path.is_relative_to(cwd) else None) == saved.path
                for path, saved in zip(files, observation.files, strict=True)
            )
            return unchanged and observation.confirm()
        except (OSError, RuntimeError, ValueError):
            return False

    return AcpReleaseProcess(digest, observation.config_sha256, verify)


def release_executable_digest(path: Path, executable: PreparedExecutable) -> str | None:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or file_revision(info) != executable.revision
                    or info.st_size > _MAX_STEER_EXECUTABLE_BYTES):
                return None
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if file_revision(os.fstat(stream.fileno())) != executable.revision:
                return None
    except (OSError, RuntimeError, ValueError):
        return None
    return digest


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
        verify, PreparedExecutable(str(resolved), metadata.revision), snapshots[-1].digest,
    )
