"""Tests for the agent-scoped ScheduleRunner (agent-refactor.md §5.3/§5.6)."""

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers import base as apscheduler_base
from apscheduler.triggers import cron as apscheduler_cron

from server import scheduler
from server.database import Database
from server.knowledge import encode, for_account
from server.scheduler import ScheduleRunner
from server.session_manager import SessionManager
from tests.accounts import create_account
from tests.fake_run import capture_model_runs
from tests.schedule_support import dispatch_schedule, schedule_job
from tests.schedule_support import save_schedule as save_schedule
from tests.session_runtime import wait_dispatch_idle
from tests.submission import accepted_receipt


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    db = Database(":memory:")
    await db.initialize()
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
            await db.update_schedule("shutdown-schedule", last_run_at="cleanup-confirmed")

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
        assert (await db.load_schedules())[0]["last_run_at"] == "cleanup-confirmed"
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
    assert runs[0].prompt.endswith(original[0]["content"])
    rows = await db.load_sessions(include_archived=True)
    fired = next(r for r in rows if r["id"] == fired_sid)
    assert fired["agent_id"] == agent["id"]
    assert fired["origin"] == "schedule"

    # ...and auto-archived on idle: gone from the live map, archived in DB.
    assert mgr.get_session(fired_sid) is None
    assert fired["archived"] is True

    # last_run_at recorded.
    scheds = await db.load_schedules()
    assert scheds[0]["last_run_at"] is not None


@pytest.mark.asyncio
async def test_fire_creates_a_fresh_session_for_each_durable_schedule_run(setup, monkeypatch):
    """Each authorized fire creates its own session, without session reuse."""
    mgr, db, runner = setup
    agent = await db.get_system_agent()

    created_sessions: list[str] = []
    orig_create = mgr.create_session

    async def tracking_create(agent_id, *args, **kwargs):
        sess = await orig_create(agent_id, *args, **kwargs)
        created_sessions.append(sess.id)
        return sess

    runs = capture_model_runs(mgr, monkeypatch)
    monkeypatch.setattr(mgr, "create_session", tracking_create)

    await save_schedule(db,
        schedule_id="schX", agent_id=agent["id"], name="repeat", prompt="first",
        interval_seconds=3600, created_at="2026-10-17T00:00:00+00:00",
    )
    await dispatch_schedule(runner, "schX")
    await db.update_schedule("schX", prompt="second")
    await dispatch_schedule(runner, "schX")

    # Two fires → two distinct fresh sessions.
    assert len(created_sessions) == 2
    assert created_sessions[0] != created_sessions[1]
    assert [run.session_id for run in runs] == created_sessions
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

    started: dict = {}

    async def fake_start(session_id, prompt, *, source, knowledge_context):
        assert source == "schedule"
        started["session_id"] = session_id
        started["prompt"] = prompt
        return accepted_receipt()

    created: list[str] = []
    orig_create = mgr.create_session

    async def tracking_create(agent_id, *args, **kwargs):
        sess = await orig_create(agent_id, *args, **kwargs)
        created.append(sess.id)
        return sess

    monkeypatch.setattr(mgr, "start_message", fake_start)
    monkeypatch.setattr(mgr, "create_session", tracking_create)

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
    assert started["session_id"] == origin.id
    # …carrying the marker every machine-injected turn in Octopus carries, so
    # the agent can tell its 07:00 run from something the user typed.
    assert started["prompt"].startswith("[scheduled:daily — Every 1m]")
    assert started["prompt"].endswith("summarize")
    # The session the fire ran in is recorded, so "last run" can open it.
    assert (await db.load_schedules())[0]["last_run_session_id"] == origin.id
    assert created == []  # no throwaway session materialized
    # Origin session is left intact (it's a user session, never archived).
    assert mgr.get_session(origin.id) is not None
    # last_run_at recorded.
    assert (await db.load_schedules())[0]["last_run_at"] is not None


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
    return Clock


@pytest.mark.parametrize("live", [False, True])
async def test_periodic_last_run_time_is_the_callback_entry_before_database_read(setup, schedule_clock, monkeypatch, live):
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
        assert current["last_run_at"] == "2035-01-01T01:00:00+00:00"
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


@pytest.mark.parametrize("invalid", ["knowledge", "run_at", "interval"])
@pytest.mark.parametrize("change", ["none", "edit", "delete"])
async def test_initial_invalid_definition_does_not_disable_its_replacement(setup, monkeypatch, invalid, change):
    _manager, db, runner = setup
    agent = await db.get_system_agent()
    await save_schedule(db, schedule_id="invalid", agent_id=agent["id"], name="Original", prompt="check",
                        interval_seconds=3600, created_at="2026-01-01T00:00:00Z")
    valid = await db.get_schedule_definition("invalid")
    column, value = {"knowledge": ("knowledge_context", None), "run_at": ("run_at", "bad-time"),
                     "interval": ("interval_seconds", 2**40)}[invalid]
    async with db.transaction(write=True) as tx:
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
                "knowledge_context": valid["knowledge_context"], "run_at": None, "interval_seconds": 3600, "prompt": "Current task",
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
            if invalid == "interval":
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
    read = db.unsettled_submission_ids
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

    monkeypatch.setattr(db, "unsettled_submission_ids", read_after_contention)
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


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
async def test_rewind_keeps_the_relationship_pending_between_fork_reservation_and_archive(setup, monkeypatch, backend):
    manager, db, runner = setup
    agent = await db.get_system_agent()
    old = await manager.create_session(agent["id"], backend=backend)
    await db.append_message(session_id=old.id, seq=0, role="user", type="text", content="Rewind here")
    run_at = "2020-01-01T01:00:00Z"
    await save_schedule(db, schedule_id="rewind-rebind", agent_id=agent["id"], name="Rewind reminder",
                        prompt="Run once", created_at="2019-01-01T00:00:00Z", run_at=run_at,
                        origin_session_id=old.id)
    await runner.initialize(paused=True)
    runs = capture_model_runs(manager, monkeypatch)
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
        assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
        assert [run.session_id for run in runs] == [successor.id]
        assert manager.get_session(old.id) is None and schedule_job(runner, "rewind-rebind") is None
    finally:
        release_archive.set()
        await asyncio.gather(rewind, *([firing] if firing else []), return_exceptions=True)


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
        first_sid = (await db.load_schedules())[0]["last_run_session_id"]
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
    await db.update_schedule("gone1", last_run_session_id="deleted-long-ago")

    await dispatch_schedule(runner, "gone1")
    assert len(runs) == 1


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
    try:
        async with asyncio.timeout(2):
            while not runs:
                await asyncio.sleep(0)
        await dispatch_schedule(runner, "chat1")
        first = mgr.dispatch_snapshot(origin.id)["items"]
        assert len(first) == 1 and first[0]["source"] == "schedule"
        assert first[0]["summary"].endswith("summarize")
        await dispatch_schedule(runner, "chat1")
        assert mgr.dispatch_snapshot(origin.id)["items"] == first, "a second fire queued behind the first"
        assert len(runs) == 1

        assert await asyncio.wait_for(mgr.cancel_request(origin.id, first[0]["request_id"]), 1)
        await dispatch_schedule(runner, "chat1")
        second = mgr.dispatch_snapshot(origin.id)["items"]
        assert len(second) == 1 and second[0]["source"] == "schedule"
        assert second[0]["request_id"] != first[0]["request_id"]
        assert await asyncio.wait_for(mgr.cancel_request(origin.id, second[0]["request_id"]), 1)
    finally:
        await mgr.interrupt(origin.id)
        await asyncio.wait_for(human.wait(), 2)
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
