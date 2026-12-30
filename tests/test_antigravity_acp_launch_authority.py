"""ACP launch rechecks executable, working directory and configuration authority."""

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import threading
from contextlib import closing
from pathlib import Path

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError

from server import fork_git, fork_helpers
from server.config import settings
from server.database import Database
from server.harness import (
    antigravity_acp,
    antigravity_execution,
)
from server.harness import harness as harness_module
from server.harness import run as run_module
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.run import HarnessRun
from server.process_groups import group_exists
from server.sessions import owner_runtime
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _conversation,
    _events,
    _send,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


async def test_acp_follows_the_authorized_directory_moved_before_binding(acp_installation, tmp_path):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    await db.update_user_field(owner, extra_roots=json.dumps([str(tmp_path)]))
    (work / "block-initialize").touch()
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
        assert frames[-1]["content"]["provider_code"] == "working_directory_changed"
        assert frames[-1]["content"]["error_details"] == {"phase": "pre_send"}
        assert "It is safe to retry." in frames[-1]["content"]["message"]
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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


async def test_acp_rejects_fifo_substitution_before_reading_the_executable(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    selected = antigravity_execution._executable
    binary = Path(settings.antigravity_cli_binary)
    fifo = work / "replacement"
    os.mkfifo(fifo)
    readers = []

    def replace_after_stat(path):
        result = selected(path)
        if not readers:
            readers.append(threading.current_thread())
            fifo.replace(binary)
        return result

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(antigravity_execution, "_executable", replace_after_stat)
        # Keep an incorrect blocking open/read from hanging the test process.
        with closing(os.fdopen(os.open(fifo, os.O_RDWR | os.O_NONBLOCK), "wb", buffering=0)) as writer:
            writer.write(b"x")
            terminal = (await _turn(address, sid, "fifo", "Must stay unsent"))[-1]["content"]
            assert os.read(writer.fileno(), 1) == b"x"
        assert terminal["provider_code"] == "executable_changed", terminal
        assert not _wire(work)
        assert readers and readers[0] is not threading.main_thread()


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

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)

        def resolve_then_change(argv, kwargs, **options):
            prepared, arguments = prepare_spawn(argv, kwargs, **options)
            assert prepared[0] == str(original)
            monkeypatch.setenv("PATH", str(preferred), prepend=":")
            return prepared, arguments

        monkeypatch.setattr(run_module, "prepare_spawn", resolve_then_change)
        result = (await _turn(address, sid, "stale-binary", "Must stay unsent"))[-1]["content"]
        assert result["status"] == "failed" and result["provider_code"] == "executable_changed", result
        assert result["error_details"] == {"phase": "pre_send"}
        assert not _wire(work)
        evidence, = (await db.get_client_submission(sid, "stale-binary"))["native_inputs"]
        assert evidence["state"] == "not_sent"


@pytest.mark.parametrize("binary_source", ["path", "path-symlink", "explicit-relative", "explicit-absolute"])
async def test_antigravity_preserves_executable_path_before_using_the_working_directory(
    acp_installation, monkeypatch, binary_source, _hermetic_execution_boundary,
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
    relocated = binaries / original.name
    shutil.copy2(original, relocated)
    _hermetic_execution_boundary.allow_fake_executable(relocated)
    monkeypatch.chdir(work.parent)
    binary = original.name
    if binary_source.startswith("explicit"):
        binary = f"{path}/{binary}"
        if binary_source == "explicit-absolute":
            binary = f"{work.parent}/{binary}"
    else:
        monkeypatch.setenv("PATH", path, prepend=":")
    monkeypatch.setattr(settings, "antigravity_cli_binary", binary)

    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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


@pytest.mark.parametrize("rewrite_settings", [False, True])
async def test_antigravity_new_turn_keeps_newer_host_evidence_through_cache_eviction(
    acp_installation, monkeypatch, rewrite_settings,
):
    boot, db, work, agent_id = acp_installation
    project = work / ".gemini" / "settings.json"
    project.parent.mkdir()
    project.write_text("{}")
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
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        turn = asyncio.create_task(_turn(address, sid, "old-default", "Must stay unsent"))
        try:
            await asyncio.wait_for(opened.wait(), 3)
            if rewrite_settings:
                project.touch()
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


@pytest.mark.parametrize("rewrite", ["touch", "replace"])
@pytest.mark.parametrize("resume", [False, True])
async def test_acp_equivalent_project_settings_can_send_after_intent_commit(acp_installation, monkeypatch, rewrite, resume):
    boot, db, work, agent_id = acp_installation
    project = work / ".gemini" / "settings.json"
    project.parent.mkdir()
    project.write_text("{}")
    record = db.record_native_input
    changed = False

    async def rewrite_after_intent(session_id, request_id, evidence, **kwargs):
        nonlocal changed
        await record(session_id, request_id, evidence, **kwargs)
        if evidence.kind == "start" and evidence.is_send_marker:
            if rewrite == "touch":
                project.touch()
            else:
                replacement = project.with_suffix(".replacement")
                replacement.write_text("{}")
                replacement.chmod(project.stat().st_mode & 0o777)
                replacement.replace(project)
            changed = True

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        if resume:
            first = (await _turn(address, sid, "first", "Open the history"))[-1]["content"]
            assert first["status"] == "success", first
        monkeypatch.setattr(db, "record_native_input", rewrite_after_intent)
        terminal = (await _turn(address, sid, "same-settings", "Send after the rewrite"))[-1]["content"]
        assert changed
        assert terminal["status"] == "success", terminal
        assert len([frame for frame in _wire(work) if "prompt" in frame]) == (2 if resume else 1)


@pytest.mark.parametrize(("changed", "code"), [
    ("agent", "configuration_changed"),
    ("project", "project_settings_changed"),
    ("project_mode", "project_settings_changed"),
    ("project_removed", "project_settings_changed"),
    ("project_fifo", "project_settings_changed"),
    ("project_oversize", "project_settings_changed"),
    ("binary", "executable_changed"),
    ("binary_symlink", "executable_changed"),
    ("host_login", "host_login_changed"),
])
async def test_acp_preparation_cannot_send_with_superseded_settings(acp_installation, monkeypatch, changed, code):
    boot, db, work, agent_id = acp_installation
    project = work / ".gemini" / "settings.json"
    if changed.startswith("project_"):
        project.parent.mkdir()
        project.write_text("{}")
        project.chmod(0o644)
    if changed == "binary_symlink":
        executable = Path(settings.antigravity_cli_binary)
        launch_link = executable.with_name("launch-agy")
        launch_link.symlink_to(executable)
        monkeypatch.setattr(settings, "antigravity_cli_binary", str(launch_link))
    if changed == "host_login":
        host = work.parent / "provider-home"
        login = host / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        login.parent.mkdir(parents=True)
        login.write_text("fixture previous login")
        monkeypatch.setenv("HOME", str(host))

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        if changed == "binary":
            record = db.record_native_input

            async def replace_launched_binary(session, request_id, evidence, **kwargs):
                await record(session, request_id, evidence, **kwargs)
                if evidence.is_send_marker:
                    binary = Path(settings.antigravity_cli_binary)
                    replacement = binary.with_suffix(".replacement")
                    replacement.write_bytes(binary.read_bytes())
                    replacement.chmod(0o700)
                    replacement.replace(binary)

            monkeypatch.setattr(db, "record_native_input", replace_launched_binary)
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
                    project.parent.mkdir()
                    project.write_text("{}")
                elif changed == "project_mode":
                    project.chmod(0o600)
                elif changed == "project_removed":
                    project.unlink()
                elif changed == "project_fifo":
                    project.unlink()
                    os.mkfifo(project)
                elif changed == "project_oversize":
                    with project.open("wb") as file:
                        file.truncate(1024 * 1024 + 1)
                elif changed == "binary_symlink":
                    another = executable.with_name("other-agy")
                    shutil.copy2(executable, another)
                    swapped = launch_link.with_name("new-link")
                    swapped.symlink_to(another)
                    swapped.replace(launch_link)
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
        assert terminal["provider_code"] == code and terminal["error_details"] == {"phase": "pre_send"}
        assert submission["delivery_state"] == "none"
        assert terminal["message"].endswith("This input was not sent. It is safe to retry.")
        if changed == "host_login":
            message = terminal["message"]
            assert message.startswith("Antigravity host login material changed")
            assert "fixture new login" not in message and "antigravity-oauth-token" not in message
            request_id = submission["request_id"]
            saved = await db.read_session_result(sid, request_id)
            assert saved.outcome is not None and saved.outcome.message == message
            assert saved.outcome.provider_code == code and saved.outcome.error_details == {"phase": "pre_send"}
            for suffix in ("?view=browser", "/message-export"):
                response = await client.get(f"/api/sessions/{sid}{suffix}")
                assert response.status_code == 200, response.text
                result, = [row["content"] for row in response.json()["messages"]
                           if row["type"] == "result" and row["content"]["request_id"] == request_id]
                assert result["message"] == message
                assert result["provider_code"] == code and result["error_details"] == {"phase": "pre_send"}


async def test_acp_application_deletion_after_send_intent_prevents_opening(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    record = db.record_native_input

    async def delete_after_intent(session_id, request_id, evidence, **kwargs):
        await record(session_id, request_id, evidence, **kwargs)
        if evidence.is_send_marker:
            await db.set_application_deletion("dying-app", {"phase": "retiring", "keep_files": True})

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        await db.save_application(app_id="dying-app", name="Dying app", app_dir=str(work), user_id=owner,
                                  session_id=sid, created_at="2026-12-01", updated_at="2026-12-01")
        monkeypatch.setattr(db, "record_native_input", delete_after_intent)
        terminal = (await _turn(address, sid, "app-deleted", "Must stay unsent"))[-1]["content"]
        assert terminal["status"] == "failed" and terminal["provider_code"] == "configuration_changed", terminal
        assert "application no longer authorizes" in terminal["message"]
        assert not [frame for frame in _wire(work) if "prompt" in frame]
        assert (await db.get_client_submission(sid, "app-deleted"))["delivery_state"] == "none"


async def test_acp_account_disabled_after_send_intent_reports_local_refusal(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    record = db.record_native_input

    async def disable_after_intent(session_id, request_id, evidence, **kwargs):
        await record(session_id, request_id, evidence, **kwargs)
        if evidence.is_send_marker:
            assert await db.set_user_disabled(owner, at="2026-12-01T00:00:00+00:00")

    monkeypatch.setattr(db, "record_native_input", disable_after_intent)
    managers = []
    async with boot(managers.append, mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        with pytest.raises(ConnectionClosedError) as closed:
            await _turn(address, sid, "account-disabled", "Must stay unsent")
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 4001
        await managers[0].await_session_execution(sid, timeout=4)
        submitted = await db.get_client_submission(sid, "account-disabled")
        terminal = (await db.read_session_result(sid, submitted["request_id"])).outcome
        assert terminal is not None and terminal.status == "failed" and terminal.provider_code == "configuration_changed"
        assert terminal.error_details == {"phase": "pre_send"}
        assert terminal.message.endswith("This input was not sent. It is safe to retry.")
        assert submitted["delivery_state"] == "none"
        assert submitted["native_inputs"][0]["state"] == "rejected"
        assert not [frame for frame in _wire(work) if "prompt" in frame]


async def test_acp_provider_phase_remains_a_separate_diagnostic(acp_installation):
    boot, db, work, agent_id = acp_installation
    (work / "provider-phase").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "provider-phase", "Must stay unsent")
        terminal = frames[-1]["content"]
        assert terminal["status"] == "failed" and terminal["provider_code"] == "-32000", terminal
        assert "error_details" not in terminal and "safe to retry" not in terminal["message"]
        assert "Provider-side diagnosis" not in str(terminal)
        submitted = await db.get_client_submission(sid, "provider-phase")
        saved = await db.read_session_result(sid, submitted["request_id"])
        assert saved.outcome is not None and saved.outcome.error_details is None
        diagnostic, = [row["tool_input"]["provider_error"] for row in await db.load_messages(sid)
                       if (row.get("tool_input") or {}).get("provider_error")]
        assert diagnostic["phase"] == "pre_send" and diagnostic["data"]["hint"] == "Provider-side diagnosis"
        assert not [frame for frame in _wire(work) if "prompt" in frame]


async def test_acp_config_rechecks_the_path_after_reading_the_original_fd(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    project = work / ".gemini" / "settings.json"
    project.parent.mkdir()
    project.write_text("{}")
    record, open_file, fstat = db.record_native_input, os.open, os.fstat
    armed = False
    project_fd = None
    observed = 0

    async def touch_after_intent(session, request_id, evidence, **options):
        nonlocal armed
        await record(session, request_id, evidence, **options)
        if evidence.is_send_marker:
            project.touch()
            armed = True

    def observe_open(path, flags, *args, **kwargs):
        nonlocal project_fd
        fd = open_file(path, flags, *args, **kwargs)
        if armed and path == project and project_fd is None:
            project_fd = fd
        return fd

    def replace_after_read(fd):
        nonlocal armed, observed
        info = fstat(fd)
        if armed and fd == project_fd:
            observed += 1
            if observed == 2:
                replacement = project.with_suffix(".new")
                replacement.write_text('{"changed": true}')
                replacement.replace(project)
                armed = False
        return info

    monkeypatch.setattr(db, "record_native_input", touch_after_intent)
    monkeypatch.setattr(os, "open", observe_open)
    monkeypatch.setattr(os, "fstat", replace_after_read)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "replace-during-read", "Must stay unsent"))[-1]["content"]
        assert observed == 2
        assert terminal["provider_code"] == "project_settings_changed", terminal
        assert not [frame for frame in _wire(work) if "prompt" in frame]


@pytest.mark.parametrize("failure", ["rejected_commit", "partial_write"])
async def test_acp_uncertain_opening_is_not_recoverable_after_retirement_or_restart(acp_installation, monkeypatch, failure):
    boot, db, work, agent_id = acp_installation
    database_path = work.parent / "product.sqlite"
    snapshot_path = work.parent / "intent.sqlite"
    record = db.record_native_input
    history = db.record_input_history
    write = asyncio.StreamWriter.write
    history_marks = []
    wrote_prefix = False
    project = work / ".gemini" / "settings.json"
    project.parent.mkdir()
    project.write_text("{}")

    async def record_with_failure(session_id, request_id, evidence, **kwargs):
        if failure == "rejected_commit" and evidence.state == "rejected":
            raise RuntimeError("Fixture failed to commit the original rejection")
        await record(session_id, request_id, evidence, **kwargs)
        if evidence.is_send_marker:
            with closing(sqlite3.connect(database_path)) as source, closing(sqlite3.connect(snapshot_path)) as target:
                source.backup(target)
            if failure == "rejected_commit":
                project.write_text('{"changed": true}')

    async def observe_history(session_id, request_id, attempt_id, generation, backend, native_id, may_have_run, **kwargs):
        await history(session_id, request_id, attempt_id, generation, backend, native_id, may_have_run, **kwargs)
        history_marks.append((native_id, may_have_run))

    def fail_after_prefix(stream, data):
        nonlocal wrote_prefix
        if b'"method":"session/prompt"' in data:
            write(stream, data[:16])
            wrote_prefix = True
            raise OSError("Fixture lost stdin after writing a prefix")
        return write(stream, data)

    async with boot(mcp=False) as (client, _):
        parent = await _conversation(client, work, agent_id)
    # A fork whose first turn still needs its installed-input proof.
    sid = "replay-copy"
    binding = await db.get_session_binding(parent)
    await db.create_fork_session(
        fork_id=sid, name="Copy", working_dir=str(work), created_at="time", parent_id=parent,
        backend=BACKEND, agent_id=agent_id, user_id=binding["user_id"], credential_id=None,
        resume_id=None, fork_after_seq=-1,
    )
    await db.finish_full_copy_fork(sid, None, True, require_current_directory=lambda: None)
    monkeypatch.setattr(db, "record_native_input", record_with_failure)
    monkeypatch.setattr(db, "record_input_history", observe_history)
    if failure == "partial_write":
        monkeypatch.setattr(asyncio.StreamWriter, "write", fail_after_prefix)

    async def check_uncertain(client):
        response = await client.get(f"/api/sessions/{sid}/submissions/uncertain")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["execution"]["delivery_state"] == "unknown"
        assert not body["execution"]["recoverable_input"]
        assert body["execution"]["native_inputs"][0]["state"] == "unknown"
        assert "safe to retry" not in response.text

    async with boot(mcp=False) as (client, address):
        terminal = (await _turn(address, sid, "uncertain", "Keep this input uncertain"))[-1]["content"]
        assert terminal["status"] == "failed" and "safe to retry" not in terminal["message"], terminal
        if failure == "rejected_commit":
            assert terminal["provider_code"] == "project_settings_changed"
        await check_uncertain(client)
    assert wrote_prefix == (failure == "partial_write")
    assert history_marks and all(native is None for native, _ in history_marks)
    if failure == "rejected_commit":
        assert history_marks == [(None, True), (None, False)]
    assert not [frame for frame in _wire(work) if "prompt" in frame]

    for path in (database_path, snapshot_path):
        restarted = Database(str(path))
        await restarted.initialize()
        try:
            async with boot(database=restarted, mcp=False, previous_writers_retired=True) as (client, _):
                await check_uncertain(client)
        finally:
            await restarted.close()
