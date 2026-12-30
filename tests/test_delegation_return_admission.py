"""Delegated return material is prepared before the original caller is restored."""

import asyncio
import json

import pytest

from server.agent_manager import AgentManager
from server.db.base import DatabaseBusy
from server.delegations import DelegationError
from server.mcp_identity import close_work, work_is_open
from server.sessions.runtime_types import SessionMailboxFull, SessionOwnerUnavailable
from server.sessions.submission import ReturnRefused, SubmissionReceipt
from tests.session_runtime import fail_destination_owner
from tests.test_delegation_restart_security import wait_live_scope
from tests.test_delegation_work import work_runtime as work_runtime


async def test_terminal_material_preparation_does_not_wake_archived_parent(work_runtime, monkeypatch, tmp_path):
    manager, delegations, parent, starts = work_runtime
    reading, release_material = asyncio.Event(), asyncio.Event()
    read = manager.db.read_session_result
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="controlled original return material",
    )
    await asyncio.wait_for(starts.get(), 3)

    async def prepare_original_material(session_id, request_id):
        if session_id == rec.delegation_id:
            reading.set()
            await release_material.wait()
        return await read(session_id, request_id)

    monkeypatch.setattr(manager.db, "read_session_result", prepare_original_material)
    await manager.archive_session(parent.id, replace=False)
    try:
        (tmp_path / "release").touch()
        await asyncio.wait_for(reading.wait(), 3)
        assert manager.get_session(parent.id) is None, "Pure return preparation must precede lifecycle wake-up"
        assert delegations.public_round(rec)["phase"] == "return_pending"
        release_material.set()
        await asyncio.wait_for(delegations.confirm_recording(), 3)
        assert rec.state == "completed" and rec.error is None
        original = await manager.source_receipt("delegation", f"agent-terminal:{rec.work_id}", session_id=parent.id)
        assert original is not None and original[1].accepted
        assert delegations.public_round(rec).get("phase") is None
        snapshot = manager.dispatch_snapshot(parent.id)
        assert snapshot["paused"] is True
        assert [item["request_id"] for item in snapshot["items"]] == [original[1].request_id]
        assert starts.empty()
    finally:
        release_material.set()
        (tmp_path / "release").touch()
        await delegations.confirm_recording()


async def test_question_material_is_prepared_before_archived_parent_wakes(work_runtime, monkeypatch):
    manager, delegations, parent, starts = work_runtime
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="held while asking",
    )
    await asyncio.wait_for(starts.get(), 3)
    await manager.archive_session(parent.id, replace=False)
    render = delegations._render_question_body
    preparation_membership = []

    def read_question_material(questions):
        preparation_membership.append(manager.get_session(parent.id))
        return render(questions)

    monkeypatch.setattr(delegations, "_render_question_body", read_question_material)
    question_id = await manager.create_pending_question(rec.delegation_id, [{"question": "Original question"}])
    await asyncio.wait_for(delegations.confirm_recording(), 3)
    assert preparation_membership == [None]
    original = await manager.source_receipt(
        "delegation", f"agent-question:{rec.work_id}:{question_id}", session_id=parent.id,
    )
    assert original is not None and original[1].accepted
    assert manager.has_pending_question(rec.delegation_id, question_id)
    assert rec.state == "running"
    snapshot = manager.dispatch_snapshot(parent.id)
    assert snapshot["paused"] and [item["request_id"] for item in snapshot["items"]] == [original[1].request_id]
    assert starts.empty()


@pytest.mark.parametrize("stop", ["cancel", "cancel-in-prepare", "delete"])
async def test_question_stops_before_retirement_finishes(work_runtime, monkeypatch, stop):
    manager, delegations, parent, starts = work_runtime
    monkeypatch.setattr("server.delegations.delegation_manager", delegations)
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="held while asking",
    )
    await asyncio.wait_for(starts.get(), 3)
    reached, sealed, release, recorded = (asyncio.Event() for _ in range(4))
    submit, retain = manager.start_message, manager.retain_result_notice
    save, retire = manager.db.compare_and_set_delegation_state, delegations.retire_session
    restore = manager._restore_task_return
    attempts = []

    async def pause_restore(*args, **kwargs):
        if kwargs["session_id"] == parent.id:
            reached.set()
            await sealed.wait()
        return await restore(*args, **kwargs)

    async def capacity(sid, prompt, **kwargs):
        if kwargs.get("delivery_id", "").startswith("agent-question:"):
            attempts.append(kwargs["delivery_id"])
            if stop == "cancel-in-prepare":
                reached.set()
                await sealed.wait()
            elif len(attempts) == 1:
                reached.set()
                raise SessionMailboxFull("No capacity")
        return await submit(sid, prompt, **kwargs)

    async def notice(sid, delivery_id, content):
        result = await retain(sid, delivery_id, content)
        if result and delivery_id.startswith("agent-question:") and "Automatic return stopped" in content:
            recorded.set()
        return result

    async def pause_cancel(sid, expected, snapshot, **kwargs):
        if sid == rec.delegation_id and json.loads(snapshot)["state"] == "cancelled":
            sealed.set()
            await release.wait()
        return await save(sid, expected, snapshot, **kwargs)

    async def pause_delete(sid, **kwargs):
        if sid == parent.id:
            assert manager.session_deleting(sid)
            async with manager._session_lifecycle_lock(sid):
                sealed.set()
                await release.wait()
        return await retire(sid, **kwargs)

    monkeypatch.setattr(manager, "start_message", capacity)
    monkeypatch.setattr(manager, "retain_result_notice", notice)
    if stop != "delete":
        monkeypatch.setattr(manager.db, "compare_and_set_delegation_state", pause_cancel)
    else:
        monkeypatch.setattr(manager, "_restore_task_return", pause_restore)
        monkeypatch.setattr(delegations, "retire_session", pause_delete)
    question_id = await manager.create_pending_question(rec.delegation_id, [{"question": "Original question"}])
    await asyncio.wait_for(reached.wait(), 3)
    operation = (delegations.cancel_delegation(rec.delegation_id, work_id=rec.work_id)
                 if stop != "delete" else manager.delete_session(parent.id))
    retiring = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(sealed.wait(), 3)
        assert not work_is_open(rec.work_id)
        await asyncio.wait_for(recorded.wait(), .7)
    finally:
        release.set()
        await asyncio.wait_for(retiring, 5)
    await delegations.confirm_recording()
    if stop != "delete":
        assert attempts == [f"agent-question:{rec.work_id}:{question_id}"]
        assert await manager.source_receipt("delegation", attempts[0], session_id=parent.id) is None
        assert rec.state == "cancelled"
        assert rec.to_public_dict()["terminal_disposition"] == "accepted"
    else:
        assert not attempts
        assert await manager.db.get_session_binding(parent.id) is None


@pytest.mark.parametrize("stop", ["answered", "delete-rollback", "shutdown", "close-admission"])
async def test_question_closed_during_real_parent_archive_never_starts_an_answer(work_runtime, monkeypatch, stop):
    manager, delegations, parent, starts = work_runtime
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="held while asking",
    )
    await asyncio.wait_for(starts.get(), 3)
    retiring, release_archive = asyncio.Event(), asyncio.Event()
    retire = manager._retire_application_history
    refused = asyncio.Event()
    admit = manager.admit_return

    async def observe(target, **kwargs):
        result = await admit(target, **kwargs)
        if target.delivery_id.startswith("agent-question:") and isinstance(result, ReturnRefused):
            assert result.reason == "busy"
            refused.set()
        return result

    monkeypatch.setattr(manager, "admit_return", observe)

    async def hold_retirement(session):
        if session.id == parent.id:
            retiring.set()
            await release_archive.wait()
        await retire(session)

    monkeypatch.setattr(manager, "_retire_application_history", hold_retirement)
    archive = asyncio.create_task(manager.archive_session(parent.id, replace=False))
    try:
        await asyncio.wait_for(retiring.wait(), 3)
        question_id = await manager.create_pending_question(rec.delegation_id, [{"question": "Original question"}])
        await asyncio.wait_for(refused.wait(), 1)
        async with asyncio.timeout(.7):
            if stop == "answered":
                await manager.close_pending_question(rec.delegation_id, question_id)
            elif stop == "delete-rollback":
                with pytest.raises(OSError, match="delete failed"):
                    async with delegations.seal_question_parent_observations(parent.id):
                        raise OSError("delete failed")
            elif stop == "close-admission":
                manager.close_admission()
            else:
                delegations.begin_shutdown()
            await delegations.confirm_recording()
        release_archive.set()
        await asyncio.wait_for(archive, 3)
        if stop != "answered":
            messages = await manager.db.load_messages(rec.delegation_id)
            notice, = [row for row in messages if row["type"] == "delivery_notice"]
            assert "Automatic return stopped" in notice["content"] and question_id in notice["content"]
            assert await manager.answer_question(rec.delegation_id, question_id, [{"text": "Manual answer"}])
        original = await manager.source_receipt(
            "delegation", f"agent-question:{rec.work_id}:{question_id}", session_id=parent.id,
        )
        assert original is None
        assert manager.get_session(parent.id) is None
        assert starts.empty() and rec.state == "running"
        assert not manager.has_pending_question(rec.delegation_id, question_id)
    finally:
        release_archive.set()
        await archive


async def test_parent_work_closed_during_terminal_preparation_cannot_wake_or_change_child_outcome(
    work_runtime, monkeypatch, tmp_path,
):
    manager, delegations, parent, starts = work_runtime
    await AgentManager(manager.db).create_agent(name="Leaf", backend="codex", user_id=parent.user_id)
    caller = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="held original caller",
    )
    scope = await wait_live_scope(await asyncio.wait_for(starts.get(), 3))
    rec = await delegations.start_delegation(
        parent_session_id=caller.delegation_id, agent_name="Leaf", request="controlled original leaf", scope=scope,
    )
    await asyncio.wait_for(starts.get(), 3)
    reading, release_material = asyncio.Event(), asyncio.Event()
    read = manager.db.read_session_result

    async def hold_original_material(session_id, request_id):
        if session_id == rec.delegation_id:
            reading.set()
            await release_material.wait()
        return await read(session_id, request_id)

    monkeypatch.setattr(manager.db, "read_session_result", hold_original_material)
    try:
        (tmp_path / "release").touch()
        await asyncio.wait_for(reading.wait(), 3)
        await manager.archive_session(caller.delegation_id, replace=False)
        close_work(caller.work_id)
        release_material.set()
        await asyncio.wait_for(delegations.confirm_recording(), 3)
        assert rec.parent_work_id == caller.work_id
        assert rec.state == "completed" and rec.error is None and rec._terminal_disposition == "closed"
        assert manager.get_session(caller.delegation_id) is None and starts.empty()
        assert await manager.source_receipt(
            "delegation", f"agent-terminal:{rec.work_id}", session_id=caller.delegation_id,
        ) is None
        rows = await manager.db.load_messages(rec.delegation_id)
        assert any(row["role"] == "assistant" and row["content"] == "reply" for row in rows)
    finally:
        release_material.set()
        (tmp_path / "release").touch()
        await delegations.confirm_recording()


@pytest.mark.parametrize("source", ["terminal", "question"])
async def test_unconfirmed_return_recovers_original_input_after_source_loss_and_parent_owner_failure(
    work_runtime, monkeypatch, source,
):
    manager, delegations, parent, starts = work_runtime
    submit, lookup = manager.start_message, manager.source_receipt
    submissions = []
    readable = False

    async def lose_ack(session_id, prompt, **kwargs):
        receipt = await submit(session_id, prompt, **kwargs)
        if session_id == parent.id and kwargs.get("delivery_id", "").startswith(f"agent-{source}:"):
            submissions.append(receipt.request_id)
            raise TimeoutError("Original delegated return acknowledgment lost")
        return receipt

    async def observe(*args, **kwargs):
        if submissions and not readable and args[1].startswith(f"agent-{source}:"):
            raise SessionOwnerUnavailable("Original delegated return receipt is temporarily unavailable")
        return await lookup(*args, **kwargs)

    monkeypatch.setattr(manager, "start_message", lose_ack)
    monkeypatch.setattr(manager, "source_receipt", observe)
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker",
        request="held while asking" if source == "question" else "One original child result",
    )
    await asyncio.wait_for(starts.get(), 3)
    question_id = None
    if source == "question":
        question_id = await manager.create_pending_question(rec.delegation_id, [{"question": "Original question"}])
    await asyncio.wait_for(delegations.confirm_recording(), 3)
    if source == "terminal":
        # Completion owns the terminal relay and may enter after start returns.
        async with asyncio.timeout(3):
            while rec._terminal_disposition is None:
                await asyncio.sleep(.01)
        await delegations.confirm_recording()
        assert rec.state == "completed" and rec.error is None
        assert rec._terminal_disposition == "unknown"
    else:
        assert rec._question_deliveries[question_id].disposition == "unknown"
    assert len(submissions) == 1
    await fail_destination_owner(manager, parent, monkeypatch)
    try:
        if source == "terminal":
            assert await manager.delete_session(rec.delegation_id)
        else:
            await manager.close_pending_question(rec.delegation_id, question_id)
        readable = True

        async def deleted_material(*args, **kwargs):
            pytest.fail("An admitted delegated return must not read deleted child material")

        def closed_question_material(*args, **kwargs):
            pytest.fail("An admitted question must not prepare a closed question again")

        monkeypatch.setattr(manager.db, "read_session_result", deleted_material)
        monkeypatch.setattr(delegations, "_render_question_body", closed_question_material)
        if source == "terminal":
            await delegations._command(delegations._inject_terminal(rec))
            delivery_id = f"agent-terminal:{rec.work_id}"
            assert rec.state == "completed" and rec.error is None and rec._terminal_disposition == "duplicate"
        else:
            await manager._broadcast({
                "type": "question_request", "session_id": rec.delegation_id, "work_id": rec.work_id,
                "question_id": question_id, "questions": [{"question": "Stale question event"}],
            })
            delivery_id = f"agent-question:{rec.work_id}:{question_id}"
            assert not manager.has_pending_question(rec.delegation_id, question_id)
        await delegations.confirm_recording()
        original = await manager.source_receipt("delegation", delivery_id, session_id=parent.id)
        assert original is not None and original[1].request_id == submissions[0]
        assert len(submissions) == 1 and starts.empty()
        queued = manager.dispatch_snapshot(parent.id)
        assert queued["paused"] and [item["request_id"] for item in queued["items"]] == submissions
    finally:
        # Retire the deliberately failed Owner through its real lifecycle
        # before the fixture's ordinary Stop cleanup reaches it.
        await manager.archive_session(parent.id, replace=False)


@pytest.mark.parametrize("busy", [
    "cancel", "accepted", "closed", "unknown", "race", "delete", "receipt", "overlap", "notice", "conflict",
])
async def test_rejected_nested_follow_up_settles_only_its_original_work(
    work_runtime, monkeypatch, tmp_path, busy,
):
    manager, delegations, parent, starts = work_runtime
    await AgentManager(manager.db).create_agent(name="Leaf", backend="codex", user_id=parent.user_id)
    caller = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="controlled nested caller",
    )
    context = await asyncio.wait_for(starts.get(), 3)
    scope = await wait_live_scope(context)
    token = next(entry.credential for entry in context.mcp_servers if entry.key == "ask_agent")
    leaf = await delegations.start_delegation(
        parent_session_id=caller.delegation_id, agent_name="Leaf", request="round one leaf", scope=scope,
    )
    await asyncio.wait_for(starts.get(), 3)
    async with asyncio.timeout(3):
        while leaf.state == "running":
            await asyncio.sleep(0.01)
    await delegations.confirm_recording()
    await manager.archive_session(leaf.delegation_id, replace=False)
    submit, lookup, compare = manager.start_message, manager.source_receipt, manager.db.compare_and_set_delegation_state
    refused, returns, withdrawals = [], [], []
    blocked, release = asyncio.Event(), asyncio.Event()
    receipt_writes = []
    cancellation = None
    candidate_ready = busy in {"closed", "overlap", "notice", "conflict"}
    closed_return = candidate_ready or busy in {"race", "delete"}
    monkeypatch.setattr("server.delegations.delegation_manager", delegations)
    readable = False

    async def refuse_input(sid, *args, **kwargs):
        if sid == leaf.delegation_id and not refused:
            refused.append(kwargs["work_id"])
            close_work(kwargs["work_id"])
        if sid == caller.delegation_id:
            returns.append(kwargs["delivery_id"])
            if closed_return:
                return SubmissionReceipt.closed("closed-parent", "withdrawn")
        receipt = await submit(sid, *args, **kwargs)
        if sid == leaf.delegation_id and busy == "race":
            # Explicit cancellation commits while the original refusal is in flight.
            assert not receipt.accepted
            await delegations.cancel_delegation(sid, work_id=refused[0])
        if sid == leaf.delegation_id and candidate_ready:
            # The previous reply has been consumed. Only this refusal now blocks sealing.
            (tmp_path / "release").touch()
            async with asyncio.timeout(4):
                while caller._candidate_request_id is None or caller._child_work_ids != {refused[0]}:
                    await asyncio.sleep(.01)
            assert caller.state == "running"
        if sid == caller.delegation_id and busy == "unknown" and not readable:
            raise TimeoutError("Lost original return acknowledgment")
        return receipt

    async def lookup_original(source, delivery_id, **kwargs):
        if busy == "unknown" and returns and delivery_id == returns[0] and not readable:
            raise SessionOwnerUnavailable("Original receipt temporarily unreadable")
        return await lookup(source, delivery_id, **kwargs)

    async def contend_once(sid, expected, snapshot, **kwargs):
        nonlocal cancellation
        data = json.loads(snapshot)
        if busy == "overlap" and sid == leaf.delegation_id and data["state"] == "cancelled" and cancellation is None:
            # Queue explicit cancellation on the same lock before setup can roll back.
            current = delegations.get_delegation(sid)
            cancellation = asyncio.create_task(delegations.cancel_delegation(sid, work_id=refused[0]))
            async with asyncio.timeout(3):
                while current._selected_cancellation is None:
                    await asyncio.sleep(.01)
            raise DatabaseBusy("Setup lost the first cancellation write")
        if busy == "cancel" and sid == leaf.delegation_id and data["state"] == "cancelled":
            raise DatabaseBusy("Before cancellation")
        if busy == "receipt" and sid == leaf.delegation_id and data["terminal_disposition"] == "accepted":
            receipt_writes.append(snapshot)
            if len(receipt_writes) == 1:
                raise DatabaseBusy("Original receipt recording")
        if (busy != "cancel" and sid == caller.delegation_id and refused
                and refused[0] in json.loads(expected)["child_work_ids"] and refused[0] not in data["child_work_ids"]):
            withdrawals.append(refused[0])
            if len(withdrawals) == 1:
                if busy == "conflict":
                    return False
                raise DatabaseBusy("After cancellation")
            if busy == "delete":
                blocked.set()
                await release.wait()
        return await compare(sid, expected, snapshot, **kwargs)

    async def fail_notice(event):
        if event["type"] == "delegation_delivery" and event["session_id"] == caller.delegation_id:
            assert event["delegation"]["work_id"] == refused[0]
            raise DelegationError("Required closed return notification failed")

    if busy == "notice":
        manager.on_broadcast("refused return", fail_notice, user_id=parent.user_id, required=True)
    monkeypatch.setattr(manager, "start_message", refuse_input)
    monkeypatch.setattr(manager, "source_receipt", lookup_original)
    monkeypatch.setattr(manager.db, "compare_and_set_delegation_state", contend_once)
    url = f"/api/sessions/{caller.delegation_id}/delegations/{leaf.delegation_id}"
    request = asyncio.create_task(manager.work_test_client.post(
        url + "/follow-up", headers={"Authorization": f"Bearer {token}"}, json={"request": "refused follow-up"},
    ))
    if busy == "delete":
        try:
            await asyncio.wait_for(blocked.wait(), 4)
            deletion = asyncio.create_task(manager.delete_session(caller.delegation_id))
            drain = asyncio.create_task(delegations.confirm_recording(return_session_id=caller.delegation_id))
            async with asyncio.timeout(3):
                while not manager.session_deleting(caller.delegation_id):
                    await asyncio.sleep(.01)
            assert not any(task.done() for task in (request, deletion, drain))
        finally:
            release.set()
        assert await asyncio.wait_for(deletion, 5)
        await drain
    response = await asyncio.wait_for(request, 6)
    if busy == "overlap":
        assert cancellation is not None
        assert (await asyncio.wait_for(cancellation, 3)).state == "cancelled"
    assert len(refused) == 1 and not work_is_open(refused[0])
    assert "X-Octopus-Delegation-Admission" not in response.headers
    current = delegations.get_delegation(leaf.delegation_id)
    if busy == "cancel":
        assert response.status_code == 503 and current is leaf
        assert manager.get_session(leaf.delegation_id) is None and not returns
    else:
        if busy == "notice":
            assert response.status_code == 503 and response.json()["detail"] == "Required closed return notification failed"
            manager.remove_broadcast("refused return")
        elif busy == "conflict":
            assert response.status_code == 409
            assert current.work_id in caller._child_work_ids and caller.state == "running"
            with pytest.raises(RuntimeError, match="Delegation command cleanup failed"):
                await delegations.confirm_recording(return_session_id=caller.delegation_id)
            await delegations.cancel_delegation(leaf.delegation_id, work_id=current.work_id)
        else:
            assert response.status_code == 200, response.text
        assert current.state == "cancelled" and current.work_id == refused[0]
        assert manager.get_session(leaf.delegation_id) is not None
        expected = "closed" if closed_return else ("accepted" if busy == "receipt" else busy)
        assert current._terminal_disposition == expected
        if busy == "receipt":
            assert len(receipt_writes) == 2 and receipt_writes[0] == receipt_writes[1]
        if busy == "unknown":
            assert refused[0] in caller._child_work_ids and not withdrawals
            next_round = await delegations.follow_up_delegation(
                parent_session_id=caller.delegation_id, delegation_id=leaf.delegation_id,
                request="controlled later round", scope=scope,
            )
            await asyncio.wait_for(starts.get(), 3)
            readable = True
            await delegations.cancel_delegation(leaf.delegation_id, work_id=refused[0])
            assert current._terminal_disposition == "duplicate"
            assert next_round.state == "running" and next_round.work_id in caller._child_work_ids
        assert returns == [f"agent-terminal:{refused[0]}"]
        assert withdrawals == refused * 2
    assert refused[0] not in caller._child_work_ids
    if busy == "delete":
        assert await manager.db.get_session_binding(caller.delegation_id) is None
        await delegations.confirm_recording()
        assert not delegations.drain_blockers()
        return
    if candidate_ready:
        assert caller.state == "completed"
    else:
        assert caller.state == "running"
    saved = await manager.db.load_delegation_state(
        caller.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
    )
    assert refused[0] not in json.loads(saved)["child_work_ids"]
    (tmp_path / "release").touch()
    async with asyncio.timeout(5):
        while caller.state == "running":
            await asyncio.sleep(.01)
    await delegations.confirm_recording()
    assert caller.state == "completed" and not caller._child_work_ids
    assert len(manager.dispatch_snapshot(parent.id)["items"]) == 1
    assert not delegations.drain_blockers()


async def _nested_follow_up_ready(work_runtime, monkeypatch):
    manager, delegations, parent, starts = work_runtime
    monkeypatch.setattr("server.delegations.delegation_manager", delegations)
    await AgentManager(manager.db).create_agent(name="Leaf", backend="codex", user_id=parent.user_id)
    caller = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="controlled caller",
    )
    scope = await wait_live_scope(await asyncio.wait_for(starts.get(), 3))
    leaf = await delegations.start_delegation(
        parent_session_id=caller.delegation_id, agent_name="Leaf", request="first leaf", scope=scope,
    )
    await asyncio.wait_for(starts.get(), 3)
    async with asyncio.timeout(4):
        while leaf.state == "running":
            await asyncio.sleep(.01)
    await delegations.confirm_recording()
    return caller, scope, leaf


@pytest.mark.parametrize("timing", ["committed", "pending", "busy", "busy_before_lookup_returns", "busy_lookup"])
async def test_cancel_during_follow_up_parent_lookup_settles_unsubmitted_work(
    work_runtime, monkeypatch, tmp_path, timing,
):
    manager, delegations, _, _ = work_runtime
    caller, scope, leaf = await _nested_follow_up_ready(work_runtime, monkeypatch)
    identity, submit = manager.db.get_agent_identity, manager.start_message
    compare = manager.db.compare_and_set_delegation_state
    reading, resume, returning = asyncio.Event(), asyncio.Event(), asyncio.Event()
    saving, commit = asyncio.Event(), asyncio.Event()
    inputs, returns, attempts, retired = [], [], [], []
    close = manager.close_work

    async def record_retirement(work_id):
        retired.append(work_id)
        return await close(work_id)

    async def pause_lookup(agent_id, user_id=None):
        result = await identity(agent_id, user_id)
        if agent_id == caller.target_agent_id and not reading.is_set():
            reading.set()
            await resume.wait()
            returning.set()
            if timing == "busy_lookup":
                raise DatabaseBusy("Parent lookup busy")
        return result

    async def pause_cancellation(sid, expected, snapshot, **kwargs):
        data = json.loads(snapshot)
        if sid == leaf.delegation_id and data["state"] == "cancelled" and data["terminal_disposition"] is None:
            attempts.append((expected, snapshot))
            saving.set()
            await commit.wait()
            if timing.startswith("busy") and len(attempts) == 1:
                raise DatabaseBusy("Explicit cancellation write busy")
        return await compare(sid, expected, snapshot, **kwargs)

    async def closed_return(sid, *args, **kwargs):
        if sid == leaf.delegation_id:
            inputs.append(kwargs["work_id"])
        if sid == caller.delegation_id:
            returns.append(kwargs["delivery_id"])
            return SubmissionReceipt.closed("closed-parent", "withdrawn")
        return await submit(sid, *args, **kwargs)

    monkeypatch.setattr(manager.db, "get_agent_identity", pause_lookup)
    monkeypatch.setattr(manager.db, "compare_and_set_delegation_state", pause_cancellation)
    monkeypatch.setattr(manager, "close_work", record_retirement)
    monkeypatch.setattr(manager, "start_message", closed_return)
    following = asyncio.create_task(delegations.follow_up_delegation(
        parent_session_id=caller.delegation_id, delegation_id=leaf.delegation_id,
        request="cancel before submission", scope=scope,
    ))
    try:
        await asyncio.wait_for(reading.wait(), 3)
        current = delegations.get_delegation(leaf.delegation_id)
        assert current is not leaf and current.work_id in caller._child_work_ids
        cancelling = asyncio.create_task(delegations.cancel_delegation(
            leaf.delegation_id, work_id=current.work_id, reason="explicit cancellation",
        ))
        await asyncio.wait_for(saving.wait(), 3)
        if timing in {"committed", "busy_before_lookup_returns"}:
            commit.set()
            await asyncio.wait_for(asyncio.wait({cancelling}), 3)
        resume.set()
        # Setup checks permission synchronously when the lookup returns.
        await asyncio.wait_for(returning.wait(), 3)
    finally:
        resume.set()
        commit.set()
    if timing.startswith("busy"):
        with pytest.raises(DatabaseBusy, match="Explicit cancellation write busy"):
            await asyncio.wait_for(cancelling, 3)
    else:
        assert await asyncio.wait_for(cancelling, 3) is current
    assert await asyncio.wait_for(following, 4) is current
    if timing.startswith("busy"):
        assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert retired.count(current.work_id) == 1
    assert current.state == "cancelled" and current.error == "explicit cancellation"
    assert not inputs and returns == [f"agent-terminal:{current.work_id}"]
    assert current._terminal_disposition == "closed"
    assert current.work_id not in caller._child_work_ids
    await delegations.confirm_recording(return_session_id=caller.delegation_id)
    (tmp_path / "release").touch()
    async with asyncio.timeout(4):
        while caller.state == "running":
            await asyncio.sleep(.01)
    await delegations.confirm_recording()
    assert caller.state == "completed" and not caller._child_work_ids
    assert not delegations.drain_blockers()


@pytest.mark.parametrize(("delete_parent", "busy_rollback"), [(False, False), (True, False), (False, True)])
async def test_deletion_recovers_refused_follow_up_before_retrying_its_parent_withdrawal(
    work_runtime, monkeypatch, tmp_path, delete_parent, busy_rollback,
):
    manager, delegations, _, _ = work_runtime
    caller, scope, leaf = await _nested_follow_up_ready(work_runtime, monkeypatch)
    submit, read = manager.start_message, manager.db.get_submission_for_request
    compare = manager.db.compare_and_set_delegation_state
    inputs, observations, returns, withdrawals = [], [], [], []

    async def unavailable(sid, *args, **kwargs):
        if sid == leaf.delegation_id:
            inputs.append(kwargs["request_id"])
            raise SessionOwnerUnavailable("Child submission unavailable")
        if sid == caller.delegation_id:
            returns.append(kwargs["delivery_id"])
            return SubmissionReceipt.closed("closed-parent", "withdrawn")
        return await submit(sid, *args, **kwargs)

    async def read_original(sid, request_id):
        if sid == leaf.delegation_id and request_id in inputs:
            observations.append(request_id)
            if not busy_rollback and len(observations) == 1:
                raise OSError("First read unavailable")
        return await read(sid, request_id)

    async def refuse_rollback(sid, expected, snapshot, **kwargs):
        if sid == leaf.delegation_id and json.loads(snapshot)["work_id"] == leaf.work_id:
            raise DatabaseBusy("Rollback unavailable")
        return await compare(sid, expected, snapshot, **kwargs)

    monkeypatch.setattr(manager, "start_message", unavailable)
    monkeypatch.setattr(manager.db, "get_submission_for_request", read_original)
    if busy_rollback:
        monkeypatch.setattr(manager.db, "compare_and_set_delegation_state", refuse_rollback)
    failure = "Rollback unavailable" if busy_rollback else "First read unavailable"
    with pytest.raises(DatabaseBusy if busy_rollback else OSError, match=failure):
        await delegations.follow_up_delegation(
            parent_session_id=caller.delegation_id, delegation_id=leaf.delegation_id,
            request="unconfirmed follow-up", scope=scope,
        )
    work = delegations.get_delegation(leaf.delegation_id).work_id
    cancelled = await delegations.cancel_delegation(leaf.delegation_id, work_id=work)
    assert cancelled.state == "cancelled" and cancelled._terminal_disposition == "closed"
    (tmp_path / "release").touch()
    async with asyncio.timeout(4):
        while caller._candidate_request_id is None or caller._child_work_ids != {work}:
            await asyncio.sleep(.01)

    async def first_withdrawal_misses(sid, expected, snapshot, **kwargs):
        if sid == caller.delegation_id and work not in json.loads(snapshot)["child_work_ids"]:
            withdrawals.append(work)
            if len(withdrawals) == 1:
                return False
        return await compare(sid, expected, snapshot, **kwargs)

    monkeypatch.setattr(manager.db, "compare_and_set_delegation_state", first_withdrawal_misses)
    target = caller.delegation_id if delete_parent else leaf.delegation_id
    with pytest.raises(DelegationError, match="state changed concurrently"):
        await manager.delete_session(target)
    assert len(inputs) == 1 and observations == inputs * (1 if busy_rollback else 2)
    assert caller._child_work_ids == {work}
    with pytest.raises(RuntimeError, match="Delegation command cleanup failed"):
        await delegations.confirm_recording(return_session_id=caller.delegation_id)
    if delete_parent:
        assert await manager.delete_session(caller.delegation_id)
    else:
        await delegations.cancel_delegation(leaf.delegation_id, work_id=work)
        # Deleting the child hands its remaining return to a separate command.
        async with asyncio.timeout(4):
            while caller.state == "running":
                await asyncio.sleep(.01)
    assert withdrawals == [work, work] and caller.state == "completed" and not caller._child_work_ids
    await delegations.confirm_recording(return_session_id=caller.delegation_id)
    await delegations.confirm_recording()
    if not delete_parent:
        assert await manager.delete_session(leaf.delegation_id)
        assert await manager.delete_session(caller.delegation_id)
    await delegations.confirm_recording()
    assert returns == [f"agent-terminal:{work}"] and not delegations.drain_blockers()


@pytest.mark.parametrize("disposition", ["closed", "unknown"])
async def test_nested_follow_up_rejection_waits_for_concurrent_terminal_injection(
    work_runtime, monkeypatch, tmp_path, disposition,
):
    manager, delegations, parent, starts = work_runtime
    await AgentManager(manager.db).create_agent(name="Leaf", backend="codex", user_id=parent.user_id)
    caller = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="held nested caller",
    )
    scope = await wait_live_scope(await asyncio.wait_for(starts.get(), 3))
    leaf = await delegations.start_delegation(
        parent_session_id=caller.delegation_id, agent_name="Leaf", request="round one leaf", scope=scope,
    )
    await asyncio.wait_for(starts.get(), 3)
    (tmp_path / "release").touch()
    async with asyncio.timeout(3):
        while leaf.state == "running":
            await asyncio.sleep(0.01)
    await asyncio.wait_for(delegations.confirm_recording(), 3)
    assert leaf.state == "completed"

    injected_started = asyncio.Event()
    release_injection = asyncio.Event()
    original_inject = delegations._inject_terminal
    observer_task: asyncio.Task[None] | None = None

    async def refuse_child(*args, **kwargs):
        return SubmissionReceipt.closed("follow-up-concurrent-req", "withdrawn")

    async def fake_concurrent_observer(rec):
        injected_started.set()
        await release_injection.wait()
        rec._terminal_disposition = disposition
        rec._terminal_injecting = False

    async def intercept_inject(rec, *, request_id=None):
        nonlocal observer_task
        if rec.delegation_id == leaf.delegation_id and rec.state == "cancelled" and observer_task is None:
            rec._terminal_injecting = True
            observer_task = asyncio.create_task(fake_concurrent_observer(rec))
            rec._terminal_command = observer_task
            await injected_started.wait()
            return
        await original_inject(rec, request_id=request_id)

    monkeypatch.setattr(delegations, "_submit_child", refuse_child)
    monkeypatch.setattr(delegations, "_inject_terminal", intercept_inject)

    follow_up = asyncio.create_task(delegations.follow_up_delegation(
        parent_session_id=caller.delegation_id, delegation_id=leaf.delegation_id,
        request="round two concurrent rejection", scope=scope,
    ))
    try:
        await asyncio.wait_for(injected_started.wait(), 3)
        await asyncio.sleep(0.05)
        assert not follow_up.done(), "follow_up must wait for the concurrent terminal observer"
        release_injection.set()
        round2 = await asyncio.wait_for(follow_up, 3)
        assert round2.state == "cancelled"
        assert not work_is_open(round2.work_id)
        assert round2._terminal_disposition == disposition
        if disposition == "unknown":
            assert round2.work_id in caller._child_work_ids
        else:
            assert round2.work_id not in caller._child_work_ids
    finally:
        release_injection.set()
        if observer_task is not None and not observer_task.done():
            await observer_task
        if not follow_up.done():
            await follow_up
