"""Native source identity survives the public transcript and WS boundaries."""

import asyncio
import json
from pathlib import Path

import pytest

from server.browser_messages import event_view
from server.routers.sessions import get_session
from server.sessions.client_submissions import submit_client_message
from tests import native_app_server as native_tests
from tests.native_app_server import (
    ROOT,
    child_end,
    child_start,
    inject,
    item,
    start_output,
    terminal,
    until,
)
from tests.session_runtime import wait_dispatch_idle

native_runtime = native_tests.native_runtime


def collaboration(identifier, tool, status, *children, parent=ROOT, turn="turn-1", states=None, sender=None):
    return {"method": "item/started" if status == "inProgress" else "item/completed",
        "params": {"threadId": parent, "turnId": turn, "item": {
            "id": identifier, "type": "collabAgentToolCall", "tool": tool, "status": status,
            "senderThreadId": sender or parent, "receiverThreadIds": list(children), "agentsStates": states or {}}}}


def started_activity(child="child", parent=ROOT, turn="turn-1"):
    return {"method": "item/completed", "params": {"threadId": parent, "turnId": turn, "item": {
        "id": "activity", "type": "subAgentActivity", "kind": "started", "agentThreadId": child,
        "agentPath": "/root/helper"}}}


async def test_early_role_announcements_do_not_consume_the_unbound_output_budget(native_runtime, tmp_path, monkeypatch):
    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 5)
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "control_delayed_ack"
    receipt = await submit_client_message(manager, session.id, "Early hints", [], "early-hints", wiki_mode=None)
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    request, = [frame for frame in native_tests.wire_frames(tmp_path) if frame.get("method") == "turn/start"]
    label = {"method": "thread/started", "params": {"thread": {
        "id": "child", "parentThreadId": ROOT, "agentRole": "reviewer", "preview": "Private thread preview"}}}
    extension = {"method": "item/extension", "params": {"threadId": "unknown", "turnId": "old"}}
    inject(tmp_path, *([label, extension] * 257), started_activity(), child_start(),
           {"id": request["id"], "result": {"turn": {"id": "turn-1"}}}, child_end(),
           item(ROOT, "turn-1", "final", "Root survives"), terminal())
    await wait_dispatch_idle(manager, session.id)
    assert (await database.read_session_result(session.id, receipt["request_id"])).reply_text() == "Root survives"
    rows = await database.load_messages(session.id)
    assert {row["tool_input"]["name"] for row in rows if row["type"] == "native_subagent"} == {"reviewer"}
    assert "Private thread preview" not in str(rows)


async def test_unreadable_media_cannot_steal_an_item_during_ack_replay(native_runtime, tmp_path, monkeypatch):
    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 5)
    manager, database, session, mode, _, events = native_runtime
    mode[0] = "control_delayed_ack"
    receipt = await submit_client_message(manager, session.id, "Early wait", [], "early-wait", wiki_mode=None)
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    request, = [frame for frame in native_tests.wire_frames(tmp_path) if frame.get("method") == "turn/start"]
    invalid = {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1",
               "item": {"id": "wait", "type": "imageGeneration", "status": "completed", "result": "!"}}}
    inject(tmp_path, collaboration("wait", "wait", "inProgress"), invalid,
           collaboration("wait", "wait", "completed"), {"id": request["id"], "result": {"turn": {"id": "turn-1"}}},
           item(ROOT, "turn-1", "final", "Root survives"), terminal())
    await wait_dispatch_idle(manager, session.id)
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.outcome.status == "success" and saved.outcome.recording_integrity == "complete"
    assert [e["tool_use_id"] for e in events if e["type"] == "tool_result"] == ["wait"]


async def test_child_labels_require_matching_creation_and_ignore_late_activity(native_runtime, tmp_path):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)

    def labels(thread, parent, role):
        return {"method": "thread/started", "params": {"thread": {
            "id": thread, "parentThreadId": parent, "agentRole": role, "name": "Thread title"}}}

    late = started_activity()
    late["params"]["item"].update(id="late", kind="completed", agentPath="/root/older")
    inject(tmp_path, labels("child", ROOT, "reviewer"), labels("other", "foreign", "wrong"),
           labels("unseen", ROOT, "unopened"), started_activity(), child_start(), child_end(),
           child_start(turn="next"), late, child_end(turn="next"),
           collaboration("second", "spawnAgent", "completed", "other"), child_start("other"), child_end("other"),
           item(ROOT, "turn-1", "root", "Root reply"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = [row["tool_input"] for row in await database.load_messages(session.id) if row["type"] == "native_subagent"]
    assert {row["task_id"] for row in rows} == {"child", "other"}
    assert {row["name"] for row in rows if row["task_id"] == "child"} == {"reviewer"}
    assert all(not row["name"] for row in rows if row["task_id"] == "other")
    assert {event["name"] for event in events if event["type"] == "subagent" and event["task_id"] == "child"} == {"reviewer"}
    assert {row["native_turn_id"]: row["agent_path"] for row in rows if row["task_id"] == "child"} == {
        None: "/root/helper", "child-turn": "/root/helper", "next": "/root/helper",
    }
    assert not any(row["description"] or row["steps"] for row in rows)


async def test_child_steps_follow_bound_items_not_labels_or_current_thread(native_runtime, tmp_path):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    role = {"method": "thread/started", "params": {"thread": {
        "id": "child", "parentThreadId": ROOT, "agentRole": "reviewer"}}}
    creation = collaboration("spawn", "spawnAgent", "completed", "child")
    creation["params"]["item"]["prompt"] = "Audit docs"
    activity = started_activity()
    activity["params"]["item"]["prompt"] = "Unverified task"

    def commentary(identifier, turn="child-turn", text="Reading docs"):
        frame = item("child", turn, identifier, text)
        frame["params"]["item"]["phase"] = "commentary"
        return frame

    def delta(identifier):
        return {"method": "item/agentMessage/delta", "params": {
            "threadId": "child", "turnId": "child-turn", "itemId": identifier, "delta": "Reading"}}

    inject(tmp_path, creation, activity, commentary("unknown", "unbound"), child_start(),
           delta("answer"), item("child", "child-turn", "answer", "Final answer"))
    await until(lambda: any(event.get("content") == "Final answer" for event in events))
    path_only, = (await get_session(manager, session.id, view="browser")).subagents
    assert (path_only.agent_path, path_only.name, path_only.description, path_only.steps) == ("/root/helper", "", "", [])
    inject(tmp_path, role)
    await until(lambda: any(event.get("name") == "reviewer" for event in events))
    first, = (await get_session(manager, session.id, view="browser")).subagents
    assert (first.name, first.agent_path, first.prompt, first.steps) == ("reviewer", "/root/helper", "Audit docs", [])

    opened = {**commentary("progress", text=""), "method": "item/started"}
    inject(tmp_path, opened, delta("progress"), delta("progress"), child_start(turn="next"))
    await until(lambda: any(event.get("native_turn_id") == "next" for event in events))
    cards = {run.native_turn_id: run for run in (await get_session(manager, session.id, view="browser")).subagents}
    assert cards["child-turn"].steps == ["Commentary"]
    assert not cards["next"].steps and not cards["next"].prompt
    assert (cards["next"].name, cards["next"].agent_path) == ("reviewer", "/root/helper")

    command = {"id": "cmd", "type": "commandExecution", "command": "true", "cwd": "/tmp", "commandActions": []}
    commands = [{"method": f"item/{phase}", "params": {"threadId": "child", "turnId": "next",
        "item": {**command, "status": state}}} for phase, state in [("started", "inProgress"), ("completed", "completed")]]
    inject(tmp_path, commentary("progress"), commentary("progress"), commentary("later"),
           commentary("progress", "next"), *commands, child_end(), child_end(turn="next"),
           item(ROOT, "turn-1", "progress", "Root reply"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = [row["tool_input"] for row in await database.load_messages(session.id) if row["type"] == "native_subagent"]
    assert all("prompt" not in row and "Audit docs" not in str(row) and "Reading docs" not in str(row) for row in rows)
    live = [event_view(event) for event in events if event.get("type") == "subagent"]
    assert all(event["prompt"] != "Unverified task" for event in live)
    assert [event.get("agent_path") for event in live] == [row.get("agent_path") for row in rows]
    assert [event.get("steps", []) for event in live] == [row["steps"] for row in rows]
    assert {row["native_turn_id"]: row["steps"] for row in rows if row["native_turn_id"]} == {
        "child-turn": ["Commentary", "Commentary"], "next": ["Commentary", "Command"],
    }


@pytest.mark.parametrize("extension", ["deep", "phase"])
async def test_child_thinking_preview_cannot_interrupt_the_root_answer(native_runtime, tmp_path, extension, caplog):
    manager, database, session, mode, starts, events = native_runtime
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Keep the original answer", source="human")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    reasoning = {"id": "reason", "type": "reasoning", "content": ["Saved child thought"]}
    if extension == "deep":
        extra = "leaf"
        for _ in range(350):
            extra = [extra]
        reasoning["extension"] = extra
    else:
        reasoning["phase"] = "\ud800"
    inject(tmp_path, child_start(), {"method": "item/completed", "params": {
        "threadId": "child", "turnId": "child-turn", "item": reasoning}}, child_end(),
        item(ROOT, "turn-1", "final", "Root survives"), terminal())
    completion = await asyncio.wait_for(receipt.wait(), 5)
    await wait_dispatch_idle(manager, session.id)
    assert len(starts) == 1
    assert completion.recording_state == "committed" and completion.notification_state == "delivered"
    thought, = [row for row in await database.load_messages(session.id) if row["type"] == "thinking"]
    assert thought["content"] == "Saved child thought"
    assert not any(event.get("seq") == thought["seq"] for event in events)
    assert f"Skipped child thinking position session={session.id} seq={thought['seq']}" in caplog.text
    assert "Saved child thought" not in caplog.text
    result = await database.read_session_result(session.id, receipt.request_id)
    assert result.outcome.status == "success" and result.outcome.recording_integrity == "complete"
    assert result.fragments == ("Root survives",)
    answer, = [event_view(event) for event in events if event["type"] == "assistant_text"]
    end, = [event_view(event) for event in events if event["type"] == "result" and event.get("terminal")]
    assert answer["content"] == "Root survives" and end["request_id"] == receipt.request_id
    assert thought["seq"] < answer["seq"] < end["seq"]


async def test_root_and_child_same_item_survive_storage_and_ws(native_runtime, tmp_path):
    manager, database, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    inject(tmp_path, child_start(), item("child", "child-turn", "same", "Child answer"), child_end(),
        item(ROOT, "turn-1", "same", "Root answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = [row for row in await database.load_messages(session.id) if row["type"] == "text" and row["role"] == "assistant"]
    assert [row["content"] for row in rows] == ["Child answer", "Root answer"]
    child, root = rows
    assert child["runtime_metadata"]["request_id"] == receipt["request_id"]
    assert child["runtime_metadata"]["attempt_id"] == root["runtime_metadata"]["attempt_id"]
    assert child["runtime_metadata"].get("tool_call_id") is None
    assert child["runtime_metadata"]["native"]["thread_id"] == "child"
    source = root["runtime_metadata"]["record"]["source"]
    assert (source["thread_id"], source["turn_id"], source["item_id"]) == (ROOT, "turn-1", "same")
    assert child["seq"] < root["seq"]
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.fragments == ("Root answer",)
    wire = [event for event in events if event.get("type") == "assistant_text"]
    assert [event["runtime_metadata"] for event in wire] == [row["runtime_metadata"] for row in rows]
    assert session.claude_session_id == ROOT


async def test_wait_captured_before_child_binding_finishes_the_original_saved_card(native_runtime, tmp_path):
    manager, database, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    spawn = {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
        "id": "spawn-pending", "type": "subAgentActivity", "kind": "started", "agentThreadId": "child",
        "agentPath": "/root/helper"}}}
    wait = {"method": "item/started", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
        "id": "pending-wait", "type": "collabAgentToolCall", "tool": "wait", "status": "inProgress",
        "receiverThreadIds": ["child"], "senderThreadId": ROOT, "agentsStates": {}}}}
    wait_end = {"method": "item/completed", "params": {**wait["params"], "item": {
        **wait["params"]["item"], "status": "completed", "agentsStates": {"child": {"status": "completed"}}}}}
    inject(tmp_path, spawn, wait)
    await until(lambda: any(event.get("type") == "tool_use" and
        (event.get("runtime_metadata") or {}).get("native", {}).get("item_id") == "pending-wait" for event in events))
    pending_card = next(iter(session._subagents.values())).card_id
    # No direct child terminal: the original wait is the completion evidence.
    inject(tmp_path, child_start(), item("child", "child-turn", "child-answer", "Helper answer"), wait_end,
           item(ROOT, "turn-1", "root-answer", "Root answer after helper wait"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    statuses = [row for row in rows if row["type"] == "native_subagent"]
    assert {row["tool_input"]["card_id"] for row in statuses} == {pending_card}
    final = statuses[-1]
    assert (final["tool_input"]["status"], final["tool_input"]["native_turn_id"]) == ("completed", "child-turn")
    assert final["runtime_metadata"]["native"]["thread_id"] == "child"
    assert final["runtime_metadata"]["native"]["turn_id"] == "child-turn"
    assert final["runtime_metadata"]["request_id"] == receipt["request_id"]
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.outcome.status == "success" and saved.fragments == ("Root answer after helper wait",)
    assert len([row for row in rows if row["content"] == "Helper answer"]) == 1


@pytest.mark.parametrize("with_opening", [True, False], ids=["with-opening", "completion-first"])
@pytest.mark.parametrize("status", ["failed", "interrupted"])
async def test_unsuccessful_app_server_spawn_keeps_parent_call_proof_without_claiming_child_completion(
    native_runtime, tmp_path, with_opening, status,
):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    spawn = {"id": "unsuccessful-spawn", "type": "collabAgentToolCall", "tool": "spawnAgent",
             "senderThreadId": ROOT, "receiverThreadIds": ["unconfirmed"], "agentsStates": {}}
    if with_opening:
        inject(tmp_path, {"method": "item/started", "params": {"threadId": ROOT, "turnId": "turn-1",
            "item": {**spawn, "status": "inProgress"}}})
    inject(tmp_path, {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1",
        "item": {**spawn, "status": status}}}, terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    result, = [row for row in rows if row["type"] == "tool_result"]
    card, = [row for row in rows if row["type"] == "native_subagent"]
    call = result["runtime_metadata"]["tool_call_id"]
    assert call and result["is_error"]
    assert card["runtime_metadata"]["tool_call_id"] == card["tool_input"]["tool_call_id"] == call
    assert card["tool_input"]["status"] == "unknown" and card["tool_input"]["native_turn_id"] is None
    if with_opening:
        opening, = [row for row in rows if row["type"] == "tool_use"]
        assert opening["runtime_metadata"]["tool_call_id"] == call
    live, = [event for event in events if event["type"] == "subagent"]
    cached, = session._subagents.values()
    assert live["runtime_metadata"] == card["runtime_metadata"] == cached.runtime_metadata
    assert live["tool_call_id"] == cached.tool_call_id == call


async def test_interrupted_app_server_spawn_keeps_the_independent_child_terminal(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    spawn = {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
        "id": "interrupted-spawn", "type": "collabAgentToolCall", "tool": "spawnAgent", "status": "interrupted",
        "senderThreadId": ROOT, "receiverThreadIds": ["child"], "agentsStates": {}}}}
    inject(tmp_path, spawn, child_start(), child_end(), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    result, = [row for row in rows if row["type"] == "tool_result"]
    assert result["is_error"]
    call = result["runtime_metadata"]["tool_call_id"]
    cards = [row["tool_input"] for row in rows if row["type"] == "native_subagent"]
    assert call and {card["tool_call_id"] for card in cards} == {call}
    assert len({card["card_id"] for card in cards}) == 1
    assert [(card["status"], card["native_turn_id"]) for card in cards] == [
        ("unknown", None), ("running", "child-turn"), ("completed", "child-turn"),
    ]


async def test_root_terminal_retains_late_child_items_and_distinct_helper_outcomes(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    receipt = await start_output(native_runtime)
    inject(tmp_path, child_start("finished", "round-1"), item("finished", "round-1", "answer", "Complete"),
        child_end("finished", "round-1"), child_start("remaining", "round-2"), terminal(),
        item("remaining", "round-2", "late", "Saved partial"))
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    assert any(row["content"] == "Saved partial" for row in rows)
    cards = [row["tool_input"] for row in rows if row["type"] == "native_subagent"]
    assert next(card for card in reversed(cards) if card["task_id"] == "finished")["status"] == "completed"
    remaining = next(card for card in reversed(cards) if card["task_id"] == "remaining")
    assert (remaining["status"], remaining["stop_reason"]) == ("interrupted", "parent_done")
    assert (await database.read_session_result(session.id, receipt["request_id"])).outcome.status == "success"


async def test_multiple_receivers_rounds_stale_wait_and_duplicate_notifications(native_runtime, tmp_path, request):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    spawn = {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
        "id": "spawn", "type": "collabAgentToolCall", "tool": "spawnAgent", "status": "completed",
        "receiverThreadIds": ["one", "two"], "senderThreadId": ROOT, "agentsStates": {}, "prompt": "Two helpers"}}}
    wait = {"method": "item/started", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
        "id": "old-wait", "type": "collabAgentToolCall", "tool": "wait", "status": "inProgress",
        "receiverThreadIds": ["one"], "senderThreadId": ROOT, "agentsStates": {}}}}
    old_wait_end = {"method": "item/completed", "params": {**wait["params"], "item": {
        **wait["params"]["item"], "status": "completed", "agentsStates": {"one": {"status": "completed"}}}}}
    inject(tmp_path, spawn, spawn, child_start("one", "first"), child_start("two", "only"), wait,
        item("one", "first", "answer", "First answer"), child_end("one", "first"),
        child_start("one", "second"), old_wait_end, terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    cards = [row["tool_input"] for row in rows if row["type"] == "native_subagent"]
    latest = {card["card_id"]: card for card in cards}
    assert len(latest) == 3
    rounds = {card["native_turn_id"]: card for card in latest.values()}
    assert rounds["first"]["status"] == "completed"
    assert rounds["second"]["status"] == "interrupted"
    assert rounds["only"]["status"] == "interrupted"
    spawned, = [row for row in rows if row["type"] == "tool_result" and row["tool_name"] == "spawnAgent"]
    call = spawned["runtime_metadata"]["tool_call_id"]
    assert call and rounds["first"]["tool_call_id"] == rounds["only"]["tool_call_id"] == call
    assert rounds["second"]["tool_call_id"] is None
    # Replay the actual live and HTTP representations of the same native
    # settlement in ChatView. Its work association survives both views.
    wire = event_view(next(event for event in events if event.get("seq") == spawned["seq"]))
    snapshot = await get_session(manager, session.id, view="browser")
    saved = next(row for row in snapshot.messages if row.seq == spawned["seq"])
    assert "tool" not in wire and saved.tool_name == "spawnAgent"
    assert wire["runtime_metadata"]["tool_call_id"] == saved.runtime_metadata.tool_call_id == call
    fixture = Path(__file__).parents[1] / "web/src/lib/browserProjectionReplay.json"
    samples = json.loads(fixture.read_text())
    # The UI supplies its own session, sequence and scope for this row.
    sample = {
        "event": {key: wire[key] for key in ("type", "tool_use_id", "output", "is_error", "tool_input")},
        "message": saved.model_dump(mode="json", include={"type", "role", "tool_name", "tool_use_id", "content",
                                                          "tool_input", "is_error"}),
    }
    if request.config.getoption("--update-ws-fixtures"):
        samples["app_server_spawn_result"] = sample
        fixture.write_text(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    assert samples["app_server_spawn_result"] == sample


async def test_card_eviction_preserves_all_native_items_and_retirement_observations(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    for index in range(65):
        inject(tmp_path, child_start(f"child-{index}", f"round-{index}"),
            item(f"child-{index}", f"round-{index}", "same", f"Partial {index}"))
        await until(lambda index=index: any(run.task_id == f"child-{index}" for run in session._subagents.values()))
    inject(tmp_path, terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    partials = [row for row in rows if row["type"] == "text" and row["role"] == "assistant"]
    assert len(partials) == 65
    states = {row["tool_input"]["card_id"]: row["tool_input"] for row in rows if row["type"] == "native_subagent"}
    assert len(states) == 65
    assert all(card["status"] == "interrupted" and card["stop_reason"] == "parent_done" for card in states.values())
    assert len(session._subagents) == 64


async def test_same_raw_tool_id_keeps_separate_root_child_provenance(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    def tool(thread, turn, phase):
        return {"method": "item/" + phase, "params": {"threadId": thread, "turnId": turn, "item": {
            "id": "same", "type": "commandExecution", "command": "true", "cwd": "/tmp", "commandActions": [], "status": "completed", "aggregatedOutput": thread, "exitCode": 0}}}
    inject(tmp_path, child_start(), tool(ROOT, "turn-1", "started"), tool("child", "child-turn", "started"),
        tool(ROOT, "turn-1", "completed"), tool("child", "child-turn", "completed"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = [row for row in await database.load_messages(session.id) if row["type"] in {"tool_use", "tool_result"}]
    assert len(rows) == 4
    assert rows[0]["runtime_metadata"]["tool_call_id"] == rows[2]["runtime_metadata"]["tool_call_id"]
    assert rows[1]["runtime_metadata"]["tool_call_id"] == rows[3]["runtime_metadata"]["tool_call_id"]
    assert rows[0]["runtime_metadata"]["tool_call_id"] != rows[1]["runtime_metadata"]["tool_call_id"]


@pytest.mark.parametrize("order", ["spawn-first", "activity-first", "wait-first"])
@pytest.mark.parametrize("status", ["failed", "interrupted"])
async def test_wait_evidence_requires_the_original_child_turn(native_runtime, tmp_path, order, status):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    children = ("child", "unbound", "direct", "end-only", "no-wait")
    spawn = collaboration("spawn", "spawnAgent", status, *children)
    wait = collaboration("wait", "wait", "inProgress", *children[:-1])
    result = collaboration("wait", "wait", "completed", *children,
        states={child: {"status": "completed"} for child in children})
    before = {"spawn-first": [spawn, wait, result],
              "activity-first": [started_activity("unbound"), wait, result, spawn],
              "wait-first": [wait, result, spawn]}[order]
    direct = child_end("direct", "third")
    direct["params"]["turn"]["status"] = "failed"
    inject(tmp_path, *before, child_start(), item("child", "child-turn", "body", "Child answer"),
           child_start("direct", "third"), direct, child_end("end-only", "end"), child_start("no-wait", "fourth"),
           child_start(turn="followup"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    creation, = [row for row in rows if row["type"] == "tool_result" and row["tool_name"] == "spawnAgent"]
    assert creation["is_error"]
    call = creation["runtime_metadata"]["tool_call_id"]
    cards = [row for row in rows if row["type"] == "native_subagent"]
    assert not any(row["tool_input"]["status"] == "completed" and not row["tool_input"]["native_turn_id"]
                   for row in cards)
    latest = {row["tool_input"]["card_id"]: row["tool_input"] for row in cards}
    assert len(latest) == 6
    assert {card["native_turn_id"]: card["status"] for card in latest.values()} == {
        None: "unknown", "child-turn": "completed", "third": "failed",
        "end": "completed", "fourth": "interrupted", "followup": "interrupted"}
    assert call and all(card["tool_call_id"] == call for card in latest.values() if card["native_turn_id"] != "followup")
    assert [event["status"] for event in events if event["type"] == "subagent"
            and event["native_turn_id"] == "third"] == ["completed", "failed"]
    anchor = next(row["seq"] for row in cards if row["tool_input"]["task_id"] == "child")
    detail = await database.read_native_details(session.id, session.user_id, anchor)
    assert (detail.child.status, detail.child.tool_call_id) == ("completed", call)
    assert [message.content for message in detail.messages] == ["Child answer"]
    saved = await get_session(manager, session.id, view="browser")
    assert {row.tool_input["card_id"]: row.tool_input["status"] for row in saved.messages
            if row.type == "native_subagent"} == {key: card["status"] for key, card in latest.items()}


async def test_user_stop_preserves_earlier_wait_interruption_with_an_unanswered_wait(native_runtime, tmp_path):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    inject(tmp_path, child_start(), collaboration("first", "wait", "inProgress", "child"),
           collaboration("second", "wait", "inProgress", "child"),
           collaboration("first", "wait", "completed", "child", states={"child": {"status": "interrupted"}}))
    await until(lambda: any(event.get("type") == "tool_result" and
        (event.get("runtime_metadata") or {}).get("native", {}).get("item_id") == "first" for event in events))
    await manager.interrupt(session.id)
    await wait_dispatch_idle(manager, session.id)
    saved = await get_session(manager, session.id, view="browser")
    cards = [row for row in saved.messages if row.type == "native_subagent"]
    assert [row.tool_input["status"] for row in cards] == ["running", "interrupted"]
    detail = await database.read_native_details(session.id, session.user_id, cards[0].seq)
    live, = saved.subagents
    latest = [event for event in events if event.get("type") == "subagent"][-1]
    for result in (cards[-1].tool_input, latest, detail.child.model_dump(), live.model_dump()):
        assert result["card_id"] == cards[0].tool_input["card_id"]
        assert (result["status"], result["stop_reason"]) == ("interrupted", "native_interrupted")


async def test_direct_child_terminal_is_final_even_when_it_confirms_a_wait(native_runtime, tmp_path, caplog):
    manager, database, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)

    def failure(turn, message):
        frame = child_end(turn=turn)
        frame["params"]["turn"].update(status="failed", error={"message": message})
        return frame

    conflict = failure("child-turn", "untrusted reversal")
    changed = failure("next", "untrusted replacement")
    inject(tmp_path, child_start(), collaboration("wait", "wait", "inProgress", "child"),
           collaboration("wait", "wait", "completed", "child", states={"child": {"status": "completed"}}),
           child_end(), child_end(), conflict, conflict,
           failure("next", "original cause"), child_start(turn="next"), failure("next", "original cause"),
           changed, changed, child_end(turn="next"), item(ROOT, "turn-1", "final", "Root answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "success" and result.outcome.recording_integrity == "complete"
    assert [(e["native_turn_id"], e["status"]) for e in events if e["type"] == "subagent"] == [
        ("child-turn", "running"), ("child-turn", "completed"), ("next", "failed")]
    rows = await database.load_messages(session.id)
    assert [row["content"]["message"] for row in rows if row["type"] == "recovery"] == ["original cause"]
    assert caplog.text.count("Ignored conflicting native child terminal") == 2
    assert "untrusted" not in caplog.text


async def test_direct_child_completion_supersedes_wait_interruption_in_snapshot_and_detail(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    inject(tmp_path, child_start(), collaboration("wait", "wait", "inProgress", "child"),
           collaboration("wait", "wait", "completed", "child", states={"child": {"status": "interrupted"}}),
           child_end(), collaboration("spawn", "spawnAgent", "completed", "child"), terminal())
    await wait_dispatch_idle(manager, session.id)
    saved = await get_session(manager, session.id, view="browser")
    cards = [row for row in saved.messages if row.type == "native_subagent"]
    assert [row.tool_input["status"] for row in cards] == ["running", "interrupted", "completed", "completed"]
    detail = await database.read_native_details(session.id, session.user_id, cards[0].seq)
    live, = saved.subagents
    for child in (detail.child, live):
        assert (child.status, child.stop_reason) == ("completed", None)
        assert child.status_seq == cards[-1].seq
        assert child.tool_call_id and child.tool_call_id == cards[-1].tool_input["tool_call_id"]
    assert detail.availability == "not_collected"


@pytest.mark.parametrize("empty_openings", [True, False])
@pytest.mark.parametrize("reverse", [False, True])
async def test_competing_spawn_openings_leave_only_the_shared_receiver_unlinked(native_runtime, tmp_path, reverse, empty_openings):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    calls = [("one", "child", "unique"), ("two", "child")]
    inject(tmp_path, child_start(),
           *(collaboration(name, "spawnAgent", "inProgress", *([] if empty_openings else children)) for name, *children in calls),
           *(collaboration(name, "spawnAgent", "completed", *children) for name, *children in
             (reversed(calls) if reverse else calls)), child_end(), child_end("unique"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    receipts = {row["tool_use_id"]: row["runtime_metadata"]["tool_call_id"] for row in rows if row["type"] == "tool_result"}
    assert len(set(receipts.values())) == 2
    cards = [row["tool_input"] for row in rows if row["type"] == "native_subagent"]
    assert all(card["tool_call_id"] is None for card in cards if card["task_id"] == "child")
    unique = [card for card in cards if card["task_id"] == "unique"]
    assert unique[-1]["tool_call_id"] == receipts["one"]
    assert all(card["tool_call_id"] in {None, receipts["one"]} for card in unique)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("second", ["errored", "running", None])
async def test_unbound_waits_need_unique_matching_creation_evidence(native_runtime, tmp_path, reverse, second):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    waits = [("one", "completed"), ("two", second)]
    inject(tmp_path, child_start("middle", "first"),
           *(collaboration(name, "wait", "inProgress", "child") for name, _ in waits),
           *(collaboration(name, "wait", "completed", "child", states={"child": {"status": status}} if status else {})
             for name, status in (reversed(waits) if reverse else waits)),
           collaboration("other", "wait", "inProgress", "grand"),
           collaboration("other", "wait", "completed", "grand", states={"grand": {"status": "completed"}}),
           collaboration("spawn", "spawnAgent", "failed", "child"),
           collaboration("nested", "spawnAgent", "failed", "grand", parent="middle", turn="first"),
           child_start(), child_start("grand"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    cards = [row["tool_input"] for row in rows if row["type"] == "native_subagent"]
    assert {card["task_id"]: card["status"] for card in cards} == {
        "child": "interrupted" if second == "errored" else "completed", "grand": "interrupted", "middle": "interrupted"}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("creation_last", [False, True])
async def test_overlapping_waits_across_creation_settle_on_the_original_work(native_runtime, tmp_path, reverse, creation_last):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    children = ("conflict", "direct", "unique", "agree")
    early = collaboration("early", "wait", "completed", *children,
        states={child: {"status": "completed"} for child in children})
    later = collaboration("later", "wait", "completed", *children,
        states={"conflict": {"status": "errored"}, "direct": {"status": "errored"},
                "unique": {"status": "running"}, "agree": {"status": "completed"}})
    creation = collaboration("spawn", "spawnAgent", "failed", *children)
    turns = [child_start(child) for child in children]
    opening = collaboration("later", "wait", "inProgress", *children)
    receipts = [later, early] if reverse else [early, later]
    next_turn = child_start("unique", "next")
    frames = ([*turns, opening, next_turn, *receipts, creation] if creation_last
              else [creation, opening, *turns, next_turn, *receipts])
    inject(tmp_path, collaboration("early", "wait", "inProgress", *children),
           *frames, child_end("direct"), terminal())
    await wait_dispatch_idle(manager, session.id)
    cards = [row for row in await database.load_messages(session.id) if row["type"] == "native_subagent"]
    bound = [row["tool_input"] for row in cards if row["tool_input"]["native_turn_id"]]
    assert {(card["task_id"], card["native_turn_id"]): card["status"] for card in bound} == {
        ("conflict", "child-turn"): "interrupted", ("direct", "child-turn"): "completed",
        ("unique", "child-turn"): "completed", ("unique", "next"): "interrupted", ("agree", "child-turn"): "completed"}
    assert not any(event["status"] in {"completed", "failed"} for event in events
                   if event["type"] == "subagent" and event["task_id"] == "conflict")
    for row in cards[:len(children)]:
        detail = await database.read_native_details(session.id, session.user_id, row["seq"])
        assert detail.child.status == ("interrupted" if detail.child.task_id == "conflict" else "completed")


@pytest.mark.parametrize("change", [
    {"senderThreadId": "other"}, {"tool": "closeAgent"}, {"receiverThreadIds": ["other"]},
    {"status": "inProgress"},
])
async def test_invalid_wait_completion_never_releases_the_original_targets(native_runtime, tmp_path, change):
    manager, database, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    opening = collaboration("wait", "wait", "inProgress", "one", "two")
    wrong = collaboration("wait", "wait", "completed", "one", "two", states={"one": {"status": "errored"}})
    wrong["params"]["item"].update(change)
    valid = collaboration("wait", "wait", "completed", "two", "one", "extra",
        states={child: {"status": "completed"} for child in ("one", "two", "extra")})
    inject(tmp_path, child_start("one"), child_start("two"), child_start("extra"), opening, wrong, wrong,
           valid, valid, item(ROOT, "turn-1", "final", "Done"), terminal())
    await wait_dispatch_idle(manager, session.id)
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.outcome.status == "success" and saved.outcome.recording_integrity == "complete"
    result, = [event for event in events if event["type"] == "tool_result"]
    assert result["tool_input"]["native_item"] == valid["params"]["item"]
    cards = {e["task_id"]: e["status"] for e in events if e["type"] == "subagent"}
    assert cards == {"one": "completed", "two": "completed", "extra": "interrupted"}


@pytest.mark.parametrize("trusted", [False, True])
async def test_wait_extension_can_associate_output_but_cannot_create_work(native_runtime, tmp_path, trusted):
    manager, database, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    opening = collaboration("w", "wait", "inProgress", "one")
    states = {"one": {"status": "completed"}, "extra": {"status": "completed"}}
    extended = collaboration("w", "wait", "completed", "one", "extra", states=states,
                             sender=ROOT if trusted else "foreign")
    original = collaboration("w", "wait", "completed", "one", states={"one": states["one"]})
    completions = [extended] if trusted else [extended, original]
    inject(tmp_path, child_start("one"), opening, *completions, item(ROOT, "turn-1", "saved", "Root answer"),
           item("extra", "early", "excerpt", "Early helper"), terminal())
    await wait_dispatch_idle(manager, session.id)
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.fragments == ("Root answer",)
    result, = [event for event in events if event["type"] == "tool_result"]
    assert result["tool_input"]["native_item"] == completions[-1]["params"]["item"]
    assert {e["task_id"]: e["status"] for e in events if e["type"] == "subagent"} == {"one": "completed"}
    helpers = [row for row in await database.load_messages(session.id) if row["content"] == "Early helper"]
    if trusted:
        assert saved.outcome.status == "success" and saved.outcome.recording_integrity == "complete"
        helper, = helpers
        source = helper["runtime_metadata"]["native"]
        assert (source["thread_id"], source["turn_id"], source["parent_thread_id"]) == ("extra", "early", None)
    else:
        assert saved.outcome.code == "protocol_failed" and saved.outcome.recording_integrity == "incomplete"
        assert not helpers


@pytest.mark.parametrize("status", ["completed", "interrupted"])
async def test_unsettled_wait_is_excused_only_for_native_interruption(native_runtime, tmp_path, status):
    manager, database, session, _, starts, events = native_runtime
    receipt = await start_output(native_runtime)
    inject(tmp_path, child_start(), collaboration("wait", "wait", "inProgress", "child"),
           collaboration("wait", "closeAgent", "completed", "child"),
           item(ROOT, "turn-1", "final", "Keep this answer"), terminal(status))
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.fragments == ("Keep this answer",) and len(starts) == 1
    assert result.outcome.status == ("failed" if status == "completed" else "interrupted")
    assert result.outcome.recording_integrity == ("incomplete" if status == "completed" else "complete")
    assert not any(event["type"] == "tool_result" for event in events)


async def test_conflicting_creation_does_not_reparent_a_pending_card(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    spawn = collaboration("original", "spawnAgent", "completed", "child", parent="middle", turn="one")
    inject(tmp_path, child_start("middle", "one"), started_activity("child", "middle", "one"),
           collaboration("other", "spawnAgent", "completed", "child"),
           collaboration("sender", "spawnAgent", "completed", "child", parent="middle", turn="one", sender=ROOT),
           child_start("middle", "two"),
           collaboration("later", "spawnAgent", "completed", "child", parent="middle", turn="two"),
           child_start(), spawn, spawn, child_end(), child_start(turn="next"),
           collaboration("repeat", "spawnAgent", "completed", "child", parent="middle", turn="one"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    calls = {row["tool_use_id"]: row["runtime_metadata"]["tool_call_id"] for row in rows if row["type"] == "tool_result"
             and row["tool_name"] == "spawnAgent"}
    assert set(calls) == {"original", "other", "later", "repeat"}
    cards = [row for row in rows if row["type"] == "native_subagent" and row["tool_input"]["task_id"] == "child"]
    assert all(row["tool_input"]["parent_thread_id"] == "middle" for row in cards)
    assert all(row["runtime_metadata"]["native"]["parent_thread_id"] == "middle"
               for row in cards if row["tool_input"]["native_turn_id"])
    assert {row["tool_input"]["tool_call_id"] for row in cards if row["tool_input"]["native_turn_id"] != "next"} == {
        None, calls["original"]}
    assert all(row["tool_input"]["tool_call_id"] is None for row in cards if row["tool_input"]["native_turn_id"] == "next")


async def test_late_spawn_links_only_the_original_work_of_each_receiver(native_runtime, tmp_path):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    spawn = collaboration("spawn", "spawnAgent", "completed", "fast", "slow")
    inject(tmp_path, child_start("fast", "first"), child_end("fast", "first"), child_start("fast", "second"),
           spawn, child_start("slow", "only"), child_end("slow", "only"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    result, = [row for row in rows if row["type"] == "tool_result"]
    call = result["runtime_metadata"]["tool_call_id"]
    cards = [row["tool_input"] for row in rows if row["type"] == "native_subagent"]
    first = cards[0]["card_id"]
    latest = {card["card_id"]: card for card in cards}
    assert len(latest) == 3
    assert latest[first]["status"] == "completed" and latest[first]["tool_call_id"] == call
    by_turn = {card["native_turn_id"]: card for card in latest.values()}
    assert call and by_turn["only"]["tool_call_id"] == call
    assert by_turn["second"]["tool_call_id"] is None
    live = {event["card_id"]: event for event in events if event["type"] == "subagent"}
    assert live[first]["tool_call_id"] == live[first]["runtime_metadata"]["tool_call_id"] == call


@pytest.mark.parametrize("with_spawn", [False, True])
async def test_late_creation_labels_completed_turns_without_sharing_their_progress(native_runtime, tmp_path, with_spawn):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    progress = item("child", "next", "update", "Reading")
    progress["params"]["item"]["phase"] = "commentary"
    role = {"method": "thread/started", "params": {"thread": {
        "id": "child", "parentThreadId": ROOT, "agentRole": "reviewer"}}}
    spawn = collaboration("create", "spawnAgent", "completed", "child")
    spawn["params"]["item"]["prompt"] = "First task"
    inject(tmp_path, child_start(), item("child", "child-turn", "answer", "Fast answer"), child_end(),
        child_start(turn="next"), progress, child_end(turn="next"), *([spawn] if with_spawn else []),
        {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
            "type": "subAgentActivity", "id": "spawn", "kind": "started", "agentThreadId": "child", "agentPath": "/root/fast"}}},
        role, terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = [row["tool_input"] for row in await database.load_messages(session.id) if row["type"] == "native_subagent"]
    live = [event_view(event) for event in events if event["type"] == "subagent"]
    for observations in (rows, live):
        assert len({row["card_id"] for row in observations}) == 2
        assert {row["native_turn_id"] for row in observations
                if row.get("agent_path") == "/root/fast" and not row["name"]} == {"child-turn", "next"}
        latest = {row["native_turn_id"]: row for row in observations}
        assert set(latest) == {"child-turn", "next"}
        assert {row.get("agent_path") for row in latest.values()} == {"/root/fast"}
        assert {row["name"] for row in latest.values()} == {"reviewer"}
        assert {row["parent_thread_id"] for row in latest.values()} == {ROOT}
        assert {row["status"] for row in latest.values()} == {"completed"}
        assert latest["child-turn"]["steps"] == [] and latest["next"]["steps"] == ["Commentary"]
        assert bool(latest["child-turn"]["tool_call_id"]) == with_spawn
        assert latest["next"]["tool_call_id"] is None
    assert all("prompt" not in row for row in rows)
    assert {row["native_turn_id"]: row["prompt"] for row in live} == {
        "child-turn": "First task" if with_spawn else "", "next": "",
    }


async def test_synthetic_helper_interruption_waits_for_process_group_exit(native_runtime, tmp_path, monkeypatch):
    from server.harness import run as run_module
    manager, _, session, mode, _, events = native_runtime
    mode[0] = "control_group"
    await submit_client_message(manager, session.id, "Native group", [], "output", wiki_mode=None)
    await until(lambda: (tmp_path / "native-group-ready").exists())
    entered, release = asyncio.Event(), asyncio.Event()
    wait_group = run_module.wait_group_exit

    async def hold_proof(*args, **kwargs):
        entered.set()
        await release.wait()
        return await wait_group(*args, **kwargs)

    monkeypatch.setattr(run_module, "wait_group_exit", hold_proof)
    try:
        inject(tmp_path, child_start(), terminal())
        await asyncio.wait_for(entered.wait(), 4)
        assert Path(f"/proc/{(tmp_path / 'native-child-pid').read_text()}").exists()
        assert not any(event.get("type") == "subagent" and event.get("status") == "interrupted" for event in events)
    finally:
        (tmp_path / "native-group-release").touch()
        release.set()
    await wait_dispatch_idle(manager, session.id)
    assert any(event.get("type") == "subagent" and event.get("status") == "interrupted" for event in events)


async def test_long_creation_keeps_bounded_action_and_task_in_http_and_ws(native_runtime, tmp_path):
    manager, database, session, _, _, events = native_runtime
    await start_output(native_runtime)
    prompt = "Inspect logs " + "x" * (17 * 1024)
    frames = [collaboration("create", "spawnAgent", status, "child") for status in ("inProgress", "completed")]
    for frame in frames:
        frame["params"]["item"]["prompt"] = prompt
    inject(tmp_path, *frames, child_start(), child_end(), item(ROOT, "turn-1", "reply", "Done"), terminal())
    await wait_dispatch_idle(manager, session.id)
    snapshot = await get_session(manager, session.id, view="browser")
    rows = [row for row in snapshot.messages if row.type in ("tool_use", "tool_result")]
    assert [row.type for row in rows] == ["tool_use", "tool_result"]
    for row in rows:
        wire = event_view(next(event for event in events if event.get("seq") == row.seq))
        inputs = wire["input" if row.type == "tool_use" else "tool_input"]
        assert inputs == row.tool_input
        assert wire["detail_ref"] == row.detail_ref and row.body_state == "preview"
        preview = inputs.get("item") or inputs.get("native_item")
        assert preview and preview["id"] == "create" and preview["tool"] == "spawnAgent"
        assert preview["senderThreadId"] == ROOT and preview["receiverThreadIds"] == ["child"]
        assert preview["prompt"].startswith("Inspect logs ") and preview["prompt"].endswith("…")
    stored = [row for row in await database.load_messages(session.id) if row["type"] in ("tool_use", "tool_result")]
    assert all((row["tool_input"].get("item") or row["tool_input"]["native_item"])["prompt"] == prompt for row in stored)


async def test_locked_native_nested_trace_keeps_actual_child_rounds(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    trace = json.loads((Path(__file__).parent / "fixtures" / "codex-app-server-0.166-nested.json").read_text())

    def rebase(value):
        if isinstance(value, dict):
            return {key: rebase(child) for key, child in value.items()}
        if isinstance(value, list):
            return [rebase(child) for child in value]
        if value == trace["root_thread_id"]:
            return ROOT
        if value == trace["root_turn_id"]:
            return "turn-1"
        return value

    inject(tmp_path, *rebase(trace["frames"]))
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    cards = {row["tool_input"]["card_id"]: row["tool_input"] for row in rows if row["type"] == "native_subagent"}
    assert len(cards) == 3 and all(card["status"] == "completed" for card in cards.values())
    assert sorted(card["agent_path"] for card in cards.values()) == ["/root/worker", "/root/worker", "/root/worker/grand"]
    text = [row["content"] for row in rows if row["type"] == "text" and row["role"] == "assistant"]
    assert "NESTED_ROOT_DONE" in text and "GRAND_RESULT" in text and "FOLLOWUP_RESULT" in text
    assert session.claude_session_id == ROOT


async def test_interleaved_deltas_keep_source_until_their_own_complete_item(native_runtime, tmp_path):
    manager, _, session, _, _, events = native_runtime
    await start_output(native_runtime)
    def delta(thread, turn, text):
        return {"method": "item/agentMessage/delta", "params": {
            "threadId": thread, "turnId": turn, "itemId": "same", "delta": text}}
    inject(tmp_path, child_start(), delta(ROOT, "turn-1", "Root one"), delta("child", "child-turn", "Child one"),
        delta(ROOT, "turn-1", "Root two"), item("child", "child-turn", "same", "Child full"),
        item(ROOT, "turn-1", "same", "Root full"), child_end(), terminal())
    await wait_dispatch_idle(manager, session.id)
    deltas = [event for event in events if event.get("type") == "assistant_delta"]
    assert [(event["content"], event["runtime_metadata"]["native"]["thread_id"]) for event in deltas] == [
        ("Root one", ROOT), ("Child one", "child"), ("Root two", ROOT)]


async def test_unreadable_necessary_record_cannot_be_hidden_by_root_success(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    receipt = await start_output(native_runtime)
    inject(tmp_path, item(ROOT, "turn-1", "prefix", "Saved prefix"), {"__raw_stdout": '{"method":'}, terminal())
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "failed" and result.fragments == ("Saved prefix",)


async def test_waiting_on_grandchild_does_not_rewrite_its_actual_parent(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    def spawned(parent, turn, child):
        return {"method": "item/completed", "params": {"threadId": parent, "turnId": turn, "item": {
            "id": "spawn-" + child, "type": "subAgentActivity", "kind": "started", "agentThreadId": child, "agentPath": "/root/middle/grand"}}}
    inject(tmp_path, child_start("middle", "middle-turn"), spawned("middle", "middle-turn", "grand"),
        child_start("grand", "grand-turn"), {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
            "id": "observe-grand", "type": "collabAgentToolCall", "tool": "wait", "status": "completed", "receiverThreadIds": ["grand"], "senderThreadId": ROOT, "agentsStates": {}}}},
        item("grand", "grand-turn", "body", "Grandchild partial"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    text = next(row for row in rows if row["content"] == "Grandchild partial")
    assert text["runtime_metadata"]["native"]["parent_thread_id"] == "middle"
    states = [row for row in rows if row["type"] == "native_subagent" and row["tool_input"]["task_id"] == "grand"]
    assert states[-1]["tool_input"]["parent_thread_id"] == "middle"
    assert states[-1]["runtime_metadata"]["native"]["item_id"] is None


@pytest.mark.parametrize("followup_finished", [False, True])
async def test_mailbox_interaction_alone_does_not_create_another_work_round(native_runtime, tmp_path, followup_finished):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    frames = [child_start(), child_end()]
    if followup_finished:
        frames.extend([child_start(turn="fast-followup"), child_end(turn="fast-followup")])
    frames.append({"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
        "id": "mailbox-delivery", "type": "subAgentActivity", "kind": "interacted", "agentThreadId": "child", "agentPath": "/root/helper"}}})
    inject(tmp_path, *frames, terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    cards = {row["tool_input"]["card_id"]: row["tool_input"] for row in rows if row["type"] == "native_subagent"}
    assert len(cards) == (2 if followup_finished else 1)
    assert all(card["status"] == "completed" and card["native_turn_id"] for card in cards.values())
    assert any(row["type"] == "tool_result" and "mailbox-delivery" in row["content"] for row in rows)
