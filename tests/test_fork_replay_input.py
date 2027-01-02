"""Public first-turn dispatch consumes only proven resumable native input."""

import asyncio
import json
import re
import threading

import pytest

from server.config import settings
from server.db.base import DatabaseBusy
from server.harness import claude_code, codex_rpc
from server.harness import run as harness_run
from server.harness.claude_code import ClaudeDriver
from server.sessions.base import ForkError
from server.sessions.client_submissions import submit_client_message
from server.submission_models import CompactUnavailable
from server.workspace import paths_for
from tests.claude_runtime import SID, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.claude_runtime import inject as inject_claude
from tests.native_app_server import codex_catalog_peer as codex_catalog_peer
from tests.native_app_server import (
    fail_deep_history_decode,
    inject,
    item,
    terminal,
    until,
    wire_frames,
)
from tests.native_app_server import native_runtime as native_runtime
from tests.session_runtime import wait_dispatch_idle


async def branch(manager, parent):
    for seq, (role, text) in enumerate([("user", "Parent context"), ("assistant", "Parent answer"), ("user", "Edit me")]):
        await manager.db.append_message(session_id=parent.id, seq=seq, role=role, type="text", content=text)
    parent._message_count = 3
    return await manager.fork_session(parent.id, 2)


async def test_deadline_while_reading_fork_replay_records_before_read_returns(native_runtime, monkeypatch):
    manager, db, parent, _, starts, _ = native_runtime
    child = await branch(manager, parent)
    builds_before_request = len(starts)  # Fork capacity validation also renders argv.
    monkeypatch.setattr(settings, "turn_max_seconds", .5)
    entered, release = asyncio.Event(), asyncio.Event()
    load = db.load_messages

    async def hold_replay(session_id, *args, **kwargs):
        rows = await load(session_id, *args, **kwargs)
        if session_id == child.id and kwargs.get("max_seq") == child.fork_after_seq:
            entered.set()
            await release.wait()
        return rows

    monkeypatch.setattr(db, "load_messages", hold_replay)
    receipt = await manager.start_message(child.id, "Wait for copied history")
    assert receipt.execution is not None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        async with asyncio.timeout(2):
            while (saved := await db.get_committed_terminal(child.id, receipt.request_id)) is None:
                await asyncio.sleep(.01)
        assert saved["code"] == "turn_timeout" and len(starts) == builds_before_request
        assert saved["watchdog"] == {"reason": "overall", "limit_seconds": .5, "idle_policy_source": None,
                                     "cancel_requested": False, "native_cancel_observed": False, "retirement": None}
        assert receipt.execution.driver_state == "pending"
    finally:
        release.set()
    completion = await asyncio.wait_for(receipt.wait(), 3)
    assert completion.outcome.code == "turn_timeout" and len(starts) == builds_before_request
    assert not receipt.execution.attempts
    assert child.fork_needs_replay


async def test_ack_and_success_without_saved_replay_cannot_enable_replay_again(native_runtime, tmp_path):
    manager, db, parent, mode, _, _ = native_runtime
    child = await branch(manager, parent)
    mode[0] = "control_output"
    first = await submit_client_message(manager, child.id, "First input", [], "first", wiki_mode=None)
    await until(lambda: child._run.backend is not None and child._run.backend.active_turn is not None)
    inject(tmp_path, item("exact-native-thread", "turn-1", "answer", "Response without persistence"), terminal())
    await wait_dispatch_idle(manager, child.id)
    assert child.fork_needs_replay is True
    outcome = (await db.read_session_result(child.id, first["request_id"])).outcome
    assert outcome.status == "failed" and outcome.code == "replay_installation_unknown"
    assert not any(outcome.recovery.values())
    assert json.loads(child.fork_metadata)["prefilled_prompt"] == "Edit me"
    before = len([f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"])
    assert before == 1
    await submit_client_message(manager, child.id, "Next input", [], "next", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    assert len([f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]) == before
    stored = await db.get_client_submission(child.id, "next")
    assert "replay" in str(stored["terminal"]).lower()


async def test_fork_history_check_yields_to_admitted_deletion(native_runtime, monkeypatch):
    manager, db, parent, _, _, _ = native_runtime
    child = await branch(manager, parent)
    read = db.session_input_history
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_history(*args, **kwargs):
        result = await read(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(db, "session_input_history", hold_history)
    copying = asyncio.create_task(manager.duplicate_session(child.id))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        deleting = asyncio.create_task(manager.delete_session(child.id))
        await until(lambda: manager.session_deleting(child.id))
    finally:
        release.set()
    copied, deleted = await asyncio.gather(copying, deleting, return_exceptions=True)
    assert deleted is True and isinstance(copied, ForkError)
    assert manager.get_session(child.id) is None
    assert await db.get_session_binding(child.id) is None


@pytest.mark.parametrize("copy", [False, True])
async def test_stopped_replay_late_rejection_allows_new_opening(native_runtime, tmp_path, monkeypatch, copy):
    manager, db, parent, mode, _, _ = native_runtime
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    child = await branch(manager, parent)
    mode[0] = "stop_late_rejected"
    await submit_client_message(manager, child.id, "Refused opening", [], "first", wiki_mode=None)
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    await manager.interrupt(child.id)
    await wait_dispatch_idle(manager, child.id)
    saved = await db.get_client_submission(child.id, "first")
    assert saved["terminal"]["status"] == "interrupted"
    assert saved["native_inputs"][0]["state"] == "rejected" and saved["delivery_state"] == "none"
    mode[0] = "replay_installed"
    if copy:
        await manager.resume_dispatch(child.id)
        before = await db.load_sessions(include_archived=True)
        with monkeypatch.context() as patch:
            patch.setattr(codex_rpc, "FRAME_LIMIT_BYTES", 4096)
            with pytest.raises(ForkError, match="4096"):
                await manager.duplicate_session(child.id)
        assert await db.load_sessions(include_archived=True) == before
        child = await manager.duplicate_session(child.id)
        assert not any(f.get("method") == "thread/fork" for f in wire_frames(tmp_path))
        assert child.fork_needs_replay and child.claude_session_id is None
    follow = await manager.start_message(child.id, "New opening")
    assert (await asyncio.wait_for(follow.wait(), 4)).outcome.status == "success"
    first, second = [f["params"]["input"][0]["text"] for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]
    assert "Refused opening" in first
    assert "Parent context" in second and "<continue-from-here>\nNew opening\n</continue-from-here>" in second
    if not copy:
        assert "Refused opening" not in second


async def test_stopped_replay_unknown_after_unarchive(native_runtime, tmp_path, monkeypatch):
    manager, db, parent, mode, _, _ = native_runtime
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    child = await branch(manager, parent)
    mode[0] = "control_output"
    await submit_client_message(manager, child.id, "Unknown opening", [], "first", wiki_mode=None)
    await until(lambda: child._run.backend is not None and child._run.backend.active_turn is not None)
    await manager.interrupt(child.id)
    await wait_dispatch_idle(manager, child.id)
    assert await db.get_session_resume_id(child.id) == "exact-native-thread"
    await manager.archive_session(child.id, replace=False)
    restored = await manager.unarchive_session(child.id, child.user_id)
    await manager.resume_dispatch(restored.id)
    assert restored.fork_needs_replay
    with pytest.raises(ForkError, match="installation is unknown"):
        await manager.duplicate_session(restored.id)
    with pytest.raises(ForkError, match="installation is unknown"):
        await manager.fork_preview(restored.id, 0)
    with pytest.raises(ForkError, match="installation is unknown"):
        await manager.fork_session(restored.id, 0)
    assert not any(f.get("method") == "thread/fork" for f in wire_frames(tmp_path))


async def test_stopped_replay_keeps_applied_receipt(native_runtime, tmp_path, monkeypatch):
    manager, db, parent, mode, _, _ = native_runtime
    child = await branch(manager, parent)
    read = db.session_input_history
    projecting, release = asyncio.Event(), asyncio.Event()
    blocked_request = None

    async def unavailable(session_id, request_id, **kwargs):
        nonlocal blocked_request
        if not child.fork_needs_replay and not kwargs.get("check_replay", True):
            if blocked_request is None:
                blocked_request = request_id
                projecting.set()
        if blocked_request is not None and request_id == blocked_request:
            await release.wait()
            raise DatabaseBusy("projection unavailable")
        return await read(session_id, request_id, **kwargs)

    monkeypatch.setattr(db, "session_input_history", unavailable)
    mode[0] = "replay_installed"
    original = await manager.start_message(child.id, "Installed before Stop")
    try:
        await asyncio.wait_for(projecting.wait(), 4)
        assert blocked_request == original.request_id
        await manager.interrupt(child.id)
    finally:
        release.set()
    await wait_dispatch_idle(manager, child.id)
    mode[0] = "compact_ack_first"
    receipt = await manager.start_compact(child.id, client_request_id="after")
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert outcome.status == "success" and outcome.compact.effect == "applied"
    assert "exact-native-thread" in (tmp_path / "native-compacts.jsonl").read_text()


@pytest.mark.parametrize("operation", [None, "compact", "rewind", "fork", "message", "late_begin"])
async def test_stop_commits_installed_replay_without_a_native_result(native_runtime, tmp_path, monkeypatch, operation):
    manager, db, parent, mode, _, _ = native_runtime
    child = await branch(manager, parent)
    mode[0] = "replay_installed_hold"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    record = db.record_input_history
    read = db.session_input_history
    if operation:
        execute = db.conn.execute
        checking = False

        async def late_begin(sql, parameters=()):
            cursor = await execute(sql, parameters)
            if checking and sql == "BEGIN":
                await asyncio.sleep(.3)
            return cursor

        async def without_receipt(*args, **kwargs):
            await record(*args, **kwargs)

        async def busy_projection(*args, **kwargs):
            nonlocal checking
            if operation == "late_begin" and kwargs.get("stopped"):
                checking = True
                try:
                    return await read(*args, **kwargs)
                finally:
                    checking = False
            if not kwargs.get("check_replay", True):
                raise DatabaseBusy("history unavailable")
            return await read(*args, **kwargs)

        if operation == "late_begin":
            monkeypatch.setattr(db.conn, "execute", late_begin)
        monkeypatch.setattr(db, "record_input_history", without_receipt)
        monkeypatch.setattr(db, "session_input_history", busy_projection)
    await submit_client_message(manager, child.id, "Stopped after installation", [], "first", wiki_mode=None)
    await until(lambda: (tmp_path / "native-history.jsonl").exists()
                and "internal_chat_message_metadata_passthrough" in (tmp_path / "native-history.jsonl").read_text())
    await manager.interrupt(child.id)
    await wait_dispatch_idle(manager, child.id)
    await manager.await_session_execution(child.id, timeout=5)
    original = await db.get_client_submission(child.id, "first")
    assert original["terminal"]["status"] == "interrupted"
    saved = next(row for row in await db.load_sessions() if row["id"] == child.id)
    assert saved["fork_needs_replay"] == 0, original["native_inputs"]
    assert await db.get_session_resume_id(child.id) == "exact-native-thread"
    if operation in ("rewind", "fork"):
        await manager.resume_dispatch(child.id)

        async def create():
            if operation == "rewind":
                return await manager.fork_session(child.id, 0)
            return await manager.duplicate_session(child.id)

        with pytest.raises(ForkError, match="temporarily unavailable") as exc_info:
            await create()
        assert exc_info.value.reason == "storage_busy"
        assert exc_info.value.status_code == 503
        monkeypatch.setattr(db, "session_input_history", read)
        mode[0] = "normal"
        successor = await create()
        assert successor.fork_status == "ready"
        if operation == "fork":
            fork, = [f for f in wire_frames(tmp_path) if f.get("method") == "thread/fork"]
            assert fork["params"]["threadId"] == "exact-native-thread"
            assert successor.claude_session_id == "actual-native-fork"
        else:
            assert successor.fork_after_seq == -1
        assert len([f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]) == 1
        assert child.rewind_binding is None and not child.fork_needs_replay
    if operation == "message":
        blocked = await manager.start_message(child.id, "Do not send")
        outcome = (await asyncio.wait_for(blocked.wait(), 4)).outcome
        assert outcome.code == "storage_busy"
        assert "temporarily unavailable" in outcome.message
        blocked_row = await db.get_submission_for_request(child.id, blocked.request_id)
        assert blocked_row is not None
        assert [item["state"] for item in blocked_row["native_inputs"]] == ["not_sent"]
        assert blocked_row["native_inputs"][0]["input_id"] == blocked.request_id
        assert child._pending_input_history is not None
        monkeypatch.setattr(db, "session_input_history", read)
        mode[0] = "normal"
        follow = await manager.start_message(child.id, "Next input")
        assert (await asyncio.wait_for(follow.wait(), 4)).outcome.status == "success"
        frames = [f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]
        assert len(frames) == 2 and "Parent context" not in str(frames[-1])
        assert frames[-1]["params"]["threadId"] == "exact-native-thread"
    if operation in ("compact", "late_begin"):
        with pytest.raises(CompactUnavailable, match="temporarily unavailable"):
            await manager.start_compact(child.id, client_request_id="blocked")
        monkeypatch.setattr(db, "session_input_history", read)
        mode[0] = "compact_control"
        await manager.start_compact(child.id, client_request_id="after")
        await until(lambda: (tmp_path / "native-compacts.jsonl").exists())
        assert "exact-native-thread" in (tmp_path / "native-compacts.jsonl").read_text()
        await manager.interrupt(child.id)
        await wait_dispatch_idle(manager, child.id)
        assert len([f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]) == 1


@pytest.mark.parametrize("suffix", [
    r'{"type":"\u0063ompacted","payload":{"replacement_history":[]}}' + "\n",
    r'{"type":"\u0063ompacted","payload":{"replacement_history":[]}}' + "\n"
    + json.dumps({"type": "response_item", "payload": {"type": "noop"}}) + "\n",
    r'{"type":"event_msg","payload":{"type":"\u0074hread_rolled_back"}}' + "\n",
    r'{"type":"event_msg","payload":{"type":"\u0074hread_rolled_back"}}' + "\n"
    + json.dumps({"type": "response_item", "payload": {"type": "noop"}}) + "\n",
    "not-json-no-marker\n",
    "not-json-no-marker\n" + json.dumps({"type": "response_item", "payload": {"type": "noop"}}) + "\n",
    pytest.param('["deep-history"]\n', id="deep-history"),
])
async def test_stop_keeps_replay_when_escaped_reset_or_corrupt_line_follows(native_runtime, tmp_path, suffix, monkeypatch):
    fail_deep_history_decode(monkeypatch)
    manager, db, parent, mode, _, _ = native_runtime
    child = await branch(manager, parent)
    mode[0] = "replay_installed_hold"
    await submit_client_message(manager, child.id, "Stopped after reset or corruption", [], "first", wiki_mode=None)
    history_path = tmp_path / "native-history.jsonl"
    await until(lambda: history_path.exists()
                and "internal_chat_message_metadata_passthrough" in history_path.read_text())
    with history_path.open("a", encoding="utf-8") as handle:
        handle.write(suffix)
    run = child._run.backend
    await manager.interrupt(child.id)
    await wait_dispatch_idle(manager, child.id)
    await manager.await_session_execution(child.id, timeout=5)
    assert run.retirement_state == "proven"
    saved = next(row for row in await db.load_sessions() if row["id"] == child.id)
    assert saved["fork_needs_replay"] == 1
    assert child.fork_needs_replay is True
    follow = await manager.start_message(child.id, "Do not replay this history")
    assert (await asyncio.wait_for(follow.wait(), 4)).outcome.code == "replay_installation_unknown"
    assert len([f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]) == 1


@pytest.mark.parametrize("busy", [False, True])
async def test_claude_stop_commits_installed_opening_without_a_result(claude_runtime, tmp_path, monkeypatch, busy):
    manager, db, parent, _, _ = claude_runtime
    config = tmp_path / "claude-home"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    child = await branch(manager, parent)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True, "hold_after_history": True}))
    await submit_client_message(manager, child.id, "Stopped opening", [], "first", wiki_mode=None)
    await until(lambda: bool(list(config.glob("projects/*/exact-claude-session.jsonl"))))
    if busy:
        async def unavailable(*args, **kwargs):
            raise DatabaseBusy("Stop history projection")

        monkeypatch.setattr(db, "session_input_history", unavailable)
    await manager.interrupt(child.id)
    await wait_dispatch_idle(manager, child.id)
    await manager.await_session_execution(child.id, timeout=5)
    original = await db.get_client_submission(child.id, "first")
    assert original["terminal"]["status"] == "interrupted"
    saved = next(row for row in await db.load_sessions() if row["id"] == child.id)
    assert saved["fork_needs_replay"] == 0
    assert await db.get_session_resume_id(child.id) == "exact-claude-session"
    assert (child.claude_session_id, child.fork_needs_replay, child.rewind_binding) == (SID, False, None)
    assert len(await inputs(tmp_path, 1)) == 1


async def test_shutdown_does_not_reconcile_busy_replay(claude_runtime, tmp_path, monkeypatch):
    manager, db, parent, _, _ = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    child = await branch(manager, parent)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    receipt = await manager.start_message(child.id, "Opening during shutdown")
    await inputs(tmp_path, 1)

    async def unavailable(*args, **kwargs):
        assert not kwargs.get("stopped")
        raise DatabaseBusy("history unavailable at shutdown")

    monkeypatch.setattr(db, "session_input_history", unavailable)
    assert await manager.drain_turns() == 1
    assert (await receipt.wait()).outcome.code == "service_shutdown"
    assert (await db.get_committed_terminal(child.id, receipt.request_id))["code"] == "service_shutdown"
    assert len(await inputs(tmp_path, 1)) == 1


@pytest.mark.parametrize("persistent", [False, True])
async def test_stop_after_deadline_preserves_timeout_during_replay_read_contention(
    claude_runtime, tmp_path, monkeypatch, persistent,
):
    manager, db, parent, _, _ = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    child = await branch(manager, parent)
    monkeypatch.setattr(settings, "turn_max_seconds", 1)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True, "hold_after_history": True}))
    read, record = db.session_input_history, db.record_input_history
    retiring, release = asyncio.Event(), asyncio.Event()
    busy = False

    async def lose_receipt(*args, **kwargs):
        await record(*args, **kwargs)

    async def busy_after_retirement(*args, **kwargs):
        nonlocal busy
        if kwargs.get("stopped") and (persistent or not busy):
            busy = True
            raise DatabaseBusy("read after retirement")
        return await read(*args, **kwargs)

    monkeypatch.setattr(db, "record_input_history", lose_receipt)
    monkeypatch.setattr(db, "session_input_history", busy_after_retirement)
    receipt = await manager.start_message(child.id, "Opening exceeds deadline")
    await inputs(tmp_path, 1)
    run = child._run.backend
    stop = run._stop_process

    async def hold_retirement():
        retiring.set()
        await release.wait()
        await stop()

    monkeypatch.setattr(run, "_stop_process", hold_retirement)
    try:
        await asyncio.wait_for(retiring.wait(), 4)
        await manager.interrupt(child.id)
    finally:
        release.set()
    completion = await asyncio.wait_for(receipt.wait(), 5)
    assert completion.outcome.code == "turn_timeout"
    await wait_dispatch_idle(manager, child.id)
    if persistent:
        with pytest.raises(ForkError, match="temporarily unavailable"):
            await manager.fork_preview(child.id, 0)
        monkeypatch.setattr(db, "session_input_history", read)
        await manager.fork_preview(child.id, 0)
    assert busy and not child.fork_needs_replay and child.claude_session_id == SID
    assert await db.get_session_resume_id(child.id) == SID
    assert (await db.get_committed_terminal(child.id, receipt.request_id))["code"] == "turn_timeout"
    assert len(await inputs(tmp_path, 1)) == 1


@pytest.mark.parametrize("long_history", [False, True], ids=["new", "bounded-tail"])
async def test_claude_cold_tagged_init_binds_result_and_opening_history(claude_runtime, tmp_path, monkeypatch, long_history):
    manager, db, parent, _, _ = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    child = await branch(manager, parent)
    assert await db.get_session_resume_id(child.id) is None
    if long_history:
        monkeypatch.setattr(claude_code, "_INPUT_HISTORY_TAIL_BYTES", 4096)
        history = tmp_path / "claude-home" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", child.working_dir)
        history.mkdir(parents=True)
        (history / "exact-claude-session.jsonl").write_text("old-unreadable-record " + "x" * 8192 + "\n")
    (tmp_path / "claude-plan.json").write_text(json.dumps({"tag_init": True, "save_input_history": True}))
    accepted = await submit_client_message(manager, child.id, "Install this opening", [], "first", wiki_mode=None)
    sent, = await inputs(tmp_path, 1)
    assert "--resume" not in sent["argv"]
    assert "Install this opening" in sent["input"]["message"]["content"]
    async with asyncio.timeout(3):
        await wait_dispatch_idle(manager, child.id)
    submission = await db.get_client_submission(child.id, "first")
    assert submission["delivery_state"] == "confirmed" and not child.fork_needs_replay
    assert await db.get_session_resume_id(child.id) == "exact-claude-session"
    result = await db.read_session_result(child.id, accepted["request_id"])
    assert submission["terminal"]["status"] == "success" and result.reply_text() == "Native answer"


async def test_claude_history_recording_error_retires_the_original_root(claude_runtime, tmp_path, monkeypatch):
    manager, db, parent, _, _ = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
    child = await branch(manager, parent)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"tag_init": True, "save_input_history": True}))
    record = db.record_input_history
    failures = []

    async def fail_install(session_id, request_id, attempt_id, generation, backend, native_id, may_have_run):
        if session_id == child.id and native_id is not None:
            failures.append(native_id)
            raise OSError("The history receipt could not be saved")
        await record(session_id, request_id, attempt_id, generation, backend, native_id, may_have_run)

    monkeypatch.setattr(db, "record_input_history", fail_install)
    accepted = await submit_client_message(manager, child.id, "History recording fails", [], "record-failure", wiki_mode=None)
    async with asyncio.timeout(3):
        await wait_dispatch_idle(manager, child.id)
    submission = await db.get_client_submission(child.id, "record-failure")
    outcome = submission["terminal"]
    assert outcome["status"] == "failed" and outcome["code"] == "replay_installation_unknown"
    assert outcome["recording_issues"] == {"native_collection_incomplete": 1}
    assert failures == ["exact-claude-session"]
    assert outcome == await db.get_committed_terminal(child.id, accepted["request_id"])
    assert child.fork_needs_replay and child._run.backend is None


async def test_claude_retirement_joins_the_timed_out_history_reader(claude_runtime, tmp_path, monkeypatch):
    manager, _, parent, _, _ = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.setattr(harness_run, "_NATIVE_COLLECTION_GRACE", .5)
    child = await branch(manager, parent)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True, "hold_after_history": True}))
    loop = asyncio.get_running_loop()
    entered, leaving, process_retired = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = threading.Event()
    did_stop = []
    read = ClaudeDriver.installed_input_history
    stop_process = harness_run.HarnessRun._stop_process

    def pause_read(driver, *, should_stop=None):
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(4)
            did_stop.append(should_stop is not None and should_stop())
            return read(driver, should_stop=should_stop)
        finally:
            loop.call_soon_threadsafe(leaving.set)

    async def stopped_process(run):
        await stop_process(run)
        if run is original:
            process_retired.set()

    monkeypatch.setattr(ClaudeDriver, "installed_input_history", pause_read)
    monkeypatch.setattr(harness_run.HarnessRun, "_stop_process", stopped_process)
    receipt = await manager.start_message(child.id, "Wait for the original history reader")
    try:
        opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        original = child._run.backend
        assert original is not None
        inject_claude(tmp_path, {"type": "result", "subtype": "success", "session_id": "exact-claude-session",
                                 "user_message_uuid": opening})
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(process_retired.wait(), 3)
        assert original.retirement_state != "proven"
        assert not leaving.is_set()
    finally:
        release.set()
    await asyncio.wait_for(leaving.wait(), 2)
    await asyncio.wait_for(original.wait_retirement(), 3)
    assert original.retirement_state == "proven" and did_stop == [True]
    result = await asyncio.wait_for(receipt.wait(), 3)
    assert result.outcome.status == "failed" and child.fork_needs_replay


@pytest.mark.parametrize("ending", ["eof", "stop"])
async def test_claude_scan_timeout_without_root_result_allows_retirement(claude_runtime, tmp_path, monkeypatch, ending):
    manager, db, parent, _, _ = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.setattr(harness_run, "_NATIVE_COLLECTION_GRACE", .25)
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
    child = await branch(manager, parent)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True, "hold_after_history": True}))
    loop = asyncio.get_running_loop()
    budget_spent = asyncio.Event()
    release = threading.Event()
    workers = []

    def slow_read(driver, *, should_stop=None):
        exited = threading.Event()
        workers.append(exited)
        try:
            assert should_stop is not None
            while not should_stop():
                if release.wait(.005):
                    return None
            loop.call_soon_threadsafe(budget_spent.set)
            release.wait(.04)
            return None
        finally:
            exited.set()

    monkeypatch.setattr(ClaudeDriver, "installed_input_history", slow_read)
    receipt = await manager.start_message(child.id, "Finish without a native terminal")
    try:
        await inputs(tmp_path, 1)
        run = child._run.backend
        reader = run._stdout_task
        if ending == "stop":
            await manager.interrupt(child.id)
        else:
            inject_claude(tmp_path, {"__exit": True})
        await asyncio.wait_for(budget_spent.wait(), 2)
        result = await asyncio.wait_for(receipt.wait(), 3)
        await asyncio.wait_for(run.wait_retirement(), 3)
        assert result.outcome.status == ("interrupted" if ending == "stop" else "failed")
        assert (await db.get_committed_terminal(child.id, receipt.request_id))["status"] == result.outcome.status
        assert child.fork_needs_replay and run.retirement_state == "proven"
        assert reader.done() and (reader.cancelled() or reader.exception() is None)
        assert workers and all(exited.is_set() for exited in workers)
    finally:
        release.set()


def finish_claude_root_with_helper(tmp_path, opening, *, success=True):
    root = {"session_id": SID, "user_message_uuid": opening}
    inject_claude(tmp_path,
        {**root, "type": "assistant", "message": {"id": "helper-call", "content": [
            {"type": "tool_use", "name": "Agent", "id": "tool", "input": {}}]}},
        {**root, "type": "system", "subtype": "task_started", "task_id": "helper", "tool_use_id": "tool"},
        {**root, "type": "result", "subtype": "success" if success else "error_during_execution", "is_error": not success})


@pytest.mark.parametrize("retire", ["unknown", "stop", "archive"])
async def test_claude_replay_holds_active_children_only_after_installation(claude_runtime, tmp_path, monkeypatch, retire):
    manager, db, parent, _, events = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    child = await branch(manager, parent)
    installed = retire != "unknown"
    (tmp_path / "claude-plan.json").write_text(json.dumps(
        {"save_input_history": True, "hold_after_history": True} if installed else {"hold": True}))
    receipt = await manager.start_message(child.id, "Start a helper")
    opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    host = child._run.backend
    finish_claude_root_with_helper(tmp_path, opening)
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    await wait_dispatch_idle(manager, child.id)
    assert not any(outcome.recovery.values()) and child.fork_needs_replay is not installed
    assert any(event.get("task_id") == "helper" and event.get("status") == "running" for event in events)
    snapshot = manager.dispatch_snapshot(child.id)
    if installed:
        assert outcome.status == "success" and host.is_alive()
        assert snapshot["stop_target"]["kind"] == "claude_host"
        assert snapshot["stop_target"]["request_id"] == receipt.request_id
        if retire == "archive":
            await manager.archive_session(child.id, replace=False)
        else:
            await manager.interrupt(child.id)
        await asyncio.wait_for(host.wait_retirement(), 3)
        saved, = await db.load_sessions(session_id=child.id, include_archived=True)
        assert saved["fork_needs_replay"] == 0 and await db.get_session_resume_id(child.id) == SID
        return
    assert outcome.status == "failed" and outcome.code == "replay_installation_unknown"
    assert host.retirement_state == "proven" and not host.is_alive() and child._run.backend is None
    assert "stop_target" not in snapshot
    assert any(event.get("task_id") == "helper" and event.get("status") == "interrupted"
               and event.get("stop_reason") == "parent_error" for event in events)
    saved = await db.get_committed_terminal(child.id, receipt.request_id)
    assert saved["code"] == "replay_installation_unknown"
    blocked = await manager.start_message(child.id, "Do not repeat the opening")
    assert (await asyncio.wait_for(blocked.wait(), 4)).outcome.code == "replay_installation_unknown"
    assert len(await inputs(tmp_path, 1)) == 1


@pytest.mark.parametrize("busy", [False, True])
async def test_claude_replay_retirement_keeps_late_history_and_child_completion(claude_runtime, tmp_path, monkeypatch, busy):
    manager, db, parent, _, events = claude_runtime
    config = tmp_path / "claude-home"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    child = await branch(manager, parent)
    (tmp_path / "claude-plan.json").write_text('{"hold": true}')
    receipt = await manager.start_message(child.id, "Opening with late history")
    delivered = (await inputs(tmp_path, 1))[0]["input"]
    original = child._run.backend
    stop = original._stop_process
    retiring, release = asyncio.Event(), asyncio.Event()

    async def wait_for_tail():
        retiring.set()
        await release.wait()
        await stop()

    monkeypatch.setattr(original, "_stop_process", wait_for_tail)
    try:
        finish_claude_root_with_helper(tmp_path, delivered["uuid"])
        await asyncio.wait_for(retiring.wait(), 3)
        assert child.fork_needs_replay and original.is_alive()
        assert await db.get_committed_terminal(child.id, receipt.request_id) is None
        read = db.session_input_history
        confirmed_reads = 0

        async def read_after_install(*args, **kwargs):
            nonlocal confirmed_reads
            result = await read(*args, **kwargs)
            if result[0] == SID and not result[1]:
                confirmed_reads += 1
                if busy and confirmed_reads == 1:
                    raise DatabaseBusy("first projection after installation")
            return result

        monkeypatch.setattr(db, "session_input_history", read_after_install)
        # Installation during shutdown consumes the original replay without
        # changing the already selected outcome or resending its input.
        directory = config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", child.working_dir)
        directory.mkdir(parents=True)
        (directory / f"{SID}.jsonl").write_text(json.dumps({
            "type": "user", "uuid": delivered["uuid"], "sessionId": SID,
            "isSidechain": False, "message": delivered["message"],
        }) + "\n")
        inject_claude(tmp_path, {"session_id": SID, "user_message_uuid": delivered["uuid"],
                                 "type": "system", "subtype": "task_notification",
                                 "task_id": "helper", "status": "completed", "summary": "done"})
        await until(lambda: any(event.get("task_id") == "helper" and event.get("status") == "completed"
                                for event in events))
    finally:
        release.set()
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert outcome.status == "failed" and outcome.code == "replay_installation_unknown"
    assert not any(outcome.recovery.values()) and len(await inputs(tmp_path, 1)) == 1
    assert not any(event.get("task_id") == "helper" and event.get("status") == "interrupted" for event in events)
    assert not child.fork_needs_replay and await db.get_session_resume_id(child.id) == SID
    assert confirmed_reads >= (2 if busy else 1)
    saved, = await db.load_sessions(session_id=child.id)
    assert saved["fork_needs_replay"] == 0
    assert original.retirement_state == "proven"


@pytest.mark.parametrize("success", [True, False], ids=["selected-before-exit", "decided-after-exit"])
async def test_claude_replay_terminal_follows_admitted_retirement_output(claude_runtime, tmp_path, monkeypatch, success):
    manager, db, parent, _, events = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    child = await branch(manager, parent)
    (tmp_path / "claude-plan.json").write_text('{"hold": true}')
    receipt = await manager.start_message(child.id, "Collect the original helper's response")
    opening = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    host = child._run.backend
    owner = manager._session_owners[id(child)]
    retiring, release_host = asyncio.Event(), asyncio.Event()
    busy, release_owner = asyncio.Event(), asyncio.Event()
    stop, lookup = host._stop_process, db.has_delivery_notice

    async def hold_host():
        retiring.set()
        await release_host.wait()
        await stop()

    async def hold_owner(session_id, delivery_id):
        if delivery_id == "queue-tail":
            busy.set()
            await release_owner.wait()
        return await lookup(session_id, delivery_id)

    monkeypatch.setattr(host, "_stop_process", hold_host)
    monkeypatch.setattr(db, "has_delivery_notice", hold_owner)
    finish_claude_root_with_helper(tmp_path, opening, success=success)
    barrier = None
    try:
        await asyncio.wait_for(retiring.wait(), 3)
        barrier = asyncio.create_task(manager.retain_result_notice(child.id, "queue-tail", "Writer barrier"))
        await asyncio.wait_for(busy.wait(), 3)
        root = {"session_id": SID, "user_message_uuid": opening}
        inject_claude(tmp_path,
            {**root, "type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tool", "content": "Helper output"}]}},
            {**root, "type": "system", "subtype": "task_notification",
             "task_id": "helper", "status": "completed", "summary": "done"},
            {"__exit": True})
        await until(lambda: not host.is_alive())
        release_host.set()
        await asyncio.wait_for(asyncio.shield(owner.runtime.current.retirement), 3)
        assert host.retirement_state == "proven" and owner.has_queued_observations(host)
    finally:
        release_host.set()
        release_owner.set()
        if barrier is not None:
            await barrier
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert outcome.status == "failed" and outcome.code == "replay_installation_unknown"
    assert not any(outcome.recovery.values()) and len(await inputs(tmp_path, 1)) == 1
    await until(lambda: any(e.get("task_id") == "helper" and e.get("status") == "completed" for e in events))
    rows = await db.load_messages(child.id)
    tool, = [row for row in rows if row["type"] == "tool_result"]
    terminal, = [row for row in rows if row["type"] == "result"]
    assert tool["content"] == "Helper output" and tool["seq"] < terminal["seq"]
    assert tool["runtime_metadata"]["request_id"] == receipt.request_id
    tail = [e for e in events if e["type"] in {"tool_result", "result"}
            or e.get("task_id") == "helper" and e.get("status") != "running"]
    assert [event["type"] for event in tail] == ["tool_result", "subagent", "result"]
    assert all(event["request_id"] == receipt.request_id for event in tail)
    assert (tail[0]["seq"], tail[-1]["seq"]) == (tool["seq"], terminal["seq"])


async def test_unknown_installation_remains_blocked_after_restart(native_runtime, tmp_path):
    manager, db, parent, mode, _, _ = native_runtime
    child = await branch(manager, parent)
    mode[0] = "unknown_disconnect"
    await submit_client_message(manager, child.id, "Original input", [], "first", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    await manager.stop_all_held_processes()
    await manager.close_session_owners()
    await manager.initialize(db, previous_writers_retired=True)
    child = manager.get_session(child.id)
    assert child.fork_needs_replay is True
    before = len(wire_frames(tmp_path))
    await submit_client_message(manager, child.id, "Inspect continuation", [], "next", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    assert len(wire_frames(tmp_path)) == before
    first = await db.get_client_submission(child.id, "first")
    assert first["delivery_state"] == "unknown"
    assert first["native_inputs"][0]["state"] == "unknown"


@pytest.mark.parametrize("installed", [False, True])
async def test_transient_recovery_requires_saved_original_replay(native_runtime, tmp_path, monkeypatch, installed):
    manager, db, parent, mode, _, _ = native_runtime
    monkeypatch.setattr(manager, "_TRANSIENT_RETRY_BASE_DELAY", .001)
    child = await branch(manager, parent)
    mode[0] = "control_replay_installed" if installed else "control_output"
    await submit_client_message(manager, child.id, "Original replay", [], "first", wiki_mode=None)
    await until(lambda: child._run.backend is not None and child._run.backend.active_turn is not None)
    if installed:
        await until(lambda: "internal_chat_message_metadata_passthrough" in (tmp_path / "native-history.jsonl").read_text())
    mode[0] = "replay_installed"  # Only a generic retry would be saved.
    failure = terminal("failed")
    failure["params"]["turn"]["error"] = {"codexErrorInfo": "serverOverloaded", "message": "Provider at capacity"}
    inject(tmp_path, failure)
    await wait_dispatch_idle(manager, child.id)
    original = await db.get_client_submission(child.id, "first")
    assert original["terminal"]["status"] == ("success" if installed else "failed")
    assert child.fork_needs_replay is (not installed)
    assert len([frame for frame in wire_frames(tmp_path) if frame.get("method") == "turn/start"]) == (2 if installed else 1)
    assert original["terminal"]["recovery"]["transient"] == int(installed)


@pytest.mark.parametrize("installed", [False, True])
async def test_claude_transient_recovery_requires_saved_original_replay(claude_runtime, tmp_path, monkeypatch, installed):
    from tests.claude_runtime import inject as claude_inject

    manager, db, parent, _, _ = claude_runtime
    monkeypatch.setattr(manager, "_TRANSIENT_RETRY_BASE_DELAY", .001)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    child = await branch(manager, parent)
    plan = tmp_path / "claude-plan.json"
    plan.write_text(json.dumps({"hold_after_history": True, "save_input_history": installed}))
    await submit_client_message(manager, child.id, "Original replay", [], "first", wiki_mode=None)
    first = (await inputs(tmp_path, 1))[0]["input"]
    await until(lambda: child.claude_session_id == "exact-claude-session")
    plan.write_text(json.dumps({"save_input_history": True}))
    claude_inject(tmp_path, {"type": "result", "subtype": "error_during_execution", "is_error": True,
        "session_id": "exact-claude-session", "parent_tool_use_id": None,
        "user_message_uuid": first["uuid"], "user_message_uuids": [first["uuid"]],
        "errors": ["API Error: 503 Service unavailable"]})
    await wait_dispatch_idle(manager, child.id)
    original = await db.get_client_submission(child.id, "first")
    assert original["terminal"]["status"] == ("success" if installed else "failed")
    assert child.fork_needs_replay is (not installed)
    assert len(await inputs(tmp_path, 1)) == (2 if installed else 1)
    assert original["terminal"]["recovery"]["transient"] == int(installed)


async def test_final_frame_revalidates_native_configuration_and_preserves_unsent_replay(native_runtime, tmp_path, monkeypatch):
    manager, db, parent, _, _, _ = native_runtime
    from server.harness import codex_rpc
    monkeypatch.setattr(codex_rpc, "FRAME_LIMIT_BYTES", 45000)
    child = await branch(manager, parent)
    defaults = tmp_path / "native-defaults.json"
    defaults.write_text(json.dumps({"model": "model-" + "x" * 30000, "effort": "low"}))
    text = '中"\\\n' * 3000
    await submit_client_message(manager, child.id, text, [], "oversize", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    original = await db.get_client_submission(child.id, "oversize")
    assert original["terminal"]["status"] == "failed"
    assert "Shorten the new input" in str(original["terminal"])
    assert original["delivery_state"] == "none"
    assert original["native_inputs"][0]["state"] == "not_sent"
    assert child.fork_needs_replay is True
    assert not any(f.get("method") == "turn/start" for f in wire_frames(tmp_path))
    # Native defaults are resolved again for this new input, not inherited from
    # the rejected input's preparation or silently trimmed out of its frame.
    defaults.write_text(json.dumps({"model": "fixture", "effort": "low"}))
    await submit_client_message(manager, child.id, text, [], "fits", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    sent = [f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]
    assert len(sent) == 1
    assert text in sent[0]["params"]["input"][0]["text"]
    assert "Parent context" in sent[0]["params"]["input"][0]["text"]
    assert sent[0]["params"]["collaborationMode"]["settings"]["model"] == "fixture"


async def test_actual_utf8_frame_boundary_includes_enhancements_but_not_other_rpcs(native_runtime, codex_catalog_peer, tmp_path, monkeypatch):
    from server.attachments import save_upload
    from server.harness import codex_rpc

    manager, db, parent, mode, _, _ = native_runtime
    mode[0] = "replay_installed"
    # The peer's first native ID has no numeric suffix. Start it separately so
    # the measured branches use real, equally wide -2/-3/-4 native identities.
    warmup = await manager.create_session(parent.agent_id, "Warmup", str(tmp_path), backend="codex")
    await submit_client_message(manager, warmup.id, "Warmup", [], "warmup", wiki_mode=None)
    await wait_dispatch_idle(manager, warmup.id)
    first = await branch(manager, parent)
    text = '中"\\\n' * 5000

    async def send(child, client_id):
        await manager.update_session_configuration(child.id, {"expected_backend": child.backend, "expected_configuration_version": child.configuration_version, "model": "fixture", "reasoning_effort": "low"})
        mode[0] = "rejected"
        await submit_client_message(manager, child.id, "Refuse before acceptance", [], "unsent", wiki_mode=None)
        await wait_dispatch_idle(manager, child.id)
        refused = await db.get_client_submission(child.id, "unsent")
        assert refused["native_inputs"][0]["state"] == "rejected"
        assert child.claude_session_id  # The next preflight knows its real identity.
        mode[0] = "replay_installed"
        attachment = save_upload(child.id, "source.txt", b"Attachment content", user_id=child.user_id)
        await submit_client_message(manager, child.id, text, [attachment.id], client_id, wiki_mode="read")
        await wait_dispatch_idle(manager, child.id)
        return await db.get_client_submission(child.id, client_id), attachment

    original, attachment = await send(first, "measure")
    assert original["terminal"]["status"] == "success"
    frames = (tmp_path / "native-stdin.jsonl").read_bytes().splitlines(keepends=True)
    raw = next(line for line in frames if json.loads(line).get("method") == "turn/start"
               and json.loads(line)["params"]["clientUserMessageId"] == original["request_id"])
    delivered = json.loads(raw)["params"]["input"][0]["text"]
    assert text in delivered and "Parent context" in delivered and str(attachment.path) in delivered
    assert '中'.encode() in raw and b'\\\\' in raw and b'\\n' in raw and b'\\"' in raw
    assert max(len(line) for line in frames) == len(raw) < sum(map(len, frames))

    # Identity values differ, but their real encoded widths and the complete
    # copied history/augmentation/configuration are the same on each branch.
    monkeypatch.setattr(codex_rpc, "FRAME_LIMIT_BYTES", len(raw))
    exact_parent = await manager.create_session(parent.agent_id, parent.name, str(tmp_path), backend="codex")
    exact = await branch(manager, exact_parent)
    exact_result, _ = await send(exact, "exact")
    assert exact_result["terminal"]["status"] == "success"
    starts = [line for line in (tmp_path / "native-stdin.jsonl").read_bytes().splitlines(keepends=True)
              if json.loads(line).get("method") == "turn/start"
              and text in json.loads(line)["params"]["input"][0]["text"]]
    assert len(starts) == 2 and len(starts[-1]) == len(raw)

    monkeypatch.setattr(codex_rpc, "FRAME_LIMIT_BYTES", len(raw) - 1)
    oversized_parent = await manager.create_session(parent.agent_id, parent.name, str(tmp_path), backend="codex")
    oversized = await branch(manager, oversized_parent)
    rejected, _ = await send(oversized, "one-byte-over")
    assert rejected["terminal"]["status"] == "failed" and rejected["delivery_state"] == "none"
    assert rejected["native_inputs"][0]["state"] == "not_sent"
    assert oversized.fork_needs_replay is True
    assert len([line for line in (tmp_path / "native-stdin.jsonl").read_bytes().splitlines()
                if json.loads(line).get("method") == "turn/start"
                and text in json.loads(line)["params"]["input"][0]["text"]]) == 2


@pytest.mark.parametrize("full_copy", [False, True])
@pytest.mark.parametrize("failed", [False, True])
async def test_saved_replay_resumes_without_wrapping_again(native_runtime, tmp_path, full_copy, failed):
    manager, db, parent, mode, _, _ = native_runtime
    child = await branch(manager, parent)
    if full_copy:
        metadata = {**json.loads(child.fork_metadata), "full_copy": True, "duplicated_from": parent.id}
        child.fork_metadata = json.dumps(metadata)
        await db.update_session_field(child.id, fork_metadata=child.fork_metadata)
    else:
        child.fork_revert_record = '{"status":"completed"}'
        async with db.transaction() as tx:
            await tx.execute("UPDATE sessions SET fork_revert_record=? WHERE id=?", (child.fork_revert_record, child.id))
    mode[0] = "replay_installed_failure" if failed else "replay_installed"
    await submit_client_message(manager, child.id, "First input", [], "first", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    original = await db.get_client_submission(child.id, "first")
    assert original["terminal"]["status"] == ("failed" if failed else "success")
    assert child.fork_needs_replay is False
    saved = next(row for row in await db.load_sessions() if row["id"] == child.id)
    assert saved["fork_needs_replay"] == 0
    assert saved["claude_session_id"] == "exact-native-thread"
    assert (json.loads(saved["fork_metadata"]) if saved["fork_metadata"] else None) == (
        {"full_copy": True, "duplicated_from": parent.id} if full_copy else None)
    assert saved["fork_revert_record"] == (None if full_copy else '{"status":"completed"}')
    assert saved["rewind_binding"] is None and child.rewind_binding is None
    mode[0] = "normal"
    await submit_client_message(manager, child.id, "Next input", [], "next", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    frames = [f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]
    assert len(frames) == 2
    assert "Parent context" in frames[0]["params"]["input"][0]["text"]
    assert "<fork-history" not in frames[1]["params"]["input"][0]["text"]
    messages = await db.load_messages(child.id)
    assert next(m for m in messages if (m.get("tool_input") or {}).get("request_context", {}).get("request_id")
        == original["request_id"])["content"] == "First input"


@pytest.mark.parametrize("spill", [False, True])
@pytest.mark.parametrize("failed", [False, True])
async def test_claude_installed_input_retains_stream_json_and_spill(claude_runtime, tmp_path, monkeypatch, spill, failed):
    manager, db, parent, _, _ = claude_runtime
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    child = await branch(manager, parent)
    text = '中文"\\' * 30000 if spill else "First input"
    plan = tmp_path / "claude-plan.json"
    plan.write_text(json.dumps({"save_input_history": True, "failure": failed}))
    await submit_client_message(manager, child.id, text, [], "first", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    original = await db.get_client_submission(child.id, "first")
    assert original["terminal"]["status"] == ("failed" if failed else "success")
    assert child.fork_needs_replay is False
    assert child.claude_session_id == "exact-claude-session"
    assert original["native_inputs"] == []  # Claude keeps its own protocol contract.
    first = (await inputs(tmp_path, 1))[0]["input"]["message"]["content"]
    if spill:
        assert "[octopus-large-prompt]" in first
        files = list((paths_for(child.user_id).large_prompts / child.id).glob("*.txt"))
        assert len(files) == 1
        assert "Parent context" in files[0].read_text()
        assert text in files[0].read_text()
    else:
        assert "Parent context" in first
    plan.write_text(json.dumps({"save_input_history": True}))
    # A lost read-model notification must not make the next input replay history.
    child.fork_needs_replay = True
    child.fork_metadata = '{"prefilled_prompt":"stale hint"}'
    await submit_client_message(manager, child.id, "Next input", [], "next", wiki_mode=None)
    await wait_dispatch_idle(manager, child.id)
    second = (await inputs(tmp_path, 2))[1]["input"]["message"]["content"]
    assert "<fork-history" not in second
    assert "Next input" in second


@pytest.mark.parametrize("with_preview", [False, True])
@pytest.mark.parametrize("installed", [True, False])
async def test_preview_interleaving_preserves_installed_replay_and_blocks_missing_evidence(
    native_runtime, tmp_path, monkeypatch, with_preview, installed,
):
    manager, db, parent, mode, _, _ = native_runtime
    child = await branch(manager, parent)
    mode[0] = "replay_installed_hold" if installed else "control_output"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    record = db.record_input_history

    async def drop_receipt(*args, **kwargs):
        await record(*args, **kwargs)
        # Drop the returned receipt to simulate an install commit whose
        # in-memory projection update was lost before Stop/preview.
        return None

    if installed:
        monkeypatch.setattr(db, "record_input_history", drop_receipt)
    await submit_client_message(manager, child.id, "First input", [], "first", wiki_mode=None)
    await until(lambda: child._run.backend is not None and child._run.backend.active_turn is not None)
    if with_preview:
        with pytest.raises(ForkError) as exc_info:
            await manager.fork_preview(child.id, 0)
        assert exc_info.value.status_code == 409
        assert exc_info.value.reason == "fork_blocked_parent_turn_active"
    if not installed:
        inject(tmp_path, item("exact-native-thread", "turn-1", "answer", "Response without persistence"), terminal())
        await wait_dispatch_idle(manager, child.id)
        assert child.fork_needs_replay is True
        before = len([f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"])
        await submit_client_message(manager, child.id, "Next input", [], "next", wiki_mode=None)
        await wait_dispatch_idle(manager, child.id)
        assert len([f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]) == before
        return
    await until(lambda: (tmp_path / "native-history.jsonl").exists()
                and "internal_chat_message_metadata_passthrough" in (tmp_path / "native-history.jsonl").read_text())
    await manager.interrupt(child.id)
    await wait_dispatch_idle(manager, child.id)
    assert await db.get_session_resume_id(child.id) == "exact-native-thread"
    assert child.fork_needs_replay is False
    await manager.resume_dispatch(child.id)
    mode[0] = "normal"
    follow = await manager.start_message(child.id, "Next input")
    assert (await asyncio.wait_for(follow.wait(), 4)).outcome.status == "success"
    frames = [f for f in wire_frames(tmp_path) if f.get("method") == "turn/start"]
    assert len(frames) == 2 and "Parent context" not in str(frames[-1])
    assert frames[-1]["params"]["threadId"] == "exact-native-thread"
