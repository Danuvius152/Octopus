"""ACP launch configuration, model discovery, and authorized fork and rewind."""

import asyncio
import json
import shutil
import subprocess
import time
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server import fork_git, fork_helpers
from server.agent_memory import agent_memory_dir
from server.config import settings
from server.db.base import DatabaseBusy
from server.db.transaction import Transaction
from server.harness import (
    HarnessOneshotError,
    OneShotContext,
    antigravity_acp,
    get_harness,
)
from server.harness import harness as harness_module
from server.harness import run as run_module
from server.harness.antigravity_acp import AntigravityDriver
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
from server.process_groups import group_exists
from server.sessions import owner_runtime
from server.sessions.fork_directory import fork_copy_root
from server.users import UserManager
from tests.accounts import create_account
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _conversation,
    _events,
    _rewind_at_latest_user,
    _send,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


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
