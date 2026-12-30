"""Browser restore identities at the real HTTP and session lifecycle boundary."""

import asyncio
import gc
import uuid
import weakref
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from server import deps
from server.auth import verify_token
from server.database import Database
from server.deps import AuthenticatedAccount, get_session_manager
from server.routers.sessions import router
from server.session_manager import SessionManager
from server.users import UserManager
from tests.accounts import create_account


async def test_presence_sees_a_restored_session_omitted_by_both_list_reads(restoration, monkeypatch):
    client, manager, users, user_id, sid = restoration
    path = f"/api/sessions/{sid}"
    generation = (await client.get(path + "/restoration")).json()["service_generation"]
    identity = {"operation_id": uuid.uuid4().hex, "service_generation": generation}
    archive_read, allow_archive_read = asyncio.Event(), asyncio.Event()
    notice, allow_notice = asyncio.Event(), asyncio.Event()
    read_archived = manager.db.load_archived_sessions

    async def delayed_archive_read(*, user_id=None, session_id=None, unavailable_rewinds=()):
        if session_id is None:
            archive_read.set()
            await allow_archive_read.wait()
        return await read_archived(user_id=user_id, session_id=session_id, unavailable_rewinds=unavailable_rewinds)

    async def delayed_notice(event):
        if event["type"] == "session_unarchived" and event["session_id"] == sid:
            notice.set()
            await allow_notice.wait()

    monkeypatch.setattr(manager.db, "load_archived_sessions", delayed_archive_read)
    manager.on_broadcast("late-restore-notice", delayed_notice, user_id=user_id, required=True)
    stranger = await users.create_user(username="restore-stranger", password="restore-stranger-password")
    foreign = {"Authorization": f"Bearer {await users.issue_token(stranger['id'])}"}
    listing = asyncio.create_task(client.get("/api/sessions", params={"include_archived": "true"}))
    restoring = None
    try:
        await asyncio.wait_for(archive_read.wait(), 3)
        restoring = asyncio.create_task(client.post(path + "/unarchive", json=identity))
        await asyncio.wait_for(notice.wait(), 3)
        allow_archive_read.set()
        listed = await asyncio.wait_for(listing, 3)
        assert all(row["id"] != sid for row in listed.json())
        assert not restoring.done()
        assert (await client.get(path + "/presence")).json() == {"archived": False, "deletion_pending": False}
        params = {"archived_only": "true"}
        live = manager.get_session(sid, user_id)
        assert live is not None
        monkeypatch.setattr(live, "_forking", True)
        unknown = await client.delete("/api/sessions/unknown", params=params, headers=foreign)
        for headers in (None, foreign):
            attempted = await client.delete(path, params=params, headers=headers)
            assert attempted.status_code == unknown.status_code == 404
            assert attempted.json() == unknown.json()
    finally:
        allow_archive_read.set()
        allow_notice.set()
        await asyncio.gather(*(task for task in (listing, restoring) if task is not None))
        manager.remove_broadcast("late-restore-notice")
    assert (await client.get(path + "/info")).json()["archived"] is False


async def test_registered_archive_delete_refuses_later_browser_restoration(restoration, monkeypatch):
    client, manager, _users, _user_id, sid = restoration
    path = f"/api/sessions/{sid}"
    generation = (await client.get(path + "/restoration")).json()["service_generation"]
    entered, release = asyncio.Event(), asyncio.Event()
    delete_row = manager.db.delete_session

    async def delayed_delete(session_id):
        entered.set()
        await release.wait()
        await delete_row(session_id)

    monkeypatch.setattr(manager.db, "delete_session", delayed_delete)
    deletion = asyncio.create_task(client.delete(path, params={"archived_only": "true"}))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        presence = await client.get(path + "/presence")
        assert presence.json() == {"archived": True, "deletion_pending": True}
        attempt = await client.post(path + "/unarchive", json={
            "operation_id": uuid.uuid4().hex, "service_generation": generation,
        })
        assert attempt.json()["status_code"] == 404
        assert "being deleted" in attempt.json()["message"]
    finally:
        release.set()
        assert (await asyncio.wait_for(deletion, 3)).status_code == 204


@pytest.fixture
async def restoration():
    db = Database(":memory:")
    await db.initialize()
    users = UserManager(db)
    user = await users.create_user(username="restore-owner", password="restore-password")
    token = await users.issue_token(user["id"])
    deps.set_user_manager(users)
    manager = SessionManager()
    await manager.initialize(db)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"}) as client:
        agent = await db.get_system_agent(user["id"])
        session = await manager.create_session(agent["id"], "Restore target")
        await manager.archive_session(session.id, replace=False)
        yield client, manager, users, user["id"], session.id
    await db.close()
    deps.set_user_manager(None)


async def test_seal_before_a_delayed_restore_permanently_closes_that_identity(restoration):
    client, _manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    initial = await client.get(path + "/restoration")
    assert initial.status_code == 200
    assert initial.json()["state"] == "idle"
    identity = {"operation_id": uuid.uuid4().hex, "service_generation": initial.json()["service_generation"]}
    missing = await client.get(path + "/restoration", params=identity)
    assert missing.json()["state"] == "not_registered"
    sealed = await client.post(path + "/restoration/seal", json=identity)
    assert sealed.json()["state"] == "sealed"
    late = await client.post(path + "/unarchive", json=identity)
    assert late.status_code == 409
    assert late.json()["state"] == "sealed"
    assert (await client.get(path)).json()["archived"] is True
    assert (await client.get(path + "/restoration", params=identity)).json()["state"] == "sealed"


async def test_registered_restore_survives_its_http_waiter_and_seal_only_observes_the_original(restoration):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    entered, release = asyncio.Event(), asyncio.Event()
    effects = []

    async def observe(event):
        if event.get("type") == "session_unarchived":
            effects.append(event["session_id"])
            entered.set()
            await release.wait()

    manager.on_broadcast("hold-restoration", observe)
    original = asyncio.create_task(client.post(path + "/unarchive", json=identity))
    duplicate = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        original.cancel()
        with pytest.raises(asyncio.CancelledError):
            await original
        assert (await client.get(path + "/restoration", params=identity)).json()["state"] == "running"
        assert (await client.post(path + "/restoration/seal", json=identity)).json()["state"] == "running"
        assert (await client.get(path + "/restoration")).json()["operation_id"] == identity["operation_id"]
        duplicate = asyncio.create_task(client.post(path + "/unarchive", json=identity))
        other = await client.post(path + "/unarchive", json={**identity, "operation_id": uuid.uuid4().hex})
        assert other.json()["state"] == "finished" and other.json()["status_code"] == 409
        assert not duplicate.done()
    finally:
        release.set()
        if duplicate is not None:
            assert (await duplicate).json()["state"] == "finished"
        manager.remove_broadcast("hold-restoration")
    assert effects == [sid]
    assert (await client.get(path)).json()["archived"] is False
    await manager.archive_session(sid, replace=False)
    # An old duplicate is historical proof, even after a later archive.
    assert (await client.post(path + "/unarchive", json=identity)).json()["state"] == "finished"
    assert (await client.get(path)).json()["archived"] is True


@asynccontextmanager
async def _during_target_read(manager, monkeypatch, request):
    entered, release = asyncio.Event(), asyncio.Event()
    read = manager.db.get_session_binding

    async def pause_first_read(session_id):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await read(session_id)

    monkeypatch.setattr(manager.db, "get_session_binding", pause_first_read)
    pending = asyncio.create_task(request)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        yield pending
    finally:
        release.set()
        await pending


@pytest.mark.parametrize("boundary", ["shutdown", "deletion"])
@pytest.mark.parametrize("action", ["unarchive", "restoration/seal", "query"])
async def test_seal_won_during_permission_read_survives_target_changes(restoration, monkeypatch, boundary, action):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    generation = (await client.get(path + "/restoration")).json()["service_generation"]
    identity = {"operation_id": "racing", "service_generation": generation}
    request = (client.get(path + "/restoration", params=identity) if action == "query"
               else client.post(f"{path}/{action}", json=identity))
    async with _during_target_read(manager, monkeypatch, request) as pending:
        sealed = await client.post(path + "/restoration/seal", json=identity)
        assert sealed.json()["state"] == "sealed"
        if boundary == "shutdown":
            manager.close_admission()
        else:
            assert await manager.delete_session(sid)
    result = pending.result()
    assert result.status_code == (409 if action == "unarchive" else 200)
    assert result.json() == sealed.json()


@pytest.mark.parametrize("action", ["unarchive", "restoration/seal"])
async def test_old_request_cannot_register_across_reinitialization(restoration, monkeypatch, action):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    generation = (await client.get(path + "/restoration")).json()["service_generation"]
    identity = {"operation_id": "delayed", "service_generation": generation}
    async with _during_target_read(manager, monkeypatch, client.post(f"{path}/{action}", json=identity)) as pending:
        await manager.initialize(manager.db, previous_writers_retired=True)
    if action == "unarchive":
        assert pending.result().status_code == 503
    else:
        assert pending.result().json()["state"] == "generation_retired"
    current = (await client.get(path + "/restoration")).json()["service_generation"]
    assert current != generation
    fresh = {**identity, "service_generation": current}
    assert (await client.get(path + "/restoration", params=fresh)).json()["state"] == "not_registered"
    assert (await client.get(path)).json()["archived"] is True


async def test_shutdown_after_the_last_target_read_refuses_new_browser_registration(restoration, monkeypatch):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    entered, release = asyncio.Event(), asyncio.Event()
    execute = manager.db.conn.execute

    async def held_execute(sql, *args, **kwargs):
        if str(sql).startswith("SELECT id, agent_id, user_id, archived FROM sessions"):
            entered.set()
            await release.wait()
        return await execute(sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(manager.db.conn, "execute", held_execute)
        pending = asyncio.create_task(client.post(path + "/unarchive", json=identity))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            manager.close_admission()
            await manager.drain_turns()
        finally:
            release.set()
        refused = await pending
    assert refused.status_code == 503
    assert (await client.get(path + "/restoration", params=identity)).json()["state"] == "not_registered"
    assert (await client.post(path + "/restoration/seal", json=identity)).json()["state"] == "sealed"
    assert (await client.get(path)).json()["archived"] is True


async def test_registered_commit_blocks_database_close_until_the_original_effect_finishes(restoration, monkeypatch):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    entered, release = asyncio.Event(), asyncio.Event()
    execute, commit = manager.db.conn.execute, manager.db.conn.commit
    restoring = False

    async def marked_execute(sql, *args, **kwargs):
        nonlocal restoring
        if str(sql).startswith("UPDATE sessions SET archived"):
            restoring = True
        return await execute(sql, *args, **kwargs)

    async def held_commit():
        if restoring:
            entered.set()
            await release.wait()
        return await commit()

    closing = None
    with monkeypatch.context() as patch:
        patch.setattr(manager.db.conn, "execute", marked_execute)
        patch.setattr(manager.db.conn, "commit", held_commit)
        pending = asyncio.create_task(client.post(path + "/unarchive", json=identity))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            closing = asyncio.create_task(manager.db.close())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not closing.done()
        finally:
            release.set()
            if closing is not None:
                await asyncio.wait_for(closing, 3)


@pytest.mark.parametrize("managed", [False, True])
async def test_new_service_never_replays_an_old_generation_and_only_managed_proof_closes_it(restoration, managed):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    await manager.initialize(manager.db, previous_writers_retired=managed)
    proof = await client.post(path + "/restoration/seal", json=identity)
    assert proof.json()["state"] == ("generation_retired" if managed else "generation_unknown")
    assert (await client.post(path + "/unarchive", json=identity)).status_code == 409
    assert (await client.get(path)).json()["archived"] is True


async def test_current_token_seals_a_previous_tokens_authenticated_but_not_registered_write(restoration):
    client, _manager, users, user_id, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    old_bearer = client.headers["Authorization"]
    new_token = await users.issue_token(user_id)  # Issuing T2 does not revoke T1.
    new_headers = {"Authorization": f"Bearer {new_token}"}
    entered, release = asyncio.Event(), asyncio.Event()
    # Keep real authentication and its original resolved account. The second
    # auth dependency provides the HTTP scheduling barrier after that proof.
    async def held_auth(request: Request, authentication: AuthenticatedAccount):
        if request.method == "POST" and request.url.path.endswith("/unarchive"):
            assert authentication.user["id"] == user_id
            entered.set()
            await release.wait()
        return request.headers["Authorization"]

    app = client._transport.app
    app.dependency_overrides[verify_token] = held_auth
    pending = asyncio.create_task(client.post(path + "/unarchive", json=identity))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (await client.get(path + "/restoration", params=identity, headers=new_headers)).json()["state"] == "not_registered"
        await users.revoke_token(old_bearer.removeprefix("Bearer "))
        sealed = await client.post(path + "/restoration/seal", json=identity, headers=new_headers)
        assert sealed.json()["state"] == "sealed"
    finally:
        release.set()
    assert (await pending).status_code == 409
    assert (await client.get(path, headers=new_headers)).json()["archived"] is True


async def test_confirmed_deletion_refuses_new_or_delayed_restore(restoration):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    assert await manager.delete_session(sid)
    assert (await client.post(path + "/unarchive", json=identity)).status_code == 404
    assert (await client.get(path + "/restoration")).status_code == 404
    assert manager.list_sessions() == []


async def test_missing_identity_and_foreign_target_cannot_bypass_restore_admission(restoration):
    client, _manager, users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    assert (await client.post(path + "/unarchive")).status_code == 422
    user = await users.create_user(username="other-restore", password="other-password")
    headers = {"Authorization": "Bearer " + await users.issue_token(user["id"])}
    identity = {"operation_id": uuid.uuid4().hex, "service_generation": "unknown"}
    assert (await client.post(path + "/unarchive", json=identity, headers=headers)).status_code == 404
    assert (await client.post(path + "/restoration/seal", json=identity, headers=headers)).status_code == 404


async def test_initialization_joins_original_restoration_before_replacing_its_owners_and_generation(restoration):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    entered, release = asyncio.Event(), asyncio.Event()

    async def observe(event):
        if event.get("type") == "session_unarchived":
            entered.set()
            await release.wait()

    manager.on_broadcast("hold-initialize", observe)
    pending = asyncio.create_task(client.post(path + "/unarchive", json=identity))
    initializing = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        initializing = asyncio.create_task(manager.initialize(manager.db))
        await asyncio.sleep(0)
        assert not initializing.done()
        assert manager.get_session(sid) is not None
        assert (await client.get(path + "/restoration", params=identity)).json()["state"] == "running"
    finally:
        release.set()
        result = await pending
        if initializing is not None:
            await initializing
        manager.remove_broadcast("hold-initialize")
    assert result.json()["state"] == "finished"
    assert result.json()["service_generation"] == identity["service_generation"]
    assert (await client.get(path)).json()["archived"] is False


async def test_finished_identity_keeps_proof_without_retaining_the_restored_session(restoration):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    assert (await client.post(path + "/unarchive", json=identity)).json()["state"] == "finished"
    restored = weakref.ref(manager.get_session(sid))
    await manager.archive_session(sid, replace=False)
    await manager.close_session_owners()
    await asyncio.sleep(0)
    gc.collect()
    assert restored() is None
    assert (await client.get(path + "/restoration", params=identity)).json()["state"] == "finished"
    assert (await client.get(path)).json()["archived"] is True


async def test_deletion_does_not_finish_an_original_restore_that_is_still_publishing(restoration):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    identity = {"operation_id": uuid.uuid4().hex,
                "service_generation": (await client.get(path + "/restoration")).json()["service_generation"]}
    entered, release = asyncio.Event(), asyncio.Event()

    async def observe(event):
        if event.get("type") == "session_unarchived":
            entered.set()
            await release.wait()

    manager.on_broadcast("hold-delete", observe)
    pending = asyncio.create_task(client.post(path + "/unarchive", json=identity))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert await manager.delete_session(sid)
        assert (await client.get(path + "/restoration", params=identity)).json()["state"] == "running"
        assert (await client.post(path + "/restoration/seal", json=identity)).json()["state"] == "running"
        fresh = {**identity, "operation_id": uuid.uuid4().hex}
        assert (await client.post(path + "/unarchive", json=fresh)).status_code == 404
    finally:
        release.set()
        assert (await pending).json()["state"] == "finished"
        manager.remove_broadcast("hold-delete")
    assert (await client.get(path + "/restoration", params=identity)).json()["state"] == "finished"
    assert (await client.get(path)).status_code == 404


async def _seal_later_identities(client, path, generation):
    for index in range(1025):
        identity = {"operation_id": f"seal-{index}", "service_generation": generation}
        response = await client.post(path + "/restoration/seal", json=identity)
        assert response.status_code == 200
        assert response.json()["state"] == "sealed"


async def test_restore_capacity_preserves_proof_and_other_accounts(restoration, monkeypatch):
    from server.sessions import lifecycle

    client, manager, _users, _user, sid = restoration
    monkeypatch.setattr(lifecycle, "_RESTORES_PER_ACCOUNT", 1)
    monkeypatch.setattr(lifecycle, "_RESTORES_PER_GENERATION", 3)
    path = f"/api/sessions/{sid}"
    generation = (await client.get(path + "/restoration")).json()["service_generation"]
    first = {"operation_id": "original", "service_generation": generation}
    delayed = {**first, "operation_id": "delayed"}
    async with _during_target_read(manager, monkeypatch, client.post(path + "/unarchive", json=delayed)) as pending:
        sealed = await client.post(path + "/restoration/seal", json=first)
        assert sealed.json()["state"] == "sealed"
    refused = pending.result()
    assert refused.status_code == 409 and refused.json()["state"] == "sealed"
    assert refused.json()["status_code"] == 429
    assert (await client.get(path + "/restoration", params=delayed)).json() == refused.json()
    assert (await client.post(path + "/restoration/seal", json=delayed)).json() == refused.json()
    assert (await client.post(path + "/unarchive", json=first)).json() == sealed.json()
    assert (await client.get(path)).json()["archived"] is True

    for i in range(3):
        other, bearer = await create_account(manager.db, username=f"capacity-{i}")
        headers = {"Authorization": "Bearer " + bearer}
        agent = await manager.db.get_system_agent(other["id"])
        target = await manager.create_session(agent["id"], "Other target")
        await manager.archive_session(target.id, replace=False)
        url = f"/api/sessions/{target.id}/unarchive"
        assert (await client.post(url, json=first, headers=headers)).status_code == 404
        identity = delayed if i == 0 else {**first, "operation_id": f"other-{i}"}
        result = await client.post(url, json=identity, headers=headers)
        assert result.json()["state"] == ("finished" if i < 2 else "sealed")
        assert (manager.get_session(target.id) is not None) == (i < 2)
        if i == 0:
            # A lost its refusal, then B registered the same ID on B's own target.
            confirmation = f"/api/sessions/{target.id}/restoration"
            assert (await client.get(path + "/restoration", params=delayed)).json() == refused.json()
            assert (await client.post(path + "/restoration/seal", json=delayed)).json() == refused.json()
            assert (await client.get(confirmation, params=delayed, headers=headers)).json() == result.json()
            assert (await client.get(confirmation, params=delayed)).status_code == 404
            assert (await client.get(path + "/restoration", params=delayed, headers=headers)).status_code == 404
    assert (await client.post(path + "/unarchive", json=delayed)).json() == refused.json()
    assert (await client.get(path)).json()["archived"] is True
    await manager.initialize(manager.db, previous_writers_retired=True)
    assert (await client.get(path + "/restoration", params=delayed)).json()["state"] == "generation_retired"
    current = (await client.get(path + "/restoration")).json()["service_generation"]
    fresh = await client.post(path + "/unarchive", json={**delayed, "service_generation": current})
    assert fresh.json()["state"] == "finished"


async def test_earliest_seal_still_refuses_restore_after_1025_seals(restoration):
    client, manager, _users, _user, sid = restoration
    path = f"/api/sessions/{sid}"
    generation = (await client.get(path + "/restoration")).json()["service_generation"]
    effects = []

    async def observe(event):
        if event["type"] == "session_unarchived":
            effects.append(event["session_id"])

    manager.on_broadcast("count-restores", observe)
    try:
        await _seal_later_identities(client, path, generation)
        first = {"operation_id": "seal-0", "service_generation": generation}
        late = await client.post(path + "/unarchive", json=first)
        assert late.status_code == 409
        assert late.json()["state"] == "sealed"
        assert effects == []
        assert (await client.get(path)).json()["archived"] is True
        fresh = await client.post(path + "/unarchive", json={**first, "operation_id": "fresh"})
        assert fresh.json()["state"] == "finished"
        assert effects == [sid]
    finally:
        manager.remove_broadcast("count-restores")


async def test_original_results_survive_later_seals_rearchive_and_deletion(restoration):
    client, manager, users, user_id, sid = restoration
    path = f"/api/sessions/{sid}"
    generation = (await client.get(path + "/restoration")).json()["service_generation"]

    def identity(name):
        return {"operation_id": name, "service_generation": generation}

    effects = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_second(event):
        if event["type"] == "session_unarchived":
            effects.append(event["session_id"])
            if len(effects) == 2:
                entered.set()
                await release.wait()

    manager.on_broadcast("hold-second", hold_second)
    running = None
    try:
        success = await client.post(path + "/unarchive", json=identity("success"))
        assert success.json()["state"] == "finished" and success.json()["status_code"] is None
        failure = await client.post(path + "/unarchive", json=identity("failure"))
        assert failure.json()["status_code"] == 404 and failure.json()["message"]
        await manager.archive_session(sid, replace=False)
        running = asyncio.create_task(client.post(path + "/unarchive", json=identity("running")))
        await asyncio.wait_for(entered.wait(), 3)
        conflict = await client.post(path + "/unarchive", json=identity("conflict"))
        assert conflict.json()["status_code"] == 409 and conflict.json()["message"]
        await _seal_later_identities(client, path, generation)
        observed = await client.post(path + "/restoration/seal", json=identity("running"))
        assert observed.json()["state"] == "running"
    finally:
        release.set()
        if running is not None:
            await running

    await manager.archive_session(sid, replace=False)
    results = (("success", success), ("failure", failure), ("conflict", conflict))
    for name, original in results:
        repeated = await client.post(path + "/unarchive", json=identity(name))
        assert repeated.status_code == original.status_code == 200
        assert repeated.json() == original.json()
    manager.remove_broadcast("hold-second")
    assert effects == [sid, sid]
    assert (await client.get(path)).json()["archived"] is True

    other = await users.create_user(username="other-owner", password="other-owner-password")
    foreign = {"Authorization": "Bearer " + await users.issue_token(other["id"])}
    agent = await manager.db.get_system_agent(user_id)
    different = await manager.create_session(agent["id"], "Other target")
    for target, headers in ((path, foreign), (f"/api/sessions/{different.id}", None)):
        assert (await client.get(target + "/restoration", params=identity("success"), headers=headers)).status_code == 404
        assert (await client.post(target + "/unarchive", json=identity("success"), headers=headers)).status_code == 404
        assert (await client.post(target + "/restoration/seal", json=identity("success"), headers=headers)).status_code == 404

    assert await manager.delete_session(sid)
    for name, original in results:
        assert (await client.get(path + "/restoration", params=identity(name))).json() == original.json()
        assert (await client.post(path + "/unarchive", json=identity(name))).json() == original.json()
    assert (await client.get(path)).status_code == 404
