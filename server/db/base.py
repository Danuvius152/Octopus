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


class ConfigurationGuard(NamedTuple):
    """Recheck database grants under BEGIN IMMEDIATE and runtime evidence at COMMIT."""

    check: Callable[[], None]
    authorize: Callable[[Transaction], Awaitable[None]] | None = None
    lock_deadline: float | None = None


class DatabaseBusy(TimeoutError):
    """The transaction could not acquire ownership and ran no domain SQL."""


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

    @contextmanager
    def waiting(self, deadline: asyncio.Timeout) -> Iterator[None]:
        if self.closed:
            raise DatabaseLockAdmissionClosed()
        started = None
        if self._wait_budget is not None:
            # A serial drain shares its remaining budget only across lock
            # acquisitions. The transaction has a separate SQL deadline.
            started = asyncio.get_running_loop().time()
            limit = started + max(0, self._wait_budget)
            current = deadline.when()
            if current is None or limit < current:
                deadline.reschedule(limit)
        self._waits.add(deadline)
        try:
            yield
        finally:
            self._waits.remove(deadline)
            if started is not None:
                assert self._wait_budget is not None
                self._wait_budget -= asyncio.get_running_loop().time() - started

    def close(self) -> None:
        self.closed = True
        for deadline in self._waits:
            if not deadline.expired():
                deadline.reschedule(0)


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
        # Agent defaults, live session overrides and request capture share
        # this short boundary across all managers using this database.
        self.configuration_lock = asyncio.Lock()
        self._agent_memory_lock = asyncio.Lock()
        self._write_owner: asyncio.Task[Any] | None = None
        # Work that has to unwind before the connection goes away; see
        # `add_close_hook`.
        self._close_hooks: list[Callable[[], Awaitable[object]]] = []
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

    @asynccontextmanager
    async def transaction(self, *, write: bool = True, timeout: float = 5.0,
                          lock_timeout: float | None = None,
                          lock_admission: DatabaseLockAdmission | None = None,
                          before_begin: Callable[[], None] | None = None,
                          before_commit: Callable[[], None] | None = None) -> AsyncIterator[Transaction]:
        """Own BEGIN, SQL, cursors and commit/rollback under one total deadline.

        Helpers receive this transaction explicitly. A public operation cannot
        recursively enter another public operation on the same connection.
        An explicit lock timeout or observer admission bounds the lock wait
        separately. Acquiring the lock starts the normal storage deadline.
        A synchronous before_begin guard rechecks external facts after the
        lock wait and before SQLite takes transaction ownership.
        A before_commit guard can refuse the commit without failing storage.
        """
        self.health.require_healthy()
        if self._write_owner is asyncio.current_task():
            raise RuntimeError("Nested database operation; pass the current transaction to its SQL helper")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        lock_deadline = deadline if lock_timeout is None else loop.time() + lock_timeout
        lock_wait = asyncio.timeout_at(lock_deadline)
        try:
            async with lock_wait:
                with lock_admission.waiting(lock_wait) if lock_admission is not None else nullcontext():
                    await self._write_lock.acquire()
                    if lock_admission is not None and lock_admission.closed:
                        self._write_lock.release()
                        raise DatabaseLockAdmissionClosed()
        except TimeoutError as error:
            if lock_admission is not None:
                if lock_admission.closed:
                    raise DatabaseLockAdmissionClosed() from error
                if lock_admission.exhausted:
                    raise DatabaseLockAdmissionClosed("Database lock-wait budget exhausted") from error
            raise DatabaseBusy("Timed out waiting for the database transaction lock") from error
        try:
            if lock_timeout is not None or lock_admission is not None:
                deadline = loop.time() + timeout
            async with asyncio.timeout_at(deadline):
                self.health.require_healthy()
                await self._ensure_connected()
                # Check external preconditions after the writer wait, outside SQLite.
                if before_begin is not None:
                    before_begin()
                self._write_owner = asyncio.current_task()
                tx = Transaction(self.conn, self.health, deadline)
                tx.blocked_app_writers = self.blocked_app_writers
                try:
                    await tx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                except sqlite3.OperationalError as error:
                    if (getattr(error, "sqlite_errorcode", 0) & 255) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} and not self.conn.in_transaction:
                        raise DatabaseBusy("SQLite did not grant transaction ownership") from error
                    self.health.fail(error)
                except BaseException as error:
                    self.health.fail(error)
                try:
                    yield tx
                    changes = []
                    if tx.tool_agents or tx.tool_installations or tx.tool_kinds or tx.tool_users:
                        for grant in tuple(self.tool_grants):
                            if grant.affected(tx):
                                changes.append((grant, await grant.read(tx)))
                except BaseException as error:
                    storage_failure = isinstance(error, (OSError, sqlite3.DatabaseError)) and not isinstance(error, sqlite3.IntegrityError)
                    if storage_failure:
                        self.health.fail(error)
                    try:
                        await tx.finish()
                        await tx._wait(self.conn.rollback())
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
        async with asyncio.timeout_at(deadline):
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
                    tx = Transaction(self.conn, self.health, deadline)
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
        for position, row_id in enumerate([*ordered_ids, *rest], start=1):
            await tx.execute(
                f"UPDATE {table} SET pin_order = ? WHERE id = ?{scope}",
                (position, row_id, *params),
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
        self._close_hooks.append(hook)

    async def close(self, *, timeout: float = 5.0) -> None:
        """Drain registered owners, then retire the connection once."""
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
        for hook in reversed(tuple(self._close_hooks)):
            try:
                await hook()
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
