"""Service shutdown uses the real lifespan and captured subprocess owners."""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial

import pytest
from fastapi import FastAPI

from server import codex_login, main
from server import monitor as monitor_pkg
from server.agent_manager import AgentManager
from server.app_agent import AppAgentError, AppAgentManager
from server.app_backends import BackendSupervisor
from server.applications import ApplicationManager
from server.bg_tasks import BgTaskManager
from server.config import settings
from server.database import Database
from server.db.base import ConfigurationGuard, DatabaseBusy
from server.delegations import DelegationManager
from server.harness import get_harness
from server.harness.claude_code import ClaudeDriver
from server.mcp_http import build_servers, mount_all
from server.mcp_http import lifespan as mcp_lifespan
from server.sessions import SessionManager
from server.sessions.owner import SessionOwnerUnavailable
from server.wiki import jobs as wiki_jobs
from server.wiki.registry import registry
from server.wiki.store import WikiError
from tests.accounts import create_account
from tests.harness_profiles import process_profile, session_turn_argv
from tests.schedule_support import save_schedule, schedule_job


@pytest.fixture
async def service(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "default-codex-home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "default-claude-home"))
    servers = build_servers(fresh=True)
    application = FastAPI(lifespan=main.lifespan)
    mount_all(application, servers)
    monkeypatch.setattr(main, "app", application)
    monkeypatch.setattr(main, "mcp_lifespan", partial(mcp_lifespan, servers=servers))
    for name in ("agents_dir", "applications_dir", "users_root", "wiki_dir",
                 "large_prompts_dir", "default_working_dir"):
        monkeypatch.setattr(settings, name, str(tmp_path / name))
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "service.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    monkeypatch.setattr(settings, "master_key_file", str(tmp_path / "master.key"))
    monkeypatch.setattr(settings, "enable_tunnel", False)
    stores = []
    store_factory = main.MetricsStore

    def metrics_store(*args):
        store = store_factory(*args)
        stores.append(store)
        return store

    monkeypatch.setattr(main, "MetricsStore", metrics_store)
    manager = SessionManager()
    monkeypatch.setattr(main, "session_manager", manager)
    for name, factory in (("bg_task_manager", BgTaskManager),
                          ("delegation_manager", DelegationManager),
                          ("application_manager", ApplicationManager),
                          ("app_agent_manager", AppAgentManager),
                          ("backend_supervisor", BackendSupervisor)):
        monkeypatch.setattr(main, name, factory())
    monkeypatch.setattr(wiki_jobs, "worker", type(wiki_jobs.worker)())
    monkeypatch.setattr(codex_login, "codex_login_manager", codex_login.CodexLoginManager())
    yield manager
    # A deliberately unconfirmed lifespan retains these resources. Fault
    # gates are released by each test before the fixture confirms retirement.
    await manager.drain_turns()
    await main.bg_task_manager.shutdown()
    await wiki_jobs.worker.stop()
    await main.backend_supervisor.shutdown()
    await codex_login.codex_login_manager.shutdown()
    for task in asyncio.all_tasks():
        if task.get_name() == "metrics-sampler":
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    for store in stores:
        await store.stop()
    monitor_pkg.set_store(None)
    await registry.stop()
    if manager.db is not None:
        await manager.db.close()


@pytest.mark.parametrize("external", [False, True], ids=["transaction-lock", "sqlite-begin"])
async def test_lifespan_first_shutdown_after_archive_lock_refusal(service, tmp_path, monkeypatch, external):
    async with main.app.router.lifespan_context(main.app):
        db = service.db
        await create_account(db, extra_roots=[tmp_path])
        session = await service.create_session((await db.get_system_agent())["id"], origin="schedule")
        update = db.update_session_field

        async def contend(session_id, **fields):
            if session_id != session.id or not fields.get("archived"):
                return await update(session_id, **fields)
            if external:
                peer = await asyncio.create_subprocess_exec(
                    sys.executable, "-c",
                    "import sqlite3,sys\n"
                    "conn = sqlite3.connect(sys.argv[1])\n"
                    "conn.execute('BEGIN IMMEDIATE')\n"
                    "print('locked', flush=True)\n"
                    "sys.stdin.read()\n",
                    settings.db_path, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                )
                try:
                    assert await asyncio.wait_for(peer.stdout.readline(), 2) == b"locked\n"
                    guard = ConfigurationGuard(lambda: None, lock_deadline=asyncio.get_running_loop().time() + .15)
                    return await update(session_id, verify_configuration=guard, **fields)
                finally:
                    peer.stdin.close()
                    assert await asyncio.wait_for(peer.wait(), 2) == 0
            async with db.transaction():
                guard = ConfigurationGuard(lambda: None, lock_deadline=asyncio.get_running_loop().time() + .05)
                await asyncio.create_task(update(session_id, verify_configuration=guard, **fields))

        monkeypatch.setattr(db, "update_session_field", contend)
        with pytest.raises(DatabaseBusy) as caught:
            await service.auto_archive_scheduled_session(session.id)
        if external:
            assert caught.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_BUSY
        else:
            assert "transaction lock" in str(caught.value)
        owner = service._session_owners[id(session)]
        await asyncio.gather(owner.task, return_exceptions=True)
        assert owner.task.exception() is caught.value
        assert not (await db.get_session_binding(session.id))["archived"]
    assert db._conn is None and owner.failed and owner.cleanup.exception() is None


async def test_lifespan_restarts_suspended_schedule_after_archive_recovery_backoff(service, monkeypatch):
    async with main.app.router.lifespan_context(main.app):
        db = service.db
        user, _ = await create_account(db)
        agent = await AgentManager(db).create_agent(name="Scheduler", backend="codex", user_id=user["id"])
        session = await service.create_session(agent["id"])
        runner = main.app.state.schedule_runner
        await save_schedule(db, schedule_id="preserved", agent_id=agent["id"], name="Reminder",
                            prompt="Check", interval_seconds=600, created_at="2026-01-01T00:00:00+00:00")
        await runner.reconcile("preserved")
        assert schedule_job(runner, "preserved") is not None
        read = db.get_schedule_definition
        busy = asyncio.Event()

        async def busy_during_recovery(schedule_id, **kwargs):
            if schedule_id == "preserved" and schedule_job(runner, schedule_id) is None:
                busy.set()
                raise DatabaseBusy("restoring suspended trigger")
            return await read(schedule_id, **kwargs)

        monkeypatch.setattr(db, "get_schedule_definition", busy_during_recovery)
        async with service._session_lifecycle_lock(session.id):
            archive = asyncio.create_task(service.archive_agent(agent["id"], user_id=user["id"]))
            await asyncio.wait_for(busy.wait(), 3)
            assert not archive.done()
    assert db._conn is None and archive.done()
    with pytest.raises(ValueError, match="changing"):
        await archive

    reopened = Database(settings.db_path)
    await reopened.initialize()
    manager = SessionManager()
    restarted = main.ScheduleRunner(manager, reopened)
    try:
        await manager.initialize(reopened)
        await restarted.initialize(paused=True)
        assert schedule_job(restarted, "preserved").trigger.interval.total_seconds() == 600
        assert (await reopened.get_schedule_definition("preserved"))["enabled"]
        assert manager.get_session(session.id) is not None
    finally:
        await restarted.shutdown()
        await reopened.close()


async def test_lifespan_does_not_restart_the_delegation_budget_after_session_drain(service, monkeypatch):
    monkeypatch.setattr("server.delegations._RECORDING_TIMEOUT", .2)
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    retire = service.stop_all_held_processes

    async def send():
        entered.set()
        await release.wait()
        finished.set()

    async def slow_exit():
        result = await retire()
        await asyncio.sleep(.25)
        asyncio.get_running_loop().call_later(.1, release.set)
        return result

    try:
        with pytest.raises(RuntimeError, match="delegation recording"):
            async with main.app.router.lifespan_context(main.app):
                monkeypatch.setattr(service, "stop_all_held_processes", slow_exit)
                publications = main.delegation_manager._publications
                scope = publications.create_scope("late-delegation")
                scope.release()
                await publications.publish(scope, send)
                await asyncio.wait_for(entered.wait(), 2)
        assert service.db._conn is not None
    finally:
        release.set()
        await main.delegation_manager.confirm_recording()
    assert finished.is_set()


async def test_lifespan_samples_held_process_count_before_and_after_reaping(service, tmp_path, monkeypatch):
    from server.monitor import query
    from server.sessions import processes

    synthetic_cli(monkeypatch, [], (
        "import json,sys\n"
        "print(json.dumps({'type':'thread.started','thread_id':'held-thread'}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
        "for line in sys.stdin: pass\n"
    ))
    monkeypatch.setattr(main.metrics_sampler, "SAMPLE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main.metrics_sampler, "collect", lambda: [])
    sampled = asyncio.Event()
    async with main.app.router.lifespan_context(main.app):
        store = monitor_pkg.monitor
        sample = store.sample

        def record(reading):
            sample(reading)
            if reading.metric == "held_process_count":
                sampled.set()

        async def latest():
            sampled.clear()
            await asyncio.wait_for(sampled.wait(), 2)
            await store.drain()
            rows = await query.resources(store.conn)
            return next(row["latest"] for row in rows if row["metric"] == "held_process_count")

        monkeypatch.setattr(store, "sample", record)
        await create_account(service.db, extra_roots=[tmp_path])
        agent = await service.db.get_system_agent()
        session = await service.create_session(agent["id"], "held", str(tmp_path), backend="codex")
        receipt = await service.start_message(session.id, "finish and hold")
        assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"
        assert await latest() == 1
        monkeypatch.setattr(processes, "_HELD_PROCESS_IDLE_SECONDS", 0)
        assert await service.reap_held_processes() == 1
        assert await latest() == 0


async def test_stopping_suppresses_pending_gauges_during_service_drain(service, monkeypatch):
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    readings = []
    starts = []
    drain = service.drain_turns

    def collect():
        starts.append(main.app.state.service_health.state)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return [monitor_pkg.Sample("server_pss_mb", 42)]

    async def drain_with_collection():
        assert main.app.state.service_health.state == "stopping"
        release.set()
        await asyncio.wait({sampler}, timeout=1)
        await drain()

    monkeypatch.setattr(main.metrics_sampler, "SAMPLE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main.metrics_sampler, "collect", collect)
    monkeypatch.setattr(main.metrics_sampler, "sample", readings.append)
    try:
        with monkeypatch.context() as patch:
            async with main.app.router.lifespan_context(main.app):
                await asyncio.wait_for(entered.wait(), 2)
                sampler = main.app.state.metrics_sampler
                patch.setattr(service, "drain_turns", drain_with_collection)
    finally:
        release.set()
    assert not readings
    assert starts == ["ready"]


async def test_shutdown_seals_queued_collection_before_pending_cancellation_runs(service, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    queued, release = asyncio.Event(), threading.Event()
    starts = []

    def enqueue(executor, fn, *args):
        if asyncio.current_task() is not sampler:
            return submit(executor, fn, *args)
        future = submit(pool, fn, *args)
        queued.set()
        return future

    def begin_shutdown():
        begin()
        # Run the queued worker before the event loop can deliver CancelledError.
        release.set()
        pool.submit(lambda: None).result(timeout=2)

    def collect():
        starts.append(health.state)
        return []

    monkeypatch.setattr(main.metrics_sampler, "SAMPLE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main.metrics_sampler, "collect", collect)
    with ThreadPoolExecutor(max_workers=1) as pool:
        async with main.app.router.lifespan_context(main.app):
            sampler = main.app.state.metrics_sampler
            health = main.app.state.service_health
            begin = health.begin_shutdown
            pool.submit(release.wait, 5)
            monkeypatch.setattr(loop, "run_in_executor", enqueue)
            monkeypatch.setattr(health, "begin_shutdown", begin_shutdown)
            await asyncio.wait_for(queued.wait(), 2)
            sampler.cancel()
    assert sampler.cancelled() and sampler.cancelling() == 1
    assert starts == []


async def test_quiesce_retry_and_lifespan_join_the_same_collection_before_store_close(service, tmp_path, monkeypatch):
    from uuid import uuid4

    from httpx import ASGITransport, AsyncClient

    from server import ws_delivery

    app = main.app
    path = "/api/installation/quiesce"
    app.add_middleware(main.InstallationAdmission)
    app.add_api_route(path, main.quiesce_installation, methods=["POST"])
    loop = asyncio.get_running_loop()
    entered, release, finished = asyncio.Event(), threading.Event(), threading.Event()
    close_states = []

    def collect():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(8)
        finished.set()
        return [monitor_pkg.Sample("server_pss_mb", 14)]

    async def close_connections():
        await shutdown_connections()
        # Lifespan has requested shutdown too. The original join must still be waiting.
        await asyncio.wait({sampler}, timeout=0.02)
        assert sampler.cancelling() == 1 and not sampler.done()
        assert store.conn is not None and monitor_pkg.monitor is store
        release.set()

    async def close():
        close_states.append((sampler.cancelled(), finished.is_set()))
        await stop()

    monkeypatch.setattr(main.metrics_sampler, "SAMPLE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main.metrics_sampler, "collect", collect)
    try:
        with monkeypatch.context() as patch:
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(entered.wait(), 2)
                sampler = app.state.metrics_sampler
                store = monitor_pkg.monitor
                stop, shutdown_connections = store.stop, ws_delivery.shutdown_connections
                patch.setattr(store, "stop", close)
                patch.setattr(ws_delivery, "shutdown_connections", close_connections)
                patch.setattr(app.state.installation_owner, "profile", object())
                request = {"request_id": str(uuid4())}
                _, token = await create_account(service.db, extra_roots=[tmp_path])
                agent = await service.db.get_system_agent()
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    client.headers["Authorization"] = f"Bearer {token}"
                    async with service.agent_operation(agent["id"]):
                        assert (await client.post(path, json=request)).status_code == 409
                        assert not sampler.cancelling() and not app.state.sampling_stop.is_set()
                    for _ in range(2):
                        response = await client.post(path, json=request)
                        assert response.json() == {"status": "stopping", **request}
                        assert sampler.cancelling() == 1 and app.state.sampling_stop.is_set()
    finally:
        release.set()
    assert close_states == [(True, True)]
    assert store._conn is None and monitor_pkg.monitor is None


async def test_scheduler_startup_failure_cleans_all_acquired_resources(service, monkeypatch):
    initialize = main.ScheduleRunner.initialize
    captured = []

    async def fail_after_start(runner, **kwargs):
        captured.append(runner)
        await initialize(runner, **kwargs)
        raise RuntimeError("injected scheduler startup failure")

    monkeypatch.setattr(main.ScheduleRunner, "initialize", fail_after_start)
    with pytest.raises(RuntimeError, match="injected scheduler"):
        async with main.app.router.lifespan_context(main.app):
            pytest.fail("startup must fail")
    assert not captured[0]._scheduler.running
    assert service.db._conn is None
    assert service._admission_closed


@pytest.mark.parametrize("stage", ["background", "metrics", "mcp", "registry", "wiki_worker"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_partial_startup_failure_or_cancel_releases_started_owners(service, monkeypatch, stage, cancel):
    from server.monitor.store import MetricsStore
    agent_stops = []
    begin_shutdown = main.app_agent_manager.begin_shutdown

    def record_stop():
        agent_stops.append(service._admission_closed)
        begin_shutdown()

    monkeypatch.setattr(main.app_agent_manager, "begin_shutdown", record_stop)
    store = None
    error = asyncio.CancelledError(f"injected {stage}") if cancel else RuntimeError(f"injected {stage}")
    worker_task = None
    if stage == "mcp":
        original = main.mcp_lifespan

        @asynccontextmanager
        async def broken(application):
            nonlocal store
            store = monitor_pkg.monitor
            async with original(application):
                raise error
                yield  # Keep the injected context manager's generator shape.

        monkeypatch.setattr(main, "mcp_lifespan", broken)
    else:
        owner, method = {
            "background": (main.bg_task_manager, "start"),
            "metrics": (MetricsStore, "initialize"),
            "registry": (registry, "start"),
            "wiki_worker": (wiki_jobs.worker, "start"),
        }[stage]
        original = getattr(owner, method)

        async def broken(*args, **kwargs):
            nonlocal worker_task, store
            await original(*args, **kwargs)
            store = args[0] if stage == "metrics" else monitor_pkg.monitor
            if stage == "wiki_worker":
                worker_task = asyncio.create_task(asyncio.Event().wait(), name="partial-account-worker")
                wiki_jobs.worker.tasks["partially-started-account"] = worker_task
            raise error

        monkeypatch.setattr(owner, method, broken)
    if stage == "metrics" and not cancel:
        async with main.app.router.lifespan_context(main.app):
            assert monitor_pkg.monitor is store and not store.available
    else:
        with pytest.raises(BaseException) as failed:
            async with main.app.router.lifespan_context(main.app):
                pytest.fail("injected startup must not serve")
        assert f"injected {stage}" in repr(failed.value)
    if stage == "background":
        assert not agent_stops
    else:
        assert agent_stops and not agent_stops[0]
    if stage != "background":
        assert store is not None and store._conn is None
    assert monitor_pkg.monitor is None
    assert service.db._conn is None
    assert service._admission_closed
    assert registry._task is None
    if worker_task is not None:
        assert worker_task.done()
    assert not [task for task in asyncio.all_tasks() if not task.done() and task.get_name() in {
        "wiki-index-sync", "metrics-sampler", "app-backend-reaper", "mcp-lifespan", "partial-account-worker",
    }]


async def test_cancel_while_mcp_is_entering_retires_its_owner(service, monkeypatch):
    original = main.mcp_lifespan
    entered, released, allow_ready = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def delayed(application):
        async with original(application):
            entered.set()
            try:
                await allow_ready.wait()
                yield
            finally:
                released.set()

    monkeypatch.setattr(main, "mcp_lifespan", delayed)

    async def startup():
        async with main.app.router.lifespan_context(main.app):
            pytest.fail("cancelled startup must not serve")

    task = asyncio.create_task(startup())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel("cancel-before-mcp-ready")
        done, _ = await asyncio.wait({task}, timeout=1)
        assert task in done, "startup cancellation did not join the entering MCP owner"
        with pytest.raises(asyncio.CancelledError):
            await task
        assert released.is_set()
        assert service.db._conn is None
        assert not [owner for owner in asyncio.all_tasks()
                    if not owner.done() and owner.get_name() == "mcp-lifespan"]
    finally:
        allow_ready.set()
        await asyncio.gather(task, return_exceptions=True)


def synthetic_cli(monkeypatch, starts, code=None):
    if code is None:
        code = (
            "import sys,json\n"
            "print(json.dumps({'type':'thread.started','thread_id':'test-thread'}),flush=True)\n"
            "print(json.dumps({'type':'item.completed','item':{'id':'item_0',"
            "'type':'agent_message','text':'ready'}}),flush=True)\n"
            "for line in sys.stdin: pass\n"
        )
    # A completed turn must follow receipt of the initial stream input.
    code = "import sys\nsys.stdin.readline()\n" + code

    def argv(context):
        starts.append(context.prompt)
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, build_turn_argv=session_turn_argv(harness.profile, argv), new_driver=ClaudeDriver, can_steer=True, reusable=True,
    ))


async def test_lifespan_keeps_database_when_app_driver_evidence_fails(service, tmp_path, monkeypatch):
    from dataclasses import replace

    from server.sessions.observation import RequestObservation
    from tests.submission import accepted_receipt

    async def unconfirmed(*args, request_id, **kwargs):
        driver = asyncio.get_running_loop().create_future()
        driver.set_exception(RuntimeError("unconfirmed original driver"))
        return replace(accepted_receipt(request_id), execution=RequestObservation(request_id, None, driver))

    agents = main.app_agent_manager
    with pytest.raises(RuntimeError, match="application agent"):
        async with main.app.router.lifespan_context(main.app):
            db = service.db
            await create_account(db, extra_roots=[tmp_path])
            agent = await db.get_system_agent()
            now = datetime.now(UTC).isoformat()
            await db.save_application(app_id="broken", name="Broken", app_dir=str(tmp_path / "broken"),
                                      created_at=now, updated_at=now, user_id=agent["user_id"], agent_id=agent["id"])
            monkeypatch.setattr(service, "start_message", unconfirmed)
            turn = await agents.begin_turn(await db.get_application("broken"), message="test")
            await asyncio.gather(turn.observer, return_exceptions=True)
            assert agents.drain_blockers()
    assert agents.drain_blockers() and db._conn is not None


async def test_lifespan_seals_app_admission_before_draining_existing_turns(service, tmp_path, monkeypatch):
    starts = []
    synthetic_cli(monkeypatch, starts)
    agents = main.app_agent_manager
    busy, running = asyncio.Event(), asyncio.Event()
    async with main.app.router.lifespan_context(main.app):
        db = service.db
        await create_account(db, extra_roots=[tmp_path])
        agent = await db.get_system_agent()
        now = datetime.now(UTC).isoformat()
        await db.save_application(app_id="chat", name="Chat", app_dir=str(tmp_path / "chat"), created_at=now,
                                  updated_at=now, user_id=agent["user_id"], agent_id=agent["id"])
        row = await db.get_application("chat")
        active, occupied = [
            await service.create_session(agent["id"], name, str(tmp_path), origin="app", app_id="chat", backend="codex")
            for name in ("active", "occupied")
        ]

        async def observe(event):
            if event.get("type") == "assistant_text" and event.get("session_id") == active.id:
                running.set()

        service.on_broadcast("running", observe)
        turn = await agents.begin_turn(row, conversation_id=active.id, message="keep running")
        await asyncio.wait_for(running.wait(), 5)
        executing = service.session_is_executing

        def is_busy(session):
            if session is occupied:
                busy.set()
                return True
            return executing(session)

        monkeypatch.setattr(service, "session_is_executing", is_busy)
        waiting = asyncio.create_task(agents.begin_turn(row, conversation_id=occupied.id, message="waiting"))
        await asyncio.wait_for(busy.wait(), 2)
        assert not waiting.done()
        drain = service.drain_turns
        observed = []

        async def drain_after_observation():
            try:
                done, _ = await asyncio.wait({waiting, new}, timeout=1)
                observed.append((len(done), turn.done.is_set(), len(agents.list_conversations("chat"))))
            finally:
                await drain()

        monkeypatch.setattr(service, "drain_turns", drain_after_observation)
        # Already runnable when lifespan yields to its first asynchronous cleanup.
        new = asyncio.create_task(agents.begin_turn(row, message="new"))

    results = await asyncio.gather(waiting, new, return_exceptions=True)
    assert observed[0] == (2, False, 2)
    assert all(isinstance(result, AppAgentError) and result.status_code == 503 for result in results)
    assert turn.done.is_set() and len(starts) == 1
    assert not agents.drain_blockers() and db._conn is None


@pytest.mark.asyncio
async def test_lifespan_retains_database_after_shutdown_command_write_failure(service, tmp_path, monkeypatch):
    starts = []
    synthetic_cli(monkeypatch, starts)
    ready = asyncio.Event()
    failure = OSError("Failed to record the shutdown result")

    async def observe(event):
        if event.get("type") == "assistant_text":
            ready.set()

    async def refuse_terminal(**kwargs):
        raise failure

    with pytest.raises(RuntimeError, match="session execution") as blocked:
        async with main.app.router.lifespan_context(main.app):
            db = service.db
            await create_account(db, extra_roots=[tmp_path])
            session = await service.create_session((await db.get_system_agent())["id"], backend="codex")
            service.on_broadcast("shutdown-ready", observe)
            receipt = await service.start_message(session.id, "wait for shutdown")
            await asyncio.wait_for(ready.wait(), 3)
            monkeypatch.setattr(db, "record_terminal", refuse_terminal)
            owner = service._session_owners[id(session)]
    assert blocked.value.__cause__ is failure and db._conn is not None
    assert (await receipt.wait()).state == "unavailable"
    assert owner.failed and owner.cleanup.done() and owner.cleanup.exception() is None
    await db.close()
    assert db._conn is None and starts == ["wait for shutdown"]


async def test_lifespan_joins_owner_failure_while_waiting_for_shutdown_completion(service, tmp_path, monkeypatch):
    starts = []
    synthetic_cli(monkeypatch, starts)
    ready = asyncio.Event()
    async with main.app.router.lifespan_context(main.app):
        db = service.db
        await create_account(db, extra_roots=[tmp_path])
        session = await service.create_session((await db.get_system_agent())["id"], backend="codex")

        failure = OSError("Failed to read the notice during result publication")

        async def observe(event):
            if event.get("session_id") != session.id:
                return
            if event.get("type") == "assistant_text":
                ready.set()
            if event.get("type") == "result":
                with pytest.raises(SessionOwnerUnavailable):
                    await service.retain_result_notice(session.id, "during-result", "Original notice")

        async def refuse_notice(*args):
            raise failure

        service.on_broadcast("shutdown-ready", observe)
        receipt = await service.start_message(session.id, "wait for shutdown")
        await asyncio.wait_for(ready.wait(), 3)
        monkeypatch.setattr(db, "has_delivery_notice", refuse_notice)
        owner = service._session_owners[id(session)]
        execution = owner.runtime.current
    assert owner.task.exception() is failure
    assert isinstance(execution.completed.exception(), SessionOwnerUnavailable)
    completion = await receipt.wait()
    assert completion.state == "completed" and completion.recording_state == "committed"
    assert completion.outcome.code == "service_shutdown"
    assert owner.failed and owner.cleanup.done() and owner.cleanup.exception() is None
    assert db._conn is None and starts == ["wait for shutdown"]


async def test_lifespan_shutdown_rejects_terminal_followup_and_records_service_interruption(
    service, tmp_path, monkeypatch,
):
    starts = []
    synthetic_cli(monkeypatch, starts)
    ready = asyncio.Event()
    deliveries = []

    async with main.app.router.lifespan_context(main.app):
        await create_account(service.db, extra_roots=[tmp_path])
        agent = await service.db.get_system_agent()
        parent = await service.create_session(agent["id"], "parent", str(tmp_path), backend="codex")
        child = await service.create_session(agent["id"], "child", str(tmp_path), backend="codex")

        async def observe(event):
            if event.get("session_id") != child.id:
                return
            if event.get("type") == "assistant_text":
                ready.set()
            if event.get("type") == "result":
                deliveries.append(await service.start_message(
                    parent.id, "terminal followup", source="delegation", delivery_id="terminal",
                ))

        service.on_broadcast("terminal-followup", observe)
        receipt = await service.start_message(child.id, "keep running")
        await asyncio.wait_for(ready.wait(), 5)

    completion = await receipt.wait()
    assert completion.outcome.status == "interrupted"
    assert completion.outcome.code == "service_shutdown"
    assert completion.recording_state == "committed"
    assert len(deliveries) == 1 and deliveries[0].disposition == "closed"
    assert (await deliveries[0].wait()).reason == "shutdown"
    assert starts == ["keep running"]


@pytest.mark.parametrize("case", ["root", "newer_independent", "stopped_steer"])
async def test_lifespan_records_the_latest_app_completion_before_closing_storage(
    service, tmp_path, monkeypatch, case,
):
    from server.sessions.owner_runtime import OwnerRuntime

    stopped_steer = case == "stopped_steer"
    starts = []
    synthetic_cli(monkeypatch, starts, None if stopped_steer else (
        "import json,sys\n"
        "print(json.dumps({'type':'thread.started','thread_id':'builder-thread'}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
        "for line in sys.stdin: pass\n"
    ))
    waiting, release = asyncio.Event(), asyncio.Event()
    prepared, release_preparation, projected = (asyncio.Event() for _ in range(3))
    builder = tmp_path / "builder"
    builder.mkdir()
    (builder / "index.html").write_text("<p>A completed artifact</p>")
    queued = None
    async with main.app.router.lifespan_context(main.app):
        db = service.db
        await create_account(db, extra_roots=[tmp_path])
        agent = await db.get_system_agent()
        session = await service.create_session(agent["id"], "Build", str(builder), backend="codex")
        now = datetime.now(UTC).isoformat()
        await db.save_application(app_id="builder", name="Builder", app_dir=str(builder),
                                  created_at=now, updated_at=now, user_id=session.user_id, session_id=session.id)
        discover, drain_turns = db.get_applications_for_session, service.drain_turns
        prepare = OwnerRuntime._prepare_steer

        async def hold_before_discovery(session_id, **options):
            if asyncio.current_task().get_name() == f"request-completion-{session.id}":
                waiting.set()
                await release.wait()
            return await discover(session_id, **options)

        async def release_at_drain():
            release.set()
            return await drain_turns()

        async def hold_preparation(runtime, *args):
            result = await prepare(runtime, *args)
            prepared.set()
            await release_preparation.wait()
            return result

        async def measure_projection(session_id, completion):
            await main.application_manager._on_completion(session_id, completion)
            if completion.input_request_id == root.request_id:
                projected.set()

        if stopped_steer:
            monkeypatch.setattr(OwnerRuntime, "_prepare_steer", hold_preparation)
            service.on_request_complete(main.application_manager.BROADCAST_KEY, measure_projection)
        else:
            monkeypatch.setattr(db, "get_applications_for_session", hold_before_discovery)
            monkeypatch.setattr(service, "drain_turns", release_at_drain)
        root = await service.start_message(session.id, "Build the artifact")
        try:
            if stopped_steer:
                async with asyncio.timeout(3):
                    while not session._steer_open:
                        await asyncio.sleep(.005)
                queued = await service.start_message(session.id, "Never send this steer", steerable=True)
                assert queued.disposition == "steered"
                await asyncio.wait_for(prepared.wait(), 3)
                assert await service.interrupt(session.id)
                release_preparation.set()
                await asyncio.wait_for(projected.wait(), 3)
                assert (await db.get_application("builder"))["status"] == "building"
                pending = await db.get_submission_for_request(session.id, queued.request_id)
                assert (pending["execution_state"], pending["receipt"]["disposition"]) == ("pending", "steered")
            else:
                await asyncio.wait_for(waiting.wait(), 3)
            completion = await root.wait()
            assert completion.outcome.status == ("interrupted" if stopped_steer else "success")
            assert completion.recording_state == "committed"
            if case == "newer_independent":
                await service.interrupt(session.id)
                queued = await service.start_message(session.id, "Revise the artifact", source="bg")
                assert queued.disposition == "accepted"
                pending = await db.get_submission_for_request(session.id, queued.request_id)
                assert pending["execution_state"] == "pending"
        except BaseException:
            release.set()
            release_preparation.set()
            raise

    assert starts == ["Build the artifact"]
    assert db._conn is None
    if queued is not None:
        assert (await queued.wait()).state == "shutdown"
    reopened = Database(settings.db_path)
    await reopened.initialize()
    try:
        application = await reopened.get_application("builder", include_latest_build=True)
        # Withdrawal changes the request outcome. The saved entry remains usable.
        assert application["status"] == "ready" and application["error"] is None
        latest = application["latest_build"]
        assert latest["request_id"] == (queued.request_id if case == "newer_independent" else root.request_id)
        assert latest["state"] == ("succeeded" if case == "root" else "interrupted")
        assert (application["last_built_at"] is None) == (case == "newer_independent")
        if queued is not None:
            stored = await reopened.get_submission_for_request(session.id, queued.request_id)
            assert (stored["execution_state"], stored["delivery_state"], stored["terminal"]) == ("withdrawn", "none", None)
        if case == "newer_independent":
            assert latest["error"] == "Withdrawn before execution started."
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_lifespan_shutdown_preserves_wiki_job_as_interrupted(service, tmp_path, monkeypatch):
    starts = []
    synthetic_cli(monkeypatch, starts)
    ready = asyncio.Event()

    async with main.app.router.lifespan_context(main.app):
        user, _ = await create_account(service.db, extra_roots=[tmp_path])
        curator = await AgentManager(service.db).create_agent(name="Curator", backend="codex", user_id=user["id"])
        vault = tmp_path / "vault"
        (vault / "Library").mkdir(parents=True)
        registry.configure(user["id"], vault, curator["id"])
        jobs = wiki_jobs.WikiJobs(user["id"])

        async def observe(event):
            if event.get("type") == "assistant_text":
                ready.set()

        service.on_broadcast("curator-ready", observe)
        job = jobs.maintain(
            "source", "# Material\nOriginal words.\n", "Preserve the original words.",
            [], "Library/note.md", [], "human",
        )
        await asyncio.wait_for(ready.wait(), 5)

    with pytest.raises(WikiError) as stopped:
        wiki_jobs.WikiJobs(user["id"])
    assert stopped.value.status == 503
    registry.resume_access()
    saved = wiki_jobs.WikiJobs(user["id"]).get(job["id"])
    assert saved["status"] == "interrupted"
    assert saved["items"][0]["status"] == "pending"
    assert len(starts) == 1


@pytest.mark.asyncio
async def test_user_stop_keeps_its_reason_when_service_shutdown_follows(service, tmp_path, monkeypatch):
    starts = []
    synthetic_cli(monkeypatch, starts)
    ready, paused, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    close_admission = service.close_admission

    def begin_shutdown():
        close_admission()
        release.set()

    monkeypatch.setattr(service, "close_admission", begin_shutdown)
    stopping = None
    try:
        async with main.app.router.lifespan_context(main.app):
            await create_account(service.db, extra_roots=[tmp_path])
            agent = await service.db.get_system_agent()
            session = await service.create_session(agent["id"], "Stop race", str(tmp_path), backend="codex")

            async def observe(event):
                if event.get("type") == "assistant_text":
                    ready.set()
                if (event.get("type") == "dispatch_state"
                        and event.get("dispatch_state", {}).get("paused") and not paused.is_set()):
                    paused.set()
                    await release.wait()

            service.on_broadcast("pause-gate", observe)
            receipt = await service.start_message(session.id, "running")
            await asyncio.wait_for(ready.wait(), 5)
            stopping = asyncio.create_task(service.interrupt(session.id))
            await asyncio.wait_for(paused.wait(), 5)
            assert not release.is_set()
        completion = await receipt.wait()
        assert completion.outcome.status == "interrupted"
        assert completion.outcome.code == "interrupted"
        assert completion.outcome.message == "(interrupted by user)"
    finally:
        release.set()
        if stopping is not None:
            await stopping


@pytest.mark.asyncio
async def test_unconfirmed_lifespan_keeps_selected_success_writer_and_database(service, tmp_path, monkeypatch):
    starts = []
    synthetic_cli(monkeypatch, starts, (
        "import json\nprint(json.dumps({'type':'thread.started','thread_id':'test-thread'}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
    ))
    entered, release = asyncio.Event(), asyncio.Event()
    receipt = None
    try:
        with pytest.raises(Exception) as failure:
            async with main.app.router.lifespan_context(main.app):
                await create_account(service.db, extra_roots=[tmp_path])
                agent = await service.db.get_system_agent()
                session = await service.create_session(agent["id"], "Selected result", str(tmp_path), backend="codex")
                record = service.db.record_terminal

                async def blocked_record(**kwargs):
                    entered.set()
                    await release.wait()
                    return await record(**kwargs)

                monkeypatch.setattr(service.db, "record_terminal", blocked_record)
                monkeypatch.setattr(service, "drain_turns", partial(service.drain_turns, timeout=.03))
                receipt = await service.start_message(session.id, "complete once")
                await asyncio.wait_for(entered.wait(), 5)
        assert "unconfirmed" in repr(failure.value)
        assert await service.db.count_messages(session.id) >= 1
        late = await service.start_message(session.id, "late return", source="bg")
        assert late.disposition == "closed"
        release.set()
        completion = await asyncio.wait_for(receipt.wait(), 5)
        assert completion.outcome.status == "success"
        assert completion.recording_state == "committed"
        assert starts == ["complete once"]
    finally:
        release.set()
        if receipt is not None:
            await asyncio.wait_for(receipt.wait(), 5)


@pytest.mark.asyncio
async def test_lifespan_retires_failed_writer_without_inventing_an_unconfirmed_result(
    service, tmp_path, monkeypatch, caplog,
):
    starts = []
    synthetic_cli(monkeypatch, starts, (
        "import json\n"
        "print(json.dumps({'type':'thread.started','thread_id':'completed-thread'}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
    ))
    terminal_events = []
    async with main.app.router.lifespan_context(main.app):
        async def record_terminal(**kwargs):
            # This failure precedes the real transaction. Driver uncertainty
            # has its separate subprocess fail-stop tests.
            raise OSError("synthetic terminal adapter failure")

        monkeypatch.setattr(service.db, "record_terminal", record_terminal)
        await create_account(service.db, extra_roots=[tmp_path])
        agent = await service.db.get_system_agent()
        session = await service.create_session(agent["id"], "completed", str(tmp_path), backend="codex")

        async def observe(event):
            if event.get("session_id") == session.id and event.get("type") == "result":
                terminal_events.append(event)

        service.on_broadcast("unconfirmed-terminal", observe)
        receipt = await service.start_message(session.id, "finish once")
        completion = await asyncio.wait_for(receipt.wait(), 5)
        assert completion.input_request_id == completion.request_id == receipt.request_id
        assert completion.state == "unavailable" and completion.outcome is None
        assert completion.recording_state == "none"
        assert completion.notification_state == "unavailable"
        assert await service.db.get_committed_terminal(session.id, receipt.request_id) is None
        retained = await service.db.load_messages(session.id)
        assert [row["content"] for row in retained if row["role"] == "user"] == ["finish once"]
    assert "synthetic terminal adapter failure" in caplog.text
    assert terminal_events == []
    assert service.db._conn is None
    reopened = Database(settings.db_path)
    await reopened.initialize()
    try:
        assert await reopened.load_messages(session.id) == retained
        assert await reopened.get_committed_terminal(session.id, receipt.request_id) is None
    finally:
        await reopened.close()
    assert starts == ["finish once"]


@pytest.mark.asyncio
async def test_lifespan_joins_retirement_already_started_by_held_reaper(
    service, tmp_path, monkeypatch,
):
    from server.harness import run as run_module
    from server.sessions import processes

    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    drain = run_module.drain_process_pipes
    drained = []

    async def delayed_drain(process):
        await drain(process)
        drained.append(process.pid)
        entered.set()
        await release.wait()
        finished.set()

    monkeypatch.setattr(run_module, "drain_process_pipes", delayed_drain)
    starts = []
    synthetic_cli(monkeypatch, starts, (
        "import json,sys\n"
        "print(json.dumps({'type':'thread.started','thread_id':'held-thread'}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
        "for line in sys.stdin: pass\n"
    ))
    monkeypatch.setattr(processes, "_REAPER_INTERVAL_SECONDS", .01)
    monkeypatch.setattr(processes, "_HELD_PROCESS_IDLE_SECONDS", 0)
    # Both shutdown joins must expire before the Run's independent pipe deadline.
    monkeypatch.setattr(processes, "_HELD_STOP_TIMEOUT", .05)
    monkeypatch.setattr(service, "drain_turns", partial(service.drain_turns, timeout=.03))
    try:
        with pytest.raises(Exception) as failure:
            async with main.app.router.lifespan_context(main.app):
                await create_account(service.db, extra_roots=[tmp_path])
                agent = await service.db.get_system_agent()
                session = await service.create_session(agent["id"], "held", str(tmp_path), backend="codex")
                receipt = await service.start_message(session.id, "finish and hold")
                completion = await asyncio.wait_for(receipt.wait(), 5)
                assert completion.outcome.status == "success"
                await asyncio.wait_for(entered.wait(), 5)
        assert "unconfirmed" in repr(failure.value)
        assert not finished.is_set()
        assert await service.db.count_messages(session.id) > 0
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 5)
    await service.drain_turns(timeout=5)
    assert len(drained) == 1
    assert starts == ["finish and hold"]
