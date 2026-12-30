"""Account archives: one stable copy, two offline operations, domain-owned facts.

Callers may supply a source lifecycle context. Entering it must drain and stop
all relevant writers; exiting must restore them, including after copy failure.
Without that context only an already stopped installation can be exported.
"""

from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
import select
import shutil
import sqlite3
import stat
import struct
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Collection, Iterator
from contextlib import (
    AbstractContextManager,
    ExitStack,
    closing,
    contextmanager,
    nullcontext,
)
from copy import copy
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from .agent_memory import retirement_name, verify_pending_agent_paths
from .application_resources import installation_writer_runtime, runtime_dir_for
from .config import Settings, _file_identity, _pin_dotenv
from .db.portability import (
    read_account,
    read_archive_paths,
    rebind_account,
    require_retired_application_writers,
    snapshot_account,
    verify_account_archive_rows,
)
from .directory_cleanup import (
    OPEN_DIRECTORY,
    empty_directory,
    mount_id,
    move_unoccupied,
)
from .fs_sync import sync_directory as _sync_directory
from .monitor.files import SQLITE_SIDECARS as _SQLITE_SIDECARS
from .monitor.files import installed_metrics_path, instance_metrics_path
from .monitor.files import sqlite_files as _sqlite_files
from .service_installation import (
    _DIRECTORIES,
    _FILES,
    _PROVIDER_HOMES,
    InstallationOwner,
    _overlaps,
    _service_environment,
    antigravity_home_paths,
    environment_path,
)
from .storage_verification import _reader, verify_main
from .workspace import account_fork_root, managed_fork_entries

FORMAT = 1
_MANIFEST_LIMIT = 64 << 20
_DIRECTORY_BYTES = 64 << 20
_MEMBER_COUNT = 400_000
_METADATA_LIMIT = 1 << 20
PATH_SETTINGS = (*_DIRECTORIES, *_FILES)
_PORTABLE_SETTINGS = {
    *PATH_SETTINGS,
    "default_backend",
    "max_concurrent_turns_per_user",
    "turn_idle_timeout_seconds",
    "turn_idle_timeout_by_backend",
    "turn_idle_max_retries",
    "turn_max_seconds",
    "ask_user_question_timeout_seconds",
    "wiki_reconcile_seconds",
    "wiki_selection_page_size",
    "wiki_selection_max_page_size",
    "wiki_selection_max_candidates",
    "wiki_selection_ttl_seconds",
}
_WIKI_SIDECARS = tuple(f"index.sqlite3{suffix}" for suffix in _SQLITE_SIDECARS)
_WIKI_LEDGER_FILES = ("index.sqlite3", *_WIKI_SIDECARS)
_WIKI_LOCK_FILES = ("observer.lock", "vault.lock", "config.lock")
_WIKI_EXCLUDED_FILES = (*_WIKI_LEDGER_FILES, *_WIKI_LOCK_FILES)
_INSTALLATION_MARKER_NAME = ".octopus-installation"


class _ArchiveSettings(Settings):
    """Validate archive inputs without inheriting the import process's configuration."""

    model_config = SettingsConfigDict(env_file=None)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def software_version(*, source: Path | None = None) -> str:
    """Identify the installed Python implementation, including uncommitted builds."""
    root = Path(__file__).parent if source is None else source / "server"
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def _relative(path: Path, home: Path) -> str:
    try:
        result = path.relative_to(home).as_posix()
    except ValueError as error:
        raise ValueError(f"Migration supports the selected home layout only: {path}") from error
    if result == ".":
        raise ValueError("The whole home directory cannot be a migration resource")
    _safe_relative(result)
    return result


def _safe_relative(value: str) -> Path:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")) or "\\" in value:
        raise ValueError("Archive contains an invalid relative path")
    return Path(*path.parts)


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _require_traversable(entries: dict, directory: Path) -> None:
    # Both ends use private staging permissions. Every declared child must
    # still be reachable by its new owner after restoring the original modes.
    ancestor = entries.get(directory.as_posix(), {})
    if ancestor.get("kind") != "directory":
        raise ValueError("Archive entry traverses an undeclared or non-directory parent")
    if type(ancestor.get("mode")) is not int or not ancestor["mode"] & stat.S_IXUSR:
        raise ValueError(f"Cannot traverse restored directory: {directory}")


def _verify_archive_parents(entries: dict) -> None:
    for parent in {Path(name).parent for name in entries} - {Path(".")}:
        _require_traversable(entries, parent)


def _walk_staging(root: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    """An unreadable subtree is neither an empty inventory nor a durable copy."""
    def unavailable(error: OSError) -> None:
        raise error

    return root.walk(top_down=False, on_error=unavailable)


def _sync_tree(root: Path, synced: dict[Path, os.stat_result]) -> None:
    for directory, _folders, files in _walk_staging(root):
        for name in files:
            path = directory / name
            if path in synced and path.lstat() == synced[path]:
                continue
            if not path.is_symlink():
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
        _sync_directory(directory)


class _ImportDirectories:
    """Keep staging, publication and rollback on the inspected directory objects."""

    def __init__(self, resources: ExitStack, existing: Path):
        self.resources = resources
        self.root = existing
        self.fd = os.open(existing, OPEN_DIRECTORY)
        resources.callback(os.close, self.fd)
        self.mount = mount_id(self.fd)
        self.parents = {existing: os.fstat(self.fd)}
        self.staging_parent = Path(f"/proc/self/fd/{self.fd}")
        # One queue for all publication roots and parents. A removed inode could
        # otherwise be recycled with the same device and inode numbers.
        self.watch = _new_watch()
        resources.callback(os.close, self.watch)
        self.loss = select.poll()
        self.loss.register(self.watch, select.POLLIN)

    def remember(self, fd: int) -> os.stat_result:
        _watch_path(self.watch, Path(f"/proc/self/fd/{fd}"), _IN_DELETE_SELF)
        info = os.fstat(fd)
        if not info.st_nlink:
            raise ValueError("Account publication object disappeared")
        return info

    def require_intact(self) -> None:
        # Never drain the queue. Deletion, overflow or watch loss invalidates
        # the evidence for the rest of this import, including rollback.
        if self.loss.poll(0):
            raise ValueError("Account publication object lost during import")

    @contextmanager
    def parent(self, parent: Path, *, create: bool = False, preflight: bool = False) -> Iterator[int]:
        """Walk from the pinned ancestor. Hold only the current step and its parent."""
        current = self.root
        fd = os.dup(self.fd)
        try:
            for part in parent.relative_to(self.root).parts:
                current /= part
                known = self.parents.get(current)
                try:
                    child = os.open(part, OPEN_DIRECTORY, dir_fd=fd)
                except FileNotFoundError:
                    if preflight and known is None:
                        break  # Inspect only the existing prefix before staging.
                    if not create or known is not None:
                        raise
                    os.mkdir(part, 0o700, dir_fd=fd)
                    child = os.open(part, OPEN_DIRECTORY, dir_fd=fd)
                except NotADirectoryError as error:
                    raise ValueError(f"Target path traverses a symlink or non-directory: {current}") from error
                previous, fd = fd, child
                try:
                    if mount_id(fd) != self.mount:
                        raise ValueError(f"Account publication crosses a mount: {current}")
                    if known is None:
                        self.parents[current] = self.remember(fd)
                    elif not os.path.samestat(known, os.fstat(fd)):
                        raise ValueError("Target home or publication parent changed during import")
                    self.require_intact()
                    if create:
                        os.fsync(fd)
                        os.fsync(previous)
                finally:
                    os.close(previous)
            yield fd
        finally:
            os.close(fd)

    def verify(self) -> None:
        for path, identity in self.parents.items():
            if path.resolve() != path or not os.path.samestat(path.lstat(), identity):
                raise ValueError("Target home or publication parent changed during import")
        self.require_intact()


_IN_CREATE = 0x100
_IN_DELETE_SELF = 0x400
_IN_ISDIR = 0x40000000
_IN_EVENT = struct.Struct("iIII")


def _new_watch() -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "Cannot observe account import directories")
    return fd


def _watch_path(fd: int, path: Path, mask: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.inotify_add_watch(fd, os.fsencode(path), mask) < 0:
        raise OSError(ctypes.get_errno(), "Cannot watch account import path")


def _observed_creation(watch: int, name: str) -> bool:
    """Require one directory creation and no other event for this name."""
    limit = 65536
    try:
        events = os.read(watch, limit)
    except BlockingIOError:
        return False
    # A maximum-length name may leave the next event queued.
    if len(events) > limit - _IN_EVENT.size - 256:
        return False
    expected = os.fsencode(name)
    created = False
    offset = 0
    while offset < len(events):
        if len(events) - offset < _IN_EVENT.size:
            return False
        descriptor, mask, _, length = _IN_EVENT.unpack_from(events, offset)
        offset += _IN_EVENT.size
        if descriptor < 0 or not length or offset + length > len(events):
            return False  # queue overflow, watch loss or incomplete evidence
        if events[offset:offset + length].rstrip(b"\0") == expected:
            if created or mask != _IN_CREATE | _IN_ISDIR:
                return False
            created = True
        offset += length
    return created


class _ImportStaging:
    """Bind all temporary I/O and cleanup to the same private directory."""

    def __init__(self, directories: _ImportDirectories):
        self.parent = directories.fd
        watch = _new_watch()
        try:
            # Child attributes, both sides of renames, creation and deletion.
            _watch_path(watch, directories.staging_parent, 0x04 | 0x40 | 0x80 | _IN_CREATE | 0x200)
            self.name = Path(tempfile.mkdtemp(prefix=".octopus-import-", dir=directories.staging_parent)).name
            self.fd = os.open(self.name, OPEN_DIRECTORY, dir_fd=self.parent)
            directories.resources.callback(os.close, self.fd)
            self.identity = os.fstat(self.fd)
            # A cached open can see a rename before fsnotify_move. Linux
            # takes the parent lock even for a same-name rename, and queues
            # notifications before releasing that lock. No entry is changed.
            os.rename(self.name, self.name, src_dir_fd=self.parent, dst_dir_fd=self.parent)
            if (not _observed_creation(watch, self.name) or self.identity.st_uid != os.geteuid()
                    or self.identity.st_mode & 0o077):
                raise ValueError(f"Unverified account staging directory: {directories.root / self.name}")
        finally:
            os.close(watch)
        self.mount = directories.mount
        self.path = Path(f"/proc/self/fd/{self.fd}")
        self.verify()
        if os.listdir(self.fd):
            raise ValueError("Account staging directory is not empty")

    def verify(self) -> None:
        current = os.stat(self.name, dir_fd=self.parent, follow_symlinks=False)
        if not os.path.samestat(current, self.identity) or mount_id(self.fd) != self.mount:
            raise ValueError("Account staging directory changed during import")

    def remove(self) -> None:
        self.verify()
        empty_directory(self.fd, self.mount, make_writable=True)
        self.verify()
        os.rmdir(self.name, dir_fd=self.parent)
        os.fsync(self.parent)


@dataclass(frozen=True)
class _SearchOnlyDirectory:
    relative: Path
    identity: os.stat_result

    def restore_access(self, staging: _ImportStaging) -> None:
        # O_PATH can open a directory even after its read bit was removed.
        fd = os.open(self.relative, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=staging.fd)
        try:
            if mount_id(fd) != staging.mount or not os.path.samestat(os.fstat(fd), self.identity):
                raise ValueError("Restricted directory changed during account rollback")
            os.chmod(f"/proc/self/fd/{fd}", 0o700)
        finally:
            os.close(fd)


def _prepare_roots(
    staging: Path, names: list[str], entries: dict, search_only: list[_SearchOnlyDirectory],
) -> dict[str, os.stat_result]:
    """Record roots and finish child modes in private. Moving a directory
    between parents needs write access to the directory itself for '..'.
    """
    identities = {name: (staging / name).lstat() for name in names}
    for name, entry in sorted(entries.items(), key=lambda item: len(Path(item[0]).parts), reverse=True):
        if entry["kind"] != "directory" or name in identities:
            continue
        if not any(str(parent) in identities for parent in Path(name).parents):
            continue
        fd = os.open(staging / name, OPEN_DIRECTORY)
        try:
            if not entry["mode"] & stat.S_IRUSR:
                search_only.append(_SearchOnlyDirectory(Path(name), os.fstat(fd)))
            os.fchmod(fd, entry["mode"])
            os.fsync(fd)
        finally:
            os.close(fd)
    return identities


def _require_published(path: Path, identity: os.stat_result) -> None:
    if not os.path.samestat(path.lstat(), identity):
        raise ValueError("Account publication root changed during import")


@contextmanager
def _publication_root(
    path: Path, identity: os.stat_result, directories: _ImportDirectories, *, publishing: bool = False,
) -> Iterator[int]:
    directory = stat.S_ISDIR(identity.st_mode)
    flags = OPEN_DIRECTORY if publishing and directory else os.O_PATH | os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        if mount_id(fd) != directories.mount or not os.path.samestat(os.fstat(fd), identity):
            raise ValueError("Account publication root changed during import")
        if publishing:
            # Removing a staging hard link leaves the published inode alive.
            # Watch the inode itself (including symlinks opened O_NOFOLLOW)
            # so losing the last link cannot pass final verification by reuse.
            directories.remember(fd)
        directories.require_intact()
        yield fd
    finally:
        os.close(fd)


def _verify_publication(home: Path, directories: _ImportDirectories, published: dict[str, os.stat_result]) -> None:
    directories.verify()
    for name, identity in published.items():
        with directories.parent((home / name).parent) as parent:
            path = Path(f"/proc/self/fd/{parent}") / Path(name).name
            with _publication_root(path, identity, directories):
                pass
    directories.verify()


def _entry_exists(path: Path) -> bool:
    """Include dangling links and propagate failures to inspect the directory."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _empty_targets(location: Path | _ImportStaging, roots: list[str]) -> None:
    if isinstance(location, _ImportStaging):
        home = location.path
    else:
        home = location
        if home.is_symlink():
            raise ValueError(f"Target path traverses a symlink: {home}")
    for name in roots:
        path = home / _safe_relative(name)
        for parent in path.parents:
            if parent == home:
                break
            if parent.is_symlink():
                raise ValueError(f"Target path traverses a symlink: {parent}")
        if _entry_exists(path):
            raise ValueError(f"Migration target is not empty: {path}")


def _require_no_database_sidecars(path: Path) -> None:
    for suffix in _SQLITE_SIDECARS:
        sidecar = path.with_name(path.name + suffix)
        if _entry_exists(sidecar):
            raise ValueError(f"Account import cannot include a SQLite sidecar: {sidecar}")


def _minimal_roots(paths: list[Path]) -> list[Path]:
    result: list[Path] = []
    for path in sorted(set(paths), key=lambda p: (len(p.parts), str(p))):
        if not any(path == other or path.is_relative_to(other) for other in result):
            result.append(path)
    return result


def _copy_tree(
    source: Path, destination: Path, home: Path, include: Callable[[Path, os.stat_result], bool],
    original_modes: dict[str, int],
) -> dict[str, str]:
    links: dict[str, str] = {}

    def copy(path: Path) -> None:
        if path.name == _INSTALLATION_MARKER_NAME:
            return
        metadata = path.lstat()
        if not include(path, metadata):
            return
        relative = _relative(path, home)
        target = destination / relative
        if stat.S_ISLNK(metadata.st_mode):
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            links[relative] = _relative(path.resolve(strict=True), home)
        elif stat.S_ISDIR(metadata.st_mode):
            # The copy belongs to the exporting user even when the source
            # was traversable only through its group or other permissions.
            original_modes[relative] = stat.S_IMODE(metadata.st_mode) & 0o777
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            for child in sorted(path.iterdir()):
                copy(child)
        elif stat.S_ISREG(metadata.st_mode):
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copy2(path, target)
            mode = stat.S_IMODE(metadata.st_mode) & 0o777
            if not mode & stat.S_IRUSR:
                # The private copy may change owner. Keep it readable for hashing
                # and compression, but archive only the original permissions.
                original_modes[relative] = mode
            target.chmod(mode | stat.S_IRUSR)
        else:
            raise ValueError(f"Unsupported live or special file in selected data: {path}")

    copy(source)
    return links


def _verify_agent_deletion_paths(account: Path, agent_ids: list[str], entries: dict, roots: list[str]) -> None:
    """A transferred cleanup responsibility addresses only an ordinary private tree."""
    if entries.get(account.as_posix(), {}).get("kind") != "directory" or not any(
        account.is_relative_to(Path(root)) for root in roots
    ):
        raise ValueError("Unfinished Agent deletion requires the account's directory as a published resource")
    agents = account / "agents"
    for path in (agents, *(agents / identifier for identifier in agent_ids)):
        entry = entries.get(path.as_posix())
        if entry is not None and entry["kind"] != "directory":
            raise ValueError(f"Unfinished Agent deletion addresses a non-directory: {path}")
    for identifier in agent_ids:
        slot = agents / retirement_name(identifier)
        details = entries.get(slot.as_posix())
        if details is not None:
            if details["kind"] != "directory" or details["mode"] != 0o700:
                raise ValueError(f"Unfinished Agent deletion has an invalid retirement directory: {slot}")


def _application_address(value: str, home: Path) -> Path:
    try:
        address = Path(value).relative_to(home)
    except ValueError as error:
        raise ValueError(f"Application address is outside the selected home: {value}") from error
    if not address.parts or "\\" in value or "\0" in value:
        raise ValueError(f"Invalid application address: {value}")
    return address


def _allows_removed_code(application: dict) -> bool:
    deletion = json.loads(application["deletion"]) if application.get("deletion") else None
    return bool(deletion and deletion["phase"] == "files" and not deletion["keep_files"])


@dataclass(frozen=True)
class _ApplicationFiles:
    roots: list[Path]
    directories: set[Path]
    excluded: set[Path]
    targets: dict[str, dict[str, str | None]]


def _direct_access_links(stored: Path) -> set[Path]:
    """Record symlinks directly encountered while resolving stored's physical path.

    _copy_tree flattens each exported symlink to its resolved target, so
    collection includes only these direct entries. Ownership and runtime
    exclusions are checked against the complete source chain separately.
    """
    links: set[Path] = set()
    current = Path("/") if stored.is_absolute() else Path.cwd()
    for part in stored.parts:
        if part in ("", ".") or (part == "/" and current == Path("/")):
            continue
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        try:
            mode = candidate.lstat().st_mode
        except FileNotFoundError:
            break
        if stat.S_ISLNK(mode):
            links.add(candidate.parent.resolve() / candidate.name)
            try:
                current = candidate.resolve(strict=True)
            except FileNotFoundError:
                break
        else:
            current = candidate
    return links


def _require_account_scope(path: Path, account: Path, *, tree: bool, resource: str) -> None:
    """A shared ancestor may be traversed, but cannot be claimed as a whole tree."""
    users = account.parent
    if (tree and users.is_relative_to(path)) or (
        path != users and path.is_relative_to(users) and not path.is_relative_to(account)
    ):
        raise ValueError(f"{resource} is outside the selected account: {path}")


def _verify_application_scope(
    account: Path, *, required_trees: Collection[tuple[str, Path]], required_links: Collection[tuple[str, Path]],
    required_directories: Collection[tuple[str, Path]], runtimes: Collection[tuple[str, Path]],
) -> None:
    """Apply the same exclusions to physical source paths and archive-relative paths."""
    for app_id, path in required_trees:
        _require_account_scope(path, account, tree=True, resource=f"Application {app_id}")
    for app_id, path in (*required_links, *required_directories):
        _require_account_scope(path, account, tree=False, resource=f"Application {app_id} access path")
    for app_id, runtime in runtimes:
        for owner_id, required in required_trees:
            if runtime.is_relative_to(required) or required.is_relative_to(runtime):
                raise ValueError(f"Application {app_id} runtime exclusion {runtime} overlaps "
                                 f"application {owner_id} required resource {required}")
        for owner_id, link in required_links:
            if link.is_relative_to(runtime):
                raise ValueError(f"Application {app_id} runtime exclusion {runtime} contains "
                                 f"application {owner_id} required link {link}")
        for owner_id, directory in required_directories:
            if directory.is_relative_to(runtime):
                raise ValueError(f"Application {app_id} runtime exclusion {runtime} contains "
                                 f"application {owner_id} traversal directory {directory}")


def _directories_before_parent_steps(address: Path) -> set[Path]:
    return {
        Path(*address.parts[:index]).resolve(strict=True)
        for index, part in enumerate(address.parts) if part == ".."
    }


def _application_resources(applications: list[dict], home: Path, account: Path) -> _ApplicationFiles:
    from .application_resources import application_access_links, application_resources

    required_trees: list[tuple[str, Path]] = []
    exported_links: set[Path] = set()
    access_links: set[tuple[str, Path]] = set()
    alias_directories: set[tuple[str, Path]] = set()
    required_directories: set[tuple[str, Path]] = set()
    runtimes: list[tuple[str, Path]] = []
    excluded: set[Path] = set()
    app_targets: dict[str, dict[str, str | None]] = {}
    for application in applications:
        app_id = application["id"]
        app_dir = application["app_dir"]
        _application_address(app_dir, home)
        resources = application_resources(app_dir)
        targets: dict[str, str | None] = {"code": None, "data": None}
        app_targets[app_id] = targets
        removed_code_allowed = _allows_removed_code(application)
        for resource in resources:
            if resource.role == "runtime":
                # Exclude the runtime's own chain, not shared ancestor links.
                addresses = {resource.stored, resource.entry, resource.content,
                             *(link for link in resource.links if link.resolve() == resource.content)}
                runtimes.extend((app_id, path) for path in addresses)
                continue
            if resource.role == "code" and (
                (resource.present and not resource.stored.is_dir()) or (not resource.present and not removed_code_allowed)
            ):
                raise ValueError(f"Application code is missing: {resource.content}")
            if resource.present:
                targets[resource.role] = _relative(resource.content, home)
                required_trees.append((app_id, resource.content))
                address, access = resource.stored, resource.links
            else:
                if removed_code_allowed:
                    # A failed final unlink can leave links to removed content.
                    excluded.update(link for link in resource.links if link.resolve() == resource.content)
                # Keep access through the deepest reachable directory even if
                # no resource remains at the end of the address.
                address = next(parent for parent in resource.stored.parents if parent.is_dir())
                access = application_access_links(address)
            # Flattening hides intermediate aliases and any '..' inside their
            # targets. Verify them without adding them to the published roots.
            for link in access:
                access_links.add((app_id, link))
                for directory in _directories_before_parent_steps(link.parent / link.readlink()):
                    alias_directories.add((app_id, directory))
            links = _direct_access_links(address)
            exported_links.update(links)
            # A link target or a directory traversed before '..' can be
            # required without contributing a subtree to the archive.
            required_directories.update((app_id, link.resolve(strict=True)) for link in links if link.is_dir())
            for directory in _directories_before_parent_steps(address):
                _relative(directory, home)
                required_directories.add((app_id, directory))
    _verify_application_scope(
        account, required_trees=required_trees, required_links=access_links,
        required_directories=required_directories | alias_directories, runtimes=runtimes,
    )
    excluded.update(runtime for _, runtime in runtimes)
    return _ApplicationFiles(
        roots=[*(path for _app_id, path in required_trees), *sorted(exported_links)],
        directories={path for _app_id, path in required_directories},
        excluded=excluded,
        targets=app_targets,
    )


def _copy_source(config: Settings, user_id: str, staging: Path, home: Path, references: ExitStack) -> dict:
    from .crypto import decrypt

    paths = {name: Path(getattr(config, name)).expanduser().resolve() for name in PATH_SETTINGS}
    metrics = _sqlite_files(installed_metrics_path(config))
    for path in paths.values():
        _relative(path, home)
    environment_files = {environment_path(config).resolve()}
    for dotenv in config.dotenv_sources:
        environment_files.update((dotenv.path.resolve(), dotenv.resolved_path))
    environment_identities = {identity for dotenv in config.dotenv_sources if (identity := dotenv.identity) is not None}
    for path in environment_files:
        reference, identity = _pin_dotenv(path, references)
        if reference is not None and identity is not None:
            environment_identities.add(identity)

    for name in ("db_path", "master_key_file"):
        path = paths[name]
        if path in environment_files or _file_identity(path) in environment_identities:
            raise ValueError(f"Account export requires {name} to be separate from installation configuration")

    source_key = config.master_key or paths["master_key_file"].read_text().strip()
    if not source_key:
        raise ValueError("The installation master key is missing or empty")
    db_relative = _relative(paths["db_path"], home)
    key_relative = _relative(paths["master_key_file"], home)
    account = paths["users_root"] / user_id
    _relative(account, home)
    with _reader(paths["db_path"]) as source:
        user = source.execute("SELECT dek_wrapped FROM users WHERE id=?", (user_id,)).fetchone()
        if user is None or not user[0]:
            raise ValueError("The selected account or its data key is missing")
        decrypt(user[0], source_key)
        active = source.execute("""SELECT 1 FROM client_submissions c JOIN sessions s ON s.id=c.session_id
            WHERE s.user_id=? AND c.execution_state='running'
            UNION ALL SELECT 1 FROM bg_tasks b JOIN sessions s ON s.id=b.session_id
            WHERE s.user_id=? AND b.status IN ('running','pending') LIMIT 1""", (user_id, user_id)).fetchone()
        if active:
            raise ValueError("Selected account has unfinished writes; settle them on the source before exporting")
        runtime = installation_writer_runtime(str(paths["db_path"]))
        assert runtime is not None
        require_retired_application_writers(source, user_id, runtime)
        applications = snapshot_account(source, staging / db_relative, user_id, key=source_key)
        pending_agents = [row[0] for row in source.execute(
            "SELECT id FROM agents WHERE user_id=? AND deletion_pending=1", (user_id,),
        )]
    roots = [account]
    if pending_agents:
        try:
            verify_pending_agent_paths(paths["users_root"], user_id, pending_agents)
        except NotADirectoryError as error:
            raise ValueError("Unfinished Agent deletion addresses a non-directory") from error
    native_home = antigravity_home_paths(home)
    excluded = {runtime, *environment_files, account / "codex", *(Path(os.environ.get(variable) or Path.home() / default).expanduser().resolve()
                 for variable, default in _PROVIDER_HOMES.values()),
                *(Path(str(paths["db_path"]) + suffix) for suffix in ("", *_SQLITE_SIDECARS)), paths["master_key_file"]}
    for app in applications:
        if app["status"] == "building" and app.get("deletion") is None:
            raise ValueError("Application build must settle on the source before exporting")
    app_files = _application_resources(applications, home, account)
    roots.extend(app_files.roots)
    excluded.update(app_files.excluded)
    wiki = None
    state = account / "wiki"
    for directory in (state, paths["wiki_dir"]):
        excluded.update(directory / name for name in _WIKI_LOCK_FILES)
    if _entry_exists(state / "config.json"):
        from .wiki.portability import inspect_wiki

        wiki = inspect_wiki(state, metrics=metrics, application_data={
            app_id: home / data for app_id, targets in app_files.targets.items() if (data := targets.get("data"))
        })
        vault = Path(wiki["root"])
        _require_account_scope(vault, account, tree=True, resource="Declared Wiki vault")
        roots.append(vault)
        excluded.update(state / name for name in _WIKI_EXCLUDED_FILES)
    else:
        for name in _WIKI_LEDGER_FILES:
            candidate = state / name
            if _entry_exists(candidate):
                raise ValueError(
                    f"Unregistered Wiki ledger or SQLite sidecar exists at {candidate}; "
                    "verify or complete Wiki registration before exporting"
                )
    fork_root = account_fork_root(account)
    managed_forks = managed_fork_entries(fork_root)
    business_roots = roots[1:]  # The account traversal root is not a business registration.
    retained_fork_parents = {
        parent for path in (*business_roots, *app_files.directories)
        if path.is_relative_to(fork_root)
        for parent in (path, *path.parents)
        if parent.is_relative_to(fork_root)
    }

    def include(path: Path, info: os.stat_result) -> bool:
        if path in excluded or (info.st_dev, info.st_ino) in environment_identities or native_home.contains(path):
            return False
        if stat.S_ISLNK(info.st_mode):
            destination = path.resolve()
            if destination in metrics:
                raise ValueError("Account link targets instance metrics")
            if (destination in environment_files or _file_identity(destination) in environment_identities
                    or native_home.file_conflicts_at(path) or native_home.contains(destination)):
                return False
        if path == fork_root or not path.is_relative_to(fork_root):
            return True
        if path.relative_to(fork_root).parts[0] not in managed_forks:
            return True
        return path in retained_fork_parents or any(path.is_relative_to(tree) for tree in business_roots)

    # A selected root may start below an excluded directory. In particular,
    # a runtime link and its resolved target are both absent from the archive.
    for required in roots:
        if any(file.is_relative_to(required) for file in metrics):
            raise ValueError("Export root overlaps instance metrics")
        if any(required.is_relative_to(directory) for directory in excluded):
            raise ValueError(f"Required export resource is excluded: {required}")
    links = {}
    original_modes: dict[str, int] = {}
    for root in _minimal_roots(roots):
        if not root.is_dir():
            raise ValueError(f"Selected resource is not a directory: {root}")
        links.update(_copy_tree(root, staging, home, include, original_modes))
    if wiki:
        from .wiki.portability import transfer_creation_identities

        target_db = staging / _relative(state / "index.sqlite3", home)
        with _reader(state / "index.sqlite3") as source, closing(sqlite3.connect(target_db)) as copied_db:
            source.backup(copied_db)
            copied_db.row_factory = sqlite3.Row
            with copied_db:
                transfer_creation_identities(copied_db, Path(wiki["root"]), exporting=True)
    key = staging / key_relative
    key.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    key.write_text(source_key)
    if key.stat().st_size > _METADATA_LIMIT:
        raise ValueError("Account migration key file is too large")
    key.chmod(0o600)
    for directory in sorted(app_files.directories, key=lambda path: (-len(path.parts), path)):
        if _INSTALLATION_MARKER_NAME in directory.parts or any(
            directory.is_relative_to(path) for path in excluded | native_home.roots
        ):
            raise ValueError(f"Application traversal directory is excluded: {directory}")
        staged_directory = staging / _relative(directory, home)
        if not staged_directory.is_dir():
            staged_directory.mkdir(parents=True, mode=0o700)
            roots.append(directory)
    entries = {}
    paths_to_archive = (folder / name for folder, children, files in _walk_staging(staging)
                        for name in (*children, *files))
    for path in sorted(paths_to_archive):
        relative = path.relative_to(staging).as_posix()
        metadata = path.stat()
        mode = original_modes.get(relative, stat.S_IMODE(metadata.st_mode))
        entries[relative] = {"kind": "directory" if path.is_dir() else "file", "mode": mode}
        if path.is_file():
            entries[relative].update(size=metadata.st_size, sha256=_digest(path))
    for relative, target in links.items():
        if target not in entries:
            raise ValueError(f"Symlink target is outside the selected data: {relative}")
        entries[relative] = {"kind": "symlink", "target": target}
    _verify_archive_parents(entries)
    values = config.model_dump(mode="json", include=_PORTABLE_SETTINGS)
    values.update({name: str(path) for name, path in paths.items()})
    resource_roots = [*roots, paths["db_path"], paths["master_key_file"]]
    published_roots = _minimal_roots(resource_roots)
    root_names = [_relative(path, home) for path in published_roots]
    if pending_agents:
        _verify_agent_deletion_paths(Path(_relative(account, home)), pending_agents, entries, root_names)
    app_info = _verify_application_archive(applications, app_files.targets, entries, root_names, home)
    _verify_archive_wiki_ownership(
        entries, paths["users_root"].relative_to(home), user_id, state.relative_to(home),
        paths["wiki_dir"].relative_to(home), has_wiki=wiki is not None,
    )
    manifest = {"format": FORMAT, "software": software_version(), "source_home": str(home), "user_id": user_id,
                "config": values, "entries": entries, "roots": root_names, "wiki": wiki, "applications": app_files.targets}
    _verify_archive_ownership(manifest, app_info, staging)
    return manifest


def _preflight_source(owner: InstallationOwner, user_id: str, home: Path, archive: Path) -> None:
    """Reject static errors before entering the caller's pause context."""
    owner.require_completed_publication()
    config = owner.config
    paths = {name: Path(getattr(config, name)).expanduser().resolve() for name in PATH_SETTINGS}
    metrics = _sqlite_files(installed_metrics_path(config))
    native_home = antigravity_home_paths(home)
    for destination in (owner.lock_path, archive):
        if destination in metrics:
            raise ValueError("Account export destination conflicts with metrics")
        if destination is not None and native_home.file_conflicts(destination):
            raise ValueError("Account export files overlap the host Antigravity home")
    for name, path in paths.items():
        _relative(path, home)
        conflicts = native_home.file_conflicts_at if name in _FILES else native_home.contains
        if conflicts(path):
            raise ValueError("Octopus migration settings overlap the host Antigravity home")
    key = config.master_key or paths["master_key_file"].read_text().strip()
    with _reader(paths["db_path"]) as source:
        rows = read_account(source, user_id, key=key)
    account = paths["users_root"] / user_id
    roots = [account]
    for value in json.loads(rows["users"][0]["extra_roots"] or "[]"):
        _relative(Path(value), home)
    state = account / "wiki"
    app_files = _application_resources(rows["applications"], home, account)
    roots.extend(app_files.roots)
    for directory in app_files.directories:
        _relative(directory, home)
    if _entry_exists(state / "config.json"):
        from .wiki.protocols import read_registration

        roots.append(Path(read_registration(state)["root"]))
    for root in roots:
        _relative(root, home)
        if native_home.contains(root):
            raise ValueError("An exported resource overlaps the host Antigravity home")
        if archive.is_relative_to(root):
            raise ValueError("Archive destination cannot be inside an exported resource")


def export_account(config: Settings, user_id: str, archive: Path, *, home: Path | None = None,
                   pause: AbstractContextManager | None = None) -> dict:
    """Export current selected account data; compression follows source resumption."""
    home = (home or Path.home()).resolve()
    archive = Path(archive).absolute()
    if _entry_exists(archive):
        raise ValueError("Archive destination already exists")
    archive = archive.parent.resolve() / archive.name
    owner = InstallationOwner(config)
    _preflight_source(owner, user_id, home, archive)
    with tempfile.TemporaryDirectory(prefix="octopus-export-") as directory, ExitStack() as references:
        staging = Path(directory)
        with pause if pause is not None else nullcontext():
            owner.acquire_offline()
            try:
                manifest = _copy_source(config, user_id, staging, home, references)
                if any(archive.is_relative_to(home / root) for root in manifest["roots"]):
                    raise ValueError("Archive destination cannot be inside an exported resource")
            finally:
                owner.close()
        created = False
        try:
            descriptor = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            with os.fdopen(descriptor, "wb") as output:
                with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as package:
                    if 1 + sum(e["kind"] == "file" for e in manifest["entries"].values()) > _MEMBER_COUNT:
                        raise ValueError("Account archive directory has too many files")
                    encoded = json.dumps(manifest, ensure_ascii=False).encode()
                    if len(encoded) > _MANIFEST_LIMIT:
                        raise ValueError("Account migration manifest is too large")
                    package.writestr("manifest.json", encoded)
                    for name, entry in manifest["entries"].items():
                        if entry["kind"] == "file":
                            package.write(staging / name, "files/" + name)
                output.flush()
                os.fsync(output.fileno())
            _sync_directory(archive.parent)
        except BaseException:
            if created:
                archive.unlink()
            raise
    return {"archive": str(archive), "user_id": user_id, "entries": len(manifest["entries"])}


def _existing_application_directory(address: Path, roots: tuple[Path, ...]) -> bool:
    found = False
    for root in roots:
        path = root / address
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise ValueError(f"Undeclared application path already exists: {path}")
        found = True
    return found


@dataclass(frozen=True)
class _ResolvedAddress:
    target: Path
    present: bool
    links: frozenset[Path]
    traversal_dirs: frozenset[Path]


@dataclass(frozen=True)
class _ApplicationArchiveInfo:
    addresses: dict[str, Path]
    absent_paths: dict[Path, Path]  # stored address -> physical target after declared links
    trees: list[tuple[str, Path]]
    links: list[tuple[str, Path]]
    traversal_dirs: list[tuple[str, Path]]
    runtimes: list[tuple[str, Path]]


def _trace_application_address(address: Path, entries: dict, *,
                               existing_roots: tuple[Path, ...] = ()) -> _ResolvedAddress:
    """Walk declared links in filesystem order, recording traversed links and directories."""
    current = Path()
    present = True
    directory = True
    links: set[Path] = set()
    traversal_dirs: set[Path] = set()
    for part in address.parts:
        if not directory:
            raise ValueError(f"Application address traverses a non-directory: {address}")
        if part == "..":
            if not current.parts:
                raise ValueError(f"Application address steps outside the selected home: {address}")
            if present and current.as_posix() in entries:
                # Even an empty directory must permit the following '..'.
                _require_traversable(entries, current)
                traversal_dirs.add(current)
            current = current.parent
            if present and current.parts and current.as_posix() in entries:
                traversal_dirs.add(current)
            continue
        current /= part
        entry = entries.get(current.as_posix())
        if entry is None:
            present = present and _existing_application_directory(current, existing_roots)
            continue
        # After a missing component, '..' can still lead to a declared
        # link. Follow it to reserve the eventual target, without claiming
        # the absent resource or granting access through an unused link.
        if entry["kind"] == "symlink":
            if present:
                links.add(current)
            current = Path(entry["target"])
            entry = entries[current.as_posix()]
            if present and entry["kind"] == "directory":
                traversal_dirs.add(current)
        directory = entry["kind"] == "directory"
    return _ResolvedAddress(current, present, frozenset(links), frozenset(traversal_dirs))


def _resolve_application_address(address: Path, entries: dict, *,
                                 existing_roots: tuple[Path, ...] = ()) -> tuple[Path, bool]:
    """Walk declared links in filesystem order, optionally observing ordinary directories."""
    traced = _trace_application_address(address, entries, existing_roots=existing_roots)
    return traced.target, traced.present


def _verify_application_archive(applications: list[dict], targets: object, entries: dict,
                                roots: list[str], source_home: Path) -> _ApplicationArchiveInfo:
    from .application_resources import application_addresses

    if not isinstance(targets, dict) or targets.keys() != {app["id"] for app in applications}:
        raise ValueError("Archive application declarations do not match the account")
    published = tuple(Path(root) for root in roots)
    addresses: dict[str, Path] = {}
    absent_paths: dict[Path, Path] = {}
    trees: list[tuple[str, Path]] = []
    links: list[tuple[str, Path]] = []
    traversal_dirs: list[tuple[str, Path]] = []
    runtimes: list[tuple[str, Path]] = []
    for app in applications:
        app_id, stored = app["id"], app["app_dir"]
        declaration = targets[app_id]
        if not isinstance(declaration, dict) or declaration.keys() != {"code", "data"}:
            raise ValueError(f"Archive is missing resource declarations for application {app_id}")
        if declaration["code"] is None and not _allows_removed_code(app):
            raise ValueError(f"Archive is missing required code for application {app_id}")
        relative = _application_address(stored, source_home)
        addresses[app_id] = relative
        # Derive siblings from the same spelling that will be written to SQLite.
        for role, value in application_addresses(relative.as_posix()):
            address = Path(value)
            traced = _trace_application_address(address, entries)
            content, present = traced.target, traced.present
            if role == "runtime":
                runtimes.append((app_id, content))
                if address.parent.parts:
                    parent_traced = _trace_application_address(address.parent, entries)
                    if parent_traced.present:
                        runtimes.append((app_id, parent_traced.target / address.name))
                elif ".." not in address.parts:
                    runtimes.append((app_id, address))
                continue
            links.extend((app_id, link) for link in traced.links)
            traversal_dirs.extend((app_id, directory) for directory in traced.traversal_dirs)
            expected = declaration.get(role)
            if expected is None:
                if present:
                    raise ValueError(f"Archive contains undeclared {role} for application {app_id}")
                absent_paths[address] = content
            elif (not present or expected != content.as_posix()
                  or not any(content.is_relative_to(root) for root in published)
                  or (role == "code" and entries[content.as_posix()]["kind"] != "directory")):
                raise ValueError(f"Archive is missing declared {role} or its access path for application {app_id}")
            else:
                trees.append((app_id, content))
    return _ApplicationArchiveInfo(addresses, absent_paths, trees, links, traversal_dirs, runtimes)


def _resolve_archive_path(path: Path, entries: dict) -> Path | None:
    """Resolve an archive-relative path through declared symlinks, returning None if absent."""
    current = Path()
    for part in path.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not current.parts:
                return None
            current = current.parent
            continue
        current /= part
        entry = entries.get(current.as_posix())
        if entry is None:
            return None
        if entry["kind"] == "symlink":
            current = Path(entry["target"])
    return current


def _archive_entry_exists(path: Path, entries: dict) -> bool:
    if path.as_posix() in entries:
        return True
    resolved = _resolve_archive_path(path, entries)
    return resolved is not None and resolved.as_posix() in entries


def _verify_archive_wiki_ownership(
    entries: dict,
    users_root_rel: Path,
    user_id: str,
    account_wiki_rel: Path,
    default_wiki_rel: Path,
    *,
    has_wiki: bool,
) -> None:
    state_dirs: list[Path] = list(dict.fromkeys((account_wiki_rel, default_wiki_rel)))
    other_users: set[str] = set()
    for name in entries:
        path = Path(name)
        if path.is_relative_to(users_root_rel) and path != users_root_rel:
            other = path.relative_to(users_root_rel).parts[0]
            if other != user_id:
                other_users.add(other)
    for other in sorted(other_users):
        candidate = users_root_rel / other / "wiki"
        if candidate not in state_dirs:
            state_dirs.append(candidate)

    for state_dir in state_dirs:
        for sidecar in _WIKI_SIDECARS:
            if _archive_entry_exists(state_dir / sidecar, entries):
                raise ValueError("Account archive contains a Wiki SQLite sidecar")
        for lock_name in _WIKI_LOCK_FILES:
            if _archive_entry_exists(state_dir / lock_name, entries):
                raise ValueError("Account archive contains excluded Wiki lock files")
        if not (has_wiki and state_dir == account_wiki_rel):
            for name in ("config.json", "index.sqlite3"):
                if _archive_entry_exists(state_dir / name, entries):
                    raise ValueError("Archive contains undeclared Wiki files")


def _verify_archive_ownership(
    manifest: dict,
    app_info: _ApplicationArchiveInfo,
    staging: Path,
) -> Path | None:
    """Check the same source-relative inventory before export and before import."""
    source_home = Path(manifest["source_home"])
    config = manifest["config"]
    entries = manifest["entries"]
    account_rel = Path(_relative(Path(config["users_root"]) / manifest["user_id"], source_home))
    db_rel = Path(_relative(Path(config["db_path"]), source_home))
    metrics_rel = Path(_relative(Path(config["metrics_db_path"]), source_home))
    key_rel = Path(_relative(Path(config["master_key_file"]), source_home))
    account_wiki_rel = account_rel / "wiki"
    wiki_decl = manifest.get("wiki")
    wiki_vault_rel: Path | None = None
    if wiki_decl is not None:
        root_value = wiki_decl.get("root")
        if not isinstance(root_value, str):
            raise ValueError("Malformed account migration Wiki declaration")
        wiki_vault_rel = Path(_relative(Path(root_value), source_home))
        if entries.get(account_wiki_rel.as_posix(), {}).get("kind") != "directory":
            raise ValueError("Archive is missing the declared Wiki state directory")
        config_entry_name = (account_wiki_rel / "config.json").as_posix()
        ledger_entry_name = (account_wiki_rel / "index.sqlite3").as_posix()
        if (entries.get(config_entry_name, {}).get("kind") != "file"
                or entries.get(ledger_entry_name, {}).get("kind") != "file"):
            raise ValueError("Archive is missing the declared Wiki registration or ledger")
        if entries[config_entry_name]["size"] > _METADATA_LIMIT:
            raise ValueError("Account migration Wiki registration is too large")
        stored_registration = json.loads((staging / config_entry_name).read_bytes())
        if stored_registration != wiki_decl:
            raise ValueError("Wiki registration differs from the archive's declared binding")
        if entries.get(wiki_vault_rel.as_posix(), {}).get("kind") != "directory":
            raise ValueError("Archive is missing the declared Wiki vault directory")
        marker = entries.get((wiki_vault_rel / ".octopus-vault").as_posix())
        if marker and (marker["kind"] != "file" or marker["size"] > _METADATA_LIMIT):
            raise ValueError("Invalid account migration Wiki vault marker")
        _require_account_scope(wiki_vault_rel, account_rel, tree=True, resource="Declared Wiki vault")

    _verify_application_scope(
        account_rel, required_trees=app_info.trees, required_links=app_info.links,
        required_directories=app_info.traversal_dirs, runtimes=app_info.runtimes,
    )

    allowed_trees = {
        account_rel,
        *(path for _app_id, path in app_info.trees),
        *((wiki_vault_rel,) if wiki_vault_rel is not None else ()),
    }
    business_roots = allowed_trees.union(app_info.absent_paths.values(), (path for _, path in app_info.runtimes))
    writer_runtime = Path(str(db_rel) + ".runtime")
    if any(_overlaps(writer_runtime, tree) for tree in business_roots):
        raise ValueError("Archive business data overlaps installation writer runtime")
    if any(_overlaps(file, tree) for file in _sqlite_files(metrics_rel) for tree in business_roots):
        raise ValueError("Archive business data overlaps instance metrics")
    allowed_files = {db_rel, key_rel}
    allowed_links = {path for _app_id, path in app_info.links}
    app_only_traversal_dirs = {path for _app_id, path in app_info.traversal_dirs}
    core_required = (account_rel, db_rel, key_rel, *((wiki_vault_rel,) if wiki_vault_rel is not None else ()))
    allowed_traversal_dirs = app_only_traversal_dirs | {
        parent
        for item in (allowed_trees | allowed_files | allowed_links | app_only_traversal_dirs)
        for parent in item.parents
        if parent != Path(".")
    }

    for app_id, runtime in app_info.runtimes:
        for core in core_required:
            if core.is_relative_to(runtime):
                raise ValueError(
                    f"Application {app_id} runtime exclusion {runtime} overlaps required resource {core}"
                )

    excluded_prefixes = {
        writer_runtime,
        *_sqlite_files(metrics_rel),
        account_rel / "codex",
        *(Path(db_rel.as_posix() + suffix) for suffix in (*_SQLITE_SIDECARS, ".service.env", ".import.env", ".importing", ".owner")),
        *(runtime for _app_id, runtime in app_info.runtimes),
    }
    for required in allowed_trees | allowed_files | allowed_links | app_only_traversal_dirs:
        if _INSTALLATION_MARKER_NAME in required.parts or any(
            required.is_relative_to(excluded) for excluded in excluded_prefixes
        ):
            raise ValueError(f"Required archive resource conflicts with an exclusion: {required.as_posix()}")

    for name, entry in entries.items():
        path = Path(name)
        if _INSTALLATION_MARKER_NAME in path.parts or any(
            path == excluded or path.is_relative_to(excluded) for excluded in excluded_prefixes
        ):
            raise ValueError(f"Archive contains an excluded path: {name}")
        if entry["kind"] == "symlink":
            target = Path(entry["target"])
            if _INSTALLATION_MARKER_NAME in target.parts or any(
                target == excluded or target.is_relative_to(excluded) for excluded in excluded_prefixes
            ):
                raise ValueError(f"Archive symlink targets an excluded path: {name}")

    root_paths = [Path(str(_safe_relative(root))) for root in manifest["roots"]]
    if len(set(root_paths)) != len(root_paths):
        raise ValueError("Archive contains duplicate publication roots")
    if entries.get(account_rel.as_posix(), {}).get("kind") != "directory":
        raise ValueError("Archive is missing the selected account directory")
    for core in core_required:
        if not any(core == root or core.is_relative_to(root) for root in root_paths):
            raise ValueError(f"Archive publication roots omit required resource: {core.as_posix()}")

    leaf_app_traversal_dirs = {
        directory for directory in app_only_traversal_dirs
        if directory not in allowed_trees
        and not any(Path(name) != directory and Path(name).is_relative_to(directory) for name in entries)
    }
    for root in root_paths:
        kind = entries.get(root.as_posix(), {}).get("kind")
        if ((root in allowed_trees and kind == "directory")
                or (root in allowed_files and kind == "file")
                or (root in allowed_links and kind == "symlink")
                or (root in leaf_app_traversal_dirs and kind == "directory")):
            continue
        raise ValueError(f"Archive publication root is outside allowed account resources: {root.as_posix()}")

    for name, entry in entries.items():
        path = Path(name)
        kind = entry["kind"]
        if any(path == tree or path.is_relative_to(tree) for tree in allowed_trees):
            continue
        if (path in allowed_files and kind == "file") or (path in allowed_links and kind == "symlink") or (
            path in allowed_traversal_dirs and kind == "directory"
        ):
            continue
        raise ValueError(f"Archive entry is outside allowed account resources: {name}")

    return wiki_vault_rel


def _verify_staged_wiki_ownership(
    staging: Path,
    users_root_rel: Path,
    user_id: str,
    account_wiki_rel: Path,
    default_wiki_rel: Path,
    *,
    has_wiki: bool,
    expected_rebound_root: Path | None = None,
    expected_registration: dict | None = None,
) -> None:
    state_dirs: list[Path] = list(dict.fromkeys((account_wiki_rel, default_wiki_rel)))
    staged_users = staging / users_root_rel
    if staged_users.is_dir() and not staged_users.is_symlink():
        for child in sorted(staged_users.iterdir()):
            if child.name != user_id:
                candidate = users_root_rel / child.name / "wiki"
                if candidate not in state_dirs:
                    state_dirs.append(candidate)

    for state_dir in state_dirs:
        staged_state = staging / state_dir
        _require_no_database_sidecars(staged_state / "index.sqlite3")
        for lock_name in _WIKI_LOCK_FILES:
            lock_path = staged_state / lock_name
            if _entry_exists(lock_path):
                raise ValueError(f"Account import cannot include excluded Wiki lock file: {lock_path}")
        if not (has_wiki and state_dir == account_wiki_rel):
            for name in ("config.json", "index.sqlite3"):
                marker = staged_state / name
                if _entry_exists(marker):
                    raise ValueError("Archive contains undeclared Wiki files")

    if has_wiki:
        staged_state = staging / account_wiki_rel
        if not staged_state.is_dir() or staged_state.is_symlink():
            raise ValueError("Staged Wiki state directory is missing or invalid")
        for name in ("config.json", "index.sqlite3"):
            item = staged_state / name
            if not item.is_file() or item.is_symlink():
                raise ValueError("Staged Wiki registration or ledger is missing or invalid")
        if expected_rebound_root is not None:
            rebound = json.loads((staged_state / "config.json").read_text(encoding="utf-8"))
            if rebound.get("root") != str(expected_rebound_root):
                raise ValueError("Rebound Wiki registration points outside its declared vault")
            generation = rebound.get("registration_generation")
            if not isinstance(generation, str) or not generation:
                raise ValueError("Rebound Wiki registration has an invalid generation")
            if expected_registration is not None:
                preserved_keys = {"root", "registration_generation"}
                if ({k: v for k, v in rebound.items() if k not in preserved_keys}
                        != {k: v for k, v in expected_registration.items() if k not in preserved_keys}):
                    raise ValueError("Rebound Wiki registration altered preserved binding fields")


class _ArchiveInput(io.BufferedReader):
    """Bound ZipFile's initial directory read before it allocates ZipInfo objects."""

    def read(self, size: int | None = -1, /) -> bytes:
        if size is not None and size > _DIRECTORY_BYTES:
            raise ValueError("Account archive directory is too large")
        data = super().read(_DIRECTORY_BYTES + 1 if size is None or size < 0 else size)
        # Each central header occupies at least 46 bytes. Count signatures
        # conservatively rather than trusting the end record's member count.
        if len(data) > _DIRECTORY_BYTES or (
            len(data) >= 46 * _MEMBER_COUNT and data.count(b"PK\x01\x02") > _MEMBER_COUNT
        ):
            raise ValueError("Account archive directory exceeds its budget")
        return data


def _archive_chunks(package: zipfile.ZipFile, name: str, limit: int) -> Iterator[bytes]:
    info = copy(package.getinfo(name))
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ValueError("Unsupported account archive compression")
    expected = info.file_size
    if expected > limit:
        raise ValueError(f"Account archive member exceeds its budget: {name}")
    # ZipExtFile silently clips decompressed output to the declared size.
    # Probe one byte beyond it on a private copy, including for empty files.
    info.file_size += 1
    remaining = expected
    try:
        with package.open(info) as source:
            while chunk := source.read(min(256 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("Archive file size mismatch")
                yield chunk
            # CPython's ZipExtFile accepts exhausted compressed input even
            # when zlib never saw the final block. CRC alone cannot prove EOF.
            if info.compress_type == zipfile.ZIP_DEFLATED:
                decoder = getattr(source, "_decompressor", None)
                if (decoder is None or not decoder.eof or decoder.unused_data
                        or getattr(source, "_compress_left", None) != 0):
                    raise ValueError("Archive contains an incomplete or trailing DEFLATE stream")
    except (EOFError, zlib.error) as error:
        raise ValueError("Damaged account archive stream") from error
    if remaining:
        raise ValueError("Archive file size mismatch")


def _stage_files(package: zipfile.ZipFile, entries: dict, staging: Path, budget: int) -> dict[Path, os.stat_result]:
    synced: dict[Path, os.stat_result] = {}
    for name, entry in entries.items():
        path = staging / name
        if entry["kind"] == "directory":
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif entry["kind"] == "file":
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            digest = hashlib.sha256()
            with path.open("xb") as target:
                for chunk in _archive_chunks(package, "files/" + name, min(entry["size"], budget)):
                    budget -= len(chunk)
                    digest.update(chunk)
                    target.write(chunk)
                if digest.hexdigest() != entry["sha256"]:
                    raise ValueError("Archive file integrity mismatch")
                os.fchmod(target.fileno(), entry["mode"])
                if not entry["mode"] & stat.S_IRUSR:
                    # A group-readable source may not be reopenable by its new owner.
                    target.flush()
                    os.fsync(target.fileno())
                    synced[path] = os.fstat(target.fileno())
    if budget:
        raise ValueError("Archive total size mismatch")
    return synced


def _read_manifest(package: zipfile.ZipFile) -> dict:
    manifest = json.loads(b"".join(_archive_chunks(package, "manifest.json", _MANIFEST_LIMIT)))
    if manifest["format"] != FORMAT or manifest["software"] != software_version():
        raise ValueError("Archive requires its matching Octopus version")
    config = manifest["config"]
    if not isinstance(config, dict):
        raise ValueError("Malformed account migration configuration")
    if config.keys() - _PORTABLE_SETTINGS:
        raise ValueError("Archive contains configuration outside the account migration allowlist")
    wiki = manifest.get("wiki")
    if wiki is not None and (not isinstance(wiki, dict) or not wiki):
        raise ValueError("Malformed account migration Wiki declaration")
    expected = {"manifest.json"}
    roots = [PurePosixPath(str(_safe_relative(root))) for root in manifest["roots"]]
    if any(root.as_posix() not in manifest["entries"] for root in roots):
        raise ValueError("Archive is missing a declared resource root")
    for name, entry in manifest["entries"].items():
        path = PurePosixPath(str(_safe_relative(name)))
        if not any(path == root or path.is_relative_to(root) or root.is_relative_to(path) for root in roots):
            raise ValueError("Archive entry is outside its declared resources")
        if entry["kind"] == "file":
            expected.add("files/" + name)
            info = package.getinfo("files/" + name)
            if not isinstance(entry["sha256"], str):
                raise ValueError("Invalid archive file digest")
            if type(entry["size"]) is not int or entry["size"] < 0 or info.file_size != entry["size"]:
                raise ValueError("Archive file size mismatch")
        elif entry["kind"] == "symlink":
            target = str(_safe_relative(entry["target"]))
            if target not in manifest["entries"] or manifest["entries"][target]["kind"] == "symlink":
                raise ValueError("Archive contains an undeclared symlink target")
        elif entry["kind"] != "directory":
            raise ValueError("Archive contains an unsupported entry type")
        if entry["kind"] != "symlink" and (type(entry.get("mode")) is not int or not 0 <= entry["mode"] <= 0o777):
            raise ValueError("Archive contains an invalid file mode")
    _verify_archive_parents(manifest["entries"])
    names = package.namelist()
    if len(names) != len(set(names)) or set(names) != expected:
        raise ValueError("Archive inventory is incomplete or contains undeclared entries")
    return manifest


def import_account(archive: Path, *, home: Path | None = None) -> Settings:
    """Restore into empty selected data positions; return its ready-to-use config."""
    requested_home = (home or Path.home()).absolute()
    if requested_home.is_symlink():
        raise ValueError("Target home cannot be a symlink")
    # Keep the original spelling only for detecting a changed route. Staging,
    # configuration, publication and rollback must all use the lock's location.
    home = requested_home.resolve()
    with _ArchiveInput(io.FileIO(archive)) as raw, zipfile.ZipFile(raw) as package, ExitStack() as resources:
        try:
            manifest = _read_manifest(package)
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("Malformed account migration archive") from error
        native_home = antigravity_home_paths(requested_home)
        target_homes = {requested_home, home}
        # Ordinary parent directories preserve the route to an excluded home.
        # A file or link on that route can obstruct or redirect it on publication.
        for name, entry in manifest["entries"].items():
            paths = (target_home / name for target_home in target_homes)
            conflicts = native_home.contains if entry["kind"] == "directory" else native_home.file_conflicts_at
            if any(conflicts(path) for path in paths):
                raise ValueError("Archive overlaps the host Antigravity home")
        source_home = Path(manifest["source_home"])

        def map_path(value: str) -> str:
            return str(home / _safe_relative(_relative(Path(value), source_home)))

        mapped_paths = {name: map_path(manifest["config"][name]) for name in PATH_SETTINGS}
        for name, value in mapped_paths.items():
            path = Path(value)
            conflicts = native_home.file_conflicts_at if name in _FILES else native_home.contains
            if conflicts(path) or conflicts(path.resolve()):
                raise ValueError("Octopus migration settings overlap the host Antigravity home")
        values = manifest["config"] | mapped_paths
        config = _ArchiveSettings.model_validate(values)
        metric_files = {path.relative_to(home) for path in _sqlite_files(instance_metrics_path(config))}
        metrics = [str(path) for path in metric_files]
        db_relative = _relative(Path(config.db_path), home)
        if any(db_relative + suffix in manifest["entries"] for suffix in _SQLITE_SIDECARS):
            raise ValueError("Account archive contains a SQLite sidecar")
        users_root_rel = Path(_relative(Path(config.users_root), home))
        account_wiki_dir = Path(config.users_root) / manifest["user_id"] / "wiki"
        default_wiki_dir = Path(config.wiki_dir)
        account_wiki_rel = Path(_relative(account_wiki_dir, home))
        default_wiki_rel = Path(_relative(default_wiki_dir, home))
        wiki_dirs = tuple(dict.fromkeys((account_wiki_rel.as_posix(), default_wiki_rel.as_posix())))
        wiki_db_relatives = tuple(f"{wiki_rel}/index.sqlite3" for wiki_rel in wiki_dirs)
        _verify_archive_wiki_ownership(
            manifest["entries"], users_root_rel, manifest["user_id"], account_wiki_rel, default_wiki_rel,
            has_wiki=manifest.get("wiki") is not None,
        )
        key_relative = _relative(Path(config.master_key_file), home)
        if (manifest["entries"].get(db_relative, {}).get("kind") != "file"
                or manifest["entries"].get(key_relative, {}).get("kind") != "file"):
            raise ValueError("Archive is missing the primary database or master key file")
        user_id = manifest["user_id"]
        entries = manifest["entries"]
        existing = home
        while not existing.exists():
            existing = existing.parent
        payload = sum(entry["size"] for entry in entries.values() if entry["kind"] == "file")
        # Allow a full journal/WAL for both ledgers, frame overhead, block
        # rounding for small files, and room to rebind paths and write controls.
        ledgers = sum(entries[name]["size"] for name in {db_relative, *wiki_db_relatives}
                      if entries.get(name, {}).get("kind") == "file")
        reserve = ledgers + ledgers // 8 + 4096 * len(entries) + (16 << 20)
        directories = _ImportDirectories(resources, existing)
        for root in manifest["roots"]:
            with directories.parent((home / root).parent, preflight=True):
                pass
        if shutil.disk_usage(directories.staging_parent).free < payload + reserve:
            raise OSError("Not enough disk space to stage the account import")
        # Keep validation on the destination filesystem without creating the
        # requested home or any links until archive ownership is established.
        temporary = _ImportStaging(directories)
        cleanup = resources.enter_context(ExitStack())
        cleanup.callback(temporary.remove)
        staging = temporary.path
        staging_fd = temporary.fd
        synced = _stage_files(package, entries, staging, payload)
        temporary.verify()

        if entries[key_relative]["size"] > _METADATA_LIMIT:
            raise ValueError("Account migration key file is too large")
        key = (staging / key_relative).read_text().strip()
        staged_database = staging / db_relative
        with closing(sqlite3.connect(staged_database.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            grants, applications, pending_agents = read_archive_paths(reader, user_id, key=key)
            for value in json.loads(grants):
                root = Path(map_path(value))
                if any(_overlaps(path, native) for path in (root, root.resolve()) for native in native_home.roots):
                    raise ValueError("An imported workspace grant overlaps the host Antigravity home")
            if pending_agents:
                account = Path(config.users_root) / user_id
                _verify_agent_deletion_paths(Path(_relative(account, home)), pending_agents, manifest["entries"], manifest["roots"])
        app_info = _verify_application_archive(
            applications, manifest.get("applications"), manifest["entries"], manifest["roots"], source_home,
        )
        wiki_vault_rel = _verify_archive_ownership(manifest, app_info, staging)
        roots = list(manifest["roots"])
        writer_runtime = db_relative + ".runtime"
        if applications:
            # A new installation has no earlier writers. Publish that local fact
            # with the database, including it in the interruption inventory.
            if native_home.write_root_conflicts(home / writer_runtime) or native_home.file_conflicts(home / writer_runtime):
                raise ValueError("Application writer runtime overlaps the host Antigravity home")
            roots.append(writer_runtime)
        env_relative = db_relative + ".import.env"
        marker = home / (db_relative + ".importing")
        lock_path = home / (db_relative + ".owner")
        for destination in (marker, lock_path, home / env_relative):
            if native_home.file_conflicts(destination):
                raise ValueError("Account import control files overlap the host Antigravity home")
        _require_no_database_sidecars(home / db_relative)
        for wiki_db_rel in wiki_db_relatives:
            _require_no_database_sidecars(home / wiki_db_rel)
        _empty_targets(home, [*roots, env_relative, *metrics])
        directories.verify()
        with ExitStack() as publication:
            for identifier in pending_agents:
                slot = _relative(Path(config.users_root) / user_id / "agents" / retirement_name(identifier), home)
                if slot in entries:
                    (staging / slot).chmod(entries[slot]["mode"])
            for name, entry in entries.items():
                if entry["kind"] == "symlink":
                    path = staging / name
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    path.symlink_to(os.path.relpath(home / entry["target"], (home / name).parent))
            if pending_agents:
                verify_pending_agent_paths(staging / _relative(Path(config.users_root), home), user_id, pending_agents)
            app_addresses, absent_app_paths = app_info.addresses, app_info.absent_paths
            # Persist the registered spelling but inspect only the verified physical
            # code tree. Neither the old home nor the final address owns these bytes.
            rebind_account(
                staged_database, user_id, map_path,
                {app_id: str(home / path) for app_id, path in app_addresses.items()},
                {app_id: staging / targets["code"] for app_id, targets in manifest["applications"].items()
                 if targets["code"] is not None},
            )
            has_wiki = manifest.get("wiki") is not None
            _verify_staged_wiki_ownership(
                staging, users_root_rel, user_id, account_wiki_rel, default_wiki_rel, has_wiki=has_wiki,
            )
            if has_wiki:
                from .wiki.portability import rebind_wiki

                assert wiki_vault_rel is not None
                rebind_wiki(staging, home, source_home, manifest["wiki"], account_wiki_dir,
                            application_data={app_id: staging / data for app_id, targets in manifest["applications"].items()
                                              if (data := targets.get("data"))})
                _verify_staged_wiki_ownership(
                    staging, users_root_rel, user_id, account_wiki_rel, default_wiki_rel,
                    has_wiki=True, expected_rebound_root=home / wiki_vault_rel,
                    expected_registration=manifest["wiki"],
                )
            staged_env = staging / env_relative
            staged_env.parent.mkdir(parents=True, exist_ok=True)
            staged_env.write_text(_service_environment(config, include=set(values)))
            staged_env.chmod(0o600)
            if applications:
                from .app_writers import save_writer_record

                save_writer_record(staging / writer_runtime / "coverage.json", {"handles": True})
            _require_no_database_sidecars(staged_database)
            key = (staging / key_relative).read_text().strip()
            with _reader(staged_database) as reader:
                from .crypto import decrypt

                verify_account_archive_rows(reader, user_id)
                verify_main(reader)
                user = reader.execute("SELECT dek_wrapped FROM users WHERE id=?", (user_id,)).fetchone()
                if user is None:
                    raise ValueError("Archive is missing its declared account")
                decrypt(user[0], key)
            _require_no_database_sidecars(staged_database)
            _sync_tree(staging, synced)
            temporary.verify()
            directories.verify()
            lock_parent = publication.enter_context(directories.parent(lock_path.parent, create=True))
            directories.verify()
            os.fsync(directories.fd)
            _sync_directory(existing.parent)
            owner = InstallationOwner(config, lock_parent=lock_parent)
            owner.acquire_offline()
            publication.callback(owner.close)
            marker_fd = None
            published: dict[str, os.stat_result] = {}
            search_only: list[_SearchOnlyDirectory] = []
            complete = False
            try:
                # The offline lock belongs to the database resolved before
                # staging. An ancestor of home may have changed since then.
                if requested_home.resolve() != home or owner.offline_database() != home / db_relative:
                    raise ValueError("Target home changed while acquiring the installation lock")
                directories.verify()
                temporary.verify()
                _empty_targets(temporary, metrics)
                # Environment serialization resolves paths. A temporary link
                # during staging may have disappeared by the locked check.
                if staged_env.read_text() != _service_environment(config, include=set(values)):
                    raise ValueError("Import configuration changed while verifying metrics storage")
                _require_no_database_sidecars(home / db_relative)
                for wiki_db_rel in wiki_db_relatives:
                    _require_no_database_sidecars(home / wiki_db_rel)
                if applications:
                    publication.enter_context(owner.guard_writer_runtime_import())
                if antigravity_home_paths(requested_home) != native_home:
                    raise ValueError("The host Antigravity home changed during account import")
                _empty_targets(home, [*roots, env_relative, *metrics])
                # Check the completed staging tree and the ordinary target
                # directories it will join. Required content was verified
                # solely against the archive declarations above.
                # Host directories can complete an address before '..'.
                # Check the resulting target even when its leaf is absent.
                runtimes = {Path(runtime_dir_for(str(code))) for code in app_addresses.values()}
                for address in sorted(absent_app_paths.keys() | runtimes):
                    path, present = _resolve_application_address(address, entries, existing_roots=(staging, home))
                    if any(_overlaps(path, file) for file in metric_files):
                        raise ValueError("Application storage overlaps instance metrics")
                    if present:
                        raise ValueError(f"Undeclared application path already exists: {home / path}")
                directories.verify()
                identities = _prepare_roots(staging, [*roots, env_relative], entries, search_only)
                marker = Path(f"/proc/self/fd/{lock_parent}") / marker.name
                with marker.open("x") as stream:
                    marker_fd = os.dup(stream.fileno())
                    publication.callback(os.close, marker_fd)
                    # From here only completed publication or a verified
                    # rollback can retire staging and then release the guard.
                    cleanup.pop_all()
                    json.dump({"archive": str(Path(archive).absolute()), "roots": roots, "environment": env_relative,
                               "staging": str(existing / temporary.name),
                               "staging_identity": [temporary.identity.st_dev, temporary.identity.st_ino]}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                _sync_directory(marker.parent)
                for name, identity in identities.items():
                    source = staging / name
                    with (directories.parent((home / name).parent, create=True) as parent,
                          _publication_root(source, identity, directories, publishing=True) as fd):
                        target = Path(f"/proc/self/fd/{parent}") / source.name
                        directory = stat.S_ISDIR(identity.st_mode)
                        if directory:
                            move_unoccupied(staging_fd, name, parent, target.name)
                        else:
                            os.link(source, target, follow_symlinks=False)
                        published[name] = identity
                        _require_published(target, identity)
                        if directory:
                            if name in entries:
                                os.fchmod(fd, entries[name]["mode"])
                            os.fsync(fd)
                            _sync_directory(source.parent)
                        _sync_directory(target.parent)
                # All published data is durable. A cleanup or activation
                # failure must never dismantle the completed publication.
                _verify_publication(home, directories, published)
                complete = True
                temporary.remove()
                _verify_publication(home, directories, published)
                _require_published(marker, os.fstat(marker_fd))
                directories.require_intact()
                marker.unlink()
                _sync_directory(marker.parent)
            except BaseException:
                if complete:
                    raise
                # Reclaim each root into private storage before deleting it.
                # A replacement racing the move must survive cleanup as well.
                for index, name in enumerate(reversed(published)):
                    identity = published[name]
                    with directories.parent((home / name).parent) as parent:
                        path = Path(f"/proc/self/fd/{parent}") / Path(name).name
                        with _publication_root(path, identity, directories) as fd:
                            directory = stat.S_ISDIR(identity.st_mode)
                            if directory:
                                os.chmod(f"/proc/self/fd/{fd}", 0o700)
                            # Directories return to their original private paths.
                            # Hard-linked files still have a staging entry.
                            retired = name if directory else f"{temporary.name}-{index}"
                            move_unoccupied(parent, path.name, staging_fd, retired)
                            try:
                                _require_published(staging / retired, identity)
                            except BaseException:
                                move_unoccupied(staging_fd, retired, parent, path.name)
                                raise
                            _sync_directory(path.parent)
                for child in reversed(search_only):
                    child.restore_access(temporary)
                if marker_fd is not None:
                    temporary.remove()
                    _require_published(marker, os.fstat(marker_fd))
                    marker.unlink()
                    _sync_directory(marker.parent)
                raise
    return config
