"""Function-scoped authenticated Wiki HTTP runtime; no case-module dependencies."""

import asyncio
import sqlite3
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from server import deps
from server.config import settings
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.session_manager import SessionManager
from server.wiki.tasks import tasks
from tests.accounts import create_account

session_manager = SessionManager()


@pytest.fixture
async def client(tmp_path, monkeypatch, stable_test_master_key=None, initialize_without_message_prewarm=None):
    import sys

    from server.deps import get_session_manager

    manager = SessionManager()
    monkeypatch.setattr(sys.modules[__name__], "session_manager", manager)
    monkeypatch.setattr(settings, "wiki_dir", str(tmp_path / "state"), raising=False)
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    db = Database(":memory:")
    if initialize_without_message_prewarm is not None:
        await initialize_without_message_prewarm(db)
    else:
        await db.initialize()
    _, bearer = await create_account(db, extra_roots=[tmp_path])
    session_manager.sessions.clear()
    session_manager._admission_closed = False
    await session_manager.initialize(db)
    monkeypatch.setitem(app.dependency_overrides, get_session_manager, lambda: manager)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": f"Bearer {bearer}"},
        ) as c:
            yield c
    finally:
        # Registered hooks drain turns before joining Owners, while storage
        # can still record their terminal and retirement facts.
        await db.close()


async def configure(client, vault):
    agent_id = (await session_manager.db.load_agents())[0]["id"]
    response = await client.put(
        "/api/wiki/config",
        headers=client.headers,
        json={"root": str(vault), "curator_agent_id": agent_id},
    )
    assert response.status_code == 200, response.text
    return response.json()


def hold_wiki_sql(monkeypatch, predicate, *, committed=False):
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    connect = sqlite3.connect

    def hold():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "Original Wiki transaction was not released"

    class HeldConnection(sqlite3.Connection):
        effect_seen = False

        def execute(self, statement, *args, **kwargs):
            cursor = super().execute(statement, *args, **kwargs)
            if predicate(statement):
                self.effect_seen = True
                if not committed:
                    hold()
            return cursor

        def commit(self):
            result = super().commit()
            if committed and self.effect_seen:
                hold()
            return result

    def connection(*args, **kwargs):
        return connect(*args, **(kwargs | {"factory": HeldConnection}))

    monkeypatch.setattr(sqlite3, "connect", connection)
    return entered, release


@asynccontextmanager
async def entry(client, mode="maintain", request="/wiki维护", agent="reader", knowledge=None):
    owner = await deps.get_user_manager().resolve_token(
        client.headers["Authorization"].removeprefix("Bearer "), touch=False,
    )
    assert owner is not None
    session = SimpleNamespace(id="state-" + agent, user_id=owner["id"], agent_id=agent)
    token = tasks.open(session, mode, request, knowledge=knowledge)
    try:
        yield {"Authorization": "Bearer " + mint(session.id, user_id=session.user_id, wiki_task_id=token)}, tasks.active[token]
    finally:
        tasks.close(token)
