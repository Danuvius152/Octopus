"""ACP native and MCP questions, form validation and reply retirement."""

import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from scripts.pytest_capabilities import require
from server import process_groups
from server.config import settings
from server.db.schema import CURRENT_VERSION
from server.harness import RunConfig, antigravity_acp, antigravity_mcp, get_harness
from server.harness import run as run_module
from server.harness.antigravity_mcp import AntigravityAskSettings
from server.harness.driver import SteerNotAccepted
from server.harness.run import HarnessRun
from server.mcp_identity import mcp_input_gate, mint, scope_rejection_reason, verify
from server.storage_verification import verify_main
from tests.agy_acp_support import (
    BACKEND,
    _conversation,
    _events,
    _send,
    _steer,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


def _private_host(monkeypatch, limit=30):
    require("mount")
    config = Path.home() / ".gemini/config"
    config.mkdir(parents=True)
    (config / ".migrated").touch()
    monkeypatch.setattr(settings, "antigravity_mcp_bwrap_binary", shutil.which("bwrap"))
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", limit)
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    return config


@pytest.mark.parametrize("phase", ["prepared", "permit", "waiting", "linked-plugin", "GEMINI.md", "settings.json"])
async def test_private_ask_watches_the_mounted_view(acp_installation, monkeypatch, phase):
    boot, _, work, agent_id = acp_installation
    config = _private_host(monkeypatch)
    original = '{"mcpServers":{}}'
    source = config / "mcp_config.json"
    source.write_text(original)
    if phase == "waiting":
        (config.parent / "settings.json").write_text('{"theme":"light"}')
        (config.parent / "new-extension").mkdir()
    if phase == "linked-plugin":
        (config / "installed").mkdir()
        (config / "plugins").symlink_to("installed")
    linked_source = phase in {"GEMINI.md", "settings.json"}
    if linked_source:
        target_file = config.parent / "linked-source"
        target_file.write_text('{"theme":"light"}')
        (config.parent / phase).symlink_to(target_file.name)
    (config / "plugins/probe").mkdir(parents=True)
    (config / "plugins/probe/plugin.json").write_text('{"name":"probe"}')

    def change_then_restore():
        source.write_text('{"mcpServers":{"changed":{}}}')
        source.write_text(original)

    if phase == "prepared":
        prepare = AntigravityAskSettings.prepare

        async def after_read(view, **kwargs):
            await prepare(view, **kwargs)
            change_then_restore()

        monkeypatch.setattr(AntigravityAskSettings, "prepare", after_read)
    if phase == "permit":
        bind = HarnessRun.bind_private_launch

        def bind_guard(run, guard):
            async def before_permit(permit):
                change_then_restore()
                await guard(permit)

            bind(run, before_permit)

        monkeypatch.setattr(HarnessRun, "bind_private_launch", bind_guard)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "private", "fixture ask")
        question = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        path = f"/api/sessions/{sid}"
        if phase in {"waiting", "linked-plugin"} or linked_source:
            assert (await client.get(path)).json()["can_steer"]
            run = managers[0].get_session(sid)._run.backend
            target = run.active_input_target
            assert target is not None
            peer = next(frame for frame in _wire(work) if "prompt" in frame)
            mounted = next(frame["private_mcp_path"] for frame in _wire(work) if "private_mcp_path" in frame)
            private = Path(f"/proc/{peer['pid']}/root") / Path(mounted).relative_to("/").parent
            if phase == "waiting":
                host_entries = {
                    name for name in ("settings.json", "new-extension")
                    if (private.parent / name).is_symlink()
                    and (private.parent / name).samefile(config.parent / name)
                }
            if linked_source:
                assert (private.parent / phase).samefile(target_file)
                (config.parent / "unrelated.log").touch()
                assert (await client.get(path)).json()["can_steer"]
                backup = target_file.rename(target_file.with_suffix(".old"))
                target_file.write_text('{"theme":"dark"}')
                backup.replace(target_file)
            else:
                relative = "plugins/probe/hooks.json" if phase == "linked-plugin" else "hooks.json"
                hooks = private / relative
                hooks.write_text("{}")
                assert not (config / relative).exists()
                hooks.unlink()
            if phase != "linked-plugin":
                assert not (await client.get(path)).json()["can_steer"]
                await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
                with pytest.raises(SteerNotAccepted):
                    await run.steer("Late instruction", input_id="late", target=target)
        expected = "steer" if phase == "linked-plugin" else "configuration_changed"
        assert (await client.get(path)).json()["input_action"] == expected
        reply = await client.post(f"{path}/questions/{question['question_id']}/answer",
                                  json={"answers": [{"text": "Approved fixture answer"}]})
        assert reply.status_code == 200
        tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert tail[-1]["content"]["status"] == "success"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture ask"]
        if phase == "waiting":
            assert host_entries == {"settings.json", "new-extension"}
            assert source.read_text() == original


@pytest.mark.parametrize("private", [False, True])
async def test_script_with_unverified_interpreter_arguments(acp_installation, monkeypatch, private):
    boot, db, work, agent_id = acp_installation
    if private:
        _private_host(monkeypatch)
    await db.update_agent(agent_id, mcp_servers=["ask"] if private else [])
    command = Path(settings.antigravity_cli_binary)
    command.write_text(command.read_text().replace(f"#!{sys.executable}\n", f"#!{sys.executable} -u\n", 1))
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "script", "fixture response")
        result = frames[-1]["content"]
        if private:
            assert result["provider_code"] == "executable_changed"
            assert not _wire(work)
        else:
            assert result["status"] == "success"
            assert not any(frame.get("can_steer") for frame in frames)


@pytest.mark.parametrize("resume", [False, True], ids=["new", "resume"])
@pytest.mark.parametrize("ending", [
    "stop", "revoke", "deadline", "replace", "changed-after-permit", "mounted-config", "mounted-marker",
    "bridge-before", "bridge-after",
])
async def test_private_final_permit_checks_current_authority(acp_installation, monkeypatch, ending, resume):
    boot, db, work, agent_id = acp_installation
    _private_host(monkeypatch, 0 if ending.startswith("bridge-") else 30)
    await db.update_agent(agent_id, mcp_servers=["ask"])
    confirm = AntigravityAskSettings.confirm_launch
    ready = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    permits = []

    async def hold_final(view, process, admit):
        async def gated(permit):
            if ending == "bridge-after":
                # Change the route at the transport, after the parent's last
                # check but before the child can read the permit byte.
                write = process.stdin.write

                def replace_bridge(data):
                    (private / "ask.json").write_text("{}")
                    write(data)

                monkeypatch.setattr(process.stdin, "write", replace_bridge)

            def counted():
                if ending == "changed-after-permit":
                    # Alter the already opened inode after the parent's last
                    # authority check, before the child can consume the byte.
                    with Path(settings.antigravity_cli_binary).open("ab") as file:
                        file.write(b"\n# newer version\n")
                if ending in {"mounted-config", "mounted-marker"}:
                    mounted = Path(f"/proc/{view.pid}/root") / private.relative_to("/") / "gemini/config"
                    if ending == "mounted-config":
                        (mounted / "mcp_config.json").write_text('{"mcpServers":{}}')
                    else:
                        (mounted / ".migrated").unlink()
                permit()
                permits.append(True)

            ready.set_result((process, Path(view._directory.name)))
            await release.wait()
            await admit(counted)

        await confirm(view, process, gated)

    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager, = managers
        sid = await _conversation(client, work, agent_id)
        if resume:
            await _send(socket, sid, "opening", "Prepare native history")
            first = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert first[-1]["content"]["status"] == "success"
            (work / "agy-wire.jsonl").unlink()
        assert not _wire(work)
        monkeypatch.setattr(AntigravityAskSettings, "confirm_launch", hold_final)
        owner = (await db.get_agent(agent_id))["user_id"]
        await db.save_application(app_id="mount-app", name="Mount app", app_dir=str(work), user_id=owner,
                                  session_id=sid, created_at="2026-12-01", updated_at="2026-12-01")
        await _send(socket, sid, "private", "fixture response")
        try:
            process, private = await asyncio.wait_for(ready, 4)
            assert not (private / "agy-executable").exists()
            if ending == "stop":
                assert await manager.interrupt(sid)
            elif ending == "deadline":
                manager.get_session(sid)._run.backend.bind_turn_deadline(0.0)
            elif ending == "bridge-before":
                (private / "ask.json").write_text("{}")
            elif ending == "replace":
                binary = Path(settings.antigravity_cli_binary)
                replacement = binary.with_suffix(".new")
                replacement.write_bytes(binary.read_bytes())
                replacement.chmod(0o700)
                replacement.replace(binary)
            elif ending == "revoke":
                await db.set_application_deletion("mount-app", {"phase": "retiring", "keep_files": True})
        finally:
            release.set()
        tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        result = tail[-1]["content"]
        if ending == "stop":
            assert result["status"] == "interrupted"
        elif ending == "deadline":
            assert result["code"] == "turn_timeout"
        elif ending in {"mounted-config", "mounted-marker", "bridge-before", "bridge-after"}:
            assert result["provider_code"] == "agy_mcp_settings_unavailable"
        else:
            assert result["provider_code"] == ("configuration_changed" if ending == "revoke" else "executable_changed")
        await manager.await_session_execution(sid, timeout=3)
        released = ending in {"changed-after-permit", "mounted-config", "mounted-marker", "bridge-after"}
        assert permits == ([True] if released else [])
        assert not _wire(work)
        assert not private.exists() and process.returncode is not None
        assert process.stdout.at_eof() and process.stderr.at_eof() and process.stdin.is_closing()
        assert not process_groups.group_has_live_members_after_kill(process.pid)


@pytest.mark.parametrize("read_number", [1, 2], ids=["mounted", "verified"])
async def test_private_launch_readers_share_preparation_deadline(acp_installation, monkeypatch, read_number):
    boot, db, work, agent_id = acp_installation
    _private_host(monkeypatch)
    await db.update_agent(agent_id, mcp_servers=["ask"])
    confirm = AntigravityAskSettings.confirm_launch
    blocked = []

    async def hold_read(view, process, admit):
        view._prepare_by = asyncio.get_running_loop().time() + .5
        read = process.stdout.readline
        reads = 0

        async def readline():
            nonlocal reads
            reads += 1
            if reads == read_number:
                blocked.append(process)
                await asyncio.Event().wait()
            return await read()

        monkeypatch.setattr(process.stdout, "readline", readline)
        await confirm(view, process, admit)

    monkeypatch.setattr(AntigravityAskSettings, "confirm_launch", hold_read)
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await asyncio.wait_for(_turn(address, sid, "slow", "fixture response"), 5)
        assert frames[-1]["content"]["provider_code"] == "agy_mcp_settings_unavailable"
        await managers[0].await_session_execution(sid, timeout=3)
        process, = blocked
        assert process.returncode is not None and not _wire(work)


async def test_private_reader_timeout_reports_failed_retirement_to_owner(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    _private_host(monkeypatch)
    await db.update_agent(agent_id, mcp_servers=["ask"])
    release = threading.Event()
    loop = asyncio.get_running_loop()
    entered = loop.create_future()
    reported = loop.create_future()
    inspect_config = antigravity_mcp.inspect_config

    def stalled_read():
        loop.call_soon_threadsafe(entered.set_result, threading.current_thread())
        assert release.wait(10)
        return inspect_config()

    def observe_failure(error, *, diagnostic):
        reported.set_result((error, json.loads(diagnostic[1])))

    monkeypatch.setattr(db.health, "fail", observe_failure)
    monkeypatch.setattr(antigravity_mcp, "_SETTINGS_PREPARATION_TIMEOUT", .5)
    monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .1)
    monkeypatch.setattr(antigravity_mcp, "inspect_config", stalled_read)
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        try:
            await _send(socket, sid, "blocked-reader", "fixture ask")
            reader = await asyncio.wait_for(entered, 3)
            error, detail = await asyncio.wait_for(reported, 3)
            assert "reader did not retire" in str(error)
            assert detail["resource_state"] == "failed" and reader.is_alive()
            assert not _wire(work)
        finally:
            release.set()
        await asyncio.to_thread(reader.join, 2)
        assert not reader.is_alive() and not _wire(work)


@pytest.mark.parametrize("late_start", [False, True], ids=["restored", "late-start"])
async def test_private_stdio_bridge_change_latches_steering_closed(acp_installation, monkeypatch, late_start):
    boot, db, work, agent_id = acp_installation
    _private_host(monkeypatch, 0)
    await db.update_agent(agent_id, mcp_servers=["ask"])
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "root", "fixture steer during invocation")
        prefix = await _events(socket, lambda event: event.get("acp_subagent_invocation") or event.get("terminal"))
        path = f"/api/sessions/{sid}"
        try:
            assert (await client.get(path)).json()["can_steer"]
            mounted = next(row["private_mcp_path"] for row in _wire(work) if "private_mcp_path" in row)
            bridge = Path(mounted).parents[2] / "ask.json"
            original = bridge.read_bytes()
            if late_start:
                pid = next(row["pid"] for row in _wire(work) if "prompt" in row)
                overlay = Path(f"/proc/{pid}/root") / Path(mounted).relative_to("/")
                entry = json.loads(overlay.read_bytes())["mcpServers"]["ask"]
                connected = asyncio.Event()

                def reject_connection(reader, writer):
                    connected.set()
                    writer.close()

                async with await asyncio.start_server(reject_connection, "127.0.0.1", 0) as listener:
                    port = listener.sockets[0].getsockname()[1]
                    bridge.write_text(json.dumps({"url": f"http://127.0.0.1:{port}/mcp",
                                                  "bearer": "fixture", "setup_timeout": 1}))
                    worker = await asyncio.create_subprocess_exec(
                        entry["command"], *entry["args"], stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    try:
                        worker.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n')
                        await asyncio.wait_for(worker.wait(), 5)
                        assert not connected.is_set()
                        assert worker.returncode != 0 and not await worker.stdout.read()
                    finally:
                        if worker.returncode is None:
                            worker.kill()
                        await worker.communicate()
            else:
                bridge.write_text("{}")
                bridge.write_bytes(original)
            assert (await client.get(path)).json()["input_action"] == "configuration_changed"
        finally:
            await _stop(socket, sid, prefix)
            await _events(socket, lambda event: event.get("terminal"))


def _install_plugin(work, location, payload):
    base = Path.home() / ".gemini/config" if location == "host" else work / ".agents"
    plugin = base / "plugins/probe"
    plugin.mkdir(parents=True)
    if payload in {"image", "combined"}:
        (plugin / "picture.png").write_bytes(b"x" * 1_824_705)
    if payload in {"many", "combined"}:
        for i in range(291):
            (plugin / f"file-{i}").write_text("small")


@contextmanager
def _check_plugin_launches(monkeypatch, private, expected):
    spawn = asyncio.create_subprocess_exec
    launches = []
    permits = []
    confirm = AntigravityAskSettings.confirm_launch

    async def capture(*args, **options):
        if "acp" in args or any(str(arg).endswith("_agy_mcp_config.py") for arg in args):
            launches.append((args, options.get("pass_fds", ())))
        return await spawn(*args, **options)

    async def count(view, process, admit):
        async def observe(permit):
            def send():
                permits.append(process.pid)
                permit()
            await admit(send)
        await confirm(view, process, observe)

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "create_subprocess_exec", capture)
        patch.setattr(AntigravityAskSettings, "confirm_launch", count)
        yield
    assert len(permits) == (expected if private else 0)
    assert len(launches) == expected
    for args, fds in launches:
        assert not fds and "--ro-bind-data" not in args
        assert ("--tmp-overlay" in args) == private
        if not private:
            assert args[0] == settings.antigravity_cli_binary


@pytest.mark.parametrize("private", [False, True], ids=["ordinary", "private"])
@pytest.mark.parametrize("location", ["host", "project"])
@pytest.mark.parametrize("payload", ["image", "many"])
async def test_single_plugin_payload_launch(acp_peer, monkeypatch, private, location, payload):
    async def record_input(evidence, **kwargs):
        pass

    if private:
        _private_host(monkeypatch)
    _install_plugin(acp_peer, location, payload)
    run = get_harness(BACKEND).create_run(RunConfig(session_id="original", mcp_servers=["ask"] if private else []))
    run.bind_tool_context("root", "attempt")
    run.bind_input_recorder(record_input)
    try:
        with _check_plugin_launches(monkeypatch, private, expected=1):
            await run.start("fixture steering reservation", str(acp_peer))
            assert run.active_input_target is not None
    finally:
        (acp_peer / "release-steering").touch()
        await run.stop()


@pytest.mark.parametrize("private", [False, True], ids=["ordinary", "private"])
@pytest.mark.parametrize("location", ["host", "project"])
@pytest.mark.parametrize("payload", ["empty", "combined"])
async def test_plugins_do_not_require_per_file_mounts(acp_installation, monkeypatch, private, location, payload):
    boot, db, work, agent_id = acp_installation
    if private:
        _private_host(monkeypatch)
    _install_plugin(work, location, payload)
    async with boot() as (client, address), connect(address) as socket:
        for switch in (False, True):
            await db.update_agent(agent_id, mcp_servers=["ask"] if private else [],
                                  model="fixture-next" if switch else None, reasoning_effort="high" if switch else None)
            sid = await _conversation(client, work, agent_id)
            with _check_plugin_launches(monkeypatch, private, expected=2):
                for turn, method in enumerate(("session/new", "session/resume")):
                    offset = len(_wire(work))
                    await _send(socket, sid, f"root-{turn}", "fixture steer during invocation")
                    events = await _events(socket, lambda e: e.get("acp_subagent_invocation") or e.get("terminal"))
                    assert events[-1].get("acp_subagent_invocation"), events[-1]
                    assert (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
                    await _send(socket, sid, f"steer-{turn}", "Include this")
                    result = await _events(socket, lambda e: e["type"] == "result" and e.get("terminal"))
                    assert result[-1]["content"]["status"] == "success"
                    wire = _wire(work)[offset:]
                    prompts = [row for row in wire if "prompt" in row]
                    assert [row["prompt"] for row in prompts] == ["fixture steer during invocation", "Include this"]
                    assert prompts[0]["pid"] == prompts[1]["pid"]
                    methods = [row["method"] for row in wire if "method" in row and row["pid"] == prompts[0]["pid"]]
                    assert method in methods
                    if switch:
                        assert methods.index("session/set_config_option") < methods.index("session/prompt")


async def test_private_ask_view_preserves_unrelated_host_entries(acp_installation, monkeypatch):
    config = _private_host(monkeypatch)
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=["ask", "bg"])
    (config.parent / "GEMINI.md").write_text("Host instructions")
    (config.parent / "settings.json").write_text("{}")
    (config.parent / "new-extension").mkdir()
    original = json.dumps({"mcpServers": {key: {"command": "/usr/bin/false"} for key in ("ask", "bg", "other")}})
    (config / "mcp_config.json").write_text(original)
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "view", "fixture ask")
        question = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        mount, = [frame for frame in _wire(work) if "private_mcp_path" in frame]
        view = Path(mount["private_mcp_path"]).parent.parent
        links = {item.name for item in view.iterdir() if item.is_symlink()}
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        reply = await client.post(f"/api/sessions/{sid}/questions/{question['question_id']}/answer",
                                  json={"answers": [{"text": "Keep going"}]})
        assert reply.status_code == 200
        tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert tail[-1]["content"]["status"] == "success"
        assert detail["can_steer"]
        assert mount["native_mcp_names"] == ["ask", "other"]
        assert mount["acp_mcp_names"] == ["bg"]
        assert "GEMINI.md" in links and "config" not in links
        for name in ("settings.json", "new-extension"):
            assert name in links
        assert (config / "mcp_config.json").read_text() == original


@pytest.mark.parametrize("selection", ["empty", "ask", "installations", "resume"])
async def test_private_ask_and_empty_acp_parameters_preserve_run_routes(
    acp_installation, monkeypatch, selection,
):
    config = _private_host(monkeypatch)
    if selection == "ask":
        (config / "mcp_config.json").touch()
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=[] if selection == "empty" else ["ask"])
    owner = (await db.get_agent(agent_id))["user_id"]
    installations = ["abcdef-1", "123456-2"] if selection in {"installations", "resume"} else []
    (work / "trace-tool-guidance").touch()
    for account_id, key in enumerate(installations, start=1):
        await db.save_connector_installation(
            installation_id=key, user_id=owner, kind="github", auth_type="oauth", label=key,
            secret_encrypted="fixture", external_account_id=str(account_id), created_at="2026-01-01", scopes=["read"],
        )
        await db.set_owned_agent_connector(agent_id, key, True, owner)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        if selection == "resume":
            from server.wiki.registry import registry

            await _send(socket, sid, "first", "Hello")
            first = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert first[-1]["content"]["status"] == "success"
            await managers[0].await_session_execution(sid, timeout=5)
            vault = work.parent / "vault"
            vault.mkdir()
            registry.configure(owner, vault, agent_id)
        offset = len(_wire(work)) if selection == "resume" else 0
        await _send(socket, sid, "chat", "fixture steering reservation" if selection == "empty" else "fixture ask")
        events = await _events(socket, lambda event: event["type"] in {"question_request", "assistant_delta", "result"})
        run = managers[0].get_session(sid)._run.backend

        async def rejection(namespace, installation=None, transport=True):
            bearer = mint(sid, installation, owner, run_lease_id=run.run_lease_id, transport_only=transport)
            scope = verify(bearer, transport_only=transport)
            assert scope is not None
            return await scope_rejection_reason(scope, mcp_path=f"/mcp/{namespace}/mcp", transport_only=transport)

        try:
            assert (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
            assert await rejection("bg") == "unselected_mcp_route"
            assert await rejection("github", "abcdef-unselected") == "unselected_mcp_route"
            assert await rejection("ask", transport=False) == "wrong_credential_purpose"
            for key in installations:
                assert await rejection("github", key) is None
            if selection == "empty":
                assert await rejection("ask") == "unselected_mcp_route"
                assert not any("private_mcp_path" in frame for frame in _wire(work))
                (work / "release-steering").touch()
            else:
                assert await rejection("ask") is None
                mount, = [frame for frame in _wire(work)[offset:] if "acp_mcp_names" in frame]
                expected = ["github_123456", "github_abcdef"] if installations else []
                if selection == "resume":
                    assert await rejection("wiki") is None
                    assert managers[0].get_session(sid)._run.wiki_mode == "auto"
                    expected.append("wiki")
                    assert any(frame["pid"] == mount["pid"] and frame.get("method") == "session/resume"
                               for frame in _wire(work)[offset:])
                assert sorted(mount["acp_mcp_names"]) == expected
                qid = events[-1]["question_id"]
                reply = await client.post(f"/api/sessions/{sid}/questions/{qid}/answer",
                                          json={"answers": [{"text": "Keep going"}]})
                assert reply.status_code == 200
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == "success"
            opening, = [frame for frame in _wire(work)[offset:] if "prompt" in frame]
            launch, = [f for f in _wire(work)[offset:] if "guidance" in f and f["pid"] == opening["pid"]]
            assert launch["names"].count("ask") == (selection != "empty")
            assert ("mcp_ask_user" in launch["guidance"]) == (selection != "empty")
            eager, = [frame["eager_mcp"] for frame in _wire(work) if "eager_mcp" in frame and frame["pid"] == opening["pid"]]
            assert eager == (["wiki"] if selection == "resume" else [])
        finally:
            await managers[0].interrupt(sid)


@pytest.mark.parametrize("content", [b"", b"{", b" ", b'{"mcpServers":null}'])
async def test_acp_native_empty_mcp_file_has_no_route_conflicts(acp_installation, monkeypatch, content):
    # A fresh 1.5.31 installation creates a zero-byte mcp_config.json.
    config = _private_host(monkeypatch) / "mcp_config.json"
    config.write_bytes(content)
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=["bg"])
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "chat", "fixture steering reservation")
        try:
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            detail = (await client.get(f"/api/sessions/{sid}")).json()
            assert detail["can_steer"] == (content == b"")
            assert [frame["eager_mcp"] for frame in _wire(work) if "eager_mcp" in frame] == [
                ["bg"] if content == b"" else None
            ]
        finally:
            (work / "release-steering").touch()
        await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert config.read_bytes() == content


@pytest.mark.parametrize(("source", "key"), [("project", "ask"), ("project", "bg"), ("project", "other"),
                                             ("host", "bg"), ("host", "other")])
async def test_acp_keeps_chat_when_native_namespace_is_ambiguous(
    acp_installation, monkeypatch, source, key,
):
    config = _private_host(monkeypatch)
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=["ask", "bg"] if source == "project" else ["bg"])
    directory = work / ".agents" if source == "project" else config
    directory.mkdir(exist_ok=True)
    (directory / "servers.json").write_text(json.dumps({"mcpServers": {key: {"command": "/usr/bin/false"}}}))
    (directory / "mcp_config.json").symlink_to("servers.json")
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "chat", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        (work / "release-steering").touch()
        tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert tail[-1]["content"]["status"] == "success"
        assert detail["can_steer"] == (key == "other")
        if key != "other":
            assert detail["input_reason"] == detail["dispatch_state"]["input_reason"] == "assembly_mismatch"
        assert [frame["eager_mcp"] for frame in _wire(work) if "eager_mcp" in frame] == [
            ["bg"] if key == "other" else None
        ]


@pytest.mark.parametrize("private", [False, True], ids=["ordinary", "private"])
@pytest.mark.parametrize("scope", ["plain", "nested", "conflict", "unreadable", "appeared"])
async def test_acp_native_mcp_uses_only_discovered_project_sources(acp_installation, monkeypatch, private, scope):
    boot, db, outer, agent_id = acp_installation
    if private:
        _private_host(monkeypatch)
    await db.update_agent(agent_id, mcp_servers=["ask", "bg"] if private else ["bg"])
    inner = outer / "inner"
    work = inner / "app"
    work.mkdir(parents=True)
    if scope != "plain":
        for root in (outer, inner):
            subprocess.run(["git", "init", "-q", str(root)], check=True)
    conflict = json.dumps({"mcpServers": {"ask" if private else "bg": {"command": "/usr/bin/false"}}})
    outside = outer / ".agents/mcp_config.json"
    outside.parent.mkdir()
    outside.write_text(conflict)
    source = inner / "_agent/mcp_config.json"
    source.parent.mkdir()
    if scope == "unreadable":
        source.symlink_to("missing")
    elif scope != "appeared":
        source.write_text(conflict if scope in {"plain", "conflict"} else '{"mcpServers":{"other":{}}}')
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        for index, method in enumerate(("session/new", "session/resume")):
            offset = len(_wire(work))
            await _send(socket, sid, f"mcp-{index}", "fixture steering reservation")
            try:
                await _events(socket, lambda event: event["type"] == "assistant_delta")
                assert method in [f.get("method") for f in _wire(work)[offset:]]
                path = f"/api/sessions/{sid}"
                outside.write_text(conflict)
                eligible = scope in {"plain", "nested", "appeared"}
                assert (await client.get(path)).json()["can_steer"] == eligible
                if scope == "appeared":
                    source.write_text(conflict)
                    source.unlink()
                    assert not (await client.get(path)).json()["can_steer"]
            finally:
                (work / "release-steering").touch()
            tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail[-1]["content"]["status"] == "success"
            (work / "release-steering").unlink(missing_ok=True)


async def test_private_ask_expires_at_the_original_deadline_after_steer(
    acp_installation, monkeypatch,
):
    _private_host(monkeypatch, limit=3)
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager, = managers
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "original", "fixture steering private-ask")
        opening = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        pending, = manager.get_pending_questions(sid)
        deadline = pending.expires_at
        assert deadline is not None and pending.question_id == opening["question_id"]
        await _steer(manager, sid, "correction", "List jobs")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        current, = manager.get_pending_questions(sid)
        assert current is pending and current.expires_at == deadline
        tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert tail[-1]["content"]["status"] == "success"
        answer, = [event for event in tail if event["type"] == "question_answer"]
        assert answer["question_id"] == pending.question_id and answer["auto"]
        saved = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
        assert not saved["pending_questions"]
        settled, = [row for row in saved["messages"] if row["type"] == "question_answer"]
        resolution = settled["tool_input"]["question_resolution"]
        assert resolution["disposition"] == "expired"
        assert resolution["question_id"] == pending.question_id
        assert (resolution["request_id"], resolution["attempt_id"]) == (pending.request_id, pending.attempt_id)


@pytest.mark.parametrize("limit", [30, 0], ids=["http", "stdio"])
@pytest.mark.parametrize("correction", ["List jobs", "Stop", "Disconnect", "Reject"])
async def test_private_ask_keeps_original_question_during_steer(
    acp_installation, monkeypatch, limit, correction,
):
    config = _private_host(monkeypatch, limit)
    boot, db, work, agent_id = acp_installation
    monkeypatch.setenv("GEMINI_API_KEY", "agy-only")
    monkeypatch.setenv("GOOGLE_API_KEY", "agy-only")
    await db.update_agent(agent_id, mcp_servers=["ask", "bg"])
    original = json.dumps({"mcpServers": {name: {"command": "/usr/bin/false"} for name in ("ask", "bg", "other")}})
    (config / "mcp_config.json").write_text(original)
    managers, calls = [], []
    if correction == "Reject":
        reject = HarnessRun.try_reject_mcp_input

        def reject_input(run, input_id):
            accepted = reject(run, input_id)
            if accepted:
                (work / "input-revoked").touch()
            return accepted

        monkeypatch.setattr(HarnessRun, "try_reject_mcp_input", reject_input)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager, = managers
        register = manager.register_mcp_question_call

        def record(*args):
            call = register(*args)
            calls.append(call)
            return call

        monkeypatch.setattr(manager, "register_mcp_question_call", record)
        sid = await _conversation(client, work, agent_id)
        path = f"/api/sessions/{sid}"
        await _send(socket, sid, "main", "fixture steering private-ask")
        prefix = await _events(socket, lambda event: event["type"] in {"question_request", "result"})
        assert prefix[-1]["type"] == "question_request", prefix[-1]
        qid = prefix[-1]["question_id"]
        before, = (await client.get(path)).json()["pending_questions"]
        assert before["question_id"] == qid and bool(before["deadline"]) == bool(limit)
        if limit == 0:
            assert any(frame.get("relay_isolated") for frame in _wire(work))
        run = manager.get_session(sid)._run.backend
        gate = mcp_input_gate(calls[0].scope)
        assert gate is not None
        written = gate.input_written
        challenges = [gate.binding.challenge]

        def capture(owner, attempt, input_id, challenge=None):
            written(owner, attempt, input_id, challenge)
            challenges.append(challenge)

        monkeypatch.setattr(gate, "input_written", capture)
        try:
            receipt = await _steer(manager, sid, "correction", correction)
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            if correction != "Disconnect":
                assert (await client.get(path)).json()["pending_questions"] == [before]
                if correction in {"Stop", "Reject"}:
                    await _stop(socket, sid, prefix)
                else:
                    await socket.close()
                    assert (await client.get(path)).json()["pending_questions"] == [before]
                    reply = await client.post(f"{path}/questions/{qid}/answer",
                                              json={"answers": [{"text": "Approved fixture answer"}]})
                    assert reply.status_code == 200
            await manager.await_session_execution(sid, timeout=10)
        finally:
            if manager.get_pending_questions(sid):
                await manager.interrupt(sid)
        call, = calls
        assert gate.sealed
        assert len(challenges) == 2 and challenges[0] != challenges[1] and all(challenges)
        for challenge in challenges:
            assert await gate.permits(call.scope, challenge, "ask", "/mcp/ask/mcp", "user") is None
        if correction == "Reject":
            assert not gate.input_seen(receipt.request_id)
        await asyncio.wait_for(call.consumed.wait(), 5)
        assert call.pending.question_id == qid and call.pending.waiters_released.is_set()
        assert call.task.done() and call.error is None and run.retirement_state == "proven"
        saved = (await client.get(f"{path}?view=browser")).json()
        assert not saved["pending_questions"]
        questions = [row for row in saved["messages"] if row["type"].startswith("question_")]
        answered = correction == "List jobs"
        assert [row["type"] for row in questions] == ["question_request", "question_answer" if answered else "question_closed"]
        assert questions[-1]["tool_input"]["question_resolution"]["question_id"] == qid
        assert [row["content"] for row in saved["messages"] if row["role"] == "user" and row["type"] == "text"] == [
            "fixture steering private-ask", correction,
        ]
        frames = _wire(work)
        mount, = [frame for frame in frames if "private_mcp_path" in frame]
        assert mount["native_mcp_names"] == ["ask", "other"] and mount["acp_mcp_names"] == ["bg"]
        assert mount["native_ask_timeout"] == (300 if limit else -1)
        assert not Path(mount["private_mcp_path"]).parents[2].exists()
        assert (config / "mcp_config.json").read_text() == original
        prompts = [frame for frame in frames if "prompt" in frame]
        assert [frame["prompt"] for frame in prompts] == ["fixture steering private-ask", correction]
        assert len({frame["rpc"] for frame in prompts}) == 2
        assert {frame["pid"] for frame in prompts} == {mount["pid"]}
        results = [(frame["mcp"], frame["accepted"]) for frame in frames if "mcp" in frame]
        assert results[:2] == [("missing", False), ("invalid", False)]
        if correction == "Reject":
            assert results[2:4] == [("revoked", False), ("still active", True)]
        if answered:
            assert results[2:] == [("original", True), ("after answer", True)]
            assert "Approved fixture answer" in call.task.result()
        assert [frame["eager_mcp"] for frame in frames if "eager_mcp" in frame] == [["bg"]]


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
            assert any(event["type"] == "tool_patch" and "Approved fixture answer" in event["content"].get("raw_output", "")
                       for event in tail)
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
    original = json.dumps({"mcpServers": {name: {"command": "/usr/bin/false"} for name in ("other", "ask", "bg")}})
    native_config.write_text(original)
    monkeypatch.setenv("HOME", str(host))
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", ask_limit)
    monkeypatch.setattr(settings, "turn_max_seconds", overall_limit)
    if ask_limit == 15:
        materialize = AntigravityAskSettings.materialize

        def materialize_prepared(launch, argv, **options):
            # The private launcher owns a prepared executable independent of
            # how the ordinary invocation's argument list is rendered.
            return materialize(launch, [str(tmp_path / "unused-argv-entry"), *argv[1:]], **options)

        monkeypatch.setattr(AntigravityAskSettings, "materialize", materialize_prepared)
    require("mount")
    monkeypatch.setattr(settings, "antigravity_mcp_bwrap_binary", shutil.which("bwrap"))

    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "private-ask", "fixture ask")
        question = (await _events(socket, lambda event: event["type"] == "question_request"))[-1]
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        assert detail["input_action"] == detail["dispatch_state"]["input_action"] == "steer"
        assert detail["can_steer"]
        path = f"/api/sessions/{sid}/questions/{question['question_id']}/answer"
        reply = await client.post(path, json={"answers": [{"text": "One answer to the original tool"}]})
        assert reply.status_code == 200, reply.text
        tail = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert tail[-1]["content"]["status"] == "success"
        assert any(event["type"] == "tool_patch" and "One answer to the original tool" in event["content"].get("raw_output", "")
                   for event in tail)

    config, = [entry for entry in _wire(work) if "private_mcp_path" in entry]
    assert native_range[0] <= config["native_ask_timeout"] <= native_range[1]
    assert config["native_mcp_names"] == ["ask", "other"]
    assert "ask" not in config["acp_mcp_names"] and "bg" in config["acp_mcp_names"]
    assert native_config.read_text() == original
    assert not Path(config["private_mcp_path"]).exists()


@pytest.mark.parametrize("ending", [
    "late_cleanup", "stop_launch", "replace_executable", "application_deleted", "overlay_missing",
])
async def test_acp_private_ask_startup_retirement(acp_installation, tmp_path, monkeypatch, ending):
    boot, db, work, agent_id = acp_installation
    home = tmp_path / "host"
    (home / ".gemini/config").mkdir(parents=True)
    (home / ".gemini/config/.migrated").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    require("mount")
    wrapper = tmp_path / "bwrap"
    original = shutil.which("bwrap")
    wrapper.write_text(f"""#!{sys.executable}
import os
import sys
from pathlib import Path

Path("mount-entered").touch()
command = sys.argv[sys.argv.index("--") + 1:]
if {ending == "overlay_missing"}:
    # Run the mounted-side verifier without supplying the private overlay.
    os.execv(command[0], command)
os.execv({original!r}, [{original!r}, *sys.argv[1:]])
""")
    wrapper.chmod(0o700)
    monkeypatch.setattr(settings, "antigravity_mcp_bwrap_binary", str(wrapper))
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", 30)

    def record_fatal(code):
        raise RuntimeError(f"Unexpected service fail-stop {code}")

    monkeypatch.setattr(db.health, "_exit_process", record_fatal)
    parked = asyncio.get_running_loop().create_future()
    release = tmp_path / "release-scan"
    exit_observed = asyncio.Event()
    release_exit = asyncio.Event()
    spawn = asyncio.create_subprocess_exec
    wait_group_exit = run_module.wait_group_exit
    scan = (
        "import pathlib, runpy, sys, time\n"
        "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(.01)\n"
        "sys.argv[:] = sys.argv[2:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )

    async def park_launch(*argv, **kwargs):
        if not parked.done() and len(argv) >= 3 and str(argv[2]).endswith("/_agy_mcp_config.py"):
            process = await spawn(sys.executable, "-I", "-c", scan, str(release), *argv[2:], **kwargs)
            parked.set_result((process, Path(argv[3]).parent))
            return process
        return await spawn(*argv, **kwargs)

    async def hold_exit_proof(group, **kwargs):
        await wait_group_exit(group, **kwargs)
        if parked.done() and group == parked.result()[0].pid:
            exit_observed.set()
            await release_exit.wait()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", park_launch)
    if ending == "late_cleanup":
        monkeypatch.setattr(run_module, "wait_group_exit", hold_exit_proof)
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
        if ending == "application_deleted":
            owner = (await db.get_agent(agent_id))["user_id"]
            await db.save_application(app_id="mount-app", name="Mount app", app_dir=str(work), user_id=owner,
                                      session_id=sid, created_at="2026-12-01", updated_at="2026-12-01")
            confirm = AntigravityAskSettings.confirm_launch

            async def delete_at_launch(launch, process, admit):
                async def after_ready(permit):
                    await db.set_application_deletion("mount-app", {"phase": "retiring", "keep_files": True})
                    await admit(permit)

                await confirm(launch, process, after_ready)

            monkeypatch.setattr(AntigravityAskSettings, "confirm_launch", delete_at_launch)
        await _send(socket, sid, "private-start", "fixture response")
        second_turn = None
        try:
            process, private_dir = await asyncio.wait_for(asyncio.shield(parked), 5)
            if ending == "replace_executable":
                binary = Path(settings.antigravity_cli_binary)
                replacement = tmp_path / "replaced-agy"
                replacement.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath('replacement-ran').touch()\n")
                replacement.chmod(0o700)
                replacement.replace(binary)
                release.touch()
            elif ending in {"application_deleted", "overlay_missing"}:
                release.touch()
            else:
                assert await manager.interrupt(sid)
            if ending == "late_cleanup":
                await asyncio.wait_for(exit_observed.wait(), 2)
                assert private_dir.is_dir()
                other = work / "other"
                other.mkdir()
                second = await _conversation(client, other, agent_id)
                second_turn = asyncio.create_task(_turn(address, second, "other-start", "fixture response", match_request=True))
                assert db.health.cause is None and not manager.session_owner_failed(sid)
                other_result = (await second_turn)[-1]["content"]
                assert other_result["status"] == "success", other_result
                assert any(frame.get("native_mcp_names") == ["ask"] for frame in _wire(other))
                assert private_dir.is_dir()
                release_exit.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")
                                   and event.get("session_id") == sid)
            terminal = frames[-1]["content"]
            if ending == "replace_executable":
                assert terminal["status"] == "failed" and terminal["provider_code"] == "executable_changed"
            elif ending == "overlay_missing":
                assert terminal["status"] == "failed" and terminal["provider_code"] == "agy_mcp_settings_unavailable"
            elif ending == "application_deleted":
                assert terminal["status"] == "failed" and terminal["provider_code"] == "configuration_changed"
                assert "application no longer authorizes" in terminal["message"]
            else:
                assert terminal["status"] == "interrupted"
            await manager.await_session_execution(sid, timeout=3)
            assert process.returncode is not None and not process_groups.group_has_live_members_after_kill(process.pid)
            assert not private_dir.exists()
            if ending in {"overlay_missing", "application_deleted"}:
                assert (work / "mount-entered").exists()
            assert not (work / "replacement-ran").exists()
            assert not _wire(work)
            assert process.stdout.at_eof() and process.stderr.at_eof() and process.stdin.is_closing()
            assert db.health.cause is None and not manager.session_owner_failed(sid)
        finally:
            release.touch()
            release_exit.set()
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
    async with boot(mcp=False) as (client, address), connect(address) as socket:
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


async def test_acp_native_form_unicode_byte_limits(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "unicode", "fixture native typed form unicode limit")
            frames = await _events(socket, lambda event: event["type"] == "question_request"
                                   or event["type"] == "result" and event.get("terminal"))
            question = frames[-1]
            form = question["form"]
            assert form["message"].startswith("🐙")
            assert len(json.dumps([form["message"], form["requested_schema"]], ensure_ascii=False).encode()) == 16384
            url = f"/api/sessions/{sid}/questions/{question['question_id']}"
            content = {"approved": True, "amount": 0, "color": "2", "choices": ["x"], "note": ""}
            answer = {"version": 1, "kind": "acp_form", "action": "accept", "content": content}
            count, tail = divmod(16384 - len(json.dumps(answer).encode()), 4)
            note = "🐙" * count + "x" * tail
            content["note"] = note + "x"
            assert (await client.post(f"{url}/answer", json={"answers": answer})).status_code == 400
            assert (await client.get(f"{url}/result")).json()["state"] == "pending"
            assert not any("native_form_response" in entry for entry in _wire(work))
            content["note"] = note
            assert (await client.post(f"{url}/answer", json={"answers": answer})).status_code == 200
            tail_events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert tail_events[-1]["content"]["status"] == "success"
            reply, = [entry["native_form_response"] for entry in _wire(work) if "native_form_response" in entry]
            assert reply == {"action": "accept", "content": content}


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
            assert (await client.get(f"{url}/result", headers=agent_headers)).status_code == 401
            assert (await client.post(f"{url}/answer", json={"answers": submitted}, headers=agent_headers)).status_code == 401
            assert (await client.delete(url, headers=agent_headers)).status_code == 401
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
    ("invalid unicode", None, "unsupported_schema"),
    ("unicode overflow", None, "unsupported_schema"),
    ("oversized", None, "unsupported_schema"),
    ("sensitive", None, "sensitive_input"),
    ("authenticator code", None, "sensitive_input"),
    ("authorization code", None, "sensitive_input"),
    ("crlf default", None, "unsupported_schema"),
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
    async with boot(mcp=False) as (client, address):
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
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as database:
                stored = database.execute(
                    "SELECT type, content, tool_input, runtime_metadata FROM messages WHERE session_id = ?", (sid,),
                ).fetchall()
            assert any(kind == "result" for kind, *_ in stored)
            assert all(kind not in {"question_request", "question_answer"} for kind, *_ in stored)
            assert "fixture-sensitive-value" not in json.dumps(stored)
        fact, = [fact for row in saved if row["type"] == "result"
                 for fact in row["tool_input"]["native_response_evidence"]["current"]]
        assert fact.get("reason") == expected_reason
        if scenario == "missing scope":
            assert fact["session_id"] is None


@pytest.mark.parametrize("scenario", ["overflow outside schema", "wide integer outside schema", "invalid schema constant"])
async def test_acp_native_form_keeps_envelope_number_validation_strict(acp_installation, monkeypatch, scenario):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"elicitation": {"form": {}}})
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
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
