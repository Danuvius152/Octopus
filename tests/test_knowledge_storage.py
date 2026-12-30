"""Request contracts survive the existing persistence seams unchanged."""

from __future__ import annotations

import asyncio
import copy
import subprocess
import sys
from pathlib import Path

import pytest

from server.database import Database
from tests.accounts import create_account

CREATED_AT = "2026-10-19T12:00:00+00:00"
CONTEXT = '{"version":1,"return_binding":{"request_id":"parent-read"}}'
REQUEST_CONTEXT = {
    "request_id": "request-one", "source": "human", "work_id": None,
    "knowledge": {"version": 1, "source_intent": ["local", "web"]},
}


@pytest.fixture
async def database(tmp_path):
    db = Database(str(tmp_path / "knowledge.db"))
    await db.initialize()
    owner, _ = await create_account(db, extra_roots=[tmp_path])
    agent = await db.get_system_agent(owner["id"])
    await db.save_session("parent", "Parent", "/tmp", CREATED_AT,
                          agent_id=agent["id"], user_id=owner["id"])
    try:
        yield db
    finally:
        await db.close()


async def test_background_job_retains_opaque_context_through_completion(database):
    await database.create_bg_task(
        "bg-one", "parent", "true", None, "/tmp", CREATED_AT,
        work_id="parent-work", knowledge_context=CONTEXT,
    )
    await database.update_bg_task("bg-one", status="completed", exit_code=0)
    job = await database.get_bg_task("bg-one")
    assert job["knowledge_context"] == CONTEXT
    assert job["work_id"] == "parent-work"


async def test_schedule_keeps_definition_context_when_prompt_is_edited(database):
    await database.save_agent(
        agent_id="storage-agent", name="Storage", created_at=CREATED_AT,
        updated_at=CREATED_AT, user_id=(await database.get_system_agent())["user_id"],
    )
    await database.save_schedule(
        "schedule-one", "storage-agent", "Daily", "Read X", CREATED_AT,
        interval_seconds=600, wiki_mode="read", knowledge_context=CONTEXT,
    )
    await database.update_schedule("schedule-one", prompt="Read Y")
    schedule = (await database.load_schedules())[0]
    assert schedule["knowledge_context"] == CONTEXT
    assert schedule["wiki_mode"] == "read"


async def test_request_input_and_context_are_committed_before_return(database, tmp_path):
    reader = Database(str(tmp_path / "knowledge.db"))
    await reader.initialize()
    try:
        await database.record_request(
            request_id="request-one", session_id="parent", seq=0,
            role="user", type="text", content="/wiki Why?",
            tool_input={"request_context": REQUEST_CONTEXT},
        )
        messages = await reader.load_messages("parent")
        assert len(messages) == 1
        assert messages[0]["content"] == "/wiki Why?"
        assert messages[0]["tool_input"] == {"request_context": REQUEST_CONTEXT}
    finally:
        await reader.close()


async def test_tool_arguments_do_not_supply_a_request_identity_or_release_their_sequence(database):
    parameters = {"request_context": {"request_id": "request-one"}}
    await database.append_message("parent", 0, "assistant", "tool_use", tool_input=parameters)
    request = {
        "session_id": "parent", "role": "user", "type": "text",
        "content": "/wiki Why?", "tool_input": {"request_context": REQUEST_CONTEXT},
    }
    with pytest.raises(ValueError, match="conflict"):
        await database.record_request(request_id="request-one", seq=0, **request)
    await database.record_request(request_id="request-one", seq=1, **request)
    tool, user_input = await database.load_messages("parent")
    assert tool["tool_input"] == parameters and user_input["tool_input"] == request["tool_input"]


async def test_record_request_idempotency_conflict_and_sequence_index(database):
    request = {
        "session_id": "parent", "role": "user", "type": "text",
        "content": "/wiki Why?", "tool_input": {"request_context": REQUEST_CONTEXT},
    }
    await database.record_request(request_id="request-one", seq=0, **request)
    # Exact duplicate (same seq and request_id) is idempotent.
    await database.record_request(request_id="request-one", seq=0, **request)
    # Same request_id at a different sequence is a conflict.
    with pytest.raises(ValueError, match="conflict"):
        await database.record_request(request_id="request-one", seq=1, **request)
    # Different request_id at the same sequence is a conflict.
    other_context = {**REQUEST_CONTEXT, "request_id": "request-two"}
    with pytest.raises(ValueError, match="conflict"):
        await database.record_request(
            request_id="request-two", seq=0, session_id="parent", role="user", type="text",
            content="/wiki Other?", tool_input={"request_context": other_context},
        )
    # Verify exact sequence lookup uses messages_unique_sequence index.
    async with database.transaction(write=False) as tx:
        plan = await tx.fetch_all(
            "EXPLAIN QUERY PLAN SELECT seq FROM messages WHERE session_id = ? AND seq = ?",
            ("parent", 0),
        )
    assert any("messages_unique_sequence" in str(row) for row in plan)


@pytest.mark.parametrize(("stored", "identity"), [
    (r'"req\u002d1"', "req-1"),
    ('[1, 2]', "[1,2]"),
    ('{"a": 1}', '{"a":1}'),
])
async def test_retry_rejects_another_sequence_with_equivalent_imported_identity(database, stored, identity):
    message = dict(session_id="parent", seq=0, role="user", type="text", content="original",
                   request_id=identity, tool_input={"request_context": {**REQUEST_CONTEXT, "request_id": identity}})
    await database.record_request(**message)
    await database.append_message("parent", 1, "user", "text", content="imported")
    async with database.transaction() as tx:
        await tx.execute("UPDATE messages SET tool_input=? WHERE session_id='parent' AND seq=1",
                         ('{"request_context":{"request_id":' + stored + '}}',))
    with pytest.raises(ValueError, match="conflict"):
        await database.record_request(**message)
    with pytest.raises(ValueError, match="conflict"):
        await database.record_request(**{**message, "seq": 2})
    assert [m["content"] for m in await database.load_messages("parent")] == ["original", "imported"]


async def test_request_filter_keeps_sqlite_json_boundaries(database):
    request = dict(session_id="parent", role="user", type="text", content="new",
                   request_id="request-one", tool_input={"request_context": REQUEST_CONTEXT})
    for seq, raw in enumerate((
        '{"request_context":{"request_id":"request-one"',
        '{"request_context":{"request_id":"request-one-more"}}',
        '{"unrelated":"request-one"}',
    )):
        await database.append_message("parent", seq, "user", "text")
        async with database.transaction() as tx:
            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id='parent' AND seq=?", (raw, seq))
    await database.record_request(**request, seq=3)


@pytest.mark.parametrize("change", ["sequence", "identity", "knowledge", "content", "role"])
async def test_request_retry_never_reuses_a_different_input(database, change):
    message = {
        "session_id": "parent", "seq": 0, "role": "user", "type": "text",
        "content": "/wiki Why?", "tool_input": {"request_context": REQUEST_CONTEXT},
    }
    await database.record_request(request_id="request-one", **message)
    await database.record_request(request_id="request-one", **message)
    original = (await database.load_messages("parent"))[0]
    changed = copy.deepcopy(message)
    request_id = "request-one"
    if change == "sequence":
        changed["seq"] = 1
    elif change == "identity":
        request_id = "request-two"
        changed["tool_input"]["request_context"]["request_id"] = request_id
    elif change == "knowledge":
        changed["tool_input"]["request_context"]["knowledge"]["source_intent"] = ["web"]
    else:
        changed[change] = "changed"
    with pytest.raises(ValueError, match="conflict"):
        await database.record_request(request_id=request_id, **changed)
    assert await database.load_messages("parent") == [original]


@pytest.mark.parametrize("failure", ["before_commit", "no_commit", "lost_acknowledgement"])
async def test_request_commit_failure_is_not_success_and_retry_keeps_one_input(
    tmp_path, failure,
):
    program = """
import asyncio
import sys
import time
from pathlib import Path
from server.database import Database
from tests.accounts import create_account
from tests.test_knowledge_storage import CREATED_AT, REQUEST_CONTEXT

async def main():
    database = Database(sys.argv[1])
    await database.initialize()
    owner, _ = await create_account(database)
    agent = await database.get_system_agent(owner["id"])
    await database.save_session("parent", "Parent", "/tmp", CREATED_AT,
                                agent_id=agent["id"], user_id=owner["id"])
    transaction = database.transaction
    # Keep the real driver stall and transaction deadline with a test budget.
    database.transaction = lambda **kwargs: transaction(**(kwargs | {"timeout": .1}))
    driver_commit = database.conn._conn.commit
    def unconfirmed_driver_commit():
        if sys.argv[2] == "lost_acknowledgement":
            driver_commit()
        if sys.argv[2] == "no_commit":
            time.sleep(60)
            driver_commit()
        raise OSError("original commit acknowledgement unavailable")
    async def failed_commit():
        await database.conn._execute(unconfirmed_driver_commit)
    database.conn.commit = failed_commit
    await database.record_request(
        request_id="request-one", session_id="parent", seq=0,
        role="user", type="text", content="/wiki Why?",
        tool_input={"request_context": REQUEST_CONTEXT},
    )
    Path(sys.argv[3]).touch()

asyncio.run(main())
"""
    path, success = tmp_path / "knowledge.db", tmp_path / "returned-success"
    result = subprocess.run(
        [sys.executable, "-c", program, str(path), failure, str(success)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=8,
    )
    assert result.returncode == 70, result.stderr
    assert not success.exists(), "An unconfirmed commit returned successful acknowledgement"
    message = {
        "request_id": "request-one", "session_id": "parent", "seq": 0,
        "role": "user", "type": "text", "content": "/wiki Why?",
        "tool_input": {"request_context": REQUEST_CONTEXT},
    }
    for reopening in range(2):
        reader = Database(str(path))
        await reader.initialize()
        try:
            committed = await reader.load_messages("parent")
            expected = 1 if reopening or failure == "lost_acknowledgement" else 0
            assert len(committed) == expected
            # This is an explicit same-identity retry after cold reopening,
            # never a continuation on the connection that lost trust.
            await reader.record_request(**message)
            messages = await reader.load_messages("parent")
            assert len(messages) == 1
            assert messages[0]["content"] == "/wiki Why?"
            assert messages[0]["tool_input"]["request_context"] == REQUEST_CONTEXT
            assert await reader.get_committed_terminal("parent", "request-one") is None
        finally:
            await reader.close()


async def test_request_waits_for_its_original_commit_acknowledgement(database, monkeypatch, tmp_path):
    reader = Database(str(tmp_path / "knowledge.db"))
    await reader.initialize()
    committing, release = asyncio.Event(), asyncio.Event()
    commit = database.conn.commit

    async def paused_commit():
        committing.set()
        await release.wait()
        await commit()

    monkeypatch.setattr(database.conn, "commit", paused_commit)
    message = {
        "request_id": "request-one", "session_id": "parent", "seq": 0,
        "role": "user", "type": "text", "content": "/wiki Why?",
        "tool_input": {"request_context": REQUEST_CONTEXT},
    }
    pending = asyncio.create_task(database.record_request(**message))
    try:
        await asyncio.wait_for(committing.wait(), 2)
        assert not pending.done()
        assert await reader.load_messages("parent") == []
        release.set()
        await pending
        messages = await reader.load_messages("parent")
        assert len(messages) == 1
        assert messages[0]["tool_input"]["request_context"] == REQUEST_CONTEXT
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await reader.close()


async def test_current_reopen_preserves_missing_contracts_and_does_not_replay(tmp_path):
    path = str(tmp_path / "legacy.db")
    legacy = Database(path)
    await legacy.initialize()
    try:
        owner, _ = await create_account(legacy, extra_roots=[tmp_path])
        agent = await legacy.get_system_agent()
        await legacy.save_session("parent", "Parent", "/tmp", CREATED_AT,
                                   agent_id=agent["id"], user_id=owner["id"])
        await legacy.create_bg_task("bg-old", "parent", "true", None, "/tmp", CREATED_AT)
        await legacy.save_schedule(
            "schedule-old", agent["id"], "Old read", "/wiki Why?", CREATED_AT,
            interval_seconds=600, wiki_mode="read",
        )
    finally:
        await legacy.close()

    upgraded = Database(path)
    await upgraded.initialize()
    try:
        bg = await upgraded.get_bg_task("bg-old")
        schedule = (await upgraded.load_schedules())[0]
        assert bg["knowledge_context"] is None
        assert schedule["knowledge_context"] is None
        assert schedule["wiki_mode"] == "read"
        assert await upgraded.mark_in_flight_bg_tasks_interrupted(CREATED_AT) == 1
        await upgraded.update_schedule("schedule-old", knowledge_context=CONTEXT)
        await upgraded.update_bg_task("bg-old", knowledge_context=CONTEXT)
    finally:
        await upgraded.close()

    reopened = Database(path)
    await reopened.initialize()
    try:
        assert (await reopened.get_bg_task("bg-old"))["knowledge_context"] == CONTEXT
        assert (await reopened.load_schedules())[0]["knowledge_context"] == CONTEXT
        assert await reopened.mark_in_flight_bg_tasks_interrupted(CREATED_AT) == 0
    finally:
        await reopened.close()


@pytest.mark.parametrize("tool_input", [None, {}, {"request_context": {"request_id": "other"}}])
async def test_request_rejects_missing_or_inconsistent_context(database, tool_input):
    with pytest.raises(ValueError, match="context identity"):
        await database.record_request(
            request_id="request-one", session_id="parent", seq=0,
            role="user", type="text", tool_input=tool_input,
        )
    assert await database.count_messages("parent") == 0


async def test_in_memory_request_confirms_commit_without_claiming_disk_durability():
    db = Database(":memory:")
    await db.initialize()
    try:
        await db.save_session("parent", "Parent", "/tmp", CREATED_AT)
        await db.record_request(
            request_id="request-one", session_id="parent", seq=0,
            role="user", type="text", tool_input={"request_context": REQUEST_CONTEXT},
        )
        assert await db.count_messages("parent") == 1
    finally:
        await db.close()


async def test_request_context_boolean_and_number_are_not_interchangeable(database):
    message = {
        "request_id": "request-one", "session_id": "parent", "seq": 0,
        "role": "user", "type": "text",
        "tool_input": {"request_context": copy.deepcopy(REQUEST_CONTEXT)},
    }
    message["tool_input"]["request_context"]["knowledge"]["may_submit"] = False
    await database.record_request(**message)
    message["tool_input"]["request_context"]["knowledge"]["may_submit"] = 0
    with pytest.raises(ValueError, match="conflict"):
        await database.record_request(**message)
