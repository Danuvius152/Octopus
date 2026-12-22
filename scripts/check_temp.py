"""Private temporary runs for verification and explicit offline maintenance."""

from __future__ import annotations

import fcntl
import os
import pwd
import re
import shutil
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

RUN = re.compile(r"run-[0-9a-f]{32}")
MANAGED_RUN = re.compile(r"(?:run|staged)-[0-9a-f]{32}")
RUNTIME_ENV = "OCTOPUS_CHECK_RUNTIME"
TMPFS_ENV = "OCTOPUS_TEST_TMPFS"
MIN_TMPFS_BYTES = 128 * 1024 * 1024
STALE_SECONDS = 24 * 60 * 60


def probe_environment() -> dict[str, str]:
    """Input probes must not inherit paths replaced by the formal pytest launcher."""
    env = dict(os.environ)
    for key in ("TMPDIR", "TEMP", "TMP", RUNTIME_ENV, TMPFS_ENV, "PYTEST_DEBUG_TEMPROOT", "PYTHONPYCACHEPREFIX"):
        env.pop(key, None)
    return env


def filesystem_type(path: Path) -> str:
    path = path.resolve()
    mount = Path("/")
    filesystem = ""
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, after = line.split(" - ", 1)
        name = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), before.split()[4])
        candidate = Path(name)
        if path.is_relative_to(candidate) and len(candidate.parts) >= len(mount.parts):
            mount = candidate
            filesystem = after.split()[0]
    if not filesystem:
        raise OSError(f"Cannot identify filesystem for {path}")
    return filesystem


def disk_cache() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(cache) if cache and Path(cache).is_absolute() else Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache"
    path = base / "octopus-tests"
    if filesystem_type(path) in {"tmpfs", "ramfs"}:
        raise OSError(f"Octopus tests require disk-backed storage at {path}")
    return path


def temp_base(tmpfs: Path | None = None) -> Path:
    if tmpfs is None:
        return disk_cache() / "check-tmp"
    tmpfs = tmpfs.resolve(strict=True)
    if not tmpfs.is_dir() or filesystem_type(tmpfs) != "tmpfs":
        raise ValueError(f"Expected a tmpfs directory: {tmpfs}")
    return tmpfs / f"octopus-check-{os.getuid()}"


def formal_storage() -> tuple[str, str]:
    """Formal gates use the disk root. Only focused pytest can request tmpfs."""
    base = temp_base()
    return str(base), str(base.resolve())


@contextmanager
def private_directory(path: Path) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError(f"Expected a private directory owned by the current user: {path}")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def private_lock(path: Path, operation: int, *, create: bool = True) -> Iterator[int]:
    with private_directory(path) as directory:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT
        fd = os.open(".lease", flags, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise OSError(f"Expected a private runtime lease file at {path / '.lease'}")
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            yield directory
        finally:
            os.close(fd)


def require_tmpfs_capacity(path: Path) -> None:
    if filesystem_type(path) != "tmpfs":
        raise ValueError(f"Expected a tmpfs directory: {path}")
    if shutil.disk_usage(path).free < MIN_TMPFS_BYTES:
        raise OSError(f"Need at least {MIN_TMPFS_BYTES // (1024 * 1024)} MiB free on tmpfs: {path}")


def verify_tmpfs_run(path: Path) -> None:
    if not RUN.fullmatch(path.name) or path.parent.name != f"octopus-check-{os.getuid()}":
        raise ValueError(f"Expected a private check run on tmpfs: {path}")
    with private_directory(path.parent), private_directory(path):
        require_tmpfs_capacity(path)
    try:
        with private_lock(path, fcntl.LOCK_SH, create=False):
            raise ValueError(f"Expected an active check lease for tmpfs: {path}")
    except BlockingIOError:
        return
    except FileNotFoundError as error:
        raise ValueError(f"Expected an active check lease for tmpfs: {path}") from error


class CheckTemp:
    def __init__(self, tmpfs: Path | None = None):
        self.path: Path
        self.locks = ExitStack()
        created: Path | None = None
        base = temp_base(tmpfs)
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        def acquire(path: Path, operation: int) -> None:
            try:
                self.locks.enter_context(private_lock(path, operation))
            except BlockingIOError as error:
                raise OSError(f"Temporary storage is in use: {path}") from error

        try:
            acquire(base, fcntl.LOCK_SH)
            if tmpfs is not None:
                require_tmpfs_capacity(base)
            candidate = base / f"run-{uuid4().hex}"
            candidate.mkdir(mode=0o700)
            created = candidate
            self.path = candidate
            acquire(self.path, fcntl.LOCK_EX)
        except BaseException as exc:
            try:
                if created is not None:
                    try:
                        shutil.rmtree(created)
                    except OSError as cleanup_error:
                        exc.add_note(f"Could not remove {created}: {cleanup_error}")
            finally:
                self.locks.close()
            raise

    def close(self, *, retired: bool) -> None:
        try:
            if retired:
                try:
                    shutil.rmtree(self.path)
                except OSError as error:
                    raise OSError(f"Cannot remove check temporary directory {self.path}: {error}") from error
        finally:
            self.locks.close()


class FilterRetirementError(OSError):
    """Git descendants may still be using the stream and checkout directories."""


@contextmanager
def probe_directory() -> Iterator[Path]:
    """Keep Git's index copies and filter streams on the same disk as the formal runs."""
    scratch = CheckTemp()
    retired = True
    try:
        yield scratch.path
    except FilterRetirementError:
        retired = False
        raise
    finally:
        scratch.close(retired=retired)


def clean_tmp(run: str, tmpfs: Path | None = None) -> None:
    if run and not MANAGED_RUN.fullmatch(run):
        raise ValueError(f"Expected a run-<uuid> or staged-<uuid> directory name: {run}")
    base = temp_base(tmpfs)
    if not base.exists() and not run:
        return
    try:
        with private_lock(base, fcntl.LOCK_EX):
            for candidate in sorted(base.iterdir()):
                if not MANAGED_RUN.fullmatch(candidate.name) or (run and candidate.name != run):
                    continue
                try:
                    with private_directory(candidate) as fd:
                        lease_created = True
                        try:
                            created = os.stat(".lease", dir_fd=fd, follow_symlinks=False).st_mtime
                        except FileNotFoundError:
                            lease_created = False
                            created = os.fstat(fd).st_mtime
                        expired = time.time() - created >= STALE_SECONDS
                    if not expired:
                        continue
                    with private_lock(candidate, fcntl.LOCK_EX) as fd:
                        if not lease_created:
                            # The owner may have stopped before creating its
                            # lease. Preserve the age used for candidate listing.
                            os.utime(".lease", (created, created), dir_fd=fd, follow_symlinks=False)
                        checkout = candidate / "source"
                        worktree = checkout / ".git"
                        if candidate.name.startswith("staged-") and (worktree.exists() or worktree.is_symlink()):
                            if run:
                                raise ValueError(f"Remove the registered Git worktree before cleaning {checkout}")
                            continue
                        if run:
                            shutil.rmtree(candidate)
                            print(f"Removed {candidate}")
                            return
                        else:
                            print(candidate)
                except (BlockingIOError, NotADirectoryError, FileNotFoundError):
                    continue
    except BlockingIOError as error:
        raise OSError(f"Temporary storage is in use: {base}") from error
    if run:
        raise ValueError(f"No eligible expired run at {base / run}")
