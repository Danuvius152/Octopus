"""Accepted browser input survives restart without replaying model work."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from server import deps
from server.database import Database
from server.harness import get_harness
from server.sessions import SessionManager
from server.sessions.client_submissions import submission_status, submit_client_message
from server.users import UserManager
from tests.accounts import create_account
from tests.session_api import session_client, session_socket


@pytest.fixture(autouse=True)
def offline_harness(monkeypatch):
    def reject_unexpected_execution(context):
        raise AssertionError("A browser input retained before execution reached process preparation")

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, build_turn_argv=reject_unexpected_execution,
    ))


async def _submit_paused(manager, session_id, content, client_id, *, attachment_ids=None):
    """Stop a public dequeued notification before this input can execute."""
    stopped = asyncio.Event()
    key = f"pause-browser-{client_id}"

    async def stop_unstarted(event):
        if event.get("type") == "dequeued" and event.get("session_id") == session_id:
            await manager.interrupt(session_id)
            stopped.set()

    manager.on_broadcast(key, stop_unstarted)
    try:
        reply = await submit_client_message(
            manager, session_id, content, attachment_ids or [], client_id, wiki_mode=None,
        )
        assert reply["accepted"] is True
        await asyncio.wait_for(stopped.wait(), 5)
        await manager.await_session_execution(session_id, timeout=5)
        async with asyncio.timeout(5):
            while manager.dispatch_snapshot(session_id)["active_request_id"] is not None:
                await asyncio.sleep(0.01)
        snapshot = manager.dispatch_snapshot(session_id)
        assert snapshot["paused"] is True
        assert reply["request_id"] in [item["request_id"] for item in snapshot["items"]]
        return reply
    finally:
        manager.remove_broadcast(key)


@pytest.mark.parametrize("legacy", [False, True])
async def test_queued_input_is_recoverable_after_shutdown_and_database_reopen(tmp_path, monkeypatch, legacy):
    path = str(tmp_path / "recovery.db")
    db = Database(path)
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "recovery", str(tmp_path), backend="codex")
    reply = await _submit_paused(manager, session.id, "Keep my complete input 中文", "queued-input")
    assert reply["accepted"] is True
    assert reply["operation"] == "message"
    assert reply["input"]["kind"] == "message"
    queued = manager.dispatch_snapshot(session.id)
    assert queued["active_operation"] is None
    assert queued["items"][0]["operation"] == "message"
    row = await db.get_client_submission(session.id, "queued-input")
    # Frozen expected value from the old three-field canonical input digest.
    assert row["payload_sha256"] == "9109b53677baa9ff6c240a0d2218fac473b9acb619428e511c7394b23bc5be10"
    assert row["payload"]["operation"]["wiki_mode"] is None
    if legacy:
        payload = dict(row["payload"])
        operation = payload.pop("operation")
        operation.pop("kind")
        payload.update(operation)
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE client_submissions SET payload=? WHERE session_id=? AND client_id='queued-input'",
                             (json.dumps(payload), session.id))
    await db.close()

    reopened = Database(path)
    await reopened.initialize()
    deps.set_user_manager(UserManager(reopened))
    restored = SessionManager()
    await restored.initialize(reopened)
    try:
        status = await submission_status(restored, session.id, "queued-input")
        assert status["accepted"] is True  # admission is an immutable historical fact
        assert status["request_id"] == reply["request_id"]
        assert status["operation"] == "message"
        assert status["input"]["kind"] == "message"
        assert status["execution"]["state"] == "withdrawn"
        assert status["execution"]["recoverable_input"] is True
        assert status["input"]["content"] == "Keep my complete input 中文"
        duplicate = await submit_client_message(restored, session.id, "Keep my complete input 中文", [], "queued-input", wiki_mode=None)
        assert duplicate == status
        assert restored.dispatch_snapshot(session.id)["items"] == []
        assert await reopened.load_messages(session.id) == []
    finally:
        await reopened.close()


@pytest.mark.parametrize("operation", [None, {}, {"kind": "compact"},
                                       {"kind": "unknown", "content": "No fallback", "attachment_ids": []}])
async def test_malformed_explicit_operation_cannot_fall_back_to_legacy_message(tmp_path, operation):
    from pydantic import ValidationError

    db = Database(":memory:")
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    agent = await db.get_system_agent()
    await db.save_session("retained-operation", "Retained input", str(tmp_path), "time", user_id=agent["user_id"])
    try:
        # Invalid retained-format fixture includes plausible old fields; their
        # presence must not rescue an explicit unknown/malformed operation.
        payload = {"operation": operation, "content": "Never execute this fallback", "attachment_ids": []}
        async with db.transaction(write=True) as tx:
            await tx.execute("INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,payload) "
                             "VALUES('retained-operation','bad','saved-digest','bad',?)", (json.dumps(payload),))
        with pytest.raises(ValueError if operation == {"kind": "compact"} else ValidationError):
            await db.get_client_submission("retained-operation", "bad")
        async with db.transaction(write=False) as tx:
            raw = await tx.fetch_one("SELECT payload FROM client_submissions WHERE session_id='retained-operation' AND client_id='bad'")
        assert json.loads(raw[0]) == payload
    finally:
        await db.close()


def _lose_submission_process(tmp_path, mode):
    proof = tmp_path / f"{mode}-loss.json"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", str(Path(__file__).resolve()),
         "-o", "python_functions=_submission_process_loss_child"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15,
        env={**os.environ, "OCTOPUS_TEST_SUBMISSION_LOSS_PROOF": str(proof),
             "OCTOPUS_TEST_SUBMISSION_LOSS_MODE": mode, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 73, result.stdout + result.stderr
    return json.loads(proof.read_text())


async def _submission_process_loss_child(tmp_path):
    """Leave real committed admission evidence without graceful withdrawal."""
    proof = Path(os.environ["OCTOPUS_TEST_SUBMISSION_LOSS_PROOF"])
    mode = os.environ["OCTOPUS_TEST_SUBMISSION_LOSS_MODE"]
    path = str(proof.with_suffix(".db"))
    db = Database(path)
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], mode, str(tmp_path), backend="codex")
    content = "Potential side effects" if mode == "claimed" else "Possibly delivered steer"
    reply = await _submit_paused(manager, session.id, content, mode)
    owner = reply["request_id"] if mode == "claimed" else "parent-request"
    assert await db.claim_client_submission(session.id, reply["request_id"], owner, manager._dispatch_generation)
    if mode == "steer":
        await db.set_steer_delivery(session.id, reply["request_id"], confirmed=False)
        await db.record_terminal(
            request_id=owner, session_id=session.id, seq=0, role="system", type="result",
            content={"request_id": owner, "status": "success"}, created_at="2026-10-20T00:00:00Z",
        )
    proof.write_text(json.dumps({"database": path, "session_id": session.id, "request_id": reply["request_id"]}))
    os._exit(73)


async def test_claimed_input_is_unknown_and_never_replayed_after_restart(tmp_path):
    evidence = _lose_submission_process(tmp_path, "claimed")
    reopened = Database(evidence["database"])
    await reopened.initialize()
    deps.set_user_manager(UserManager(reopened))
    restored = SessionManager()
    await restored.initialize(reopened)
    try:
        status = await submission_status(restored, evidence["session_id"], "claimed")
        assert status["accepted"] is True
        assert status["request_id"] == evidence["request_id"]
        assert status["execution"]["state"] == "unknown"
        assert status["execution"]["recoverable_input"] is False
        assert status["input"]["content"] == "Potential side effects"
        denied = await submit_client_message(restored, evidence["session_id"], "Start another writer", [], "new", wiki_mode=None)
        assert denied["accepted"] is False
        assert "process exit is unconfirmed" in denied["message"]
        assert restored.dispatch_snapshot(evidence["session_id"])["items"] == []
    finally:
        await reopened.close()


async def test_startup_retirement_does_not_cover_later_unknown_inputs_even_after_dismissal(tmp_path):
    """Exercise the recovery handoff; real supervisor proof lives in its suite."""
    evidence = _lose_submission_process(tmp_path, "claimed")
    db = Database(evidence["database"])
    await db.initialize()
    deps.set_user_manager(UserManager(db))
    manager = SessionManager()
    await manager.initialize(db, previous_writers_retired=True)
    session_id = evidence["session_id"]
    try:
        await manager.interrupt(session_id)
        assert manager.dispatch_snapshot(session_id)["paused"]
        created, current = await db.admit_client_submission(
            session_id, "current", "current-digest", "current-request",
            payload={"content": "Current generation input", "attachment_ids": [], "attachments": [], "wiki_mode": None},
            receipt={"accepted": True, "disposition": "accepted"},
        )
        assert created
        snapshot = manager.dispatch_snapshot(session_id)
        assert await db.claim_client_submission(session_id, current["request_id"], current["request_id"], snapshot["generation"])
        queued = await manager.start_message(session_id, "Already accepted independent return", source="bg")
        assert queued.accepted
        await db.complete_client_submission(session_id, current["request_id"], owner=current["request_id"], state="unknown")
        assert await manager.dismiss_recoverable_input(session_id, "current")
        assert (await submission_status(manager, session_id, "current"))["execution"]["state"] == "unknown"
        with pytest.raises(ValueError, match="process exit is unconfirmed"):
            await manager.start_message(session_id, "New work after hiding the input")
        # An input accepted before uncertainty appeared must obey the same
        # retirement evidence when it eventually reaches actual dispatch.
        assert await manager.resume_dispatch(session_id)
        completion = await asyncio.wait_for(queued.wait(), 5)
        assert completion.outcome.status == "failed"
        assert "process exit is unconfirmed" in completion.outcome.message
        assert not [row for row in await db.load_messages(session_id) if row["role"] == "user"]
        assert (await submission_status(manager, session_id, "claimed"))["execution"]["state"] == "unknown"
    finally:
        await db.close()


async def test_manual_resubmission_has_new_identity_and_one_recovery_owner(tmp_path, monkeypatch):
    db = Database(":memory:")
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "manual", str(tmp_path), backend="codex")
    original = await _submit_paused(manager, session.id, "Original", "original")
    assert await manager.cancel_request(session.id, original["request_id"])
    stopped = asyncio.Event()

    async def stop_recovery(event):
        if event.get("type") == "dequeued" and event.get("session_id") == session.id:
            await manager.interrupt(session.id)
            stopped.set()

    manager.on_broadcast("pause-recovery", stop_recovery)
    try:
        endpoint = f"/api/sessions/{session.id}/submissions"
        recovery = {"recovery_of_client_id": "original"}
        content = "Edited by user"
        async with session_client(manager, session) as http, session_socket(manager, session) as send:
            http_reply, typed_reply = await asyncio.gather(
                http.post(endpoint, json={"expected_backend": "codex", "client_request_id": "recovered-a", "content": content, **recovery}),
                send({"session_id": session.id, "expected_backend": "codex", "client_request_id": "recovered-b", **recovery,
                      "operation": {"kind": "message", "content": content, "attachment_ids": []}}),
            )
            assert http_reply.status_code == 200
            admitted, = [row for row in (http_reply.json(), typed_reply) if row["accepted"]]
            denied, = [row for row in (http_reply.json(), typed_reply) if not row["accepted"]]
            assert denied["code"] == "recovery_unavailable"
            assert await db.get_client_submission(session.id, denied["client_request_id"]) is None
            await asyncio.wait_for(stopped.wait(), 5)
            await manager.await_session_execution(session.id, timeout=5)
            assert admitted["request_id"] != original["request_id"]
            assert admitted["recovery_of_client_id"] == "original"
            retained = await db.get_client_submission(session.id, admitted["client_request_id"])
            assert retained["request_id"] == admitted["request_id"] and retained["recovery_of"] == "original"
            old = (await http.get(f"{endpoint}/original")).json()
            assert old["recovered_by_client_id"] == admitted["client_request_id"]
            assert len(manager.dispatch_snapshot(session.id)["items"]) == 1
            flat = {"session_id": session.id, "client_request_id": admitted["client_request_id"], "content": content}
            repeated = await send({**flat, **recovery})
            assert repeated["request_id"] == admitted["request_id"]
            assert len(manager.dispatch_snapshot(session.id)["items"]) == 1
            different_body = await send({**flat, **recovery, "content": "Changed again"})
            assert different_body["accepted"] is False and different_body["code"] == "submission_conflict"
            different_recovery = await send(flat)  # Recovery identity participates in the digest.
            assert different_recovery["accepted"] is False and different_recovery["code"] == "submission_conflict"
    finally:
        manager.remove_broadcast("pause-recovery")
        await db.close()


async def test_withdrawn_application_briefs_are_read_only_after_restart(tmp_path):
    from server.applications import ApplicationManager

    path = str(tmp_path / "build.db")
    db = Database(path)
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    agent = await db.get_system_agent()
    await db.update_agent(agent["id"], backend="codex")
    manager = SessionManager()
    await manager.initialize(db)
    apps = ApplicationManager()
    apps.bind(manager, db)

    async def pause_builder(event):
        if event.get("type") == "application_created":
            await manager.interrupt(event["application"]["session_id"])

    manager.on_broadcast("pause-builder", pause_builder)
    try:
        app = await apps.create_application(name="Saved build", agent_id=agent["id"], description="First page")
        sid = app["session_id"]
        await apps.request_build(app["id"], "Add a counter")
        initial, change = manager.dispatch_snapshot(sid)["items"]
        Path(app["app_dir"]).rmdir()
    finally:
        manager.remove_broadcast("pause-builder")
        apps.shutdown()
        await db.close()

    reopened = Database(path)
    await reopened.initialize()
    deps.set_user_manager(UserManager(reopened))
    restored = SessionManager()
    await restored.initialize(reopened)
    try:
        session = restored.get_session(sid)
        endpoint = f"/api/sessions/{sid}/submissions"
        async with session_client(restored, session) as http, session_socket(restored, session) as send:
            items = (await http.get(endpoint)).json()["items"]
            assert {row["request_id"] for row in items} == {initial["request_id"], change["request_id"]}
            for row in items:
                client_id = row["client_request_id"]
                saved = (await http.get(f"{endpoint}/{client_id}")).json()
                assert saved["accepted"] and saved["execution"]["state"] == "withdrawn"
                expected = "First page" if row["request_id"] == initial["request_id"] else "Add a counter"
                assert expected in saved["input"]["content"]
                body = {"expected_backend": "codex", "content": saved["input"]["content"],
                        "recovery_of_client_id": client_id}
                replies = [(await http.post(endpoint, json={**body, "client_request_id": "retry-http"})).json(),
                           await send({**body, "session_id": sid, "client_request_id": "retry-ws"})]
                for denied in replies:
                    assert not denied["accepted"] and denied["code"] == "recovery_unavailable"
                assert "Iterate" in saved["message"]
                assert not row["execution"]["recoverable_input"] and not saved["execution"]["recoverable_input"]
            assert not restored.dispatch_snapshot(sid)["items"]
            assert not Path(app["app_dir"]).exists()
    finally:
        await reopened.close()


async def test_retired_report_is_read_only_even_before_dismissal_and_after_reopen(tmp_path):
    path = str(tmp_path / "saved.db")
    db = Database(path)
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    agent = await db.get_system_agent()
    _, other = await create_account(db, username="other-owner")
    manager = SessionManager()
    await manager.initialize(db)
    session = await manager.create_session(agent["id"], "Saved report", str(tmp_path), backend="codex")
    sid = session.id
    client = "research:research:retired"
    content = "Saved report"
    try:
        # The old producer is gone. Retain its source identity and archived
        # withdrawal beside a human input with identical text.
        for key in (client, "human"):
            reply = await _submit_paused(manager, sid, content, key)
            assert await manager.cancel_request(sid, reply["request_id"])
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.source','research',"
                "'$.delivery_id','research:retired','$.work_id','retired'),reason_code='archived' "
                "WHERE session_id=? AND client_id=?", (sid, client),
            )
        before = await db.get_client_submission(sid, client)
        await manager.archive_session(sid, replace=False)
    finally:
        await db.close()

    endpoint = f"/api/sessions/{sid}/submissions"
    detail = f"{endpoint}/{client}"
    for dismissed in (False, True):
        db = Database(path)
        await db.initialize()
        deps.set_user_manager(UserManager(db))
        manager = SessionManager()
        await manager.initialize(db)
        try:
            if not dismissed:
                session = await manager.unarchive_session(sid, session.user_id)
            assert not manager.dispatch_snapshot(sid)["items"]
            async with session_client(manager, bearer=other) as outsider:
                assert (await outsider.get(detail)).status_code == 404
                assert (await outsider.get(endpoint)).status_code == 404
                assert (await outsider.delete(f"{detail}/recovery")).status_code == 404
            async with session_client(manager, session) as http, session_socket(manager, session) as send:
                items = {item["client_request_id"]: item for item in (await http.get(endpoint)).json()["items"]}
                assert items["human"]["execution"]["recoverable_input"]
                assert (client not in items) == dismissed
                if not dismissed:
                    assert not items[client]["execution"]["recoverable_input"]
                saved = (await http.get(detail)).json()
                assert saved["request_id"] == before["request_id"] and saved["accepted"]
                assert saved["input"]["content"] == content
                assert saved["execution"]["reason_code"] == "archived"
                assert not saved["execution"]["recoverable_input"]
                assert "send it again" not in saved["message"]
                body = {"expected_backend": "codex", "content": content, "recovery_of_client_id": client}
                replies = [(await http.post(endpoint, json={**body, "client_request_id": "old-http"})).json(),
                           await send({**body, "session_id": sid, "client_request_id": "old-ws"})]
                for denied in replies:
                    assert not denied["accepted"] and denied["code"] == "recovery_unavailable"
                    assert await db.get_client_submission(sid, denied["client_request_id"]) is None
                assert not manager.dispatch_snapshot(sid)["items"]
                assert not await db.load_messages(sid)
                if not dismissed:
                    assert (await http.delete(f"{detail}/recovery")).status_code == 204
                after = await db.get_client_submission(sid, client)
                assert after["dismissed"] and after["state_version"] == before["state_version"] + 1
                assert after["updated_at"] != before["updated_at"]
                assert after == before | {key: after[key] for key in ("dismissed", "state_version", "updated_at")}
        finally:
            await db.close()


async def test_input_persistence_failure_never_opens_dispatch(tmp_path, monkeypatch):
    db = Database(":memory:")
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "saving", str(tmp_path), backend="codex")

    async def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(db, "admit_client_submission", fail)
    try:
        reply = await submit_client_message(manager, session.id, "Must not execute", [], "unsaved", wiki_mode=None)
        assert reply["accepted"] is False and reply["state"] == "unknown"
        assert manager.dispatch_snapshot(session.id)["items"] == []
        assert not manager.session_is_executing(session)
        assert await db.load_messages(session.id) == []
    finally:
        await db.close()


async def test_recovery_listing_is_paginated_private_and_dismissible(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.db.transaction import TransactionCursor
    from server.deps import get_session_manager
    from server.routers.sessions import router

    db = Database(":memory:")
    await db.initialize()
    _, bearer = await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "pages", str(tmp_path), backend="codex")
    for number in range(3):
        await _submit_paused(manager, session.id, f"Input {number}", f"input-{number}")
    await manager.drain_turns()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test", headers={"Authorization": f"Bearer {bearer}"}) as client:
        try:
            base = f"/api/sessions/{session.id}/submissions"
            first = (await client.get(base, params={"limit": 2})).json()
            assert len(first["items"]) == 2 and first["next_cursor"] is not None
            assert "input" not in first["items"][0]
            second = (await client.get(base, params={"before": first["next_cursor"], "limit": 2})).json()
            assert len(second["items"]) == 1 and second["next_cursor"] is None
            assert {row["client_request_id"] for row in first["items"] + second["items"]} == {"input-0", "input-1", "input-2"}
            assert (await client.get(base, params={"limit": 101})).status_code == 422
            assert (await client.delete(f"{base}/input-0/recovery")).status_code == 204
            assert len((await client.get(base)).json()["items"]) == 2
            async with db.transaction(write=True) as tx:
                await tx.execute(
                    "WITH RECURSIVE ids(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM ids WHERE n<512) "
                    "INSERT INTO client_submissions(session_id,client_id,request_id,payload_sha256,payload,execution_state) "
                    "SELECT session_id,'item-'||n,'req-'||n,payload_sha256,payload,'withdrawn' "
                    "FROM client_submissions,ids WHERE session_id=? AND client_id='input-1'", (session.id,),
                )
            fetched = []
            fetchall = TransactionCursor.fetchall

            async def observe_reads(cursor):
                rows = await fetchall(cursor)
                if cursor.description and cursor.description[0][0] == "rowid":
                    fetched.append(len(rows))
                return rows

            monkeypatch.setattr(TransactionCursor, "fetchall", observe_reads)
            page = (await client.get(base, params={"limit": 1})).json()
            assert len(page["items"]) == 1 and page["next_cursor"]
            assert sum(fetched) <= 2
            _, foreign_bearer = await create_account(db, username="another-owner")
            client.headers["Authorization"] = f"Bearer {foreign_bearer}"
            assert (await client.get(base)).status_code == 404
            assert (await client.get(f"{base}/input-1")).status_code == 404
            assert (await client.delete(f"{base}/input-1/recovery")).status_code == 404
        finally:
            await db.close()


from tests.harness_profiles import process_profile
from tests.session_runtime import wait_dispatch_idle


@pytest.fixture
async def runtime(monkeypatch, tmp_path):
    """Exercise browser input against a real offline process and SQLite."""
    from server.config import settings

    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    db = Database(":memory:")
    await db.initialize()
    _, bearer = await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "Browser recovery", str(tmp_path), backend="codex")
    starts, events = asyncio.Queue(), []

    async def observe(event):
        events.append(event)

    manager.on_broadcast("browser-recovery-events", observe)

    def argv(context):
        starts.put_nowait(context)
        code = "import json,time\n"
        code += "print(json.dumps({'type':'thread.started','thread_id':'recovery-thread'}),flush=True)\n"
        code += "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Reply.'}}),flush=True)\n"
        if "held" in context.prompt:
            code += "time.sleep(30)\n"
        code += "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(harness.profile, build_turn_argv=argv))
    try:
        yield manager, db, session, None, starts, events
    finally:
        await db.close()


async def test_real_dispatch_withdraws_second_input_without_erasing_first_history(runtime, short_process_shutdown):
    import asyncio

    manager, db, session, _, starts, _ = runtime
    await manager.start_message(session.id, "held first input")
    await asyncio.wait_for(starts.get(), 5)
    second = await submit_client_message(manager, session.id, "Second input must survive", [], "second", wiki_mode=None)
    assert second["execution"]["state"] == "pending"
    await manager.drain_turns()
    status = await submission_status(manager, session.id, "second")
    assert status["execution"]["state"] == "withdrawn"
    assert status["input"]["content"] == "Second input must survive"
    assert starts.empty()
    history = await db.load_messages(session.id)
    assert any(row["role"] == "user" and row["content"] == "held first input" for row in history)
    assert not any(row["role"] == "user" and row["content"] == "Second input must survive" for row in history)


async def test_submission_operations_keep_the_exact_http_and_socket_ids(runtime, short_process_shutdown):
    from server.attachments import save_upload

    manager, db, session, _, starts, _ = runtime
    other = await manager.create_session(session.agent_id, "Other", session.working_dir, backend="codex")
    await manager.start_message(session.id, "held first input")
    await asyncio.wait_for(starts.get(), 5)
    base = f"/api/sessions/{session.id}/submission"
    collection = f"/api/sessions/{session.id}/submissions"
    _, foreign = await create_account(db, username="other-owner")
    originals = {}
    async with session_client(manager, session) as http, session_socket(manager, session) as send:
        for index, identity in enumerate(("a/b", "a%2Fb", "中文 +%?#&=/attachments/f", "a/recovery",
                                          "/close-handoff", "/", "😀" * 128, "�", "recovery", "close-handoff", "attachments",
                                          "ab\nc", "ab\nc/", "a", "a?/b", "a#/b")):
            file = save_upload(session.id, "original.txt", identity.encode(), user_id=session.user_id)
            body = {"client_request_id": identity, "content": identity, "expected_backend": "codex",
                    "attachment_ids": [file.id]}
            if index % 2:
                reply = await send({"session_id": session.id, **body})
            else:
                reply = (await http.post(collection, json=body)).json()
            assert reply["accepted"] and reply["client_request_id"] == identity
            originals[identity] = reply["request_id"], file.id
        await manager.drain_turns()

        for identity in ("recovery", "close-handoff", "attachments"):
            assert (await http.get(f"{collection}/{identity}")).json()["request_id"] == originals[identity][0]
        assert (await http.get(collection + "/a%252Fb")).json()["request_id"] == originals["a%2Fb"][0]
        # Neither stripping nor appending a slash may redirect to a shorter ID.
        legacy = collection + "/ab%0Ac"
        short_request, short_file = originals["ab\nc"]
        assert (await http.get(legacy)).json()["request_id"] == short_request
        ambiguous = [
            ("GET", legacy + "%2F"),
            ("POST", legacy + "%2Fclose-handoff%2F"),
            ("GET", legacy + f"%2Fattachments%2F{short_file}%2F"),
            ("DELETE", legacy + "%2Frecovery%2F"),
            ("GET", collection + "/a%3F%2Fb"),
            ("GET", collection + "/a%23%2Fb"),
        ]
        responses = [await http.request(method, path, follow_redirects=True) for method, path in ambiguous]
        assert [response.status_code for response in responses] == [404] * len(ambiguous)
        assert all(not response.history for response in responses)
        remaining = set(originals)
        for identity, (request_id, attachment_id) in originals.items():
            query = {"client_id": identity}
            attachment = f"{base}/attachments/{attachment_id}"
            if identity == "a/b":
                operations = [("GET", base), ("POST", base + "/close-handoff"),
                              ("GET", attachment), ("DELETE", base + "/recovery")]
                for method, path in operations:
                    denied = await http.request(method, path, params=query, headers={"Authorization": f"Bearer {foreign}"})
                    assert denied.status_code == 404
                    wrong = await http.request(method, path.replace(session.id, other.id), params=query)
                    assert wrong.status_code == (409 if path == attachment else 404)
                assert (await http.get(attachment, params={"client_id": "a%2Fb"})).status_code == 409
            status = await http.get(base, params=query)
            assert status.status_code == 200, status.text
            receipt = status.json()
            assert receipt["request_id"] == request_id and receipt["client_request_id"] == identity
            assert receipt["execution"]["recoverable_input"]
            assert (await http.post(base + "/close-handoff", params=query)).json() == receipt
            assert (await http.get(attachment, params=query)).content == identity.encode()
            assert (await http.delete(base + "/recovery", params=query)).status_code == 204
            remaining.remove(identity)
            page = (await http.get(collection)).json()
            assert {item["client_request_id"] for item in page["items"]} == remaining


async def test_ambiguous_submission_urls_cannot_select_another_receipt(runtime):
    from server.attachments import save_upload

    manager, _, session, _, _, _ = runtime
    file = save_upload(session.id, "saved.txt", b"private", user_id=session.user_id)
    await _submit_paused(manager, session.id, "Replacement", "�", attachment_ids=[file.id])
    await manager.drain_turns()
    base = f"/api/sessions/{session.id}/submission"
    async with session_client(manager, session) as http:
        legacy = base + "s/%EF%BF%BD"
        assert (await http.get(legacy)).json()["client_request_id"] == "�"
        assert (await http.get(f"{legacy}%2Fattachments%2f{file.id}")).status_code == 422
        for suffix in ("%2F", "%2F%2F", f"%2Fattachments%2F{file.id}%2F"):
            assert (await http.get(legacy + suffix, follow_redirects=True)).status_code == 404
        assert (await http.delete(legacy + "%2Frecovery%2F", follow_redirects=True)).status_code == 404
        for method, suffix in (("GET", ""), ("POST", "/close-handoff"), ("DELETE", "/recovery"),
                               ("GET", f"/attachments/{file.id}")):
            assert (await http.request(method, f"{base}s/%FF{suffix}")).status_code == 422
            for query in ("client_id=%FF", "client_id=x&client_id=%EF%BF%BD", "client_id=", "client_id=" + "x" * 129):
                assert (await http.request(method, f"{base}{suffix}?{query}")).status_code == 422
        assert (await http.delete(legacy + "/recovery")).status_code == 204


async def test_browser_result_status_uses_committed_terminal(runtime):
    manager, db, session, _, _, _ = runtime
    reply = await submit_client_message(manager, session.id, "One short response", [], "finished", wiki_mode=None)
    await wait_dispatch_idle(manager, session.id)
    await manager.drain_turns()
    status = await submission_status(manager, session.id, "finished")
    assert status["execution"]["state"] == "done"
    assert status["outcome"]["request_id"] == reply["request_id"]
    assert status["execution"]["recoverable_input"] is False
    assert not (await db.list_recoverable_submissions(session.id))[0]
    # Emulate a legacy terminal without rewriting its identity or delivery proof.
    marker = "synthetic-submission-detail-" * 40
    detail = f"Provider denied\nProxy-Authorization: Basic {marker}\nregion=east"
    detail += "\n" + json.dumps({"X-Service-Cookie": marker, "count": 47})
    key = (session.id, reply["request_id"])
    async with db.transaction() as tx:
        await tx.execute("UPDATE messages SET content=json_set(content, '$.message', ?) "
                         "WHERE session_id=? AND terminal_request_id=?", (detail, *key))
    recovered = await submission_status(manager, session.id, "finished")
    assert recovered["execution"] == status["execution"]
    assert recovered["outcome"]["request_id"] == reply["request_id"]
    assert "synthetic-submission" not in json.dumps(recovered)
    assert "region=east" in recovered["outcome"]["message"]
    async with db.transaction(write=False) as tx:
        raw = await tx.fetch_one("SELECT content FROM messages WHERE session_id=? AND terminal_request_id=?", key)
    assert json.loads(raw[0])["message"] == detail


@pytest.mark.parametrize("committed_before_error", [False, True])
async def test_lost_claim_commit_ack_never_starts_a_model_and_retains_input(tmp_path, committed_before_error):
    evidence = _crash_submission_commit(tmp_path, "claim", committed_before_error)
    db = Database(evidence["database"])
    await db.initialize()
    deps.set_user_manager(UserManager(db))
    try:
        original = await db.get_client_submission(evidence["session_id"], "confirm")
        assert original["execution_state"] == ("running" if committed_before_error else "pending")
        assert original["request_id"] == evidence["request_id"]
        assert original["payload"]["operation"]["content"] == "Retain responsibility 中文\nKeep the exact input."
        manager = SessionManager()
        await manager.initialize(db)
        status = await submission_status(manager, evidence["session_id"], "confirm")
        assert status["accepted"] is True
        assert status["request_id"] == evidence["request_id"]
        assert status["execution"]["state"] == ("unknown" if committed_before_error else "withdrawn")
        assert status["execution"]["recoverable_input"] is (not committed_before_error)
        assert status["input"]["content"] == "Retain responsibility 中文\nKeep the exact input."
        duplicate = await submit_client_message(
            manager, evidence["session_id"], status["input"]["content"], [], "confirm", wiki_mode=None,
        )
        assert duplicate == status
        assert manager.dispatch_snapshot(evidence["session_id"])["items"] == []
        assert not await db.load_messages(evidence["session_id"])
    finally:
        await db.close()


async def test_recovery_attachments_are_bound_to_saved_bytes_and_owner(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.attachments import save_upload
    from server.config import settings
    from server.deps import get_session_manager
    from server.routers.sessions import router

    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    db = Database(":memory:")
    await db.initialize()
    _, bearer = await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "files", str(tmp_path), backend="codex")
    file = save_upload(session.id, "source.txt", b"original", user_id=session.user_id)
    await _submit_paused(manager, session.id, "Full input", "with-file", attachment_ids=[file.id])
    await manager.drain_turns()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test", headers={"Authorization": f"Bearer {bearer}"}) as client:
        try:
            endpoint = f"/api/sessions/{session.id}/submissions/with-file/attachments/{file.id}"
            response = await client.get(endpoint)
            assert response.status_code == 200 and response.content == b"original"
            file.path.write_bytes(b"modified")  # same length; size alone cannot validate this
            assert (await client.get(endpoint)).status_code == 409
            file.path.unlink()
            assert (await client.get(endpoint)).status_code == 409
            _, foreign_bearer = await create_account(db, username="another-owner")
            client.headers["Authorization"] = f"Bearer {foreign_bearer}"
            assert (await client.get(endpoint)).status_code == 404
        finally:
            await db.close()


async def test_unknown_resubmission_hides_only_its_own_attachment_only_input(runtime, tmp_path):
    from server.attachments import save_upload

    manager, db, first, _, _, _ = runtime
    other, _ = await create_account(db, username="other-owner", extra_roots=[tmp_path])
    agent = await db.get_system_agent(other["id"])
    second = await manager.create_session(agent["id"], "Other", str(tmp_path), backend="codex")
    for session in (first, second):
        file = save_upload(session.id, "source.txt", b"original", user_id=session.user_id)
        reply = await _submit_paused(manager, session.id, "", "same-id", attachment_ids=[file.id])
        assert await manager.cancel_request(session.id, reply["request_id"])

    await db.admit_client_submission(
        first.id, "new-id", "digest", "retry", payload={"content": "Edited", "attachment_ids": []},
        receipt={"accepted": True}, recovery_of="same-id",
    )
    assert await db.claim_client_submission(first.id, "retry", "retry", manager._dispatch_generation)
    await db.complete_client_submission(first.id, "retry", owner="retry", state="unknown")
    async with session_client(manager, first) as client:
        url = f"/api/sessions/{first.id}/submissions"
        original = (await client.get(f"{url}/same-id")).json()
        assert original["recovered_by_client_id"] == "new-id"
        assert not original["execution"]["recoverable_input"]
        retry, = (await client.get(url)).json()["items"]
        assert retry["client_request_id"] == "new-id"
        assert retry["execution"]["state"] == "unknown"
        assert (await client.get(f"{url}/new-id")).json()["recovery_of_client_id"] == "same-id"
        assert (await client.get(f"/api/sessions/{second.id}/submissions")).status_code == 404
    async with session_client(manager, second) as client:
        saved, = (await client.get(f"/api/sessions/{second.id}/submissions")).json()["items"]
        assert saved["client_request_id"] == "same-id"
        assert saved["preview"] == "" and saved["attachment_count"] == 1
        assert saved["execution"]["recoverable_input"]


async def test_current_format_preserves_a_receipt_without_inventing_missing_input(tmp_path):
    import sqlite3

    path = str(tmp_path / "legacy.db")
    db = Database(path)
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "legacy", str(tmp_path), backend="codex")
    await db.close()
    with sqlite3.connect(path) as legacy:
        legacy.execute("INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,receipt,execution_state) "
                       "VALUES(?,?,?,?,?,'unknown')", (session.id, "legacy", "digest", "legacy-request", '{"accepted":true,"disposition":"accepted"}'))
    legacy.close()
    reopened = Database(path)
    await reopened.initialize()
    deps.set_user_manager(UserManager(reopened))
    restored = SessionManager()
    await restored.initialize(reopened)
    try:
        status = await submission_status(restored, session.id, "legacy")
        assert status["accepted"] is True
        assert status["execution"]["state"] == "unknown"
        assert status["execution"]["recoverable_input"] is False
        assert "input" not in status
        assert not (await reopened.list_recoverable_submissions(session.id))[0]
    finally:
        await reopened.close()


async def test_close_waits_for_the_owned_submission_completion(runtime, monkeypatch):
    manager, db, session, _, starts, _ = runtime
    complete = db.record_terminal
    start = manager.start_message
    committed, release, notified = asyncio.Event(), asyncio.Event(), asyncio.Event()
    attempts = 0
    receipts = []

    async def capture_receipt(*args, **kwargs):
        receipt = await start(*args, **kwargs)
        receipts.append(receipt)
        return receipt

    async def acknowledge_after_release(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        result = await complete(*args, **kwargs)
        committed.set()
        await release.wait()
        return result

    async def observe(event):
        if event.get("type") == "result" and event.get("session_id") == session.id:
            notified.set()

    manager.on_broadcast("completion-close-prefix", observe)
    monkeypatch.setattr(manager, "start_message", capture_receipt)
    monkeypatch.setattr(db, "record_terminal", acknowledge_after_release)
    reply = await submit_client_message(manager, session.id, "Keep responsibility", [], "recorder", wiki_mode=None)
    await asyncio.wait_for(committed.wait(), 5)
    assert not notified.is_set()
    stored = await db.get_client_submission(session.id, "recorder")
    assert stored["execution_state"] == "done"
    assert stored["request_id"] == reply["request_id"]
    waiting = asyncio.create_task(receipts[0].wait())
    closing = asyncio.create_task(db.close())
    try:
        await asyncio.sleep(0)
        assert not closing.done()
        assert not waiting.done()
        release.set()
        completion = await asyncio.wait_for(waiting, 5)
        await asyncio.wait_for(closing, 5)
        assert completion.request_id == reply["request_id"]
        assert completion.outcome.status == "success"
        assert completion.recording_state == "committed"
        assert attempts == 1
        assert starts.qsize() == 1
    finally:
        release.set()
        await asyncio.wait_for(waiting, 5)
        await asyncio.wait_for(closing, 5)
        manager.remove_broadcast("completion-close-prefix")


async def test_running_steer_notice_survives_its_parents_success_until_dismissed(runtime):
    from server.sessions.client_submissions import input_digest
    from server.submission_models import CodexNativeInputEvidence

    manager, db, session, _, starts, _ = runtime
    payload = {"content": "Correction", "attachment_ids": [], "wiki_mode": None}
    await db.admit_client_submission(
        session.id, "correction", input_digest(payload), "steer", payload=payload,
        receipt={"accepted": True, "disposition": "steered"},
    )
    assert await db.claim_client_submission(session.id, "steer", "parent", manager._dispatch_generation)
    await db.record_native_input(session.id, "steer", CodexNativeInputEvidence(
        input_id="steer", kind="steer", attempt_id="attempt", connection_generation="connection",
        thread_id="thread", target_turn_id="turn", rpc_id="rpc", state="unknown",
    ))
    await db.record_terminal(
        request_id="parent", session_id=session.id, seq=0, role="system", type="result",
        content={"request_id": "parent", "status": "success"}, created_at="2026-10-20T00:00:00Z",
    )
    status = await submission_status(manager, session.id, "correction")
    assert status["execution"]["state"] == "running"
    assert status["execution"]["delivery_state"] == "unknown"
    assert not status["execution"]["recoverable_input"]
    assert await submit_client_message(manager, session.id, "Correction", [], "correction", wiki_mode=None) == status
    assert starts.empty()
    async with session_client(manager, session) as client:
        url = f"/api/sessions/{session.id}/submissions"
        notice, = (await client.get(url)).json()["items"]
        assert notice["client_request_id"] == "correction"
        assert (await client.delete(f"{url}/correction/recovery")).status_code == 204
        assert not (await client.get(url)).json()["items"]
        original = (await client.get(f"{url}/correction")).json()
        assert original["execution"]["delivery_state"] == "unknown"


async def test_restart_keeps_uncertain_steer_unknown_even_when_its_parent_has_a_result(tmp_path):
    evidence = _lose_submission_process(tmp_path, "steer")
    db = Database(evidence["database"])
    await db.initialize()
    deps.set_user_manager(UserManager(db))
    manager = SessionManager()
    await manager.initialize(db)
    try:
        status = await submission_status(manager, evidence["session_id"], "steer")
        assert status["request_id"] == evidence["request_id"]
        assert status["execution"]["state"] == "unknown"
        assert status["execution"]["reason_code"] == "steer_delivery_unknown"
        assert status["execution"]["recoverable_input"] is False
        assert len((await db.list_recoverable_submissions(evidence["session_id"]))[0]) == 1
        assert manager.dispatch_snapshot(evidence["session_id"])["items"] == []
        denied = await submit_client_message(manager, evidence["session_id"], "Another writer", [], "after-steer", wiki_mode=None)
        assert denied["accepted"] is False and "process exit is unconfirmed" in denied["message"]
    finally:
        await db.close()


def _crash_submission_commit(tmp_path, operation, committed_before_error):
    proof = tmp_path / "commit-proof.json"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", str(Path(__file__).resolve()),
         "-o", "python_functions=_submission_commit_failure_child"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15,
        env={**os.environ, "OCTOPUS_TEST_SUBMISSION_COMMIT_PROOF": str(proof),
             "OCTOPUS_TEST_SUBMISSION_COMMIT_OPERATION": operation,
             "OCTOPUS_TEST_SUBMISSION_COMMIT_MODE": str(int(committed_before_error)), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 70, result.stdout + result.stderr
    evidence = json.loads(proof.read_text())
    assert not proof.with_suffix(".returned").exists()
    return evidence


@pytest.mark.parametrize("operation", ["delivery", "completion"])
@pytest.mark.parametrize("committed_before_error", [False, True])
async def test_submission_commit_failure_stops_the_process_and_restart_reads_actual_state(tmp_path, operation, committed_before_error):
    evidence = _crash_submission_commit(tmp_path, operation, committed_before_error)
    db = Database(evidence["database"])
    await db.initialize()
    deps.set_user_manager(UserManager(db))
    try:
        # Inspect the cold committed fact before SessionManager performs restart recovery.
        row = await db.get_client_submission(evidence["session_id"], "confirm")
        assert row["client_id"] == "confirm"
        assert row["request_id"] == evidence["request_id"]
        assert row["execution_owner"] == evidence["request_id"]
        assert row["payload"]["operation"]["content"] == "Retain responsibility 中文\nKeep the exact input."
        completed = operation == "completion" and committed_before_error
        uncertain_delivery = operation == "delivery" and committed_before_error
        assert row["execution_state"] == ("done" if completed else "running")
        assert row["reason_code"] == ("steer_delivery_unknown" if uncertain_delivery else None)

        restored = SessionManager()
        await restored.initialize(db)
        status = await submission_status(restored, evidence["session_id"], "confirm")
        assert status["accepted"] is True
        assert status["session_id"] == evidence["session_id"]
        assert status["client_request_id"] == "confirm"
        assert status["request_id"] == evidence["request_id"]
        assert status["input"] == {"kind": "message", "content": "Retain responsibility 中文\nKeep the exact input.",
                                   "attachment_ids": [], "attachments": [], "wiki_mode": "auto"}
        assert status["execution"]["state"] == ("done" if completed else "unknown")
        assert status["execution"]["execution_owner_request_id"] == evidence["request_id"]
        assert status["execution"]["recoverable_input"] is False
        expected_reason = "steer_delivery_unknown" if uncertain_delivery else "service_restart_execution_unknown"
        assert status["execution"]["reason_code"] == (None if completed else expected_reason)
        duplicate = await submit_client_message(restored, evidence["session_id"], status["input"]["content"], [], "confirm", wiki_mode=None)
        assert duplicate == status
        if not completed:
            with pytest.raises(ValueError, match="process exit is unconfirmed"):
                await restored.start_message(evidence["session_id"], "Another writer")
        messages = await db.load_messages(evidence["session_id"])
        assert len(messages) == int(completed)
        if completed:
            assert status["outcome"]["request_id"] == evidence["request_id"]
            assert status["outcome"]["status"] == "success"
    finally:
        await db.close()


async def _submission_commit_failure_child(tmp_path, monkeypatch):
    """Selected only by the parent subprocess to observe real fail-stop."""
    proof = Path(os.environ["OCTOPUS_TEST_SUBMISSION_COMMIT_PROOF"])
    operation = os.environ["OCTOPUS_TEST_SUBMISSION_COMMIT_OPERATION"]
    committed_before_error = os.environ["OCTOPUS_TEST_SUBMISSION_COMMIT_MODE"] == "1"
    path = str(proof.with_suffix(".db"))
    db = Database(path)
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "confirmation", str(tmp_path), backend="codex")
    reply = await _submit_paused(manager, session.id, "Retain responsibility 中文\nKeep the exact input.", "confirm")
    assert reply["accepted"] is True
    request = reply["request_id"]
    if operation != "claim":
        assert await db.claim_client_submission(session.id, request, request, manager._dispatch_generation)
    commit = db.conn.commit

    async def failed_commit():
        if committed_before_error:
            await commit()
        proof.write_text(json.dumps({"database": path, "session_id": session.id, "request_id": request}))
        raise OSError("submission commit outcome cannot be acknowledged")

    monkeypatch.setattr(db.conn, "commit", failed_commit)
    if operation == "claim":
        await db.claim_client_submission(session.id, request, request, manager._dispatch_generation)
    elif operation == "delivery":
        await db.set_steer_delivery(session.id, request, confirmed=False)
    else:
        await db.record_terminal(
            request_id=request, session_id=session.id, seq=0, role="system", type="result",
            content={"request_id": request, "status": "success"}, created_at="2026-10-23T00:00:00Z",
        )
    proof.with_suffix(".returned").touch()
    raise AssertionError("An unconfirmed submission commit returned to the caller")


async def test_uncertain_steer_write_is_owned_saved_and_never_requeued(runtime, tmp_path, monkeypatch):
    from server.harness.claude_code import ClaudeDriver
    from server.harness.run import HarnessRun

    manager, db, session, _, starts, _ = runtime
    ready, changed = asyncio.Event(), asyncio.Event()
    frames, finish = tmp_path / "received-frame.json", tmp_path / "finish-parent"
    code = (
        "import json,sys,time\n"
        "from pathlib import Path\n"
        "json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'type':'thread.started','thread_id':'uncertain-steer'}),flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Ready'}}),flush=True)\n"
        "frame=json.loads(sys.stdin.readline())\n"
        "Path(sys.argv[1]).write_text(json.dumps(frame))\n"
        "while not Path(sys.argv[2]).exists(): time.sleep(.01)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
    )

    def argv(context):
        starts.put_nowait(context)
        return [sys.executable, "-u", "-c", code, str(frames), str(finish)], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, build_turn_argv=argv, new_driver=ClaudeDriver, can_steer=True, reusable=True,
    ))
    attempted = []
    write = HarnessRun.write_steering_input
    initial = None

    async def lose_frame_ack(backend, scope, data, **kwargs):
        text = json.loads(data)["message"]["content"]
        if text != "Do not send twice":
            await write(backend, scope, data, **kwargs)
            return
        stored = await db.get_client_submission(session.id, "live-steer")
        assert stored["execution_owner"] == initial.request_id
        assert stored["reason_code"] == "steer_delivery_unknown"
        attempted.append(text)
        await write(backend, scope, data, **kwargs)
        raise OSError("write acknowledgement lost")

    async def observe(event):
        if event.get("session_id") == session.id:
            if event.get("type") == "assistant_text":
                ready.set()
            if event.get("type") == "dispatch_state":
                changed.set()

    monkeypatch.setattr(HarnessRun, "write_steering_input", lose_frame_ack)
    manager.on_broadcast("uncertain-steer-observer", observe)
    try:
        initial = await manager.start_message(session.id, "Original task")
        await asyncio.wait_for(ready.wait(), 5)
        reply = await submit_client_message(manager, session.id, "Do not send twice", [], "live-steer", wiki_mode=None)
        assert reply["accepted"] is True and reply["disposition"] == "steered"
        async with asyncio.timeout(5):
            while True:
                changed.clear()
                status = await submission_status(manager, session.id, "live-steer")
                if status["execution"]["state"] == "unknown":
                    break
                await changed.wait()
        async with asyncio.timeout(5):
            while not frames.exists():
                await asyncio.sleep(.01)
        assert json.loads(frames.read_text())["message"]["content"] == "Do not send twice"
        assert attempted == ["Do not send twice"]
        assert manager.dispatch_snapshot(session.id)["items"] == []
        finish.touch()
        assert (await asyncio.wait_for(initial.wait(), 5)).outcome.status == "success"
        status = await submission_status(manager, session.id, "live-steer")
        assert status["execution"]["state"] == "unknown"
        assert status["execution"]["reason_code"] == "steer_delivery_unknown"
        assert status["execution"]["execution_owner_request_id"] == initial.request_id
        assert status["input"]["content"] == "Do not send twice"
        duplicate = await submit_client_message(manager, session.id, "Do not send twice", [], "live-steer", wiki_mode=None)
        assert duplicate["request_id"] == reply["request_id"]
        assert duplicate["execution"]["state"] == "unknown"
        assert attempted == ["Do not send twice"]
        assert starts.qsize() == 1
        assert manager.dispatch_snapshot(session.id)["items"] == []
    finally:
        finish.touch()
        manager.remove_broadcast("uncertain-steer-observer")
