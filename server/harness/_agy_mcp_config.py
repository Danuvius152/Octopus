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

MAX_CONFIG_BYTES = 1024 * 1024
LAUNCH_PERMIT = b"1"
LAUNCH_MOUNTED = b"mounted "
LAUNCH_VERIFIED = b"verified\n"
EXECUTABLE_CHANGED = b"executable-changed\n"
MIGRATION_REQUIRED = b"native-config-migration-required\n"
_LINUX_SYMLINK_LIMIT = 40
_MCP_CONFIG_NAME = "mcp_config.json"


class NativeConfigMigrationRequired(ValueError):
    pass


def _require_migrated(directory: Path) -> None:
    marker = directory / ".migrated"
    if not marker.is_file() or marker.stat().st_size > MAX_CONFIG_BYTES:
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
    return str(native_dir), read_mcp_config(native_dir / _MCP_CONFIG_NAME)


def read_mcp_config(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
        config = {}
    else:
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_CONFIG_BYTES:
                raise ValueError("invalid native settings source")
            data = stream.read(MAX_CONFIG_BYTES + 1)
            if len(data) != before.st_size or file_revision(os.fstat(fd)) != file_revision(before):
                raise ValueError("unstable native settings source")
            config = parse_mcp_config(data)
    return config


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


def check_bridge(root: Path, revision: tuple[int, ...] | list[int] | None) -> None:
    if revision is not None and file_revision((root / "ask.json").lstat()) != tuple(revision):
        raise ValueError("the private ask route changed")


def _check_executable(guard: dict, fd: int) -> None:
    try:
        expected = tuple(guard["executable_revision"])
        interpreter = guard["interpreter"]
        if (file_revision(os.fstat(fd)) == expected and file_revision(os.stat(guard["executable"])) == expected
                and (not interpreter or file_revision(os.stat(interpreter[0])) == tuple(interpreter[1]))):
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
    private_root = Path(guard_path).parent
    gemini = private_root / "gemini"
    host_gemini = Path.home() / ".gemini"
    # Only config belongs to the overlay. --app-data-dir still selects
    # the original state.
    for source in host_gemini.iterdir():
        if source.name != "config":
            (gemini / source.name).symlink_to(source)
    _rebase_config_links(Path(native_dir), host_gemini / "config", gemini / "config", private_root / "overlay")
    mounted = [*mount[:command], "--", sys.executable, "-I", __file__, "--mounted", guard_path, *mount[command + 1:]]
    # The mount supervisor can outlive preparation. The Run bounds mount
    # confirmation, and the verification child uses the same cutoff.
    signal.setitimer(signal.ITIMER_REAL, 0)
    os.execv(mounted[0], mounted)


def _check_mount(guard: dict, native_config: Path) -> None:
    if (not native_config.is_mount()
            or str(Path.cwd()) != guard["cwd"] or os.geteuid() != guard["uid"]):
        raise ValueError("unexpected private launch identity")
    # Check the effective overlay, not a second read of the source that
    # populated it. The digest was fixed before submitting this process.
    _require_migrated(native_config)
    check_bridge(native_config.parent.parent, guard["bridge_revision"])
    config = native_config / _MCP_CONFIG_NAME
    with os.fdopen(os.open(config, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size != guard["size"]
                or hashlib.sha256(stream.read(guard["size"] + 1)).hexdigest() != guard["digest"]
                or file_revision(config.lstat()) != file_revision(info)):
            raise ValueError("the native MCP settings do not match the Run configuration")


def _start_in_mount(guard_path: str, command: list[str]) -> None:
    guard = json.loads(Path(guard_path).read_text(encoding="utf-8"))
    remaining = guard["deadline"] - time.monotonic()
    if remaining <= 0 or command[0] != guard["executable"]:
        raise ValueError("invalid mounted executable or deadline")
    signal.setitimer(signal.ITIMER_REAL, remaining)
    native_config = Path(guard_path).parent / "gemini/config"
    _check_mount(guard, native_config)
    try:
        fd = os.open(command[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if os.pread(fd, 2, 0) == b"#!" and not guard["interpreter"]:
            os.write(1, EXECUTABLE_CHANGED)
            raise SystemExit(1)
    except OSError:
        os.write(1, EXECUTABLE_CHANGED)
        raise SystemExit(1) from None
    _check_executable(guard, fd)
    os.write(1, LAUNCH_MOUNTED + f"{os.getpid()} {fd}\n".encode())
    if os.read(0, 1) != LAUNCH_PERMIT or time.monotonic() >= guard["deadline"]:
        raise SystemExit(1)
    # Owner admission may have waited for a transaction after MOUNTED.
    _check_mount(guard, native_config)
    _check_executable(guard, fd)
    if guard["interpreter"]:
        # Linux passes /dev/fd/N to the shebang interpreter. Only the script
        # needs to remain open across exec. Native binaries keep CLOEXEC.
        os.set_inheritable(fd, True)
    os.write(1, LAUNCH_VERIFIED)
    signal.setitimer(signal.ITIMER_REAL, 0)
    os.execve(fd, command, os.environ)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--mounted":
            _start_in_mount(sys.argv[2], sys.argv[3:])
        else:
            _mount_if_current(sys.argv[1], sys.argv[2:])
    except NativeConfigMigrationRequired:
        os.write(1, MIGRATION_REQUIRED)
        raise SystemExit(1) from None
    except (OSError, ValueError, RecursionError):
        # Only the private stdout result carries settings. Errors carry no
        # contents or credential values from the user's configuration.
        if len(sys.argv) > 1:
            print("Antigravity MCP settings changed before mount or could not be verified.", file=sys.stderr)
        raise SystemExit(1) from None
