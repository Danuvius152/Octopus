"""ACP fork and rewind install retained history under original authority."""

import asyncio
import json
import subprocess
import time
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server.db.transaction import Transaction
from server.harness import (
    antigravity_acp,
)
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.run import HarnessRun
from server.mcp_identity import (
    current_scope,
    scope_is_live,
)
from server.process_groups import group_exists
from server.sessions.fork_directory import fork_copy_root
from tests.agy_acp_support import (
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
    async with boot(mcp=False) as (client, address):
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
        async with boot(mcp=False) as (client, _):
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
    async with boot(managers.append, mcp=False) as (client, address):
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
    async with boot(managers.append, mcp=False) as (client, address):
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

    async with boot(managers.append, mcp=False) as (client, address), connect(address) as socket:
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
    async with boot(managers.append, mcp=False) as (client, address):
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
    async with boot(managers.append, mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
    async with boot(mcp=False) as (client, address):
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
