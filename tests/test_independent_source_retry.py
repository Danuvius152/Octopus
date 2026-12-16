"""Original source Owners retry delivery, never the independent execution."""

import asyncio
import shlex
import sys

import pytest

from server.bg_tasks import BgTaskManager
from server.knowledge import AdmittedRequest, decode_context, derive
from server.sessions.runtime_types import SessionMailboxFull
from server.sessions.submission import SubmissionReceipt
from tests.test_submission_recovery import runtime as runtime


@pytest.mark.parametrize("failure", ["refused", "lost_ack"])
async def test_background_owner_retries_the_original_result_after_caller_completion(runtime, monkeypatch, tmp_path, failure):
    manager, db, session, _, starts, _ = runtime
    caller = await manager.start_message(session.id, "Original caller ends first")
    original = await asyncio.wait_for(caller.wait(), 5)
    context = decode_context((await db.get_submission_for_request(session.id, caller.request_id))["payload"]["knowledge"])
    owned = derive(AdmittedRequest(context.origin, context), "Independent command")
    await manager.interrupt(session.id)
    start, attempts = manager.start_message, 0
    reached, acknowledged = asyncio.Event(), asyncio.Event()

    async def intercept(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1 and failure == "refused":
            reached.set()
            raise SessionMailboxFull("Temporary input capacity")
        receipt = await start(*args, **kwargs)
        if attempts == 1:
            reached.set()
            raise ConnectionError("Accepted return acknowledgment lost")
        return receipt

    async def deliver(record):
        accepted = await manager.deliver_bg_result(record)
        if isinstance(accepted, SubmissionReceipt) and accepted.accepted:
            acknowledged.set()
        return accepted

    monkeypatch.setattr(manager, "start_message", intercept)
    background = BgTaskManager()
    background.bind(db, deliver, manager._broadcast)
    await background.start()
    effect = tmp_path / "command-effects"
    command = shlex.join([sys.executable, "-c", f"from pathlib import Path; p=Path({str(effect)!r}); p.write_text(p.read_text()+'executed\\n' if p.exists() else 'executed\\n'); print('original result')"])
    try:
        task = await background.start_task(session_id=session.id, command=command, working_dir=session.working_dir,
                                          owned_context=owned, idle_timeout_seconds=0)
        await asyncio.wait_for(reached.wait(), 5)
        await asyncio.wait_for(acknowledged.wait(), 5)
        assert (await background.get_task(task.id)).status == "completed"
        assert effect.read_text().splitlines() == ["executed"]
        queued = manager.dispatch_snapshot(session.id)
        assert queued["paused"] and len(queued["items"]) == 1
        saved = await db.get_submission_for_request(session.id, queued["items"][0]["request_id"])
        assert saved["payload"]["delivery_id"] == f"bg:{task.id}"
        assert saved["receipt"]["accepted"]
        assert (await caller.wait()) is original and starts.qsize() == 1
    finally:
        await background.shutdown()
