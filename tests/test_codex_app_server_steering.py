"""Human steering through browser admission, the owned host and saved evidence."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server.applications import ApplicationManager
from server.db.base import DatabaseBusy
from server.deps import get_session_manager, get_user_manager
from server.harness import HarnessRun
from server.mcp_identity import McpScope
from server.routers import sessions
from server.sessions.client_submissions import submission_status, submit_client_message
from server.sessions.handoff import begin_ticket_batch
from tests import native_app_server as native_tests
from tests.native_app_server import active_root, wait_until
from tests.request_metrics import outcomes as outcomes
from tests.session_runtime import wait_dispatch_idle
from tests.websocket_client import connection, receipt_frame

native_runtime = native_tests.native_runtime


async def test_model_change_during_preparation_queues_corrections_on_the_original_root(
    native_runtime, tmp_path, monkeypatch,
):
    manager, _, session, mode, starts, events = native_runtime
    app = FastAPI()
    app.include_router(sessions.router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    token = await get_user_manager().issue_token(session.user_id)
    url = f"/api/sessions/{session.id}"
    captured, release = asyncio.Event(), asyncio.Event()
    resolve = manager._resolve_credential

    async def after_capture(configured, agent, harness):
        captured.set()
        await release.wait()
        return await resolve(configured, agent, harness)

    monkeypatch.setattr(manager, "_resolve_credential", after_capture)
    mode[0] = "steer_wait"
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test",
                           headers={"Authorization": "Bearer " + token}) as client, connection(manager, token) as socket:
        root = await submit_client_message(manager, session.id, "Wait for the helper", [], "root", wiki_mode=None)
        try:
            await asyncio.wait_for(captured.wait(), 3)
            updated = await client.patch(url, json={"expected_backend": "codex",
                "expected_configuration_version": session.configuration_version, "model": "next-model"})
            assert updated.status_code == 200, updated.text
        finally:
            release.set()
        await native_tests.until(lambda: any(e["type"] == "tool_use" for e in events))
        assert len(starts) == 1 and starts[0].model is None
        assert json.loads((tmp_path / "native-selected.json").read_text())["model"] == "fixture"
        detail = (await client.get(url)).json()
        snapshot = detail["dispatch_state"]
        assert snapshot["active_request_id"] == root["request_id"]
        assert snapshot["input_action"] == detail["input_action"] == "configuration_changed"
        assert not detail["can_steer"]
        async with asyncio.timeout(3):
            while True:
                state = (await receipt_frame(socket[1], "dispatch_state"))["dispatch_state"]
                assert state["input_action"] != "steer"
                if state["input_action"] == "configuration_changed":
                    assert state["active_request_id"] == root["request_id"]
                    break
        queued = (await client.post(f"{url}/submissions", json={
            "content": "Apply the new model", "expected_backend": "codex", "client_request_id": "correction",
        })).json()
        assert queued["disposition"] == "accepted"
        waiting = (await client.get(url)).json()["dispatch_state"]
        assert [item["request_id"] for item in waiting["items"]] == [queued["request_id"]]
        mode[0] = "normal"
        (tmp_path / "native-finish").touch()
        await wait_dispatch_idle(manager, session.id)
        assert [start.model for start in starts] == [None, "next-model"]
        assert not (tmp_path / "native-steers.jsonl").exists()


async def test_agent_prompt_commit_revokes_idle_native_wait(native_runtime, tmp_path):
    from server.agent_manager import AgentManager
    from server.sessions.presentation import session_info

    manager, database, session, mode, _, events = native_runtime
    agents = AgentManager(database)
    await active_root(native_runtime, tmp_path)
    update = manager.agent_configuration_committed
    await agents.update_agent(session.agent_id, name="Renamed", configuration_committed=update)
    before = manager.dispatch_snapshot(session.id)
    assert before["input_action"] == "steer"
    await agents.update_agent(session.agent_id, system_prompt="New directions", configuration_committed=update)
    await native_tests.until(lambda: any(e.get("input_action") == "configuration_changed"
                                         for e in events if e["type"] == "status"))
    after = manager.dispatch_snapshot(session.id)
    assert after["revision"] > before["revision"]
    assert after["input_action"] == session_info(session).input_action == "configuration_changed"
    await native_tests.until(lambda: any(e.get("dispatch_state") == after for e in events))
    assert any(e["type"] == "status" and e.get("revision") == after["revision"] and not e["can_steer"]
               for e in events)
    queued = await submit_client_message(manager, session.id, "Next", [], "next", wiki_mode=None)
    assert queued["disposition"] == "accepted"
    mode[0] = "normal"
    (tmp_path / "native-finish").touch()
    await wait_dispatch_idle(manager, session.id)
    assert not (tmp_path / "native-steers.jsonl").exists()


async def test_human_input_steers_the_bound_root_during_native_wait(native_runtime, tmp_path):
    manager, database, session, mode, starts, events = native_runtime
    from server.sessions.presentation import session_info
    assert session_info(session).can_steer is True
    first = await active_root(native_runtime, tmp_path)
    assert session_info(session).input_action == manager.dispatch_snapshot(session.id)["input_action"] == "steer"
    assert any(event.get("input_action") == "steer" and event.get("can_steer")
               for event in events if event["type"] == "status")
    submitted = await submit_client_message(manager, session.id, "Use the other file", [], "correction", wiki_mode=None)
    assert submitted["disposition"] == "steered"

    async def accepted():
        saved = await submission_status(manager, session.id, "correction")
        return any(item["state"] == "accepted" for item in saved["execution"]["native_inputs"])

    await wait_until(accepted)
    assert not (await database.list_recoverable_submissions(session.id))[0]
    duplicate = await submit_client_message(manager, session.id, "Use the other file", [], "correction", wiki_mode=None)
    assert duplicate["request_id"] == submitted["request_id"]
    frames = [json.loads(line) for line in (tmp_path / "native-steers.jsonl").read_text().splitlines()]
    assert len(frames) == 1
    assert frames[0]["params"] == {"threadId": "exact-native-thread", "expectedTurnId": "turn-1",
        "input": [{"type": "text", "text": "Use the other file"}], "clientUserMessageId": submitted["request_id"]}
    assert len(starts) == 1
    (tmp_path / "native-finish").touch()
    await wait_dispatch_idle(manager, session.id)
    saved = await submission_status(manager, session.id, "correction")
    assert saved["execution"]["execution_owner_request_id"] == first["request_id"]
    assert saved["execution"]["native_inputs"][0]["state"] == "accepted"
    assert "processing" in saved["message"].lower()
    assert not saved["execution"]["recoverable_input"]
    notices, _ = await database.list_recoverable_submissions(session.id)
    assert not notices


@pytest.mark.parametrize("lock", [
    "none", "first_read", "until_settlement", "past_recovery", "many_steers",
    "app_discovery", "app_read", "app_write", "app_publish", "older_paused", "outside_snapshot", "newer_before_projection",
])
async def test_failed_codex_owner_recovers_both_original_receipts(native_runtime, tmp_path, monkeypatch, lock):
    manager, database, session, mode, starts, events = native_runtime
    mode[0] = "steer_lost" if lock == "until_settlement" else "control_output"
    paused = lock in {"older_paused", "outside_snapshot", "newer_before_projection"}
    contested_app_read = {"app_discovery": 1, "app_read": 2}.get(lock)
    app_contention = contested_app_read is not None or lock in {"app_write", "app_publish"}
    recovery_blocked = lock == "past_recovery" or app_contention
    older = None
    if paused:
        await manager.interrupt(session.id)
        assert manager.dispatch_snapshot(session.id)["paused"]
        older = await manager.start_message(session.id, "Older paused build", source="bg")
        if lock == "outside_snapshot":
            await database.admit_client_submission(session.id, "outside", "outside-digest", "outside-request",
                payload={"operation": {"kind": "message", "content": "Unregistered input", "attachment_ids": []}},
                receipt={"accepted": True, "disposition": "accepted"})
    root = await manager.start_message(session.id, "Root input", client_request_id="root")
    await native_tests.until(lambda: session._steer_open)
    owner = manager._session_owners[id(session)]
    steer = await manager.start_message(session.id, "Steer input", steerable=True, client_request_id="steer")
    assert steer.disposition == "steered"
    if lock == "until_settlement":
        await native_tests.until(lambda: any(frame.get("method") == "turn/steer" for frame in native_tests.wire_frames(tmp_path)))
        frame, = [frame for frame in native_tests.wire_frames(tmp_path) if frame.get("method") == "turn/steer"]
        native_tests.inject(tmp_path, {"id": frame["id"], "result": {"turnId": "turn-1"}})
    await native_tests.until(lambda: owner.runtime.steer is None and any(event["type"] == "steered" for event in events))
    confirmed = await database.get_submission_for_request(session.id, steer.request_id)
    assert (confirmed["delivery_state"], confirmed["execution_owner"]) == ("confirmed", root.request_id)
    more_steers = []
    if lock == "many_steers":
        for index in range(5):
            prompt = f"Confirmed steering {index}"
            current = await manager.start_message(session.id, prompt, steerable=True)
            assert current.disposition == "steered"
            more_steers.append(current)
            await native_tests.until(lambda prompt=prompt: any(
                event["type"] == "steered" and event.get("content") == prompt for event in events
            ))
    unknown = None
    if lock == "until_settlement":
        unknown = await manager.start_message(session.id, "Steer with no acknowledgment", steerable=True)
        assert unknown.disposition == "steered"
        unknown_done = await asyncio.wait_for(unknown.wait(), 3)
        assert unknown_done.state == "unavailable" and unknown_done.outcome is None

    entered, release = asyncio.Event(), asyncio.Event()
    record_terminal, commit = database.record_terminal, database.conn.commit
    transaction, read_terminal = database.transaction, database.get_terminal_record
    complete_submission = database.complete_client_submission
    committing_root = False
    busy_reads = 0
    lock_attempts = 0
    lock_timeouts = 0
    holder = None
    locked, unlock = asyncio.Event(), asyncio.Event()
    app_holder = None
    app_locked, app_unlock = asyncio.Event(), asyncio.Event()
    app_task = None
    app_reads = app_timeouts = 0

    app_dir = tmp_path / "retained-build"
    app_dir.mkdir()
    (app_dir / "index.html").write_text("<p>Committed build</p>")
    now = datetime.now(UTC).isoformat()
    await database.save_application(app_id="retained-build", name="Retained build", app_dir=str(app_dir),
                                    created_at=now, updated_at=now, user_id=session.user_id, session_id=session.id)
    apps = ApplicationManager()
    apps.bind(manager, database)
    app_finished = asyncio.Event()

    async def app_completion(session_id, completion):
        nonlocal app_task
        if completion.input_request_id == root.request_id:
            app_task = asyncio.current_task()
            try:
                await apps._on_completion(session_id, completion)
            finally:
                app_finished.set()

    manager.on_request_complete(apps.BROADCAST_KEY, app_completion)

    async def mark_terminal(**message):
        nonlocal committing_root
        committing_root = message["request_id"] == root.request_id
        try:
            return await record_terminal(**message)
        finally:
            committing_root = False

    async def hold_commit():
        await commit()
        if committing_root and database._write_owner is owner.task:
            entered.set()
            await release.wait()

    async def hold_lock(acquired, release_lock):
        async with transaction():
            acquired.set()
            await release_lock.wait()

    @asynccontextmanager
    async def time_lock_access(*, write=True, **options):
        nonlocal lock_attempts, lock_timeouts, app_holder, app_reads, app_timeouts
        task = asyncio.current_task()
        cleanup = task is owner.state_cleanup
        publication = lock == "app_publish" and task.get_name() == "application-publish-retained-build"
        application = (task is app_task and app_contention) or publication
        if cleanup:
            lock_attempts += 1
            if lock == "until_settlement" and lock_attempts == 2:
                assert busy_reads and holder is not None and not holder.done()
                assert options["lock_timeout"] == 5.0
                unlock.set()
            if lock == "many_steers" and write:
                assert options["lock_timeout"] == 5.0
                options["timeout"] = .5
            if recovery_blocked or (lock != "many_steers" and lock_attempts == 1):
                options["lock_timeout"] = .03
        if application:
            app_reads += not write
            if app_holder is None and (publication or (write if lock == "app_write" else app_reads == contested_app_read)):
                app_holder = asyncio.create_task(hold_lock(app_locked, app_unlock))
                await app_locked.wait()
                options["lock_timeout"] = .03
        try:
            async with transaction(write=write, **options) as tx:
                yield tx
        except DatabaseBusy:
            if cleanup:
                lock_timeouts += 1
                if recovery_blocked and lock_timeouts == 2:
                    unlock.set()
            elif application:
                app_timeouts += 1
                app_unlock.set()
            raise

    async def read_after_lock_timeout(*args, **kwargs):
        nonlocal busy_reads, holder
        if holder is None:
            holder = asyncio.create_task(hold_lock(locked, unlock))
            await locked.wait()
        try:
            return await read_terminal(*args, **kwargs)
        except DatabaseBusy:
            busy_reads += 1
            if lock == "first_read":
                unlock.set()
            raise

    async def confirm_slowly(*args, **kwargs):
        result = await complete_submission(*args, **kwargs)
        if asyncio.current_task() is owner.state_cleanup:
            await asyncio.sleep(.15)
        return result

    project = database.project_application_terminal

    async def admit_before_projection(*args, **kwargs):
        await database.admit_client_submission(session.id, "newer", "newer-digest", "newer-request",
            payload={"operation": {"kind": "message", "content": "Independent newer build", "attachment_ids": []}},
            receipt={"accepted": True, "disposition": "accepted"})
        return await project(*args, **kwargs)

    monkeypatch.setattr(database, "record_terminal", mark_terminal)
    monkeypatch.setattr(database.conn, "commit", hold_commit)
    if not paused and lock != "none":
        monkeypatch.setattr(database, "transaction", time_lock_access)
    if lock == "many_steers":
        monkeypatch.setattr(database, "complete_client_submission", confirm_slowly)
    elif not paused and lock != "none":
        monkeypatch.setattr(database, "get_terminal_record", read_after_lock_timeout)
    if lock == "newer_before_projection":
        monkeypatch.setattr(database, "project_application_terminal", admit_before_projection)
    try:
        native_tests.inject(tmp_path, native_tests.terminal())
        await asyncio.wait_for(entered.wait(), 3)
        owner.task.cancel()
        await asyncio.sleep(0)
        release.set()
        root_done, steer_done = await asyncio.wait_for(asyncio.gather(root.wait(), steer.wait()), 3)
        await asyncio.wait_for(app_finished.wait(), 3)
        assert lock_timeouts == (2 if recovery_blocked else int(lock in {"first_read", "until_settlement"}))
        assert app_timeouts == int(app_contention)
        application = await database.get_application("retained-build")
        blocked_projection = lock in {"outside_snapshot", "newer_before_projection"}
        assert application["status"] == ("building" if blocked_projection else "ready")
        assert application["error"] is None
        assert bool(application["last_built_at"]) is not blocked_projection
        if lock == "app_publish":
            assert any(event.get("type") == "application_updated" and event.get("application_id") == "retained-build"
                       and event["application"]["status"] == "ready" for event in events)
        if older is not None:
            assert older.request_id in root_done.ended_owner_inputs
            assert (await older.wait()).state == "unavailable"
            pending = await database.get_submission_for_request(session.id, older.request_id)
            assert pending["execution_state"] == "pending"
        assert (root_done.input_request_id, steer_done.input_request_id) == (root.request_id, steer.request_id)
        if recovery_blocked:
            assert all(receipt.state == "unavailable" and receipt.outcome is None for receipt in (root_done, steer_done))
            raw = await database.get_submission_for_request(session.id, steer.request_id)
            assert (raw["execution_state"], raw["delivery_state"]) == ("running", "confirmed")
            saved = await submission_status(manager, session.id, "steer")
            assert (saved["execution"]["state"], saved["outcome"]["status"]) == ("done", "success")
            await asyncio.wait_for(asyncio.shield(owner.cleanup), 3)
            database.health.require_healthy()
            return
        for receipt in (root_done, steer_done):
            assert (receipt.state, receipt.recording_state, receipt.notification_state) == (
                "completed", "committed", "unavailable",
            )
            assert receipt.request_id == root.request_id
            assert receipt.outcome.status == "success"
        assert not any(event.get("terminal") for event in events)
        saved = await submission_status(manager, session.id, "steer")
        saved_root = await submission_status(manager, session.id, "root")
        assert saved_root["execution"]["state"] == "done"
        assert saved_root["outcome"] == saved["outcome"]
        assert saved["execution"]["state"] == "done"
        assert saved["execution"]["delivery_state"] == "confirmed"
        assert saved["execution"]["execution_owner_request_id"] == root.request_id
        assert saved["outcome"]["status"] == "success"
        raw = await database.get_submission_for_request(session.id, steer.request_id)
        assert (raw["execution_state"], raw["delivery_state"]) == ("done", "confirmed")
        if more_steers:
            assert lock_attempts == len(more_steers) + 2
            for original in more_steers:
                settled = await asyncio.wait_for(original.wait(), 3)
                assert settled.request_id == root.request_id and settled.outcome == root_done.outcome
        if unknown is not None:
            saved_unknown = await database.get_submission_for_request(session.id, unknown.request_id)
            assert (saved_unknown["execution_state"], saved_unknown["delivery_state"]) == ("unknown", "unknown")
            assert await unknown.wait() == unknown_done
        assert len(starts) == 1
    finally:
        release.set()
        unlock.set()
        app_unlock.set()
        if holder is not None:
            await holder
        if app_holder is not None:
            await app_holder
        apps.shutdown()
    await asyncio.wait_for(asyncio.shield(owner.cleanup), 3)
    database.health.require_healthy()


async def test_rejected_steer_withdrawal_survives_lost_ack(native_runtime, tmp_path, monkeypatch, outcomes):
    from server.sessions.owner import SessionOwnerUnavailable

    manager, database, session, mode, starts, _ = native_runtime
    mode[0] = "steer_reject"
    await active_root(native_runtime, tmp_path)
    correction = await submit_client_message(manager, session.id, "Rejected correction", [], "rejected", wiki_mode=None)
    request_id = correction["request_id"]
    assert correction["disposition"] == "steered"

    async def requeued():
        return any(item["request_id"] == request_id for item in manager.dispatch_snapshot(session.id)["items"])

    await wait_until(requeued)
    complete = database.complete_client_submission

    async def lose_confirmation(sid, original, **kwargs):
        state = await complete(sid, original, **kwargs)
        if original == request_id:
            assert state == "withdrawn"
            raise RuntimeError("withdrawal confirmation lost")
        return state

    monkeypatch.setattr(database, "complete_client_submission", lose_confirmation)
    with pytest.raises(SessionOwnerUnavailable):
        await manager.cancel_request(session.id, request_id)
    await manager.drain_turns()
    row = await database.get_submission_for_request(session.id, request_id)
    assert (row["execution_state"], row["delivery_state"]) == ("withdrawn", "none")
    assert [item["state"] for item in row["native_inputs"]] == ["rejected"]
    assert len(starts) == 1 and not session._pending_queue
    assert [r.outcome for r in outcomes if r.request_id == request_id] == ["not_executed"]


async def test_explicit_rejection_requeues_original_before_later_human_input(native_runtime, tmp_path):
    manager, database, session, mode, starts, events = native_runtime
    mode[0] = "steer_reject"
    await active_root(native_runtime, tmp_path)
    original = await submit_client_message(manager, session.id, "Rejected correction", [], "rejected", wiki_mode=None)

    async def requeued():
        return bool(manager.dispatch_snapshot(session.id)["items"])

    await wait_until(requeued)
    later = await submit_client_message(manager, session.id, "Following input", [], "later", wiki_mode=None)
    assert later["disposition"] == "accepted"
    assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == [original["request_id"], later["request_id"]]
    mode[0] = "normal"
    (tmp_path / "native-finish").touch()
    await wait_dispatch_idle(manager, session.id)
    saved = await submission_status(manager, session.id, "rejected")
    assert saved["request_id"] == original["request_id"]
    assert saved["execution"]["execution_owner_request_id"] == original["request_id"]
    assert [item["state"] for item in saved["execution"]["native_inputs"]] == ["rejected", "accepted"]
    assert len(starts) == 3
    assert [json.loads(line)["input"][0]["text"] for line in (tmp_path / "native-business.jsonl").read_text().splitlines()] == [
        "Wait for the helper", "Rejected correction", "Following input"]
    rows = await database.load_messages(session.id)
    assert [row["content"] for row in rows if row["role"] == "user"] == ["Wait for the helper", "Rejected correction", "Following input"]


async def test_explicit_rejection_requeues_an_independent_build(native_runtime, tmp_path, monkeypatch):
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "steer_reject"
    apps = ApplicationManager()
    builder = tmp_path / "builder"
    builder.mkdir()
    (builder / "index.html").write_text("<p>Root artifact</p>")
    now = datetime.now(UTC).isoformat()
    await database.save_application(app_id="builder", name="Builder", app_dir=str(builder),
                                    created_at=now, updated_at=now, user_id=session.user_id, session_id=session.id)
    apps.bind(manager, database)
    root_observed, claim_waiting, release_claim = (asyncio.Event() for _ in range(3))
    claim = database.claim_client_submission

    async def observe_completion(session_id, completion):
        await apps._on_completion(session_id, completion)
        if completion.input_request_id == root["request_id"]:
            root_observed.set()

    async def hold_independent_claim(session_id, request_id, owner, generation):
        if request_id == correction["request_id"] and owner == request_id:
            claim_waiting.set()
            await release_claim.wait()
        return await claim(session_id, request_id, owner, generation)

    manager.on_request_complete(apps.BROADCAST_KEY, observe_completion)
    try:
        root = await active_root(native_runtime, tmp_path)
        correction = await submit_client_message(manager, session.id, "Rejected build revision", [], "revision", wiki_mode=None)

        async def requeued():
            return any(item["request_id"] == correction["request_id"]
                       for item in manager.dispatch_snapshot(session.id)["items"])

        try:
            assert correction["disposition"] == "steered"
            await wait_until(requeued)
            monkeypatch.setattr(database, "claim_client_submission", hold_independent_claim)
        finally:
            mode[0] = "normal"
            (tmp_path / "native-finish").touch()
        await asyncio.wait_for(claim_waiting.wait(), 3)
        await asyncio.wait_for(root_observed.wait(), 3)
        pending = await database.get_submission_for_request(session.id, correction["request_id"])
        assert (pending["execution_state"], pending["execution_owner"], pending["receipt"]["disposition"]) == ("pending", None, "accepted")
        assert [(proof["kind"], proof["state"]) for proof in pending["native_inputs"]] == [
            ("steer", "rejected"), ("start", "not_sent"),
        ]
        assert (await database.get_committed_terminal(session.id, root["request_id"]))["status"] == "success"
        assert (await database.get_application("builder"))["status"] == "building"
    finally:
        release_claim.set()
        await wait_dispatch_idle(manager, session.id)
        apps.shutdown()


async def test_ninth_input_queues_and_terminal_freezes_writer_before_retirement(native_runtime, tmp_path, monkeypatch):
    manager, database, session, mode, starts, events = native_runtime
    await active_root(native_runtime, tmp_path)
    writing, release, retiring, retired = (asyncio.Event() for _ in range(4))
    record, stop = database.record_native_input, HarnessRun._stop

    async def gate_record(session_id, request_id, evidence, **kwargs):
        if evidence.kind == "steer" and evidence.state == "unknown":
            writing.set()
            await release.wait()
        await record(session_id, request_id, evidence, **kwargs)

    async def gate_retirement(run):
        retiring.set()
        await retired.wait()
        await stop(run)

    monkeypatch.setattr(database, "record_native_input", gate_record)
    monkeypatch.setattr(HarnessRun, "_stop", gate_retirement)
    try:
        replies = [await submit_client_message(manager, session.id, "Correction 1", [], "c1", wiki_mode=None)]
        await asyncio.wait_for(writing.wait(), 3)
        for i in range(2, 11):
            if i == 9:
                assert manager.dispatch_snapshot(session.id)["input_action"] == "steer_pending_limit"
            replies.append(await submit_client_message(manager, session.id, f"Correction {i}", [], f"c{i}", wiki_mode=None))
        assert manager.dispatch_snapshot(session.id)["input_action"] == "queued"
        assert manager.dispatch_snapshot(session.id)["items"][0]["reason_code"] == "steer_pending_limit"
        assert [item["disposition"] for item in replies] == ["steered"] * 8 + ["accepted"] * 2
        assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == [item["request_id"] for item in replies[8:]]
        (tmp_path / "native-finish").touch()
        await asyncio.wait_for(retiring.wait(), 3)
        closing = await submit_client_message(manager, session.id, "After terminal", [], "closing", wiki_mode=None)
        assert closing["disposition"] == "accepted"
        assert len(starts) == 1
        release.set()
        mode[0] = "normal"
    finally:
        release.set()
        retired.set()
    await wait_dispatch_idle(manager, session.id)
    assert not (tmp_path / "native-steers.jsonl").exists()
    assert len(starts) == 12
    delivered = [json.loads(line)["input"][0]["text"] for line in (tmp_path / "native-business.jsonl").read_text().splitlines()]
    assert delivered == ["Wait for the helper", *[f"Correction {i}" for i in range(1, 11)], "After terminal"]
    assert (await submission_status(manager, session.id, "c1"))["request_id"] == replies[0]["request_id"]


@pytest.mark.parametrize("change", ["attachments", "wiki", "model", "background"])
async def test_ineligible_inputs_preserve_ordinary_queue_and_order(native_runtime, tmp_path, change):
    manager, database, session, mode, starts, events = native_runtime
    await active_root(native_runtime, tmp_path)
    files, wiki = [], None
    if change == "attachments":
        from server.attachments import save_upload
        files = [save_upload(session.id, "required.txt", b"Required", user_id=session.user_id).id]
    if change == "wiki":
        wiki = "read"
    if change == "model":
        await manager.update_session_configuration(session.id, {"expected_backend": session.backend, "expected_configuration_version": session.configuration_version, "model": "other-model"}, session.user_id)
    if change == "background":
        receipt = await manager.start_message(session.id, "Background input", source="bg", steerable=True)
        assert receipt.disposition == "accepted"
    else:
        reply = await submit_client_message(manager, session.id, "Ordinary next input", files, "next", wiki_mode=wiki)
        assert reply["disposition"] == "accepted"
        later = await submit_client_message(manager, session.id, "Later correction", [], "later", wiki_mode=None)
        assert later["disposition"] == "accepted"
    assert not (tmp_path / "native-steers.jsonl").exists()
    assert len(starts) == 1
    await manager.interrupt(session.id)
    await wait_until(lambda: _is_inactive(manager, session.id))
    assert manager.dispatch_snapshot(session.id)["items"]


async def _is_inactive(manager, session_id):
    return manager.dispatch_snapshot(session_id)["active_request_id"] is None


@pytest.mark.parametrize("mode_name", ["steer_lost", "steer_internal_error", "steer_user_message"])
async def test_lost_ack_only_accepts_correlated_native_evidence(native_runtime, tmp_path, mode_name):
    manager, database, session, mode, starts, events = native_runtime
    mode[0] = mode_name
    await active_root(native_runtime, tmp_path)
    reply = await submit_client_message(manager, session.id, "Set model to something else", [], "steer", wiki_mode=None)
    assert reply["disposition"] == "steered", "Free text is not a configuration override"

    async def observed():
        saved = await submission_status(manager, session.id, "steer")
        return saved["execution"]["state"] == "unknown" if mode_name != "steer_user_message" else any(
            item["state"] == "accepted" for item in saved["execution"]["native_inputs"])

    await wait_until(observed)
    (tmp_path / "native-finish").touch()
    await wait_dispatch_idle(manager, session.id)
    saved = await submission_status(manager, session.id, "steer")
    assert saved["outcome"]["status"] == "success"
    assert saved["execution"]["state"] == ("done" if mode_name == "steer_user_message" else "unknown")
    assert saved["input"]["content"] == "Set model to something else"
    assert not saved["execution"]["recoverable_input"]
    if mode_name == "steer_user_message":
        assert saved["execution"]["native_inputs"][0]["acceptance_source"] == "user_message"
    await submit_client_message(manager, session.id, saved["input"]["content"], [], "steer", wiki_mode=None)
    assert len(starts) == 1
    assert len((tmp_path / "native-steers.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize(("proof", "scope_candidate"), [("accepted", False), ("rejected", False), ("rejected", True)])
async def test_stop_late_ack_updates_original_without_replaying(native_runtime, tmp_path, monkeypatch, proof, scope_candidate):
    from server.sessions.owner_runtime import OwnerRuntime

    manager, database, session, mode, starts, events = native_runtime
    if scope_candidate:
        mode[0] = "control_output"
        enrolled = await manager.start_message(session.id, "Implement the approved tickets")
        await native_tests.until(lambda: any(frame.get("method") == "turn/start" for frame in native_tests.wire_frames(tmp_path)))
        run = session._run
        scope = McpScope(session.id, user_id=session.user_id, wiki_task_id=run.wiki_task_id,
                         run_lease_id=run.backend.run_lease_id, work_id=run.work_id)
        await begin_ticket_batch(manager, scope)
        native_tests.inject(tmp_path, native_tests.terminal())
        assert (await enrolled.wait()).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)
        await manager.stop_all_held_processes()
        events.clear()

    batch_stops = []
    stop_batch = database.stop_ticket_batch

    async def record_batch_stop(session_id, request_id):
        batch_stops.append((session_id, request_id))
        await stop_batch(session_id, request_id)

    monkeypatch.setattr(database, "stop_ticket_batch", record_batch_stop)
    mode[0] = "steer_late_" + proof
    root = await active_root(native_runtime, tmp_path)
    if scope_candidate:
        row = await database.get_submission_for_request(session.id, root["request_id"])
        assert row["payload"]["ticket_batch_candidate_for"] == enrolled.request_id
    owner_before_steer, release_owner = asyncio.Event(), asyncio.Event()
    consume = OwnerRuntime._consume_runtime

    async def hold_before_steer(runtime, execution, **kwargs):
        await consume(runtime, execution, **kwargs)
        if (proof == "rejected" and runtime.steer is not None and runtime.steer.write is not None
                and (tmp_path / "native-steers.jsonl").exists() and not owner_before_steer.is_set()):
            owner_before_steer.set()
            await release_owner.wait()

    monkeypatch.setattr(OwnerRuntime, "_consume_runtime", hold_before_steer)
    reply = await submit_client_message(manager, session.id, "Late acknowledgment", [], "late", wiki_mode=None)

    async def written():
        return (tmp_path / "native-steers.jsonl").exists()

    await wait_until(written)
    if proof == "rejected":
        await asyncio.wait_for(owner_before_steer.wait(), 3)
        stop = asyncio.create_task(manager.interrupt(session.id))
        try:
            async def refused_before_control_settles():
                saved = await submission_status(manager, session.id, "late")
                return saved["execution"]["native_inputs"][0]["state"] == "rejected"

            await wait_until(refused_before_control_settles)
        finally:
            release_owner.set()
        assert await stop
    else:
        await manager.interrupt(session.id)
    await wait_until(lambda: _is_inactive(manager, session.id))
    saved = await submission_status(manager, session.id, "late")
    assert saved["request_id"] == reply["request_id"]
    evidence = saved["execution"]["native_inputs"][0]
    assert evidence["state"] == proof and evidence["target_turn_id"] == ("turn-2" if scope_candidate else "turn-1")
    assert saved.get("outcome", {}).get("status", "interrupted") == "interrupted"
    assert (await database.get_committed_terminal(session.id, root["request_id"]))["status"] == "interrupted"
    assert not manager.dispatch_snapshot(session.id)["items"] and manager.dispatch_snapshot(session.id)["paused"]
    if scope_candidate:
        assert batch_stops == [(session.id, enrolled.request_id)]
        assert await database.ticket_batch_state(session.id, enrolled.request_id) == "stopped"
    else:
        assert not batch_stops
    assert len(starts) == (2 if scope_candidate else 1)


async def test_stop_during_ticket_steer_keeps_both_unwritten_inputs_paused(native_runtime, tmp_path, monkeypatch):
    manager, db, session, _, starts, _ = native_runtime
    root = await native_tests.start_output(native_runtime)
    await native_tests.until(lambda: session._steer_open)
    run = session._run
    await begin_ticket_batch(manager, McpScope(session.id, user_id=session.user_id, wiki_task_id=run.wiki_task_id,
                                              run_lease_id=run.backend.run_lease_id, work_id=run.work_id))
    record = db.record_native_input
    marked = asyncio.Event()

    async def hold_intent(sid, rid, evidence, **kwargs):
        await record(sid, rid, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.state == "unknown":
            marked.set()
            await asyncio.Future()

    monkeypatch.setattr(db, "record_native_input", hold_intent)
    first = await submit_client_message(manager, session.id, "B", [], "first", wiki_mode=None)
    await asyncio.wait_for(marked.wait(), 3)
    second = await submit_client_message(manager, session.id, "C", [], "second", wiki_mode=None)
    assert first["disposition"] == second["disposition"] == "steered"
    await manager.interrupt(session.id)
    await wait_until(lambda: _is_inactive(manager, session.id))
    assert await db.ticket_batch_state(session.id, root["request_id"]) == "stopped"
    snapshot = manager.dispatch_snapshot(session.id)
    assert snapshot["paused"] and snapshot["input_action"] == "paused"
    assert [item["request_id"] for item in snapshot["items"]] == [first["request_id"], second["request_id"]]
    for key in ("first", "second"):
        assert (await submission_status(manager, session.id, key))["disposition"] == "accepted"
    assert len(starts) == 1 and not (tmp_path / "native-steers.jsonl").exists()


async def _verify_requeued_snapshot(tmp_path, session_id, root_id, successor_id):
    import shutil
    import sqlite3
    from contextlib import closing

    from server.database import Database
    from server.db.schema import CURRENT_VERSION
    from server.sessions.client_submissions import status_from_row
    from server.storage_verification import verify_main

    # Read committed WAL contents on a detached copy, with no live Owner projection.
    snapshot = tmp_path / "pending.db"
    with closing(sqlite3.connect(tmp_path / "product.db")) as source, closing(sqlite3.connect(snapshot)) as copy:
        source.backup(copy)
        assert verify_main(copy) == CURRENT_VERSION
    restored = Database(str(shutil.copyfile(snapshot, tmp_path / "restored.db")))
    await restored.initialize()
    try:
        row = await restored.get_submission_for_request(session_id, successor_id)
        assert row["receipt"]["disposition"] == "steered"
        assert status_from_row(session_id, row)["disposition"] == "accepted"
        assert await restored.ticket_batch_state(session_id, root_id) == "registered"
        await restored.recover_client_submissions(previous_writers_retired=True)
        recovered = await restored.get_submission_for_request(session_id, successor_id)
        assert (recovered["execution_state"], recovered["reason_code"]) == ("withdrawn", "service_restart_before_start")
        assert recovered["native_inputs"] == row["native_inputs"]
    finally:
        await restored.close()


@pytest.mark.parametrize("stop_at", ["before_claim", "claim_receipt_pending", "preparing", "native"])
async def test_stop_uses_the_latest_independent_human_request(native_runtime, tmp_path, monkeypatch, stop_at):
    from server.sessions.owner_runtime import OwnerRuntime

    manager, database, session, _, _, _ = native_runtime
    original = await native_tests.start_output(native_runtime)
    await native_tests.until(lambda: session._steer_open)
    run = session._run
    backend = run.backend
    scope = McpScope(session.id, user_id=session.user_id, wiki_task_id=run.wiki_task_id,
                     run_lease_id=backend.run_lease_id, work_id=run.work_id)
    await begin_ticket_batch(manager, scope)

    prepared, release_steer = asyncio.Event(), asyncio.Event()
    stopping, release_input = asyncio.Event(), asyncio.Event()
    prepare_steer = OwnerRuntime._prepare_steer
    claim = database.claim_client_submission
    directory_roots = OwnerRuntime._request_directory_roots
    stop_batch = database.stop_ticket_batch
    stopped_batches = []

    async def hold_steer(runtime, *args):
        result = await prepare_steer(runtime, *args)
        prepared.set()
        await release_steer.wait()
        return result

    async def hold_claim(*args, **kwargs):
        if stop_at == "before_claim":
            stopping.set()
            await release_input.wait()
        result = await claim(*args, **kwargs)
        if stop_at == "claim_receipt_pending":
            stopping.set()
            await release_input.wait()
        return result

    async def hold_preparation(*args, **kwargs):
        stopping.set()
        await release_input.wait()
        return await directory_roots(*args, **kwargs)

    async def record_batch_stop(session_id, request_id):
        stopped_batches.append(request_id)
        await stop_batch(session_id, request_id)

    monkeypatch.setattr(OwnerRuntime, "_prepare_steer", hold_steer)
    monkeypatch.setattr(database, "stop_ticket_batch", record_batch_stop)
    successor = await submit_client_message(manager, session.id, "Take over as a new request", [], "successor", wiki_mode=None)
    assert successor["disposition"] == "steered"
    try:
        await asyncio.wait_for(prepared.wait(), 3)
        if stop_at in {"before_claim", "claim_receipt_pending"}:
            monkeypatch.setattr(database, "claim_client_submission", hold_claim)
        elif stop_at == "preparing":
            monkeypatch.setattr(OwnerRuntime, "_request_directory_roots", hold_preparation)
        native_tests.inject(tmp_path, native_tests.terminal())
        await native_tests.until(lambda: not session._steer_open)
        release_steer.set()

        async def successor_started():
            saved = await submission_status(manager, session.id, "successor")
            return any(item["kind"] == "start" and item["state"] == "accepted" for item in saved["execution"]["native_inputs"])

        if stop_at == "native":
            await wait_until(successor_started)
        else:
            await asyncio.wait_for(stopping.wait(), 3)
        assert (await database.get_committed_terminal(session.id, original["request_id"]))["status"] == "success"
        row = await database.get_submission_for_request(session.id, successor["request_id"])
        if stop_at == "before_claim":
            assert (row["execution_state"], row["execution_owner"], row["delivery_state"]) == ("pending", None, "none")
            assert row["receipt"]["disposition"] == "steered"
            assert (await submission_status(manager, session.id, "successor"))["disposition"] == "accepted"
            await _verify_requeued_snapshot(tmp_path, session.id, original["request_id"], successor["request_id"])
        else:
            assert row["execution_owner"] == successor["request_id"]
            assert row["receipt"]["disposition"] == "accepted"
        assert await manager.interrupt(session.id)
    finally:
        release_steer.set()
        release_input.set()
    await wait_until(lambda: _is_inactive(manager, session.id))

    starts = [f for f in native_tests.wire_frames(tmp_path, finished=True) if f.get("method") == "turn/start"]
    assert len(starts) == (2 if stop_at == "native" else 1)
    assert not (tmp_path / "native-steers.jsonl").exists()
    assert (await database.get_committed_terminal(session.id, successor["request_id"]))["status"] == "interrupted"
    state = await database.ticket_batch_state(session.id, original["request_id"])
    assert state == ("stopped" if stop_at == "before_claim" else "registered")
    if stop_at in {"preparing", "native"}:
        assert not stopped_batches
    if stop_at != "before_claim":
        assert await database.handoff_human_executions(session.id, original["request_id"]) is None
        stored = next(row for row in await database.load_sessions(user_id=session.user_id) if row["id"] == session.id)
        assert stored["ticket_batch_request_id"] is None


@pytest.mark.parametrize("boundary", ["process_record", "initial_record", "native_record"])
async def test_stop_before_write_returns_same_input_to_paused_queue(native_runtime, tmp_path, monkeypatch, boundary):
    manager, database, session, mode, starts, events = native_runtime
    await active_root(native_runtime, tmp_path)
    writing, release = asyncio.Event(), asyncio.Event()
    record = database.record_native_input

    async def gate_record(session_id, request_id, evidence, **kwargs):
        if boundary == "initial_record" and evidence.kind == "steer" and evidence.state == "not_sent":
            await record(session_id, request_id, evidence, **kwargs)
            writing.set()
            await release.wait()
            return
        if boundary == "native_record" and evidence.kind == "steer" and evidence.state == "unknown":
            writing.set()
            await release.wait()
        await record(session_id, request_id, evidence, **kwargs)

    monkeypatch.setattr(database, "record_native_input", gate_record)
    note = database.note_submission_process

    async def gate_process(*args):
        if boundary == "process_record":
            writing.set()
            await release.wait()
        await note(*args)

    monkeypatch.setattr(database, "note_submission_process", gate_process)
    reply = await submit_client_message(manager, session.id, "Unwritten correction", [], "unsent", wiki_mode=None)
    await asyncio.wait_for(writing.wait(), 3)
    try:
        await manager.interrupt(session.id)
        release.set()
        await wait_until(lambda: _is_inactive(manager, session.id))
        snapshot = manager.dispatch_snapshot(session.id)
        assert snapshot["paused"]
        assert [item["request_id"] for item in snapshot["items"]] == [reply["request_id"]]
        assert not (tmp_path / "native-steers.jsonl").exists() and len(starts) == 1
        mode[0] = "normal"
        await manager.resume_dispatch(session.id)
        await wait_dispatch_idle(manager, session.id)
        assert (await submission_status(manager, session.id, "unsent"))["outcome"]["status"] == "success"
        assert not (await database.list_recoverable_submissions(session.id))[0]
        assert len(starts) == 2
    finally:
        release.set()


async def test_writer_runs_while_subscriber_is_blocked_and_stdout_is_quiet(native_runtime, tmp_path):
    manager, database, session, mode, starts, events = native_runtime
    blocked, release = asyncio.Event(), asyncio.Event()

    async def slow_subscriber(event):
        if event.get("type") == "assistant_text":
            blocked.set()
            await release.wait()

    manager.on_broadcast("slow-steer-client", slow_subscriber)
    mode[0] = "steer_wait"
    try:
        await submit_client_message(manager, session.id, "Wait quietly", [], "root", wiki_mode=None)
        await asyncio.wait_for(blocked.wait(), 3)
        reply = await submit_client_message(manager, session.id, "Control without output", [], "control", wiki_mode=None)
        assert reply["disposition"] == "steered"

        async def accepted():
            saved = await submission_status(manager, session.id, "control")
            return saved["execution"]["delivery_state"] == "confirmed"

        await wait_until(accepted)
        assert not release.is_set()
        assert len((tmp_path / "native-steers.jsonl").read_text().splitlines()) == 1
    finally:
        release.set()


async def test_new_human_root_and_steer_leave_old_backlog_paused(native_runtime, tmp_path):
    manager, database, session, mode, starts, events = native_runtime
    await active_root(native_runtime, tmp_path)
    old = await manager.start_message(session.id, "Old human input")
    await manager.interrupt(session.id)
    await wait_until(lambda: _is_inactive(manager, session.id))
    background = await manager.start_message(session.id, "Independent return", source="bg")
    await submit_client_message(manager, session.id, "New human root", [], "fresh", wiki_mode=None)

    async def active():
        saved = await submission_status(manager, session.id, "fresh")
        return saved["execution"]["delivery_state"] == "confirmed"

    await wait_until(active)
    await native_tests.until(lambda: manager.dispatch_snapshot(session.id)["input_action"] == "steer")
    reply = await submit_client_message(manager, session.id, "Correct the fresh root", [], "fresh-steer", wiki_mode=None)
    assert reply["disposition"] == "steered"

    async def accepted():
        return (await submission_status(manager, session.id, "fresh-steer"))["execution"]["delivery_state"] == "confirmed"

    await wait_until(accepted)
    (tmp_path / "native-finish").touch()
    await wait_until(lambda: _is_inactive(manager, session.id))
    assert len(starts) == 2
    assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == [old.request_id, background.request_id]
    assert manager.dispatch_snapshot(session.id)["input_action"] == "paused"
    assert manager.dispatch_snapshot(session.id)["paused"]
    mode[0] = "normal"
    await manager.resume_dispatch(session.id)
    await wait_dispatch_idle(manager, session.id)
    assert len(starts) == 4


async def test_wait_return_does_not_close_root_and_connections_have_distinct_identity(native_runtime, tmp_path):
    manager, database, session, mode, starts, events = native_runtime
    generations = []
    await active_root(native_runtime, tmp_path)
    for cycle in range(2):
        for number in range(2):
            client = f"correction-{cycle}-{number}"
            await submit_client_message(manager, session.id, client, [], client, wiki_mode=None)

            async def accepted(client_id=client):
                saved = await submission_status(manager, session.id, client_id)
                return saved["execution"]["delivery_state"] == "confirmed"

            await wait_until(accepted)
            saved = await submission_status(manager, session.id, client)
            evidence = saved["execution"]["native_inputs"][0]
            assert evidence["target_turn_id"] == f"turn-{cycle + 1}"
            if number == 0:
                generations.append(evidence["connection_generation"])
        await manager.interrupt(session.id)
        await wait_until(lambda: _is_inactive(manager, session.id))
        # A new browser submission is necessary to start the next root.
        if cycle == 0:
            mode[0] = "steer_wait"
            await submit_client_message(manager, session.id, "Next root", [], "next-root", wiki_mode=None)

            async def next_active():
                return (await submission_status(manager, session.id, "next-root"))["execution"]["delivery_state"] == "confirmed"

            await wait_until(next_active)
    assert len(set(generations)) == 2 and len(starts) == 2


async def test_late_ack_survives_stdout_retirement_before_database_transaction(native_runtime, tmp_path, monkeypatch):
    manager, database, session, mode, starts, events = native_runtime
    mode[0] = "steer_late_accepted"
    root = await active_root(native_runtime, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    record = database.record_native_input

    async def gate_proof(session_id, request_id, evidence, **kwargs):
        if evidence.kind == "steer" and evidence.state == "accepted":
            entered.set()
            await release.wait()
        await record(session_id, request_id, evidence, **kwargs)

    monkeypatch.setattr(database, "record_native_input", gate_proof)
    await submit_client_message(manager, session.id, "Retain observed ACK", [], "late-proof", wiki_mode=None)

    async def written():
        return (tmp_path / "native-steers.jsonl").exists()

    await wait_until(written)
    backend = session._run.backend
    reader = backend._stdout_task
    try:
        await manager.interrupt(session.id)
        await asyncio.wait_for(entered.wait(), 3)

        # The ACK has left the reader and owns a separate proof task. Stdout
        # may reach EOF while that task is still outside the database.
        await asyncio.wait_for(asyncio.shield(reader), 3)
        assert backend.retirement_state == "pending"
        assert await database.get_committed_terminal(session.id, root["request_id"]) is None
    finally:
        release.set()
    await wait_until(lambda: _is_inactive(manager, session.id))
    saved = await submission_status(manager, session.id, "late-proof")
    assert saved["execution"]["native_inputs"][0]["state"] == "accepted"
    assert saved["outcome"]["status"] == "interrupted" and len(starts) == 1


async def test_stop_before_writer_coroutine_enters_preserves_original_paused_input(native_runtime, tmp_path, monkeypatch):
    from server.sessions.owner_runtime import OwnerRuntime
    manager, database, session, mode, _, _ = native_runtime
    apps = ApplicationManager()
    builder = tmp_path / "builder"
    builder.mkdir()
    (builder / "index.html").write_text("<p>Root artifact</p>")
    now = datetime.now(UTC).isoformat()
    await database.save_application(app_id="builder", name="Builder", app_dir=str(builder),
                                    created_at=now, updated_at=now, user_id=session.user_id, session_id=session.id)
    apps.bind(manager, database)
    queued, release = asyncio.Event(), asyncio.Event()
    root_observed = asyncio.Event()
    task = OwnerRuntime.task

    async def observe_completion(session_id, completion):
        await apps._on_completion(session_id, completion)
        if completion.input_request_id == root["request_id"]:
            root_observed.set()

    def delay_writer(runtime, operation, name):
        if name.startswith("steer-write-"):
            async def scheduled():
                queued.set()
                try:
                    await release.wait()
                except BaseException:
                    operation.close()  # The actual writer has never entered.
                    raise
                return await operation
            return task(runtime, scheduled(), name)
        return task(runtime, operation, name)

    manager.on_request_complete(apps.BROADCAST_KEY, observe_completion)
    monkeypatch.setattr(OwnerRuntime, "task", delay_writer)
    try:
        root = await active_root(native_runtime, tmp_path)
        receipt = await submit_client_message(manager, session.id, "Unstarted writer", [], "unstarted", wiki_mode=None)
        await asyncio.wait_for(queued.wait(), 3)
        await manager.interrupt(session.id)
        await wait_until(lambda: _is_inactive(manager, session.id))
        snapshot = manager.dispatch_snapshot(session.id)
        assert snapshot["paused"]
        assert [row["request_id"] for row in snapshot["items"]] == [receipt["request_id"]]
        assert not (tmp_path / "native-steers.jsonl").exists()
        await asyncio.wait_for(root_observed.wait(), 3)
        assert (await database.get_committed_terminal(session.id, root["request_id"]))["status"] == "interrupted"
        saved = await database.get_submission_for_request(session.id, receipt["request_id"])
        assert (saved["execution_state"], saved["execution_owner"], saved["receipt"]["disposition"]) == ("pending", None, "accepted")
        assert (await database.get_application("builder"))["status"] == "building"
        mode[0] = "normal"
        release.set()
        await manager.resume_dispatch(session.id)
        await wait_dispatch_idle(manager, session.id)
        assert (await submission_status(manager, session.id, "unstarted"))["request_id"] == receipt["request_id"]
    finally:
        release.set()
        apps.shutdown()


@pytest.mark.parametrize("was_enabled", [False, True])
async def test_changed_connector_selection_queues_new_human_input(native_runtime, tmp_path, was_enabled):
    manager, database, session, mode, starts, events = native_runtime
    from server.crypto import encrypt

    await database.save_connector_installation(installation_id="steering-github", kind="github", label="Fixture account",
        auth_type="oauth", secret_encrypted=encrypt("offline-only-token", "auth"), created_at="2026-11-01T00:00:00Z",
        external_account_id="91001", user_id=session.user_id)
    await database.replace_agent_connectors(session.agent_id, ["steering-github"] if was_enabled else [], session.user_id)
    await active_root(native_runtime, tmp_path)
    await database.replace_agent_connectors(session.agent_id, [] if was_enabled else ["steering-github"], session.user_id)
    reply = await submit_client_message(manager, session.id, "Use the current connectors", [], "connector-change", wiki_mode=None)
    assert reply["disposition"] == "accepted"
    assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == [reply["request_id"]]
    assert not (tmp_path / "native-steers.jsonl").exists() and len(starts) == 1


@pytest.mark.parametrize("late", [False, True])
async def test_ack_updates_saved_input_notices_while_root_remains_active(native_runtime, tmp_path, monkeypatch, late):
    manager, database, session, mode, starts, events = native_runtime
    mode[0] = "steer_gate"
    await active_root(native_runtime, tmp_path)
    # Only the steer ACK is late; native initialization has already finished.
    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", .05 if late else 5)
    anchor = [("a" * 40, False, None)]

    async def capture_anchor(_working_dir, **_scope):
        return anchor[0]

    monkeypatch.setattr("server.sessions.owner_runtime.fork_helpers.capture_git_anchor", capture_anchor)
    await submit_client_message(manager, session.id, "Confirm acceptance live", [], "visible-ack", wiki_mode=None)

    async def before_ack():
        saved = await submission_status(manager, session.id, "visible-ack")
        return (tmp_path / "native-steers.jsonl").exists() and (
            saved["execution"]["state"] == "unknown" if late else bool(saved["execution"]["native_inputs"]))

    await wait_until(before_ack)
    old_page, _ = await database.list_recoverable_submissions(session.id)
    assert old_page[0]["native_inputs"][0]["state"] == "unknown"
    revision = manager.dispatch_snapshot(session.id)["revision"]
    anchor[0] = ("b" * 40, True, None)
    (tmp_path / "native-release-ack").touch()

    async def refreshed():
        return any(event.get("type") == "dispatch_state" and event["dispatch_state"]["revision"] > revision
                   for event in events)

    await wait_until(refreshed)
    new_page, _ = await database.list_recoverable_submissions(session.id)
    if late:
        # The earlier RPC timeout still leaves execution unknown until the
        # root ends. Acceptance alone must not hide that separate uncertainty.
        assert len(new_page) == 1
        assert new_page[0]["execution_state"] == "unknown"
    else:
        assert not new_page
    saved = await submission_status(manager, session.id, "visible-ack")
    assert saved["execution"]["native_inputs"][0]["state"] == "accepted"
    assert manager.dispatch_snapshot(session.id)["active_request_id"] is not None
    assert len(starts) == 1 and len((tmp_path / "native-steers.jsonl").read_text().splitlines()) == 1
    (tmp_path / "native-finish").touch()
    await wait_dispatch_idle(manager, session.id)
    assert not (await database.list_recoverable_submissions(session.id))[0]
    stored = next(row for row in await database.load_messages(session.id) if row["content"] == "Confirm acceptance live")
    assert (stored["git_head"], stored["git_status_clean"]) == ("a" * 40, False)


async def test_steer_deadline_retires_blocked_writer_without_replay(native_runtime, tmp_path, monkeypatch):
    manager, _, session, mode, starts, _ = native_runtime
    mode[0] = "steer_lost"
    await active_root(native_runtime, tmp_path)
    run = session._run.backend
    stdin = run._process.stdin
    started = asyncio.Event()

    async def blocked():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(stdin, "drain", blocked)
    await submit_client_message(manager, session.id, "One steer", [], "blocked", wiki_mode=None)
    await asyncio.wait_for(started.wait(), 3)
    await native_tests.until(lambda: run.admission_closed_at is not None and stdin.is_closing())
    assert len((tmp_path / "native-steers.jsonl").read_text().splitlines()) == 1
    saved = await submission_status(manager, session.id, "blocked")
    assert [item["state"] for item in saved["execution"]["native_inputs"]] == ["unknown"]
    assert len(starts) == 1


async def test_steer_expiring_in_write_queue_is_rejected_before_submission(native_runtime, tmp_path):
    manager, _, session, _, _, _ = native_runtime
    await active_root(native_runtime, tmp_path)
    run = session._run.backend
    async with run._write_lock:
        await submit_client_message(manager, session.id, "Before writing", [], "queued", wiki_mode=None)

        async def rejected():
            saved = await submission_status(manager, session.id, "queued")
            return [entry["state"] for entry in saved["execution"]["native_inputs"]] == ["rejected"]

        await wait_until(rejected)
    assert run.admission_closed_at is None and not (tmp_path / "native-steers.jsonl").exists()


@pytest.mark.parametrize("phase", ["configuration", "drain"])
@pytest.mark.parametrize(("peer", "state"), [("steer_wait", "accepted"), ("steer_reject", "rejected")])
async def test_steer_proof_outlives_interrupted_write(native_runtime, tmp_path, monkeypatch, phase, peer, state):
    from contextlib import asynccontextmanager

    manager, database, session, mode, starts, _ = native_runtime
    mode[0] = peer
    await active_root(native_runtime, tmp_path)
    run = session._run.backend
    stdin = run._process.stdin
    boundary, record = run._configuration_write, database.record_native_input
    matched, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def stall_exit():
        async with boundary():
            yield
        await asyncio.Event().wait()

    async def hold_proof(session_id, request_id, evidence, **kwargs):
        if evidence.kind == "steer" and evidence.state == state:
            matched.set()
            await release.wait()
        await record(session_id, request_id, evidence, **kwargs)

    if phase == "configuration":
        run.bind_configuration_write(stall_exit)
    else:
        monkeypatch.setattr(stdin, "drain", asyncio.Event().wait)
    monkeypatch.setattr(database, "record_native_input", hold_proof)
    try:
        await submit_client_message(manager, session.id, "One follow up", [], "proof", wiki_mode=None)
        await asyncio.wait_for(matched.wait(), 3)
        await native_tests.until(lambda: run.admission_closed_at is not None and stdin.is_closing())
    finally:
        release.set()
    await wait_dispatch_idle(manager, session.id)
    saved = await submission_status(manager, session.id, "proof")
    assert [item["state"] for item in saved["execution"]["native_inputs"]] == [state]
    assert len(starts) == 1 and native_tests.wire_frames(tmp_path)[-1]["method"] == "turn/steer"


@pytest.mark.parametrize("malformed", [{"error": "bad"}, {"result": [1]}, {"params": [1], "result": {}},
                                       {"error": {"code": -32600}, "result": {}}])
async def test_malformed_steer_response_leaves_the_original_root_active(native_runtime, tmp_path, malformed):
    manager, _, session, mode, _, _ = native_runtime
    mode[0] = "steer_lost"
    await active_root(native_runtime, tmp_path)
    run = session._run.backend
    await submit_client_message(manager, session.id, "Keep root", [], "uncertain", wiki_mode=None)
    await native_tests.until(lambda: (tmp_path / "native-steers.jsonl").exists())
    frame, = [f for f in native_tests.wire_frames(tmp_path) if f.get("method") == "turn/steer"]
    native_tests.inject(tmp_path, {"id": frame["id"], **malformed})

    async def uncertain():
        saved = await submission_status(manager, session.id, "uncertain")
        return saved["execution"]["state"] == "unknown"

    await wait_until(uncertain)
    assert run.admission_closed_at is None and run.active_turn is not None
