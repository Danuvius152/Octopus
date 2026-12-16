"""A session that records independent task returns without an external model."""

from __future__ import annotations

import asyncio

import pytest

from server.database import Database
from server.harness import HarnessEvent
from server.session_manager import SessionManager
from tests.accounts import create_account
from tests.fake_run import FakeRunBase, model_run_factory


@pytest.fixture
async def return_session(monkeypatch, tmp_path):
    database = Database(":memory:")
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    processed: asyncio.Queue[str] = asyncio.Queue()

    class Run(FakeRunBase):
        def __init__(self):
            super().__init__()
            self.ready = asyncio.Event()

        async def _start(self, prompt, *args, **kwargs):
            self.prompt = prompt
            self.ready.set()

        async def _stream(self):
            await self.ready.wait()
            processed.put_nowait(self.prompt)
            yield HarnessEvent(type="result", is_error=False)

        async def _stop_process(self):
            pass

        async def interrupt(self):
            pass

    monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: Run()))
    try:
        yield database, manager, processed
    finally:
        await database.close()
