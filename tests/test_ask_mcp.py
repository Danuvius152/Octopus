"""Public ask behavior through mounted MCP and the original REST question."""

from __future__ import annotations

import asyncio
import sys
import time
from contextlib import asynccontextmanager

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from server import process_groups
from server.config import settings
from server.deps import get_session_manager
from server.harness import Harness, RunConfig, get_harness
from server.harness import run as run_module
from server.harness.antigravity_mcp import AntigravityAskSettings
from server.harness.events import HarnessDeadlineExceeded, HarnessPreparationError
from server.harness.profile import McpServerEntry
from server.mcp_identity import mint
from server.process_groups import group_has_live_members_after_kill
from server.routers.questions import router
from tests.callback_api import start_callback_api
from tests.harness_profiles import process_profile
from tests.test_question_run_scope import begin_run
from tests.test_question_run_scope import question_runtime as question_runtime


@pytest.fixture
async def served_ask(question_runtime, monkeypatch):
    manager, session, client, _events, _starts = question_runtime
    token, _scope = await begin_run(question_runtime)
    api = await start_callback_api(router, overrides={get_session_manager: lambda: manager},
                                   readiness_token=mint("callback-api-readiness", user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    try:
        @asynccontextmanager
        async def connect():
            async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10) as transport, streamable_http_client(
                f"http://127.0.0.1:{api.port}/mcp/ask/mcp", http_client=transport,
            ) as (read, write, _):
                async with ClientSession(read, write) as mcp:
                    await mcp.initialize()
                    try:
                        yield mcp, manager, session, client
                    finally:
                        for pending in manager.get_pending_questions(session.id):
                            await manager.close_pending_question(session.id, pending.question_id)
        yield connect
    finally:
        await api.stop()


async def pending_question(manager, session):
    async with asyncio.timeout(3):
        while not (pending := manager.get_pending_questions(session.id)):
            await asyncio.sleep(.01)
    question, = pending
    return question


async def test_poll_window_expiry_keeps_the_original_question_until_its_answer(served_ask, monkeypatch):
    from server.mcp_servers import ask

    async with served_ask() as (mcp, manager, session, client):
        monkeypatch.setattr(ask, "_PER_POLL_TIMEOUT", 1)
        wait_for_result = manager.wait_for_question_result
        get = httpx.AsyncClient.get
        expired = []
        two_expirations = asyncio.Event()

        async def short_wait(session_id, question_id, timeout):
            return await wait_for_result(session_id, question_id, min(timeout, 0.05))

        async def observe_poll(self, url, **kwargs):
            response = await get(self, url, **kwargs)
            if str(url).endswith("/answer") and response.status_code == 408:
                expired.append(str(url).split("/")[-2])
                if len(expired) == 2:
                    two_expirations.set()
            return response

        monkeypatch.setattr(manager, "wait_for_question_result", short_wait)
        monkeypatch.setattr(httpx.AsyncClient, "get", observe_poll)
        calling = asyncio.create_task(mcp.call_tool("user", {"questions": [{"question": "How should we proceed?"}]}))
        original = await pending_question(manager, session)
        assert original.deadline is None  # Config 0, rather than an MCP-local 30-minute budget.
        await asyncio.wait_for(two_expirations.wait(), 3)
        assert expired[:2] == [original.question_id, original.question_id]
        assert manager.get_pending_questions(session.id) == (original,) and not calling.done()
        response = await client.post(f"/api/sessions/{session.id}/questions/{original.question_id}/answer",
                                     json={"answers": [{"text": "Use the existing framework"}]})
        assert response.status_code == 200
        result = await calling
        assert "Use the existing framework" in result.content[0].text and not result.isError
        structured = await client.get(f"/api/sessions/{session.id}/questions/{original.question_id}/answer?structured=true")
        assert structured.json()["resolution"]["disposition"] == "answered"


@pytest.mark.parametrize("failure", ["transport", "server"])
async def test_repeated_communication_failure_closes_once_without_assuming_an_answer(served_ask, monkeypatch, failure):
    async with served_ask() as (mcp, manager, session, client):
        get = httpx.AsyncClient.get
        attempts = []
        async def fail_poll(self, url, **kwargs):
            if str(url).startswith("http://127.0.0.1:") and str(url).endswith("/answer"):
                attempts.append(url)
                if failure == "transport":
                    raise httpx.ConnectError("connection refused")
                return httpx.Response(503)
            return await get(self, url, **kwargs)
        monkeypatch.setattr(httpx.AsyncClient, "get", fail_poll)
        result = await mcp.call_tool("user", {"questions": [{"question": "Approve the action?"}]})
        assert len(attempts) == 3
        answer = result.content[0].text
        assert result.isError
        assert "Error: communication" in answer and "autonomously" not in answer.lower()
        assert manager.get_pending_questions(session.id) == ()
        history = await manager.db.load_messages(session.id)
        closed, = [message for message in history if message["type"] == "question_closed"]
        assert closed["tool_input"]["reason"] == "communication_failure"
        reread = await client.get(f"/api/sessions/{session.id}/questions/{closed['tool_use_id']}/answer?structured=true")
        assert reread.status_code == 200 and reread.json()["resolution"]["disposition"] == "closed"
        assert reread.json()["resolution"]["answers"] is None
        unknown = await client.get(f"/api/sessions/{session.id}/questions/unknown/answer?structured=true")
        assert unknown.status_code == 404


@pytest.mark.parametrize("response", [
    httpx.Response(404, text="unknown question"), httpx.Response(401, text="invalid authority"),
    httpx.Response(200, text="malformed JSON"), httpx.Response(200, json={"answer": "Unverified answer"}),
])
async def test_unknown_authority_and_invalid_responses_remain_tool_errors(served_ask, monkeypatch, response):
    async with served_ask() as (mcp, manager, session, client):
        get = httpx.AsyncClient.get
        async def bad_poll(self, url, **kwargs):
            if str(url).startswith("http://127.0.0.1:") and str(url).endswith("/answer"):
                return response
            return await get(self, url, **kwargs)
        monkeypatch.setattr(httpx.AsyncClient, "get", bad_poll)
        result = await mcp.call_tool("user", {"questions": [{"question": "Approval?"}]})
        assert result.isError and "Error" in result.content[0].text
        assert not manager.get_pending_questions(session.id)


@pytest.mark.parametrize("ending", ["stop", "deadline", "authorization", "late_retirement"])
async def test_native_settings_preparation_does_not_block_other_sessions(served_ask, tmp_path, monkeypatch, ending):
    async with served_ask() as (mcp, manager, session, client):
        asking = asyncio.create_task(mcp.call_tool("user", {"questions": [{"question": "Still available?"}]}))
        question = await pending_question(manager, session)
        home = tmp_path / "home"
        (home / ".gemini" / "config").mkdir(parents=True)
        (home / ".gemini/config/.migrated").touch()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
        settings = AntigravityAskSettings(sys.executable, McpServerEntry("ask", url="http://127.0.0.1/mcp/ask/mcp"), 300)
        profile = process_profile(get_harness("codex").profile, build_turn_argv=lambda ctx: (
            [sys.executable, "-c", "raise AssertionError('CLI must remain unstarted')"],
            {"cwd": ctx.working_dir, "private_settings": settings},
        ))
        authorized = True

        async def authorize():
            if not authorized:
                raise PermissionError("Original launch authorization was revoked")

        harness = Harness(profile)
        run = harness.create_run(RunConfig(authorize_spawn=authorize))
        scanner_started = asyncio.get_running_loop().create_future()
        release_retirement = asyncio.Event()
        draining = process_groups.drain_process_pipes

        async def delay_drain(process):
            if process is await scanner_started:
                await release_retirement.wait()
            await draining(process)

        if ending == "late_retirement":
            monkeypatch.setattr(process_groups, "drain_process_pipes", delay_drain)
            monkeypatch.setattr(run_module, "BACKEND_RETIRE_TIMEOUT", 2.6)
        release = tmp_path / "release"
        spawn = asyncio.create_subprocess_exec
        scanner = (
            "import pathlib, runpy, sys, time\n"
            "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(.01)\n"
            "sys.argv[:] = [sys.argv[2]]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n"
        )

        async def hold_scanner(*args, **kwargs):
            assert str(args[-1]).endswith("/_agy_mcp_config.py"), args
            process = await spawn(sys.executable, "-I", "-c", scanner, str(release), args[-1], **kwargs)
            scanner_started.set_result(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", hold_scanner)
        if ending == "deadline":
            run.bind_turn_deadline(time.monotonic() + 2)
        starting = asyncio.create_task(run.start("Wait for mounted settings", str(tmp_path)))
        try:
            process = await asyncio.wait_for(scanner_started, 1.5)
            reply = await client.post(f"/api/sessions/{session.id}/questions/{question.question_id}/answer",
                                      json={"answers": [{"text": "Separate session answered"}]})
            assert reply.status_code == 200
            result = await asyncio.wait_for(asking, 1)
            assert not result.isError and "Separate session answered" in result.content[0].text
            assert process.returncode is None and not settings.materialized
            if ending == "stop":
                assert await manager.interrupt(session.id)
                await manager.await_session_execution(session.id, timeout=2)
                assert process.returncode is None
                await asyncio.wait_for(run.stop(), 3)
                with pytest.raises(asyncio.CancelledError):
                    await starting
            elif ending == "deadline":
                with pytest.raises(HarnessDeadlineExceeded):
                    await asyncio.wait_for(starting, 3)
            elif ending == "late_retirement":
                async with asyncio.timeout(3):
                    with pytest.raises(RuntimeError, match="retirement remains unconfirmed"):
                        await run.stop()
                assert run.retirement_state == "failed"
                assert harness.drain_blockers()
                assert not settings.materialized
                release_retirement.set()
                await harness.shutdown(timeout=2)
                assert not harness.drain_blockers()
                assert process.returncode is not None and not group_has_live_members_after_kill(process.pid)
                return
            else:
                authorized = False
                release.touch()
                with pytest.raises(PermissionError, match="authorization was revoked"):
                    await asyncio.wait_for(starting, 3)
            await asyncio.wait_for(run.stop(), 3)
            assert run.retirement_state == "proven" and not settings.materialized
            assert process.returncode is not None and not group_has_live_members_after_kill(process.pid)
        finally:
            release_retirement.set()
            release.touch()
            await asyncio.gather(run.stop(), starting, return_exceptions=True)
            if not asking.done():
                asking.cancel()
                await asyncio.gather(asking, return_exceptions=True)


@pytest.mark.parametrize("change", [
    "config", "state_link", "mount_missing", "none", "migration_missing", "migration_lost", "migration_missing_in_mount",
])
async def test_native_settings_rechecked_before_mount(tmp_path, monkeypatch, change, _hermetic_execution_boundary):
    home = tmp_path / "home"
    config = home / ".gemini" / "config"
    config.mkdir(parents=True)
    migrated = config / ".migrated"
    if change != "migration_missing":
        migrated.touch()
    source = config / "mcp_config.json"
    source.write_text('{"mcpServers": {}}')
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    entered = tmp_path / "mount-started"
    wrapper = tmp_path / "bwrap"
    wrapper.write_text(f"""#!{sys.executable}
import os
import signal
import sys
from pathlib import Path

Path({str(entered)!r}).touch()
change = {change!r}
if change in {{"none", "state_link"}}:
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
    os.write(1, b"mounted\\n")
else:
    # Expose the verified executable at its original path without mounting
    # the config overlay. Moving the snapshot itself would change its ctime.
    bind = sys.argv.index("--ro-bind")
    snapshot, executable = map(Path, sys.argv[bind + 1:bind + 3])
    assert executable.name == snapshot.name
    executable.parent.rename(executable.parent.with_name("unmounted"))
    executable.parent.symlink_to(snapshot.parent, target_is_directory=True)
    command = sys.argv[sys.argv.index("--") + 1:]
    if change == "mount_missing":
        gemini = Path(command[command.index("--gemini-dir") + 1])
        (gemini / "config/.migrated").touch()
    os.execv(command[0], command)
""")
    wrapper.chmod(0o700)
    private = AntigravityAskSettings(str(wrapper), McpServerEntry("ask", url="http://127.0.0.1/mcp/ask/mcp"), 300)
    started = tmp_path / "command-started"
    command = tmp_path / "bin" / "agy-executable"
    command.parent.mkdir()
    command.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(started)!r}).touch()\n")
    command.chmod(0o700)
    _hermetic_execution_boundary.allow_fake_executable(command)
    profile = process_profile(
        get_harness("codex").profile,
        turn_binary=lambda: str(command),
        capture_execution_binding=get_harness("antigravity-cli").profile.capture_execution_binding,
        build_turn_argv=lambda ctx: ([str(command)], {"cwd": ctx.working_dir, "private_settings": private}),
    )

    async def authorize():
        if change == "config":
            source.write_text('{"mcpServers": {"new": {"command": "/usr/bin/false"}}}')
        elif change == "migration_lost":
            migrated.unlink()
        elif change == "state_link":
            state = home / ".gemini" / "antigravity-cli" / "mcp" / "ask"
            state.mkdir(parents=True)
            (state / "user.json").symlink_to(config / "user.json")

    run = Harness(profile).create_run(RunConfig(authorize_spawn=authorize))
    try:
        if change in {"none", "state_link"}:
            await run.start("Check settings at mount", str(work))
            async with asyncio.timeout(5):
                async for _ in run.stream():
                    pass
            assert entered.exists()
        elif change == "mount_missing":
            with pytest.raises(HarnessPreparationError, match="private MCP settings in the launch mount"):
                await run.start("Check settings at mount", str(work))
            assert entered.exists() and not started.exists()
        elif change.startswith("migration_"):
            with pytest.raises(HarnessPreparationError, match="Complete Antigravity's native configuration migration"):
                await run.start("Check settings at mount", str(work))
            attempted_mount = change == "migration_missing_in_mount"
            assert entered.exists() == attempted_mount
            assert migrated.exists() == attempted_mount
            assert not started.exists()
        else:
            with pytest.raises(HarnessPreparationError, match="Antigravity MCP settings changed before mount"):
                await run.start("Check settings at mount", str(work))
            assert not entered.exists()
    finally:
        await run.stop()
    assert run.retirement_state == "proven" and not private.materialized
