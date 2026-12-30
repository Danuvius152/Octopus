"""Files own content; SQLite retains identity, history and protocol ledgers."""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ..monitor.files import check_public_file, is_metrics_file
from ..service_health import ServiceHealth
from . import (
    catalog,
    portable_metadata,
    protocols,
    search_index,
    source_bindings,
    source_confirmations,
    storage,
    uids,
)
from . import extract as extraction_rules
from . import format as document_format
from .extract import SUPPORTED, extract
from .formats import MARKDOWN_QUERY_CONTRACT, MARKDOWN_SQL
from .line_coordinates import LineCoordinates

MAX_DOCUMENT_BYTES = 256 * 1024

if TYPE_CHECKING:
    from collections.abc import Callable

    from .raw_blocks import RawCoordinates


class WikiError(Exception):
    def __init__(self, message: str, status: int = 400, *, response: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.response = response or {}


class WikiDatabaseBusy(WikiError):
    """Confirmed SQLite contention with the authority still healthy."""


class RestorePublicationPending(WikiError):
    def __init__(self, change_id: str, receipt_id: str) -> None:
        super().__init__("History restore effect awaits verification", 409,
                         response={"change_id": change_id, "receipt_id": receipt_id})


_PUBLISHED_BINDING = """(i.file_key<>'' OR EXISTS(
    SELECT 1 FROM documents d WHERE d.id=i.id AND d.path=i.path))"""


class DocumentTooLarge(WikiError):
    def __init__(self, path: str) -> None:
        super().__init__(
            f"Wiki text exceeds the {MAX_DOCUMENT_BYTES}-byte document limit: {path}. "
            "Split the document into smaller files; existing bytes and index are retained.",
            413, response={"code": "document_too_large", "path": path, "limit_bytes": MAX_DOCUMENT_BYTES},
        )


def require_document_bytes(raw: bytes, path: str) -> bytes:
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise DocumentTooLarge(path)
    return raw


@contextlib.contextmanager
def open_wiki_file(path: Path | str, *, dir_fd: int | None = None):
    """Verify the opened object against the original path before consuming bytes."""
    expected = Path(path).absolute() if dir_fd is None else Path(os.readlink(f"/proc/self/fd/{dir_fd}")) / path
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise WikiError("Document unavailable", 404) from error
        raise
    try:
        info = check_public_file(expected, descriptor)
    except FileNotFoundError as error:
        os.close(descriptor)
        raise WikiError("Document unavailable", 404) from error
    except BaseException:
        os.close(descriptor)
        raise
    with os.fdopen(descriptor, "rb") as handle:
        yield handle, info


def read_document_bytes(path: Path, *, label: str | None = None) -> bytes:
    """One original handle, bounded even after a zero-size stat or growth."""
    with open_wiki_file(path) as (handle, info):
        if info.st_size > MAX_DOCUMENT_BYTES:
            raise DocumentTooLarge(label or path.name)
        return require_document_bytes(handle.read(MAX_DOCUMENT_BYTES + 1), label or path.name)


def read_regular_document(path: Path | str, *, label: str, dir_fd: int | None = None) -> tuple[bytes, os.stat_result]:
    """Observe a bounded regular file through one nonblocking handle."""
    with open_wiki_file(path, dir_fd=dir_fd) as (handle, before):
        if before.st_size > MAX_DOCUMENT_BYTES:
            raise DocumentTooLarge(label)
        raw = require_document_bytes(handle.read(MAX_DOCUMENT_BYTES + 1), label)
        after = os.fstat(handle.fileno())
        if observation_stamp(before) != observation_stamp(after):
            raise WikiError("The target changed while reading", 409)
        return raw, after


def observation_stamp(observed: os.stat_result) -> tuple[int, int, int, int, int]:
    return observed.st_dev, observed.st_ino, observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns


def file_revision(path: Path, *, dir_fd: int | None = None) -> str:
    """Integrity evidence may hash an oversized original without parsing it."""
    with open_wiki_file(path, dir_fd=dir_fd) as (handle, _):
        return hashlib.file_digest(handle, "sha256").hexdigest()


@dataclass(eq=False)
class StoreBorrow:
    store: Any
    active: bool = True


@dataclass(frozen=True)
class _DocumentRead:
    """Private current-version facts; only document is a public projection."""

    document: Mapping[str, Any]
    raw: bytes
    text: str
    original_text: str | None
    lines: LineCoordinates
    page_offset: int
    extraction: str | None


def revision(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def check_read_version(document, expected_revision, expected_text_revision, *, start=0, location=None, reuse=False):
    positioned = start or location is not None or reuse
    html = document["path"].lower().endswith((".html", ".htm"))
    if ((html and positioned and (not expected_revision or not expected_text_revision))
            or (expected_revision is not None and expected_revision != document["revision"])
            or (expected_text_revision is not None and expected_text_revision != document.get("text_revision"))):
        raise WikiError("Document changed or version missing; restart at 0 without location or reuse, "
                        "then select the passage again with expected_revision and expected_text_revision", 409)


def read_status(document):
    if not is_maintainable_text(document["path"]) or document["quality"] == "excluded":
        return "excluded"
    if document["quality"] == "error" or not document.get("text_revision"):
        return "unavailable"
    return "ok"


def extract_for_index(raw: bytes, suffix: str) -> dict:
    """Unexpected failures lack a reusable extraction version and are retried."""
    try:
        return extract(raw, suffix)
    except Exception as exc:
        return {"text": "", "pages": [], "quality": "error",
                "metadata": {"error": f"{type(exc).__name__}: {exc}"}}


def stat_revision(stat: os.stat_result) -> str:
    """Excluded PDF projection identity; independent of original byte integrity."""
    return revision(f"excluded-pdf:{stat.st_mtime_ns}:{stat.st_size}".encode())


def asset_reason(relative: str) -> str | None:
    """Classify known asset directories by purpose, independently of suffix."""
    path = PurePosixPath(relative)
    if path.suffix.lower() == ".pdf":
        return "PDF processing is explicitly excluded"
    if path.parts[0].casefold() == "codex skills":
        return "Agent tool resources"
    if any(
        part.casefold() in {"tmp", "temp", "static", "assets", "node_modules"}
        for part in path.parts[:-1]
    ):
        return "Temporary extraction or supporting static asset"
    return None


def document_kind(relative, metadata):
    if exclusion := asset_reason(relative):
        metadata["asset_reason"] = exclusion
        return "asset"
    metadata.pop("asset_reason", None)
    kind = metadata.get("kind")
    if kind in {"source", "concept", "topic", "submission"}:
        return kind
    return {"source": "source", "reference": "source", "concept": "concept",
            "navigation": "topic", "synthesis": "topic"}.get(metadata.get("doc_role", ""), "original")


def is_maintainable_text(relative: str) -> bool:
    """Text qualification, independent of navigation class and file existence.

    Explicitly assigned Library Markdown in an assets directory remains a note
    for maintenance/history. Temporary and agent tool resources remain excluded;
    this predicate grants neither a task assignment nor permission to create.
    """
    path = PurePosixPath(relative)
    if path.suffix.lower() not in extraction_rules.TEXT_SUFFIXES:
        return False
    if not asset_reason(relative):
        return True
    directories = {part.casefold() for part in path.parts[:-1]}
    return (
        path.parts[0] == "Library"
        and path.suffix.lower() in {".md", ".markdown"}
        and "assets" in directories
        and not directories.intersection({"tmp", "temp", "static", "node_modules", "codex skills"})
    )


def enumeration_error(error: OSError) -> None:
    raise error


def vault_path(root: Path, relative: str) -> Path:
    logical = PurePosixPath(relative)
    if (
        not relative
        or logical.is_absolute()
        or "\\" in relative
        or any(p in {"", ".", "..", ".git"} for p in relative.split("/"))
    ):
        raise WikiError("Invalid vault-relative path", 404)
    target = root.joinpath(*logical.parts)
    if not target.resolve().is_relative_to(root):
        raise WikiError("Path escapes vault", 404)
    for parent in [target, *target.parents]:
        if parent == root:
            break
        if parent.is_symlink():
            raise WikiError("Symlink access is not supported", 404)
    if is_metrics_file(target):
        raise WikiError("Document unavailable", 404)
    return target

def vault_read(function):
    @functools.wraps(function)
    def locked(self, *args, **kwargs):
        with self.operation():
            return read_locked(self, *args, **kwargs)

    def read_locked(self, *args, **kwargs):
        from .events import ObservationUnavailable
        from .history import WikiHistory

        navigation = function.__name__ in {"search", "documents"}
        catalog_read = navigation or function.__name__ == "index_errors"
        if function.__name__ != "refresh":
            try:
                # Navigation may fall back to retained rows, but the failed
                # watch must first unwind and record its gap in the inbox.
                with self.events.watching() if navigation else contextlib.nullcontext():
                    self.synchronize()
            except WikiError as error:
                if error.status != 503 or not catalog_read or isinstance(error, ObservationUnavailable):
                    raise
        history = WikiHistory(self)
        # Graph reads a live center and read_snapshot repairs its index.
        # Only catalog projections can retain a shared lock after synchronization.
        with history.locked(shared=catalog_read):
            history.require_settled()
            try:
                return function(self, *args, **kwargs)
            except ObservationUnavailable:
                raise
            except (OSError, WikiError, sqlite3.DatabaseError) as error:
                if function.__name__ != "refresh":
                    raise
                self.events.needs_reconciliation = True
                if isinstance(error, WikiDatabaseBusy):
                    raise
                with contextlib.suppress(WikiError):
                    with self.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("UPDATE index_state SET error=? WHERE singleton=1", (str(error),))
                raise WikiError("Wiki reconciliation unavailable; existing index retained: " + str(error), 503) from error

    return locked


class WikiStore:
    registration_generation: str | None = None

    def _prepare(self, root: Path, state: Path, vault_id: str, health: ServiceHealth | None, recovery: Any) -> None:
        self.health = health if health is not None else ServiceHealth()
        self._lifecycle = threading.Condition()
        self._local = threading.local()
        self._users = 0
        self._borrow_generation = 0
        self._retired = False
        self._admission_closed = False
        self._events_released = True
        self._on_retired: Callable[[WikiStore], None] | None = None
        self._recovery = recovery
        self._schema_ready = False
        self._idle_clean = False
        self._idle_clean_db_stat: tuple[tuple[int, int, int] | None, tuple[int, int, int] | None] | None = None
        # Up to four immutable raw coordinate maps for interleaved reads. No text,
        # parser tokens, document authority or read coverage survives here.
        self._raw_coordinates: OrderedDict[str, RawCoordinates] | None = None
        self.root = root.resolve()
        self.state = state
        self.vault_id = vault_id
        self.db_path = state / "index.sqlite3"
        self._create_database = False

    @classmethod
    def create_database(cls, root: Path, state: Path, vault_id: str, path: Path, *, health: ServiceHealth) -> None:
        """Build an unpublished initial ledger, using the existing schema."""
        from .schema import initialize

        candidate = cls.__new__(cls)
        candidate._prepare(root, state, vault_id, health, None)
        candidate.db_path = path
        candidate._create_database = True
        initialize(candidate)
        candidate._create_database = False

    def __init__(self, root: Path, state: Path, vault_id: str, *, on_construct=None, recovery=None,
                 health: ServiceHealth | None = None, create: bool = False, defer_recovery: bool = False) -> None:
        self._prepare(root, state, vault_id, health, recovery)
        if on_construct is not None:
            on_construct(self)
        if not create and (not self.db_path.is_file() or self.db_path.is_symlink()):
            raise WikiError("Wiki ledger database is missing; retained registration cannot create a replacement", 503)
        if self.db_path.exists() or self.db_path.is_symlink():
            binding = protocols.registration_preflight(state.resolve(), health=self.health)
            if binding is not None and binding != {"root": str(self.root), "vault_id": vault_id}:
                raise WikiError("Wiki ledger root or vault binding changed; durable state retained", 503)
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        from .events import VaultEvents
        from .schema import initialize

        try:
            self.events = VaultEvents.acquire(self.root, state, health=self.health)
        except OSError as exc:
            raise WikiError(f"Wiki observer unavailable; another process may own this index: {exc}", 503) from exc
        self._events_released = False
        self._events_finalizer = weakref.finalize(self, self.events.release)
        try:
            self._create_database = create
            initialize(self)
        except sqlite3.DatabaseError as exc:
            self.release_events()
            raise WikiError(f"Wiki initialization failed; durable state retained: {exc}", 503) from exc
        except BaseException:
            self.release_events()
            raise
        finally:
            self._create_database = False
        self._synchronizing = threading.local()
        try:
            self._schema_ready = True
            with self.connect():
                pass  # Check the durable handoff gate before ordinary initialization.
            if recovery is not None:
                if self.events is not recovery.observer:
                    raise WikiError("Filesystem recovery observer changed", 503)
                return
            self.events.bind_journal(self.db_path, self.vault_id)
            with self.connect() as db:
                checked = db.execute("SELECT checked_at FROM index_state WHERE singleton=1").fetchone()[0]
                watched = [row[0] for row in db.execute("SELECT path FROM watch_directories")]
            if not defer_recovery:
                from .history import WikiHistory

                WikiHistory(self).recover()
            if checked is None and not defer_recovery:
                self.refresh()
            else:
                with self.operation():
                    for directory in watched:
                        # This derived cache may predate directory retirement.
                        # Only a current supported directory needs a watch;
                        # hints do not certify history or clear the inbox gate.
                        try:
                            target = self.root if directory == "." else self.observed_path(directory)
                            if target is None or not stat.S_ISDIR(target.stat(follow_symlinks=False).st_mode):
                                continue
                        except (FileNotFoundError, NotADirectoryError):
                            continue
                        self.events.watch(target)
                self.events.needs_reconciliation = True
        except BaseException:
            self.release_events()
            raise

    def release_events(self):
        if not self._events_released:
            self.events.release()
            self._events_finalizer.detach()
            self._events_released = True

    @contextlib.contextmanager
    def borrow(self):
        """A captured operation owns its observer until it releases the lease."""
        with self._lifecycle:
            if self._admission_closed and not getattr(self._local, "shutdown_access", False):
                raise WikiError("Wiki ordinary admission is closed for installation handoff", 503)
            if self._retired:
                raise WikiError("This Wiki Store has retired; acquire the current registration", 503)
            if self._recovery is None and getattr(getattr(getattr(self, "events", None), "journal", None), "recovery", None) is not None:
                raise WikiError("Filesystem recovery owns this observer; ordinary access stays closed", 503)
            self._users += 1
            self._borrow_generation += 1
            lease = StoreBorrow(self)
        try:
            yield lease
        finally:
            self._return_user(lease)

    def _return_user(self, lease=None):
        with self._lifecycle:
            if lease is not None:
                lease.active = False
            self._users -= 1
            try:
                if not self._users and self._retired:
                    self.release_events()
            finally:
                self._lifecycle.notify_all()
        self._notify_retired()

    def _notify_retired(self):
        # Retirement and confirmed release are monotonic after the last user.
        # Never acquire Registry ownership while holding the lifecycle lock.
        if self._retired and not self._users and self._events_released and self._on_retired is not None:
            self._on_retired(self)

    @contextlib.contextmanager
    def handoff_guard(self):
        """Hold only the short borrow boundary; never wait for a live thread."""
        if not self._lifecycle.acquire(blocking=False):
            raise WikiError("Wiki Store admission is busy", 409)
        try:
            if self._users or self._retired and not self._events_released:
                raise WikiError("Wiki Store still owns operations or observer cleanup", 409)
            yield self._borrow_generation
        finally:
            self._lifecycle.release()

    def close_admission(self) -> None:
        with self._lifecycle:
            self._admission_closed = True

    def synchronize_shutdown(self) -> None:
        """The original shutdown owner may receive final events after sealing."""
        self._local.shutdown_access = True
        try:
            self.synchronize()
        finally:
            self._local.shutdown_access = False

    @contextlib.contextmanager
    def operation(self, lease: StoreBorrow | None = None):
        if getattr(self._local, "depth", 0):
            self._local.depth += 1
            try:
                yield self
            finally:
                self._local.depth -= 1
            return
        if lease is not None:
            with self._lifecycle:
                if lease.store is not self or not lease.active:
                    raise WikiError("Wiki operation lease has expired", 503)
                self._users += 1
            self._local.depth = 1
            try:
                with contextlib.nullcontext() if self._create_database else self.events.watching():
                    yield self
            finally:
                self._local.depth = 0
                self._return_user()
            return
        with self.borrow():
            self._local.depth = 1
            try:
                with contextlib.nullcontext() if self._create_database else self.events.watching():
                    yield self
            finally:
                self._local.depth = 0

    def retire(self) -> None:
        with self._lifecycle:
            self._retired = True
            if not self._users:
                self.release_events()
        self._notify_retired()

    def close(self) -> None:
        self.retire()
        with self._lifecycle:
            while self._users:
                self._lifecycle.wait()
            # The last user may have failed to release the observer. Waking
            # from its notification is not evidence that cleanup succeeded.
            self.release_events()
        self._notify_retired()

    def index_state(self, *, error_limit: int | None = None) -> dict[str, Any]:
        with self.operation():
            return self._index_state(error_limit=error_limit)

    def _index_state(self, db: sqlite3.Connection | None = None, *, error_limit: int | None = None) -> dict[str, Any]:
        from .index_state import DOCUMENT_ERROR, document_error, summary

        if error_limit is not None and (type(error_limit) is not int or error_limit < 0):
            raise ValueError("Diagnostic sample limit must be a nonnegative integer")
        with self.connect() if db is None else contextlib.nullcontext(db) as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN")
            state = summary(connection, self.events.needs_reconciliation)
            diagnostics = list(state.pop("index_diagnostics").values())
            errors = []
            if state["index_error_count"] > len(diagnostics) and error_limit != 0:
                query = f"SELECT path,metadata FROM documents WHERE {DOCUMENT_ERROR} ORDER BY id"
                parameters = () if error_limit is None else (error_limit,)
                if error_limit is not None:
                    query += " LIMIT ?"
                for row in connection.execute(query, parameters):
                    metadata = json.loads(row["metadata"])
                    errors.append({"path": row["path"], "error": document_error(metadata)})
            remaining = diagnostics if error_limit is None else diagnostics[:max(0, error_limit - len(errors))]
            errors.extend({"path": "", "error": error} for error in remaining)
        if state["index_error_count"] > len(errors):
            state["index_errors_truncated"] = True
        return {**state, "index_errors": errors, "observer_mode": self.events.mode}

    def _db_stat(self) -> tuple[tuple[int, int, int] | None, tuple[int, int, int] | None]:
        result: list[tuple[int, int, int] | None] = []
        for candidate in (self.db_path, Path(str(self.db_path) + "-wal")):
            try:
                info = os.stat(candidate)
                result.append((info.st_ino, info.st_size, info.st_mtime_ns))
            except OSError:
                result.append(None)
        return (result[0], result[1])

    def invalidate_idle_clean(self) -> None:
        self._idle_clean = False
        self._idle_clean_db_stat = None

    def is_idle_clean(self) -> bool:
        if not self._idle_clean or self._idle_clean_db_stat is None:
            return False
        if self.events.has_pending_work():
            self._idle_clean = False
            return False
        if self._db_stat() != self._idle_clean_db_stat:
            self._idle_clean = False
            return False
        return True

    def synchronize(self, *, dirty=True, removed_paths=frozenset(), journal_moves=(), source_plans=None, external=None) -> None:
        with self.operation():
            if (dirty and not removed_paths and not journal_moves and not source_plans and self.is_idle_clean()
                    and not protocols.external_pending(self.state)):
                return
            self._synchronize(dirty=dirty, removed_paths=removed_paths, journal_moves=journal_moves,
                              source_plans=source_plans, external=external)

    def _synchronize(self, *, dirty=True, removed_paths=frozenset(), journal_moves=(), source_plans=None, external=None) -> None:
        """Consume only known changes; full compensation is a background job."""
        if getattr(self._synchronizing, "active", False):
            return
        from .events import ObservationUnavailable
        from .history import WikiHistory

        history = WikiHistory(self)
        with history.locked():
            if getattr(self._local, "shutdown_access", False) and protocols.external_pending(self.state):
                # Writers have retired. Persist the final kernel observations
                # for recovery without indexing or acknowledging them.
                with self.events._lock:
                    self.events.queued.merge(self.events.drain())
                return
            recovered: set[str] = set()
            restore_pending = False
            if external is None:
                history.require_settled()
                recovered, restore_pending = history.recover_restores()
            else:
                history.read_external(expected=external)
            self._idle_clean = False
            self._idle_clean_db_stat = None
            self._synchronizing.active = True
            try:
                events = self.pending_changes(removed_paths=removed_paths)
                changed = set(events.paths)
                changed.update(recovered)
                source_plans = source_plans or {}
                changed.update(source_plans)
                with self.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if dirty:
                        changed.update(row[0] for row in db.execute("SELECT path FROM documents WHERE signature=''").fetchall())
                    if self.events.needs_reconciliation and (not self.root.is_dir() or self.root.is_symlink()):
                        db.execute("UPDATE index_state SET error='Vault unavailable; existing index retained' WHERE singleton=1")
                        return
                    if not changed:
                        catalog.finish(db)
                        if self.events.journal is not None:
                            self.events.journal.mark_applied(db, events.receipts)
                if not changed:
                    self.acknowledge_changes()
                    if external is None and not restore_pending and not self.events.has_pending_work():
                        self._idle_clean_db_stat = self._db_stat()
                        self._idle_clean = True
                    return
                if not self.root.is_dir() or self.root.is_symlink():
                    raise WikiError("Vault unavailable; existing index retained", 503)
                paths = set(changed)
                with self.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    paths.update(self.apply_lifecycle(db, events.lifecycle, journal_moves))
                    for relative in sorted(changed):
                        target = self.root if relative == "" else self.observed_path(relative)
                        if target is not None and target.is_dir():
                            for directory, dirs, files in os.walk(target, followlinks=False, onerror=enumeration_error):
                                dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(directory) / d).is_symlink()]
                                self.events.watch(Path(directory))
                                db.execute("INSERT OR IGNORE INTO watch_directories VALUES(?)", (Path(directory).relative_to(self.root).as_posix(),))
                                paths.update((Path(directory) / name).relative_to(self.root).as_posix() for name in files if not name.startswith("."))
                        prefix = relative.rstrip("/") + "/"
                        paths.update(row[0] for row in db.execute("SELECT path FROM document_identities WHERE substr(path,1,?)=?", (len(prefix), prefix)))
                    # The restore transaction owns the destination's first
                    # projection. Its source declarations may live solely in
                    # the managed row that is still in the trash binding.
                    if external and external["version"] == 3 and external["reason"] == "restore":
                        destination = external["restore_input"]["path"]
                        if destination not in external["before"]:
                            paths.discard(destination)
                    # Moves must be discovered before missing identities detach.
                    for relative in sorted(paths):
                        target = self.observed_path(relative)
                        if target is not None and target.is_file() and target.suffix.lower() in SUPPORTED and not any(part.startswith(".") for part in PurePosixPath(relative).parts):
                            current = db.execute("SELECT signature FROM documents WHERE path=?", (relative,)).fetchone()
                            stat = target.stat()
                            if relative in source_plans or relative in events.written or current is None or current[0] != f"{stat.st_mtime_ns}:{stat.st_size}:v3":
                                try:
                                    self._index(db, relative, finalize=False, source_policy=source_plans.get(relative))
                                except RestorePublicationPending:
                                    # Incidental observations do not belong to
                                    # the application journal's publication.
                                    if relative in source_plans:
                                        raise
                                    restore_pending = True
                                    continue
                    for relative in sorted(paths):
                        target = self.observed_path(relative)
                        if target is None or not target.is_file() or any(part.startswith(".") for part in PurePosixPath(relative).parts):
                            self.detach_path(db, relative)
                        elif target.suffix.lower() not in SUPPORTED:
                            self._remove_projection(db, relative)
                    catalog.finish(db)
                    if self.events.journal is not None:
                        self.events.journal.mark_applied(db, events.receipts)
                self.acknowledge_changes()
                if external is None and not restore_pending and not self.events.has_pending_work():
                    self._idle_clean_db_stat = self._db_stat()
                    self._idle_clean = True
            except ObservationUnavailable:
                raise
            except (OSError, WikiError, sqlite3.DatabaseError) as error:
                self.events.needs_reconciliation = True
                if isinstance(error, WikiDatabaseBusy):
                    raise
                with contextlib.suppress(WikiError):
                    with self.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("UPDATE index_state SET error=? WHERE singleton=1", (str(error),))
                if journal_moves and isinstance(error, WikiError) and error.status == 409:
                    raise
                raise WikiError("Known Wiki change awaits reconciliation: " + str(error), 503) from error
            finally:
                self._synchronizing.active = False

    @contextlib.contextmanager
    def connect(self):
        with self.operation():
            try:
                with storage.connect(self.db_path, self.health, create=self._create_database) as db:
                    if self._schema_ready:
                        from . import recovery_state

                        recovery_state.access(db, self.root, self.vault_id, self._recovery, health=self.health)
                    yield db
            except sqlite3.OperationalError as error:
                if storage.is_busy_error(error) and self.health.cause is None:
                    raise WikiDatabaseBusy(f"Wiki database is busy; retry: {error}", 503) from error
                raise

    def path(self, relative: str) -> Path:
        return vault_path(self.root, relative)

    def observed_path(self, relative: str) -> Path | None:
        """Unsupported external entries cannot become indexed documents."""
        try:
            return self.path(relative)
        except WikiError:
            return None

    @staticmethod
    def file_key(stat) -> str:
        return f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}"

    def pending_changes(self, *, removed_paths=frozenset()):
        """Keep observed lifecycles until the index transaction commits."""
        with self.events._lock:
            queued = self.events.drain()
            if queued.pending_moves:
                with self.connect() as db:
                    active = {row[0] for row in db.execute("SELECT path FROM document_identities WHERE path IS NOT NULL AND file_key<>''")}
                self.events.settle_inactive(active, removed_paths)
                queued = self.events.drain()
            return self.events.take_batch(queued)

    def acknowledge_changes(self):
        self.events.acknowledge_batch()

    @staticmethod
    def event_affects(event, path):
        return event.path == path or (event.directory and (not event.path or path.startswith(event.path.rstrip("/") + "/")))

    def journal_transitions(self, db, lifecycle, moves):
        transitions = {}
        for old, new, expected in moves:
            # Already-applied journals and matched kernel renames need no
            # interpretation. Empty-key legacy reservations are not sources.
            source = db.execute("SELECT id,file_key FROM document_identities WHERE path=?", (old,)).fetchone()
            if source is None or source["id"] != expected or not source["file_key"]:
                continue
            source_events = [(index, event) for index, event in enumerate(lifecycle) if self.event_affects(event, old)]
            if any(event.kind == "move" for _index, event in source_events):
                continue
            ended = [(index, event) for index, event in source_events if event.kind == "delete"]
            if not ended:
                continue
            target = db.execute("SELECT id FROM document_identities WHERE path=?", (new,)).fetchone()
            if len(ended) != 1 or any(self.event_affects(event, new) for event in lifecycle) or (target is not None and target["id"] != expected):
                raise WikiError("Ambiguous external copy/unlink move; journal and filesystem events retained", 409)
            transitions[(ended[0][0], old)] = (new, expected)
        return transitions

    def apply_lifecycle(self, db, lifecycle, journal_moves=()):
        """Replay observed bindings in order, before indexing terminal bytes.

        The destination may already have moved or been deleted again. Its
        terminal inode cannot validate an earlier rename; the matched kernel
        cookie provides that transition. Hidden temporary sources have no
        binding, so an atomic save keeps its destination identity.
        """
        paths = set()
        transitions = self.journal_transitions(db, lifecycle, journal_moves)
        for index, event in enumerate(lifecycle):
            old, new = event.path, event.destination
            prefix = old.rstrip("/") + "/"
            if event.directory and event.kind in {"delete", "move"}:
                watched = [row[0] for row in db.execute(
                    "SELECT path FROM watch_directories WHERE ? OR path=? OR substr(path,1,?)=?",
                    (not old, old, len(prefix), prefix),
                )]
                db.executemany("DELETE FROM watch_directories WHERE path=?", [(path,) for path in watched])
                if event.kind == "move":
                    db.executemany("INSERT OR IGNORE INTO watch_directories VALUES(?)", [(new + path[len(old):],) for path in watched])
            bound = [row[0] for row in db.execute(
                "SELECT path FROM document_identities WHERE (? OR path=? OR (? AND substr(path,1,?)=?)) AND (? OR file_key<>'')",
                (old == "" and event.directory, old, event.directory, len(prefix), prefix, event.kind != "move"),
            ).fetchall()]
            for old_path in bound:
                paths.add(old_path)
                trusted = transitions.get((index, old_path))
                current = db.execute("SELECT id FROM document_identities WHERE path=?", (old_path,)).fetchone()
                if trusted and current is not None and current["id"] == trusted[1]:
                    self.move_identity(old_path, trusted[0], db, observed=True)
                    paths.add(trusted[0])
                elif event.kind == "delete":
                    self.detach_path(db, old_path)
                elif event.kind == "move":
                    new_path = new + old_path[len(old):]
                    self.move_identity(old_path, new_path, db, observed=True)
                    paths.add(new_path)
        return paths

    def move_identity(self, old: str, new: str, db=None, *, observed=False) -> None:
        """Move trusted identity/ownership without touching any note bytes."""
        if db is None:
            with self.connect() as connection:
                self.move_identity(old, new, connection, observed=observed)
            return
        if not observed:
            self.path(old)
        # Observed intermediate names may now be missing, hidden, symlinks or
        # unsupported API coordinates. Only terminal paths are opened/indexed.
        target = None if observed else self.path(new)
        identity = db.execute(
            "SELECT id,file_key FROM document_identities WHERE path=?", (old,)
        ).fetchone()
        if identity is None:
            return
        # A prior deleted document at the destination keeps its ID as a tombstone.
        displaced = db.execute("SELECT id FROM document_identities WHERE path=?", (new,)).fetchone()
        if displaced and displaced[0] != identity[0]:
            self.detach_path(db, new)
        db.execute(
            "UPDATE document_identities SET path=?,file_key=? WHERE id=?",
            (new, identity["file_key"] if target is None else self.file_key(target.stat()), identity[0]),
        )
        db.execute(
            "UPDATE documents SET path=?,signature='' WHERE id=?", (new, identity[0])
        )
        owned = db.execute(
            "SELECT 1 FROM managed_notes WHERE path=?", (old,)
        ).fetchone()
        if owned:
            db.execute("DELETE FROM managed_notes WHERE path=?", (new,))
            db.execute("UPDATE managed_notes SET path=? WHERE path=?", (new, old))

    def identity(self, db, relative, stat) -> str:
        key = self.file_key(stat)
        identity = db.execute(
            f"SELECT i.id,i.file_key,{_PUBLISHED_BINDING} AS published FROM document_identities i WHERE i.path=?",
            (relative,),
        ).fetchone()
        if identity is None or not identity["file_key"]:
            from .history_restore import require_unreserved_file

            require_unreserved_file(db, relative, stat)
        if identity is not None and not identity["published"]:
            self.detach_path(db, relative)
            identity = None
        if identity is None:
            candidates = [
                row
                for row in db.execute(
                    "SELECT id,path,file_key FROM document_identities WHERE file_key=? AND path IS NOT NULL",
                    (key,),
                )
                if not self.path(row["path"]).exists()
            ]
            if len(candidates) == 1:
                self.move_identity(candidates[0]["path"], relative, db)
                identity = candidates[0]
        if identity:
            doc_id = identity["id"]
            if identity["file_key"] != key:
                db.execute(
                    "UPDATE document_identities SET file_key=? WHERE id=?", (key, doc_id)
                )
        else:
            doc_id = uuid.uuid5(uuid.UUID(self.vault_id), relative).hex
            if db.execute(
                "SELECT 1 FROM document_identities WHERE id=?", (doc_id,)
            ).fetchone():
                doc_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO document_identities VALUES(?,?,?)", (doc_id, relative, key)
            )
        return doc_id

    @staticmethod
    def _remove_projection(db, relative):
        """Losing visibility invalidates pages even when a move keeps the identity."""
        if not db.execute("DELETE FROM documents WHERE path=?", (relative,)).rowcount:
            return False
        db.execute("UPDATE index_state SET epoch=epoch+1 WHERE singleton=1")
        return True

    def detach_path(self, db, relative):
        """Observed deletion ends a binding; historical IDs remain tombstones."""
        from . import origins

        origins.detach(db, relative)
        db.execute(
            "UPDATE document_identities SET path=NULL,file_key='' WHERE path=?",
            (relative,),
        )
        if self._remove_projection(db, relative):
            db.execute("UPDATE wiki_edges SET status='missing' WHERE target_doc IN (SELECT id FROM document_identities WHERE path IS NULL)")
        db.execute("DELETE FROM managed_notes WHERE path=?", (relative,))

    @staticmethod
    def _index_navigation(db, doc_id, metadata, parsed):
        row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        assert row is not None
        managed = db.execute("SELECT metadata FROM managed_notes WHERE path=?", (row["path"],)).fetchone()
        catalog.index(db, row, metadata | (json.loads(managed[0]) if managed else {}))
        search_index.index(db, row, metadata, parsed=parsed)
        return row

    def record_resource_error(
        self, db: sqlite3.Connection, relative: str, error: DocumentTooLarge,
        *, stat: os.stat_result | None = None, finalize: bool = True,
    ) -> sqlite3.Row:
        """Retain the last usable projection; no new content revision is known."""
        stat = stat or self.path(relative).stat()
        doc_id = self.identity(db, relative, stat)
        existing = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        metadata = json.loads(existing["metadata"]) if existing is not None else {}
        metadata |= {"resource_error": "document_too_large", "error": str(error)}
        signature = f"{stat.st_mtime_ns}:{stat.st_size}:v3"
        if (existing is not None and existing["quality"] == "error" and existing["signature"] == signature
                and existing["metadata"] == json.dumps(metadata, ensure_ascii=False)):
            return existing
        # A move invalidates path-derived names even when the new original
        # cannot be opened. Project only the retained text or an empty stub.
        if existing is None or not existing["signature"]:
            parsed = document_format.parse(existing["text"] if existing else "")
            title = metadata.get("title") or parsed.title(Path(relative).stem)
            kind = document_kind(relative, metadata)
            db.execute("""INSERT INTO documents VALUES(?,?,'',?,?,'','[]','error',?,?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title,kind=excluded.kind,
                quality='error',metadata=excluded.metadata,signature=excluded.signature""",
                       (doc_id, relative, title, kind, json.dumps(metadata, ensure_ascii=False), signature))
            self._index_navigation(db, doc_id, metadata, parsed)
            db.execute("UPDATE raw_materials SET path=? WHERE doc_id=?", (relative, doc_id))
        else:
            db.execute("UPDATE documents SET quality='error',metadata=?,signature=? WHERE id=?",
                       (json.dumps(metadata, ensure_ascii=False), signature, doc_id))
            db.execute("""INSERT OR IGNORE INTO catalog_dirty SELECT source_doc FROM wiki_edges
                          WHERE target_doc=? AND relation IN ('markdown_link','wikilink') AND location<>''""",
                       (doc_id,))
        db.execute("UPDATE index_state SET epoch=epoch+1 WHERE singleton=1")
        if finalize:
            catalog.finish(db)
        row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        assert row is not None
        return row

    def _index(self, db: sqlite3.Connection, relative: str, *, raw: bytes | None = None, finalize: bool = True, source_policy=None, prepared=None) -> sqlite3.Row:
        path = self.path(relative)
        if not path.is_file() or path.suffix.lower() not in SUPPORTED:
            raise WikiError("Document not found", 404)
        stat = path.stat()
        # Excluded PDFs are navigation assets: never load attachment bytes to
        # update the index after an unrelated text save.
        if path.suffix.lower() == ".pdf":
            raw = b""
        else:
            try:
                if stat.st_size > MAX_DOCUMENT_BYTES:
                    raise DocumentTooLarge(relative)
                raw = read_document_bytes(path, label=relative) if raw is None else require_document_bytes(raw, relative)
            except DocumentTooLarge as error:
                return self.record_resource_error(db, relative, error, stat=stat, finalize=finalize)
        digest = stat_revision(stat) if path.suffix.lower() == ".pdf" else revision(raw)
        doc_id = self.identity(db, relative, stat)
        from . import origins

        origins.observe(db, doc_id, digest)
        signature = f"{stat.st_mtime_ns}:{stat.st_size}:v3"
        existing = db.execute(
            "SELECT * FROM documents WHERE path=?", (relative,)
        ).fetchone()
        previous_metadata = json.loads(existing["metadata"]) if existing is not None else {}
        if prepared is not None and "source_draft" in prepared:
            draft = prepared["source_draft"]
            if (draft["source_doc"], draft["path"], draft["revision"]) != (doc_id, relative, digest):
                raise WikiError("Prepared recovery source proof changed", 409)
            source_bindings.stage(db, draft)
        elif source_policy is not None:
            managed = db.execute("SELECT * FROM managed_notes WHERE path=?", (relative,)).fetchone()
            management = dict(managed) if managed else None
            supplied = source_bindings.metadata(db, doc_id, relative, raw, management)
            source_bindings.stage(db, source_bindings.incoming(
                db, doc_id, relative, digest, source_bindings.entries(supplied), source_policy,
                raw=raw, management=management))
        if (
            prepared is None and source_policy is None
            and
            existing is not None
            and existing["id"] == doc_id
            and not previous_metadata.get("resource_error")
            and existing["signature"]
            and existing["revision"] == digest
            and extraction_rules.current(relative, previous_metadata)
            and previous_metadata.get("metadata_validation_version") == portable_metadata.VERSION
        ):
            from . import materials

            materials.index(db, existing, raw)
            if existing["signature"] != signature:
                db.execute(
                    "UPDATE documents SET signature=? WHERE id=?",
                    (signature, existing["id"]),
                )
            if not search_index.current(db, existing):
                search_index.index(db, existing, json.loads(existing["metadata"]))
                db.execute("UPDATE index_state SET epoch=epoch+1 WHERE singleton=1")
            if finalize:
                catalog.finish(db)
            return db.execute(
                "SELECT * FROM documents WHERE id=?", (existing["id"],)
            ).fetchone()
        extracted = prepared["extracted"] if prepared is not None else extract_for_index(raw, path.suffix.lower())
        text = extracted["text"]
        metadata = dict(extracted["metadata"])
        metadata["metadata_validation_version"] = portable_metadata.VERSION
        if path.suffix.lower() == ".pdf":
            metadata["revision_kind"] = "stat"
        parsed = prepared["parsed"] if prepared is not None else document_format.parse(text)
        try:
            supplied = portable_metadata.from_document(parsed)
            # Extraction quality and tool versions cannot be supplied by a document.
            metadata |= {
                k: v for k, v in supplied.items() if k not in extracted["metadata"]
            }
        except (ValueError, TypeError, RecursionError):
            metadata["metadata_error"] = "Invalid octopus-wiki metadata"
        if parsed.error and existing is not None and existing["id"] == doc_id:
            if not previous_metadata.get("frontmatter_error") or previous_metadata.get("frontmatter_retained_from"):
                for name in ("title", "description", "type", "status", "resource", "uid",
                             "generated", "x_wiki", "sources", "verified", "tags", "aliases", "doc_role"):
                    if name in previous_metadata:
                        metadata[name] = previous_metadata[name]
                metadata["frontmatter_retained_from"] = previous_metadata.get("frontmatter_retained_from") or {
                    "doc": doc_id, "revision": existing["revision"],
                }
        projection = parsed.metadata(metadata)
        if parsed.error and metadata.get("frontmatter_retained_from"):
            projection["doc_role"] = metadata.get("doc_role", "unknown")
        metadata |= projection
        kind = document_kind(relative, metadata)
        uids.observe(db, doc_id, metadata)
        title = metadata.get("title") or parsed.title(path.stem)
        db.execute(
            """INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET path=excluded.path,revision=excluded.revision,
                title=excluded.title,kind=excluded.kind,text=excluded.text,pages=excluded.pages,
                quality=excluded.quality,metadata=excluded.metadata,signature=excluded.signature""",
            (
                doc_id,
                relative,
                digest,
                title,
                kind,
                text,
                json.dumps(extracted["pages"]),
                extracted["quality"],
                json.dumps(metadata, ensure_ascii=False),
                signature,
            ),
        )
        row = self._index_navigation(db, doc_id, metadata, parsed)
        from . import materials

        materials.index(db, row, raw)
        db.execute("UPDATE index_state SET epoch=epoch+1 WHERE singleton=1")
        if finalize:
            catalog.finish(db)
        return db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()

    @vault_read
    def refresh(self) -> None:
        from . import materials
        from .history import WikiHistory

        self.invalidate_idle_clean()
        if not self.root.is_dir() or self.root.is_symlink():
            raise WikiError("Vault unavailable; existing index retained", 503)
        _, restore_pending = WikiHistory(self).recover_restores()
        # Receipt must commit independently before any application transaction.
        queued = self.pending_changes()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.apply_lifecycle(db, queued.lifecycle)
            # Replace this derived directory cache only with a complete scan.
            # Any walk/watch failure rolls back together with index changes.
            db.execute("DELETE FROM watch_directories")
            found = set()
            if self.events.mode == "inotify":
                self.events.error = None
            for directory, dirs, files in os.walk(self.root, followlinks=False, onerror=enumeration_error):
                self.events.watch(Path(directory))
                db.execute("INSERT OR IGNORE INTO watch_directories VALUES(?)", (Path(directory).relative_to(self.root).as_posix(),))
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if not d.startswith(".") and not (Path(directory) / d).is_symlink()
                )
                for name in sorted(files):
                    path = Path(directory) / name
                    if (
                        name.startswith(".")
                        or path.is_symlink()
                        or path.suffix.lower() not in SUPPORTED
                    ):
                        continue
                    relative = path.relative_to(self.root).as_posix()
                    if self.observed_path(relative) is None:
                        continue
                    found.add(relative)
                    stat = path.stat()
                    old = db.execute(
                        """SELECT d.signature,n.version,p.revision,p.ownership,coalesce(m.regions,''),
                        NOT EXISTS(SELECT 1 FROM search_sections s WHERE s.doc_id=d.id) OR EXISTS(
                            SELECT 1 FROM search_sections s LEFT JOIN search_fts f ON f.rowid=s.id
                            WHERE s.doc_id=d.id AND f.rowid IS NULL),
                        json_extract(d.metadata,'$.format_version'),json_extract(d.metadata,'$.html_body_version'),
                        o.state,json_extract(d.metadata,'$.pipeline_version') FROM documents d
                        LEFT JOIN search_documents n ON n.doc_id=d.id LEFT JOIN raw_materials p ON p.doc_id=d.id
                        LEFT JOIN managed_notes m ON m.path=d.path LEFT JOIN material_origins o ON o.doc_id=d.id
                        WHERE d.path=?""", (relative,)
                    ).fetchone()
                    if (relative in queued.written or old is None or old[0] != f"{stat.st_mtime_ns}:{stat.st_size}:v3"
                            or old[1] != search_index.VERSION or old[5]
                            or not extraction_rules.current(relative, {"format_version": old[6],
                                "html_body_version": old[7], "pipeline_version": old[9]})
                            or (not asset_reason(relative) and (old[2] is None or old[3] != materials.ownership(old[4], old[8])))):
                        try:
                            self._index(db, relative, finalize=False)
                        except RestorePublicationPending:
                            continue
            # Discover moves before detaching missing paths. This also covers
            # missing files when only the durable ledger survived a rebuild.
            for row in db.execute("SELECT path FROM document_identities WHERE path IS NOT NULL").fetchall():
                observed = self.observed_path(row["path"])
                if observed is None or not observed.is_file() or any(part.startswith(".") for part in PurePosixPath(row["path"]).parts):
                    self.detach_path(db, row["path"])
            for row in db.execute("SELECT path FROM documents").fetchall():
                if row["path"] not in found:
                    self._remove_projection(db, row["path"])
            catalog.finish(db)
            db.execute("UPDATE index_state SET checked_at=?,error=NULL WHERE singleton=1", (datetime.now(UTC).isoformat(),))
            if self.events.journal is not None:
                self.events.journal.mark_applied(db, queued.receipts)
        self.acknowledge_changes()
        self.events.needs_reconciliation = bool(self.events.error)
        if not restore_pending and not self.events.has_pending_work():
            self._idle_clean_db_stat = self._db_stat()
            self._idle_clean = True

    def rebuild_search(self) -> None:
        """Rebuild only derived chapters/FTS, retaining all durable ledgers."""
        from .history import WikiHistory

        with WikiHistory(self).locked():
            self.refresh()
            with self.connect() as db:
                blocked = [row[0] for row in db.execute(
                    "SELECT path FROM documents WHERE json_extract(metadata,'$.resource_error') IS NOT NULL ORDER BY path LIMIT 5")]
            if blocked:
                raise WikiError("Search rebuild retained existing indexes; split oversized documents first: " + ", ".join(blocked), 409)
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DROP TRIGGER IF EXISTS search_section_delete")
                db.execute("DROP TRIGGER IF EXISTS search_document_delete")
                for name in ("search_fts", "search_sections", "search_documents"):
                    db.execute(f"DROP TABLE IF EXISTS {name}")
                search_index.initialize(db)
            self.refresh()

    def require_indexed(self, db, path):
        """A published revision is complete only after usable extraction and FTS."""
        row = self._index(db, path)
        if row["quality"] == "error":
            raise WikiError("Published text awaits index recovery: " + json.loads(row["metadata"]).get("error", "Extraction failed"), 503)
        if not search_index.current(db, row) or not db.execute(
            "SELECT 1 FROM search_sections WHERE doc_id=? LIMIT 1", (row["id"],)
        ).fetchone():
            raise WikiError("Published text awaits chapter index recovery", 503)
        return row

    def indexed_metadata(self, row, *, db=None):
        """Navigation metadata only; current evidence is read separately."""
        native = json.loads(row["metadata"])
        native.pop("html_anchors", None)
        if "managed_metadata" in row.keys():
            supplied = json.loads(row["managed_metadata"] or "{}")
        else:
            with self.connect() if db is None else contextlib.nullcontext(db) as connection:
                managed = connection.execute("SELECT metadata FROM managed_notes WHERE path=?", (row["path"],)).fetchone()
            supplied = json.loads(managed[0]) if managed else {}
        merged = native | supplied
        for field in ("tags", "aliases"):
            if field in native or field in supplied:
                merged[field] = list(dict.fromkeys([*native.get(field, []), *supplied.get(field, [])]))
        return merged

    def public(self, row: sqlite3.Row, *, raw: bytes | None = None, db: sqlite3.Connection | None = None) -> dict[str, Any]:
        metadata = json.loads(row["metadata"])
        metadata.pop("html_anchors", None)
        from .sections import managed_metadata

        if metadata.get("resource_error"):
            raise DocumentTooLarge(row["path"])
        if raw is None:
            raw = b"" if Path(row["path"]).suffix.lower() == ".pdf" else read_document_bytes(self.path(row["path"]), label=row["path"])
        elif Path(row["path"]).suffix.lower() != ".pdf":
            require_document_bytes(raw, row["path"])
        managed, stale = managed_metadata(self, row["path"], raw, db=db)
        native_fields = {field: metadata.get(field, []) for field in ("tags", "aliases")}
        metadata |= managed
        for field, original in native_fields.items():
            if original or field in managed:
                metadata[field] = list(dict.fromkeys([*original, *managed.get(field, [])]))
        with self.connect() if db is None else contextlib.nullcontext(db) as db:
            refs = catalog.dependencies(db, row["id"])
            metadata["source_refs"] = refs
            observations: dict[str, tuple[str | None, str | None, bool]] = {}
            for ref in refs:
                source_id = ref.get("doc") or ""
                # A missing durable ID must stay missing; a reused path is not its source.
                identified = bool(re.fullmatch(r"[0-9a-f]{32}", source_id))
                source = db.execute(
                    "SELECT path FROM documents WHERE "
                    + ("id=?" if identified else "path=?"),
                    (source_id if identified else source_id or ref.get("path"),),
                ).fetchone()
                current = None
                unreadable = False
                if source:
                    # Equal size and mtime do not establish a text revision.
                    # Share one live observation across repeated occurrences.
                    path = source["path"]
                    if path not in observations:
                        try:
                            file = self.path(path)
                            if file.suffix.lower() == ".pdf":
                                observed = file.stat(follow_symlinks=False)
                                if not stat.S_ISREG(observed.st_mode):
                                    raise WikiError("The source is not a regular file", 409)
                                digest = stat_revision(observed)
                            else:
                                data, observed = read_regular_document(file, label=path)
                                if observation_stamp(observed) != observation_stamp(file.stat(follow_symlinks=False)):
                                    raise WikiError("The source changed while reading", 409)
                                digest = revision(data)
                            observations[path] = digest, None, False
                        except DocumentTooLarge:
                            observations[path] = None, "document_too_large", True
                        except (FileNotFoundError, NotADirectoryError):
                            observations[path] = None, None, False
                        except (OSError, WikiError):
                            observations[path] = None, None, True
                    current, resource_error, unreadable = observations[path]
                    ref.pop("resource_error", None)
                    if resource_error:
                        ref["resource_error"] = resource_error
                    ref["path"] = source["path"]
                    for original in metadata.get("sources", []):
                        if original.get("doc") == source_id:
                            original["path"] = source["path"]
                if ref.get("resource_error"):
                    ref["status"], current = "version_unknown", None
                elif unreadable and ref["status"] not in {"external", "unknown"}:
                    ref["status"] = "version_unknown"
                elif current != ref["current_revision"] and ref["status"] not in {"external", "unknown"}:
                    checked = source_confirmations.reviewed_revision(ref.get("revision"), ref)
                    if current is None:
                        ref["status"] = "missing"
                    elif not checked or checked == current or not is_maintainable_text(ref["path"]):
                        # Nothing in the retained projection proves that these
                        # live bytes have usable extraction under current rules.
                        ref["status"] = "version_unknown"
                    else:
                        ref["status"] = "changed"
                ref["current_revision"] = current
                if source_confirmations.is_stale(ref):
                    stale = True
        return {
            k: row[k] for k in ("id", "path", "revision", "title", "kind", "quality")
        } | {
            "metadata": metadata,
            "pages": json.loads(row["pages"]),
            "stale": stale,
            "characters": len(row["text"]),
        }

    def navigation(self, row, *, db=None):
        """Index-only projection; it does not grant a content read receipt."""
        with self.connect() if db is None else contextlib.nullcontext(db) as connection:
            refs = catalog.dependencies(connection, row["id"])
        metadata = self.indexed_metadata(row, db=db)
        return {key: row[key] for key in ("id", "path", "revision", "title", "kind", "quality")} | {
            "metadata": metadata | {"source_refs": refs},
            "pages": json.loads(row["pages"]), "characters": len(row["text"]),
            "stale": bool(metadata.get("resource_error")) or any(source_confirmations.is_stale(ref) for ref in refs),
            "freshness": "indexed",
        }

    @vault_read
    def search(
        self,
        query: str,
        limit: int = 12,
        offset: int = 0,
        kind: str | None = None,
        include_assets: bool = False,
        directory: str | None = None,
        intent: str | None = None,
        view: str = "full",
        cursor: str | None = None,
        *, model_response: bool = False,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 50 or offset < 0 or len(query) > 1000:
            raise WikiError("Invalid search pagination or query length", 422)
        if not query.strip():
            raise WikiError("Search query is required")
        if directory:
            self.path(directory.rstrip("/"))
        from .retrieval import search

        try:
            return search(self, query, limit, offset, kind, include_assets, directory, intent, view, cursor, model_response)
        except sqlite3.DatabaseError as exc:
            raise WikiError(f"Chapter search failed; rebuild derived search index: {exc}", 503) from exc

    @vault_read
    def documents(
        self,
        *,
        kind=None,
        quality=None,
        source=None,
        offset=0,
        limit=30,
        include_assets=False,
        directory=None,
        view="full",
        cursor=None,
        model_response=False,
    ):
        if offset < 0 or not 1 <= limit <= 100:
            raise WikiError("Invalid document pagination", 422)
        if view not in {"full", "compact"}:
            raise WikiError("Unknown document view", 422)
        if directory:
            self.path(directory.rstrip("/"))
        from .read_response import COMPACT_ERROR_LIMIT, compact_index
        from .retrieval import compact, continuation, pagination

        with self.connect() as db:
            db.execute("BEGIN")
            offset, epoch, fingerprint = pagination(self, cursor, offset, {"kind": kind, "quality": quality, "source": source, "assets": include_assets, "directory": directory, "view": view, "query_contract": MARKDOWN_QUERY_CONTRACT}, db=db)
            filters, arguments = [MARKDOWN_SQL], []
            if not include_assets and kind != "asset":
                filters.append("d.kind<>'asset'")
            if directory:
                # substr treats '%' and '_' as literal directory characters.
                prefix = directory.rstrip("/") + "/"
                filters.append("substr(d.path,1,?)=?")
                arguments.extend([len(prefix), prefix])
            for column, value in (("kind", kind), ("quality", quality)):
                if value:
                    filters.append(f"d.{column}=?")
                    arguments.append(value)
            if source:
                # Managed sources override native sources, as public() does.
                # Resolve stable IDs to their current path for renamed sources.
                filters.append("EXISTS(SELECT 1 FROM wiki_edges e LEFT JOIN documents src ON src.id=e.target_doc WHERE e.source_doc=d.id AND e.relation='derived_from' AND (e.target_doc=? OR src.path=? OR e.resource=?))")
                arguments.extend([source, source, source])
            relation = " FROM documents d LEFT JOIN managed_notes m ON m.path=d.path"
            predicate = " WHERE " + " AND ".join(filters) if filters else ""
            total = db.execute("SELECT count(*)" + relation + predicate, arguments).fetchone()[0]
            columns = "d.id,d.path,d.title,d.revision,d.metadata" if view == "compact" else "d.*"
            rows = db.execute(
                "SELECT " + columns + ",m.metadata AS managed_metadata" + relation + predicate + " ORDER BY d.title,d.path LIMIT ? OFFSET ?",
                [*arguments, limit, offset],
            ).fetchall()
            items = [compact(self, row) if view == "compact" else self.navigation(row, db=db) for row in rows]
            state = self._index_state(db, error_limit=COMPACT_ERROR_LIMIT if view == "compact" else None)

        result = {
            "items": items,
            "total": total,
            "next_offset": offset + limit if offset + limit < total else None,
            "next_cursor": continuation(offset + limit if offset + limit < total else None, epoch, fingerprint),
            "view": view,
            **(compact_index(state) if view == "compact" else state),
        }
        if model_response:
            from .model_response import page

            return page(items, result, offset, total, lambda following: continuation(following, epoch, fingerprint))
        return result

    @vault_read
    def index_errors(self, user_id, *, limit=100, cursor=None):
        from .index_state import error_page

        return error_page(self, user_id, limit, cursor)

    @vault_read
    def graph(self, doc, offset=0, limit=100, cursor=None, *, model_response=False):
        if offset < 0 or not 1 <= limit <= 100:
            raise WikiError("Invalid graph pagination", 422)
        center = self.read(doc, length=1, index_error_limit=0)
        return catalog.graph(self, center["id"], offset, limit, cursor, model_response=model_response)

    def read(
        self,
        doc: str,
        *,
        start: int = 0,
        length: int = 16000,
        expected_revision: str | None = None,
        expected_text_revision: str | None = None,
        page: int | None = None,
        location: str | None = None,
        index_error_limit: int | None = None,
    ) -> dict[str, Any]:
        snapshot = self.read_snapshot(
            doc, start=start, length=length, expected_revision=expected_revision, page=page, location=location,
            expected_text_revision=expected_text_revision,
            index_error_limit=index_error_limit,
        )
        return dict(snapshot.document)

    @vault_read
    def read_snapshot(
        self,
        doc: str,
        *,
        start: int = 0,
        length: int = 16000,
        expected_revision: str | None = None,
        expected_text_revision: str | None = None,
        page: int | None = None,
        location: str | None = None,
        index_error_limit: int | None = None,
    ) -> _DocumentRead:
        """Keep the public range, raw and extracted coordinates in one value."""
        if start < 0 or not 1 <= length <= 24000 or (page is not None and page < 1):
            raise WikiError("Invalid read range", 422)
        if location is not None and page is not None:
            raise WikiError("A source location cannot be combined with a page", 422)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            identity = self.resolve_identity(doc, db=db)
            if identity is not None and identity[1] is None:
                raise WikiError("Document not found", 404)
            relative = identity[1] if identity else doc
            file = self.path(relative)
            if not file.is_file() or file.suffix.lower() not in SUPPORTED:
                if not self.root.is_dir():
                    raise WikiError("Vault unavailable; existing index retained", 503)
                raise WikiError("Document not found", 404)
            raw = b"" if file.suffix.lower() == ".pdf" else read_document_bytes(file, label=relative)
            row = self._index(db, relative, raw=raw)
            metadata = json.loads(row["metadata"])
            if metadata.get("resource_error"):
                raise DocumentTooLarge(relative)
            if identity is not None and row["id"] != identity["id"]:
                raise WikiError("Document identity changed during read", 409)
            version = self.text_version(row, metadata)
            check_read_version(version, expected_revision, expected_text_revision, start=start, location=location)
            document = self.public(row, raw=raw, db=db) | version
            text = row["text"]
            page_end = len(text)
            page_offset = 0
            if page is not None:
                pages = json.loads(row["pages"])
                if page < 1 or page > len(pages):
                    raise WikiError("PDF page not found", 404)
                selected = pages[page - 1]
                page_offset = selected["start"]
                start += selected["start"]
                page_end = selected["end"]
            if location is not None and read_status(document) != "ok":
                start = end = page_end = 0
                location = None
            elif location is not None:
                from .reading import window

                start, end, page_end = window(text, start, length, location)
            else:
                start = min(start, page_end)
                end = min(page_end, start + length)
            lines = LineCoordinates(text)
            document |= {
                "content": text[start:end],
                "page": page,
                "start": start - page_offset,
                "end": end - page_offset,
                "next_start": end - page_offset if end < page_end else None,
                "line_start": lines.line(start),
                "line_end": lines.line(end),
                "freshness": "live", **self._index_state(db=db, error_limit=index_error_limit),
                **({"source_location": location} if location is not None else {}),
            }
            try:
                original_text = raw.decode("utf-8")
            except UnicodeError:
                original_text = None
            return _DocumentRead(MappingProxyType(document), raw, text, original_text, lines, page_offset,
                                 source_confirmations.extraction(relative, metadata))

    def text_version(self, row, metadata):
        """Bind positions to the indexed extraction, before managed metadata is merged."""
        version = {key: row[key] for key in ("id", "path", "revision")}
        if row["quality"] not in {"error", "excluded"}:
            inputs = [self.vault_id, self.registration_generation, *version.values(),
                      *extraction_rules.versions(row["path"], metadata)]
            version["text_revision"] = revision(json.dumps(inputs).encode())
        return version

    def resolve_identity(self, doc, *, db=None):
        with self.connect() if db is None else contextlib.nullcontext(db) as connection:
            alias = connection.execute("SELECT doc_id FROM uid_aliases WHERE uid=?", (doc.casefold(),)).fetchone()
            identifier = alias[0] if alias else doc
            return connection.execute(f"""SELECT i.id,CASE WHEN {_PUBLISHED_BINDING} THEN i.path END AS path
                FROM document_identities i WHERE i.id=?""", (identifier,)).fetchone() or connection.execute(
                f"SELECT i.id,i.path FROM document_identities i WHERE i.path=? AND {_PUBLISHED_BINDING}", (doc,)
            ).fetchone()
