"""ACP cold resume and saved exit, tool and effect evidence."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from websockets.asyncio.client import connect

from server.database import Database
from server.db.schema import CURRENT_VERSION
from server.delegations import DelegationManager
from server.harness import antigravity_acp
from server.harness.antigravity_resume import AcpResumeInputProof
from server.mcp_servers.connectors import _shared as connector_resources
from server.routers import delegations
from server.sessions import SessionManager
from server.storage_verification import verify_main
from server.submission_models import AcpNativeInputEvidence
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _conversation,
    _events,
    _send,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


async def test_mcp_on_resume_verifies_call_and_receipt_before_publishing_current_effect(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        frames = await _turn(address, sid, "tools", "fixture tools")
        assert frames[-1]["content"]["status"] == "success", frames
        calls = [frame for frame in _wire(work) if "mcp" in frame]
        assert [(call["mcp"], call["accepted"]) for call in calls] == [
            ("old missing token", False), ("old token", False), ("current tool", True),
        ]
        tasks = await db.list_bg_tasks_for_session(sid)
        task, = tasks
        assert task["description"] == "current tool"
        results = [frame for frame in frames if frame["type"] == "tool_result"]
        assert len(results) == 3
        receipts = [frame["runtime_metadata"]["receipt"] for frame in results if frame["runtime_metadata"]["receipt"]]
        assert len(receipts) == 1 and receipts[0]["task_id"] == task["id"]
        assert all(frame["runtime_metadata"]["native"] is None for frame in results)


@pytest.mark.parametrize("reason", [
    "refusal", "max_tokens", "confirmed stop", "legacy stop", "missing response stop", "contradictory stop",
])
async def test_cold_resume_restores_mcp_after_a_settled_abnormal_turn(acp_installation, reason):
    boot, db, work, agent_id = acp_installation
    restricted = reason in {"missing response stop", "contradictory stop"}
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        if reason.endswith(" stop"):
            async with connect(address) as socket:
                await _send(socket, sid, "original", "fixture wait for resume assessment stop")
                prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
                await _stop(socket, sid, prefix)
                frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "interrupted"
            original = await db.get_client_submission(sid, "original")
            assert original["native_inputs"][0]["state"] == original["delivery_state"] == "unknown"
            saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
            assert saved["tool_input"]["acp_resume_exit"]["stop_reason"] == "cancelled"
            if reason != "confirmed stop":
                update = "json_remove(native_inputs,'$[0].stop_reason','$[0].response_error_code','$[0].write_order')"
                if reason == "contradictory stop":
                    update = f"json_set({update},'$[0].response_error_code',-32603)"
                async with db.transaction(write=True) as tx:
                    await tx.execute(f"UPDATE client_submissions SET native_inputs={update} WHERE session_id=? AND client_id='original'",
                                     (sid,))
                    if reason == "legacy stop":
                        await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit.owner_session_id') "
                                         "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
                    if reason == "legacy stop":
                        assert verify_main(source) == CURRENT_VERSION
                    else:
                        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
                            verify_main(source)
                assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
                assert assessment.risk == ("input_unconfirmed" if restricted else None)
        else:
            outcome = (await _turn(address, sid, "original", f"fixture answer {reason}"))[-1]["content"]
            assert outcome["status"] == "failed" and outcome["native_stop_reason"] == reason

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture tools")
        calls = [(frame["mcp"], frame["accepted"]) for frame in _wire(work) if "mcp" in frame]
        if restricted:
            assert any(event.get("code") == "resume_tools_restricted" for event in frames)
            assert all(not accepted for _, accepted in calls)
            return
        assert calls == [("old missing token", False), ("old token", False), ("current tool", True)]
        assert frames[-1]["content"]["status"] == "success"
        task, = await db.list_bg_tasks_for_session(sid)
        assert task["description"] == "current tool"


@pytest.mark.parametrize("history", ["default opening kind", "many exits", "many steer groups", "many previous steer groups"])
async def test_cold_resume_reads_clean_openings_within_its_budget(acp_installation, history):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "original", "fixture answer refusal"))[-1]
        request = terminal["request_id"]
        async with db.transaction(write=True) as tx:
            if history == "default opening kind":
                await tx.execute("UPDATE client_submissions SET native_inputs=json_remove(native_inputs,'$[0].kind') "
                                 "WHERE session_id=? AND request_id=?", (sid, request))
            else:
                grouped = history.endswith("steer groups")
                count = 144 if history == "many previous steer groups" else 24 if grouped else 2400
                await tx.execute("""
                    WITH RECURSIVE numbers(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<?)
                    INSERT INTO client_submissions (
                        session_id,client_id,payload_sha256,request_id,receipt,payload,
                        execution_state,execution_owner,delivery_state,native_inputs
                    )
                    SELECT session_id,'fixture-'||n,payload_sha256,'fixture-'||n,receipt,payload,
                        execution_state,'fixture-'||n,delivery_state,
                        json_set(native_inputs,'$[0].input_id','fixture-'||n,'$[0].attempt_id','attempt-'||n,
                                 '$[0].rpc_id','rpc-'||n,'$[0].connection_generation','connection-'||n)
                    FROM client_submissions CROSS JOIN numbers WHERE session_id=? AND request_id=?
                """, (count, sid, request))
                await tx.execute("""
                    WITH RECURSIVE numbers(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<?)
                    INSERT INTO messages (session_id,seq,role,type,content,created_at,tool_input,terminal_request_id)
                    SELECT session_id,seq+n,role,type,json_set(content,'$.request_id','fixture-'||n),created_at,
                        json_set(tool_input,'$.attempt_context.request_id','fixture-'||n,
                                 '$.attempt_context.attempt_id','attempt-'||n,
                                 '$.acp_resume_exit.rpc_id','rpc-'||n,
                                 '$.acp_resume_exit.connection_generation','connection-'||n),'fixture-'||n
                    FROM messages CROSS JOIN numbers WHERE session_id=? AND terminal_request_id=?
                """, (count, sid, request))
                if grouped:
                    await tx.execute("""
                        WITH RECURSIVE numbers(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM numbers WHERE n<255),
                        steers AS (
                            SELECT session_id,payload_sha256,payload,request_id AS owner,request_id||'-steer-'||n AS input,
                                json_extract(native_inputs,'$[0]') AS opening,n AS position
                            FROM client_submissions CROSS JOIN numbers WHERE session_id=? AND request_id GLOB 'fixture-*'
                        )
                        INSERT INTO client_submissions (
                            session_id,client_id,payload_sha256,request_id,receipt,payload,
                            execution_state,execution_owner,delivery_state,native_inputs
                        )
                        SELECT session_id,input,payload_sha256,input,'{"accepted":true,"disposition":"steered"}',payload,
                            'withdrawn',owner,'none',json_array(json_set(opening,'$.input_id',input,'$.owner_request_id',owner,
                                '$.kind','steer','$.state','rejected','$.rpc_id','rpc-'||input,'$.response_error_code',-32601,
                                '$.write_order',position,'$.stop_reason',NULL,'$.acceptance_source',NULL))
                        FROM steers
                    """, (sid,))
                    await tx.execute("""
                        WITH writes AS (
                            SELECT execution_owner,
                                json_group_object(request_id,json_extract(native_inputs,'$[0].write_order')) AS items
                            FROM client_submissions
                            WHERE session_id=? AND request_id<>execution_owner AND execution_owner GLOB 'fixture-*'
                            GROUP BY execution_owner
                        )
                        UPDATE messages AS m
                        SET tool_input=json_set(m.tool_input,'$.acp_resume_exit.steer_writes',json(writes.items))
                        FROM writes
                        WHERE m.session_id=? AND m.terminal_request_id=writes.execution_owner
                    """, (sid, sid))
                if history == "many previous steer groups":
                    await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].thread_id','prior-history') "
                                     "WHERE session_id=? AND request_id GLOB 'fixture-*'", (sid,))
                    await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_resume_exit.root_session_id','prior-history') "
                                     "WHERE session_id=? AND terminal_request_id GLOB 'fixture-*'", (sid,))
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
        assert verify_main(source) == CURRENT_VERSION
    assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert not any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert [frame["mcp"] for frame in _wire(work) if frame.get("mcp") and frame["accepted"]] == ["current tool"]


async def test_cold_resume_preserves_unobserved_domain_effect_and_denies_original_token(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "refusal", "fixture refusal after unobserved tool")
        assert frames[-1]["content"]["native_stop_reason"] == "refusal"
        assert not [frame for frame in frames if frame["type"] == "tool_result"]
        task, = await db.list_bg_tasks_for_session(sid)
        assert task["description"] == "committed without ACP observation"

    async with boot() as (client, address):
        frames = await _turn(address, sid, "next", "fixture old tools")
        calls = [(frame["mcp"], frame["accepted"]) for frame in _wire(work) if "mcp" in frame]
        assert calls == [("committed without ACP observation", True), ("old missing token", False),
                         ("old token", False), ("original issued token", False)]
        assert frames[-1]["content"]["status"] == "success"
        notice, = [frame["message"] for frame in frames if frame.get("code") == "resume_tools_restricted"]
        assert "may have unresolved effects" in notice and "same working directory" in notice
        assert [frame["resume_notice"] for frame in _wire(work) if "resume_notice" in frame] == [notice]
        assert [row["id"] for row in await db.list_bg_tasks_for_session(sid)] == [task["id"]]
        created = await client.post(f"/api/agents/{agent_id}/sessions", json={
            "backend": BACKEND, "working_dir": str(work.resolve()),
        })
        assert created.status_code == 201, created.text
        fresh = created.json()
        assert fresh["id"] != sid and fresh["claude_session_id"] is None and fresh["working_dir"] == str(work.resolve())
        followup = await _turn(address, fresh["id"], "fresh-tools", "fixture tools")
        assert followup[-1]["content"]["status"] == "success"
        assert not any(frame.get("code") == "resume_tools_restricted" for frame in followup)
        assert [row["description"] for row in await db.list_bg_tasks_for_session(fresh["id"])] == ["current tool"]


@pytest.mark.parametrize(("suffix", "restricted"), [
    ("rejected background task", False), ("unnamed command", True),
    ("unnamed command update", True), ("uncertain connector write", True),
    ("invalid delegation arguments", False),
])
async def test_cold_resume_uses_domain_effect_evidence(acp_installation, monkeypatch, suffix, restricted):
    boot, db, work, agent_id = acp_installation
    writes = []
    if suffix == "uncertain connector write":
        agent = await db.get_agent(agent_id)
        await db.save_connector_installation(
            installation_id="fixture-github", kind="github", label="Fixture GitHub", auth_type="oauth",
            external_account_id="1", secret_encrypted="fixture secret", created_at=datetime.now(UTC).isoformat(),
            user_id=agent["user_id"], enable_by_default=True,
        )
        await db.set_owned_agent_connector(agent_id, "fixture-github", True, agent["user_id"])

        def provider(request):
            writes.append((request.method, str(request.url)))
            return httpx.Response(503, headers={"Retry-After": "0"})

        def token_info(context):
            assert context.installation_id == "fixture-github"
            return {"access_token": "fixture-provider-token", "grant_stamp": "fixture-grant"}

        def provider_client(**kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(provider), **kwargs)

        monkeypatch.setattr(connector_resources.ConnectorContext, "token_info", token_info)
        monkeypatch.setattr(connector_resources, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": provider_client})))

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        outcome = (await _turn(address, sid, "refusal", f"fixture refusal after {suffix}"))[-1]["content"]
        assert outcome["native_stop_reason"] == "refusal"
        assert not await db.list_bg_tasks_for_session(sid)
        if suffix == "invalid delegation arguments":
            assert not (await client.get(f"/api/sessions/{sid}/delegations")).json()
            invalid, = [event for event in _wire(work) if event.get("mcp") == "missing delegation request"]
            assert invalid["accepted"] is False
        if suffix == "uncertain connector write":
            assert writes == [("POST", "https://api.github.com/repos/owner/project/issues")]

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is restricted
        assert [row["description"] for row in await db.list_bg_tasks_for_session(sid)] == (
            [] if restricted else ["current tool"]
        )


@pytest.mark.parametrize("unknown", [True, False])
async def test_cold_resume_uses_delegation_follow_up_disposition(acp_installation, monkeypatch, unknown):
    boot, db, work, agent_id = acp_installation
    original_submit = SessionManager.start_message
    original_observe = DelegationManager._observe_child_input
    attempts = []

    async def lose_ack(manager, session_id, prompt, **kwargs):
        if "Fixture second round" in prompt:
            raise OSError("child admission response was lost")
        return await original_submit(manager, session_id, prompt, **kwargs)

    async def check_admission(manager, rec, child, request_id):
        if rec.request == "Fixture second round" and not attempts:
            saved, = await db.load_delegation_states()
            assert json.loads(saved["delegation_state"])["work_id"] == rec.work_id
            attempts.append(rec.work_id)
            if unknown:
                raise ValueError("child admission remains unknown")
        return await original_observe(manager, rec, child, request_id)

    monkeypatch.setattr(SessionManager, "start_message", lose_ack)
    monkeypatch.setattr(DelegationManager, "_observe_child_input", check_admission)
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "seed-delegation", "fixture delegation")
        async with asyncio.timeout(10):
            while True:
                previous, = (await client.get(f"/api/sessions/{sid}/delegations")).json()
                if previous["terminal_disposition"] is not None:
                    break
                await asyncio.sleep(.01)
        await managers[0].await_session_execution(sid)
        (work / "previous-delegation").write_text(previous["delegation_id"])
        try:
            frames = await _turn(address, sid, "follow-up", "fixture refusal after delegation follow-up", match_request=True)
            assert frames[-1]["content"]["native_stop_reason"] == "refusal"
            assert attempts and attempts[0] != previous["work_id"]
            message, = [frame["output"] for frame in frames if frame["type"] == "tool_result"]
            current = delegations.delegation_manager.get_delegation(previous["delegation_id"])
            assert current is not None
        finally:
            if unknown and attempts:
                # The original command retains recovery authority through the
                # parent's terminal. Join it before closing the test service.
                await delegations.delegation_manager.retire_session(sid)
        if unknown:
            assert current.work_id == attempts[0] and current.state == "running"
            assert "is unconfirmed" in message
        else:
            assert current.work_id == previous["work_id"]
            assert "Cannot continue" in message

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools" if unknown else "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is unknown
        assert [row["description"] for row in await db.list_bg_tasks_for_session(sid)] == (
            [] if unknown else ["current tool"]
        )


async def test_human_continues_while_the_unknown_original_and_dispatch_pause_stay_in_place(acp_installation):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "A", "fixture steering stop-missing")
        prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
        queued = await manager.start_message(sid, "Deferred background return", source="bg", delivery_id="bg:fixture-B")
        await _stop(socket, sid, prefix)
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "interrupted"
        original = await db.get_client_submission(sid, "A")
        assert original["native_inputs"][0]["state"] == original["delivery_state"] == "unknown"

        frames = await _turn(address, sid, "C", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success"
        assessment, = [event["message"] for event in frames if event.get("code") == "resume_tools_restricted"]
        assert "delivery is unconfirmed" in assessment
        assert [event["resume_notice"] for event in _wire(work) if "resume_notice" in event] == [assessment]
        assert [event["prompt"] for event in _wire(work) if "prompt" in event] == [
            "fixture steering stop-missing", "fixture old tools",
        ]
        assert not [event for event in _wire(work) if event.get("mcp") and event["accepted"]]
        dispatch = manager.dispatch_snapshot(sid)
        assert dispatch["paused"] and [item["request_id"] for item in dispatch["items"]] == [queued.request_id]
        assert await db.get_client_submission(sid, "A") == original


@pytest.mark.parametrize("with_unknown_input", [False, True])
async def test_saved_compact_return_resolves_only_its_own_resume_risk(acp_installation, with_unknown_input):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "first", "fixture executor RPC error" if with_unknown_input else "Hello")

    request, attempt, connection, rpc = "saved-compact", "compact-attempt", "compact-connection", "compact-rpc"
    await db.admit_client_submission(sid, request, "digest", request, payload={
        "operation": {"kind": "compact"},
    }, receipt={"accepted": True})
    assert await db.claim_client_submission(sid, request, request, "fixture-owner")
    evidence = AcpNativeInputEvidence(
        attempt_id=attempt, input_id=request, kind="compact", connection_generation=connection, thread_id=NATIVE_SESSION,
    )
    identity = {"execution_identity": (request, attempt)}
    await db.record_native_input(sid, request, evidence, **identity)
    await db.record_native_input(sid, request, evidence.model_copy(update={"rpc_id": rpc, "state": "unknown"}), **identity)
    await db.record_native_input(sid, request, evidence.model_copy(update={
        "rpc_id": rpc, "state": "accepted", "acceptance_source": "prompt_response", "stop_reason": "end_turn",
    }), **identity)
    await db.record_terminal(
        session_id=sid, request_id=request, attempt_id=attempt, seq=await db.next_message_sequence(sid),
        role="system", type="result", is_error=True, created_at=datetime.now(UTC).isoformat(),
        content={"kind": "outcome", "request_id": request, "operation": "compact", "status": "failed",
                 "code": "compact_unconfirmed", "recording_integrity": "complete",
                 "compact": {"effect": "unknown", "connection_generation": connection, "thread_id": NATIVE_SESSION}},
        tool_input={"attempt_context": {"request_id": request, "attempt_id": attempt}, "acp_resume_exit": {
            "version": 1, "root_session_id": NATIVE_SESSION, "connection_generation": connection, "rpc_id": rpc,
            "stop_reason": "end_turn", "observations_complete": True, "host_dispatched": False, "effects_settled": True,
        }},
    )

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools" if with_unknown_input else "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        notices = [event for event in frames if event.get("code") == "resume_tools_restricted"]
        assert bool(notices) is with_unknown_input
        calls = [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]]
        assert calls == ([] if with_unknown_input else ["current tool"])


@pytest.mark.parametrize("damage", ["missing", "conflicting stop reason", "source RPC", "source root",
                                     "invalid status", "missing terminal key", "wrong type", "wrong role"])
async def test_cold_resume_requires_exit_proof_for_a_saved_refusal(acp_installation, damage):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "refusal", "fixture answer refusal"))[-1]
        assert terminal["content"]["native_stop_reason"] == "refusal"
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        assert saved["tool_input"]["acp_resume_exit"]["effects_settled"]
    # Reopen the saved terminal shape available before exit was recorded.
    async with db.transaction(write=True) as tx:
        if damage == "missing":
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        elif damage == "conflicting stop reason":
            await tx.execute("UPDATE messages SET content=json_set(content,'$.native_stop_reason','max_tokens') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        elif damage == "source RPC":
            await tx.execute("UPDATE messages SET runtime_metadata=json_set(runtime_metadata,'$.record.source.input_group_id','wrong') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        elif damage == "source root":
            await tx.execute("UPDATE messages SET runtime_metadata=json_set(runtime_metadata,"
                             "'$.record.source.session_id','wrong','$.record.source.root_session_id','wrong') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        else:
            value = {"invalid status": "content=json_set(content,'$.status','invented')",
                     "missing terminal key": "terminal_request_id=NULL", "wrong type": "type='text'",
                     "wrong role": "role='assistant'"}[damage]
            await tx.execute(f"UPDATE messages SET runtime_metadata=NULL,{value} "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))

    async with boot() as (client, address):
        history = await client.get(f"/api/sessions/{sid}?view=browser")
        assert history.status_code == 200, history.text
        frames = await _turn(address, sid, "next", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success"
        message, = [event["message"] for event in frames if event.get("code") == "resume_tools_restricted"]
        reason = "delivery is unconfirmed" if damage == "missing terminal key" else "end of an earlier execution"
        assert reason in message
        assert all(not event["accepted"] for event in _wire(work) if "mcp" in event)


async def test_acp_resume_exit_round_trips_through_transcript_and_backup(acp_installation, tmp_path):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "refusal", "fixture answer refusal"))[-1]
        original = await db.get_client_submission(sid, "refusal")
        assert "acp_resume_exit" not in terminal["tool_input"]
        original_terminal = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        exit_evidence = original_terminal["tool_input"]["acp_resume_exit"]
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        saved = next(row for row in rows if row["type"] == "result")
        assert saved["tool_input"]["acp_resume_exit"] == exit_evidence

        transfer = {"name": "Copied exit", "working_dir": str(work), "backend": BACKEND,
                    "agent_id": agent_id, "typed_transcript": True, "messages": rows}
        versioned = await client.post("/api/sessions/import", json=transfer)
        assert versioned.status_code == 201, versioned.text
        record = saved["runtime_metadata"]["record"]
        conflicting = {**saved, "runtime_metadata": {**saved["runtime_metadata"], "record": {
            **record, "source": {**record["source"], "input_group_id": "wrong"},
        }}}
        conflict = {**transfer, "messages": [row if row is not saved else conflicting for row in rows]}
        response = await client.post("/api/sessions/import", json=conflict)
        assert response.status_code == 400 and response.json()["detail"] == "invalid_runtime_record"

        # A stopped or maintenance terminal can carry exit proof independently
        # of a versioned answer. Exercise that typed import path too.
        saved["runtime_metadata"] = None
        saved["content"].pop("final_answer", None)
        response = await client.post("/api/sessions/import", json=transfer)
        assert response.status_code == 201, response.text
        copy = response.json()["id"]
        copied = next(row for row in await db.load_messages(copy) if row["type"] == "result")
        assert copied["tool_input"]["acp_resume_exit"] == exit_evidence
        assert await db.get_client_submission(copy, "refusal") is None
        untyped = await client.post("/api/sessions/import", json={**transfer, "typed_transcript": False})
        assert untyped.status_code == 400 and untyped.json()["detail"] == "versioned_history_requires_typed_transcript"

        for key, value in [("version", 99), ("stop_reason", "max_tokens")]:
            saved["tool_input"]["acp_resume_exit"] = {**exit_evidence, key: value}
            response = await client.post("/api/sessions/import", json=transfer)
            assert response.status_code == 400 and response.json()["detail"] == "invalid_runtime_record"
        saved["tool_input"]["acp_resume_exit"] = exit_evidence
        for damage, error in [
            ({"terminal_request_id": None}, "invalid_runtime_record"),
            ({"role": "assistant"}, "invalid_transcript_terminal"),
            ({"type": "text"}, "invalid_transcript_terminal"),
            ({"content": {**saved["content"], "status": "invented"}}, "invalid_runtime_record"),
            ({"content": {key: value for key, value in saved["content"].items() if key != "status"}}, "invalid_runtime_record"),
        ]:
            transfer["messages"] = [row if row is not saved else {**saved, **damage} for row in rows]
            response = await client.post("/api/sessions/import", json=transfer)
            assert response.status_code == 400 and response.json()["detail"] == error, damage

    restore_path = tmp_path / "restored-main.sqlite"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(restore_path)) as target:
        source.backup(target)
        assert verify_main(target) == CURRENT_VERSION
        target.execute("UPDATE messages SET runtime_metadata=json_set(runtime_metadata,'$.record.source.input_group_id','wrong') "
                       "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
            verify_main(target)
        target.rollback()
        target.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_resume_exit.rpc_id','wrong-rpc') "
                       "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
            verify_main(target)
        target.rollback()
        for damage in ["terminal_request_id=NULL", "role='assistant'", "type='text'",
                       "content=json_set(content,'$.status','invented')", "content=json_remove(content,'$.status')"]:
            target.execute(f"UPDATE messages SET {damage} WHERE session_id=? AND terminal_request_id=?",
                           (copy, terminal["request_id"]))
            with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
                verify_main(target)
            target.rollback()
    restored = Database(str(restore_path))
    await restored.initialize()
    try:
        assert await restored.get_client_submission(sid, "refusal") == original
        restored_terminal = next(row for row in await restored.load_messages(sid) if row["type"] == "result")
        assert restored_terminal["tool_input"]["acp_resume_exit"] == exit_evidence
        async with boot(database=restored) as (_, address):
            frames = await _turn(address, sid, "next", "fixture tools")
            assert frames[-1]["content"]["status"] == "success"
            assert [task["description"] for task in await restored.list_bg_tasks_for_session(sid)] == ["current tool"]
    finally:
        await restored.close()


async def test_acp_exit_field_name_is_also_a_valid_tool_argument(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "same-key", "fixture same-named exit tool argument")
        assert frames[-1]["content"]["status"] == "success"
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        copied = await client.post("/api/sessions/import", json={
            "name": "Copied tool", "working_dir": str(work), "backend": BACKEND, "agent_id": agent_id,
            "typed_transcript": True, "messages": exported.json()["messages"],
        })
        assert copied.status_code == 201, copied.text
        for session_id in (sid, copied.json()["id"]):
            tool, = [row for row in await db.load_messages(session_id) if row["type"] == "tool_use"]
            assert tool["tool_input"]["acp_resume_exit"] == "ordinary argument"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("extension", [
    {"acp_resume_exit": {"version": 1, "description": "Ordinary extension"}},
    {"acp_resume_exit": {"version": "application-v2", "root_session_id": None, "rpc_id": None, "connection_generation": None},
     "attempt_context": {"request_id": None, "attempt_id": None}},
])
async def test_unbound_result_keeps_ordinary_exit_named_extension(acp_installation, extension):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        request = {"name": "Ordinary result", "working_dir": str(work), "backend": BACKEND, "agent_id": agent_id,
                   "messages": [{"role": "system", "type": "result", "content": {"status": "success"}, "tool_input": extension}]}
        response = await client.post("/api/sessions/import", json=request)
        assert response.status_code == 201, response.text
        sid = response.json()["id"]
        row, = await db.load_messages(sid, include_terminal_identity=True)
        assert row["tool_input"] == extension and row["terminal_request_id"] is None
        export = await client.get(f"/api/sessions/{sid}/message-export")
        assert export.status_code == 200, export.text
        imported = await client.post("/api/sessions/import", json={**request, "messages": export.json()["messages"],
                                                                    "typed_transcript": True})
        assert imported.status_code == 201, imported.text
        copied, = await db.load_messages(imported.json()["id"], include_terminal_identity=True)
        assert copied["tool_input"] == extension and copied["terminal_request_id"] is None
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("duplicate", ["proof", "version", "context"])
async def test_backup_detects_exit_declaration_before_duplicate_keys_collapse(acp_installation, duplicate):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        response = await client.post("/api/sessions/import", json={
            "name": "Ordinary result", "working_dir": str(work), "backend": BACKEND, "agent_id": agent_id,
            "messages": [{"role": "system", "type": "result", "content": {"status": "success"}}],
        })
        assert response.status_code == 201, response.text
        sid = response.json()["id"]
        context = json.dumps({"request_id": "original", "attempt_id": "attempt"})
        identity = json.dumps({"root_session_id": NATIVE_SESSION, "rpc_id": "request-rpc",
                               "connection_generation": "generation"})
        proof = f'{{"version":1,{identity[1:]}'
        if duplicate == "version":
            proof = f'{{"version":1,"version":"ordinary-app-extension",{identity[1:]}'
        raw = f'{{"attempt_context":{context},"acp_resume_exit":{proof}'
        if duplicate == "proof":
            raw += ',"acp_resume_exit":"ordinary"'
        if duplicate == "context":
            raw += ',"attempt_context":null'
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=?", (raw + "}", sid))
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader, pytest.raises(RuntimeError):
            verify_main(reader)


@pytest.mark.parametrize(("suffix", "source_conflict", "risk"), [
    ("without disposition", False, True), ("with late exit", False, False), ("with late exit", True, True),
])
async def test_legacy_acp_end_turn_checks_saved_command_disposition(acp_installation, suffix, source_conflict, risk):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "legacy-command", f"fixture command status {suffix}")
        cards = [frame["runtime_metadata"]["record"]["observation"] for frame in frames if frame["type"] == "subagent"]
        assert cards[-1]["observation_status"] == "closed"
        assert cards[-1].get("exit_code") == (7 if suffix == "with late exit" else None)
        terminal = frames[-1]
        assert terminal["content"]["native_stop_reason"] == "end_turn"
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
            if source_conflict:
                await tx.execute("UPDATE messages SET runtime_metadata=json_set(runtime_metadata,"
                                 "'$.record.source.input_group_id','wrong') WHERE session_id=? AND terminal_request_id=?",
                                 (sid, terminal["request_id"]))
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools" if risk else "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is risk
        calls = [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]]
        assert calls == ([] if risk else ["current tool"])


@pytest.mark.parametrize("opening", ["command", "snapshot"])
async def test_legacy_acp_end_turn_preserves_a_command_without_a_card(acp_installation, opening):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "legacy-unbound-command", f"fixture earlier {opening} update")
        assert frames[-1]["content"]["native_stop_reason"] == "end_turn"
        cards = [event["runtime_metadata"]["record"]["observation"] for event in frames if event["type"] == "subagent"]
        assert len([card for card in cards if card["observation_status"] == "closed"]) == 1
        assert cards[-1]["exit_code"] == 7
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert not any(event.get("mcp") and event["accepted"] for event in _wire(work))


@pytest.mark.parametrize(("prompt", "legacy", "restricted"), [
    ("unfinished edit", True, True), ("finished edit", True, False),
    ("renamed command", True, True), ("renamed command", False, True),
    ("renamed command exit lookalike", True, True), ("renamed command exit lookalike", False, True),
    ("child command without a work segment or exit", True, True), ("child command without a work segment or exit", False, True),
    ("command card with borrowed exit", True, True), ("command card with borrowed exit", False, True),
    ("command query changed target", True, True), ("command query changed target", False, True),
    ("command query kept target", True, False), ("command query kept target", False, False),
    ("command query left original target", True, True), ("command query left original target", False, True),
    ("command query left independently settled target", True, False),
    ("command query left independently settled target", False, False),
    ("command without work segment changes ID", True, True), ("command without work segment changes ID", False, True),
    ("command without work segment keeps ID", True, False), ("command without work segment keeps ID", False, False),
])
async def test_acp_resume_uses_original_tool_settlement(acp_installation, monkeypatch, prompt, legacy, restricted):
    if "segment" in prompt:
        monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "original", f"fixture {prompt}")
        assert frames[-1]["content"]["status"] == "success"
        if legacy:
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                                 "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools" if restricted else "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is restricted
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == (
            [] if restricted else ["current tool"])


@pytest.mark.parametrize("observed", [True, False])
async def test_legacy_acp_resume_checks_background_receipt(acp_installation, observed):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture background with observation" if observed else "fixture background without observation"
        frames = await _turn(address, sid, "original", prompt)
        assert frames[-1]["content"]["native_stop_reason"] == "end_turn"
        task, = await db.list_bg_tasks_for_session(sid)
        assert task["description"] == "original background"
        assert any((event.get("runtime_metadata") or {}).get("receipt") for event in frames) is observed
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, frames[-1]["request_id"]))
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture tools" if observed else "fixture old tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is (not observed)
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == (
            ["original background", "current tool"] if observed else ["original background"])


@pytest.mark.parametrize("missing", ["input evidence", "submission"])
async def test_acp_resume_preserves_unsettled_effects_after_losing_opening(acp_installation, missing):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "original", "fixture background without observation")
        request = frames[-1]["request_id"]
        original = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        exit_evidence = original["tool_input"]["acp_resume_exit"]
        assert exit_evidence["host_dispatched"] and not exit_evidence["effects_settled"]
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "effects_unconfirmed"
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        copy = await client.post("/api/sessions/import", json={
            "name": "Historical copy with the same native history", "working_dir": str(work), "backend": BACKEND,
            "agent_id": agent_id, "claude_session_id": exit_evidence["root_session_id"], "typed_transcript": True,
            "messages": exported.json()["messages"],
        })
        assert copy.status_code == 201, copy.text
        assert (await db.read_resume_facts(copy.json()["id"], proof=AcpResumeInputProof())).risk == "input_unconfirmed"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
            source.backup(backup)
            assert verify_main(backup) == CURRENT_VERSION
        async with db.transaction(write=True) as tx:
            # The single-input contract predates ownership on the exit itself.
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit.owner_session_id') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, request))
            statement = "DELETE FROM client_submissions" if missing == "submission" else "UPDATE client_submissions SET native_inputs='[]'"
            await tx.execute(statement + " WHERE session_id=? AND request_id=?", (sid, request))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
            verify_main(backup)
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert [event["mcp"] for event in _wire(work) if event.get("mcp") and event["accepted"]] == ["original background"]
