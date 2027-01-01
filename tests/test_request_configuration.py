"""Request defaults are captured together; captured credentials remain revocable."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server import codex_login
from server.agent_manager import AgentManager
from server.codex_login import codex_home_for
from server.database import Database
from server.db.base import DatabaseBusy
from server.db.forks import RestoreTarget
from server.deps import get_session_manager
from server.harness import get_harness
from server.harness.claude_code import ClaudeDriver
from server.harness.model_settings import ModelSettings, effective_settings
from server.routers import agents, credentials, sessions
from server.sessions import SessionManager
from server.sessions import configuration as session_configuration
from tests.accounts import create_account
from tests.browser_restore import restore_session
from tests.harness_profiles import process_profile


@pytest.fixture
async def configuration_host(tmp_path, monkeypatch):
    db = Database(":memory:")
    await db.initialize()
    _, bearer = await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    monkeypatch.setattr(agents, "_manager", AgentManager(db))
    monkeypatch.setattr(credentials, "_db", db)
    app = FastAPI()
    for router in (agents.router, credentials.router, sessions.router):
        app.include_router(router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    effects = tmp_path / "effects.jsonl"
    model = tmp_path / "configuration_model.py"
    model.write_text(
        "import sys\nfrom pathlib import Path\n"
        "with Path(sys.argv[1]).open('a') as out: out.write(sys.argv[2]+'\\n')\n"
        "print('{\"type\":\"turn.completed\",\"usage\":{}}',flush=True)\n"
    )

    def argv(context):
        observed = {"model": context.model, "effort": context.reasoning_effort,
                    "tier": context.service_tier,
                    "credential": Path(context.credential.home_dir).name if context.credential else None}
        return [sys.executable, "-u", str(model), str(effects), json.dumps(observed)], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, binary=sys.executable, build_turn_argv=argv,
        model_settings=lambda credential: ModelSettings(reasoning_efforts=["low", "high"], service_tiers=["default", "fast"]),
    ))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": f"Bearer {bearer}"}) as client:
        credential_ids = []
        for label in ("old", "new"):
            created = await client.post("/api/credentials", json={"backend": "codex", "label": label, "secret": "test-only"})
            assert created.status_code == 201, created.text
            credential_id = created.json()["id"]
            credential_ids.append(credential_id)
            home = Path(codex_home_for(credential_id))
            home.mkdir(parents=True, exist_ok=True)
            (home / "auth.json").write_text("{}")
        created = await client.post("/api/agents", json={
            "name": "Request configuration", "backend": "codex", "model": "agent-old",
            "reasoning_effort": "low", "service_tier": "default", "credential_id": credential_ids[0],
        })
        assert created.status_code == 201, created.text
        agent_id = created.json()["id"]
        session = await manager.create_session(agent_id, "Configuration", str(tmp_path), backend="codex")
        try:
            yield client, manager, session, credential_ids, effects
        finally:
            await manager.drain_turns()
            await manager.stop_all_held_processes()
            await db.close()


@pytest.mark.parametrize("newer_model", [None, "newer-model"])
async def test_delayed_settings_save_cannot_overwrite_a_newer_explicit_save(
    configuration_host, monkeypatch, newer_model,
):
    client, manager, session, _, _ = configuration_host
    url = f"/api/sessions/{session.id}"
    opened = (await client.get(f"{url}/info")).json()
    expected = {
        "expected_backend": opened["backend"],
        "expected_configuration_version": opened["configuration_version"],
    }
    entered, release = asyncio.Event(), asyncio.Event()
    update = manager.update_session_configuration

    async def delay_before_owner(session_id, fields, user_id=None, *, bearer=None):
        if fields.get("model") == "older-model":
            entered.set()
            await release.wait()
        return await update(session_id, fields, user_id, bearer=bearer)

    monkeypatch.setattr(manager, "update_session_configuration", delay_before_owner)
    older = asyncio.create_task(client.patch(url, json=expected | {"model": "older-model", "name": "Obsolete name"}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        newer = await client.patch(url, json=expected | {"model": newer_model})
        assert newer.status_code == 200, newer.text
        assert newer.json()["configuration_version"] == opened["configuration_version"] + 1
    finally:
        release.set()
        rejected = await asyncio.wait_for(older, 2)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == "configuration_version_conflict"
    current = (await client.get(f"{url}/info")).json()
    assert (current["model"], current["name"], current["configuration_version"]) == (
        newer_model, opened["name"], newer.json()["configuration_version"],
    )
    assert manager.db is not None
    stored, = [row for row in await manager.db.load_sessions() if row["id"] == session.id]
    assert stored["model"] == current["model"]
    assert stored["name"] == current["name"]
    assert stored["configuration_version"] == current["configuration_version"]


@pytest.mark.parametrize(("restore_kind", "busy_stage"), [
    ("archive", None), ("worktree", None),
    ("worktree", "settle"), ("released-rewind", "settle"),
    ("worktree", "register"), ("released-rewind", "register"),
])
async def test_restore_registers_the_configuration_after_concurrent_credential_deletion(
    configuration_host, monkeypatch, tmp_path, restore_kind, busy_stage,
):
    client, manager, session, credential_ids, _ = configuration_host
    if restore_kind != "archive":
        directory = tmp_path / "rewind-worktree"
        subprocess.run(["git", "init", "-q", str(directory)], check=True)
        parent = await manager.create_session(session.agent_id, "Bound parent", str(directory), backend="codex")
        await manager.db.append_message(session_id=parent.id, seq=0, role="user", type="text", content="Rewind here")
        session = await manager.fork_session(parent.id, 0)
        assert session.rewind_binding and session.rewind_binding.worktree
    url = f"/api/sessions/{session.id}"
    saved = await client.patch(url, json={
        "expected_backend": "codex", "expected_configuration_version": session.configuration_version,
        "credential_id": credential_ids[0],
    })
    assert saved.status_code == 200, saved.text
    version = saved.json()["configuration_version"]
    archived = await client.post(f"{url}/archive", params={"replace": False})
    assert archived.status_code == 204, archived.text
    entered, release = asyncio.Event(), asyncio.Event()
    load = manager._load_archived_history

    async def pause_after_archive_read(session_id, user_id):
        snapshot = await load(session_id, user_id)
        if not entered.is_set():
            entered.set()
            await release.wait()
        return snapshot

    if busy_stage:
        settle = manager.db.settle_bound_archive_restore
        load_for_restore = manager.db.load_session_for_restore
        settled = False

        def refuse_until_released():
            if not release.is_set():
                entered.set()
                raise DatabaseBusy("Another writer holds the database")

        async def settle_with_busy(session_id, *args, **kwargs):
            nonlocal settled
            if session_id == session.id and busy_stage == "settle":
                refuse_until_released()
            metadata = await settle(session_id, *args, **kwargs)
            if session_id == session.id and metadata is not None:
                settled = True
            return metadata

        async def load_with_busy(session_id, *args):
            if session_id == session.id and settled and busy_stage == "register":
                refuse_until_released()
            return await load_for_restore(session_id, *args)

        monkeypatch.setattr(manager.db, "settle_bound_archive_restore", settle_with_busy)
        monkeypatch.setattr(manager.db, "load_session_for_restore", load_with_busy)
    else:
        monkeypatch.setattr(manager, "_load_archived_history", pause_after_archive_read)
    if restore_kind == "released-rewind":
        # The committed restore marker survived application cleanup and this
        # session is still absent from the live map.
        assert await manager.db.begin_bound_archive_restore(
            session.id, session.fork_metadata, "restoring",
            target=RestoreTarget(session.working_dir, session.user_id, session.agent_id, session.rewind_binding),
            require_current_directory=lambda: None,
        )
        restoring = asyncio.create_task(manager.release_application_writers([session.id], rewind_updates=set()))
    else:
        restoring = asyncio.create_task(restore_session(client, session.id))
    deleting = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        deleting = asyncio.create_task(client.delete(f"/api/credentials/{credential_ids[0]}"))
        completed, _ = await asyncio.wait({deleting}, timeout=2)
        assert deleting in completed, "Credential deletion was blocked by rewind restore retry"
        assert deleting.result().status_code == 204, deleting.result().text
    finally:
        release.set()
        restored = await asyncio.wait_for(restoring, 2)
        if deleting is not None:
            await deleting
    if restore_kind != "released-rewind":
        assert restored.json()["state"] == "finished", restored.text
    live = (await client.get(f"{url}/info")).json()
    assert live["credential_id"] is None
    assert live["configuration_version"] == version + 1
    stale = await client.patch(url, json={
        "expected_backend": "codex", "expected_configuration_version": version, "model": "stale-model",
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "configuration_version_conflict"


async def test_session_settings_rollback_preserves_the_version_and_rename_remains_independent(configuration_host):
    client, manager, session, _, _ = configuration_host
    url = f"/api/sessions/{session.id}"
    opening = (await client.get(f"{url}/info")).json()
    version = opening["configuration_version"]
    patch = {
        "expected_backend": opening["backend"], "expected_configuration_version": version,
        "name": "New name", "model": "new-model",
    }
    async with manager.db.transaction() as tx:
        await tx.execute(
            "CREATE TRIGGER reject_configuration BEFORE UPDATE OF configuration_version ON sessions "
            "BEGIN SELECT RAISE(ABORT, 'settings rolled back'); END"
        )
    refused = await client.patch(url, json=patch)
    assert refused.status_code == 500 and refused.json()["detail"]["code"] == "configuration_not_saved"
    read = (await client.get(f"{url}/info")).json()
    assert (read["name"], read["model"], read["configuration_version"]) == (opening["name"], opening["model"], version)
    renamed = await client.patch(url, json={"name": "Rename only"})
    assert renamed.status_code == 200, renamed.text
    assert (renamed.json()["name"], renamed.json()["configuration_version"]) == ("Rename only", version)
    async with manager.db.transaction() as tx:
        await tx.execute("DROP TRIGGER reject_configuration")
    saved = await client.patch(url, json=patch)
    assert saved.status_code == 200, saved.text
    current = await client.get(f"{url}/info")
    assert (current.json()["name"], current.json()["model"], current.json()["configuration_version"]) == (
        "New name", "new-model", version + 1,
    )


@pytest.mark.parametrize("full_copy", [False, True], ids=["rewind", "copy"])
@pytest.mark.parametrize("insert_first", [False, True], ids=["before-insert", "after-insert"])
async def test_fork_registers_the_committed_credential_binding(
    configuration_host, monkeypatch, tmp_path, full_copy, insert_first,
):
    client, manager, original, credential_ids, _ = configuration_host
    directory = tmp_path / "copy-source"
    directory.mkdir()
    parent = await manager.create_session(original.agent_id, "Parent", str(directory), backend="codex")
    credential_id = credential_ids[1]
    saved = await client.patch(f"/api/sessions/{parent.id}", json={
        "expected_backend": "codex", "expected_configuration_version": 0, "credential_id": credential_id,
    })
    assert saved.status_code == 200, saved.text
    await manager.db.append_message(session_id=parent.id, seq=0, role="user", type="text", content="Fork here")
    insert = manager.db.create_fork_session

    async def delete_binding():
        response = await client.delete(f"/api/credentials/{credential_id}")
        assert response.status_code == 204, response.text

    async def crossed_insert(**fields):
        if not insert_first:
            await delete_binding()
        app_id = await insert(**fields)
        if insert_first:
            await delete_binding()
        return app_id

    monkeypatch.setattr(manager.db, "create_fork_session", crossed_insert)
    fork = await manager.duplicate_session(parent.id) if full_copy else await manager.fork_session(parent.id, 0)
    url = f"/api/sessions/{fork.id}"
    first = (await client.get(f"{url}/info")).json()
    stored, = await manager.db.load_sessions(session_id=fork.id)
    for snapshot in (first, stored):
        assert (snapshot["credential_id"], snapshot["configuration_version"]) == (None, int(insert_first))
    if insert_first:
        stale = await client.patch(url, json={
            "expected_backend": "codex", "expected_configuration_version": 0, "credential_id": credential_id,
        })
        assert stale.status_code == 409 and stale.json()["detail"]["code"] == "configuration_version_conflict"


async def test_settings_storage_busy_keeps_the_owner_and_version(configuration_host, monkeypatch):
    client, manager, session, _, _ = configuration_host
    url = f"/api/sessions/{session.id}"
    owner = manager._session_owner(session)
    patch = {"expected_backend": "codex", "expected_configuration_version": 0, "backend": "codex"}
    target = manager.db.session_has_inputs

    async def unavailable(session_id):
        raise DatabaseBusy("The write lock was unavailable")

    monkeypatch.setattr(manager.db, "session_has_inputs", unavailable)
    refused = await client.patch(url, json=patch)
    assert refused.status_code == 503
    assert manager._session_owner(session) is owner and not owner.failed
    monkeypatch.setattr(manager.db, "session_has_inputs", target)
    saved = await client.patch(url, json=patch)
    assert saved.status_code == 200 and saved.json()["configuration_version"] == 1


async def test_codex_home_cleanup_failure_still_wakes_contexts_after_unbinding(configuration_host, monkeypatch):
    client, manager, session, credential_ids, _ = configuration_host
    credential_id = credential_ids[1]
    url = f"/api/sessions/{session.id}"
    saved = await client.patch(url, json={
        "expected_backend": "codex", "expected_configuration_version": 0, "credential_id": credential_id,
    })
    assert saved.status_code == 200, saved.text
    wake = manager.wake_contexts
    observed = []

    def observe(agent_id, user_id):
        observed.append((manager.configuration_lock.locked(), session.credential_id, session.configuration_version))
        wake(agent_id, user_id)

    async def cleanup_failure(_home):
        raise OSError("Home removal refused")

    monkeypatch.setattr(manager, "wake_contexts", observe)
    with monkeypatch.context() as failure:
        failure.setattr(codex_login, "_remove_owned_home", cleanup_failure)
        with pytest.raises(OSError, match="Home removal refused"):
            await client.delete(f"/api/credentials/{credential_id}")
    # Finish the original cleanup for the fixture even if the assertion fails.
    wakes_before_retry = observed.copy()
    assert (await client.delete(f"/api/credentials/{credential_id}")).status_code == 204
    assert wakes_before_retry == observed == [(False, None, 2)]


async def test_request_captures_session_and_agent_after_coordinated_updates(configuration_host, monkeypatch):
    client, manager, session, credential_ids, effects = configuration_host
    url = f"/api/sessions/{session.id}"
    response = await client.patch(url, json={
        "expected_backend": "codex", "expected_configuration_version": session.configuration_version,
        "model": "session-old",
    })
    assert response.status_code == 200, response.text
    expected_version = response.json()["configuration_version"]
    draft = {"expected_backend": "codex", "expected_configuration_version": expected_version, "model": "session-new"}
    entered, release = asyncio.Event(), asyncio.Event()
    validate = session_configuration.validate_session_settings

    async def hold_validation(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await validate(*args, **kwargs)

    monkeypatch.setattr(session_configuration, "validate_session_settings", hold_validation)
    session_update = asyncio.create_task(client.patch(url, json=draft))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        agent_update = await asyncio.wait_for(client.patch(f"/api/agents/{session.agent_id}", json={
            "reasoning_effort": "high", "service_tier": "fast", "credential_id": credential_ids[1],
        }), 3)
        assert agent_update.status_code == 200, agent_update.text
        receipt = await asyncio.wait_for(manager.start_message(session.id, "Use only committed settings"), 3)
        assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"
    finally:
        release.set()
        rejected = await asyncio.wait_for(session_update, 3)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == "configuration_version_conflict"
    current = (await client.get(f"{url}/info")).json()
    assert (current["model"], current["configuration_version"]) == ("session-old", expected_version)
    confirmed = await client.patch(url, json=draft)
    assert confirmed.status_code == 200, confirmed.text

    receipt = await manager.start_message(session.id, "Use a consistent configuration")
    assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"
    assert [json.loads(line) for line in effects.read_text().splitlines()] == [
        {"model": "session-old", "effort": "high", "tier": "fast", "credential": credential_ids[1]},
        {"model": "session-new", "effort": "high", "tier": "fast", "credential": credential_ids[1]},
    ]


async def test_agent_archive_interrupts_an_admitted_turn_during_configuration_capture(configuration_host, monkeypatch):
    _client, manager, session, _credential_ids, effects = configuration_host
    reading, release_read = asyncio.Event(), asyncio.Event()
    closing, release_archive = asyncio.Event(), asyncio.Event()
    preparing, release_preparation = asyncio.Event(), asyncio.Event()
    capture = manager.db.capture_run_agent
    resolve = manager._resolve_credential
    evict = manager.evict_agent_sessions
    await_execution = manager.await_session_execution

    async def hold_agent_read(tools):
        agent = await capture(tools)
        reading.set()
        await release_read.wait()
        return agent

    async def hold_archive(agent_id):
        closing.set()
        await release_archive.wait()
        await evict(agent_id)

    async def hold_preparation(*args):
        preparing.set()
        await release_preparation.wait()
        return await resolve(*args)

    async def allow_preparation_to_unwind(session_id, **kwargs):
        # Archiving joins the execution only after the Owner has selected interruption.
        if session_id == session.id:
            release_preparation.set()
        return await await_execution(session_id, **kwargs)

    monkeypatch.setattr(manager.db, "capture_run_agent", hold_agent_read)
    monkeypatch.setattr(manager, "evict_agent_sessions", hold_archive)
    monkeypatch.setattr(manager, "_resolve_credential", hold_preparation)
    monkeypatch.setattr(manager, "await_session_execution", allow_preparation_to_unwind)
    receipt = await manager.start_message(session.id, "Archive while preparing this request")
    completion = asyncio.create_task(receipt.wait())
    next_preparation = asyncio.create_task(preparing.wait())
    archive = None
    try:
        await asyncio.wait_for(reading.wait(), 3)
        archive = asyncio.create_task(manager.archive_agent(session.agent_id))
        await asyncio.wait_for(closing.wait(), 3)
        release_read.set()
        done, _ = await asyncio.wait({completion, next_preparation}, timeout=3, return_when=asyncio.FIRST_COMPLETED)
        assert done, "configuration capture did not continue after Agent admission was closed"
        release_archive.set()
        result = await asyncio.wait_for(completion, 3)
        assert result.outcome.status == "interrupted", result.outcome
        assert not effects.exists()
    finally:
        release_read.set()
        release_archive.set()
        release_preparation.set()
        next_preparation.cancel()
        await asyncio.gather(next_preparation, return_exceptions=True)
        if archive is not None:
            await archive


async def test_default_save_operation_waits_for_the_configuration_capture_boundary(configuration_host, monkeypatch):
    _client, manager, session, _credential_ids, _effects = configuration_host
    saving = asyncio.Event()
    lock = manager.configuration_lock
    acquire = lock.acquire

    async def observe_acquire():
        saving.set()
        return await acquire()

    async with lock:
        monkeypatch.setattr(lock, "acquire", observe_acquire)
        operation = asyncio.create_task(AgentManager(manager.db).update_agent(session.agent_id, model="saved-together"))
        await asyncio.wait_for(saving.wait(), 1)
        # Observe the public saved definition while capture owns the boundary.
        assert not operation.done()
        assert (await manager.db.get_agent(session.agent_id))["model"] == "agent-old"
    assert (await operation)["model"] == "saved-together"


async def test_default_changes_after_capture_do_not_change_retry_configuration(configuration_host, tmp_path, monkeypatch):
    from server.config import settings

    client, manager, session, credential_ids, effects = configuration_host
    monkeypatch.setattr(settings, "turn_idle_max_retries", 0)
    monkeypatch.setattr(manager, "_TRANSIENT_RETRY_BASE_DELAY", 0)
    script = tmp_path / "configuration_model.py"
    defaults_saved = tmp_path / "defaults-saved"
    script.write_text(
        "import sys,time\nfrom pathlib import Path\n"
        "path=Path(sys.argv[1])\n"
        "with path.open('a') as out: out.write(sys.argv[2]+'\\n')\n"
        "print('{\"type\":\"thread.started\",\"thread_id\":\"captured-thread\"}',flush=True)\n"
        "if len(path.read_text().splitlines()) == 1:\n"
        " print('{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\",\"text\":\"Partial work\"}}',flush=True)\n"
        f" while not Path({str(defaults_saved)!r}).exists(): time.sleep(.005)\n"
        " print('{\"type\":\"turn.failed\",\"error\":{\"message\":\"server overloaded\",\"code\":\"server_overloaded\"}}',flush=True)\n"
        "else: print('{\"type\":\"turn.completed\",\"usage\":{}}',flush=True)\n"
    )
    changed = asyncio.Event()

    async def change_defaults(event):
        if event.get("type") == "assistant_text" and not changed.is_set():
            changed.set()
            response = await client.patch(f"/api/agents/{session.agent_id}", json={
                "model": "agent-new", "reasoning_effort": "high", "service_tier": "fast", "credential_id": credential_ids[1],
            })
            assert response.status_code == 200, response.text
            defaults_saved.touch()

    manager.on_broadcast("change-before-retry", change_defaults)
    try:
        receipt = await manager.start_message(session.id, "Keep this request's captured configuration")
        result = await asyncio.wait_for(receipt.wait(), 5)
        assert result.outcome.status == "success" and changed.is_set()
        assert result.outcome.recovery["transient"] == 1
        assert [json.loads(line) for line in effects.read_text().splitlines()] == [
            {"model": "agent-old", "effort": "low", "tier": "default", "credential": credential_ids[0]},
            {"model": "agent-old", "effort": "low", "tier": "default", "credential": credential_ids[0]},
        ]
    finally:
        manager.remove_broadcast("change-before-retry")


@pytest.mark.parametrize("change_agent", [False, True])
async def test_default_updates_after_capture_apply_to_the_queued_request(configuration_host, monkeypatch, change_agent):
    client, manager, session, credential_ids, effects = configuration_host
    captured, release = asyncio.Event(), asyncio.Event()
    resolve = manager._resolve_credential
    url = f"/api/sessions/{session.id}"
    version = (await client.get(f"{url}/info")).json()["configuration_version"]
    versions = []

    async def hold_assembly(configured, agent, harness):
        captured.set()
        await release.wait()
        versions.append(configured.configuration_version)
        return await resolve(configured, agent, harness)

    monkeypatch.setattr(manager, "_resolve_credential", hold_assembly)
    first = await manager.start_message(session.id, "Keep the original request's defaults")
    try:
        await asyncio.wait_for(captured.wait(), 3)
        second = await manager.start_message(session.id, "Use the new defaults")
        controls = {"reasoning_effort": "high", "service_tier": "fast", "credential_id": credential_ids[1]}
        updated = await client.patch(url, json={
            "expected_backend": "codex", "expected_configuration_version": version, "model": "session-new",
            **({} if change_agent else controls),
        })
        assert updated.status_code == 200, updated.text
        assert updated.json()["configuration_version"] == version + 1
        if change_agent:
            updated = await client.patch(f"/api/agents/{session.agent_id}", json={"model": "agent-new", **controls})
            assert updated.status_code == 200, updated.text
        release.set()
        assert (await asyncio.wait_for(first.wait(), 5)).outcome.status == "success"
        assert (await asyncio.wait_for(second.wait(), 5)).outcome.status == "success"
        assert versions == [version, version + 1]
        assert [json.loads(line) for line in effects.read_text().splitlines()] == [
            {"model": "agent-old", "effort": "low", "tier": "default", "credential": credential_ids[0]},
            {"model": "session-new", "effort": "high", "tier": "fast", "credential": credential_ids[1]},
        ]
    finally:
        release.set()


@pytest.mark.parametrize("revocation", ["delete", "needs_reconnect"])
async def test_captured_credential_is_rechecked_before_os_spawn(configuration_host, monkeypatch, revocation):
    client, manager, session, credential_ids, effects = configuration_host
    authorized, release = asyncio.Event(), asyncio.Event()
    harness = get_harness("codex")
    create = harness.create_run

    def gate_authorization(config):
        check = config.authorize_spawn

        async def authorize():
            authorized.set()
            await release.wait()
            await check()

        return create(replace(config, authorize_spawn=authorize))

    monkeypatch.setattr(harness, "create_run", gate_authorization)
    receipt = await manager.start_message(session.id, "Do not use a revoked credential")
    try:
        await asyncio.wait_for(authorized.wait(), 3)
        if revocation == "delete":
            deleted = await client.delete(f"/api/credentials/{credential_ids[0]}")
            assert deleted.status_code == 204, deleted.text
        else:
            await manager.db.update_credential(credential_ids[0], needs_reconnect=True, status="needs_reconnect")
        release.set()
        completion = await asyncio.wait_for(receipt.wait(), 5)
        assert completion.outcome.status == "failed"
        assert "credential" in completion.outcome.message.lower()
        assert not effects.exists()
        detail = await client.get(f"/api/sessions/{session.id}")
        assert any(row["role"] == "user" and row["content"] == "Do not use a revoked credential"
                   for row in detail.json()["messages"])
    finally:
        release.set()


async def test_credential_deleted_after_spawn_cannot_receive_initial_input(configuration_host, tmp_path, monkeypatch):
    client, manager, session, credential_ids, effects = configuration_host
    born, release = asyncio.Event(), asyncio.Event()
    model = tmp_path / "stdin_model.py"
    model.write_text(
        "import sys\nfrom pathlib import Path\n"
        "line=sys.stdin.readline()\n"
        "if line:\n Path(sys.argv[1]).write_text(line)\n"
        "print('{\"type\":\"turn.completed\",\"usage\":{}}',flush=True)\n"
    )
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, new_driver=ClaudeDriver, can_steer=True, reusable=True,
        build_turn_argv=lambda context: ([sys.executable, "-u", str(model), str(effects)], {"cwd": context.working_dir}),
    ))
    spawn = asyncio.create_subprocess_exec
    processes = []

    async def hold_spawn(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        if str(model) in args:
            processes.append(process)
            born.set()
            await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", hold_spawn)
    receipt = await manager.start_message(session.id, "Keep this input from a revoked process")
    try:
        await asyncio.wait_for(born.wait(), 3)
        assert len(processes) == 1 and processes[0].returncode is None
        deleted = await client.delete(f"/api/credentials/{credential_ids[0]}")
        assert deleted.status_code == 204, deleted.text
        release.set()
        completion = await asyncio.wait_for(receipt.wait(), 5)
        assert completion.outcome.status == "failed"
        assert "credential" in completion.outcome.message.lower()
        assert not effects.exists()
        assert await asyncio.wait_for(processes[0].wait(), 3) == 0
    finally:
        release.set()


async def test_failed_credential_delete_does_not_unbind_session_defaults(configuration_host):
    client, manager, session, credential_ids, _effects = configuration_host
    patched = await client.patch(f"/api/sessions/{session.id}", json={"expected_backend": "codex", "expected_configuration_version": session.configuration_version, "credential_id": credential_ids[0]})
    assert patched.status_code == 200, patched.text
    async with manager.db.transaction(write=True) as tx:
        await tx.execute("CREATE TRIGGER reject_delete BEFORE DELETE ON backend_credentials "
                         "BEGIN SELECT RAISE(ABORT, 'credential delete rejected'); END")
    with pytest.raises(sqlite3.IntegrityError, match="credential delete rejected"):
        await client.delete(f"/api/credentials/{credential_ids[0]}")
    detail = await client.get(f"/api/sessions/{session.id}")
    assert detail.json()["credential_id"] == credential_ids[0]
    assert detail.json()["configuration_version"] == patched.json()["configuration_version"]
    assert (await manager.db.get_credential(credential_ids[0])) is not None
    stored, = await manager.db.load_sessions(session_id=session.id)
    assert (stored["credential_id"], stored["configuration_version"]) == (
        credential_ids[0], patched.json()["configuration_version"],
    )


async def test_backend_default_update_keeps_current_session_backend_and_changes_new_sessions(configuration_host, monkeypatch):
    client, manager, session, credential_ids, effects = configuration_host
    captured, release = asyncio.Event(), asyncio.Event()
    resolve = manager._resolve_credential

    async def hold_assembly(*args):
        captured.set()
        await release.wait()
        return await resolve(*args)

    monkeypatch.setattr(manager, "_resolve_credential", hold_assembly)
    receipt = await manager.start_message(session.id, "Keep the current backend")
    try:
        await asyncio.wait_for(captured.wait(), 3)
        patched = await client.patch(f"/api/agents/{session.agent_id}", json={
            "backend": "claude-code", "credential_id": None,
            "model": None, "reasoning_effort": None, "service_tier": None,
        })
        assert patched.status_code == 200, patched.text
        created = await client.post("/api/sessions", json={"agent_id": session.agent_id, "name": "New backend default"})
        assert created.status_code == 201, created.text
        assert created.json()["backend"] == "claude-code"
        release.set()
        assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"
        assert json.loads(effects.read_text())["credential"] == credential_ids[0]
        detail = await client.get(f"/api/sessions/{session.id}")
        assert detail.json()["backend"] == "codex"
    finally:
        release.set()


@pytest.mark.parametrize('setting', ['credential', 'tool_policy'])
async def test_backend_default_change_preserves_old_session_and_explains_its_inherited_failure(
    configuration_host, setting,
):
    client, manager, session, credential_ids, effects = configuration_host
    candidate = {'backend': 'claude-code', 'credential_id': None, 'model': 'new-default-model',
                 'reasoning_effort': 'low', 'service_tier': None}
    if setting == 'credential':
        credential = await client.post('/api/credentials', json={
            'backend': 'claude-code', 'label': 'New backend credential', 'secret': 'test-only',
        })
        assert credential.status_code == 201, credential.text
        candidate['credential_id'] = credential.json()['id']
    else:
        candidate['tool_deny'] = 'Write'
    agent_path = f'/api/agents/{session.agent_id}'
    saved = await client.patch(agent_path, json=candidate)
    assert saved.status_code == 200, saved.text
    fresh = await client.post('/api/sessions', json={'agent_id': session.agent_id})
    assert fresh.status_code == 201 and fresh.json()['backend'] == 'claude-code'
    receipt = await manager.start_message(session.id, 'Keep the old backend and check its actual configuration')
    failed = await asyncio.wait_for(receipt.wait(), 5)
    assert failed.outcome.status == 'failed' and not effects.exists()
    assert 'codex' in failed.outcome.message
    assert ('credential_id' if setting == 'credential' else 'tool_deny') in failed.outcome.message
    if setting == 'credential':
        assert 'Agent default' in failed.outcome.message
        assert 'Choose a compatible credential' in failed.outcome.message
        repaired = await client.patch(f'/api/sessions/{session.id}', json={"expected_backend": "codex", "expected_configuration_version": session.configuration_version, 'credential_id': credential_ids[0]})
    else:
        assert 'Agent settings' in failed.outcome.message
        repaired = await client.patch(agent_path, json={'tool_deny': ''})
    assert repaired.status_code == 200, repaired.text
    receipt = await manager.start_message(session.id, 'Continue this same conversation after correction')
    completion = await asyncio.wait_for(receipt.wait(), 5)
    assert completion.outcome.status == 'success', completion.outcome.message
    detail = (await client.get(f'/api/sessions/{session.id}')).json()
    assert detail['backend'] == 'codex'
    assert [m['content'] for m in detail['messages'] if m['role'] == 'user'] == [
        'Keep the old backend and check its actual configuration', 'Continue this same conversation after correction',
    ]
    assert json.loads(effects.read_text())['credential'] == (credential_ids[0] if setting == 'credential' else None)


async def test_old_session_repairs_inherited_credential_and_effort_as_one_atomic_candidate(configuration_host):
    client, manager, session, credential_ids, effects = configuration_host
    credential = await client.post('/api/credentials', json={
        'backend': 'claude-code', 'label': 'New Claude default', 'secret': 'test-only',
    })
    assert credential.status_code == 201, credential.text
    saved = await client.patch(f'/api/agents/{session.agent_id}', json={
        'backend': 'claude-code', 'model': 'new-default-model', 'reasoning_effort': 'max',
        'service_tier': None, 'credential_id': credential.json()['id'],
    })
    assert saved.status_code == 200, saved.text
    path = f'/api/sessions/{session.id}'
    before = (await client.get(path)).json()
    rejected = await client.patch(path, json={"expected_backend": "codex", "expected_configuration_version": session.configuration_version, 'credential_id': credential_ids[0]})
    assert rejected.status_code == 400 and 'reasoning_effort' in rejected.json()['detail']
    rejected = await client.patch(path, json={"expected_backend": "codex", "expected_configuration_version": session.configuration_version, 'reasoning_effort': 'low'})
    assert rejected.status_code == 400 and 'Credential backend' in rejected.json()['detail']
    rejected = await client.patch(path, json={"expected_backend": "codex", "expected_configuration_version": session.configuration_version, 'credential_id': credential_ids[0], 'reasoning_effort': 'max'})
    assert rejected.status_code == 400 and 'reasoning_effort' in rejected.json()['detail']
    unchanged = (await client.get(path)).json()
    for field in ('credential_id', 'reasoning_effort', 'model', 'backend', 'claude_session_id', 'messages'):
        assert unchanged[field] == before[field]
    corrected = await client.patch(path, json={"expected_backend": "codex", "expected_configuration_version": session.configuration_version, 'credential_id': credential_ids[0], 'reasoning_effort': 'low'})
    assert corrected.status_code == 200, corrected.text
    receipt = await manager.start_message(session.id, 'Continue the same history after the combined correction')
    completion = await asyncio.wait_for(receipt.wait(), 5)
    assert completion.outcome.status == 'success', completion.outcome.message
    assert manager.get_session(session.id).backend == 'codex'
    assert json.loads(effects.read_text()) == {
        'model': 'new-default-model', 'effort': 'low', 'tier': None, 'credential': credential_ids[0],
    }


async def test_empty_session_switches_engine_atomically_and_refuses_an_old_settings_dialog(configuration_host):
    client, _manager, session, credential_ids, _effects = configuration_host
    path = f"/api/sessions/{session.id}"
    version = session.configuration_version
    incomplete = await client.patch(path, json={"expected_backend": "codex", "expected_configuration_version": version, "backend": "claude-code"})
    assert incomplete.status_code == 400, incomplete.text
    rejected = await client.patch(path, json={
        "expected_backend": "codex", "expected_configuration_version": version, "backend": "claude-code", "credential_id": credential_ids[0],
        "model": None, "reasoning_effort": None, "service_tier": None,
    })
    assert rejected.status_code == 400, rejected.text
    unchanged = await client.get(path)
    assert unchanged.json()["backend"] == "codex"

    switched = await client.patch(path, json={
        "expected_backend": "codex", "expected_configuration_version": version, "backend": "claude-code",
        "credential_id": None, "model": "sonnet", "reasoning_effort": "low", "service_tier": None,
    })
    assert switched.status_code == 200, switched.text
    assert switched.json()["id"] == session.id
    assert switched.json()["backend"] == "claude-code"
    assert switched.json()["defaults_source"] == "backend"

    missing = await client.patch(path, json={"model": "gpt-6.2-sol"})
    assert missing.status_code == 428, missing.text
    legacy = await client.patch(path, json={"expected_backend": "claude-code", "model": "legacy"})
    assert legacy.status_code == 428, legacy.text
    stale = await client.patch(path, json={"expected_backend": "codex", "expected_configuration_version": version, "model": "gpt-6.2-sol"})
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "configuration_version_conflict"
    current = (await client.get(path)).json()
    assert current["model"] == "sonnet"
    assert current["configuration_version"] == version + 1


async def test_browser_submission_admits_only_the_observed_engine_and_repeats_existing_receipts(configuration_host):
    client, manager, original, _credential_ids, _effects = configuration_host
    created = await client.post("/api/sessions", json={
        "agent_id": original.agent_id, "backend": "claude-code", "working_dir": original.working_dir,
    })
    assert created.status_code == 201, created.text
    path = f"/api/sessions/{created.json()['id']}"
    cleared = dict.fromkeys(("model", "reasoning_effort", "service_tier", "credential_id"))
    changed = await client.patch(path, json={"expected_backend": "claude-code",
        "expected_configuration_version": created.json()["configuration_version"], "backend": "codex", **cleared})
    assert changed.status_code == 200, changed.text
    body = {"client_request_id": "first-input", "content": "Run once on the engine shown"}
    for fields in ({}, {"expected_backend": "claude-code"}):
        reply = await client.post(f"{path}/submissions", json={**body, **fields})
        assert reply.json()["accepted"] is False and reply.json()["code"] == "engine_changed"
    assert (await client.get(path)).json()["has_inputs"] is False
    admitted = await client.post(f"{path}/submissions", json={**body, "expected_backend": "codex"})
    assert admitted.json()["accepted"] is True, admitted.text
    for fields in ({}, {"expected_backend": "claude-code"}):
        repeated = await client.post(f"{path}/submissions", json={**body, **fields})
        assert repeated.json()["request_id"] == admitted.json()["request_id"]
    rejected = await client.patch(path, json={"expected_backend": "codex",
        "expected_configuration_version": changed.json()["configuration_version"], "backend": "claude-code", **cleared})
    assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "conversation_started"
    assert (await client.get(path)).json()["has_inputs"] is True
    await manager.drain_turns()


@pytest.mark.parametrize("legacy", [False, True])
async def test_settings_response_retains_admitted_input_before_any_messages(configuration_host, legacy):
    client, manager, session, _credential_ids, _effects = configuration_host
    if legacy:
        async with manager.db.transaction(write=True) as tx:
            await tx.execute("INSERT INTO client_submissions (session_id,client_id,payload_sha256,request_id,receipt) "
                             "VALUES (?, 'legacy-client', 'digest', 'legacy-request', ?)",
                             (session.id, json.dumps({"accepted": True})))
    else:
        await manager.db.admit_client_submission(
            session.id, "pending-client", "digest", "pending-request",
            payload={"content": "Queued input", "attachment_ids": [], "attachments": [], "wiki_mode": None},
            receipt={"accepted": True, "disposition": "accepted"},
        )
    settings = await client.patch(f"/api/sessions/{session.id}", json={"expected_backend": "codex", "expected_configuration_version": session.configuration_version, "reasoning_effort": "high"})
    assert settings.status_code == 200, settings.text
    assert settings.json()["has_inputs"] is True and settings.json()["message_count"] == 0
    detail = await client.get(f"/api/sessions/{session.id}")
    assert detail.json()["has_inputs"] is True and detail.json()["message_count"] == 0
    rows = (await client.get("/api/sessions")).json()
    listed = next(row for row in rows if row["id"] == session.id)
    assert listed["has_inputs"] is True and listed["message_count"] == 0
    rows = (await client.get(f"/api/agents/{session.agent_id}/sessions")).json()
    listed = next(row for row in rows if row["id"] == session.id)
    assert listed["has_inputs"] is True and listed["message_count"] == 0


async def test_restore_broadcast_retains_admitted_input_before_any_messages(configuration_host):
    _client, manager, session, _credential_ids, _effects = configuration_host
    await manager.db.admit_client_submission(
        session.id, "pending-client", "digest", "pending-request",
        payload={"content": "Queued input", "attachment_ids": [], "attachments": [], "wiki_mode": None},
        receipt={"accepted": True, "disposition": "accepted"},
    )
    await manager.archive_session(session.id, replace=False)
    archived = await manager.load_archived_session_info(session.id, session.user_id)
    assert archived is not None and archived.has_inputs and archived.message_count == 0
    events = []

    async def observe(event):
        if event["type"] == "session_unarchived":
            events.append(event["session"])

    manager.on_broadcast("restore-summary", observe)
    await manager.unarchive_session(session.id, session.user_id)
    assert len(events) == 1
    assert events[0]["has_inputs"] is True and events[0]["message_count"] == 0


async def test_each_switch_returns_its_own_committed_settings(configuration_host, monkeypatch):
    client, manager, session, _credential_ids, _effects = configuration_host
    save = manager.update_session_configuration
    first_committed, send_first = asyncio.Event(), asyncio.Event()

    async def delay_first_response(sid, fields, user_id, *, bearer=None):
        saved = await save(sid, fields, user_id, bearer=bearer)
        if fields.get("backend") == "claude-code":
            first_committed.set()
            await send_first.wait()
        return saved

    monkeypatch.setattr(manager, "update_session_configuration", delay_first_response)
    path = f"/api/sessions/{session.id}"
    controls = {"reasoning_effort": None, "service_tier": None, "credential_id": None}
    first = asyncio.create_task(client.patch(path, json={
        **controls, "expected_backend": "codex", "expected_configuration_version": session.configuration_version, "backend": "claude-code", "model": "sonnet",
    }))
    try:
        await asyncio.wait_for(first_committed.wait(), 2)
        second = await client.patch(path, json={
            **controls, "expected_backend": "claude-code", "expected_configuration_version": session.configuration_version, "backend": "codex", "model": "model-two",
        })
    finally:
        send_first.set()
        original = await asyncio.wait_for(first, 2)
    assert original.status_code == second.status_code == 200
    assert (original.json()["backend"], original.json()["model"]) == ("claude-code", "sonnet")
    assert (second.json()["backend"], second.json()["model"]) == ("codex", "model-two")


async def test_cross_engine_settings_keep_unenforceable_agent_policy_from_saving(configuration_host):
    client, manager, original, _credential_ids, _effects = configuration_host
    await manager.db.update_agent(original.agent_id, backend="claude-code", tool_deny="Write",
                                  credential_id=None, reasoning_effort=None, service_tier=None)
    create_path = f"/api/agents/{original.agent_id}/sessions"
    created = await client.post(create_path, json={"working_dir": original.working_dir})
    assert created.status_code == 201, created.text
    path = f"/api/sessions/{created.json()['id']}"
    target = {"backend": "codex", "model": None, "reasoning_effort": None, "service_tier": None, "credential_id": None}
    patch = await client.patch(path, json={"expected_backend": "claude-code",
        "expected_configuration_version": created.json()["configuration_version"], **target})
    assert patch.status_code == 400 and "tool_deny" in patch.json()["detail"]
    assert (await client.get(path)).json()["backend"] == "claude-code"
    posted = await client.post(create_path, json={"working_dir": original.working_dir, **target})
    assert posted.status_code == 400 and "tool_deny" in posted.json()["detail"]
    imported = await client.post("/api/sessions/import", json={"agent_id": original.agent_id, **target})
    assert (imported.status_code, imported.json()) == (posted.status_code, posted.json())
    assert (await manager.db.get_agent(original.agent_id))["tool_deny"] == "Write"


@pytest.mark.parametrize(
    ("backend", "source", "model", "effort", "tier"),
    [("codex", "agent", "agent-old", "low", "default"), ("claude-code", "backend", None, None, None)],
)
async def test_new_import_and_creation_reload_with_the_same_configuration(
    configuration_host, backend, source, model, effort, tier,
):
    client, manager, original, credential_ids, _effects = configuration_host
    create_path = f"/api/agents/{original.agent_id}/sessions"
    fields = {"backend": backend, "working_dir": original.working_dir}
    created = await client.post(create_path, json=fields)
    imported = await client.post("/api/sessions/import", json={
        **fields, "agent_id": original.agent_id,
        "messages": [{"type": "text", "role": "user", "content": "Previous input"}],
    })
    assert created.status_code == 201, created.text
    assert imported.status_code == 201, imported.text

    reloaded = SessionManager()
    await reloaded.initialize(manager.db)
    for response in (created, imported):
        info = response.json()
        session = reloaded.get_session(info["id"], original.user_id)
        captured, defaults = await reloaded.capture_request_configuration(session)
        assert (info["backend"], info["defaults_source"]) == (captured.backend, captured.defaults_source) == (backend, source)
        assert (captured.model, captured.reasoning_effort, captured.service_tier, captured.credential_id) == (None,) * 4
        assert effective_settings(captured, defaults) == {
            "model": model, "reasoning_effort": effort, "service_tier": tier,
            "credential_id": credential_ids[0] if source == "agent" else None,
        }


async def test_import_and_creation_apply_the_same_explicit_credential_rules(configuration_host):
    client, manager, original, credential_ids, _effects = configuration_host
    other, _ = await create_account(manager.db, username="other-credential-owner")
    for credential_id, owner in (("owned-claude", original.user_id), ("foreign-claude", other["id"])):
        await manager.db.save_credential(
            credential_id, "claude-code", "Test binding", "api_key", "test-only",
            "2026-11-17T00:00:00+00:00", user_id=owner,
        )

    payload = {"agent_id": original.agent_id, "backend": "claude-code", "working_dir": original.working_dir}
    for credential_id, status in (("owned-claude", 201), (credential_ids[0], 400), ("foreign-claude", 404)):
        fields = {**payload, "credential_id": credential_id}
        before = {row["id"] for row in await manager.db.load_sessions()}
        created = await client.post("/api/sessions", json=fields)
        imported = await client.post("/api/sessions/import", json=fields)
        assert created.status_code == imported.status_code == status, (created.text, imported.text)
        if status != 201:
            assert imported.json() == created.json()
            assert {row["id"] for row in await manager.db.load_sessions()} == before
            continue

        reloaded = SessionManager()
        await reloaded.initialize(manager.db)
        for response in (created, imported):
            saved = reloaded.get_session(response.json()["id"], original.user_id)
            assert saved.defaults_source == "backend" and saved.credential_id == credential_id
            captured, agent = await reloaded.capture_request_configuration(saved)
            assert effective_settings(captured, agent)["credential_id"] == credential_id


async def test_import_uses_one_configuration_until_history_commit(configuration_host, monkeypatch):
    client, manager, original, _credential_ids, _effects = configuration_host
    db = manager.db
    for credential_id in ("inherited-claude", "explicit-claude"):
        await db.save_credential(
            credential_id, "claude-code", "Test binding", "api_key", "test-only",
            "2026-11-17T00:00:00+00:00", user_id=original.user_id,
        )
    agent_path = f"/api/agents/{original.agent_id}"
    configured = await client.patch(agent_path, json={
        "backend": "claude-code", "model": "sonnet", "reasoning_effort": None, "service_tier": None,
        "credential_id": "inherited-claude", "tool_deny": "Write",
    })
    assert configured.status_code == 200, configured.text

    installing, release = asyncio.Event(), asyncio.Event()
    install = db.install_session_history

    async def hold_install(record, rows):
        installing.set()
        await release.wait()
        await install(record, rows)
        saved = next(row for row in await db.load_sessions() if row["id"] == record["id"])
        defaults = await db.get_agent(original.agent_id, original.user_id)
        assert (saved["backend"], saved["defaults_source"], saved["credential_id"]) == (
            "claude-code", "agent", "explicit-claude",
        )
        assert (saved["model"], saved["reasoning_effort"], saved["service_tier"]) == (None, None, None)
        assert effective_settings(saved, defaults) == {
            "model": "sonnet", "reasoning_effort": None, "service_tier": None, "credential_id": "explicit-claude",
        }
        assert defaults["tool_deny"] == "Write"
        assert await db.get_credential("explicit-claude", original.user_id) is not None
        assert [message["content"] for message in await db.load_messages(record["id"])] == ["Previous input"]

    monkeypatch.setattr(db, "install_session_history", hold_install)
    payload = {
        "agent_id": original.agent_id, "backend": "claude-code", "credential_id": "explicit-claude",
        "working_dir": original.working_dir,
        "messages": [{"type": "text", "role": "user", "content": "Previous input"}],
    }
    importing = asyncio.create_task(client.post("/api/sessions/import", json=payload))
    updates = []
    try:
        await asyncio.wait_for(installing.wait(), 3)

        waiting = asyncio.Queue()
        acquire = manager.configuration_lock.acquire

        async def observe_acquire():
            waiting.put_nowait(None)
            return await acquire()

        monkeypatch.setattr(manager.configuration_lock, "acquire", observe_acquire)
        updates.append(asyncio.create_task(client.patch(agent_path, json={"model": "opus", "tool_deny": "Edit"})))
        await asyncio.wait_for(waiting.get(), 3)
        updates.append(asyncio.create_task(client.delete("/api/credentials/explicit-claude")))
        await asyncio.wait_for(waiting.get(), 3)
        assert all(not update.done() for update in updates)
        release.set()
        imported, changed, revoked = await asyncio.wait_for(asyncio.gather(importing, *updates), 3)
    finally:
        release.set()
        await asyncio.gather(importing, *updates, return_exceptions=True)

    assert (imported.status_code, changed.status_code, revoked.status_code) == (201, 200, 204)
    detail = imported.json()
    assert detail["credential_id"] == "explicit-claude" and detail["defaults_source"] == "agent"
    assert [message["content"] for message in detail["messages"]] == ["Previous input"]
    live = manager.get_session(detail["id"], original.user_id)
    captured, defaults = await manager.capture_request_configuration(live)
    assert captured.credential_id is None
    assert effective_settings(captured, defaults) == {
        "model": "opus", "reasoning_effort": None, "service_tier": None, "credential_id": "inherited-claude",
    }
    assert defaults["tool_deny"] == "Edit"
    restored = next(row for row in await db.load_sessions() if row["id"] == detail["id"])
    assert restored["credential_id"] is None and restored["defaults_source"] == "agent"
    assert (await client.post("/api/sessions/import", json=payload)).status_code == 404


async def test_alternate_engine_creation_and_credential_deletion_share_a_commit_boundary(configuration_host, monkeypatch):
    client, manager, original, _credential_ids, _effects = configuration_host
    credential_id = "alternate-binding"
    await manager.db.save_credential(
        credential_id=credential_id, backend="claude-code", label="Alternate credential",
        auth_type="api_key", secret_encrypted="unused", created_at="2026-11-17T00:00:00+00:00",
        user_id=original.user_id,
    )
    save = manager.db.save_session
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_save(**fields):
        entered.set()
        await release.wait()
        await save(**fields)

    monkeypatch.setattr(manager.db, "save_session", hold_save)
    path = f"/api/agents/{original.agent_id}/sessions"
    payload = {"backend": "claude-code", "credential_id": credential_id, "working_dir": original.working_dir}
    creating = asyncio.create_task(client.post(path, json=payload))
    deleting = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        deleting = asyncio.create_task(manager.delete_credential_binding(credential_id, original.user_id))
        completed, _ = await asyncio.wait({deleting}, timeout=0.05)
        assert not completed
    finally:
        release.set()
        created = await asyncio.wait_for(creating, 2)
        if deleting is not None:
            await asyncio.wait_for(deleting, 2)
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert manager.get_session(sid).credential_id is None
    saved = next(row for row in await manager.db.load_sessions() if row["id"] == sid)
    assert saved["credential_id"] is None and saved["defaults_source"] == "backend"
    assert (await client.post(path, json=payload)).status_code == 404


async def test_create_with_explicit_defaults_validates_the_complete_candidate(configuration_host):
    client, manager, original, _credential_ids, _effects = configuration_host
    # The catalog no longer offers an effort already saved on the Agent.
    await manager.db.update_agent(original.agent_id, reasoning_effort="xhigh")
    path = f"/api/agents/{original.agent_id}/sessions"
    original_rows = await manager.db.load_sessions()
    rejected = await client.post(path, json={
        "backend": "codex", "working_dir": original.working_dir,
        "model": None, "reasoning_effort": None, "service_tier": None, "credential_id": None,
    })
    assert rejected.status_code == 400 and "reasoning_effort" in rejected.json()["detail"]
    assert await manager.db.load_sessions() == original_rows


async def test_explicit_alternate_engine_keeps_its_source_when_archived_after_agent_switch(configuration_host):
    client, manager, original, credential_ids, effects = configuration_host
    agent_path = f"/api/agents/{original.agent_id}"
    switched_agent = await client.patch(agent_path, json={
        "backend": "claude-code", "model": "sonnet", "credential_id": None, "service_tier": None,
    })
    assert switched_agent.status_code == 200, switched_agent.text
    created = await client.post(f"{agent_path}/sessions", json={
        "backend": "codex", "working_dir": original.working_dir,
    })
    assert created.status_code == 201 and created.json()["defaults_source"] == "backend", created.text
    switched_agent = await client.patch(agent_path, json={
        "backend": "codex", "model": "agent-model", "reasoning_effort": "high", "credential_id": credential_ids[1],
    })
    assert switched_agent.status_code == 200, switched_agent.text
    child = await client.post(f"/api/sessions/{created.json()['id']}/archive")
    assert child.status_code == 201 and child.json()["defaults_source"] == "backend", child.text
    recovered = SessionManager()
    await recovered.initialize(manager.db)
    assert recovered.get_session(child.json()["id"]).defaults_source == "backend"
    receipt = await manager.start_message(child.json()["id"], "Use the host defaults of the selected backend")
    assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"
    assert json.loads(effects.read_text()) == {"model": None, "effort": None, "tier": None, "credential": None}


@pytest.mark.parametrize("delete_previous", [False, True])
@pytest.mark.parametrize("credential_style", ["home_dir", "env_secret"])
async def test_next_request_uses_the_new_credential_instead_of_a_held_process(configuration_host, tmp_path, monkeypatch, delete_previous, credential_style):
    client, manager, session, credential_ids, effects = configuration_host
    model = tmp_path / "held_configuration_model.py"
    model.write_text(
        "import json,os,sys\nfrom pathlib import Path\n"
        "for line in sys.stdin:\n"
        " with Path(sys.argv[1]).open('a') as out:\n"
        "  out.write(json.dumps({'credential':sys.argv[2],'pid':os.getpid()})+'\\n')\n"
        " print('{\"type\":\"turn.completed\",\"usage\":{}}',flush=True)\n"
    )
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, new_driver=ClaudeDriver, can_steer=True, reusable=True, credential_style=credential_style,
        build_turn_argv=lambda context: (
            [sys.executable, "-u", str(model), str(effects),
             Path(context.credential.home_dir).name if context.credential.home_dir else context.credential.secret],
            {"cwd": context.working_dir},
        ),
    ))
    first = await manager.start_message(session.id, "Use the original credential")
    assert (await asyncio.wait_for(first.wait(), 5)).outcome.status == "success"
    before = json.loads(effects.read_text())
    expected = credential_ids if credential_style == "home_dir" else ["test-only", "test-only"]
    assert before["credential"] == expected[0] and Path(f"/proc/{before['pid']}").exists()
    patched = await client.patch(f"/api/sessions/{session.id}", json={"expected_backend": "codex", "expected_configuration_version": session.configuration_version, "credential_id": credential_ids[1]})
    assert patched.status_code == 200, patched.text
    if delete_previous:
        deleted = await client.delete(f"/api/credentials/{credential_ids[0]}")
        assert deleted.status_code == 204, deleted.text
    second = await manager.start_message(session.id, "Use the new credential")
    completion = await asyncio.wait_for(second.wait(), 5)
    assert completion.outcome.status == "success", completion
    observed = [json.loads(line) for line in effects.read_text().splitlines()]
    assert [row["credential"] for row in observed] == expected
    assert observed[0]["pid"] != observed[1]["pid"]
    assert not Path(f"/proc/{before['pid']}").exists(), "The previous credential's process was not retired"
