"""Function-scoped ACP peer, installation and shared protocol helpers."""

import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from websockets.asyncio.client import connect

from server.agent_manager import AgentManager
from server.app_agent import AppAgentManager
from server.applications import ApplicationManager
from server.bg_tasks import BgTaskManager
from server.config import settings
from server.database import Database
from server.delegations import DelegationManager
from server.deps import get_session_manager, set_user_manager
from server.harness import get_harness
from server.harness import run as run_module
from server.harness.antigravity_acp import AntigravityDriver
from server.mcp_identity import (
    mcp_input_gate,
    mint,
    verify,
)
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
from server.runtime_records import AcpSteerContract
from server.sessions import SessionManager, owner_runtime
from server.submission_models import AcpNativeInputEvidence
from server.users import UserManager
from tests._fixtures.jsonl_frames import read_frames
from tests.accounts import create_account
from tests.callback_api import start_callback_api
from tests.installation_settings import installation_settings

BACKEND = "antigravity-cli"


NATIVE_SESSION = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def acp_peer(tmp_path, monkeypatch, _hermetic_execution_boundary):
    fixture = Path(__file__).with_name("_fixtures") / "fake_agy.py"
    binary = tmp_path / "agy"
    binary.write_text(f"#!{sys.executable}\n" + fixture.read_text())
    binary.chmod(0o700)
    _hermetic_execution_boundary.allow_fake_executable(binary)
    monkeypatch.setattr(settings, "antigravity_cli_binary", str(binary))
    work = tmp_path / "work"
    work.mkdir()
    return work


@pytest.fixture
async def acp_installation(acp_peer, tmp_path, monkeypatch, request, _worker_master_key):
    work = acp_peer
    if getattr(request, "param", None) == "portable":
        config, _ = installation_settings(tmp_path)
        config.db_path = str(tmp_path / "product.sqlite")
        config.antigravity_cli_binary = settings.antigravity_cli_binary
        for key, value in config.model_dump().items():
            monkeypatch.setattr(settings, key, value)
    else:
        monkeypatch.setattr(settings, "master_key", _worker_master_key)
    db = Database(str(tmp_path / "product.sqlite"))
    await db.initialize()
    account, token = await create_account(db, extra_roots=[work])
    agent = await db.get_system_agent(user_id=account["id"])
    await db.update_agent(agent["id"], backend=BACKEND)
    await AgentManager(db).create_agent(name="Fixture helper", backend=BACKEND, user_id=account["id"])
    @asynccontextmanager
    async def boot(observe_manager=None, *, database=db, with_applications=False, mcp: bool = True,
                   previous_writers_retired: bool = False, private_callbacks=False):
        monkeypatch.setattr(agents, "_manager", AgentManager(database))
        set_user_manager(UserManager(database))
        manager = SessionManager()
        await manager.initialize(database, previous_writers_retired=previous_writers_retired)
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
            backends.router, agents.router, files.router, *app_routes, mcp=mcp, websocket=True,
            private_callbacks=private_callbacks,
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


async def _rewind_at_latest_user(client, db, parent):
    user = [row for row in await db.load_messages(parent) if row["role"] == "user"][-1]
    fork = await client.post(f"/api/sessions/{parent}/fork", json={
        "rewind_to_msg_seq": user["seq"], "revert_files": False,
    })
    assert fork.status_code == 201, fork.text
    return fork.json()["id"]


@pytest.fixture
def concurrent_acp_profile(monkeypatch, acp_peer):
    harness = get_harness(BACKEND)
    assert not harness.profile.can_steer
    path = (acp_peer.parent / "agy").resolve()
    stat = path.stat()
    revision = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def qualify(executable, capabilities, _client, _context, _model, _effort):
        if executable.path == str(path) and executable.revision == revision and capabilities.http_mcp:
            return AcpSteerContract(protocol="acp-v1", recipe="controlled-peer-v1")
        return None

    monkeypatch.setattr(harness, "profile", replace(
        harness.profile, can_steer=True, new_driver=lambda profile: AntigravityDriver(profile, steer_recipe=qualify),
    ))


async def _steer(manager, session, key, prompt):
    receipt = await manager.start_message(session, prompt, client_request_id=key, steerable=True)
    assert receipt.disposition == "steered"
    return receipt


@asynccontextmanager
async def _ticket_tools(client, chat):
    run = chat._run.backend
    token = mint(chat.id, user_id=chat.user_id, run_lease_id=run.run_lease_id,
                 wiki_task_id=chat._run.wiki_task_id, transport_only=True)
    gate = mcp_input_gate(verify(token, transport_only=True))
    assert gate is not None
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http, streamable_http_client(
        str(client.base_url.join("/mcp/ask_agent/mcp")), http_client=http,
    ) as (read, write, _), ClientSession(read, write) as tools:
        await tools.initialize()

        async def call(tool_name, **arguments):
            return await tools.call_tool(tool_name, {gate.binding.field: gate.binding.challenge, **arguments})

        yield call


async def _complete(receipt):
    return await asyncio.wait_for(receipt.wait(), 5)


async def _commit_acp_proof(db, run, session, client_id, state):
    row = await db.get_client_submission(session, client_id)
    evidence = AcpNativeInputEvidence.model_validate(row["native_inputs"][0])
    update = {"state": state}
    if state == "accepted":
        update.update(acceptance_source="prompt_response", stop_reason="end_turn")
    await run.capture_input_recorder()(evidence.model_copy(update=update))


@pytest.fixture
def acp_deadline_clock(monkeypatch):
    from types import SimpleNamespace

    from server.sessions import runtime_types

    clock = SimpleNamespace(offset=0.0, time=time.time)
    clock.monotonic = lambda: time.monotonic() + clock.offset
    for module in (owner_runtime, runtime_types, run_module):
        monkeypatch.setattr(module, "time", clock)
    return clock
