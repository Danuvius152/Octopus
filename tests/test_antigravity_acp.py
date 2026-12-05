"""Antigravity through real REST, WS, SQLite, ACP pipes and MCP dispatch."""

import asyncio
import hashlib
import json
import logging
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from websockets.asyncio.client import connect

from server import fork_git, fork_helpers, mcp_http, process_groups
from server.agent_manager import AgentManager
from server.agent_memory import agent_memory_dir
from server.app_agent import AppAgentManager
from server.applications import ApplicationManager, app_scope_token, data_dir_for
from server.bg_tasks import BgTaskManager
from server.config import settings
from server.database import Database
from server.db.base import DatabaseBusy
from server.db.schema import CURRENT_VERSION
from server.db.transaction import Transaction
from server.delegations import DelegationManager
from server.deps import get_session_manager, set_user_manager
from server.harness import (
    HarnessOneshotError,
    OneShotContext,
    RunConfig,
    antigravity_acp,
    get_harness,
)
from server.harness import harness as harness_module
from server.harness import run as run_module
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.driver import SteerNotAccepted
from server.harness.events import HarnessDeadlineExceeded
from server.harness.model_settings import model_settings_for
from server.harness.profile import PARSER_TEXT
from server.harness.run import HarnessRun
from server.mcp_identity import (
    McpInputGate,
    current_scope,
    mcp_input_gate,
    mint,
    register_run,
    revoke_run,
    scope_is_live,
    verify,
)
from server.mcp_servers.connectors import _shared as connector_resources
from server.portability import export_account, import_account
from server.process_groups import group_exists
from server.research.manager import ResearchManager
from server.routers import (
    agents,
    applications,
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
from server.session_results import LiveReply
from server.sessions import SessionManager, owner_runtime
from server.sessions.fork_directory import fork_copy_root
from server.sessions.runtime_types import SessionOwnerUnavailable
from server.showme_ai import resolve_showme_reference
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
def acp_peer(tmp_path, monkeypatch):
    fixture = Path(__file__).with_name("_fixtures") / "fake_agy.py"
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\n" + fixture.read_text())
    binary.chmod(0o700)
    monkeypatch.setattr(settings, "antigravity_cli_binary", str(binary))
    work = tmp_path / "work"
    work.mkdir()
    return work


@pytest.fixture
async def acp_installation(acp_peer, tmp_path, monkeypatch, request):
    work = acp_peer
    if getattr(request, "param", None) == "portable":
        config, _ = installation_settings(tmp_path)
        config.db_path = str(tmp_path / "product.sqlite")
        config.antigravity_cli_binary = settings.antigravity_cli_binary
        for key, value in config.model_dump().items():
            monkeypatch.setattr(settings, key, value)
    db = Database(str(tmp_path / "product.sqlite"))
    await db.initialize()
    account, token = await create_account(db, extra_roots=[work])
    agent = await db.get_system_agent(user_id=account["id"])
    await db.update_agent(agent["id"], backend=BACKEND)
    await AgentManager(db).create_agent(name="Fixture helper", backend=BACKEND, user_id=account["id"])
    @asynccontextmanager
    async def boot(observe_manager=None, *, database=db, with_applications=False):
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
        app_routes = ()
        if with_applications:
            app_manager = ApplicationManager()
            app_agent = AppAgentManager()
            app_manager.bind(manager, database)
            app_agent.bind(manager, database, app_manager)
            monkeypatch.setattr(applications, "_manager", app_manager)
            monkeypatch.setattr(applications, "app_agent_manager", app_agent)
            app_routes = (applications.router, applications.static_router)
        api = await start_callback_api(
            sessions.router, ws.router, bg_tasks.router, research.router, questions.router, delegations.router,
            backends.router, agents.router, files.router, *app_routes, websocket=True,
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
            if with_applications:
                app_agent.shutdown()
                app_manager.shutdown()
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


async def _send(socket, session, request, prompt, *, backend=BACKEND):
    await socket.send(json.dumps({"type": "send_message", "session_id": session, "client_request_id": request,
                                  "content": prompt, "expected_backend": backend}))


async def _events(socket, done):
    frames = []
    async with asyncio.timeout(10):
        while True:
            event = json.loads(await socket.recv())
            frames.append(event)
            if done(event):
                return frames


async def _turn(address, session, request, prompt, *, match_request=False):
    accepted_id = None
    terminals = set()

    def done(event):
        nonlocal accepted_id
        terminal = event["type"] == "result" and event.get("terminal")
        if not match_request:
            return terminal
        if event.get("session_id") != session:
            return False
        if terminal:
            terminals.add(event["request_id"])
        if event["type"] == "submission" and event.get("client_request_id") == request:
            assert event["accepted"], event
            accepted_id = event["request_id"]
        return accepted_id in terminals

    async with connect(address) as socket:
        await _send(socket, session, request, prompt)
        frames = await _events(socket, done)
    if match_request:
        frames = [event for event in frames if event.get("session_id") in (None, session)
                  and event.get("request_id") in (None, accepted_id)]
        # Terminal publication and the submit receipt can arrive in either order.
        terminal, = [event for event in frames if event["type"] == "result" and event.get("terminal")]
        frames.remove(terminal)
        frames.append(terminal)
    return frames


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
    acp_installation, managed_acp_profile, opening_success, answer,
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
    "invalid-after-boundary", "no-close-capability", "load-disabled", "no-load-capability", "compaction-only",
])
async def test_antigravity_rewind_requires_opening_installation(acp_installation, scenario):
    boot, db, work, agent_id = acp_installation
    can_verify = scenario not in {"no-close-capability", "load-disabled", "no-load-capability"}
    async with boot() as (client, address):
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
        async with boot() as (client, _):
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
    async with boot(managers.append) as (client, address):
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

    async with boot(managers.append) as (client, address), connect(address) as socket:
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
    async with boot(managers.append) as (client, address):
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
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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


@pytest.mark.parametrize("advertisement", ["advertise-compact", "advertise-compact-before-resume"])
async def test_antigravity_reports_clean_compact_return_without_claiming_effect(acp_installation, advertisement):
    boot, _, work, agent_id = acp_installation
    (work / advertisement).touch()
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
            assert detail["can_compact"] is True and detail["compact_unavailable_reason"] is None
            assert detail["can_observe_context"] is False and detail["context_state"] is None

            operation = {"expected_backend": BACKEND, "operation": {"kind": "compact"}}
            http = await client.post(endpoint, json={**operation, "client_request_id": "compact-http"})
            assert http.status_code == 200, http.text
            assert http.json()["accepted"] is True
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            outcome = frames[-1]["content"]
            assert outcome["operation"] == "compact"
            assert outcome["status"] == "failed" and outcome["code"] == "compact_unconfirmed"
            assert outcome["compact"]["effect"] == "unknown" and outcome["compact"]["request_returned"] is True
            assert not outcome["compact"].get("command_completed")
            assert outcome.get("final_answer") is None
            assert not any((event.get("context_state") or {}).get("sample") for event in frames)
            assert (await client.get(f"{endpoint}/compact-http")).json()["outcome"] == outcome
    async with boot() as (client, address):
        history = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        persisted, = [row["content"] for row in history if row["type"] == "result"
                      and row["content"]["operation"] == "compact"]
        assert persisted == outcome
        export = (await client.get(f"/api/sessions/{sid}/message-export")).json()["messages"]
        assert any(row["type"] == "result" and row["content"] == outcome for row in export)
        later = await _turn(address, sid, "next", "fixture tools")
        assert later[-1]["content"]["status"] == "success"
        assert not any(event.get("code") == "resume_tools_restricted" for event in later)
    wire = _wire(work)
    assert [frame["prompt"] for frame in wire if "prompt" in frame] == [
        "fixture context usage", "/compact", "fixture tools",
    ]
    assert [frame["mcp"] for frame in wire if frame.get("accepted") and "mcp" in frame] == ["current tool"]
    params, = [frame["compact_params"] for frame in wire if "compact_params" in frame]
    assert params == {"sessionId": NATIVE_SESSION, "prompt": [{"type": "text", "text": "/compact"}]}
    assert not any(frame.get("method") == "session/compact" for frame in wire)


async def test_antigravity_persists_compaction_timeline_without_attributing_automatic_completion(acp_installation):
    boot, _, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "first", "fixture compaction observations")
        assert first[-1]["content"]["status"] == "success"
        ordinary, = [event for event in first if event["type"] == "assistant_text"
                     and event["content"] == "Ordinary reply after compaction"]
        initial = [event for event in first if event["type"] == "native_compaction"]
        assert [event["content"] for event in initial if event["content"]["compaction_id"] != "redacted"] == [
            {"compaction_id": "single", "during_resume": False, "mode": "update", "status": "completed"},
            {"compaction_id": "stream", "during_resume": False, "mode": "append",
             "block": {"type": "text", "text": "First "}},
            {"compaction_id": "stream", "during_resume": False, "mode": "update", "status": "in_progress"},
            {"compaction_id": "stream", "during_resume": False, "mode": "append",
             "block": {"type": "text", "text": "tail"}},
            {"compaction_id": "stream", "during_resume": False, "mode": "update", "status": "in_progress",
             "summary": [{"type": "text", "text": "Replacement"}]},
            {"compaction_id": "stream", "during_resume": False, "mode": "append",
             "block": {"type": "text", "text": " more."}},
            {"compaction_id": "stream", "during_resume": False, "mode": "update", "status": "cancelled",
             "summary": None},
        ]
        redacted = [event for event in initial if event["content"]["compaction_id"] == "redacted"]
        assert redacted[0]["seq"] < ordinary["seq"]
        summary = "".join(event["content"]["block"]["text"] for event in redacted)
        assert "synthetic-private-chunk-witness" not in str(first)
        assert "[redacted]" in summary and "Summary tail" in summary
        (work / "replay-public-compaction").touch()
        (work / "compact-prompt-result").write_text("automatic")
        async with connect(address) as socket:
            submitted = await client.post(f"/api/sessions/{sid}/submissions", json={
                "expected_backend": BACKEND, "client_request_id": "compact", "operation": {"kind": "compact"},
            })
            assert submitted.json()["accepted"] is True
            later = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        observations = [event for event in later if event["type"] == "native_compaction"]
        assert [event["content"] for event in observations] == [
            {"compaction_id": "stream", "during_resume": True, "mode": "update", "status": "cancelled",
             "summary": [{"type": "text", "text": "Replay replacement"}]},
            {"compaction_id": "automatic", "during_resume": False, "mode": "update", "status": "completed"},
        ]
        outcome = later[-1]["content"]
        assert outcome["code"] == "compact_unconfirmed"
        assert outcome["compact"]["effect"] == "unknown" and outcome["compact"]["request_returned"] is True
        assert not outcome["compact"].get("command_completed") and outcome.get("final_answer") is None
    expected = [(event["seq"], event["content"]) for event in initial + observations]
    async with boot() as (client, _):
        for endpoint in ("?view=browser", "/message-export"):
            reply = await client.get(f"/api/sessions/{sid}{endpoint}")
            assert reply.status_code == 200, reply.text
            saved = [row for row in reply.json()["messages"] if row["type"] == "native_compaction"]
            assert [(row["seq"], row["content"]) for row in saved] == expected
            assert all(row["runtime_metadata"]["record"]["source"]["session_id"] == NATIVE_SESSION for row in saved)
        raw = await client.get(f"/api/sessions/{sid}/transcript-export")
        assert raw.status_code == 200 and "Replay replacement" in raw.text
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        rows = exported.json()["messages"]
        original = next(row for row in rows if row["type"] == "native_compaction")
        large_body = {**original["content"], "summary": [{"type": "text", "text": "S" * (25 * 1024)}]}
        large = {**original, "seq": max(row["seq"] for row in rows) + 1, "content": large_body}
        copied = await client.post("/api/sessions/import", json={
            "name": "Compaction observations", "working_dir": str(work), "backend": BACKEND, "agent_id": agent_id,
            "typed_transcript": True, "messages": [*rows, large],
        })
        assert copied.status_code == 201, copied.text
        copied_endpoint = f"/api/sessions/{copied.json()['id']}"
        copied_page = await client.get(f"{copied_endpoint}/message-export")
        assert copied_page.status_code == 200, copied_page.text
        saved = [row["content"] for row in copied_page.json()["messages"] if row["type"] == "native_compaction"]
        assert saved == [*[content for _, content in expected], large_body]
        browser = await client.get(copied_endpoint, params={"view": "browser"})
        preview, = [row for row in browser.json()["messages"] if row["type"] == "native_compaction"
                    and row["body_state"] == "preview"]
        full = await client.get(preview["detail_ref"], params={"view": "browser"})
        assert full.status_code == 200 and full.json()["content"] == large_body
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.parametrize("advertisement", ["none", "withdrawn", "other-session"])
async def test_antigravity_compact_without_current_root_advertisement_is_unwritten(acp_installation, advertisement):
    boot, _, work, agent_id = acp_installation
    if advertisement == "withdrawn":
        (work / "advertise-compact").touch()
        (work / "withdraw-compact").touch()
    elif advertisement == "other-session":
        (work / "advertise-child-compact").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        endpoint = f"/api/sessions/{sid}/submissions"
        async with connect(address) as socket:
            await socket.send(json.dumps({"type": "send_message", "session_id": sid, "client_request_id": "compact-ws",
                                          "expected_backend": BACKEND, "operation": {"kind": "compact"}}))
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        outcome = events[-1]["content"]
        assert outcome["operation"] == "compact" and outcome["status"] == "failed"
        assert outcome["compact"]["effect"] == "not_applied"
        assert "request_returned" not in outcome["compact"]
        assert "did not advertise /compact" in outcome["message"]
        assert (await client.get(f"{endpoint}/compact-ws")).json()["outcome"] == outcome
    wire = _wire(work)
    assert [frame["prompt"] for frame in wire if "prompt" in frame] == ["Hello"]
    assert [frame["method"] for frame in wire if frame.get("method") == "session/resume"] == ["session/resume"]


async def test_invalid_compact_advertisement_revokes_eligibility_at_final_write(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    (work / "refresh-compact-advertisement").touch()
    invalid = asyncio.Event()
    receive, record = AntigravityDriver.receive_frame, db.record_native_input

    def receive_refresh(driver, io, frame, **kwargs):
        result = receive(driver, io, frame, **kwargs)
        if frame.get("params", {}).get("update", {}).get("availableCommands") == [{"name": "another"}, {}]:
            invalid.set()
        return result

    async def publish_refresh(session, request, evidence, **kwargs):
        await record(session, request, evidence, **kwargs)
        if evidence.kind == "compact" and evidence.state == "unknown" and not invalid.is_set():
            (work / "invalid-compact-refresh").touch()
            await asyncio.wait_for(invalid.wait(), 3)

    monkeypatch.setattr(AntigravityDriver, "receive_frame", receive_refresh)
    monkeypatch.setattr(db, "record_native_input", publish_refresh)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        await _turn(address, sid, "first", "Hello")
        async with connect(address) as socket:
            await socket.send(json.dumps({"type": "send_message", "session_id": sid, "client_request_id": "compact",
                                          "expected_backend": BACKEND, "operation": {"kind": "compact"}}))
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert invalid.is_set()
        outcome = events[-1]["content"]
        assert outcome["compact"]["effect"] == "not_applied"
        assert "did not advertise /compact" in outcome["message"]
    assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello"]


@pytest.mark.parametrize("native_result", ["eof", "cancelled", "error", "unexpected-tool", "orphan-tool-update", "permission-only"])
async def test_antigravity_compact_keeps_written_command_uncertain_after_native_failure(acp_installation, native_result):
    boot, db, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    (work / "compact-prompt-result").write_text(native_result)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        async with connect(address) as socket:
            response = await client.post(f"/api/sessions/{sid}/submissions", json={
                "expected_backend": BACKEND, "client_request_id": "compact", "operation": {"kind": "compact"},
            })
            assert response.json()["accepted"] is True
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        outcome = events[-1]["content"]
        assert outcome["operation"] == "compact"
        assert outcome["status"] == ("interrupted" if native_result == "cancelled" else "failed")
        assert outcome["compact"]["effect"] == "unknown"
        if native_result in {"unexpected-tool", "orphan-tool-update", "permission-only"}:
            assert outcome["compact"]["request_returned"] is True
            assert "tool activity" in outcome["compact"]["reason"]
            assert any(event["type"] == "tool_use" for event in events) == (native_result == "unexpected-tool")
            if native_result == "orphan-tool-update":
                terminal = next(row for row in await db.load_messages(sid)
                                if row["type"] == "result" and row["content"].get("request_id") == events[-1]["request_id"])
                exit_proof = terminal["tool_input"]["acp_resume_exit"]
                assert exit_proof["observations_complete"] is False and exit_proof["effects_settled"] is False
        else:
            assert "request_returned" not in outcome["compact"]
            assert outcome["native_status"] != "completed"
        later = await _turn(address, sid, "later", "fixture old tools")
        assert any(event.get("code") == "resume_tools_restricted" for event in later) == (native_result != "permission-only")
    assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello", "/compact", "fixture old tools"]
    if native_result == "permission-only":
        assert any(frame.get("compact_permission") == {"outcome": {"outcome": "cancelled"}} for frame in _wire(work))


async def test_compact_return_with_failed_ack_is_readable_and_keeps_resume_risk(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    (work / "advertise-compact").touch()
    record = db.record_native_input
    failed = False

    async def fail_compact_ack(session, request, evidence, **kwargs):
        nonlocal failed
        if evidence.kind == "compact" and evidence.state == "accepted":
            failed = True
            raise RuntimeError("Fixture lost the compact ACK write")
        await record(session, request, evidence, **kwargs)

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        monkeypatch.setattr(db, "record_native_input", fail_compact_ack)
        submit = f"/api/sessions/{sid}/submissions"
        async with connect(address) as socket:
            admitted = await client.post(submit, json={
                "expected_backend": BACKEND, "client_request_id": "compact", "operation": {"kind": "compact"},
            })
            assert admitted.json()["accepted"] is True
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert failed
        outcome = terminal["content"]
        assert outcome["recording_integrity"] == "incomplete"
        assert outcome["compact"]["effect"] == "unknown" and "request_returned" not in outcome["compact"]
        assert (await client.get(f"{submit}/compact")).json()["outcome"] == outcome
        proof = (await db.get_client_submission(sid, "compact"))["native_inputs"][0]
        assert (proof["state"], proof["stop_reason"]) == ("unknown", None)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
        for suffix in ("?view=browser", "/message-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert any(row["type"] == "result" and row["content"] == outcome for row in response.json()["messages"])
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        assert verify_main(backup) == CURRENT_VERSION


async def test_compaction_summary_redaction_survives_replacements_and_gaps(acp_installation):
    boot, _, work, agent_id = acp_installation
    hidden = ("synthetic-replacement-witness", "synthetic-gap-witness", "Cannot append across an uncollected replacement")
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "redaction", "fixture compaction redaction gaps")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert not any(value in json.dumps(live) for value in hidden)
        assert live[0]["summary"] == [{"type": "text", "text": "[redacted]"}]
        assert any(patch.get("block", {}).get("text", "").endswith("Visible suffix") for patch in live)
        assert live[-3] == {"compaction_id": "redaction", "during_resume": False, "mode": "update",
                            "status": "completed", "summary": None, "summary_incomplete": True}
        assert live[-2]["status"] == "completed" and "meta" not in live[-2]
        assert live[-2]["summary"] == [{"type": "text", "text": "Safe replacement"}]
        assert live[-1]["block"] == {"type": "text", "text": " and append."}
    async with boot() as (client, _):
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert not any(value in response.text for value in hidden)
            assert "Safe replacement" in response.text and "summary_incomplete" in response.text


@pytest.mark.parametrize("status", ["missing", "non-string"])
async def test_compaction_summary_invalid_status_on_replacement_breaks_continuity(acp_installation, status):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "malformed", f"fixture compaction malformed replacement {status}")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert [patch["mode"] for patch in live] == ["update", "update", "append"]
        assert [patch["summary"][0]["text"] for patch in live[:2]] == ["Last valid summary", "Valid replacement"]
        assert live[-1]["block"]["text"] == " with append."
    async with boot() as (client, _):
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert "Ignored append after malformed replacement" not in response.text
            assert "Valid replacement" in response.text and " with append." in response.text


async def test_compaction_summary_retirement_keeps_replacement_before_buffered_tail(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "closing-compaction", "fixture native command compaction close")
        assert events[-1]["content"]["status"] == "success"
        live = [(event["seq"], event["content"]) for event in events if event["type"] == "native_compaction"]
        assert [patch for _, patch in live] == [
            {"compaction_id": "closing", "during_resume": False, "mode": "update", "status": "completed",
             "summary": [{"type": "text", "text": "Replacement while closing"}]},
            {"compaction_id": "closing", "during_resume": False, "mode": "append",
             "block": {"type": "text", "text": " with final tail [redacted]"}},
        ]
        assert live[0][0] < live[1][0]
    async with boot() as (client, _):
        response = await client.get(f"/api/sessions/{sid}?view=browser")
        assert response.status_code == 200, response.text
        rows = [row for row in response.json()["messages"] if row["type"] == "native_compaction"]
        assert [(row["seq"], row["content"]) for row in rows] == live


async def test_compaction_summary_resume_gap_blocks_appends_until_replacement(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        (work / "compaction-resume-gap").touch()
        events = await _turn(address, sid, "resume", "Continue")
        live = [event["content"] for event in events if event["type"] == "native_compaction"]
        assert [patch["mode"] for patch in live] == ["update", "update", "append"]
        assert [patch["summary"][0]["text"] for patch in live[:2]] == ["Retained resume summary", "Resumed replacement"]
        assert live[-1]["block"]["text"] == " with new suffix"
        for suffix in ("?view=browser", "/message-export", "/transcript-export"):
            response = await client.get(f"/api/sessions/{sid}{suffix}")
            assert response.status_code == 200, response.text
            assert "synthetic-resume-gap-witness" not in response.text


async def test_antigravity_session_only_usage_stays_unattributed_across_cold_resume(acp_installation, monkeypatch):
    from server import monitor

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    boot, db, work, agent_id = acp_installation
    (work / "replay-context-usage").touch()
    async with boot() as (client, address):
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

    async with boot() as (client, address):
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
    async with boot() as (client, _):
        reloaded = (await client.get(endpoint, params={"view": "browser"})).json()
        assert reloaded["model"] == "fixture-next" and reloaded["claude_session_id"] == NATIVE_SESSION
        assert reloaded["can_observe_context"] is False and reloaded["context_state"] is None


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
        assert [(frame["session_cwd"], frame["process_cwd"]) for frame in frames if "session_cwd" in frame] == [
            (str(work), str(work)), (str(work), str(work)),
        ]
        assert all(not frame.get("names") for frame in frames)
        assert all("prompt" not in frame for frame in frames)


async def test_antigravity_probe_retires_without_unnegotiated_close(acp_installation):
    boot, _, work, _ = acp_installation
    (work / "no-close-capability").touch()
    async with boot() as (client, _):
        response = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(work), "model": ""})
        assert response.status_code == 200, response.text
        assert response.json()["models_verified"] is True
        frames = _wire(work)
        assert [frame["method"] for frame in frames if "method" in frame] == ["initialize", "session/new"]
        assert not group_exists(frames[0]["pid"])


async def test_antigravity_model_catalog_does_not_assign_host_effort_to_a_different_model(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        catalog = await client.get(f"/api/backends/{BACKEND}/models", params={"session_id": sid, "model": "fixture-next"})
        assert catalog.status_code == 200, catalog.text
        body = catalog.json()
        assert body["default_model"] == "fixture" and body["default_reasoning_effort"] == "low"
        target = next(item for item in body["models"] if item["id"] == "fixture-next")
        assert target["reasoning_efforts"] == ["low", "high"]
        assert target["default_reasoning_effort"] is None


async def test_antigravity_catalog_previews_raw_changes_and_new_conversation_semantics(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id, reasoning_effort="high")
        assert (await _turn(address, sid, "first", "Keep this history"))[-1]["content"]["status"] == "success"
        await db.update_agent(agent_id, model="fixture", reasoning_effort="low")
        basis = {"expected_backend": BACKEND, "expected_configuration_version": 0}

        async def preview(mode, **settings):
            result = await client.get(f"/api/backends/{BACKEND}/models", params={
                "session_id": sid, "preview": json.dumps({"mode": mode, "settings": {**basis, **settings}}),
            })
            assert result.status_code == 200, result.text
            return result.json()["effective_configuration"]

        saved = await preview("saved")
        assert saved["model"] == {"value": "fixture", "source": "agent"}
        assert saved["reasoning_effort"] == {"value": "high", "source": "session"}
        cleared = await preview("update", reasoning_effort=None)
        assert cleared["reasoning_effort"] == {"value": "low", "source": "agent"}
        assert cleared["credential_id"] == {"value": None, "source": "host"}
        assert cleared["issue"] is None
        unsupported = await preview("update", model="fixture-alt")
        assert unsupported["issue"]["field"] == "reasoning_effort"
        assert "session /model" in unsupported["issue"]["message"]
        created = await preview("create", defaults_source="backend", model="fixture-alt")
        assert created["model"] == {"value": "fixture-alt", "source": "session"}
        assert created["reasoning_effort"] == {"value": None, "source": "host"}
        assert created["issue"] is None
        current = await client.get(f"/api/sessions/{sid}")
        assert current.json()["configuration_version"] == 0
        assert current.json()["reasoning_effort"] == "high"


async def test_antigravity_preview_rejects_conversation_archived_while_waiting_for_configuration(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, _):
        sid = await _conversation(client, work, agent_id)
        manager = managers[0]
        looked_up = asyncio.Event()
        get_session = manager.get_session

        def observe_lookup(session_id, user_id=None):
            session = get_session(session_id, user_id)
            if session_id == sid and session is not None:
                looked_up.set()
            return session

        monkeypatch.setattr(manager, "get_session", observe_lookup)
        async with db.configuration_lock:
            pending = asyncio.create_task(client.get(f"/api/backends/{BACKEND}/models", params={
                "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                    "expected_backend": BACKEND, "expected_configuration_version": 0,
                }}),
            }))
            await asyncio.wait_for(looked_up.wait(), 3)
            await asyncio.wait_for(manager.archive_session(sid, replace=False), 3)
        refused = await pending
        assert refused.status_code == 404, refused.text
        assert not _wire(work)


@pytest.mark.parametrize("backend", ["codex", "claude-code"])
async def test_plain_conversation_creation_uses_latest_agent_default(acp_installation, monkeypatch, backend):
    boot, db, work, agent_id = acp_installation
    managers = []
    await db.update_agent(agent_id, backend=backend)
    async with boot(managers.append) as (client, _):
        manager = managers[0]
        run_operation = manager._run_agent_operation

        async def change_defaults(id, operation):
            await db.update_agent(agent_id, model="latest-agent-default")
            return await run_operation(id, operation)

        monkeypatch.setattr(manager, "_run_agent_operation", change_defaults)
        response = await client.post("/api/sessions", json={"working_dir": str(work), "agent_id": agent_id})
        assert response.status_code == 201, response.text
        saved = response.json()
        assert saved["defaults_source"] == "agent" and saved["model"] is None
        assert (await db.get_agent(agent_id))["model"] == "latest-agent-default"


async def test_antigravity_preview_rejects_late_catalog_after_refresh(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        path = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
            "expected_backend": BACKEND, "expected_configuration_version": 0,
        }})}
        block = work / "block-discovery"
        block.touch()
        pending = asyncio.create_task(client.get(path, params=query))
        try:
            async with asyncio.timeout(3):
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            block.unlink()
            (work / "fixture-host-effort").write_text("high")
            latest = await client.get(path, params={**query, "refresh": "true"})
            assert latest.status_code == 200, latest.text
            assert latest.json()["effective_configuration"]["reasoning_effort"]["value"] == "high"
        finally:
            (work / "release-discovery").touch()
        delayed = await pending
        assert delayed.status_code == 503, delayed.text


async def test_antigravity_preview_refuses_agent_defaults_changed_during_discovery(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        await db.update_agent(agent_id, model="fixture", reasoning_effort="low")
        endpoint = f"/api/backends/{BACKEND}/models"
        query = {"session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
            "expected_backend": BACKEND, "expected_configuration_version": 0,
        }})}
        (work / "block-discovery").touch()
        pending = asyncio.create_task(client.get(endpoint, params=query))
        try:
            async with asyncio.timeout(3):
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            async with db.configuration_lock:
                await db.update_agent(agent_id, reasoning_effort="high")
        finally:
            (work / "release-discovery").touch()
        superseded = await pending
        assert superseded.status_code == 409, superseded.text
        current = await client.get(endpoint, params=query)
        assert current.status_code == 200, current.text
        assert current.json()["effective_configuration"]["reasoning_effort"] == {"value": "high", "source": "agent"}


async def test_antigravity_preview_rechecks_bearer_after_its_last_configuration_read(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, _):
        sid = await _conversation(client, work, agent_id)
        await db.update_agent(agent_id, model="fixture", reasoning_effort="low")
        token = client.headers["Authorization"].removeprefix("Bearer ")
        read = managers[0]._configuration_candidate
        reads = 0

        async def revoke_after_read(*args, **kwargs):
            nonlocal reads
            result = await read(*args, **kwargs)
            reads += 1
            if reads == 2:
                await UserManager(db).revoke_token(token)
            return result

        monkeypatch.setattr(managers[0], "_configuration_candidate", revoke_after_read)
        refused = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0, "reasoning_effort": None,
            }}),
        })
        assert reads == 2
        assert refused.status_code == 403, refused.text
        assert "effective_configuration" not in refused.json()


async def test_antigravity_save_shares_a_probe_without_inheriting_the_old_preview_version(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    harness = get_harness(BACKEND)
    discover = harness.discover_model_settings
    requests = 0
    joined = asyncio.Event()

    async def observe(*args, **kwargs):
        nonlocal requests
        if kwargs.get("model") == "fixture-next":
            requests += 1
            if requests == 2:
                joined.set()
        return await discover(*args, **kwargs)

    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(harness, "discover_model_settings", observe)
        endpoint = f"/api/sessions/{sid}"
        basis = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        settings = {"model": "fixture-next", "reasoning_effort": "low"}
        (work / "block-discovery").touch()
        preview = asyncio.create_task(client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {**basis, **settings}}),
        }))
        try:
            async with asyncio.timeout(3):
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            advanced = await client.patch(endpoint, json={**basis, "defaults_source": "backend"})
            assert advanced.status_code == 200, advanced.text
            saved = asyncio.create_task(client.patch(endpoint, json={
                **basis, **settings, "expected_configuration_version": 1,
            }))
            await asyncio.wait_for(joined.wait(), 3)
        finally:
            (work / "release-discovery").touch()
        delayed, response = await asyncio.gather(preview, saved)
        assert delayed.status_code == 409, delayed.text
        assert response.status_code == 200, response.text
        assert response.json()["configuration_version"] == 2
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == 1


@pytest.mark.parametrize("reply", [
    "snapshot", "rpc", "superseded-defaults", "new-default-is-target",
    "target-confirmed-then-changed-before-publication", "target-confirmed-then-changed-after-publication",
])
async def test_antigravity_save_rejects_a_model_disconfirmed_before_commit(acp_installation, monkeypatch, reply):
    boot, db, work, agent_id = acp_installation
    at_commit, release = asyncio.Event(), asyncio.Event()
    update = db.update_session_field

    async def hold(*args, **kwargs):
        if kwargs.get("verify_configuration") is not None:
            at_commit.set()
            await release.wait()
        return await update(*args, **kwargs)

    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(db, "update_session_field", hold)
        path = f"/api/sessions/{sid}"
        settings = {"expected_backend": BACKEND, "expected_configuration_version": 0,
                    "model": "fixture-next", "reasoning_effort": "low"}
        pending = asyncio.create_task(client.patch(path, json=settings))
        try:
            await asyncio.wait_for(at_commit.wait(), 3)
            (work / "refuse-model-change").write_text(reply)
            catalog_path = f"/api/backends/{BACKEND}/models"
            target_confirmed = reply == "new-default-is-target" or reply.startswith("target-confirmed-")
            interleaved = reply == "superseded-defaults" or target_confirmed

            async def change_default_again():
                (work / "fixture-host-model").write_text("different-model")
                changed = await client.get(catalog_path, params={"session_id": sid, "model": "", "refresh": "true"})
                assert changed.status_code == 200 and changed.json()["default_model"] == "different-model", changed.text

            if interleaved:
                (work / "fixture-host-effort").write_text("high")
                (work / "block-discovery").touch()
            refresh = asyncio.create_task(client.get(catalog_path, params={
                "session_id": sid, "model": "fixture-next", "refresh": "true",
            }))
            try:
                if interleaved:
                    async with asyncio.timeout(3):
                        while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                            await asyncio.sleep(.01)
                    (work / "block-discovery").unlink()
                    (work / "fixture-host-effort").unlink()
                    if target_confirmed:
                        (work / "fixture-host-model").write_text("fixture-next")
                    other = await client.get(catalog_path, params={"session_id": sid, "model": ""})
                    assert other.status_code == 200 and other.json()["default_reasoning_effort"] == "low", other.text
                    if target_confirmed:
                        assert other.json()["default_model"] == "fixture-next"
                    if reply == "target-confirmed-then-changed-before-publication":
                        await change_default_again()
            finally:
                if interleaved:
                    (work / "release-discovery").touch()
                latest = await refresh
        finally:
            release.set()
            refused = await pending
        assert refused.status_code == 409, refused.text
        assert (await client.get(path)).json()["configuration_version"] == 0
        if target_confirmed:
            assert latest.status_code == 503, latest.text
            if reply == "target-confirmed-then-changed-after-publication":
                await change_default_again()
            (work / "refuse-model-change").unlink()
            retry = await client.patch(path, json=settings)
            assert retry.status_code == 200 and retry.json()["model"] == "fixture-next", retry.text
            return
        assert latest.status_code == 200, latest.text
        assert latest.json()["selected_model_verified"] is False
        assert latest.json()["default_model"] == "fixture" and latest.json()["default_reasoning_effort"] == "low"
        draft = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": settings}),
        })
        assert draft.status_code == 200, draft.text
        assert draft.json()["effective_configuration"]["issue"]["field"] == "model"
        retry = await client.patch(path, json=settings)
        assert retry.status_code == 400 and "model from session override" in retry.text, retry.text


async def test_antigravity_target_refusal_survives_default_change_during_final_authorization(acp_installation, monkeypatch):
    from server import deps

    boot, _, work, agent_id = acp_installation
    harness = get_harness(BACKEND)
    discover = harness.discover_model_settings
    resolve = deps.resolve_viewer_run_authority
    entered, release = asyncio.Event(), asyncio.Event()
    held_task = None

    async def receive_catalog(*args, **kwargs):
        nonlocal held_task
        result = await discover(*args, **kwargs)
        if kwargs.get("refresh") and result.selected_model_verified is False:
            held_task = asyncio.current_task()
        return result

    async def hold_authorization(*args, **kwargs):
        if asyncio.current_task() is held_task:
            entered.set()
            await release.wait()
        return await resolve(*args, **kwargs)

    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id, model="fixture-next", reasoning_effort="low")
        monkeypatch.setattr(harness, "discover_model_settings", receive_catalog)
        monkeypatch.setattr(deps, "resolve_viewer_run_authority", hold_authorization)
        (work / "refuse-model-change").write_text("rpc")
        endpoint = f"/api/backends/{BACKEND}/models"
        pending = asyncio.create_task(client.get(endpoint, params={
            "session_id": sid, "model": "fixture-next", "refresh": "true",
        }))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            (work / "fixture-host-effort").write_text("high")
            newer = await client.get(endpoint, params={"session_id": sid, "model": ""})
            assert newer.status_code == 200 and newer.json()["default_reasoning_effort"] == "high", newer.text
        finally:
            release.set()
            denied = await pending
        assert denied.status_code == 200, denied.text
        body = denied.json()
        assert body["selected_model_verified"] is False and body["default_reasoning_effort"] == "high"
        assert body["models"] == [] and body["models_verified"] is False
        probes = sum(frame.get("method") == "session/new" for frame in _wire(work))
        saved = await client.get(endpoint, params={
            "session_id": sid, "preview": json.dumps({"mode": "saved", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0,
            }}),
        })
        assert saved.status_code == 200, saved.text
        issue = saved.json()["effective_configuration"]["issue"]
        assert issue["field"] == "model" and "session override" in issue["message"]
        assert sum(frame.get("method") == "session/new" for frame in _wire(work)) == probes


@pytest.mark.parametrize("create", [False, True])
async def test_antigravity_save_rejects_default_evidence_superseded_before_commit(acp_installation, monkeypatch, create):
    boot, db, work, agent_id = acp_installation
    at_commit, release = asyncio.Event(), asyncio.Event()
    method = "save_session" if create else "update_session_field"
    write = getattr(db, method)

    async def hold(*args, **kwargs):
        if kwargs.get("verify_configuration") is not None:
            at_commit.set()
            await release.wait()
        return await write(*args, **kwargs)

    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(db, method, hold)
        path = f"/api/sessions/{sid}"
        if create:
            pending = asyncio.create_task(client.post("/api/sessions", json={
                "working_dir": str(work), "agent_id": agent_id, "backend": BACKEND, "model": "fixture",
            }))
        else:
            pending = asyncio.create_task(client.patch(path, json={
                "expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture",
            }))
        try:
            await asyncio.wait_for(at_commit.wait(), 4)
            (work / "fixture-host-effort").write_text("high")
            refreshed = await client.get(f"/api/backends/{BACKEND}/models", params={
                "session_id": sid, "model": "fixture", "refresh": "true",
            })
            assert refreshed.status_code == 200, refreshed.text
            assert refreshed.json()["default_reasoning_effort"] == "high"
        finally:
            release.set()
        refused = await pending
        assert refused.status_code == 409, refused.text
        assert (await client.get(path)).json()["configuration_version"] == 0
        assert len(await db.load_sessions()) == 1


@pytest.mark.parametrize("resource", ["sessions", "agents"])
@pytest.mark.parametrize("create", [False, True])
async def test_antigravity_save_rejects_host_revision_changed_after_sql(acp_installation, monkeypatch, resource, create):
    boot, db, work, agent_id = acp_installation
    write = Transaction.execute
    finish = Transaction.finish
    writes = set()
    statement = f"INSERT INTO {resource}" if create else f"UPDATE {resource} SET model ="
    binary = Path(settings.antigravity_cli_binary)

    async def execute(tx, sql, parameters=()):
        result = await write(tx, sql, parameters)
        if sql.lstrip().startswith(statement):
            writes.add(tx)
        return result

    async def finish_with_new_runtime(tx):
        if tx in writes:
            writes.remove(tx)
            binary.write_text(binary.read_text() + "\n# Replaced after the save SQL\n")
        await finish(tx)

    async with boot() as (client, _):
        endpoint = f"/api/{resource}"
        if resource == "sessions":
            item_id = await _conversation(client, work, agent_id)
            create_fields = {"working_dir": str(work), "agent_id": agent_id}
            patch_fields = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        else:
            item_id = agent_id
            create_fields = {"name": "Refused Agent"}
            patch_fields = {}
        path = f"{endpoint}/{item_id}"
        before = (await client.get(path)).json()
        records = db.load_sessions if resource == "sessions" else db.load_agents
        count = len(await records())
        monkeypatch.setattr(Transaction, "execute", execute)
        monkeypatch.setattr(Transaction, "finish", finish_with_new_runtime)
        if create:
            refused = await client.post(endpoint, json={**create_fields, "backend": BACKEND, "model": "fixture"})
        else:
            refused = await client.patch(path, json={**patch_fields, "model": "fixture"})
        assert refused.status_code == 409, refused.text
        assert (await client.get(path)).json() == before
        assert len(await records()) == count


@pytest.mark.parametrize(("session_capabilities", "stall_close", "closes"), [
    ({}, False, False),
    ({"close": {}}, False, True),
    ({"close": True}, False, False),
    ({"close": None}, False, False),
    ({"close": {}}, True, True),
])
async def test_antigravity_directory_probe_negotiates_its_own_minimal_capabilities(
    acp_installation, monkeypatch, session_capabilities, stall_close, closes,
):
    boot, _, work, agent_id = acp_installation
    (work / "probe-capabilities.json").write_text(json.dumps({"sessionCapabilities": session_capabilities}))
    if closes:
        (work / "no-close-capability").touch()
    if stall_close:
        (work / "stall-probe-close").touch()
    alias = work.parent / "directory-alias"
    alias.symlink_to(work, target_is_directory=True)
    chat_capabilities = {"session": {"subagents": {}}, "elicitation": {"form": {}}}
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: chat_capabilities)

    async with boot() as (client, address):
        catalog = await client.get(f"/api/backends/{BACKEND}/models", params={"cwd": str(alias), "model": ""})
        assert catalog.status_code == 200, catalog.text
        assert catalog.json()["models_verified"] is True
        frames = _wire(work)
        assert [frame["method"] for frame in frames if "method" in frame] == (
            ["initialize", "session/new", "session/close"] if closes else ["initialize", "session/new"]
        )
        assert [frame["client_capabilities"] for frame in frames if "client_capabilities" in frame] == [{}]
        assert [(frame["session_cwd"], frame["process_cwd"]) for frame in frames if "session_cwd" in frame] == [
            (str(work), str(work)),
        ]
        assert not group_exists(frames[0]["pid"])

        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "chat", "Use the chat recipe"))[-1]["content"]["status"] == "success"
        frames = _wire(work)
        probe, chat = [frame for frame in frames if "client_capabilities" in frame]
        assert probe["client_capabilities"] == {}
        assert chat["client_capabilities"] == {
            "session": {"subagents": {}, "compaction": {}}, "elicitation": {"form": {}},
        }
        assert probe["pid"] != chat["pid"]
        for handshake in (probe, chat):
            assert handshake["protocol_version"] == 1
            assert handshake["client_info"] == {"name": "octopus", "title": "Octopus", "version": version("octopus")}
            assert not group_exists(handshake["pid"])
        assert [frame["pid"] for frame in frames if frame.get("method") == "session/close"] == [
            probe["pid"] if closes else chat["pid"],
        ]


async def test_antigravity_same_authority_refreshes_share_one_probe(acp_installation, monkeypatch):
    boot, _, work, _ = acp_installation
    (work / "block-discovery").touch()
    async with boot() as (client, _):
        shield = asyncio.shield
        waiting = []
        both_waiting = asyncio.Event()

        def observe_wait(task):
            if isinstance(task, asyncio.Task) and task.get_name() == f"{BACKEND}-model-discovery":
                waiting.append(task)
                if len(waiting) == 2:
                    both_waiting.set()
            return shield(task)

        monkeypatch.setattr(asyncio, "shield", observe_wait)
        endpoint = f"/api/backends/{BACKEND}/models"
        params = {"cwd": str(work), "model": "fixture", "refresh": "true"}
        first = asyncio.create_task(client.get(endpoint, params=params))
        async with asyncio.timeout(4):
            try:
                while not any(frame.get("waiting_for_discovery") for frame in _wire(work)):
                    await asyncio.sleep(.01)
                second = asyncio.create_task(client.get(endpoint, params=params))
                await both_waiting.wait()
            finally:
                (work / "release-discovery").touch()
            results = await asyncio.gather(first, second)
        assert [result.status_code for result in results] == [200, 200]
        assert results[0].json() == results[1].json()
        assert waiting[0] is waiting[1]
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
            # Session creation can cache an authoritative catalog. Change the
            # project revision so the competing save must discover again.
            (work / ".gemini").mkdir()
            (work / ".gemini/settings.json").write_text("{}")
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


async def test_antigravity_probe_refuses_changed_path_before_session_new(acp_installation, tmp_path):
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
        assert not any(frame.get("method") == "session/new" for frame in _wire(moved))
        assert not _wire(work)
        host = next(frame["pid"] for frame in _wire(moved) if frame.get("waiting_for_initialize"))
        assert not group_exists(host)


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
            if asyncio.current_task().get_name() == "harness-short-process-startup" and not captured.done():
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


async def test_antigravity_cold_resume_keeps_default_evidence_after_catalog_expiry(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr(harness_module, "_MODEL_CACHE_TTL", 0.0)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Use the host defaults"))[-1]["content"]["status"] == "success"
        (work / "resume-overrides").touch()
        assert (await _turn(address, sid, "resume", "Keep the host defaults"))[-1]["content"]["status"] == "success"
        wire = _wire(work)
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture", "low"), ("fixture", "low"),
        ]
        assert sum(frame.get("method") == "session/new" for frame in wire) == 1


async def test_antigravity_cold_resume_with_explicit_controls_uses_only_its_connection(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture", reasoning_effort="low")
        assert (await _turn(address, sid, "first", "Keep the explicit choices"))[-1]["content"]["status"] == "success"
        opened = sum(frame.get("method") == "session/new" for frame in _wire(work))
        (work / ".gemini").mkdir()
        (work / ".gemini" / "settings.json").write_text("{}")
        (work / "block-discovery").touch()
        (work / "resume-overrides").touch()
        assert (await _turn(address, sid, "resume", "Keep both explicit choices"))[-1]["content"]["status"] == "success"
        wire = _wire(work)
        assert sum(frame.get("method") == "session/new" for frame in wire) == opened
        assert not any(frame.get("waiting_for_discovery") for frame in wire)
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture", "low"), ("fixture", "low"),
        ]


async def test_antigravity_old_session_uses_host_login_and_same_memory_after_agent_switch(acp_installation):
    boot, db, work, agent_id = acp_installation
    agent = await db.get_agent(agent_id)
    assert agent is not None
    owner = agent["user_id"]
    (work / "expected-agent-memory").write_text(str(agent_memory_dir(agent_id, owner)))
    await db.save_credential("fixture-codex", "codex", "Test sign-in", "oauth", "", "2026-01-01", user_id=owner)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id, model="fixture", reasoning_effort="high")
        assert (await _turn(address, sid, "first", "Keep this history"))[-1]["content"]["status"] == "success"
        switched = await client.patch(f"/api/agents/{agent_id}", json={
            "backend": "codex", "credential_id": "fixture-codex", "model": "codex-model", "reasoning_effort": "low",
        })
        assert switched.status_code == 200, switched.text
        preview = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": {
                "expected_backend": BACKEND, "expected_configuration_version": 0,
            }}),
        })
        assert preview.status_code == 200, preview.text
        assert preview.json()["effective_configuration"]["credential_id"] == {"value": None, "source": "host"}
        result = (await _turn(address, sid, "resume", "Use the same Antigravity history"))[-1]["content"]
        assert result["status"] == "success", result
        wire = _wire(work)
        resumed = [frame for frame in wire if frame.get("method") == "session/resume"]
        assert [frame["session"] for frame in resumed] == [NATIVE_SESSION]
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture", "high"), ("fixture", "high"),
        ]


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


@pytest.mark.parametrize("invalid", ["effort", "model"])
async def test_antigravity_catalog_reports_the_invalid_target_control(acp_installation, invalid):
    boot, db, work, agent_id = acp_installation
    if invalid == "model":
        await db.update_agent(agent_id, reasoning_effort="low")
    async with boot() as (client, _):
        sid = await _conversation(client, work, agent_id)
        (work / f"invalid-{invalid}-snapshot").touch()
        settings = {"expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture-next"}
        response = await client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "preview": json.dumps({"mode": "update", "settings": settings}),
        })
        assert response.status_code == 200, response.text
        catalog = response.json()
        if invalid == "effort":
            assert (catalog["default_model"], catalog["default_reasoning_effort"]) == ("fixture", "low")
            assert catalog["selected_model_verified"] is True
            target = next(option for option in catalog["models"] if option["id"] == "fixture-next")
            assert target["reasoning_effort_support"] == "unknown" and not target["reasoning_efforts"]
        else:
            assert catalog["models_verified"] is False
        field, source = ("model", "session override") if invalid == "model" else ("reasoning_effort", "host defaults")
        issue = catalog["effective_configuration"]["issue"]
        assert issue["field"] == field and source in issue["message"]
        save = await client.patch(f"/api/sessions/{sid}", json=settings)
        assert save.status_code == 400 and f"{field} from {source}" in save.text, save.text


async def test_antigravity_model_without_its_own_default_requires_an_explicit_effort(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        rejected = await client.post("/api/sessions", json={
            "working_dir": str(work), "agent_id": agent_id, "backend": BACKEND, "model": "fixture-next",
        })
        assert rejected.status_code == 400, rejected.text
        assert "reasoning_effort" in rejected.json()["detail"] and "Choose" in rejected.json()["detail"]

        sid = await _conversation(client, work, agent_id, model="fixture")
        path = f"/api/sessions/{sid}"
        rejected = await client.patch(path, json={
            "expected_backend": BACKEND, "expected_configuration_version": 0, "model": "fixture-next",
        })
        assert rejected.status_code == 400, rejected.text
        current = await client.get(path)
        assert current.json()["model"] == "fixture"
        assert current.json()["configuration_version"] == 0
        assert (await _turn(address, sid, "use-default", "Use the model's own default"))[-1]["content"]["status"] == "success"
        assert [(frame["model"], frame["effort"]) for frame in _wire(work) if "prompt" in frame] == [("fixture", "low")]


async def test_antigravity_old_session_can_detach_defaults_to_use_a_fixed_budget_model(acp_installation):
    boot, db, work, agent_id = acp_installation
    agent = await db.get_agent(agent_id)
    assert agent is not None
    owner = agent["user_id"]
    await db.save_credential("fixture-codex", "codex", "Test sign-in", "oauth", "", "2026-01-01", user_id=owner)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Keep the history"))[-1]["content"]["status"] == "success"
        switched = await client.patch(f"/api/agents/{agent_id}", json={
            "backend": "codex", "credential_id": "fixture-codex", "model": "codex-model",
            "reasoning_effort": "high", "service_tier": "fast",
        })
        assert switched.status_code == 200, switched.text
        result = (await _turn(address, sid, "incompatible", "Must not send"))[-1]["content"]
        assert result["status"] == "failed", result
        assert "model from Agent default" in str(result) and "session /model" in str(result)
        precondition = {"expected_backend": BACKEND, "expected_configuration_version": 0}
        rejected = await client.patch(f"/api/sessions/{sid}", json={**precondition, "model": "fixture-alt"})
        assert rejected.status_code == 400 and "reasoning_effort from Agent default" in rejected.json()["detail"]
        saved = await client.patch(f"/api/sessions/{sid}", json={
            **precondition, "defaults_source": "backend", "model": "fixture-alt", "reasoning_effort": None,
        })
        assert saved.status_code == 200, saved.text
        assert saved.json()["defaults_source"] == "backend"
        assert saved.json()["can_observe_context"] is False
        assert (await db.load_sessions(session_id=sid))[0]["context_state"] is None
        assert (await _turn(address, sid, "repaired", "Continue the history"))[-1]["content"]["status"] == "success"
        wire = _wire(work)
        assert [(frame["model"], frame["effort"]) for frame in wire if "prompt" in frame] == [
            ("fixture", "low"), ("fixture-alt", None),
        ]
        assert all(frame["session"] == NATIVE_SESSION for frame in wire if frame.get("method") == "session/resume")
        assert (await db.get_agent(agent_id))["service_tier"] == "fast"


@pytest.fixture
def concurrent_acp_profile(monkeypatch):
    harness = get_harness(BACKEND)
    assert not harness.profile.can_steer
    monkeypatch.setattr(harness, "profile", replace(harness.profile, can_steer=True))


@pytest.fixture
def managed_acp_profile(concurrent_acp_profile, monkeypatch):
    harness = get_harness(BACKEND)
    assert not harness.profile.managed_return_session_scope
    monkeypatch.setattr(harness, "profile", replace(harness.profile, managed_return_session_scope=True))


async def test_acp_background_from_before_handoff_stays_in_the_original_job(acp_installation, managed_acp_profile):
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


@pytest.mark.parametrize(("mode", "opening_state"), [("managed-disconnect", "unknown"), ("managed-eof", "accepted")])
async def test_acp_background_disconnect_keeps_its_original_delivery(
    acp_installation, managed_acp_profile, mode, opening_state,
):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        submissions = f"/api/sessions/{sid}/submissions"
        async with connect(address) as socket:
            await _send(socket, sid, "root", f"fixture steering {mode}")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            task, = (await client.get(f"/api/sessions/{sid}/bg-tasks")).json()
            delivery = f"{submissions}/bg:bg:{task['id']}"
            try:
                assert (await _retained_input(client, delivery))["disposition"] == "steered"
                await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            finally:
                (work / "release-steering").touch()
        opening = (await client.get(f"{submissions}/root")).json()
        saved = (await client.get(delivery)).json()
        carrier, = opening["execution"]["native_inputs"]
        native, = saved["execution"]["native_inputs"]
        assert carrier["state"] == opening_state
        assert native["state"] == saved["execution"]["delivery_state"] == saved["execution"]["state"] == "unknown"
        assert native["owner_request_id"] == saved["execution"]["execution_owner_request_id"] == opening["request_id"]
        assert saved.get("outcome") is None
        assert (await client.get(f"/api/sessions/{sid}/bg-tasks/{task['id']}")).json()["status"] == "completed"
        sent = [frame for frame in _wire(work) if "Managed background output" in frame.get("prompt", "")]
        assert len(sent) == 1
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored, closing(sqlite3.connect(":memory:")) as copy:
        assert verify_main(stored) == CURRENT_VERSION
        if opening_state == "unknown":
            stored.backup(copy)
            for field, invalid in (("connection_generation", "stale"), ("thread_id", "other"), ("rpc_id", carrier["rpc_id"])):
                copy.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,?,?) WHERE request_id=?",
                             (f"$[0].{field}", invalid, saved["request_id"]))
                with pytest.raises(RuntimeError, match="invalid current native input evidence"):
                    verify_main(copy)
                copy.rollback()
    async with boot() as (client, _):
        assert (await client.get(delivery)).json() == saved
        assert [frame for frame in _wire(work) if "Managed background output" in frame.get("prompt", "")] == sent


@pytest.mark.parametrize("eligible", [False, True], ids=["human-only", "managed-and-human"])
async def test_acp_managed_background_and_human_use_their_qualified_order(
    acp_installation, concurrent_acp_profile, monkeypatch, eligible,
):
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, managed_return_session_scope=eligible))
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        submissions = f"/api/sessions/{sid}/submissions"
        async with connect(address) as socket:
            await _send(socket, sid, "root", "fixture steering managed-order")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            task, = (await client.get(f"/api/sessions/{sid}/bg-tasks")).json()
            delivery = f"{submissions}/bg:bg:{task['id']}"
            try:
                admitted = await _retained_input(client, delivery)
                assert admitted["disposition"] == ("steered" if eligible else "accepted")
                await _send(socket, sid, "human", "Apply the human requirement")
                await _events(socket, lambda event: event["type"] == "submission" and event.get("client_request_id") == "human")
                async with asyncio.timeout(5):
                    while not any(frame.get("prompt") == "Apply the human requirement" for frame in _wire(work)):
                        await asyncio.sleep(.01)
                observed = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
                assert len(observed) == (3 if eligible else 2)
                assert observed[-1] == "Apply the human requirement"
                if eligible:
                    assert "Managed background output" in observed[1]
                (work / "release-managed-ack").touch()
                async with asyncio.timeout(5):
                    for url in (f"{submissions}/human", delivery) if eligible else (f"{submissions}/human",):
                        while (await client.get(url)).json()["execution"]["delivery_state"] != "confirmed":
                            await asyncio.sleep(.01)
            finally:
                (work / "release-managed-ack").touch()
                (work / "release-steering").touch()
            root = (await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal")))[-1]
        human = (await client.get(f"{submissions}/human")).json()
        assert human["disposition"] == "steered"
        async with asyncio.timeout(5):
            while (saved := (await client.get(delivery)).json())["execution"]["state"] != "done":
                await asyncio.sleep(.01)
        assert saved["request_id"] == admitted["request_id"]
        assert saved["execution"]["delivery_state"] == "confirmed"
        assert saved["execution"]["execution_owner_request_id"] == (root["request_id"] if eligible else saved["request_id"])
        if eligible:
            from server.knowledge import decode_context

            messages = await db.load_messages(sid)
            for request_id, trusted_text in (
                (saved["request_id"], "fixture steering managed-order"),
                (human["request_id"], "fixture steering managed-order\n\n人类更新任务正文（保留已有控制与限制）：\nApply the human requirement"),
            ):
                contexts = [(row.get("tool_input") or {}).get("request_context", {}) for row in messages]
                original, = [value for value in contexts if value.get("request_id") == request_id]
                assert decode_context(json.dumps(original["knowledge"])).trusted_request == trusted_text
        assert sum("Managed background output" in frame.get("prompt", "") for frame in _wire(work)) == 1


@pytest.mark.parametrize("boundary", ["before-preparation", "target-ended", "stop-before-write"])
async def test_acp_managed_background_keeps_proved_unwritten_return(
    acp_installation, managed_acp_profile, monkeypatch, boundary,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    marked, release = asyncio.Event(), asyncio.Event()
    record = db.record_native_input
    load = owner_runtime.load_pending_input

    async def hold_send_marker(session_id, request_id, evidence, **kwargs):
        committed = await record(session_id, request_id, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.is_send_marker:
            marked.set()
            await release.wait()
        return committed

    async def hold_before_preparation(manager, session_id, pending):
        if pending.source == "bg" and not marked.is_set():
            marked.set()
            await release.wait()
        return await load(manager, session_id, pending)

    if boundary == "before-preparation":
        monkeypatch.setattr(owner_runtime, "load_pending_input", hold_before_preparation)
    else:
        monkeypatch.setattr(db, "record_native_input", hold_send_marker)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "root", "fixture steering managed-order")
            await _events(socket, lambda frame: frame["type"] == "assistant_delta")
            task, = (await client.get(f"/api/sessions/{sid}/bg-tasks")).json()
            delivery = f"/api/sessions/{sid}/submissions/bg:bg:{task['id']}"
            admitted = await _retained_input(client, delivery)
            assert admitted["disposition"] == "steered"
            try:
                async with asyncio.timeout(5):
                    await marked.wait()
                    run = managers[0].get_session(sid)._run.backend
                    assert run is not None and run.active_input_target is not None
                    if boundary == "stop-before-write":
                        assert await managers[0].interrupt(sid)
                    else:
                        (work / "release-steering").touch()
                    while run.active_input_target is not None:
                        await asyncio.sleep(.01)
                    assert not any("Managed background output" in frame.get("prompt", "") for frame in _wire(work))
            finally:
                release.set()
                (work / "release-steering").touch()
            await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        if boundary == "stop-before-write":
            pending = (await client.get(delivery)).json()
            state = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
            assert state["paused"] and [item["request_id"] for item in state["items"]] == [admitted["request_id"]]
            assert pending["execution"]["delivery_state"] == "none"
            assert (await client.post(f"/api/sessions/{sid}/dispatch/resume")).is_success
        async with asyncio.timeout(5):
            while (saved := (await client.get(delivery)).json())["execution"]["state"] != "done":
                await asyncio.sleep(.01)
        assert saved["request_id"] == saved["execution"]["execution_owner_request_id"] == admitted["request_id"]
        facts = [(item["kind"], item["state"]) for item in saved["execution"]["native_inputs"]]
        assert facts == ([("start", "accepted")] if boundary == "before-preparation"
                         else [("steer", "rejected"), ("start", "accepted")])
        assert sum("Managed background output" in frame.get("prompt", "") for frame in _wire(work)) == 1


@pytest.mark.parametrize(("parent_backend", "eligible"), [(BACKEND, True), (BACKEND, False), ("codex", True)])
async def test_acp_vera_returns_only_her_root_answer_and_keeps_native_details(
    acp_installation, concurrent_acp_profile, monkeypatch, parent_backend, eligible,
):
    from server.harness import codex_app_server
    from tests.native_app_server import PEER, inject, terminal, wire_frames

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    acp = get_harness(BACKEND)
    monkeypatch.setattr(acp, "profile", replace(acp.profile, managed_return_session_scope=eligible))
    boot, db, work, agent_id = acp_installation
    agent = await db.get_agent(agent_id)
    await AgentManager(db).create_agent(name="Vera", backend=BACKEND, user_id=agent["user_id"])
    if parent_backend == "codex":
        harness = get_harness("codex")
        monkeypatch.setattr(harness, "profile", replace(codex_app_server.profile(harness.profile),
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


async def _steer(manager, session, key, prompt):
    receipt = await manager.start_message(session, prompt, client_request_id=key, steerable=True)
    assert receipt.disposition == "steered"
    return receipt


@asynccontextmanager
async def _ticket_tools(client, chat):
    run = chat._run.backend
    token = mint(chat.id, user_id=chat.user_id, run_lease_id=run.run_lease_id, wiki_task_id=chat._run.wiki_task_id)
    gate = mcp_input_gate(verify(token))
    assert gate is not None
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http, streamable_http_client(
        str(client.base_url.join("/mcp/ask_agent/mcp")), http_client=http,
    ) as (read, write, _), ClientSession(read, write) as tools:
        await tools.initialize()

        async def call(tool_name, **arguments):
            return await tools.call_tool(tool_name, {gate.binding.field: gate.binding.challenge, **arguments})

        yield call


@pytest.mark.parametrize(("at_cas", "before_reservation"), [(False, False), (True, False), (True, True)])
async def test_antigravity_vera_waits_for_claimed_unsent_steer(
    acp_installation, concurrent_acp_profile, monkeypatch, at_cas, before_reservation,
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
        saved, = (await db.get_client_submission(sid, "amend"))["native_inputs"]
        assert (saved["state"], saved["stop_reason"], saved["write_order"]) == (proof, "end_turn", 1)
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


async def test_acp_resumed_connection_rejects_the_previous_input_target_and_token(acp_installation, concurrent_acp_profile):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        chat = managers[0].get_session(sid)
        release = work / "release-steering"
        await _send(socket, sid, "first", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        first = chat._run.backend
        target = first.active_input_target
        assert target is not None
        gate = mcp_input_gate(verify(mint(sid, user_id=chat.user_id, run_lease_id=first.run_lease_id)))
        assert gate is not None
        release.touch()
        assert (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1][
            "content"]["status"] == "success"
        release.unlink()

        await _send(socket, sid, "second", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        second = chat._run.backend
        assert second is not first and second.active_input_target is not None
        try:
            with pytest.raises(SteerNotAccepted, match="original ACP target"):
                await second.steer("Old input must never be written", input_id="stale", target=target)
            async with _ticket_tools(client, chat) as call:
                stale = await call("list", **{gate.binding.field: gate.binding.challenge})
                assert stale.isError and "does not belong to an active permitted input" in str(stale.content)
                assert not (await call("list")).isError
        finally:
            release.touch()
        assert (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1][
            "content"]["status"] == "success"
        openings = [(await db.get_client_submission(sid, key))["native_inputs"][0] for key in ("first", "second")]
        assert {opening["thread_id"] for opening in openings} == {NATIVE_SESSION}
        assert len({opening["connection_generation"] for opening in openings}) == 2
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"] * 2


@pytest.mark.parametrize(("scenario", "status"), [
    ("", "success"), (" replacement", "success"), (" marked", "success"),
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
            request_id = rest[-1]["request_id"]
            live = LiveReply(request_id, backend=BACKEND)
            for event in [*first_frames, *rest]:
                live.observe(event)
            assert live.missing == "answer_reference_missing"
        for receipt in (first_receipt, second_receipt):
            completion = await _complete(receipt)
            assert completion.state == "unavailable" and completion.outcome is None
        rows = [await db.get_client_submission(sid, key) for key in ("main", "steer-1", "steer-2")]
        proofs = [row["native_inputs"][0] for row in rows]
        assert len({proof["rpc_id"] for proof in proofs}) == 3
        assert [proof["write_order"] for proof in proofs] == [None, 1, 2]
        assert proofs[0]["stop_reason"] == ("cancelled" if scenario == " replacement" else "end_turn")
        assert proofs[1]["response_error_code"] == -32603
        assert proofs[2]["stop_reason"] == "end_turn"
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
    async with boot():
        restored = await db.read_session_result(sid, request_id)
        assert restored.missing == (live.missing if marked else "input_unconfirmed")
        assert restored.reply_text() == ""


async def test_acp_accepts_later_steer_after_opening_reply_and_uses_write_order(
    acp_installation, concurrent_acp_profile,
):
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering tail-continues")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            await _steer(managers[0], sid, "first", "Same correction")
            frames = await _events(socket, lambda event: (
                event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
            ))
            assert not any(frame.get("terminal") for frame in frames)
            await _steer(managers[0], sid, "second", "Same correction")
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering tail-continues", "Same correction", "Same correction",
        ]


@pytest.mark.parametrize("limit", [None, "retention", "pending"], ids=["target-ends", "retention-full", "pending-full"])
async def test_acp_later_steer_stays_unsent_if_its_target_ends_or_retention_is_full(
    acp_installation, concurrent_acp_profile, monkeypatch, limit,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    managers = []
    marking, release, responded = asyncio.Event(), asyncio.Event(), asyncio.Event()
    record, receive = db.record_native_input, AntigravityDriver.receive_frame
    tail_rpc = None

    async def hold_later_marker(session_id, request_id, evidence, **kwargs):
        await record(session_id, request_id, evidence, **kwargs)
        if evidence.write_order == 2 and evidence.state == "unknown":
            marking.set()
            await release.wait()

    def observe_tail(driver, io, frame, **kwargs):
        output = receive(driver, io, frame, **kwargs)
        if tail_rpc is not None and frame.get("id") == tail_rpc:
            responded.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_tail)
    monkeypatch.setattr(db, "record_native_input", hold_later_marker)
    if limit == "retention":
        monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
    elif limit == "pending":
        from server.sessions import owner_runtime
        monkeypatch.setattr(owner_runtime, "_MAX_PENDING_STEERS", 1)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "first", "Written first")
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        tail_rpc = (await db.get_client_submission(sid, "first"))["native_inputs"][0]["rpc_id"]
        later = await manager.start_message(sid, "Later input", client_request_id="later", steerable=True)
        assert later.disposition == ("accepted" if limit == "pending" else "steered")
        try:
            if limit:
                async with asyncio.timeout(5):
                    while ((row := await db.get_client_submission(sid, "later"))["execution_state"] != "pending"
                           or row["receipt"]["disposition"] != "accepted"):
                        await asyncio.sleep(.01)
                assert row["native_inputs"] == []
                reason = f"steer_{limit}_limit"
                projected = (await client.get(f"/api/sessions/{sid}/submissions/later")).json()
                assert (projected["request_id"], projected["disposition"], projected["execution"]["reason_code"]) == (
                    later.request_id, "accepted", reason,
                )
                queued = (await _events(socket, lambda event: event["type"] == "queued"
                                        and event["request_id"] == later.request_id))[-1]
                assert queued["reason_code"] == reason
                item, = queued["dispatch_state"]["items"]
                assert (item["request_id"], item["reason_code"]) == (later.request_id, reason)
            else:
                await asyncio.wait_for(marking.wait(), 5)
            (work / "release-steering").touch()
            await asyncio.wait_for(responded.wait(), 5)
        finally:
            release.set()
            (work / "release-steering").touch()
        assert (await _complete(later)).outcome.status == "success"
        row = await db.get_client_submission(sid, "later")
        assert row["request_id"] == later.request_id and row["reason_code"] is None
        assert [(item["kind"], item["state"]) for item in row["native_inputs"]] == (
            [("start", "accepted")] if limit else [("steer", "rejected"), ("start", "accepted")]
        )
        sent = [frame for frame in _wire(work) if "prompt" in frame]
        assert [frame["prompt"] for frame in sent] == [
            "fixture steering tail-continues", "Written first", "Later input",
        ]
        assert sent[0]["pid"] == sent[1]["pid"] != sent[2]["pid"]


async def test_acp_retention_requeues_all_waiting_steers_with_their_original_reason(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
    entered, release = asyncio.Event(), asyncio.Event()
    steer = AntigravityDriver.steer

    async def hold_first_refusal(driver, io, text, **kwargs):
        if text == "First overflow":
            entered.set()
            await release.wait()
        return await steer(driver, io, text, **kwargs)

    monkeypatch.setattr(AntigravityDriver, "steer", hold_first_refusal)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "written", "Written first")
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        first = await _steer(manager, sid, "overflow-1", "First overflow")
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = await _steer(manager, sid, "overflow-2", "Second overflow")
            release.set()
            first_notice = (await _events(socket, lambda event: event["type"] == "queued"
                                           and event["request_id"] == first.request_id))[-1]
            reason = "steer_retention_limit"
            for key, receipt in (("overflow-1", first), ("overflow-2", second)):
                row = (await client.get(f"/api/sessions/{sid}/submissions/{key}")).json()
                assert (row["request_id"], row["disposition"], row["execution"]["state"],
                        row["execution"]["reason_code"]) == (receipt.request_id, "accepted", "pending", reason)
                assert (await db.get_client_submission(sid, key))["native_inputs"] == []
            assert [(item["request_id"], item["reason_code"]) for item in first_notice["dispatch_state"]["items"]] == [
                (first.request_id, reason), (second.request_id, reason),
            ]
            second_notice = (await _events(socket, lambda event: event["type"] == "queued"
                                            and event["request_id"] == second.request_id))[-1]
            assert first_notice["reason_code"] == second_notice["reason_code"] == reason
        finally:
            release.set()
            (work / "release-steering").touch()
        for receipt in (first, second):
            completion = await _complete(receipt)
            assert completion.request_id == receipt.request_id and completion.outcome.status == "success"
        sent = [frame for frame in _wire(work) if "prompt" in frame]
        assert [frame["prompt"] for frame in sent] == [
            "fixture steering tail-continues", "Written first", "First overflow", "Second overflow",
        ]
        assert sent[0]["pid"] == sent[1]["pid"] and len({frame["pid"] for frame in sent}) == 3


@pytest.mark.parametrize("cut", ["before-transaction", "during-commit", "commit-busy", "rollback-busy"])
async def test_acp_retention_requeue_takeover_uses_the_committed_submissions(
    acp_installation, concurrent_acp_profile, monkeypatch, cut,
):
    boot, db, work, agent_id = acp_installation
    committed = cut in {"during-commit", "commit-busy"}
    (work / "hold-tail-response").touch()
    monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
    attempting, release_steer = asyncio.Event(), asyncio.Event()
    cancelling, release_commit = asyncio.Event(), asyncio.Event()
    steer, requeue, commit = AntigravityDriver.steer, db.requeue_unaccepted_input, db.conn.commit
    requeue_owner = None

    async def hold_first_refusal(driver, io, text, **kwargs):
        if text == "First overflow":
            attempting.set()
            await release_steer.wait()
        return await steer(driver, io, text, **kwargs)

    async def hold_requeue(*args, **kwargs):
        nonlocal requeue_owner
        assert kwargs["reason_code"] == "steer_retention_limit"
        requeue_owner = asyncio.current_task()
        if cut == "before-transaction":
            cancelling.set()
            await release_commit.wait()
        return await requeue(*args, **kwargs)

    execute = Transaction.execute

    async def hold_requeue_update(transaction, sql, parameters=()):
        if (asyncio.current_task() is requeue_owner
                and sql.startswith("UPDATE client_submissions SET reason_code=?,receipt=json_set")):
            assert db.conn.in_transaction
            cancelling.set()
            await release_commit.wait()
        return await execute(transaction, sql, parameters)

    async def hold_commit():
        await commit()
        if requeue_owner is not None and db._write_owner is requeue_owner:
            cancelling.set()
            await release_commit.wait()

    monkeypatch.setattr(AntigravityDriver, "steer", hold_first_refusal)
    monkeypatch.setattr(db, "requeue_unaccepted_input", hold_requeue)
    if committed:
        monkeypatch.setattr(db.conn, "commit", hold_commit)
    if cut == "rollback-busy":
        monkeypatch.setattr(Transaction, "execute", hold_requeue_update)
        withdraw_waiting = db.settle_ended_queued_steers
        waiting_busy_once = True

        async def withdraw_after_contention(*args, **kwargs):
            nonlocal waiting_busy_once
            if waiting_busy_once:
                waiting_busy_once = False
                raise DatabaseBusy("First waiting-steer settlement could not acquire the database")
            return await withdraw_waiting(*args, **kwargs)

        monkeypatch.setattr(db, "settle_ended_queued_steers", withdraw_after_contention)
    if cut.endswith("-busy"):
        read_requeued = db.requeued_steer_reasons
        busy_once = True

        async def read_after_contention(*args):
            nonlocal busy_once
            if busy_once:
                busy_once = False
                raise DatabaseBusy("First takeover read could not acquire the database")
            return await read_requeued(*args)

        monkeypatch.setattr(db, "requeued_steer_reasons", read_after_contention)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        written = await _steer(manager, sid, "written", "Written first")
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        first = await _steer(manager, sid, "overflow-1", "First overflow")
        try:
            await asyncio.wait_for(attempting.wait(), 5)
            second = await _steer(manager, sid, "overflow-2", "Second overflow")
            ordinary = await manager.start_message(sid, "Ordinary queued input", client_request_id="ordinary")
            release_steer.set()
            await asyncio.wait_for(cancelling.wait(), 5)
            owner = manager._session_owners[id(manager.get_session(sid))]
            owner.task.cancel()
            await asyncio.sleep(0)
        finally:
            release_commit.set()
            release_steer.set()
        await asyncio.gather(owner.task, return_exceptions=True)
        async with asyncio.timeout(5):
            while owner.state_cleanup is None:
                await asyncio.sleep(.01)
            await asyncio.shield(owner.state_cleanup)
        reason = "steer_retention_limit"
        rows = [(await client.get(f"/api/sessions/{sid}/submissions/{key}")).json()
                for key in ("overflow-1", "overflow-2", "ordinary")]
        assert [row["request_id"] for row in rows] == [first.request_id, second.request_id, ordinary.request_id]
        overflow_states = ([("accepted", "pending", reason)] * 2 if committed else [
            ("steered", "withdrawn", "session_owner_ended"),
            ("steered", "withdrawn", "session_owner_ended"),
        ])
        assert [(row["disposition"], row["execution"]["state"], row["execution"]["reason_code"]) for row in rows] == [
            *overflow_states, ("accepted", "pending", None),
        ]
        written_row = (await client.get(f"/api/sessions/{sid}/submissions/written")).json()
        assert (written_row["request_id"], written_row["execution"]["state"],
                written_row["execution"]["delivery_state"]) == (written.request_id, "unknown", "unknown")
        snapshot = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["dispatch_state"]
        assert snapshot["paused"]
        assert [(item["request_id"], item.get("reason_code")) for item in snapshot["items"]] == [
            *([(first.request_id, reason), (second.request_id, reason)] if committed else []),
            (ordinary.request_id, None),
        ]
        await _events(socket, lambda event: event.get("dispatch_state") == snapshot)
        if committed:
            for receipt in (first, second):
                completion = await _complete(receipt)
                assert (completion.state, completion.request_id, completion.outcome) == (
                    "unavailable", receipt.request_id, None,
                )
        else:
            for receipt in (first, second):
                completion = await _complete(receipt)
                assert (completion.state, completion.request_id, completion.outcome) == (
                    "withdrawn", receipt.request_id, None,
                )
            assert rows[1]["execution"]["native_inputs"] == []
            assert rows[1]["execution"]["recoverable_input"]
            saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert {item["request_id"] for item in saved} == {first.request_id, second.request_id, written.request_id}
        if cut == "rollback-busy":
            user_id = manager.get_session(sid).user_id
            assert (await client.post(f"/api/sessions/{sid}/archive?replace=false")).status_code == 204
            archived = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert any(item["request_id"] == second.request_id and item["execution"]["recoverable_input"] for item in archived)
            await manager.unarchive_session(sid, user_id)
            reopened = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["dispatch_state"]
            assert second.request_id not in {item["request_id"] for item in reopened["items"]}
            recovered = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            saved_second = next(item for item in recovered if item["request_id"] == second.request_id)
            assert saved_second["preview"] == "Second overflow" and saved_second["execution"]["recoverable_input"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering tail-continues", "Written first",
        ]


@pytest.mark.parametrize("committed", [True, False])
async def test_acp_failed_owner_recovers_steer_admission_during_cancellation(
    acp_installation, concurrent_acp_profile, monkeypatch, committed,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    entered, release = asyncio.Event(), asyncio.Event()
    admit, commit = db.admit_client_submission, db.conn.commit
    admitting = None

    async def watch_admission(session_id, client_id, *args, **kwargs):
        nonlocal admitting
        if client_id == "waiting":
            assert kwargs["receipt"]["disposition"] == "steered"
            admitting = asyncio.current_task()
            if not committed:
                entered.set()
                await release.wait()
        return await admit(session_id, client_id, *args, **kwargs)

    async def hold_commit():
        await commit()
        if admitting is not None and db._write_owner is admitting:
            entered.set()
            await release.wait()

    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        monkeypatch.setattr(db, "admit_client_submission", watch_admission)
        monkeypatch.setattr(db.conn, "commit", hold_commit)
        sending = asyncio.create_task(_steer(manager, sid, "waiting", "Saved during failed admission"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            owner.task.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(SessionOwnerUnavailable):
            await asyncio.wait_for(sending, 5)
        paused = (await _events(socket, lambda event: event.get("dispatch_state", {}).get("paused")))[-1]
        await manager.close_session_owners()
        assert not any("retained input" in blocker for blocker in manager.drain_blockers())
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        if committed:
            item, = saved
            assert item["client_request_id"] == "waiting"
            assert (item["execution"]["state"], item["execution"]["reason_code"],
                    item["execution"]["recoverable_input"]) == ("withdrawn", "session_owner_ended", True)
            await _events(socket, lambda event: (
                event.get("dispatch_state", {}).get("revision", 0) > paused["dispatch_state"]["revision"]
            ))
        else:
            assert saved == []
            assert (await client.get(f"/api/sessions/{sid}/submissions/waiting")).status_code == 404
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering tail-continues"]


@pytest.mark.parametrize(("cause", "state", "target", "cut"), [
    ("user", "withdrawn", "waiting", "commit"),
    ("shutdown", "shutdown", "waiting", "commit"),
    ("user", "withdrawn", "preparing", "commit"),
    ("shutdown", "shutdown", "preparing", "commit"),
    ("shutdown", "shutdown", "preparing", "commit-busy"),
    ("shutdown", "shutdown", "preparing", "rollback-busy"),
])
async def test_acp_failed_owner_recovers_unwritten_steer_cancellation(
    acp_installation, concurrent_acp_profile, monkeypatch, cause, state, target, cut,
):
    boot, db, work, agent_id = acp_installation
    preparing, release_preparation = asyncio.Event(), asyncio.Event()
    withdrawal_cut, release_withdrawal = asyncio.Event(), asyncio.Event()
    locked, lock_timed_out, unlock = asyncio.Event(), asyncio.Event(), asyncio.Event()
    capture, complete, commit = fork_helpers.capture_git_anchor, db.complete_client_submission, db.conn.commit
    fetch_one, transaction = Transaction.fetch_one, db.transaction
    withdraw_owner = None

    async def hold_preparation(*args, **kwargs):
        preparing.set()
        await release_preparation.wait()
        return await capture(*args, **kwargs)

    async def track_withdrawal(session_id, request_id, **kwargs):
        nonlocal withdraw_owner
        if request_id == cancelled_input.request_id and withdraw_owner is None:
            assert kwargs["state"] == "withdrawn" and kwargs["reason"] == state
            withdraw_owner = asyncio.current_task()
        return await complete(session_id, request_id, **kwargs)

    async def hold_commit():
        await commit()
        if withdraw_owner is not None and db._write_owner is withdraw_owner:
            withdrawal_cut.set()
            await release_withdrawal.wait()

    async def hold_withdrawal_update(tx, sql, parameters=()):
        row = await fetch_one(tx, sql, parameters)
        if (asyncio.current_task() is withdraw_owner
                and sql.startswith("UPDATE client_submissions AS i SET execution_state=CASE")):
            assert db.conn.in_transaction and row[0] == "withdrawn"
            withdrawal_cut.set()
            await release_withdrawal.wait()
        return row

    async def hold_storage_lock():
        async with transaction():
            locked.set()
            await unlock.wait()

    @asynccontextmanager
    async def bound_takeover_lock(*, write=True, **options):
        nonlocal holder
        contended = write and asyncio.current_task() is owner.state_cleanup and holder is None
        if contended:
            holder = asyncio.create_task(hold_storage_lock())
            await locked.wait()
            options["lock_timeout"] = .03
        try:
            async with transaction(write=write, **options) as tx:
                yield tx
        except DatabaseBusy:
            if contended:
                lock_timed_out.set()
            raise

    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_preparation)
        first = await _steer(manager, sid, "first", "First preparing")
        holder = None
        try:
            await asyncio.wait_for(preparing.wait(), 5)
            waiting = await _steer(manager, sid, "waiting", "Cancel before write")
            cancelled_input, other_input = (waiting, first) if target == "waiting" else (first, waiting)
            monkeypatch.setattr(db, "complete_client_submission", track_withdrawal)
            if cut == "rollback-busy":
                monkeypatch.setattr(Transaction, "fetch_one", hold_withdrawal_update)
            else:
                monkeypatch.setattr(db.conn, "commit", hold_commit)
            cancelling = asyncio.create_task(manager.cancel_request(sid, cancelled_input.request_id, cause=cause))
            await asyncio.wait_for(withdrawal_cut.wait(), 5)
            if cut.endswith("-busy"):
                monkeypatch.setattr(db, "transaction", bound_takeover_lock)
            owner.task.cancel()
            await asyncio.sleep(0)
            release_withdrawal.set()
            release_preparation.set()
            if cut.endswith("-busy"):
                await asyncio.wait_for(lock_timed_out.wait(), 5)
            paused = (await _events(socket, lambda event: event.get("dispatch_state", {}).get("paused")))[-1]
        finally:
            release_withdrawal.set()
            release_preparation.set()
            unlock.set()
            if holder is not None:
                await holder
        with pytest.raises(SessionOwnerUnavailable):
            await asyncio.wait_for(cancelling, 5)
        await manager.close_session_owners()

        other = await _complete(other_input)
        assert (other.state, other.request_id) == ("withdrawn", other_input.request_id)
        expected_reason = "session_owner_ended" if cut == "rollback-busy" else state
        expected_state = "withdrawn" if cut == "rollback-busy" else state
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        original, = [item for item in saved if item["request_id"] == cancelled_input.request_id]
        assert (original["execution"]["state"], original["execution"]["reason_code"],
                original["execution"]["recoverable_input"]) == ("withdrawn", expected_reason, True)
        completion = await _complete(cancelled_input)
        assert (completion.state, completion.reason, completion.request_id) == (
            expected_state, expected_reason, cancelled_input.request_id,
        )
        snapshot = manager.dispatch_snapshot(sid)
        assert snapshot["paused"] and snapshot["items"] == []
        assert snapshot["revision"] > paused["dispatch_state"]["revision"]
        await _events(socket, lambda event: event.get("dispatch_state") == snapshot)
        assert not any("retained input" in blocker for blocker in manager.drain_blockers())
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering tail-continues"]


async def test_acp_steer_input_uses_its_own_http_token_before_ack(
    acp_installation, concurrent_acp_profile, caplog, monkeypatch,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    caplog.set_level(logging.INFO, logger="server.harness.run")
    caplog.set_level(logging.INFO, logger="server.mcp_http")
    input_written = McpInputGate.input_written
    write = asyncio.StreamWriter.write
    registered_tokens = set()
    registered_before_write = []

    def record_registration(gate, owner, attempt, input_id, challenge=None):
        input_written(gate, owner, attempt, input_id, challenge)
        registered_tokens.add(gate.binding.challenge if challenge is None else challenge)

    def record_write(writer, data):
        if data.startswith(b'{"jsonrpc":"2.0",'):
            frame = json.loads(data)
            if frame.get("method") == "session/prompt":
                _, binding = frame["params"]["prompt"]
                _, _, value = binding["text"].partition("octopus_input_token=")
                token = value.split(".", 1)[0]
                registered_before_write.append(token in registered_tokens)
        write(writer, data)

    monkeypatch.setattr(McpInputGate, "input_written", record_registration)
    monkeypatch.setattr(asyncio.StreamWriter, "write", record_write)
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering input-tools")
            events = await _events(socket, lambda event: event["type"] == "assistant_delta")
            steer = await _steer(managers[0], sid, "steer", "Read the current list")
            async with asyncio.timeout(5):
                for key in ("main", "steer"):
                    while True:
                        proofs = (await db.get_client_submission(sid, key))["native_inputs"]
                        if any(proof["stop_reason"] == "end_turn" for proof in proofs):
                            break
                        await asyncio.sleep(.01)
            (work / "release-after-input-group").touch()
            events += await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert registered_before_write == [True, True]
        card = next(event for event in events if event["type"] == "subagent")
        detail = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert detail.status_code == 200
        child_text = "".join(row["content"] for row in detail.json()["messages"] if row["type"] == "text")
        assert child_text == "Opening [redacted] steer [redacted]."
        wire = _wire(work)
        assert any(frame.get("distinct_steer_token") is True for frame in wire)
        assert {frame["mcp"]: frame["accepted"] for frame in wire if frame.get("mcp")} == {
            "steer before ACK": True, "opening still live": True,
            "opening after its ACK": True,
            "opening after both ACKs": True, "steer after both ACKs": True,
            "foreign challenge": False, "missing challenge": False,
        }
        messages = await db.load_messages(sid)
        saved_text = "".join(row["content"] for row in messages if row["role"] == "assistant" and row["type"] == "text")
        assert "Before [redacted] after." in saved_text
        assert "before [redacted] after." in caplog.text
        proof, = (await db.get_submission_for_request(sid, steer.request_id))["native_inputs"]
        assert (proof["state"], proof["stop_reason"], proof["write_order"]) == ("accepted", "end_turn", 1)
        audit = [line for line in caplog.messages if line.startswith("mcp/bg: input authorization")]
        assert [line.split(" input=", 1)[1].split(" tool=", 1)[0] for line in audit] == [
            f"{steer.request_id} purpose=steer",
            f"{proof['owner_request_id']} purpose=opening",
            f"{proof['owner_request_id']} purpose=opening",
            f"{proof['owner_request_id']} purpose=opening",
            f"{steer.request_id} purpose=steer",
        ]
        assert all(f" attempt={proof['attempt_id']} " in line and " source=" not in line for line in audit)


async def test_acp_http_input_authority_depends_on_whether_child_transport_is_isolated(
    acp_installation, concurrent_acp_profile, monkeypatch, caplog,
):
    boot, db, work, agent_id = acp_installation
    other_account, _ = await create_account(db, username="other-mcp-owner")
    (work / "hold-input-tools").touch()
    caplog.set_level(logging.INFO, logger="server.mcp_http")
    activate = HarnessRun.activate_mcp_steer
    challenges = []
    managers = []

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        isolated_sid = await _conversation(client, work, agent_id)
        manager = managers[0]
        await _send(socket, sid, "main", "fixture steering input-tools")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta" and frame["session_id"] == sid)
        steer = await _steer(manager, sid, "steer", "Read the current list")
        await _send(socket, isolated_sid, "independent", "fixture steering reservation")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta" and frame["session_id"] == isolated_sid)
        try:
            async with asyncio.timeout(5):
                while not challenges:
                    await asyncio.sleep(.01)
            challenge, = challenges
            # A separately leased caller and one that inherits the root
            # transport model the two recipes without claiming CLI isolation.
            async with _ticket_tools(client, manager.get_session(isolated_sid)) as isolated:
                assert not (await isolated("list")).isError
                assert (await isolated("list", octopus_input_token=challenge)).isError
            chat = manager.get_session(sid)
            run = chat._run.backend
            other_scope = mint(sid, user_id=other_account["id"], run_lease_id=run.run_lease_id)
            wrong_owner = await client.post("/mcp/ask_agent/mcp", headers={"Authorization": f"Bearer {other_scope}"},
                                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert wrong_owner.status_code == 401
            async with _ticket_tools(client, chat) as inherited:
                assert not (await inherited("list", octopus_input_token=challenge)).isError
                run.bind_turn_deadline(time.monotonic() - 1)
                expired = await inherited("list", octopus_input_token=challenge)
                assert expired.isError and "does not belong to an active permitted input" in str(expired.content)
            audit, = [line for line in caplog.messages if line.startswith("mcp/ask_agent: input authorization")
                      and f"input={steer.request_id} " in line]
            assert "purpose=steer" in audit and "source=" not in audit
        finally:
            await manager.interrupt(sid)
            await manager.interrupt(isolated_sid)


async def test_acp_stop_revokes_both_http_inputs_while_steer_drain_is_blocked(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-input-tools").touch()
    write, activate = HarnessRun.write_steering_input, HarnessRun.activate_mcp_steer
    entered, release = asyncio.Event(), asyncio.Event()
    tokens = []
    managers = []

    def capture_token(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        tokens.append(challenge)

    async def hold_steer_drain(run, scope, data, **kwargs):
        assert run._process is not None and run._process.stdin is not None
        with monkeypatch.context() as patch:
            async def hold():
                entered.set()
                await release.wait()

            patch.setattr(run._process.stdin, "drain", hold)
            await write(run, scope, data, **kwargs)

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture_token)
    monkeypatch.setattr(HarnessRun, "write_steering_input", hold_steer_drain)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering input-tools")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        chat = manager.get_session(sid)
        run = chat._run.backend
        bearer = mint(sid, user_id=chat.user_id, run_lease_id=run.run_lease_id, wiki_task_id=chat._run.wiki_task_id)
        scope = verify(bearer)
        gate = mcp_input_gate(scope)
        assert scope is not None and gate is not None
        await _steer(manager, sid, "steer", "Read the current list before Stop")
        stop = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            async with asyncio.timeout(5):
                while not any(frame.get("mcp") == "missing challenge" for frame in _wire(work)):
                    await asyncio.sleep(.01)
            calls = {frame["mcp"]: frame["accepted"] for frame in _wire(work) if "mcp" in frame}
            assert calls["steer before ACK"] and calls["opening still live"]
            stop = asyncio.create_task(manager.interrupt(sid))
            async with asyncio.timeout(5):
                while scope_is_live(scope):
                    await asyncio.sleep(.01)
            assert gate.sealed and not release.is_set() and len(tokens) == 1
            async with httpx.AsyncClient(headers={
                "Authorization": f"Bearer {bearer}",
                "Accept": "application/json, text/event-stream",
            }) as http:
                for token in (gate.binding.challenge, *tokens):
                    response = await http.post(str(client.base_url.join("/mcp/bg/mcp")), json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "list", "arguments": {gate.binding.field: token}},
                    })
                    assert response.status_code in {401, 403}
        finally:
            release.set()
            if stop is not None:
                assert await asyncio.wait_for(stop, 5)
        frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        proof, = (await db.get_client_submission(sid, "steer"))["native_inputs"]
        assert (proof["write_order"], proof["state"], proof["stop_reason"]) == (1, "accepted", "cancelled")
    async with boot():
        resumed = await db.get_client_submission(sid, "steer")
        assert resumed["native_inputs"] == [proof]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering input-tools", "Read the current list before Stop",
        ]


@pytest.mark.parametrize("answer", ["overlapping", "text", "empty"])
async def test_acp_delegated_reply_excludes_session_only_text_from_an_overlapping_group(
    acp_installation, concurrent_acp_profile, answer,
):
    from server.wiki.registry import registry

    boot, db, work, agent_id = acp_installation
    vault = work / "vault"
    vault.mkdir()
    (work / "ticket-vera-overlap").touch()
    if answer != "overlapping":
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
        async with asyncio.timeout(10):
            while True:
                review, = (await client.get(f"/api/sessions/{parent}/delegations")).json()
                returned = [row["content"] for row in await db.load_messages(parent) if row["role"] == "user"]
                if review["terminal_disposition"] is not None and returned:
                    break
                await asyncio.sleep(.01)
        assert review["state"] == "completed" and review["terminal_disposition"] == "accepted", review
        reply, = returned
        if answer == "overlapping":
            assert reply.startswith("[agent-error:") and "reply_unavailable" in reply
            assert "Independent review complete" not in reply and "Session-only review output" not in reply
        else:
            assert reply.startswith("[agent-reply:") and "reply_unavailable" not in reply
            expected = "Independent review complete" if answer == "text" else "(child session ended without producing any text)"
            assert reply.endswith(f"\n{expected}")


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
        assert frames[-1]["content"]["status"] == "failed"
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


@pytest.mark.parametrize(("scenario", "status", "state", "error_code", "answer"), [
    ("tail-error", "failed", "unknown", -32603, None),
    ("tail-rejected", "success", "rejected", -32601, "Original saved answer"),
    ("tail-rejected-empty", "success", "rejected", -32601, ""),
])
async def test_acp_tail_error_only_falls_back_when_the_method_was_rejected(
    acp_installation, concurrent_acp_profile, scenario, status, state, error_code, answer,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", f"fixture steering {scenario}")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            correction = await _steer(managers[0], sid, "correction", "Original correction")
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == status
        assert (frames[-1]["content"]["final_answer"] is not None) == (answer is not None)
        opening_request_id = frames[-1]["request_id"]
        if answer is not None:
            live = LiveReply(opening_request_id, backend=BACKEND)
            for event in prefix + frames:
                live.observe(event)
            assert live.missing is None and "".join(live.fragments).strip() == answer
            visible = await db.load_messages(sid)
            assert any("Unattributed text after A." in str(row["content"]) for row in visible)
        row = await db.get_submission_for_request(sid, correction.request_id)
        assert row["native_inputs"][0]["response_error_code"] == error_code
        assert row["native_inputs"][0]["state"] == state

    async with boot() as (client, _):
        projected = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()
        assert projected["execution"]["state"] == ("unknown" if state == "unknown" else "withdrawn")
        if answer is not None:
            restored = await db.read_session_result(sid, opening_request_id)
            assert restored.missing is None and restored.reply_text() == answer
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            f"fixture steering {scenario}", "Original correction",
        ]


@pytest.mark.parametrize(("response", "timing"), [
    (response, timing)
    for response in ("success", "method-error", "denied")
    for timing in ("authorize-first", "pending-at-rpc")
] + [("success", "after-rpc")])
async def test_acp_steer_response_and_http_authorization_settle_the_same_registered_input(
    acp_installation, concurrent_acp_profile, monkeypatch, caplog, response, timing,
):
    boot, db, work, agent_id = acp_installation
    entered, release, received, written = (asyncio.Event() for _ in range(4))
    managers, challenges = [], []
    activate, receive = HarnessRun.activate_mcp_steer, AntigravityDriver.receive_frame
    steer_rpc = None
    caplog.set_level(logging.INFO)

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)
        written.set()

    def observe(driver, run, frame, **kwargs):
        output = receive(driver, run, frame, **kwargs)
        if steer_rpc is not None and frame.get("id") == steer_rpc:
            received.set()
        return output

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe)
    scenario = "tail-authorization" if response == "success" else "tail-authorization-rejected"
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering marked {scenario}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        correction = await _steer(manager, sid, "correction", "Original correction")
        await asyncio.wait_for(written.wait(), 5)
        chat = manager.get_session(sid)
        challenge, = challenges
        steer_rpc = (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["rpc_id"]
        token = mint(sid, user_id=chat.user_id, run_lease_id=chat._run.backend.run_lease_id)
        gate = mcp_input_gate(verify(token))
        assert gate is not None
        authorize = gate.authorize

        async def wait_to_authorize():
            entered.set()
            await release.wait()
            if response == "denied":
                raise PermissionError
            await authorize()

        monkeypatch.setattr(gate, "authorize", wait_to_authorize)
        async with _ticket_tools(client, chat) as call:
            invalid = await call(f"unknown-{challenge}", octopus_input_token=challenge)
            assert invalid.isError and challenge not in invalid.model_dump_json()
            assert challenge not in caplog.text and not entered.is_set()
            if timing == "after-rpc":
                (work / "release-steer-response").touch()
                await asyncio.wait_for(received.wait(), 5)
                async with asyncio.timeout(5):
                    while (proof := (await db.get_client_submission(sid, "correction"))["native_inputs"][0])["stop_reason"] is None:
                        await asyncio.sleep(.01)
                assert (proof["state"], proof["stop_reason"]) == ("unknown", "end_turn")
            authorized = asyncio.create_task(call("list", octopus_input_token=challenge))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                if timing == "pending-at-rpc":
                    (work / "release-steer-response").touch()
                    await asyncio.wait_for(received.wait(), 5)
                    row = await db.get_client_submission(sid, "correction")
                    assert row["native_inputs"][0]["stop_reason"] is None
                    assert row["native_inputs"][0]["response_error_code"] is None
                release.set()
                assert (await authorized).isError == (response == "denied")
                (work / "release-steer-response").touch()
                await asyncio.wait_for(received.wait(), 5)
                if timing == "after-rpc":
                    async with asyncio.timeout(5):
                        while (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["state"] != "accepted":
                            await asyncio.sleep(.01)
                if response == "denied":
                    async with asyncio.timeout(5):
                        while (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["state"] != "rejected":
                            await asyncio.sleep(.01)
                    monkeypatch.setattr(gate, "authorize", authorize)
                    assert (await call("list", octopus_input_token=challenge)).isError
            finally:
                release.set()
                (work / "release-root-response").touch()
        frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == ("failed" if response == "method-error" else "success")
        proof, = (await db.get_submission_for_request(sid, correction.request_id))["native_inputs"]
        assert (proof["state"], proof["stop_reason"], proof["response_error_code"]) == {
            "success": ("accepted", "end_turn", None),
            "method-error": ("unknown", None, -32601),
            "denied": ("rejected", None, -32601),
        }[response]
        assert challenge not in caplog.text
        assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
        assert (assessment.risk is None) == (response != "method-error"), assessment


@pytest.mark.parametrize("reason", ["refusal", "max_tokens", "stop"])
async def test_acp_excluded_steer_preserves_opening_response_without_product_success(
    acp_installation, concurrent_acp_profile, reason,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering tail-rejected-{reason}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        await _steer(managers[0], sid, "correction", "Original correction")
        if reason == "stop":
            async with asyncio.timeout(5):
                while not any(frame.get("prompt") == "Original correction" for frame in _wire(work)):
                    await asyncio.sleep(.01)
            assert await managers[0].interrupt(sid)
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == ("interrupted" if reason == "stop" else "failed")
        opening, = (await db.get_client_submission(sid, "main"))["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("accepted", "end_turn" if reason == "stop" else reason)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None


async def test_acp_resume_rejects_exit_missing_its_rejected_steer_write(acp_installation, concurrent_acp_profile):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-rejected")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        steer = await _steer(managers[0], sid, "correction", "Original correction")
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        proof = saved["tool_input"]["acp_resume_exit"]
        assert terminal["content"]["status"] == "success"
        assert proof["steer_writes"] == {steer.request_id: 1} and "steer_tail" not in proof
        evidence, = (await db.get_submission_for_request(sid, steer.request_id))["native_inputs"]
        assert (evidence["state"], evidence["response_error_code"]) == ("rejected", -32601)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit.steer_writes') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "retirement_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
            verify_main(backup)


async def test_acp_stop_eof_excludes_steer_and_preserves_opening_response(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    entered, release, received, eof = (asyncio.Event() for _ in range(4))
    managers, challenges = [], []
    activate, receive = HarnessRun.activate_mcp_steer, AntigravityDriver.receive_frame
    original_eof = AntigravityDriver.connection_eof
    resolve = AntigravityDriver._resolve_steer_authorization

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)

    def observe(driver, run, frame, **kwargs):
        matched_steer = (driver._connection.generation, frame.get("id")) in driver._steers
        output = receive(driver, run, frame, **kwargs)
        if matched_steer and "error" in frame:
            received.set()
        return output

    async def let_eof_go_first(driver, run, correlation, steer, pending):
        await eof.wait()
        await resolve(driver, run, correlation, steer, pending)

    def close(driver, run, *, clean):
        output = original_eof(driver, run, clean=clean)
        eof.set()
        return output

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe)
    monkeypatch.setattr(AntigravityDriver, "connection_eof", close)
    monkeypatch.setattr(AntigravityDriver, "_resolve_steer_authorization", let_eof_go_first)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-authorization-eof")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "correction", "Only a reservation on the peer")
        async with asyncio.timeout(5):
            while not challenges:
                await asyncio.sleep(.01)
        chat = manager.get_session(sid)
        token = mint(sid, user_id=chat.user_id, run_lease_id=chat._run.backend.run_lease_id)
        gate = mcp_input_gate(verify(token))
        assert gate is not None
        authorize = gate.authorize

        async def wait_to_authorize():
            entered.set()
            await release.wait()
            await authorize()

        monkeypatch.setattr(gate, "authorize", wait_to_authorize)
        async with _ticket_tools(client, chat) as call:
            pending_call = asyncio.create_task(call("list", octopus_input_token=challenges[0]))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                (work / "release-steer-response").touch()
                await asyncio.wait_for(received.wait(), 5)
                (work / "release-root-response").touch()
                async with asyncio.timeout(5):
                    while (opening := (await db.get_client_submission(sid, "main"))["native_inputs"][0])["stop_reason"] is None:
                        await asyncio.sleep(.01)
                assert (opening["state"], opening["stop_reason"]) == ("unknown", "end_turn")
                assert await manager.interrupt(sid)
                await asyncio.wait_for(eof.wait(), 5)
                assert gate.sealed
            finally:
                release.set()
            assert (await pending_call).isError
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "interrupted"
        opening, = (await db.get_client_submission(sid, "main"))["native_inputs"]
        steer, = (await db.get_client_submission(sid, "correction"))["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("accepted", "end_turn")
        assert (steer["state"], steer["response_error_code"]) == ("rejected", -32601)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk != "input_unconfirmed"


async def test_acp_clean_group_resumes_from_its_own_responses_after_backup(
    acp_installation, concurrent_acp_profile, tmp_path,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering marked resume-group")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        first = await _steer(managers[0], sid, "first", "First correction")
        async with asyncio.timeout(5):
            while not any(frame.get("mcp") == "group input 1" and frame["accepted"] for frame in _wire(work)):
                await asyncio.sleep(.01)
        last = await _steer(managers[0], sid, "last", "Last correction")
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "success" and terminal["content"]["final_answer"] is None
        original = await db.get_client_submission(sid, "main")
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        proof = saved["tool_input"]["acp_resume_exit"]
        assert proof["rpc_id"] == original["native_inputs"][0]["rpc_id"]
        assert (proof["steer_tail"]["input_id"], proof["steer_tail"]["write_order"]) == (last.request_id, 2)
        assert proof["steer_writes"] == {first.request_id: 1, last.request_id: 2}
        assert proof["observations_complete"] and proof["effects_settled"] and proof["host_dispatched"]
        first_rpc = (await db.get_submission_for_request(sid, first.request_id))["native_inputs"][0]["rpc_id"]
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200
        imported = await client.post("/api/sessions/import", json={
            "name": "Copied input group", "working_dir": str(work), "backend": BACKEND,
            "agent_id": agent_id, "typed_transcript": True, "messages": exported.json()["messages"],
        })
        assert imported.status_code == 201, imported.text
        copy_id = imported.json()["id"]
        assert await db.get_submission_for_request(copy_id, original["request_id"]) is None

    earlier_tail = proof["steer_tail"] | {"input_id": first.request_id, "rpc_id": first_rpc, "write_order": 1}
    mutations = [
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].write_order',2) WHERE request_id=?",
         (first.request_id,), "invalid current native input evidence"),
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].write_order',256) WHERE request_id=?",
         (first.request_id,), "invalid current native input evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (first.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (last.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (original["request_id"],), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','rejected',"
         "'$[0].acceptance_source',NULL) WHERE request_id=?",
         (last.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_resume_exit.steer_tail',json(?)) "
         "WHERE session_id=? AND terminal_request_id=?",
         (json.dumps(earlier_tail), sid, original["request_id"]), "invalid ACP resume exit evidence"),
    ]
    deletions = [
        ("DELETE FROM client_submissions WHERE request_id=?", (original["request_id"],), "invalid ACP resume exit evidence"),
        ("DELETE FROM client_submissions WHERE request_id IN (?,?,?)",
         (original["request_id"], first.request_id, last.request_id), "invalid ACP resume exit evidence"),
    ]

    restore_path = tmp_path / "restored-group.sqlite"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(restore_path)) as target:
        source.backup(target)
        assert verify_main(target) == CURRENT_VERSION
        for statement, params, error in [*mutations, *deletions]:
            target.execute(statement, params)
            with pytest.raises(RuntimeError, match=error):
                verify_main(target)
            target.rollback()

    restored = Database(str(restore_path))
    await restored.initialize()
    try:
        assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with boot(database=restored) as (_, address):
            events = await _turn(address, sid, "next", "fixture tools")
            assert events[-1]["content"]["status"] == "success"
            assert [row["description"] for row in await restored.list_bg_tasks_for_session(sid)] == ["current tool"]
        async with restored.transaction(write=False) as tx:
            inputs = await tx.fetch_all("SELECT request_id,native_inputs FROM client_submissions WHERE session_id=?", (sid,))
            fields = (await tx.fetch_one("SELECT tool_input FROM messages WHERE session_id=? AND terminal_request_id=?",
                                         (sid, original["request_id"])))[0]
        for statement, params, _ in mutations:
            async with restored.transaction(write=True) as tx:
                await tx.execute(statement, params)
            assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
            async with restored.transaction(write=True) as tx:
                await tx.execute_many("UPDATE client_submissions SET native_inputs=? WHERE request_id=?",
                                      [(raw, request) for request, raw in inputs])
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                                 (fields, sid, original["request_id"]))
        for statement, params, _ in deletions:
            async with restored.transaction(write=True) as tx:
                await tx.execute(statement, params)
            assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    finally:
        await restored.close()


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

    def observe_response(driver, run, frame, **kwargs):
        result = receive(driver, run, frame, **kwargs)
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
    await run.capture_input_recorder()(evidence.model_copy(update=update))


@pytest.mark.parametrize("timing", ["before pending", "after terminal", "owner failed"])
async def test_acp_explicit_rejection_preserves_receipt_and_restart_recovery(
    acp_installation, concurrent_acp_profile, monkeypatch, timing,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    provider_ended = asyncio.Event()
    write, emit, record_terminal = HarnessRun.write_steering_input, HarnessRun.emit_terminal, db.record_terminal
    complete = db.complete_client_submission
    writes = 0
    captured_run = None
    head = "a" * 40
    completion_failed = False

    async def capture_anchor(_working_dir, **_scope):
        return head, True, None

    async def observed_write(run, scope, data, **kwargs):
        nonlocal writes, captured_run, head
        await write(run, scope, data, **kwargs)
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

    monkeypatch.setattr(HarnessRun, "write_steering_input", observed_write)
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
                await asyncio.gather(owner.task, return_exceptions=True)
                assert correction.completion is None
            finally:
                release.set()
            completion = await _complete(correction)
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

    def observe_reply(driver, run, frame, **kwargs):
        output = receive(driver, run, frame, **kwargs)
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
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = (await _turn(address, sid, "first", "Hello ACP"))[-1]
        assert first["content"]["status"] == "success", first["content"]
        assert (await db.read_session_result(sid, first["request_id"])).reply_text() == "Hello from Antigravity"
    if phase == "resume":
        async with boot() as (_, address):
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
    async with boot(managers.append) as (client, address):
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
    async with boot() as (client, _):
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
    async with boot() as (client, address):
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
    async with boot() as (client, _):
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
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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
    async with boot() as (client, address):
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
    async with boot() as (client, _):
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
    async with boot() as (client, _):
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
    async with boot() as (client, address):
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
    async with boot() as (client, _):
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
    async with boot() as (client, _):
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
    async with boot() as (client, _):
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
    async with boot() as (client, _):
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
            history = await client.get(f"{prefix}/conversations/{conversation}", headers=headers)
            assert history.status_code == 200, history.text
            assert [message["text"] for message in history.json()["messages"] if message["role"] == "assistant"] == history_replies
    finally:
        await restarted.close()
    assert [row for row in _wire(directory) if row.get("method") == "session/prompt"] == prompts


async def test_acp_follows_the_authorized_directory_moved_before_binding(acp_installation, tmp_path):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    await db.update_user_field(owner, extra_roots=json.dumps([str(tmp_path)]))
    (work / "block-initialize").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        pending = asyncio.create_task(_turn(address, sid, "move-before-bind", "Use the same directory"))
        async with asyncio.timeout(4):
            while not any(frame.get("waiting_for_initialize") for frame in _wire(work)):
                await asyncio.sleep(.01)
            moved = work.rename(tmp_path / "moved")
            (moved / "release-steering").touch()
        frames = await pending
        assert frames[-1]["content"]["status"] == "success", frames[-1]
    bound, = [row for row in _wire(moved) if "session_cwd" in row]
    assert bound["session_cwd"] == bound["process_cwd"] == str(moved)
    assert not group_exists(bound["pid"])


@pytest.mark.parametrize("change", ["move", "remove", "replace", "symlink", "revoke"])
async def test_acp_rechecks_bound_directory_after_prompt_reservation(acp_installation, monkeypatch, tmp_path, change):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    await db.update_user_field(owner, extra_roots=json.dumps([str(tmp_path)]))
    entered, release = asyncio.Event(), asyncio.Event()
    write_input = HarnessRun.write_business_input

    async def wait_to_write(run, scope, data, **kwargs):
        entered.set()
        await release.wait()
        await write_input(run, scope, data, **kwargs)

    monkeypatch.setattr(HarnessRun, "write_business_input", wait_to_write)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        pending = asyncio.create_task(_turn(address, sid, "before-write", "Must not write this input"))
        trace_path = work
        try:
            await asyncio.wait_for(entered.wait(), 4)
            host = next(frame["pid"] for frame in _wire(work) if "session_cwd" in frame)
            if change == "revoke":
                await db.update_user_field(owner, extra_roots="[]")
            elif change == "remove":
                shutil.rmtree(work)
            else:
                trace_path = work.rename(tmp_path / "original")
                if change == "replace":
                    work.mkdir()
                elif change == "symlink":
                    work.symlink_to(trace_path, target_is_directory=True)
        finally:
            release.set()
        frames = await pending
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        proof, = (await db.get_client_submission(sid, "before-write"))["native_inputs"]
        assert proof["state"] == "rejected" and proof["acceptance_source"] is None
    assert not any(frame.get("method") == "session/prompt" for frame in _wire(trace_path))
    assert not group_exists(host)


@pytest.mark.parametrize("boundary", ["attachments", "git_anchor"])
async def test_acp_rejects_same_name_replacement_during_preparation(acp_installation, monkeypatch, tmp_path, boundary):
    boot, db, work, agent_id = acp_installation
    capture = fork_helpers.capture_git_anchor
    validate = owner_runtime.validate_message_attachments

    def replace_directory():
        work.rename(tmp_path / "original")
        work.mkdir()

    async def capture_then_replace(working_dir, **kwargs):
        anchor = await capture(working_dir, **kwargs)
        replace_directory()
        return anchor

    def validate_and_replace(*args, **kwargs):
        files = validate(*args, **kwargs)
        replace_directory()
        return files

    if boundary == "attachments":
        monkeypatch.setattr(owner_runtime, "validate_message_attachments", validate_and_replace)
    else:
        monkeypatch.setattr(fork_helpers, "capture_git_anchor", capture_then_replace)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "replacement", "Do not use the replacement")
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        assert frames[-1]["content"]["code"] == "working_directory_changed"
        proof, = (await db.get_client_submission(sid, "replacement"))["native_inputs"]
        assert proof["state"] == "not_sent"
    assert not _wire(work) and not _wire(tmp_path / "original")


@pytest.mark.parametrize("change", [
    "replace_and_restore", "revoke_at_fence", "revoke_at_app_lookup", "revoke_after_first_config",
    "stop_at_git_authorization", "move",
])
async def test_acp_git_anchor_uses_authorized_request_directory(acp_installation, monkeypatch, tmp_path, change):
    boot, db, work, agent_id = acp_installation
    original = tmp_path / "original"
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    for directory, content in ((work, "original"), (replacement, "replacement")):
        subprocess.run(["git", "init", "-q", str(directory)], check=True)
        (directory / "tracked").write_text(content)
        subprocess.run(["git", "-C", str(directory), "add", "tracked"], check=True)
        subprocess.run(["git", "-C", str(directory), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.com", "commit", "-qm", "fixture"], check=True)
    worktree_blocked = fork_helpers.worktree_blocked
    capture = fork_helpers.capture_git_anchor
    authorize_session_git = db.authorize_session_git
    get_viewer_run_user = db.get_viewer_run_user
    retire_git = fork_git._retire_git_process
    owner = (await db.get_agent(agent_id))["user_id"]
    head = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    git_spawns = []
    authorizing, release = asyncio.Event(), asyncio.Event()
    popen = subprocess.Popen

    def observe_spawn(argv, *args, **kwargs):
        if not isinstance(argv, (str, bytes)) and Path(argv[0]).name == "git":
            git_spawns.append((Path(kwargs["cwd"]).resolve(), argv))
        return popen(argv, *args, **kwargs)

    async def check_retirement_then_revoke(*args):
        blocked = await worktree_blocked(*args)
        await db.update_user_field(owner, extra_roots="[]")
        return blocked

    async def check_app_then_revoke(sid):
        app_id = await authorize_session_git(sid)
        await db.update_user_field(owner, extra_roots="[]")
        return app_id

    async def pause_git_authorization(*args, **kwargs):
        task = asyncio.current_task()
        if task is not None and task.get_name() == "fork-git" and not authorizing.is_set():
            authorizing.set()
            await release.wait()
        return await get_viewer_run_user(*args, **kwargs)

    async def revoke_between_git_children(process, stopping):
        result = await retire_git(process, stopping)
        if len(git_spawns) == 2:
            await db.update_user_field(owner, extra_roots="[]")
        return result

    async def capture_with_replacement(*args, **kwargs):
        work.rename(original)
        replacement.rename(work)
        try:
            return await capture(*args, **kwargs)
        finally:
            work.rename(replacement)
            original.rename(work)

    async def capture_after_move(*args, **kwargs):
        work.rename(original)
        return await capture(*args, **kwargs)

    if change == "revoke_at_fence":
        monkeypatch.setattr(fork_helpers, "worktree_blocked", check_retirement_then_revoke)
    elif change == "revoke_at_app_lookup":
        monkeypatch.setattr(db, "authorize_session_git", check_app_then_revoke)
    elif change == "revoke_after_first_config":
        monkeypatch.setattr(fork_git, "_retire_git_process", revoke_between_git_children)
    elif change == "stop_at_git_authorization":
        monkeypatch.setattr(db, "get_viewer_run_user", pause_git_authorization)
    elif change == "move":
        await db.update_user_field(owner, extra_roots=json.dumps([str(tmp_path)]))
        monkeypatch.setattr(fork_helpers, "capture_git_anchor", capture_after_move)
    else:
        monkeypatch.setattr(fork_helpers, "capture_git_anchor", capture_with_replacement)

    monkeypatch.setattr(subprocess, "Popen", observe_spawn)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        prompt = "Anchor this input"
        if change == "stop_at_git_authorization":
            async with connect(address) as socket:
                await _send(socket, sid, "git-boundary", prompt)
                try:
                    await asyncio.wait_for(authorizing.wait(), 4)
                    current = (await client.get(f"/api/sessions/{sid}")).json()
                    dispatch = current["dispatch_state"]
                    await socket.send(json.dumps({
                        "type": "interrupt", "client_command_id": "stop-git", "session_id": sid,
                        "request_id": dispatch["active_request_id"], "attempt_id": None,
                        "generation": dispatch["generation"],
                    }))
                    frames = await _events(socket, lambda event: event["type"] == "command_receipt")
                    assert frames[-1]["client_command_id"] == "stop-git" and frames[-1]["accepted"], frames[-1]
                finally:
                    release.set()
                frames += await _events(socket, lambda event: event["type"] == "dispatch_state"
                                        and event["dispatch_state"]["active_request_id"] is None)
        else:
            frames = await _turn(address, sid, "git-boundary", prompt)
        proof, = (await db.get_client_submission(sid, "git-boundary"))["native_inputs"]
        if change == "move":
            assert frames[-1]["content"]["status"] == "success", frames[-1]
            assert proof["state"] == "accepted"
            assert {cwd for cwd, _ in git_spawns} == {original}
            message, = (row for row in await db.load_messages(sid) if row["content"] == prompt)
            assert message["git_head"] == head
            assert [frame["prompt"] for frame in _wire(original) if "prompt" in frame] == [prompt]
        elif change == "stop_at_git_authorization":
            terminal, = (frame for frame in frames if frame["type"] == "result" and frame.get("terminal"))
            assert terminal["content"]["status"] == "interrupted"
            assert proof["state"] == "not_sent"
            assert not git_spawns and not _wire(work)
        else:
            if change == "revoke_after_first_config":
                assert len(git_spawns) == 2
                assert git_spawns[0][1][-2:] == ("rev-parse", "HEAD")
                assert git_spawns[1][1][-1] == "--includes"
            else:
                assert not git_spawns
            assert frames[-1]["content"]["status"] == "failed", frames[-1]
            assert frames[-1]["content"]["code"] == "working_directory_changed"
            assert proof["state"] == "not_sent"
            assert not _wire(work) and not _wire(replacement)


async def test_acp_rechecks_path_after_encoding_session_binding(acp_installation, monkeypatch, tmp_path):
    boot, db, work, agent_id = acp_installation
    encode = antigravity_acp._session_params
    original = tmp_path / "original"

    def encode_then_replace(context, working_dir, **options):
        params = encode(context, working_dir, **options)
        if "native_mcp" in options:
            work.rename(original)
            work.mkdir()
        return params

    monkeypatch.setattr(antigravity_acp, "_session_params", encode_then_replace)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "replacement-at-bind", "Do not use the replacement")
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        assert frames[-1]["content"]["code"] == "preparation_failed"
        assert frames[-1]["content"]["provider_code"] == "working_directory_changed"
        proof, = (await db.get_client_submission(sid, "replacement-at-bind"))["native_inputs"]
        assert proof["state"] == "not_sent"
    original_frames = _wire(original)
    assert [frame["method"] for frame in original_frames if "method" in frame] == ["initialize"]
    assert not group_exists(original_frames[0]["pid"])
    assert not _wire(work)


@pytest.mark.parametrize("warning", [
    "⚠ failed to construct executor: tool name conflict: example",
    "⚠ Individual quota reached.",
])
async def test_acp_warning_text_with_normal_terminal_preserves_answer_and_acceptance(acp_installation, warning):
    boot, db, work, agent_id = acp_installation
    answer = f"{warning} This is an example from the documentation."
    async with boot() as (client, address):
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


async def test_acp_config_updates_reach_managed_observations_before_prompt(acp_peer):
    work = acp_peer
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


async def test_paused_acp_stream_preserves_sealed_thinking_and_terminal(acp_peer):
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture thinking pressure", str(work))
            while run.native_terminal_status is None and run.collection_error is None:
                await asyncio.sleep(.01)
            assert run.collection_error is None
            events = [event async for event in run.stream()]
        thinking = [event.content for event in events if event.type == "thinking"]
        assert "".join(thinking) == "reasoning notes " * (8 * 140)
        assert events[-1].type == "result" and not events[-1].is_error
    finally:
        await run.stop()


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


@pytest.mark.parametrize(("boundary", "thinking", "queued_tool"), [
    ("Stop", False, False), ("EOF", False, False), ("error", False, False), ("limit", False, False),
    ("Stop", True, False), ("EOF", True, False), ("Stop", True, True), ("EOF", True, True),
])
async def test_interrupted_acp_output_does_not_publish_pending_credential_prefix(
    acp_installation, boundary, thinking, queued_tool,
):

    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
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


@pytest.mark.parametrize("response", ["end_turn", "cancelled"])
async def test_acp_opening_proof_write_failure_keeps_backup_readable_and_resume_restricted(acp_installation, monkeypatch, response):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        record = db.record_native_input
        failed = False

        async def fail_one_response(session, request, evidence, **kwargs):
            nonlocal failed
            if not failed and evidence.kind == "start" and evidence.stop_reason == response:
                failed = True
                raise RuntimeError("Fixture lost the opening proof write")
            await record(session, request, evidence, **kwargs)

        monkeypatch.setattr(db, "record_native_input", fail_one_response)
        if response == "cancelled":
            async with connect(address) as socket:
                await _send(socket, sid, "original", "fixture wait for resume assessment stop")
                prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
                await _stop(socket, sid, prefix)
                terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert terminal["content"]["status"] == "interrupted"
        else:
            terminal = (await _turn(address, sid, "original", "Prove incomplete opening"))[-1]
            assert terminal["content"]["status"] == "failed"
        assert failed
        assert terminal["content"]["recording_integrity"] == "incomplete"
        original = await db.get_client_submission(sid, "original")
        opening, = original["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("unknown", None)
        proof = next(row for row in await db.load_messages(sid) if row["type"] == "result")["tool_input"]["acp_resume_exit"]
        assert (proof["owner_session_id"], proof["stop_reason"]) == (sid, response)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        assert verify_main(backup) == CURRENT_VERSION


async def test_acp_complete_success_cannot_keep_its_exit_after_losing_the_opening_response(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "original", "Prove a complete opening"))[-1]
        assert terminal["content"]["status"] == "success" and terminal["content"]["recording_integrity"] == "complete"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','unknown',"
                "'$[0].stop_reason',NULL,'$[0].acceptance_source',NULL) WHERE session_id=? AND request_id=?",
                (sid, terminal["request_id"]),
            )
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
            verify_main(backup)


@pytest.mark.parametrize("closure", ["stop", "revocation", "deadline"])
async def test_acp_config_waiting_for_write_lock_cannot_outlive_authority(acp_peer, closure):
    work = acp_peer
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


@pytest.mark.parametrize("may_have_written", [False, True], ids=["not-written", "may-have-written"])
async def test_acp_records_reply_failure_alongside_the_original_protocol_failure(
    acp_installation, monkeypatch, may_have_written,
):
    boot, db, work, agent_id = acp_installation
    fail, write_frame = HarnessRun.fail_stream, HarnessRun._write_control_frame

    def expire_after_protocol_failure(run, code, detail, **kwargs):
        fail(run, code, detail, **kwargs)
        if code == "native_protocol_failed":
            run._retirement_control_until = asyncio.get_running_loop().time()

    async def hold_error_reply_drain(run, data, **kwargs):
        frame = json.loads(data)
        if frame.get("id") != 12 or frame.get("error", {}).get("code") != -32601:
            await write_frame(run, data, **kwargs)
            return
        stdin = run._process.stdin

        async def block_drain():
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(stdin, "drain", block_drain)
            await write_frame(run, data, **kwargs)

    if may_have_written:
        monkeypatch.setattr(HarnessRun, "_write_control_frame", hold_error_reply_drain)
    else:
        monkeypatch.setattr(HarnessRun, "fail_stream", expire_after_protocol_failure)

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "policy", "fixture unknown request")
        dispatch = await db.get_client_submission(sid, "policy")
        saved = await db.get_committed_terminal(sid, dispatch["request_id"])
        assert frames[-1]["content"]["status"] == "failed"
        assert saved["recording_issues"]["native_protocol_failed"] == 1
        assert saved["recording_issues"]["native_response_failed"] == 1
        locations = [loc for loc in saved["recording_locations"] if loc["kind"] == "native_response_failed"]
        assert [location["reply_may_have_written"] for location in locations] == [may_have_written]
        diagnostics = [frame.get("code") for frame in frames if frame["type"] == "recovery"]
        assert "native_protocol_failed" in diagnostics and "native_response_failed" not in diagnostics
    assert any(frame.get("code") == -32601 for frame in _wire(work)) == may_have_written


async def test_acp_saves_reply_write_counts_when_diagnostic_locations_fill(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    write_frame, queue_reply = HarnessRun._write_control_frame, HarnessRun.queue_native_reply
    reply_owner = None
    refused = []
    last_id = 84

    async def hold_written_reply(run, data, **kwargs):
        nonlocal reply_owner
        frame = json.loads(data)
        if frame.get("id") != 12 or frame.get("error", {}).get("code") != -32601:
            await write_frame(run, data, **kwargs)
            return
        reply_owner = run
        process = run._process
        assert process is not None and process.stdin is not None and process.stdout is not None
        burst = "".join(json.dumps({"jsonrpc": "2.0", "id": request_id,
                                   "method": "session/request_permission", "params": {"sessionId": NATIVE_SESSION}}) + "\n"
                        for request_id in range(13, last_id + 1))

        async def block_drain():
            process.stdout.feed_data(burst.encode())
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(process.stdin, "drain", block_drain)
            await write_frame(run, data, **kwargs)

    def close_after_burst(run, request, data, *, terminal):
        queued = queue_reply(run, request, data, terminal=terminal)
        if run is reply_owner:
            if not queued:
                refused.append(request.request_id)
            if request.request_id == last_id:
                run._retirement_control_until = asyncio.get_running_loop().time()
        return queued

    monkeypatch.setattr(HarnessRun, "_write_control_frame", hold_written_reply)
    monkeypatch.setattr(HarnessRun, "queue_native_reply", close_after_burst)

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "saturated-replies", "fixture unknown request")
        dispatch = await db.get_client_submission(sid, "saturated-replies")
        saved = await db.get_committed_terminal(sid, dispatch["request_id"])

    assert reply_owner is not None and reply_owner.retirement_state == "proven"
    assert not reply_owner._question_replies
    assert refused == list(range(76, last_id + 1))
    assert frames[-1]["content"]["status"] == "failed"
    diagnostics = [frame["code"] for frame in frames if frame["type"] == "recovery" and "code" in frame]
    assert "native_protocol_failed" in diagnostics and "native_response_failed" not in diagnostics
    assert sum(frame.get("code") == -32601 for frame in _wire(work)) == 1
    assert not any(frame.get("response") == {"outcome": {"outcome": "cancelled"}} for frame in _wire(work))
    locations = saved["recording_locations"]
    assert len(locations) == 8 and locations[0]["kind"] == "native_protocol_failed"
    assert all(location["reply_may_have_written"] is False for location in locations[1:])
    assert saved["recording_issues"]["native_response_failed"] == 73
    assert saved["recording_issues"]["native_response_failed_not_written"] == 72
    assert saved["recording_issues"]["native_response_failed_may_have_written"] == 1


async def test_acp_repeated_permission_frame_after_reply_is_not_answered_twice(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "permission-replay", "fixture repeated permission")
        assert frames[-1]["content"]["status"] == "success", frames
        assert [frame["permission_reply"] for frame in _wire(work) if "permission_reply" in frame] == [12, 13]


async def test_provider_auth_refusal_uses_host_sign_in_guidance(acp_installation):
    boot, db, work, agent_id = acp_installation
    (work / "auth-required").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "login", "Hello")
        terminal = frames[-1]["content"]
        assert terminal["code"] == terminal["provider_code"] == "auth_error", frames
        assert "running agy as the account that runs the Octopus service" in terminal["message"]
        assert "Authentication required" in terminal["message"]
        assert not [frame for frame in _wire(work) if frame.get("method") == "session/prompt"]
        assert (await db.get_client_submission(sid, "login"))["native_inputs"][0]["state"] == "not_sent"


async def test_generic_rpc_error_preserves_code_without_exposing_structured_credential(acp_installation):
    boot, _, work, agent_id = acp_installation
    (work / "unavailable").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "unavailable", "Hello", match_request=True)
        second = await _turn(address, sid, "still-unavailable", "Try again", match_request=True)
        outcomes = [frames[-1]["content"] for frames in (first, second)]
        for outcome in outcomes:
            assert outcome["code"] == "preparation_failed" and outcome["provider_code"] == "-32000"
            assert outcome["message"].count("Workspace unavailable") == 1
        assert outcomes[0]["request_id"] != outcomes[1]["request_id"]
        assert outcomes[0]["message"] == outcomes[1]["message"]
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        messages = exported.json()["messages"]
        assert [row["content"] for row in messages if row["type"] == "result"] == outcomes
        visible = json.dumps([first, second, messages])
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
    from server.harness.antigravity_output import ACP_UNNAMED_TOOL, AcpCommandCall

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
        observations = [frame["runtime_metadata"]["record"]["observation"] for frame in frames if frame["type"] == "subagent"]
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


@pytest.mark.parametrize("drift", ["model", "reasoning_effort", "duplicate_reasoning_effort"])
async def test_acp_config_drift_at_last_authority_check_leaves_prompt_unsent(acp_installation, monkeypatch, drift):
    boot, db, work, agent_id = acp_installation
    field = "model" if drift == "model" else "reasoning_effort"
    if field == "reasoning_effort":
        await db.update_agent(agent_id, reasoning_effort="low")
    original = db.require_run_authority
    replace_config = AntigravityDriver._replace_config
    drift_seen = asyncio.Event()

    def observe_config(driver, result):
        replace_config(driver, result)
        if ((drift == "duplicate_reasoning_effort"
             and sum(option.get("id") == "thought_level" for option in driver._config_options) == 2)
                or driver._config_value("model" if field == "model" else "thought_level") == "drifted"):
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
        (work / "drift-before-prompt").write_text(drift)
        monkeypatch.setattr(AntigravityDriver, "_replace_config", observe_config)
        monkeypatch.setattr(db, "require_run_authority", authorize)
        terminal = (await _turn(address, sid, "drift", "Must stay unsent"))[-1]["content"]
        source = "session override" if field == "model" else "Agent default"
        assert terminal["status"] == "failed"
        assert f"{field} from {source}" in terminal["message"] and "session /model" in terminal["message"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello"]
        proof, = (await db.get_client_submission(sid, "drift"))["native_inputs"]
        assert proof["state"] == "rejected" and proof["acceptance_source"] is None
        (work / "drift-before-prompt").unlink()
        frames = await _turn(address, sid, "after-drift", "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False, True]
        task, = await db.list_bg_tasks_for_session(sid)
        assert task["description"] == "current tool"


@pytest.mark.parametrize("field", ["model", "reasoning_effort"])
@pytest.mark.parametrize("reply", ["snapshot", "rpc", "auth"])
async def test_antigravity_cold_resume_reports_source_when_runtime_refuses_a_control(acp_installation, field, reply):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        overrides = {"model": "fixture"} if field == "model" else {}
        sid = await _conversation(client, work, agent_id, **overrides)
        assert (await _turn(address, sid, "first", "Open the native conversation"))[-1]["content"]["status"] == "success"
        if field == "model":
            (work / "resume-overrides").touch()
            (work / "refuse-model-change").write_text(reply)
            source = "session override"
        else:
            await db.update_agent(agent_id, reasoning_effort="high")
            (work / "refuse-effort-change").write_text(reply)
            source = "Agent default"
        result = (await _turn(address, sid, "refused", "Must stay unsent"))[-1]["content"]
        assert result["status"] == "failed", result
        if reply == "auth":
            assert result["code"] == result["provider_code"] == "auth_error"
            assert "running agy as the account that runs the Octopus service" in result["message"]
        else:
            assert f"{field} from {source}" in result["message"] and "session /model" in result["message"]
            if reply == "rpc":
                assert result["provider_code"] == "-32602"
                assert "Selected control value is unavailable" in result["message"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Open the native conversation"]
        assert (await client.get(f"/api/sessions/{sid}")).json()["claude_session_id"] == NATIVE_SESSION
        evidence, = (await db.get_client_submission(sid, "refused"))["native_inputs"]
        assert evidence["thread_id"] == NATIVE_SESSION and evidence["state"] == "not_sent"


async def test_acp_launch_rejects_a_new_binary_selected_after_argv_resolution(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = Path(settings.antigravity_cli_binary)
    preferred = work.parent / "preferred"
    preferred.mkdir()
    replacement = preferred / original.name
    shutil.copy2(original, replacement)
    prepare_spawn = run_module.prepare_spawn
    monkeypatch.setattr(settings, "antigravity_cli_binary", original.name)
    monkeypatch.setenv("PATH", str(original.parent), prepend=":")

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)

        def resolve_then_change(argv, kwargs, **options):
            prepared, arguments = prepare_spawn(argv, kwargs, **options)
            assert prepared[0] == str(original)
            monkeypatch.setenv("PATH", str(preferred), prepend=":")
            return prepared, arguments

        monkeypatch.setattr(run_module, "prepare_spawn", resolve_then_change)
        result = (await _turn(address, sid, "stale-binary", "Must stay unsent"))[-1]["content"]
        assert result["status"] == "failed" and "changed before process startup" in result["message"], result
        assert not _wire(work)
        evidence, = (await db.get_client_submission(sid, "stale-binary"))["native_inputs"]
        assert evidence["state"] == "not_sent"


@pytest.mark.parametrize("binary_source", ["path", "path-symlink", "explicit-relative", "explicit-absolute"])
async def test_antigravity_preserves_executable_path_before_using_the_working_directory(
    acp_installation, monkeypatch, binary_source,
):
    boot, _, work, agent_id = acp_installation
    original = Path(settings.antigravity_cli_binary)
    root = work.parent
    path = "bin"
    if binary_source != "path":
        root = work.parent / "installed"
        (root / "child").mkdir(parents=True)
        (work.parent / "link").symlink_to(root / "child", target_is_directory=True)
        path = "link/../bin"
    binaries = root / "bin"
    binaries.mkdir()
    shutil.copy2(original, binaries / original.name)
    monkeypatch.chdir(work.parent)
    binary = original.name
    if binary_source.startswith("explicit"):
        binary = f"{path}/{binary}"
        if binary_source == "explicit-absolute":
            binary = f"{work.parent}/{binary}"
    else:
        monkeypatch.setenv("PATH", path, prepend=":")
    monkeypatch.setattr(settings, "antigravity_cli_binary", binary)

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        catalog = await client.get(f"/api/backends/{BACKEND}/models", params={"session_id": sid, "model": ""})
        assert catalog.status_code == 200 and catalog.json()["models_verified"] is True, catalog.text
        result = (await _turn(address, sid, "relative-path", "Use the resolved executable"))[-1]["content"]
        assert result["status"] == "success", result
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Use the resolved executable"]


async def test_antigravity_probe_orders_host_defaults_at_launch_after_authorization(acp_installation, monkeypatch):
    from server import deps

    boot, _, work, agent_id = acp_installation
    entered, release = asyncio.Event(), asyncio.Event()
    resolve = deps.resolve_viewer_run_authority

    async def hold_probe(*args, **kwargs):
        task = asyncio.current_task()
        if task is not None and task.get_name() == "harness-short-process-startup" and not entered.is_set():
            entered.set()
            await release.wait()
        return await resolve(*args, **kwargs)

    monkeypatch.setattr(deps, "resolve_viewer_run_authority", hold_probe)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        pending = asyncio.create_task(client.get(f"/api/backends/{BACKEND}/models", params={
            "session_id": sid, "model": "fixture-next",
        }))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert (await _turn(address, sid, "first", "Use the original defaults"))[-1]["content"]["status"] == "success"
            (work / "fixture-host-effort").write_text("high")
        finally:
            release.set()
        refreshed = await pending
        status = (await _turn(address, sid, "next", "Use the new defaults"))[-1]["content"]["status"]
        assert refreshed.status_code == 200 and refreshed.json()["default_reasoning_effort"] == "high", refreshed.text
        assert status == "success"
        assert [frame["effort"] for frame in _wire(work) if "prompt" in frame] == ["low", "high"]


async def test_antigravity_new_turn_keeps_newer_host_evidence_through_cache_eviction(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    opened, release = asyncio.Event(), asyncio.Event()
    request_in_directory = AntigravityDriver._request_in_directory

    async def hold_new(driver, io, method, *args, **kwargs):
        if method == "session/new":
            opened.set()
            await release.wait()
        return await request_in_directory(driver, io, method, *args, **kwargs)

    other = work / "other-scope"
    other.mkdir()
    monkeypatch.setattr(harness_module, "_MODEL_CACHE_SIZE", 1)
    monkeypatch.setattr(AntigravityDriver, "_request_in_directory", hold_new)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        turn = asyncio.create_task(_turn(address, sid, "old-default", "Must stay unsent"))
        try:
            await asyncio.wait_for(opened.wait(), 3)
            (work / "fixture-host-effort").write_text("high")
            endpoint = f"/api/backends/{BACKEND}/models"
            newer = await client.get(endpoint, params={"session_id": sid, "model": "fixture-next"})
            assert newer.status_code == 200 and newer.json()["default_reasoning_effort"] == "high", newer.text
            evict = await client.get(endpoint, params={"cwd": str(other), "model": ""})
            assert evict.status_code == 200 and evict.json()["models_verified"] is True, evict.text
        finally:
            release.set()
        terminal = (await turn)[-1]["content"]
        assert terminal["status"] == "failed" and "native model defaults changed" in terminal["message"], terminal
        assert not [frame for frame in _wire(work) if "prompt" in frame]
        evidence, = (await db.get_client_submission(sid, "old-default"))["native_inputs"]
        assert evidence["state"] == "rejected"


@pytest.mark.parametrize("changed", ["agent", "project", "binary", "host_login"])
async def test_acp_preparation_cannot_send_with_superseded_settings(acp_installation, monkeypatch, changed):
    boot, db, work, agent_id = acp_installation
    if changed == "host_login":
        host = work.parent / "provider-home"
        login = host / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        login.parent.mkdir(parents=True)
        login.write_text("fixture previous login")
        monkeypatch.setenv("HOME", str(host))

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        if changed == "binary":
            request_in_directory = AntigravityDriver._request_in_directory

            async def replace_launched_binary(driver, io, method, *args, **kwargs):
                if method == "session/new":
                    binary = Path(settings.antigravity_cli_binary)
                    replacement = binary.with_suffix(".replacement")
                    replacement.write_bytes(binary.read_bytes())
                    replacement.chmod(0o700)
                    replacement.replace(binary)
                return await request_in_directory(driver, io, method, *args, **kwargs)

            monkeypatch.setattr(AntigravityDriver, "_request_in_directory", replace_launched_binary)
        else:
            require_authority = db.require_run_authority
            changed_once = False

            async def change_before_write(*args):
                nonlocal changed_once
                await require_authority(*args)
                submission = await db.get_client_submission(sid, "drift")
                if changed_once or not submission or not any(
                    item["state"] == "unknown" for item in submission["native_inputs"]
                ):
                    return
                changed_once = True
                if changed == "agent":
                    async with db.configuration_lock:
                        await db.update_agent(agent_id, reasoning_effort="high")
                elif changed == "project":
                    (work / ".gemini").mkdir()
                    (work / ".gemini" / "settings.json").write_text("{}")
                else:
                    login.write_text("fixture new login")

            monkeypatch.setattr(db, "require_run_authority", change_before_write)

        event = (await _turn(address, sid, "drift", "Must stay unsent", match_request=True))[-1]
        terminal = event["content"]
        assert terminal["status"] == "failed" and "changed" in terminal["message"], terminal
        assert not [frame for frame in _wire(work) if "prompt" in frame]
        submission = await db.get_client_submission(sid, "drift")
        proof, = submission["native_inputs"]
        assert proof["state"] == "rejected" and proof["acceptance_source"] is None
        assert terminal["code"] == "preparation_failed"
        assert terminal["provider_code"] == "configuration_changed"
        if changed == "host_login":
            message = ("Antigravity host login, executable or project settings changed before sending the prompt. "
                       "Retry with the current settings.")
            assert terminal["message"] == message
            request_id = submission["request_id"]
            saved = await db.read_session_result(sid, request_id)
            assert saved.outcome is not None and saved.outcome.message == message
            for suffix in ("?view=browser", "/message-export"):
                response = await client.get(f"/api/sessions/{sid}{suffix}")
                assert response.status_code == 200, response.text
                result, = [row["content"] for row in response.json()["messages"]
                           if row["type"] == "result" and row["content"]["request_id"] == request_id]
                assert result["message"] == message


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
        frames = await _turn(address, sid, "conflict", "fixture executor RPC error")
        assert frames[-1]["content"]["status"] == "failed", frames
        proof, = (await db.get_client_submission(sid, "conflict"))["native_inputs"]
        assert proof["state"] == "unknown" and proof["acceptance_source"] is None and proof["rpc_id"]
    async with boot() as (_, address):
        assert (await _turn(address, sid, "retry-text", "Only text"))[-1]["content"]["status"] == "success"
    async with boot() as (_, address):
        frames = await _turn(address, sid, "replay", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success", frames
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False]
        assert not await db.list_bg_tasks_for_session(sid)
        results = [frame for frame in frames if frame["type"] == "tool_result"]
        assert len(results) == 2 and all(frame["runtime_metadata"]["receipt"] is None for frame in results)


async def test_acp_rejects_colliding_mounted_tools_before_writing_prompt(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    list_tools = mcp_http.mounted_tool_names

    async def inventory(url):
        if url.endswith("/mcp/ask/mcp"):
            return ("agent_shared",)
        if url.endswith("/mcp/ask_agent/mcp"):
            return ("shared",)
        return await list_tools(url)

    monkeypatch.setattr(mcp_http, "mounted_tool_names", inventory)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "collision", "Cannot execute with ambiguous tools")
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        assert "Ambiguous Antigravity MCP tool name: mcp_ask_agent_shared" in frames[-1]["content"]["message"]
        proof, = (await db.get_client_submission(sid, "collision"))["native_inputs"]
        assert proof["state"] == "not_sent" and proof["rpc_id"] is None
    assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))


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
            assert tail[-1]["content"]["final_answer"]["source"]["kind"] == "acp"


@pytest.mark.parametrize(("ask_limit", "overall_limit", "native_range"), [
    (15, 0, (300, 300)),
    (420, 0, (480, 480)),
    (0, 480, (510, 540)),
])
async def test_acp_native_ask_preserves_connection_budget_and_original_tool(
    acp_installation, tmp_path, monkeypatch, ask_limit, overall_limit, native_range,
):
    host = tmp_path / "host"
    native_dir = host / ".gemini" / "config"
    native_dir.mkdir(parents=True)
    (native_dir / ".migrated").touch()
    native_config = native_dir / "mcp_config.json"
    original = '{"mcpServers":{"other":{"command":"/usr/bin/false"}}}\n'
    native_config.write_text(original)
    monkeypatch.setenv("HOME", str(host))
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", ask_limit)
    monkeypatch.setattr(settings, "turn_max_seconds", overall_limit)
    wrapper = tmp_path / "bwrap"
    wrapper.write_text(f"""#!{sys.executable}
import os
import sys
from pathlib import Path

arguments = sys.argv[1:]
private_dir = arguments[arguments.index("--tmp-overlay") - 1]
os.environ["OCTOPUS_TEST_AGY_PRIVATE_MCP"] = str(Path(private_dir) / "mcp_config.json")
command = arguments[arguments.index("--") + 1:]
command = command[command.index("--mounted") + 2:]
assert Path(command[command.index("--gemini-dir") + 1]) / "config" == Path(arguments[arguments.index("--tmp-overlay") + 1])
os.write(1, b"mounted\\n")
os.execv(command[0], command)
""")
    wrapper.chmod(0o700)
    monkeypatch.setattr(settings, "antigravity_mcp_bwrap_binary", str(wrapper))

    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "private-ask", "fixture ask")
        question = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        path = f"/api/sessions/{sid}/questions/{question['question_id']}/answer"
        reply = await client.post(path, json={"answers": [{"text": "One answer to the original tool"}]})
        assert reply.status_code == 200, reply.text
        tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert tail[-1]["content"]["status"] == "success"
        assert any(event["type"] == "tool_result" and "One answer to the original tool" in event["output"]
                   for event in tail)

    config, = [entry for entry in _wire(work) if "private_mcp_path" in entry]
    assert native_range[0] <= config["native_ask_timeout"] <= native_range[1]
    assert config["native_mcp_names"] == ["ask", "other"]
    assert "ask" not in config["acp_mcp_names"] and "bg" in config["acp_mcp_names"]
    assert native_config.read_text() == original
    assert not Path(config["private_mcp_path"]).exists()


@pytest.mark.parametrize("ending", ["late_cleanup", "stop_launch", "replace_executable"])
async def test_acp_private_ask_startup_retirement(acp_installation, tmp_path, monkeypatch, ending):
    boot, db, work, agent_id = acp_installation
    home = tmp_path / "host"
    (home / ".gemini/config").mkdir(parents=True)
    (home / ".gemini/config/.migrated").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    wrapper = tmp_path / "bwrap"
    wrapper.write_text(f"""#!{sys.executable}
import os
import sys
from pathlib import Path

Path("mount-entered").touch()
command = sys.argv[sys.argv.index("--") + 1:]
command = command[command.index("--mounted") + 2:]
os.write(1, b"mounted\\n")
os.execv(command[0], command)
""")
    wrapper.chmod(0o700)
    monkeypatch.setattr(settings, "antigravity_mcp_bwrap_binary", str(wrapper))
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", 30)

    def record_fatal(code):
        raise RuntimeError(f"Unexpected service fail-stop {code}")

    monkeypatch.setattr(db.health, "_exit_process", record_fatal)
    parked = asyncio.get_running_loop().create_future()
    release = tmp_path / "release-scan"
    drained = asyncio.Event()
    release_drain = asyncio.Event()
    spawn = asyncio.create_subprocess_exec
    drain = process_groups.drain_process_pipes
    scan = (
        "import pathlib, runpy, sys, time\n"
        "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(.01)\n"
        "sys.argv[:] = sys.argv[2:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )

    async def park_launch(*argv, **kwargs):
        if (not parked.done() and len(argv) >= 3 and str(argv[2]).endswith("/_agy_mcp_config.py")
                and (len(argv) == 3) == (ending == "late_cleanup")):
            process = await spawn(sys.executable, "-I", "-c", scan, str(release), *argv[2:], **kwargs)
            parked.set_result(process)
            return process
        return await spawn(*argv, **kwargs)

    async def hold_cleanup(process):
        if parked.done() and process is parked.result():
            drained.set()
            await release_drain.wait()
        await drain(process)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", park_launch)
    if ending == "late_cleanup":
        monkeypatch.setattr(process_groups, "drain_process_pipes", hold_cleanup)
    if ending == "stop_launch":
        close = HarnessRun.close_admission

        def release_after_stop(run, *, stopped=False):
            close(run, stopped=stopped)
            if stopped:
                release.touch()

        monkeypatch.setattr(HarnessRun, "close_admission", release_after_stop)

    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager, = managers
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "private-start", "fixture response")
        second_turn = None
        try:
            process = await asyncio.wait_for(asyncio.shield(parked), 5)
            if ending == "replace_executable":
                binary = Path(settings.antigravity_cli_binary)
                replacement = tmp_path / "replaced-agy"
                replacement.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath('replacement-ran').touch()\n")
                replacement.chmod(0o700)
                replacement.replace(binary)
                release.touch()
            else:
                assert await manager.interrupt(sid)
            if ending == "late_cleanup":
                await asyncio.wait_for(drained.wait(), 2)
                other = work / "other"
                other.mkdir()
                second = await _conversation(client, other, agent_id)
                second_turn = asyncio.create_task(_turn(address, second, "other-start", "fixture response", match_request=True))
                await asyncio.sleep(2.2)
                assert db.health.cause is None and not manager.session_owner_failed(sid)
                assert (await second_turn)[-1]["content"]["status"] == "success"
                release_drain.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")
                                   and event.get("session_id") == sid)
            terminal = frames[-1]["content"]
            if ending == "replace_executable":
                assert terminal["status"] == "failed" and "executable changed before mount" in terminal["message"]
            else:
                assert terminal["status"] == "interrupted"
            await manager.await_session_execution(sid, timeout=3)
            assert process.returncode is not None and not group_exists(process.pid)
            assert not (work / "mount-entered").exists() and not (work / "replacement-ran").exists()
            assert not [frame for frame in _wire(work) if frame.get("method") in {"session/new", "session/resume"}]
            assert db.health.cause is None and not manager.session_owner_failed(sid)
        finally:
            release.touch()
            release_drain.set()
            if second_turn is not None:
                await asyncio.gather(second_turn, return_exceptions=True)


def test_acp_private_config_preserves_link_targets(tmp_path):
    from server.harness._agy_mcp_config import _rebase_config_links

    source = tmp_path / "original/config"
    configured = tmp_path / "config-alias"
    private = tmp_path / "run/gemini/config"
    overlay = tmp_path / "run/overlay"
    (source / "projects/nested").mkdir(parents=True)
    configured.symlink_to(source)
    overlay.mkdir(parents=True)
    (source / "config.json").write_text("{}")
    (source / "mcp_config.json").symlink_to("../original-mcp")
    (source / "relative-mcp").symlink_to("mcp_config.json")
    (source / "absolute-mcp").symlink_to(configured / "mcp_config.json")
    (source / "absolute-inside").symlink_to(source / "config.json")
    (source / "absolute-configured").symlink_to(configured / "config.json")
    (source / "relative-inside").symlink_to("config.json")
    (source / "projects/external").symlink_to("../../../native-project-current")
    (source / "anchor").symlink_to(".")
    (source / "plugins").symlink_to("anchor/../shared-plugins")
    (source / "absolute-plugins").symlink_to(configured / "anchor/../shared-plugins")
    (source / "deeper").symlink_to("projects/nested")
    (source / "relative-through-deeper").symlink_to("deeper/../../config.json")
    plugins = source.parent / "shared-plugins"
    plugins.symlink_to("plugins-old")
    (source.parent / "plugins-old").write_text("old plugin")
    (source.parent / "plugins-new").write_text("new plugin")
    alias = tmp_path / "native-project-current"
    alias.symlink_to("native-project-old.json")
    (tmp_path / "native-project-old.json").write_text("old")
    (tmp_path / "native-project-new.json").write_text("new")
    (overlay / "mcp_config.json").write_text("merged MCP settings")

    _rebase_config_links(source, configured, private, overlay)

    assert (overlay / "absolute-inside").readlink() == private / "config.json"
    assert (overlay / "absolute-configured").readlink() == private / "config.json"
    assert not (overlay / "relative-mcp").is_symlink()
    assert (overlay / "absolute-mcp").readlink() == private / "mcp_config.json"
    rebased = overlay / "projects/external"
    assert rebased.read_text() == "old"
    alias.unlink()
    alias.symlink_to("native-project-new.json")
    assert rebased.read_text() == "new"
    assert (overlay / "plugins").read_text() == "old plugin"
    assert (overlay / "absolute-plugins").read_text() == "old plugin"
    plugins.unlink()
    plugins.symlink_to("plugins-new")
    assert (overlay / "plugins").read_text() == "new plugin"
    assert (overlay / "absolute-plugins").read_text() == "new plugin"
    assert not (overlay / "relative-through-deeper").is_symlink()
    assert not (overlay / "relative-inside").is_symlink()
    assert (overlay / "mcp_config.json").read_text() == "merged MCP settings"
    assert (source / "mcp_config.json").readlink() == Path("../original-mcp")


@pytest.mark.parametrize("transport", ["rest", "websocket"])
async def test_acp_native_form_rejects_lossy_wire_numbers_before_claim(acp_installation, monkeypatch, transport):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "raw-form", "fixture native typed form numeric bounds")
        question = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        answer_url = f"/api/sessions/{sid}/questions/{question['question_id']}/answer"
        content = {"approved": False, "amount": "INTEGER", "ratio": "NUMBER", "color": "2", "choices": [], "note": ""}
        terminal_seen = False
        for index, (integer, number, allowed) in enumerate([
            ("0", "1e309", False),
            ("9007199254740990.5", "0.1", False),
            ("1e-400", "0.1", False),
            ("0", "1.00000000000000001", False),
            ("9.007199254740991e15", "1e-1", True),
        ]):
            form = {"version": 1, "kind": "acp_form", "action": "accept", "content": content}
            data = {"answers": form}
            command_id = f"raw-answer-{index}"
            if transport == "websocket":
                data.update(type="answer_question", session_id=sid, question_id=question["question_id"],
                            request_id=question["request_id"], attempt_id=question["attempt_id"],
                            client_command_id=command_id)
            body = json.dumps(data).replace('"INTEGER"', integer).replace('"NUMBER"', number)
            if transport == "rest":
                response = await client.post(answer_url, content=body, headers={"Content-Type": "application/json"})
                expected = 422 if number == "1e309" else 200 if allowed else 400
                assert response.status_code == expected, response.text
            else:
                await socket.send(body)
                events = await _events(socket, lambda event, command_id=command_id: event["type"] == "command_receipt"
                                       and event.get("client_command_id") == command_id)
                receipt = events[-1]
                terminal_seen = any(event["type"] == "result" and event.get("terminal") for event in events)
                assert receipt["accepted"] == allowed, receipt
                if not allowed:
                    assert receipt["code"] == "invalid_command"
            if not allowed:
                assert not any("native_form_response" in entry for entry in _wire(work))
                assert (await client.get(answer_url.removesuffix("/answer") + "/result")).json()["state"] == "pending"
        if not terminal_seen:
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        reply, = [entry["native_form_response"] for entry in _wire(work) if "native_form_response" in entry]
        assert reply == {"action": "accept", "content": {**content, "amount": 9007199254740991, "ratio": 0.1}}


async def test_acp_native_form_validates_and_returns_original_values(acp_installation, monkeypatch):
    from server.db.sessions import prepare_imported_message_rows
    from server.models import MessageContent

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "typed-form", "fixture native typed form near bound")
            frames = await _events(socket, lambda event: event["type"] == "question_request"
                                   or event["type"] == "result" and event.get("terminal"))
            question = frames[-1]
            assert question["type"] == "question_request", (question, _wire(work))
            form = question["form"]
            assert form["requested_schema"]["properties"]["color"]["oneOf"] == [{"const": "2", "title": "Amber"}]
            detail = await client.get(f"/api/sessions/{sid}?view=browser")
            pending, = detail.json()["pending_questions"]
            assert pending["body_state"] == "inline" and pending["form"] == form
            assert len(form["requested_schema"]["properties"]["note"]["description"]) == 14000
            url = f"/api/sessions/{sid}/questions/{question['question_id']}"
            content = {"approved": False, "amount": 0, "color": "2", "choices": ["x", "y"], "note": "First\nSecond 🐙"}
            submitted = {"version": 1, "kind": "acp_form", "action": "accept", "content": content}
            chat = managers[0].get_session(sid)
            assert chat is not None and chat._run.backend is not None
            bearer = mint(sid, user_id=chat.user_id, run_lease_id=chat._run.backend.run_lease_id)
            agent_headers = {"Authorization": f"Bearer {bearer}"}
            assert (await client.get(f"{url}/result", headers=agent_headers)).status_code == 200
            assert (await client.post(f"{url}/answer", json={"answers": submitted}, headers=agent_headers)).status_code == 404
            assert (await client.delete(url, headers=agent_headers)).status_code == 404
            invalid = {**submitted, "content": {**content, "amount": False, "color": "Amber"}}
            answer = await client.post(f"{url}/answer", json={"answers": invalid})
            assert answer.status_code == 400, answer.text
            answer = await client.post(f"{url}/answer", json={"answers": {**submitted, "version": True}})
            assert answer.status_code == 422, answer.text
            invalid = {**submitted, "content": {**content, "note": "\ud800"}}
            answer = await client.post(f"{url}/answer", content=json.dumps({"answers": invalid}),
                                       headers={"Content-Type": "application/json"})
            assert answer.status_code == 400, answer.text
            original = await client.get(f"{url}/result")
            assert original.json()["state"] == "pending"
            assert not any("native_form_response" in entry for entry in _wire(work))
            answer = await client.post(f"{url}/answer", json={"answers": submitted})
            assert answer.status_code == 200, answer.text
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == "success", tail[-1]
            assert any(event["type"] == "question_answer" for event in tail)
            disposition, = [entry["native_form_response"] for entry in _wire(work) if "native_form_response" in entry]
            assert disposition == {"action": "accept", "content": content}
            committed = await client.get(f"{url}/result")
            assert committed.json()["state"] == "resolved"
            assert committed.json()["resolution"]["form_answer"] == submitted
        browser = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
        request, = [row for row in browser["messages"] if row["type"] == "question_request"]
        assert request["tool_input"]["form"] == form
        assert browser["pending_questions"] == []
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        records = exported.json()["messages"]
        opening = next(row for row in records if row["type"] == "question_request")
        settlement = next(row for row in records if row["type"] == "question_answer")
        isolated_records = []
        for record in (opening, settlement):
            standalone = {"name": "Truncated record", "working_dir": str(work), "agent_id": agent_id,
                          "typed_transcript": True, "messages": [record]}
            restored = await client.post("/api/sessions/import", json={**standalone, "backend": BACKEND})
            assert restored.status_code == 201, restored.text
            isolated_records.append(restored.json()["id"])
            for foreign_backend in ("claude-code", "codex"):
                refused = await client.post("/api/sessions/import", json={**standalone, "backend": foreign_backend})
                assert refused.status_code == 400, refused.text
        copied = await client.post("/api/sessions/import", json={"name": "Restored form", "working_dir": str(work),
            "backend": BACKEND, "agent_id": agent_id, "typed_transcript": True, "messages": records})
        assert copied.status_code == 201, copied.text
        copy_id = copied.json()["id"]
        copied_result = (await client.get(f"/api/sessions/{copy_id}/questions/{question['question_id']}/result")).json()
        assert copied_result["resolution"]["form_answer"] == submitted
        assert copied.json()["pending_questions"] == []
        sparse = json.loads(json.dumps(records))
        terminal = next(row for row in sparse if row["type"] == "result")
        original_reply = terminal["tool_input"]["native_response_evidence"]["current"][0]
        terminal["tool_input"]["native_response_evidence"] = {"version": 1, "current": [
            original_reply, *[
                {**original_reply, "rpc_id": f"refused-{index}", "rpc_key": f"{index:064x}", "question_id": None,
                 "local_choice": "unsupported", "protocol_action": "cancel", "reason": "unsupported_schema"}
                for index in range(299)
            ],
        ]}
        sparse_copy = await client.post("/api/sessions/import", json={"name": "Sparse reply arrays",
            "working_dir": str(work), "backend": BACKEND, "agent_id": agent_id,
            "typed_transcript": True, "messages": sparse})
        assert sparse_copy.status_code == 201, sparse_copy.text
        sparse_id = sparse_copy.json()["id"]
        browser_copy = (await client.get(f"/api/sessions/{sparse_id}?view=browser")).json()
        summary = next(row for row in browser_copy["messages"] if row["type"] == "result")
        assert summary["tool_input"]["form_replies_deferred"] is True
        detail = (await client.get(f"{summary['detail_ref']}?view=browser")).json()
        assert detail["tool_input"]["native_response_evidence"] == terminal["tool_input"]["native_response_evidence"]
        partial = [row for row in records if row["type"] != "question_request"]
        partial_copy = await client.post("/api/sessions/import", json={"name": "Partial form history",
            "working_dir": str(work), "backend": BACKEND, "agent_id": agent_id,
            "typed_transcript": True, "messages": partial})
        assert partial_copy.status_code == 201, partial_copy.text
        only_answer = json.loads(json.dumps(next(row for row in partial if row["type"] == "question_answer")))
        untyped = {"name": "Untyped form history", "working_dir": str(work), "backend": BACKEND,
                   "agent_id": agent_id, "messages": [only_answer]}
        only_answer["tool_input"]["question_resolution"]["form_answer"]["content"]["amount"] = "EXACT_VALUE"
        untyped_response = await client.post("/api/sessions/import", headers={"Content-Type": "application/json"},
                                             content=json.dumps(untyped).replace('"EXACT_VALUE"', "1.00000000000000001"))
        assert untyped_response.status_code == 400, untyped_response.text
        assert untyped_response.json()["detail"] == "versioned_history_requires_typed_transcript"
        for history in (records, partial):
            damaged_numbers = json.loads(json.dumps(history))
            answer = next(row for row in damaged_numbers if row["type"] == "question_answer")
            answer["tool_input"]["question_resolution"]["form_answer"]["content"]["amount"] = 9007199254740993
            with pytest.raises(ValueError, match="Invalid ACP form record"):
                prepare_imported_message_rows("restoring", [MessageContent.model_validate(row) for row in damaged_numbers],
                                              typed_backend=BACKEND)
            unsafe = await client.post("/api/sessions/import", json={**untyped, "typed_transcript": True,
                                      "messages": damaged_numbers})
            assert unsafe.status_code == 400, unsafe.text
        precise = json.loads(json.dumps(records))
        original_answer = next(row for row in precise if row["type"] == "question_answer")
        original_answer["tool_input"]["question_resolution"]["form_answer"]["content"]["amount"] = "EXACT_VALUE"
        body = json.dumps({"name": "Damaged form", "working_dir": str(work), "backend": BACKEND,
                           "agent_id": agent_id, "typed_transcript": True, "messages": precise})
        raw_refusal = await client.post("/api/sessions/import", headers={"Content-Type": "application/json"},
                                       content=body.replace('"EXACT_VALUE"', "1e-400"))
        assert raw_refusal.status_code == 400, raw_refusal.text
        for missing in ("native_question", "form_version", "server_request_id", "mismatched_question_id", "closed_accept",
                        "reply_before_question", "choice_before_question", "form_answer", "choice_input",
                        "untyped_choice_before_question", "duplicate_choice"):
            damaged = json.loads(json.dumps(records))
            opener = next(row for row in damaged if row["type"] == "question_request")
            choice = next(row for row in damaged if row["type"] == "question_answer")
            terminal = next(row for row in damaged if row["type"] == "result")
            if missing == "native_question":
                del opener["tool_input"]["native_question"]
            elif missing == "form_version":
                del opener["tool_input"]["form"]["version"]
            elif missing == "server_request_id":
                del opener["tool_input"]["native_question"]["server_request_id"]
            elif missing in ("mismatched_question_id", "reply_before_question"):
                terminal["tool_input"]["native_response_evidence"]["current"][0]["question_id"] = "another-question"
                if missing == "reply_before_question":
                    opener["seq"] = records[-1]["seq"] + 1
                    damaged.remove(choice)
            elif missing == "closed_accept":
                choice["tool_input"]["question_resolution"]["disposition"] = "closed"
            elif missing == "form_answer":
                del choice["tool_input"]["question_resolution"]["form_answer"]
            elif missing == "choice_input":
                choice["tool_input"] = None
            elif missing == "duplicate_choice":
                duplicate = json.loads(json.dumps(choice))
                duplicate["seq"] = damaged[-1]["seq"] + 1
                duplicate["tool_input"]["question_resolution"]["form_answer"]["content"]["amount"] = 1
                duplicate["content"] = json.dumps({**submitted["content"], "amount": 1})
                damaged.append(duplicate)
            else:
                if missing == "untyped_choice_before_question":
                    del choice["tool_input"]["question_resolution"]["form_answer"]
                choice["seq"], opener["seq"] = opener["seq"], choice["seq"]
            damaged.sort(key=lambda row: row["seq"])
            refusal = await client.post("/api/sessions/import", json={"name": "Damaged form", "working_dir": str(work),
                "backend": BACKEND, "agent_id": agent_id, "typed_transcript": True, "messages": damaged})
            assert refusal.status_code == 400, (missing, refusal.text)
    from server.crypto import master_key
    from server.db.portability import snapshot_account

    transfer = work.parent / "account-transfer.sqlite"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        assert verify_main(backup) == CURRENT_VERSION
        for restored_id in isolated_records:
            backup.execute("SAVEPOINT wrong_form_backend")
            backup.execute("UPDATE sessions SET backend='claude-code' WHERE id=?", (restored_id,))
            with pytest.raises(RuntimeError, match="invalid ACP form record"):
                verify_main(backup)
            backup.execute("ROLLBACK TO wrong_form_backend")
            backup.execute("RELEASE wrong_form_backend")
        restored, = backup.execute("SELECT tool_input FROM messages WHERE session_id=? AND type='question_answer'", (sid,)).fetchone()
        assert json.loads(restored)["question_resolution"]["form_answer"] == submitted
        for kind, mutation in (
            ("question_answer", "json_set(tool_input,'$.question_resolution.form_answer.content.color','Amber')"),
            ("question_answer", "json_remove(tool_input,'$.question_resolution.form_answer')"),
            ("question_answer", "replace(json_set(tool_input,'$.question_resolution.form_answer.content.amount',"
             "'EXACT_VALUE'),'\"EXACT_VALUE\"','1e-400')"),
            ("question_answer", "NULL"),
            ("question_request", "json_remove(tool_input,'$.native_question')"),
            ("question_request", "json_remove(tool_input,'$.form.version')"),
            ("question_request", "json_remove(tool_input,'$.native_question.server_request_id')"),
            ("result", "json_set(tool_input,'$.native_response_evidence.current[0].question_id','another-question')"),
            ("question_answer", "json_set(tool_input,'$.question_resolution.disposition','closed')"),
        ):
            backup.execute("SAVEPOINT damage_form")
            backup.execute(f"UPDATE messages SET tool_input={mutation} WHERE session_id=? AND type=?", (sid, kind))
            with pytest.raises(RuntimeError, match="invalid ACP form record"):
                verify_main(backup)
            backup.execute("ROLLBACK TO damage_form")
            backup.execute("RELEASE damage_form")
        for kind in ("question_answer", "result"):
            backup.execute("SAVEPOINT early_form_fact")
            backup.execute("UPDATE messages SET seq=seq+10000 WHERE session_id=? AND type='question_request'", (sid,))
            if kind == "result":
                backup.execute("DELETE FROM messages WHERE session_id=? AND type='question_answer'", (sid,))
                backup.execute(
                    "UPDATE messages SET tool_input=json_set(tool_input,'$.native_response_evidence.current[0].question_id',?)"
                    " WHERE session_id=? AND type='result'", ("another-question", sid),
                )
            with pytest.raises(RuntimeError, match="invalid ACP form record"):
                verify_main(backup)
            backup.execute("ROLLBACK TO early_form_fact")
            backup.execute("RELEASE early_form_fact")
        backup.execute("SAVEPOINT early_untyped_choice")
        backup.execute("UPDATE messages SET seq=seq+10000 WHERE session_id=? AND type='question_request'", (sid,))
        backup.execute(
            "UPDATE messages SET tool_input=json_remove(tool_input,'$.question_resolution.form_answer')"
            " WHERE session_id=? AND type='question_answer'", (sid,),
        )
        with pytest.raises(RuntimeError, match="invalid ACP form record"):
            verify_main(backup)
        backup.execute("ROLLBACK TO early_untyped_choice")
        backup.execute("RELEASE early_untyped_choice")
        backup.execute("SAVEPOINT duplicate_choice")
        backup.execute("""
            INSERT INTO messages (session_id, seq, role, type, content, tool_use_id, tool_input)
            SELECT session_id, seq+10000, role, type, content, tool_use_id,
                json_set(tool_input,'$.question_resolution.form_answer.content.amount',1)
            FROM messages WHERE session_id=? AND type='question_answer'
        """, (sid,))
        with pytest.raises(RuntimeError, match="invalid ACP form record"):
            verify_main(backup)
        backup.execute("ROLLBACK TO duplicate_choice")
        backup.execute("RELEASE duplicate_choice")
        for retain_question in (True, False):
            backup.execute("SAVEPOINT unsafe_integer")
            if not retain_question:
                backup.execute("DELETE FROM messages WHERE session_id=? AND type='question_request'", (sid,))
            backup.execute(
                "UPDATE messages SET tool_input=json_set(tool_input,'$.question_resolution.form_answer.content.amount',"
                "9007199254740993) WHERE session_id=? AND type='question_answer'", (sid,),
            )
            with pytest.raises(RuntimeError, match="invalid ACP form record"):
                verify_main(backup)
            backup.execute("ROLLBACK TO unsafe_integer")
            backup.execute("RELEASE unsafe_integer")
        source.row_factory = sqlite3.Row
        owner, = source.execute("SELECT user_id FROM sessions WHERE id=?", (sid,)).fetchone()
        snapshot_account(source, transfer, owner, key=master_key())
    with closing(sqlite3.connect(transfer)) as moved:
        assert verify_main(moved) == CURRENT_VERSION
        assert moved.execute("SELECT count(*) FROM messages").fetchone() == (0,)


@pytest.mark.parametrize("phase", ["saving choice", "before write", "after write"])
async def test_acp_native_form_stop_preserves_saved_choice_and_single_wire_disposition(
    acp_installation, monkeypatch, phase,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    managers = []
    entered = asyncio.Event()
    release = asyncio.Event()
    write_frame = HarnessRun._write_control_frame

    async def hold_drain(run, data, **kwargs):
        if json.loads(data).get("id") != "fixture-form:1":
            await write_frame(run, data, **kwargs)
            return
        process = run._process
        assert process is not None and process.stdin is not None
        drain = process.stdin.drain

        async def wait_for_release():
            entered.set()
            await release.wait()
            await drain()

        with monkeypatch.context() as patch:
            patch.setattr(process.stdin, "drain", wait_for_release)
            await write_frame(run, data, **kwargs)

    if phase == "after write":
        monkeypatch.setattr(HarnessRun, "_write_control_frame", hold_drain)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "stop-form", "fixture native typed form")
        prefix = await _events(socket, lambda event: event["type"] == "question_request")
        question = prefix[-1]
        question_url = f"/api/sessions/{sid}/questions/{question['question_id']}"
        run = managers[0].get_session(sid)._run.backend
        assert run is not None
        if phase == "saving choice":
            persist = managers[0]._persist_message

            async def hold_committed_choice(session, message, **kwargs):
                seq = await persist(session, message, **kwargs)
                if message.type == "question_answer":
                    entered.set()
                    await release.wait()
                return seq

            monkeypatch.setattr(managers[0], "_persist_message", hold_committed_choice)
        if phase == "before write":
            await run._write_lock.acquire()
        content = {"approved": False, "amount": 0, "color": "2", "choices": [], "note": ""}
        accepted = {"version": 1, "kind": "acp_form", "action": "accept", "content": content}
        submit = asyncio.create_task(client.post(f"{question_url}/answer", json={"answers": accepted}))
        try:
            if phase == "before write":
                answer = await submit
                assert answer.status_code == 200, answer.text
            else:
                await asyncio.wait_for(entered.wait(), 3)
            await _stop(socket, sid, prefix)
            async with asyncio.timeout(3):
                while run.admission_closed_at is None:
                    await asyncio.sleep(0)
                if phase == "saving choice":
                    while not any(entry.get("native_form_response") == {"action": "cancel"} for entry in _wire(work)):
                        await asyncio.sleep(.01)
        finally:
            if phase == "before write":
                run._write_lock.release()
            release.set()
            await submit
        assert submit.result().status_code == 200, submit.result().text
        await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        committed = (await client.get(f"{question_url}/result")).json()
        assert committed["resolution"]["form_answer"] == accepted
        expected = {"action": "accept", "content": content} if phase == "after write" else {"action": "cancel"}
        disposition, = [entry["native_form_response"] for entry in _wire(work) if "native_form_response" in entry]
        assert disposition == expected
        saved = (await client.get(f"/api/sessions/{sid}")).json()["messages"]
        fact, = [fact for row in saved if row["type"] == "result"
                 for fact in row["tool_input"]["native_response_evidence"]["current"]]
        assert fact["question_id"] == question["question_id"] and fact["local_choice"] == "accept"
        assert fact["protocol_action"] == expected["action"] and fact["delivery"] == "drained"
        assert fact.get("reason") == (None if phase == "after write" else "parent_stopped")


async def test_acp_native_form_cancels_one_child_and_unpauses_only_after_its_sibling(
    acp_installation, monkeypatch,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities",
                        lambda: {"elicitation": {"form": {}}, "subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "child-forms", "fixture native typed form child siblings")
        first = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        second = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        for question, label in ((first, "Worker a"), (second, "Worker b")):
            source = question["form"]["source"]
            assert (source["scope"], source["label"], source["tool_call_id"]) == ("child", label, "child-form-tool")
        active = managers[0].get_session(sid)._run.question_clock
        assert active is not None
        assert active.waiting_questions == {first["question_id"], second["question_id"]}
        assert active.idle_deadline is None
        try:
            (work / "cancel-first-child-form").touch()
            closed = (await _events(socket, lambda event: event["type"] == "question_closed"))[-1]
            assert (closed["question_id"], closed["reason"]) == (first["question_id"], "native_resolved")
            pending = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["pending_questions"]
            assert [entry["question_id"] for entry in pending] == [second["question_id"]]
            assert active.waiting_questions == {second["question_id"]} and active.idle_deadline is None
            response = await client.post(f"/api/sessions/{sid}/questions/{second['question_id']}/answer", json={
                "answers": {"version": 1, "kind": "acp_form", "action": "accept", "content": {"value": False}},
            })
            assert response.status_code == 200, response.text
            assert active.waiting_questions == set() and active.idle_deadline is not None
        finally:
            (work / "finish-child-forms").touch()
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "success"
        assert [(row["child"], row["child_form_response"]) for row in _wire(work) if "child_form_response" in row] == [
            ("child-a", {"action": "cancel"}), ("child-b", {"action": "accept", "content": {"value": False}}),
        ]


async def test_acp_native_form_after_root_reply_retires_only_the_completed_tool(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities",
                        lambda: {"elicitation": {"form": {}}, "subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "late-root-forms", "fixture native typed form late root tools")
        first = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        second = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        assert [event["form"]["source"]["tool_call_id"] for event in (first, second)] == ["tail-a", "tail-b"]
        (work / "finish-first-root-form-tool").touch()
        closed = (await _events(socket, lambda event: event["type"] == "question_closed"))[-1]
        assert (closed["question_id"], closed["reason"]) == (first["question_id"], "native_resolved")
        pending = (await client.get(f"/api/sessions/{sid}")).json()["pending_questions"]
        assert [entry["question_id"] for entry in pending] == [second["question_id"]]
        reply = await client.post(f"/api/sessions/{sid}/questions/{second['question_id']}/answer", json={
            "answers": {"version": 1, "kind": "acp_form", "action": "accept", "content": {"value": False}},
        })
        assert reply.status_code == 200, reply.text
        outcome = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert outcome["content"]["status"] == "success"
        assert [(row["late_root_form"], row["native_form_response"]) for row in _wire(work) if "late_root_form" in row] == [
            ("fixture-form:tail-a", {"action": "cancel"}),
            ("fixture-form:tail-b", {"action": "accept", "content": {"value": False}}),
        ]


async def test_acp_native_form_disconnect_keeps_the_original_unwritten_obligation(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "disconnect-form", "fixture native typed form disconnect")
        question = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        (work / "disconnect-original-form").touch()
        result = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert result["content"]["status"] == "failed"
        saved = (await client.get(f"/api/sessions/{sid}")).json()
        assert saved["pending_questions"] == []
        fact, = [fact for row in saved["messages"] if row["type"] == "result"
                 for fact in row["tool_input"]["native_response_evidence"]["current"]]
        assert fact["question_id"] == question["question_id"]
        assert fact["protocol_action"] is None and fact["delivery"] == "not_written"
        assert not any("native_form_response" in row for row in _wire(work))


@pytest.mark.parametrize(("action", "expected_reason"), [
    ("decline", "declined"), ("cancel", "user_cancelled"), ("native cancel", "native_resolved"),
    ("expired", "expired"), ("stop", "parent_stopped"), ("delete", "cancelled"),
])
async def test_acp_native_form_closes_original_scope_once(acp_installation, monkeypatch, action, expected_reason):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    if action == "expired":
        monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", 1)
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            scenario = action if action in {"native cancel", "expired"} else "request scoped"
            await _send(socket, sid, "form-close", f"fixture native typed form {scenario}")
            prefix = await _events(socket, lambda event: event["type"] == "question_request")
            question = prefix[-1]
            expected_scope = "request" if scenario == "request scoped" else "root"
            assert question["form"]["source"]["scope"] == expected_scope
            url = f"/api/sessions/{sid}/questions/{question['question_id']}"
            if action == "native cancel":
                (work / "cancel-original-form").touch()
            elif action == "stop":
                await _stop(socket, sid, prefix)
            elif action == "delete":
                assert (await client.delete(url)).status_code == 200
            elif action != "expired":
                await socket.send(json.dumps({
                    "type": "answer_question", "session_id": sid, "question_id": question["question_id"],
                    "request_id": question["request_id"], "attempt_id": question["attempt_id"],
                    "client_command_id": "close-form-once",
                    "answers": {"version": 1, "kind": "acp_form", "action": action},
                }))
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        evidence = (await client.get(f"{url}/result")).json()
        assert evidence["reason"] == expected_reason
        if action in {"decline", "cancel"}:
            assert evidence["resolution"]["form_answer"] == {"version": 1, "kind": "acp_form", "action": action}
            assert evidence["resolution"]["client_command_id"] == "close-form-once"
        repeat = await client.post(f"{url}/answer", json={"answers": {
            "version": 1, "kind": "acp_form", "action": "decline",
        }})
        assert repeat.status_code == 404, repeat.text
        expected_action = "decline" if action == "decline" else "cancel"
        assert [row["native_form_response"] for row in _wire(work) if "native_form_response" in row] == [
            {"action": expected_action},
        ]
        assert events[-1]["content"]["status"] == ("interrupted" if action == "stop" else "success")
        messages = (await client.get(f"/api/sessions/{sid}")).json()["messages"]
        reply, = [fact for row in messages if row["type"] == "result"
                  for fact in row["tool_input"]["native_response_evidence"]["current"]
                  if fact["question_id"] == question["question_id"]]
        assert reply["protocol_action"] == expected_action and reply["delivery"] == "drained"
        if action not in {"decline", "expired", "delete"}:
            return

        # Both retained-history entry points enforce the same closure contract.
        records = (await client.get(f"/api/sessions/{sid}/message-export")).json()["messages"]
        import_args = {"name": "Closed form history", "working_dir": str(work), "backend": BACKEND,
                       "agent_id": agent_id, "typed_transcript": True}
        for history in (records, [row for row in records if row["type"] != "question_request"]):
            restored = await client.post("/api/sessions/import", json={**import_args, "messages": history})
            assert restored.status_code == 201, restored.text
        mutations = ("attempt", "disposition", "order", "missing details", "wrong message identity")
        if action == "decline":
            mutations += ("missing explicit choice",)
        elif action == "expired":
            mutations += ("account expiry",)
        else:
            mutations += ("agent close", "shadowed original", "ordinary duplicate after closure")
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
            source.backup(backup)
            assert verify_main(backup) == CURRENT_VERSION
            for mutation in mutations:
                damaged = json.loads(json.dumps(records))
                opener = next(row for row in damaged if row["type"] == "question_request")
                closed = next(row for row in damaged if row["type"] == "question_closed")
                resolution = closed["tool_input"]["question_resolution"]
                backup.execute("SAVEPOINT damage_closure")
                if mutation == "attempt":
                    resolution["attempt_id"] = "wrong-attempt"
                elif mutation == "disposition":
                    resolution["disposition"] = "answered"
                elif mutation == "missing explicit choice":
                    del resolution["form_answer"]
                elif mutation == "missing details":
                    closed["tool_input"] = None
                elif mutation == "wrong message identity":
                    closed["tool_use_id"] = "wrong-question"
                elif mutation == "account expiry":
                    resolution["source"] = {"kind": "account", "user_id": "account"}
                elif mutation == "agent close":
                    resolution["source"] = {"kind": "agent", "user_id": "account"}
                elif mutation in {"shadowed original", "ordinary duplicate after closure"}:
                    scope = {key: f"ordinary-{key}" for key in ("request_id", "attempt_id", "work_id")}
                    ordinary = {"questions": [{"question": "Ordinary question"}], **scope}
                    duplicate = {**opener, "seq": damaged[-1]["seq"] + 1, "tool_input": ordinary}
                    if mutation == "shadowed original":
                        duplicate["seq"] = closed["seq"]
                        closed["seq"] = damaged[-1]["seq"] + 1
                        backup.execute(
                            "UPDATE messages SET seq=? WHERE session_id=? AND type='question_closed'",
                            (closed["seq"], sid),
                        )
                        resolution.update(scope)
                    backup.execute("""
                        INSERT INTO messages (session_id,seq,role,type,tool_use_id,tool_input)
                        VALUES (?,?,'assistant','question_request',?,?)
                    """, (sid, duplicate["seq"], duplicate["tool_use_id"], json.dumps(ordinary)))
                    damaged.append(duplicate)
                else:
                    closed["seq"], opener["seq"] = opener["seq"], closed["seq"]
                    backup.execute("UPDATE messages SET seq=-1 WHERE session_id=? AND type='question_request'", (sid,))
                backup.execute(
                    "UPDATE messages SET seq=?,tool_use_id=?,tool_input=? WHERE session_id=? AND type='question_closed'",
                    (closed["seq"], closed["tool_use_id"],
                     json.dumps(closed["tool_input"]) if closed["tool_input"] is not None else None, sid),
                )
                if mutation == "order":
                    backup.execute("UPDATE messages SET seq=? WHERE session_id=? AND type='question_request'", (opener["seq"], sid))
                with pytest.raises(RuntimeError, match="invalid ACP form record"):
                    verify_main(backup)
                backup.execute("ROLLBACK TO damage_closure")
                backup.execute("RELEASE damage_closure")
                damaged.sort(key=lambda row: row["seq"])
                refused = await client.post("/api/sessions/import", json={**import_args, "messages": damaged})
                assert refused.status_code == 400, (mutation, refused.text)


@pytest.mark.parametrize(("scenario", "expected_error", "expected_reason"), [
    ("unrepresentable", None, "unsupported_schema"),
    ("oversized", None, "unsupported_schema"),
    ("sensitive", None, "sensitive_input"),
    ("payment credentials", None, "sensitive_input"),
    ("authenticator code", None, "sensitive_input"),
    ("bank pin", None, "sensitive_input"),
    ("login passcode", None, "sensitive_input"),
    ("localized login passcode", None, "sensitive_input"),
    ("sign-in code", None, "sensitive_input"),
    ("code used to sign in", None, "sensitive_input"),
    ("authorization code", None, "sensitive_input"),
    ("government identifier", None, "sensitive_input"),
    ("crlf default", None, "unsupported_schema"),
    ("cr default", None, "unsupported_schema"),
    ("lossy schema bound", None, "unsupported_schema"),
    ("overflowing schema bound", None, "unsupported_schema"),
    ("wide schema integer", None, "unsupported_schema"),
    ("ambiguous labels", None, "unsupported_schema"),
    ("unbound tool", None, "unsupported_scope"),
    ("unbound request", None, "unsupported_scope"),
    ("missing scope", -32602, "unsupported_scope"),
    ("url", -32602, None),
])
async def test_acp_native_form_disposes_unavailable_requests(
    acp_installation, monkeypatch, scenario, expected_error, expected_reason,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "form-unsupported", f"fixture native typed form {scenario}")
            events = await _events(socket, lambda event: event["type"] == "question_request"
                                   or event["type"] == "result" and event.get("terminal"))
        assert not any(event["type"] == "question_request" for event in events)
        assert events[-1]["content"]["status"] == "success"
        reply, = [row for row in _wire(work) if "native_form_response" in row]
        if expected_error is None:
            assert reply["native_form_response"] == {"action": "cancel"}
        else:
            assert reply["native_form_error"]["code"] == expected_error
        saved = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert not any(row["type"] in {"question_request", "question_answer"} for row in saved)
        if expected_reason == "sensitive_input":
            export = await client.get(f"/api/sessions/{sid}/message-export")
            assert export.is_success and "fixture-sensitive-value" not in export.text
            assert not any(row["type"] in {"question_request", "question_answer"} for row in export.json()["messages"])
        fact, = [fact for row in saved if row["type"] == "result"
                 for fact in row["tool_input"]["native_response_evidence"]["current"]]
        assert fact.get("reason") == expected_reason
        if scenario == "missing scope":
            assert fact["session_id"] is None


@pytest.mark.parametrize("scenario", ["overflow outside schema", "wide integer outside schema", "invalid schema constant"])
async def test_acp_native_form_keeps_envelope_number_validation_strict(acp_installation, monkeypatch, scenario):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "malformed-form", f"fixture native typed form {scenario}")
        assert events[-1]["content"]["status"] == "failed"
        assert not any(event["type"] == "question_request" for event in events)
        assert not any("native_form_response" in entry for entry in _wire(work))


@pytest.mark.parametrize(("scenario", "outcome"), [("early completion", "success"), ("duplicate conflict", "failed")])
async def test_acp_native_form_closes_when_original_request_loses_eligibility(acp_installation, monkeypatch, scenario, outcome):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        events = await _turn(address, sid, "lost-form", f"fixture native typed form {scenario}")
        assert events[-1]["content"]["status"] == outcome
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        assert detail["pending_questions"] == []
        requests = [row for row in detail["messages"] if row["type"] == "question_request"]
        assert len(requests) <= 1
        replies = [entry["native_form_response"] for entry in _wire(work) if "native_form_response" in entry]
        assert replies == [{"action": "cancel"}]


async def test_acp_native_form_unattended_schedule_needs_input(acp_installation, monkeypatch):
    from server.scheduler import ScheduleRunner
    from tests.schedule_support import dispatch_schedule, save_schedule

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        runner = ScheduleRunner(managers[0], db)
        schedule = "acp-unattended-form"
        sid = await _conversation(client, work, agent_id)
        await save_schedule(db, schedule_id=schedule, agent_id=agent_id, name="Check form handling",
                            prompt="fixture native typed form", interval_seconds=60, origin_session_id=sid,
                            created_at="2026-01-01T00:00:00+00:00")
        await runner.initialize(paused=True)
        try:
            await asyncio.wait_for(dispatch_schedule(runner, schedule), 5)
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            row = await db.get_schedule_definition(schedule)
            detail = (await client.get(f"/api/sessions/{row['last_run_session_id']}")).json()
            assert detail["pending_questions"] == []
            closed, = [message for message in detail["messages"] if message["type"] == "question_closed"]
            assert closed["tool_input"]["reason"] == "needs_input"
            reply, = [entry["native_form_response"] for entry in _wire(work) if "native_form_response" in entry]
            assert reply == {"action": "cancel"}
        finally:
            await runner.shutdown()


@pytest.mark.parametrize(("operation", "reservation_committed"), [
    ("cancel", False), ("cancel", True), ("archive", False), ("delete", False),
])
async def test_schedule_stop_respects_the_acp_send_reservation(
    acp_installation, monkeypatch, operation, reservation_committed,
):
    from functools import partial

    from fastapi import FastAPI

    from server.routers import schedules as schedule_routes
    from server.scheduler import ScheduleRunner
    from tests.schedule_support import dispatch_schedule, save_schedule

    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, proceed, stopping, allow_exit = (asyncio.Event() for _ in range(4))
    withdrawing, allow_withdrawal, busy = (asyncio.Event() for _ in range(3))
    process = None
    record, stop_process = db.record_native_input, HarnessRun._stop_process
    withdraw = db.withdraw_unsent_schedule_input

    async def hold_at_reservation(session_id, request_id, evidence, **options):
        nonlocal process
        if evidence.kind == "start" and evidence.state == "unknown":
            process = options["process_group"]
            if reservation_committed:
                await record(session_id, request_id, evidence, **options)
            reserved.set()
            await proceed.wait()
            if reservation_committed:
                return
        return await record(session_id, request_id, evidence, **options)

    async def hold_original_exit(run):
        if process is not None and run.process_group_id == process:
            stopping.set()
            await allow_exit.wait()
        await stop_process(run)

    async def hold_first_withdrawal(*args, **kwargs):
        if withdrawing.is_set():
            return await withdraw(*args, **kwargs)
        withdrawing.set()
        await allow_withdrawal.wait()
        try:
            return await withdraw(*args, **kwargs)
        except DatabaseBusy:
            busy.set()
            raise

    monkeypatch.setattr(db, "record_native_input", hold_at_reservation)
    monkeypatch.setattr(HarnessRun, "_stop_process", hold_original_exit)
    if operation != "cancel":
        monkeypatch.setattr(db, "withdraw_unsent_schedule_input", hold_first_withdrawal)
    async with boot(managers.append) as (client, _address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        runner = ScheduleRunner(manager, db)
        schedule_id = "acp-cancel-before-prompt"
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent_id, name="Scheduled work", prompt="Run schedule",
                            interval_seconds=3600, origin_session_id=sid, created_at="2026-01-01T00:00:00+00:00")
        api = FastAPI()
        api.include_router(schedule_routes.router)
        api.dependency_overrides[get_session_manager] = lambda: manager
        monkeypatch.setattr(schedule_routes, "_db", db)
        monkeypatch.setattr(schedule_routes, "_runner", runner)
        firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        click = None
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://schedule",
                                         headers=client.headers) as schedules:
                await asyncio.wait_for(reserved.wait(), 5)
                assert process is not None and group_exists(process)
                active, = (await schedules.get("/api/schedules")).json()
                if operation == "cancel":
                    click = asyncio.create_task(schedules.post(f"/api/schedules/{schedule_id}/active-fire/cancel", json={
                        "fire_id": active["active_fire_id"], "request_id": active["active_request_id"],
                    }))
                else:
                    if operation == "archive":
                        click = asyncio.create_task(client.post(f"/api/sessions/{sid}/archive?replace=false"))
                    else:
                        click = asyncio.create_task(client.delete(f"/api/sessions/{sid}"))
                    await asyncio.wait_for(withdrawing.wait(), 3)
                    async with db.transaction(write=True):
                        with monkeypatch.context() as contention:
                            contention.setattr(db, "transaction", partial(db.transaction, lock_timeout=0.05))
                            allow_withdrawal.set()
                            await asyncio.wait_for(busy.wait(), 3)
                await asyncio.wait_for(stopping.wait(), 5)
                if operation != "cancel":
                    await asyncio.wait_for(asyncio.shield(firing), 3)
                    owner = manager._session_owners[id(manager.sessions[sid])]
                    assert not owner.failed and not click.done()
                    original = await db.get_submission_for_request(sid, active["active_request_id"])
                    reason = "archived" if operation == "archive" else "deleted"
                    assert (original["execution_state"], original["reason_code"]) == ("withdrawn", reason)
                    allow_exit.set()
                elif reservation_committed:
                    pending, = (await schedules.get("/api/schedules")).json()
                    assert pending["active_fire_id"] == active["active_fire_id"]
                    assert not click.done()
                    allow_exit.set()
                response = await asyncio.wait_for(asyncio.shield(click), 3)
                assert response.status_code == 204, response.text
                await asyncio.wait_for(asyncio.shield(firing), 3)
                snapshot, = (await schedules.get("/api/schedules")).json()
                assert snapshot["active_fire_id"] is None
                assert snapshot["last_completed_fire_id"] == active["active_fire_id"]
                if operation == "cancel":
                    assert snapshot["last_run_outcome"] == snapshot["last_run_reason"] == "cancelled_before_start"
                else:
                    assert snapshot["last_run_outcome"] == "withdrawn" and snapshot["last_run_reason"] == reason
                    assert snapshot["last_completed_at"] == original["withdrawn_at"]
                    assert snapshot["last_run_session_available"] is (operation == "archive")
                assert snapshot["last_completed_at"] is not None and snapshot["last_run_session_id"] == sid
                if operation == "cancel" and not reservation_committed:
                    assert group_exists(process)
                assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))
        finally:
            allow_withdrawal.set()
            allow_exit.set()
            proceed.set()
            if click is not None:
                await asyncio.wait_for(asyncio.gather(click, return_exceptions=True), 5)
            await asyncio.wait_for(firing, 5)
            await manager.await_session_execution(sid, timeout=5)
            await runner.shutdown()
        assert not group_exists(process)
        assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))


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
        assert any(event["type"] == "tool_result" and event["output"] == "Helper launched" for event in frames)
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


@pytest.mark.parametrize(("unrelated", "damage"), [
    (unrelated, damage)
    for unrelated in ("child scope", "after association", "earlier opening", "earlier snapshot", "later opening", "later snapshot")
    for damage in ("tool input", "metadata")
] + [("earlier opening", "blob rename")])
async def test_acp_command_details_ignore_corruption_outside_the_ownership_evidence(
    acp_installation, monkeypatch, unrelated, damage,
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
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as writer:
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
        assert detail.status_code == 200, detail.text
        assert detail.json() == healthy.json()
        if damage != "blob rename":
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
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


@pytest.mark.parametrize(("child", "damage"), [
    (False, None), (False, "extension"), (False, "duplicate scope claim"), (False, "deep extension"),
    (True, None), (True, "deep extension"),
    (False, "earlier duplicate call claim"), (False, "damaged snapshot"), (False, "missing snapshot"),
    (False, "text late rename"), (False, "utf16 late rename"),
])
async def test_acp_command_history_rejects_association_while_a_newer_launch_is_unproved(
    acp_installation, monkeypatch, child, damage,
):
    if child:
        monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        if damage == "earlier duplicate call claim":
            prompt = "fixture unresolved competing prefix"
        elif damage in ("damaged snapshot", "missing snapshot"):
            prompt = "fixture unresolved competing snapshot"
        else:
            prompt = "fixture unresolved competing child command launch" if child else "fixture unresolved competing command launch"
        await _turn(address, sid, "ambiguous-command", prompt)
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        rows = exported.json()["messages"]
        opening_type = "tool_patch" if damage in ("damaged snapshot", "missing snapshot") else "tool_use"
        competing = next(row for row in rows if row["type"] == opening_type and row["tool_use_id"].endswith(":late-launch"))
        damaged = competing
        competing_metadata = json.dumps(damaged["runtime_metadata"])
        if damage == "extension":
            competing_metadata = competing_metadata[:-1] + ', "unexpected": true}'
        elif damage == "duplicate scope claim":
            source = competing["runtime_metadata"]["record"]["source"]
            field = '"connection_generation": ' + json.dumps(source["connection_generation"])
            competing_metadata = competing_metadata.replace(field, field + ', "connection_generation": "otherwise-valid"')
        elif damage == "deep extension":
            competing_metadata = competing_metadata[:-1] + ', "unexpected": ' + "[" * 1200 + "null" + "]" * 1200 + "}"
        elif damage == "earlier duplicate call claim":
            damaged = next(row for row in rows if row["type"] == "tool_use" and row["tool_use_id"].endswith(":independent-prefix"))
            competing_id = json.dumps(competing["runtime_metadata"]["tool_call_id"])
            competing_metadata = json.dumps(damaged["runtime_metadata"])[:-1] + ', "tool_call_id": ' + competing_id + "}"
        result = next(row for row in rows if row["type"] == "tool_result" and row["tool_use_id"].endswith(":poll-a"))
        card = next(row for row in reversed(rows) if row["type"] == "native_subagent"
                    and row["runtime_metadata"]["record"]["work"]["kind"] == "command")
        observation = card["runtime_metadata"]["record"]["observation"]
        observation.pop("close_reason")
        observation.update(observation_status="open", status="failed", exit_code=7, audit_evidence_seq=result["seq"],
                           audit_tool_call_id=result["runtime_metadata"]["tool_call_id"])
        card["tool_input"]["status"] = "failed"
        imported = await client.post("/api/sessions/import", json={
            "name": "Ambiguous command ownership", "working_dir": str(work), "backend": BACKEND,
            "agent_id": agent_id, "typed_transcript": True, "messages": rows,
        })
        assert imported.status_code == 400, imported.text
        assert imported.json()["detail"] == "invalid_runtime_record"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as writer:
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
        assert detail.status_code == 409, detail.text
        assert detail.json()["detail"]["code"] == "invalid_runtime_record"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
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


async def test_acp_silence_expires_using_the_limit_captured_before_child_progress(acp_installation, monkeypatch):
    from server import monitor

    observations = []
    monkeypatch.setattr(monitor, "record", observations.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 1)
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "child-deadline", "fixture child activity deadline after root")
        try:
            await _events(socket, lambda event: event.get("task_id") == "deadline-child")
            monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
            await asyncio.sleep(.55)
            (work / "release-child-progress").touch()
            await _events(socket, lambda event: event.get("tool") == "investigate")
            await asyncio.sleep(.55)
            detail = (await client.get(f"/api/sessions/{sid}")).json()
            assert detail["status"] == "running"
            async with asyncio.timeout(2.5):
                frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "failed"
            assert frames[-1]["content"]["code"] == "turn_timeout"
            assert "1s" in frames[-1]["content"]["message"]
            await managers[0].await_session_execution(sid)
            metric, = [event for event in observations if event.kind == "antigravity_attempt" and event.session_id == sid]
            assert metric.ok is False and metric.error_code == "turn_timeout"
            assert metric.detail["idle_policy_source"] == "global"
            assert metric.detail["idle_limit_ms"] == 1000
            assert metric.detail["end_reason"] == "idle"
            assert metric.detail["last_activity_scope"] == "child"
            assert metric.detail["acp_session_observed"] and metric.detail["acp_child_observation_enabled"]
        finally:
            (work / "finish-activity-fixture").touch()


@pytest.mark.parametrize("stop_while_recording", [False, True])
async def test_acp_warning_tracks_quiet_windows_after_the_main_reply(acp_installation, monkeypatch, stop_while_recording):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=4, idle_warning_seconds=1))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    boot, _, work, agent_id = acp_installation
    managers = []
    parsed_progress = asyncio.Event()
    receive = AntigravityDriver._receive_update

    def observe_progress(driver, io, params, **options):
        output = receive(driver, io, params, **options)
        if output.activity and params["update"].get("toolCallId") == "investigate":
            parsed_progress.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "_receive_update", observe_progress)

    def warning(frame):
        return (frame.get("dispatch_state") or {}).get("idle_warning")

    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "quiet-windows", "fixture child activity deadline after root")

        @asynccontextmanager
        async def hold_owner(owner):
            read_context = manager._read_context_owned
            reading, release = asyncio.Event(), asyncio.Event()

            async def hold_context(session):
                reading.set()
                await release.wait()
                return await read_context(session)

            with monkeypatch.context() as patch:
                patch.setattr(manager, "_read_context_owned", hold_context)
                owner.refresh_context()
                try:
                    await asyncio.wait_for(reading.wait(), 3)
                    yield
                finally:
                    release.set()

        try:
            prefix = await _events(socket, warning)
            first = warning(prefix[-1])
            assert first == {
                "attempt_id": next(frame["attempt_id"] for frame in prefix if frame["type"] == "attempt_started"),
                "after_seconds": 1, "in_flight": "Child · Fixture investigator",
            }
            snapshot = (await client.get(f"/api/sessions/{sid}")).json()
            assert snapshot["dispatch_state"]["idle_warning"] == first
            assert all(row["type"] != "notice" for row in snapshot["messages"])
            owner = manager._session_owners[id(manager.get_session(sid))]
            async with hold_owner(owner):
                (work / "release-child-progress").touch()
                await asyncio.wait_for(parsed_progress.wait(), 3)
                admitted = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert admitted["revision"] > snapshot["dispatch_state"]["revision"]
                assert admitted.get("idle_warning") is None
                async with asyncio.timeout(1):
                    cleared = await _events(socket, lambda frame: frame.get("dispatch_state") == admitted)
            (work / "release-child-noise").touch()
            second = await _events(socket, warning)
            assert warning(second[-1]) == {**first, "in_flight": "Tool · investigate"}
            revisions = [frame["dispatch_state"]["revision"] for frame in (prefix[-1], cleared[-1], second[-1])]
            assert revisions[0] < revisions[1] < revisions[2]
            if stop_while_recording:
                stopping = None
                try:
                    async with hold_owner(owner):
                        stopping = asyncio.create_task(manager.interrupt(sid))
                        async with asyncio.timeout(3):
                            while not owner.stop_waiting:
                                await asyncio.sleep(0)
                        sealed = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                        assert sealed["revision"] > revisions[2]
                        assert sealed.get("idle_warning") is None
                        async with asyncio.timeout(1):
                            await _events(socket, lambda frame: frame.get("dispatch_state") == sealed)
                finally:
                    if stopping is not None:
                        assert await asyncio.wait_for(stopping, 3)
        finally:
            (work / "finish-activity-fixture").touch()
        terminal = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert terminal[-1]["content"]["status"] == ("interrupted" if stop_while_recording else "success")
        assert not (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"].get("idle_warning")


@pytest.fixture
def acp_deadline_clock(monkeypatch):
    from types import SimpleNamespace

    from server.sessions import runtime_types

    clock = SimpleNamespace(offset=0.0, time=time.time)
    clock.monotonic = lambda: time.monotonic() + clock.offset
    for module in (owner_runtime, runtime_types, run_module):
        monkeypatch.setattr(module, "time", clock)
    return clock


@pytest.mark.parametrize("operation", ["admit", "withdraw"])
async def test_acp_warning_clear_uses_confirmed_dispatch_while_storage_waits(
    acp_installation, acp_deadline_clock, monkeypatch, operation,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=20, idle_warning_seconds=5))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    boot, db, work, agent_id = acp_installation
    managers = []
    saving, release_save = asyncio.Event(), asyncio.Event()
    querying, release_query = asyncio.Event(), asyncio.Event()

    async with boot(managers.append, with_applications=True) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "quiet-original", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        queued = None
        if operation == "withdraw":
            queued = await manager.start_message(sid, "Wait in queue")
            await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == queued.request_id)

        acp_deadline_clock.offset = 6
        owner.wake()
        before = (await _events(socket, lambda frame: (frame.get("dispatch_state") or {}).get("idle_warning")))[-1]["dispatch_state"]
        query = db.get_applications_for_session

        async def gate_app_query(*args, **kwargs):
            querying.set()
            await release_query.wait()
            return await query(*args, **kwargs)

        monkeypatch.setattr(db, "get_applications_for_session", gate_app_query)

        def gate(method):
            async def gated(*args, **kwargs):
                saving.set()
                await release_save.wait()
                if operation == "withdraw":
                    raise DatabaseBusy("Fixture held the withdrawal before commit")
                return await method(*args, **kwargs)
            return gated

        if operation == "admit":
            monkeypatch.setattr(db, "admit_client_submission", gate(db.admit_client_submission))
            change = asyncio.create_task(manager.start_message(sid, "New queued input"))
        else:
            monkeypatch.setattr(owner.runtime, "_persist_completion", gate(owner.runtime._persist_completion))
            change = asyncio.create_task(manager.cancel_request(sid, queued.request_id))
        try:
            await asyncio.wait_for(saving.wait(), 3)
            (work / "release-child-progress").touch()
            async with asyncio.timeout(2):
                while (snapshot := manager.dispatch_snapshot(sid)).get("idle_warning"):
                    await asyncio.sleep(.01)
            assert snapshot["revision"] > before["revision"]
            assert snapshot["items"] == before["items"]
            assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == snapshot
            async with asyncio.timeout(1):
                cleared = await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
            assert "_dispatch_observation" not in cleared[-1]
            assert not querying.is_set()
            if operation == "withdraw":
                assert not queued._completion.done()
        finally:
            release_query.set()
            release_save.set()
            (work / "finish-activity-fixture").touch()
            if operation == "withdraw":
                with pytest.raises(SessionOwnerUnavailable, match="before confirming"):
                    await change
            else:
                queued = await change
        if operation == "admit":
            frames = await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == queued.request_id)
            admitted = frames[-1]["dispatch_state"]
            assert querying.is_set()
            assert admitted["revision"] > snapshot["revision"]
            assert not admitted.get("idle_warning")
            assert [item["request_id"] for item in admitted["items"]] == [queued.request_id]


@pytest.mark.parametrize("blocked", ["second_withdrawal", "application_publication", "interleaved_queue", "rest_reconnect"])
async def test_acp_reminder_respects_durable_queue_and_visible_clearance(
    acp_installation, acp_deadline_clock, monkeypatch, blocked,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=25, idle_warning_seconds=5))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    boot, db, work, agent_id = acp_installation
    entered, release = asyncio.Event(), asyncio.Event()
    managers = []
    async with boot(managers.append, with_applications=True) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "warning-before-blocked-dispatch", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        acp_deadline_clock.offset = 6
        owner.wake()
        first = await _events(socket, lambda frame: (frame.get("dispatch_state") or {}).get("idle_warning"))

        async def wait_snapshot(*, warning, after=0):
            async with asyncio.timeout(3):
                while True:
                    snapshot = manager.dispatch_snapshot(sid)
                    if snapshot["revision"] > after and bool(snapshot.get("idle_warning")) == warning:
                        return snapshot
                    await asyncio.sleep(.01)

        reset = None
        try:
            if blocked == "second_withdrawal":
                q1 = await manager.start_message(sid, "First queued input")
                await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == q1.request_id)
                q2 = await manager.start_message(sid, "Second queued input")
                await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == q2.request_id)
                persist = owner.runtime._persist_completion

                async def gate_withdrawal(completion, *args, **kwargs):
                    if completion.input_request_id == q2.request_id:
                        entered.set()
                        await release.wait()
                    return await persist(completion, *args, **kwargs)

                monkeypatch.setattr(owner.runtime, "_persist_completion", gate_withdrawal)
                reset = asyncio.create_task(client.post(f"/api/sessions/{sid}/reset"))
            else:
                query = db.get_applications_for_session

                async def gate_query(*args, **kwargs):
                    entered.set()
                    await release.wait()
                    return await query(*args, **kwargs)

                monkeypatch.setattr(db, "get_applications_for_session", gate_query)
                await manager.start_message(sid, "Queued publication before clearance")
            await asyncio.wait_for(entered.wait(), 3)
            (work / "release-child-progress").touch()
            clear = await wait_snapshot(warning=False)
            assert clear["revision"] > first[-1]["dispatch_state"]["revision"]
            if reset is not None:
                first_input = await db.get_submission_for_request(sid, q1.request_id)
                second_input = await db.get_submission_for_request(sid, q2.request_id)
                assert first_input["execution_state"] == "withdrawn"
                assert second_input["execution_state"] == "pending"
                assert q1._completion.done() and not q2._completion.done()
                assert [item["request_id"] for item in clear["items"]] == [q2.request_id]
                assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == clear
                await _events(socket, lambda frame: frame.get("dispatch_state") == clear)
            else:
                acp_deadline_clock.offset = 12
                owner.wake()
                warning = await wait_snapshot(warning=True, after=clear["revision"])
                if blocked == "interleaved_queue":
                    queued = await manager.start_message(sid, "A queue frame that carries the second warning")
                    async with asyncio.timeout(3):
                        while (queued_frame := next((
                            item.event for item, _ in owner.publisher._entries
                            if item.event["type"] == "queued" and item.event["request_id"] == queued.request_id
                        ), None)) is None:
                            await asyncio.sleep(.01)
                    assert queued_frame["dispatch_state"]["idle_warning"] == warning["idle_warning"]
                    (work / "release-second-child-progress").touch()
                    second_clear = await wait_snapshot(warning=False, after=queued_frame["dispatch_state"]["revision"])
                    assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == second_clear
                if blocked == "rest_reconnect":
                    async with connect(address) as reconnect:
                        detail = (await client.get(f"/api/sessions/{sid}")).json()
                        assert detail["dispatch_state"] == warning
                        (work / "release-second-child-progress").touch()
                        second_clear = await wait_snapshot(warning=False, after=warning["revision"])
                        acp_deadline_clock.offset = 18
                        owner.wake()
                        warning = await wait_snapshot(warning=True, after=second_clear["revision"])
                        release.set()
                        frames = await _events(reconnect, lambda frame: frame.get("dispatch_state") == warning)
                        states = [frame["dispatch_state"] for frame in frames if "dispatch_state" in frame]
                        assert second_clear in states[:-1]
                if blocked == "interleaved_queue":
                    acp_deadline_clock.offset = 18
                    owner.wake()
                    warning = await wait_snapshot(warning=True, after=second_clear["revision"])
                release.set()
                frames = await _events(socket, lambda frame: frame.get("dispatch_state") == warning)
                snapshots = [frame["dispatch_state"] for frame in frames if "dispatch_state" in frame]
                if blocked == "interleaved_queue":
                    observations = [frame for frame in frames if frame.get("type") == "queued"]
                    queued_notice = next(frame for frame in observations if frame["request_id"] == queued.request_id)
                    assert queued_notice["dispatch_state"] == second_clear
                    assert queued_notice["content"] == queued_frame["content"]
                    assert queued_frame["dispatch_state"] not in snapshots
                    assert second_clear in snapshots[:-1]
                elif blocked != "rest_reconnect":
                    assert clear in snapshots[:-1]
        finally:
            release.set()
            (work / "finish-activity-fixture").touch()
            if reset is not None:
                assert (await reset).status_code == 200


@pytest.mark.parametrize("phase", ["withdraw_commit", "admit_commit", "after_admit", "archive_withdraw_commit", "condition_after_contention"])
async def test_acp_owner_failure_reconciles_only_committed_queue_changes(acp_installation, monkeypatch, phase):
    from server.db.base import DatabaseBusy
    from server.sessions.owner import SessionOwnerUnavailable

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    entered, release = asyncio.Event(), asyncio.Event()
    checking, reconciled = asyncio.Event(), asyncio.Event()
    publishing, published = asyncio.Event(), asyncio.Event()
    withdraw = phase in {"withdraw_commit", "archive_withdraw_commit"}
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "owner-failure-queue", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        first = await manager.start_message(sid, "First pending request")
        second = (first if phase == "condition_after_contention" else
                  await manager.start_message(sid, "Second pending request"))
        before = (await _events(socket, lambda frame: frame.get("type") == "queued"
                                and frame.get("request_id") == second.request_id))[-1]["dispatch_state"]
        expected_before = list(dict.fromkeys([first.request_id, second.request_id]))
        assert [item["request_id"] for item in before["items"]] == expected_before

        if phase == "after_admit":
            async def hold_previous_work(*, withdraw_returns):
                entered.set()
                await release.wait()

            monkeypatch.setattr(owner.runtime, "_withdraw_batch_work", hold_previous_work)
        else:
            execute, commit = db.conn.execute, db.conn.commit
            prefix = "UPDATE client_submissions AS i SET execution_state=CASE" if withdraw else (
                "INSERT INTO client_submissions"
            )
            selected = False

            async def observe_sql(sql, *args, **kwargs):
                nonlocal selected
                cursor = await execute(sql, *args, **kwargs)
                if db._write_owner is owner.task and sql.startswith(prefix):
                    selected = True
                return cursor

            async def hold_commit():
                nonlocal selected
                if selected:
                    selected = False
                    entered.set()
                    await release.wait()
                await commit()

            monkeypatch.setattr(db.conn, "execute", observe_sql)
            monkeypatch.setattr(db.conn, "commit", hold_commit)
        if phase == "archive_withdraw_commit":
            read = db.unsettled_submission_ids

            async def hold_reconciliation(*args, **kwargs):
                checking.set()
                await reconciled.wait()
                return await read(*args, **kwargs)

            async def hold_failed_owner_publication(event):
                if event.get("_dispatch_observation") and event["dispatch_state"]["paused"]:
                    publishing.set()
                    await published.wait()

            monkeypatch.setattr(db, "unsettled_submission_ids", hold_reconciliation)
            manager.on_broadcast("hold-failed-owner-observation", hold_failed_owner_publication)
        elif phase == "condition_after_contention":
            read = db.unsettled_submission_ids

            async def read_with_contention(*args, **kwargs):
                if not checking.is_set():
                    checking.set()
                    raise DatabaseBusy("Controlled failure to acquire the queue read")
                await reconciled.wait()
                return await read(*args, **kwargs)

            monkeypatch.setattr(db, "unsettled_submission_ids", read_with_contention)
        submit = (manager.reset_session(sid) if withdraw else
                  manager.start_message(sid, "New pending request", client_request_id="cancelled-admission"))
        command = asyncio.create_task(submit)
        archive = None
        try:
            await asyncio.wait_for(entered.wait(), 4)
            owner.task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(SessionOwnerUnavailable):
                await asyncio.wait_for(command, 4)
            await asyncio.gather(owner.task, return_exceptions=True)
            if phase == "archive_withdraw_commit":
                await asyncio.wait_for(checking.wait(), 4)
                await asyncio.wait_for(publishing.wait(), 4)
                archive = asyncio.create_task(manager.archive_session(sid, replace=False))
                async with asyncio.timeout(4):
                    while owner.session._archive_reservation is None:
                        await asyncio.sleep(.01)
                assert manager.get_session(sid) is owner.session, "Archive read dispatch before queue reconciliation"
                reconciled.set()
                await asyncio.wait_for(archive, 4)
                states = await _events(socket, lambda frame: frame.get("type") == "session_archived")
                archived = states[-1]["dispatch_state"]
                assert archived["paused"]
                assert [item["request_id"] for item in archived["items"]] == [second.request_id]
                assert manager.get_session(sid) is None
                assert not owner.cleanup.done()
                published.set()
                await asyncio.wait_for(asyncio.shield(owner.cleanup), 5)
                assert owner.session._dispatch_revision == archived["revision"]
                return
            if phase == "condition_after_contention":
                await asyncio.wait_for(checking.wait(), 4)
                archive = asyncio.create_task(manager.archive_session(sid, replace=False, only_request_id=first.request_id))
                reconciled.set()
                await asyncio.wait_for(archive, 4)
                assert manager.get_session(sid) is owner.session
            await asyncio.wait_for(asyncio.shield(owner.cleanup), 5)

            expected = [second.request_id]
            first_row = await db.get_submission_for_request(sid, first.request_id)
            second_row = await db.get_submission_for_request(sid, second.request_id)
            assert second_row["execution_state"] == "pending"
            if withdraw:
                assert first_row["execution_state"] == "withdrawn"
            else:
                assert first_row["execution_state"] == "pending"
                new = await db.get_client_submission(sid, "cancelled-admission")
                assert new["execution_state"] == "pending"
                expected = [*expected_before, new["request_id"]]
            snapshot = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
            assert snapshot["paused"] and snapshot["revision"] > before["revision"]
            assert [item["request_id"] for item in snapshot["items"]] == expected
            await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
        finally:
            release.set()
            reconciled.set()
            published.set()
            (work / "finish-activity-fixture").touch()
            await asyncio.gather(command, return_exceptions=True)
            if archive is not None:
                await asyncio.gather(archive, return_exceptions=True)


@pytest.mark.parametrize(("progress_at", "limited_budget", "success"), [
    (6, None, True),
    (12, None, False),
    (6, "display", True),
    (6, "identities", False),
])
async def test_acp_activity_keeps_its_time_while_the_owner_is_recording(
    acp_installation, acp_deadline_clock, monkeypatch, progress_at, limited_budget, success,
):
    from server import monitor
    from server.harness import _agy_acp_children

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    if limited_budget == "display":
        monkeypatch.setattr(_agy_acp_children, "_DETAIL_COUNT", 0)
    boot, _, work, agent_id = acp_installation
    managers = []
    recording, resume_recording = asyncio.Event(), asyncio.Event()
    parsed_progress, parsed_end = asyncio.Event(), asyncio.Event()
    original_update = AntigravityDriver._receive_update

    def observe_update(driver, io, params, **options):
        output = original_update(driver, io, params, **options)
        update = params["update"]
        if update.get("sessionUpdate") == "tool_call" and update.get("toolCallId") == "investigate":
            parsed_progress.set()
        if update.get("sessionId") == "deadline-child" and update.get("state", {}).get("state") == "idle":
            parsed_end.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "_receive_update", observe_update)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        record = manager._handle_stream_event

        async def record_with_gate(session, attempt, event):
            if event.subagent is not None and event.subagent.task_id == "deadline-child" and not recording.is_set():
                if limited_budget == "identities":
                    monkeypatch.setattr(attempt.backend._driver._child_tools, "_max_count", 0)
                recording.set()
                await resume_recording.wait()
            return await record(session, attempt, event)

        monkeypatch.setattr(manager, "_handle_stream_event", record_with_gate)
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "child-while-recording", "fixture child activity deadline after root")
        try:
            await asyncio.wait_for(recording.wait(), 3)
            acp_deadline_clock.offset = progress_at
            (work / "release-child-progress").touch()
            await asyncio.wait_for(parsed_progress.wait(), 3)
            acp_deadline_clock.offset = 12
            (work / "finish-activity-fixture").touch()
            await asyncio.wait_for(parsed_end.wait(), 3)
        finally:
            resume_recording.set()
        frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        outcome = frames[-1]["content"]
        if success:
            assert outcome["status"] == "success"
        else:
            assert outcome["status"] == "failed" and outcome["code"] == "turn_timeout"
        await manager.await_session_execution(sid)
        sample, = [event for event in metrics if event.kind == "antigravity_attempt" and event.session_id == sid]
        assert sample.detail["activity_coverage_limited"] is (limited_budget == "identities")
        assert sample.detail["observations_intact"]


@pytest.mark.parametrize("ending", ["resume", "overall", "disconnect"])
async def test_acp_human_questions_pause_only_the_attempt_clock(
    acp_installation, acp_deadline_clock, monkeypatch, ending,
):
    from server import monitor

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=10, idle_warning_seconds=3))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    monkeypatch.setattr(settings, "turn_max_seconds", 30 if ending == "overall" else 0)
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", 0)
    boot, _, work, agent_id = acp_installation
    managers = []

    def warning(frame):
        return (frame.get("dispatch_state") or {}).get("idle_warning")

    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "waiting-questions", "fixture child activity deadline after root")
        try:
            await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
            owner = manager._session_owners[id(manager.get_session(sid))]
            acp_deadline_clock.offset = 4
            owner.wake()
            shown = (await _events(socket, warning))[-1]
            persist = owner.questions._persist
            writing, release = asyncio.Event(), asyncio.Event()

            async def hold_first_write(*args, **kwargs):
                writing.set()
                await release.wait()
                return await persist(*args, **kwargs)

            monkeypatch.setattr(owner.questions, "_persist", hold_first_write)
            question = asyncio.create_task(manager.create_pending_question(sid, [{"question": "First check?"}]))
            try:
                await asyncio.wait_for(writing.wait(), 3)
                snapshot = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert snapshot.get("idle_warning") is None
                assert snapshot["revision"] > shown["dispatch_state"]["revision"]
                async with asyncio.timeout(1):
                    await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
            finally:
                release.set()
                q1 = await question
            q2 = await manager.create_pending_question(sid, [{"question": "Second check?"}])
            assert q1 is not None and q2 is not None
            assert await manager.answer_question(sid, q1, [{"text": "First answer"}])
            monkeypatch.setattr(settings, "turn_max_seconds", 0)
            acp_deadline_clock.offset = 40
            if ending == "overall":
                owner.wake()
            elif ending == "disconnect":
                (work / "disconnect-activity-fixture").touch()
            else:
                owner.wake()
                snapshot = (await client.get(f"/api/sessions/{sid}")).json()
                assert [question["question_id"] for question in snapshot["pending_questions"]] == [q2]
                assert snapshot["dispatch_state"].get("idle_warning") is None
                assert await manager.answer_question(sid, q2, [{"text": "Second answer"}])
                acp_deadline_clock.offset = 44
                owner.wake()
                assert warning((await _events(socket, warning))[-1])["after_seconds"] == 3
                (work / "finish-activity-fixture").touch()
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        finally:
            if ending != "disconnect":
                (work / "finish-activity-fixture").touch()
        outcome = terminal["content"]
        if ending == "overall":
            assert outcome["code"] == "turn_timeout"
            assert "30s maximum duration" in outcome["message"]
        elif ending == "disconnect":
            assert outcome["status"] == "failed" and outcome["provider_code"] == "native_collection_incomplete", outcome
            assert outcome["code"] is None
        else:
            assert outcome["status"] == "success"
        await manager.await_session_execution(sid)
        metric, = [event for event in metrics if event.kind == "antigravity_attempt" and event.session_id == sid]
        assert metric.detail["idle_suspended"] is (ending != "resume")
        snapshot = (await client.get(f"/api/sessions/{sid}")).json()
        assert snapshot["pending_questions"] == [] and snapshot["dispatch_state"].get("idle_warning") is None


async def test_acp_unattended_question_cannot_extend_a_scheduled_attempt(
    acp_installation, acp_deadline_clock, monkeypatch,
):
    from server import monitor
    from server.scheduler import ScheduleRunner
    from tests.schedule_support import dispatch_schedule, save_schedule

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    boot, db, _, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (_, address), connect(address) as socket:
        manager = managers[0]
        runner = ScheduleRunner(manager, db)
        schedule_id = "acp-unattended-idle"
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent_id, name="Watch child",
                            prompt="fixture child activity deadline after root", interval_seconds=60,
                            created_at="2026-01-01T00:00:00+00:00")
        await runner.initialize(paused=True)
        firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        try:
            started = (await _events(socket, lambda frame: frame.get("task_id") == "deadline-child"))[-1]
            sid, request_id = started["session_id"], started["request_id"]
            assert (await db.get_schedule_definition(schedule_id))["last_completed_at"] is None
            acp_deadline_clock.offset = 6
            await manager.create_pending_question(sid, [{"question": "Who can decide?"}])
            closed = (await _events(socket, lambda frame: frame["type"] == "question_closed"))[-1]
            assert closed["reason"] == "needs_input"
            acp_deadline_clock.offset = 12
            manager._session_owners[id(manager.get_session(sid))].wake()
            await asyncio.wait_for(firing, 4)
            row = await db.get_schedule_definition(schedule_id)
            assert row["last_run_session_id"] == sid and row["last_completed_at"] is not None
            saved = await db.read_session_result(sid, request_id)
            assert saved.outcome.code == "turn_timeout"
            assert "10s without validated activity" in saved.outcome.message
            metric, = [event for event in metrics if event.kind == "antigravity_attempt" and event.session_id == sid]
            assert metric.error_code == saved.outcome.code
            assert metric.detail["request_source"] == "schedule" and metric.detail["end_reason"] == "idle"
        finally:
            if not firing.done():
                firing.cancel()
                await asyncio.gather(firing, return_exceptions=True)
            await runner.shutdown()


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

        results = {event["output"]: event["tool_use_id"] for event in frames if event["type"] == "tool_result"}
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
            assert [row["content"] for row in rows if row["type"] == "tool_result"] == [output]
            if child == "first-child":
                assert any(row["type"] == "tool_patch" and row["content"].get("raw_output") == "late first detail" for row in rows)


async def test_acp_answer_selection_keeps_redacting_the_original_stream(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    (work / "credential-split-at-answer").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "split-at-answer", "fixture standard child tools")
        assert frames[-1]["content"]["status"] == "success"
        saved = await db.load_messages(sid)
        assert "fake-fixture-credential" not in json.dumps([frames, saved])
        assert any("Safe suffix." in str(row["content"]) for row in saved)
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == "[redacted]"


@pytest.mark.parametrize("close", [True, False])
@pytest.mark.parametrize(("context", "answer"), [
    ("plain", "Run auth"), ("thinking", "key"), ("late", "Run auth"),
    ("split", "Run [redacted]"),
])
async def test_acp_normal_answer_is_independent_of_close_ack(acp_installation, monkeypatch, close, context, answer):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    if not close:
        (work / "no-close-capability").touch()
    if context in {"late", "split"}:
        seal = AntigravityDriver._seal_answer
        stop = HarnessRun._stop_process

        def selected(driver):
            events = seal(driver)
            (work / "answer-selected").touch()
            return events

        async def wait_for_written_tail(run):
            async with asyncio.timeout(4):
                while not (work / "wrote-answer-tail").exists():
                    await asyncio.sleep(.01)
            await stop(run)

        monkeypatch.setattr(AntigravityDriver, "_seal_answer", selected)
        monkeypatch.setattr(HarnessRun, "_stop_process", wait_for_written_tail)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "answer-close", f"fixture answer without close: {context}")
        assert frames[-1]["content"]["status"] == "success"
        assert "fixture-across-boundary" not in json.dumps([frames, await db.load_messages(sid)])
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == answer


@pytest.mark.parametrize("child_state", ["running", "idle"])
async def test_acp_root_response_at_eof_requires_child_completion(acp_installation, monkeypatch, child_state):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "root-then-child-eof", f"fixture root response then child EOF {child_state}")
        terminal = frames[-1]
        idle = child_state == "idle"
        assert terminal["content"]["status"] == ("success" if idle else "failed")
        assert terminal["content"]["native_stop_reason"] == "end_turn"
        result = await db.read_session_result(sid, terminal["request_id"])
        assert result.reply_text() == "Root answer preserved."
        cards = [frame for frame in frames if frame.get("task_id") == "eof-child"]
        assert cards[-1]["status"] == ("completed" if idle else "unknown")
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"
        if not idle:
            thought, = [row for row in await db.load_messages(sid) if row["type"] == "thinking"]
            assert thought["content"] == "Child work about [redacted]"


@pytest.mark.parametrize("stop_reason", ["end_turn", "max_tokens", "max_turn_requests"])
async def test_acp_eof_closes_observations_with_the_last_proved_disposition(acp_installation, monkeypatch, stop_reason):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "child-eof", f"fixture standard child EOF {stop_reason}")
        assert frames[-1]["content"]["status"] == "failed"
        cards = {event["name"]: event for event in frames if event["type"] == "subagent"}
        first, second = cards["First work"], cards["Second work"]
        assert first["description"] == "Previous assignment"
        second_status = "completed" if stop_reason == "end_turn" else "unknown"
        second_states = [event["status"] for event in frames if event.get("task_id") == "second-child"]
        assert second_states == [second_status, "unknown", second_status]
        for opening, status, reason, title in ((first, "unknown", None, "ACP child session"),
                                                (second, second_status, stop_reason, "Second work")):
            detail_url = f"/api/sessions/{sid}/native-details/{opening['seq']}"
            response = await client.get(detail_url)
            assert response.status_code == 200, response.text
            child = response.json()["child"]
            assert (child["name"], child["status"], child.get("stop_reason")) == (title, status, reason)
            assert child["description"] == ""
            observation = child["runtime_metadata"]["record"]["observation"]
            assert observation["observation_status"] == "closed"


async def test_acp_root_response_waits_for_original_questions_and_follow_up(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "late-questions", "fixture standard child questions after reply")
        assert frames[-1]["content"]["status"] == "success"
        assert any(event.get("output") == "Child processed reply" for event in frames)
        assert any(event.get("content") == "Root processed reply" for event in frames)
        responses = [i for i, frame in enumerate(_wire(work)) if frame.get("response") == {"outcome": {"outcome": "cancelled"}}]
        assert len(responses) == 2
        assert max(responses) < next(i for i, frame in enumerate(_wire(work)) if frame.get("method") == "session/close")


async def test_acp_cleared_child_state_does_not_release_normal_completion(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "state-gap", "fixture child loses state after root response")
            prefix = await _events(socket, lambda event: event.get("task_id") == "state-gap-child"
                                   and event.get("status") == "unknown")
            run = managers[0].get_session(sid)._run.backend
            try:
                assert not run._driver.completion_candidate
                assert run.admission_closed_at is None
                assert not any(frame.get("method") == "session/close" for frame in _wire(work))
            finally:
                (work / "release-child-idle").touch()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert all(event["type"] != "result" for event in prefix)
        assert any(event.get("task_id") == "state-gap-child" and event.get("status") == "completed" for event in frames)
        assert frames[-1]["content"]["status"] == "success"


@pytest.mark.parametrize("close", [True, False], ids=["negotiated", "absent"])
async def test_acp_stop_answers_original_requests_while_parent_closes(acp_installation, monkeypatch, close):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    if not close:
        (work / "no-close-capability").touch()
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "retirement-requests", "fixture standard retirement requests")
            prefix = await _events(socket, lambda event: event.get("content") == "Ready for retirement")
            await _stop(socket, sid, prefix)
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert terminal["content"]["status"] == "interrupted"
        wire = _wire(work)
        assert [frame["session"] for frame in wire if frame.get("method") == "session/close"] == ([NATIVE_SESSION] if close else [])
        assert [(frame["disposition_request"], frame["disposition"]) for frame in wire if "disposition_request" in frame] == [
            (140, {"outcome": {"outcome": "cancelled"}}), (141, {"action": "cancel"}),
        ]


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
        assert any(event.get("output") == "Resumed child output" for event in frames)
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
        assert all(event["type"] != "subagent" and event.get("output") != "Resumed child output" for event in frames)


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


async def test_acp_session_communication_and_tool_reference_keep_separate_observations(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "communication", "fixture child communication")
        assert frames[-1]["content"]["status"] == "success"
        card = next(event for event in frames if event["type"] == "subagent" and event["name"] == "Recipient")
        tools = [event for event in frames if event["type"] == "tool_use" and event["tool"] == "invoke_subagent"]
        assert [event["input"]["_acp"]["content"] for event in tools] == [[{"type": "session", "sessionId": "message-child"}]]
        response = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert response.status_code == 200, response.text
        messages = response.json()["messages"]
        assert [(row["role"], row["content"], row["tool_input"]["acp_session_message"]["message_id"]) for row in messages] == [
            ("system", "Shared work", "incoming"), ("system", " instructions", "incoming"),
        ]
        assert {event["card_id"] for event in frames if event["type"] == "subagent"} == {card["card_id"]}
        assert [frame["session"] for frame in _wire(work) if frame.get("method") == "session/prompt"] == [NATIVE_SESSION]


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
        assert [event.content for event in frames if event.type == "tool_result"] == [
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

    update("root", "subagent_update", sessionId="child", state={"state": "idle"})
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
        await update("child", "tool_call_update", True, **untyped, kind="read", status="completed", locations=paths[0])
        editing = {"toolCallId": "edit"}
        reported_diff = {**diff, "path": paths[0][0]["path"]}
        await update("child", "tool_call", True, **editing, kind="edit", status="in_progress", content=[reported_diff])
        await update("child", "tool_call_update", False, **editing, locations=paths[1], content=[reported_diff])
        next_diff = {**reported_diff, "path": paths[1][0]["path"]}
        await update("child", "tool_call_update", True, **editing, locations=paths[1], content=[next_diff])
        await update("root", "subagent_update", True, sessionId="child", state={"state": "idle", "stopReason": "end_turn"})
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
        await update("child", "tool_call_update", True, **tool, status="in_progress")
        await update("child", "tool_call_update", True, **tool, rawOutput="Read successfully")
        await update("child", "tool_call_update", False, **tool, rawOutput="Read successfully")
        await update("child", "tool_call_update", False, **untyped, kind="read", status="pending")
        locations = [{"path": str(tmp_path / "resumed.py")}]
        await update("child", "tool_call_update", False, **untyped, locations=locations)
        await update("child", "tool_call_update", True, **untyped, kind="read", status="completed", locations=locations)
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
        assert any(frame.get("output") == "Root tool after the flood" for frame in frames)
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
        assert any(frame.get("output") == "root result" for frame in frames)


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


@pytest.mark.parametrize("root_length, present", [(48166, True), (48194, True), (48195, False)])
def test_acp_child_scope_measures_required_event_shapes_near_limit(root_length, present):
    from server.harness._agy_acp_children import AcpChildren
    from server.harness._agy_acp_codec import new_rpc_id
    from server.harness.events import WORK_STATE_EVENT_BYTES, event_payload_size

    root = "L" * root_length
    registry = AcpChildren()
    child = registry.announce(root, root, {"sessionId": "child"}, str, original_directory=None)
    assert child is not None and (child.work is not None) == present
    if present:
        group = new_rpc_id()
        child.title = "Long label. " * 80
        anchor, label = registry.present(child, child.source(root, group))
        assert label.observation_budget == "work_detail" and label.subagent.name == child.title
        assert not child.details_truncated
        child.state, child.stop_reason = "requires_action", "max_turn_requests"
        state = child.observe(root, group)
        close = child.observe(root, group, close_reason="native_session_closed")
        assert max(map(event_payload_size, (anchor, state, close))) == WORK_STATE_EVENT_BYTES - 2 * (48194 - root_length)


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
        assert any(frame.get("output") == "Recovered root tool" for frame in frames)
        rows = await db.load_messages(sid)
        snapshots = [row for row in rows if row.get("tool_name") == "Recovered complete snapshot"]
        assert [row["type"] for row in snapshots] == ["tool_patch", "tool_result"]
        assert snapshots[1]["content"] == "Small final result"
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

    def bounded_redactor(secrets, **limits):
        return original(secrets, **{"max_bytes": 2048, **limits})

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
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


async def test_acp_eof_records_an_original_response_that_could_not_start(acp_installation, monkeypatch):
    from server.runtime_record_reads import RuntimeRecordError

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "disconnected-response", "fixture response followed by EOF")
            await _events(socket, lambda event: event.get("task_id") == "disconnected-child")
            run = managers[0].get_session(sid)._run.backend
            assert run is not None
            async with run._write_lock:
                (work / "release-request-before-eof").touch()
                async with asyncio.timeout(5):
                    while run.connection is not None:
                        await asyncio.sleep(.01)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        terminal = frames[-1]["content"]
        assert terminal["status"] == "failed" and terminal["recording_issues"]["native_response_failed_not_written"] == 1
        rows = await db.load_messages(sid, include_terminal_identity=True)
        result, = [row for row in rows if row["type"] == "result"]
        evidence = result["tool_input"]["native_response_evidence"]
        fact, = evidence["current"]
        assert (fact["rpc_id"], fact["session_id"], fact["local_choice"], fact["protocol_action"], fact["delivery"]) == (
            147, "disconnected-child", "cancelled", None, "not_written",
        )
        assert evidence["version"] == 1 and fact["attempt_id"] == result["tool_input"]["attempt_context"]["attempt_id"]
        assert not any(frame.get("response") is not None for frame in _wire(work))
        payload = {"name": "Raw response evidence", "working_dir": str(work), "backend": BACKEND,
                   "typed_transcript": True, "messages": rows}
        copied = await client.post("/api/sessions/import", json=payload)
        assert copied.status_code == 201, copied.text
        copied_id = copied.json()["id"]
        copied_rows = await db.load_messages(copied_id, include_terminal_identity=True)
        copied_terminal, = [row for row in copied_rows if row["type"] == "result"]
        assert copied_terminal["tool_input"]["native_response_evidence"] == evidence

        form = {**fact, "method": "elicitation/create", "local_choice": "unsupported", "delivery": "drained"}
        conflicting = [{**form, "protocol_action": action} for action in ("error", "cancel")]
        other_key = "0" * 64 if fact["rpc_key"] != "0" * 64 else "1" * 64
        conflicting_id = [conflicting[0], {**conflicting[1], "rpc_key": other_key}]
        prior = {"request_id": terminal["request_id"], "attempt_id": "previous-attempt",
                 "replies": [{**reply, "attempt_id": "previous-attempt", "connection_generation": "previous-connection"}
                             for reply in conflicting]}
        for invalid in (
            {**evidence, "current": [{**fact, "attempt_id": "another-attempt"}]},
            {**evidence, "current": [{**fact, "protocol_action": "cancelled"}]},
            {**evidence, "current": conflicting},
            {**evidence, "current": conflicting_id},
            {**evidence, "prior": [prior]},
            {**evidence, "prior": [{**prior, "replies": [prior["replies"][0], {**prior["replies"][1], "rpc_key": other_key}]}]},
        ):
            wrong_inputs = {**result["tool_input"], "native_response_evidence": invalid}
            rejected = await client.post("/api/sessions/import", json={
                **payload, "messages": [{**row, "tool_input": wrong_inputs} if row is result else row for row in rows],
            })
            assert rejected.status_code == 400 and rejected.json()["detail"] == "invalid_runtime_record", rejected.text
            values = (json.dumps(wrong_inputs), copied_id, result["seq"])
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
                assert verify_main(reader) == CURRENT_VERSION
                reader.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", values)
                with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                    verify_main(reader)
                reader.rollback()
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", values)
            try:
                with pytest.raises(RuntimeRecordError):
                    await db.load_messages(copied_id)
                assert (await db.read_session_result(copied_id, terminal["request_id"])).missing == "answer_reference_invalid"
            finally:
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                     (json.dumps(result["tool_input"]), copied_id, result["seq"]))

        duplicate_status = '{"status":"success",' + json.dumps(result["content"])[1:]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            reader.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                           (duplicate_status, copied_id, result["seq"]))
            with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                verify_main(reader)
            reader.rollback()
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                             (duplicate_status, copied_id, result["seq"]))
        try:
            with pytest.raises(RuntimeRecordError):
                await db.get_committed_terminal(copied_id, terminal["request_id"])
            with pytest.raises(RuntimeRecordError):
                await db.load_messages(copied_id)
        finally:
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                                 (json.dumps(result["content"]), copied_id, result["seq"]))


async def test_acp_failed_retirement_closes_cards_before_waiting_on_publication(acp_installation, monkeypatch):
    from server import monitor
    from server.sessions import publication

    metrics, diagnostics = [], []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(publication, "_MAX_PUBLICATIONS", 1)
    boot, db, work, agent_id = acp_installation
    publication_entered, release_publication = asyncio.Event(), asyncio.Event()
    force_failure, cleanup_failed = asyncio.Event(), asyncio.Event()
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")

    async def fail_retirement(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            await force_failure.wait()
            raise failure

    def observe_fatal(error, *, diagnostic):
        assert error is failure
        key, detail = diagnostic
        assert key == "OCTOPUS_AGY_ATTEMPT"
        diagnostics.append(json.loads(detail))
        cleanup_failed.set()

    async def block_publication(frame):
        if frame.get("task_id") == "first-child" and not publication_entered.is_set():
            publication_entered.set()
            await release_publication.wait()

    monkeypatch.setattr(HarnessRun, "_stop_process", fail_retirement)
    monkeypatch.setattr(db.health, "fail", observe_fatal)
    async with boot(lambda manager: manager.on_broadcast("slow subscriber", block_publication)) as (client, address):
        sid = await _conversation(client, work, agent_id)
        try:
            async with connect(address) as socket:
                await _send(socket, sid, "retirement-with-pending-publication", "fixture standard child EOF")
                started = (await _events(socket, lambda frame: frame["type"] == "attempt_started"))[-1]
                await asyncio.wait_for(publication_entered.wait(), 4)
                force_failure.set()
                await asyncio.wait_for(cleanup_failed.wait(), 4)
                assert not release_publication.is_set()
                assert not [event for event in metrics if event.kind == "antigravity_attempt"]
                detail, = diagnostics
                assert detail["owner_failed"] and detail["resource_state"] == "failed"
                assert detail["request_id"] == started["request_id"]
                assert detail["attempt_id"] == started["attempt_id"]
                rows = await db.load_messages(sid)
                states = {}
                for row in rows:
                    if row["type"] == "native_subagent":
                        record = row["runtime_metadata"]["record"]
                        states[record["source"]["session_id"]] = record["observation"]
                assert (states["first-child"]["status"], states["first-child"]["observation_status"]) == ("unknown", "closed")
                assert (states["second-child"]["status"], states["second-child"]["observation_status"]) == (
                    "completed", "closed",
                )
        finally:
            force_failure.set()
            release_publication.set()


@pytest.mark.parametrize(
    ("cross_overall", "retirement_fails", "expected"),
    [
        ("never", True, ("idle", 10)),
        ("before_close", False, ("overall", 30)),
        ("before_close", True, ("overall", 30)),
        ("while_retiring", False, ("idle", 10)),
        ("while_retiring", True, ("idle", 10)),
    ],
)
async def test_acp_retirement_preserves_deadline_at_close(
    acp_installation, acp_deadline_clock, monkeypatch, cross_overall, retirement_fails, expected,
):
    from server import monitor

    samples, diagnostics = [], []
    monkeypatch.setattr(monitor, "record", samples.append)
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", 30)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    failed = asyncio.Event()
    original_stop = HarnessRun._stop_process
    stop_on_timeout = owner_runtime.OwnerRuntime._stop_timed_out_attempt
    failure = RuntimeError("Fixture could not confirm original group retirement")
    watchdog = []

    async def stop(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            if cross_overall == "while_retiring":
                assert execution.attempt.clock.closed_at < execution.settlement.overall_deadline
                acp_deadline_clock.offset = execution.settlement.overall_deadline + 1 - time.monotonic()
            if retirement_fails:
                raise failure

    async def close_at_boundary(runtime, active, reason):
        watchdog.append(reason)
        if cross_overall == "before_close":
            acp_deadline_clock.offset = active.settlement.overall_deadline + 1 - time.monotonic()
        await stop_on_timeout(runtime, active, reason)

    def fatal(error, *, diagnostic):
        assert error is failure
        diagnostics.append(json.loads(diagnostic[1]))
        failed.set()

    monkeypatch.setattr(HarnessRun, "_stop_process", stop)
    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_stop_timed_out_attempt", close_at_boundary)
    monkeypatch.setattr(db.health, "fail", fatal)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "idle-with-failed-retirement", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        execution = owner.runtime.current
        acp_deadline_clock.offset = execution.attempt.clock.idle_deadline + 1 - time.monotonic()
        owner.wake()
        def attempts():
            return [event for event in samples if event.kind == "antigravity_attempt" and event.session_id == sid]

        if retirement_fails:
            await asyncio.wait_for(failed.wait(), 4)
            assert not attempts()
            detail, = diagnostics
            assert detail["error_code"] == "turn_timeout" and detail["resource_state"] == "failed"
        else:
            frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            assert frames[-1]["content"]["code"] == "turn_timeout"
            sample, = attempts()
            detail = sample.detail
            assert detail["resource_state"] == "proven"
        assert watchdog == [("idle", 10)]
        assert (detail["end_reason"], detail["timeout_limit_seconds"]) == expected


@pytest.mark.parametrize(
    "ending", ["proven", "failed", "owner_cancelled", "stop_proven", "stop_failed", "stop_after_eof"],
)
async def test_acp_deadline_reason_survives_late_eof_and_retirement(
    acp_installation, acp_deadline_clock, monkeypatch, ending,
):
    from server import monitor

    retirement_fails = ending in {"failed", "owner_cancelled", "stop_failed", "stop_after_eof"}
    stop_on_open_attempt = ending in {"stop_proven", "stop_failed"}
    accepted_stop = stop_on_open_attempt or ending == "stop_after_eof"
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    blocked, release, fatal = asyncio.Event(), asyncio.Event(), asyncio.Event()
    diagnostics, samples = [], []
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")

    async def stop(run):
        await original_stop(run)
        if retirement_fails and isinstance(run._driver, AntigravityDriver):
            raise failure

    def observe_fatal(error, *, diagnostic):
        assert error is failure
        key, detail = diagnostic
        assert key == "OCTOPUS_AGY_ATTEMPT"
        diagnostics.append(json.loads(detail))
        fatal.set()

    monkeypatch.setattr(HarnessRun, "_stop_process", stop)
    monkeypatch.setattr(db.health, "fail", observe_fatal)
    monkeypatch.setattr(monitor, "record", samples.append)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        handle = manager._handle_stream_event

        async def hold_observation(session, attempt, event):
            if event.subagent is not None and event.subagent.task_id == "deadline-child" and not blocked.is_set():
                blocked.set()
                await release.wait()
            return await handle(session, attempt, event)

        monkeypatch.setattr(manager, "_handle_stream_event", hold_observation)
        sid = await _conversation(client, work, agent_id)
        try:
            await _send(socket, sid, "late-acp-eof", "fixture child activity deadline after root")
            await asyncio.wait_for(blocked.wait(), 3)
            owner = manager._session_owners[id(manager.get_session(sid))]
            attempt = owner.runtime.current.attempt
            run = attempt.backend
            driver = run._driver
            async with asyncio.timeout(3):
                while driver._main_stop_reason != "end_turn":
                    await asyncio.sleep(.01)
            acp_deadline_clock.offset = 12
            if not stop_on_open_attempt:
                (work / "finish-activity-fixture").touch()
                async with asyncio.timeout(3):
                    while driver._children.get("deadline-child").foreground_pending:
                        await asyncio.sleep(.01)
                (work / "disconnect-activity-fixture").touch()
                async with asyncio.timeout(3):
                    while run.retirement_state != ("failed" if retirement_fails else "proven"):
                        await asyncio.sleep(.01)
            stopping = None
            if accepted_stop:
                was_closed = attempt.clock.closed_at
                stopping = asyncio.create_task(manager.interrupt(sid))
                async with asyncio.timeout(3):
                    while not owner.stop_waiting:
                        await asyncio.sleep(.01)
                if was_closed is not None:
                    assert attempt.clock.closed_at == was_closed
                else:
                    assert run.native_end_reason == "user_stop"
            assert attempt.clock.idle_expired_at(attempt.clock.closed_at)
            if ending == "owner_cancelled" or accepted_stop:
                owner.task.cancel()
                await asyncio.gather(owner.task, return_exceptions=True)
            if stopping is not None:
                with pytest.raises(SessionOwnerUnavailable):
                    await stopping
        finally:
            release.set()

        if retirement_fails:
            await asyncio.wait_for(fatal.wait(), 4)
            detail, = diagnostics
            assert detail["resource_state"] == "failed"
            assert detail["native_stop_reason"] == "end_turn"
            assert detail["attempt_id"] == attempt.attempt_id
            expected = ("native_retirement_failed", "native_retirement_failed", None) if stop_on_open_attempt else (
                "turn_timeout", "idle", 10
            )
            assert (detail["error_code"], detail["end_reason"], detail["timeout_limit_seconds"]) == expected
        elif stop_on_open_attempt:
            await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 4)
            sample, = [event for event in samples if event.kind == "antigravity_attempt" and event.session_id == sid]
            assert sample.error_code == sample.detail["end_reason"] == "session_owner_failed"
            assert sample.detail["resource_state"] == "proven" and sample.detail["timeout_limit_seconds"] is None
        else:
            frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            assert frames[-1]["content"]["code"] == "turn_timeout"


@pytest.mark.parametrize("resource_state", ["proven", "failed", "unconfirmed"])
async def test_acp_owner_failure_reports_original_resource_retirement(acp_installation, monkeypatch, resource_state):
    from server import monitor
    from server.sessions import ownership

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    working, release = asyncio.Event(), asyncio.Event()
    boot, db, work, agent_id = acp_installation
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")
    fatal, diagnostics = [], []
    if resource_state == "unconfirmed":
        monkeypatch.setattr(ownership, "_BACKEND_RETIRE_TIMEOUT", 1.5)

    async def gate_retirement(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            working.set()
            await release.wait()
            if resource_state == "failed":
                raise failure

    monkeypatch.setattr(HarnessRun, "_stop_process", gate_retirement)
    def observe_fatal(error, *, diagnostic):
        fatal.append(error)
        diagnostics.append(json.loads(diagnostic[1]))

    monkeypatch.setattr(db.health, "fail", observe_fatal)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "owner-failure-with-active-acp", "fixture child activity deadline after root")
        frames = await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        started = next(frame for frame in frames if frame["type"] == "attempt_started")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        run = owner.runtime.current.attempt.backend
        async with asyncio.timeout(2):
            while run._driver._main_stop_reason != "end_turn":
                await asyncio.sleep(.01)
        owner.task.cancel()
        try:
            await asyncio.wait_for(working.wait(), 3)
            assert not [event for event in metrics if event.kind == "antigravity_attempt"]
            if resource_state == "proven":
                paused = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert paused["paused"]
                await _events(socket, lambda frame: frame.get("dispatch_state") == paused)
            if resource_state == "unconfirmed":
                await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 3)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 3)
        samples = [event.detail for event in metrics if event.kind == "antigravity_attempt"]
        if resource_state == "proven":
            assert not diagnostics
            detail, = samples
        else:
            assert not samples
            detail, = diagnostics
        assert detail["request_id"] == started["request_id"]
        assert detail["attempt_id"] == started["attempt_id"]
        assert detail["resource_state"] == resource_state and detail["owner_failed"]
        assert detail["native_stop_reason"] == "end_turn"
        if resource_state == "unconfirmed":
            await asyncio.wait_for(run.wait_retirement(), 2)
            assert len(fatal) == 1 and isinstance(fatal[0], TimeoutError)
        else:
            assert fatal == ([failure] if resource_state == "failed" else [])


@pytest.mark.parametrize("proof_finishes", [True, False])
async def test_acp_failed_retirement_joins_matched_input_proof_without_waiting_for_eof(
    acp_peer, monkeypatch, proof_finishes,
):
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    run.bind_completion_owner()
    observed, release, retiring = asyncio.Event(), asyncio.Event(), asyncio.Event()
    accepted = []
    original_stop = run._stop_process

    async def record(evidence):
        if evidence.state == "accepted":
            observed.set()
            await release.wait()
            accepted.append(evidence)

    async def fail_before_reader_join():
        retiring.set()
        raise RuntimeError("Fixture could not join the original reader")

    run.bind_input_recorder(record)
    monkeypatch.setattr(run, "_stop_process", fail_before_reader_join)
    if not proof_finishes:
        monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture proof before failed retirement", str(work))
            while not run._driver.completion_candidate:
                await asyncio.sleep(0)
            run.retire("user_stop")
            await retiring.wait()
            assert observed.is_set() and not run._stream_closed
            if proof_finishes:
                release.set()
            events = [event async for event in run.stream()]
            assert [proof.stop_reason for proof in accepted] == (["end_turn"] if proof_finishes else [])
            assert run.protocol_issues.get("native_input_recording_failed", 0) == (0 if proof_finishes else 1)
            assert events[-1].error_code == "native_retirement_failed"
            assert run._stdout_task is not None and not run._stdout_task.done()
    finally:
        release.set()
        await original_stop()


@pytest.mark.parametrize("batch_pending,collection_timeout", [(False, False), (True, False), (True, True)])
async def test_acp_failed_retirement_freezes_cards_while_the_pipe_is_still_open(
    acp_peer, monkeypatch, batch_pending, collection_timeout,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    original_stop = run._stop_process
    parsed, release_batch = asyncio.Event(), asyncio.Event()

    async def record(_):
        pass

    async def fail_before_reader_join():
        raise RuntimeError("Fixture could not join the original reader")

    run.bind_tool_context("request", "attempt")
    run.bind_input_recorder(record)
    if collection_timeout:
        monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
    else:
        monkeypatch.setattr(run, "_stop_process", fail_before_reader_join)
    if batch_pending:
        emit = run.emit_event

        async def block_batch_after_body(event):
            await emit(event)
            if event.text_purpose == "child" and event.content == "Before cutoff auth":
                parsed.set()
                await release_batch.wait()

        monkeypatch.setattr(run, "emit_event", block_batch_after_body)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture retirement batch cutoff" if batch_pending else "fixture retirement cutoff", str(work))
            opening = run.stream()
            while (event := await anext(opening)).subagent is None:
                pass
            assert event.subagent.task_id == "before-cutoff" and event.subagent.status == "running"
            if batch_pending:
                await parsed.wait()
            else:
                while (event := await anext(opening)).content != "Reader reached cutoff fixture.":
                    pass
            run.retire("user_stop")
            if collection_timeout:
                await run.wait_retirement()
            else:
                with pytest.raises(RuntimeError, match="could not join the original reader"):
                    await run.wait_retirement()
            while not run._stream_closed:
                await asyncio.sleep(0)
            if not collection_timeout:
                assert run._stdout_task is not None and not run._stdout_task.done()
                first_late_line = run._stdout_line_number + 1
                (work / "release-after-cutoff").touch()
                release_batch.set()
                while run._stdout_line_number < first_late_line + 1:
                    await asyncio.sleep(.01)
            remaining = [event async for event in opening]
            bodies = [event for event in remaining if event.text_purpose == "child"]
            assert [event.content for event in bodies] == (
                ["Before cutoff auth", ". Released."] if batch_pending else ["Before cutoff [redacted]"]
            )
            tool, = [event for event in remaining if event.type == "tool_use"]
            assert tool.tool_name == "Before cutoff tool" and tool.identity_checked
            closure = [event for event in remaining if event.subagent is not None]
            assert [(item.subagent.task_id, item.work_observation.status) for item in closure] == [("before-cutoff", "unknown")]
            failure, = [event for event in remaining if event.error_code == (
                "native_collection_incomplete" if collection_timeout else "native_retirement_failed"
            )]
            assert remaining.index(bodies[0]) < remaining.index(tool) < remaining.index(closure[0]) < remaining.index(failure)
    finally:
        release_batch.set()
        await original_stop()


@pytest.mark.parametrize("cutoff", [False, True])
async def test_acp_oversized_retirement_body_preserves_only_the_accepted_prefix(acp_peer, monkeypatch, cutoff):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    last_preview, release = asyncio.Event(), asyncio.Event()
    emit = run.emit_event
    stop_process = run._stop_process

    async def record(_):
        pass

    async def hold_before_complete_body(event):
        await emit(event)
        if cutoff and event.type == "text_delta" and (event.content or "").startswith("🎈"):
            last_preview.set()
            await release.wait()

    async def fail_before_reader_join():
        raise RuntimeError("Fixture could not join the original reader")

    run.bind_input_recorder(record)
    monkeypatch.setattr(run, "emit_event", hold_before_complete_body)
    if cutoff:
        monkeypatch.setattr(run, "_stop_process", fail_before_reader_join)
    try:
        async with asyncio.timeout(8):
            await run.start("fixture oversized retirement body", str(work))
            if cutoff:
                await last_preview.wait()
                run.retire("user_stop")
            events = [event async for event in run.stream()]
            if cutoff:
                with pytest.raises(RuntimeError, match="could not join the original reader"):
                    await run.wait_retirement()
            else:
                await run.wait_retirement()
        assert [event.content for event in events if event.type == "text"] == ["Retained prefix."]
        assert [event.content for event in events if event.type == "tool_result"] == ["Retained tool output"]
        closed, = [event for event in events if event.work_observation is not None
                   and event.work_observation.observation_status == "closed"]
        failure, = [event for event in events if event.type == "collection_error"]
        assert events.index(closed) < events.index(failure)
        assert failure.error_code == ("native_retirement_failed" if cutoff else "native_output_overflow")
        assert run.protocol_issues["native_output_overflow"] == 1
    finally:
        release.set()
        await stop_process()
