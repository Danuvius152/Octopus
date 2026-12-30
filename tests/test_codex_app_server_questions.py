"""Original product questions and wire responses through the owned native host."""

import asyncio
import json

import pytest

from server.question_resolution import AnswerSource
from server.sessions.client_submissions import submit_client_message
from tests import native_app_server as native_tests
from tests.codex_question_evidence import (
    native_question_evidence as native_question_evidence,
)
from tests.native_app_server import (
    ROOT,
    inject,
    item,
    question_request,
    start_output,
    terminal,
    until,
    wire_frames,
)
from tests.session_runtime import wait_dispatch_idle


async def test_native_resolved_closes_the_original_form_with_its_own_reason(native_runtime, tmp_path):
    manager, database, session, _mode, _starts, events = native_runtime
    await start_output(native_runtime)
    inject(tmp_path, question_request("original-resolved"))
    await until(lambda: manager.get_pending_questions(session.id))
    original, = manager.get_pending_questions(session.id)
    inject(tmp_path, {"method": "serverRequest/resolved", "params": {
        "threadId": ROOT, "requestId": original.native_ref.server_request_id}})
    await until(lambda: any(event["type"] == "question_closed" for event in events))
    closed = next(event for event in events if event["type"] == "question_closed")
    assert closed["question_id"] == original.question_id and closed["reason"] == "native_resolved"
    result = await database.get_question_result(session.id, original.question_id)
    assert result["reason"] == "native_resolved"
    inject(tmp_path, terminal())
    await wait_dispatch_idle(manager, session.id)


async def test_large_optional_question_snooze_reaches_the_original_browser(native_runtime, tmp_path):
    from server.deps import get_user_manager
    from tests.websocket_client import connection, frame, receipt_frame

    manager, _, session, _, _, events = native_runtime
    bearer = await get_user_manager().issue_token(session.user_id)
    async with connection(manager, bearer) as browser:
        await start_output(native_runtime)
        request = question_request("large-optional")
        request["params"]["isBlocking"] = False
        request["params"]["questions"][0]["question"] = "q" * (300 * 1024)
        inject(tmp_path, request)
        original = await receipt_frame(browser[1], "question_request")
        assert original["body_state"] == "preview" and original["questions"] == []
        await browser[0].put({"type": "websocket.receive", "text": json.dumps({
            "type": "snooze_question", "session_id": session.id, "client_command_id": "large-snooze",
            "question_id": original["question_id"], "request_id": original["request_id"], "attempt_id": original["attempt_id"],
        })})
        seen = {}
        while not {"question_snoozed", "command_receipt"} <= seen.keys():
            shown = await frame(browser[1])
            assert shown["type"] != "browser_unavailable"
            seen[shown["type"]] = shown
        paused = seen["question_snoozed"]
        assert seen["command_receipt"]["accepted"]
        assert paused["snoozed"] and paused["deadline"] is None and "questions" not in paused
        assert paused["question_id"] == original["question_id"] and paused["request_id"] == original["request_id"]
        assert paused["attempt_id"] == original["attempt_id"] and paused["seq"] > original["seq"]
        full = next(event for event in events if event["type"] == "question_snoozed")
        assert full["questions"] == request["params"]["questions"]
        inject(tmp_path, terminal())
        await wait_dispatch_idle(manager, session.id)

native_runtime = native_tests.native_runtime


async def test_nonblocking_question_does_not_suspend_idle_retirement(native_runtime, tmp_path, monkeypatch):
    from server.config import settings

    manager, database, session, _, starts, _ = native_runtime
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", .5)
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 0)
    receipt = await start_output(native_runtime)
    run = session._run.backend
    request = question_request("nonblocking")
    request["params"]["isBlocking"] = False
    inject(tmp_path, request)
    await until(lambda: manager.get_pending_questions(session.id))
    question, = manager.get_pending_questions(session.id)
    assert question.request_id == receipt["request_id"]
    assert question.native_ref.blocking is False

    inject(tmp_path, item("exact-native-thread", "turn-1", "partial", "Before idle expiry"))
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "failed" and result.outcome.code == "turn_timeout"
    assert result.outcome.recovery["idle"] == 0
    assert result.fragments == ("Before idle expiry",)
    assert not manager.get_pending_questions(session.id)
    assert run.retirement_state == "proven" and len(starts) == 1
    assert not await manager.answer_question(session.id, question.question_id, [{"text": "late"}])
    assert not [frame for frame in wire_frames(tmp_path) if "result" in frame and "method" not in frame]
    closed, = [row for row in await database.load_messages(session.id) if row["type"] == "question_closed"]
    assert closed["tool_use_id"] == question.question_id


async def test_two_question_answers_keep_native_ids_and_saved_original_request(native_runtime, tmp_path, native_question_evidence):
    manager, database, session, _, starts, _ = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    request = question_request("two-questions")
    request["params"]["questions"] = [
        {"id": "description", "header": "Text", "question": "Describe the change"},
        {"id": "direction", "header": "Direction", "question": "Choose a direction", "options": [
            {"label": "North", "description": "First"}, {"label": "South", "description": "Second"},
        ]},
    ]
    inject(tmp_path, request)
    await until(lambda: manager.get_pending_questions(session.id))
    question, = manager.get_pending_questions(session.id)
    ref = question.native_ref
    assert ref.question_ids == ("description", "direction")
    assert question.request_id == receipt["request_id"]
    assert await manager.answer_question(session.id, question.question_id,
        [{"text": "Use cobalt"}, {"selected": ["South"]}],
        source=AnswerSource("account", user_id=session.user_id))
    await until(lambda: any(frame.get("id") == "two-questions" for frame in wire_frames(tmp_path)))
    reply, = [frame for frame in wire_frames(tmp_path) if "result" in frame and "method" not in frame]
    assert reply == {"id": ref.server_request_id, "result": {"answers": {
        "description": {"answers": ["Use cobalt"]}, "direction": {"answers": ["South"]},
    }}}
    stages, _, replies = native_question_evidence
    assert stages["writeback"] == "passed" and replies == [(run, ref, reply)]
    inject(tmp_path, terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    saved_request, = [row for row in rows if row["type"] == "question_request"]
    saved_answer, = [row for row in rows if row["type"] == "question_answer"]
    assert saved_request["tool_use_id"] == saved_answer["tool_use_id"] == question.question_id
    assert saved_request["tool_input"]["native_question"]["server_request_id"] == ref.server_request_id
    resolution = saved_answer["tool_input"]["question_resolution"]
    assert resolution["request_id"] == saved_request["tool_input"]["request_id"] == receipt["request_id"]
    assert resolution["attempt_id"] == saved_request["tool_input"]["attempt_id"] == ref.attempt_id
    assert resolution["answers"][0]["text"] == "Use cobalt"
    assert resolution["answers"][1]["selected"] == [{"label": "South", "option_index": 1}]
    assert (await database.read_session_result(session.id, receipt["request_id"])).outcome.status == "success"
    assert run.retirement_state == "proven" and len(starts) == 1


@pytest.mark.parametrize("choice", [0, 1, 2])
async def test_native_options_keep_distinct_wire_labels_after_display_replacement(native_runtime, tmp_path, choice):
    manager, database, session, *_ = native_runtime
    await start_output(native_runtime)
    request = question_request("choices")
    request["params"]["questions"][0]["id"] = "q\ud800"
    labels = ["East\ud800", "East\udfff", "East�"]
    request["params"]["questions"][0]["options"] = [{"label": label} for label in labels]
    inject(tmp_path, request)
    await until(lambda: manager.get_pending_questions(session.id))
    question, = manager.get_pending_questions(session.id)
    shown = [option["label"] for option in question.questions[0]["options"]]
    assert len(set(shown)) == 3 and shown[2] == labels[2]
    assert all("East�" in label for label in shown)
    assert await manager.answer_question(session.id, question.question_id, [{"selected": [shown[choice]]}],
                                         source=AnswerSource("account", user_id=session.user_id))
    await until(lambda: any(frame.get("id") == "choices" for frame in wire_frames(tmp_path)))
    reply, = [frame for frame in wire_frames(tmp_path) if frame.get("id") == "choices"]
    assert reply["result"]["answers"]["q\ud800"]["answers"] == [labels[choice]]
    inject(tmp_path, terminal())
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    opened, = [row for row in rows if row["type"] == "question_request"]
    json.dumps(opened["tool_input"], ensure_ascii=False).encode()
    saved, = [row for row in rows if row["type"] == "question_answer"]
    answer, = saved["tool_input"]["question_resolution"]["answers"]
    assert answer["selected"] == [{"option_index": choice, "label": shown[choice]}]


async def test_original_question_answer_uses_server_namespace_and_saved_source(native_runtime, tmp_path):
    manager, database, session, mode, _, events = native_runtime
    mode[0] = "control_question"
    receipt = await submit_client_message(manager, session.id, "Ask me", [], "question", wiki_mode=None)
    await until(lambda: manager.get_pending_questions(session.id))
    question = manager.get_pending_questions(session.id)[0]
    assert question.request_id == receipt["request_id"]
    assert question.questions[0]["question"] == "Choose one"
    source = AnswerSource("account", user_id=session.user_id)
    assert await manager.answer_question(session.id, question.question_id, [{"selected": ["B"]}], source=source)
    assert not await manager.answer_question(session.id, question.question_id, [{"selected": ["A"]}], source=source)
    await until(lambda: any("result" in frame and "method" not in frame for frame in wire_frames(tmp_path)))
    answers = [frame for frame in wire_frames(tmp_path) if "result" in frame and "method" not in frame]
    start = next(frame for frame in wire_frames(tmp_path) if frame.get("method") == "turn/start")
    assert answers == [{"id": start["id"], "result": {"answers": {"choice": {"answers": ["B"]}}}}]
    await until(lambda: any(event["type"] == "question_answer" for event in events))
    rows = await database.load_messages(session.id)
    answer = next(row for row in rows if row["type"] == "question_answer")
    assert answer["tool_input"]["question_resolution"]["source"] == {"kind": "account", "user_id": session.user_id}
    assert answer["tool_input"]["question_resolution"]["answers"][0]["selected"] == [{"label": "B", "option_index": 1}]


@pytest.mark.parametrize("close", ["terminal", "resolved", "stop", "disconnect"])
async def test_closure_at_write_lock_prevents_old_answer(native_runtime, tmp_path, close, native_question_evidence):
    manager, _, session, mode, _, _ = native_runtime
    mode[0] = "control_question"
    await submit_client_message(manager, session.id, "Ask", [], "question", wiki_mode=None)
    await until(lambda: manager.get_pending_questions(session.id))
    question = manager.get_pending_questions(session.id)[0]
    run = session._run.backend
    await run._write_lock.acquire()
    try:
        assert await manager.answer_question(session.id, question.question_id, [{"text": "old answer"}])
        if close == "terminal":
            inject(tmp_path, terminal())
            await until(lambda: not run.steering_open)
        elif close == "resolved":
            start = next(frame for frame in wire_frames(tmp_path) if frame.get("method") == "turn/start")
            inject(tmp_path, {"method": "serverRequest/resolved", "params": {
                "threadId": "exact-native-thread", "requestId": start["id"]}})
            await until(lambda: not run.question_open(question.native_ref))
        elif close == "stop":
            await manager.interrupt(session.id)
        else:
            run.close_stdin()
            await until(lambda: not run.question_open(question.native_ref))
    finally:
        run._write_lock.release()
    await until(lambda: not run._question_replies)
    assert not [frame for frame in wire_frames(tmp_path) if "result" in frame and "method" not in frame]
    stages, _, replies = native_question_evidence
    assert stages["writeback"] == "unknown" and not replies
    assert not manager.has_pending_question(session.id, question.question_id)


async def test_terminal_is_read_while_input_proof_commit_waits(native_runtime, tmp_path, monkeypatch):
    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 30)
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "control_question"
    entered, release = asyncio.Event(), asyncio.Event()
    record = database.record_native_input

    async def gated(session_id, request_id, evidence, **kwargs):
        if evidence.state == "accepted":
            entered.set()
            await release.wait()
        await record(session_id, request_id, evidence, **kwargs)

    monkeypatch.setattr(database, "record_native_input", gated)
    try:
        await submit_client_message(manager, session.id, "Ask", [], "question", wiki_mode=None)
        await asyncio.wait_for(entered.wait(), 3)
        run = session._run.backend
        inject(tmp_path, terminal())
        await until(lambda: run.retirement_state != "pending" or run._retirement_started.is_set())
        assert not run.steering_open
        assert run._stream_failure is None
    finally:
        release.set()


@pytest.mark.parametrize("waiting", ["blocking", "snoozed"])
async def test_native_question_and_terminal_advance_behind_full_publication(native_runtime, tmp_path, waiting):
    from tests.native_app_server import item
    manager, database, session, mode, _, events = native_runtime
    mode[0] = "control_output"
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(event):
        if event.get("type") == "assistant_text":
            entered.set()
            await release.wait()

    manager.on_broadcast("blocked-presentation", hold)
    try:
        await submit_client_message(manager, session.id, "Wait", [], "question", wiki_mode=None)
        await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
        run = session._run.backend
        inject(tmp_path, item("exact-native-thread", "turn-1", "prefix", "x" * (1024 * 1024 + 1)))
        await asyncio.wait_for(entered.wait(), 3)
        inject(tmp_path, {"id": 0, "method": "item/tool/requestUserInput", "params": {
            "threadId": "exact-native-thread", "turnId": "turn-1", "itemId": "ask", "isBlocking": waiting == "blocking",
            "questions": [{"id": "q", "header": "Choice", "question": "Still answer?"}]}})
        await until(lambda: manager.get_pending_questions(session.id))
        question = manager.get_pending_questions(session.id)[0]
        if waiting == "snoozed":
            from server.sessions.commands import process_command
            assert (await process_command(manager, {
                "type": "snooze_question", "session_id": session.id, "client_command_id": "snooze-full-publisher",
                "question_id": question.question_id, "request_id": question.request_id, "attempt_id": question.attempt_id,
            }, session.user_id, source=AnswerSource("account", user_id=session.user_id)))["accepted"]
        assert await manager.answer_question(session.id, question.question_id, [{"text": "yes"}])
        await until(lambda: any(frame.get("id") == 0 and "result" in frame for frame in wire_frames(tmp_path)))
        inject(tmp_path, terminal())
        await until(lambda: run.retirement_state == "proven")
        assert not manager.get_pending_questions(session.id)
        assert not release.is_set()
    finally:
        release.set()
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    assert [row["type"] for row in rows].count("question_answer") == 1
    assert [event["type"] for event in events if event.get("question_id") == question.question_id] == (
        ["question_request", "question_snoozed", "question_answer"] if waiting == "snoozed" else
        ["question_request", "question_answer"])


@pytest.mark.parametrize("method,result", [
    ("item/commandExecution/requestApproval", {"decision": "decline"}),
    ("item/fileChange/requestApproval", {"decision": "decline"}),
    ("item/permissions/requestApproval", {"permissions": {}, "scope": "turn"}),
    ("mcpServer/elicitation/request", {"action": "decline"}),
    ("item/tool/call", {"success": False, "contentItems": [{"type": "inputText", "text": "No dynamic tool is registered for this request"}]}),
])
async def test_native_requests_preserve_permission_policy(native_runtime, tmp_path, method, result):
    manager, _, session, mode, _, _ = native_runtime
    mode[0] = "control_output"
    await submit_client_message(manager, session.id, "Request", [], "request", wiki_mode=None)
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    inject(tmp_path, {"id": 0, "method": method, "params": {
        "threadId": "child", "turnId": "child-turn", "itemId": "approval", "callId": "dynamic"}})
    await until(lambda: any(frame.get("id") == 0 and "result" in frame for frame in wire_frames(tmp_path)))
    assert next(frame for frame in wire_frames(tmp_path) if frame.get("id") == 0) == {"id": 0, "result": result}
    assert not manager.get_pending_questions(session.id)


async def test_replayed_native_approval_is_answered_once(native_runtime, tmp_path):
    manager, _, session, mode, _, _ = native_runtime
    mode[0] = "control_output"
    await submit_client_message(manager, session.id, "Request", [], "request", wiki_mode=None)
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {
        "threadId": "child", "turnId": "child-turn", "itemId": "approval"}}
    inject(tmp_path, approval)
    await until(lambda: any(frame.get("id") == 12 and "result" in frame for frame in wire_frames(tmp_path)))
    inject(tmp_path, approval, {**approval, "id": 13})
    await until(lambda: any(frame.get("id") == 13 and "result" in frame for frame in wire_frames(tmp_path)))
    assert [frame["id"] for frame in wire_frames(tmp_path) if frame.get("id") in {12, 13}] == [12, 13]


@pytest.mark.parametrize("conflict", ["method", "threadId", "turnId", "itemId"])
async def test_native_request_identity_conflict_retires_with_only_the_original_reply(native_runtime, tmp_path, conflict):
    manager, database, session, *_ = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {
        "threadId": "child", "turnId": "child-turn", "itemId": "approval"}}
    inject(tmp_path, approval)
    await until(lambda: any(frame.get("id") == 12 for frame in wire_frames(tmp_path)))
    if conflict == "method":
        repeated = {**approval, "method": "item/unknown/request"}
    else:
        repeated = {**approval, "params": {**approval["params"], conflict: "other"}}
    inject(tmp_path, repeated)
    await wait_dispatch_idle(manager, session.id)
    assert run.protocol_issues.get("fatal_protocol_error") == 1
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.outcome.status == "failed"
    assert [frame for frame in wire_frames(tmp_path) if frame.get("id") == 12] == [
        {"id": 12, "result": {"permissions": {}, "scope": "turn"}}]


@pytest.mark.parametrize("question_state", ["open", "resolved", "revoked"])
async def test_full_control_queue_records_only_eligible_question_reply_failures(native_runtime, tmp_path, question_state):
    manager, database, session, *_ = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    inject(tmp_path, question_request("stale-form"))
    await until(lambda: manager.get_pending_questions(session.id))
    question, = manager.get_pending_questions(session.id)
    ref = question.native_ref
    assert ref is not None
    approval = {"method": "item/permissions/requestApproval", "params": {"threadId": "child"}}

    async with run._write_lock:
        inject(tmp_path, {"__raw_stdout": "\n".join(
            json.dumps({**approval, "id": identifier}) for identifier in range(64))})
        await until(lambda: len(run._question_replies) == 64)
        if question_state == "resolved":
            inject(tmp_path, {"method": "serverRequest/resolved", "params": {
                "threadId": ROOT, "requestId": ref.server_request_id}})
            await until(lambda: not run.question_open(ref))
        elif question_state == "revoked":
            run.close_admission()
        assert len(run._question_replies) == 64
        if question_state == "open":
            assert run.question_open(ref)
            assert await manager.answer_question(session.id, question.question_id, [{"text": "saved answer"}])
            assert run.collection_error.error_code == "native_control_overflow"
        else:
            # The local answer may have committed before the original reply scope closed.
            run.reply_question(ref, None)
            assert run.collection_error is None

    inject(tmp_path, terminal())
    await wait_dispatch_idle(manager, session.id)
    assert run.retirement_state == "proven"
    replies = [frame["id"] for frame in wire_frames(tmp_path) if "result" in frame and "method" not in frame]
    assert replies == list(range(64))
    saved = await database.read_session_result(session.id, receipt["request_id"])
    if question_state == "open":
        result = await database.get_question_result(session.id, question.question_id)
        assert result["resolution"]["answers"][0]["text"] == "saved answer"
        assert saved.outcome.status == "failed"
        assert saved.outcome.recording_issues == {
            "native_control_overflow": 1,
            "native_response_failed": 1,
            "native_response_failed_not_written": 1,
        }
        overflow, reply_failure = saved.outcome.recording_locations
        assert overflow["kind"] == "native_control_overflow"
        assert reply_failure["kind"] == "native_response_failed"
        assert reply_failure["reply_may_have_written"] is False
    else:
        assert saved.outcome.status == "success" and not saved.outcome.recording_issues


async def test_answered_native_question_cannot_reopen_during_reply_drain(native_runtime, tmp_path, monkeypatch):
    manager, database, session, *_ = native_runtime
    await start_output(native_runtime)
    original_frame = question_request("answered")
    inject(tmp_path, original_frame)
    await until(lambda: manager.get_pending_questions(session.id))
    original, = manager.get_pending_questions(session.id)
    run = session._run.backend
    draining, release = asyncio.Event(), asyncio.Event()
    stdin = run._process.stdin
    drain = stdin.drain

    async def block_drain():
        await drain()
        draining.set()
        await release.wait()

    monkeypatch.setattr(stdin, "drain", block_drain)
    try:
        assert await manager.answer_question(session.id, original.question_id, [{"text": "original answer"}])
        await asyncio.wait_for(draining.wait(), 3)
        inject(tmp_path, original_frame, question_request("next"))
        await until(lambda: any(question.native_ref.server_request_id == "next"
                                for question in manager.get_pending_questions(session.id)))
        assert [q.native_ref.server_request_id for q in manager.get_pending_questions(session.id)] == ["next"]
        assert len([frame for frame in wire_frames(tmp_path) if frame.get("id") == "answered"]) == 1
        saved = await database.get_question_result(session.id, original.question_id)
        assert saved["resolution"]["answers"][0]["text"] == "original answer"
    finally:
        release.set()


async def test_matching_native_resolution_revokes_a_queued_approval(native_runtime, tmp_path):
    manager, _, session, *_ = native_runtime
    await start_output(native_runtime)
    run = session._run.backend
    approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}

    def resolved(identifier, thread):
        return {"method": "serverRequest/resolved", "params": {"threadId": thread, "requestId": identifier}}

    async with run._write_lock:
        inject(tmp_path, approval, {**approval, "id": 13}, resolved(12, "child"), resolved(13, "other"),
               question_request("marker"))
        await until(lambda: manager.get_pending_questions(session.id))
    await until(lambda: any(frame.get("id") == 13 for frame in wire_frames(tmp_path)))
    assert [frame["id"] for frame in wire_frames(tmp_path) if frame.get("id") in {12, 13}] == [13]


async def test_child_approval_can_be_declined_during_original_retirement(native_runtime, tmp_path):
    manager, _, session, *_ = native_runtime
    await start_output(native_runtime)
    run = session._run.backend
    approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}
    frames = [terminal(), {"method": "thread/status/changed", "params": {"threadId": ROOT}},
              approval, approval, question_request("too-late")]
    inject(tmp_path, {"__raw_stdout": "\n".join(map(json.dumps, frames))})
    await wait_dispatch_idle(manager, session.id)
    assert [frame for frame in wire_frames(tmp_path) if frame.get("id") in {12, "too-late"}] == [
        {"id": 12, "result": {"permissions": {}, "scope": "turn"}}]
    assert not manager.get_pending_questions(session.id)
    assert run.retirement_state == "proven"


async def test_retirement_reads_approval_buffered_before_the_reader_resumes(native_runtime, tmp_path, monkeypatch):
    manager, _, session, *_ = native_runtime
    await start_output(native_runtime)
    run = session._run.backend
    stdout = run._process.stdout
    interrupt = run._driver.interrupt
    fed = False

    async def buffer_approval(host):
        nonlocal fed
        await interrupt(host)
        await until(lambda: stdout._waiter is not None and not stdout._waiter.done())
        waiter = stdout._waiter
        approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}
        line_number = run._stdout_line_number
        # Subprocess transport callbacks feed the same StreamReader. Return
        # directly to retirement, ahead of the newly runnable stdout reader.
        stdout.feed_data((json.dumps(approval) + "\n").encode())
        assert waiter.done() and run._stdout_line_number == line_number
        fed = True

    monkeypatch.setattr(run._driver, "interrupt", buffer_approval)
    inject(tmp_path, terminal())
    await wait_dispatch_idle(manager, session.id)
    assert fed
    assert [frame for frame in wire_frames(tmp_path) if frame.get("id") == 12] == [
        {"id": 12, "result": {"permissions": {}, "scope": "turn"}}]
    assert run.retirement_state == "proven"


@pytest.mark.parametrize("blocked", ["question_replies", "protocol_interrupt"])
async def test_delayed_retirement_uses_only_the_remaining_control_budget(native_runtime, tmp_path, monkeypatch, blocked):
    manager, _, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    stdin = run._process.stdin
    stop_process, drain, close = run._stop_process, stdin.drain, stdin.close
    retiring, release, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    closed_at = []
    interrupts = []

    async def delayed_stop():
        retiring.set()
        await release.wait()
        await stop_process()

    async def block_drain():
        await drain()
        draining.set()
        await asyncio.Event().wait()

    async def block_interrupt(_host):
        interrupts.append(loop.time())
        await asyncio.Event().wait()

    def record_close():
        closed_at.append(loop.time())
        close()

    monkeypatch.setattr(run, "_stop_process", delayed_stop)
    monkeypatch.setattr(run._driver, "interrupt", block_interrupt)
    monkeypatch.setattr(stdin, "close", record_close)
    if blocked == "question_replies":
        monkeypatch.setattr(stdin, "drain", block_drain)
    try:
        inject(tmp_path, terminal())
        await asyncio.wait_for(retiring.wait(), 2)
        deadline = run._retirement_control_until
        assert deadline is not None
        await asyncio.sleep(max(0, deadline - loop.time() - 0.2))
        if blocked == "question_replies":
            approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}
            stdout = run._process.stdout
            stdout.feed_data((json.dumps(approval) + "\n").encode())
            await asyncio.wait_for(draining.wait(), 1)
            reply, = run._question_replies
            request = run._native_requests[12]
        assert loop.time() < deadline
    finally:
        release.set()
    await wait_dispatch_idle(manager, session.id)
    budgets = {phase["phase"]: phase["grace_ms"] for phase in run.retirement_phases}
    assert 0 < budgets[blocked] < 230
    assert closed_at[0] < deadline + 0.2
    if blocked == "question_replies":
        assert not interrupts
        assert reply.done() and not run._question_replies
        assert request.may_have_written
        assert [frame.get("id") for frame in wire_frames(tmp_path) if frame.get("id") == 12] == [12]
        matching = [frame for frame in events if frame.get("request_id") == receipt["request_id"]]
        diagnostic = next(i for i, frame in enumerate(matching) if frame.get("code") == "native_response_failed")
        terminal_index = next(i for i, frame in enumerate(matching) if frame.get("terminal") and frame["type"] == "result")
        assert diagnostic < terminal_index
    assert run.retirement_state == "proven"


@pytest.mark.parametrize("resolved", [True, False], ids=["resolved", "unanswered"])
async def test_retirement_accounts_for_replies_still_waiting_to_write(native_runtime, tmp_path, monkeypatch, resolved):
    import server.harness.run as run_module

    manager, _, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    monkeypatch.setattr(run_module, "_REPLY_GRACE", 0.1)
    monkeypatch.setattr(run_module, "_INTERRUPT_GRACE", 0.1)
    approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}
    frames = [approval]
    if resolved:
        frames.append({"method": "serverRequest/resolved", "params": {"threadId": "child", "requestId": 12}})
    frames.append(terminal())

    async with run._write_lock:
        inject(tmp_path, {"__raw_stdout": "\n".join(map(json.dumps, frames))})
        await until(lambda: run._retirement_started.is_set())
        reply, = run._question_replies
        request = run._native_requests[12]
        await wait_dispatch_idle(manager, session.id)

    assert reply.done() and not run._question_replies
    assert not request.may_have_written and not any(frame.get("id") == 12 for frame in wire_frames(tmp_path))
    failures = [event for event in events if event.get("request_id") == receipt["request_id"]
                and event.get("code") == "native_response_failed"]
    assert len(failures) == (0 if resolved else 1)
    assert run.retirement_state == "proven"


@pytest.mark.parametrize("loss", ["eof", "deadline"])
async def test_accepted_retirement_reply_reports_lost_write_scope_before_retirement_joins(
    native_runtime, tmp_path, monkeypatch, loss,
):
    manager, _, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    resume = asyncio.Event()
    stop_process = run._stop_process

    async def delayed_stop():
        await resume.wait()
        await stop_process()

    monkeypatch.setattr(run, "_stop_process", delayed_stop)
    approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}
    try:
        async with run._write_lock:
            inject(tmp_path, {"__raw_stdout": "\n".join(map(json.dumps, [terminal(), approval]))})
            await until(lambda: run._retirement_started.is_set() and 12 in run._native_requests)
            reply, = run._question_replies
            request = run._native_requests[12]
            assert run._retirement_control_open()
            if loss == "eof":
                # Advance the original reader to EOF while the writer is queued.
                run._process.stdout.feed_eof()
                await until(lambda: run.connection is None)
            else:
                run._retirement_control_until = asyncio.get_running_loop().time()
        # Ensure the writer returns and its callback removes it before joining.
        await asyncio.wait_for(reply, 1)
        await until(lambda: not run._question_replies)
    finally:
        resume.set()
    await wait_dispatch_idle(manager, session.id)
    assert not request.may_have_written and not any(frame.get("id") == 12 for frame in wire_frames(tmp_path))
    matching = [frame for frame in events if frame.get("request_id") == receipt["request_id"]]
    endings = [frame.get("code") if frame["type"] == "recovery" else "result" for frame in matching
               if frame.get("code") == "native_response_failed" or frame["type"] == "result" and frame.get("terminal")]
    assert endings == ["native_response_failed", "result"]
    assert run.retirement_state == "proven"


@pytest.mark.parametrize(("boundary", "resolved"), [
    ("before_queue", False), ("before_dispatch", False), ("before_queue", True),
])
async def test_retirement_accounts_for_a_reply_when_the_deadline_expires_before_dispatch(
    native_runtime, tmp_path, monkeypatch, boundary, resolved,
):
    manager, database, session, *_ = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    queue, dispatch = run.queue_native_reply, run._control_reply
    attempts = []

    def expire():
        assert run._retirement_control_open()
        run._retirement_control_until = asyncio.get_running_loop().time()

    def enqueue(request, data, *, terminal):
        if resolved:
            run.resolve_native_request(request.connection, request.request_id, origin=request.origin)
        if boundary == "before_queue":
            expire()
        attempts.append(queue(request, data, terminal=terminal))
        attempts.append(queue(request, data, terminal=terminal))

    def dispatch_after_deadline(*args, **kwargs):
        if run._retirement_control_open():
            expire()
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(run, "queue_native_reply", enqueue)
    if boundary == "before_dispatch":
        monkeypatch.setattr(run, "_control_reply", dispatch_after_deadline)
    approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}
    inject(tmp_path, {"__raw_stdout": "\n".join(map(json.dumps, [terminal(), approval]))})
    await wait_dispatch_idle(manager, session.id)
    assert attempts == [False, False]
    assert not any(frame.get("id") == 12 for frame in wire_frames(tmp_path))
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.outcome.status == ("success" if resolved else "failed")
    issues = saved.outcome.recording_issues
    assert issues.get("native_response_failed", 0) == (0 if resolved else 1)
    assert issues.get("native_response_failed_not_written", 0) == (0 if resolved else 1)
    assert "native_response_failed_may_have_written" not in issues
    locations = [loc for loc in saved.outcome.recording_locations if loc["kind"] == "native_response_failed"]
    assert [loc["reply_may_have_written"] for loc in locations] == ([] if resolved else [False])
    assert run.retirement_state == "proven"


@pytest.mark.parametrize("approval_first", [True, False], ids=["approval-first", "approval-last"])
@pytest.mark.parametrize("ignored_method", ["question", "unknown"])
async def test_retiring_connection_keeps_an_unanswered_request_identity(
    native_runtime, tmp_path, approval_first, ignored_method,
):
    manager, database, session, *_ = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    identifier = "late-request"
    approval = {"id": identifier, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}
    ignored = question_request(identifier)
    if ignored_method == "unknown":
        ignored["method"] = "item/unknown/request"
    first, second = (approval, ignored) if approval_first else (ignored, approval)
    inject(tmp_path, {"__raw_stdout": "\n".join(map(json.dumps, [terminal(), first, second]))})
    await wait_dispatch_idle(manager, session.id)
    assert run.protocol_issues.get("fatal_protocol_error") == 1
    saved = await database.read_session_result(session.id, receipt["request_id"])
    assert saved.outcome.code == "protocol_failed"
    assert not manager.get_pending_questions(session.id)
    assert not any(row["type"] == "question_request" for row in await database.load_messages(session.id))
    assert [frame for frame in wire_frames(tmp_path) if frame.get("id") == identifier] == (
        [{"id": identifier, "result": {"permissions": {}, "scope": "turn"}}] if approval_first else [])


async def test_retiring_reader_accepts_another_approval_while_the_first_reply_drains(native_runtime, tmp_path, monkeypatch):
    manager, _, session, *_ = native_runtime
    await start_output(native_runtime)
    run = session._run.backend
    stdin = run._process.stdin
    draining, release = asyncio.Event(), asyncio.Event()
    drain = stdin.drain

    async def hold_drain():
        await drain()
        draining.set()
        await release.wait()

    monkeypatch.setattr(stdin, "drain", hold_drain)
    approval = {"id": 12, "method": "item/permissions/requestApproval", "params": {"threadId": "child"}}
    try:
        inject(tmp_path, {"__raw_stdout": "\n".join(map(json.dumps, [terminal(), approval]))})
        await asyncio.wait_for(draining.wait(), 2)
        inject(tmp_path, {**approval, "id": 13})
        await until(lambda: 13 in run._native_requests)
        assert not stdin.is_closing()
    finally:
        release.set()
    await wait_dispatch_idle(manager, session.id)
    assert [frame["id"] for frame in wire_frames(tmp_path) if frame.get("id") in {12, 13}] == [12, 13]
    assert run.retirement_state == "proven"


@pytest.mark.parametrize("child_terminal", ["unfinished", "causes_overflow", "after_overflow", "interrupted_before"])
async def test_output_overflow_retires_before_presentation_and_never_reports_success(native_runtime, tmp_path, monkeypatch, child_terminal):
    import server.harness.run as run_module
    from tests.native_app_server import child_end, child_start, item
    manager, database, session, mode, _, events = native_runtime
    mode[0] = "control_output"
    entered, release = asyncio.Event(), asyncio.Event()
    history_waiting, release_history = asyncio.Event(), asyncio.Event()
    reads = 0
    read_history = database.session_input_history
    monkeypatch.setattr(run_module, "_EVENT_BUFFER_COUNT", 4)

    async def hold_start_history(*args, **kwargs):
        nonlocal reads
        result = await read_history(*args, **kwargs)
        reads += 1
        if reads == 2:
            history_waiting.set()
            await release_history.wait()
        return result

    if child_terminal == "unfinished":
        monkeypatch.setattr(database, "session_input_history", hold_start_history)

    async def hold(event):
        if event.get("type") == "assistant_text":
            entered.set()
            await release.wait()

    manager.on_broadcast("overflow-presentation", hold)
    try:
        receipt = await submit_client_message(manager, session.id, "Output", [], "overflow", wiki_mode=None)
        await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
        run = session._run.backend
        inject(tmp_path, child_start())
        await until(lambda: any(card.native_thread_id == "child" for card in session._subagents.values()))
        if child_terminal == "interrupted_before":
            interrupted = child_end()
            interrupted["params"]["turn"]["status"] = "interrupted"
            inject(tmp_path, interrupted)
            await until(lambda: any(event.get("type") == "subagent" and event.get("status") == "interrupted"
                                    for event in events))
            anchor = next(row["seq"] for row in await database.load_messages(session.id) if row["type"] == "native_subagent")
            before = await database.read_native_details(session.id, session.user_id, anchor)
            assert before.child.stop_reason == "native_interrupted"
        inject(tmp_path, item("exact-native-thread", "turn-1", "large", "L" * (1024 * 1024 + 1)))
        await asyncio.wait_for(entered.wait(), 3)
        # Fill the Owner's original publication handoff before filling the
        # reader's one offered event and the four native queue slots.
        execution = manager._session_owners[id(session)].runtime.current
        if child_terminal == "unfinished":
            await asyncio.wait_for(history_waiting.wait(), 3)
            release_history.set()
            await until(lambda: execution.input_history is None and not execution.input_changed.is_set())
        inject(tmp_path, item("exact-native-thread", "turn-1", "item-0", "part-0"))
        async with asyncio.timeout(3):
            while not any(row["content"] == "part-0" for row in await database.load_messages(session.id)):
                await asyncio.sleep(.01)
        assert not any(event.get("content") == "part-0" for event in events)
        inject(tmp_path, item("exact-native-thread", "turn-1", "item-1", "part-1"))
        await until(lambda: execution.reader.ready and execution.reader.event.content == "part-1")
        inject(tmp_path, *[item("exact-native-thread", "turn-1", f"item-{index}", f"part-{index}") for index in range(2, 6)])
        await until(lambda: len(run._event_queue) == 4)
        assert run._stream_failure is None
        tail = [] if child_terminal == "causes_overflow" else [item("exact-native-thread", "turn-1", "item-6", "part-6")]
        if child_terminal in {"causes_overflow", "after_overflow"}:
            tail.append(child_end())
        root_status = "interrupted" if child_terminal == "interrupted_before" else "completed"
        inject(tmp_path, *tail, terminal(root_status))
        await until(lambda: run.retirement_state == "proven")
        assert run._stream_failure.error_code == "native_output_overflow"
        assert not any(event.get("terminal") for event in events)
    finally:
        release_history.set()
        release.set()
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "failed"
    assert result.outcome.native_status == root_status
    assert not any(result.outcome.recovery.values())
    rows = [row["content"] for row in await database.load_messages(session.id) if row["type"] == "text" and row["role"] == "assistant"]
    assert rows[1:] == [f"part-{index}" for index in range(len(rows) - 1)]
    cards = [row for row in await database.load_messages(session.id) if row["type"] == "native_subagent"]
    expected = "interrupted" if child_terminal in {"unfinished", "interrupted_before"} else "completed"
    assert cards[-1]["tool_input"]["status"] == expected
    assert next(iter(session._subagents.values())).status == expected
    assert [event for event in events if event.get("type") == "subagent"][-1]["status"] == expected
    if child_terminal == "interrupted_before":
        assert cards[-1]["tool_input"]["stop_reason"] == "native_interrupted"
        after = await database.read_native_details(session.id, session.user_id, anchor)
        assert after.anchor_seq == before.anchor_seq == anchor
        assert after.child.status_seq == cards[-1]["seq"] > before.child.status_seq
        assert after.child == before.child.model_copy(update={"status_seq": cards[-1]["seq"]})


async def test_reused_server_id_on_new_connection_cannot_reopen_old_product_question(native_runtime, tmp_path):
    manager, _, session, mode, _, _ = native_runtime
    mode[0] = "control_output"
    request = question_request("reused-server-request")
    request["params"]["questions"][0]["id"] = "choice"
    await submit_client_message(manager, session.id, "First", [], "first", wiki_mode=None)
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    inject(tmp_path, request)
    await until(lambda: manager.get_pending_questions(session.id))
    old = manager.get_pending_questions(session.id)[0]
    await manager.interrupt(session.id)
    await wait_dispatch_idle(manager, session.id)
    (tmp_path / "native-injections.jsonl").unlink()
    await submit_client_message(manager, session.id, "Second", [], "second", wiki_mode=None)
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    request["params"]["turnId"] = session._run.backend.active_turn.turn_id
    inject(tmp_path, request)
    await until(lambda: manager.get_pending_questions(session.id))
    current = manager.get_pending_questions(session.id)[0]
    assert current.question_id != old.question_id
    assert current.native_ref.server_request_id == old.native_ref.server_request_id
    assert current.native_ref.connection_generation != old.native_ref.connection_generation
    assert not await manager.answer_question(session.id, old.question_id, [{"text": "late"}])
    assert await manager.answer_question(session.id, current.question_id, [{"text": "current"}])
    await until(lambda: any("result" in frame and "method" not in frame for frame in wire_frames(tmp_path)))
    answers = [frame["result"] for frame in wire_frames(tmp_path) if "result" in frame and "method" not in frame]
    assert answers == [{"answers": {"choice": {"answers": ["current"]}}}]


async def test_resolved_before_start_ack_is_never_reopened(native_runtime):
    manager, database, session, mode, _, events = native_runtime
    mode[0] = "control_question_resolved_before_ack"
    await submit_client_message(manager, session.id, "Ask", [], "question", wiki_mode=None)
    await until(lambda: any(event["type"] == "question_closed" for event in events))
    assert not manager.get_pending_questions(session.id)
    request = next(event for event in events if event["type"] == "question_request")
    assert not await manager.answer_question(session.id, request["question_id"], [{"text": "late"}])
    rows = await database.load_messages(session.id)
    assert [row["type"] for row in rows].count("question_closed") == 1


async def test_retired_attempt_records_every_accepted_question_prefix(native_runtime, tmp_path, monkeypatch):
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "control_output"
    entered, release = asyncio.Event(), asyncio.Event()
    append = database.append_message

    async def hold_request(*args, **kwargs):
        if kwargs.get("type") == "question_request" and not entered.is_set():
            entered.set()
            await release.wait()
        return await append(*args, **kwargs)

    monkeypatch.setattr(database, "append_message", hold_request)
    try:
        await submit_client_message(manager, session.id, "Ask", [], "question", wiki_mode=None)
        await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
        run = session._run.backend
        inject(tmp_path, *[question_request(index) for index in range(8)])
        await asyncio.wait_for(entered.wait(), 3)
        await until(lambda: len(run._question_events) == 7)
        inject(tmp_path, terminal())
        await until(lambda: run.retirement_state == "proven")
    finally:
        release.set()
    await wait_dispatch_idle(manager, session.id)
    rows = await database.load_messages(session.id)
    assert [row["type"] for row in rows].count("question_request") == 8
    assert [row["type"] for row in rows].count("question_closed") == 8
    assert not run.has_question_events


async def test_retained_question_budget_cannot_be_bypassed_by_draining_inbox(native_runtime, tmp_path, monkeypatch):
    from server.sessions import owner_questions
    manager, _, session, mode, _, _ = native_runtime
    mode[0] = "control_output"
    monkeypatch.setattr(owner_questions, "_MAX_NATIVE_QUESTIONS", 2)
    await submit_client_message(manager, session.id, "Ask", [], "question", wiki_mode=None)
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    run = session._run.backend
    for identifier in range(2):
        inject(tmp_path, question_request(identifier))
        await until(lambda identifier=identifier: len(manager.get_pending_questions(session.id)) == identifier + 1)
        assert not run.has_question_events
    inject(tmp_path, question_request(2))
    await until(lambda: run.retirement_state == "proven")
    assert run._stream_failure.error_code == "native_question_overflow"
    await wait_dispatch_idle(manager, session.id)


@pytest.mark.parametrize("ending", ["terminal", "bad_frame", "eof"])
async def test_rejected_input_commit_owns_writer_during_original_retirement(native_runtime, tmp_path, monkeypatch, ending):
    from server.harness.driver import SteerNotAccepted
    from server.sessions.client_submissions import submission_status
    from tests.native_app_server import active_root, wait_until
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "steer_reject"
    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 30)
    await active_root(native_runtime, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    record = database.record_native_input

    async def hold_rejection(session_id, request_id, evidence, **kwargs):
        if evidence.kind == "steer" and evidence.state == "rejected":
            entered.set()
            await release.wait()
        await record(session_id, request_id, evidence, **kwargs)

    monkeypatch.setattr(database, "record_native_input", hold_rejection)
    try:
        await submit_client_message(manager, session.id, "Refused", [], "refused", wiki_mode=None)
        await asyncio.wait_for(entered.wait(), 3)
        run = session._run.backend
        owner = manager._session_owners[id(session)]
        writer = owner.runtime.steer.write
        if ending == "eof":
            run.close_stdin()
        else:
            inject(tmp_path, terminal("completed" if ending == "terminal" else "invalid-status"))
        await until(lambda: run._retirement_started.is_set())
        if ending == "terminal":
            assert run.native_end_reason == "parent_done"
            assert run._stream_failure is None
        elif ending == "bad_frame":
            assert run.protocol_issues["fatal_protocol_error"] == 1
        assert not writer.done()
    finally:
        release.set()
    with pytest.raises(SteerNotAccepted) as error:
        await asyncio.wait_for(asyncio.shield(writer), 3)
    assert error.value.submitted

    async def proved_rejection():
        saved = await submission_status(manager, session.id, "refused")
        return any(evidence["state"] == "rejected" for evidence in saved["execution"]["native_inputs"])

    await wait_until(proved_rejection)


@pytest.mark.parametrize(("mode_name", "proof"), [
    ("steer_wait", "accepted"), ("steer_reject", "rejected"), ("steer_lost", "unknown"),
])
async def test_steer_drain_disconnect_respects_only_matching_proof(native_runtime, tmp_path, monkeypatch, mode_name, proof):
    from server.harness.driver import SteerNotAccepted
    from tests.native_app_server import active_root

    manager, database, session, mode, _, _ = native_runtime
    mode[0] = mode_name
    await active_root(native_runtime, tmp_path)
    run = session._run.backend
    stdin = run._process.stdin
    drain, record = stdin.drain, database.record_native_input
    matched, release, disconnected = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_matched(session_id, request_id, evidence, **kwargs):
        if evidence.kind == "steer" and evidence.state in {"accepted", "rejected"}:
            matched.set()
            await release.wait()
        await record(session_id, request_id, evidence, **kwargs)

    async def drain_after_disconnect():
        await stdin.wait_closed()
        try:
            await drain()
        except ConnectionError:
            disconnected.set()
            raise

    monkeypatch.setattr(database, "record_native_input", hold_matched)
    monkeypatch.setattr(stdin, "drain", drain_after_disconnect)
    try:
        receipt = await submit_client_message(manager, session.id, "Follow up", [], "follow", wiki_mode=None)
        await until(lambda: (tmp_path / "native-steers.jsonl").exists())
        writer = manager._session_owners[id(session)].runtime.steer.write
        if proof != "unknown":
            await asyncio.wait_for(matched.wait(), 3)
        run.close_stdin()
        await asyncio.wait_for(disconnected.wait(), 3)
        if proof != "unknown":
            assert not writer.done()
    finally:
        release.set()
    if proof == "accepted":
        dispatch = await asyncio.wait_for(asyncio.shield(writer), 3)
        assert dispatch.state == "accepted" and dispatch.input_id == receipt["request_id"]
    else:
        with pytest.raises(SteerNotAccepted if proof == "rejected" else ConnectionError) as error:
            await asyncio.wait_for(asyncio.shield(writer), 3)
        if proof == "rejected":
            assert error.value.submitted
    assert len((tmp_path / "native-steers.jsonl").read_text().splitlines()) == 1


async def test_correlated_stop_seals_native_answer_while_answer_storage_waits(native_runtime, tmp_path, monkeypatch):
    from server.sessions.commands import process_command
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "control_question"
    await submit_client_message(manager, session.id, "Ask", [], "question", wiki_mode=None)
    await until(lambda: manager.get_pending_questions(session.id))
    question = manager.get_pending_questions(session.id)[0]
    run = session._run.backend
    entered, release = asyncio.Event(), asyncio.Event()
    append = database.append_message

    async def hold_answer(*args, **kwargs):
        if kwargs.get("type") == "question_answer":
            entered.set()
            await release.wait()
        return await append(*args, **kwargs)

    monkeypatch.setattr(database, "append_message", hold_answer)
    answer = asyncio.create_task(manager.answer_question(session.id, question.question_id, [{"text": "before Stop"}]))
    stop = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        stop = asyncio.create_task(process_command(manager, {"type": "interrupt", "session_id": session.id,
            "client_command_id": "stop-original", "request_id": question.request_id, "attempt_id": question.attempt_id,
            "generation": manager.dispatch_snapshot(session.id)["generation"]}, session.user_id))
        await until(lambda: run._retirement_started.is_set())
        assert not run.question_open(question.native_ref)
        assert not release.is_set()
    finally:
        release.set()
        await answer
        if stop is not None:
            assert (await stop)["accepted"]
    await wait_dispatch_idle(manager, session.id)
    assert not [frame for frame in wire_frames(tmp_path) if "result" in frame and "method" not in frame]


async def test_start_rejection_after_stop_selection_only_refines_original_facts(native_runtime, tmp_path, monkeypatch):
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "stop_late_rejected"
    await submit_client_message(manager, session.id, "Original", [], "stop", wiki_mode=None)
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    owner = manager._session_owners[id(session)]
    execution = owner.runtime.current
    entered, release = asyncio.Event(), asyncio.Event()
    reader_release = asyncio.Event()
    record = database.record_terminal
    finish = execution.attempt.backend._driver.finish_observations

    async def hold_reader_finish():
        await finish()
        # Keep the original finite reader alive after the real proof commits.
        # No fabricated RPC or retirement fact is introduced by this barrier.
        await reader_release.wait()

    monkeypatch.setattr(execution.attempt.backend._driver, "finish_observations", hold_reader_finish)

    async def hold_stop_commit(**kwargs):
        if kwargs["content"]["status"] == "interrupted":
            entered.set()
            await release.wait()
        return await record(**kwargs)

    monkeypatch.setattr(database, "record_terminal", hold_stop_commit)
    stop = asyncio.create_task(manager.interrupt(session.id))
    try:
        await stop
        await until(lambda: execution.operation.done())
        assert execution.interrupted and execution.settlement.outcome.status == "interrupted"
        assert not entered.is_set()
        # A public owner command must remain available while the original
        # reader is finishing. Ordinary failure cleanup would cancel it here.
        assert not await manager.close_pending_question(session.id, "not-a-question")
        reader_release.set()
        await asyncio.wait_for(entered.wait(), 3)
        release.set()
    finally:
        release.set()
        reader_release.set()
        await stop
    await until(lambda: owner.failed or manager.dispatch_snapshot(session.id)["active_request_id"] is None)
    assert not owner.failed
    saved = await database.get_client_submission(session.id, "stop")
    assert saved["native_inputs"][0]["state"] == "rejected"
    assert saved["terminal"]["status"] == "interrupted"


async def test_conflicting_stop_cannot_retire_host_while_original_answer_owns_command_id(native_runtime, tmp_path, monkeypatch):
    from server.sessions.commands import process_command
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "control_question"
    await submit_client_message(manager, session.id, "Ask", [], "question", wiki_mode=None)
    await until(lambda: manager.get_pending_questions(session.id))
    question = manager.get_pending_questions(session.id)[0]
    run = session._run.backend
    entered, release = asyncio.Event(), asyncio.Event()
    append = database.append_message

    async def hold_answer(*args, **kwargs):
        if kwargs.get("type") == "question_answer":
            entered.set()
            await release.wait()
        return await append(*args, **kwargs)

    monkeypatch.setattr(database, "append_message", hold_answer)
    identity = {"session_id": session.id, "client_command_id": "same-command",
                "request_id": question.request_id, "attempt_id": question.attempt_id}
    answer = asyncio.create_task(process_command(manager, {**identity, "type": "answer_question",
        "question_id": question.question_id, "answers": [{"text": "original"}]}, session.user_id))
    stop = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        stop = asyncio.create_task(process_command(manager, {**identity, "type": "interrupt",
            "generation": manager.dispatch_snapshot(session.id)["generation"]}, session.user_id))
        owner = manager._session_owners[id(session)]
        await until(lambda: len(owner._controls) > 0)
        assert not run._retirement_started.is_set(), "A conflicting command must have no resource effect"
    finally:
        release.set()
        assert (await answer)["accepted"]
        if stop is not None:
            assert (await stop)["code"] == "command_conflict"
    await until(lambda: any(frame.get("result", {}).get("answers") for frame in wire_frames(tmp_path)))


async def test_mcp_owner_question_also_closes_at_native_terminal_behind_presentation(native_runtime, tmp_path):
    from tests.native_app_server import item
    manager, _, session, mode, _, _ = native_runtime
    mode[0] = "control_output"
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(event):
        if event.get("type") == "assistant_text":
            entered.set()
            await release.wait()

    manager.on_broadcast("mcp-question-terminal", hold)
    try:
        await submit_client_message(manager, session.id, "Ask", [], "mcp-question", wiki_mode=None)
        await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
        run = session._run.backend
        question = await manager.create_pending_question(session.id, [{"question": "MCP question"}],
            attempt_id=session._run.question_attempt_id)
        inject(tmp_path, item("exact-native-thread", "turn-1", "large", "x" * (1024 * 1024 + 1)))
        await asyncio.wait_for(entered.wait(), 3)
        inject(tmp_path, terminal())
        await until(lambda: run._retirement_started.is_set())
        assert not manager.has_pending_question(session.id, question)
        assert not await manager.answer_question(session.id, question, [{"text": "late"}])
    finally:
        release.set()


async def test_question_dispatch_delay_spends_the_original_reply_budget(native_runtime, tmp_path, monkeypatch):
    manager, _, session, *_ = native_runtime
    await start_output(native_runtime)
    inject(tmp_path, question_request("scheduled"))
    await until(lambda: manager.get_pending_questions(session.id))
    question, = manager.get_pending_questions(session.id)
    run = session._run.backend
    loop = asyncio.get_running_loop()
    clock = loop.time
    with monkeypatch.context() as patch:
        run.reply_question(question.native_ref, [{"text": "too late"}])
        # Simulate a stalled loop before the reply task can first execute.
        patch.setattr(loop, "time", lambda: clock() + .6)
        await asyncio.sleep(0)
    await until(lambda: not run._question_replies)
    assert run.protocol_issues.get("native_response_failed_not_written") == 1
    assert not any(row.get("id") == "scheduled" for row in wire_frames(tmp_path))


async def test_question_drain_timeout_closes_even_retirement_writes(native_runtime, tmp_path, monkeypatch):
    manager, _, session, *_ = native_runtime
    await start_output(native_runtime)
    inject(tmp_path, question_request("blocked-reply"))
    await until(lambda: manager.get_pending_questions(session.id))
    question, = manager.get_pending_questions(session.id)
    run = session._run.backend
    stdin = run._process.stdin
    monkeypatch.setattr(stdin, "drain", asyncio.Event().wait)
    run.reply_question(question.native_ref, [{"text": "human"}])
    await until(lambda: run.admission_closed_at is not None and stdin.is_closing())
    await wait_dispatch_idle(manager, session.id)
    wire = wire_frames(tmp_path)
    assert wire[-1].get("id") == "blocked-reply"
    assert sum(row.get("id") == "blocked-reply" for row in wire) == 1
