"""ACP fork and rewind install retained history under original authority."""

import asyncio
import json
import logging
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server.config import settings
from server.database import Database
from server.db.portability import read_account
from server.db.schema import CURRENT_VERSION
from server.db.transaction import Transaction
from server.harness import (
    antigravity_acp,
    antigravity_history,
)
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_models import ACP_ARGS
from server.harness.run import HarnessRun
from server.mcp_identity import (
    current_scope,
    scope_is_live,
)
from server.process_groups import group_exists
from server.runtime_record_reads import RuntimeRecordError
from server.sessions.fork_directory import fork_copy_root
from server.storage_verification import verify_main
from server.submission_models import AcpHistoryInstallation
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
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
from tests.agy_acp_support import concurrent_acp_profile as concurrent_acp_profile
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
            replay.observe(frame, len(json.dumps(frame)))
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
        replay.observe(event, len(json.dumps(event)))
    assert replay.finish({"sessionId": NATIVE_SESSION}) == (("opening",) if separate_messages else ())
    assert replay.opening_matched is separate_messages


@pytest.mark.parametrize(("case", "installed", "outcome"), [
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
    ("private-error", False, "failed"),
    ("budget", False, "failed"),
    ("byte-budget", False, "failed"),
])
async def test_acp_first_history_load_installs_group_before_first_assistant_frame(
    acp_installation, concurrent_acp_profile, caplog, monkeypatch, case, installed, outcome,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    observe_child = case == "probe5c-child"
    if observe_child:
        monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
        case = "probe5c"
    (work / "group-install-case").write_text(case)
    if case == "probe5c":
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

        await _send(socket, child, "opening", "fixture steering marked group-install")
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
        assert row["fork_needs_replay"] == (outcome == "failed")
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
        if case == "probe5c":
            assert member["native_inputs"][0]["stop_reason"] == "cancelled"
        if observe_child:
            tails = [row["content"] for row in await db.load_messages(child)
                     if row["type"] == "text" and row["content"].startswith("Cancelled tail")]
            assert tails == ["Cancelled tail [redacted]"]
    assert "Use this token only for the current input" not in caplog.text


@pytest.mark.parametrize("delivery", ["unknown", "confirmed"])
async def test_acp_rewind_cut_preserves_copied_delivery_and_result_ownership(
    acp_installation, concurrent_acp_profile, delivery,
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
    assert [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame] == [[]]
    loads = [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame]
    assert loads == [[]]


async def test_acp_duplicate_checks_original_group_after_restart(acp_installation, concurrent_acp_profile):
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


async def test_partial_rewind_verifies_retained_members_and_typed_history_preserves_the_observation(
    acp_installation, concurrent_acp_profile,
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
        await _events(socket, lambda event: event.get("session_id") == parent and event["type"] == "result"
                      and event.get("terminal"))
        target = next(message for message in await db.load_messages(parent)
                      if (message["tool_input"] or {}).get("request_context", {}).get("request_id") == last.request_id)

    async with boot(previous_writers_retired=True) as (client, _):
        rewind = await client.post(f"/api/sessions/{parent}/fork", json={"rewind_to_msg_seq": target["seq"]})
        assert rewind.status_code == 201, rewind.text
        branch = rewind.json()["id"]
        assert rewind.json()["acp_history_unverified"] == []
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
            assert row["tool_input"]["acp_history_observation"]["state"] == "confirmed"
            assert (await db.read_session_result(copied_id, first.request_id)).missing in {"input_unconfirmed", "terminal_missing"}
        assert await db.get_submission_for_request(imported_id, first.request_id) is None
    assert [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame] == [[]]


async def test_acp_export_watermark_excludes_later_group_terminal(acp_installation, concurrent_acp_profile):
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
    acp_installation, concurrent_acp_profile, case,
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


@pytest.mark.parametrize("storage_type", ["TEXT", "BLOB"])
@pytest.mark.parametrize(("damage", "placement", "codec", "bom"), [
    pytest.param(b"\xff", "field", "utf-8", "", id="field"),
    pytest.param(b"\xff", "suffix", "utf-8", "", id="suffix"),
    pytest.param(b"\xff", "prefix", "utf-8", "", id="prefix"),
    pytest.param(b"\xff\xfe", "prefix", "utf-8", "", id="fake-bom"),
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
])
async def test_offline_acp_observation_scan_handles_non_utf8_history(acp_installation, storage_type, damage, placement, codec, bom):
    boot, db, work, agent_id = acp_installation
    user_id = (await db.get_agent(agent_id))["user_id"]
    async with boot() as (client, _):
        imported = await client.post("/api/sessions/import", json={
            "name": "Legacy history", "agent_id": agent_id, "backend": BACKEND, "working_dir": str(work),
            "typed_transcript": True, "messages": [{"seq": 0, "role": "user", "type": "text", "content": "Message"}],
        })
        assert imported.status_code == 201, imported.text
        sid = imported.json()["id"]
        def damaged(raw):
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
        async with db.transaction(write=True) as tx:
            await tx.execute(f"UPDATE messages SET tool_input=CAST(? AS {storage_type}) WHERE session_id=?",
                             (damaged(legacy), sid))
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            assert verify_main(stored) == CURRENT_VERSION
            stored.row_factory = sqlite3.Row
            assert "messages" not in read_account(stored, user_id, key=settings.master_key)

        async with db.transaction(write=True) as tx:
            await tx.execute(f"UPDATE messages SET tool_input=CAST(? AS {storage_type}) WHERE session_id=?",
                             (damaged(claim), sid))
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            expected = "Primary database contains invalid ACP history installation evidence"
            with pytest.raises(RuntimeError) as rejected:
                verify_main(stored)
            assert str(rejected.value) == expected
            stored.row_factory = sqlite3.Row
            with pytest.raises(RuntimeError) as rejected:
                read_account(stored, user_id, key=settings.master_key)
            assert str(rejected.value) == expected


@pytest.mark.parametrize("storage_type", ["TEXT", "BLOB"])
@pytest.mark.parametrize(("codec", "document", "prefix"), [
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
])
async def test_offline_acp_recovery_keeps_damaged_wide_containers_in_scope(
    acp_installation, storage_type, codec, document, prefix,
):
    boot, db, work, agent_id = acp_installation
    user_id = (await db.get_agent(agent_id))["user_id"]
    async with boot() as (client, _):
        imported = await client.post("/api/sessions/import", json={
            "name": "Legacy array", "agent_id": agent_id, "backend": BACKEND, "working_dir": str(work),
            "typed_transcript": True, "messages": [{"seq": 0, "role": "user", "type": "text", "content": "Message"}],
        })
        assert imported.status_code == 201, imported.text
        sid = imported.json()["id"]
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
        raw = prefix + content.encode(codec)
        async with db.transaction(write=True) as tx:
            await tx.execute(f"UPDATE messages SET tool_input=CAST(? AS {storage_type}) WHERE session_id=?", (raw, sid))
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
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
async def installation_peer(acp_peer, monkeypatch, octopus_write_consumers):
    # Group installation uses the fixture workspace and its own callback host.
    binary = acp_peer.parent / "agy"
    peer = PrivateModel(binary, monkeypatch, octopus_write_consumers, workspace=acp_peer)
    peer.commands.add((str(binary), *ACP_ARGS))
    yield
    await peer.retire()


@pytest.mark.parametrize("failure", ["timeout", "stop", "stop-before-commit", "probe5c", "private-error",
                                     "mixed-id", "extra-unkeyed-pair", "ambiguous-repeat", "none",
                                     "compact", "stop-before-spawn", "eof"])
async def test_acp_handoff_checks_and_reports_original_group_installation(
    installation_peer, acp_installation, concurrent_acp_profile, caplog, monkeypatch, failure,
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
    if failure == "stop-before-commit":
        confirm = db.confirm_acp_history_members

        async def confirm_after_stop(*args, **kwargs):
            closing_process.set()
            await allow_commit.wait()
            return await confirm(*args, **kwargs)

        monkeypatch.setattr(db, "confirm_acp_history_members", confirm_after_stop)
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

    async with boot(managers.append, previous_writers_retired=True, private_callbacks=True) as (client, _):
        draft_result = await client.get(f"/api/sessions/{parent}/handoff-draft")
        assert draft_result.status_code == 200, draft_result.text
        draft = draft_result.json()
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
        if failure == "timeout":
            monkeypatch.setattr(antigravity_history, "HISTORY_LOAD_TIMEOUT", 1.0)
        creation = asyncio.create_task(client.post("/api/sessions", json={
            "agent_id": agent_id, "backend": BACKEND, "working_dir": str(work), "handoff_source": draft["source"],
        }))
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
        assert response.status_code == 201, response.text
        assert managers[-1].get_session(parent)._run.backend is None
        confirmed = failure in {"none", "compact"}
        expected = ([] if confirmed else [steer.request_id] if failure in {"probe5c", "extra-unkeyed-pair", "ambiguous-repeat"}
                    else sorted([opening_id, steer.request_id]))
        assert response.json()["acp_history_unverified"] == expected
        saved = await db.get_client_submission(parent, "steer")
        assert saved["payload"]["acp_history_installation"]["state"] == ("confirmed" if confirmed else "unknown")
        assert saved["delivery_state"] == "unknown"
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


@pytest.mark.parametrize("scenario", [
    "rpc-error", "success", "truncated", "adjacent-user", "prewrite", "missing-id", "wrong-id", "invalid-boundary",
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
        elif scenario == "no-close-capability":
            (work / "no-close-capability").touch()
        elif not can_verify:
            (work / "load-capability.json").write_text('{"loadSession": false}' if scenario == "load-disabled" else "{}")
        elif scenario != "success":
            (work / "replay-scenario").write_text(scenario)
        events = await _turn(address, child, "opening", "Replacement question")
        outcome = events[-1]["content"]
        detail = (await client.get(f"/api/sessions/{child}")).json()
        assert detail["claude_session_id"] == NATIVE_SESSION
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
        assert install[:2] == [("session/close", NATIVE_SESSION), ("session/load", NATIVE_SESSION)]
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
        assert row["fork_needs_replay"] and row["claude_session_id"] == NATIVE_SESSION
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
        assert row["fork_needs_replay"] and row["claude_session_id"] == NATIVE_SESSION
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
            historical = {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": NATIVE_SESSION, "update": {
                "sessionUpdate": "subagent_update", "sessionId": "loaded-history", "state": {"state": "running"},
            }}}
            assert not driver.receive_frame(run, historical).events
            await _stop(socket, child, prefix)
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == "interrupted"
            assert not driver.receive_frame(run, historical).events
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] and row["claude_session_id"] == NATIVE_SESSION
        blocked = await _turn(address, child, "blocked", "No second opening")
        assert blocked[-1]["content"]["code"] == "replay_installation_unknown"
    methods = [frame["method"] for frame in _wire(work)[start:] if frame.get("method")]
    assert methods == ["initialize", "session/new", "session/prompt", "session/close", "session/load", "session/close"]


@pytest.mark.parametrize("boundary", ["database-lock", "precommit", "before-commit-dispatch", "deadline"])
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
            if boundary == "precommit":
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

            if boundary in {"precommit", "before-commit-dispatch"}:
                proceed.set()
                await asyncio.wait_for(before_commit.wait(), 5)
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
        assert frames[-1]["content"]["status"] == ("failed" if boundary == "deadline" else "interrupted")
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] and row["claude_session_id"] == NATIVE_SESSION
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
