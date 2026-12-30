"""Persistent fork lifecycle, independent of the Git command's outcome."""

import asyncio
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from server import fork_git
from server.database import Database
from server.db.forks import RevertState
from server.sessions import SessionManager
from server.storage_verification import verify_main_layout_and_facts
from tests.accounts import create_account


@pytest.fixture
async def database(tmp_path):
    db = Database(str(tmp_path / "main.db"))
    await db.initialize()
    try:
        await create_account(db, extra_roots=[tmp_path])
        async with db.transaction() as tx:
            await tx.execute(
                "INSERT INTO sessions(id,name,working_dir,created_at,origin,fork_status,forked_from_session_id,"
                "fork_after_seq,user_id,agent_id) SELECT 'child','Child','/repo','now','fork','initializing',"
                "'parent',0,user_id,id FROM agents WHERE is_system=1"
            )
        yield db
    finally:
        await db.close()


@pytest.mark.parametrize("damage", [
    "fork_status=NULL",
    "app_role='data'",
    "fork_status='ready',fork_revert_record='{\"status\":\"completed\",\"status\":\"unknown\"}'",
    "fork_metadata='{\"revert_\\u0077riter\":null}'",
    "fork_status='reverting',revert_root='/repo',revert_installation='a',revert_invocation=1",
])
async def test_retained_fork_facts_checked_on_inspection(database, tmp_path, damage):
    with closing(sqlite3.connect(tmp_path / "main.db")) as db:
        assert verify_main_layout_and_facts(db) == 20
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute("UPDATE sessions SET " + damage)
        with pytest.raises(RuntimeError, match="fork"):
            verify_main_layout_and_facts(db)
        assert db.execute("PRAGMA ignore_check_constraints").fetchone() == (1,)


@pytest.mark.parametrize("committed", [False, True])
async def test_lost_publication_ack_closes_admission_until_restart(database, tmp_path, monkeypatch, committed):
    result = '{"status":"completed","files":["a.py"]}'

    async def unexpected_git(*args, **kwargs):
        pytest.fail("Recovery replayed Git after a publication attempt")

    # A lost SQLite acknowledgement is fatal. Exercise real process exit so
    # neither normal shutdown nor test teardown can commit the uncertain write.
    child = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", """
import asyncio, sys
from server.database import Database
from server.db.forks import RevertState

async def publish():
    database = Database(sys.argv[1])
    await database.initialize()
    [row] = await database.load_incomplete_forks()
    original = await database.begin_fork_revert(
        RevertState.from_row(row), root="/repo", installation=None, invocation=None,
        app_identity=None, require_current_directory=lambda: None,
    )
    pending = await database.finish_fork_revert(original, sys.argv[3], require_current_directory=lambda: None)
    admission = await database.admit_fork_revert(pending, lambda: None)
    commit = database.conn.commit
    async def lose_ack():
        if sys.argv[2] == "True":
            await commit()
        print("commit attempted", flush=True)
        raise OSError("Publication commit unconfirmed")
    database.conn.commit = lose_ack
    await database.publish_fork_revert(admission, "{}")

asyncio.run(publish())
""", str(tmp_path / "main.db"), str(committed), result], capture_output=True, timeout=20)
    assert child.returncode == 70
    assert child.stdout.splitlines() == [b"commit attempted"]

    monkeypatch.setattr(fork_git, "_spawn_git", unexpected_git)
    reopened = Database(str(tmp_path / "main.db"))
    await reopened.initialize()
    manager = SessionManager()
    try:
        await manager.initialize(reopened)
        assert (manager.get_session("child") is not None) == committed
        async with reopened.transaction(write=False) as tx:
            assert await tx.fetch_one("SELECT fork_status,fork_revert_record FROM sessions WHERE id='child'") == (
                "ready" if committed else "refused", result,
            )
    finally:
        await manager.close_session_owners()
        await reopened.close()


async def test_persistent_fork_combinations(database):
    async with database.transaction() as tx:
        for invalid in (
            "fork_status=NULL", "fork_status='other'", "origin='user'", "fork_status='pending'",
            "fork_status='refused'", "fork_status='retired'", "fork_revert_record='{}'",
            "fork_status='ready', fork_revert_record='{}'",
            "fork_status='pending', fork_revert_record='[]'",
            "fork_status='refused', fork_revert_record='{\"status\":1}'",
            "fork_status='reverting', fork_revert_record='{\"status\":\"completed\"}'",
            "fork_status='reverting', revert_invocation='previous'",
            "fork_status='reverting', revert_installation=42, revert_invocation='previous'",
            "fork_status='ready', revert_installation='home', revert_invocation='previous'",
            "rewind_device=1", "rewind_device='1', rewind_inode=2",
            "rewind_device=1, rewind_inode=1.5", "app_device=1, app_inode=2",
            "fork_metadata='{\"revert_publication\":\"refused\"}'",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                await tx.execute(f"UPDATE sessions SET {invalid} WHERE id='child'")
        await tx.execute("UPDATE sessions SET fork_status='reverting',fork_revert_record='{\"ran\":false}'")
        await tx.execute("UPDATE sessions SET fork_status='pending',fork_revert_record='{\"status\":\"failed\"}'")
        await tx.execute("UPDATE sessions SET fork_status='refused'")


@pytest.mark.parametrize("change", [
    "agent_id=NULL", "app_id='another',app_role='data'", "working_dir='/moved'", "forked_from_session_id='changed'",
    "fork_metadata='{}'", "rewind_device=1,rewind_inode=2", "fork_revert_record='{}'",
    "revert_invocation='replacement'",
])
async def test_result_cannot_replace_rebound_or_updated_fork(database, change):
    [row] = await database.load_incomplete_forks()
    state = await database.begin_fork_revert(
        RevertState.from_row(row), root="/repo", installation="service", invocation="original",
        app_identity=None, require_current_directory=lambda: None,
    )
    async with database.transaction() as tx:
        await tx.execute(f"UPDATE sessions SET {change} WHERE id='child'")
    changed = await database.load_incomplete_forks()
    result = '{"status":"completed"}'
    with pytest.raises(RuntimeError, match="binding"):
        await database.finish_fork_revert(state, result, require_current_directory=lambda: None)
    with pytest.raises(RuntimeError, match="binding"):
        await database.retain_fork_revert(state, result)
    assert await database.load_incomplete_forks() == changed
    assert await database.get_session_binding("child") is None


async def test_late_observation_and_decision_cannot_reopen_a_refused_fork(database):
    [row] = await database.load_incomplete_forks()
    state = await database.begin_fork_revert(
        RevertState.from_row(row), root="/repo", installation=None, invocation=None,
        app_identity=None, require_current_directory=lambda: None,
    )
    result = '{ "status" : "completed" }'
    pending = await database.finish_fork_revert(state, result, require_current_directory=lambda: None)
    assert await database.has_reverting_fork(["child"])
    admission = await database.admit_fork_revert(pending, lambda: None)
    await database.retain_fork_revert(pending, result)
    with pytest.raises(RuntimeError, match="binding"):
        await database.observe_fork_revert(state, '{"ran":false}')
    with pytest.raises(RuntimeError, match="binding"):
        await database.publish_fork_revert(admission, "{}")
    assert not await database.has_reverting_fork(["child"])
    assert await database.get_session_binding("child") is None
    [retained] = await database.load_incomplete_forks()
    assert retained["fork_status"] == "refused" and retained["fork_revert_record"] == result
