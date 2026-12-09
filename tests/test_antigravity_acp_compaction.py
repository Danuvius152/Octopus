"""ACP compaction admission, persistence and summary continuity."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from websockets.asyncio.client import connect

from server.db.schema import CURRENT_VERSION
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
        assert [patch["mode"] for patch in live] == ["update", "update", "append"]
        assert [patch["summary"][0]["text"] for patch in live[:2]] == ["Last valid summary", "Valid replacement"]
        assert live[-1]["block"]["text"] == " with append."
    async with boot(mcp=False) as (client, _):
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert "Ignored append after malformed replacement" not in response.text
            assert "Valid replacement" in response.text and " with append." in response.text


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


async def test_compaction_summary_resume_gap_blocks_appends_until_replacement(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        (work / "compaction-resume-gap").touch()
        events = await _turn(address, sid, "resume", "Continue")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert [patch["mode"] for patch in live] == ["update", "update", "append"]
        assert [patch["summary"][0]["text"] for patch in live[:2]] == ["Retained resume summary", "Resumed replacement"]
        assert live[-1]["block"]["text"] == " with new suffix"
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert "synthetic-resume-gap-witness" not in response.text
