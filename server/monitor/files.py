"""Identify instance-only SQLite files across export and file-serving roots."""

import os
import stat
from pathlib import Path

from ..application_resources import application_addresses
from ..config import Settings, _file_identity, settings
from ..service_installation import (
    _DIRECTORIES,
    _overlaps,
    _paths,
    _registered_vaults,
    _resource_markers,
    _trace_storage_path,
    environment_path,
    profile_path,
)

SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def sqlite_files(path: Path) -> set[Path]:
    return {path, *(path.with_name(path.name + suffix) for suffix in SQLITE_SIDECARS)}


def _metrics_paths(configured: str) -> set[Path]:
    path = Path(configured).expanduser().absolute()
    # realpath keeps the unresolved suffix on a symlink loop, including on
    # Python 3.12 where Path.resolve() raises even with strict=False.
    names = sqlite_files(path) | sqlite_files(Path(os.path.realpath(path)))
    return names | {Path(os.path.realpath(name)) for name in names}


def overlaps_metrics(root: Path) -> bool:
    """Check new business roots even when an old layout has disabled collection."""
    return any(_overlaps(file, root) for file in _metrics_paths(settings.metrics_db_path))


class _MetricsFamily:
    """All four physical names share the same ancestors for this layout check."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.files = sqlite_files(path)
        self.parents = set(path.parents)

    def overlaps(self, other: Path) -> bool:
        return other in self.parents or other in self.files or not self.files.isdisjoint(other.parents)


def _instance_database_paths(config: Settings) -> tuple[Path, _MetricsFamily]:
    """Keep the SQLite family directly beside the primary database, never in account data."""
    # Path strips trailing slashes and dots. Reject directory requests before
    # that conversion, then check every component even if followed by '..'.
    if any(os.path.basename(raw) in {"", ".", ".."} for raw in (config.db_path, config.metrics_db_path)):
        raise ValueError("Both database paths must name files")
    db = _trace_storage_path(Path(config.db_path).expanduser())
    configured = Path(config.metrics_db_path).expanduser()
    # Leave the final metrics entry unresolved for the no-links check below.
    if _trace_storage_path(configured.parent) != db.parent or config.metrics_db_path == ":memory:":
        raise ValueError("Store metrics directly in the installation database directory")
    family = _MetricsFamily(db.parent / configured.name)
    protected = {
        *sqlite_files(db), environment_path(config), profile_path(config),
        *(db.with_name(db.name + suffix) for suffix in (".owner", ".importing", ".import.env", ".publication-start")),
        Path(config.master_key_file).expanduser().resolve(),
    }
    for source in config.dotenv_sources:
        protected.update((source.path.resolve(), source.resolved_path))
    if any(family.overlaps(other) for other in protected):
        raise ValueError("The metrics database conflicts with installation files")
    if any(marker in family.files for raw in _paths(config).values() for marker in _resource_markers(Path(raw))):
        raise ValueError("The metrics database conflicts with an ownership marker")
    for name in _DIRECTORIES:
        if name == "default_working_dir":  # A shell's cwd may be the installation itself.
            continue
        root = _trace_storage_path(Path(getattr(config, name)).expanduser())
        if family.overlaps(root):
            raise ValueError(f"Keep metrics outside {name}")
    for file in family.files:
        try:
            info = file.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or any(source.identity == (info.st_dev, info.st_ino) for source in config.dotenv_sources)):
            raise ValueError(f"Unsafe metrics file or alias: {file}")
    return db, family


def instance_metrics_path(config: Settings) -> Path:
    """Validate the installation layout before importing any account data."""
    return _instance_database_paths(config)[1].path


def installed_metrics_path(config: Settings) -> Path:
    """Existing applications and registered vaults can live outside the configured roots."""
    from ..db.schema import current_main_reader

    db, family = _instance_database_paths(config)
    try:
        db.stat()
    except FileNotFoundError:
        pass  # A standalone report may have only the metrics file.
    else:
        with current_main_reader(db) as main:
            for (app_dir,) in main.execute("SELECT app_dir FROM applications"):
                for _, address in application_addresses(app_dir):
                    root = _trace_storage_path(Path(address).expanduser())
                    if family.overlaps(root):
                        raise ValueError("Keep metrics outside application storage")
    for root, _ in _registered_vaults(config, require_verified=True):
        if family.overlaps(root):
            raise ValueError("Keep metrics outside registered Wiki vaults")
    return family.path


def is_metrics_file(path: Path, info: os.stat_result | None = None) -> bool:
    """Call on a resolved path before disclosing bytes, including hard links."""
    if settings.metrics_db_path == ":memory:":
        return False
    try:
        names = _metrics_paths(settings.metrics_db_path)
        if path in names:
            return True
        try:
            info = info or path.stat()
        except FileNotFoundError:
            return False  # new Wiki documents have no inode to alias
        try:
            return any(_file_identity(name) == (info.st_dev, info.st_ino) for name in names)
        except OSError:
            # Once the resolved names have been ruled out, a distinct hard
            # link requires multiple names. Keep ordinary uploads available.
            return info.st_nlink != 1
    except (OSError, RuntimeError, ValueError):
        return True  # do not disclose an unverifiable file


def check_public_file(path: Path, fd: int) -> os.stat_result:
    """Check the opened object, including any change to its resolved parent."""
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or os.readlink(f"/proc/self/fd/{fd}") != str(path)
            or is_metrics_file(path, info)):
        raise FileNotFoundError("File not found")
    return info
