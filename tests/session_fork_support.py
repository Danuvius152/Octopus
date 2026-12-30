"""Shared Git, SQLite and HTTP setup for fork tests."""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server.database import Database
from server.deps import get_session_manager
from server.routers.sessions import router
from server.sessions import SessionManager
from tests.accounts import create_account


def run_git(cwd: Path | str, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


async def shared_writer(manager, row):
    """Install a ready code rewind while keeping the original builder available to the test."""
    parent = manager.get_session(row["session_id"])
    sid = uuid.uuid4().hex[:12]
    db = manager.db
    await db.create_fork_session(
        fork_id=sid, name="Shared writer", working_dir=parent.working_dir, created_at=parent.created_at,
        parent_id=parent.id, backend=parent.backend, agent_id=parent.agent_id, user_id=parent.user_id,
        credential_id=parent.credential_id, resume_id=None, fork_after_seq=-1, expected_app_id=row["id"], app_role="code",
    )
    await db.finish_rewind_fork(sid, require_current_directory=lambda: None)
    await db.update_session_field(sid, archived=True)
    return await manager.unarchive_session(sid, parent.user_id)


@pytest.fixture
async def installation(tmp_path):
    database = Database(str(tmp_path / "installation.sqlite3"))
    await database.initialize()
    _, bearer = await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    directory = tmp_path / "source"
    directory.mkdir()
    (directory / "original.txt").write_text("Source bytes remain unchanged.\n")
    agent = await database.get_system_agent()
    parent = await manager.create_session(agent["id"], "Source", str(directory), backend="codex")
    await database.append_message(
        session_id=parent.id, seq=0, role="user", type="text", content="Original request.",
    )
    await manager.initialize(database)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": "Bearer " + bearer},
        ) as client:
            yield manager, parent.id, client, directory
    finally:
        await database.close()
