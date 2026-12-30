from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import weakref
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field
from threading import Event
from typing import Any, NamedTuple

import aiosqlite

from ..account_baseline import require_account_database
from ..application_resources import installation_writer_runtime
from ..expiry import is_expired
from ..runtime_record_reads import (
    runtime_acp_command_delta,
    runtime_relation_keys,
    runtime_scope_overlap,
    runtime_tool_update_valid,
)
from ..service_health import ServiceHealth
from ..session_operations import is_compact_submission
from .projection import RecordProjection
from .schema import initialize_main_storage, require_current_main_format
from .tool_grants import ToolGrant
from .transaction import Transaction

logger = logging.getLogger(__name__)

_BEGIN_RETRY_SECONDS = .02


@dataclass(eq=False)
class AccountAccess:
    """One in-flight external effect. Only the account writer can revoke it."""

    user_id: str
    token_hash: str | None = field(repr=False)
    expires_at: str | None = None
    revoked: Event = field(default_factory=Event)

    def current(self) -> bool:
        return not self.revoked.is_set() and not is_expired(self.expires_at)


class ConfigurationGuard(NamedTuple):
    """Recheck database grants under BEGIN IMMEDIATE and runtime evidence at COMMIT."""

    check: Callable[[], None]
    authorize: Callable[[Transaction], Awaitable[None]] | None = None
    lock_deadline: float | None = None


class DatabaseBusy(TimeoutError):
    """No transaction was acquired and no domain SQL ran."""


class DatabaseAdmissionExpired(TimeoutError):
    """BEGIN succeeded too late and was rolled back before any domain SQL."""


class DatabaseLockAdmissionClosed(RuntimeError):
    """The observer was retired before taking transaction ownership."""


class DatabaseLockAdmission:
    """Let an observer owner interrupt lock waits without cancelling acquired SQL."""

    def __init__(self, *, wait_budget: float | None = None) -> None:
        self.closed = False
        self._wait_budget = wait_budget
        self._waits: set[asyncio.Timeout] = set()

    @property
    def exhausted(self) -> bool:
        return self._wait_budget is not None and self._wait_budget <= 0

    def lock_timeout(self, explicit: float | None, default: float) -> float:
        if self._wait_budget is None:
            return default if explicit is None else explicit
        return self._wait_budget if explicit is None else min(explicit, self._wait_budget)

    @contextmanager
    def waiting(self, deadline: asyncio.Timeout) -> Iterator[None]:
        if self.closed:
            raise DatabaseLockAdmissionClosed()
        started = asyncio.get_running_loop().time()
        self._waits.add(deadline)
        try:
            yield
        finally:
            self._waits.remove(deadline)
            self.charge_wait(asyncio.get_running_loop().time() - started)

    def close(self) -> None:
        self.closed = True
        for deadline in self._waits:
            if not deadline.expired():
                deadline.reschedule(0)

    def charge_wait(self, elapsed: float) -> None:
        if self._wait_budget is not None:
            self._wait_budget -= elapsed


class DatabaseBase:
    """Connection, transactions and format preparation — everything the domain
    mixins stand on.

    Separate from them so the lifecycle has one home: opening the file, the
    pragmas, the short transaction boundary, and the current storage format. A mixin inherits
    this rather than declaring the attributes it borrows, which keeps the type
    checker honest about what it may touch.
    """

    # Complete SELECTs and field mappings share one explicit declaration.
    # Conversion remains local to the domain; partial queries stay independent.

    def _row_to_application(self, row: Sequence[Any]) -> dict[str, Any]:
        record = self._APPLICATION_COLS.read(row)
        record.update(archived=bool(record["archived"]), pinned=bool(record["pinned"]))
        record["deletion"] = json.loads(record["deletion"]) if record["deletion"] else None
        return record

    def _row_to_bg_task(self, row: sqlite3.Row) -> dict[str, Any]:
        record = self._BG_TASK_COLS.read(row)
        record.update(stdout=record["stdout"] or "", stderr=record["stderr"] or "", truncated=bool(record["truncated"]))
        return record

    def _row_to_connector(self, row: sqlite3.Row) -> dict[str, Any]:
        record = self._CONNECTOR_COLS.read(row)
        try:
            record["scopes"] = json.loads(record["scopes"]) if record["scopes"] else []
        except (json.JSONDecodeError, TypeError):
            record["scopes"] = []
        record.update(enable_by_default=bool(record["enable_by_default"]), needs_reconnect=bool(record["needs_reconnect"]))
        return record


    # Column lists and canned SQL shared by the domain mixins.
    #
    # They live on the base rather than each mixin because several genuinely
    # cross domains. Deleting a session clears background tasks
    # and application threads, so sessions needs those column lists too.
    _CREDENTIAL_COLS = RecordProjection(
        ("id", "c.id"), ("backend", "c.backend"), ("label", "c.label"), ("auth_type", "c.auth_type"),
        ("secret_encrypted", "s.secret_encrypted"), ("created_at", "c.created_at"), ("status", "c.status"),
        ("token_expires_at", "c.token_expires_at"), ("needs_reconnect", "c.needs_reconnect"),
        ("last_refresh_error_code", "c.last_refresh_error_code"), ("user_id", "c.user_id"),
    )
    _CONNECTOR_COLS = RecordProjection(
        "id", "kind", "label", "auth_type", "external_account_id", "scopes", "enable_by_default",
        "needs_reconnect", "token_expires_at", "last_refresh_error_code", "created_at", "user_id",
    )
    _CUSTOM_COLS = RecordProjection(
        "kind", "display_name", "authorize_url", "token_url", "scopes", "pkce", "api_base", "created_at", "updated_at",
    )
    _AGENT_COLS = RecordProjection(
        *((name, f"a.{name}") for name in (
            "id", "name", "description", "avatar", "system_prompt", "model", "credential_id", "mcp_servers",
            "tool_allow", "tool_deny", "is_system", "archived", "created_at", "updated_at", "backend", "subagents",
            "pinned", "pin_order", "user_id", "reasoning_effort", "service_tier", "context_settings_revision",
            "deletion_pending",
        )),
        ("active_session_count", "(SELECT COUNT(*) FROM sessions s WHERE s.agent_id = a.id AND s.archived = 0)"),
    )
    _BG_TASK_COLS = RecordProjection(
        "id", "session_id", "command", "description", "working_dir", "status", "exit_code", "stdout", "stderr",
        "truncated", "started_at", "completed_at", "idle_timeout_seconds", "timeout_seconds", "stop_reason", "work_id", "knowledge_context",
        "delivery_disposition", "delivery_error",
    )
    _APPLICATION_COLS = RecordProjection(
        "id", "name", "description", "icon", "icon_src", "agent_id", "session_id", "app_dir", "entrypoint", "status", "error",
        "archived", "created_at", "updated_at", "last_built_at", "pinned", "pin_order", "user_id", "deletion",
    )

    # The position after every existing one, for a row being pinned now: it
    # lands at the bottom of the sidebar. A subquery rather than a Python
    # read-then-write so the value is computed inside the statement that
    # uses it. `{table}` is always a literal from this module.
    _NEXT_PIN_ORDER = "(SELECT COALESCE(MAX(pin_order), 0) + 1 FROM {table})"

    def __init__(self, db_path: str, *, health: ServiceHealth | None = None) -> None:
        self._db_path = db_path
        self.blocked_app_writers: set[str] = set()
        self.retired_app_inputs: set[str] = set()
        self.installation_runtime = installation_writer_runtime(db_path)
        self.health = health if health is not None else ServiceHealth()
        self._conn: aiosqlite.Connection | None = None
        self._closed: bool = False
        self._close_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self.tool_grants: weakref.WeakSet[ToolGrant] = weakref.WeakSet()
        self.account_access: weakref.WeakSet[AccountAccess] = weakref.WeakSet()
        # Agent defaults, live session overrides and request capture share
        # this short boundary across all managers using this database.
        self.configuration_lock = asyncio.Lock()
        self._agent_memory_lock = asyncio.Lock()
        self._write_owner: asyncio.Task[Any] | None = None
        # Work that has to unwind before the connection goes away; see
        # `add_close_hook`.
        self._close_hooks: list[Callable[[float], Awaitable[object]]] = []
        self._session_delete_hooks: list[Callable[[str], None]] = []
        self._pending_unbinds: dict[tuple[str, str], tuple[bool, list[dict[str, Any]]]] = {}

    def owns_connection(self, connection: aiosqlite.Connection) -> bool:
        return not self._closed and self._conn is connection and self.health.cause is None

    async def permits_tool(self, grant: ToolGrant, namespace: str, installation_id: str | None, tool: str,
                           *, rejection_receipt: bool = False) -> bool:
        # SQLite can have committed while its acknowledgement is still in
        # flight. Order entry after publication, without running tools here.
        async with self._write_lock:
            return grant.permits(namespace, installation_id, tool, rejection_receipt=rejection_receipt)

    def drain_blockers(self) -> tuple[str, ...]:
        if self._conn is None or self._write_owner or self._write_lock.locked() or self._agent_memory_lock.locked() or self.configuration_lock.locked():
            return ("writer or exclusive operation",)
        return ()

    @asynccontextmanager
    async def configuration_write(self, guard: ConfigurationGuard | None) -> AsyncIterator[Transaction]:
        # Bound admission separately. Once COMMIT is queued, keep its acknowledgement
        # under the database deadline even if the caller's authority has since expired.
        lock_timeout = None
        if guard is not None and guard.lock_deadline is not None:
            lock_timeout = guard.lock_deadline - asyncio.get_running_loop().time()
            if lock_timeout <= 0:
                raise DatabaseBusy("The operation deadline passed before database admission")
        async with self.transaction(write=True, lock_timeout=lock_timeout, before_commit=guard.check if guard else None) as tx:
            if guard is not None and guard.authorize is not None:
                await guard.authorize(tx)
            yield tx

    async def _try_begin(self, write: bool, check: Callable[[], BaseException | None]) -> tuple[BaseException | None, int]:
        """One shielded driver attempt. Restore the handler before any retry or refusal."""
        connection = self.conn
        original = 0
        if write:
            [(original,)] = await connection.execute_fetchall("PRAGMA busy_timeout")
            if original:
                await connection.execute_fetchall("PRAGMA busy_timeout=0")
        try:
            # No suspension between checking the physical directory and
            # queuing BEGIN. Preparing the busy handler can itself yield.
            refusal = check()
            if refusal is not None:
                return refusal, 0
            try:
                cursor = await connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) & 255
                if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or connection.in_transaction:
                    raise
                busy = DatabaseBusy("SQLite did not grant transaction ownership")
                busy.__cause__ = error
                return busy, original if code == sqlite3.SQLITE_BUSY else 0
            await cursor.close()
            return None, 0
        finally:
            if original:
                await connection.execute_fetchall(f"PRAGMA busy_timeout={original}")

    async def _begin(self, tx: Transaction, timer: asyncio.Timeout, write: bool, limit: float,
                     timeout: float, total_deadline: float | None, admission: DatabaseLockAdmission | None,
                     before_begin: Callable[[], None] | None) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        # Leave 10% (10–250 ms) for the driver's reply on a shared deadline.
        reserve = min(.25, max(.01, timeout / 10))
        if total_deadline is not None:
            limit = min(limit, total_deadline - reserve)
        # Expiry in backoff or PRAGMA preparation supplies no new BEGIN
        # result. Keep the last confirmed refusal, including its SQLite cause.
        last_refusal: BaseException | None = None

        def check() -> BaseException | None:
            if tx.cancelled is not None:
                return tx.cancelled
            if before_begin is not None:
                # No driver operation is outstanding during this synchronous
                # guard. A refusal can outlast admission, but restoring the
                # connection must still have a bounded acknowledgement.
                timer.reschedule(None)
                try:
                    before_begin()
                except (Exception, asyncio.CancelledError) as refusal:
                    return refusal
                finally:
                    now = loop.time()
                    if total_deadline is not None and now < limit:
                        timer.reschedule(total_deadline)
                    else:
                        timer.reschedule(now + timeout)
            if admission is not None and admission.closed:
                return DatabaseLockAdmissionClosed()
            if loop.time() >= limit:
                return last_refusal or DatabaseBusy("Database admission deadline passed before BEGIN")
            return None

        while True:
            if admission is not None and admission.closed:
                raise DatabaseLockAdmissionClosed()
            now = loop.time()
            if now >= limit or timeout <= reserve:
                raise last_refusal or DatabaseBusy("Insufficient time to start a transaction")
            timer.reschedule(total_deadline if total_deadline is not None else now + timeout)
            try:
                denied, retry_ms = await tx._wait(self._try_begin(write, check))
            except BaseException as error:
                self.health.fail(error)
            if denied is None:
                return
            timer.reschedule(None)
            if tx.cancelled is not None:
                raise tx.cancelled
            if admission is not None and admission.closed:
                raise DatabaseLockAdmissionClosed()
            limit = min(limit, started + retry_ms / 1000)
            if limit - loop.time() <= _BEGIN_RETRY_SECONDS:
                raise denied
            last_refusal = denied
            await asyncio.sleep(_BEGIN_RETRY_SECONDS)

    @asynccontextmanager
    async def transaction(self, *, write: bool = True, timeout: float = 5.0,
                          lock_timeout: float | None = None,
                          lock_admission: DatabaseLockAdmission | None = None,
                          before_begin: Callable[[], None] | None = None,
                          before_commit: Callable[[], None] | None = None) -> AsyncIterator[Transaction]:
        """Own BEGIN, SQL, cursors and commit/rollback under a total deadline by default.

        Helpers receive this transaction explicitly. A public operation cannot
        recursively enter another public operation on the same connection.
        An explicit lock timeout or observer admission bounds the lock wait
        through BEGIN. In that case, each driver attempt has a hard timeout
        and the full SQL deadline starts after confirmed acquisition.
        A synchronous before_begin guard rechecks external facts after the
        lock wait and before SQLite takes transaction ownership.
        A before_commit guard can refuse the commit without failing storage.
        """
        self.health.require_healthy()
        if self._write_owner is asyncio.current_task():
            raise RuntimeError("Nested database operation; pass the current transaction to its SQL helper")
        loop = asyncio.get_running_loop()
        if lock_admission is not None:
            lock_timeout = lock_admission.lock_timeout(lock_timeout, timeout)
        lock_limit = loop.time() + (timeout if lock_timeout is None else lock_timeout)
        total_deadline = lock_limit if lock_timeout is None else None
        lock_wait = asyncio.timeout_at(lock_limit)
        try:
            async with lock_wait:
                with lock_admission.waiting(lock_wait) if lock_admission is not None else nullcontext():
                    await self._write_lock.acquire()
        except TimeoutError as error:
            if lock_admission is not None:
                if lock_admission.closed:
                    raise DatabaseLockAdmissionClosed() from error
                if lock_admission.exhausted:
                    raise DatabaseLockAdmissionClosed("Database lock-wait budget exhausted") from error
            raise DatabaseBusy("Timed out waiting for the database transaction lock") from error
        try:
            self.health.require_healthy()
            await self._ensure_connected()
            if lock_admission is not None and lock_admission.exhausted:
                raise DatabaseLockAdmissionClosed("Database lock-wait budget exhausted")
            self._write_owner = asyncio.current_task()
            async with asyncio.timeout(None) as timer:
                tx = Transaction(self.conn, self.health, timer)
                tx.blocked_app_writers = self.blocked_app_writers
                started = loop.time()
                try:
                    await self._begin(tx, timer, write, lock_limit, timeout, total_deadline, lock_admission, before_begin)
                finally:
                    if lock_admission is not None:
                        lock_admission.charge_wait(loop.time() - started)
                if total_deadline is None:
                    # Only a separately budgeted admission starts a fresh SQL deadline.
                    timer.reschedule(loop.time() + timeout)
                try:
                    # A late success owns a real transaction. Retire it via
                    # the ordinary rollback path before releasing the connection.
                    if tx.cancelled is not None:
                        raise tx.cancelled
                    if lock_admission is not None and lock_admission.closed:
                        raise DatabaseLockAdmissionClosed()
                    if loop.time() >= lock_limit:
                        raise DatabaseAdmissionExpired("Database admission expired during BEGIN")
                    yield tx
                    changes = []
                    if tx.tool_agents or tx.tool_installations or tx.tool_kinds or tx.tool_users:
                        for grant in tuple(self.tool_grants):
                            if grant.affected(tx):
                                changes.append((grant, await grant.read(tx)))
                except BaseException as error:
                    if isinstance(error, sqlite3.DatabaseError) and not isinstance(error, sqlite3.IntegrityError):
                        self.health.fail(error)
                    try:
                        await tx.finish()
                        await tx.rollback()
                    except BaseException as failure:
                        self.health.fail(failure)
                    raise
                else:
                    publishing = tuple(grant for grant, selection in changes if selection != grant.current)
                    try:
                        try:
                            await tx.finish()
                            # Workers outside this database must see the fence
                            # before COMMIT and until the new grant is published.
                            for grant in publishing:
                                grant.invalidate_pending_entries()
                            for signal in tx.revocations:
                                signal.set()
                            refusal = await tx.commit(before_commit)
                        except BaseException as failure:
                            self.health.fail(failure)
                        if refusal is not None:
                            raise refusal
                        for grant, selection in changes:
                            grant.committed(selection)
                        if tx.cancelled is not None:
                            raise tx.cancelled
                    finally:
                        for grant in publishing:
                            grant.finish_publication()
        finally:
            self._write_owner = None
            self._write_lock.release()

    async def inspect(self) -> None:
        """Check retained storage before creating a key or opening its writer."""
        self.health.require_healthy()
        await asyncio.to_thread(require_current_main_format, self._db_path)
        await asyncio.to_thread(require_account_database, self._db_path)

    async def initialize(self, *, timeout: float = 15.0) -> None:
        """Own startup SQL under one deadline, before any public operation."""
        from .sessions import prepare_message_insert

        self.health.require_healthy()
        if self._conn is not None or self._closed:
            raise RuntimeError("A Database can only be initialized once")
        deadline = asyncio.get_running_loop().time() + timeout
        async with asyncio.timeout_at(deadline) as timer:
            async with self._write_lock:
                self._write_owner = asyncio.current_task()
                try:
                    await self.inspect()
                    self._conn = await aiosqlite.connect(self._db_path)
                    mode = await self.conn.execute("PRAGMA journal_mode=WAL")
                    mode_value = await mode.fetchone()
                    if mode_value is None or mode_value[0].lower() != ("memory" if self._db_path == ":memory:" else "wal"):
                        raise RuntimeError("Runtime database requires WAL journaling")
                    await mode.close()
                    await self.conn.execute("PRAGMA foreign_keys=ON")
                    await self.conn.execute("PRAGMA busy_timeout=5000")
                    await self.conn.execute("PRAGMA synchronous=FULL")
                    durability = await self.conn.execute("PRAGMA synchronous")
                    durability_value = await durability.fetchone()
                    if durability_value is None or durability_value[0] != 2:
                        raise RuntimeError("Runtime database requires synchronous=FULL")
                    await durability.close()
                    tx = Transaction(self.conn, self.health, timer)
                    await tx._wait(self.conn.create_function("octopus_is_expired", 1, is_expired))
                    await tx._wait(self.conn.create_function("octopus_is_compact_submission", 1,
                                                            is_compact_submission, deterministic=True))
                    await tx._wait(self.conn.create_function("octopus_runtime_relation_keys", 5, runtime_relation_keys, deterministic=True))
                    await tx._wait(self.conn.create_function("octopus_acp_command_delta", 8, runtime_acp_command_delta, deterministic=True))
                    await tx._wait(self.conn.create_function("octopus_runtime_scope_overlap", 2,
                                                            runtime_scope_overlap, deterministic=True))
                    await tx._wait(self.conn.create_function("octopus_runtime_tool_update_valid", 2,
                                                            runtime_tool_update_valid, deterministic=True))
                    await tx.execute("BEGIN IMMEDIATE")
                    await initialize_main_storage(tx)
                    await prepare_message_insert(tx)
                    await tx.finish()
                    await tx._wait(self.conn.commit())
                    if tx.cancelled is not None:
                        raise tx.cancelled
                except BaseException as error:
                    # No producer can use a partially prepared or still-busy
                    # connection. Startup never tries online storage repair.
                    self.health.fail(error)
                finally:
                    self._write_owner = None

    async def _set_pinned(self, tx: Transaction, table: str, row_id: str, pinned: bool) -> None:
        """Pin a row to the sidebar (at the bottom) or unpin it.

        Unpinning leaves `pin_order` alone — it only means something while
        pinned, and pinning again always appends, because an item coming back
        to the sidebar is news and belongs where the eye lands last.
        """
        if pinned:
            await tx.execute(
                f"UPDATE {table} SET pinned = 1, "
                f"pin_order = {self._NEXT_PIN_ORDER.format(table=table)} "
                "WHERE id = ? AND pinned = 0",
                (row_id,),
            )
        else:
            await tx.execute(
                f"UPDATE {table} SET pinned = 0 WHERE id = ?", (row_id,)
            )

    async def _ordered_pins(
        self, tx: Transaction, table: str, *, user_id: str | None = None,
    ) -> dict[str, int | None]:
        scope = " AND user_id = ?" if user_id is not None else ""
        params = (user_id,) if user_id is not None else ()
        rows = await tx.fetch_all(
            f"SELECT id, pin_order FROM {table} WHERE pinned = 1 AND archived = 0{scope} "
            "ORDER BY pin_order, created_at, id",
            params,
        )
        return dict(rows)

    async def _reorder_pins(
        self, tx: Transaction, table: str, ordered_ids: list[str], current_ids: Iterable[str],
        *, user_id: str | None = None,
    ) -> None:
        """Lay the pinned rows out in `ordered_ids` order.

        Any pinned, live row the list doesn't name — pinned from another tab
        after this one last looked — keeps its relative order and follows
        the named ones, so a reorder never drops someone else's pin.
        """
        named = set(ordered_ids)
        rest = [row_id for row_id in current_ids if row_id not in named]
        scope = " AND user_id = ?" if user_id is not None else ""
        params = (user_id,) if user_id is not None else ()
        await tx.execute_many(
            f"UPDATE {table} SET pin_order = ? WHERE id = ?{scope}",
            [(position, row_id, *params) for position, row_id in enumerate([*ordered_ids, *rest], start=1)],
        )

    async def _ensure_connected(self) -> None:
        # A retired connection never reopens. A late consumer exits through
        # cancellation instead of creating an unowned SQLite worker thread.
        if self._closed:
            raise asyncio.CancelledError("Database is closed")
        assert self._conn is not None, "Database not initialized"

    def add_close_hook(self, hook: Callable[[], Awaitable[object]]) -> None:
        """Register work to unwind *before* this connection goes away.

        The database is the resource; whoever holds long-running work against
        it has to be given the chance to finish that work while the connection
        still answers. A turn in flight is the case this exists for: cancelled
        after the connection is gone, its own `finally` — which records and
        broadcasts — has nothing to await and nothing to cancel it, so the event
        loop stops making progress instead of failing. Cancelled *before*, it
        unwinds normally.

        Hooks run in reverse registration order, like a stack of context
        managers. A failed hook keeps the resource open and remains registered
        so a later close can confirm teardown before retiring the connection.
        """
        self._close_hooks.append(lambda _deadline: hook())

    def add_drain_hook(self, hook: Callable[[float], Awaitable[object]]) -> None:
        """Register an owner that shares this close attempt's absolute drain deadline."""
        self._close_hooks.append(hook)

    async def close(self, *, timeout: float = 5.0) -> None:
        """Share one timeout across drain hooks, then bound driver retirement separately."""
        if self._write_owner is asyncio.current_task():
            raise RuntimeError("Cannot close a database from its active transaction")
        if self._close_task is None or self._close_task.done():
            self._close_task = asyncio.create_task(self._close(timeout), name="database-close")
            self._close_task.add_done_callback(self._observe_close)
        await asyncio.shield(self._close_task)

    @staticmethod
    def _observe_close(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Database owners did not drain; connection retained for retry",
                         exc_info=(type(error), error, error.__traceback__))

    async def _close(self, timeout: float) -> None:
        """A hook failure retains the resource; an uncertain driver exit is fatal."""
        failures: list[Exception] = []
        drain_deadline = asyncio.get_running_loop().time() + timeout
        for hook in reversed(tuple(self._close_hooks)):
            try:
                await hook(drain_deadline)
            except Exception as error:
                logger.exception("Database teardown remains unconfirmed")
                failures.append(error)
            else:
                self._close_hooks.remove(hook)
        if failures:
            raise RuntimeError("Database teardown remains unconfirmed; connection kept open") from failures[0]
        # All public writes are already committed. The same lock joins an
        # in-flight transaction and prevents new work during driver close.
        deadline = asyncio.get_running_loop().time() + timeout
        async with asyncio.timeout_at(deadline):
            async with self._write_lock:
                if self._conn is None:
                    return
                self.health.require_healthy()
                self._closed = True
                for access in tuple(self.account_access):
                    access.revoked.set()
                for grant in tuple(self.tool_grants):
                    grant.committed(None)
                try:
                    await self._conn.close()
                except BaseException as error:
                    self.health.fail(error)
                self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Database not initialized"
        return self._conn

    async def _count(self, tx: Transaction, sql: str, params: tuple[Any, ...] = ()) -> int:
        """One `SELECT COUNT(*)`, as an int.

        An aggregate returns exactly one row, which is what the callers that
        used to `execute` / `fetchone` / `row[0]` were each relying on without
        saying so. Said here once, and phrased as the one thing they all want.
        """
        cursor = await tx.execute(sql, params)
        row = await cursor.fetchone()
        return int(row[0]) if row else 0
