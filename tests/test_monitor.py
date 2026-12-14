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
        # Newest survived: recent data is what answers "what is happening now".
        assert store._events[-1].detail == {"i": cap + 49}

    async def test_a_write_failure_costs_data_not_the_process(self, store, monkeypatch):
        store.record(Event(kind="turn"))

        async def boom(*a, **k):
            raise RuntimeError("disk gone")

        monkeypatch.setattr(store.conn, "executemany", boom)
        assert await store.drain() == 0   # reported as nothing written, no raise


class TestPersistence:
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
        assert await query.codex_runs(conn, "0m") == []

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


async def test_codex_http_report_weights_response_time_and_exposes_missing_samples(store, monkeypatch, administrator_token):
    """300 output / 12 response seconds = 25 TPS, not mean(50, 20)=35."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.config import settings
    from server.routers.monitor import router

    app = FastAPI()
    app.include_router(router)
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


async def test_cli_keeps_native_diagnostics_on_demand(store, monkeypatch, capsys):
    from server.cli import do_monitor
    from server.config import settings

    store.record(Event(kind="codex_run", detail={"request_id": "diagnostic-request", "attempt_id": "attempt",
        "retirement_phases": [{"phase": "graceful_exit", "elapsed_ms": 15, "grace_ms": 2000}]}))
    store.record(Event(kind="codex_native_usage", detail={"native_thread_id": "diagnostic-thread",
        "native_turn_id": "turn", "total_tokens": 990}))
    store.record(Event(kind="codex_steer", detail={"input_id": "diagnostic-input", "state": "accepted"}))
    await store.drain()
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


async def test_sampler_consumes_a_slow_reading_before_collecting_again(sampling, monkeypatch):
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
