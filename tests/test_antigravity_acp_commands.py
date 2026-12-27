"""ACP command associations, history, details, audit and provenance."""

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from websockets.asyncio.client import connect

from server import deps
from server.database import Database
from server.db.schema import CURRENT_VERSION
from server.deps import get_session_manager
from server.harness import antigravity_acp
from server.harness.run import HarnessRun
from server.routers import sessions
from server.sessions import SessionManager
from server.storage_verification import verify_main
from server.users import UserManager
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


async def test_acp_bounds_command_log_without_losing_exit_evidence(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "bounded-log", "fixture bounded command log")
        assert frames[-1]["content"]["status"] == "success"
        audit = await db.load_messages(sid)
        output = [row["content"]["raw_output"] for row in audit if row["type"] == "tool_patch" and "raw_output" in row["content"]][-1]
        assert output["command_id"] == "bounded-command" and output["exit_code"] == 7
        assert len(json.dumps(output["output"], ensure_ascii=True)) <= 8192
        assert "Log beginning" in output["output"] and output["output"].endswith("Log end")
        assert json.dumps(audit).count("Log beginning") == 1
        saved, = [row for row in audit if row["type"] == "native_subagent" and
                  row["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"]
        assert saved["runtime_metadata"]["record"]["observation"]["exit_code"] == 7
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            assert verify_main(stored) == CURRENT_VERSION


async def test_acp_bounds_the_total_plain_text_in_multipart_command_output(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "multipart", "fixture multipart command log")
        assert frames[-1]["content"]["status"] == "success"
        patch, = [row for row in await db.load_messages(sid) if row["type"] == "tool_patch"]
        blocks = patch["content"]["content"]
        assert len(blocks) == 17
        assert sum(len(json.dumps(block["content"]["text"])) - 2 for block in blocks) <= 8192
        assert patch["tool_input"]["output_capture"]["content"]["omitted_chars"] > 0


@pytest.mark.parametrize("phase", ["reported exit", "running", "running late-kind"])
async def test_acp_bounds_a_command_log_before_its_name_or_id_arrives(acp_installation, phase):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "late-log", f"fixture late named command log {phase}")
        assert frames[-1]["content"]["status"] == "success"
        assert len([row for row in frames if row["type"] == "tool_result"]) == 1
    async with boot(mcp=False) as (client, _):
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        records = exported.json()["messages"]
        settlement, = [row for row in records if row["type"] == "tool_result"]
        assert settlement["tool_name"] == "run_command"
        patches = [row for row in records if row["type"] == "tool_patch"]
        body = patches[0]["content"]["raw_output"]
        running = phase.startswith("running")
        assert body["exit_code"] == (None if running else 7)
        assert body["summary"] == {"reason": "script exit"}
        assert "Late log head" in body["output"] and body["output"].endswith("Late log tail")
        assert len(json.dumps(body["output"], ensure_ascii=True)) <= 8192
        assert patches[0]["tool_input"]["output_capture"]["raw_output"]["state"] == "head_tail"
        last = patches[-1]["content"]
        assert last["name"] == "run_command"
        if running:
            assert last["raw_output"] == {**body, "exit_code": 7}
        else:
            assert last == {"mode": "update", "name": "run_command"}


@pytest.mark.parametrize("late_exit", [False, True])
async def test_acp_command_queries_keep_distinct_calls_and_one_work(acp_installation, late_exit):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        suffix = "with late exit" if late_exit else "without disposition"
        frames = await _turn(address, sid, "command-queries", f"fixture command status {suffix}")
        updates = [event for event in frames if event["type"] == "subagent"]
        card_ids = {event["card_id"] for event in updates}
        assert len(card_ids) == 1
        assert updates[0]["status"] == "unknown"
        assert updates[-1]["description"] == "sleep 5"
        disposition = "failed" if late_exit else "unknown"
        assert updates[-1]["status"] == disposition
        closing = updates[-1]["runtime_metadata"]["record"]["observation"]
        assert closing["observation_status"] == "closed"
        assert closing.get("exit_code") == (7 if late_exit else None)
        saved = await db.load_messages(sid)
        starts = [row for row in saved if row["type"] == "tool_use"]
        results = [row for row in saved if row["type"] == "tool_result"]
        assert [row["tool_name"] for row in starts] == ["run_command", "command_status", "command_status"]
        call_ids = [row["runtime_metadata"]["tool_call_id"] for row in starts]
        assert len(set(call_ids)) == 3
        assert [row["runtime_metadata"]["tool_call_id"] for row in results] == call_ids
        cards = [row for row in saved if row["type"] == "native_subagent"]
        assert {row["tool_input"]["card_id"] for row in cards} == card_ids
        route = f"/api/sessions/{sid}/native-details/{cards[-1]['seq']}"
        audit = []
        params = {"view": "browser", "limit": 2}
        for _ in range(len(saved)):
            response = await client.get(route, params=params)
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["child"]["card_id"] in card_ids
            assert page["child"]["status"] == disposition
            assert page["child"]["runtime_metadata"]["record"]["work"]["kind"] == "command"
            assert all(row["type"] != "text" for row in page["messages"])
            audit.extend(row["runtime_metadata"]["tool_call_id"]
                         for row in page["messages"] if row["type"] == "tool_use")
            if not page["has_more"]:
                break
            params["after_seq"] = page["next_after_seq"]
            params["audit_through_seq"] = page["audit_through_seq"]
        assert audit == call_ids
        assert await db.list_bg_tasks_for_session(sid) == []


async def test_acp_command_cards_isolate_root_child_and_a_new_connection(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "first-command", "fixture scoped command status")
        second = await _turn(address, sid, "second-command", "fixture scoped command status")
        for frames in (first, second):
            assert frames[-1]["content"]["status"] == "success", frames[-1]
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id IS NOT NULL", (sid,))

    async with boot() as (client, address):
        response = await client.get(f"/api/sessions/{sid}?view=browser")
        assert response.status_code == 200, response.text
        cards = {}
        for row in response.json()["messages"]:
            record = (row.get("runtime_metadata") or {}).get("record") or {}
            if row["type"] == "native_subagent" and (record.get("work") or {}).get("kind") == "command":
                cards[record["work"]["card_id"]] = row
        assert len(cards) == 8
        detail_paths = []
        for card_id, row in cards.items():
            ref = row["runtime_metadata"]["record"]
            source = ref["source"]
            child = source["session_id"] != source["root_session_id"]
            route = f"/api/sessions/{sid}/native-details/{row['seq']}"
            detail = await client.get(route, params={"view": "browser"})
            assert detail.status_code == 200, detail.text
            page = detail.json()
            assert page["child"]["card_id"] == card_id
            assert page["child"]["status"] == ("completed" if child else "failed")
            assert ref["observation"]["observation_status"] == "closed"
            assert ref["observation"]["exit_code"] == (0 if child else 7)
            assert [item["tool_name"] for item in page["messages"] if item["type"] == "tool_use"] == [
                "run_command", "command_status",
            ]
            detail_paths.append((route, page["next_after_seq"]))
            for item in page["messages"]:
                identity = item["runtime_metadata"]
                assert identity["attempt_id"] == row["runtime_metadata"]["attempt_id"]
                assert identity["record"]["source"] == source
        other_work = await client.get(detail_paths[0][0], params={"after_seq": detail_paths[-1][1]})
        assert other_work.status_code == 409, other_work.text
        assert other_work.json()["detail"]["code"] == "invalid_detail_cursor"
        frames = await _turn(address, sid, "confirmed-commands", "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert not any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert [task["description"] for task in await db.list_bg_tasks_for_session(sid)] == ["current tool"]


async def test_acp_command_pages_keep_one_membership_cutoff_when_a_poll_links_late(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "late-link", "fixture command status linked late")
            frames = await _events(socket, lambda event: event["type"] == "subagent")
            card = frames[-1]
            route = f"/api/sessions/{sid}/native-details/{card['seq']}"
            opening = await client.get(route, params={"limit": 2})
            assert opening.status_code == 200, opening.text
            page = opening.json()
            assert page["messages"][0]["tool_name"] == "run_command"
            cut = page["audit_through_seq"]
            cursor = page["next_after_seq"]
            (work / "release-command-status").touch()
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))

        tail = await client.get(route, params={"after_seq": cursor, "audit_through_seq": cut})
        assert tail.status_code == 200, tail.text
        assert tail.json()["audit_through_seq"] == cut
        assert {row["tool_name"] for row in tail.json()["messages"]} == {"run_command"}
        refreshed = await client.get(route, params={"limit": 2})
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["child"]["card_id"] == card["card_id"]
        assert refreshed.json()["audit_through_seq"] > cut
        assert [row["tool_name"] for row in refreshed.json()["messages"]] == ["run_command", "command_status"]


@pytest.mark.parametrize("prompt, audit_count", [("fixture command query by input", 2), ("fixture late command name", 1)])
async def test_acp_command_evidence_uses_saved_fields_from_the_whole_call(acp_installation, prompt, audit_count):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "command-fields", prompt)
        cards = [row for row in frames if row.get("name") == "Antigravity native command"]
        assert cards
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["exit_code"] == 7
        route = f"/api/sessions/{sid}/native-details/{cards[0]['seq']}"
        detail = await client.get(route, params={"view": "browser"})
        assert detail.status_code == 200, detail.text
        assert len([row for row in detail.json()["messages"] if row["type"] == "tool_use"]) == audit_count


async def test_acp_command_gaps_leave_unproved_child_calls_in_the_original_audit(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "child-segment", "fixture unproved child command segment")
        cards = [row for row in frames if row.get("name") == "Antigravity native command"]
        closing = [row for row in cards if row["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"]
        assert len(closing) == 2
        assert [row["runtime_metadata"]["record"]["observation"]["exit_code"] for row in closing] == [5, 6]
        for card in closing:
            detail = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
            assert detail.status_code == 200, detail.text
            assert len([row for row in detail.json()["messages"] if row["type"] == "tool_use"]) == 1
        assert len([row for row in await db.load_messages(sid) if row["type"] == "tool_use"]) == 6


async def test_acp_command_recovery_keeps_pre_prompt_calls_as_independent_audit(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "before-resume", "Ordinary conversation")
        (work / "resume-unbound-commands").touch()
        frames = await _turn(address, sid, "after-resume", "fixture command after resume boundary")
        cards = [row for row in frames if row.get("name") == "Antigravity native command"]
        assert {row["card_id"] for row in cards} == {cards[-1]["card_id"]}
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["exit_code"] == 9
        detail = await client.get(f"/api/sessions/{sid}/native-details/{cards[0]['seq']}")
        assert detail.status_code == 200, detail.text
        assert len([row for row in detail.json()["messages"] if row["type"] == "tool_use"]) == 1
        tools = [row for row in await db.load_messages(sid) if row["type"] == "tool_use"]
        assert len(tools) == 3
        assert [bool(row["runtime_metadata"]["record"]["source"].get("input_group_id")) for row in tools] == [False, False, True]


@pytest.mark.parametrize("identified", [False, True])
async def test_acp_command_late_launch_identity_retains_the_earlier_poll_result(acp_installation, identified):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture identified command query before launch identity" if identified else "fixture command query before launch identity"
        frames = await _turn(address, sid, "late-command", prompt)
        cards = [row for row in frames if row.get("name") == "Antigravity native command"]
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["exit_code"] == 7
        assert {row["card_id"] for row in cards} == {cards[0]["card_id"]}
        # This audit was committed before the launch's identity, and the card
        # preserves that earlier sequence as the source of the conclusion.
        if not identified:
            launch, poll, _ = cards
            first = launch["runtime_metadata"]["record"]["observation"]
            linked = poll["runtime_metadata"]["record"]["observation"]
            assert linked["audit_evidence_seq"] < first["audit_evidence_seq"]
        detail = await client.get(f"/api/sessions/{sid}/native-details/{cards[0]['seq']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["child"]["status"] == "failed"
        assert [row["tool_name"] for row in detail.json()["messages"] if row["type"] == "tool_use"] == [
            "run_command", "command_status",
        ]
        assert len([row for row in await db.load_messages(sid) if row["type"] == "tool_use"]) == 3


@pytest.mark.parametrize(("fixture", "expected"), [
    ("competing command launch", [
        ("printf original", "unknown", ["original-launch"]), ("printf later", "failed", ["late-launch", "poll-a"]),
    ]),
    ("different competing command launch", [
        ("printf original", "failed", ["original-launch", "poll-a"]), ("printf later", "unknown", ["late-launch"]),
    ]),
    ("unresolved competing command launch", [("printf original", "unknown", ["original-launch"])]),
    ("reverse command polls", [("printf later", "failed", ["late-launch", "poll-a", "poll-b"])]),
    ("reverse standalone command polls", [("", "failed", ["poll-a", "poll-b"])]),
    ("first target-only poll", [("", "failed", ["poll-a", "poll-b"])]),
    ("last target-only poll", [("", "failed", ["poll-a", "poll-b"])]),
    ("blocked target-only poll", [("", "failed", ["poll-a", "poll-b"])]),
])
async def test_acp_command_queries_wait_for_preceding_launch_evidence(acp_installation, fixture, expected):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "command-launch-order", f"fixture {fixture}")
        cards = [row for row in frames if row.get("name") == "Antigravity native command"]
        closed = [row for row in cards if row["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"]
        assert [(row["description"], row["status"]) for row in closed] == [(desc, status) for desc, status, _ in expected]
        for card, (_, status, names) in zip(closed, expected, strict=True):
            audits = []
            params = {"limit": 1, "view": "browser"}
            for _ in range(len(frames)):
                response = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}", params=params)
                assert response.status_code == 200, response.text
                detail = response.json()
                assert detail["child"]["status"] == status
                audits.extend(row["tool_use_id"].rsplit(":", 1)[-1] for row in detail["messages"] if row["type"] == "tool_use")
                if not detail["has_more"]:
                    break
                params["after_seq"] = detail["next_after_seq"]
                params["audit_through_seq"] = detail["audit_through_seq"]
            assert audits == names
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


async def test_acp_command_details_coexist_with_a_late_named_background_receipt(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "command-and-bg", "fixture command with late named background tool")
        saved = await db.load_messages(sid)
        background, = [row for row in saved if (row.get("runtime_metadata") or {}).get("receipt")]
        receipt = background["runtime_metadata"]["receipt"]
        assert receipt["kind"] == "bg"
        assert any(row["tool_name"] == "ACP tool" for row in saved)
        assert any(row["type"] == "tool_patch" and row["content"].get("name") == "mcp__bg__run" for row in saved)
        exact = await client.get(f"/api/sessions/{sid}/messages/{background['seq']}")
        assert exact.status_code == 200, exact.text
        assert exact.json()["runtime_metadata"]["receipt"] == receipt
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION
        command = next(row for row in reversed(frames) if row.get("name") == "Antigravity native command")
        detail = await client.get(f"/api/sessions/{sid}/native-details/{command['seq']}", params={"limit": 1})
        assert detail.status_code == 200, detail.text
        assert detail.json()["child"]["status"] == "completed"


@asynccontextmanager
async def _cloned_history_client(
    source: Path, clone: Path, headers: httpx.Headers, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:
    # SQLite backup includes committed WAL pages. Damage is applied separately
    # so the server and offline verifier can read it through other connections.
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as stored:
        with closing(sqlite3.connect(clone)) as target:
            stored.backup(target)

    database = Database(str(clone))
    try:
        await database.initialize()
        manager = SessionManager()
        await manager.initialize(database)
        app = FastAPI()
        app.include_router(sessions.router)
        app.dependency_overrides[get_session_manager] = lambda: manager
        with monkeypatch.context() as scoped:
            scoped.setattr(deps, "_user_manager", UserManager(database))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers,
            ) as client:
                yield client
    finally:
        await database.close()


@pytest.mark.parametrize("unrelated", [
    "child scope", "after association", "earlier opening", "earlier snapshot", "later opening", "later snapshot",
])
async def test_acp_command_details_ignore_corruption_outside_the_ownership_evidence(
    acp_installation, monkeypatch, unrelated,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = {
            "child scope": "fixture interleaved scoped command status",
            "after association": "fixture late unrelated command audit",
            "earlier opening": "fixture earlier command update",
            "earlier snapshot": "fixture earlier snapshot update",
            "later opening": "fixture later independent command",
            "later snapshot": "fixture later independent snapshot",
        }[unrelated]
        frames = await _turn(address, sid, "command-isolation", prompt)
        saved = await db.load_messages(sid)
        if unrelated == "child scope":
            damaged = next(row for row in saved if row["type"] == "tool_use" and row["tool_name"] == "run_command"
                           and row["runtime_metadata"]["record"]["source"]["session_id"] == "command-child")
            root_openings = [row["seq"] for row in saved if row["type"] == "tool_use"
                             and row["runtime_metadata"]["record"]["source"]["session_id"] == NATIVE_SESSION]
            assert root_openings[0] < damaged["seq"] < root_openings[1]
        else:
            damaged = next(row for row in saved if row["type"] == "tool_patch"
                           and row["content"].get("raw_output", {}).get("output") == "Late independent audit")
        command = next(row for row in reversed(frames) if row.get("name") == "Antigravity native command"
                       and row.get("status") == "failed")
        if unrelated == "after association":
            association = next(row for row in frames if row.get("card_id") == command["card_id"] and row["status"] == "failed")
            assert damaged["seq"] > association["seq"]
        elif unrelated in ("earlier opening", "earlier snapshot"):
            old_seq = min(row["seq"] for row in saved if (row["tool_use_id"] or "").endswith(":earlier-launch"))
            selected, poll = (row["seq"] for row in saved if row["type"] == "tool_use"
                              and (row["tool_use_id"] or "").rsplit(":", 1)[-1] in {"selected-launch", "selected-poll"})
            assert old_seq < selected < damaged["seq"] < poll
        elif unrelated in ("later opening", "later snapshot"):
            prior_poll = next(row["seq"] for row in saved if row["type"] == "tool_use"
                              and (row["tool_use_id"] or "").endswith(":poll-a"))
            later_opening = min(row["seq"] for row in saved if (row["tool_use_id"] or "").endswith(":independent-launch"))
            association = next(row for row in frames if row.get("card_id") == command["card_id"] and row["status"] == "failed")
            assert prior_poll < later_opening < damaged["seq"] < association["seq"]
        route = f"/api/sessions/{sid}/native-details/{command['seq']}"
        healthy = await client.get(route, params={"limit": 1})
        assert healthy.status_code == 200, healthy.text
        headers = client.headers

    damages = ["tool input", "metadata"]
    if unrelated == "earlier opening":
        damages.append("blob rename")
    source = work.parent / "product.sqlite"
    for damage in damages:
        clone = work.parent / f"{damage}.sqlite"
        async with _cloned_history_client(source, clone, headers, monkeypatch) as client:
            with closing(sqlite3.connect(clone)) as writer:
                if damage == "tool input":
                    writer.execute("UPDATE messages SET tool_input='[]' WHERE session_id=? AND seq=?", (sid, damaged["seq"]))
                elif damage == "blob rename":
                    writer.execute("UPDATE messages SET tool_name='Other' WHERE session_id=? AND seq=?", (sid, old_seq))
                    writer.execute("UPDATE messages SET content=?,runtime_metadata=? WHERE session_id=? AND seq=?",
                                   (json.dumps({**damaged["content"], "name": "run_command"}),
                                    json.dumps(damaged["runtime_metadata"]).encode("utf-16-le"), sid, damaged["seq"]))
                else:
                    metadata = json.dumps({**damaged["runtime_metadata"], "unexpected": True})
                    writer.execute("UPDATE messages SET runtime_metadata=? WHERE session_id=? AND seq=?",
                                   (metadata, sid, damaged["seq"]))
                writer.commit()
            detail = await client.get(route, params={"limit": 1})
            assert detail.status_code == 200, (damage, detail.text)
            assert detail.json() == healthy.json(), damage
            if damage != "blob rename":
                with closing(sqlite3.connect(clone)) as reader:
                    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                        verify_main(reader)


async def test_acp_command_details_seek_the_competition_window(acp_installation, record_testsuite_property):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        managers[0].get_session(sid)._next_message_seq = 20_000
        frames = await _turn(address, sid, "scoped-command", "fixture earlier command update")
        command = next(row for row in reversed(frames) if row.get("name") == "Antigravity native command"
                       and row.get("status") == "failed")
        saved = await db.load_messages(sid)
        launch = next(row for row in saved if row["type"] == "tool_use" and row["tool_use_id"].endswith(":selected-launch"))
        metadata = launch["runtime_metadata"]
        assert launch["seq"] >= 20_000
        url = f"/api/sessions/{sid}/native-details/{command['seq']}?limit=1"
        expected = None
        previous = 0
        baseline_steps = 0
        for total in (0, 1_000, 10_000):
            async with db.transaction(write=True, timeout=60) as tx:
                await tx.execute_many(
                    "INSERT INTO messages(session_id,seq,role,type,tool_name,tool_use_id,runtime_metadata) "
                    "VALUES(?,?,'assistant','tool_use','run_command',?,?)",
                    ((sid, seq, f"outside-{seq}", json.dumps({**metadata, "tool_call_id": f"outside-{seq}"}))
                     for seq in range(previous, total)),
                )
            previous = total
            steps = 0

            def count_steps():
                nonlocal steps
                steps += 100
                return 0

            await db.conn.set_progress_handler(count_steps, 100)
            start = time.perf_counter()
            try:
                response = await client.get(url)
            finally:
                await db.conn.set_progress_handler(None, 0)
            assert response.status_code == 200, response.text
            if expected is None:
                expected = response.json()
                baseline_steps = steps
            assert response.json() == expected
            assert steps <= baseline_steps + 1_000
            record_testsuite_property("acp_competition_window", json.dumps({"unrelated": total, "sqlite_steps": steps,
                "request_ms": round((time.perf_counter() - start) * 1_000, 3)}))


@pytest.mark.parametrize("identified", [False, True])
async def test_acp_command_ignores_queries_opened_before_the_launch(acp_installation, identified):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture identified command query before launch" if identified else "fixture command query before launch"
        frames = await _turn(address, sid, "new-command-after-query", prompt)
        cards = [row for row in frames if row.get("name") == "Antigravity native command"]
        closed = [row for row in cards if row["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"]
        assert [row["status"] for row in closed] == (["failed", "unknown"] if identified else ["unknown"])
        detail = await client.get(f"/api/sessions/{sid}/native-details/{closed[-1]['seq']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["child"]["status"] == "unknown"
        audits = [row for row in detail.json()["messages"] if row["type"] == "tool_use"]
        assert [row["tool_name"] for row in audits] == ["run_command", "command_status"]
        assert all("earlier-finished-query" not in (row["tool_use_id"] or "") for row in audits)
        assert len([row for row in await db.load_messages(sid) if row["type"] == "tool_use"]) == 3
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        earlier_result = next(row for row in rows if row["type"] == "tool_result"
                              and "earlier-finished-query" in (row["tool_use_id"] or ""))
        closure = next(row for row in rows if row["seq"] == closed[-1]["seq"])
        observation = closure["runtime_metadata"]["record"]["observation"]
        observation.pop("close_reason", None)
        observation.update(observation_status="open", status="failed", exit_code=7,
                           audit_evidence_seq=earlier_result["seq"],
                           audit_tool_call_id=earlier_result["runtime_metadata"]["tool_call_id"])
        closure["tool_input"]["status"] = "failed"
        imported = await client.post("/api/sessions/import", json={
            "name": "Chronologically invalid audit", "working_dir": str(work), "backend": BACKEND,
            "agent_id": agent_id, "typed_transcript": True, "messages": rows,
        })
        assert imported.status_code == 400, imported.text
        assert imported.json()["detail"] == "invalid_runtime_record"
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET runtime_metadata=?,tool_input=? WHERE session_id=? AND seq=?",
                             (json.dumps(closure["runtime_metadata"]), json.dumps(closure["tool_input"]), sid, closure["seq"]))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                verify_main(reader)
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert not any(event.get("mcp") and event["accepted"] for event in _wire(work))


@pytest.mark.parametrize(("prompt", "child", "damages"), [
    pytest.param(
        "fixture unresolved competing command launch", False,
        (None, "extension", "duplicate scope claim", "deep extension", "text late rename", "utf16 late rename"),
        id="root launch",
    ),
    pytest.param("fixture unresolved competing child command launch", True, (None, "deep extension"), id="child launch"),
    pytest.param("fixture unresolved competing prefix", False, ("earlier duplicate call claim",), id="earlier prefix"),
    pytest.param(
        "fixture unresolved competing snapshot", False, ("damaged snapshot", "missing snapshot"), id="snapshot",
    ),
])
async def test_acp_command_history_rejects_association_while_a_newer_launch_is_unproved(
    acp_installation, monkeypatch, prompt, child, damages,
):
    if child:
        monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "ambiguous-command", prompt)
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        headers = client.headers

    result = next(row for row in rows if row["type"] == "tool_result" and row["tool_use_id"].endswith(":poll-a"))
    card = next(row for row in reversed(rows) if row["type"] == "native_subagent"
                and row["runtime_metadata"]["record"]["work"]["kind"] == "command")
    observation = card["runtime_metadata"]["record"]["observation"]
    observation.pop("close_reason")
    observation.update(observation_status="open", status="failed", exit_code=7, audit_evidence_seq=result["seq"],
                       audit_tool_call_id=result["runtime_metadata"]["tool_call_id"])
    card["tool_input"]["status"] = "failed"
    source = work.parent / "product.sqlite"
    for damage in damages:
        opening_type = "tool_patch" if damage in ("damaged snapshot", "missing snapshot") else "tool_use"
        competing = next(row for row in rows if row["type"] == opening_type and row["tool_use_id"].endswith(":late-launch"))
        damaged = competing
        competing_metadata = json.dumps(damaged["runtime_metadata"])
        if damage == "extension":
            competing_metadata = competing_metadata[:-1] + ', "unexpected": true}'
        elif damage == "duplicate scope claim":
            competing_source = competing["runtime_metadata"]["record"]["source"]
            field = '"connection_generation": ' + json.dumps(competing_source["connection_generation"])
            competing_metadata = competing_metadata.replace(field, field + ', "connection_generation": "otherwise-valid"')
        elif damage == "deep extension":
            competing_metadata = competing_metadata[:-1] + ', "unexpected": ' + "[" * 1200 + "null" + "]" * 1200 + "}"
        elif damage == "earlier duplicate call claim":
            damaged = next(row for row in rows if row["type"] == "tool_use" and row["tool_use_id"].endswith(":independent-prefix"))
            competing_id = json.dumps(competing["runtime_metadata"]["tool_call_id"])
            competing_metadata = json.dumps(damaged["runtime_metadata"])[:-1] + ', "tool_call_id": ' + competing_id + "}"
        clone = work.parent / f"{damage}.sqlite"
        async with _cloned_history_client(source, clone, headers, monkeypatch) as client:
            imported = await client.post("/api/sessions/import", json={
                "name": "Ambiguous command ownership", "working_dir": str(work), "backend": BACKEND,
                "agent_id": agent_id, "typed_transcript": True, "messages": rows,
            })
            assert imported.status_code == 400, (damage, imported.text)
            assert imported.json()["detail"] == "invalid_runtime_record", damage
            with closing(sqlite3.connect(clone)) as writer:
                writer.execute("UPDATE messages SET tool_input=?,runtime_metadata=? WHERE session_id=? AND seq=?",
                               (json.dumps(card["tool_input"]), json.dumps(card["runtime_metadata"]), sid, card["seq"]))
                if damage == "damaged snapshot":
                    assert competing["tool_name"] == "run_command" and competing["content"]["mode"] == "snapshot"
                    writer.execute("UPDATE messages SET content='{}' WHERE session_id=? AND seq=?", (sid, damaged["seq"]))
                elif damage == "missing snapshot":
                    writer.execute("DELETE FROM messages WHERE session_id=? AND seq=?", (sid, damaged["seq"]))
                elif damage in ("text late rename", "utf16 late rename"):
                    rename = next(row for row in rows if row["type"] == "tool_patch"
                                  and row["tool_use_id"].endswith(":poll-a")
                                  and (row["content"].get("raw_output") or {}).get("command_id") == "shared-command")
                    raw = json.dumps({"mode": "update", "name": "run_command"})
                    writer.execute("UPDATE messages SET tool_name='Other' WHERE session_id=? AND seq=?",
                                   (sid, competing["seq"]))
                    writer.execute("UPDATE messages SET content=?,runtime_metadata=? WHERE session_id=? AND seq=?",
                                   (raw.encode("utf-16-le") if damage == "utf16 late rename" else raw,
                                    competing_metadata, sid, rename["seq"]))
                else:
                    writer.execute("UPDATE messages SET runtime_metadata=? WHERE session_id=? AND seq=?",
                                   (competing_metadata, sid, damaged["seq"]))
                writer.commit()
            detail = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}", params={"limit": 1})
            assert detail.status_code == 409, (damage, detail.text)
            assert detail.json()["detail"]["code"] == "invalid_runtime_record", damage
            with closing(sqlite3.connect(clone)) as reader:
                with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                    verify_main(reader)


@pytest.mark.parametrize("surviving", ["patch and result", "result only"])
async def test_acp_command_details_reject_late_audit_without_an_opening(acp_installation, surviving):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "late-orphan", "fixture competing launch settles before identity")
        saved = await db.load_messages(sid)
        command = next(row for row in frames if row.get("name") == "Antigravity native command"
                       and row["description"] == "printf original" and row["status"] == "failed")
        audit = [row for row in saved if (row["tool_use_id"] or "").endswith(":late-launch")]
        opener, = [row for row in audit if row["type"] == "tool_use"]
        result, = [row for row in audit if row["type"] == "tool_result"]
        patches = [row for row in audit if row["type"] == "tool_patch"]
        assert patches and len(audit) == len(patches) + 2
        assert {row["tool_name"] for row in audit} == {"run_command"}
        poll = next(row["seq"] for row in saved if row["type"] == "tool_use" and (row["tool_use_id"] or "").endswith(":poll-a"))
        assert opener["seq"] < poll < result["seq"] < command["seq"]
        assert all(poll < row["seq"] < command["seq"] for row in patches)
        route = f"/api/sessions/{sid}/native-details/{command['seq']}"
        healthy = await client.get(route, params={"limit": 1})
        assert healthy.status_code == 200, healthy.text
        assert healthy.json()["child"]["status"] == "failed"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as writer:
            removed = [opener, *patches] if surviving == "result only" else [opener]
            writer.executemany("DELETE FROM messages WHERE session_id=? AND seq=?", ((sid, row["seq"]) for row in removed))
            writer.commit()
        detail = await client.get(route, params={"limit": 1})
        assert detail.status_code == 409, detail.text
        assert detail.json()["detail"]["code"] == "invalid_runtime_record"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                verify_main(reader)


async def test_acp_command_details_verify_an_outside_opening_once(acp_installation):
    from server.runtime_record_reads import runtime_acp_command_delta

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "repeat-window", "fixture earlier snapshot update")
        saved = await db.load_messages(sid)
        opener = next(row["seq"] for row in saved if row["type"] == "tool_patch"
                      and row["content"]["mode"] == "snapshot" and (row["tool_use_id"] or "").endswith(":earlier-launch"))
        command = next(row for row in reversed(frames) if row.get("name") == "Antigravity native command")
        observations = [row["runtime_metadata"]["record"]["observation"] for row in frames
                        if row.get("card_id") == command["card_id"]]
        assert sum(obs.get("audit_tool_call_id") is not None for obs in observations) == 2
        opening_checks = 0

        def count_opening(seq, *args):
            nonlocal opening_checks
            opening_checks += seq == opener
            return runtime_acp_command_delta(seq, *args)

        await db.conn.create_function("octopus_acp_command_delta", 8, count_opening, deterministic=True)
        try:
            detail = await client.get(f"/api/sessions/{sid}/native-details/{command['seq']}", params={"limit": 1})
            assert detail.status_code == 200, detail.text
            assert opening_checks == 1
        finally:
            await db.conn.create_function("octopus_acp_command_delta", 8, runtime_acp_command_delta, deterministic=True)


async def test_acp_command_call_budget_keeps_saved_audit_and_bound_updates(acp_installation, monkeypatch):
    from server.sessions import native_commands

    monkeypatch.setattr(native_commands, "_CALL_OBSERVATION_LIMIT", 3)
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "command-budget", "fixture command audit pressure")
        assert frames[-1]["content"]["status"] == "success"
        cards = [row for row in frames if row.get("name") == "Antigravity native command"]
        assert {row["card_id"] for row in cards} == {cards[-1]["card_id"]}
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["exit_code"] == 9
        assert len([row for row in await db.load_messages(sid) if row["type"] == "tool_use"]) == 10
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION
        detail = await client.get(f"/api/sessions/{sid}/native-details/{cards[0]['seq']}")
        assert detail.status_code == 200, detail.text


@pytest.mark.parametrize("boundary", ["Stop", "EOF"])
async def test_acp_command_retirement_without_exit_closes_original_work(acp_installation, boundary):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "unfinished", f"fixture native command {boundary}")
            prefix = await _events(socket, lambda event: event["type"] == "subagent")
            if boundary == "Stop":
                await _stop(socket, sid, prefix)
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        cards = [row for row in [*prefix, *tail] if row["type"] == "subagent"]
        assert len(cards) == 2
        assert cards[0]["card_id"] == cards[1]["card_id"]
        assert cards[0]["status"] == cards[1]["status"] == "unknown"
        assert [row["runtime_metadata"]["record"]["observation"]["observation_status"] for row in cards] == ["open", "closed"]
        detail = await client.get(f"/api/sessions/{sid}/native-details/{cards[0]['seq']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["child"]["card_id"] == cards[0]["card_id"]


@pytest.mark.parametrize("boundary", ["response", "Stop", "private load", "overflow"])
async def test_acp_command_retirement_keeps_only_committed_proof(acp_installation, boundary):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        if boundary == "private load":
            await _turn(address, sid, "retained", "Retained question")
            await _turn(address, sid, "old", "Question to replace")
            sid = await _rewind_at_latest_user(client, db, sid)
        prompt = {"Stop": "fixture native command late stop", "overflow": "fixture native command proof overflow"}.get(
            boundary, "fixture native command late",
        )
        async with connect(address) as socket:
            await _send(socket, sid, "late-command-proof", prompt)
            opening = await _events(socket, lambda row: row["type"] == "subagent")
            if boundary == "Stop":
                await _stop(socket, sid, opening)
            tail = await _events(socket, lambda row: row["type"] == "result" and row.get("terminal"))
        cards = [row for row in [*opening, *tail] if row["type"] == "subagent"]
        assert len({row["card_id"] for row in cards}) == 1
        final = cards[-1]["runtime_metadata"]["record"]["observation"]
        assert final["observation_status"] == "closed"
        assert final["status"] == ("unknown" if boundary == "overflow" else "failed")
        if boundary != "overflow":
            assert final["exit_code"] == 9
            proved = cards[-2]["runtime_metadata"]["record"]["observation"]
            assert proved["exit_code"] == 9
            evidence = next(row for row in tail if row.get("seq") == proved["audit_evidence_seq"])
            assert evidence["type"] == "tool_patch"
            assert evidence["seq"] < cards[-2]["seq"]
        assert tail[-1]["content"]["status"] == {
            "Stop": "interrupted", "overflow": "failed", "private load": "success", "response": "success",
        }[boundary]
        detail = await client.get(f"/api/sessions/{sid}/native-details/{cards[0]['seq']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["child"]["card_id"] == cards[0]["card_id"]
        assert detail.json()["child"]["status"] == final["status"]
        if boundary == "private load":
            assert any(line.get("method") == "session/load" for line in _wire(work))
            assert not any("historical-command" in (row.get("tool_use_id") or "") for row in await db.load_messages(sid))


@pytest.mark.parametrize("capacity", ["tool_memory", "single_event"])
async def test_acp_independent_command_settlement_survives_root_capacity_loss(acp_installation, monkeypatch, capacity):
    boot, db, work, agent_id = acp_installation
    original_positions = []
    if capacity == "single_event":
        (work / "native-root-id").write_text("R" * 261_900)
        handle_line = HarnessRun._handle_line

        async def observe_frame(run, line):
            await handle_line(run, line)
            if '"text": "AccessToken"' in line:
                original_positions.append((run.stdout_frame_position.line, len(line.encode())))

        monkeypatch.setattr(HarnessRun, "_handle_line", observe_frame)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)

        async def wait_for_saved(kind):
            async with asyncio.timeout(6):
                while True:
                    rows = await db.load_messages(sid)
                    if any(row["type"] == kind for row in rows):
                        return rows
                    await asyncio.sleep(.01)

        if capacity == "tool_memory":
            await _turn(address, sid, "command-during-overflow", "fixture command settles after another tool overflows")
            rows = await db.load_messages(sid)
        else:
            async with connect(address) as socket:
                await _send(socket, sid, "command-during-overflow", "fixture command buffered behind an oversized root frame")
                await wait_for_saved("tool_use")
                (work / "observed-large-root-call").touch()
                await wait_for_saved("native_subagent")
                (work / "release-large-root-overflow").touch()
                rows = await wait_for_saved("result")
        terminal, = [row["content"] for row in rows if row["type"] == "result"]
        assert terminal["status"] == "failed" and terminal["recording_integrity"] == "incomplete"
        location, = [item for item in terminal["recording_locations"] if item["kind"] == "native_output_overflow"]
        assert location["capacity"] == capacity
        if capacity == "single_event":
            assert location["event_bytes"] > location["limit_bytes"] == 1024 * 1024
            position, = original_positions
            assert (location["line"], location["wire_bytes"]) == position
        cards = [row for row in rows if row["type"] == "native_subagent"]
        records = [row["runtime_metadata"]["record"] for row in cards]
        assert len({record["work"]["card_id"] for record in records}) == 1
        final = records[-1]["observation"]
        assert (final["observation_status"], final["status"], final.get("exit_code")) == ("closed", "failed", 9)
        detail = await client.get(f"/api/sessions/{sid}/native-details/{cards[0]['seq']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["child"]["status"] == "failed"
        command, = [row for row in rows if row["type"] == "tool_use" and row["tool_name"] == "run_command"]
        patch, = [row for row in rows if row["type"] == "tool_patch" and row["tool_use_id"] == command["tool_use_id"]
                  and "exit_code" in row["content"].get("raw_output", {})]
        result, = [row for row in rows if row["type"] == "tool_result" and row["tool_use_id"] == command["tool_use_id"]]
        assert patch["content"]["raw_output"]["exit_code"] == 9
        assert command["seq"] < patch["seq"] < result["seq"]
        expected_text = ["Before the tool recording gap."] if capacity == "tool_memory" else []
        assert [row["content"] for row in rows if row["role"] == "assistant" and row["type"] == "text"] == expected_text
        assert "opaque-tool-frame-test" not in json.dumps(rows)


async def test_acp_command_audit_survives_transcript_copy_and_checks_original_evidence(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "native-command-copy", "fixture command status with late exit")
        response = await client.get(f"/api/sessions/{sid}/message-export")
        assert response.status_code == 200, response.text
        rows = response.json()["messages"]
        card = next(row for row in rows if row["type"] == "native_subagent")
        payload = {"name": "Saved command audit", "working_dir": str(work), "backend": BACKEND,
                   "agent_id": agent_id, "typed_transcript": True, "messages": rows}
        copied = await client.post("/api/sessions/import", json=payload)
        assert copied.status_code == 201, copied.text
        detail = await client.get(f"/api/sessions/{copied.json()['id']}/native-details/{card['seq']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["child"]["status"] == "failed"
        assert detail.json()["child"]["card_id"] == card["tool_input"]["card_id"]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION
        proof = next(row for row in rows if row["type"] == "tool_patch"
                     and (row["content"].get("raw_output") or {}).get("exit_code") == 7)
        call = proof["runtime_metadata"]["tool_call_id"]
        opening = next(row for row in rows if row["type"] == "tool_use" and row["runtime_metadata"]["tool_call_id"] == call)
        bad_patches = (
            {"content": {**proof["content"], "raw_output": {"exit_code": 0}}},
            {"content": {**proof["content"], "unexpected_field": "Invalid tool patch"}},
            {"tool_input": ["Invalid tool patch input"]},
        )
        for seq, replacement in (
            (proof["seq"], {"content": {**proof["content"], "raw_output": {"output": "No proved exit."}}}),
            (opening["seq"], {"tool_name": "inspect"}),
            *((proof["seq"], patch) for patch in bad_patches),
        ):
            changed = [{**row, **replacement} if row["seq"] == seq else row for row in rows]
            bad = await client.post("/api/sessions/import", json={**payload, "messages": changed})
            if "tool_input" in replacement:
                assert bad.status_code in (400, 422), bad.text
            else:
                assert bad.status_code == 400, bad.text
                assert bad.json()["detail"] == "invalid_runtime_record"
        for damaged in bad_patches:
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as writer:
                writer.execute("UPDATE messages SET content=?, tool_input=? WHERE session_id=? AND seq=?",
                    (json.dumps(damaged.get("content", proof["content"])),
                     json.dumps(damaged.get("tool_input", proof["tool_input"])), sid, proof["seq"]))
                writer.commit()
            for limit in (1, 50):
                bad_detail = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}", params={"limit": limit})
                assert bad_detail.status_code == 409, bad_detail.text
                assert bad_detail.json()["detail"]["code"] == "invalid_runtime_record"
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
                with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                    verify_main(reader)
        async with db.transaction(write=True) as tx:
            await tx.execute("DELETE FROM messages WHERE session_id=? AND seq=?", (sid, proof["seq"]))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert not any(event.get("mcp") and event["accepted"] for event in _wire(work))


@pytest.mark.parametrize("boundary", ["Stop", "EOF"])
async def test_acp_command_writer_uses_only_admitted_calls_for_updates_and_close(acp_installation, monkeypatch, boundary):
    admit = HarnessRun._admit_event
    discarded = []

    async def discard_exit_patch(run, event):
        if (event.tool_patch or {}).get("raw_output", {}).get("exit_code") == 9:
            discarded.append(event.tool_call_id)
            return
        await admit(run, event)

    monkeypatch.setattr(HarnessRun, "_admit_event", discard_exit_patch)
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "discard-exit", f"fixture discarded command proof {boundary}")
            frames = await _events(socket, lambda row: (row.get("runtime_metadata") or {}).get("record", {}).get(
                "observation", {}
            ).get("audit_tool_call_id") is not None)
            if boundary == "Stop":
                await _stop(socket, sid, frames)
            frames.extend(await _events(socket, lambda row: row["type"] == "result" and row.get("terminal")))
        assert len(discarded) == 1
        cards = [row for row in frames if row["type"] == "subagent"]
        assert {row["status"] for row in cards} == {"unknown"}
        assert {row["description"] for row in cards} == {""}
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"
        details = await client.get(f"/api/sessions/{sid}/native-details/{cards[0]['seq']}")
        assert details.status_code == 200, details.text
        starts = [row for row in details.json()["messages"] if row["type"] == "tool_use"]
        assert [row["tool_name"] for row in starts] == ["command_status", "command_status"]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


async def test_acp_truncated_child_does_not_publish_uncollected_command_proof(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "limited-child", "fixture child command loses optional detail")
        assert frames[-1]["content"]["status"] == "success"
        cards = [row for row in frames if row.get("name") == "Antigravity native command"]
        assert cards[-1]["status"] == "unknown"
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"
        details = await client.get(f"/api/sessions/{sid}/native-details/{cards[0]['seq']}")
        assert details.status_code == 200, details.text
        assert {row["tool_name"] for row in details.json()["messages"]} == {"run_command"}
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


async def test_acp_invocation_provenance_requires_an_opening_in_the_original_attempt(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        attempt = {"request_id": "request", "attempt_id": "attempt"}
        tool = {**attempt, "tool_call_id": "call", "record": {
            "version": 1, "source": {"kind": "acp", "session_id": NATIVE_SESSION, "root_session_id": NATIVE_SESSION},
        }}
        await db.append_message(sid, 1, "assistant", "tool_use", None, tool_name="ACP tool", runtime_metadata=tool)
        await db.append_message(sid, 2, "tool", "tool_patch", {"mode": "update", "name": "invoke_subagent"},
                                runtime_metadata=tool)
        await db.append_message(sid, 3, "tool", "tool_patch", {"mode": "update", "name": "invoke_subagent"},
                                runtime_metadata={**tool, "attempt_id": "missing-opening"})
        for seq, context in enumerate((attempt, {**attempt, "attempt_id": "other"},
                                       {**attempt, "attempt_id": "missing-opening"}), 4):
            await db.append_message(sid, seq, "system", "native_subagent", None, runtime_metadata=context,
                                    tool_input={"task_id": "call", "card_id": "call", "tool_call_id": "call"})
            page = await client.get(f"/api/sessions/{sid}/messages",
                                    params={"before_seq": seq + 1, "limit": 1, "view": "browser"})
            assert page.status_code == 200, page.text
            row, = page.json()["messages"]
            assert row["seq"] == seq
            assert row.get("acp_subagent_invocation") is (True if seq == 4 else None)


async def test_acp_invocation_provenance_uses_the_name_at_its_card(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        attempt = {"request_id": "request", "attempt_id": "attempt"}
        tool = {**attempt, "tool_call_id": "call", "record": {
            "version": 1, "source": {"kind": "acp", "session_id": NATIVE_SESSION, "root_session_id": NATIVE_SESSION},
        }}
        await db.append_message(sid, 1, "assistant", "tool_use", None, tool_name="ACP tool", runtime_metadata=tool)
        await db.append_message(sid, 2, "tool", "tool_patch", {"mode": "update", "name": "invoke_subagent"},
                                runtime_metadata=tool)
        await db.append_message(sid, 3, "system", "native_subagent", None, runtime_metadata=attempt,
                                tool_input={"task_id": "call", "card_id": "call", "tool_call_id": "call"})
        await db.append_message(sid, 4, "tool", "tool_patch", {"mode": "update", "name": "run_command"},
                                runtime_metadata=tool)
        for before, limit in ((4, 1), (5, 2)):
            page = await client.get(f"/api/sessions/{sid}/messages",
                                    params={"before_seq": before, "limit": limit, "view": "browser"})
            assert page.status_code == 200, page.text
            assert page.json()["messages"][0].get("acp_subagent_invocation") is True
        snapshot = await client.get(f"/api/sessions/{sid}", params={"view": "browser"})
        assert snapshot.status_code == 200, snapshot.text
        card, = [row for row in snapshot.json()["messages"] if row["type"] == "native_subagent"]
        assert card["seq"] == 3 and card.get("acp_subagent_invocation") is True
        newest = await client.get(f"/api/sessions/{sid}/messages",
                                  params={"before_seq": 5, "limit": 1, "view": "browser"})
        assert newest.status_code == 200, newest.text
        tail, = newest.json()["messages"]
        assert tail["seq"] == 4
        assert [row["seq"] for row in tail["tool_context"]] == [1]


async def test_acp_invocation_provenance_ignores_unrelated_payload_and_isolates_missing_openings(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        attempt = {"request_id": "request", "attempt_id": "attempt"}
        source = {"kind": "acp", "session_id": NATIVE_SESSION, "root_session_id": NATIVE_SESSION}
        for seq, call in enumerate(("good", "bad-attachment", "missing-opening"), 1):
            tool = {**attempt, "tool_call_id": call, "record": {"version": 1, "source": source}}
            if call == "missing-opening":
                await db.append_message(sid, seq, "tool", "tool_patch", {"mode": "update", "name": "invoke_subagent"},
                                        runtime_metadata=tool)
            else:
                await db.append_message(sid, seq, "assistant", "tool_use", None,
                                        tool_name="invoke_subagent", runtime_metadata=tool)
            await db.append_message(sid, seq + 3, "system", "native_subagent", None, runtime_metadata=attempt,
                                    tool_input={"task_id": call, "card_id": call, "tool_call_id": call})
        async with db.transaction() as tx:
            await tx.execute("UPDATE messages SET attachments=? WHERE session_id=? AND seq=2", ("{", sid))
        page = await client.get(f"/api/sessions/{sid}/messages",
                                params={"before_seq": 7, "limit": 3, "view": "browser"})
        assert page.status_code == 200, page.text
        assert [(row["seq"], row.get("acp_subagent_invocation")) for row in page.json()["messages"]] == [
            (4, True), (5, True), (6, None),
        ]


@pytest.mark.parametrize(("opening_name", "stored_patch"), [
    ("invoke_subagent\x00suffix", None),
    ("ACP tool", r'{"mode":"update","name":"invoke_subagent\u0000suffix"}'),
    (None, r'{"mode":"snapshot\u0000suffix","name":"invoke_subagent"}'),
    ("ACP tool", '{"mode":"update","name":"invoke_subagent"}\x00tail'),
    ("ACP tool", r'{"mode":"update","name":"\ud800"}'),
    ("ACP tool", r'{"mode":"update","name":"invoke_subagent","\ud800":true}'),
])
async def test_acp_invocation_provenance_requires_exact_safely_read_evidence(
    acp_installation, monkeypatch, opening_name, stored_patch,
):
    boot, db, work, agent_id = acp_installation

    def unexpected_storage_exit(code):
        raise AssertionError(f"Optional browser evidence triggered storage exit {code}")

    monkeypatch.setattr(db.health, "_exit_process", unexpected_storage_exit)
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        attempt = {"request_id": "request", "attempt_id": "attempt"}
        source = {"kind": "acp", "session_id": NATIVE_SESSION, "root_session_id": NATIVE_SESSION}
        healthy = {**attempt, "tool_call_id": "healthy", "record": {"version": 1, "source": source}}
        suspect = {**healthy, "tool_call_id": "suspect"}
        await db.append_message(sid, 1, "assistant", "tool_use", None,
                                tool_name="invoke_subagent", runtime_metadata=healthy)
        if opening_name is not None:
            await db.append_message(sid, 2, "assistant", "tool_use", None,
                                    tool_name=opening_name, runtime_metadata=suspect)
        if stored_patch is not None:
            await db.append_message(sid, 3, "tool", "tool_patch", {
                "mode": "update" if opening_name is not None else "snapshot", "name": "invoke_subagent",
            }, runtime_metadata=suspect)
            async with db.transaction() as tx:
                await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=3", (stored_patch, sid))
        for seq, call in ((4, "healthy"), (5, "suspect")):
            await db.append_message(sid, seq, "system", "native_subagent", None, runtime_metadata=attempt,
                                    tool_input={"task_id": call, "card_id": call, "tool_call_id": call})
        page = await client.get(f"/api/sessions/{sid}/messages",
                                params={"before_seq": 6, "limit": 2, "view": "browser"})
        assert page.status_code == 200, page.text
        assert db.health.cause is None
        assert [(row["seq"], row.get("acp_subagent_invocation")) for row in page.json()["messages"]] == [(4, True), (5, None)]
