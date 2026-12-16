"""Read and check the host settings for a private Antigravity mount."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import sys
import time
from collections import deque
from pathlib import Path

LAUNCH_READY = b"ready\n"
LAUNCH_PERMIT = b"1"
LAUNCH_MOUNTED = b"mounted\n"
LAUNCH_VERIFIED = b"verified\n"
EXECUTABLE_CHANGED = b"executable-changed\n"
MIGRATION_REQUIRED = b"native-config-migration-required\n"
_LINUX_SYMLINK_LIMIT = 40
_MCP_CONFIG_NAME = "mcp_config.json"


class NativeConfigMigrationRequired(ValueError):
    pass


def _require_migrated(directory: Path) -> None:
    if not (directory / ".migrated").is_file():
        raise NativeConfigMigrationRequired


def parse_mcp_config(data: str | bytes) -> dict:
    # AGY creates a zero-byte file before the first native server is added.
    # Only that exact representation is equivalent to an absent mapping.
    config = json.loads(data) if data else {}
    if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
        raise ValueError("the MCP settings must contain a server mapping")
    return config


def inspect_config() -> tuple[str, dict]:
    native_dir = (Path.home() / ".gemini/config").resolve(strict=True)
    _require_migrated(native_dir)
    try:
        fd = os.open(native_dir / _MCP_CONFIG_NAME, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        config = {}
    else:
        with os.fdopen(fd, encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("the MCP settings source must be a regular file")
            config = parse_mcp_config(stream.read())
    return str(native_dir), config


def _config_relative(path: Path, native_dir: Path, configured_dir: Path) -> Path | None:
    for root in (configured_dir, native_dir):
        if path.is_relative_to(root):
            return path.relative_to(root)
    return None


def _host_link_target(relative: Path, native_dir: Path, configured_dir: Path) -> Path | None:
    """Follow the in-config prefix, leaving lookup after the first exit to the host."""
    pending = deque(relative.parts)
    current = native_dir
    followed = 1  # The source link already accounted for by the caller.
    while pending:
        part = pending.popleft()
        if part == "..":
            if current == native_dir:
                return current.parent.joinpath(*pending)
            current = current.parent
            continue
        if current == native_dir and part == _MCP_CONFIG_NAME:
            # The upper layer always supplies this name as a regular file.
            return None
        entry = current / part
        try:
            mode = entry.lstat().st_mode
            if not stat.S_ISLNK(mode):
                if pending and not stat.S_ISDIR(mode):
                    return None
                current = entry
                continue
            if followed == _LINUX_SYMLINK_LIMIT:
                return None
            link = entry.readlink()
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return None
        followed += 1
        if link.is_absolute():
            internal = _config_relative(link, native_dir, configured_dir)
            if internal is None:
                return link.joinpath(*pending)
            current = native_dir
            link = internal
        pending.extendleft(reversed(link.parts))
    return None


def _rebase_config_links(native_dir: Path, configured_dir: Path, private_config: Path, overlay: Path) -> None:
    # Rebase where lookup starts and keep the link chain for the filesystem.
    # Relative links that stay within the overlay already move with it.
    mcp_file = native_dir / _MCP_CONFIG_NAME
    for directory, dirs, files in os.walk(native_dir):
        for name in dirs + files:
            source = Path(directory) / name
            if source == mcp_file or not source.is_symlink():
                continue
            try:
                link = source.readlink()
            except FileNotFoundError:
                continue
            absolute = link.is_absolute()
            if absolute:
                relative = _config_relative(link, native_dir, configured_dir)
                if relative is None:
                    continue
            else:
                relative = source.parent.relative_to(native_dir) / link
            target = _host_link_target(relative, native_dir, configured_dir)
            if target is None:
                if not absolute:
                    continue
                target = private_config / relative
            rebased = overlay / source.relative_to(native_dir)
            rebased.parent.mkdir(parents=True, exist_ok=True)
            rebased.symlink_to(target)


def config_revision(config: dict) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def file_revision(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _snapshot_executable(executable: Path, expected: tuple[int, ...], snapshot: Path) -> tuple[int, ...] | None:
    try:
        source_fd = os.open(executable, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(source_fd, "rb") as source:
        info = os.fstat(source_fd)
        if not stat.S_ISREG(info.st_mode) or file_revision(info) != expected:
            return None
        with snapshot.open("xb") as target:
            remaining = info.st_size
            while remaining:
                data = source.read(min(remaining, 1024 * 1024))
                if not data:
                    return None
                target.write(data)
                remaining -= len(data)
            if source.read(1) or file_revision(os.fstat(source_fd)) != expected:
                return None
            target.flush()
            os.fchmod(target.fileno(), stat.S_IRUSR | stat.S_IXUSR)
            return file_revision(os.fstat(target.fileno()))


def _require_snapshot(path: Path, revision: tuple[int, ...]) -> None:
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and file_revision(info) == revision:
            return
    except OSError:
        pass
    os.write(1, EXECUTABLE_CHANGED)
    raise SystemExit(1)


def _mount_if_current(guard_path: str, mount: list[str]) -> None:
    # This is the authorized child, in the final cwd and the original PGID.
    # Recheck here so neither late authorization nor scanning blocks the server.
    guard = json.loads(Path(guard_path).read_text(encoding="utf-8"))
    remaining = guard["deadline"] - time.monotonic()
    if remaining <= 0:
        raise ValueError("the mount preparation deadline passed")
    signal.setitimer(signal.ITIMER_REAL, remaining)
    native_dir, config = inspect_config()
    if (native_dir != guard["directory"] or str(Path.cwd()) != guard["cwd"]
            or config_revision(config) != guard["revision"] or time.monotonic() >= guard["deadline"]):
        raise ValueError("the mount no longer matches the inspected configuration")
    command = mount.index("--")
    executable = Path(guard["executable"])
    private_root = Path(guard_path).parent
    gemini = private_root / "gemini"
    host_gemini = Path.home() / ".gemini"
    # Only config belongs to the overlay. --app-data-dir still selects
    # the original state even if steering observation is unavailable.
    for source in host_gemini.iterdir():
        if source.name != "config":
            (gemini / source.name).symlink_to(source)
    _rebase_config_links(Path(native_dir), host_gemini / "config", gemini / "config", private_root / "overlay")
    snapshot = private_root / "agy-executable"
    snapshot_revision = _snapshot_executable(executable, tuple(guard["executable_revision"]), snapshot)
    if snapshot_revision is None:
        os.write(1, EXECUTABLE_CHANGED)
        raise SystemExit(1)
    # Wait for the original Run to commit launch before mounting or starting
    # the ACP peer. The mount uses the copy made during verification.
    os.write(1, LAUNCH_READY)
    if os.read(0, 1) != LAUNCH_PERMIT or time.monotonic() >= guard["deadline"]:
        raise SystemExit(1)
    _require_snapshot(snapshot, snapshot_revision)
    if guard.get("observe"):
        snapshot_fd = os.open(snapshot, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        os.set_inheritable(snapshot_fd, True)
        bind = ["--perms", "500", "--ro-bind-data", str(snapshot_fd)]
    else:
        bind = ["--ro-bind", str(snapshot)]
    mounted = [*mount[:command], *bind, str(executable), "--",
               sys.executable, "-I", __file__, "--mounted", guard_path, json.dumps(snapshot_revision), *mount[command + 1:]]
    # The mount supervisor can outlive preparation. The Run bounds mount
    # confirmation, and the verification child uses the same cutoff.
    signal.setitimer(signal.ITIMER_REAL, 0)
    os.execv(mounted[0], mounted)


def _await_exec_permit() -> None:
    os.write(1, f"{os.getpid()}\n".encode())
    if os.read(0, 1) != LAUNCH_PERMIT:
        raise SystemExit(1)


def _start_in_mount(guard_path: str, snapshot_revision: tuple[int, ...], command: list[str]) -> None:
    # Resolve the same path AGY uses, from inside the completed mount.
    guard = json.loads(Path(guard_path).read_text(encoding="utf-8"))
    remaining = guard["deadline"] - time.monotonic()
    if remaining <= 0:
        raise ValueError("the mount preparation deadline passed")
    signal.setitimer(signal.ITIMER_REAL, remaining)
    private_root = Path(guard_path).parent
    if command[0] != guard["executable"]:
        os.write(1, EXECUTABLE_CHANGED)
        raise SystemExit(1)
    program = Path(command[0])
    snapshot = private_root / "agy-executable"
    if guard.get("observe"):
        # A read-only bind of the original snapshot retains a writable
        # host alias. Verify the unlinked mount before releasing the helper.
        _require_snapshot(snapshot, snapshot_revision)
        info = program.stat()
        if (info.st_nlink or not os.statvfs(program).f_flag & os.ST_RDONLY
                or info.st_size != snapshot_revision[2]):
            os.write(1, EXECUTABLE_CHANGED)
            raise SystemExit(1)
        with snapshot.open("rb") as original, program.open("rb") as mounted:
            while chunk := original.read(1024 * 1024):
                if mounted.read(len(chunk)) != chunk:
                    os.write(1, EXECUTABLE_CHANGED)
                    raise SystemExit(1)
        _require_snapshot(snapshot, snapshot_revision)
    else:
        _require_snapshot(program, snapshot_revision)
    native_config = private_root / "gemini/config"
    _require_migrated(native_config)
    private_config = private_root / "overlay" / _MCP_CONFIG_NAME
    config_fd = os.open(native_config / _MCP_CONFIG_NAME, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(config_fd, "rb") as config:
        if (not stat.S_ISREG(os.fstat(config_fd).st_mode)
                or config.read(private_config.stat().st_size + 1) != private_config.read_bytes()):
            raise ValueError("the native MCP settings do not match the Run configuration")
    if time.monotonic() >= guard["deadline"]:
        raise ValueError("the mount preparation deadline passed")
    os.write(1, LAUNCH_MOUNTED)
    if guard.get("observe"):
        _await_exec_permit()
        _require_snapshot(snapshot, snapshot_revision)
        _require_snapshot(program, file_revision(info))
        if time.monotonic() >= guard["deadline"]:
            raise SystemExit(1)
        os.write(1, LAUNCH_VERIFIED)
    signal.setitimer(signal.ITIMER_REAL, 0)
    os.execv(command[0], command)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 1:
            print(json.dumps(inspect_config()))
        elif sys.argv[1] == "--observed":
            _await_exec_permit()
            os.execv(sys.argv[2], sys.argv[2:])
        elif sys.argv[1] == "--mounted":
            _start_in_mount(sys.argv[2], tuple(json.loads(sys.argv[3])), sys.argv[4:])
        else:
            _mount_if_current(sys.argv[1], sys.argv[2:])
    except NativeConfigMigrationRequired:
        os.write(1, MIGRATION_REQUIRED)
        raise SystemExit(1) from None
    except (OSError, ValueError):
        # Only the private stdout result carries settings. Errors carry no
        # contents or credential values from the user's configuration.
        if len(sys.argv) > 1:
            print("Antigravity MCP settings changed before mount or could not be verified.", file=sys.stderr)
        raise SystemExit(1) from None
