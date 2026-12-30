"""Delegation results finish rounds without retiring their conversations."""

from __future__ import annotations

import asyncio
import gc
import json
import shlex
import weakref

import pytest

from server.agent_manager import AgentManager
from server.delegations import DelegationError, DelegationManager
from server.mcp_identity import work_is_open
from tests.test_delegation_restart import runtime as runtime
from tests.test_delegation_restart import wait_finished
from tests.test_delegation_restart_security import wait_live_scope
from tests.test_delegation_work import wait_state
from tests.test_delegation_work import work_runtime as work_runtime


async def test_completed_conversation_accepts_human_follow_up_before_and_after_restart(runtime):
    boot, starts = runtime
    first_boot = await boot()
    rec = await first_boot.delegations.start_delegation(
        parent_session_id=first_boot.parent_id, agent_name="Worker", request="review first",
    )
    await asyncio.wait_for(starts.get(), 5)
    await wait_finished(first_boot.manager, rec)
    await first_boot.delegations.confirm_recording()
    await first_boot.manager.await_session_execution(rec.delegation_id, timeout=5)
    assert rec.state == "completed"
    assert first_boot.manager.get_session(rec.delegation_id) is not None
    original_returns = first_boot.manager.dispatch_snapshot(first_boot.parent_id)["items"]
    assert len(original_returns) == 1

    human = await first_boot.manager.start_message(rec.delegation_id, "human follow-up")
    context = await asyncio.wait_for(starts.get(), 5)
    assert human.accepted and context.resume_id == "restart-thread"
    completion = await asyncio.wait_for(human.wait(), 5)
    assert completion.input_request_id == human.request_id
    await first_boot.delegations.confirm_recording()
    assert completion.outcome.status == "success"
    assert first_boot.manager.dispatch_snapshot(first_boot.parent_id)["items"] == original_returns
    assert first_boot.delegations.get_delegation(rec.delegation_id) is rec
    assert rec.state == "completed"

    await first_boot.close()
    second_boot = await boot()
    assert starts.empty()
    child = second_boot.manager.get_session(rec.delegation_id)
    assert child is not None and child.origin == "delegation"
    assert child.parent_session_id == first_boot.parent_id
    assert second_boot.manager.dispatch_snapshot(second_boot.parent_id)["items"] == []
    human = await second_boot.manager.start_message(child.id, "human after restart")
    context = await asyncio.wait_for(starts.get(), 5)
    assert human.accepted and context.resume_id == "restart-thread"
    assert (await asyncio.wait_for(human.wait(), 5)).outcome.status == "success"
    await second_boot.delegations.confirm_recording()
    assert second_boot.manager.dispatch_snapshot(second_boot.parent_id)["items"] == []
    restored = second_boot.delegations.get_delegation(child.id)
    assert restored.work_id == rec.work_id and restored.state == "completed"


async def test_failed_setup_still_archives_the_unadmitted_child(runtime, monkeypatch):
    boot, _ = runtime
    current = await boot()
    save = current.database.compare_and_set_delegation_state
    refused = False

    async def archive_target_after_registration(*args, **kwargs):
        nonlocal refused
        saved = await save(*args, **kwargs)
        if not refused:
            refused = True
            await AgentManager(current.database).archive_agent(kwargs["target_agent_id"])
        return saved

    monkeypatch.setattr(current.database, "compare_and_set_delegation_state", archive_target_after_registration)
    with pytest.raises(DelegationError, match="Agent not found or archived"):
        await current.delegations.start_delegation(
            parent_session_id=current.parent_id, agent_name="Worker", request="never admitted",
        )
    rec = current.delegations.list_delegations(current.parent_id)[0]
    assert rec.state == "cancelled"
    assert rec.error == "Delegation setup ended before child request admission"
    assert current.manager.get_session(rec.delegation_id) is None
    archived = await current.manager.load_archived_session_detail(rec.delegation_id)
    assert archived is not None
    assert archived.messages == []


async def test_explicit_archive_stays_read_only_after_restart_until_parent_follow_up(runtime):
    boot, starts = runtime
    current = await boot()
    rec = await current.delegations.start_delegation(
        parent_session_id=current.parent_id, agent_name="Worker", request="review first",
    )
    await asyncio.wait_for(starts.get(), 5)
    await wait_finished(current.manager, rec)
    await current.delegations.confirm_recording()
    assert current.manager.get_session(rec.delegation_id) is not None
    await current.manager.archive_session(rec.delegation_id, replace=False)
    await current.close()

    restored = await boot()
    assert restored.manager.get_session(rec.delegation_id) is None
    archived = await restored.manager.load_archived_session_detail(rec.delegation_id)
    assert archived is not None and archived.archived
    assert starts.empty()
    follow_up = await restored.delegations.follow_up_delegation(
        parent_session_id=restored.parent_id, delegation_id=rec.delegation_id,
        request="explicit next round",
    )
    context = await asyncio.wait_for(starts.get(), 5)
    assert context.resume_id == "restart-thread"
    assert follow_up.work_id != rec.work_id
    assert restored.manager.get_session(rec.delegation_id) is not None
    await wait_finished(restored.manager, follow_up)
    await restored.delegations.confirm_recording()
    assert follow_up.state == "completed"
    assert restored.manager.get_session(rec.delegation_id) is not None


async def test_background_return_after_human_follow_up_keeps_original_work_and_does_not_relay_twice(
    work_runtime, tmp_path,
):
    manager, delegations, parent, starts = work_runtime
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="controlled round",
    )
    context = await asyncio.wait_for(starts.get(), 5)
    await wait_live_scope(context)
    token = next(entry.credential for entry in context.mcp_servers if entry.key == "bg")
    release_bg = tmp_path / "release-bg"
    response = await manager.work_test_client.post(
        f"/api/sessions/{rec.delegation_id}/bg-tasks",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "command": f"while [ ! -f {shlex.quote(str(release_bg))} ]; do sleep 0.01; done; echo 'late work result'",
            "idle_timeout_seconds": 0,
        },
    )
    assert response.status_code == 201
    (tmp_path / "release").touch()
    await wait_state(delegations, rec.delegation_id, "completed")
    await delegations.confirm_recording()
    await manager.await_session_execution(rec.delegation_id, timeout=5)
    original_return = manager.dispatch_snapshot(parent.id)["items"]
    assert len(original_return) == 1
    assert manager.get_session(rec.delegation_id) is not None
    assert work_is_open(rec.work_id)

    human = await manager.start_message(rec.delegation_id, "human follow-up")
    await asyncio.wait_for(starts.get(), 5)
    assert (await asyncio.wait_for(human.wait(), 5)).outcome.status == "success"
    assert work_is_open(rec.work_id)
    release_bg.touch()
    returned = await asyncio.wait_for(starts.get(), 5)
    assert "late work result" in returned.prompt
    await manager.await_session_execution(rec.delegation_id, timeout=5)
    await delegations.confirm_recording()
    assert manager.get_session(rec.delegation_id) is not None
    assert manager.dispatch_snapshot(parent.id)["items"] == original_return
    assert delegations.get_delegation(rec.delegation_id) is rec and rec.state == "completed"
    assert work_is_open(rec.work_id)


async def restore_other_parent(delegations, db, monkeypatch, parent_id, count=1025):
    # Model a different parent's settled workload through the startup boundary.
    async def rows():
        return [
            dict(id=f"other-{idx}", parent_session_id=parent_id, agent_id="worker", delegation_state=json.dumps({
                "work_id": f"work-{idx}", "parent_work_id": f"caller-{idx % 2}", "target_agent_name": "Worker",
                "request": "finished", "created_at": "2026-01-01T00:00:00Z", "state": "completed",
                "finished_at": "2026-01-01T00:00:01Z", "error": None, "child_work_ids": [],
                "candidate_request_id": None, "terminal_disposition": "accepted", "terminal_delivery_error": None,
            }, sort_keys=True, separators=(",", ":")))
            for idx in range(count)
        ]

    with monkeypatch.context() as patch:
        patch.setattr(db, "load_delegation_states", rows)
        await delegations.restore()


async def test_other_parent_history_cannot_displace_running_completed_or_deleted_rounds(runtime, monkeypatch):
    boot, starts = runtime
    current = await boot()
    delegations = current.delegations
    running = await delegations.start_delegation(
        parent_session_id=current.parent_id, agent_name="Worker", request="held running",
    )
    try:
        await asyncio.wait_for(starts.get(), 5)
        first = await delegations.start_delegation(
            parent_session_id=current.parent_id, agent_name="Worker", request="first",
        )
        await asyncio.wait_for(starts.get(), 5)
        await wait_finished(current.manager, first)
        await delegations.confirm_recording()
        await restore_other_parent(delegations, current.database, monkeypatch, "another-parent")
        assert delegations.list_delegations(current.parent_id) == [first, running]
        assert running.state == "running"
        resumed = await delegations.follow_up_delegation(
            parent_session_id=current.parent_id, delegation_id=first.delegation_id, request="again",
        )
        await asyncio.wait_for(starts.get(), 5)
        await wait_finished(current.manager, resumed)
        await delegations.confirm_recording()
        assert resumed.state == "completed" and resumed.work_id != first.work_id
        assert await current.manager.delete_session(first.delegation_id)
        assert delegations.get_delegation(first.delegation_id, work_id=first.work_id) is first
        assert delegations.get_delegation(first.delegation_id) is resumed
        with pytest.raises(DelegationError):
            await delegations.follow_up_delegation(
                parent_session_id=current.parent_id, delegation_id=first.delegation_id, request="deleted",
            )
    finally:
        await delegations.cancel_delegation(running.delegation_id, work_id=running.work_id)
        await current.manager.await_session_execution(running.delegation_id, timeout=5)
        await delegations.confirm_recording()


@pytest.mark.parametrize("phase", ["spawn", "running", "settlement"])
@pytest.mark.parametrize("delete_parent", [False, True])
async def test_old_round_retirement_joins_its_bg_after_unrelated_history(
    work_runtime, monkeypatch, tmp_path, phase, delete_parent,
):
    manager, delegations, parent, starts = work_runtime
    monkeypatch.setattr("server.delegations.delegation_manager", delegations)
    client = manager.work_test_client
    first = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="controlled round",
    )
    context = await asyncio.wait_for(starts.get(), 3)
    await wait_live_scope(context)
    token = next(entry.credential for entry in context.mcp_servers if entry.key == "bg")
    spawned, handoff = asyncio.Event(), asyncio.Event()
    writing, commit = asyncio.Event(), asyncio.Event()
    spawn, update = asyncio.create_subprocess_exec, manager.db.update_bg_task
    processes = []

    async def intercept_spawn(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        if args[0] == "/bin/sh":
            processes.append(process)
            spawned.set()
            if phase == "spawn":
                await handoff.wait()
        return process

    async def pause_settlement(task_id, **fields):
        if "completed_at" in fields:
            writing.set()
            await commit.wait()
        await update(task_id, **fields)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", intercept_spawn)
    monkeypatch.setattr(manager.db, "update_bg_task", pause_settlement)
    creating = asyncio.create_task(client.post(
        f"/api/sessions/{first.delegation_id}/bg-tasks", headers={"Authorization": f"Bearer {token}"},
        json={"command": "exit 0" if phase == "settlement" else "exec sleep 30", "idle_timeout_seconds": 0},
    ))
    waiting = []
    try:
        await asyncio.wait_for(spawned.wait(), 3)
        if phase != "spawn":
            assert (await asyncio.wait_for(asyncio.shield(creating), 3)).status_code == 201
        if phase == "settlement":
            await asyncio.wait_for(writing.wait(), 3)
        assert (processes[0].returncode is not None) == (phase == "settlement")
        (tmp_path / "release").touch()
        await wait_state(delegations, first.delegation_id, "completed")
        await delegations.confirm_recording()
        answer = manager.dispatch_snapshot(parent.id)["items"]
        assert len(answer) == 1
        second = await delegations.follow_up_delegation(
            parent_session_id=parent.id, delegation_id=first.delegation_id, request="held new round",
        )
        await wait_live_scope(await asyncio.wait_for(starts.get(), 3))
        await restore_other_parent(delegations, manager.db, monkeypatch, "other")
        other = delegations.list_delegations("other")
        assert [r.work_id for r in other] == [f"work-{i}" for i in range(25)]
        url = f"/api/sessions/{parent.id}/delegations/{first.delegation_id}"
        if delete_parent:
            waiting.append(asyncio.create_task(manager.delete_session(parent.id)))
        else:
            for _ in range(2):
                waiting.append(asyncio.create_task(client.post(url + "/cancel", json={"work_id": first.work_id})))
        async with asyncio.timeout(5):
            while work_is_open(first.work_id):
                await asyncio.sleep(.01)
        assert not any(task.done() for task in waiting)
        handoff.set()
        await asyncio.wait_for(writing.wait(), 5)
        assert processes[0].returncode is not None and not any(task.done() for task in waiting)
        commit.set()
        results = await asyncio.wait_for(asyncio.gather(*waiting), 6)
        task = await manager.work_test_bg.get_task((await creating).json()["id"])
        assert task.status == ("completed" if phase == "settlement" else "cancelled")
        assert first.state == "completed" and delegations.list_delegations("other") == other
        if delete_parent:
            assert results == [True] and second.state == "cancelled"
            assert not manager.has_pending_or_active_work(second.delegation_id, second.work_id)
        else:
            for result in results:
                assert result.status_code == 200 and result.json()["state"] == "completed"
                assert result.json()["work_id"] == first.work_id
            assert second.state == "running" and work_is_open(second.work_id)
            assert manager.dispatch_snapshot(parent.id)["items"] == answer
    finally:
        handoff.set()
        commit.set()
        await asyncio.gather(creating, *waiting, return_exceptions=True)


@pytest.mark.parametrize("first_delete", ["child", "parent"])
async def test_round_releases_original_context_and_retires_with_its_sessions(work_runtime, monkeypatch, first_delete):
    manager, delegations, parent, starts = work_runtime
    monkeypatch.setattr("server.delegations.delegation_manager", delegations)
    original = await delegations.start_delegation(parent_session_id=parent.id, agent_name="Worker", request="first")
    await asyncio.wait_for(starts.get(), 3)
    await wait_finished(manager, original)
    await delegations.confirm_recording()
    child, work = original.delegation_id, original.work_id
    context = weakref.ref(original.owned_context)
    caller = original.owned_context.return_binding.reference
    latest = await delegations.follow_up_delegation(parent_session_id=parent.id, delegation_id=child, request="again")
    await asyncio.wait_for(starts.get(), 3)
    await wait_finished(manager, latest)
    await delegations.confirm_recording()
    gc.collect()
    assert context() is None
    assert delegations.is_descendant_work(work, None, caller)
    assert delegations.get_delegation(child, work_id=work).request == "first"
    original_ref, latest_ref = weakref.ref(original), weakref.ref(latest)
    del original, latest
    first, second = (child, parent.id) if first_delete == "child" else (parent.id, child)
    assert await manager.delete_session(first)
    if first_delete == "child":
        assert delegations.get_delegation(child, work_id=work).state == "completed"
    else:
        assert delegations.list_delegations(parent.id) == []
    assert await manager.delete_session(second)
    await delegations.confirm_recording()
    assert delegations.get_delegation(child) is None and delegations.get_delegation(child, work_id=work) is None
    gc.collect()
    assert original_ref() is None and latest_ref() is None


async def test_list_window_does_not_change_exact_access_across_follow_ups(work_runtime, monkeypatch):
    from server.mcp_identity import McpScope
    from tests.accounts import create_account

    manager, delegations, parent, starts = work_runtime
    client = manager.work_test_client
    early = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="held early",
    )
    await asyncio.wait_for(starts.get(), 5)
    rec = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="first",
    )
    url = f"/api/sessions/{parent.id}/delegations"
    child = f"{url}/{rec.delegation_id}"
    completed = []
    for index in range(27):
        await asyncio.wait_for(starts.get(), 5)
        await wait_finished(manager, rec)
        await delegations.confirm_recording()
        assert rec.state == "completed"
        completed.append(rec.work_id)
        if index == 12:
            await restore_other_parent(delegations, manager.db, monkeypatch, "other")
        rec = await delegations.follow_up_delegation(
            parent_session_id=parent.id, delegation_id=rec.delegation_id,
            request="held latest" if index == 26 else f"next {index}",
        )
    await asyncio.wait_for(starts.get(), 5)
    expected = [rec.work_id, *reversed(completed[-25:]), early.work_id]
    assert [r["work_id"] for r in (await client.get(url)).json()] == expected
    detail = f"{child}/rounds/{completed[0]}"
    original = (await client.get(detail)).json()
    assert original["request"] == "first" and original["state"] == "completed"
    for _ in range(2):
        assert (await client.post(child + "/cancel", json={"work_id": completed[0]})).json() == original
    assert [r["work_id"] for r in (await client.get(url)).json()] == expected
    for i in range(2):
        scope = McpScope(session_id="other", work_id=f"caller-{i}")
        assert [r.work_id for r in delegations.list_delegations("other", scope=scope)] == [
            f"work-{j}" for j in range(i, 50, 2)
        ]
    await manager.archive_session(parent.id, replace=False)
    assert (await client.get(detail)).json() == original
    assert [r["work_id"] for r in (await client.get(url)).json()] == expected
    _, token = await create_account(manager.db, username="another-owner")
    foreign = {"Authorization": f"Bearer {token}"}
    assert (await client.get(url, headers=foreign)).status_code == 404
    assert (await client.get(detail, headers=foreign)).status_code == 404
    assert (await client.post(child + "/cancel", json={"work_id": completed[0]}, headers=foreign)).status_code == 404


async def test_legacy_snapshot_is_validated_before_registration_and_replaced_by_exact_follow_up(runtime, monkeypatch):
    boot, starts = runtime
    current = await boot()
    first = await current.delegations.start_delegation(
        parent_session_id=current.parent_id, agent_name="Worker", request="legacy",
    )
    await asyncio.wait_for(starts.get(), 5)
    await wait_finished(current.manager, first)
    await current.delegations.confirm_recording()
    row, = await current.database.load_delegation_states()
    data = json.loads(row["delegation_state"])
    data.pop("candidate_request_id")
    data.update(awaiting_sub_relay=True, deferred_request_id="obsolete", terminal_disposition=None)
    raw = json.dumps(data, indent=2)
    assert await current.database.compare_and_set_delegation_state(
        first.delegation_id, row["delegation_state"], raw, target_agent_id=first.target_agent_id,
        parent_session_id=current.parent_id, user_id=row["user_id"],
    )
    load = current.database.load_delegation_states

    async def corrupt_last():
        valid, = await load()
        return [valid, dict(valid, id="broken", delegation_state="{}")]

    checking = DelegationManager()
    checking.bind(current.manager, current.database)
    with monkeypatch.context() as patch:
        patch.setattr(current.database, "load_delegation_states", corrupt_last)
        with pytest.raises(RuntimeError, match="Invalid persisted delegation state"):
            await checking.restore()
    assert checking.list_delegations(current.parent_id) == []
    checking.shutdown()
    await current.close()
    restored = await boot()
    old = restored.delegations.get_delegation(first.delegation_id)
    assert old.to_public_dict()["terminal_disposition"] == "not_replayed"
    assert not work_is_open(old.work_id) and starts.empty()
    assert (await restored.database.load_delegation_states())[0]["delegation_state"] == raw
    second = await restored.delegations.follow_up_delegation(
        parent_session_id=current.parent_id, delegation_id=first.delegation_id, request="next",
    )
    await asyncio.wait_for(starts.get(), 5)
    await wait_finished(restored.manager, second)
    await restored.delegations.confirm_recording()
    assert second.state == "completed"
    await restored.close()
    latest = await boot()
    assert latest.delegations.get_delegation(first.delegation_id, work_id=first.work_id) is None
    assert latest.delegations.get_delegation(first.delegation_id).work_id == second.work_id
    assert starts.empty() and latest.manager.dispatch_snapshot(current.parent_id)["items"] == []
