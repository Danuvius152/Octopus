"""Holes are legal; reused identities and ambiguous history are not."""

import asyncio
import json
import sqlite3
import sys
import time
from contextlib import closing

import pytest

from server import deps
from server.database import Database
from server.deps import get_session_manager
from server.harness import get_harness
from server.harness.claude_code import ClaudeDriver
from server.main import app
from server.models import MessageContent
from server.routers.sessions import get_session
from server.session_manager import ForkError, SessionManager
from server.users import UserManager
from tests.accounts import create_account
from tests.harness_profiles import process_profile


@pytest.fixture
async def history(tmp_path):
    db = Database(str(tmp_path / "messages.db"))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "history", str(tmp_path))
    app.dependency_overrides[get_session_manager] = lambda: manager
    try:
        yield db, manager, session
    finally:
        app.dependency_overrides.pop(get_session_manager, None)
        await manager.db.close()


async def restart(db, manager):
    path = db._db_path
    await db.close()
    reopened = Database(path)
    await reopened.initialize()
    deps.set_user_manager(UserManager(reopened))
    manager.sessions.clear()
    await manager.initialize(reopened)
    return reopened


async def test_append_failure_hole_survives_reload_and_unarchive(history, monkeypatch):
    db, manager, session = history
    append = db.append_message
    failed = False

    async def flaky(**fields):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("before insert")
        await append(**fields)

    monkeypatch.setattr(db, "append_message", flaky)
    with pytest.raises(OSError):
        await manager._persist_message(session, MessageContent(role="user", type="text", content="lost"))
    assert await manager._persist_message(session, MessageContent(role="user", type="text", content="kept")) == 1
    assert session._message_count == 1
    manager.sessions.clear()
    await manager.initialize(db)
    restored = manager.get_session(session.id)
    assert restored._message_count == 1 and restored._next_message_seq == 2
    await manager.archive_session(session.id, replace=False)
    restored = await manager.unarchive_session(session.id)
    assert await manager.retain_result_notice(restored.id, "after-restore", "after restore")
    assert (await db.load_messages(restored.id))[-1]["seq"] == 2
    detail = await get_session(manager, session.id, user_id=None)
    assert detail.message_count == 2
    assert detail.next_message_seq == 3
    assert detail.oldest_loaded_seq == 1 and detail.has_more_messages is False
    assert [message.seq for message in detail.messages] == [1, 2]


async def test_fork_floor_does_not_become_a_snapshot_watermark(history):
    db, manager, parent = history
    # A copied prefix may contain no surviving row near its replay cutoff.
    await db.create_fork_session(
        fork_id="copy", name="Copy", working_dir=parent.working_dir, created_at=parent.created_at,
        parent_id=parent.id, backend=parent.backend, user_id=parent.user_id, agent_id=parent.agent_id,
        credential_id=None, resume_id=None, fork_after_seq=9,
    )
    await db.finish_rewind_fork("copy", require_current_directory=lambda: None)
    manager.sessions.clear()
    await manager.initialize(db)
    session = manager.get_session("copy")
    assert session._next_message_seq == 10 and session._message_count == 0
    detail = await get_session(manager, session.id, user_id=None)
    assert detail.next_message_seq == 0 and detail.messages == []
    assert await manager._persist_message(session, MessageContent(role="user", type="text", content="new")) == 10


async def test_reserved_terminal_does_not_advance_snapshot_watermark(history, monkeypatch):
    db, manager, previous = history
    session = await manager.create_session(
        previous.agent_id, "Reserved terminal", previous.working_dir, backend="codex",
    )
    code = (
        "import json,sys\nsys.stdin.readline()\n"
        "print(json.dumps({'type':'thread.started','thread_id':'sequence-terminal'}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
    )
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, binary=sys.executable,
        new_driver=ClaudeDriver, can_steer=True, reusable=True,
        build_turn_argv=lambda context: ([sys.executable, "-u", "-c", code], {"cwd": context.working_dir}),
    ))
    entered, release = asyncio.Event(), asyncio.Event()
    record = db.record_terminal

    async def delayed(**fields):
        entered.set()
        await release.wait()
        return await record(**fields)

    monkeypatch.setattr(db, "record_terminal", delayed)
    frames = []

    async def observe(frame):
        frames.append(frame)

    manager.on_broadcast("sequence-test", observe)
    receipt = await manager.start_message(session.id, "question")
    try:
        await asyncio.wait_for(entered.wait(), 2)
        detail = await get_session(manager, session.id, user_id=None)
        assert session._next_message_seq == 2
        assert detail.message_count == 1 and detail.next_message_seq == 1
    finally:
        release.set()
        completed = await asyncio.wait_for(receipt.wait(), 5)
    assert completed.state == "completed" and completed.recording_state == "committed"
    assert completed.outcome.status == "success"
    assert [frame["seq"] for frame in frames if frame["type"] == "result"] == [1]
    assert session._message_count == 2


async def test_unique_sequences_are_enforced_after_reopening_current_storage(history):
    db, manager, session = history
    await db.append_message(session.id, 5, "user", "text", "one")
    with pytest.raises(sqlite3.IntegrityError):
        await db.append_message(session.id, 5, "assistant", "text", "collision")
    db = await restart(db, manager)
    with pytest.raises(sqlite3.IntegrityError):
        await db.append_message(session.id, 5, "system", "text", "new collision")
    await db.append_message(session.id, 6, "user", "text", "safe new key")
    with pytest.raises(sqlite3.IntegrityError):
        async with db.transaction() as tx:
            await tx.execute("UPDATE messages SET seq = 5 WHERE session_id = ? AND seq = 6", (session.id,))
    rows = await db.load_messages(session.id)
    assert [row["content"] for row in rows] == ["one", "safe new key"]


@pytest.mark.parametrize("entry", ["database", "duplicate", "rewind"])
async def test_fork_rejects_duplicate_sequences_added_after_preflight(history, monkeypatch, entry):
    db, manager, parent = history
    await db.append_message(parent.id, 1, "assistant", "text", "first",
                            runtime_metadata={"request_id": "first", "attempt_id": "first"})
    await db.append_message(parent.id, 2, "user", "text", "rewind here")
    with closing(sqlite3.connect(db._db_path)) as stored, stored:
        stored.execute("DROP INDEX messages_unique_sequence")
    preflight = manager._require_unambiguous_transcript

    async def introduce_duplicate(session):
        await preflight(session)
        with closing(sqlite3.connect(db._db_path)) as stored, stored:
            stored.execute(
                """INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata)
                   VALUES(?,1,'assistant','text','"second"','{"request_id":"second","attempt_id":"second"}')""",
                (session.id,),
            )

    if entry == "database":
        await introduce_duplicate(parent)
        with pytest.raises(ValueError, match="duplicate_message_sequences"):
            await db.create_fork_session(
                fork_id="conflict", name="Conflict", working_dir=parent.working_dir,
                created_at=parent.created_at, parent_id=parent.id, backend=parent.backend, user_id=parent.user_id,
                agent_id=parent.agent_id, credential_id=None, resume_id=None, fork_after_seq=1,
            )
    else:
        monkeypatch.setattr(manager, "_require_unambiguous_transcript", introduce_duplicate)
        with pytest.raises(ForkError) as caught:
            if entry == "duplicate":
                await manager.duplicate_session(parent.id)
            else:
                await manager.fork_session(parent.id, 2)
        assert (caught.value.status_code, caught.value.reason) == (409, "duplicate_message_sequences")
    async with db.transaction(write=False) as tx:
        assert await tx.fetch_all("SELECT id FROM sessions WHERE forked_from_session_id=?", (parent.id,)) == []
        assert await tx.fetch_all("SELECT id FROM messages WHERE session_id<>?", (parent.id,)) == []
        assert await tx.fetch_all("SELECT message_id FROM message_runtime_relations WHERE session_id<>?", (parent.id,)) == []


async def test_fork_copies_large_unique_history_without_the_sequence_index(history, monkeypatch, record_testsuite_property):
    from server.message_relations import verify_message_relations

    db, _, parent = history
    count = 10_000
    metadata = '{"request_id":"original","attempt_id":"attempt"}'
    with closing(sqlite3.connect(db._db_path)) as stored, stored:
        stored.executemany(
            """INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata)
               VALUES(?,?,'assistant','text','"copied"',?)""",
            ((parent.id, seq, metadata) for seq in range(count)),
        )
        stored.execute("DROP INDEX messages_unique_sequence")

    def storage_failed(exit_code):
        raise AssertionError(f"fork exceeded its storage deadline ({exit_code})") from db.health.cause

    monkeypatch.setattr(db.health, "_exit_process", storage_failed)
    steps = 0

    def count_steps():
        nonlocal steps
        steps += 1_000
        return 0

    await db.conn.set_progress_handler(count_steps, 1_000)
    started = time.perf_counter()
    await db.create_fork_session(
        fork_id="indexless-fork", name="Copy", working_dir=parent.working_dir,
        created_at=parent.created_at, parent_id=parent.id, backend=parent.backend, user_id=parent.user_id,
        agent_id=parent.agent_id, credential_id=None, resume_id=None, fork_after_seq=count - 1,
    )
    fork_ms = round((time.perf_counter() - started) * 1_000, 3)
    await db.conn.set_progress_handler(None, 0)
    record_testsuite_property("indexless_fork", json.dumps({"messages": count, "relations": count * 2,
                                                           "sqlite_steps": steps, "fork_ms": fork_ms}))
    assert steps <= 5_000_000
    with closing(sqlite3.connect(db._db_path)) as stored:
        assert stored.execute("SELECT count(*) FROM messages WHERE session_id='indexless-fork'").fetchone() == (count,)
        assert stored.execute(
            "SELECT count(*) FROM message_runtime_relations WHERE session_id='indexless-fork'",
        ).fetchone() == (count * 2,)
        verify_message_relations(stored)
