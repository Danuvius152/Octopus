"""Complete delegation commands survive callers that stop waiting."""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from server.agent_manager import AgentManager
from server.delegations import DelegationError, DelegationManager
from server.mcp_identity import close_work, revoke_run, scope_is_live
from server.sessions import client_submissions
from tests.session_runtime import fail_destination_owner
from tests.test_delegation_restart import runtime as runtime
from tests.test_delegation_restart import wait_finished
from tests.test_delegation_restart_security import (
    completed_before_restart,
    wait_live_scope,
)
from tests.test_delegation_work import work_runtime as work_runtime


@pytest.mark.parametrize("command", ["ask", "followup", "cancel"])
async def test_unbound_manager_refuses_public_command_without_acquiring_work(command):
    delegations = DelegationManager()
    with pytest.raises(DelegationError) as rejected:
        if command == "ask":
            await delegations.start_delegation(parent_session_id="parent", agent_name="Worker", request="review")
        elif command == "followup":
            await delegations.follow_up_delegation(parent_session_id="parent", delegation_id="child", request="review")
        else:
            await delegations.cancel_delegation("child")
    assert rejected.value.status_code == 500


def pause_child_file_preparation(monkeypatch, parent_id):
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    prepare_files = client_submissions._files

    def hold_files(session_id, identifiers, *, user_id):
        if session_id != parent_id:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "The original child file preparation was never released"
        return prepare_files(session_id, identifiers, user_id=user_id)

    monkeypatch.setattr(client_submissions, "_files", hold_files)
    return entered, release


async def assert_no_child_submission(database, child_id, work_id):
    async with database.transaction(write=False) as tx:
        row = await tx.fetch_one(
            "SELECT request_id FROM client_submissions WHERE session_id = ? AND json_extract(payload, '$.work_id') = ?",
            (child_id, work_id),
        )
    assert row is None


@pytest.mark.parametrize("followup", [False, True], ids=["initial", "followup"])
@pytest.mark.parametrize("replace_parent", [False, True], ids=["archive-reserved", "same-id-replacement"])
async def test_parent_closes_during_real_child_file_preparation(work_runtime, monkeypatch, followup, replace_parent):
    manager, delegations, parent, starts = work_runtime
    client = manager.work_test_client
    url = f"/api/sessions/{parent.id}/delegations"
    data = {"agent_name": "Worker", "request": "new review"}
    previous = None
    previous_snapshot = None
    messages = []
    if followup:
        previous = await delegations.start_delegation(
            parent_session_id=parent.id, agent_name="Worker", request="first review",
        )
        await asyncio.wait_for(starts.get(), 5)
        await wait_finished(manager, previous)
        await delegations.confirm_recording()
        previous_return = await manager.source_receipt(
            "delegation", f"agent-terminal:{previous.work_id}", session_id=parent.id,
        )
        assert previous_return is not None and previous_return[1].accepted
        previous_snapshot = await manager.db.load_delegation_state(
            previous.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
        )
        assert previous_snapshot is not None
        messages = await manager.db.load_messages(previous.delegation_id)
        url += f"/{previous.delegation_id}/follow-up"
        data = {"request": "new review"}
        if replace_parent:
            await manager.archive_session(previous.delegation_id, replace=False)

    entered_files, release_files = pause_child_file_preparation(monkeypatch, parent.id)
    entered_archive, release_archive = asyncio.Event(), asyncio.Event()
    retire = manager._retire_application_history

    async def hold_archive(session):
        if session is parent:
            entered_archive.set()
            await release_archive.wait()
        await retire(session)

    async def unexpected_observation(*args):
        pytest.fail("A refusal before mailbox handoff must go directly to preparation cleanup")

    monkeypatch.setattr(manager, "_retire_application_history", hold_archive)
    monkeypatch.setattr(delegations, "_observe_child_input", unexpected_observation)
    request = asyncio.create_task(client.post(url, json=data))
    archive = None
    try:
        await asyncio.wait_for(entered_files.wait(), 5)
        candidate = next(item for item in delegations.list_delegations(parent.id) if item.request == "new review")
        archive = asyncio.create_task(manager.archive_session(parent.id, replace=False))
        await asyncio.wait_for(entered_archive.wait(), 5)
        if replace_parent:
            release_archive.set()
            await asyncio.wait_for(archive, 5)
            assert await manager.unarchive_session(parent.id) is not parent
        release_files.set()
        refusal = await asyncio.wait_for(request, 5)
        assert refusal.status_code == (404 if replace_parent else 503), refusal.text
    finally:
        release_files.set()
        release_archive.set()
        if archive is not None:
            await archive
        await request

    await delegations.confirm_recording()
    assert starts.empty()
    assert not manager.has_pending_or_active_work(candidate.delegation_id, candidate.work_id)
    assert await manager.db.load_messages(candidate.delegation_id) == messages
    await assert_no_child_submission(manager.db, candidate.delegation_id, candidate.work_id)
    assert await manager.source_receipt(
        "delegation", f"agent-terminal:{candidate.work_id}", session_id=parent.id,
    ) is None
    active = delegations.get_delegation(candidate.delegation_id)
    snapshot = await manager.db.load_delegation_state(
        candidate.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
    )
    if previous is None:
        assert active.state == "cancelled" and active.to_public_dict()["terminal_disposition"] == "stopped"
        assert manager.get_session(candidate.delegation_id) is None
        saved = json.loads(snapshot)
        assert (saved["work_id"], saved["state"], saved["terminal_disposition"]) == (
            candidate.work_id, "cancelled", "stopped",
        )
    else:
        assert active is previous
        assert snapshot == previous_snapshot
        assert (manager.get_session(candidate.delegation_id) is None) is replace_parent


@pytest.mark.parametrize("followup", [False, True], ids=["initial", "followup"])
@pytest.mark.parametrize("boundary", ["parent-lock", "scope", "parent-work"])
async def test_nested_delegation_rechecks_original_caller_at_each_handoff(work_runtime, monkeypatch, followup, boundary):
    manager, delegations, root, starts = work_runtime
    await AgentManager(manager.db).create_agent(name="Nested Worker", backend="codex", user_id=root.user_id)
    parent_round = await delegations.start_delegation(
        parent_session_id=root.id, agent_name="Worker", request="held caller",
    )
    run = await asyncio.wait_for(starts.get(), 5)
    scope = await wait_live_scope(run)
    token = next(tool.credential for tool in run.mcp_servers if tool.key == "bg")
    parent = manager.get_session(parent_round.delegation_id)
    url = f"/api/sessions/{parent.id}/delegations"
    data = {"agent_name": "Nested Worker", "request": "new nested review"}
    if followup:
        previous = await delegations.start_delegation(
            parent_session_id=parent.id, agent_name="Nested Worker", request="first nested review", scope=scope,
        )
        await asyncio.wait_for(starts.get(), 5)
        await wait_finished(manager, previous)
        await delegations.confirm_recording()
        previous_snapshot = await manager.db.load_delegation_state(
            previous.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
        )
        assert previous_snapshot is not None
        url += f"/{previous.delegation_id}/follow-up"
        data = {"request": "new nested review"}

    work_before = set(parent_round._child_work_ids)
    save = manager.db.compare_and_set_delegation_state
    committed = []

    async def observe_cas(child_id, expected, snapshot, **kwargs):
        changed = await save(child_id, expected, snapshot, **kwargs)
        proposed = json.loads(snapshot)
        if changed and proposed["state"] == "running" and proposed["request"] == "new nested review":
            committed.append((child_id, proposed["work_id"]))
        return changed

    monkeypatch.setattr(manager.db, "compare_and_set_delegation_state", observe_cas)
    client = manager.work_test_client
    headers = {"Authorization": f"Bearer {token}"}
    if boundary == "parent-lock":
        lock = parent_round._save_lock
        async with lock:
            request = asyncio.create_task(client.post(url, json=data, headers=headers))
            async with asyncio.timeout(5):
                while not lock._waiters:
                    await asyncio.sleep(.01)
            parent._admission_closed = True
        refusal = await asyncio.wait_for(request, 5)
        assert committed == []
        rows = await manager.db.load_delegation_states()
        assert all(json.loads(row["delegation_state"])["request"] != "new nested review" for row in rows)
    else:
        entered, release = pause_child_file_preparation(monkeypatch, parent.id)
        request = asyncio.create_task(client.post(url, json=data, headers=headers))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if boundary == "scope":
                revoke_run(scope.run_lease_id)
            else:
                close_work(parent_round.work_id)
        finally:
            release.set()
            refusal = await asyncio.wait_for(request, 5)
        (child_id, candidate), = committed
        await assert_no_child_submission(manager.db, child_id, candidate)
        assert await manager.source_receipt("delegation", f"agent-terminal:{candidate}", session_id=parent.id) is None
    assert refusal.status_code == 409, refusal.text
    await delegations.confirm_recording()
    assert parent_round._child_work_ids == work_before
    stored_parent = json.loads(await manager.db.load_delegation_state(
        parent.id, parent_session_id=root.id, user_id=root.user_id,
    ))
    assert set(stored_parent["child_work_ids"]) == work_before
    if followup:
        assert await manager.db.load_delegation_state(
            previous.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
        ) == previous_snapshot
    elif committed:
        stored_child = json.loads(await manager.db.load_delegation_state(
            child_id, parent_session_id=parent.id, user_id=parent.user_id,
        ))
        assert (stored_child["work_id"], stored_child["state"], stored_child["terminal_disposition"]) == (
            candidate, "cancelled", "stopped",
        )
    assert starts.empty()


async def test_nested_followup_reports_parent_archive_after_waiting_for_previous_round(work_runtime, monkeypatch):
    manager, delegations, root, starts = work_runtime
    await AgentManager(manager.db).create_agent(name="Nested Worker", backend="codex", user_id=root.user_id)
    parent_round = await delegations.start_delegation(
        parent_session_id=root.id, agent_name="Worker", request="held caller",
    )
    run = await asyncio.wait_for(starts.get(), 5)
    scope = await wait_live_scope(run)
    token = next(tool.credential for tool in run.mcp_servers if tool.key == "bg")
    parent = manager.get_session(parent_round.delegation_id)
    previous = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Nested Worker", request="first nested review", scope=scope,
    )
    await asyncio.wait_for(starts.get(), 5)
    await wait_finished(manager, previous)
    await delegations.confirm_recording()
    previous_snapshot = await manager.db.load_delegation_state(
        previous.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
    )
    entered_archive, release_archive = asyncio.Event(), asyncio.Event()
    retire = manager._retire_application_history

    async def hold_archive(session):
        if session is parent:
            entered_archive.set()
            await release_archive.wait()
        await retire(session)

    monkeypatch.setattr(manager, "_retire_application_history", hold_archive)
    url = f"/api/sessions/{parent.id}/delegations/{previous.delegation_id}/follow-up"
    archive = None
    request = None
    lock = previous._save_lock
    try:
        async with lock:
            request = asyncio.create_task(manager.work_test_client.post(
                url, json={"request": "new nested review"}, headers={"Authorization": f"Bearer {token}"},
            ))
            async with asyncio.timeout(5):
                while not lock._waiters:
                    await asyncio.sleep(.01)
            archive = asyncio.create_task(manager.archive_session(parent.id, replace=False))
            await asyncio.wait_for(entered_archive.wait(), 5)
            assert parent._archive_reservation is not None and not scope_is_live(scope)
        refusal = await asyncio.wait_for(request, 5)
        assert refusal.status_code == 503, refusal.text
        assert await manager.db.load_delegation_state(
            previous.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
        ) == previous_snapshot
        assert starts.empty()
    finally:
        release_archive.set()
        if archive is not None:
            await archive
        if request is not None:
            await request


@pytest.mark.parametrize("followup", [False, True], ids=["initial", "followup"])
async def test_parent_owner_failure_refuses_new_delegation_round(work_runtime, monkeypatch, followup):
    manager, delegations, parent, starts = work_runtime
    url = f"/api/sessions/{parent.id}/delegations"
    data = {"agent_name": "Worker", "request": "do not start"}
    rounds = []
    if followup:
        previous = await delegations.start_delegation(
            parent_session_id=parent.id, agent_name="Worker", request="first review",
        )
        await asyncio.wait_for(starts.get(), 5)
        await wait_finished(manager, previous)
        await delegations.confirm_recording()
        rounds = [previous]
        url += f"/{previous.delegation_id}/follow-up"
        data = {"request": "do not start"}

    await fail_destination_owner(manager, parent, monkeypatch)

    try:
        refused = await manager.work_test_client.post(url, json=data)
        assert refused.status_code == 503, refused.text
        assert delegations.list_delegations(parent.id) == rounds
        assert manager.get_session(parent.id) is parent
        assert starts.empty()
    finally:
        await manager.archive_session(parent.id, replace=False)


@pytest.mark.parametrize("followup", [False, True], ids=["initial", "followup"])
@pytest.mark.parametrize("handoff", ["ack", "lost-ack", "owner-failure"])
async def test_child_owner_decides_input_already_in_mailbox_when_parent_archives(work_runtime, monkeypatch, followup, handoff):
    manager, delegations, parent, starts = work_runtime
    url = f"/api/sessions/{parent.id}/delegations"
    data = {"agent_name": "Worker", "request": "new admitted review"}
    if followup:
        previous = await delegations.start_delegation(
            parent_session_id=parent.id, agent_name="Worker", request="first review",
        )
        await asyncio.wait_for(starts.get(), 5)
        await wait_finished(manager, previous)
        await delegations.confirm_recording()
        url += f"/{previous.delegation_id}/follow-up"
        data = {"request": "new admitted review"}

    admit, submit = manager.db.admit_client_submission, manager.start_message
    preparing, release = asyncio.Event(), asyncio.Event()
    submissions = []
    original_receipts = []
    observed_requests = []
    observe_input = delegations._observe_child_input
    notices = []

    async def capture_start(event):
        if event["type"] == "delegation_started":
            notices.append(event)

    manager.on_broadcast("round start", capture_start, user_id=parent.user_id)

    async def hold_child_input(session_id, client_id, digest, request_id, **kwargs):
        if session_id != parent.id and kwargs["payload"]["source"] == "delegation":
            submissions.append((session_id, request_id))
            preparing.set()
            await release.wait()
            if handoff == "owner-failure":
                await manager.db.get_session_binding(session_id)
                raise RuntimeError("Original child Owner failed before admitting its input")
        return await admit(session_id, client_id, digest, request_id, **kwargs)

    async def observe_receipt(session_id, prompt, **kwargs):
        receipt = await submit(session_id, prompt, **kwargs)
        if session_id != parent.id and kwargs.get("source") == "delegation":
            original_receipts.append(receipt)
            if handoff == "lost-ack":
                raise ConnectionError("lost original child acknowledgement")
        return receipt

    async def record_observation(rec, child, request_id, digest, *, conflict):
        observed_requests.append((child.id, request_id))
        return await observe_input(rec, child, request_id, digest, conflict=conflict)

    monkeypatch.setattr(manager.db, "admit_client_submission", hold_child_input)
    monkeypatch.setattr(manager, "start_message", observe_receipt)
    monkeypatch.setattr(delegations, "_observe_child_input", record_observation)
    request = asyncio.create_task(manager.work_test_client.post(url, json=data))
    try:
        await asyncio.wait_for(preparing.wait(), 5)
        (child_id, request_id), = submissions
        child = manager.get_session(child_id)
        candidate = delegations.get_delegation(child_id)
        assert await manager.db.get_submission_for_request(child_id, request_id) is None
        assert not notices
        await manager.archive_session(parent.id, replace=False)
        assert manager.get_session(parent.id) is None
    finally:
        release.set()
        response = await asyncio.wait_for(request, 5)

    assert submissions == [(child_id, request_id)]
    assert observed_requests == ([] if handoff == "ack" else submissions)
    if handoff == "owner-failure":
        assert not notices
        assert response.status_code == 409 and "original child input" in response.text, response.text
        assert manager.session_owner_failed(child_id) and manager.get_session(child_id) is child
        assert not original_receipts and starts.empty()
        assert await manager.db.get_submission_for_request(child_id, request_id) is None
        assert await manager.source_receipt(
            "delegation", f"agent-terminal:{candidate.work_id}", session_id=parent.id,
        ) is None
        current = delegations.get_delegation(child_id)
        if followup:
            assert current is previous
        else:
            assert current is candidate and current.state == "cancelled"
        await manager.archive_session(child_id, replace=False)
        return

    assert response.status_code == (200 if followup else 201), response.text
    await asyncio.wait_for(starts.get(), 5)
    current = delegations.get_delegation(child_id)
    await wait_finished(manager, current)
    await delegations.confirm_recording()
    receipt, = original_receipts
    assert receipt.accepted and receipt.request_id == request_id
    committed = await manager.db.get_submission_for_request(child_id, request_id)
    assert committed is not None and committed["payload"]["work_id"] == current.work_id
    assert notices == [{"type": "delegation_started", "session_id": parent.id,
                        "delegation_id": child_id, "work_id": current.work_id}]
    assert current.state == "completed" and response.json()["work_id"] == current.work_id
    returned = await manager.source_receipt("delegation", f"agent-terminal:{current.work_id}", session_id=parent.id)
    assert returned is not None and returned[1].accepted
    parent_items = manager.dispatch_snapshot(parent.id)["items"]
    assert sum(item["request_id"] == returned[1].request_id for item in parent_items) == 1
    assert starts.empty()


async def test_cancelled_ask_waiter_keeps_owned_setup_and_starts_one_child(runtime, monkeypatch):
    boot, starts = runtime
    current = await boot()
    save = current.database.compare_and_set_delegation_state
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused_save(*args, **kwargs):
        if json.loads(args[2])["state"] == "running":
            entered.set()
            await release.wait()
        return await save(*args, **kwargs)

    monkeypatch.setattr(current.database, "compare_and_set_delegation_state", paused_save)
    asking = asyncio.create_task(current.delegations.start_delegation(
        parent_session_id=current.parent_id, agent_name="Worker", request="first owned review",
    ))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        # No live round exists until the complete first CAS has committed.
        assert current.delegations.list_delegations(current.parent_id) == []
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
    finally:
        release.set()
    await current.delegations.confirm_recording()
    await asyncio.wait_for(starts.get(), 5)
    rec = current.delegations.list_delegations(current.parent_id)[0]
    await wait_finished(current.manager, rec)
    assert rec.state == "completed"
    assert starts.empty()


async def test_cancelled_followup_waiter_still_admits_the_new_round(runtime, monkeypatch):
    boot, starts = runtime
    current, original = await completed_before_restart(boot, starts)
    get_identity = current.database.get_agent_identity
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause_before_admission(*args, **kwargs):
        entered.set()
        await release.wait()
        return await get_identity(*args, **kwargs)

    monkeypatch.setattr(current.database, "get_agent_identity", pause_before_admission)
    following = asyncio.create_task(current.delegations.follow_up_delegation(
        parent_session_id=current.parent_id, delegation_id=original.delegation_id,
        request="second owned review",
    ))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        following.cancel()
        with pytest.raises(asyncio.CancelledError):
            await following
    finally:
        release.set()
    await current.delegations.confirm_recording()
    await asyncio.wait_for(starts.get(), 5)
    new = current.delegations.get_delegation(original.delegation_id)
    await wait_finished(current.manager, new)
    assert new.work_id != original.work_id
    assert new.request == "second owned review" and new.state == "completed"
    assert starts.empty()


async def test_terminal_cas_keeps_list_running_until_commit_acknowledged(runtime, monkeypatch):
    boot, starts = runtime
    current = await boot()
    save = current.database.compare_and_set_delegation_state
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause_before_terminal_commit(*args, **kwargs):
        if json.loads(args[2])["state"] == "completed":
            entered.set()
            await release.wait()
        return await save(*args, **kwargs)

    monkeypatch.setattr(current.database, "compare_and_set_delegation_state", pause_before_terminal_commit)
    rec = await current.delegations.start_delegation(
        parent_session_id=current.parent_id, agent_name="Worker", request="review result publication",
    )
    await asyncio.wait_for(starts.get(), 5)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert current.delegations.list_delegations(current.parent_id)[0].state == "running"
        assert current.delegations.public_round(rec)["phase"] == "finishing"
        assert current.manager.dispatch_snapshot(current.parent_id)["items"] == []
    finally:
        release.set()
    await wait_finished(current.manager, rec)
    await current.delegations.confirm_recording()
    assert rec.state == "completed"
    assert len(current.manager.dispatch_snapshot(current.parent_id)["items"]) == 1


async def test_cancelled_cancel_waiter_still_stops_owned_bg_and_relays_once(work_runtime, monkeypatch):
    manager, delegations, parent, starts = work_runtime
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="held cancel review",
    )
    context = await asyncio.wait_for(starts.get(), 5)
    await wait_live_scope(context)
    token = next(item.credential for item in context.mcp_servers if item.key == "bg")
    response = await manager.work_test_client.post(
        f"/api/sessions/{rec.delegation_id}/bg-tasks",
        headers={"Authorization": f"Bearer {token}"},
        json={"command": "echo owned; sleep 30", "idle_timeout_seconds": 0},
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["id"]
    save = manager.db.compare_and_set_delegation_state
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause_cancel_commit(*args, **kwargs):
        if json.loads(args[2])["state"] == "cancelled":
            entered.set()
            await release.wait()
        return await save(*args, **kwargs)

    monkeypatch.setattr(manager.db, "compare_and_set_delegation_state", pause_cancel_commit)
    cancelling = asyncio.create_task(delegations.cancel_delegation(rec.delegation_id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert delegations.list_delegations(parent.id)[0].state == "running"
        cancelling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelling
    finally:
        release.set()
    await delegations.confirm_recording()
    async with asyncio.timeout(5):
        while (await manager.work_test_bg.get_task(task_id)).status == "running":
            await asyncio.sleep(.01)
    stopped = await manager.work_test_bg.get_task(task_id)
    assert stopped.status == "cancelled" and stopped.stop_reason == "work_cancelled"
    assert rec.state == "cancelled"
    assert len(manager.dispatch_snapshot(parent.id)["items"]) == 1
    await delegations.cancel_delegation(rec.delegation_id)
    assert len(manager.dispatch_snapshot(parent.id)["items"]) == 1


async def test_delegation_answers_oldest_pending_form_after_an_earlier_form_was_answered(work_runtime):
    manager, delegations, parent, starts = work_runtime
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="held question review",
    )
    await wait_live_scope(await asyncio.wait_for(starts.get(), 5))
    question = [{"question": "Review?", "options": [{"label": "Yes"}]}]
    first = await manager.create_pending_question(rec.delegation_id, question)
    second = await manager.create_pending_question(rec.delegation_id, question)
    assert await manager.answer_question(rec.delegation_id, first, [{"selected": ["Yes"]}])
    answered = await delegations.answer_pending_question(rec.delegation_id, "Yes")
    assert answered["question_id"] == second
    assert await manager.wait_for_question_answer(rec.delegation_id, first, timeout=.01) == "Q: Review?\nA: Yes"
    assert await manager.wait_for_question_answer(rec.delegation_id, second, timeout=.01) == "Q: Review?\nA: Yes"
    assert manager.get_pending_questions(rec.delegation_id) == ()


async def test_followup_rolls_back_confirmed_round_when_real_session_refuses_archived_target(runtime, monkeypatch):
    boot, starts = runtime
    current, original = await completed_before_restart(boot, starts)
    assert current.manager.get_session(original.delegation_id) is not None
    confirmed = current.delegations.get_delegation(original.delegation_id)
    previous = confirmed.to_public_dict()
    snapshot = await current.database.load_delegation_state(
        original.delegation_id, parent_session_id=current.parent_id, user_id=current.manager.get_session(current.parent_id).user_id,
    )
    messages = await current.database.load_messages(original.delegation_id)
    agents = AgentManager(current.database)
    await agents.archive_agent(original.target_agent_id)
    save = current.database.compare_and_set_delegation_state
    committed_rounds = []

    async def record_confirmed_round(*args, **kwargs):
        changed = await save(*args, **kwargs)
        proposed = json.loads(args[2])
        if changed and proposed["state"] == "running":
            committed_rounds.append(proposed["work_id"])
        return changed

    monkeypatch.setattr(current.database, "compare_and_set_delegation_state", record_confirmed_round)
    with pytest.raises(DelegationError) as refused:
        await current.delegations.follow_up_delegation(
            parent_session_id=current.parent_id, delegation_id=original.delegation_id,
            request="review while the target is archived",
        )
    assert refused.value.status_code == 409
    assert len(committed_rounds) == 1 and committed_rounds[0] != original.work_id
    assert current.delegations.get_delegation(original.delegation_id).to_public_dict() == previous
    assert await current.database.load_delegation_state(
        original.delegation_id, parent_session_id=current.parent_id, user_id=current.manager.get_session(current.parent_id).user_id,
    ) == snapshot
    remaining, ready = await current.database.delegation_work_consumption(
        original.delegation_id, committed_rounds[0], set(), "no-admitted-request")
    assert remaining == set() and not ready
    assert await current.database.load_messages(original.delegation_id) == messages
    assert current.manager.dispatch_snapshot(original.delegation_id)["items"] == []
    assert starts.empty()
    await current.delegations.confirm_recording()

    await agents.unarchive_agent(original.target_agent_id)
    following = await current.delegations.follow_up_delegation(
        parent_session_id=current.parent_id, delegation_id=original.delegation_id,
        request="review after restoring the target",
    )
    await asyncio.wait_for(starts.get(), 5)
    await wait_finished(current.manager, following)
    assert following.state == "completed"
    assert following.work_id not in {original.work_id, committed_rounds[0]}
    assert starts.empty()
    await current.delegations.confirm_recording()
