"""Terminal recording is an acknowledged, idempotent storage boundary."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from server import deps
from server.database import Database
from server.db.base import DatabaseBusy
from server.harness import HarnessEvent, HarnessRun, get_harness
from server.sessions import SessionManager
from server.users import UserManager
from tests.accounts import create_account
from tests.harness_profiles import process_profile


@pytest.fixture
async def database(tmp_path):
    db = Database(str(tmp_path / "runtime.db"))
    await db.initialize()
    await db.save_session("s", "test", "/tmp", "2026-10-14")
    yield db
    await db.close()


def terminal(**changes):
    return {**dict(session_id="s", request_id="request", seq=0, role="system",
                   type="result", content={"status": "success"}, created_at="2026-10-14"),
            **changes}


@pytest.mark.asyncio
async def test_terminal_ack_is_visible_to_independent_reader_and_retry_is_identical(database):
    await database.record_terminal(**terminal())
    with sqlite3.connect(database._db_path) as reader:
        assert reader.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    await database.record_terminal(**terminal())
    assert await database.count_messages("s") == 1
    with pytest.raises(ValueError, match="conflict"):
        await database.record_terminal(**terminal(content={"status": "failed"}))


async def test_terminal_ack_also_confirms_the_recoverable_input(database):
    recovery = {"rejected_input": {"content": "Complete input", "attachment_ids": ["abcdef123456"]}}
    await database.record_terminal(**terminal(tool_input=recovery))
    await database.record_terminal(**terminal(tool_input=recovery))
    with pytest.raises(ValueError, match="conflict"):
        await database.record_terminal(**terminal(tool_input=None))
    assert (await database.load_messages("s"))[0]["tool_input"] == recovery


@pytest.mark.parametrize("broken_binding", [False, True])
async def test_conflict_validates_original_binding_independently_of_output_integrity(database, broken_binding):
    from server.db.sessions import TerminalConflict

    scope = {"request_id": "request", "attempt_id": "attempt"}
    source = {"kind": "claude", "session_id": "native", "message_id": "original"}
    context = {**scope, "attempt_id": "other"} if broken_binding else scope
    await database.record_terminal(**terminal(runtime_metadata={**scope, "record": {"version": 1, "source": source}},
        tool_input={"attempt_context": context},
        content={"kind": "outcome", "request_id": "request", "status": "success", "recording_integrity": "incomplete"}))
    with pytest.raises(TerminalConflict) as refused:
        await database.record_terminal(**terminal(content={"status": "failed"}))
    saved = refused.value.existing
    if broken_binding:
        assert saved is None
    else:
        assert saved is not None and saved.outcome["status"] == "success"
        assert saved.outcome == await database.get_committed_terminal("s", "request")


@pytest.mark.parametrize("conflict", [{"session_id": "other"}, {"message_id": "other"}], ids=["session", "message"])
async def test_retry_of_terminal_with_promoted_body_confirms_only_its_original_sources(database, conflict):
    scope = {"request_id": "request", "attempt_id": "attempt"}
    source = {"kind": "claude", "session_id": "native", "message_id": "original"}
    root = {**scope, "record": {"version": 1, "source": source}}
    body = {**root, "record": {**root["record"], "text_purpose": "progress"}}
    await database.append_message("s", 0, "assistant", "text", "Saved answer", runtime_metadata=body)
    proposal = terminal(seq=1, runtime_metadata=root, tool_input={"attempt_context": scope},
        content={"kind": "outcome", "request_id": "request", "status": "success", "final_answer": {
            "version": 1, "source": source, "attempt_id": "attempt", "message_seqs": [0],
        }})
    wrong_body = {**body, "record": {**body["record"], "source": {**source, **conflict}}}
    with pytest.raises(ValueError, match="conflict"):
        await database.record_terminal(**proposal, answer_promotions={0: wrong_body})
    assert await database.count_messages("s") == 1
    async with database.transaction() as tx:
        await tx.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='s' AND seq=0",
                         (json.dumps(wrong_body),))
    with pytest.raises(ValueError, match="conflict"):
        await database.record_terminal(**proposal, answer_promotions={0: wrong_body})
    stored, = await database.load_messages("s")
    assert stored["runtime_metadata"] == wrong_body
    async with database.transaction() as tx:
        await tx.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='s' AND seq=0", (json.dumps(body),))
    await database.record_terminal(**proposal, answer_promotions={0: body})
    # Observe after a lost receipt, then try to substitute or omit the source.
    receipt = await database.record_terminal(**proposal, answer_promotions={0: body})
    assert receipt.answer_promotions == (0,)
    for promotions in (None, {0: wrong_body}):
        with pytest.raises(ValueError, match="conflict"):
            await database.record_terminal(**proposal, answer_promotions=promotions)
    saved = await database.read_session_result("s", "request")
    assert saved.missing is None and saved.reply_text() == "Saved answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_uncertain_terminal_commit_exits_and_restart_keeps_one_outcome(tmp_path, committed):
    program = """
import asyncio
import sys
from pathlib import Path
from server import deps
from server.database import Database
from tests.accounts import create_account

async def main():
    database = Database(sys.argv[1])
    await database.initialize()
    owner, _ = await create_account(database)
    agent = await database.get_system_agent(owner["id"])
    await database.save_session("s", "test", "/tmp", "2026-10-14",
                                agent_id=agent["id"], user_id=owner["id"])
    commit = database.conn.commit
    async def uncertain():
        if sys.argv[2] == "True":
            await commit()
        raise OSError("ack lost")
    database.conn.commit = uncertain
    await database.record_terminal(session_id="s", request_id="request", seq=0,
        role="system", type="result", content={"status":"success"}, created_at="2026-10-14")
    Path(sys.argv[3]).touch()

asyncio.run(main())
"""
    path, success = tmp_path / "terminal.db", tmp_path / "success"
    result = subprocess.run(
        [sys.executable, "-c", program, str(path), str(committed), str(success)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
    assert not success.exists()
    database = Database(str(path))
    await database.initialize()
    try:
        owners = await database.list_users()
        assert len(owners) == 1
        assert await database.get_session_owner("s") == owners[0]["id"]
        assert await database.count_messages("s") == int(committed)
        await database.record_terminal(**terminal())
        await database.record_terminal(**terminal())
        assert await database.count_messages("s") == 1
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_committed_reader_cannot_create_missing_database(database, monkeypatch, tmp_path):
    await database.record_terminal(**terminal())
    missing = tmp_path / "missing verification.db"
    monkeypatch.setattr(database, "_db_path", str(missing))
    assert await database.get_committed_terminal("s", "request") == {"status": "success"}
    assert not missing.exists()


@pytest.mark.asyncio
async def test_append_during_commit_cannot_share_another_operations_acknowledgment(database, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    commit = database.conn.commit

    async def gated():
        await commit()
        entered.set()
        await release.wait()

    monkeypatch.setattr(database.conn, "commit", gated)
    first = asyncio.create_task(database.append_message("s", 0, "assistant", "text", "first"))
    await entered.wait()
    append = asyncio.create_task(database.append_message("s", 1, "assistant", "text", "second"))
    await asyncio.sleep(0)
    assert not first.done() and not append.done()
    release.set()
    await asyncio.gather(first, append)
    monkeypatch.setattr(database.conn, "commit", commit)
    with sqlite3.connect(database._db_path) as reader:
        assert reader.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def _crash_runtime_terminal(tmp_path, committed):
    """Lose the real terminal transaction acknowledgment of one public input."""
    program = r'''
import asyncio,json,sys
from dataclasses import replace
from pathlib import Path
from server.database import Database
from server.harness import get_harness
from server.sessions import SessionManager
from tests.accounts import create_account
from server.sessions.client_submissions import submit_client_message

async def main():
    artifacts = Path(sys.argv[1])
    database = Database(str(artifacts / "runtime.db"))
    await database.initialize()
    await create_account(database, extra_roots=[artifacts])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], "Original terminal", str(artifacts), backend="codex")
    def argv(context):
        with (artifacts / "starts.jsonl").open("a") as stream:
            stream.write(json.dumps({"prompt":context.prompt}) + "\n")
        code = "import json\nprint(json.dumps({'type':'thread.started','thread_id':'original-thread'}),flush=True)\nprint(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Original answer'}}),flush=True)\nprint(json.dumps({'type':'turn.completed','usage':{}}),flush=True)"
        return [sys.executable,"-u","-c",code], {"cwd":context.working_dir}
    harness = get_harness("codex")
    from tests.harness_profiles import process_profile
    harness.profile = process_profile(harness.profile,build_turn_argv=argv)
    receipts=[]
    start = manager.start_message
    async def capture(*args,**kwargs):
        receipt = await start(*args,**kwargs)
        receipts.append(receipt)
        return receipt
    manager.start_message = capture
    async def observe(event):
        if event.get("session_id") == session.id and event.get("type") == "result":
            (artifacts / "result-published").touch()
    manager.on_broadcast("terminal-fault-proof",observe)
    selected=None
    execute,commit=database.conn.execute,database.conn.commit
    async def observe_sql(sql,parameters=()):
        nonlocal selected
        cursor=await execute(sql,parameters)
        if sql.startswith("INSERT INTO messages ") and parameters[3] == "result":
            selected=json.loads(parameters[4])
        return cursor
    async def uncertain_commit():
        if selected is None:
            return await commit()
        applied=sys.argv[2] == "True"
        if applied:
            await commit()
        (artifacts / "proof.json").write_text(json.dumps({"database":str(artifacts / "runtime.db"),"session_id":session.id,"request_id":selected["request_id"],"selected":selected,"committed":applied}))
        raise OSError("actual terminal commit acknowledgment lost")
    database.conn.execute=observe_sql
    database.conn.commit=uncertain_commit
    reply=await submit_client_message(manager,session.id,"Original input 中文",[],"original",wiki_mode=None)
    assert reply["accepted"]
    await receipts[0].wait()
    (artifacts / "completion-returned").touch()
asyncio.run(main())
'''
    artifacts = tmp_path / "terminal-process"
    artifacts.mkdir()
    result = subprocess.run(
        [sys.executable, "-c", program, str(artifacts), str(committed)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 70, result.stdout + result.stderr
    proof = json.loads((artifacts / "proof.json").read_text())
    assert proof["committed"] is committed
    assert proof["selected"]["status"] == "success"
    assert not (artifacts / "result-published").exists()
    assert not (artifacts / "completion-returned").exists()
    assert len((artifacts / "starts.jsonl").read_text().splitlines()) == 1
    return proof, artifacts


@pytest.mark.parametrize("committed", [False, True])
async def test_recording_failure_preserves_choice_without_reexecution(tmp_path, committed):
    from server.sessions.client_submissions import (
        submission_status,
        submit_client_message,
    )

    proof, _ = _crash_runtime_terminal(tmp_path, committed)
    database = Database(proof["database"])
    await database.initialize()
    deps.set_user_manager(UserManager(database))
    manager = SessionManager()
    await manager.initialize(database)
    try:
        rows = await database.load_messages(proof["session_id"])
        assert [row["content"] for row in rows if row["role"] == "user"] == ["Original input 中文"]
        assert [row["content"] for row in rows if row["role"] == "assistant"] == ["Original answer"]
        results = [row["content"] for row in rows if row["type"] == "result"]
        assert results == ([proof["selected"]] if committed else [])
        status = await submission_status(manager, proof["session_id"], "original")
        assert status["accepted"] is True
        assert status["request_id"] == proof["request_id"]
        assert status["input"]["content"] == "Original input 中文"
        assert status["execution"]["state"] == ("done" if committed else "unknown")
        duplicate = await submit_client_message(manager, proof["session_id"], "Original input 中文", [], "original", wiki_mode=None)
        assert duplicate == status
        assert manager.dispatch_snapshot(proof["session_id"])["items"] == []
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_actual_dispatch_waits_for_storage_then_preserves_stop_pause(database, monkeypatch, tmp_path):
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], "dispatch storage", str(tmp_path), backend="codex")
    starts = []

    def argv(context):
        starts.append(context.prompt)
        code = "import json\nprint(json.dumps({'type':'thread.started','thread_id':'test-thread'}),flush=True)\nprint(json.dumps({'type':'turn.completed','usage':{}}),flush=True)"
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(harness.profile, build_turn_argv=argv))
    original = database.record_terminal

    entered, release = asyncio.Event(), asyncio.Event()

    async def confirming(**kwargs):
        entered.set()
        await release.wait()
        return await original(**kwargs)

    monkeypatch.setattr(database, "record_terminal", confirming)
    first = await manager.start_message(session.id, "first")
    await asyncio.wait_for(entered.wait(), 5)
    stop = asyncio.create_task(manager.interrupt(session.id))
    release.set()
    completion = await asyncio.wait_for(first.wait(), 5)
    await stop
    assert completion.recording_state == "committed" and completion.outcome.status == "success"
    second = await manager.start_message(session.id, "second", source="bg")
    await asyncio.sleep(.02)
    assert len(starts) == 1 and manager.dispatch_snapshot(session.id)["paused"]
    monkeypatch.setattr(database, "record_terminal", original)
    assert await manager.resume_dispatch(session.id, resume_queue=False)
    assert manager.dispatch_snapshot(session.id)["paused"] and len(starts) == 1
    assert await manager.resume_dispatch(session.id)
    assert (await asyncio.wait_for(second.wait(), 5)).state == "completed"
    assert len(starts) == 2
    rows = await database.load_messages(session.id)
    results = [row for row in rows if row["type"] == "result"]
    assert len(results) == 2 and results[0]["content"]["request_id"] == first.request_id


@pytest.mark.parametrize("failure", ["projection", "projection_and_confirmation", "publication"])
async def test_committed_outcome_survives_failure_and_duplicate_input_observation(tmp_path, monkeypatch, failure):
    from server.sessions.client_submissions import (
        submission_status,
        submit_client_message,
    )

    database = Database(str(tmp_path / "original-outcome.sqlite3"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], "Original outcome", str(tmp_path), backend="codex")
    starts = []

    def argv(context):
        starts.append(context.prompt)
        code = "print('{\"type\":\"turn.completed\",\"usage\":{}}',flush=True)"
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(harness.profile, build_turn_argv=argv))
    committed = asyncio.Event()
    record, projection, broadcast = database.record_terminal, database.message_sequence_state, manager._broadcast

    async def record_original(**kwargs):
        terminal = await record(**kwargs)
        committed.set()
        return terminal

    async def fail_projection(session_id):
        if committed.is_set():
            if failure == "projection_and_confirmation":
                raise DatabaseBusy("post-commit projection lock timed out")
            raise RuntimeError("post-commit projection failed")
        return await projection(session_id)

    async def fail_confirmation(*args, **kwargs):
        raise DatabaseBusy("terminal confirmation lock timed out")

    async def fail_publication(event, **kwargs):
        if event.get("type") == "result":
            raise RuntimeError("post-commit publication failed")
        return await broadcast(event, **kwargs)

    monkeypatch.setattr(database, "record_terminal", record_original)
    if failure != "publication":
        monkeypatch.setattr(database, "message_sequence_state", fail_projection)
    else:
        monkeypatch.setattr(manager, "_broadcast", fail_publication)
    if failure == "projection_and_confirmation":
        monkeypatch.setattr(database, "get_terminal_record", fail_confirmation)
    try:
        accepted = await submit_client_message(manager, session.id, "Execute once", [], "original", wiki_mode=None)
        # Observe the original receipt even if its Owner has failed after commit.
        row = await database.get_client_submission(session.id, "original")
        from server.sessions.submission import observed_input_receipt
        receipt = observed_input_receipt(row, session)
        completion = await asyncio.wait_for(receipt.wait(), 5)
        assert completion.outcome.status == "success" and completion.recording_state == "committed"
        assert completion.notification_state == ("failed" if failure == "publication" else "unavailable")
        original = await submission_status(manager, session.id, "original")
        assert original["execution"]["state"] == "done"
        duplicate = await submit_client_message(manager, session.id, "Execute once", [], "original", wiki_mode=None)
        assert duplicate == original
        rows = await database.load_messages(session.id)
        terminals = [row for row in rows if row["type"] == "result"]
        assert len(terminals) == 1 and terminals[0]["content"]["request_id"] == accepted["request_id"]
        assert terminals[0]["content"]["status"] == "success"
        assert starts == ["Execute once"]
    finally:
        monkeypatch.setattr(database, "message_sequence_state", projection)
        await manager.drain_turns()
        await manager.stop_all_held_processes()
        await database.close()


async def test_duplicate_late_terminal_uses_original_callback_without_settling_next_request(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "late-terminal.sqlite3"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], "Late terminal", str(tmp_path), backend="codex")
    release, started = tmp_path / "release", asyncio.Event()
    handlers, starts = [], []
    set_handler = HarnessRun.set_idle_handler

    def capture_handler(run, handler):
        handlers.append(handler)
        set_handler(run, handler)

    monkeypatch.setattr(HarnessRun, "set_idle_handler", capture_handler)

    def argv(context):
        starts.append(context.prompt)
        code = (
            "import time\nfrom pathlib import Path\n"
            "print('{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\",\"text\":\"second active\"}}',flush=True)\n"
            f"while not Path({str(release)!r}).exists(): time.sleep(.01)\n"
            if context.prompt == "second" else ""
        ) + "print('{\"type\":\"turn.completed\",\"usage\":{}}',flush=True)"
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    async def observe(event):
        if event.get("type") == "assistant_text" and event.get("content") == "second active":
            started.set()

    manager.on_broadcast("late-terminal", observe)
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(harness.profile, build_turn_argv=argv))
    try:
        first = await manager.start_message(session.id, "first")
        assert (await asyncio.wait_for(first.wait(), 5)).outcome.status == "success"
        original_handler = handlers[-1]
        second = await manager.start_message(session.id, "second")
        await asyncio.wait_for(started.wait(), 5)
        for _ in range(2):
            await original_handler(HarnessEvent(type="result", is_error=True, content="late original failure"))
        assert manager.dispatch_snapshot(session.id)["active_request_id"] == second.request_id
        assert await database.get_committed_terminal(session.id, second.request_id) is None
        release.touch()
        assert (await asyncio.wait_for(second.wait(), 5)).outcome.status == "success"
        terminals = [row for row in await database.load_messages(session.id) if row["type"] == "result"]
        assert [row["content"]["request_id"] for row in terminals] == [first.request_id, second.request_id]
        assert all(row["content"]["status"] == "success" for row in terminals)
        assert starts == ["first", "second"]
    finally:
        release.touch()
        await manager.drain_turns()
        await database.close()
