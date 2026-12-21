"""Public root text while the ACP peer and history reader advance independently."""

import asyncio
import json

import pytest
from websockets.asyncio.client import connect

from server.browser_messages import EVENT_BYTES, event_view, message_view
from server.models import MessageContent
from server.sessions import turns
from tests.agy_acp_support import _conversation, _events, _send, _turn
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


async def test_root_commit_blocks_publication_of_next_acp_block(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    saving, release = asyncio.Event(), asyncio.Event()
    append = db.append_message

    async def delayed_append(*args, **kwargs):
        if kwargs.get("content") == "First block. ":
            saving.set()
            await release.wait()
        return await append(*args, **kwargs)

    monkeypatch.setattr(db, "append_message", delayed_append)
    async with boot(mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}?view=browser"
        await _send(socket, sid, "pending", "fixture pending root commit")
        try:
            first = (await _events(socket, lambda e: e["type"] == "assistant_delta"))[-1]
            (work / "release-root").touch()
            async with asyncio.timeout(5):
                await saving.wait()
                while not (work / "second-emitted").exists():
                    await asyncio.sleep(.01)
            during = (await client.get(url)).json()
        finally:
            release.set()
            (work / "finish-root").touch()
        events = await _events(socket, lambda e: e["type"] == "result" and e.get("terminal"))
        text = [e for e in events if e["type"] in ("assistant_delta", "assistant_text")]
        assert [(e["type"], e["content"]) for e in text] == [
            ("assistant_text", "First block. "), ("assistant_delta", "Second block. "), ("assistant_text", "Second block. "),
        ]
        assert not any(row["role"] == "assistant" for row in during["messages"])
        assert during["root_text_preview"]["content"] == first["content"] == "First block. "
        assert first["root_text"] == during["root_text_preview"]["root_text"] == text[0]["root_text"]
        assert text[1]["root_text"]["block_seq"] == text[0]["root_text"]["block_seq"] + 1
        after = (await client.get(url)).json()
        assert after["root_text_preview"] is None
        assert [row["content"] for row in after["messages"] if row["role"] == "assistant" and row["type"] == "text"] == [
            "First block. ", "Second block. ",
        ]


@pytest.mark.parametrize(("original", "live_chars", "row_chars"), [
    ('"' * 20_000, 16_381, 12_285),
    ("中" * 12_000, 10_921, 8_190),
    ("🎋" * 10_000, 8_190, 6_142),
    ("…" * 8_192, 8_192, 8_190),
    ("Natural…", 8, 8),
], ids=["quotes", "chinese", "emoji", "ellipsis-at-cut", "natural-ellipsis"])
async def test_one_root_block_across_browser_projections(acp_installation, monkeypatch, original, live_chars, row_chars):
    # Force one coalesced delta, independently of the ACP reader's chunk sizes.
    monkeypatch.setattr(turns, "_DELTA_FLUSH_SECONDS", float("inf"))
    boot, db, work, agent_id = acp_installation
    (work / "root-projection").write_text(original)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "projection", "fixture root projection")
        delta, = [e for e in frames if e["type"] == "assistant_delta"]
        saved, = [e for e in frames if e["type"] == "assistant_text"]
        detail = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
        row, = [r for r in detail["messages"] if r["seq"] == saved["seq"]]
        path = f"/api/sessions/{sid}/messages/{saved['seq']}"
        full = (await client.get(path + "?view=browser")).json()
        assert full["content"] == original
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == original
        for view, chars, budget in ((delta, live_chars, 32768), (saved, row_chars, 24576), (row, row_chars, 24576)):
            clipped = chars < len(original)
            assert view["content"] == original[:chars] + ("…" if clipped else "")
            assert len(json.dumps(view["content"], ensure_ascii=False).encode()) <= budget
            if view is not delta and clipped:
                assert view["body_state"] == "preview" and view["detail_ref"] == path
            assert view["root_text"] == {
                "request_id": delta["request_id"], "attempt_id": delta["attempt_id"],
                "block_seq": 0, "start": 0, "end": len(original.encode()),
                "prefix_bytes": len(original[:chars].encode()), "truncated": clipped,
            }
        for message in (saved, row, full):
            assert message["tool_input"]["root_block_seq"] == 0
        assert "root_text" not in full
        if original.startswith("🎋"):
            minimal = message_view(sid, MessageContent.model_validate(full), minimal=True)
            assert minimal.content == "🎋" * 126 + "…" and minimal.detail_ref == path
            assert minimal.root_text and minimal.root_text.prefix_bytes == 504 and minimal.root_text.truncated
            assert minimal.tool_input["root_block_seq"] == 0
            dropped = event_view({**delta, "oversized": "X" * EVENT_BYTES})
            assert dropped["type"] == "browser_unavailable" and "root_text" not in dropped
            unavailable = event_view({**saved, "content": original, "oversized": "X" * EVENT_BYTES})
            assert unavailable["type"] == "browser_unavailable" and unavailable["detail_ref"] == path
            assert unavailable["root_text"] == {**saved["root_text"], "prefix_bytes": 0, "truncated": True}


async def test_degraded_root_commit_preserves_identity_without_claiming_delivery(acp_installation):
    boot, _, work, agent_id = acp_installation
    (work / "native-root-id").write_text("R" * (36 * 1024))
    async with boot(mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "oversize", "fixture degraded root")
        try:
            delta = (await _events(socket, lambda e: e["type"] == "assistant_delta"))[-1]
            assert delta["content"] == "Verified 中🎋"
            (work / "release-root").touch()
            frame = (await _events(socket, lambda e: e["type"] == "browser_unavailable" and e.get("seq") is not None))[-1]
            detail = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
            assert detail["root_text_preview"] is None
            row, = [r for r in detail["messages"] if r["seq"] == frame["seq"]]
            assert row["type"] == "notice" and row["identity_unavailable"]
            assert frame["detail_ref"] == row["detail_ref"] == f"/api/sessions/{sid}/messages/{row['seq']}"
            exact = (await client.get(row["detail_ref"] + "?view=browser")).json()
            assert exact["content"] == delta["content"] and exact["tool_input"]["root_block_seq"] == 0
            assert frame["root_text"] == row["root_text"] == {**delta["root_text"], "prefix_bytes": 0, "truncated": True}
        finally:
            (work / "release-root").touch()
            (work / "finish-root").touch()


async def test_repeated_text_has_one_open_slot_and_only_saved_rows_survive_restart(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    monkeypatch.setattr(turns, "_DELTA_FLUSH_SECONDS", 0)
    async with boot(mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "many", "fixture many root blocks")
        try:
            frames = await _events(socket, lambda e: e["type"] == "assistant_delta" and e["content"] == "Still open. ")
            detail = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
            assert detail["root_text_preview"]["root_text"]["block_seq"] == 48
            assert detail["root_text_preview"]["content"] == "Still open. "
            assert detail["root_text_commit"]["block_seq"] == 47
            rows = [row for row in detail["messages"] if row.get("root_text")]
            assert [row["root_text"]["block_seq"] for row in rows] == list(range(48))
            assert [row["seq"] for row in rows] == [e["seq"] for e in frames if e["type"] == "assistant_text"]
            assert all(row["content"] == "Repeated. " for row in rows)
        finally:
            (work / "finish-root").touch()
        await _events(socket, lambda e: e["type"] == "result" and e.get("terminal"))
        history = await db.load_messages(sid)
        assert all("root_text_preview" not in row and "root_text" not in row for row in history)
    async with boot(mcp=False) as (client, _):
        detail = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
        assert detail["root_text_preview"] is None and detail["root_text_commit"] is None
        assert [row["root_text"]["block_seq"] for row in detail["messages"] if row.get("root_text")] == list(range(49))


async def test_pure_deltas_during_history_read_keep_one_capped_prefix(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    monkeypatch.setattr(turns, "_DELTA_FLUSH_SECONDS", 0)
    read = db.load_messages
    reading, release = asyncio.Event(), asyncio.Event()
    reads = 0

    async def paused(*args, **kwargs):
        nonlocal reads
        rows = await read(*args, **kwargs)
        if kwargs.get("newest_first") and kwargs.get("include_terminal_identity"):
            reads += 1
            reading.set()
            await release.wait()
        return rows

    monkeypatch.setattr(db, "load_messages", paused)
    async with boot(mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "continuous", "fixture continuous root")
        events = await _events(socket, lambda e: e["type"] == "assistant_delta")
        pending = asyncio.create_task(client.get(f"/api/sessions/{sid}?view=browser"))
        original = "First. " + "中🎋" * 12_000
        try:
            await asyncio.wait_for(reading.wait(), timeout=3)
            (work / "continue-root").touch()
            events += await _events(socket, lambda e: e.get("root_text", {}).get("end") == 84_007)
            release.set()
            detail = (await pending).json()
            assert reads == 1 and not detail["root_text_recheck"]
            preview = detail["root_text_preview"]
            assert preview["content"] == "First. " + "中🎋" * 9360 + "中…"
            assert preview["root_text"]["prefix_bytes"] == 65_530
            assert preview["root_text"]["end"] == 84_007
            assert len(json.dumps(preview["content"], ensure_ascii=False).encode()) == 65_535
            cursor = 0
            for frame in events:
                if frame["type"] == "assistant_delta":
                    assert frame["root_text"]["start"] == cursor
                    cursor += len(frame["content"].encode())
                    assert frame["root_text"]["end"] == cursor
            assert cursor == len(original.encode())
            assert not any(row["role"] == "assistant" for row in detail["messages"])
        finally:
            release.set()
            (work / "finish-root").touch()
            await pending
        events = await _events(socket, lambda e: e["type"] == "result" and e.get("terminal"))
        assert (await db.read_session_result(sid, events[-1]["request_id"])).reply_text() == original


async def test_committed_row_preempts_open_preview_before_append_returns(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    committed, release = asyncio.Event(), asyncio.Event()
    append = db.append_message

    async def delayed_return(*args, **kwargs):
        result = await append(*args, **kwargs)
        if kwargs.get("content") == "First block. ":
            committed.set()
            await release.wait()
        return result

    monkeypatch.setattr(db, "append_message", delayed_return)
    async with boot(mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "saving", "fixture pending root commit")
        (work / "release-root").touch()
        try:
            await asyncio.wait_for(committed.wait(), timeout=5)
            detail = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
            assert detail["root_text_preview"] is None
            row, = [r for r in detail["messages"] if r["role"] == "assistant"]
            assert row["content"] == "First block. " and row["root_text"]["block_seq"] == 0
        finally:
            release.set()
            (work / "finish-root").touch()
        await _events(socket, lambda e: e["type"] == "result" and e.get("terminal"))


@pytest.mark.parametrize(("browser", "advance_twice"), [
    (True, False), (True, True), (False, False),
], ids=["retired", "recheck", "full"])
async def test_detail_spans_retirement_and_another_attempt(acp_installation, monkeypatch, browser, advance_twice):
    boot, db, work, agent_id = acp_installation
    read = db.load_messages
    pauses = [(asyncio.Event(), asyncio.Event()) for _ in range(2)]
    reads = 0

    async def pause_history(*args, **kwargs):
        nonlocal reads
        rows = await read(*args, **kwargs)
        if kwargs.get("newest_first") and kwargs.get("include_terminal_identity") is browser:
            reads += 1
            if reads <= 2:
                ready, release = pauses[reads - 1]
                ready.set()
                await release.wait()
        return rows

    monkeypatch.setattr(db, "load_messages", pause_history)
    async with boot(mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "first", "fixture pending root commit")
        first = (await _events(socket, lambda e: e["type"] == "assistant_delta"))[-1]
        url = f"/api/sessions/{sid}"
        if not browser:
            assert (await client.get(url + "?view=browser")).json()["root_text_preview"]["root_text"] == first["root_text"]
        pending = asyncio.create_task(client.get(url + ("?view=browser" if browser else "")))
        try:
            await asyncio.wait_for(pauses[0][0].wait(), timeout=3)
            (work / "release-root").touch()
            (work / "finish-root").touch()
            saved = await _events(socket, lambda e: e["type"] == "result" and e.get("terminal"))
            (work / "release-root").unlink()
            (work / "finish-root").unlink()
            await _send(socket, sid, "second", "fixture pending root commit")
            second = (await _events(socket, lambda e: e["type"] == "assistant_delta"))[-1]
            pauses[0][1].set()
            if advance_twice:
                await asyncio.wait_for(pauses[1][0].wait(), timeout=3)
                (work / "release-root").touch()
                await _events(socket, lambda e: e["type"] == "assistant_text")
            pauses[1][1].set()
            detail = (await pending).json()
            if not browser:
                assert reads == 1
                assert not {"root_text_preview", "root_text_commit", "root_text_recheck"}.intersection(detail)
                return
            assert reads == 2
            rows = detail["messages"]
            assert detail["next_message_seq"] == max(r["seq"] for r in rows) + 1
            assert [row["seq"] for row in rows if row.get("root_text")] == [
                e["seq"] for e in saved if e["type"] == "assistant_text"]
            assert detail["root_text_recheck"] is advance_twice
            if advance_twice:
                assert detail["root_text_commit"]["committed_seq"] >= detail["next_message_seq"]
            else:
                assert first["attempt_id"] != second["attempt_id"]
                assert detail["root_text_preview"]["root_text"] == second["root_text"]
        finally:
            for _, release in pauses:
                release.set()
            (work / "release-root").touch()
            (work / "finish-root").touch()
            await pending
        await _events(socket, lambda e: e["type"] == "result" and e.get("terminal"))
