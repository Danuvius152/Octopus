"""Closing the database has to unwind what is still using it.

Both halves here were found the same way: an intermittently *hanging* test run —
not a failing one. A turn cancelled after its connection has gone runs its own
`finally`, which flushes and broadcasts, has nothing to await, and cannot be
cancelled out of the attempt; the event loop then stops making progress. What
you see is a suite that passes twice and stalls forever on the third run.
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

from server.database import Database
from server.delegations import DelegationManager
from server.harness import get_harness
from server.session_manager import SessionManager
from server.sessions.questions import QuestionClosedError
from tests.accounts import create_account
from tests.harness_profiles import process_profile
from tests.session_runtime import fail_destination_owner


@pytest.mark.asyncio
async def test_close_hooks_run_while_the_connection_still_answers():
    """A hook is for work that needs the database one last time."""
    db = Database(":memory:")
    await db.initialize()
    seen: list[int] = []

    async def hook() -> None:
        cursor = await db.conn.execute("SELECT COUNT(*) FROM sessions")
        seen.append((await cursor.fetchone())[0])

    db.add_close_hook(hook)
    await db.close()
    assert seen == [0], "the hook could not reach the database"


@pytest.mark.asyncio
async def test_close_hooks_unwind_in_reverse_and_refuse_unconfirmed_teardown():
    db = Database(":memory:")
    await db.initialize()
    order: list[str] = []

    async def first() -> None:
        order.append("first")

    failed = True

    async def boom() -> None:
        order.append("boom")
        if failed:
            raise RuntimeError("no")

    db.add_close_hook(first)
    db.add_close_hook(boom)
    with pytest.raises(RuntimeError, match="teardown"):
        await db.close()

    assert order == ["boom", "first"], order
    # Necessary producers still own the connection until their teardown is
    # confirmed; a retry may finish without abandoning them into a dead DB.
    await db._ensure_connected()
    failed = False
    await db.close()
    with pytest.raises(asyncio.CancelledError):
        await db._ensure_connected()


@pytest.mark.asyncio
async def test_a_closed_database_is_closed_before_its_connection_goes():
    """The flag order, which is the race on its own.

    `await conn.close()` yields. A task that reaches `_ensure_connected` in that
    window used to pass the check and submit work to a worker thread that was
    stopping — a future nothing would ever resolve.
    """
    db = Database(":memory:")
    await db.initialize()

    closed_during_hook: list[bool] = []

    async def hook() -> None:
        # Hooks run *before* the flag, so they can still use the connection.
        closed_during_hook.append(db._closed)

    db.add_close_hook(hook)
    await db.close()

    assert closed_during_hook == [False]
    assert db._closed is True
    with pytest.raises(asyncio.CancelledError):
        await db._ensure_connected()


@pytest.mark.asyncio
async def test_the_session_manager_drains_its_turns_when_the_db_closes(tmp_path, monkeypatch, short_process_shutdown):
    """The hook that matters: a turn in flight is stopped while it can still
    unwind, rather than cancelled into a connection that has gone."""
    db = Database(":memory:")
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    mgr = SessionManager()
    await mgr.initialize(db)

    agent = await db.get_system_agent()
    session = await mgr.create_session(agent["id"], "work", str(tmp_path), backend="codex")
    started = asyncio.Event()
    process_identity = tmp_path / "original-process"

    def argv(context):
        code = (
            "import json,os,time\nfrom pathlib import Path\n"
            f"Path({str(process_identity)!r}).write_text(str(os.getpid()))\n"
            "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'running'}}),flush=True)\n"
            "time.sleep(3600)\n"
        )
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    async def observe(event):
        if event.get("session_id") == session.id and event.get("type") == "assistant_text":
            started.set()

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, build_turn_argv=argv,
    ))
    mgr.on_broadcast("closing-original-process", observe)
    receipt = await mgr.start_message(session.id, "Keep running")
    await asyncio.wait_for(started.wait(), 5)
    pid = int(process_identity.read_text())
    await db.close()
    completion = await asyncio.wait_for(receipt.wait(), 2)
    assert completion.outcome.status == "interrupted"
    assert completion.recording_state == "committed"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_close_reports_session_and_delegation_timeouts_then_joins_original_notices(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "independent-notices.db"))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    delegations = DelegationManager()
    delegations.bind(manager, db)
    session = await manager.create_session((await db.get_system_agent())["id"])
    session_started, recording_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    delivered = []

    async def hold_session(event):
        if event.get("type") == "delivery_notice":
            session_started.set()
            await release.wait()
            delivered.append("session")

    async def hold_recording():
        recording_started.set()
        await release.wait()
        delivered.append("delegation")

    manager.on_broadcast("hold-close", hold_session)
    scope = delegations._publications.create_scope("independent-work")
    publishing = asyncio.create_task(delegations._publications.publish(scope, hold_recording))
    try:
        await asyncio.wait_for(recording_started.wait(), 2)
        scope.release()
        await publishing
        await manager.retain_result_notice(session.id, "original", "Session notice")
        await asyncio.wait_for(session_started.wait(), 2)
        owner = await fail_destination_owner(manager, session, monkeypatch)
        # Leave scheduling slack, but less than a second full wait for the
        # same stalled publisher in the following session hooks.
        with pytest.raises(RuntimeError, match="teardown remains unconfirmed") as blocked:
            await asyncio.wait_for(db.close(timeout=.4), .7)
        failures = blocked.value.__cause__
        assert isinstance(failures, ExceptionGroup)
        writer, recording = failures.exceptions
        assert isinstance(writer, TimeoutError) and session.id in str(writer)
        assert str(recording) == "Delegation commands remain unfinished"
        assert await db.get_session_binding(session.id) is not None
        assert not owner.cleanup.done() and delegations.drain_blockers() and not delivered
        release.set()
        await db.close()
        assert sorted(delivered) == ["delegation", "session"]
        assert db._closed and not delegations.drain_blockers()
    finally:
        release.set()
        await publishing
        await db.close()
        delegations.shutdown()


@pytest.mark.asyncio
async def test_shutdown_keeps_database_open_until_terminal_writer_finishes(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "shutdown.db"))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "Shutdown", str(tmp_path), backend="codex")
    starts = []

    def argv(context):
        starts.append(context.prompt)
        code = "import json\nprint(json.dumps({'type':'thread.started','thread_id':'test-thread'}),flush=True)\nprint(json.dumps({'type':'turn.completed','usage':{}}),flush=True)"
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(harness.profile, build_turn_argv=argv))
    entered, release = asyncio.Event(), asyncio.Event()
    record = db.record_terminal
    committed_requests = []

    async def blocked_record(**kwargs):
        entered.set()
        await release.wait()
        result = await record(**kwargs)
        committed_requests.append(kwargs["request_id"])
        return result

    monkeypatch.setattr(db, "record_terminal", blocked_record)
    receipt = await manager.start_message(session.id, "finish once")
    waiting = asyncio.create_task(receipt.wait())
    late = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        with pytest.raises(RuntimeError, match="teardown"):
            await db.close(timeout=.05)
        assert not db._closed
        await db._ensure_connected()
        assert not waiting.done()
        late = asyncio.create_task(manager.start_message(session.id, "late", source="bg"))
        release.set()
        completion = await asyncio.wait_for(waiting, 3)
        assert (await asyncio.wait_for(late, 3)).disposition == "closed"
        assert completion.outcome.status == "success"
        assert completion.recording_state == "committed"
        assert len(starts) == 1
        await db.close()
        assert db._closed and completion.recording_state == "committed"
        assert committed_requests == [receipt.request_id]
    finally:
        release.set()
        await asyncio.gather(waiting, *([late] if late is not None else []), return_exceptions=True)
        await manager.drain_turns()
        await db.close()


@pytest.mark.asyncio
async def test_failed_question_owner_closes_observers_before_database_retry(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "questions-shutdown.db"))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "Question shutdown", str(tmp_path))
    first = await manager.create_pending_question(session.id, [{"question": "first", "options": []}])
    second = await manager.create_pending_question(session.id, [{"question": "second", "options": []}])
    polls_started = [asyncio.Event(), asyncio.Event()]

    async def poll_original(question, started):
        started.set()
        return await manager.wait_for_question_answer(session.id, question, timeout=5)

    polls = [asyncio.create_task(poll_original(question, started))
             for question, started in zip((first, second), polls_started, strict=True)]
    await asyncio.gather(*(started.wait() for started in polls_started))
    append = db.append_message
    failures = []

    closure_error = OSError("first question closure could not be saved")

    async def fail_first_closure(*args, **kwargs):
        if kwargs.get("type") == "question_closed" and not failures:
            failures.append(kwargs.get("tool_use_id"))
            raise closure_error
        return await append(*args, **kwargs)

    monkeypatch.setattr(db, "append_message", fail_first_closure)
    try:
        with pytest.raises(RuntimeError, match="teardown") as blocked:
            await asyncio.wait_for(db.close(), 2)
        assert blocked.value.__cause__ is closure_error
        assert failures == [first]
        assert not manager.has_pending_question(session.id, first)
        assert not manager.has_pending_question(session.id, second)
        # The failed owner seals every original observer. Retaining a live
        # form would promise an answer path whose sole writer has ended.
        for poll in polls:
            with pytest.raises(QuestionClosedError):
                await asyncio.wait_for(poll, 1)
        # The failed shutdown write retains the connection and history.
        # Retry joins the original cleanup without resurrecting a writer.
        assert await db.count_messages(session.id) >= 2
        await asyncio.wait_for(db.close(), 2)
        assert not manager.has_pending_question(session.id, second)
    finally:
        monkeypatch.setattr(db, "append_message", append)
        await asyncio.gather(*polls, return_exceptions=True)
        await db.close()
