"""ACP fork and rewind install retained history under original authority."""

import asyncio
import json
import logging
import sqlite3
import subprocess
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server.aio import complete_cleanup
from server.config import settings
from server.conversation_handoff import ConversationHandoffChanged
from server.crypto import unwrap_dek
from server.database import Database
from server.db.base import ConfigurationGuard
from server.db.portability import read_account
from server.db.schema import CURRENT_VERSION
from server.db.transaction import Transaction
from server.harness import (
    antigravity_acp,
    antigravity_history,
)
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_models import ACP_ARGS
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.run import HarnessRun
from server.mcp_identity import (
    current_scope,
    scope_is_live,
)
from server.process_groups import group_exists
from server.runtime_record_reads import (
    RuntimeRecordError,
    decode_acp_history_observation,
)
from server.session_operations import ConversationHandoffSource
from server.sessions.fork_directory import fork_copy_root
from server.sessions.owner_runtime import OwnerRuntime
from server.storage_verification import verify_main
from server.submission_models import AcpHistoryInstallation
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    REPLAY_SESSION,
    _conversation,
    _events,
    _rewind_at_latest_user,
    _send,
    _steer,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.harness_profiles import PrivateModel


@pytest.mark.parametrize(("order", "confirmed"), [
    (("p1", "p2", "q1", "q2"), ("p1", "p2", "q1", "q2")),
    (("p1", "q1", "q2", "p2"), ("p1", "q1", "q2")),
    (("p1", "other", "p2", "q1", "q2"), ("p1", "q1", "q2")),
])
def test_history_replay_keeps_members_within_their_original_group(order, confirmed):
    members = {}
    parts = {}
    for count, input_id in enumerate(("p1", "p2", "q1", "q2"), 1):
        owner = f"{input_id[0]}1"
        parts[input_id] = (input_id, antigravity_history.private_input_block("octopus_input_token", f"{count:048x}"))
        members[input_id] = AcpHistoryInstallation(
            version=1, attempt_id=owner, owner_request_id=owner, opening_rpc_id=owner, rpc_id=input_id,
            state="unknown", native_session_id=NATIVE_SESSION, connection_generation=owner,
            write_order=int(input_id[1]) - 1, fingerprint=antigravity_history._fingerprint(*parts[input_id]),
            marker_fingerprint=antigravity_history._marker_fingerprint(parts[input_id][1]),
        )
    replay = antigravity_history.AcpHistoryReplay(NATIVE_SESSION, members)
    for input_id in order:
        for block in parts.get(input_id, ("A separate historical input",)):
            frame = {"method": "session/update", "params": {"sessionId": NATIVE_SESSION, "update": {
                "sessionUpdate": "user_message_chunk", "messageId": input_id, "content": {"type": "text", "text": block},
            }}}
            replay.observe(frame)
    assert replay.finish({"sessionId": NATIVE_SESSION}) == confirmed


@pytest.mark.parametrize("separate_messages", [False, True])
def test_acp_replay_cannot_join_private_markers_across_stable_message_ids(separate_messages):
    body = "Original opening"
    marker = antigravity_history.private_input_block("octopus_input_token", "1" * 48)
    commitment = AcpHistoryInstallation(
        version=1, attempt_id="attempt", owner_request_id="opening", opening_rpc_id="start", rpc_id="start",
        state="unknown", native_session_id=NATIVE_SESSION, connection_generation="connection",
        write_order=0, fingerprint=antigravity_history._fingerprint(body, marker),
        marker_fingerprint=antigravity_history._marker_fingerprint(marker),
    )
    replay = antigravity_history.AcpHistoryReplay(NATIVE_SESSION, {"opening": commitment}, opening_id="opening")
    half = len(marker) // 2
    for message_id, block in (
        ("start", body), ("start", marker), ("fragment", marker[:half]),
        ("separate" if separate_messages else "fragment", marker[half:]),
    ):
        event = {"method": "session/update", "params": {"sessionId": NATIVE_SESSION, "update": {
            "sessionUpdate": "user_message_chunk", "messageId": message_id, "content": {"type": "text", "text": block},
        }}}
        replay.observe(event)
    assert replay.finish({"sessionId": NATIVE_SESSION}) == (("opening",) if separate_messages else ())
    assert replay.opening_matched is separate_messages


@pytest.mark.parametrize("case", ["plain", "probe5c", "compacted", "compacted-opening-only", "private-error"])
async def test_acp_replay_checks_refused_input_before_allowing_recovery(
    acp_installation, case,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    (work / "reject-install-member").touch()
    (work / "group-install-case").write_text(case)
    # Only the completed opening-only replay rules out a conflicting marker.
    rejected = case == "probe5c"
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        for key in ("retained", "replaced"):
            assert (await _turn(address, parent, key, key))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        await _send(socket, child, "opening", "fixture steering group-install")
        await _events(socket, lambda event: event.get("session_id") == child and event["type"] == "assistant_delta")
        correction = await _steer(managers[0], child, "steer", "Install this member")
        terminal = (await _events(socket, lambda event: event.get("session_id") == child
                                  and event["type"] == "result" and event.get("terminal")))[-1]["content"]
        saved = (await client.get(f"/api/sessions/{child}/submissions/steer")).json()
        assert saved["request_id"] == correction.request_id
        assert saved["execution"]["recoverable_input"] is rejected
        member = await db.get_client_submission(child, "steer")
        proof, = member["native_inputs"]
        assert (proof["state"], proof["response_error_code"]) == ("rejected" if rejected else "unknown", -32601)
        assert ("acp_history_installation" in member["payload"]) is not rejected
        opening = await db.get_client_submission(child, "opening")
        assert opening["native_inputs"][0]["state"] == ("unknown" if case == "private-error" else "accepted")
        assert opening["payload"]["acp_history_installation"]["state"] == ("unknown" if case == "private-error" else "confirmed")
        assert terminal["status"] == ("success" if rejected else "failed")
        if not rejected:
            assert member["payload"]["acp_history_installation"]["state"] == "unknown"
            assert terminal["final_answer"] is None
        assert sum(frame.get("prompt") == "Install this member" for frame in _wire(work)) == 1


@pytest.mark.parametrize(("case", "installed", "outcome"), [
    ("unmarked", True, "success"),
    ("plain", True, "success"),
    ("split-id", True, "success"),
    ("split-unkeyed", False, "success"),
    ("member-prefix", False, "success"),
    ("opening-trailing-id", False, "failed"),
    ("mixed-id", False, "failed"),
    ("extra-unkeyed-pair", False, "success"),
    ("duplicate-replay", False, "success"),
    ("ambiguous-repeat", False, "success"),
    ("later-tail-split", False, "success"),
    ("compacted", False, "success"),
    ("reverse-members-compacted", False, "success"),
    ("compact-before-opening", False, "failed"),
    ("probe5c", False, "interrupted"),
    ("probe5c-child", False, "interrupted"),
    ("probe5c-load-error", False, "interrupted"),
    ("probe5c-load-eof", False, "interrupted"),
    ("private-error", False, "failed"),
    ("budget", False, "failed"),
    ("byte-budget", False, "failed"),
])
async def test_acp_first_history_load_installs_group_before_first_assistant_frame(
    acp_installation, caplog, monkeypatch, case, installed, outcome,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    observe_child = case == "probe5c-child"
    if observe_child:
        monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
        case = "probe5c"
    load_error = case in {"probe5c-load-error", "probe5c-load-eof"}
    if load_error:
        (work / ("refuse-load" if case == "probe5c-load-error" else "history-load-eof")).touch()
    (work / "group-install-case").write_text(case)
    if case.startswith("probe5c"):
        (work / "native-steer-cancelled").touch()
    if case == "later-tail-split":
        (work / "three-install-members").touch()
    if case == "reverse-members-compacted":
        (work / "two-install-members").touch()
    if case == "budget":
        monkeypatch.setattr(antigravity_history, "HISTORY_LOAD_FRAMES", 3)
    if case == "byte-budget":
        monkeypatch.setattr(antigravity_history, "HISTORY_LOAD_BYTES", 1024)
    caplog.set_level(logging.INFO, logger="server.harness.run")
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "retained", "Retained context"))[-1]["content"]["status"] == "success"
        assert (await _turn(address, parent, "replaced", "Replaced opening"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)

        boundary = len(_wire(work))
        prompt = "fixture steering group-install" if case == "unmarked" else "fixture steering marked group-install"
        await _send(socket, child, "opening", prompt)
        await _events(socket, lambda event: event.get("session_id") == child and event["type"] == "assistant_delta")
        await _steer(managers[0], child, "steer", "Install this member")
        if case == "later-tail-split":
            await _steer(managers[0], child, "middle", "Middle correction")
        if case in {"later-tail-split", "reverse-members-compacted"}:
            await _steer(managers[0], child, "tail", "Final correction")
        frames = await _events(socket, lambda event: event.get("session_id") == child
                               and event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == outcome
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] == (outcome == "failed" or load_error)
        if case == "unmarked":
            opening = await db.get_client_submission(child, "opening")
            assert opening["native_inputs"][0]["state"] == "accepted"
        member = await db.get_client_submission(child, "steer")
        assert member["delivery_state"] == "unknown"
        assert member["payload"]["acp_history_installation"]["state"] == ("confirmed" if installed else "unknown")
        if case == "later-tail-split":
            for key in ("opening", "middle", "tail"):
                saved = await db.get_client_submission(child, key)
                assert saved["payload"]["acp_history_installation"]["state"] == "unknown"
        if case == "reverse-members-compacted":
            assert not row["fork_needs_replay"]
            for key in ("opening", "tail"):
                saved = await db.get_client_submission(child, key)
                assert saved["payload"]["acp_history_installation"]["state"] == "unknown"
        if case.startswith("probe5c"):
            assert member["native_inputs"][0]["stop_reason"] == "cancelled"
            saved, = [row["content"] for row in await db.load_messages(child)
                      if row["type"] == "result" and row["content"]["request_id"] == frames[-1]["request_id"]]
            assert saved["status"] == saved["native_status"] == "interrupted"
            # EOF during installation closes the stream before the result event.
            assert saved["provider_code"] == (None if case == "probe5c-load-eof" else "native_turn_interrupted")
            assert not any(saved["recovery"].values())
            wire = _wire(work)[boundary:]
            opening_prompt, correction = [frame["prompt"] for frame in wire if "prompt" in frame]
            assert prompt in opening_prompt and correction == "Install this member"
            if load_error:
                assert sum(frame.get("method") == "session/load" for frame in wire) == 1
                assert saved["code"] == "replay_installation_unknown"
                opening = await db.get_client_submission(child, "opening")
                assert opening["payload"]["acp_history_installation"]["state"] == "unknown"
        if observe_child:
            tails = [row["content"] for row in await db.load_messages(child)
                     if row["type"] == "text" and row["content"].startswith("Cancelled tail")]
            assert tails == ["Cancelled tail [redacted]"]
    assert "Use this token only for the current input" not in caplog.text


@pytest.mark.parametrize("observed", [False, True])
async def test_stop_rolls_back_replay_only_acceptance_with_group_installation(
    acp_installation, monkeypatch, observed,
):
    boot, db, work, agent = acp_installation
    managers = []
    pending, release = asyncio.Event(), asyncio.Event()
    execute = Transaction.execute

    async def hold_installation(tx, sql, *args):
        result = await execute(tx, sql, *args)
        if "$.acp_history_installation.state" in sql:
            pending.set()
            await release.wait()
        return result

    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent)
        await _turn(address, parent, "first", "Question to replace")
        child = await _rewind_at_latest_user(client, db, parent)
        monkeypatch.setattr(Transaction, "execute", hold_installation)
        prompt = "fixture steering marked group-install" if observed else "fixture steering group-install"
        await _send(socket, child, "opening", prompt)
        await _events(socket, lambda e: e.get("session_id") == child and e["type"] == "assistant_delta")
        run = managers[0].get_session(child)._run.backend
        await _steer(managers[0], child, "steer", "Overlapping member")
        try:
            async with asyncio.timeout(5):
                await pending.wait()
                stop = asyncio.create_task(managers[0].interrupt(child))
                while run.admission_closed_at is None:
                    await asyncio.sleep(.005)
        finally:
            release.set()
        assert await stop
        events = await _events(socket, lambda e: e.get("session_id") == child and e["type"] == "result" and e.get("terminal"))
        assert events[-1]["content"]["status"] == "interrupted"
        for client_id in ("opening", "steer"):
            row = await db.get_client_submission(child, client_id)
            assert row["payload"]["acp_history_installation"]["state"] == "unknown"
            fact, = row["native_inputs"]
            assert fact["stop_reason"] == "end_turn"
            assert fact["state"] == ("accepted" if observed and client_id == "opening" else "unknown")
        saved, = await db.load_sessions(session_id=child)
        assert saved["fork_needs_replay"]


@pytest.mark.parametrize("delivery", ["unknown", "confirmed"])
async def test_acp_rewind_cut_preserves_copied_delivery_and_result_ownership(
    acp_installation, delivery,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    (work / "save-group-install").touch()
    (work / "two-install-members").touch()
    if delivery == "confirmed":
        (work / "observe-first-install-member").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        await _send(socket, parent, "opening", "fixture steering marked group-install")
        await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "assistant_delta")
        first = await _steer(managers[0], parent, "first", "Repeated correction")
        await _events(socket, lambda event: event["type"] == "user_message"
                      and (event.get("tool_input") or {}).get("request_context", {}).get("request_id") == first.request_id)
        last = await _steer(managers[0], parent, "last", "Repeated correction")
        await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "result"
                      and event.get("terminal"))
        target = next(message for message in await db.load_messages(parent)
                      if (message["tool_input"] or {}).get("request_context", {}).get("request_id") == last.request_id)

    async with boot(previous_writers_retired=True) as (client, _):
        member = await client.get(f"/api/sessions/{parent}/handoff-draft", params={"request_id": first.request_id})
        assert member.status_code == 200, member.text
        assert "Repeated correction" in member.json()["prompt"]
        assert "no verified terminal" in member.json()["prompt"]
        full = await client.post(f"/api/sessions/{parent}/duplicate", json={})
        assert full.status_code == 201, full.text
        assert full.json()["acp_history_unverified"] == []
        preview = await client.get(f"/api/sessions/{parent}/fork-preview", params={"rewind_to_msg_seq": target["seq"]})
        assert preview.status_code == 200, preview.text
        partial = await client.post(f"/api/sessions/{parent}/fork", json={
            "rewind_to_msg_seq": target["seq"], "revert_files": False,
        })
        assert partial.status_code == 201, partial.text
        for response, has_carrier in ((full, True), (partial, False)):
            sid = response.json()["id"]
            copied = next(message["tool_input"]["copied_input"] for message in await db.load_messages(sid)
                          if (message["tool_input"] or {}).get("copied_input", {}).get("request_id") == first.request_id)
            assert copied["delivery_state"] == delivery
            assert copied["execution_state"] == ("done" if has_carrier and delivery == "confirmed" else "unknown")
            assert (await db.read_session_result(sid, first.request_id)).missing == "input_unconfirmed"
            selected = await client.get(f"/api/sessions/{sid}/handoff-draft", params={"request_id": first.request_id})
            assert selected.status_code == 200, selected.text
            assert "Repeated correction" in selected.json()["prompt"]
            assert "no verified terminal" in selected.json()["prompt"]
    assert [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame] == [[]]
    loads = [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame]
    assert loads == [[]]


@pytest.mark.parametrize("change", [
    "other-attempt", "member", "write-order", "reference", "body", "edited-text", "effects_settled", "observations_complete",
    "installation", "opening-and-order",
])
async def test_handoff_revision_tracks_the_selected_group_attempt(acp_installation, change):
    boot, db, work, agent = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent)
        no_answer = change in {"installation", "opening-and-order"}
        if no_answer:
            (work / "save-group-install").touch()
            goal = "fixture steering marked group-answer-protocol-gap"
        else:
            goal = "fixture steering group-answer-after-tool"
        await _send(socket, parent, "opening", goal)
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        steer = await _steer(managers[0], parent, "first", "First correction")
        tail = await _steer(managers[0], parent, "tail", "Second correction")
        end = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        request = end["request_id"]
        url = f"/api/sessions/{parent}/handoff-draft"
        params = {"request_id": request, "attempt_id": end["attempt_id"]}
        create = {"agent_id": agent, "working_dir": str(work), "backend": BACKEND}
        if change == "other-attempt":
            async with db.transaction(write=True) as tx:
                await tx.execute(
                    "UPDATE client_submissions SET native_inputs=json_insert(native_inputs,'$[#]',"
                    "json_set(json_extract(native_inputs,'$[0]'),'$.attempt_id','independent')) "
                    "WHERE session_id=? AND request_id=?", (parent, request),
                )
                await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_answer_group.owner_session_id') "
                                 "WHERE session_id=? AND terminal_request_id=?", (parent, request))
            blocked = (await client.get(url, params=params)).json()
            assert "Handoff is blocked" in blocked["prompt"] and "Saved outcome" not in blocked["prompt"]
            refused = await client.post("/api/sessions", json={**create, "handoff_source": blocked["source"]})
            assert refused.status_code == 409 and refused.json()["detail"]["code"] == "handoff_source_changed"
            selected = (await client.get(url, params={**params, "attempt_id": "independent"})).json()
            assert selected["source"]["attempt_id"] == "independent"
            assert goal in selected["prompt"] and "Handoff is blocked" not in selected["prompt"]
            assert "Saved outcome" not in selected["prompt"]
            await _conversation(client, work, agent, handoff_source=selected["source"])
            return

        if no_answer:
            assert not end["content"].get("final_answer")
            root = await db.get_session_resume_id(parent)
            members = await db.read_acp_history_members(parent, root, None)
            assert set(members) == {request, steer.request_id, tail.request_id}
            assert await db.confirm_acp_history_members(
                parent, root, None, {key: member.installation for key, member in members.items()},
                require_current=ConfigurationGuard(lambda: None),
            ) == set(members)
        before = (await client.get(url, params=params)).json()
        if no_answer:
            assert before["acp_history_unverified"] == []
        else:
            assert "success" in before["prompt"] and "answer could not be verified" not in before["prompt"]
        target = await _conversation(client, work, agent, handoff_source=before["source"])
        path = f"/api/sessions/{target}/submissions"
        opening = {"content": "Reviewed opening", "expected_backend": BACKEND, "client_request_id": "old",
                   "handoff_source": before["source"]}
        (work / "hold-new-session").touch()
        try:
            receipt = (await client.post(path, json=opening)).json()
            assert receipt["accepted"], receipt
            async with asyncio.timeout(5):
                while not any(frame.get("waiting_for_new_session") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            async with db.transaction(write=True) as tx:
                if change == "member":
                    await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.native_steer_group.input_group_id',"
                                     "'wrong') WHERE session_id=? AND json_extract(tool_input,'$.request_context.request_id')=?",
                                     (parent, steer.request_id))
                elif change == "write-order" or no_answer:
                    if change == "opening-and-order":
                        await tx.execute("UPDATE client_submissions SET execution_owner='other' WHERE session_id=? AND request_id=?",
                                         (parent, request))
                    await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].write_order',3) "
                                     "WHERE session_id=? AND request_id=?", (parent, steer.request_id))
                elif change == "reference":
                    tool, = await tx.fetch_one("SELECT seq FROM messages WHERE session_id=? AND type='tool_use' LIMIT 1",
                                               (parent,))
                    await tx.execute("UPDATE messages SET content=json_set(content,'$.final_answer.message_seqs',json_array(?)) "
                                     "WHERE session_id=? AND terminal_request_id=?", (tool, parent, request))
                elif change in {"effects_settled", "observations_complete"}:
                    await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,?,json('false')) "
                                     "WHERE session_id=? AND terminal_request_id=?",
                                     (f"$.acp_resume_exit.{change}", parent, request))
                else:
                    body = end["content"]["final_answer"]["message_seqs"][0]
                    if change == "body":
                        await tx.execute("UPDATE messages SET runtime_metadata=json_set(runtime_metadata,"
                                         "'$.record.text_purpose','progress') WHERE session_id=? AND seq=?", (parent, body))
                    else:
                        await tx.execute("UPDATE messages SET content=json_quote('Edited reply') WHERE session_id=? AND seq=?",
                                         (parent, body))
        finally:
            (work / "release-new-session").touch()
        await _events(socket, lambda event: event.get("request_id") == receipt["request_id"]
                      and event["type"] == "result" and event.get("terminal"))
        after = (await client.get(url, params=params)).json()
        if not no_answer:
            broken = change in {"member", "write-order", "reference", "body"}
            assert ("answer could not be verified" in after["prompt"]) == broken
        result = await db.read_session_result(parent, request)
        if change in {"effects_settled", "observations_complete"}:
            assert "unresolved tool or child effects" not in before["prompt"]
            assert "unresolved tool or child effects" in after["prompt"]
            assert result.reply_text() == "Final answer."
        elif change == "edited-text":
            assert "Edited reply" in result.reply_text()
        elif not no_answer:
            assert result.missing == "answer_reference_invalid"
        if change in {"member", "write-order", "installation"}:
            if change != "installation":
                assert "no verified ACP exit" in after["prompt"]
            assert after["acp_history_unverified"] == sorted([request, steer.request_id, tail.request_id])
            assert (await db.read_resume_facts(parent, proof=AcpResumeInputProof())).risk is not None
            assert not await db.read_acp_history_members(parent, await db.get_session_resume_id(parent), None)
        assert after["source"]["revision"] != before["source"]["revision"]
        refused = await client.post("/api/sessions", json={**create, "handoff_source": before["source"]})
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == "handoff_source_changed"
        saved = (await client.get(path + "/old")).json()
        assert saved["execution"]["reason_code"] == "handoff_source_changed" and saved["execution"]["recoverable_input"]
        assert not any(frame.get("prompt") == opening["content"] for frame in _wire(work))
        if change == "opening-and-order":
            refused = await client.post("/api/sessions", json={**create, "handoff_source": after["source"]})
            assert refused.status_code == 409 and refused.json()["detail"]["code"] == "handoff_source_changed"
            assert "Handoff is blocked" in after["prompt"]
            assert not await db.read_acp_history_members(parent, root, None)
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="ACP"):
                    verify_main(stored)
            return
        fresh = await _conversation(client, work, agent, handoff_source=after["source"])
        created = (await client.get(f"/api/sessions/{fresh}?view=browser")).json()
        assert created["acp_history_unverified"] == after["acp_history_unverified"]
        retry = (await client.post(path, json={**opening, "client_request_id": "fresh", "recovery_of_client_id": "old",
                                              "handoff_source": after["source"]})).json()
        assert retry["accepted"], retry
        await _events(socket, lambda event: event.get("request_id") == retry["request_id"]
                      and event["type"] == "result" and event.get("terminal"))
        assert sum(frame.get("prompt") == opening["content"] for frame in _wire(work)) == 1
        detail = (await client.get(f"/api/sessions/{target}?view=browser")).json()
        assert detail["acp_history_unverified"] == after["acp_history_unverified"]


@pytest.mark.parametrize("damage", [None, "beyond-terminal", "malformed", "missing", "duplicate"])
async def test_handoff_validates_group_opening_before_reporting_answer(acp_installation, damage):
    boot, db, work, agent_id = acp_installation
    managers = []
    (work / "save-group-install").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        await _send(socket, parent, "opening", "fixture steering marked group-install")
        await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "assistant_delta")
        steer = await _steer(managers[0], parent, "steer", "Correction")
        frames = await _events(socket, lambda event: event.get("session_id") == parent
                               and event["type"] == "result" and event.get("terminal"))
        request = frames[-1]["request_id"]
    async with boot(previous_writers_retired=True) as (client, _):
        result = await client.post(f"/api/sessions/{parent}/duplicate", json={})
        assert result.status_code == 201, result.text
        copy = result.json()["id"]
        user_id = (await db.get_agent(agent_id))["user_id"]
        for sid in (copy, parent):
            async with db.transaction(write=False) as tx:
                directory, = await tx.fetch_one("SELECT working_dir FROM sessions WHERE id=?", (sid,))
            url = f"/api/sessions/{sid}/handoff-draft"
            params = {"request_id": request}
            initial = (await client.get(url, params=params)).json()
            assert "success" in initial["prompt"] and "answer could not be verified" not in initial["prompt"]
            assert (await db.read_session_result(sid, request)).missing is None
            if damage:
                async with db.transaction(write=True) as tx:
                    seq, content = await tx.fetch_one("SELECT seq,content FROM messages WHERE session_id=? AND terminal_request_id=?",
                                                      (sid, request))
                    damaged = json.loads(content)
                    if damage == "duplicate":
                        content = content[:-1] + ',"final_answer":null}'
                    elif damage == "missing":
                        del damaged["final_answer"]
                    else:
                        damaged["final_answer"]["message_seqs"] = [seq + 1 if damage == "beyond-terminal" else "bad"]
                    await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                                     (content if damage == "duplicate" else json.dumps(damaged), sid, seq))
                saved = await db.read_session_result(sid, request)
                assert saved.missing == "answer_reference_invalid" and saved.outcome.status == "success"
                initial = (await client.get(url, params=params)).json()
                assert "success" in initial["prompt"] and "answer could not be verified" in initial["prompt"]
                await db.save_session(f"target-{sid}", "Target", directory, "time", agent_id=agent_id, user_id=user_id,
                                      handoff_source=ConversationHandoffSource.model_validate(initial["source"]))
            async with db.transaction(write=False) as tx:
                opening = await tx.fetch_one("SELECT seq,tool_input FROM messages WHERE session_id=? AND terminal_request_id=?",
                                             (sid, request))
                member = await tx.fetch_one("SELECT seq,tool_input FROM messages WHERE session_id=? AND role='user' AND "
                                            "json_extract(tool_input,'$.request_context.request_id')=?", (sid, steer.request_id))
            for path, issue in (("$.acp_answer_group.owner_session_id", "input_unconfirmed"),
                                ("$.native_steer_group.input_group_id", "answer_reference_invalid"),
                                ("$.native_steer_group.input_id", "answer_reference_invalid")):
                seq, raw = opening if path.startswith("$.acp_answer_group") else member
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,?,'wrong') WHERE session_id=? AND seq=?",
                                     (path, sid, seq))
                saved = await db.read_session_result(sid, request)
                assert saved.missing == issue
                changed = (await client.get(url, params=params)).json()
                if issue == "input_unconfirmed":
                    assert saved.outcome is None and "success" not in changed["prompt"]
                    assert "Handoff is blocked" in changed["prompt"] and changed["source"] != initial["source"]
                    for source in (initial["source"], changed["source"]):
                        with pytest.raises(ConversationHandoffChanged):
                            await db.save_session("stale", "Stale", directory, "time", agent_id=agent_id, user_id=user_id,
                                                  handoff_source=ConversationHandoffSource.model_validate(source))
                        response = await client.post("/api/sessions", json={
                            "agent_id": agent_id, "working_dir": directory, "backend": BACKEND, "handoff_source": source,
                        })
                        assert response.status_code == 409 and response.json()["detail"]["code"] == "handoff_source_changed"
                else:
                    assert saved.outcome.status == "success" and "success" in changed["prompt"]
                    assert "answer could not be verified" in changed["prompt"] and "Handoff is blocked" not in changed["prompt"]
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (raw, sid, seq))
            if damage:
                continue
            # A partial group index cannot rule out a competing opening.
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=tool_input||? WHERE session_id=? AND seq=?",
                                 (" " * (1024 * 1024), sid, member[0]))
            limited = await client.get(url, params=params)
            assert limited.status_code == 409 and limited.json()["detail"]["code"] == "handoff_read_budget_exceeded"
            refused = await client.post("/api/sessions", json={
                "agent_id": agent_id, "working_dir": directory, "backend": BACKEND, "handoff_source": initial["source"],
            })
            assert refused.status_code == 409 and refused.json()["detail"]["code"] == "handoff_read_budget_exceeded"
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (member[1], sid, member[0]))
            assert (await client.get(url, params=params)).json() == initial


def _incomplete_group_sources(metadata, fields, content):
    record = json.loads(metadata)
    source = record["record"]["source"]
    del source["input_group_id"]
    yield json.dumps(record), fields, content
    record = json.loads(metadata)
    source = record["record"]["source"]
    del source["connection_generation"]
    unscoped = json.dumps(record)
    yield unscoped, fields, content
    inputs = json.loads(fields)
    if "acp_answer_group" not in inputs:
        return
    del inputs["acp_answer_group"]["owner_session_id"]
    roster = json.dumps(inputs)
    yield unscoped, roster, content
    # An unreadable identity cannot erase the surviving group declaration.
    for invalid in ("", 12):
        source["connection_generation"] = invalid
        yield json.dumps(record), roster, content
    answer = json.loads(content)
    del answer["final_answer"]["source"]["connection_generation"]
    yield unscoped, roster, json.dumps(answer)
    del inputs["acp_answer_group"]
    without_roster = json.dumps(inputs)
    yield unscoped, without_roster, content
    # A damaged selection still declares its connection, even across duplicate keys.
    assert '"message_seqs"' in content
    yield unscoped, without_roster, content.replace('"message_seqs"', '"message_seqs":[],"message_seqs"', 1)
    yield unscoped, without_roster, content[:-1] + ',"final_answer":null}'
    yield unscoped, without_roster, '{"final_answer":null,' + content[1:]
    deep = json.loads(content)
    deep["final_answer"]["message_seqs"] = "nested"
    yield unscoped, without_roster, json.dumps(deep).replace('"nested"', "[" * 1100 + "1" + "]" * 1100)


@pytest.mark.parametrize(("mode", "status", "field", "confirmed"), [
    ("after-tool", "success", "acp_answer_group", False),
    ("after-tool", "success", "acp_answer_group", True),
    ("protocol-gap", "failed", "acp_group_opening", False),
])
async def test_handoff_requires_group_owner_even_without_a_valid_roster_or_answer(
    acp_installation, monkeypatch, mode, status, field, confirmed,
):
    boot, db, work, agent_id = acp_installation
    # Exercise each malformed roster through the ownership decision even under
    # parallel load. Separate budget tests cover refusal of partial reads.
    monkeypatch.setattr("server.conversation_handoff._HANDOFF_READ_SECONDS", 1.0)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        await _send(socket, parent, "opening", f"fixture steering group-answer-{mode}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        await _steer(managers[0], parent, "middle", "First correction")
        await _steer(managers[0], parent, "tail", "Second correction")
        frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        request = frames[-1]["request_id"]
        assert frames[-1]["content"]["status"] == status
        user_id = (await db.get_agent(agent_id))["user_id"]
        async with db.transaction(write=False) as tx:
            seq, content, fields, metadata = await tx.fetch_one(
                "SELECT seq,content,tool_input,runtime_metadata FROM messages WHERE session_id=? AND terminal_request_id=?",
                (parent, request))
        assert json.loads(fields)[field]["owner_session_id"] == parent
        if confirmed:
            # Isolate a confirmed delivery from the independent group opening proof.
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE client_submissions SET delivery_state='confirmed' WHERE session_id=? AND request_id=?",
                                 (parent, request))
        await db.create_fork_session(fork_id="copy", name="Copy", working_dir=str(work), created_at="time", parent_id=parent,
                                     backend=BACKEND, agent_id=agent_id, user_id=user_id, credential_id=None, resume_id=None,
                                     fork_after_seq=seq)
        await db.finish_rewind_fork("copy", require_current_directory=lambda: None)
        for sid in ("copy", parent):
            url = f"/api/sessions/{sid}/handoff-draft"
            params = {"request_id": request}
            initial = (await client.get(url, params=params)).json()
            assert f": {status}." in initial["prompt"]
            for case, (meta, saved_fields, saved_body) in enumerate(_incomplete_group_sources(metadata, fields, content)):
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET runtime_metadata=?,tool_input=?,content=? WHERE session_id=? AND seq=?",
                                     (meta, saved_fields, saved_body, sid, seq))
                result = await db.read_session_result(sid, request)
                response = await client.get(url, params=params)
                assert response.status_code == 200, (sid, case, response.text)
                blocked = response.json()
                assert "Handoff is blocked" in blocked["prompt"] and f": {status}." not in blocked["prompt"], result
                assert result.missing == "answer_reference_invalid" and result.outcome is None, result
                assert blocked["source"] != initial["source"]
                for preview in (initial, blocked):
                    with pytest.raises(ConversationHandoffChanged):
                        await db.save_session("stale", "Stale", str(work), "time", agent_id=agent_id, user_id=user_id,
                                              handoff_source=ConversationHandoffSource.model_validate(preview["source"]))
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET runtime_metadata=?,tool_input=?,content=? WHERE session_id=? AND seq=?",
                                 (metadata, fields, content, sid, seq))
            for damaged in (True, False):
                body, inputs = content, json.loads(fields)
                if damaged:
                    if status == "failed":
                        body = content[:-1] + ',"final_answer":{},"final_answer":null}'
                    else:
                        group = inputs[field]
                        del group["steer_writes"][group["tail_input_id"]]
                for owner in (parent, "other", "", None):
                    inputs[field]["owner_session_id"] = owner
                    async with db.transaction(write=True) as tx:
                        await tx.execute("UPDATE messages SET content=?,tool_input=? WHERE session_id=? AND seq=?",
                                         (body, json.dumps(inputs), sid, seq))
                    result = await db.read_session_result(sid, request)
                    draft = (await client.get(url, params=params)).json()
                    source = ConversationHandoffSource.model_validate(draft["source"])
                    if owner == parent:
                        assert result.outcome is not None and result.outcome.status == status, result
                        assert result.missing == ("answer_reference_invalid" if damaged else None)
                        assert f": {status}." in draft["prompt"]
                        assert ("answer could not be verified" in draft["prompt"]) == damaged
                        await db.save_session(f"ok-{sid}-{damaged}", "Target", str(work), "time", agent_id=agent_id,
                                              user_id=user_id, handoff_source=source)
                    else:
                        assert result.missing == "input_unconfirmed" and result.outcome is None
                        assert "Handoff is blocked" in draft["prompt"] and f": {status}." not in draft["prompt"]
                        assert draft["source"] != initial["source"]
                        for binding in (source, ConversationHandoffSource.model_validate(initial["source"])):
                            with pytest.raises(ConversationHandoffChanged):
                                await db.save_session("stale", "Stale", str(work), "time", agent_id=agent_id, user_id=user_id,
                                                      handoff_source=binding)


async def test_handoff_ignores_ordinary_extension_on_ungrouped_acp_result(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        request = (await _turn(address, sid, "original", "Retained question"))[-1]["request_id"]
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_answer_group',json_object('note',1)) "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, request))
        result = await db.read_session_result(sid, request)
        assert result.missing is None and result.reply_text() == "Hello from Antigravity"
        preview = await client.get(f"/api/sessions/{sid}/handoff-draft", params={"request_id": request})
        assert ": success." in preview.json()["prompt"]


@pytest.mark.parametrize("mode,damage", [
    ("group-install", "link"),
    ("group-install", "confirmed-wrong-tail"),
    ("group-answer-protocol-gap", "link"),
    ("group-answer-protocol-gap", "link-and-budget"),
    ("group-answer-protocol-gap", "native-owner"),
    ("group-answer-protocol-gap", "confirmed-native-owner"),
    ("group-answer-protocol-gap", "confirmed-write-order"),
    ("group-answer-protocol-gap", "confirmed-member-owner"),
    ("group-answer-protocol-gap", "confirmed-missing-owner"),
    ("group-answer-protocol-gap", "confirmed-native-only"),
    ("group-answer-protocol-gap", "ledger-owner"),
    ("group-answer-protocol-gap", "opening-owner"),
    ("group-answer-protocol-gap", "write-order"),
])
async def test_acp_history_installation_rechecks_member_links_without_an_exit(
    acp_installation, mode, damage,
):
    boot, db, work, agent = acp_installation
    managers = []
    (work / "save-group-install").touch()
    if damage == "confirmed-wrong-tail":
        (work / "two-install-members").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent)
        await _send(socket, parent, "opening", f"fixture steering marked {mode}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        steer = await _steer(managers[0], parent, "steer", "Original correction")
        corrections = {steer.request_id}
        if mode == "group-answer-protocol-gap" or damage == "confirmed-wrong-tail":
            corrections.add((await _steer(managers[0], parent, "tail", "Second correction")).request_id)
        end = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert bool(end["content"].get("final_answer")) == (mode == "group-install")
        owner = end["request_id"]
        root = await db.get_session_resume_id(parent)
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                             "WHERE session_id=? AND terminal_request_id=?", (parent, owner))
        members = await db.read_acp_history_members(parent, root, None)
        assert set(members) == {owner, *corrections}
        observed = {key: member.installation for key, member in members.items()}
        assert all(item.state == "unknown" for item in observed.values())
        was_confirmed = damage.startswith("confirmed-")
        if was_confirmed:
            assert await db.confirm_acp_history_members(
                parent, root, None, observed, require_current=ConfigurationGuard(lambda: None),
            ) == set(observed)
            observed = {key: item.model_copy(update={"state": "confirmed"}) for key, item in observed.items()}
            page = await db.read_message_export(parent, (await db.get_agent(agent))["user_id"])
            assert {obs["request_id"]: obs["state"] for message in page.messages
                    if (obs := (message.tool_input or {}).get("acp_history_observation"))} == dict.fromkeys(observed, "confirmed")
        assert (await db.read_resume_facts(parent, proof=AcpResumeInputProof())).risk is not None
        # Change only the evidence, after reading the original commitments.
        async with db.transaction(write=True) as tx:
            if damage in {"link", "link-and-budget"}:
                await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.native_steer_group.input_group_id','wrong') "
                                 "WHERE session_id=? AND json_extract(tool_input,'$.request_context.request_id')=?",
                                 (parent, steer.request_id))
            elif damage == "confirmed-wrong-tail":
                await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_answer_group.tail_input_id',?) "
                                 "WHERE session_id=? AND terminal_request_id=?", (steer.request_id, parent, owner))
            elif damage == "confirmed-native-only":
                await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.native_steer_group') "
                                 "WHERE session_id=? AND json_extract(tool_input,'$.request_context.request_id')=?",
                                 (parent, steer.request_id))
                await tx.execute("UPDATE client_submissions SET execution_owner=NULL, "
                                 "native_inputs=json_set(native_inputs,'$[0].attempt_id','unrelated') "
                                 "WHERE session_id=? AND request_id=?", (parent, steer.request_id))
            elif damage in {"confirmed-member-owner", "confirmed-missing-owner"}:
                await tx.execute("UPDATE client_submissions SET execution_owner=? WHERE session_id=? AND request_id=?",
                                 ("other" if damage == "confirmed-member-owner" else None, parent, steer.request_id))
            elif damage == "opening-owner":
                await tx.execute("UPDATE client_submissions SET execution_owner='other' WHERE session_id=? AND request_id=?",
                                 (parent, owner))
            elif damage in {"write-order", "confirmed-write-order"}:
                await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].write_order',3) "
                                 "WHERE session_id=? AND request_id=?", (parent, steer.request_id))
            else:
                ledger, native = (owner, "other") if damage == "ledger-owner" else ("other", owner)
                await tx.execute(
                    "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_owner,native_inputs) "
                    "SELECT session_id,'extra','extra','extra',?,json_set(native_inputs,'$[0].input_id','extra',"
                    "'$[0].owner_request_id',?,'$[0].rpc_id','extra-rpc','$[0].write_order',3,'$[0].attempt_id','unrelated') "
                    "FROM client_submissions WHERE session_id=? AND request_id=?", (ledger, native, parent, steer.request_id),
                )
        if damage == "confirmed-native-only":
            # The roster alone cannot associate this correction with an
            # attempt. Loading the opening on the same page cannot change that.
            user_id = (await db.get_agent(agent))["user_id"]
            page = await db.read_message_export(parent, user_id)
            member, = [row for row in page.messages if row.content == "Original correction"]
            assert "acp_history_observation" not in member.tool_input
            single = await db.read_message_export(
                parent, user_id, snapshot=page.snapshot, after_seq=member.seq - 1, limit=1,
            )
            assert single.messages == [member]
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].attempt_id',?) "
                                 "WHERE session_id=? AND request_id=?", (end["attempt_id"], parent, steer.request_id))
        if damage in {"native-owner", "ledger-owner", "confirmed-native-owner"}:
            assert set(await db.read_acp_history_members(parent, root, None)) == set(observed)
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                assert verify_main(stored) == CURRENT_VERSION
            if was_confirmed:
                exported = await client.get(f"/api/sessions/{parent}/message-export")
                assert exported.status_code == 200, exported.text
                states = {obs["request_id"]: obs["state"] for row in exported.json()["messages"]
                          if (obs := (row.get("tool_input") or {}).get("acp_history_observation"))}
                assert states == dict.fromkeys(observed, "confirmed")
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].attempt_id',?) "
                                 "WHERE session_id=? AND request_id='extra'", (end["attempt_id"], parent))
        candidates = await db.read_acp_history_members(parent, root, None)
        confirmed = await db.confirm_acp_history_members(
            parent, root, None, observed, require_current=ConfigurationGuard(lambda: None),
        )
        assert not candidates and not confirmed, (list(candidates or {}), confirmed)
        url = f"/api/sessions/{parent}/handoff-draft"
        if damage == "link-and-budget":
            earlier = (await client.get(url, params={"request_id": owner})).json()
            existing = await _conversation(client, work, agent, handoff_source=earlier["source"])
            # A later result on the same root exceeds the 256 KiB terminal limit.
            async with db.transaction(write=True) as tx:
                await tx.execute(
                    "INSERT INTO messages(session_id,seq,role,type,content,terminal_request_id,tool_input) "
                    "SELECT session_id,seq+1,'system','result',json_object('request_id','later','message',?),"
                    "'later',json_object('acp_input_group',json_object('root_session_id',?)) "
                    "FROM messages WHERE session_id=? AND terminal_request_id=?",
                    ("x" * 262145, root, parent, owner),
                )
        if damage in {"native-owner", "ledger-owner", "opening-owner", "confirmed-native-owner"}:
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="ACP"):
                    verify_main(stored)
        draft = (await client.get(url, params={"request_id": owner})).json()
        if damage == "opening-owner":
            assert "Handoff is blocked" in draft["prompt"]
        else:
            assert draft["acp_history_unverified"] == sorted(observed)
        if mode == "group-install":
            assert "answer could not be verified" in draft["prompt"]
            result = await db.read_session_result(parent, owner)
            assert result.missing == "answer_reference_invalid" and result.outcome.status == "success"
        if damage == "link-and-budget":
            assert "The read budget was reached" in draft["prompt"]
            assert all(f"Request `{key}`: native history installation is unknown" in draft["prompt"] for key in observed)
            child = await _conversation(client, work, agent, handoff_source=draft["source"])
            detail = (await client.get(f"/api/sessions/{child}?view=browser")).json()
            assert detail["acp_history_unverified"] == sorted(observed)
            assert "The read budget was reached" in detail["fork_prefilled_prompt"]
            assert earlier["source"] != draft["source"]
            for target in (existing, child):
                receipt = (await client.post(f"/api/sessions/{target}/submissions", json={
                    "client_request_id": "limited", "content": "Review after partial history",
                    "expected_backend": BACKEND, "handoff_source": draft["source"],
                })).json()
                assert not receipt["accepted"] and receipt["code"] == "handoff_read_budget_exceeded", receipt
                assert await db.get_client_submission(target, "limited") is None
            assert not any(frame.get("prompt") == "Review after partial history" for frame in _wire(work))
        if was_confirmed:
            # The user page must stand on its own, even when the terminal
            # on a later page cannot be exported as a verified answer.
            user_id = (await db.get_agent(agent))["user_id"]
            page = await db.read_message_export(parent, user_id, limit=1)
            remaining = set(observed)
            while remaining:
                row, = page.messages
                if row.role == "user":
                    request = row.tool_input["request_context"]["request_id"]
                    state = row.tool_input.get("acp_history_observation")
                    assert state and state["request_id"] == request and state["state"] == "unknown", (request, state)
                    assert state["attempt_id"] == end["attempt_id"]
                    remaining.remove(request)
                if remaining:
                    assert page.has_more and page.next_after_seq is not None
                    page = await db.read_message_export(
                        parent, user_id, snapshot=page.snapshot, after_seq=page.next_after_seq, limit=1,
                    )
        if was_confirmed and damage != "confirmed-wrong-tail":
            duplicate = await client.post(f"/api/sessions/{parent}/duplicate", json={})
            assert duplicate.status_code == 201, duplicate.text
            exported = await client.get(f"/api/sessions/{parent}/message-export")
            assert exported.status_code == 200, exported.text
            messages = exported.json()["messages"]
            imported = await client.post("/api/sessions/import", json={
                "backend": BACKEND, "agent_id": agent, "working_dir": str(work),
                "typed_transcript": True, "messages": messages,
            })
            assert imported.status_code == 201, imported.text
            assert duplicate.json()["acp_history_unverified"] == sorted(observed)
            for rows in (messages, await db.load_messages(duplicate.json()["id"]), await db.load_messages(imported.json()["id"])):
                states = {obs["request_id"]: obs["state"] for row in rows
                          if (obs := (row.get("tool_input") or {}).get("acp_history_observation"))}
                assert states == dict.fromkeys(observed, "unknown")
            for target in (duplicate.json()["id"], imported.json()["id"]):
                copied = (await client.get(f"/api/sessions/{target}/handoff-draft")).json()
                assert copied["acp_history_unverified"] == sorted(observed)
        # Public receipts omit an installation whose write order no longer
        # matches. Check the persisted commitments, including that row.
        async with db.transaction(write=False) as tx:
            saved = await tx.fetch_all(
                "SELECT request_id,json_extract(payload,'$.acp_history_installation') FROM client_submissions "
                "WHERE session_id=? AND request_id IN (SELECT value FROM json_each(?))",
                (parent, json.dumps(list(observed))),
            )
        assert {key: json.loads(raw) for key, raw in saved} == {key: item.model_dump() for key, item in observed.items()}


async def test_acp_duplicate_checks_original_group_after_restart(acp_installation):
    boot, db, work, agent_id = acp_installation
    managers = []
    (work / "save-group-install").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        await _send(socket, parent, "opening", "fixture steering marked group-install")
        await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "assistant_delta")
        steer = await _steer(managers[0], parent, "steer", "Same correction")
        frames = await _events(socket, lambda event: event.get("session_id") == parent
                               and event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "success"
        assert (await db.get_client_submission(parent, "steer"))["delivery_state"] == "unknown"

    assert not any("load_mcp_servers" in frame for frame in _wire(work))
    async with boot(previous_writers_retired=True) as (client, _):
        result = await client.post(f"/api/sessions/{parent}/duplicate", json={})
        assert result.status_code == 201, result.text
        assert result.json()["acp_history_unverified"] == []
        source = await db.get_client_submission(parent, "steer")
        assert source["payload"]["acp_history_installation"]["state"] == "confirmed"
        assert source["delivery_state"] == "unknown"
        copied = next(message for message in await db.load_messages(result.json()["id"])
                      if message["role"] == "user" and message["content"] == "Same correction")
        assert copied["tool_input"]["copied_input"]["delivery_state"] == "unknown"
        observed = copied["tool_input"]["acp_history_observation"]
        assert observed["state"] == "confirmed" and observed["request_id"] == steer.request_id
        assert "fingerprint" not in observed
        assert (await db.read_session_result(result.json()["id"], steer.request_id)).missing == "input_unconfirmed"
        assert (await client.post(f"/api/sessions/{parent}/duplicate", json={})).status_code == 201
        binding = (await client.get(f"/api/sessions/{parent}/handoff-draft")).json()["source"]
        pending = await _conversation(client, work, agent_id, handoff_source=binding)

        source_row = next(row for row in await db.load_messages(parent) if row["content"] == "Same correction")
        bad_observation = observed | {"state": "invalid"}
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_history_observation',json(?)) "
                             "WHERE session_id=? AND seq=?", (json.dumps(bad_observation), parent, source_row["seq"]))
        try:
            with pytest.raises(RuntimeRecordError):
                await db.load_messages(parent)
            with pytest.raises(RuntimeRecordError):
                await db.snapshot_fork_messages(parent, source_row["seq"])
        finally:
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_history_observation') "
                                 "WHERE session_id=? AND seq=?", (parent, source_row["seq"]))

        async with db.transaction(write=True) as tx:
            raw, = await tx.fetch_one("SELECT payload FROM client_submissions WHERE request_id=?", (steer.request_id,))
            earlier = json.loads(raw)["acp_history_installation"] | {"state": "unknown"}
            malformed = '{"acp_history_installation":' + json.dumps(earlier) + "," + raw[1:]
            await tx.execute("UPDATE client_submissions SET payload=? WHERE request_id=?", (malformed, steer.request_id))
        try:
            after = await db.get_client_submission(parent, "steer")
            assert "acp_history_installation" not in after["payload"]
            assert after["delivery_state"] == "unknown"
            assert (await client.get(f"/api/sessions/{parent}/handoff-draft")).status_code == 409
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP history installation evidence"):
                    verify_main(stored)
        finally:
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE client_submissions SET payload=? WHERE request_id=?", (raw, steer.request_id))
    assert [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame] == [[]]
    backup_path = work.parent / "acp-history-roundtrip.sqlite"
    account_id = (await db.get_agent(agent_id))["user_id"]
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored, closing(sqlite3.connect(backup_path)) as backup:
        stored.backup(backup)
        assert verify_main(backup) == CURRENT_VERSION
        backup.row_factory = sqlite3.Row
        account = read_account(backup, account_id, key=settings.master_key)
        assert {"sessions", "messages", "client_submissions"}.isdisjoint(account)
    restored = Database(str(backup_path))
    await restored.initialize()
    try:
        async with boot(database=restored, previous_writers_retired=True) as (client, _):
            detail = (await client.get(f"/api/sessions/{pending}?view=browser")).json()
            assert detail["handoff_source"] == binding
            assert (await client.get(f"/api/sessions/{parent}/handoff-draft")).json()["source"] == binding
        restored_member = await restored.get_client_submission(parent, "steer")
        assert restored_member["payload"]["acp_history_installation"]["state"] == "confirmed"
        assert restored_member["delivery_state"] == "unknown"
        assert (await restored.read_session_result(parent, steer.request_id)).missing == "input_unconfirmed"
    finally:
        await restored.close()
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
        assert verify_main(stored) == CURRENT_VERSION
        stored.execute(
            "UPDATE client_submissions SET payload=json_set(payload,'$.acp_history_installation.opening_rpc_id','wrong') "
            "WHERE session_id=? AND request_id=?", (parent, steer.request_id),
        )
        with pytest.raises(RuntimeError, match="invalid ACP history installation evidence"):
            verify_main(stored)


@pytest.mark.parametrize("verified", [True, False])
async def test_partial_rewind_verifies_retained_members_and_typed_history_preserves_the_observation(
    acp_installation, verified,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    (work / "save-group-install").touch()
    (work / "two-install-members").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        await _send(socket, parent, "opening", "fixture steering marked group-install")
        await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "assistant_delta")
        first = await _steer(managers[0], parent, "first", "Retain this steer")
        last = await _steer(managers[0], parent, "last", "Replace this steer")
        terminal = (await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "result"
                                  and event.get("terminal")))[-1]
        target = next(message for message in await db.load_messages(parent)
                      if (message["tool_input"] or {}).get("request_context", {}).get("request_id") == last.request_id)

    if not verified:
        (work / "group-install-case").write_text("earlier-tail")
    expected = [] if verified else sorted([terminal["request_id"], first.request_id])
    async with boot(previous_writers_retired=True) as (client, _):
        rewind = await client.post(f"/api/sessions/{parent}/fork", json={"rewind_to_msg_seq": target["seq"]})
        assert rewind.status_code == 201, rewind.text
        branch = rewind.json()["id"]
        assert rewind.json()["acp_history_unverified"] == expected
        assert (await db.get_client_submission(parent, "last"))["payload"]["acp_history_installation"]["state"] == "unknown"
        assert (await client.delete(f"/api/sessions/{parent}", params={"archived_only": True})).is_success
        export = await client.get(f"/api/sessions/{branch}/message-export")
        assert export.status_code == 200, export.text
        imported = await client.post("/api/sessions/import", json={
            "name": "Archived ACP group prefix", "agent_id": agent_id, "backend": BACKEND, "working_dir": str(work),
            "typed_transcript": True, "messages": export.json()["messages"],
        })
        assert imported.status_code == 201, imported.text
        imported_id = imported.json()["id"]
        copy = await client.post(f"/api/sessions/{imported_id}/duplicate", json={})
        assert copy.status_code == 201, copy.text
        for copied_id in (branch, imported_id, copy.json()["id"]):
            row = next(message for message in await db.load_messages(copied_id) if message["content"] == "Retain this steer")
            assert row["tool_input"]["acp_history_observation"]["state"] == ("confirmed" if verified else "unknown")
            assert (await db.read_session_result(copied_id, first.request_id)).missing in {"input_unconfirmed", "terminal_missing"}
            draft = (await client.get(f"/api/sessions/{copied_id}/handoff-draft")).json()
            assert draft["acp_history_unverified"] == expected
            assert last.request_id not in draft["prompt"]
            assert all(request in draft["prompt"] for request in expected)
            assert draft["source"]["request_id"] is None
            assert await db.get_submission_for_request(copied_id, first.request_id) is None
            path = f"/api/agents/{agent_id}/sessions" if copied_id == branch else "/api/sessions"
            created = await client.post(path, json={
                **({} if copied_id == branch else {"agent_id": agent_id}), "backend": BACKEND,
                "working_dir": draft["working_dir"], "handoff_source": draft["source"],
            })
            assert created.status_code == 201, created.text
            assert created.json()["fork_prefilled_prompt"] == draft["prompt"]
            assert created.json()["acp_history_unverified"] == expected
            detail = (await client.get(f"/api/sessions/{created.json()['id']}?view=browser")).json()
            assert detail["acp_history_unverified"] == expected and not detail["messages"]
        # A new local ledger entry can reuse a historical number. A second copy
        # must preserve the original member even without its carrier terminal.
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_owner) "
                "VALUES (?,'new-local','',?,?)", (branch, first.request_id, first.request_id),
            )
        # An unresolved local opening blocks replay, even with a copied ID.
        blocked = await client.post(f"/api/sessions/{branch}/duplicate", json={})
        assert blocked.status_code == 409 and blocked.json()["detail"]["reason"] == "input_history_unconfirmed"
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET execution_state='withdrawn' WHERE session_id=? AND client_id='new-local'",
                (branch,),
            )
        again = await client.post(f"/api/sessions/{branch}/duplicate", json={})
        assert again.status_code == 201, again.text
        copied_again = again.json()["id"]
        member = next(row["tool_input"] for row in await db.load_messages(copied_again)
                      if row["content"] == "Retain this steer")
        assert member["copied_input"]["source_session_id"] == parent
        assert member["copied_input"]["execution_owner"] == terminal["request_id"]
        repeated = (await client.get(f"/api/sessions/{copied_again}/handoff-draft")).json()
        assert repeated["acp_history_unverified"] == expected
        assert "Conflicting history" not in repeated["prompt"]
        assert await db.get_submission_for_request(copied_again, first.request_id) is None
    assert [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame] == [[]]


async def test_acp_export_watermark_excludes_later_group_terminal(acp_installation):
    boot, db, work, agent_id = acp_installation
    managers = []
    user_id = (await db.get_agent(agent_id))["user_id"]
    (work / "hold-group-install-terminal").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        await _send(socket, parent, "opening", "fixture steering marked group-install")
        await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "assistant_delta")
        steer = await _steer(managers[0], parent, "steer", "Steer before the export watermark")
        await _events(socket, lambda event: event["type"] == "user_message"
                      and (event.get("tool_input") or {}).get("request_context", {}).get("request_id") == steer.request_id)
        page = await db.read_message_export(parent, user_id, limit=1)
        assert page.has_more and page.next_after_seq is not None
        (work / "release-group-install-terminal").touch()
        await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        saved = await db.read_message_export(parent, user_id, snapshot=page.snapshot, after_seq=page.next_after_seq)
        current = await db.read_message_export(parent, user_id)
        old, = [message for message in saved.messages if message.content == "Steer before the export watermark"]
        new, = [message for message in current.messages if message.content == old.content]
        assert "acp_history_observation" not in old.tool_input
        assert new.tool_input["acp_history_observation"]["state"] == "unknown"


@pytest.mark.parametrize("case", ["earlier-tail", "earlier-tail-mixed", "earlier-tail-split"])
async def test_retroactive_history_refuses_prefix_when_tail_appears_before_opening(
    acp_installation, case,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    (work / "save-group-install").touch()
    (work / "two-install-members").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "opening", "fixture steering marked group-install")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        first = await _steer(managers[0], sid, "first", "First correction")
        last = await _steer(managers[0], sid, "last", "Last correction")
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "success"

    (work / "group-install-case").write_text(case)
    async with boot(previous_writers_retired=True) as (client, _):
        duplicate = await client.post(f"/api/sessions/{sid}/duplicate", json={})
        assert duplicate.status_code == 201, duplicate.text
        expected = sorted([terminal["request_id"], first.request_id, last.request_id])
        assert duplicate.json()["acp_history_unverified"] == expected
        copied = [row["tool_input"]["acp_history_observation"] for row in await db.load_messages(duplicate.json()["id"])
                  if (row["tool_input"] or {}).get("acp_history_observation")]
        assert sorted(item["request_id"] for item in copied) == expected
        assert {item["state"] for item in copied} == {"unknown"}
        for request in expected:
            saved = await db.get_submission_for_request(sid, request)
            assert saved["payload"]["acp_history_installation"]["state"] == "unknown"
            assert saved["native_inputs"][0]["stop_reason"] == "end_turn"
    assert [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame] == [[]]


async def test_handoff_history_keeps_origins_and_attempts_separate(acp_installation):
    boot, _, work, agent = acp_installation
    async with boot() as (client, _):
        for origin, attempt, conflict in (("other", "one", False), ("parent", "two", False), ("parent", "one", True)):
            messages = []
            for seq, (source, run, state) in enumerate([
                ("parent", "one", "unknown"), ("parent", "one", "unknown"), (origin, attempt, "confirmed"),
            ]):
                observation = {"kind": "antigravity_history_installation", "version": 1, "source_session_id": source,
                               "request_id": "shared", "attempt_id": run, "state": state}
                messages.append({"seq": seq, "role": "user", "type": "text", "content": "Saved context",
                                 "tool_input": {"acp_history_observation": observation}})
            imported = await client.post("/api/sessions/import", json={
                "name": "Mixed origins", "agent_id": agent, "backend": BACKEND, "working_dir": str(work),
                "typed_transcript": True, "messages": messages,
            })
            assert imported.status_code == 201, imported.text
            draft = (await client.get(f"/api/sessions/{imported.json()['id']}/handoff-draft")).json()
            assert draft["acp_history_unverified"] == ["shared"]
            assert draft["prompt"].count("Request `shared`") == 1
            assert ("Conflicting history observations" in draft["prompt"]) == conflict
        assert not _wire(work)


async def test_typed_steer_observation_requires_a_distinct_opening(acp_installation):
    boot, _, work, agent = acp_installation
    async with boot() as (client, _):
        for owner, expected in (("member", ["member"]), ("opening", [])):
            fields = {
                "acp_history_observation": {"kind": "antigravity_history_installation", "version": 1,
                    "source_session_id": "parent", "request_id": "member", "attempt_id": "attempt", "state": "confirmed"},
                "native_steer_group": {"request_id": owner, "input_id": "member",
                                       "attempt_id": "attempt", "input_group_id": "rpc"},
            }
            imported = await client.post("/api/sessions/import", json={
                "name": "Typed member", "agent_id": agent, "backend": BACKEND, "working_dir": str(work),
                "typed_transcript": True, "messages": [{"seq": 0, "role": "user", "type": "text",
                                                        "content": "Correction", "tool_input": fields}],
            })
            assert imported.status_code == 201, imported.text
            base = f"/api/sessions/{imported.json()['id']}"
            draft = (await client.get(f"{base}/handoff-draft")).json()
            assert draft["acp_history_unverified"] == expected
            assert ("Conflicting history" in draft["prompt"]) == bool(expected)
            duplicate = await client.post(f"{base}/duplicate", json={})
            assert duplicate.status_code == 201, duplicate.text
            assert duplicate.json()["acp_history_unverified"] == expected


async def test_ambiguous_observation_outside_recent_window_blocks_handoff(acp_installation):
    boot, db, work, agent = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent)
        claim = json.dumps({"kind": "antigravity_history_installation", "version": 1, "source_session_id": "origin",
                            "request_id": "old", "attempt_id": "attempt", "state": "unknown"})
        async with db.transaction(write=True) as tx:
            await tx.execute_many("INSERT INTO messages(session_id,seq,role,type,content) VALUES (?,?,'user','text','\"row\"')",
                                  [(sid, seq) for seq in range(66)])
        for raw in ('{"acp_history_observation":null,"acp_history_observation":' + claim + '}',
                    '{"acp_history_observation":' + claim + ',"acp_history_observation":null}'):
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=0", (raw, sid))
            result = await client.get(f"/api/sessions/{sid}/handoff-draft")
            assert result.status_code == 409 and result.json()["detail"]["code"] == "invalid_runtime_record"


async def test_acp_history_claim_does_not_reinterpret_old_extension_or_accept_duplicate_state(acp_installation):
    boot, db, work, agent_id = acp_installation
    message = {"seq": 0, "role": "user", "type": "text", "content": "Retained v18 extension"}
    legacy = {"acp_history_observation": {"state": "ordinary historical data"}}
    user_id = (await db.get_agent(agent_id))["user_id"]
    async with boot() as (client, _):
        imported = await client.post("/api/sessions/import", json={
            "name": "v18 extension", "agent_id": agent_id, "backend": BACKEND, "working_dir": str(work),
            "typed_transcript": True, "messages": [message | {"tool_input": legacy}],
        })
        assert imported.status_code == 201, imported.text
        sid = imported.json()["id"]
        saved, = await db.load_messages(sid)
        assert saved["tool_input"] == legacy
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            assert verify_main(stored) == CURRENT_VERSION
        claim = json.dumps({"kind": "antigravity_history_installation", "version": 1, "source_session_id": sid,
                            "request_id": "original", "attempt_id": "attempt", "state": "confirmed"})
        marked = '{"acp_history_observation":' + claim
        duplicate_keys = ('{"acp_history_observation":{"state":"unknown",' + claim[1:] + "}",
                          marked + ',"acp_history_observation":null}')
        for raw in (*duplicate_keys, marked + ',"extension":NaN}',
                    marked.replace("acp_history_observation", r"acp_history_\u006fbservation") + ',"extension":Infinity}',
                    marked + ',"extension":}', marked[:-1] + ',"field":}}',
                    '{"damaged":,' + marked[1:] + '}', '{"acp_history_observation":{"damaged":,' + claim[1:] + '}'):
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=?", (raw, sid))
            with pytest.raises(RuntimeRecordError):
                await db.load_messages(sid)
            if raw in duplicate_keys:
                with pytest.raises(RuntimeRecordError):
                    await db.snapshot_fork_messages(sid, saved["seq"])
            assert (await client.get(f"/api/sessions/{sid}/message-export")).status_code == 409
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP history installation evidence"):
                    verify_main(stored)
                stored.row_factory = sqlite3.Row
                with pytest.raises(RuntimeError, match="invalid ACP history installation evidence"):
                    read_account(stored, user_id, key=settings.master_key)
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=?", (json.dumps(legacy), sid))


@pytest.fixture(scope="module")
def _history_snapshots():
    # One immutable image per group and worker. Never retain a live installation.
    return {}


def _check_import(path, work, user_id, agent_id, sid, name):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as stored:
        owner, = stored.execute(
            "SELECT u.dek_wrapped, u.extra_roots, s.working_dir, s.name, s.backend, a.backend "
            "FROM sessions s JOIN agents a ON a.id=s.agent_id AND a.user_id=s.user_id "
            "JOIN users u ON u.id=s.user_id WHERE s.id=? AND a.id=? AND u.id=?",
            (sid, agent_id, user_id),
        )
        assert unwrap_dek(owner[0], key=settings.master_key)
        assert json.loads(owner[1]) == [str(work)]
        assert owner[2:] == (str(work), name, BACKEND, BACKEND)
        assert stored.execute(
            "SELECT seq, role, type, content, tool_input FROM messages WHERE session_id=?", (sid,),
        ).fetchall() == [(0, "user", "text", json.dumps("Message"), None)]


@pytest.fixture
async def _history_copy(request, _history_snapshots, tmp_path, stable_test_master_key):
    image, user_id, agent_id, sid = _history_snapshots[request.node.originalname]
    work = tmp_path / "work"
    work.mkdir()
    path = tmp_path / "product.sqlite"
    path.write_bytes(image)
    db = Database(str(path))
    try:
        await db.initialize()
        async with db.transaction(write=True) as tx:
            account = await tx.execute("UPDATE users SET extra_roots=? WHERE id=?", (json.dumps([str(work)]), user_id))
            session = await tx.execute(
                "UPDATE sessions SET working_dir=? WHERE id=? AND agent_id=? AND user_id=?",
                (str(work), sid, agent_id, user_id),
            )
            assert account.rowcount == session.rowcount == 1
        yield db, work, user_id, agent_id, sid
    finally:
        await db.close()


@pytest.fixture
def offline_history(request, _history_snapshots, tmp_path):
    # Select the writer during setup so initialization and retirement remain fixture failures.
    group = request.node.originalname
    if group in _history_snapshots:
        db, work, user_id, agent_id, sid = request.getfixturevalue("_history_copy")

        @asynccontextmanager
        async def copy_history(name):
            _check_import(tmp_path / "product.sqlite", work, user_id, agent_id, sid, name)
            yield db, work, user_id, sid

        return copy_history

    boot, db, work, agent_id = request.getfixturevalue("acp_installation")

    @asynccontextmanager
    async def import_history(name):
        user_id = (await db.get_agent(agent_id))["user_id"]
        async with boot() as (client, _):
            imported = await client.post("/api/sessions/import", json={
                "name": name, "agent_id": agent_id, "backend": BACKEND, "working_dir": str(work),
                "typed_transcript": True, "messages": [{"seq": 0, "role": "user", "type": "text", "content": "Message"}],
            })
            assert imported.status_code == 201, imported.text
            sid = imported.json()["id"]
        # The writer may still have committed pages in its WAL.
        backup = tmp_path / "import.sqlite"
        with closing(sqlite3.connect(backup)) as target:
            # Cancellation must not close the target while the driver is still writing.
            await complete_cleanup(db.conn.backup(target))
        _check_import(backup, work, user_id, agent_id, sid, name)
        _history_snapshots[group] = (backup.read_bytes(), user_id, agent_id, sid)
        yield db, work, user_id, sid

    return import_history


@asynccontextmanager
async def _rewrite_acp_history(db: Database, work: Path, sid: str, storage_type: str, raw: bytes):
    async with db.transaction(write=True) as tx:
        updated = await tx.execute(
            f"UPDATE messages SET tool_input=CAST(? AS {storage_type}) WHERE session_id=? AND seq=0",
            (raw, sid),
        )
        assert updated.rowcount == 1

    # Check the committed bytes on the readers' connection without decoding damaged TEXT.
    path = work.parent / "product.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as stored:
        row = stored.execute(
            "SELECT typeof(tool_input), CAST(tool_input AS BLOB) FROM messages WHERE session_id=? AND seq=0",
            (sid,),
        ).fetchone()
        assert row == (storage_type.lower(), raw)
        yield stored


_HISTORY_DAMAGE = [
    pytest.param(b"\xff", "field", "utf-8", "", id="field"),
    pytest.param(b"\xff", "suffix", "utf-8", "", id="suffix"),
    pytest.param(b"\xff", "prefix", "utf-8", "", id="prefix"),
    pytest.param(b"\xff\xfe", "prefix", "utf-8", "", id="fake-bom"),
    pytest.param(('"' + "\ufeff[" * 2048).encode(), "prefix", "utf-8", "\ufeff",
                 id="many-boms-before-declaration"),
    pytest.param(b"\xff", "prefix", "utf-16-le", "\ufeff", id="real-utf16le-bom"),
    pytest.param(b"\xff", "prefix", "utf-16-be", "\ufeff", id="real-utf16be-bom"),
    pytest.param(b"{\x00", "prefix", "utf-16-le", "\ufeff", id="bom-after-partial-object"),
    pytest.param(b"{\x00", "prefix", "utf-32-be", "\ufeff", id="utf32-bom-after-utf16-object"),
    pytest.param(b"[\x00", "prefix", "utf-32-be", "\ufeff", id="utf32-bom-after-utf16-array"),
    pytest.param(b"[\x00", "prefix", "utf-32-le", "\ufeff", id="utf32le-bom-after-utf16-array"),
    pytest.param("[]".encode("utf-32-le"), "prefix", "utf-32-le", "\ufeff", id="bom-after-closed-array"),
    pytest.param(b'[{"legacy":0]', "prefix", "utf-8", "\ufeff", id="bom-after-array-with-unclosed-object"),
    pytest.param('[{"legacy":0]'.encode("utf-32-le"), "prefix", "utf-32-le", "\ufeff",
                 id="wide-bom-after-array-with-unclosed-object"),
    pytest.param('{"legacy":[0}'.encode("utf-32-be"), "prefix", "utf-32-be", "\ufeff",
                 id="wide-bom-after-object-with-unclosed-array"),
    pytest.param(b'{\x00"\x00\x00\x00', "prefix", "utf-32-le", "\ufeff", id="utf32le-bom-after-partial-quote"),
    pytest.param(b'{\x00\x00\x00\x00"', "prefix", "utf-32-be", "\ufeff", id="utf32be-bom-after-partial-quote"),
    pytest.param(b'{\x00"\x00\x00\x00', "prefix-and-missing-value", "utf-32-le", "\ufeff",
                 id="missing-value-after-partial-quote"),
    pytest.param(b"\xff\xff", "prefix", "utf-16-le", "", id="utf16-without-bom"),
    pytest.param(b"\xff\xff\xff", "prefix", "utf-32-le", "\ufeff", id="real-utf32le-bom"),
    pytest.param(b"\xff", "prefix", "utf-32-be", "\ufeff", id="real-utf32be-bom"),
    pytest.param(b"\x00", "prefix", "utf-16-le", "\ufeff", id="nul-before-utf16le-bom"),
    pytest.param(b"\x00\x00\x00", "prefix", "utf-32-le", "\ufeff", id="nul-before-utf32le-bom"),
    pytest.param(b"\x00", "prefix", "utf-16-le", "", id="nul-before-utf16le-container"),
    pytest.param(b"\x00\x00\x00", "prefix", "utf-32-le", "", id="nul-before-utf32le-container"),
    pytest.param(b"\x00", "prefix-and-missing-value", "utf-16-le", "", id="utf16le-incomplete"),
    pytest.param(b"\x00\x00\x00", "prefix-and-missing-value", "utf-32-le", "", id="utf32le-incomplete"),
    pytest.param(b"", "leading-comma", "utf-16-le", "", id="utf16le-leading-comma"),
    pytest.param(b"", "leading-comma", "utf-32-be", "", id="utf32be-leading-comma"),
    pytest.param(b"\x00\x00\x00", "leading-comma", "utf-32-le", "", id="nul-and-leading-comma"),
    pytest.param(b"", "nested-bom", "utf-8", "", id="bom-before-value"),
    pytest.param(b"", "nested-bom", "utf-16-le", "\ufeff", id="wide-bom-before-value"),
    pytest.param(b"", "unmatched-close-before-observation", "utf-8", "", id="unmatched-close-before-observation"),
    pytest.param(b"", "unmatched-close-before-observation", "utf-32-le", "", id="wide-unmatched-close-before-observation"),
    pytest.param(b"", "unmatched-close-before-kind", "utf-8", "", id="unmatched-close-before-kind"),
    pytest.param(b"", "array-bom", "utf-8", "", id="bom-before-array-value"),
    pytest.param(b"", "array-bom", "utf-32-be", "\ufeff", id="utf32-bom-before-array-value"),
]


def _damaged_history_pair(sid: str, damage: bytes, placement: str, codec: str, bom: str) -> tuple[bytes, bytes]:
    def damaged(raw: str) -> bytes:
        if placement == "prefix-and-missing-value":
            return damage + (bom + raw[:-1] + ',"damaged":}').encode(codec)
        if placement == "leading-comma":
            return damage + ("{," + raw[1:]).encode(codec)
        encoded = (bom + raw).encode(codec)
        if placement == "prefix":
            return damage + encoded
        if placement == "suffix":
            return encoded + damage
        if placement == "nested-bom":
            return (bom + raw.replace('":{', '":\ufeff{')).encode(codec)
        if placement == "unmatched-close-before-observation":
            return raw.replace('"acp_history_observation":{"kind"',
                               '"acp_history_observation":]\ufeff{"kind"', 1).encode(codec)
        if placement == "unmatched-close-before-kind":
            return raw.replace(':"antigravity_history_installation"', ':]"antigravity_history_installation"', 1).encode(codec)
        if placement == "array-bom":
            return (bom + raw.replace('":[{', '":[\ufeff{')).encode(codec)
        return b'{"old_extension":"private-fixture-' + damage + b'",' + encoded[1:]

    observation = {
        "kind": "antigravity_history_installation", "version": 1, "source_session_id": sid,
        "request_id": "request", "attempt_id": "attempt", "state": "confirmed",
    }
    claim = json.dumps({"ordinary": "中文", "ordinary_array": [{"value": "nested"}],
                        "acp_history_observation": observation},
                       ensure_ascii=False, separators=(",", ":"))
    shadow = json.dumps({"acp_history_observation": observation}, separators=(",", ":"))
    legacy = ('{"ordinary":"中文","acp_history_observation":{"state":"old field"},"legacy_nested":' + shadow
              + ',"legacy_array":[' + shadow + '],"legacy_quoted":' + json.dumps(shadow) + "}")
    return damaged(legacy), damaged(claim)


@pytest.mark.pure_rules
@pytest.mark.parametrize(("damage", "placement", "codec", "bom"), _HISTORY_DAMAGE)
def test_offline_acp_decode_distinguishes_damaged_claims_from_legacy(damage, placement, codec, bom):
    legacy, claim = _damaged_history_pair("source-session", damage, placement, codec, bom)
    assert decode_acp_history_observation(legacy, backend=BACKEND) is None
    with pytest.raises(RuntimeRecordError) as rejected:
        decode_acp_history_observation(claim, backend=BACKEND)
    assert str(rejected.value) == "invalid_acp_history_observation"


# Exercise both readers on representative committed bytes. Decode every variant above.
@pytest.mark.parametrize("storage_type", ["TEXT", "BLOB"])
@pytest.mark.parametrize(("damage", "placement", "codec", "bom"), [
    case for case in _HISTORY_DAMAGE if case.id in {
        "field", "utf16-without-bom", "real-utf32be-bom", "wide-unmatched-close-before-observation",
        "utf32-bom-after-utf16-object",
    }
])
async def test_offline_acp_observation_scan_handles_non_utf8_history(offline_history, storage_type, damage, placement, codec, bom):
    async with offline_history("Legacy history") as (db, work, user_id, sid):
        legacy, claim = _damaged_history_pair(sid, damage, placement, codec, bom)
        async with _rewrite_acp_history(db, work, sid, storage_type, legacy) as stored:
            assert verify_main(stored) == CURRENT_VERSION
            stored.row_factory = sqlite3.Row
            assert "messages" not in read_account(stored, user_id, key=settings.master_key)

        async with _rewrite_acp_history(db, work, sid, storage_type, claim) as stored:
            expected = "Primary database contains invalid ACP history installation evidence"
            with pytest.raises(RuntimeError) as rejected:
                verify_main(stored)
            assert str(rejected.value) == expected
            stored.row_factory = sqlite3.Row
            with pytest.raises(RuntimeError) as rejected:
                read_account(stored, user_id, key=settings.master_key)
            assert str(rejected.value) == expected


_NESTED_HISTORY = [
    pytest.param("utf-16-le", "[{},]", b"", id="utf16-trailing-comma"),
    pytest.param("utf-32-be", "[{},]", b"", id="utf32-trailing-comma"),
    pytest.param("utf-16-le", "[\ufeff{}]", b"", id="utf16-array-bom"),
    pytest.param("utf-32-be", "[\ufeff{}]", b"", id="utf32-array-bom"),
    pytest.param("utf-16-le", "[,{}]", b"", id="utf16-leading-comma"),
    pytest.param("utf-32-be", "[,{}]", b"", id="utf32-leading-comma"),
    pytest.param("utf-8", "[:\ufeff{}]", b"", id="utf8-array-bom-after-colon"),
    pytest.param("utf-32-le", "[:\ufeff{}]", b"", id="utf32le-array-bom-after-colon"),
    pytest.param("utf-32-be", "[:\ufeff{}]", b"", id="utf32be-array-bom-after-colon"),
    pytest.param("utf-32-le", "[{{,\ufeff{}}}]", b"", id="nested-array-element-bom"),
    pytest.param("utf-8", '[{{"legacy":0\ufeff{}', b"", id="bom-in-unclosed-array"),
    pytest.param("utf-32-le", '[{{"legacy":0\ufeff{}', b"", id="wide-bom-in-unclosed-array"),
    pytest.param("utf-32-be", '[[{{"legacy":0]\ufeff{}]', b"", id="wide-bom-after-inner-array"),
    pytest.param("utf-32-le", "[0}}\ufeff{}]", b"", id="wide-bom-after-unmatched-brace"),
    pytest.param("utf-8", '{{"legacy":]\ufeff{}}}', b"", id="bom-after-unmatched-close-in-field"),
    pytest.param("utf-32-be", '{{"legacy":]\ufeff{}}}', b"", id="wide-bom-after-unmatched-close-in-field"),
    pytest.param("utf-32-le", "[\ufeff{}]", b"{\x00", id="cross-prefix-array-le"),
    pytest.param("utf-32-be", "[\ufeff{}]", b"{\x00", id="cross-prefix-array-be"),
    pytest.param("utf-32-be", '{{"legacy":\ufeff{}}}', b"{\x00", id="cross-prefix-field"),
    pytest.param("utf-32-le", "quoted", b"{\x00", id="cross-prefix-quoted-bom"),
    pytest.param("utf-32-be", "quoted-field", b"{\x00", id="cross-prefix-quoted-field-bom"),
]


def _nested_history(sid: str, codec: str, document: str, prefix: bytes) -> bytes:
    nested = json.dumps({"acp_history_observation": {
        "kind": "antigravity_history_installation", "version": 1, "source_session_id": sid,
        "attempt_id": "attempt", "request_id": "request", "state": "confirmed",
    }})
    if document == "quoted":
        content = json.dumps("\ufeff" + nested, ensure_ascii=False)
    elif document == "quoted-field":
        content = json.dumps({"legacy": "\ufeff" + nested}, ensure_ascii=False)
    else:
        content = document.format(nested)
    return prefix + content.encode(codec)


@pytest.mark.pure_rules
@pytest.mark.parametrize(("codec", "document", "prefix"), _NESTED_HISTORY)
def test_offline_acp_decode_ignores_nested_observations(codec, document, prefix):
    raw = _nested_history("source-session", codec, document, prefix)
    assert decode_acp_history_observation(raw, backend=BACKEND) is None


@pytest.mark.parametrize("storage_type", ["TEXT", "BLOB"])
@pytest.mark.parametrize(("codec", "document", "prefix"), [
    case for case in _NESTED_HISTORY
    if case.id in {"utf16-array-bom", "wide-bom-after-unmatched-close-in-field", "cross-prefix-quoted-bom"}
])
async def test_offline_acp_recovery_keeps_damaged_wide_containers_in_scope(
    offline_history, storage_type, codec, document, prefix,
):
    async with offline_history("Legacy array") as (db, work, user_id, sid):
        raw = _nested_history(sid, codec, document, prefix)
        async with _rewrite_acp_history(db, work, sid, storage_type, raw) as stored:
            assert verify_main(stored) == CURRENT_VERSION
            stored.row_factory = sqlite3.Row
            assert "messages" not in read_account(stored, user_id, key=settings.master_key)


async def test_non_acp_readers_refuse_versioned_acp_history_observation(acp_installation):
    boot, db, work, agent_id = acp_installation
    user_id = (await db.get_agent(agent_id))["user_id"]
    async with boot() as (client, _):
        imported = await client.post("/api/sessions/import", json={
            "name": "Other backend", "agent_id": agent_id, "backend": "claude-code", "working_dir": str(work),
            "typed_transcript": True, "messages": [
                {"seq": seq, "role": "user", "type": "text", "content": f"Message {seq}"} for seq in range(2)
            ],
        })
        assert imported.status_code == 201, imported.text
        sid = imported.json()["id"]
        fields = {"acp_history_observation": {
            "kind": "antigravity_history_installation", "version": 1, "source_session_id": "agy-source",
            "request_id": "original", "attempt_id": "attempt", "state": "confirmed",
        }}
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=1", (json.dumps(fields), sid))
        first = await db.read_message_export(sid, user_id, limit=1)
        with pytest.raises(RuntimeRecordError):
            await db.load_messages(sid)
        with pytest.raises(RuntimeRecordError):
            await db.read_message_export(sid, user_id, snapshot=first.snapshot, after_seq=first.next_after_seq)
        with pytest.raises(RuntimeRecordError):
            await db.snapshot_fork_messages(sid, 1)
        assert (await client.get(f"/api/sessions/{sid}/message-export")).status_code == 409
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            with pytest.raises(RuntimeError, match="invalid ACP history installation evidence"):
                verify_main(stored)


@pytest.fixture
async def installation_peer(acp_peer, monkeypatch):
    # Group installation uses the fixture workspace and its own callback host.
    binary = acp_peer.parent / "agy"
    peer = PrivateModel(binary, monkeypatch, workspace=acp_peer)
    for driver in (AntigravityDriver, antigravity_history.AcpHistoryDriver):
        peer.track_driver(monkeypatch, driver, expected=(str(binary), *ACP_ARGS))
    yield
    await peer.retire()


@pytest.mark.parametrize("boundary", ["claim", "directory", "spawn", "initialize", "session/close", "session/load", "commit"])
async def test_history_probe_loses_authority_before_effect(
    acp_installation, monkeypatch, boundary,
):
    from server.sessions.owner import SessionOwner
    from server.sessions.owner_runtime import OwnHistoryProbe

    boot, db, work, agent = acp_installation
    managers = []
    (work / "save-group-install").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent)
        other = await _conversation(client, work, agent)
        await _send(socket, parent, "opening", "fixture steering marked group-install")
        await _events(socket, lambda e: e["type"] == "assistant_delta")
        await _steer(managers[0], parent, "steer", "Observe this group")
        await _events(socket, lambda e: e["type"] == "result" and e.get("terminal"))

    async with boot(managers.append, previous_writers_retired=True) as (client, _):
        draft = (await client.get(f"/api/sessions/{parent}/handoff-draft")).json()
        before = await db.get_client_submission(parent, "steer")
        start = len(_wire(work))
        claim = SessionOwner.call_runtime
        write = HarnessRun._write_control_frame
        start_run = HarnessRun.start
        spawn = asyncio.create_subprocess_exec
        confirm = db.confirm_acp_history_members
        lost = False
        admitted = []

        async def compete():
            nonlocal lost
            await db.update_session_field(other, claude_session_id=NATIVE_SESSION)
            lost = True

        async def before_claim(owner, command, *args, **kwargs):
            if not isinstance(command, OwnHistoryProbe):
                return await claim(owner, command, *args, **kwargs)
            nonlocal lost
            if boundary == "directory":
                user = owner.session.user_id
                await db.update_user_field(user, extra_roots="[]")
                lost = True
            if boundary == "claim":
                await compete()
            try:
                result = await claim(owner, command, *args, **kwargs)
            finally:
                if boundary == "directory":
                    await db.update_user_field(user, extra_roots=json.dumps([str(work)]))
            admitted.append(command.claimed)
            return result

        async def before_start(run, *args, **kwargs):
            if boundary == "spawn" and isinstance(run._driver, antigravity_history.AcpHistoryDriver):
                await compete()
            return await start_run(run, *args, **kwargs)

        async def observe_spawn(*args, **kwargs):
            if boundary == "spawn" and lost and tuple(args[1:]) == ACP_ARGS:
                pytest.fail("Lost authority before the history process started")
            return await spawn(*args, **kwargs)

        async def before_write(run, data, **kwargs):
            if isinstance(run._driver, antigravity_history.AcpHistoryDriver) and json.loads(data)["method"] == boundary:
                await compete()
            return await write(run, data, **kwargs)

        async def before_commit(*args, **kwargs):
            if boundary == "commit":
                await compete()
            return await confirm(*args, **kwargs)

        monkeypatch.setattr(SessionOwner, "call_runtime", before_claim)
        monkeypatch.setattr(HarnessRun, "start", before_start)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)
        monkeypatch.setattr(HarnessRun, "_write_control_frame", before_write)
        monkeypatch.setattr(db, "confirm_acp_history_members", before_commit)
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        assert lost
        assert admitted == [boundary not in {"claim", "directory"}]
        wire = _wire(work)[start:]
        methods = ["initialize", "session/close", "session/load"]
        count = {"session/close": 1, "session/load": 2, "commit": 3}.get(boundary, 0)
        assert [frame["method"] for frame in wire if "method" in frame] == methods[:count]
        assert not any(group_exists(frame["pid"]) for frame in wire)
        assert managers[-1].get_session(parent)._run.backend is None
        assert await db.get_client_submission(parent, "steer") == before
        detail = (await client.get(f"/api/sessions/{target}?view=browser")).json()
        assert detail["acp_history_unverified"] == draft["acp_history_unverified"]


@pytest.mark.parametrize("race", ["external", "directory", "save", "opening", "claim", "spawn", "session/close", "session/load"])
async def test_handoff_never_adopts_an_external_revision(acp_installation, monkeypatch, race):
    boot, db, work, agent = acp_installation
    # Reach the revision race even under parallel load. An expired optional
    # read during probe startup can skip confirmation and leave history unverified.
    monkeypatch.setattr("server.conversation_handoff._HANDOFF_READ_SECONDS", 1.0)
    managers = []
    (work / "save-group-install").touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent)
        await _send(socket, parent, "opening", "fixture steering marked group-install")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        await _steer(managers[0], parent, "steer", "Original correction")
        await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))

    async with boot(previous_writers_retired=True) as (client, address), connect(address) as socket:
        url = f"/api/sessions/{parent}/handoff-draft"
        source = (await client.get(url)).json()["source"]
        before = await db.get_client_submission(parent, "steer")
        confirm = db.confirm_acp_history_members
        if race == "opening":
            (work / "group-install-case").write_text("private-error")
            target = await _conversation(client, work, agent, handoff_source=source)
            (work / "group-install-case").unlink()
            prepare = OwnerRuntime._prepare_input
            resume = asyncio.Event()

            async def hold_opening(owner, configured, request, execution):
                if configured.id == target:
                    await resume.wait()
                return await prepare(owner, configured, request, execution)

            monkeypatch.setattr(OwnerRuntime, "_prepare_input", hold_opening)
            path = f"/api/sessions/{target}/submissions"
            try:
                opening = (await client.post(path, json={"content": "Keep edits", "expected_backend": BACKEND,
                    "client_request_id": "edited", "handoff_source": source})).json()
                assert opening["accepted"], opening
                await _conversation(client, work, agent, handoff_source=source)
            finally:
                resume.set()
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")
                          and event.get("request_id") == opening["request_id"])
            saved = (await client.get(path + "/edited")).json()
            assert saved["execution"]["reason_code"] == "handoff_source_changed"
            assert saved["execution"]["recoverable_input"] and saved["input"]["content"] == "Keep edits"
            assert not any(frame.get("prompt") == "Keep edits" for frame in _wire(work))
            assert (await client.get(url)).json()["source"] != source
            return

        if race in {"claim", "spawn", "session/close", "session/load"}:
            from server.sessions.owner import SessionOwner
            from server.sessions.owner_runtime import OwnHistoryProbe

            start = len(_wire(work))
            claim, write = SessionOwner.call_runtime, HarnessRun._write_control_frame
            admitted = []

            async def change_at_claim(owner, command, *args, **kwargs):
                if not isinstance(command, OwnHistoryProbe):
                    return await claim(owner, command, *args, **kwargs)
                if race == "claim":
                    assert await db.dismiss_client_submission(parent, "steer")
                result = await claim(owner, command, *args, **kwargs)
                admitted.append(command.claimed)
                if race == "spawn":
                    assert await db.dismiss_client_submission(parent, "steer")
                return result

            async def change_at_write(run, data, **kwargs):
                if json.loads(data).get("method") == race:
                    assert await db.dismiss_client_submission(parent, "steer")
                return await write(run, data, **kwargs)

            monkeypatch.setattr(SessionOwner, "call_runtime", change_at_claim)
            monkeypatch.setattr(HarnessRun, "_write_control_frame", change_at_write)
        elif race == "external":
            async def external_first(*args, **kwargs):
                # The same observation commits independently, then arrives again.
                for _ in range(2):
                    assert await confirm(*args, require_current=kwargs["require_current"])
                return await confirm(*args, **kwargs)

            monkeypatch.setattr(db, "confirm_acp_history_members", external_first)
        elif race == "directory":
            execute = Transaction.execute

            async def swap_during_confirmation(tx, sql, *args):
                cursor = await execute(tx, sql, *args)
                if "$.acp_history_installation.state" in sql and not (work.parent / "old").exists():
                    work.rename(work.parent / "old")
                    work.mkdir()
                return cursor

            monkeypatch.setattr(Transaction, "execute", swap_during_confirmation)
        else:
            save = db.save_session

            async def change_before_insert(**kwargs):
                assert await db.dismiss_client_submission(parent, "steer")
                return await save(**kwargs)

            monkeypatch.setattr(db, "save_session", change_before_insert)
        path = f"/api/agents/{agent}/sessions" if race == "save" else "/api/sessions"
        owner = {} if race == "save" else {"agent_id": agent}
        result = await client.post(path, json={**owner, "working_dir": str(work), "backend": BACKEND,
                                               "handoff_source": source})
        assert result.status_code == 409, result.text
        assert result.json()["detail"]["code"] == "handoff_source_changed"
        assert [row["id"] for row in (await client.get("/api/sessions")).json()] == [parent]
        saved = await db.get_client_submission(parent, "steer")
        assert saved["state_version"] == before["state_version"] + {"directory": 0, "save": 2}.get(race, 1)
        if race in {"claim", "spawn", "session/close", "session/load"}:
            assert admitted == [race != "claim"]
            assert saved["payload"]["acp_history_installation"]["state"] == "unknown"
            methods = [frame["method"] for frame in _wire(work)[start:] if "method" in frame]
            assert methods == ["initialize", "session/close"][:{"session/close": 1, "session/load": 2}.get(race, 0)]


@pytest.mark.parametrize("failure", ["timeout", "stop", "stop-before-commit", "probe5c", "private-error",
                                     "mixed-id", "extra-unkeyed-pair", "ambiguous-repeat", "none",
                                     "compact", "stop-before-spawn", "eof", "commit-timeout", "late-ack"])
async def test_acp_handoff_checks_and_reports_original_group_installation(
    installation_peer, acp_installation, caplog, monkeypatch, failure,
):
    boot, db, work, agent_id = acp_installation
    # Keep the optional draft read from expiring before it reports the history probe's result.
    monkeypatch.setattr("server.conversation_handoff._HANDOFF_READ_SECONDS", 1.0)
    managers = []
    (work / "save-group-install").touch()
    if failure in {"probe5c", "private-error", "mixed-id", "extra-unkeyed-pair", "ambiguous-repeat"}:
        (work / "group-install-case").write_text(failure)
    if failure == "probe5c":
        (work / "native-steer-cancelled").touch()
    if failure == "compact":
        (work / "advertise-compact").touch()
    if failure == "eof":
        (work / "history-load-eof").touch()
    closing_process, allow_commit = asyncio.Event(), asyncio.Event()
    if failure in {"stop-before-spawn", "eof"}:
        original_start = HarnessRun.start

        async def observe_retirement_first(run, *args, **kwargs):
            if isinstance(run._driver, antigravity_history.AcpHistoryDriver):
                if failure == "stop-before-spawn":
                    closing_process.set()
                    await allow_commit.wait()
                else:
                    try:
                        return await original_start(run, *args, **kwargs)
                    finally:
                        # Let Harness finish its EOF retirement before the
                        # source operation resumes and releases its reservation.
                        await run.wait_retirement()
            return await original_start(run, *args, **kwargs)

        monkeypatch.setattr(HarnessRun, "start", observe_retirement_first)
    if failure in {"stop-before-commit", "commit-timeout"}:
        confirm = db.confirm_acp_history_members

        async def confirm_after_stop(*args, **kwargs):
            closing_process.set()
            await allow_commit.wait()
            return await confirm(*args, **kwargs)

        monkeypatch.setattr(db, "confirm_acp_history_members", confirm_after_stop)
    if failure == "late-ack":
        execute, commit = Transaction.execute, Transaction.commit
        confirming = None

        async def find_confirmation(tx, sql, *args):
            nonlocal confirming
            if "$.acp_history_installation.state" in sql:
                confirming = tx
            return await execute(tx, sql, *args)

        async def delay_ack(tx, before_commit):
            result = await commit(tx, before_commit)
            if tx is confirming:
                # The worker already committed. Delay only the acknowledgement.
                await tx._wait(asyncio.sleep(2.1))
                closing_process.set()
            return result

        monkeypatch.setattr(Transaction, "execute", find_confirmation)
        monkeypatch.setattr(Transaction, "commit", delay_ack)
    caplog.set_level(logging.INFO, logger="server.harness.run")
    async with boot(managers.append, private_callbacks=True) as (client, address), connect(address) as socket:
        parent = await _conversation(client, work, agent_id)
        await _send(socket, parent, "opening", "fixture steering marked group-install")
        await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "assistant_delta")
        steer = await _steer(managers[0], parent, "steer", "The same correction may appear later")
        frames = await _events(socket, lambda event: event.get("session_id") == parent
                               and event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == ("interrupted" if failure == "probe5c" else "success")
        opening_id = frames[-1]["request_id"]
        if failure == "compact":
            compact = await client.post(f"/api/sessions/{parent}/submissions", json={
                "client_request_id": "compact", "expected_backend": BACKEND, "operation": {"kind": "compact"},
            })
            assert compact.is_success, compact.text
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))

    if failure == "compact":
        # A confirmed later operation shares the native history. Its terminal
        # does not prove that the process exited before standalone restart.
        last = await db.get_client_submission(parent, "compact")
        assert (last["execution_state"], last["delivery_state"]) == ("done", "confirmed")
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE client_submissions SET process_group=NULL WHERE session_id=? AND client_id='compact'",
                             (parent,))
        async with boot() as (client, _):
            preview = (await client.get(f"/api/sessions/{parent}/handoff-draft")).json()
            pending = await db.get_client_submission(parent, "steer")
            boundary = len(_wire(work))
            target = await _conversation(client, work, agent_id, handoff_source=preview["source"])
            assert not any(frame.get("method") in {"session/close", "session/load", "session/prompt"}
                           for frame in _wire(work)[boundary:])
            detail = (await client.get(f"/api/sessions/{target}?view=browser")).json()
            assert detail["handoff_source"] == preview["source"]
            assert detail["acp_history_unverified"] == sorted([opening_id, steer.request_id])
            assert await db.get_client_submission(parent, "steer") == pending

    async with boot(managers.append, previous_writers_retired=True, private_callbacks=True) as (client, _):
        draft_result = await client.get(f"/api/sessions/{parent}/handoff-draft")
        assert draft_result.status_code == 200, draft_result.text
        draft = draft_result.json()
        prompts = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        assert draft["acp_history_unverified"] == sorted([opening_id, steer.request_id])
        assert not any("load_mcp_servers" in frame for frame in _wire(work))
        if failure == "none":
            refused = await client.post("/api/sessions", json={
                "agent_id": agent_id, "backend": BACKEND, "working_dir": str(work),
                "handoff_source": draft["source"], "model": "fixture-unavailable-model",
            })
            assert not refused.is_success
            assert not any("load_mcp_servers" in frame for frame in _wire(work))
        if failure in {"stop", "timeout"}:
            (work / "hold-load-response").touch()
        if failure in {"commit-timeout", "late-ack"}:
            monkeypatch.setattr(antigravity_history, "HISTORY_LOAD_TIMEOUT", 2.0)
        if failure == "timeout":
            monkeypatch.setattr(antigravity_history, "HISTORY_LOAD_TIMEOUT", 1.0)
        before = await db.get_client_submission(parent, "steer")
        agent_route = failure == "compact"
        path = f"/api/agents/{agent_id}/sessions" if agent_route else "/api/sessions"
        body = {"backend": BACKEND, "working_dir": str(work), "handoff_source": draft["source"]}
        if not agent_route:
            body["agent_id"] = agent_id
        creation = asyncio.create_task(client.post(path, json=body))
        if failure == "commit-timeout":
            await asyncio.wait_for(closing_process.wait(), 4)
            assert not any(group_exists(frame["pid"]) for frame in _wire(work) if "load_mcp_servers" in frame)
            async with db.transaction():
                allow_commit.set()
                await asyncio.sleep(2.1)
        if failure == "stop":
            async with asyncio.timeout(5):
                while not any("load_mcp_servers" in frame for frame in _wire(work)):
                    await asyncio.sleep(.01)
            await managers[-1].interrupt(parent)
        if failure == "stop-before-spawn":
            try:
                await asyncio.wait_for(closing_process.wait(), 5)
                await managers[-1].interrupt(parent)
            finally:
                allow_commit.set()
        if failure == "stop-before-commit":
            try:
                await asyncio.wait_for(closing_process.wait(), 5)
                assert not any(group_exists(frame["pid"]) for frame in _wire(work) if "load_mcp_servers" in frame)
                await managers[-1].interrupt(parent)
            finally:
                allow_commit.set()
        response = await creation
        if failure == "late-ack":
            assert closing_process.is_set()
        assert response.status_code == 201, response.text
        assert managers[-1].get_session(parent)._run.backend is None
        confirmed = failure in {"none", "compact", "late-ack"}
        expected = ([] if confirmed else [steer.request_id] if failure in {"probe5c", "extra-unkeyed-pair", "ambiguous-repeat"}
                    else sorted([opening_id, steer.request_id]))
        assert response.json()["acp_history_unverified"] == expected
        saved = await db.get_client_submission(parent, "steer")
        assert saved["payload"]["acp_history_installation"]["state"] == ("confirmed" if confirmed else "unknown")
        assert saved["delivery_state"] == "unknown"
        assert saved["state_version"] == before["state_version"] + int(confirmed)
        fresh = (await client.get(f"/api/sessions/{parent}/handoff-draft")).json()
        assert (fresh["source"] != draft["source"]) == (expected != draft["acp_history_unverified"])
        target = response.json()
        assert target["handoff_source"] == fresh["source"]
        assert target["fork_prefilled_prompt"] == fresh["prompt"]
        assert (await client.get(f"/api/sessions/{target['id']}?view=browser")).json()["handoff_source"] == fresh["source"]
        if confirmed:
            assert (await client.post(path, json=body)).status_code == 409
            body["handoff_source"] = fresh["source"]
            repeated = await client.post(path, json=body)
            assert repeated.status_code == 201, repeated.text
            assert repeated.json()["handoff_source"] == fresh["source"]
            assert (await db.get_client_submission(parent, "steer"))["state_version"] == saved["state_version"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == prompts
        if failure == "probe5c":
            for replay in ("reverse", "missing-opening"):
                (work / "group-install-case").write_text(replay)
                result = await client.post(f"/api/sessions/{parent}/duplicate", json={})
                assert result.status_code == 201, result.text
                assert result.json()["acp_history_unverified"] == [steer.request_id]
    loads = [frame for frame in _wire(work) if "load_mcp_servers" in frame]
    expected_loads = {"probe5c": 3, "stop-before-spawn": 0}.get(failure, 1)
    assert [frame["load_mcp_servers"] for frame in loads] == [[]] * expected_loads
    assert not any(group_exists(frame["pid"]) for frame in loads)
    assert "Use this token only for the current input" not in caplog.text


async def test_rewind_applies_options_to_new_history_root(acp_installation):
    boot, db, work, agent = acp_installation
    await db.update_agent(agent, model="fixture-next", reasoning_effort="high")
    async with boot(mcp=False) as (client, address):
        parent = await _conversation(client, work, agent)
        await _turn(address, parent, "first", "Question to replace")
        child = await _rewind_at_latest_user(client, db, parent)
        start = len(_wire(work))
        result = (await _turn(address, child, "opening", "Replacement question"))[-1]["content"]
        frames = _wire(work)[start:]
        assert [frame["method"] for frame in frames if frame.get("method")][:7] == [
            "initialize", "session/new", "session/set_config_option", "session/set_config_option",
            "session/prompt", "session/close", "session/load",
        ]
        assert all(frame["session"] == REPLAY_SESSION for frame in frames if frame.get("session"))
        prompt, = [frame for frame in frames if "prompt" in frame]
        assert (prompt["model"], prompt["effort"]) == ("fixture-next", "high")
        assert result["status"] == "success"
        row, = await db.load_sessions(session_id=child)
        assert not row["fork_needs_replay"]


@pytest.mark.parametrize("missing", ["close", "load"])
async def test_rewind_queues_correction_without_required_history_capabilities(acp_installation, missing):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "first", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        marker = work / ("no-close-capability" if missing == "close" else "load-capability.json")
        marker.write_text("{}")
        offset = len(_wire(work))
        async with connect(address) as socket:
            await _send(socket, child, "opening", "fixture steering reservation")
            await _events(socket, lambda e: e.get("session_id") == child and e["type"] == "assistant_delta")
            try:
                assert (await client.get(f"/api/sessions/{child}")).json()["input_reason"] == "capability_missing"
                later = await managers[0].start_message(child, "Correction", client_request_id="later", steerable=True)
                assert later.disposition == "accepted"
                assert not (await client.get(f"/api/sessions/{child}")).json()["can_steer"]
                assert (await db.get_client_submission(child, "later"))["request_id"] == later.request_id
            finally:
                (work / "release-steering").touch()
            terminal = (await _events(socket, lambda e: e.get("session_id") == child and e["type"] == "result"
                                      and e.get("terminal")))[-1]
            assert terminal["content"]["code"] == "replay_installation_unknown"
            assert (await db.read_session_result(child, terminal["request_id"])).reply_text()
            opening = next(frame for frame in _wire(work)[offset:] if "prompt" in frame)
            assert [f for f in _wire(work)[offset:] if f["pid"] == opening["pid"] and "prompt" in f] == [opening]


@pytest.mark.parametrize("scenario", [
    "rpc-error", "success", "partial-frame", "truncated", "adjacent-user", "prewrite", "missing-id", "wrong-id", "invalid-boundary",
    "invalid-after-boundary", "no-close-capability", "load-disabled", "no-load-capability", "compaction-only",
])
async def test_antigravity_rewind_requires_opening_installation(acp_installation, scenario):
    boot, db, work, agent_id = acp_installation
    can_verify = scenario not in {"no-close-capability", "load-disabled", "no-load-capability"}
    async with boot(mcp=False) as (client, address):
        parent = await _conversation(client, work, agent_id)
        retained = (await _turn(address, parent, "original", "Retained question"))[-1]
        assert retained["content"]["status"] == "success"
        assert (await _turn(address, parent, "old", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        if scenario == "success":
            (work / "replay-context-usage").touch()
        if scenario in {"success", "compaction-only"}:
            (work / "private-compaction-replay").touch()
        saved = await db.read_session_result(child, retained["request_id"])
        assert saved.missing is None and saved.reply_text() == "Hello from Antigravity"
        assert await db.get_submission_for_request(child, retained["request_id"]) is None
        if scenario == "rpc-error":
            (work / "refuse-load").touch()
        elif scenario == "partial-frame":
            (work / "history-load-damaged").write_bytes(b'{"jsonrpc":')
        elif scenario == "no-close-capability":
            (work / "no-close-capability").touch()
        elif not can_verify:
            (work / "load-capability.json").write_text('{"loadSession": false}' if scenario == "load-disabled" else "{}")
        elif scenario != "success":
            (work / "replay-scenario").write_text(scenario)
        events = await _turn(address, child, "opening", "Replacement question")
        outcome = events[-1]["content"]
        detail = (await client.get(f"/api/sessions/{child}")).json()
        assert detail["claude_session_id"] == REPLAY_SESSION
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] == (scenario != "success")
        original = await db.get_client_submission(child, "opening")
        assert original["native_inputs"][0]["state"] == "accepted"
        assert outcome["native_stop_reason"] == "end_turn"
        assert original["delivery_state"] == "confirmed"
        assert (await db.read_session_result(child, original["request_id"])).reply_text()
        private_values = ("Fixture replay must stay private", "historical-tool", "Only private installation compaction",
                          "synthetic-close-continuation")
        assert not any(value in str(event) for event in events + await db.load_messages(child) for value in private_values)
        if scenario in {"success", "compaction-only"}:
            live = [event["content"] for event in events if event["type"] == "native_compaction"]
            assert [patch["compaction_id"] for patch in live] == ["before-private-load"] * 3
            assert live[0]["summary"] == [{"type": "text", "text": "[redacted]"}]
            assert live[1]["block"]["text"].endswith("Live compaction while closing")
            assert live[2]["status"] == "completed"
            export = await client.get(f"/api/sessions/{child}/message-export")
            assert export.status_code == 200
            assert "Live compaction while closing" in export.text
            assert not any(value in export.text for value in private_values)
            raw_export = await client.get(f"/api/sessions/{child}/transcript-export")
            assert raw_export.status_code == 200
            assert not any(value in raw_export.text for value in private_values)

        if scenario != "success":
            assert outcome["status"] == "failed" and outcome["code"] == "replay_installation_unknown", outcome
            if scenario == "rpc-error":
                diagnostics = [item["tool_input"]["provider_error"] for item in await db.load_messages(child)
                               if (item.get("tool_input") or {}).get("provider_error")]
                assert any(error["method"] == "session/load" and error["code"] == -32002 for error in diagnostics)
            second = await _turn(address, child, "blocked", "Do not send this")
            assert second[-1]["content"]["code"] == "replay_installation_unknown", second
        else:
            assert outcome["status"] == "success", outcome
            assert row["fork_metadata"] is None
            assert not any(event["type"] == "context_state" for event in events)
            assert detail["context_state"] is None
            assert (await _turn(address, child, "continuation", "Continue normally"))[-1]["content"]["status"] == "success"
            deleted = await client.delete(f"/api/sessions/{parent}", params={"archived_only": "true"})
            assert deleted.status_code == 204, deleted.text
            assert (await db.read_session_result(child, retained["request_id"])).reply_text() == "Hello from Antigravity"
        opening_pid, = (frame["pid"] for frame in _wire(work) if "Replacement question" in frame.get("prompt", ""))
        assert not group_exists(opening_pid)
    if scenario in {"success", "compaction-only"}:
        async with boot(mcp=False) as (client, _):
            reloaded = await client.get(f"/api/sessions/{child}", params={"view": "browser"})
            assert reloaded.status_code == 200, reloaded.text
            assert reloaded.json()["context_state"] is None
            assert not any(value in reloaded.text for value in private_values)
    frames = _wire(work)
    if scenario in {"success", "compaction-only"}:
        assert any(frame.get("private_compaction_replay") for frame in frames)
    install = [(frame["method"], frame["session"]) for frame in frames if frame["pid"] == opening_pid
               and frame.get("method") in {"session/close", "session/load"}]
    if can_verify:
        assert install[:2] == [("session/close", REPLAY_SESSION), ("session/load", REPLAY_SESSION)]
    else:
        assert all(method == "session/close" and scenario != "no-close-capability" for method, _ in install)
    assert sum(frame.get("method") == "session/load" for frame in frames) == int(can_verify)
    assert [(frame["load_cwd"], frame["process_cwd"]) for frame in frames if "load_cwd" in frame] == [
        (str(work), str(work)),
    ] * int(can_verify)
    prompts = [frame["prompt"] for frame in frames if "prompt" in frame]
    assert sum("Replacement question" in prompt for prompt in prompts) == 1
    assert any("Retained question" in prompt and "Replacement question" in prompt for prompt in prompts)
    assert not any("Do not send this" in prompt for prompt in prompts)


@pytest.mark.parametrize(("frames", "size", "installed"), [
    (4096, 0, True), (4097, 0, False),
    (16, 8 * 1024 * 1024, True), (16, 8 * 1024 * 1024 + 1, False),
    (0, 0, False),
])
async def test_rewind_opening_requires_a_complete_bounded_load(acp_installation, frames, size, installed, monkeypatch):
    from server.harness import run as run_module

    boot, db, work, agent_id = acp_installation
    decoded = []
    parse = run_module.parse_json_line

    def observe(line, **kwargs):
        if "history-load-end" in line or "fixture/history-tail" in line:
            decoded.append(line)
        return parse(line, **kwargs)

    monkeypatch.setattr(run_module, "parse_json_line", observe)
    async with boot(mcp=False) as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "first", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        if frames:
            (work / "history-wire.json").write_text(json.dumps({"frames": frames, "size": size}))
        else:
            (work / "hold-load-response").touch()
        result = (await _turn(address, child, "opening", "Replacement question"))[-1]["content"]
        assert result["status"] == ("success" if installed else "failed"), result
        assert any("history-load-end" in line for line in decoded) == installed
        if not installed:
            assert not decoded
            assert result["code"] == "replay_installation_unknown"
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] == (not installed)
        load, = [frame for frame in _wire(work) if "load_mcp_servers" in frame]
        assert not group_exists(load["pid"])


@pytest.mark.parametrize(("loss", "boundary"), [
    ("directory", "initialize"), ("directory", "session/close"), ("directory", "session/load"), ("directory", "commit"),
    ("root", "session/close"), ("root", "session/load"), ("root", "commit"),
])
async def test_replay_rechecks_authority_at_effect(acp_installation, monkeypatch, loss, boundary):
    boot, db, work, agent = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, address):
        parent = await _conversation(client, work, agent)
        await _turn(address, parent, "first", "Question to replace")
        child = await _rewind_at_latest_user(client, db, parent)
        user = managers[0].get_session(child).user_id
        other = await _conversation(client, work, agent)
        start = len(_wire(work))
        write = HarnessRun._write_control_frame
        install = db.record_input_history
        revoked = False

        async def revoke():
            nonlocal revoked
            if loss == "directory":
                await db.update_user_field(user, extra_roots="[]")
            else:
                await db.update_session_field(other, claude_session_id=REPLAY_SESSION)
            revoked = True

        async def before_write(run, data, **kwargs):
            if not revoked and json.loads(data).get("method") == boundary and run.admission_closed_at is None:
                await revoke()
            return await write(run, data, **kwargs)

        async def before_install(*args, **kwargs):
            if boundary == "commit" and kwargs.get("require_live") is not None:
                await revoke()
            return await install(*args, **kwargs)

        monkeypatch.setattr(HarnessRun, "_write_control_frame", before_write)
        monkeypatch.setattr(db, "record_input_history", before_install)
        result = (await _turn(address, child, "opening", "Replacement question"))[-1]["content"]
        assert revoked
        methods = [frame.get("method") for frame in _wire(work)[start:]]
        if boundary == "initialize":
            assert "initialize" not in methods and "session/prompt" not in methods
            assert result["status"] == "failed"
            return
        assert methods.count("session/prompt") == 1
        # Retirement closes the connection independently of the verification request.
        assert methods.count("session/close") == (1 if boundary == "session/close" else 2)
        assert methods.count("session/load") == int(boundary == "commit")
        assert result["code"] == "replay_installation_unknown"
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"]


@pytest.mark.parametrize("closure", ["stop", "revocation", "deadline"])
async def test_antigravity_replay_load_rechecks_authority_after_waiting_for_writer(acp_installation, monkeypatch, closure):
    boot, db, work, agent_id = acp_installation
    managers = []
    load_ready, take_lock, entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    write, authorize = HarnessRun.write_active_control, db.require_run_authority
    authorized = True
    run = None

    async def observe_load(owner, scope, data, **kwargs):
        nonlocal run
        if json.loads(data(str(work)) if callable(data) else data)["method"] == "session/load":
            run = owner
            load_ready.set()
            await take_lock.wait()
            entered.set()
        await write(owner, scope, data, **kwargs)

    async def require_authority(*args):
        await authorize(*args)
        if not authorized:
            raise PermissionError("Fixture revoked original authority")

    monkeypatch.setattr(HarnessRun, "write_active_control", observe_load)
    monkeypatch.setattr(db, "require_run_authority", require_authority)
    async with boot(managers.append, mcp=False) as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "first", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        start = len(_wire(work))
        async with connect(address) as socket:
            await _send(socket, child, "opening", "Business prompt once")
            await asyncio.wait_for(load_ready.wait(), 5)
            assert run is not None
            stop = None
            try:
                async with run._write_lock:
                    take_lock.set()
                    await asyncio.wait_for(entered.wait(), 5)
                    assert run.admission_closed_at is None
                    if closure == "stop":
                        stop = asyncio.create_task(managers[0].interrupt(child))
                        async with asyncio.timeout(5):
                            while run.admission_closed_at is None:
                                await asyncio.sleep(.01)
                    elif closure == "revocation":
                        authorized = False
                    else:
                        run.bind_turn_deadline(time.monotonic() - 1)
            finally:
                take_lock.set()
                if stop is not None:
                    assert await stop
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == ("interrupted" if closure == "stop" else "failed")
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] and row["claude_session_id"] == REPLAY_SESSION
    methods = [frame["method"] for frame in _wire(work)[start:] if frame.get("method")]
    assert "session/load" not in methods
    assert methods.count("session/prompt") == 1
    assert methods.count("session/close") == 2


async def test_antigravity_stop_cancels_pending_load_authorization_after_control_deadline(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    authorizing, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    write, stop_process = HarnessRun.write_active_control, HarnessRun._stop_process
    run = None

    async def observe_load(owner, scope, data, **kwargs):
        nonlocal run
        if json.loads(data(str(work)) if callable(data) else data)["method"] == "session/load":
            run = owner
            authorize = owner.authorize_input

            async def block_authorization():
                authorizing.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                await authorize()

            monkeypatch.setattr(owner, "authorize_input", block_authorization)
        await write(owner, scope, data, **kwargs)

    async def after_control_deadline(owner):
        if owner is run:
            loop = asyncio.get_running_loop()
            await asyncio.sleep(max(0, owner._retirement_control_until - loop.time()))
        await stop_process(owner)

    monkeypatch.setattr(HarnessRun, "write_active_control", observe_load)
    monkeypatch.setattr(HarnessRun, "_stop_process", after_control_deadline)
    async with boot(managers.append, mcp=False) as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "first", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        start = len(_wire(work))
        async with connect(address) as socket:
            await _send(socket, child, "opening", "fixture private close requests")
            await asyncio.wait_for(authorizing.wait(), 5)
            assert run is not None
            driver = run._driver
            assert isinstance(driver, AntigravityDriver)
            late = {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "install-child", "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Old child late output."},
            }}}
            assert not driver.receive_frame(run, late).events
            stop = asyncio.create_task(managers[0].interrupt(child))
            try:
                await asyncio.wait_for(cancelled.wait(), 3)
                assert not driver.receive_frame(run, late).events
                await asyncio.wait_for(run.wait_retirement(), 3)
                assert run.retirement_state == "proven"
            finally:
                release.set()
                assert await stop
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == "interrupted"
            cards = [event for event in tail if event.get("task_id") == "install-child"]
            assert [event["runtime_metadata"]["record"]["observation"]["observation_status"] for event in cards] == [
                "open", "closed",
            ]
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] and row["claude_session_id"] == REPLAY_SESSION
    methods = [frame["method"] for frame in _wire(work)[start:] if frame.get("method")]
    assert "session/load" not in methods and "session/cancel" not in methods
    assert methods.count("session/prompt") == 1 and methods.count("session/close") == 1
    receipt, = [frame for frame in _wire(work)[start:] if frame.get("disposition_request") == 147]
    assert receipt["disposition"] == {"action": "cancel"}


@pytest.mark.parametrize("blocked_method", ["session/cancel", "session/close"])
async def test_antigravity_retirement_rechecks_control_deadline_after_the_write_lock(
    acp_installation, monkeypatch, blocked_method,
):
    boot, _, work, agent_id = acp_installation
    managers = []
    cancel_written, release_cancel = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    async with boot(managers.append, mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "opening", "fixture steering")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        run = managers[0].get_session(sid)._run.backend
        stop = None

        if blocked_method == "session/close":
            write = run._write_control_frame

            async def hold_cancel_after_write(data, **kwargs):
                await write(data, **kwargs)
                if json.loads(data)["method"] == "session/cancel":
                    cancel_written.set()
                    await release_cancel.wait()

            monkeypatch.setattr(run, "_write_control_frame", hold_cancel_after_write)
            stop = asyncio.create_task(managers[0].interrupt(sid))
            try:
                await asyncio.wait_for(cancel_written.wait(), 3)
            except BaseException:
                release_cancel.set()
                await stop
                raise
            loop.call_soon(release_cancel.set)

        try:
            async with run._write_lock:
                if stop is None:
                    stop = asyncio.create_task(managers[0].interrupt(sid))
                async with asyncio.timeout(3):
                    while not any(not waiter.done() for waiter in run._write_lock._waiters or ()):
                        await asyncio.sleep(0)
                assert run._retirement_control_open()
                # Expire the absolute limit before waking the writer, while the
                # retirement task's outer timeout callback is still pending.
                run._retirement_control_until = loop.time()
        finally:
            release_cancel.set()
            if stop is not None:
                assert await stop
        tail = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        assert tail[-1]["content"]["status"] == "interrupted"
        assert run.retirement_state == "proven"
    controls = [frame["method"] for frame in _wire(work)
                if frame.get("method") in {"session/cancel", "session/close"}]
    assert controls == (["session/cancel"] if blocked_method == "session/close" else [])


async def test_antigravity_stop_retires_a_written_load_without_its_response(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "first", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        (work / "hold-load-response").touch()
        start = len(_wire(work))
        async with connect(address) as socket:
            await _send(socket, child, "opening", "Interrupt replay")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            async with asyncio.timeout(5):
                while not any(frame.get("method") == "session/load" for frame in _wire(work)[start:]):
                    await asyncio.sleep(.01)
            run = managers[0].get_session(child)._run.backend
            assert run is not None
            driver = run._driver
            assert isinstance(driver, AntigravityDriver)
            historical = {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": REPLAY_SESSION, "update": {
                "sessionUpdate": "subagent_update", "sessionId": "loaded-history", "state": {"state": "running"},
            }}}
            assert not driver.receive_frame(run, historical).events
            await _stop(socket, child, prefix)
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == "interrupted"
            assert not driver.receive_frame(run, historical).events
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] and row["claude_session_id"] == REPLAY_SESSION
        blocked = await _turn(address, child, "blocked", "No second opening")
        assert blocked[-1]["content"]["code"] == "replay_installation_unknown"
    methods = [frame["method"] for frame in _wire(work)[start:] if frame.get("method")]
    assert methods == ["initialize", "session/new", "session/prompt", "session/close", "session/load", "session/close"]


@pytest.mark.parametrize("boundary", ["database-lock", "precommit", "before-commit-dispatch", "deadline", "directory"])
async def test_antigravity_matched_load_still_requires_live_sqlite_commit(acp_installation, monkeypatch, boundary):
    boot, db, work, agent_id = acp_installation
    managers = []
    recorder_entered, proceed, waiting, before_commit, release = (asyncio.Event() for _ in range(5))
    record, finish = db.record_input_history, Transaction.finish
    run = None
    writer = None

    async def observe_record(*args, **kwargs):
        nonlocal writer
        if kwargs.get("require_live") is not None:
            writer = asyncio.current_task()
            recorder_entered.set()
            await proceed.wait()
            waiting.set()
        await record(*args, **kwargs)

    async def hold_commit(tx):
        await finish(tx)
        if asyncio.current_task() is writer and not before_commit.is_set():
            if boundary in {"precommit", "directory"}:
                before_commit.set()
                await release.wait()
            elif boundary == "before-commit-dispatch":
                assert run is not None

                def seal():
                    run.close_admission()
                    before_commit.set()

                asyncio.get_running_loop().call_soon(seal)

    monkeypatch.setattr(db, "record_input_history", observe_record)
    monkeypatch.setattr(Transaction, "finish", hold_commit)
    async with boot(managers.append, mcp=False) as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "first", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        turn = asyncio.create_task(_turn(address, child, "opening", "One opening"))
        stop = None
        try:
            await asyncio.wait_for(recorder_entered.wait(), 5)
            run = managers[0].get_session(child)._run.backend
            assert run is not None and run.admission_closed_at is None

            async def interrupt():
                nonlocal stop
                stop = asyncio.create_task(managers[0].interrupt(child))
                async with asyncio.timeout(5):
                    while run.admission_closed_at is None:
                        await asyncio.sleep(.01)

            if boundary in {"precommit", "before-commit-dispatch", "directory"}:
                proceed.set()
                await asyncio.wait_for(before_commit.wait(), 5)
                if boundary == "directory":
                    work.rename(work.parent / "original")
                    work.mkdir()
                else:
                    await interrupt()
            else:
                async with db.transaction():
                    proceed.set()
                    await asyncio.wait_for(waiting.wait(), 5)
                    if boundary == "deadline":
                        run.bind_turn_deadline(time.monotonic() - 1)
                    else:
                        await interrupt()
        finally:
            proceed.set()
            release.set()
            if stop is not None:
                assert await stop
            frames = await turn
        if boundary == "directory":
            work.rmdir()
            (work.parent / "original").rename(work)
        assert frames[-1]["content"]["status"] == ("failed" if boundary in {"deadline", "directory"} else "interrupted")
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] and row["claude_session_id"] == REPLAY_SESSION
        original = await db.get_client_submission(child, "opening")
        assert original["native_inputs"][0]["state"] == "accepted"
        blocked = await _turn(address, child, "blocked", "No second opening")
        assert blocked[-1]["content"]["code"] == "replay_installation_unknown", blocked
    wire = _wire(work)
    assert sum(frame.get("method") == "session/load" for frame in wire) == 1
    assert sum("One opening" in frame.get("prompt", "") for frame in wire) == 1
    assert not any("No second opening" in frame.get("prompt", "") for frame in wire)


async def test_antigravity_replay_freezes_mcp_while_original_control_lease_is_live(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    authorize = db.require_run_authority
    write = HarnessRun.write_active_control
    tool_entered, release_tool = asyncio.Event(), asyncio.Event()
    load_entered, release_load = asyncio.Event(), asyncio.Event()
    tool_scope = None

    async def hold_tool(*args):
        nonlocal tool_scope
        await authorize(*args)
        scope = current_scope()
        if scope is not None and scope.run_lease_id is not None:
            tool_scope = scope
            tool_entered.set()
            await release_tool.wait()

    async def hold_load(run, scope, data, **kwargs):
        if json.loads(data(str(work)) if callable(data) else data)["method"] == "session/load":
            load_entered.set()
            await release_load.wait()
        await write(run, scope, data, **kwargs)

    monkeypatch.setattr(db, "require_run_authority", hold_tool)
    monkeypatch.setattr(HarnessRun, "write_active_control", hold_load)
    async with boot() as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "first", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        turn = asyncio.create_task(_turn(address, child, "opening", "trigger fixture MCP during replay"))
        try:
            await asyncio.wait_for(tool_entered.wait(), 5)
            (work / "settle-replay-prompt").touch()
            await asyncio.wait_for(load_entered.wait(), 5)
            assert tool_scope is not None and scope_is_live(tool_scope)
            release_tool.set()
            async with asyncio.timeout(5):
                while (call := next((entry for entry in _wire(work) if entry.get("mcp") == "late replay tool"), None)) is None:
                    await asyncio.sleep(.01)
            assert call["accepted"] is False and scope_is_live(tool_scope)
            assert not await db.list_bg_tasks_for_session(child)
        finally:
            release_tool.set()
            release_load.set()
            frames = await turn
        assert frames[-1]["content"]["status"] == "success", frames


@pytest.mark.parametrize("method", ["session/prompt", "session/new"])
async def test_antigravity_full_copy_checks_both_replay_frames_before_allocating(acp_installation, monkeypatch, method):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        parent = await _conversation(client, work, agent_id)
        history = "界" * 1900
        assert (await _turn(address, parent, "first", history))[-1]["content"]["status"] == "success"
        before = await db.load_sessions(include_archived=True)
        root = fork_copy_root(before[0]["user_id"])
        directories = set(root.glob("*"))
        wire = _wire(work)
        if method == "session/new":
            await db.update_agent(agent_id, system_prompt="界" * 4500)
        monkeypatch.setattr("server.harness._agy_acp_codec.FRAME_LIMIT", 9200)
        rejected = await client.post(f"/api/sessions/{parent}/duplicate", json={})
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["detail"]["reason"] == "replay_capacity_exceeded"
        assert method in rejected.json()["detail"]["message"]
        assert await db.load_sessions(include_archived=True) == before
        assert set(root.glob("*")) == directories
        assert _wire(work) == wire


async def test_antigravity_full_copy_installs_retained_history_in_independent_directory(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        parent = await _conversation(client, work, agent_id)
        (work / "project.txt").write_text("parent")
        assert (await _turn(address, parent, "first", "Full transcript"))[-1]["content"]["status"] == "success"
        fork = await client.post(f"/api/sessions/{parent}/duplicate", json={})
        assert fork.status_code == 201, fork.text
        child = fork.json()
        copy = Path(child["working_dir"])
        assert copy != work
        assert (copy / "project.txt").read_text() == "parent"
        (copy / "project.txt").write_text("child")
        assert (work / "project.txt").read_text() == "parent"
        assert (await client.get(f"/api/sessions/{parent}")).json()["archived"] is False
        (copy / "native-root-id").write_text(REPLAY_SESSION)
        assert (await _turn(address, child["id"], "opening", "Continue the copy"))[-1]["content"]["status"] == "success"
        row, = await db.load_sessions(session_id=child["id"])
        assert not row["fork_needs_replay"]
        assert json.loads(row["fork_metadata"])["full_copy"] is True
        prompts = [frame["prompt"] for frame in _wire(copy) if "prompt" in frame]
        assert any("Full transcript" in prompt and "Continue the copy" in prompt for prompt in prompts)


@pytest.mark.parametrize("storage", ["versioned", "result-first"])
async def test_antigravity_rewind_uses_only_unique_completed_structured_file_effects(acp_installation, storage):
    result_first = storage == "result-first"
    boot, db, work, agent_id = acp_installation
    strong = work / "strong.txt"
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    (work / ".git/info/exclude").write_text("agy-wire.jsonl\n")
    strong.write_text("before\n")
    subprocess.run(["git", "add", "strong.txt"], cwd=work, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "-qm", "Baseline"], cwd=work, check=True)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture rewind result-first" if result_first else "fixture rewind files"
        result = await _turn(address, sid, "edit", prompt)
        assert result[-1]["content"]["status"] == "success", result
        if result_first:
            strong.write_text("user edit\n")
        else:
            assert strong.read_text() == "after\n"
        user = next(message for message in await db.load_messages(sid) if message["role"] == "user")
        endpoint = f"/api/sessions/{sid}"
        preview = await client.get(endpoint + "/fork-preview", params={"rewind_to_msg_seq": user["seq"]})
        assert preview.status_code == 200, preview.text
        summary = preview.json()["side_effect_summary"]
        if result_first:
            assert summary["file_edits"] == [{"path": str(strong), "turns": 1}]
            assert summary["agent_touched_paths"] == []
            assert preview.json()["revert"]["available"] is False
            assert strong.read_text() == "user edit\n"
            return
        assert summary["agent_touched_paths"] == [str(strong)]
        disclosed = {entry["path"] for entry in summary["file_edits"]}
        assert "relative.txt" in disclosed
        assert str(work / "human�.txt") in disclosed
        expected = ("strong", "failed", "cancelled", "pending", "reused", "stale", "conflict", "other",
                    "original", "intermediate", "shell", "mislabelled-shell")
        assert {str(work / f"{name}.txt") for name in expected} <= disclosed
        assert not summary["other_tools"]
        assert preview.json()["revert"]["available"] is True, preview.text
        fork = await client.post(endpoint + "/fork", json={"rewind_to_msg_seq": user["seq"], "revert_files": True})
        assert fork.status_code == 201, fork.text
        assert fork.json()["working_dir"] == str(work)
        assert strong.read_text() == "before\n"


@pytest.mark.parametrize("long_id", [False, True], ids=["ordinary-id", "oversized-browser-id"])
async def test_antigravity_rewind_discloses_paths_from_unfinished_tool_updates(acp_installation, long_id):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture unfinished edit with long ID" if long_id else "fixture unfinished edit"
        events = await _turn(address, sid, "edit", prompt)
        assert events[-1]["content"]["status"] == "success", events
        opening, = [event for event in events if event["type"] == "tool_use"]
        assert not any(event["type"] in ("tool_progress", "tool_result") for event in events)
        rows = await db.load_messages(sid)
        start, = [message for message in rows if message["type"] == "tool_use"]
        assert opening["runtime_metadata"]["tool_call_id"] == start["runtime_metadata"]["tool_call_id"]
        if long_id:
            assert opening["tool_use_id"] is None
            assert opening["detail_ref"] == f"/api/sessions/{sid}/messages/{start['seq']}"
        else:
            assert opening["tool_use_id"] == start["tool_use_id"]
        progress, = [message for message in rows if message["type"] == "tool_progress"]
        assert progress["runtime_metadata"] == start["runtime_metadata"]
        assert progress["tool_use_id"] == start["tool_use_id"]
        endpoint = f"/api/sessions/{sid}"
        for url in (endpoint + "?view=browser", endpoint + f"/messages?before_seq={progress['seq'] + 1}&view=browser"):
            response = await client.get(url)
            assert response.status_code == 200
            shown, = [row for row in response.json()["messages"] if row["seq"] == progress["seq"]]
            assert shown["type"] == "tool_progress"
            assert shown["tool_use_id"] is None and shown["tool_input"] is None
            assert shown["runtime_metadata"] is None and shown["detail_ref"] is None
        saved = (await client.get(endpoint + f"/messages/{progress['seq']}")).json()
        assert saved["tool_use_id"] == progress["tool_use_id"]
        assert saved["tool_input"] == progress["tool_input"]
        user = next(message for message in rows if message["role"] == "user")
        preview = await client.get(endpoint + "/fork-preview", params={"rewind_to_msg_seq": user["seq"]})
        assert preview.status_code == 200, preview.text
        summary = preview.json()["side_effect_summary"]
        assert [entry["path"] for entry in summary["file_edits"]] == [str(work / "unfinished.txt")]
        assert summary["agent_touched_paths"] == []
        assert not summary["other_tools"]
