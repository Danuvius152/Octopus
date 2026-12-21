"""Both schedule PATCH adapters obey one immutable knowledge definition."""

import asyncio
import sys
import uuid
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from server import schedule_ai
from server.agent_manager import AgentManager
from server.deps import get_session_manager
from server.harness import OneshotAdapter, get_harness
from server.knowledge import decode_context
from server.routers import agents, schedules
from server.scheduler import ScheduleRunner
from server.users import UserManager
from tests import test_schedule_tool as schedule_api
from tests.accounts import create_account
from tests.schedule_support import dispatch_schedule
from tests.sqlite_support import gate_sql
from tests.test_delegation_work import work_runtime as work_runtime

client = schedule_api.client


@pytest.mark.parametrize("scoped", [False, True])
async def test_schedule_prompt_edit_preserves_read_and_null_cannot_clear_it(client, scoped):
    sid = await schedule_api._session(client)
    response = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "/wiki Explain X", "interval_seconds": 600, "wiki_mode": "read"},
        headers=client.headers,
    )
    assert response.status_code == 201
    schedule_id = response.json()["id"]
    url = f"/api/sessions/{sid}/schedules/{schedule_id}" if scoped else f"/api/schedules/{schedule_id}"

    changed = await client.patch(url, json={"prompt": "/wiki maintain Library/Y.md"}, headers=client.headers)
    assert changed.status_code == 200, changed.text
    assert changed.json()["wiki_mode"] == "read"
    rejected = await client.patch(url, json={"wiki_mode": None}, headers=client.headers)
    assert rejected.status_code == 422
    stored = (await client.get("/api/schedules", headers=client.headers)).json()[0]
    assert stored["wiki_mode"] == "read"


async def test_human_can_explicitly_reauthorize_definition_without_editing_prompt(client):
    sid = await schedule_api._session(client)
    created = await client.post(f"/api/sessions/{sid}/schedules", headers=client.headers,
                                json={"prompt": "Explain X", "interval_seconds": 600, "wiki_mode": "read"})
    changed = await client.patch(f"/api/schedules/{created.json()['id']}", headers=client.headers,
                                json={"wiki_mode": "auto"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["wiki_mode"] == "auto"


@pytest.fixture
async def plan_runtime(work_runtime, monkeypatch):
    manager, _, caller, starts = work_runtime
    runner = ScheduleRunner(manager, manager.db)
    monkeypatch.setattr(schedules, "_db", manager.db)
    monkeypatch.setattr(schedules, "_runner", runner)
    app = FastAPI()
    app.include_router(agents.router)
    app.include_router(schedules.router)
    app.include_router(schedules.session_router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    agent = await AgentManager(manager.db).create_agent(name="Planner", backend="codex", user_id=caller.user_id)
    parent = await manager.create_session(agent["id"], backend="codex")
    try:
        token = await UserManager(manager.db).issue_token(parent.user_id)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                    headers={"Authorization": "Bearer " + token}) as api:
            yield manager, runner, parent, starts, api
    finally:
        await runner.shutdown()


async def live_caller(manager, parent, starts, *, work_id=None, prompt="/wiki controlled source question", mode=None):
    from server.mcp_identity import scope_is_live, verify

    receipt = await manager.start_message(parent.id, prompt, work_id=work_id, wiki_mode=mode)
    context = await asyncio.wait_for(starts.get(), 5)
    bearer = next(entry.credential for entry in context.mcp_servers if entry.key == "bg")
    scope = verify(bearer)
    async with asyncio.timeout(5):
        while not scope_is_live(scope):
            await asyncio.sleep(.01)
    return receipt, {"Authorization": f"Bearer {bearer}"}


async def test_mcp_creation_inherits_read_even_when_the_scheduled_body_requests_maintenance(plan_runtime, tmp_path):
    manager, runner, parent, starts, api = plan_runtime
    receipt, headers = await live_caller(manager, parent, starts, mode="read")
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=headers, json={
        "prompt": "/wiki maintain Library/Y.md", "interval_seconds": 3600, "in_session": False,
    })
    assert created.status_code == 201, created.text
    assert created.json()["wiki_mode"] == "read"
    row = (await manager.db.load_schedules())[0]
    assert decode_context(row["knowledge_context"]).trusted_request == "/wiki controlled source question"
    (tmp_path / "release").touch()
    assert (await receipt.wait()).outcome.status == "success"
    await dispatch_schedule(runner, row["id"])
    fired = (await manager.db.load_schedules())[0]
    messages = await manager.db.load_messages(fired["last_run_session_id"])
    knowledge = next(m["tool_input"]["request_context"]["knowledge"]["value"] for m in messages if m["role"] == "user")
    assert knowledge["mode"] == "read" and knowledge["maintenance"]["may_submit"] is False
    assert knowledge["sources"] == ["wiki", "web"]


@pytest.mark.parametrize("scoped", [False, True])
async def test_mcp_edit_intersects_saved_and_callers_limits_in_both_patch_adapters(plan_runtime, scoped):
    manager, _runner, parent, starts, api = plan_runtime
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=api.headers,
                             json={"prompt": "Human task", "interval_seconds": 3600})
    schedule_id = created.json()["id"]
    _, headers = await live_caller(manager, parent, starts, mode="read")
    url = f"/api/sessions/{parent.id}/schedules/{schedule_id}" if scoped else f"/api/schedules/{schedule_id}"
    edited = await api.patch(url, headers=headers, json={"prompt": "/wiki maintain Library/Y.md", "wiki_mode": "auto"})
    assert edited.status_code == 200, edited.text
    saved = decode_context((await manager.db.load_schedules())[0]["knowledge_context"])
    assert saved.mode == "read" and saved.maintenance.may_submit is False
    assert saved.trusted_request == "Human task"


async def test_legacy_missing_contract_stays_visible_without_starting_a_turn(plan_runtime):
    manager, runner, parent, starts, _api = plan_runtime
    await manager.db.save_schedule(schedule_id="legacy", agent_id=parent.agent_id, name="old", prompt="/wiki maintain X",
                                   interval_seconds=3600, created_at="2026-10-19")
    await dispatch_schedule(runner, "legacy")
    row = (await manager.db.load_schedules())[0]
    assert row["prompt"] == "/wiki maintain X" and not row["enabled"]
    assert row["invalid_reason"] == "knowledge_contract_missing"
    assert starts.empty() and await manager.db.load_messages(parent.id) == []


async def test_human_reauthorization_clears_missing_contract_without_enabling_the_plan(plan_runtime):
    manager, runner, parent, _starts, api = plan_runtime
    await manager.db.save_schedule(schedule_id="legacy", agent_id=parent.agent_id, name="old", prompt="Explain X",
                                   interval_seconds=3600, created_at="2026-10-19")
    await dispatch_schedule(runner, "legacy")
    response = await api.patch("/api/schedules/legacy", headers=api.headers, json={"wiki_mode": "read"})
    assert response.status_code == 200, response.text
    assert response.json()["invalid_reason"] is None
    assert response.json()["enabled"] is False


async def test_definition_edit_does_not_change_a_fire_already_captured_by_its_owner(plan_runtime, tmp_path):
    manager, runner, parent, starts, api = plan_runtime
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=api.headers, json={
        "prompt": "/wiki controlled first definition", "interval_seconds": 3600, "in_session": False, "wiki_mode": "read",
    })
    schedule_id = created.json()["id"]
    first = asyncio.create_task(dispatch_schedule(runner, schedule_id))
    try:
        await asyncio.wait_for(starts.get(), 5)
        changed = await api.patch(f"/api/schedules/{schedule_id}", headers=api.headers,
                                 json={"prompt": "Second definition", "wiki_mode": "auto"})
        assert changed.status_code == 200, changed.text
        first_sid = (await manager.db.load_schedules())[0]["active_session_id"]
        (tmp_path / "release").touch()
        await first
        await dispatch_schedule(runner, schedule_id)
        second_sid = (await manager.db.load_schedules())[0]["last_run_session_id"]
        assert first_sid != second_sid
        contexts = []
        for sid in (first_sid, second_sid):
            contexts.append(next(m["tool_input"]["request_context"]["knowledge"]["value"]
                                 for m in await manager.db.load_messages(sid) if m["role"] == "user"))
        assert contexts[0]["mode"] == "read" and contexts[0]["trusted_request"] == "/wiki controlled first definition"
        assert contexts[1]["mode"] == "auto" and contexts[1]["trusted_request"] == "Second definition"
    finally:
        (tmp_path / "release").touch()
        await first


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("narrowing", [{"wiki_mode": "read"}, {"wiki_mode": "maintain", "prompt": "/wiki maintain Library/X.md"}])
async def test_concurrent_name_edit_cannot_restore_the_previous_maintenance_contract(plan_runtime, monkeypatch, scoped, narrowing):
    manager, _runner, parent, _starts, api = plan_runtime
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=api.headers,
                             json={"prompt": "Human task", "interval_seconds": 3600})
    schedule_id = created.json()["id"]
    url = f"/api/sessions/{parent.id}/schedules/{schedule_id}" if scoped else f"/api/schedules/{schedule_id}"
    prepared, release = asyncio.Event(), asyncio.Event()
    validate = schedules.validate_schedule_enabling

    async def pause_name_edit(existing, updates):
        if updates.get("name") == "paused name edit":
            prepared.set()
            await release.wait()
        await validate(existing, updates)

    monkeypatch.setattr(schedules, "validate_schedule_enabling", pause_name_edit)
    pending = asyncio.create_task(api.patch(url, headers=api.headers, json={"name": "paused name edit"}))
    try:
        await asyncio.wait_for(prepared.wait(), 5)
        narrowed = await api.patch(url, headers=api.headers, json=narrowing)
        assert narrowed.status_code == 200
    finally:
        release.set()
    stale = await pending
    assert stale.status_code in {200, 409}, stale.text
    saved = (await manager.db.load_schedules())[0]
    limit = decode_context(saved["knowledge_context"]).maintenance
    assert saved["wiki_mode"] == narrowing["wiki_mode"]
    if narrowing["wiki_mode"] == "read":
        assert limit.may_submit is False
    else:
        assert limit.required_selections == ("/wiki maintain Library/X.md",)


@pytest.mark.parametrize("scoped", [False, True])
async def test_mcp_target_refinement_survives_definition_and_fire(plan_runtime, tmp_path, scoped):
    manager, runner, parent, starts, api = plan_runtime
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=api.headers,
                             json={"prompt": "Human task", "interval_seconds": 3600, "in_session": False})
    schedule_id = created.json()["id"]
    receipt, headers = await live_caller(manager, parent, starts, prompt="controlled ordinary task")
    url = f"/api/sessions/{parent.id}/schedules/{schedule_id}" if scoped else f"/api/schedules/{schedule_id}"
    edited = await api.patch(url, headers=headers, json={"prompt": "/wiki maintain Library/X.md", "wiki_mode": "maintain"})
    assert edited.status_code == 200, edited.text
    (tmp_path / "release").touch()
    await receipt.wait()
    await dispatch_schedule(runner, schedule_id)
    row = (await manager.db.load_schedules())[0]
    context = next(message["tool_input"]["request_context"]["knowledge"]["value"]
                   for message in await manager.db.load_messages(row["last_run_session_id"]) if message["role"] == "user")
    assert context["maintenance"]["required_selections"] == ["/wiki maintain Library/X.md"]


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("changes", [{"wiki_mode": "read"}, {"name": "Further restricted plan"}])
async def test_mcp_edit_without_body_keeps_new_source_limits_in_the_actual_fire(plan_runtime, tmp_path, scoped, changes):
    manager, runner, parent, starts, api = plan_runtime
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=api.headers,
                             json={"prompt": "/wiki Compare X", "interval_seconds": 3600, "in_session": False})
    schedule_id = created.json()["id"]
    request = "controlled: this plan must use local notes only; do not make new web requests."
    receipt, headers = await live_caller(manager, parent, starts, prompt=request)
    url = f"/api/sessions/{parent.id}/schedules/{schedule_id}" if scoped else f"/api/schedules/{schedule_id}"
    changed = await api.patch(url, headers=headers, json=changes)
    assert changed.status_code == 200, changed.text
    (tmp_path / "release").touch()
    await receipt.wait()
    await dispatch_schedule(runner, schedule_id)
    row = (await manager.db.load_schedules())[0]
    context = next(message["tool_input"]["request_context"]["knowledge"]["value"]
                   for message in await manager.db.load_messages(row["last_run_session_id"]) if message["role"] == "user")
    assert request in context["task_requirements"]
    assert context["sources"] == ["wiki", "web"]  # The specific limit is preserved verbatim for interpretation.


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("change", ["rename", "rename_during_patch", "complete_fire", "complete_fire_during_patch"])
async def test_only_definition_changes_conflict_with_an_inflight_edit(plan_runtime, monkeypatch, scoped, change):
    from server.db.schedules import ScheduleFire

    manager, runner, parent, starts, api = plan_runtime
    await runner.initialize(paused=True)
    base = f"/api/sessions/{parent.id}/schedules"
    created = await api.post(base, json={"prompt": "Original task", "interval_seconds": 3600})
    schedule_id = created.json()["id"]
    url = f"{base}/{schedule_id}" if scoped else f"/api/schedules/{schedule_id}"
    _, headers = await live_caller(manager, parent, starts, work_id=uuid.uuid4().hex)
    changes = observe_schedule_changes(manager)
    fire = ScheduleFire.periodic(schedule_id, "2026-01-01T00:00:00+00:00")
    if change.startswith("complete_fire"):
        async with manager.db.transaction() as tx:
            await tx.execute(
                "UPDATE schedules SET active_fire_id=?,active_request_id=?,active_session_id=?,active_fired_at=? WHERE id=?",
                (fire.fire_id, fire.request_id, parent.id, fire.fired_at, schedule_id),
            )
    reading, release = gate_sql(monkeypatch, manager.db, lambda sql: "FROM schedules s" in sql)
    pending = asyncio.create_task(
        api.patch(url, headers=headers, json={"name": "New name"}) if change.endswith("_during_patch")
        else api.delete(url, headers=headers)
    )
    queued = asyncio.Event()

    async def other_writer():
        queued.set()
        if change.startswith("rename"):
            await manager.db.update_schedule(schedule_id, name="Concurrent definition")
        else:
            assert await manager.db.settle_schedule_fire(fire, completed_at="2026-01-01T00:00:01+00:00", outcome="success")

    try:
        await asyncio.wait_for(reading.wait(), 3)
        edit = asyncio.create_task(other_writer())
        await asyncio.wait_for(queued.wait(), 3)
    finally:
        release.set()
    await edit
    response = await pending
    current = await manager.db.get_schedule_definition(schedule_id)
    if change.startswith("rename"):
        assert response.status_code == 409, response.text
        assert current["name"] == "Concurrent definition"
        assert runner.next_run_at(schedule_id) == created.json()["next_run_at"] is not None
        assert changes == []
    elif change == "complete_fire":
        assert response.status_code == 204 and current is None
        assert runner.next_run_at(schedule_id) is None and len(changes) == 1
    else:
        assert response.status_code == 200 and current["name"] == "New name"
        assert current["last_completed_fire_id"] == fire.fire_id
        assert runner.next_run_at(schedule_id) is not None and len(changes) == 1


def observe_schedule_changes(manager):
    changes = []

    async def observe(message):
        if message["type"] == "schedules_changed":
            changes.append(message)

    manager.on_broadcast("schedule changes", observe)
    return changes


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("event", ["close", "disconnect", "hidden_at_shutdown"])
async def test_runner_owns_scoped_deletion_from_first_read(plan_runtime, monkeypatch, scoped, event):
    from server.mcp_identity import close_work

    manager, runner, parent, starts, api = plan_runtime
    await runner.initialize(paused=True)
    base = f"/api/sessions/{parent.id}/schedules"
    if event == "hidden_at_shutdown":
        other, token = await create_account(manager.db, username="private-owner")
        agent = await manager.db.get_system_agent(other["id"])
        session = await manager.create_session(agent["id"], backend="codex")
        created = await api.post(f"/api/sessions/{session.id}/schedules", headers={"Authorization": f"Bearer {token}"},
                                 json={"prompt": "Other task", "interval_seconds": 3600})
    else:
        created = await api.post(base, json={"prompt": "Original task", "interval_seconds": 3600})
    identifier = created.json()["id"]
    url = f"{base}/{identifier}" if scoped else f"/api/schedules/{identifier}"
    work_id = uuid.uuid4().hex
    _, headers = await live_caller(manager, parent, starts, work_id=work_id)
    changes = observe_schedule_changes(manager)
    before = await manager.db.get_schedule_definition(identifier)
    reading, release = gate_sql(monkeypatch, manager.db, lambda sql: "FROM schedules s" in sql)
    deletion = asyncio.create_task(api.delete(url, headers=headers))
    try:
        await asyncio.wait_for(reading.wait(), 3)
        if event == "hidden_at_shutdown":
            runner.begin_shutdown()
        elif event == "disconnect":
            deletion.cancel()
            with pytest.raises(asyncio.CancelledError):
                await deletion
        else:
            # Queue ahead of the DELETE writer while its read still holds the lock.
            lock = manager.db._write_lock
            reader = manager.db._write_owner
            waiting = asyncio.Event()
            acquire = lock.acquire

            async def wait_for_write():
                if asyncio.current_task() is reader:
                    waiting.set()
                return await acquire()

            monkeypatch.setattr(lock, "acquire", wait_for_write)
            asyncio.get_running_loop().call_soon(release.set)
            async with lock:
                await asyncio.wait_for(waiting.wait(), 3)
                close_work(work_id)
        assert changes == [] and runner.next_run_at(identifier) is not None
    finally:
        release.set()
    if event == "disconnect":
        async with asyncio.timeout(3):
            while runner.drain_blockers():
                await asyncio.sleep(0)
        assert await manager.db.get_schedule_definition(identifier) is None
        assert runner.next_run_at(identifier) is None and len(changes) == 1
    else:
        assert (await deletion).status_code == (409 if event == "close" else 404)
        assert await manager.db.get_schedule_definition(identifier) == before
        assert runner.next_run_at(identifier) == created.json()["next_run_at"] is not None
        assert changes == []
        if event == "hidden_at_shutdown":
            await runner.shutdown()


@pytest.mark.parametrize("operation", ["delete", "session-delete", "rename", "pause", "create"])
@pytest.mark.parametrize("phase", ["cleanup", "before_enqueue", "revoke_before_enqueue", "committing"])
async def test_original_work_controls_schedule_until_commit_is_queued(plan_runtime, monkeypatch, operation, phase):
    from server.db.transaction import Transaction
    from server.mcp_identity import close_work, revoke_run, verify, work_is_open

    manager, runner, parent, starts, api = plan_runtime
    await runner.initialize(paused=True)
    base = f"/api/sessions/{parent.id}/schedules"
    created = await api.post(base, json={"prompt": "Original task", "interval_seconds": 3600})
    schedule_id = created.json()["id"]
    before = await manager.db.load_schedules()
    jobs = {job.id: job for job in runner._scheduler.get_jobs()}
    assert schedule_id in jobs
    work_id = uuid.uuid4().hex
    _, headers = await live_caller(manager, parent, starts, work_id=work_id)
    changes = observe_schedule_changes(manager)
    closed = asyncio.Event()
    loop = asyncio.get_running_loop()
    conn = manager.db.conn
    execute, commit = conn.execute, Transaction.commit
    written = False

    def close():
        if phase == "revoke_before_enqueue":
            scope = verify(headers["Authorization"].removeprefix("Bearer "))
            revoke_run(scope.run_lease_id)
        else:
            close_work(work_id)
        closed.set()

    async def observe_write(sql, parameters=()):
        nonlocal written
        cursor = await execute(sql, parameters)
        if sql.startswith(("DELETE FROM schedules", "UPDATE schedules SET", "INSERT INTO schedules")):
            written = True
            if phase == "cleanup":
                finish = cursor.close

                async def close_cursor():
                    close()
                    await finish()

                monkeypatch.setattr(cursor, "close", close_cursor)
        return cursor

    async def committing(tx, before_commit):
        if written and not closed.is_set() and phase in {"before_enqueue", "revoke_before_enqueue"}:
            # Run after the transaction hands off, ahead of the COMMIT task.
            loop.call_soon(close)
        return await commit(tx, before_commit)

    def trace(sql):
        if written and sql == "COMMIT" and phase == "committing":
            loop.call_soon_threadsafe(close)

    monkeypatch.setattr(conn, "execute", observe_write)
    monkeypatch.setattr(Transaction, "commit", committing)
    await conn.set_trace_callback(trace)
    url = f"/api/schedules/{schedule_id}"
    try:
        if operation == "create":
            response = await api.post(base, headers=headers, json={"prompt": "New task", "interval_seconds": 3600})
        elif operation in {"rename", "pause"}:
            fields = {"name": "Modified"} if operation == "rename" else {"enabled": False}
            response = await api.patch(url, headers=headers, json=fields)
        else:
            response = await api.delete(url if operation == "delete" else f"{base}/{schedule_id}", headers=headers)
    finally:
        await conn.set_trace_callback(None)
    assert closed.is_set()
    if phase == "revoke_before_enqueue":
        assert work_is_open(work_id)
    if phase != "committing":
        assert response.status_code == 409, response.text
        assert await manager.db.load_schedules() == before
        assert {job.id for job in runner._scheduler.get_jobs()} == jobs.keys()
        assert runner._scheduler.get_job(schedule_id) is jobs[schedule_id]
        assert changes == []
        return
    assert len(changes) == 1
    current = await manager.db.get_schedule_definition(schedule_id)
    if operation == "create":
        assert response.status_code == 201
        assert runner.next_run_at(response.json()["id"]) is not None
        assert len(await manager.db.load_schedules()) == 2
    elif operation in {"rename", "pause"}:
        assert response.status_code == 200
        assert all(current[key] == value for key, value in fields.items())
        assert (runner.next_run_at(schedule_id) is None) == (operation == "pause")
    else:
        assert response.status_code == 204
        assert current is None and runner.next_run_at(schedule_id) is None


async def test_runtime_can_create_and_delete_its_own_plans_through_compatible_routes(plan_runtime):
    manager, _, parent, starts, api = plan_runtime
    _, headers = await live_caller(manager, parent, starts, mode="read")
    url = f"/api/agents/{parent.agent_id}/schedules"
    body = {"name": "check", "prompt": "check", "interval_seconds": 600}
    for path, payload in (("/api/schedules", {**body, "agent_id": parent.agent_id}),
                          (url, body), (f"{url}/from_text", {"text": "10m check"})):
        response = await api.post(path, json=payload, headers=headers)
        assert response.status_code == 201, response.text
        row = response.json()
        assert row["agent_id"] == parent.agent_id and row["wiki_mode"] == "read"
        assert (await api.delete(f"/api/schedules/{row['id']}", headers=headers)).status_code == 204


async def test_runtime_lists_only_its_agent_while_account_manages_both(plan_runtime):
    manager, _, parent, starts, api = plan_runtime
    other = await manager.db.get_system_agent(parent.user_id)
    own_url = f"/api/agents/{parent.agent_id}/schedules"
    other_url = f"/api/agents/{other['id']}/schedules"
    body = {"name": "check", "prompt": "check", "interval_seconds": 600}
    own = (await api.post(own_url, json=body)).json()["id"]
    sibling = (await api.post(other_url, json=body)).json()["id"]
    _, headers = await live_caller(manager, parent, starts)
    for url in ("/api/schedules", own_url, f"/api/sessions/{parent.id}/schedules"):
        rows = await api.get(url, headers=headers)
        assert [row["id"] for row in rows.json()] == [own]
    assert (await api.get(other_url, headers=headers)).status_code == 404
    assert {row["id"] for row in (await api.get("/api/schedules")).json()} == {own, sibling}
    assert (await api.patch(f"/api/schedules/{sibling}", json={"enabled": False})).status_code == 200
    assert (await api.delete(f"/api/schedules/{sibling}")).status_code == 204


@pytest.mark.parametrize("foreign", [False, True])
async def test_runtime_cannot_parse_or_change_another_agents_plans(plan_runtime, monkeypatch, foreign):
    manager, runner, parent, starts, api = plan_runtime
    await runner.initialize(paused=True)
    owner, account = parent.user_id, api.headers
    if foreign:
        user, token = await create_account(manager.db, username="other-owner")
        owner, account = user["id"], {"Authorization": f"Bearer {token}"}
    other = await AgentManager(manager.db).create_agent(name="Other", backend="codex", user_id=owner)
    base = f"/api/agents/{other['id']}/schedules"
    body = {"name": "check", "prompt": "check", "interval_seconds": 600}
    created = await api.post(base, headers=account, json=body)
    url = f"/api/schedules/{created.json()['id']}"
    before = await manager.db.load_schedules()
    _, headers = await live_caller(manager, parent, starts)
    parse = AsyncMock(wraps=schedule_ai.parse_schedule_text)
    credential = AsyncMock(return_value=None)
    model = AsyncMock(return_value='{"prompt":"check","recurrence":{"kind":"interval","interval_seconds":600}}')
    save = AsyncMock(wraps=manager.db.save_schedule)
    register = AsyncMock(wraps=runner._register)
    monkeypatch.setattr(schedule_ai, "parse_schedule_text", parse)
    monkeypatch.setattr(manager, "resolve_credential_by_id", credential)
    monkeypatch.setattr(get_harness("codex"), "run_oneshot", model)
    monkeypatch.setattr(manager.db, "save_schedule", save)
    monkeypatch.setattr(runner, "_register", register)
    for text in ("10m check", "check every ten minutes"):
        response = await api.post(f"{base}/from_text", headers=headers, json={"text": text})
        assert response.status_code == 404, response.text
    assert (await api.get("/api/schedules", headers=headers)).json() == []
    assert (await api.get(base, headers=headers)).status_code == 404
    assert (await api.post(base, headers=headers, json=body)).status_code == 404
    assert (await api.post("/api/schedules", headers=headers, json={**body, "agent_id": other["id"]})).status_code == 404
    assert (await api.patch(url, headers=headers, json={"enabled": False})).status_code == 404
    assert (await api.delete(url, headers=headers)).status_code == 404
    for effect in (parse, credential, model, save, register):
        effect.assert_not_called()
    assert await manager.db.load_schedules() == before


@pytest.mark.parametrize("boundary", ["configuration", "credential", "spawn", "model", "closed", "allowed"])
async def test_runtime_parser_obeys_original_lease(plan_runtime, monkeypatch, boundary):
    from server.mcp_identity import close_work, revoke_run, verify, work_is_open

    manager, runner, parent, starts, api = plan_runtime
    await runner.initialize(paused=True)
    work_id = uuid.uuid4().hex
    _, headers = await live_caller(manager, parent, starts, work_id=work_id)
    scope = verify(headers["Authorization"].removeprefix("Bearer "))
    reached, release = asyncio.Event(), asyncio.Event()
    calls = []

    def pause_after(obj, name, phase):
        original = getattr(obj, name)

        async def paused(*args, **kwargs):
            calls.append(phase)
            result = await original(*args, **kwargs)
            if boundary == phase or phase == "model":
                reached.set()
                await release.wait()
            return result

        monkeypatch.setattr(obj, name, paused)

    pause_after(manager.db, "get_live_agent_configuration", "configuration")
    pause_after(manager, "resolve_credential_by_id", "credential")
    pause_after(manager.db, "get_viewer_run_user", "spawn")
    # Keep the real launch authorization and exception translation. Only
    # the provider command is replaced with a local, deterministic peer.
    harness = get_harness("codex")
    reply = '{"name":"check","prompt":"check","recurrence":{"kind":"interval","interval_seconds":600}}'
    adapter = OneshotAdapter.strict(lambda ctx: ([sys.executable, "-c", f"print({reply!r})"], {}), str)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, oneshot=adapter))
    pause_after(asyncio, "create_subprocess_exec", "model")
    save = AsyncMock(wraps=manager.db.save_schedule)
    monkeypatch.setattr(manager.db, "save_schedule", save)
    register = AsyncMock(wraps=runner._register)
    monkeypatch.setattr(runner, "_register", register)
    url = f"/api/agents/{parent.agent_id}/schedules"
    pending = asyncio.create_task(api.post(f"{url}/from_text", headers=headers, json={"text": "check every ten minutes"}))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        if boundary == "closed":
            close_work(work_id)
        elif boundary != "allowed":
            revoke_run(scope.run_lease_id)
            assert work_is_open(work_id)
    finally:
        release.set()
    result = await pending
    expected = ["configuration", "credential", "spawn", "model"]
    count = {"configuration": 1, "credential": 2, "spawn": 3}.get(boundary, 4)
    assert calls == expected[:count]
    if boundary == "allowed":
        assert result.status_code == 201, result.text
        assert runner.next_run_at(result.json()["id"]) is not None
        register.assert_awaited_once()
    else:
        if boundary == "spawn":
            save.assert_not_called()
        assert result.status_code == 409, result.text
        assert await manager.db.load_schedules() == []
        register.assert_not_called()


@pytest.mark.parametrize("change", ["target_deleted", "account_revoked"])
async def test_schedule_creation_rechecks_authority_under_the_write_lock(plan_runtime, monkeypatch, change):
    manager, runner, parent, _, api = plan_runtime
    target = await manager.create_session(parent.agent_id, backend="codex")
    ready, release = asyncio.Event(), asyncio.Event()
    create = runner.create

    async def after_validation(*args, **kwargs):
        ready.set()
        await release.wait()
        await create(*args, **kwargs)

    register = AsyncMock(wraps=runner._register)
    monkeypatch.setattr(runner, "create", after_validation)
    monkeypatch.setattr(runner, "_register", register)
    pending = asyncio.create_task(api.post("/api/schedules", json={
        "agent_id": parent.agent_id, "session_id": target.id,
        "name": "check", "prompt": "check", "interval_seconds": 600,
    }))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        if change == "target_deleted":
            await manager.db.delete_session(target.id)
        else:
            await UserManager(manager.db).revoke_token(api.headers["Authorization"].removeprefix("Bearer "))
    finally:
        release.set()
    response = await pending
    assert response.status_code == 409, response.text
    assert await manager.db.load_schedules() == []
    register.assert_not_called()


async def test_signed_schedule_request_cannot_switch_to_another_agents_session(plan_runtime):
    manager, runner, parent, starts, api = plan_runtime
    await runner.initialize(paused=True)
    other = await manager.db.get_system_agent(parent.user_id)
    session = await manager.create_session(other["id"], backend="codex")
    base = f"/api/sessions/{session.id}/schedules"
    body = {"prompt": "Private task", "interval_seconds": 600}
    created = await api.post(base, json=body)
    identifier = created.json()["id"]
    before = await manager.db.load_schedules()
    _, headers = await live_caller(manager, parent, starts)
    changes = observe_schedule_changes(manager)
    assert (await api.get(base, headers=headers)).status_code == 404
    assert (await api.post(base, headers=headers, json=body)).status_code == 404
    assert (await api.patch(f"{base}/{identifier}", headers=headers, json={"enabled": False})).status_code == 404
    assert (await api.delete(f"{base}/{identifier}", headers=headers)).status_code == 404
    assert await manager.db.load_schedules() == before
    assert runner.next_run_at(identifier) == created.json()["next_run_at"] is not None
    assert changes == []


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("boundary", ["prepare", "write"])
async def test_work_closed_during_schedule_preparation_cannot_publish_a_definition(plan_runtime, monkeypatch, operation, boundary):
    from server.mcp_identity import close_work

    manager, runner, parent, starts, api = plan_runtime
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=api.headers,
                             json={"prompt": "Original task", "interval_seconds": 3600})
    schedule_id = created.json()["id"]
    before = (await manager.db.load_schedules())[0]
    work_id = uuid.uuid4().hex
    _, headers = await live_caller(manager, parent, starts, work_id=work_id)
    prepared, release = asyncio.Event(), asyncio.Event()
    validate = schedules.validate_schedule_target

    async def pause_target(*args, **kwargs):
        agent = await validate(*args, **kwargs)
        prepared.set()
        await release.wait()
        return agent

    if boundary == "prepare":
        monkeypatch.setattr(schedules, "validate_schedule_target", pause_target)
    else:
        verb = "INSERT INTO schedules" if operation == "create" else "UPDATE schedules SET"
        prepared, release = gate_sql(monkeypatch, manager.db, lambda sql: sql.startswith(verb))
    if operation == "create":
        call = api.post(f"/api/sessions/{parent.id}/schedules", headers=headers,
                        json={"prompt": "New task", "interval_seconds": 3600, "in_session": False})
    else:
        call = api.patch(f"/api/schedules/{schedule_id}", headers=headers, json={"prompt": "Changed task", "enabled": True})
    pending = asyncio.create_task(call)
    try:
        await asyncio.wait_for(prepared.wait(), 5)
        close_work(work_id)
    finally:
        release.set()
    rejected = await pending
    assert rejected.status_code == 409, rejected.text
    assert await manager.db.load_schedules() == [before]
    assert runner.next_run_at(schedule_id) == created.json()["next_run_at"]


@pytest.mark.parametrize("scoped", [False, True])
async def test_maintenance_only_edit_keeps_the_definitions_source_contract(plan_runtime, scoped):
    manager, _runner, parent, _starts, api = plan_runtime
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=api.headers, json={
        "prompt": "/wiki Explain X; do not make new web requests", "interval_seconds": 3600,
    })
    schedule_id = created.json()["id"]
    url = f"/api/sessions/{parent.id}/schedules/{schedule_id}" if scoped else f"/api/schedules/{schedule_id}"
    assert (await api.patch(url, headers=api.headers, json={"prompt": "Current scheduled task"})).status_code == 200
    changed = await api.patch(url, headers=api.headers, json={"wiki_mode": "auto"})
    assert changed.status_code == 200, changed.text
    contract = decode_context((await manager.db.load_schedules())[0]["knowledge_context"])
    assert contract.mode == "auto" and contract.sources == ("wiki", "web")
    assert "do not make new web requests" in contract.trusted_request


@pytest.mark.parametrize("state", ["disabled", "deleted"])
async def test_delayed_registration_cannot_restore_an_already_disabled_plan(plan_runtime, state):
    manager, runner, parent, _starts, api = plan_runtime
    created = await api.post(f"/api/sessions/{parent.id}/schedules", headers=api.headers,
                             json={"prompt": "Human task", "interval_seconds": 3600})
    schedule_id = created.json()["id"]
    url = f"/api/schedules/{schedule_id}"
    await runner._registration_lock.acquire()
    old = asyncio.create_task(api.patch(url, headers=api.headers, json={"name": "delayed registration"}))
    newer = None
    try:
        async with asyncio.timeout(3):
            while (await manager.db.get_schedule_definition(schedule_id))["name"] != "delayed registration":
                await asyncio.sleep(0)
        newer = asyncio.create_task(
            api.delete(url, headers=api.headers) if state == "deleted" else
            api.patch(url, headers=api.headers, json={"enabled": False, "wiki_mode": "read", "name": "New definition"}),
        )
        async with asyncio.timeout(3):
            while True:
                row = await manager.db.get_schedule_definition(schedule_id)
                if row is None or not row["enabled"]:
                    break
                await asyncio.sleep(0)
    finally:
        runner._registration_lock.release()
    assert (await newer).status_code == (204 if state == "deleted" else 200)
    assert (await old).status_code == 200
    row = await manager.db.get_schedule_definition(schedule_id)
    assert row is None if state == "deleted" else row["enabled"] is False
    assert runner.next_run_at(schedule_id) is None


@pytest.mark.parametrize("operation", ["create", "edit", "enable", "disable", "delete"])
async def test_mcp_control_keeps_registration_after_its_http_waiter_cancels(plan_runtime, tmp_path, operation):
    manager, runner, parent, starts, api = plan_runtime
    await runner.initialize(paused=True)
    base = f"/api/sessions/{parent.id}/schedules"
    body = {"prompt": "Human task", "interval_seconds": 3600}
    if operation != "create":
        created = await api.post(base, headers=api.headers, json=body)
        assert created.status_code == 201
        identifier = created.json()["id"]
        if operation == "enable":
            assert (await api.patch(f"{base}/{identifier}", headers=api.headers, json={"enabled": False})).status_code == 200
    receipt, headers = await live_caller(manager, parent, starts)
    await runner._registration_lock.acquire()
    if operation == "create":
        request = api.post(base, headers=headers, json=body)
    elif operation == "delete":
        request = api.delete(f"{base}/{identifier}", headers=headers)
    else:
        updates = {"interval_seconds": 7200} if operation == "edit" else {"enabled": operation == "enable"}
        request = api.patch(f"{base}/{identifier}", headers=headers, json=updates)
    waiter = asyncio.create_task(request)
    try:
        async with asyncio.timeout(3):
            while True:
                rows = await manager.db.load_schedules()
                if operation == "create" and rows:
                    identifier = rows[0]["id"]
                    break
                if operation == "delete" and not rows:
                    break
                if operation not in {"create", "delete"} and all(rows[0][key] == value for key, value in updates.items()):
                    break
                await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    finally:
        runner._registration_lock.release()
        (tmp_path / "release").touch()
        await asyncio.gather(waiter, return_exceptions=True)
    async with runner._registration_lock:
        job = runner._scheduler.get_job(identifier)
        if operation in {"delete", "disable"}:
            assert job is None
        else:
            assert job.trigger.interval.total_seconds() == (7200 if operation == "edit" else 3600)
    assert (await receipt.wait()).outcome.status == "success"
    await manager.await_session_execution(parent.id)


@pytest.mark.parametrize("in_session", [False, True])
@pytest.mark.parametrize("abort", ["close", "cancel"])
async def test_fire_reads_the_confirmed_definition_after_update_interruption(plan_runtime, monkeypatch, tmp_path, in_session, abort):
    from server.mcp_identity import close_work

    manager, runner, parent, starts, api = plan_runtime
    destination = await manager.create_session(parent.agent_id, "Schedule destination", str(tmp_path))
    created = await api.post(f"/api/sessions/{destination.id}/schedules", headers=api.headers, json={
        "prompt": "Original scheduled task", "interval_seconds": 3600, "in_session": in_session,
    })
    schedule_id = created.json()["id"]
    work_id = uuid.uuid4().hex
    receipt, headers = await live_caller(manager, parent, starts, work_id=work_id)
    scheduled = []
    start_fire = manager.start_schedule_fire

    async def capture_fire(*args, **kwargs):
        result = await start_fire(*args, **kwargs)
        scheduled.append(result[1])
        return result

    monkeypatch.setattr(manager, "start_schedule_fire", capture_fire)
    written, release, snapshot = asyncio.Event(), asyncio.Event(), asyncio.Event()
    execute = manager.db.conn._execute
    capture_definition = runner._capture_fire

    async def pause_after_sql(function, *args, **kwargs):
        result = await execute(function, *args, **kwargs)
        if args and isinstance(args[0], str) and args[0].startswith("UPDATE schedules SET") and not written.is_set():
            written.set()
            await release.wait()
        return result

    async def observe_snapshot(registration):
        result = await capture_definition(registration)
        snapshot.set()
        return result

    monkeypatch.setattr(manager.db.conn, "_execute", pause_after_sql)
    monkeypatch.setattr(runner, "_capture_fire", observe_snapshot)
    patch = asyncio.create_task(api.patch(f"/api/schedules/{schedule_id}", headers=headers,
                                          json={"prompt": "Updated definition"}))
    fire = None
    try:
        await asyncio.wait_for(written.wait(), 5)
        fire = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(snapshot.wait(), .1)
        assert not snapshot.is_set(), "A definition reader crossed the unconfirmed write"
        if abort == "close":
            close_work(work_id)
        else:
            patch.cancel()
        release.set()
        (tmp_path / "release").touch()
        if abort == "close":
            assert (await patch).status_code == 409
        else:
            with pytest.raises(asyncio.CancelledError):
                await patch
        await receipt.wait()
        await asyncio.wait_for(fire, 5)
        if abort == "cancel":
            # The confirmed edit revoked the callback that waited on its
            # write. The current registration owns the replacement input.
            assert scheduled == []
            await runner.reconcile(schedule_id)
            await asyncio.wait_for(dispatch_schedule(runner, schedule_id), 5)
        assert len(scheduled) == 1 and scheduled[0].accepted
        completion = await asyncio.wait_for(scheduled[0].wait(), 5)
        assert completion.recording_state == "committed" and completion.outcome.status == "success"
        row = (await manager.db.load_schedules())[0]
        # Closing the original work refuses and rolls back the definition.
        # Cancelling only its waiter preserves the acknowledged transaction.
        expected = "Original scheduled task" if abort == "close" else "Updated definition"
        assert row["prompt"] == expected
        inputs = [message for message in await manager.db.load_messages(row["last_run_session_id"])
                  if message["role"] == "user" and message["tool_input"]["request_context"]["source"] == "schedule"]
        assert len(inputs) == 1
        assert inputs[0]["content"].endswith("\n\n" + expected)
        if abort == "close":
            assert "Updated definition" not in inputs[0]["content"]
    finally:
        release.set()
        (tmp_path / "release").touch()
        await asyncio.gather(patch, *([fire] if fire is not None else []), return_exceptions=True)


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("prompt", ["/wiki\nmaintain Library/A.md", '/wiki maintain Note "Library/A.md\ncontinued.md"'])
async def test_split_schedule_command_is_rejected_before_create_or_prompt_edit(plan_runtime, scoped, prompt):
    manager, _, parent, _, api = plan_runtime
    url = f"/api/sessions/{parent.id}/schedules" if scoped else "/api/schedules"
    body = {"interval_seconds": 3600} if scoped else {"name": "Plan", "interval_seconds": 3600, "agent_id": parent.agent_id}
    split = {"prompt": prompt}
    rejected = await api.post(url, json=body | split)
    assert rejected.status_code == 422 and "first line" in rejected.text
    assert not await manager.db.load_schedules()
    created = await api.post(url, json=body | {"prompt": "Original"})
    assert created.status_code == 201, created.text
    original = await manager.db.load_schedules()
    rejected = await api.patch(f"{url}/{created.json()['id']}", json=split)
    assert rejected.status_code == 422 and "first line" in rejected.text
    assert await manager.db.load_schedules() == original


@pytest.mark.parametrize("entry", ["owner", "schedule"])
async def test_literal_path_lookup_allows_other_session_stop(plan_runtime, tmp_path, monkeypatch, entry):
    import threading
    from contextlib import contextmanager

    from server.wiki.registry import registry

    manager, _, parent, starts, api = plan_runtime
    vault = tmp_path / "vault"
    vault.mkdir()
    registry.configure(parent.user_id, vault, parent.agent_id)
    other = await manager.create_session(parent.agent_id, backend="codex")
    active = await manager.start_message(other.id, "held")
    await asyncio.wait_for(starts.get(), 5)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    using = registry.using

    @contextmanager
    def delayed(user_id):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "Wiki lookup blocked the control loop"
        with using(user_id) as binding:
            yield binding

    monkeypatch.setattr(registry, "using", delayed)
    prompt = '/wiki maintain Note "Library/A.md\ncontinued.md"'

    async def submit():
        if entry == "owner":
            with pytest.raises(ValueError, match="first line"):
                await manager.start_message(parent.id, prompt)
        else:
            result = await api.post(f"/api/sessions/{parent.id}/schedules",
                                    json={"interval_seconds": 3600, "prompt": prompt})
            assert result.status_code == 422

    pending = asyncio.create_task(submit())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait_for(manager.interrupt(other.id), 3)
        await asyncio.wait_for(active.wait(), 3)
        assert not pending.done()
    finally:
        release.set()
        await pending
    assert starts.empty()


@pytest.mark.parametrize("scoped", [False, True])
async def test_model_cannot_select_literal_path_from_reauthorized_plan(plan_runtime, tmp_path, scoped):
    from server.wiki.registry import registry

    manager, _, parent, starts, api = plan_runtime
    vault = tmp_path / "vault"
    vault.mkdir()
    registry.configure(parent.user_id, vault, parent.agent_id)
    created = await api.post(f"/api/sessions/{parent.id}/schedules",
                             json={"prompt": "/wiki maintain Existing.md", "interval_seconds": 3600})
    assert created.status_code == 201
    _, headers = await live_caller(manager, parent, starts)
    (vault / 'A "B.md').write_text("# Only in the replacement\n")
    registry.configure(parent.user_id, vault, parent.agent_id + "-replacement")
    registry.store(parent.user_id).refresh()
    url = (f"/api/sessions/{parent.id}/schedules" if scoped else "/api/schedules") + "/" + created.json()["id"]
    assert (await api.patch(url, json={"wiki_mode": "maintain"})).status_code == 200
    before = await manager.db.load_schedules()
    refused = await api.patch(url, headers=headers, json={"prompt": '/wiki maintain A "B.md\nCheck title'})
    assert refused.status_code == 422, refused.text
    assert await manager.db.load_schedules() == before

    original = decode_context(before[0]["knowledge_context"])
    assert original.maintenance.required_selections
    for patch in ({"enabled": False}, {"name": "Paused by caller"}):
        response = await api.patch(url, headers=headers, json=patch)
        assert response.status_code == 200, response.text
        saved, = await manager.db.load_schedules()
        assert not saved["enabled"] and saved["prompt"] == before[0]["prompt"]
        assert all(saved[key] == value for key, value in patch.items())
        context = decode_context(saved["knowledge_context"])
        assert context.registration == original.registration
        assert context.maintenance == original.maintenance


@pytest.mark.parametrize("parent_mode,selected", [("maintain", "auto"), ("read", "maintain"), ("maintain", "read")])
async def test_scoped_split_schedule_command_respects_read_before_parsing(plan_runtime, monkeypatch, parent_mode, selected):
    manager, _, parent, starts, api = plan_runtime
    _, headers = await live_caller(manager, parent, starts, mode=parent_mode)
    model = AsyncMock(return_value='{"name":"check","prompt":"check","recurrence":{"kind":"interval","interval_seconds":600}}')
    monkeypatch.setattr(get_harness("codex"), "run_oneshot", model)
    result = await api.post(f"/api/agents/{parent.agent_id}/schedules/from_text", headers=headers,
                            json={"text": "/wiki\nmaintain Library/A.md every Monday", "wiki_mode": selected})
    if "read" in (parent_mode, selected):
        assert result.status_code == 201, result.text
        model.assert_awaited_once()
        saved, = await manager.db.load_schedules()
        assert not decode_context(saved["knowledge_context"]).maintenance.may_submit
        return
    assert result.status_code == 422 and "first line" in result.text
    model.assert_not_called()
    assert not await manager.db.load_schedules()


async def test_split_schedule_command_from_text_is_rejected_without_model_or_save(plan_runtime, monkeypatch):
    manager, _, parent, _, api = plan_runtime
    model = AsyncMock()
    monkeypatch.setattr(get_harness("codex"), "run_oneshot", model)
    url = f"/api/agents/{parent.agent_id}/schedules/from_text"
    rejected = await api.post(url, json={"text": "10m /wiki\nmaintain Library/A.md"})
    assert rejected.status_code == 422 and "first line" in rejected.text
    model.assert_not_called()
    assert not await manager.db.load_schedules()
