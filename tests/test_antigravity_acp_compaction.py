"""ACP compaction admission, persistence and summary continuity."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from websockets.asyncio.client import connect

from server.config import settings
from server.db.schema import CURRENT_VERSION
from server.harness import run as run_module
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_resume import AcpResumeInputProof
from server.storage_verification import verify_main
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _conversation,
    _events,
    _send,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


@pytest.mark.parametrize("advertisement", ["advertise-compact", "advertise-compact-before-resume"])
async def test_antigravity_reports_clean_compact_return_without_claiming_effect(acp_installation, advertisement):
    boot, _, work, agent_id = acp_installation
    (work / advertisement).touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/sessions/{sid}/submissions"
        async with connect(address) as socket:
            await _send(socket, sid, "seed-context", "fixture context usage")
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert events[-1]["content"]["operation"] == "message"
            assert events[-1]["content"]["status"] == "success"
            assert any(event.get("content") == "Ordinary model reply" for event in events)
            assert not any((event.get("context_state") or {}).get("sample") for event in events)
            detail = (await client.get(f"/api/sessions/{sid}")).json()
            assert detail["claude_session_id"] == NATIVE_SESSION
            assert detail["can_compact"] is True and detail["compact_unavailable_reason"] is None
            assert detail["can_observe_context"] is False and detail["context_state"] is None

            operation = {"expected_backend": BACKEND, "operation": {"kind": "compact"}}
            http = await client.post(endpoint, json={**operation, "client_request_id": "compact-http"})
            assert http.status_code == 200, http.text
            assert http.json()["accepted"] is True
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            outcome = frames[-1]["content"]
            assert outcome["operation"] == "compact"
            assert outcome["status"] == "failed" and outcome["code"] == "compact_unconfirmed"
            assert outcome["compact"]["effect"] == "unknown" and outcome["compact"]["request_returned"] is True
            assert not outcome["compact"].get("command_completed")
            assert outcome.get("final_answer") is None
            assert not any((event.get("context_state") or {}).get("sample") for event in frames)
            assert (await client.get(f"{endpoint}/compact-http")).json()["outcome"] == outcome
    async with boot() as (client, address):
        history = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        persisted, = [row["content"] for row in history if row["type"] == "result"
                      and row["content"]["operation"] == "compact"]
        assert persisted == outcome
        export = (await client.get(f"/api/sessions/{sid}/message-export")).json()["messages"]
        assert any(row["type"] == "result" and row["content"] == outcome for row in export)
        later = await _turn(address, sid, "next", "fixture tools")
        assert later[-1]["content"]["status"] == "success"
        assert not any(event.get("code") == "resume_tools_restricted" for event in later)
    wire = _wire(work)
    assert [frame["prompt"] for frame in wire if "prompt" in frame] == [
        "fixture context usage", "/compact", "fixture tools",
    ]
    assert [frame["mcp"] for frame in wire if frame.get("accepted") and "mcp" in frame] == ["current tool"]
    params, = [frame["compact_params"] for frame in wire if "compact_params" in frame]
    assert params == {"sessionId": NATIVE_SESSION, "prompt": [{"type": "text", "text": "/compact"}]}
    assert not any(frame.get("method") == "session/compact" for frame in wire)


async def test_antigravity_persists_compaction_timeline_without_attributing_automatic_completion(acp_installation):
    boot, _, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "first", "fixture compaction observations")
        assert first[-1]["content"]["status"] == "success"
        ordinary, = [event for event in first if event["type"] == "assistant_text"
                     and event["content"] == "Ordinary reply after compaction"]
        initial = [event for event in first if event["type"] == "native_compaction"]
        assert [event["content"] for event in initial if event["content"]["compaction_id"] != "redacted"] == [
            {"compaction_id": "single", "during_resume": False, "mode": "update", "status": "completed"},
            {"compaction_id": "stream", "during_resume": False, "mode": "append",
             "block": {"type": "text", "text": "First "}},
            {"compaction_id": "stream", "during_resume": False, "mode": "update", "status": "in_progress"},
            {"compaction_id": "stream", "during_resume": False, "mode": "append",
             "block": {"type": "text", "text": "tail"}},
            {"compaction_id": "stream", "during_resume": False, "mode": "update", "status": "in_progress",
             "summary": [{"type": "text", "text": "Replacement"}]},
            {"compaction_id": "stream", "during_resume": False, "mode": "append",
             "block": {"type": "text", "text": " more."}},
            {"compaction_id": "stream", "during_resume": False, "mode": "update", "status": "cancelled",
             "summary": None},
        ]
        redacted = [event for event in initial if event["content"]["compaction_id"] == "redacted"]
        assert redacted[0]["seq"] < ordinary["seq"]
        summary = "".join(event["content"]["block"]["text"] for event in redacted)
        assert "synthetic-private-chunk-witness" not in str(first)
        assert "[redacted]" in summary and "Summary tail" in summary
        (work / "replay-public-compaction").touch()
        (work / "compact-prompt-result").write_text("automatic")
        async with connect(address) as socket:
            submitted = await client.post(f"/api/sessions/{sid}/submissions", json={
                "expected_backend": BACKEND, "client_request_id": "compact", "operation": {"kind": "compact"},
            })
            assert submitted.json()["accepted"] is True
            later = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        observations = [event for event in later if event["type"] == "native_compaction"]
        assert [event["content"] for event in observations] == [
            {"compaction_id": "stream", "during_resume": True, "mode": "update", "status": "cancelled",
             "summary": [{"type": "text", "text": "Replay replacement"}]},
            {"compaction_id": "automatic", "during_resume": False, "mode": "update", "status": "completed"},
        ]
        outcome = later[-1]["content"]
        assert outcome["code"] == "compact_unconfirmed"
        assert outcome["compact"]["effect"] == "unknown" and outcome["compact"]["request_returned"] is True
        assert not outcome["compact"].get("command_completed") and outcome.get("final_answer") is None
    expected = [(event["seq"], event["content"]) for event in initial + observations]
    async with boot(mcp=False) as (client, _):
        for endpoint in ("?view=browser", "/message-export"):
            reply = await client.get(f"/api/sessions/{sid}{endpoint}")
            assert reply.status_code == 200, reply.text
            saved = [row for row in reply.json()["messages"] if row["type"] == "native_compaction"]
            assert [(row["seq"], row["content"]) for row in saved] == expected
            assert all(row["runtime_metadata"]["record"]["source"]["session_id"] == NATIVE_SESSION for row in saved)
        raw = await client.get(f"/api/sessions/{sid}/transcript-export")
        assert raw.status_code == 200 and "Replay replacement" in raw.text
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        rows = exported.json()["messages"]
        original = next(row for row in rows if row["type"] == "native_compaction")
        large_body = {**original["content"], "summary": [{"type": "text", "text": "S" * (25 * 1024)}]}
        large = {**original, "seq": max(row["seq"] for row in rows) + 1, "content": large_body}
        copied = await client.post("/api/sessions/import", json={
            "name": "Compaction observations", "working_dir": str(work), "backend": BACKEND, "agent_id": agent_id,
            "typed_transcript": True, "messages": [*rows, large],
        })
        assert copied.status_code == 201, copied.text
        copied_endpoint = f"/api/sessions/{copied.json()['id']}"
        copied_page = await client.get(f"{copied_endpoint}/message-export")
        assert copied_page.status_code == 200, copied_page.text
        saved = [row["content"] for row in copied_page.json()["messages"] if row["type"] == "native_compaction"]
        assert saved == [*[content for _, content in expected], large_body]
        browser = await client.get(copied_endpoint, params={"view": "browser"})
        preview, = [row for row in browser.json()["messages"] if row["type"] == "native_compaction"
                    and row["body_state"] == "preview"]
        full = await client.get(preview["detail_ref"], params={"view": "browser"})
        assert full.status_code == 200 and full.json()["content"] == large_body
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("advertisement", ["none", "withdrawn", "other-session"])
async def test_antigravity_compact_without_current_root_advertisement_is_unwritten(acp_installation, advertisement):
    boot, _, work, agent_id = acp_installation
    if advertisement == "withdrawn":
        (work / "advertise-compact").touch()
        (work / "withdraw-compact").touch()
    elif advertisement == "other-session":
        (work / "advertise-child-compact").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        endpoint = f"/api/sessions/{sid}/submissions"
        async with connect(address) as socket:
            await socket.send(json.dumps({"type": "send_message", "session_id": sid, "client_request_id": "compact-ws",
                                          "expected_backend": BACKEND, "operation": {"kind": "compact"}}))
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        outcome = events[-1]["content"]
        assert outcome["operation"] == "compact" and outcome["status"] == "failed"
        assert outcome["compact"]["effect"] == "not_applied"
        assert "request_returned" not in outcome["compact"]
        assert "did not advertise /compact" in outcome["message"]
        assert (await client.get(f"{endpoint}/compact-ws")).json()["outcome"] == outcome
    wire = _wire(work)
    assert [frame["prompt"] for frame in wire if "prompt" in frame] == ["Hello"]
    assert [frame["method"] for frame in wire if frame.get("method") == "session/resume"] == ["session/resume"]


async def test_invalid_compact_advertisement_revokes_eligibility_at_final_write(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    (work / "refresh-compact-advertisement").touch()
    invalid = asyncio.Event()
    receive, record = AntigravityDriver.receive_frame, db.record_native_input

    def receive_refresh(driver, io, frame, **kwargs):
        result = receive(driver, io, frame, **kwargs)
        if frame.get("params", {}).get("update", {}).get("availableCommands") == [{"name": "another"}, {}]:
            invalid.set()
        return result

    async def publish_refresh(session, request, evidence, **kwargs):
        await record(session, request, evidence, **kwargs)
        if evidence.kind == "compact" and evidence.state == "unknown" and not invalid.is_set():
            (work / "invalid-compact-refresh").touch()
            await asyncio.wait_for(invalid.wait(), 3)

    monkeypatch.setattr(AntigravityDriver, "receive_frame", receive_refresh)
    monkeypatch.setattr(db, "record_native_input", publish_refresh)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "first", "Hello")
        async with connect(address) as socket:
            await socket.send(json.dumps({"type": "send_message", "session_id": sid, "client_request_id": "compact",
                                          "expected_backend": BACKEND, "operation": {"kind": "compact"}}))
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert invalid.is_set()
        outcome = events[-1]["content"]
        assert outcome["compact"]["effect"] == "not_applied"
        assert "did not advertise /compact" in outcome["message"]
    assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello"]


@pytest.mark.parametrize("native_result", ["eof", "cancelled", "error", "unexpected-tool", "orphan-tool-update", "permission-only"])
async def test_antigravity_compact_keeps_written_command_uncertain_after_native_failure(acp_installation, native_result):
    boot, db, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    (work / "compact-prompt-result").write_text(native_result)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        async with connect(address) as socket:
            response = await client.post(f"/api/sessions/{sid}/submissions", json={
                "expected_backend": BACKEND, "client_request_id": "compact", "operation": {"kind": "compact"},
            })
            assert response.json()["accepted"] is True
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        outcome = events[-1]["content"]
        assert outcome["operation"] == "compact"
        assert outcome["status"] == ("interrupted" if native_result == "cancelled" else "failed")
        assert outcome["compact"]["effect"] == "unknown"
        if native_result in {"unexpected-tool", "orphan-tool-update", "permission-only"}:
            assert outcome["compact"]["request_returned"] is True
            assert "tool activity" in outcome["compact"]["reason"]
            assert any(event["type"] == "tool_use" for event in events) == (native_result == "unexpected-tool")
            if native_result == "orphan-tool-update":
                terminal = next(row for row in await db.load_messages(sid)
                                if row["type"] == "result" and row["content"].get("request_id") == events[-1]["request_id"])
                exit_proof = terminal["tool_input"]["acp_resume_exit"]
                assert exit_proof["observations_complete"] is False and exit_proof["effects_settled"] is False
        else:
            assert "request_returned" not in outcome["compact"]
            assert outcome["native_status"] != "completed"
        later = await _turn(address, sid, "later", "fixture old tools")
        assert any(event.get("code") == "resume_tools_restricted" for event in later) == (native_result != "permission-only")
    assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello", "/compact", "fixture old tools"]
    if native_result == "permission-only":
        assert any(frame.get("compact_permission") == {"outcome": {"outcome": "cancelled"}} for frame in _wire(work))


async def test_compact_return_with_failed_ack_is_readable_and_keeps_resume_risk(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    record = db.record_native_input
    failed = False

    async def fail_compact_ack(session, request, evidence, **kwargs):
        nonlocal failed
        if evidence.kind == "compact" and evidence.state == "accepted":
            failed = True
            raise RuntimeError("Fixture lost the compact ACK write")
        await record(session, request, evidence, **kwargs)

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        monkeypatch.setattr(db, "record_native_input", fail_compact_ack)
        submit = f"/api/sessions/{sid}/submissions"
        async with connect(address) as socket:
            admitted = await client.post(submit, json={
                "expected_backend": BACKEND, "client_request_id": "compact", "operation": {"kind": "compact"},
            })
            assert admitted.json()["accepted"] is True
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert failed
        outcome = terminal["content"]
        assert outcome["recording_integrity"] == "incomplete"
        assert outcome["compact"]["effect"] == "unknown" and "request_returned" not in outcome["compact"]
        assert (await client.get(f"{submit}/compact")).json()["outcome"] == outcome
        proof = (await db.get_client_submission(sid, "compact"))["native_inputs"][0]
        assert (proof["state"], proof["stop_reason"]) == ("unknown", None)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
        for suffix in ("?view=browser", "/message-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert any(row["type"] == "result" and row["content"] == outcome for row in response.json()["messages"])
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        assert verify_main(backup) == CURRENT_VERSION


async def test_compaction_summary_redaction_survives_replacements_and_gaps(acp_installation):
    boot, _, work, agent_id = acp_installation
    hidden = ("synthetic-replacement-witness", "synthetic-gap-witness", "Cannot append across an uncollected replacement")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "redaction", "fixture compaction redaction gaps")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert not any(value in json.dumps(live) for value in hidden)
        assert live[0]["summary"] == [{"type": "text", "text": "[redacted]"}]
        assert any(patch.get("block", {}).get("text", "").endswith("Visible suffix") for patch in live)
        assert live[-4]["block"]["type"] == "summary_gap"
        assert live[-3] == {"compaction_id": "redaction", "during_resume": False, "mode": "update",
                            "status": "completed", "summary": None, "summary_incomplete": True}
        assert live[-2]["status"] == "completed" and "meta" not in live[-2]
        assert live[-2]["summary"] == [{"type": "text", "text": "Safe replacement"}]
        assert live[-1]["block"] == {"type": "text", "text": " and append."}
    async with boot(mcp=False) as (client, _):
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert not any(value in response.text for value in hidden)
            assert "Safe replacement" in response.text and "summary_incomplete" in response.text


@pytest.mark.parametrize("status", ["missing", "non-string"])
async def test_compaction_summary_invalid_status_on_replacement_breaks_continuity(acp_installation, status):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "malformed", f"fixture compaction malformed replacement {status}")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert [patch["mode"] for patch in live] == ["update", "append", "update", "append"]
        assert live[1]["block"]["type"] == "summary_gap"
        assert [patch["summary"][0]["text"] for patch in live[::2]] == ["Last valid summary", "Valid replacement"]
        assert live[-1]["block"]["text"] == " with append."
    async with boot(mcp=False) as (client, _):
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert "Ignored append after malformed replacement" not in response.text
            assert "Valid replacement" in response.text and " with append." in response.text


async def test_compaction_summary_keeps_ordinary_tail_at_prompt_completion(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr(settings, "auth_token", "auth late-literal-witness")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "ordinary", "fixture compaction ordinary tail")
        assert events[-1]["content"]["status"] == "success"
        live = [(event["seq"], event["content"]) for event in events if event["type"] == "native_compaction"]

        def summary(name):
            return "".join(p["block"]["text"] for _, p in live if p["compaction_id"] == name)

        assert summary("ordinary") == "Count each token"
        assert summary("padded") == "Count each token "
        assert summary("assigned") == "Count each [redacted]\nVisible."
        assert summary("literal") == summary("late") == "Value: [redacted]\nVisible."
        assert summary("unresolved") == "Value: [redacted]"
        assert all(f"late-{name}-witness" not in str(events) for name in ("assigned", "literal", "close"))
    async with boot(mcp=False) as (client, _):
        history = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert [(row["seq"], row["content"]) for row in history if row["type"] == "native_compaction"] == live


@pytest.mark.parametrize("close", ["missing", "confirmed", "unsupported"])
async def test_compaction_summary_sealed_tail_requires_closure_and_public_text(acp_installation, close):
    boot, _, work, agent_id = acp_installation
    if close == "missing":
        (work / "eof-before-close").touch()
    elif close == "unsupported":
        (work / "no-close-capability").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "tails", "fixture compaction sealed tails")
        assert events[-1]["content"]["native_stop_reason"] == "end_turn"
        assert any(frame.get("method") == "session/close" for frame in _wire(work)) == (close != "unsupported")
        assert not (work / "eof-before-close").exists()
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        chunks = {p["compaction_id"]: p["block"]["text"] for p in live if p["mode"] == "append"}
        assert chunks["public"] == ("Count each [redacted]" if close == "missing" else "Count each token")
        snapshot, = [p for p in live if p["compaction_id"] == "snapshot"]
        assert "".join(block["text"] for block in snapshot["summary"]) == "End [redacted]"
        assert chunks["chunk"] == "End [redacted]"
        prefix = (work / "fixture-prefix").read_text()
        assert prefix[:12] not in str(events) and prefix[12:] not in str(events)
    async with boot(mcp=False) as (client, _):
        saved = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert [row["content"] for row in saved if row["type"] == "native_compaction"] == live
        assert prefix[:12] not in str(saved) and prefix[12:] not in str(saved)


@pytest.mark.parametrize("fault", ["truncated", "freeze", "after-close", "refused"])
async def test_compaction_summary_incomplete_retirement_masks_even_after_success(acp_installation, monkeypatch, fault):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr(settings, "auth_token", "private-prefix-synthetic-rest")
    if fault == "freeze":
        read = run_module.HarnessRun._read_stdout_line
        cancelled = asyncio.Event()

        async def hold_eof(run, stdout):
            data = await read(run, stdout)
            if not data:
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return data

        monkeypatch.setattr(run_module.HarnessRun, "_read_stdout_line", hold_eof)
        monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .1)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "damaged", f"fixture compaction damaged {fault}")
        if fault == "freeze":
            assert cancelled.is_set()
        assert any(frame.get("method") == "session/close" for frame in _wire(work))
        assert events[-1]["content"]["native_stop_reason"] == "end_turn"
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert [(patch["compaction_id"], patch["block"]["text"]) for patch in live if patch["block"]["text"]] == [
            ("damaged", "Pending [redacted]"), ("public", "Count each [redacted]"),
        ]
        assert "private-prefix" not in str(events)
    async with boot(mcp=False) as (client, _):
        saved = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert [row["content"] for row in saved if row["type"] == "native_compaction"] == live
        assert "private-prefix" not in str(saved)


@pytest.mark.parametrize("pressure", ["full", "full with gaps"])
async def test_compaction_summary_full_capacity_marks_each_lost_continuation_once(acp_installation, pressure):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "capacity", f"fixture compaction {pressure}")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        *full, incomplete = [p for p in live if p["compaction_id"] == "full"]
        assert incomplete["summary"] is None and incomplete["summary_incomplete"] is True
        assert [p["mode"] for p in full] == ["update", "append", "update"] * 3
        assert [p["summary"][0]["text"] for p in full[::3]] == ["First snapshot.", "Replacement.", "After gap."]
        assert [p["block"]["type"] for p in full[1::3]] == ["summary_gap"] * 3
        assert all("summary" not in p for p in full[2::3])
        assert [p["block"]["text"] for p in live if p["compaction_id"] == "active-0"] == ["Visible.", " Still here."]
        assert "rejected-full-witness" not in str(events)
    async with boot(mcp=False) as (client, _):
        base = f"/api/sessions/{sid}"
        page = (await client.get(base, params={"view": "browser"})).json()
        saved = page["messages"]
        while page["has_more_messages"]:
            cursor = page["oldest_loaded_seq"]
            page = (await client.get(f"{base}/messages", params={"view": "browser", "before_seq": cursor})).json()
            assert page["oldest_loaded_seq"] < cursor
            saved = page["messages"] + saved
        assert [row["content"] for row in saved if row["type"] == "native_compaction"] == live
        assert "rejected-full-witness" not in str(saved)


async def test_compaction_summary_status_notices_do_not_exhaust_text_capacity(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "notices", "fixture compaction many statuses")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert [patch["block"]["text"] for patch in live if patch["mode"] == "append"] == ["New summary."]
        assert sum(patch["mode"] == "update" for patch in live) == 80


async def test_compaction_summary_literal_inside_label_resolves_before_append(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr(settings, "auth_token", "ken-synthetic")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "overlap", "fixture compaction overlaps")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        unresolved, = [p for p in live if p["compaction_id"] == "unresolved"]
        assert "".join(b["text"] for b in unresolved["summary"]) == "Check [redacted]"
        for name in ("public", "secret", "status"):
            patches = [p for p in live if p["compaction_id"] == name]
            assert [p["status"] for p in patches[:-1]] == (["completed", "failed"] if name == "status" else ["completed"])
            joined = "".join(block["text"] for block in patches[0]["summary"])
            if name == "public":
                assert joined == "Check token"
            else:
                assert "ken" not in joined and "[redacted]" in joined
            assert patches[-1]["block"]["text"] == " safely."
    async with boot(mcp=False) as (client, _):
        saved = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert [row["content"] for row in saved if row["type"] == "native_compaction"] == live


async def test_compaction_summary_atomic_snapshots_preserve_words_and_mask_split_secrets(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr(settings, "auth_token", "d-synthetic")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "snapshots", "fixture compaction snapshots")
        assert events[-1]["content"]["status"] == "success"
        patches = [event["content"] for event in events if event["type"] == "native_compaction"]
        snapshots = {patch["compaction_id"]: patch["summary"] for patch in patches if patch["mode"] == "update"}
        for word in ("token", "auth", "id"):
            assert snapshots[word][0]["text"] == f"Check {word}"
        assert "".join(block["text"] for block in snapshots["across"]) == "[redacted]\nEnd [redacted]"
        assert [p["block"]["text"] for p in patches if p["mode"] == "append"] == [" public.", "\nNext."]
        assert [p["mode"] for p in patches if p["compaction_id"] == "across"] == ["update", "append"]
        saved = (await client.get(f"/api/sessions/{sid}/message-export")).json()["messages"]
        assert [row["content"] for row in saved if row["type"] == "native_compaction"] == patches
        for secret in ((work / "fixture-prefix").read_text(), "private-snapshot-witness", "late-private-witness"):
            assert secret not in str(events) and secret not in str(saved)


async def test_compaction_summary_success_does_not_complete_interrupted_streams(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "statuses", "fixture compaction dispositions")
        assert events[-1]["content"]["status"] == "success"
        tails = [event["content"] for event in events if event["type"] == "native_compaction"
                 and event["content"].get("block", {}).get("text")]
        assert [(patch["compaction_id"], patch["block"]["text"]) for patch in tails] == [
            ("failed", "Check the [redacted]"), ("cancelled", "Check the [redacted]"), ("completed", "Check the id"),
        ]


@pytest.mark.parametrize("ending", ["stop", "cancelled", "eof"])
async def test_compaction_summary_status_precedes_interrupted_tail(acp_installation, ending):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "pending", f"fixture compaction buffered {ending}")
        first = await _events(socket, lambda event: event["type"] == "assistant_delta")
        status = {"mode": "update", "compaction_id": "pending", "during_resume": False, "status": "in_progress"}
        assert status in [event["content"] for event in first if event["type"] == "native_compaction"]
        if ending == "stop":
            history = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
            assert status in [row["content"] for row in history if row["type"] == "native_compaction"]
            assert await managers[0].interrupt(sid)
        rest = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert rest[-1]["content"]["status"] == ("failed" if ending == "eof" else "interrupted")
        if ending == "cancelled":
            # Cancellation settles the turn without proving delivery of the opening.
            saved, = [row["content"] for row in await db.load_messages(sid) if row["type"] == "result"]
            assert saved["status"] == saved["native_status"] == "interrupted"
            assert not any(saved["recovery"].values())
            proof, = (await db.get_client_submission(sid, "pending"))["native_inputs"]
            assert (proof["state"], proof["stop_reason"]) == ("unknown", "cancelled")
            assert (await db.read_session_result(sid, rest[-1]["request_id"])).missing == "input_unconfirmed"
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture compaction buffered cancelled"]
        patches = [event["content"] for event in first + rest if event["type"] == "native_compaction"]
        assert patches.count(status) == 1
        assert patches[-1]["block"]["text"] == "Pending [redacted]"


async def test_compaction_summary_retirement_keeps_replacement_before_buffered_tail(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "closing-compaction", "fixture native command compaction close")
        assert events[-1]["content"]["status"] == "success"
        live = [(event["seq"], event["content"]) for event in events if event["type"] == "native_compaction"]
        assert [patch for _, patch in live] == [
            {"compaction_id": "closing", "during_resume": False, "mode": "update", "status": "completed",
             "summary": [{"type": "text", "text": "Replacement while closing"}]},
            {"compaction_id": "closing", "during_resume": False, "mode": "append",
             "block": {"type": "text", "text": " with final tail [redacted]"}},
        ]
        assert live[0][0] < live[1][0]
    async with boot(mcp=False) as (client, _):
        response = await client.get(f"/api/sessions/{sid}?view=browser")
        assert response.status_code == 200, response.text
        rows = [row for row in response.json()["messages"] if row["type"] == "native_compaction"]
        assert [(row["seq"], row["content"]) for row in rows] == live


@pytest.mark.parametrize("status", ["cancelled", "failed"])
async def test_compaction_summary_resume_preserves_interruption_over_budget(acp_installation, status):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "first", "Hello")
        (work / "compaction-resume-interruption").write_text(status)
        events = await _turn(address, sid, "resume", "fixture compaction more status")
        assert events[-1]["content"]["status"] == "success"
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        tails = {p["compaction_id"]: p["block"]["text"] for p in live if p["mode"] == "append"}
        assert tails == {"stopped": "Check [redacted]", "independent": "Check auth"}
        assert [p for p in live if p["mode"] == "update"] == [
            {"mode": "update", "compaction_id": "stopped", "during_resume": True, "status": status},
            {"mode": "update", "compaction_id": "stopped", "during_resume": False, "status": "in_progress"},
        ]
    async with boot(mcp=False) as (client, _):
        saved = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert [row["content"] for row in saved if row["type"] == "native_compaction"] == live


@pytest.mark.parametrize("fault", ["missing-status", "invalid-body"])
async def test_compaction_summary_resume_loss_marks_each_prefix_only_once(acp_installation, fault):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "first", "Hello")
        (work / "compaction-resume-invalid").write_text(fault)
        events = await _turn(address, sid, "resume", "fixture compaction after invalid replay")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        old = [p for p in live if p["compaction_id"] == "old"]
        restored = [p for p in live if p["compaction_id"] == "restored"]
        assert [p["during_resume"] for p in old] == [True, False, False, False]
        assert [p["during_resume"] for p in restored] == [True, True, True]
        for patches in (old, restored):
            if fault == "missing-status":
                assert patches[0]["block"]["type"] == "summary_gap"
            else:
                assert patches[0]["summary"] is None and patches[0]["summary_incomplete"] is True
            assert patches[-1]["block"]["type"] == "summary_gap"
        assert restored[1]["summary"][0]["text"] == "Restored during resume."
        assert old[1]["summary"][0]["text"] == "Fresh."
        assert old[2]["block"]["text"] == " More."
        assert "rejected-resume-witness" not in str(events) and "rejected-live-witness" not in str(events)
    async with boot(mcp=False) as (client, _):
        saved = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert [row["content"] for row in saved if row["type"] == "native_compaction"] == live


async def test_compaction_summary_resume_gap_overflow_requires_new_evidence(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "first", "Hello")
        (work / "compaction-resume-gap").write_text("overflow")
        events = await _turn(address, sid, "overflow", "fixture compaction gap overflow")
        assert "untracked-private-witness" not in str(events)
        for name in ("lost-0", "lost-63"):
            patches = [event["content"] for event in events if event["type"] == "native_compaction"
                       and event["content"]["compaction_id"] == name]
            assert [p["mode"] for p in patches[-2:]] == ["update", "append"]
            assert patches[-2]["summary"][0]["text"] == "Recovered."
            assert patches[-1]["block"]["text"] == " safely."


@pytest.mark.parametrize("gap_kind", ["identified", "missing", "missing-small", "missing-after-status"])
async def test_compaction_summary_resume_gap_blocks_appends_until_replacement(acp_installation, gap_kind):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        (work / "compaction-resume-gap").write_text(gap_kind)
        events = await _turn(address, sid, "resume", "fixture compaction after gap")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        fresh = [patch for patch in live if patch["compaction_id"] == "new"]
        assert [patch["block"]["text"] for patch in fresh] == ["New ", "summary."]
        assert all(not patch["during_resume"] for patch in fresh)
        old = [patch for patch in live if patch["compaction_id"] == "resume-gap"]
        assert [patch["mode"] for patch in old] == ["update", "append", "update", "update", "append"]
        assert old[0]["summary"][0]["text"] == "Retained resume summary"
        assert old[1]["during_resume"] and old[1]["block"]["type"] == "summary_gap"
        assert old[2]["status"] == "completed" and "summary" not in old[2]
        assert old[3]["summary"][0]["text"] == "Resumed replacement"
        assert old[4]["block"]["text"] == " with new suffix"
        other = [patch for patch in live if patch["compaction_id"] == "other"]
        assert len(other) == 2
        if gap_kind.startswith("missing"):
            assert other[1]["block"]["type"] == "summary_gap"
        else:
            assert other[1]["block"]["text"] == "Other suffix."
        assert "synthetic-resume-gap-witness" not in str(events)
    async with boot(mcp=False) as (client, _):
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert "synthetic-resume-gap-witness" not in response.text
            if suffix != "/transcript-export":
                assert [row["content"] for row in response.json()["messages"] if row["type"] == "native_compaction"] == live
