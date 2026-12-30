"""Schedules must retain the owning agent's authority at admission and fire."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.database import Database
from server.deps import get_session_manager, set_user_manager
from server.knowledge import encode, for_account
from server.main import app
from server.routers import agents, schedules
from server.scheduler import ScheduleRunner
from server.session_manager import SessionManager
from server.users import UserManager
from tests.accounts import create_account
from tests.fake_run import capture_model_runs
from tests.schedule_support import dispatch_schedule


@pytest.fixture
async def domain(monkeypatch):
    db = Database(":memory:")
    await db.initialize()
    users = UserManager(db)
    owner = await users.create_user(username="schedule-owner", password="test-password")
    set_user_manager(users)
    manager = SessionManager()
    await manager.initialize(db)
    runner = ScheduleRunner(manager, db)
    manager.set_schedule_runner(runner)
    agent_manager = AgentManager(db)
    agent = await agent_manager.create_agent(name="Scheduled Codex", backend="codex", user_id=owner["id"])
    other = await agent_manager.create_agent(name="Other agent", user_id=owner["id"])
    monkeypatch.setattr(schedules, "_db", db)
    monkeypatch.setattr(schedules, "_runner", runner)
    monkeypatch.setattr(agents, "_manager", agent_manager)
    app.dependency_overrides[get_session_manager] = lambda: manager
    try:
        yield db, manager, runner, agent, other
    finally:
        app.dependency_overrides.pop(get_session_manager, None)
        await runner.shutdown()
        await db.close()


async def save(db, agent, **fields):
    context = for_account(session_id=fields.get("origin_session_id") or "schedule-entry", request_id="schedule-request",
                          user_id=agent["user_id"], prompt="current prompt", selected=fields.get("wiki_mode"))
    await db.save_schedule(
        schedule_id="schedule", agent_id=agent["id"], name="check",
        prompt="current prompt", interval_seconds=3600,
        created_at="2026-10-17T00:00:00+00:00", knowledge_context=encode(context), **fields,
    )


async def test_internal_session_creation_inherits_agent_backend(domain):
    _db, manager, _runner, agent, _other = domain
    inherited = await manager.create_session(agent["id"], origin="schedule")
    explicit = await manager.create_session(agent["id"], backend="claude-code")
    assert inherited.backend == "codex"
    assert explicit.backend == "claude-code"


@pytest.mark.parametrize("scope", ["account", "session"])
async def test_pause_returns_the_fire_snapshot_at_definition_commit(domain, monkeypatch, scope):
    db, manager, runner, agent, _other = domain
    origin = await manager.create_session(agent["id"])
    await save(db, agent, origin_session_id=origin.id)
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    update_entered, write_definition = asyncio.Event(), asyncio.Event()
    update = runner.update

    async def pause_before_write(existing, updates, **kwargs):
        assert existing["active_fire_id"] is not None
        assert existing["last_completed_fire_id"] is None
        update_entered.set()
        await write_definition.wait()
        return await update(existing, updates, **kwargs)

    monkeypatch.setattr(runner, "update", pause_before_write)
    token = await UserManager(db).issue_token(agent["user_id"])
    path = "/api/schedules" if scope == "account" else f"/api/sessions/{origin.id}/schedules"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"}) as client:
        firing = asyncio.create_task(dispatch_schedule(runner, "schedule"))
        patch = None
        try:
            async with asyncio.timeout(3):
                while not runs:
                    await asyncio.sleep(0.01)
            patch = asyncio.create_task(client.patch(f"{path}/schedule", json={"enabled": False}))
            await asyncio.wait_for(update_entered.wait(), 3)
            runs[0].release.set()
            await asyncio.wait_for(firing, 3)
            write_definition.set()
            response = await asyncio.wait_for(patch, 3)
            assert response.status_code == 200, response.text
            row, = (await client.get(path)).json()
            assert not row["enabled"] and row["active_fire_id"] is None
            assert row["last_completed_fire_id"] and row["last_run_session_id"] == origin.id
            assert response.json() == row
        finally:
            write_definition.set()
            for run in runs:
                run.release.set()
            await asyncio.gather(*(task for task in (firing, patch) if task is not None), return_exceptions=True)


async def test_rebinding_a_manager_does_not_call_a_retired_database_scheduler():
    old, current = Database(":memory:"), Database(":memory:")
    await old.initialize()
    await current.initialize()
    manager = SessionManager()
    await manager.initialize(old)
    runner = ScheduleRunner(manager, old)
    await runner.shutdown()
    await old.close()
    try:
        await manager.initialize(current)
        agent = await AgentManager(current).create_agent(name="Current database agent")
        await asyncio.wait_for(manager.archive_agent(agent["id"]), 2)
        assert (await current.get_agent(agent["id"]))["archived"] is True
    finally:
        await current.close()


@pytest.mark.parametrize("state", ["deleted", "disabled", "archived"])
async def test_stale_timer_cannot_launch_work(domain, monkeypatch, state):
    db, manager, runner, agent, _other = domain
    await save(db, agent, enabled=state != "disabled")
    if state == "deleted":
        await db.delete_schedule("schedule")
    if state == "archived":
        await db.archive_agent(agent["id"])
    admit = AsyncMock(side_effect=ValueError("unexpected launch"))
    monkeypatch.setattr(manager, "start_schedule_fire", admit)
    await dispatch_schedule(runner, "schedule")
    admit.assert_not_called()


async def test_fire_reloads_target_and_trusted_prompt(domain, monkeypatch):
    db, manager, runner, agent, other = domain
    origin = await manager.create_session(agent["id"])
    await manager.create_session(other["id"])
    await save(db, agent, origin_session_id=origin.id, wiki_mode="read")
    receipt = AsyncMock()
    receipt.accepted = True
    start = AsyncMock(return_value=receipt)
    monkeypatch.setattr(manager, "start_message", start)
    await dispatch_schedule(runner, "schedule")
    args, kwargs = start.call_args
    assert args[0] == origin.id
    assert args[1].endswith("current prompt")
    assert kwargs["knowledge_context"].trusted_request == "current prompt"
    assert kwargs["knowledge_context"].mode == "read"


async def test_legacy_mismatched_target_is_quarantined(domain, monkeypatch):
    db, manager, runner, agent, other = domain
    wrong = await manager.create_session(other["id"])
    await save(db, agent, origin_session_id=wrong.id)
    start = AsyncMock()
    monkeypatch.setattr(manager, "start_message", start)
    await dispatch_schedule(runner, "schedule")
    start.assert_not_called()
    row = (await db.load_schedules())[0]
    assert row["enabled"] is False
    assert row["invalid_reason"] == "origin_agent_mismatch"
    assert row["origin_session_id"] == wrong.id
    assert row["prompt"] == "current prompt"


@pytest.mark.parametrize("entry", ["standalone", "agent", "from_text"])
async def test_http_rejects_other_agents_origin_before_parsing(domain, monkeypatch, entry):
    import server.schedule_ai as parser

    db, manager, _runner, agent, other = domain
    wrong = await manager.create_session(other["id"])
    parse = AsyncMock(side_effect=AssertionError("must authorize before model parse"))
    monkeypatch.setattr(parser, "parse_schedule_text", parse)
    url = "/api/schedules" if entry == "standalone" else f"/api/agents/{agent['id']}/schedules"
    body = {"agent_id": agent["id"], "session_id": wrong.id,
            "name": "check", "prompt": "check", "interval_seconds": 3600}
    if entry == "from_text":
        url += "/from_text"
        body = {"session_id": wrong.id, "text": "every morning check"}
    token = await UserManager(db).issue_token(agent["user_id"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 409
    parse.assert_not_called()
    assert await db.load_schedules() == []


@pytest.mark.parametrize("entry", ["standalone", "agent", "from_text"])
async def test_http_does_not_disclose_or_execute_another_owners_origin(domain, monkeypatch, entry):
    import server.schedule_ai as parser

    db, manager, _runner, _legacy_agent, _other = domain
    users = UserManager(db)
    set_user_manager(users)
    caller = await users.create_user(username="caller", password="test-password")
    foreign_owner = await users.create_user(username="foreign", password="test-password")
    caller_token = await users.issue_token(caller["id"])
    foreign_token = await users.issue_token(foreign_owner["id"])
    agent_manager = AgentManager(db)
    agent = await agent_manager.create_agent(name="Caller", backend="codex", user_id=caller["id"])
    foreign_agent = await agent_manager.create_agent(name="Foreign", user_id=foreign_owner["id"])
    foreign = await manager.create_session(foreign_agent["id"])
    assert foreign.user_id == foreign_owner["id"]
    parse = AsyncMock(side_effect=AssertionError("unauthorized origin reached parser"))
    monkeypatch.setattr(parser, "parse_schedule_text", parse)
    url = "/api/schedules" if entry == "standalone" else f"/api/agents/{agent['id']}/schedules"
    body = {"agent_id": agent["id"], "session_id": foreign.id,
            "name": "check", "prompt": "check", "interval_seconds": 3600}
    if entry == "from_text":
        url += "/from_text"
        body = {"session_id": foreign.id, "text": "every morning check"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for owner, token, owned_agent in (
            (caller, caller_token, agent),
            (foreign_owner, foreign_token, foreign_agent),
        ):
            headers = {"Authorization": f"Bearer {token}"}
            identity = await client.get("/api/auth/identity", headers=headers)
            assert identity.status_code == 200, identity.text
            assert identity.json()["user_id"] == owner["id"]
            own_agent = await client.get(f"/api/agents/{owned_agent['id']}", headers=headers)
            assert own_agent.status_code == 200, own_agent.text
            assert own_agent.json()["id"] == owned_agent["id"]
        response = await client.post(url, json=body, headers={"Authorization": f"Bearer {caller_token}"})
    assert response.status_code == 404
    parse.assert_not_called()
    assert await db.load_schedules() == []


async def test_antigravity_schedule_offers_explicit_form_before_spawning(domain, monkeypatch):
    db, _, _, _, _ = domain
    owner, token = await create_account(db, username="agy-scheduler")
    agent = await AgentManager(db).create_agent(name="Scheduled Antigravity", backend="antigravity-cli",
                                                user_id=owner["id"])
    base = f"/api/agents/{agent['id']}/schedules"
    spawn = AsyncMock(side_effect=AssertionError("The restricted parser must not start a subprocess"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"}) as client:
        denied = await client.post(f"{base}/from_text", json={"text": "Check the build every weekday morning"})
        assert denied.status_code == 422, denied.text
        assert denied.json()["detail"] == (
            "Natural-language scheduling is unavailable because this engine has no verified launch isolation. "
            'Use the explicit form, e.g. "/schedule 30m check the build".'
        )
        assert await db.load_schedules() == []

        explicit = await client.post(f"{base}/from_text", json={"text": "30m check the build"})
        assert explicit.status_code == 201, explicit.text
        assert explicit.json()["interval_seconds"] == 1800
        assert explicit.json()["prompt"] == "check the build"
        stored = await client.get(base)
        assert stored.status_code == 200, stored.text
        saved, = stored.json()
        assert saved["id"] == explicit.json()["id"]
        assert saved["agent_id"] == agent["id"]
        assert saved["interval_seconds"] == 1800
        assert saved["prompt"] == "check the build"

    spawn.assert_not_called()


async def test_archive_closes_creation_restore_and_existing_session_sends(domain, monkeypatch):
    db, manager, runner, agent, _other = domain
    origin = await manager.create_session(agent["id"])
    archived = await manager.create_session(agent["id"])
    await manager.archive_session(archived.id, replace=False)
    await save(db, agent)
    await runner.reconcile((await db.load_schedules())[0]["id"])
    entered, release = asyncio.Event(), asyncio.Event()
    evict = manager.evict_agent_sessions

    async def delayed_evict(agent_id):
        entered.set()
        await release.wait()
        return await evict(agent_id)

    monkeypatch.setattr(manager, "evict_agent_sessions", delayed_evict)
    closing = asyncio.create_task(manager.archive_agent(agent["id"]))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert runner._scheduler.get_job("schedule") is None
        with pytest.raises(ValueError, match="closed"):
            await manager.create_session(agent["id"])
        with pytest.raises(ValueError, match="closed"):
            await manager.import_session("import", agent_id=agent["id"])
        with pytest.raises(ValueError, match="closed"):
            await manager.unarchive_session(archived.id)
        with pytest.raises(ValueError, match="closed"):
            await manager.start_message(origin.id, "too late", steerable=True)
        with pytest.raises(ValueError, match="not confirmed"):
            await manager.unarchive_agent(agent["id"], agent["user_id"])
        admit = AsyncMock(side_effect=AssertionError("closed agent must not run"))
        monkeypatch.setattr(manager, "start_schedule_fire", admit)
        await dispatch_schedule(runner, "schedule")
        admit.assert_not_called()
        assert (await db.load_schedules())[0]["enabled"] is True
    finally:
        release.set()
        await closing
    assert (await db.get_agent(agent["id"]))["archived"] is True
    await manager.unarchive_agent(agent["id"], agent["user_id"])
    assert runner._scheduler.get_job("schedule") is not None


async def test_archive_joins_admitted_creation_without_holding_the_gate(domain, monkeypatch):
    db, manager, _runner, agent, _other = domain
    entered, release = asyncio.Event(), asyncio.Event()
    save_session = db.save_session

    async def delayed_save(**fields):
        entered.set()
        await release.wait()
        await save_session(**fields)

    monkeypatch.setattr(db, "save_session", delayed_save)
    creating = asyncio.create_task(manager.create_session(agent["id"]))
    await asyncio.wait_for(entered.wait(), 2)
    closing = asyncio.create_task(manager.archive_agent(agent["id"]))
    try:
        async def wait_until_closed():
            while agent["id"] not in manager._closed_agents:
                await asyncio.sleep(0.001)

        await asyncio.wait_for(wait_until_closed(), 2)
        assert agent["id"] in manager._closed_agents
        assert not closing.done()
        assert not manager._agent_lifecycle_lock.locked()
        with pytest.raises(ValueError, match="closed"):
            await manager.create_session(agent["id"])
    finally:
        release.set()
        created = await creating
        await closing
    assert manager.get_session(created.id) is None
    assert (await db.get_session_binding(created.id))["archived"] is True


async def test_archive_joins_admitted_session_restoration(domain, monkeypatch):
    db, manager, _runner, agent, _other = domain
    original = await manager.create_session(agent["id"])
    await manager.archive_session(original.id, replace=False)
    entered, release = asyncio.Event(), asyncio.Event()
    update = db.update_session_field

    async def held_restore(session_id, **fields):
        if session_id == original.id and fields.get("archived") is False:
            entered.set()
            await release.wait()
        await update(session_id, **fields)

    monkeypatch.setattr(db, "update_session_field", held_restore)
    restoring = asyncio.create_task(manager.unarchive_session(original.id))
    await asyncio.wait_for(entered.wait(), 2)
    closing = asyncio.create_task(manager.archive_agent(agent["id"]))
    try:
        async with asyncio.timeout(2):
            while agent["id"] not in manager._closed_agents:
                await asyncio.sleep(0.001)
        assert not closing.done()
        assert not manager._agent_lifecycle_lock.locked()
    finally:
        release.set()
        await restoring
        await closing
    assert manager.get_session(original.id) is None
    assert (await db.get_session_binding(original.id))["archived"] is True


async def test_archived_agent_stays_closed_after_restart_and_retains_disabled_preference(domain):
    db, manager, runner, agent, _other = domain
    session = await manager.create_session(agent["id"])
    await save(db, agent, enabled=False)
    await manager.archive_agent(agent["id"])
    await manager.initialize(db)
    await runner.initialize()
    assert runner._scheduler.get_job("schedule") is None
    with pytest.raises(ValueError, match="archived"):
        await manager.unarchive_session(session.id)
    await manager.unarchive_agent(agent["id"], agent["user_id"])
    assert (await db.load_schedules())[0]["enabled"] is False
    assert runner._scheduler.get_job("schedule") is None


async def test_unconfirmed_archive_cannot_be_reopened(domain, monkeypatch):
    _db, manager, _runner, agent, _other = domain
    evict = manager.evict_agent_sessions
    monkeypatch.setattr(manager, "evict_agent_sessions", AsyncMock(side_effect=ValueError("recording unconfirmed")))
    with pytest.raises(ValueError, match="unconfirmed"):
        await manager.archive_agent(agent["id"])
    with pytest.raises(ValueError, match="not confirmed"):
        await manager.unarchive_agent(agent["id"], agent["user_id"])
    monkeypatch.setattr(manager, "evict_agent_sessions", evict)
    await manager.archive_agent(agent["id"])
    await manager.unarchive_agent(agent["id"], agent["user_id"])


async def test_startup_quarantines_orphans_and_bad_relationships_without_hiding_them(domain):
    db, manager, runner, agent, other = domain
    wrong = await manager.create_session(other["id"])
    await save(db, agent, origin_session_id=wrong.id)
    await db.conn.execute(
        "INSERT INTO schedules(id, name, prompt, enabled, created_at, interval_seconds) "
        "VALUES('orphan', 'orphan', 'preserve me', 1, '2026-10-17', 3600)"
    )
    await db.conn.commit()
    await runner.initialize()
    token = await UserManager(db).issue_token(agent["user_id"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"}) as client:
        response = await client.get("/api/schedules")
        assert response.status_code == 200
        rows = {row["id"]: row for row in response.json()}
        assert "orphan" not in rows  # No account owns an unbound schedule.
        orphan = next(row for row in await db.load_schedules() if row["id"] == "orphan")
        assert orphan["invalid_reason"] == "agent_not_found" and orphan["enabled"] is False
        assert runner._scheduler.get_job("orphan") is None
        assert rows["schedule"]["invalid_reason"] == "origin_agent_mismatch"
        for row in rows.values():
            assert row["enabled"] is False
            assert row["interval_seconds"] == 3600
            assert runner._scheduler.get_job(row["id"]) is None
        for edit in ({"name": "Needs a new destination"}, {"enabled": False}):
            changed = await client.patch("/api/schedules/schedule", json=edit)
            assert changed.status_code == 200, changed.text
            saved = changed.json()
            assert saved["name"] == "Needs a new destination"
            assert saved["enabled"] is False and saved["invalid_reason"] == "origin_agent_mismatch"
            assert saved["origin_session_id"] == wrong.id
            assert runner._scheduler.get_job("schedule") is None
        refused = await client.patch("/api/schedules/schedule", json={"enabled": True})
        assert refused.status_code == 409
        current = await db.get_schedule_definition("schedule")
        assert current["enabled"] is False and current["invalid_reason"] == "origin_agent_mismatch"
        assert runner._scheduler.get_job("schedule") is None


async def test_delete_schedule_with_caller_and_no_expected_authorizes_target(domain):
    from server.db.schedules import (
        ScheduleCaller,
        ScheduleChangedError,
        ScheduleNotFound,
    )

    db, _, runner, agent, other = domain
    await save(db, agent)
    await runner.initialize(paused=True)
    original = await db.get_schedule_definition("schedule")
    next_run = runner.next_run_at("schedule")
    assert next_run
    foreign, _ = await create_account(db, username="foreign-planner")
    for user_id, agent_id in [(foreign["id"], None), (agent["user_id"], other["id"])]:
        caller = ScheduleCaller(db, user_id, agent_id, None, None)
        with pytest.raises(ScheduleChangedError):
            await runner.delete("schedule", caller=caller)
        assert await db.get_schedule_definition("schedule") == original
        assert runner.next_run_at("schedule") == next_run

    owner = ScheduleCaller(db, agent["user_id"], None, None, None)
    await runner.delete("schedule", caller=owner)
    assert await db.get_schedule_definition("schedule") is None
    assert runner.next_run_at("schedule") is None
    with pytest.raises(ScheduleNotFound):
        await db.delete_schedule("schedule", caller=owner)


@pytest.mark.parametrize("first", ["edit", "replace_agent", "delete"])
async def test_delete_without_snapshot_uses_the_owner_at_write_and_stale_edits_cannot_restore(domain, first):
    from server.db.schedules import ScheduleCaller, ScheduleChangedError

    db, _, runner, agent, other = domain
    await save(db, agent)
    await runner.initialize(paused=True)
    next_run = runner.next_run_at("schedule")
    assert next_run
    caller = ScheduleCaller(db, agent["user_id"], agent["id"], None, None)
    original = await db.get_schedule_definition("schedule")

    async with db.transaction(write=True) as tx:
        if first == "replace_agent":
            await tx.execute("UPDATE schedules SET agent_id=? WHERE id='schedule'", (other["id"],))
        elif first == "edit":
            await tx.execute("UPDATE schedules SET name='edited' WHERE id='schedule'")
        deletion = asyncio.create_task(runner.delete("schedule", caller=caller))
        async with asyncio.timeout(3):
            while not runner.drain_blockers():
                await asyncio.sleep(0)
        if first == "delete":
            edit = asyncio.create_task(runner.update(original, {"name": "late"}, caller=caller))
            await asyncio.sleep(0)
    if first == "replace_agent":
        with pytest.raises(ScheduleChangedError):
            await deletion
        assert (await db.get_schedule_definition("schedule"))["agent_id"] == other["id"]
        assert runner.next_run_at("schedule") == next_run
    else:
        await deletion
        if first == "delete":
            with pytest.raises(ScheduleChangedError):
                await edit
        assert await db.get_schedule_definition("schedule") is None
        assert runner.next_run_at("schedule") is None
