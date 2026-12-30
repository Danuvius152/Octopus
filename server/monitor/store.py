"""The metrics store: a separate SQLite file, written without blocking a turn.

Separate from `octopus.db` deliberately (polish-2026-09.md §9 G2). That file is
already ~83 MB of product data with no retention policy, and metrics are
high-frequency and disposable: keeping them apart means they can be pruned on
their own schedule, deleted outright without touching session history, and a
defect in collection cannot corrupt anything a user cares about.

The original administrator reports use two shapes. Account usage and
original request outcomes have separate identities and typed tables.

- `events` — one row per thing that happened, with dimensions
  (kind, session, agent, backend, error_code). This is what "which connector
  keeps failing" and "p95 turn latency by backend" are asked of, and both are
  SQL questions, which is why the store is SQL rather than a step-series.
- `samples` — one row per periodic gauge reading (memory, process counts, WAL
  size). Time and value, no dimensions beyond a label.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

import aiosqlite

from ..aio import complete_cleanup
from ..usage import ObservationUnit, UsageGroup

logger = logging.getLogger(__name__)

# The sink is bounded and lossy on purpose. A monitor that can stall a turn, or
# grow without limit when the writer falls behind, is worse than no monitor.
_QUEUE_MAX = 4096
_BATCH_MAX = 256
_WRITE_INTERVAL_SECONDS = 1.0

_TIMESTAMPS = {
    "events": "ts", "samples": "ts",
    "usage_observations": "completed_at", "request_outcomes": "completed_at",
}

_SCHEMA = """
BEGIN;
CREATE TABLE IF NOT EXISTS store_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    schema_version INTEGER NOT NULL,
    enabled_at REAL NOT NULL,
    pruned_before REAL
) STRICT;

CREATE TABLE IF NOT EXISTS events (
    ts          REAL NOT NULL,
    kind        TEXT NOT NULL,
    session_id  TEXT,
    agent_id    TEXT,
    backend     TEXT,
    duration_ms REAL,
    ok          INTEGER,
    error_code  TEXT,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events(kind, ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, ts);
CREATE UNIQUE INDEX IF NOT EXISTS idx_codex_response_identity ON events(
    kind, json_extract(detail, '$.native_thread_id'),
    json_extract(detail, '$.native_turn_id'), json_extract(detail, '$.response_id')
) WHERE kind = 'codex_response';
CREATE UNIQUE INDEX IF NOT EXISTS idx_codex_turn_latency_identity ON events(
    kind, json_extract(detail, '$.native_thread_id'), json_extract(detail, '$.native_turn_id')
) WHERE kind = 'codex_turn_latency';
CREATE UNIQUE INDEX IF NOT EXISTS idx_codex_run_identity ON events(
    kind, json_extract(detail, '$.run_lease_id')
) WHERE kind = 'codex_run';
CREATE UNIQUE INDEX IF NOT EXISTS idx_codex_usage_snapshot_identity ON events(
    kind, json_extract(detail, '$.run_lease_id'), json_extract(detail, '$.native_thread_id'),
    json_extract(detail, '$.native_turn_id')
) WHERE kind = 'codex_native_usage';
CREATE UNIQUE INDEX IF NOT EXISTS idx_codex_steer_identity ON events(
    kind, json_extract(detail, '$.run_lease_id'), json_extract(detail, '$.input_id')
) WHERE kind = 'codex_steer';

CREATE TABLE IF NOT EXISTS samples (
    ts     REAL NOT NULL,
    metric TEXT NOT NULL,
    value  REAL NOT NULL,
    labels TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_metric_ts ON samples(metric, ts);

CREATE TABLE IF NOT EXISTS usage_observations (
    source_identity TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    agent_id TEXT,
    backend TEXT NOT NULL,
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    completed_at REAL NOT NULL,
    unit TEXT NOT NULL,
    scope TEXT,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    cache_write_5m_tokens INTEGER,
    cache_write_1h_tokens INTEGER,
    reasoning_tokens INTEGER,
    response_ms REAL,
    first_output_ms REAL,
    turn_ms REAL,
    service_tier TEXT,
    pricing_status TEXT NOT NULL,
    cost_nanousd INTEGER,
    catalog_version TEXT,
    price_source TEXT,
    unpriced_reason TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS idx_usage_user_time ON usage_observations(user_id, completed_at);
CREATE INDEX IF NOT EXISTS idx_usage_time ON usage_observations(completed_at);

CREATE TABLE IF NOT EXISTS request_outcomes (
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    backend TEXT,
    completed_at REAL NOT NULL,
    outcome TEXT NOT NULL,
    duration_ms REAL,
    time_basis TEXT NOT NULL,
    failure_kind TEXT,
    UNIQUE(session_id, request_id)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_outcomes_time ON request_outcomes(completed_at);
CREATE INDEX IF NOT EXISTS idx_outcomes_failure_time ON request_outcomes(completed_at) WHERE outcome='failure';
"""


@dataclass
class Event:
    kind: str
    ts: float = field(default_factory=time.time)
    session_id: str | None = None
    agent_id: str | None = None
    backend: str | None = None
    duration_ms: float | None = None
    ok: bool | None = None
    error_code: str | None = None
    detail: dict[str, Any] | None = None


@dataclass
class Sample:
    metric: str
    value: float
    ts: float = field(default_factory=time.time)
    labels: dict[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class UsageObservation:
    source_identity: str
    user_id: str
    agent_id: str | None
    backend: str
    session_id: str
    request_id: str
    attempt_id: str
    completed_at: float
    unit: ObservationUnit
    scope: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    reasoning_tokens: int | None = None
    response_ms: float | None = None
    first_output_ms: float | None = None
    turn_ms: float | None = None
    service_tier: str | None = None
    pricing_status: Literal["exact", "standard_estimate", "unpriced"] = "unpriced"
    cost_nanousd: int | None = None
    catalog_version: str | None = None
    price_source: str | None = None
    unpriced_reason: str | None = None


type FailureKind = Literal["timeout", "preparation", "authentication", "unclassified"]


@dataclass(frozen=True, kw_only=True)
class RequestOutcome:
    session_id: str
    request_id: str
    backend: str | None
    completed_at: float
    outcome: Literal["success", "failure", "interrupted", "record_failed", "not_executed", "unconfirmed"]
    duration_ms: float | None = None
    time_basis: Literal["selected", "observed"] = "selected"
    failure_kind: FailureKind | None = None


type Record = Event | UsageObservation | UsageGroup[UsageObservation] | RequestOutcome


def _insert(table: str, row: type[UsageObservation | RequestOutcome], identity: str) -> str:
    names = [f.name for f in fields(row)]
    params = ", ".join(f":{name}" for name in names)
    return (f"INSERT INTO {table} ({', '.join(names)}) VALUES ({params}) "
            f"ON CONFLICT({identity}) DO NOTHING")


_INSERT_USAGE = _insert("usage_observations", UsageObservation, "source_identity")
_INSERT_OUTCOME = _insert("request_outcomes", RequestOutcome, "session_id, request_id")


@dataclass(frozen=True)
class MetricsSnapshot:
    conn: aiosqlite.Connection
    as_of: float
    enabled_at: float | None
    available_from: float


def _retention_seconds(days: int) -> int:
    if type(days) is not int or days <= 0:
        raise ValueError("Metrics retention must be a positive number of days")
    return days * 86400


class _InvalidBoundary(ValueError):
    """Only invalid clock boundaries may suspend pruning without aborting the transaction."""


async def _boundaries(conn: aiosqlite.Connection, now: float) -> tuple[float | None, float | None]:
    rows = await conn.execute_fetchall("SELECT enabled_at, pruned_before FROM store_meta")
    if not rows:
        return None, None
    (enabled, pruned), = rows
    for name, value in (("enabled_at", enabled), ("pruned_before", pruned)):
        if value is not None and (not math.isfinite(value) or value > now):
            raise _InvalidBoundary(f"Invalid metrics {name}={value} at {now}")
    return enabled, pruned


@asynccontextmanager
async def read_snapshot(path: str | Path, retention_days: int) -> AsyncIterator[MetricsSnapshot]:
    """One committed WAL snapshot, including the last successful retention sweep.

    Filter at the connection boundary so that every aggregation, including
    legacy reports, respects a shorter retention period before the next sweep.
    """
    retention = _retention_seconds(retention_days)
    uri = Path(path).expanduser().absolute().as_uri() + "?mode=ro"
    async with aiosqlite.connect(uri, uri=True) as conn:
        await conn.execute("BEGIN")
        tables = {row[0] for row in await conn.execute_fetchall(
            "SELECT name FROM sqlite_schema WHERE type='table'"
        )}
        now = time.time()
        cutoff = now - retention
        enabled = None
        if "store_meta" in tables:
            enabled, pruned = await _boundaries(conn, now)
            if pruned is not None:
                cutoff = max(cutoff, pruned)
        for table, timestamp in _TIMESTAMPS.items():
            if table in tables:
                # SQLite views cannot bind parameters. Only fixed identifiers
                # and a numeric cutoff generated here enter the view definition.
                await conn.execute(
                    f"CREATE TEMP VIEW {table} AS SELECT rowid, * FROM main.{table} "
                    f"WHERE {timestamp} >= {float(cutoff)!r}"
                )
        await conn.execute("PRAGMA query_only=ON")
        yield MetricsSnapshot(conn, now, enabled, max(cutoff, enabled) if enabled is not None else cutoff)
        await conn.commit()


def _process_started_at() -> float:
    try:
        # Field 22 follows the parenthesized command name (field 2).
        ticks = int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
        uptime = time.clock_gettime(time.CLOCK_BOOTTIME)
        return time.time() - uptime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, AttributeError, ValueError, IndexError):
        return time.time()  # best available start on hosts without procfs


@dataclass
class CollectionHealth:
    started_at: float = field(default_factory=_process_started_at)
    dropped: int = 0
    last_drop_at: float | None = None
    failed_batches: int = 0
    last_failure_at: float | None = None
    uncertain_commits: int = 0
    sample_timeouts: int = 0
    last_timeout_at: float | None = None


class MetricsStore:
    """Bounded in-memory queue in front of a batched SQLite writer.

    `record` must be callable from anywhere — inside a turn, inside an event
    parser, inside a middleware — so it does no I/O, takes no lock, and cannot
    raise into its caller. Under sustained backpressure it drops the OLDEST
    entries: recent data answers "what is happening", which is what this exists
    for, and a deque with a maxlen gives that for free.
    """

    def __init__(self, db_path: str, retention_days: int = 30) -> None:
        self._db_path = db_path
        self._retention_seconds = _retention_seconds(retention_days)
        self._events: deque[Record] = deque(maxlen=_QUEUE_MAX)
        self._samples: deque[Sample] = deque(maxlen=_QUEUE_MAX)
        self._conn: aiosqlite.Connection | None = None
        self._writer: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._stopping = asyncio.Event()
        self.health = CollectionHealth()
        self.latest_samples: tuple[Sample, ...] | None = None

    @property
    def dropped(self) -> int:
        return self.health.dropped

    @property
    def available(self) -> bool:
        return self._conn is not None

    # ---------------------------------------------------------------- recording

    def record(self, event: Record) -> None:
        """Never blocks, never raises. Both matter: this is called from the turn
        path, and a metrics bug must not be able to fail a user's request."""
        if not self.available or self._stopping.is_set():
            return
        try:
            if len(self._events) == self._events.maxlen:
                self.health.dropped += 1
                self.health.last_drop_at = time.time()
            self._events.append(event)
        except Exception:  # pragma: no cover - defensive by design
            # The one place in the codebase where catching broadly is correct:
            # the alternative is letting telemetry break the thing it measures.
            logger.debug("metrics event dropped", exc_info=True)

    def sample(self, sample: Sample) -> None:
        if not self.available or self._stopping.is_set():
            return
        try:
            if len(self._samples) == self._samples.maxlen:
                self.health.dropped += 1
                self.health.last_drop_at = time.time()
            self._samples.append(sample)
        except Exception:  # pragma: no cover - defensive by design
            logger.debug("metrics sample dropped", exc_info=True)

    # ------------------------------------------------------------------ lifecycle

    async def initialize(self) -> None:
        """Commit schema and coverage even when clock skew suspends the startup sweep."""
        async with self._lock:
            self._conn = conn = await aiosqlite.connect(Path(self._db_path).expanduser())
            try:
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.execute("PRAGMA busy_timeout=5000")
                await conn.execute("PRAGMA synchronous=NORMAL")
                # executescript commits a previous transaction, so BEGIN lives
                # in the script and the marker commits with the schema.
                await conn.executescript(_SCHEMA)
                await conn.execute(
                    "INSERT INTO store_meta(id, schema_version, enabled_at) VALUES (1, 1, ?) "
                    "ON CONFLICT(id) DO NOTHING", (time.time(),),
                )
                if list(await conn.execute_fetchall("SELECT schema_version FROM store_meta")) != [(1,)]:
                    raise ValueError("Unsupported metrics schema")
                columns = await conn.execute_fetchall("PRAGMA table_info(request_outcomes)")
                if not any(column[1] == "failure_kind" for column in columns):
                    await conn.execute("ALTER TABLE request_outcomes ADD COLUMN failure_kind TEXT")
                await self._prune_locked(conn)
                await complete_cleanup(conn.commit())
            except BaseException:
                await complete_cleanup(self._abort_initialization())
                raise

    async def _abort_initialization(self) -> None:
        try:
            await self.conn.rollback()
        finally:
            await self._disconnect()

    def start(self) -> None:
        if self.available and self._writer is None:
            self._writer = asyncio.create_task(self._writer_loop())

    async def stop(self) -> None:
        self._stopping.set()
        await complete_cleanup(self._finish())

    async def _finish(self) -> None:
        if self._writer:
            await self._writer
            self._writer = None
        async with self._lock:
            while self.available and (self._events or self._samples):
                # A confirmed rollback consumes the batch but leaves the writer usable.
                await self._drain_locked()
            await self._disconnect()

    async def _disconnect(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                logger.warning("metrics connection close failed", exc_info=True)

    async def _writer_loop(self) -> None:
        while self.available and not self._stopping.is_set():
            try:
                await asyncio.wait_for(self._stopping.wait(), _WRITE_INTERVAL_SECONDS)
            except TimeoutError:
                await self.drain()

    async def _recover(self, *, batch: bool, committing: bool) -> None:
        # aiosqlite may still execute a cancelled operation. Rollback runs
        # behind it on the same worker and must finish before releasing the lock.
        if committing:
            self.health.uncertain_commits += 1
            logger.warning("metrics commit result unknown, retiring writer")
        elif batch:
            self.health.failed_batches += 1
            self.health.last_failure_at = time.time()
        try:
            await self.conn.rollback()
        except (Exception, asyncio.CancelledError):
            logger.warning("metrics rollback failed", exc_info=True)
            await self._disconnect()
        else:
            if committing:
                await self._disconnect()

    async def _commit(self, *, batch: bool) -> None:
        try:
            await self.conn.commit()
        except BaseException:
            await self._recover(batch=batch, committing=True)
            raise

    @asynccontextmanager
    async def _transaction(self, *, batch: bool) -> AsyncIterator[aiosqlite.Connection]:
        """Caller holds the connection lock, including during recovery."""
        try:
            await self.conn.execute("BEGIN")
            yield self.conn
        except BaseException:
            await complete_cleanup(self._recover(batch=batch, committing=False))
            raise
        # Once submitted, commit owns the outcome. An interrupted waiter
        # propagates cancellation only after the original operation settles.
        await complete_cleanup(self._commit(batch=batch))

    async def drain(self) -> int:
        """Flush what is queued. Returns entries processed, including replays."""
        async with self._lock:
            return await self._drain_locked()

    @staticmethod
    async def _insert_group(conn: aiosqlite.Connection, group: UsageGroup[UsageObservation]) -> None:
        # All members share a prefix ending after the closed JSON array.
        # Seek once on the unique index under the writer transaction. A
        # replay with different clocks, scope or models cannot add siblings.
        prefix = json.dumps(group.identity) + ":"
        async with conn.execute(
            "SELECT source_identity FROM usage_observations WHERE source_identity >= ? "
            "ORDER BY source_identity LIMIT 1", (prefix,),
        ) as cursor:
            first = await cursor.fetchone()
            if first and first[0].startswith(prefix):
                return
        await conn.executemany(_INSERT_USAGE, [
            {**vars(item), "source_identity": prefix + item.source_identity} for item in group.items
        ])

    async def _drain_locked(self) -> int:
        if not self.available:
            return 0
        records = [self._events.popleft() for _ in range(min(len(self._events), _BATCH_MAX))]
        samples = [self._samples.popleft() for _ in range(min(len(self._samples), _BATCH_MAX))]
        if not records and not samples:
            return 0
        try:
            async with self._transaction(batch=True) as conn:
                events = [row for row in records if isinstance(row, Event)]
                usage = [vars(row) for row in records if isinstance(row, UsageObservation)]
                outcomes = [vars(row) for row in records if isinstance(row, RequestOutcome)]
                if events:
                    await conn.executemany(
                        "INSERT INTO events (ts, kind, session_id, agent_id, backend, "
                        "duration_ms, ok, error_code, detail) VALUES (?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT DO UPDATE SET ts=excluded.ts, detail=excluded.detail "
                        "WHERE excluded.kind='codex_native_usage'",
                        [
                            (e.ts, e.kind, e.session_id, e.agent_id, e.backend,
                             e.duration_ms,
                             None if e.ok is None else int(e.ok),
                             e.error_code,
                             json.dumps(e.detail) if e.detail else None)
                            for e in events
                        ],
                    )
                if usage:
                    await conn.executemany(_INSERT_USAGE, usage)
                for group in records:
                    if isinstance(group, UsageGroup):
                        await self._insert_group(conn, group)
                if outcomes:
                    await conn.executemany(_INSERT_OUTCOME, outcomes)
                if samples:
                    await conn.executemany(
                        "INSERT INTO samples (ts, metric, value, labels) VALUES (?,?,?,?)",
                        [
                            (s.ts, s.metric, s.value,
                             json.dumps(s.labels) if s.labels else None)
                            for s in samples
                        ],
                    )
        except Exception:
            logger.warning("metrics batch write could not be confirmed", exc_info=True)
            return 0
        return len(records) + len(samples)

    async def prune(self) -> int:
        """Drop anything past the retention window. Returns rows removed."""
        async with self._lock:
            if not self.available:
                return 0
            async with self._transaction(batch=False) as conn:
                removed = await self._prune_locked(conn)
        if removed:
            logger.info("metrics pruned %d rows before the retained interval", removed)
        return removed

    async def _prune_locked(self, conn: aiosqlite.Connection) -> int:
        now = time.time()
        try:
            await _boundaries(conn, now)
        except _InvalidBoundary as error:
            logger.warning("Skipping metrics pruning: %s", error)
            return 0
        cutoff = now - self._retention_seconds
        await conn.execute(
            "UPDATE store_meta SET pruned_before=? WHERE pruned_before IS NULL OR pruned_before < ?",
            (cutoff, cutoff),
        )
        removed = 0
        for table, timestamp in _TIMESTAMPS.items():
            cur = await conn.execute(
                f"DELETE FROM {table} WHERE {timestamp} < (SELECT pruned_before FROM store_meta)"
            )
            removed += cur.rowcount or 0
        return removed

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "MetricsStore not initialized"
        return self._conn
