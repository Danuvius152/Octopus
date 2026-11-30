"""Antigravity through real REST, WS, SQLite, ACP pipes and MCP dispatch."""

import asyncio
import hashlib
import json
import logging
import sqlite3
import subprocess
import sys
import time
import zipfile
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from websockets.asyncio.client import connect

from server import fork_helpers
from server.agent_manager import AgentManager
from server.bg_tasks import BgTaskManager
from server.config import settings
from server.database import Database
from server.db.base import DatabaseBusy
from server.db.schema import CURRENT_VERSION
from server.db.transaction import Transaction
from server.delegations import DelegationManager
from server.deps import get_session_manager, set_user_manager
from server.harness import HarnessOneshotError, OneShotContext, RunConfig, get_harness
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.events import HarnessDeadlineExceeded
from server.harness.model_settings import model_settings_for
from server.harness.profile import PARSER_TEXT
from server.harness.run import HarnessRun
from server.mcp_identity import (
    current_scope,
    mint,
    register_run,
    revoke_run,
    scope_is_live,
)
from server.portability import export_account, import_account
from server.process_groups import group_exists
from server.research.manager import ResearchManager
from server.routers import (
    agents,
    backends,
    bg_tasks,
    delegations,
    files,
    questions,
    research,
    sessions,
    ws,
)
from server.service_installation import configure_service
from server.sessions import SessionManager
from server.sessions.fork_directory import fork_copy_root
from server.storage_verification import verify_main, verify_storage
from server.submission_models import AcpNativeInputEvidence
from server.users import UserManager
from tests._fixtures.jsonl_frames import read_frames
from tests.accounts import create_account
from tests.callback_api import start_callback_api
from tests.installation_settings import installation_settings

BACKEND = "antigravity-cli"
NATIVE_SESSION = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
async def acp_installation(tmp_path, monkeypatch, request):
    fixture = Path(__file__).with_name("_fixtures") / "fake_agy.py"
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\n" + fixture.read_text())
    binary.chmod(0o700)
    monkeypatch.setattr(settings, "antigravity_cli_binary", str(binary))
    work = tmp_path / "work"
    work.mkdir()
    if getattr(request, "param", None) == "portable":
        config, _ = installation_settings(tmp_path)
        config.db_path = str(tmp_path / "product.sqlite")
        config.antigravity_cli_binary = str(binary)
        for key, value in config.model_dump().items():
            monkeypatch.setattr(settings, key, value)
    db = Database(str(tmp_path / "product.sqlite"))
    await db.initialize()
    account, token = await create_account(db, extra_roots=[work])
    agent = await db.get_system_agent(user_id=account["id"])
    await db.update_agent(agent["id"], backend=BACKEND)
    await AgentManager(db).create_agent(name="Fixture helper", backend=BACKEND, user_id=account["id"])
    @asynccontextmanager
    async def boot(observe_manager=None, *, database=db):
        monkeypatch.setattr(agents, "_manager", AgentManager(database))
        set_user_manager(UserManager(database))
        manager = SessionManager()
        await manager.initialize(database)
        if observe_manager is not None:
            observe_manager(manager)
        background = BgTaskManager()
        background.bind(database, manager.deliver_bg_result, manager._broadcast, session_mgr=manager)
        await background.start()
        research_manager = ResearchManager()
        research_manager.bind(manager, database)
        delegated = DelegationManager()
        delegated.bind(manager, database)
        monkeypatch.setattr(bg_tasks, "bg_task_manager", background)
        monkeypatch.setattr(research, "research_manager", research_manager)
        monkeypatch.setattr(delegations, "delegation_manager", delegated)
        api = await start_callback_api(
            sessions.router, ws.router, bg_tasks.router, research.router, questions.router, delegations.router,
            backends.router, agents.router, files.router, websocket=True,
            overrides={get_session_manager: lambda: manager},
            readiness_token=mint("readiness", user_id=account["id"]),
        )
        monkeypatch.setattr(settings, "port", api.port)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{api.port}",
                                         headers={"Authorization": f"Bearer {token}"}) as client:
                yield client, f"ws://127.0.0.1:{api.port}/ws?token={quote(token)}"
        finally:
            await background.shutdown()
            await manager.drain_turns()
            await delegated.confirm_recording()
            delegated.shutdown()
            await manager.close_session_owners()
            await api.stop()

    try:
        yield boot, db, work, agent["id"]
    finally:
        await db.close()


async def _conversation(client, path, agent_id, **fields):
    response = await client.post("/api/sessions", json={
        "working_dir": str(path), "agent_id": agent_id, "backend": BACKEND, **fields,
    })
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _send(socket, session, request, prompt):
    await socket.send(json.dumps({"type": "send_message", "session_id": session, "client_request_id": request,
                                  "content": prompt, "expected_backend": BACKEND}))


async def _events(socket, done):
    frames = []
    async with asyncio.timeout(10):
        while True:
            event = json.loads(await socket.recv())
            frames.append(event)
            if done(event):
                return frames


async def _turn(address, session, request, prompt):
    async with connect(address) as socket:
        await _send(socket, session, request, prompt)
        return await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))


async def _stop(socket, session, prefix):
    start = next(event for event in prefix if event["type"] == "attempt_started")
    dispatch = next(event["dispatch_state"] for event in prefix if event["type"] == "dispatch_state")
    await socket.send(json.dumps({"type": "interrupt", "client_command_id": "stop", "session_id": session,
                                  "request_id": start["request_id"], "attempt_id": start["attempt_id"],
                                  "generation": dispatch["generation"]}))


def _wire(work):
    return read_frames(work / "agy-wire.jsonl")


async def _ticket_receipts(work, tools, count):
    async with asyncio.timeout(10):
        while True:
            receipts = [frame["ticket_receipt"] for frame in _wire(work) if frame.get("ticket_tool") in tools]
            if len(receipts) >= count:
                return receipts
            await asyncio.sleep(.01)


async def _queue_ticket_supplement(socket, work, sid, prompt):
    await _send(socket, sid, "batch", "fixture ticket supplement batch")
    await _events(socket, lambda frame: frame["type"] == "assistant_delta")
    await _send(socket, sid, "supplement", prompt)
    await _events(socket, lambda frame: frame["type"] == "queued")
    (work / "release-steering").touch()
    await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))


@pytest.mark.parametrize("new_instruction", [False, True])
async def test_antigravity_handoff_registers_before_ack_and_human_control_withdraws_it(acp_installation, new_instruction):
    boot, db, work, agent_id = acp_installation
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
            if new_instruction:
                await _send(socket, sid, "new-instruction", "Reconsider this ticket before handing it off")
                await _events(socket, lambda frame: frame["type"] == "queued" and frame.get("request_id") != intent["request_id"])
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
    assert verify_storage(source_config)["main_format_version"] == CURRENT_VERSION == 16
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
    assert verify_storage(restored_config)["main_format_version"] == 16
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
        assert verify_main(reader) == 16
        saved_agent = reader.execute("SELECT backend, credential_id, model, reasoning_effort FROM agents WHERE id=?",
                                     (agent_id,)).fetchone()
        assert saved_agent == (BACKEND, None, "fixture-next", "high")
        assert all(not reader.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall() for table in chat_tables)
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
        with pytest.raises(ValueError, match=f"Archive contains excluded {table} rows"):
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


@pytest.mark.parametrize(("copy_result", "assignment", "carrier"), [
    pytest.param(False, "content=json_set(content,'$.request_id','different-id')", False, id="original-request"),
    pytest.param(False, "tool_input=json_set(tool_input,'$.attempt_context.attempt_id','different-id')", False, id="original-attempt"),
    pytest.param(False, "content=json_remove(content,'$.kind')", False, id="original-kind"),
    pytest.param(False, "content=json_set(content,'$.operation','compact')", False, id="original-operation"),
    pytest.param(False, "type='text'", False, id="original-type"),
    pytest.param(False, "tool_input=json_set(tool_input,'$.ticket_supplement_receipt',"
                        "printf('%s',tool_input -> '$.ticket_supplement_receipt'))", False, id="original-stringified-receipt"),
    pytest.param(True, "tool_input=json_set(tool_input,'$.attempt_context.attempt_id','different-id')", False, id="fork-attempt"),
    pytest.param(True, "tool_input=json_set(tool_input,'$.ticket_supplement_receipt',"
                       "printf('%s',tool_input -> '$.ticket_supplement_receipt'))", False, id="fork-stringified-receipt"),
    pytest.param(True, "tool_input=json_remove(tool_input,'$.copied_input.native_inputs[0].transport')", True, id="fork-transport"),
    pytest.param(True, "tool_input=json_remove(tool_input,'$.copied_input.native_inputs[0].kind')", True, id="fork-kind"),
    pytest.param(True, "terminal_request_id=NULL", False, id="fork-terminal-key"),
    pytest.param(True, "type='text'", False, id="fork-type"),
    pytest.param(True, "content=json_remove(content,'$.kind')", False, id="fork-outcome-kind"),
])
async def test_antigravity_ticket_result_verifies_the_stored_identity(acp_installation, copy_result, assignment, carrier):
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
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            verify_main(reader)
            target = "json_extract(tool_input, '$.copied_input.request_id')" if carrier else "terminal_request_id"
            updated = reader.execute(
                f"UPDATE messages SET {assignment} WHERE session_id=? AND {target}=?", (sid, terminal["request_id"]),
            )
            assert updated.rowcount == 1
            with pytest.raises(RuntimeError, match="invalid ACP ticket collaboration evidence"):
                verify_main(reader)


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


@pytest.mark.parametrize("opening_success", [False, True])
async def test_antigravity_vera_starts_on_domain_receipt_and_return_requires_success(acp_installation, opening_success):
    boot, db, work, agent_id = acp_installation
    for marker in ("ticket-handoff-success", "ticket-review", "ticket-handoff-finish-opening"):
        (work / marker).touch()
    if not opening_success:
        (work / "ticket-opening-outcome").write_text("reject")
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
        if opening_success:
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal") and frame["session_id"] == sid)
        returned = [message for message in await db.load_messages(sid)
                    if (message.get("tool_input") or {}).get("request_context", {}).get("source") == "delegation"]
        assert bool(returned) == opening_success
        assert sum(frame.get("method") == "session/prompt" for frame in _wire(work)) == (4 if opening_success else 3)


@pytest.mark.parametrize("after_commit", [False, True])
async def test_antigravity_ticket_settlement_commit_survives_restart_without_replay(acp_installation, monkeypatch, after_commit):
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
                    with pytest.raises(ValueError, match="terminal record conflict"):
                        await original_terminal(**(fields | {binding: "different-binding"}))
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


async def _rewind_at_latest_user(client, db, parent):
    user = [row for row in await db.load_messages(parent) if row["role"] == "user"][-1]
    fork = await client.post(f"/api/sessions/{parent}/fork", json={
        "rewind_to_msg_seq": user["seq"], "revert_files": False,
    })
    assert fork.status_code == 201, fork.text
    return fork.json()["id"]


@pytest.mark.parametrize("scenario", [
    "rpc-error", "success", "truncated", "adjacent-user", "prewrite", "missing-id", "wrong-id", "invalid-boundary",
    "invalid-after-boundary",
])
async def test_antigravity_rewind_requires_opening_installation(acp_installation, scenario):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        parent = await _conversation(client, work, agent_id)
        assert (await _turn(address, parent, "original", "Retained question"))[-1]["content"]["status"] == "success"
        assert (await _turn(address, parent, "old", "Question to replace"))[-1]["content"]["status"] == "success"
        child = await _rewind_at_latest_user(client, db, parent)
        if scenario == "rpc-error":
            (work / "refuse-load").touch()
        elif scenario != "success":
            (work / "replay-scenario").write_text(scenario)
        events = await _turn(address, child, "opening", "Replacement question")
        outcome = events[-1]["content"]
        detail = (await client.get(f"/api/sessions/{child}")).json()
        assert detail["claude_session_id"] == NATIVE_SESSION
        row, = await db.load_sessions(session_id=child)
        assert row["fork_needs_replay"] == (scenario != "success")
        assert not any("Fixture replay must stay private" in str(event) or "historical-tool" in str(event)
                       for event in events + await db.load_messages(child))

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
            assert (await _turn(address, child, "continuation", "Continue normally"))[-1]["content"]["status"] == "success"
    frames = _wire(work)
    assert sum(frame.get("method") == "session/load" for frame in frames) == 1
    prompts = [frame["prompt"] for frame in frames if "prompt" in frame]
    assert sum("Replacement question" in prompt for prompt in prompts) == 1
    assert any("Retained question" in prompt and "Replacement question" in prompt for prompt in prompts)
    assert "Do not send this" not in prompts


@pytest.mark.parametrize("closure", ["stop", "revocation", "deadline"])
async def test_antigravity_replay_load_rechecks_authority_after_waiting_for_writer(acp_installation, monkeypatch, closure):
    boot, db, work, agent_id = acp_installation
    managers = []
    load_ready, take_lock, entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    write, authorize = HarnessRun.write_authorized_control, db.require_run_authority
    authorized = True
    run = None

    async def observe_load(owner, data, **kwargs):
        nonlocal run
        if json.loads(data)["method"] == "session/load":
            run = owner
            load_ready.set()
            await take_lock.wait()
            entered.set()
        await write(owner, data, **kwargs)

    async def require_authority(*args):
        await authorize(*args)
        if not authorized:
            raise PermissionError("Fixture revoked original authority")

    monkeypatch.setattr(HarnessRun, "write_authorized_control", observe_load)
    monkeypatch.setattr(db, "require_run_authority", require_authority)
    async with boot(managers.append) as (client, address):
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


async def test_antigravity_stop_retires_a_written_load_without_its_response(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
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
            await _stop(socket, child, prefix)
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == "interrupted"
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
    async with boot(managers.append) as (client, address):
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
    write = HarnessRun.write_authorized_control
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

    async def hold_load(run, data, **kwargs):
        if json.loads(data)["method"] == "session/load":
            load_entered.set()
            await release_load.wait()
        await write(run, data, **kwargs)

    monkeypatch.setattr(db, "require_run_authority", hold_tool)
    monkeypatch.setattr(HarnessRun, "write_authorized_control", hold_load)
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
    async with boot() as (client, address):
        parent = await _conversation(client, work, agent_id)
        history = "界" * 1900
        assert (await _turn(address, parent, "first", history))[-1]["content"]["status"] == "success"
        before = await db.load_sessions(include_archived=True)
        root = fork_copy_root(before[0]["user_id"])
        directories = set(root.glob("*"))
        wire = _wire(work)
        if method == "session/new":
            await db.update_agent(agent_id, system_prompt="界" * 4500)
        monkeypatch.setattr("server.harness.antigravity_acp.FRAME_LIMIT", 9200)
        rejected = await client.post(f"/api/sessions/{parent}/duplicate", json={})
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["detail"]["reason"] == "replay_capacity_exceeded"
        assert method in rejected.json()["detail"]["message"]
        assert await db.load_sessions(include_archived=True) == before
        assert set(root.glob("*")) == directories
        assert _wire(work) == wire


async def test_antigravity_full_copy_installs_retained_history_in_independent_directory(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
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


async def test_antigravity_rewind_uses_only_unique_completed_structured_file_effects(acp_installation):
    boot, db, work, agent_id = acp_installation
    strong = work / "strong.txt"
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    (work / ".git/info/exclude").write_text("agy-wire.jsonl\n")
    strong.write_text("before\n")
    subprocess.run(["git", "add", "strong.txt"], cwd=work, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "-qm", "Baseline"], cwd=work, check=True)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        result = await _turn(address, sid, "edit", "fixture rewind files")
        assert result[-1]["content"]["status"] == "success", result
        assert strong.read_text() == "after\n"
        user = next(message for message in await db.load_messages(sid) if message["role"] == "user")
        endpoint = f"/api/sessions/{sid}"
        preview = await client.get(endpoint + "/fork-preview", params={"rewind_to_msg_seq": user["seq"]})
        assert preview.status_code == 200, preview.text
        summary = preview.json()["side_effect_summary"]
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
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "fixture unfinished edit with long ID" if long_id else "fixture unfinished edit"
        events = await _turn(address, sid, "edit", prompt)
        assert events[-1]["content"]["status"] == "success", events
        tool_event = "browser_unavailable" if long_id else "tool_use"
        assert sum(event["type"] == tool_event for event in events) == 1
        assert not any(event["type"] in ("tool_progress", "tool_result") for event in events)
        rows = await db.load_messages(sid)
        start, = [message for message in rows if message["type"] == "tool_use"]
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


async def test_antigravity_keeps_compact_and_context_disabled_with_native_history(acp_installation):
    boot, _, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/sessions/{sid}/submissions"
        async with connect(address) as socket:
            await _send(socket, sid, "seed-context", "fixture context usage")
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert events[-1]["content"]["operation"] == "message"
            assert events[-1]["content"]["status"] == "success"
            assert any(event.get("content") == "Ordinary model reply" for event in events)
            assert not any((event.get("context_state") or {}).get("sample") for event in events)
            detail = (await client.get(f"/api/sessions/{sid}")).json()
            assert detail["claude_session_id"] == NATIVE_SESSION
            assert detail["can_compact"] is False and detail["compact_unavailable_reason"]
            assert detail["can_observe_context"] is False and detail["context_state"] is None

            operation = {"expected_backend": BACKEND, "operation": {"kind": "compact"}}
            http = await client.post(endpoint, json={**operation, "client_request_id": "compact-http"})
            assert http.status_code == 200, http.text
            await socket.send(json.dumps({"type": "send_message", "session_id": sid,
                                          "client_request_id": "compact-ws", **operation}))
            frames = await _events(socket, lambda event: event["type"] == "submission"
                                   and event.get("client_request_id") == "compact-ws")
            for refusal in (http.json(), frames[-1]):
                assert refusal["accepted"] is False and refusal["code"] == "compact_unavailable"
            for request in ("compact-http", "compact-ws"):
                assert (await client.get(f"{endpoint}/{request}")).status_code == 404
    wire = _wire(work)
    assert [frame["prompt"] for frame in wire if "prompt" in frame] == ["fixture context usage"]
    assert not any(frame.get("method") in {"session/resume", "session/compact"} for frame in wire)


async def test_antigravity_rejects_text_parsers_without_spawning(acp_installation, tmp_path, monkeypatch):
    boot, _, work, agent_id = acp_installation
    binary = Path(settings.antigravity_cli_binary)
    other_build = tmp_path / "other-agy"
    other_build.write_text(binary.read_text() + "\n# A different build with the same CLI flags.\n")
    other_build.chmod(0o700)
    submitted = []
    spawn = asyncio.create_subprocess_exec

    async def observe(*argv, **options):
        submitted.append(argv[0])
        return await spawn(*argv, **options)

    async def authorize():
        pytest.fail("A rejected text policy must stop before launch authorization")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    harness = get_harness(BACKEND)
    context = OneShotContext(prompt="describe the report", working_dir=str(work), authorize_spawn=authorize)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "ordinary", "normal chat"))[-1]
        assert terminal["content"]["status"] == "success"
        assert str(binary) in submitted
        submitted.clear()

        endpoint = f"/api/sessions/{sid}/showme/resolve"
        for agy, customized in ((binary, False), (binary, True), (other_build, True)):
            if customized:
                # A9 observed new project customization on the same cwd inode.
                project = work / ".agents"
                project.mkdir(exist_ok=True)
                (project / "hooks.json").write_text(json.dumps({"fixture-project": {
                    "SessionStart": [{"type": "command", "command": "printf '{}\\n'", "timeout": 3}],
                }}))
            monkeypatch.setattr(settings, "antigravity_cli_binary", str(agy))
            with pytest.raises(HarnessOneshotError) as strict:
                await harness.run_oneshot(context)
            assert strict.value.code == "unsupported"
            with pytest.raises(HarnessOneshotError) as parser:
                await harness.run_oneshot(replace(context, accepted_isolations=PARSER_TEXT))
            assert parser.value.code == "isolation_unavailable"

            missing = await client.post(endpoint, json={"text": "missing plan.md"})
            assert missing.status_code == 404 and not missing.json().get("can_search_description")
            denied = await client.post(endpoint, json={"text": "the report", "mode": "description"})
            assert denied.status_code == 422 and denied.json()["code"] == "isolation_unavailable"

        (work / "plan.md").write_text("# The report")
        explicit = await client.post(endpoint, json={"text": '"plan.md"'})
        assert explicit.status_code == 200 and explicit.json()["target"] == {"path": "plan.md"}
        assert submitted == []


async def test_antigravity_catalog_distinguishes_candidate_and_authoritative_controls(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"session_id": sid}
        response = await client.get(endpoint, params=params)
        assert response.status_code == 200, response.text
        candidate = next(item for item in response.json()["models"] if item["id"] == "fixture-alt")
        assert candidate["reasoning_effort_support"] == "unknown"
        assert not any(frame.get("method") == "session/new" for frame in _wire(work))

        supported, same, unsupported = await asyncio.gather(
            client.get(endpoint, params={**params, "model": "fixture"}),
            client.get(endpoint, params={**params, "model": "fixture"}),
            client.get(endpoint, params={**params, "model": "fixture-alt"}),
        )
        assert supported.status_code == 200, supported.text
        assert same.json() == supported.json()
        assert unsupported.status_code == 200, unsupported.text
        model = next(item for item in supported.json()["models"] if item["id"] == "fixture")
        assert model["reasoning_effort_support"] == "supported"
        assert model["reasoning_effort_labels"] == {"low": "Light", "high": "Deep"}
        other = next(item for item in unsupported.json()["models"] if item["id"] == "fixture-alt")
        assert other["reasoning_effort_support"] == "unsupported"
        assert unsupported.json()["service_tiers"] == []
        frames = _wire(work)
        assert sum(frame.get("method") == "session/new" for frame in frames) == 2
        assert sum(frame.get("method") == "session/close" for frame in frames) == 2
        assert all(not frame.get("names") for frame in frames)
        assert all("prompt" not in frame for frame in frames)


async def test_antigravity_same_authority_refreshes_share_one_probe(acp_installation, monkeypatch):
    boot, db, work, _ = acp_installation
    (work / "block-discovery").touch()
    async with boot() as (client, _):
        lookup = db.get_viewer_run_user
        second_authorized = asyncio.Event()
        checks = 0

        async def authorize(*args, **kwargs):
            nonlocal checks
            result = await lookup(*args, **kwargs)
            checks += 1
            if checks == 3:
                second_authorized.set()
            return result

        monkeypatch.setattr(db, "get_viewer_run_user", authorize)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"cwd": str(work), "model": "fixture", "refresh": "true"}
        first = asyncio.create_task(client.get(endpoint, params=params))
        async with asyncio.timeout(4):
            try:
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
                second = asyncio.create_task(client.get(endpoint, params=params))
                await second_authorized.wait()
            finally:
                (work / "release-discovery").touch()
            results = await asyncio.gather(first, second)
        assert [result.status_code for result in results] == [200, 200]
        assert results[0].json() == results[1].json()
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1


@pytest.mark.parametrize(("changed", "effort"), [
    ("model", "high"), ("model", "invalid"), ("reasoning_effort", "high"),
    ("service_tier", "high"), ("credential_id", "high"),
])
async def test_antigravity_stale_inherited_control_does_not_block_output_or_stop(acp_installation, changed, effort):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        agent_path = f"/api/agents/{agent_id}"
        initial = {"model": "fixture"}
        if changed == "reasoning_effort":
            initial["reasoning_effort"] = effort
        assert (await client.patch(agent_path, json=initial)).status_code == 200
        if changed == "credential_id":
            owner = (await db.get_agent(agent_id))["user_id"]
            await db.save_credential("fixture-codex", "codex", "Test sign-in", "oauth", "", "2026-01-01", user_id=owner)
        updates = {
            "model": {"model": "fixture-alt"},
            "reasoning_effort": {"reasoning_effort": "low"},
            "service_tier": {"backend": "codex", "service_tier": "default"},
            "credential_id": {"backend": "codex", "credential_id": "fixture-codex"},
        }[changed]
        sid = await _conversation(client, work, agent_id)
        path = f"/api/sessions/{sid}"
        async with connect(address) as socket:
            await _send(socket, sid, "held", "fixture discovery stream")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            (work / "block-discovery").touch()
            patch = {"model": "fixture"} if changed == "reasoning_effort" else {"reasoning_effort": effort}
            saving = asyncio.create_task(client.patch(path, json={
                "expected_backend": BACKEND, "expected_configuration_version": 0, **patch,
            }))
            try:
                async with asyncio.timeout(3):
                    while not saving.done() and not any(f.get("waiting_for_discovery") for f in _wire(work)):
                        await asyncio.sleep(.01)
                    assert not saving.done(), (await saving).text if saving.done() else None
                    updated = await client.patch(agent_path, json=updates)
                    assert updated.status_code == 200, updated.text
                    (work / "release-steering").touch()
                    await _events(socket, lambda event: event["type"] == "assistant_delta" and "during discovery" in event["content"])
                    await _stop(socket, sid, prefix)
                    terminal = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
                    assert terminal[-1]["content"]["status"] == "interrupted"
                    assert not saving.done()
            finally:
                (work / "release-discovery").touch()
        failed = await saving
        assert failed.status_code == 409, failed.text
        assert failed.json()["detail"]["code"] == "configuration_version_conflict"
        session = (await client.get(path)).json()
        assert session["configuration_version"] == 0
        assert session["reasoning_effort"] is None


async def test_antigravity_catalog_rejects_other_accounts_and_outside_paths(acp_installation, tmp_path):
    boot, db, work, agent_id = acp_installation
    _, other_token = await create_account(db, username="other-owner")
    outside = tmp_path / "outside"
    outside.mkdir()
    (work / "escape").symlink_to(outside, target_is_directory=True)
    allowed = work / "subdir"
    allowed.mkdir()
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        endpoint = f"/api/backends/{BACKEND}/models"
        stranger = await client.get(endpoint, params={"session_id": sid}, headers={"Authorization": f"Bearer {other_token}"})
        assert stranger.status_code == 404
        for cwd in (outside, work / "escape"):
            assert (await client.get(endpoint, params={"cwd": str(cwd)})).status_code == 403
        assert (await client.get(endpoint, params={"session_id": sid, "cwd": str(allowed)})).status_code == 400
        assert not _wire(work) and not _wire(outside)
        assert (await client.get(endpoint, params={"session_id": sid, "cwd": str(work), "model": ""})).status_code == 200
        assert any(frame.get("method") == "session/new" for frame in _wire(work))


async def test_antigravity_probe_keeps_its_spawn_cwd_when_the_path_moves_before_session_new(acp_installation, tmp_path):
    boot, _, work, _ = acp_installation
    (work / "block-initialize").touch()
    async with boot() as (client, _):
        endpoint = f"/api/backends/{BACKEND}/models"
        pending = asyncio.create_task(client.get(endpoint, params={"cwd": str(work), "model": ""}))
        async with asyncio.timeout(4):
            while not any(frame.get("waiting_for_initialize") for frame in _wire(work)):
                await asyncio.sleep(.01)
            moved = work.rename(tmp_path / "former-work")
            work.mkdir()
            (moved / "release-steering").touch()
            result = await pending
        assert result.status_code == 403, result.text
        assert [frame["discovery_cwd"] for frame in _wire(moved) if "discovery_cwd" in frame] == [str(moved)]
        assert not _wire(work)


async def test_antigravity_shared_probe_survives_a_waiter_and_shutdown_retires_the_next(acp_installation, monkeypatch):
    _, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    harness = get_harness(BACKEND)
    (work / "block-discovery").touch()

    async def discover(model):
        return await model_settings_for(db, BACKEND, None, owner, working_dir=str(work), model=model)

    async def waiting(count):
        async with asyncio.timeout(4):
            while len(processes := [f["pid"] for f in _wire(work) if f.get("waiting_for_discovery")]) < count:
                await asyncio.sleep(.01)
            return processes[-1]

    first = asyncio.create_task(discover("fixture"))
    original = await waiting(1)
    assert harness.drain_blockers() and group_exists(original)
    authorized = asyncio.Event()
    lookup = db.get_viewer_run_user

    async def observed_lookup(*args, **kwargs):
        result = await lookup(*args, **kwargs)
        if asyncio.current_task() is second:
            authorized.set()
        return result

    monkeypatch.setattr(db, "get_viewer_run_user", observed_lookup)
    second = asyncio.create_task(discover("fixture"))
    await asyncio.wait_for(authorized.wait(), 3)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    (work / "release-discovery").touch()
    assert (await second).efforts_for("fixture") == ["low", "high"]
    assert not group_exists(original)
    assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1

    (work / "release-discovery").unlink()
    third = asyncio.create_task(discover("fixture-alt"))
    try:
        active = await waiting(2)
        assert harness.drain_blockers() and group_exists(active)
        await harness.shutdown()
        with pytest.raises(asyncio.CancelledError):
            await third
        assert not group_exists(active)
        assert not harness.drain_blockers()
    finally:
        (work / "release-discovery").touch()
        await asyncio.gather(third, return_exceptions=True)
        harness.open_admission()


@pytest.mark.parametrize("entry", ["create-agent", "update-agent", "create-session", "update-session"])
async def test_antigravity_save_does_not_spawn_after_bearer_revocation(acp_installation, monkeypatch, entry):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        token = client.headers["Authorization"].removeprefix("Bearer ")
        owner = (await db.get_agent(agent_id))["user_id"]
        lookup = db.get_viewer_run_user
        at_spawn = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def paused_lookup(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                at_spawn.set()
                await release.wait()
            return await lookup(*args, **kwargs)

        monkeypatch.setattr(db, "get_viewer_run_user", paused_lookup)
        body = {"reasoning_effort": "high"}
        request = {
            "create-agent": ("POST", "/api/agents", {"backend": BACKEND, "name": "Revoked Agent"}),
            "update-agent": ("PATCH", f"/api/agents/{agent_id}", {}),
            "create-session": ("POST", f"/api/agents/{agent_id}/sessions", {"working_dir": str(work)}),
            "update-session": ("PATCH", f"/api/sessions/{sid}", {
                "expected_backend": BACKEND, "expected_configuration_version": 0,
            }),
        }[entry]
        saving = asyncio.create_task(client.request(request[0], request[1], json={**request[2], **body}))
        try:
            await asyncio.wait_for(at_spawn.wait(), 4)
            await UserManager(db).revoke_token(token)
        finally:
            release.set()
        assert (await saving).status_code == 400
        assert not _wire(work)
        from server.workspace import paths_for

        assert not _wire(paths_for(owner).workspace)


async def test_antigravity_model_read_accepts_a_live_mcp_scope(acp_installation):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        lease = "fixture-model-discovery"
        register_run(lease, sid, owner, None)
        scope = mint(sid, user_id=owner, run_lease_id=lease)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"session_id": sid, "model": ""}
        headers = {"Authorization": f"Bearer {scope}"}
        try:
            response = await client.get(endpoint, params=params, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["models_verified"] is True
        finally:
            revoke_run(lease)
        assert (await client.get(endpoint, params=params, headers=headers)).status_code == 401


async def test_antigravity_projects_the_requested_model_confirmation_separately(acp_installation):
    boot, _, work, _ = acp_installation
    (work / "refuse-model-change").touch()
    async with boot() as (client, _):
        response = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(work), "model": "fixture-alt"})
        assert response.status_code == 200, response.text
        catalog = response.json()
        assert catalog["models_verified"] is True
        assert catalog["selected_model_verified"] is False
        assert any(row["id"] == "fixture-alt" for row in catalog["models"])


async def test_antigravity_session_creation_rechecks_bearer_after_agent_admission(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, _):
        manager = managers[0]
        original = manager.require_active_agent
        preparing = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def pause(agent):
            nonlocal calls
            calls += 1
            if calls == 3:
                preparing.set()
                await release.wait()
            await original(agent)

        monkeypatch.setattr(manager, "require_active_agent", pause)
        saving = asyncio.create_task(client.post(f"/api/agents/{agent_id}/sessions",
                                                 json={"working_dir": str(work), "reasoning_effort": "high"}))
        try:
            await asyncio.wait_for(preparing.wait(), 4)
            token = client.headers["Authorization"].removeprefix("Bearer ")
            await UserManager(db).revoke_token(token)
        finally:
            release.set()
        assert (await saving).status_code == 400
        assert not _wire(work)


async def test_antigravity_archival_revokes_a_pending_patch_probe(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        original = db.get_viewer_run_user
        authorizing = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def pause(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                authorizing.set()
                await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "get_viewer_run_user", pause)
        saving = asyncio.create_task(client.patch(f"/api/sessions/{sid}", json={
            "reasoning_effort": "high", "expected_backend": BACKEND, "expected_configuration_version": 0,
        }))
        try:
            await asyncio.wait_for(authorizing.wait(), 4)
            archived = await client.post(f"/api/sessions/{sid}/archive", params={"replace": False})
            assert archived.status_code == 204, archived.text
        finally:
            release.set()
        assert (await saving).status_code in (404, 409)
        assert not _wire(work)


async def test_antigravity_agent_deletion_revokes_pending_session_discovery(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    helper = next(row for row in await db.load_agents_for_display(user_id=owner) if row["name"] == "Fixture helper")
    async with boot() as (client, _):
        lookup = db.get_viewer_run_user
        authorizing, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def pause(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                authorizing.set()
                await release.wait()
            return await lookup(*args, **kwargs)

        monkeypatch.setattr(db, "get_viewer_run_user", pause)
        agent_url = f"/api/agents/{helper['id']}"
        creating = asyncio.create_task(client.post(f"{agent_url}/sessions", json={
            "working_dir": str(work), "reasoning_effort": "high",
        }))
        try:
            await asyncio.wait_for(authorizing.wait(), 4)
            deleted = await asyncio.wait_for(client.delete(agent_url), 4)
            assert deleted.status_code == 204, deleted.text
        finally:
            release.set()
        assert (await creating).status_code == 400
        assert not _wire(work)


async def test_antigravity_session_creations_share_discovery_for_same_agent(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    (work / "block-discovery").touch()
    async with boot() as (client, _):
        lookup = db.get_viewer_run_user
        second_ready = asyncio.Event()
        reads = 0

        async def observe(*args, **kwargs):
            nonlocal reads
            result = await lookup(*args, **kwargs)
            reads += 1
            if reads == 3:
                second_ready.set()
            return result

        monkeypatch.setattr(db, "get_viewer_run_user", observe)
        endpoint = f"/api/agents/{agent_id}/sessions"
        config = {"working_dir": str(work), "reasoning_effort": "high"}
        first = asyncio.create_task(client.post(endpoint, json={**config, "name": "First"}))
        async with asyncio.timeout(4):
            while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                await asyncio.sleep(.01)
            second = asyncio.create_task(client.post(endpoint, json={**config, "name": "Second"}))
            try:
                await second_ready.wait()
            finally:
                (work / "release-discovery").touch()
            results = await asyncio.gather(first, second)
        assert [result.status_code for result in results] == [201, 201]
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1


async def test_antigravity_archived_agent_cannot_start_session_discovery(acp_installation):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    helper = next(row for row in await db.load_agents_for_display(user_id=owner) if row["name"] == "Fixture helper")
    await db.archive_agent(helper["id"])
    async with boot() as (client, _):
        refused = await client.post(f"/api/agents/{helper['id']}/sessions",
                                    json={"working_dir": str(work), "reasoning_effort": "high"})
        assert refused.status_code == 400, refused.text
        assert not _wire(work)


async def test_antigravity_configuration_preflight_maps_busy_read(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)

        async def busy(*args, **kwargs):
            raise DatabaseBusy("Deliberately busy")

        monkeypatch.setattr(db, "get_agent", busy)
        response = await client.patch(f"/api/sessions/{sid}", json={
            "reasoning_effort": "high", "expected_backend": BACKEND, "expected_configuration_version": 0,
        })
        assert response.status_code == 503, response.text
        assert not _wire(work)


async def test_antigravity_unresponsive_acp_retains_cli_candidates(acp_installation):
    boot, _, work, _ = acp_installation
    (work / "stall-initialize").touch()
    async with boot() as (client, _):
        catalog = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(work), "model": ""},
                                   timeout=15)
        assert catalog.status_code == 200, catalog.text
        body = catalog.json()
        assert body["models_verified"] is False and body["reasoning_effort_support"] == "unknown"
        assert any(row["id"] == "fixture-low" for row in body["models"])


async def test_antigravity_cold_resume_rejects_replacement_directory(acp_installation, tmp_path):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / "block-resume").touch()
        active = asyncio.create_task(_turn(address, sid, "resume", "Must not send"))
        async with asyncio.timeout(4):
            while not any(frame.get("waiting_for_resume") for frame in _wire(work)):
                await asyncio.sleep(.01)
            moved = work.rename(tmp_path / "former-work")
            work.mkdir()
            (moved / "release-steering").touch()
            result = await active
        assert result[-1]["content"]["status"] == "failed"
        assert not _wire(work)
        assert [frame["prompt"] for frame in _wire(moved) if "prompt" in frame] == ["First"]


async def test_antigravity_archive_waits_for_late_cold_probe_handle(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / ".gemini").mkdir()
        (work / ".gemini" / "settings.json").write_text("{}")
        captured = asyncio.get_running_loop().create_future()
        release = asyncio.Event()
        spawn = asyncio.create_subprocess_exec

        async def late_probe(*argv, **options):
            process = await spawn(*argv, **options)
            if str(options.get("cwd")).startswith("/proc/self/fd/") and not captured.done():
                captured.set_result(process)
                await release.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", late_probe)
        async with connect(address) as socket:
            await _send(socket, sid, "resume", "Must not send")
            process = await asyncio.wait_for(captured, 4)
            resumed_host = next(frame["pid"] for frame in reversed(_wire(work)) if frame.get("method") == "session/resume")
            assert resumed_host != process.pid and group_exists(resumed_host)
            archive = asyncio.create_task(client.post(f"/api/sessions/{sid}/archive", params={"replace": False}))
            try:
                async with asyncio.timeout(4):
                    while group_exists(resumed_host):
                        await asyncio.sleep(.01)
                assert group_exists(process.pid)
                completed, _ = await asyncio.wait((archive,), timeout=.25)
                assert not completed
            finally:
                release.set()
            assert (await asyncio.wait_for(archive, 4)).status_code == 204
            assert not group_exists(process.pid)
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["First"]


async def test_antigravity_cold_probe_checks_directory_grant_after_run_preparation(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / ".gemini").mkdir()
        (work / ".gemini" / "settings.json").write_text("{}")
        original = db.require_run_authority
        preparing = asyncio.Event()
        release = asyncio.Event()

        async def pause(*args, **kwargs):
            if asyncio.current_task().get_name() == "harness-short-process-startup":
                preparing.set()
                await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "require_run_authority", pause)
        started = asyncio.create_task(_turn(address, sid, "resume", "Must not send"))
        try:
            await asyncio.wait_for(preparing.wait(), 4)
            owner = (await db.get_agent(agent_id))["user_id"]
            await db.update_user_field(owner, extra_roots="[]")
        finally:
            release.set()
        assert (await started)[-1]["content"]["status"] == "failed"
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["First"]


@pytest.mark.parametrize("boundary", ["stop", "deadline"])
async def test_antigravity_original_turn_retires_sole_cold_resume_probe(acp_installation, monkeypatch, boundary):
    boot, _, work, agent_id = acp_installation
    harness = get_harness(BACKEND)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "First"))[-1]["content"]["status"] == "success"
        (work / ".gemini").mkdir()
        (work / ".gemini" / "settings.json").write_text("{}")
        (work / "block-discovery").touch()
        if boundary == "deadline":
            monkeypatch.setattr(settings, "turn_max_seconds", 2)
        async with connect(address) as socket:
            await _send(socket, sid, "resume", "Must not send")
            prefix = await _events(socket, lambda event: event["type"] == "attempt_started")
            async with asyncio.timeout(4):
                probe = None
                while probe is None:
                    probe = next((frame["pid"] for frame in _wire(work) if frame.get("waiting_for_discovery")), None)
                    await asyncio.sleep(.01)
                assert group_exists(probe)
                if boundary == "stop":
                    await _stop(socket, sid, prefix)
                stopped = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
                assert stopped[-1]["content"]["status"] == ("interrupted" if boundary == "stop" else "failed")
                while harness.drain_blockers():
                    await asyncio.sleep(.01)
            assert not group_exists(probe)
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["First"]


@pytest.mark.parametrize("cold", [False, True])
async def test_antigravity_clear_overrides_applies_fresh_defaults_before_resumed_prompt(acp_installation, cold):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture-next", reasoning_effort="high")
        assert (await _turn(address, sid, "overridden", "Use the override"))[-1]["content"]["status"] == "success"
        if cold:
            (work / ".gemini").mkdir()
            (work / ".gemini" / "settings.json").write_text("{}")
        (work / "resume-overrides").touch()
        path = f"/api/sessions/{sid}"
        cleared = await client.patch(path, json={
            "expected_backend": BACKEND, "expected_configuration_version": 0, "model": None, "reasoning_effort": None,
        })
        assert cleared.status_code == 200, cleared.text
        assert (await _turn(address, sid, "restored", "Use the defaults"))[-1]["content"]["status"] == "success"
        assert (await _turn(address, sid, "still-default", "Keep the defaults"))[-1]["content"]["status"] == "success"
        wire = _wire(work)
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture-next", "high"), ("fixture", "low"), ("fixture", "low"),
        ]
        assert sum(frame.get("method") == "session/new" for frame in wire) == 2 + cold


async def test_antigravity_nonempty_effort_needs_authority_and_subscription_is_not_speed(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        path = f"/api/sessions/{sid}"
        precondition = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        (work / "auth-required").touch()
        unknown = await client.patch(path, json={**precondition, "model": "fixture", "reasoning_effort": "high"})
        assert unknown.status_code == 400 and "cannot be verified" in unknown.json()["detail"]
        (work / "auth-required").unlink()
        (work / "incomplete-options").touch()
        incomplete = await client.patch(path, json={**precondition, "model": "fixture-alt", "reasoning_effort": "high"})
        assert incomplete.status_code == 400 and "cannot be verified" in incomplete.json()["detail"]
        (work / "incomplete-options").unlink()
        unsupported = await client.patch(path, json={**precondition, "model": "fixture-alt", "reasoning_effort": "high"})
        assert unsupported.status_code == 400 and "does not offer reasoning effort" in unsupported.json()["detail"]
        tier = await client.patch(path, json={**precondition, "service_tier": "fast"})
        assert tier.status_code == 400 and "does not offer fast speed" in tier.json()["detail"]
        unsupported_model = await client.patch(path, json={**precondition, "model": "fixture-alt"})
        assert unsupported_model.status_code == 200, unsupported_model.text
        assert (await _turn(address, sid, "without-thought", "Choose the other model"))[-1]["content"]["status"] == "success"
        assert next(frame for frame in _wire(work) if "prompt" in frame)["effort"] is None


@pytest.fixture
def concurrent_acp_profile(monkeypatch):
    harness = get_harness(BACKEND)
    assert not harness.profile.can_steer
    monkeypatch.setattr(harness, "profile", replace(harness.profile, can_steer=True))


async def _steer(manager, session, key, prompt):
    receipt = await manager.start_message(session, prompt, client_request_id=key, steerable=True)
    assert receipt.disposition == "steered"
    return receipt


@asynccontextmanager
async def _ticket_tools(client, chat):
    run = chat._run.backend
    token = mint(chat.id, user_id=chat.user_id, run_lease_id=run.run_lease_id, wiki_task_id=chat._run.wiki_task_id)
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http, streamable_http_client(
        str(client.base_url.join("/mcp/ask_agent/mcp")), http_client=http,
    ) as (read, write, _), ClientSession(read, write) as tools:
        await tools.initialize()

        async def call(tool_name, **arguments):
            return await tools.call_tool(tool_name, {"octopus_input_token": run.acp_mcp_challenge, **arguments})

        yield call


@pytest.mark.parametrize("at_cas", [False, True])
async def test_antigravity_vera_waits_for_claimed_unsent_steer(acp_installation, concurrent_acp_profile, monkeypatch, at_cas):
    boot, db, work, agent_id = acp_installation
    blocked, release, before_cas, continue_cas = (asyncio.Event() for _ in range(4))
    record_input, save_round = HarnessRun.record_input, db.compare_and_set_delegation_state

    async def pause_steer(run, evidence, **kwargs):
        await record_input(run, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.state == "not_sent":
            blocked.set()
            await release.wait()

    async def pause_review(*args, **kwargs):
        if kwargs.get("review_binding"):
            before_cas.set()
            await continue_cas.wait()
        return await save_round(*args, **kwargs)

    monkeypatch.setattr(HarnessRun, "record_input", pause_steer)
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
                assert row["native_inputs"][0]["state"] == "not_sent" and row["delivery_state"] == "none"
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
    acp_installation, concurrent_acp_profile, deferred, supplement,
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
    acp_installation, concurrent_acp_profile,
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


@pytest.mark.parametrize("proof", ["accepted", "rejected"])
async def test_antigravity_handoff_revalidates_exact_steer_before_activation(acp_installation, concurrent_acp_profile, proof):
    boot, db, work, agent_id = acp_installation
    (work / "ticket-handoff-success").touch()
    (work / "ticket-handoff-finish-opening").touch()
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
        if proof == "accepted":
            opening = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
            assert opening["content"]["status"] == "success"
            assert any("Carry this integration condition to the next ticket" in frame.get("prompt", "")
                       for frame in _wire(work) if "[ticket-handoff fixture-next-ticket]" in frame.get("prompt", ""))
        else:
            async with asyncio.timeout(5):
                while (row := await db.get_client_submission(sid, "handoff:fixture-next-ticket"))["execution_state"] == "pending":
                    await asyncio.sleep(.01)
            assert row["execution_state"] == "withdrawn"
            assert chat.claude_session_id == NATIVE_SESSION
            assert not any("[ticket-handoff fixture-next-ticket]" in frame.get("prompt", "") for frame in _wire(work))


async def _complete(receipt):
    return await asyncio.wait_for(receipt.wait(), 5)


async def test_antigravity_steering_gate_uses_ordinary_dispatch(acp_installation):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        session = await client.get(f"/api/sessions/{sid}")
        assert session.json()["can_steer"] is False
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            followup = await managers[0].start_message(sid, "Ordinary followup", client_request_id="followup", steerable=True)
            assert followup.disposition == "accepted"
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]
            (work / "release-steering").touch()
            assert (await _complete(followup)).outcome.status == "success"
        row = await db.get_client_submission(sid, "followup")
        assert row["execution_owner"] == followup.request_id and row["native_inputs"][0]["kind"] == "start"


@pytest.mark.parametrize(("scenario", "status"), [
    ("", "success"), (" replacement", "interrupted"), (" marked", "success"),
])
async def test_distinct_pending_acp_inputs_keep_output_and_proof_after_main_response(
    acp_installation, concurrent_acp_profile, caplog, scenario, status,
):
    caplog.set_level(logging.DEBUG, logger="server.harness.run")
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering" + scenario)
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            first_receipt = await _steer(managers[0], sid, "steer-1", "same correction")
            first_frames = await _events(socket, lambda event: event["type"] in {"queued", "user_message", "steered"})
            first = first_frames[-1]
            assert (first["type"], first["content"]) == ("user_message", "same correction")
            in_flight = (await db.get_client_submission(sid, "steer-1"))["native_inputs"][0]
            assert in_flight["state"] == "unknown"
            second_receipt = await _steer(managers[0], sid, "steer-2", "same correction")
            rest = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert sum(event["type"] == "user_message" and event.get("content") == "same correction"
                       for event in rest) == 1
            assert "Output after the main RPC" in "".join(
                event["content"] for event in rest if event["type"] == "assistant_delta"
            )
            assert rest[-1]["content"]["status"] == status
        for receipt in (first_receipt, second_receipt):
            completion = await _complete(receipt)
            assert completion.state == "unavailable" and completion.outcome is None
        rows = [await db.get_client_submission(sid, key) for key in ("main", "steer-1", "steer-2")]
        proofs = [row["native_inputs"][0] for row in rows]
        assert len({proof["rpc_id"] for proof in proofs}) == 3
        assert "Ignored an unmatched ACP response" in caplog.text
        marked = scenario == " marked"
        assert [proof["state"] for proof in proofs] == ["accepted" if marked else "unknown", "unknown", "unknown"]
        assert [row["execution_state"] for row in rows] == ["done" if marked else "unknown", "unknown", "unknown"]
        if marked:
            assert any(frame.get("mcp") == "primary marker" and frame["accepted"] for frame in _wire(work))
        messages = await db.load_messages(sid)
        assert [row["content"] for row in messages if row["role"] == "user"] == [
            "fixture steering" + scenario, "same correction", "same correction",
        ]
        assert sum(row["type"] == "result" for row in messages) == 1
        projected = (await client.get(f"/api/sessions/{sid}/submissions/steer-2")).json()
        assert projected["execution"]["state"] == "unknown" and projected.get("outcome") is None


@pytest.mark.parametrize("scenario", ["lost", "disconnect", "eof"])
async def test_acp_steer_without_response_keeps_its_original_order_and_never_replays(
    acp_installation, concurrent_acp_profile, monkeypatch, scenario,
):
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 1)
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", f"fixture steering {scenario}")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            receipts = [await _steer(managers[0], sid, "first", "First correction")]
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "First correction")
            if scenario == "disconnect":
                receipts.append(await _steer(managers[0], sid, "second", "Second correction"))
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == ("success" if scenario == "eof" else "failed")
        if scenario == "lost":
            assert "timeout" in frames[-1]["code"]
        for receipt in receipts:
            assert (await _complete(receipt)).state == "unavailable"
            row = await db.get_submission_for_request(sid, receipt.request_id)
            assert row["execution_state"] == "unknown" and row["native_inputs"][0]["state"] == "unknown"
        wire = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        expected = [f"fixture steering {scenario}", "First correction"]
        if scenario == "disconnect":
            expected.append("Second correction")
        assert wire == expected
        assert [message["content"] for message in await db.load_messages(sid) if message["role"] == "user"] == expected


async def test_acp_last_unwritten_reservation_requeues_then_releases_terminal(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, release, main_responded = asyncio.Event(), asyncio.Event(), asyncio.Event()
    output_held, release_output, rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    record, receive, emit = db.record_native_input, AntigravityDriver.receive_frame, HarnessRun.emit_event
    main_rpc = None

    async def hold_reservation(session, request, evidence, **kwargs):
        await record(session, request, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.state == "unknown":
            reserved.set()
            await release.wait()
        elif evidence.kind == "steer" and evidence.state == "rejected":
            rejected.set()

    def observe_response(driver, run, frame):
        result = receive(driver, run, frame)
        if main_rpc is not None and frame.get("id") == main_rpc:
            main_responded.set()
        return result

    async def hold_output(run, event):
        if event.type == "tool_use" and (event.tool_use_id or "").endswith(":before-terminal"):
            output_held.set()
            await release_output.wait()
        await emit(run, event)

    monkeypatch.setattr(db, "record_native_input", hold_reservation)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_response)
    monkeypatch.setattr(HarnessRun, "emit_event", hold_output)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            main_rpc = (await db.get_client_submission(sid, "main"))["native_inputs"][0]["rpc_id"]
            withheld = await _steer(managers[0], sid, "steer", "Original order")
            try:
                await asyncio.wait_for(reserved.wait(), 3)
                (work / "release-steering").touch()
                await asyncio.wait_for(main_responded.wait(), 3)
                await asyncio.wait_for(output_held.wait(), 3)
                later = await managers[0].start_message(sid, "Later input", client_request_id="later", steerable=True)
                assert later.disposition == "accepted"
                release.set()
                await asyncio.wait_for(rejected.wait(), 3)
                assert withheld.completion is None
            finally:
                release.set()
                release_output.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert any(event["type"] == "tool_use" for event in frames)
        assert frames[-1]["content"]["status"] == "success"
        assert (await _complete(withheld)).outcome.status == "success"
        assert (await _complete(later)).outcome.status == "success"
        proofs = (await db.get_client_submission(sid, "steer"))["native_inputs"]
        assert [(proof["kind"], proof["state"]) for proof in proofs] == [("steer", "rejected"), ("start", "accepted")]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering reservation", "Original order", "Later input",
        ]


async def test_acp_pending_budget_and_required_output_under_subscriber_pressure(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    blocked, release = asyncio.Event(), asyncio.Event()
    provider_ended = asyncio.Event()
    emit_terminal = HarnessRun.emit_terminal

    async def observe_terminal(run, event):
        await emit_terminal(run, event)
        provider_ended.set()

    monkeypatch.setattr(HarnessRun, "emit_terminal", observe_terminal)

    def observe_manager(manager):
        managers.append(manager)
        broadcast = manager._broadcast

        async def slow_subscriber(data, *args, **kwargs):
            if data.get("type") == "user_message" and data.get("content") == "Correction 1":
                blocked.set()
                await release.wait()
            return await broadcast(data, *args, **kwargs)

        monkeypatch.setattr(manager, "_broadcast", slow_subscriber)

    async with boot(observe_manager) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering capacity")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            try:
                receipts = [await _steer(managers[0], sid, "first", "Correction 1")]
                await asyncio.wait_for(blocked.wait(), 3)
                for number in range(2, 9):
                    receipts.append(await _steer(managers[0], sid, f"correction-{number}", f"Correction {number}"))
                overflow = await managers[0].start_message(sid, "Queued overflow", client_request_id="overflow", steerable=True)
                assert overflow.disposition == "accepted"
                async with asyncio.timeout(5):
                    while len([frame for frame in _wire(work) if "prompt" in frame]) < 9:
                        await asyncio.sleep(.01)
                assert overflow.completion is None
                (work / "release-steering").touch()
                await asyncio.wait_for(provider_ended.wait(), 5)
            finally:
                release.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame["type"] == "tool_use" and frame["tool_use_id"].endswith(":after-preview") for frame in frames)
        for receipt in receipts:
            assert (await _complete(receipt)).state == "unavailable"
        assert (await _complete(overflow)).outcome.status == "success"
        messages = await db.load_messages(sid)
        assert [row["content"] for row in messages if row["role"] == "user"] == [
            "fixture steering capacity", *(f"Correction {n}" for n in range(1, 9)), "Queued overflow",
        ]


async def _commit_acp_proof(db, run, session, client_id, state):
    row = await db.get_client_submission(session, client_id)
    evidence = AcpNativeInputEvidence.model_validate(row["native_inputs"][0])
    update = {"state": state}
    if state == "accepted":
        update.update(acceptance_source="prompt_response", stop_reason="end_turn")
    await run.record_input(evidence.model_copy(update=update))


@pytest.mark.parametrize("timing", ["before pending", "after terminal", "owner failed"])
async def test_acp_explicit_rejection_preserves_receipt_and_restart_recovery(
    acp_installation, concurrent_acp_profile, monkeypatch, timing,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    provider_ended = asyncio.Event()
    write, emit, record_terminal = HarnessRun.write_input, HarnessRun.emit_terminal, db.record_terminal
    complete = db.complete_client_submission
    writes = 0
    captured_run = None
    head = "a" * 40
    completion_failed = False

    async def capture_anchor(_working_dir, **_scope):
        return head, True, None

    async def observed_write(run, data, **kwargs):
        nonlocal writes, captured_run, head
        await write(run, data, **kwargs)
        if kwargs.get("target") is None:
            return
        writes += 1
        if writes == 2:
            captured_run = run
            head = "d" * 40
            if timing == "before pending":
                await asyncio.wait_for(provider_ended.wait(), 3)
                await _commit_acp_proof(db, run, sid, "second", "rejected")

    async def observed_terminal(run, event):
        await emit(run, event)
        provider_ended.set()

    async def record_with_late_proof(**message):
        restored = await record_terminal(**message)
        if timing != "before pending":
            assert captured_run is not None
            await _commit_acp_proof(db, captured_run, sid, "second", "rejected")
        return restored

    async def complete_with_owner_failure(session, request, **kwargs):
        nonlocal completion_failed
        state = await complete(session, request, **kwargs)
        if timing == "owner failed" and state == "withdrawn" and not completion_failed:
            completion_failed = True
            raise RuntimeError("Fixture Owner stops after the original steer completion commits")
        return state

    monkeypatch.setattr(HarnessRun, "write_input", observed_write)
    monkeypatch.setattr(HarnessRun, "emit_terminal", observed_terminal)
    monkeypatch.setattr(db, "record_terminal", record_with_late_proof)
    monkeypatch.setattr(db, "complete_client_submission", complete_with_owner_failure)
    monkeypatch.setattr(fork_helpers, "capture_git_anchor", capture_anchor)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            head = "b" * 40
            first = await _steer(managers[0], sid, "first", "Same correction")
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "Same correction")
            head = "c" * 40
            second = await _steer(managers[0], sid, "second", "Same correction")
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert events[-1]["content"]["status"] == "success"
        assert (await _complete(first)).state == "unavailable"
        completion = await _complete(second)
        assert completion.state == "withdrawn" and completion.outcome is None
        assert managers[0].session_owner_failed(sid) is (timing == "owner failed")
        first_row, second_row = [await db.get_client_submission(sid, key) for key in ("first", "second")]
        assert first_row["execution_owner"] == second_row["execution_owner"] == completion.request_id
        assert first_row["native_inputs"][0]["state"] == "unknown"
        assert second_row["execution_state"] == "withdrawn" and second_row["delivery_state"] == "none"
        assert second_row["native_inputs"][0]["state"] == "rejected"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering", "Same correction", "Same correction",
        ]
        assert [row["git_head"] for row in await db.load_messages(sid) if row["content"] == "Same correction"] == [
            "b" * 40, "c" * 40,
        ]
    async with boot() as (client, _):
        inputs = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        recovered = next(item["execution"] for item in inputs if item["client_request_id"] == "second")
        assert recovered["state"] == "withdrawn" and recovered["recoverable_input"]


async def test_acp_stop_keeps_independent_late_proofs_and_interrupted_outcome(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    emit = HarnessRun.emit_terminal

    async def observed_terminal(run, event):
        assert run.native_end_reason == "user_stop"
        await _commit_acp_proof(db, run, sid, "first", "rejected")
        await _commit_acp_proof(db, run, sid, "second", "accepted")
        await emit(run, event)

    monkeypatch.setattr(HarnessRun, "emit_terminal", observed_terminal)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering marked stop")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            receipts = []
            for key in ("first", "second", "third"):
                receipts.append(await _steer(managers[0], sid, key, key))
                await _events(socket, lambda event, key=key: event["type"] == "user_message" and event.get("content") == key)
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        rejected, accepted, unknown = [await _complete(receipt) for receipt in receipts]
        assert (rejected.state, accepted.state, unknown.state) == ("withdrawn", "completed", "unavailable")
        assert accepted.outcome.status == "interrupted" and rejected.outcome is unknown.outcome is None
        assert [(await db.get_client_submission(sid, key))["native_inputs"][0]["state"]
                for key in ("main", "first", "second", "third")] == ["accepted", "rejected", "accepted", "unknown"]
        assert [frame["method"] for frame in _wire(work) if frame.get("method") == "session/cancel"] == ["session/cancel"]
        assert sum(row["type"] == "result" for row in await db.load_messages(sid)) == 1


@pytest.mark.parametrize("action", ["cancel input", "stop turn"])
async def test_acp_steer_claim_before_native_reservation_survives_cancellation(
    acp_installation, concurrent_acp_profile, monkeypatch, action,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    claimed, release = asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor

    async def hold_claim(*args, **kwargs):
        claimed.set()
        await release.wait()
        return await capture(*args, **kwargs)

    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            start = await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_claim)
            correction = await _steer(managers[0], sid, "correction", "Unwritten correction")
            try:
                await asyncio.wait_for(claimed.wait(), 3)
                assert (await db.get_client_submission(sid, "correction"))["execution_state"] == "running"
                if action == "cancel input":
                    assert await managers[0].cancel_request(sid, correction.request_id)
                    assert (await _complete(correction)).state == "withdrawn"
                    (work / "release-steering").touch()
                else:
                    await _stop(socket, sid, start)
                    await _events(socket, lambda event: event["type"] == "dispatch_state" and event["dispatch_state"]["paused"])
            finally:
                release.set()
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        row = await db.get_client_submission(sid, "correction")
        assert row["native_inputs"] == [] and row["delivery_state"] == "none"
        assert row["execution_state"] == ("withdrawn" if action == "cancel input" else "pending")
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]


async def test_acp_stop_commits_observed_opening_proof_with_missing_steer_reply(
    acp_installation, concurrent_acp_profile,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering marked stop-missing")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            correction = await _steer(managers[0], sid, "correction", "Leave this ACK unanswered")
            await _events(socket, lambda event: event["type"] == "tool_use"
                          and event["tool_use_id"].endswith(":after-main-response"))
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert (await _complete(correction)).state == "unavailable"
        main = await db.get_client_submission(sid, "main")
        steer = await db.get_client_submission(sid, "correction")
        assert (main["execution_state"], main["native_inputs"][0]["state"]) == ("done", "accepted")
        assert (steer["execution_state"], steer["native_inputs"][0]["state"]) == ("unknown", "unknown")


@pytest.mark.parametrize(("leave_other", "stop_first"), [(False, False), (True, False), (False, True)])
async def test_acp_failed_owner_with_unwritten_preparation_claim_releases_saved_input(
    acp_installation, concurrent_acp_profile, monkeypatch, leave_other, stop_first,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    claimed, release = asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor

    async def hold_claim(*args, **kwargs):
        claimed.set()
        await release.wait()
        return await capture(*args, **kwargs)

    async with boot(managers.append) as (client, address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_claim)
            correction = await _steer(manager, sid, "correction", "Recover the unwritten correction")
            try:
                await asyncio.wait_for(claimed.wait(), 3)
                before = await db.get_client_submission(sid, "correction")
                assert before["execution_state"] == "running" and before["native_inputs"] == []
                other = await manager.start_message(sid, "Keep other pending work") if leave_other else None
                if stop_first:
                    await _stop(socket, sid, prefix)
                    await _events(socket, lambda event: event["type"] == "dispatch_state"
                                  and event["dispatch_state"]["paused"])
                owner = manager._session_owners[id(manager.get_session(sid))]
                owner.task.cancel()
                completion = await _complete(correction)
            finally:
                release.set()
            await manager.close_session_owners()
            assert [item["request_id"] for item in manager.dispatch_snapshot(sid)["items"]] == (
                [other.request_id] if other is not None else []
            )
            assert any("retained input" in blocker for blocker in manager.drain_blockers()) is leave_other
        assert completion.state == "withdrawn" and completion.outcome is None
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        row = next(item for item in saved if item["client_request_id"] == "correction")
        assert row["execution"]["state"] == "withdrawn" and row["execution"]["recoverable_input"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering stop"]
    async with boot() as (client, _):
        saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()["execution"]
        assert saved["state"] == "withdrawn" and saved["recoverable_input"]


async def test_acp_failed_owner_waits_for_steer_writer_to_prove_it_never_sent(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def hold_process_record(*args):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    async with boot(managers.append) as (client, address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(db, "note_submission_process", hold_process_record)
            correction = await _steer(manager, sid, "correction", "Never reaches the native pipe")
            try:
                await asyncio.wait_for(entered.wait(), 3)
                manager._session_owners[id(manager.get_session(sid))].task.cancel()
                await asyncio.wait_for(cancelled.wait(), 3)
                assert correction.completion is None
            finally:
                release.set()
            completion = await _complete(correction)
        assert completion.state == "withdrawn" and completion.request_id == correction.request_id
        row = await db.get_client_submission(sid, "correction")
        assert (row["execution_state"], row["delivery_state"], row["native_inputs"]) == ("withdrawn", "none", [])
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering stop"]


async def test_acp_stop_keeps_nonoverlapping_main_proof_when_rejection_commit_is_held(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, release_reservation = asyncio.Event(), asyncio.Event()
    rejected, release_rejection = asyncio.Event(), asyncio.Event()
    root_replied, closed = asyncio.Event(), asyncio.Event()
    record = db.record_native_input
    receive, eof = AntigravityDriver.receive_frame, AntigravityDriver.connection_eof
    root_rpc = None

    async def hold_proofs(session, request, evidence, **kwargs):
        await record(session, request, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.state == "unknown":
            reserved.set()
            await release_reservation.wait()
        elif evidence.kind == "steer" and evidence.state == "rejected":
            rejected.set()
            await release_rejection.wait()

    def observe_reply(driver, run, frame):
        output = receive(driver, run, frame)
        if root_rpc is not None and frame.get("id") == root_rpc:
            root_replied.set()
        return output

    def observe_eof(driver, run, *, clean):
        output = eof(driver, run, clean=clean)
        closed.set()
        return output

    monkeypatch.setattr(db, "record_native_input", hold_proofs)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_reply)
    monkeypatch.setattr(AntigravityDriver, "connection_eof", observe_eof)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            root_rpc = (await db.get_client_submission(sid, "main"))["native_inputs"][0]["rpc_id"]
            await _steer(managers[0], sid, "correction", "Unwritten reservation")
            try:
                await asyncio.wait_for(reserved.wait(), 3)
                (work / "release-steering").touch()
                await asyncio.wait_for(root_replied.wait(), 3)
                release_reservation.set()
                await asyncio.wait_for(rejected.wait(), 3)
                await _stop(socket, sid, prefix)
                await asyncio.wait_for(closed.wait(), 3)
            finally:
                release_reservation.set()
                release_rejection.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        main = await db.get_client_submission(sid, "main")
        assert (main["execution_state"], main["native_inputs"][0]["state"]) == ("done", "accepted")
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]


async def test_acp_failed_owner_closes_pending_notices_after_retiring(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reentrant_close = asyncio.get_running_loop().create_future()

    def fail_recording(manager):
        managers.append(manager)
        persist = manager._persist_message

        async def fail_after_wire(session, message, **kwargs):
            if message.content == "Unrecordable after write":
                raise RuntimeError("Fixture Owner failed before recording its second correction")
            return await persist(session, message, **kwargs)

        async def close_from_final_notice(event):
            if reentrant_close.done() or event["type"] != "dispatch_state" or not event["dispatch_state"]["paused"]:
                return
            try:
                async with asyncio.timeout(.5):
                    await manager.close_session_owners()
            except (RuntimeError, TimeoutError) as error:
                reentrant_close.set_result(error)

        monkeypatch.setattr(manager, "_persist_message", fail_after_wire)
        manager.on_broadcast("reenter-failed-owner-closure", close_from_final_notice)

    async with boot(fail_recording) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            first = await _steer(managers[0], sid, "first", "First correction")
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "First correction")
            before = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert before[0]["execution"]["state"] == "running"
            revision = managers[0].dispatch_snapshot(sid)["revision"]
            second = await _steer(managers[0], sid, "second", "Unrecordable after write")
            for receipt in (first, second):
                assert (await _complete(receipt)).state == "unavailable"
            await _events(socket, lambda event: event["type"] == "dispatch_state"
                          and event["dispatch_state"]["paused"] and event["dispatch_state"]["revision"] > revision)
        assert managers[0].session_owner_failed(sid)
        error = await asyncio.wait_for(reentrant_close, 3)
        assert isinstance(error, RuntimeError) and "outside its subscribers" in str(error)
        notices = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        assert {row["client_request_id"]: row["execution"]["state"] for row in notices} == {
            "first": "unknown", "second": "unknown",
        }
        assert not [row for row in await db.load_messages(sid) if row["type"] == "result"]


async def test_chat_streams_and_resumes_same_acp_history_after_restart(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "first", "Hello ACP")
        assert first[-1]["content"]["status"] == "success", first
        assert any(event["type"] == "assistant_thinking" and event["content"] == "Visible reasoning" for event in first)
        assert "".join(event["content"] for event in first if event["type"] == "assistant_delta") == "Hello from Antigravity"
        refused = await client.post(f"/api/sessions/{sid}/research", json={"question": "Research this"})
        assert refused.status_code == 409
        assert refused.json()["detail"] == "Deep research has no web-search adapter for antigravity-cli"
        assert await db.list_research_jobs_for_session(sid) == []
        assert "research" in (await db.get_agent(agent_id))["mcp_servers"]
    (work / "omit-resume-id").touch()
    async with boot() as (client, address):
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
    assert all("research" not in frame["names"] for frame in _wire(work) if "names" in frame)


async def test_refused_native_history_commit_never_writes_acp_prompt(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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


async def test_stop_retires_the_original_acp_worker_group_before_next_writer(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "held", "fixture hold")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            host = next(frame for frame in _wire(work) if "worker" in frame)
            assert group_exists(host["pid"])
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "interrupted", frames
        assert not group_exists(host["pid"])
        methods = [frame.get("method") for frame in _wire(work) if frame["pid"] == host["pid"]]
        assert methods[-2:] == ["session/cancel", "session/close"]
        assert (await _turn(address, sid, "next", "Next input"))[-1]["content"]["status"] == "success"
        assert (await db.get_client_submission(sid, "held"))["native_inputs"][0]["state"] == "unknown"


async def test_prompt_can_outlive_control_rpc_timeout(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr("server.harness.antigravity_acp.CONTROL_TIMEOUT", .4)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "slow", "fixture slow response")
        assert frames[-1]["content"]["status"] == "success", frames[-1]


async def test_acp_config_updates_reach_managed_observations_before_prompt(acp_installation):
    _, _, work, _ = acp_installation
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture-next", reasoning_effort="high", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(5):
            await run.start("Run with selected options", str(work))
            events = [event async for event in run.stream()]
    finally:
        await run.stop()
    options = [event.raw["configOptions"] for event in events if event.type == "config_options"]
    assert {option["id"]: option["currentValue"] for option in options[-1]} == {
        "model": "fixture-next", "thought_level": "high",
    }
    methods = [frame["method"] for frame in _wire(work) if frame.get("method")]
    assert methods[2:5] == ["session/set_config_option", "session/set_config_option", "session/prompt"]


@pytest.mark.parametrize(("prompt", "diagnostic"), [
    ("fixture partial terminal", "native_protocol_failed"),
    ("fixture oversized tool", "native_output_overflow"),
    ("fixture redaction pressure", "native_output_overflow"),
    ("fixture oversized result at EOF", "native_output_overflow"),
])
async def test_invalid_acp_stdout_cannot_settle_success(acp_installation, prompt, diagnostic):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "invalid-output", prompt)
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        assert any(event.get("code") == diagnostic for event in frames)
        if prompt == "fixture redaction pressure":
            assert "opaque-pressure-value" not in json.dumps([frames, await db.load_messages(sid)])
        if prompt == "fixture oversized result at EOF":
            assert any(event["type"] == "tool_use" for event in frames)
            assert not any(event["type"] == "tool_result" for event in frames)
            assert not any(row["type"] == "tool_result" for row in await db.load_messages(sid))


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


@pytest.mark.parametrize("boundary", ["Stop", "EOF", "error", "limit"])
async def test_interrupted_acp_output_does_not_publish_pending_credential_prefix(acp_installation, boundary):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = f"fixture prefix at {boundary}"
        if boundary == "Stop":
            async with connect(address) as socket:
                await _send(socket, sid, "partial", prompt)
                frames = await _events(socket, lambda event: event["type"] == "assistant_delta")
                await _stop(socket, sid, frames)
                frames += await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        else:
            frames = await _turn(address, sid, "partial", prompt)
        assert frames[-1]["content"]["status"] == ("interrupted" if boundary == "Stop" else "failed")
        prefix = (work / "fixture-prefix").read_text()
        for surface in (frames, await db.load_messages(sid)):
            rendered = json.dumps(surface)
            assert prefix not in rendered
            assert "Visible before interruption " in rendered and "[redacted]" in rendered


async def test_tokens_split_across_acp_chunks_never_reach_live_or_saved_text(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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


async def test_acp_terminal_retires_process_before_waiting_for_proof_commit(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = db.record_native_input
    observed, release = asyncio.Event(), asyncio.Event()

    async def record(session, request, evidence, **kwargs):
        if evidence.state == "accepted":
            observed.set()
            await release.wait()
        return await original(session, request, evidence, **kwargs)

    monkeypatch.setattr(db, "record_native_input", record)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        running = asyncio.create_task(_turn(address, sid, "pending-proof", "Prove cleanup ordering"))
        try:
            await asyncio.wait_for(observed.wait(), 3)
            async with asyncio.timeout(2):
                while (close := next((event for event in _wire(work) if event.get("method") == "session/close"), None)) is None:
                    await asyncio.sleep(.01)
                while group_exists(close["pid"]):
                    await asyncio.sleep(.01)
            assert not running.done()
            assert (await db.get_client_submission(sid, "pending-proof"))["native_inputs"][0]["state"] == "unknown"
            assert not any(event.get("method") == "session/cancel" for event in _wire(work))
            async with connect(address) as socket:
                await _send(socket, sid, "next-after-proof", "Wait for the committed proof")
                submitted = (await _events(socket, lambda event: event["type"] == "submission"))[-1]
                assert submitted["accepted"]
                # Exceed the real 2s pipe capture budget while leaving the SQLite
                # operation free to commit when its original barrier releases.
                await asyncio.sleep(2.1)
                assert not running.done()
                assert [event["prompt"] for event in _wire(work) if "prompt" in event] == ["Prove cleanup ordering"]
                release.set()
                next_turn = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")
                    and event["content"]["request_id"] == submitted["request_id"])
        finally:
            release.set()
            terminal = (await running)[-1]
        assert terminal["content"]["status"] == "success"
        assert (await db.get_client_submission(sid, "pending-proof"))["native_inputs"][0]["state"] == "accepted"
        assert next_turn[-1]["content"]["status"] == "success"


@pytest.mark.parametrize("closure", ["stop", "revocation", "deadline"])
async def test_acp_config_waiting_for_write_lock_cannot_outlive_authority(acp_installation, closure):
    _, _, work, _ = acp_installation
    bound, release = asyncio.Event(), asyncio.Event()
    authorized = True
    evidence = []

    async def check():
        if not authorized:
            raise PermissionError("fixture authorization revoked")

    async def record(item):
        evidence.append(item)
        if item.thread_id is not None:
            bound.set()
            await release.wait()

    run = get_harness(BACKEND).create_run(RunConfig(model="different-model", mcp_servers=[], authorize_spawn=check))
    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    starting = asyncio.create_task(run.start("Should stay unwritten", str(work)))
    try:
        await asyncio.wait_for(bound.wait(), 3)
        # Hold the original writer while the validated ACP config frame queues.
        async with run._write_lock:
            release.set()
            await asyncio.sleep(0)
            if closure == "stop":
                run.close_admission()
            elif closure == "revocation":
                authorized = False
            else:
                run.bind_turn_deadline(time.monotonic() - 1)
        expected = {"stop": RuntimeError, "revocation": PermissionError, "deadline": HarnessDeadlineExceeded}[closure]
        with pytest.raises(expected):
            await asyncio.wait_for(starting, 3)
    finally:
        release.set()
        await run.stop()
        await asyncio.gather(starting, return_exceptions=True)
    assert [frame["method"] for frame in _wire(work) if frame.get("method")] == ["initialize", "session/new", "session/close"]
    assert all(item.state == "not_sent" and item.rpc_id is None for item in evidence)


@pytest.mark.parametrize("prompt,expected", [("fixture permission", "success"), ("fixture unknown request", "failed")])
async def test_acp_server_requests_fail_closed(acp_installation, prompt, expected):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "policy", prompt)
        assert frames[-1]["content"]["status"] == expected, frames
        if expected == "success":
            assert any(frame.get("response") == {"outcome": {"outcome": "cancelled"}} for frame in _wire(work))
        else:
            assert any(frame.get("code") == -32601 for frame in _wire(work))


async def test_provider_auth_refusal_uses_host_sign_in_guidance(acp_installation):
    boot, db, work, agent_id = acp_installation
    (work / "auth-required").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "login", "Hello")
        terminal = frames[-1]["content"]
        assert terminal["code"] == terminal["provider_code"] == "auth_error", frames
        assert "running agy as the account that runs the Octopus service" in terminal["message"]
        assert not [frame for frame in _wire(work) if frame.get("method") == "session/prompt"]
        assert (await db.get_client_submission(sid, "login"))["native_inputs"][0]["state"] == "not_sent"


async def test_generic_rpc_error_preserves_code_without_exposing_structured_credential(acp_installation):
    boot, db, work, agent_id = acp_installation
    (work / "unavailable").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "unavailable", "Hello")
        terminal = frames[-1]["content"]
        assert terminal["code"] == "preparation_failed" and terminal["provider_code"] == "-32000"
        visible = json.dumps([frames, await db.load_messages(sid)])
        assert "Workspace unavailable" in visible and "Retry from a workspace" in visible
        assert "fixture-opaque-provider-value-391a" not in visible
        assert not any(event.get("method") == "session/prompt" for event in _wire(work))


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
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture")
        terminal = (await _turn(address, sid, "configured", "Use the selected model"))[-1]
        assert terminal["content"]["status"] == "success", terminal
        assert [event["model"] for event in _wire(work) if "prompt" in event] == ["fixture"]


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


async def test_acp_config_drift_at_last_authority_check_leaves_prompt_unsent(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = db.require_run_authority
    replace_config = AntigravityDriver._replace_config
    drift_seen = asyncio.Event()

    def observe_config(driver, result):
        replace_config(driver, result)
        if driver._config_value("model") == "drifted":
            drift_seen.set()

    async def authorize(*args):
        await original(*args)
        row = await db.get_client_submission(sid, "drift")
        if row and row["native_inputs"] and row["native_inputs"][0]["state"] == "unknown":
            if not (work / "release-config-drift").exists():
                (work / "release-config-drift").touch()
                await asyncio.wait_for(drift_seen.wait(), 3)

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture")
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        (work / "drift-before-prompt").touch()
        monkeypatch.setattr(AntigravityDriver, "_replace_config", observe_config)
        monkeypatch.setattr(db, "require_run_authority", authorize)
        terminal = (await _turn(address, sid, "drift", "Must stay unsent"))[-1]["content"]
        assert terminal["status"] == "failed" and "changed the selected model" in terminal["message"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello"]
        proof, = (await db.get_client_submission(sid, "drift"))["native_inputs"]
        assert proof["state"] == "rejected" and proof["acceptance_source"] is None
        (work / "drift-before-prompt").unlink()
        frames = await _turn(address, sid, "after-drift", "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False, True]
        task, = await db.list_bg_tasks_for_session(sid)
        assert task["description"] == "current tool"


@pytest.mark.parametrize("phase", ["before", "commit"])
async def test_stop_during_acp_reservation_leaves_prompt_unsent(acp_installation, monkeypatch, phase):
    boot, db, work, agent_id = acp_installation
    record, commit = db.record_native_input, db.conn.commit
    entered, release = asyncio.Event(), asyncio.Event()
    writer = None
    managers = []

    async def watch_reservation(session, request, evidence, **kwargs):
        nonlocal writer
        if writer is None and evidence.state == "unknown":
            writer = asyncio.current_task()
            if phase == "before":
                entered.set()
                await release.wait()
        await record(session, request, evidence, **kwargs)

    async def gated_commit():
        target = phase == "commit" and writer is not None and db._write_owner is writer and not entered.is_set()
        await commit()
        if target:
            entered.set()
            await release.wait()

    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        monkeypatch.setattr(db, "record_native_input", watch_reservation)
        monkeypatch.setattr(db.conn, "commit", gated_commit)
        async with connect(address) as socket:
            await _send(socket, sid, "stop-before-write", "Must stay unsent")
            stop = None
            try:
                await asyncio.wait_for(entered.wait(), 3)
                # Exercise the Owner's Stop after ingress authorization. WS
                # token revalidation itself waits for the database writer.
                stop = asyncio.create_task(managers[0].interrupt(sid))
                assert writer is not None
                async with asyncio.timeout(3):
                    while not writer.cancelling():
                        await asyncio.sleep(.01)
            finally:
                release.set()
                if stop is not None:
                    assert await stop
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello"]
        proof, = (await db.get_client_submission(sid, "stop-before-write"))["native_inputs"]
        assert proof["state"] == ("rejected" if phase == "commit" else "not_sent")
        assert proof["acceptance_source"] is None
        frames = await _turn(address, sid, "after-stop", "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False, True]


async def test_uncertain_native_history_preserves_tool_gate_after_repeated_restart(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "conflict", "fixture executor conflict")
        assert frames[-1]["content"]["status"] == "failed", frames
    async with boot() as (_, address):
        assert (await _turn(address, sid, "retry-text", "Only text"))[-1]["content"]["status"] == "success"
    async with boot() as (_, address):
        frames = await _turn(address, sid, "replay", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success", frames
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False]
        assert not await db.list_bg_tasks_for_session(sid)
        results = [frame for frame in frames if frame["type"] == "tool_result"]
        assert len(results) == 2 and all(frame["runtime_metadata"]["receipt"] is None for frame in results)


async def test_stop_between_authenticated_http_mcp_request_and_dispatch_prevents_effect(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = db.require_run_authority
    entered, release = asyncio.Event(), asyncio.Event()
    tool_scope = None

    async def authorize(*args):
        nonlocal tool_scope
        await original(*args)
        if (scope := current_scope()) is not None and scope.run_lease_id is not None:
            tool_scope = scope
            entered.set()
            await release.wait()

    monkeypatch.setattr(db, "require_run_authority", authorize)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "mcp-stop", "fixture tools")
            try:
                frames = await _events(socket, lambda event: event["type"] == "attempt_started")
                await asyncio.wait_for(entered.wait(), 5)
                assert tool_scope is not None and scope_is_live(tool_scope)
                await _stop(socket, sid, frames)
                async with asyncio.timeout(5):
                    while scope_is_live(tool_scope):
                        await asyncio.sleep(0)
            finally:
                release.set()
            suffix = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert suffix[-1]["content"]["status"] == "interrupted"
        assert not await db.list_bg_tasks_for_session(sid)
        assert all(not (event.get("runtime_metadata") or {}).get("receipt") for event in suffix)


async def test_acp_eof_closes_mcp_admission_before_awaiting_trailing_output(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    authorize, deliver = db.require_run_authority, HarnessRun._deliver_output
    authorization_entered, release_tool = asyncio.Event(), asyncio.Event()
    trailing_output, release_tail = asyncio.Event(), asyncio.Event()
    tool_scope = None

    async def hold_tool(*args):
        nonlocal tool_scope
        await authorize(*args)
        if (scope := current_scope()) is not None and scope.run_lease_id is not None:
            tool_scope = scope
            authorization_entered.set()
            await release_tool.wait()

    async def hold_tail(run, output, context):
        if any(event.type == "text" and event.content == "Text held through EOF" for event in output.events):
            assert context is not None
            trailing_output.set()
            await release_tail.wait()
        await deliver(run, output, context)

    monkeypatch.setattr(db, "require_run_authority", hold_tool)
    monkeypatch.setattr(HarnessRun, "_deliver_output", hold_tail)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        turn = asyncio.create_task(_turn(address, sid, "mcp-eof", "fixture tool at EOF"))
        try:
            await asyncio.wait_for(authorization_entered.wait(), 5)
            assert tool_scope is not None and scope_is_live(tool_scope)
            (work / "close-mcp-stdout").touch()
            await asyncio.wait_for(trailing_output.wait(), 5)
            release_tool.set()
            async with asyncio.timeout(5):
                while (call := next((entry for entry in _wire(work) if entry.get("mcp") == "tool at EOF"), None)) is None:
                    await asyncio.sleep(.01)
            assert not call["accepted"]
            assert not scope_is_live(tool_scope)
            assert await db.list_bg_tasks_for_session(sid) == []
        finally:
            release_tool.set()
            release_tail.set()
            await turn
        frames = turn.result()
        assert frames[-1]["content"]["status"] == "failed"
        assert any(event["type"] == "assistant_text" and event["content"] == "Text held through EOF" for event in frames)


async def test_acp_ask_routes_original_question_and_answer_over_mcp(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "ask", "fixture ask")
            events = await _events(socket, lambda event: event["type"] == "question_request")
            question = events[-1]
            reply = await client.post(f"/api/sessions/{sid}/questions/{question['question_id']}/answer",
                                      json={"answers": [{"text": "Approved fixture answer"}]})
            assert reply.status_code == 200, reply.text
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == "success", tail[-1]
            assert any(event["type"] == "tool_result" and "Approved fixture answer" in event["output"] for event in tail)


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
            "Antigravity sub-agent", "Antigravity background task",
        }
        helper = next(event for event in frames if event["type"] == "tool_use" and event["tool"] == "run_subagent")
        assert helper["input"]["_acp"]["locations"] == [{"path": "/worktree/demo"}]
        assert helper["input"]["_acp"]["kind"] == "execute"
        async with db.transaction(write=False) as tx:
            assert [row[0] for row in await tx.fetch_all("SELECT id FROM sessions")] == [sid]
        assert await db.list_bg_tasks_for_session(sid) == []
