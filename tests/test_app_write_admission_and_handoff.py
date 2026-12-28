"""Cross-session write admission and backend handoff."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.agent_manager import AgentManager
from server.app_backends import (
    ABSENT,
    RUNNING,
    STOPPED,
    BackendPauseError,
    BackendState,
    BackendSupervisor,
    BackendTarget,
    BackendUse,
)
from server.applications import (
    ApplicationError,
    ApplicationManager,
    _dependency_snapshot,
)
from server.bg_tasks import bg_task_manager
from server.config import settings
from server.database import Database
from server.delegations import DelegationRunState, _RoundPublication, delegation_manager
from server.session_manager import SessionManager
from tests.accounts import create_account
from tests.completion_models import CompletionModels


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def apps_root(tmp_path, monkeypatch):
    root = tmp_path / "applications"
    monkeypatch.setattr(settings, "applications_dir", str(root))
    return root


@pytest.fixture
async def db(tmp_path, stable_test_master_key, initialize_without_message_prewarm):
    database = Database(":memory:")
    await initialize_without_message_prewarm(database)
    await create_account(database, extra_roots=[tmp_path])
    yield database
    await database.close()


@pytest.fixture
async def mgr(db):
    manager = SessionManager()
    await manager.initialize(db)
    yield manager


@pytest.fixture
async def am(mgr, db, apps_root):
    manager = ApplicationManager()
    manager.bind(session_mgr=mgr, db=db)
    yield manager
    manager.shutdown()


@pytest.fixture
def sent(mgr, monkeypatch):
    models = CompletionModels()
    calls: list[tuple[str, str]] = []

    async def fake_start_message(session_id, prompt, attachment_ids=None, *, source, **kwargs):
        calls.append((session_id, prompt))
        return await models.start_message(mgr, session_id, prompt, source=source, **kwargs)

    monkeypatch.setattr(mgr, "start_message", fake_start_message)
    return calls


async def _make_app(am: ApplicationManager, db: Database, name: str = "Handoff App", *, sent=None) -> dict:
    del sent
    owner = await db.get_system_agent()
    agent = await AgentManager(db).create_agent(name=f"{name} Agent", user_id=owner["user_id"])
    row = await am.create_application(name=name, description="Write admission test", agent_id=agent["id"])
    Path(row["app_dir"], "index.html").write_text("<h1>v1</h1>")
    return row


async def test_resolve_writable_app_id_rules(am, db, mgr, sent):
    row = await _make_app(am, db, "Resolve Rules", sent=sent)
    app_id = row["id"]
    builder = mgr.get_session(row["session_id"])
    assert builder is not None
    assert await am.resolve_writable_app_id(builder) == app_id

    # app <-> agent conversations must never serialize with or pause the backend.
    app_conv = await mgr.create_session(
        agent_id=row["agent_id"],
        name="App chat",
        working_dir=row["app_dir"],
        origin="app",
        app_id=app_id,
    )
    assert await am.resolve_writable_app_id(app_conv) is None

    # Shared-dir rewind fork inherits app_id; copy-dir fork does not.
    shared_fork = SimpleNamespace(
        id="sf1", origin="fork", app_id=app_id, user_id=row["user_id"], parent_session_id=builder.id,
        working_dir=row["app_dir"],
    )
    copy_fork = SimpleNamespace(
        id="cf1", origin="fork", app_id=None, user_id=row["user_id"], parent_session_id=builder.id,
    )
    assert await am.resolve_writable_app_id(shared_fork) == app_id
    assert await am.resolve_writable_app_id(copy_fork) is None

    # Delegation chains inherit their root App, while delegations from origin="app" do not.
    child_from_builder = SimpleNamespace(
        id="d1", origin="delegation", app_id=None, user_id=row["user_id"], parent_session_id=builder.id,
    )
    child_from_app_conv = SimpleNamespace(
        id="d2", origin="delegation", app_id=None, user_id=row["user_id"], parent_session_id=app_conv.id,
    )
    assert await am.resolve_writable_app_id(child_from_builder) == app_id
    assert await am.resolve_writable_app_id(child_from_app_conv) is None


async def test_cross_session_serialization_and_parallel_other_app(am, db, mgr, sent):
    app_a = await _make_app(am, db, "App A", sent=sent)
    app_b = await _make_app(am, db, "App B", sent=sent)
    sess_a1 = mgr.get_session(app_a["session_id"])
    sess_a2 = await mgr.create_session(
        agent_id=app_a["agent_id"],
        name="Iterate A2",
        working_dir=app_a["app_dir"],
        origin="application",
        app_id=app_a["id"],
    )
    sess_b1 = mgr.get_session(app_b["session_id"])
    assert sess_a1 and sess_b1

    h1 = am.try_claim_write_turn(app_a["id"], sess_a1, "req-1", "work-1")
    assert h1 is not None

    # Another independent session on App A is blocked.
    h2_blocked = am.try_claim_write_turn(app_a["id"], sess_a2, "req-2", "work-2")
    assert h2_blocked is None

    # Another App runs in parallel.
    hb = am.try_claim_write_turn(app_b["id"], sess_b1, "req-b1", "work-b1")
    assert hb is not None

    # Releasing A1 unblocks A2.
    await am.release_write_holder(h1)
    h2 = am.try_claim_write_turn(app_a["id"], sess_a2, "req-2", "work-2")
    assert h2 is not None
    await am.release_write_holder(h2)
    await am.release_write_holder(hb)


async def test_same_round_delegation_and_bg_task_prevent_premature_release(am, db, mgr, sent, monkeypatch):
    row = await _make_app(am, db, "Child Work", sent=sent)
    builder = mgr.get_session(row["session_id"])
    assert builder is not None

    from server import app_backends

    reopens = []
    orig_reopen = app_backends.backend_supervisor.reopen_after_build
    monkeypatch.setattr(
        app_backends.backend_supervisor,
        "reopen_after_build",
        lambda app_id, app_dir, **kw: (reopens.append(app_id), orig_reopen(app_id, app_dir, **kw)),
    )
    monkeypatch.setattr(delegation_manager, "db", db)
    monkeypatch.setattr(bg_task_manager, "_db", db)

    holder = am.try_claim_write_turn(row["id"], builder, "req-root", "work-root")
    assert holder is not None
    await am.prepare_write_lease(holder)

    # Register a running child delegation round under work-root.
    child_rec = DelegationRunState(
        delegation_id="child-sess",
        parent_session_id=builder.id,
        target_agent_id=row["agent_id"],
        target_agent_name="Helper",
        request="check",
        work_id="work-child",
        _publication=_RoundPublication(delegation_manager._publications.create_scope("work-child")),
        parent_work_id="work-root",
        state="running",
    )
    delegation_manager._rounds["work-child"] = child_rec
    try:
        # Child inherits lease without self-deadlock.
        child_sess = SimpleNamespace(id="child-sess", _pending_queue=[])
        child_holder = am.try_claim_write_turn(row["id"], child_sess, "req-child", "work-child")
        assert child_holder is not None
        assert child_holder.is_root is False

        # Independent turn cannot enter while parent or child holds the lease.
        assert am.try_claim_write_turn(row["id"], builder, "req-next", "work-next") is None

        # Even after parent releases, active child delegation keeps backend paused.
        await am.release_write_holder(holder)
        assert row["id"] in am._write_leases
        assert reopens == []

        # Child execution finishes, but round state is still running -> still held.
        await am.release_write_holder(child_holder)
        assert row["id"] in am._write_leases
        assert reopens == []

        # Simulate active bg_task under work-child.
        bg_task_manager._running["bg1"] = SimpleNamespace(record=SimpleNamespace(work_id="work-child"))
        child_rec.state = "completed"
        delegation_manager._notify_work_retired("work-child")
        await asyncio.sleep(0)
        assert row["id"] in am._write_leases
        assert reopens == []

        # Retiring bg_task finally releases lease and reopens backend once.
        bg_task_manager._running.pop("bg1", None)
        bg_task_manager._notify_work_retired("work-child")
        async with asyncio.timeout(2):
            while row["id"] in am._write_leases:
                await asyncio.sleep(0.01)
        assert reopens == [row["id"]]
    finally:
        delegation_manager._rounds.pop("work-child", None)
        bg_task_manager._running.pop("bg1", None)


async def test_pre_schedule_withdrawal_never_pauses_backend(am, db, mgr, sent, monkeypatch):
    from server import app_backends

    row = await _make_app(am, db, "Withdraw App", sent=sent)
    builder = mgr.get_session(row["session_id"])
    assert builder is not None
    pauses = []
    reopens = []
    monkeypatch.setattr(app_backends.backend_supervisor, "pause_for_build", lambda *a, **kw: pauses.append(a))
    monkeypatch.setattr(app_backends.backend_supervisor, "reopen_after_build", lambda *a, **kw: reopens.append(a))

    # Claiming turn without prepare_write_lease (e.g. withdrawn before claim_input)
    # must never touch the backend.
    holder = am.try_claim_write_turn(row["id"], builder, "req-w", "work-w")
    assert holder is not None
    await am.release_write_holder(holder)
    assert pauses == []
    assert reopens == []
    assert row["id"] not in am._write_leases


async def test_deferred_install_invalidation_and_consecutive_handoff(am, db, mgr, sent, monkeypatch):
    from server import app_backends

    row = await _make_app(am, db, "Deps App", sent=sent)
    app_dir = Path(row["app_dir"])
    for i in range(4100):
        (app_dir / f"asset-{i}").touch()
    _write_exec(app_dir / "install.sh", "#!/bin/sh\nexit 0\n")
    _write_exec(app_dir / "start.sh", "#!/bin/sh\nsleep 30\n")
    builder = mgr.get_session(row["session_id"])
    assert builder is not None

    sup = app_backends.backend_supervisor
    st = BackendState(app_id=row["id"], app_dir=str(app_dir), state=STOPPED, installed=True)
    sup._backends[row["id"]] = st
    try:
        # 1. Pure Q&A turn (no file changes) keeps installed=True.
        h1 = am.try_claim_write_turn(row["id"], builder, "r1", "w1")
        assert h1 is not None
        await am.prepare_write_lease(h1)
        assert sup.is_build_paused(row["id"])
        await am.release_write_holder(h1)
        assert not sup.is_build_paused(row["id"])
        assert st.installed is True

        # 2. Consecutive queued turns keep backend paused between turns and
        #    invalidate install.sh ONCE after the last turn finishes.
        reopens = []
        orig_reopen = sup.reopen_after_build
        monkeypatch.setattr(
            sup, "reopen_after_build",
            lambda app_id, d, **kw: (reopens.append(kw["invalidate_install"]), orig_reopen(app_id, d, **kw)),
        )
        h2 = am.try_claim_write_turn(row["id"], builder, "r2", "w2")
        assert h2 is not None
        await am.prepare_write_lease(h2)
        first_token = h2.lease.pause_token
        (app_dir / "install.sh").write_text("#!/bin/sh\n# changed\nexit 0\n")
        os.chmod(app_dir / "install.sh", 0o755)

        # Simulate Turn 3 waiting in queue when Turn 2 releases.
        builder._pending_queue.append(SimpleNamespace(request_id="r3", operation="message", source="human", work_id="w3"))
        am._enqueue_write_waiter(row["id"], builder, "r3", "w3")
        await am.release_write_holder(h2)
        assert sup.is_build_paused(row["id"])
        assert reopens == []

        # Turn 3 claims the handoff without restarting/re-pausing.
        h3 = am.try_claim_write_turn(row["id"], builder, "r3", "w3")
        assert h3 is not None
        assert h3.lease.pause_token is first_token
        builder._pending_queue.clear()
        await am.release_write_holder(h3)
        assert not sup.is_build_paused(row["id"])
        assert reopens == [True]
        assert st.installed is False
    finally:
        sup._backends.pop(row["id"], None)
        sup._build_paused.pop(row["id"], None)


async def test_pause_aborts_ordinary_use_and_respects_protected_use(tmp_path):
    sup = BackendSupervisor()
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    _write_exec(app_dir / "start.sh", "#!/bin/sh\nexit 0\n")

    st = BackendState(app_id="p1", app_dir=str(app_dir), state=RUNNING, installed=True, port=9999)
    sup._backends["p1"] = st
    target = BackendTarget(9999, None)

    ordinary_cancelled = asyncio.Event()

    async def ordinary_sse():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            ordinary_cancelled.set()
            raise

    ordinary_task = asyncio.create_task(ordinary_sse())
    await asyncio.sleep(0)
    ordinary_use = BackendUse(sup, st, target)
    ordinary_use.owner = ordinary_task
    st._uses.add(ordinary_use)

    protected_task_cancelled = False

    async def protected_wiki():
        nonlocal protected_task_cancelled
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            protected_task_cancelled = True
            raise

    protected_task = asyncio.create_task(protected_wiki())
    await asyncio.sleep(0)
    protected_use = BackendUse(sup, st, target)
    protected_use.protected = True
    protected_use.owner = protected_task
    st._uses.add(protected_use)

    # abort_ordinary cancels ordinary task immediately, skips protected task.
    ordinary_use.abort_ordinary()
    protected_use.abort_ordinary()
    await asyncio.wait_for(ordinary_cancelled.wait(), 1.0)
    assert not protected_task_cancelled

    # Clean up protected task cleanly.
    protected_task.cancel()
    await asyncio.gather(protected_task, return_exceptions=True)
    st._uses.clear()


async def test_pause_failure_blocks_admission_and_allows_retry(tmp_path, monkeypatch):
    sup = BackendSupervisor()
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    _write_exec(app_dir / "start.sh", "#!/bin/sh\nexit 0\n")

    st = BackendState(app_id="f1", app_dir=str(app_dir), state=RUNNING, installed=True)
    sup._backends["f1"] = st

    calls = 0

    async def flaky_stop(state):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("group refused to exit")

    monkeypatch.setattr(sup, "_stop_process", flaky_stop)

    with pytest.raises(BackendPauseError, match="group refused to exit"):
        await sup.pause_for_build("f1", str(app_dir), timeout=2.0)

    assert st.error and "group refused to exit" in st.error
    assert st._retiring is True
    assert st._pause_failed is True

    # Even if a late background retirement clears _retiring, _pause_failed
    # keeps proxy/start/install admission closed until retry or stop succeeds.
    st._retiring = False
    with pytest.raises(RuntimeError, match="paused for build"):
        await sup.ensure_running("f1", str(app_dir))
    with pytest.raises(BackendPauseError, match="paused for build"):
        await sup.install("f1", str(app_dir))

    # Retry succeeds and clears pause diagnostic.
    token = await sup.pause_for_build("f1", str(app_dir), timeout=2.0)
    assert sup.is_build_paused("f1")
    assert st.error is None
    assert st._pause_failed is False
    sup.reopen_after_build("f1", str(app_dir), token=token, invalidate_install=False)
    assert not sup.is_build_paused("f1")
    assert st.state == STOPPED


async def test_independent_recheck_updates_entry_without_touching_build_metadata(am, db, mgr, sent):
    row = await _make_app(am, db, "Recheck App", sent=sent)
    app_dir = Path(row["app_dir"])
    await db.update_application(
        row["id"],
        status="ready",
        error=None,
        last_built_at="2026-01-01T00:00:00Z",
    )
    before = await db.get_application(row["id"], include_latest_build=True)
    assert before is not None

    # Removing entrypoint flips ready -> failed without changing last_built_at or latest_build.
    (app_dir / "index.html").unlink()
    updated = await am.recheck_application_entry(row["id"])
    assert updated is not None
    assert updated["status"] == "failed"
    assert updated["last_built_at"] == before["last_built_at"]
    assert updated["latest_build"] == before["latest_build"]

    # Restoring entrypoint flips failed -> ready without changing last_built_at.
    (app_dir / "index.html").write_text("<h1>Restored</h1>")
    restored = await am.recheck_application_entry(row["id"])
    assert restored is not None
    assert restored["status"] == "ready"
    assert restored["error"] is None
    assert restored["last_built_at"] == before["last_built_at"]
    assert restored["latest_build"] == before["latest_build"]

    # Valid preparation failure is preserved when entrypoint is missing.
    (app_dir / "index.html").unlink()
    await db.update_application(
        row["id"],
        status="failed",
        error="failed to prepare the build session: boom",
    )
    assert await am.recheck_application_entry(row["id"]) is None
    after = await db.get_application(row["id"])
    assert after is not None
    assert after["error"] == "failed to prepare the build session: boom"


async def test_rewind_write_lease_blocks_when_app_busy_and_rechecks_entry(am, db, mgr, sent):
    row = await _make_app(am, db, "Rewind App", sent=sent)
    builder = mgr.get_session(row["session_id"])
    assert builder is not None

    turn_holder = am.try_claim_write_turn(row["id"], builder, "r1", "w1")
    assert turn_holder is not None
    with pytest.raises(ApplicationError, match="Another write is currently active"):
        await am.acquire_rewind_write_lease(row["id"], row["app_dir"], builder)
    await am.release_write_holder(turn_holder)

    await db.update_application(row["id"], status="ready", error=None, last_built_at="2026-01-01T00:00:00Z")
    rewind_holder = await am.acquire_rewind_write_lease(row["id"], row["app_dir"], builder)
    Path(row["app_dir"], "index.html").unlink()
    await am.release_write_holder(rewind_holder)
    async with asyncio.timeout(2):
        while (await db.get_application(row["id"]))["status"] != "failed":
            await asyncio.sleep(.01)
    updated = await db.get_application(row["id"])
    assert updated is not None
    assert updated["status"] == "failed"
    assert updated["last_built_at"] == "2026-01-01T00:00:00Z"


def test_dependency_snapshot_ignores_git_and_hashes_manifests(tmp_path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / ".git").mkdir()
    (app_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (app_dir / "install.sh").write_text("#!/bin/sh\necho ok\n")
    (app_dir / "index.html").write_text("<h1>hi</h1>")

    snap1 = _dependency_snapshot(str(app_dir))
    assert snap1 is not None

    # Changing .git does not alter snapshot.
    (app_dir / ".git" / "HEAD").write_text("ref: refs/heads/dev\n")
    assert _dependency_snapshot(str(app_dir)) == snap1

    # Touching manifest with identical bytes does not alter snapshot.
    os.utime(app_dir / "install.sh", (1, 1))
    assert _dependency_snapshot(str(app_dir)) == snap1

    # Changing manifest bytes alters snapshot.
    (app_dir / "install.sh").write_text("#!/bin/sh\necho changed\n")
    assert _dependency_snapshot(str(app_dir)) != snap1


async def test_backend_reopen_updates_absent_when_start_script_removed(tmp_path):
    sup = BackendSupervisor()
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    st = BackendState(app_id="r1", app_dir=str(app_dir), state=STOPPED, installed=True)
    sup._backends["r1"] = st
    token = await sup.pause_for_build("r1", str(app_dir))
    sup.reopen_after_build("r1", str(app_dir), token=token, invalidate_install=False)
    assert st.state == ABSENT


@pytest.mark.parametrize("replacement", [False, True])
async def test_cancelled_consecutive_queued_turn_reopens_orphaned_handoff(am, db, mgr, sent, replacement):
    from server import app_backends

    row = await _make_app(am, db, "Orphan Handoff", sent=sent)
    app_dir = Path(row["app_dir"])
    _write_exec(app_dir / "start.sh", "#!/bin/sh\nsleep 30\n")
    builder = mgr.get_session(row["session_id"])
    assert builder is not None

    sup = app_backends.backend_supervisor
    st = BackendState(app_id=row["id"], app_dir=str(app_dir), state=STOPPED, installed=True)
    sup._backends[row["id"]] = st
    try:
        h1 = am.try_claim_write_turn(row["id"], builder, "r1", "w1")
        assert h1 is not None
        await am.prepare_write_lease(h1)
        assert sup.is_build_paused(row["id"])

        # Enqueue a consecutive turn so releasing h1 retains _PendingBackendHandoff.
        pending = SimpleNamespace(request_id="r2", operation="message", source="human", work_id="w2")
        builder._pending_queue.append(pending)
        await am.release_write_holder(h1)
        assert sup.is_build_paused(row["id"])
        assert row["id"] in am._pending_handoffs

        am.cancel_write_waiter_for_session("unrelated")
        assert row["id"] in am._pending_handoffs

        # Withdraw/cancel r2 before it claims the handoff -> backend must reopen automatically.
        builder._pending_queue.remove(pending)
        am.cancel_write_waiter_for_session(builder.id, request_id="r2", session=builder)
        # A new turn can take the original pause until the reopen commits.
        if replacement:
            h3 = am.try_claim_write_turn(row["id"], builder, "r3", None)
            assert h3 is not None
            await am.prepare_write_lease(h3)
            assert h3.lease.pause_token is h1.lease.pause_token
            assert sup.is_build_paused(row["id"])
            await am.release_write_holder(h3)
        async with asyncio.timeout(2):
            while sup.is_build_paused(row["id"]):
                await asyncio.sleep(0.01)
        assert row["id"] not in am._pending_handoffs
        assert st.state == STOPPED
    finally:
        sup._backends.pop(row["id"], None)
        sup._build_paused.pop(row["id"], None)
        am._pending_handoffs.pop(row["id"], None)
        am._write_waiters.pop(row["id"], None)


async def test_real_pause_aborts_sse_proxy_and_keeps_protected_use_alive(tmp_path, monkeypatch):
    from starlette.requests import Request

    from server import app_backends
    from server.routers import applications as route
    from tests.app_proxy import write_backend

    app_dir = tmp_path / "sse_app"
    app_dir.mkdir()
    write_backend(
        app_dir,
        """
import http.server, os, time
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()
        self.wfile.write(b'b\\r\\ndata: open\\n\\r\\n')
        self.wfile.flush()
        time.sleep(30)
    def log_message(self, *args): pass
http.server.ThreadingHTTPServer(('127.0.0.1', int(os.environ['PORT'])), Handler).serve_forever()
""",
    )
    sup = BackendSupervisor()
    monkeypatch.setattr(route, "backend_supervisor", sup)
    monkeypatch.setattr(app_backends, "_TASK_DRAIN_SECONDS", 1.0)

    async def authorized(*args):
        return {"id": "sse", "app_dir": str(app_dir)}

    monkeypatch.setattr(route, "_application_for_request", authorized)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    req = Request({
        "type": "http", "method": "GET", "path": "/apps/sse/api/stream",
        "headers": [], "query_string": b"", "asgi": {"spec_version": "2.4"},
    }, receive)

    sse_cancelled = asyncio.Event()
    sse_cancel_reason: list[str] = []
    sse_started = asyncio.Event()

    async def run_sse():
        resp = await route.proxy_application_api(req, "sse", "stream")

        async def send(msg):
            if msg.get("type") == "http.response.body" and msg.get("body"):
                sse_started.set()

        try:
            await resp({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        except asyncio.CancelledError as exc:
            sse_cancel_reason.extend(str(a) for a in exc.args)
            sse_cancelled.set()
            raise

    sse_task = asyncio.create_task(run_sse())
    try:
        await asyncio.wait_for(sse_started.wait(), 5.0)
        st = sup.get("sse")
        assert st is not None and st.state == RUNNING and st.port is not None

        # Attach a simulated protected Wiki mutation use that must NOT be
        # cancelled by abort_ordinary() before process retirement finishes.
        protected_cancel_reason: list[str] = []
        protected_process_done_at_cancel: list[bool] = []
        protected_use = BackendUse(sup, st, BackendTarget(st.port, st.process))
        protected_use.protected = True

        async def protected_owner():
            try:
                await asyncio.sleep(0.05)
                await protected_use.finish()
            except asyncio.CancelledError as exc:
                protected_cancel_reason.extend(str(a) for a in exc.args)
                protected_process_done_at_cancel.append(
                    st._process_retirement is not None and st._process_retirement.done()
                )
                raise

        p_task = asyncio.create_task(protected_owner())
        protected_use.owner = p_task
        st._uses.add(protected_use)
        await asyncio.sleep(0)

        token = await asyncio.wait_for(sup.pause_for_build("sse", str(app_dir), timeout=5.0), 6.0)
        await asyncio.wait_for(sse_cancelled.wait(), 2.0)
        await asyncio.gather(p_task, return_exceptions=True)
        assert "Application backend paused for build" in sse_cancel_reason
        assert "Application backend paused for build" not in protected_cancel_reason
        if protected_cancel_reason:
            assert protected_process_done_at_cancel == [True]
        assert sup.is_build_paused("sse")
        sup.reopen_after_build("sse", str(app_dir), token=token, invalidate_install=False)
        assert not sup.is_build_paused("sse")
    finally:
        if not sse_task.done():
            sse_task.cancel()
        await asyncio.gather(sse_task, return_exceptions=True)
        await sup.shutdown()


async def test_fork_revert_files_acquires_write_lease_and_rechecks_entry(am, db, mgr, sent, monkeypatch):
    import subprocess

    from server import app_backends, fork_helpers

    row = await _make_app(am, db, "Revert Lease", sent=sent)
    app_dir = Path(row["app_dir"])
    builder = mgr.get_session(row["session_id"])
    assert builder is not None

    # Initialize a real local git repo in the app directory with index.html.
    subprocess.run(["git", "init", "-b", "main"], cwd=app_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=app_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=app_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "index.html"], cwd=app_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=app_dir, check=True, capture_output=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=app_dir, check=True, capture_output=True, text=True).stdout.strip()

    await db.update_application(row["id"], status="ready", error=None, last_built_at="2026-01-01T00:00:00Z")
    # Save a user message with a git anchor so fork_session can rewind to it.
    target_seq = await db.next_message_sequence(builder.id)
    await db.append_message(
        session_id=builder.id,
        seq=target_seq,
        role="user",
        type="text",
        content="Initial prompt",
        git_head=head,
        git_status_clean=True,
    )
    builder.restore_message_state(target_seq + 1, target_seq + 1, 0)

    pauses = []
    reopens = []
    sup = app_backends.backend_supervisor
    orig_pause = sup.pause_for_build
    orig_reopen = sup.reopen_after_build

    async def track_pause(app_id, d, **kw):
        pauses.append(app_id)
        return await orig_pause(app_id, d, **kw)

    def track_reopen(app_id, d, **kw):
        reopens.append(app_id)
        return orig_reopen(app_id, d, **kw)

    async def fake_revert(working_dir, touched, git_head, clean, fork_id, ignored, *, worktree, progress):
        assert sup.is_build_paused(row["id"])
        # Simulate revert removing index.html.
        (Path(working_dir) / "index.html").unlink()
        progress["ran"] = True
        return {"ran": True, "status": "reverted"}

    monkeypatch.setattr(sup, "pause_for_build", track_pause)
    monkeypatch.setattr(sup, "reopen_after_build", track_reopen)
    monkeypatch.setattr(fork_helpers, "safe_revert_files", fake_revert)

    from server.db.base import DatabaseBusy

    recheck = db.recheck_application_entry
    attempts = 0

    async def busy_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise DatabaseBusy("entry writer busy")
        return await recheck(*args, **kwargs)

    monkeypatch.setattr(db, "recheck_application_entry", busy_once)

    fork = await mgr.fork_session(builder.id, target_seq, revert_files=True, user_id=row["user_id"])
    assert fork is not None
    assert mgr.get_session(fork.id) is fork
    assert mgr.get_session(builder.id) is None
    assert pauses == [row["id"]]
    assert reopens == [row["id"]]
    assert not sup.is_build_paused(row["id"])

    # Entrypoint recheck updated ready -> failed without touching last_built_at.
    async with asyncio.timeout(2):
        while (await db.get_application(row["id"]))["status"] != "failed":
            await asyncio.sleep(.01)
    assert attempts == 2
    updated = await db.get_application(row["id"], include_latest_build=True)
    assert updated is not None
    assert updated["status"] == "failed"
    assert updated["last_built_at"] == "2026-01-01T00:00:00Z"


async def test_acquire_rewind_write_lease_reopens_on_snapshot_failure(am, db, mgr, sent, monkeypatch):
    from server import app_backends
    from server import applications as apps_mod

    row = await _make_app(am, db, "Rewind Snap Fail", sent=sent)
    builder = mgr.get_session(row["session_id"])
    assert builder is not None
    sup = app_backends.backend_supervisor

    def boom(_app_dir):
        raise RuntimeError("snapshot exploded")

    monkeypatch.setattr(apps_mod, "_dependency_snapshot", boom)
    with pytest.raises(RuntimeError, match="snapshot exploded"):
        await am.acquire_rewind_write_lease(row["id"], row["app_dir"], builder)

    assert not sup.is_build_paused(row["id"])
    assert row["id"] not in am._write_leases


async def test_child_delegation_rollback_notifies_parent_and_releases_lease(am, db, mgr, sent, monkeypatch):
    from server import app_backends

    row = await _make_app(am, db, "Rollback Release", sent=sent)
    builder = mgr.get_session(row["session_id"])
    assert builder is not None
    sup = app_backends.backend_supervisor
    monkeypatch.setattr(delegation_manager, "db", db)
    monkeypatch.setattr(bg_task_manager, "_db", db)

    holder = am.try_claim_write_turn(row["id"], builder, "req-root", "work-root")
    assert holder is not None
    await am.prepare_write_lease(holder)
    assert sup.is_build_paused(row["id"])

    child_rec = DelegationRunState(
        delegation_id="child-rb",
        parent_session_id=builder.id,
        target_agent_id=row["agent_id"],
        target_agent_name="Helper",
        request="check",
        work_id="work-child-rb",
        _publication=_RoundPublication(delegation_manager._publications.create_scope("work-child-rb")),
        parent_work_id="work-root",
        state="running",
    )
    delegation_manager._rounds["work-child-rb"] = child_rec
    try:
        await am.release_write_holder(holder)
        assert row["id"] in am._write_leases
        assert sup.is_build_paused(row["id"])

        # Simulate rollback pop ordering: pop first, then notify child + parent.
        delegation_manager._rounds.pop("work-child-rb", None)
        delegation_manager._notify_work_retired("work-child-rb")
        async with asyncio.timeout(2):
            while row["id"] in am._write_leases:
                await asyncio.sleep(0.01)
        assert not sup.is_build_paused(row["id"])
    finally:
        delegation_manager._rounds.pop("work-child-rb", None)


async def test_waiting_writers_skip_input_claim_blocked_message(am, db, mgr, sent, monkeypatch):
    row = await _make_app(am, db, "Blocked Next", sent=sent)
    builder = mgr.get_session(row["session_id"])
    assert builder is not None
    owner = mgr._session_owner(builder)
    pending = SimpleNamespace(request_id="r-blocked", operation="message", source="human", work_id="w-blocked")
    holder = am.try_claim_write_turn(row["id"], builder, "previous", None)
    assert holder is not None
    builder._pending_queue.append(pending)
    monkeypatch.setattr(owner, "input_claim_blocked", lambda _item: True)
    try:
        assert not am._waiting_writers(holder.lease)
    finally:
        builder._pending_queue.remove(pending)
        await am.release_write_holder(holder)


@pytest.mark.parametrize("conversation", [False, True])
async def test_orphan_delegation_retains_its_write_role_before_and_after_reload(am, mgr, db, sent, conversation):
    row = await _make_app(am, db, "Retained role", sent=sent)
    app_id = row["id"]
    builder = mgr.get_session(row["session_id"])
    directory = row["app_dir"] + (".data" if conversation else "")
    Path(directory).mkdir(exist_ok=True)
    parent = await mgr.create_session(agent_id=row["agent_id"], name="old", origin="app" if conversation else "fork",
                                      working_dir=directory, app_id=app_id)
    child = await mgr.create_session(agent_id=row["agent_id"], name="delegated", origin="delegation",
                                     working_dir=directory, parent_session_id=parent.id)
    assert await mgr.delete_session(parent.id)
    assert await db.writer_app_id(child.id) == app_id
    blocker = am.try_claim_write_turn(app_id, builder, "build", "current")
    assert blocker is not None
    try:
        from server.sessions.base import _session_from_row

        [stored] = await db.load_sessions(session_id=child.id)
        for session in (child, _session_from_row(stored)):
            writable = await am.resolve_writable_app_id(session)
            assert writable == (None if conversation else app_id)
            if writable:
                assert am.try_claim_write_turn(writable, session, "separate", "independent") is None
    finally:
        await am.release_write_holder(blocker)
