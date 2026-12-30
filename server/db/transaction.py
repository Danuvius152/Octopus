"""SQL for one short runtime-database operation; the Database owns its lifetime."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from threading import Event
from typing import Any

import aiosqlite

from ..service_health import ServiceHealth


class OptionalReadBudgetExceeded(RuntimeError):
    """An optional read stopped before the transaction's hard deadline."""


class TransactionCursor:
    """A cursor's driver work has the same owner and deadline as its SQL."""

    def __init__(self, owner: Transaction, cursor: aiosqlite.Cursor):
        self._owner = owner
        self._cursor = cursor
        self._closed = False

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    async def fetchone(self):
        return await self._owner._wait(self._cursor.fetchone())

    async def fetchall(self):
        return await self._owner._wait(self._cursor.fetchall())

    async def fetchmany(self, size: int):
        return await self._owner._wait(self._cursor.fetchmany(size))

    async def close(self) -> None:
        if not self._closed:
            await self._owner._wait(self._cursor.close())
            self._closed = True


@dataclass
class CommitReceipt:
    """Keep SQLite's acknowledgement when delayed cancellation loses the caller's result."""

    confirmed: bool = False


class Transaction:
    def __init__(self, connection: aiosqlite.Connection, health: ServiceHealth, timer: asyncio.Timeout):
        self._connection = connection
        self._health = health
        self._timer = timer
        self._cursors: list[TransactionCursor] = []
        self.cancelled: asyncio.CancelledError | None = None
        self.receipt: CommitReceipt | None = None
        self.tool_agents: set[str] = set()
        self.blocked_app_writers: set[str] = set()
        self.tool_installations: set[str] = set()
        self.tool_kinds: set[str] = set()
        self.tool_users: set[str] = set()
        self.revocations: set[Event] = set()

    @property
    def _deadline(self) -> float:
        deadline = self._timer.when()
        assert deadline is not None
        return deadline

    async def _wait[T](self, operation: Awaitable[T]) -> T:
        # Cancelling a waiter must not discard the driver's acknowledgment.
        # Use the owner's active deadline for both admission and SQL. A
        # stuck worker then enters fatal instead of ordinary close.
        if asyncio.get_running_loop().time() >= self._deadline:
            self._health.fail(TimeoutError("Database operation exceeded its total deadline"))
        driver = asyncio.ensure_future(operation)
        while True:
            try:
                return await asyncio.shield(driver)
            except OSError as error:
                # Only the driver owns this failure. A file read by the
                # transaction's caller can instead be unwound by rollback.
                raise sqlite3.DatabaseError("Database driver I/O failed") from error
            except asyncio.CancelledError as error:
                if driver.cancelled() or asyncio.get_running_loop().time() >= self._deadline:
                    self._health.fail(error)
                if self.cancelled is None:
                    self.cancelled = error

    async def execute(self, sql: str, parameters: Iterable[Any] = ()) -> TransactionCursor:
        raw = await self._wait(self._connection.execute(sql, parameters))
        cursor = TransactionCursor(self, raw)
        self._cursors.append(cursor)
        return cursor

    @asynccontextmanager
    async def optional_read(self, seconds: float) -> AsyncIterator[Callable[[], int]]:
        remaining = self._deadline - asyncio.get_running_loop().time()
        if remaining <= 0.2:
            raise OptionalReadBudgetExceeded()
        end = time.monotonic() + min(seconds, remaining / 2)

        def expired() -> int:
            return int(time.monotonic() >= end)

        await self._wait(self._connection.set_progress_handler(expired, 1000))
        try:
            yield expired
        except aiosqlite.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT and expired():
                raise OptionalReadBudgetExceeded() from None
            raise
        finally:
            # sqlite3 accepts None to remove the callback.
            await self._wait(self._connection.set_progress_handler(None, 0))  # type: ignore[arg-type]

    async def fetch_one(self, sql: str, parameters: Iterable[Any] = ()):
        cursor = await self.execute(sql, parameters)
        return await cursor.fetchone()

    async def execute_many(self, sql: str, parameters: Iterable[Iterable[Any]]) -> None:
        raw = await self._wait(self._connection.executemany(sql, parameters))
        self._cursors.append(TransactionCursor(self, raw))

    async def execute_statements(self, sql_statements: Iterable[str]) -> None:
        """Execute static DDL/DML statements in one worker-thread hop inside this transaction."""
        batch = tuple(sql_statements)
        if not batch:
            return
        if "execute" in self._connection.__dict__:
            for statement in batch:
                await self.execute(statement)
            return

        def run_batch() -> None:
            raw = self._connection._conn
            assert raw is not None
            for statement in batch:
                raw.execute(statement)

        await self._wait(self._connection._execute(run_batch))

    async def fetch_all(self, sql: str, parameters: Iterable[Any] = ()):
        cursor = await self.execute(sql, parameters)
        return await cursor.fetchall()

    async def rollback(self) -> None:
        # sqlite3.rollback() is a no-op outside a transaction. That cannot
        # establish whether the original write was committed or rolled back.
        if not self._connection.in_transaction:
            raise sqlite3.DatabaseError("Transaction ended before rollback")
        await self._wait(self._connection.rollback())
        if self._connection.in_transaction:
            raise sqlite3.DatabaseError("Rollback left an active transaction")

    async def commit(self, before_commit: Callable[[], None] | None) -> Exception | None:
        if before_commit is None:
            await self._wait(self._connection.commit())
            if self.receipt is not None:
                self.receipt.confirmed = True
            return None

        async def guarded_commit() -> Exception | None:
            try:
                before_commit()
            except Exception as error:
                return error
            # aiosqlite queues COMMIT before its first suspension. Check in
            # this same task, since _wait schedules the operation separately.
            await self._connection.commit()
            return None

        refusal = await self._wait(guarded_commit())
        if refusal is not None:
            await self.rollback()
        elif self.receipt is not None:
            self.receipt.confirmed = True
        return refusal

    async def finish(self) -> None:
        # In particular, RETURNING must be exhausted and closed before COMMIT.
        for cursor in self._cursors:
            if not cursor._closed:
                await cursor.fetchall()
                await cursor.close()
        self._cursors.clear()
