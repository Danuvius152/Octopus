"""Original native requests survive lost broadcasts without replaying effects."""

import asyncio
import json

from server.process_groups import group_exists
from server.sessions.client_submissions import submission_status, submit_client_message
from tests.agy_acp_support import _conversation, _wire
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.native_app_server import native_runtime as native_runtime
from tests.session_runtime import wait_dispatch_idle


async def verify_request(manager, db, sid, work, monkeypatch, expected):
    dropped = []

    async def discard(message, **kwargs):
        if message.get("session_id") == sid:
            dropped.append(message["type"])

    async def submit(text="fixture append order"):
        return await submit_client_message(manager, sid, text, [], "same-input", wiki_mode=None)

    monkeypatch.setattr(manager, "_broadcast", discard)
    first, duplicate = await asyncio.gather(submit(), submit())
    assert first["accepted"] and duplicate["accepted"]
    rid = first["request_id"]
    assert duplicate["request_id"] == rid
    await wait_dispatch_idle(manager, sid)
    orders = work / "orders.jsonl"
    order, = orders.read_text().splitlines()
    entry = json.loads(order)
    assert entry["order"] == "book"
    stored = await db.read_session_result(sid, rid)
    assert stored.missing is None and stored.input_request_id == stored.request_id == rid
    assert stored.outcome.status == "success" and stored.outcome.recording_integrity == "complete"
    assert stored.reply_text() == expected

    # A compatible Claude host can stay idle until explicitly retired.
    await manager.stop_all_held_processes()
    assert not group_exists(entry["pgid"])
    assert (await submit("Different order"))["code"] == "submission_conflict"
    assert (await submit())["request_id"] == rid
    await wait_dispatch_idle(manager, sid)
    status = await submission_status(manager, sid, "same-input")
    assert status["request_id"] == rid and status["execution"]["state"] == "done"
    assert stored == await db.read_session_result(sid, rid)
    terminal, = [row for row in await db.load_messages(sid) if row["type"] == "result"]
    assert terminal["content"]["request_id"] == rid
    assert dropped.count("result") == 1 and "assistant_text" in dropped
    assert orders.read_text().splitlines() == [order]


async def test_codex_lost_broadcast(native_runtime, tmp_path, monkeypatch):
    manager, db, session, _, starts, events = native_runtime
    await verify_request(manager, db, session.id, tmp_path, monkeypatch, "Native answer")
    assert len(starts) == len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 1
    assert not events


async def test_claude_lost_broadcast(claude_runtime, tmp_path, monkeypatch):
    manager, db, session, starts, events = claude_runtime
    await verify_request(manager, db, session.id, tmp_path, monkeypatch, "Native answer")
    assert len(starts) == len((tmp_path / "claude-inputs.jsonl").read_text().splitlines()) == 1
    assert not events


async def test_agy_lost_broadcast(acp_installation, monkeypatch):
    boot, db, work, agent = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, _):
        sid = await _conversation(client, work, agent)
        await verify_request(managers[0], db, sid, work, monkeypatch, "Order saved")
    assert sum(frame.get("method") == "session/prompt" for frame in _wire(work)) == 1
