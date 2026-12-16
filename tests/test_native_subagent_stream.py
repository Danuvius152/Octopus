"""Historical tool pairing and JSONL child frames through HarnessRun."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace

import pytest

from server.harness import get_harness
from server.harness.run import HarnessRun
from server.tool_pairs import pair_tool_records
from tests.codex_jsonl import CODEX_JSONL as CODEX
from tests.test_native_subagent_retirement import native_runtime as native_runtime


def native_profile(tmp_path, *, stdout_before=(), stdout_after=(), resume_path=None, finish_path=None, terminal=True):
    script = tmp_path / "cli.py"
    script.write_text(
        "import json,time\n"
        "from pathlib import Path\n"
        "print(json.dumps({'type':'thread.started','thread_id':'parent-thread'}),flush=True)\n"
        + "".join(f"print({json.dumps(record)!r},flush=True)\n" for record in stdout_before)
        + (f"while not Path({str(resume_path)!r}).exists(): time.sleep(.005)\n" if resume_path else "")
        + "".join(f"print({json.dumps(record)!r},flush=True)\n" for record in stdout_after)
        + (f"while not Path({str(finish_path)!r}).exists(): time.sleep(.005)\n" if finish_path else "")
        + ("print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n" if terminal else "")
    )

    def argv(context):
        return [sys.executable, "-u", str(script)], {
            "cwd": context.working_dir, "env": {**os.environ, "CODEX_HOME": str(tmp_path / "codex")},
        }

    return replace(CODEX, build_turn_argv=argv)


async def collect_native(tmp_path, *, bind_tools=True, **options):
    run = HarnessRun(native_profile(tmp_path, **options))
    if bind_tools:
        run.bind_tool_context("request", "attempt")
    try:
        async with asyncio.timeout(5):
            await run.start("collect child frames", str(tmp_path))
            return [event async for event in run.stream()]
    finally:
        await run.stop()


@pytest.mark.parametrize("finish_stdout_first", [False, True])
def test_saved_tool_pairing_preserves_both_source_ids(finish_stdout_first):
    def row(kind, raw, content=None):
        return {"type": kind, "tool_use_id": raw, "content": content,
                "runtime_metadata": {"tool_call_id": "original-spawn"}}

    rows = [row("tool_use", "rollout"), row("tool_use", "item_0")]
    results = [row("tool_result", "rollout", "Started child"), row("tool_result", "item_0", "Answer")]
    rows.extend(reversed(results) if finish_stdout_first else results)
    assert {rows[start]["tool_use_id"]: rows[end]["content"] for start, end in pair_tool_records(rows).items()} == {
        "rollout": "Started child", "item_0": "Answer",
    }


def test_results_without_raw_ids_do_not_choose_between_two_old_starts():
    identity = {"runtime_metadata": {"tool_call_id": "old-spawn"}}
    rows = [{**identity, "type": kind} for kind in ("tool_use", "tool_use", "tool_result")]
    assert pair_tool_records(rows) == {}
    assert pair_tool_records(rows[1:]) == {0: 1}


async def test_wait_cannot_claim_a_child_that_conflicted_with_the_spawn_start(tmp_path):
    item = {"type": "collab_tool_call", "id": "item_0", "tool": "spawn_agent"}
    stdout = [
        {"type": "item.started", "item": {**item, "receiver_thread_ids": ["child-a"],
                                         "agents_states": {"child-a": {"status": "running"}}}},
        {"type": "item.completed", "item": {**item, "status": "completed", "receiver_thread_ids": ["child-b"]}},
        {"type": "item.completed", "item": {**item, "id": "item_1", "tool": "wait", "status": "completed",
            "receiver_thread_ids": ["child-b"], "agents_states": {"child-b": {"status": "completed", "message": "Answer B"}}}},
    ]
    events = await collect_native(tmp_path, stdout_before=stdout)
    call, = [event for event in events if event.type == "tool_use"]
    assert [(e.subagent.task_id, e.subagent.status) for e in events if e.subagent
            and e.subagent.tool_call_id == call.runtime_metadata["tool_call_id"]] == [("child-a", "running")]
    assert any(event.type == "tool_result" and event.content == "Answer B" for event in events)


@pytest.mark.parametrize(("original_targets", "reported_children", "interleaved_result"), [
    (["child-a"], ["child-b"], None), (["child-a"], ["child-a", "child-b"], None),
    (["child-a"], ["child-b", "child-a"], None), ([], ["child-b"], None),
    (["child-a"], ["child-a", "child-b"], ("command_execution", [])),
    (["child-a"], ["child-a", "child-b"], ("send_input", ["child-b"])),
    (["child-a"], ["child-a", "child-b"], ("close_agent", ["child-b"])),
    (["child-a"], ["child-a", "child-b"], ("wait", ["child-b"])),
    (["child-a"], ["child-a", "child-b"], ("wait", [])),
    (["child-a"], ["child-a", "child-b"], ("wait", ["child-a"])),
])
async def test_wait_only_updates_its_original_targets(tmp_path, original_targets, reported_children, interleaved_result):
    stdout = [
        {"type": "item.started", "item": {"type": "collab_tool_call", "id": raw, "tool": "spawn_agent",
                                        "receiver_thread_ids": [child], "agents_states": {child: {"status": "running"}}}}
        for raw, child in [("item_0", "child-a"), ("item_1", "child-b")]
    ]
    wait = {"type": "collab_tool_call", "id": "item_2", "tool": "wait"}
    stdout.append({"type": "item.started", "item": {**wait, "receiver_thread_ids": original_targets}})
    if interleaved_result:
        tool, receivers = interleaved_result
        if tool == "command_execution":
            other = {"id": "item_2", "type": tool, "aggregated_output": "Other tool output", "exit_code": 0}
        else:
            other = {**wait, "tool": tool, "status": "completed", "receiver_thread_ids": receivers,
                     "agents_states": {"child-b": {"status": "completed", "message": "Other tool output"}}}
        stdout.append({"type": "item.completed", "item": other})
    stdout.append({"type": "item.completed", "item": {**wait, "status": "completed", "receiver_thread_ids": reported_children,
            "agents_states": {child: {"status": "completed", "message": f"Answer from {child}"}
                              for child in reported_children}}})
    events = await collect_native(tmp_path, stdout_before=stdout)
    calls = {e.tool_use_id: e.runtime_metadata["tool_call_id"] for e in events if e.type == "tool_use"}
    results = [e for e in events if e.type == "tool_result"]
    paired = not original_targets or bool(set(original_targets).intersection(reported_children))
    assert [(e.runtime_metadata["tool_call_id"] if e.runtime_metadata else None, e.content) for e in results] == (
        ([(None, "Other tool output")] if interleaved_result else []) + [
        (calls["item_2"] if paired else None, "\n\n".join(f"Answer from {child}" for child in reported_children)),
        ]
    )
    assert [e.subagent.status for e in events if e.subagent and e.subagent.tool_call_id == calls["item_1"]] == ["running"]
    completed = [e.subagent for e in events if e.subagent and e.subagent.status == "completed" and e.subagent.tool_call_id]
    assert [(u.tool_call_id, u.summary) for u in completed] == (
        [(calls["item_0"], "Answer from child-a")] if "child-a" in reported_children else []
    )


@pytest.mark.parametrize(("original_tool", "conflicting_frame"), [
    ("wait", None), ("wait", "item.started"), ("wait", "item.updated"), ("send_input", None),
])
async def test_conflicting_child_call_frames_leave_original_cards_unchanged(
    native_runtime, monkeypatch, tmp_path, original_tool, conflicting_frame,
):
    manager, session, client, events, _ = native_runtime
    prior_status = "running" if conflicting_frame else "completed"
    spawn = {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent", "receiver_thread_ids": ["child-b"]}
    original = {"id": "item_1", "type": "collab_tool_call", "tool": original_tool, "receiver_thread_ids": ["child-a"]}
    conflict = {**original, "tool": "send_input", "receiver_thread_ids": ["child-b"]}
    stdout = [
        {"type": "item.started", "item": {**spawn, "agents_states": {"child-b": {"status": prior_status}}}},
        {"type": "item.started", "item": original},
    ]
    if conflicting_frame:
        stdout.append({"type": conflicting_frame, "item": {**conflict,
            "agents_states": {"child-b": {"status": "completed", "message": "Conflicting status"}}}})
    answer = "Read the original tool output"
    stdout.append({"type": "item.completed", "item": {**conflict, "status": "completed",
        "agents_states": {"child-b": {"status": "running", "message": answer}}}})
    stdout.append({"type": "item.completed", "item": {"type": "agent_message", "text": "Conflict processed"}})
    finish = tmp_path / "finish-root"
    monkeypatch.setattr(get_harness("codex"), "profile", native_profile(
        tmp_path, stdout_before=stdout, finish_path=finish,
    ))
    receipt = await manager.start_message(session.id, "Keep each child with its own tool")
    try:
        async with asyncio.timeout(5):
            while not any(e.get("type") == "assistant_text" and e.get("content") == "Conflict processed" for e in events):
                await asyncio.sleep(.01)
            snapshot = (await client.get(f"/api/sessions/{session.id}")).json()
            helper, = snapshot["subagents"]
            assert (helper["task_id"], helper["status"], helper["summary"]) == ("child-b", prior_status, "")
            observed = [e for e in events if e.get("type") == "subagent" and e.get("tool_call_id")]
            assert [(e["tool_call_id"], e["status"]) for e in observed] == [(helper["tool_call_id"], prior_status)]
            result, = [row for row in snapshot["messages"] if row["type"] == "tool_result"]
            assert result["content"] == answer
    finally:
        finish.touch()
        async with asyncio.timeout(5):
            assert (await receipt.wait()).outcome.status == "success"


async def test_spawn_result_cannot_replace_the_child_published_by_its_update(tmp_path):
    item = {"type": "collab_tool_call", "id": "item_0", "tool": "spawn_agent"}
    events = await collect_native(tmp_path, stdout_before=[
        {"type": "item.started", "item": item},
        {"type": "item.updated", "item": {**item, "receiver_thread_ids": ["child-a"],
                                         "agents_states": {"child-a": {"status": "running"}}}},
        {"type": "item.completed", "item": {**item, "status": "completed", "receiver_thread_ids": ["child-b"],
                                            "agents_states": {"child-b": {"status": "completed", "message": "Answer B"}}}},
    ])
    call, = [event for event in events if event.type == "tool_use"]
    result, = [event for event in events if event.type == "tool_result"]
    assert result.content == "Answer B" and result.runtime_metadata == call.runtime_metadata
    assert [(e.subagent.task_id, e.subagent.status) for e in events if e.subagent
            and e.subagent.tool_call_id == call.runtime_metadata["tool_call_id"]] == [("child-a", "running")]


@pytest.mark.parametrize("first_targets", [[], ["child-a"]])
async def test_completed_wait_cannot_reopen_child_observation(tmp_path, first_targets):
    wait = {"type": "collab_tool_call", "id": "item_0", "tool": "wait"}
    target = "child-b" if first_targets else "child-a"
    child_start = {"type": "item.started", "item": {
        "type": "collab_tool_call", "id": "item_1", "tool": "spawn_agent", "receiver_thread_ids": [target],
        "agents_states": {target: {"status": "running"}},
    }}
    stdout = [{"type": "item.started", "item": {**wait, "receiver_thread_ids": ["child-a"]}}]
    if first_targets:
        # Establish the legitimate target before the original wait starts.
        stdout.insert(0, {"type": "item.started", "item": {
            "type": "collab_tool_call", "id": "item_2", "tool": "spawn_agent", "receiver_thread_ids": ["child-a"],
            "agents_states": {"child-a": {"status": "running"}},
        }})
        stdout.insert(1, child_start)
    stdout.append({"type": "item.completed", "item": {**wait, "status": "completed",
        "receiver_thread_ids": first_targets,
        "agents_states": {child: {"status": "completed", "message": "Original answer"} for child in first_targets}}})
    if not first_targets:
        stdout.append(child_start)
    stdout.append({"type": "item.completed", "item": {**wait, "status": "completed",
        "receiver_thread_ids": [target], "agents_states": {target: {"status": "completed", "message": "Late answer"}}}})
    events = await collect_native(tmp_path, stdout_before=stdout)
    result, = [e for e in events if e.type == "tool_result" and e.content == "Late answer"]
    assert result.tool_use_id == "item_0"
    call, = [e for e in events if e.type == "tool_use" and e.tool_use_id == "item_1"]
    assert [e.subagent.status for e in events if e.subagent
            and e.subagent.tool_call_id == call.runtime_metadata["tool_call_id"]] == ["running"]
    assert [e.subagent.summary for e in events if e.subagent and e.subagent.status == "completed" and e.subagent.tool_call_id] == (
        ["Original answer"] if first_targets else []
    )


@pytest.mark.parametrize("occupied", [False, True])
@pytest.mark.parametrize("ordinary_start", [False, True])
@pytest.mark.parametrize(("tool", "status", "expected"), [
    ("wait", "completed", "completed"), ("resume_agent", "shutdown", "interrupted"),
])
async def test_completion_only_child_observation_cannot_borrow_an_ordinary_call_id(
    tmp_path, occupied, ordinary_start, tool, status, expected,
):
    spawn = {"type": "collab_tool_call", "id": "item_0", "tool": "spawn_agent", "receiver_thread_ids": ["child"]}
    command = {"type": "command_execution", "id": "item_1", "command": "printf readable"}
    result_id = "item_1" if occupied else "item_2"
    stdout = [
        {"type": "item.started", "item": {**spawn, "agents_states": {"child": {"status": "running"}}}},
        {"type": "item.completed", "item": {**command, "aggregated_output": "readable", "exit_code": 0}},
        {"type": "item.completed", "item": {**spawn, "id": result_id, "tool": tool, "status": "completed",
            "agents_states": {"child": {"status": status, "message": "Child status output"}}}},
    ]
    if ordinary_start:
        stdout.insert(1, {"type": "item.started", "item": command})
    events = await collect_native(tmp_path, stdout_before=stdout)
    observed = [e.subagent.status for e in events if e.subagent and e.subagent.tool_call_id]
    assert observed == (["running"] if occupied else ["running", expected])
    command_starts = [e for e in events if e.type == "tool_use" and e.tool_name == "Bash"]
    assert len(command_starts) == int(ordinary_start)
    ordinary, observation = [e for e in events if e.type == "tool_result"]
    assert ordinary.content == "readable"
    assert ordinary.runtime_metadata == (command_starts[0].runtime_metadata if ordinary_start else None)
    assert observation.content == "Child status output" and observation.runtime_metadata is None


@pytest.mark.parametrize("bind_tools", [False, True])
@pytest.mark.parametrize("tool", ["spawn_agent", "wait"])
async def test_repeated_child_completion_keeps_tool_output_and_one_status(tmp_path, bind_tools, tool):
    spawn = {"type": "collab_tool_call", "id": "item_0", "tool": "spawn_agent"}
    stdout = [{"type": "item.started", "item": spawn}]
    if tool == "wait":
        original = {**spawn, "status": "completed", "receiver_thread_ids": ["child"]}
        stdout.append({"type": "item.completed", "item": {**original, "agents_states": {"child": {"status": "running"}}}})
    done = {**spawn, "id": "item_1" if tool == "wait" else "item_0", "tool": tool,
            "status": "completed", "receiver_thread_ids": ["child"]}
    stdout.extend([
        {"type": "item.completed", "item": {**done, "agents_states": {"child": {"status": "running", "message": "First output"}}}},
        {"type": "item.completed", "item": {**done, "agents_states": {"child": {"status": "running", "message": "Replay output"}}}},
    ])
    events = await collect_native(tmp_path, bind_tools=bind_tools, stdout_before=stdout)
    updates = [e.subagent for e in events if e.subagent]
    original_updates = [("running", "")] if tool == "wait" else []
    assert [(u.status, u.summary) for u in updates] == original_updates + [("running", "First output")]
    assert bool(updates[0].tool_call_id) == bind_tools
    original_output = ["spawn_agent"] if tool == "wait" else []
    assert [e.content for e in events if e.type == "tool_result"] == original_output + ["First output", "Replay output"]


@pytest.mark.parametrize("terminal", [True, False])
async def test_spawn_without_a_child_identity_keeps_its_original_order(tmp_path, terminal):
    start = {"type": "item.started", "item": {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent"}}
    parent = {"type": "item.completed", "item": {"id": "message", "type": "agent_message", "text": "Parent answer"}}
    events = await collect_native(tmp_path, stdout_before=[start, parent], terminal=terminal)
    assert [event.tool_use_id for event in events if event.type == "tool_use"] == ["item_0"]
    assert [event.type for event in events if event.type in {"tool_use", "text"}] == ["tool_use", "text"]
    assert not any(event.subagent for event in events)


async def test_stdout_explicit_continuation_preserves_the_previous_helper_card(tmp_path):
    child = "child"
    stdout = []
    for lifecycle, tool, identifier, status, answer in [
        ("item.started", "spawn_agent", "item_0", "", ""),
        ("item.completed", "spawn_agent", "item_0", "completed", "First confirmed answer"),
        ("item.started", "send_input", "item_1", "", ""),
        ("item.completed", "send_input", "item_1", "running", ""),
        ("item.started", "wait", "item_2", "", ""),
        ("item.completed", "wait", "item_2", "completed", "Second confirmed answer"),
    ]:
        stdout.append({"type": lifecycle, "item": {
            "id": identifier, "type": "collab_tool_call", "tool": tool,
            "status": "completed" if lifecycle == "item.completed" else "in_progress",
            "receiver_thread_ids": [child], "agents_states": {child: {"status": status, "message": answer}},
        }})
    events = await collect_native(tmp_path, stdout_before=stdout)
    calls = [event for event in events if event.type == "tool_use" and event.tool_name != "subagent:wait"]
    done = [event.subagent for event in events if event.type == "subagent" and event.subagent.status == "completed"]
    assert [child.summary for child in done] == ["First confirmed answer", "Second confirmed answer"]
    assert [child.tool_call_id for child in done] == [call.runtime_metadata["tool_call_id"] for call in calls]
    assert done[0].tool_call_id != done[1].tool_call_id


@pytest.mark.parametrize(("late_status", "wait_start"), [
    ("completed", "original"), ("errored", "original"), ("completed", "missing"),
    ("completed", "replayed"), ("completed", "conflicting"),
])
async def test_wait_without_matching_start_cannot_finish_a_new_round(tmp_path, late_status, wait_start):
    child = "child"
    late_child = "other-child" if wait_start == "conflicting" else child
    stdout = []
    for lifecycle, tool, identifier, state in [
        ("item.started", "spawn_agent", "item_0", {}),
        ("item.completed", "spawn_agent", "item_0", {"status": "completed", "message": "First answer"}),
        ("item.started", "wait", "item_1", {}),
        ("item.started", "send_input", "item_2", {}),
        ("item.completed", "send_input", "item_2", {}),
        ("item.completed", "wait", "item_1", {"status": late_status, "message": "Late observation"}),
    ]:
        if lifecycle == "item.started" and tool == "wait" and wait_start == "missing":
            continue
        if lifecycle == "item.completed" and tool == "wait" and wait_start in {"replayed", "conflicting"}:
            if wait_start == "conflicting":
                stdout.append({"type": "item.started", "item": {
                    "id": "item_3", "type": "collab_tool_call", "tool": "spawn_agent", "receiver_thread_ids": [late_child],
                    "agents_states": {late_child: {"status": "running"}},
                }})
            stdout.append({"type": "item.started", "item": {
                "id": identifier, "type": "collab_tool_call", "tool": "wait", "receiver_thread_ids": [late_child],
            }})
        receiver = late_child if lifecycle == "item.completed" and tool == "wait" else child
        stdout.append({"type": lifecycle, "item": {
            "id": identifier, "type": "collab_tool_call", "tool": tool,
            "status": "completed" if lifecycle == "item.completed" else "in_progress",
            "receiver_thread_ids": [receiver], "agents_states": {receiver: state},
        }})
    events = await collect_native(tmp_path, stdout_before=stdout)
    new_call = next(event for event in events if event.type == "tool_use" and event.tool_name == "subagent:send_input")
    new_updates = [event.subagent for event in events if event.type == "subagent"
                   and event.subagent.tool_call_id == new_call.runtime_metadata["tool_call_id"]]
    assert [update.status for update in new_updates] == ["running"]
    assert new_updates[0].summary == ""
    assert events[-2].subagent.tool_call_id is None
    result, = [event for event in events if event.type == "tool_result" and event.content == "Late observation"]
    if wait_start == "replayed":
        starts = [event for event in events if event.type == "tool_use" and event.tool_use_id == "item_1"]
        assert len(starts) == 2 and result.runtime_metadata == starts[0].runtime_metadata
    elif wait_start == "conflicting":
        assert result.runtime_metadata is None


@pytest.mark.parametrize("has_successor", [False, True])
@pytest.mark.parametrize("tool", ["send_input", "resume_agent"])
@pytest.mark.parametrize(("native_status", "expected"), [
    ("not_found", ("unknown", "native_not_found")),
    ("shutdown", ("interrupted", "native_shutdown")),
    ("interrupted", ("interrupted", "native_interrupted")),
    ("errored", ("failed", None)),
    ("cancelled", ("cancelled", "native_cancelled")),
])
async def test_unavailable_continuation_without_start_can_only_update_original_work(
    tmp_path, has_successor, tool, native_status, expected,
):
    spawn = {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent", "receiver_thread_ids": ["child"]}
    original_status = "completed" if has_successor else "running"
    stdout = [{"type": "item.started", "item": {**spawn, "agents_states": {"child": {"status": original_status}}}}]
    if has_successor:
        followup = {**spawn, "id": "item_1", "tool": "send_input"}
        stdout.extend([{"type": "item.started", "item": followup},
                       {"type": "item.completed", "item": {**followup, "status": "completed"}}])
    unavailable = {**spawn, "id": "item_2", "tool": tool, "status": "completed",
                   "agents_states": {"child": {"status": native_status, "message": "Target unavailable"}}}
    stdout.append({"type": "item.completed", "item": unavailable})
    events = await collect_native(tmp_path, stdout_before=stdout)
    updates = [e.subagent for e in events if e.subagent and e.subagent.tool_call_id]
    assert [(u.status, u.stop_reason) for u in updates] == (
        [("completed", None), ("running", None)] if has_successor else [("running", None), expected]
    )
    result, = [e for e in events if e.tool_use_id == "item_2"]
    assert result.content == "Target unavailable" and result.runtime_metadata is None


async def test_unavailable_continuation_cannot_claim_the_old_helper_answer(tmp_path):
    child = "child"
    stdout = []
    for lifecycle, tool, identifier, state in [
        ("item.started", "spawn_agent", "item_0", {}),
        ("item.completed", "spawn_agent", "item_0", {"status": "completed", "message": "First answer"}),
        ("item.started", "send_input", "item_1", {}),
        ("item.completed", "send_input", "item_1", {"status": "not_found"}),
        ("item.completed", "wait", "item_2", {"status": "completed", "message": "First answer"}),
    ]:
        stdout.append({"type": lifecycle, "item": {
            "id": identifier, "type": "collab_tool_call", "tool": tool,
            "status": "completed" if lifecycle == "item.completed" else "in_progress",
            "receiver_thread_ids": [child], "agents_states": {child: state},
        }})
    events = await collect_native(tmp_path, stdout_before=stdout)
    unavailable = next(event for event in events if event.type == "tool_use" and event.tool_name == "subagent:send_input")
    assert not any(event.type == "subagent" and event.subagent.tool_call_id == unavailable.runtime_metadata["tool_call_id"]
                   for event in events)


async def test_verified_spawn_has_an_active_anchor_before_parent_text(native_runtime, monkeypatch, tmp_path):
    manager, session, client, events, helper_seen = native_runtime
    release = tmp_path / "publish-parent-text"
    text = {"type": "item.completed", "item": {"id": "message", "type": "agent_message", "text": "Parent answer"}}
    item = {"id": "spawn", "type": "collab_tool_call", "tool": "spawn_agent", "prompt": "Native helper prompt",
            "receiver_thread_ids": ["child"], "agents_states": {"child": {"status": "running"}}}
    monkeypatch.setattr(get_harness("codex"), "profile", native_profile(
        tmp_path, stdout_before=[{"type": "item.started", "item": item}], resume_path=release,
        stdout_after=[{"type": "item.completed", "item": {**item, "status": "completed"}}, text],
    ))
    receipt = await manager.start_message(session.id, "Show the verified helper while it runs")
    try:
        async with asyncio.timeout(5):
            await helper_seen.wait()
            snapshot = (await client.get(f"/api/sessions/{session.id}")).json()
            helper, = snapshot["subagents"]
            assert helper["status"] == "running"
            saved, = [message for message in snapshot["messages"] if message["type"] == "tool_use"]
            live, = [event for event in events if event.get("type") == "tool_use"]
            assert saved["runtime_metadata"]["tool_call_id"] == live["runtime_metadata"]["tool_call_id"] == helper["tool_call_id"]
    finally:
        release.touch()
        async with asyncio.timeout(5):
            assert (await receipt.wait()).outcome.status == "success"

    reloaded = (await client.get(f"/api/sessions/{session.id}")).json()
    output = [message for message in reloaded["messages"] if message["role"] != "user"
              and message["type"] in {"tool_use", "tool_result", "text"}]
    assert [message["type"] for message in output] == ["tool_use", "tool_result", "text"]
    assert pair_tool_records(output) == {0: 1}
    assert output[-1]["content"] == "Parent answer"


@pytest.mark.parametrize(("reported_status", "expected_status"), [(None, "running"), ("unknown", "unknown")])
async def test_stdout_spawn_patch_only_changes_status_when_reported(
    native_runtime, monkeypatch, tmp_path, reported_status, expected_status,
):
    manager, session, client, events, helper_seen = native_runtime
    child = "child"
    resume = tmp_path / "write-stdout-patch"
    finish = tmp_path / "finish-root"
    item = {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent"}
    patch = {**item, "receiver_thread_ids": [child], "prompt": "Read more context"}
    if reported_status is not None:
        patch["agents_states"] = {child: {"status": reported_status}}
    stdout = [
        {"type": "item.updated", "item": patch},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Patch observed"}},
    ]
    monkeypatch.setattr(get_harness("codex"), "profile", native_profile(
        tmp_path, stdout_before=[{"type": "item.started", "item": {
            **item, "receiver_thread_ids": [child], "agents_states": {child: {"status": "running"}},
        }}], stdout_after=stdout, resume_path=resume, finish_path=finish,
    ))
    receipt = await manager.start_message(session.id, "Keep the confirmed helper status")
    try:
        async with asyncio.timeout(5):
            await helper_seen.wait()
            original, = [e for e in events if e.get("type") == "subagent"]
            assert original["status"] == "running"
            resume.touch()
            while not any(e.get("type") == "assistant_text" and e.get("content") == "Patch observed" for e in events):
                await asyncio.sleep(.01)
            patch_update, = [e for e in events if e.get("type") == "subagent" and e.get("prompt") == patch["prompt"]]
            assert patch_update["status"] == expected_status
            assert patch_update["tool_call_id"] == original["tool_call_id"]
            snapshot = (await client.get(f"/api/sessions/{session.id}")).json()
            helper, = snapshot["subagents"]
            assert (helper["status"], helper["prompt"]) == (expected_status, patch["prompt"])
    finally:
        resume.touch()
        finish.touch()
        async with asyncio.timeout(5):
            assert (await receipt.wait()).outcome.status == "success"


@pytest.mark.parametrize("conflicting_wait", [False, True])
async def test_rejected_wait_cannot_hide_a_later_verified_status(native_runtime, monkeypatch, tmp_path, conflicting_wait):
    manager, session, client, events, _ = native_runtime
    stdout = [
        {"type": "item.started", "item": {"type": "collab_tool_call", "id": raw, "tool": "spawn_agent",
                                        "receiver_thread_ids": [child], "agents_states": {child: {"status": "running"}}}}
        for raw, child in [("item_0", "child-a"), ("item_1", "child-b")]
    ]
    for raw, original_target, state in [("item_2", "child-a", "completed"), ("item_3", "child-b", "not_found")]:
        if original_target == "child-a" and not conflicting_wait:
            continue
        wait = {"type": "collab_tool_call", "id": raw, "tool": "wait"}
        stdout += [
            {"type": "item.started", "item": {**wait, "receiver_thread_ids": [original_target]}},
            {"type": "item.completed", "item": {**wait, "status": "completed", "receiver_thread_ids": ["child-b"],
                "agents_states": {"child-b": {"status": state, "message": state}}}},
        ]
    finish = tmp_path / "finish-root"
    stdout.append({"type": "item.completed", "item": {"type": "agent_message", "text": "Wait outcomes processed"}})
    monkeypatch.setattr(get_harness("codex"), "profile", native_profile(
        tmp_path, stdout_before=stdout, finish_path=finish,
    ))
    receipt = await manager.start_message(session.id, "Show the verified wait outcomes")
    try:
        async with asyncio.timeout(5):
            while not any(e.get("type") == "assistant_text" and e.get("content") == "Wait outcomes processed" for e in events):
                await asyncio.sleep(.01)
            snapshot = (await client.get(f"/api/sessions/{session.id}")).json()
            child, = [item for item in snapshot["subagents"] if item["task_id"] == "child-b"]
            assert (child["status"], child["stop_reason"]) == ("unknown", "native_not_found")
            assert [(e["status"], e["stop_reason"]) for e in events if e.get("type") == "subagent"
                    and e.get("tool_call_id") == child["tool_call_id"]][-1] == ("unknown", "native_not_found")
            assert [row["content"] for row in snapshot["messages"] if row["type"] == "tool_result"] == (
                ["completed", "not_found"] if conflicting_wait else ["not_found"]
            )
    finally:
        finish.touch()
        async with asyncio.timeout(5):
            assert (await receipt.wait()).outcome.status == "success"


async def test_two_stdout_spawns_claiming_one_child_do_not_share_identity(tmp_path):
    child = "child"
    stdout = [
        {"type": phase, "item": {"id": raw_id, "type": "collab_tool_call", "tool": "spawn_agent",
            "status": "completed" if phase == "item.completed" else "in_progress",
            "receiver_thread_ids": [child], "agents_states": {child: {"status": status, "message": answer}}}}
        for raw_id, status, answer in [("item_0", "running", ""), ("item_1", "completed", "Conflicting child answer")]
        for phase in ("item.started", "item.completed")
    ]
    events = await collect_native(tmp_path, stdout_before=stdout)
    calls = {event.tool_use_id: event.runtime_metadata["tool_call_id"] for event in events if event.type == "tool_use"}
    assert calls["item_1"] != calls["item_0"]
    assert any(event.type == "tool_result" and event.content == "Conflicting child answer"
               and event.runtime_metadata["tool_call_id"] == calls["item_1"] for event in events)
    assert not any(event.subagent and event.subagent.tool_call_id == calls["item_0"]
                   and event.subagent.status == "completed" for event in events)


@pytest.mark.parametrize("bad_state", [{"status": []}, {"status": {}}, {"status": "future_status"}, []])
async def test_incompatible_child_state_cannot_claim_a_continuation_or_crash_the_reader(tmp_path, caplog, bad_state):
    child = "child"
    stdout = [
        {"type": "item.started", "item": {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent"}},
        {"type": "item.completed", "item": {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent",
            "status": "completed", "receiver_thread_ids": [child], "agents_states": {child: {"status": "completed"}}}},
        {"type": "item.started", "item": {"id": "item_1", "type": "collab_tool_call", "tool": "send_input"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "collab_tool_call", "tool": "send_input",
            "status": "completed", "receiver_thread_ids": [child], "agents_states": {child: bad_state}}},
    ]
    events = await collect_native(tmp_path, stdout_before=stdout)
    continuation = next(event for event in events if event.type == "tool_use" and event.tool_name == "subagent:send_input")
    assert not any(event.type == "subagent" and event.subagent.tool_call_id == continuation.runtime_metadata["tool_call_id"]
                   for event in events)
    assert events[-1].type == "result" and not events[-1].is_error
    assert "event parse crashed" not in caplog.text
