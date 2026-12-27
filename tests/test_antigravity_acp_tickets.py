"""Native ticket, background, application and delegation delivery through ACP."""

import asyncio
import hashlib
import json
import sqlite3
import sys
import zipfile
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect

from server.agent_manager import AgentManager
from server.applications import app_scope_token, data_dir_for
from server.config import settings
from server.database import Database
from server.db.schema import CURRENT_VERSION
from server.db.transaction import Transaction
from server.harness import (
    antigravity_acp,
    antigravity_history,
    get_harness,
)
from server.harness.run import HarnessRun
from server.mcp_identity import (
    current_scope,
    mint,
    scope_is_live,
)
from server.portability import export_account, import_account
from server.process_groups import group_exists
from server.routers import bg_tasks, delegations
from server.runtime_record_reads import RuntimeRecordError
from server.service_installation import configure_service
from server.sessions import agy_history
from server.storage_verification import verify_main, verify_storage
from server.users import UserManager
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _attempt_metrics,
    _commit_acp_proof,
    _complete,
    _conversation,
    _events,
    _send,
    _steer,
    _stop,
    _ticket_tools,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.request_metrics import outcomes as outcomes


async def _ticket_receipts(work, tools, count):
    async with asyncio.timeout(10):
        while True:
            receipts = [frame["ticket_receipt"] for frame in _wire(work) if frame.get("ticket_tool") in tools]
            if len(receipts) >= count:
                return receipts
            await asyncio.sleep(.01)


async def _queue_ticket_supplement(socket, work, sid, prompt):
    # Only the opening needs to queue the supplement. Let the receiving
    # execution negotiate its own capabilities normally.
    conflict = work / "conflicting-mode"
    conflict.touch()
    await _send(socket, sid, "batch", "fixture ticket supplement batch")
    await _events(socket, lambda frame: frame["type"] == "assistant_delta")
    conflict.unlink()
    await _send(socket, sid, "supplement", prompt)
    await _events(socket, lambda frame: frame["type"] == "queued" and frame.get("content") == prompt)
    (work / "release-steering").touch()
    await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))


@pytest.mark.parametrize("control", ["stop", "queued", "steered"])
async def test_antigravity_handoff_registers_before_ack_and_human_control_withdraws_it(acp_installation, control):
    boot, db, work, agent_id = acp_installation
    if control == "queued":
        (work / "conflicting-mode").touch()
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
        prefix = await _events(socket, lambda frame: frame["type"] == "attempt_started")
        try:
            receipt, = await _ticket_receipts(work, {"handoff"}, 1)
            calls = {frame["mcp"]: frame["accepted"] for frame in _wire(work) if "mcp" in frame}
            assert calls == {"begin ticket batch": True, "register handoff intent": True}
            assert receipt["state"] == "registered" and receipt["pending_validation"] is True
            intent = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
            assert intent is not None and intent["execution_state"] == "pending"
            original = await db.get_client_submission(sid, "ticket")
            assert original is not None and original["delivery_state"] == "unknown"
            assert not any(frame["type"] == "result" and frame.get("terminal") for frame in prefix)
            if control != "stop":
                instruction = "Reconsider this ticket before handing it off"
                await _send(socket, sid, "new-instruction", instruction)
                if control == "queued":
                    frames = await _events(socket, lambda frame: frame["type"] == "queued" and frame.get("content") == instruction)
                else:
                    frames = await _events(socket, lambda frame: frame["type"] == "submission"
                                           and frame.get("client_request_id") == "new-instruction")
                    assert frames[-1]["disposition"] == "steered"
                assert frames[-1]["request_id"] != intent["request_id"]
                withdrawn = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
                assert withdrawn["execution_state"] == "withdrawn"
        finally:
            await _stop(socket, sid, prefix)
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        intent = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
        assert intent is not None and intent["execution_state"] == "withdrawn"
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1


async def test_antigravity_receiving_handoff_is_started_before_native_ack(acp_installation):
    boot, db, work, agent_id = acp_installation
    (work / "ticket-handoff-success").touch()
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        receiving = await _events(socket, lambda frame: frame["type"] == "attempt_started")
        try:
            _, receipt, repeated = await _ticket_receipts(work, {"handoff"}, 3)
            assert receipt["state"] == "started" and receipt == repeated
            assert receipt["request_id"] == receiving[-1]["request_id"]
            row = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
            assert row is not None and row["delivery_state"] == "unknown"
            assert row["native_inputs"][0]["state"] == "unknown"
            assert row["payload"].get("fresh_native_id") is None
            assert receipt["native_id"] == row["native_inputs"][0]["thread_id"] != NATIVE_SESSION
        finally:
            await _stop(socket, sid, receiving)
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))


@pytest.mark.parametrize("budget", ["available", "configured", "exhausted", "eof", "partial", "invalid-json", "invalid-utf8",
                                    "invalid-envelope", "unsupported-request", "close-partial", "children", "requests",
                                    "reply-timeout", "reply-error"])
async def test_receiving_ticket_keeps_its_native_result_when_group_observation_is_optional(
    acp_installation, monkeypatch, budget,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    (work / "ticket-handoff-success").touch()
    (work / "ticket-receiving-steer").touch()
    if budget == "exhausted":
        monkeypatch.setattr(antigravity_history, "HISTORY_LOAD_FRAMES", 3)
    if budget == "eof":
        (work / "history-load-eof").touch()
    if budget == "configured":
        await db.update_agent(agent_id, model="fixture-next", reasoning_effort="high")
    failed_reply = budget in {"reply-timeout", "reply-error"}
    if budget == "children" or failed_reply:
        monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    if budget == "children":
        monkeypatch.setattr("server.harness._agy_acp_children._CHILD_CONTROL_LIMIT", 2)
        (work / "history-load-children").touch()
    if failed_reply:
        (work / "load-child-history").touch()
        write = HarnessRun._write_control_frame
        attempted = []

        async def blocked_drain():
            await asyncio.Future()

        async def fail_history_reply(run, data, **kwargs):
            if (frame := json.loads(data)).get("id") == 146:
                attempted.append(frame["result"])
                if budget == "reply-error":
                    raise BrokenPipeError("history reply")
                with monkeypatch.context() as patch:
                    patch.setattr(run._process.stdin, "drain", blocked_drain)
                    return await write(run, data, **kwargs)
            await write(run, data, **kwargs)

        monkeypatch.setattr(HarnessRun, "_write_control_frame", fail_history_reply)
    damaged = {
        "partial": b'{"jsonrpc":', "invalid-json": b'{"jsonrpc":\n', "invalid-utf8": b'\xff\n',
        "invalid-envelope": b'{"jsonrpc":"2.0"}\n',
        "unsupported-request": b'{"jsonrpc":"2.0","id":43,"method":"fixture/unsupported"}\n',
    }
    if budget in damaged:
        (work / "history-load-damaged").write_bytes(damaged[budget])
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        _, started, repeated = await _ticket_receipts(work, {"handoff"}, 3)
        assert started == repeated and started["state"] == "started"
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        if budget == "close-partial":
            (work / "history-close-partial").touch()
        if budget == "requests":
            monkeypatch.setattr("server.harness.run._NATIVE_REQUEST_COUNT", 0)
            (work / "history-load-damaged").write_bytes(b'{"jsonrpc":"2.0","id":43,"method":"session/request_permission"}\n')
        await _steer(managers[0], sid, "correction", "Keep the receiving result")
        # A failed control reply must wake validation before the 8 s history deadline.
        async with asyncio.timeout(5 if failed_reply else None):
            events = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        if failed_reply:
            assert attempted == [{"outcome": {"outcome": "cancelled"}}]
            rows = await db.load_messages(sid, include_terminal_identity=True)
            fact, = [fact for row in rows if row["type"] == "result"
                     for fact in (row.get("tool_input") or {}).get("native_response_evidence", {}).get("current", [])
                     if fact["rpc_id"] == 146]
            assert fact["delivery"] == ("may_have_written" if budget == "reply-timeout" else "not_written")
        assert events[-1]["content"]["status"] == "success"
        assert events[-1]["request_id"] == started["request_id"]
        original = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
        assert original["payload"]["fresh_native_id"] == started["native_id"]
        assert original["delivery_state"] == "confirmed"
        correction = await db.get_client_submission(sid, "correction")
        assert correction["delivery_state"] == "unknown"
        expected = "confirmed" if budget in {"available", "configured"} else "unknown"
        assert correction["payload"]["acp_history_installation"]["state"] == expected
        assert (await db.read_session_result(sid, started["request_id"])).reply_text() == (
            "Waiting for the receiving ACP responseGroup reply"
        )
        if budget in {"available", "exhausted"}:
            url = f"/api/sessions/{sid}/submissions"
            notices = (await client.get(url)).json()["items"]
            assert any(item["client_request_id"] == "correction" for item in notices) == (budget == "exhausted")
            if budget == "available":
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE client_submissions SET payload=json_set(payload,"
                                     "'$.acp_history_installation.attempt_id','other') "
                                     "WHERE session_id=? AND client_id='correction'", (sid,))
                assert (await client.get(f"{url}/correction")).json()["state"] == "unknown"
    if budget == "close-partial":
        close, = [frame for frame in _wire(work) if frame.get("method") == "session/close"
                  and frame["session"] == started["native_id"]]
        assert not group_exists(close["pid"])
        assert not any(frame.get("method") == "session/load" for frame in _wire(work))
        return
    load, = [frame for frame in _wire(work) if "load_mcp_servers" in frame]
    assert load["load_mcp_servers"] == [] and not group_exists(load["pid"])
    if budget == "configured":
        frames = [frame for frame in _wire(work) if frame["pid"] == load["pid"]]
        assert [frame["method"] for frame in frames if frame.get("method")][:8] == [
            "initialize", "session/new", "session/set_config_option", "session/set_config_option",
            "session/prompt", "session/prompt", "session/close", "session/load",
        ]
        assert all((frame["model"], frame["effort"]) == ("fixture-next", "high") for frame in frames if "prompt" in frame)


@pytest.mark.parametrize("boundary", ["stop", "deadline"])
async def test_duplicate_stop_between_two_original_acp_roots(acp_installation, monkeypatch, boundary):
    boot, db, work, agent_id = acp_installation
    managers = []
    for option in ("ticket-handoff-success", "ticket-handoff-finish-opening", "save-group-install"):
        (work / option).touch()
    (work / "group-install-case").write_text("probe5c")
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture steering ticket-handoff")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        old = await _steer(managers[0], sid, "amend", "Correction in the first root")
        await _ticket_receipts(work, {"handoff"}, 1)
        chat = managers[0].get_session(sid)
        await _commit_acp_proof(db, chat._run.backend, sid, "amend", "accepted")
        (work / "ticket-release-steer").touch()
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        _, started, _ = await _ticket_receipts(work, {"handoff"}, 3)
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")
                      and frame.get("request_id") == started["request_id"])
        await _send(socket, sid, "next", "fixture steering marked group-install")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        new = await _steer(managers[0], sid, "new-amend", "Correction in the receiving root")
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))

        receiving_root = started["native_id"]
        assert receiving_root != NATIVE_SESSION
        assert await db.retained_acp_history_roots(sid, chat._next_message_seq) == [receiving_root, NATIVE_SESSION]
        (work / "native-root-id").write_text(receiving_root)
        (work / "group-install-case").write_text("plain")
        observed_roots = []
        deadlines = []
        previous_count = len(_wire(work))
        retired, resume = asyncio.Event(), asyncio.Event()
        verify = agy_history.verify_acp_history

        async def after_probe(manager, owner, source, root, after_seq, **kwargs):
            observed_roots.append(root)
            deadlines.append(kwargs["deadline"])
            result = await verify(manager, owner, source, root, after_seq, **kwargs)
            if root == receiving_root:
                assert chat._run.backend is None
                retired.set()
                await resume.wait()
            return result

        monkeypatch.setattr(agy_history, "verify_acp_history", after_probe)
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        # Let the server exhaust its eight seconds and retire the probe before HTTP gives up.
        duplicate = asyncio.create_task(client.post(f"/api/sessions/{sid}/duplicate", json={}, timeout=12.0))
        try:
            await asyncio.wait_for(retired.wait(), 8)
            if boundary == "stop":
                await managers[0].interrupt(sid)
            else:
                # Leave the second process only the unused part of the original budget.
                (work / "native-root-id").write_text(NATIVE_SESSION)
                (work / "hold-load-response").touch()
                await asyncio.sleep(max(0, deadlines[0] - loop.time() - 4))
        finally:
            resume.set()
            response = await asyncio.wait_for(duplicate, 7)

        assert response.status_code == 201, response.text
        expected_roots = [receiving_root]
        if boundary == "deadline":
            expected_roots.append(NATIVE_SESSION)
            assert deadlines[0] == deadlines[1]
            assert 8 <= deadlines[0] - started_at < 9
            assert deadlines[0] <= loop.time() < deadlines[0] + 2
        assert observed_roots == expected_roots
        assert response.json()["acp_history_unverified"] == [old.request_id]
        assert (await db.get_submission_for_request(sid, new.request_id))["payload"]["acp_history_installation"]["state"] == "confirmed"
        controls = [frame for frame in _wire(work)[previous_count:] if frame.get("method") in {"session/close", "session/load"}]
        assert [(frame["method"], frame["session"]) for frame in controls] == [
            (method, root) for root in expected_roots for method in ("session/close", "session/load")]
        assert not any(group_exists(frame["pid"]) for frame in controls)


async def test_ticket_history_probe_retirement_failure_blocks_receiving_prompt(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    failure = RuntimeError("Fixture cannot prove history observer retirement")
    observations, notifications = [], []
    failed = asyncio.Event()
    previous_stop = HarnessRun._stop_process
    (work / "ticket-handoff-success").touch()
    (work / "ticket-handoff-finish-opening").touch()
    (work / "save-group-install").touch()

    def fatal(error, *, diagnostic=None):
        notifications.append(error)
        failed.set()

    monkeypatch.setattr(db.health, "fail", fatal)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        chat = managers[0].get_session(sid)

        async def fail_history_retirement(run):
            await previous_stop(run)
            if isinstance(run._driver, antigravity_history.AcpHistoryDriver):
                assert chat._run.retirements[id(run)].backend is run
                observations.append(run.retirement_observation)
                raise failure

        monkeypatch.setattr(HarnessRun, "_stop_process", fail_history_retirement)
        await _send(socket, sid, "ticket", "fixture steering ticket-handoff")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        await _steer(managers[0], sid, "amend", "Authorized receiving transition")
        await _ticket_receipts(work, {"handoff"}, 1)
        await _commit_acp_proof(db, chat._run.backend, sid, "amend", "accepted")
        (work / "ticket-release-steer").touch()
        await asyncio.wait_for(failed.wait(), 8)
        observation, = observations
        assert observation.state == "failed"
        with pytest.raises(RuntimeError) as original:
            await observation.wait()
        assert original.value is failure
        reported, = notifications
        assert isinstance(reported, RuntimeError) and reported is not failure
        assert str(reported) == "Private native history observation failed"
        assert not any("[ticket-handoff fixture-next-ticket]" in frame.get("prompt", "") for frame in _wire(work))
        handoff = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
        assert not handoff["payload"].get("fresh_native_id")
        assert all(item["state"] == "not_sent" and item["rpc_id"] is None for item in handoff["native_inputs"])


@pytest.mark.parametrize("acp_installation", ["portable"], indirect=True)
async def test_antigravity_ticket_facts_survive_restart_and_full_restore_but_not_account_transfer(
    acp_installation, tmp_path, monkeypatch,
):
    boot, source, work, agent_id = acp_installation
    source_config = settings.model_copy()
    source_host = tmp_path / ".gemini"
    source_host.mkdir()
    (source_host / "history.json").write_text("source host history")
    (work / "ticket-handoff-success").touch()
    await source.update_agent(agent_id, model="fixture-next", reasoning_effort="high")
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        receiving = await _events(socket, lambda frame: frame["type"] == "attempt_started")
        _, started, repeated = await _ticket_receipts(work, {"handoff"}, 3)
        assert started == repeated and started["state"] == "started"
        await _stop(socket, sid, receiving)
        assert (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1][
            "content"]["status"] == "interrupted"

    original = await source.get_client_submission(sid, "ticket")
    handoff = await source.get_client_submission(sid, "handoff:fixture-next-ticket")
    assert original["native_inputs"][0]["state"] == "accepted"
    assert handoff["native_inputs"][0]["state"] == "unknown"
    assert handoff["payload"]["handoff_start"]["rpc_id"] == handoff["native_inputs"][0]["rpc_id"]
    assert handoff["payload"]["handoff_intent"]["state"] == "activated"
    rows = await source.load_messages(sid)
    owner = (await source.get_agent(agent_id))["user_id"]
    assert verify_storage(source_config)["main_format_version"] == CURRENT_VERSION
    original_wire = _wire(work)

    restarted = Database(source_config.db_path)
    await restarted.initialize()
    try:
        async with boot(database=restarted) as (client, _):
            history = await client.get(f"/api/sessions/{sid}/messages", params={"before_seq": 10000})
            assert history.is_success
            assert await restarted.get_client_submission(sid, "handoff:fixture-next-ticket") == handoff
            assert await restarted.load_messages(sid) == rows
            assert _wire(work) == original_wire
    finally:
        await restarted.close()

    restored_path = tmp_path / "full-restore" / "main.db"
    restored_path.parent.mkdir()
    with closing(sqlite3.connect(source_config.db_path)) as stored, closing(sqlite3.connect(restored_path)) as target:
        stored.backup(target)
        chat_tables = ("sessions", "messages", "client_submissions")
        retained = {table: stored.execute(f"SELECT * FROM {table}").fetchall() for table in chat_tables}
        for field, unrelated in (("handoff_start.rpc_id", "another-rpc"), ("handoff_intent.batch_id", "other-batch")):
            if field == "handoff_intent.batch_id":
                another_batch = json.dumps({
                    "source": "human", "ticket_batch": "registered",
                    "operation": {"kind": "message", "content": "Separate registered batch", "attachment_ids": []},
                })
                target.execute("""INSERT INTO client_submissions(session_id, client_id, payload_sha256, request_id, payload)
                                  VALUES (?, 'other', 'digest', 'other-batch', ?)""", (sid, another_batch))
            target.execute("UPDATE client_submissions SET payload=json_set(payload,?,?) WHERE request_id=?",
                           ("$." + field, unrelated, handoff["request_id"]))
            with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
                verify_main(target)
            target.rollback()
        target.execute("UPDATE client_submissions SET delivery_state='confirmed' WHERE request_id=?", (handoff["request_id"],))
        with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
            verify_main(target)
        target.rollback()
        target.execute("UPDATE client_submissions SET execution_owner=? WHERE request_id=?",
                       (original["request_id"], handoff["request_id"]))
        with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
            verify_main(target)
        target.rollback()
    restored_config = source_config.model_copy(update={"db_path": str(restored_path)})
    assert verify_storage(restored_config)["main_format_version"] == CURRENT_VERSION
    restored = Database(restored_config.db_path)
    await restored.initialize()
    try:
        async with boot(database=restored) as (client, address):
            assert (await client.get(f"/api/sessions/{sid}/messages", params={"before_seq": 10000})).is_success
            assert await restored.get_client_submission(sid, "ticket") == original
            assert await restored.get_client_submission(sid, "handoff:fixture-next-ticket") == handoff
            assert await restored.load_messages(sid) == rows
            assert _wire(work) == original_wire
            (work / "refuse-resume").touch()
            result = (await _turn(address, sid, "restore-resume", "Continue the restored history"))[-1]["content"]
            assert result["status"] == "failed" and "session/resume (-32603)" in result["message"]
            assert [frame["method"] for frame in _wire(work)[len(original_wire):] if "method" in frame] == [
                "initialize", "session/resume",
            ]
            (work / "refuse-resume").unlink()
            resumed = (await _turn(address, sid, "restore-with-history", "Use the original native history"))[-1]["content"]
            assert resumed["status"] == "success"
            assert await restored.get_session_resume_id(sid) == handoff["native_inputs"][0]["thread_id"]
    finally:
        await restored.close()

    archive = tmp_path / "account.zip"
    export_account(source_config, owner, archive, home=tmp_path)
    destination = tmp_path / "account-import"
    target_host = destination / ".gemini"
    target_host.mkdir(parents=True)
    target_login = target_host / "history.json"
    target_login.write_text("target host history")
    imported = import_account(archive, home=destination)
    with closing(sqlite3.connect(imported.db_path)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        saved_agent = reader.execute("SELECT backend, credential_id, model, reasoning_effort FROM agents WHERE id=?",
                                     (agent_id,)).fetchone()
        assert saved_agent == (BACKEND, None, "fixture-next", "high")
        assert all(not reader.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall()
                   for table in (*chat_tables, "message_runtime_relations", "message_relation_command_events"))
    with monkeypatch.context() as target_environment:
        target_environment.setattr(Path, "home", classmethod(lambda cls: destination))
        profile = configure_service(imported, unit="octopus-portable-test.service", manager="user")
    assert str(target_host) not in profile.paths.values()
    assert sorted(target_host.iterdir()) == [target_login]
    assert target_login.read_text() == "target host history"
    assert not (destination / ".gemini.installation").exists()

    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    db_entry = Path(source_config.db_path).relative_to(tmp_path).as_posix()
    member = "files/" + db_entry
    for count, table in enumerate(chat_tables, start=1):
        with closing(sqlite3.connect(":memory:")) as carried:
            carried.deserialize(members[member])
            for selected in chat_tables[:count]:
                placeholders = ",".join("?" for _ in retained[selected][0])
                carried.executemany(f"INSERT INTO {selected} VALUES ({placeholders})", retained[selected])
            carried.commit()
            contaminated = carried.serialize()
        manifest["entries"][db_entry].update(size=len(contaminated), sha256=hashlib.sha256(contaminated).hexdigest())
        rejected = tmp_path / f"account-with-{table}.zip"
        with zipfile.ZipFile(rejected, "w") as package:
            package.writestr("manifest.json", json.dumps(manifest))
            package.writestr(member, contaminated)
            for name, content in members.items():
                if name not in {"manifest.json", member}:
                    package.writestr(name, content)
        refused_target = tmp_path / f"refused-{table}"
        # Inserting the saved messages also restores their relation rows.
        excluded = "(?:messages|message_runtime_relations)" if table == "messages" else table
        with pytest.raises(ValueError, match=f"Archive contains excluded {excluded} rows"):
            import_account(rejected, home=refused_target)
        assert not (refused_target / db_entry).exists()


async def test_antigravity_stop_revokes_handoff_start_before_commit(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    (work / "ticket-handoff-success").touch()
    stored, release = asyncio.Event(), asyncio.Event()
    original_exec, original_authority = Transaction.execute, db.require_run_authority
    tool_scope = None

    async def observe_scope(*args):
        nonlocal tool_scope
        await original_authority(*args)
        if (scope := current_scope()) is not None:
            tool_scope = scope

    async def hold_receipt(tx, sql, parameters=()):
        cursor = await original_exec(tx, sql, parameters)
        if "SET payload=json_set(payload,'$.handoff_start',json(?))" in sql:
            stored.set()
            await release.wait()
        return cursor

    monkeypatch.setattr(db, "require_run_authority", observe_scope)
    monkeypatch.setattr(Transaction, "execute", hold_receipt)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        await _events(socket, lambda frame: frame["type"] == "attempt_started")
        stop = None
        try:
            await asyncio.wait_for(stored.wait(), 5)
            assert tool_scope is not None and scope_is_live(tool_scope)
            stop = asyncio.create_task(managers[0].interrupt(sid))
            async with asyncio.timeout(3):
                while scope_is_live(tool_scope):
                    await asyncio.sleep(.01)
        finally:
            release.set()
            if stop is not None:
                await asyncio.wait_for(stop, 5)
        stopped = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
        row = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
        assert stopped["content"]["status"] == "interrupted" and row is not None
        assert "handoff_start" not in row["payload"] and "fresh_native_id" not in row["payload"]


@pytest.mark.parametrize(("instruction", "outcome", "published", "applied"), [
    ("adopt", "success", "adopted", True),
    ("progress", "success", None, True),
    ("limit", "success", "adopted", True),
    ("adopt", "success-after-batch-stopped", "not_applied", False),
    ("adopt", "success-after-authorization-revoked", "not_applied", False),
    ("adopt", "fail-after-ack", "not_applied", False),
    ("adopt", "reject", "not_applied", False),
    ("adopt", "unknown", "not_applied", False),
    ("adopt", "stop", "not_applied", False),
])
async def test_antigravity_supplement_is_settled_with_receiving_turn_result(
    acp_installation, instruction, outcome, published, applied,
):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _queue_ticket_supplement(socket, work, sid, f"fixture ticket directive {instruction}")
        prefix = await _events(socket, lambda frame: frame["type"] == "attempt_started")
        pending, repeated = await _ticket_receipts(work, {"adopt_ticket_batch_update", "limit_ticket_batch"}, 2)
        assert pending == repeated and pending["state"] == "registered" and pending["pending_confirmation"] is True
        batch_id = pending["original_request_id"]
        before = await db.get_client_submission(sid, "supplement")
        assert before is not None and before["delivery_state"] == "unknown" and before["terminal"] is None
        assert "ticket_batch_update_for" not in before["payload"] and "finish_ticket_batch_for" not in before["payload"]
        assert await db.ticket_batch_state(sid, batch_id) == "registered"
        if instruction == "limit":
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as copy:
                source.backup(copy)
                verify_main(copy)
                copy.execute("""INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,payload)
                              SELECT session_id,'other','digest','other-batch',payload FROM client_submissions
                              WHERE session_id=? AND request_id=?""", (sid, batch_id))
                copy.execute("UPDATE client_submissions SET payload=json_set(payload,'$.ticket_instruction_intent.batch_id','other-batch') "
                             "WHERE request_id=?", (before["request_id"],))
                with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
                    verify_main(copy)
        if outcome == "success-after-batch-stopped":
            assert await db.stop_ticket_batch(sid, batch_id)
        if outcome == "success-after-authorization-revoked":
            owner = (await db.get_session_binding(sid))["user_id"]
            assert await db.set_user_disabled(owner, at=datetime.now(UTC).isoformat())
        if outcome == "stop":
            await _stop(socket, sid, prefix)
        else:
            (work / "ticket-supplement-outcome").write_text(outcome)
        if outcome == "success-after-authorization-revoked":
            async with asyncio.timeout(5):
                while (saved_terminal := await db.get_committed_terminal(sid, before["request_id"])) is None:
                    await asyncio.sleep(.01)
            terminal = {"content": saved_terminal}
            assert await db.set_user_disabled(owner, at=None)
            assert (await client.get(f"/api/sessions/{sid}/messages")).status_code == 401
            token = await UserManager(db).issue_token(owner)
            client.headers["Authorization"] = f"Bearer {token}"
        else:
            terminal = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
        assert terminal["content"].get("ticket_supplement") == published
        supplement = await db.get_client_submission(sid, "supplement")
        assert supplement is not None and supplement["terminal"] == terminal["content"]
        payload = supplement["payload"]
        if outcome == "fail-after-ack":
            assert terminal["content"]["status"] == "failed" and supplement["delivery_state"] == "confirmed"
        if applied:
            evidence_key = "finish_ticket_batch_for" if instruction == "limit" else "ticket_batch_update_for"
            assert payload[evidence_key] == batch_id
            assert bool(payload.get("ticket_batch_progress_only")) == (instruction == "progress")
            assert await db.ticket_batch_state(sid, batch_id) == ("finishing" if instruction == "limit" else "registered")
        else:
            assert "ticket_batch_update_for" not in payload and "finish_ticket_batch_for" not in payload
        history = await client.get(f"/api/sessions/{sid}/messages", params={"before_seq": 10000})
        assert history.status_code == 200
        saved = next(message["content"] for message in history.json()["messages"]
                     if message["type"] == "result" and message["content"]["request_id"] == before["request_id"])
        assert saved == terminal["content"]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            verify_main(reader)
        if applied and instruction == "adopt":
            await _send(socket, sid, "next-supplement", "fixture ticket directive progress")
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            next_input = await db.get_client_submission(sid, "next-supplement")
            assert next_input["payload"]["ticket_batch_update_for"] == batch_id


@pytest.mark.parametrize("status", ["adopted", "not_applied"])
async def test_antigravity_copied_ticket_result_survives_source_deletion(acp_installation, status):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        source = await _conversation(client, work, agent_id)
        await _queue_ticket_supplement(socket, work, source, "fixture ticket directive adopt")
        pending, _ = await _ticket_receipts(work, {"adopt_ticket_batch_update"}, 2)
        if status == "not_applied":
            assert await db.stop_ticket_batch(source, pending["original_request_id"])
        (work / "ticket-supplement-outcome").write_text("success")
        terminal = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]["content"]
        assert terminal["status"] == "success" and terminal["ticket_supplement"] == status

        copy = await client.post(f"/api/sessions/{source}/duplicate", json={})
        assert copy.status_code == 201, copy.text
        fork = copy.json()["id"]
        assert await db.get_submission_for_request(fork, terminal["request_id"]) is None
        assert (await client.delete(f"/api/sessions/{source}")).status_code == 204
        assert await db.get_session_binding(source) is None
        history = await client.get(f"/api/sessions/{fork}/messages", params={"before_seq": 10000})
        assert history.status_code == 200
        assert terminal in [message["content"] for message in history.json()["messages"]]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            verify_main(reader)
            wrong_status = "not_applied" if status == "adopted" else "adopted"
            reader.execute(
                "UPDATE messages SET content=json_set(content,'$.ticket_supplement',?) WHERE session_id=? AND terminal_request_id=?",
                (wrong_status, fork, terminal["request_id"]),
            )
            with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
                verify_main(reader)
            reader.rollback()
            reader.execute(
                "UPDATE messages SET content=json_remove(content,'$.ticket_supplement') "
                "WHERE session_id=? AND terminal_request_id=?", (fork, terminal["request_id"]),
            )
            with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
                verify_main(reader)
            reader.rollback()
            reader.execute(
                "UPDATE messages SET tool_input=json_remove(tool_input,'$.copied_input') WHERE session_id=? AND role='user'",
                (fork,),
            )
            with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
                verify_main(reader)


@pytest.mark.parametrize("copy_result", [False, True], ids=["original", "fork-without-source"])
async def test_antigravity_ticket_result_verifies_the_stored_identity(acp_installation, copy_result):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        source = await _conversation(client, work, agent_id)
        await _queue_ticket_supplement(socket, work, source, "fixture ticket directive adopt")
        await _ticket_receipts(work, {"adopt_ticket_batch_update"}, 2)
        (work / "ticket-supplement-outcome").write_text("success")
        terminal = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]["content"]
        assert terminal["ticket_supplement"] == "adopted"
        sid = source
        if copy_result:
            copy = await client.post(f"/api/sessions/{source}/duplicate", json={})
            assert copy.status_code == 201, copy.text
            sid = copy.json()["id"]
            assert (await client.delete(f"/api/sessions/{source}")).status_code == 204
            assert await db.get_session_binding(source) is None
        receipt = ("tool_input=json_set(tool_input,'$.ticket_supplement_receipt',"
                   "printf('%s',tool_input -> '$.ticket_supplement_receipt'))")
        terminal_corruptions = {
            "attempt": "tool_input=json_set(tool_input,'$.attempt_context.attempt_id','different-id')",
            "stringified-receipt": receipt,
            "type": "type='text'",
            "outcome-kind": "content=json_remove(content,'$.kind')",
        }
        carrier_corruptions = {}
        if copy_result:
            terminal_corruptions["terminal-key"] = "terminal_request_id=NULL"
            carrier_corruptions = {
                "transport": "tool_input=json_remove(tool_input,'$.copied_input.native_inputs[0].transport')",
                "kind": "tool_input=json_remove(tool_input,'$.copied_input.native_inputs[0].kind')",
            }
        else:
            terminal_corruptions["request"] = "content=json_set(content,'$.request_id','different-id')"
            terminal_corruptions["operation"] = "content=json_set(content,'$.operation','compact')"

        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION
            for target, corruptions in (
                ("terminal_request_id", terminal_corruptions),
                ("json_extract(tool_input, '$.copied_input.request_id')", carrier_corruptions),
            ):
                for name, assignment in corruptions.items():
                    reader.execute("SAVEPOINT corrupt_ticket")
                    try:
                        updated = reader.execute(
                            f"UPDATE messages SET {assignment} WHERE session_id=? AND {target}=?",
                            (sid, terminal["request_id"]),
                        )
                        assert updated.rowcount == 1
                        with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
                            verify_main(reader)
                    except (AssertionError, pytest.fail.Exception) as error:
                        error.add_note(name)
                        raise
                    finally:
                        reader.execute("ROLLBACK TO corrupt_ticket")
                        reader.execute("RELEASE corrupt_ticket")
            assert verify_main(reader) == CURRENT_VERSION


async def test_antigravity_final_acceptance_can_close_before_native_ack(acp_installation):
    boot, db, work, agent_id = acp_installation
    for marker in ("ticket-handoff-success", "ticket-final-acceptance", "ticket-handoff-finish-opening"):
        (work / marker).touch()
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
        source = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
        opening = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
        finish, = [frame["ticket_receipt"] for frame in _wire(work) if frame.get("ticket_tool") == "finish_ticket_batch"]
        receipts = [frame["ticket_receipt"] for frame in _wire(work) if frame.get("ticket_tool") == "handoff"]
        assert receipts[1]["native_delivery_state"] == "unknown"
        assert finish == {"state": "stopped", "original_request_id": source["content"]["request_id"]}
        assert await db.ticket_batch_state(sid, finish["original_request_id"]) == "stopped"
        assert opening["content"]["status"] == "success"
        row = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
        assert row is not None and row["delivery_state"] == "confirmed"
        assert row["payload"]["fresh_native_id"] == receipts[1]["native_id"]


@pytest.mark.parametrize("opening_success, answer", [
    (False, "versioned"), (True, "versioned"), (True, "missing"), (True, "stopped"),
])
async def test_antigravity_vera_starts_on_domain_receipt_and_return_requires_success(
    acp_installation, managed_acp_peer, opening_success, answer,
):
    boot, db, work, agent_id = acp_installation
    for marker in ("ticket-handoff-success", "ticket-review", "ticket-handoff-finish-opening"):
        (work / marker).touch()
    if not opening_success:
        (work / "ticket-opening-outcome").write_text("reject")
    if answer == "missing":
        (work / "ticket-vera-unproven").touch()
    if answer == "stopped":
        (work / "ticket-stop-return").touch()
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        binding = await db.get_session_binding(sid)
        vera = await AgentManager(db).create_agent(name="Vera", backend=BACKEND, user_id=binding["user_id"])
        await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        opening = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
        assert opening["content"]["status"] == ("success" if opening_success else "failed")
        latest = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
        assert latest is not None and bool(latest["payload"].get("fresh_native_id")) == opening_success
        receipt = (await _ticket_receipts(work, {"handoff"}, 3))[1]
        assert receipt["state"] == "started" and receipt["native_delivery_state"] == "unknown"
        assert not await db.request_in_model_history(sid, (await db.get_client_submission(sid, "ticket"))["request_id"], None)
        assert await db.request_in_model_history(sid, latest["request_id"], None)
        route = await client.get(f"/api/sessions/{sid}/delegations")
        review, = route.json()
        assert review["target_agent_id"] == vera["id"] and review["state"] == "running"
        (work / "ticket-release-vera").touch()
        async with asyncio.timeout(10):
            while True:
                review, = (await client.get(f"/api/sessions/{sid}/delegations")).json()
                if review["terminal_disposition"] is not None:
                    break
                await asyncio.sleep(.01)
        assert review["state"] == "completed" and review["terminal_disposition"] == ("accepted" if opening_success else "closed"), review
        if answer == "stopped":
            frames = await _events(socket, lambda frame: frame["type"] == "assistant_delta"
                                   and frame["session_id"] == sid and "Waiting for Stop" in frame["content"])
            await _stop(socket, sid, [frame for frame in frames if frame.get("session_id") == sid])
        if opening_success:
            terminal = (await _events(socket, lambda frame: frame["type"] == "result"
                                      and frame.get("terminal") and frame["session_id"] == sid))[-1]
            if answer == "stopped":
                assert terminal["content"]["status"] == "interrupted"
                assert terminal["content"]["recording_integrity"] == "complete"
                original = await db.get_submission_for_request(sid, terminal["request_id"])
                proof, = original["native_inputs"]
                assert (proof["state"], proof["stop_reason"]) == ("unknown", "cancelled")
        returned = [message for message in await db.load_messages(sid)
                    if (message.get("tool_input") or {}).get("request_context", {}).get("source") == "delegation"]
        assert bool(returned) == opening_success
        if opening_success and answer in {"versioned", "stopped"}:
            assert returned[0]["content"].startswith("[agent-reply:")
            assert returned[0]["content"].endswith("\nIndependent review complete")
        elif answer == "missing":
            assert returned[0]["content"].startswith("[agent-error:")
            assert "reply_unavailable" in returned[0]["content"] and "Independent review complete" not in returned[0]["content"]
        assert sum(frame.get("method") == "session/prompt" for frame in _wire(work)) == (4 if opening_success else 3)


@pytest.mark.parametrize("after_commit", [False, True])
async def test_antigravity_ticket_settlement_commit_survives_restart_without_replay(
    acp_installation, monkeypatch, after_commit, outcomes,
):
    boot, db, work, agent_id = acp_installation
    original_append, original_terminal = db._append_message, db.record_terminal
    fault = asyncio.Event()
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _queue_ticket_supplement(socket, work, sid, "fixture ticket directive adopt")
        pending, _ = await _ticket_receipts(work, {"adopt_ticket_batch_update"}, 2)
        carrier = pending["input_id"]

        async def fail_inside_transaction(tx, *args, **fields):
            await original_append(tx, *args, **fields)
            if fields.get("terminal_request_id") == carrier:
                fault.set()
                raise RuntimeError("Fixture lost Owner after the provisional terminal insert")

        async def fail_after_transaction(**fields):
            committed = await original_terminal(**fields)
            if fields["request_id"] == carrier:
                repeated = await original_terminal(**fields)
                assert repeated == committed
                for binding in ("attempt_id", "execution_generation"):
                    from server.db.sessions import TerminalConflict

                    with pytest.raises(TerminalConflict, match="terminal record conflict") as refusal:
                        await original_terminal(**(fields | {binding: "different-binding"}))
                    prior = refusal.value.existing
                    assert prior is not None and prior.created_at == fields["created_at"]
                    assert prior.outcome["status"] == "success" and prior.outcome["request_id"] == carrier
                fault.set()
                raise RuntimeError("Fixture lost the committed terminal acknowledgement")
            return committed

        if after_commit:
            monkeypatch.setattr(db, "record_terminal", fail_after_transaction)
        else:
            monkeypatch.setattr(db, "_append_message", fail_inside_transaction)
        (work / "ticket-supplement-outcome").write_text("success")
        await asyncio.wait_for(fault.wait(), 8)
        row = await db.get_submission_for_request(sid, carrier)
        assert row is not None
        if after_commit:
            assert row["terminal"]["ticket_supplement"] == "adopted"
            assert row["payload"]["ticket_batch_update_for"] == pending["original_request_id"]
        else:
            assert row["terminal"] is None and "ticket_batch_update_for" not in row["payload"]
    monkeypatch.setattr(db, "_append_message", original_append)
    monkeypatch.setattr(db, "record_terminal", original_terminal)
    observed, = [r for r in outcomes if r.request_id == carrier]
    if after_commit:
        assert observed.outcome == "success" and observed.backend == BACKEND and observed.duration_ms is not None
    else:
        assert observed.outcome == "unconfirmed"
    async with boot() as (client, _):
        status = (await client.get(f"/api/sessions/{sid}/submissions/supplement")).json()
        if after_commit:
            assert status["outcome"]["ticket_supplement"] == "adopted"
        else:
            assert status.get("outcome") is None
            row = await db.get_submission_for_request(sid, carrier)
            assert row["payload"]["ticket_instruction_intent"]["state"] == "discarded"
            assert "ticket_batch_update_for" not in row["payload"]
        assert sum(frame.get("method") == "session/prompt" for frame in _wire(work)) == 2


@pytest.fixture
def managed_acp_peer(acp_peer):
    # initialize.agentInfo from the new and resumed 1.5.31 ACP traces.
    (acp_peer / "fixture-agent-name").write_text("Antigravity ACP Server")
    (acp_peer / "fixture-agent-version").write_text("1.5.31")


async def test_acp_background_from_before_handoff_stays_in_the_original_job(acp_installation, managed_acp_peer):
    boot, _, work, agent_id = acp_installation
    managers = []
    for marker in ("ticket-handoff-success", "ticket-old-background"):
        (work / marker).touch()
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture ticket handoff before ACK")
        try:
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            await _events(socket, lambda frame: frame["type"] == "attempt_started" and frame["session_id"] == sid)
            task, = (await client.get(f"/api/sessions/{sid}/bg-tasks")).json()
            async with asyncio.timeout(5):
                while (run := managers[0].get_session(sid)._run.backend) is None or run.active_input_target is None:
                    await asyncio.sleep(.01)
                handoff = (await client.get(f"/api/sessions/{sid}/submissions/handoff:fixture-next-ticket")).json()
                assert handoff["execution"]["delivery_state"] == "unknown"
                (work / "release-old-background").touch()
                while not (record := (await client.get(f"/api/sessions/{sid}/bg-tasks/{task['id']}")).json())[
                    "delivery_disposition"
                ]:
                    await asyncio.sleep(.01)
            assert (record["status"], record["delivery_disposition"], record["stdout"]) == (
                "completed", "stopped", "Old ticket output",
            )
            assert (await client.get(f"/api/sessions/{sid}/submissions/bg:bg:{task['id']}")).status_code == 404
            assert not any("Old ticket output" in frame.get("prompt", "") for frame in _wire(work))
            assert await managers[0].interrupt(sid)
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        finally:
            (work / "release-old-background").touch()


async def _retained_input(client, url):
    async with asyncio.timeout(5):
        while True:
            response = await client.get(url)
            if response.status_code != 404:
                assert response.status_code == 200, response.text
                return response.json()
            await asyncio.sleep(.01)


async def test_acp_late_background_keeps_its_place_across_a_new_request_and_connection(acp_installation, managed_acp_peer):
    boot, _, work, agent_id = acp_installation
    release = work / "release-steering"
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}"
        try:
            await _send(socket, sid, "original", "fixture steering managed-delayed")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            task, = (await client.get(f"{url}/bg-tasks")).json()
            delivery = f"{url}/submissions/bg:bg:{task['id']}"
            release.touch()
            await _events(socket, lambda frame: frame.get("terminal"))
            release.unlink()
            await _send(socket, sid, "replacement", "fixture steering managed-successor")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            current, = [row for row in (await client.get(f"{url}/bg-tasks")).json() if row["id"] != task["id"]]
            state = (await client.get(url)).json()["dispatch_state"]
            assert state["input_action"] == "steer"
            (work / "release-background").touch()
            previous = await _retained_input(client, delivery)
            assert previous["disposition"] == "accepted"
            (work / "release-successor").touch()
            successor = await _retained_input(client, f"{url}/submissions/bg:bg:{current['id']}")
            assert successor["disposition"] == "accepted"
            await _send(socket, sid, "later", "Following human input")
            later = (await _events(socket, lambda frame: frame["type"] == "submission"
                                   and frame.get("client_request_id") == "later"))[-1]
            assert later["disposition"] == "accepted"
            state = (await client.get(url)).json()["dispatch_state"]
            assert [item["request_id"] for item in state["items"]] == [
                previous["request_id"], successor["request_id"], later["request_id"],
            ]
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
                "fixture steering managed-delayed", "fixture steering managed-successor",
            ]
        finally:
            (work / "release-background").touch()
            (work / "release-successor").touch()
            release.touch()
        await _events(socket, lambda frame: frame.get("terminal") and frame.get("request_id") == later["request_id"])
        saved = (await client.get(delivery)).json()
        assert saved["execution"]["execution_owner_request_id"] == previous["request_id"]
        prompts = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        assert len(prompts) == 5 and "Managed background output" in prompts[2]
        assert "Current background output" in prompts[3] and prompts[4] == "Following human input"


async def test_acp_older_outstanding_reply_does_not_keep_a_return_target_alive(acp_installation, managed_acp_peer):
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}"
        try:
            await _send(socket, sid, "original", "fixture steering managed-delayed")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            task, = (await client.get(f"{url}/bg-tasks")).json()
            delivery = f"{url}/submissions/bg:bg:{task['id']}"
            await _steer(managers[0], sid, "first", "First human update")
            await _steer(managers[0], sid, "second", "Second human update")
            await _events(socket, lambda event: event.get("tool_use_id", "").endswith(":two-written"))
            (work / "release-steering").touch()
            await _events(socket, lambda event: event.get("tool_use_id", "").endswith(":opening-ended"))
            (work / "release-last").touch()
            await _events(socket, lambda event: event.get("tool_use_id", "").endswith(":tail-ended"))
            (work / "release-background").touch()
            admitted = await _retained_input(client, delivery)
            assert admitted["disposition"] == "accepted"
            assert admitted["execution"]["delivery_state"] == "none"
            assert not any("Managed background output" in frame.get("prompt", "") for frame in _wire(work))
            await _send(socket, sid, "later", "Following human input")
            later = (await _events(socket, lambda event: event["type"] == "submission"
                                   and event.get("client_request_id") == "later"))[-1]
            assert later["disposition"] == "accepted"
            state = (await client.get(url)).json()["dispatch_state"]
            assert [item["request_id"] for item in state["items"]] == [admitted["request_id"], later["request_id"]]
        finally:
            for marker in ("release-steering", "release-last", "release-first", "release-background"):
                (work / marker).touch()
        await _events(socket, lambda frame: frame.get("terminal") and frame.get("request_id") == later["request_id"])
        saved = (await client.get(delivery)).json()
        assert saved["execution"]["execution_owner_request_id"] == admitted["request_id"]
        following = (await client.get(f"{url}/submissions/later")).json()
        assert following["execution"]["execution_owner_request_id"] == later["request_id"]
        prompts = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        assert len(prompts) == 5 and "Managed background output" in prompts[3] and prompts[4] == "Following human input"


@pytest.mark.parametrize("disconnect", [False, True])
async def test_acp_background_keeps_its_own_execution_and_receipt_after_restart(
    acp_installation, managed_acp_peer, disconnect,
):
    boot, db, work, agent_id = acp_installation
    if disconnect:
        (work / "disconnect-background").touch()
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}"
        try:
            await _send(socket, sid, "root", "fixture steering managed-order")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            task, = (await client.get(f"{url}/bg-tasks")).json()
            delivery = f"{url}/submissions/bg:bg:{task['id']}"
            queued = await _retained_input(client, delivery)
            assert queued["disposition"] == "accepted" and queued["execution"]["delivery_state"] == "none"
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering managed-order"]
        finally:
            (work / "release-steering").touch()
        await _events(socket, lambda event: event.get("terminal") and event.get("request_id") == queued["request_id"])
        saved = (await client.get(delivery)).json()
        assert saved["request_id"] == saved["execution"]["execution_owner_request_id"] == queued["request_id"]
        native, = saved["execution"]["native_inputs"]
        assert native["kind"] == "start" and native["state"] == ("unknown" if disconnect else "accepted")
        assert saved["execution"]["delivery_state"] == ("unknown" if disconnect else "confirmed")
        assert (await client.get(f"{url}/bg-tasks/{task['id']}")).json()["status"] == "completed"
        sent = [frame for frame in _wire(work) if "Managed background output" in frame.get("prompt", "")]
        assert len(sent) == 1 and sent[0]["rpc"] == native["rpc_id"]
        from server.knowledge import decode_context

        row = await db.get_client_submission(sid, f"bg:bg:{task['id']}")
        assert decode_context(row["payload"]["knowledge"]).trusted_request == "fixture steering managed-order"
    managers = []
    async with boot(managers.append) as (client, _):
        restored = await bg_tasks.bg_task_manager.get_task(task["id"])
        assert restored is not None and restored._return_attempt_id is None
        duplicate = await managers[0].deliver_bg_result(restored)
        assert duplicate.request_id == saved["request_id"]
        assert (await client.get(delivery)).json() == saved
        assert [frame for frame in _wire(work) if "Managed background output" in frame.get("prompt", "")] == sent


async def test_acp_unknown_steer_cannot_borrow_a_different_group(acp_installation):
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "root", "fixture steering disconnect")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        await _steer(managers[0], sid, "first", "First correction")
        await _steer(managers[0], sid, "second", "Second correction")
        await _events(socket, lambda frame: frame.get("terminal"))
        opening = (await client.get(f"/api/sessions/{sid}/submissions/root")).json()
        saved = (await client.get(f"/api/sessions/{sid}/submissions/first")).json()
        carrier, = opening["execution"]["native_inputs"]
        native, = saved["execution"]["native_inputs"]
        assert native["state"] == carrier["state"] == "unknown"
        assert native["owner_request_id"] == saved["execution"]["execution_owner_request_id"] == opening["request_id"]
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored, closing(sqlite3.connect(":memory:")) as copy:
        assert verify_main(stored) == CURRENT_VERSION
        stored.backup(copy)
        for field, invalid in (("connection_generation", "stale"), ("thread_id", "other"), ("rpc_id", carrier["rpc_id"])):
            copy.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,?,?) WHERE request_id=?",
                         (f"$[0].{field}", invalid, saved["request_id"]))
            with pytest.raises(RuntimeError, match="invalid (current native input|ACP resume exit) evidence"):
                verify_main(copy)
            copy.rollback()


@pytest.mark.parametrize("mismatch", ["name", "version", None])
async def test_acp_human_steers_before_a_background_result_but_cannot_overtake_it(
    acp_installation, managed_acp_peer, mismatch,
):
    boot, _, work, agent_id = acp_installation
    if mismatch:
        (work / f"fixture-agent-{mismatch}").unlink()
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}"
        try:
            await _send(socket, sid, "root", "fixture steering managed-human")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            task, = (await client.get(f"{url}/bg-tasks")).json()
            await _send(socket, sid, "human", "First human update")
            async with asyncio.timeout(5):
                while not any(frame.get("prompt") == "First human update" for frame in _wire(work)):
                    await asyncio.sleep(.01)
            (work / "release-background").touch()
            delivery = f"{url}/submissions/bg:bg:{task['id']}"
            queued = await _retained_input(client, delivery)
            assert queued["disposition"] == "accepted" and queued["execution"]["delivery_state"] == "none"
            await _send(socket, sid, "later", "Following human input")
            later = (await _events(socket, lambda event: event["type"] == "submission"
                                   and event.get("client_request_id") == "later"))[-1]
            assert later["disposition"] == "accepted"
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
                "fixture steering managed-human", "First human update",
            ]
        finally:
            (work / "release-background").touch()
            (work / "release-steering").touch()
        await _events(socket, lambda frame: frame.get("terminal") and frame.get("request_id") == later["request_id"])
        human = (await client.get(f"{url}/submissions/human")).json()
        assert human["disposition"] == "steered" and human["execution"]["delivery_state"] == "confirmed"
        assert (await client.get(delivery)).json()["execution"]["execution_owner_request_id"] == queued["request_id"]
        prompts = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        assert len(prompts) == 4 and "Managed background output" in prompts[2] and prompts[3] == "Following human input"


@pytest.mark.parametrize("resume", [False, True], ids=["new", "resume"])
@pytest.mark.parametrize("ending", ["ordered", "revoked", "paused"])
async def test_acp_returns_follow_admission_even_when_the_target_closes(
    acp_installation, managed_acp_peer, monkeypatch, resume, ending,
):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}"
        if resume:
            assert (await _turn(address, sid, "first", "Create history"))[-1]["content"]["status"] == "success"
        offset = len(_wire(work))
        background = bg_tasks.bg_task_manager
        deliver = background._deliver_cb
        release = asyncio.Event()

        async def wait_for_delegation(record):
            (work / "background-finished").touch()
            await release.wait()
            return await deliver(record)

        monkeypatch.setattr(background, "_deliver_cb", wait_for_delegation)
        async with connect(address) as socket:
            try:
                await _send(socket, sid, "root", "fixture steering managed-pair")
                prefix = await _events(socket, lambda frame: frame["type"] == "assistant_delta"
                                       and frame.get("session_id") == sid)
                assert (work / "background-finished").exists()
                task, = (await client.get(f"{url}/bg-tasks")).json()
                review, = (await client.get(f"{url}/delegations")).json()
                delegated = f"{url}/submissions/delegation:agent-terminal:{review['work_id']}"
                finished = f"{url}/submissions/bg:bg:{task['id']}"
                first = await _retained_input(client, delegated)
                assert (await client.get(finished)).status_code == 404
                release.set()
                second = await _retained_input(client, finished)
                backlog = [first["request_id"], second["request_id"]]
                assert first["disposition"] == second["disposition"] == "accepted"
                if ending == "revoked":
                    await db.update_agent(agent_id, mcp_servers=[])
                detail = (await client.get(url)).json()
                state = detail["dispatch_state"]
                assert state["input_action"] == "queued", state
                assert detail["input_reason"] == state["input_reason"] == "earlier_delegation"
                assert [item["request_id"] for item in state["items"]] == backlog
                if ending == "paused":
                    await _stop(socket, sid, prefix)
                    await _events(socket, lambda frame: frame.get("terminal") and frame.get("session_id") == sid)
                await _send(socket, sid, "correction", "Human correction")
                correction = (await _events(socket, lambda event: event["type"] == "submission"
                                             and event.get("client_request_id") == "correction"))[-1]
                assert correction["disposition"] == "accepted"
                if ending == "paused":
                    await _events(socket, lambda frame: frame.get("terminal")
                                  and frame.get("request_id") == correction["request_id"])
                    paused = (await client.get(url)).json()["dispatch_state"]
                    assert paused["paused"] and [i["request_id"] for i in paused["items"]] == backlog
                    assert (await client.post(f"{url}/dispatch/resume")).is_success
                else:
                    state = (await client.get(url)).json()["dispatch_state"]
                    assert [i["request_id"] for i in state["items"]] == [*backlog, correction["request_id"]]
            finally:
                release.set()
                (work / "release-steering").touch()
            for link, receipt in ((delegated, first), (finished, second), (f"{url}/submissions/correction", correction)):
                async with asyncio.timeout(10):
                    while (stored := (await client.get(link)).json())["execution"]["state"] != "done":
                        await asyncio.sleep(.01)
                assert stored["execution"]["execution_owner_request_id"] == receipt["request_id"]
            wire = _wire(work)[offset:]
            turns = [f for f in wire if "prompt" in f and "Fixture paired review" not in f["prompt"]]
            assert next(f["method"] for f in wire if f.get("method") in {"session/new", "session/resume"}) == (
                "session/resume" if resume else "session/new"
            )
            assert len(turns) == len({frame["pid"] for frame in turns}) == 4
            tail = [f["prompt"] for f in turns[1:]]
            assert tail.pop(0 if ending == "paused" else -1) == "Human correction"
            assert "Paired review finished" in tail[0] and "Managed background output" in tail[1]


async def test_acp_stop_keeps_background_paused_through_a_human_correction(acp_installation, managed_acp_peer):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        url = f"/api/sessions/{sid}"
        async with connect(address) as socket:
            await _send(socket, sid, "root", "fixture steering managed-order")
            prefix = await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            task, = (await client.get(f"{url}/bg-tasks")).json()
            delivery = f"{url}/submissions/bg:bg:{task['id']}"
            admitted = await _retained_input(client, delivery)
            assert admitted["disposition"] == "accepted"
            await _stop(socket, sid, prefix)
            await _events(socket, lambda frame: frame.get("terminal"))
        await _turn(address, sid, "correction", "Apply this correction", match_request=True)
        state = (await client.get(url)).json()["dispatch_state"]
        assert state["paused"] and [item["request_id"] for item in state["items"]] == [admitted["request_id"]]
        assert (await client.get(delivery)).json()["execution"]["delivery_state"] == "none"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering managed-order", "Apply this correction",
        ]
        assert (await client.post(f"{url}/dispatch/resume")).is_success
        async with asyncio.timeout(5):
            while (saved := (await client.get(delivery)).json())["execution"]["state"] != "done":
                await asyncio.sleep(.01)
        assert saved["request_id"] == saved["execution"]["execution_owner_request_id"] == admitted["request_id"]
        assert sum("Managed background output" in frame.get("prompt", "") for frame in _wire(work)) == 1


@pytest.mark.parametrize("parent_backend", [BACKEND, "codex"])
async def test_acp_vera_returns_only_her_root_answer_and_keeps_native_details(
    acp_installation, managed_acp_peer, monkeypatch, parent_backend,
):
    from server.harness import codex_app_server
    from tests.native_app_server import PEER, inject, terminal, wire_frames

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    eligible = parent_backend == "codex"
    agent = await db.get_agent(agent_id)
    await AgentManager(db).create_agent(name="Vera", backend=BACKEND, user_id=agent["user_id"])
    if parent_backend == "codex":
        harness = get_harness("codex")
        monkeypatch.setattr(harness, "profile", replace(codex_app_server.profile(),
            build_turn_argv=lambda context: ([sys.executable, "-u", str(PEER), str(work), "steer_wait"],
                {"cwd": context.working_dir, "env": {"CODEX_HOME": str(work / "codex-home")}})))

    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id, backend=parent_backend)
        rounds = f"/api/sessions/{sid}/delegations"
        async with connect(address) as socket:
            prompt = "fixture steering managed-delegation" if parent_backend == BACKEND else "Await Vera's result"
            await _send(socket, sid, "root", prompt, backend=parent_backend)
            try:
                if parent_backend == "codex":
                    await _events(socket, lambda frame: frame["type"] == "tool_use")
                    parent = managers[0].get_session(sid)
                    run = parent._run.backend
                    token = mint(sid, user_id=parent.user_id, run_lease_id=run.run_lease_id,
                                 wiki_task_id=parent._run.wiki_task_id)
                    reply = await client.post(rounds, headers={"Authorization": f"Bearer {token}"}, json={
                        "agent_name": "Vera", "request": "Fixture managed child details",
                    })
                    assert reply.status_code == 201, reply.text
                async with asyncio.timeout(5):
                    while not (records := (await client.get(rounds)).json()):
                        await asyncio.sleep(.01)
                admitted, = records
                work_id = admitted["work_id"]
                delivery = f"/api/sessions/{sid}/submissions/delegation:agent-terminal:{work_id}"
                native = await _retained_input(client, delivery)
                assert native["disposition"] == ("steered" if eligible else "accepted")
                if eligible:
                    async with asyncio.timeout(5):
                        while (native := (await client.get(delivery)).json())["execution"]["delivery_state"] != "confirmed":
                            await asyncio.sleep(.01)
                else:
                    assert native["execution"]["delivery_state"] == "none"
                    assert not any("Vera original root answer" in frame.get("prompt", "") for frame in _wire(work))
                domain, = (await client.get(rounds)).json()
                assert domain["work_id"] == work_id and domain["state"] == "completed"
                assert native.get("outcome") is None
            finally:
                if parent_backend == BACKEND:
                    (work / "release-steering").touch()
                else:
                    inject(work, terminal())
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))

        parent_url = f"/api/sessions/{sid}"
        child_url = f"/api/sessions/{domain['sub_session_id']}"
        child_session = (await client.get(child_url)).json()
        cards = [row for row in child_session["messages"] if row["type"] == "native_subagent"]
        assert {row["tool_input"]["task_id"] for row in cards} == {"vera-native-child"}
        card = cards[-1]
        detail_url = f"{child_url}/native-details/{card['seq']}"
        details = (await client.get(detail_url)).json()
        private_markers = ("Vera isolated child text", "Vera isolated tool result", "Vera isolated communication")
        assert all(marker in json.dumps(details) for marker in private_markers)
        assert details["child"]["task_id"] == "vera-native-child"
        async with asyncio.timeout(5):
            while (saved := (await client.get(delivery)).json())["execution"]["state"] != "done":
                await asyncio.sleep(.01)
        assert saved["outcome"]["status"] == "success" and saved["request_id"] == native["request_id"]
        content = saved["input"]["content"]
        assert "Vera original root answer" in content and all(marker not in content for marker in private_markers)
        parent_session = (await client.get(parent_url)).json()
        assert all(marker not in json.dumps(parent_session) for marker in private_markers)
        if parent_backend == BACKEND:
            delivered = [frame["prompt"] for frame in _wire(work) if "Vera original root answer" in frame.get("prompt", "")]
        else:
            delivered = [frame for frame in wire_frames(work) if frame.get("method") == "turn/steer"]
        assert len(delivered) == 1
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
        assert verify_main(stored) == CURRENT_VERSION
    async with boot() as (client, _):
        await delegations.delegation_manager.restore()
        assert (await client.get(delivery)).json() == saved
        assert (await client.get(rounds)).json() == [domain]
        assert (await client.get(detail_url)).json() == details
        returned = (await client.get(f"{parent_url}/messages", params={"before_seq": 10000})).json()["messages"]
        assert sum("Vera original root answer" in str(row["content"]) for row in returned) == 1


@pytest.mark.parametrize(("at_cas", "before_reservation"), [(False, False), (True, False), (True, True)])
async def test_antigravity_vera_waits_for_claimed_unsent_steer(
    acp_installation, monkeypatch, at_cas, before_reservation,
):
    boot, db, work, agent_id = acp_installation
    blocked, release, before_cas, continue_cas = (asyncio.Event() for _ in range(4))
    record_input, save_round = db.record_native_input, db.compare_and_set_delegation_state

    async def pause_steer(session_id, request_id, evidence, **kwargs):
        if evidence.kind == "steer" and evidence.state == "not_sent":
            result = None
            if not before_reservation:
                result = await record_input(session_id, request_id, evidence, **kwargs)
            blocked.set()
            await release.wait()
            if not before_reservation:
                return result
        return await record_input(session_id, request_id, evidence, **kwargs)

    async def pause_review(*args, **kwargs):
        if kwargs.get("review_binding"):
            before_cas.set()
            await continue_cas.wait()
        return await save_round(*args, **kwargs)

    monkeypatch.setattr(db, "record_native_input", pause_steer)
    if at_cas:
        monkeypatch.setattr(db, "compare_and_set_delegation_state", pause_review)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        chat = managers[0].get_session(sid)
        await AgentManager(db).create_agent(name="Vera", backend=BACKEND, user_id=chat.user_id)
        await _send(socket, sid, "ticket", "fixture steering reservation")
        prefix = await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        async with _ticket_tools(client, chat) as call:
            assert not (await call("begin_ticket_batch")).isError
            review = None
            request = {"name": "Vera", "purpose": "ticket_review", "request": "Fixture review awaits release"}
            try:
                if at_cas:
                    review = asyncio.create_task(call("ask", **request))
                    await asyncio.wait_for(before_cas.wait(), 5)
                text = "Apply this extra requirement during review"
                await _steer(managers[0], sid, "steer", text)
                await asyncio.wait_for(blocked.wait(), 5)
                row = await db.get_client_submission(sid, "steer")
                assert [proof["state"] for proof in row["native_inputs"]] == ([] if before_reservation else ["not_sent"])
                assert row["receipt"]["disposition"] == "steered" and row["delivery_state"] == "none"
                assert text in chat._run.knowledge_context.trusted_request
                assert not any(frame.get("prompt") == text for frame in _wire(work))
                continue_cas.set()
                result = await review if review is not None else await call("ask", **request)
                assert "Formal review requires an active, confirmed ticket" in str(result.content)
                assert not any(item["state"] == "running" for item in (await client.get(f"/api/sessions/{sid}/delegations")).json())
            finally:
                continue_cas.set()
                release.set()
                (work / "ticket-release-vera").touch()
                await _stop(socket, sid, prefix)
                if review is not None:
                    await review


@pytest.mark.parametrize(("deferred", "supplement"), [(False, True), (True, True), (True, False)])
async def test_antigravity_same_text_limit_keeps_exact_instruction(
    acp_installation, deferred, supplement,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        if supplement:
            await _send(socket, sid, "batch", "fixture ticket supplement batch")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            await managers[0].start_message(sid, "fixture steering ticket-supplement", client_request_id="supplement")
            (work / "release-steering").touch()
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        else:
            await _send(socket, sid, "batch", "fixture steering ticket-supplement")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        chat = managers[0].get_session(sid)
        run = chat._run.backend
        carrier_key = "supplement" if supplement else "batch"
        if not supplement:
            async with _ticket_tools(client, chat) as call:
                assert not (await call("begin_ticket_batch")).isError
        await _commit_acp_proof(db, run, sid, carrier_key, "accepted")
        text = "Finish accepting this ticket only"
        first = await _steer(managers[0], sid, "first", text)
        await _events(socket, lambda frame: frame["type"] == "user_message" and frame.get("content") == text)
        await _commit_acp_proof(db, run, sid, "first", "accepted")
        last = await _steer(managers[0], sid, "last", text)
        await _events(socket, lambda frame: frame["type"] == "user_message" and frame.get("content") == text)
        if not deferred:
            await _commit_acp_proof(db, run, sid, "last", "accepted")
        try:
            async with _ticket_tools(client, chat) as call:
                args = {"input_id": last.request_id} if deferred else {}
                limited = await call("limit_ticket_batch", message=text, **args)
                assert not limited.isError, limited.content
                if deferred:
                    assert limited.structuredContent["pending_confirmation"] is True
                    await _commit_acp_proof(db, run, sid, "last", "accepted")
                else:
                    stale = await call("limit_ticket_batch", message=text, input_id=first.request_id)
                    assert stale.isError and "newer human instruction" in str(stale.content)
                    repeated = await call("limit_ticket_batch", message=text, input_id=last.request_id)
                    assert not repeated.isError and repeated.structuredContent == limited.structuredContent
        finally:
            (work / "ticket-release-steer").touch()
        terminal = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]["content"]
        assert terminal["status"] == "success", terminal
        carrier = await db.get_client_submission(sid, carrier_key)
        field = "finish_ticket_batch_instruction_id" if supplement else "ticket_batch_limit_request_id"
        assert carrier["payload"][field] == last.request_id
        if deferred:
            assert terminal.get("ticket_supplement") == ("adopted" if supplement else None)
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
                verify_main(reader)
                reader.execute(
                    "UPDATE client_submissions SET payload=json_set(payload,'$.ticket_instruction_intent.input_id',?) "
                    "WHERE session_id=? AND client_id=?", (first.request_id, sid, carrier_key),
                )
                with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
                    verify_main(reader)


async def test_antigravity_pending_same_text_limit_binds_only_selected_input(
    acp_installation,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture steering ticket-limit")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        first = await _steer(managers[0], sid, "first", "Finish accepting this ticket only")
        await _events(socket, lambda frame: frame["type"] == "user_message" and frame.get("content") == "Finish accepting this ticket only")
        second = await _steer(managers[0], sid, "second", "Finish accepting this ticket only")
        (work / "ticket-limit-input-id").write_text(second.request_id)
        ambiguous, pending = await _ticket_receipts(work, {"limit_ticket_batch"}, 2)
        assert ambiguous["state"] == "ambiguous_input" and ambiguous["input_ids"] == [first.request_id, second.request_id]
        assert pending["pending_confirmation"] is True and pending["input_id"] == second.request_id
        await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        calls = {frame["mcp"]: frame["accepted"] for frame in _wire(work) if "mcp" in frame}
        assert calls == {"begin before pending steering": True, "begin with pending steering": False,
                         "finish with pending steering": False, "select same text": True, "select exact steer": True,
                         "propose handoff during limit": False}
        assert await db.get_client_submission(sid, "handoff:fixture-next-ticket") is None
        assert await db.ticket_batch_state(sid, pending["original_request_id"]) == "registered"
        assert (await db.get_client_submission(sid, "second"))["delivery_state"] == "unknown"


@pytest.mark.parametrize(("proof", "hidden"), [("accepted", False), ("accepted", True), ("rejected", False)])
async def test_antigravity_handoff_revalidates_exact_steer_before_activation(acp_installation, proof, hidden):
    boot, db, work, agent_id = acp_installation
    (work / "ticket-handoff-success").touch()
    (work / "ticket-handoff-finish-opening").touch()
    (work / "save-group-install").touch()
    if hidden:
        (work / "group-install-case").write_text("probe5c")
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "ticket", "fixture steering ticket-handoff")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        await _steer(managers[0], sid, "amend", "Carry this integration condition to the next ticket")
        registered, = await _ticket_receipts(work, {"handoff"}, 1)
        assert registered["state"] == "registered" and registered["pending_validation"] is True
        assert (await db.get_client_submission(sid, "amend"))["delivery_state"] == "unknown"
        chat = managers[0].get_session(sid)
        await _commit_acp_proof(db, chat._run.backend, sid, "amend", proof)
        (work / "ticket-release-steer").touch()
        terminal = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
        assert terminal["content"]["status"] == "success", terminal
        saved, = (await db.get_client_submission(sid, "amend"))["native_inputs"]
        assert (saved["state"], saved["stop_reason"], saved["write_order"]) == (proof, "end_turn", 1)
        if proof == "accepted":
            opening = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
            assert opening["content"]["status"] == "success"
            assert any("Carry this integration condition to the next ticket" in frame.get("prompt", "")
                       for frame in _wire(work) if "[ticket-handoff fixture-next-ticket]" in frame.get("prompt", ""))
            handoff = await db.get_client_submission(sid, "handoff:fixture-next-ticket")
            member = await db.get_client_submission(sid, "amend")
            expected = [member["request_id"]] if hidden else []
            assert handoff["payload"]["acp_history_unverified"] == expected
            assert member["payload"]["acp_history_installation"]["state"] == ("unknown" if hidden else "confirmed")
            original = await client.get(f"/api/sessions/{sid}/handoff-draft", params={
                "request_id": terminal["request_id"], "attempt_id": terminal["attempt_id"],
            })
            assert original.status_code == 200, original.text
            assert original.json()["acp_history_unverified"] == expected
            for params in ({}, {"request_id": opening["request_id"], "attempt_id": opening["attempt_id"]}):
                latest = await client.get(f"/api/sessions/{sid}/handoff-draft", params=params)
                assert latest.status_code == 200, latest.text
                assert latest.json()["source"]["request_id"] == opening["request_id"]
                assert latest.json()["acp_history_unverified"] == expected
            assert [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame] == [[]]
            if hidden:
                assert chat.claude_session_id != NATIVE_SESSION
                boundary = next(message for message in await db.load_messages(sid)
                                if (message["tool_input"] or {}).get("request_context", {}).get("request_id")
                                == opening["request_id"])
                (work / "group-install-case").write_text("plain")
                rewind = await client.post(f"/api/sessions/{sid}/fork", json={"rewind_to_msg_seq": boundary["seq"]})
                assert rewind.status_code == 201, rewind.text
                assert rewind.json()["acp_history_unverified"] == []
                assert [frame["load_mcp_servers"] for frame in _wire(work) if "load_mcp_servers" in frame] == [[], []]
        else:
            async with asyncio.timeout(5):
                while (row := await db.get_client_submission(sid, "handoff:fixture-next-ticket"))["execution_state"] == "pending":
                    await asyncio.sleep(.01)
            assert row["execution_state"] == "withdrawn"
            assert chat.claude_session_id == NATIVE_SESSION
            assert not any("[ticket-handoff fixture-next-ticket]" in frame.get("prompt", "") for frame in _wire(work))
            assert not any("load_mcp_servers" in frame for frame in _wire(work))


async def test_antigravity_steering_gate_uses_ordinary_dispatch(acp_installation, monkeypatch):
    from server import monitor

    samples = []
    monkeypatch.setattr(monitor, "record", samples.append)
    boot, db, work, agent_id = acp_installation
    (work / "conflicting-mode").touch()
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        session = await client.get(f"/api/sessions/{sid}")
        assert session.json()["can_steer"] is False
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            preview = (await _events(socket, lambda event: event["type"] == "status"
                                     and event.get("input_action") == "configuration_changed"))[-1]
            assert not preview["can_steer"]
            assert preview["input_reason"] == "configuration_changed"
            followup = await managers[0].start_message(sid, "Ordinary followup", client_request_id="followup", steerable=True)
            assert followup.disposition == "accepted"
            queued = (await _events(socket, lambda event: event["type"] == "status" and event.get("input_action") == "queued"))[-1]
            assert not queued["can_steer"] and queued["revision"] == managers[0].dispatch_snapshot(sid)["revision"]
            assert queued["input_reason"] == "earlier_message"
            assert queued["revision"] > preview["revision"]
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]
            (work / "release-steering").touch()
            assert (await _complete(followup)).outcome.status == "success"
        row = await db.get_client_submission(sid, "followup")
        assert row["execution_owner"] == followup.request_id and row["native_inputs"][0]["kind"] == "start"
        attempts = _attempt_metrics(samples)
        assert [event.detail["steering_qualification"] for event in attempts] == ["configuration_changed"] * 2
        assert [(event.detail["steering_reason"], event.detail["steering_failure_stage"])
                for event in attempts] == [("configuration_changed", "negotiation")] * 2


@pytest.mark.parametrize("answer", ["overlapping", "group", "wrong-tail", "text", "empty"])
async def test_acp_delegated_reply_uses_only_the_committed_group_answer(
    acp_installation, answer, monkeypatch,
):
    from server.wiki.registry import registry

    boot, db, work, agent_id = acp_installation
    vault = work / "vault"
    vault.mkdir()
    (work / "ticket-vera-overlap").touch()
    if answer in {"group", "wrong-tail"}:
        (work / "ticket-vera-group-answer").touch()
    if answer in {"text", "empty"}:
        (work / "ticket-vera-rejected-steer").touch()
    if answer == "empty":
        (work / "ticket-vera-empty").touch()
    managers = []
    async with boot(managers.append) as (client, _):
        parent = await _conversation(client, work, agent_id)
        binding = await db.get_session_binding(parent)
        await asyncio.to_thread(registry.configure, binding["user_id"], vault, agent_id)
        response = await client.post(f"/api/sessions/{parent}/delegations", json={
            "agent_name": "Fixture helper", "request": "Fixture review awaits release",
        })
        assert response.status_code == 201, response.text
        child_id = response.json()["sub_session_id"]
        child = managers[0].get_session(child_id)
        assert child is not None
        async with asyncio.timeout(5):
            while not child._steer_open or not (work / "ticket-vera-steer-ready").exists():
                await asyncio.sleep(.01)
        await _steer(managers[0], child_id, "review-steer", "Check the wording")
        if answer == "wrong-tail":
            read_result = db.read_session_result

            async def read_contested(session_id, input_request_id):
                if session_id == child_id:
                    async with db.transaction(write=True) as tx:
                        await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,"
                                         "'$.acp_resume_exit.steer_tail.rpc_id','wrong-tail') "
                                         "WHERE session_id=? AND terminal_request_id=?", (child_id, input_request_id))
                return await read_result(session_id, input_request_id)

            monkeypatch.setattr(db, "read_session_result", read_contested)
        if answer in {"group", "wrong-tail"}:
            await _steer(managers[0], child_id, "review-tail", "Check the conclusion")
        async with asyncio.timeout(10):
            while True:
                review, = (await client.get(f"/api/sessions/{parent}/delegations")).json()
                returned = [row["content"] for row in await db.load_messages(parent) if row["role"] == "user"]
                if review["terminal_disposition"] is not None and returned:
                    break
                await asyncio.sleep(.01)
        assert review["state"] == "completed" and review["terminal_disposition"] == "accepted", review
        reply, = returned
        if answer in {"overlapping", "wrong-tail"}:
            assert reply.startswith("[agent-error:") and "reply_unavailable" in reply
            assert "Final answer." not in reply
            assert "Independent review complete" not in reply and "Session-only review output" not in reply
        else:
            assert reply.startswith("[agent-reply:") and "reply_unavailable" not in reply
            expected = {"group": "Final answer.", "text": "Independent review complete",
                        "empty": "(child session ended without producing any text)"}[answer]
            assert reply.endswith(f"\n{expected}")


async def test_acp_application_build_and_reply_survive_service_restart(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(with_applications=True) as (client, _):
        created = await client.post("/api/applications", json={
            "name": "Fixture app", "description": "fixture build an app", "agent_id": agent_id,
        })
        assert created.status_code == 201, created.text
        app = created.json()
        app_id = app["id"]
        async with asyncio.timeout(10):
            while app["status"] == "building":
                await asyncio.sleep(.02)
                response = await client.get(f"/api/applications/{app_id}")
                assert response.status_code == 200, response.text
                app = response.json()
        assert app["status"] == "ready", app
        build_terminal, = [row for row in await db.load_messages(app["session_id"]) if row["type"] == "result"]
        build_request = build_terminal["tool_input"]["attempt_context"]["request_id"]
        build = await db.read_session_result(app["session_id"], build_request)
        assert build.missing is None and build.attempt_id and build.reply_text() == "Fixture app built"

        headers = {"X-Octopus-App-Token": app_scope_token(app_id)}
        prefix = f"/apps/{app_id}/agent"
        prompt = "fixture answer after progress"
        answer = await client.post(f"{prefix}/ask", json={"message": prompt}, headers=headers)
        assert answer.status_code == 200, answer.text
        body = answer.json()
        conversation = body["conversation_id"]
        request = body["request_id"]
        saved = await db.read_session_result(conversation, request)
        assert saved.missing is None and saved.attempt_id and saved.reply_text() == body["reply"]
        assert body["reply"] == "Saved AGY answer"
        received, = (await db.get_submission_for_request(conversation, request))["native_inputs"]
        assert received["state"] == "accepted" and "turn_id" not in received
        history_replies = [body["reply"]]
        rejected = await client.post(f"{prefix}/chat", headers=headers,
            json={"conversation_id": conversation, "message": "fixture answer refusal"})
        assert rejected.status_code == 200, rejected.text
        frames = [json.loads(line[6:]) for line in rejected.text.splitlines() if line.startswith("data: ")]
        assert frames[-1]["type"] == "error" and "Antigravity prompt ended: refusal" in frames[-1]["message"]
        declined, = [row["content"] for row in await db.load_messages(conversation) if row["type"] == "result"
                     and row["content"].get("native_stop_reason") == "refusal"]
        failed_request = declined["request_id"]
        stream = await client.post(f"{prefix}/chat", headers=headers,
            json={"conversation_id": conversation, "message": "fixture answer after progress"})
        assert stream.status_code == 200, stream.text
        events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
        assert events[-1]["type"] == "done" and events[-1]["reply"] == "Saved AGY answer"
        assert [event["text"] for event in events if event["type"] == "message"] == ["Saved AGY answer"]
        assert any(event["type"] == "progress" and event["text"] == "Checking the file" for event in events)
        history_replies.append(events[-1]["reply"])

        oversized = await client.post(f"{prefix}/chat", headers=headers,
            json={"conversation_id": conversation, "message": "fixture root answer above one MiB"})
        assert oversized.status_code == 200
        large_request = oversized.headers["x-octopus-request-id"]
        assert oversized.headers["x-octopus-conversation-id"] == conversation
        assert "\nevent: done\n" not in oversized.text
        large_reply = "Head\n" + "Q" * (1024 * 1024 + 4096) + "\nTail"
        history_replies.append(large_reply)

    directory = Path(data_dir_for(app["app_dir"]))
    prompts = [row for row in _wire(directory) if row.get("method") == "session/prompt"]
    assert len(prompts) == len(history_replies) + 1
    restarted = Database(str(work.parent / "product.sqlite"))
    await restarted.initialize()
    try:
        async with boot(database=restarted, with_applications=True) as (client, _):
            rebuilt = await restarted.read_session_result(app["session_id"], build_request)
            assert rebuilt.missing is None and rebuilt.attempt_id == build.attempt_id and rebuilt.reply_text() == build.reply_text()
            status = await client.get(f"{prefix}/conversations/{conversation}/requests/{request}", headers=headers)
            assert status.status_code == 200, status.text
            result = status.json()
            assert (result["state"], result["request_id"], result["reply"]) == ("completed", request, body["reply"])
            restored = await restarted.read_session_result(conversation, request)
            assert restored.missing is None and restored.attempt_id == saved.attempt_id
            failed = await client.get(f"{prefix}/conversations/{conversation}/requests/{failed_request}", headers=headers)
            assert failed.status_code == 200, failed.text
            assert failed.json()["state"] == "failed" and failed.json()["outcome"]["native_stop_reason"] == "refusal"
            large = await client.get(f"{prefix}/conversations/{conversation}/requests/{large_request}", headers=headers)
            assert large.status_code == 200
            assert large.json()["reply"] == large_reply
            assert large.json()["outcome"]["recording_integrity"] == "complete"
            history = await client.get(f"{prefix}/conversations/{conversation}", headers=headers)
            assert history.status_code == 200, history.text
            assert [message["text"] for message in history.json()["messages"] if message["role"] == "assistant"] == history_replies
    finally:
        await restarted.close()
    assert [row for row in _wire(directory) if row.get("method") == "session/prompt"] == prompts


@pytest.mark.parametrize("opening", ["success", "confirmed-failure", "text-failure", "unrecorded-opening", "refusal-proof"])
async def test_acp_app_reads_the_same_group_reply_live_and_after_restart(
    acp_installation, monkeypatch, opening,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    proof_fails = opening != "success"
    persist = db.record_native_input

    async def reject_response(session_id, request_id, evidence, **kwargs):
        if opening == "refusal-proof" and evidence.kind == "steer" and evidence.state == "rejected":
            raise ValueError("Fixture could not commit the rejected steer")
        missing = (evidence.kind == "start" if opening == "unrecorded-opening"
                   else evidence.kind == "steer" and evidence.write_order == 1)
        if missing and evidence.stop_reason == "end_turn":
            raise ValueError("Fixture could not commit the selected prompt response")
        return await persist(session_id, request_id, evidence, **kwargs)
    async with boot(managers.append, with_applications=True) as (client, _):
        created = await client.post("/api/applications", json={
            "name": "Fixture group app", "description": "fixture build an app", "agent_id": agent_id,
        })
        assert created.status_code == 201, created.text
        app_id = created.json()["id"]
        prefix = f"/apps/{app_id}/agent"
        headers = {"X-Octopus-App-Token": app_scope_token(app_id)}
        async with asyncio.timeout(10):
            while (app := (await client.get(f"/api/applications/{app_id}")).json())["status"] == "building":
                await asyncio.sleep(.02)
        assert app["status"] == "ready", app
        if proof_fails:
            monkeypatch.setattr(db, "record_native_input", reject_response)
        prompt = {
            "success": "fixture steering group-answer-after-tool",
            "refusal-proof": "fixture steering tail-rejected",
            "confirmed-failure": "fixture steering marked group-answer-proof-failed",
            "text-failure": "fixture steering group-answer-proof-failed",
            "unrecorded-opening": "fixture steering group-answer-unrecorded-opening",
        }[opening]
        async with client.stream("POST", f"{prefix}/chat", headers=headers, json={"message": prompt}) as stream:
            assert stream.status_code == 200
            sid = stream.headers["x-octopus-conversation-id"]
            request_id = stream.headers["x-octopus-request-id"]
            async with asyncio.timeout(5):
                while not managers[0].get_session(sid)._steer_open:
                    await asyncio.sleep(.01)
            correction = await _steer(managers[0], sid, "app-correction", "First correction")
            if opening == "unrecorded-opening":
                async with asyncio.timeout(5):
                    while True:
                        member = await db.get_submission_for_request(sid, correction.request_id)
                        assert member is not None
                        if any(item["state"] == "accepted" for item in member["native_inputs"]):
                            assert member["delivery_state"] == "confirmed"
                            break
                        await asyncio.sleep(.01)
            if opening != "refusal-proof":
                await _steer(managers[0], sid, "app-tail", "Second correction")
            await stream.aread()
        events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
        saved = await db.read_session_result(sid, request_id)
        if opening == "refusal-proof":
            assert not events[-1].get("reply"), events[-1]
            assert not saved.reply_text(), saved
            assert saved.outcome is not None, (events[-1], saved)
            terminal = next(row for row in await db.load_messages(sid) if row["type"] == "result")
            assert terminal["content"]["recording_issues"]["native_input_recording_failed"] >= 1
            assert terminal["content"]["final_answer"] is None
            status = await client.get(f"{prefix}/conversations/{sid}/requests/{request_id}", headers=headers)
            assert not status.json().get("reply")
            return
        if opening == "unrecorded-opening":
            assert saved.missing == "input_unconfirmed"
            assert (await db.read_session_result(sid, correction.request_id)).missing == "input_unconfirmed"
            copied = await client.post(f"/api/sessions/{sid}/duplicate", json={})
            assert copied.status_code == 201, copied.text
            copied_id = copied.json()["id"]
            copied_steer = await db.read_session_result(copied_id, correction.request_id)
            assert copied_steer.missing == "input_unconfirmed"
            async with db.transaction(write=True) as tx:
                await tx.execute(
                    "UPDATE messages SET tool_input=json_set(tool_input,'$.copied_input.native_inputs',json_array()) "
                    "WHERE session_id=? AND role='user' AND json_extract(tool_input,'$.copied_input.request_id')=?",
                    (copied_id, correction.request_id),
                )
            assert (await db.read_session_result(copied_id, correction.request_id)).missing == "input_unconfirmed"
            rows = await db.load_messages(sid)
            terminal = next(row for row in rows if row["type"] == "result")
            assert terminal["content"]["recording_issues"]["native_input_recording_failed"] >= 1
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                assert verify_main(stored) == CURRENT_VERSION
            return
        if proof_fails:
            submission = await db.get_submission_for_request(sid, request_id)
            assert submission["delivery_state"] == ("unknown" if opening == "text-failure" else "confirmed")
            assert saved.missing is None and saved.outcome.status == "failed"
            assert saved.outcome.final_answer is None
            assert (await db.read_session_result(sid, correction.request_id)).missing == "input_unconfirmed"
        else:
            assert events[-1]["type"] == "done" and events[-1]["reply"] == "Final answer."
            assert saved.reply_text() == events[-1]["reply"]

    async with boot(with_applications=True) as (client, _):
        status = await client.get(f"{prefix}/conversations/{sid}/requests/{request_id}", headers=headers)
        history = await client.get(f"{prefix}/conversations/{sid}", headers=headers)
        assert status.is_success and history.is_success
        if proof_fails:
            assert status.json()["state"] == "failed"
            assert status.json()["outcome"]["recording_issues"]["native_input_recording_failed"] >= 1
            assert status.json()["reply"] == ""
            if opening == "text-failure":
                exported = await client.get(f"/api/sessions/{sid}/message-export")
                assert exported.is_success, exported.text
                import_body = {
                    "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                    "messages": exported.json()["messages"],
                }
                imported = await client.post("/api/sessions/import", json=import_body)
                assert imported.status_code == 201, imported.text
                excerpt = [row for row in exported.json()["messages"] if row.get("terminal_request_id") == request_id
                           or (row.get("tool_input") or {}).get("native_steer_group")]
                excerpt_import = await client.post("/api/sessions/import", json={**import_body, "messages": excerpt})
                assert excerpt_import.status_code == 201, excerpt_import.text
                terminal = next(row for row in excerpt if row.get("terminal_request_id") == request_id)
                attempt = terminal["runtime_metadata"]["attempt_id"]
                rpc = terminal["runtime_metadata"]["record"]["source"]["input_group_id"]
                template = json.dumps(excerpt)
                long_history = []
                for index in range(1500):
                    group = json.loads(template.replace(request_id, f"request-{index}")
                                       .replace(attempt, f"attempt-{index}").replace(rpc, f"rpc-{index}"))
                    for row in group:
                        row["seq"] = len(long_history)
                        context = (row.get("tool_input") or {}).get("request_context")
                        if row["role"] == "user" and context is not None:
                            context["request_id"] = f"steer-{row['seq']}"
                        long_history.append(row)
                long_import = await client.post("/api/sessions/import", json={**import_body, "messages": long_history})
                assert long_import.status_code == 201, long_import.text
                long_id = long_import.json()["id"]
                assert len(await db.load_messages(long_id)) == len(long_history)
                account = (await db.get_agent(agent_id))["user_id"]
                fence = (await db.read_message_export(long_id, account, limit=1)).snapshot
                page = await db.read_message_export(long_id, account, snapshot=fence, after_seq=len(long_history) - 4)
                assert [row.seq for row in page.messages] == list(range(len(long_history) - 3, len(long_history)))
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    assert verify_main(stored) == CURRENT_VERSION
                await db.delete_session(long_id)
                linked_user = next(row for row in excerpt if row["role"] == "user")
                linked_user["tool_input"]["native_steer_group"]["input_group_id"] = "another-opening"
                wrong_excerpt = await client.post("/api/sessions/import", json={**import_body, "messages": excerpt})
                assert wrong_excerpt.status_code == 400, wrong_excerpt.text
                bad_rows = exported.json()["messages"]
                bad_terminal = next(row for row in bad_rows if row.get("terminal_request_id") == request_id)
                opening_rpc = bad_terminal["runtime_metadata"]["record"]["source"].pop("input_group_id")
                rejected_import = await client.post("/api/sessions/import", json={**import_body, "messages": bad_rows})
                assert rejected_import.status_code == 400, rejected_import.text
                imported_id = imported.json()["id"]
                for key in ("input_group_id", "connection_generation", None):
                    wrong_rows = exported.json()["messages"]
                    wrong_terminal = next(row for row in wrong_rows if row.get("terminal_request_id") == request_id)
                    if key is None:
                        wrong_terminal.pop("runtime_metadata")
                    else:
                        wrong_terminal["runtime_metadata"]["record"]["source"][key] = "another-" + key
                    wrong_import = await client.post("/api/sessions/import", json={**import_body, "messages": wrong_rows})
                    assert wrong_import.status_code == 400, wrong_import.text
                async with db.transaction(write=True) as tx:
                    original_metadata = await tx.fetch_one(
                        "SELECT runtime_metadata FROM messages WHERE session_id=? AND terminal_request_id=?",
                        (imported_id, request_id),
                    )
                    assert original_metadata is not None
                    await tx.execute("UPDATE messages SET runtime_metadata=NULL WHERE session_id=? AND terminal_request_id=?",
                                     (imported_id, request_id))
                assert (await db.read_session_result(imported_id, request_id)).missing == "answer_reference_invalid"
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    with pytest.raises(RuntimeError, match="invalid ACP group"):
                        verify_main(stored)
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET runtime_metadata=? WHERE session_id=? AND terminal_request_id=?",
                                     (original_metadata[0], imported_id, request_id))
                for key in ("input_group_id", "connection_generation"):
                    async with db.transaction(write=True) as tx:
                        await tx.execute(
                            "UPDATE messages SET runtime_metadata=json_set(runtime_metadata,?,?) "
                            "WHERE session_id=? AND terminal_request_id=?",
                            ("$.record.source." + key, "another-" + key, imported_id, request_id),
                        )
                    assert (await db.read_session_result(imported_id, request_id)).missing == "input_unconfirmed"
                    with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                        with pytest.raises(RuntimeError, match="invalid ACP group opening"):
                            verify_main(stored)
                    async with db.transaction(write=True) as tx:
                        await tx.execute("UPDATE messages SET runtime_metadata=? WHERE session_id=? AND terminal_request_id=?",
                                         (original_metadata[0], imported_id, request_id))
                async with db.transaction(write=True) as tx:
                    await tx.execute(
                        "UPDATE messages SET runtime_metadata=json_remove(runtime_metadata,'$.record.source.input_group_id') "
                        "WHERE session_id=? AND terminal_request_id=?", (imported_id, request_id),
                    )
                assert (await db.read_session_result(imported_id, request_id)).missing == "answer_reference_invalid"
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    with pytest.raises(RuntimeError, match="invalid ACP group"):
                        verify_main(stored)
                async with db.transaction(write=True) as tx:
                    await tx.execute(
                        "UPDATE messages SET runtime_metadata=json_set(runtime_metadata,'$.record.source.input_group_id',?) "
                        "WHERE session_id=? AND terminal_request_id=?", (opening_rpc, imported_id, request_id),
                    )
                copied = await client.post(f"/api/sessions/{sid}/duplicate", json={})
                assert copied.status_code == 201, copied.text
                copied_id = copied.json()["id"]
                for new_session in (copied_id, imported_id):
                    restored = await db.read_session_result(new_session, request_id)
                    assert restored.missing is None and restored.outcome.status == "failed"
                retained = await client.get(f"/api/sessions/{imported_id}/message-export")
                assert retained.is_success, retained.text
                second_member = [row["tool_input"]["native_steer_group"]["input_id"]
                                 for row in retained.json()["messages"]
                                 if (row.get("tool_input") or {}).get("native_steer_group")][1]
                for alias in (None, second_member, request_id):
                    rows = retained.json()["messages"]
                    first_link = next(row["tool_input"]["native_steer_group"] for row in rows
                                      if (row.get("tool_input") or {}).get("native_steer_group"))
                    first_link["input_id"] = alias
                    rejected = await client.post("/api/sessions/import", json={**import_body, "messages": rows})
                    assert rejected.status_code == 400, rejected.text
                for affected in (sid, copied_id, imported_id):
                    fence = (await db.read_message_export(affected, account, limit=1)).snapshot
                    async with db.transaction(write=False) as tx:
                        corrections = await tx.fetch_all(
                            "SELECT seq,tool_input FROM messages WHERE session_id=? AND role='user' "
                            "AND json_type(tool_input,'$.native_steer_group')='object' ORDER BY seq", (affected,),
                        )
                    assert len(corrections) == 2
                    second_link = json.loads(corrections[1][1])
                    if affected == imported_id:
                        second_input = second_link["native_steer_group"]["input_id"]
                    else:
                        second_input = second_link["request_context"]["request_id"]
                    member_field = ("native_steer_group", "input_id")
                    request_field = ("request_context", "request_id")
                    aliases = [(member_field, None)]
                    field = member_field if affected == imported_id else request_field
                    aliases.extend((field, alias) for alias in (second_input, request_id))
                    if affected == copied_id:
                        aliases.extend((
                            (request_field, "unrelated-correction"),
                            (("copied_input", "request_id"), request_id),
                        ))
                    for (section, field_name), alias in aliases:
                        fields = json.loads(corrections[0][1])
                        fields[section][field_name] = alias
                        async with db.transaction(write=True) as tx:
                            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                             (json.dumps(fields), affected, corrections[0][0]))
                        failed = await db.read_session_result(affected, request_id)
                        assert failed.outcome is not None and failed.outcome.status == "failed"
                        assert failed.missing == "answer_reference_invalid" and failed.reply_text() == ""
                        with pytest.raises(RuntimeRecordError, match="answer_reference_invalid"):
                            await db.read_message_export(affected, account, snapshot=fence, after_seq=terminal["seq"] - 1)
                        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                            with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
                                verify_main(stored)
                        async with db.transaction(write=True) as tx:
                            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                             (corrections[0][1], affected, corrections[0][0]))
                    if affected == copied_id:
                        claim_fields = (request_field, ("copied_input", "request_id"), member_field)
                        claim_cases = list(product((member_field, request_field), ("missing", "linked")))
                        claim_cases.extend(product(claim_fields, ("empty", "receipt")))
                        for (section, field_name), association in claim_cases:
                            fields = json.loads(corrections[1][1])
                            fields[section][field_name] = request_id
                            if association != "linked":
                                fields["native_steer_group"].pop("request_id")
                                fields["native_steer_group"].pop("attempt_id")
                            if association in ("missing", "linked"):
                                fields.pop("copied_input")
                            if association == "empty":
                                fields["copied_input"]["native_inputs"] = []
                            member_confirmed = association in ("linked", "receipt")
                            missing, verify_error = "answer_reference_invalid", "invalid ACP group answer opening or member"
                            if not member_confirmed:
                                missing, verify_error = "input_unconfirmed", "invalid ACP group opening"
                            async with db.transaction(write=True) as tx:
                                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                                 (json.dumps(fields), affected, corrections[1][0]))
                            result = await db.read_session_result(affected, request_id)
                            if member_confirmed:
                                assert result.outcome is not None and result.outcome.status == "failed"
                            else:
                                assert result.outcome is None
                            assert result.missing == missing and result.reply_text() == ""
                            with pytest.raises(RuntimeRecordError, match=missing):
                                await db.read_message_export(affected, account, snapshot=fence, after_seq=terminal["seq"] - 1)
                            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                                with pytest.raises(RuntimeError, match=verify_error):
                                    verify_main(stored)
                        async with db.transaction(write=True) as tx:
                            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                             (corrections[1][1], affected, corrections[1][0]))
                        async with db.transaction(write=True) as tx:
                            copied_opening = await tx.fetch_one(
                                "SELECT tool_input FROM messages WHERE session_id=? AND role='user' "
                                "AND json_extract(tool_input,'$.copied_input.request_id')=?", (affected, request_id),
                            )
                            assert copied_opening is not None
                            opening_fields = json.loads(copied_opening[0])
                            fields = json.loads(corrections[0][1])
                            fields["request_context"] = opening_fields["request_context"]
                            fields["copied_input"] = opening_fields["copied_input"]
                            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                             (json.dumps(fields), affected, corrections[0][0]))
                        ambiguous = await db.read_session_result(affected, request_id)
                        assert ambiguous.outcome is None and ambiguous.missing == "input_unconfirmed"
                        with pytest.raises(RuntimeRecordError, match="input_unconfirmed"):
                            await db.read_message_export(affected, account, snapshot=fence, after_seq=terminal["seq"] - 1)
                        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                            with pytest.raises(RuntimeError, match="invalid ACP group opening"):
                                verify_main(stored)
                        async with db.transaction(write=True) as tx:
                            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                             (corrections[0][1], affected, corrections[0][0]))
                async with db.transaction(write=True) as tx:
                    query = ("UPDATE messages SET tool_input=json_set(tool_input,'$.copied_input.source_session_id',?) "
                             "WHERE session_id=? AND role='user' AND json_extract(tool_input,'$.copied_input.request_id')=?")
                    await tx.execute(query, ("unrelated-session", copied_id, request_id))
                assert (await db.read_session_result(copied_id, request_id)).missing == "input_unconfirmed"
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    with pytest.raises(RuntimeError, match="invalid ACP group opening"):
                        verify_main(stored)
                async with db.transaction(write=True) as tx:
                    await tx.execute(query, (sid, copied_id, request_id))
                    original_inputs = await tx.fetch_one(
                        "SELECT native_inputs FROM client_submissions WHERE session_id=? AND request_id=?",
                        (sid, request_id),
                    )
                    copied_inputs = await tx.fetch_one(
                        "SELECT seq,tool_input FROM messages WHERE session_id=? AND role='user' "
                        "AND json_extract(tool_input,'$.copied_input.request_id')=?", (copied_id, request_id),
                    )
                    assert original_inputs is not None and copied_inputs is not None
                    await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].kind','invalid') "
                                     "WHERE session_id=? AND request_id=?", (sid, request_id))
                    await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.copied_input.native_inputs[0].kind','invalid') "
                                     "WHERE session_id=? AND seq=?", (copied_id, copied_inputs[0]))
                for affected in (sid, copied_id):
                    unproved = await db.read_session_result(affected, request_id)
                    assert unproved.missing == "input_unconfirmed" and unproved.outcome is None
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    with pytest.raises(RuntimeError, match="invalid current native input evidence"):
                        verify_main(stored)
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE client_submissions SET native_inputs=? WHERE session_id=? AND request_id=?",
                                     (original_inputs[0], sid, request_id))
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    with pytest.raises(RuntimeError, match="invalid ACP group opening"):
                        verify_main(stored)
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                     (copied_inputs[1], copied_id, copied_inputs[0]))
                    await tx.execute(
                        "UPDATE messages SET content=json_remove(content,'$.operation') "
                        "WHERE session_id=? AND terminal_request_id=?", (sid, request_id),
                    )
                assert (await db.read_session_result(sid, request_id)).outcome.status == "failed"
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    assert verify_main(stored) == CURRENT_VERSION
                async with db.transaction(write=True) as tx:
                    await tx.execute(
                        "UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].rpc_id','wrong-opening') "
                        "WHERE session_id=? AND request_id=?", (sid, request_id),
                    )
                assert (await db.read_session_result(sid, request_id)).missing == "input_unconfirmed"
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    with pytest.raises(RuntimeError, match="invalid ACP group opening"):
                        verify_main(stored)
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE client_submissions SET native_inputs=? WHERE session_id=? AND request_id=?",
                                     (original_inputs[0], sid, request_id))
                async with httpx.AsyncClient(base_url=client.base_url, headers=client.headers) as cleanup_client:
                    deleted = await cleanup_client.delete(f"/api/sessions/{sid}")
                assert deleted.status_code == 204, deleted.text
                assert (await db.read_session_result(sid, request_id)).missing == "session_missing"
                assert (await db.read_session_result(copied_id, request_id)).outcome.status == "failed"
                with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                    assert verify_main(stored) == CURRENT_VERSION
            return
        assert status.json()["reply"] == "Final answer."
        assert status.json()["outcome"]["final_answer"]["message_seqs"] == list(saved.message_seqs)
        assert [row for row in history.json()["messages"] if row["role"] == "assistant"] == [
            {"role": "assistant", "seq": saved.message_seqs[0], "text": "Final answer."},
        ]
        for path, condition in (
            ("$.native_steer_group.input_group_id", "role='user' AND json_type(tool_input,'$.native_steer_group')='object'"),
            ("$.acp_resume_exit.steer_tail.rpc_id", "type='result'"),
        ):
            async with db.transaction(write=True) as tx:
                seq, fields = await tx.fetch_one(
                    f"SELECT seq,tool_input FROM messages WHERE session_id=? AND {condition} ORDER BY seq LIMIT 1", (sid,),
                )
                await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,?,'wrong') WHERE session_id=? AND seq=?",
                                 (path, sid, seq))
            history = await client.get(f"{prefix}/conversations/{sid}", headers=headers)
            assert history.status_code == 200 and history.json()["messages"], history.text
            assert all(row["role"] != "assistant" for row in history.json()["messages"])
            status = await client.get(f"{prefix}/conversations/{sid}/requests/{request_id}", headers=headers)
            assert status.status_code == 409 and "answer_reference_invalid" in status.text
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (fields, sid, seq))
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].rpc_id','wrong-opening') "
                "WHERE session_id=? AND request_id=?", (sid, request_id),
            )
        history = await client.get(f"{prefix}/conversations/{sid}", headers=headers)
        assert history.status_code == 409 and "input_unconfirmed" in history.text


async def test_acp_wrapped_delegation_response_uses_committed_http_receipt(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "delegate", "fixture delegation")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        use, = [event for event in frames if event["type"] == "tool_use"]
        result, = [event for event in frames if event["type"] == "tool_result"]
        assert use["tool"] == "mcp__ask_agent__ask"
        receipt = result["runtime_metadata"]["receipt"]
        late, = [event for event in frames if event["type"] == "tool_patch" and event["seq"] > result["seq"]]
        assert late["runtime_metadata"]["tool_call_id"] == result["runtime_metadata"]["tool_call_id"]
        assert late["runtime_metadata"]["receipt"] is None
        assert late["content"] == {"mode": "update", "content": []}
        route = await client.get(f"/api/sessions/{sid}/delegations")
        assert route.status_code == 200, route.text
        saved, = route.json()
        assert receipt["delegation_id"] == saved["delegation_id"] and receipt["work_id"] == saved["work_id"]
        child, = await db.load_delegation_states()
        assert child["parent_session_id"] == sid


async def test_native_task_observations_do_not_create_framework_work(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "native-task", "fixture native task")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        assert {event["name"] for event in frames if event["type"] == "subagent"} == {
            "Antigravity sub-agent", "Antigravity native command",
        }
        helper = next(event for event in frames if event["type"] == "tool_use" and event["tool"] == "run_subagent")
        assert helper["input"]["_acp"]["locations"] == [{"path": "/worktree/demo"}]
        assert helper["input"]["_acp"]["kind"] == "execute"
        assert any(event["type"] == "tool_patch" and event["content"].get("raw_output") == "Helper launched" for event in frames)
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == "Native observations only"
        saved = await db.load_messages(sid)
        helper_cards = [row for row in saved if row["type"] == "native_subagent"
                        and row["tool_input"]["name"] == "Antigravity sub-agent"]
        assert helper_cards
        assert helper_cards[-1]["tool_input"]["status"] == "unknown"
        response = await client.get(f"/api/sessions/{sid}/native-details/{helper_cards[0]['seq']}")
        assert response.status_code == 404
        helper_frame = next(event for event in frames if event["type"] == "subagent"
                            and event["name"] == "Antigravity sub-agent")
        assert helper_frame.get("acp_subagent_invocation") is True
        snapshot = await client.get(f"/api/sessions/{sid}", params={"view": "browser"})
        assert snapshot.status_code == 200, snapshot.text
        live_helper, = [run for run in snapshot.json()["subagents"] if run["card_id"] == helper_frame["card_id"]]
        assert live_helper["runtime_metadata"] == helper_frame["runtime_metadata"]
        assert live_helper["tool_call_id"] == helper["runtime_metadata"]["tool_call_id"]
        for name, expected in (("Antigravity sub-agent", True), ("Antigravity native command", None)):
            card = next(row for row in reversed(saved) if row["type"] == "native_subagent"
                        and row["tool_input"]["name"] == name)
            assert "acp_subagent_invocation" not in card["tool_input"]
            page = await client.get(f"/api/sessions/{sid}/messages", params={
                "before_seq": card["seq"] + 1, "limit": 1, "view": "browser",
            })
            assert page.status_code == 200, page.text
            rendered, = page.json()["messages"]
            assert rendered["seq"] == card["seq"]
            assert rendered.get("acp_subagent_invocation") is expected
            assert not rendered.get("tool_context")
        async with db.transaction(write=False) as tx:
            assert [row[0] for row in await tx.fetch_all("SELECT id FROM sessions")] == [sid]
        assert await db.list_bg_tasks_for_session(sid) == []
