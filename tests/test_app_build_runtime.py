"""Application writers through SQLite, SessionOwner and a controlled Claude process."""

import asyncio
import json
import os
import threading
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from server import (
    app_backends,
    applications,
    bg_tasks,
    delegations,
    fork_git,
    fork_helpers,
)
from server.agent_manager import AgentManager
from server.applications import ApplicationManager
from server.config import settings
from server.deps import get_session_manager, get_user_manager, header_account_id
from server.harness import get_harness
from server.knowledge import capture, derive
from server.mcp_identity import McpScope
from server.routers import applications as route
from server.routers import bg_tasks as bg_route
from server.session_manager import ForkError
from server.sessions.runtime_types import QuotaExceeded
from server.sessions.submission import ReturnRefused
from tests.app_proxy import write_backend
from tests.claude_runtime import SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.session_fork_support import run_git, shared_writer
from tests.session_runtime import wait_dispatch_idle


@pytest.fixture
async def build(claude_runtime, tmp_path, monkeypatch):
    manager, db, seed, _, _ = claude_runtime
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "apps"))
    supervisor = app_backends.BackendSupervisor()
    monkeypatch.setattr(app_backends, "backend_supervisor", supervisor)
    monkeypatch.setattr(route, "backend_supervisor", supervisor)
    children = delegations.DelegationManager()
    children.bind(manager, db)
    monkeypatch.setattr(delegations, "delegation_manager", children)
    background = bg_tasks.BgTaskManager()

    async def discard(record):
        return ReturnRefused("source_withdrawn")

    background.bind(db, discard, manager._broadcast, session_mgr=manager)
    monkeypatch.setattr(bg_tasks, "bg_task_manager", background)
    monkeypatch.setattr(delegations, "bg_task_manager", background)
    apps = ApplicationManager()
    apps.bind(manager, db)
    monkeypatch.setattr(route, "_manager", apps)
    try:
        agent = await AgentManager(db).create_agent(name="Builder", backend="claude-code", user_id=seed.user_id)
        row = await apps.create_application(name="Demo", description="Demo site", agent_id=agent["id"])
        Path(row["app_dir"], "index.html").write_text("demo")
        await inputs(tmp_path, 1)
        await wait_dispatch_idle(manager, row["session_id"])
        async with asyncio.timeout(3):
            while (await apps.get_application(row["id"]))["status"] == "building":
                await asyncio.sleep(.01)
        yield apps, manager, row, supervisor
    finally:
        await background.shutdown()
        children.shutdown()
        apps.shutdown()
        await supervisor.shutdown()


@pytest.mark.parametrize("rewound", [False, True])
async def test_deleted_application_history_accepts_ordinary_input(build, tmp_path, rewound, monkeypatch):
    apps, manager, row, _ = build
    session = manager.get_session(row["session_id"])
    if rewound:
        session = await manager.fork_session(session.id, 0)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
        (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True}))
    await apps.delete_application(row["id"])
    assert session.app_id == row["id"]
    receipt = await manager.start_message(session.id, "Continue this conversation")
    result = await asyncio.wait_for(receipt.wait(), 4)
    assert result.outcome and result.outcome.status == "success", result
    assert not session.fork_needs_replay
    assert len(await inputs(tmp_path, 2)) == 2


@pytest.mark.parametrize("archive", [False, True])
async def test_shared_data_rewind_survives_archived_chat_deletion(build, live_backend, tmp_path, monkeypatch, archive):
    from server.routers.sessions import delete_session

    apps, manager, row, supervisor = build
    client, ping, directory = live_backend
    data = applications.data_dir_for(str(directory))
    chat = await manager.create_session(
        agent_id=row["agent_id"], name="App chat", working_dir=data, origin="app",
        app_id=row["id"], backend="claude-code",
    )
    await manager.db.append_message(session_id=chat.id, seq=0, role="user", type="text", content="Check data")
    chat.restore_message_state(1, 1, 0)
    shared = await manager.fork_session(chat.id, 0)
    assert "app_data_id" not in json.loads(shared.fork_metadata)
    await delete_session(manager, chat.id, user_id=row["user_id"], archived_only=True)
    assert await manager.db.get_session_binding(chat.id) is None
    assert await apps.resolve_writable_app_id(shared) is None
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True}))
    receipt = await manager.start_message(shared.id, "Read data again")
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
    await wait_dispatch_idle(manager, shared.id)
    assert not shared.fork_needs_replay
    if archive:
        await manager.archive_session(shared.id, replace=False)
        shared = await manager.unarchive_session(shared.id, row["user_id"])
    [stored] = await manager.db.load_sessions(session_id=shared.id)
    assert stored["app_role"] == "data" and stored["rewind_binding"] is None
    assert await apps.resolve_writable_app_id(shared) is None
    successor = await manager.fork_session(shared.id, 0, revert_files=True)
    assert successor.working_dir == data
    assert await apps.resolve_writable_app_id(successor) is None
    assert not supervisor.is_build_paused(row["id"])
    assert (await client.get(ping)).content == b"ok"
    assert (directory / "starts").read_text().splitlines() == ["started"]


async def test_delete_during_build_joins_writer_even_when_terminal_publication_is_pending(build, tmp_path):
    apps, manager, row, _ = build
    publishing, release = asyncio.Event(), asyncio.Event()

    async def hold_result(event):
        if event.get("session_id") == row["session_id"] and event.get("type") == "result" and event.get("terminal"):
            publishing.set()
            await release.wait()

    manager.on_broadcast("hold-app-terminal", hold_result)
    try:
        receipt, _, _ = await open_turn(manager, row, tmp_path)
        await asyncio.wait_for(apps.delete_application(row["id"]), 5)
        await asyncio.wait_for(publishing.wait(), 3)
        assert not Path(row["app_dir"]).exists()
    finally:
        release.set()
        manager.remove_broadcast("hold-app-terminal")
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "interrupted"


async def open_turn(manager, row, root):
    (root / "claude-plan.json").write_text(json.dumps({"hold": True}))
    receipt = await manager.start_message(row["session_id"], "Write files")
    frame = (await inputs(root, 2))[1]["input"]
    session = manager.get_session(row["session_id"])
    scope = McpScope(session.id, user_id=session.user_id, run_lease_id=session._run.backend.run_lease_id)
    return receipt, frame["uuid"], scope


def finish(root, input_id):
    inject(root, {"type": "result", "subtype": "success", "is_error": False, "session_id": SID,
                  "user_message_uuid": input_id, "result": "Done"})


async def test_background_writer_outlives_parent_and_serializes_http_and_chat(build, tmp_path):
    apps, manager, row, supervisor = build
    other = await shared_writer(manager, row)
    parent, token, scope = await open_turn(manager, row, tmp_path)
    session = manager.get_session(row["session_id"])
    command = "while [ ! -e release ]; do sleep .02; done; touch written"
    await bg_tasks.bg_task_manager.start_task(session_id=session.id, command=command, working_dir=row["app_dir"],
        scope=scope, owned_context=derive(capture(session, scope, prompt=command), command))
    finish(tmp_path, token)
    assert (await asyncio.wait_for(parent.wait(), 3)).outcome.status == "success"
    assert supervisor.is_build_paused(row["id"])
    # A correction submitted after Stop retains its priority while it waits
    # for the original background writer in the other session.
    await manager.interrupt(other.id)

    async def wait_for_writer(session_id, request_id):
        # Admission precedes the Owner's asynchronous App lookup. Establish
        # the order at the lease queue while the background writer holds it.
        while not any(w.session_id == session_id and w.request_id == request_id
                      for w in apps._write_waiters.get(row["id"], ())):
            await asyncio.sleep(.01)

    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[header_account_id] = lambda: row["user_id"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async with asyncio.timeout(2):
            direct = await manager.start_message(other.id, "Independent edit")
            await wait_for_writer(other.id, direct.request_id)
            response = await client.post(f"/api/applications/{row['id']}/build", json={"prompt": "Second edit"})
            assert response.status_code == 200, response.text
            assert response.json()["latest_build"]["state"] == "building"
            await wait_for_writer(session.id, response.json()["latest_build"]["request_id"])
        assert manager.dispatch_snapshot(other.id)["items"][0]["request_id"] == direct.request_id
        assert len(await inputs(tmp_path, 2)) == 2
        (tmp_path / "claude-plan.json").write_text(json.dumps({"save_input_history": True, "hold_before_history": True}))
        Path(row["app_dir"], "release").touch()
        try:
            first = (await inputs(tmp_path, 3))[2]["input"]
            assert Path(row["app_dir"], "written").exists()
            assert "Independent edit" in first["message"]["content"]
            assert len(await inputs(tmp_path, 3)) == 3
        finally:
            (tmp_path / "claude-plan.json").write_text("{}")
            (tmp_path / "claude-save-input").touch()
            result = await asyncio.wait_for(direct.wait(), 4)
            await wait_dispatch_idle(manager, session.id)
        assert result.outcome.status == "success"
        frames = await inputs(tmp_path, 4)
        assert len(frames) == 4
        assert "Second edit" in frames[3]["input"]["message"]["content"]
        assert not supervisor.is_build_paused(row["id"])


@pytest.mark.parametrize("case", ["completed", "cancel_running", "cancel_queued", "cancel_with_bg_return"])
async def test_child_writes_share_parent_until_retired(build, tmp_path, monkeypatch, case):
    _, manager, row, supervisor = build
    dm = delegations.delegation_manager
    await AgentManager(manager.db).create_agent(name="Helper", backend="claude-code", user_id=row["user_id"])
    parent, token, scope = await open_turn(manager, row, tmp_path)
    child_root = tmp_path / "child"
    child_root.mkdir()
    (child_root / "claude-plan.json").write_text(json.dumps({"hold": True}))
    harness = get_harness("claude-code")
    render = harness.profile.build_turn_argv

    def child_peer(context):
        args, options = render(context)
        return [*args[:3], str(child_root), *args[4:]], options

    check_quota = manager._check_turn_quota
    returning, resume = asyncio.Event(), asyncio.Event()
    cancellation = None

    async def hold_return(record):
        returning.set()
        await resume.wait()
        return await manager.deliver_bg_result(record)

    def queue_child(session):
        if session.origin == "delegation" and session._pending_queue:
            raise QuotaExceeded("Held at dispatch")
        check_quota(session)

    with monkeypatch.context() as patch:
        patch.setattr(harness, "profile", replace(harness.profile, build_turn_argv=child_peer))
        if case == "cancel_queued":
            patch.setattr(manager, "_check_turn_quota", queue_child)
        child = await dm.start_delegation(parent_session_id=scope.session_id, agent_name="Helper",
                                          request="Edit the same files", scope=scope)
        if case == "cancel_queued":
            assert manager.dispatch_snapshot(child.delegation_id)["items"]
        else:
            child_id = (await inputs(child_root, 1))[0]["input"]["uuid"]
        if case == "cancel_with_bg_return":
            session = manager.get_session(child.delegation_id)
            child_scope = McpScope(session.id, user_id=session.user_id, work_id=child.work_id,
                                   run_lease_id=session._run.backend.run_lease_id, wiki_task_id=session._run.wiki_task_id)
            command = "exec sleep 30"
            monkeypatch.setattr(bg_tasks.bg_task_manager, "_deliver_cb", hold_return)
            task = await bg_tasks.bg_task_manager.start_task(
                session_id=session.id, command=command, working_dir=row["app_dir"], scope=child_scope,
                owned_context=derive(capture(session, child_scope, prompt=command), command),
            )
        (tmp_path / "claude-plan.json").write_text("{}")
        finish(tmp_path, token)
        assert (await asyncio.wait_for(parent.wait(), 3)).outcome.status == "success"
        assert supervisor.is_build_paused(row["id"])
        successor = await manager.start_message(scope.session_id, "Next independent edit")
        assert manager.dispatch_snapshot(scope.session_id)["items"]
        if case == "completed":
            finish(child_root, child_id)
        elif case == "cancel_with_bg_return":
            cancellation = asyncio.create_task(dm.cancel_delegation(child.delegation_id))
        else:
            await asyncio.wait_for(dm.cancel_delegation(child.delegation_id), 4)
    try:
        if cancellation is not None:
            await asyncio.wait_for(returning.wait(), 4)
        assert (await asyncio.wait_for(successor.wait(), 5)).outcome.status == "success"
        if cancellation is not None:
            assert not cancellation.done()
            assert (await bg_tasks.bg_task_manager.get_task(task.id)).status == "cancelled"
    finally:
        resume.set()
        if cancellation is not None:
            await asyncio.wait_for(cancellation, 4)
    await dm.confirm_recording()
    assert child.state == ("completed" if case == "completed" else "cancelled")
    await wait_dispatch_idle(manager, scope.session_id)
    async with asyncio.timeout(3):
        while supervisor.is_build_paused(row["id"]):
            await asyncio.sleep(.01)


@pytest.fixture
async def live_backend(build, monkeypatch):
    _, manager, row, _ = build
    directory = Path(row["app_dir"])
    install = directory / "install.sh"
    install.write_text("#!/bin/sh\necho installed >> install.count\n")
    install.chmod(0o700)
    write_backend(directory, """
import http.server, os
from pathlib import Path
Path("starts").open("a").write("started\\n")
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
""")

    async def authorized(request, app_id):
        assert app_id == row["id"]
        return row

    monkeypatch.setattr(route, "_application_for_request", authorized)
    app = FastAPI()
    app.include_router(route.router)
    app.include_router(route.static_router)
    app.include_router(bg_route.router)
    monkeypatch.setattr(bg_route, "bg_task_manager", bg_tasks.bg_task_manager)
    app.dependency_overrides[get_session_manager] = lambda: manager
    token = await get_user_manager().issue_token(row["user_id"])
    ping = f"/apps/{row['id']}/api/ping"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Authorization": f"Bearer {token}"}) as client:
        assert (await client.get(ping)).content == b"ok"
        yield client, ping, directory


@pytest.fixture
def isolated_git_registry(live_backend, monkeypatch):
    # A failed execution deliberately stays registered. Restore the registry
    # before database teardown, after the real subprocess has been reaped.
    with monkeypatch.context() as patch:
        patch.setattr(fork_git, "_executions", {})
        yield


@pytest.mark.usefixtures("isolated_git_registry")
@pytest.mark.parametrize("failure", ["partial_record", "exit_proof"])
async def test_interrupted_rewind_requires_git_exit_proof_before_reopening(build, live_backend, monkeypatch, failure):
    _, manager, row, _ = build
    client, ping, directory = live_backend
    run_git(directory, "init", "-q")
    db = manager.db
    git, retire, observe = fork_helpers._git, fork_git._retire_git_process, db.observe_fork_revert
    resume = asyncio.Event()
    retiring = asyncio.get_running_loop().create_future()

    async def short_lookup(cwd, *args, **kwargs):
        return await git(cwd, *args, timeout=.15)

    async def hold_result(proc, stopping):
        result = await retire(proc, stopping)
        await resume.wait()
        if failure == "exit_proof":
            raise RuntimeError("lost Git exit proof")
        return result

    async def observe_retirement(state, observation):
        retiring.set_result(asyncio.current_task())
        if failure == "partial_record":
            raise OSError("partial record unavailable")
        return await observe(state, observation)

    monkeypatch.setattr(fork_git, "_retire_git_process", hold_result)
    monkeypatch.setattr(fork_git, "_RETIRE_TIMEOUT", .1)
    monkeypatch.setattr(fork_helpers, "_git", short_lookup)
    monkeypatch.setattr(db, "observe_fork_revert", observe_retirement)
    try:
        with pytest.raises(ForkError) as rejected:
            await manager.fork_session(row["session_id"], 0, revert_files=True)
        assert rejected.value.reason == "git_retirement_pending"
        task = await asyncio.wait_for(retiring, 3)
        await asyncio.wait({task}, timeout=.2)
        late = await client.get(ping)
    finally:
        resume.set()
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 4)
    assert late.status_code == 503
    if failure == "exit_proof":
        assert "Git execution" in manager.drain_blockers()
        assert (await client.get(ping)).status_code == 503
        assert (directory / "starts").read_text().splitlines() == ["started"]
    else:
        assert "Git execution" not in manager.drain_blockers()
        assert (await client.get(ping)).content == b"ok"
        assert (directory / "starts").read_text().splitlines() == ["started"] * 2


async def test_cancelled_rewind_cleanup_releases_parent_and_app(build, monkeypatch):
    _, manager, row, supervisor = build
    sid = row["session_id"]
    scanning, resume = threading.Event(), threading.Event()
    operation = asyncio.get_running_loop().create_future()

    def scan(path):
        scanning.set()
        assert resume.wait(5)
        return None

    def reject(*args, **kwargs):
        operation.set_result(asyncio.current_task())
        monkeypatch.setattr(applications, "_dependency_snapshot", scan)
        raise ValueError("Replay too large")

    monkeypatch.setattr(get_harness("claude-code"), "validate_replay", reject)
    rewind = asyncio.create_task(manager.fork_session(sid, 0, revert_files=True))
    try:
        command = await asyncio.wait_for(operation, 3)
        assert await asyncio.to_thread(scanning.wait, 2)
        command.cancel()
        await asyncio.sleep(0)
        command.cancel()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(rewind, 3)
    assert not supervisor.is_build_paused(row["id"])
    followup = await manager.start_message(sid, "Continue after failed rewind")
    assert (await asyncio.wait_for(followup.wait(), 4)).outcome.status == "success"


async def test_background_writer_releases_app_before_busy_return(build, live_backend, monkeypatch):
    _, manager, row, _ = build
    client, ping, directory = live_backend
    background = bg_tasks.bg_task_manager
    retrying, finish_return = asyncio.Event(), asyncio.Event()
    attempts, events = [], []

    async def busy(record):
        attempts.append(record.id)
        if len(attempts) == 1:
            return ReturnRefused("busy")
        retrying.set()
        await finish_return.wait()
        return ReturnRefused("source_withdrawn")

    async def observe(event):
        if event["type"] in ("bg_started", "bg_completed"):
            events.append(event["type"])

    manager.on_broadcast("observe-bg", observe)
    monkeypatch.setattr(background, "_deliver_cb", busy)
    monkeypatch.setattr(bg_tasks, "_TERM_GRACE_SECONDS", 1)
    sid = row["session_id"]
    # Only the redirected child can observe TERM after the shell exits.
    command = """
        (trap 'touch writing' TERM
         touch ready
         while [ ! -e release ]; do sleep .02; done
         touch written) >/dev/null 2>&1 &
        while [ ! -e ready ]; do sleep .02; done
        echo done
    """
    try:
        record = await background.start_task(session_id=sid, command=command, working_dir=str(directory))
        async with asyncio.timeout(3):
            while not (directory / "writing").exists():
                await asyncio.sleep(.01)
        assert (await client.get(ping)).status_code == 503
        assert not attempts
        (directory / "release").touch()
        await asyncio.wait_for(retrying.wait(), 4)
        assert (directory / "written").exists()
        assert events == ["bg_started", "bg_completed"]
        assert (await background.get_task(record.id)).stdout == "done\n"
        edit = await manager.start_message(sid, "Next edit")
        assert (await asyncio.wait_for(edit.wait(), 3)).outcome.status == "success"
        assert (await client.get(ping)).content == b"ok"
        stopping = asyncio.create_task(background.shutdown())
        await asyncio.sleep(0)
        assert not stopping.done()
    finally:
        (directory / "release").touch()
        finish_return.set()
        manager.remove_broadcast("observe-bg")
    await asyncio.wait_for(stopping, 3)
    assert attempts == [record.id, record.id]
    assert (await background.get_task(record.id)).delivery_disposition == "stopped"


async def test_account_background_and_build_exclude_each_other(build, live_backend, tmp_path):
    _, manager, row, supervisor = build
    client, ping, directory = live_backend
    sid = row["session_id"]
    url = f"/api/sessions/{sid}/bg-tasks"
    parent, token, _ = await open_turn(manager, row, tmp_path)
    try:
        refused = await client.post(url, json={"command": "touch forbidden"})
        assert refused.status_code == 409, refused.text
        assert (await client.get(url)).json() == []
    finally:
        (tmp_path / "claude-plan.json").write_text("{}")
        finish(tmp_path, token)
        await asyncio.wait_for(parent.wait(), 4)
        await wait_dispatch_idle(manager, sid)
    assert not (directory / "forbidden").exists()
    response = await client.post(url, json={"command": "while [ ! -e release ]; do sleep .02; done; touch written"})
    assert response.status_code == 201, response.text
    assert (await client.get(ping)).status_code == 503
    async with asyncio.timeout(2):
        edit = await client.post(f"/api/applications/{row['id']}/build", json={"prompt": "Next edit"})
    assert edit.status_code == 200, edit.text
    assert manager.dispatch_snapshot(sid)["items"][0]["request_id"] == edit.json()["latest_build"]["request_id"]
    assert len(await inputs(tmp_path, 2)) == 2
    (directory / "release").touch()
    await inputs(tmp_path, 3)
    assert (directory / "written").exists()
    await wait_dispatch_idle(manager, sid)
    assert not supervisor.is_build_paused(row["id"])
    assert (await client.get(ping)).content == b"ok"


@pytest.mark.parametrize("case", ["committed", "disconnect", "refused"])
async def test_http_build_retains_pause_until_admission_is_known(build, live_backend, tmp_path, monkeypatch, case):
    apps, manager, row, supervisor = build
    client, ping, directory = live_backend
    app_id, sid = row["id"], row["session_id"]
    parent, token, scope = await open_turn(manager, row, tmp_path)
    command = "while [ ! -e release ]; do sleep .02; done; touch written"
    caller = capture(manager.get_session(sid), scope, prompt=command)
    await bg_tasks.bg_task_manager.start_task(
        session_id=sid, command=command, working_dir=row["app_dir"], scope=scope, owned_context=derive(caller, command),
    )
    finish(tmp_path, token)
    assert (await asyncio.wait_for(parent.wait(), 4)).outcome.status == "success"
    await wait_dispatch_idle(manager, sid)
    lease = apps._write_leases[app_id]
    pause = supervisor._build_paused[app_id]
    admit = manager.db.admit_client_submission
    entered, resume = asyncio.Event(), asyncio.Event()
    attempted = []

    async def hold_admission(*args, **kwargs):
        attempted.append(args[3])
        if case == "refused":
            # Invalidate the brief, so the real transaction refuses the input.
            await manager.db.update_application(app_id, name="Changed before admission")
            entered.set()
            await resume.wait()
            return await admit(*args, **kwargs)
        result = await admit(*args, **kwargs)
        entered.set()
        await resume.wait()
        return result

    monkeypatch.setattr(manager.db, "admit_client_submission", hold_admission)
    build_request = asyncio.create_task(client.post(f"/api/applications/{app_id}/build", json={"prompt": "Next edit"}))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            saved = await manager.db.get_submission_for_request(sid, attempted[0])
            if case == "refused":
                assert saved is None
            else:
                assert saved["execution_state"] == "pending" and saved["receipt"]["accepted"]
            assert not manager.dispatch_snapshot(sid)["items"]
            if case == "disconnect":
                build_request.cancel()
                await asyncio.sleep(0)
            (directory / "release").touch()
            await lease.released.wait()
            assert (directory / "written").exists()
            late = await client.get(ping)
    finally:
        resume.set()
        await asyncio.wait_for(asyncio.gather(build_request, return_exceptions=True), 5)
    if case == "refused":
        assert build_request.result().status_code == 409
        assert await manager.db.get_submission_for_request(sid, attempted[0]) is None
        async with asyncio.timeout(3):
            while supervisor.is_build_paused(app_id):
                await asyncio.sleep(.01)
        assert len(await inputs(tmp_path, 2)) == 2
    else:
        if case == "disconnect":
            assert build_request.cancelled()
        else:
            assert build_request.result().status_code == 200
        frames = await inputs(tmp_path, 3)
        inherited = supervisor._build_paused.get(app_id) is pause
        finish(tmp_path, frames[-1]["input"]["uuid"])
        await wait_dispatch_idle(manager, sid)
        assert inherited
    assert late.status_code == 503
    assert (directory / "starts").read_text().splitlines() == ["started"]
    assert (await client.get(ping)).content == b"ok"
    assert (directory / "starts").read_text().splitlines() == ["started"] * 2


@pytest.mark.parametrize("case", ["parent", "shared", "account", "delegation", "archived_parent"])
async def test_last_background_exit_hands_pause_to_accepted_input_before_claim(
    build, live_backend, tmp_path, monkeypatch, case,
):
    apps, manager, row, supervisor = build
    client, ping, directory = live_backend
    app_id = row["id"]
    session = manager.get_session(row["session_id"])
    command = "while [ ! -e release ]; do sleep .02; done; touch written"
    if case == "account":
        response = await client.post(f"/api/sessions/{session.id}/bg-tasks", json={"command": command})
        assert response.status_code == 201, response.text
    else:
        parent, token, scope = await open_turn(manager, row, tmp_path)
        await bg_tasks.bg_task_manager.start_task(
            session_id=session.id, command=command, working_dir=row["app_dir"], scope=scope,
            owned_context=derive(capture(session, scope, prompt=command), command),
        )
        finish(tmp_path, token)
        assert (await asyncio.wait_for(parent.wait(), 4)).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)
    if case == "shared":
        session = await shared_writer(manager, row)
    elif case in {"delegation", "archived_parent"}:
        if case == "archived_parent":
            session = await shared_writer(manager, row)
        session = await manager.create_session(agent_id=row["agent_id"], name="Child writer", origin="delegation",
                                               parent_session_id=session.id, working_dir=row["app_dir"], backend="claude-code")
        if case == "archived_parent":
            await manager.archive_session(session.parent_session_id, replace=False)
    lease = apps._write_leases[app_id]
    pause = supervisor._build_paused[app_id]
    resolve = apps.resolve_writable_app_id
    loading, resume = asyncio.Event(), asyncio.Event()

    async def hold_lookup(target):
        result = await resolve(target)
        if target is session:
            loading.set()
            await resume.wait()
        return result

    monkeypatch.setattr(apps, "resolve_writable_app_id", hold_lookup)
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    try:
        async with asyncio.timeout(5):
            successor = await manager.start_message(session.id, "Next edit")
            await loading.wait()
            assert manager.dispatch_snapshot(session.id)["items"][0]["request_id"] == successor.request_id
            assert not apps._write_waiters.get(app_id)
            (directory / "release").touch()
            await lease.released.wait()
            assert (directory / "written").exists()
            late = await client.get(ping)
    finally:
        resume.set()
    frames = await inputs(tmp_path, 2 if case == "account" else 3)
    inherited = supervisor._build_paused.get(app_id) is pause
    finish(tmp_path, frames[-1]["input"]["uuid"])
    assert (await asyncio.wait_for(successor.wait(), 4)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert late.status_code == 503
    assert inherited
    assert (directory / "starts").read_text().splitlines() == ["started"]
    assert (await client.get(ping)).content == b"ok"
    assert (directory / "starts").read_text().splitlines() == ["started"] * 2


async def test_abandoned_account_launch_releases_reservation_for_next_build(build, live_backend, tmp_path):
    _, manager, row, supervisor = build
    client, ping, directory = live_backend
    sid = row["session_id"]
    url = f"/api/sessions/{sid}/bg-tasks"
    async with supervisor.get(row["id"]).lock:
        launch = asyncio.create_task(client.post(url, json={"command": "touch forbidden"}))
        try:
            async with asyncio.timeout(3):
                while not supervisor.is_build_paused(row["id"]):
                    await asyncio.sleep(.01)
                next_turn = await manager.start_message(sid, "Edit after cancellation")
        finally:
            launch.cancel()
            await asyncio.gather(launch, return_exceptions=True)
    assert launch.cancelled()
    assert (await asyncio.wait_for(next_turn.wait(), 5)).outcome.status == "success"
    await wait_dispatch_idle(manager, sid)
    assert (await client.get(url)).json() == []
    assert not (directory / "forbidden").exists()
    assert len(await inputs(tmp_path, 2)) == 2
    assert (await client.get(ping)).content == b"ok"


@pytest.mark.parametrize("source", ["shared", "direct", "iterate"])
async def test_successor_arriving_during_final_scan_keeps_proxy_closed(build, live_backend, tmp_path, monkeypatch, source):
    apps, manager, row, supervisor = build
    client, ping, directory = live_backend
    other = manager.get_session(row["session_id"])
    if source == "shared":
        other = await shared_writer(manager, row)
    first, token, _ = await open_turn(manager, row, tmp_path)
    pause = supervisor._build_paused[row["id"]]
    snapshot = applications._dependency_snapshot
    scanning, resume_scan = threading.Event(), threading.Event()
    retrying, resume_claim = asyncio.Event(), asyncio.Event()
    resolve = apps.resolve_writable_app_id

    def scan(path):
        scanning.set()
        assert resume_scan.wait(5)
        return snapshot(path)

    async def resolve_after_wakeup(session):
        app_id = await resolve(session)
        # A lookup may span release. Gate the actual return to the claimant.
        if session is other and row["id"] not in apps._write_leases:
            retrying.set()
            await resume_claim.wait()
        return app_id

    monkeypatch.setattr(applications, "_dependency_snapshot", scan)
    monkeypatch.setattr(apps, "resolve_writable_app_id", resolve_after_wakeup)
    finish(tmp_path, token)
    try:
        async with asyncio.timeout(4):
            while not scanning.is_set():
                await asyncio.sleep(.01)
            prompt = "Follow-up during scan"
            if source == "iterate":
                response = await client.post(f"/api/applications/{row['id']}/build", json={"prompt": prompt})
                assert response.status_code == 200
                request_id = response.json()["latest_build"]["request_id"]
            else:
                second = await manager.start_message(other.id, prompt)
                request_id = second.request_id
            saved = await manager.db.get_submission_for_request(other.id, request_id)
            assert saved["execution_state"] == "pending" and saved["receipt"]["accepted"]
            if source == "shared":
                while not apps._write_waiters.get(row["id"]):
                    await asyncio.sleep(.01)
            resume_scan.set()
            await retrying.wait()
            late = await client.get(ping)
    finally:
        resume_scan.set()
        resume_claim.set()
    assert (await asyncio.wait_for(first.wait(), 4)).outcome.status == "success"
    frame = (await inputs(tmp_path, 3))[2]["input"]
    assert supervisor._build_paused[row["id"]] is pause
    finish(tmp_path, frame["uuid"])
    if source != "iterate":
        assert (await asyncio.wait_for(second.wait(), 4)).outcome.status == "success"
    await wait_dispatch_idle(manager, other.id)
    assert late.status_code == 503
    assert (directory / "starts").read_text().splitlines() == ["started"]
    assert (await client.get(ping)).content == b"ok"
    assert (directory / "starts").read_text().splitlines() == ["started"] * 2


@pytest.mark.parametrize("case", ["same", "withdraw_again", "shared", "back_to_builder"])
async def test_withdrawal_scan_keeps_pause_for_accepted_replacement(
    build, live_backend, tmp_path, monkeypatch, case,
):
    apps, manager, row, _ = build
    client, ping, directory = live_backend
    sid = row["session_id"]
    first, token, _ = await open_turn(manager, row, tmp_path)
    shared_session = case in {"shared", "back_to_builder"}
    withdraw_again = case == "withdraw_again"
    if shared_session:
        other = await shared_writer(manager, row)
        sid = other.id
    queued = await manager.start_message(sid, "Withdraw this edit")
    if shared_session:
        async with asyncio.timeout(3):
            while not apps._write_waiters.get(row["id"]):
                await asyncio.sleep(.01)
    resolve = apps.resolve_writable_app_id
    snapshot = applications._dependency_snapshot
    scanning, resume_scan = threading.Event(), threading.Event()
    loading, resume_first = asyncio.Event(), asyncio.Event()
    replacing, resume_replacement = asyncio.Event(), asyncio.Event()

    def scan(path):
        scanning.set()
        assert resume_scan.wait(5)
        return snapshot(path)

    async def hold_lookup(session):
        app_id = await resolve(session)
        if row["id"] in apps._write_leases:
            return app_id
        if not loading.is_set():
            loading.set()
            await resume_first.wait()
        else:
            replacing.set()
            await resume_replacement.wait()
        return app_id

    monkeypatch.setattr(applications, "_dependency_snapshot", scan)
    monkeypatch.setattr(apps, "resolve_writable_app_id", hold_lookup)
    (tmp_path / "claude-plan.json").write_text("{}")
    finish(tmp_path, token)
    try:
        async with asyncio.timeout(5):
            await loading.wait()
            cancel = asyncio.create_task(manager.cancel_request(sid, queued.request_id))
            await asyncio.sleep(0)
            resume_first.set()
            assert await cancel
            assert (await queued.wait()).state == "withdrawn"
            while not scanning.is_set():
                await asyncio.sleep(.01)
            if case == "back_to_builder":
                sid = row["session_id"]
            replacement = await manager.start_message(sid, "Accepted while scanning")
            await replacing.wait()
            assert manager.dispatch_snapshot(sid)["items"][0]["request_id"] == replacement.request_id
            resume_scan.set()
            while (handoff := apps._pending_handoffs.get(row["id"])) and handoff.reopening:
                await asyncio.sleep(.01)
            late = await client.get(ping)
            if withdraw_again:
                second_cancel = asyncio.create_task(manager.cancel_request(sid, replacement.request_id))
                await asyncio.sleep(0)
    finally:
        resume_first.set()
        resume_scan.set()
        resume_replacement.set()
    assert (await first.wait()).outcome.status == "success"
    result = await asyncio.wait_for(replacement.wait(), 4)
    if withdraw_again:
        assert await second_cancel and result.state == "withdrawn"
        async with asyncio.timeout(3):
            while row["id"] in apps._pending_handoffs:
                await asyncio.sleep(.01)
    else:
        assert result.outcome.status == "success"
    await wait_dispatch_idle(manager, sid)
    assert late.status_code == 503
    assert (directory / "starts").read_text().splitlines() == ["started"]
    assert (await client.get(ping)).content == b"ok"
    assert (directory / "starts").read_text().splitlines() == ["started"] * 2


async def test_build_and_chat_commit_while_backend_stop_is_pending(build, live_backend, tmp_path):
    _, manager, row, supervisor = build
    client, _, _ = live_backend
    sid = row["session_id"]
    state = supervisor.get(row["id"])
    async with state.lock:
        async with asyncio.timeout(2):
            response = await client.post(f"/api/applications/{row['id']}/build", json={"prompt": "Edit"})
            assert response.status_code == 200, response.text
            first = response.json()["latest_build"]["request_id"]
            while not supervisor.is_build_paused(row["id"]):
                await asyncio.sleep(.01)
            direct = await manager.start_message(sid, "Direct follow-up")
            assert direct.accepted
            current = (await client.get(f"/api/applications/{row['id']}")).json()
            assert current["latest_build"]["request_id"] == direct.request_id != first
            assert manager.dispatch_snapshot(sid)["items"][0]["request_id"] == direct.request_id
            assert len(await inputs(tmp_path, 1)) == 1
    assert (await asyncio.wait_for(direct.wait(), 5)).outcome.status == "success"
    assert len(await inputs(tmp_path, 3)) == 3
    assert not supervisor.is_build_paused(row["id"])


@pytest.mark.parametrize("still_writing", [True, False])
async def test_shared_writer_invalidates_old_entry_observation(build, live_backend, tmp_path, monkeypatch, still_writing):
    apps, manager, row, _ = build
    client, _, directory = live_backend
    url = f"/api/applications/{row['id']}"
    before = (await client.get(url)).json()
    assert before["status"] == "ready"
    other = await shared_writer(manager, row)
    entered, resume = asyncio.Event(), asyncio.Event()
    store = manager.db.recheck_application_entry
    notices = []

    async def hold_missing(expected, fields, **kwargs):
        if fields["status"] == "failed":
            entered.set()
            await resume.wait()
        return await store(expected, fields, **kwargs)

    async def observe(event):
        if event.get("type") == "application_updated" and event["application_id"] == row["id"]:
            notices.append(event["application"]["status"])

    manager.on_broadcast("entry-status", observe)
    monkeypatch.setattr(manager.db, "recheck_application_entry", hold_missing)
    entry = directory / "index.html"
    entry.unlink()
    old = asyncio.create_task(apps.recheck_application_entry(row["id"]))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
        edit = await manager.start_message(other.id, "Restore the page")
        frame = (await inputs(tmp_path, 2))[1]["input"]
        entry.write_text("Restored")
        if not still_writing:
            finish(tmp_path, frame["uuid"])
            await wait_dispatch_idle(manager, other.id)
    finally:
        resume.set()
    stale = await asyncio.wait_for(old, 4)
    current = (await client.get(url)).json()
    if still_writing:
        finish(tmp_path, frame["uuid"])
    assert (await asyncio.wait_for(edit.wait(), 4)).outcome.status == "success"
    assert stale is None
    assert "failed" not in notices
    assert current["status"] == "ready" and current["error"] is None
    assert current["last_built_at"] == before["last_built_at"]
    assert current["latest_build"] == before["latest_build"]


async def test_unconfirmed_turn_reopens_current_files_once(build, live_backend, tmp_path):
    _, manager, row, supervisor = build
    client, ping, directory = live_backend
    receipt, token, _ = await open_turn(manager, row, tmp_path)
    assert (await client.get(ping)).status_code == 503
    assert (directory / "starts").read_text() == "started\n"
    (directory / "requirements.txt").write_text("example==1\n")
    async with manager.db.transaction(write=True) as tx:
        await tx.execute("CREATE TRIGGER reject_terminal BEFORE INSERT ON messages "
                         "WHEN NEW.terminal_request_id IS NOT NULL BEGIN SELECT RAISE(ABORT, 'refused'); END")
    finish(tmp_path, token)
    assert (await asyncio.wait_for(receipt.wait(), 4)).state == "unavailable"
    async with asyncio.timeout(4):
        while True:
            detail = (await client.get(f"/api/applications/{row['id']}")).json()
            if detail["status"] != "building":
                break
            await asyncio.sleep(.01)
    assert detail["status"] == "ready"
    assert detail["latest_build"]["state"] == "unconfirmed"
    assert detail["latest_build"]["request_id"] == receipt.request_id
    assert not supervisor.is_build_paused(row["id"])
    assert (directory / "starts").read_text() == "started\n"
    for _ in range(2):
        assert (await client.get(ping)).content == b"ok"
    assert (directory / "starts").read_text().splitlines() == ["started"] * 2
    assert (directory / "install.count").read_text().splitlines() == ["installed"] * 2


async def test_directory_alias_switch_installs_the_new_target_once(build, live_backend, tmp_path):
    _, manager, row, _ = build
    client, ping, directory = live_backend
    for name in ("first", "second"):
        target = directory / name
        target.mkdir()
        script = target / "install.sh"
        script.write_text(f"#!/bin/sh\necho {name} >> install.count\n")
        script.chmod(0o700)
    active = directory / "active"
    active.symlink_to("first")
    (directory / "install.sh").unlink()
    (directory / "install.sh").symlink_to("active/install.sh")
    receipt, token, _ = await open_turn(manager, row, tmp_path)
    active.unlink()
    active.symlink_to("second")
    finish(tmp_path, token)
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
    await wait_dispatch_idle(manager, row["session_id"])
    for _ in range(2):
        assert (await client.get(ping)).content == b"ok"
    assert (directory / "install.count").read_text().splitlines() == ["installed", "second"]


async def test_incomplete_source_scan_reinstalls_on_next_start(build, live_backend, tmp_path, monkeypatch):
    _, manager, row, _ = build
    client, ping, directory = live_backend
    deps = directory / "deps"
    deps.mkdir()
    manifest = deps / "requirements.txt"
    manifest.write_text("example==1\n")
    scandir = os.scandir
    denied = threading.Event()

    def restricted(path):
        # Known files remain accessible even when the directory cannot be listed.
        if isinstance(path, str) and os.path.realpath(path) == str(deps):
            denied.set()
            raise PermissionError(path)
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", restricted)
        receipt, token, _ = await open_turn(manager, row, tmp_path)
        finish(tmp_path, token)
        assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
        await wait_dispatch_idle(manager, row["session_id"])
    assert denied.is_set()
    assert (await client.get(ping)).content == b"ok"
    assert (directory / "install.count").read_text().splitlines() == ["installed"] * 2


async def test_large_project_cancel_keeps_install(build, live_backend, tmp_path):
    _, manager, row, _ = build
    client, ping, directory = live_backend
    for i in range(4100):
        (directory / f"asset-{i}").touch()
    receipt, _, _ = await open_turn(manager, row, tmp_path)
    assert await manager.interrupt(row["session_id"])
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "interrupted"
    await wait_dispatch_idle(manager, row["session_id"])
    assert (await client.get(ping)).content == b"ok"
    assert (directory / "install.count").read_text().splitlines() == ["installed"]
