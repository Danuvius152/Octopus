"""AGY observation, negotiation and retirement on the default driver."""

import asyncio
import fcntl
import json
import os
import resource
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from scripts.pytest_capabilities import require
from server.harness import RunConfig, get_harness
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_execution import (
    AcpExecutionObservation,
    capture_execution_binding,
    process_matches,
)
from server.harness.antigravity_models import discovery_identity
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.events import HarnessDeadlineExceeded, HarnessPreparationError
from server.harness.run import HarnessRun
from tests.agy_acp_support import (
    BACKEND,
    _attempt_metrics,
    _complete,
    _conversation,
    _events,
    _send,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer

FOLLOWUP = "Negotiated follow-up"
TAIL = "Negotiated tail"


@pytest.mark.parametrize("closure", ["stop", "deadline"])
async def test_configuration_scan_checks_admission_before_reading(acp_peer, monkeypatch, closure):
    profile = get_harness(BACKEND).profile
    run = HarnessRun(profile, RunConfig(session_id="configuration", model="fixture", reasoning_effort="low", mcp_servers=[]))
    run.bind_tool_context("input", "attempt")
    reads = []

    async def close(item):
        if closure == "stop":
            run.close_admission(stopped=True)
        else:
            run.bind_turn_deadline(0.0)

    run.bind_input_recorder(close)
    monkeypatch.setattr(AcpExecutionObservation, "observe", lambda *a, **kw: reads.append(a))
    try:
        with pytest.raises(HarnessDeadlineExceeded if closure == "deadline" else asyncio.CancelledError):
            await run.start("Do not send", str(acp_peer))
    finally:
        await run.stop()
    assert not reads and run.spawned_at is None and not _wire(acp_peer)


def _hold_configuration_read(monkeypatch):
    loop = asyncio.get_running_loop()
    opened = loop.create_future()
    resume = threading.Event()
    observe = AcpExecutionObservation.observe

    def block(observer, *args, **kwargs):
        loop.call_soon_threadsafe(opened.set_result, (observer, threading.current_thread()))
        assert resume.wait(10)
        return observe(observer, *args, **kwargs)

    monkeypatch.setattr(AcpExecutionObservation, "observe", block)
    return opened, resume


async def test_stop_during_configuration_scan_keeps_the_original_receipt_pending(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, model="fixture", reasoning_effort="low", mcp_servers=[])
    managers = []
    async with boot(managers.append, mcp=False) as (client, _):
        sid = await _conversation(client, work, agent_id)
        manager, = managers
        discovery = _wire(work)
        opened, resume = _hold_configuration_read(monkeypatch)
        try:
            request = await manager.start_message(sid, "Do not send")
            observer, reader = await asyncio.wait_for(opened, 3)
            attempt, = request.execution.attempts
            assert await asyncio.wait_for(manager.interrupt(sid), 3)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(attempt.wait(), .1)
            assert attempt.state == "pending" and observer.fd >= 0 and reader.is_alive()
        finally:
            resume.set()
        assert await asyncio.wait_for(request.execution.wait_resources(), 3) == ("proven",)
        assert attempt.state == "proven" and observer.fd < 0 and not reader.is_alive()
        assert _wire(work) == discovery


async def test_delegation_revoked_during_configuration_scan_interrupts_before_cancel_commit(acp_installation, monkeypatch):
    from server.routers import bg_tasks, delegations

    boot, db, work, agent_id = acp_installation
    helper, = [agent for agent in await db.load_agents() if agent["name"] == "Fixture helper"]
    await db.update_agent(helper["id"], model="fixture", reasoning_effort="low", mcp_servers=[])
    managers, receipts = [], []
    async with boot(managers.append, mcp=False) as (client, _):
        parent = await _conversation(client, work, agent_id)
        manager, = managers
        await manager.interrupt(parent)  # Keep the automatic return queued.
        delegated = delegations.delegation_manager
        monkeypatch.setattr("server.delegations.bg_task_manager", bg_tasks.bg_task_manager)
        submit = manager.start_message
        save = db.compare_and_set_delegation_state
        writing, commit = asyncio.Event(), asyncio.Event()

        async def capture(*args, **kwargs):
            receipt = await submit(*args, **kwargs)
            if kwargs.get("source") == "delegation":
                receipts.append(receipt)
            return receipt

        async def hold_cancel(child, expected, snapshot, **kwargs):
            if json.loads(snapshot)["state"] == "cancelled":
                writing.set()
                await commit.wait()
            return await save(child, expected, snapshot, **kwargs)

        monkeypatch.setattr(manager, "start_message", capture)
        monkeypatch.setattr(db, "compare_and_set_delegation_state", hold_cancel)
        opened, resume = _hold_configuration_read(monkeypatch)
        cancelling = None
        try:
            child = await delegated.start_delegation(
                parent_session_id=parent, agent_name=helper["name"], request="Do not send",
            )
            await asyncio.wait_for(opened, 3)
            request, = receipts
            discovery = _wire(work)
            spawned = []
            spawn = asyncio.create_subprocess_exec

            async def capture_spawn(*args, **kwargs):
                spawned.append(args)
                return await spawn(*args, **kwargs)

            monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_spawn)
            cancelling = asyncio.create_task(delegated.cancel_delegation(child.delegation_id, work_id=child.work_id))
            await asyncio.wait_for(writing.wait(), 3)
            resume.set()
            result = await asyncio.wait_for(request.wait(), 3)
            assert result.outcome.status == "interrupted"
            assert await asyncio.wait_for(request.execution.wait_resources(), 3) == ("proven",)
            assert not spawned and _wire(work) == discovery
        finally:
            resume.set()
            commit.set()
            if cancelling is not None:
                await asyncio.wait_for(cancelling, 3)


async def _collect_configuration(read, release):
    try:
        return await asyncio.to_thread(read)
    finally:
        release()


async def test_inotify_accepts_high_mask_bit_and_reports_bad_path(tmp_path):
    import ctypes

    observer = AcpExecutionObservation(lambda: None, _collect_configuration)
    try:
        assert observer.add_watch.argtypes == [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        assert observer.add_watch.restype is ctypes.c_int
        with pytest.raises(FileNotFoundError):
            observer._watch_entries(tmp_path / "missing", set(), 0x100)
        observer._watch_entries(tmp_path, {b"new"}, 0x80000100)  # IN_ONESHOT | IN_CREATE
        (tmp_path / "new").touch()
        assert not observer.confirm()
    finally:
        observer.close()


@pytest.mark.parametrize("identity", ["match", "other-image", "other-uid"])
async def test_execution_observation_requires_actual_process_identity(tmp_path, monkeypatch, identity):
    cat = Path("/usr/bin/cat")
    process = await asyncio.create_subprocess_exec(
        str(cat), cwd=tmp_path, stdin=asyncio.subprocess.PIPE, start_new_session=True,
    )
    try:
        if identity == "other-uid":
            wrong = os.geteuid() + 1
            monkeypatch.setattr(os, "geteuid", lambda: wrong)
        executable = Path("/usr/bin/true") if identity == "other-image" else cat
        program = capture_execution_binding(str(tmp_path), str(executable)).executable
        assert process_matches(program, process.pid, process.pid, tmp_path, None) is (identity == "match")
    finally:
        await process.communicate(b"")


async def test_configuration_change_wakes_run_above_select_limit(tmp_path):
    require("high-fd")
    changed = asyncio.Event()
    observation = AcpExecutionObservation(changed.set, _collect_configuration)
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        if limits[0] != resource.RLIM_INFINITY and limits[0] < 1026:
            resource.setrlimit(resource.RLIMIT_NOFILE, (1026, limits[1]))
        fd = fcntl.fcntl(observation.fd, fcntl.F_DUPFD_CLOEXEC, 1024)
        os.close(observation.fd)
        observation.fd = fd
        await observation.collect(lambda: observation.observe(tmp_path, tmp_path, Path(sys.executable)))
        (tmp_path / "GEMINI.md").touch()
        await asyncio.wait_for(changed.wait(), 3)
        assert not observation.confirm()
    finally:
        observation.close()
        resource.setrlimit(resource.RLIMIT_NOFILE, limits)


@pytest.mark.parametrize("nested", [False, True])
async def test_project_settings_scope_matches_model_discovery(tmp_path, monkeypatch, nested):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    outer = tmp_path / "project"
    inner = outer / "child"
    cwd = inner / "app"
    cwd.mkdir(parents=True)
    selected = inner if nested else cwd
    if nested:
        for root in (outer, inner):
            subprocess.run(["git", "init", "-q", str(root)], check=True)
    for root in (outer, inner, cwd):
        (root / ".gemini").mkdir()
        (root / ".gemini/config.json").write_text("{}")
    args = str(cwd), sys.executable
    binding = capture_execution_binding(*args)
    identity = discovery_identity(sys.executable, str(cwd))
    observer = AcpExecutionObservation(lambda: None, _collect_configuration)
    try:
        await observer.collect(lambda: observer.observe(home, cwd, Path(sys.executable)))
        for path in (outer, inner, cwd):
            if path != selected:
                (path / ".gemini/config.json").write_text('{"outside":true}')
        assert observer.confirm()
        assert discovery_identity(sys.executable, str(cwd)) == identity
        binding.verify(*args)
        (selected / ".gemini/config.json").write_text('{"selected":true}')
        assert not observer.confirm()
        assert discovery_identity(sys.executable, str(cwd)) != identity
        with pytest.raises(HarnessPreparationError, match="project settings"):
            binding.verify(*args)
    finally:
        observer.close()


@pytest.mark.parametrize("repository", [True, False])
async def test_execution_observation_follows_project_discovery(tmp_path, repository):
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "project"
    work = repo / "src"
    work.mkdir(parents=True)
    if repository:
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for directory in (repo, tmp_path):
        (directory / ".agents").mkdir()
        (directory / ".agents/hooks.json").write_text("{}")
    changed = asyncio.Event()
    observation = AcpExecutionObservation(changed.set, _collect_configuration)
    try:
        await observation.collect(lambda: observation.observe(home, work, Path(sys.executable)))
        (tmp_path / ".agents/hooks.json").write_text('{"outside":true}')
        assert observation.confirm()
        hooks = repo / ".agents/hooks.json"
        hooks.write_text('{"changed":true}')
        hooks.write_text("{}")
        if not repository:
            assert observation.confirm()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
        assert not observation.confirm() and changed.is_set()
    finally:
        observation.close()


@pytest.mark.parametrize("case", ["project-agent-aba", "host-hooks-aba", "discovery-host-plugin"])
async def test_execution_observation_detects_transient_customizations(tmp_path, case):
    home = tmp_path / "home"
    config = home / ".gemini/config"
    config.mkdir(parents=True)
    project = tmp_path / "project"
    agents = project / ".agents"
    agents.mkdir(parents=True)
    work = project
    if case == "discovery-host-plugin":
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        work = project / "src"
        work.mkdir()
    changed = asyncio.Event()
    observation = AcpExecutionObservation(changed.set, _collect_configuration)
    try:
        await observation.collect(lambda: observation.observe(home, work, Path(sys.executable)))
        assert observation.confirm() and not changed.is_set()
        if case == "project-agent-aba":
            (agents / "agents").mkdir()
            (agents / "agents").rmdir()
        else:
            setting = config / ("hooks.json" if case == "host-hooks-aba" else "plugins.json")
            setting.write_text("{}")
            setting.unlink()
        if case == "discovery-host-plugin":
            # A pending writer can recheck before the event loop drains notifications.
            assert not observation.confirm()
        await asyncio.wait_for(changed.wait(), 3)
        assert not observation.confirm()
    finally:
        observation.close()


@pytest.mark.parametrize("loss", ["overflow", "read-error", "history", "link", "new", "restored-map",
                                  "git-in-place", "installation"])
async def test_execution_observation_loses_coverage_once(tmp_path, monkeypatch, loss):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    native = home / ".gemini/antigravity-cli"
    history = native / "brain"
    history.mkdir(parents=True)
    target = tmp_path / "target"
    target.write_bytes(b"{}")
    link = tmp_path / "alias"
    link.symlink_to(target)
    (native / "settings.json").symlink_to(link)
    if loss == "git-in-place":
        git = tmp_path / ".git"
        git.mkdir()
    if loss == "installation":
        installation = tmp_path / "installation"
        installation.write_text("initial")
        (native / "installation_id").symlink_to(installation)
    notifications = []
    observation = AcpExecutionObservation(lambda: notifications.append("lost"), _collect_configuration)
    try:
        await observation.collect(lambda: observation.observe(home, work, Path(sys.executable)))
        (history / "new").touch()
        (native / "log").touch()
        assert observation.confirm() and not notifications
        if loss in {"read-error", "overflow"}:
            read = os.read

            def lose_events(fd, size):
                if fd != observation.fd:
                    return read(fd, size)
                if loss == "overflow":
                    return struct.pack("iIII", -1, 0x4000, 0, 0)
                raise OSError("event stream failed")

            monkeypatch.setattr(os, "read", lose_events)
        elif loss == "git-in-place":
            (git / "objects").mkdir()
            (git / "refs").mkdir()
            (git / "HEAD").write_text("ref: refs/heads/main\n")
            (git / "HEAD").unlink()
            (git / "refs").rmdir()
            (git / "objects").rmdir()
        elif loss == "installation":
            installation.write_text("other")
            installation.write_text("initial")
        elif loss == "new":
            (work / ".agents").mkdir()
            (work / ".agents").rmdir()
        elif loss == "restored-map":
            import mmap

            with target.open("r+b") as stream, mmap.mmap(stream.fileno(), 0) as mapping:
                mapping[:] = b"[]"
                mapping[:] = b"{}"
        else:
            entry = history if loss == "history" else link
            entry.rename(tmp_path / "moved").rename(entry)
        assert not observation.confirm()
        assert not observation.confirm()
        assert notifications == ["lost"]
    finally:
        observation.close()


@pytest.mark.parametrize("missing", ["protocol", "http", "append", "resume"])
async def test_chat_requires_the_current_connection_capabilities(acp_installation, missing):
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        if missing == "resume":
            assert (await _turn(address, sid, "first", "Open"))[-1]["content"]["status"] == "success"
        (work / "missing-chat-capability").write_text(missing)
        frames = await _turn(address, sid, "next", "Do not send")
        assert frames[-1]["content"]["status"] == "failed"
        assert not any(frame.get("prompt") == "Do not send" for frame in _wire(work))
        assert not any(frame.get("can_steer") for frame in frames)


@pytest.mark.parametrize(("case", "method"), [
    ("ordinary", "session/new"), ("ordinary", "session/resume"),
    ("agent-prompt", "session/new"), ("drift-on-resume", "session/resume"),
    ("after-group-drift", "session/new"),
    ("initial-host-drift", "session/new"), ("host-configuration-aba", "session/new"),
    ("host-directory-permissions-aba", "session/new"), ("cli-path-changed", "session/new"),
    ("host-login-changed", "session/new"), ("mutable-host-login", "session/new"), ("late-login-drift", "session/new"),
    ("newer", "session/resume"), ("alternative", "session/new"), ("empty", "session/new"),
    ("host-agent", "session/new"), ("project-hooks", "session/new"),
    ("discovery-parent-manifest", "session/new"),
])
async def test_current_connection_qualifies_steering(acp_installation, monkeypatch, case, method):
    from server import monitor

    samples = []
    monkeypatch.setattr(monitor, "record", samples.append)
    boot, db, work, agent_id = acp_installation
    model, effort = ("fixture-next", "high") if case == "alternative" else ("fixture", "low")
    await db.update_agent(agent_id, mcp_servers=[] if case == "empty" else ["bg"], model=model, reasoning_effort=effort)
    if case == "newer":
        (work / "fixture-agent-version").write_text("2.9.0")
        platform = os.uname()
        monkeypatch.setattr(os, "uname", lambda: os.uname_result((*platform[:4], "aarch64")))
        executable = work.parent / "agy"
        with executable.open("a") as program:
            program.write("\n# compatible update\n")
        monkeypatch.setenv("AGY_CLI_DISABLE_AUTO_UPDATE", "true")
    else:
        monkeypatch.delenv("AGY_CLI_DISABLE_AUTO_UPDATE", raising=False)
    managers = []
    discovery_case = case == "discovery-parent-manifest"
    session_dir = work / "src" if discovery_case else work
    revoked_in_run = case in {
        "agent-prompt",
        "host-configuration-aba", "host-directory-permissions-aba", "cli-path-changed", "host-login-changed",
    } or discovery_case
    live_config = revoked_in_run or case in {
        "initial-host-drift", "mutable-host-login", "late-login-drift", "host-agent", "project-hooks",
    }
    qualified = not revoked_in_run and case not in {"initial-host-drift", "drift-on-resume"}
    home = work.parent / "native-home"
    host_config = home / ".gemini" / "config" / "mcp_config.json"
    host_settings = b'{"mcpServers":{}}'
    if live_config:
        host_config.parent.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
    if discovery_case:
        session_dir.mkdir()
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        (work / ".agents").mkdir()
    host_login = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    if case in {"host-login-changed", "mutable-host-login", "late-login-drift"}:
        host_login.parent.mkdir()
    if case == "host-agent":
        agents = host_config.parent / "agents"
        agents.mkdir()
        (agents / "other.md").write_text("---\nname: other\nmodel: pro\n---\nFixture")
    if case == "project-hooks":
        (work / ".agents").mkdir()
        (work / ".agents/hooks.json").write_text("{}")
    if case == "mutable-host-login":
        host_login.write_text("synthetic login material")
    if case == "initial-host-drift":
        host_config.write_bytes(b'{"fixture":"earlier configuration"}')
        request = AntigravityDriver._request

        async def replace_after_initialize(driver, io, method, params, **kwargs):
            reply = await request(driver, io, method, params, **kwargs)
            if method == "initialize":
                host_config.write_bytes(host_settings)
            return reply

        monkeypatch.setattr(AntigravityDriver, "_request", replace_after_initialize)
    if case == "late-login-drift":
        finalize = AntigravityDriver._maybe_finalize

        def change_login_before_group_end(driver, io, **kwargs):
            if driver._written_steers and driver._prompt_group_finished():
                host_login.write_text("synthetic login material added before the matching group end")
            return finalize(driver, io, **kwargs)

        monkeypatch.setattr(AntigravityDriver, "_maybe_finalize", change_login_before_group_end)
    if case == "after-group-drift":
        finalize = AntigravityDriver._maybe_finalize
        verify_binding = HarnessRun.verify_execution_binding
        ended_run = None

        def change_executable_after_group(driver, io, **kwargs):
            nonlocal ended_run
            output = finalize(driver, io, **kwargs)
            if driver._steer_interval_covered:
                ended_run = io
            return output

        def verify_until_group_ends(run, working_dir):
            if run is ended_run:
                raise HarnessPreparationError.pre_send("Fixture executable changed", "executable_changed")
            return verify_binding(run, working_dir)

        monkeypatch.setattr(AntigravityDriver, "_maybe_finalize", change_executable_after_group)
        monkeypatch.setattr(HarnessRun, "verify_execution_binding", verify_until_group_ends)

    async with boot(managers.append) as (client, address), connect(address) as socket:
        assert not get_harness(BACKEND).profile.can_steer
        sid = await _conversation(client, session_dir, agent_id)
        if method == "session/resume":
            await _send(socket, sid, "first", "Prepare native history")
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        if case == "drift-on-resume":
            (work / case).touch()
        opening_prompt = "fixture steering group-answer-live-handoff" if qualified else "fixture steering reservation"
        if case == "empty":
            opening_prompt = "fixture steering group-answer-text"
        await _send(socket, sid, "opening", opening_prompt)
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        if qualified or revoked_in_run:
            assert (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
        if discovery_case:
            await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is True)
            committed, proceed = asyncio.Event(), asyncio.Event()
            record_input = db.record_native_input

            async def hold_send_marker(session_id, request_id, evidence, **kwargs):
                await record_input(session_id, request_id, evidence, **kwargs)
                if evidence.kind == "steer" and evidence.is_send_marker:
                    committed.set()
                    await proceed.wait()

            monkeypatch.setattr(db, "record_native_input", hold_send_marker)
            steering = await managers[0].start_message(sid, FOLLOWUP, client_request_id="followup", steerable=True)
            try:
                assert steering.disposition == "steered"
                await asyncio.wait_for(committed.wait(), 3)
                setting = work / ".agents/agents.json"
                setting.write_text("{}")
                setting.unlink()
                assert not (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
                await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
            finally:
                proceed.set()
                (session_dir / "release-steering").touch()
            assert (await _complete(steering)).outcome.status == "success"
            saved = await db.get_client_submission(sid, "followup")
            assert saved["request_id"] == steering.request_id
            assert saved["native_inputs"][-1]["kind"] == "start"
            opening, followup = [frame for frame in _wire(session_dir) if "prompt" in frame]
            assert opening["prompt"] == opening_prompt and followup["prompt"] == FOLLOWUP
            assert opening["pid"] != followup["pid"]
            return
        if revoked_in_run:
            await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is True)
            if case == "agent-prompt":
                before = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                renamed = await client.patch(f"/api/agents/{agent_id}", json={"name": "Renamed"})
                assert renamed.status_code == 200
                assert (await client.get(f"/api/sessions/{sid}")).json()["input_action"] == "steer"
                changed_prompt = await client.patch(f"/api/agents/{agent_id}", json={"system_prompt": "New prompt"})
                assert changed_prompt.status_code == 200
                status = (await _events(socket, lambda event: event["type"] == "status"
                                         and event.get("input_action") == "configuration_changed"))[-1]
                detail = (await client.get(f"/api/sessions/{sid}")).json()
                assert status["revision"] == detail["dispatch_state"]["revision"] > before["revision"]
                assert status["input_action"] == detail["input_action"] == detail["dispatch_state"]["input_action"]
                await _events(socket, lambda event: event.get("dispatch_state") == detail["dispatch_state"])
            elif case == "host-configuration-aba":
                host_config.write_bytes(host_settings)
                host_config.unlink()
            elif case == "host-directory-permissions-aba":
                original_mode = host_config.parent.stat().st_mode & 0o777
                host_config.parent.chmod(0o600)
                host_config.parent.chmod(original_mode)
            elif case == "host-login-changed":
                host_login.write_text("different synthetic login material")
            else:
                executable = work.parent / "agy"
                replacement = executable.with_name("approved-peer-replacement")
                replacement.write_bytes(executable.read_bytes())
                replacement.chmod(0o700)
                replacement.replace(executable)
            if case != "agent-prompt":
                await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
            assert not (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
        steering = await managers[0].start_message(sid, FOLLOWUP, client_request_id="followup", steerable=True)
        assert steering.disposition == ("steered" if qualified else "accepted")
        if qualified:
            tail = await managers[0].start_message(sid, TAIL, client_request_id="tail", steerable=True)
            assert tail.disposition == "steered"
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert terminal["content"]["status"] == "success"
            rows = await db.load_messages(sid)
            answer = "Ready for steeringComplete text reply." if case == "empty" else "Original segment. Tail segment."
            fragment = "Complete text reply." if case == "empty" else "Tail segment."
            assert any(fragment in row["content"] for row in rows
                       if row["role"] == "assistant" and isinstance(row["content"], str))
            result = await db.read_session_result(sid, terminal["request_id"])
            assert result.missing is None
            assert result.reply_text() == answer
            assert list(result.message_seqs) == terminal["content"]["final_answer"]["message_seqs"]
            group, = [row["tool_input"]["acp_input_group"] for row in rows
                      if "acp_input_group" in (row["tool_input"] or {})]
            expected_coverage = "invalidated" if case == "late-login-drift" else "configuration_covered"
            assert group["coverage"] == expected_coverage
            assert group["contract"] == {"protocol": "acp-v1", "recipe": "agy-configuration-v2"}
            assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
            assert assessment.risk == ("input_unconfirmed" if case == "late-login-drift" else None), assessment
        else:
            (work / "release-steering").touch()
            assert (await _complete(steering)).outcome.status == "success"
        frames = _wire(work)
        opening, = [frame for frame in frames if frame.get("prompt") == opening_prompt]
        followup, = [frame for frame in frames if frame.get("prompt") == FOLLOWUP]
        assert (opening["pid"] == followup["pid"]) is qualified
        if qualified or revoked_in_run:
            original = await db.get_client_submission(sid, "opening")
            metric = next(event for event in _attempt_metrics(samples)
                          if event.detail["request_id"] == original["request_id"])
            changed = revoked_in_run or case == "late-login-drift"
            assert metric.detail["steering_qualification"] == ("configuration_changed" if changed else "eligible")
        eager, = [frame["eager_mcp"] for frame in frames if frame["pid"] == opening["pid"] and "eager_mcp" in frame]
        expected = [] if case == "empty" else ["bg"]
        assert eager == (None if case == "initial-host-drift" else expected)
