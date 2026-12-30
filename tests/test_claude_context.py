"""Claude context through public session APIs and the real subprocess seam."""

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from server.applications import ApplicationManager
from server.config import settings
from server.conversation_handoff import ConversationHandoffChanged
from server.db.base import DatabaseBusy
from server.harness.run import HarnessRun
from server.mcp_identity import McpScope, scope_is_live
from server.routers.sessions import (
    get_handoff_draft,
    get_session,
    get_submission_status,
)
from server.session_results import LiveReply
from server.sessions import SessionManager, owner_runtime, publication
from server.sessions.client_submissions import submit_client_message
from server.sessions.commands import process_command
from server.sessions.owner import SessionOwner
from server.sessions.owner_questions import BeginQuestionAttempt, OwnerQuestions
from server.sessions.runtime_types import PreviousWriterUnconfirmed, SessionMailboxFull
from tests.claude_runtime import MODEL, SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.session_runtime import wait_dispatch_idle


def assistant(input_id, mid="sample", used=200, *, model=MODEL, **extra):
    return {"type": "assistant", "session_id": SID, "parent_tool_use_id": None,
        "user_message_uuid": input_id, "message": {"id": mid, "model": model,
            "usage": {"input_tokens": used, "cache_read_input_tokens": 20,
                      "cache_creation_input_tokens": 30, "output_tokens": 90000},
            "content": []}, **extra}


def terminal(input_id, models=None, *, reply=None):
    return {"type": "result", "subtype": "success", "is_error": False, "session_id": SID,
        **({"result": reply} if reply is not None else {}),
        "user_message_uuid": input_id, "modelUsage": models if models is not None else {
            "wrong-first": {"contextWindow": 1000000}, MODEL: {"contextWindow": 200000}}}


@pytest.mark.parametrize("damaged", [False, True])
async def test_claude_root_tool_pairs_keep_their_source_live_and_after_reload(claude_runtime, tmp_path, damaged):
    manager, _, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    turn = await manager.start_message(session.id, "Inspect two files and run commands")
    source = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    frame = assistant(source, "tools")
    names = ["Read", "Glob", "Grep", "Bash", "Bash"]
    identifiers = ["id\ud800", "id\udfff", "id�", "3", "4"] if damaged else list(map(str, range(5)))
    frame["message"]["content"] = [
        {"type": "tool_use", "id": identifiers[i], "name": name, "input": {}} for i, name in enumerate(names)
    ]
    child = assistant(source, "child", parent_tool_use_id="spawn", agent_id="helper")
    child["message"]["content"] = [{"type": "tool_use", "id": "c", "name": "Read", "input": {}}]
    inject(tmp_path, frame, {"type": "user", "session_id": SID, "message": {"content": [
        {"type": "tool_result", "tool_use_id": identifier, "content": "ok"} for identifier in reversed(identifiers)
    ]}}, child, terminal(source))
    assert (await asyncio.wait_for(turn.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    saved = await get_session(manager, session.id, user_id=session.user_id, view="browser")
    for rows in (events, [row.model_dump() for row in saved.messages]):
        tools = [row for row in rows if row["type"] in ("tool_use", "tool_result")]
        assert len(tools) == 11
        assert len({row["tool_use_id"] for row in tools[:5]}) == 5
        assert [row["tool_use_id"] for row in tools[2:5]] == identifiers[2:]
        json.dumps(tools, ensure_ascii=False).encode()
        assert (tools[-1].get("runtime_metadata") or {}).get("record") is None
        for opening, result in zip(tools[:5], reversed(tools[5:10]), strict=True):
            assert opening["tool_use_id"] == result["tool_use_id"]
            meta = opening["runtime_metadata"]
            assert meta["request_id"] == turn.request_id and meta["tool_call_id"]
            assert meta["record"]["source"]["kind"] == "claude"
            assert meta["record"]["source"]["session_id"] == SID
            assert result["runtime_metadata"] == meta and result["is_error"] is False


@pytest.mark.parametrize("reused", [False, True])
async def test_claude_handoff_and_rewind_count_native_ids_before_display(claude_runtime, tmp_path, reused):
    from server.fork_helpers import classify_side_effects

    manager, database, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text('{"hold": true}')
    receipt = await manager.start_message(session.id, "Write three files")
    source = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    raw = "tool\ud800"
    paths = [str(tmp_path / "first�.txt"), str(tmp_path / "second.txt"), str(tmp_path / "human\ud800.txt")]

    def write(index, identifier):
        frame = assistant(source, f"write-{index}")
        frame["message"]["content"] = [{"type": "tool_use", "name": "Write", "id": identifier,
                                        "input": {"file_path": paths[index], "path": str(tmp_path / "fallback")}}]
        inject(tmp_path, frame, {"type": "user", "session_id": SID, "message": {"content": [
            {"type": "tool_result", "tool_use_id": identifier, "content": "ok"}]}})

    write(0, raw)
    async with asyncio.timeout(3):
        while not any(row["type"] == "tool_result" for row in events):
            await asyncio.sleep(.01)
    public = next(row["tool_use_id"] for row in events if row["type"] == "tool_use")
    public.encode()
    write(1, raw if reused else public)
    write(2, "damaged-path")
    inject(tmp_path, terminal(source))
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    draft = await get_handoff_draft(manager, session.id, session.user_id, request_id=None, attempt_id=None)
    evidence = draft.prompt.split("## Recorded file evidence")[1].split("## Unknown inputs")[0]
    effects = await classify_side_effects(database, session.id, 0, backend="claude-code")
    damaged = str(tmp_path / "human�.txt")
    assert damaged in {entry["path"] for entry in effects["file_edits"]}
    assert damaged not in evidence
    assert [path for path in paths if path in evidence] == ([] if reused else paths[:2])
    assert effects["agent_touched_paths"] == ([] if reused else paths[:2])


@pytest.mark.parametrize("order", ["root-root", "child-root", "root-child", "closed-root"])
async def test_claude_reused_tool_id_cannot_settle_another_call(claude_runtime, tmp_path, order):
    manager, _, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    turn = await manager.start_message(session.id, "Read files")
    source = (await inputs(tmp_path, 1))[0]["input"]["uuid"]

    def opening(label, child):
        frame = assistant(source, label, **({"parent_tool_use_id": "spawn", "agent_id": "helper"} if child else {}))
        frame["message"]["content"] = [{"type": "tool_use", "id": "same", "name": "Read", "input": {"file_path": label}}]
        return frame

    result = {"type": "user", "session_id": SID, "message": {"content": [
        {"type": "tool_result", "tool_use_id": "same", "content": "late"},
    ]}}
    inject(tmp_path, opening("first", order == "child-root"), *([result] if order == "closed-root" else []),
           opening("second", order == "root-child"), result, terminal(source))
    assert (await asyncio.wait_for(turn.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    saved = await get_session(manager, session.id, user_id=session.user_id, view="browser")
    for rows in (events, [row.model_dump() for row in saved.messages]):
        uses = [row["runtime_metadata"]["tool_call_id"] for row in rows if row["type"] == "tool_use"]
        assert len(set(uses)) == 2
        results = [row.get("runtime_metadata") or {} for row in rows if row["type"] == "tool_result"]
        if order == "closed-root":
            assert results[0]["tool_call_id"] == uses[0]
        assert not results[-1].get("tool_call_id") and not results[-1].get("record")


@pytest.mark.parametrize("settled", [True, False])
async def test_held_evicted_tool_id_cannot_claim_late_results(claude_runtime, tmp_path, monkeypatch, settled):
    monkeypatch.setattr("server.harness.run._RETAINED_TOOL_IDENTITY_LIMIT", 1)
    manager, _, session, starts, events = claude_runtime
    first, original = await hold_next(manager, session, tmp_path, 1)

    def calls(source, message, *ids):
        frame = assistant(source, message)
        frame["message"]["content"] = [
            {"type": "tool_use", "id": key, "name": "Read", "input": {"file_path": message}} for key in ids
        ]
        return frame

    def result(source, key, text):
        return {"type": "user", "session_id": SID, "user_message_uuid": source, "message": {"content": [
            {"type": "tool_result", "tool_use_id": key, "content": text},
        ]}}

    inject(tmp_path, calls(original, "before", "evicted", "recent"),
           *([result(original, "evicted", "first"), result(original, "recent", "second")] if settled else []),
           terminal(original))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, calls(original, "reuse", "evicted"), result(original, "evicted", "late"),
           *([] if settled else [result(original, "recent", "retained")]),
           calls(current, "fresh", "fresh"), result(current, "fresh", "current"), terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert len(starts) == 1
    saved = await get_session(manager, session.id, user_id=session.user_id, view="browser")
    for rows in (events, [row.model_dump() for row in saved.messages]):
        uses = [row["runtime_metadata"] for row in rows if row["type"] == "tool_use"]
        assert len({use["tool_call_id"] for use in uses}) == 4
        assert uses[2]["request_id"] == first.request_id
        results = {row.get("output", row.get("content")): row["runtime_metadata"]
                   for row in rows if row["type"] == "tool_result"}
        assert results["late"]["request_id"] == first.request_id
        assert not results["late"].get("tool_call_id") and not results["late"].get("record")
        assert results["second" if settled else "retained"] == uses[1]
        assert results["current"] == uses[3] and uses[3]["request_id"] == second.request_id


async def test_claude_opening_uses_the_original_installed_user_record(claude_runtime, tmp_path):
    manager, _, original, _, _ = claude_runtime
    (tmp_path / "claude-fresh-ids.json").write_text(json.dumps(["source-claude", "handoff-claude"]))
    (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True}))
    await (await manager.start_message(original.id, "Original goal")).wait()
    await wait_dispatch_idle(manager, original.id)
    await manager.stop_all_held_processes()
    draft = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=None, attempt_id=None)
    target = await manager.create_session(original.agent_id, "Reviewed handoff", str(tmp_path), backend="claude-code",
                                          handoff_source=draft.source)
    opening = await submit_client_message(manager, target.id, "Edited opening", [], "opening", wiki_mode=None,
                                          handoff_source=draft.source)
    assert opening["accepted"], opening
    assert (await inputs(tmp_path, 2))[-1]["input"]["message"]["content"] == "Edited opening"
    await wait_dispatch_idle(manager, target.id)
    receipt = await get_submission_status(manager, target.id, "opening", user_id=target.user_id)
    assert receipt["execution"]["delivery_state"] == "confirmed"
    assert receipt["outcome"]["status"] == "success"
    assert (await get_session(manager, target.id, user_id=target.user_id)).handoff_source is None


@pytest.mark.parametrize("damage", ["reference", "body"])
async def test_handoff_keeps_proven_outcome_when_answer_is_unavailable(claude_runtime, tmp_path, damage):
    manager, db, original, _, _ = claude_runtime
    await (await manager.start_message(original.id, "Selected goal")).wait()
    await wait_dispatch_idle(manager, original.id)
    await manager.stop_all_held_processes()
    saved = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=None, attempt_id=None)
    request, attempt = saved.source.request_id, saved.source.attempt_id
    result = await db.read_session_result(original.id, request)
    assert result.message_seqs and not result.missing
    assert "answer could not be verified" not in saved.prompt
    async with db.transaction(write=True) as tx:
        if damage == "reference":
            await tx.execute("UPDATE messages SET content=json_set(content,'$.final_answer.message_seqs[0]',seq+1) "
                             "WHERE session_id=? AND terminal_request_id=?", (original.id, request))
        else:
            await tx.execute("DELETE FROM messages WHERE session_id=? AND seq=?", (original.id, result.message_seqs[0]))
    damaged = await db.read_session_result(original.id, request)
    assert damaged.missing == "answer_reference_invalid" and damaged.outcome.status == "success"
    draft = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=request, attempt_id=attempt)
    assert "Selected goal" in draft.prompt and "success" in draft.prompt
    assert "answer could not be verified" in draft.prompt and "outcome unverified" not in draft.prompt
    assert draft.source.attempt_id == attempt
    await manager.create_session(original.agent_id, "Target", str(tmp_path), backend="claude-code", handoff_source=draft.source)


async def test_handoff_requires_unambiguous_terminal_attempt_when_no_native_proof(claude_runtime, tmp_path):
    manager, db, original, _, _ = claude_runtime
    await (await manager.start_message(original.id, "Selected goal")).wait()
    await wait_dispatch_idle(manager, original.id)
    await manager.stop_all_held_processes()
    saved = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=None, attempt_id=None)
    request, attempt = saved.source.request_id, saved.source.attempt_id
    assert request and attempt
    assert not (await db.get_submission_for_request(original.id, request))["native_inputs"]
    target = await manager.create_session(original.agent_id, "Target", str(tmp_path), backend="claude-code",
                                          handoff_source=saved.source)
    async with db.transaction(write=False) as tx:
        inputs_json, metadata = await tx.fetch_one(
            "SELECT tool_input,runtime_metadata FROM messages WHERE session_id=? AND terminal_request_id=?",
            (original.id, request))
    assert json.loads(metadata)["record"] and "success" in saved.prompt
    for fields, meta in (
        (inputs_json, json.dumps({**json.loads(metadata), "attempt_id": "other"})),
        (inputs_json, json.dumps({**json.loads(metadata), "request_id": "other"})),
        (json.dumps({"attempt_context": {"request_id": request, "attempt_id": "other"}}), metadata),
        (json.dumps({"attempt_context": {"request_id": "other", "attempt_id": attempt}}), metadata),
        ('{"attempt_context":{"request_id":"' + request + '","attempt_id":"' + attempt + '","attempt_id":"other"}}', metadata),
    ):
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=?,runtime_metadata=? WHERE session_id=? AND terminal_request_id=?",
                             (fields, meta, original.id, request))
        default = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=None, attempt_id=None)
        assert "Handoff is blocked" in default.prompt
        changed = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=request, attempt_id=attempt)
        assert "Handoff is blocked" in changed.prompt and changed.source != saved.source
        for source in (saved.source, changed.source, default.source):
            with pytest.raises(ConversationHandoffChanged):
                await manager.create_session(original.agent_id, "Stale", str(tmp_path), backend="claude-code",
                                             handoff_source=source)
        refused = await submit_client_message(manager, target.id, "Keep edits", [], "stale", wiki_mode=None,
                                              handoff_source=saved.source)
        assert not refused["accepted"] and refused["code"] == "handoff_source_changed"
        assert await db.get_client_submission(target.id, "stale") is None
    assert len(await inputs(tmp_path, 1)) == 1


@pytest.mark.parametrize("action", ["revoke", "stop", "attempt"])
async def test_claude_handoff_rejected_before_write_can_recover_the_original_id(claude_runtime, tmp_path, monkeypatch, action):
    manager, database, original, _, _ = claude_runtime
    (tmp_path / "claude-fresh-ids.json").write_text(json.dumps(["source", "refused", "recovered"]))
    (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True}))
    await (await manager.start_message(original.id, "Original goal")).wait()
    await wait_dispatch_idle(manager, original.id)
    await manager.stop_all_held_processes()
    draft = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=None, attempt_id=None)
    target = await manager.create_session(original.agent_id, "Reviewed handoff", str(tmp_path), backend="claude-code",
                                          handoff_source=draft.source)
    reached_guard, release_guard = asyncio.Event(), asyncio.Event()
    bind = HarnessRun.bind_business_write

    def pause_first_guard(run, guard):
        async def hold_before_first_frame(write):
            reached_guard.set()
            await release_guard.wait()
            await guard(write)

        bind(run, hold_before_first_frame if guard is not None else None)

    monkeypatch.setattr(HarnessRun, "bind_business_write", pause_first_guard)
    edited = "Keep my reviewed opening"
    opening = await submit_client_message(manager, target.id, edited, [], "first-opening", wiki_mode=None,
                                          handoff_source=draft.source)
    assert opening["accepted"], opening
    try:
        await asyncio.wait_for(reached_guard.wait(), 5)
        run = target._run.backend
        assert run is not None and run.process_group_id is not None
        sent_intent = await get_submission_status(manager, target.id, "first-opening", user_id=target.user_id)
        assert sent_intent["execution"]["delivery_state"] == "unknown"
        if action == "stop":
            assert await manager.interrupt(target.id)
        elif action == "attempt":
            async with database.transaction(write=True) as tx:
                fields, = await tx.fetch_one("SELECT tool_input FROM messages WHERE session_id=? AND terminal_request_id=?",
                                             (original.id, draft.source.request_id))
                await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.attempt_context.request_id','other') "
                                 "WHERE session_id=? AND terminal_request_id=?", (original.id, draft.source.request_id))
        else:
            async with database.transaction(write=True) as tx:
                await tx.execute("UPDATE users SET extra_roots='[]' WHERE id=?", (target.user_id,))
    finally:
        release_guard.set()
    await wait_dispatch_idle(manager, target.id)
    await asyncio.wait_for(run.wait_retirement(), 5)
    receipt = await get_submission_status(manager, target.id, "first-opening", user_id=target.user_id)
    assert receipt["execution"]["delivery_state"] == "none"
    assert receipt["execution"]["state"] == "withdrawn"
    expected_code = {"attempt": "handoff_source_changed", "stop": "handoff_opening_unsent", "revoke": "handoff_authority_changed"}
    assert receipt["execution"]["reason_code"] == expected_code[action]
    assert receipt["outcome"]["status"] == ("interrupted" if action == "stop" else "failed")
    assert receipt["execution"]["recoverable_input"] is True and receipt["input"]["content"] == edited
    assert len(await inputs(tmp_path, 1)) == 1

    if action == "attempt":
        async with database.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                             (fields, original.id, draft.source.request_id))
    if action == "revoke":
        async with database.transaction(write=True) as tx:
            await tx.execute("UPDATE users SET extra_roots=? WHERE id=?", (json.dumps([str(tmp_path)]), target.user_id))
    reviewed = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=None, attempt_id=None)
    retry = await submit_client_message(manager, target.id, edited, [], "recovered-opening", wiki_mode=None,
                                        recovery_of_client_id="first-opening", handoff_source=reviewed.source)
    assert retry["accepted"] and retry["request_id"] != opening["request_id"], retry
    await wait_dispatch_idle(manager, target.id)
    records = await inputs(tmp_path, 2)
    assert [record["input"]["message"]["content"] for record in records] == ["Original goal", edited]
    saved = await get_submission_status(manager, target.id, "recovered-opening", user_id=target.user_id)
    assert saved["execution"]["delivery_state"] == "confirmed"


@pytest.mark.parametrize("installed", [False, True])
async def test_claude_handoff_stopped_after_write_requires_original_delivery_proof(claude_runtime, tmp_path, installed):
    manager, database, original, _, _ = claude_runtime
    (tmp_path / "claude-fresh-ids.json").write_text(json.dumps(["source", "opening"]))
    plan = tmp_path / "claude-plan.json"
    await (await manager.start_message(original.id, "Original goal")).wait()
    await wait_dispatch_idle(manager, original.id)
    await manager.stop_all_held_processes()
    draft = await get_handoff_draft(manager, original.id, user_id=original.user_id, request_id=None, attempt_id=None)
    target = await manager.create_session(original.agent_id, "Reviewed handoff", str(tmp_path), backend="claude-code",
                                          handoff_source=draft.source)
    plan.write_text(json.dumps({"save_input_history": True, "hold_after_history": True} if installed else {"hold": True}))
    opening = await submit_client_message(manager, target.id, "First opening", [], "opening", wiki_mode=None,
                                          handoff_source=draft.source)
    assert opening["accepted"], opening
    assert (await inputs(tmp_path, 2))[-1]["input"]["message"]["content"] == "First opening"
    run = target._run.backend
    assert run is not None
    if installed:
        async with asyncio.timeout(3):
            while await run._scan_installed_history(None) != "opening":
                await asyncio.sleep(.01)
    assert await manager.interrupt(target.id)
    await wait_dispatch_idle(manager, target.id)
    await asyncio.wait_for(run.wait_retirement(), 5)
    saved = await get_submission_status(manager, target.id, "opening", user_id=target.user_id)
    assert saved["outcome"]["status"] == "interrupted"
    assert saved["execution"]["delivery_state"] == ("confirmed" if installed else "unknown")
    assert not saved["execution"]["recoverable_input"]
    row = await database.get_client_submission(target.id, "opening")
    assert row["execution_state"] == ("done" if installed else "unknown")
    detail = await get_session(manager, target.id, user_id=target.user_id)
    assert detail.handoff_source == (None if installed else draft.source)


async def test_cold_handoff_requires_retirement_for_a_claude_writer_stopped_before_input(claude_runtime, tmp_path, monkeypatch):
    manager, database, original, _, _ = claude_runtime
    before_write, stop_waiting, release_stop = (asyncio.Event() for _ in range(3))
    write, stop = HarnessRun._write_business_input, HarnessRun.stop
    source_run = None

    async def pause_before_first_input(run, *args, **kwargs):
        nonlocal source_run
        if run is original._run.backend:
            source_run = run
            before_write.set()
            await asyncio.Future()
        await write(run, *args, **kwargs)

    async def pause_source_retirement(run):
        if run is source_run:
            stop_waiting.set()
            await release_stop.wait()
        await stop(run)

    monkeypatch.setattr(HarnessRun, "_write_business_input", pause_before_first_input)
    monkeypatch.setattr(HarnessRun, "stop", pause_source_retirement)
    accepted = await submit_client_message(manager, original.id, "Stop before writing", [], "before-write", wiki_mode=None)
    assert accepted["accepted"]
    await asyncio.wait_for(before_write.wait(), 5)
    group = source_run.process_group_id
    assert group is not None
    stopped = asyncio.create_task(manager.interrupt(original.id))
    standalone = SessionManager()
    try:
        await asyncio.wait_for(stop_waiting.wait(), 5)
        os.killpg(group, 0)
        row = await database.get_client_submission(original.id, "before-write")
        assert (row["execution_state"], row["delivery_state"], row["process_group"]) == ("done", "none", None)
        assert row["terminal"]["status"] == "interrupted"
        await standalone.initialize(database)
        draft = await get_handoff_draft(standalone, original.id, user_id=original.user_id, request_id=None, attempt_id=None)
        target = await standalone.create_session(original.agent_id, "Reviewed handoff", str(tmp_path), backend="claude-code",
                                                 handoff_source=draft.source)
        refused = await submit_client_message(standalone, target.id, "Never written", [], "refused", wiki_mode=None,
                                              handoff_source=draft.source)
        assert not refused["accepted"] and refused["code"] == "handoff_writer_unconfirmed"
        assert not (tmp_path / "claude-inputs.jsonl").exists()
    finally:
        release_stop.set()
        assert await asyncio.wait_for(stopped, 5)
        await manager.stop_all_held_processes()
        await standalone.close_session_owners()

    managed = SessionManager()
    try:
        await managed.initialize(database, previous_writers_retired=True)
        opening = await submit_client_message(managed, target.id, "Now safe to write", [], "allowed", wiki_mode=None,
                                              handoff_source=draft.source)
        assert opening["accepted"], opening
        assert (await inputs(tmp_path, 1))[0]["input"]["message"]["content"] == "Now safe to write"
        await wait_dispatch_idle(managed, target.id)
    finally:
        await managed.stop_all_held_processes()
        await managed.close_session_owners()


async def context_when(manager, session, predicate):
    async with asyncio.timeout(3):
        while True:
            state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
            if state is not None and predicate(state):
                return state
            await asyncio.sleep(0)


async def hold_next(manager, session, root, count):
    (root / "claude-plan.json").write_text(json.dumps({"hold": True}))
    receipt = await manager.start_message(session.id, "Next original input")
    records = await inputs(root, count)
    return receipt, records[-1]["input"]["uuid"]


async def test_archive_preserves_original_claude_message_tail_context(claude_runtime, tmp_path):
    manager, _, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    accepted = await submit_client_message(manager, session.id, "Original tail", [], "archive-tail", wiki_mode=None)
    current = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    owner = manager._session_owners[id(session)]
    (tmp_path / "claude-eof.json").write_text(json.dumps([assistant(current), terminal(current)]))

    await asyncio.wait_for(manager.archive_session(session.id, replace=False), 5)
    assert not owner.failed
    result = await get_submission_status(manager, session.id, "archive-tail", user_id=session.user_id)
    assert result["request_id"] == accepted["request_id"]
    assert result["outcome"]["status"] == "interrupted"
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert detail.archived and detail.context_state.sample.used_tokens == 250
    assert detail.context_state.sample.source.request_id == accepted["request_id"]


async def test_claude_last_root_input_and_exact_window_survive_restart(claude_runtime):
    manager, database, session, _, events = claude_runtime
    receipt = await manager.start_message(session.id, "Preserve original history")
    assert (await receipt.wait()).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state is not None
    assert state.validity == "valid" and state.activity is None
    sample = state.sample
    assert sample.used_tokens == 666 and sample.capacity_tokens == 200000
    assert sample.basis == "claude_last_request_input" and sample.actual_model == MODEL
    assert sample.native_session_id == SID and sample.source.request_id == receipt.request_id
    assert [e["context_state"] for e in events if e["type"] == "context_state"][-1] == state.model_dump()
    await manager.stop_all_held_processes()
    restarted = SessionManager()
    try:
        await restarted.initialize(database, previous_writers_retired=True)
        restored = (await get_session(restarted, session.id, user_id=session.user_id)).context_state
        assert restored == state
    finally:
        await restarted.close_session_owners()


async def test_held_opening_ignores_old_results_children_replays_and_duplicate_blocks(claude_runtime, tmp_path):
    manager, _, session, _, _ = claude_runtime
    first = await manager.start_message(session.id, "Original input")
    await first.wait()
    await wait_dispatch_idle(manager, session.id)
    previous = (await inputs(tmp_path, 1))[0]
    receipt, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, terminal(previous["input"]["uuid"]),
        assistant(current, "earlier", 100), assistant(current, "latest", 200),
        assistant(current, "latest", 200), assistant(current, "earlier", 999),
        assistant(current, "child", 999, parent_tool_use_id="child-tool"),
        assistant(current, "foreign", 999, session_id="another-session"),
        assistant(previous["input"]["uuid"], "old", 999),
        assistant(None, "unbound", 999), terminal(current))
    assert (await receipt.wait()).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.sample.used_tokens == 250 and state.sample.capacity_tokens == 200000
    assert state.sample.source.request_id == receipt.request_id
    assert state.sample.source.native_sample_id == "latest"
    assert state.sample.source.observation_seq == 2
    records = await inputs(tmp_path, 2)
    assert records[0]["pid"] == records[1]["pid"] == previous["pid"]


@pytest.mark.parametrize(("retries", "budget_consumed"), [(0, False), (1, False), (1, True)])
async def test_late_claude_terminal_retires_the_process_before_another_input(
    claude_runtime, tmp_path, monkeypatch, retries, budget_consumed,
):
    from types import SimpleNamespace

    from server.sessions import turns

    manager, _, session, _, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 60)
    monkeypatch.setattr(settings, "turn_idle_max_retries", retries)
    monkeypatch.setattr(settings, "turn_max_seconds", 120 if budget_consumed else 0)
    collecting, release = asyncio.Event(), asyncio.Event()
    handle = manager._handle_stream_event

    async def hold_observation(session, attempt, event):
        if event.content == "Hold the original Owner":
            collecting.set()
            await release.wait()
        return await handle(session, attempt, event)

    monkeypatch.setattr(manager, "_handle_stream_event", hold_observation)
    receipt, original_input = await hold_next(manager, session, tmp_path, 1)
    original = session._run.backend
    owner = manager._session_owners[id(session)]
    execution = owner.runtime.current
    stop = original._stop_process

    async def retire():
        await stop()
        # Move the retry decision's observation time across the original
        # request deadline only after the backend's close has been captured.
        deadline = execution.settlement.overall_deadline
        assert deadline is not None and execution.attempt.clock.closed_at < deadline
        monkeypatch.setattr(turns, "time", SimpleNamespace(monotonic=lambda: deadline + 1, time=time.time))

    if budget_consumed:
        monkeypatch.setattr(original, "_stop_process", retire)
    text = assistant(original_input)
    text["message"]["content"] = [{"type": "text", "text": "Hold the original Owner"}]
    try:
        inject(tmp_path, text)
        await asyncio.wait_for(collecting.wait(), 3)
        attempt = owner.runtime.current.attempt
        assert attempt.backend is original
        attempt.clock.baseline = time.monotonic() - 61
        inject(tmp_path, terminal(original_input))
        async with asyncio.timeout(3):
            while original.native_attempt_ended_at is None:
                await asyncio.sleep(.01)
        assert attempt.clock.idle_expired_at(attempt.clock.closed_at)
        release.set()

        if budget_consumed:
            result = await asyncio.wait_for(receipt.wait(), 3)
            assert result.outcome.code == "turn_timeout"
            assert result.outcome.recovery["idle"] == 0 and attempt.timeout == ("idle", 60)
            assert original.retirement_state == "proven" and len(await inputs(tmp_path, 1)) == 1
            return
        if not retries:
            result = await asyncio.wait_for(receipt.wait(), 3)
            assert result.outcome.code == "turn_timeout"
            next_receipt = await manager.start_message(session.id, "Work after the original timeout")
        else:
            next_receipt = receipt
        first, second = await inputs(tmp_path, 2)
        assert first["pid"] != second["pid"]
        assert original.retirement_state == "proven"
        inject(tmp_path, terminal(second["input"]["uuid"]))
        assert (await asyncio.wait_for(next_receipt.wait(), 3)).outcome.status == "success"
    finally:
        release.set()


async def test_claude_diagnostic_time_cannot_turn_accepted_failure_into_idle_retry(
    claude_runtime, tmp_path, monkeypatch,
):
    from types import SimpleNamespace

    from server.harness import run as run_module
    from server.sessions import runtime_types, turns

    manager, _, session, starts, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 1)
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    receipt, current = await hold_next(manager, session, tmp_path, 1)
    async with asyncio.timeout(3):
        while session.claude_session_id != SID:
            await asyncio.sleep(.01)
    (tmp_path / "claude-plan.json").unlink()  # An unexpected retry can finish.
    attempt = manager._session_owners[id(session)].runtime.current.attempt
    deadline = attempt.clock.idle_deadline
    now = deadline - .25
    clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
    for module in (owner_runtime, run_module, runtime_types, turns):
        monkeypatch.setattr(module, "time", clock)
    format_diagnostic = HarnessRun.format_diagnostic

    def cross_idle_limit(run, parts):
        nonlocal now
        now = deadline + .25  # Still within the two-second collection budget.
        return format_diagnostic(run, parts)

    monkeypatch.setattr(HarnessRun, "format_diagnostic", cross_idle_limit)
    inject(tmp_path, {**terminal(current), "subtype": "error_during_execution",
                      "is_error": True, "errors": ["Native rejection"]})
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert now > deadline
    assert outcome.recovery["idle"] == 0 and len(starts) == 1
    assert outcome.status == "failed" and outcome.message == "Native rejection"
    assert attempt.clock.closed_at < deadline < attempt.backend.native_output_collected_at


@pytest.mark.parametrize("cross_before_close", [False, True])
async def test_claude_timeout_uses_actual_close_before_first_write(
    claude_runtime, tmp_path, monkeypatch, cross_before_close,
):
    from types import SimpleNamespace

    from server.harness import run as run_module
    from server.sessions import runtime_types, turns

    manager, _, session, _, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", 30)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 0)
    clock = SimpleNamespace(offset=0.0, time=time.time)
    clock.monotonic = lambda: time.monotonic() + clock.offset
    for module in (owner_runtime, run_module, runtime_types, turns):
        monkeypatch.setattr(module, "time", clock)
    writing = asyncio.Event()
    stop_on_timeout = owner_runtime.OwnerRuntime._stop_timed_out_attempt
    close_admission = HarnessRun.close_admission
    watchdog = []

    async def block_write(run, scope, data, **kwargs):
        writing.set()
        await asyncio.Event().wait()

    async def observe_watchdog(runtime, execution, reason):
        watchdog.append(reason)
        await stop_on_timeout(runtime, execution, reason)

    def move_clock_at_seal(run, **kwargs):
        if run is not attempt.backend or run.admission_closed_at is not None:
            return close_admission(run, **kwargs)
        beyond_overall = execution.settlement.overall_deadline + 1 - time.monotonic()
        if cross_before_close:
            clock.offset = beyond_overall
        close_admission(run, **kwargs)
        if not cross_before_close:
            clock.offset = beyond_overall

    monkeypatch.setattr(HarnessRun, "write_business_input", block_write)
    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_stop_timed_out_attempt", observe_watchdog)
    receipt = await manager.start_message(session.id, "Do not write after the original deadline")
    await asyncio.wait_for(writing.wait(), 3)
    owner = manager._session_owners[id(session)]
    execution = owner.runtime.current
    attempt = execution.attempt
    assert not attempt.backend.input_may_have_run
    monkeypatch.setattr(HarnessRun, "close_admission", move_clock_at_seal)
    clock.offset = attempt.clock.idle_deadline + 1 - time.monotonic()
    owner.wake()
    result = await asyncio.wait_for(receipt.wait(), 4)
    assert watchdog == [("idle", 10)]
    assert result.outcome.code == "turn_timeout"
    assert attempt.backend.retirement_state == "proven"
    assert not (tmp_path / "claude-inputs.jsonl").exists()
    assert (attempt.backend.admission_closed_at > execution.settlement.overall_deadline) == cross_before_close
    assert attempt.timeout == (("overall", 30) if cross_before_close else ("idle", 10))
    reported = "30s maximum duration" if cross_before_close else "10s without validated activity"
    assert reported in result.outcome.message


@pytest.mark.parametrize("eof_after_deadline", [False, True])
@pytest.mark.parametrize("cross_deadline_during", ["retirement", "owner_wait"])
async def test_claude_eof_records_the_close_before_delayed_retirement(
    claude_runtime, tmp_path, monkeypatch, eof_after_deadline, cross_deadline_during,
):
    from types import SimpleNamespace

    from server.harness import run as run_module
    from server.sessions import runtime_types, turns

    manager, _, session, _, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
    monkeypatch.setattr(settings, "turn_max_seconds", 30)
    clock = SimpleNamespace(offset=0.0, time=time.time)
    clock.monotonic = lambda: time.monotonic() + clock.offset
    for module in (owner_runtime, run_module, runtime_types, turns):
        monkeypatch.setattr(module, "time", clock)

    receipt, current = await hold_next(manager, session, tmp_path, 1)
    owner = manager._session_owners[id(session)]
    execution = owner.runtime.current
    attempt = execution.attempt
    backend = attempt.backend
    deadline = execution.settlement.overall_deadline
    retire = owner.runtime.retire
    read_line = backend._read_stdout_line
    handle = manager._handle_stream_event
    entered, release, eof_read = asyncio.Event(), asyncio.Event(), asyncio.Event()
    eof_times: list[float] = []

    async def hold_owner(session, attempt, event):
        if event.content == "Hold the Owner before EOF":
            entered.set()
            await release.wait()
        return await handle(session, attempt, event)

    async def read_at_eof(stream):
        line = await read_line(stream)
        if not line:
            clock.offset = deadline + (1 if eof_after_deadline else -1) - time.monotonic()
            eof_times.append(clock.monotonic())
            eof_read.set()
        return line

    def retire_after_deadline(run, reason):
        assert run is backend and run.connection is None
        clock.offset = deadline + 2 - time.monotonic()
        return retire(run, reason)

    monkeypatch.setattr(backend, "_read_stdout_line", read_at_eof)
    monkeypatch.setattr(owner.runtime, "retire", retire_after_deadline)
    try:
        if cross_deadline_during == "owner_wait":
            monkeypatch.setattr(manager, "_handle_stream_event", hold_owner)
            note = assistant(current)
            note["message"]["content"] = [{"type": "text", "text": "Hold the Owner before EOF"}]
            inject(tmp_path, note)
            await asyncio.wait_for(entered.wait(), 3)
            inject(tmp_path, {"__exit": True})
            await asyncio.wait_for(eof_read.wait(), 3)
            assert backend.connection is None and attempt.clock.closed_at is not None
            clock.offset = deadline + 2 - time.monotonic()
        else:
            # Wake the current read so the next read captures the actual EOF.
            inject(tmp_path, assistant(current), {"__exit": True})
    finally:
        release.set()
    result = await asyncio.wait_for(receipt.wait(), 4)
    original_eof, = eof_times
    assert (original_eof >= deadline) == eof_after_deadline
    assert backend.retirement_state == "proven" and backend.admission_closed_at > deadline
    assert result.outcome.status == "failed"
    if eof_after_deadline:
        assert result.outcome.code == "turn_timeout" and attempt.timeout == ("overall", 30)
    else:
        assert result.outcome.code != "turn_timeout" and attempt.timeout is None
        assert "terminal result" in result.outcome.message


@pytest.mark.parametrize(
    ("overall", "retry", "blocked_stdin"),
    [(0, False, True), (30, False, True), (30, True, False), (30, True, True)],
    ids=["no-overall", "overall", "retry-written", "retry-backpressure"],
)
async def test_claude_eof_retires_the_original_process(
    claude_runtime, tmp_path, monkeypatch, overall, retry, blocked_stdin,
):
    import fcntl

    manager, _, session, launches, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10 if retry else 0)
    monkeypatch.setattr(settings, "turn_idle_max_retries", int(retry))
    monkeypatch.setattr(settings, "turn_max_seconds", overall)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    if blocked_stdin and not retry:
        (tmp_path / "claude-hold-stdin").touch()
    write = HarnessRun.write_business_input

    async def use_small_pipe(run, scope, data, **kwargs):
        transport = run._process.stdin.transport
        fcntl.fcntl(transport.get_extra_info("pipe").fileno(), fcntl.F_SETPIPE_SZ, 4096)
        transport.set_write_buffer_limits(high=1024)
        # A continuation prompt can be short. JSON whitespace gives its
        # original frame the same real pipe backpressure as the first input.
        frame = data.removesuffix(b"\n").ljust(16 * 1024) + b"\n"
        await write(run, scope, frame, **kwargs)

    monkeypatch.setattr(HarnessRun, "write_business_input", use_small_pipe)
    receipt = await manager.start_message(session.id, "Large input " * 3000)
    try:
        owner = manager._session_owners[id(session)]
        previous = None
        if retry:
            await inputs(tmp_path, 1)
            async with asyncio.timeout(3):
                while not (execution := owner.runtime.current).start_ended or session.claude_session_id != SID:
                    await asyncio.sleep(.01)
            previous = execution.attempt.backend
            first_process = previous._process
            if blocked_stdin:
                (tmp_path / "claude-hold-stdin").touch()
            monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
            execution.attempt.clock.baseline = time.monotonic() - 11
            owner.wake()
        async with asyncio.timeout(3):
            while ((backend := session._run.backend) is None or backend is previous or backend._process is None):
                await asyncio.sleep(.01)
            process = backend._process
            while blocked_stdin and process.stdin.transport.get_write_buffer_size() <= 1024:
                await asyncio.sleep(.01)
            while not blocked_stdin and not owner.runtime.current.start_ended:
                await asyncio.sleep(.01)
        execution = owner.runtime.current
        start = execution.operation
        assert backend.input_may_have_run and start.done() == (not blocked_stdin)
        if retry:
            assert previous.retirement_state == "proven" and first_process.returncode is not None
            assert first_process.pid != process.pid and launches[1].resume_id == SID
        inject(tmp_path, {"__close_stdout": True})
        async with asyncio.timeout(3):
            while backend.connection is not None:
                await asyncio.sleep(.01)
        if overall:
            assert execution.attempt.clock.closed_at < execution.settlement.overall_deadline

        completion = await asyncio.wait_for(receipt.wait(), 4)
        assert completion.request_id == receipt.request_id and completion.recording_state == "committed"
        assert completion.outcome.status == "failed" and "terminal result" in completion.outcome.message
        assert completion.outcome.recovery["idle"] == int(retry) and len(launches) == 1 + int(retry)
        assert execution.attempt.timeout is None
        assert start.done() and backend.retirement_state == "proven" and process.returncode is not None
        await wait_dispatch_idle(manager, session.id)
        wire_inputs = tmp_path / "claude-inputs.jsonl"
        assert len(wire_inputs.read_text().splitlines() if wire_inputs.exists() else ()) == int(retry) + int(not blocked_stdin)
    finally:
        if session._run.backend is not None:
            await asyncio.wait_for(manager.interrupt(session.id), 5)


async def test_held_late_text_keeps_original_history_without_joining_either_reply(claude_runtime, tmp_path):
    manager, database, session, starts, events = claude_runtime
    first = await manager.start_message(session.id, "Open the first attempt")
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    original = await database.read_session_result(session.id, first.request_id)
    previous = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    second, current = await hold_next(manager, session, tmp_path, 2)

    late = assistant(previous, "late-first")
    late["message"]["content"] = [{"type": "text", "text": "Late observation from the first attempt"}]
    answer = assistant(current, "answer-second")
    answer["message"]["content"] = [{"type": "text", "text": "Reply for the second input"}]
    mixed = {**terminal(current), "user_message_uuids": [previous, current], "is_error": True}
    inject(tmp_path, late, terminal(previous), mixed, answer, terminal(current, reply="Reply for the second input"))

    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    saved, = [row for row in detail.messages if row.content == "Late observation from the first attempt"]
    frame, = [event for event in events if event.get("seq") == saved.seq and event["type"] == "assistant_text"]
    assert (frame["request_id"], frame["attempt_id"]) == (first.request_id, original.attempt_id)
    assert saved.runtime_metadata is not None
    assert (saved.runtime_metadata.request_id, saved.runtime_metadata.attempt_id) == (first.request_id, original.attempt_id)
    assert await database.read_session_result(session.id, first.request_id) == original
    reopened = await database.read_session_result(session.id, second.request_id)
    assert reopened.fragments == ("Reply for the second input",)
    first_input, second_input = await inputs(tmp_path, 2)
    assert len(starts) == 1 and first_input["pid"] == second_input["pid"]


@pytest.mark.parametrize("reply", ["Saved Claude answer", "", None], ids=["saved", "empty", "unconfirmed"])
async def test_versioned_claude_root_terminal_verifies_current_body(claude_runtime, tmp_path, reply):
    manager, db, session, starts, events = claude_runtime
    first = await manager.start_message(session.id, "Establish the bound native result")
    assert (await first.wait()).outcome.status == "success"
    assert (await db.read_session_result(session.id, first.request_id)).reply_text() == "Native answer"
    await wait_dispatch_idle(manager, session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)

    def block(mid, content, **fields):
        frame = assistant(current, mid, **fields)
        frame["message"]["content"] = content
        return frame

    def text(value):
        return {"type": "text", "text": value}

    progress = block("progress", [text("Checking the task"), {"type": "tool_use", "name": "Read", "id": "inspect", "input": {}}])
    late = {**terminal(None), "uuid": "new-id-on-an-old-unbound-callback", "result": "Saved Claude answer"}
    answer = block("final", [text("Saved Claude answer" if reply is None else reply)])
    child = block("child", [text("Child text")], parent_tool_use_id="inspect")
    inject(tmp_path, late, progress, child, answer, {**terminal(current), "result": "Mismatched summary" if reply is None else reply})
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    saved = await db.read_session_result(session.id, second.request_id)
    live = LiveReply(second.request_id, session_id=session.id, backend=session.backend)
    for event in events:
        live.observe(event)
    assert live.missing == saved.missing == ("answer_reference_missing" if reply is None else None)
    assert live.text() == saved.reply_text() == (reply or "")
    assert len(starts) == 1


@pytest.mark.parametrize("claims_current_input", [False, True], ids=["late-message", "conflicting-input"])
async def test_versioned_claude_root_answer_from_captured_unlabelled_message(claude_runtime, tmp_path, claims_current_input):
    manager, db, session, starts, events = claude_runtime
    path = Path(__file__).resolve().parents[1] / "docs/reference/claude-context-compact-2.1.319.json"
    capture = next(item for item in json.loads(path.read_text())["captures"] if item["scenario"] == "forwarded_child_usage")
    records = capture["intervals"][0]["records"]
    first = next(index for index, row in enumerate(records) if row["frame"].get("uuid") == "13eed936-d2ef-43ce-919e-fce9f11cbdd7")
    native_frames = [row["frame"] for row in records[first:first + 8]]
    assert native_frames[-2]["event"]["type"] == "message_stop"
    assert native_frames[-1]["type"] == "result"
    summary = native_frames[-1]["result"]
    receipt, current = await hold_next(manager, session, tmp_path, 1)
    frames = [{**frame, "session_id": SID} for frame in native_frames]
    frames[-1].update(user_message_uuid=current, user_message_uuids=[current])
    inject(tmp_path, *frames)
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    saved = await db.read_session_result(session.id, receipt.request_id)
    assert saved.missing is None and saved.reply_text() == summary
    live = LiveReply(receipt.request_id, session_id=session.id, backend=session.backend)
    for event in events:
        live.observe(event)
    assert live.missing is None and live.text() == summary

    second, current = await hold_next(manager, session, tmp_path, 2)
    stale = [{**frame, "uuid": f"late-{index}"} for index, frame in enumerate(frames[:-1])]
    message = next(frame for frame in stale if frame["type"] == "assistant")
    if claims_current_input:
        message["user_message_uuid"] = current
    inject(tmp_path, *stale, {**terminal(current), "result": summary})
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    assert (await db.read_session_result(session.id, second.request_id)).missing == "answer_reference_missing"
    assert len(starts) == 1
    assert saved.outcome.final_answer.source.message_id == message["message"]["id"]


@pytest.mark.parametrize("empty", [False, True], ids=["promoted", "empty"])
async def test_claude_versioned_browser_reply_roundtrip(claude_runtime, tmp_path, request, empty):
    from server.users import UserManager
    from tests.session_api import session_client
    from tests.websocket_client import connection, frame

    manager, db, session, _, _ = claude_runtime
    bearer = await UserManager(db).issue_token(session.user_id)
    async with connection(manager, bearer) as browser:
        receipt, current = await hold_next(manager, session, tmp_path, 1)
        answer = assistant(current, "root-message")
        body = "" if empty else "Verified answer"
        answer["message"]["content"] = [{"type": "text", "text": body}] if body else []
        inject(tmp_path, {
            "type": "stream_event", "session_id": SID, "api_message_id": "root-message",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Live preview"}},
        }, answer)
        events = []
        before_terminal = None
        before_page = None
        if body:
            while not events or events[-1]["type"] != "assistant_text":
                event = await frame(browser[1])
                if event["type"] in {"user_message", "attempt_started", "assistant_delta", "assistant_text"}:
                    events.append(event)
            async with session_client(manager, bearer=bearer) as client:
                response = await client.get(f"/api/sessions/{session.id}?view=browser")
                assert response.status_code == 200, response.text
                before_terminal = response.json()
                page = await client.get(f"/api/sessions/{session.id}/messages", params={
                    "before_seq": before_terminal["next_message_seq"], "view": "browser",
                })
                assert page.status_code == 200, page.text
                before_page = page.json()
                assert before_page["messages"] == before_terminal["messages"]
        inject(tmp_path, {**terminal(current), "result": body})
        while True:
            event = await frame(browser[1])
            if event["type"] in {"user_message", "attempt_started", "assistant_delta", "assistant_text", "result"}:
                events.append(event)
            if event["type"] == "result" and event.get("terminal"):
                break
    assert (await receipt.wait()).outcome.status == "success"
    async with session_client(manager, bearer=bearer) as client:
        response = await client.get(f"/api/sessions/{session.id}?view=browser")
        assert response.status_code == 200, response.text
    snapshot = response.json()
    result = events[-1]
    scope = {session.id: "browser-session", receipt.request_id: "browser-request", result["attempt_id"]: "browser-attempt"}
    scope[snapshot["dispatch_state"]["generation"]] = "browser-service"

    def stable(value):
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items() if key not in {"created_at", "duration_ms"}}
        if isinstance(value, list):
            return [stable(item) for item in value]
        if isinstance(value, str):
            return scope.get(value, value.replace(f"/api/sessions/{session.id}/", "/api/sessions/browser-session/"))
        return value

    actual = stable({
        "events": events,
        "messages": snapshot["messages"],
        "next_message_seq": snapshot["next_message_seq"],
    })
    if before_terminal is not None:
        actual["before_terminal"] = stable({key: before_terminal[key] for key in (
            "messages", "next_message_seq", "oldest_loaded_seq", "has_more_messages",
        )})
        actual["older_page"] = stable(before_page)
    path = Path(__file__).resolve().parents[1] / "web/src/lib/versionedReplyReplay.json"
    samples = json.loads(path.read_text()) if path.exists() else {}
    key = "empty" if empty else "promoted"
    if request.config.getoption("--update-ws-fixtures"):
        samples[key] = actual
        path.write_text(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    assert actual == samples[key]


@pytest.mark.parametrize("unlabelled", [None, "delta", "text", "result", "result-input"],
                         ids=["identified", "delta", "text", "result", "result-input"])
async def test_app_chat_uses_only_proved_claude_root_reply(claude_runtime, tmp_path, monkeypatch, unlabelled):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.app_agent import AppAgentManager
    from server.applications import app_scope_token
    from server.routers import applications

    manager, db, seed, _, _ = claude_runtime
    app_manager = ApplicationManager()
    app_manager.bind(manager, db)
    app_agent = AppAgentManager()
    app_agent.bind(manager, db, app_manager)
    monkeypatch.setattr(applications, "_manager", app_manager)
    monkeypatch.setattr(applications, "app_agent_manager", app_agent)
    app_id = "claude-preview"
    await db.save_application(app_id=app_id, name="Claude preview", app_dir=str(tmp_path), created_at=seed.created_at,
        updated_at=seed.created_at, user_id=seed.user_id, agent_id=seed.agent_id, status="ready")
    conversation = await manager.create_session(seed.agent_id, "Preview", str(tmp_path), origin="app", app_id=app_id)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    api = FastAPI()
    api.include_router(applications.static_router)
    prefix = f"/apps/{app_id}/agent"
    headers = {"X-Octopus-App-Token": app_scope_token(app_id)}
    try:
        async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test", headers=headers) as client:
            stream = asyncio.create_task(client.post(f"{prefix}/chat", json={
                "conversation_id": conversation.id, "message": "Check the file",
            }))
            try:
                current = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
                preview = {"type": "stream_event", "api_message_id": "before-tool",
                    "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Checking the file"}}}
                if unlabelled != "delta":
                    preview["session_id"] = SID
                tool = assistant(current, "before-tool")
                tool["message"]["content"] = [{"type": "tool_use", "id": "inspect", "name": "Read", "input": {}}]
                final = assistant(current, "final")
                result = {**terminal(current), "result": ""}
                frames = [preview, tool]
                if unlabelled == "text":
                    progress = assistant(current, "unscoped-progress")
                    progress["message"]["content"] = [{"type": "text", "text": "Unconfirmed provider text"}]
                    for name in ("session_id", "user_message_uuid"):
                        progress.pop(name)
                    frames.append(progress)
                elif unlabelled in {"result", "result-input"}:
                    final["message"]["content"] = [{"type": "text", "text": "Unconfirmed provider text"}]
                    result["result"] = "Unconfirmed provider text"
                    result.pop("user_message_uuid")
                    if unlabelled == "result":
                        result.pop("session_id")
                inject(tmp_path, *frames, final, result)
                response = await asyncio.wait_for(stream, 5)
            finally:
                if not stream.done():
                    stream.cancel()
                    await asyncio.gather(stream, return_exceptions=True)
            assert response.status_code == 200, response.text
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            assert any(event["type"] == "progress" and event["text"] == "Checking the file" for event in events)
            assert not {event["type"] for event in events} & {"delta", "message"}
            request_id = response.headers["X-Octopus-Request-Id"]
            url = f"{prefix}/conversations/{conversation.id}"
            saved = await client.get(f"{url}/requests/{request_id}")
            if unlabelled in {"result", "result-input"}:
                assert events[-1]["type"] == "error" and events[-1]["code"] == "answer_reference_missing"
                assert saved.status_code == 409 and "answer_reference_missing" in saved.text
                committed = await db.read_session_result(conversation.id, request_id)
                assert committed.outcome.status == "success" and committed.missing == "answer_reference_missing"
                if unlabelled == "result":
                    assert committed.outcome.recording_integrity == "incomplete"
                    assert committed.outcome.recording_issues == {"native_answer_source_missing": 1}
            else:
                assert events[-1]["type"] == "done" and events[-1]["reply"] == ""
                assert saved.status_code == 200 and saved.json()["reply"] == ""
            history = await client.get(url)
            assert history.status_code == 200, history.text
            message, = history.json()["messages"]
            assert message["role"] == "user" and message["text"].endswith("Check the file")
            if unlabelled == "text":
                assert all(row["content"] != "Unconfirmed provider text" for row in await db.load_messages(conversation.id))
    finally:
        app_agent.shutdown()
        app_manager.shutdown()


async def test_held_exact_unlabelled_replay_does_not_enter_the_next_reply(claude_runtime, tmp_path, monkeypatch):
    manager, database, session, starts, events = claude_runtime
    source = Path(__file__).resolve().parents[1] / "docs/reference/claude-context-compact-2.1.319.json"
    captured = {record["frame"].get("uuid"): record["frame"]
                for capture in json.loads(source.read_text())["captures"]
                for interval in capture["intervals"] for record in interval["records"]}
    replay = {**captured["31519cb7-55e7-4713-8751-870df7be3074"], "session_id": SID}
    preview = {**captured["6b746c15-41fb-40c4-91fb-028a4dc2935e"], "session_id": SID}
    start = {**captured["13eed936-d2ef-43ce-919e-fce9f11cbdd7"], "session_id": SID}
    stop = {**captured["d3b928a5-74c5-4098-b9a5-ae8c248a3b49"], "session_id": SID}
    assert "user_message_uuid" not in replay and "user_message_uuids" not in replay
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    first = await manager.start_message(session.id, "Open the first reply")
    opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    inject(tmp_path, start, preview, replay, stop, terminal(opening, reply="G0_CLAUDE_SEED_2"))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)
    stale = {**replay, "uuid": "different-block-frame", "message": {**replay["message"],
        "content": [{"type": "text", "text": "Another block with the same message ID"}]}}
    answer = assistant(current, "fresh-answer")
    answer["message"]["content"] = [{"type": "text", "text": "New input answer"}]
    live = LiveReply(second.request_id, backend=session.backend)

    async def observe(event):
        live.observe(event)

    preview_seen, replay_seen = asyncio.Event(), asyncio.Event()
    distinct = {**preview, "uuid": "another-delta-fresh-message", "api_message_id": "fresh-answer", "event": {
        **preview["event"], "delta": {"type": "text_delta", "text": "Another preview"}}}
    processed = HarnessRun._handle_line

    async def witness_replay(run, line):
        await processed(run, line)
        frame_id = json.loads(line).get("uuid")
        if frame_id == distinct["uuid"]:
            preview_seen.set()
        if frame_id == preview["uuid"]:
            replay_seen.set()

    manager.on_broadcast("exact-claude-replay", observe)
    owner = manager._session_owners[id(session)]
    async with asyncio.timeout(2):
        while owner.runtime.current.phase != "stream":
            await asyncio.sleep(.01)
    clock = owner.runtime.current.attempt.clock
    monkeypatch.setattr(HarnessRun, "_handle_line", witness_replay)
    inject(tmp_path, distinct)
    await asyncio.wait_for(preview_seen.wait(), 2)
    last = clock.baseline
    inject(tmp_path, preview)
    await asyncio.wait_for(replay_seen.wait(), 2)
    assert clock.baseline == last
    inject(tmp_path, replay, stale, answer, terminal(current, reply="New input answer"))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    assert len(starts) == 1
    assert (await database.read_session_result(session.id, first.request_id)).fragments == ("G0_CLAUDE_SEED_2",)
    assert (await database.read_session_result(session.id, second.request_id)).reply_text() == live.text() == "New input answer"
    stale_frames = [event for event in events if event.get("content") == "Another block with the same message ID"]
    assert [event.get("request_id") for event in stale_frames] == [first.request_id]
    previews = [(event.get("request_id"), event.get("content")) for event in events if event["type"] == "assistant_delta"]
    assert previews == [(first.request_id, "G0_CLAUDE_SEED_2"), (second.request_id, "Another preview")]
    assert sum(event.get("type") == "assistant_text" and event.get("content") == "G0_CLAUDE_SEED_2"
               for event in events) == 1


async def test_held_routes_old_message_and_task_while_new_input_is_waiting(claude_runtime, tmp_path, monkeypatch):
    manager, database, session, starts, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    first = await manager.start_message(session.id, "Open original task")
    original_input = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    task = assistant(original_input, "old-message", uuid="old-task-frame")
    task["message"]["content"] = [
        {"type": "tool_use", "id": "old-task", "name": "Agent", "input": {}},
        {"type": "tool_use", "id": "old-read", "name": "Read", "input": {}},
    ]
    original_terminal = {"type": "result", "session_id": SID, "subtype": "success", "uuid": "first-terminal"}
    inject(tmp_path, task,
        {"type": "system", "subtype": "task_started", "task_id": "child", "run_id": "first-child-run",
         "tool_use_id": "old-task", "session_id": SID}, original_terminal)
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)

    waiting, release, observed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    write = HarnessRun.write_business_input
    read = HarnessRun._handle_line

    async def hold_second(run, scope, data, **kwargs):
        waiting.set()
        await release.wait()
        await write(run, scope, data, **kwargs)

    monkeypatch.setattr(HarnessRun, "write_business_input", hold_second)

    retry = {"type": "system", "session_id": SID, "subtype": "api_retry", "error_status": 401}
    old_failure = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                   "errors": ["Old attempt: API Error: 401"]}
    late_terminal = {**old_failure, "session_id": SID, "uuid": "late-first-terminal"}
    idle_terminal = {**old_failure, "uuid": "idle-first-terminal"}
    idle_observed = asyncio.Event()
    owner = manager._session_owners[id(session)]
    activity_changes = []

    async def confirm_old_result(run, line):
        native = json.loads(line)
        if native.get("uuid") == "conflict-only":
            clock = owner.runtime.current.attempt.clock
            previous_activity = clock.baseline
            await read(run, line)
            activity_changes.append(clock.baseline - previous_activity)
            return
        await read(run, line)
        if native == retry:
            observed.set()
        if native == idle_terminal:
            idle_observed.set()

    monkeypatch.setattr(HarnessRun, "_handle_line", confirm_old_result)
    inject(tmp_path, idle_terminal)
    await asyncio.wait_for(idle_observed.wait(), 3)
    second = await manager.start_message(session.id, "Write new input after the old result")
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        inject(tmp_path, terminal(original_input), {**old_failure, "session_id": SID,
               "user_message_uuid": original_input}, late_terminal, retry)
        await asyncio.wait_for(observed.wait(), 3)
    finally:
        release.set()
    current = (await inputs(tmp_path, 2))[-1]["input"]["uuid"]
    call = assistant(current, "new-message")
    call["message"]["content"] = [
        {"type": "tool_use", "id": "new-tool", "name": "Read", "input": {}},
        {"type": "tool_use", "id": "old-task", "name": "Read", "input": {}},
    ]
    answer = assistant(current, "new-answer")
    answer["message"]["content"] = [{"type": "text", "text": "The second reply"}]
    inject(tmp_path, original_terminal, late_terminal, idle_terminal, call,
        {key: value for key, value in task.items() if key != "user_message_uuid"},
        {"type": "stream_event", "session_id": SID, "api_message_id": "old-message", "parent_tool_use_id": None,
         "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "old preview"}}},
        {"type": "system", "subtype": "task_notification", "task_id": "child", "run_id": "first-child-run",
         "tool_use_id": "old-task", "status": "completed", "session_id": SID},
        {"type": "user", "uuid": "conflict-only", "session_id": SID, "user_message_uuid": current,
         "message": {"content": [{"type": "tool_result", "tool_use_id": "old-read", "content": "Conflicting alone"}]}},
        {"type": "user", "session_id": SID, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "old-read", "content": "old tool result"},
            {"type": "tool_result", "tool_use_id": "new-tool", "content": "new tool result"},
            {"type": "tool_result", "tool_use_id": "unmatched-tool", "content": "unmatched tool result"}]}},
        {"type": "user", "session_id": SID, "user_message_uuid": current, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "old-task", "content": "Result for the reused raw ID"},
            {"type": "tool_result", "tool_use_id": "old-read", "content": "Conflicting tool result"}]}},
        answer, {**terminal(current, reply="The second reply"), "uuid": "second-terminal"})
    outcome = (await asyncio.wait_for(second.wait(), 3)).outcome
    assert outcome.status == "success" and outcome.message is None
    await wait_dispatch_idle(manager, session.id)

    assert len(starts) == 1
    assert not any(event["type"] == "recovery" for event in events)
    assert not any(event.get("content") == "old preview" for event in events)
    original = await database.read_session_result(session.id, first.request_id)
    old_tool = next(event for event in events if event["type"] == "tool_use" and event.get("tool_use_id") == "old-task")
    updates = [event for event in events if event["type"] == "subagent"]
    assert [event["status"] for event in updates] == ["running", "completed"]
    assert all((event["request_id"], event["attempt_id"]) == (first.request_id, original.attempt_id) for event in updates)
    assert all(event["tool_call_id"] == old_tool["runtime_metadata"]["tool_call_id"] for event in updates)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    for raw_id, content, request_id in [("old-read", "old tool result", first.request_id),
                                        ("new-tool", "new tool result", second.request_id)]:
        tool, tool_result = [row for row in detail.messages if row.tool_use_id == raw_id
                             and row.content not in {"Conflicting tool result", "Conflicting alone"}]
        assert tool_result.content == content
        assert tool.runtime_metadata.tool_call_id == tool_result.runtime_metadata.tool_call_id
        assert tool_result.runtime_metadata.request_id == request_id
    unmatched, = [row for row in detail.messages if row.tool_use_id == "unmatched-tool"]
    assert unmatched.runtime_metadata is None or unmatched.runtime_metadata.request_id == second.request_id
    reused_call, reused_result = [row for row in detail.messages if row.tool_use_id == "old-task"
                                 and row.runtime_metadata.request_id == second.request_id]
    assert reused_call.runtime_metadata.tool_call_id == reused_result.runtime_metadata.tool_call_id
    conflict, = [row for row in detail.messages if row.content == "Conflicting tool result"]
    assert conflict.runtime_metadata is None
    conflict_frame, = [event for event in events if event.get("seq") == conflict.seq]
    assert conflict_frame.get("request_id") is None and conflict_frame.get("attempt_id") is None
    assert activity_changes == [0]
    assert (await database.read_session_result(session.id, second.request_id)).reply_text() == "The second reply"


@pytest.mark.parametrize("reuse_parent_id", [True, False], ids=["reused-parent", "reused-task"])
async def test_held_child_run_and_agent_body_survive_reused_aliases(claude_runtime, tmp_path, reuse_parent_id):
    manager, database, session, _, events = claude_runtime
    source = Path(__file__).resolve().parents[1] / "docs/reference/claude-context-compact-2.1.319.json"
    capture = next(item for item in json.loads(source.read_text())["captures"]
                   if item["scenario"] == "forwarded_child_usage")
    observed = [item["frame"] for item in capture["intervals"][0]["records"] if item["direction"] == "server"]
    late_body = next(frame for frame in observed if frame.get("type") == "assistant" and frame.get("agent_id"))
    wire_start = next(frame for frame in observed if frame.get("subtype") == "task_started"
                      and frame["task_id"] == late_body["agent_id"])
    raw_id, task_id = wire_start["tool_use_id"], wire_start["task_id"]
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    first = await manager.start_message(session.id, "Open child in first request")
    previous = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    first_call = assistant(previous, "captured-first-call")
    first_call["message"]["content"] = [
        {"type": "tool_use", "id": raw_id, "name": "Agent", "input": {}},
        {"type": "tool_use", "id": "large-read", "name": "Read", "input": {}},
    ]
    inject(tmp_path, first_call, {**wire_start, "session_id": SID}, terminal(previous))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)
    second_call = assistant(current, "captured-second-call")
    second_call["message"]["content"] = [{"type": "tool_use", "id": "second-child-tool", "name": "Agent", "input": {}}]
    if reuse_parent_id:
        second_call["message"]["content"].insert(0, {"type": "tool_use", "id": raw_id, "name": "Read", "input": {}})
    large = "x" * 550000
    old_body = {**late_body, "session_id": SID}
    new_body = {**old_body, "uuid": "second-child-answer", "parent_tool_use_id": "second-child-tool",
                "message": {**old_body["message"], "id": "second-child-answer",
                            "content": [{"type": "text", "text": "Second child body"}]}}
    new_start = {**wire_start, "session_id": SID, "user_message_uuid": current, "uuid": "second-child-start",
                 "run_id": "second-child-run", "tool_use_id": "second-child-tool"}
    inject(tmp_path, second_call, *([old_body, new_start] if reuse_parent_id else [new_start, old_body]), new_body,
        {"type": "user", "session_id": SID, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "large-read", "content": large}]}},
        {"type": "system", "subtype": "task_notification", "task_id": task_id, "session_id": SID,
         "run_id": "second-child-run", "status": "completed", "summary": "Second child completed"},
        {"type": "system", "subtype": "task_notification", "task_id": task_id, "session_id": SID,
         "run_id": wire_start["run_id"], "status": "failed", "summary": "Original child failed"},
        terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    original_body, = [row for row in rows if row["content"] == "G0_CHILD_RETURN"]
    current_body, = [event for event in events if event.get("content") == "Second child body"]
    assert current_body["request_id"] == second.request_id
    large_tool, = [row for row in rows if row["content"] == large]
    assert original_body["runtime_metadata"]["request_id"] == large_tool["runtime_metadata"]["request_id"] == first.request_id
    assert "G0_CHILD_RETURN" not in (await database.read_session_result(session.id, first.request_id)).reply_text()
    first_call_id = next(row["runtime_metadata"]["tool_call_id"] for row in rows if row["tool_use_id"] == raw_id)
    second_call_id = next(row["runtime_metadata"]["tool_call_id"] for row in rows if row["tool_use_id"] == "second-child-tool")
    cards = {card.tool_call_id: card for card in (await get_session(manager, session.id, user_id=session.user_id)).subagents}
    assert (cards[first_call_id].status, cards[first_call_id].summary) == ("failed", "Original child failed")
    assert (cards[second_call_id].status, cards[second_call_id].summary) == ("completed", "Second child completed")
    assert any(event.get("summary") == "Second child completed" and event.get("request_id") == second.request_id
               for event in events)


async def test_held_reused_task_and_tool_require_the_written_input(claude_runtime, tmp_path):
    manager, _, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    task = {"type": "system", "task_id": "short", "tool_use_id": "agent", "session_id": SID}
    for index, name in enumerate(("reader", "reviewer"), 1):
        turn = await manager.start_message(session.id, name)
        source = (await inputs(tmp_path, index))[-1]["input"]["uuid"]
        call = assistant(source, f"call-{index}")
        call["message"]["content"] = [{"type": "tool_use", "id": "agent", "name": "Agent", "input": {}}]
        bound = {**task, "user_message_uuid": source}
        inject(tmp_path, call, {**bound, "subtype": "task_started", "subagent_type": name, "prompt": f"Task {index}"},
               *([{**task, "subtype": "task_notification", "status": "failed", "summary": "Ambiguous"}] if index == 2 else []),
               {**bound, "subtype": "task_notification", "status": "completed", "summary": f"Answer {index}"},
               terminal(source))
        assert (await asyncio.wait_for(turn.wait(), 3)).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)
    cards = (await get_session(manager, session.id, user_id=session.user_id)).subagents
    assert {(card.name, card.prompt, card.status, card.summary) for card in cards} == {
        ("reader", "Task 1", "completed", "Answer 1"), ("reviewer", "Task 2", "completed", "Answer 2")}
    assert len({card.tool_call_id for card in cards}) == 2
    assert not any(event.get("summary") == "Ambiguous" for event in events)


async def test_held_task_later_run_id_updates_the_existing_card(claude_runtime, tmp_path):
    manager, _, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    first = await manager.start_message(session.id, "Open a task before its run ID arrives")
    previous = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    call = assistant(previous, "legacy-child-call")
    call["message"]["content"] = [{"type": "tool_use", "id": "legacy-parent", "name": "Agent", "input": {}}]
    task = {"type": "system", "subtype": "task_started", "task_id": "legacy-child", "session_id": SID}
    inject(tmp_path, call, {**task, "tool_use_id": "legacy-parent"}, terminal(previous))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    started, = (await get_session(manager, session.id, user_id=session.user_id)).subagents
    second, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, {**task, "subtype": "task_notification", "run_id": "revealed-run", "status": "completed"},
           terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    completed, = (await get_session(manager, session.id, user_id=session.user_id)).subagents
    assert completed.status == "completed" and completed.tool_call_id == started.tool_call_id
    ending, = [event for event in events if event["type"] == "subagent" and event["status"] == "completed"]
    assert ending["request_id"] == first.request_id


async def test_held_unattributed_tool_observations_use_the_connection_across_writes(claude_runtime, tmp_path, monkeypatch):
    manager, database, session, starts, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    first = await manager.start_message(session.id, "Use an original tool ID")
    previous = (await inputs(tmp_path, 1))[0]["input"]["uuid"]

    def call(input_id, message):
        frame = assistant(input_id, message)
        frame["message"]["content"] = [{"type": "tool_use", "id": "repeated", "name": "Read", "input": {}}]
        return frame

    inject(tmp_path, call(previous, "first-use"), terminal(previous))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, call(current, "reused-tool"), terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)

    waiting, release = asyncio.Event(), asyncio.Event()
    write = HarnessRun.write_business_input
    read = HarnessRun._handle_line
    owner = manager._session_owners[id(session)]
    seen, activity_changes = asyncio.Queue(), []

    async def hold_write(run, scope, data, **kwargs):
        waiting.set()
        await release.wait()
        await write(run, scope, data, **kwargs)

    async def observe_tool_result(run, line):
        frame = json.loads(line)
        if frame.get("type") != "user" or "message" not in frame:
            return await read(run, line)
        execution = owner.runtime.current
        attempt = execution.attempt if execution is not None else None
        before = attempt.clock.baseline if attempt is not None else None
        await read(run, line)
        if attempt is not None:
            activity_changes.append((before, attempt.clock.baseline))
        seen.put_nowait(frame["message"]["content"][0]["content"])

    async def observe_at(label):
        inject(tmp_path, {"type": "user", "session_id": SID, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "repeated", "content": label}]}})
        assert await asyncio.wait_for(seen.get(), 3) == label

    monkeypatch.setattr(HarnessRun, "write_business_input", hold_write)
    monkeypatch.setattr(HarnessRun, "_handle_line", observe_tool_result)
    labels = ["Between attempts", "Before the third write", "After the third write"]
    await observe_at(labels[0])
    third = await manager.start_message(session.id, "Reuse the connection again")
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        await observe_at(labels[1])
    finally:
        release.set()
    opening = (await inputs(tmp_path, 3))[-1]["input"]["uuid"]
    await observe_at(labels[2])
    inject(tmp_path, terminal(opening))
    assert (await asyncio.wait_for(third.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert len(starts) == 1
    assert len(activity_changes) == 2 and all(before == after for before, after in activity_changes)
    rows = [row for row in await database.load_messages(session.id) if row["content"] in labels]
    assert [row["content"] for row in rows] == labels
    assert all(row["runtime_metadata"] is None for row in rows)
    assert all(event.get("request_id") is None and event.get("attempt_id") is None
               for event in events if event.get("content") in labels)


async def test_held_observation_cannot_extend_live_reply_before_its_business_terminal(claude_runtime, tmp_path, monkeypatch):
    manager, database, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    sent, release, late_published = asyncio.Event(), asyncio.Event(), asyncio.Event()
    write = HarnessRun.write_business_input
    live = LiveReply("original", backend=session.backend)

    async def hold_write(run, scope, data, **kwargs):
        await write(run, scope, data, **kwargs)
        sent.set()
        await release.wait()

    async def consume(frame):
        live.observe(frame)
        if frame.get("content") == "Observation after the native result":
            late_published.set()

    monkeypatch.setattr(HarnessRun, "write_business_input", hold_write)
    manager.on_broadcast("live-claude-reply", consume)
    receipt = await manager.start_message(session.id, "Original request", request_id=live.request_id)
    try:
        await asyncio.wait_for(sent.wait(), 3)
        current = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        answer = assistant(current, "root-answer")
        answer["message"]["content"] = [{"type": "text", "text": "Original answer"}]
        late = assistant(current, "late-body")
        late["message"]["content"] = [{"type": "text", "text": "Observation after the native result"}]
        child = assistant(current, "child-body", parent_tool_use_id="child-tool")
        child["message"]["content"] = [{"type": "text", "text": "Child observation"}]
        inject(tmp_path, answer, child, terminal(current, reply="Original answer"), late)
        await asyncio.wait_for(late_published.wait(), 3)
        assert not any(event.get("terminal") for event in events)
        assert live.text() == ""
    finally:
        release.set()
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    result = await database.read_session_result(session.id, receipt.request_id)
    assert result.reply_text() == live.text() == "Original answer"
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert any(row.content == "Observation after the native result" for row in detail.messages)
    assert any(row.content == "Child observation" for row in detail.messages)


@pytest.mark.parametrize("positions", [0, 1, 3])
async def test_hidden_position_cannot_take_the_last_visible_publication_slot(claude_runtime, tmp_path, monkeypatch, positions):
    manager, database, session, _, events = claude_runtime
    monkeypatch.setattr(publication, "_MAX_PUBLICATIONS", 2)
    monkeypatch.setattr(owner_runtime, "_MAX_DEFERRED_STREAM_FRAMES", 4)
    blocked, release = asyncio.Event(), asyncio.Event()
    fragments = [f"Visible block {i}" for i in range(6)]

    async def hold_first(event):
        if event.get("content") == fragments[0]:
            blocked.set()
            await release.wait()

    manager.on_broadcast("hold-first", hold_first)
    receipt, current = await hold_next(manager, session, tmp_path, 1)
    answers = []
    for i, text in enumerate(fragments):
        answer = assistant(current, "blocked-prefix", uuid=f"visible-{i}")
        answer["message"]["content"] = [{"type": "text", "text": text}]
        answers.append(answer)
    answers[1]["message"]["content"][:0] = [{"type": "thinking", "thinking": f"Hidden {i}"} for i in range(positions)]
    try:
        # Establish the context sample before filling the two delivery slots.
        sample = assistant(current, "blocked-prefix", uuid="context-sample")
        inject(tmp_path, sample)
        async with asyncio.timeout(3):
            while not any(event.get("type") == "context_state" for event in events):
                await asyncio.sleep(.01)
        inject(tmp_path, answers[0])
        await asyncio.wait_for(blocked.wait(), 3)
        # One publisher slot and four deferred slots remain for five bodies.
        inject(tmp_path, *answers[1:])
        async with asyncio.timeout(3):
            while not any(row["content"] == fragments[-1] for row in await database.load_messages(session.id)):
                await asyncio.sleep(.01)
        inject(tmp_path, terminal(current, reply="\n\n".join(fragments)))
        async with asyncio.timeout(3):
            while await database.get_committed_terminal(session.id, receipt.request_id) is None:
                await asyncio.sleep(.01)
        await manager.await_session_execution(session.id, timeout=.5)
        assert receipt.completion is None
    finally:
        release.set()
    completion = await asyncio.wait_for(receipt.wait(), 3)
    assert completion.notification_state == "delivered"
    assert sum(event.get("type") == "hidden_record" for event in events) == min(positions, 2)
    assert ["terminal" if event.get("terminal") else event["content"] for event in events
            if event.get("terminal") or event.get("content") in fragments] == [*fragments, "terminal"]


@pytest.mark.parametrize("body_size,notification_limit,hidden_count", [(24, None, 0), (600_000, None, 0), (24, 2, 0), (24, 4, 5)],
                         ids=["small", "large", "exhausted", "hidden-prefix"])
async def test_held_observation_backpressure_preserves_current_root_before_deadline(
    claude_runtime, tmp_path, monkeypatch, body_size, notification_limit, hidden_count,
):
    manager, database, session, _, events = claude_runtime
    first = await manager.start_message(session.id, "Establish held history")
    assert (await first.wait()).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    previous = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    monkeypatch.setattr(settings, "turn_max_seconds", 2)
    if notification_limit is not None:
        monkeypatch.setattr(owner_runtime, "_MAX_DEFERRED_STREAM_FRAMES", notification_limit)
    second, current = await hold_next(manager, session, tmp_path, 2)
    publishing, release = asyncio.Event(), asyncio.Event()

    async def block_publication(event):
        if (event.get("tool_input") or {}).get("delivery_id") == "deadline-barrier":
            publishing.set()
            await release.wait()

    manager.on_broadcast("held-deadline-publication", block_publication)
    try:
        # The oversized barrier needs the whole publisher. The first stdin
        # write does not imply delivery of the opening dispatch observations.
        barrier = "X" * 1024**2
        async with asyncio.timeout(1):
            while True:
                try:
                    assert await manager.retain_result_notice(session.id, "deadline-barrier", barrier)
                    break
                except SessionMailboxFull:
                    await asyncio.sleep(.01)
        await asyncio.wait_for(publishing.wait(), 3)
        late = assistant(previous, "old-while-publisher-blocked")
        late["message"]["content"] = [{"type": "text", "text": "Original late observation"}]
        fragments = [str(index) * body_size for index in range(4)]
        answers = [assistant(current, "current-while-publisher-blocked", uuid=f"root-block-{index}")
                   for index in range(len(fragments))]
        for answer, fragment in zip(answers, fragments, strict=True):
            answer["message"]["content"] = [{"type": "text", "text": fragment}]
        later = assistant(previous, "later-while-publisher-blocked")
        later["message"]["content"] = [{"type": "text", "text": "Another original observation"}]
        owner = manager._session_owners[id(session)]
        deadline = owner.runtime.current.settlement.overall_deadline
        if hidden_count:
            answers[0]["message"]["content"][:0] = [
                {"type": "thinking", "thinking": f"Hidden {i}"} for i in range(hidden_count)]
        inject(tmp_path, late, *answers, terminal(current, reply="\n\n".join(fragments)))
        async with asyncio.timeout(3):
            while (outcome := await database.get_committed_terminal(session.id, second.request_id)) is None:
                await asyncio.sleep(.01)
        assert outcome["status"] == "success"
        await manager.await_session_execution(session.id, timeout=.5)
        assert second.completion is None
        assert not any(event.get("terminal") and event.get("request_id") == second.request_id for event in events)
        inject(tmp_path, later)
        async with asyncio.timeout(3):
            while not any(row["content"] == "Another original observation"
                          for row in await database.load_messages(session.id)):
                await asyncio.sleep(.01)
        await asyncio.sleep(max(0, deadline - time.monotonic()) + .02)
    finally:
        release.set()
    completion = await asyncio.wait_for(second.wait(), 3)
    assert completion.outcome.status == "success"
    assert (await database.read_session_result(session.id, second.request_id)).fragments == tuple(fragments)
    await wait_dispatch_idle(manager, session.id)
    published = []
    for event in events:
        if event.get("terminal") and event.get("request_id") == second.request_id:
            published.append("terminal")
        elif event.get("content") in ["Original late observation", *fragments, "Another original observation"]:
            published.append(event["content"])
    if hidden_count:
        saved = await database.load_messages(session.id)
        assert sum(row["type"] == "thinking" for row in saved) == hidden_count
    if notification_limit is None or notification_limit >= len(fragments):
        assert completion.notification_state == "delivered"
        assert published == ["Original late observation", *fragments, "terminal", "Another original observation"]
    else:
        assert completion.notification_state == "failed"
        assert published == ["Original late observation", *fragments[:notification_limit], "Another original observation"]


@pytest.mark.parametrize("turn_limit,code", [(1, "turn_timeout"), (0, "native_collection_incomplete")],
                         ids=["overall", "collection"])
async def test_claude_root_result_keeps_deadline_for_pending_stdin_drain(
    claude_runtime, tmp_path, monkeypatch, turn_limit, code,
):
    manager, database, session, _, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_max_seconds", turn_limit)
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    drain = asyncio.StreamWriter.drain
    release, cancelled, parsed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read = HarnessRun._handle_line

    async def hold_drain(writer):
        await drain(writer)
        backend = session._run.backend
        if backend is not None and backend._process is not None and writer is backend._process.stdin:
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    async def observe_result(run, line):
        await read(run, line)
        if json.loads(line)["type"] == "result":
            parsed.set()

    monkeypatch.setattr(asyncio.StreamWriter, "drain", hold_drain)
    monkeypatch.setattr(HarnessRun, "_handle_line", observe_result)
    receipt = await manager.start_message(session.id, "Write without confirming drain")
    try:
        current = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        run = session._run.backend
        inject(tmp_path, terminal(current))
        await asyncio.wait_for(parsed.wait(), 1)
        await asyncio.wait_for(cancelled.wait(), 3)
        completion = await asyncio.wait_for(receipt.wait(), 3)
        assert completion.outcome.status == "failed" and completion.outcome.code == code
        assert (await database.get_committed_terminal(session.id, receipt.request_id))["code"] == code
        await asyncio.wait_for(run.wait_retirement(), 3)
    finally:
        release.set()


@pytest.mark.parametrize("operation", ["drain", "history"])
@pytest.mark.parametrize("late", [False, True], ids=["on-time", "late"])
async def test_claude_completion_deadline_uses_original_io_time_with_owner_paused(
    claude_runtime, tmp_path, monkeypatch, operation, late,
):
    manager, database, session, _, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_max_seconds", 1)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    io_entered, release_io, owner_paused, release_owner = (asyncio.Event() for _ in range(4))
    drain = asyncio.StreamWriter.drain
    record = HarnessRun.record_installed_input
    deadline = owner_runtime.OwnerRuntime._deadline

    async def pause_drain(writer):
        await drain(writer)
        backend = session._run.backend
        if backend is not None and backend._process is not None and writer is backend._process.stdin:
            io_entered.set()
            await release_io.wait()

    async def pause_history(run, **kwargs):
        if run.native_attempt_ended_at is not None:
            io_entered.set()
            await release_io.wait()
        await record(run, **kwargs)

    async def pause_owner(runtime, execution):
        if runtime.owner.session is session and execution.attempt is not None and (
                execution.attempt.backend.native_attempt_ended_at is not None):
            owner_paused.set()
            await release_owner.wait()
        await deadline(runtime, execution)

    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_deadline", pause_owner)
    if operation == "drain":
        monkeypatch.setattr(asyncio.StreamWriter, "drain", pause_drain)
    else:
        monkeypatch.setattr(HarnessRun, "record_installed_input", pause_history)
    receipt = await manager.start_message(session.id, "Delay the Owner past the deadline")
    try:
        current = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        run = session._run.backend
        execution = manager._session_owners[id(session)].runtime.current
        cap = execution.settlement.overall_deadline
        inject(tmp_path, terminal(current))
        if operation == "history":
            await asyncio.wait_for(io_entered.wait(), 2)
            manager._session_owners[id(session)].wake()
        await asyncio.wait_for(owner_paused.wait(), 2)
        await asyncio.wait_for(io_entered.wait(), 2)
        assert run.native_attempt_ended_at < cap
        if late:
            await asyncio.sleep(max(0, cap - time.monotonic()) + .02)
        release_io.set()
        async with asyncio.timeout(2):
            while not run._stream_closed or not execution.operation.done():
                await asyncio.sleep(.005)
        assert (time.monotonic() > cap) == late
        if not late:
            await asyncio.sleep(max(0, cap - time.monotonic()) + .02)
    finally:
        release_io.set()
        release_owner.set()
    result = await asyncio.wait_for(receipt.wait(), 3)
    saved = await database.get_committed_terminal(session.id, receipt.request_id)
    assert result.outcome.status == saved["status"] == ("failed" if late else "success")
    if late:
        assert saved["code"] == "turn_timeout"


async def test_claude_preparing_steer_does_not_delay_a_completed_root(claude_runtime, tmp_path, monkeypatch):
    manager, database, session, starts, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_max_seconds", 1)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    preparing, release_preparation, preparation_exited, owner_paused, release_owner = (asyncio.Event() for _ in range(5))
    prepare = owner_runtime.OwnerRuntime._prepare_steer
    deadline = owner_runtime.OwnerRuntime._deadline

    async def pause_preparation(runtime, *args):
        prepared = await prepare(runtime, *args)
        preparing.set()
        try:
            await release_preparation.wait()
            return prepared
        finally:
            preparation_exited.set()

    async def pause_owner(runtime, execution):
        if runtime.owner.session is session and execution.attempt is not None and (
                execution.attempt.backend.native_attempt_ended_at is not None):
            owner_paused.set()
            await release_owner.wait()
        await deadline(runtime, execution)

    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_prepare_steer", pause_preparation)
    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_deadline", pause_owner)
    first = await manager.start_message(session.id, "Complete the original root")
    try:
        opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        owner = manager._session_owners[id(session)]
        execution = owner.runtime.current
        async with asyncio.timeout(2):
            while not session._steer_open:
                await asyncio.sleep(.01)
        steer = await manager.start_message(session.id, "Send as the successor", steerable=True)
        assert steer.disposition == "steered"
        await asyncio.wait_for(preparing.wait(), 2)
        inject(tmp_path, terminal(opening))
        await asyncio.wait_for(owner_paused.wait(), 2)
        cap = execution.settlement.overall_deadline
        run = execution.attempt.backend
        async with asyncio.timeout(2):
            while run.native_output_collected_at is None:
                await asyncio.sleep(.005)
        assert run.native_output_collected_at < cap
        await asyncio.sleep(max(0, cap - time.monotonic()) + .02)
        release_owner.set()
        original = await asyncio.wait_for(first.wait(), 3)
        assert original.outcome.status == "success"
        assert (await database.get_committed_terminal(session.id, first.request_id))["status"] == "success"
        assert preparation_exited.is_set()
        successor = (await inputs(tmp_path, 2))[1]["input"]
        assert successor["message"]["content"] == "Send as the successor"
        inject(tmp_path, terminal(successor["uuid"]))
        assert (await asyncio.wait_for(steer.wait(), 3)).outcome.status == "success"
        assert len(starts) == 1
    finally:
        release_preparation.set()
        release_owner.set()


@pytest.mark.parametrize("claimed", [False, True])
async def test_claude_requeued_steer_can_be_withdrawn_before_terminal_delivery(
    claude_runtime, tmp_path, monkeypatch, claimed,
):
    manager, database, session, _, _ = claude_runtime
    app = ApplicationManager()
    (tmp_path / "index.html").write_text("<p>Built by the root</p>")
    await database.save_application(
        app_id="root-build", name="Root build", app_dir=str(tmp_path),
        created_at=session.created_at, updated_at=session.created_at, user_id=session.user_id, session_id=session.id,
    )
    app.bind(manager, database)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    preparing, terminal_waiting, release_preparation, release_terminal = (asyncio.Event() for _ in range(4))
    prepare = owner_runtime.OwnerRuntime._prepare_steer

    async def hold_preparation(runtime, *args):
        prepared = await prepare(runtime, *args) if claimed else None
        preparing.set()
        await release_preparation.wait()
        return prepared if claimed else await prepare(runtime, *args)

    async def hold_terminal(event):
        if event.get("terminal") and event.get("request_id") == first.request_id:
            terminal_waiting.set()
            await release_terminal.wait()

    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_prepare_steer", hold_preparation)
    first = await manager.start_message(session.id, "Complete while a correction is preparing")
    manager.on_broadcast("withdraw-requeued-claude-input", hold_terminal)
    try:
        opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        async with asyncio.timeout(2):
            while not session._steer_open:
                await asyncio.sleep(.01)
        steer = await manager.start_message(session.id, "Withdraw this unsent correction", steerable=True, client_request_id="first")
        assert steer.disposition == "steered"
        await asyncio.wait_for(preparing.wait(), 2)
        waiting = await manager.start_message(session.id, "Another correction", steerable=True, client_request_id="second")
        assert waiting.disposition == "steered"
        before = await database.get_submission_for_request(session.id, steer.request_id)
        assert (before["execution_state"], before["execution_owner"]) == (
            ("running", first.request_id) if claimed else ("pending", None)
        )
        inject(tmp_path, terminal(opening))
        await asyncio.wait_for(terminal_waiting.wait(), 2)
        assert first.completion is None
        for key, receipt in (("first", steer), ("second", waiting)):
            row = await database.get_submission_for_request(session.id, receipt.request_id)
            assert (row["execution_state"], row["delivery_state"], row["execution_owner"]) == ("pending", "none", None)
            assert row["receipt"]["disposition"] == "steered"
            status = await get_submission_status(manager, session.id, key, user_id=session.user_id)
            assert (status["request_id"], status["disposition"]) == (receipt.request_id, "accepted")
            assert await manager.cancel_request(session.id, receipt.request_id)
            withdrawn = await asyncio.wait_for(receipt.wait(), 2)
            assert withdrawn.state == "withdrawn" and withdrawn.request_id == receipt.request_id
        release_terminal.set()
        assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
        async with asyncio.timeout(3):
            while (build := await database.get_application("root-build"))["status"] == "building":
                await asyncio.sleep(.01)
        assert build["status"] == "ready" and build["last_built_at"] is not None
    finally:
        release_preparation.set()
        release_terminal.set()
        app.shutdown()
    await wait_dispatch_idle(manager, session.id)
    await manager.stop_all_held_processes()
    restarted = SessionManager()
    try:
        await restarted.initialize(database, previous_writers_retired=True)
        for receipt in (steer, waiting):
            stored = await database.get_submission_for_request(session.id, receipt.request_id)
            assert (stored["execution_state"], stored["delivery_state"], stored["execution_owner"]) == (
                "withdrawn", "none", receipt.request_id)
        assert len(await inputs(tmp_path, 1)) == 1
    finally:
        await restarted.close_session_owners()


@pytest.mark.parametrize("case", [
    "withdraw_before_result", "withdraw_after_stop", "owner_failure",
    "owner_failure_with_queued_steer", "withdraw_during_retirement",
])
async def test_claude_unsent_steer_does_not_own_build_projection(claude_runtime, tmp_path, monkeypatch, case):
    from server.app_backends import backend_supervisor

    retiring = case == "withdraw_during_retirement"
    owner_failure = retiring or case.startswith("owner_failure")
    manager, database, session, _, _ = claude_runtime
    app = ApplicationManager()
    app_dir = tmp_path / "build"
    app_dir.mkdir()
    (app_dir / "index.html").write_text("<p>The root build</p>")
    now = datetime.now(UTC).isoformat()
    await database.save_application(app_id="root-build", name="Root build", app_dir=str(app_dir),
                                    created_at=now, updated_at=now, user_id=session.user_id, session_id=session.id)
    if retiring:
        session.origin = "application"
        session.app_id = "root-build"
    app.bind(manager, database)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    prepared, release, terminal_committed, release_commit, projected, withdrew = (asyncio.Event() for _ in range(6))
    stopping, release_stop, release_withdrawal, release_root_observer, rebuilt = (asyncio.Event() for _ in range(5))
    prepare_steer = owner_runtime.OwnerRuntime._prepare_steer
    record_terminal, commit = database.record_terminal, database.conn.commit
    stop = HarnessRun.stop
    committing_root = False

    async def hold_steer(runtime, *args):
        result = await prepare_steer(runtime, *args)
        prepared.set()
        await release.wait()
        return result

    async def fail_after_output_closed(reader, stream, wake):
        # Fail the product reader after the native prefix has been consumed.
        async for _ in stream:
            pass
        raise RuntimeError("Controlled reader error after native output")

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
            terminal_committed.set()
            await release_commit.wait()

    async def observe_completion(session_id, completion):
        if retiring:
            if completion.input_request_id == root.request_id:
                await release_root_observer.wait()
            elif completion.input_request_id == steer.request_id:
                await release_withdrawal.wait()
        await app._on_completion(session_id, completion)
        if completion.input_request_id == root.request_id:
            projected.set()
        if completion.input_request_id == steer.request_id:
            withdrew.set()

    async def hold_original_stop(run):
        if run is backend:
            stopping.set()
            await release_stop.wait()
        await stop(run)

    orig_reopen = backend_supervisor.reopen_after_build

    def observe_reopen(app_id, app_dir, **kwargs):
        orig_reopen(app_id, app_dir, **kwargs)
        assert not rebuilt.is_set()
        rebuilt.set()

    manager.on_request_complete(app.BROADCAST_KEY, observe_completion)
    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_prepare_steer", hold_steer)
    if owner_failure:
        if retiring:
            monkeypatch.setattr(HarnessRun, "stop", hold_original_stop)
            monkeypatch.setattr(backend_supervisor, "reopen_after_build", observe_reopen)
        else:
            monkeypatch.setattr(owner_runtime.RuntimeReader, "read", fail_after_output_closed)
        monkeypatch.setattr(database, "record_terminal", mark_terminal)
        monkeypatch.setattr(database.conn, "commit", hold_commit)
    try:
        root = await manager.start_message(session.id, "Build the application")
        opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        backend = session._run.backend
        async with asyncio.timeout(3):
            while not session._steer_open:
                await asyncio.sleep(.01)
        steer = await manager.start_message(session.id, "Correction to withdraw", steerable=True)
        assert steer.disposition == "steered"
        await asyncio.wait_for(prepared.wait(), 3)
        owner = manager._session_owners[id(session)]
        queued = None
        if case == "owner_failure_with_queued_steer":
            queued = await manager.start_message(session.id, "Wait behind the preparing correction", steerable=True)
            assert queued.disposition == "steered"
            saved = await database.get_submission_for_request(session.id, queued.request_id)
            assert (saved["execution_state"], saved["delivery_state"], saved["execution_owner"]) == ("pending", "none", None)
        if case == "withdraw_before_result" or retiring:
            assert await manager.cancel_request(session.id, steer.request_id)
            release.set()
            if not retiring:
                await asyncio.wait_for(withdrew.wait(), 3)
                assert (await database.get_application("root-build"))["status"] == "building"
        if case == "withdraw_after_stop":
            assert await manager.interrupt(session.id)
            release.set()
            await asyncio.wait_for(projected.wait(), 3)
            assert (await database.get_application("root-build"))["status"] == "building"
            assert await manager.cancel_request(session.id, steer.request_id)
        else:
            inject(tmp_path, terminal(opening))
        if owner_failure:
            await asyncio.wait_for(terminal_committed.wait(), 3)
            owner.task.cancel()
            await asyncio.sleep(0)
            release_commit.set()
        if retiring:
            await asyncio.wait_for(stopping.wait(), 3)
            assert backend._process.returncode is None
            assert (await database.get_committed_terminal(session.id, root.request_id))["status"] == "success"
            release_withdrawal.set()
            await asyncio.wait_for(withdrew.wait(), 3)
            assert (await database.get_application("root-build"))["status"] == "building"
            assert not rebuilt.is_set()
            release_root_observer.set()
            release_stop.set()
        root_done, steer_done = await asyncio.wait_for(asyncio.gather(root.wait(), steer.wait()), 3)
        assert root_done.recording_state == "committed"
        expected_outcome = {
            "withdraw_after_stop": "interrupted", "withdraw_before_result": "success", "withdraw_during_retirement": "success",
        }.get(case, "failed")
        assert root_done.outcome.status == expected_outcome
        assert steer_done.state == "withdrawn"
        if owner_failure and not retiring:
            assert steer.request_id in root_done.ended_owner_inputs
            assert root_done.notification_state == "unavailable"
        if queued is not None:
            queued_done = await asyncio.wait_for(queued.wait(), 3)
            assert queued_done.state == "withdrawn"
            assert queued_done.notification_state == "unavailable"
            assert queued.request_id in root_done.ended_owner_inputs
            stored_queued = await database.get_submission_for_request(session.id, queued.request_id)
            assert (stored_queued["execution_state"], stored_queued["delivery_state"], stored_queued["terminal"]) == (
                "withdrawn", "none", None)
        stored = await database.get_submission_for_request(session.id, steer.request_id)
        assert (stored["execution_state"], stored["delivery_state"]) == ("withdrawn", "none")
        if case != "withdraw_after_stop":
            assert stored["execution_owner"] == root.request_id
        assert stored["terminal"] is None
        await asyncio.wait_for(projected.wait(), 3)
        await asyncio.wait_for(withdrew.wait(), 3)
        assert (await database.get_application("root-build"))["status"] == "ready"
        if retiring:
            await asyncio.wait_for(rebuilt.wait(), 3)
        assert len(await inputs(tmp_path, 1)) == 1
    finally:
        release_commit.set()
        release.set()
        release_stop.set()
        release_withdrawal.set()
        release_root_observer.set()
        app.shutdown()


@pytest.mark.parametrize("wait_at,writes,delivery", [
    ("process_note", 1, "none"), ("delivery_reserved", 1, "none"), ("before_stdin", 1, "none"),
    ("stdin_drain", 2, "unknown"), ("delivery_confirmed", 2, "confirmed"),
])
async def test_claude_overall_timeout_cancels_original_steer_write(
    claude_runtime, tmp_path, monkeypatch, wait_at, writes, delivery,
):
    manager, database, session, _, _ = claude_runtime
    monkeypatch.setattr(settings, "turn_max_seconds", 1)
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    waiting, cancelled, release = (asyncio.Event() for _ in range(3))
    drain = asyncio.StreamWriter.drain
    first = await manager.start_message(session.id, "Complete while the inline writer is waiting")
    initial = (await inputs(tmp_path, 1))[0]["input"]
    async with asyncio.timeout(2):
        while not session._steer_open:
            await asyncio.sleep(.01)
    run = session._run.backend
    execution = manager._session_owners[id(session)].runtime.current
    writer = run._process.stdin
    note_process = database.note_submission_process
    set_delivery = database.set_steer_delivery
    authorize = HarnessRun.authorize_input

    async def wait_for_retirement():
        waiting.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def pause_process_note(session_id, owner, group):
        if owner == first.request_id:
            await wait_for_retirement()
        await note_process(session_id, owner, group)

    async def pause_stdin_drain(stream):
        await drain(stream)
        if stream is writer:
            await wait_for_retirement()

    async def pause_before_stdin(backend):
        if backend is run:
            await wait_for_retirement()
        await authorize(backend)

    async def pause_after_delivery_commit(session_id, request_id, *, confirmed):
        available = await set_delivery(session_id, request_id, confirmed=confirmed)
        if confirmed == (wait_at == "delivery_confirmed"):
            await wait_for_retirement()
        return available

    if wait_at == "process_note":
        monkeypatch.setattr(database, "note_submission_process", pause_process_note)
    elif wait_at == "stdin_drain":
        monkeypatch.setattr(asyncio.StreamWriter, "drain", pause_stdin_drain)
    elif wait_at == "before_stdin":
        monkeypatch.setattr(HarnessRun, "authorize_input", pause_before_stdin)
    else:
        monkeypatch.setattr(database, "set_steer_delivery", pause_after_delivery_commit)
    steer = await manager.start_message(session.id, "Inline input with a waiting writer", steerable=True)
    assert steer.disposition == "steered"
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        await inputs(tmp_path, writes)
        inject(tmp_path, terminal(initial["uuid"]))
        await asyncio.wait_for(run.wait_retirement(), 3)
        assert run.native_attempt_ended_at < execution.settlement.overall_deadline
        await asyncio.wait_for(cancelled.wait(), .5)
        result = await asyncio.wait_for(first.wait(), 3)
        assert (result.outcome.status, result.outcome.code) == ("failed", "turn_timeout")
        assert (await database.get_committed_terminal(session.id, first.request_id))["code"] == "turn_timeout"
        inline = await asyncio.wait_for(steer.wait(), 2)
        stored = await database.get_submission_for_request(session.id, steer.request_id)
        status = await get_submission_status(manager, session.id, steer.request_id, user_id=session.user_id)
        assert stored["delivery_state"] == delivery
        assert status["execution"]["delivery_state"] == delivery
        if delivery == "none":
            assert (inline.state, inline.reason, inline.request_id) == ("withdrawn", "steer_not_sent", steer.request_id)
            assert stored["execution_state"] == "withdrawn"
            assert status["execution"]["state"] == "withdrawn" and "outcome" not in status
        elif delivery == "confirmed":
            assert inline.state == "completed" and inline.request_id == first.request_id
            assert inline.outcome.code == "turn_timeout" and stored["execution_state"] == "done"
            assert status["outcome"]["code"] == "turn_timeout"
        else:
            assert (inline.state, inline.reason) == ("unavailable", "steer_delivery_unknown")
            assert stored["execution_state"] == "unknown"
        assert len(await inputs(tmp_path, writes)) == writes
        next_request = await manager.start_message(session.id, "Start with the original writer retired")
        successor = (await inputs(tmp_path, writes + 1))[-1]["input"]
        assert successor["message"]["content"] == "Start with the original writer retired"
        inject(tmp_path, terminal(successor["uuid"]))
        assert (await asyncio.wait_for(next_request.wait(), 3)).outcome.status == "success"
    finally:
        release.set()


@pytest.mark.parametrize("wait_at,writes,delivery,state", [
    ("preparing", 1, "none", "withdrawn"),
    ("message_committed", 1, "none", "withdrawn"),
    ("delivery_reserved", 1, "none", "withdrawn"),
    ("stdin_drain", 2, "unknown", "unknown"),
    ("delivery_confirmed", 2, "confirmed", "unknown"),
    ("stdin_drain", 2, "unknown", "busy"),
    ("delivery_confirmed", 2, "confirmed", "busy"),
    ("delivery_reserved", 1, "unknown", "busy"),
    ("terminal_committed", 2, "confirmed", "done"),
])
async def test_failed_claude_owner_settles_original_steer_before_receipt(
    claude_runtime, tmp_path, monkeypatch, wait_at, writes, delivery, state,
):
    manager, database, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    root = await manager.start_message(session.id, "Start the carrier")
    opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    async with asyncio.timeout(3):
        while not session._steer_open:
            await asyncio.sleep(.01)
    owner = manager._session_owners[id(session)]
    run = session._run.backend
    writer = run._process.stdin
    entered, cancelled, release = (asyncio.Event() for _ in range(3))
    set_delivery = database.set_steer_delivery
    drain = asyncio.StreamWriter.drain
    record_terminal = database.record_terminal
    record_request = database.record_request
    commit = database.conn.commit
    prepare_steer = owner_runtime.OwnerRuntime._prepare_steer
    committing_terminal = False
    timed_out = asyncio.Event()
    if state == "busy":
        transaction = database.transaction

        @asynccontextmanager
        async def contend_for_settlement(**kwargs):
            if (asyncio.current_task() is owner.state_cleanup and kwargs.get("lock_timeout") == 5.0
                    and not timed_out.is_set()):
                async with database._write_lock:
                    try:
                        async with transaction(**{**kwargs, "lock_timeout": .05}):
                            pytest.fail("Settlement acquired the held transaction lock")
                    except DatabaseBusy:
                        timed_out.set()
                        raise
            async with transaction(**kwargs) as tx:
                yield tx

        monkeypatch.setattr(database, "transaction", contend_for_settlement)

    async def hold_writer():
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    async def hold_delivery(session_id, request_id, *, confirmed):
        available = await set_delivery(session_id, request_id, confirmed=confirmed)
        if confirmed == (wait_at == "delivery_confirmed"):
            await hold_writer()
        return available

    async def hold_drain(stream):
        await drain(stream)
        if stream is writer:
            await hold_writer()

    async def hold_preparation(runtime, *args):
        prepared = await prepare_steer(runtime, *args)
        entered.set()
        await release.wait()
        return prepared

    async def mark_terminal(**message):
        nonlocal committing_terminal
        committing_terminal = message["request_id"] == root.request_id
        try:
            return await record_terminal(**message)
        finally:
            committing_terminal = False

    async def hold_terminal_commit():
        await commit()
        if committing_terminal:
            entered.set()
            await release.wait()

    async def mark_steer_message(**message):
        nonlocal committing_terminal
        committing_terminal = message["content"] == "Captured correction"
        try:
            return await record_request(**message)
        finally:
            committing_terminal = False

    if wait_at == "terminal_committed":
        monkeypatch.setattr(database, "record_terminal", mark_terminal)
        monkeypatch.setattr(database.conn, "commit", hold_terminal_commit)
    elif wait_at == "preparing":
        monkeypatch.setattr(owner_runtime.OwnerRuntime, "_prepare_steer", hold_preparation)
    elif wait_at == "message_committed":
        monkeypatch.setattr(database, "record_request", mark_steer_message)
        monkeypatch.setattr(database.conn, "commit", hold_terminal_commit)
    elif wait_at == "stdin_drain":
        monkeypatch.setattr(asyncio.StreamWriter, "drain", hold_drain)
    else:
        monkeypatch.setattr(database, "set_steer_delivery", hold_delivery)
    steer = await manager.start_message(session.id, "Captured correction", steerable=True)
    try:
        assert steer.disposition == "steered"
        if wait_at == "terminal_committed":
            async with asyncio.timeout(3):
                while not any(event.get("type") == "steered" for event in events):
                    await asyncio.sleep(.01)
            inject(tmp_path, terminal(opening))
            await asyncio.wait_for(entered.wait(), 3)
            owner.task.cancel()
            await asyncio.sleep(0)
            release.set()
            root_receipt = await asyncio.wait_for(root.wait(), 3)
            assert root_receipt.input_request_id == root_receipt.request_id == root.request_id
            assert (root_receipt.state, root_receipt.recording_state, root_receipt.notification_state) == (
                "completed", "committed", "unavailable",
            )
            assert root_receipt.outcome.status == "success"
        elif wait_at == "preparing":
            await asyncio.wait_for(entered.wait(), 3)
            row = await database.get_submission_for_request(session.id, steer.request_id)
            assert (row["execution_state"], row["execution_owner"]) == ("running", root.request_id)
            assert owner.runtime.steer.write is None
            owner.task.cancel()
            async with asyncio.timeout(3):
                while owner.resource_cleanup is None:
                    await asyncio.sleep(0)
            assert steer.completion is None
            release.set()
        elif wait_at == "message_committed":
            await asyncio.wait_for(entered.wait(), 3)
            assert owner.runtime.steer.write is None
            owner.task.cancel()
            await asyncio.sleep(0)
            release.set()
            done, _ = await asyncio.wait({owner.task}, timeout=3)
            if not done:
                inject(tmp_path, terminal(opening))
            assert done and owner.failed
        else:
            await asyncio.wait_for(entered.wait(), 3)
            await inputs(tmp_path, writes)
            owner.task.cancel()
            await asyncio.wait_for(cancelled.wait(), 3)
            assert steer.completion is None
            release.set()
        receipt = await asyncio.wait_for(steer.wait(), 3)
        assert receipt.input_request_id == steer.request_id
        if state == "withdrawn":
            reason = "session_owner_ended" if wait_at in {"preparing", "message_committed"} else "steer_not_sent"
            assert (receipt.state, receipt.request_id, receipt.reason) == ("withdrawn", steer.request_id, reason)
            assert all(item["request_id"] != steer.request_id for item in manager.dispatch_snapshot(session.id)["items"])
        elif state == "done":
            assert (receipt.state, receipt.request_id, receipt.recording_state) == ("completed", root.request_id, "committed")
            assert receipt.outcome == root_receipt.outcome and receipt.notification_state == "unavailable"
            assert not any(event.get("terminal") for event in events)
        else:
            assert receipt.state == "unavailable" and receipt.request_id == root.request_id and receipt.outcome is None
            if state == "busy":
                assert timed_out.is_set()
                assert receipt.reason == "Session owner failed; retained input requires review"
            else:
                assert (receipt.reason == "steer_delivery_unknown") is (delivery == "unknown")
        saved = await database.get_submission_for_request(session.id, steer.request_id)
        expected = "running" if state == "busy" else state
        assert (saved["execution_state"], saved["delivery_state"], saved["execution_owner"]) == (expected, delivery, root.request_id)
        if writes == 2:
            attempt, = steer.execution.attempts
            assert steer.execution.attempts == root.execution.attempts
            assert attempt.run_lease_id == run.run_lease_id
            assert await asyncio.wait_for(steer.execution.wait_resources(), 3) == ("proven",)
        elif state == "busy":
            assert steer.execution.attempts == ()
        assert len(await inputs(tmp_path, writes)) == writes
        if wait_at == "message_committed":
            messages = await database.load_messages(session.id)
            assert [row["content"] for row in messages if row["role"] == "user"] == [
                "Start the carrier", "Captured correction",
            ]
    finally:
        release.set()
        await manager.await_session_execution(session.id, timeout=5)
    assert owner.failed
    await asyncio.wait_for(asyncio.shield(owner.cleanup), 3)
    restarted = SessionManager()
    try:
        await restarted.initialize(database, previous_writers_retired=True)
        restored = await get_submission_status(restarted, session.id, steer.request_id, user_id=session.user_id)
        assert restored["request_id"] == steer.request_id
        expected = "unknown" if state == "busy" else state
        assert (restored["execution"]["state"], restored["execution"]["delivery_state"]) == (expected, delivery)
        if state == "done":
            assert restored["outcome"]["status"] == "success"
        else:
            assert "outcome" not in restored
    finally:
        await restarted.close_session_owners()


async def test_stop_after_terminal_delivery_preserves_accepted_observation(claude_runtime, tmp_path, monkeypatch):
    manager, database, session, _, events = claude_runtime
    owner = manager._session_owner(session)
    entered, release = asyncio.Event(), asyncio.Event()
    confirm = owner.runtime._confirm_retired
    may_finish = False

    def hold_completion(execution):
        return may_finish and confirm(execution)

    async def block_publication(event):
        if (event.get("tool_input") or {}).get("delivery_id") == "after-terminal":
            entered.set()
            await release.wait()

    monkeypatch.setattr(owner.runtime, "_confirm_retired", hold_completion)
    manager.on_broadcast("after-terminal", block_publication)
    receipt = await manager.start_message(session.id, "Deliver the original terminal first")
    try:
        opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        run = session._run.backend
        async with asyncio.timeout(3):
            while not any(event.get("terminal") and event.get("request_id") == receipt.request_id for event in events):
                await asyncio.sleep(.01)
        assert await manager.retain_result_notice(session.id, "after-terminal", "X" * 1024**2)
        await asyncio.wait_for(entered.wait(), 3)
        late = assistant(opening, "notice-after-terminal")
        late["message"]["content"] = [{"type": "text", "text": "Accepted after the terminal"}]
        inject(tmp_path, late)
        async with asyncio.timeout(3):
            while not any(row["content"] == "Accepted after the terminal" for row in await database.load_messages(session.id)):
                await asyncio.sleep(.01)
        assert owner._observation_output.count == 1
        await manager.interrupt(session.id)
        await asyncio.wait_for(run.wait_retirement(), 3)
        may_finish = True
        owner.wake()
        assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    finally:
        may_finish = True
        release.set()
        owner.wake()
    await asyncio.wait_for(owner.wait_idle(), 3)
    assert owner._observation_output.count == owner._observation_output.size == 0
    terminal_index = next(index for index, event in enumerate(events)
                          if event.get("terminal") and event.get("request_id") == receipt.request_id)
    observed_index, = [index for index, event in enumerate(events) if event.get("content") == "Accepted after the terminal"]
    assert terminal_index < observed_index and events[observed_index]["request_id"] == receipt.request_id


async def test_held_associates_late_steer_observation_without_confirming_lost_drain(claude_runtime, tmp_path, monkeypatch):
    manager, database, session, starts, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    original = await manager.start_message(session.id, "Original request")
    opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    ready = assistant(opening, "ready")
    ready["message"]["content"] = [{"type": "text", "text": "Ready for inline input"}]
    inject(tmp_path, ready)
    async with asyncio.timeout(3):
        while not any(event.get("content") == "Ready for inline input" for event in events):
            await asyncio.sleep(.01)

    drain = asyncio.StreamWriter.drain
    run = session._run.backend
    assert run is not None and run._process is not None
    original_stdin = run._process.stdin

    async def lose_drain(writer):
        await drain(writer)
        if writer is original_stdin:
            raise OSError("Lost local stdin drain result")

    with monkeypatch.context() as patch:
        patch.setattr(asyncio.StreamWriter, "drain", lose_drain)
        steer = await manager.start_message(session.id, "Original inline input", steerable=True)
        assert steer.disposition == "steered"
        inline = (await inputs(tmp_path, 2))[-1]["input"]["uuid"]
        uncertain = await asyncio.wait_for(steer.wait(), 3)
        assert uncertain.state == "unavailable" and uncertain.reason == "steer_delivery_unknown"
    inject(tmp_path, terminal(opening, reply="Ready for inline input"))
    assert (await asyncio.wait_for(original.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)

    with pytest.raises(PreviousWriterUnconfirmed):
        await manager.start_message(session.id, "Wait for the uncertain writer")
    late = assistant(inline, "late-inline", user_message_uuids=[opening, inline])
    late["message"]["content"] = [{"type": "text", "text": "Late inline observation"}]
    inject(tmp_path, late)
    async with asyncio.timeout(3):
        while not any(event.get("content") == "Late inline observation" for event in events):
            await asyncio.sleep(.01)
    assert len(starts) == 1
    assert await steer.wait() == uncertain
    result = await database.read_session_result(session.id, original.request_id)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    row, = [row for row in detail.messages if row.content == "Late inline observation"]
    assert row.runtime_metadata.request_id == original.request_id
    assert result.reply_text() == "Ready for inline input"
    await manager.interrupt(session.id)
    await asyncio.wait_for(run.wait_retirement(), 3)
    second, current = await hold_next(manager, session, tmp_path, 3)
    inject(tmp_path, terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    assert len(starts) == 2


async def held_children(manager, session, root):
    first, current = await hold_next(manager, session, root, 1)
    calls = assistant(current, "five-agents")
    calls["message"]["content"] = [
        {"type": "tool_use", "id": f"tool-{i}", "name": "Agent", "input": {}} for i in range(5)
    ]
    inject(root, calls, *[
        {"type": "system", "subtype": "task_started", "task_id": str(i),
         "tool_use_id": f"tool-{i}", "session_id": SID} for i in range(5)
    ], child_done(0), terminal(current))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    snapshot = detail.dispatch_state.model_dump()
    assert snapshot["active_request_id"] is None and snapshot["input_action"] == "send"
    target = snapshot["stop_target"]
    assert target["kind"] == "claude_host" and target["request_id"] == first.request_id
    return {"type": "interrupt", "session_id": session.id, "client_command_id": "stop-host",
            "generation": snapshot["generation"], "request_id": target["request_id"],
            "attempt_id": target["attempt_id"], "stop_target": target}


def child_done(i):
    return {"type": "system", "subtype": "task_notification", "session_id": SID,
            "task_id": str(i), "status": "completed", "summary": f"done {i}"}


async def test_evicted_child_updates_cannot_reopen_a_completed_host(claude_runtime, tmp_path):
    manager, _, session, _, _ = claude_runtime
    first, current = await hold_next(manager, session, tmp_path, 1)
    calls = assistant(current, "many-agents")
    calls["message"]["content"] = [
        {"type": "tool_use", "id": f"tool-{i}", "name": "Agent", "input": {}} for i in range(66)
    ]
    frames = []
    for i in range(66):
        frames.extend([{"type": "system", "subtype": "task_started", "task_id": str(i),
                        "tool_use_id": f"tool-{i}", "run_id": f"run-{i}", "session_id": SID}, child_done(i)])
    inject(tmp_path, calls, *frames,
           {"type": "system", "subtype": "task_progress", "task_id": "0", "session_id": SID},
           {"type": "system", "subtype": "task_updated", "task_id": "1", "session_id": SID, "patch": {}},
           frames[0], frames[2],
           terminal(current))
    assert (await asyncio.wait_for(first.wait(), 5)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    snapshot = manager.dispatch_snapshot(session.id)
    assert "stop_target" not in snapshot and not snapshot["paused"]
    host = session._run.backend
    assert host.is_alive() and scope_is_live(McpScope(session.id, user_id=session.user_id, run_lease_id=host.run_lease_id))
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert all(card.status == "completed" for card in detail.subagents)

    # The same short aliases on a new written input still identify fresh work.
    second, next_input = await hold_next(manager, session, tmp_path, 2)
    call = assistant(next_input, "new-agent")
    call["message"]["content"] = calls["message"]["content"][:1]
    inject(tmp_path, call, {**frames[0], "user_message_uuid": next_input, "run_id": "new-run"},
           frames[0], terminal(next_input))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert session._run.backend is host
    assert manager.dispatch_snapshot(session.id)["stop_target"]["request_id"] == second.request_id
    inject(tmp_path, {**child_done(0), "run_id": "new-run"})
    async with asyncio.timeout(3):
        while "stop_target" in manager.dispatch_snapshot(session.id):
            await asyncio.sleep(.01)


def agent_call(source, name, tool="agent"):
    event = assistant(source, name)
    event["message"]["content"] = [{"type": "tool_use", "id": tool, "name": "Agent", "input": {}}]
    return event


@pytest.mark.parametrize("late", [False, True])
async def test_bound_child_keeps_its_tool_after_eviction_before_start(claude_runtime, tmp_path, monkeypatch, late):
    manager, _, session, starts, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_SOURCES", 8)
    first, source = await hold_next(manager, session, tmp_path, 1)
    start = {"type": "system", "subtype": "task_started", "session_id": SID,
             "user_message_uuid": source, "task_id": "0", "tool_use_id": "agent"}
    inject(tmp_path, agent_call(source, "first"), *(assistant(source, f"noise-{i}") for i in range(12)),
           start, terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert manager.dispatch_snapshot(session.id)["stop_target"]["request_id"] == first.request_id
    second, current = await hold_next(manager, session, tmp_path, 2)
    done = {**child_done(0), "tool_use_id": "agent", "run_id": "first-run"}
    inject(tmp_path, agent_call(current, "second"), *([] if late else [done]), terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    if late:
        assert manager.dispatch_snapshot(session.id)["stop_target"]["request_id"] == first.request_id
        inject(tmp_path, done)
    async with asyncio.timeout(3):
        while not any(e.get("summary") == "done 0" for e in events):
            await asyncio.sleep(.01)
    completed, = [e for e in events if e.get("summary") == "done 0"]
    assert completed["request_id"] == first.request_id
    state = manager.dispatch_snapshot(session.id)
    assert "stop_target" not in state and not state["paused"] and len(starts) == 1
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert [card.status for card in detail.subagents if card.task_id == "0"] == ["completed"]


@pytest.mark.parametrize("late", [False, True])
async def test_exhausted_task_history_renews_after_last_child(claude_runtime, tmp_path, monkeypatch, late):
    manager, _, session, starts, _ = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_REPLAY_SOURCES", 2)
    first, source = await hold_next(manager, session, tmp_path, 1)
    original = session._run.backend
    start = {"type": "system", "subtype": "task_started", "session_id": SID,
             "task_id": "0", "tool_use_id": "agent"}
    other = {**start, "task_id": "1", "tool_use_id": "other"}
    inject(tmp_path, agent_call(source, "first"), start, agent_call(source, "another", "other"), other,
           child_done(0), start, *([] if late else [child_done(1)]), terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    if late:
        assert session._run.backend is original and original.is_alive()
        previous = manager.dispatch_snapshot(session.id)
        old = previous["stop_target"]
        assert old["request_id"] == first.request_id
        inject(tmp_path, child_done(1))
        async with asyncio.timeout(3):
            while "stop_target" in manager.dispatch_snapshot(session.id):
                await asyncio.sleep(.01)
    assert "stop_target" not in manager.dispatch_snapshot(session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, agent_call(current, "fresh", "fresh-tool"),
           {**start, "user_message_uuid": current, "task_id": "2", "tool_use_id": "fresh-tool", "run_id": "fresh-run"},
           terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert len(starts) == 2 and starts[1].resume_id == SID
    assert original.retirement_state == "proven" and session._run.backend is not original
    state = manager.dispatch_snapshot(session.id)
    assert state["stop_target"]["request_id"] == second.request_id and not state["paused"]
    if late:
        reply = await process_command(manager, {
            "type": "interrupt", "session_id": session.id, "client_command_id": "old-host",
            "generation": previous["generation"], "request_id": old["request_id"],
            "attempt_id": old["attempt_id"], "stop_target": old,
        }, session.user_id)
        assert reply["code"] == "stale_command" and manager.dispatch_snapshot(session.id) == state
        assert scope_is_live(McpScope(session.id, user_id=session.user_id,
                                      run_lease_id=session._run.backend.run_lease_id))
    inject(tmp_path, child_done(2))
    async with asyncio.timeout(3):
        while "stop_target" in manager.dispatch_snapshot(session.id):
            await asyncio.sleep(.01)


@pytest.mark.parametrize(("start_after", "slots"), [(0, 1), (0, 2), (1, 2), (2, 2)],
                         ids=["summary-limit", "active-limit", "history-full", "history-incomplete"])
async def test_full_task_history_does_not_retire_a_new_child(
    claude_runtime, tmp_path, monkeypatch, start_after, slots,
):
    manager, _, session, starts, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_REPLAY_SOURCES", 2)
    monkeypatch.setattr("server.harness.claude_code._MAX_ACTIVE_TASKS", 2)
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", slots)
    first, source = await hold_next(manager, session, tmp_path, 1)
    host = session._run.backend

    def launch(i):
        return (agent_call(source, f"call-{i}", f"agent-{i}"),
                {"type": "system", "subtype": "task_started", "session_id": SID, "task_id": str(i),
                 "tool_use_id": f"agent-{i}", "user_message_uuid": source})

    # Start the last child while both slots are occupied, just as the
    # history fills, or after the first terminal that no longer fits.
    middle = [child_done(0), child_done(1)]
    middle[start_after:start_after] = launch(2)
    inject(tmp_path, *launch(0), *launch(1), *middle, terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert session._run.backend is host and host.is_alive()
    assert not any(e.get("task_id") == "2" and e.get("status") == "interrupted" for e in events)
    if start_after == 1:
        assert manager.dispatch_snapshot(session.id)["stop_target"]["request_id"] == first.request_id
    else:
        assert "stop_target" not in manager.dispatch_snapshot(session.id)
    inject(tmp_path, child_done(2))
    async with asyncio.timeout(3):
        while not any(e.get("summary") == "done 2" for e in events):
            await asyncio.sleep(.01)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert {card.task_id: card.status for card in detail.subagents} == {str(i): "completed" for i in range(3)}
    assert detail.dispatch_state.stop_target is None and not detail.dispatch_state.paused
    second, current = await hold_next(manager, session, tmp_path, 2)
    assert len(starts) == 2 and starts[1].resume_id == SID
    assert host.retirement_state == "proven" and session._run.backend is not host
    inject(tmp_path, terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"


async def test_lost_start_prevents_capacity_retirement(claude_runtime, tmp_path, monkeypatch):
    manager, _, session, starts, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_REPLAY_SOURCES", 2)
    monkeypatch.setattr("server.harness.claude_code._MAX_ACTIVE_TASKS", 1)
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    first, source = await hold_next(manager, session, tmp_path, 1)
    host = session._run.backend
    inject(tmp_path, *[
        {"type": "system", "subtype": "task_started", "session_id": SID, "task_id": str(i),
         "tool_use_id": f"agent-{i}", "user_message_uuid": source} for i in range(3)
    ], child_done(0), child_done(2), terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert "stop_target" not in manager.dispatch_snapshot(session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)
    assert len(starts) == 1 and session._run.backend is host
    inject(tmp_path, {**child_done(1), "tool_use_id": "agent-1"}, terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    assert any(e.get("summary") == "done 1" and e.get("request_id") == first.request_id for e in events)


@pytest.mark.parametrize("with_run", [False, True])
async def test_evicted_pending_start_cannot_authorize_stop_on_replay(
    claude_runtime, tmp_path, monkeypatch, with_run,
):
    manager, _, session, starts, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_ACTIVE_TASKS", 1)
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_SOURCES", 8)
    first, source = await hold_next(manager, session, tmp_path, 1)
    host = session._run.backend
    children = [
        {"type": "system", "subtype": "task_started", "session_id": SID, "task_id": str(i),
         "tool_use_id": f"agent-{i}", "user_message_uuid": source} for i in range(3)
    ]
    if with_run:
        children[1]["run_id"] = "evicted-run"
    # Child 2 displaces child 1 before its task-only terminal. Exercise
    # both the ordinary source cache and a rollover before that terminal.
    noise = [assistant(source, f"noise-{i}") for i in range(16)] if with_run else []
    inject(tmp_path, *children, *noise, child_done(1), child_done(0), child_done(2),
           children[1], terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    state = manager.dispatch_snapshot(session.id)
    assert "stop_target" not in state and not state["paused"]
    assert any(e.get("summary") == "done 1" and e.get("request_id") == first.request_id for e in events)
    assert session._run.backend is host and host.is_alive()
    assert scope_is_live(McpScope(session.id, user_id=session.user_id, run_lease_id=host.run_lease_id))

    # An independently bound new input can still reuse the short aliases.
    second, current = await hold_next(manager, session, tmp_path, 2)
    fresh = {**children[1], "user_message_uuid": current, "run_id": "fresh-run"}
    inject(tmp_path, agent_call(current, "fresh", "agent-1"), fresh, children[1], terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert len(starts) == 1 and session._run.backend is host
    assert manager.dispatch_snapshot(session.id)["stop_target"]["request_id"] == second.request_id
    inject(tmp_path, {**child_done(1), "run_id": "fresh-run"})
    async with asyncio.timeout(3):
        while "stop_target" in manager.dispatch_snapshot(session.id):
            await asyncio.sleep(.01)


@pytest.mark.parametrize("bound_at_start", [True, False], ids=["bound", "unattributed"])
@pytest.mark.parametrize("with_run", [True, False])
async def test_completed_agent_cannot_borrow_reused_tool_after_source_eviction(
    claude_runtime, tmp_path, monkeypatch, with_run, bound_at_start,
):
    manager, _, session, _, _ = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_SOURCES", 8)

    start = {"type": "system", "subtype": "task_started", "session_id": SID,
             "task_id": "0", "tool_use_id": "agent"}
    if with_run:
        start["run_id"] = "old-run"
    first, source = await hold_next(manager, session, tmp_path, 1)
    noise = [assistant(source, f"noise-{i}") for i in range(12)]
    inject(tmp_path, agent_call(source, "first"), *([] if bound_at_start else noise),
           start, child_done(0), *(noise if bound_at_start else []), terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    host = session._run.backend
    second, new_source = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, agent_call(new_source, "second"), start, terminal(new_source))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    state = manager.dispatch_snapshot(session.id)
    assert "stop_target" not in state and not state["paused"]
    assert session._run.backend is host and host.is_alive()
    assert scope_is_live(McpScope(session.id, user_id=session.user_id, run_lease_id=host.run_lease_id))
    inject(tmp_path, {**start, "run_id": "new-run", "user_message_uuid": new_source})
    async with asyncio.timeout(3):
        while not (target := manager.dispatch_snapshot(session.id).get("stop_target")):
            await asyncio.sleep(.01)
    assert target["request_id"] == second.request_id
    inject(tmp_path, {**child_done(0), "run_id": "new-run"})
    async with asyncio.timeout(3):
        while "stop_target" in manager.dispatch_snapshot(session.id):
            await asyncio.sleep(.01)


@pytest.mark.parametrize("replay_kind", [
    "task_started", "evicted-start", "task_progress", "task_updated", "task_notification", "tool",
])
async def test_unattributed_replay_cannot_complete_or_relabel_an_active_child(
    claude_runtime, tmp_path, monkeypatch, replay_kind,
):
    manager, _, session, _, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_SOURCES", 8)
    old = {"type": "system", "subtype": "task_started", "session_id": SID,
           "task_id": "0", "tool_use_id": "agent"}
    if replay_kind == "evicted-start":
        monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    if replay_kind != "tool":
        old["run_id"] = "old-run"
    first, source = await hold_next(manager, session, tmp_path, 1)
    inject(tmp_path, agent_call(source, "first"), *(assistant(source, f"noise-{i}") for i in range(12)),
           old, child_done(0), *([child_done(1)] if replay_kind == "evicted-start" else []), terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    host = session._run.backend
    second, current = await hold_next(manager, session, tmp_path, 2)
    start = {"type": "system", "subtype": "task_started", "session_id": SID,
             "task_id": "0", "user_message_uuid": current}
    replay = old
    if replay_kind != "tool":
        start["tool_use_id"] = "agent"
        if replay_kind != "evicted-start":
            replay = {**old, "subtype": replay_kind}
    if replay_kind == "task_notification":
        replay.update(status="completed", summary="stale completion")
    tool = "fresh" if replay_kind == "tool" else "agent"
    done = {**child_done(0), "run_id": "fresh-run", "tool_use_id": tool, "summary": "fresh completion"}
    late = replay_kind == "task_notification"
    inject(tmp_path, agent_call(current, "second"), agent_call(current, "extra", "fresh"),
           start, replay, *([] if late else [done]), terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert not any(e.get("summary") == "stale completion" for e in events)
    if late:
        assert manager.dispatch_snapshot(session.id)["stop_target"]["request_id"] == second.request_id
        inject(tmp_path, done)
        async with asyncio.timeout(3):
            while not any(e.get("summary") == "fresh completion" for e in events):
                await asyncio.sleep(.01)
    assert "stop_target" not in manager.dispatch_snapshot(session.id)
    assert any(e.get("request_id") == second.request_id and e.get("summary") == "fresh completion" for e in events)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert any(card.status == "completed" and card.summary == "fresh completion" for card in detail.subagents)
    assert session._run.backend is host and host.is_alive() and not manager.dispatch_snapshot(session.id)["paused"]


@pytest.mark.parametrize("form", ["task-only", "both-short-ids", "unseen-run"])
async def test_unattributed_late_terminal_cannot_finish_a_reused_child(
    claude_runtime, tmp_path, monkeypatch, form,
):
    manager, _, session, _, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_SOURCES", 8)
    start = {"type": "system", "subtype": "task_started", "session_id": SID,
             "task_id": "0", "tool_use_id": "agent"}
    first, source = await hold_next(manager, session, tmp_path, 1)
    inject(tmp_path, agent_call(source, "first"), *(assistant(source, f"noise-{i}") for i in range(12)),
           start, terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)
    bound = {**start, "user_message_uuid": current}
    if form != "unseen-run":
        bound["run_id"] = "current"
    inject(tmp_path, agent_call(current, "second"), bound, terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    target = manager.dispatch_snapshot(session.id)["stop_target"]
    assert target["request_id"] == second.request_id
    stale = {**child_done(0), "summary": "unattributed completion"}
    if form == "both-short-ids":
        stale["tool_use_id"] = "agent"
    if form == "unseen-run":
        stale["run_id"] = "late-old-run"
    inject(tmp_path, stale, {**bound, "subtype": "task_progress", "summary": "still active"})
    async with asyncio.timeout(3):
        while not any(e.get("summary") == "still active" for e in events):
            await asyncio.sleep(.01)
    assert manager.dispatch_snapshot(session.id).get("stop_target") == target
    assert not any(e.get("summary") == "unattributed completion" and e.get("request_id") == second.request_id
                   for e in events)
    done = {**child_done(0), "run_id": "current", "summary": "current completion"}
    if form == "unseen-run":
        done["user_message_uuid"] = current
    inject(tmp_path, done)
    async with asyncio.timeout(3):
        while not any(e.get("summary") == "current completion" for e in events):
            await asyncio.sleep(.01)
    assert "stop_target" not in manager.dispatch_snapshot(session.id)
    assert any(e.get("request_id") == second.request_id and e.get("summary") == "current completion" for e in events)


@pytest.mark.parametrize("overflow", ["active", "pending", "history-full", "evicted", "rollover", "late-run"])
async def test_known_run_can_complete_with_reused_tool_first_named_at_terminal(
    claude_runtime, tmp_path, monkeypatch, overflow,
):
    manager, _, session, starts, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_ACTIVE_TASKS", 1)
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    rollover = overflow in ("rollover", "late-run")
    if overflow == "history-full" or rollover:
        monkeypatch.setattr("server.harness.claude_code._MAX_REPLAY_SOURCES", 3)
    if rollover:
        monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_SOURCES", 8)
    first, source = await hold_next(manager, session, tmp_path, 1)
    start = {"type": "system", "subtype": "task_started", "session_id": SID, "task_id": "0"}
    inject(tmp_path, agent_call(source, "first"), {**start, "tool_use_id": "agent"}, child_done(0), terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    second, current = await hold_next(manager, session, tmp_path, 2)
    host = session._run.backend
    filler = {**start, "task_id": "1", "user_message_uuid": current, "run_id": "filler"}
    extra = [{**filler, "task_id": "2", "run_id": "extra"}, child_done(2)] if overflow == "evicted" else []
    # Without a tool or run ID the start must use a fresh short task ID.
    child_id = 2 if overflow == "late-run" else 0
    child = {**start, "task_id": str(child_id), "user_message_uuid": current}
    if overflow == "late-run":
        # Also exhaust the final history slot, so even this fresh task ID
        # cannot provide a fallback route for the later run ID.
        inject(tmp_path, {**child, "task_id": "3"}, child_done(3))
        extra.append({**child, "subtype": "task_progress", "run_id": "unique"})
    else:
        child["run_id"] = "unique"
    if rollover:
        # The history cannot record the native run.
        # Force all unpinned driver sources out before the completion arrives.
        extra.extend(assistant(current, f"noise-{i}") for i in range(20))
    inject(tmp_path, agent_call(current, "second"), *([filler] if overflow != "active" else []),
           child, *extra, *([child_done(1)] if overflow != "active" else []), terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert ("stop_target" in manager.dispatch_snapshot(session.id)) == (overflow == "active")
    inject(tmp_path, {**child_done(child_id), "run_id": "unique", "tool_use_id": "agent", "summary": "fresh completion"})
    async with asyncio.timeout(3):
        while not any(e.get("summary") == "fresh completion" for e in events):
            await asyncio.sleep(.01)
    assert "stop_target" not in manager.dispatch_snapshot(session.id)
    assert any(e.get("request_id") == second.request_id and e.get("summary") == "fresh completion" for e in events)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert any(card.status == "completed" and card.summary == "fresh completion" for card in detail.subagents)
    if rollover:
        third, resumed = await hold_next(manager, session, tmp_path, 3)
        assert host.retirement_state == "proven" and session._run.backend is not host
        assert len(starts) == 2 and starts[1].resume_id == SID
        inject(tmp_path, terminal(resumed))
        assert (await asyncio.wait_for(third.wait(), 3)).outcome.status == "success"


@pytest.mark.parametrize("kind", ["task_started", "task_progress", "task_notification"])
async def test_replay_does_not_prevent_identified_completion(claude_runtime, tmp_path, monkeypatch, kind):
    manager, _, session, _, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    first, source = await hold_next(manager, session, tmp_path, 1)
    old = {"type": "system", "subtype": "task_started", "session_id": SID,
           "user_message_uuid": source, "task_id": "0", "tool_use_id": "old"}
    replay = {**old, "subtype": kind}
    if kind == "task_notification":
        replay["status"] = "completed"
    inject(tmp_path, old, child_done(0), {**old, "task_id": "1", "tool_use_id": "other"}, child_done(1),
           {**old, "tool_use_id": "new"}, replay,
           {**child_done(0), "tool_use_id": "new", "summary": "new completed"}, terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert "stop_target" not in manager.dispatch_snapshot(session.id)
    assert any(e.get("summary") == "new completed" for e in events)


@pytest.mark.parametrize("scenario", ["same-attempt", "full-history", "lost-summary", "unlabelled", "shared-tool",
                                      "labelled-task", "labelled-tool", "labelled-missing", "same-input"])
async def test_collision_survives_task_history_limits(claude_runtime, tmp_path, monkeypatch, scenario):
    manager, _, session, _, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    if scenario != "same-attempt":
        monkeypatch.setattr("server.harness.claude_code._MAX_REPLAY_SOURCES", 2)
    first, source = await hold_next(manager, session, tmp_path, 1)
    start = {"type": "system", "subtype": "task_started", "session_id": SID, "task_id": "0"}
    bound = {**start, "user_message_uuid": source}
    current = {**bound, "tool_use_id": "new", "run_id": "new-run"}
    initial = dict(current)
    if scenario == "labelled-missing":
        initial.pop("run_id")
    frames = []
    if scenario == "same-attempt":
        frames.extend([agent_call(source, "previous", "old"), {**bound, "tool_use_id": "old"}, child_done(0)])
    # Replace the old summary or exhaust the replay budget before the collision.
    frames.extend([{**bound, "task_id": "1", "tool_use_id": "filler"}, child_done(1),
                   agent_call(source, "current", "new"), initial])
    if scenario != "same-attempt":
        conflict = {**start, "run_id": "unattributed"}
        if scenario in ("unlabelled", "shared-tool"):
            conflict.pop("session_id")
        if scenario in ("shared-tool", "same-input") or scenario.startswith("labelled-"):
            conflict["tool_use_id"] = "new"
        if scenario == "same-input":
            conflict["user_message_uuid"] = source
        frames.append(conflict)
    if scenario == "lost-summary":
        frames.append({**start, "task_id": "2", "run_id": "other"})
    inject(tmp_path, *frames, terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    before = manager.dispatch_snapshot(session.id)["stop_target"]
    assert before["request_id"] == first.request_id
    stale = {**child_done(0), "summary": "ambiguous completion"}
    if scenario in ("shared-tool", "labelled-tool"):
        stale["tool_use_id"] = "new"
    if scenario == "same-input":
        stale["user_message_uuid"] = source
    competing = [{**child_done(0), "run_id": "unattributed", "tool_use_id": "new",
                  "summary": "other run completed"}] if scenario.startswith("labelled-") else []
    # With no initial run ID, isolate the competing run's own completion.
    notifications = competing if scenario == "labelled-missing" else [stale, *competing]
    inject(tmp_path, *notifications, {**current, "subtype": "task_progress", "summary": "still running"})
    async with asyncio.timeout(3):
        while not any(e.get("summary") in {"ambiguous completion", "other run completed", "still running"}
                      and e.get("request_id") == first.request_id for e in events):
            await asyncio.sleep(.01)
    state = manager.dispatch_snapshot(session.id)
    assert state.get("stop_target") == before and not state["paused"]
    assert not any(e.get("summary") == "ambiguous completion" for e in events)
    assert not any(e.get("summary") == "other run completed" and e.get("request_id") == first.request_id
                   for e in events)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert any(card.summary == "still running" and card.status == "running" for card in detail.subagents)
    inject(tmp_path, {**child_done(0), "run_id": "new-run", "summary": "identified completion"})
    async with asyncio.timeout(3):
        while not any(e.get("summary") == "identified completion" for e in events):
            await asyncio.sleep(.01)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert detail.dispatch_state.stop_target is None and not detail.dispatch_state.paused
    assert any(card.summary == "identified completion" and card.status == "completed" for card in detail.subagents)


@pytest.mark.parametrize("reuse_tool", [False, True])
@pytest.mark.parametrize("run_at", ["start", "notification", "repeat"])
async def test_lost_terminal_cannot_drain_a_reused_task(claude_runtime, tmp_path, monkeypatch, reuse_tool, run_at):
    manager, _, session, starts, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    monkeypatch.setattr("server.harness.claude_code._MAX_REPLAY_SOURCES", 2)
    first, source = await hold_next(manager, session, tmp_path, 1)
    host = session._run.backend
    start = {"type": "system", "subtype": "task_started", "session_id": SID, "user_message_uuid": source}
    new_tool = "old" if reuse_tool else "new"
    stale = {**child_done(0), "summary": "stale completion"}
    if reuse_tool:
        stale["tool_use_id"] = "old"
    current = {**start, "task_id": "0", "tool_use_id": new_tool}
    if run_at == "start":
        current["run_id"] = "new-run"
    inject(tmp_path, {**start, "task_id": "1", "tool_use_id": "fill"}, child_done(1),
           agent_call(source, "old-call", "old"), {**start, "task_id": "0", "tool_use_id": "old"}, child_done(0),
           {**start, "task_id": "2", "tool_use_id": "evict"}, child_done(2),
           agent_call(source, "new-call", new_tool), current, stale,
           {**stale, "tool_use_id": new_tool, "run_id": "unverified-run"}, terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert session._run.backend is host and host.is_alive()
    assert not any(e.get("summary") == "stale completion" for e in events)
    completion = {**child_done(0), "run_id": "new-run", "summary": "fresh completion"}
    if run_at == "notification":
        completion.update(user_message_uuid=source, tool_use_id=new_tool)
    if run_at == "repeat":
        inject(tmp_path, {**current, "run_id": "new-run"})
    inject(tmp_path, completion)
    async with asyncio.timeout(3):
        while not any(e.get("summary") == "fresh completion" for e in events):
            await asyncio.sleep(.01)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert any(card.summary == "fresh completion" and card.status == "completed" for card in detail.subagents)
    second, current = await hold_next(manager, session, tmp_path, 2)
    assert len(starts) == 2 and starts[1].resume_id == SID
    assert host.retirement_state == "proven" and session._run.backend is not host
    inject(tmp_path, terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"


@pytest.mark.parametrize("window", ["retained", "evicted", "pending", "late", "distinct-tool"])
async def test_unrecorded_terminal_cannot_drain_a_live_alias(claude_runtime, tmp_path, monkeypatch, window):
    manager, _, session, starts, events = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    monkeypatch.setattr("server.harness.claude_code._MAX_REPLAY_SOURCES", 2)
    monkeypatch.setattr("server.harness.claude_code._MAX_ACTIVE_TASKS", 1)
    first, source = await hold_next(manager, session, tmp_path, 1)
    host = session._run.backend
    bound = {"type": "system", "subtype": "task_started", "session_id": SID, "user_message_uuid": source}
    old = {"type": "system", "subtype": "task_started", "task_id": "0", "tool_use_id": "agent",
           "run_id": "old-run"}
    current = {**bound, "task_id": "0", "tool_use_id": "agent", "run_id": "current-run"}
    stale = {**child_done(0), "summary": "stale completion"}
    completion = {**child_done(0), "summary": "current completed"}
    if window == "distinct-tool":
        old["tool_use_id"] = "old-agent"
        current.pop("run_id")
        completion["tool_use_id"] = "agent"
    else:
        stale["tool_use_id"] = "agent"
        completion["run_id"] = "current-run"
    old_done = {**old, "subtype": "task_notification", "status": "completed"}
    # Exhaust the history. The old terminal can now survive only in the
    # summary window. Reuse the task ID before evicting that summary.
    inject(tmp_path, {**bound, "task_id": "1", "tool_use_id": "fill"}, child_done(1))
    if window != "late":
        inject(tmp_path, old, old_done)
    if window == "pending":
        inject(tmp_path, {**bound, "task_id": "2", "tool_use_id": "busy"})
    inject(tmp_path, agent_call(source, "current"), current)
    if window == "late":
        inject(tmp_path, old_done)
    if window == "pending":
        inject(tmp_path, child_done(2))
    elif window != "retained":
        inject(tmp_path, {**child_done(3), "user_message_uuid": source})
    inject(tmp_path, terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    before = manager.dispatch_snapshot(session.id)
    assert ("stop_target" in before) == (window == "late")
    inject(tmp_path, stale, {**current, "subtype": "task_progress", "summary": "current progress"})
    async with asyncio.timeout(3):
        while not any(e.get("summary") in {"stale completion", "current progress"} for e in events):
            await asyncio.sleep(.01)
    assert not any(e.get("summary") == "stale completion" for e in events)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert any(card.status == "running" and card.summary == "current progress" for card in detail.subagents)
    assert manager.dispatch_snapshot(session.id).get("stop_target") == before.get("stop_target")
    second, next_source = await hold_next(manager, session, tmp_path, 2)
    assert len(starts) == 1 and session._run.backend is host and host.is_alive()
    inject(tmp_path, terminal(next_source))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    inject(tmp_path, completion)
    async with asyncio.timeout(3):
        while not any(e.get("summary") == "current completed" for e in events):
            await asyncio.sleep(.01)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert any(card.status == "completed" and card.summary == "current completed" for card in detail.subagents)
    third, resumed = await hold_next(manager, session, tmp_path, 3)
    assert len(starts) == 2 and starts[1].resume_id == SID and host.retirement_state == "proven"
    inject(tmp_path, terminal(resumed))
    assert (await asyncio.wait_for(third.wait(), 3)).outcome.status == "success"


async def test_unlabelled_progress_does_not_create_a_second_task(claude_runtime, tmp_path):
    manager, _, session, _, events = claude_runtime
    first, source = await hold_next(manager, session, tmp_path, 1)
    inject(tmp_path, agent_call(source, "only"),
           {"type": "system", "subtype": "task_started", "session_id": SID, "task_id": "0", "tool_use_id": "agent"},
           {"type": "system", "subtype": "task_progress", "task_id": "0"},
           child_done(0), terminal(source))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert "stop_target" not in manager.dispatch_snapshot(session.id)
    assert any(e.get("summary") == "done 0" and e.get("request_id") == first.request_id for e in events)


@pytest.mark.parametrize(("count", "tracked", "window"), [(2, 2, 8), (65, 65, 1024), (3, 2, 1024)],
                         ids=["sources", "tasks", "capacity"])
async def test_active_child_outlives_observation_windows(claude_runtime, tmp_path, monkeypatch, count, tracked, window):
    manager, _, session, _, _ = claude_runtime
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_SOURCES", window)
    if tracked < count:
        # Excess starts cannot displace a live claim or grant untracked authority.
        monkeypatch.setattr("server.harness.claude_code._MAX_ACTIVE_TASKS", tracked)
    first, current = await hold_next(manager, session, tmp_path, 1)
    calls = assistant(current, "agents")
    calls["message"]["content"] = [
        {"type": "tool_use", "id": f"tool-{i}", "name": "Agent", "input": {}} for i in range(count)
    ]
    inject(tmp_path, calls, *[
        {"type": "system", "subtype": "task_started", "task_id": str(i),
         "tool_use_id": f"tool-{i}", "session_id": SID} for i in range(count)
    ], *(child_done(i) for i in range(1, tracked)),
           *(assistant(current, f"noise-{i}") for i in range(10)), terminal(current))
    assert (await asyncio.wait_for(first.wait(), 5)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert manager.dispatch_snapshot(session.id)["stop_target"]["kind"] == "claude_host"
    inject(tmp_path, child_done(0))
    async with asyncio.timeout(3):
        while "stop_target" in manager.dispatch_snapshot(session.id):
            await asyncio.sleep(.01)


async def test_unbound_stop_restores_original_host_and_preserves_backlog(claude_runtime, tmp_path, monkeypatch):
    manager, _, session, starts, _ = claude_runtime
    old = await held_children(manager, session, tmp_path)
    host = session._run.backend
    binding, release = asyncio.Event(), asyncio.Event()
    handle = OwnerQuestions.handle

    async def hold_attempt(questions, command):
        if isinstance(command, BeginQuestionAttempt) and questions.owner.session is session:
            binding.set()
            await release.wait()
        return await handle(questions, command)

    monkeypatch.setattr(OwnerQuestions, "handle", hold_attempt)
    second = await manager.start_message(session.id, "Cancel before binding")
    try:
        await asyncio.wait_for(binding.wait(), 3)
        opening = manager.dispatch_snapshot(session.id)
        stop = asyncio.create_task(process_command(manager, {
            **old, "client_command_id": "opening", "request_id": second.request_id, "attempt_id": None,
            "stop_target": opening["stop_target"],
        }, session.user_id))
        await asyncio.sleep(0)
    finally:
        release.set()
    assert (await asyncio.wait_for(stop, 3))["accepted"]
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "interrupted"
    await wait_dispatch_idle(manager, session.id)
    assert host is session._run.backend and host.is_alive() and len(starts) == 1
    fresh = manager.dispatch_snapshot(session.id)["stop_target"]
    assert fresh == {**old["stop_target"], "revision": fresh["revision"]}
    assert fresh["revision"] > opening["revision"]
    assert (await process_command(manager, old, session.user_id))["code"] == "stale_command"
    await manager.start_message(session.id, "Waiting return", source="bg")
    before = await get_session(manager, session.id, user_id=session.user_id)
    assert before.dispatch_state.paused and before.dispatch_state.items
    assert (await process_command(manager, {**old, "stop_target": fresh, "client_command_id": "fresh"},
                                  session.user_id))["accepted"]
    await asyncio.wait_for(host.wait_retirement(), 3)
    after = await get_session(manager, session.id, user_id=session.user_id)
    assert after.dispatch_state.paused and after.dispatch_state.items == before.dispatch_state.items
    assert not after.archived and after.working_dir == before.working_dir
    assert after.messages == before.messages and after.next_message_seq == before.next_message_seq


async def test_child_finishes_after_held_stop_before_exit(claude_runtime, tmp_path, monkeypatch):
    manager, _, session, _, events = claude_runtime
    payload = await held_children(manager, session, tmp_path)
    host = session._run.backend
    retire = host._stop_process
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_for_exit():
        entered.set()
        await release.wait()
        await retire()

    monkeypatch.setattr(host, "_stop_process", wait_for_exit)
    try:
        assert (await process_command(manager, payload, session.user_id))["accepted"]
        await asyncio.wait_for(entered.wait(), 3)
        assert manager.dispatch_snapshot(session.id)["stop_status"] == "stopping"
        inject(tmp_path, child_done(1))
        async with asyncio.timeout(3):
            while not any(e.get("task_id") == "1" and e.get("status") == "completed" for e in events):
                await asyncio.sleep(.01)
        assert not any(e.get("status") == "interrupted" for e in events)
    finally:
        release.set()
    await asyncio.wait_for(host.wait_retirement(), 3)
    async with asyncio.timeout(3):
        while manager.dispatch_snapshot(session.id).get("stop_status"):
            await asyncio.sleep(.01)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert {card.task_id: card.status for card in detail.subagents} == {
        "0": "completed", "1": "completed", **{str(i): "interrupted" for i in range(2, 5)}}


async def test_held_stop_after_refresh_consumes_only_the_original_target(claude_runtime, tmp_path):
    from server.users import UserManager
    from tests.websocket_client import connection, receipt_frame

    manager, db, session, _, events = claude_runtime
    payload = await held_children(manager, session, tmp_path)
    original = session._run.backend
    scope = McpScope(session.id, user_id=session.user_id, run_lease_id=original.run_lease_id)
    bearer = await UserManager(db).issue_token(session.user_id)
    async with connection(manager, bearer) as browser, connection(manager, bearer) as other:
        async def send(client, data):
            await client[0].put({"type": "websocket.receive", "text": json.dumps(data)})
            return await receipt_frame(client[1], "command_receipt")

        legacy = {k: v for k, v in payload.items() if k != "stop_target"}
        for i, invalid in enumerate([legacy, {**legacy, "request_id": None, "attempt_id": None,
                "revision": manager.dispatch_snapshot(session.id)["revision"]}, {**payload, "generation": "old"}]):
            assert (await send(browser, {**invalid, "client_command_id": str(i)}))["code"] == "stale_command"
            assert scope_is_live(scope) and not manager.dispatch_snapshot(session.id)["paused"]
        replies = await asyncio.gather(send(browser, payload), send(other, {**payload, "client_command_id": "esc"}))
        assert sum(r["accepted"] for r in replies) == 1
        assert await send(browser, payload) == replies[0]
    await asyncio.wait_for(original.wait_retirement(), 3)
    async with asyncio.timeout(3):
        while not any(e.get("status") == "interrupted" for e in events):
            await asyncio.sleep(.01)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert detail.dispatch_state.paused and detail.dispatch_state.stop_target is None
    assert detail.dispatch_state.stop_status is None
    assert any(e.get("dispatch_state", {}).get("stop_status") == "stopping" for e in events)
    assert {card.task_id: card.status for card in detail.subagents} == {
        "0": "completed", **{str(i): "interrupted" for i in range(1, 5)}}
    assert (await db.read_session_result(session.id, payload["request_id"])).outcome.status == "success"


@pytest.mark.parametrize("replace_host", [False, True])
async def test_next_request_retires_the_displayed_stop_even_if_old_children_survive(
    claude_runtime, tmp_path, replace_host,
):
    manager, _, session, starts, _ = claude_runtime
    payload = await held_children(manager, session, tmp_path)
    if replace_host:
        await manager.stop_all_held_processes()
    second, current = await hold_next(manager, session, tmp_path, 2)
    original = session._run.backend
    scope = McpScope(session.id, user_id=session.user_id, run_lease_id=original.run_lease_id)
    assert (await process_command(manager, payload, session.user_id))["code"] == "stale_command"
    assert scope_is_live(scope) and manager.dispatch_snapshot(session.id)["stop_target"]["request_id"] == second.request_id
    inject(tmp_path, terminal(current))
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    snapshot = manager.dispatch_snapshot(session.id)
    assert not snapshot["paused"]
    assert len(starts) == 1 + int(replace_host)
    if replace_host:
        assert "stop_target" not in snapshot
    else:
        assert snapshot["stop_target"]["revision"] > payload["stop_target"]["revision"]
    late = await process_command(manager, {**payload, "client_command_id": "late"}, session.user_id)
    assert late["code"] == "stale_command" and scope_is_live(scope)
    assert manager.dispatch_snapshot(session.id) == snapshot


@pytest.mark.parametrize("root", [True, False])
async def test_parsed_terminal_invalidates_stop_before_owner_consumes_it(claude_runtime, tmp_path, monkeypatch, root):
    manager, db, session, _, events = claude_runtime
    if root:
        request, current = await hold_next(manager, session, tmp_path, 1)
        snapshot = manager.dispatch_snapshot(session.id)
        target = snapshot["stop_target"]
        payload = {"type": "interrupt", "client_command_id": "root", "session_id": session.id,
                   "generation": snapshot["generation"], "request_id": request.request_id,
                   "attempt_id": target["attempt_id"], "stop_target": target}
    else:
        payload = await held_children(manager, session, tmp_path)
    backend = session._run.backend
    scope = McpScope(session.id, user_id=session.user_id, run_lease_id=backend.run_lease_id)
    saving, release = asyncio.Event(), asyncio.Event()
    original = db.has_delivery_notice

    async def blocked(sid, delivery_id):
        if delivery_id == "terminal-barrier":
            saving.set()
            await release.wait()
        return await original(sid, delivery_id)

    monkeypatch.setattr(db, "has_delivery_notice", blocked)
    barrier = asyncio.create_task(manager.retain_result_notice(session.id, "terminal-barrier", "Barrier"))
    try:
        await asyncio.wait_for(saving.wait(), 3)
        if root:
            inject(tmp_path, terminal(current))
        else:
            inject(tmp_path, *(child_done(i) for i in range(1, 5)),
                   {"type": "system", "subtype": "task_progress", "session_id": SID, "task_id": "4"})
        async with asyncio.timeout(3):
            while backend.native_attempt_ended_at is None or backend.held_work is not None:
                await asyncio.sleep(.01)
        stop = asyncio.create_task(process_command(manager, payload, session.user_id))
        await asyncio.sleep(0)
        assert scope_is_live(scope) and not stop.done()
    finally:
        release.set()
        await asyncio.wait_for(barrier, 3)
    assert (await asyncio.wait_for(stop, 3))["code"] == "stale_command"
    if root:
        assert (await asyncio.wait_for(request.wait(), 3)).outcome.status == "success"
    else:
        async with asyncio.timeout(3):
            while sum(e.get("task_id") == "4" for e in events) < 3:
                await asyncio.sleep(.01)
    await wait_dispatch_idle(manager, session.id)
    snapshot = manager.dispatch_snapshot(session.id)
    assert not snapshot["paused"] and "stop_target" not in snapshot and scope_is_live(scope)


async def test_failed_host_exit_publishes_unconfirmed_and_preserves_children(claude_runtime, tmp_path, monkeypatch):
    manager, db, session, _, events = claude_runtime
    payload = await held_children(manager, session, tmp_path)
    original = session._run.backend
    retire = original._stop_process
    failed = asyncio.Event()

    async def missing_proof():
        await retire()
        raise RuntimeError("Exit proof unavailable")

    monkeypatch.setattr(original, "_stop_process", missing_proof)
    monkeypatch.setattr(db.health, "fail", lambda *args, **kwargs: failed.set())
    assert (await process_command(manager, payload, session.user_id))["accepted"]
    await asyncio.wait_for(failed.wait(), 3)
    async with asyncio.timeout(3):
        while not any(e.get("dispatch_state", {}).get("stop_status") == "unconfirmed" for e in events):
            await asyncio.sleep(.01)
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert detail.dispatch_state.stop_status == "unconfirmed" and detail.dispatch_state.stop_target is None
    assert sum(card.status == "running" for card in detail.subagents) == 4


@pytest.mark.parametrize("next_attempt", [False, True], ids=["held", "active"])
async def test_stop_retires_held_process_while_admitted_observations_wait_for_publication(
    claude_runtime, tmp_path, monkeypatch, next_attempt,
):
    manager, database, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    first = await manager.start_message(session.id, "Open first attempt")
    previous = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    calls = assistant(previous, "two-agents")
    calls["message"]["content"] = [
        {"type": "tool_use", "id": f"tool-{task_id}", "name": "Agent", "input": {}}
        for task_id in ("unfinished", "completed")
    ]
    inject(tmp_path, calls, *[
        {"type": "system", "subtype": "task_started", "task_id": task_id,
         "tool_use_id": f"tool-{task_id}", "session_id": SID}
        for task_id in ("unfinished", "completed")
    ], terminal(previous))
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    second = None
    if next_attempt:
        second, current = await hold_next(manager, session, tmp_path, 2)
        call = assistant(current, "active-agent")
        call["message"]["content"] = [{"type": "tool_use", "id": "active-tool", "name": "Agent", "input": {}}]
        inject(tmp_path, call, {"type": "system", "subtype": "task_started", "task_id": "active-child",
                               "tool_use_id": "active-tool", "session_id": SID})
        async with asyncio.timeout(3):
            while not any(event.get("task_id") == "active-child" for event in events):
                await asyncio.sleep(.01)
    original = session._run.backend
    assert original is not None
    original_scope = McpScope(session.id, user_id=session.user_id, run_lease_id=original.run_lease_id)
    publishing, release_publication, card_closed = (asyncio.Event() for _ in range(3))
    saving, release_storage, admitted, overflow_read, current_completion = (asyncio.Event() for _ in range(5))
    observe = SessionOwner.offer_observation
    read_notice = database.has_delivery_notice
    read = HarnessRun._handle_line
    bodies = [f"Late observation {index:02}" for index in range(64)]
    omitted = "First omitted late observation"
    remaining = set(bodies)
    task_updates = {"unfinished", "completed"}

    async def hold_publication(event):
        if event["type"] == "delivery_notice" and event.get("content", "").startswith("Publisher barrier"):
            publishing.set()
            await release_publication.wait()
        if event.get("task_id") == "unfinished" and event.get("status") == "interrupted":
            card_closed.set()

    async def hold_owner(session_id, delivery_id):
        if delivery_id == "held-writer-barrier":
            saving.set()
            await release_storage.wait()
        return await read_notice(session_id, delivery_id)

    def observe_admission(owner, command):
        accepted = observe(owner, command)
        if accepted:
            remaining.discard(command.event.content)
            if command.event.subagent is not None:
                task_updates.discard(command.event.subagent.task_id)
            if not remaining and not task_updates:
                admitted.set()
        return accepted

    async def observe_overflow(run, line):
        await read(run, line)
        frame_id = json.loads(line).get("uuid")
        if frame_id == "overflow":
            overflow_read.set()
        if frame_id == "active-completion":
            current_completion.set()

    manager.on_broadcast("held-observation-publication", hold_publication)
    monkeypatch.setattr(database, "has_delivery_notice", hold_owner)
    monkeypatch.setattr(SessionOwner, "offer_observation", observe_admission)
    monkeypatch.setattr(HarnessRun, "_handle_line", observe_overflow)
    assert await manager.retain_result_notice(session.id, "held-publisher-barrier", "Publisher barrier" + "X" * 1024**2)
    barrier = asyncio.create_task(manager.retain_result_notice(session.id, "held-writer-barrier", "Writer barrier"))
    stop = None
    try:
        await asyncio.wait_for(publishing.wait(), 3)
        await asyncio.wait_for(saving.wait(), 3)
        for index, text in enumerate(bodies):
            late = assistant(previous, "same-native-message", uuid=f"late-block-{index}")
            late["message"]["content"] = [{"type": "text", "text": text}]
            inject(tmp_path, late)
        overflow = assistant(previous, "late-overflow", uuid="overflow")
        overflow["message"]["content"] = [{"type": "text", "text": omitted}]
        inject(tmp_path, overflow)
        await asyncio.wait_for(overflow_read.wait(), 3)
        if second is not None:
            assert original.capture_business_input().identity[0] == second.request_id
        else:
            assert original.can_reuse
        inject(tmp_path,
            {"type": "system", "subtype": "task_progress", "task_id": "unfinished", "session_id": SID,
             "description": "Progress before Stop"},
            {"type": "system", "subtype": "task_notification", "task_id": "completed", "session_id": SID,
             "status": "completed", "summary": "Native completion"})
        await asyncio.wait_for(admitted.wait(), 3)
        if next_attempt:
            inject(tmp_path, {"type": "system", "subtype": "task_notification", "task_id": "active-child",
                "session_id": SID, "status": "completed", "uuid": "active-completion"})
            await asyncio.wait_for(current_completion.wait(), 3)
        assert scope_is_live(original_scope)
        snapshot = manager.dispatch_snapshot(session.id)
        target = snapshot["stop_target"]
        stop = asyncio.create_task(process_command(manager, {
            "type": "interrupt", "client_command_id": "stop-tail", "session_id": session.id,
            "generation": snapshot["generation"], "request_id": target["request_id"],
            "attempt_id": target["attempt_id"], "stop_target": target,
        }, session.user_id))
        await asyncio.sleep(0)
        assert not stop.done() and not scope_is_live(original_scope)
        if not next_attempt:
            assert manager.dispatch_snapshot(session.id)["stop_status"] == "stopping"
            assert "stop_target" not in manager.dispatch_snapshot(session.id)
        release_storage.set()
        assert (await asyncio.wait_for(stop, 3))["accepted"]
        await asyncio.wait_for(original.wait_retirement(), 3)
        original_result = await database.read_session_result(session.id, first.request_id)
        async with asyncio.timeout(3):
            while True:
                rows = await database.load_messages(session.id)
                late = [row for row in rows if row["content"] in bodies]
                if len(late) == len(bodies):
                    break
                await asyncio.sleep(.01)
        assert original.retirement_state == "proven"
        assert [row["content"] for row in late] == bodies
        assert all((row["runtime_metadata"]["request_id"], row["runtime_metadata"]["attempt_id"])
                   == (first.request_id, original_result.attempt_id) for row in late)
    finally:
        release_storage.set()
        release_publication.set()
        await asyncio.gather(barrier, *(task for task in [stop] if task is not None), return_exceptions=True)
    if second is not None:
        outcome = (await asyncio.wait_for(second.wait(), 3)).outcome
        assert outcome.status == "interrupted" and outcome.recording_integrity == "complete"
    await wait_dispatch_idle(manager, session.id)
    await asyncio.wait_for(card_closed.wait(), 3)
    assert [event["content"] for event in events if event.get("content") in bodies] == bodies
    assert not any(event.get("content") == omitted for event in events)
    gap, = [event for event in events if event.get("type") == "delivery_notice"
            and (event.get("tool_input") or {}).get("reason") == "native_observations_truncated"]
    assert gap["request_id"] == first.request_id and gap["attempt_id"] == original_result.attempt_id
    detail = await get_session(manager, session.id, user_id=session.user_id)
    assert any(row.seq == gap["seq"] and row.runtime_metadata.request_id == first.request_id for row in detail.messages)
    cards = {card.task_id: card for card in detail.subagents}
    assert (cards["unfinished"].status, cards["unfinished"].description) == ("interrupted", "Progress before Stop")
    assert (cards["completed"].status, cards["completed"].summary) == ("completed", "Native completion")
    if next_attempt:
        assert cards["active-child"].status == "completed"
        assert [event["status"] for event in events if event.get("task_id") == "active-child"] == ["running", "completed"]
    assert [event["status"] for event in events if event.get("task_id") == "unfinished"] == [
        "running", "running", "interrupted"]


async def test_replacing_held_claude_resumes_history_committed_during_preparation(claude_runtime, tmp_path, monkeypatch):
    from server.sessions.owner_runtime import OwnerRuntime

    manager, database, session, starts, _ = claude_runtime
    (tmp_path / "claude-fresh-ids.json").write_text(json.dumps([SID]))
    first = await manager.start_message(session.id, "Open original history")
    assert (await first.wait()).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    original = session._run.backend
    assert original is not None and original.is_alive()
    await manager.update_session_configuration(session.id, {"expected_backend": session.backend, "expected_configuration_version": session.configuration_version, "model": "next-model"}, session.user_id)
    prepared, release = asyncio.Event(), asyncio.Event()
    prepare = OwnerRuntime._prepare_backend_input

    async def hold_prepared(self, *args, **kwargs):
        result = await prepare(self, *args, **kwargs)
        prepared.set()
        await release.wait()
        return result

    monkeypatch.setattr(OwnerRuntime, "_prepare_backend_input", hold_prepared)
    second = await manager.start_message(session.id, "Resume the latest history")
    new_history = "history-from-original-writer"
    try:
        await asyncio.wait_for(prepared.wait(), 2)
        assert original.is_alive() and len(starts) == 1
        # Simulate an independent commit while preparation still holds the
        # old snapshot. A second init on the held pipe cannot change history.
        await database.update_session_field(session.id, claude_session_id=new_history)
    finally:
        release.set()
    completion = await asyncio.wait_for(second.wait(), 3)
    assert completion.outcome.status == "success"
    assert len(starts) == 2 and starts[1].resume_id == new_history
    assert original.retirement_state == "proven"


@pytest.mark.parametrize("models", [
    {}, {"sonnet": {"contextWindow": 200000}}, {MODEL: {"contextWindow": 0}},
    {MODEL: {"contextWindow": True}}, {MODEL: {"contextWindow": "200000"}},
])
async def test_unknown_or_invalid_window_keeps_observed_input(claude_runtime, tmp_path, models):
    manager, _, session, _, _ = claude_runtime
    receipt, current = await hold_next(manager, session, tmp_path, 1)
    inject(tmp_path, assistant(current), terminal(current, models))
    await receipt.wait()
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.sample.used_tokens == 250 and state.sample.capacity_tokens is None


async def test_auto_boundary_does_not_pair_precompact_input_with_late_window(claude_runtime, tmp_path):
    manager, _, session, _, events = claude_runtime
    await (await manager.start_message(session.id, "Before automatic compaction")).wait()
    await wait_dispatch_idle(manager, session.id)
    receipt, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, {"type": "system", "subtype": "status", "status": "compacting", "session_id": SID},
        assistant(current, "summary-request", 999),
        {"type": "system", "subtype": "compact_boundary", "session_id": SID, "uuid": "auto-boundary",
         "compact_metadata": {"trigger": "auto", "pre_tokens": 90000, "post_tokens": 123}},
        terminal(current))
    await receipt.wait()
    await wait_dispatch_idle(manager, session.id)
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.validity == "stale" and state.invalidation.reason == "compacted"
    assert state.activity is None and state.sample.used_tokens == 666
    assert any(e["type"] == "context_state" and e["context_state"]["activity"] == "compacting" for e in events)
    assert not any(item["operation"] == "compact" for item in manager.dispatch_snapshot(session.id)["items"])
    (tmp_path / "claude-plan.json").unlink()
    await (await manager.start_message(session.id, "Next normal sample")).wait()
    refreshed = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert refreshed.validity == "valid" and refreshed.sample.used_tokens == 666


@pytest.mark.parametrize("ending", ["terminal", "eof", "stop"])
async def test_unconfirmed_automatic_compaction_finishes_pending_not_compacting(claude_runtime, tmp_path, ending):
    manager, _, session, _, _ = claude_runtime
    await (await manager.start_message(session.id, "Before automatic compaction")).wait()
    await wait_dispatch_idle(manager, session.id)
    receipt, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, {"type": "system", "subtype": "status", "status": "compacting", "session_id": SID},
        {"type": "system", "subtype": "status", "status": None, "session_id": SID})
    await context_when(manager, session, lambda state: state.activity == "compacting")
    if ending == "stop":
        assert await manager.interrupt(session.id)
    else:
        inject(tmp_path, terminal(current) if ending == "terminal" else {"__exit": True})
    result = await asyncio.wait_for(receipt.wait(), 5)
    if ending == "stop":
        assert result.outcome.status == "interrupted"
    await wait_dispatch_idle(manager, session.id)
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.validity == "stale" and state.invalidation.reason == "operation_unconfirmed"
    assert state.activity is None and state.sample.used_tokens == 666


async def test_retirement_observations_preserve_normal_claude_continuation(claude_runtime, tmp_path, monkeypatch):
    manager, _, session, starts, _ = claude_runtime
    monkeypatch.setattr(type(manager), "_TRANSIENT_RETRY_BASE_DELAY", 0.0)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"fail_once": True}))
    receipt = await manager.start_message(session.id, "Original request with possible effects")
    result = await asyncio.wait_for(receipt.wait(), 5)
    assert result.outcome.status == "success"
    assert result.outcome.recovery["transient"] == 1
    records = await inputs(tmp_path, 2)
    assert records[1]["input"]["message"]["content"].startswith("Continue the user's")
    assert len(starts) == 2 and starts[1].resume_id == SID


async def test_post_boundary_sample_survives_duplicate_boundary_and_old_sample(claude_runtime, tmp_path):
    manager, _, session, _, _ = claude_runtime
    receipt, current = await hold_next(manager, session, tmp_path, 1)
    boundary = {"type": "system", "subtype": "compact_boundary", "session_id": SID, "uuid": "auto-boundary",
                "compact_metadata": {"trigger": "auto", "pre_tokens": 90000, "post_tokens": 123}}
    inject(tmp_path, assistant(current, "pre", 90000),
        {"type": "system", "subtype": "status", "status": "compacting", "session_id": SID},
        assistant(current, "summary", 999), boundary,
        assistant(current, "pre", 90000), assistant(current, "summary", 999),
        assistant(current, "post", 300), boundary, terminal(current))
    await receipt.wait()
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.validity == "valid" and state.activity is None
    assert state.sample.used_tokens == 350 and state.sample.capacity_tokens == 200000
    assert state.sample.source.native_sample_id == "post"


@pytest.mark.parametrize("invalid", [-1, True, 1.25, "200", None])
async def test_invalid_native_input_does_not_replace_last_sample(claude_runtime, tmp_path, invalid):
    manager, _, session, _, _ = claude_runtime
    receipt, current = await hold_next(manager, session, tmp_path, 1)
    inject(tmp_path, assistant(current, "valid", 200), assistant(current, "bad", invalid), terminal(current))
    await receipt.wait()
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.sample.used_tokens == 250 and state.sample.source.native_sample_id == "valid"


async def test_claude_replaces_host_and_precisely_resumes_for_next_sample(claude_runtime, tmp_path):
    manager, _, session, starts, _ = claude_runtime
    await (await manager.start_message(session.id, "Keep original history")).wait()
    await wait_dispatch_idle(manager, session.id)
    assert await manager.stop_all_held_processes() == 1
    receipt = await manager.start_message(session.id, "Continue exact native history")
    assert (await receipt.wait()).outcome.status == "success"
    records = await inputs(tmp_path, 2)
    assert records[0]["pid"] != records[1]["pid"]
    arguments = records[1]["argv"]
    assert arguments[arguments.index("--resume") + 1] == SID
    assert len(starts) == 2 and starts[1].resume_id == SID
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.validity == "valid" and state.sample.source.request_id == receipt.request_id


async def test_held_old_input_compaction_frames_do_not_invalidate_current_sample(claude_runtime, tmp_path):
    manager, _, session, _, _ = claude_runtime
    await (await manager.start_message(session.id, "First request")).wait()
    await wait_dispatch_idle(manager, session.id)
    old = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    receipt, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path, assistant(current, "current", 300),
        {"type": "system", "subtype": "status", "status": "compacting", "session_id": SID,
         "user_message_uuids": [old]},
        {"type": "system", "subtype": "compact_boundary", "session_id": SID, "uuid": "old-boundary",
         "user_message_uuid": old, "compact_metadata": {"trigger": "auto", "pre_tokens": 90000}},
        terminal(current))
    await receipt.wait()
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.validity == "valid" and state.sample.used_tokens == 350


async def test_notification_terminal_does_not_close_active_compaction_observation(claude_runtime, tmp_path):
    manager, _, session, _, _ = claude_runtime
    await (await manager.start_message(session.id, "Before background notification")).wait()
    await wait_dispatch_idle(manager, session.id)
    receipt, current = await hold_next(manager, session, tmp_path, 2)
    inject(tmp_path,
        {"type": "system", "subtype": "status", "status": "compacting", "session_id": SID},
        {"type": "result", "subtype": "success", "is_error": False, "session_id": SID,
         "origin": {"kind": "task-notification", "producer": "session-task"},
         "result": "Earlier background task finished", "modelUsage": {MODEL: {"contextWindow": 1000000}}},
        {"type": "system", "subtype": "compact_boundary", "session_id": SID, "uuid": "actual-boundary",
         "compact_metadata": {"trigger": "auto", "pre_tokens": 90000}},
        assistant(current, "actual-post", 300), terminal(current))
    await receipt.wait()
    await wait_dispatch_idle(manager, session.id)
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.validity == "valid" and state.activity is None
    assert state.sample.used_tokens == 350 and state.sample.capacity_tokens == 200000
    assert state.sample.source.native_sample_id == "actual-post"


@pytest.mark.parametrize("opening", ["same_attempt", "held", "cold"])
@pytest.mark.parametrize("usage", [None, {"input_tokens": -1}, "missing_id"])
async def test_model_change_without_usage_cannot_reuse_old_model_window(claude_runtime, tmp_path, opening, usage):
    manager, _, session, _, _ = claude_runtime
    if opening != "same_attempt":
        await (await manager.start_message(session.id, "Observe model A")).wait()
        await wait_dispatch_idle(manager, session.id)
        if opening == "cold":
            await manager.stop_all_held_processes()
    count = 1 if opening == "same_attempt" else 2
    receipt, current = await hold_next(manager, session, tmp_path, count)
    if opening == "same_attempt":
        inject(tmp_path, assistant(current, "model-a", 200))
    changed = assistant(current, "model-b", model="actual-model-b")
    changed["message"]["usage"] = None if usage == "missing_id" else usage
    if usage == "missing_id":
        changed["message"].pop("id")
    inject(tmp_path, changed, terminal(current, {
        MODEL: {"contextWindow": 200000}, "actual-model-b": {"contextWindow": 1000000}}))
    await receipt.wait()
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.validity == "stale" and state.invalidation.reason == "native_context_changed"
    assert state.sample.actual_model == MODEL


async def test_refined_new_model_sample_recovers_after_missing_usage(claude_runtime, tmp_path):
    manager, _, session, _, _ = claude_runtime
    receipt, current = await hold_next(manager, session, tmp_path, 1)
    changed = assistant(current, "new-model", model="actual-model-b")
    changed["message"]["usage"] = None
    inject(tmp_path, assistant(current, "old-model", 200), changed)
    await context_when(manager, session, lambda state: state.validity == "stale")
    inject(tmp_path, assistant(current, "new-model", 300, model="actual-model-b"),
        terminal(current, {MODEL: {"contextWindow": 200000}, "actual-model-b": {"contextWindow": 400000}}))
    await receipt.wait()
    state = (await get_session(manager, session.id, user_id=session.user_id)).context_state
    assert state.validity == "valid" and state.sample.actual_model == "actual-model-b"
    assert state.sample.used_tokens == 350 and state.sample.capacity_tokens == 400000


async def test_claude_damaged_message_id_preserves_sources_and_terminal(claude_runtime, tmp_path):
    manager, database, session, _, events = claude_runtime
    receipt, current = await hold_next(manager, session, tmp_path, 1)
    answer = assistant(current, "message\ud800")
    answer["message"]["content"] = [{"type": "text", "text": "original answer"}]
    inject(tmp_path, answer, terminal(current, reply="original answer"))
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    saved = await database.read_session_result(session.id, receipt.request_id)
    assert saved.reply_text() == "original answer"
    identifier = saved.outcome.final_answer.source.message_id
    assert identifier and identifier.encode()
    detail = await get_session(manager, session.id, user_id=session.user_id, view="browser")
    row, = [m for m in detail.messages if m.content == "original answer"]
    assert row.runtime_metadata.record.source.message_id == identifier
    live = LiveReply(receipt.request_id, session_id=session.id, backend=session.backend)
    for event in events:
        live.observe(event)
    assert live.text() == saved.reply_text()


@pytest.mark.parametrize("match", [True, False])
async def test_claude_compares_original_answer_before_display_replacement(claude_runtime, tmp_path, match):
    manager, database, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    receipt = await manager.start_message(session.id, "Original answer")
    source = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    answer = assistant(source, "final")
    raw = "原文🙂\ud800尾"
    answer["message"]["content"] = [{"type": "text", "text": raw}]
    inject(tmp_path, {"type": "assistant", "message": None}, {"type": "user", "message": {"content": None}},
           {"type": "stream_event", "event": "bad"},
           {"type": "stream_event", "event": {"type": "content_block_delta", "delta": ["bad"]}},
           answer, terminal(source, reply=raw if match else "原文🙂\udfff尾"))
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    saved = await database.read_session_result(session.id, receipt.request_id)
    assert (saved.outcome.final_answer is not None) is match
    if match:
        assert saved.reply_text() == "原文🙂�尾"
    detail = await get_session(manager, session.id, user_id=session.user_id, view="browser")
    assert any(row.content == "原文🙂�尾" for row in detail.messages)
    assert any(row.get("content") == "原文🙂�尾" for row in events)


async def test_claude_surrogates_in_nested_tool_fields_are_safe_for_browser_history(claude_runtime, tmp_path):
    manager, database, session, _, events = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    receipt = await manager.start_message(session.id, "Inspect")
    source = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    frame = assistant(source, "tools")
    frame["message"]["content"] = [{"type": "tool_use", "name": "Read", "id": "tool",
                                   "input": {"path": ["原文\ud800尾"], chr(0xd800): 1, "�": 2, chr(0xdfff): 3}}]
    inject(tmp_path, frame, {"type": "user", "session_id": SID, "message": {"content": [
        {"type": "tool_result", "tool_use_id": "tool", "content": "完成\ud800"}]}}, terminal(source))
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    history = await database.load_messages(session.id)
    saved = await get_session(manager, session.id, user_id=session.user_id, view="browser")
    for rows, key, text in [(history, "tool_input", "content"), (events, "input", "output"),
                            ([message.model_dump() for message in saved.messages], "tool_input", "content")]:
        opening, = [row for row in rows if row["type"] == "tool_use"]
        assert opening[key]["path"] == ["原文�尾"]
        assert opening[key]["�"] == 2
        assert sorted(v for v in opening[key].values() if isinstance(v, int)) == [1, 2, 3]
        assert any(row.get(text) == "完成�" for row in rows)
