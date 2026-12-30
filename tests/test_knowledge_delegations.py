"""Delegation contracts through the real dispatcher and durable request API."""

import asyncio
import json
import re
import sys
import uuid

import pytest

from server.agent_manager import AgentManager
from server.harness import get_harness
from server.mcp_identity import scope_is_live, verify
from server.sessions.handoff import begin_ticket_batch, limit_ticket_batch
from server.wiki import registry
from tests.harness_profiles import process_profile, session_turn_argv
from tests.test_delegation_work import work_runtime as work_runtime


@pytest.fixture
async def controlled_runtime(work_runtime, monkeypatch, tmp_path):
    _, _, parent, starts = work_runtime
    vault = tmp_path / "vault"
    vault.mkdir()
    registry.configure(parent.user_id, vault, parent.agent_id)

    def argv(context):
        starts.put_nowait(context)
        code = "import json,time\nfrom pathlib import Path\n"
        code += f"print(json.dumps({{'type':'thread.started','thread_id':{uuid.uuid4().hex!r}}}),flush=True)\n"
        gates = re.findall(r"\bGATE:(\w+)\b", context.prompt)
        if gates:
            # Inherited authorization precedes the direct prompt.
            code += f"while not Path({str(tmp_path / gates[-1])!r}).exists(): time.sleep(.01)\n"
        code += "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'reply'}}),flush=True)\n"
        code += "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(harness.profile, build_turn_argv=session_turn_argv(harness.profile, argv)))
    yield work_runtime


async def new_parent(manager, parent):
    return await manager.create_session(parent.agent_id, "Codex caller", parent.working_dir, backend="codex")


async def live_scope(context):
    credential = next(entry.credential for entry in context.mcp_servers if entry.key == "bg")
    scope = verify(credential)
    assert scope is not None
    async with asyncio.timeout(5):
        while not scope_is_live(scope):
            await asyncio.sleep(.01)
    return scope


async def request_context(database, session_id):
    rows = await database.load_messages(session_id)
    requests = [row for row in rows if row["role"] == "user" and row.get("tool_input")]
    assert requests
    return requests[-1]["tool_input"]["request_context"]


async def test_split_target_refuses_initial_and_followup_without_blocking_drain(controlled_runtime, tmp_path):
    from server.delegations import DelegationError

    manager, delegations, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    await manager.start_message(parent.id, "/wiki GATE:root review")
    scope = await live_scope(await asyncio.wait_for(starts.get(), 5))
    request = '/wiki maintain Note "Library/A.md\ncontinued.md"'
    with pytest.raises(DelegationError, match="first line") as refused:
        await delegations.start_delegation(parent_session_id=parent.id, agent_name="Worker",
                                           request=request, scope=scope)
    assert refused.value.status_code == 422
    await delegations.confirm_recording()
    assert not delegations.drain_blockers() and starts.empty()

    (tmp_path / "first").touch()
    child = await delegations.start_delegation(parent_session_id=parent.id, agent_name="Worker",
                                               request="first round GATE:first", scope=scope)
    await asyncio.wait_for(starts.get(), 5)
    async with asyncio.timeout(5):
        while child.state != "completed":
            await asyncio.sleep(.01)
    with pytest.raises(DelegationError, match="first line") as refused:
        await delegations.follow_up_delegation(parent_session_id=parent.id, delegation_id=child.delegation_id,
                                               request=request, scope=scope)
    assert refused.value.status_code == 422
    await delegations.confirm_recording()
    assert delegations.get_delegation(child.delegation_id) is child
    assert not delegations.drain_blockers() and starts.empty()


@pytest.mark.parametrize("phase", ["lookup", "commit", "launch", "expired"])
async def test_background_rechecks_root_lease_before_record_and_spawn(controlled_runtime, tmp_path, monkeypatch, phase):
    from types import SimpleNamespace

    from server import bg_tasks
    from server.db import bg_tasks as bg_storage
    from server.mcp_identity import revoke_run
    from server.wiki import tasks as wiki_tasks

    manager, _, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    path = 'Library/A "B.md'
    file = tmp_path / "vault" / path
    file.parent.mkdir(exist_ok=True)
    file.write_text("# Note\n")
    registry.store(parent.user_id).refresh()
    await manager.start_message(parent.id, "/wiki GATE:root review")
    caller = await asyncio.wait_for(starts.get(), 5)
    scope = await live_scope(caller)
    assert scope.work_id is None and scope.run_lease_id
    credential = next(entry.credential for entry in caller.mcp_servers if entry.key == "bg")
    entered, resume = asyncio.Event(), asyncio.Event()
    target, name = {
        "lookup": (wiki_tasks, "confirm_selection"),
        "commit": (bg_storage, "require_application_writable"),
        "launch": (manager.db, "create_bg_task"),
        "expired": (manager, "await_session_deletion_preflight"),
    }[phase]
    original = getattr(target, name)

    async def delayed(*args, **kwargs):
        result = await original(*args, **kwargs)
        entered.set()
        await resume.wait()
        return result

    launches = []

    async def spawn(*args, **kwargs):
        launches.append(True)
        raise AssertionError("Revoked run reached process launch")

    monkeypatch.setattr(target, name, delayed)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    pending = asyncio.create_task(manager.work_test_client.post(
        f"/api/sessions/{parent.id}/bg-tasks", headers={"Authorization": f"Bearer {credential}"},
        json={"command": f"/wiki maintain {path}\nCheck title"},
    ))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        revoke_run(scope.run_lease_id)
        if phase == "expired":
            # Only advance the BG budget, leaving the loop's clock untouched.
            later = bg_tasks.time.monotonic() + 3600
            monkeypatch.setattr(bg_tasks, "time", SimpleNamespace(monotonic=lambda: later))
    finally:
        resume.set()
        response = await pending
    assert response.status_code == 400, response.text
    assert not launches
    rows = await manager.work_test_bg.list_tasks(parent.id)
    if phase in {"lookup", "commit"}:
        assert not rows
    else:
        assert [(row.status, row.stop_reason) for row in rows] == [("cancelled", "work_cancelled")]
    assert not manager.work_test_bg.drain_blockers()


async def test_child_execution_retains_the_trusted_source_contract(controlled_runtime):
    manager, delegations, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    original = "/wiki GATE:root question needing local and public evidence"
    await manager.start_message(parent.id, original)
    caller = await asyncio.wait_for(starts.get(), 5)
    scope = await live_scope(caller)
    child = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="GATE:child examine one part", scope=scope,
    )
    await asyncio.wait_for(starts.get(), 5)
    recorded = await request_context(manager.db, child.delegation_id)
    context = recorded["knowledge"]["value"]
    assert context["sources"] == ["wiki", "web"]
    assert context["trusted_request"] == original
    assert context["mode"] == "auto" and context["maintenance"]["may_submit"] is True


@pytest.mark.parametrize("ticket_batch", [False, True])
async def test_terminal_return_uses_its_direct_contract_until_a_registered_batch_is_superseded(
    controlled_runtime, tmp_path, ticket_batch,
):
    manager, delegations, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    original = "/wiki maintain Library/x.md Library/y.md\nGATE:root"
    first = await manager.start_message(parent.id, original)
    caller = await live_scope(await asyncio.wait_for(starts.get(), 5))
    if ticket_batch:
        await begin_ticket_batch(manager, caller)
    child = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker",
        request="/wiki maintain Library/x.md\nGATE:child", scope=caller,
    )
    await asyncio.wait_for(starts.get(), 5)
    child_context = (await request_context(manager.db, child.delegation_id))["knowledge"]["value"]
    assert child_context["maintenance"]["required_selections"] == [original, "/wiki maintain Library/x.md\nGATE:child"]
    saved = json.loads(await manager.db.load_delegation_state(
        child.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
    ))
    assert saved["knowledge_context"]
    assert "knowledge_context" not in child.to_public_dict() and "owned_context" not in child.to_public_dict()
    (tmp_path / "root").touch()
    assert (await first.wait()).outcome.status == "success"
    assert not scope_is_live(caller)
    newer = await manager.start_message(parent.id, "/wiki GATE:newer unrelated read question")
    await asyncio.wait_for(starts.get(), 5)
    (tmp_path / "child").touch()
    if ticket_batch:
        (tmp_path / "newer").touch()
        assert (await newer.wait()).outcome.status == "success"
        async def delivery():
            state = await manager.db.load_delegation_state(
                child.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
            )
            return json.loads(state)["terminal_disposition"]

        async with asyncio.timeout(5):
            while await delivery() != "closed":
                await asyncio.sleep(.01)
        await delegations.confirm_recording()
        assert child.state == "completed"
        assert any(row["content"] == "reply" for row in await manager.db.load_messages(child.delegation_id))
        assert not manager.dispatch_snapshot(parent.id)["items"] and starts.empty()
        ordinary = await request_context(manager.db, parent.id)
        assert ordinary["request_id"] == newer.request_id and ordinary["source"] == "human"
        return
    async with asyncio.timeout(5):
        while not manager.dispatch_snapshot(parent.id)["items"]:
            await asyncio.sleep(.01)
    (tmp_path / "newer").touch()
    assert (await newer.wait()).outcome.status == "success"
    await asyncio.wait_for(starts.get(), 5)
    returned = await request_context(manager.db, parent.id)
    context = returned["knowledge"]["value"]
    assert returned["source"] == "delegation" and returned["work_id"] is None
    assert context["trusted_request"] == original
    assert context["maintenance"]["required_selections"] == [original]
    assert context["mode"] == "maintain"
    assert returned["request_id"] != context["origin"]["request_id"]


@pytest.mark.parametrize("control", ["ordinary", "finishing", "stopped", "superseded"])
async def test_archived_batch_return_never_wakes_a_closed_parent(controlled_runtime, tmp_path, control):
    manager, delegations, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    original = await manager.start_message(parent.id, "Implement an authorized batch GATE:root")
    caller = await live_scope(await asyncio.wait_for(starts.get(), 5))
    if control != "ordinary":
        await begin_ticket_batch(manager, caller)
    child = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="Review the ticket GATE:review", scope=caller,
    )
    await asyncio.wait_for(starts.get(), 5)
    (tmp_path / "root").touch()
    assert (await original.wait()).outcome.status == "success"
    if control == "finishing":
        text = "Pasemos la revisión de este ticket y después damos por terminado el lote.\nGATE:finish"
        finish = await manager.start_message(parent.id, text)
        scope = await live_scope(await asyncio.wait_for(starts.get(), 5))
        assert (await limit_ticket_batch(manager, scope, text))["state"] == "finishing"
        (tmp_path / "finish").touch()
        assert (await finish.wait()).outcome.status == "success"
    if control == "stopped":
        await manager.interrupt(parent.id)
    if control == "superseded":
        replacement = await manager.start_message(parent.id, "Pause the batch and discuss its scope")
        assert (await replacement.wait()).outcome.status == "success"
        await asyncio.wait_for(starts.get(), 5)
    await manager.archive_session(parent.id, replace=False)
    assert manager.get_session(parent.id) is None

    reopened = []

    async def observe(event):
        if event["type"] == "session_unarchived" and event["session_id"] == parent.id:
            reopened.append(event["session_id"])

    manager.on_broadcast("archived-ticket-return", observe)
    try:
        (tmp_path / "review").touch()
        async with asyncio.timeout(5):
            while child.to_public_dict()["terminal_disposition"] is None:
                await asyncio.sleep(.01)
        await delegations.confirm_recording()
        assert child.state == "completed"
        assert any(row["content"] == "reply" for row in await manager.db.load_messages(child.delegation_id))
        binding = await manager.db.get_session_binding(parent.id)
        if control in {"ordinary", "finishing"}:
            assert not binding["archived"] and reopened == [parent.id]
            prompt = (await asyncio.wait_for(starts.get(), 5)).prompt
            assert "[agent-reply:Worker" in prompt
            if control == "finishing":
                assert "acceptance of the current ticket" in prompt
            await manager.await_session_execution(parent.id, timeout=5)
        else:
            assert binding["archived"] and manager.get_session(parent.id) is None and not reopened
            assert starts.empty()
    finally:
        manager.remove_broadcast("archived-ticket-return")


async def test_question_return_keeps_the_parents_full_scope(controlled_runtime, tmp_path):
    manager, delegations, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    original = "/wiki maintain Library/x.md Library/y.md\nGATE:root"
    first = await manager.start_message(parent.id, original)
    caller = await live_scope(await asyncio.wait_for(starts.get(), 5))
    child = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="/wiki maintain Library/x.md\nGATE:child",
        scope=caller,
    )
    child_scope = await live_scope(await asyncio.wait_for(starts.get(), 5))
    question = await manager.create_pending_question(
        child.delegation_id, [{"question": "Which condition applies?", "options": [{"label": "X"}, {"label": "Y"}]}],
        scope=child_scope,
    )
    assert question is not None
    (tmp_path / "root").touch()
    assert (await first.wait()).outcome.status == "success"
    await asyncio.wait_for(starts.get(), 5)
    returned = await request_context(manager.db, parent.id)
    assert returned["source"] == "delegation"
    assert returned["knowledge"]["value"]["maintenance"]["required_selections"] == [original]
    assert manager.has_pending_question(child.delegation_id, question)


async def test_nested_return_restores_the_immediate_parent_without_losing_its_narrowing(controlled_runtime, tmp_path):
    manager, delegations, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    await AgentManager(manager.db).create_agent(name="Grandchild", backend="codex", user_id=parent.user_id)
    original = "/wiki maintain Library/x.md Library/y.md\nGATE:root"
    await manager.start_message(parent.id, original)
    root_scope = await live_scope(await asyncio.wait_for(starts.get(), 5))
    narrow = "/wiki maintain Library/x.md\nGATE:middle"
    middle = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request=narrow, scope=root_scope,
    )
    middle_scope = await live_scope(await asyncio.wait_for(starts.get(), 5))
    leaf = await delegations.start_delegation(
        parent_session_id=middle.delegation_id, agent_name="Grandchild",
        request="/wiki maintain Library/y.md\nGATE:leaf", scope=middle_scope,
    )
    await asyncio.wait_for(starts.get(), 5)
    leaf_context = (await request_context(manager.db, leaf.delegation_id))["knowledge"]["value"]
    assert leaf_context["maintenance"]["required_selections"] == [original, narrow, "/wiki maintain Library/y.md\nGATE:leaf"]
    (tmp_path / "leaf").touch()
    async with asyncio.timeout(5):
        while not manager.dispatch_snapshot(middle.delegation_id)["items"]:
            await asyncio.sleep(.01)
    (tmp_path / "middle").touch()
    middle_return = await live_scope(await asyncio.wait_for(starts.get(), 5))
    assert middle_return.session_id == middle.delegation_id
    assert middle_return.work_id == middle.work_id
    returned = await request_context(manager.db, middle.delegation_id)
    assert returned["knowledge"]["value"]["maintenance"]["required_selections"] == [original, narrow]
    assert returned["request_id"] != middle.owned_context.return_binding.reference.request_id


async def test_follow_up_uses_a_new_caller_contract_and_keeps_the_previous_round_immutable(controlled_runtime):
    manager, delegations, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    await manager.interrupt(parent.id)
    first = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="/wiki first independent brief",
    )
    await asyncio.wait_for(starts.get(), 5)
    async with asyncio.timeout(5):
        while first.state == "running" or manager.has_pending_or_active_work(first.delegation_id, first.work_id):
            await asyncio.sleep(.01)
    original_owned = first.owned_context
    await manager.start_message(parent.id, "/wiki maintain Library/y.md\nGATE:caller")
    caller = await live_scope(await asyncio.wait_for(starts.get(), 5))
    second = await delegations.follow_up_delegation(
        parent_session_id=parent.id, delegation_id=first.delegation_id,
        request="/wiki maintain Library/y.md\nGATE:followup", scope=caller,
    )
    await asyncio.wait_for(starts.get(), 5)
    recorded = (await request_context(manager.db, second.delegation_id))["knowledge"]["value"]
    # A settled round can release its execution context, but its caller
    # must never be replaced by the follow-up's authority.
    assert delegations.is_descendant_work(first.work_id, None, original_owned.return_binding.reference)
    assert not delegations.is_descendant_work(first.work_id, None, second.owned_context.return_binding.reference)
    assert first.request == "/wiki first independent brief"
    assert first.work_id != second.work_id and first is not second
    assert original_owned.execution.mode == "auto"
    assert recorded["mode"] == "maintain"
    assert recorded["trusted_request"] == "/wiki maintain Library/y.md\nGATE:caller"
    assert second.owned_context.return_binding.reference.request_id != original_owned.return_binding.reference.request_id


async def test_legacy_round_without_a_contract_retains_its_result_without_an_automatic_request(
    controlled_runtime, tmp_path, monkeypatch,
):
    manager, delegations, parent, starts = controlled_runtime
    parent = await new_parent(manager, parent)
    await manager.interrupt(parent.id)
    child = await delegations.start_delegation(
        parent_session_id=parent.id, agent_name="Worker", request="GATE:legacy",
    )
    await asyncio.wait_for(starts.get(), 5)
    # Seed an old snapshot. Same-round progress must retain the stored
    # identity even when a live projection disagrees with it.
    previous = child._persisted_state
    assert previous is not None
    legacy = json.loads(previous)
    legacy["knowledge_context"] = None
    saved_legacy = json.dumps(legacy, sort_keys=True, separators=(",", ":"))
    async with manager.db.transaction(write=True) as tx:
        replaced = await tx.execute(
            "UPDATE sessions SET delegation_state=? WHERE id=? AND delegation_state=?",
            (saved_legacy, child.delegation_id, previous),
        )
        assert replaced.rowcount == 1
    monkeypatch.setattr(child, "_persisted_state", saved_legacy)
    monkeypatch.setattr(child, "owned_context", None)
    (tmp_path / "legacy").touch()
    async with asyncio.timeout(5):
        while child.state == "running" or manager.has_pending_or_active_work(child.delegation_id, child.work_id):
            await asyncio.sleep(.01)
    assert child.state == "completed"
    await delegations.confirm_recording()
    assert manager.dispatch_snapshot(parent.id)["items"] == []
    assert starts.empty()
    history = await manager.db.load_messages(child.delegation_id)
    assert any(row["content"] == "reply" for row in history)
    saved = json.loads(await manager.db.load_delegation_state(
        child.delegation_id, parent_session_id=parent.id, user_id=parent.user_id,
    ))
    assert saved["terminal_disposition"] == "unbound"
    assert saved["knowledge_context"] is None
    notices = [row for row in await manager.db.load_messages(parent.id) if row["role"] == "system"]
    assert len(notices) == 1 and child.delegation_id in notices[0]["content"]
    assert not any(row["role"] == "user" for row in await manager.db.load_messages(parent.id))
