"""Tests for the /api/agents routes (agent-refactor.md §5.4 / §8)."""

import asyncio
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from server import agent_memory
from server.agent_manager import AgentManager
from server.database import Database
from server.db.agents import AgentDeleteRefused, AgentDeletionPending
from server.db.base import DatabaseBusy
from server.db.schedules import schedule_delivery_id
from server.delegations import DelegationManager
from server.deps import set_user_manager
from server.main import app
from server.routers import agents as agents_mod
from server.routers import schedules as schedules_mod
from server.scheduler import ScheduleRunner
from server.session_manager import ForkError, session_manager
from server.sessions.runtime_types import SessionAdmissionClosed
from server.users import UserManager
from tests.accounts import create_account
from tests.fake_run import FakeRunBase, model_run_factory
from tests.harness_profiles import process_profile
from tests.schedule_support import dispatch_schedule, save_schedule, schedule_job
from tests.test_session_retirement import _retire_original_test_process


@pytest.fixture
async def client(stable_test_master_key, initialize_without_message_prewarm):
    db = Database(":memory:")
    await initialize_without_message_prewarm(db)
    _, token = await create_account(db, username="agent-owner")
    session_manager.sessions.clear()
    session_manager._admission_closed = False
    await session_manager.initialize(db)

    agents_mod.set_manager(AgentManager(db))
    runner = ScheduleRunner(session_manager, db)
    await runner.initialize()
    schedules_mod._db = db
    schedules_mod._runner = runner

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"Authorization": f"Bearer {token}"}) as c:
        yield c

    await runner.shutdown()
    await db.close()


async def _create_agent(client, name="Researcher", **extra):
    body = {"name": name, **extra}
    resp = await client.post("/api/agents", json=body, headers=client.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- Default Agent ---


@pytest.mark.asyncio
async def test_default_agent_present(client):
    resp = await client.get("/api/agents", headers=client.headers)
    assert resp.status_code == 200
    agents = resp.json()
    system = [a for a in agents if a["is_system"]]
    assert len(system) == 1
    assert system[0]["name"] == "Octo"
    # Default built-in MCP set: ask (user questions) + bg (cross-turn
    # shell) + ask_agent (delegate to another agent —
    # agent-collaboration.md §5.1). These are creation defaults; saved
    # agent configurations remain under the user's control.
    assert system[0]["mcp_servers"] == ["ask", "bg", "ask_agent", "schedule"]


@pytest.mark.asyncio
async def test_auth_required(client):
    resp = await client.get("/api/agents", headers={"Authorization": ""})
    assert resp.status_code in (401, 403)


@pytest.mark.parametrize(("field", "invalid"), [
    ("mcp_servers", "null"), ("mcp_servers", '["ask", 7]'), ("subagents", "{"),
    ("subagents", '[{"name":null}]'), ("subagents", '[{"name":"legacy","extra":NaN}]'),
    ("backend", "unknown-backend"), ("mcp_servers", r'["\ud800"]'),
    ("subagents", r'[{"name":"legacy","tools":["\ud800"]}]'),
])
async def test_agent_reads_isolate_bad_saved_configuration(client, field, invalid):
    bad = await _create_agent(client, name="Bad legacy agent")
    good = await _create_agent(client, name="Healthy neighbor")
    async with session_manager.db.transaction(write=True) as tx:
        await tx.execute(f"UPDATE agents SET {field} = ? WHERE id = ?", (invalid, bad["id"]))

    listing = await client.get("/api/agents")
    assert listing.status_code == 200
    assert {agent["id"] for agent in listing.json()} >= {good["id"]}
    assert bad["id"] not in {agent["id"] for agent in listing.json()}

    bad_read = await client.get(f"/api/agents/{bad['id']}")
    assert bad_read.status_code == 409
    assert bad["id"] in bad_read.json()["detail"]
    assert field in bad_read.json()["detail"]


@pytest.mark.parametrize(("field", "value"), [
    ("name", "\ud800"), ("mcp_servers", ["\ud800"]),
    ("mcp_servers", ["research"]), ("mcp_servers", ["ask", "research"]),
    ("subagents", [{"name": "valid", "tools": ["\ud800"]}]),
])
async def test_invalid_agent_configuration_is_refused_without_a_write(client, field, value):
    existing = await _create_agent(client, name="Valid settings", mcp_servers=["工具🙂"])
    assert existing["mcp_servers"] == ["工具🙂"]
    existing_url = f"/api/agents/{existing['id']}"
    headers = {"Content-Type": "application/json"}
    created = await client.post("/api/agents", content=json.dumps({"name": "Invalid settings", field: value}), headers=headers)
    patched = await client.patch(existing_url, content=json.dumps({field: value}), headers=headers)
    for response in (created, patched):
        assert response.status_code in (400, 422)
        assert field in response.text.lower()
    assert (await client.get(existing_url)).json() == existing
    assert "Invalid settings" not in [entry["name"] for entry in (await client.get("/api/agents")).json()]


async def test_old_session_report_endpoints_are_unavailable(client, monkeypatch):
    # Exercise API routing independently of the optional catch-all SPA mount.
    monkeypatch.setattr(app.router, "routes", [r for r in app.routes if r.name != "spa"])
    agent = await _create_agent(client)
    session = await client.post(f"/api/agents/{agent['id']}/sessions", json={"name": "Retained chat"})
    assert session.status_code == 201
    url = f"/api/sessions/{session.json()['id']}/research"
    for method, suffix in (
        ("POST", ""), ("GET", ""), ("GET", "/job"), ("POST", "/job/cancel"),
        ("GET", "/job/report"), ("POST", "/job/seen"),
    ):
        response = await client.request(method, url + suffix, json={"question": "unavailable"})
        assert response.status_code == 404, (method, suffix, response.status_code)


async def test_archive_with_bad_agent_configuration_refuses_before_retirement(client):
    agent = await _create_agent(client, name="Legacy archive")
    url = f"/api/agents/{agent['id']}"
    session = await client.post(f"{url}/sessions", json={"name": "Keep the session"})
    plan = await client.post(f"{url}/schedules", json={"name": "Keep the plan", "prompt": "Work", "interval_seconds": 7200})
    assert session.status_code == plan.status_code == 201
    db = session_manager.db
    schedule_id = plan.json()["id"]
    schedule_before = await db.get_schedule_definition(schedule_id)
    runner = schedules_mod._get_runner()
    next_run_before = runner.next_run_at(schedule_id)
    assert next_run_before is not None
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE agents SET mcp_servers = 'null' WHERE id = ?", (agent["id"],))

    events = []

    async def capture(event):
        if event.get("type") in ("agent_archived", "session_archived"):
            events.append(event)

    session_manager.on_broadcast("test-bad-agent-archive", capture)
    try:
        refused = await client.post(f"{url}/archive")
        assert refused.status_code == 409 and agent["id"] in refused.json()["detail"]
        assert not (await db.get_agent_identity(agent["id"]))["archived"]
        assert session_manager.get_session(session.json()["id"]) is not None
        assert await db.get_schedule_definition(schedule_id) == schedule_before
        assert runner.next_run_at(schedule_id) == next_run_before
        assert not events
    finally:
        session_manager.remove_broadcast("test-bad-agent-archive")


async def test_pin_order_includes_bad_configuration_without_reordering_other_accounts(client):
    db = session_manager.db
    foreign = await UserManager(db).create_user(username="foreign-pins", password="test-password")
    foreign_agent = await db.get_system_agent(foreign["id"])
    bad = await _create_agent(client, name="Bad pinned agent")
    good = await _create_agent(client, name="Healthy pinned neighbor")
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE agents SET subagents = 'null' WHERE id = ?", (bad["id"],))

    response = await client.put("/api/agents/pin-order", json={"ids": [bad["id"], good["id"]]})
    assert response.status_code == 200, response.text
    assert {agent["id"]: agent["pin_order"] for agent in response.json()}[good["id"]] == 2
    assert all(agent["id"] != bad["id"] for agent in response.json())
    async with db.transaction(write=False) as tx:
        assert (await tx.fetch_one("SELECT pin_order FROM agents WHERE id = ?", (bad["id"],)))[0] == 1
    assert (await db.get_system_agent(foreign["id"]))["pin_order"] == foreign_agent["pin_order"]


async def test_schedule_registration_checks_agent_configuration_only_when_running_parser(client):
    agent = await _create_agent(client, name="Legacy planner")
    async with session_manager.db.transaction(write=True) as tx:
        await tx.execute("UPDATE agents SET subagents = 'null' WHERE id = ?", (agent["id"],))
    url = f"/api/agents/{agent['id']}/schedules"
    explicit = await client.post(url, json={"name": "Explicit", "prompt": "Run the build", "interval_seconds": 7200})
    assert explicit.status_code == 201, explicit.text
    rigid = await client.post(f"{url}/from_text", json={"text": "30m Check the build"})
    assert rigid.status_code == 201, rigid.text
    assert rigid.json()["interval_seconds"] == 1800
    interpreted = await client.post(f"{url}/from_text", json={"text": "Check the build each morning"})
    assert interpreted.status_code == 409
    assert agent["id"] in interpreted.json()["detail"] and "subagents" in interpreted.json()["detail"]
    scheduled = await client.get(url)
    assert {entry["id"] for entry in scheduled.json()} == {explicit.json()["id"], rigid.json()["id"]}


async def test_agent_write_preserves_explicit_empty_lists_and_inheritance(client, monkeypatch):
    from server.harness import get_harness

    monkeypatch.setattr(get_harness("codex"), "is_available", lambda: False)
    agent = await _create_agent(client, backend="codex", mcp_servers=[], subagents=[], model="Saved model")
    assert (agent["backend"], agent["mcp_servers"], agent["subagents"]) == ("codex", [], [])
    url = f"/api/agents/{agent['id']}"
    patched = await client.patch(url, json={"model": None, "mcp_servers": ["ask"], "subagents": []})
    assert patched.status_code == 200, patched.text
    assert patched.json()["model"] is None
    rejected = await client.patch(url, json={"name": "Do not persist", "mcp_servers": [42]})
    assert rejected.status_code == 422
    assert (await client.get(url)).json() == patched.json()
    cleared = await client.patch(url, json={"mcp_servers": []})
    assert cleared.status_code == 200 and cleared.json()["mcp_servers"] == []


@pytest.mark.asyncio
async def test_default_agent_backend_is_claude(client):
    agents = (await client.get("/api/agents", headers=client.headers)).json()
    system = next(a for a in agents if a["is_system"])
    assert system["backend"] == "claude-code"


@pytest.mark.asyncio
async def test_new_agents_and_sessions_use_the_configured_backend(client, monkeypatch):
    from server.config import settings

    monkeypatch.setattr(settings, "default_backend", "codex")
    backends = await client.get("/api/backends", headers=client.headers)
    assert backends.json()["default"] == "codex"

    agent = await _create_agent(client, name="Configured Codex")
    assert agent["backend"] == "codex"
    session = await client.post(
        f"/api/agents/{agent['id']}/sessions", json={}, headers=client.headers,
    )
    assert session.status_code == 201
    assert session.json()["backend"] == "codex"

    explicit = await _create_agent(client, name="Explicit Claude", backend="claude-code")
    assert explicit["backend"] == "claude-code"


async def test_antigravity_configuration_survives_a_missing_cli(client, monkeypatch, tmp_path):
    from server.config import settings

    executable = tmp_path / "agy"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(settings, "antigravity_cli_binary", str(tmp_path / "missing-agy"))

    catalog = (await client.get("/api/backends")).json()
    assert "antigravity-cli" in catalog["supported"]
    assert "antigravity-cli" not in catalog["available"]
    assert catalog["credential_style"]["antigravity-cli"] == "host_native"
    assert catalog["display_name"]["antigravity-cli"] == "Antigravity"
    assert catalog["can_oneshot"]["antigravity-cli"] is False
    assert catalog["oneshot_isolation"]["antigravity-cli"] is None

    agent = await _create_agent(client, name="Uninstalled Antigravity", backend="antigravity-cli")
    session = await client.post(f"/api/agents/{agent['id']}/sessions", json={})
    assert session.status_code == 201, session.text
    assert session.json()["backend"] == "antigravity-cli"

    monkeypatch.setattr(settings, "antigravity_cli_binary", str(executable))
    assert "antigravity-cli" in (await client.get("/api/backends")).json()["available"]


@pytest.mark.parametrize("discovered", [[], ["claude-code"]])
async def test_backend_catalog_separates_support_discovery_and_deployment_default(
    client, monkeypatch, tmp_path, discovered,
):
    from server.config import settings
    from server.harness import spawn

    monkeypatch.setattr(settings, "default_backend", "codex")
    monkeypatch.setattr(settings, "codex_app_server_binary", str(tmp_path / "missing-codex"))
    monkeypatch.setattr(spawn, "fallback_path_dirs", lambda: [])
    monkeypatch.setenv("PATH", str(tmp_path))
    if discovered:
        claude = tmp_path / "claude"
        claude.write_text("#!/bin/sh\nexit 0\n")
        claude.chmod(0o755)

    response = await client.get("/api/backends")
    assert response.status_code == 200, response.text
    catalog = response.json()
    assert set(catalog["supported"]) == {"claude-code", "codex", "antigravity-cli"}
    assert catalog["available"] == discovered
    assert catalog["default"] == "codex"
    assert set(catalog["models"]) == set(catalog["supported"])
    assert catalog["models"]["claude-code"] == ["opus", "sonnet", "haiku"]
    assert catalog["tool_policy"] == {
        "claude-code": {"allow": False, "deny": True},
        "codex": {"allow": False, "deny": False},
        "antigravity-cli": {"allow": False, "deny": False},
    }

    agent = await _create_agent(client, name="Uninstalled default", backend="codex")
    saved = await client.get(f"/api/agents/{agent['id']}")
    assert saved.json()["backend"] == "codex"


@pytest.mark.asyncio
async def test_new_install_uses_configured_backend_without_overwriting_saved_agents(
    tmp_path, monkeypatch
):
    from server.config import settings

    monkeypatch.setattr(settings, "default_backend", "codex")
    path = str(tmp_path / "configured.db")
    db = Database(path)
    await db.initialize()
    try:
        owner = await UserManager(db).create_user(username="backend-owner", password="test-password")
        assert (await db.get_system_agent())["backend"] == "codex"
        agent = await AgentManager(db).create_agent(name="Manager default", user_id=owner["id"])
        assert agent["backend"] == "codex"
    finally:
        await db.close()

    monkeypatch.setattr(settings, "default_backend", "claude-code")
    db = Database(path)
    await db.initialize()
    try:
        assert (await db.get_system_agent())["backend"] == "codex"
        assert (await db.get_agent(agent["id"]))["backend"] == "codex"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_agent_backend_create_and_update(client):
    a = await _create_agent(client, name="Codex Agent", backend="codex")
    assert a["backend"] == "codex"
    # round-trips through GET
    got = (await client.get(f"/api/agents/{a['id']}", headers=client.headers)).json()
    assert got["backend"] == "codex"
    # PATCH switches it back
    patched = await client.patch(
        f"/api/agents/{a['id']}", json={"backend": "claude-code"}, headers=client.headers
    )
    assert patched.status_code == 200
    assert patched.json()["backend"] == "claude-code"


@pytest.mark.asyncio
async def test_session_inherits_agent_backend(client):
    """A session created without an explicit backend inherits the agent's
    default; an explicit per-session backend still wins."""
    a = await _create_agent(client, name="Codex Default", backend="codex")

    inherited = await client.post(
        f"/api/agents/{a['id']}/sessions", json={"name": "inherit"}, headers=client.headers
    )
    assert inherited.status_code == 201, inherited.text
    assert inherited.json()["backend"] == "codex"

    overridden = await client.post(
        f"/api/agents/{a['id']}/sessions",
        json={"name": "override", "backend": "claude-code"},
        headers=client.headers,
    )
    assert overridden.status_code == 201, overridden.text
    assert overridden.json()["backend"] == "claude-code"


# --- CRUD ---


@pytest.mark.asyncio
async def test_create_and_get_agent(client):
    agent = await _create_agent(
        client,
        name="Inbox Bot",
        system_prompt="You triage email.",
        model="claude-opus-4-7",
        tool_deny="Bash",
    )
    assert agent["name"] == "Inbox Bot"
    assert agent["system_prompt"] == "You triage email."
    assert agent["model"] == "claude-opus-4-7"
    assert agent["tool_allow"] == ""
    assert agent["tool_deny"] == "Bash"
    assert agent["is_system"] is False
    assert agent["active_session_count"] == 0

    got = await client.get(f"/api/agents/{agent['id']}", headers=client.headers)
    assert got.status_code == 200
    assert got.json()["id"] == agent["id"]


@pytest.mark.asyncio
async def test_get_unknown_agent_404(client):
    resp = await client.get("/api/agents/nope", headers=client.headers)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_create_duplicate_name_rejected(client):
    await _create_agent(client, name="Dup")
    resp = await client.post("/api/agents", json={"name": "Dup"}, headers=client.headers)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_patch_agent(client):
    agent = await _create_agent(client, name="Patchable", model="claude-opus-4-7")
    resp = await client.patch(
        f"/api/agents/{agent['id']}",
        json={"system_prompt": "new prompt", "model": None},
        headers=client.headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["system_prompt"] == "new prompt"
    # Explicit null clears the nullable model field.
    assert data["model"] is None


@pytest.mark.asyncio
async def test_patch_duplicate_name_rejected(client):
    await _create_agent(client, name="First")
    second = await _create_agent(client, name="Second")
    resp = await client.patch(
        f"/api/agents/{second['id']}", json={"name": "First"}, headers=client.headers
    )
    assert resp.status_code == 400


# --- is_system protection ---


@pytest.mark.asyncio
async def test_default_agent_cannot_be_archived_or_deleted(client):
    agents = (await client.get("/api/agents", headers=client.headers)).json()
    default = next(a for a in agents if a["is_system"])
    arch = await client.post(f"/api/agents/{default['id']}/archive", headers=client.headers)
    assert arch.status_code == 400
    dele = await client.delete(f"/api/agents/{default['id']}", headers=client.headers)
    assert dele.status_code == 400


# --- delete / archive ---


@pytest.mark.asyncio
async def test_delete_empty_agent(client):
    agent = await _create_agent(client, name="Throwaway")
    resp = await client.delete(f"/api/agents/{agent['id']}", headers=client.headers)
    assert resp.status_code == 204
    assert (await client.get(f"/api/agents/{agent['id']}", headers=client.headers)).status_code == 404


@pytest.mark.parametrize("partial", [False, True])
async def test_agent_delete_file_failure_can_retry_same_agent(client, monkeypatch, partial):
    agent = await _create_agent(client, name="Delete after file failure")
    neighbor = await _create_agent(client, name="Keep private memory")
    db = session_manager.db
    owner = (await db.get_agent_identity(agent["id"]))["user_id"]
    url = f"/api/agents/{agent['id']}"
    memory = agent_memory.agent_memory_dir(agent["id"], owner)
    first, second = memory / "first.md", memory / "second.md"
    first.write_text("First\n")
    second.write_text("Second\n")
    neighbor_memory = agent_memory.agent_memory_dir(neighbor["id"], owner) / "MEMORY.md"
    neighbor_memory.write_text("Neighbor\n")
    shared = memory.parents[1] / "shared-memory" / "MEMORY.md"
    shared.parent.mkdir(exist_ok=True)
    shared.write_text("Shared\n")
    events = []

    async def capture(event):
        if event["type"] == "agent_deleted":
            events.append(event["agent_id"])

    def fail_removal(*args, **kwargs):
        if partial:
            first.unlink()
        raise PermissionError("injected file failure")

    session_manager.on_broadcast("observe-delete-file-failure", capture)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(agent_memory, "remove_agent_dir", fail_removal)
            failed = await client.delete(url)
        assert failed.status_code == 409 and "retry" in failed.json()["detail"].lower()
        assert (await client.get(url)).json()["id"] == agent["id"]
        assert (await client.post(f"{url}/unarchive")).status_code == 409
        assert (await client.post(f"{url}/sessions", json={"name": "Closed"})).status_code in (400, 409)
        assert first.exists() is not partial
        assert second.read_text() == "Second\n"
        assert events == []

        assert (await client.delete(url)).status_code == 204
        assert (await client.get(url)).status_code == 404
        assert not memory.parent.exists()
        assert events == [agent["id"]]
        assert shared.read_text() == "Shared\n"
        assert neighbor_memory.read_text() == "Neighbor\n"
    finally:
        session_manager.remove_broadcast("observe-delete-file-failure")


async def test_agent_delete_owns_cleanup_and_one_event_after_http_cancellation(client, monkeypatch, tmp_path):
    agent = await _create_agent(client, name="Retained cleanup owner")
    agent_id = agent["id"]
    url = f"/api/agents/{agent_id}"
    db = session_manager.db
    runner = schedules_mod._get_runner()
    runner._scheduler.pause()
    owner = (await db.get_agent_identity(agent_id))["user_id"]
    foreign = await UserManager(db).create_user(username="foreign", password="test-password")
    foreign_token = await UserManager(db).issue_token(foreign["id"])
    neighbor = await _create_agent(client, name="Session belongs here")
    session = await session_manager.create_session(neighbor["id"])
    await db.append_message(session.id, 0, "user", "text", "Keep original history")
    definition = dict(agent_id=agent_id, name="Pending", prompt="Keep definition", created_at="time", interval_seconds=3600)
    await save_schedule(db, schedule_id="pending-agent-schedule", **definition)
    await runner.reconcile("pending-agent-schedule")
    assert schedule_job(runner, "pending-agent-schedule") is not None

    remove = agent_memory.remove_agent_dir
    cleanup, settled, finish, joining = (asyncio.Event() for _ in range(4))
    release = threading.Event()
    loop = asyncio.get_running_loop()
    removals, events = [], []
    input_database = session_manager.input_database

    def observe_join():
        if asyncio.current_task() is duplicate:
            joining.set()
        return input_database()

    def held_remove(identifier, user_id):
        removals.append((identifier, user_id))
        loop.call_soon_threadsafe(cleanup.set)
        if not release.wait(5):
            raise TimeoutError("test did not release Agent cleanup")
        remove(identifier, user_id)

    async def observe(event):
        if event["type"] == "agent_deleted":
            events.append(event["agent_id"])
            settled.set()
            await finish.wait()

    monkeypatch.setattr(agent_memory, "remove_agent_dir", held_remove)
    monkeypatch.setattr(session_manager, "input_database", observe_join)
    session_manager.on_broadcast("observe-owned-agent-delete", observe)
    original = asyncio.create_task(client.delete(url))
    duplicate = None
    try:
        await asyncio.wait_for(cleanup.wait(), 3)
        async with asyncio.timeout(3):
            # This independent transaction completes while file cleanup owns the attempt.
            row = await db.get_agent(agent_id, owner)
            assert row["deletion_pending"] and row["archived"] and row["user_id"] == owner
            assert await db.count_sessions_for_agent(agent_id) == 0
            assert str(agent_id) not in {item["id"] for item in (await client.get("/api/agents")).json()}
            assert (await client.post(f"{url}/unarchive")).status_code == 409
            assert (await client.post(f"{url}/sessions", json={"name": "Closed"})).status_code in (400, 409)
            with pytest.raises(AgentDeletionPending):
                await db.save_session("late", "Late", str(tmp_path), "time", agent_id=agent_id, user_id=owner)
            with pytest.raises(AgentDeletionPending):
                await db.create_fork_session(
                    fork_id="late-fork", name="Late fork", working_dir=str(tmp_path), created_at="time",
                    parent_id=session.id, backend="claude-code", user_id=owner, agent_id=agent_id,
                    credential_id=None, resume_id=None, fork_after_seq=0,
                )
            with pytest.raises(AgentDeletionPending):
                await db.update_session_field(session.id, agent_id=agent_id)
            with pytest.raises(AgentDeletionPending):
                await db.update_agent(agent_id, archived=False)
            with pytest.raises(AgentDeletionPending):
                await db.unarchive_agent(agent_id)
            assert await db.get_session_binding("late") is None
            assert await db.get_session_binding("late-fork") is None
            assert (await db.get_session_binding(session.id))["agent_id"] == neighbor["id"]
            assert [row["content"] for row in await db.load_messages(session.id)] == ["Keep original history"]
            assert await db.count_sessions_for_agent(agent_id) == 0
            with pytest.raises(AgentDeletionPending):
                await save_schedule(db, schedule_id="late-for-pending", **definition)
            with pytest.raises(AgentDeletionPending):
                await db.update_schedule("pending-agent-schedule", enabled=True)
            await dispatch_schedule(runner, "pending-agent-schedule")
            assert schedule_job(runner, "pending-agent-schedule") is None
            assert await db.get_schedule_definition("pending-agent-schedule") is not None
            assert events == []

        original.cancel()
        with pytest.raises(asyncio.CancelledError):
            await original
        release.set()
        await asyncio.wait_for(settled.wait(), 3)
        assert await db.get_agent(agent_id, owner) is None
        assert not agent_memory.agent_state_dir(agent_id, owner).exists()
        duplicate = asyncio.create_task(client.delete(url))
        await asyncio.wait_for(joining.wait(), 3)
        foreign = await client.delete(url, headers={"Authorization": f"Bearer {foreign_token}"})
        assert foreign.status_code == 404
        assert not duplicate.done()
        finish.set()
        assert (await asyncio.wait_for(duplicate, 3)).status_code == 204
        assert removals == [(agent_id, owner)]
        assert events == [agent_id]
        assert (await client.delete(url)).status_code == 404
    finally:
        release.set()
        finish.set()
        await asyncio.gather(*(task for task in (original, duplicate) if task is not None), return_exceptions=True)
        session_manager.remove_broadcast("observe-owned-agent-delete")


@pytest.mark.asyncio
async def test_delete_agent_with_sessions_refused(client):
    agent = await _create_agent(client, name="Busy")
    await client.post(
        f"/api/agents/{agent['id']}/sessions", json={"name": "s"}, headers=client.headers
    )
    resp = await client.delete(f"/api/agents/{agent['id']}", headers=client.headers)
    assert resp.status_code == 400


async def test_delete_admission_closes_session_creation_before_final_delete(client, monkeypatch):
    agent = await _create_agent(client, name="Deleting agent")
    url = f"/api/agents/{agent['id']}"
    database = session_manager.db
    runner = schedules_mod._get_runner()
    runner._scheduler.pause()
    run_at = "2026-01-01T00:00:00Z"
    await save_schedule(
        database, schedule_id="late-date", agent_id=agent["id"], name="Late date",
        prompt="Do not run", created_at=run_at, run_at=run_at,
    )
    await runner.reconcile("late-date")
    delete = database.delete_agent
    deleting, release = asyncio.Event(), asyncio.Event()

    async def held_delete(*args, **kwargs):
        deleting.set()
        await release.wait()
        return await delete(*args, **kwargs)

    monkeypatch.setattr(database, "delete_agent", held_delete)
    request = asyncio.create_task(client.delete(url))
    try:
        await asyncio.wait_for(deleting.wait(), 2)
        async with asyncio.timeout(2):
            created = await client.post(f"{url}/sessions", json={"name": "Late creation"})
            imported = await client.post("/api/sessions/import", json={"name": "Late import", "agent_id": agent["id"]})
            await dispatch_schedule(runner, "late-date")
            assert await database.get_schedule_definition("late-date") is not None
            assert await session_manager.source_receipt("schedule", schedule_delivery_id("late-date", run_at)) is None
    finally:
        release.set()
        deleted = await asyncio.wait_for(request, 2)

    assert created.status_code in (400, 409), created.text
    assert imported.status_code in (400, 409), imported.text
    assert deleted.status_code == 204, deleted.text
    assert await database.count_sessions_for_agent(agent["id"]) == 0
    assert all(session.agent_id != agent["id"] for session in session_manager.sessions.values())
    assert await database.get_schedule_definition("late-date") is None
    assert schedule_job(runner, "late-date") is None


async def _wait_for_agent_gate(agent_id):
    async with asyncio.timeout(3):
        while True:
            try:
                async with session_manager.agent_operation(agent_id):
                    pass
            except SessionAdmissionClosed:
                return
            await asyncio.sleep(0)


async def test_delete_joins_admitted_import_and_reopens_input_creation_and_schedules(client, monkeypatch):
    from tests.fake_run import capture_model_runs

    agent = await _create_agent(client, name="Import before deletion")
    identifier = agent["id"]
    url = f"/api/agents/{identifier}"
    db = session_manager.db
    runner = schedules_mod._get_runner()
    runner._scheduler.pause()
    run_at = "2026-01-01T00:00:00Z"
    for schedule_id, timing in (("periodic", {"interval_seconds": 3600}), ("date", {"run_at": run_at})):
        await save_schedule(
            db, schedule_id=schedule_id, agent_id=identifier, name=schedule_id, prompt="Run after refusal",
            created_at=run_at, **timing,
        )
        await runner.reconcile(schedule_id)
    periodic_job = schedule_job(runner, "periodic")
    periodic_due = runner.next_run_at("periodic")
    owner_id = (await db.get_agent_identity(identifier))["user_id"]
    memory = agent_memory.agent_memory_dir(identifier, owner_id) / "MEMORY.md"
    memory.write_text("Keep my memory\n")
    runs = capture_model_runs(session_manager, monkeypatch)
    saving, release = asyncio.Event(), asyncio.Event()
    install = db.install_session_history
    deleted_events = []

    async def held_install(record, messages):
        if record["name"] == "Reserved import":
            saving.set()
            await release.wait()
        return await install(record, messages)

    async def observe(event):
        if event["type"] == "agent_deleted":
            deleted_events.append(event)

    monkeypatch.setattr(db, "install_session_history", held_install)
    session_manager.on_broadcast("observe-hard-delete-refusal", observe)
    importing = asyncio.create_task(client.post("/api/sessions/import", json={
        "name": "Reserved import", "agent_id": identifier,
        "messages": [{"type": "text", "role": "user", "content": "Keep this history"}],
    }))
    deleting = None
    try:
        await asyncio.wait_for(saving.wait(), 3)
        deleting = asyncio.create_task(client.delete(url))
        await _wait_for_agent_gate(identifier)
        assert not deleting.done()
        await dispatch_schedule(runner, "periodic")
        await dispatch_schedule(runner, "date")
        assert schedule_job(runner, "periodic") is periodic_job
        assert runner.next_run_at("periodic") == periodic_due
        assert schedule_job(runner, "date") is not None
        assert (await db.get_schedule_definition("date"))["run_at"] == run_at
        assert runs == []
        release.set()
        imported, refused = await asyncio.wait_for(asyncio.gather(importing, deleting), 3)
        assert imported.status_code == 201, imported.text
        assert refused.status_code == 400 and "still has sessions" in refused.json()["detail"]
        session_id = imported.json()["id"]
        assert session_manager.get_session(session_id).agent_id == identifier
        assert [row["content"] for row in await db.load_messages(session_id)] == ["Keep this history"]
        assert memory.read_text() == "Keep my memory\n"
        assert deleted_events == []
        receipt = await session_manager.start_message(session_id, "Next input")
        assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
        created = await client.post(f"{url}/sessions", json={"name": "Another session"})
        assert created.status_code == 201, created.text
        await asyncio.wait_for(dispatch_schedule(runner, "date"), 3)
        assert await session_manager.source_receipt("schedule", schedule_delivery_id("date", run_at)) is not None
        assert await db.get_schedule_definition("date") is None
        await asyncio.wait_for(dispatch_schedule(runner, "periodic"), 3)
        assert (await db.get_schedule_definition("periodic"))["last_completed_at"] is not None
        assert len(runs) == 3
    finally:
        release.set()
        await asyncio.gather(*(task for task in (importing, deleting) if task is not None), return_exceptions=True)
        session_manager.remove_broadcast("observe-hard-delete-refusal")


async def test_reserved_one_shot_commits_before_agent_delete(client, monkeypatch):
    from tests.fake_run import capture_model_runs

    agent = await _create_agent(client, name="Scheduled before deletion")
    db = session_manager.db
    runner = schedules_mod._get_runner()
    runner._scheduler.pause()
    run_at = "2026-01-01T00:00:00Z"
    await save_schedule(
        db, schedule_id="reserved-date", agent_id=agent["id"], name="Reserved date",
        prompt="Original one-shot", created_at=run_at, run_at=run_at,
    )
    await runner.reconcile("reserved-date")
    create = session_manager._create_session
    reserved, release = asyncio.Event(), asyncio.Event()
    runs = capture_model_runs(session_manager, monkeypatch)

    async def held_candidate(agent_id, **kwargs):
        assert agent_id == agent["id"] and kwargs["origin"] == "schedule"
        reserved.set()
        await release.wait()
        return await create(agent_id, **kwargs)

    monkeypatch.setattr(session_manager, "_create_session", held_candidate)
    fire = asyncio.create_task(dispatch_schedule(runner, "reserved-date"))
    deleting = None
    try:
        await asyncio.wait_for(reserved.wait(), 3)
        deleting = asyncio.create_task(client.delete(f"/api/agents/{agent['id']}"))
        await _wait_for_agent_gate(agent["id"])
        assert not deleting.done()
        release.set()
        _, refused = await asyncio.wait_for(asyncio.gather(fire, deleting), 3)
        assert refused.status_code == 400 and "still has sessions" in refused.json()["detail"]
        assert await db.get_schedule_definition("reserved-date") is None
        session_id, receipt = await session_manager.source_receipt("schedule", schedule_delivery_id("reserved-date", run_at))
        assert receipt.accepted and (await db.get_session_binding(session_id))["agent_id"] == agent["id"]
        assert len(runs) == 1 and runs[0].session_id == session_id
    finally:
        release.set()
        await asyncio.gather(*(task for task in (fire, deleting) if task is not None), return_exceptions=True)


async def test_delete_joins_child_creation_already_admitted_by_named_delegation(client, monkeypatch):
    from tests.fake_run import capture_model_runs

    worker = await _create_agent(client, name="Delegated worker")
    db = session_manager.db
    owner_id = (await db.get_agent_identity(worker["id"]))["user_id"]
    parent_agent = await db.get_system_agent(owner_id)
    parent = await session_manager.create_session(parent_agent["id"])
    runs = capture_model_runs(session_manager, monkeypatch)
    delegations = DelegationManager()
    delegations.bind(session_manager, db)
    saving, release = asyncio.Event(), asyncio.Event()
    save = db.save_session

    async def held_save(**fields):
        if fields["origin"] == "delegation":
            saving.set()
            await release.wait()
        return await save(**fields)

    monkeypatch.setattr(db, "save_session", held_save)
    asking = asyncio.create_task(delegations.start_delegation(
        parent_session_id=parent.id, agent_name=worker["name"], request="Keep the admitted child",
    ))
    deleting = None
    try:
        await asyncio.wait_for(saving.wait(), 3)
        deleting = asyncio.create_task(client.delete(f"/api/agents/{worker['id']}"))
        await _wait_for_agent_gate(worker["id"])
        assert not deleting.done()
        release.set()
        delegation, refused = await asyncio.wait_for(asyncio.gather(asking, deleting), 3)
        assert refused.status_code == 400 and "still has sessions" in refused.json()["detail"]
        child = session_manager.get_session(delegation.delegation_id)
        assert child is not None and child.parent_session_id == parent.id
        async with asyncio.timeout(3):
            while not any(run.session_id == child.id for run in runs):
                await asyncio.sleep(0)
    finally:
        release.set()
        await asyncio.gather(*(task for task in (asking, deleting) if task is not None), return_exceptions=True)
        delegations.shutdown()


async def test_agent_restore_settles_schedule_and_notification_before_delete(client, monkeypatch):
    agent = await _create_agent(client, name="Restoring before delete")
    url = f"/api/agents/{agent['id']}"
    assert (await client.post(f"{url}/archive")).status_code == 200
    events = []
    entered, release = asyncio.Event(), asyncio.Event()
    runner = schedules_mod._get_runner()
    restore = runner.restore_agent

    async def held_restore(agent_id):
        entered.set()
        await release.wait()
        await restore(agent_id)

    async def observe(event):
        if event.get("agent_id") == agent["id"]:
            events.append(event["type"])

    monkeypatch.setattr(runner, "restore_agent", held_restore)
    session_manager.on_broadcast("observe-restore-delete-order", observe)
    restoring = asyncio.create_task(client.post(f"{url}/unarchive"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (await client.get(url)).json()["archived"] is False
        assert (await client.delete(url)).status_code == 409
        assert not events
        release.set()
        assert (await asyncio.wait_for(restoring, 3)).status_code == 200
        assert (await client.delete(url)).status_code == 204
        assert events == ["agent_updated", "agent_deleted"]
        assert (await client.get(url)).status_code == 404
    finally:
        release.set()
        await asyncio.gather(restoring, return_exceptions=True)
        session_manager.remove_broadcast("observe-restore-delete-order")


async def test_concurrent_restores_of_different_agents_both_complete(client, monkeypatch):
    first = await _create_agent(client, name="First restore")
    second = await _create_agent(client, name="Second restore")
    first_url, second_url = (f"/api/agents/{agent['id']}" for agent in (first, second))
    for url in (first_url, second_url):
        assert (await client.post(f"{url}/unpin")).status_code == 200
        assert (await client.post(f"{url}/archive")).status_code == 200
    db = session_manager.db
    unarchive = db.unarchive_agent
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_first_restore(agent_id):
        if agent_id == first["id"]:
            entered.set()
            await release.wait()
        return await unarchive(agent_id)

    monkeypatch.setattr(db, "unarchive_agent", hold_first_restore)
    first_request = asyncio.create_task(client.post(f"{first_url}/unarchive"))
    second_request = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second_request = asyncio.create_task(client.post(f"{second_url}/unarchive"))
        async with asyncio.timeout(3):
            while second["id"] not in session_manager._agent_lifecycle_tasks and not second_request.done():
                await asyncio.sleep(0)
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(first_request, second_request), 3)
        for response in responses:
            assert response.status_code == 200, response.text
            assert not response.json()["archived"] and response.json()["pinned"]
        for agent in (first, second):
            assert not (await db.get_agent_identity(agent["id"]))["archived"]
    finally:
        release.set()
        await asyncio.gather(*(task for task in (first_request, second_request) if task is not None), return_exceptions=True)


async def test_archive_wins_hard_delete_and_keeps_history_and_memory(client, monkeypatch):
    agent = await _create_agent(client, name="Archiving before delete")
    identifier = agent["id"]
    url = f"/api/agents/{identifier}"
    db = session_manager.db
    owner_id = (await db.get_agent_identity(identifier))["user_id"]
    imported = await client.post("/api/sessions/import", json={
        "name": "Keep this history", "agent_id": identifier,
        "messages": [{"type": "text", "role": "user", "content": "Archive this input"}],
    })
    assert imported.status_code == 201
    session_id = imported.json()["id"]
    memory = agent_memory.agent_memory_dir(identifier, owner_id) / "MEMORY.md"
    memory.write_text("Retain private memory\n")
    archive = db.archive_agent
    entered, release = asyncio.Event(), asyncio.Event()
    events = []

    async def held_archive(agent_id):
        entered.set()
        await release.wait()
        await archive(agent_id)

    async def observe(event):
        if event.get("agent_id") == identifier and event["type"] in ("agent_archived", "agent_deleted"):
            events.append(event["type"])

    monkeypatch.setattr(db, "archive_agent", held_archive)
    session_manager.on_broadcast("observe-archive-delete-order", observe)
    archiving = asyncio.create_task(client.post(f"{url}/archive"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (await client.delete(url)).status_code == 409
        assert events == []
        release.set()
        assert (await asyncio.wait_for(archiving, 3)).json()["archived"]
        assert (await db.get_session_binding(session_id))["archived"]
        assert [message["content"] for message in await db.load_messages(session_id)] == ["Archive this input"]
        assert memory.read_text() == "Retain private memory\n"
        assert events == ["agent_archived"]
    finally:
        release.set()
        await asyncio.gather(archiving, return_exceptions=True)
        session_manager.remove_broadcast("observe-archive-delete-order")


@pytest.mark.parametrize("failure", ["pin", "memory"])
async def test_failed_agent_restore_stays_archived_until_same_agent_retries(client, monkeypatch, failure):
    agent = await _create_agent(client, name="Retry restore safely")
    identifier = agent["id"]
    url = f"/api/agents/{identifier}"
    db = session_manager.db
    assert (await client.post(f"{url}/unpin")).status_code == 200
    assert (await client.post(f"{url}/archive")).status_code == 200
    entered, release = asyncio.Event(), asyncio.Event()

    async def failed_pin(*args, **kwargs):
        entered.set()
        await release.wait()
        raise ValueError("Injected pin failure")

    def failed_memory(*args, **kwargs):
        raise PermissionError("Injected memory failure")

    with monkeypatch.context() as fault:
        if failure == "pin":
            fault.setattr(db, "_set_pinned", failed_pin)
            restoring = asyncio.create_task(client.post(f"{url}/unarchive"))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                with pytest.raises(SessionAdmissionClosed):
                    await asyncio.wait_for(session_manager.create_session(identifier), 3)
            finally:
                release.set()
                refused = await asyncio.wait_for(restoring, 3)
            assert refused.status_code == 409
        else:
            fault.setattr(agent_memory, "ensure_agent_dirs", failed_memory)
            with pytest.raises(PermissionError, match="Injected memory failure"):
                await client.post(f"{url}/unarchive")
    state = (await client.get(url)).json()
    assert state["archived"] and not state["pinned"]
    assert (await client.post(f"{url}/sessions", json={"name": "Refused after failure"})).status_code == 400
    restored = await client.post(f"{url}/unarchive")
    assert restored.status_code == 200 and restored.json()["pinned"] and not restored.json()["archived"]
    assert (await client.post(f"{url}/sessions", json={"name": "Allowed after retry"})).status_code == 201


@pytest.mark.parametrize("archived", [False, True])
async def test_database_agent_delete_rechecks_owner_protection_and_sessions(client, archived):
    db = session_manager.db
    agent = await _create_agent(client, name="Checked SQL delete")
    owner_id = (await db.get_agent_identity(agent["id"]))["user_id"]
    other = await UserManager(db).create_user(username="another-owner", password="test-password")
    default = await db.get_system_agent(owner_id)
    with pytest.raises(AgentDeleteRefused, match="not found"):
        await db.delete_agent(agent["id"], user_id=other["id"])
    with pytest.raises(AgentDeleteRefused, match="Default Agent"):
        await db.delete_agent(default["id"], user_id=owner_id)
    with pytest.raises(AgentDeleteRefused, match="cleanup responsibility"):
        await db.delete_agent(agent["id"], user_id=owner_id)
    session = await session_manager.create_session(agent["id"])
    if archived:
        await session_manager.archive_agent(agent["id"])
    with pytest.raises(AgentDeleteRefused, match="still has sessions"):
        await db.delete_agent(agent["id"], user_id=owner_id)
    assert bool((await db.get_agent_identity(agent["id"]))["archived"]) is archived
    assert bool((await db.get_session_binding(session.id))["archived"]) is archived


@pytest.mark.asyncio
async def test_archive_agent_cascades_sessions(client):
    agent = await _create_agent(client, name="Archivable")
    sess = (
        await client.post(
            f"/api/agents/{agent['id']}/sessions", json={"name": "s"}, headers=client.headers
        )
    ).json()
    resp = await client.post(f"/api/agents/{agent['id']}/archive", headers=client.headers)
    assert resp.status_code == 200

    # Its session is no longer in the live list.
    live = (await client.get("/api/sessions", headers=client.headers)).json()
    assert sess["id"] not in [s["id"] for s in live]
    # But it's there as archived.
    arch = (
        await client.get("/api/sessions?include_archived=true", headers=client.headers)
    ).json()
    assert sess["id"] in [s["id"] for s in arch]


async def test_archive_keeps_admission_closed_until_both_schedules_recover(client, monkeypatch):
    agent_id = (await _create_agent(client))["id"]
    url = f"/api/agents/{agent_id}"
    jobs = []
    for name in ("First", "Second"):
        response = await client.post(f"{url}/schedules", json={
            "name": name, "prompt": "Continue", "interval_seconds": 3600,
        })
        assert response.status_code == 201
        jobs.append(response.json()["id"])
    runner = schedules_mod._get_runner()
    db = session_manager.db
    read = db.get_schedule_definition
    reads = 0
    restoring, release = asyncio.Event(), asyncio.Event()

    async def busy(schedule_id, **kwargs):
        nonlocal reads
        if schedule_id in jobs:
            reads += 1
            if reads in (2, 4):
                raise DatabaseBusy("second registration is busy")
            if reads == 5:
                restoring.set()
                await release.wait()
        return await read(schedule_id, **kwargs)

    monkeypatch.setattr(db, "get_schedule_definition", busy)
    archive = asyncio.create_task(client.post(f"{url}/archive"))
    try:
        async with asyncio.timeout(3):
            while not restoring.is_set() and not archive.done():
                await asyncio.sleep(.01)
        assert restoring.is_set() and not archive.done()
        with pytest.raises(SessionAdmissionClosed):
            await session_manager.create_session(agent_id, "Must wait")
    finally:
        release.set()
        await asyncio.gather(archive, return_exceptions=True)
    assert archive.result().status_code == 409
    assert all(schedule_job(runner, job_id) for job_id in jobs)
    await session_manager.create_session(agent_id, "Open")


@pytest.mark.parametrize("refusal", ["preflight", "second", "lifecycle", "schedule"])
async def test_agent_archive_rechecks_each_session_and_recovers_only_before_retirement(client, monkeypatch, refusal):
    agent_id = (await _create_agent(client))["id"]
    url = f"/api/agents/{agent_id}"
    first = await session_manager.create_session(agent_id, "First")
    second = await session_manager.create_session(agent_id, "Second")
    await session_manager.interrupt(first.id)
    paused = session_manager.dispatch_snapshot(first.id)
    assert paused["paused"]
    schedule = await client.post(f"{url}/schedules", json={
        "name": "Preserve", "prompt": "Continue", "interval_seconds": 3600,
    })
    assert schedule.status_code == 201
    job_id = schedule.json()["id"]
    runner = schedules_mod._get_runner()
    db = session_manager.db
    check = db.blocked_writer
    blocked = True
    checks = 0

    async def writer(session_id):
        nonlocal checks
        if session_id == second.id and blocked:
            checks += 1
            return refusal == "preflight" or (refusal == "second" and checks == 2)
        return await check(session_id)

    monkeypatch.setattr(db, "blocked_writer", writer)
    if refusal == "schedule":
        suspend = runner.suspend_agent

        async def busy_after_suspend(original):
            await suspend(original)
            if blocked:
                raise DatabaseBusy("busy before checking sessions")

        monkeypatch.setattr(runner, "suspend_agent", busy_after_suspend)
    lock = session_manager._session_lifecycle_lock(second.id)
    if refusal == "lifecycle":
        await lock.acquire()
    try:
        refused = await asyncio.wait_for(client.post(f"{url}/archive"), 2)
        assert refused.status_code == 409
    finally:
        if refusal == "lifecycle":
            lock.release()
    assert not (await db.get_agent_identity(agent_id))["archived"]
    assert session_manager.get_session(first.id) is first
    assert session_manager.get_session(second.id) is second
    if refusal == "second":
        assert schedule_job(runner, job_id) is None
        with pytest.raises(ForkError, match="fork or archive"):
            await session_manager.delete_session(first.id)
        assert (await client.post(f"{url}/unarchive")).status_code == 409
        with pytest.raises(SessionAdmissionClosed):
            await session_manager.create_session(agent_id, "Must wait")
        # A refused retry does not discharge the first attempt's obligations.
        checks = 1
        assert (await client.post(f"{url}/archive")).status_code == 409
        assert (await client.post(f"{url}/unarchive")).status_code == 409
    else:
        assert schedule_job(runner, job_id)
        assert session_manager.dispatch_snapshot(first.id) == paused
        await session_manager.create_session(agent_id, "Still open")
    blocked = False
    assert (await client.post(f"{url}/archive")).status_code == 200
    assert session_manager.get_session(first.id) is None
    assert session_manager.get_session(second.id) is None
    assert (await client.post(f"{url}/unarchive")).status_code == 200
    restored = await session_manager.unarchive_session(first.id, first.user_id)
    dispatch = session_manager.dispatch_snapshot(restored.id)
    assert dispatch["paused"] and dispatch["revision"] > paused["revision"]
    assert schedule_job(runner, job_id)


@pytest.mark.parametrize("restore_first", [False, True])
async def test_late_archived_fire_preserves_restored_schedule(client, monkeypatch, restore_first):
    from tests.fake_run import capture_model_runs

    agent = await _create_agent(client, name="Restored planner")
    created = await client.post(f"/api/agents/{agent['id']}/schedules", json={
        "name": "Retained plan", "prompt": "Run after restore", "interval_seconds": 3600,
    })
    assert created.status_code == 201, created.text
    schedule_id = created.json()["id"]
    runner = schedules_mod._get_runner()
    runner._scheduler.pause()
    database = session_manager.db
    get_identity = database.get_agent_identity
    reading, archived, observed, release = (asyncio.Event() for _ in range(4))
    old_job = schedule_job(runner, schedule_id)
    fire = None

    async def hold_archived_result(identifier, *args, **kwargs):
        if asyncio.current_task() is not fire or identifier != agent["id"]:
            return await get_identity(identifier, *args, **kwargs)
        reading.set()
        await archived.wait()
        row = await get_identity(identifier, *args, **kwargs)
        assert row["archived"]
        observed.set()
        await release.wait()
        return row

    monkeypatch.setattr(database, "get_agent_identity", hold_archived_result)
    fire = asyncio.create_task(old_job.func(*old_job.args))
    try:
        await asyncio.wait_for(reading.wait(), 3)
        assert (await client.post(f"/api/agents/{agent['id']}/archive")).status_code == 200
        archived.set()
        await asyncio.wait_for(observed.wait(), 3)
        if not restore_first:
            release.set()
            await fire
        restored = await client.post(f"/api/agents/{agent['id']}/unarchive")
        assert restored.status_code == 200, restored.text
        release.set()
        await fire
        rows = (await client.get("/api/schedules")).json()
        schedule = next(row for row in rows if row["id"] == schedule_id)
        assert schedule["enabled"] and schedule["next_run_at"] is not None
        assert runner._scheduler.get_job(schedule_id) is not None
        assert not (await get_identity(agent["id"]))["archived"]
        runs = capture_model_runs(session_manager, monkeypatch)
        await dispatch_schedule(runner, schedule_id)
        assert len(runs) == 1 and runs[0].prompt.endswith("Run after restore")
    finally:
        archived.set()
        release.set()
        await asyncio.gather(fire, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_archive_agent_storage_refusal_keeps_agent_and_session_live(tmp_path, committed):
    proof, status, messages, artifacts = await _cold_archive_fault(
        tmp_path, "storage-after" if committed else "storage-before",
    )
    assert proof["selected_outcome"]["status"] == "interrupted"
    assert proof["selected_outcome"]["request_id"] == proof["request_id"]
    assert proof["model"]["pid"] == proof["process_group"] == proof["model"]["process_group"]
    assert (artifacts / "actual-commit-applied").exists() is committed
    if committed:
        assert status["execution"]["state"] == "done"
        assert status["outcome"] == proof["selected_outcome"]
        assert [message["content"] for message in messages if message["type"] == "result"] == [proof["selected_outcome"]]
    else:
        assert status["execution"]["state"] == "unknown"
        assert status["execution"]["recoverable_input"] is False
        assert "outcome" not in status
        assert not [message for message in messages if message["type"] == "result"]
    assert not (artifacts / "result-published").exists()


@pytest.mark.asyncio
async def test_archive_agent_retirement_refusal_keeps_agent_and_session_live(tmp_path):
    proof, status, messages, artifacts = await _cold_archive_fault(tmp_path, "retirement")
    assert proof["model"] is None, "This isolated case owns a stand-in Harness resource, not a model PID"
    assert status["execution"]["state"] == "done"
    assert status["outcome"]["status"] == "interrupted"
    assert status["outcome"]["request_id"] == proof["request_id"]
    assert [message["content"] for message in messages if message["type"] == "result"] == [status["outcome"]]
    assert (artifacts / "stop-attempts.jsonl").read_text().splitlines() == ["Backend retirement remains unconfirmed"]
    diagnostic = (artifacts / "service.log").read_text()
    assert "Backend retirement remains unconfirmed" in diagnostic and "Session owner failed" in diagnostic


async def _cold_archive_fault(tmp_path, mode):
    from fastapi import FastAPI

    from scripts.pytest_capabilities import require
    from server.deps import get_session_manager
    from server.routers import sessions as sessions_mod
    from server.sessions import SessionManager
    from server.sessions.client_submissions import (
        submission_status,
        submit_client_message,
    )

    require("pidfd")
    artifacts = tmp_path / "agent-archive-fault"
    artifacts.mkdir()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-s",
        str(Path(__file__).resolve()), "-o", "python_functions=_agent_archive_fault_child",
        "--basetemp", str(artifacts / "child-tests"),
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "OCTOPUS_TEST_AGENT_ARCHIVE_FAULT": mode},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    output = asyncio.create_task(process.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(output), 15)
        (artifacts / "child.log").write_bytes(stdout + stderr)
        assert process.returncode == 70, (stdout + stderr).decode(errors="replace")
        proof = json.loads((artifacts / "proof.json").read_text())
        assert proof["mode"] == mode and (artifacts / "archive-entered").exists()
        assert not (artifacts / "agent-archived").exists()
        assert not (artifacts / "session-archived").exists()
        if (artifacts / "archive-response.json").exists():
            refusal = json.loads((artifacts / "archive-response.json").read_text())
            assert refusal["status_code"] == 409
        else:
            assert not (artifacts / "archive-returned").exists()
        starts = (artifacts / "starts.jsonl").read_text().splitlines()
        assert len(starts) == 1
        db = Database(proof["database"])
        manager = SessionManager()
        try:
            await db.initialize()
            users = UserManager(db)
            set_user_manager(users)
            token = await users.issue_token(proof["user_id"])
            await manager.initialize(db)
            application = FastAPI()
            application.include_router(agents_mod.router)
            application.include_router(sessions_mod.router)
            application.dependency_overrides[get_session_manager] = lambda: manager
            with pytest.MonkeyPatch.context() as routes:
                routes.setattr(agents_mod, "_manager", AgentManager(db))
                async with AsyncClient(transport=ASGITransport(application), base_url="http://test",
                                       headers={"Authorization": f"Bearer {token}"}) as http:
                    agent = await http.get(f"/api/agents/{proof['agent_id']}", headers=http.headers)
                    assert agent.status_code == 200 and agent.json()["archived"] is False
                    detail = await http.get(f"/api/sessions/{proof['session_id']}", headers=http.headers)
                    assert detail.status_code == 200 and detail.json()["id"] == proof["session_id"]
            assert await db.get_agent(proof["agent_id"]) == proof["agent_row_before"]
            row = next(row for row in await db.load_sessions(include_archived=True) if row["id"] == proof["session_id"])
            assert row == proof["session_row_before"] and not row["archived"]
            assert manager.get_session(proof["session_id"]) is not None
            status = await submission_status(manager, proof["session_id"], "agent-original-input")
            assert status["accepted"] is True and status["request_id"] == proof["request_id"]
            assert status["input"]["content"] == "Archive this original work once"
            assert status["execution"]["execution_owner_request_id"] == proof["request_id"]
            duplicate = await submit_client_message(
                manager, proof["session_id"], "Archive this original work once", [],
                "agent-original-input", wiki_mode=None,
            )
            assert duplicate == status
            messages = await db.load_messages(proof["session_id"])
            assert [message["content"] for message in messages if message["role"] == "user"] == ["Archive this original work once"]
            assert [message["content"] for message in messages if message["role"] == "assistant"] == ["Original agent work is running."]
            assert manager.dispatch_snapshot(proof["session_id"])["items"] == []
            assert not manager.session_is_executing(manager.get_session(proof["session_id"]))
            if mode == "storage-before":
                with pytest.raises(ValueError, match="process exit is unconfirmed"):
                    await manager.start_message(proof["session_id"], "Do not replace the unknown original writer")
            assert (artifacts / "starts.jsonl").read_text().splitlines() == starts
            return proof, status, messages, artifacts
        finally:
            await db.close()
    finally:
        if process.returncode is None:
            process.kill()
        await asyncio.wait_for(output, 5)
        if (artifacts / "model.json").exists():
            await _retire_original_test_process(json.loads((artifacts / "model.json").read_text()))


async def _agent_archive_fault_child(tmp_path, tmp_path_factory, monkeypatch):
    import logging

    from fastapi import FastAPI

    from server.deps import get_session_manager
    from server.harness import HarnessEvent, get_harness
    from server.routers import sessions as sessions_mod
    from server.sessions import SessionManager
    from server.sessions.client_submissions import submit_client_message

    artifacts = tmp_path_factory.getbasetemp().parent
    mode = os.environ["OCTOPUS_TEST_AGENT_ARCHIVE_FAULT"]
    database_path = tmp_path / "agent-archive.db"
    db = Database(str(database_path))
    await db.initialize()
    users = UserManager(db)
    owner = await users.create_user(username="archive-owner", password="test-password")
    await db.update_user_field(owner["id"], extra_roots=json.dumps([str(tmp_path)]))
    set_user_manager(users)
    token = await users.issue_token(owner["id"])
    manager = SessionManager()
    await manager.initialize(db)
    application = FastAPI()
    application.include_router(agents_mod.router)
    application.include_router(sessions_mod.router)
    application.dependency_overrides[get_session_manager] = lambda: manager
    agents_mod.set_manager(AgentManager(db))
    handler = logging.FileHandler(artifacts / "service.log")
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    logging.getLogger("server").addHandler(handler)
    ready = asyncio.Event()
    proof = {"database": str(database_path), "mode": mode, "model": None, "user_id": owner["id"]}

    def save_proof():
        (artifacts / "proof.json").write_text(json.dumps(proof))

    def record_start(prompt):
        with (artifacts / "starts.jsonl").open("a") as stream:
            stream.write(json.dumps(prompt) + "\n")

    async def observe(event):
        kind = event.get("type")
        if kind == "assistant_text" and event.get("content") == "Original agent work is running.":
            ready.set()
        if kind in {"result", "agent_archived", "session_archived"}:
            (artifacts / {"result": "result-published", "agent_archived": "agent-archived", "session_archived": "session-archived"}[kind]).touch()

    manager.on_broadcast("agent-archive-fault-proof", observe)
    if mode == "retirement":
        failure = RuntimeError("Backend retirement remains unconfirmed")
        harness = get_harness("codex")
        monkeypatch.setattr(harness, "profile", process_profile(harness.profile))

        class UnreapedRun(FakeRunBase):
            async def _start(self, prompt, working_dir, resume_id=None, credential=None):
                record_start(prompt)

            async def _stream(self):
                yield HarnessEvent(type="text", content="Original agent work is running.")
                await asyncio.Event().wait()

            async def interrupt(self):
                pass

            async def _stop_process(self):
                with (artifacts / "stop-attempts.jsonl").open("a") as stream:
                    stream.write(str(failure) + "\n")
                proof["selected_outcome"] = await db.get_committed_terminal(proof["session_id"], proof["request_id"])
                assert manager.get_session(proof["session_id"]) is not None
                assert not (await db.get_agent(proof["agent_id"]))["archived"]
                save_proof()
                raise failure

        monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: UnreapedRun()))
    else:
        code = (
            "import json,os,sys,time\n"
            "from pathlib import Path\n"
            "with Path(sys.argv[2]).open('a') as stream: stream.write(sys.argv[3]+'\\n')\n"
            "fields=Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')',1)[1].split()\n"
            "Path(sys.argv[1]).write_text(json.dumps({'pid':os.getpid(),'process_group':os.getpgrp(),'start_time':fields[19]}))\n"
            "print(json.dumps({'type':'thread.started','thread_id':'agent-archive-thread'}),flush=True)\n"
            "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Original agent work is running.'}}),flush=True)\n"
            "time.sleep(60)\n"
        )

        def argv(context):
            return [sys.executable, "-u", "-c", code, str(artifacts / "model.json"), str(artifacts / "starts.jsonl"), json.dumps(context.prompt)], {"cwd": context.working_dir}

        harness = get_harness("codex")
        monkeypatch.setattr(harness, "profile", process_profile(
            harness.profile, build_turn_argv=argv,
        ))

    async with AsyncClient(transport=ASGITransport(application), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"}) as http:
        agent = await _create_agent(
            http, name="Original archive owner", backend="codex",
            mcp_servers=["ask", "bg", "ask_agent", "schedule"],
        )
        created = await http.post(
            f"/api/agents/{agent['id']}/sessions", headers=http.headers,
            json={"name": "Original archive session", "working_dir": str(tmp_path), "backend": "codex"},
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        admitted = await submit_client_message(
            manager, session_id, "Archive this original work once", [], "agent-original-input", wiki_mode=None,
        )
        assert admitted["accepted"] is True
        await asyncio.wait_for(ready.wait(), 5)
        original = await db.get_client_submission(session_id, "agent-original-input")
        proof.update(agent_id=agent["id"], session_id=session_id, request_id=admitted["request_id"],
                     agent_row_before=await db.get_agent(agent["id"]),
                     session_row_before=next(row for row in await db.load_sessions(include_archived=True) if row["id"] == session_id),
                     process_group=original["process_group"])
        if mode != "retirement":
            proof["model"] = json.loads((artifacts / "model.json").read_text())
        save_proof()
        if mode.startswith("storage-"):
            terminal = None
            execute, commit = db.conn.execute, db.conn.commit

            async def terminal_sql(sql, parameters=()):
                nonlocal terminal
                cursor = await execute(sql, parameters)
                if sql.startswith("INSERT INTO messages "):
                    columns = sql.partition("(")[2].partition(")")[0].split(",")
                    message = dict(zip(map(str.strip, columns), parameters, strict=True))
                    if message["type"] == "result":
                        assert message["terminal_request_id"] == admitted["request_id"]
                        terminal = json.loads(message["content"])
                return cursor

            async def lost_terminal_commit_acknowledgment():
                if terminal is None:
                    return await commit()
                proof["selected_outcome"] = terminal
                save_proof()
                if mode == "storage-after":
                    await commit()
                    (artifacts / "actual-commit-applied").touch()
                raise OSError("actual agent archive terminal commit acknowledgment lost")

            monkeypatch.setattr(db.conn, "execute", terminal_sql)
            monkeypatch.setattr(db.conn, "commit", lost_terminal_commit_acknowledgment)
        (artifacts / "archive-entered").touch()
        response = await http.post(f"/api/agents/{agent['id']}/archive", headers=http.headers)
        (artifacts / "archive-response.json").write_text(json.dumps({"status_code": response.status_code, "body": response.json()}))
        (artifacts / "archive-returned").touch()
        assert response.status_code != 200
        # The original failed resource remains owned; no later failure or map
        # clearing is used to turn a retirement refusal into a successful close.
        await asyncio.wait_for(asyncio.Event().wait(), 8)


@pytest.mark.asyncio
async def test_protected_agent_is_validated_before_session_eviction(client):
    system = await session_manager.db.get_system_agent()
    session = await session_manager.create_session(system["id"], "Protected queue")
    await session_manager.interrupt(session.id)
    receipt = await session_manager.start_message(session.id, "Queued result", source="bg")
    response = await client.post(f"/api/agents/{system['id']}/archive", headers=client.headers)
    assert response.status_code == 400
    assert session_manager.get_session(session.id) is session
    assert session_manager.dispatch_snapshot(session.id)["items"][0]["request_id"] == receipt.request_id


@pytest.mark.asyncio
async def test_cancelled_archive_waiter_still_finishes_agent_and_session_archive(client, monkeypatch):
    agent = await _create_agent(client, name="Owned archive")
    session = await session_manager.create_session(agent["id"], "Captured session")
    database = session_manager.db
    archive = database.archive_agent
    entered, release = asyncio.Event(), asyncio.Event()
    notices = []

    async def held_archive(agent_id):
        entered.set()
        await release.wait()
        await archive(agent_id)

    async def observe(message):
        if message.get("type") == "agent_archived" and message.get("agent_id") == agent["id"]:
            notices.append(message)

    monkeypatch.setattr(database, "archive_agent", held_archive)
    session_manager.on_broadcast("archive-completion-observer", observe)
    request = asyncio.create_task(client.post(f"/api/agents/{agent['id']}/archive", headers=client.headers))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert session_manager.get_session(session.id) is None
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        release.set()
        async with asyncio.timeout(1):
            while not (await session_manager.db.get_agent(agent["id"]))["archived"] or not notices:
                await asyncio.sleep(0)
        rows = await session_manager.db.load_sessions(include_archived=True)
        assert next(row for row in rows if row["id"] == session.id)["archived"]
        assert len(notices) == 1
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        session_manager.remove_broadcast("archive-completion-observer")


# --- agent-scoped sessions & schedules ---


@pytest.mark.asyncio
async def test_create_session_under_agent_inherits_agent_id(client):
    agent = await _create_agent(client, name="Owner")
    resp = await client.post(
        f"/api/agents/{agent['id']}/sessions", json={"name": "thread"}, headers=client.headers
    )
    assert resp.status_code == 201
    session = resp.json()
    assert session["agent_id"] == agent["id"]
    assert session["origin"] == "user"

    listed = await client.get(f"/api/agents/{agent['id']}/sessions", headers=client.headers)
    assert [s["id"] for s in listed.json()] == [session["id"]]


@pytest.mark.asyncio
async def test_session_create_unknown_agent_404(client):
    """404, not the 400 this used to answer.

    A session takes its owner from its agent, so the route now resolves the
    agent *within the caller's account* — and an agent belonging to somebody
    else has to be indistinguishable from one that does not exist
    (multi-tenancy.md §5). Two different statuses for the two cases is an id
    oracle, so both are 404, which is also what `/api/agents/{id}` answers.
    """
    resp = await client.post(
        "/api/sessions", json={"name": "x", "agent_id": "ghost"}, headers=client.headers
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_agent_scoped_schedule_crud(client):
    agent = await _create_agent(client, name="Scheduled")
    resp = await client.post(
        f"/api/agents/{agent['id']}/schedules",
        json={"name": "daily", "prompt": "summarize", "interval_seconds": 60},
        headers=client.headers,
    )
    assert resp.status_code == 201
    sched = resp.json()
    assert sched["agent_id"] == agent["id"]

    listed = await client.get(f"/api/agents/{agent['id']}/schedules", headers=client.headers)
    assert [s["id"] for s in listed.json()] == [sched["id"]]


async def test_schedule_reads_stay_with_the_selected_account_and_agent(client):
    db = session_manager.db
    agent = await _create_agent(client, name="Selected")
    other = await _create_agent(client, name="Other")
    second, token = await create_account(db, username="second-planner")
    foreign = await db.get_system_agent(second["id"])
    base = f"/api/agents/{agent['id']}/schedules"
    sid = (await client.post(f"/api/agents/{agent['id']}/sessions", json={})).json()["id"]
    session_base = f"/api/sessions/{sid}/schedules"
    assert (await client.get(base)).json() == []
    body = {"name": "Daily", "prompt": "Check", "interval_seconds": 600}
    own = (await client.post(base, json=body)).json()["id"]
    sibling = (await client.post(f"/api/agents/{other['id']}/schedules", json=body)).json()["id"]
    foreign_base = f"/api/agents/{foreign['id']}/schedules"
    theirs = (await client.post(foreign_base, json=body, headers={"Authorization": f"Bearer {token}"})).json()["id"]
    reads = []
    await db.conn.set_trace_callback(reads.append)
    try:
        assert (await client.get(foreign_base)).status_code == 404
        for path in (base, session_base):
            assert [row["id"] for row in (await client.get(path)).json()] == [own]
        for path in (f"/api/schedules/{theirs}", f"{session_base}/{theirs}", f"{session_base}/{sibling}"):
            assert (await client.patch(path, json={"enabled": False})).status_code == 404
            assert (await client.delete(path)).status_code == 404
        for path in (f"/api/schedules/{own}", f"{session_base}/{own}"):
            assert (await client.patch(path, json={"name": "Selected task"})).status_code == 200
    finally:
        await db.conn.set_trace_callback(None)
    projections = [sql for sql in reads if "FROM schedules s" in sql]
    assert projections
    for sql in projections:
        assert any(value in sql for value in (agent["id"], own, sibling, theirs)), sql
    assert (await db.get_schedule_definition(theirs))["enabled"]
    assert (await db.get_schedule_definition(sibling))["enabled"]


# --- natural-language /schedule (from_text) ---


@pytest.mark.asyncio
async def test_schedule_from_text_rigid(client):
    """Explicit "<interval> <prompt>" needs no AI — the rigid fast path runs."""
    agent = await _create_agent(client, name="Rigid Sched")
    resp = await client.post(
        f"/api/agents/{agent['id']}/schedules/from_text",
        json={"text": "30m check the build"},
        headers=client.headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["interval_seconds"] == 1800
    assert data["cron"] is None
    assert data["prompt"] == "check the build"
    assert data["recurrence_label"] == "Every 30m"


async def test_rigid_schedule_does_not_require_model_authentication(client, monkeypatch):
    owner = (await session_manager.db.get_system_agent())["user_id"]
    await session_manager.db.save_credential("unavailable", "codex", "owned", "oauth", "", "now", user_id=owner)
    await session_manager.db.update_credential("unavailable", needs_reconnect=True)
    agent = await _create_agent(client, backend="codex", credential_id="unavailable")

    async def forbidden_oneshot(*args, **kwargs):
        pytest.fail("A rigid schedule must not invoke a model")

    monkeypatch.setattr("server.harness.Harness.run_oneshot", forbidden_oneshot)
    url = f"/api/agents/{agent['id']}/schedules/from_text"
    rigid = await client.post(url, json={"text": "30m check the build"})
    assert rigid.status_code == 201, rigid.text
    natural = await client.post(url, json={"text": "check the build every morning"})
    assert natural.status_code == 422, natural.text
    assert "unavailable" in natural.json()["detail"]


@pytest.mark.asyncio
async def test_antigravity_schedule_from_text_keeps_the_explicit_format(client, monkeypatch):
    agent = await _create_agent(client, name="Antigravity Sched", backend="antigravity-cli")
    async def unexpected_spawn(*args, **kwargs):
        pytest.fail("Antigravity's schedule requests should submit no subprocess")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_spawn)
    endpoint = f"/api/agents/{agent['id']}/schedules/from_text"
    denied = await client.post(endpoint, json={"text": "check the build every weekday"})
    assert denied.status_code == 422
    assert "no verified launch isolation" in denied.json()["detail"]
    assert "/schedule 30m" in denied.json()["detail"]

    created = await client.post(endpoint, json={"text": "30m check the build"})
    assert created.status_code == 201, created.text
    assert created.json()["interval_seconds"] == 1800
    assert created.json()["prompt"] == "check the build"


@pytest.mark.asyncio
async def test_schedule_from_text_ai_cron(client, monkeypatch):
    """Natural language → AI parse → cron schedule (the harness one-shot mocked)."""
    from server.harness import get_harness

    async def fake_oneshot(ctx):
        await ctx.authorize_spawn()
        assert "America/Los_Angeles" in ctx.prompt
        return (
            '{"name":"Gmail summary","prompt":"summarize my unread email",'
            '"recurrence":{"kind":"cron","cron":"0 9 * * *"},'
            '"recurrence_label":"Every day at 9:00 AM"}'
        )

    monkeypatch.setattr(get_harness("claude-code"), "run_oneshot", fake_oneshot)

    agent = await _create_agent(client, name="NL Sched")
    origin = await session_manager.create_session(agent["id"], "schedule origin")
    resp = await client.post(
        f"/api/agents/{agent['id']}/schedules/from_text",
        json={
            "text": "summarize my unread email every morning at 9am",
            "timezone": "America/Los_Angeles",
            "session_id": origin.id,
        },
        headers=client.headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["cron"] == "0 9 * * *"
    assert data["timezone"] == "America/Los_Angeles"
    assert data["interval_seconds"] is None
    assert data["recurrence_label"] == "Every day at 09:00"
    assert data["prompt"] == "summarize my unread email"
    # The session the command was issued from is remembered so each fire
    # appends the summary into that same conversation.
    assert data["origin_session_id"] == origin.id


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid_output", "exit_unconfirmed"])
async def test_schedule_from_text_parse_error_is_422(client, monkeypatch, failure):
    from server.harness import HarnessOneshotError, get_harness

    async def fake_oneshot(ctx):
        await ctx.authorize_spawn()
        if failure == "exit_unconfirmed":
            raise HarnessOneshotError("exit_unconfirmed", "private exit diagnostic")
        return "I'm not sure what you mean."

    monkeypatch.setattr(get_harness("claude-code"), "run_oneshot", fake_oneshot)

    agent = await _create_agent(client, name="Bad Sched")
    resp = await client.post(
        f"/api/agents/{agent['id']}/schedules/from_text",
        json={"text": "do something clever at some point"},
        headers=client.headers,
    )
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)
    if failure == "exit_unconfirmed":
        assert "could not confirm" in resp.json()["detail"]
        assert "private exit diagnostic" not in resp.text
    listed = await client.get(f"/api/agents/{agent['id']}/schedules")
    assert listed.status_code == 200 and listed.json() == []


@pytest.mark.asyncio
async def test_schedule_from_text_codex_agent_parses_on_codex(client, monkeypatch):
    """A Codex agent's NL /schedule parses on the CODEX harness, not Claude
    (D2: Codex supports one-shot). No backend-kind nulling — the agent's own
    model is passed, and the one-shot runs on `codex`."""
    from server.harness import get_harness

    agent = await _create_agent(
        client, name="Codex Sched", backend="codex", model="gpt-5.5"
    )

    seen: dict = {}

    async def fake_oneshot(ctx):
        await ctx.authorize_spawn()
        seen["model"] = ctx.model
        return (
            '{"name":"Daily","prompt":"do it","recurrence":'
            '{"kind":"cron","cron":"0 9 * * *"},"recurrence_label":"Daily 9am"}'
        )

    # Patch the CODEX harness's one-shot — proving the parse ran on codex.
    monkeypatch.setattr(get_harness("codex"), "run_oneshot", fake_oneshot)

    r = await client.post(
        f"/api/agents/{agent['id']}/schedules/from_text",
        json={"text": "do it every morning at 9am", "timezone": "UTC"},
        headers=client.headers,
    )
    assert r.status_code == 201, r.text
    assert seen["model"] == "gpt-5.5"  # the agent's own model, on its own harness


@pytest.mark.asyncio
async def test_schedule_from_text_unknown_agent(client):
    resp = await client.post(
        "/api/agents/nope/schedules/from_text",
        json={"text": "30m check the build"},
        headers=client.headers,
    )
    assert resp.status_code == 404


# --- Archive / restore ---


@pytest.mark.asyncio
async def test_unarchive_restores_an_agent(client):
    a = await _create_agent(client, name="Retired")
    assert (
        await client.post(f"/api/agents/{a['id']}/archive", headers=client.headers)
    ).status_code == 200
    assert [x["id"] for x in (await client.get("/api/agents", headers=client.headers)).json()
            if x["id"] == a["id"]] == []

    # The Archived tab lists it...
    archived = (
        await client.get(
            "/api/agents", params={"include_archived": "true"}, headers=client.headers
        )
    ).json()
    assert any(x["id"] == a["id"] and x["archived"] for x in archived)

    # ...and restores it.
    resp = await client.post(f"/api/agents/{a['id']}/unarchive", headers=client.headers)
    assert resp.status_code == 200
    assert resp.json()["archived"] is False
    live = (await client.get("/api/agents", headers=client.headers)).json()
    assert any(x["id"] == a["id"] for x in live)


@pytest.mark.asyncio
async def test_unarchive_refuses_when_the_name_was_taken(client):
    a = await _create_agent(client, name="Scout")
    await client.post(f"/api/agents/{a['id']}/archive", headers=client.headers)
    # The live-only unique index frees the name while it's archived.
    await _create_agent(client, name="Scout")

    resp = await client.post(f"/api/agents/{a['id']}/unarchive", headers=client.headers)
    assert resp.status_code == 400
    assert "already exists" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_unarchive_unknown_agent_is_404(client):
    resp = await client.post("/api/agents/ghost/unarchive", headers=client.headers)
    assert resp.status_code == 404


# --- Sidebar pins (sidebar-pins.md) ---


async def _live(client) -> list[dict]:
    return (await client.get("/api/agents", headers=client.headers)).json()


def _pinned_ids(agents: list[dict]) -> list[str]:
    """The sidebar as the client draws it: pinned, in pin order."""
    return [a["id"] for a in sorted(
        (a for a in agents if a["pinned"]), key=lambda a: a["pin_order"]
    )]


@pytest.mark.asyncio
async def test_new_agents_are_pinned_at_the_bottom(client):
    default = next(a for a in await _live(client) if a["is_system"])
    first = await _create_agent(client, name="First")
    second = await _create_agent(client, name="Second")
    assert first["pinned"] and second["pinned"]
    assert _pinned_ids(await _live(client)) == [default["id"], first["id"], second["id"]]


@pytest.mark.asyncio
async def test_unpinned_agent_stays_live_and_listed(client):
    a = await _create_agent(client, name="Quiet")
    resp = await client.post(f"/api/agents/{a['id']}/unpin", headers=client.headers)
    assert resp.status_code == 200
    assert resp.json()["pinned"] is False

    live = await _live(client)
    # Still a live agent — the page lists it, sessions can be made under it —
    # just not one of the sidebar's shortcuts.
    assert any(x["id"] == a["id"] and not x["archived"] for x in live)
    assert a["id"] not in _pinned_ids(live)
    resp = await client.post(
        f"/api/agents/{a['id']}/sessions", json={}, headers=client.headers
    )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_repinning_appends_to_the_bottom(client):
    a = await _create_agent(client, name="A")
    b = await _create_agent(client, name="B")
    await client.post(f"/api/agents/{a['id']}/unpin", headers=client.headers)
    resp = await client.post(f"/api/agents/{a['id']}/pin", headers=client.headers)
    assert resp.status_code == 200
    assert _pinned_ids(await _live(client))[-2:] == [b["id"], a["id"]]
    # Pinning something already pinned leaves its place alone.
    await client.post(f"/api/agents/{b['id']}/pin", headers=client.headers)
    assert _pinned_ids(await _live(client))[-2:] == [b["id"], a["id"]]


@pytest.mark.asyncio
async def test_default_agent_cannot_be_unpinned(client):
    default = next(a for a in await _live(client) if a["is_system"])
    resp = await client.post(f"/api/agents/{default['id']}/unpin", headers=client.headers)
    assert resp.status_code == 400
    assert "always pinned" in resp.json()["detail"]
    assert next(a for a in await _live(client) if a["is_system"])["pinned"] is True


@pytest.mark.asyncio
async def test_pin_refuses_archived_and_unknown_agents(client):
    a = await _create_agent(client, name="Shelved")
    await client.post(f"/api/agents/{a['id']}/archive", headers=client.headers)
    resp = await client.post(f"/api/agents/{a['id']}/pin", headers=client.headers)
    assert resp.status_code == 400
    assert "Restore" in resp.json()["detail"]
    assert (
        await client.post("/api/agents/ghost/pin", headers=client.headers)
    ).status_code == 404


@pytest.mark.asyncio
async def test_restoring_an_agent_pins_it(client):
    a = await _create_agent(client, name="Returning")
    await client.post(f"/api/agents/{a['id']}/unpin", headers=client.headers)
    await client.post(f"/api/agents/{a['id']}/archive", headers=client.headers)
    resp = await client.post(f"/api/agents/{a['id']}/unarchive", headers=client.headers)
    assert resp.json()["pinned"] is True
    assert _pinned_ids(await _live(client))[-1] == a["id"]


@pytest.mark.asyncio
async def test_reorder_pins(client):
    default = next(a for a in await _live(client) if a["is_system"])
    a = await _create_agent(client, name="A")
    b = await _create_agent(client, name="B")
    c = await _create_agent(client, name="C")

    resp = await client.put(
        "/api/agents/pin-order",
        json={"ids": [c["id"], default["id"], a["id"], b["id"]]},
        headers=client.headers,
    )
    assert resp.status_code == 200
    # The response is the whole live list, already in the new order.
    assert _pinned_ids(resp.json()) == [c["id"], default["id"], a["id"], b["id"]]
    assert _pinned_ids(await _live(client)) == [c["id"], default["id"], a["id"], b["id"]]


@pytest.mark.asyncio
async def test_reorder_keeps_pins_the_list_did_not_name(client):
    """A tab that last looked before another tab pinned something must not
    drop that pin when it reorders: the unnamed ones follow, in order."""
    default = next(a for a in await _live(client) if a["is_system"])
    a = await _create_agent(client, name="A")
    b = await _create_agent(client, name="B")
    resp = await client.put(
        "/api/agents/pin-order", json={"ids": [b["id"]]}, headers=client.headers
    )
    assert resp.status_code == 200
    assert _pinned_ids(resp.json()) == [b["id"], default["id"], a["id"]]


@pytest.mark.asyncio
async def test_reorder_rejects_unpinned_unknown_and_repeated_ids(client):
    a = await _create_agent(client, name="A")
    b = await _create_agent(client, name="B")
    await client.post(f"/api/agents/{b['id']}/unpin", headers=client.headers)

    for ids in ([a["id"], b["id"]], [a["id"], "ghost"], [a["id"], a["id"]]):
        resp = await client.put(
            "/api/agents/pin-order", json={"ids": ids}, headers=client.headers
        )
        assert resp.status_code == 400, ids


@pytest.mark.asyncio
async def test_agent_changes_are_broadcast(client, monkeypatch):
    """Every open client mirrors the agent list from these events, so a pin
    made in one tab shows in the others (sidebar-pins.md §7)."""
    events: list[dict] = []

    # `**_` so the double keeps matching `_broadcast`, which now takes the
    # frame's owner as a keyword (multi-tenancy.md §7). A stub that does not
    # accept what the real thing is called with is how the Telegram
    # Allow/Deny bug shipped green.
    async def capture(msg, **_):
        events.append(msg)

    monkeypatch.setattr(session_manager, "_broadcast", capture)

    a = await _create_agent(client, name="Loud")
    await client.post(f"/api/agents/{a['id']}/unpin", headers=client.headers)
    await client.patch(
        f"/api/agents/{a['id']}", json={"description": "d"}, headers=client.headers
    )
    await client.post(f"/api/agents/{a['id']}/pin", headers=client.headers)
    await client.post(f"/api/agents/{a['id']}/archive", headers=client.headers)
    await client.post(f"/api/agents/{a['id']}/unarchive", headers=client.headers)

    mine = [(e["type"], e["agent"]["pinned"]) for e in events
            if "agent" in e and e["agent_id"] == a["id"]]
    assert mine == [
        ("agent_created", True),
        ("agent_updated", False),
        ("agent_updated", False),
        ("agent_updated", True),
        ("agent_archived", True),
        ("agent_updated", True),
    ]
    # A failed request broadcasts nothing.
    events.clear()
    default = next(x for x in await _live(client) if x["is_system"])
    await client.post(f"/api/agents/{default['id']}/unpin", headers=client.headers)
    assert [e for e in events if "agent" in e] == []

    b = await _create_agent(client, name="Deletable")
    events.clear()
    assert (
        await client.delete(f"/api/agents/{b['id']}", headers=client.headers)
    ).status_code == 204
    assert [e["type"] for e in events if "agent" in e] == ["agent_deleted"]


@pytest.mark.asyncio
async def test_archive_agent_enforces_user_id_scope(client):
    from server.agent_manager import AgentError

    db = session_manager.db
    user_a = await db.get_user_by_username("agent-owner")
    assert user_a is not None
    user_b, token_b = await create_account(db, username="other-agent-owner")

    agent = await _create_agent(client, name="Scoped Worker")
    mgr = AgentManager(db)

    with pytest.raises(AgentError, match="Agent not found"):
        await mgr.archive_agent(agent["id"], user_id=user_b["id"])
    still_live = await mgr.get_agent(agent["id"], user_id=user_a["id"])
    assert still_live is not None and not still_live["archived"]

    resp = await client.post(
        f"/api/agents/{agent['id']}/archive",
        headers={"Authorization": f"Bearer {token_b}"},
    )
    assert resp.status_code == 404
    still_live = await mgr.get_agent(agent["id"], user_id=user_a["id"])
    assert still_live is not None and not still_live["archived"]

    await mgr.archive_agent(agent["id"], user_id=user_a["id"])
    archived = await mgr.get_agent(agent["id"], user_id=user_a["id"])
    assert archived is not None and archived["archived"]

    # Default user_id=None remains supported for unscoped internal callers.
    internal_agent = await _create_agent(client, name="Internal Worker")
    await mgr.archive_agent(internal_agent["id"])
    archived_internal = await mgr.get_agent(internal_agent["id"], user_id=user_a["id"])
    assert archived_internal is not None and archived_internal["archived"]
