"""ACP resume of delegation and child work with retained audit evidence."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from websockets.asyncio.client import connect

from server.database import Database
from server.db.schema import CURRENT_VERSION
from server.harness import antigravity_acp
from server.routers import delegations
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


@pytest.mark.parametrize("observed", [True, False])
@pytest.mark.parametrize("delete_child", [False, True])
async def test_legacy_acp_resume_checks_delegation_receipt(acp_installation, observed, delete_child):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture delegation" if observed else "fixture delegation without observation"
        frames = await _turn(address, sid, "original", prompt, match_request=True)
        assert frames[-1]["content"]["native_stop_reason"] == "end_turn"
        delegation, = (await client.get(f"/api/sessions/{sid}/delegations")).json()
        async with db.transaction(write=True) as tx:
            accepted = await tx.fetch_one("SELECT 1 FROM client_submissions WHERE session_id=? "
                                          "AND json_extract(receipt,'$.accepted')=1 AND json_extract(payload,'$.work_id')=?",
                                          (delegation["delegation_id"], delegation["work_id"]))
            assert accepted == (1,)
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
        assert any((event.get("runtime_metadata") or {}).get("receipt") for event in frames) is observed
        if delete_child:
            from server.harness.antigravity_resume import AcpResumeInputProof

            assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
            assert assessment.risk == (None if observed else "effects_unconfirmed")
            deleted = await client.delete(f"/api/sessions/{delegation['delegation_id']}")
            assert deleted.status_code == 204, deleted.text
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
                assert verify_main(reader) == CURRENT_VERSION
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture tools" if observed else "fixture old tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is (not observed)
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == (
            ["delegate", "current tool"] if observed else ["delegate"])


@pytest.mark.parametrize("conflict", ["repeated declaration", "two requests", "wrong request"])
async def test_legacy_acp_resume_rejects_ambiguous_delegation_admission(acp_installation, conflict):
    from server.harness.antigravity_resume import AcpResumeInputProof

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        other = (await _turn(address, sid, "other", "An independent turn", match_request=True))[-1]
        original = (await _turn(address, sid, "original", "fixture delegation without observation", match_request=True))[-1]
        delegation, = (await client.get(f"/api/sessions/{sid}/delegations")).json()
        async with db.transaction(write=True) as tx:
            raw, = await tx.fetch_one(
                "SELECT payload FROM client_submissions WHERE session_id=? AND request_id=?",
                (sid, original["request_id"]),
            )
            evidence = json.loads(raw)["delegation_admissions"]
            assert evidence == [[delegation["delegation_id"], delegation["work_id"], True]]
            if conflict == "repeated declaration":
                await tx.execute("UPDATE client_submissions SET payload=? WHERE session_id=? AND request_id=?",
                                 ('{"delegation_admissions":[],' + raw[1:], sid, original["request_id"]))
            else:
                await tx.execute("UPDATE client_submissions SET payload=json_set(payload,'$.delegation_admissions',json(?)) "
                                 "WHERE session_id=? AND request_id=?", (json.dumps(evidence), sid, other["request_id"]))
                if conflict == "wrong request":
                    await tx.execute("UPDATE client_submissions SET payload=json_remove(payload,'$.delegation_admissions') "
                                     "WHERE session_id=? AND request_id=?", (sid, original["request_id"]))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, original["request_id"]))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "effects_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
        with pytest.raises(RuntimeError, match="invalid current native input evidence"):
            verify_main(reader)
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == ["delegate"]


@pytest.mark.parametrize("member", ["reference", "request_id", "knowledge_context", "work_id"])
async def test_legacy_acp_resume_rejects_repeated_delegation_caller_member(acp_installation, member):
    from server.harness.antigravity_resume import AcpResumeInputProof
    from server.knowledge import decode_owned

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        other = (await _turn(address, sid, "other", "An independent turn", match_request=True))[-1]["request_id"]
        original = (await _turn(
            address, sid, "original", "fixture delegation without observation", match_request=True,
        ))[-1]["request_id"]
        child = await _wait_for_delegation_return(client, db, sid)
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, original))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "effects_unconfirmed"
        async with db.transaction(write=True) as tx:
            snapshot, = await tx.fetch_one("SELECT delegation_state FROM sessions WHERE id=?", (child["delegation_id"],))
            state = json.loads(snapshot)
            context = state["knowledge_context"]
            reference = json.loads(context)["value"]["return_binding"]["reference"]
            assert reference["request_id"] == original
            if member == "reference":
                conflicting = json.dumps({**reference, "request_id": other})
                state["knowledge_context"] = context.replace('"reference": ', f'"reference": {conflicting}, "reference": ', 1)
                snapshot = json.dumps(state)
            elif member == "request_id":
                encoded = json.dumps(reference, sort_keys=True)
                repeated = '{"request_id": ' + json.dumps(other) + ', ' + encoded[1:]
                assert f'"reference": {encoded}' in context
                state["knowledge_context"] = context.replace(f'"reference": {encoded}', f'"reference": {repeated}', 1)
                snapshot = json.dumps(state)
            elif member == "knowledge_context":
                conflicting = context.replace(json.dumps(original), json.dumps(other))
                snapshot = '{"knowledge_context": ' + json.dumps(conflicting) + ', ' + snapshot[1:]
            else:
                snapshot = '{"work_id": "different-work", ' + snapshot[1:]
            restored = decode_owned(json.loads(snapshot)["knowledge_context"])
            assert restored is not None and restored.return_binding.reference.request_id == original
            await tx.execute("UPDATE sessions SET delegation_state=? WHERE id=?", (snapshot, child["delegation_id"]))
            if member != "request_id":
                await tx.execute("UPDATE client_submissions SET payload=json_remove(payload,'$.delegation_admissions') "
                                 "WHERE session_id=? AND request_id=?", (sid, original))
                await tx.execute("UPDATE client_submissions SET payload=json_set(payload,'$.delegation_admissions',json(?)) "
                                 "WHERE session_id=? AND request_id=?",
                                 (json.dumps([[child["delegation_id"], child["work_id"], True]]), sid, other))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "effects_unconfirmed"

    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as copy:
        source.backup(copy)
        with pytest.raises(RuntimeError, match="invalid current native input evidence"):
            verify_main(copy)
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == ["delegate"]


@pytest.mark.parametrize("claim", [False, True])
@pytest.mark.parametrize("member", ["reference", "knowledge_context"])
async def test_acp_resume_preserves_ambiguous_caller_after_delegation_restore(acp_installation, claim, member):
    from server.harness.antigravity_resume import AcpResumeInputProof

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        other = (await _turn(address, sid, "other", "An independent turn", match_request=True))[-1]["request_id"]
        original = (await _turn(
            address, sid, "original", "fixture delegation without observation", match_request=True,
        ))[-1]["request_id"]
        child = await _wait_for_delegation_return(client, db, sid)
        async with db.transaction(write=True) as tx:
            raw, = await tx.fetch_one("SELECT delegation_state FROM sessions WHERE id=?", (child["delegation_id"],))
            state = json.loads(raw)
            context = state["knowledge_context"]
            reference = json.loads(context)["value"]["return_binding"]["reference"]
            selected = json.dumps(reference, sort_keys=True)
            competing = json.dumps({**reference, "request_id": other}, sort_keys=True)
            assert reference["request_id"] == original and f'"reference": {selected}' in context
            state.update(state="running", finished_at=None, terminal_disposition=None)
            if member == "reference":
                state["knowledge_context"] = context.replace(
                    f'"reference": {selected}', f'"reference": {selected}, "reference": {competing}', 1,
                )
                raw = json.dumps(state)
            else:
                other_context = context.replace(f'"reference": {selected}', f'"reference": {competing}', 1)
                raw = json.dumps(state)[:-1] + ', "knowledge_context": ' + json.dumps(other_context) + '}'
            original_contexts = [value for key, value in json.loads(raw, object_pairs_hook=list) if key == "knowledge_context"]
            await tx.execute("UPDATE sessions SET delegation_state=? WHERE id=?", (raw, child["delegation_id"]))
            await tx.execute("UPDATE client_submissions SET payload=json_remove(payload,'$.delegation_admissions') "
                             "WHERE session_id=? AND request_id=?", (sid, original))
            if claim:
                await tx.execute("UPDATE client_submissions SET payload=json_set(payload,'$.delegation_admissions',json(?)) "
                                 "WHERE session_id=? AND request_id=?",
                                 (json.dumps([[child["delegation_id"], child["work_id"], True]]), sid, other))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, original))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "effects_unconfirmed"

    async with boot() as (_, address):
        await delegations.delegation_manager.restore()
        saved, = await db.load_delegation_states()
        snapshot = json.loads(saved["delegation_state"])
        assert snapshot["state"] == "interrupted" and snapshot["work_id"] == child["work_id"]
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "effects_unconfirmed"
        saved_contexts = [value for key, value in json.loads(saved["delegation_state"], object_pairs_hook=list)
                          if key == "knowledge_context"]
        assert saved_contexts == original_contexts
        if claim:
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as copy:
                source.backup(copy)
                with pytest.raises(RuntimeError, match="invalid current native input evidence"):
                    verify_main(copy)
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == ["delegate"]


@pytest.mark.parametrize("conflict", ["repeated reference", "wrong request"])
async def test_delegation_follow_up_retains_caller_conflict(acp_installation, conflict):
    from server.db.delegation_evidence import read_delegation_admissions

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        other = (await _turn(address, sid, "other", "An independent turn", match_request=True))[-1]["request_id"]
        original = (await _turn(
            address, sid, "original", "fixture delegation without observation", match_request=True,
        ))[-1]["request_id"]
        first = await _wait_for_delegation_return(client, db, sid)
        child = first["delegation_id"]
        async with db.transaction(write=True) as tx:
            if conflict == "repeated reference":
                raw, = await tx.fetch_one("SELECT delegation_state FROM sessions WHERE id=?", (child,))
                state = json.loads(raw)
                context = state["knowledge_context"]
                reference = json.loads(context)["value"]["return_binding"]["reference"]
                member = f'"reference": {json.dumps(reference, sort_keys=True)}'
                assert member in context
                state["knowledge_context"] = context.replace(member, f"{member}, {member}", 1)
                await tx.execute("UPDATE sessions SET delegation_state=? WHERE id=?", (json.dumps(state), child))
            else:
                evidence, = await tx.fetch_one(
                    "SELECT json_extract(payload,'$.delegation_admissions') FROM client_submissions "
                    "WHERE session_id=? AND request_id=?", (sid, original),
                )
                await tx.execute("UPDATE client_submissions SET payload=json_remove(payload,'$.delegation_admissions') "
                                 "WHERE session_id=? AND request_id=?", (sid, original))
                await tx.execute("UPDATE client_submissions SET payload=json_set(payload,'$.delegation_admissions',json(?)) "
                                 "WHERE session_id=? AND request_id=?", (evidence, sid, other))

    async with boot() as (client, _):
        await delegations.delegation_manager.restore()
        follow_up = f"/api/sessions/{sid}/delegations/{child}/follow-up"
        response = await client.post(follow_up, json={"request": "Continue"})
        assert response.status_code == 200, response.text
        second = await _wait_for_delegation_return(client, db, sid, previous=first)
        async with db.transaction(write=False) as tx:
            with pytest.raises(ValueError, match="Unresolved delegation caller evidence"):
                await read_delegation_admissions(tx, sid, {original})
        response = await client.delete(f"/api/sessions/{child}")
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["reason"] == "delegation_admission_conflict"
        response = await client.post(follow_up, json={"request": "Continue again"})
        assert response.status_code == 200, response.text
        await _wait_for_delegation_return(client, db, sid, previous=second)

    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as copy:
        source.backup(copy)
        with pytest.raises(RuntimeError, match="invalid current native input evidence"):
            verify_main(copy)


async def _wait_for_delegation_return(client, db, sid, *, previous=None):
    async with asyncio.timeout(10):
        while True:
            rows = (await client.get(f"/api/sessions/{sid}/delegations")).json()
            for current in rows:
                if previous and (current["delegation_id"] != previous["delegation_id"]
                                 or current["work_id"] == previous["work_id"]):
                    continue
                delivery = await db.get_client_submission(sid, f"delegation:agent-terminal:{current['work_id']}")
                if delivery and delivery["execution_state"] == "done":
                    return current
            await asyncio.sleep(.01)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("observed", [False, True])
async def test_legacy_acp_deletes_child_with_long_knowledge_context(acp_installation, legacy, observed):
    from server.harness.antigravity_resume import AcpResumeInputProof
    from server.knowledge import decode_owned, encode

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture delegation" if observed else "fixture delegation without observation"
        original = (await _turn(address, sid, "original", prompt, match_request=True))[-1]
        child = await _wait_for_delegation_return(client, db, sid)
        async with db.transaction(write=True) as tx:
            raw, = await tx.fetch_one("SELECT delegation_state FROM sessions WHERE id=?", (child["delegation_id"],))
            snapshot = json.loads(raw)
            context = decode_owned(snapshot["knowledge_context"])
            assert context is not None
            long_prompt = "fixture " * 33750
            snapshot["knowledge_context"] = encode(replace(
                context, execution=replace(context.execution, presented_request=long_prompt),
            ))
            await tx.execute("UPDATE sessions SET delegation_state=? WHERE id=?", (json.dumps(snapshot), child["delegation_id"]))
            if legacy:
                await tx.execute("UPDATE client_submissions SET payload=json_remove(payload,'$.delegation_admissions') "
                                 "WHERE session_id=? AND request_id=?", (sid, original["request_id"]))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, original["request_id"]))
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION
        deleted = await client.delete(f"/api/sessions/{child['delegation_id']}")
        assert deleted.status_code == 204, deleted.text
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == (
            None if observed else "effects_unconfirmed"
        )
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("delete_child", [False, True])
@pytest.mark.parametrize("model_round_first", [False, True])
async def test_legacy_acp_resume_preserves_delegation_sources(acp_installation, delete_child, model_round_first):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}/delegations"
        prompt = "fixture delegation without observation" if model_round_first else "A clean turn"
        original = (await _turn(address, sid, "original", prompt, match_request=True))[-1]
        if not model_round_first:
            response = await client.post(url, json={"agent_name": "Fixture helper", "request": "First human request"})
            assert response.status_code == 201, response.text
        first = await _wait_for_delegation_return(client, db, sid)
        response = await client.post(f"{url}/{first['delegation_id']}/follow-up", json={"request": "Second human request"})
        assert response.status_code == 200, response.text
        await _wait_for_delegation_return(client, db, sid, previous=first)
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, original["request_id"]))
        if delete_child:
            response = await client.delete(f"/api/sessions/{first['delegation_id']}")
            assert response.status_code == 204, response.text
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is model_round_first
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == (
            ["delegate"] if model_round_first else ["current tool"]
        )


@pytest.mark.parametrize("observed", [True, False])
@pytest.mark.parametrize("admission", ["current", "legacy", "legacy deleted"])
async def test_legacy_acp_resume_keeps_delegation_admission_after_follow_up(acp_installation, observed, admission):
    boot, db, work, agent_id = acp_installation

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        original = (await _turn(address, sid, "original", "fixture delegation", match_request=True))[-1]
        first = await _wait_for_delegation_return(client, db, sid)
        (work / "previous-delegation").write_text(first["delegation_id"])
        continued = await _turn(address, sid, "continued", "fixture delegation follow-up", match_request=True)
        assert continued[-1]["content"]["status"] == "success"
        second = await _wait_for_delegation_return(client, db, sid, previous=first)
        assert second["delegation_id"] == first["delegation_id"]
        async with db.transaction(write=True) as tx:
            binding, = await tx.fetch_one(
                "SELECT json_extract(payload,'$.delegation_admissions') FROM client_submissions WHERE session_id=? AND request_id=?",
                (sid, original["request_id"]),
            )
            assert json.loads(binding) == [[first["delegation_id"], first["work_id"], True]]
            if admission != "current":
                await tx.execute("UPDATE client_submissions SET payload=json_remove(payload,'$.delegation_admissions') "
                                 "WHERE session_id=? AND request_id=?", (sid, original["request_id"]))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, original["request_id"]))
            if not observed:
                # Recreate an old end_turn whose domain start survived without ACP frames.
                await tx.execute("DELETE FROM messages WHERE session_id=? AND type IN "
                                 "('tool_use','tool_progress','tool_result','tool_patch') "
                                 "AND json_extract(runtime_metadata,'$.request_id')=?", (sid, original["request_id"]))
        if admission == "legacy deleted":
            from server.harness.antigravity_resume import AcpResumeInputProof

            before = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
            assert before.risk == (None if observed else "effects_unconfirmed")
            deleted = await client.delete(f"/api/sessions/{first['delegation_id']}")
            assert deleted.status_code == 204, deleted.text
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION

    resumed = db
    if admission == "legacy deleted":
        backup = work.parent / "restored.sqlite"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
            assert verify_main(target) == CURRENT_VERSION
        resumed = Database(str(backup))
        await resumed.initialize()
    try:
        async with boot(database=resumed) as (_, address):
            frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
            assert frames[-1]["content"]["status"] == "success"
            assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is (not observed)
            assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == (
                ["delegate", "continue delegation", "current tool"] if observed else ["delegate", "continue delegation"])
    finally:
        if resumed is not db:
            await resumed.close()


async def test_legacy_acp_renamed_command_preserves_valid_query_card(acp_installation, monkeypatch):
    from server.antigravity_output import ACP_UNNAMED_TOOL, AcpCommandCall

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        # Produce the same v1 card that the original writer admitted after the rename.
        with monkeypatch.context() as original_writer:
            original_writer.setattr(AcpCommandCall, "could_launch", lambda call, command_id:
                call.name == ACP_UNNAMED_TOOL or (call.name == "run_command" and call.launch_id in (None, command_id)))
            frames = await _turn(address, sid, "renamed", "fixture renamed command and query")
        cards = [event for event in frames if event["type"] == "subagent"]
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["exit_code"] == 0
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
        page = await client.get(f"/api/sessions/{sid}?view=browser")
        assert page.status_code == 200, page.text
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        copied = await client.post("/api/sessions/import", json={"name": "Old audit copy", "working_dir": str(work),
            "backend": BACKEND, "agent_id": agent_id, "typed_transcript": True, "messages": rows})
        assert copied.status_code == 201, copied.text
        assert (await db.snapshot_fork_messages(sid, rows[-1]["seq"])).messages
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert not any(event.get("mcp") and event["accepted"] for event in _wire(work))


@pytest.mark.parametrize("child_state", ["unknown", "truncated", "settled"])
async def test_legacy_acp_resume_uses_original_child_settlement(acp_installation, monkeypatch, child_state):
    from server.harness import _agy_acp_messages

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    if child_state == "truncated":
        monkeypatch.setattr(_agy_acp_messages, "_STREAM_LIMIT", 1)
        (work / "split-session-message").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture child directory scope" if child_state == "unknown" else "fixture child communication"
        frames = await _turn(address, sid, "child", prompt)
        assert frames[-1]["content"]["status"] == "success"
        # Invocation progress and the child's own settlement share the event type.
        cards = [frame for frame in frames if frame["type"] == "subagent"]
        children = [card for card in cards if not card.get("acp_subagent_invocation")]
        if child_state != "unknown":
            invocation, = [card for card in cards if card.get("acp_subagent_invocation")]
            tool, = [frame for frame in frames if frame["type"] == "tool_use" and frame["tool"] == "invoke_subagent"]
            assert invocation["card_id"] == tool["runtime_metadata"]["tool_call_id"]
            assert invocation["status"] == "unknown"
            assert {card["task_id"] for card in children} == {"message-child"}
        observations = [card["runtime_metadata"]["record"]["observation"] for card in children]
        assert any(row["observation_status"] == "closed" for row in observations)
        assert any(row["status"] == "unknown" and row["observation_status"] == "closed" for row in observations) is (child_state == "unknown")
        assert any(row.get("truncated") for row in observations) is (child_state == "truncated")
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
    async with boot() as (_, address):
        restricted = child_state != "settled"
        frames = await _turn(address, sid, "next", "fixture old tools" if restricted else "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is restricted
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == (
            [] if restricted else ["current tool"])


@pytest.mark.parametrize("budget", ["payload", "time", "malformed background", "partial background", "missing background",
                                     "wrong session background", "wrong account background"])
async def test_legacy_acp_audit_budget_allows_chat_and_releases_queued_database_read(acp_installation, monkeypatch, budget):
    from server.db import sessions as session_db

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        background = budget.endswith(" background")
        prompt = "fixture background without observation" if background else "fixture finished edit"
        frames = await _turn(address, sid, "original", prompt)
        assert frames[-1]["content"]["status"] == "success"
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
            if budget == "payload":
                await tx.execute("UPDATE messages SET tool_name=? WHERE session_id=? AND type='tool_use'",
                                 ("x" * 270_000, sid))
            elif budget == "malformed background":
                await tx.execute("UPDATE bg_tasks SET knowledge_context=json_set(knowledge_context, "
                                 "'$.value.return_binding.reference','old binding text') WHERE session_id=?", (sid,))
            elif budget == "partial background":
                await tx.execute("UPDATE bg_tasks SET knowledge_context=json_remove(knowledge_context, "
                                 "'$.value.return_binding.reference.request_id') WHERE session_id=?", (sid,))
            elif budget == "missing background":
                await tx.execute("UPDATE bg_tasks SET knowledge_context=json_remove(knowledge_context, "
                                 "'$.value.return_binding.reference') WHERE session_id=?", (sid,))
            elif budget in ("wrong session background", "wrong account background"):
                field = "session_id" if budget == "wrong session background" else "user_id"
                await tx.execute("UPDATE bg_tasks SET knowledge_context=json_set(knowledge_context, ?, ?) WHERE session_id=?",
                                 (f"$.value.return_binding.reference.{field}", "unrelated", sid))

    audit_entered, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read_audit = session_db._read_resume_command_audits

    async def observe_audit(tx, *args):
        audit_entered.set()
        await release.wait()
        if budget == "time":
            await tx.fetch_one("WITH RECURSIVE seq(n) AS (SELECT 0 UNION ALL "
                               "SELECT n+1 FROM seq WHERE n<10000000) SELECT sum(n) FROM seq")
        return await read_audit(tx, *args)

    async def read_behind_audit():
        waiting.set()
        return await db.get_session_resume_id(sid)

    monkeypatch.setattr(session_db, "_read_resume_command_audits", observe_audit)
    async with boot() as (_, address), asyncio.TaskGroup() as tasks:
        turn = tasks.create_task(_turn(address, sid, "next", "fixture old tools"))
        try:
            async with asyncio.timeout(5):
                await audit_entered.wait()
                queued = tasks.create_task(read_behind_audit())
                await waiting.wait()
                assert not queued.done()
        finally:
            release.set()
        assert await queued == NATIVE_SESSION
        frames = await turn
        assert frames[-1]["content"]["status"] == "success"
        notice, = [event["message"] for event in frames if event.get("code") == "resume_tools_restricted"]
        if budget in {"payload", "time"}:
            assert "did not finish within its read budget" in notice
        else:
            assert "may have unresolved effects" in notice
        accepted = [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]]
        assert accepted == (["original background"] if background else [])
        assert db.health.cause is None


@pytest.mark.parametrize("affected", ["before handoff", "after handoff"])
async def test_acp_resume_audit_budget_only_counts_installed_history(acp_installation, affected):
    boot, db, work, agent_id = acp_installation
    for marker in ("ticket-handoff-success", "ticket-final-acceptance", "ticket-handoff-finish-opening"):
        (work / marker).touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        before = (await _turn(address, sid, "before", "fixture finished edit"))[-1]
        assert await db.get_session_resume_id(sid) == NATIVE_SESSION
        async with connect(address) as socket:
            await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            handoff = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert handoff["content"]["status"] == "success"
        installed = await db.get_session_resume_id(sid)
        assert installed is not None and installed != NATIVE_SESSION
        after = (await _turn(address, sid, "after", "fixture finished edit"))[-1]
        request = before["request_id"] if affected == "before handoff" else after["request_id"]
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, after["request_id"]))
            updated = await tx.execute("UPDATE messages SET runtime_metadata=json_set(runtime_metadata,'$.test_padding',?) "
                                       "WHERE session_id=? AND type='tool_use' "
                                       "AND json_extract(runtime_metadata,'$.request_id')=?",
                                       ("x" * 140_000, sid, request))
            assert updated.rowcount == 1
    restricted = affected == "after handoff"
    wire_start = len(_wire(work))
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is restricted
        assert [event["mcp"] for event in _wire(work)[wire_start:] if event.get("mcp") and event["accepted"]] == (
            [] if restricted else ["current tool"])
        assert await db.get_session_resume_id(sid) == installed


@pytest.mark.parametrize("observed_new_round", [True, False])
async def test_legacy_acp_resume_ignores_proved_delegation_from_before_handoff_installation(acp_installation, observed_new_round):
    boot, db, work, agent_id = acp_installation
    for marker in ("ticket-handoff-success", "ticket-final-acceptance", "ticket-handoff-finish-opening",
                   "ticket-handoff-delegation"):
        (work / marker).touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
            outcomes = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")
                                     and event.get("session_id") == sid)
            old = outcomes[-1]
            new = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")
                                and event.get("session_id") == sid))[-1]
        assert old["content"]["status"] == new["content"]["status"] == "success"
        installed = await db.get_session_resume_id(sid)
        assert installed is not None and installed != NATIVE_SESSION
        delegation, = (await client.get(f"/api/sessions/{sid}/delegations")).json()
        (work / "previous-delegation").write_text(delegation["delegation_id"])
        follow_up = "fixture delegation follow-up" + ("" if observed_new_round else " without observation")
        renewed = await _turn(address, sid, "continued", follow_up, match_request=True)
        assert renewed[-1]["content"]["status"] == "success"
        successor = await _wait_for_delegation_return(client, db, sid, previous=delegation)
        assert successor["delegation_id"] == delegation["delegation_id"]
        async with db.transaction(write=True) as tx:
            preceding = await tx.fetch_one(
                "SELECT 1 FROM client_submissions h JOIN client_submissions c ON c.rowid>h.rowid "
                "WHERE h.session_id=? AND h.request_id=? AND c.session_id=? "
                "AND json_extract(c.payload,'$.work_id')=? AND json_extract(c.payload,'$.delivery_id') IS NULL",
                (sid, new["request_id"], delegation["delegation_id"], delegation["work_id"]),
            )
            assert preceding == (1,)
            await tx.execute("UPDATE client_submissions SET payload=json_remove(payload,'$.delegation_admissions') "
                             "WHERE session_id=? AND request_id=?", (sid, old["request_id"]))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id IN (?,?)",
                             (sid, new["request_id"], renewed[-1]["request_id"]))
    wire_start = len(_wire(work))
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is (not observed_new_round)
        assert [event["mcp"] for event in _wire(work)[wire_start:] if event.get("mcp") and event["accepted"]] == (
            ["current tool"] if observed_new_round else [])
        assert await db.get_session_resume_id(sid) == installed
