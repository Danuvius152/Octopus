"""ACP launch rechecks executable, working directory and configuration authority."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server import fork_git, fork_helpers
from server.config import settings
from server.harness import (
    antigravity_acp,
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
        assert result["status"] == "failed" and "changed before process startup" in result["message"], result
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
    async with boot(mcp=False) as (client, address):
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

    async with boot(mcp=False) as (client, address):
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
