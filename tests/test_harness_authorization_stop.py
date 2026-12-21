"""Retirement completes when final spawn authorization never submits an OS process."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from websockets.asyncio.client import connect

from server.agent_manager import AgentManager
from server.config import settings
from server.harness import (
    EventParser,
    Harness,
    HarnessEvent,
    OneshotAdapter,
    ParseOutput,
    RunConfig,
    RuntimeProfile,
    get_harness,
)
from server.harness.driver import ArgvDriver
from server.harness.events import HarnessDeadlineExceeded
from server.mcp_identity import McpScope, close_work, scope_is_live
from server.session_manager import session_manager
from server.sessions.commands import process_command
from server.sessions.owner_questions import BeginQuestionAttempt, OwnerQuestions
from server.workspace import paths_for
from tests import test_live_account_authorization as live_authorization
from tests.agy_acp_support import _conversation, _events, _send, _turn
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.claude_runtime import inject, inputs
from tests.harness_profiles import process_profile
from tests.native_app_server import native_runtime as native_runtime
from tests.native_app_server import start_output
from tests.session_runtime import wait_dispatch_idle
from tests.websocket_client import connection, receipt_frame

accounts = live_authorization.accounts
client = live_authorization.client


async def check_native_stop(manager, session, frames):
    from server.deps import get_user_manager

    stale = next(f["dispatch_state"] for f in frames
                 if f.get("dispatch_state", {}).get("stop_target", {}).get("attempt_id"))
    current = manager.dispatch_snapshot(session.id)
    backend = session._run.backend
    scope = McpScope(session.id, user_id=session.user_id, run_lease_id=backend.run_lease_id)
    assert current["stop_target"]["attempt_id"] != stale["stop_target"]["attempt_id"]
    assert current["stop_target"]["request_id"] != stale["stop_target"]["request_id"]
    bearer = await get_user_manager().issue_token(session.user_id)
    async with connection(manager, bearer) as (incoming, outgoing, *_):
        for name, snapshot in (("stale", stale), ("current", current)):
            target = snapshot["stop_target"]
            command = {"type": "interrupt", "session_id": session.id, "client_command_id": name,
                       "generation": snapshot["generation"], "stop_target": target,
                       "request_id": target["request_id"], "attempt_id": target["attempt_id"]}
            await incoming.put({"type": "websocket.receive", "text": json.dumps(command)})
            reply = await receipt_frame(outgoing, "command_receipt")
            if name == "stale":
                assert not reply["accepted"] and reply["code"] == "stale_command"
                after = manager.dispatch_snapshot(session.id)
                assert after["stop_target"] == current["stop_target"] and not after["paused"]
                assert after["items"] == current["items"] and backend.admission_closed_at is None
                assert session._run.backend is backend and scope_is_live(scope)
            else:
                assert reply["accepted"]
    await wait_dispatch_idle(manager, session.id)
    assert manager.dispatch_snapshot(session.id)["paused"] and not scope_is_live(scope)


async def test_app_server_previous_attempt_cannot_seal_the_new_turn(native_runtime):
    manager, _, session, _, _, frames = native_runtime
    first = await manager.start_message(session.id, "First native request")
    assert (await asyncio.wait_for(first.wait(), 5)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    previous = frames.copy()
    await start_output(native_runtime)
    await check_native_stop(manager, session, previous)


async def test_acp_previous_attempt_cannot_seal_the_new_turn(acp_installation):
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (browser, address):
        sid = await _conversation(browser, work, agent_id)
        first = await _turn(address, sid, "first", "Hello")
        assert first[-1]["content"]["status"] == "success"
        async with connect(address) as socket:
            await _send(socket, sid, "next", "fixture root progress")
            await _events(socket, lambda f: f.get("dispatch_state", {}).get("activity", {}).get("last_activity_at"))
            await check_native_stop(managers[0], managers[0].get_session(sid), first)


async def test_correlated_stop_keeps_its_target_before_attempt_binding(claude_runtime, tmp_path, monkeypatch):
    manager, _, session, starts, _ = claude_runtime
    binding, release = asyncio.Event(), asyncio.Event()
    original = OwnerQuestions.handle

    async def hold_attempt(questions, command):
        if isinstance(command, BeginQuestionAttempt) and questions.owner.session is session:
            binding.set()
            await release.wait()
        return await original(questions, command)

    monkeypatch.setattr(OwnerQuestions, "handle", hold_attempt)
    request = await manager.start_message(session.id, "Stop before binding the first attempt")
    stop = None
    try:
        await asyncio.wait_for(binding.wait(), 3)
        stop = asyncio.create_task(process_command(manager, {
            "type": "interrupt", "session_id": session.id, "client_command_id": "stop-before-attempt",
            "request_id": request.request_id, "attempt_id": None,
            "generation": manager.dispatch_snapshot(session.id)["generation"],
        }, session.user_id))
        await asyncio.sleep(0)
        assert not stop.done()
    finally:
        release.set()
        if stop is not None:
            reply = await asyncio.wait_for(stop, 3)
    assert reply["accepted"]
    assert (await asyncio.wait_for(request.wait(), 3)).outcome.status == "interrupted"
    assert not starts and not (tmp_path / "claude-inputs.jsonl").exists()


async def test_empty_stop_cannot_revoke_an_idle_host_while_owner_storage_waits(claude_runtime, monkeypatch):
    manager, database, session, starts, _ = claude_runtime
    assert (await (await manager.start_message(session.id, "First request")).wait()).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    run = session._run.backend
    assert run is not None and run.is_alive()
    scope = McpScope(session.id, user_id=session.user_id, run_lease_id=run.run_lease_id)
    assert scope_is_live(scope)
    saving, release = asyncio.Event(), asyncio.Event()
    original = database.has_delivery_notice

    async def hold_notice(session_id, delivery_id):
        if delivery_id == "held-stop-barrier":
            saving.set()
            await release.wait()
        return await original(session_id, delivery_id)

    monkeypatch.setattr(database, "has_delivery_notice", hold_notice)
    notice = asyncio.create_task(manager.retain_result_notice(session.id, "held-stop-barrier", "A delivery notice"))
    stop = None
    try:
        await asyncio.wait_for(saving.wait(), 3)
        snapshot = manager.dispatch_snapshot(session.id)
        stop = asyncio.create_task(process_command(manager, {
            "type": "interrupt", "session_id": session.id, "client_command_id": "stop-held",
            "request_id": None, "attempt_id": None, "generation": snapshot["generation"],
            "revision": snapshot["revision"],
        }, session.user_id))
        await asyncio.sleep(0)
        assert not stop.done()
        assert scope_is_live(scope)
    finally:
        release.set()
        await asyncio.wait_for(notice, 3)
        if stop is not None:
            assert (await asyncio.wait_for(stop, 3))["code"] == "stale_command"
    assert scope_is_live(scope) and not manager.dispatch_snapshot(session.id)["paused"]
    followup = await manager.start_message(session.id, "A new request after Stop")
    assert (await asyncio.wait_for(followup.wait(), 3)).outcome.status == "success"
    assert len(starts) == 1


@pytest.mark.parametrize("while_binding", [False, True])
async def test_next_request_replaces_half_closed_claude_host(claude_runtime, tmp_path, monkeypatch, while_binding):
    manager, _, session, starts, _ = claude_runtime
    first = await manager.start_message(session.id, "Warm up a Claude connection")
    assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    original = session._run.backend
    assert original is not None and original.connection is not None
    binding, release = asyncio.Event(), asyncio.Event()
    handle = OwnerQuestions.handle

    async def hold_binding(questions, command):
        if isinstance(command, BeginQuestionAttempt) and questions.owner.session is session and not binding.is_set():
            binding.set()
            await release.wait()
        return await handle(questions, command)

    second = None
    if while_binding:
        monkeypatch.setattr(OwnerQuestions, "handle", hold_binding)
        second = await manager.start_message(session.id, "Use a new connection")
    try:
        if while_binding:
            await asyncio.wait_for(binding.wait(), 3)
        inject(tmp_path, {"__close_stdout": True})
        async with asyncio.timeout(3):
            while original.connection is not None:
                await asyncio.sleep(.01)
        assert original.is_alive()
    finally:
        release.set()
    if second is None:
        second = await manager.start_message(session.id, "Use a new connection")
    assert (await asyncio.wait_for(second.wait(), 3)).outcome.status == "success"
    await asyncio.wait_for(original.wait_retirement(), 3)
    records = await inputs(tmp_path, 2)
    assert len(starts) == len(records) == 2 and records[0]["pid"] != records[1]["pid"]


@pytest.mark.parametrize("after_write", [False, True], ids=["authorization", "drain"])
async def test_owner_stop_seals_claude_opening_while_owner_and_writer_wait(
    claude_runtime, tmp_path, monkeypatch, after_write,
):
    manager, database, session, _, _ = claude_runtime
    writing, release_write, left_drain = asyncio.Event(), asyncio.Event(), asyncio.Event()
    saving, release_save = asyncio.Event(), asyncio.Event()
    require_authority, has_notice = database.require_run_authority, database.has_delivery_notice
    drain = asyncio.StreamWriter.drain

    async def hold_write_authority(*args):
        await require_authority(*args)
        run = session._run.backend
        if run is not None and run.process_group_id is not None:
            writing.set()
            await release_write.wait()

    async def hold_first_drain(writer):
        if not writing.is_set():
            writing.set()
            try:
                await release_write.wait()
            finally:
                left_drain.set()
        await drain(writer)

    async def hold_notice(session_id, delivery_id):
        if delivery_id == "stop-while-saving":
            saving.set()
            await release_save.wait()
        return await has_notice(session_id, delivery_id)

    if after_write:
        (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
        monkeypatch.setattr(asyncio.StreamWriter, "drain", hold_first_drain)
    else:
        monkeypatch.setattr(database, "require_run_authority", hold_write_authority)
    monkeypatch.setattr(database, "has_delivery_notice", hold_notice)
    prompt = "Stop while waiting on the opening frame"
    request = await manager.start_message(session.id, prompt)
    notice = stop = None
    try:
        await asyncio.wait_for(writing.wait(), 3)
        run = session._run.backend
        assert run is not None
        assert request.execution is not None
        (attempt,) = request.execution.attempts
        original_input = run.capture_business_input()
        assert original_input.identity == (request.request_id, attempt.attempt_id)
        scope = McpScope(session.id, user_id=session.user_id, run_lease_id=run.run_lease_id)
        assert scope_is_live(scope) and run.input_may_have_run is after_write
        if after_write:
            (frame,) = await inputs(tmp_path, 1)
            assert frame["input"]["message"]["content"] == prompt
        notice = asyncio.create_task(manager.retain_result_notice(session.id, "stop-while-saving", "A delivery notice"))
        await asyncio.wait_for(saving.wait(), 3)

        stop = asyncio.create_task(manager.interrupt(session.id))
        await asyncio.sleep(0)
        assert not stop.done()
        assert not scope_is_live(scope)
        assert run.admission_closed_at is not None
        release_save.set()
        assert await asyncio.wait_for(stop, 3)
        completion = await asyncio.wait_for(request.wait(), 3)
        assert completion.request_id == request.request_id and completion.outcome.status == "interrupted"
        assert attempt.run_lease_id == run.run_lease_id
        assert await asyncio.wait_for(request.execution.wait_resources(), 3) == ("proven",)
        assert run.input_may_have_run is after_write
        if after_write:
            assert left_drain.is_set()
            assert len((tmp_path / "claude-inputs.jsonl").read_text().splitlines()) == 1
        else:
            assert not (tmp_path / "claude-inputs.jsonl").exists()
    finally:
        release_write.set()
        release_save.set()
        if notice is not None:
            await asyncio.wait_for(notice, 3)
        if stop is not None:
            assert await asyncio.wait_for(stop, 3)


class _Parser(EventParser):
    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        return ParseOutput(
            events=[HarnessEvent(type=obj["type"], raw=obj)],
            end_of_stream=obj["type"] == "result",
        )


def _profile(model: Path, marker: Path) -> RuntimeProfile:
    return RuntimeProfile(
        backend="authorization-test",
        binary=sys.executable,
        tools_prompt="",
        credential_style="env_secret",
        premature_exit_recovery=False,
        new_driver=lambda runtime: ArgvDriver(runtime, _Parser()),
        build_turn_argv=lambda context: (
            [sys.executable, "-u", str(model), str(marker)],
            {"cwd": context.working_dir},
        ),
        oneshot=OneshotAdapter.strict(lambda context: ([sys.executable], {}), lambda stdout: stdout),
    )


@pytest.mark.parametrize("invalidated_by", ["revocation", "deadline", "work", "stop"])
async def test_waiting_work_control_cannot_write_after_authority_expires(tmp_path, invalidated_by):
    class ControlDriver(ArgvDriver):
        input_in_argv = False

        def __init__(self, runtime: RuntimeProfile) -> None:
            super().__init__(runtime, _Parser())

        async def start_input(self, io, context):
            pass

        async def interrupt(self, io):
            connection = io.connection
            assert connection is not None
            await io.write_retirement_control(connection, b"cleanup\n")

    marker = tmp_path / "frames"
    model = tmp_path / "model.py"
    model.write_text(
        "import sys\n"
        "with open(sys.argv[1], 'w') as frames:\n"
        "    for frame in sys.stdin:\n"
        "        frames.write(frame)\n"
        "        frames.flush()\n"
        "        if frame == 'cleanup\\n':\n"
        "            print('{\"type\":\"result\"}', flush=True)\n"
        "            break\n"
    )
    entered, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    running = revoked = False
    authorizations = 0

    async def authorize():
        nonlocal authorizations
        if not running:
            return
        authorizations += 1
        if authorizations == 1:
            entered.set()
            await release.wait()
        if revoked:
            raise ValueError("Authorization revoked")

    work_id = uuid4().hex
    run = Harness(replace(_profile(model, marker), new_driver=ControlDriver)).create_run(
        RunConfig(authorize_spawn=authorize, work_id=work_id),
    )
    history = []

    async def record_history(identity, may_have_run):
        history.append((identity, may_have_run))

    run.bind_input_history_recorder(record_history)
    tasks = []
    try:
        await run.start("prompt", str(tmp_path))
        running = True
        scope = run.capture_business_input()

        async def queue_work():
            queued.set()
            await run.write_active_control(scope, b"queued work\n")

        tasks.append(asyncio.create_task(run.write_active_control(scope, b"first work\n")))
        await asyncio.wait_for(entered.wait(), 2)
        tasks.append(asyncio.create_task(queue_work()))
        await asyncio.wait_for(queued.wait(), 2)
        assert authorizations == 1
        if invalidated_by == "revocation":
            revoked = True
            expected_error = ValueError
        elif invalidated_by == "deadline":
            run.bind_turn_deadline(time.monotonic() - 1)
            expected_error = HarnessDeadlineExceeded
        else:
            if invalidated_by == "work":
                close_work(work_id)
            else:
                run.retire("user_stop")
            expected_error = RuntimeError
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)
        assert all(isinstance(result, expected_error) for result in results)

        await run.stop()
        assert marker.read_text() == "cleanup\n"
        assert not run.input_may_have_run
        assert all(not may_have_run for _, may_have_run in history)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await run.stop()


@pytest.mark.parametrize("cancellation", ["stop", "start-waiter", "authorization"])
async def test_stop_during_spawn_authorization_retires_without_spawning(
    tmp_path, monkeypatch, cancellation,
):
    entered, release = asyncio.Event(), asyncio.Event()
    marker = tmp_path / "model-started"
    model = tmp_path / "model.py"
    model.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text('started')\n"
        "print('{\"type\":\"result\"}', flush=True)\n"
    )
    dispatched = []
    processes = []
    original_spawn = asyncio.create_subprocess_exec

    async def observe_spawn(*argv, **kwargs):
        if str(model) in argv:
            dispatched.append(argv)
        process = await original_spawn(*argv, **kwargs)
        if str(model) in argv:
            processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)

    async def authorize_spawn():
        entered.set()
        await release.wait()
        if cancellation == "authorization":
            raise asyncio.CancelledError

    run = Harness(_profile(model, marker)).create_run(
        RunConfig(authorize_spawn=authorize_spawn),
    )
    sealed = asyncio.Event()
    run.bind_activity(lambda timestamp: None, on_end=lambda seal: sealed.set())
    starting = asyncio.create_task(run.start("prompt", str(tmp_path)))
    stopping = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if cancellation == "start-waiter":
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
        elif cancellation == "authorization":
            release.set()
            await asyncio.gather(starting, return_exceptions=True)
        stopping = asyncio.create_task(run.stop())
        await asyncio.wait_for(sealed.wait(), 2)
        assert not run.question_admission_open
        if cancellation != "authorization":
            assert not stopping.done()
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(starting, stopping, return_exceptions=True), 2,
        )
        assert dispatched == [], "Retired authorization submitted an OS spawn."
        assert not marker.exists()
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1] is None
        assert run.retirement_state == "proven"
        assert [event async for event in run.stream()] == []
        await run.stop()
    finally:
        release.set()
        await asyncio.gather(starting, *([stopping] if stopping else []), return_exceptions=True)
        await asyncio.gather(run.stop(), return_exceptions=True)
        for process in processes:
            if process.returncode is None:
                process.kill()
            await process.wait()


async def test_spawn_authorization_reads_account_and_credential_as_one_view(accounts, tmp_path, monkeypatch):
    from server.codex_login import codex_home_for
    from server.db.transaction import Transaction
    from server.routers import credentials

    database, owner = accounts["db"], accounts["owner"]["id"]
    monkeypatch.setattr(credentials, "_db", database)
    created = await accounts["http"].post("/api/credentials", headers=accounts["owner_headers"], json={
        "backend": "codex", "label": "Atomic authorization", "secret": "test-only",
    })
    assert created.status_code == 201, created.text
    credential_id = created.json()["id"]
    home = Path(codex_home_for(credential_id))
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text("{}")
    model = tmp_path / "atomic_authorization_model.py"
    marker = tmp_path / "authorized-effect"
    model.write_text(
        "import sys\nfrom pathlib import Path\nPath(sys.argv[1]).touch()\n"
        "print('{\"type\":\"turn.completed\",\"usage\":{}}',flush=True)\n"
    )
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, binary=sys.executable,
        build_turn_argv=lambda context: ([sys.executable, "-u", str(model), str(marker)], {"cwd": context.working_dir}),
    ))
    auth_task = disable_task = None
    owner_read, release, write_requested = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []
    create, fetch, transaction, spawn = harness.create_run, Transaction.fetch_one, database.transaction, asyncio.create_subprocess_exec

    def observe_authorization(config):
        check = config.authorize_spawn

        async def authorize():
            nonlocal auth_task
            auth_task = asyncio.current_task()
            await check()

        return create(replace(config, authorize_spawn=authorize))

    async def hold_account_read(tx, sql, parameters=()):
        row = await fetch(tx, sql, parameters)
        if (asyncio.current_task() is auth_task and "SELECT disabled_at FROM users" in sql
                and not owner_read.is_set()):
            owner_read.set()
            await release.wait()
        return row

    @asynccontextmanager
    async def observe_transaction(*, write, **kwargs):
        if write and asyncio.current_task() is disable_task:
            write_requested.set()
        async with transaction(write=write, **kwargs) as tx:
            yield tx

    async def observe_spawn(*argv, **kwargs):
        if str(model) in argv:
            order.append("spawn")
        return await spawn(*argv, **kwargs)

    async def disable():
        await database.update_user_field(owner, disabled_at="2026-10-22T00:00:00Z")
        order.append("disabled")

    monkeypatch.setattr(harness, "create_run", observe_authorization)
    monkeypatch.setattr(Transaction, "fetch_one", hold_account_read)
    monkeypatch.setattr(database, "transaction", observe_transaction)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)
    agent = await AgentManager(database).create_agent(name="Atomic authorization", user_id=owner,
                                                      backend="codex", credential_id=credential_id)
    session = await session_manager.create_session(agent["id"], "Atomic authorization", str(paths_for(owner).workspace))
    receipt = await session_manager.start_message(session.id, "Observe authorization ordering")
    try:
        await asyncio.wait_for(owner_read.wait(), 3)
        disable_task = asyncio.create_task(disable())
        await asyncio.wait_for(write_requested.wait(), 3)
        release.set()
        await asyncio.wait_for(disable_task, 5)
        completion = await asyncio.wait_for(receipt.wait(), 5)
        assert "disabled" in order
        assert order != ["disabled", "spawn"], "Account revocation committed between authorization reads but spawn was still submitted"
        if "spawn" in order:
            assert order == ["spawn", "disabled"]
            assert marker.exists()
        else:
            assert completion.outcome.status == "failed" and not marker.exists()
    finally:
        release.set()
        if disable_task is not None:
            await asyncio.gather(disable_task, return_exceptions=True)


async def test_session_stopped_during_spawn_authorization_can_run_again_without_holding_quota(
    accounts, tmp_path, monkeypatch,
):
    entered, release = asyncio.Event(), asyncio.Event()
    marker = tmp_path / "model-starts.jsonl"
    model = tmp_path / "session_model.py"
    model.write_text(
        "import json,sys\n"
        "from pathlib import Path\n"
        "with Path(sys.argv[1]).open('a') as record:\n"
        "    record.write(json.dumps({'prompt':sys.argv[2]})+'\\n')\n"
        "print(json.dumps({'type':'thread.started','thread_id':'authorization-thread'}),flush=True)\n"
        "print(json.dumps({'type':'item.completed','item':{'id':'reply','type':'agent_message','text':'A fresh request succeeded.'}}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':{}}),flush=True)\n"
    )

    def argv(context):
        return [sys.executable, "-u", str(model), str(marker), context.prompt], {
            "cwd": context.working_dir,
        }

    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", process_profile(
        harness.profile, binary=sys.executable, build_turn_argv=argv,
    ))
    original_create_run = harness.create_run
    gated = False

    def create_run(config=None):
        nonlocal gated
        if not gated:
            gated = True
            assert config is not None and config.authorize_spawn is not None
            original_authorization = config.authorize_spawn

            async def authorize_spawn():
                entered.set()
                await release.wait()
                await original_authorization()

            config = replace(config, authorize_spawn=authorize_spawn)
        return original_create_run(config)

    # Gate the public RunConfig callback while preserving real owner authorization.
    monkeypatch.setattr(harness, "create_run", create_run)
    monkeypatch.setattr(settings, "max_concurrent_turns_per_user", 1)
    dispatched, processes = [], []
    original_spawn = asyncio.create_subprocess_exec

    async def observe_spawn(*argv, **kwargs):
        if str(model) in argv:
            dispatched.append(argv)
        process = await original_spawn(*argv, **kwargs)
        if str(model) in argv:
            processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)
    owner = accounts["owner"]["id"]
    agent = await AgentManager(accounts["db"]).create_agent(
        name="Authorization retirement", user_id=owner, backend="codex",
    )
    session = await session_manager.create_session(
        agent["id"], "Stop final authorization", str(paths_for(owner).workspace), backend="codex",
    )
    peer = await session_manager.create_session(
        agent["id"], "Reuse the released quota", str(paths_for(owner).workspace), backend="codex",
    )

    async def wait_for_quota_release():
        while session_manager.running_turns_for(owner):
            await asyncio.sleep(0.005)

    try:
        first = await session_manager.start_message(session.id, "Stop me before the OS spawn.")
        assert first.accepted
        await asyncio.wait_for(entered.wait(), 3)
        run = session._run.backend
        assert run is not None and run.question_admission_open
        assert session_manager.running_turns_for(owner) == 1
        assert await session_manager.interrupt(session.id)
        async with asyncio.timeout(2):
            while run.question_admission_open:
                await asyncio.sleep(0.005)
        release.set()
        assert (await asyncio.wait_for(first.wait(), 3)).outcome.status == "interrupted"
        await asyncio.wait_for(wait_for_quota_release(), 3)
        assert run.retirement_state == "proven"
        assert dispatched == []
        assert not marker.exists()

        next_prompt = "A new request in the interrupted session."
        next_receipt = await session_manager.start_message(session.id, next_prompt)
        assert next_receipt.accepted
        assert (await asyncio.wait_for(next_receipt.wait(), 5)).outcome.status == "success"
        await asyncio.wait_for(wait_for_quota_release(), 3)

        peer_prompt = "Another session may use the only account slot."
        peer_receipt = await session_manager.start_message(peer.id, peer_prompt)
        assert peer_receipt.accepted
        assert (await asyncio.wait_for(peer_receipt.wait(), 5)).outcome.status == "success"
        await asyncio.wait_for(wait_for_quota_release(), 3)
        assert [json.loads(line) for line in marker.read_text().splitlines()] == [
            {"prompt": next_prompt}, {"prompt": peer_prompt},
        ]
        assert len(dispatched) == 2
    finally:
        release.set()
        await asyncio.gather(session_manager.drain_turns(), return_exceptions=True)
        for process in processes:
            if process.returncode is None:
                process.kill()
            await process.wait()
