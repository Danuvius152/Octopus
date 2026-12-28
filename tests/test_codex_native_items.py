"""Pinned native item semantics through submission, recording and WS replay."""

import json
from pathlib import Path

import pytest

from tests.native_app_server import (
    ROOT,
    inject,
    item,
    start_output,
    terminal,
)
from tests.native_app_server import (
    native_runtime as native_runtime,
)
from tests.session_runtime import wait_dispatch_idle


def test_item_conversion_covers_the_pinned_generated_schema():
    from server.harness.codex_items import item_events, observation_frame

    fixture = json.loads((Path(__file__).parent / "fixtures/codex-app-server-0.166-contracts.json").read_text())
    examples = {
        "userMessage": {"content": []}, "hookPrompt": {"fragments": []}, "agentMessage": {"text": ""},
        "reasoning": {}, "commandExecution": {"command": "true", "commandActions": [], "cwd": "/", "status": "completed"},
        "fileChange": {"changes": [], "status": "completed"},
        "mcpToolCall": {"arguments": {}, "server": "example", "tool": "lookup", "status": "completed"},
        "dynamicToolCall": {"arguments": {}, "tool": "unregistered", "status": "failed", "success": False},
        "collabAgentToolCall": {"tool": "wait", "status": "interrupted", "agentsStates": {},
                               "receiverThreadIds": [], "senderThreadId": ROOT},
        "subAgentActivity": {"agentPath": "/root/child", "agentThreadId": "child", "kind": "started"},
        "webSearch": {"query": "example"}, "imageView": {"path": "/image.png"},
        "imageGeneration": {"status": "completed", "result": ""}, "contextCompaction": {},
    }
    unopened = {"plan", "functionCallOutput", "sleep", "enteredReviewMode", "exitedReviewMode"}
    assert set(fixture["thread_items"]) == set(examples) | unopened
    for kind, fields in examples.items():
        payload = {"id": "record", "type": kind, **fields}
        assert set(fixture["thread_items"][kind]) <= set(payload)
        frame = observation_frame(native_item(payload))
        output = item_events(frame["method"], frame["params"])
        assert output.events or kind == "userMessage"
    for kind in unopened:
        with pytest.raises(ValueError, match="Unsupported complete native item"):
            item_events("item/completed", {"item": {"id": "record", "type": kind}})


def native_item(payload, stage="completed", thread=ROOT, turn="turn-1"):
    return {"method": f"item/{stage}", "params": {"threadId": thread, "turnId": turn, "item": payload}}


@pytest.mark.parametrize("variant", ["image", "localImage"])
@pytest.mark.parametrize("detail", ["omitted", None, "auto", "low", "high", "original"])
def test_user_image_detail_keeps_all_pinned_legal_values(variant, detail):
    from server.harness.codex_items import item_events

    image = {"type": variant, "url": "https://example.test/image.png", "path": "/tmp/image.png"}
    if detail != "omitted":
        image["detail"] = detail
    output = item_events("item/completed", {"item": {"id": "input", "type": "userMessage", "content": [image]}})
    assert output.events == []


@pytest.mark.parametrize("defect", [
    {"server": "other"}, {"tool": "write"}, {"status": "inProgress"},
    {"result": {"content": [{"type": "text", "text": 42}]}},
    {"phase": []},
    {"type": "imageGeneration", "result": "not-base64!"},
])
async def test_only_valid_original_mcp_result_can_settle_a_bound_call(native_runtime, tmp_path, caplog, defect):
    manager, database, session, _, starts, events = native_runtime
    receipt = await start_output(native_runtime)
    opening = {"type": "mcpToolCall", "id": "lookup", "server": "original", "tool": "read",
               "arguments": {}, "status": "inProgress"}
    correct = native_item({**opening, "status": "completed"})
    wrong = native_item({**opening, "status": "completed", "error": {"message": "401 private-untrusted-result"}, **defect})
    inject(tmp_path, native_item(opening, "started"), wrong, wrong, correct, correct,
           item(ROOT, "turn-1", "final", "Saved answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "success" and result.fragments == ("Saved answer",)
    assert result.outcome.recording_integrity == "complete" and len(starts) == 1
    use, saved = [row for row in await database.load_messages(session.id) if row["type"] in {"tool_use", "tool_result"}]
    live, = [event for event in events if event.get("type") == "tool_result"]
    assert saved["tool_input"]["native_item"] == live["tool_input"]["native_item"] == correct["params"]["item"]
    assert use["runtime_metadata"]["tool_call_id"] == saved["runtime_metadata"]["tool_call_id"]
    assert caplog.text.count("Ignored inconsistent native item") == 1
    assert "private-untrusted-result" not in caplog.text


@pytest.mark.parametrize("conflicting_result", [False, True])
async def test_result_first_keeps_its_tool_identity_without_a_synthetic_opening(
    native_runtime, tmp_path, caplog, conflicting_result,
):
    manager, database, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    payload = {"type": "dynamicToolCall", "id": "only", "tool": "lookup", "arguments": {},
               "status": "failed", "success": False}
    wrong = {**payload, "tool": "other"}
    inject(tmp_path, native_item(payload), native_item(payload), native_item(payload, "started"),
           native_item(wrong, "started"), native_item(wrong), item(ROOT, "turn-1", "final", "Saved final"),
           native_item({**payload, "status": "completed", "success": True} if conflicting_result else payload),
           terminal())
    await wait_dispatch_idle(manager, session.id)
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.fragments == ("Saved final",)
    assert saved.outcome.status == ("failed" if conflicting_result else "success")
    assert saved.outcome.recording_integrity == ("incomplete" if conflicting_result else "complete")
    result, = [e for e in events if e["type"] in {"tool_use", "tool_result"}]
    assert result["type"] == "tool_result" and result["is_error"] and result["runtime_metadata"]["tool_call_id"]
    assert result["tool_input"]["native_item"] == payload
    assert caplog.text.count("Ignored inconsistent native item") == 1


@pytest.mark.parametrize("opening", [
    {"type": "imageGeneration", "status": "in_progress", "fileId": "file"},
    {"type": "mcpToolCall", "status": "inProgress", "tool": "lookup", "arguments": {}, "server": "original"},
    {"type": "dynamicToolCall", "status": "inProgress", "tool": "lookup", "arguments": {}},
    {"type": "commandExecution", "status": "inProgress", "command": "test", "cwd": "/", "commandActions": []},
    {"type": "fileChange", "status": "inProgress", "changes": []},
    {"type": "collabAgentToolCall", "status": "inProgress", "tool": "wait", "senderThreadId": ROOT,
     "receiverThreadIds": [], "agentsStates": {}},
])
def test_in_progress_status_is_only_valid_on_opening(opening):
    from server.harness.codex_items import item_events

    params = {"item": {"id": "call", **opening}}
    assert item_events("item/started", params).events[0].type == "tool_use"
    with pytest.raises(ValueError, match="still in progress"):
        item_events("item/completed", params)


async def test_complete_duplicates_compare_payload_facts_with_optional_defaults(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    receipt = await start_output(native_runtime)
    original = {"id": "command", "type": "commandExecution", "command": "true", "cwd": "/tmp",
                "commandActions": [], "status": "completed", "startedAtMs": 1}
    duplicate = {**original, "startedAtMs": 2, "completedAtMs": 3, "source": "agent", "exitCode": None,
                 "aggregatedOutput": None}
    inject(tmp_path, native_item(original), native_item(duplicate), terminal())
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "success"
    rows = [row for row in await database.load_messages(session.id) if row["type"] == "tool_result"]
    assert len(rows) == 1 and rows[0]["tool_input"]["native_item"] == original


@pytest.mark.parametrize("payload", [
    {"id": "call", "type": "mcpToolCall", "server": "example", "tool": "lookup", "arguments": {},
     "status": "failed", "result": {"content": [{"type": "text", "text": "Business failure body"}]}, "error": None},
    {"id": "call", "type": "commandExecution", "command": "false", "cwd": "/tmp", "commandActions": [], "status": "failed",
     "exitCode": None, "aggregatedOutput": "Command failed"},
    {"id": "call", "type": "commandExecution", "command": "denied", "cwd": "/tmp", "commandActions": [], "status": "declined",
     "exitCode": None, "aggregatedOutput": ""},
    {"id": "call", "type": "fileChange", "changes": [], "status": "declined"},
    {"id": "call", "type": "fileChange", "changes": [], "status": "failed"},
    {"id": "call", "type": "collabAgentToolCall", "tool": "wait", "receiverThreadIds": [],
     "agentsStates": {}, "senderThreadId": ROOT, "status": "interrupted"},
])
async def test_unsuccessful_native_tool_does_not_look_successful_or_fail_the_root(native_runtime, tmp_path, payload):
    manager, database, session, _, starts, events = native_runtime
    receipt = await start_output(native_runtime)
    complete = native_item(payload)
    inject(tmp_path, complete, complete, item(ROOT, "turn-1", "final", "Root recovered"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = [row for row in await database.load_messages(session.id) if row["type"] == "tool_result"]
    assert len(rows) == 1 and rows[0]["is_error"]
    assert rows[0]["tool_input"]["native_item"] == {key: value for key, value in payload.items() if key != "aggregatedOutput"}
    if payload["type"] == "commandExecution":
        assert rows[0]["content"] == payload["aggregatedOutput"]
        assert rows[0]["tool_input"]["output_capture"] == {
            "state": "inline", "received_chars": len(payload["aggregatedOutput"]), "omitted_chars": 0,
        }
    if payload["type"] == "mcpToolCall":
        assert rows[0]["content"] == "Business failure body"
    assert rows[0]["runtime_metadata"]["native"]["item_id"] == "call"
    wire = next(event for event in events if event.get("type") == "tool_result")
    assert wire["is_error"] and wire["tool_input"] == rows[0]["tool_input"]
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "success" and result.fragments == ("Root recovered",)
    assert len(starts) == 1


async def test_empty_reasoning_and_command_metadata_survive_recording(native_runtime, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    command = {"id": "command", "type": "commandExecution", "command": "true", "cwd": str(tmp_path),
               "status": "completed", "exitCode": 0, "aggregatedOutput": "", "durationMs": 12,
               "processId": "42", "commandActions": [], "source": "agent"}
    reasoning = {"id": "reason", "type": "reasoning", "summary": [], "content": []}
    inject(tmp_path, native_item(reasoning), native_item(command, "started"), native_item(command), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    assert next(row for row in rows if row["type"] == "thinking")["tool_input"]["native_item"] == reasoning
    result = next(row for row in rows if row["type"] == "tool_result")
    assert result["tool_input"]["native_item"] == {key: value for key, value in command.items() if key != "aggregatedOutput"}
    assert result["content"] == "" and result["tool_input"]["output_capture"] == {
        "state": "inline", "received_chars": 0, "omitted_chars": 0,
    }


@pytest.mark.parametrize("previous", [
    {"type": "reasoning", "summary": []},
    {"type": "mcpToolCall", "server": "A", "tool": "read", "arguments": {}, "status": "completed"},
])
async def test_conflicting_root_answer_identity_fails_collection(native_runtime, tmp_path, previous):
    manager, database, session, _, starts, _ = native_runtime
    receipt = await start_output(native_runtime)
    inject(tmp_path, item(ROOT, "turn-1", "saved", "Saved answer"), native_item({"id": "reuse", **previous}),
           item(ROOT, "turn-1", "reuse", "Unverified answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.outcome.status == "failed" and saved.outcome.code == "protocol_failed"
    assert saved.outcome.recording_integrity == "incomplete"
    assert saved.fragments == ("Saved answer",) and len(starts) == 1


@pytest.mark.parametrize("kind", ["commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall", "collabAgentToolCall"])
@pytest.mark.parametrize("status", [None, "unknown"])
async def test_missing_or_unknown_native_tool_status_cannot_become_success(native_runtime, tmp_path, kind, status):
    manager, database, session, _, starts, _ = native_runtime
    receipt = await start_output(native_runtime)
    payload = {"id": "invalid", "type": kind, "command": "true", "tool": "lookup", "server": "example",
               "cwd": "/tmp", "commandActions": [], "receiverThreadIds": [], "senderThreadId": ROOT,
               "agentsStates": {}, "changes": [], "arguments": {}, **({"status": status} if status is not None else {})}
    inject(tmp_path, item(ROOT, "turn-1", "prefix", "Valid prefix"), native_item(payload), terminal())
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "failed" and result.fragments == ("Valid prefix",)
    assert len(starts) == 1


@pytest.mark.parametrize("payload", [
    {"id": "observation", "type": "imageView", "path": "/original/image.png"},
    {"id": "observation", "type": "hookPrompt", "fragments": [{"text": "Hook context", "hookRunId": "hook-1"}]},
    {"id": "observation", "type": "hookPrompt", "fragments": []},
    {"id": "observation", "type": "dynamicToolCall", "namespace": None, "tool": "unregistered", "arguments": {},
     "status": "failed", "success": False, "contentItems": [{"type": "inputText", "text": "Tool not registered"}]},
])
@pytest.mark.parametrize("complete_only", [False, True])
async def test_native_observations_keep_their_source_and_do_not_become_the_answer(native_runtime, tmp_path, payload, complete_only):
    from tests.native_app_server import child_end, child_start, wire_frames

    manager, database, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    if payload["type"] == "dynamicToolCall":
        inject(tmp_path, {"id": "dynamic-request", "method": "item/tool/call", "params": {
            "threadId": ROOT, "turnId": "turn-1", "callId": payload["id"], "tool": "unregistered", "arguments": {}}})
    inject(tmp_path, child_start())
    for thread, turn in [(ROOT, "turn-1"), ("child", "child-turn")]:
        if not complete_only:
            inject(tmp_path, native_item(payload, "started", thread, turn))
        completed = native_item(payload, thread=thread, turn=turn)
        inject(tmp_path, completed, completed)
    inject(tmp_path, child_end(), item(ROOT, "turn-1", "final", "Only final answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = [row for row in await database.load_messages(session.id) if row["type"] == "tool_result"]
    assert len(rows) == 2
    assert [row["runtime_metadata"]["native"]["thread_id"] for row in rows] == [ROOT, "child"]
    assert all(row["tool_input"]["native_item"] == payload for row in rows)
    if payload["type"] == "dynamicToolCall":
        assert all(row["is_error"] for row in rows)
        response = next(frame for frame in wire_frames(tmp_path) if frame.get("id") == "dynamic-request")
        assert response["result"]["success"] is False
    wire = [event for event in events if event.get("type") == "tool_result"]
    assert [event["tool_input"] for event in wire] == [row["tool_input"] for row in rows]
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "success" and result.fragments == ("Only final answer",)
