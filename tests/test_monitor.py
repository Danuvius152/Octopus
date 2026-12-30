"""Monitoring (polish-2026-09.md §9).

The case this exists for is in the repo's own history: the Gmail connector was
unavailable for eleven consecutive days, a daily schedule failed on each of
them, and nothing counted it. So the tests that matter most are the ones that
prove a repeated failure becomes visible, and that the collector itself cannot
break the thing it measures.
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from server.monitor import Event, MetricsStore, Sample, query, sampler
from server.monitor.sampler import collect, collect_db


@pytest.fixture
async def store(tmp_path):
    s = MetricsStore(str(tmp_path / "m.db"), retention_days=30)
    await s.initialize()
    yield s
    await s.stop()


@pytest.fixture
async def conn(store):
    """A read connection over the same file, after draining."""
    await store.drain()
    c = await aiosqlite.connect(store._db_path)
    yield c
    await c.close()


class TestSinkCannotBreakTheApp:
    def test_recording_without_a_store_is_a_no_op(self):
        """Hooks sit in feature code that also runs in tests, in the CLI and in
        `octopus handoff`, none of which have a server. A hook must not care."""
        from server.monitor import record, sample, set_store

        set_store(None)
        record(Event(kind="turn"))   # must not raise
        sample(Sample("x", 1.0))

    async def test_record_never_blocks_or_raises(self, store):
        store.record(Event(kind="turn", duration_ms=5.0))
        assert len(store._events) == 1

    async def test_the_queue_is_bounded_and_drops_oldest(self, store):
        cap = store._events.maxlen
        for i in range(cap + 50):
            store.record(Event(kind="turn", detail={"i": i}))
        assert len(store._events) == cap
        assert store.dropped == 50
        assert store.health.last_drop_at >= store.health.started_at
        # Newest survived: recent data is what answers "what is happening now".
        assert store._events[-1].detail == {"i": cap + 49}

    async def test_a_write_failure_costs_data_not_the_process(self, store, monkeypatch):
        store.record(Event(kind="turn"))

        async def boom(*a, **k):
            raise RuntimeError("disk gone")

        monkeypatch.setattr(store.conn, "executemany", boom)
        assert await store.drain() == 0   # reported as nothing written, no raise


class TestPersistence:
    async def test_upgrade_request_categories_preserves_previous_observations(self, tmp_path):
        from server.monitor import RequestOutcome

        path = tmp_path / "previous.db"
        async with aiosqlite.connect(path) as db:
            await db.execute("CREATE TABLE request_outcomes(session_id TEXT NOT NULL,request_id TEXT NOT NULL,"
                             "backend TEXT,completed_at REAL NOT NULL,outcome TEXT NOT NULL,duration_ms REAL,"
                             "time_basis TEXT NOT NULL,UNIQUE(session_id,request_id)) STRICT")
            await db.execute("INSERT INTO request_outcomes VALUES ('s','old',NULL,?,'failure',NULL,'selected')",
                             (time.time(),))
            await db.execute("INSERT INTO request_outcomes VALUES ('s','expired',NULL,0,'failure',NULL,'selected')")
            await db.execute("CREATE TRIGGER block_sweep BEFORE DELETE ON request_outcomes "
                             "BEGIN SELECT RAISE(ABORT, 'sweep failed'); END")
            await db.commit()
        store = MetricsStore(str(path))
        try:
            with pytest.raises(aiosqlite.IntegrityError, match="sweep failed"):
                await store.initialize()
            async with aiosqlite.connect(path) as db:
                assert not await db.execute_fetchall(
                    "SELECT name FROM sqlite_schema WHERE name IN ('store_meta', 'idx_outcomes_failure_time')"
                )
                assert len(await db.execute_fetchall("SELECT request_id FROM request_outcomes")) == 2
                await db.execute("DROP TRIGGER block_sweep")
            await store.initialize()
            assert await store.conn.execute_fetchall(
                "SELECT 1 FROM sqlite_schema WHERE name='idx_outcomes_failure_time'"
            )
            store.record(RequestOutcome(session_id="s", request_id="new", backend="codex", completed_at=time.time(),
                                        outcome="failure", failure_kind="timeout"))
            store.record(Event(kind="turn", backend="codex"))
            await store.drain()
            assert list(await store.conn.execute_fetchall(
                "SELECT request_id,failure_kind FROM request_outcomes ORDER BY rowid"
            )) == [("old", None), ("new", "timeout")]
            assert (await query.turns(store.conn))[0]["n"] == 1
        finally:
            await store.stop()

    async def test_shutdown_drains_remaining_batches_after_rollback(self, store, conn):
        store.sample(Sample("broken", 1, labels={"invalid": object()}))
        for _ in range(256):
            store.record(Event("rolled-back"))
        store.record(Event("next"))
        await store.stop()
        assert store.health.failed_batches == 1
        assert list(await conn.execute_fetchall("SELECT kind FROM events")) == [("next",)]

    @pytest.mark.parametrize("operation", ["COMMIT", "ROLLBACK"])
    async def test_cancel_during_transaction_completion_retains_writer_ownership(
        self, store, conn, operation,
    ):
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        def block_completion(statement):
            if statement == operation and not release.is_set():
                loop.call_soon_threadsafe(entered.set)
                release.wait(5)

        await store.conn.set_trace_callback(block_completion)
        store.record(Event("first"))
        if operation == "ROLLBACK":
            store.sample(Sample("broken", 1, labels={"invalid": object()}))
        batch = asyncio.create_task(store.drain())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            batch.cancel()
            sweep = asyncio.create_task(store.prune())
            await asyncio.sleep(0)
            batch.cancel()
            assert not await conn.execute_fetchall("SELECT kind FROM events")
            assert not batch.done() and not sweep.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await batch
        await sweep
        assert store.available and store.health.uncertain_commits == 0
        assert store.health.failed_batches == int(operation == "ROLLBACK")
        store.record(Event("second"))
        await store.stop()
        assert list(await conn.execute_fetchall("SELECT kind FROM events ORDER BY rowid")) == (
            [("first",), ("second",)] if operation == "COMMIT" else [("second",)]
        )

    @pytest.mark.parametrize("fault", ["commit", "rollback"])
    async def test_uncertain_writer_is_retired_without_replaying(self, store, conn, monkeypatch, fault):
        commit = store.conn.commit

        async def lose_ack():
            if fault == "commit":
                await commit()
            raise OSError("lost transaction acknowledgement")

        monkeypatch.setattr(store.conn, fault, lose_ack)
        store.record(Event("first"))
        if fault == "rollback":
            store.sample(Sample("broken", 1, labels={"invalid": object()}))
        assert await store.drain() == 0
        assert not store.available
        for _ in range(5000):
            store.record(Event("later"))
        assert await store.drain() == await store.prune() == 0
        assert store.health.dropped == 0
        assert store.health.failed_batches == int(fault == "rollback")
        assert (store.health.last_failure_at is None) == (fault == "commit")
        assert store.health.uncertain_commits == int(fault == "commit")
        assert list(await conn.execute_fetchall("SELECT kind FROM events")) == (
            [("first",)] if fault == "commit" else []
        )

    async def test_metadata_read_failure_is_not_silenced_as_clock_skew(self, store, monkeypatch):
        async def failed_read(*args, **kwargs):
            raise ValueError("Connection closed")

        with monkeypatch.context() as patch:
            patch.setattr(store.conn, "execute_fetchall", failed_read)
            with pytest.raises(ValueError, match="Connection closed"):
                await store.prune()
        assert not store.conn.in_transaction
        store.sample(Sample("next", 1))
        assert await store.drain() == 1

    async def test_failed_prune_preserves_events_and_cutoff_on_next_commit(self, store, conn):
        before = list(await conn.execute_fetchall("SELECT pruned_before FROM store_meta"))
        expired = time.time() - 40 * 86400
        store.record(Event("expired", ts=expired))
        store.sample(Sample("expired", 1, ts=expired))
        await store.drain()
        await conn.execute("CREATE TRIGGER deny_delete BEFORE DELETE ON samples "
                           "BEGIN SELECT RAISE(ABORT, 'incomplete sweep'); END")
        with pytest.raises(aiosqlite.IntegrityError, match="incomplete sweep"):
            await store.prune()
        store.record(Event("next"))
        await store.drain()
        assert list(await conn.execute_fetchall("SELECT kind FROM events ORDER BY rowid")) == [
            ("expired",), ("next",),
        ]
        assert list(await conn.execute_fetchall("SELECT pruned_before FROM store_meta")) == before
        assert store.health.failed_batches == 0

    async def test_interrupted_upgrade_does_not_enable_metrics_until_retry(self, tmp_path):
        from server.monitor import read_snapshot

        path = tmp_path / "legacy.db"
        async with aiosqlite.connect(path) as db:
            await db.execute("CREATE TABLE samples(ts REAL, metric TEXT, value REAL, labels TEXT)")
            await db.execute("INSERT INTO samples VALUES (?, 'held_process_count', 3, NULL)", (time.time(),))
            await db.execute("CREATE TABLE request_outcomes(incompatible TEXT)")
            await db.commit()
        store = MetricsStore(str(path))
        try:
            with pytest.raises(aiosqlite.OperationalError):
                await store.initialize()
            assert not store.available
            async with read_snapshot(path, 30) as snapshot:
                assert snapshot.enabled_at is None
                assert not await snapshot.conn.execute_fetchall(
                    "SELECT name FROM sqlite_schema WHERE name IN ('store_meta', 'usage_observations')"
                )
                assert (await query.resources(snapshot.conn))[0]["latest"] == 3
            async with aiosqlite.connect(path) as db:
                await db.execute("DROP TABLE request_outcomes")
            retry_at = time.time()
            await store.initialize()
            async with read_snapshot(path, 30) as snapshot:
                assert snapshot.enabled_at >= retry_at
                assert (await query.resources(snapshot.conn))[0]["latest"] == 3
        finally:
            await store.stop()

    async def test_legacy_upgrade_retention_and_stable_read_snapshot(self, tmp_path, monkeypatch):
        from server.monitor import RequestOutcome, UsageObservation, read_snapshot

        path = tmp_path / "legacy?#.db"
        day = 86400
        start = time.time()
        async with aiosqlite.connect(path) as old:
            await old.execute("CREATE TABLE events(ts REAL, kind TEXT, session_id TEXT, agent_id TEXT, "
                              "backend TEXT, duration_ms REAL, ok INTEGER, error_code TEXT, detail TEXT)")
            await old.execute("INSERT INTO events(ts, kind) VALUES (?, 'old')", (start - 1,))
            await old.commit()
        monkeypatch.setattr(time, "time", lambda: start)
        store = MetricsStore(str(path), retention_days=3)
        await store.initialize()
        try:
            async with read_snapshot(path, 3) as snapshot:
                assert snapshot.enabled_at == start
                assert list(await snapshot.conn.execute_fetchall("SELECT kind FROM events")) == [("old",)]
                assert not await snapshot.conn.execute_fetchall("SELECT * FROM usage_observations")
                store.record(UsageObservation(source_identity="x", user_id="a", agent_id=None,
                                              session_id="s", request_id="r", attempt_id="1",
                                              backend="codex", unit="response", completed_at=start))
                store.record(RequestOutcome(session_id="s", request_id="r", backend=None,
                                            outcome="unconfirmed", completed_at=start, time_basis="observed"))
                store.sample(Sample("x", 1, ts=start))
                await store.drain()
                assert not await snapshot.conn.execute_fetchall("SELECT * FROM request_outcomes")
            monkeypatch.setattr(time, "time", lambda: start + 4 * day)
            async with read_snapshot(path, 3) as snapshot:
                assert snapshot.available_from == start + day
                assert not await snapshot.conn.execute_fetchall("SELECT * FROM usage_observations")
                assert not await snapshot.conn.execute_fetchall("SELECT * FROM request_outcomes")
                assert not await snapshot.conn.execute_fetchall("SELECT * FROM events")
            assert await store.prune() == 4
        finally:
            await store.stop()
        for reset in (False, True):
            if reset:
                path.unlink()
            store = MetricsStore(str(path))
            await store.initialize()
            try:
                if not reset:
                    store.record(RequestOutcome(session_id="s", request_id="late", backend="codex",
                                                outcome="success", completed_at=start))
                    await store.drain()
                async with read_snapshot(path, 30) as snapshot:
                    assert not await snapshot.conn.execute_fetchall("SELECT * FROM request_outcomes")
                    assert snapshot.enabled_at == (start + 4 * day if reset else start)
                    assert snapshot.available_from == (start + 4 * day if reset else start + day)
                if not reset:
                    assert await store.prune() == 1  # a late row below the persisted cutoff
            finally:
                await store.stop()

    async def test_replay_does_not_reassign_usage_or_discard_other_rows(self, store, conn):
        from server.monitor import RequestOutcome, UsageObservation

        now = time.time()
        original = UsageObservation(
            source_identity="native", user_id="alice", agent_id="alpha", backend="codex",
            session_id="s", request_id="r", attempt_id="a", completed_at=now, unit="response",
            total_tokens=20, pricing_status="exact", cost_nanousd=9_007_199_254_740_993,
            catalog_version="v1", price_source="https://example.org",
        )
        outcome = RequestOutcome(session_id="s", request_id="r", backend="codex",
                                 completed_at=now, outcome="success", duration_ms=42)
        store.record(original)
        store.record(outcome)
        await store.drain()
        store.record(replace(original, user_id="bob", agent_id="beta", completed_at=now+1,
                             catalog_version="v2", cost_nanousd=8))
        for i in range(255):
            store.record(replace(original, source_identity=str(i), cost_nanousd=1))
        await store.drain()
        store.record(replace(outcome, outcome="failure"))
        await store.drain()
        assert list(await conn.execute_fetchall(
            "SELECT user_id, agent_id, completed_at, catalog_version, COUNT(*), SUM(cost_nanousd) "
            "FROM usage_observations GROUP BY user_id, agent_id, completed_at, catalog_version"
        )) == [("alice", "alpha", now, "v1", 256, 9_007_199_254_741_248)]
        assert list(await conn.execute_fetchall("SELECT outcome FROM request_outcomes")) == [("success",)]
        assert not await conn.execute_fetchall("SELECT * FROM events")
        assert store.health.failed_batches == 0

    async def test_cancel_after_first_group_row_rolls_back_and_releases_identity(self, store, conn, monkeypatch):
        from server.monitor import UsageGroup, UsageObservation

        item = UsageObservation(source_identity="first", user_id="alice", agent_id="a", backend="claude-code",
                                session_id="s", request_id="r", attempt_id="a", completed_at=time.time(),
                                unit="result", model="first", output_tokens=8)
        key = ("claude-code", "native", "result")
        group = UsageGroup(key, (item, replace(item, source_identity="second", model="second")))
        inserted = asyncio.Event()
        write = store.conn.executemany

        async def hold_after_one(sql, rows):
            await write(sql, rows[:1])
            inserted.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(store.conn, "executemany", hold_after_one)
            store.record(group)
            batch = asyncio.create_task(store.drain())
            await asyncio.wait_for(inserted.wait(), 2)
            assert list(await store.conn.execute_fetchall("SELECT model FROM usage_observations")) == [("first",)]
            assert not await conn.execute_fetchall("SELECT model FROM usage_observations")
            batch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await batch
        assert not await conn.execute_fetchall("SELECT model FROM usage_observations")
        assert store.health.failed_batches == 1
        store.record(group)
        store.record(UsageGroup(key, (replace(item, request_id="conflict", source_identity="extra"),)))
        store.record(UsageGroup((*key, "nested"), (replace(item, request_id="next"),)))
        await store.drain()
        assert list(await conn.execute_fetchall(
            "SELECT request_id, model FROM usage_observations ORDER BY request_id, model"
        )) == [("next", "first"), ("r", "first"), ("r", "second")]

    @pytest.mark.parametrize("cancel", [False, True])
    async def test_prune_cannot_commit_part_of_a_failed_batch(self, store, conn, monkeypatch, cancel):
        store.record(Event("old", ts=time.time() - 40 * 86400))
        await store.drain()
        store.record(Event("partial"))
        store.sample(Sample("partial", 1))
        inserted, resume = asyncio.Event(), asyncio.Event()
        write = store.conn.executemany

        async def interrupted_write(*args, **kwargs):
            await write(*args, **kwargs)
            inserted.set()
            await resume.wait()
            raise OSError("interrupted batch")

        with monkeypatch.context() as patch:
            patch.setattr(store.conn, "executemany", interrupted_write)
            batch = asyncio.create_task(store.drain())
            await asyncio.wait_for(inserted.wait(), 2)
            sweep = asyncio.create_task(store.prune())
            await asyncio.sleep(0)  # let the sweep try to acquire the writer
            if cancel:
                batch.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await batch
            else:
                resume.set()
                assert await batch == 0
            assert await sweep == 1
        assert not await conn.execute_fetchall("SELECT kind FROM events")
        store.record(Event("complete"))
        store.sample(Sample("complete", 2))
        await store.drain()
        assert list(await conn.execute_fetchall("SELECT kind FROM events")) == [("complete",)]
        assert list(await conn.execute_fetchall("SELECT metric FROM samples")) == [("complete",)]
        assert store.health.failed_batches == 1
        assert store.health.last_failure_at >= store.health.started_at

    async def test_events_round_trip(self, store, conn):
        store.record(Event(kind="turn", session_id="s1", backend="codex",
                           duration_ms=12.5, ok=True, detail={"cost": 0.02}))
        await store.drain()
        cur = await conn.execute(
            "SELECT kind, session_id, backend, duration_ms, ok FROM events")
        assert list(await cur.fetchall()) == [("turn", "s1", "codex", 12.5, 1)]

    async def test_samples_round_trip(self, store, conn):
        store.sample(Sample("mcp_sidecar_count", 0.0))
        await store.drain()
        cur = await conn.execute("SELECT metric, value FROM samples")
        assert list(await cur.fetchall()) == [("mcp_sidecar_count", 0.0)]

    async def test_retention_drops_only_what_is_old(self, store, conn):
        store.record(Event(kind="turn", ts=time.time() - 40 * 86400))
        store.record(Event(kind="turn", ts=time.time()))
        await store.drain()
        assert await store.prune() == 1
        cur = await conn.execute("SELECT COUNT(*) FROM events")
        assert (await cur.fetchone())[0] == 1


class TestTheGmailCase:
    """A connector that fails every day must be one obvious row."""

    async def test_historical_failure_samples_do_not_invent_a_request_denominator(self, store, conn):
        for day in range(11):
            store.record(Event(
                kind="connector_call", ok=False, error_code="connector_unavailable",
                ts=time.time() - day * 86400,
                detail={"installation_id": "gmail_e255c1"},
            ))
        store.record(Event(kind="connector_call", ok=True,
                           detail={"installation_id": "github_bd57a9"}))
        await store.drain()

        rows = await query.connectors(conn, "30d")
        worst = rows[0]
        assert worst["installation"] == "gmail_e255c1"
        assert worst["legacy_failure_samples"] == 11
        assert worst["n"] == worst["ok_n"] == 0
        assert worst["success_pct"] is None
        assert worst["avg_ms"] is None and worst["max_ms"] is None and worst["last_seen"] is None

    async def test_new_unit_is_the_only_source_for_request_statistics(self, store, conn):
        now = time.time()
        for ok, ms in ((True, 100), (True, 200), (False, 600)):
            store.record(Event(kind="connector_call", ok=ok, duration_ms=ms, ts=now - 100,
                               detail={"installation_id": "mixed", "unit": "logical_resource_v1"}))
        store.record(Event(kind="connector_call", ok=False, duration_ms=9999, ts=now,
                           detail={"installation_id": "mixed"}))
        store.record(Event(kind="connector_call", ok=True, ts=now, detail={"installation_id": "mixed"}))
        store.record(Event(kind="connector_call", ok=False, duration_ms=8888, ts=now,
                           detail={"installation_id": "mixed", "unit": "future_unit"}))
        await store.drain()
        row, = await query.connectors(conn)
        assert row == {"installation": "mixed", "n": 3, "ok_n": 2, "success_pct": 66.7,
                       "avg_ms": 300, "max_ms": 600, "last_seen": now - 100, "legacy_failure_samples": 1}

    async def test_errors_report_ranks_by_frequency(self, store, conn):
        for _ in range(5):
            store.record(Event(kind="connector_call", ok=False, error_code="boom"))
        store.record(Event(kind="turn", ok=False, error_code="auth"))
        await store.drain()
        rows = await query.errors(conn, "24h")
        assert rows[0]["error_code"] == "boom" and rows[0]["n"] == 5


class TestReports:
    async def test_legacy_successful_delegations_are_not_errors(self, store, conn):
        store.record(Event(kind="delegation", ok=True, error_code="completed"))
        store.record(Event(kind="delegation", ok=True))
        store.record(Event(kind="delegation", ok=None, error_code="completed"))
        store.record(Event(kind="delegation", ok=False, error_code="failed"))
        store.record(Event(kind="turn", ok=True, error_code="diagnostic"))
        await store.drain()
        rows = await query.errors(conn, "24h")
        assert {(row["kind"], row["error_code"], row["n"]) for row in rows} == {
            ("delegation", "failed", 1), ("turn", "diagnostic", 1), ("delegation", "completed", 1),
        }

    async def test_turn_percentiles(self, store, conn):
        for ms in (10, 20, 30, 40, 1000):
            store.record(Event(kind="turn", backend="claude-code",
                               duration_ms=float(ms), ok=True))
        await store.drain()
        rows = await query.turns(conn, "24h")
        assert rows[0]["n"] == 5
        assert rows[0]["p50_ms"] == 30.0
        assert rows[0]["p99_ms"] == 1000.0, "the tail must not be averaged away"

    async def test_antigravity_attempt_report_keeps_the_selected_timeout_reason(self, store, conn):
        detail = {"request_id": "r", "attempt_id": "a", "request_source": "schedule", "end_reason": "idle",
                  "idle_limit_ms": 900_000, "timeout_limit_seconds": 900, "last_activity_scope": "child",
                  "acp_child_observation_enabled": True, "activity_coverage_limited": True, "resource_state": "failed",
                  "owner_failed": True, "native_stop_reason": "max_tokens"}
        store.record(Event(kind="antigravity_attempt", session_id="agy", backend="antigravity-cli",
                           ok=False, error_code="turn_timeout", detail=detail))
        store.record(Event(kind="turn", session_id="legacy-agy", backend="antigravity-cli",
                           duration_ms=100, ok=True))
        store.record(Event(kind="turn", session_id="codex", backend="codex", detail=detail))
        await store.drain()
        row, = await query.REPORTS["antigravity_attempts"](conn, "24h")
        assert row["session_id"] == "agy"
        assert all(row[key] == value for key, value in detail.items())

    @pytest.mark.parametrize("durations,expected", [
        ([], None),
        ([None], (None, None, None)),
        ([42], (42, 42, 42)),
        ([10, 20], (10, 20, 20)),
        (list(range(1, 21)), (10, 19, 20)),
        (list(range(1, 101)), (50, 95, 99)),
    ])
    async def test_public_turn_percentiles_use_nearest_rank(self, store, conn, durations, expected):
        for ms in reversed(durations):
            store.record(Event(kind="turn", backend="codex", duration_ms=ms, ok=True))
        store.record(Event(kind="turn", backend="codex", duration_ms=9999, ts=time.time() - 7200))
        await store.drain()
        rows = await query.turns(conn, "1h")
        if expected is None:
            assert rows == []
        else:
            row, = rows
            assert row["n"] == len(durations)
            assert (row["p50_ms"], row["p95_ms"], row["p99_ms"]) == expected

    async def test_schedules_report_separates_fired_from_skipped(self, store, conn):
        store.record(Event(kind="schedule_fire", ok=True, detail={"schedule_id": "a"}))
        store.record(Event(kind="schedule_fire", ok=False,
                           error_code="overlap_skip", detail={"schedule_id": "a"}))
        await store.drain()
        rows = await query.schedules(conn, "24h")
        assert rows[0]["fired"] == 1 and rows[0]["skipped"] == 1

    async def test_http_is_grouped_by_route_template(self, store, conn):
        """Route template, never raw path — otherwise every session id mints a
        new dimension and the table is useless within a day."""
        for _ in range(3):
            store.record(Event(kind="http", duration_ms=5.0, ok=True,
                               detail={"route": "/api/sessions/{session_id}"}))
        await store.drain()
        rows = await query.http(conn, "24h")
        assert rows[0]["route"] == "/api/sessions/{session_id}"
        assert rows[0]["n"] == 3

    async def test_overview_survives_an_empty_store(self, store, conn):
        data = await query.overview(conn, "24h")
        assert data["counts"] == [] and data["turns"] == []

    @pytest.mark.parametrize("readings,expected", [
        ([(0, 0, {"available": False})], (0, 1, None, None, None)),
        ([(-60, 0, {"available": False}), (0, 3, None)], (1, 1, 3, 3, 3)),
        ([(-60, 3, None), (0, 0, {"available": False})], (1, 1, 3, 3, None)),
        ([(-7200, 100, None), (-60, 0, {"available": False}), (0, 0, None)], (1, 1, 0, 0, 0)),
    ])
    async def test_resources_distinguish_unavailable_observations_from_valid_zero(self, store, conn,
                                                                               readings, expected):
        now = time.time()
        for offset, value, labels in readings:
            store.sample(Sample("engine_pss_mb", value, ts=now + offset, labels=labels))
        await store.drain()
        row, = await query.resources(conn, "1h")
        assert (row["n"], row["missing"], row["avg"], row["peak"], row["latest"]) == expected

    async def test_overview_omits_on_demand_queries_but_reports_keep_them(self, store, conn):
        store.record(Event(kind="codex_run", detail={"request_id": "request", "attempt_id": "attempt",
            "retirement_phases": [{"phase": "graceful_exit", "elapsed_ms": 15, "grace_ms": 2000}]}))
        store.record(Event(kind="codex_native_usage", detail={"native_thread_id": "thread",
            "native_turn_id": "turn", "total_tokens": 990}))
        store.record(Event(kind="codex_steer", detail={"input_id": "input", "state": "accepted"}))
        await store.drain()
        statements = []
        await conn.set_trace_callback(statements.append)
        data = await query.overview(conn, "1h")
        diagnostics = ("codex_runs", "codex_retirement", "codex_native_usage", "codex_steers")
        assert not set(diagnostics).intersection(data)
        # Trace real SQLite reads; event counts may still include these kinds.
        assert not any(f"kind='{kind}'" in sql.replace(" ", "")
                       for sql in statements for kind in ("codex_run", "codex_native_usage", "codex_steer"))
        for report in diagnostics:
            assert len(await query.REPORTS[report](conn, "1h")) == 1
        assert len(await query.codex_runs(conn, "0m")) == 1  # Invalid windows fall back to 24h.

    @pytest.mark.parametrize("window,expected_hours", [("30m", 0.5), ("24h", 24), ("7d", 168)])
    def test_window_parsing(self, window, expected_hours):
        delta = time.time() - query._since(window)
        assert abs(delta - expected_hours * 3600) < 5

    def test_an_unparseable_window_defaults_to_a_day(self):
        assert abs((time.time() - query._since("banana")) - 86400) < 5


class TestSampler:
    @pytest.mark.parametrize("argv,owned,expected", [
        (["/usr/bin/node", "{claude}", "--print", "--output-format=json"], True, 1),
        (["/usr/bin/python3", "{configured}", "app-server"], True, 1),
        (["/bin/sh", "{configured}", "app-server"], True, 1),
        (["/usr/bin/node", "{codex}", "exec", "--json"], True, 1),
        (["/usr/bin/python3", "{configured}", "app-server"], False, 0),
        (["/usr/bin/node", "/other/cli.js", "--print", "{claude}"], True, 0),
        (["/usr/bin/python3", "-c", "{configured}", "app-server"], True, 0),
        (["/usr/bin/python3", "/other/native-model", "app-server", "{configured}"], True, 0),
    ])
    async def test_script_engine_resources_use_resolved_entry_not_argument_text(self, store, conn,
                                                                              tmp_path, monkeypatch,
                                                                              argv, owned, expected):
        import os

        from server.config import settings

        cli = tmp_path / "bin"
        cli.mkdir()
        paths = {"claude": tmp_path / "claude-code" / "cli.js",
                 "codex": tmp_path / "codex-package" / "bin.js",
                 "configured": tmp_path / "engines" / "native-model"}
        for name, entry in paths.items():
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text("#!/usr/bin/env node\n")
            entry.chmod(0o755)
            if name != "configured":
                (cli / name).symlink_to(entry)
        monkeypatch.setenv("PATH", str(cli))
        monkeypatch.setattr(settings, "codex_app_server_binary", str(paths["configured"]))
        proc = tmp_path / "proc"
        child = proc / "123"
        child.mkdir(parents=True)
        actual = [arg.format(**paths) for arg in argv]
        (child / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in actual))
        (child / "stat").write_text(f"123 (engine) S {os.getpid() if owned else 1} 0 0")
        (child / "smaps_rollup").write_text("Pss: 2048 kB\n")
        monkeypatch.setattr(sampler, "_PROC", proc)
        for reading in collect():
            store.sample(reading)
        await store.drain()
        rows = {row["metric"]: row for row in await query.resources(conn, "1h")}
        assert rows["engine_process_count"]["latest"] == expected
        assert rows["engine_pss_mb"]["latest"] == (2.0 if expected else 0.0)

    @pytest.mark.parametrize("argv,owned,expected", [
        (["/bin/codex", "app-server", "-c", "features.x=true"], True, 1),
        (["/bin/codex", "exec", "--json"], True, 1),
        (["/bin/claude", "--print", "--output-format=json"], True, 1),
        (["/engines/native-model", "app-server"], True, 1),
        (["/engines/native-model", "app-server"], False, 0),
        (["/bin/codex", "app-server"], False, 0),
        (["/other/native-model", "app-server"], True, 0),
        (["/bin/python", "app-server", "/engines/native-model"], True, 0),
        (["/bin/codex", "-c", "exec"], True, 0),
        (["/bin/claude", "--model", "--print"], True, 0),
        (["/bin/agy", "acp", "--process-per-session"], True, 1),
        (["/bin/agy", "--worker"], True, 1),
        (["/engines/agy-custom", "--worker"], True, 1),
        (["/bin/agy", "--worker"], False, 0),
        (["/bin/agy", "--output-format", "json", "models"], True, 0),
    ])
    async def test_resource_report_counts_owned_engine_commands(self, store, conn, tmp_path, monkeypatch,
                                                                argv, owned, expected):
        import os

        from server.config import settings

        monkeypatch.setattr(settings, "codex_app_server_binary", "/engines/native-model")
        monkeypatch.setattr(settings, "antigravity_cli_binary", "/engines/agy-custom")
        proc = tmp_path / "proc"
        child = proc / "123"
        child.mkdir(parents=True)
        (child / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv))
        (child / "stat").write_text(f"123 (engine) S {os.getpid() if owned else 1} 0 0")
        (child / "smaps_rollup").write_text("Pss: 2048 kB\n")
        monkeypatch.setattr(sampler, "_PROC", proc)
        for reading in collect():
            store.sample(reading)
        await store.drain()
        rows = {row["metric"]: row for row in await query.resources(conn, "1h")}
        assert rows["engine_process_count"]["latest"] == expected
        assert rows["engine_pss_mb"]["latest"] == (2.0 if expected else 0.0)

    async def test_resource_report_does_not_turn_unreadable_engine_memory_into_zero(self, store, conn,
                                                                                 tmp_path, monkeypatch):
        import os

        proc = tmp_path / "proc"
        child = proc / "123"
        child.mkdir(parents=True)
        (child / "cmdline").write_bytes(b"/bin/codex\0exec\0")
        (child / "stat").write_text(f"123 (engine) S {os.getpid()} 0 0")
        known = proc / "124"
        known.mkdir()
        (known / "cmdline").write_bytes(b"/bin/claude\0--print\0")
        (known / "stat").write_text(f"124 (engine) S {os.getpid()} 0 0")
        (known / "smaps_rollup").write_text("Pss: 1024 kB\n")
        monkeypatch.setattr(sampler, "_PROC", proc)
        store.sample(Sample("engine_pss_mb", 0.0, ts=time.time() - 60))
        for reading in collect():
            store.sample(reading)
        await store.drain()
        rows = {row["metric"]: row for row in await query.resources(conn, "1h")}
        assert rows["engine_process_count"]["latest"] == 2
        assert rows["engine_pss_mb"]["latest"] is None
        assert rows["engine_pss_mb"]["n"] == 1
        assert rows["engine_pss_mb"]["missing"] == 1

    def test_collect_reports_the_gauges_b1_is_judged_on(self):
        metrics = {s.metric for s in collect()}
        assert "mcp_sidecar_count" in metrics, "the number B1 drove to zero"
        assert "engine_process_count" in metrics
        assert "server_pss_mb" in metrics

    async def test_current_gauges_distinguish_empty_incomplete_and_stale(self, store, conn, tmp_path, monkeypatch):
        proc = tmp_path / "proc"
        proc.mkdir()
        monkeypatch.setattr(sampler, "_PROC", proc)
        for reading in collect():
            store.sample(reading)
        await store.drain()
        current = await query.current_resources(conn, time.time())
        assert current["engine_process_count"].value == current["engine_pss_mb"].value == 0
        assert not current["engine_pss_mb"].limited
        proc.rmdir()
        for reading in collect():
            store.sample(reading)
        await store.drain()
        current = await query.current_resources(conn, time.time())
        for name in ("engine_process_count", "engine_pss_mb"):
            assert current[name].limited and current[name].value is None
            assert not current[name].stale
        last = current["engine_pss_mb"].sampled_at
        assert not (await query.current_resources(conn, last + 120))["engine_pss_mb"].stale
        stale = (await query.current_resources(conn, last + 121))["engine_pss_mb"]
        assert stale.stale and stale.sampled_at == last and stale.value is None

    def test_counts_only_this_processes_own_children(self):
        """A browser E2E run caught this: an isolated instance that had spawned
        nothing still reported 12 sidecars, because the gauge counted every
        matching process on the host — they belonged to the production server
        running beside it. The gauge must answer "how many did I start"."""
        counts = {s.metric: s.value for s in collect()}
        # This test process spawns no sidecars and no engine CLIs, whatever else
        # is running on the machine.
        assert counts["mcp_sidecar_count"] == 0.0
        assert counts["engine_process_count"] == 0.0

    def test_descendant_check_walks_the_parent_chain(self):
        import os

        from server.monitor.sampler import _is_descendant, _ppid

        me = str(os.getpid())
        parent = _ppid(me)
        assert parent, "own ppid must be readable"
        assert _is_descendant(me, parent), "a child descends from its parent"
        assert not _is_descendant(parent, me), "and not the other way round"
        assert not _is_descendant(me, me), "nothing descends from itself"

    def test_collect_db_reads_size_and_wal(self, tmp_path):
        p = tmp_path / "x.db"
        p.write_bytes(b"0" * 3_000_000)          # 3 MB, so rounding to 2dp shows it
        (tmp_path / "x.db-wal").write_bytes(b"0" * 1_500_000)
        metrics = {s.metric: s.value for s in collect_db(str(p))}
        assert metrics["db_size_mb"] == pytest.approx(3.0, abs=0.01)
        assert metrics["db_wal_mb"] == pytest.approx(1.5, abs=0.01)

    def test_a_missing_db_file_is_silent(self, tmp_path):
        assert collect_db(str(tmp_path / "nope.db")) == []


@pytest.fixture
async def administrator_token():
    from server.database import Database
    from tests.accounts import create_account

    database = Database(":memory:")
    await database.initialize()
    try:
        _, token = await create_account(database)
        yield token
    finally:
        await database.close()


@pytest.mark.parametrize("days", [0, -1])
async def test_invalid_retention_fails_before_opening_a_store(tmp_path, monkeypatch, days):
    from server.config import Settings
    from server.monitor import read_snapshot

    path = str(tmp_path / "absent.db")
    monkeypatch.setenv("OCTOPUS_METRICS_RETENTION_DAYS", str(days))
    with pytest.raises(ValueError, match="metrics_retention_days"):
        Settings(_env_file=None)
    with pytest.raises(ValueError, match="retention"):
        MetricsStore(path, days)
    with pytest.raises(ValueError, match="retention"):
        async with read_snapshot(path, days):
            pytest.fail("invalid retention opened a snapshot")
    assert not Path(path).exists()


@pytest.mark.parametrize("boundary", ["pruned_before", "enabled_at"])
@pytest.mark.parametrize("bad", [float("inf"), float("-inf")])
async def test_nonfinite_boundary_suspends_pruning_and_history(store, boundary, bad, caplog):
    from server.monitor import read_snapshot

    await store.conn.execute(f"UPDATE store_meta SET {boundary}=?", (bad,))
    await store.conn.commit()
    statements = []
    await store.conn.set_trace_callback(statements.append)
    assert await store.prune() == 0
    assert not any(sql.startswith(("UPDATE", "DELETE")) for sql in statements)
    assert boundary in caplog.text
    async with aiosqlite.connect(store._db_path) as conn:
        assert list(await conn.execute_fetchall(f"SELECT {boundary} FROM store_meta")) == [(bad,)]
    with pytest.raises(ValueError, match=boundary):
        async with read_snapshot(store._db_path, 30):
            pytest.fail("nonfinite coverage admitted")


@pytest.mark.parametrize("boundary", ["pruned_before", "enabled_at"])
async def test_future_boundary_preserves_writes_until_clock_recovers(
    tmp_path, monkeypatch, administrator_token, boundary, caplog,
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server import deps, monitor
    from server.cli import do_monitor
    from server.config import settings
    from server.monitor import store as storage
    from server.routers import usage
    from server.routers.monitor import router
    from server.service_health import ServiceHealth

    app = FastAPI()
    app.include_router(router)
    app.include_router(usage.router)
    app.state.service_health = ServiceHealth()
    app.state.service_health.open_admission()
    owner = await deps.get_user_manager().resolve_token(administrator_token)
    path = str(tmp_path / "metrics.db")
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "main.db"))
    monkeypatch.setattr(settings, "metrics_db_path", path)
    now = time.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(storage, "time", clock)
    old = MetricsStore(path)
    await old.initialize()
    try:
        old.sample(Sample("probe", 1, ts=now - 1))
        await old.drain()
        if boundary == "pruned_before":
            # Old negative retention wrote a future cutoff.
            await old.conn.execute("UPDATE store_meta SET pruned_before=?", (now + 86400,))
            await old.conn.commit()
            limit = now + 86400
        else:
            clock.time = lambda: now - 3600
            limit = now
        for offset, total in ((-1, 99), (0, 42)):
            old.record(monitor.UsageObservation(
                source_identity=str(offset), user_id=owner["id"], agent_id=None,
                session_id="s", request_id="r", attempt_id="a", backend="codex",
                unit="response", completed_at=limit + offset, total_tokens=total,
            ))
        assert await old.drain() == 2
        metadata = await old.conn.execute_fetchall("SELECT * FROM store_meta")
    finally:
        await old.stop()

    for n in (2, 3):
        current = MetricsStore(path, retention_days=1)
        monkeypatch.setattr(monitor, "monitor", current)
        await current.initialize()
        try:
            current.sample(Sample("probe", n, ts=clock.time()))
            assert await current.drain() == 1
            assert await current.prune() == 0
            assert await current.conn.execute_fetchall("SELECT * FROM store_meta") == metadata
            rows = await current.conn.execute_fetchall("SELECT value FROM samples ORDER BY value")
            assert list(rows) == [(i,) for i in range(1, n + 1)]
            assert list(await current.conn.execute_fetchall(
                "SELECT total_tokens FROM usage_observations ORDER BY completed_at"
            )) == [(99,), (42,)]
            assert boundary in caplog.text
            if n == 2:
                continue
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                                   headers={"Authorization": "Bearer " + administrator_token}) as client:
                for url in ("usage/summary?tz=UTC", "monitor/overview", "monitor/turns"):
                    assert (await client.get("/api/" + url)).status_code == 503
                health = (await client.get("/api/monitor/health")).json()
                assert health["status"] == "unavailable" and health["available_from"] is None
                assert health["admission"] == "ready" and health["collecting"] and health["dispatch"]
                with pytest.raises(SystemExit) as result:
                    await asyncio.to_thread(do_monitor, SimpleNamespace(report="overview", since="0d"))
                assert result.value.code == 1

                clock.time = lambda: limit + 60
                summary = (await client.get("/api/usage/summary?tz=UTC")).json()
                assert summary["start_utc"] == limit and summary["overview"][0]["total_tokens"] == 42
                assert summary["truncated_by"] == ("retention" if boundary == "pruned_before" else "enabled")
                health = (await client.get("/api/monitor/health")).json()
                assert health["status"] == "partial" and health["available_from"] == limit
                assert (await client.get("/api/monitor/overview")).status_code == 200
                assert await current.prune() == (4 if boundary == "pruned_before" else 0)
                assert (await client.get("/api/usage/summary?tz=UTC")).json()["overview"][0]["total_tokens"] == 42
        finally:
            await current.stop()


@pytest.mark.parametrize("setting", ["db_path", "metrics_db_path"])
def test_missing_database_files_allow_parent_alias_but_require_filenames(tmp_path, monkeypatch, setting):
    from server.config import settings
    from server.monitor.files import installed_metrics_path

    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path)
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "main.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(alias / "metrics.db"))
    assert installed_metrics_path(settings) == tmp_path / "metrics.db"
    original = getattr(settings, setting)
    for suffix in ("/", "/.", "/.."):
        monkeypatch.setattr(settings, setting, original + suffix)
        with pytest.raises(ValueError):
            installed_metrics_path(settings)


@pytest.mark.parametrize("reader", ["cli", "http"])
@pytest.mark.parametrize("conflict", [
    "application", "Wiki registration", "unreadable main database", "looping-app", "db_path", "metrics_db_path",
    "current storage format",
])
async def test_reports_refuse_unsafe_metrics_layout(
    store, tmp_path, monkeypatch, administrator_token, reader, capsys, conflict,
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.cli import do_monitor
    from server.config import settings
    from server.db.schema import CURRENT_VERSION
    from server.routers.monitor import router

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "main.db"))
    monkeypatch.setattr(settings, "metrics_db_path", store._db_path)
    async with aiosqlite.connect(settings.db_path) as conn:
        await conn.execute("CREATE TABLE applications(app_dir TEXT)")
        if conflict != "current storage format":
            await conn.execute(f"PRAGMA user_version={CURRENT_VERSION}")
        if conflict == "application":
            await conn.execute("INSERT INTO applications VALUES (?)", (str(tmp_path),))
        elif conflict == "looping-app":
            loop = tmp_path / conflict
            loop.symlink_to(loop)
            await conn.execute("INSERT INTO applications VALUES (?)", (str(loop),))
        await conn.commit()
    if conflict == "Wiki registration":
        state = tmp_path / "wiki"
        state.mkdir()
        monkeypatch.setattr(settings, "wiki_dir", str(state))
        (state / "config.json").symlink_to(state / "missing")
    if conflict == "unreadable main database":
        original = Path.stat

        def restricted(path, **kwargs):
            if path == Path(settings.db_path):
                raise PermissionError(conflict)
            return original(path, **kwargs)

        monkeypatch.setattr(Path, "stat", restricted)
    if conflict in {"db_path", "metrics_db_path"}:
        blocker = tmp_path / conflict
        blocker.touch()
        monkeypatch.setattr(settings, conflict, str(blocker / ".." / Path(getattr(settings, conflict)).name))
    if reader == "cli":
        with pytest.raises(SystemExit) as result:
            await asyncio.to_thread(do_monitor, SimpleNamespace(report="overview", since="1h"))
        assert result.value.code == 1
        assert conflict in capsys.readouterr().out
    else:
        app = FastAPI()
        app.include_router(router)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers={"Authorization": "Bearer " + administrator_token}) as client:
            assert (await client.get("/api/monitor/overview")).status_code == 503


async def test_health_reads_only_requested_metrics_and_survives_missing_store(store, monkeypatch, administrator_token):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server import deps, monitor
    from server.config import settings
    from server.routers.monitor import router
    from server.service_health import ServiceHealth
    from server.users import token_digest

    app = FastAPI()
    app.include_router(router)
    app.state.service_health = ServiceHealth()
    app.state.service_health.open_admission()
    monkeypatch.setattr(settings, "db_path", str(Path(store._db_path).with_name("main.db")))
    monkeypatch.setattr(settings, "metrics_db_path", store._db_path)
    monkeypatch.setattr(monitor, "monitor", store)
    now = time.time()
    for i, result in enumerate(("interrupted", "unconfirmed", "failure", "success")):
        store.record(monitor.RequestOutcome(session_id="private", request_id=str(i), backend="codex",
                     completed_at=now, outcome=result, failure_kind="preparation" if result == "failure" else None))
    for i, ms in enumerate((1000, 2000, 3000, 10000, None)):
        store.record(monitor.RequestOutcome(session_id="private2", request_id=str(i), backend="claude-code",
                     completed_at=now, outcome="success", duration_ms=ms))
    for i, (result, ms) in enumerate((("success", 0), ("success", 10), ("success", 10), ("success", 30),
                                     ("failure", 200), ("interrupted", 300))):
        store.record(monitor.RequestOutcome(session_id="unknown", request_id=str(i), backend=None,
                     completed_at=now, outcome=result, duration_ms=ms))
    for i, (name, unit, ok) in enumerate((("one", True, True), ("one", True, False),
                                           ("one", False, False), ("old", False, False))):
        store.record(Event(kind="connector_call", ts=now - 5 + i, ok=ok, duration_ms=5 if unit else 999,
                           detail={"installation_id": name, "unit": "logical_resource_v1" if unit else None}))
    store.sample(Sample("server_pss_mb", 14, ts=now - 130))
    store.sample(Sample("engine_pss_mb", 5, ts=now - 100))
    store.sample(Sample("engine_pss_mb", 0, ts=now, labels={"available": False}))
    await store.drain()
    trace = []
    execute = aiosqlite.Connection.execute

    def traced(conn, sql, *args, **kwargs):
        trace.append(sql)
        return execute(conn, sql, *args, **kwargs)

    monkeypatch.setattr(aiosqlite.Connection, "execute", traced)
    database = deps.get_user_manager().db
    digest = token_digest(administrator_token)
    await database.touch_token(digest, at="2026-01-01T00:00:00+00:00")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": "Bearer " + administrator_token}) as client:
        url = "/api/monitor/health"
        from server.applications import app_scope_token
        from server.mcp_identity import mint

        for token in (app_scope_token("example"), mint("session"), mint("session", run_lease_id="lease")):
            assert (await client.get(url, headers={"Authorization": "Bearer " + token})).status_code == 401
        response = await client.get(url)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert "private" not in response.text
        assert (await database.get_token(digest))["last_seen_at"] == "2026-01-01T00:00:00+00:00"
        body = response.json()
        assert body["window"] == "24h" and body["admission"] == "ready"
        assert body["connectors"] is None and body["failures"] is None
        assert not any("FROM events" in sql or "failure_kind" in sql for sql in trace)
        rows = {row["backend"]: row for row in body["requests"]}
        first, second = rows["codex"], rows["claude-code"]
        assert (first["decided"], first["failed"], first["failure_pct"], first["interrupted"],
                first["unconfirmed"]) == (2, 1, 50, 1, 1)
        assert (second["success"], second["timed"], second["p50_ms"], second["p95_ms"]) == (5, 4, 2000, 10000)
        assert first["timed"] == 0 and first["p50_ms"] is first["p95_ms"] is None
        unknown = rows[None]
        assert (unknown["decided"], unknown["failure_pct"], unknown["timed"],
                unknown["p50_ms"], unknown["p95_ms"]) == (5, 20, 4, 10, 30)
        gauges = body["resources"]
        assert gauges["server_pss_mb"]["status"] == "stale"
        assert gauges["engine_pss_mb"]["value"] is None
        assert "db_size_mb" not in gauges
        details = (await client.get(url + "?failures=true&connectors=true&resources=true")).json()
        assert {(f["backend"], f["kind"]) for f in details["failures"]} == {
            ("codex", "preparation"), (None, "unclassified"),
        }
        mixed, old = details["connectors"]
        assert (mixed["n"], mixed["success_pct"], mixed["avg_ms"], mixed["last_seen"]) == (2, 50, 5, now - 4)
        assert old["legacy_failure_samples"] == 1 and old["success_pct"] is old["avg_ms"] is old["last_seen"] is None
        assert "db_size_mb" in details["resources"]

        async def unavailable(*args):
            raise aiosqlite.OperationalError("isolated failure")

        for area, field, fallback in (("connector_window", "connectors", None), ("request_failures", "failures", None),
                                      ("request_summary", "requests", []), ("current_resources", "resources", None)):
            with monkeypatch.context() as patch:
                patch.setattr(query, area, unavailable)
                partial = (await client.get(url + "?failures=true&connectors=true&resources=true")).json()
                for key in ("requests", "connectors", "failures", "resources"):
                    if key != field:
                        assert partial[key] == details[key]
                if field == "resources":
                    assert partial["resources"]["server_pss_mb"]["status"] == "unavailable"
                else:
                    assert partial[field] == fallback
                assert partial["status"] == ("unavailable" if field == "requests" else details["status"])
        assert store.latest_samples is None
        async with aiosqlite.connect(store._db_path) as damaged:
            await damaged.execute("INSERT INTO samples VALUES (?, 'db_size_mb', 4, '{}')", (now - 60,))
            await damaged.execute("INSERT INTO samples VALUES (?, 'db_size_mb', 5, 'broken')", (now,))
            await damaged.commit()
        expanded = (await client.get(url + "?resources=true")).json()["resources"]
        assert expanded["server_pss_mb"] == gauges["server_pss_mb"]
        assert expanded["db_size_mb"]["status"] == "unavailable" and expanded["db_size_mb"]["value"] is None
        assert expanded["db_wal_mb"]["status"] == "missing"
        for param in ("window=3h", "user_id=other", "since=0"):
            assert (await client.get(url + "?" + param)).status_code == 422
        with monkeypatch.context() as patch:
            patch.setattr(settings, "metrics_retention_days", 3)
            patch.setattr(time, "time", lambda: now + 4 * 86400)
            empty = (await client.get(url + "?window=7d")).json()
            assert empty["requests"] == [] and empty["status"] == "partial"
            assert empty["available_from"] == now + 86400
        monkeypatch.setattr(settings, "metrics_db_path", str(Path(store._db_path).with_name("missing.db")))
        degraded = (await client.get(url)).json()
        assert degraded["status"] == "unavailable" and degraded["admission"] == "ready"
        assert degraded["dispatch"]["active"] == 0 and degraded["collection"]["dropped"] == 0


async def test_codex_http_report_weights_response_time_and_exposes_missing_samples(store, monkeypatch, administrator_token):
    """300 output / 12 response seconds = 25 TPS, not mean(50, 20)=35."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.config import settings
    from server.routers.monitor import router

    app = FastAPI()
    app.include_router(router)
    monkeypatch.setattr(settings, "db_path", str(Path(store._db_path).with_name("main.db")))
    monkeypatch.setattr(settings, "metrics_db_path", store._db_path)
    now = time.time()
    for index, (seconds, output, reasoning) in enumerate(((2, 100, 60), (10, 200, 150), (None, 50, 30))):
        event = Event(kind="codex_response", ts=now - 10 + index, backend="codex",
                      duration_ms=seconds * 1000 if seconds else None,
                      detail={"model": "gpt-test", "output_tokens": output, "reasoning_tokens": reasoning,
                              "native_thread_id": "thread", "native_turn_id": "turn", "response_id": str(index)})
        store.record(event)
        store.record(event)  # duplicate delivery must not change throughput or coverage
    store.record(Event(kind="codex_response", ts=now - 7200, duration_ms=1000,
                       detail={"model": "old", "output_tokens": 900}))
    store.record(Event(kind="codex_response", ts=now - 4 * 86400, duration_ms=1000,
                       detail={"model": "expired", "output_tokens": 42}))
    monkeypatch.setattr(settings, "metrics_retention_days", 3)
    store.record(Event(kind="codex_response", ts=now - 1, duration_ms=0,
                       detail={"model": "missing", "output_tokens": 25}))
    store.record(Event(kind="codex_turn_latency", ts=now, duration_ms=2000,
                       detail={"model": "gpt-test", "native_thread_id": "thread", "native_turn_id": "turn"}))
    await store.drain()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": "Bearer " + administrator_token}) as client:
        response = await client.get("/api/monitor/codex?window=1h")
        assert response.status_code == 200, response.text
        rows = {row["model"]: row for row in response.json()["rows"]}
        measured = rows["gpt-test"]
        assert measured["weighted_tps"] == 25
        assert measured["latest_tps"] == 20
        assert measured["latest_at"] == now - 9
        assert measured["responses"] == 3 and measured["timed_responses"] == 2
        assert measured["coverage_pct"] == 66.7
        assert measured["output_tokens"] == 350 and measured["reasoning_tokens"] == 240
        assert rows["missing"]["weighted_tps"] is None
        assert "old" not in rows
        assert measured["avg_turn_ttft_ms"] == 2000
        detail = await client.get("/api/monitor/codex_turns?window=1h")
        assert detail.status_code == 200
        turn = next(row for row in detail.json()["rows"] if row["model"] == "gpt-test")
        assert turn["weighted_tps"] == 25
        assert turn["responses"] == 3 and turn["output_tokens"] == 350
        overview = (await client.get("/api/monitor/overview?window=1h")).json()
        assert overview["codex"] == response.json()["rows"]
        week = (await client.get("/api/monitor/codex?window=7d")).json()
        assert {row["model"] for row in week["rows"]} == {"old", "missing", "gpt-test"}


def test_monitor_window_preserves_help_and_missing_argument_errors(capsys):
    from server.cli import build_parser

    parser = build_parser()
    for option in ("-h", "--help"):
        with pytest.raises(SystemExit) as result:
            parser.parse_args(["monitor", option])
        assert result.value.code == 0
        assert "--since" in capsys.readouterr().out
    for suffix in ([], ["-h"], ["--help"], ["--since", "1h"]):
        with pytest.raises(SystemExit) as result:
            parser.parse_args(["monitor", "--since", *suffix])
        assert result.value.code == 2
        assert "--since" in capsys.readouterr().err


async def test_operator_windows_show_the_actual_period(store, administrator_token, monkeypatch, capsys):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.cli import build_parser, do_monitor
    from server.config import settings
    from server.routers.monitor import router

    app = FastAPI()
    app.include_router(router)
    monkeypatch.setattr(settings, "db_path", str(Path(store._db_path).with_name("main.db")))
    monkeypatch.setattr(settings, "metrics_db_path", store._db_path)
    for backend, age in (("recent", 60), ("today", 3600), ("earlier", 2 * 86400)):
        store.record(Event(kind="turn", backend=backend, duration_ms=5, ts=time.time() - age))
    await store.drain()
    expected = {"30m": {"recent"}, "24h": {"recent", "today"}, "7d": {"recent", "today", "earlier"}}
    parser = build_parser()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": "Bearer " + administrator_token}) as client:
        for window in ("0d", "-5d", "-.5d", "-garbage", "9" * 400 + "d", "bad", "30m", None):
            for report in ("overview", "turns"):
                params = {"window": window} if window else {}
                data = (await client.get("/api/monitor/" + report, params=params)).json()
                actual = "30m" if window == "30m" else "7d" if window is None and report == "turns" else "24h"
                assert data["window"] == actual
                rows = data["turns" if report == "overview" else "rows"]
                assert {row["backend"] for row in rows} == expected[actual]
                args = parser.parse_args(["monitor", report] + (["--since", window] if window else []))
                with pytest.raises(SystemExit) as result:
                    await asyncio.to_thread(do_monitor, args)
                assert result.value.code == 0
                output = capsys.readouterr().out
                period = "7d" if window is None else actual
                assert output.splitlines()[0].endswith("last " + period)
                assert set(output.split()) & expected["7d"] == expected[period]
        assert (await client.get("/api/monitor/health?window=0d")).status_code == 422


async def test_cli_keeps_native_diagnostics_on_demand(store, monkeypatch, capsys):
    from server.cli import do_monitor
    from server.config import settings

    store.record(Event(kind="codex_run", detail={"request_id": "diagnostic-request", "attempt_id": "attempt",
        "retirement_phases": [{"phase": "graceful_exit", "elapsed_ms": 15, "grace_ms": 2000}]}))
    store.record(Event(kind="codex_native_usage", detail={"native_thread_id": "diagnostic-thread",
        "native_turn_id": "turn", "total_tokens": 990}))
    store.record(Event(kind="codex_steer", detail={"input_id": "diagnostic-input", "state": "accepted"}))
    await store.drain()
    monkeypatch.setattr(settings, "db_path", str(Path(store._db_path).with_name("main.db")))
    monkeypatch.setattr(settings, "metrics_db_path", store._db_path)
    for report, value in (("codex_runs", "diagnostic-request"), ("codex_retirement", "graceful_exit"),
                          ("codex_native_usage", "diagnostic-thread"), ("codex_steers", "diagnostic-input"),
                          ("overview", "event samples")):
        with pytest.raises(SystemExit) as result:
            await asyncio.to_thread(do_monitor, SimpleNamespace(report=report, since="1h"))
        assert result.value.code == 0
        output = capsys.readouterr().out
        assert value in output
        if report == "overview":
            assert "diagnostic-request" not in output and "diagnostic-input" not in output


@pytest.fixture
async def sampling(monkeypatch):
    """Advance one interval at a time, independently of the real worker thread."""
    loop = asyncio.get_running_loop()
    sleep, submit = asyncio.sleep, loop.run_in_executor
    intervals = asyncio.Queue()
    workers = []
    readings = []

    async def pause(delay, result=None):
        if asyncio.current_task() is not task or delay != sampler.SAMPLE_INTERVAL_SECONDS:
            return await sleep(delay, result)
        resume = loop.create_future()
        intervals.put_nowait(resume)
        await resume

    def observe_submission(*args):
        worker = submit(*args)
        workers.append(worker)
        return worker

    async def interval():
        return await asyncio.wait_for(intervals.get(), 2)

    monkeypatch.setattr(asyncio, "sleep", pause)
    monkeypatch.setattr(loop, "run_in_executor", observe_submission)
    monkeypatch.setattr(sampler, "SAMPLE_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(sampler, "collect_db", lambda _p: [])
    monkeypatch.setattr(sampler, "sample", lambda s: readings.append((s.metric, s.value)))
    task = asyncio.create_task(sampler.run("unused.db", held_process_count=lambda: 7))
    try:
        yield SimpleNamespace(interval=interval, workers=workers, readings=readings, task=task)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_sampler_does_not_start_queued_collection_after_shutdown(sampling, monkeypatch):
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    release = threading.Event()
    started = threading.Event()
    monkeypatch.setattr(sampler, "collect", lambda: started.set() or [])
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(release.wait, 5)
        monkeypatch.setattr(loop, "run_in_executor", lambda _, *args: submit(pool, *args))
        try:
            (await sampling.interval()).set_result(None)
            await sampling.interval()
            assert len(sampling.workers) == 1 and not sampling.workers[0].done()
            sampling.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(sampling.task, 1)
        finally:
            release.set()
    assert not started.is_set() and not sampling.readings


async def test_sampler_keeps_latest_complete_reading_without_sqlite(sampling, monkeypatch, tmp_path):
    from server import monitor

    store = MetricsStore(str(tmp_path / "unavailable.db"))
    monkeypatch.setattr(monitor, "monitor", store)
    readings = iter([
        [Sample("engine_pss_mb", 12, ts=100), Sample("engine_process_count", 1, ts=100)],
        [Sample("engine_pss_mb", 0, ts=160, labels={"available": False, "limited": True})],
    ])
    monkeypatch.setattr(sampler, "collect", lambda: next(readings))
    monkeypatch.setattr(sampler, "SAMPLE_TIMEOUT_SECONDS", 2)
    (await sampling.interval()).set_result(None)
    resume = await sampling.interval()
    first = await query.current_resources(None, 110)
    assert first["engine_pss_mb"].value == 12 and first["held_process_count"].value == 7
    resume.set_result(None)
    await sampling.interval()
    latest = await query.current_resources(None, 281)
    assert "engine_process_count" not in latest
    gauge = latest["engine_pss_mb"]
    assert gauge.value is None and gauge.sampled_at == 160 and gauge.limited and gauge.stale
    assert not store.available and not (tmp_path / "unavailable.db").exists()


async def test_sampler_consumes_a_slow_reading_before_collecting_again(sampling, monkeypatch, store):
    from server import monitor

    monkeypatch.setattr(monitor, "monitor", store)
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    starts = []

    def collect_reading():
        starts.append(sampling.readings.copy())
        if len(starts) == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)
            return [Sample("server_pss_mb", 42.0)]
        return [Sample("server_pss_mb", 84.0)]

    monkeypatch.setattr(sampler, "collect", collect_reading)
    try:
        (await sampling.interval()).set_result(None)
        await asyncio.wait_for(entered.wait(), 2)
        (await sampling.interval()).set_result(None)
        resume = await sampling.interval()
        assert len(sampling.workers) == 1 and not sampling.readings
        assert store.health.sample_timeouts == 2
        assert store.health.last_timeout_at >= store.health.started_at
        release.set()
        # Finish between polls, including delivery of the result to the loop.
        await asyncio.wait(sampling.workers, timeout=2)
        assert sampling.workers[0].done()
        resume.set_result(None)
        resume = await sampling.interval()
        first = [("server_pss_mb", 42.0), ("held_process_count", 7.0)]
        assert sampling.readings == first
        monkeypatch.setattr(sampler, "SAMPLE_TIMEOUT_SECONDS", 2)
        resume.set_result(None)
        await sampling.interval()
        assert starts == [[], first]
        assert sampling.readings == first + [("server_pss_mb", 84.0), ("held_process_count", 7.0)]
        assert store.health.sample_timeouts == 2
    finally:
        release.set()


@pytest.mark.parametrize("error,slow", [(TimeoutError, False), (OSError, False), (TimeoutError, True)])
async def test_sampler_reports_collection_failure_once_and_recovers(sampling, monkeypatch, caplog, error, slow):
    attempts = 0
    release = threading.Event()

    def fail_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if slow:
                assert release.wait(3)
            raise error("collector failed")
        return [Sample("server_pss_mb", 21.0)]

    monkeypatch.setattr(sampler, "collect", fail_once)
    if slow:
        try:
            (await sampling.interval()).set_result(None)
            resume = await sampling.interval()
        finally:
            release.set()
        assert len(sampling.workers) == 1
        await asyncio.wait(sampling.workers, timeout=2)
        assert sampling.workers[0].done()
    else:
        resume = await sampling.interval()
    monkeypatch.setattr(sampler, "SAMPLE_TIMEOUT_SECONDS", 2)
    resume.set_result(None)
    resume = await sampling.interval()
    assert attempts == 1 and not sampling.readings
    resume.set_result(None)
    await sampling.interval()
    records = [r for r in caplog.records if r.name == sampler.__name__]
    assert len(records) == 1 + int(slow)
    failures = [r for r in records if r.exc_info]
    assert len(failures) == 1
    assert isinstance(failures[0].exc_info[1], error)
    assert sampling.readings == [("server_pss_mb", 21.0), ("held_process_count", 7.0)]


@pytest.mark.parametrize("late,fail", [(False, True), (True, True), (True, False)])
async def test_sampler_shutdown_observes_failure_but_never_publishes(sampling, monkeypatch, caplog, late, fail):
    release = threading.Event()
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()

    def finish():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        if fail:
            raise OSError("shutdown collection failed")
        return [Sample("server_pss_mb", 11.0)]

    monkeypatch.setattr(sampler, "collect", finish)
    try:
        (await sampling.interval()).set_result(None)
        await asyncio.wait_for(entered.wait(), 2)
        await sampling.interval()
        if not late:
            release.set()
            await asyncio.wait(sampling.workers, timeout=2)
            assert sampling.workers[0].done()
        cancelled_at = loop.time()
        sampling.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sampling.task, 1)
        if late:
            assert loop.time() - cancelled_at >= sampler.SAMPLE_TIMEOUT_SECONDS - 0.002
            assert not sampling.workers[0].done()
            release.set()
            await asyncio.wait(sampling.workers, timeout=2)
            assert sampling.workers[0].done()
        assert len(sampling.workers) == 1 and not sampling.readings
        errors = [r for r in caplog.records if r.name == sampler.__name__ and r.exc_info]
        assert [str(r.exc_info[1]) for r in errors] == (["shutdown collection failed"] if fail else [])
        assert all(r.thread != threading.get_ident() for r in errors)
        assert caplog.text.count("still running at shutdown") == int(late)
    finally:
        release.set()
