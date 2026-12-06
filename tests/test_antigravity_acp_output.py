"""ACP output recording, compaction, saved presentation and process retirement."""

import asyncio
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server.config import settings
from server.db.schema import CURRENT_VERSION
from server.harness import (
    RunConfig,
    antigravity_acp,
    get_harness,
)
from server.harness import run as run_module
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.events import HarnessDeadlineExceeded
from server.harness.run import HarnessRun
from server.process_groups import group_exists
from server.session_results import LiveReply
from server.sessions import owner_runtime
from server.sessions.runtime_types import SessionOwnerUnavailable
from server.showme_ai import resolve_showme_reference
from server.storage_verification import verify_main
from tests.accounts import create_account
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _conversation,
    _events,
    _rewind_at_latest_user,
    _send,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_deadline_clock as acp_deadline_clock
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
    async with boot() as (client, address):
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
    async with boot() as (client, _):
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
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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

    async with boot() as (client, address):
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
    async with boot() as (client, address):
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
    async with boot() as (client, _):
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert not any(value in response.text for value in hidden)
            assert "Safe replacement" in response.text and "summary_incomplete" in response.text


@pytest.mark.parametrize("status", ["missing", "non-string"])
async def test_compaction_summary_invalid_status_on_replacement_breaks_continuity(acp_installation, status):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "malformed", f"fixture compaction malformed replacement {status}")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert [patch["mode"] for patch in live] == ["update", "update", "append"]
        assert [patch["summary"][0]["text"] for patch in live[:2]] == ["Last valid summary", "Valid replacement"]
        assert live[-1]["block"]["text"] == " with append."
    async with boot() as (client, _):
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert "Ignored append after malformed replacement" not in response.text
            assert "Valid replacement" in response.text and " with append." in response.text


async def test_compaction_summary_retirement_keeps_replacement_before_buffered_tail(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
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
    async with boot() as (client, _):
        response = await client.get(f"/api/sessions/{sid}?view=browser")
        assert response.status_code == 200, response.text
        rows = [row for row in response.json()["messages"] if row["type"] == "native_compaction"]
        assert [(row["seq"], row["content"]) for row in rows] == live


async def test_compaction_summary_resume_gap_blocks_appends_until_replacement(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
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


async def test_antigravity_session_only_usage_stays_unattributed_across_cold_resume(acp_installation, monkeypatch):
    from server import monitor

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    boot, db, work, agent_id = acp_installation
    (work / "replay-context-usage").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture")
        endpoint = f"/api/sessions/{sid}"
        first = await _turn(address, sid, "first-usage", "fixture replay context usage")
        assert first[-1]["content"]["status"] == "success", first
        detail = (await client.get(endpoint, params={"view": "browser"})).json()
        assert detail["can_observe_context"] is False and detail["context_state"] is None
        saved = await client.patch(endpoint, json={
            "expected_backend": BACKEND, "expected_configuration_version": detail["configuration_version"],
            "model": "fixture-next", "reasoning_effort": "low",
        })
        assert saved.status_code == 200, saved.text

    async with boot() as (client, address):
        resumed = await _turn(address, sid, "resume-usage", "fixture replay context usage")
        assert resumed[-1]["content"]["status"] == "success", resumed
        for frames in (first, resumed):
            assert not any(event["type"] == "context_state" for event in frames)
            stored = await db.read_session_result(sid, frames[-1]["request_id"])
            assert stored.reply_text() == "Ordinary model reply" and stored.cost is None

    calls = _wire(work)
    assert sum(frame.get("method") == "session/resume" for frame in calls) == 1
    assert [frame["model"] for frame in calls if "prompt" in frame] == ["fixture", "fixture-next"]
    session_metrics = [event for event in metrics if event.session_id == sid]
    turns = [event for event in session_metrics if event.kind == "turn"]
    assert len(turns) == 2 and all(event.detail["cost"] is None for event in turns)
    request_ids = {first[-1]["request_id"], resumed[-1]["request_id"]}
    token_fields = {"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "total_tokens", "usage"}
    for event in session_metrics:
        detail = event.detail or {}
        if detail.get("request_id") in request_ids or detail.get("request_id") is None:
            assert not token_fields.intersection(detail), event
    async with boot() as (client, _):
        reloaded = (await client.get(endpoint, params={"view": "browser"})).json()
        assert reloaded["model"] == "fixture-next" and reloaded["claude_session_id"] == NATIVE_SESSION
        assert reloaded["can_observe_context"] is False and reloaded["context_state"] is None


async def test_chat_streams_and_resumes_same_acp_history_after_restart(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "first", "Hello ACP")
        assert first[-1]["content"]["status"] == "success", first
        assert any(event["type"] == "assistant_thinking" and event["content"] == "Visible reasoning" for event in first)
        assert "".join(event["content"] for event in first if event["type"] == "assistant_delta") == "Hello from Antigravity"
        request_id = first[-1]["request_id"]
        live = LiveReply(request_id, backend=BACKEND)
        for event in first:
            live.observe(event)
        assert live.missing is None and live.text() == "Hello from Antigravity"
        refused = await client.post(f"/api/sessions/{sid}/research", json={"question": "Research this"})
        assert refused.status_code == 409
        assert refused.json()["detail"] == "Deep research has no web-search adapter for antigravity-cli"
        assert await db.list_research_jobs_for_session(sid) == []
        assert "research" in (await db.get_agent(agent_id))["mcp_servers"]
    (work / "omit-resume-id").touch()
    async with boot() as (client, address):
        cold = await db.read_session_result(sid, request_id)
        assert cold.missing is None and cold.attempt_id == live.attempt_id and cold.reply_text() == live.text()
        second = await _turn(address, sid, "second", "Keep going")
        assert second[-1]["content"]["status"] == "success", second
        assert any(event["type"] == "assistant_text" and event["content"] == "Hello again" for event in second)
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        assert detail["claude_session_id"] == NATIVE_SESSION
        refused = await client.patch(f"/api/sessions/{sid}", json={
            "expected_backend": BACKEND, "expected_configuration_version": detail["configuration_version"], "backend": "codex",
            "model": None, "reasoning_effort": None, "service_tier": None, "credential_id": None,
        })
        assert refused.status_code == 409, refused.text
    first_input = (await db.get_client_submission(sid, "first"))["native_inputs"][0]
    second_input = (await db.get_client_submission(sid, "second"))["native_inputs"][0]
    assert first_input["thread_id"] == second_input["thread_id"] == NATIVE_SESSION
    assert first_input["rpc_id"] != second_input["rpc_id"]
    assert all(item["state"] == "accepted" and "turn_id" not in item for item in (first_input, second_input))
    methods = [frame["method"] for frame in _wire(work) if frame.get("method")]
    assert methods == ["initialize", "session/new", "session/prompt", "session/close",
                       "initialize", "session/resume", "session/prompt", "session/close"]
    assert [(row["session_cwd"], row["process_cwd"]) for row in _wire(work) if "session_cwd" in row] == [
        (str(work), str(work)), (str(work), str(work)),
    ]
    assert all("research" not in frame["names"] for frame in _wire(work) if "names" in frame)


@pytest.mark.parametrize("phase", ["prompt", "resume"])
async def test_antigravity_ignores_non_string_session_updates(acp_installation, phase):
    boot, db, work, agent_id = acp_installation
    (work / f"non-string-{phase}-update").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = (await _turn(address, sid, "first", "Hello ACP"))[-1]
        assert first["content"]["status"] == "success", first["content"]
        assert (await db.read_session_result(sid, first["request_id"])).reply_text() == "Hello from Antigravity"
    if phase == "resume":
        async with boot() as (_, address):
            resumed = (await _turn(address, sid, "second", "Keep going"))[-1]
            assert resumed["content"]["status"] == "success", resumed["content"]
            assert (await db.read_session_result(sid, resumed["request_id"])).reply_text() == "Hello again"
        assert sum(row.get("method") == "session/resume" for row in _wire(work)) == 1


@pytest.mark.parametrize("scenario, reply, missing", [
    ("after progress", "Saved AGY answer", None), ("empty", "", None), ("unproven", "", "answer_reference_missing"),
    ("refusal", "", None),
])
async def test_versioned_agy_answer_uses_the_input_group_across_updates(
    acp_installation, request, monkeypatch, scenario, reply, missing,
):
    from server import monitor

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    boot, db, work, agent_id = acp_installation
    expected_status = "failed" if scenario == "refusal" else "success"
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "versioned-answer", f"fixture answer {scenario}")
        terminal = frames[-1]
        assert terminal["content"]["status"] == expected_status, frames
        assert terminal["content"]["native_stop_reason"] == ("refusal" if scenario == "refusal" else "end_turn")
        source = terminal["runtime_metadata"]["record"]["source"]
        assert source["kind"] == "acp" and source["session_id"] == NATIVE_SESSION and "turn_id" not in source
        request_id = terminal["request_id"]
        await managers[0].await_session_execution(sid)
        sample, = [event for event in metrics if event.kind == "antigravity_attempt"]
        assert sample.detail["native_stop_reason"] == terminal["content"]["native_stop_reason"]
    async with boot() as (client, _):
        status = await client.get(f"/api/sessions/{sid}/submissions/versioned-answer")
        assert status.status_code == 200, status.text
        assert status.json()["outcome"]["status"] == expected_status
        restored = await db.read_session_result(sid, request_id)
        assert restored.reply_text() == reply and restored.missing == missing
        if expected_status == "success" and missing is None:
            assert restored.outcome.final_answer.source.input_group_id == source["input_group_id"]
            history = await db.load_messages(sid)
            assert {row["content"] for row in history if row["seq"] in restored.message_seqs} == (
                {"Saved ", "AGY answer"} if reply else set())
        if scenario != "after progress":
            browser = await client.get(f"/api/sessions/{sid}?view=browser")
            assert browser.status_code == 200, browser.text
            snapshot = browser.json()
            row, = [item for item in snapshot["messages"] if item["type"] == "result"]
            ids = {sid: "agy-session", request_id: "agy-request", terminal["attempt_id"]: "agy-attempt",
                   source["input_group_id"]: "agy-group"}

            def stable(value):
                if isinstance(value, dict):
                    return {key: stable(item) for key, item in value.items() if key not in {"created_at", "duration_ms"}}
                if isinstance(value, list):
                    return [stable(item) for item in value]
                return ids.get(value, value) if isinstance(value, str) else value

            actual = stable({"event": terminal, "message": row, "next_message_seq": snapshot["next_message_seq"]})
            path = Path(__file__).resolve().parents[1] / "web/src/lib/agyAnswerOutcomeReplay.json"
            samples = json.loads(path.read_text()) if path.exists() else {}
            if request.config.getoption("--update-ws-fixtures"):
                samples[scenario] = actual
                path.write_text(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            assert actual == samples[scenario]


async def test_acp_late_tool_fields_are_committed_under_the_original_call(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "late-fields", "fixture late tool fields")
        assert frames[-1]["content"]["status"] == "success", frames
        opening, = [event for event in frames if event["type"] == "tool_use"]
        result, = [event for event in frames if event["type"] == "tool_result"]
        patches = [event for event in frames if event["type"] == "tool_patch"]
        assert [patch["content"] for patch in patches] == [
            {"mode": "update", "name": "inspect", "raw_input": [0, False, ""], "raw_output": False,
             "content": [{"type": "content", "content": {"type": "text", "text": "first"}}]},
            {"mode": "update", "content": []},
        ]
        assert opening["seq"] < result["seq"] < patches[0]["seq"] < patches[1]["seq"]
        call = opening["runtime_metadata"]["tool_call_id"]
        assert all(event["runtime_metadata"]["tool_call_id"] == call for event in [result, *patches])
        assert all(patch["runtime_metadata"].get("receipt") is None for patch in patches)
    async with boot() as (client, _):
        response = await client.get(f"/api/sessions/{sid}?view=browser")
        assert response.status_code == 200, response.text
        saved = [row for row in response.json()["messages"] if row["type"] == "tool_patch"]
        assert [(row["seq"], row["content"]) for row in saved] == [
            (frame["seq"], frame["content"]) for frame in patches
        ]
        tail = await client.get(f"/api/sessions/{sid}/messages", params={
            "view": "browser", "before_seq": patches[-1]["seq"] + 1, "limit": 1,
        })
        assert tail.status_code == 200, tail.text
        tail_body = tail.json()
        last, = tail_body["messages"]
        assert last["seq"] == tail_body["oldest_loaded_seq"] == patches[-1]["seq"]
        assert tail_body["has_more_messages"]
        context = {row["seq"]: row for row in last["tool_context"]}
        assert set(context) == {opening["seq"], result["seq"], patches[0]["seq"]}
        assert context[patches[0]["seq"]]["content"]["raw_output"] is False
        assert context[patches[0]["seq"]]["content"]["raw_input"] == [0, False, ""]
        from server.routers import sessions

        monkeypatch.setattr(sessions, "MESSAGE_WINDOW", response.json()["next_message_seq"] - last["seq"])
        cold = await client.get(f"/api/sessions/{sid}?view=browser")
        assert cold.status_code == 200, cold.text
        snapshot = cold.json()
        assert snapshot["oldest_loaded_seq"] == last["seq"]
        assert snapshot["next_message_seq"] == response.json()["next_message_seq"]
        assert snapshot["messages"][0]["tool_context"] == last["tool_context"]
        export_url = f"/api/sessions/{sid}/message-export"
        exported = await client.get(export_url, params={"limit": 2})
        assert exported.status_code == 200, exported.text
        first = exported.json()
        rest = await client.get(export_url, params={
            "after_seq": first["next_after_seq"], "snapshot": json.dumps(first["snapshot"]),
        })
        assert rest.status_code == 200, rest.text
        records = first["messages"] + rest.json()["messages"]
        assert [(row["seq"], row["content"]) for row in records if row["type"] == "tool_patch"] == [
            (frame["seq"], frame["content"]) for frame in patches
        ]
        copied = await client.post("/api/sessions/import", json={
            "name": "Copied tool fields", "working_dir": str(work), "typed_transcript": True, "backend": BACKEND,
            "messages": records, "agent_id": agent_id,
        })
        assert copied.status_code == 201, copied.text
        exported_copy = await client.get(f"/api/sessions/{copied.json()['id']}/message-export")
        assert exported_copy.status_code == 200, exported_copy.text
        restored = exported_copy.json()["messages"]
        assert len(restored) == len(records)
        assert restored[0] == {**records[0], "tool_input": None}
        assert records[0]["tool_input"]["request_context"]["request_id"]
        assert restored[1:] == records[1:]


async def test_acp_fork_replays_saved_tool_fields_before_its_cutoff(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        parent = await _conversation(client, work, agent_id)
        observed = await _turn(address, parent, "observe", "fixture late tool fields")
        assert observed[-1]["content"]["status"] == "success"
        opening, = [event for event in observed if event["type"] == "tool_use"]
        patch = next(event for event in observed if event["type"] == "tool_patch")
        assert (await _turn(address, parent, "later", "Superseded request"))[-1]["content"]["status"] == "success"
        parent_rows = await db.load_messages(parent)
        await db.append_message(parent, parent_rows[-1]["seq"] + 1, "tool", "tool_patch",
                                {"mode": "update", "name": "AfterCutoff"}, runtime_metadata=patch["runtime_metadata"])
        child = await _rewind_at_latest_user(client, db, parent)
        opened = await _turn(address, child, "continued", "Continue the tool history")
        assert opened[-1]["content"]["status"] == "success", opened[-1]
        replay, = [frame["prompt"] for frame in _wire(work) if "<fork-history" in frame.get("prompt", "")]
        tool, = [line for line in replay.splitlines() if line.startswith(f"[seq {opening['seq']}] tool_use ")]
        assert "inspect" in tool and "[0, false, \"\"]" in tool and "raw_output=false" in tool and "content=[]" in tool
        assert "AfterCutoff" not in replay and "Superseded request" not in replay
        copied = await db.load_messages(child)
        assert [row for row in copied if row["type"] == "tool_patch"] == [
            row for row in parent_rows if row["type"] == "tool_patch"
        ]


async def test_browser_tool_patch_preview_preserves_which_fields_changed(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "large-field", "fixture large late field")
        assert frames[-1]["content"]["status"] == "success"
        patch, = [event for event in frames if event["type"] == "tool_patch"]
        assert patch["tool_patch_omitted"] == ["raw_input"]
        assert patch["content"] == {"mode": "update", "name": "inspect updated"}
        detail = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
        preview, = [row for row in detail["messages"] if row["type"] == "tool_patch"]
        assert preview["seq"] == patch["seq"] and preview["detail_ref"] == patch["detail_ref"]
        assert preview["tool_patch_omitted"] == ["raw_input"]
        complete = await client.get(preview["detail_ref"], params={"view": "browser"})
        assert complete.status_code == 200, complete.text
        assert complete.json()["content"]["raw_input"] == "a" * (25 * 1024)

        output_frames = await _turn(address, sid, "large-output", "fixture large raw output")
        output, = [event for event in output_frames if event["type"] == "tool_patch"]
        assert output["content"] == {"mode": "update"}
        assert output["tool_patch_omitted"] == ["raw_output"]
        fetched = await client.get(output["detail_ref"], params={"view": "browser"})
        assert fetched.status_code == 200 and fetched.json()["content"]["raw_output"] == "b" * 50_000


async def test_complete_result_first_and_reused_tool_ids_keep_distinct_invocations(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "reused", "fixture reused result-first tool")
        assert frames[-1]["content"]["status"] == "success", frames
        first, second = [frame for frame in frames if frame["type"] == "tool_patch"]
        opening, = [frame for frame in frames if frame["type"] == "tool_use"]
        results = [frame for frame in frames if frame["type"] == "tool_result"]
        assert first["content"] == {"mode": "snapshot", "name": "first", "raw_input": 0, "raw_output": ""}
        assert opening["tool"] == "second"
        assert second["content"] == {"mode": "update", "raw_input": False, "raw_output": 0}
        assert first["seq"] < results[0]["seq"] < opening["seq"] < second["seq"] < results[1]["seq"]
        first_id = first["runtime_metadata"]["tool_call_id"]
        second_id = second["runtime_metadata"]["tool_call_id"]
        assert first_id != second_id and first["tool_use_id"] == second["tool_use_id"]
        assert [result["runtime_metadata"]["tool_call_id"] for result in results] == [first_id, second_id]
        restored = await client.get(f"/api/sessions/{sid}?view=browser")
        assert restored.status_code == 200, restored.text


@pytest.mark.parametrize("evidence", ["diff", "locations"])
async def test_showme_resolver_keeps_file_evidence_from_the_saved_late_tool_update(acp_installation, evidence):
    boot, db, work, agent_id = acp_installation
    path = work / "evidence.txt"
    path.write_text("test")
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "evidence", f"fixture late file evidence {evidence}")
        assert frames[-1]["content"]["status"] == "success"

        async def resolve(context):
            assert f"Assistant used inspect with path={str(path)!r}" in context.prompt
            return json.dumps({"path": str(path)})

        result = await resolve_showme_reference("the file just inspected", harness=get_harness(BACKEND),
            model=None, credential=None, working_dir=str(work), messages=await db.load_messages(sid), runner=resolve)
        assert result.path == str(path)
        response = await client.post(f"/api/sessions/{sid}/showme/resolve", json={"text": json.dumps(result.path)})
        assert response.status_code == 200, response.text
        assert response.json()["target"] == {"path": str(path)}


async def test_acp_thinking_chunks_publish_and_seal_one_saved_block(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "thinking", "fixture continuous thinking")
            try:
                live = await _events(socket, lambda event: event["type"] == "assistant_thinking_delta")
                draft, = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["thinking_previews"]
                assert draft["content"] == live[-1]["content"] == "Planning first step. "
            finally:
                (work / "release-thinking").touch()
            events = [*live, *await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))]
        samples = [event for event in events if event["type"] == "assistant_thinking_delta"]
        assert [event["content"] for event in samples] == [
            "Planning first step. ", "Planning first step. Checking second step.",
        ]
        sealed, = [event for event in events if event["type"] == "assistant_thinking"]
        block_id = sealed["tool_input"]["thinking_block_id"]
        assert all(event["tool_input"]["thinking_block_id"] == block_id and "seq" not in event for event in samples)
        assert sealed["seq"] < next(event["seq"] for event in events if event["type"] == "assistant_text")
        snapshot = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
        assert snapshot["thinking_previews"] == []
        block, = [row for row in snapshot["messages"] if row["type"] == "thinking"]
        assert block["seq"] == sealed["seq"] and block["content"] == samples[-1]["content"]
        assert block["tool_input"]["thinking_block_id"] == block_id


@pytest.mark.parametrize("ending", ["complete", "EOF", "Stop", "large"])
async def test_attributed_acp_thinking_seals_root_and_children_independently(acp_installation, monkeypatch, ending):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = f"fixture attributed thinking {ending}"
        if ending == "Stop":
            async with connect(address) as socket:
                await _send(socket, sid, "thinking", prompt)
                frames = await _events(socket, lambda event: event.get("content") == "Root start. Root end.")
                current = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["thinking_previews"]
                assert {item["content"] for item in current} == {"Root start. Root end.", "First start. ", "Second start. "}
                await _stop(socket, sid, frames)
                frames += await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        else:
            frames = await _turn(address, sid, "thinking", prompt)
        expected_status = {"complete": "success", "EOF": "failed", "Stop": "interrupted", "large": "success"}
        assert frames[-1]["content"]["status"] == expected_status[ending]
        saved = await db.load_messages(sid)
        child_text = [row for row in saved if row["type"] == "text" and row["runtime_metadata"]
                      and row["runtime_metadata"]["record"]["source"]["session_id"] == "text-child"]
        if ending == "complete":
            assert [row["content"] for row in child_text] == ["Prefix: [redacted]", "\nSuffix."]
        elif ending == "large":
            assert [row["content"] for row in child_text] == ["Prefix: Bear"]
        else:
            assert [row["content"] for row in child_text] == ["Prefix: [redacted]"]
        for row in child_text:
            live, = [event for event in frames if event.get("seq") == row["seq"] and event["type"] == "assistant_text"]
            assert live["content"] == row["content"]
        if ending == "large":
            first = [row for row in saved if row["type"] == "thinking"
                     and row["runtime_metadata"]["record"]["source"]["session_id"] == "first"]
            assert len(first) >= 3
            assert all(len(row["content"].encode()) <= 16 * 1024 for row in first)
            joined = "".join(row["content"] for row in first)
            assert "A" * 40_000 in joined and "First end." in joined
            assert "[redacted]" in joined and "opaque-one" not in joined
            child_text = [row["content"] for row in saved if row["type"] == "text"
                          and row["runtime_metadata"] and row["runtime_metadata"]["record"]["source"]["session_id"] == "first"]
            assert child_text == ["B" * 5000 + "."]
            return
        blocks = {row["runtime_metadata"]["record"]["source"]["session_id"]: row
                  for row in saved if row["type"] == "thinking"}
        assert len(blocks) == sum(row["type"] == "thinking" for row in saved) == 3
        assert blocks[NATIVE_SESSION]["content"] == "Root start. Root end."
        for child in ("first", "second"):
            block = blocks[child]
            assert "[redacted]" in block["content"]
            assert bool(block["tool_input"].get("thinking_truncated")) is (ending != "complete")
            if ending == "complete":
                assert f"{child.capitalize()} end." in block["content"]
        assert not any(value in json.dumps([frames, saved]) for value in ("Authoriza", "opaque-one", "Pass", "opaque-two"))
        assert (await client.get(f"/api/sessions/{sid}?view=browser")).json()["thinking_previews"] == []


async def test_saved_acp_details_page_the_original_work_without_a_native_turn(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        source = {"kind": "acp", "root_session_id": NATIVE_SESSION, "session_id": "native-child"}

        async def save(seq, role, kind, card, *, call=None, content=None, inputs=None,
                       attempt="original-attempt", native_source=source):
            await db.append_message(
                session_id=sid, seq=seq, role=role, type=kind, content=content, tool_input=inputs,
                runtime_metadata={"request_id": "original-request", "attempt_id": attempt, "tool_call_id": call,
                    "record": {"version": 1, "source": native_source, "work": {"card_id": card}}},
            )

        await save(1, "system", "native_subagent", "original-card", inputs={"name": "Helper", "status": "unknown"})
        await save(4, "assistant", "tool_use", "original-card", call="saved-tool")
        await save(5, "system", "native_subagent", "other-card", attempt="other-attempt")
        await save(6, "assistant", "thinking", "other-card", content="Other work", attempt="other-attempt")
        await save(7, "tool", "tool_progress", "original-card", call="saved-tool")
        await save(9, "tool", "tool_patch", "original-card", call="saved-tool",
                   content={"mode": "update", "raw_output": False})
        await save(10, "system", "native_subagent", "original-card", inputs={"status": "completed"})
        url = f"/api/sessions/{sid}/native-details"
        first = await client.get(f"{url}/1", params={"limit": 1})
        assert first.status_code == 200, first.text
        data = first.json()
        assert data["availability"] == "available" and data["child"]["card_id"] == "original-card"
        assert data["child"]["name"] == "Helper" and data["child"]["status"] == "completed"
        assert data["child"]["native_turn_id"] is None
        assert data["next_after_seq"] == 4 and data["has_more"]
        assert [row["seq"] for row in data["messages"]] == [4]
        next_page = await client.get(f"{url}/4", params={"after_seq": 4, "view": "browser"})
        assert next_page.status_code == 200, next_page.text
        assert [(row["seq"], row["content"]) for row in next_page.json()["messages"]] == [
            (9, {"mode": "update", "raw_output": False}),
        ]
        assert next_page.json()["next_after_seq"] == 9
        context, = next_page.json()["messages"][0]["tool_context"]
        assert context["type"] == "tool_use" and context["seq"] == 4
        assert context["runtime_metadata"]["record"]["work"]["card_id"] == "original-card"
        assert (await client.get(f"{url}/1", params={"after_seq": 6})).status_code == 409
        assert (await client.get(f"{url}/1", params={"after_seq": 7})).status_code == 409
        _, outsider = await create_account(db, username="detail-outsider", extra_roots=[work])
        outside = await client.get(f"{url}/1", headers={"Authorization": "Bearer " + outsider})
        assert outside.status_code == 404
        await save(14, "system", "native_subagent", "original-card",
                   native_source={**source, "session_id": "other-native-child"})
        conflict = await client.get(f"{url}/1", params={"limit": 1})
        assert conflict.status_code == 409


async def test_browser_acp_tool_context_respects_message_and_native_page_limits(acp_installation):
    from server.browser_messages import COLLECTION_BYTES, MESSAGE_BYTES, encoded_size

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        identity = {"request_id": "request", "attempt_id": "attempt", "record": {
            "version": 1, "source": {"kind": "acp", "root_session_id": NATIVE_SESSION, "session_id": "child"},
            "work": {"card_id": "work"},
        }}
        call = {**identity, "tool_call_id": "call"}
        await db.append_message(sid, 1, "system", "native_subagent", None,
                                tool_input={"name": "Child", "status": "completed"}, runtime_metadata=identity)
        await db.append_message(sid, 2, "assistant", "tool_use", None, tool_name="Inspect", runtime_metadata=call)
        for seq, (field, value) in enumerate([
            ("raw_input", "i" * 23_000), ("raw_output", "o" * 23_000), ("content", ["c" * 23_000]), ("name", "Current"),
        ], 3):
            await db.append_message(sid, seq, "tool", "tool_patch", {"mode": "update", field: value}, runtime_metadata=call)
        for seq in range(7, 100):
            await db.append_message(sid, seq, "assistant", "text", "中文\\\"\n" * 5000,
                                    runtime_metadata=identity)
        await db.append_message(sid, 100, "tool", "tool_patch",
                                {"mode": "update", "raw_output": "After clipping"}, runtime_metadata=call)
        base = f"/api/sessions/{sid}/native-details/1"
        cold = await client.get(base, params={"view": "browser", "after_seq": 5, "limit": 1})
        assert cold.status_code == 200, cold.text
        row, = cold.json()["messages"]
        assert encoded_size(row) <= MESSAGE_BYTES
        assert {item["seq"] for item in row["tool_context"]} == {2, 3, 4, 5}
        patch = next(item for item in row["tool_context"] if item["seq"] == 4)
        assert patch["content"] == {"mode": "update"}
        assert patch["tool_patch_omitted"] == ["raw_output"]
        assert patch["detail_ref"] == f"/api/sessions/{sid}/messages/4"
        complete = await client.get(patch["detail_ref"], params={"view": "browser"})
        assert complete.status_code == 200 and complete.json()["content"]["raw_output"] == "o" * 23_000
        page = (await client.get(base, params={"view": "browser", "limit": 100})).json()
        assert page["has_more"] and page["next_after_seq"] == page["messages"][-1]["seq"] < 100
        assert encoded_size(page["messages"]) <= COLLECTION_BYTES
        assert all(item["seq"] <= page["next_after_seq"] for primary in page["messages"]
                   for item in primary.get("tool_context", ()))
        assert [item for item in page["messages"] if item["seq"] == 4][0]["content"]["raw_output"] == "o" * 23_000


async def test_browser_acp_pages_keep_large_late_fields_and_locate_unpatched_settlements(acp_installation):
    from server.browser_messages import MESSAGE_BYTES, encoded_size

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "large-name", "fixture large late name")
        opening, = [row for row in frames if row["type"] == "tool_use"]
        result, = [row for row in frames if row["type"] == "tool_result"]
        update, = [row for row in frames if row["type"] == "tool_patch"]
        assert update["runtime_metadata"]["tool_call_id"] == opening["runtime_metadata"]["tool_call_id"]
        assert update["content"] == {"mode": "update"} and update["tool_patch_omitted"] == ["name"]
        assert len(update["tool"]) < 5000
        full = (await client.get(update["detail_ref"], params={"view": "browser"})).json()
        assert full["content"]["name"] == full["tool_name"] == "N" * 70_000
        url = f"/api/sessions/{sid}/messages"
        settlement = (await client.get(url, params={"view": "browser", "before_seq": result["seq"] + 1, "limit": 1})).json()
        anchor, = settlement["messages"][0]["tool_context"]
        assert anchor["seq"] == opening["seq"]
        identity = {"request_id": "budget-request", "attempt_id": "budget-attempt", "tool_call_id": "budget-call",
                    "record": {"version": 1, "source": {"kind": "acp", "session_id": NATIVE_SESSION,
                                                         "root_session_id": NATIVE_SESSION}}}
        name = "L" * 32_500
        await db.append_message(sid, 20, "assistant", "tool_use", None, tool_name=name, runtime_metadata=identity)
        await db.append_message(sid, 21, "tool", "tool_result", {"structured": False}, tool_name=name, runtime_metadata=identity)
        for seq, field in enumerate(("raw_input", "raw_output", "content"), 22):
            value = ["v" * 19_000] if field == "content" else "v" * 19_000
            await db.append_message(sid, seq, "tool", "tool_patch", {"mode": "update", field: value},
                                    tool_name=name, runtime_metadata=identity)
        async def read(limit):
            response = await client.get(url, params={"view": "browser", "before_seq": 25, "limit": limit})
            assert response.status_code == 200, response.text
            return response.json()["messages"]

        visible = await read(5)
        assert [(row["seq"], row["type"]) for row in visible] == [(20, "tool_use"), (21, "tool_result"),
                                                                (22, "tool_patch"), (23, "tool_patch"), (24, "tool_patch")]
        assert all("tool_context" not in row and encoded_size(row) <= MESSAGE_BYTES for row in visible)
        assert visible[-1]["content"]["content"] == ["v" * 19_000]
        cold, = await read(1)
        assert encoded_size(cold) <= MESSAGE_BYTES and cold["type"] == "tool_patch"
        assert [row["seq"] for row in cold["tool_context"]] == [20, 21, 22, 23]
        assert all(row["detail_ref"] == f"/api/sessions/{sid}/messages/{row['seq']}" for row in cold["tool_context"])


@pytest.mark.parametrize("identity_chars", [0, 16_000, 64_720, 64_910])
async def test_browser_acp_uses_wire_bytes_and_keeps_saved_tool_references(acp_installation, identity_chars):
    from server.browser_messages import COLLECTION_BYTES, MESSAGE_BYTES

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}/messages"
        identity = {"request_id": "request", "attempt_id": "attempt", "tool_call_id": "call", "record": {
            "version": 1, "source": {"kind": "acp", "session_id": NATIVE_SESSION, "root_session_id": NATIVE_SESSION}}}
        original_id = "provider-" + "x" * identity_chars
        await db.append_message(sid, 1, "assistant", "tool_use", None, tool_use_id=original_id, runtime_metadata=identity,
                                tool_input={"file_path": "/old-read"})
        await db.append_message(sid, 2, "tool", "tool_result", "Saved result", tool_use_id=original_id, runtime_metadata=identity)
        async def patch(seq, values):
            await db.append_message(sid, seq, "tool", "tool_patch", {"mode": "update", **values},
                                    tool_use_id=original_id, runtime_metadata=identity)

        for seq, field in enumerate(("raw_input", "raw_output", "content"), 3):
            value = {"file_path": "/new-read"} if identity_chars >= 64_720 and field == "raw_input" else [1e-5] * 3400
            await patch(seq, {field: value})
        await patch(6, {"name": "Latest"})
        response = await client.get(url, params={"view": "browser", "before_seq": 7, "limit": 1})
        assert response.status_code == 200, response.text
        payload = response.content.split(b'"messages":[', 1)[1].rsplit(b'],"oldest_loaded_seq"', 1)[0]
        assert len(payload) <= MESSAGE_BYTES
        row, = response.json()["messages"]
        assert row["type"] == "tool_patch" and row["seq"] == 6
        if identity_chars >= 64_720:
            assert row["tool_context_deferred"]
            assert "tool_context" not in row and "tool_context_refs" not in row
            if identity_chars == 64_910:
                assert row["tool_use_id"] is None
                assert row["detail_ref"] == f"{url}/6"
                assert (await client.get(row["detail_ref"])).json()["tool_use_id"] == original_id
            await patch(7, {"raw_input": {"file_path": "/later-read"}})
            endpoint = f"{url}/6/tool-context"
            history = await client.get(endpoint)
            assert history.status_code == 200, history.text
            assert history.headers["Cache-Control"] == "private, no-store"
            body = history.json()
            assert body["message"]["seq"] == 6
            assert sorted(item["seq"] for item in body["predecessors"] + body["references"]) == [1, 2, 3, 4, 5]
            async def predecessor(seq):
                saved = next(item for item in body["predecessors"] + body["references"] if item["seq"] == seq)
                if "content" in saved:
                    return saved
                return (await client.get(saved["detail_ref"], params={"view": "browser"})).json()

            older, latest = await predecessor(1), await predecessor(3)
            assert older["tool_input"]["file_path"] == "/old-read"
            assert latest["content"]["raw_input"]["file_path"] == "/new-read"
            assert len(history.content) <= COLLECTION_BYTES
            assert (await client.get(f"{url}/8/tool-context")).status_code == 404
            _, outsider = await create_account(db, username="tool-context-outsider")
            assert (await client.get(endpoint, headers={"Authorization": f"Bearer {outsider}"})).status_code == 404
        elif identity_chars:
            refs = row["tool_context_refs"]
            assert row["tool_context"][0]["seq"] == 1
            assert {item["seq"] for item in [*row["tool_context"], *refs]} == {1, 2, 3, 4, 5}
            assert refs and all(ref["detail_ref"] == f"{url}/{ref['seq']}" for ref in refs)
            for ref in refs:
                saved = (await client.get(ref["detail_ref"], params={"view": "browser"})).json()
                assert saved["seq"] == ref["seq"] and saved["type"] == ref["type"]
                assert saved["runtime_metadata"]["tool_call_id"] == identity["tool_call_id"]
        else:
            assert row["tool_context"][0]["seq"] == 1
            for seq in range(7, 113):
                await db.append_message(sid, seq, "assistant", "text", {"numbers": [1e-5] * 2900})
            response = await client.get(url, params={"view": "browser", "before_seq": 113, "limit": 106})
            assert response.status_code == 200, response.text
            payload = response.content.split(b'"messages":[', 1)[1].rsplit(b'],"oldest_loaded_seq"', 1)[0]
            assert len(payload) + 2 <= COLLECTION_BYTES
            page = response.json()
            assert page["has_more_messages"] and page["oldest_loaded_seq"] == page["messages"][0]["seq"] > 7


async def test_browser_acp_marks_omitted_structured_result_without_changing_the_saved_body(acp_installation):
    from server.browser_messages import event_view

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        origin = {"request_id": "request", "attempt_id": "attempt", "tool_call_id": "call", "record": {
            "version": 1, "source": {"kind": "acp", "session_id": NATIVE_SESSION, "root_session_id": NATIVE_SESSION}}}
        provider_id = "provider-" + "x" * 27_000
        result = {"opaque": "x" * 22_000}
        arguments = {"oversized": "x" * 19_000, "retained": False, "preview": "real argument"}
        await db.append_message(sid, 1, "assistant", "tool_use", None, tool_use_id=provider_id, runtime_metadata=origin)
        await db.append_message(sid, 2, "tool", "tool_result", result, tool_input=arguments,
                                tool_use_id=provider_id, runtime_metadata=origin)
        live = event_view({"type": "tool_result", "session_id": sid, "seq": 2, "output": result, "tool_input": arguments,
                           "tool_use_id": provider_id, "runtime_metadata": origin})
        assert live["body_state"] == "preview" and live["output"] == result
        assert live["tool_preview_omitted"] == ["tool_input"]
        assert live["tool_input"] == {"retained": False, "preview": "real argument"}
        url = f"/api/sessions/{sid}/messages"
        response = await client.get(url, params={"view": "browser", "before_seq": 3, "limit": 1})
        assert response.status_code == 200, response.text
        saved, = response.json()["messages"]
        assert saved["seq"] == 2 and saved["body_state"] == "preview"
        assert saved["tool_preview_omitted"] == ["content", "tool_input"]
        assert saved["tool_input"] == live["tool_input"]
        assert saved["tool_context"][0]["seq"] == 1
        assert (await client.get(f"{url}/2")).json()["content"] == result


async def test_browser_acp_opening_budgets_business_acp_output(acp_installation):
    from server.browser_messages import event_view

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        origin = {"request_id": "request", "attempt_id": "attempt", "tool_call_id": "call", "record": {
            "version": 1, "source": {"kind": "acp", "session_id": NATIVE_SESSION, "root_session_id": NATIVE_SESSION}}}
        arguments = {"acp_output": "b" * 70_000, "attempt_context": "c" * 70_000, "file_path": "/actual",
                     "preview": "real argument", "request_context": {"other_argument": False}}
        await db.append_message(sid, 1, "assistant", "tool_use", None, tool_name="inspect",
                                tool_input=arguments, runtime_metadata=origin)
        event = event_view({"type": "tool_use", "session_id": sid, "seq": 1, "tool": "inspect",
                            "input": arguments, "runtime_metadata": origin})
        url = f"/api/sessions/{sid}/messages"
        page = await client.get(url, params={"view": "browser", "before_seq": 2, "limit": 1})
        assert page.status_code == 200, page.text
        row, = page.json()["messages"]
        assert event["type"] == row["type"] == "tool_use"
        assert event["input"] == row["tool_input"] == {"file_path": "/actual", "preview": "real argument",
                                                      "request_context": {"other_argument": False}}
        assert event["tool_preview_omitted"] == row["tool_preview_omitted"] == ["tool_input"]
        assert (await client.get(row["detail_ref"])).json()["tool_input"] == arguments


async def test_browser_acp_tool_history_bounds_oversized_receipt_references(acp_installation):
    from server.browser_messages import MESSAGE_BYTES, encoded_size, event_view

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        origin = {"request_id": "request", "attempt_id": "attempt", "tool_call_id": "call", "record": {
            "version": 1, "source": {"kind": "acp", "session_id": NATIVE_SESSION, "root_session_id": NATIVE_SESSION}}}
        receipt = {"kind": "bg", "task_id": "t" * 70_000}
        await db.append_message(sid, 1, "assistant", "tool_use", None, tool_name="mcp__bg__run", runtime_metadata=origin)
        await db.append_message(sid, 2, "tool", "tool_result", "Settled", is_error=False,
                                runtime_metadata={**origin, "receipt": receipt})
        url = f"/api/sessions/{sid}/messages"
        cold = await client.get(url, params={"view": "browser", "before_seq": 3, "limit": 1})
        assert cold.status_code == 200, cold.text
        settlement, = cold.json()["messages"]
        assert settlement["type"] == "tool_result" and settlement["seq"] == 2
        assert settlement["tool_receipt_deferred"] and settlement["runtime_metadata"]["receipt"] is None
        assert settlement["detail_ref"] == f"{url}/2"
        live = event_view({"type": "tool_result", "session_id": sid, "seq": 2, "output": "Settled", "is_error": False,
                           "runtime_metadata": {**origin, "receipt": receipt}})
        assert live["type"] == "tool_result" and live["tool_receipt_deferred"] and live["is_error"] is False
        assert live["runtime_metadata"]["receipt"] is None and live["detail_ref"] == settlement["detail_ref"]

        await db.append_message(sid, 3, "tool", "tool_patch", {"mode": "update", "name": "Current"}, runtime_metadata=origin)
        response = await client.get(f"{url}/3/tool-context")
        assert response.status_code == 200, response.text
        body = response.json()
        for row in body["predecessors"] + body["references"]:
            assert encoded_size(row) <= MESSAGE_BYTES
        predecessor = next(row for row in body["predecessors"] if row["seq"] == 2)
        assert predecessor["tool_receipt_deferred"] and predecessor["is_error"] is False
        exact = await client.get(settlement["detail_ref"], params={"view": "browser"})
        assert exact.status_code == 200, exact.text
        assert exact.json()["runtime_metadata"]["receipt"]["task_id"] == receipt["task_id"]


@pytest.mark.parametrize("warning", [
    "⚠ failed to construct executor: tool name conflict: example",
    "⚠ Individual quota reached.",
])
async def test_acp_warning_text_with_normal_terminal_preserves_answer_and_acceptance(acp_installation, warning):
    boot, db, work, agent_id = acp_installation
    answer = f"{warning} This is an example from the documentation."
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "quote", f"fixture quote {warning}")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        assert "".join(frame["content"] for frame in frames if frame["type"] == "assistant_delta") == answer
        proof, = (await db.get_client_submission(sid, "quote"))["native_inputs"]
        assert (proof["state"], proof["acceptance_source"], proof["stop_reason"]) == (
            "accepted", "prompt_response", "end_turn",
        )
        assert any(row["type"] == "text" and row["content"] == answer for row in await db.load_messages(sid))


async def test_refused_native_history_commit_never_writes_acp_prompt(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with db.transaction(write=True) as tx:
            await tx.execute("CREATE TRIGGER refuse_fixture_native_id BEFORE UPDATE OF claude_session_id ON sessions "
                             "WHEN NEW.claude_session_id IS NOT NULL "
                             "BEGIN SELECT RAISE(ABORT, 'fixture refused native id bind'); END;")
        frames = await _turn(address, sid, "binding", "Do not run this input")
        assert frames[-1]["content"]["status"] == "failed"
        saved = (await db.get_client_submission(sid, "binding"))["native_inputs"][0]
        assert saved["state"] == "not_sent" and saved["thread_id"] is None
        assert await db.get_session_resume_id(sid) is None
        assert not [frame for frame in _wire(work) if frame.get("method") == "session/prompt"]


async def test_bad_resume_keeps_original_rpc_diagnostic_and_sends_no_prompt(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        (work / "refuse-resume").touch()
        frames = await _turn(address, sid, "refused", "Keep going")
        terminal = frames[-1]["content"]
        assert terminal["status"] == "failed" and terminal["code"] == "preparation_failed", frames
        assert "session/resume (-32603)" in terminal["message"]
        saved = (await db.get_client_submission(sid, "refused"))["native_inputs"][0]
        assert saved["state"] == "not_sent" and saved["rpc_id"] is None
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello"]
        assert len([frame for frame in _wire(work) if frame.get("method") == "session/new"]) == 1
        assert len([frame for frame in _wire(work) if frame.get("method") == "session/resume"]) == 1


async def test_stop_retires_the_original_acp_worker_group_before_next_writer(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "held", "fixture hold")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            host = next(frame for frame in _wire(work) if "worker" in frame)
            assert group_exists(host["pid"])
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "interrupted", frames
        assert not group_exists(host["pid"])
        methods = [frame.get("method") for frame in _wire(work) if frame["pid"] == host["pid"]]
        assert methods[-2:] == ["session/cancel", "session/close"]
        assert (await _turn(address, sid, "next", "Next input"))[-1]["content"]["status"] == "success"
        assert (await db.get_client_submission(sid, "held"))["native_inputs"][0]["state"] == "unknown"


async def test_prompt_can_outlive_control_rpc_timeout(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr("server.harness.antigravity_acp.CONTROL_TIMEOUT", .4)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "slow", "fixture slow response")
        assert frames[-1]["content"]["status"] == "success", frames[-1]


async def test_acp_config_updates_reach_managed_observations_before_prompt(acp_peer):
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture-next", reasoning_effort="high", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(5):
            await run.start("Run with selected options", str(work))
            events = [event async for event in run.stream()]
    finally:
        await run.stop()
    options = [event.raw["configOptions"] for event in events if event.type == "config_options"]
    assert {option["id"]: option["currentValue"] for option in options[-1]} == {
        "model": "fixture-next", "thought_level": "high",
    }
    methods = [frame["method"] for frame in _wire(work) if frame.get("method")]
    assert methods[2:5] == ["session/set_config_option", "session/set_config_option", "session/prompt"]


async def test_paused_acp_stream_preserves_sealed_thinking_and_terminal(acp_peer):
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture thinking pressure", str(work))
            while run.native_terminal_status is None and run.collection_error is None:
                await asyncio.sleep(.01)
            assert run.collection_error is None
            events = [event async for event in run.stream()]
        thinking = [event.content for event in events if event.type == "thinking"]
        assert "".join(thinking) == "reasoning notes " * (8 * 140)
        assert events[-1].type == "result" and not events[-1].is_error
    finally:
        await run.stop()


@pytest.mark.parametrize(("prompt", "diagnostic"), [
    ("fixture partial terminal", "native_protocol_failed"),
    ("fixture oversized tool", "native_output_overflow"),
    ("fixture redaction pressure", "native_output_overflow"),
    ("fixture oversized result at EOF", "native_output_overflow"),
])
async def test_invalid_acp_stdout_cannot_settle_success(acp_installation, prompt, diagnostic):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "invalid-output", prompt)
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        assert any(event.get("code") == diagnostic for event in frames)
        if prompt == "fixture redaction pressure":
            assert "opaque-pressure-value" not in json.dumps([frames, await db.load_messages(sid)])
        if prompt == "fixture oversized result at EOF":
            assert any(event["type"] == "tool_use" for event in frames)
            assert not any(event["type"] == "tool_result" for event in frames)
            assert not any(row["type"] == "tool_result" for row in await db.load_messages(sid))


def test_acp_url_authority_scans_long_colon_runs_within_process_budget():
    # A watchdog outside asyncio must be able to interrupt a stuck regexp.
    source = """
from server.diagnostics import diagnostic_text
from server.harness.antigravity_redaction import AcpOutputRedactor
from server.harness.events import EVENT_BUFFER_BYTES, HarnessEvent

authority = "https://host" + ":" * 120_000
assert diagnostic_text(authority) == authority
redactor = AcpOutputRedactor(())
assert redactor.feed(HarnessEvent(type="text_delta", content=authority)) == []
events = redactor.feed(HarnessEvent(type="text_delta", content="/path"))
assert "".join(event.content for event in events) == authority + "/path"
assert diagnostic_text("https://name:with:colons@host") == "https://[redacted]@host"
oversized = HarnessEvent(type="text_delta", content="https://host" + ":" * EVENT_BUFFER_BYTES)
assert redactor.feed(oversized) is None
"""
    subprocess.run([sys.executable, "-c", source], check=True, timeout=5)


@pytest.mark.parametrize(("boundary", "thinking", "queued_tool"), [
    ("Stop", False, False), ("EOF", False, False), ("error", False, False), ("limit", False, False),
    ("Stop", True, False), ("EOF", True, False), ("Stop", True, True), ("EOF", True, True),
])
async def test_interrupted_acp_output_does_not_publish_pending_credential_prefix(
    acp_installation, boundary, thinking, queued_tool,
):

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = f"fixture {'thinking ' if thinking else ''}prefix at {boundary}"
        if queued_tool:
            prompt += " with queued tool"
        if boundary == "Stop":
            async with connect(address) as socket:
                await _send(socket, sid, "partial", prompt)
                first_delta = "assistant_thinking_delta" if thinking else "assistant_delta"
                frames = await _events(socket, lambda event: event["type"] == first_delta)
                await _stop(socket, sid, frames)
                frames += await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        else:
            frames = await _turn(address, sid, "partial", prompt)
        assert frames[-1]["content"]["status"] == ("interrupted" if boundary == "Stop" else "failed")
        prefix = (work / "fixture-prefix").read_text()
        saved = await db.load_messages(sid)
        for surface in (frames, saved):
            rendered = json.dumps(surface)
            assert prefix not in rendered
            assert "Visible before interruption " in rendered and "[redacted]" in rendered
        if thinking:
            block, = [row for row in saved if row["type"] == "thinking"]
            assert block["content"] == "Visible before interruption [redacted]"
            assert block["tool_input"]["thinking_truncated"]
            assert block["seq"] < frames[-1]["seq"]
            if queued_tool:
                tool, = [row for row in saved if row["type"] == "tool_use"]
                assert block["seq"] < tool["seq"]


async def test_tokens_split_across_acp_chunks_never_reach_live_or_saved_text(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "redaction", "fixture redaction")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        token, bearer = json.loads((work / "fixture-secrets.json").read_text())
        visible = json.dumps([frames, await db.load_messages(sid)])
        assert "Thinking" in visible and "Answer" in visible and "visible result" in visible
        assert "[redacted]" in visible and "fixture-opaque-provider-value-391a" not in visible
        assert not any(part in visible for part in (token[:20], token[20:], bearer[:30], bearer[30:]))
        assert not any(part in visible for part in (
            "opaque-stream", "value-7a1c", "opaque quoted", "value-b192", "still-private",
            "opaque-tool-cookie", "opaque-tail-cookie", "opaque-set-cookie", "opaque-quoted-cookie",
            "opaque-mixed-cookie",
        ))
        assert " / after" in visible and " / done" in visible
        assert all(text in visible for text in ("Tool detail survives", "After Cookie", "After Set-Cookie",
                                               "visible after quoted Cookie"))


async def test_acp_text_retains_original_segments_when_secret_prefix_does_not_match(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "order", "fixture segment order")
        prefix = (work / "fixture-prefix").read_text()
        segments = [(frame["type"], frame.get("content")) for frame in frames
                    if frame["type"] in {"assistant_thinking", "assistant_delta", "tool_use"}]
        tool_index = next(i for i, (kind, _) in enumerate(segments) if kind == "tool_use")
        assert "".join(value for kind, value in segments[:tool_index] if kind == "assistant_thinking") == "Thought " + prefix
        assert "".join(value for kind, value in segments[:tool_index] if kind == "assistant_delta") == "!Body " + prefix
        assert all(kind == "assistant_delta" for kind, _ in segments[tool_index + 1:])
        assert "".join(value for _, value in segments[tool_index + 1:]) == "!After " + prefix
        saved = await db.load_messages(sid)
        saved_tool = next(i for i, row in enumerate(saved) if row["type"] == "tool_use")
        assert "".join(row["content"] for row in saved[:saved_tool] if row["type"] == "thinking") == "Thought " + prefix
        assert [row["content"] for row in saved[:saved_tool] if row["type"] == "text" and row["role"] == "assistant"] == [
            "!Body " + prefix,
        ]
        assert [row["content"] for row in saved[saved_tool + 1:] if row["type"] == "text"] == ["!After " + prefix]


async def test_acp_terminal_retires_process_before_waiting_for_proof_commit(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = db.record_native_input
    observed, release = asyncio.Event(), asyncio.Event()

    async def record(session, request, evidence, **kwargs):
        if evidence.state == "accepted":
            observed.set()
            await release.wait()
        return await original(session, request, evidence, **kwargs)

    monkeypatch.setattr(db, "record_native_input", record)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        running = asyncio.create_task(_turn(address, sid, "pending-proof", "Prove cleanup ordering"))
        try:
            await asyncio.wait_for(observed.wait(), 3)
            async with asyncio.timeout(2):
                while (close := next((event for event in _wire(work) if event.get("method") == "session/close"), None)) is None:
                    await asyncio.sleep(.01)
                while group_exists(close["pid"]):
                    await asyncio.sleep(.01)
            assert not running.done()
            assert (await db.get_client_submission(sid, "pending-proof"))["native_inputs"][0]["state"] == "unknown"
            assert not any(event.get("method") == "session/cancel" for event in _wire(work))
            async with connect(address) as socket:
                await _send(socket, sid, "next-after-proof", "Wait for the committed proof")
                submitted = (await _events(socket, lambda event: event["type"] == "submission"))[-1]
                assert submitted["accepted"]
                # Exceed the real 2s pipe capture budget while leaving the SQLite
                # operation free to commit when its original barrier releases.
                await asyncio.sleep(2.1)
                assert not running.done()
                assert [event["prompt"] for event in _wire(work) if "prompt" in event] == ["Prove cleanup ordering"]
                release.set()
                next_turn = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")
                    and event["content"]["request_id"] == submitted["request_id"])
        finally:
            release.set()
            terminal = (await running)[-1]
        assert terminal["content"]["status"] == "success"
        assert (await db.get_client_submission(sid, "pending-proof"))["native_inputs"][0]["state"] == "accepted"
        assert next_turn[-1]["content"]["status"] == "success"


@pytest.mark.parametrize("response", ["end_turn", "cancelled"])
async def test_acp_opening_proof_write_failure_keeps_backup_readable_and_resume_restricted(acp_installation, monkeypatch, response):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        record = db.record_native_input
        failed = False

        async def fail_one_response(session, request, evidence, **kwargs):
            nonlocal failed
            if not failed and evidence.kind == "start" and evidence.stop_reason == response:
                failed = True
                raise RuntimeError("Fixture lost the opening proof write")
            await record(session, request, evidence, **kwargs)

        monkeypatch.setattr(db, "record_native_input", fail_one_response)
        if response == "cancelled":
            async with connect(address) as socket:
                await _send(socket, sid, "original", "fixture wait for resume assessment stop")
                prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
                await _stop(socket, sid, prefix)
                terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert terminal["content"]["status"] == "interrupted"
        else:
            terminal = (await _turn(address, sid, "original", "Prove incomplete opening"))[-1]
            assert terminal["content"]["status"] == "failed"
        assert failed
        assert terminal["content"]["recording_integrity"] == "incomplete"
        original = await db.get_client_submission(sid, "original")
        opening, = original["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("unknown", None)
        proof = next(row for row in await db.load_messages(sid) if row["type"] == "result")["tool_input"]["acp_resume_exit"]
        assert (proof["owner_session_id"], proof["stop_reason"]) == (sid, response)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        assert verify_main(backup) == CURRENT_VERSION


async def test_acp_complete_success_cannot_keep_its_exit_after_losing_the_opening_response(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "original", "Prove a complete opening"))[-1]
        assert terminal["content"]["status"] == "success" and terminal["content"]["recording_integrity"] == "complete"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','unknown',"
                "'$[0].stop_reason',NULL,'$[0].acceptance_source',NULL) WHERE session_id=? AND request_id=?",
                (sid, terminal["request_id"]),
            )
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
            verify_main(backup)


@pytest.mark.parametrize("closure", ["stop", "revocation", "deadline"])
async def test_acp_config_waiting_for_write_lock_cannot_outlive_authority(acp_peer, closure):
    work = acp_peer
    bound, release = asyncio.Event(), asyncio.Event()
    authorized = True
    evidence = []

    async def check():
        if not authorized:
            raise PermissionError("fixture authorization revoked")

    async def record(item):
        evidence.append(item)
        if item.thread_id is not None:
            bound.set()
            await release.wait()

    run = get_harness(BACKEND).create_run(RunConfig(model="different-model", mcp_servers=[], authorize_spawn=check))
    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    starting = asyncio.create_task(run.start("Should stay unwritten", str(work)))
    try:
        await asyncio.wait_for(bound.wait(), 3)
        # Hold the original writer while the validated ACP config frame queues.
        async with run._write_lock:
            release.set()
            await asyncio.sleep(0)
            if closure == "stop":
                run.close_admission()
            elif closure == "revocation":
                authorized = False
            else:
                run.bind_turn_deadline(time.monotonic() - 1)
        expected = {"stop": RuntimeError, "revocation": PermissionError, "deadline": HarnessDeadlineExceeded}[closure]
        with pytest.raises(expected):
            await asyncio.wait_for(starting, 3)
    finally:
        release.set()
        await run.stop()
        await asyncio.gather(starting, return_exceptions=True)
    assert [frame["method"] for frame in _wire(work) if frame.get("method")] == ["initialize", "session/new", "session/close"]
    assert all(item.state == "not_sent" and item.rpc_id is None for item in evidence)


@pytest.mark.parametrize("prompt,expected", [("fixture permission", "success"), ("fixture unknown request", "failed")])
async def test_acp_server_requests_fail_closed(acp_installation, prompt, expected):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "policy", prompt)
        assert frames[-1]["content"]["status"] == expected, frames
        if expected == "success":
            assert any(frame.get("response") == {"outcome": {"outcome": "cancelled"}} for frame in _wire(work))
        else:
            assert any(frame.get("code") == -32601 for frame in _wire(work))


@pytest.mark.parametrize("may_have_written", [False, True], ids=["not-written", "may-have-written"])
async def test_acp_records_reply_failure_alongside_the_original_protocol_failure(
    acp_installation, monkeypatch, may_have_written,
):
    boot, db, work, agent_id = acp_installation
    fail, write_frame = HarnessRun.fail_stream, HarnessRun._write_control_frame

    def expire_after_protocol_failure(run, code, detail, **kwargs):
        fail(run, code, detail, **kwargs)
        if code == "native_protocol_failed":
            run._retirement_control_until = asyncio.get_running_loop().time()

    async def hold_error_reply_drain(run, data, **kwargs):
        frame = json.loads(data)
        if frame.get("id") != 12 or frame.get("error", {}).get("code") != -32601:
            await write_frame(run, data, **kwargs)
            return
        stdin = run._process.stdin

        async def block_drain():
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(stdin, "drain", block_drain)
            await write_frame(run, data, **kwargs)

    if may_have_written:
        monkeypatch.setattr(HarnessRun, "_write_control_frame", hold_error_reply_drain)
    else:
        monkeypatch.setattr(HarnessRun, "fail_stream", expire_after_protocol_failure)

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "policy", "fixture unknown request")
        dispatch = await db.get_client_submission(sid, "policy")
        saved = await db.get_committed_terminal(sid, dispatch["request_id"])
        assert frames[-1]["content"]["status"] == "failed"
        assert saved["recording_issues"]["native_protocol_failed"] == 1
        assert saved["recording_issues"]["native_response_failed"] == 1
        locations = [loc for loc in saved["recording_locations"] if loc["kind"] == "native_response_failed"]
        assert [location["reply_may_have_written"] for location in locations] == [may_have_written]
        diagnostics = [frame.get("code") for frame in frames if frame["type"] == "recovery"]
        assert "native_protocol_failed" in diagnostics and "native_response_failed" not in diagnostics
    assert any(frame.get("code") == -32601 for frame in _wire(work)) == may_have_written


async def test_acp_saves_reply_write_counts_when_diagnostic_locations_fill(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    write_frame, queue_reply = HarnessRun._write_control_frame, HarnessRun.queue_native_reply
    reply_owner = None
    refused = []
    last_id = 84

    async def hold_written_reply(run, data, **kwargs):
        nonlocal reply_owner
        frame = json.loads(data)
        if frame.get("id") != 12 or frame.get("error", {}).get("code") != -32601:
            await write_frame(run, data, **kwargs)
            return
        reply_owner = run
        process = run._process
        assert process is not None and process.stdin is not None and process.stdout is not None
        burst = "".join(json.dumps({"jsonrpc": "2.0", "id": request_id,
                                   "method": "session/request_permission", "params": {"sessionId": NATIVE_SESSION}}) + "\n"
                        for request_id in range(13, last_id + 1))

        async def block_drain():
            process.stdout.feed_data(burst.encode())
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(process.stdin, "drain", block_drain)
            await write_frame(run, data, **kwargs)

    def close_after_burst(run, request, data, *, terminal):
        queued = queue_reply(run, request, data, terminal=terminal)
        if run is reply_owner:
            if not queued:
                refused.append(request.request_id)
            if request.request_id == last_id:
                run._retirement_control_until = asyncio.get_running_loop().time()
        return queued

    monkeypatch.setattr(HarnessRun, "_write_control_frame", hold_written_reply)
    monkeypatch.setattr(HarnessRun, "queue_native_reply", close_after_burst)

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "saturated-replies", "fixture unknown request")
        dispatch = await db.get_client_submission(sid, "saturated-replies")
        saved = await db.get_committed_terminal(sid, dispatch["request_id"])

    assert reply_owner is not None and reply_owner.retirement_state == "proven"
    assert not reply_owner._question_replies
    assert refused == list(range(76, last_id + 1))
    assert frames[-1]["content"]["status"] == "failed"
    diagnostics = [frame["code"] for frame in frames if frame["type"] == "recovery" and "code" in frame]
    assert "native_protocol_failed" in diagnostics and "native_response_failed" not in diagnostics
    assert sum(frame.get("code") == -32601 for frame in _wire(work)) == 1
    assert not any(frame.get("response") == {"outcome": {"outcome": "cancelled"}} for frame in _wire(work))
    locations = saved["recording_locations"]
    assert len(locations) == 8 and locations[0]["kind"] == "native_protocol_failed"
    assert all(location["reply_may_have_written"] is False for location in locations[1:])
    assert saved["recording_issues"]["native_response_failed"] == 73
    assert saved["recording_issues"]["native_response_failed_not_written"] == 72
    assert saved["recording_issues"]["native_response_failed_may_have_written"] == 1


async def test_acp_repeated_permission_frame_after_reply_is_not_answered_twice(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "permission-replay", "fixture repeated permission")
        assert frames[-1]["content"]["status"] == "success", frames
        assert [frame["permission_reply"] for frame in _wire(work) if "permission_reply" in frame] == [12, 13]


async def test_provider_auth_refusal_uses_host_sign_in_guidance(acp_installation):
    boot, db, work, agent_id = acp_installation
    (work / "auth-required").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "login", "Hello")
        terminal = frames[-1]["content"]
        assert terminal["code"] == terminal["provider_code"] == "auth_error", frames
        assert "running agy as the account that runs the Octopus service" in terminal["message"]
        assert "Authentication required" in terminal["message"]
        assert not [frame for frame in _wire(work) if frame.get("method") == "session/prompt"]
        assert (await db.get_client_submission(sid, "login"))["native_inputs"][0]["state"] == "not_sent"


async def test_generic_rpc_error_preserves_code_without_exposing_structured_credential(acp_installation):
    boot, _, work, agent_id = acp_installation
    (work / "unavailable").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "unavailable", "Hello", match_request=True)
        second = await _turn(address, sid, "still-unavailable", "Try again", match_request=True)
        outcomes = [frames[-1]["content"] for frames in (first, second)]
        for outcome in outcomes:
            assert outcome["code"] == "preparation_failed" and outcome["provider_code"] == "-32000"
            assert outcome["message"].count("Workspace unavailable") == 1
        assert outcomes[0]["request_id"] != outcomes[1]["request_id"]
        assert outcomes[0]["message"] == outcomes[1]["message"]
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        messages = exported.json()["messages"]
        assert [row["content"] for row in messages if row["type"] == "result"] == outcomes
        visible = json.dumps([first, second, messages])
        assert "Workspace unavailable" in visible and "Retry from a workspace" in visible
        assert "fixture-opaque-provider-value-391a" not in visible
        assert not any(event.get("method") == "session/prompt" for event in _wire(work))


async def test_acp_uses_latest_model_snapshot_after_native_id_commit(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    (work / "config-drift").touch()
    original = db.record_native_input

    async def record(session, request, evidence, **kwargs):
        if evidence.state == "not_sent" and evidence.thread_id is not None:
            async with asyncio.timeout(3):
                while not any(event.get("config_update_seen") for event in _wire(work)):
                    await asyncio.sleep(.01)
        return await original(session, request, evidence, **kwargs)

    monkeypatch.setattr(db, "record_native_input", record)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture")
        terminal = (await _turn(address, sid, "configured", "Use the selected model"))[-1]
        assert terminal["content"]["status"] == "success", terminal
        assert [event["model"] for event in _wire(work) if "prompt" in event] == ["fixture"]


async def test_acp_answer_selection_keeps_redacting_the_original_stream(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    (work / "credential-split-at-answer").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "split-at-answer", "fixture standard child tools")
        assert frames[-1]["content"]["status"] == "success"
        saved = await db.load_messages(sid)
        assert "fake-fixture-credential" not in json.dumps([frames, saved])
        assert any("Safe suffix." in str(row["content"]) for row in saved)
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == "[redacted]"


@pytest.mark.parametrize("close", [True, False])
@pytest.mark.parametrize(("context", "answer"), [
    ("plain", "Run auth"), ("thinking", "key"), ("late", "Run auth"),
    ("split", "Run [redacted]"),
])
async def test_acp_normal_answer_is_independent_of_close_ack(acp_installation, monkeypatch, close, context, answer):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    if not close:
        (work / "no-close-capability").touch()
    if context in {"late", "split"}:
        seal = AntigravityDriver._seal_answer
        stop = HarnessRun._stop_process

        def selected(driver):
            events = seal(driver)
            (work / "answer-selected").touch()
            return events

        async def wait_for_written_tail(run):
            async with asyncio.timeout(4):
                while not (work / "wrote-answer-tail").exists():
                    await asyncio.sleep(.01)
            await stop(run)

        monkeypatch.setattr(AntigravityDriver, "_seal_answer", selected)
        monkeypatch.setattr(HarnessRun, "_stop_process", wait_for_written_tail)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "answer-close", f"fixture answer without close: {context}")
        assert frames[-1]["content"]["status"] == "success"
        assert "fixture-across-boundary" not in json.dumps([frames, await db.load_messages(sid)])
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == answer


@pytest.mark.parametrize("child_state", ["running", "idle"])
async def test_acp_root_response_at_eof_requires_child_completion(acp_installation, monkeypatch, child_state):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "root-then-child-eof", f"fixture root response then child EOF {child_state}")
        terminal = frames[-1]
        idle = child_state == "idle"
        assert terminal["content"]["status"] == ("success" if idle else "failed")
        assert terminal["content"]["native_stop_reason"] == "end_turn"
        result = await db.read_session_result(sid, terminal["request_id"])
        assert result.reply_text() == "Root answer preserved."
        cards = [frame for frame in frames if frame.get("task_id") == "eof-child"]
        assert cards[-1]["status"] == ("completed" if idle else "unknown")
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"
        if not idle:
            thought, = [row for row in await db.load_messages(sid) if row["type"] == "thinking"]
            assert thought["content"] == "Child work about [redacted]"


@pytest.mark.parametrize("stop_reason", ["end_turn", "max_tokens", "max_turn_requests"])
async def test_acp_eof_closes_observations_with_the_last_proved_disposition(acp_installation, monkeypatch, stop_reason):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "child-eof", f"fixture standard child EOF {stop_reason}")
        assert frames[-1]["content"]["status"] == "failed"
        cards = {event["name"]: event for event in frames if event["type"] == "subagent"}
        first, second = cards["First work"], cards["Second work"]
        assert first["description"] == "Previous assignment"
        second_status = "completed" if stop_reason == "end_turn" else "unknown"
        second_states = [event["status"] for event in frames if event.get("task_id") == "second-child"]
        assert second_states == [second_status, "unknown", second_status]
        for opening, status, reason, title in ((first, "unknown", None, "ACP child session"),
                                                (second, second_status, stop_reason, "Second work")):
            detail_url = f"/api/sessions/{sid}/native-details/{opening['seq']}"
            response = await client.get(detail_url)
            assert response.status_code == 200, response.text
            child = response.json()["child"]
            assert (child["name"], child["status"], child.get("stop_reason")) == (title, status, reason)
            assert child["description"] == ""
            observation = child["runtime_metadata"]["record"]["observation"]
            assert observation["observation_status"] == "closed"


async def test_acp_root_response_waits_for_original_questions_and_follow_up(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "late-questions", "fixture standard child questions after reply")
        assert frames[-1]["content"]["status"] == "success"
        assert any(event.get("output") == "Child processed reply" for event in frames)
        assert any(event.get("content") == "Root processed reply" for event in frames)
        responses = [i for i, frame in enumerate(_wire(work)) if frame.get("response") == {"outcome": {"outcome": "cancelled"}}]
        assert len(responses) == 2
        assert max(responses) < next(i for i, frame in enumerate(_wire(work)) if frame.get("method") == "session/close")


async def test_acp_cleared_child_state_does_not_release_normal_completion(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "state-gap", "fixture child loses state after root response")
            prefix = await _events(socket, lambda event: event.get("task_id") == "state-gap-child"
                                   and event.get("status") == "unknown")
            run = managers[0].get_session(sid)._run.backend
            try:
                assert not run._driver.completion_candidate
                assert run.admission_closed_at is None
                assert not any(frame.get("method") == "session/close" for frame in _wire(work))
            finally:
                (work / "release-child-idle").touch()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert all(event["type"] != "result" for event in prefix)
        assert any(event.get("task_id") == "state-gap-child" and event.get("status") == "completed" for event in frames)
        assert frames[-1]["content"]["status"] == "success"


@pytest.mark.parametrize("close", [True, False], ids=["negotiated", "absent"])
async def test_acp_stop_answers_original_requests_while_parent_closes(acp_installation, monkeypatch, close):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    if not close:
        (work / "no-close-capability").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "retirement-requests", "fixture standard retirement requests")
            prefix = await _events(socket, lambda event: event.get("content") == "Ready for retirement")
            await _stop(socket, sid, prefix)
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert terminal["content"]["status"] == "interrupted"
        wire = _wire(work)
        assert [frame["session"] for frame in wire if frame.get("method") == "session/close"] == ([NATIVE_SESSION] if close else [])
        assert [(frame["disposition_request"], frame["disposition"]) for frame in wire if "disposition_request" in frame] == [
            (140, {"outcome": {"outcome": "cancelled"}}), (141, {"action": "cancel"}),
        ]


async def test_acp_eof_records_an_original_response_that_could_not_start(acp_installation, monkeypatch):
    from server.runtime_record_reads import RuntimeRecordError

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "disconnected-response", "fixture response followed by EOF")
            await _events(socket, lambda event: event.get("task_id") == "disconnected-child")
            run = managers[0].get_session(sid)._run.backend
            assert run is not None
            async with run._write_lock:
                (work / "release-request-before-eof").touch()
                async with asyncio.timeout(5):
                    while run.connection is not None:
                        await asyncio.sleep(.01)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        terminal = frames[-1]["content"]
        assert terminal["status"] == "failed" and terminal["recording_issues"]["native_response_failed_not_written"] == 1
        rows = await db.load_messages(sid, include_terminal_identity=True)
        result, = [row for row in rows if row["type"] == "result"]
        evidence = result["tool_input"]["native_response_evidence"]
        fact, = evidence["current"]
        assert (fact["rpc_id"], fact["session_id"], fact["local_choice"], fact["protocol_action"], fact["delivery"]) == (
            147, "disconnected-child", "cancelled", None, "not_written",
        )
        assert evidence["version"] == 1 and fact["attempt_id"] == result["tool_input"]["attempt_context"]["attempt_id"]
        assert not any(frame.get("response") is not None for frame in _wire(work))
        payload = {"name": "Raw response evidence", "working_dir": str(work), "backend": BACKEND,
                   "typed_transcript": True, "messages": rows}
        copied = await client.post("/api/sessions/import", json=payload)
        assert copied.status_code == 201, copied.text
        copied_id = copied.json()["id"]
        copied_rows = await db.load_messages(copied_id, include_terminal_identity=True)
        copied_terminal, = [row for row in copied_rows if row["type"] == "result"]
        assert copied_terminal["tool_input"]["native_response_evidence"] == evidence

        form = {**fact, "method": "elicitation/create", "local_choice": "unsupported", "delivery": "drained"}
        conflicting = [{**form, "protocol_action": action} for action in ("error", "cancel")]
        other_key = "0" * 64 if fact["rpc_key"] != "0" * 64 else "1" * 64
        conflicting_id = [conflicting[0], {**conflicting[1], "rpc_key": other_key}]
        prior = {"request_id": terminal["request_id"], "attempt_id": "previous-attempt",
                 "replies": [{**reply, "attempt_id": "previous-attempt", "connection_generation": "previous-connection"}
                             for reply in conflicting]}
        for invalid in (
            {**evidence, "current": [{**fact, "attempt_id": "another-attempt"}]},
            {**evidence, "current": [{**fact, "protocol_action": "cancelled"}]},
            {**evidence, "current": conflicting},
            {**evidence, "current": conflicting_id},
            {**evidence, "prior": [prior]},
            {**evidence, "prior": [{**prior, "replies": [prior["replies"][0], {**prior["replies"][1], "rpc_key": other_key}]}]},
        ):
            wrong_inputs = {**result["tool_input"], "native_response_evidence": invalid}
            rejected = await client.post("/api/sessions/import", json={
                **payload, "messages": [{**row, "tool_input": wrong_inputs} if row is result else row for row in rows],
            })
            assert rejected.status_code == 400 and rejected.json()["detail"] == "invalid_runtime_record", rejected.text
            values = (json.dumps(wrong_inputs), copied_id, result["seq"])
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
                assert verify_main(reader) == CURRENT_VERSION
                reader.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", values)
                with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                    verify_main(reader)
                reader.rollback()
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", values)
            try:
                with pytest.raises(RuntimeRecordError):
                    await db.load_messages(copied_id)
                assert (await db.read_session_result(copied_id, terminal["request_id"])).missing == "answer_reference_invalid"
            finally:
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                     (json.dumps(result["tool_input"]), copied_id, result["seq"]))

        duplicate_status = '{"status":"success",' + json.dumps(result["content"])[1:]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            reader.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                           (duplicate_status, copied_id, result["seq"]))
            with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                verify_main(reader)
            reader.rollback()
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                             (duplicate_status, copied_id, result["seq"]))
        try:
            with pytest.raises(RuntimeRecordError):
                await db.get_committed_terminal(copied_id, terminal["request_id"])
            with pytest.raises(RuntimeRecordError):
                await db.load_messages(copied_id)
        finally:
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                                 (json.dumps(result["content"]), copied_id, result["seq"]))


async def test_acp_failed_retirement_closes_cards_before_waiting_on_publication(acp_installation, monkeypatch):
    from server import monitor
    from server.sessions import publication

    metrics, diagnostics = [], []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(publication, "_MAX_PUBLICATIONS", 1)
    boot, db, work, agent_id = acp_installation
    publication_entered, release_publication = asyncio.Event(), asyncio.Event()
    force_failure, cleanup_failed = asyncio.Event(), asyncio.Event()
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")

    async def fail_retirement(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            await force_failure.wait()
            raise failure

    def observe_fatal(error, *, diagnostic):
        assert error is failure
        key, detail = diagnostic
        assert key == "OCTOPUS_AGY_ATTEMPT"
        diagnostics.append(json.loads(detail))
        cleanup_failed.set()

    async def block_publication(frame):
        if frame.get("task_id") == "first-child" and not publication_entered.is_set():
            publication_entered.set()
            await release_publication.wait()

    monkeypatch.setattr(HarnessRun, "_stop_process", fail_retirement)
    monkeypatch.setattr(db.health, "fail", observe_fatal)
    async with boot(lambda manager: manager.on_broadcast("slow subscriber", block_publication)) as (client, address):
        sid = await _conversation(client, work, agent_id)
        try:
            async with connect(address) as socket:
                await _send(socket, sid, "retirement-with-pending-publication", "fixture standard child EOF")
                started = (await _events(socket, lambda frame: frame["type"] == "attempt_started"))[-1]
                await asyncio.wait_for(publication_entered.wait(), 4)
                force_failure.set()
                await asyncio.wait_for(cleanup_failed.wait(), 4)
                assert not release_publication.is_set()
                assert not [event for event in metrics if event.kind == "antigravity_attempt"]
                detail, = diagnostics
                assert detail["owner_failed"] and detail["resource_state"] == "failed"
                assert detail["request_id"] == started["request_id"]
                assert detail["attempt_id"] == started["attempt_id"]
                rows = await db.load_messages(sid)
                states = {}
                for row in rows:
                    if row["type"] == "native_subagent":
                        record = row["runtime_metadata"]["record"]
                        states[record["source"]["session_id"]] = record["observation"]
                assert (states["first-child"]["status"], states["first-child"]["observation_status"]) == ("unknown", "closed")
                assert (states["second-child"]["status"], states["second-child"]["observation_status"]) == (
                    "completed", "closed",
                )
        finally:
            force_failure.set()
            release_publication.set()


@pytest.mark.parametrize(
    ("cross_overall", "retirement_fails", "expected"),
    [
        ("never", True, ("idle", 10)),
        ("before_close", False, ("overall", 30)),
        ("before_close", True, ("overall", 30)),
        ("while_retiring", False, ("idle", 10)),
        ("while_retiring", True, ("idle", 10)),
    ],
)
async def test_acp_retirement_preserves_deadline_at_close(
    acp_installation, acp_deadline_clock, monkeypatch, cross_overall, retirement_fails, expected,
):
    from server import monitor

    samples, diagnostics = [], []
    monkeypatch.setattr(monitor, "record", samples.append)
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", 30)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    failed = asyncio.Event()
    original_stop = HarnessRun._stop_process
    stop_on_timeout = owner_runtime.OwnerRuntime._stop_timed_out_attempt
    failure = RuntimeError("Fixture could not confirm original group retirement")
    watchdog = []

    async def stop(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            if cross_overall == "while_retiring":
                assert execution.attempt.clock.closed_at < execution.settlement.overall_deadline
                acp_deadline_clock.offset = execution.settlement.overall_deadline + 1 - time.monotonic()
            if retirement_fails:
                raise failure

    async def close_at_boundary(runtime, active, reason):
        watchdog.append(reason)
        if cross_overall == "before_close":
            acp_deadline_clock.offset = active.settlement.overall_deadline + 1 - time.monotonic()
        await stop_on_timeout(runtime, active, reason)

    def fatal(error, *, diagnostic):
        assert error is failure
        diagnostics.append(json.loads(diagnostic[1]))
        failed.set()

    monkeypatch.setattr(HarnessRun, "_stop_process", stop)
    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_stop_timed_out_attempt", close_at_boundary)
    monkeypatch.setattr(db.health, "fail", fatal)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "idle-with-failed-retirement", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        execution = owner.runtime.current
        acp_deadline_clock.offset = execution.attempt.clock.idle_deadline + 1 - time.monotonic()
        owner.wake()
        def attempts():
            return [event for event in samples if event.kind == "antigravity_attempt" and event.session_id == sid]

        if retirement_fails:
            await asyncio.wait_for(failed.wait(), 4)
            assert not attempts()
            detail, = diagnostics
            assert detail["error_code"] == "turn_timeout" and detail["resource_state"] == "failed"
        else:
            frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            assert frames[-1]["content"]["code"] == "turn_timeout"
            sample, = attempts()
            detail = sample.detail
            assert detail["resource_state"] == "proven"
        assert watchdog == [("idle", 10)]
        assert (detail["end_reason"], detail["timeout_limit_seconds"]) == expected


@pytest.mark.parametrize(
    "ending", ["proven", "failed", "owner_cancelled", "stop_proven", "stop_failed", "stop_after_eof"],
)
async def test_acp_deadline_reason_survives_late_eof_and_retirement(
    acp_installation, acp_deadline_clock, monkeypatch, ending,
):
    from server import monitor

    retirement_fails = ending in {"failed", "owner_cancelled", "stop_failed", "stop_after_eof"}
    stop_on_open_attempt = ending in {"stop_proven", "stop_failed"}
    accepted_stop = stop_on_open_attempt or ending == "stop_after_eof"
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    blocked, release, fatal = asyncio.Event(), asyncio.Event(), asyncio.Event()
    diagnostics, samples = [], []
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")

    async def stop(run):
        await original_stop(run)
        if retirement_fails and isinstance(run._driver, AntigravityDriver):
            raise failure

    def observe_fatal(error, *, diagnostic):
        assert error is failure
        key, detail = diagnostic
        assert key == "OCTOPUS_AGY_ATTEMPT"
        diagnostics.append(json.loads(detail))
        fatal.set()

    monkeypatch.setattr(HarnessRun, "_stop_process", stop)
    monkeypatch.setattr(db.health, "fail", observe_fatal)
    monkeypatch.setattr(monitor, "record", samples.append)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        handle = manager._handle_stream_event

        async def hold_observation(session, attempt, event):
            if event.subagent is not None and event.subagent.task_id == "deadline-child" and not blocked.is_set():
                blocked.set()
                await release.wait()
            return await handle(session, attempt, event)

        monkeypatch.setattr(manager, "_handle_stream_event", hold_observation)
        sid = await _conversation(client, work, agent_id)
        try:
            await _send(socket, sid, "late-acp-eof", "fixture child activity deadline after root")
            await asyncio.wait_for(blocked.wait(), 3)
            owner = manager._session_owners[id(manager.get_session(sid))]
            attempt = owner.runtime.current.attempt
            run = attempt.backend
            driver = run._driver
            async with asyncio.timeout(3):
                while driver._main_stop_reason != "end_turn":
                    await asyncio.sleep(.01)
            acp_deadline_clock.offset = 12
            if not stop_on_open_attempt:
                (work / "finish-activity-fixture").touch()
                async with asyncio.timeout(3):
                    while driver._children.get("deadline-child").foreground_pending:
                        await asyncio.sleep(.01)
                (work / "disconnect-activity-fixture").touch()
                async with asyncio.timeout(3):
                    while run.retirement_state != ("failed" if retirement_fails else "proven"):
                        await asyncio.sleep(.01)
            stopping = None
            if accepted_stop:
                was_closed = attempt.clock.closed_at
                stopping = asyncio.create_task(manager.interrupt(sid))
                async with asyncio.timeout(3):
                    while not owner.stop_waiting:
                        await asyncio.sleep(.01)
                if was_closed is not None:
                    assert attempt.clock.closed_at == was_closed
                else:
                    assert run.native_end_reason == "user_stop"
            assert attempt.clock.idle_expired_at(attempt.clock.closed_at)
            if ending == "owner_cancelled" or accepted_stop:
                owner.task.cancel()
                await asyncio.gather(owner.task, return_exceptions=True)
            if stopping is not None:
                with pytest.raises(SessionOwnerUnavailable):
                    await stopping
        finally:
            release.set()

        if retirement_fails:
            await asyncio.wait_for(fatal.wait(), 4)
            detail, = diagnostics
            assert detail["resource_state"] == "failed"
            assert detail["native_stop_reason"] == "end_turn"
            assert detail["attempt_id"] == attempt.attempt_id
            expected = ("native_retirement_failed", "native_retirement_failed", None) if stop_on_open_attempt else (
                "turn_timeout", "idle", 10
            )
            assert (detail["error_code"], detail["end_reason"], detail["timeout_limit_seconds"]) == expected
        elif stop_on_open_attempt:
            await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 4)
            sample, = [event for event in samples if event.kind == "antigravity_attempt" and event.session_id == sid]
            assert sample.error_code == sample.detail["end_reason"] == "session_owner_failed"
            assert sample.detail["resource_state"] == "proven" and sample.detail["timeout_limit_seconds"] is None
        else:
            frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            assert frames[-1]["content"]["code"] == "turn_timeout"


@pytest.mark.parametrize("resource_state", ["proven", "failed", "unconfirmed"])
async def test_acp_owner_failure_reports_original_resource_retirement(acp_installation, monkeypatch, resource_state):
    from server import monitor
    from server.sessions import ownership

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    working, release = asyncio.Event(), asyncio.Event()
    boot, db, work, agent_id = acp_installation
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")
    fatal, diagnostics = [], []
    if resource_state == "unconfirmed":
        monkeypatch.setattr(ownership, "_BACKEND_RETIRE_TIMEOUT", 1.5)

    async def gate_retirement(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            working.set()
            await release.wait()
            if resource_state == "failed":
                raise failure

    monkeypatch.setattr(HarnessRun, "_stop_process", gate_retirement)
    def observe_fatal(error, *, diagnostic):
        fatal.append(error)
        diagnostics.append(json.loads(diagnostic[1]))

    monkeypatch.setattr(db.health, "fail", observe_fatal)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "owner-failure-with-active-acp", "fixture child activity deadline after root")
        frames = await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        started = next(frame for frame in frames if frame["type"] == "attempt_started")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        run = owner.runtime.current.attempt.backend
        async with asyncio.timeout(2):
            while run._driver._main_stop_reason != "end_turn":
                await asyncio.sleep(.01)
        owner.task.cancel()
        try:
            await asyncio.wait_for(working.wait(), 3)
            assert not [event for event in metrics if event.kind == "antigravity_attempt"]
            if resource_state == "proven":
                paused = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert paused["paused"]
                await _events(socket, lambda frame: frame.get("dispatch_state") == paused)
            if resource_state == "unconfirmed":
                await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 3)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 3)
        samples = [event.detail for event in metrics if event.kind == "antigravity_attempt"]
        if resource_state == "proven":
            assert not diagnostics
            detail, = samples
        else:
            assert not samples
            detail, = diagnostics
        assert detail["request_id"] == started["request_id"]
        assert detail["attempt_id"] == started["attempt_id"]
        assert detail["resource_state"] == resource_state and detail["owner_failed"]
        assert detail["native_stop_reason"] == "end_turn"
        if resource_state == "unconfirmed":
            await asyncio.wait_for(run.wait_retirement(), 2)
            assert len(fatal) == 1 and isinstance(fatal[0], TimeoutError)
        else:
            assert fatal == ([failure] if resource_state == "failed" else [])


@pytest.mark.parametrize("proof_finishes", [True, False])
async def test_acp_failed_retirement_joins_matched_input_proof_without_waiting_for_eof(
    acp_peer, monkeypatch, proof_finishes,
):
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    run.bind_completion_owner()
    observed, release, retiring = asyncio.Event(), asyncio.Event(), asyncio.Event()
    accepted = []
    original_stop = run._stop_process

    async def record(evidence):
        if evidence.state == "accepted":
            observed.set()
            await release.wait()
            accepted.append(evidence)

    async def fail_before_reader_join():
        retiring.set()
        raise RuntimeError("Fixture could not join the original reader")

    run.bind_input_recorder(record)
    monkeypatch.setattr(run, "_stop_process", fail_before_reader_join)
    if not proof_finishes:
        monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture proof before failed retirement", str(work))
            while not run._driver.completion_candidate:
                await asyncio.sleep(0)
            run.retire("user_stop")
            await retiring.wait()
            assert observed.is_set() and not run._stream_closed
            if proof_finishes:
                release.set()
            events = [event async for event in run.stream()]
            assert [proof.stop_reason for proof in accepted] == (["end_turn"] if proof_finishes else [])
            assert run.protocol_issues.get("native_input_recording_failed", 0) == (0 if proof_finishes else 1)
            assert events[-1].error_code == "native_retirement_failed"
            assert run._stdout_task is not None and not run._stdout_task.done()
    finally:
        release.set()
        await original_stop()


@pytest.mark.parametrize("batch_pending,collection_timeout", [(False, False), (True, False), (True, True)])
async def test_acp_failed_retirement_freezes_cards_while_the_pipe_is_still_open(
    acp_peer, monkeypatch, batch_pending, collection_timeout,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    original_stop = run._stop_process
    parsed, release_batch = asyncio.Event(), asyncio.Event()

    async def record(_):
        pass

    async def fail_before_reader_join():
        raise RuntimeError("Fixture could not join the original reader")

    run.bind_tool_context("request", "attempt")
    run.bind_input_recorder(record)
    if collection_timeout:
        monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
    else:
        monkeypatch.setattr(run, "_stop_process", fail_before_reader_join)
    if batch_pending:
        emit = run.emit_event

        async def block_batch_after_body(event):
            await emit(event)
            if event.text_purpose == "child" and event.content == "Before cutoff auth":
                parsed.set()
                await release_batch.wait()

        monkeypatch.setattr(run, "emit_event", block_batch_after_body)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture retirement batch cutoff" if batch_pending else "fixture retirement cutoff", str(work))
            opening = run.stream()
            while (event := await anext(opening)).subagent is None:
                pass
            assert event.subagent.task_id == "before-cutoff" and event.subagent.status == "running"
            if batch_pending:
                await parsed.wait()
            else:
                while (event := await anext(opening)).content != "Reader reached cutoff fixture.":
                    pass
            run.retire("user_stop")
            if collection_timeout:
                await run.wait_retirement()
            else:
                with pytest.raises(RuntimeError, match="could not join the original reader"):
                    await run.wait_retirement()
            while not run._stream_closed:
                await asyncio.sleep(0)
            if not collection_timeout:
                assert run._stdout_task is not None and not run._stdout_task.done()
                first_late_line = run._stdout_line_number + 1
                (work / "release-after-cutoff").touch()
                release_batch.set()
                while run._stdout_line_number < first_late_line + 1:
                    await asyncio.sleep(.01)
            remaining = [event async for event in opening]
            bodies = [event for event in remaining if event.text_purpose == "child"]
            assert [event.content for event in bodies] == (
                ["Before cutoff auth", ". Released."] if batch_pending else ["Before cutoff [redacted]"]
            )
            tool, = [event for event in remaining if event.type == "tool_use"]
            assert tool.tool_name == "Before cutoff tool" and tool.identity_checked
            closure = [event for event in remaining if event.subagent is not None]
            assert [(item.subagent.task_id, item.work_observation.status) for item in closure] == [("before-cutoff", "unknown")]
            failure, = [event for event in remaining if event.error_code == (
                "native_collection_incomplete" if collection_timeout else "native_retirement_failed"
            )]
            assert remaining.index(bodies[0]) < remaining.index(tool) < remaining.index(closure[0]) < remaining.index(failure)
    finally:
        release_batch.set()
        await original_stop()


@pytest.mark.parametrize("cutoff", [False, True])
async def test_acp_oversized_retirement_body_preserves_only_the_accepted_prefix(acp_peer, monkeypatch, cutoff):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    last_preview, release = asyncio.Event(), asyncio.Event()
    emit = run.emit_event
    stop_process = run._stop_process

    async def record(_):
        pass

    async def hold_before_complete_body(event):
        await emit(event)
        if cutoff and event.type == "text_delta" and (event.content or "").startswith("🎈"):
            last_preview.set()
            await release.wait()

    async def fail_before_reader_join():
        raise RuntimeError("Fixture could not join the original reader")

    run.bind_input_recorder(record)
    monkeypatch.setattr(run, "emit_event", hold_before_complete_body)
    if cutoff:
        monkeypatch.setattr(run, "_stop_process", fail_before_reader_join)
    try:
        async with asyncio.timeout(8):
            await run.start("fixture oversized retirement body", str(work))
            if cutoff:
                await last_preview.wait()
                run.retire("user_stop")
            events = [event async for event in run.stream()]
            if cutoff:
                with pytest.raises(RuntimeError, match="could not join the original reader"):
                    await run.wait_retirement()
            else:
                await run.wait_retirement()
        assert [event.content for event in events if event.type == "text"] == ["Retained prefix."]
        assert [event.content for event in events if event.type == "tool_result"] == ["Retained tool output"]
        closed, = [event for event in events if event.work_observation is not None
                   and event.work_observation.observation_status == "closed"]
        failure, = [event for event in events if event.type == "collection_error"]
        assert events.index(closed) < events.index(failure)
        assert failure.error_code == ("native_retirement_failed" if cutoff else "native_output_overflow")
        assert run.protocol_issues["native_output_overflow"] == 1
    finally:
        release.set()
        await stop_process()
