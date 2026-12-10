"""Missing Codex stdout observations, through the real HarnessRun boundary."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from server.harness import get_harness
from server.harness.codex import CODEX_WEB_LEAF as CODEX
from server.harness.codex_activity import CodexActivityObserver
from server.harness.run import HarnessRun
from server.tool_pairs import pair_tool_records
from tests.test_native_subagent_retirement import native_runtime as native_runtime

FIXTURE = Path(__file__).parent / "fixtures" / "codex-native-observations-0.162.1.json"


def native_profile(tmp_path, records, *, stdout_before=(), stdout_after=(), resume_path=None,
                   publish_path=None, finish_path=None, terminal=True):
    thread = records[0]["payload"]["id"]
    turn = records[1]["payload"]["turn_id"]
    home = tmp_path / "codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    script = tmp_path / "cli.py"
    script.write_text(
        "import json,sys,time\n"
        "from datetime import datetime,UTC\n"
        "from pathlib import Path\n"
        f"records=json.loads({json.dumps(json.dumps(records))})\n"
        "base=int(time.time()*1000)+50\n"
        "for index,record in enumerate(records):\n"
        "    record['timestamp']=datetime.fromtimestamp((base+index)/1000,UTC).isoformat()\n"
        "    payload=record.get('payload',{})\n"
        "    if payload.get('type')=='item_completed':\n"
        "        payload['started_at_ms']=payload['completed_at_ms']=base+index\n"
        f"print('2026-10-14T08:00:00Z INFO codex_exec: Sent prompt with event ID: {turn}',file=sys.stderr,flush=True)\n"
        f"print({json.dumps(json.dumps({'type': 'thread.started', 'thread_id': thread}))},flush=True)\n"
        + "".join(f"print({json.dumps(json.dumps(record))},flush=True)\n" for record in stdout_before)
        + (f"while not Path({str(publish_path)!r}).exists(): time.sleep(.005)\n" if publish_path else "")
        +
        f"Path({str(sessions / ('rollout-' + thread + '.jsonl'))!r}).write_text(''.join(json.dumps(record)+'\\n' for record in records))\n"
        + (f"while not Path({str(resume_path)!r}).exists(): time.sleep(.005)\n" if resume_path else "")
        + "".join(f"print({json.dumps(json.dumps(record))},flush=True)\n" for record in stdout_after)
        + (f"while not Path({str(finish_path)!r}).exists(): time.sleep(.005)\n" if finish_path else "")
        + ("print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n" if terminal else "")
    )

    def argv(context):
        return [sys.executable, "-u", str(script)], {
            "cwd": context.working_dir, "env": {**os.environ, "CODEX_HOME": str(home)},
        }

    return replace(CODEX, build_turn_argv=argv, activity_observer=CodexActivityObserver)


async def collect_native(tmp_path, records, *, on_event=None, bind_tools=True, **options):
    run = HarnessRun(native_profile(tmp_path, records, **options))
    if bind_tools:
        run.bind_tool_context("request", "attempt")
    run.bind_activity(lambda timestamp: None)
    try:
        events = []
        async with asyncio.timeout(5):
            await run.start("collect both helper rounds", str(tmp_path))
            async for event in run.stream():
                events.append(event)
                if on_event is not None:
                    on_event(event)
    finally:
        await run.stop()
    return events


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


async def test_native_helpers_complete_at_parent_terminal_even_without_stdout_tool_items(tmp_path):
    events = await collect_native(tmp_path, json.loads(FIXTURE.read_text())["records"])
    calls = [event for event in events if event.type == "tool_use"]
    assert [event.tool_name for event in calls] == ["subagent:spawn_agent", "subagent:followup_task"]
    assert all(event.runtime_metadata["attempt_id"] == "attempt" for event in calls)
    completions = [event for event in events if event.type == "subagent" and event.subagent.status == "completed"]
    assert len(completions) == 2
    assert [event.subagent.tool_call_id for event in completions] == [
        event.runtime_metadata["tool_call_id"] for event in calls
    ]
    assert completions[0].subagent.tool_call_id != completions[1].subagent.tool_call_id
    assert completions[0].subagent.task_id == completions[1].subagent.task_id
    assert all(event.subagent.summary == "" for event in completions)
    assert events[-1].type == "result"


async def test_overlapping_followup_is_unconfirmed_instead_of_borrowing_a_child_completion(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"]
    records = records[:4] + records[6:8] + records[4:6] + records[8:]
    events = await collect_native(tmp_path, records)
    calls = [event for event in events if event.type == "tool_use"]
    updates = [event.subagent for event in events if event.type == "subagent"]
    assert len(calls) == 2
    assert [update.status for update in updates] == ["running", "unknown"]
    assert updates[-1].stop_reason == "overlapping_execution"
    assert updates[-1].tool_call_id == calls[-1].runtime_metadata["tool_call_id"]


async def test_message_to_a_completed_helper_does_not_invent_a_new_execution(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"]
    records[6]["payload"]["name"] = "send_message"
    events = await collect_native(tmp_path, records)
    assert [event.tool_name for event in events if event.type == "tool_use"] == [
        "subagent:spawn_agent", "subagent:send_message",
    ]
    updates = [event.subagent for event in events if event.type == "subagent"]
    assert [update.status for update in updates] == ["running", "completed"]
    assert len({update.tool_call_id for update in updates}) == 1


async def test_explicit_helper_interrupt_is_not_overwritten_by_a_later_completion(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"]
    records[6]["payload"]["name"] = "interrupt_agent"
    records[7]["payload"]["item"]["kind"] = "interrupted"
    events = await collect_native(tmp_path, records[:4] + records[6:8] + records[4:6] + records[8:])
    updates = [event.subagent for event in events if event.type == "subagent"]
    assert [update.status for update in updates] == ["running", "interrupted"]
    assert updates[-1].stop_reason == "native_interrupted"
    assert updates[-1].tool_call_id == updates[0].tool_call_id


async def test_cleanup_interrupt_cannot_rewrite_a_confirmed_helper_completion(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"]
    records[6]["payload"]["name"] = "interrupt_agent"
    records[7]["payload"]["item"]["kind"] = "interrupted"
    events = await collect_native(tmp_path, records)
    updates = [event.subagent for event in events if event.type == "subagent"]
    assert [update.status for update in updates] == ["running", "completed"]
    assert any(event.tool_name == "subagent:interrupt_agent" for event in events)


@pytest.mark.parametrize("old_completion_is_late", [False, True])
async def test_rollout_followup_after_interrupt_needs_a_confirmed_child_turn_boundary(tmp_path, old_completion_is_late):
    records = json.loads(FIXTURE.read_text())["records"]
    interrupt = json.loads(json.dumps(records[6:8]))
    identifier = "interrupt-original"
    interrupt[0]["payload"].update(name="interrupt_agent", call_id=identifier)
    interrupt[1]["payload"]["item"].update(id=identifier, kind="interrupted")
    remaining = records[6:8] + records[4:6] if old_completion_is_late else records[4:6] + records[6:]
    events = await collect_native(tmp_path, records[:4] + interrupt + remaining)
    calls = {event.tool_name: event.runtime_metadata["tool_call_id"] for event in events if event.type == "tool_use"}
    successor = calls["subagent:followup_task"]
    assert [(event.subagent.tool_call_id, event.subagent.status) for event in events if event.subagent] == [
        (calls["subagent:spawn_agent"], "running"), (calls["subagent:spawn_agent"], "interrupted"),
        (successor, "running"),
    ] + ([] if old_completion_is_late else [(successor, "completed")])


async def test_rollout_followup_after_stdout_successor_gets_its_own_card(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    stdout = [
        {"type": lifecycle, "item": {
            "id": identifier, "type": "collab_tool_call", "tool": tool, "status": "completed",
            "receiver_thread_ids": [child], "agents_states": {child: {"status": state, "message": message}},
        }}
        for lifecycle, tool, identifier, state, message in [
            ("item.started", "spawn_agent", "item_0", "running", ""),
            ("item.completed", "spawn_agent", "item_0", "completed", "Original answer"),
            ("item.started", "send_input", "item_1", "running", ""),
            ("item.completed", "send_input", "item_1", "running", ""),
            ("item.started", "wait", "item_2", "running", ""),
            ("item.completed", "wait", "item_2", "completed", "Stdout successor answer"),
        ]
    ]
    publish = tmp_path / "stdout-finished"
    run = HarnessRun(native_profile(tmp_path, records, stdout_before=stdout, publish_path=publish))
    run.bind_tool_context("request", "attempt")
    run.bind_activity(lambda timestamp: None)
    events = []
    try:
        async with asyncio.timeout(5):
            await run.start("Keep each successor's own work", str(tmp_path))
            async for event in run.stream():
                events.append(event)
                if event.subagent and event.subagent.summary == "Stdout successor answer":
                    publish.touch()
    finally:
        await run.stop()
    call = next(event for event in events if event.tool_name == "subagent:followup_task")
    assert [event.subagent.status for event in events if event.subagent
            and event.subagent.tool_call_id == call.runtime_metadata["tool_call_id"]] == ["running"]


@pytest.mark.parametrize("rollout_order", ["before", "between", "successor between"])
async def test_stdout_continuation_uses_later_original_rollout_evidence(tmp_path, rollout_order):
    records = json.loads(FIXTURE.read_text())["records"][:8 if rollout_order == "successor between" else 6]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    followup = {"id": "item_0", "type": "collab_tool_call", "tool": "send_input", "receiver_thread_ids": [child]}
    wait = {"id": "item_1", "type": "collab_tool_call", "tool": "wait", "receiver_thread_ids": [child]}
    started = {"type": "item.started", "item": followup}
    finished = {"type": "item.completed", "item": {**followup, "status": "completed"}}
    marker = {"type": "item.completed", "item": {"type": "agent_message", "text": "Continuation captured"}}
    publish = tmp_path / "publish-rollout"
    resume = tmp_path / "finish-continuation"

    def unblock(event):
        if event.content == "Continuation captured":
            publish.touch()
        if event.subagent and (
            (event.subagent.status == "completed" and rollout_order != "successor between")
            or event.subagent.tool_use_id == records[-2]["payload"].get("call_id") and rollout_order == "successor between"
        ):
            resume.touch()

    before = [] if rollout_order == "before" else [started, marker]
    after = [started] if rollout_order == "before" else []
    after.append(finished)
    if rollout_order != "successor between":
        after.extend([
            {"type": "item.started", "item": wait},
            {"type": "item.completed", "item": {**wait, "status": "completed",
                "agents_states": {child: {"status": "completed", "message": "Successor answer"}}}},
        ])
    events = await collect_native(tmp_path, records, stdout_before=before, stdout_after=after,
        publish_path=publish if before else None, resume_path=resume, on_event=unblock)
    calls = {e.tool_name: e.runtime_metadata["tool_call_id"] for e in events if e.type == "tool_use"}
    original = [e.subagent for e in events if e.subagent and e.subagent.tool_call_id == calls["subagent:spawn_agent"]]
    assert [(u.status, u.summary) for u in original] == [("running", ""), ("completed", "")]
    successor = [e.subagent for e in events if e.subagent and e.subagent.tool_call_id == calls["subagent:send_input"]]
    if rollout_order == "successor between":
        assert successor == []
        assert [e.subagent.status for e in events if e.subagent
                and e.subagent.tool_call_id == calls["subagent:followup_task"]] == ["running"]
    else:
        assert [(u.status, u.summary) for u in successor] == [("running", ""), ("completed", "Successor answer")]


async def test_stdout_spawn_and_verified_native_metadata_share_one_child_call(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    stdout = [
        {"type": "item.started", "item": {"type": "collab_tool_call", "tool": "spawn_agent", "id": "item_0"}},
        {"type": "item.completed", "item": {"type": "collab_tool_call", "tool": "spawn_agent", "id": "item_0",
            "status": "completed", "receiver_thread_ids": [child], "agents_states": {child: {"status": "running"}}}},
    ]
    events = await collect_native(tmp_path, records, stdout_before=stdout)
    calls = [event for event in events if event.type == "tool_use"]
    assert [event.tool_use_id for event in calls] == ["item_0", records[6]["payload"]["call_id"]]
    updates = [event.subagent for event in events if event.type == "subagent"]
    assert [update.status for update in updates] == ["running", "completed", "running", "completed"]
    assert updates[0].tool_call_id == updates[1].tool_call_id == calls[0].runtime_metadata["tool_call_id"]


@pytest.mark.parametrize("stdout_result", ["missing", "late", "updated", "updated then late", "same raw ID"])
async def test_rollout_spawn_pair_requires_a_complete_stdout_pair_before_it_can_be_omitted(tmp_path, stdout_result):
    records = json.loads(FIXTURE.read_text())["records"][:6]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    rollout_id = records[2]["payload"]["call_id"]
    raw_id = rollout_id if stdout_result == "same raw ID" else "item_0"
    item = {"id": raw_id, "type": "collab_tool_call", "tool": "spawn_agent"}
    target = {"receiver_thread_ids": [child]}
    completed = {"type": "item.completed", "item": {**item, **target, "status": "completed",
                 "agents_states": {child: {"status": "completed", "message": "Stdout answer"}}}}
    child_on_update = stdout_result in {"updated", "updated then late"}
    complete_before_rollout = stdout_result == "updated"
    complete_after_rollout = stdout_result in {"late", "updated then late", "same raw ID"}
    stdout = [{"type": "item.started", "item": item if child_on_update else {**item, **target}}]
    if child_on_update:
        stdout.append({"type": "item.updated", "item": {**item, **target}})
    if complete_before_rollout:
        stdout.append(completed)
    stdout.append({"type": "item.completed", "item": {"type": "agent_message", "text": "Stdout marker"}})
    publish = tmp_path / "stdout-prefix-seen"
    release = tmp_path / "rollout-completion-seen"

    def unblock(event):
        if event.type == "text" and event.content == "Stdout marker":
            publish.touch()
        if event.subagent and event.subagent.status == "completed":
            release.touch()

    events = await collect_native(tmp_path, records, stdout_before=stdout, publish_path=publish,
        stdout_after=[completed] if complete_after_rollout else [],
        resume_path=release if complete_after_rollout else None, on_event=unblock)
    calls = [event for event in events if event.type == "tool_use"]
    call_id, = {event.runtime_metadata["tool_call_id"] for event in calls}
    assert calls[0].tool_use_id == raw_id
    assert len(calls) == (1 if complete_before_rollout else 2)
    if not complete_before_rollout:
        assert calls[1].tool_use_id != raw_id
    results = [event for event in events if event.type == "tool_result"]
    assert [event.content for event in results] == (
        ([] if complete_before_rollout else ["Started /root/wire_probe"])
        + (["Stdout answer"] if stdout_result != "missing" else [])
    )
    assert all(event.runtime_metadata["tool_call_id"] == call_id for event in results)
    if complete_after_rollout:
        rows = [vars(event) for event in events]
        assert {rows[start]["tool_use_id"]: rows[end]["content"] for start, end in pair_tool_records(rows).items()} == {
            calls[0].tool_use_id: "Stdout answer", calls[1].tool_use_id: "Started /root/wire_probe",
        }
    if not complete_before_rollout:
        assert [event.subagent.status for event in events if event.subagent][:3] == ["unknown", "running", "completed"]


@pytest.mark.parametrize("successor_exists", [False, True])
async def test_stdout_result_only_refines_the_original_rollout_card(tmp_path, successor_exists):
    records = json.loads(FIXTURE.read_text())["records"][:8 if successor_exists else 4]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    completed = {"type": "item.completed", "item": {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent",
        "status": "completed", "receiver_thread_ids": [child],
        "agents_states": {child: {"status": "completed", "message": "Late original answer"}}}}
    release = tmp_path / "rollout-captured"
    newest = records[6 if successor_exists else 2]["payload"]["call_id"]

    def unblock(event):
        if event.subagent and event.subagent.tool_use_id == newest:
            release.touch()

    events = await collect_native(tmp_path, records, stdout_after=[completed], resume_path=release, on_event=unblock)
    calls = [event for event in events if event.type == "tool_use"]
    assert [event.tool_name for event in calls] == ["subagent:spawn_agent"] + (["subagent:followup_task"] if successor_exists else [])
    original = calls[0].runtime_metadata["tool_call_id"]
    result, = [event for event in events if event.type == "tool_result" and event.tool_use_id == "item_0"]
    assert result.content == "Late original answer"
    assert result.runtime_metadata["tool_call_id"] == original
    assert any(event.subagent and event.subagent.tool_call_id == original
               and (event.subagent.status, event.subagent.summary) == ("completed", "Late original answer") for event in events)
    if successor_exists:
        successor = calls[1].runtime_metadata["tool_call_id"]
        assert [event.subagent.status for event in events if event.subagent and event.subagent.tool_call_id == successor] == ["running"]


async def test_stdout_result_only_before_the_first_spawn_evidence_remains_readable(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"][:4]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    completed = {"type": "item.completed", "item": {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent",
        "status": "completed", "receiver_thread_ids": [child],
        "agents_states": {child: {"status": "completed", "message": "Unbound answer"}}}}
    marker = {"type": "item.completed", "item": {"type": "agent_message", "text": "Stdout marker"}}
    release = tmp_path / "publish-rollout"
    events = await collect_native(tmp_path, records, stdout_before=[completed, marker], publish_path=release,
        on_event=lambda event: release.touch() if event.content == "Stdout marker" else None)
    result, = [event for event in events if event.type == "tool_result" and event.tool_use_id == "item_0"]
    assert result.content == "Unbound answer" and result.runtime_metadata is None
    call, = [event for event in events if event.type == "tool_use"]
    assert [(e.subagent.status, e.subagent.summary) for e in events if e.subagent
            and e.subagent.tool_call_id == call.runtime_metadata["tool_call_id"]] == [("running", "")]


async def test_wait_cannot_claim_a_child_that_conflicted_with_the_spawn_start(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"][:2]
    item = {"type": "collab_tool_call", "id": "item_0", "tool": "spawn_agent"}
    stdout = [
        {"type": "item.started", "item": {**item, "receiver_thread_ids": ["child-a"],
                                         "agents_states": {"child-a": {"status": "running"}}}},
        {"type": "item.completed", "item": {**item, "status": "completed", "receiver_thread_ids": ["child-b"]}},
        {"type": "item.completed", "item": {**item, "id": "item_1", "tool": "wait", "status": "completed",
            "receiver_thread_ids": ["child-b"], "agents_states": {"child-b": {"status": "completed", "message": "Answer B"}}}},
    ]
    events = await collect_native(tmp_path, records, stdout_before=stdout)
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
    records = json.loads(FIXTURE.read_text())["records"][:2]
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
    events = await collect_native(tmp_path, records, stdout_before=stdout)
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
    records = json.loads(FIXTURE.read_text())["records"][:2]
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
        tmp_path, records, stdout_before=stdout, finish_path=finish,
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
    records = json.loads(FIXTURE.read_text())["records"][:2]
    item = {"type": "collab_tool_call", "id": "item_0", "tool": "spawn_agent"}
    events = await collect_native(tmp_path, records, stdout_before=[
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
    records = json.loads(FIXTURE.read_text())["records"][:2]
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
    events = await collect_native(tmp_path, records, stdout_before=stdout)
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
    records = json.loads(FIXTURE.read_text())["records"][:2]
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
    events = await collect_native(tmp_path, records, stdout_before=stdout)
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
    records = json.loads(FIXTURE.read_text())["records"][:2]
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
    events = await collect_native(tmp_path, records, bind_tools=bind_tools, stdout_before=stdout)
    updates = [e.subagent for e in events if e.subagent]
    original_updates = [("running", "")] if tool == "wait" else []
    assert [(u.status, u.summary) for u in updates] == original_updates + [("running", "First output")]
    assert bool(updates[0].tool_call_id) == bind_tools
    original_output = ["spawn_agent"] if tool == "wait" else []
    assert [e.content for e in events if e.type == "tool_result"] == original_output + ["First output", "Replay output"]


async def test_late_stdout_spawn_result_updates_only_its_original_child_card(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"][:8]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    item = {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent", "receiver_thread_ids": [child]}
    started = {"type": "item.started", "item": {**item, "agents_states": {child: {"status": "running"}}}}
    completed = {"type": "item.completed", "item": {**item, "status": "completed",
        "agents_states": {child: {"status": "completed", "message": "Original spawn answer"}}}}
    publish = tmp_path / "stdout-started"
    release = tmp_path / "rollout-successor-started"
    profile = native_profile(tmp_path, records, stdout_before=[started], publish_path=publish,
                             stdout_after=[completed], resume_path=release)
    run = HarnessRun(profile)
    run.bind_tool_context("request", "attempt")
    run.bind_activity(lambda timestamp: None)
    events = []
    try:
        async with asyncio.timeout(5):
            await run.start("Keep a late spawn answer on its original card", str(tmp_path))
            async for event in run.stream():
                events.append(event)
                if event.subagent and event.subagent.tool_use_id == "item_0":
                    publish.touch()
                if event.subagent and event.subagent.tool_use_id == records[6]["payload"]["call_id"]:
                    release.touch()
    finally:
        await run.stop()

    calls = {event.tool_name: event.runtime_metadata["tool_call_id"] for event in events if event.type == "tool_use"}
    original = calls["subagent:spawn_agent"]
    successor = calls["subagent:followup_task"]
    assert [(event.subagent.status, event.subagent.summary) for event in events if event.subagent
            and event.subagent.tool_call_id == successor] == [("running", "")]
    assert any(event.subagent and event.subagent.tool_call_id == original
               and event.subagent.status == "completed" and event.subagent.summary == "Original spawn answer"
               for event in events)


@pytest.mark.parametrize(("rollout_first", "new_terminal", "child_at_start"), [
    (False, False, True), (False, True, True), (False, True, False), (True, True, True), (True, True, False),
])
async def test_rollout_completion_cannot_finish_a_later_stdout_work_round(
    tmp_path, rollout_first, new_terminal, child_at_start,
):
    records = json.loads(FIXTURE.read_text())["records"]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    stdout = []
    for lifecycle, tool, identifier, state in [
        ("item.started", "spawn_agent", "item_0", {}),
        ("item.completed", "spawn_agent", "item_0", {"status": "completed", "message": "Spawn output from stdout"}),
        ("item.started", "wait", "item_1", {}),
        ("item.completed", "wait", "item_1", {"status": "completed", "message": "First answer"}),
        ("item.started", "send_input", "item_2", {}),
        ("item.completed", "send_input", "item_2", {"status": "running"}),
        ("item.started", "wait", "item_3", {}),
        ("item.completed", "wait", "item_3", {"status": "completed", "message": "Second answer"}),
    ]:
        stdout.append({"type": lifecycle, "item": {
            "id": identifier, "type": "collab_tool_call", "tool": tool,
            "prompt": "Spawn prompt from stdout" if tool == "spawn_agent" else None,
            "status": "completed" if lifecycle == "item.completed" else "in_progress",
            "receiver_thread_ids": [child], "agents_states": {child: state},
        }})
    if not child_at_start:
        stdout[0]["item"].update(receiver_thread_ids=[], agents_states={})
    ready = tmp_path / "read-first-round"
    if not new_terminal:
        del stdout[-2:]
    options = {"stdout_after": stdout, "resume_path": ready} if rollout_first else {"stdout_before": stdout}
    run = HarnessRun(native_profile(tmp_path, records[:6], **options))
    run.bind_tool_context("request", "attempt")
    run.bind_activity(lambda timestamp: None)
    events = []
    try:
        async with asyncio.timeout(5):
            await run.start("Verify the second round", str(tmp_path))
            async for event in run.stream():
                events.append(event)
                if rollout_first and event.subagent and event.subagent.status == "completed":
                    ready.touch()
    finally:
        await run.stop()
    continuation = next(event for event in events if event.tool_name == "subagent:send_input")
    updates = [event.subagent for event in events if event.subagent
               and event.subagent.tool_call_id == continuation.runtime_metadata["tool_call_id"]]
    expected = [("running", ""), ("completed", "Second answer")] if new_terminal else [("running", "")]
    assert [(update.status, update.summary) for update in updates] == expected
    spawn_calls = [event for event in events if event.type == "tool_use" and event.tool_name == "subagent:spawn_agent"]
    stdout_call, = [event for event in spawn_calls if event.tool_use_id == "item_0"]
    assert len(spawn_calls) == (2 if rollout_first else 1)
    assert stdout_call.tool_input["prompt"] == "Spawn prompt from stdout"
    stdout_result, = [event for event in events if event.type == "tool_result" and event.tool_use_id == "item_0"]
    assert stdout_result.content == "Spawn output from stdout"
    assert stdout_result.runtime_metadata["tool_call_id"] == stdout_call.runtime_metadata["tool_call_id"]
    original = spawn_calls[0].runtime_metadata["tool_call_id"]
    assert (original == stdout_call.runtime_metadata["tool_call_id"]) == (not rollout_first or child_at_start)
    assert any(event.subagent and event.subagent.tool_call_id == original
               and event.subagent.summary == "Spawn output from stdout"
               and event.subagent.prompt == "Spawn prompt from stdout" for event in events)


async def test_process_eof_without_a_result_still_reports_observed_helpers(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"][:4]
    events = await collect_native(tmp_path, records, terminal=False)
    updates = [event.subagent for event in events if event.type == "subagent"]
    assert len(updates) == 1 and updates[0].status == "running"
    assert updates[0].tool_call_id
    assert not any(event.type == "result" for event in events)


@pytest.mark.parametrize("terminal", [True, False])
async def test_spawn_without_a_child_identity_keeps_its_original_order(tmp_path, terminal):
    records = json.loads(FIXTURE.read_text())["records"][:2]
    start = {"type": "item.started", "item": {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent"}}
    parent = {"type": "item.completed", "item": {"id": "message", "type": "agent_message", "text": "Parent answer"}}
    events = await collect_native(tmp_path, records, stdout_before=[start, parent], terminal=terminal)
    assert [event.tool_use_id for event in events if event.type == "tool_use"] == ["item_0"]
    assert [event.type for event in events if event.type in {"tool_use", "text"}] == ["tool_use", "text"]
    assert not any(event.subagent for event in events)


async def test_stdout_explicit_continuation_preserves_the_previous_helper_card(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"]
    child = records[3]["payload"]["item"]["agent_thread_id"]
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
    events = await collect_native(tmp_path, records[:2], stdout_before=stdout)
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
    records = json.loads(FIXTURE.read_text())["records"]
    child = records[3]["payload"]["item"]["agent_thread_id"]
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
    events = await collect_native(tmp_path, records[:2], stdout_before=stdout)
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
    records = json.loads(FIXTURE.read_text())["records"][:2]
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
    events = await collect_native(tmp_path, records, stdout_before=stdout)
    updates = [e.subagent for e in events if e.subagent and e.subagent.tool_call_id]
    assert [(u.status, u.stop_reason) for u in updates] == (
        [("completed", None), ("running", None)] if has_successor else [("running", None), expected]
    )
    result, = [e for e in events if e.tool_use_id == "item_2"]
    assert result.content == "Target unavailable" and result.runtime_metadata is None


async def test_unavailable_continuation_cannot_claim_the_old_helper_answer(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"]
    child = records[3]["payload"]["item"]["agent_thread_id"]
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
    events = await collect_native(tmp_path, records[:2], stdout_before=stdout)
    unavailable = next(event for event in events if event.type == "tool_use" and event.tool_name == "subagent:send_input")
    assert not any(event.type == "subagent" and event.subagent.tool_call_id == unavailable.runtime_metadata["tool_call_id"]
                   for event in events)


async def test_native_metadata_cards_and_readable_tools_agree_in_live_and_rest_views(native_runtime, monkeypatch, tmp_path):
    manager, session, client, events, _ = native_runtime
    records = json.loads(FIXTURE.read_text())["records"]
    monkeypatch.setattr(get_harness("codex"), "profile", native_profile(tmp_path, records))
    receipt = await manager.start_message(session.id, "Collect both native helper rounds")
    completion = await receipt.wait()
    assert completion.outcome.status == "success"
    response = await client.get(f"/api/sessions/{session.id}")
    assert response.status_code == 200
    snapshot = response.json()
    helpers = snapshot["subagents"]
    assert [helper["status"] for helper in helpers] == ["completed", "completed"]
    assert len({helper["task_id"] for helper in helpers}) == 1
    calls = [message for message in snapshot["messages"] if message["type"] == "tool_use"]
    assert [message["tool_name"] for message in calls] == ["subagent:spawn_agent", "subagent:followup_task"]
    assert [helper["tool_call_id"] for helper in helpers] == [message["runtime_metadata"]["tool_call_id"] for message in calls]
    live = [event for event in events if event.get("type") == "subagent" and event.get("status") == "completed"]
    assert [event["tool_call_id"] for event in live] == [helper["tool_call_id"] for helper in helpers]
    results = [message["content"] for message in snapshot["messages"] if message["type"] == "tool_result"]
    assert results == ["Started /root/wire_probe", "Accepted /root/wire_probe"]
    assert all(not helper["summary"] and not helper["prompt"] for helper in helpers)
    assert "[redacted]" not in json.dumps(snapshot)
    assert "Sent prompt with event ID:" not in json.dumps(snapshot)


@pytest.mark.parametrize("stdout_update_first", [False, True])
async def test_verified_spawn_has_an_active_anchor_before_parent_text(
    native_runtime, monkeypatch, tmp_path, stdout_update_first,
):
    manager, session, client, events, helper_seen = native_runtime
    records = json.loads(FIXTURE.read_text())["records"][:4]
    release = tmp_path / "publish-parent-text"
    publish = tmp_path / "publish-rollout" if stdout_update_first else None
    text = {"type": "item.completed", "item": {"id": "message", "type": "agent_message", "text": "Parent answer"}}
    before = []
    if stdout_update_first:
        raw = records[2]["payload"]["call_id"]
        child = records[3]["payload"]["item"]["agent_thread_id"]
        item = {"id": raw, "type": "collab_tool_call", "tool": "spawn_agent", "prompt": "Native helper prompt"}
        before = [{"type": "item.started", "item": item},
                  {"type": "item.updated", "item": {**item, "receiver_thread_ids": [child]}}]
    monkeypatch.setattr(get_harness("codex"), "profile", native_profile(
        tmp_path, records, stdout_before=before, stdout_after=[text], publish_path=publish, resume_path=release,
    ))
    receipt = await manager.start_message(session.id, "Show the verified helper while it runs")
    try:
        async with asyncio.timeout(5):
            await helper_seen.wait()
            if publish is not None:
                publish.touch()
            while not any(event.get("type") == "subagent" and event.get("status") == "running" for event in events):
                await asyncio.sleep(.01)
            snapshot = (await client.get(f"/api/sessions/{session.id}")).json()
            helper, = snapshot["subagents"]
            assert helper["status"] == "running"
            calls = [message for message in snapshot["messages"] if message["type"] == "tool_use"]
            live_calls = [event for event in events if event.get("type") == "tool_use"]
            assert len(calls) == len(live_calls) == (2 if stdout_update_first else 1)
            assert {call["runtime_metadata"]["tool_call_id"] for call in calls + live_calls} == {helper["tool_call_id"]}
    finally:
        release.touch()
        async with asyncio.timeout(5):
            completion = await receipt.wait()
    assert completion.outcome.status == "success"

    reloaded = (await client.get(f"/api/sessions/{session.id}")).json()
    output = [message for message in reloaded["messages"] if message["role"] != "user"
              and message["type"] in {"tool_use", "tool_result", "text"}]
    assert [message["type"] for message in output] == ["tool_use"] * len(calls) + ["tool_result", "text"]
    assert pair_tool_records(output) == {len(calls) - 1: len(calls)}
    assert output[-1]["content"] == "Parent answer"


@pytest.mark.parametrize(("reported_status", "expected_status"), [(None, "running"), ("unknown", "unknown")])
async def test_stdout_spawn_patch_only_changes_status_when_reported(
    native_runtime, monkeypatch, tmp_path, reported_status, expected_status,
):
    manager, session, client, events, helper_seen = native_runtime
    records = json.loads(FIXTURE.read_text())["records"][:4]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    resume = tmp_path / "write-stdout-patch"
    finish = tmp_path / "finish-root"
    item = {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent"}
    patch = {**item, "receiver_thread_ids": [child], "prompt": "Read more context"}
    if reported_status is not None:
        patch["agents_states"] = {child: {"status": reported_status}}
    stdout = [
        {"type": "item.started", "item": item},
        {"type": "item.updated", "item": patch},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Patch observed"}},
    ]
    monkeypatch.setattr(get_harness("codex"), "profile", native_profile(
        tmp_path, records, stdout_after=stdout, resume_path=resume, finish_path=finish,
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
    records = json.loads(FIXTURE.read_text())["records"][:2]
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
        tmp_path, records, stdout_before=stdout, finish_path=finish,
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


async def test_two_stdout_spawns_claiming_one_rollout_child_do_not_share_identity(tmp_path):
    records = json.loads(FIXTURE.read_text())["records"][:4]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    stdout = [
        {"type": phase, "item": {"id": raw_id, "type": "collab_tool_call", "tool": "spawn_agent",
            "status": "completed" if phase == "item.completed" else "in_progress",
            "receiver_thread_ids": [child], "agents_states": {child: {"status": status, "message": answer}}}}
        for raw_id, status, answer in [("item_0", "running", ""), ("item_1", "completed", "Conflicting child answer")]
        for phase in ("item.started", "item.completed")
    ]
    release = tmp_path / "rollout-anchored"
    run = HarnessRun(native_profile(tmp_path, records, stdout_after=stdout, resume_path=release))
    run.bind_tool_context("request", "attempt")
    run.bind_activity(lambda timestamp: None)
    events = []
    try:
        async with asyncio.timeout(5):
            await run.start("Keep conflicting calls separate", str(tmp_path))
            async for event in run.stream():
                events.append(event)
                if event.subagent:
                    release.touch()
    finally:
        await run.stop()

    calls = {event.tool_use_id: event.runtime_metadata["tool_call_id"] for event in events if event.type == "tool_use"}
    assert calls["item_0"] == calls[records[2]["payload"]["call_id"]]
    assert calls["item_1"] != calls["item_0"]
    assert any(event.type == "tool_result" and event.content == "Conflicting child answer"
               and event.runtime_metadata["tool_call_id"] == calls["item_1"] for event in events)
    assert not any(event.subagent and event.subagent.tool_call_id == calls["item_0"]
                   and event.subagent.status == "completed" for event in events)


@pytest.mark.parametrize(("rollout_first", "child_at_start", "same_raw_id"), [
    (False, False, False), (False, True, False), (True, False, False), (True, True, False), (True, True, True),
])
async def test_mixed_spawn_preserves_original_identity_and_stdout_details(
    native_runtime, monkeypatch, tmp_path, rollout_first, child_at_start, same_raw_id,
):
    manager, session, client, events, helper_seen = native_runtime
    records = json.loads(FIXTURE.read_text())["records"][:6]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    stdout_raw = records[2]["payload"]["call_id"] if same_raw_id else "item_0"
    item = {"id": stdout_raw, "type": "collab_tool_call", "tool": "spawn_agent", "prompt": "Read the original file"}
    if child_at_start:
        item["receiver_thread_ids"] = [child]
    stdout = [
        {"type": "item.started", "item": item},
        {"type": "item.completed", "item": {**item, "status": "completed", "receiver_thread_ids": [child],
            "agents_states": {child: {"status": "completed", "message": "Child output from stdout"}}}},
    ]
    release = tmp_path / "publish-second-source"
    options = ({"stdout_after": stdout, "resume_path": release} if rollout_first
               else {"stdout_before": stdout, "publish_path": release})
    monkeypatch.setattr(get_harness("codex"), "profile", native_profile(tmp_path, records, **options))
    receipt = await manager.start_message(session.id, "Keep the richer spawn output")
    async with asyncio.timeout(5):
        await helper_seen.wait()
        if rollout_first:
            anchor, = [event for event in events if event.get("type") == "tool_use"]
            assert anchor["input"]["native_thread_id"] == child
        release.touch()
        assert (await receipt.wait()).outcome.status == "success"

    snapshot = (await client.get(f"/api/sessions/{session.id}")).json()
    calls = [message for message in snapshot["messages"] if message["type"] == "tool_use"]
    results = [message for message in snapshot["messages"] if message["type"] == "tool_result"]
    helper, = snapshot["subagents"]
    assert len(calls) == len(results) == (2 if rollout_first else 1)
    assert calls[0]["runtime_metadata"]["tool_call_id"] == helper["tool_call_id"]
    rows = snapshot["messages"]
    assert [(rows[start]["tool_use_id"], rows[end]["content"]) for start, end in pair_tool_records(rows).items()] == [
        (call["tool_use_id"], result["content"]) for call, result in zip(calls, results, strict=True)
    ]
    call, = [message for message in calls if "prompt" in message["tool_input"]]
    result, = [message for message in results if message["content"] == "Child output from stdout"]
    call_id = call["runtime_metadata"]["tool_call_id"]
    assert (call_id == helper["tool_call_id"]) == (not rollout_first or (child_at_start and not same_raw_id))
    assert helper["prompt"] == call["tool_input"]["prompt"] == "Read the original file"
    assert helper["summary"] == result["content"] == "Child output from stdout"
    assert helper["status"] == "completed"
    live_call, = [event for event in events if event.get("type") == "tool_use" and "prompt" in event["input"]]
    live_result, = [event for event in events if event.get("type") == "tool_result" and event["output"] == result["content"]]
    assert live_call["input"]["prompt"] == call["tool_input"]["prompt"]
    assert live_call["runtime_metadata"]["tool_call_id"] == live_result["runtime_metadata"]["tool_call_id"] == call_id


@pytest.mark.parametrize("bad_state", [{"status": []}, {"status": {}}, {"status": "future_status"}, []])
async def test_incompatible_child_state_cannot_claim_a_continuation_or_crash_the_reader(tmp_path, caplog, bad_state):
    records = json.loads(FIXTURE.read_text())["records"]
    child = records[3]["payload"]["item"]["agent_thread_id"]
    stdout = [
        {"type": "item.started", "item": {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent"}},
        {"type": "item.completed", "item": {"id": "item_0", "type": "collab_tool_call", "tool": "spawn_agent",
            "status": "completed", "receiver_thread_ids": [child], "agents_states": {child: {"status": "completed"}}}},
        {"type": "item.started", "item": {"id": "item_1", "type": "collab_tool_call", "tool": "send_input"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "collab_tool_call", "tool": "send_input",
            "status": "completed", "receiver_thread_ids": [child], "agents_states": {child: bad_state}}},
    ]
    events = await collect_native(tmp_path, records[:2], stdout_before=stdout)
    continuation = next(event for event in events if event.type == "tool_use" and event.tool_name == "subagent:send_input")
    assert not any(event.type == "subagent" and event.subagent.tool_call_id == continuation.runtime_metadata["tool_call_id"]
                   for event in events)
    assert events[-1].type == "result" and not events[-1].is_error
    assert "event parse crashed" not in caplog.text
