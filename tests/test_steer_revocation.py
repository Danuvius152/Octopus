"""Committed tool changes, original Run writers and actual tool entry."""

import asyncio
import json
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP

from server import deps, mcp_http
from server.config import settings
from server.connector_manager import (
    ConnectorBindingOperationUnavailable,
    ConnectorManager,
)
from server.database import Database
from server.db.base import ConfigurationGuard
from server.harness.codex_app_server import build_argv as codex_argv
from server.mcp_identity import mint
from server.oauth_providers import OAuthTokenSet
from server.routers import connectors
from server.sessions.client_submissions import confirmed_execution
from server.users import UserManager
from tests.callback_api import start_callback_api
from tests.claude_runtime import SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.connector_runtime import metrics as metrics
from tests.native_app_server import active_root, until, wait_until
from tests.native_app_server import native_runtime as native_runtime
from tests.session_runtime import wait_dispatch_idle


async def install(db, session, identifier="github1"):
    await db.save_connector_installation(installation_id=identifier, user_id=session.user_id,
        kind="github", label="test", auth_type="oauth", secret_encrypted="fixture", created_at="2026-01-01",
        external_account_id=identifier.removeprefix("github"), scopes=["read"])
    await db.set_owned_agent_connector(session.agent_id, identifier, True, session.user_id)


@asynccontextmanager
async def client(entry):
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {entry.credential}"}) as http, streamable_http_client(
        entry.url, http_client=http,
    ) as (read, write, _), ClientSession(read, write) as tools:
        await tools.initialize()
        yield tools


@pytest.mark.parametrize("change", [
    "unbind", "scope", "reconnect", "delete", "cascade", "replace", "commit", "replace-commit",
    "handoff", "handoff-rename", "handoff-rollback", "entry-first",
])
async def test_worker_wait_cannot_carry_withdrawn_permission(native_runtime, tmp_path, monkeypatch, change):
    _, db, session, _, starts, _ = native_runtime
    deps.set_user_manager(UserManager(db))
    await install(db, session)
    await db.update_agent(session.agent_id, mcp_servers=["bg", "ask"])
    entered = []
    limiter = anyio.CapacityLimiter(1)
    monkeypatch.setattr(mcp_http, "CapacityLimiter", lambda _: limiter)
    worker, committed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    if change.startswith("handoff"):
        from_thread = anyio.from_thread.run

        def pause_before_worker_receives_permission(fn, *args, **kwargs):
            decision = from_thread(fn, *args, **kwargs)
            if args == ("github", "/mcp/github/mcp", "probe"):
                loop.call_soon_threadsafe(worker.set)
                assert resume.wait(5)
            return decision

        monkeypatch.setattr(anyio.from_thread, "run", pause_before_worker_receives_permission)
    if change in {"commit", "replace-commit"}:
        threaded = mcp_http._threaded

        def observe_worker(fn, limiter):
            def dispatch(**kwargs):
                loop.call_soon_threadsafe(worker.set)
                return fn(**kwargs)

            return threaded(dispatch, limiter)

        monkeypatch.setattr(mcp_http, "_threaded", observe_worker)

    def probe():
        entered.append("github")
        if change == "entry-first":
            loop.call_soon_threadsafe(worker.set)
            assert resume.wait(5)
        return "revoked"

    async def allowed():
        entered.append("bg")
        return "allowed"

    def load(path, **kwargs):
        server = FastMCP(path)
        server.add_tool(probe if path.endswith("github") else allowed, name="probe")
        return server

    monkeypatch.setattr(mcp_http, "_load", load)
    api = await start_callback_api(readiness_token=mint("ready", user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    try:
        await active_root(native_runtime, tmp_path)
        github, = [entry for entry in starts[0].mcp_servers if entry.installation_id == "github1"]
        bg, = [entry for entry in starts[0].mcp_servers if entry.key == "bg"]
        async with client(github) as old, client(bg) as keep:
            async with limiter:
                queued = asyncio.create_task(old.call_tool("probe", {}))
                await until(lambda: limiter.statistics().tasks_waiting == 1)
                if change == "unbind":
                    await db.set_owned_agent_connector(session.agent_id, "github1", False, session.user_id)
                elif change in {"commit", "replace-commit"}:
                    commit = db.conn.commit

                    async def hold_after_commit():
                        await commit()
                        if db._write_owner is update:
                            committed.set()
                            await release.wait()

                    monkeypatch.setattr(db.conn, "commit", hold_after_commit)
                    if change == "replace-commit":
                        update = asyncio.create_task(db.replace_agent_connectors(session.agent_id, [], session.user_id))
                    else:
                        update = asyncio.create_task(db.set_owned_agent_connector(
                            session.agent_id, "github1", False, session.user_id))
                    await asyncio.wait_for(committed.wait(), 3)
                    if change == "replace-commit":
                        update.cancel()
                elif change == "replace":
                    await db.replace_agent_connectors(session.agent_id, [], session.user_id)
                elif change == "scope":
                    await db.update_connector_installation("github1", scopes=[])
                elif change == "reconnect":
                    await db.update_connector_installation("github1", needs_reconnect=True)
                elif change == "delete":
                    await db.delete_connector_installation("github1")
                elif change == "cascade":
                    await db.delete_connector_installations_by_kind("github")
            if change.startswith("handoff") or change == "entry-first":
                await asyncio.wait_for(worker.wait(), 3)
                assert entered == (["github"] if change == "entry-first" else [])
                if change == "handoff-rename":
                    await db.update_connector_installation("github1", label="new name")
                elif change == "handoff-rollback":
                    def refuse():
                        raise ValueError("rolled back")

                    with pytest.raises(ValueError, match="rolled back"):
                        await db.update_agent(session.agent_id, tool_allow="mcp__bg",
                                              verify_configuration=ConfigurationGuard(refuse))
                    assert session._run.backend.steering_open
                else:
                    await db.set_owned_agent_connector(session.agent_id, "github1", False, session.user_id)
                resume.set()
            if change in {"commit", "replace-commit"}:
                try:
                    await asyncio.wait_for(worker.wait(), 3)
                finally:
                    release.set()
                if change == "replace-commit":
                    with pytest.raises(asyncio.CancelledError):
                        await update
                else:
                    await update
            result = await asyncio.wait_for(queued, 3)
            assert not (await keep.call_tool("probe", {})).isError
            await db.update_agent(session.agent_id, mcp_servers=["ask", "schedule"])
            assert (await keep.call_tool("probe", {})).isError
            if change == "unbind":
                await install(db, session, "github2")
                backend = session._run.backend
                for url, iid in ((github.url, "github2"), (bg.url.replace("/bg/", "/schedule/"), None)):
                    token = mint(session.id, iid, session.user_id, run_lease_id=backend.run_lease_id,
                                 work_id=backend.work_id)
                    async with httpx.AsyncClient() as http:
                        denied = await http.post(url, headers={"Authorization": f"Bearer {token}"}, json={})
                        assert denied.status_code in {401, 403}
            allowed_probe = change in {"entry-first", "handoff-rename", "handoff-rollback"}
            assert entered == (["github", "bg"] if allowed_probe else ["bg"])
            assert result.isError is not allowed_probe
    finally:
        resume.set()
        release.set()
        (tmp_path / "native-finish").touch()
        await api.stop()


@pytest.mark.parametrize("receipt,confirmed", [
    pytest.param({"id": "m1"}, False, id="missing-labels"),
    pytest.param({"id": "m1", "labelIds": []}, True, id="empty-labels"),
])
async def test_late_gmail_write_keeps_its_receipt_across_binding_replacement(
    native_runtime, tmp_path, monkeypatch, metrics, receipt, confirmed,
):
    _, db, session, _, starts, _ = native_runtime
    owner, agent = session.user_id, session.agent_id
    deps.set_user_manager(UserManager(db))
    manager = ConnectorManager(db)
    monkeypatch.setattr(connectors, "_manager", manager)
    monkeypatch.delenv("OCTOPUS_API_BASE", raising=False)
    entered, release = asyncio.Event(), asyncio.Event()
    writes = []
    send = httpx.AsyncHTTPTransport.handle_async_request

    async def upstream(transport, request):
        if request.url.host == "127.0.0.1":
            return await send(transport, request)
        assert request.url.host == "gmail.googleapis.com"
        account = request.headers["Authorization"].removeprefix("Bearer ")
        if request.method == "GET" and request.url.path == "/gmail/v1/users/me/profile":
            return httpx.Response(200, json={"emailAddress": f"{account}@example.com"}, request=request)
        writes.append((account, request.method, request.url.path, json.loads(request.content)))
        entered.set()
        await release.wait()
        return httpx.Response(200, json=receipt, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)

    async def install_gmail(account):
        tokens = OAuthTokenSet(account, None, time.time() + 3600, scopes=["https://www.googleapis.com/auth/gmail.modify"])
        row = await manager.complete_install(kind="gmail", token_set=tokens, user_id=owner)
        return row["id"]

    original, other = await install_gmail("first"), await install_gmail("second")
    await manager.set_agent_connector(agent, original, True, owner)
    api = await start_callback_api(connectors.router, readiness_token=mint("ready", user_id=owner))
    monkeypatch.setattr(settings, "port", api.port)
    try:
        await active_root(native_runtime, tmp_path)
        entry, = [e for e in starts[0].mcp_servers if e.installation_id == original]
        async with client(entry) as tools:
            args = {"message_id": "m1", "label_ids": ["A", "B"]}
            pending = asyncio.create_task(tools.call_tool("unlabel", args))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                first, second = uuid4(), uuid4()
                old, status, enabled = await manager.reserve_agent_connector(agent, original, True, first, owner)
                assert (status, enabled) == ("reserved", True)
                await manager.replace_agent_connectors(agent, [other], owner)
                new, status, enabled = await manager.reserve_agent_connector(agent, original, True, second, owner)
                assert (status, enabled) == ("reserved", False) and old != new

                # Both intents address the same binding. Only the new one may restore it.
                with pytest.raises(ConnectorBindingOperationUnavailable):
                    await manager.apply_agent_connector(agent, original, old, first, owner)
                assert await manager.settle_agent_connector(agent, original, old, owner) == ("retired", False)
                denied = await asyncio.wait_for(tools.call_tool("unlabel", args), 3)
                assert denied.isError and "no longer available" in denied.content[0].text
                assert not pending.done()
                release.set()
                result = await asyncio.wait_for(pending, 3)
                assert not result.isError
                output = result.content[0].text
                if confirmed:
                    assert json.loads(output) == {"id": "m1", "labels": []}
                else:
                    failure = json.loads(output.removeprefix("Error: "))
                    assert failure["outcome"] == "outcome_unknown"
                    assert "unlabel" in failure["operation"] and "m1" in failure["next_step"]
                assert await manager.get_agent_connector_bindings(agent, owner) == ([other], {original: new})
                await manager.apply_agent_connector(agent, original, new, second, owner)
                assert await manager.settle_agent_connector(agent, original, new, owner) == ("applied", True)
                assert await manager.settle_agent_connector(agent, original, old, owner) == ("retired", True)
                bound, reserved = await manager.get_agent_connector_bindings(agent, owner)
                assert set(bound) == {original, other} and not reserved
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)
    finally:
        (tmp_path / "native-finish").touch()
        await api.stop()

    assert writes == [("first", "POST", "/gmail/v1/users/me/messages/m1/modify", {"removeLabelIds": ["A", "B"]})]
    await metrics.drain()
    event, = await metrics.conn.execute_fetchall(
        "SELECT session_id, ok, error_code, detail FROM events WHERE kind = 'connector_call'"
    )
    assert event[:3] == (session.id, int(confirmed), None if confirmed else "resource_decode")
    assert json.loads(event[3])["installation_id"] == original


@pytest.fixture(params=["claude", "codex"])
def writer_runtime(request):
    return request.param, request.getfixturevalue("claude_runtime" if request.param == "claude" else "native_runtime")


async def test_claude_guidance_with_partial_wiki_and_discoverable_send(claude_runtime, tmp_path, monkeypatch):
    from server.routers import wiki
    from server.wiki.registry import registry

    manager, db, session, starts, _ = claude_runtime
    deps.set_user_manager(UserManager(db))
    vault = tmp_path / "vault"
    vault.mkdir()
    registry.configure(session.user_id, vault, session.agent_id)
    await db.update_agent(session.agent_id, mcp_servers=[], tool_deny="mcp__wiki__retry_job")
    await db.save_connector_installation(installation_id="123456-mail", user_id=session.user_id,
        kind="gmail", label="test", auth_type="oauth", secret_encrypted="fixture", created_at="2026-01-01",
        external_account_id="mail", scopes=["read"])
    await db.set_owned_agent_connector(session.agent_id, "123456-mail", True, session.user_id)
    api = await start_callback_api(wiki.router, overrides={deps.get_session_manager: lambda: manager},
                                   readiness_token=mint("ready", user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    try:
        (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
        await manager.start_message(session.id, "A", wiki_mode="auto")
        frame, = await inputs(tmp_path, 1)
        await until(lambda: session._steer_open)
        argv = frame["argv"]
        prompt = argv[argv.index("--append-system-prompt") + 1]
        assert "load_guide" in prompt and "cancel_job" in prompt and "重试" not in prompt
        assert "mcp__wiki__retry_job" in argv[argv.index("--disallowedTools") + 1].split(",")
        assert "retry_job" not in prompt
        assert "Do not send" in prompt and "send_draft" not in prompt
        assert "mcp__gmail_123456__create_draft" in prompt
        entries = {entry.key: entry for entry in starts[0].mcp_servers}
        async with client(entries["gmail_123456"]) as tools:
            assert "send_draft" in {tool.name for tool in (await tools.list_tools()).tools}
        async with client(entries["wiki"]) as tools:
            guide = await tools.call_tool("load_guide", {"module": "query"})
            assert not guide.isError and "guide_digest" in guide.content[0].text
            denied = await tools.call_tool("retry_job", {"job_id": "unused"})
            assert denied.isError and "no longer available" in denied.content[0].text
    finally:
        await manager.interrupt(session.id)
        await api.stop()


async def test_claude_old_route_cannot_enter_after_configuration_switch(claude_runtime, tmp_path, monkeypatch):
    manager, db, session, starts, _ = claude_runtime
    deps.set_user_manager(UserManager(db))
    await db.update_agent(session.agent_id, mcp_servers=["bg"])
    effects = []

    def run(command: str):
        effects.append(command)
        return "called"

    def load(path, **kwargs):
        server = FastMCP(path)
        server.add_tool(run)
        return server

    monkeypatch.setattr(mcp_http, "_load", load)
    api = await start_callback_api(readiness_token=mint("ready", user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    try:
        (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
        root = await manager.start_message(session.id, "A")
        first, = await inputs(tmp_path, 1)
        await until(lambda: session._steer_open)
        entry, = starts[0].mcp_servers
        async with client(entry) as tools:
            assert not (await tools.call_tool("run", {"command": "before"})).isError
            await db.update_agent(session.agent_id, mcp_servers=[])
            denied = await tools.call_tool("run", {"command": "after"})
            assert denied.isError and "no longer available" in denied.content[0].text
        inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success", "is_error": False,
                          "result": "Done", "user_message_uuid": first["input"]["uuid"]})
        assert (await asyncio.wait_for(root.wait(), 5)).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)
        await manager.start_message(session.id, "B")
        await inputs(tmp_path, 2)
        await until(lambda: session._steer_open)
        assert not starts[1].mcp_servers
        async with httpx.AsyncClient() as http:
            response = await http.post(entry.url, headers={"Authorization": f"Bearer {entry.credential}",
                "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "method": "tools/call",
                "id": 1, "params": {"name": "run", "arguments": {"command": "next"}}})
            assert response.status_code == 401
        assert effects == ["before"]
    finally:
        await manager.interrupt(session.id)
        await api.stop()


async def test_assembled_schedule_tool_uses_only_its_live_session(writer_runtime, tmp_path, monkeypatch):
    from server.routers import schedules

    backend, runtime = writer_runtime
    manager, db, session = runtime[:3]
    deps.set_user_manager(UserManager(db))
    await db.update_agent(session.agent_id, mcp_servers=["schedule"])
    monkeypatch.setattr(schedules, "_db", db)
    api = await start_callback_api(schedules.session_router, overrides={deps.get_session_manager: lambda: manager},
                                   readiness_token=mint("ready", user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    try:
        if backend == "claude":
            (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
            await manager.start_message(session.id, "A")
            await inputs(tmp_path, 1)
            await until(lambda: session._steer_open)
            starts = runtime[3]
        else:
            await active_root(runtime, tmp_path)
            starts = runtime[4]
        entry, = [e for e in starts[0].mcp_servers if e.key == "schedule"]
        async with client(entry) as tools:
            result = await tools.call_tool("list", {})
            assert not result.isError and result.content[0].text == "No schedules set up for this agent yet."
            await manager.interrupt(session.id)
        async with httpx.AsyncClient() as http:
            response = await http.get(f"http://127.0.0.1:{api.port}/api/sessions/{session.id}/schedules",
                                      headers={"Authorization": f"Bearer {entry.credential}"})
            assert response.status_code == 401
    finally:
        (tmp_path / "native-finish").touch()
        await api.stop()


@pytest.mark.parametrize("order", ["unbind", "written", "application", "stop-after-requeue"])
async def test_original_writer_orders_steer_against_revocation(writer_runtime, order, tmp_path, monkeypatch):
    backend, runtime = writer_runtime
    manager, db, session = runtime[:3]
    if order == "application":
        await db.update_agent(session.agent_id, mcp_servers=[])
        await db.save_application(app_id="builder", name="Builder", app_dir=str(tmp_path), user_id=session.user_id,
                                  session_id=session.id, created_at="2026-12-01", updated_at="2026-12-01")
    else:
        await install(db, session)

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                                        *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "original")
    original_head = git("rev-parse", "HEAD")
    stopped = asyncio.Event()

    async def pause_at_claim(event):
        if event.get("type") == "dequeued" and event.get("request_id") == correction.request_id and not stopped.is_set():
            await manager.interrupt(session.id)
            stopped.set()

    intent, release = asyncio.Event(), asyncio.Event()
    plan = tmp_path / "claude-plan.json"
    if backend == "claude":
        plan.write_text(json.dumps({"hold": True}))
        root = await manager.start_message(session.id, "A")
        first = (await inputs(tmp_path, 1))[0]
        root_id = root.request_id
        await until(lambda: session._steer_open)
        delivery = db.set_steer_delivery

        async def local(*args, confirmed):
            result = await delivery(*args, confirmed=confirmed)
            if not confirmed:
                intent.set()
                await release.wait()
            return result

        monkeypatch.setattr(db, "set_steer_delivery", local)
    else:
        root_id = (await active_root(runtime, tmp_path))["request_id"]
        record = db.record_native_input

        async def native(sid, rid, evidence, **kwargs):
            await record(sid, rid, evidence, **kwargs)
            if evidence.kind == "steer" and evidence.is_send_marker:
                intent.set()
                await release.wait()

        monkeypatch.setattr(db, "record_native_input", native)

    def finish():
        if backend == "claude":
            plan.unlink(missing_ok=True)
            inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success", "is_error": False,
                              "result": "Done", "user_message_uuid": first["input"]["uuid"]})
        else:
            runtime.mode[0] = "normal"
            (tmp_path / "native-finish").touch()

    try:
        correction = await manager.start_message(session.id, "B", steerable=True, client_request_id="correct")
        assert correction.disposition == "steered"
        await asyncio.wait_for(intent.wait(), 3)
        assert (await db.get_client_submission(session.id, "correct"))["delivery_state"] == "unknown"
        if order == "written":
            release.set()
            async with asyncio.timeout(3):
                while (await db.get_client_submission(session.id, "correct"))["delivery_state"] != "confirmed":
                    await asyncio.sleep(.005)
        if order == "application":
            await db.set_application_deletion("builder", {"phase": "retiring", "keep_files": True})
        else:
            await db.set_owned_agent_connector(session.agent_id, "github1", False, session.user_id)
        release.set()
        async with asyncio.timeout(3):
            while True:
                saved = await db.get_client_submission(session.id, "correct")
                if saved["execution_state"] != "running" or saved["delivery_state"] == "confirmed":
                    break
                await asyncio.sleep(.005)
        assert saved["request_id"] == correction.request_id
        if order != "written":
            assert (saved["execution_state"], saved["execution_owner"], saved["delivery_state"]) == ("pending", None, "none")
            if order == "application":
                await db.delete_application("builder")
            later = await manager.start_message(session.id, "C", steerable=True)
            assert later.disposition == "accepted"
            assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == [
                correction.request_id, later.request_id]
            git("commit", "--allow-empty", "-qm", "successor")
            if order == "stop-after-requeue":
                manager.on_broadcast("stop-before-claim", pause_at_claim)
    finally:
        release.set()
        finish()
    if order == "stop-after-requeue":
        await asyncio.wait_for(stopped.wait(), 4)
        await manager.await_session_execution(session.id, timeout=3)
        manager.remove_broadcast("stop-before-claim")
        assert correction.execution.attempts == () and correction.completion is None
        git("commit", "--allow-empty", "-qm", "another change")
        await manager.resume_dispatch(session.id)
    await wait_dispatch_idle(manager, session.id)
    done = await asyncio.wait_for(correction.wait(), 3)
    assert done.outcome.status == "success"
    expected = root_id if order == "written" else correction.request_id
    assert done.request_id == expected
    assert [a.request_id for a in correction.execution.attempts] == [expected]
    saved = await db.get_client_submission(session.id, "correct")
    assert saved["request_id"] == correction.request_id and saved["execution_owner"] == expected
    messages = [row for row in await db.load_messages(session.id) if row["role"] == "user"]
    assert [row["content"] for row in messages[1:]] == (["B"] if order == "written" else ["B", "C"])
    assert messages[1]["git_head"] == original_head
    proof = await confirmed_execution(db, session.id, expected)
    assert proof.primary is not None and proof.primary[1].reference.request_id == expected
    if backend == "claude":
        frames = await inputs(tmp_path, len(messages))
        assert [frame["input"]["message"]["content"] for frame in frames] == [row["content"] for row in messages]
        assert (frames[1]["pid"] == first["pid"]) == (order == "written")
    else:
        steers = tmp_path / "native-steers.jsonl"
        assert len(steers.read_text().splitlines() if steers.exists() else []) == int(order == "written")
        assert [i["state"] for i in saved["native_inputs"]] == (
            ["accepted"] if order == "written" else ["rejected", "accepted"])


@pytest.mark.parametrize("change", ["equivalent", "capture", "cancel-commit", "rename"])
async def test_selection_tracks_commit_during_assembly_and_after_capture(native_runtime, tmp_path, monkeypatch, change):
    manager, db, session, mode, _, _ = native_runtime
    await install(db, session)
    await db.update_agent(session.agent_id, mcp_servers=["ask", "bg"])
    if change == "capture":
        resolve = manager._resolve_credential

        async def after_capture(*args):
            await db.update_agent(session.agent_id, mcp_servers=["bg"])
            await db.update_agent(session.agent_id, mcp_servers=["ask", "bg"])
            return await resolve(*args)

        monkeypatch.setattr(manager, "_resolve_credential", after_capture)
    await active_root(native_runtime, tmp_path)
    if change == "equivalent":
        def refuse():
            raise ValueError("rolled back")

        with pytest.raises(ValueError, match="rolled back"):
            await db.update_agent(session.agent_id, mcp_servers=[], verify_configuration=ConfigurationGuard(refuse))
        await db.update_agent(session.agent_id, mcp_servers=["bg", "ask", "bg"])
        await db.replace_agent_connectors(session.agent_id, ["github1"], session.user_id)
        await db.update_connector_installation("github1", secret_encrypted="updated", scopes=["read"])
        await db.save_connector_installation(installation_id="other", user_id=session.user_id,
            kind="github", label="other", auth_type="oauth", secret_encrypted="fixture", created_at="2026-01-02",
            external_account_id="456", scopes=["read"])
        await db.update_connector_installation("other", label="unrelated")
        await db.delete_connector_installation("other")
    elif change == "rename":
        await db.update_connector_installation("github1", label="Renamed")
        grant, = db.tool_grants
        assert grant.permits("github", "github1", "probe")
    elif change == "cancel-commit":
        committed, release = asyncio.Event(), asyncio.Event()
        commit = db.conn.commit

        async def hold():
            await commit()
            if db._write_owner is update:
                committed.set()
                await release.wait()

        monkeypatch.setattr(db.conn, "commit", hold)
        update = asyncio.create_task(db.update_agent(session.agent_id, mcp_servers=[]))
        try:
            await asyncio.wait_for(committed.wait(), 3)
            update.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await update
        await db.update_agent(session.agent_id, mcp_servers=["ask", "bg"])
    try:
        item = await manager.start_message(session.id, "Monitor the original Run", steerable=True)
        assert item.disposition == ("steered" if change == "equivalent" else "accepted")
        if change == "equivalent":
            async with asyncio.timeout(3):
                while (await db.get_submission_for_request(session.id, item.request_id))["delivery_state"] != "confirmed":
                    await asyncio.sleep(.005)
    finally:
        mode[0] = "normal"
        (tmp_path / "native-finish").touch()
    assert (await asyncio.wait_for(item.wait(), 4)).outcome.status == "success"


@pytest.mark.parametrize("end_first", [False, True])
async def test_claude_requeues_across_carrier_end_and_reuses_successor_directory(
    claude_runtime, tmp_path, monkeypatch, end_first,
):
    manager, db, session, _, _ = claude_runtime
    await install(db, session)
    plan = tmp_path / "claude-plan.json"
    plan.write_text(json.dumps({"hold": True}))
    root = await manager.start_message(session.id, "A")
    first, = await inputs(tmp_path, 1)
    await until(lambda: session._steer_open)
    execution = manager._session_owners[id(session)].runtime.current
    delivery = db.set_steer_delivery
    waiting, release = asyncio.Event(), asyncio.Event()

    async def hold(*args, confirmed):
        result = await delivery(*args, confirmed=confirmed)
        if not confirmed and not waiting.is_set():
            waiting.set()
            await release.wait()
        return result

    def finish(frame):
        inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success", "is_error": False,
                          "result": "Done", "user_message_uuid": frame["input"]["uuid"]})

    monkeypatch.setattr(db, "set_steer_delivery", hold)
    correction = await manager.start_message(session.id, "B", steerable=True)
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        await db.set_owned_agent_connector(session.agent_id, "github1", False, session.user_id)
        plan.unlink()
        if end_first:
            finish(first)
            await until(lambda: execution.stream_ended)
    finally:
        release.set()
    if not end_first:
        await until(lambda: bool(session._pending_queue))
        finish(first)
    assert (await asyncio.wait_for(root.wait(), 4)).outcome.status == "success"
    result = await asyncio.wait_for(correction.wait(), 4)
    assert result.request_id == correction.request_id and result.state == "completed"
    await wait_dispatch_idle(manager, session.id)
    plan.write_text(json.dumps({"hold": True}))
    third = await manager.start_message(session.id, "C")
    _, second, current = await inputs(tmp_path, 3)
    assert first["pid"] != second["pid"] == current["pid"]
    await until(lambda: session._steer_open)
    try:
        last = await manager.start_message(session.id, "D", steerable=True)
        assert last.disposition == "steered"
        await until(lambda: bool(session._pending_queue) or last.request_id in manager._session_owners[
            id(session)].runtime.current.inline_dispatch_states)
        assert not session._pending_queue
        assert (await inputs(tmp_path, 4))[-1]["pid"] == current["pid"]
    finally:
        plan.unlink()
        finish(current)
    assert (await asyncio.wait_for(last.wait(), 4)).request_id == third.request_id
    assert [m["content"] for m in await db.load_messages(session.id) if m["role"] == "user"] == ["A", "B", "C", "D"]


async def test_claude_stop_after_intent_pauses_original_without_replaying_frame(claude_runtime, tmp_path, monkeypatch):
    manager, db, session, _, _ = claude_runtime
    plan = tmp_path / "claude-plan.json"
    plan.write_text(json.dumps({"hold": True}))
    root = await manager.start_message(session.id, "A")
    first, = await inputs(tmp_path, 1)
    await until(lambda: session._steer_open)
    delivery = db.set_steer_delivery
    waiting = asyncio.Event()

    async def hold(*args, confirmed):
        result = await delivery(*args, confirmed=confirmed)
        if not confirmed:
            waiting.set()
            await asyncio.Future()
        return result

    monkeypatch.setattr(db, "set_steer_delivery", hold)
    correction = await manager.start_message(session.id, "B", steerable=True)
    await asyncio.wait_for(waiting.wait(), 3)
    await manager.interrupt(session.id)
    assert (await asyncio.wait_for(root.wait(), 4)).outcome.status == "interrupted"
    snapshot = manager.dispatch_snapshot(session.id)
    assert snapshot["paused"] and [i["request_id"] for i in snapshot["items"]] == [correction.request_id]
    assert await inputs(tmp_path, 1) == [first]
    assert correction.completion is None
    plan.unlink()
    await manager.resume_dispatch(session.id)
    result = await asyncio.wait_for(correction.wait(), 4)
    assert result.request_id == correction.request_id and result.outcome.status == "success"
    assert [item["input"]["message"]["content"] for item in await inputs(tmp_path, 2)] == ["A", "B"]
    assert [m["content"] for m in await db.load_messages(session.id) if m["role"] == "user"] == ["A", "B"]


async def test_replacing_or_retiring_the_writer_closes_original_authority(native_runtime, tmp_path):
    manager, db, session, *_ = native_runtime
    await active_root(native_runtime, tmp_path)
    backend = session._run.backend
    grant, = db.tool_grants
    assert backend.can_steer and grant.permits("bg", None, "probe")
    replacement = Database(str(tmp_path / "replacement.db"))
    await replacement.initialize()
    try:
        manager.db = replacement
        assert not backend.can_steer
        assert not grant.permits("bg", None, "probe")
    finally:
        manager.db = db
        await replacement.close()
        (tmp_path / "native-finish").touch()
    await wait_dispatch_idle(manager, session.id)
    await db.close()
    assert grant.revoked and not grant.permits("bg", None, "probe")


async def test_codex_directory_replaced_between_intent_and_frame(native_runtime, tmp_path, monkeypatch):
    manager, db, original, mode, starts, _ = native_runtime
    directory = tmp_path / "original"
    directory.mkdir()
    session = await manager.create_session(original.agent_id, "Directory", str(directory), backend="codex")
    await active_root(native_runtime._replace(session=session), tmp_path)
    record = db.record_native_input

    async def replace_after_intent(sid, rid, evidence, **kwargs):
        await record(sid, rid, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.is_send_marker:
            directory.rename(tmp_path / "retired")
            directory.mkdir()

    monkeypatch.setattr(db, "record_native_input", replace_after_intent)
    try:
        correction = await manager.start_message(session.id, "B", steerable=True)
        assert correction.disposition == "steered"
        await until(lambda: any(item.request_id == correction.request_id for item in session._pending_queue))
    finally:
        mode[0] = "normal"
        (tmp_path / "native-finish").touch()
    result = await asyncio.wait_for(correction.wait(), 4)
    assert result.request_id == correction.request_id
    assert (result.outcome.status, result.outcome.code) == ("failed", "working_directory_changed")
    assert len(starts) == 1 and not (tmp_path / "native-steers.jsonl").exists()


@pytest.mark.parametrize("during_preparation", [False, True])
async def test_claude_agent_assembly_change_during_silent_turn(claude_runtime, tmp_path, monkeypatch, during_preparation):
    from server.agent_manager import AgentManager
    from server.routers import agents
    from tests.session_api import session_client, session_socket_events

    manager, db, session, starts, _ = claude_runtime
    deps.set_user_manager(UserManager(db))
    monkeypatch.setattr(agents, "_manager", AgentManager(db))
    plan = tmp_path / "claude-plan.json"
    plan.write_text(json.dumps({"hold": True}))
    path = f"/api/sessions/{session.id}"
    agent_path = f"/api/agents/{session.agent_id}"
    captured, resume = asyncio.Event(), asyncio.Event()
    resolve = manager._resolve_credential

    async def after_capture(*args):
        captured.set()
        await resume.wait()
        return await resolve(*args)

    async def steer_ready():
        return manager.dispatch_snapshot(session.id)["input_action"] == "steer"

    if during_preparation:
        monkeypatch.setattr(manager, "_resolve_credential", after_capture)
    async with (
        session_client(manager, session, extra_routers=(agents.router,)) as http,
        session_socket_events(manager, session) as (send, receive),
    ):
        root = await manager.start_message(session.id, "A")
        try:
            if during_preparation:
                await asyncio.wait_for(captured.wait(), 3)
            else:
                await wait_until(steer_ready)
            assert (await http.patch(agent_path, json={"name": "Renamed"})).status_code == 200
            before = (await http.get(path)).json()
            assert before["input_action"] == ("preparing" if during_preparation else "steer")
            helper = {"name": "reviewer", "description": "Review changes", "prompt": "Check quality"}
            updated = await http.patch(agent_path, json={"subagents": [helper]})
            assert updated.status_code == 200, updated.text
            resume.set()
            await inputs(tmp_path, 1)
            projections = {}
            async with asyncio.timeout(3):
                while len(projections) != 2:
                    frame = await receive()
                    if frame.get("session_id") == session.id and frame["type"] in {"status", "dispatch_state"}:
                        view = frame.get("dispatch_state", frame)
                        if view.get("input_action") == "configuration_changed":
                            projections[frame["type"]] = view
            detail = (await http.get(path)).json()
            assert detail["dispatch_state"] == projections["dispatch_state"]
            assert detail["input_action"] == projections["status"]["input_action"]
            assert not detail["can_steer"] and not projections["status"]["can_steer"]
            assert detail["dispatch_state"]["revision"] == projections["status"]["revision"] > before["dispatch_state"]["revision"]
            await send({"type": "send_message", "session_id": session.id, "client_request_id": "addition",
                        "content": "B", "expected_backend": session.backend})
            async with asyncio.timeout(3):
                while (reply := await receive())["type"] != "submission":
                    pass
            assert reply["disposition"] == "accepted"
            assert len(await inputs(tmp_path, 1)) == 1
        finally:
            resume.set()
            plan.unlink()
            first = (await inputs(tmp_path, 1))[0]
            inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success", "is_error": False,
                              "result": "Done", "user_message_uuid": first["input"]["uuid"]})
            await asyncio.wait_for(root.wait(), 4)
            await wait_dispatch_idle(manager, session.id)
        original, successor = await inputs(tmp_path, 2)
        assert original["pid"] != successor["pid"]
        assert starts[-1].subagents[0]["name"] == "reviewer"


async def test_idle_claude_retirement_queues_until_the_old_process_exits(claude_runtime, monkeypatch):
    from server.harness import HarnessRun

    manager, _, session, _, _ = claude_runtime
    root = await manager.start_message(session.id, "Warm")
    assert (await root.wait()).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    backend = session._run.backend
    assert backend is not None
    stop = HarnessRun.stop
    release = asyncio.Event()

    async def hold(run):
        if run is backend:
            await release.wait()
        await stop(run)

    monkeypatch.setattr(HarnessRun, "stop", hold)
    retirement = await manager._retire_backend(session, backend)
    try:
        await until(lambda: manager.dispatch_snapshot(session.id)["input_action"] == "retiring")
        queued = await manager.start_message(session.id, "Next", steerable=True)
        assert queued.disposition == "accepted"
        assert manager.dispatch_snapshot(session.id)["items"][0]["request_id"] == queued.request_id
    finally:
        release.set()
    await retirement
    assert (await queued.wait()).outcome.status == "success"
    await until(lambda: manager.dispatch_snapshot(session.id)["input_action"] == "send")


async def test_claude_native_end_closes_input_before_owner_result(claude_runtime, tmp_path, monkeypatch):
    from server.harness import HarnessRun

    manager, _, session, _, _ = claude_runtime
    plan = tmp_path / "claude-plan.json"
    plan.write_text(json.dumps({"hold": True}))
    root = await manager.start_message(session.id, "A")
    first, = await inputs(tmp_path, 1)
    await until(lambda: manager.dispatch_snapshot(session.id)["input_action"] == "steer")
    backend = session._run.backend
    publishing, release = asyncio.Event(), asyncio.Event()
    emit = HarnessRun.emit_event

    async def hold(run, event):
        if run is backend and event.type == "result":
            publishing.set()
            await release.wait()
        await emit(run, event)

    monkeypatch.setattr(HarnessRun, "emit_event", hold)
    plan.unlink()
    inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success", "is_error": False,
                      "result": "Done", "user_message_uuid": first["input"]["uuid"]})
    try:
        await asyncio.wait_for(publishing.wait(), 3)
        await until(lambda: manager.dispatch_snapshot(session.id)["input_action"] == "no_target")
        correction = await manager.start_message(session.id, "B", steerable=True)
        assert correction.disposition == "accepted"
        assert await inputs(tmp_path, 1) == [first]
    finally:
        release.set()
    assert (await root.wait()).outcome.status == "success"
    assert (await correction.wait()).outcome.status == "success"
    assert len(await inputs(tmp_path, 2)) == 2


async def test_held_claude_keeps_model_override_but_loses_steering_on_policy_change(claude_runtime, tmp_path):
    manager, db, session, starts, _ = claude_runtime
    await manager.update_session_configuration(session.id, {"model": "sonnet", "expected_backend": session.backend,
        "expected_configuration_version": session.configuration_version}, session.user_id)
    first = await manager.start_message(session.id, "Warm")
    assert (await first.wait()).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    plan = tmp_path / "claude-plan.json"
    plan.write_text(json.dumps({"hold": True}))
    held = await manager.start_message(session.id, "A")
    warm, active = await inputs(tmp_path, 2)
    assert warm["pid"] == active["pid"] and starts[0].model == "sonnet"
    await until(lambda: session._steer_open)
    await db.update_agent(session.agent_id, tool_deny="mcp__bg__run")
    await db.update_agent(session.agent_id, tool_deny="")
    correction = await manager.start_message(session.id, "B", steerable=True)
    assert correction.disposition == "accepted"
    plan.unlink()
    inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success", "is_error": False,
                      "result": "Done", "user_message_uuid": active["input"]["uuid"]})
    assert (await held.wait()).outcome.status == "success"
    result = await asyncio.wait_for(correction.wait(), 4)
    assert result.request_id == correction.request_id and result.outcome.status == "success"
    assert (await inputs(tmp_path, 3))[-1]["pid"] != active["pid"]


async def test_claude_owner_cancelled_after_unsent_requeue_commit(claude_runtime, tmp_path, monkeypatch):
    manager, db, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    await manager.start_message(session.id, "A")
    first, = await inputs(tmp_path, 1)
    await until(lambda: session._steer_open)
    owner = manager._session_owners[id(session)]
    delivery = db.set_steer_delivery
    requeue = db.requeue_unaccepted_input
    committed = asyncio.Event()

    async def revoke_after_intent(*args, confirmed):
        result = await delivery(*args, confirmed=confirmed)
        if not confirmed:
            await db.update_agent(session.agent_id, mcp_servers=[])
        return result

    async def hold_requeue(*args, **kwargs):
        assert await requeue(*args, **kwargs)
        committed.set()
        await asyncio.Future()

    monkeypatch.setattr(db, "set_steer_delivery", revoke_after_intent)
    monkeypatch.setattr(db, "requeue_unaccepted_input", hold_requeue)
    correction = await manager.start_message(session.id, "B", steerable=True, client_request_id="correct")
    await asyncio.wait_for(committed.wait(), 3)
    owner.task.cancel()
    await asyncio.gather(owner.task, return_exceptions=True)
    await until(lambda: owner.state_cleanup is not None)
    await asyncio.wait_for(asyncio.shield(owner.state_cleanup), 5)
    saved = await db.get_client_submission(session.id, "correct")
    assert (saved["execution_state"], saved["execution_owner"], saved["delivery_state"]) == ("pending", None, "none")
    snapshot = manager.dispatch_snapshot(session.id)
    assert snapshot["paused"] and [i["request_id"] for i in snapshot["items"]] == [correction.request_id]
    assert await inputs(tmp_path, 1) == [first]
    assert [m["content"] for m in await db.load_messages(session.id) if m["role"] == "user"] == ["A", "B"]


@pytest.mark.parametrize("takeover", [False, True])
async def test_claude_disabled_after_intent_withdraws_without_retry(claude_runtime, tmp_path, monkeypatch, takeover):
    manager, db, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    root = await manager.start_message(session.id, "A")
    first, = await inputs(tmp_path, 1)
    await until(lambda: session._steer_open)
    delivery = db.set_steer_delivery

    async def disable(*args, confirmed):
        result = await delivery(*args, confirmed=confirmed)
        if not confirmed:
            await db.set_user_disabled(session.user_id, at="2026-12-01")
        return result

    monkeypatch.setattr(db, "set_steer_delivery", disable)
    owner = manager._session_owners[id(session)]
    committed = asyncio.Event()
    withdraw = db.withdraw_unsent_steer

    async def lose_return(*args, **kwargs):
        value = await withdraw(*args, **kwargs)
        if asyncio.current_task() is owner.task:
            committed.set()
            await asyncio.Future()
        return value

    if takeover:
        monkeypatch.setattr(db, "withdraw_unsent_steer", lose_return)
    try:
        correction = await manager.start_message(session.id, "B", steerable=True, client_request_id="disabled")
        if takeover:
            await asyncio.wait_for(committed.wait(), 3)
            owner.task.cancel()
            await until(lambda: owner.state_cleanup is not None)
            await asyncio.wait_for(asyncio.shield(owner.state_cleanup), 5)
        result = await asyncio.wait_for(correction.wait(), 3)
        assert result.state == "withdrawn"
        assert result.reason == "account_unavailable"
        saved = await db.get_client_submission(session.id, "disabled")
        assert saved["delivery_state"] == "none" and saved["reason_code"] == result.reason
        snapshot = manager.dispatch_snapshot(session.id)
        assert snapshot["items"] == []
        assert not takeover or snapshot["paused"]
        assert await inputs(tmp_path, 1) == [first]
    finally:
        inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success", "is_error": False,
                          "result": "Done", "user_message_uuid": first["input"]["uuid"]})
        await asyncio.wait_for(root.wait(), 5)


async def test_codex_github_write_receipt_after_slow_rotation(native_runtime, tmp_path, monkeypatch):
    _, db, session, _, starts, _ = native_runtime
    owner = session.user_id
    deps.set_user_manager(UserManager(db))
    manager = ConnectorManager(db)
    await manager.set_client_creds("github", "client", "secret")
    monkeypatch.setattr(connectors, "_manager", manager)
    monkeypatch.delenv("OCTOPUS_API_BASE", raising=False)
    send = httpx.AsyncHTTPTransport.handle_async_request
    get_token = manager.get_access_token
    posts = []
    url = "https://github.com/org/project/issues/7"
    # Scale the native deadline and elapsed phases together. Each phase
    # fits its own budget, but 34s for the token plus 28s exceeds 60s.
    scale = 0.02

    async def queued_token(*args, **kwargs):
        await asyncio.sleep(20 * scale)
        return await get_token(*args, **kwargs)

    async def upstream(transport, request):
        if request.url.host == "127.0.0.1":
            return await send(transport, request)
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 42, "login": "octo"})
        assert request.method == "POST"
        posts.append(request.url.path)
        if request.url.path == "/login/oauth/access_token":
            await asyncio.sleep(14 * scale)
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "next",
                                             "expires_in": 3600, "refresh_token_expires_in": 15897600})
        assert request.headers["Authorization"] == "Bearer new"
        await asyncio.sleep(28 * scale)
        return httpx.Response(201, json={"number": 7, "html_url": url})

    monkeypatch.setattr(manager, "get_access_token", queued_token)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    tokens = OAuthTokenSet("old", "single-use", time.time() + 15, scopes=["repo"])
    row = await manager.complete_install(kind="github", user_id=owner, token_set=tokens)
    await manager.set_agent_connector(session.agent_id, row["id"], True, owner)
    api = await start_callback_api(connectors.router, readiness_token=mint("ready", user_id=owner))
    monkeypatch.setattr(settings, "port", api.port)
    try:
        await active_root(native_runtime, tmp_path)
        entry, = [e for e in starts[0].mcp_servers if e.installation_id == row["id"]]
        argv, _ = codex_argv(starts[0])
        prefix = f"mcp_servers.{entry.key}.tool_timeout_sec="
        deadline = next((int(arg.removeprefix(prefix)) for arg in argv if arg.startswith(prefix)), 60)
        async with client(entry) as tools:
            result = await tools.call_tool("create_issue", {"repo": "org/project", "title": "test"},
                                           read_timeout_seconds=timedelta(seconds=deadline * scale))
        assert not result.isError
        assert json.loads(result.content[0].text) == {"created": True, "number": 7, "url": url}
        assert posts == ["/login/oauth/access_token", "/repos/org/project/issues"]
        assert deadline == 150  # both callbacks, resource budget and receipt delivery
    finally:
        (tmp_path / "native-finish").touch()
        await api.stop()


@pytest.mark.parametrize("change", ["equivalent", "omitted", "rename", "reduced", "empty", "offline"])
async def test_github_rotation_on_original_run(native_runtime, tmp_path, monkeypatch, change):
    from server.crypto import decrypt

    manager, db, session, mode, _, _ = native_runtime
    owner = session.user_id
    connectors_manager = ConnectorManager(db)
    await connectors_manager.set_client_creds("github", "client", "secret")
    name = "original"
    resources = []

    async def provider(request):
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 42, "login": name})
        assert request.url.path == "/login/oauth/access_token"
        resources.append(request.url.path)
        body = {"access_token": "new", "refresh_token": "next", "expires_in": 3600,
                "refresh_token_expires_in": 15897600}
        if change != "omitted":
            body["scope"] = {"empty": "", "offline": "offline_access", "reduced": "repo"}.get(
                change, " read:org,repo  repo ")
        return httpx.Response(200, json=body)

    actual = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: actual(**kw, transport=httpx.MockTransport(provider)))
    legacy = OAuthTokenSet("old", "single-use", time.time() + 15, scopes=["repo", " read:org offline_access", "repo"])
    row = await connectors_manager.complete_install(kind="github", user_id=owner, token_set=legacy)
    iid = row["id"]
    await connectors_manager.set_agent_connector(session.agent_id, iid, True, owner)
    await active_root(native_runtime, tmp_path)
    try:
        token = await connectors_manager.get_access_token(iid, owner)
        assert token["access_token"] == "new" and len(resources) == 1
        if change == "rename":
            name = "renamed"
            same = OAuthTokenSet("again", "last", time.time() + 3600, scopes=["repo", "read:org"])
            assert (await connectors_manager.complete_install(kind="github", user_id=owner, token_set=same))["id"] == iid
        expected = {"empty": [], "offline": [], "reduced": ["repo"]}.get(change, ["read:org", "repo"])
        record = await db.get_connector_installation(iid)
        key = await UserManager(db).data_key_for(owner)
        secret = json.loads(decrypt(await db.get_connector_secret(iid), key))
        assert sorted(record["scopes"]) == sorted(secret["scopes"]) == expected
        grant, = db.tool_grants
        assert await db.permits_tool(grant, "github", iid, "list_repos") == (change in {"equivalent", "omitted", "rename"})
        item = await manager.start_message(session.id, "Continue", steerable=True)
        assert item.disposition == ("steered" if change in {"equivalent", "omitted"} else "accepted")
        if item.disposition == "steered":
            async with asyncio.timeout(3):
                while (await db.get_submission_for_request(session.id, item.request_id))["delivery_state"] != "confirmed":
                    await asyncio.sleep(.005)
    finally:
        mode[0] = "normal"
        (tmp_path / "native-finish").touch()
    assert (await asyncio.wait_for(item.wait(), 5)).outcome.status == "success"
