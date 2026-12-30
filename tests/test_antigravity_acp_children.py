"""ACP child work state, communication, activity and cancellation."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from websockets.asyncio.client import connect

from server.config import settings
from server.db.schema import CURRENT_VERSION
from server.harness import (
    RunConfig,
    antigravity_acp,
    get_harness,
)
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.profile import McpServerEntry, TurnContext
from server.harness.run import HarnessRun
from server.process_groups import group_exists
from server.storage_verification import verify_main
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


def _child_driver(*, resumed=True):
    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._session_id, driver._resumed, driver._standard_children = "root", resumed, True

    def update(session, update_type, **fields):
        params = {"sessionId": session, "update": {"sessionUpdate": update_type, **fields}}
        return driver.receive_frame(run, {"jsonrpc": "2.0", "method": "session/update", "params": params})

    return run, driver, update


@pytest.mark.parametrize("kind", ["session_message_chunk", "compaction_summary_chunk"])
async def test_child_text_streams_mask_shared_sensitive_fields_within_budget(kind):
    run, driver, update = _child_driver()
    credential = 'synthetic-mcp-"quoted"-value'
    context = TurnContext("", "/", None, "", None, None, None, [McpServerEntry("test", credential=credential)], None)
    driver.bind_launch(context, {})
    update("root", "subagent_update", sessionId="worker", state={"state": "running"})
    summary = kind == "compaction_summary_chunk"
    identity = {"compactionId": "item"} if summary else {"messageId": "item"}
    marker = "synthetic-child-secret-99"
    payload = (
        f'{json.dumps(credential)}\nAuthorization: Basic\ncount=47\n'
        f'Authorization: Token {marker}\n'
        f'Cookie: "a=b"; session={marker}\n'
        f'datadogApiKey={marker} '
        f'{{"name":"Region","value":"visible-east","count":47}} done.'
    )
    events = []
    for i in range(0, len(payload), 7):
        batch = update("worker", kind, **identity, content={"type": "text", "text": payload[i:i + 7]}).events
        assert marker not in str(batch)
        events.extend(batch)
    events.extend(driver.connection_eof(run, clean=True).events)
    if summary:
        copy = "".join(e.raw["block"]["text"] for e in events if e.type == "native_compaction")
    else:
        copy = "".join(e.content for e in events if e.type == "text")
    assert marker not in copy and "[redacted]" in copy
    assert "synthetic-mcp" not in copy and "count=47" in copy
    assert '"name":"Region","value":"visible-east","count":47} done.' in copy


async def test_complete_summary_projects_each_original_block():
    run, driver, update = _child_driver()
    update("root", "subagent_update", sessionId="worker", state={"state": "running"})
    marker = "synthetic-summary-secret-77"
    blocks = [
        {"type": "text", "text": "Header Authorization: Token "},
        {"type": "text", "text": marker + "\n"},
        {"type": "text", "text": '{"name":"Region","value":"visible-east","count":47}'},
    ]
    events = update("worker", "compaction_update", compactionId="item", status="completed", summary=blocks).events
    events = [*events, *update("worker", "compaction_summary_chunk", compactionId="item",
                              content={"type": "text", "text": " done."}).events,
              *driver.connection_eof(run, clean=True).events]
    snapshot, append = [e.raw for e in events if e.type == "native_compaction"]
    assert not snapshot.get("summary_incomplete") and len(snapshot["summary"]) == len(blocks)
    copy = "".join(block["text"] for block in snapshot["summary"])
    assert marker not in copy and "[redacted]" in copy
    assert '"name":"Region","value":"visible-east","count":47}' in copy
    assert append["block"]["text"] == " done."


@pytest.mark.parametrize("prompt_prepared", [False, True])
def test_child_compaction_before_input_publishes_a_full_card_outside_the_text_matcher(prompt_prepared):
    from server.harness.events import (
        EVENT_BUFFER_BYTES,
        WORK_OBSERVATION_LIMIT,
        event_payload_size,
    )

    _, driver, update = _child_driver(resumed=False)
    if prompt_prepared:
        driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))

    # The announcement precedes the opening write. Only the compaction
    # introduces this work to the consumer.
    assert not update("root", "subagent_update", sessionId="child", title="🌱" * 1024, description="🍁" * 1024).events
    output = update("child", "compaction_update", compactionId="first", status="completed")
    assert output.activity is False
    anchor, patch = output.events
    assert event_payload_size(anchor) > EVENT_BUFFER_BYTES // WORK_OBSERVATION_LIMIT
    assert (anchor.type, anchor.observation_budget) == ("subagent", "work_anchor")
    assert (patch.type, patch.observation_budget) == ("native_compaction", "work_detail")
    assert patch.observation_work == anchor.observation_work and not anchor.work_observation.truncated


@pytest.mark.parametrize("release,expected", [
    ("immediate", ["Ready.", "step"]),
    ("delayed", ["auth", "step", " resolved."]),
    ("retirement", ["auth", "step"]),
])
async def test_acp_child_compaction_charged_once_in_wire_order(acp_installation, monkeypatch, release, expected):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(_agy_acp_children, "_DETAIL_COUNT", len(expected))
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "summary", f"fixture child compaction {release}")
        assert frames[-1]["content"]["status"] == "success", frames
        cards = [frame for frame in frames if frame.get("task_id") == "worker"]
        rows = await db.load_messages(sid)
        details = [row for row in rows if row["type"] in {"text", "native_compaction"}
                   and (row.get("runtime_metadata") or {}).get("record", {}).get("work", {}).get("card_id") == cards[0]["card_id"]]
        assert [row["content"] if row["type"] == "text" else row["content"]["compaction_id"] for row in details] == expected
        assert all(cards[0]["seq"] < row["seq"] < cards[-1]["seq"] for row in details)
        assert not cards[-1]["runtime_metadata"]["record"]["observation"]["truncated"]


async def test_acp_rejected_child_replacement_never_attaches_its_tail_to_an_old_summary(acp_installation, monkeypatch):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    # Two cards can share an ID. Only the replacement exceeds the detail allowance.
    monkeypatch.setattr(_agy_acp_children, "_DETAIL_BYTES", 9000)
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "replace", "fixture child compaction replacement")
        assert frames[-1]["content"]["status"] == "success"
        saved = await db.load_messages(sid)
        patches = [(row["runtime_metadata"]["record"]["source"]["session_id"], row["content"])
                   for row in saved if row["type"] == "native_compaction"]
        assert [(child, p["summary"][0]["text"]) for child, p in patches if "summary" in p] == [
            ("left", "Original left."), ("right", "Original right."),
        ]
        # The lost replacement affects neither the other ID on this card
        # nor the same ID on the other card. Both have clean prompt tails.
        assert sorted((child, p["compaction_id"], p["block"]["text"]) for child, p in patches
                      if p["mode"] == "append" and p["block"].get("text")) == [
            ("left", "independent", "Independent auth"), ("right", "same", "right auth"),
        ]
        assert [row["content"] for row in saved if row["type"] == "text" and row["content"].startswith("Pending")] == [
            "Pending auth",
        ]
        cards = {frame["task_id"]: frame["runtime_metadata"]["record"]["observation"]
                 for frame in frames if frame["type"] == "subagent"}
        assert cards["left"]["truncated"] and not cards["right"]["truncated"]


@pytest.mark.parametrize("tool", ["read", "call_mcp_tool"])
async def test_compaction_cannot_split_a_rejected_child_tool_from_its_result(monkeypatch, tool):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(_agy_acp_children, "_DETAIL_BYTES", 9000)
    run, driver, update = _child_driver()
    update("root", "subagent_update", sessionId="worker", state={"state": "running"})
    assert not update("worker", "agent_message_chunk", content={"type": "text", "text": "auth"}).events
    assert not update("worker", "tool_call", toolCallId="big", name=tool, status="in_progress", rawInput={"key": "L" * 11000}).events
    assert not update("worker", "compaction_update", compactionId="small", status="completed").events
    assert not update("worker", "tool_call_update", toolCallId="big", status="completed", rawOutput="done").events
    tail = driver.connection_eof(run, clean=True).events
    assert [event.type for event in tail] == ["native_compaction"]


@pytest.mark.parametrize("rejected", ["chunk", "tool"])
async def test_full_child_matcher_keeps_only_independent_tails(rejected):
    from server.harness.events import EVENT_BUFFER_COUNT, WORK_OBSERVATION_LIMIT

    run, driver, update = _child_driver()
    update("root", "subagent_update", sessionId="worker", state={"state": "running"})
    update("worker", "compaction_update", compactionId="same", status="in_progress",
           summary=[{"type": "text", "text": "Original."}])
    update("worker", "compaction_summary_chunk", compactionId="other", content={"type": "text", "text": "Other auth"})
    assert not update("worker", "agent_message_chunk", content={"type": "text", "text": "auth"}).events
    pending = EVENT_BUFFER_COUNT // WORK_OBSERVATION_LIMIT - 1
    for index in range(pending):
        assert not update("worker", "compaction_update", compactionId=f"s{index}", status="completed").events
    if rejected == "chunk":
        assert not update("worker", "compaction_summary_chunk", compactionId="same",
                          content={"type": "text", "text": "First auth"}).events
        released = update("worker", "compaction_summary_chunk", compactionId="same",
                          content={"type": "text", "text": " ok token"}).events
    else:
        released = update("worker", "tool_call", toolCallId="pending", name="call_mcp_tool",
                          status="completed", rawOutput="done").events
    assert [e.raw["compaction_id"] for e in released if e.type == "native_compaction"] == [f"s{i}" for i in range(pending)]
    assert any(e.type == "subagent" and e.work_observation.truncated for e in released)
    tail = driver.connection_eof(run, clean=True).events
    assert [event.type for event in tail] == ["native_compaction"]
    assert tail[0].raw["compaction_id"] == "other" and tail[0].raw["block"]["text"] == "Other [redacted]"


@pytest.mark.parametrize("lost,affected,intact", [
    ("cancelled", "[redacted]", "token"),
    ("chunk", "[redacted]", "token"),
    ("unidentified cancelled", "token", "token"),
    ("unidentified chunk", "[redacted]", "[redacted]"),
])
async def test_stopped_child_preserves_completion_evidence_by_summary(acp_installation, monkeypatch, lost, affected, intact):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "gap", f"fixture stopped child {lost}")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("method") == "session/close" for frame in _wire(work))
        cards = [frame for frame in frames if frame.get("task_id") == "worker"]
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["truncated"]
        saved = await db.load_messages(sid)
        patches = [row["content"] for row in saved if row["type"] == "native_compaction"]
        assert [(p["compaction_id"], p["block"]["text"]) for p in patches if p["block"]["text"]] == [
            ("affected", f"Count each {affected}"), ("intact", f"Count each {intact}"),
        ]


@pytest.mark.parametrize("slots", [1, 2])
async def test_resume_retains_child_summary_gap_after_rejected_replacement(acp_installation, monkeypatch, slots):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(_agy_acp_children, "_DETAIL_BYTES", 9000)
    monkeypatch.setattr(_agy_acp_children, "_DETAIL_COUNT", slots)
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        (work / "child-compaction-resume-gap").touch()
        frames = await _turn(address, sid, "resume", "Hello again")
        assert frames[-1]["content"]["status"] == "success"
        live = [frame for frame in frames if frame["type"] == "native_compaction"]
        assert all(frame["runtime_metadata"]["record"]["source"]["session_id"] == "worker" for frame in live)
        patches = [frame["content"] for frame in live]
        expected = [("same", "update", True), ("same", "append", True)]
        assert [(p["compaction_id"], p["mode"], p["during_resume"]) for p in patches] == expected[:slots]
        assert patches[0]["summary"][0]["text"] == "Original."
        if slots == 2:
            assert patches[1]["block"]["type"] == "summary_gap"
        assert "Orphan" not in str(frames)
    async with boot(mcp=False) as (client, _):
        rows = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert [row["content"] for row in rows if row["type"] == "native_compaction"] == patches


async def test_acp_standard_children_keep_shared_tool_ids_in_their_original_details(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "child-tools", "fixture standard child tools")
        assert frames[-1]["content"]["status"] == "success"
        cards = {}
        for event in frames:
            if event["type"] == "subagent":
                cards.setdefault(event["task_id"], event)
        assert cards.keys() == {"first-child", "second-child"}
        assert all(event["name"] == child for child, event in cards.items())

        results = {event["content"]["raw_output"]: event["tool_use_id"] for event in frames if event["type"] == "tool_patch"
                   and event["content"].get("raw_output") in {"root result", "first result", "second result"}}
        assert results.keys() == {"root result", "first result", "second result"}
        assert len(set(results.values())) == 3
        saved = await db.load_messages(sid)
        late_root_patch, = [row for row in saved if row["type"] == "tool_patch"
                            and row["content"].get("raw_output") == "late root detail"]
        assert late_root_patch["tool_use_id"] == results["root result"]
        assert any(row["type"] == "text" and row["content"] == "Root progress after the answer." for row in saved)
        assert any(row["role"] == "system" and row["content"] == "Root communication while closing." for row in saved)
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == "Root answer"

        for child, output in (("first-child", "first result"), ("second-child", "second result")):
            url = f"/api/sessions/{sid}/native-details/{cards[child]['seq']}"
            response = await client.get(url, params={"limit": 1})
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["child"]["card_id"] == cards[child]["card_id"]
            assert (page["child"]["name"], page["child"]["status"]) == (child, "completed")
            observation = page["child"]["runtime_metadata"]["record"]["observation"]
            assert (observation["observation_status"], observation["coverage"], observation["truncated"]) == (
                "closed", "partial", False,
            )
            rows = list(page["messages"])
            while page["has_more"]:
                response = await client.get(url, params={"limit": 1, "after_seq": page["next_after_seq"]})
                assert response.status_code == 200, response.text
                page = response.json()
                rows.extend(page["messages"])
            assert all(row["runtime_metadata"]["record"]["source"]["kind"] == "acp" for row in rows)
            assert any(row["type"] == "tool_patch" and row["content"].get("raw_output") == output for row in rows)
            result, = [row for row in rows if row["type"] == "tool_result"]
            assert result["tool_use_id"] == results[output] and not result["is_error"]
            if child == "first-child":
                assert any(row["type"] == "tool_patch" and row["content"].get("raw_output") == "late first detail" for row in rows)


async def test_acp_resume_promotes_announced_ancestry_on_the_matching_response(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "opening", "Opening"))[-1]["content"]["status"] == "success"
        stage = work / "announce-resume-children"
        stage.touch()
        frames = await _turn(address, sid, "resumed", "fixture resumed child")
        assert frames[-1]["content"]["status"] == "success"
        cards = {}
        for event in frames:
            if event["type"] == "subagent":
                cards.setdefault(event["task_id"], event)
        assert list(cards) == ["resume-parent", "resume-leaf"]
        parent, leaf = cards.values()
        assert (parent["name"], leaf["name"]) == ("Resume parent", "Resume leaf")
        record = leaf["runtime_metadata"]["record"]
        assert record["source"]["parent_session_id"] == "resume-parent"
        assert record["work"]["parent_card_id"] == parent["card_id"]
        assert any(event["type"] == "tool_patch" and event["content"].get("raw_output") == "Resumed child output"
                   for event in frames)
        response = await client.get(f"/api/sessions/{sid}/native-details/{leaf['seq']}")
        assert response.status_code == 200, response.text
        detail = response.json()
        assert detail["child"]["name"] == "Resume leaf"
        assert [row["content"] for row in detail["messages"] if row["type"] == "text"] == [
            "Child update before resume reply.", "Child update after resume reply.",
        ]
        assert any(frame.get("disposition_request") == 142 and frame["disposition"] == {"outcome": {"outcome": "cancelled"}}
                   for frame in _wire(work))

        refusal = work / "refuse-resume"
        refusal.touch()
        opening_tool = work / "resume-observation-boundaries"
        opening_tool.touch()
        frames = await _turn(address, sid, "refused", "fixture resumed child")
        assert frames[-1]["content"]["status"] == "failed"
        assert all(event["type"] != "subagent" for event in frames)
        assert all("Child update " not in str(event.get("content")) for event in frames)
        assert all(event.get("tool") != "Recovering tool" for event in frames)
        opening_tool.unlink()
        refusal.unlink()
        stage.unlink()
        frames = await _turn(address, sid, "restored", "fixture resumed child")
        assert frames[-1]["content"]["status"] == "success"
        assert not any(event["type"] == "subagent" or
                       event["type"] == "tool_patch" and event["content"].get("raw_output") == "Resumed child output"
                       for event in frames)


async def test_acp_optional_cancel_stops_only_the_current_declared_child(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(AntigravityDriver, "child_cancel_enabled", True)
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "optional-cancel", "fixture optional child cancel")
            await _events(socket, lambda event: event.get("content") == "Children running")
            run = managers[0].get_session(sid)._run.backend
            assert run is not None
            driver = run._driver
            assert isinstance(driver, AntigravityDriver)
            assert driver.child_cancel_target("untouchable") is None
            target = driver.child_cancel_target("cancellable")
            assert target is not None
            await driver.cancel_child(run, target)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "success"
            assert any(event.get("content") == "Sibling continued" for event in frames)
            assert any(event["type"] == "subagent" and event.get("status") == "cancelled" for event in frames)
        assert [frame["session"] for frame in _wire(work) if frame.get("method") == "session/cancel"] == ["cancellable"]


async def test_acp_child_reported_paths_cannot_extend_the_authorized_root(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "child-directories", "fixture child directory scope")
        assert frames[-1]["content"]["status"] == "success"
        tools = {event["tool"]: event["input"]["_acp"] for event in frames if event["type"] == "tool_use"}
        assert tools["untrusted-root"]["ambiguous_paths"] is True
        assert tools["inherited-root"]["ambiguous_paths"] is False
        response = await client.get(f"/api/sessions/{sid}")
        assert response.status_code == 200, response.text
        assert any(row["tool_input"].get("acp_state") == "unknown" for row in response.json()["messages"]
                   if row["type"] == "native_subagent")


@pytest.mark.parametrize("declared", [True, False])
async def test_acp_invocation_survives_without_an_announcement(acp_installation, monkeypatch, declared):
    if declared:
        monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "unannounced", "fixture unannounced invocation")
        assert frames[-1]["content"]["status"] == "success"
        response = await client.get(f"/api/sessions/{sid}", params={"view": "browser"})
        assert response.status_code == 200, response.text
        history = response.json()["messages"]
        saved = [row for row in history if row["type"] == "native_subagent"]
        cards = [event for event in frames if event["type"] == "subagent"]
        assert (len(cards), len(saved)) == (2, 2)
        for rows in (frames, history):
            assert [row["type"] for row in rows if row["type"] in {"tool_use", "tool_patch", "tool_result"}] == [
                "tool_use", "tool_patch", "tool_result"]
        tool, = [event for event in frames if event["type"] == "tool_use" and event["tool"] == "invoke_subagent"]
        assert [card["status"] for card in cards] == ["running", "unknown"]
        assert {card["tool_use_id"] for card in cards} == {tool["tool_use_id"]}
        assert {card["card_id"] for card in cards} == {tool["runtime_metadata"]["tool_call_id"]}
        assert all(card["name"] == "Alpha Reader" and card["acp_type"] == "research"
                   and card["description"].startswith("Read `/workspace/agy-probe/alpha.txt`") for card in cards)
        assert [row["tool_input"]["status"] for row in saved] == ["running", "unknown"]
        assert all(row["acp_subagent_invocation"] for row in saved)
        assert saved[-1]["tool_input"]["description"] == cards[0]["description"]
        snapshot, = response.json()["subagents"]
        assert snapshot["steps"] == []


async def test_invocation_resume_and_private_load_preserve_original_attempt(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "first", "fixture unannounced invocation")
        assert first[-1]["content"]["status"] == "success"
        initial = next(event for event in first if event.get("acp_subagent_invocation"))
        resumed = await _turn(address, sid, "resume", "fixture resumed invocation")
        assert resumed[-1]["content"]["status"] == "success", resumed[-1]
        cards = [event for event in resumed if event.get("acp_subagent_invocation")]
        assert [(card["name"], card["status"]) for card in cards] == [
            ("Gamma Reader", "running"), ("Gamma Reader", "unknown"),
            ("Cancelled Reader", "running"), ("Cancelled Reader", "cancelled")]
        assert cards[1]["acp_type"] == "research" and cards[1]["description"] == "Read gamma.txt"
        assert cards[-1]["description"] == "Check notes"
        (work / "invocation-load").touch()
        fork = await _rewind_at_latest_user(client, db, sid)
        frames = await _turn(address, fork, "replace", "fixture matched close plain")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        methods = [row.get("method") for row in _wire(work)]
        assert "session/resume" in methods and "session/load" in methods
        assert not any(event.get("acp_subagent_invocation") for event in frames)
    async with boot() as (client, _):
        for session in (sid, fork):
            response = await client.get(f"/api/sessions/{session}", params={"view": "browser"})
            assert response.status_code == 200, response.text
            saved = [row for row in response.json()["messages"] if row.get("acp_subagent_invocation")]
            assert len(saved) == (6 if session == sid else 2)
            assert all(row["runtime_metadata"] == initial["runtime_metadata"] for row in saved[:2])
            assert saved[1]["tool_input"]["acp_type"] == "research"
            if session == sid:
                assert saved[-1]["tool_input"]["status"] == "cancelled"


def test_acp_child_partial_updates_clear_only_explicit_fields_and_replace_capabilities(monkeypatch):
    monkeypatch.setattr(AntigravityDriver, "child_cancel_enabled", True)
    _, driver, update = _child_driver()

    def announce(**fields):
        return [event.subagent for event in update("root", "subagent_update", sessionId="child", **fields).events
                if event.subagent]

    first, = announce(title="Reader", description="Review", state={"state": "running"}, capabilities={"cancel": {}})
    assert driver.child_cancel_target("child") is not None
    renamed, = announce(title="Editor")
    assert (renamed.name, renamed.description, renamed.status) == ("Editor", "Review", "running")
    assert driver.child_cancel_target("child") is not None
    cleared = announce(description=None, state=None, capabilities={"other": {}})
    assert cleared[-1].description == "" and cleared[-1].name == "Editor"
    assert all(card.status == "unknown" and card.card_id == first.card_id for card in cleared)
    assert driver.child_cancel_target("child") is None
    restored = announce(title=None, state={"state": "running"}, capabilities={"cancel": {}})
    assert restored[-1].name == "ACP child session" and restored[-1].card_id == first.card_id
    assert driver.child_cancel_target("child") is not None
    announce(capabilities=None)
    assert driver.child_cancel_target("child") is None


@pytest.mark.parametrize("resumed,terminal_only", [(True, False), (True, True), (False, False)])
async def test_acp_reader_uses_original_pascal_case_fields_on_a_status_patch(resumed, terminal_only):
    # Reduced group_b_subagents_cap_resume and steer_session_load, AGY 1.5.31.
    run, driver, update = _child_driver(resumed=resumed)
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        fields = {"Role": "Gamma Reader", "TypeName": "research", "Prompt": "Read gamma.txt"}
        call = "call_17359404049298633361"
        frame = update("root", "tool_call", toolCallId=call, name="invoke_subagent",
                       status="completed" if terminal_only else "in_progress", rawInput=fields)
        events = list(frame.events)
        if not terminal_only:
            events.extend(update("root", "tool_call_update", toolCallId=call, status="completed").events)
        cards = [event.subagent for event in events if event.subagent]
        assert [card.status for card in cards] == (["unknown"] if terminal_only else ["running", "unknown"])
        assert len({card.card_id for card in cards}) == 1
        assert all((card.name, card.description) == ("Gamma Reader", "Read gamma.txt") for card in cards)
        assert all(card.tool_use_id.endswith(call) and not card.summary for card in cards)
    finally:
        await run.stop()


async def test_acp_corrected_invocation_survives_late_dispatch_restart_and_paging(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {
        "subagents": {}, "_meta": {"octopus.dev/dispatch": True}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "preview", "fixture dual preview dispatch")
        assert frames[-1]["content"]["status"] == "success"
        cards = [event for event in frames if event.get("acp_subagent_invocation")]
        assert [card["description"] for card in cards] == ["Old", "New", "New", "New", "Third"]
        child = next(event["card_id"] for event in frames if event.get("task_id") == "beta")
        assert [card["acp_dispatch"] for card in cards] == [[], [], [], [child], [child]]
        assert [event["content"]["raw_input"]["Prompt"] for event in frames
                if event["type"] == "tool_patch" and "raw_input" in event["content"]] == ["Old", "New"]
    async with boot() as (client, _):
        path = f"/api/sessions/{sid}"
        snapshot = (await client.get(path, params={"view": "browser"})).json()
        saved = [row for row in snapshot["messages"] if row.get("acp_subagent_invocation")]
        assert [row["tool_input"]["description"] for row in saved] == ["Old", "New", "New", "New", "Third"]
        for card in cards[-2:]:
            page = await client.get(f"{path}/messages", params={
                "view": "browser", "before_seq": card["seq"] + 1, "limit": 1,
            })
            row, = page.json()["messages"]
            assert row["tool_input"]["description"] == card["description"]
            assert row["tool_input"]["acp_dispatch"] == [child]


@pytest.mark.parametrize("corrected", [False, True])
async def test_acp_dispatch_requires_explicit_work_and_parent_reference(acp_installation, monkeypatch, corrected):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {
        "subagents": {}, "_meta": {"octopus.dev/dispatch": True}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture corrected dispatch" if corrected else "fixture explicit dispatch"
        frames = await _turn(address, sid, "dispatch", prompt)
        assert frames[-1]["content"]["status"] == "success"
        children = {event["task_id"]: event for event in frames if event.get("task_id") in ("alpha", "beta")}
        assert len(children) == 2
        dispatch, wait = [event["runtime_metadata"]["tool_call_id"] for event in frames if event["type"] == "tool_use"]
        invocations = [event for event in frames if event.get("acp_subagent_invocation")]
        bindings = [event["acp_dispatch"] for event in invocations if event["card_id"] == dispatch]
        expected = [child["card_id"] for child in children.values()]
        assert bindings == [[], expected[:1], expected]
        witness = None if corrected else dispatch
        assert all(child.get("acp_dispatch_call") == witness for child in children.values())
        snapshot = await client.get(f"/api/sessions/{sid}", params={"view": "browser"})
        observed = {row["tool_input"]["card_id"]: row["tool_input"].get("acp_dispatch_call")
                    for row in snapshot.json()["messages"] if row["type"] == "native_subagent"
                    and row["tool_input"]["card_id"] in expected}
        assert observed == dict.fromkeys(expected, witness)
        assert all(not event["acp_dispatch"] for event in invocations if event["card_id"] == wait)
        for child in children.values():
            response = await client.get(f"/api/sessions/{sid}/native-details/{child['seq']}")
            assert response.status_code == 200, response.text
            assert [row["content"] for row in response.json()["messages"]] == [child["task_id"]]
        page = await client.get(f"/api/sessions/{sid}/messages",
                                params={"before_seq": invocations[-2]["seq"] + 1, "limit": 1, "view": "browser"})
        saved, = page.json()["messages"]
        assert saved["acp_subagent_invocation"] and saved["tool_input"]["acp_dispatch"] == expected
        assert saved["tool_input"]["description"] == "Review both files"


@pytest.mark.parametrize("overflow", [False, True])
async def test_resume_message_origin_and_gap_follow_the_first_frame(overflow):
    run, driver, update = _child_driver(resumed=False)
    driver._session_id, driver._resuming_root = None, "root"
    try:
        update("root", "subagent_update", sessionId="reader", title="First", state={"state": "running"})
        first = driver._children.get("reader").work
        initial = {"content": [{"type": "text", "text": "first."}]} if overflow else {}
        update("reader", "session_message", messageId="m", senderSessionId="root", **initial)
        update("root", "subagent_update", sessionId="reader", state={"state": "idle", "stopReason": "end_turn"})
        update("root", "subagent_update", sessionId="reader", state={"state": "running"})
        second = driver._children.get("reader").work
        assert first != second
        tail = "x" * (antigravity_acp.EVENT_BUFFER_BYTES // 4) if overflow else "late."
        update("reader", "session_message_chunk", messageId="m", content={"type": "text", "text": tail})
        update("root", "subagent_update", sessionId="reader", title="Second")
        update("reader", "session_message", messageId="n", content=[{"type": "text", "text": "new."}])
        driver._session_id, driver._resuming_root, driver._resumed = "root", None, True
        events = driver._promote_resume_updates(run).events
        more = update("reader", "session_message_chunk", messageId="n", content={"type": "text", "text": "more."})
        events.extend(more.events)
        events.extend(driver.connection_eof(run, clean=True).events)

        def message_rows(identifier):
            return [(event.observation_work, event.content) for event in events
                    if (event.tool_input or {}).get("acp_session_message", {}).get("message_id") == identifier]

        original = message_rows("m")
        assert [work for work, _ in original] == [first] * (1 if overflow else 2)
        assert original[-1][1] == ("first." if overflow else "late.")
        gaps = [event.observation_work for event in events if event.work_observation and event.work_observation.truncated]
        assert gaps == ([first] if overflow else [])
        assert message_rows("n") == [(second, "new."), (second, "more.")]
        assert driver._children.get("reader").title == "Second"
    finally:
        await run.stop()


@pytest.mark.parametrize("late", ["staged", "live", "after-stop"])
async def test_dropped_participants_cannot_move_their_message_to_the_next_child_work(late):
    run, driver, update = _child_driver(resumed=False)
    driver._session_id, driver._resuming_root = None, "root"
    try:
        update("root", "subagent_update", sessionId="reader", state={"state": "running"})
        first = driver._children.get("reader").work
        oversized = "x" * (antigravity_acp.EVENT_BUFFER_BYTES // 4)
        update("reader", "agent_message_chunk", content={"type": "text", "text": oversized})

        def promote():
            driver._session_id, driver._resuming_root, driver._resumed = "root", None, True
            return driver._promote_resume_updates(run).events

        events = promote() if late == "after-stop" else []
        update("reader", "session_message", messageId="m", senderSessionId="root", recipientSessionId="reader")
        update("root", "subagent_update", sessionId="reader", state={"state": "idle", "stopReason": "end_turn"})
        update("root", "subagent_update", sessionId="reader", state={"state": "running"})
        second = driver._children.get("reader").work
        if late == "live":
            events.extend(promote())
        tail = update("reader", "session_message_chunk", messageId="m", content={"type": "text", "text": "old."})
        assert not tail.activity
        events.extend(tail.events)
        current = update("reader", "session_message", messageId="n", content=[{"type": "text", "text": "new."}])
        events.extend(current.events)
        if late == "staged":
            events.extend(promote())
        events.extend(driver.connection_eof(run, clean=True).events)
        gaps = [event.observation_work for event in events if event.work_observation and event.work_observation.truncated]
        assert gaps == [first]
        assert [(event.observation_work, event.content) for event in events
                if (event.tool_input or {}).get("acp_session_message")] == [(second, "new.")]
    finally:
        await run.stop()


@pytest.mark.parametrize("resuming", [False, True])
async def test_message_activity_tracks_the_first_unshown_segment(monkeypatch, resuming):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", 0)
    run, driver, update = _child_driver(resumed=not resuming)
    if resuming:
        driver._session_id, driver._resuming_root = None, "root"
    else:
        _write_prompt(run, driver)
    try:
        update("root", "subagent_update", sessionId="reader", state={"state": "running"})
        first = driver._children.get("reader")
        update("reader", "session_message", messageId="old", senderSessionId="root")
        if resuming:
            driver._session_id, driver._resuming_root, driver._resumed = "root", None, True
            driver._promote_resume_updates(run)
            _write_prompt(run, driver)
        update("root", "subagent_update", sessionId="reader", state={"state": "idle", "stopReason": "end_turn"})
        update("root", "subagent_update", sessionId="reader", state={"state": "running"})
        current = driver._children.get("reader")
        assert first.work is current.work is None and first.work_segment != current.work_segment
        before = current.last_progress_at
        body = {"type": "text", "text": "progress"}
        late = update("reader", "session_message_chunk", messageId="old", content=body)
        assert not late.activity and not late.events and current.last_progress_at == before
        fresh = update("reader", "session_message_chunk", messageId="new", content=body)
        assert fresh.activity and not fresh.events and current.last_progress_at > before
    finally:
        await run.stop()


@pytest.mark.parametrize("card_limit", [2, 3])
async def test_full_message_owner_index_preserves_known_work_and_blocks_unattributed_tails(monkeypatch, card_limit):
    from server.harness import _agy_acp_children, _agy_acp_messages

    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", card_limit)
    monkeypatch.setattr(_agy_acp_messages, "_OWNER_LIMIT", 2)
    run, driver, update = _child_driver()
    _write_prompt(run, driver)
    try:
        for session in ("left", "right"):
            update("root", "subagent_update", sessionId=session, state={"state": "running"})
            update(session, "session_message", messageId="known", senderSessionId="root")
        left = driver._children.get("left").work
        right = driver._children.get("right").work
        events = update("left", "session_message", messageId="lost", senderSessionId="root").events
        update("root", "subagent_update", sessionId="left", state={"state": "idle", "stopReason": "end_turn"})
        events.extend(update("root", "subagent_update", sessionId="left", state={"state": "running"}).events)
        current = driver._children.get("left")
        assert (current.work is None) == (card_limit == 2)
        before = current.last_progress_at
        for session, message, active in (("left", "lost", False), ("left", "known", False), ("right", "known", True)):
            patch = update(session, "session_message_chunk", messageId=message, content={"type": "text", "text": message})
            assert patch.activity is active
            assert current.last_progress_at == before
            events.extend(patch.events)
        events.extend(driver.connection_eof(run, clean=True).events)
        assert sum(event.error_code == "native_observation_truncated" for event in events) == 1
        assert [(event.observation_work, event.content) for event in events
                if (event.tool_input or {}).get("acp_session_message")] == [(left, "known"), (right, "known")]
        assert driver.activity_observation()["activity_coverage_limited"]
    finally:
        await run.stop()


async def test_resume_staging_keeps_receipts_when_the_next_child_work_has_no_card(monkeypatch):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", 1)
    run, driver, update = _child_driver(resumed=False)
    driver._session_id, driver._resuming_root = None, "root"
    try:
        update("root", "subagent_update", sessionId="reader", state={"state": "running"})
        update("reader", "session_message", messageId="m", content=[{"type": "text", "text": "first."}])
        update("reader", "tool_call", toolCallId="t", name="read", status="in_progress")
        update("reader", "compaction_update", compactionId="x", status="in_progress")
        update("root", "subagent_update", sessionId="reader", state={"state": "idle", "stopReason": "end_turn"})
        update("root", "subagent_update", sessionId="reader", state={"state": "running"})
        update("reader", "session_message_chunk", messageId="m", content={"type": "text", "text": "tail."})
        update("reader", "tool_call_update", toolCallId="t", status="completed", rawOutput="receipt")
        update("reader", "compaction_update", compactionId="x", status="completed")
        driver._session_id, driver._resuming_root, driver._resumed = "root", None, True
        events = [*driver._promote_resume_updates(run).events, *driver.connection_eof(run, clean=True).events]
        assert any(event.content == "tail." for event in events)
        assert any((event.tool_patch or {}).get("raw_output") == "receipt" for event in events)
        assert len([event for event in events if event.type == "native_compaction"]) == 2
    finally:
        await run.stop()


@pytest.mark.parametrize("oversized", [False, True])
async def test_acp_message_admission_and_truncation_follow_original_work(monkeypatch, oversized):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", 2 if oversized else 1)
    run, driver, update = _child_driver()
    first = update("root", "subagent_update", sessionId="reader", state={"state": "running"}).events[0]
    update("reader", "session_message", messageId="m", content=[{"type": "text", "text": "first."}])
    update("root", "subagent_update", sessionId="reader", state={"state": "idle", "stopReason": "end_turn"})
    update("root", "subagent_update", sessionId="reader", state={"state": "running"})
    late = update("reader", "session_message_chunk", messageId="m",
                  content={"type": "text", "text": "x" * 500000 if oversized else "original tail."})
    events = [*late.events, *driver.connection_eof(run, clean=True).events,
              *driver.retirement_events("native_session_closed")]
    if oversized:
        assert {event.observation_work.card_id for event in events if event.work_observation and event.work_observation.truncated} == {
            first.observation_work.card_id}
    else:
        assert any(event.observation_work == first.observation_work and event.content == "original tail." for event in events)


async def test_acp_late_message_and_tool_settle_in_the_original_work_after_restart(acp_installation, monkeypatch):
    # The redactor holds the trailing "e" in " late" until the stream closes.
    monkeypatch.setattr(settings, "auth_token", "example-test-token")
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "two-works", "fixture child works twice")
        assert frames[-1]["content"]["status"] == "success"
        cards = {event["card_id"]: event for event in frames if event.get("task_id") == "reader"}
        assert len(cards) == 2
        patches = [frame for frame in frames if frame["type"] == "native_compaction"]
        assert [frame["runtime_metadata"]["record"]["work"]["card_id"] for frame in patches] == [next(iter(cards))] * 3
        assert all(card["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"
                   for card in cards.values())
    async with boot() as (client, _):
        details = []
        for card in cards.values():
            response = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
            assert response.status_code == 200, response.text
            details.append(response.json())
        first, second = details
        assert [row["content"] for row in first["messages"] if row["type"] == "native_compaction"] == [
            frame["content"] for frame in patches]
        assert [(detail["child"]["name"], detail["child"]["stop_reason"]) for detail in details] == [
            ("First", "end_turn"), ("Second", "cancelled")]
        opening, *late = [row for row in first["messages"] if row["type"] == "text"]
        assert opening["content"] == "first message"
        assert opening["tool_input"]["acp_session_message"]["replace_content"]
        assert all(row["tool_input"]["acp_session_message"]["message_id"] == "m" for row in (opening, *late))
        assert not any(row["tool_input"]["acp_session_message"].get("replace_content") for row in late)
        assert "".join(row["content"] for row in late) == " late"
        assert any(row["type"] == "tool_patch" and row["content"].get("raw_output") == "old result"
                   for row in first["messages"])
        assert [row["content"] for row in second["messages"]] == ["second output"]


async def test_acp_session_communication_and_tool_reference_keep_separate_observations(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "communication", "fixture child communication")
        assert frames[-1]["content"]["status"] == "success"
        card = next(event for event in frames if event["type"] == "subagent" and event["name"] == "Recipient")
        tool, = [event for event in frames if event["type"] == "tool_use" and event["tool"] == "invoke_subagent"]
        updates = [event["content"]["content"] for event in frames if event["type"] == "tool_patch"
                   and event["tool_use_id"] == tool["tool_use_id"] and "content" in event["content"]]
        assert updates == [[{"type": "session", "sessionId": "message-child"}]]
        response = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert response.status_code == 200, response.text
        messages = response.json()["messages"]
        assert [(row["role"], row["content"], row["tool_input"]["acp_session_message"]["message_id"]) for row in messages] == [
            ("system", "Shared work", "incoming"), ("system", " instructions", "incoming"),
        ]
        assert {event["card_id"] for event in frames if event["type"] == "subagent"} == {
            card["card_id"], tool["runtime_metadata"]["tool_call_id"]}
        assert [frame["session"] for frame in _wire(work) if frame.get("method") == "session/prompt"] == [NATIVE_SESSION]


async def test_completed_child_progress_retains_sender_but_no_answer_phase(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    (work / "child-progress").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "child-progress", "fixture child communication")
        status = [frame for frame in frames if frame.get("task_id") == "message-child"][-1]
        assert status["status"] == "completed"
        progress, = [frame for frame in frames if frame.get("content") == "Checking notes"]
        assert progress["type"] == "assistant_text"
        patch = progress["tool_input"]["acp_session_message"]
        assert patch["sender_session_id"] == "message-child"
        assert patch["recipient_session_id"] == NATIVE_SESSION
        assert progress["runtime_metadata"]["record"]["work"]["card_id"] == status["card_id"]
    async with boot() as (client, _):
        snapshot = await client.get(f"/api/sessions/{sid}?view=browser")
        assert snapshot.status_code == 200
        row, = [row for row in snapshot.json()["messages"] if row["seq"] == progress["seq"]]
        assert (row["role"], row["type"], row["content"]) == ("system", "text", "Checking notes")
        assert row["tool_input"]["acp_session_message"] == patch
        assert row["runtime_metadata"]["record"]["work"]["card_id"] == status["card_id"]
        assert not row["runtime_metadata"].get("native")


async def test_acp_split_communication_replaces_once_and_records_overflow(acp_installation, monkeypatch):
    from server.harness import _agy_acp_messages

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(_agy_acp_messages, "_STREAM_LIMIT", 1)
    monkeypatch.setattr(settings, "auth_token", "token123")
    boot, _, work, agent_id = acp_installation
    (work / "split-session-message").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "split-communication", "fixture child communication")
        assert frames[-1]["content"]["status"] == "success"
        card = next(frame for frame in frames if frame.get("task_id") == "message-child")
        response = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert response.status_code == 200, response.text
        detail = response.json()
        patches = [(row["content"], row["tool_input"]["acp_session_message"]) for row in detail["messages"]]
        assert [content for content, patch in patches if patch.get("replace_content")] == ["Shared work", "first t"]
        assert patches[-1][0] == "ail."
        assert {patch["message_id"] for _, patch in patches} == {"incoming"}
        assert detail["child"]["runtime_metadata"]["record"]["observation"]["truncated"]


async def test_acp_repeated_child_announcement_does_not_refresh_activity(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    (work / "split-session-message").touch()
    activity = []
    parse_update = AntigravityDriver._update

    def observe(driver, io, params, **kwargs):
        output = parse_update(driver, io, params, **kwargs)
        if params["update"] == {"sessionUpdate": "subagent_update", "sessionId": "message-child", "title": "Recipient"}:
            activity.append(output.activity is True or (output.activity is None and bool(output.events)))
        return output

    monkeypatch.setattr(AntigravityDriver, "_update", observe)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "repeat-child", "fixture child communication")
        assert frames[-1]["content"]["status"] == "success"
        assert activity == [False]


@pytest.mark.parametrize("mode", ["repeated", "changing", "many"])
async def test_acp_child_announcements_preserve_root_queue_capacity(acp_peer, monkeypatch, mode):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")

    async def record(_):
        pass

    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(5):
            await run.start(f"fixture {mode} announcements", str(work))
            while not any("announcement_permission" in row for row in _wire(work)):
                await asyncio.sleep(.01)
            # The caller has not drained the burst. The root prompt remains
            # open until the child state is delivered independently.
            assert run.collection_error is None
            stream = run.stream()
            frames = []
            expected_completed = {f"child-{index}" for index in range(32)} if mode == "many" else {"announcement-flood"}
            completed = set()
            async for event in stream:
                frames.append(event)
                if event.work_observation is not None and event.work_observation.status == "completed":
                    assert event.work_observation.observation_status == "open"
                    completed.add(event.subagent.task_id)
                    if completed == expected_completed:
                        break
            assert run.native_terminal_status is None
            (work / "finish-announcements").touch()
            frames.extend([event async for event in stream])
            await run.wait_retirement()
        assert run.collection_error is None
        assert [row["announcement_permission"] for row in _wire(work) if "announcement_permission" in row] == [
            {"outcome": {"outcome": "cancelled"}},
        ]
        assert any(event.type == "text" and event.content == "Independent root answer after announcements." for event in frames)
        assert frames[-1].type == "result" and not frames[-1].is_error
        assert [(event.tool_patch or {}).get("raw_output") for event in frames if event.type == "tool_patch"] == [
            f"Independent tool {index}" for index in range(70)
        ]
        cards = [event.work_observation for event in frames if event.work_observation is not None]
        assert cards[-1].status == "completed" and cards[-1].truncated == (mode != "repeated")
        if mode == "repeated":
            assert len(cards) == 3
    finally:
        await run.stop()


async def test_acp_coverage_gap_keeps_full_root_queue_and_original_permission(acp_peer, monkeypatch):
    from server.harness.events import (
        EVENT_BUFFER_COUNT,
        WORK_OBSERVATION_LIMIT,
        HarnessEvent,
    )

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")

    async def record(_):
        pass

    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture saturated coverage queue", str(work))
            while sum(event.observation_budget == "work_anchor" for event, _ in run._event_queue) < WORK_OBSERVATION_LIMIT:
                await asyncio.sleep(.01)
            existing = sum(event.observation_budget is None for event, _ in run._event_queue)
            prefix = [HarnessEvent(type="text", content=f"Root record {index}")
                      for index in range(EVENT_BUFFER_COUNT - existing)]
            for event in prefix:
                await run.emit_event(event)
            (work / "release-coverage-gap").touch()
            while not any("announcement_permission" in row for row in _wire(work)):
                assert run.collection_error is None
                await asyncio.sleep(.01)
            assert run.collection_error is None
            (work / "finish-announcements").touch()
            events = [event async for event in run.stream()]
        assert run.collection_error is None
        gap, = [event for event in events if event.error_code == "native_observation_truncated"]
        assert [event for event in events[:events.index(gap)] if event in prefix] == prefix
        assert [row["announcement_permission"] for row in _wire(work) if "announcement_permission" in row] == [
            {"outcome": {"outcome": "cancelled"}},
        ]
        assert events[-1].type == "result" and not events[-1].is_error
    finally:
        await run.stop()


def _write_prompt(run, driver, attempt="attempt"):
    driver._input = antigravity_acp.AcpNativeInputEvidence(
        input_id="request", attempt_id=attempt, rpc_id="prompt", thread_id="root", state="unknown",
        connection_generation=driver._connection.generation,
    )
    run.input_may_have_run = True


async def test_parallel_acp_calls_keep_one_body_per_pair_and_settle():
    run, driver, update = _child_driver()
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        for number, call in enumerate(("a", "b"), 1):
            body = {"text": call * 300_000, "options": [False, 1]}
            frame = update("root", "tool_call", toolCallId=call, name="read", status="in_progress",
                           args=body, rawInput={"options": [False, 1], "text": call * 300_000})
            assert any(event.type == "tool_use" for event in frame.events)
            size = driver.output_capacity_observation()["resident_tool_bytes"]
            assert 300_000 * number < size < 310_000 * number
        for call in ("a", "b"):
            frame = update("root", "tool_call_update", toolCallId=call, status="completed")
            assert [event.type for event in frame.events] == ["tool_result"]
        assert run.collection_error is None
    finally:
        await run.stop()


@pytest.mark.parametrize("left,right", [
    ([True], [1]), ([False], [0.0]), ([1, 2], [2, 1]), ({"password": "one"}, {"password": "two"}),
])
async def test_acp_distinct_inputs_cost_two_bodies_even_after_masking(left, right):
    run, driver, update = _child_driver()
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        frame = update("root", "tool_call", toolCallId="a", name="read", status="in_progress",
                       args={"nested": left, "text": "x" * 20_000}, rawInput={"nested": right, "text": "x" * 20_000})
        opening, patch = frame.events
        expected = {"password": "[redacted]"} if isinstance(right, dict) else right
        assert json.dumps(opening.tool_input["nested"]) == json.dumps(expected)
        assert json.dumps(patch.tool_patch["raw_input"]["nested"]) == json.dumps(expected)
        assert driver.output_capacity_observation()["resident_tool_bytes"] > 40_000
    finally:
        await run.stop()


@pytest.mark.parametrize("first,second", [("args", "rawInput"), ("rawInput", "args")])
async def test_acp_equal_late_source_shares_until_a_masked_correction(first, second):
    run, driver, update = _child_driver()
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        body = {"text": "a" * 20_000, "password": "one"}
        opening = update("root", "tool_call", toolCallId="a", name="read", status="in_progress", **{first: body})
        assert opening.events[0].tool_input["password"] == "[redacted]"
        echo = update("root", "tool_call_update", toolCallId="a", **{second: dict(reversed(body.items()))})
        assert [e.type for e in echo.events] == (["tool_patch"] if second == "rawInput" else [])
        assert 20_000 < driver.output_capacity_observation()["resident_tool_bytes"] < 21_000
        for password in ("two", "one"):
            correction = update("root", "tool_call_update", toolCallId="a", **{second: {**body, "password": password}})
            assert not correction.events
            assert driver.output_capacity_observation()["resident_tool_bytes"] > 40_000
    finally:
        await run.stop()


async def test_acp_unretained_terminal_still_settles_without_dispatching_a_card():
    run, driver, update = _child_driver()
    run.bind_tool_context("request", "attempt")
    driver._dispatch_evidence = True
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        update("root", "tool_call", toolCallId="busy", status="in_progress", args={"data": "a" * 800_000})
        terminal = update("root", "tool_call", toolCallId="reader", name="invoke_subagent", status="completed",
                          args={"data": "b" * 300_000}, content=[{"type": "session", "sessionId": "beta"}])
        assert [e.type for e in terminal.events] == ["tool_use", "tool_patch", "tool_result"]
        late = update("root", "subagent_update", sessionId="beta", state={"state": "running"},
                      _meta={"octopus.dev/dispatch": {"toolCallId": "reader", "segment": 1}})
        assert late.events and not any((e.tool_input or {}).get("acp_dispatch_call") for e in late.events)
        assert driver.output_capacity_observation()["resident_tools"] == 1
        assert run.collection_error is None
    finally:
        await run.stop()


async def test_acp_late_raw_input_preserves_type_after_masked_key_collision():
    run, driver, update = _child_driver()
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        args = {"password=first": True, "password=second": 1}
        opening, = update("root", "tool_call", toolCallId="a", name="read", status="in_progress", args=args).events
        assert type(opening.tool_input["password=[redacted]"]) is int
        patch, = update("root", "tool_call_update", toolCallId="a", rawInput=dict(reversed(args.items()))).events
        assert patch.tool_patch["raw_input"]["password=[redacted]"] is True
        for fields in (opening.tool_input, patch.tool_patch["raw_input"]):
            assert {type(value) for key, value in fields.items() if key.startswith("password=[redacted]")} == {bool, int}
            assert not args.keys() & fields.keys()
    finally:
        await run.stop()


async def test_acp_split_overflow_preserves_other_work_pending_result_and_last_preview():
    run, driver, update = _child_driver()
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        body = {"data": "a" * 300_000, "Prompt": "Old"}
        update("root", "tool_call", toolCallId="reader", status="in_progress",
               name="invoke_subagent", args=body, rawInput=body)
        pending = update("root", "tool_call", toolCallId="waiting", status="completed",
                         args=body, rawInput=body, rawOutput="Started bg task `unknown`.")
        assert not any(event.type == "tool_result" for event in pending.events)
        before = driver.output_capacity_observation()
        assert before["resident_tools"] == 2
        rejected = update("root", "tool_call_update", toolCallId="reader",
                          rawInput={"data": "b" * 500_000, "Prompt": "Rejected"})
        assert run.collection_error is not None
        assert not rejected.events
        after = driver.output_capacity_observation()
        assert after["resident_tools"] == 2 and after["resident_tool_bytes"] == before["resident_tool_bytes"]
        final = update("root", "tool_call_update", toolCallId="reader", status="completed")
        assert [event.subagent.description for event in final.events if event.subagent] == ["Old"]
        tail = driver.connection_eof(run, clean=False)
        assert [event.tool_call_id for event in tail.events if event.type == "tool_result"] == [
            pending.events[0].tool_call_id,
        ]
    finally:
        await run.stop()


@pytest.mark.parametrize("prefix", ["x" * 1024, "password="], ids=["truncated", "redacted"])
async def test_acp_changed_original_prompt_can_reclaim_preview_with_same_display(prefix):
    run, driver, update = _child_driver()
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        old = {"Prompt": prefix + "first"}
        events = update("root", "tool_call", toolCallId="reader", name="invoke_subagent",
                        status="in_progress", args=old, rawInput=old).events
        events += update("root", "tool_call_update", toolCallId="reader", rawInput={"Prompt": "New"}).events
        events += update("root", "tool_call_update", toolCallId="reader", args={"Prompt": prefix + "second"}).events
        labels = [e.subagent.description for e in events if e.subagent]
        displayed = prefix + ("[redacted]" if prefix == "password=" else "")
        assert labels == [displayed, "New", displayed]
    finally:
        await run.stop()


async def test_invocation_preview_uses_each_sources_last_real_change():
    run, driver, update = _child_driver()
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    _write_prompt(run, driver)
    try:
        old = {"Role": "Reader", "TypeName": "read", "Prompt": "Old", "data": "x" * 20_000}
        events = update("root", "tool_call", toolCallId="reader", name="invoke_subagent",
                        status="in_progress", args=old, rawInput=old).events

        def patch(**fields):
            return update("root", "tool_call_update", toolCallId="reader", **fields).events

        new = {**old, "Role": "Writer", "Prompt": "New"}
        events += patch(rawInput=new)
        assert driver.output_capacity_observation()["resident_tool_bytes"] > 40_000
        assert events[-1].subagent.description == "New"
        for fields in ({"args": old}, {"args": {}}, {"args": {"Prompt": " "}}, {"rawInput": None},
                       {"status": "in_progress"}, {"args": {**old, "data": "changed"}}):
            assert not patch(**fields)
        events += patch(args={**old, "TypeName": "edit"})
        events += patch(args={**old, "Prompt": "Third", "TypeName": "edit"})
        events += patch(args={**old, "Prompt": "Fourth"}, rawInput={**new, "Role": "Editor", "Prompt": "Other"})
        events += patch(args=old, rawInput=old, status="completed")
        assert driver.output_capacity_observation()["resident_tool_bytes"] > 40_000
        assert [(e.subagent.name, e.tool_input["acp_type"], e.subagent.description) for e in events if e.subagent] == [
            ("Reader", "read", "Old"), ("Writer", "read", "New"), ("Writer", "edit", "New"),
            ("Writer", "edit", "Third"), ("Editor", "read", "Fourth"), ("Reader", "read", "Old"),
        ]
        assert [e.tool_patch["raw_input"]["Prompt"] for e in events if e.tool_patch] == ["Old", "New", "Other", "Old"]
        assert sum(e.type == "tool_result" for e in events) == 1
    finally:
        await run.stop()


async def test_invocation_card_tracks_visible_changes_per_call_and_attempt():
    identities = set()
    for attempt in ("first", "retry"):
        run, driver, update = _child_driver()
        driver._standard_children = False
        run.bind_tool_context("request", attempt)
        driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
        _write_prompt(run, driver, attempt)
        try:
            for call in ("reader1", "reader2"):
                events = update("root", "tool_call", toolCallId=call, name="invoke_subagent",
                                status="in_progress", args={"TypeName": "research"}).events
                for suffix in ("a", "b"):
                    patch = update("root", "tool_call_update", toolCallId=call,
                                   args={"Role": "Reviewer", "TypeName": "research",
                                         "Prompt": "x" * 1024 + suffix})
                    assert not patch.activity
                    events.extend(patch.events)
                events.extend(update("root", "tool_call_update", toolCallId=call, status="failed").events)
                cards = [event.subagent for event in events if event.type == "subagent"]
                assert [(card.name, card.status) for card in cards] == [
                    ("research", "running"), ("Reviewer", "running"), ("Reviewer", "failed")]
                assert len({card.card_id for card in cards}) == 1
                identities.add(cards[0].card_id)
        finally:
            await run.stop()
    assert len(identities) == 4


async def test_ordinary_resume_skips_activity_work_for_replayed_reads(monkeypatch):
    run, driver, update = _child_driver()
    driver._standard_children = False
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    body = "x" * (64 * 1024)
    payload = json.dumps(body).encode()
    digest = antigravity_acp.hashlib.sha256
    paths = antigravity_acp.acp_file_path_groups
    digests = path_checks = 0

    def count_digest(data):
        nonlocal digests
        digests += data == payload
        return digest(data)

    def count_paths(fields):
        nonlocal path_checks
        path_checks += 1
        return paths(fields)

    try:
        read = dict(name="read_file", kind="read", status="in_progress", rawOutput=body,
                    locations=[{"path": "README.md"}])
        with monkeypatch.context() as patch:
            patch.setattr(antigravity_acp.hashlib, "sha256", count_digest)
            patch.setattr(antigravity_acp, "acp_file_path_groups", count_paths)
            for i in range(100):
                frame = update("root", "tool_call_update" if i else "tool_call", toolCallId="old", **read)
                assert not frame.events and not frame.activity
        assert (digests, path_checks) == (0, 0)
        _write_prompt(run, driver)
        late = update("root", "tool_call_update", toolCallId="old", name="read_file", status="completed", rawOutput="tail")
        assert not late.activity and any(event.type == "tool_patch" for event in late.events)
        assert update("root", "tool_call", toolCallId="new", **read).activity
        assert not update("root", "tool_call_update", toolCallId="new", **read).activity
        assert update("root", "tool_call_update", toolCallId="new", rawOutput="more").activity
    finally:
        await run.stop()


@pytest.mark.parametrize("history_size", [4096, 4097, "bytes"])
async def test_ordinary_resume_history_leaves_capacity_for_the_current_tool(history_size):
    run, driver, update = _child_driver()
    driver._standard_children = False
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    terminal = {"name": "invoke_subagent", "status": "completed", "rawOutput": "done"}
    try:
        ids = ["0", "x" * (256 * 1024)] if history_size == "bytes" else list(map(str, range(history_size)))
        for identifier in ids:
            assert not update("root", "tool_call", toolCallId=identifier, **terminal).activity
        _write_prompt(run, driver)
        for identifier in (ids[0], ids[-1]):
            late = update("root", "tool_call_update", toolCallId=identifier, **terminal)
            assert not late.activity
            if identifier == ids[0]:
                assert any(event.type == "tool_patch" for event in late.events)
        assert run.activity_observation()["acp_subagent_invocations"] == 0
        assert driver.output_capacity_observation()["tool_identity_count"] == 0
        assert driver.output_capacity_observation()["tool_identity_bytes"] == 0
        current = update("root", "tool_call", toolCallId="current", name="invoke_subagent", status="in_progress")
        assert current.activity and any(event.type == "tool_use" for event in current.events)
        assert update("root", "tool_call_update", toolCallId="current", **terminal).activity
        assert run.collection_error is None
        assert not run.activity_observation()["activity_coverage_limited"]
        assert run.activity_observation()["acp_subagent_invocations"] == 1
        assert driver.output_capacity_observation()["tool_identity_count"] == 1
    finally:
        await run.stop()


@pytest.mark.parametrize("declared", [False, True])
async def test_resume_metadata_and_load_playback_are_not_live_activity(declared):
    # AGY 1.5.31 steer_resume and steer_session_load, reduced to the update order.
    run, driver, _ = _child_driver()
    driver._standard_children = declared
    run.bind_tool_context("request", "attempt")
    driver._output = antigravity_acp._OutputStream(antigravity_acp.AcpOutputRedactor(()))
    ticks = []
    run.bind_activity(lambda _: ticks.append(run.activity_scope))

    async def update(kind, **fields):
        await run.deliver_driver_output(lambda: driver.receive_frame(run, {
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": "root", "update": {"sessionUpdate": kind, **fields}},
        }))

    try:
        for kind in ("config_option_update", "config_option_update", "available_commands_update",
                     "available_commands_update", "session_info_update", "available_commands_update", "usage_update"):
            await update(kind)
        await update("agent_message_chunk", content={"type": "text", "text": "Earlier root"})
        await update("tool_call", toolCallId="done", status="completed", name="invoke_subagent")
        await update("tool_call", toolCallId="old", status="in_progress", name="invoke_subagent")
        await update("tool_call_update", toolCallId="partial", status="completed")
        if declared:
            await update("session_message", messageId="old", content=[{"type": "text", "text": "Earlier"}])
        assert not ticks
        _write_prompt(run, driver)
        for call in ("done", "old", "partial"):
            await update("tool_call_update", toolCallId=call, name="invoke_subagent", status="completed", rawOutput="Tail")
        assert not ticks and run.activity_observation()["acp_subagent_invocations"] == 0
        if declared:
            await update("session_message_chunk", messageId="old", content={"type": "text", "text": " tail"})
            assert not ticks
        await update("agent_message_chunk", content={"type": "text", "text": "New progress"})
        assert ticks == ["root"]
        driver._replay = antigravity_acp._OpeningReplay("root", ("opening",), phase="loading")
        for n in range(2):
            await update("user_message_chunk", content={"type": "text", "text": "opening"})
            await update("tool_call", toolCallId=str(n), status="completed", name="invoke_subagent")
            await update("user_message_chunk", content={"type": "text", "text": "steer"})
            await update("agent_message_chunk", content={"type": "text", "text": "History"})
        assert ticks == ["root"]
        assert run.activity_observation()["acp_subagent_invocations"] == 0
    finally:
        await run.stop()


@pytest.mark.parametrize("presentation", ["visible", "truncated", "unshown"])
def test_acp_current_child_activity_is_independent_of_presentation(presentation, monkeypatch):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", int(presentation != "unshown"))
    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._session_id, driver._resumed, driver._standard_children = "root", True, True

    def update(session, kind, **fields):
        return driver._receive_update(run, {"sessionId": session, "update": {"sessionUpdate": kind, **fields}})

    _write_prompt(run, driver)
    assert not update("root", "subagent_update", sessionId="child", state={"state": "idle"}).activity
    child = driver._children.get("child")
    assert child is not None and (child.work is None) == (presentation == "unshown")
    if presentation == "truncated":
        child.record_detail_loss()
    running = {"sessionId": "child", "state": {"state": "running"}}
    assert update("root", "subagent_update", **running).activity is True
    assert not update("root", "subagent_update", **running, title="New label").activity
    assert update("child", "agent_message_chunk", content={"type": "text", "text": "Started."}).activity is True
    assert update("child", "agent_thought_chunk", content={"type": "text", "text": "More work."}).activity is True
    assert not update("child", "agent_message_chunk", content={"type": "text", "text": ""}).activity
    assert not update("stranger", "agent_message_chunk", content={"type": "text", "text": "Unknown child."}).activity
    driver._answer_sealed = True
    assert not update("child", "agent_message_chunk", content={"type": "text", "text": "Late."}).activity


@pytest.mark.parametrize("presentation", ["visible", "truncated", "unshown"])
async def test_acp_original_tool_and_state_progress_drive_the_activity_callback(presentation, monkeypatch, tmp_path):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", int(presentation != "unshown"))
    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._session_id, driver._resumed, driver._standard_children = "root", True, True
    driver._working_dir = str(tmp_path)
    _write_prompt(run, driver)
    ticks = []
    run.bind_activity(ticks.append)

    async def update(session, kind, activity, /, **fields):
        before = len(ticks)
        await run.deliver_driver_output(lambda: driver._receive_update(run, {
            "sessionId": session, "update": {"sessionUpdate": kind, **fields},
        }))
        assert len(ticks) - before == int(activity), (session, kind, fields)

    try:
        await update("root", "subagent_update", True, sessionId="child", state={"state": "running"})
        child = driver._children.get("child")
        assert child is not None
        if presentation == "truncated":
            child.record_detail_loss()
        for state in (None, {"state": "unknown"}, None, {"state": "running"}):
            await update("root", "subagent_update", False, sessionId="child", state=state)
        for kind, fields in [("session_info_update", {"title": "Display"}), ("usage_update", {"used": 20}),
                             ("plan", {"entries": []})] * 2:
            await update("child", kind, False, **fields)
        tool = {"toolCallId": "compile"}
        await update("child", "tool_call_update", False, **tool, status="in_progress")
        await update("child", "tool_call", True, **tool, status="pending", name="compile")
        await update("child", "tool_call_update", True, **tool, status="in_progress")
        await update("child", "tool_call_update", False, **tool, title="Working")
        await update("root", "subagent_update", False, sessionId="reference")
        await update("child", "tool_call_update", False, **tool, content=[{"type": "session", "sessionId": "reference"}])
        text_block = {"type": "content", "content": {"type": "text", "text": "Tool output"}}
        await update("child", "tool_call_update", True, **tool, content=[text_block])
        await update("child", "tool_call_update", False, **tool,
                     content=[{"type": "session", "sessionId": "reference"}, text_block])
        for priority in (.1, .6, .1):
            annotated = {"type": "content", "content": {**text_block["content"], "annotations": {"priority": priority}}}
            await update("child", "tool_call_update", False, **tool, content=[annotated])
        diff = {"type": "diff", "path": "/outside-one.py", "oldText": "Before", "newText": "Changed"}
        await update("child", "tool_call_update", True, **tool, content=[diff])
        await update("child", "tool_call_update", False, **tool, content=[{**diff, "path": "/outside-two.py"}])
        await update("child", "tool_call_update", True, **tool, content=[{**diff, "newText": "Changed again"}])
        await update("child", "tool_call_update", True, **tool, rawOutput="Step one", status="in_progress")
        await update("child", "tool_call_update", False, **tool, rawOutput="Step one", status="in_progress")
        await update("child", "tool_call_update", True, **tool, status="completed", rawOutput="Compiled")
        await update("child", "tool_call_update", False, **tool, status="completed", rawOutput="Compiled")
        await update("child", "tool_call", False, **tool, status="in_progress", name="compile")
        await update("child", "tool_call_update", False, **tool, rawOutput="Unattributed")
        read = {"toolCallId": "read"}
        paths = [[{"path": str(tmp_path / file)}] for file in ("before.py", "after.py")]
        await update("child", "tool_call", True, **read, kind="read", status="in_progress", locations=paths[0])
        await update("child", "tool_call_update", False, **read, locations=paths[0])
        await update("child", "tool_call_update", False, **read, locations=[{"path": "/outside-activity.py"}])
        await update("child", "tool_call_update", True, **read, locations=paths[1])
        await update("child", "tool_call_update", False, **read, locations=paths[0])
        executed = {"toolCallId": "execute"}
        await update("child", "tool_call", True, **executed, kind="execute", status="in_progress")
        await update("child", "tool_call_update", False, **executed, kind="read", locations=paths[0])
        await update("child", "tool_call_update", False, **executed, locations=paths[1])
        regressed = {"toolCallId": "regressed-read"}
        await update("child", "tool_call", True, **regressed, kind="read", status="in_progress")
        await update("child", "tool_call_update", False, **regressed, kind="execute", status="pending")
        await update("child", "tool_call_update", False, **regressed, status="in_progress", locations=paths[0])
        await update("child", "tool_call_update", True, **regressed, rawOutput="Independent output")
        await update("child", "tool_call_update", True, **regressed, status="completed")
        untyped = {"toolCallId": "untyped-read"}
        await update("child", "tool_call", True, **untyped, status="completed")
        await update("child", "tool_call_update", False, **untyped, kind="read", status="pending")
        await update("child", "tool_call_update", False, **untyped, locations=paths[0])
        await update("child", "tool_call_update", False, **untyped, kind="read", status="completed", locations=paths[0])
        editing = {"toolCallId": "edit"}
        reported_diff = {**diff, "path": paths[0][0]["path"]}
        await update("child", "tool_call", True, **editing, kind="edit", status="in_progress", content=[reported_diff])
        await update("child", "tool_call_update", False, **editing, locations=paths[1], content=[reported_diff])
        next_diff = {**reported_diff, "path": paths[1][0]["path"]}
        await update("child", "tool_call_update", True, **editing, locations=paths[1], content=[next_diff])
        await update("root", "subagent_update", True, sessionId="child", state={"state": "idle", "stopReason": "end_turn"})
        await update("child", "agent_message_chunk", False, content={"type": "text", "text": "Late detail"})
        await update("root", "subagent_update", True, sessionId="child", state={"state": "running"})
        await update("child", "tool_call_update", False, **executed, status="completed", rawOutput="Old segment")
    finally:
        await run.stop()


@pytest.mark.parametrize("presentation", ["visible", "truncated", "unshown"])
async def test_acp_session_message_activity_tracks_content_before_display(presentation, monkeypatch):
    from server.harness import _agy_acp_children, _agy_acp_messages

    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", int(presentation != "unshown"))
    if presentation == "truncated":
        monkeypatch.setattr(_agy_acp_messages, "_STREAM_LIMIT", 1)
    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._session_id, driver._resumed, driver._standard_children = "root", True, True
    _write_prompt(run, driver)
    ticks = []
    run.bind_activity(ticks.append)

    async def update(session, kind, activity, /, **fields):
        before = len(ticks)
        await run.deliver_driver_output(lambda: driver._receive_update(run, {
            "sessionId": session, "update": {"sessionUpdate": kind, **fields},
        }))
        assert len(ticks) - before == int(activity), (session, kind, fields)

    try:
        await update("root", "subagent_update", True, sessionId="child", state={"state": "running"})
        child = driver._children.get("child")
        assert child is not None
        if presentation == "truncated":
            await update("child", "session_message", False, messageId="initial", senderSessionId="root")
        message = {"messageId": "shared-note"}
        participants = {"senderSessionId": "root", "recipientSessionId": "child"}
        await update("child", "session_message", True, **message, **participants,
                     content=[{"type": "text", "text": "Begin "}])
        assert child.details_truncated == (presentation == "truncated")
        await update("child", "session_message_chunk", True, **message, content={"type": "text", "text": "working"})
        await update("child", "session_message", False, **message, **participants)
        await update("child", "session_message", False, **message,
                     content=[{"type": "text", "text": "Begin working", "annotations": {"priority": 1}}])
        await update("child", "session_message", False, **message, content=[{"type": "text", "text": None}])
        await update("child", "session_message", False, **message, content=[{"type": "text", "text": "Begin working"}])
        await update("child", "session_message_chunk", False, **message, content={"type": "text", "text": ""})
        await update("child", "session_message", False, messageId="", content=[{"type": "text", "text": "Invalid"}])
        await update("stranger", "session_message", False, **message, content=[{"type": "text", "text": "Unrelated"}])
        await update("root", "subagent_update", True, sessionId="other-child", state={"state": "running"})
        await update("other-child", "session_message", True, **message, content=[{"type": "text", "text": "Begin working"}])
        resource = {"uri": "file:///activity-resource"}
        for invalid in ({"type": "image", "data": "QQ=="}, {"type": "audio", "data": "QQ=="},
                        {"type": "image", "mimeType": "image/png", "data": "not base64"},
                        {"type": "resource", "resource": {"text": "QQ=="}},
                        {"type": "resource_link", "uri": resource["uri"], "name": None},
                        {"type": "resource_link", "uri": resource["uri"]}):
            await update("other-child", "session_message", False, **message, content=[invalid])
        for valid in ({"type": "image", "mimeType": "image/png", "data": "QQ=="},
                      {"type": "audio", "mimeType": "audio/wav", "data": "QQ=="},
                      {"type": "resource_link", "uri": resource["uri"], "name": ""}):
            await update("other-child", "session_message", True, **message, content=[valid])
            await update("other-child", "session_message", False, **message, content=[valid])
        for field in ("text", "blob"):
            body = [{"type": "resource", "resource": {**resource, field: "QQ=="}}]
            await update("other-child", "session_message", True, **message, content=body)
            await update("other-child", "session_message", False, **message, content=body)
        await update("other-child", "session_message", False, **message, content=[])
        await update("other-child", "session_message", True, **message, content=body)
        await update("root", "subagent_update", True, sessionId="child", state={"state": "idle", "stopReason": "end_turn"})
        await update("root", "subagent_update", True, sessionId="child", state={"state": "running"})
        await update("child", "session_message_chunk", False, **message, content={"type": "text", "text": "Old segment"})
        await update("child", "session_message_chunk", True, messageId="new", content={"type": "text", "text": "Now"})
        driver._answer_sealed = True
        await update("child", "session_message_chunk", False, **message, content={"type": "text", "text": "Late"})
    finally:
        await run.stop()


async def test_acp_session_message_participants_leave_activity_capacity_for_siblings(monkeypatch):
    from server.harness import _agy_acp_messages

    monkeypatch.setattr(_agy_acp_messages, "_ACTIVITY_LIMIT", 2)
    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._session_id, driver._resumed, driver._standard_children = "root", True, True
    _write_prompt(run, driver)
    ticks = []
    run.bind_activity(ticks.append)

    async def update(session, kind, **fields):
        before = len(ticks)
        await run.deliver_driver_output(lambda: driver._receive_update(run, {
            "sessionId": session, "update": {"sessionUpdate": kind, **fields},
        }))
        return len(ticks) - before

    try:
        for session in ("left", "right"):
            await update("root", "subagent_update", sessionId=session, state={"state": "running"})
        for index in range(3):
            assert await update("left", "session_message", messageId=f"metadata-{index}", senderSessionId="root") == 0
        body = {"type": "text", "text": "Work in progress."}
        for session in ("left", "right"):
            assert await update(session, "session_message", messageId="work", content=[body]) == 1
        assert not driver.activity_observation()["activity_coverage_limited"]
        assert await update("left", "session_message", messageId="untallied", content=[body]) == 0
        assert driver.activity_observation()["activity_coverage_limited"]
        assert await update("right", "session_message_chunk", messageId="work", content=body) == 1
    finally:
        await run.stop()


@pytest.mark.parametrize("presentation", ["visible", "unshown", "staging_full"])
async def test_acp_resume_retains_activity_when_details_cannot_be_staged(presentation, monkeypatch, tmp_path):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", int(presentation != "unshown"))
    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._resuming_root, driver._standard_children = "root", True
    driver._working_dir = str(tmp_path)
    ticks = []
    run.bind_activity(ticks.append)

    async def update(session, kind, activity, /, **fields):
        before = len(ticks)
        await run.deliver_driver_output(lambda: driver._receive_update(run, {
            "sessionId": session, "update": {"sessionUpdate": kind, **fields},
        }))
        assert len(ticks) - before == int(activity), (session, kind, fields)

    def resumed(_result):
        driver._session_id = driver._resuming_root
        driver._resuming_root = None
        driver._resumed = True

    try:
        async with driver._connection.request("session/resume", {"sessionId": "root"}, on_result=resumed) as (data, response):
            await update("root", "subagent_update", False, sessionId="child", state={"state": "running"})
            if presentation == "staging_full":
                for _ in range(antigravity_acp.EVENT_BUFFER_COUNT // 4 + 1):
                    await update("child", "agent_message_chunk", False, content={"type": "text", "text": "Optional."})
            tool = {"toolCallId": "resume-tool"}
            await update("child", "tool_call", False, **tool, kind="read", status="pending")
            untyped = {"toolCallId": "untyped-resumed-tool"}
            await update("child", "tool_call", False, **untyped, status="completed")
            message = {"messageId": "resume-note"}
            body = [{"type": "text", "text": "Before the response."}]
            await update("child", "session_message", False, **message, content=body)
            assert isinstance(data, bytes)
            await run.deliver_driver_output(lambda: driver.receive_frame(run, {
                "jsonrpc": "2.0", "id": json.loads(data)["id"], "result": {"sessionId": "root"},
            }))
            assert await response == {"sessionId": "root"} and not ticks
        await update("child", "agent_message_chunk", False, content={"type": "text", "text": "Before prompt."})
        _write_prompt(run, driver)
        await update("child", "tool_call_update", True, **tool, status="in_progress")
        await update("child", "tool_call_update", True, **tool, rawOutput="Read successfully")
        await update("child", "tool_call_update", False, **tool, rawOutput="Read successfully")
        await update("child", "tool_call_update", False, **untyped, kind="read", status="pending")
        locations = [{"path": str(tmp_path / "resumed.py")}]
        await update("child", "tool_call_update", False, **untyped, locations=locations)
        await update("child", "tool_call_update", False, **untyped, kind="read", status="completed", locations=locations)
        await update("child", "session_message", False, **message, content=body)
        await update("child", "session_message_chunk", True, **message, content={"type": "text", "text": " After."})
    finally:
        await run.stop()


@pytest.mark.parametrize("accepted", [True, False], ids=["matched-success", "matched-error"])
async def test_acp_resume_applies_confirmed_child_cancel_to_only_its_original_pending_requests(monkeypatch, accepted):
    from server.harness.driver_host import HostConnection

    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    run._connection = HostConnection(run.run_lease_id)
    driver._resuming_root, driver._standard_children = "root", True
    written = []

    async def write(frame, *, claim):
        claim()
        written.append(json.loads(frame))

    monkeypatch.setattr(run, "_write_control_frame", write)

    def state(value):
        driver._receive_update(run, {"sessionId": "root", "update": {
            "sessionUpdate": "subagent_update", "sessionId": "child", "state": value,
        }})

    def ask(identifier):
        driver.receive_frame(run, {"jsonrpc": "2.0", "id": identifier, "method": "elicitation/create",
                                   "params": {"sessionId": "child"}})

    def resumed(_result):
        driver._session_id = driver._resuming_root
        driver._resuming_root = None
        driver._resumed = True

    try:
        request = driver._connection.request("session/resume", {"sessionId": "root"},
                                             on_result=resumed, on_error=driver._discard_resume)
        async with request as (data, response):
            assert isinstance(data, bytes)
            state({"state": "running"})
            ask(50)
            await asyncio.gather(*tuple(run._question_replies))
            async with run._write_lock:
                ask(51)
                state({"state": "idle", "stopReason": "cancelled"})
                state({"state": "unknown"})
                ask(52)
                outcome = ({"result": {"sessionId": "root"}} if accepted
                           else {"error": {"code": -32000, "message": "Resume refused"}})
                driver.receive_frame(run, {"jsonrpc": "2.0", "id": json.loads(data)["id"], **outcome})
                if accepted:
                    assert await response == {"sessionId": "root"}
                else:
                    with pytest.raises(antigravity_acp.AcpRpcError, match="Resume refused"):
                        await response
                pending = tuple(run._question_replies)
            await asyncio.gather(*pending)
        assert len(written) == 3
        assert {frame["id"]: frame.get("result", frame.get("error", {}).get("code")) for frame in written} == {
            50: -32601, 51: {"action": "cancel"} if accepted else -32601, 52: -32601,
        }
    finally:
        await run.stop()


async def test_acp_parent_cancel_keeps_sibling_requests_beyond_the_display_budget(acp_installation, monkeypatch):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(_agy_acp_children, "WORK_OBSERVATION_LIMIT", 1)
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "parent-cancel", "fixture parent cancel scope")
            before = await _events(socket, lambda event: event["type"] == "subagent" and event.get("task_id") == "parent-awaited")
            run = managers[0].get_session(sid)._run.backend
            assert run is not None
            driver = run._driver
            assert isinstance(driver, AntigravityDriver)
            await driver.cancel_parent_work(run)
            after = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert after[-1]["content"]["status"] == "interrupted"
            assert any(event["type"] == "tool_use" and event.get("tool") == "sibling-response-observed" for event in after)
        cards = [event for event in before + after if event["type"] == "subagent"]
        assert {event["task_id"] for event in cards} == {"parent-awaited"}
        assert cards[-1]["status"] == "cancelled"
        wire = _wire(work)
        disposition, = [index for index, frame in enumerate(wire) if frame.get("disposition_request") == 143]
        close, = [index for index, frame in enumerate(wire) if frame.get("method") == "session/close"]
        assert disposition < close


@pytest.mark.parametrize("write_started", [False, True], ids=["before-write", "possibly-written"])
async def test_acp_stop_preserves_one_original_response_and_its_write_evidence(acp_installation, monkeypatch, write_started):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    managers = []
    write_frame = HarnessRun._write_control_frame
    entered_drain = asyncio.Event()

    async def block_original_drain(run, data, **kwargs):
        if json.loads(data).get("id") != 144:
            await write_frame(run, data, **kwargs)
            return
        assert run._process is not None and run._process.stdin is not None

        async def blocked():
            entered_drain.set()
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(run._process.stdin, "drain", blocked)
            await write_frame(run, data, **kwargs)

    if write_started:
        monkeypatch.setattr(HarnessRun, "_write_control_frame", block_original_drain)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "response-boundary", "fixture response write boundary")
            prefix = await _events(socket, lambda event: event["type"] == "subagent" and event.get("task_id") == "pending-form")
            run = managers[0].get_session(sid)._run.backend
            assert run is not None
            marker = work / "release-native-response"
            async with asyncio.timeout(5):
                if write_started:
                    marker.touch()
                    await entered_drain.wait()
                    await _stop(socket, sid, prefix)
                else:
                    async with run._write_lock:
                        marker.touch()
                        while 144 not in run._native_requests:
                            await asyncio.sleep(0.001)
                        await _stop(socket, sid, prefix)
                        while run.admission_closed_at is None:
                            await asyncio.sleep(0.001)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "interrupted"
        reply, = [frame for frame in _wire(work) if frame.get("disposition_request") == 144]
        if write_started:
            assert reply["disposition_error"]["code"] == -32601
        else:
            assert reply["disposition"] == {"action": "cancel"}
        saved = (await client.get(f"/api/sessions/{sid}")).json()["messages"]
        facts = [fact for row in saved if row["type"] == "result"
                 for fact in row["tool_input"]["native_response_evidence"]["current"]]
        fact, = [fact for fact in facts if fact["rpc_id"] == 144]
        assert (fact["session_id"], fact["local_choice"], fact["protocol_action"], fact["delivery"]) == (
            "pending-form", "unsupported", "error" if write_started else "cancel",
            "may_have_written" if write_started else "drained",
        )


async def test_acp_daemon_recipe_keeps_observing_after_the_root_response(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(AntigravityDriver, "prompt_finishes_execution", False)
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "daemon", "fixture daemon prompt response")
            prefix = await _events(socket, lambda event: event.get("tool") == "daemon-root-ready")
            (work / "release-daemon-child").touch()
            later = await _events(socket, lambda event: event.get("task_id") == "daemon-child")
            assert not any(event.get("terminal") for event in later)
            assert not any(frame.get("method") == "session/close" for frame in _wire(work))
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "interrupted"


async def test_acp_child_control_overflow_retires_with_the_saved_prefix(acp_installation, monkeypatch):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(_agy_acp_children, "_CHILD_CONTROL_LIMIT", 2)
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "child-overflow", "fixture standard child control limit")
        terminal = frames[-1]["content"]
        assert terminal["status"] == "failed"
        assert terminal["recording_issues"]["native_control_overflow"] == 1
        cards = {event["task_id"]: event for event in frames if event["type"] == "subagent"}
        assert cards.keys() == {"within-first", "within-second"}
        assert all(event["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed" and
                   event["status"] == "unknown" for event in cards.values())
        assert not group_exists(_wire(work)[0]["pid"])


async def test_acp_optional_detail_budget_keeps_control_available_while_recording_waits(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    append = db.append_message
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_first_detail(**message):
        if isinstance(message.get("content"), str) and message["content"].startswith("Optional child frame"):
            entered.set()
            await release.wait()
        return await append(**message)

    monkeypatch.setattr(db, "append_message", hold_first_detail)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "detail-flood", "fixture optional child detail flood")
            opening = await _events(socket, lambda event: event.get("task_id") == "detail-flood")
            try:
                (work / "release-detail-flood").touch()
                async with asyncio.timeout(6):
                    await entered.wait()
                    while not any(frame.get("disposition_request") == 145 for frame in _wire(work)):
                        await asyncio.sleep(0.005)
            finally:
                release.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "success"
        response = await client.get(f"/api/sessions/{sid}/native-details/{opening[-1]['seq']}", params={"limit": 100})
        assert response.status_code == 200, response.text
        details = response.json()
        assert 0 < len(details["messages"]) < 100 and not details["has_more"]
        observation = details["child"]["runtime_metadata"]["record"]["observation"]
        assert observation["truncated"] and observation["coverage"] == "partial"


async def test_acp_optional_child_tool_flood_preserves_root_tool_and_child_permission(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "tool-flood", "fixture optional child tool flood")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame["type"] == "tool_patch" and frame["content"].get("raw_output") == "Root tool after the flood"
                   for frame in frames)
        card = next(frame for frame in frames if frame.get("task_id") == "tool-flood")
        response = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert response.status_code == 200, response.text
        assert response.json()["child"]["runtime_metadata"]["record"]["observation"]["truncated"]
        receipt, = [row for row in _wire(work) if row.get("disposition_request") == 148]
        assert receipt["disposition"] == {"outcome": {"outcome": "cancelled"}}


async def test_acp_private_close_cancels_form_before_verifying_installation(acp_installation, monkeypatch):
    from server.harness._agy_acp_children import AcpChildren

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    historical_binding = []
    announce = AcpChildren.announce

    def observe_binding(registry, *args, **kwargs):
        child = announce(registry, *args, **kwargs)
        if kwargs.get("historical") and child is not None and child.session_id == "install-child":
            historical_binding.append((child.state, child.stop_reason, child.can_cancel))
        return child

    monkeypatch.setattr(AcpChildren, "announce", observe_binding)
    async with boot() as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "opening", "Old input"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        frames = await _turn(address, child, "replacement", "fixture private close requests")
        wire = _wire(work)
        reply_index, = [i for i, row in enumerate(wire) if row.get("disposition_request") == 147]
        assert wire[reply_index]["disposition"] == {"action": "cancel"}
        assert reply_index < next(i for i, row in enumerate(wire) if row.get("method") == "session/load")
        assert frames[-1]["content"]["status"] == "success"
        outcome = await db.get_committed_terminal(child, frames[-1]["request_id"])
        assert outcome is not None and outcome["status"] == "success"
        assert historical_binding == [(None, None, False)]
        card = next(frame for frame in frames if frame.get("task_id") == "install-child")
        response = await client.get(f"/api/sessions/{child}/native-details/{card['seq']}")
        assert response.status_code == 200, response.text
        observation = response.json()["child"]["runtime_metadata"]["record"]["observation"]
        assert (observation["status"], observation["observation_status"], observation["stop_reason"]) == (
            "completed", "closed", "end_turn",
        )
        row, = await db.load_sessions(session_id=child)
        assert not row["fork_needs_replay"]


async def test_acp_private_load_publishes_changed_labels_after_original_close(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    (work / "current-label-after-load").touch()
    async with boot() as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "opening", "Old input"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        frames = await _turn(address, child, "replacement", "fixture private close requests")
        assert frames[-1]["content"]["status"] == "success"
        cards = [event for event in frames if event.get("task_id") == "install-child"]
        original = cards[0]
        close, = [event for event in cards if event["runtime_metadata"]["record"]["observation"].get("close_reason")
                  == "native_session_closed"]
        current, = [event for event in cards if event["name"] == "Current"]
        assert original["card_id"] == close["card_id"] == current["card_id"]
        assert original["seq"] < close["seq"] < current["seq"] and original["name"] == "Original"
        response = await client.get(f"/api/sessions/{child}/native-details/{original['seq']}")
        assert response.status_code == 200, response.text
        detail = response.json()["child"]
        assert (detail["name"], detail["description"], detail["status"]) == ("Current", "", "completed")


@pytest.mark.parametrize("phase", ["replay", "retirement"])
@pytest.mark.parametrize("tool", ["plain", "command"])
async def test_matched_close_drains_original_streams_once(acp_installation, monkeypatch, phase, tool):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        if phase == "replay":
            assert (await _turn(address, sid, "opening", "Old input"))[-1]["content"]["status"] == "success"
            sid = await _rewind_at_latest_user(client, db, sid)
        frames = await _turn(address, sid, "close", f"fixture matched close {tool}")
        terminal = frames[-1]
        assert terminal["content"]["status"] == "success", terminal
        methods = [frame.get("method") for frame in _wire(work)]
        assert methods.count("session/load") == int(phase == "replay")
        assert any(row.get("tool") == "run_command" for row in frames) == (tool == "command")
        assert (await db.read_session_result(sid, terminal["request_id"])).reply_text() == "auth"
        rows = await db.load_messages(sid)
        assert "Post-close" not in str(rows) and "Post-close" not in str(frames)
        closed, = [frame["seq"] for frame in frames if frame.get("task_id") == "worker"
                   and frame["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"]
        bodies = [row for row in rows if row["type"] == "text" and row["role"] != "user"]
        assert sorted(row["content"] for row in bodies) == ["Child auth", "Child note auth", "Root note auth", "auth"]
        patches = [row for row in rows if row["type"] == "native_compaction"]
        assert [row["content"] for row in patches] == [frame["content"] for frame in frames if frame["type"] == "native_compaction"]
        assert [row["content"]["block"]["text"] for row in patches if row["content"]["mode"] == "append"] == [
            "", "Count each token",
        ]
        assert [row["content"]["status"] for row in patches if row["content"]["mode"] == "update"] == ["completed"]
        assert all(row["seq"] < closed for row in [*bodies, *patches])


async def test_matched_close_after_bad_frame_masks_unresolved_tails(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "auth_token", "auth-synthetic-rest")
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "damaged", "fixture matched close damaged")
        terminal = await db.get_committed_terminal(sid, frames[-1]["request_id"])
        assert terminal["recording_issues"]["native_protocol_failed"] == 1
        bodies = [frame["content"] for frame in frames if frame["type"] == "assistant_text"]
        assert sorted(bodies) == ["Child [redacted]", "Child note [redacted]", "Root note [redacted]", "[redacted]"]
        assert "Post-close" not in str(frames)
    async with boot(mcp=False) as (client, _):
        rows = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert [row["content"] for row in rows if row["type"] == "text" and row["role"] != "user"] == bodies
        assert "Post-close" not in str(rows)


@pytest.mark.parametrize("limited", [False, True])
async def test_acp_private_close_charges_child_tails_before_load(acp_installation, monkeypatch, limited):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    if limited:
        monkeypatch.setattr(_agy_acp_children, "_DETAIL_COUNT", 1)
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "opening", "Old input"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        (work / "private-close-child-tail").touch()
        frames = await _turn(address, child, "replacement", "fixture private close requests")
        assert frames[-1]["content"]["status"] == "success"
        original = next(frame for frame in frames if frame.get("task_id") == "install-child")
        close, = [event for event in frames if event.get("card_id") == original["card_id"] and
                  event["runtime_metadata"]["record"]["observation"].get("close_reason") == "native_session_closed"]
        response = await client.get(f"/api/sessions/{child}/native-details/{original['seq']}")
        assert response.status_code == 200, response.text
        detail = response.json()
        assert detail["child"]["runtime_metadata"]["record"]["observation"]["truncated"] is limited
        expected = ["Old child body auth"] if limited else ["Old child body auth", "Old child message auth"]
        assert [row["content"] for row in detail["messages"]] == expected
        assert all(original["seq"] < row["seq"] < close["seq"] for row in detail["messages"])


async def test_acp_work_state_pressure_preserves_the_original_close_after_rebind():
    from server.harness._agy_acp_children import AcpChild
    from server.runtime_records import NativeWorkRef

    run = get_harness(BACKEND).create_run()
    child = AcpChild("child", "root", NativeWorkRef(card_id="card"), state="idle", stop_reason="end_turn")
    anchor = child.observe("root", "group", anchor=True)
    before_load = child.observe("root", "group", close_reason="native_session_closed")
    try:
        for event in (anchor, before_load):
            await run.emit_event(event)
        for index in range(150):
            child.state, child.stop_reason = ("running", None) if index % 2 == 0 else ("idle", "end_turn")
            await run.emit_event(child.observe("root", "group"))
        await run.stop()
        events = [event async for event in run.stream()]
        assert run.collection_error is None
        assert events[:2] == [anchor, before_load]
        assert events[-1].work_observation.status == "completed"
    finally:
        await run.stop()


async def test_acp_child_presentation_uses_the_serialized_original_scope(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    (work / "root-session-length").write_text("1025")
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "long-root", "fixture standard child tools")
        assert frames[-1]["content"]["status"] == "success"
        gaps = [frame for frame in frames if frame.get("code") == "native_observation_truncated"]
        cards = [frame for frame in frames if frame["type"] == "subagent"]
        assert {frame["task_id"] for frame in cards} == {"first-child", "second-child"}
        assert not gaps
        assert any(frame["type"] == "tool_patch" and frame["content"].get("raw_output") == "root result" for frame in frames)


def test_acp_oversized_child_scope_reports_coverage_and_retains_control_association():
    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    root = "L" * 60_000
    driver._session_id, driver._resumed, driver._standard_children = root, True, True
    for index in range(2):
        session = f"oversized-{index}"
        output = driver._receive_update(run, {"sessionId": root, "update": {
            "sessionUpdate": "subagent_update", "sessionId": session, "state": {"state": "running"},
        }})
        assert [event.error_code for event in output.events] == (["native_observation_truncated"] if index == 0 else [])
        child = driver._children.get(session)
        assert child is not None and child.work is None and child.state == "running"


def test_acp_opaque_state_cannot_exhaust_an_already_reserved_card():
    from server.harness._agy_acp_children import AcpChildren
    from server.harness.events import WORK_STATE_EVENT_BYTES, event_payload_size

    root = "L" * 40_000
    registry = AcpChildren()
    child = registry.announce(root, root, {"sessionId": "child"}, str, original_directory=None)
    assert child is not None and child.work is not None
    source = child.source(root, "group")
    opening, = registry.present(child, source)
    child.state, child.stop_reason = "🎋" * 1024, "🎈" * 1024
    opaque = child.observe(root, "group")
    assert opaque.work_observation.truncated and opaque.observation_work == opening.observation_work
    assert event_payload_size(opaque) <= WORK_STATE_EVENT_BYTES
    child.state, child.stop_reason = "idle", "end_turn"
    completed = child.observe(root, "group")
    assert completed.work_observation.status == "completed" and completed.work_observation.stop_reason == "end_turn"
    assert event_payload_size(completed) <= WORK_STATE_EVENT_BYTES


@pytest.mark.parametrize("pressure", ["none", "state", "labels"])
def test_acp_checks_required_state_before_changing_child_labels(monkeypatch, pressure):
    from server.harness import _agy_acp_children

    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    root = "L" * 40_000
    driver._session_id, driver._resumed, driver._standard_children = root, True, True

    def announce(title, state):
        return driver._receive_update(run, {"sessionId": root, "update": {
            "sessionUpdate": "subagent_update", "sessionId": "child", "title": title, "state": state,
        }}).events

    original, = announce("Original", {"state": "running"})
    if pressure == "labels":
        monkeypatch.setattr(_agy_acp_children, "_DETAIL_COUNT", 0)
    state = {"state": "🎋" * 1024, "stopReason": "🎈" * 1024} if pressure == "state" else {
        "state": "idle", "stopReason": "end_turn",
    }
    events = announce("New title", state)
    assert all(event.observation_work == original.observation_work for event in events)
    assert events[-1].work_observation.truncated == (pressure != "none")
    assert [event.subagent.name for event in events if event.subagent.name] == (
        ["New title"] if pressure == "none" else []
    )


@pytest.mark.parametrize("offset", [-18, 0, 1, 10, 11])
def test_acp_child_scope_measures_required_event_shapes_near_limit(offset):
    from server.harness._agy_acp_children import AcpChildren
    from server.harness._agy_acp_codec import new_rpc_id
    from server.harness.events import WORK_STATE_EVENT_BYTES, event_payload_size

    assert WORK_STATE_EVENT_BYTES == 96 * 1024
    # Measure a complete close independently of the registry's size check.
    # Each extra ASCII character occurs in both the root and parent IDs.
    sample = AcpChildren().announce("L", "L", {"sessionId": "child"}, str, original_directory=None)
    assert sample is not None and sample.work is not None
    sample.state, sample.stop_reason = "requires_action", "max_turn_requests"
    close = sample.observe("L", new_rpc_id(), close_reason="native_session_closed")
    base_size = len(json.dumps(close, default=vars).encode())
    extra = (WORK_STATE_EVENT_BYTES - base_size) // 2 + offset
    root = "L" * (1 + extra)
    registry = AcpChildren()
    child = registry.announce(root, root, {"sessionId": "child"}, str, original_directory=None)
    assert child is not None and (child.work is not None) == (offset <= 0)
    if offset <= 0:
        group = new_rpc_id()
        child.title = "Long label. " * 80
        anchor, label = registry.present(child, child.source(root, group))
        assert label.observation_budget == "work_detail" and label.subagent.name == child.title
        assert not child.details_truncated
        child.state, child.stop_reason = "requires_action", "max_turn_requests"
        state = child.observe(root, group)
        close = child.observe(root, group, close_reason="native_session_closed")
        events = (anchor, state, close)
        sizes = [len(json.dumps(event, default=vars).encode()) for event in events]
        assert sizes == list(map(event_payload_size, events))
        assert max(sizes) == base_size + 2 * extra <= WORK_STATE_EVENT_BYTES


async def test_acp_load_history_never_arms_child_cancel_but_addresses_new_requests(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(AntigravityDriver, "child_cancel_enabled", True)
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "opening", "Old input"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        (work / "load-child-history").touch()
        async with connect(address) as socket:
            await _send(socket, child, "with-history", "New input")
            try:
                async with asyncio.timeout(5):
                    while (receipt := next((frame for frame in _wire(work) if frame.get("disposition_request") == 146), None)) is None:
                        await asyncio.sleep(.01)
                assert receipt["disposition"] == {"outcome": {"outcome": "cancelled"}}
                run = managers[0].get_session(child)._run.backend
                assert run is not None
                driver = run._driver
                assert isinstance(driver, AntigravityDriver)
                assert driver.child_cancel_target("historical-child") is None
            finally:
                (work / "release-load-history").touch()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "success"
        assert all(event.get("task_id") != "historical-child" for event in frames)
        assert all("Historical helper output" not in str(row["content"]) for row in await db.load_messages(child))
        assert not any(frame.get("session") == "historical-child" and frame.get("method") for frame in _wire(work))


async def test_acp_resume_observations_keep_the_first_scope_across_prompt(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "opening", "Opening"))[-1]["content"]["status"] == "success"
        (work / "announce-resume-children").touch()
        (work / "resume-observation-boundaries").touch()
        frames = await _turn(address, sid, "resume-boundaries", "fixture resumed child")
        assert frames[-1]["content"]["status"] == "success"
        card = next(frame for frame in frames if frame.get("task_id") == "resume-leaf")
        details = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert details.status_code == 200, details.text
        rows = details.json()["messages"]
        calls = [row for row in rows if row.get("tool_name") == "Recovering tool"]
        assert {row["type"] for row in calls} == {"tool_use", "tool_patch", "tool_result"}
        messages = [row for row in rows if (row.get("tool_input") or {}).get("acp_session_message", {}).get("message_id") == "resume-note"]
        assert [row["content"] for row in messages] == ["Communication before prompt.", " After prompt."]
        assert all(row["runtime_metadata"]["record"]["source"].get("input_group_id") is None for row in [*calls, *messages])
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("pending", [False, True])
async def test_acp_load_anchors_a_new_current_child_detail(acp_installation, monkeypatch, pending):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "opening", "Old input"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        (work / "new-child-after-load").touch()
        if pending:
            (work / "pending-child-after-load").touch()
        assert (await _turn(address, child, "replacement", "fixture private close requests"))[-1]["content"]["status"] == "success"
        rows = await db.load_messages(child)
        cards = {row["tool_input"]["task_id"]: row for row in rows if row["type"] == "native_subagent"}
        assert cards["loaded-parent"]["seq"] < cards["loaded-leaf"]["seq"]
        response = await client.get(f"/api/sessions/{child}/native-details/{cards['loaded-leaf']['seq']}")
        assert response.status_code == 200, response.text
        assert [row["content"] for row in response.json()["messages"]] == ["auth" if pending else "Current output after load."]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("opening_fits", [False, True], ids=["dropped-opening", "staged-opening"])
async def test_acp_resume_reserves_root_records_and_saves_root_communication_gap(acp_installation, monkeypatch, opening_fits):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "opening", "Opening"))[-1]["content"]["status"] == "success"
        (work / "announce-resume-children").touch()
        (work / "resume-detail-flood").touch()
        if opening_fits:
            (work / "resume-small-tool-opening").touch()
        frames = await _turn(address, sid, "resume-flood", "fixture resumed child")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame["type"] == "tool_patch" and frame["content"].get("raw_output") == "Recovered root tool"
                   for frame in frames)
        rows = await db.load_messages(sid)
        snapshots = [row for row in rows if row.get("tool_name") == "Recovered complete snapshot"]
        assert [row["type"] for row in snapshots] == ["tool_patch", "tool_result"]
        assert snapshots[0]["content"]["raw_output"] == "Small final result"
        assert snapshots[1]["is_error"] is False
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == (
            "Resume response begins. Resumed root output"
        )
        assert all(row["runtime_metadata"]["record"]["source"].get("input_group_id") is None for row in snapshots)
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION
        root_receipts = [row["content"] for row in rows if str(row["content"]).startswith("Root communication ")]
        assert root_receipts == [f"Root communication {index}." for index in range(64)]
        gaps = [row["content"] for row in rows if "root communications were not collected" in str(row["content"])]
        assert len(gaps) == 1
        card = next(frame for frame in frames if frame.get("task_id") == "resume-leaf")
        details = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert details.status_code == 200, details.text
        assert details.json()["child"]["runtime_metadata"]["record"]["observation"]["truncated"]


@pytest.mark.parametrize("staging", ["continuous", "missing-chunks", "gap-index-full"])
async def test_acp_resume_message_gaps_keep_untrusted_suffixes_out_of_history(acp_installation, monkeypatch, staging):
    from server.harness import _agy_acp_messages

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    if staging == "gap-index-full":
        monkeypatch.setattr(_agy_acp_messages, "_ACTIVITY_LIMIT", 1)
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "opening", "Opening"))[-1]["content"]["status"] == "success"
        (work / "announce-resume-children").touch()
        (work / "resume-message-redaction").touch()
        if staging != "continuous":
            (work / "resume-message-gap").touch()
        frames = await _turn(address, sid, "resume-message", "fixture resumed child")
        assert frames[-1]["content"]["status"] == "success"
        rows = await db.load_messages(sid)
        messages = {}
        for row in rows:
            if patch := (row.get("tool_input") or {}).get("acp_session_message"):
                messages.setdefault(patch["message_id"], []).append(row["content"])
        assert "synthetic-resume-token-74z" not in json.dumps([frames, rows])
        expected_unrelated = ["Unrelated prefix. "]
        if staging != "gap-index-full":
            expected_unrelated.append("Unrelated suffix.")
        assert messages["resume-unaffected"] == expected_unrelated
        assert "Continued after replacement." in messages["resume-missing"]
        assert "Continued after replacement." in messages["resume-prefix"]
        if staging != "continuous":
            assert messages["resume-missing"] == ["Replacement.", "Continued after replacement."]
            assert messages["resume-prefix"] == ["Saved prefix. [redacted]", "Replacement.", "Continued after replacement."]
            assert sum("root observations during resume were not collected" in str(row["content"]) for row in rows) == 1
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("dropped_kind", [None, "answer", "thought"], ids=["continuous", "missing-answer", "missing-thought"])
async def test_acp_resume_root_redaction_preserves_context_across_a_staging_gap(acp_installation, monkeypatch, dropped_kind):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "opening", "Opening"))[-1]["content"]["status"] == "success"
        (work / "announce-resume-children").touch()
        (work / "resume-root-redaction").touch()
        if dropped_kind is not None:
            (work / "resume-root-gap").touch()
        if dropped_kind == "thought":
            (work / "resume-root-thought").touch()
        frames = await _turn(address, sid, "resume-root-gap", "fixture resumed child")
        assert frames[-1]["content"]["status"] == "success"
        rows = await db.load_messages(sid)
        evidence = json.dumps([frames, rows])
        assert "synthetic-root-resume-" not in evidence and "secret-37z" not in evidence
        assert "Old root prefix. [redacted]" in evidence
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text().strip() == "Resumed root output"
        assert sum("root observations during resume were not collected" in str(row["content"]) for row in rows) == int(dropped_kind is not None)
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("phase", ["before", "after"], ids=["before-ack", "after-ack"])
async def test_acp_resume_exhausted_root_matcher_fails_before_writing_new_input(acp_installation, monkeypatch, phase):
    original = antigravity_acp.AcpOutputRedactor
    receive = AntigravityDriver._receive_update
    rejected_positions = []

    def bounded_redactor(secrets, **limits):
        return original(secrets, **{"max_bytes": 2048, **limits})

    def observe_update(self, io, params, **kwargs):
        content = params["update"].get("content")
        if isinstance(content, dict) and content.get("text") == " https://" + "A" * 2048:
            rejected_positions.append(io.stdout_frame_position)
        return receive(self, io, params, **kwargs)

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(AntigravityDriver, "_receive_update", observe_update)
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "opening", "Opening"))[-1]["content"]["status"] == "success"
        monkeypatch.setattr(antigravity_acp, "AcpOutputRedactor", bounded_redactor)
        for fixture in ("announce-resume-children", "resume-root-redaction", "resume-root-gap", "resume-overrides"):
            (work / fixture).touch()
        (work / "resume-root-redaction-exhaustion").write_text(phase)
        prompt = "fixture resumed child"
        frames = await _turn(address, sid, "resume-root-exhaustion", prompt)
        assert frames[-1]["content"]["status"] == "failed"
        rows = await db.load_messages(sid)
        evidence = json.dumps([frames, rows])
        assert "native_output_overflow" in evidence
        position, = rejected_positions
        location, = [item for item in frames[-1]["content"]["recording_locations"] if item["kind"] == "native_output_overflow"]
        assert (location["line"], location["wire_bytes"]) == (position.line, position.wire_bytes)
        assert "synthetic-root-resume-" not in evidence
        assert all(event.get("prompt") != prompt for event in _wire(work))


@pytest.mark.parametrize("phase", ["before", "after"], ids=["before-ack", "after-ack"])
async def test_acp_resume_scans_large_omitted_root_frames_at_both_sides_of_ack(acp_installation, monkeypatch, phase):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "opening", "Opening"))[-1]["content"]["status"] == "success"
        (work / "announce-resume-children").touch()
        (work / "resume-overrides").touch()
        (work / "resume-root-scan").write_text(phase)
        frames = await _turn(address, sid, "resume-root-scan", "fixture resumed child")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        assert "Obsolete output." not in json.dumps([frames, await db.load_messages(sid)])
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text().strip() == "Resumed root output"


@pytest.mark.parametrize("scenario", ["empty", "missing", "projection"])
async def test_acp_resume_gap_stops_only_affected_child_details(acp_installation, monkeypatch, scenario):
    from server.harness import _agy_acp_children

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    if scenario == "projection":
        # The frame fits staging and the matcher. Its expanded observation
        # batch exceeds the shared detail allowance without using it up.
        monkeypatch.setattr(_agy_acp_children, "_DETAIL_BYTES", 16 * 1024)
    missing = scenario != "empty"
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "opening", "Opening"))[-1]["content"]["status"] == "success"
        (work / "announce-resume-children").touch()
        (work / "resume-sibling-gap").write_text(scenario)
        async with connect(address) as socket:
            await _send(socket, sid, "resume-sibling-gap", "fixture resumed child")
            try:
                frames = await _events(socket, lambda event: event["type"] == "assistant_delta"
                                       and "Resume coverage ready." in event["content"])
                for side in ("left", "right"):
                    cards = [frame for frame in frames if frame.get("task_id") == f"resume-gap-{side}"]
                    anchor = cards[0]
                    detail = await client.get(f"/api/sessions/{sid}/native-details/{anchor['seq']}")
                    assert detail.status_code == 200, detail.text
                    child = detail.json()["child"]
                    observation = child["runtime_metadata"]["record"]["observation"]
                    truncated = missing and side == "left"
                    assert (observation["observation_status"], observation["status"], observation["truncated"]) == (
                        "open", "running", truncated,
                    )
                    assert cards[-1]["runtime_metadata"]["record"]["observation"]["truncated"] == truncated
                    if truncated:
                        assert [card["card_id"] for card in cards
                                if card["runtime_metadata"]["record"]["observation"]["truncated"]] == [anchor["card_id"]]
                        assert cards[-1]["runtime_metadata"]["record"]["observation"].get("presentation") is None
                    assert child["name"] == ("resume-gap-left" if truncated else f"{side.title()} renamed")
            finally:
                (work / "release-resume-coverage").touch()
            frames.extend(await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))
        assert frames[-1]["content"]["status"] == "success"
        left = ["Left before. "] if missing else ["Left before. ", "Left replacement."]
        for side, expected in (("left", left), ("right", ["Right before. ", "Right after."])):
            card = next(frame for frame in frames if frame.get("task_id") == f"resume-gap-{side}")
            detail = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
            assert detail.status_code == 200, detail.text
            observation = detail.json()["child"]["runtime_metadata"]["record"]["observation"]
            assert observation["truncated"] == (missing and side == "left")
            assert observation["status"] == "completed"
            assert [row["content"] for row in detail.json()["messages"]] == expected


async def test_acp_clean_close_masks_pending_text_only_for_truncated_children():
    from server.runtime_records import AcpRecordSource

    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._session_id, driver._resumed, driver._standard_children = "root", True, True

    def update(session, kind, /, **fields):
        return driver._receive_update(run, {"sessionId": session, "update": {"sessionUpdate": kind, **fields}})

    for child_id in ("left", "right"):
        update("root", "subagent_update", sessionId=child_id, state={"state": "running"})
        update(child_id, "agent_thought_chunk", content={"type": "text", "text": "Thinking about auth"})
        update(child_id, "session_message", messageId="note", content=[{"type": "text", "text": "Message about auth"}])
    left = driver._children.get("left")
    assert left is not None
    left.record_detail_loss()
    driver._answer_sealed = driver._retirement_close_confirmed = True
    driver._status = "completed"
    tail = driver.connection_eof(run, clean=True).events
    for child_id, ending in (("left", "[redacted]"), ("right", "auth")):
        contents = [event.content for event in tail
                    if event.type in {"thinking", "text"} and isinstance(event.observation_source, AcpRecordSource)
                    and event.observation_source.session_id == child_id]
        assert contents == [f"Thinking about {ending}", f"Message about {ending}"]


async def test_acp_clean_close_charges_each_message_before_finishing_the_next(monkeypatch):
    from server.harness import _agy_acp_children
    from server.runtime_records import AcpRecordSource

    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._session_id, driver._resumed, driver._standard_children = "root", True, True

    def update(session, kind, /, **fields):
        return driver._receive_update(run, {"sessionId": session, "update": {"sessionUpdate": kind, **fields}})

    for child_id in ("left", "right"):
        update("root", "subagent_update", sessionId=child_id, state={"state": "running"})
    assert not update("left", "session_message", messageId="large", senderSessionId="s" * 1024,
                      recipientSessionId="r" * 1024, content=[{"type": "text", "text": "Omitted auth"}]).events
    for child_id in ("left", "right"):
        assert not update(child_id, "session_message", messageId="note",
                          content=[{"type": "text", "text": f"{child_id} about auth"}]).events
    monkeypatch.setattr(_agy_acp_children, "_DETAIL_BYTES", 3000)
    driver._answer_sealed = driver._retirement_close_confirmed = True
    driver._status = "completed"
    tail = driver.connection_eof(run, clean=True).events
    text = {event.observation_source.session_id: event.content for event in tail
            if event.type == "text" and isinstance(event.observation_source, AcpRecordSource)}
    assert text == {"left": "left about [redacted]", "right": "right about auth"}
    closed = {event.subagent.task_id: event.work_observation.truncated
              for event in driver.retirement_events("native_session_closed")
              if event.subagent and event.work_observation}
    assert closed == {"left": True, "right": False}


@pytest.mark.parametrize("replacement_fits", [True, False])
@pytest.mark.parametrize("rejected_at_eof", [True, False])
async def test_acp_message_tail_keeps_only_the_admitted_prefix_of_each_message(monkeypatch, replacement_fits, rejected_at_eof):
    from server.harness import _agy_acp_children

    run = get_harness(BACKEND).create_run()
    driver = run._driver
    assert isinstance(driver, AntigravityDriver)
    driver._session_id, driver._resumed, driver._standard_children = "root", True, True
    driver._receive_update(run, {"sessionId": "root", "update": {
        "sessionUpdate": "subagent_update", "sessionId": "child", "state": {"state": "running"},
    }})

    def message(kind, identifier, text, **fields):
        block = {"type": "text", "text": text}
        return driver._receive_update(run, {"sessionId": "child", "update": {
            "sessionUpdate": kind, "messageId": identifier,
            "content": [block] if kind == "session_message" else block, **fields,
        }}).events

    saved, = message("session_message", "note", "Original body.")
    assert saved.content == "Original body."
    assert not message("session_message", "note", "Replacement auth", senderSessionId="s" * 1024, recipientSessionId="r" * 1024)
    assert not message("session_message_chunk", "note", "oriza")
    assert not message("session_message", "independent", "Independent auth")
    allowance = 10000 if replacement_fits else 2800
    monkeypatch.setattr(_agy_acp_children, "_DETAIL_BYTES", driver._children._detail_bytes + allowance)
    live = [] if rejected_at_eof else message("session_message_chunk", "note", "tion and end auth")
    driver._answer_sealed = driver._retirement_close_confirmed = True
    driver._status = "completed"
    events = [*live, *driver.connection_eof(run, clean=True).events]
    patches = [(event.tool_input["acp_session_message"]["message_id"], event.content)
               for event in events if event.type == "text"]
    if replacement_fits:
        expected = [("note", "Replacement auth"), ("note", "oriza")]
        if not rejected_at_eof:
            expected += [("note", "tion and end "), ("note", "auth")]
        assert patches == [*expected, ("independent", "Independent auth")]
    else:
        assert patches == [("independent", "Independent [redacted]")]


async def test_acp_clip_reports_original_child_coverage_without_stopping_details(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        anchors = {}
        async with connect(address) as socket:
            await _send(socket, sid, "clipped-child", "fixture clipped child body")
            try:
                frames = await _events(socket, lambda event: event["type"] == "assistant_delta"
                                       and "Child coverage ready." in event["content"])
                for child_id, expected in (
                    ("clipped", ["C" * (64 * 1024) + "…", "Later child output."]),
                    ("intact", ["Sibling output."]),
                ):
                    card = next(frame for frame in frames if frame.get("task_id") == child_id)
                    anchors[child_id] = card["seq"]
                    response = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
                    assert response.status_code == 200, response.text
                    detail = response.json()
                    observation = detail["child"]["runtime_metadata"]["record"]["observation"]
                    assert observation["observation_status"] == "open"
                    assert observation["truncated"] is (child_id == "clipped")
                    assert [row["content"] for row in detail["messages"]] == expected
            finally:
                (work / "release-child-coverage").touch()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "success"
        for child_id, seq in anchors.items():
            response = await client.get(f"/api/sessions/{sid}/native-details/{seq}")
            assert response.status_code == 200, response.text
            detail = response.json()
            observation = detail["child"]["runtime_metadata"]["record"]["observation"]
            assert observation["observation_status"] == "closed"
            assert observation["truncated"] is (child_id == "clipped")
            assert detail["messages"][-1]["content"] == ("Later child output." if child_id == "clipped" else "Sibling output.")


async def test_acp_child_cancel_rechecks_revoked_capability_under_the_write_lock(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(AntigravityDriver, "child_cancel_enabled", True)
    boot, _, work, agent_id = acp_installation
    managers = []
    (work / "revoke-child-cancel").touch()
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "revoking-cancel", "fixture optional child cancel")
            prefix = await _events(socket, lambda event: event.get("task_id") == "cancellable")
            run = managers[0].get_session(sid)._run.backend
            assert run is not None
            driver = run._driver
            assert isinstance(driver, AntigravityDriver)
            target = driver.child_cancel_target("cancellable")
            assert target is not None
            async with run._write_lock:
                queued = asyncio.Task(driver.cancel_child(run, target), loop=asyncio.get_running_loop(), eager_start=True)
                assert not queued.done()
                (work / "release-child-cancel-revocation").touch()
                await _events(socket, lambda event: event.get("tool") == "revocation-observed")
            with pytest.raises(antigravity_acp.AcpProtocolError, match="target changed"):
                await queued
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert not any(frame.get("session") == "cancellable" and frame.get("method") for frame in _wire(work))
