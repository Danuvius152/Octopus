"""ACP output recording, saved presentation and redaction."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server.harness import (
    antigravity_acp,
    get_harness,
)
from server.session_results import LiveReply
from server.showme_ai import resolve_showme_reference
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
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


async def test_antigravity_session_only_usage_stays_unattributed_across_cold_resume(acp_installation, monkeypatch):
    from server import monitor

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    boot, db, work, agent_id = acp_installation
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
        sample, = [event for event in metrics if event.kind == "antigravity_attempt"]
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
    (work / "config-drift").touch()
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
        terminal = (await _turn(address, sid, "configured", "Use the selected model"))[-1]
        assert terminal["content"]["status"] == "success", terminal
        assert [event["model"] for event in _wire(work) if "prompt" in event] == ["fixture"]
