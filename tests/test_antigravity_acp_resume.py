"""ACP cold resume and saved exit, tool and effect evidence."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException, Response
from websockets.asyncio.client import connect

from server.config import settings
from server.database import Database
from server.db.schema import CURRENT_VERSION
from server.delegations import DelegationError, DelegationManager
from server.harness import RunConfig, antigravity_acp, get_harness
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.run import HarnessRun
from server.mcp_servers.connectors import _shared as connector_resources
from server.portability import export_account, import_account
from server.routers import delegations
from server.runtime_record_reads import RuntimeRecordError, inspect_runtime_terminal
from server.sessions import SessionManager
from server.storage_verification import verify_main, verify_storage
from server.submission_models import AcpNativeInputEvidence
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _attempt_metrics,
    _conversation,
    _events,
    _send,
    _steer,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


@pytest.mark.parametrize("acp_installation", ["portable"], indirect=True)
@pytest.mark.parametrize("original", [
    "covered", "config-aba", "config-duplicate", "protocol-gap", "middle-error", "missing-coverage", "missing-member-contract",
    "missing-exit", "missing-group-and-exit", "missing-submissions", "protocol-gap-missing-submissions",
    "duplicate-contract", "duplicate-opening", "unknown-recipe", "old-release", "new-recipe-old-coverage",
    "old-recipe-new-coverage", "mixed-member",
])
async def test_cold_resume_uses_the_original_steer_contract(
    acp_installation, monkeypatch, _hermetic_execution_boundary, original,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            mode = original.removesuffix("-missing-submissions")
            if mode not in {"config-aba", "config-duplicate", "protocol-gap", "middle-error"}:
                mode = "config-echo" if original == "covered" else "after-tool"
            await _send(socket, sid, "original", f"fixture steering group-answer-{mode}")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            await _steer(managers[0], sid, "middle", "First correction")
            await _steer(managers[0], sid, "tail", "Second correction")
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        request = frames[-1]["request_id"]
        row, = [row for row in await db.load_messages(sid) if row["type"] == "result"]
        group = row["tool_input"]["acp_input_group"]
        assert (group["agent_name"], group["agent_version"]) == ("controlled-agy", "1.5.28")
        assert group["contract"] == {"protocol": "acp-v1", "recipe": "agy-configuration-v2"}
        assert group["coverage"] == ("configuration_covered" if mode in {"after-tool", "config-echo"} else "invalidated")
        if original == "protocol-gap":
            assert "acp_input_group" not in (frames[-1].get("tool_input") or {})
            session = f"/api/sessions/{sid}"
            for suffix, params in (("", {}), ("/messages", {"before_seq": row["seq"] + 1}),
                                   (f"/messages/{row['seq']}", {})):
                response = await client.get(session + suffix, params={"view": "browser", **params})
                assert response.is_success, response.text
                body = response.json()
                result = body if "messages" not in body else next(message for message in body["messages"]
                                                                  if message["seq"] == row["seq"])
                assert "acp_input_group" not in (result.get("tool_input") or {})
            exported = await client.get(f"{session}/message-export")
            assert exported.is_success, exported.text
            messages = exported.json()["messages"]
            result = next(message for message in messages if message["seq"] == row["seq"])
            assert result["tool_input"]["acp_input_group"] == group
            result["tool_input"] = {"attempt_context": result["tool_input"]["attempt_context"], "acp_input_group": group}
            result["runtime_metadata"] = None
            result["content"].pop("final_answer", None)
            imported = await client.post("/api/sessions/import", json={
                "backend": BACKEND, "agent_id": agent_id, "working_dir": str(work),
                "typed_transcript": True, "messages": messages,
            })
            assert imported.is_success, imported.text
            copied = imported.json()["id"]
            tool_context = await client.get(f"/api/sessions/{copied}/messages/{row['seq']}/tool-context")
            assert tool_context.is_success, tool_context.text
            assert "acp_input_group" not in (tool_context.json()["message"].get("tool_input") or {})
            snapshot = await db.snapshot_fork_messages(copied, row["seq"])
            assert snapshot.messages[-1]["tool_input"]["acp_input_group"] == group
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_input_group.coverage') "
                                 "WHERE session_id=? AND terminal_request_id=?", (copied, request))
            try:
                with pytest.raises(RuntimeRecordError):
                    await db.snapshot_fork_messages(copied, row["seq"])
            finally:
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_input_group.coverage',?) "
                                     "WHERE session_id=? AND terminal_request_id=?", (group["coverage"], copied, request))
            with (closing(sqlite3.connect(work.parent / "product.sqlite")) as source,
                  closing(sqlite3.connect(":memory:")) as copy):
                source.backup(copy)
                copy.execute("DELETE FROM client_submissions WHERE session_id=?", (sid,))
                copy.execute("UPDATE messages SET runtime_metadata=NULL, tool_input=json_set("
                             "json_remove(tool_input,'$.acp_group_opening'),'$.acp_input_group.owner_session_id','another-session') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, request))
                with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
                    verify_main(copy)
        elif original == "covered":
            exported = await client.get(f"/api/sessions/{sid}/message-export")
            assert exported.is_success, exported.text
            messages = exported.json()["messages"]
            import_fields = {"backend": BACKEND, "agent_id": agent_id, "working_dir": str(work),
                             "typed_transcript": True, "messages": messages}
            imported = await client.post("/api/sessions/import", json=import_fields)
            assert imported.is_success, imported.text
            result = next(message for message in messages if message["type"] == "result")
            result["runtime_metadata"] = None
            result["content"]["final_answer"] = None
            del result["tool_input"]["acp_answer_group"]
            stripped = await client.post("/api/sessions/import", json=import_fields)
            assert stripped.is_success, stripped.text
            result["tool_input"]["acp_input_group"]["rpc_id"] = "competing-opening-rpc"
            inconsistent = await client.post("/api/sessions/import", json=import_fields)
            assert inconsistent.status_code == 400 and inconsistent.json()["detail"] == "invalid_runtime_record"

    mutations = {
        "mixed-member": ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,"
                         "'$[0].steer_contract.recipe','agy-negotiated-v1') WHERE session_id=? AND client_id='middle'",
                         (sid,)),
        "missing-coverage": ("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_input_group.coverage') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, request)),
        "missing-member-contract": ("UPDATE client_submissions SET native_inputs=json_remove(native_inputs,'$[0].steer_contract') "
                                    "WHERE session_id=? AND client_id='middle'", (sid,)),
        "missing-exit": ("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                         "WHERE session_id=? AND terminal_request_id=?", (sid, request)),
        "missing-group-and-exit": ("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit','$.acp_input_group') "
                                   "WHERE session_id=? AND terminal_request_id=?", (sid, request)),
        "missing-submissions": ("DELETE FROM client_submissions WHERE session_id=?", (sid,)),
        "protocol-gap-missing-submissions": ("DELETE FROM client_submissions WHERE session_id=?", (sid,)),
        "duplicate-opening": ("UPDATE client_submissions SET native_inputs=json_insert(native_inputs,'$[#]',"
                              "json_extract(native_inputs,'$[0]')) WHERE session_id=? AND client_id='original'", (sid,)),
        "duplicate-contract": ("UPDATE messages SET tool_input=replace(tool_input,'\"recipe\":', '\"recipe\":\"competing\",\"recipe\":') "
                               "WHERE session_id=? AND terminal_request_id=?", (sid, request)),
    }
    if original in mutations:
        sql, params = mutations[original]
        async with db.transaction(write=True) as tx:
            await tx.execute(sql, params)

    contracts = {
        "covered": ("agy-negotiated-v1", "covered"),
        "old-release": ("agy-1.5.29-linux-x86_64-bg-new", "covered"),
        "unknown-recipe": ("future-agy", "covered"),
        "new-recipe-old-coverage": ("agy-configuration-v2", "covered"),
        "old-recipe-new-coverage": ("agy-negotiated-v1", "configuration_covered"),
    }
    if original in contracts:
        # Even unanimous receipts cannot establish the meaning of an unknown recipe.
        prior, coverage = contracts[original]
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_input_group.contract.recipe',?,"
                             "'$.acp_input_group.coverage',?) WHERE session_id=? AND terminal_request_id=?",
                             (prior, coverage, sid, request))
            await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].steer_contract.recipe',?) "
                             "WHERE session_id=? AND client_id IN ('original','middle','tail')", (prior, sid))
    if original == "covered":
        source = work.parent / "agy"
        alternate = work.parent / "compatible-agy"
        alternate.write_bytes(source.read_bytes() + b"\n# new executable\n")
        (work / "extended-controls").touch()
        alternate.chmod(0o700)
        _hermetic_execution_boundary.allow_fake_executable(alternate)
        monkeypatch.setattr(settings, "antigravity_cli_binary", str(alternate))

    managers.clear()
    async with boot(managers.append) as (client, address):
        assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            errors = {
                "mixed-member": "invalid ACP",
                "missing-coverage": "invalid ACP resume exit evidence",
                "missing-member-contract": "invalid ACP resume exit evidence",
                "missing-submissions": "invalid ACP group answer opening or member",
                "duplicate-contract": "invalid ACP group answer opening or member",
                "protocol-gap-missing-submissions": "invalid ACP group opening for a failed result",
                "duplicate-opening": "invalid current native input evidence",
            }
            if original in errors:
                with pytest.raises(RuntimeError, match=errors[original]):
                    verify_main(stored)
            else:
                assert verify_main(stored) == CURRENT_VERSION
        for key in ("middle", "tail") if original in {"covered", "config-aba"} else ():
            response = await client.get(f"/api/sessions/{sid}/submissions/{key}")
            assert response.status_code == 200, response.text
            execution = response.json()["execution"]
            state, delivery = ("accepted", "confirmed") if original == "config-aba" else ("unknown", "unknown")
            assert (execution["native_inputs"][0]["state"], execution["delivery_state"]) == (state, delivery)
        if original == "duplicate-contract":
            assert assessment.risk == "input_unconfirmed"
            async with connect(address) as socket:
                await _send(socket, sid, "next", "fixture probe tools")
                frames = await _events(socket, lambda event: event["type"] == "submission"
                                       and event.get("client_request_id") == "next")
            assert frames[-1]["accepted"] is False
            assert not any(frame.get("prompt") == "fixture probe tools" for frame in _wire(work))
            return
        if original in {"unknown-recipe", "new-recipe-old-coverage", "old-recipe-new-coverage", "mixed-member"}:
            assert assessment.risk == "input_unconfirmed"
        healthy = original in {"covered", "old-release"}
        before = len(_wire(work))
        frames = await _turn(address, sid, "next", "fixture probe tools")
        assert [frame["prompt"] for frame in _wire(work)[before:] if "prompt" in frame] == ["fixture probe tools"]
        calls = [(frame["mcp"], frame["accepted"]) for frame in _wire(work) if "mcp" in frame]
        assert (assessment.risk is None) == healthy, assessment
        assert any(event.get("code") == "resume_tools_restricted" for event in frames) != healthy
        assert calls[-3:] == [("old missing token", False), ("old token", False), ("current tool", healthy)]
        if original == "covered":
            async with connect(address) as socket:
                await _send(socket, sid, "hold", "fixture steering group-answer-live-handoff")
                await _events(socket, lambda event: event["type"] == "assistant_delta")
                await _steer(managers[0], sid, "extra", "First resumed correction")
                await _steer(managers[0], sid, "last", "Second resumed correction")
                terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
                assert terminal["content"]["status"] == "success"
                turns = [frame for frame in _wire(work) if "prompt" in frame][-3:]
                assert len({frame["pid"] for frame in turns}) == 1
                assert [frame["prompt"] for frame in turns] == [
                    "fixture steering group-answer-live-handoff", "First resumed correction", "Second resumed correction",
                ]
            mixed = await client.get(f"/api/sessions/{sid}/message-export")
            assert mixed.is_success, mixed.text
            transcript = mixed.json()["messages"]
            imported = await client.post("/api/sessions/import", json={**import_fields, "messages": transcript})
            assert imported.is_success, imported.text
            duplicate = await client.post(f"/api/sessions/{sid}/duplicate", json={})
            assert duplicate.is_success, duplicate.text
            for copy_id in (sid, imported.json()["id"], duplicate.json()["id"]):
                saved_rows = await db.load_messages(copy_id)
                groups = [message["tool_input"]["acp_input_group"] for message in saved_rows
                          if "acp_input_group" in (message["tool_input"] or {})]
                assert [g["contract"]["recipe"] for g in groups] == ["agy-negotiated-v1", "agy-configuration-v2"]
                assert [g["coverage"] for g in groups] == ["covered", "configuration_covered"]
                assert (await db.read_session_result(copy_id, request)).missing is None
                draft = await client.get(f"/api/sessions/{copy_id}/handoff-draft")
                assert draft.is_success, draft.text
        elif original == "config-aba":
            assert frames[-1]["content"]["status"] == "success"
            resumed = await db.get_client_submission(sid, "next")
            opening, = resumed["native_inputs"]
            # The original recipe remains historical evidence. Restricted
            # resume closes the new connection's input gate before dispatch.
            assert opening.get("steer_contract") is None
            original_input, = (await db.get_client_submission(sid, "original"))["native_inputs"]
            assert original_input["steer_contract"] == group["contract"]
            assert all(not frame.get("can_steer") for frame in frames)

    if original == "covered":
        await _check_mixed_history_restore(acp_installation, sid, (request, terminal["request_id"]))


async def _check_mixed_history_restore(installation, sid, requests):
    boot, db, work, agent_id = installation
    config = settings.model_copy()
    backup = work.parent / "mixed-history.sqlite"
    with closing(sqlite3.connect(config.db_path)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
        target.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,"
                       "'$[0].steer_contract.recipe','agy-configuration-v2') WHERE session_id=? AND client_id='middle'",
                       (sid,))
        with pytest.raises(RuntimeError, match="invalid ACP"):
            verify_main(target)
        target.rollback()

    restored_path = work.parent / "restored.sqlite"
    with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(restored_path)) as target:
        source.backup(target)
    restored_config = config.model_copy(update={"db_path": str(restored_path)})
    assert verify_storage(restored_config)["main_format_version"] == CURRENT_VERSION
    restored = Database(str(restored_path))
    await restored.initialize()
    try:
        async with boot(database=restored) as (_, address):
            assert await restored.load_messages(sid) == await db.load_messages(sid)
            for request in requests:
                answer = await db.read_session_result(sid, request)
                assert answer.missing is None
                assert await restored.read_session_result(sid, request) == answer
            for key in ("original", "middle", "tail", "hold", "extra", "last"):
                assert await restored.get_client_submission(sid, key) == await db.get_client_submission(sid, key)
            assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
            before = len(_wire(work))
            result = (await _turn(address, sid, "restored", "Continue the restored history"))[-1]
            assert result["content"]["status"] == "success"
            assert [(f["method"], f["session"]) for f in _wire(work)[before:]
                    if f.get("method") in {"session/new", "session/resume"}] == [("session/resume", NATIVE_SESSION)]
    finally:
        await restored.close()

    archive = work.parent / "account.zip"
    owner = (await db.get_agent(agent_id))["user_id"]
    export_account(config, owner, archive, home=work.parent)
    moved = import_account(archive, home=work.parent / "import")
    with closing(sqlite3.connect(moved.db_path)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute("SELECT backend FROM agents WHERE id=?", (agent_id,)).fetchone() == (BACKEND,)
        for table in ("sessions", "messages", "client_submissions", "message_runtime_relations",
                      "message_relation_command_events"):
            assert reader.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)


@pytest.mark.parametrize("settings_scope", ["session", "inherited-agent", "overridden-agent", "tool-grant"])
async def test_committed_settings_invalidate_the_original_steer_after_its_reservation(
    acp_installation, monkeypatch, settings_scope,
):
    boot, db, work, agent_id = acp_installation
    if settings_scope == "tool-grant":
        await db.update_agent(agent_id, mcp_servers=["bg"])
    managers = []
    reserved, release = asyncio.Event(), asyncio.Event()
    write = HarnessRun.write_steering_input
    writes = 0

    async def hold_after_reservation(run, scope, data, *, prepare=None, **kwargs):
        nonlocal writes
        writes += 1
        if writes == 2:
            original = prepare
            assert original is not None

            async def pause():
                await original()
                reserved.set()
                await release.wait()

            prepare = pause
        return await write(run, scope, data, prepare=prepare, **kwargs)

    monkeypatch.setattr(HarnessRun, "write_steering_input", hold_after_reservation)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        overrides = {"reasoning_effort": "low"} if settings_scope == "overridden-agent" else {}
        sid = await _conversation(client, work, agent_id, **overrides)
        path = f"/api/sessions/{sid}"
        keeps_qualification = settings_scope == "overridden-agent"
        mode = "after-tool" if keeps_qualification else "settings-race"
        await _send(socket, sid, "original", f"fixture steering group-answer-{mode}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        await _steer(managers[0], sid, "first", "Original correction")
        queued = await _steer(managers[0], sid, "second", "Requeued correction")
        try:
            await asyncio.wait_for(reserved.wait(), 5)
            for version, effort in enumerate(("high", None)):
                if settings_scope == "tool-grant":
                    await db.update_agent(agent_id, mcp_servers=[] if version == 0 else ["bg"])
                    async with asyncio.timeout(3):
                        while (snapshot := (await client.get(path)).json())["can_steer"]:
                            await asyncio.sleep(.01)
                    assert snapshot["input_reason"] == "tools_changed"
                    continue
                if settings_scope == "session":
                    updated = await client.patch(path, json={"reasoning_effort": effort, "expected_backend": BACKEND,
                                                             "expected_configuration_version": version})
                else:
                    updated = await client.patch(f"/api/agents/{agent_id}", json={"reasoning_effort": effort})
                assert updated.is_success, updated.text
                assert (await client.get(path)).json()["can_steer"] == keeps_qualification
            release.set()
            if not keeps_qualification:
                async with asyncio.timeout(5):
                    while (withdrawn := await db.get_client_submission(sid, "second"))["execution_state"] != "pending":
                        await asyncio.sleep(.01)
                first_attempt, = withdrawn["native_inputs"]
                assert (first_attempt["state"], first_attempt["response_error_code"]) == ("rejected", None)
                assert not any(frame.get("prompt") == "Requeued correction" for frame in _wire(work))
        finally:
            release.set()
            (work / "release-steering").touch()
        if keeps_qualification:
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "success"
        else:
            assert (await asyncio.wait_for(queued.wait(), 10)).outcome.status == "success"
        initial, reassigned = [frame for frame in _wire(work) if frame.get("prompt") in {
            "Original correction", "Requeued correction",
        }]
        assert (initial["pid"] == reassigned["pid"]) == keeps_qualification
        row = next(row for row in await db.load_messages(sid) if (row.get("tool_input") or {}).get("acp_input_group"))
        expected = "configuration_covered" if keeps_qualification else "invalidated"
        assert row["tool_input"]["acp_input_group"]["coverage"] == expected
        assert ((await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None) == keeps_qualification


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
    "refusal", "max_tokens", "max_turn_requests",
    "confirmed stop", "legacy stop", "missing response stop", "contradictory stop",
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
            original = await db.get_client_submission(sid, "original")
            assert original["native_inputs"][0]["state"] == "accepted"
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
                assert verify_main(source) == CURRENT_VERSION

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture tools")
        calls = [(frame["mcp"], frame["accepted"]) for frame in _wire(work) if "mcp" in frame]
        if restricted:
            assert any(event.get("code") == "resume_tools_restricted" for event in frames)
            assert all(not accepted for _, accepted in calls)
            return
        if reason in {"max_tokens", "max_turn_requests"}:
            wire = _wire(work)
            resume, = [frame for frame in wire if frame.get("method") == "session/resume"]
            assert resume["session"] == NATIVE_SESSION
            assert sum(frame.get("prompt") == f"fixture answer {reason}" for frame in wire) == 1
        prior_calls = [("original issued token", False)] if reason in {"max_tokens", "max_turn_requests"} else []
        assert calls == [("old missing token", False), ("old token", False), *prior_calls, ("current tool", True)]
        assert frames[-1]["content"]["status"] == "success"
        task, = await db.list_bg_tasks_for_session(sid)
        assert task["description"] == "current tool"
        receipts = [event["runtime_metadata"]["receipt"] for event in frames if event["type"] == "tool_result"
                    and event["runtime_metadata"]["receipt"] is not None]
        assert [receipt["task_id"] for receipt in receipts] == [task["id"]]


@pytest.mark.parametrize(("pressure", "missing"), [
    ("snapshot 400", ()), ("snapshot 600", ()), ("exact", ()), ("over", ()),
    ("unconfirmed", ("observations",)), ("live-unconfirmed", ("effect_settlement",)),
])
async def test_resume_history_pressure_does_not_own_live_activity_or_effects(acp_installation, pressure, missing):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        (work / "history-pressure").write_text(pressure)
        async with connect(address) as socket:
            await _send(socket, sid, "second", "fixture history pressure")
            if pressure.startswith("snapshot"):
                await _events(socket, lambda event: event["type"] == "tool_patch")
                (work / "first-patch-read").touch()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        outcome = frames[-1]["content"]
        assert outcome["status"] == "success", outcome
        assert outcome["activity"]["unconfirmed_calls"] == 1
        assert outcome["activity"]["last_activity_at"]
        assert outcome["activity"]["last_activity_scope"] == "root"
        rows = await db.load_messages(sid)
        saved, = [row for row in rows if row["type"] == "result"
                  and row["tool_input"]["attempt_context"]["request_id"] == frames[-1]["request_id"]]
        evidence = saved["tool_input"]["acp_resume_exit"]
        assert evidence["observations_complete"] is ("observations" not in missing)
        assert evidence["effects_settled"] is ("effect_settlement" not in missing)
        assert any(row["type"] == "tool_result" and row["tool_use_id"].endswith(":live") for row in rows)
        if pressure.startswith("snapshot"):
            assert sum(row["type"] == "delivery_notice" for row in rows) == int(pressure == "snapshot 600")
            expected = 1 if pressure == "snapshot 600" else 2
            assert sum(row["type"] == "tool_patch" and row["tool_use_id"].endswith("-old") for row in rows) == expected
        assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
        assert assessment.risk == ("effects_unconfirmed" if missing else None)
        assert assessment.missing_evidence == missing


@pytest.mark.parametrize("pressure", ["closing history", "closing live", "closing over"])
async def test_resume_command_collection_ends_at_close_receipt(acp_installation, pressure):
    boot, db, work, agent_id = acp_installation
    live = pressure != "closing history"
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        marker = work / "history-pressure"
        marker.write_text(pressure)
        frames = await _turn(address, sid, "second", "fixture closing history", match_request=True)
        marker.unlink()
        terminal = frames[-1]
        outcome = terminal["content"]
        assert outcome["status"] == "success" and outcome["native_stop_reason"] == "end_turn"
        assert outcome["activity"]["unconfirmed_calls"] == 0
        # Only the matched prompt response contributes progress.
        assert outcome["activity"]["last_activity_scope"] == "root"
        samples = [frame.get("dispatch_state", {}).get("activity") for frame in frames]
        assert {s["last_activity_at"] for s in samples if s and s.get("last_activity_at")} == {
            outcome["activity"]["last_activity_at"],
        }
        rows = await db.load_messages(sid)
        saved, = [row for row in rows if row["type"] == "result"
                  and row["content"]["request_id"] == terminal["request_id"]]
        evidence = saved["tool_input"]["acp_resume_exit"]
        assert evidence["observations_complete"]
        assert evidence["effects_settled"] is not live
        assert not any((row.get("tool_use_id") or "").endswith(":after-close") for row in rows)
        launches = [row for row in rows if row["type"] == "tool_use" and row["tool_use_id"].endswith(":closing-launch")]
        assert len(launches) == int(live)
        if live:
            assert launches[0]["runtime_metadata"]["record"]["source"]["input_group_id"] == evidence["rpc_id"]
        old = [row for row in rows if row["type"] == "tool_patch" and row["tool_use_id"].endswith(":old-query")]
        if pressure != "closing over":
            assert [row["content"]["raw_output"]["output"] for row in old] == ["before end_turn", "before close reply"]
            assert all(not row["runtime_metadata"]["record"]["source"].get("input_group_id") for row in old)
        assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
        assert assessment.risk == ("effects_unconfirmed" if live else None)
        assert assessment.missing_evidence == (("effect_settlement",) if live else ())
    async with boot() as (_, address):
        later = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert any(frame.get("code") == "resume_tools_restricted" for frame in later) is live
        assert [row["description"] for row in await db.list_bg_tasks_for_session(sid)] == ([] if live else ["current tool"])
        original = await db.load_committed_request_messages(sid, terminal["request_id"])
        assert [row["content"] for row in original if row["type"] == "result"] == [saved["content"]]


async def _history_turn(acp_peer, pressure):
    (acp_peer / "history-pressure").write_text(pressure)
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", reasoning_effort="high", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("request", "attempt")
    run.bind_input_recorder(record)
    ticks = []
    run.bind_activity(lambda _: ticks.append(run.activity_scope))
    try:
        async with asyncio.timeout(8):
            await run.start("fixture history pressure", str(acp_peer), resume_id=NATIVE_SESSION)
            if pressure != "refill":
                # Hold the consumer until both the old patch and the live tool have arrived.
                while run.native_terminal_status is None and run.collection_error is None:
                    await asyncio.sleep(.01)
            events = []
            async for event in run.stream():
                events.append(event)
                if pressure == "refill" and event.type == "tool_result" and event.tool_use_id.endswith(":31-old"):
                    (acp_peer / "history-read").touch()
            await run.wait_retirement()
        assert run.collection_error is None, run.protocol_locations
        assert run.activity_observation()["acp_subagent_invocations"] == 1
        assert any(event.type == "tool_result" and event.tool_use_id.endswith(":live") for event in events)
        assert events[-1].type == "result" and not events[-1].is_error
        return events, ticks
    finally:
        await run.stop()


@pytest.mark.parametrize(("pressure", "retained"), [
    ("1047500", 0),  # Normalized patch alone exceeds the event limit.
    ("1046100", 0),  # Patch and settlement together exceed the queue limit.
    ("1044500", 1),  # History fits, but leaves little room for live work.
    ("pending 1047500", 0), ("pending 1046100", 0), ("pending 1044500", 1),
    ("count", 32),  # 35 pairs arrive before the first read.
])
async def test_resume_history_delivery_leaves_room_for_live_tools(acp_peer, pressure, retained):
    events, ticks = await _history_turn(acp_peer, f"delivery {pressure}")
    pending = pressure.startswith("pending")
    assert ticks == ["root"] * (4 if pending else 2)
    if pending:
        assert "".join(event.content for event in events if event.type == "text") == "[redacted]\nRetained safe suffix."
        assert not any("opaque-pressure-value" in (event.content or "") for event in events)
    expected = 35 if pressure == "count" else 1
    assert sum(event.type == "delivery_notice" for event in events) == int(retained < expected)
    old = [event.type for event in events if (event.tool_use_id or "").endswith("-old")]
    assert old == ["tool_patch", "tool_result"] * retained


async def test_consumed_history_releases_its_delivery_budget(acp_peer):
    events, ticks = await _history_turn(acp_peer, "refill")
    assert ticks == ["root"] * 2
    assert not any(event.type == "delivery_notice" for event in events)
    old = [event.type for event in events if (event.tool_use_id or "").endswith("-old")]
    assert old == ["tool_patch", "tool_result"] * 35


@pytest.mark.parametrize("pressure", ["text only", "interleaved"])
async def test_omitted_history_does_not_split_live_text(acp_peer, pressure):
    events, ticks = await _history_turn(acp_peer, pressure)
    assert ticks == ["root"] * 272
    blocks = [event.content for event in events if event.type == "text"]
    assert "".join(blocks) == "step." * 270
    retained = 32 if pressure == "interleaved" else 0
    assert len(blocks) == retained + 1
    assert sum(event.type == "delivery_notice" for event in events) == int(bool(retained))


@pytest.mark.parametrize("size", [500, 700])
async def test_history_replacement_preserves_accepted_settlement(acp_peer, size):
    events, ticks = await _history_turn(acp_peer, f"replacement {size}")
    assert ticks == ["root"] * 4
    old = [event for event in events if (event.tool_use_id or "").endswith(":pending-old")]
    assert [event.type for event in old] == ["tool_patch"] * (2 if size == 500 else 1) + ["tool_result"]
    assert {event.runtime_metadata["tool_call_id"] for event in old} == {old[0].tool_call_id}
    assert sum(event.type == "delivery_notice" for event in events) == int(size == 700)
    assert "".join(event.content for event in events if event.type == "text") == "[redacted]\nRetained safe suffix."


@pytest.mark.parametrize(("pressure", "missing"), [
    ("exact", ()), ("over", ()), ("unconfirmed", ("observations", "effect_settlement")),
    ("live-unconfirmed", ("effect_settlement",)),
])
async def test_compact_history_pressure_preserves_command_evidence(acp_installation, pressure, missing):
    boot, db, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        (work / "history-pressure").write_text(pressure)
        async with connect(address) as socket:
            response = await client.post(f"/api/sessions/{sid}/submissions", json={
                "expected_backend": BACKEND, "client_request_id": "compact", "operation": {"kind": "compact"},
            })
            assert response.json()["accepted"] is True
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        outcome = frames[-1]["content"]
        assert outcome["code"] == "compact_unconfirmed" and outcome["compact"]["request_returned"]
        saved, = [row for row in await db.load_committed_request_messages(sid, frames[-1]["request_id"])
                  if row["type"] == "result"]
        evidence = saved["tool_input"]["acp_resume_exit"]
        assert evidence["observations_complete"] is ("observations" not in missing)
        assert evidence["effects_settled"] is ("effect_settlement" not in missing)
        assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
        assert assessment.risk == ("effects_unconfirmed" if missing else None)
        assert assessment.missing_evidence == missing
        assert bool(outcome["compact"].get("reason")) is bool(missing)


@pytest.mark.parametrize(("path", "value", "risk"), [
    ("exit", None, "retirement_unconfirmed"),
    ("exit.rpc_id", "unrelated-rpc", "retirement_unconfirmed"),
    ("exit.observations_complete", False, "effects_unconfirmed"),
    ("exit.effects_settled", False, "effects_unconfirmed"),
    ("content.recording_integrity", "incomplete", "effects_unconfirmed"),
    ("content.status", "success", "retirement_unconfirmed"),
    ("content.native_status", "completed", "retirement_unconfirmed"),
    ("content.final_answer", {"version": 1}, "retirement_unconfirmed"),
    ("content.final_answer", "original user message", "retirement_unconfirmed"),
])
async def test_acp_request_limit_resume_stays_restricted_without_consistent_evidence(acp_installation, path, value, risk):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "original", "fixture answer max_turn_requests"))[-1]
        assert (terminal["content"]["status"], terminal["content"]["native_stop_reason"]) == ("failed", "max_turn_requests")
        assert (await db.get_client_submission(sid, "original"))["native_inputs"][0]["state"] == "accepted"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        wrong_body = value == "original user message"
        if wrong_body:
            rows = await db.load_messages(sid)
            user, = [row for row in rows if row["role"] == "user"]
            result, = [row for row in rows if row["type"] == "result"]
            metadata = result["runtime_metadata"]
            value = {
                "version": 1, "attempt_id": metadata["attempt_id"], "source": metadata["record"]["source"],
                "message_seqs": [user["seq"]],
            }
        await _change_acp_resume_terminal(db, sid, terminal["request_id"], path, value)
        if path in {"content.native_status", "content.final_answer"}:
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
                if wrong_body:
                    raw, = source.execute(
                        "SELECT content FROM messages WHERE session_id=? AND terminal_request_id=?",
                        (sid, terminal["request_id"]),
                    ).fetchone()
                    parsed = inspect_runtime_terminal(
                        {**result, "content": json.loads(raw), "terminal_request_id": terminal["request_id"]}, BACKEND,
                    )
                    assert not parsed.invalid_reference and parsed.outcome.final_answer is not None
                with pytest.raises(RuntimeError, match="invalid (ACP resume exit evidence|versioned runtime record)"):
                    verify_main(source)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == risk
    async with boot() as (_, address):
        notice = await _assert_resume_mcp_restricted(address, sid, work)
        diagnostic = notice["content"]
        assert diagnostic["risk"] == risk
        assert diagnostic["blocking_request_id"] == terminal["request_id"]
        assert diagnostic["blocking_attempt_id"] == terminal["attempt_id"]
        assert diagnostic["read_budget_exceeded"] is False
        assert diagnostic["missing_evidence"]
        assert "Native file and terminal tools" in diagnostic["message"]


async def _change_acp_resume_terminal(db, sid, request, path, value):
    field, _, key = path.partition(".")
    column = "tool_input" if field == "exit" else "content"
    target = "$.acp_resume_exit" if field == "exit" else "$"
    if key:
        target = f"{target}.{key}"
    async with db.transaction(write=True) as tx:
        if value is None:
            await tx.execute(f"UPDATE messages SET {column}=json_remove({column},?) WHERE session_id=? AND terminal_request_id=?",
                             (target, sid, request))
        else:
            await tx.execute(f"UPDATE messages SET {column}=json_set({column},?,json(?)) WHERE session_id=? AND terminal_request_id=?",
                             (target, json.dumps(value), sid, request))


async def _assert_resume_mcp_restricted(address, sid, work):
    wire_start = len(_wire(work))
    frames = await _turn(address, sid, "next", "fixture probe tools")
    assert frames[-1]["content"]["status"] == "success"
    notice, = [event for event in frames if event.get("code") == "resume_tools_restricted"]
    calls = {event["mcp"]: event["accepted"] for event in _wire(work)[wire_start:] if "mcp" in event}
    assert calls["current tool"] is False and not any(calls.values())
    return notice


async def test_resume_reports_incomplete_read_audit_separately_from_unknown_effects(
    acp_installation, monkeypatch,
):
    from contextlib import asynccontextmanager

    from server.db.transaction import OptionalReadBudgetExceeded, Transaction

    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "original", "Hello")

    @asynccontextmanager
    async def exhausted_budget(self, seconds):
        def expired():
            raise OptionalReadBudgetExceeded()

        yield expired

    monkeypatch.setattr(Transaction, "optional_read", exhausted_budget)
    from server import monitor
    samples = []
    monkeypatch.setattr(monitor, "record", samples.append)
    managers = []
    async with boot(managers.append) as (client, address):
        notice = await _assert_resume_mcp_restricted(address, sid, work)
        await managers[0].await_session_execution(sid)
        metric, = _attempt_metrics(samples)
        assert metric.detail["steering_qualification"] == "restricted"
        diagnostic = notice["content"]
        assert diagnostic["read_budget_exceeded"] is True
        assert diagnostic["risk"] is None
        assert diagnostic["blocking_request_id"] is None
        assert "audit did not finish" in diagnostic["message"]
        history = await client.get(f"/api/sessions/{sid}?view=browser")
        assert history.status_code == 200
        saved, = [row["content"] for row in history.json()["messages"] if row["type"] == "recovery"]
        assert saved == diagnostic


@pytest.mark.parametrize(("condition", "risk"), [
    ("complete", None),
    ("complete without close", None),
    ("legacy native status", None),
    ("exit.observations_complete", "effects_unconfirmed"),
    ("exit.effects_settled", "effects_unconfirmed"),
    ("content.recording_integrity", "effects_unconfirmed"),
    ("mismatched rpc", "input_unconfirmed"),
    ("missing response", "input_unconfirmed"),
    ("proof write failed", "input_unconfirmed"),
    ("cancel without response", "input_unconfirmed"),
    ("eof before close", "effects_unconfirmed"),
    ("eof without close", "effects_unconfirmed"),
    ("contradictory native status", "input_unconfirmed"),
])
async def test_acp_timed_out_opening_audits_its_original_cancellation(acp_installation, monkeypatch, condition, risk):
    boot, db, work, agent_id = acp_installation
    prompt = "fixture wait for resume assessment stop"
    record = db.record_native_input

    async def fail_response(session, request, evidence, **kwargs):
        if evidence.kind == "start" and evidence.stop_reason == "cancelled":
            raise RuntimeError("Fixture lost the opening cancellation observation")
        await record(session, request, evidence, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(settings, "turn_idle_timeout_seconds", 1)
        patch.setattr(settings, "turn_max_seconds", 0)
        if condition == "proof write failed":
            patch.setattr(db, "record_native_input", fail_response)
        if condition in {"complete without close", "eof without close"}:
            (work / "no-close-capability").touch()
        if condition in {"cancel without response", "eof before close", "eof without close"}:
            (work / condition.replace(" ", "-")).touch()
        if condition == "eof before close":
            patch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
        async with boot() as (client, address):
            sid = await _conversation(client, work, agent_id)
            terminal = (await _turn(address, sid, "original", prompt))[-1]
            # The deadline triggers cancellation, but a lost proof takes precedence at settlement.
            expected_code = "protocol_incomplete" if condition == "proof write failed" else "turn_timeout"
            assert (terminal["content"]["status"], terminal["content"]["code"]) == ("failed", expected_code)
            original = await db.get_client_submission(sid, "original")
            opening, = original["native_inputs"]
            assert opening["state"] == original["delivery_state"] == "unknown"
            assert opening["stop_reason"] == (
                None if condition in {"proof write failed", "cancel without response"} else "cancelled"
            )
            if condition == "proof write failed":
                assert terminal["content"]["recording_integrity"] == "incomplete"
                assert terminal["content"]["recording_issues"]["native_input_recording_failed"] == 1
            assert any(frame.get("method") == "session/cancel" for frame in _wire(work))
            saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
            assert saved["content"]["code"] == expected_code
            exit_evidence = saved["tool_input"].get("acp_resume_exit")
            if condition == "cancel without response":
                assert exit_evidence is None
            elif condition in {"eof before close", "eof without close"}:
                assert exit_evidence["stop_reason"] == "cancelled" and not exit_evidence["observations_complete"]
                assert any(frame.get("method") == "session/close" for frame in _wire(work)) == (
                    condition == "eof before close"
                )
            else:
                assert exit_evidence["stop_reason"] == "cancelled"
                assert (exit_evidence["owner_session_id"], exit_evidence["root_session_id"],
                        exit_evidence["rpc_id"], exit_evidence["connection_generation"]) == (
                    sid, NATIVE_SESSION, opening["rpc_id"], opening["connection_generation"],
                )
            if condition.startswith(("exit.", "content.")):
                value = "incomplete" if condition.startswith("content.") else False
                await _change_acp_resume_terminal(db, sid, terminal["request_id"], condition, value)
            if condition in {"contradictory native status", "legacy native status"}:
                assert saved["content"]["native_status"] == "interrupted"
                native_status = "completed" if condition == "contradictory native status" else None
                await _change_acp_resume_terminal(db, sid, terminal["request_id"], "content.native_status", native_status)
            if condition in {"mismatched rpc", "missing response"}:
                change = ("json_set(native_inputs,'$[0].rpc_id','unrelated-rpc')" if condition == "mismatched rpc"
                          else "json_remove(native_inputs,'$[0].stop_reason')")
                async with db.transaction(write=True) as tx:
                    await tx.execute(f"UPDATE client_submissions SET native_inputs={change} WHERE session_id=? "
                                     "AND client_id='original'", (sid,))
                    if condition == "missing response":
                        # Reproduce the owner-less legacy shape without the old Stop product outcome.
                        await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit.owner_session_id') "
                                         "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
                if condition in {"mismatched rpc", "missing response", "contradictory native status"}:
                    with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
                        verify_main(source)
                else:
                    assert verify_main(source) == CURRENT_VERSION
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == risk
    async with boot() as (_, address):
        if risk is None:
            frames = await _turn(address, sid, "next", "fixture tools")
            assert frames[-1]["content"]["status"] == "success"
            assert not any(event.get("code") == "resume_tools_restricted" for event in frames)
            task, = await db.list_bg_tasks_for_session(sid)
            assert task["description"] == "current tool"
        else:
            await _assert_resume_mcp_restricted(address, sid, work)
        assert sum(frame.get("prompt") == prompt for frame in _wire(work)) == 1


@pytest.mark.parametrize("accepted_opening", [False, True])
async def test_acp_cancelled_timeout_with_a_written_rejected_steer_stays_restricted(
    acp_installation, monkeypatch, accepted_opening,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    with monkeypatch.context() as patch:
        patch.setattr(settings, "turn_idle_timeout_seconds", 2)
        patch.setattr(settings, "turn_max_seconds", 0)
        async with boot(managers.append) as (client, address), connect(address) as socket:
            sid = await _conversation(client, work, agent_id)
            mode = "marked tail-rejected-cancelled" if accepted_opening else "tail-rejected-cancelled"
            await _send(socket, sid, "original", f"fixture steering {mode}")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            steer = await _steer(managers[0], sid, "steer", "Original correction")
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert (terminal["content"]["status"], terminal["content"]["code"]) == ("failed", "turn_timeout")
            opening, = (await db.get_client_submission(sid, "original"))["native_inputs"]
            rejected, = (await db.get_client_submission(sid, "steer"))["native_inputs"]
            assert (opening["state"], opening["stop_reason"]) == (
                "accepted" if accepted_opening else "unknown", "cancelled",
            )
            if accepted_opening:
                assert any(event.get("mcp") == "primary marker" and event["accepted"] for event in _wire(work))
            assert (rejected["state"], rejected["response_error_code"]) == ("rejected", -32601)
            saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
            exit_evidence = saved["tool_input"]["acp_resume_exit"]
            assert exit_evidence["steer_writes"] == {steer.request_id: 1} and "steer_tail" not in exit_evidence
            assert exit_evidence["observations_complete"] and exit_evidence["effects_settled"]
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
                assert verify_main(source) == CURRENT_VERSION
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    async with boot() as (_, address):
        await _assert_resume_mcp_restricted(address, sid, work)


@pytest.mark.parametrize("stop_reason", ["max_tokens", "max_turn_requests"])
async def test_acp_legacy_child_budget_stop_audits_its_saved_disposition(acp_installation, monkeypatch, stop_reason):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "original", f"fixture root response then child EOF {stop_reason}")
        terminal = frames[-1]
        assert terminal["content"]["status"] == "success"
        child = [event for event in frames if event.get("task_id") == "eof-child"][-1]
        assert (child["status"], child["stop_reason"]) == ("failed", stop_reason)
        saved_child = next(row for row in await db.load_messages(sid) if row["seq"] == child["seq"])
        assert saved_child["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        await _change_acp_resume_terminal(db, sid, terminal["request_id"], "exit", None)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE messages SET runtime_metadata=json_set(runtime_metadata,'$.record.observation.status','unknown'),"
                "tool_input=json_set(tool_input,'$.status','unknown') WHERE session_id=? AND seq=?", (sid, child["seq"]),
            )
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
            assert verify_main(source) == CURRENT_VERSION
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "effects_unconfirmed"
    async with boot() as (_, address):
        await _assert_resume_mcp_restricted(address, sid, work)


@pytest.mark.parametrize("recipe", ["eager", "lazy", "JSON", "conflicting", "masked"])
async def test_acp_duplicate_mcp_output_keeps_one_verified_receipt_on_cold_resume(acp_installation, recipe):
    boot, db, work, agent_id = acp_installation
    conflict = recipe in ("conflicting", "masked")
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "duplicate-mcp", f"fixture {recipe} duplicate MCP")
        assert frames[-1]["content"]["native_stop_reason"] == "refusal"
        task, = await db.list_bg_tasks_for_session(sid)
        rows = await db.load_messages(sid)
        receipt, = [row for row in rows if row["type"] == "tool_result"]
        assert receipt["tool_name"] == "mcp__bg__run"
        verified = receipt["runtime_metadata"].get("receipt")
        if conflict:
            assert verified is None
        else:
            assert verified["task_id"] == task["id"]
        serialized = json.dumps(rows)
        assert serialized.count(f"Started bg task `{task['id']}`") == 1
        assert "octopus_input_token" not in serialized
        assert (work / "fixture-tool-challenge").read_text() not in serialized
        assert {"type": "receipt_details", "details": {"echo": "[redacted]"}} in next(
            row["content"]["content"] for row in rows if row["type"] == "tool_patch" and "content" in row["content"]
        )
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            assert verify_main(stored) == CURRENT_VERSION

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture old tools" if conflict else "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(event.get("code") == "resume_tools_restricted" for event in frames) is conflict
        expected = ["Duplicate receipt"] if conflict else ["Duplicate receipt", "current tool"]
        assert sorted(row["description"] for row in await db.list_bg_tasks_for_session(sid)) == expected


@pytest.mark.parametrize(("order", "conflicting"), [
    ("early", False), ("early", True), ("terminal", False), ("terminal", True),
    ("after terminal", False), ("after terminal", True), ("unnamed", False),
    ("after empty terminal", False), ("replacement", True), ("deep output", False),
    ("kind only", True), ("kind and raw replacement", True), ("kind restored", True),
    ("kind terminal", True), ("kind terminal", False),
    ("clear before name", False), ("clear before name", True), ("clear at cutoff", False), ("oversized raw", False),
    ("masked first", False), ("masked last", False), ("masked only", False), ("masked delegation", False),
    ("masked first", True), ("masked last", True),
])
async def test_acp_settles_log_shaped_mcp_receipt_from_complete_field_evidence(acp_installation, order, conflicting):
    boot, db, work, agent_id = acp_installation
    unnamed = order in ("unnamed", "clear at cutoff")
    expected_receipt = order in ("replacement", "kind restored", "clear before name") or (
        not conflicting and not unnamed and order not in ("deep output", "oversized raw")
    )
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        evidence = "conflicting" if conflicting else "unique"
        frames = await _turn(address, sid, "object-mcp", f"fixture object MCP {evidence} {order}")
        assert frames[-1]["content"]["native_stop_reason"] == "refusal"
        task, = await db.list_bg_tasks_for_session(sid)
        rows = await db.load_messages(sid)
        if order.startswith("masked"):
            assert (work / "fixture-tool-challenge").read_text() not in json.dumps(rows)
        results = [row for row in rows if row["type"] == "tool_result"]
        result, = [row for row in results if row["tool_name"] != "cutoff_marker"]
        assert result["tool_name"] == ("ACP tool" if unnamed else "mcp__bg__run")
        receipt = result["runtime_metadata"].get("receipt")
        assert receipt == ({"kind": "bg", "task_id": task["id"], "delegation_id": None, "work_id": None}
                           if expected_receipt else None)
        if order != "early" and not unnamed:
            named, = [row for row in rows if row["type"] == "tool_patch"
                      and row["content"].get("name") == "mcp__bg__run"]
            assert named["seq"] < result["seq"]
        if order == "clear at cutoff":
            marker, = [row for row in results if row["tool_name"] == "cutoff_marker"]
            assert marker["seq"] < result["seq"]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            assert verify_main(stored) == CURRENT_VERSION

    # Replay every field sequence through settlement and the owner's post-shutdown history read.
    assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
    assert assessment.history_id == NATIVE_SESSION
    assert not assessment.read_budget_exceeded
    assert assessment.risk == (None if expected_receipt else "effects_unconfirmed")
    if not expected_receipt:
        assert assessment.blocking_request_id == frames[-1]["request_id"]
        assert "effect_settlement" in assessment.missing_evidence

    # Exercise both tool policies after restart for early, late and masked names,
    # plus unnamed cutoffs and the matching correction before cutoff.
    restart = unnamed or order in ("early", "after terminal", "masked last") or (
        order == "clear before name" and not conflicting
    )
    if not restart:
        return

    wire_start = len(_wire(work))
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture tools" if expected_receipt else "fixture probe tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(event.get("code") == "resume_tools_restricted" for event in frames) is not expected_receipt
        wire = _wire(work)[wire_start:]
        assert [(f["method"], f["session"]) for f in wire if f.get("method") in ("session/new", "session/resume")] == [
            ("session/resume", NATIVE_SESSION),
        ]
        assert [(f["mcp"], f["accepted"]) for f in wire if "mcp" in f] == [
            ("old missing token", False), ("old token", False), ("current tool", expected_receipt),
        ]
        descriptions = [row["description"] for row in await db.list_bg_tasks_for_session(sid)]
        assert sorted(descriptions) == (["Object receipt", "current tool"] if expected_receipt else ["Object receipt"])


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
                    -- These synthetic historical exits predate the per-input
                    -- installation record and negotiated steering contract.
                    SELECT session_id,'fixture-'||n,payload_sha256,'fixture-'||n,receipt,
                        json_remove(payload,'$.acp_history_installation'),
                        execution_state,'fixture-'||n,delivery_state,
                        json_set(json_remove(native_inputs,'$[0].steer_contract'),
                                 '$[0].input_id','fixture-'||n,'$[0].attempt_id','attempt-'||n,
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

    agent = await db.get_agent(agent_id)
    await db.save_connector_installation(
        installation_id="abcdef-mail", kind="gmail", label="Mailbox", auth_type="oauth",
        secret_encrypted="fixture", user_id=agent["user_id"], created_at="2026-01-01",
    )
    await db.set_owned_agent_connector(agent_id, "abcdef-mail", True, agent["user_id"])
    (work / "trace-tool-guidance").touch()
    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools")
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is restricted
        launch, = [f for f in _wire(work) if "guidance" in f and "gmail_abcdef" in f["names"]]
        assert {"ask", "bg", "gmail_abcdef"} <= set(launch["names"])
        if restricted:
            assert launch["guidance"] == []
        else:
            assert {"mcp_ask_user", "mcp_bg_run", "mcp_gmail_abcdef_send_draft"} <= set(launch["guidance"])
        assert [f["accepted"] for f in _wire(work) if f.get("mcp") == "current tool"] == [not restricted]
        assert [row["description"] for row in await db.list_bg_tasks_for_session(sid)] == (
            [] if restricted else ["current tool"]
        )


def _wire_reply(monkeypatch, response):
    """Inject a raw HTTP reply at projection, keeping unrelated rounds real."""
    marker = object()
    project = DelegationManager.public_round

    def public_round(self, rec):
        return response if rec is marker else project(self, rec)

    monkeypatch.setattr(DelegationManager, "public_round", public_round)
    return marker


# test_ask_agent_route_admission covers the status matrix. Here each outcome
# must survive a service restart with the same open database.
@pytest.mark.parametrize("follow_up", [False, True], ids=["new", "follow-up"])
@pytest.mark.parametrize(("status", "fault", "wire_status", "restricted"), [
    (409, "rejected", 409, False),
    (409, "uncertain", 503, True),
    (201, "invalid receipt", 201, True), (201, "invalid json", 201, True),
])
async def test_delegation_loopback_response_controls_cold_resume(
    acp_installation, monkeypatch, follow_up, status, fault, wire_status, restricted,
):
    boot, db, work, agent_id = acp_installation

    response_status = 200 if follow_up and status == 201 else status
    expected_status = 200 if follow_up and wire_status == 201 else wire_status
    if follow_up and fault == "uncertain" and status == 409:
        expected_status = 409

    async def respond(self, **kwargs):
        assert kwargs["request"] == ("Fixture second round" if follow_up else "Fixture new round")
        if follow_up:
            assert kwargs["delegation_id"] == "previous-child"
        if fault.startswith("invalid"):
            # Return a wire fault through the real REST route and socket.
            body = '{"delegation_id":"previous-child","work_id":"made-up-work"}' if fault == "invalid receipt" else "{"
            return _wire_reply(monkeypatch, Response(body, response_status, media_type="application/json"))
        raise DelegationError("Fixture refused the round", status_code=status, admission_uncertain=fault == "uncertain")

    monkeypatch.setattr(DelegationManager, "follow_up_delegation" if follow_up else "start_delegation", respond)
    if follow_up:
        (work / "previous-delegation").write_text("previous-child")
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture refusal after delegation follow-up" if follow_up else "fixture refusal after new delegation"
        frames = await _turn(address, sid, "original", prompt, match_request=True)
        assert frames[-1]["content"]["native_stop_reason"] == "refusal"
        message, = [frame["content"]["raw_output"] for frame in frames if frame["type"] == "tool_patch"
                    and "raw_output" in frame["content"]]
        assert f"HTTP {expected_status}" in message
        if fault.startswith("invalid"):
            assert "returned an invalid delegation receipt" in message
        assert ("is unconfirmed" in message) is restricted
        assert ("Fixture refused the round" in message) is (not restricted)
        assert not any((frame.get("runtime_metadata") or {}).get("receipt") for frame in frames)
        assert (await client.get(f"/api/sessions/{sid}/delegations")).json() == []
        saved, = [row for row in await db.load_committed_request_messages(sid, frames[-1]["request_id"])
                  if row["type"] == "result"]
        assert saved["tool_input"]["acp_resume_exit"]["effects_settled"] is (not restricted)

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is restricted
        assert [row["description"] for row in await db.list_bg_tasks_for_session(sid)] == (
            [] if restricted else ["current tool"]
        )

    with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
        assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("status", [404, 409, 408, 302, 503])
async def test_delegation_follow_up_without_proof_keeps_original_effect_unknown(acp_installation, monkeypatch, status):
    boot, db, work, agent_id = acp_installation

    async def incomplete_reply(self, **kwargs):
        raise HTTPException(status, "Start a fresh delegation")

    monkeypatch.setattr(DelegationManager, "follow_up_delegation", incomplete_reply)
    (work / "previous-delegation").write_text("previous-child")
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "original", "fixture refusal after delegation follow-up", match_request=True)
        assert frames[-1]["content"]["native_stop_reason"] == "refusal"
        message, = [frame["content"]["raw_output"] for frame in frames if frame["type"] == "tool_patch"
                    and "raw_output" in frame["content"]]
        assert f"HTTP {status}" in message and "is unconfirmed" in message
        assert "Start a fresh delegation" not in message
        saved, = [row for row in await db.load_committed_request_messages(sid, frames[-1]["request_id"])
                  if row["type"] == "result"]
        assert saved["tool_input"]["acp_resume_exit"]["effects_settled"] is False

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert not await db.list_bg_tasks_for_session(sid)


async def test_delegation_rejection_does_not_settle_other_tool_effect(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation

    async def reject_round(self, **kwargs):
        raise DelegationError("Fixture refused the round", status_code=429)

    monkeypatch.setattr(DelegationManager, "start_delegation", reject_round)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "original", "fixture refusal after unobserved tool and delegation", match_request=True)
        assert frames[-1]["content"]["native_stop_reason"] == "refusal"
        message, = [frame["content"]["raw_output"] for frame in frames if frame["type"] == "tool_patch"
                    and "raw_output" in frame["content"]]
        assert "HTTP 429" in message and "Fixture refused the round" in message
        task, = await db.list_bg_tasks_for_session(sid)
        assert task["description"] == "committed before delegation rejection"

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames)
        assert [row["id"] for row in await db.list_bg_tasks_for_session(sid)] == [task["id"]]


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

    async def check_admission(manager, rec, child, request_id, digest, *, conflict):
        if rec.request == "Fixture second round" and not attempts:
            saved, = await db.load_delegation_states()
            assert json.loads(saved["delegation_state"])["work_id"] == rec.work_id
            attempts.append(rec.work_id)
            if unknown:
                raise ValueError("child admission remains unknown")
        return await original_observe(manager, rec, child, request_id, digest, conflict=conflict)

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
            message, = [frame["content"]["raw_output"] for frame in frames if frame["type"] == "tool_patch"
                        and "raw_output" in frame["content"]]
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


@pytest.mark.parametrize("replay", [True, False], ids=["previous-round", "current-round"])
async def test_delegation_success_receipt_must_belong_to_current_call(acp_installation, monkeypatch, replay):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}/delegations"
        # The previous round has the same request text, child and parent.
        start = await client.post(url, json={"agent_name": "Fixture helper", "request": "Fixture second round"},
                                  headers={"X-Octopus-Delegation-Call-Id": "a" * 32})
        assert start.status_code == 201, start.text
        async with asyncio.timeout(10):
            while True:
                previous, = (await client.get(url)).json()
                if previous["terminal_disposition"] is not None:
                    break
                await asyncio.sleep(.01)
        await managers[0].await_session_execution(sid)
        (work / "previous-delegation").write_text(previous["delegation_id"])
        if replay:
            async def replay_previous_round(self, **kwargs):
                assert kwargs["request"] == previous["request"]
                assert kwargs["delegation_id"] == previous["delegation_id"]
                old_call = start.headers.get("X-Octopus-Delegation-Call-Id")
                headers = {"X-Octopus-Delegation-Call-Id": old_call} if old_call is not None else None
                return _wire_reply(monkeypatch, Response(
                    json.dumps(previous), 200, media_type="application/json", headers=headers,
                ))

            monkeypatch.setattr(DelegationManager, "follow_up_delegation", replay_previous_round)

        frames = await _turn(address, sid, "continuation", "fixture refusal after delegation follow-up", match_request=True)
        assert frames[-1]["content"]["native_stop_reason"] == "refusal"
        saved, = [row for row in await db.load_committed_request_messages(sid, frames[-1]["request_id"])
                  if row["type"] == "result"]
        assert saved["tool_input"]["acp_resume_exit"]["effects_settled"] is (not replay)
        message, = [frame["content"]["raw_output"] for frame in frames if frame["type"] == "tool_patch"
                    and "raw_output" in frame["content"]]
        current, *_ = (await client.get(url)).json()
        assert current["delegation_id"] == previous["delegation_id"]
        if replay:
            assert start.headers["X-Octopus-Delegation-Call-Id"] == "a" * 32
            assert "HTTP 200 did not confirm this delegation call" in message
            assert "is unconfirmed" in message and f"work_id={previous['work_id']}" not in message
            assert current["work_id"] == previous["work_id"]
        else:
            assert current["work_id"] != previous["work_id"]
            assert f"work_id={current['work_id']}" in message

    async with boot() as (_, address):
        frames = await _turn(address, sid, "next", "fixture probe tools", match_request=True)
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame.get("code") == "resume_tools_restricted" for frame in frames) is replay
        assert [row["description"] for row in await db.list_bg_tasks_for_session(sid)] == (
            [] if replay else ["current tool"]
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
