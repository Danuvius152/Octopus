"""Tests for the agent-scoped ScheduleRunner (agent-refactor.md §5.3/§5.6)."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apscheduler.events import EVENT_JOB_MAX_INSTANCES
from apscheduler.schedulers import base as apscheduler_base
from apscheduler.triggers import cron as apscheduler_cron
from httpx import ASGITransport, AsyncClient

from server import scheduler
from server.agent_manager import AgentManager
from server.database import Database
from server.db.base import DatabaseBusy
from server.db.schedules import ScheduleFire
from server.knowledge import decode_context, encode, for_account
from server.scheduler import ScheduleRunner
from server.session_manager import SessionManager
from server.session_operations import source_submission_client_id
from server.users import UserManager
from tests.accounts import create_account
from tests.claude_runtime import SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.fake_run import capture_model_runs
from tests.native_app_server import native_runtime as native_runtime
from tests.request_metrics import lose_withdrawal_confirmation
from tests.request_metrics import outcomes as outcomes
from tests.schedule_support import dispatch_schedule, schedule_job
from tests.schedule_support import save_schedule as save_schedule
from tests.session_runtime import wait_dispatch_idle


@pytest.fixture
async def setup(tmp_path, monkeypatch, stable_test_master_key, initialize_without_message_prewarm):
    db = Database(":memory:")
    await initialize_without_message_prewarm(db)
    await create_account(db, extra_roots=[tmp_path])
    mgr = SessionManager()
    await mgr.initialize(db)
    host_zone = ZoneInfo("America/Los_Angeles")
    monkeypatch.setattr(apscheduler_base, "get_localzone", lambda: host_zone)
    monkeypatch.setattr(apscheduler_cron, "get_localzone", lambda: host_zone)
    runner = ScheduleRunner(mgr, db)
    try:
        yield mgr, db, runner
    finally:
        if runner._scheduler.running:
            await runner.shutdown()
        await db.close()


async def test_agent_restore_rereads_only_selected_schedules_after_a_concurrent_edit(setup):
    manager, db, runner = setup
    first = await db.get_system_agent()
    owner, _ = await create_account(db, username="second-planner")
    second = await db.get_system_agent(owner["id"])
    for identifier, agent in [("one", first), ("two", first), ("other", second)]:
        await save_schedule(db, schedule_id=identifier, agent_id=agent["id"], name=identifier,
                            prompt="Check", interval_seconds=600, created_at="2026-01-01T00:00:00+00:00")
    await runner.initialize(paused=True)
    untouched = schedule_job(runner, "other")
    assert untouched and schedule_job(runner, "one") and schedule_job(runner, "two")
    reads = []
    await db.conn.set_trace_callback(reads.append)
    try:
        await runner.suspend_agent("empty")
        await runner.restore_agent("empty")
        manager._closed_agents.add(first["id"])
        await runner.suspend_agent(first["id"])
        assert schedule_job(runner, "one") is None and schedule_job(runner, "two") is None
        manager._closed_agents.remove(first["id"])
        async with runner._registration_lock:
            restoring = asyncio.create_task(runner.restore_agent(first["id"]))
            async with asyncio.timeout(3):
                while not runner._control_tasks:
                    await asyncio.sleep(0)
            await db.update_schedule("one", interval_seconds=1200)
            await db.update_schedule("two", enabled=False)
        await restoring
    finally:
        await db.conn.set_trace_callback(None)
    assert schedule_job(runner, "one").trigger.interval.total_seconds() == 1200
    assert schedule_job(runner, "two") is None
    assert schedule_job(runner, "other") is untouched
    selections = [sql for sql in reads if "FROM schedules" in sql and sql.startswith("SELECT")]
    assert selections and all(" WHERE " in sql.partition("FROM schedules")[2] for sql in selections)


@pytest.mark.asyncio
async def test_scheduler_shutdown_waits_for_its_cancelled_callback_cleanup(setup):
    mgr, db, runner = setup
    agent = await db.get_system_agent()
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def scheduled_callback():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            await db.update_schedule("shutdown-schedule", name="cleanup-confirmed")

    await save_schedule(db,
        schedule_id="shutdown-schedule", agent_id=agent["id"], name="shutdown",
        prompt="do it", interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00",
    )
    await runner.initialize()
    runner._scheduler.add_job(scheduled_callback, "date", id="cleanup-test")
    stopping = None
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        stopping = asyncio.create_task(runner.shutdown())
        await asyncio.wait_for(cleaning.wait(), timeout=5)

        assert not stopping.done(), "scheduler returned while its callback still owned a DB write"
        release.set()
        await stopping
        assert (await db.load_schedules())[0]["name"] == "cleanup-confirmed"
    finally:
        release.set()
        if stopping is not None:
            await stopping
        else:
            await runner.shutdown()


@pytest.mark.asyncio
async def test_scheduler_shutdown_closes_admission_before_awaiting(setup):
    _mgr, db, runner = setup
    agent = await db.get_system_agent()
    await save_schedule(db,
        schedule_id="too-late", agent_id=agent["id"], name="late", prompt="late",
        interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00",
    )

    runner.begin_shutdown()

    with pytest.raises(RuntimeError, match="shutting down"):
        await runner.reconcile((await db.load_schedules())[0]["id"])
    with pytest.raises(RuntimeError, match="shutting down"):
        await runner.initialize()
    await runner.shutdown()


@pytest.mark.parametrize("refusal", ["definition", "closed_work"])
async def test_shutdown_accepts_a_rolled_back_definition_refusal(setup, refusal):
    import uuid

    from server.db.schedules import ScheduleChangedError
    from server.knowledge import AdmittedRequest
    from server.mcp_identity import close_work

    _mgr, db, runner = setup
    agent = await db.get_system_agent()
    await save_schedule(db, schedule_id="conflicting-edit", agent_id=agent["id"],
                        name="original", prompt="check", interval_seconds=3600,
                        created_at="2026-01-01T00:00:00+00:00")
    await runner.initialize(paused=True)
    original = await db.get_schedule_definition("conflicting-edit")
    work_id = uuid.uuid4().hex
    context = for_account(session_id="requesting-session", request_id="edit", user_id=agent["user_id"], prompt="check")
    request = AdmittedRequest(context.origin, context, work_id)
    async with db.transaction(write=True) as tx:
        if refusal == "definition":
            await tx.execute("DELETE FROM schedules WHERE id=?", ("conflicting-edit",))
        edit = asyncio.create_task(runner.update(original, {"interval_seconds": 7200}, request=request))
        async with asyncio.timeout(3):
            while not runner._control_tasks:
                await asyncio.sleep(0)
        runner.begin_shutdown()
        if refusal == "closed_work":
            close_work(work_id)
    with pytest.raises(ScheduleChangedError if refusal == "definition" else ValueError):
        await edit
    await runner.shutdown()
    assert not runner.drain_blockers()
    assert await db.get_schedule_definition("conflicting-edit") == (None if refusal == "definition" else original)
    assert db.health.cause is None


@pytest.mark.parametrize("phase", ["write", "registration"])
async def test_shutdown_retains_non_domain_control_failures(setup, monkeypatch, phase):
    from server.scheduler import ScheduleRegistrationError

    _mgr, db, runner = setup
    agent = await db.get_system_agent()
    await save_schedule(db, schedule_id="failed-control", agent_id=agent["id"],
                        name="original", prompt="check", interval_seconds=3600,
                        created_at="2026-01-01T00:00:00+00:00")
    await runner.initialize(paused=True)
    original = await db.get_schedule_definition("failed-control")
    written, release = asyncio.Event(), asyncio.Event()
    update = db.update_schedule

    async def held_write(*args, **kwargs):
        await update(*args, **kwargs)
        written.set()
        await release.wait()
        if phase == "write":
            raise OSError("write confirmation failed")

    def failed_registration(*args, **kwargs):
        raise ValueError("invalid registration")

    monkeypatch.setattr(db, "update_schedule", held_write)
    if phase == "registration":
        monkeypatch.setattr(runner._scheduler, "add_job", failed_registration)
    edit = asyncio.create_task(runner.update(original, {"interval_seconds": 7200}))
    try:
        await asyncio.wait_for(written.wait(), 3)
        runner.begin_shutdown()
    finally:
        release.set()
    with pytest.raises(OSError if phase == "write" else ScheduleRegistrationError):
        await edit
    with pytest.raises(ExceptionGroup, match="cleanup failed"):
        await runner.shutdown()
    assert await db.get_schedule_definition("failed-control") == {**original, "interval_seconds": 7200}
    assert len(runner._shutdown_controls) == 1
    assert runner._shutdown_controls[0].exception() is not None


@pytest.mark.parametrize("operation", ["edit", "create", "delete"])
async def test_shutdown_retains_admitted_control_until_registration_finishes(setup, operation):
    mgr, db, runner = setup
    agent = await db.get_system_agent()
    fields = dict(schedule_id="owned-control", agent_id=agent["id"], name="owned", prompt="check",
                  interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00")
    await save_schedule(db, **fields)
    await runner.initialize(paused=True)
    row = await db.get_schedule_definition("owned-control")
    await runner._registration_lock.acquire()
    if operation == "create":
        fields.update(schedule_id="owned-create", knowledge_context=row["knowledge_context"])
        change = runner.create(**fields)
        identifier = "owned-create"
    else:
        identifier = "owned-control"
        change = runner.delete(identifier) if operation == "delete" else runner.update(row, {"interval_seconds": 7200})
    waiter = asyncio.create_task(change)
    try:
        async with asyncio.timeout(3):
            while True:
                current = await db.get_schedule_definition(identifier)
                if (operation == "delete" and current is None or operation == "create" and current is not None
                        or operation == "edit" and current["interval_seconds"] == 7200):
                    break
                await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        runner.begin_shutdown()
        with pytest.raises(TimeoutError, match="control retirement unconfirmed"):
            await runner.shutdown(timeout=.01)
        assert runner._scheduler.running, "A pending control still needs the original scheduler"
        assert any(identifier in blocker for blocker in runner.drain_blockers())
        with pytest.raises(RuntimeError, match="shutting down"):
            await runner.delete(identifier)
    finally:
        runner._registration_lock.release()
        await asyncio.gather(waiter, return_exceptions=True)
        await runner.shutdown()
    assert not runner.drain_blockers()
    restored = ScheduleRunner(mgr, db)
    try:
        await restored.initialize(paused=True)
        job = restored._scheduler.get_job(identifier)
        if operation == "delete":
            assert job is None
        else:
            assert job.trigger.interval.total_seconds() == (7200 if operation == "edit" else 3600)
    finally:
        await restored.shutdown()


async def test_delete_is_owned_before_waiting_for_the_database_lock(setup):
    _mgr, db, runner = setup
    agent = await db.get_system_agent()
    await save_schedule(db, schedule_id="delete-owned", agent_id=agent["id"], name="owned", prompt="check",
                        interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00")
    await runner.initialize(paused=True)
    async with db._write_lock:
        waiter = asyncio.create_task(runner.delete("delete-owned"))
        async with asyncio.timeout(3):
            while not runner.drain_blockers():
                await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        # Deleting a trigger before obtaining authority to delete the definition
        # would leave the durable plan enabled if its waiter disappeared here.
        assert runner._scheduler.get_job("delete-owned") is not None
        async with runner._registration_lock:
            pass
    async with asyncio.timeout(3):
        while await db.get_schedule_definition("delete-owned") is not None:
            await asyncio.sleep(0)
    async with runner._registration_lock:
        assert runner._scheduler.get_job("delete-owned") is None


async def test_runner_restart_rebuilds_from_reopened_persistent_definitions(tmp_path):
    path = tmp_path / "schedules.db"
    db = Database(str(path))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    runner = ScheduleRunner(manager, db)
    agent = await db.get_system_agent()
    context = for_account(session_id="definition", request_id="definition", user_id=agent["user_id"], prompt="check")
    await runner.initialize(paused=True)
    try:
        for identifier in ("retained", "disabled", "deleted"):
            await runner.create(identifier, agent_id=agent["id"], name=identifier, prompt="check",
                                interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00",
                                knowledge_context=encode(context))
        await runner.update(await db.get_schedule_definition("retained"), {"interval_seconds": 7200})
        await runner.update(await db.get_schedule_definition("disabled"), {"enabled": False})
        await runner.delete("deleted")
    finally:
        await runner.shutdown()
        await db.close()
    restored_db = Database(str(path))
    await restored_db.initialize()
    restored_manager = SessionManager()
    await restored_manager.initialize(restored_db)
    restored = ScheduleRunner(restored_manager, restored_db)
    try:
        await restored.initialize(paused=True)
        assert restored._scheduler.get_job("retained").trigger.interval.total_seconds() == 7200
        assert restored._scheduler.get_job("disabled") is None
        assert restored._scheduler.get_job("deleted") is None
    finally:
        await restored.shutdown()
        await restored_db.close()


@asynccontextmanager
async def open_schedule_database(path):
    db = Database(str(path))
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


async def test_restart_rechecks_unconsumed_date_and_resets_cadence_after_credential_repair(tmp_path, monkeypatch, schedule_clock):
    from server.crypto import encrypt

    path = tmp_path / "unconsumed.db"
    schedule_clock.current = datetime(2035, 1, 1, 12, tzinfo=UTC)
    due = "2020-01-01T00:00:00Z"
    delivery = f"schedule:repair:{due}"
    for restart in (False, True):
        async with open_schedule_database(path) as db:
            if not restart:
                owner, _ = await create_account(db, extra_roots=[tmp_path])
                agent = await db.get_system_agent(owner["id"])
                await db.save_credential("selected", "claude-code", "Saved", "api_key", "unused", due, user_id=owner["id"])
                await db.update_agent(agent["id"], backend="claude-code", credential_id="selected")
                async with db.transaction() as tx:
                    await tx.execute("DELETE FROM credential_secrets WHERE credential_id='selected'")
                await save_schedule(db, schedule_id="repair", agent_id=agent["id"], name="Repair", prompt="Once",
                                    run_at=due, created_at=due)
                await save_schedule(db, schedule_id="cadence", agent_id=agent["id"], name="Cadence", prompt="Periodic",
                                    interval_seconds=60, created_at=due)
            manager = SessionManager()
            await manager.initialize(db)
            runner = ScheduleRunner(manager, db)
            runs = capture_model_runs(manager, monkeypatch)
            try:
                await runner.initialize(paused=True)
                assert datetime.fromisoformat(runner.next_run_at("repair")) == schedule_clock.current
                assert datetime.fromisoformat(runner.next_run_at("cadence")) == schedule_clock.current + timedelta(minutes=1)
                if not restart:
                    for key in ("repair", "cadence"):
                        await dispatch_schedule(runner, key)
                    assert not runs and await manager.source_receipt("schedule", delivery) is None
                    assert (await db.get_schedule_definition("cadence"))["active_fire_id"] is None
                    assert datetime.fromisoformat(runner.next_run_at("repair")) == schedule_clock.current + timedelta(seconds=5)
                    schedule_clock.current += timedelta(hours=2)
                else:
                    key = await UserManager(db).data_key_for(owner["id"])
                    await db.update_credential("selected", secret_encrypted=encrypt("repaired", key))
                    await dispatch_schedule(runner, "repair")
                    _, receipt = await manager.source_receipt("schedule", delivery)
                    assert (await receipt.wait()).outcome.status == "success"
                    assert [item.request_id for item in runs] == [receipt.request_id]
                    assert await db.get_schedule_definition("repair") is None
            finally:
                await runner.shutdown()


@asynccontextmanager
async def schedule_http(monkeypatch, manager, runner, account_token):
    from server import deps
    from server.main import app
    from server.routers import schedules as routes

    with monkeypatch.context() as bindings:
        bindings.setattr(deps, "_user_manager", UserManager(manager.db))
        bindings.setitem(app.dependency_overrides, deps.get_session_manager, lambda: manager)
        bindings.setattr(routes, "_db", manager.db)
        bindings.setattr(routes, "_runner", runner)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers={"Authorization": f"Bearer {account_token}"}) as client:
            yield client


async def schedule_read(client, schedule_id):
    response = await client.get("/api/schedules")
    assert response.status_code == 200, response.text
    return next(row for row in response.json() if row["id"] == schedule_id)


async def wait_for_active_schedule(client, schedule_id):
    async with asyncio.timeout(3):
        while True:
            row = await schedule_read(client, schedule_id)
            if row["active_fire_id"] is not None:
                return row
            await asyncio.sleep(0)


async def cancel_schedule_fire(client, row, **options):
    return await client.post(f"/api/schedules/{row['id']}/active-fire/cancel", json={
        "fire_id": row["active_fire_id"], "request_id": row["active_request_id"],
    }, **options)


async def test_account_cancels_only_the_queued_fire_over_http(setup, monkeypatch):
    from server.mcp_identity import mint

    manager, db, runner = setup
    users = UserManager(db)
    other_token = await users.issue_token((await db.get_system_agent())["user_id"])
    member = await users.create_user(username="planner", password="password1")
    agent = await db.get_system_agent(member["id"])
    token = await users.issue_token(member["id"])
    origin = await manager.create_session(agent["id"])
    await save_schedule(db, schedule_id="queued-cancel", agent_id=agent["id"], name="Reminder", prompt="Schedule",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T00:00:00+00:00")
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    human = await manager.start_message(origin.id, "Keep working")
    firing = asyncio.create_task(dispatch_schedule(runner, "queued-cancel"))
    try:
        async with schedule_http(monkeypatch, manager, runner, token) as client:
            active = await wait_for_active_schedule(client, "queued-cancel")
            async with asyncio.timeout(3):
                while not runs:
                    await asyncio.sleep(0)
            original = runs[0]
            mcp = mint(origin.id, user_id=agent["user_id"], run_lease_id=original.run_lease_id,
                       work_id=original.work_id)
            mcp_headers = {"Authorization": f"Bearer {mcp}"}
            read = await client.get("/api/schedules", headers=mcp_headers)
            assert read.status_code == 401
            request = client.build_request("POST", "/api/schedules/queued-cancel/active-fire/cancel",
                                           params={"token": token}, json={"fire_id": active["active_fire_id"],
                                                                          "request_id": active["active_request_id"]})
            del request.headers["Authorization"]
            assert (await client.send(request)).status_code == 401
            with monkeypatch.context() as auth:
                async def unexpected_cancel(*args, **kwargs):
                    pytest.fail("Unauthorised cancellation reached the session Owner")

                auth.setattr(manager, "cancel_request", unexpected_cancel)
                assert (await cancel_schedule_fire(client, active, headers=mcp_headers)).status_code == 401
                assert (await cancel_schedule_fire(client, active, headers={"Authorization": f"Bearer {other_token}"})).status_code == 404
                assert (await cancel_schedule_fire(client, {**active, "active_request_id": human.request_id})).status_code == 409
            assert (await schedule_read(client, "queued-cancel"))["active_fire_id"] == active["active_fire_id"]
            assert manager.dispatch_snapshot(origin.id)["active_request_id"] == human.request_id
            assert not original.release.is_set()

            response = await cancel_schedule_fire(client, active)
            assert response.status_code == 204, response.text
            await asyncio.wait_for(asyncio.shield(firing), 3)
            completed = await schedule_read(client, "queued-cancel")
            assert completed["active_fire_id"] is None
            assert completed["last_completed_fire_id"] == active["active_fire_id"]
            assert completed["last_run_outcome"] == "cancelled_before_start"
            assert completed["last_completed_at"] is not None
            assert completed["last_run_session_id"] == origin.id
            row = await db.get_submission_for_request(origin.id, active["active_request_id"])
            assert (row["execution_state"], row["delivery_state"], row["native_inputs"]) == ("withdrawn", "none", [])
            assert [run.request_id for run in runs] == [human.request_id]
            assert not original.release.is_set()
            assert (await cancel_schedule_fire(client, active)).status_code == 409
            original.release.set()
            assert (await asyncio.wait_for(human.wait(), 3)).outcome.status == "success"
    finally:
        for pending in manager.dispatch_snapshot(origin.id)["items"]:
            await manager.cancel_request(origin.id, pending["request_id"])
        for run in runs:
            run.release.set()
        await asyncio.wait_for(human.wait(), 3)
        await asyncio.wait_for(firing, 3)
        await manager.await_session_execution(origin.id, timeout=3)


@pytest.mark.parametrize("race", ["started", "replaced", "deleted", "busy"])
async def test_active_fire_is_rechecked_by_the_original_owner(setup, monkeypatch, race):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    token = await UserManager(db).issue_token(agent["user_id"])
    origin = await manager.create_session(agent["id"])
    schedule_id = "cancel-race"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Schedule",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T00:00:00+00:00")
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    cancel = manager.cancel_request
    reached, deliver = asyncio.Event(), asyncio.Event()
    stopping, finish_stop = asyncio.Event(), asyncio.Event()

    async def hold_after_http_check(*args, **kwargs):
        if kwargs.get("schedule_fire") is not None:
            reached.set()
            await deliver.wait()
        return await cancel(*args, **kwargs)

    async def wait_for_runs(count):
        async with asyncio.timeout(3):
            while len(runs) < count:
                await asyncio.sleep(0)
        return runs[count - 1]

    monkeypatch.setattr(manager, "cancel_request", hold_after_http_check)
    human = await manager.start_message(origin.id, "Original human request")
    fires = [asyncio.create_task(dispatch_schedule(runner, schedule_id))]
    click = None
    try:
        async with schedule_http(monkeypatch, manager, runner, token) as client:
            first = await wait_for_active_schedule(client, schedule_id)
            manual = await wait_for_runs(1)
            click = asyncio.create_task(cancel_schedule_fire(client, first))
            await asyncio.wait_for(reached.wait(), 3)

            if race == "busy":
                from functools import partial

                # Wait on a real occupied transaction after account and route validation.
                async with db.transaction(write=True):
                    with monkeypatch.context() as contention:
                        contention.setattr(db, "transaction", partial(db.transaction, lock_timeout=0.05))
                        deliver.set()
                        response = await asyncio.wait_for(asyncio.shield(click), 3)
                assert response.status_code == 503, response.text
                assert db.health.cause is None
                assert not manual.release.is_set()
                assert (await schedule_read(client, schedule_id))["active_fire_id"] == first["active_fire_id"]
                assert (await cancel_schedule_fire(client, first)).status_code == 204
                manual.release.set()
                assert (await asyncio.wait_for(human.wait(), 3)).outcome.status == "success"
                return

            manual.release.set()
            target = await wait_for_runs(2)
            assert target.request_id == first["active_request_id"]
            assert (await asyncio.wait_for(human.wait(), 3)).outcome.status == "success"

            replacement = None
            if race == "replaced":
                target.release.set()
                await asyncio.wait_for(asyncio.shield(fires[0]), 3)
                fires.append(asyncio.create_task(dispatch_schedule(runner, schedule_id)))
                current = await wait_for_active_schedule(client, schedule_id)
                replacement = await wait_for_runs(3)
                assert current["active_fire_id"] != first["active_fire_id"]
                assert replacement.request_id == current["active_request_id"]
            elif race == "deleted":
                deleted = await client.delete(f"/api/schedules/{schedule_id}")
                assert deleted.status_code == 204
            else:
                stop = target._stop_process

                async def hold_retirement():
                    stopping.set()
                    await finish_stop.wait()
                    await stop()

                monkeypatch.setattr(target, "_stop_process", hold_retirement)

            unrelated = await manager.start_message(origin.id, "Follow-up human request")
            deliver.set()
            if race == "started":
                await asyncio.wait_for(stopping.wait(), 3)
                assert (await schedule_read(client, schedule_id))["active_fire_id"] == first["active_fire_id"]
                assert not click.done() and not fires[0].done()
                fire = ScheduleFire.from_active(first)
                _, receipt = await manager.source_receipt("schedule", fire.delivery_id)
                assert receipt.execution.driver_state == "pending"
                assert origin._delivery_receipts[fire.delivery_id].execution is receipt.execution
                finish_stop.set()
            response = await asyncio.wait_for(asyncio.shield(click), 3)
            assert response.status_code == (204 if race == "started" else 409), response.text
            if race == "started":
                await asyncio.wait_for(asyncio.shield(fires[0]), 3)
                completed = await schedule_read(client, schedule_id)
                assert completed["last_completed_fire_id"] == first["active_fire_id"]
                assert completed["last_run_outcome"] == "interrupted"
                assert receipt.execution.driver_state == "proven"
                assert fire.delivery_id not in origin._delivery_receipts
            elif replacement is not None:
                assert not replacement.release.is_set()
                assert (await schedule_read(client, schedule_id))["active_fire_id"] == current["active_fire_id"]
                replacement.release.set()
            else:
                assert not target.release.is_set()
                target.release.set()

            last = await wait_for_runs(4 if replacement is not None else 3)
            assert last.request_id == unrelated.request_id and not last.release.is_set()
            last.release.set()
            assert (await asyncio.wait_for(unrelated.wait(), 3)).outcome.status == "success"
    finally:
        deliver.set()
        finish_stop.set()
        if click is not None:
            await asyncio.gather(click, return_exceptions=True)
        for pending in manager.dispatch_snapshot(origin.id)["items"]:
            await cancel(origin.id, pending["request_id"])
        for run in runs:
            run.release.set()
        await asyncio.wait_for(asyncio.gather(*fires), 3)
        await manager.await_session_execution(origin.id, timeout=3)


@pytest.mark.parametrize(("operation", "reason"), [
    ("cancel", "cancelled_before_start"), ("archive", "archived"), ("delete", "deleted"),
])
async def test_a_stopped_native_preparation_publishes_unsent_evidence(setup, monkeypatch, operation, reason):
    from tests.fake_run import FakeRunBase

    manager, db, runner = setup
    agent = await db.get_system_agent()
    token = await UserManager(db).issue_token(agent["user_id"])
    origin = await manager.create_session(agent["id"], backend="antigravity-cli")
    schedule_id = "cancel-preparation"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Schedule",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T00:00:00+00:00")
    preparing, proceed = asyncio.Event(), asyncio.Event()
    stopping, retired = asyncio.Event(), asyncio.Event()

    async def hold_before_write(self, prompt, resume_id):
        stop_process = self._stop_process

        async def hold_retirement():
            stopping.set()
            await retired.wait()
            await stop_process()

        monkeypatch.setattr(self, "_stop_process", hold_retirement)
        preparing.set()
        await proceed.wait()

    runs = capture_model_runs(manager, monkeypatch)
    monkeypatch.setattr(FakeRunBase, "_prepare_scripted_input", hold_before_write)
    firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    control = None
    try:
        await asyncio.wait_for(preparing.wait(), 3)
        async with schedule_http(monkeypatch, manager, runner, token) as client:
            active = await wait_for_active_schedule(client, schedule_id)
            if operation == "cancel":
                control = asyncio.create_task(cancel_schedule_fire(client, active))
            elif operation == "archive":
                control = asyncio.create_task(client.post(f"/api/sessions/{origin.id}/archive?replace=false"))
            else:
                control = asyncio.create_task(client.delete(f"/api/sessions/{origin.id}"))
            await asyncio.wait_for(stopping.wait(), 3)
            await asyncio.wait_for(asyncio.shield(firing), 3)
            completed = await schedule_read(client, schedule_id)
            row = await db.get_submission_for_request(origin.id, active["active_request_id"])
            assert (row["execution_state"], row["reason_code"]) == ("withdrawn", reason)
            assert [proof["state"] for proof in row["native_inputs"]] == ["not_sent"]
            assert not runs
            assert completed["last_completed_fire_id"] == active["active_fire_id"]
            assert completed["last_run_reason"] == reason
            assert completed["last_run_outcome"] == (reason if operation == "cancel" else "withdrawn")
            assert completed["last_completed_at"] == row["withdrawn_at"] == row["terminal_created_at"]
            assert completed["last_completed_at"] is not None
            if operation == "cancel":
                assert (await asyncio.wait_for(asyncio.shield(control), 2)).status_code == 204
                assert manager.session_is_executing(origin)
            else:
                assert not control.done()
            retired.set()
            assert (await asyncio.wait_for(asyncio.shield(control), 3)).status_code == 204
    finally:
        proceed.set()
        retired.set()
        if control is not None:
            await asyncio.wait_for(asyncio.gather(control, return_exceptions=True), 3)
        await asyncio.wait_for(firing, 3)
        await manager.await_session_execution(origin.id, timeout=3)


@pytest.mark.parametrize("backend", ["antigravity-cli", "claude-code"])
async def test_schedule_cancellation_settles_before_the_original_preparation_drains(setup, monkeypatch, backend, outcomes):
    from server.sessions.owner_runtime import OwnerRuntime

    manager, db, runner = setup
    agent = await db.get_system_agent()
    token = await UserManager(db).issue_token(agent["user_id"])
    origin = await manager.create_session(agent["id"], backend=backend)
    schedule_id = "during-preparation"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Schedule",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T00:00:00+00:00")
    preparing, release = asyncio.Event(), asyncio.Event()
    prepare = OwnerRuntime._prepare_input

    async def held_preparation(self, configured, request, execution):
        result = await prepare(self, configured, request, execution)
        if request.source == "schedule":
            preparing.set()
            await release.wait()
        return result

    runs = capture_model_runs(manager, monkeypatch)
    monkeypatch.setattr(OwnerRuntime, "_prepare_input", held_preparation)
    firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    control = None
    try:
        await asyncio.wait_for(preparing.wait(), 3)
        async with schedule_http(monkeypatch, manager, runner, token) as client:
            active = await wait_for_active_schedule(client, schedule_id)
            control = asyncio.create_task(cancel_schedule_fire(client, active))
            await asyncio.wait_for(asyncio.shield(firing), 2)
            snapshot = await schedule_read(client, schedule_id)
            original = await db.get_submission_for_request(origin.id, active["active_request_id"])
            reason = "cancelled_before_start"
            assert (original["execution_state"], original["delivery_state"], original["reason_code"]) == ("withdrawn", "none", reason)
            assert (snapshot["last_run_reason"], snapshot["last_completed_fire_id"], snapshot["last_completed_at"]) == (
                reason, active["active_fire_id"], original["withdrawn_at"],
            )
            assert snapshot["last_completed_at"] is not None
            assert snapshot["last_run_outcome"] == reason
            assert not runs
            assert (await asyncio.wait_for(asyncio.shield(control), 2)).status_code == 204
            assert manager.session_is_executing(origin), "The original preparation still needs to retire"
            assert [(r.request_id, r.outcome) for r in outcomes] == [(active["active_request_id"], "not_executed")]
            fire = ScheduleFire.from_active(active)
            assert fire is not None
            _, receipt = await manager.source_receipt("schedule", fire.delivery_id)
            assert receipt.execution is not None and receipt.execution.driver_state == "pending"
            assert fire.delivery_id in origin._delivery_receipts
            release.set()
            await asyncio.wait_for(receipt.execution.wait_driver(), 3)
            assert fire.delivery_id not in origin._delivery_receipts
    finally:
        release.set()
        if control is not None:
            await asyncio.wait_for(asyncio.gather(control, return_exceptions=True), 3)
        await asyncio.wait_for(firing, 3)
        await manager.await_session_execution(origin.id, timeout=3)


@pytest.mark.parametrize("failure", ["after_commit", "during_commit", "rollback"])
async def test_schedule_withdrawal_evidence_survives_owner_exit(setup, monkeypatch, outcomes, failure):
    from server.sessions.owner import SessionOwnerUnavailable
    from server.sessions.owner_runtime import OwnerRuntime

    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"])
    schedule_id = "lost-withdrawal"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Schedule",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T00:00:00+00:00")
    preparing, release = asyncio.Event(), asyncio.Event()
    prepare = OwnerRuntime._prepare_input

    async def hold(self, configured, request, execution):
        result = await prepare(self, configured, request, execution)
        preparing.set()
        await release.wait()
        return result

    runs = capture_model_runs(manager, monkeypatch)
    monkeypatch.setattr(OwnerRuntime, "_prepare_input", hold)
    lose_withdrawal_confirmation(db, monkeypatch, "withdraw_unsent_schedule_input", failure, True)
    firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    try:
        await asyncio.wait_for(preparing.wait(), 3)
        fire = ScheduleFire.from_active(await db.get_schedule_definition(schedule_id))
        assert fire is not None
        with pytest.raises(SessionOwnerUnavailable):
            await manager.cancel_request(origin.id, fire.request_id, schedule_fire=fire)
    finally:
        release.set()
        await asyncio.wait_for(firing, 3)
        await manager.drain_turns()
    assert not runs
    expected = "unconfirmed" if failure == "rollback" else "not_executed"
    if failure != "rollback":
        row = await db.get_schedule_definition(schedule_id)
        assert (row["last_completed_fire_id"], row["last_run_outcome"]) == (fire.fire_id, "cancelled_before_start")
    else:
        original = await db.get_submission_for_request(origin.id, fire.request_id)
        assert original["withdrawn_at"] is None
    assert [(r.request_id, r.outcome) for r in outcomes] == [(fire.request_id, expected)]


@pytest.mark.parametrize("started", [False, True])
async def test_fire_cancellation_write_contention_preserves_the_owner_and_human_queue(setup, monkeypatch, started):
    from functools import partial

    from server.sessions.owner_runtime import OwnerRuntime

    manager, db, runner = setup
    agent = await db.get_system_agent()
    token = await UserManager(db).issue_token(agent["user_id"])
    origin = await manager.create_session(agent["id"])
    schedule_id = "cancel-write-contention"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Scheduled work",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T00:00:00+00:00")
    preparing, release_preparation = asyncio.Event(), asyncio.Event()
    before_write, allow_write, busy_write = asyncio.Event(), asyncio.Event(), asyncio.Event()
    retiring, release_retirement = asyncio.Event(), asyncio.Event()
    terminal_events = []

    async def observe(event, **kwargs):
        if event.get("type") == "result" and event.get("session_id") == origin.id:
            terminal_events.append(event)

    manager.on_broadcast("cancel-write-contention", observe)
    if not started:
        prepare = OwnerRuntime._prepare_input

        async def hold_preparation(self, configured, request, execution):
            result = await prepare(self, configured, request, execution)
            if request.source == "schedule":
                preparing.set()
                await release_preparation.wait()
            return result

        monkeypatch.setattr(OwnerRuntime, "_prepare_input", hold_preparation)

    write_name = "record_terminal" if started else "withdraw_unsent_schedule_input"
    original_write = getattr(db, write_name)

    async def hold_first_write(*args, **kwargs):
        if before_write.is_set():
            return await original_write(*args, **kwargs)
        before_write.set()
        await allow_write.wait()
        try:
            return await original_write(*args, **kwargs)
        except DatabaseBusy:
            busy_write.set()
            raise

    monkeypatch.setattr(db, write_name, hold_first_write)
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    click = None
    try:
        async with schedule_http(monkeypatch, manager, runner, token) as client:
            active = await wait_for_active_schedule(client, schedule_id)
            if started:
                async with asyncio.timeout(3):
                    while not runs:
                        await asyncio.sleep(0)
                assert runs[0].request_id == active["active_request_id"]
                stop_process = runs[0]._stop_process

                async def hold_retirement():
                    retiring.set()
                    await release_retirement.wait()
                    await stop_process()

                monkeypatch.setattr(runs[0], "_stop_process", hold_retirement)
            else:
                await asyncio.wait_for(preparing.wait(), 3)
            human = await manager.start_message(origin.id, "Queued human work")
            click = asyncio.create_task(cancel_schedule_fire(client, active))
            await asyncio.wait_for(before_write.wait(), 3)
            async with db.transaction(write=True):
                with monkeypatch.context() as contention:
                    contention.setattr(db, "transaction", partial(db.transaction, lock_timeout=0.05))
                    allow_write.set()
                    await asyncio.wait_for(busy_write.wait(), 3)
                    if not started:
                        assert (await asyncio.wait_for(asyncio.shield(click), 3)).status_code == 503
            if started:
                await asyncio.wait_for(retiring.wait(), 3)
                assert await manager.retain_result_notice(origin.id, "late-delivery", "Background result")
                reconnected = await client.get(f"/api/sessions/{origin.id}", params={"view": "browser"})
                assert reconnected.status_code == 200, reconnected.text
                history = reconnected.json()
                notice, = [message for message in history["messages"] if message["type"] == "delivery_notice"]
                assert history["next_message_seq"] == notice["seq"] + 1
                assert not any(message["type"] == "result" for message in history["messages"])
                release_retirement.set()
                assert (await asyncio.wait_for(asyncio.shield(click), 3)).status_code == 204
            else:
                original = await db.get_submission_for_request(origin.id, active["active_request_id"])
                assert original["execution_state"] == "running"
                assert (await cancel_schedule_fire(client, active)).status_code == 204
            assert db.health.cause is None
            await asyncio.wait_for(asyncio.shield(firing), 3)
            snapshot = await schedule_read(client, schedule_id)
            assert snapshot["last_completed_fire_id"] == active["active_fire_id"]
            assert snapshot["last_run_outcome"] == ("interrupted" if started else "cancelled_before_start")
            release_preparation.set()
            async with asyncio.timeout(3):
                while not runs or runs[-1].request_id != human.request_id:
                    await asyncio.sleep(0)
            runs[-1].release.set()
            assert (await asyncio.wait_for(human.wait(), 3)).outcome.status == "success"
            if started:
                original_terminal, = [event for event in terminal_events if event["request_id"] == active["active_request_id"]]
                assert original_terminal["seq"] >= history["next_message_seq"]
    finally:
        allow_write.set()
        release_preparation.set()
        release_retirement.set()
        for pending in manager.dispatch_snapshot(origin.id)["items"]:
            await manager.cancel_request(origin.id, pending["request_id"])
        for run in runs:
            run.release.set()
        if click is not None:
            await asyncio.wait_for(asyncio.gather(click, return_exceptions=True), 3)
        await asyncio.wait_for(firing, 3)
        await manager.await_session_execution(origin.id, timeout=3)


@pytest.mark.parametrize("hard_delete", [False, True])
async def test_cancelled_fire_keeps_its_withdrawal_through_recovery(tmp_path, monkeypatch, hard_delete):
    path = tmp_path / "cancel-schedule.db"
    schedule_id = "recover-cancellation"
    async with open_schedule_database(path) as db:
        _, token = await create_account(db, extra_roots=[tmp_path])
        manager = SessionManager()
        await manager.initialize(db)
        runner = ScheduleRunner(manager, db)
        agent = await db.get_system_agent()
        origin = await manager.create_session(agent["id"])
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Schedule",
                            interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T00:00:00+00:00")
        runs = capture_model_runs(manager, monkeypatch, hold=True)
        human = await manager.start_message(origin.id, "Manual input")
        firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        async def runner_cannot_publish(*args, **kwargs):
            return False

        cancel = manager.cancel_request
        committed = asyncio.Event()
        async def lose_cancel_reply(*args, **kwargs):
            result = await cancel(*args, **kwargs)
            assert result
            committed.set()
            await asyncio.Future()

        click = None
        try:
            with monkeypatch.context() as barrier:
                barrier.setattr(scheduler, "settle_original_fire", runner_cannot_publish)
                barrier.setattr(manager, "cancel_request", lose_cancel_reply)
                async with schedule_http(monkeypatch, manager, runner, token) as client:
                    active = await wait_for_active_schedule(client, schedule_id)
                    click = asyncio.create_task(cancel_schedule_fire(client, active))
                    await asyncio.wait_for(committed.wait(), 3)
                    click.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await click
                    await asyncio.wait_for(asyncio.shield(firing), 3)
                    row = await db.get_submission_for_request(origin.id, active["active_request_id"])
                    assert (row["execution_state"], row["delivery_state"], row["native_inputs"]) == ("withdrawn", "none", [])
                    withdrawn_at = row["withdrawn_at"]
                    assert withdrawn_at and withdrawn_at == row["updated_at"]
                    assert [run.request_id for run in runs] == [human.request_id]
                    assert not runs[0].release.is_set()
                    assert (await schedule_read(client, schedule_id))["active_fire_id"] == active["active_fire_id"]
                    hidden = await client.delete(f"/api/sessions/{origin.id}/submissions/{row['client_id']}/recovery")
                    assert hidden.status_code == 204, hidden.text
                    hidden_row = await db.get_submission_for_request(origin.id, active["active_request_id"])
                    assert hidden_row["updated_at"] != withdrawn_at and hidden_row["withdrawn_at"] == withdrawn_at
                    if hard_delete:
                        deleted = await client.delete(f"/api/sessions/{origin.id}")
                        assert deleted.status_code == 204, deleted.text
                        snapshot = await schedule_read(client, schedule_id)
                        assert snapshot["last_run_session_available"] is False
                        assert snapshot["last_completed_at"] == withdrawn_at
                        assert snapshot["last_run_outcome"] == "cancelled_before_start"
                    else:
                        runs[0].release.set()
                        assert (await asyncio.wait_for(human.wait(), 3)).outcome.status == "success"
        finally:
            if click is not None and not click.done():
                click.cancel()
                await asyncio.gather(click, return_exceptions=True)
            if manager.get_session(origin.id) is not None:
                for pending in manager.dispatch_snapshot(origin.id)["items"]:
                    await cancel(origin.id, pending["request_id"])
            for run in runs:
                run.release.set()
            await asyncio.wait_for(firing, 3)
            await manager.await_session_execution(origin.id, timeout=3)
            await runner.shutdown()

    async with open_schedule_database(path) as db:
        manager = SessionManager()
        await manager.initialize(db)
        runner = ScheduleRunner(manager, db)
        runs = capture_model_runs(manager, monkeypatch)
        await runner.initialize(paused=True)
        try:
            async with schedule_http(monkeypatch, manager, runner, token) as client:
                snapshot = await schedule_read(client, schedule_id)
                assert snapshot["active_fire_id"] is None
                assert snapshot["last_completed_fire_id"] == active["active_fire_id"]
                assert snapshot["last_run_outcome"] == "cancelled_before_start"
                assert snapshot["last_run_reason"] == "cancelled_before_start"
                assert snapshot["last_completed_at"] == withdrawn_at
                assert snapshot["last_run_session_id"] == origin.id
                assert snapshot["last_run_session_available"] is not hard_delete
                assert not runs
                await dispatch_schedule(runner, schedule_id)
                assert len(runs) == 1
                subsequent = await schedule_read(client, schedule_id)
                assert subsequent["last_completed_fire_id"] != active["active_fire_id"]
                assert subsequent["last_run_outcome"] == "success"
                assert subsequent["last_run_reason"] is None
        finally:
            await runner.shutdown()


@pytest.mark.parametrize("verified", [False, True])
async def test_runner_reconciles_the_original_committed_fire_after_restart(tmp_path, monkeypatch, verified):

    path = tmp_path / "schedule-recovery.db"
    schedule_id = "original-fire"
    fired_at = "2026-01-01T01:00:00+00:00"
    async with open_schedule_database(path) as db:
        _, token = await create_account(db, extra_roots=[tmp_path])
        manager = SessionManager()
        await manager.initialize(db)
        runner = ScheduleRunner(manager, db)
        runs = capture_model_runs(manager, monkeypatch)
        agent = await db.get_system_agent()
        origin = await manager.create_session(agent["id"])
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder",
                            prompt="Keep the original result", interval_seconds=3600,
                            created_at=fired_at, origin_session_id=origin.id)
        await runner.initialize(paused=True)
        before_cas = asyncio.Event()
        start = manager.start_schedule_fire

        async def lose_admission_reply(*args, **kwargs):
            await start(*args, **kwargs)
            raise TimeoutError("The original acceptance acknowledgment was lost")

        async def hold_cas(*args, **kwargs):
            before_cas.set()
            await asyncio.Future()

        monkeypatch.setattr(manager, "start_schedule_fire", lose_admission_reply)
        monkeypatch.setattr(db, "settle_schedule_fire", hold_cas)
        dispatch = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        try:
            await asyncio.wait_for(before_cas.wait(), 3)
        finally:
            dispatch.cancel()
            await asyncio.gather(dispatch, return_exceptions=True)
            await runner.shutdown()

        original = await db.get_schedule_definition(schedule_id)
        fire = ScheduleFire.from_active(original)
        session_id = original["active_session_id"]
        assert fire and original["last_completed_fire_id"] is None and session_id == origin.id
        assert [run.request_id for run in runs] == [fire.request_id]
        terminal = next(row for row in await db.load_messages(session_id) if row["type"] == "result")

    async with open_schedule_database(path) as reopened:
        manager = SessionManager()
        await manager.initialize(reopened, previous_writers_retired=verified)
        runs = capture_model_runs(manager, monkeypatch)
        runner = ScheduleRunner(manager, reopened)
        try:
            await runner.initialize(paused=True)
            async with schedule_http(monkeypatch, manager, runner, token) as client:
                completed = await schedule_read(client, schedule_id)
                if verified:
                    assert completed["active_fire_id"] is None
                    assert (completed["last_completed_fire_id"], completed["last_fired_at"], completed["last_completed_at"],
                            completed["last_run_outcome"], completed["last_run_session_id"], completed["last_run_session_available"]) == (
                        fire.fire_id, fire.fired_at, terminal["created_at"], "success", session_id, True,
                    )
                else:
                    assert completed["active_fire_id"] == fire.fire_id and completed["active_reconciliation_pending"]
                    assert completed["last_completed_fire_id"] is None
            duplicate, recovered = await manager.source_receipt("schedule", fire.delivery_id)
            assert duplicate == session_id and recovered.request_id == fire.request_id
            assert (await recovered.wait()).outcome.status == "success"
            assert not runs

            await dispatch_schedule(runner, schedule_id)
            assert len(runs) == int(verified)
            assert all(run.request_id != fire.request_id for run in runs)
        finally:
            await runner.shutdown()


@pytest.mark.parametrize("destination", ["origin", "temporary"])
@pytest.mark.parametrize("verified", [False, True])
async def test_consumed_once_keeps_its_original_result_and_target_across_restart(tmp_path, monkeypatch, destination, verified):
    path = tmp_path / "consumed-once.db"
    schedule_id = "consumed-once"
    run_at = "2020-01-01T01:00:00Z"
    delivery = f"schedule:{schedule_id}:{run_at}"
    async with open_schedule_database(path) as db:
        await create_account(db, extra_roots=[tmp_path])
        manager = SessionManager()
        await manager.initialize(db)
        runner = ScheduleRunner(manager, db)
        agent = await db.get_system_agent()
        origin = await manager.create_session(agent["id"]) if destination == "origin" else None
        runs = capture_model_runs(manager, monkeypatch)
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Once", prompt="Run once",
                            origin_session_id=origin.id if origin else None, created_at=run_at, run_at=run_at)
        definition = await db.get_schedule_definition(schedule_id)
        start = manager.start_one_shot

        async def lose_acknowledgment(*args, **kwargs):
            await start(*args, **kwargs)
            raise ConnectionError("The committed once acknowledgment was lost")

        monkeypatch.setattr(manager, "start_one_shot", lose_acknowledgment)
        await runner.initialize(paused=True)
        try:
            await dispatch_schedule(runner, schedule_id)
            assert await db.get_schedule_definition(schedule_id) is None
            assert runner.next_run_at(schedule_id) is None
            session_id, receipt = await manager.source_receipt("schedule", delivery)
            assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
            assert [run.session_id for run in runs] == [session_id]
            if origin is None:
                async with asyncio.timeout(3):
                    while manager.get_session(session_id) is not None:
                        await asyncio.sleep(.01)
            else:
                assert session_id == origin.id
        finally:
            await runner.shutdown()

    async with open_schedule_database(path) as db:
        manager = SessionManager()
        await manager.initialize(db, previous_writers_retired=verified)
        runner = ScheduleRunner(manager, db)
        runs = capture_model_runs(manager, monkeypatch)
        try:
            await runner.initialize(paused=True)
            context = decode_context(definition["knowledge_context"])
            restored_id, restored = await manager.start_one_shot(definition, "Observe the original", context)
            assert (restored_id, restored.request_id, restored.disposition) == (session_id, receipt.request_id, "duplicate")
            assert (await restored.wait()).outcome.status == "success"
            assert restored.execution is None and restored.driver_retirement_confirmed is verified
            assert await db.get_schedule_definition(schedule_id) is None and runner.next_run_at(schedule_id) is None
            stored = await db.load_sessions(include_archived=True)
            assert [(row["id"], bool(row["archived"])) for row in stored] == [(session_id, origin is None)]
            assert not runs
        finally:
            await runner.shutdown()


async def test_preparation_failure_with_unsent_evidence_releases_fire_without_writer_proof(tmp_path, monkeypatch):
    path = tmp_path / "schedule-unsent.db"
    workdir = tmp_path / "original-workdir"
    workdir.mkdir()
    schedule_id = "unsent-periodic"
    fire = ScheduleFire.periodic(schedule_id, "2026-01-01T01:00:00+00:00")
    async with open_schedule_database(path) as db:
        _, token = await create_account(db, extra_roots=[tmp_path])
        manager = SessionManager()
        await manager.initialize(db)
        agent = await db.get_system_agent()
        origin = await manager.create_session(agent["id"], backend="antigravity-cli", working_dir=str(workdir))
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Run", prompt="Check",
                            interval_seconds=3600, origin_session_id=origin.id, created_at=fire.fired_at)
        definition = await db.get_schedule_definition(schedule_id)
        runs = capture_model_runs(manager, monkeypatch)
        workdir.rmdir()
        _, receipt = await manager.start_schedule_fire(fire, definition, "Check", decode_context(definition["knowledge_context"]))
        result = await asyncio.wait_for(receipt.wait(), 3)
        assert result.outcome.status == "failed" and result.outcome.code == "working_directory_changed"
        original = await db.get_source_submission("schedule", fire.delivery_id)
        assert original["execution_state"] == "withdrawn" and original["delivery_state"] == "none"
        assert [item["state"] for item in original["native_inputs"]] == ["not_sent"]
        assert not runs and (await db.get_schedule_definition(schedule_id))["active_fire_id"] == fire.fire_id

    async with open_schedule_database(path) as db:
        manager = SessionManager()
        await manager.initialize(db)
        runner = ScheduleRunner(manager, db)
        try:
            await runner.initialize(paused=True)
            async with schedule_http(monkeypatch, manager, runner, token) as client:
                recovered = await schedule_read(client, schedule_id)
                assert (recovered["active_fire_id"], recovered["last_completed_fire_id"], recovered["last_run_outcome"]) == (
                    None, fire.fire_id, "withdrawn",
                )
                assert recovered["last_completed_at"] == original["terminal_created_at"]
                assert recovered["last_run_reason"] == "working_directory_changed"
                deletion = await client.delete(f"/api/sessions/{origin.id}")
                assert deletion.status_code == 204, deletion.text
                assert (await schedule_read(client, schedule_id))["last_run_session_available"] is False
        finally:
            await runner.shutdown()


async def test_unknown_fire_keeps_previous_completion_until_original_writer_is_verified(setup, tmp_path, monkeypatch):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"])
    token = await UserManager(db).issue_token(agent["user_id"])
    schedule_id = "unknown-periodic"
    fired_at = "2026-01-01T01:00:00+00:00"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Check",
                        interval_seconds=3600, origin_session_id=origin.id, created_at=fired_at)
    capture_model_runs(manager, monkeypatch)
    await dispatch_schedule(runner, schedule_id)
    previous = await db.get_schedule_definition(schedule_id)
    assert previous["last_run_outcome"] == "success"

    runs = capture_model_runs(manager, monkeypatch, hold=True)
    fire = ScheduleFire.periodic(schedule_id, fired_at)
    context = decode_context(previous["knowledge_context"])
    _, receipt = await manager.start_schedule_fire(fire, previous, previous["prompt"], context)
    path = tmp_path / "interrupted-schedule.db"
    try:
        async with asyncio.timeout(3):
            while not runs:
                await asyncio.sleep(.01)
        # Capture committed state at process loss, then retire the source writer.
        with sqlite3.connect(path, check_same_thread=False) as snapshot:
            await db.conn.backup(snapshot)
    finally:
        for run in runs:
            run.release.set()
        await asyncio.wait_for(receipt.wait(), 3)
        await asyncio.wait_for(receipt.execution.wait_driver(), 3)

    for verified in (False, True):
        async with open_schedule_database(path) as recovered:
            manager = SessionManager()
            await manager.initialize(recovered, previous_writers_retired=verified)
            runner = ScheduleRunner(manager, recovered)
            runs = capture_model_runs(manager, monkeypatch)
            try:
                await runner.initialize(paused=True)
                async with schedule_http(monkeypatch, manager, runner, token) as client:
                    current = await schedule_read(client, schedule_id)
                    assert current["last_completed_fire_id"] == previous["last_completed_fire_id"]
                    assert current["last_completed_at"] == previous["last_completed_at"]
                    if verified:
                        assert current["active_fire_id"] is None
                        assert (current["last_unknown_fire_id"], current["last_unknown_fired_at"],
                                current["last_unknown_session_id"]) == (fire.fire_id, fired_at, origin.id)
                    else:
                        assert current["active_fire_id"] == fire.fire_id and current["active_reconciliation_pending"]
                        denied = await client.delete(f"/api/sessions/{origin.id}")
                        assert denied.status_code == 409 and denied.json()["detail"]["reason"] == "schedule_fire_reconciliation_pending"
                existing, duplicate = await manager.source_receipt("schedule", fire.delivery_id)
                assert existing == origin.id and duplicate.request_id == fire.request_id
                assert duplicate.execution is None and (await duplicate.wait()).state == "unavailable"
                assert (await recovered.get_submission_for_request(existing, fire.request_id))["execution_state"] == "unknown"
                await dispatch_schedule(runner, schedule_id)
                assert len(runs) == int(verified) and all(run.request_id != fire.request_id for run in runs)
            finally:
                await runner.shutdown()


@pytest.mark.parametrize("entry", ["session-http", "archived-app-batch"])
async def test_hard_delete_hands_off_every_original_fire_before_cascading(tmp_path, monkeypatch, entry):
    from server.app_agent import AppAgentManager
    from server.applications import ApplicationManager

    path = tmp_path / "schedule-deletion.db"
    schedule_ids = ("first-reference", "second-reference")
    fired_at = "2026-01-01T01:00:00+00:00"
    archived_app = entry == "archived-app-batch"
    originals = {}
    async with open_schedule_database(path) as db:
        user, token = await create_account(db, extra_roots=[tmp_path])
        manager = SessionManager()
        await manager.initialize(db)
        runner = ScheduleRunner(manager, db)
        agent = await AgentManager(db).create_agent(name="Schedule deletion", user_id=user["id"])
        if archived_app:
            app_id = "schedule-app"
            await db.save_application(app_id=app_id, name="Scheduled app", app_dir=str(tmp_path / "app"),
                                      user_id=user["id"], agent_id=agent["id"], created_at=fired_at, updated_at=fired_at)
            origin = await manager.create_session(agent["id"], origin="app", app_id=app_id)
        else:
            origin = await manager.create_session(agent["id"])
        capture_model_runs(manager, monkeypatch)
        for schedule_id in schedule_ids:
            await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name=schedule_id, prompt="Run",
                                interval_seconds=3600, origin_session_id=origin.id, created_at=fired_at)
        await runner.initialize(paused=True)
        try:
            for schedule_id in schedule_ids:
                definition = await db.get_schedule_definition(schedule_id)
                fire = ScheduleFire.periodic(schedule_id, fired_at)
                _, receipt = await manager.start_schedule_fire(fire, definition, "Run", decode_context(definition["knowledge_context"]))
                assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
                await asyncio.wait_for(receipt.execution.wait_driver(), 3)
                terminal = [row for row in await db.load_messages(origin.id) if row["type"] == "result"][-1]
                originals[schedule_id] = (fire, terminal["created_at"])
                assert (await db.get_schedule_definition(schedule_id))["active_fire_id"] == fire.fire_id

            async with schedule_http(monkeypatch, manager, runner, token) as client:
                if archived_app:
                    await manager.archive_agent(agent["id"], user_id=user["id"])
                    assert manager.get_session(origin.id) is None and (await db.get_session_binding(origin.id))["archived"]
                    app_agent = AppAgentManager()
                    app_agent.bind(manager, db, ApplicationManager())
                    try:
                        assert await app_agent.delete_conversations_for_app(app_id) == 1
                    finally:
                        app_agent.shutdown()
                    await manager.unarchive_agent(agent["id"], user["id"])
                else:
                    deleted = await client.delete(f"/api/sessions/{origin.id}")
                    assert deleted.status_code == 204, deleted.text
                assert await db.get_session_binding(origin.id) is None
                for schedule_id in schedule_ids:
                    fire, completed_at = originals[schedule_id]
                    saved = await schedule_read(client, schedule_id)
                    assert (saved["active_fire_id"], saved["last_completed_fire_id"], saved["last_completed_at"],
                            saved["last_run_session_id"], saved["last_run_session_available"]) == (
                        None, fire.fire_id, completed_at, origin.id, False,
                    )
        finally:
            await runner.shutdown()

    async with open_schedule_database(path) as db:
        manager = SessionManager()
        await manager.initialize(db, previous_writers_retired=True)
        runner = ScheduleRunner(manager, db)
        runs = capture_model_runs(manager, monkeypatch, hold=True)
        await runner.initialize(paused=True)
        first_id = schedule_ids[0]
        old_fire, completed_at = originals[first_id]
        dispatch = asyncio.create_task(dispatch_schedule(runner, first_id))
        try:
            async with asyncio.timeout(3):
                while not runs:
                    await asyncio.sleep(.01)
            assert not await db.settle_schedule_fire(old_fire, completed_at="2099-01-01T00:00:00Z", outcome="failed")
            async with schedule_http(monkeypatch, manager, runner, token) as client:
                waiting = await schedule_read(client, first_id)
                assert waiting["active_request_id"] == runs[0].request_id != old_fire.request_id
                assert (waiting["last_completed_fire_id"], waiting["last_completed_at"], waiting["last_run_session_available"]) == (
                    old_fire.fire_id, completed_at, False,
                )
                assert waiting["next_run_at"] is not None
        finally:
            for run in runs:
                run.release.set()
            await asyncio.wait_for(dispatch, 3)
            await runner.shutdown()


async def test_app_batch_delete_settles_two_active_fires_for_a_cold_archived_session(tmp_path, monkeypatch):
    from server.app_agent import AppAgentManager
    from server.applications import ApplicationManager

    path = tmp_path / "cold-app-schedule.db"
    app_id = "cold-schedule-app"
    fired_at = "2026-01-01T01:00:00+00:00"
    fires = [ScheduleFire.periodic(identifier, fired_at) for identifier in ("first-cold", "second-cold")]
    terminal_times = {}
    async with open_schedule_database(path) as db:
        user, token = await create_account(db, extra_roots=[tmp_path])
        manager = SessionManager()
        await manager.initialize(db)
        agent = await db.get_system_agent()
        await db.save_application(app_id=app_id, name="Cold app", app_dir=str(tmp_path / "app"),
                                  user_id=user["id"], agent_id=agent["id"], created_at=fired_at, updated_at=fired_at)
        origin = await manager.create_session(agent["id"], origin="app", app_id=app_id)
        capture_model_runs(manager, monkeypatch)
        for fire in fires:
            await save_schedule(db, schedule_id=fire.schedule_id, agent_id=agent["id"], name="Run", prompt="Check",
                                interval_seconds=3600, origin_session_id=origin.id, created_at=fired_at)
            definition = await db.get_schedule_definition(fire.schedule_id)
            _, receipt = await manager.start_schedule_fire(fire, definition, "Check", decode_context(definition["knowledge_context"]))
            assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
            terminal_times[fire.fire_id] = (await db.get_source_submission("schedule", fire.delivery_id))["terminal_created_at"]

    async with open_schedule_database(path) as db:
        manager = SessionManager()
        await manager.initialize(db)
        # A standalone generation can archive the history while leaving the
        # previous generation's unresolved schedule references in SQLite.
        await manager.archive_session(origin.id, replace=False)

    async with open_schedule_database(path) as db:
        manager = SessionManager()
        await manager.initialize(db, previous_writers_retired=True)
        assert manager.get_session(origin.id) is None
        assert (await db.get_session_binding(origin.id))["archived"]
        runner = ScheduleRunner(manager, db)
        async with schedule_http(monkeypatch, manager, runner, token) as client:
            for fire in fires:
                active = await schedule_read(client, fire.schedule_id)
                assert (active["active_fire_id"], active["active_request_id"]) == (fire.fire_id, fire.request_id)

            app_agent = AppAgentManager()
            app_agent.bind(manager, db, ApplicationManager())
            try:
                # Delete before initializing the Runner, so this path must
                # publish both original fire outcomes itself.
                assert await app_agent.delete_conversations_for_app(app_id) == 1
            finally:
                app_agent.shutdown()
            assert await db.get_session_binding(origin.id) is None
            for fire in fires:
                saved = await schedule_read(client, fire.schedule_id)
                assert (saved["active_fire_id"], saved["last_completed_fire_id"], saved["last_completed_at"],
                        saved["last_run_outcome"], saved["last_run_session_available"]) == (
                    None, fire.fire_id, terminal_times[fire.fire_id], "success", False,
                )


@pytest.mark.parametrize("busy_refresh", [False, True])
async def test_deleted_session_owns_the_fire_notice_when_runner_returns_late(setup, monkeypatch, busy_refresh):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"])
    capture_model_runs(manager, monkeypatch)
    identifier = "delete-before-settle"
    await save_schedule(db, schedule_id=identifier, agent_id=agent["id"], name="Run", prompt="Check",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T01:00:00+00:00")
    await runner.initialize(paused=True)
    settling, resume = asyncio.Event(), asyncio.Event()
    original = scheduler.settle_original_fire
    notices, foreign = [], []
    read = db.get_schedule_definition
    busy = asyncio.Event()

    async def late_read(schedule_id):
        if busy_refresh and not busy.is_set():
            busy.set()
            raise DatabaseBusy("refresh after deletion")
        return await read(schedule_id)

    async def hold_runner(*args, **kwargs):
        settling.set()
        await resume.wait()
        result = await original(*args, **kwargs)
        monkeypatch.setattr(db, "get_schedule_definition", late_read)
        return result

    async def observe(frame):
        if frame["type"] == "schedules_changed":
            snapshot = await db.get_schedule_definition(identifier)
            notices.append((snapshot["active_fire_id"], snapshot["last_completed_fire_id"]))

    async def other(frame):
        if frame["type"] == "schedules_changed":
            foreign.append(frame)

    monkeypatch.setattr(scheduler, "settle_original_fire", hold_runner)
    manager.on_broadcast("owner", observe, user_id=origin.user_id)
    manager.on_broadcast("other", other, user_id="another-account")
    task = asyncio.create_task(dispatch_schedule(runner, identifier))
    try:
        await asyncio.wait_for(settling.wait(), 3)
        fire = (await db.get_schedule_definition(identifier))["active_fire_id"]
        assert fire and notices == [(fire, None)]
        assert await manager.delete_session(origin.id)
        assert await db.get_session_binding(origin.id) is None
        assert (await db.get_schedule_definition(identifier))["last_completed_fire_id"] == fire
        async with asyncio.timeout(3):
            while len(notices) < 3:
                await asyncio.sleep(.01)
    finally:
        resume.set()
        await asyncio.wait_for(task, 3)
        assert busy.is_set() == busy_refresh
        await runner._recheck_active_fires()
        manager.remove_broadcast("owner")
        manager.remove_broadcast("other")
    # Admission, settlement and loss of the history link each committed once.
    assert notices == [(fire, None), (None, fire), (None, fire)]
    assert not foreign


async def test_schedule_change_is_published_when_a_later_fire_handoff_is_busy(setup, monkeypatch):
    manager, db, _runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"])
    capture_model_runs(manager, monkeypatch)
    for identifier in ("first-handoff", "second-handoff"):
        fire = ScheduleFire.periodic(identifier, "2026-01-01T01:00:00+00:00")
        await save_schedule(db, schedule_id=identifier, agent_id=agent["id"], name="Run", prompt="Check",
                            interval_seconds=3600, origin_session_id=origin.id, created_at=fire.fired_at)
        definition = await db.get_schedule_definition(identifier)
        _, receipt = await manager.start_schedule_fire(fire, definition, "Check", decode_context(definition["knowledge_context"]))
        assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"

    settle = db.settle_schedule_fire
    attempted, foreign_notifications = [], []
    notified = asyncio.Event()

    async def hold_second(fire, **fields):
        attempted.append(fire)
        if len(attempted) == 2:
            raise DatabaseBusy("The second handoff did not acquire the writer")
        return await settle(fire, **fields)

    async def observe(frame):
        if frame["type"] == "schedules_changed":
            notified.set()

    async def other_account(frame):
        if frame["type"] == "schedules_changed":
            foreign_notifications.append(frame)

    manager.on_broadcast("fire-handoff-notice", observe, user_id=origin.user_id)
    manager.on_broadcast("foreign-fire-handoff-notice", other_account, user_id="another-account")
    try:
        with monkeypatch.context() as fault:
            fault.setattr(db, "settle_schedule_fire", hold_second)
            with pytest.raises(DatabaseBusy):
                await manager.delete_session(origin.id)
        first, second = attempted
        assert await db.get_session_binding(origin.id) is not None
        assert (await db.get_schedule_definition(first.schedule_id))["last_completed_fire_id"] == first.fire_id
        assert (await db.get_schedule_definition(second.schedule_id))["active_fire_id"] == second.fire_id
        await asyncio.wait_for(notified.wait(), 3)
        assert not foreign_notifications
        assert await manager.delete_session(origin.id)
        assert (await db.get_schedule_definition(second.schedule_id))["last_completed_fire_id"] == second.fire_id
    finally:
        manager.remove_broadcast("fire-handoff-notice")
        manager.remove_broadcast("foreign-fire-handoff-notice")


async def test_busy_pending_notice_releases_the_executor_for_the_next_tick(setup, monkeypatch):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"])
    runs = capture_model_runs(manager, monkeypatch)
    identifier = "notice-and-next-tick"
    await save_schedule(db, schedule_id=identifier, agent_id=agent["id"], name="Run", prompt="Check",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T01:00:00+00:00")
    await runner.initialize(paused=True)
    read, settle = db.get_schedule_definition, scheduler.settle_original_fire
    busy = asyncio.Event()
    notices = asyncio.Queue()

    async def competing_settlement(*args, **kwargs):
        # The other writer has won the CAS before the Runner checks for a
        # still-active occurrence. Only the second tick owns its result.
        committed = await settle(*args, **kwargs)
        return committed and busy.is_set()

    async def busy_after_settlement(schedule_id):
        row = await read(schedule_id)
        if row["last_completed_fire_id"] and not busy.is_set():
            busy.set()
            raise DatabaseBusy("pending notice read")
        return row

    async def observe(frame):
        if frame["type"] == "schedules_changed":
            notices.put_nowait((await read(identifier))["active_fire_id"])

    monkeypatch.setattr(scheduler, "settle_original_fire", competing_settlement)
    monkeypatch.setattr(db, "get_schedule_definition", busy_after_settlement)
    manager.on_broadcast("owner", observe, user_id=origin.user_id)
    runner._scheduler.add_listener(lambda event: notices.put_nowait("skipped"), EVENT_JOB_MAX_INSTANCES)
    job = schedule_job(runner, identifier)
    job.modify(next_run_time=datetime.now(UTC))
    runner.start()
    try:
        first = await asyncio.wait_for(notices.get(), 3)
        await asyncio.wait_for(busy.wait(), 3)
        await runner._recheck_active_fires()
        assert (await read(identifier))["last_completed_fire_id"] == first
        assert notices.empty()
        job.modify(next_run_time=datetime.now(UTC))
        second = await asyncio.wait_for(notices.get(), 3)
        assert second and second not in (first, "skipped")
        assert await asyncio.wait_for(notices.get(), 3) is None
        assert (await read(identifier))["last_completed_fire_id"] == second
        assert len(runs) == 2
    finally:
        manager.remove_broadcast("owner")


@pytest.mark.parametrize("busy_refresh", [False, True])
async def test_periodic_empty_lookup_waits_for_original_admission_and_revisits_unavailable(setup, monkeypatch, busy_refresh):
    from server.sessions.submission import receipt_for_input

    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"])
    schedule_id = "in-flight-commit"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Run",
                        interval_seconds=3600, origin_session_id=origin.id, created_at="2026-01-01T01:00:00+00:00")
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    monkeypatch.setattr(scheduler, "_RETRY_DELAY", timedelta(milliseconds=20))
    await runner.initialize(paused=True)
    writing, allow_commit, empty_lookup = asyncio.Event(), asyncio.Event(), asyncio.Event()
    pending = []
    foreign = []
    read = db.get_schedule_definition
    busy = asyncio.Event()

    async def read_schedule(identifier):
        row = await read(identifier)
        if busy_refresh and not busy.is_set() and runner.fire_reconciliation_pending(row):
            busy.set()
            raise DatabaseBusy("first pending notification read")
        return row

    async def observe_pending(frame):
        if frame["type"] == "schedules_changed":
            pending.append(runner.fire_reconciliation_pending(await read(schedule_id)))

    async def observe_other(frame):
        if frame["type"] == "schedules_changed":
            foreign.append(frame)

    monkeypatch.setattr(db, "get_schedule_definition", read_schedule)
    manager.on_broadcast("pending", observe_pending, user_id=origin.user_id)
    manager.on_broadcast("other", observe_other, user_id="another-account")
    admit, start, observe = db.admit_client_submission, manager.start_message, manager.source_receipt
    original = None
    delivery = None

    async def hold_admission(*args, **kwargs):
        writing.set()
        await allow_commit.wait()
        return await admit(*args, **kwargs)

    async def lose_reply(*args, **kwargs):
        nonlocal original, delivery
        delivery = kwargs["delivery_id"]
        original = asyncio.create_task(start(*args, **kwargs))
        await writing.wait()
        raise TimeoutError("Owner still owns the original admission")

    async def observe_original(source, identity, **kwargs):
        result = await observe(source, identity, **kwargs)
        if identity == delivery:
            if result is None:
                empty_lookup.set()
            else:
                # The saved admission can be read before its result can be
                # observed. The Runner has to revisit the original input.
                saved = await db.get_source_submission(source, identity)
                return result[0], receipt_for_input(saved)
        return result

    monkeypatch.setattr(db, "admit_client_submission", hold_admission)
    monkeypatch.setattr(manager, "start_message", lose_reply)
    monkeypatch.setattr(manager, "source_receipt", observe_original)
    dispatch = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    try:
        await asyncio.wait_for(empty_lookup.wait(), 3)
        assert not dispatch.done() and not original.done() and not runs
        assert await db.get_source_submission("schedule", delivery) is None
        allow_commit.set()
        await asyncio.wait_for(dispatch, 3)
        waiting = await db.get_schedule_definition(schedule_id)
        input_row = await db.get_source_submission("schedule", delivery)
        assert input_row["execution_state"] in {"pending", "running"}
        assert waiting["active_request_id"] == input_row["request_id"] and runner.fire_reconciliation_pending(waiting)
        assert busy.is_set() == busy_refresh
        if busy_refresh:
            assert pending == [False]
            await runner._recheck_active_fires()
        await runner._recheck_active_fires()
        assert pending == [False, True]
        assert not foreign
        runner.start()
        async with asyncio.timeout(3):
            while not runs:
                await asyncio.sleep(.01)
            runs[0].release.set()
            while (completed := await db.get_schedule_definition(schedule_id))["active_fire_id"] is not None:
                await asyncio.sleep(.01)
        assert completed["last_completed_fire_id"] == waiting["active_fire_id"]
        assert completed["last_run_session_id"] == origin.id and completed["last_run_outcome"] == "success"
        assert [run.request_id for run in runs] == [input_row["request_id"]]
    finally:
        allow_commit.set()
        for run in runs:
            run.release.set()
        await asyncio.gather(dispatch, *([original] if original is not None else []), return_exceptions=True)
        manager.remove_broadcast("pending")
        manager.remove_broadcast("other")


@pytest.mark.asyncio
async def test_scheduler_shutdown_timeout_retains_callback_cleanup_for_later_join(setup):
    _mgr, _db, runner = setup
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    retired = asyncio.Event()

    async def callback():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            retired.set()

    await runner.initialize()
    runner._scheduler.add_job(callback, "date", id="slow-retirement")
    await asyncio.wait_for(started.wait(), timeout=5)
    retry = None
    try:
        with pytest.raises(TimeoutError, match="retirement unconfirmed"):
            await runner.shutdown(timeout=0.01)
        assert cleaning.is_set()
        assert not retired.is_set()
        retry = asyncio.create_task(runner.shutdown())
        await asyncio.sleep(0)
        assert not retry.done()

        release.set()
        await retry
        assert retired.is_set()
    finally:
        release.set()
        if retry is not None:
            await retry
        else:
            await runner.shutdown()


@pytest.mark.asyncio
async def test_scheduler_shutdown_propagates_callback_cleanup_failure(setup):
    _mgr, _db, runner = setup
    started = asyncio.Event()

    async def callback():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise OSError("callback DB cleanup unconfirmed")

    await runner.initialize()
    runner._scheduler.add_job(callback, "date", id="failed-retirement")
    await asyncio.wait_for(started.wait(), timeout=5)

    with pytest.raises(ExceptionGroup, match="callback cleanup failed") as error:
        await runner.shutdown()
    assert str(error.value.exceptions[0]) == "callback DB cleanup unconfirmed"


@pytest.mark.asyncio
async def test_removing_schedule_preserves_its_already_running_callback(setup):
    _mgr, db, runner = setup
    agent = await db.get_system_agent()
    await save_schedule(db, schedule_id="removed-schedule", agent_id=agent["id"], name="active", prompt="check",
                        interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00")
    started = asyncio.Event()
    release = asyncio.Event()
    retired = asyncio.Event()
    was_cancelled = False

    async def callback():
        nonlocal was_cancelled
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            was_cancelled = True
            raise
        finally:
            retired.set()

    await runner.initialize()
    runner._scheduler.add_job(callback, "interval", seconds=0.02, id="removed-schedule", replace_existing=True)
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await runner.delete("removed-schedule")
        assert await db.get_schedule_definition("removed-schedule") is None
        await asyncio.sleep(0)
        assert not was_cancelled
        assert not retired.is_set()

        release.set()
        await asyncio.wait_for(retired.wait(), timeout=5)
    finally:
        release.set()
        await runner.shutdown()


@pytest.mark.asyncio
async def test_fire_materializes_scheduled_session_and_auto_archives(
    setup, monkeypatch
):
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    runs = capture_model_runs(mgr, monkeypatch)

    await save_schedule(db,
        schedule_id="sch1",
        agent_id=agent["id"],
        name="daily",
        prompt="do it",
        interval_seconds=60,
        recurrence_label="Every Sunday",
        created_at="2026-01-01T00:00:00+00:00",
    )

    await dispatch_schedule(runner, "sch1")

    # A fresh session ran the prompt under the agent...
    assert len(runs) == 1
    assert runs[0].prompt.endswith("do it")
    fired_sid = runs[0].session_id
    original = [row for row in await db.load_messages(fired_sid) if row["role"] == "user"]
    assert len(original) == 1
    assert original[0]["content"].startswith("[scheduled:daily — Every 1m]")
    assert "Configured destination: a separate session" in original[0]["content"]
    assert runs[0].prompt.endswith(original[0]["content"])
    rows = await db.load_sessions(include_archived=True)
    fired = next(r for r in rows if r["id"] == fired_sid)
    assert fired["agent_id"] == agent["id"]
    assert fired["origin"] == "schedule"

    # ...and auto-archived on idle: gone from the live map, archived in DB.
    assert mgr.get_session(fired_sid) is None
    assert fired["archived"] is True

    row = await db.get_schedule_definition("sch1")
    assert row["active_fire_id"] is None and row["last_completed_fire_id"]
    assert row["last_run_session_id"] == fired_sid and row["last_run_outcome"] == "success"
    assert row["last_completed_at"] is not None and row["last_fired_at"] is not None


@pytest.mark.parametrize("reuse_host", [False, True], ids=["interactive-follow-up", "compatible-host"])
async def test_temporary_fire_finishes_while_next_request_is_active(
    claude_runtime, tmp_path, monkeypatch, short_process_shutdown, reuse_host,
):
    manager, db, session, _, _ = claude_runtime
    runner = ScheduleRunner(manager, db)
    await db.update_agent(session.agent_id, backend="claude-code")
    await save_schedule(db, schedule_id="periodic-claude", agent_id=session.agent_id,
                        name="daily", prompt="Scheduled work", interval_seconds=3600,
                        created_at="2026-01-01T00:00:00+00:00")
    (tmp_path / "claude-plan.json").write_text('{"hold": true}')
    admitted = asyncio.get_running_loop().create_future()
    release_ack = asyncio.Event()
    start_message = manager.start_message
    start_fire = manager.start_schedule_fire

    async def delay_schedule_ack(*args, **kwargs):
        result = await start_fire(*args, **kwargs)
        admitted.set_result(result)
        await release_ack.wait()
        return result

    monkeypatch.setattr(manager, "start_schedule_fire", delay_schedule_ack)
    fire = asyncio.create_task(dispatch_schedule(runner, "periodic-claude"))
    session_id = None
    try:
        session_id, scheduled = await asyncio.wait_for(admitted, 3)
        first, = await inputs(tmp_path, 1)
        prompt = "Manual follow-up"
        manual_id = "manual-follow-up"
        manual_context = None
        if reuse_host:
            # Match the scheduled turn's spawn-time instructions on the real Claude driver.
            manual_context = replace(for_account(session_id=session_id, request_id=manual_id,
                                                 user_id=session.user_id, prompt=prompt),
                                     interaction_policy="unattended")
        manual = await start_message(session_id, prompt, request_id=manual_id, knowledge_context=manual_context)
        assert manual.accepted

        inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success",
                          "is_error": False, "user_message_uuid": first["input"]["uuid"],
                          "result": "Scheduled result"})
        completion = await asyncio.wait_for(scheduled.wait(), 3)
        assert completion.outcome.status == "success" and completion.recording_state == "committed"
        _, second = await inputs(tmp_path, 2)
        assert (second["pid"] == first["pid"]) is reuse_host
        assert scheduled.execution.driver_state == "proven"
        resource, = scheduled.execution.attempts
        assert resource.state == ("pending" if reuse_host else "proven")
        active = await db.get_schedule_definition("periodic-claude")
        assert active["last_completed_at"] is None and active["active_request_id"] == scheduled.request_id

        release_ack.set()
        await asyncio.wait_for(asyncio.shield(fire), 3)
        row = await db.get_schedule_definition("periodic-claude")
        assert row["last_completed_at"] is not None and row["last_run_session_id"] == session_id
        assert row["active_fire_id"] is None
        assert resource.state == ("pending" if reuse_host else "proven")
        assert manual.completion is None
        assert manager.dispatch_snapshot(session_id)["active_request_id"] == manual.request_id
    finally:
        release_ack.set()
        if session_id is not None:
            await manager.interrupt(session_id)
            await wait_dispatch_idle(manager, session_id)
        await asyncio.wait_for(fire, 3)
        await runner.shutdown()


async def test_temporary_fire_archives_if_follow_up_finishes_during_archive_refusal(setup, monkeypatch):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    await save_schedule(db, schedule_id="temporary", agent_id=agent["id"], name="Reminder",
                        prompt="Scheduled work", interval_seconds=3600,
                        created_at="2026-01-01T00:00:00+00:00")
    archive_refused, return_refusal = asyncio.Event(), asyncio.Event()
    auto_archive = manager.auto_archive_scheduled_session

    async def delay_archive_refusal(*args, **kwargs):
        archived = await auto_archive(*args, **kwargs)
        if not archived and not archive_refused.is_set():
            archive_refused.set()
            await return_refusal.wait()
        return archived

    monkeypatch.setattr(manager, "auto_archive_scheduled_session", delay_archive_refusal)
    firing = asyncio.create_task(dispatch_schedule(runner, "temporary"))
    session_id = None
    try:
        async with asyncio.timeout(3):
            while not runs:
                await asyncio.sleep(0.01)
        session_id = runs[0].session_id
        manual = await manager.start_message(session_id, "Manual follow-up")
        assert manual.accepted
        runs[0].release.set()
        await asyncio.wait_for(archive_refused.wait(), 3)
        async with asyncio.timeout(3):
            while len(runs) < 2:
                await asyncio.sleep(0.01)
        assert manager.dispatch_snapshot(session_id)["active_request_id"] == manual.request_id
        runs[1].release.set()
        assert (await asyncio.wait_for(manual.wait(), 3)).outcome.status == "success"
        await wait_dispatch_idle(manager, session_id)
        return_refusal.set()
        await asyncio.wait_for(firing, 3)
        row = await db.get_schedule_definition("temporary")
        assert row["active_fire_id"] is None and row["last_run_session_id"] == session_id
        assert (await db.get_session_binding(session_id))["archived"]
        assert manager.get_session(session_id) is None
    finally:
        return_refusal.set()
        if session_id is not None and manager.get_session(session_id) is not None:
            await manager.interrupt(session_id)
        await asyncio.wait_for(firing, 3)


@pytest.mark.asyncio
async def test_fire_creates_a_fresh_session_for_each_durable_schedule_run(setup, monkeypatch):
    """Each authorized fire creates its own session, without session reuse."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    runs = capture_model_runs(mgr, monkeypatch)

    await save_schedule(db,
        schedule_id="schX", agent_id=agent["id"], name="repeat", prompt="first",
        interval_seconds=3600, created_at="2026-10-17T00:00:00+00:00",
    )
    await dispatch_schedule(runner, "schX")
    await db.update_schedule("schX", prompt="second")
    await dispatch_schedule(runner, "schX")

    # Two fires → two distinct fresh sessions.
    assert len(runs) == 2 and runs[0].session_id != runs[1].session_id
    assert {row["id"] for row in await db.load_sessions(include_archived=True)} == {run.session_id for run in runs}
    assert runs[0].prompt.endswith("first") and runs[1].prompt.endswith("second")


@pytest.mark.asyncio
async def test_fire_appends_into_live_origin_session(setup, monkeypatch):
    """A schedule created from a `/schedule` chat command (origin_session_id set)
    appends each fire into that same, still-live session — queued via
    start_message — and does NOT create or archive a throwaway session."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    # The session the command was issued from (a normal user session).
    origin = await mgr.create_session(agent["id"], name="chat")

    runs = capture_model_runs(mgr, monkeypatch)

    await save_schedule(db,
        schedule_id="sch1",
        agent_id=agent["id"],
        name="daily",
        prompt="summarize",
        interval_seconds=60,
        created_at="2026-01-01T00:00:00+00:00",
        origin_session_id=origin.id,
    )

    await dispatch_schedule(runner, "sch1")

    # Ran in the origin session, not a fresh one.
    assert len(runs) == 1 and runs[0].session_id == origin.id
    # …carrying the marker every machine-injected turn in Octopus carries, so
    # the agent can tell its 07:00 run from something the user typed.
    submitted, = [row for row in await db.load_messages(origin.id) if row["role"] == "user"]
    assert submitted["content"].startswith("[scheduled:daily — Every 1m]")
    assert runs[0].prompt.endswith("summarize")
    # The session the fire ran in is recorded, so "last run" can open it.
    assert (await db.load_schedules())[0]["last_run_session_id"] == origin.id
    assert [row["id"] for row in await db.load_sessions(include_archived=True)] == [origin.id]
    # Origin session is left intact (it's a user session, never archived).
    assert mgr.get_session(origin.id) is not None
    assert (await db.load_schedules())[0]["last_completed_at"] is not None


@pytest.mark.asyncio
async def test_fire_falls_back_to_fresh_session_when_origin_gone(setup, monkeypatch):
    """If the recorded origin session no longer exists (deleted/archived), the
    fire degrades to materializing a fresh schedule-origin session that
    auto-archives on idle — the schedule keeps working regardless."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    runs = capture_model_runs(mgr, monkeypatch)

    await save_schedule(db,
        schedule_id="sch2",
        agent_id=agent["id"],
        name="daily",
        prompt="do it",
        interval_seconds=60,
        created_at="2026-01-01T00:00:00+00:00",
        origin_session_id="ghost-session-that-was-deleted",
    )

    await dispatch_schedule(runner, "sch2")

    # A fresh schedule-origin session ran the prompt and was auto-archived.
    assert len(runs) == 1
    fired_sid = runs[0].session_id
    assert fired_sid != "ghost-session-that-was-deleted"
    # The original Owner's idle action can already own autoarchive when the
    # scheduler requests it too. Observe that original asynchronous completion
    # before reading persistence; a contending request is allowed to no-op.
    async with asyncio.timeout(3):
        while mgr.get_session(fired_sid) is not None:
            await asyncio.sleep(0)
    rows = await db.load_sessions(include_archived=True)
    fired = next(r for r in rows if r["id"] == fired_sid)
    assert fired["origin"] == "schedule"
    assert fired["archived"] is True
    assert mgr.get_session(fired_sid) is None


@pytest.mark.asyncio
async def test_periodic_job_uses_the_current_durable_prompt(setup, monkeypatch):
    """The registration captures timing while SQLite supplies the instructions."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()
    runs = capture_model_runs(mgr, monkeypatch)
    await save_schedule(db,
        schedule_id="sch3",
        agent_id=agent["id"],
        name="n",
        prompt="p",
        interval_seconds=60,
        created_at="t",
        origin_session_id="origin-abc",
    )
    row = (await db.load_schedules())[0]
    await runner.reconcile(row["id"])

    await db.update_schedule(row["id"], prompt="Current instructions")
    await dispatch_schedule(runner, row["id"])
    assert len(runs) == 1 and runs[0].prompt.endswith("Current instructions")


async def test_interval_retains_its_cadence_when_host_timezone_changes(setup, monkeypatch):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    runs = capture_model_runs(manager, monkeypatch)
    monkeypatch.setattr(scheduler, "local_timezone", lambda: "UTC")
    await save_schedule(db, schedule_id="original-zone", agent_id=agent["id"], name="Interval",
                        prompt="Keep the original cadence", interval_seconds=3600, created_at="2020-01-01")
    await runner.initialize(paused=True)
    old_job = schedule_job(runner, "original-zone")
    next_fire = runner.next_run_at("original-zone")
    monkeypatch.setattr(scheduler, "local_timezone", lambda: "Asia/Taipei")
    await dispatch_schedule(runner, "original-zone")
    assert len(runs) == 1 and runs[0].prompt.endswith("Keep the original cadence")
    assert schedule_job(runner, "original-zone") is old_job and runner.next_run_at("original-zone") == next_fire


@pytest.fixture
def schedule_clock(monkeypatch):
    class Clock(datetime):
        current: datetime

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(apscheduler_base, "datetime", Clock)
    monkeypatch.setattr("server.sessions.owner_runtime.datetime", Clock)
    return Clock


async def test_maintenance_skips_overlap_and_resumes_after_a_failed_sweep(setup, schedule_clock, monkeypatch):
    from apscheduler.events import EVENT_JOB_EXECUTED

    from server import monitor

    _, _, runner = setup
    start = datetime(2035, 1, 1, 12, tzinfo=UTC)
    schedule_clock.current = start - timedelta(minutes=1)
    monkeypatch.setattr("apscheduler.executors.base.datetime", schedule_clock)
    entered, release = asyncio.Event(), asyncio.Event()
    sweeps = []

    class Store:
        async def prune(self):
            sweeps.append(schedule_clock.current)
            if len(sweeps) == 1:
                entered.set()
                await release.wait()
                raise OSError("retention unavailable")

    monkeypatch.setattr(monitor, "monitor", Store())
    await runner.initialize(paused=True)
    jobs = runner._scheduler
    metrics = "__metrics_retention__"
    events = asyncio.Queue()

    def observe(event):
        if event.job_id == metrics:
            events.put_nowait(event.code)

    jobs.add_listener(observe, EVENT_JOB_MAX_INSTANCES | EVENT_JOB_EXECUTED)
    try:
        schedule_clock.current = start
        runner.start()
        await asyncio.wait_for(entered.wait(), 3)
        schedule_clock.current += timedelta(days=1)
        jobs.wakeup()
        assert await asyncio.wait_for(events.get(), 3) == EVENT_JOB_MAX_INSTANCES
        assert sweeps == [start]
        release.set()
        assert await asyncio.wait_for(events.get(), 3) == EVENT_JOB_EXECUTED
        schedule_clock.current += timedelta(days=1)
        jobs.wakeup()
        assert await asyncio.wait_for(events.get(), 3) == EVENT_JOB_EXECUTED
        assert sweeps == [start, start + timedelta(days=2)]
        assert datetime.fromisoformat(runner.next_run_at(metrics)) == start + timedelta(days=3)
    finally:
        release.set()


async def _completed_fire_awaiting_publication(manager, db, agent, fired_at):
    from server.crypto import encrypt

    owner = agent["user_id"]
    key = await UserManager(db).data_key_for(owner)
    await db.save_credential("prior", "claude-code", "Prior", "api_key", encrypt("selected", key), fired_at, user_id=owner)
    origin = await manager.create_session(agent["id"], backend="claude-code", credential_id="prior")
    await save_schedule(db, schedule_id="prior", agent_id=agent["id"], name="Prior", prompt="Original",
                        interval_seconds=3600, created_at=fired_at, origin_session_id=origin.id)
    fire = ScheduleFire.periodic("prior", fired_at)
    definition = await db.get_schedule_definition("prior")
    _, receipt = await manager.start_schedule_fire(fire, definition, "Original", decode_context(definition["knowledge_context"]))
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    await db.update_credential("prior", needs_reconnect=True, status="needs_reconnect")
    return fire, origin.id


@pytest.mark.parametrize("late_ms", [1000, 1001])
async def test_periodic_and_maintenance_coalesce_then_check_the_latest_tick(
    setup, schedule_clock, monkeypatch, tmp_path, late_ms,
):
    import time

    from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED

    from server import monitor
    from server.wiki import cleanup
    from server.wiki.history import WikiHistory
    from server.wiki.registry import WikiRegistry

    manager, db, runner = setup
    agent = await db.get_system_agent()
    runs = capture_model_runs(manager, monkeypatch)
    noon = datetime(2035, 1, 1, 12, tzinfo=UTC)  # 04:00 local in the fixture.
    schedule_clock.current = noon - timedelta(minutes=3)
    monkeypatch.setattr("apscheduler.executors.base.datetime", schedule_clock)
    monkeypatch.setattr("apscheduler.triggers.interval.datetime", schedule_clock)
    await save_schedule(db, schedule_id="minute", agent_id=agent["id"], name="Minute", prompt="Periodic",
                        interval_seconds=60, created_at=schedule_clock.current.isoformat())
    fire, target = await _completed_fire_awaiting_publication(manager, db, agent, schedule_clock.current.isoformat())
    settle = db.settle_schedule_fire
    attempts = []

    async def busy_until_after_noon(original, **fields):
        if original.schedule_id == fire.schedule_id:
            attempts.append(original)
            if len(attempts) <= 2:  # Initialization and the first registered sweep.
                raise DatabaseBusy("Publication delayed")
        return await settle(original, **fields)

    monkeypatch.setattr(db, "settle_schedule_fire", busy_until_after_noon)
    await runner.initialize(paused=True)
    assert attempts == [fire]
    jobs = runner._scheduler
    metrics, wiki, check = "__metrics_retention__", "__wiki_text_retention__", "__schedule_fire_reconciliation__"
    # Include a previous daily tick without accumulating a day's worth of 5s checks.
    jobs.modify_job(metrics, next_run_time=noon - timedelta(days=1))
    events = asyncio.Queue()
    jobs.add_listener(events.put_nowait, EVENT_JOB_EXECUTED | EVENT_JOB_MISSED | EVENT_JOB_ERROR)
    due = late_ms == 1000

    async def advance(when, daily):
        schedule_clock.current = when + timedelta(milliseconds=late_ms)
        runner.start()
        async with asyncio.timeout(5):
            results = [await events.get() for _ in range(3)]
        jobs.pause()
        assert {event.job_id for event in results} == {daily, "minute", check}
        assert all(event.scheduled_run_time == when for event in results)
        assert {event.code for event in results} == {EVENT_JOB_EXECUTED if due else EVENT_JOB_MISSED}
        assert events.empty()
        for job_id, interval in [(daily, 86400), ("minute", 60), (check, 5)]:
            assert datetime.fromisoformat(runner.next_run_at(job_id)) == when + timedelta(seconds=interval)

    path = tmp_path / "metrics.db"
    store = monitor.MetricsStore(str(path), retention_days=30)
    await store.initialize()
    monkeypatch.setattr(monitor, "monitor", store)
    registry = WikiRegistry()
    monkeypatch.setattr(cleanup, "registry", registry)
    try:
        store.record(monitor.Event("expired", ts=time.time() - 31 * 86400))
        store.record(monitor.Event("recent"))
        await store.drain()
        root = tmp_path / "vault"
        root.mkdir()
        registry.configure(agent["user_id"], root, agent["id"])
        vault = registry.store(agent["user_id"])
        history = WikiHistory(vault)
        for name in ("expired", "recent"):
            result = history.write(f"{name}.md", f"# {name}".encode(), None, "human", name)
            if name == "expired":
                with vault.connect() as conn:
                    conn.execute("UPDATE changes SET created_at='2000-01-01T00:00:00+00:00' WHERE id=?", (result["change_id"],))
        await advance(noon, metrics)
        pending = await db.get_schedule_definition("prior")
        assert ScheduleFire.from_active(pending) == fire and runner.fire_reconciliation_pending(pending)
        assert attempts == [fire] * (2 if due else 1)
        assert len(runs) == (2 if due else 1)
        assert (await db.get_schedule_definition("minute"))["last_run_outcome"] == ("success" if due else None)
        with closing(sqlite3.connect(path)) as reader:
            kinds = {row[0] for row in reader.execute("SELECT kind FROM events")}
            assert "recent" in kinds and ("expired" in kinds) != due
        if due:
            schedule_clock.current = noon + timedelta(seconds=5)
            runner.start()
            event = await asyncio.wait_for(events.get(), 3)
            jobs.pause()
            assert (event.job_id, event.code, event.scheduled_run_time) == (check, EVENT_JOB_EXECUTED, schedule_clock.current)
            assert datetime.fromisoformat(runner.next_run_at(check)) == noon + timedelta(seconds=10)
            completed = await db.get_schedule_definition("prior")
            assert completed["active_fire_id"] is None and completed["last_completed_fire_id"] == fire.fire_id
            assert completed["last_run_session_id"] == target and completed["last_run_outcome"] == "success"
        quarter = noon + timedelta(minutes=15)
        jobs.modify_job(wiki, next_run_time=quarter - timedelta(days=1))
        await advance(quarter, wiki)
        with vault.connect() as conn:
            retained = dict(conn.execute("SELECT c.reason, r.after_available FROM changes c "
                                         "JOIN change_retention r ON r.change_id=c.id"))
        assert retained == {"expired": int(not due), "recent": 1}
        assert attempts == [fire] * (3 if due else 1)
        assert [run.request_id for run in runs if run.session_id == target] == [fire.request_id]
        assert len(runs) == (3 if due else 1)
        row = await db.get_schedule_definition("minute")
        assert row["active_fire_id"] is None
        assert row["last_run_outcome"] == ("success" if due else None)
    finally:
        registry.close()
        await store.stop()


@pytest.mark.parametrize("live", [False, True])
async def test_snapshot_keeps_callback_time_separate_from_completion(setup, schedule_clock, monkeypatch, live):
    manager, db, runner = setup
    entered_at = datetime(2035, 1, 1, 1, tzinfo=UTC)
    schedule_clock.current = entered_at
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"]) if live else None
    runs = capture_model_runs(manager, monkeypatch)
    await save_schedule(db, schedule_id="entry-time", agent_id=agent["id"], name="Periodic reminder", prompt="Check status",
                        interval_seconds=3600, created_at=entered_at.isoformat(), origin_session_id=origin.id if origin else None)
    await runner.initialize(paused=True)
    reading, release = asyncio.Event(), asyncio.Event()
    read = db.get_schedule_definition

    async def hold_first_read(schedule_id):
        if schedule_id == "entry-time" and not reading.is_set():
            reading.set()
            await release.wait()
        return await read(schedule_id)

    monkeypatch.setattr(db, "get_schedule_definition", hold_first_read)
    firing = asyncio.create_task(dispatch_schedule(runner, "entry-time"))
    try:
        await asyncio.wait_for(reading.wait(), 3)
        schedule_clock.current += timedelta(seconds=30)
        release.set()
        await asyncio.wait_for(firing, 3)
        current = await read("entry-time")
        assert current["last_fired_at"] == "2035-01-01T01:00:00+00:00"
        assert current["last_completed_at"] == "2035-01-01T01:00:30+00:00"
        if origin is not None:
            await wait_dispatch_idle(manager, origin.id)
        assert len(runs) == 1 and current["last_run_session_id"] == runs[0].session_id
    finally:
        release.set()
        await asyncio.gather(firing, return_exceptions=True)


@pytest.mark.parametrize(
    "now, seconds, expected",
    [
        pytest.param("2026-03-08T09:30:00+00:00", 7200, "2026-03-08T04:30:00-07:00", id="spring-forward"),
        pytest.param("2026-11-01T08:45:00+00:00", 1800, "2026-11-01T01:15:00-08:00", id="fall-back"),
        pytest.param("2026-01-10T09:30:00+00:00", 60, "2026-01-10T01:31:00-08:00", id="ordinary-day"),
    ],
)
async def test_interval_first_fire_uses_elapsed_seconds(setup, schedule_clock, monkeypatch, now, seconds, expected):
    _, db, runner = setup
    schedule_clock.current = datetime.fromisoformat(now)
    agent = await db.get_system_agent()
    await save_schedule(
        db, schedule_id="elapsed", agent_id=agent["id"], name="elapsed", prompt="check",
        created_at=now, interval_seconds=seconds, timezone="America/Los_Angeles",
    )

    await runner.initialize(paused=True)

    assert runner.next_run_at("elapsed") == expected

    # Observe the interval timer in isolation from the maintenance jobs.
    runner._scheduler.remove_job("__metrics_retention__")
    runner._scheduler.remove_job("__wiki_text_retention__")
    delay = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(runner._scheduler, "_start_timer", delay.set_result)
    runner.start()
    assert await asyncio.wait_for(delay, timeout=3) == seconds


async def test_calendar_schedules_use_their_own_zones(setup, schedule_clock, monkeypatch):
    _, db, runner = setup
    schedule_clock.current = datetime.fromisoformat("2026-03-08T07:30:00+00:00")
    monkeypatch.setattr(apscheduler_cron, "get_localzone", lambda: ZoneInfo("America/New_York"))
    agent = await db.get_system_agent()
    await save_schedule(db,
        schedule_id="cron1",
        agent_id=agent["id"],
        name="morning",
        prompt="summarize",
        created_at="2026-01-01T00:00:00+00:00",
        cron="0 9 * * *",
        timezone="America/Los_Angeles",
        recurrence_label="Every day at 9:00 AM",
    )
    await runner.initialize(paused=True)

    assert runner.next_run_at("cron1") == "2026-03-08T09:00:00-07:00"
    assert runner.next_run_at("__metrics_retention__") == "2026-03-08T04:00:00-04:00"
    assert runner.next_run_at("__wiki_text_retention__") == "2026-03-08T04:15:00-04:00"


@pytest.mark.parametrize(
    "cron, first, following",
    [
        pytest.param("* * * * *", "2026-11-01T01:00:00-08:00", "2026-11-01T01:01:00-08:00", id="every-minute"),
        pytest.param("30 1 * * *", "2026-11-01T01:30:00-08:00", "2026-11-02T01:30:00-08:00", id="daily"),
    ],
)
async def test_cron_registers_and_advances_through_fall_back(setup, schedule_clock, monkeypatch, cron, first, following):
    _, db, runner = setup
    schedule_clock.current = datetime.fromisoformat("2026-11-01T08:59:59.500+00:00")
    agent = await db.get_system_agent()
    await save_schedule(
        db, schedule_id="fall-back", agent_id=agent["id"], name="fall back", prompt="check",
        created_at=schedule_clock.current.isoformat(), cron=cron, timezone="America/Los_Angeles",
    )

    await runner.initialize(paused=True)
    assert runner.next_run_at("fall-back") == first

    get_next_fire_time = apscheduler_cron.CronTrigger.get_next_fire_time

    def check_progress(trigger, previous, now):
        result = get_next_fire_time(trigger, previous, now)
        if previous is not None and result is not None:
            assert result.astimezone(UTC) > previous.astimezone(UTC)
        return result

    submitted = []
    monkeypatch.setattr(apscheduler_cron.CronTrigger, "get_next_fire_time", check_progress)
    monkeypatch.setattr(runner._executor, "submit_job", lambda job, times: submitted.extend(times))
    schedule_clock.current = datetime.fromisoformat(first).astimezone(UTC)
    runner.start()
    # Run the due-job pass synchronously so regressions fail without waiting for a timer.
    runner._scheduler._process_jobs()

    assert [time.isoformat() for time in submitted] == [first]
    assert runner.next_run_at("fall-back") == following


@pytest.mark.asyncio
async def test_initialize_retains_and_registers_missed_run_at_schedules(setup):
    """Overdue one-shots retain their original fire until input admission."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    # A one-time schedule with a fire time in the distant past.
    await save_schedule(db,
        schedule_id="missed1",
        agent_id=agent["id"],
        name="missed",
        prompt="should have run already",
        created_at="2026-01-01T00:00:00+00:00",
        run_at="2020-01-01T09:00:00+00:00",
        recurrence_label="Once on Jan 1 2020",
    )
    # A normal interval schedule that should survive.
    await save_schedule(db,
        schedule_id="recurring1",
        agent_id=agent["id"],
        name="recurring",
        prompt="keep going",
        created_at="2026-01-01T00:00:00+00:00",
        interval_seconds=3600,
    )
    assert len(await db.load_schedules()) == 2

    await runner.initialize(paused=True)

    remaining = await db.load_schedules()
    assert {r["id"] for r in remaining} == {"missed1", "recurring1"}
    assert runner.next_run_at("missed1") is not None
    assert runner._scheduler.get_job("recurring1") is not None


async def test_unrepresentable_legacy_interval_is_isolated_while_valid_jobs_start(setup):
    _manager, db, runner = setup
    agent = await db.get_system_agent()
    for identifier in ("bad-interval", "valid-interval"):
        await save_schedule(db, schedule_id=identifier, agent_id=agent["id"], name=identifier, prompt="Check status",
                            interval_seconds=3600, created_at="2026-01-01T00:00:00Z")
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE schedules SET interval_seconds=? WHERE id=?", (2**40, "bad-interval"))
    await runner.initialize(paused=True)
    invalid = await db.get_schedule_definition("bad-interval")
    assert not invalid["enabled"] and invalid["invalid_reason"].startswith("invalid_recurrence")
    assert runner.next_run_at("bad-interval") is None
    assert (await db.get_schedule_definition("valid-interval"))["enabled"]
    assert runner.next_run_at("valid-interval") is not None


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_definition_storage_rejects_invalid_interval_before_committing(setup, operation):
    from server.schedule_ai import ScheduleParseError

    _manager, db, runner = setup
    agent = await db.get_system_agent()
    fields = dict(schedule_id="write-boundary", agent_id=agent["id"], name="Check", prompt="Check status",
                  interval_seconds=3600, created_at="2026-01-01T00:00:00Z")
    before, job = None, None
    if operation == "update":
        await save_schedule(db, **fields)
        await runner.initialize(paused=True)
        before = await db.get_schedule_definition(fields["schedule_id"])
        job = runner._scheduler.get_job(fields["schedule_id"])
    with pytest.raises(ScheduleParseError, match="interval"):
        if operation == "create":
            await save_schedule(db, **{**fields, "interval_seconds": 2**63})
        else:
            await runner.update(before, {"interval_seconds": 2**40})
    assert await db.get_schedule_definition(fields["schedule_id"]) == before
    assert runner._scheduler.get_job(fields["schedule_id"]) is job
    assert db.health.cause is None


@pytest.mark.parametrize("invalid", ["knowledge", "run_at", "interval", "cron"])
@pytest.mark.parametrize("change", ["none", "edit", "delete"])
async def test_initial_invalid_definition_does_not_disable_its_replacement(setup, monkeypatch, invalid, change):
    _manager, db, runner = setup
    agent = await db.get_system_agent()
    await save_schedule(db, schedule_id="invalid", agent_id=agent["id"], name="Original", prompt="check",
                        interval_seconds=3600, created_at="2026-01-01T00:00:00Z")
    valid = await db.get_schedule_definition("invalid")
    column, value = {"knowledge": ("knowledge_context", None), "run_at": ("run_at", "bad-time"),
                     "interval": ("interval_seconds", 2**40), "cron": ("cron", "0 9 * * 1,")}[invalid]
    async with db.transaction(write=True) as tx:
        if invalid == "cron":
            await tx.execute("UPDATE schedules SET interval_seconds=NULL WHERE id='invalid'")
        await tx.execute(f"UPDATE schedules SET {column}=? WHERE id=?", (value, "invalid"))
    original = await db.get_schedule_definition("invalid")
    update = db.update_schedule
    observed, release = asyncio.Event(), asyncio.Event()

    async def hold_invalidation(identifier, **fields):
        if fields.get("invalid_reason") and not observed.is_set():
            observed.set()
            await release.wait()
        await update(identifier, **fields)

    monkeypatch.setattr(db, "update_schedule", hold_invalidation)
    initialization = asyncio.create_task(runner.initialize(paused=True))
    newer = None
    try:
        await asyncio.wait_for(observed.wait(), 3)
        if change != "none":
            newer = asyncio.create_task(runner.delete("invalid") if change == "delete" else runner.update(original, {
                "knowledge_context": valid["knowledge_context"], "run_at": None, "cron": None,
                "interval_seconds": 3600, "prompt": "Current task",
            }))
            async with asyncio.timeout(3):
                while True:
                    current = await db.get_schedule_definition("invalid")
                    if current is None or current["prompt"] == "Current task":
                        break
                    await asyncio.sleep(0)
        release.set()
        await initialization
        if newer is not None:
            await newer
        current = await db.get_schedule_definition("invalid")
        if change == "delete":
            assert current is None and runner.next_run_at("invalid") is None
        elif change == "edit":
            assert current["enabled"] and current["prompt"] == "Current task"
            assert current["invalid_reason"] is None and runner.next_run_at("invalid") is not None
        else:
            assert not current["enabled"] and runner.next_run_at("invalid") is None
            if invalid in {"interval", "cron"}:
                assert current["invalid_reason"].startswith("invalid_recurrence")
            else:
                assert current["invalid_reason"] == ("invalid_run_at" if invalid == "run_at" else "knowledge_contract_missing")
    finally:
        release.set()
        await asyncio.gather(initialization, *([newer] if newer is not None else []), return_exceptions=True)


async def test_origin_repoint_prevents_stale_target_invalidation(setup, monkeypatch):
    from server.agent_manager import AgentManager

    manager, db, runner = setup
    agent = await db.get_system_agent()
    other = await AgentManager(db).create_agent(name="Other target", user_id=agent["user_id"])
    wrong_origin = await manager.create_session(other["id"])
    right_origin = await manager.create_session(agent["id"])
    await save_schedule(db, schedule_id="repointed", agent_id=agent["id"], name="Retained", prompt="check",
                        interval_seconds=3600, created_at="2026-01-01T00:00:00Z", origin_session_id=wrong_origin.id)
    update = db.update_schedule
    observed, release = asyncio.Event(), asyncio.Event()

    async def hold_invalidation(identifier, **fields):
        if fields.get("invalid_reason") and not observed.is_set():
            observed.set()
            await release.wait()
        await update(identifier, **fields)

    monkeypatch.setattr(db, "update_schedule", hold_invalidation)
    registration = asyncio.create_task(runner.reconcile("repointed"))
    try:
        await asyncio.wait_for(observed.wait(), 3)
        await db.repoint_schedules_origin(wrong_origin.id, right_origin.id)
        release.set()
        await registration
        current = await db.get_schedule_definition("repointed")
        assert current["enabled"] and current["invalid_reason"] is None
        assert current["origin_session_id"] == right_origin.id
        assert runner._scheduler.get_job("repointed") is not None
    finally:
        release.set()
        await asyncio.gather(registration, return_exceptions=True)


@pytest.mark.asyncio
async def test_run_at_schedule_registers_date_trigger(setup):
    """A schedule with run_at registers an APScheduler DateTrigger."""
    from apscheduler.triggers.date import DateTrigger

    mgr, db, runner = setup
    agent = await db.get_system_agent()
    run_at = "2030-01-15T09:00:00+00:00"
    await save_schedule(db,
        schedule_id="once1",
        agent_id=agent["id"],
        name="one-time",
        prompt="do it once",
        created_at="2026-01-01T00:00:00+00:00",
        run_at=run_at,
        recurrence_label="Once on Jan 15 at 9:00 AM",
    )
    row = (await db.load_schedules())[0]
    await runner.reconcile(row["id"])

    job = schedule_job(runner, "once1")
    assert job is not None
    assert isinstance(job.trigger, DateTrigger)
    assert job.id != "once1"
    assert job.trigger.run_date == datetime.fromisoformat(run_at)


@pytest.mark.asyncio
async def test_run_at_schedule_deleted_after_fire(setup, monkeypatch):
    """After a one-time (run_at) schedule fires, its DB row is deleted."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    runs = capture_model_runs(mgr, monkeypatch)

    await save_schedule(db,
        schedule_id="once2",
        agent_id=agent["id"],
        name="one-time",
        prompt="do it once",
        created_at="2026-01-01T00:00:00+00:00",
        run_at="2020-01-15T09:00:00+00:00",
        recurrence_label="Once on Jan 15 at 9:00 AM",
    )
    assert len(await db.load_schedules()) == 1

    # Successful durable admission consumes the one-shot.
    await dispatch_schedule(runner, "once2")

    # Row gone from DB.
    assert await db.load_schedules() == []
    assert len(runs) == 1 and runs[0].prompt.endswith("do it once")


@pytest.mark.asyncio
async def test_run_at_schedule_deleted_after_fire_with_origin_session(setup, monkeypatch):
    """One-time schedule fires into an origin session and is deleted from DB."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()
    origin = await mgr.create_session(agent["id"], name="chat")

    runs = capture_model_runs(mgr, monkeypatch)

    await save_schedule(db,
        schedule_id="once3",
        agent_id=agent["id"],
        name="one-time",
        prompt="remind me",
        created_at="2026-01-01T00:00:00+00:00",
        run_at="2020-01-15T09:00:00+00:00",
        recurrence_label="Once on Jan 15 at 9:00 AM",
        origin_session_id=origin.id,
    )
    assert len(await db.load_schedules()) == 1

    await dispatch_schedule(runner, "once3")

    await wait_dispatch_idle(mgr, origin.id)
    assert [run.session_id for run in runs] == [origin.id]
    # DB row auto-deleted after the one-time fire.
    assert await db.load_schedules() == []


async def test_due_once_waits_for_the_original_periodic_fire_in_the_same_runner(setup, monkeypatch):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"], name="chat")
    schedule_id = "periodic-to-once"
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder",
                        prompt="Periodic work", interval_seconds=3600, origin_session_id=origin.id,
                        created_at="2026-01-01T00:00:00+00:00")
    await runner.initialize()
    date_attempted = asyncio.Event()
    start_once = manager.start_one_shot
    settle = db.settle_schedule_fire
    settlement_attempts = []

    async def observe_date_admission(*args, **kwargs):
        try:
            return await start_once(*args, **kwargs)
        finally:
            date_attempted.set()

    async def refuse_first_settlement(fire, **facts):
        settlement_attempts.append((fire, facts))
        if len(settlement_attempts) == 1:
            raise DatabaseBusy("The first settlement did not acquire the writer")
        return await settle(fire, **facts)

    monkeypatch.setattr(manager, "start_one_shot", observe_date_admission)
    monkeypatch.setattr(db, "settle_schedule_fire", refuse_first_settlement)
    monkeypatch.setattr(scheduler, "_RETRY_DELAY", timedelta(milliseconds=50))
    periodic = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    try:
        async with asyncio.timeout(3):
            while not runs:
                await asyncio.sleep(0.01)
        run_at = (datetime.now(UTC) + timedelta(milliseconds=100)).isoformat()
        delivery = f"schedule:{schedule_id}:{run_at}"
        await runner.update(await db.get_schedule_definition(schedule_id), {
            "run_at": run_at, "interval_seconds": None, "prompt": "Once work",
        })
        await asyncio.wait_for(date_attempted.wait(), 3)
        waiting = await db.get_schedule_definition(schedule_id)
        assert waiting is not None and waiting["enabled"] and waiting["run_at"] == run_at
        assert await manager.source_receipt("schedule", delivery) is None

        runs[0].release.set()
        await asyncio.wait_for(periodic, 3)
        assert len(settlement_attempts) == 2 and settlement_attempts[0] == settlement_attempts[1]
        async with asyncio.timeout(3):
            while len(runs) < 2:
                await asyncio.sleep(0.01)
        assert await db.get_schedule_definition(schedule_id) is None
        session_id, receipt = await manager.source_receipt("schedule", delivery)
        assert session_id == origin.id and receipt.request_id == runs[1].request_id
        assert [run.prompt.split("\n\n")[-1] for run in runs] == ["Periodic work", "Once work"]
        runs[1].release.set()
        assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
        await wait_dispatch_idle(manager, origin.id)
    finally:
        runner.begin_shutdown()
        for item in manager.dispatch_snapshot(origin.id)["items"]:
            await manager.cancel_request(origin.id, item["request_id"])
        await manager.interrupt(origin.id)
        await wait_dispatch_idle(manager, origin.id)
        await asyncio.wait_for(periodic, 3)
        await runner.shutdown()


@pytest.mark.parametrize("mode", ["origin", "temporary"])
async def test_replayed_fire_and_late_settlement_preserve_the_paired_snapshots(setup, monkeypatch, mode):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"]) if mode == "origin" else None
    schedule_id = "paired-snapshots"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder",
                        prompt="Periodic work", interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00",
                        origin_session_id=origin.id if origin else None)
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    admitted = asyncio.Queue()
    published = asyncio.Queue()
    other_account = []
    start_fire = manager.start_schedule_fire
    source_receipt = manager.source_receipt

    async def observe_admission(fire, definition, prompt, context, **kwargs):
        if runs:
            result = await start_fire(fire, definition, prompt, context, **kwargs)
        else:
            # Both attempts see an empty lookup, then race at the Owner's
            # write boundary. Temporary mode prepares distinct candidates.
            both_read = asyncio.Event()
            empty_reads = 0

            async def hold_empty_lookup(*args, **options):
                nonlocal empty_reads
                value = await source_receipt(*args, **options)
                if value is None and empty_reads < 2:
                    empty_reads += 1
                    if empty_reads == 2:
                        both_read.set()
                    await both_read.wait()
                return value

            with monkeypatch.context() as fault:
                fault.setattr(manager, "source_receipt", hold_empty_lookup)
                a, b = await asyncio.gather(
                    start_fire(fire, definition, prompt, context, **kwargs),
                    start_fire(fire, definition, prompt, context, **kwargs),
                )
            assert a[0] == b[0] and a[1].request_id == b[1].request_id == fire.request_id
            assert {a[1].disposition, b[1].disposition} == {"accepted", "duplicate"}
            result = a if a[1].disposition == "accepted" else b
        admitted.put_nowait((fire, definition, prompt, context, result))
        return result

    async def record_publication(frame):
        if frame["type"] == "schedules_changed":
            published.put_nowait(await db.get_schedule_definition(schedule_id))

    async def record_other_account(frame):
        if frame["type"] == "schedules_changed":
            other_account.append(frame)

    monkeypatch.setattr(manager, "start_schedule_fire", observe_admission)
    manager.on_broadcast("schedule-snapshots", record_publication, user_id=agent["user_id"])
    manager.on_broadcast("other-account", record_other_account, user_id="another-account")
    firings = []
    try:
        firings.append(asyncio.create_task(dispatch_schedule(runner, schedule_id)))
        first, definition, prompt, context, (first_session, _) = await asyncio.wait_for(admitted.get(), 3)
        first_active = await asyncio.wait_for(published.get(), 3)
        assert (first_active["active_fire_id"], first_active["active_request_id"],
                first_active["active_session_id"], first_active["active_fired_at"]) == (
            first.fire_id, first.request_id, first_session, first.fired_at,
        )
        assert first_active["last_completed_fire_id"] is None
        async with asyncio.timeout(3):
            while len(runs) < 1:
                await asyncio.sleep(0.01)
        runs[0].release.set()
        await asyncio.wait_for(firings[0], 3)
        first_completed = await asyncio.wait_for(published.get(), 3)
        assert first_completed["active_fire_id"] is None
        assert (first_completed["last_completed_fire_id"], first_completed["last_fired_at"],
                first_completed["last_run_session_id"], first_completed["last_run_outcome"]) == (
            first.fire_id, first.fired_at, first_session, "success",
        )
        if origin is not None:
            assert first.delivery_id not in origin._delivery_receipts

        firings.append(asyncio.create_task(dispatch_schedule(runner, schedule_id)))
        second, _, _, _, (second_session, _) = await asyncio.wait_for(admitted.get(), 3)
        second_active = await asyncio.wait_for(published.get(), 3)
        assert second_active["active_fire_id"] == second.fire_id != first.fire_id
        assert second_active["active_session_id"] == second_session
        assert second_active["last_completed_fire_id"] == first.fire_id
        assert second_active["last_run_session_id"] == first_session
        assert second_active["last_completed_at"] == first_completed["last_completed_at"]

        replay_session, replay_receipt = await start_fire(first, definition, prompt, context)
        assert replay_session == first_session and replay_receipt.request_id == first.request_id
        assert replay_receipt.disposition == "duplicate"
        late_time = "2035-01-01T00:00:00+00:00"
        assert not await db.settle_schedule_fire(first, completed_at=late_time, outcome="failed")
        assert await db.get_schedule_definition(schedule_id) == second_active
        async with asyncio.timeout(3):
            while len(runs) < 2:
                await asyncio.sleep(0.01)
        runs[1].release.set()
        await asyncio.wait_for(firings[1], 3)
        second_completed = await asyncio.wait_for(published.get(), 3)
        assert second_completed["active_fire_id"] is None
        assert second_completed["last_completed_fire_id"] == second.fire_id
        assert second_completed["last_run_session_id"] == second_session
        assert not await db.settle_schedule_fire(first, completed_at=late_time, outcome="failed")
        assert await db.get_schedule_definition(schedule_id) == second_completed
        assert [run.request_id for run in runs] == [first.request_id, second.request_id]
        assert {row["id"] for row in await db.load_sessions(include_archived=True)} == {first_session, second_session}
        assert not other_account
    finally:
        for run in runs:
            run.release.set()
        for firing in firings:
            if not firing.done():
                firing.cancel()
        await asyncio.gather(*firings, return_exceptions=True)
        manager.remove_broadcast("schedule-snapshots")
        manager.remove_broadcast("other-account")


@pytest.mark.parametrize("interruption", ["owner-cancelled", "registration-closed", "agent-archive"])
async def test_periodic_admission_interrupted_after_sql_leaves_no_target_or_input(setup, monkeypatch, interruption):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    if interruption == "agent-archive":
        agent = await AgentManager(db).create_agent(name="Agent to archive", user_id=agent["user_id"])
    schedule_id = "interrupted-admission"
    runs = capture_model_runs(manager, monkeypatch)
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder",
                        prompt="Periodic work", interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00")
    await runner.initialize(paused=True)
    entered, release = asyncio.Event(), asyncio.Event()
    original_owner = None
    fire_id = None
    execute = db.conn.execute
    archive = None
    archive_read, release_archive_read = asyncio.Event(), asyncio.Event()
    configured, release_configuration = asyncio.Event(), asyncio.Event()

    if interruption == "agent-archive":
        load_configuration = db.get_live_agent_configuration
        load_agent = AgentManager.get_agent

        async def hold_configuration(*args, **kwargs):
            config = await load_configuration(*args, **kwargs)
            if args[0] == agent["id"] and not configured.is_set():
                configured.set()
                await release_configuration.wait()
            return config

        async def hold_archive_read(*args, **kwargs):
            snapshot = await load_agent(*args, **kwargs)
            if asyncio.current_task() is archive:
                archive_read.set()
                await release_archive_read.wait()
            return snapshot

        monkeypatch.setattr(db, "get_live_agent_configuration", hold_configuration)
        monkeypatch.setattr(AgentManager, "get_agent", hold_archive_read)

    async def hold_active_write(sql, *args, **kwargs):
        nonlocal original_owner, fire_id
        cursor = await execute(sql, *args, **kwargs)
        if sql.startswith("UPDATE schedules SET active_fire_id="):
            original_owner = db._write_owner
            fire_id = args[0][0]
            entered.set()
            await release.wait()
        return cursor

    monkeypatch.setattr(db.conn, "execute", hold_active_write)
    firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    try:
        if interruption == "agent-archive":
            await asyncio.wait_for(configured.wait(), 3)
            archive = asyncio.create_task(manager.archive_agent(agent["id"], user_id=agent["user_id"]))
            await asyncio.wait_for(archive_read.wait(), 3)
            release_configuration.set()
        await asyncio.wait_for(entered.wait(), 3)
        if interruption == "owner-cancelled":
            original_owner.cancel()
            await asyncio.sleep(0)
        elif interruption == "agent-archive":
            release_archive_read.set()
            async with asyncio.timeout(3):
                while agent["id"] not in manager._closed_agents:
                    await asyncio.sleep(0)
            assert not archive.done()
        else:
            runner.begin_shutdown()
        release.set()
        await asyncio.wait_for(firing, 3)
        if archive is not None:
            assert (await asyncio.wait_for(archive, 3))["archived"]
        row = await db.get_schedule_definition(schedule_id)
        assert row["active_fire_id"] is None and row["last_completed_fire_id"] is None
        assert await manager.source_receipt("schedule", f"schedule:{schedule_id}:periodic:{fire_id}") is None
        assert not await db.load_sessions(include_archived=True)
        assert not manager.sessions and not runs
    finally:
        release.set()
        release_archive_read.set()
        release_configuration.set()
        await asyncio.gather(*(task for task in (firing, archive) if task is not None), return_exceptions=True)
        await runner.shutdown()


@pytest.mark.parametrize(("change", "target", "once"), [
    ("disable-account", "origin", False),
    ("disable-account", "temporary", False),
    ("disable-account", "temporary", True),
    ("reconnect", "origin", True),
    ("reconnect", "temporary", False),
    ("invalid-agent", "temporary", True),
    ("change-backend", "temporary", False),
    ("change-backend", "origin", False),
])
async def test_schedule_writer_rechecks_account_and_temporary_backend(setup, monkeypatch, change, target, once):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    await db.update_agent(agent["id"], backend="claude-code")
    origin = await manager.create_session(agent["id"]) if target == "origin" else None
    runs = capture_model_runs(manager, monkeypatch)
    run_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat() if once else None
    await save_schedule(db, schedule_id="target", agent_id=agent["id"], name="Reminder",
                        prompt="Scheduled work", interval_seconds=None if once else 3600, run_at=run_at,
                        origin_session_id=origin.id if origin is not None else None,
                        created_at="2026-01-01T00:00:00+00:00")
    sessions_before = await db.load_sessions(include_archived=True)
    entered, release = asyncio.Event(), asyncio.Event()
    admit = db.admit_client_submission
    delivery = None

    async def before_writer(*args, **kwargs):
        nonlocal delivery
        delivery = kwargs["schedule"].fire.delivery_id
        entered.set()
        await release.wait()
        return await admit(*args, **kwargs)

    monkeypatch.setattr(db, "admit_client_submission", before_writer)
    await runner.initialize(paused=True)
    firing = asyncio.create_task(dispatch_schedule(runner, "target"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if change == "disable-account":
            assert await db.set_user_disabled(agent["user_id"], at=datetime.now(UTC).isoformat())
        elif change == "reconnect":
            await db.save_credential("waiting", "claude-code", "Waiting", "api_key", "unused", "now", user_id=agent["user_id"])
            await db.update_credential("waiting", needs_reconnect=True)
            await db.update_agent(agent["id"], credential_id="waiting")
        elif change == "invalid-agent":
            async with db.transaction() as tx:
                await tx.execute("UPDATE agents SET mcp_servers='null' WHERE id=?", (agent["id"],))
        else:
            await db.update_agent(agent["id"], backend="codex")
        release.set()
        await asyncio.wait_for(firing, 3)
        row = await db.get_schedule_definition("target")
        assert row is not None and row["enabled"] and row["run_at"] == run_at
        assert row["active_fire_id"] is None
        assert delivery is not None
        if change == "change-backend" and origin is not None:
            assert [run.session_id for run in runs] == [origin.id]
            assert origin.backend == "claude-code"
            assert (await db.get_source_submission("schedule", delivery))["session_id"] == origin.id
            assert row["last_run_session_id"] == origin.id and row["last_run_outcome"] == "success"
        else:
            assert await db.get_source_submission("schedule", delivery) is None
            assert await db.load_sessions(include_archived=True) == sessions_before
            assert row["last_completed_fire_id"] is None
            assert runner.next_run_at("target") is not None
            assert not runs
    finally:
        release.set()
        await asyncio.wait_for(firing, 3)


@pytest.mark.parametrize("control", ["pause-resume", "delete", "rebind"])
async def test_periodic_callback_cannot_admit_after_its_captured_definition_changes(setup, monkeypatch, control):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"]) if control == "rebind" else None
    schedule_id = "superseded-callback"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder",
                        prompt="Periodic work", interval_seconds=3600, created_at="2026-01-01T00:00:00+00:00",
                        origin_session_id=origin.id if origin else None)
    await runner.initialize(paused=True)
    runs = capture_model_runs(manager, monkeypatch)
    captured = asyncio.Queue()
    release = asyncio.Event()
    start_fire = manager.start_schedule_fire

    async def hold_captured_fire(fire, definition, *args, **kwargs):
        captured.put_nowait((fire, definition))
        await release.wait()
        return await start_fire(fire, definition, *args, **kwargs)

    monkeypatch.setattr(manager, "start_schedule_fire", hold_captured_fire)
    next_run = runner.next_run_at(schedule_id)
    firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    try:
        fire, original = await asyncio.wait_for(captured.get(), 3)
        if control == "pause-resume":
            await runner.update(original, {"enabled": False})
            paused = await db.get_schedule_definition(schedule_id)
            await runner.update(paused, {"enabled": True})
        elif control == "delete":
            await runner.delete(schedule_id)
        else:
            replacement = await manager.create_session(agent["id"])
            await db.repoint_schedules_origin(origin.id, replacement.id)
        current = await db.get_schedule_definition(schedule_id)
        sessions = await db.load_sessions(include_archived=True)
        release.set()
        await asyncio.wait_for(firing, 3)
        assert await db.get_schedule_definition(schedule_id) == current
        assert await db.load_sessions(include_archived=True) == sessions
        assert await manager.source_receipt("schedule", fire.delivery_id) is None
        assert not runs
        if control == "rebind":
            assert runner.next_run_at(schedule_id) == next_run
            await dispatch_schedule(runner, schedule_id)
            successor_fire, _ = await asyncio.wait_for(captured.get(), 3)
            assert successor_fire.delivery_id != fire.delivery_id
            assert [run.session_id for run in runs] == [replacement.id]
            assert (await db.get_schedule_definition(schedule_id))["last_completed_fire_id"] == successor_fire.fire_id
    finally:
        release.set()
        await asyncio.gather(firing, return_exceptions=True)
        await runner.shutdown()


async def test_once_does_not_treat_a_human_submission_with_its_client_key_as_accepted(setup, monkeypatch):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    origin = await manager.create_session(agent["id"])
    schedule_id = "same-client-key"
    run_at = "2020-01-01T01:00:00Z"
    delivery = f"schedule:{schedule_id}:{run_at}"
    await save_schedule(db, schedule_id=schedule_id, agent_id=agent["id"], name="Reminder", prompt="Once work",
                        run_at=run_at, created_at=run_at, origin_session_id=origin.id)
    await runner.initialize(paused=True)
    definition = await db.get_schedule_definition(schedule_id)
    runs = capture_model_runs(manager, monkeypatch)
    human = await manager.start_message(origin.id, runner._compose_prompt(definition, definition["prompt"]),
                                        client_request_id=source_submission_client_id("schedule", delivery))
    assert (await asyncio.wait_for(human.wait(), 2)).outcome.status == "success"
    await wait_dispatch_idle(manager, origin.id)

    await dispatch_schedule(runner, schedule_id)

    assert await db.get_schedule_definition(schedule_id) == definition
    assert runner.next_run_at(schedule_id) is not None
    assert await manager.source_receipt("schedule", delivery) is None
    assert [run.request_id for run in runs] == [human.request_id]


@pytest.mark.parametrize("busy_reads", [0, 2])
async def test_consumed_one_shot_is_visible_after_owner_cancel_during_commit(setup, monkeypatch, busy_reads):
    from server.db.base import DatabaseBusy
    from server.sessions.owner import SessionOwnerUnavailable

    manager, db, runner = setup
    agent = await db.get_system_agent()
    run_at = "2020-01-01T01:00:00Z"
    await save_schedule(db, schedule_id="commit-cancel", agent_id=agent["id"], name="Commit before cancellation",
                        prompt="Run once", created_at="2019-01-01T00:00:00Z", run_at=run_at)
    schedule = await db.get_schedule_definition("commit-cancel")
    context = for_account(session_id="definition", request_id="commit-cancel", user_id=agent["user_id"], prompt="Run once")
    entered, release = asyncio.Event(), asyncio.Event()
    execute, commit = db.conn.execute, db.conn.commit
    read = db.ended_queue_inputs
    original = None
    checks = 0

    async def observe_sql(sql, *args, **kwargs):
        nonlocal original
        cursor = await execute(sql, *args, **kwargs)
        if sql.startswith("DELETE FROM schedules WHERE id="):
            original = next(owner for owner in manager._session_owners.values() if owner.task is db._write_owner)
        return cursor

    async def hold_commit():
        if original is not None and not entered.is_set():
            entered.set()
            await release.wait()
        await commit()

    monkeypatch.setattr(db.conn, "execute", observe_sql)
    monkeypatch.setattr(db.conn, "commit", hold_commit)

    async def read_after_contention(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks <= busy_reads:
            raise DatabaseBusy("Controlled failure to acquire the queue read")
        return await read(*args, **kwargs)

    monkeypatch.setattr(db, "ended_queue_inputs", read_after_contention)
    admission = asyncio.create_task(dispatch_schedule(runner, "commit-cancel") if busy_reads else
                                    manager.start_one_shot(schedule, "Run once", context))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert manager.get_session(original.session.id) is None
        original.task.cancel()
        await asyncio.sleep(0)
        release.set()
        if busy_reads:
            await asyncio.wait_for(admission, 3)
        else:
            with pytest.raises(SessionOwnerUnavailable):
                await asyncio.wait_for(admission, 3)
        await asyncio.wait_for(asyncio.shield(original.cleanup), 3)
        assert checks == busy_reads + 1
        sid, receipt = await manager.start_one_shot(schedule, "Run once", context)
        assert sid == original.session.id and receipt.accepted
        assert (await receipt.wait()).state == "unavailable"
        assert await db.get_schedule_definition("commit-cancel") is None
        assert manager.get_session(sid, agent["user_id"]) is original.session
        snapshot = manager.dispatch_snapshot(sid)
        assert snapshot["paused"] and [item["request_id"] for item in snapshot["items"]] == [receipt.request_id]
        assert (await db.get_submission_for_request(sid, receipt.request_id))["execution_state"] == "pending"
        await manager.archive_session(sid, replace=False, only_request_id=receipt.request_id)
        assert manager.get_session(sid) is None and not manager.drain_blockers()
        assert (await manager.source_receipt("schedule", f"schedule:commit-cancel:{run_at}"))[1].request_id == receipt.request_id
    finally:
        release.set()
        await asyncio.gather(admission, return_exceptions=True)


@pytest.fixture(params=["claude_runtime", "native_runtime"], ids=["claude-code", "codex"])
def rewind_runtime(request):
    return request.getfixturevalue(request.param)


async def test_rewind_keeps_the_relationship_pending_between_fork_reservation_and_archive(
    rewind_runtime, tmp_path, monkeypatch,
):
    # A scheduled opening on a rewind must install actual replay history.
    manager, db, old = rewind_runtime[:3]
    if old.backend == "codex":
        rewind_runtime.mode[0] = "replay_installed"
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
        (tmp_path / "claude-plan.json").write_text('{"save_input_history": true}')
    runner = ScheduleRunner(manager, db)
    agent = await db.get_system_agent()
    await db.append_message(session_id=old.id, seq=0, role="user", type="text", content="Rewind here")
    run_at = "2020-01-01T01:00:00Z"
    await save_schedule(db, schedule_id="rewind-rebind", agent_id=agent["id"], name="Rewind reminder",
                        prompt="Run once", created_at="2019-01-01T00:00:00Z", run_at=run_at,
                        origin_session_id=old.id)
    await runner.initialize(paused=True)
    runs = []
    make_run = manager._make_run

    def observe_run(session, *args, **kwargs):
        runs.append(session.id)
        return make_run(session, *args, **kwargs)

    monkeypatch.setattr(manager, "_make_run", observe_run)
    handoff, release_archive = asyncio.Event(), asyncio.Event()
    fire_captured = asyncio.Event()
    archive = manager._archive_original
    start = manager.start_one_shot
    delivery_id = f"schedule:rewind-rebind:{run_at}"

    async def observe_fire(*args, **kwargs):
        fire_captured.set()
        return await start(*args, **kwargs)

    async def hold_rewind_archive(*args, **kwargs):
        handoff.set()
        await release_archive.wait()
        return await archive(*args, **kwargs)

    monkeypatch.setattr(manager, "_archive_original", hold_rewind_archive)
    monkeypatch.setattr(manager, "start_one_shot", observe_fire)
    rewind = asyncio.create_task(manager.fork_session(old.id, 0))
    firing = None
    try:
        await asyncio.wait_for(handoff.wait(), 3)
        assert manager.get_session(old.id) is old
        firing = asyncio.create_task(dispatch_schedule(runner, "rewind-rebind"))
        await asyncio.wait_for(fire_captured.wait(), 3)
        assert not (await asyncio.wait({firing}, timeout=.1))[0]
        assert await manager.source_receipt("schedule", delivery_id) is None
        assert (await db.get_schedule_definition("rewind-rebind"))["origin_session_id"] == old.id

        release_archive.set()
        successor = await asyncio.wait_for(rewind, 3)
        await asyncio.wait_for(firing, 3)
        target, receipt = await manager.source_receipt("schedule", delivery_id)
        assert target == successor.id and receipt.accepted
        completion = await asyncio.wait_for(receipt.wait(), 3)
        assert completion.outcome.status == "success", (completion.outcome.code, completion.outcome.message)
        assert not successor.fork_needs_replay
        assert runs == [successor.id]
        assert manager.get_session(old.id) is None and schedule_job(runner, "rewind-rebind") is None
    finally:
        release_archive.set()
        await asyncio.gather(rewind, *([firing] if firing else []), return_exceptions=True)
        await runner.shutdown()


@pytest.mark.asyncio
async def test_repoint_schedules_origin():
    """repoint_schedules_origin moves only schedules anchored to the old session
    and returns those (post-update) rows; unrelated schedules stay put."""
    db = Database(":memory:")
    await db.initialize()
    await create_account(db)
    try:
        agent = await db.get_system_agent()
        await save_schedule(db,
            schedule_id="a",
            agent_id=agent["id"],
            name="anchored",
            prompt="p",
            created_at="t",
            interval_seconds=60,
            origin_session_id="old-sess",
        )
        await save_schedule(db,
            schedule_id="b",
            agent_id=agent["id"],
            name="other",
            prompt="p",
            created_at="t",
            interval_seconds=60,
            origin_session_id="someone-else",
        )

        # No match → empty, nothing changed.
        assert await db.repoint_schedules_origin("ghost", "new-sess") == []

        affected = await db.repoint_schedules_origin("old-sess", "new-sess")
        assert [r["id"] for r in affected] == ["a"]
        assert affected[0]["origin_session_id"] == "new-sess"

        rows = {r["id"]: r for r in await db.load_schedules()}
        assert rows["a"]["origin_session_id"] == "new-sess"
        assert rows["b"]["origin_session_id"] == "someone-else"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_schedule_recurrence_columns_roundtrip():
    """cron / timezone / recurrence_label persist and load; interval is NULL
    for a cron schedule."""
    db = Database(":memory:")
    await db.initialize()
    await create_account(db)
    try:
        agent = await db.get_system_agent()
        await save_schedule(db,
            schedule_id="s1",
            agent_id=agent["id"],
            name="n",
            prompt="p",
            created_at="t",
            cron="*/15 * * * *",
            timezone="UTC",
            recurrence_label="Every 15 minutes",
        )
        row = (await db.load_schedules())[0]
        assert row["cron"] == "*/15 * * * *"
        assert row["timezone"] == "UTC"
        assert row["recurrence_label"] == "Every 15 minutes"
        assert row["interval_seconds"] is None
        assert row["run_at"] is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_run_at_column_roundtrip():
    """run_at persists and loads correctly; cron/interval stay NULL."""
    db = Database(":memory:")
    await db.initialize()
    await create_account(db)
    try:
        agent = await db.get_system_agent()
        run_at = "2030-01-15T09:00:00+00:00"
        await save_schedule(db,
            schedule_id="once-db",
            agent_id=agent["id"],
            name="one-time task",
            prompt="do it once",
            created_at="t",
            run_at=run_at,
            recurrence_label="Once on Jan 15 at 9:00 AM",
        )
        row = (await db.load_schedules())[0]
        assert row["run_at"] == run_at
        assert row["interval_seconds"] is None
        assert row["cron"] is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_saved_recurrence_definitions_survive_reopen(tmp_path):
    path = tmp_path / "recurrences.db"
    db = Database(str(path))
    await db.initialize()
    owner, _ = await create_account(db)
    agent = await db.get_system_agent(owner["id"])
    for identity, recurrence in (
        ("interval", {"interval_seconds": 120}),
        ("cron", {"cron": "0 6 * * *", "timezone": "UTC", "recurrence_label": "Every day at 6 AM"}),
        ("once", {"run_at": "2030-01-15T09:00:00+00:00", "recurrence_label": "Once"}),
    ):
        await save_schedule(db, schedule_id=identity, agent_id=agent["id"], name=identity,
                            prompt="Preserve this exact request", created_at="t", **recurrence)
    expected = await db.load_schedules()
    await db.close()
    for _ in range(2):
        db = Database(str(path))
        await db.initialize()
        try:
            assert await db.load_schedules() == expected
            interval = await db.get_schedule_definition("interval")
            assert interval["interval_seconds"] == 120 and interval["cron"] is None and interval["run_at"] is None
            assert (await db.get_agent(agent["id"]))["user_id"] == owner["id"]
        finally:
            await db.close()



# ---------------------------------------------------------------- overlap


@pytest.mark.asyncio
async def test_a_fire_is_skipped_while_the_previous_one_is_still_running(
    setup, monkeypatch
):
    """A schedule that runs every 5 minutes and takes 10 would otherwise stack
    runs on top of each other until the box gives out."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    runs = capture_model_runs(mgr, monkeypatch, hold=True)
    await save_schedule(db,
        schedule_id="busy1",
        agent_id=agent["id"],
        name="slow",
        prompt="do it",
        interval_seconds=60,
        created_at="2026-01-01T00:00:00+00:00",
    )

    firing = asyncio.create_task(dispatch_schedule(runner, "busy1"))
    resumed = None
    try:
        async with asyncio.timeout(2):
            while not runs:
                await asyncio.sleep(0)
        first_sid = (await db.load_schedules())[0]["active_session_id"]
        assert first_sid == runs[0].session_id
        assert mgr.session_is_executing(mgr.get_session(first_sid))
        await dispatch_schedule(runner, "busy1")
        assert len(runs) == 1, "a second run started while the first was going"

        runs[0].release.set()
        await asyncio.wait_for(firing, 2)
        resumed = asyncio.create_task(dispatch_schedule(runner, "busy1"))
        async with asyncio.timeout(2):
            while len(runs) != 2:
                await asyncio.sleep(0)
        runs[1].release.set()
        await asyncio.wait_for(resumed, 2)
        assert runs[1].session_id != first_sid
    finally:
        for run in runs:
            run.release.set()
        await asyncio.gather(*([firing, resumed] if resumed is not None else [firing]))


@pytest.mark.asyncio
async def test_a_gone_or_idle_previous_session_never_blocks(setup, monkeypatch):
    """The guard must not wedge a schedule: a deleted or finished session is
    not a reason to skip forever."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    runs = capture_model_runs(mgr, monkeypatch)
    await save_schedule(db,
        schedule_id="gone1",
        agent_id=agent["id"],
        name="n",
        prompt="p",
        interval_seconds=60,
        created_at="2026-01-01T00:00:00+00:00",
    )
    await dispatch_schedule(runner, "gone1")
    await mgr.delete_session(runs[0].session_id)

    await dispatch_schedule(runner, "gone1")
    assert len(runs) == 2 and runs[0].session_id != runs[1].session_id


@pytest.mark.asyncio
async def test_a_fire_does_not_pile_up_behind_another_fire_in_a_chat(
    setup, monkeypatch
):
    """Origin-session mode queues behind the user's own turn — that's the
    design. Queuing behind a *previous fire* is a pile-up."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()
    origin = await mgr.create_session(agent["id"], name="chat")

    runs = capture_model_runs(mgr, monkeypatch, hold=True)
    await save_schedule(db,
        schedule_id="chat1",
        agent_id=agent["id"],
        name="daily",
        prompt="summarize",
        interval_seconds=60,
        created_at="2026-01-01T00:00:00+00:00",
        origin_session_id=origin.id,
    )

    human = await mgr.start_message(origin.id, "The user's original task")
    firing = None
    try:
        async with asyncio.timeout(2):
            while not runs:
                await asyncio.sleep(0)
        queued_human = await mgr.start_message(origin.id, "An unrelated queued input")
        firing = asyncio.create_task(dispatch_schedule(runner, "chat1"))
        async with asyncio.timeout(2):
            while (await db.get_schedule_definition("chat1"))["active_fire_id"] is None:
                await asyncio.sleep(0)
        first = mgr.dispatch_snapshot(origin.id)["items"]
        assert [item["source"] for item in first] == ["human", "schedule"]
        assert first[0]["request_id"] == queued_human.request_id
        assert first[1]["summary"].endswith("summarize")
        await dispatch_schedule(runner, "chat1")
        assert mgr.dispatch_snapshot(origin.id)["items"] == first, "a second fire queued behind the first"
        assert len(runs) == 1
        for n in range(3):
            async with asyncio.timeout(2):
                while len(runs) <= n:
                    await asyncio.sleep(0)
            runs[n].release.set()
        await asyncio.wait_for(firing, 2)
        row = await db.get_schedule_definition("chat1")
        assert row["active_fire_id"] is None and row["last_run_outcome"] == "success"
    finally:
        for item in mgr.dispatch_snapshot(origin.id)["items"]:
            await mgr.cancel_request(origin.id, item["request_id"])
        await mgr.interrupt(origin.id)
        await asyncio.wait_for(human.wait(), 2)
        if firing is not None:
            await asyncio.wait_for(firing, 2)
        await mgr.await_session_execution(origin.id, timeout=2)


async def test_fresh_fire_is_admitted_and_owned_by_dispatch(setup, monkeypatch):
    mgr, db, runner = setup
    agent = await db.get_system_agent()
    entered = asyncio.Event()
    captured = {}

    async def observe(event):
        if event.get("type") != "attempt_started":
            return
        captured.update(session_id=event["session_id"], request_id=event["request_id"], attempt_id=event["attempt_id"])
        entered.set()

    runs = capture_model_runs(mgr, monkeypatch, hold=True)
    mgr.on_broadcast("owned-schedule", observe)
    await save_schedule(db,
        schedule_id="owned-schedule", agent_id=agent["id"], name="owned",
        prompt="scheduled work", interval_seconds=3600,
        created_at="2026-10-17T00:00:00+00:00",
    )
    firing = asyncio.create_task(dispatch_schedule(runner, "owned-schedule"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        original = [row for row in await db.load_messages(captured["session_id"]) if row["role"] == "user"]
        assert len(original) == 1
        context = original[0]["tool_input"]["request_context"]
        assert context["source"] == "schedule" and context["request_id"] == captured["request_id"]
        assert captured["attempt_id"]
        assert mgr.running_turns_for(agent["user_id"]) == 1
        await mgr.drain_turns()
        await asyncio.wait_for(firing, 2)
        assert mgr.running_turns_for(agent["user_id"]) == 0
        assert len(runs) == 1
        outcomes = [row["content"] for row in await db.load_messages(captured["session_id"]) if row["type"] == "result"]
        assert len(outcomes) == 1 and outcomes[0]["request_id"] == captured["request_id"]
        assert outcomes[0]["status"] == "interrupted" and outcomes[0]["code"] == "service_shutdown"
    finally:
        for run in runs:
            run.release.set()
        await asyncio.wait_for(firing, 2)
        mgr.remove_broadcast("owned-schedule")
