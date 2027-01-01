"""Synchronous Wiki authority connections and narrowly scoped file effects."""

import contextlib
import io
import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from ..service_health import ServiceHealth
from ..service_health import file_effect as file_effect


def open_lock_file(path: Path) -> io.BufferedRandom:
    """Open a Wiki lock file without following symlinks."""
    def _opener(file: str, flags: int) -> int:
        return os.open(file, flags | os.O_NOFOLLOW, 0o666)

    return open(path, "a+b", opener=_opener)


def is_busy_error(error: sqlite3.Error) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    primary = code & 0xFF if isinstance(code, int) else None
    return primary in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def check_error(error: sqlite3.Error, db: sqlite3.Connection, health: ServiceHealth) -> None:
    """Classify before a protocol boundary converts SQLite errors to WikiError."""
    if isinstance(error, sqlite3.IntegrityError):
        return
    code = getattr(error, "sqlite_errorcode", None)
    primary = code & 0xFF if isinstance(code, int) else None
    if primary in {sqlite3.SQLITE_ERROR, sqlite3.SQLITE_SCHEMA, sqlite3.SQLITE_TOOBIG,
                   sqlite3.SQLITE_MISMATCH, sqlite3.SQLITE_RANGE}:
        return
    if is_busy_error(error) and not db.in_transaction:
        return
    health.fail(error)


@contextlib.contextmanager
def connect(path: Path, health: ServiceHealth, *, write: bool = True,
            create: bool = False, timeout: float = 30) -> Iterator[sqlite3.Connection]:
    """Return the original connection; success includes confirmed end and close.

    BEGIN remains with the existing SQL owner. Only an explicit creation owner
    may use mode=rwc; ordinary reopen and schema migration use mode=rw.
    """
    health.require_healthy()
    if create and not write:
        raise ValueError("A read-only Wiki connection cannot create a ledger")
    try:
        mode = "rwc" if create else "rw" if write else "ro"
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode,
                             uri=True, timeout=timeout)
    except BaseException as error:
        if not (isinstance(error, sqlite3.Error) and is_busy_error(error)):
            health.fail(error)
        raise
    try:
        try:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("PRAGMA synchronous=EXTRA")
                if db.execute("PRAGMA synchronous").fetchone()[0] != 3:
                    raise RuntimeError("Wiki SQLite connection did not confirm synchronous=EXTRA")
            db.execute("PRAGMA recursive_triggers=ON")
        except BaseException as error:
            # These connection-local PRAGMAs have no business effects. A
            # refused schema read may use the same confirmed end as body errors.
            if not (isinstance(error, sqlite3.Error) and is_busy_error(error)
                    and not db.in_transaction):
                health.fail(error)
            raise
        yield db
    except BaseException as error:
        # A mode=ro snapshot may have begun before its first read was
        # refused. It cannot contain writes. Still require rollback and close.
        if isinstance(error, sqlite3.Error) and (write or not is_busy_error(error)):
            check_error(error, db, health)
        try:
            db.rollback()
        except BaseException as failure:
            health.fail(failure)
        raise
    else:
        try:
            db.commit()
        except BaseException as failure:
            health.fail(failure)
    finally:
        try:
            db.close()
        except BaseException as failure:
            health.fail(failure)


@contextlib.contextmanager
def wiki_connection(path: Path, health: ServiceHealth, *, write: bool = True,
                    create: bool = False) -> Iterator[sqlite3.Connection]:
    """Expose contention to Wiki callers only after confirmed connection end."""
    from .store import WikiDatabaseBusy

    try:
        with connect(path, health, write=write, create=create) as db:
            yield db
    except sqlite3.OperationalError as error:
        if is_busy_error(error) and health.cause is None:
            raise WikiDatabaseBusy(f"Wiki database is busy; retry: {error}", 503) from error
        raise
