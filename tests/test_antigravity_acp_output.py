"""ACP output recording, saved presentation and redaction."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server.config import settings
from server.harness import (
    antigravity_acp,
    get_harness,
)
from server.process_groups import group_exists
from server.session_results import LiveReply
from server.showme_ai import resolve_showme_reference
from server.storage_verification import verify_main
from tests.accounts import create_account
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _attempt_metrics,
    _conversation,
    _events,
    _rewind_at_latest_user,
    _send,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.browser_message_samples import message_array_bytes


async def test_antigravity_session_only_usage_stays_unattributed_across_cold_resume(acp_installation, monkeypatch):
    from server import monitor

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    boot, db, work, agent_id = acp_installation
    (work / "fixture-agent-version").write_text("1.5.28")
    (work / "replay-context-usage").touch()
    async with boot(mcp=False) as (client, address):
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

    async with boot(mcp=False) as (client, address):
        resumed = await _turn(address, sid, "resume-usage", "fixture replay context usage")
        assert resumed[-1]["content"]["status"] == "success", resumed
        for frames in (first, resumed):
            assert not any(event["type"] == "context_state" for event in frames)
            stored = await db.read_session_result(sid, frames[-1]["request_id"])
            assert stored.reply_text() == "Ordinary model reply" and stored.cost is None

    calls = _wire(work)
    assert sum(frame.get("method") == "session/resume" for frame in calls) == 1
    prompts = [frame for frame in calls if "prompt" in frame]
    assert [frame["model"] for frame in prompts] == ["fixture", "fixture-next"]
    session_metrics = [event for event in metrics if isinstance(event, monitor.Event) and event.session_id == sid]
    # This version has no verified prompt increments. Only the two real
    # prompts may report gaps, never the replayed session or child updates.
    gaps = [row for row in metrics if isinstance(row, monitor.UsageObservation) and row.session_id == sid]
    attempts = _attempt_metrics(metrics, sid)
    assert len(gaps) == len(attempts) == 2
    owner = (await db.get_agent(agent_id))["user_id"]
    for gap, attempt, prompt, frames in zip(gaps, attempts, prompts, (first, resumed), strict=True):
        assert json.loads(gap.source_identity)[2] == prompt["rpc"]
        assert gap == monitor.UsageObservation(
            source_identity=gap.source_identity, completed_at=gap.completed_at, backend=BACKEND,
            user_id=owner, agent_id=agent_id, session_id=sid, request_id=frames[-1]["request_id"],
            attempt_id=attempt.detail["attempt_id"], unit="gap", scope="unverified_version",
        )
    turns = [event for event in session_metrics if event.kind == "turn"]
    assert len(turns) == 2 and all(event.detail["cost"] is None for event in turns)
    request_ids = {first[-1]["request_id"], resumed[-1]["request_id"]}
    token_fields = {"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "total_tokens", "usage"}
    for event in session_metrics:
        detail = event.detail or {}
        if detail.get("request_id") in request_ids or detail.get("request_id") is None:
            assert not token_fields.intersection(detail), event
    async with boot(mcp=False) as (client, _):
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
        assert refused.status_code == 404
        assert "research" not in (await db.get_agent(agent_id))["mcp_servers"]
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
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = (await _turn(address, sid, "first", "Hello ACP"))[-1]
        assert first["content"]["status"] == "success", first["content"]
        assert (await db.read_session_result(sid, first["request_id"])).reply_text() == "Hello from Antigravity"
    if phase == "resume":
        async with boot(mcp=False) as (_, address):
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
    # The cross-client replay records a global 300-second idle timeout.
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 300)
    expected_status = "failed" if scenario == "refusal" else "success"
    managers = []
    async with boot(managers.append, mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "versioned-answer", f"fixture answer {scenario}")
        terminal = frames[-1]
        assert terminal["content"]["status"] == expected_status, frames
        assert terminal["content"]["native_stop_reason"] == ("refusal" if scenario == "refusal" else "end_turn")
        source = terminal["runtime_metadata"]["record"]["source"]
        assert source["kind"] == "acp" and source["session_id"] == NATIVE_SESSION and "turn_id" not in source
        request_id = terminal["request_id"]
        await managers[0].await_session_execution(sid)
        sample, = _attempt_metrics(metrics)
        assert sample.detail["native_stop_reason"] == terminal["content"]["native_stop_reason"]
    async with boot(mcp=False) as (client, _):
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
            activity = terminal["content"]["activity"]
            assert row["content"]["activity"] == activity
            last_activity = activity["last_activity_at"]
            assert datetime.fromisoformat(last_activity).tzinfo is not None
            ids = {sid: "agy-session", request_id: "agy-request", terminal["attempt_id"]: "agy-attempt",
                   source["input_group_id"]: "agy-group", last_activity: "2026-01-01T00:00:00+00:00"}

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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, _):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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


async def test_acp_saves_one_bounded_read_body_when_terminal_update_omits_output(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "bounded-read", "fixture duplicated read output")
        assert frames[-1]["content"]["status"] == "success"
        result = await db.read_session_result(sid, frames[-1]["request_id"])
        assert result.reply_text() == "Read completed"
        live, = [row for row in frames if row["type"] == "tool_patch"]
        capture = live["tool_input"]["output_capture"]["raw_output"]
        assert capture["state"] == "head_tail" and capture["received_chars"] == 28_039
        assert capture["omitted_chars"] > 0
    async with boot(mcp=False) as (client, _):
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        records = exported.json()["messages"]
        assert exported.text.count("Visible tool output") == 1
        patch, = [row for row in records if row["type"] == "tool_patch"]
        assert patch["tool_input"]["output_capture"]["raw_output"] == capture
        body = patch["content"]["raw_output"]
        assert len(json.dumps(body, ensure_ascii=True)) <= 64 * 1024
        assert "Visible tool output" in body and body.endswith("End of tool output")
        link, = patch["content"]["content"]
        assert link["content"]["uri"] == "file:///saved.txt"
        settlement, = [row for row in records if row["type"] == "tool_result"]
        assert settlement["is_error"] is False
        page = await client.get(f"/api/sessions/{sid}/messages", params={
            "view": "browser", "before_seq": settlement["seq"] + 1, "limit": 1,
        })
        assert page.status_code == 200, page.text
        saved, = page.json()["messages"]
        update, = [row for row in saved["tool_context"] if row["seq"] == patch["seq"]]
        detail = await client.get(update["detail_ref"], params={"view": "browser"})
        assert detail.status_code == 200 and detail.json()["content"] == patch["content"]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            verify_main(stored)


async def test_acp_read_keeps_the_prior_content_when_late_named_raw_output_changes(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "divergent", "fixture divergence after duplicated read")
        assert frames[-1]["content"]["status"] == "success"
        rows = await db.load_messages(sid)
        first, latest = [row for row in rows if row["type"] == "tool_patch" and "raw_output" in row["content"]]
        assert len(json.dumps(first["content"]["raw_output"], ensure_ascii=True)) <= 64 * 1024
        assert [entry["content"]["type"] for entry in first["content"]["content"]] == ["resource_link"]
        assert latest["content"]["raw_output"] == "Replacement read output"
        link, text = latest["content"]["content"]
        assert link["content"]["uri"] == "file:///saved.txt"
        assert "Original read head" in text["content"]["text"] and text["content"]["text"].endswith("original read tail")
        assert latest["tool_input"]["output_capture"]["content"]["state"] == "head_tail"


async def test_acp_stopped_read_keeps_its_saved_capture_without_a_tool_settlement(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "read-before-stop", "fixture stop after duplicated read")
        received = await _events(socket, lambda event: event["type"] == "tool_patch")
        assert received[-1]["tool_input"]["output_capture"]["raw_output"]["state"] == "head_tail"
        await _stop(socket, sid, received)
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "interrupted"
    async with boot(mcp=False) as (client, _):
        rows = await db.load_messages(sid)
        patch, = [row for row in rows if row["type"] == "tool_patch"]
        assert not any(row["type"] == "tool_result" for row in rows)
        detail = await client.get(f"/api/sessions/{sid}/messages/{patch['seq']}?view=browser")
        saved = detail.json()["content"]
        assert detail.status_code == 200 and saved["raw_output"].endswith("original read tail")
        assert [entry["content"]["uri"] for entry in saved["content"]] == ["file:///saved.txt"]


@pytest.mark.parametrize("shape", ["mixed", "repeated", "repeated changed-kind", "repeated late-kind"])
async def test_acp_restores_shared_blocks_within_the_saved_content_budget(acp_installation, shape):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "restored-read", f"fixture restored read {shape}")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        assert len([row for row in frames if row["type"] == "tool_result"]) == 1
    async with boot(mcp=False) as (client, _):
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        patches = [row for row in exported.json()["messages"] if row["type"] == "tool_patch"]
        assert len(patches) == 2
        latest = patches[-1]["content"]
        assert latest["raw_output"] == "Small replacement"
        blocks = [block["content"] for block in latest["content"]]
        assert blocks[1]["uri"] == "file:///restored.txt"
        late_kind = shape.endswith("late-kind")
        shared = ("Shared head ", " shared tail", "q" if late_kind else "🧪")
        other = ("Other head ", " other tail", "界")
        repeated = shape.startswith("repeated")
        expected_edges = [shared] * (17 if late_kind else 16) if repeated else [shared, other]
        bodies = [block["text"] for block in blocks if block["type"] == "text"]
        assert len(bodies) == len(expected_edges)
        retained = 0
        for body, (head, tail, repeated_char) in zip(bodies, expected_edges, strict=True):
            assert head in body and body.endswith(tail)
            retained += len(head + tail) + body.count(repeated_char)
        assert sum(len(json.dumps(body, ensure_ascii=True)) - 2 for body in bodies) <= 64 * 1024
        capture = patches[-1]["tool_input"]["output_capture"]["content"]
        expected_count = 1_088_000 if late_kind else 128_384 if repeated else 24_046
        assert capture["received_chars"] == expected_count
        assert capture["omitted_chars"] == capture["received_chars"] - retained > 0
        assert patches[-1]["tool_input"]["_acp"]["ambiguous_paths"] is shape.endswith("changed-kind")


@pytest.mark.parametrize(("swap", "counts"), [("once", [81_000, 80_100]), ("twice", [81_000, 80_100, 81_000])])
async def test_acp_rewrites_capture_when_the_saved_content_body_is_unchanged(acp_installation, swap, counts):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "swap-read", f"fixture swap saved read {swap}")
        assert frames[-1]["content"]["status"] == "success"
    async with boot(mcp=False) as (client, _):
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        patches = [row for row in rows if row["type"] == "tool_patch" and "content" in row["content"]]
        captures = [row["tool_input"]["output_capture"]["content"] for row in patches]
        assert [item["received_chars"] for item in captures] == counts
        assert [item["omitted_chars"] for item in captures] == [count - 65_294 for count in counts]
        assert all(row["content"]["content"] == patches[0]["content"]["content"] for row in patches)
        assert patches[0]["content"]["content"][0]["content"]["uri"] == "file:///swapped.txt"
        settlement, = [row for row in rows if row["type"] == "tool_result"]
        page = await client.get(f"/api/sessions/{sid}/messages", params={
            "view": "browser", "before_seq": settlement["seq"] + 1, "limit": 1,
        })
        assert page.status_code == 200, page.text
        (saved,) = page.json()["messages"]
        last = next(row for row in saved["tool_context"] if row["seq"] == patches[-1]["seq"])
        assert last["tool_input"]["output_capture"]["content"] == captures[-1]


@pytest.mark.parametrize("tool", ["eager connector", "command"])
async def test_acp_keeps_unclassified_json_whole_until_the_tool_name_arrives(acp_installation, tool):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "classified-json", f"fixture late classified JSON {tool}")
        assert frames[-1]["content"]["status"] == "success"
    async with boot() as (client, _):
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        opening, latest = [row for row in rows if row["type"] == "tool_patch"]
        parsed = json.loads(opening["content"]["raw_output"])
        assert parsed == {"head": "begin", "body": "m" * 70_000, "tail": "end"}
        assert opening["content"]["content"] == [
            {"type": "content", "content": {"type": "resource_link", "uri": "file:///late-json.txt"}},
        ]
        if tool == "command":
            assert latest["content"]["name"] == "run_command"
            assert len(json.dumps(latest["content"]["raw_output"], ensure_ascii=True)) <= 8192
            assert latest["tool_input"]["output_capture"]["raw_output"]["state"] == "head_tail"
        else:
            assert latest["content"] == {"mode": "update", "name": "mcp__bg__run"}


@pytest.mark.parametrize("output", ["raw only", "raw with echo"])
async def test_acp_first_read_classification_bounds_the_saved_raw_body_without_retransmission(acp_installation, output):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "classified-read", f"fixture late classified read {output}")
        assert frames[-1]["content"]["status"] == "success"
    async with boot(mcp=False) as (client, _):
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        opening, latest = [row for row in rows if row["type"] == "tool_patch" and "raw_output" in row["content"]]
        assert len(opening["content"]["raw_output"]) == 80_008
        body = latest["content"]["raw_output"]
        assert "head" in body and body.endswith("tail") and len(json.dumps(body, ensure_ascii=True)) <= 64 * 1024
        expected = latest["tool_input"]["output_capture"]["raw_output"]
        assert expected["received_chars"] == 80_008 and expected["omitted_chars"] == 80_000 - body.count("r")
        assert "content" not in latest["content"]
        (settlement,) = [row for row in rows if row["type"] == "tool_result"]
        page = await client.get(f"/api/sessions/{sid}/messages", params={
            "view": "browser", "before_seq": settlement["seq"] + 1, "limit": 1,
        })
        assert page.status_code == 200, page.text
        (saved,) = page.json()["messages"]
        sources = [row for row in saved["tool_context"] if row["type"] == "tool_patch"]
        last = next(row for row in sources if row["seq"] == latest["seq"])
        assert last["tool_input"]["output_capture"]["raw_output"] == expected
        assert all(row["seq"] != opening["seq"] for row in sources) or output.endswith("echo")


@pytest.mark.parametrize("tool", ["eager connector", "command"])
async def test_acp_preserves_provisional_object_output_for_the_final_tool_identity(acp_installation, tool):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "classified-object", f"fixture late classified object {tool}")
        assert frames[-1]["content"]["status"] == "success"
    async with boot() as (client, _):
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        opening, final = [row for row in rows if row["type"] == "tool_patch"]
        assert len(json.dumps(opening["content"]["raw_output"]["output"], ensure_ascii=True)) <= 8192
        assert opening["tool_input"]["output_capture"]["raw_output"]["state"] == "head_tail"
        if tool == "command":
            assert final["content"] == {"mode": "update", "name": "run_command"}
        else:
            assert final["content"]["name"] == "mcp__bg__run"
            output = final["content"]["raw_output"]
            assert output["domain"] == "report" and output["exit_code"] == 0
            assert json.loads(output["output"]) == {"domain": "report", "data": "j" * 12_000}
            assert [block["content"]["text"] for block in final["content"]["content"]] == ["n" * 9_000]
            assert "output_capture" not in final["tool_input"]


@pytest.mark.parametrize("classification", ["waiting", "classified"])
async def test_acp_charges_retained_provisional_output_until_the_tool_is_classified(acp_installation, classification):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "log-pressure", f"fixture provisional log pressure {classification}")
        if classification == "classified":
            assert frames[-1]["content"]["status"] == "success"
            assert len([row for row in frames if row["type"] == "tool_result"]) == 2
        else:
            assert frames[-1]["content"]["status"] == "failed"
            assert any(row.get("code") == "native_output_overflow" for row in frames)


async def _paced_tool_turn(address, work, sid, prompt):
    async with connect(address) as socket:
        await _send(socket, sid, "paced-tools", prompt)
        frames = []
        for index in range(17):
            frames.extend(await _events(socket, lambda row: row["type"] == "tool_patch" or row.get("terminal")))
            if frames[-1].get("terminal"):
                break
            (work / f"read-consumed-{index}").touch()
        if not frames[-1].get("terminal"):
            frames.extend(await _events(socket, lambda row: bool(row.get("terminal"))))
    return frames


def _assert_paced_settlements(frames):
    assert frames[-1]["content"]["status"] == "success"
    openings = [row for row in frames if row["type"] == "tool_use"]
    results = [row for row in frames if row["type"] == "tool_result"]
    assert len(openings) == len(results) == 17
    for opening, result, following in zip(openings, results, openings[1:] + frames[-1:], strict=True):
        assert opening["seq"] < result["seq"] < following["seq"]


@pytest.mark.parametrize("concurrent_effect", ["no effect", "MCP"])
async def test_acp_settles_unnamed_reads_independently_of_other_http_effects(acp_installation, concurrent_effect):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _paced_tool_turn(address, work, sid, f"fixture native reads alongside {concurrent_effect}")
    _assert_paced_settlements(frames)


@pytest.mark.parametrize("recipe", ["nesting 2", "nesting 40", "plain", "oversized receipt id"])
async def test_acp_opaque_output_does_not_delay_unnamed_tool_settlement(acp_installation, recipe):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _paced_tool_turn(address, work, sid, f"fixture opaque output {recipe}")
    _assert_paced_settlements(frames)


async def test_acp_keeps_deep_json_as_literal_read_output(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "deep-read", "fixture deep JSON read")
        assert frames[-1]["content"]["status"] == "success"
        (patch,) = [row for row in await db.load_messages(sid) if row["type"] == "tool_patch"]
        assert patch["content"]["raw_output"] == "[" * 1600 + '"fixture"' + "]" * 1600
        assert len([row for row in frames if row["type"] == "tool_result"]) == 1


async def test_acp_deep_sensitive_dual_input_is_masked_and_settled(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "deep", "fixture nested dual inputs")
        assert frames[-1]["content"]["status"] == "success"
        rows = await db.load_messages(sid)
        patch, = [row for row in rows if row["type"] == "tool_patch"]
        assert patch["content"]["raw_input"] == {"password": "[redacted]", "text": "visible"}
        result, = [row for row in rows if row["type"] == "tool_result"]
        assert result["runtime_metadata"]["tool_call_id"] == patch["runtime_metadata"]["tool_call_id"]
        assert "private-value" not in str(rows)


@pytest.mark.parametrize("wrapped", [False, True])
async def test_acp_parallel_inputs_settle_behind_pending_redaction(acp_installation, wrapped):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=wrapped) as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture wrapped dual inputs" if wrapped else "fixture simultaneous dual inputs"
        frames = await _turn(address, sid, "dual", prompt)
        assert frames[-1]["content"]["status"] == "success"
        rows = await db.load_messages(sid)
        calls = [row for row in rows if row["type"] == "tool_use"]
        assert [row["tool_input"]["text"] for row in calls] == ["a" * 300_000, "b" * 300_000]
        ids = [row["runtime_metadata"]["tool_call_id"] for row in calls]
        assert len(set(ids)) == 2
        for kind in ("tool_patch", "tool_result"):
            assert [row["runtime_metadata"]["tool_call_id"] for row in rows if row["type"] == kind] == ids
        assert [row["tool_name"] for row in calls] == ["mcp__bg__run" if wrapped else "read"] * 2
        assert [row["content"]["raw_input"] for row in rows if row["type"] == "tool_patch"] == [
            {"ServerName": "bg", "ToolName": "run", "Arguments": {"text": c * 300_000}}
            if wrapped else {"text": c * 300_000} for c in ("a", "b")
        ]
        assert "private-value" not in str(rows)


async def test_acp_keeps_an_observed_settlement_when_an_index_replacement_exceeds_capacity(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "replace-overflow", "fixture pending settlement replacement overflow")
        assert frames[-1]["content"]["status"] == "failed"
        assert any(row.get("code") == "native_output_overflow" for row in frames)
        rows = await db.load_messages(sid)
        pending = next(row for row in rows if row["type"] == "tool_use")
        (result,) = [row for row in rows if row["type"] == "tool_result" and
                     row["runtime_metadata"]["tool_call_id"] == pending["runtime_metadata"]["tool_call_id"]]
        assert result["tool_input"]["_acp"]["status"] == "completed"
        assert result["runtime_metadata"].get("receipt") is None


@pytest.mark.parametrize("size", ["ordinary", "near limit"])
async def test_acp_bounds_literal_file_text_that_looks_like_a_serialized_envelope(acp_installation, size):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "literal-read", f"fixture literal read envelope {size}")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        assert len([row for row in frames if row["type"] == "tool_result"]) == 1
    async with boot(mcp=False) as (client, _):
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        (saved,) = [row for row in exported.json()["messages"] if row["type"] == "tool_patch"]
        patch = saved["content"]
        assert patch["content"] == []
        body = patch["raw_output"]
        assert '{"type": "text", "text": "start ' in body and body.endswith(' end"}]')
        assert len(json.dumps(body, ensure_ascii=True)) <= 64 * 1024
        capture = saved["tool_input"]["output_capture"]["raw_output"]
        assert capture["state"] == "head_tail" and capture["omitted_chars"] > 0


async def test_complete_result_first_and_reused_tool_ids_keep_distinct_invocations(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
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


@pytest.mark.parametrize("damaged", [False, True])
async def test_showme_uses_only_lossless_acp_opening_paths_without_kind(acp_installation, damaged):
    boot, db, work, agent_id = acp_installation
    path = work / "report�.txt"
    path.write_text("real file")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture untyped damaged path" if damaged else "fixture untyped path"
        frames = await _turn(address, sid, "evidence", prompt)
        assert frames[-1]["content"]["status"] == "success"
        messages = await db.load_messages(sid)
        opening, = [row["tool_input"] for row in messages if row["type"] == "tool_use"]
        assert "kind" not in opening["_acp"] and opening["path"] == str(path)

        async def resolve(context):
            if str(path) in context.prompt:
                return json.dumps({"path": str(path)})
            return '{"message":"Which file?"}'

        result = await resolve_showme_reference("the file just inspected", harness=get_harness(BACKEND),
            model=None, credential=None, working_dir=str(work), messages=messages, runner=resolve)
        if damaged:
            assert result.path is None and result.message == "Which file?"
        else:
            assert result.path == str(path)


@pytest.mark.parametrize("evidence", ["diff", "locations", "input"])
async def test_showme_ignores_damaged_acp_paths_before_and_after_completion(acp_installation, evidence):
    boot, db, work, agent_id = acp_installation
    path = work / "report�.txt"
    path.write_text("unrelated")
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "evidence", f"fixture damaged file {evidence}")
        assert frames[-1]["content"]["status"] == "success"
        messages = await db.load_messages(sid)
        assert str(path) in json.dumps(messages, ensure_ascii=False)

        async def resolve(context):
            assert str(path) not in context.prompt
            return '{"message":"Which file?"}'

        result = await resolve_showme_reference("the file just inspected", harness=get_harness(BACKEND),
            model=None, credential=None, working_dir=str(work), messages=messages, runner=resolve)
        assert result.path is None and result.message == "Which file?"


@pytest.mark.parametrize("evidence", ["diff", "locations"])
async def test_showme_resolver_keeps_file_evidence_from_the_saved_late_tool_update(acp_installation, evidence):
    boot, db, work, agent_id = acp_installation
    path = work / "evidence.txt"
    path.write_text("test")
    async with boot(mcp=False) as (client, address):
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


@pytest.mark.parametrize(("prompt", "expected"), [
    ("fixture single large root answer", "开头\n" + '打印("🎋")\n' * 35_000 + "结尾"),
    ("fixture root answer above one MiB", "Head\n" + "Q" * (1024 * 1024 + 4096) + "\nTail"),
    ("fixture escaped root answer", "\x01" * (24 * 8192) + "The end."),
], ids=["unicode", "above-one-mib", "aggregated-escapes"])
async def test_acp_saves_every_fragment_of_a_large_root_answer(acp_installation, prompt, expected):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "large-answer", prompt)
        terminal = frames[-1]
        assert terminal["content"]["status"] == "success", terminal
        assert terminal["content"]["recording_integrity"] == "complete"
        result = await db.read_session_result(sid, terminal["request_id"])
        assert "".join(result.fragments) == expected
        saved = [frame for frame in frames if frame["type"] == "assistant_text"]
        assert len(saved) > 1
        assert [frame["seq"] for frame in saved] == list(result.message_seqs)
        visible = []
        for frame in saved:
            if frame["body_state"] == "preview":
                detail = await client.get(frame["detail_ref"])
                assert detail.status_code == 200
                visible.append(detail.json()["content"])
            else:
                visible.append(frame["content"])
        assert "".join(visible) == expected


async def test_acp_saves_large_unattributed_root_tail_without_extending_the_matched_reply(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "late-large", "fixture large ungrouped root output")
        terminal = frames[-1]
        assert terminal["content"]["status"] == "success", terminal
        assert terminal["content"]["recording_integrity"] == "complete"
        result = await db.read_session_result(sid, terminal["request_id"])
        assert result.fragments == ("Matched answer.",)
        history = await db.load_messages(sid)
        tail = [row for row in history if row["role"] == "assistant" and row["type"] == "text"
                and row["seq"] not in result.message_seqs]
        assert len(tail) > 1
        assert "".join(row["content"] for row in tail) == "Late output.\n" + "L" * (1024 * 1024 + 4096) + "\nLate end."


async def test_acp_seals_and_redacts_large_root_thinking(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "large-thought", "fixture oversized root thought")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        assert frames[-1]["content"]["recording_integrity"] == "complete"
        history = await db.load_messages(sid)
        sealed = [row for row in history if row["type"] == "thinking"]
        assert len(sealed) > 1
        # Even without SQLite progress, required events fit the shared queue.
        # The separate pressure cases hold writes until capacity is exceeded.
        expected = "推理🎋fixture " * 29_000 + "[redacted]\n安全结束"
        assert "".join(row["content"] for row in sealed) == expected
        assert all(len(row["content"].encode()) <= 16 * 1024 for row in sealed)
        texts_by_block = {row["tool_input"]["thinking_block_id"]: row["content"] for row in sealed}
        previews = [frame for frame in frames if frame["type"] == "assistant_thinking_delta"]
        assert previews
        assert all(len(frame["content"].encode()) <= 16 * 1024 for frame in previews)
        assert all(texts_by_block[frame["tool_input"]["thinking_block_id"]].startswith(frame["content"])
                   for frame in previews)
        assert "fixture-cross-piece-secret" not in json.dumps([frames, history])


@pytest.mark.parametrize(("capacity", "terminal_first", "forced_cutoff", "earlier_error"), [
    ("bytes", False, False, False), ("count", False, False, False), ("bytes", True, False, False),
    ("bytes", False, True, False), ("bytes", True, True, False), ("bytes", True, True, True),
], ids=["bytes", "count", "bytes-after-terminal", "bytes-at-cutoff", "bytes-after-terminal-at-cutoff",
        "bytes-after-terminal-at-cutoff-with-earlier-error"])
async def test_acp_overflow_preserves_a_contiguous_saved_root_prefix(
    acp_installation, monkeypatch, capacity, terminal_first, forced_cutoff, earlier_error,
):
    from server.harness import run as run_module

    boot, db, work, agent_id = acp_installation
    append = db.append_message
    fail = run_module.HarnessRun.fail_stream
    saving, release, overflow = asyncio.Event(), asyncio.Event(), asyncio.Event()
    frozen = asyncio.Event()
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})

    async def hold_first_answer(**fields):
        if fields["role"] == "assistant" and fields["type"] == "text" and fields["content"] == "Prefix before burst.":
            saving.set()
            await release.wait()
        await append(**fields)

    def observe_overflow(self, code, detail, *, context=None):
        if code == "native_output_overflow" and earlier_error:
            fail(self, "native_collection_incomplete", "Fixture earlier collection error")
        fail(self, code, detail, context=context)
        if code == "native_output_overflow":
            overflow.set()

    monkeypatch.setattr(db, "append_message", hold_first_answer)
    monkeypatch.setattr(run_module.HarnessRun, "fail_stream", observe_overflow)
    if forced_cutoff:
        emit, freeze = run_module.HarnessRun.emit_event, run_module.HarnessRun._freeze_retirement_prefix

        async def pause_rejected_batch(self, event):
            await emit(self, event)
            if overflow.is_set() and not frozen.is_set():
                await frozen.wait()

        def observe_freeze(self):
            pending = self._pending_driver_batch
            freeze(self)
            if pending is not None and overflow.is_set():
                frozen.set()

        monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
        monkeypatch.setattr(run_module.HarnessRun, "emit_event", pause_rejected_batch)
        monkeypatch.setattr(run_module.HarnessRun, "_freeze_retirement_prefix", observe_freeze)

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            phase = "after-terminal " if terminal_first else ""
            await _send(socket, sid, "overflow", f"fixture stalled root consumer {phase}{capacity}")
            try:
                await asyncio.wait_for(saving.wait(), 4)
                (work / "release-overflow-body").touch()
                await asyncio.wait_for(overflow.wait(), 4)
                if forced_cutoff:
                    await asyncio.wait_for(frozen.wait(), 4)
            finally:
                release.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        terminal = frames[-1]["content"]
        assert terminal["recording_integrity"] == "incomplete" and terminal["status"] == "failed"
        location, = [item for item in terminal["recording_locations"] if item["kind"] == "native_output_overflow"]
        assert location["capacity"] == f"queue_{capacity}"
        assert location["event_bytes"] <= 1024 * 1024
        assert location["native_terminal_before_overflow"] is terminal_first
        assert location["native_terminal_before_first_error"] is terminal_first
        assert location["first_collection_error"] == (
            "native_collection_incomplete" if earlier_error else "native_output_overflow"
        )
        if terminal_first:
            assert terminal["native_status"] == "completed"
            assert terminal["native_stop_reason"] == "end_turn"
            result = await db.read_session_result(sid, frames[-1]["request_id"])
            assert result.fragments == ("Prefix before burst.",)
        if capacity == "bytes":
            assert location["queue_bytes"] <= location["limit_bytes"] < location["queue_bytes"] + location["event_bytes"]
        else:
            assert location["queue_count"] == location["limit_count"]
        overflow_error, = [frame for frame in frames if frame.get("code") == location["first_collection_error"]]
        assert frames.index(overflow_error) < len(frames) - 1
        messages = await db.load_messages(sid)
        body = "".join(row["content"] for row in messages if row["role"] == "assistant" and row["type"] == "text")
        assert body.startswith("Prefix before burst.")
        assert "suffix." not in body
        prompt_frame, = [item for item in _wire(work) if "prompt" in item]
        assert not group_exists(prompt_frame["pid"])


async def test_acp_thinking_chunks_publish_and_seal_one_saved_block(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, _):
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
    async with boot(mcp=False) as (client, _):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, _):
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
        assert len(message_array_bytes(response.content)) - 2 <= MESSAGE_BYTES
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
            assert len(message_array_bytes(response.content)) <= COLLECTION_BYTES
            page = response.json()
            assert page["has_more_messages"] and page["oldest_loaded_seq"] == page["messages"][0]["seq"] > 7


async def test_browser_acp_marks_omitted_structured_result_without_changing_the_saved_body(acp_installation):
    from server.browser_messages import event_view

    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, _):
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
    async with boot(mcp=False) as (client, _):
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
    async with boot(mcp=False) as (client, _):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = f"fixture {'thinking ' if thinking else ''}prefix at {boundary}"
        if queued_tool:
            prompt += " with queued tool"
        if boundary == "Stop":
            async with connect(address) as socket:
                await _send(socket, sid, "partial", prompt)
                first_delta = "assistant_thinking_delta" if thinking else "assistant_delta"
                frames = await _events(socket, lambda event: event["type"] == first_delta)
                if not thinking:
                    snapshot = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
                    assert snapshot["root_text_preview"]["content"] == "Visible before interruption "
                    assert (work / "fixture-prefix").read_text() not in json.dumps(snapshot)
                await _stop(socket, sid, frames)
                frames += await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        else:
            frames = await _turn(address, sid, "partial", prompt)
        assert frames[-1]["content"]["status"] == ("interrupted" if boundary == "Stop" else "failed")
        assert (await client.get(f"/api/sessions/{sid}?view=browser")).json()["root_text_preview"] is None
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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


async def test_acp_uses_latest_model_snapshot_after_native_id_commit(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = db.record_native_input

    async def record(session, request, evidence, **kwargs):
        if evidence.state == "not_sent" and evidence.thread_id is not None:
            async with asyncio.timeout(3):
                while not any(event.get("config_update_seen") for event in _wire(work)):
                    await asyncio.sleep(.01)
        return await original(session, request, evidence, **kwargs)

    monkeypatch.setattr(db, "record_native_input", record)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture")
        (work / "config-drift").touch()
        terminal = (await _turn(address, sid, "configured", "Use the selected model"))[-1]
        assert terminal["content"]["status"] == "success", terminal
        assert [event["model"] for event in _wire(work) if "prompt" in event] == ["fixture"]


async def test_acp_surrogates_still_deliver_thinking_answer_and_terminal(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "escaped", "fixture escaped surrogate")
        assert frames[-1]["content"]["status"] == "success", frames
        assert any(row["type"] == "assistant_thinking" and row["content"] == "思考�🙂" for row in frames)
        assert any(row["type"] == "assistant_text" and row["content"] == "原文🙂�尾" for row in frames)
        saved = await db.read_session_result(sid, frames[-1]["request_id"])
        assert saved.reply_text() == "原文🙂�尾"
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        assert any(row["content"] == "原文🙂�尾" for row in detail["messages"])
