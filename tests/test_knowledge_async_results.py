"""Asynchronous jobs keep their own committed request and direct caller."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from server.bg_tasks import BgTaskManager, BgTaskRecord
from server.database import Database
from server.knowledge import AdmittedRequest, admit, decode_owned, derive, encode
from server.mcp_identity import (
    close_work,
)
from server.session_manager import SessionManager
from server.sessions.submission import ReturnRefused
from tests.accounts import create_account

CREATED_AT = "2026-10-19T12:00:00+00:00"


@pytest.fixture
async def owned_database(tmp_path):
    db = Database(str(tmp_path / "async-jobs.db"))
    await db.initialize()
    user, _ = await create_account(db, extra_roots=[tmp_path])
    agent = await db.get_system_agent(user["id"])
    await db.save_session(
        "parent", "Parent", str(tmp_path), CREATED_AT,
        agent_id=agent["id"], user_id=user["id"],
    )
    try:
        yield db
    finally:
        await db.close()


async def test_background_contract_is_committed_before_process_launch(owned_database, tmp_path, monkeypatch):
    database = owned_database
    owner = (await database.get_session_binding("parent"))["user_id"]
    context = admit(
        session_id="parent", request_id="read-request", user_id=owner,
        prompt="/wiki Compare X and Y.",
    )
    owned = derive(AdmittedRequest(context.origin, context), "Run an offline check.")
    manager = BgTaskManager()
    delivered = asyncio.Queue()

    async def broadcast(event):
        pass

    async def deliver(record):
        await delivered.put(record)
        return ReturnRefused("source_withdrawn")

    manager.bind(database, deliver, broadcast)
    await manager.start()
    reader = Database(str(tmp_path / "async-jobs.db"))
    await reader.initialize()
    spawn = asyncio.create_subprocess_exec
    seen = []

    async def checked_spawn(*args, **kwargs):
        rows = await reader.list_bg_tasks_for_session("parent")
        assert len(rows) == 1
        seen.append(decode_owned(rows[0]["knowledge_context"]))
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", checked_spawn)
    try:
        started = await manager.start_task(
            session_id="parent", command="true", working_dir=str(tmp_path), owned_context=owned,
        )
        result = await asyncio.wait_for(delivered.get(), 5)
        assert seen == [owned]
        assert decode_owned(started.knowledge_context) == owned
        assert decode_owned(result.knowledge_context).return_binding.context == context
    finally:
        await manager.shutdown()
        await reader.close()


@pytest.mark.parametrize("committed", [False, True])
async def test_background_commit_failure_never_launches_a_process(tmp_path, monkeypatch, committed):
    path = tmp_path / "async-jobs.db"
    seed = Database(str(path))
    await seed.initialize()
    owner, _ = await create_account(seed, extra_roots=[tmp_path])
    await seed.close()
    context = admit(
        session_id="parent", request_id="background-request", user_id=owner["id"],
        prompt="/wiki Keep the original background request.",
    )
    owned = derive(AdmittedRequest(context.origin, context, "background-work"), "touch must-not-run")
    program = """
import asyncio
import sys
from pathlib import Path
from server.bg_tasks import BgTaskManager
from server.database import Database
from server.knowledge import decode_owned
from server.sessions.submission import ReturnRefused

async def main():
    path, working_dir, encoded, committed = sys.argv[1:5]
    root = Path(working_dir)
    database = Database(path)
    await database.initialize()
    owned = decode_owned(encoded)
    owner = owned.return_binding.reference.user_id
    assert owner is not None
    stamp = "2026-10-19T12:00:00+00:00"
    await database.save_agent(
        agent_id="background-agent", name="Background agent", created_at=stamp, updated_at=stamp,
        user_id=owner,
    )
    await database.save_session("parent", "Parent", working_dir, stamp, agent_id="background-agent", user_id=owner)
    await database.append_message(
        "parent", 0, "user", "text", "Original background request",
        tool_input={"request_context": {
            "request_id": "background-request", "work_id": "background-work",
        }},
    )
    await database.append_message("parent", 1, "assistant", "text", "Already acknowledged output")

    async def deliver(record):
        (root / "delivery-notice").write_text(record.id)
        return ReturnRefused("source_withdrawn")
    async def broadcast(event):
        (root / "broadcast-notice").write_text(event["type"])
    manager = BgTaskManager()
    manager.bind(database, deliver, broadcast)
    await manager.start()

    spawn = asyncio.create_subprocess_exec
    async def observed_spawn(*args, **kwargs):
        (root / "spawn-attempted").touch()
        return await spawn(*args, **kwargs)
    asyncio.create_subprocess_exec = observed_spawn
    commit = database.conn.commit
    async def failed_commit():
        if committed == "True":
            await commit()
        raise OSError("background contract commit acknowledgement unavailable")
    database.conn.commit = failed_commit
    def record(sql):
        with (root / "storage-sql.log").open("a") as stream:
            stream.write(sql + "\\n")
    await database.conn.set_trace_callback(record)

    # The captured contract reaches the INSERT and its admission check in one
    # transaction, without an earlier internal-action session lookup commit.
    try:
        await manager.start_task(
            session_id="parent", command="touch must-not-run", working_dir=working_dir,
            work_id="background-work", owned_context=owned,
        )
    except BaseException:
        (root / "returned-storage-error").touch()
    else:
        (root / "published-success").touch()
    await manager.shutdown()
    await database.close()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(path), str(tmp_path), encode(owned), str(committed)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
    for marker in ("spawn-attempted", "must-not-run", "published-success", "returned-storage-error",
                   "delivery-notice", "broadcast-notice"):
        assert not (tmp_path / marker).exists(), marker
    statements = (tmp_path / "storage-sql.log").read_text().splitlines()
    inserts = [sql for sql in statements if sql.startswith("INSERT INTO bg_tasks ")]
    assert len(inserts) == 1
    assert statements.count("COMMIT") == int(committed)
    after_insert = statements[statements.index(inserts[0]) + 1:]
    assert not any(sql.startswith(("SELECT", "UPDATE", "ROLLBACK")) for sql in after_insert)

    notices = []
    async def notice(value):
        notices.append(value)
        return ReturnRefused("source_withdrawn")
    spawn = asyncio.create_subprocess_exec
    async def observed_spawn(*args, **kwargs):
        (tmp_path / "spawn-attempted").touch()
        return await spawn(*args, **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", observed_spawn)

    reopened = Database(str(path))
    await reopened.initialize()
    manager = BgTaskManager()
    manager.bind(reopened, notice, notice)
    try:
        assert await reopened.get_session_binding("parent") == {
            "id": "parent", "agent_id": "background-agent", "user_id": owner["id"], "archived": False,
        }
        messages = await reopened.load_messages("parent")
        assert [(row["seq"], row["role"], row["content"]) for row in messages] == [
            (0, "user", "Original background request"),
            (1, "assistant", "Already acknowledged output"),
        ]
        assert messages[0]["tool_input"] == {"request_context": {
            "request_id": "background-request", "work_id": "background-work",
        }}
        original = await reopened.list_bg_tasks_for_session("parent")
        assert len(original) == int(committed)
        if committed:
            row = original[0]
            assert f"'{row['id']}'" in inserts[0]
            assert (row["session_id"], row["work_id"], row["command"], row["working_dir"]) == (
                "parent", "background-work", "touch must-not-run", str(tmp_path),
            )
            assert (row["status"], row["exit_code"], row["completed_at"], row["stop_reason"]) == (
                "running", None, None, None,
            )
            assert decode_owned(row["knowledge_context"]) == owned

        # Startup classifies the old row as interrupted; it never replays it.
        await manager.start()
        restored = await manager.list_tasks("parent")
        assert len(restored) == int(committed)
        if committed:
            task = restored[0]
            assert (task.id, task.session_id, task.work_id, task.command) == (
                original[0]["id"], "parent", "background-work", "touch must-not-run",
            )
            assert (task.status, task.stop_reason, task.exit_code) == ("interrupted", "server_restart", None)
            assert task.completed_at is not None
            assert (task.stdout, task.stderr) == ("", "")
            assert decode_owned(task.knowledge_context) == owned
        settled = await reopened.list_bg_tasks_for_session("parent")
        assert await reopened.load_messages("parent") == messages
    finally:
        await manager.shutdown()
        await reopened.close()

    cold = Database(str(path))
    await cold.initialize()
    try:
        assert await cold.list_bg_tasks_for_session("parent") == settled
        assert await cold.load_messages("parent") == messages
    finally:
        await cold.close()
    assert notices == []
    assert not (tmp_path / "spawn-attempted").exists()
    assert not (tmp_path / "must-not-run").exists()


@pytest.mark.parametrize("contract", ["missing", "unknown", "closed"])
async def test_background_material_retention_is_visible_once_without_starting_a_turn(owned_database, tmp_path, contract):
    database = owned_database
    sessions = SessionManager()
    await sessions.initialize(database)
    owner = (await database.get_session_binding("parent"))["user_id"]
    context = admit(session_id="parent", request_id="original", user_id=owner, prompt="/wiki Read X")
    work_id = "closed-material-" + uuid.uuid4().hex if contract == "closed" else None
    owned = derive(AdmittedRequest(context.origin, context, work_id), "Check X")
    if work_id:
        close_work(work_id)
    rec = BgTaskRecord(
        "material-one", "parent", "true", None, "/tmp", "completed", 0,
        "retained output", "", False, CREATED_AT, CREATED_AT,
        work_id=work_id, knowledge_context=(
            None if contract == "missing" else '{"version":999,"value":{}}'
            if contract == "unknown" else encode(owned)
        ),
    )
    await database.create_bg_task(
        rec.id, rec.session_id, rec.command, rec.description, rec.working_dir, rec.started_at,
        work_id=rec.work_id, knowledge_context=rec.knowledge_context,
    )
    await database.update_bg_task(rec.id, status="completed", stdout=rec.stdout, exit_code=0)
    task_before = await database.get_bg_task(rec.id)
    reader = Database(str(tmp_path / "async-jobs.db"))
    await reader.initialize()
    try:
        results = await asyncio.gather(sessions.deliver_bg_result(rec), sessions.deliver_bg_result(rec))
        expected = "admission_closed" if contract == "closed" else "binding_unavailable"
        assert results == [ReturnRefused(expected), ReturnRefused(expected)]
        messages = await reader.load_messages("parent")
        assert [message["type"] for message in messages] == ["delivery_notice"]
        assert messages[0]["role"] == "system"
        assert "material-one" in messages[0]["content"]
        assert "retained" in messages[0]["content"]
        assert sessions.dispatch_snapshot("parent")["items"] == []
        restored = SessionManager()
        await restored.initialize(database)
        assert await restored.deliver_bg_result(rec) == ReturnRefused(expected)
        assert await reader.load_messages("parent") == messages
        assert await database.get_bg_task(rec.id) == task_before
    finally:
        await reader.close()
