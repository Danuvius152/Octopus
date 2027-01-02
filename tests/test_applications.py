"""Tests for agent-built applications (docs/implemented/applications.md).

Covers:
  * Path helpers — identity-based allocation, entrypoint validation,
    and the traversal guard the static route depends on.
  * `ApplicationManager` — create wires a build session (origin='application',
    working_dir = the app dir) and fires the brief; request completion
    turns build sessions into ready/failed, while progress marks building; follow-up builds
    reuse the session (and rebuild one when it's gone); rename/entrypoint
    updates; delete removes the directory but only inside the managed root.
  * The REST routes under `/api/applications`.
  * The static route `/apps/{id}/…` — bearer / query / cookie auth, directory
    → entrypoint, traversal → 404, no-store.

No real harness ever runs: `start_message` is patched so the captured prompt
is what's asserted, exactly like the delegation suite.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.routing import Mount, Router

from server import deps, fork_git, fork_helpers
from server.agent_manager import AgentManager
from server.app_agent import app_agent_manager
from server.applications import (
    ApplicationError,
    ApplicationManager,
    allocate_app_dir,
    is_inside_root,
    is_safe_relative_path,
    resolve_within,
    slugify,
)
from server.applications import (
    application_manager as singleton_application_manager,
)
from server.config import settings
from server.database import Database
from server.harness import HarnessEvent
from server.main import app
from server.routers import agents as agents_mod
from server.routers import applications as applications_mod
from server.session_manager import ForkError, SessionManager, session_manager
from server.sessions.runtime_types import SessionAdmissionClosed
from server.users import UserManager
from tests.accounts import create_account
from tests.app_proxy import application, paused_observer, write_backend
from tests.completion_models import CompletionModels
from tests.fake_run import FakeRunBase, model_run_factory
from tests.session_fork_support import run_git

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def models():
    return CompletionModels()


@pytest.fixture
def apps_root(tmp_path, monkeypatch):
    root = tmp_path / "applications"
    monkeypatch.setattr(settings, "applications_dir", str(root))
    return root


@pytest.fixture
async def db(tmp_path, stable_test_master_key, initialize_without_message_prewarm):
    d = Database(":memory:")
    await initialize_without_message_prewarm(d)
    await create_account(d, extra_roots=[tmp_path])
    yield d
    await d.close()


@pytest.fixture
async def mgr(db):
    m = SessionManager()
    await m.initialize(db)
    yield m


@pytest.fixture
async def am(mgr, db, apps_root):
    """Per-test ApplicationManager bound to the per-test session manager."""
    m = ApplicationManager()
    m.bind(session_mgr=mgr, db=db)
    yield m
    m.shutdown()


@pytest.fixture
def sent(mgr, monkeypatch, models):
    """Capture `start_message` calls instead of spawning a harness."""
    calls: list[tuple[str, str]] = []

    async def fake_start_message(session_id, prompt, attachment_ids=None, *, source, **kwargs):
        assert source == "application"
        calls.append((session_id, prompt))
        return await models.start_message(mgr, session_id, prompt, source=source, **kwargs)

    monkeypatch.setattr(mgr, "start_message", fake_start_message)
    return calls


async def _make_agent(db, name: str = "Octo Builder") -> dict:
    owner = await db.get_system_agent()
    return await AgentManager(db).create_agent(name=name, user_id=owner["user_id"])


async def _create_app(am, db, *, name="Todo App", **extra) -> dict:
    agent = extra.pop("agent", None) or await _make_agent(db, extra.pop("agent_name", name + " Agent"))
    return await am.create_application(
        name=name,
        description=extra.pop("description", "A todo list with checkboxes"),
        agent_id=agent["id"],
        **extra,
    )


async def test_application_deletion_waits_for_its_original_rewind_git(am, db, mgr, sent, models, monkeypatch):
    row = await _create_app(am, db)
    parent = mgr.get_session(row["session_id"])
    code = Path(row["app_dir"])
    original_file = code / "original.txt"
    original_file.write_text("application files")
    await models.emit(mgr, {"type": "result", "session_id": parent.id})
    spawned = asyncio.Event()
    release = asyncio.Event()
    original_spawn = fork_git._spawn_git
    original_git = fork_helpers._git
    process = None

    async def slow_spawn(args, **kwargs):
        nonlocal process
        if args != ("rev-parse", "--show-toplevel"):
            return await original_spawn(args, **kwargs)
        process = await original_spawn(("-c", "alias.wait=!sleep 10", "wait"), **kwargs)
        spawned.set()
        await release.wait()
        return process

    async def git(cwd, *args, **kwargs):
        return await original_git(cwd, *args, timeout=0.12)

    monkeypatch.setattr(fork_git, "_spawn_git", slow_spawn)
    monkeypatch.setattr(fork_git, "_RETIRE_TIMEOUT", 0.12)
    monkeypatch.setattr(fork_helpers, "_git", git)
    rewind = asyncio.create_task(mgr.fork_session(parent.id, 0, revert_files=True))
    try:
        await asyncio.wait_for(spawned.wait(), 3)
        with pytest.raises(ForkError) as refused:
            await rewind
        assert refused.value.reason == "git_retirement_pending"
        assert process.poll() is None
        with pytest.raises(ApplicationError, match="Git execution retirement"):
            await am.delete_application(row["id"])
        assert (await am.get_application(row["id"]))["deletion"]["phase"] == "retiring"
        assert original_file.read_text() == "application files"
    finally:
        release.set()
        await asyncio.gather(rewind, return_exceptions=True)

    async with asyncio.timeout(3):
        while await db.load_incomplete_forks():
            await asyncio.sleep(0.01)
    assert process.returncode is not None
    await am.delete_application(row["id"])
    assert not code.exists()


@pytest.mark.parametrize("phase", ["retiring", "files"])
@pytest.mark.parametrize("operation", ["preview", "anchor", "deleted-session", "deleted-delegate"])
async def test_application_deletion_waits_for_git_without_a_rewind_row(am, db, mgr, sent, models, monkeypatch, phase, operation):
    row = await _create_app(am, db)
    parent = mgr.get_session(row["session_id"])
    await models.emit(mgr, {"type": "result", "session_id": parent.id})
    if operation == "deleted-delegate":
        parent = await mgr.create_session(
            agent_id=row["agent_id"], name="Delegate", working_dir=row["app_dir"],
            origin="delegation", parent_session_id=parent.id,
        )
        await db.append_message(session_id=parent.id, seq=0, role="user", type="text", content="Original")
        parent.restore_message_state(1, 1, 0)
    code = Path(row["app_dir"])
    marker = code / "original.txt"
    marker.write_text("keep until Git is retired")
    entered = asyncio.Event()
    release = asyncio.Event()
    spawn = fork_git._spawn_git
    spawned = []

    async def delayed_spawn(_args, **kwargs):
        process = await spawn(("-c", "alias.wait=!sleep 10", "wait"), **kwargs)
        spawned.append(process)
        entered.set()
        await release.wait()
        return process

    monkeypatch.setattr(fork_git, "_spawn_git", delayed_spawn)
    monkeypatch.setattr(fork_git, "_RETIRE_TIMEOUT", 0.12)
    original = asyncio.create_task(
        mgr.fork_preview(parent.id, 0) if operation != "anchor" else
        fork_helpers.capture_git_anchor(parent.working_dir, db=db, session_id=parent.id),
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        original.cancel()
        with pytest.raises(asyncio.CancelledError):
            await original
        assert not await db.load_incomplete_forks() and spawned[0].poll() is None
        if operation in {"deleted-session", "deleted-delegate"}:
            assert await mgr.delete_session(parent.id)
            assert await db.application_session_ids(row["id"]) == (
                [] if operation == "deleted-session" else [row["session_id"]]
            )
        if phase == "files":
            await db.set_application_deletion(row["id"], {"phase": phase, "keep_files": False, "error": None})
        with pytest.raises(ApplicationError, match="Git execution retirement"):
            await am.delete_application(row["id"])
        assert (await am.get_application(row["id"]))["deletion"]["phase"] == phase
        assert marker.exists()
    finally:
        release.set()
        await asyncio.gather(original, return_exceptions=True)
        # Give the real group reap its standard budget rather than the
        # deliberately short budget used to remove each original waiter.
        monkeypatch.setattr(fork_git, "_RETIRE_TIMEOUT", 2)
        await fork_git.drain_git_executions()

    if operation not in {"deleted-session", "deleted-delegate"}:
        preview = await mgr.fork_preview(parent.id, 0)
        assert not preview["can_fork"]
        assert await fork_helpers.capture_git_anchor(parent.working_dir, db=db, session_id=parent.id) == (None, None, None)
    assert len(spawned) == 1
    await am.delete_application(row["id"])
    assert not code.exists()


@pytest.mark.parametrize("cleanup_commits", ["before-restore", "after-restore"])
async def test_archive_restore_preserves_concurrent_application_worktree_release(
    am, db, mgr, sent, models, monkeypatch, cleanup_commits,
):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    rewind = await mgr.fork_session(row["session_id"], 0)
    await mgr.archive_session(rewind.id, replace=False)
    begin = db.begin_bound_archive_restore

    async def complete_file_cleanup():
        shutil.rmtree(row["app_dir"])
        deleted, histories = await db.delete_application(row["id"], release_rewind_worktree=True)
        assert deleted
        assert rewind.id in histories

    async def overlap_restore_and_cleanup(*args, **kwargs):
        if cleanup_commits == "before-restore":
            await complete_file_cleanup()
        started = await begin(*args, **kwargs)
        if cleanup_commits == "after-restore":
            assert started
            await complete_file_cleanup()
        return started

    with monkeypatch.context() as overlap:
        overlap.setattr(db, "begin_bound_archive_restore", overlap_restore_and_cleanup)
        with pytest.raises(SessionAdmissionClosed):
            await mgr.unarchive_session(rewind.id, rewind.user_id)
    [archived] = await db.load_archived_sessions(session_id=rewind.id)
    metadata = json.loads(archived["fork_metadata"])
    assert archived["rewind_binding"] is None
    assert "rewind_restore_pending" not in metadata
    assert mgr.get_session(rewind.id) is None
    assert (await mgr.unarchive_session(rewind.id, rewind.user_id)).id == rewind.id


@pytest.mark.parametrize("phase", ["marked", "settled"])
async def test_archive_restore_when_application_releases_worktree(
    am, db, mgr, sent, models, monkeypatch, phase,
):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    if phase == "marked":
        # Deleting the application leaves the bound Git root intact.
        run_git(Path(row["app_dir"]).parent, "init", "-q")
    rewind = await mgr.fork_session(row["session_id"], 0)
    await mgr.archive_session(rewind.id, replace=False)
    settle = mgr._settle_rewind_restore
    transaction = db.transaction
    delete = db.delete_application
    restore_read = asyncio.Event()
    deletion_committed = asyncio.Event()
    restore_writer = None
    events = []

    async def observe(event):
        if event.get("type") == "session_unarchived" and event.get("session_id") == rewind.id:
            events.append(event)

    async def mark_settled(*args):
        nonlocal restore_writer
        if phase == "marked":
            restore_read.set()
            await asyncio.wait_for(deletion_committed.wait(), 5)
        metadata = await settle(*args)
        restore_writer = asyncio.current_task()
        return metadata

    @asynccontextmanager
    async def pause_after_restore_read(*, write=True, **kwargs):
        async with transaction(write=write, **kwargs) as tx:
            yield tx
        if not write and asyncio.current_task() is restore_writer and not restore_read.is_set():
            restore_read.set()
            await asyncio.wait_for(deletion_committed.wait(), 5)

    async def observe_deletion(app_id, **kwargs):
        result = await delete(app_id, **kwargs)
        if app_id == row["id"]:
            deletion_committed.set()
        return result

    mgr.on_broadcast("restore-receipt", observe, user_id=rewind.user_id)
    monkeypatch.setattr(mgr, "_settle_rewind_restore", mark_settled)
    monkeypatch.setattr(db, "transaction", pause_after_restore_read)
    monkeypatch.setattr(db, "delete_application", observe_deletion)
    restoring = asyncio.create_task(mgr.unarchive_session(rewind.id, rewind.user_id))
    await asyncio.wait_for(restore_read.wait(), 5)
    try:
        await am.delete_application(row["id"])
    finally:
        if phase == "marked":
            with pytest.raises(SessionAdmissionClosed):
                await restoring
        else:
            restored = await restoring
    [persisted] = await db.load_sessions(session_id=rewind.id, include_archived=True)
    if phase == "marked":
        assert persisted["archived"] and persisted["rewind_binding"] is None
        assert json.loads(persisted["fork_metadata"]) == json.loads(rewind.fork_metadata)
        assert mgr.get_session(rewind.id) is None and not events
        assert (await mgr.unarchive_session(rewind.id, rewind.user_id)).id == rewind.id
        return
    assert not persisted["archived"] and mgr.get_session(rewind.id) is restored
    assert persisted["rewind_binding"] is None and restored.rewind_binding is None
    assert restored.fork_metadata == persisted["fork_metadata"]
    assert len(events) == 1 and events[0]["session"]["configuration_version"] == persisted["configuration_version"]
    assert events[0]["session"]["archived"] is False


@pytest.mark.parametrize(("keep_files", "move_directory"), [(True, True), (True, False), (False, True)])
async def test_application_cleanup_settles_rewind_restore_deferred_at_startup(
    am, db, mgr, sent, models, monkeypatch, keep_files, move_directory, tmp_path,
):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    rewind = await mgr.fork_session(row["session_id"], 0)
    await mgr.archive_session(rewind.id, replace=False)
    code = Path(row["app_dir"])
    moved = tmp_path / "moved-application-directory"
    begin = db.begin_bound_archive_restore

    async def interrupt_after_commit(*args, **kwargs):
        assert await begin(*args, **kwargs)
        await db.set_application_deletion(row["id"], {"phase": "files", "keep_files": keep_files, "error": None})
        if move_directory:
            code.rename(moved)
        raise RuntimeError("stop after beginning rewind restore")

    with monkeypatch.context() as fault:
        fault.setattr(db, "begin_bound_archive_restore", interrupt_after_commit)
        with pytest.raises(RuntimeError, match="stop after beginning"):
            await mgr.unarchive_session(rewind.id, rewind.user_id)

    await mgr.close_session_owners()
    restarted = SessionManager()
    await restarted.initialize(db)
    current = ApplicationManager()
    current.bind(restarted, db)
    try:
        await current.delete_application(row["id"], keep_files=keep_files)
    finally:
        current.shutdown()
    [stored] = await db.load_sessions(session_id=rewind.id, include_archived=True)
    metadata = json.loads(stored["fork_metadata"])
    assert "rewind_restore_pending" not in metadata
    assert (stored["rewind_binding"] is not None) is keep_files
    if keep_files and move_directory:
        assert stored["archived"] and restarted.get_session(rewind.id) is None
        moved.rename(code)
        assert (await restarted.unarchive_session(rewind.id, rewind.user_id)).id == rewind.id
    else:
        assert not stored["archived"] and restarted.get_session(rewind.id) is not None
    await restarted.close_session_owners()


@pytest.mark.parametrize("scenario", ["delete", "retry", "archive-during-retry"])
async def test_deleted_application_rewind_can_resume_after_restart(am, db, mgr, sent, models, monkeypatch, scenario):
    row = await _create_app(am, db)
    parent_id = row["session_id"]
    await models.emit(mgr, {"type": "result", "session_id": parent_id})
    rewind = await mgr.fork_session(parent_id, 0)
    code = Path(row["app_dir"])
    assert rewind.rewind_binding is not None
    if scenario == "retry":
        await mgr.archive_session(rewind.id, replace=False)
        rewind = await mgr.unarchive_session(rewind.id, rewind.user_id)
        assert "rewind_restore_pending" not in json.loads(rewind.fork_metadata)
    if scenario != "delete":
        app_data = Path(str(code) + ".data")
        app_data.mkdir()
        remove = shutil.rmtree

        def refuse_data(path, *args, **kwargs):
            if Path(path) == app_data:
                raise PermissionError("data removal interrupted")
            return remove(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(shutil, "rmtree", refuse_data)
            with pytest.raises(ApplicationError, match="data removal interrupted"):
                await am.delete_application(row["id"])
        assert not code.exists()
        assert (await am.get_application(row["id"]))["deletion"]["phase"] == "files"
    else:
        await am.delete_application(row["id"])
        assert not code.exists()
        assert rewind.rewind_binding is None

    await mgr.close_session_owners()
    restarted = SessionManager()
    await restarted.initialize(db)
    if scenario != "delete":
        assert restarted.get_session(rewind.id) is None
        events = []

        async def observe(event):
            events.append(event)

        restarted.on_broadcast("connected-account", observe, user_id=rewind.user_id)
        if scenario == "archive-during-retry":
            load = db.load_sessions
            intercepted = False

            async def archive_after_discovery(**kwargs):
                nonlocal intercepted
                rows = await load(**kwargs)
                if rows and kwargs.get("session_id") == rewind.id and not intercepted:
                    intercepted = True
                    await restarted.archive_agent(rewind.agent_id, user_id=rewind.user_id)
                return rows

            monkeypatch.setattr(db, "load_sessions", archive_after_discovery)
        current = ApplicationManager()
        current.bind(restarted, db)
        try:
            await current.delete_application(row["id"])
        finally:
            current.shutdown()
        recovered = [event for event in events
                     if event["type"] == "session_unarchived" and event["session_id"] == rewind.id]
        if scenario == "archive-during-retry":
            assert intercepted and not recovered
            await restarted.unarchive_agent(rewind.agent_id, rewind.user_id)
            assert restarted.get_session(rewind.id) is None
            assert (await db.get_session_binding(rewind.id))["archived"]
            return
        assert [event["session"]["id"] for event in recovered] == [rewind.id]
    assert restarted.get_session(rewind.id) is not None

    class Rebuild(FakeRunBase):
        async def _start(self, prompt, working_dir, resume_id, *, credential):
            assert Path(working_dir) == code
            Path(working_dir).mkdir()
            await self._input_history_recorder("rebuilt-history", True)

        async def _stream(self):
            yield HarnessEvent(type="result")

    monkeypatch.setattr(restarted, "_make_run", model_run_factory(lambda *_args: Rebuild()))
    receipt = await restarted.start_message(rewind.id, "Rebuild this application", wiki_mode=None)
    result = await asyncio.wait_for(receipt.wait(), 3)
    assert result.outcome.status == "success" and code.is_dir()
    assert not restarted.get_session(rewind.id).fork_needs_replay


@pytest.mark.parametrize("action", ["archive", "delete", "archive_agent"])
@pytest.mark.parametrize("history", ["builder", "rewind"])
async def test_build_history_retires_its_background_writers_before_losing_link(
    am, db, mgr, sent, models, monkeypatch, tmp_path, action, history,
):
    from server import bg_tasks

    background = bg_tasks.BgTaskManager()

    async def discard(_):
        from server.sessions.submission import ReturnRefused

        return ReturnRefused("source_withdrawn")

    background.bind(db, discard, discard)
    monkeypatch.setattr(bg_tasks, "bg_task_manager", background)
    row = await _create_app(am, db)
    session_id = row["session_id"]
    if history == "rewind":
        await models.emit(mgr, {"type": "result", "session_id": session_id})
        session_id = (await mgr.fork_session(session_id, 0)).id
    unrelated = await mgr.create_session(agent_id=row["agent_id"])
    own = await background.start_task(
        session_id=session_id, command="sleep 120", working_dir=row["app_dir"],
    )
    other = await background.start_task(
        session_id=unrelated.id, command="sleep 120", working_dir=row["app_dir"],
    )
    try:
        if action == "archive":
            await mgr.archive_session(session_id, replace=False)
        elif action == "archive_agent":
            await mgr.archive_agent(row["agent_id"])
        else:
            await mgr.delete_session(session_id)
        assert own.id not in background._running
        assert other.id in background._running
        assert (await db.get_application(row["id"])) is not None
    finally:
        await background.shutdown()


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("builder_removed", [False, True])
async def test_rewind_writers_retire_before_application_files_are_deleted(
    am, db, mgr, sent, models, monkeypatch, backend, legacy, builder_removed,
):
    from server import bg_tasks
    from server.process_groups import group_exists

    background = bg_tasks.BgTaskManager()

    async def discard(_):
        from server.sessions.submission import ReturnRefused

        return ReturnRefused("source_withdrawn")

    background.bind(db, discard, discard)
    monkeypatch.setattr(bg_tasks, "bg_task_manager", background)
    owner = await db.get_system_agent()
    agent = await AgentManager(db).create_agent(name="Rewind builder", backend=backend, user_id=owner["user_id"])
    row = await _create_app(am, db, agent=agent)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    if legacy:
        mgr.get_session(row["session_id"]).app_id = None
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE sessions SET app_id=NULL WHERE id=?", (row["session_id"],))
    first = await mgr.fork_session(row["session_id"], 0)
    await db.append_message(session_id=first.id, seq=0, role="user", type="text", content="New build")
    successor = await mgr.fork_session(first.id, 0)
    # The UI's current build selection does not follow rewind.
    assert (await am.get_application(row["id"]))["session_id"] == row["session_id"]
    if builder_removed:
        await mgr.delete_session(row["session_id"])
        assert (await am.get_application(row["id"]))["session_id"] is None
        await mgr.initialize(db)
        successor = mgr.get_session(successor.id)
        assert successor is not None and successor.app_id == row["id"]
    # Same-directory sessions carry no application relationship.
    unrelated = await mgr.create_session(agent_id=agent["id"], working_dir=row["app_dir"])
    own = await background.start_task(session_id=successor.id, command="sleep 120", working_dir=row["app_dir"])
    other = await background.start_task(session_id=unrelated.id, command="sleep 120", working_dir=row["app_dir"])
    own_group = background._running[own.id].pgid
    other_group = background._running[other.id].pgid
    try:
        await am.delete_application(row["id"])
        assert not group_exists(own_group), "Deletion returned while a rewind writer could recreate application files"
        assert group_exists(other_group)
        assert (await background.get_task(own.id)).status == "cancelled"
        assert not Path(row["app_dir"]).exists()
        assert await db.get_application(row["id"]) is None
        assert successor.app_id == row["id"]
        assert mgr.get_session(successor.id) is successor
        assert not successor._admission_closed
        # Successful cleanup releases the history for explicitly requested new work.
        Path(row["app_dir"]).mkdir()
        fresh = await background.start_task(session_id=successor.id, command="true", working_dir=row["app_dir"])
        assert fresh.id != own.id
    finally:
        await background.shutdown()


@pytest.mark.parametrize("committed", [False, True])
async def test_application_delete_and_archive_cannot_lose_a_preparing_rewind(
    am, db, mgr, sent, models, monkeypatch, committed,
):
    from server.db.applications import ApplicationDeleting
    from server.sessions.base import ForkError

    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    entered, release = asyncio.Event(), asyncio.Event()
    create = db.create_fork_session

    async def held_create(**kwargs):
        if committed:
            result = await create(**kwargs)
        entered.set()
        await release.wait()
        return result if committed else await create(**kwargs)

    monkeypatch.setattr(db, "create_fork_session", held_create)
    pending = asyncio.create_task(mgr.fork_session(row["session_id"], 0))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        with pytest.raises(ForkError, match="fork"):
            await mgr.archive_session(row["session_id"], replace=False)
        assert mgr.get_session(row["session_id"]) is not None
        with pytest.raises(ApplicationError, match="fork"):
            await am.delete_application(row["id"])
        assert Path(row["app_dir"]).is_dir()
        assert (await am.get_application(row["id"]))["deletion"]["phase"] == "retiring"
        release.set()
        if committed:
            successor = await asyncio.wait_for(pending, 3)
            assert successor.app_id == row["id"]
            assert successor.id in await db.application_session_ids(row["id"])
        else:
            with pytest.raises((ForkError, ApplicationDeleting), match="delet"):
                await asyncio.wait_for(pending, 3)
            assert await db.application_session_ids(row["id"]) == [row["session_id"]]
        await am.delete_application(row["id"])
        assert await db.get_application(row["id"]) is None
        assert not Path(row["app_dir"]).exists()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("data_chat", [False, True])
async def test_delegated_rewind_keeps_app_writers_but_a_full_copy_is_independent(am, db, mgr, sent, models, data_chat):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    builder = mgr.get_session(row["session_id"])
    parent = builder
    if data_chat:
        data = Path(row["app_dir"] + ".data")
        data.mkdir(exist_ok=True)
        parent = await mgr.create_session(
            agent_id=row["agent_id"], name="App chat", working_dir=str(data), origin="app", app_id=row["id"],
        )
    for name in ("First", "Nested"):
        parent = await mgr.create_session(
            agent_id=row["agent_id"], name=name, working_dir=parent.working_dir,
            origin="delegation", parent_session_id=parent.id,
        )
    await db.append_message(session_id=parent.id, seq=0, role="user", type="text", content="Change the app")
    parent.restore_message_state(1, 1, 0)
    assert parent.app_id is None and await db.writer_app_id(parent.id) == row["id"]

    copy = await mgr.duplicate_session(parent.id)
    shared = await mgr.fork_session(parent.id, 0)
    assert copy.app_id is None and copy.working_dir != parent.working_dir
    assert shared.app_id == row["id"] and shared.working_dir == parent.working_dir
    assert await am.resolve_writable_app_id(copy) is None
    assert await am.queue_app_id(shared) == (None if data_chat else row["id"])
    assert await am.resolve_writable_app_id(shared) == (None if data_chat else row["id"])
    if not data_chat:
        # A new data alias cannot turn a delegated builder's rewind into a chat.
        alias = Path(row["app_dir"]).with_name("alias")
        alias.mkdir()
        Path(str(alias) + ".data").symlink_to(shared.working_dir)
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE applications SET app_dir=? WHERE id=?", (str(alias), row["id"]))
        assert await am.resolve_writable_app_id(shared) == row["id"]
        await db.append_message(session_id=shared.id, seq=0, role="user", type="text", content="Rewind again")
        shared.restore_message_state(1, 1, 0)
        with pytest.raises(ForkError) as rejected:
            await mgr.fork_session(shared.id, 0, revert_files=True)
        assert rejected.value.reason == "application_busy"
        holder = am.try_claim_write_turn(row["id"], builder, "current", "work")
        assert holder is not None
        try:
            assert am.try_claim_write_turn(shared.app_id, shared, "later", "separate") is None
        finally:
            await am.release_write_holder(holder)

    async with db.transaction() as tx:
        await tx.execute("UPDATE sessions SET fork_status='reverting',fork_metadata='{}' WHERE id IN (?,?)",
                         (shared.id, copy.id))
    ids, _, _ = await db.application_writer_facts(row["id"])
    assert shared.id in ids and copy.id not in ids
    assert set(ids) == set(await db.application_session_ids(row["id"]))
    assert await fork_git.application_git_pending(db, row["id"], ids)
    async with db.transaction() as tx:
        await tx.execute("UPDATE sessions SET fork_status='ready' WHERE id=?", (shared.id,))
    assert not await fork_git.application_git_pending(db, row["id"], ids)


async def test_independent_application_copy_and_its_rewind_survive_original_deletion(
    am, db, mgr, sent, models,
):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    (Path(row["app_dir"]) / "independent.txt").write_text("Keep this full copy")
    copy = await mgr.duplicate_session(row["session_id"])
    assert copy.app_id is None
    await db.append_message(session_id=copy.id, seq=2, role="user", type="text", content="Independent work")
    successor = await mgr.fork_session(copy.id, 2)
    assert successor.app_id is None
    assert successor.id not in await db.application_session_ids(row["id"])
    await am.delete_application(row["id"])
    assert Path(successor.working_dir, "independent.txt").read_text() == "Keep this full copy"
    assert mgr.get_session(successor.id) is successor
    assert not successor._admission_closed


async def test_finished_rewind_does_not_release_a_later_rewinds_reservation(am, db, mgr, sent, models, monkeypatch):
    from server.sessions.base import ForkError

    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    first_tail, finish_first = asyncio.Event(), asyncio.Event()
    second_insert, finish_second = asyncio.Event(), asyncio.Event()
    archive, create = mgr._archive_original, db.create_fork_session
    archives, inserts = 0, 0

    async def held_archive(*args, **kwargs):
        nonlocal archives
        archives += 1
        if archives == 1:
            first_tail.set()
            await finish_first.wait()
        return await archive(*args, **kwargs)

    async def held_insert(**kwargs):
        nonlocal inserts
        result = await create(**kwargs)
        inserts += 1
        if inserts == 2:
            second_insert.set()
            await finish_second.wait()
        return result

    monkeypatch.setattr(mgr, "_archive_original", held_archive)
    monkeypatch.setattr(db, "create_fork_session", held_insert)
    first = asyncio.create_task(mgr.fork_session(row["session_id"], 0))
    second = None
    try:
        await asyncio.wait_for(first_tail.wait(), 3)
        second = asyncio.create_task(mgr.fork_session(row["session_id"], 0))
        await asyncio.wait_for(second_insert.wait(), 3)
        finish_first.set()
        await asyncio.wait_for(first, 3)
        with pytest.raises(ForkError, match="fork"):
            await mgr.archive_session(row["session_id"], replace=False)
        with pytest.raises(ApplicationError, match="fork"):
            await am.delete_application(row["id"])
        assert Path(row["app_dir"]).exists()
        finish_second.set()
        successor = await asyncio.wait_for(second, 3)
        assert mgr.get_session(successor.id) is successor
        await am.delete_application(row["id"])
        assert not Path(row["app_dir"]).exists()
        assert await db.get_application(row["id"]) is None
    finally:
        finish_first.set()
        finish_second.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_application_creation_reports_failed_build_when_admission_is_closed(am, db, mgr):
    mgr.close_admission()
    row = await _create_app(am, db)
    assert row["status"] == "failed"
    assert "closed" in row["error"].lower()
    assert (await db.get_application(row["id"]))["status"] == "failed"
    assert row["session_id"] is None
    assert await db.application_session_ids(row["id"]) == []
    assert not any(session.origin == "application" for session in mgr.sessions.values())


@pytest.mark.parametrize("legacy_state", ["live", "archived", "restored_during_build"])
async def test_delete_retires_replaced_legacy_builder_history(am, db, mgr, sent, models, monkeypatch, legacy_state):
    from server import bg_tasks

    background = bg_tasks.BgTaskManager()

    async def discard(_):
        from server.sessions.submission import ReturnRefused

        return ReturnRefused("source_withdrawn")

    background.bind(db, discard, discard)
    monkeypatch.setattr(bg_tasks, "bg_task_manager", background)
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    # Builders created before this change have only applications.session_id.
    original = mgr.get_session(row["session_id"])
    if legacy_state == "live":
        original.app_id = None
    else:
        await mgr.archive_session(original.id, replace=False)
    # Construct the old persisted shape; ordinary session settings deliberately
    # cannot change this identity field.
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET app_id=NULL WHERE id=?", (original.id,))
    stored = next(item for item in await db.load_sessions(include_archived=True) if item["id"] == original.id)
    assert stored["app_id"] is None
    if legacy_state == "live":
        target = await mgr.archive_session(original.id, replace=True)
    else:
        restored = []
        if legacy_state == "restored_during_build":
            retain = db.retain_application_session_owner

            async def restore_before_retention(session_id):
                if not restored:
                    restored.append(await mgr.unarchive_session(original.id))
                return await retain(session_id)

            monkeypatch.setattr(db, "retain_application_session_owner", restore_before_retention)
        await am.request_build(row["id"], "Rebuild with a new development session")
        if restored:
            assert restored[0].app_id is None
            target = await mgr.archive_session(original.id, replace=True)
        else:
            target = await mgr.unarchive_session(original.id)
        assert (await am.get_application(row["id"]))["session_id"] != original.id
    assert target is not None
    task = await background.start_task(
        session_id=target.id, command="sleep 120", working_dir=row["app_dir"],
    )
    try:
        await am.delete_application(row["id"])
        assert task.id not in background._running
        assert (await background.get_task(task.id)).status == "cancelled"
        assert await db.get_application(row["id"]) is None
        assert not Path(row["app_dir"]).exists()
    finally:
        await background.shutdown()


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def test_slugify_is_filesystem_safe():
    assert slugify("My Todo App!") == "my-todo-app"
    assert slugify("  ---  ") == "app"
    assert slugify("") == "app"
    assert len(slugify("x" * 200)) <= 48


def test_allocate_app_dir_uses_the_complete_application_identity(apps_root):
    first = allocate_app_dir("Notes", "original-identity")
    os.makedirs(first)
    second = allocate_app_dir("Notes", "replacement-identity")
    assert os.path.basename(first) == "notes--original-identity"
    assert os.path.basename(second) == "notes--replacement-identity"
    assert allocate_app_dir("Notes", "original-identity") == first


def test_is_safe_relative_path():
    assert is_safe_relative_path("index.html")
    assert is_safe_relative_path("assets/app.js")
    assert not is_safe_relative_path("")
    assert not is_safe_relative_path("/etc/passwd")
    assert not is_safe_relative_path("../outside.html")
    assert not is_safe_relative_path("assets/../../outside.html")


def test_resolve_within_blocks_traversal(tmp_path):
    base = tmp_path / "app"
    base.mkdir()
    (base / "index.html").write_text("hi")
    (tmp_path / "secret.txt").write_text("nope")

    assert resolve_within(str(base), "index.html") == str(base / "index.html")
    assert resolve_within(str(base), "") == str(base)
    assert resolve_within(str(base), "../secret.txt") is None
    assert resolve_within(str(base), "/../secret.txt") is None
    assert resolve_within(str(base), "a/b/../../../secret.txt") is None


def test_resolve_within_blocks_escaping_symlink(tmp_path):
    base = tmp_path / "app"
    base.mkdir()
    (tmp_path / "secret.txt").write_text("nope")
    os.symlink(tmp_path / "secret.txt", base / "link.txt")
    assert resolve_within(str(base), "link.txt") is None


def test_is_inside_root_guards_the_managed_tree(apps_root, tmp_path):
    os.makedirs(apps_root, exist_ok=True)
    assert is_inside_root(str(apps_root / "todo"))
    # The root itself is not "inside" it — deleting it would take every app.
    assert not is_inside_root(str(apps_root))
    assert not is_inside_root(str(tmp_path / "elsewhere"))
    assert not is_inside_root("/")


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_makes_dir_row_and_build_session(am, db, mgr, sent):
    agent = await _make_agent(db)
    row = await am.create_application(
        name="Todo App",
        description="A todo list with checkboxes",
        agent_id=agent["id"],
        icon="✅",
    )

    assert row["status"] == "building"
    assert row["icon"] == "✅"
    assert row["entrypoint"] == "index.html"
    assert os.path.isdir(row["app_dir"])
    assert os.path.basename(row["app_dir"]) == "todo-app--" + row["id"]

    session = mgr.get_session(row["session_id"])
    assert session is not None
    assert session.origin == "application"
    assert session.working_dir == row["app_dir"]
    assert session.agent_id == agent["id"]
    assert session.name == "Build: Todo App"

    # The brief went out on that session and carries the rendering contract.
    assert len(sent) == 1
    sid, prompt = sent[0]
    assert sid == session.id
    assert "Todo App" in prompt
    assert "A todo list with checkboxes" in prompt
    assert row["app_dir"] in prompt
    assert "index.html" in prompt
    assert "STATIC FILES" in prompt


@pytest.mark.asyncio
async def test_create_appends_extra_instructions(am, db, sent):
    agent = await _make_agent(db)
    await am.create_application(
        name="Notes",
        description="A notepad",
        agent_id=agent["id"],
        instructions="Use a dark theme and a monospace font.",
    )
    assert "Use a dark theme and a monospace font." in sent[0][1]


@pytest.mark.asyncio
async def test_create_rejects_duplicate_name_case_insensitively(am, db, sent):
    agent = await _make_agent(db)
    await am.create_application(
        name="Todo", description="d", agent_id=agent["id"]
    )
    with pytest.raises(ApplicationError) as e:
        await am.create_application(
            name="  todo  ", description="d", agent_id=agent["id"]
        )
    assert e.value.status_code == 409


@pytest.mark.asyncio
async def test_create_requires_name_description_and_agent(am, db, sent):
    agent = await _make_agent(db)
    with pytest.raises(ApplicationError):
        await am.create_application(name="  ", description="d", agent_id=agent["id"])
    with pytest.raises(ApplicationError):
        await am.create_application(name="X", description=" ", agent_id=agent["id"])
    with pytest.raises(ApplicationError) as e:
        await am.create_application(name="X", description="d", agent_id="nope")
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_create_rejects_escaping_entrypoint(am, db, sent):
    agent = await _make_agent(db)
    with pytest.raises(ApplicationError):
        await am.create_application(
            name="X", description="d", agent_id=agent["id"], entrypoint="../x.html"
        )


@pytest.mark.asyncio
async def test_create_marks_failed_when_the_build_session_wont_start(
    models, am, db, mgr, monkeypatch
):
    async def boom(session_id, prompt, attachment_ids=None, *, source, **kwargs):
        assert source == "application"
        raise RuntimeError("harness exploded")
        return await models.start_message(mgr, session_id, prompt, source=source)

    monkeypatch.setattr(mgr, "start_message", boom)
    agent = await _make_agent(db)
    row = await am.create_application(
        name="Doomed", description="d", agent_id=agent["id"]
    )
    assert row["status"] == "failed"
    assert "harness exploded" in row["error"]


# ---------------------------------------------------------------------------
# Status derivation from the build session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_result_with_entrypoint_flips_to_ready(models, am, db, mgr, sent):
    row = await _create_app(am, db)
    open(os.path.join(row["app_dir"], "index.html"), "w").write("<h1>hi</h1>")

    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})

    updated = await db.get_application(row["id"])
    assert updated["status"] == "ready"
    assert updated["error"] is None
    assert updated["last_built_at"]


@pytest.mark.asyncio
async def test_result_without_entrypoint_flips_to_failed(models, am, db, mgr, sent):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    updated = await db.get_application(row["id"])
    assert updated["status"] == "failed"
    assert updated["last_built_at"]
    assert "index.html" in updated["error"]


@pytest.mark.asyncio
async def test_missing_entry_and_failed_request_have_separate_diagnostics(models, am, db, mgr, sent):
    row = await _create_app(am, db)
    await models.emit(mgr,
        {"type": "error", "session_id": row["session_id"], "message": "credit exhausted"}
    )
    updated = await am.get_application(row["id"], include_latest_build=True)
    assert updated["status"] == "failed"
    assert "index.html" in updated["error"] and "credit exhausted" not in updated["error"]
    assert updated["latest_build"]["state"] == "failed"
    assert updated["latest_build"]["error"] == "credit exhausted"
    Path(row["app_dir"], "repaired.html").write_text("<p>Ready</p>")
    repaired = await am.update_application(row["id"], entrypoint="repaired.html")
    assert repaired["status"] == "ready" and repaired["error"] is None
    assert repaired["latest_build"] == updated["latest_build"]
    assert repaired["last_built_at"] == updated["last_built_at"]


async def test_build_stays_running_through_recovery_events(models, am, db, mgr, sent):
    row = await _create_app(am, db)
    for event in (
        {"type": "result", "is_error": True, "retrying": True},
        {"type": "error", "code": "turn_timeout_retry", "retrying": True},
    ):
        await models.emit(mgr, {**event, "session_id": row["session_id"]})
        updated = await db.get_application(row["id"])
        assert updated["status"] == "building"
        assert updated["error"] is None
    open(os.path.join(row["app_dir"], "index.html"), "w").write("<h1>recovered</h1>")
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"], "is_error": False})
    assert (await db.get_application(row["id"]))["status"] == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint_exists", [True, False])
async def test_build_commit_failure_exits_and_cold_read_keeps_original_result(tmp_path, entrypoint_exists):
    artifacts = tmp_path / "application-commit"
    artifacts.mkdir()
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-s",
        str(Path(__file__).resolve()), "-o", "python_functions=_application_commit_child",
        "--basetemp", str(artifacts / "child-tests"),
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
             "OCTOPUS_TEST_APP_ENTRYPOINT": str(int(entrypoint_exists))},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    output = asyncio.create_task(process.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(output), 12)
        assert process.returncode == 70, (stdout + stderr).decode(errors="replace")
        proof = json.loads((artifacts / "proof.json").read_text())
        assert (artifacts / "actual-commit-applied").exists()
        assert not (artifacts / "result-published").exists()
        assert not (artifacts / "application-updated").exists()
        assert len((artifacts / "starts.jsonl").read_text().splitlines()) == 1
        db = Database(proof["database"])
        manager = SessionManager()
        applications = ApplicationManager()
        try:
            await db.initialize()
            deps.set_user_manager(UserManager(db))
            await manager.initialize(db)
            applications.bind(manager, db)
            row = await applications.get_application(proof["application_id"])
            # A lost terminal acknowledgment cannot publish a derived badge.
            # This existing projection has no automatic cold rebuild contract.
            assert row["status"] == "building" and row["last_built_at"] is None
            assert row["error"] is None
            assert applications.is_built(row) is entrypoint_exists
            if entrypoint_exists:
                assert Path(row["app_dir"], "index.html").read_text() == "<h1>Verified application</h1>"
            messages = await db.load_messages(proof["session_id"])
            assert [message["content"] for message in messages if message["role"] == "user"] == [proof["prompt"]]
            outcomes = [message["content"] for message in messages if message["type"] == "result"]
            assert outcomes == [proof["outcome"]]
            assert outcomes[0]["request_id"] == proof["request_id"] and outcomes[0]["status"] == "success"
            assert manager.dispatch_snapshot(proof["session_id"])["items"] == []
            assert not manager.session_is_executing(manager.get_session(proof["session_id"]))
            assert len((artifacts / "starts.jsonl").read_text().splitlines()) == 1
        finally:
            applications.shutdown()
            await db.close()
    finally:
        if process.returncode is None:
            process.kill()
        await asyncio.wait_for(output, 5)


def application_model(manager, monkeypatch, *, entrypoint_exists, starts_path=None, fail_on=None):
    from server.harness import HarnessEvent

    entered, release = asyncio.Event(), asyncio.Event()
    starts = []

    class Run(FakeRunBase):
        def __init__(self):
            super().__init__()
            self.started = asyncio.Event()

        async def _start(self, prompt, working_dir, resume_id=None, credential=None):
            starts.append(prompt)
            if starts_path is not None:
                with starts_path.open("a") as stream:
                    stream.write(json.dumps(prompt) + "\n")
            if entrypoint_exists:
                Path(working_dir, "index.html").write_text("<h1>Verified application</h1>")
            self.started.set()
            entered.set()

        async def _stream(self):
            await self.started.wait()
            await release.wait()
            if len(starts) == fail_on:
                yield HarnessEvent(type="result", is_error=True, content="Build failed validation")
            else:
                yield HarnessEvent(type="result", is_error=False)

        async def _stop_process(self):
            release.set()

        async def interrupt(self):
            await self.stop()

    monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: Run()))
    return entered, release, starts


async def _paused_build_pair(am, db, mgr, monkeypatch, *, fail_b=False, entrypoint=True):
    _, release, starts = application_model(mgr, monkeypatch, entrypoint_exists=entrypoint, fail_on=2 if fail_b else None)
    projected = asyncio.Queue()

    async def observe(sid, result):
        await am._on_completion(sid, result)
        projected.put_nowait(result)

    mgr.on_request_complete(am.BROADCAST_KEY, observe)
    release.set()
    async with asyncio.timeout(6):
        row = await _create_app(am, db)
        app_id, sid = row["id"], row["session_id"]
        await projected.get()
        previous = (await am.get_application(app_id))["last_built_at"]
        await mgr.interrupt(sid)
        queued = await am.request_build(app_id, "queued A")
        assert mgr.dispatch_snapshot(sid)["paused"]
        b = await mgr.start_message(sid, "priority B", source="human")
        result = await projected.get()
        assert result.request_id == b.request_id
        assert result.outcome.status == ("failed" if fail_b else "success")
        assert (await am.get_application(app_id))["status"] == "building"
        return row, previous, projected, starts, queued["latest_build"]["request_id"], b.request_id


@pytest.mark.parametrize(("fail_b", "entrypoint"), [(False, True), (True, True), (False, False)])
async def test_last_queued_exit_projects_latest_admitted_build(am, db, mgr, monkeypatch, fail_b, entrypoint):
    row, previous, projected, starts, a, b = await _paused_build_pair(
        am, db, mgr, monkeypatch, fail_b=fail_b, entrypoint=entrypoint,
    )
    app_id, sid = row["id"], row["session_id"]
    async with asyncio.timeout(6):
        await mgr.resume_dispatch(sid)
        assert (await projected.get()).request_id == a
        assert "priority B" in starts[1] and "queued A" in starts[2]
        final = await am.get_application(app_id, include_latest_build=True)
        assert final["status"] == ("ready" if entrypoint else "failed")
        assert final["latest_build"]["request_id"] == b
        assert final["latest_build"]["state"] == ("failed" if fail_b else "succeeded")
        assert final["last_built_at"] > previous


async def test_older_completion_cannot_supply_a_missing_latest_terminal(am, db, mgr, models, sent):
    row = await _create_app(am, db)
    sid = row["session_id"]
    Path(row["app_dir"], "index.html").write_text("Available")
    await db.admit_client_submission(sid, "newer", "newer-digest", "request-b",
        payload={"operation": {"kind": "message", "content": "B", "attachment_ids": []}},
        receipt={"accepted": True, "disposition": "accepted"})
    assert await db.claim_client_submission(sid, "request-b", "request-b", "controlled-model")
    await db.complete_client_submission(sid, "request-b", owner="request-b", state="unknown", reason="unavailable")
    await models.emit(mgr, {"type": "result", "session_id": sid})
    final = await am.get_application(row["id"], include_latest_build=True)
    assert final["status"] == "ready" and final["last_built_at"] is None
    assert final["latest_build"]["request_id"] == "request-b"
    assert final["latest_build"]["state"] == "unconfirmed"


@pytest.mark.parametrize("race", ["newer", "rebind", "deletion", "blocked", "latest_writer", "rewind", "retired"])
async def test_reverse_build_rechecks_eligibility_at_commit(am, db, mgr, monkeypatch, race):
    from server.bg_tasks import bg_task_manager

    row, previous, projected, _, a, b = await _paused_build_pair(am, db, mgr, monkeypatch)
    app_id, sid = row["id"], row["session_id"]
    project = db.project_application_terminal
    first_attempt = asyncio.Event()
    holder = None

    async def change_after_entry_check(*args, **kwargs):
        nonlocal holder
        if first_attempt.is_set():
            return await project(*args, **kwargs)
        if race == "newer":
            await db.admit_client_submission(sid, "newer", "newer-digest", "request-c",
                payload={"operation": {"kind": "message", "content": "C", "attachment_ids": []}},
                receipt={"accepted": True, "disposition": "accepted"})
        elif race == "rebind":
            replacement = await mgr.create_session(
                agent_id=row["agent_id"], working_dir=row["app_dir"], origin="application", app_id=app_id,
            )
            await db.update_application(app_id, session_id=replacement.id)
        elif race == "deletion":
            await db.set_application_deletion(app_id, {"phase": "retiring", "keep_files": True})
        elif race == "blocked":
            db.blocked_app_writers.add(app_id)
        elif race in {"rewind", "retired"}:
            holder = await am.acquire_rewind_write_lease(app_id, row["app_dir"], mgr.get_session(sid))
            Path(row["app_dir"], "index.html").unlink()
            if race == "retired":
                await am.release_write_holder(holder)
        else:
            holder = am.try_claim_write_turn(app_id, mgr.get_session(sid), b, None)
            assert holder is not None
            # B's execution holder can retire before its child writer.
            await am.prepare_write_lease(holder)
            monkeypatch.setattr(bg_task_manager, "_db", db)
            child = SimpleNamespace(work_id=None, caller=holder.lease.caller, writer_retired=False)
            monkeypatch.setitem(bg_task_manager._starting, "child-b", child)
            await am.release_write_holder(holder)
            assert not holder.lease.released.is_set()
        try:
            return await project(*args, **kwargs)
        finally:
            first_attempt.set()

    monkeypatch.setattr(db, "project_application_terminal", change_after_entry_check)
    async with asyncio.timeout(6):
        try:
            await mgr.resume_dispatch(sid)
            await first_attempt.wait()
            current = await am.get_application(app_id, include_latest_build=True)
            if race == "retired":
                assert current["status"] != "ready"
            else:
                assert current["status"] == "building"
                assert current["last_built_at"] == previous
            if race == "newer":
                assert current["latest_build"]["request_id"] == "request-c"
            if race == "rebind":
                assert current["session_id"] and current["session_id"] != sid
        finally:
            if race == "latest_writer":
                bg_task_manager._starting.pop("child-b", None)
                bg_task_manager._notify_work_retired(None)
            await am.release_write_holder(holder)
        assert (await projected.get()).request_id == a
        if race == "latest_writer":
            assert (await am.get_application(app_id))["status"] == "ready"
        if race in {"rewind", "retired"}:
            final = await am.get_application(app_id, include_latest_build=True)
            assert final["status"] == "failed" and final["last_built_at"] > previous
            assert final["latest_build"]["request_id"] == b


async def test_failed_builder_retires_before_reopening_and_restored_session_can_build(am, db, mgr, monkeypatch):
    from tests.session_runtime import fail_destination_owner

    entered, release, starts = application_model(mgr, monkeypatch, entrypoint_exists=True)
    row = await _create_app(am, db)
    sid = row["session_id"]
    await asyncio.wait_for(entered.wait(), 3)
    session = mgr.get_session(sid)
    backend = session._run.backend
    stop = backend.stop
    stopping, allow_stop = asyncio.Event(), asyncio.Event()
    finished = asyncio.Queue()

    async def held_stop(*args, **kwargs):
        stopping.set()
        await allow_stop.wait()
        await stop(*args, **kwargs)

    async def observe(session_id, completion):
        await am._on_completion(session_id, completion)
        finished.put_nowait(completion)

    monkeypatch.setattr(backend, "stop", held_stop)
    mgr.on_request_complete(am.BROADCAST_KEY, observe)
    queued = await am.request_build(row["id"], "Queued before failure")
    queued_id = queued["latest_build"]["request_id"]
    try:
        owner = await fail_destination_owner(mgr, session, monkeypatch)
        await asyncio.wait_for(stopping.wait(), 3)
        assert (await am.get_application(row["id"]))["status"] == "building"
        assert finished.empty()
        allow_stop.set()
        await asyncio.wait_for(asyncio.shield(owner.state_cleanup), 3)
        ended = [await asyncio.wait_for(finished.get(), 3) for _ in range(2)]
        old = next(c for c in ended if c.request_id == queued_id)
        previous = await am.get_application(row["id"], include_latest_build=True)
        assert previous["status"] == "ready" and previous["last_built_at"] is None
        assert previous["latest_build"]["request_id"] == queued_id
        assert previous["latest_build"]["state"] == "unconfirmed"

        async with db.transaction(write=True) as tx:
            await tx.execute("CREATE TEMP TRIGGER refuse_retirement BEFORE UPDATE OF execution_state ON client_submissions "
                             "BEGIN SELECT RAISE(ABORT,'retirement refused'); END")
        with pytest.raises(sqlite3.IntegrityError, match="retirement refused"):
            await mgr.archive_session(sid, replace=False)
        assert not (await db.get_session_binding(sid))["archived"]
        assert (await db.get_submission_for_request(sid, queued_id))["execution_state"] == "pending"
        async with db.transaction(write=True) as tx:
            await tx.execute("DROP TRIGGER refuse_retirement")
        await mgr.archive_session(sid, replace=False)
        await mgr.unarchive_session(sid, row["user_id"])
        restored = await am.get_application(row["id"], include_latest_build=True)
        assert restored["latest_build"] == previous["latest_build"]
        next_build = await am.request_build(row["id"], "Explicit follow-up")
        rid = next_build["latest_build"]["request_id"]
        assert rid != queued_id and next_build["session_id"] == sid
        assert next_build["latest_build"]["state"] == "building"
        await am._on_completion(sid, old)
        assert (await am.get_application(row["id"]))["status"] == "building"
        await mgr.resume_dispatch(sid)
        result = await asyncio.wait_for(finished.get(), 5)
        assert result.request_id == rid and result.outcome.status == "success"
        await am._on_completion(sid, old)
        current = await am.get_application(row["id"], include_latest_build=True)
        assert current["status"] == "ready" and current["last_built_at"]
        assert current["latest_build"] == {"state": "succeeded", "request_id": rid, "error": None}
        assert len(starts) == 2
    finally:
        allow_stop.set()
        release.set()
        await mgr.close_session_owners()


async def test_entrypoint_patch_during_active_build_preserves_building(am, db, mgr, monkeypatch):
    from server.app_backends import backend_supervisor

    entered, release, starts = application_model(mgr, monkeypatch, entrypoint_exists=True)
    row = await _create_app(am, db)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        updated = await am.update_application(row["id"], row["user_id"], entrypoint="index.html")
        assert updated["status"] == "building" and updated["last_built_at"] is None
        assert backend_supervisor.is_build_paused(row["id"])
    finally:
        release.set()
        await mgr.await_session_execution(row["session_id"], timeout=2)


async def test_entrypoint_patch_during_creation_keeps_preparation_with_original_owner(am, db, mgr, monkeypatch):
    from server.app_backends import backend_supervisor

    entered, release, _ = application_model(mgr, monkeypatch, entrypoint_exists=True)
    patches = []

    async def patch_created(event):
        if event.get("type") == "application_created":
            row = event["application"]
            Path(row["app_dir"], "index.html").write_text("<p>Prepared files</p>")
            patches.append(await am.update_application(row["id"], entrypoint="index.html"))
            assert not backend_supervisor.is_build_paused(row["id"])

    mgr.on_broadcast("patch-app-preparation", patch_created)
    row = await _create_app(am, db)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert len(patches) == 1 and patches[0]["status"] == "building" and patches[0]["last_built_at"] is None
    finally:
        release.set()
        await mgr.await_session_execution(row["session_id"], timeout=2)
        mgr.remove_broadcast("patch-app-preparation")


async def test_idle_direct_chat_publishes_building_while_preparing_input(am, db, mgr, monkeypatch):
    from server import fork_helpers

    entered, release, starts = application_model(mgr, monkeypatch, entrypoint_exists=True)
    ready, building = asyncio.Event(), asyncio.Event()

    async def observe(event):
        if event.get("type") == "application_updated":
            (ready if event["application"]["status"] == "ready" else building).set()

    mgr.on_broadcast("preparing-app-notice", observe)
    row = await _create_app(am, db)
    await asyncio.wait_for(entered.wait(), 2)
    release.set()
    await asyncio.wait_for(ready.wait(), 2)
    await mgr.await_session_execution(row["session_id"], timeout=2)
    preparing, proceed = asyncio.Event(), asyncio.Event()
    anchor = fork_helpers.capture_git_anchor

    async def hold_prepare(*args, **kwargs):
        preparing.set()
        await proceed.wait()
        return await anchor(*args, **kwargs)

    building.clear()
    monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_prepare)
    try:
        assert (await mgr.start_message(row["session_id"], "Build after preparation", source="human")).accepted
        await asyncio.wait_for(preparing.wait(), 2)
        await asyncio.wait_for(building.wait(), 2)
        assert len(starts) == 1
        patched = await am.update_application(row["id"], entrypoint="index.html")
        assert patched["status"] == "building"
    finally:
        proceed.set()
        await mgr.interrupt(row["session_id"])
        mgr.remove_broadcast("preparing-app-notice")


@pytest.mark.parametrize("paused", [False, True])
async def test_direct_chat_acceptance_projects_building_before_memory_handoff(am, db, mgr, monkeypatch, paused):
    entered, release, _ = application_model(mgr, monkeypatch, entrypoint_exists=True)
    ready, building = asyncio.Event(), asyncio.Event()

    async def observe(event):
        if event.get("type") == "application_updated":
            status = event["application"]["status"]
            if status == "ready":
                ready.set()
            if status == "building":
                building.set()

    mgr.on_broadcast("atomic-app-input", observe)
    row = await _create_app(am, db)
    await asyncio.wait_for(entered.wait(), 2)
    release.set()
    await asyncio.wait_for(ready.wait(), 2)
    await mgr.await_session_execution(row["session_id"], timeout=2)
    previous = await am.get_application(row["id"])
    if paused:
        await mgr.interrupt(row["session_id"])
    building.clear()
    committed, handoff = asyncio.Event(), asyncio.Event()
    admit = db.admit_client_submission

    async def hold_after_commit(*args, **kwargs):
        result = await admit(*args, **kwargs)
        committed.set()
        await handoff.wait()
        return result

    monkeypatch.setattr(db, "admit_client_submission", hold_after_commit)
    submitted = asyncio.create_task(mgr.start_message(row["session_id"], "Another build", source="bg"))
    try:
        await asyncio.wait_for(committed.wait(), 2)
        current = await am.get_application(row["id"])
        assert current["status"] == "building" and current["error"] is None
        assert current["last_built_at"] == previous["last_built_at"]
        assert mgr.dispatch_snapshot(row["session_id"])["items"] == []
        patched = await am.update_application(row["id"], entrypoint="index.html")
        assert patched["status"] == "building" and patched["last_built_at"] == previous["last_built_at"]
        handoff.set()
        assert (await asyncio.wait_for(submitted, 2)).accepted
        await asyncio.wait_for(building.wait(), 2)
        if paused:
            assert mgr.dispatch_snapshot(row["session_id"])["paused"]
            assert (await am.get_application(row["id"]))["status"] == "building"
    finally:
        handoff.set()
        await asyncio.wait_for(submitted, 2)
        await mgr.interrupt(row["session_id"])
        mgr.remove_broadcast("atomic-app-input")


async def test_old_and_carried_completions_cannot_repeat_backend_retirement(am, db, mgr, monkeypatch):
    from dataclasses import replace

    from server.app_backends import backend_supervisor

    entered, release, _ = application_model(mgr, monkeypatch, entrypoint_exists=True)
    completed = asyncio.get_running_loop().create_future()
    projected = asyncio.Event()
    pauses = []
    reopens = []
    orig_pause = backend_supervisor.pause_for_build
    orig_reopen = backend_supervisor.reopen_after_build

    async def capture(sid, completion):
        if not completed.done():
            completed.set_result(completion)

    async def track_pause(app_id, app_dir, **kwargs):
        pauses.append(app_id)
        return await orig_pause(app_id, app_dir, **kwargs)

    def track_reopen(app_id, app_dir, **kwargs):
        reopens.append(app_id)
        return orig_reopen(app_id, app_dir, **kwargs)

    async def observe(event):
        if event.get("type") == "application_updated" and event["application"]["status"] == "ready":
            projected.set()

    mgr.on_request_complete("capture-app-completion", capture)
    mgr.on_broadcast("observe-app-completion", observe)
    monkeypatch.setattr(backend_supervisor, "pause_for_build", track_pause)
    monkeypatch.setattr(backend_supervisor, "reopen_after_build", track_reopen)
    row = await _create_app(am, db)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        completion = await asyncio.wait_for(completed, 2)
        await asyncio.wait_for(projected.wait(), 2)
        await mgr.await_session_execution(row["session_id"], timeout=2)
        assert len(pauses) == 1
        assert len(reopens) == 1
        await am._on_completion(row["session_id"], replace(completion, input_request_id="carried-steer"))
        await am._on_completion(row["session_id"], completion)
        assert len(pauses) == 1
        assert len(reopens) == 1
        assert not backend_supervisor.is_build_paused(row["id"])
    finally:
        release.set()
        await mgr.await_session_execution(row["session_id"], timeout=2)
        mgr.remove_request_complete("capture-app-completion")
        mgr.remove_broadcast("observe-app-completion")


async def test_draining_chat_releases_only_the_application_observers_waiting_for_storage(am, db, mgr, models, monkeypatch):
    agent = await db.get_system_agent()
    session = await mgr.create_session(agent["id"], "Ordinary chat")
    receipt = await models.start_message(mgr, session.id, "No application is bound")
    waiting, locked, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    discover = db.get_applications_for_session
    holder = None

    async def keep_healthy_lock():
        async with db.transaction():
            locked.set()
            await release.wait()

    async def observe_behind_writer(session_id, **options):
        nonlocal holder
        if asyncio.current_task().get_name().startswith("request-completion-"):
            holder = asyncio.create_task(keep_healthy_lock())
            await locked.wait()
            waiting.set()
        return await discover(session_id, **options)

    monkeypatch.setattr(db, "get_applications_for_session", observe_behind_writer)
    try:
        await models.emit(mgr, {"type": "result", "session_id": session.id}, wait=False)
        await asyncio.wait_for(waiting.wait(), 2)
        assert (await receipt.wait()).recording_state == "committed"
        assert await mgr.drain_turns(timeout=.3) == 0
        assert holder is not None and not holder.done()
        assert not mgr._owned_tasks
    finally:
        release.set()
        if holder is not None:
            await holder


@pytest.mark.parametrize("stage", [
    "before_discovery", "waiting_for_storage", "before_projection", "slow_sql", "sqlite_begin", "late_begin",
])
async def test_shutdown_preserves_a_committed_build_before_observer_acquires_storage(
    am, db, mgr, sent, models, monkeypatch, tmp_path, stage,
):
    row = await _create_app(am, db)
    Path(row["app_dir"], "index.html").write_text("<p>Completed before shutdown</p>")
    session_id = row["session_id"]
    root = models.pending(mgr, session_id).receipt
    waiting, release, locked, release_lock = (asyncio.Event() for _ in range(4))
    discover, project = db.get_applications_for_session, db.project_application_terminal
    holder = None

    async def hold_storage():
        async with db.transaction():
            locked.set()
            await release_lock.wait()

    async def hold_before_discovery(session_id, **options):
        nonlocal holder
        if asyncio.current_task().get_name().startswith("request-completion-"):
            if stage == "waiting_for_storage":
                holder = asyncio.create_task(hold_storage())
                await locked.wait()
            waiting.set()
            if stage in {"before_discovery", "slow_sql", "sqlite_begin", "late_begin"}:
                await release.wait()
        return await discover(session_id, **options)

    async def hold_before_projection(*args, **options):
        if asyncio.current_task().get_name().startswith("request-completion-"):
            waiting.set()
            await release.wait()
        return await project(*args, **options)

    if stage == "before_projection":
        monkeypatch.setattr(db, "project_application_terminal", hold_before_projection)
    else:
        monkeypatch.setattr(db, "get_applications_for_session", hold_before_discovery)
    try:
        await models.emit(mgr, {"type": "result", "session_id": session_id}, wait=False)
        await asyncio.wait_for(waiting.wait(), 2)
        assert (await root.wait()).recording_state == "committed"
        mgr.close_admission()
        release.set()
        await mgr.drain_turns()
        if holder is not None:
            from server.db.base import DatabaseLockAdmissionClosed

            assert not holder.done()
            with pytest.raises(DatabaseLockAdmissionClosed):
                await am.confirm_shutdown_projections(lock_timeout=.02)
            release_lock.set()
            await holder
        terminal = await db.get_committed_terminal(session_id, root.request_id)
        assert terminal["status"] == "success"
        if stage == "sqlite_begin":
            from contextlib import closing

            from server.db.base import DatabaseBusy

            # Contend inside SQLite while Octopus's transaction lock stays
            # free. BEGIN IMMEDIATE has to open all attached write databases.
            contention_path = tmp_path / "shutdown-build-contention.sqlite3"
            [(busy_timeout,)] = await db.conn.execute_fetchall("PRAGMA busy_timeout")
            async with db.conn.execute("ATTACH DATABASE ? AS contended", (str(contention_path),)):
                pass
            execute = db.conn.execute

            def execute_after_attach(sql, parameters=()):
                # Compile BEGIN against the new attachment instead of reusing
                # the statement cached by the application fixtures.
                if sql == "BEGIN IMMEDIATE":
                    sql += " -- attached contention fixture"
                return execute(sql, parameters)

            try:
                # Return the file lock refusal immediately inside the test's deadline.
                async with db.conn.execute("PRAGMA busy_timeout = 0"):
                    pass
                with monkeypatch.context() as contention, closing(sqlite3.connect(contention_path)) as peer:
                    contention.setattr(db.conn, "execute", execute_after_attach)
                    peer.execute("BEGIN IMMEDIATE").close()
                    async with asyncio.timeout(.4):
                        with pytest.raises(DatabaseBusy, match="SQLite did not grant transaction ownership") as refused:
                            await am.confirm_shutdown_projections(lock_timeout=.04)
                    assert refused.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    assert await db.get_committed_terminal(session_id, root.request_id) == terminal
                    assert (await db.get_application(row["id"]))["status"] == "building"
                    db.health.require_healthy()
            finally:
                async with db.conn.execute(f"PRAGMA busy_timeout = {busy_timeout}"):
                    pass
                async with db.conn.execute("DETACH DATABASE contended"):
                    pass
        if stage == "late_begin":
            from server.db.base import DatabaseAdmissionExpired

            execute = db.conn.execute

            async def delayed_begin(sql, parameters=()):
                cursor = await execute(sql, parameters)
                if sql == "BEGIN IMMEDIATE":
                    await asyncio.sleep(.15)
                return cursor

            with monkeypatch.context() as delay:
                delay.setattr(db.conn, "execute", delayed_begin)
                with pytest.raises(DatabaseAdmissionExpired):
                    await am.confirm_shutdown_projections(lock_timeout=.1)
            assert await db.get_committed_terminal(session_id, root.request_id) == terminal
            assert (await db.get_application(row["id"]))["status"] == "building"
        if stage == "slow_sql":
            execute = db.conn.execute
            reads = []

            async def slow_select(sql, parameters=()):
                cursor = await execute(sql, parameters)
                if "FROM applications WHERE" in sql:
                    reads.append(sql)
                    await asyncio.sleep(.06)
                return cursor

            monkeypatch.setattr(db.conn, "execute", slow_select)
            await am.confirm_shutdown_projections(lock_timeout=.1)
            assert len(reads) >= 3
        else:
            await am.confirm_shutdown_projections()
        assert (await db.get_application(row["id"]))["status"] == "ready"
    finally:
        release.set()
        release_lock.set()
        if holder is not None:
            await holder


async def test_drain_confirms_an_acquired_application_projection(am, db, mgr, sent, models, monkeypatch):
    row = await _create_app(am, db)
    Path(row["app_dir"], "index.html").write_text("<p>Ready</p>")
    committed, release_commit, sealing = (asyncio.Event() for _ in range(3))
    project, commit = db.project_application_terminal, db.conn.commit
    owner = None

    async def mark_projection(*args, **kwargs):
        nonlocal owner
        owner = asyncio.current_task()
        try:
            return await project(*args, **kwargs)
        finally:
            owner = None

    async def hold_commit():
        await commit()
        if db._write_owner is owner:
            committed.set()
            await release_commit.wait()

    async def drain():
        mgr.close_admission()
        sealing.set()
        return await mgr.drain_turns()

    monkeypatch.setattr(db, "project_application_terminal", mark_projection)
    monkeypatch.setattr(db.conn, "commit", hold_commit)
    closure = None
    try:
        await models.emit(mgr, {"type": "result", "session_id": row["session_id"]}, wait=False)
        await asyncio.wait_for(committed.wait(), 2)
        closure = asyncio.create_task(drain())
        await asyncio.wait_for(sealing.wait(), 2)
        assert not closure.done()
        release_commit.set()
        assert await asyncio.wait_for(closure, 2) == 0
        assert (await db.get_application(row["id"]))["status"] == "ready"
        assert not mgr._owned_tasks
        db.health.require_healthy()
    finally:
        release_commit.set()
        if closure is not None:
            await asyncio.gather(closure, return_exceptions=True)


@pytest.mark.parametrize("input_first", [True, False])
async def test_completion_and_new_input_are_ordered_by_the_store(am, db, mgr, monkeypatch, input_first):
    from server.app_backends import backend_supervisor

    entered, release, _ = application_model(mgr, monkeypatch, entrypoint_exists=True)
    evaluating, proceed, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    project = db.project_application_terminal
    notices = []

    async def hold_projection(*args, **kwargs):
        if input_first:
            evaluating.set()
            await proceed.wait()
        result = await project(*args, **kwargs)
        if not input_first:
            evaluating.set()
            await proceed.wait()
        finished.set()
        return result

    async def observe(event):
        if event.get("type") == "application_updated":
            notices.append(event["application"]["status"])

    mgr.on_broadcast("ordered-app-projection", observe)
    monkeypatch.setattr(db, "project_application_terminal", hold_projection)
    row = await _create_app(am, db)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        await asyncio.wait_for(evaluating.wait(), 2)
        await mgr.await_session_execution(row["session_id"], timeout=2)
        await mgr.interrupt(row["session_id"])
        receipt = await mgr.start_message(row["session_id"], "Later queued build", source="bg")
        assert receipt.accepted
        assert (await am.get_application(row["id"]))["status"] == "building"
        proceed.set()
        await asyncio.wait_for(finished.wait(), 2)
        # Wait for this consumer's publication without executing the queue.
        async with asyncio.timeout(2):
            while any(task.get_name().startswith("request-completion-") and not task.done()
                      for task in mgr._owned_tasks):
                await asyncio.sleep(0)
        current = await am.get_application(row["id"])
        assert current["status"] == "building"
        assert bool(current["last_built_at"]) is (not input_first)
        assert not backend_supervisor.is_build_paused(row["id"])
        assert notices[-1] == "building"
    finally:
        release.set()
        proceed.set()
        await mgr.interrupt(row["session_id"])
        mgr.remove_broadcast("ordered-app-projection")


async def test_app_retirement_releases_only_the_original_writer_during_terminal_publication(am, db, mgr, monkeypatch):
    entered, finish, _ = application_model(mgr, monkeypatch, entrypoint_exists=True)
    row = await _create_app(am, db)
    sid = row["session_id"]
    await asyncio.wait_for(entered.wait(), 3)
    session = mgr.get_session(sid)
    execution = mgr._session_owners[id(session)].runtime.current
    holder = execution.app_write_holder
    assert holder is not None
    releases = []
    release = am.release_write_holder
    publishing, deliver = asyncio.Event(), asyncio.Event()
    releasing, finish_release = asyncio.Event(), asyncio.Event()

    async def observe_release(original):
        releases.append(original)
        await release(original)
        releasing.set()
        await finish_release.wait()

    async def subscriber(event):
        if event.get("terminal") and event.get("session_id") == sid:
            publishing.set()
            await deliver.wait()

    monkeypatch.setattr(am, "release_write_holder", observe_release)
    mgr.on_broadcast("terminal-writer", subscriber)
    successor = None
    retirement = None
    try:
        finish.set()
        await asyncio.wait_for(publishing.wait(), 3)
        retirement = asyncio.create_task(mgr.retire_application_writers([sid]))
        await asyncio.wait_for(releasing.wait(), 3)
        assert holder.released and execution.app_write_holder is None
        assert not execution.completed.done()
        successor = am.try_claim_write_turn(row["id"], session, "successor", None)
        assert successor is not None
        deliver.set()
        async with asyncio.timeout(3):
            while execution.phase != "finishing":
                await asyncio.sleep(.01)
        assert not execution.completed.done() and not retirement.done()
        finish_release.set()
        await asyncio.wait_for(retirement, 3)
        await asyncio.wait_for(asyncio.shield(execution.completed), 3)
        assert releases == [holder] and not successor.released
        assert am.try_claim_write_turn(row["id"], session, "other", None) is None
    finally:
        deliver.set()
        finish_release.set()
        if retirement is not None:
            await asyncio.gather(retirement, return_exceptions=True)
        mgr.remove_broadcast("terminal-writer")
        await release(successor)


async def test_waiting_application_subscriber_finishes_on_current_building(am, db, mgr, monkeypatch):
    entered, release, _ = application_model(mgr, monkeypatch, entrypoint_exists=True)
    ready = asyncio.Event()

    async def initial(event):
        if event.get("type") == "application_updated" and event["application"]["status"] == "ready":
            ready.set()

    mgr.on_broadcast("initial-app-ready", initial)
    row = await _create_app(am, db)
    await asyncio.wait_for(entered.wait(), 2)
    release.set()
    await asyncio.wait_for(ready.wait(), 2)
    await mgr.await_session_execution(row["session_id"], timeout=2)
    await mgr.interrupt(row["session_id"])
    subscriber_entered, subscriber_release, queued_notice = asyncio.Event(), asyncio.Event(), asyncio.Event()
    notices = []

    async def waiting_subscriber(event):
        if event.get("type") == "queued":
            queued_notice.set()
        if event.get("type") != "application_updated":
            return
        status = event["application"]["status"]
        if status == "ready":
            subscriber_entered.set()
            await subscriber_release.wait()
        notices.append(status)

    mgr.on_broadcast("waiting-app-subscriber", waiting_subscriber)
    patched = asyncio.create_task(am.update_application(row["id"], entrypoint="index.html"))
    try:
        await asyncio.wait_for(subscriber_entered.wait(), 2)
        assert (await mgr.start_message(row["session_id"], "Later queued build", source="bg")).accepted
        assert (await am.get_application(row["id"]))["status"] == "building"
        # Let the original session publisher deliver its admission notice.
        await asyncio.wait_for(queued_notice.wait(), 2)
        subscriber_release.set()
        await asyncio.wait_for(patched, 2)
        assert notices[-1] == "building"
    finally:
        subscriber_release.set()
        await asyncio.gather(patched, return_exceptions=True)
        mgr.remove_broadcast("initial-app-ready")
        mgr.remove_broadcast("waiting-app-subscriber")


async def _application_commit_child(tmp_path, tmp_path_factory, monkeypatch):
    artifacts = tmp_path_factory.getbasetemp().parent
    monkeypatch.setattr(settings, "applications_dir", str(artifacts / "applications"))
    database_path = tmp_path / "application.db"
    db = Database(str(database_path))
    await db.initialize()
    await create_account(db, extra_roots=[artifacts])
    manager = SessionManager()
    await manager.initialize(db)
    applications = ApplicationManager()
    applications.bind(manager, db)
    entered, release, starts = application_model(
        manager, monkeypatch, entrypoint_exists=os.environ["OCTOPUS_TEST_APP_ENTRYPOINT"] == "1",
        starts_path=artifacts / "starts.jsonl",
    )
    proof = {"database": str(database_path)}
    terminal = None
    execute, commit = db.conn.execute, db.conn.commit

    async def terminal_sql(sql, parameters=()):
        nonlocal terminal
        cursor = await execute(sql, parameters)
        if sql.startswith("INSERT INTO messages ") and parameters[3] == "result":
            terminal = json.loads(parameters[4])
        return cursor

    async def lost_driver_acknowledgment():
        if terminal is None:
            return await commit()
        await commit()
        proof["outcome"] = terminal
        (artifacts / "proof.json").write_text(json.dumps(proof))
        (artifacts / "actual-commit-applied").touch()
        raise OSError("actual application terminal commit acknowledgment lost")

    async def observe(event):
        if event.get("type") == "result":
            (artifacts / "result-published").touch()
        if event.get("type") == "application_updated" and event["application"]["status"] != "building":
            (artifacts / "application-updated").touch()

    monkeypatch.setattr(db.conn, "execute", terminal_sql)
    monkeypatch.setattr(db.conn, "commit", lost_driver_acknowledgment)
    manager.on_broadcast("application-commit-proof", observe)
    row = await _create_app(applications, db)
    proof.update(application_id=row["id"], session_id=row["session_id"])
    await asyncio.wait_for(entered.wait(), 3)
    inputs = [message for message in await db.load_messages(row["session_id"]) if message["role"] == "user"]
    assert len(inputs) == 1
    proof.update(prompt=inputs[0]["content"], request_id=inputs[0]["tool_input"]["request_context"]["request_id"])
    assert len(starts) == 1
    release.set()
    await asyncio.wait_for(asyncio.Event().wait(), 8)


@pytest.mark.parametrize("entrypoint_exists", [True, False])
async def test_committed_build_result_derives_status_once(am, db, mgr, monkeypatch, entrypoint_exists):
    entered, release, starts = application_model(mgr, monkeypatch, entrypoint_exists=entrypoint_exists)
    terminal = asyncio.get_running_loop().create_future()
    updates = []
    application_updated = asyncio.Event()

    async def observe(event):
        if event.get("type") == "result" and not terminal.done():
            terminal.set_result(event)
        if event.get("type") == "application_updated" and event["application"]["status"] != "building":
            updates.append(event)
            application_updated.set()

    mgr.on_broadcast("committed-build-proof", observe)
    row = await _create_app(am, db)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        event = await asyncio.wait_for(terminal, 2)
        await mgr.await_session_execution(row["session_id"], timeout=2)
        await asyncio.wait_for(application_updated.wait(), 2)
        restored = await am.get_application(row["id"])
        assert event["content"]["status"] == "success"
        assert await db.get_committed_terminal(row["session_id"], event["request_id"]) == event["content"]
        assert restored["status"] == ("ready" if entrypoint_exists else "failed")
        if entrypoint_exists:
            assert restored["error"] is None and restored["last_built_at"]
        else:
            assert "index.html" in restored["error"] and "unconfirmed" not in restored["error"].lower()
        assert len(starts) == 1 and len(updates) == 1
        assert await mgr.resume_dispatch(row["session_id"], resume_queue=False)
        assert len(starts) == 1 and len(updates) == 1
    finally:
        release.set()
        await mgr.await_session_execution(row["session_id"], timeout=2)
        mgr.remove_broadcast("committed-build-proof")


async def test_conflicting_build_outcome_reports_domain_error_without_retrying_storage(am, db, mgr, monkeypatch):
    from server.models import TurnOutcome

    entered, release, starts = application_model(mgr, monkeypatch, entrypoint_exists=True)
    conflict = asyncio.get_running_loop().create_future()
    updates = []
    application_updated = asyncio.Event()

    async def observe(event):
        if event.get("type") == "recording_failed" and not conflict.done():
            conflict.set_result(event)
        if event.get("type") == "application_updated" and event["application"]["status"] != "building":
            updates.append(event)
            application_updated.set()

    mgr.on_broadcast("conflicting-build-proof", observe)
    row = await _create_app(am, db)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        messages = await db.load_messages(row["session_id"])
        assert len(messages) == 1 and messages[0]["role"] == "user"
        request_id = messages[0]["tool_input"]["request_context"]["request_id"]
        committed = TurnOutcome(request_id=request_id, status="failed", message="Previously committed original outcome").model_dump()
        await db.record_terminal(
            request_id=request_id, session_id=row["session_id"], seq=1, role="system", type="result",
            content=committed, is_error=True, created_at="2026-10-21T00:00:00+00:00",
        )
        release.set()
        event = await asyncio.wait_for(conflict, 2)
        assert event["request_id"] == request_id and event["terminal"] is False
        assert event["message"] == "This request conflicts with an already recorded outcome."
        await mgr.await_session_execution(row["session_id"], timeout=2)
        await asyncio.wait_for(application_updated.wait(), 2)
        failed = await am.get_application(row["id"], include_latest_build=True)
        assert failed["status"] == "ready" and failed["last_built_at"] is None
        assert failed["error"] is None
        assert failed["latest_build"] == {
            "state": "failed",
            "request_id": request_id,
            "error": "Previously committed original outcome",
        }
        assert await db.get_committed_terminal(row["session_id"], request_id) == committed
        assert len(starts) == 1 and len(updates) == 1
        assert await mgr.resume_dispatch(row["session_id"], resume_queue=False)
        assert await db.get_committed_terminal(row["session_id"], request_id) == committed
        assert len(starts) == 1 and len(updates) == 1
    finally:
        release.set()
        await mgr.await_session_execution(row["session_id"], timeout=2)
        mgr.remove_broadcast("conflicting-build-proof")


@pytest.mark.asyncio
async def test_a_written_app_stays_ready_even_if_the_turn_errored(models, am, db, mgr, sent):
    """The filesystem is the source of truth: an agent that wrote a perfectly
    good app and *then* hit an error still produced a working application."""
    row = await _create_app(am, db)
    open(os.path.join(row["app_dir"], "index.html"), "w").write("<h1>hi</h1>")
    await models.emit(mgr,
        {"type": "error", "session_id": row["session_id"], "message": "late failure"}
    )
    assert (await db.get_application(row["id"]))["status"] == "ready"


@pytest.mark.asyncio
async def test_running_status_returns_the_app_to_building(models, am, db, mgr, sent, monkeypatch):
    row = await _create_app(am, db)
    open(os.path.join(row["app_dir"], "index.html"), "w").write("<h1>hi</h1>")
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    assert (await db.get_application(row["id"]))["status"] == "ready"

    # A change typed straight into the build session's chat — no REST call.
    monkeypatch.setattr(mgr, "start_message", models.start_for(mgr))
    await mgr.start_message(row["session_id"], "Change this application through chat.")
    await models.emit(mgr,
        {"type": "status", "session_id": row["session_id"], "status": "running"}
    )
    assert (await db.get_application(row["id"]))["status"] == "building"

    await models.emit(mgr,
        {"type": "status", "session_id": row["session_id"], "status": "idle"}
    )
    assert (await db.get_application(row["id"]))["status"] == "building"


@pytest.mark.asyncio
async def test_events_for_other_sessions_are_ignored(models, am, db, mgr, sent):
    row = await _create_app(am, db)
    agent = await _make_agent(db, "Bystander")
    other = await mgr.create_session(agent_id=agent["id"], name="unrelated")
    open(os.path.join(row["app_dir"], "index.html"), "w").write("x")
    await models.emit(mgr, {"type": "result", "session_id": other.id})
    assert (await db.get_application(row["id"]))["status"] == "building"


@pytest.mark.asyncio
async def test_broadcasts_carry_the_row(models, am, db, mgr, sent):
    seen: list[dict] = []

    mgr.on_broadcast("test-sink", lambda m: seen.append(m))
    row = await _create_app(am, db)
    created = [m for m in seen if m["type"] == "application_created"]
    assert created and created[0]["application"]["id"] == row["id"]

    open(os.path.join(row["app_dir"], "index.html"), "w").write("x")
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    updated = [m for m in seen if m["type"] == "application_updated"]
    assert updated and updated[-1]["application"]["status"] == "ready"
    mgr.remove_broadcast("test-sink")


# ---------------------------------------------------------------------------
# Follow-up builds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_build_reuses_the_session(am, db, mgr, sent):
    row = await _create_app(am, db)
    sent.clear()

    updated = await am.request_build(row["id"], "Add a dark mode toggle")
    assert updated["status"] == "building"
    assert len(sent) == 1
    sid, prompt = sent[0]
    assert sid == row["session_id"]
    assert "Add a dark mode toggle" in prompt
    assert row["app_dir"] in prompt
    _assert_maintenance(row, prompt)


def _assert_maintenance(row, prompt):
    assert row["description"] not in prompt
    for fact in (row["name"], row["user_id"], row["id"], row["app_dir"], row["entrypoint"],
                 "README", "relative", "start.sh", "exec", "127.0.0.1:$PORT", "install.sh",
                 "$APP_DATA_DIR", "$APP_RUNTIME_DIR", "$OCTOPUS_AGENT_API", "$OCTOPUS_APP_TOKEN",
                 "./agent/client.js", "createAgentClient", "client.status(receipt)", "request_id",
                 "staged", "untracked", "baseline", "restart", "browser"):
        assert fact in prompt
    assert "Build a web application" not in prompt


@pytest.mark.asyncio
async def test_request_build_clears_a_previous_failure(models, am, db, mgr, sent):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    assert (await db.get_application(row["id"]))["status"] == "failed"

    await am.request_build(row["id"], "try again")
    after = await db.get_application(row["id"])
    assert after["status"] == "building"
    assert after["error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_status,previous_error", [("ready", None), ("failed", "Previous build failed")])
async def test_closed_build_request_preserves_previous_application_state(am, db, mgr, sent, monkeypatch, previous_status, previous_error):
    row = await _create_app(am, db)
    await db.update_application(row["id"], status=previous_status, error=previous_error)
    monkeypatch.setattr(mgr, "start_message", SessionManager.start_message.__get__(mgr))
    mgr._admission_closed = True
    with pytest.raises(ApplicationError) as exc:
        await am.request_build(row["id"], "Add a dark mode toggle")
    assert exc.value.status_code == 409
    assert "closed" in exc.value.message.lower()
    stored = await db.get_application(row["id"])
    assert (stored["status"], stored["error"]) == (previous_status, previous_error)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", ["create_session", "start_message"])
async def test_request_build_maps_session_admission_closed_to_409(am, db, mgr, sent, monkeypatch, fail_at):
    row = await _create_app(am, db)
    if fail_at == "create_session":
        await mgr.delete_session(row["session_id"])

        async def refuse_create(*args, **kwargs):
            raise SessionAdmissionClosed("Session admission closed during build")

        monkeypatch.setattr(mgr, "create_session", refuse_create)
    else:
        async def refuse_start(*args, **kwargs):
            raise SessionAdmissionClosed("Session admission closed during build")

        monkeypatch.setattr(mgr, "start_message", refuse_start)

    with pytest.raises(ApplicationError) as exc:
        await am.request_build(row["id"], "Rebuild after close")
    assert exc.value.status_code == 409
    assert "closed" in exc.value.message.lower()


@pytest.mark.asyncio
async def test_request_build_http_returns_409_on_session_admission_closed(am, db, mgr, sent, monkeypatch):
    row = await _create_app(am, db)
    await mgr.delete_session(row["session_id"])

    async def refuse_create(*args, **kwargs):
        raise SessionAdmissionClosed("Admission closed")

    monkeypatch.setattr(mgr, "create_session", refuse_create)
    monkeypatch.setattr(applications_mod, "_manager", am)
    users = UserManager(db)
    token = await users.issue_token(row["user_id"])
    deps.set_user_manager(users)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            resp = await client.post(f"/api/applications/{row['id']}/build", json={"prompt": "Retry"})
        assert resp.status_code == 409
    finally:
        deps.set_user_manager(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("admit_fails", [True, False])
async def test_request_build_finally_busy_reread_does_not_mask_outcome(am, db, mgr, sent, monkeypatch, admit_fails):
    from server.db.base import DatabaseBusy

    row = await _create_app(am, db)
    orig_get = db.get_application
    calls = 0

    async def busy_on_finally(app_id, user_id=None, **kwargs):
        nonlocal calls
        calls += 1
        # First call is request_build's initial check; second is _admit_build's read;
        # when admit_fails=False, third is _admit_build's return read.
        fail_call = 3 if admit_fails else 4
        if calls == fail_call:
            raise DatabaseBusy("transient sqlite busy in finally")
        return await orig_get(app_id, user_id, **kwargs)

    monkeypatch.setattr(db, "get_application", busy_on_finally)
    if admit_fails:
        async def refuse_start(*args, **kwargs):
            raise SessionAdmissionClosed("closed during build")

        monkeypatch.setattr(mgr, "start_message", refuse_start)
        with pytest.raises(ApplicationError) as exc:
            await am.request_build(row["id"], "Trigger busy finally on failure")
        assert exc.value.status_code == 409
    else:
        updated = await am.request_build(row["id"], "Trigger busy finally on success")
        assert updated["id"] == row["id"]
    assert calls >= (3 if admit_fails else 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("retirement", ["delete", "archive"])
async def test_request_build_opens_a_new_session_when_the_old_one_is_gone(
    am, db, mgr, sent, models, retirement
):
    row = await _create_app(am, db, entrypoint="reader.html")
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    if retirement == "delete":
        await mgr.delete_session(row["session_id"])
    else:
        await mgr.archive_session(row["session_id"], replace=False)
    sent.clear()

    updated = await am.request_build(row["id"], "Add a footer")
    assert updated["session_id"] != row["session_id"]
    assert mgr.get_session(updated["session_id"]).agent_id == row["agent_id"]
    _assert_maintenance(row, sent[0][1])
    assert "Add a footer" in sent[0][1]


@pytest.mark.asyncio
async def test_first_retry_after_refusal_keeps_the_registered_alias_and_maintenance_brief(am, db, mgr, sent, monkeypatch):
    from server.sessions.submission import SubmissionReceipt

    async def refuse(session_id, prompt, **kwargs):
        return SubmissionReceipt.closed(kwargs["request_id"], "withdrawn")

    with monkeypatch.context() as initial:
        initial.setattr(mgr, "start_message", refuse)
        row = await _create_app(am, db, entrypoint="reader.html")
    assert row["status"] == "failed" and row["session_id"] is None
    alias = Path(row["app_dir"])
    target = alias.rename(alias.with_name("physical-project"))
    alias.symlink_to(target)
    updated = await am.request_build(row["id"], "Repair entry")
    assert updated["app_dir"] == str(alias)
    assert mgr.get_session(updated["session_id"]).working_dir == str(target)
    _assert_maintenance(row, sent[0][1])


@pytest.mark.parametrize("retarget", [False, True])
async def test_archived_builder_checks_the_original_physical_directory(am, db, mgr, sent, models, retarget):
    row = await _create_app(am, db)
    sid = row["session_id"]
    await models.emit(mgr, {"type": "result", "session_id": sid})
    await mgr.archive_session(sid, replace=False)
    root = Path(row["app_dir"])
    alias = root.with_name("registered-link")
    alias.symlink_to(root)
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE applications SET app_dir=? WHERE id=?", (str(alias), row["id"]))
    sent.clear()
    if retarget:
        other = root.with_name("other-project")
        other.mkdir()
        alias.unlink()
        alias.symlink_to(other)
        with pytest.raises(ApplicationError, match="working directory"):
            await am.request_build(row["id"], "Do not write there")
        assert not sent and (await db.get_application(row["id"]))["session_id"] == sid
        assert await db.application_session_ids(row["id"]) == [sid]
    else:
        updated = await am.request_build(row["id"], "Repair entry")
        assert updated["session_id"] != sid and updated["app_dir"] == str(alias)
        assert mgr.get_session(updated["session_id"]).working_dir == str(root)
        assert str(alias) in sent[0][1]


@pytest.mark.parametrize("fault", ["missing", "outside", "file", "cwd", "archived-agent", "missing-agent"])
async def test_build_refuses_invalid_project_before_rebinding_or_sending(am, db, mgr, sent, models, tmp_path, fault):
    row = await _create_app(am, db)
    sid = row["session_id"]
    await models.emit(mgr, {"type": "result", "session_id": sid})
    root = Path(row["app_dir"])
    if fault == "cwd":
        mgr.get_session(sid).working_dir = str(tmp_path)
    elif fault == "archived-agent":
        await mgr.archive_agent(row["agent_id"])
    elif fault == "missing-agent":
        await mgr.delete_session(sid)
        await AgentManager(db).delete_agent(row["agent_id"], user_id=row["user_id"])
    else:
        await mgr.archive_session(sid, replace=False)
        root.rmdir()
        if fault == "outside":
            root.symlink_to(tmp_path)
        if fault == "file":
            root.write_text("keep")
    before = await db.get_application(row["id"])
    sent.clear()
    with pytest.raises(ApplicationError) as refused:
        await am.request_build(row["id"], "Repair entry")
    assert refused.value.status_code == 409 and "pick a new" not in str(refused.value)
    assert not sent and await db.get_application(row["id"]) == before
    if fault == "missing":
        assert not root.exists()


@pytest.mark.asyncio
async def test_request_build_rejects_an_empty_prompt(am, db, sent):
    row = await _create_app(am, db)
    with pytest.raises(ApplicationError):
        await am.request_build(row["id"], "   ")


@pytest.mark.asyncio
async def test_request_build_on_a_missing_application_is_404(am, db, sent):
    with pytest.raises(ApplicationError) as e:
        await am.request_build("nope", "hi")
    assert e.value.status_code == 404


# ---------------------------------------------------------------------------
# Update / delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rename_keeps_the_directory(am, db, sent):
    row = await _create_app(am, db, name="Todo App")
    renamed = await am.update_application(row["id"], name="Task Board")
    assert renamed["name"] == "Task Board"
    assert renamed["app_dir"] == row["app_dir"]


@pytest.mark.asyncio
async def test_rename_to_an_existing_name_is_409(am, db, sent):
    agent = await _make_agent(db)
    a = await am.create_application(name="A", description="d", agent_id=agent["id"])
    await am.create_application(name="B", description="d", agent_id=agent["id"])
    with pytest.raises(ApplicationError) as e:
        await am.update_application(a["id"], name="b")
    assert e.value.status_code == 409


@pytest.mark.asyncio
async def test_entrypoint_change_re_derives_status(models, am, db, mgr, sent):
    row = await _create_app(am, db)
    open(os.path.join(row["app_dir"], "main.html"), "w").write("<h1>hi</h1>")
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    assert (await db.get_application(row["id"]))["status"] == "failed"

    updated = await am.update_application(row["id"], entrypoint="main.html")
    assert updated["entrypoint"] == "main.html"
    assert updated["status"] == "ready"


@pytest.mark.asyncio
async def test_archive_hides_it_but_keeps_row_and_files(am, db, sent):
    row = await _create_app(am, db)
    open(os.path.join(row["app_dir"], "index.html"), "w").write("<h1>hi</h1>")

    archived = await am.set_archived(row["id"], True)
    assert archived["archived"] is True
    assert [a["id"] for a in await am.list_applications()] == []
    assert [a["id"] for a in await am.list_applications(only_archived=True)] == [
        row["id"]
    ]
    # The whole point of archiving over deleting: the app is still on disk.
    assert os.path.isfile(os.path.join(row["app_dir"], "index.html"))

    restored = await am.set_archived(row["id"], False)
    assert restored["archived"] is False
    assert [a["id"] for a in await am.list_applications()] == [row["id"]]


@pytest.mark.asyncio
async def test_archiving_twice_is_a_no_op(am, db, sent):
    row = await _create_app(am, db)
    await am.set_archived(row["id"], True)
    again = await am.set_archived(row["id"], True)
    assert again["archived"] is True


@pytest.mark.asyncio
async def test_restore_refuses_a_name_taken_since(am, db, sent):
    agent = await _make_agent(db)
    row = await am.create_application(
        name="Tracker", description="d", agent_id=agent["id"]
    )
    await am.set_archived(row["id"], True)
    # The unique index only covers live rows, so the name is free again.
    await am.create_application(
        name="Tracker", description="d2", agent_id=agent["id"]
    )
    with pytest.raises(ApplicationError) as e:
        await am.set_archived(row["id"], False)
    assert e.value.status_code == 409


@pytest.mark.asyncio
async def test_delete_removes_row_and_directory(am, db, sent):
    row = await _create_app(am, db)
    await am.delete_application(row["id"])
    assert await db.get_application(row["id"]) is None
    assert not os.path.exists(row["app_dir"])


@pytest.mark.asyncio
async def test_delete_preserves_legacy_metrics_family_even_on_retry(am, db, sent, monkeypatch):
    row = await _create_app(am, db)
    root = Path(row["app_dir"] + ".data")
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, "metrics_db_path", str(root / "old.db"))
    files = {root / ("old.db" + suffix): b"old" + suffix.encode()
             for suffix in ("", "-wal", "-shm", "-journal")}
    for path, data in files.items():
        path.write_bytes(data)
    for _ in range(2):
        with pytest.raises(ApplicationError) as error:
            await am.delete_application(row["id"])
        assert error.value.status_code == 409
        assert Path(row["app_dir"]).is_dir()
        assert {path: path.read_bytes() for path in files} == files
        assert await db.get_application(row["id"])


@pytest.mark.asyncio
async def test_delete_can_keep_the_files(am, db, sent):
    row = await _create_app(am, db)
    await am.delete_application(row["id"], keep_files=True)
    assert await db.get_application(row["id"]) is None
    assert os.path.isdir(row["app_dir"])


async def test_same_name_creation_does_not_inherit_kept_data_or_runtime(am, db, sent):
    import shutil

    original = await _create_app(am, db)
    for suffix in (".data", ".runtime"):
        directory = Path(original["app_dir"] + suffix)
        directory.mkdir()
        (directory / "original.txt").write_text("retained" + suffix)
    await am.delete_application(original["id"], keep_files=True)
    shutil.rmtree(original["app_dir"])
    replacement = await _create_app(am, db, agent=await db.get_agent(original["agent_id"]))
    assert replacement["app_dir"] != original["app_dir"]
    for suffix in (".data", ".runtime"):
        assert not Path(replacement["app_dir"] + suffix).exists()
    await am.delete_application(replacement["id"])
    for suffix in (".data", ".runtime"):
        assert Path(original["app_dir"] + suffix, "original.txt").read_text() == "retained" + suffix


async def test_delete_retirement_failure_keeps_files_record_and_closed_admission(
    am, db, mgr, sent, monkeypatch,
):
    from server.app_backends import backend_supervisor

    row = await _create_app(am, db)
    events = []
    mgr.on_broadcast("delete-test", lambda message: _capture(events, message))

    async def fail_stop(_):
        raise RuntimeError("reader did not exit")

    monkeypatch.setattr(backend_supervisor, "stop", fail_stop)
    with pytest.raises(ApplicationError, match="reader did not exit"):
        await am.delete_application(row["id"])
    retained = await am.get_application(row["id"])
    assert retained["deletion"]["phase"] == "retiring"
    assert "reader did not exit" in retained["deletion"]["error"]
    assert Path(row["app_dir"]).is_dir()
    assert not any(event["type"] == "application_deleted" for event in events)
    with pytest.raises(ApplicationError, match="delet"):
        await am.request_build(row["id"], "keep writing")


async def test_delete_closes_other_sessions_when_one_builder_is_forking(am, db, mgr, sent, models):
    from server.sessions.owner_runtime import ReserveFork

    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    builder = mgr.get_session(row["session_id"])
    conversation = await mgr.create_session(agent_id=row["agent_id"], origin="app", app_id=row["id"])
    await mgr.interrupt(conversation.id)
    pending = await SessionManager.start_message(mgr, conversation.id, "queued app input", source="bg")
    owner = mgr._session_owner(builder)
    await owner.call_runtime(ReserveFork(True))
    try:
        with pytest.raises(ApplicationError, match="fork or archive"):
            await am.delete_application(row["id"])
        assert (await asyncio.wait_for(pending.wait(), .2)).state == "withdrawn"
        assert (await am.get_application(row["id"]))["deletion"]["phase"] == "retiring"
        assert Path(row["app_dir"]).is_dir()
    finally:
        await owner.call_runtime(ReserveFork(False))


async def _capture(events, message):
    events.append(message)


async def test_delete_waiter_cancellation_and_duplicate_requests_share_cleanup(am, db, mgr, sent, monkeypatch):
    from server.app_backends import backend_supervisor

    row = await _create_app(am, db)
    stopping, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def stop(_):
        nonlocal calls
        calls += 1
        stopping.set()
        await release.wait()

    monkeypatch.setattr(backend_supervisor, "stop", stop)
    first = asyncio.create_task(am.delete_application(row["id"]))
    await asyncio.wait_for(stopping.wait(), 2)
    second = asyncio.create_task(am.delete_application(row["id"]))
    with pytest.raises(ApplicationError, match="keep_files"):
        await am.delete_application(row["id"], keep_files=True)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert Path(row["app_dir"]).exists()
    assert (await am.get_application(row["id"]))["deletion"] is not None
    release.set()
    await asyncio.wait_for(second, 2)
    assert calls == 1
    assert await db.get_application(row["id"]) is None
    assert not Path(row["app_dir"]).exists()
    # Success releases the temporary admission block on retained history.
    session = mgr.get_session(row["session_id"])
    from server.sessions.base import QueuedPrompt
    from server.sessions.owner_runtime import Submit

    receipt = await mgr._session_owner(session).call_runtime(Submit(QueuedPrompt("new instruction", [])))
    assert receipt.accepted
    await mgr.interrupt(session.id)


async def test_partial_file_failure_retries_only_files_and_restart_keeps_admission_closed(
    am, db, mgr, sent, monkeypatch,
):
    from server import applications
    from server.app_backends import backend_supervisor
    from server.db.applications import ApplicationDeleting
    from server.sessions.base import QueuedPrompt
    from server.sessions.owner_runtime import Submit

    row = await _create_app(am, db)
    data = Path(row["app_dir"] + ".data")
    data.mkdir()
    (data / "keep.txt").write_text("still here")
    real_remove = applications.shutil.rmtree
    stops = 0

    async def stop(_):
        nonlocal stops
        stops += 1

    def remove(path):
        if path == str(data):
            raise PermissionError("data directory locked")
        return real_remove(path)

    monkeypatch.setattr(backend_supervisor, "stop", stop)
    monkeypatch.setattr(applications.shutil, "rmtree", remove)
    with pytest.raises(ApplicationError, match="locked"):
        await am.delete_application(row["id"])
    assert not Path(row["app_dir"]).exists()
    assert (data / "keep.txt").read_text() == "still here"
    assert (await am.get_application(row["id"]))["deletion"]["phase"] == "files"
    am.shutdown()
    await mgr.close_session_owners()
    restarted = SessionManager()
    restored = ApplicationManager()
    try:
        await restored.recover_startup(restarted, db, previous_writers_retired=True)
        assert data.exists()  # opening never resumes file deletion
        session = restarted.get_session(row["session_id"])
        receipt = await restarted._session_owner(session).call_runtime(Submit(QueuedPrompt("write again", [])))
        assert not receipt.accepted
        with pytest.raises(ApplicationDeleting):
            await db.require_application_session_writable(session.id)
        monkeypatch.setattr(applications.shutil, "rmtree", real_remove)
        await restored.delete_application(row["id"])
        assert stops == 1
        assert not data.exists()
        assert await db.get_application(row["id"]) is None
    finally:
        restored.shutdown()
        await restarted.close_session_owners()


async def test_cleanup_preserves_a_data_access_link_inside_code_until_data_has_been_removed(am, db, mgr, sent, models, monkeypatch):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    code = Path(row["app_dir"])
    data = code.parent / "actual-data"
    data.mkdir()
    (data / "original.txt").write_text("durable data")
    middle = code / "data-bridge"
    middle.symlink_to(data, target_is_directory=True)
    stored_data = Path(str(code) + ".data")
    stored_data.symlink_to(middle, target_is_directory=True)
    remove = shutil.rmtree

    def fail_data(path, *args, **kwargs):
        if Path(path) == data:
            raise PermissionError("original data is locked")
        return remove(path, *args, **kwargs)

    with monkeypatch.context() as faults:
        faults.setattr(shutil, "rmtree", fail_data)
        with pytest.raises(ApplicationError, match="locked"):
            await am.delete_application(row["id"])
    assert (stored_data / "original.txt").read_text() == "durable data"
    assert middle.is_symlink() and code.is_dir()
    await am.delete_application(row["id"])
    assert await db.get_application(row["id"]) is None
    assert not code.exists() and not data.exists() and not stored_data.is_symlink()


@pytest.mark.parametrize("relative", [False, True])
async def test_application_create_and_delete_resolve_parent_components_after_symlinks(am, db, mgr, sent, models, tmp_path, monkeypatch, relative):
    entry, actual = tmp_path / "entry", tmp_path / "actual"
    entry.mkdir()
    nested = actual / "nested"
    nested.mkdir(parents=True)
    (entry / "link").symlink_to(nested, target_is_directory=True)
    if relative:
        monkeypatch.chdir(tmp_path)
    users = os.path.join("entry" if relative else str(entry), "link", "..", "users")
    monkeypatch.setattr(settings, "users_root", users)
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    expected = actual / "users" / row["user_id"] / "applications" / Path(row["app_dir"]).name
    assert Path(row["app_dir"]).resolve() == expected
    for suffix in ("", ".data", ".runtime"):
        directory = Path(str(expected) + suffix)
        directory.mkdir(exist_ok=True)
        (directory / "original.txt").write_text("resource" + suffix)
    await am.delete_application(row["id"])
    assert await db.get_application(row["id"]) is None
    for suffix in ("", ".data", ".runtime"):
        assert not Path(str(expected) + suffix).exists()
    assert (entry / "link").is_symlink()


@pytest.mark.parametrize("names", [("a", "b"), ("outer", "inner")])
@pytest.mark.parametrize("failed_link", ["inner", "outer"])
async def test_cleanup_retries_an_inner_link_failure_without_losing_its_stored_entry(am, db, mgr, sent, models, monkeypatch, names, failed_link):
    row = await _create_app(am, db)
    await models.emit(mgr, {"type": "result", "session_id": row["session_id"]})
    code = Path(row["app_dir"])
    outer, inner = (code.parent / name for name in names)
    inner.symlink_to(code, target_is_directory=True)
    outer.symlink_to(inner, target_is_directory=True)
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE applications SET app_dir=? WHERE id=?", (str(outer), row["id"]))
    unlink = Path.unlink

    def fail_inner(path, *args, **kwargs):
        if path == (inner if failed_link == "inner" else outer):
            raise PermissionError("inner access link is locked")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as faults:
        faults.setattr(Path, "unlink", fail_inner)
        with pytest.raises(ApplicationError, match="locked"):
            await am.delete_application(row["id"])
    assert outer.is_symlink()
    assert inner.is_symlink() is (failed_link == "inner")
    assert (await db.get_application(row["id"]))["deletion"]["phase"] == "files"
    await am.delete_application(row["id"])
    assert await db.get_application(row["id"]) is None
    assert not code.exists() and not outer.is_symlink() and not inner.is_symlink()


@pytest.mark.parametrize("restart", [False, True])
async def test_partial_deletion_does_not_reuse_or_remove_replacement_resources(
    am, db, mgr, sent, models, monkeypatch, restart,
):
    from server import applications

    original = await _create_app(am, db)
    await am.set_archived(original["id"], True)
    original_data = Path(original["app_dir"] + ".data")
    original_data.mkdir()
    (original_data / "original.txt").write_text("original data")
    remove = applications.shutil.rmtree

    def refuse_data(path):
        if path == str(original_data):
            raise PermissionError("original data is locked")
        return remove(path)

    monkeypatch.setattr(applications.shutil, "rmtree", refuse_data)
    with pytest.raises(ApplicationError, match="locked"):
        await am.delete_application(original["id"])
    assert not Path(original["app_dir"]).exists()

    current = am
    restarted = None
    if restart:
        am.shutdown()
        await mgr.close_session_owners()
        restarted = SessionManager()
        await restarted.initialize(db, previous_writers_retired=True)
        current = ApplicationManager()
        current.bind(restarted, db)
        async def start(session_id, prompt, **kwargs):
            return await models.start_message(restarted, session_id, prompt, **kwargs)

        monkeypatch.setattr(restarted, "start_message", start)
    try:
        replacement = await _create_app(current, db, agent=await db.get_agent(original["agent_id"]))
        assert replacement["app_dir"] != original["app_dir"]
        for suffix in ("", ".data", ".runtime"):
            directory = Path(replacement["app_dir"] + suffix)
            directory.mkdir(exist_ok=True)
            (directory / "replacement.txt").write_text("replacement" + suffix)
        monkeypatch.setattr(applications.shutil, "rmtree", remove)
        await current.delete_application(original["id"])
        with pytest.raises(ApplicationError, match="not found"):
            await current.get_application(original["id"])
        for suffix in ("", ".data", ".runtime"):
            assert Path(replacement["app_dir"] + suffix, "replacement.txt").read_text() == "replacement" + suffix
    finally:
        if restarted is not None:
            current.shutdown()
            await restarted.close_session_owners()


@pytest.mark.parametrize("relation", ["shared", "data", "runtime", "nested", "alias"])
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("keep_files", [False, True])
async def test_delete_refuses_overlapping_retained_application_resources(
    am, db, relation, archived, keep_files,
):
    from server.workspace import paths_for

    owner_id = (await db.get_system_agent())["user_id"]
    app_id = uuid4().hex[:12]
    code = paths_for(owner_id).applications / f"overlap--{app_id}"
    code.mkdir(parents=True)
    (code / "original.txt").write_text("original code")
    if relation == "shared":
        other_code = code
    elif relation in {"data", "runtime"}:
        other_code = Path(str(code) + "." + relation)
        other_code.mkdir()
    elif relation == "nested":
        other_code = code / "nested"
        other_code.mkdir()
    else:
        other_code = code.parent / "legacy-alias"
        other_code.symlink_to(code, target_is_directory=True)
    (other_code / "other.txt").write_text("other code")
    async with db.transaction(write=True) as tx:
        await tx.execute_many(
            "INSERT INTO applications(id,name,app_dir,user_id,created_at,updated_at,archived) "
            "VALUES(?,?,?,?,'time','time',?)",
            [
                (app_id, "Overlap target", str(code), owner_id, False),
                ("legacy-other", "Legacy other", str(other_code), owner_id, archived),
            ],
        )

    with pytest.raises(ApplicationError, match="legacy-other") as refused:
        await am.delete_application(app_id, keep_files=keep_files)
    assert refused.value.status_code == 409
    assert app_id in str(refused.value)
    assert str(code) in str(refused.value)
    retained = await am.get_application(app_id)
    assert retained["deletion"]["phase"] == "retiring"
    assert retained["deletion"]["keep_files"] is keep_files
    assert (code / "original.txt").read_text() == "original code"
    assert (other_code / "other.txt").read_text() == "other code"
    other = await am.get_application("legacy-other")
    assert other["app_dir"] == str(other_code)
    assert other["archived"] is archived


@pytest.mark.parametrize("phase", ["retiring", "files"])
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("chained", [False, True])
async def test_parent_alias_ownership_blocks_deleting_another_apps_required_link(
    am, db, sent, phase, archived, chained,
):
    row = await _create_app(am, db)
    code = Path(row["app_dir"])
    target = code.parent / "other-resources"
    target.mkdir()
    alias = code / "alias"
    alias.symlink_to(target, target_is_directory=True)
    stored_parent = alias
    if chained:
        stored_parent = code.parent / "outer-alias"
        stored_parent.symlink_to(alias, target_is_directory=True)
    other_code = stored_parent / "other-app"
    for suffix in ("", ".data", ".runtime"):
        resource = Path(str(other_code) + suffix)
        resource.mkdir()
        (resource / "original.txt").write_text("other app" + suffix)
    await db.save_application(app_id="parent-alias-owner", name="Other", app_dir=str(other_code),
                              created_at="time", updated_at="time", user_id=row["user_id"])
    if archived:
        await am.set_archived("parent-alias-owner", True)
    await db.set_application_deletion(row["id"], {"phase": phase, "keep_files": False, "error": None})

    with pytest.raises(ApplicationError, match="parent-alias-owner") as refused:
        await am.delete_application(row["id"])
    assert row["id"] in str(refused.value) and str(alias) in str(refused.value)
    assert (await am.get_application(row["id"]))["deletion"]["phase"] == phase
    assert (await am.get_application("parent-alias-owner"))["app_dir"] == str(other_code)
    for suffix in ("", ".data", ".runtime"):
        assert Path(str(other_code) + suffix, "original.txt").read_text() == "other app" + suffix


async def test_parent_alias_ownership_allows_independent_apps_sharing_a_parent_link(am, db, sent):
    row = await _create_app(am, db)
    code = Path(row["app_dir"])
    alias = code.parent / "shared-parent"
    alias.symlink_to(code.parent, target_is_directory=True)
    stored_code = str(alias / code.name)
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE applications SET app_dir=? WHERE id=?", (stored_code, row["id"]))
    other_code = alias / "other-app"
    other_code.mkdir()
    (other_code / "original.txt").write_text("other app")
    await db.save_application(app_id="parent-alias-owner", name="Other", app_dir=str(other_code),
                              created_at="time", updated_at="time", user_id=row["user_id"])

    assert (await am.get_application(row["id"]))["app_dir"] == stored_code
    assert (await am.get_application("parent-alias-owner"))["app_dir"] == str(other_code)
    await am.delete_application(row["id"])
    assert (other_code / "original.txt").read_text() == "other app"
    assert alias.is_symlink()
    assert not code.exists()


@pytest.mark.parametrize("occupancy", ["archived-row", "deleting-row", "data", "runtime", "dangling-link"])
async def test_creation_refuses_resources_retained_without_a_code_directory(
    am, db, sent, monkeypatch, occupancy,
):
    from types import SimpleNamespace

    from server import applications
    from server.workspace import paths_for

    agent = await _make_agent(db)
    candidate = paths_for(agent["user_id"]).applications / "notes--0123456789ab"
    candidate.parent.mkdir(parents=True, exist_ok=True)
    if occupancy.endswith("row"):
        await db.save_application(app_id="legacy-owner", name="Previous notes", app_dir=str(candidate),
                                  created_at="time", updated_at="time", user_id=agent["user_id"])
        if occupancy == "archived-row":
            await am.set_archived("legacy-owner", True)
        else:
            await db.set_application_deletion("legacy-owner", {"phase": "files", "keep_files": False, "error": "locked"})
    elif occupancy == "dangling-link":
        candidate.symlink_to(candidate.parent / "missing")
    else:
        Path(str(candidate) + "." + occupancy).mkdir()
    monkeypatch.setattr(applications.uuid, "uuid4", lambda: SimpleNamespace(hex="0123456789abcdef"))

    with pytest.raises(ApplicationError, match="resource"):
        await am.create_application(name="Notes", description="Independent notes", agent_id=agent["id"])
    assert not candidate.is_dir()
    assert sent == []
    assert len(await am.list_applications(include_archived=True, user_id=agent["user_id"])) == int(occupancy.endswith("row"))


@pytest.mark.parametrize("delegated_chat", [False, True])
async def test_delete_joins_background_process_handle_that_arrives_late(am, db, mgr, sent, monkeypatch, delegated_chat):
    from server import bg_tasks
    from server.db.applications import ApplicationDeleting

    row = await _create_app(am, db)
    sid, directory = row["session_id"], row["app_dir"]
    if delegated_chat:
        directory += ".data"
        Path(directory).mkdir(exist_ok=True)
        parent = await mgr.create_session(agent_id=row["agent_id"], name="App chat", working_dir=directory,
                                          origin="app", app_id=row["id"])
        child = await mgr.create_session(agent_id=row["agent_id"], name="Former delegate", working_dir=directory,
                                         origin="delegation", parent_session_id=parent.id)
        sid = child.id  # Independent BG work after the original round has ended.
        assert await am.resolve_writable_app_id(child) is None
    background = bg_tasks.BgTaskManager()

    async def discard(_):
        from server.sessions.submission import ReturnRefused

        return ReturnRefused("source_withdrawn")

    background.bind(db, discard, discard)
    monkeypatch.setattr(bg_tasks, "bg_task_manager", background)
    real_spawn = asyncio.create_subprocess_exec
    spawned, release = asyncio.Event(), asyncio.Event()
    processes = []

    async def delayed_spawn(*args, **kwargs):
        proc = await real_spawn(*args, **kwargs)
        processes.append(proc)
        spawned.set()
        await release.wait()
        return proc

    monkeypatch.setattr(bg_tasks.asyncio, "create_subprocess_exec", delayed_spawn)
    startup = asyncio.create_task(background.start_task(
        session_id=sid, command="sleep 120", working_dir=directory,
    ))
    deletion = None
    try:
        await asyncio.wait_for(spawned.wait(), 2)
        deletion = asyncio.create_task(am.delete_application(row["id"]))
        # Observe the persisted boundary, not an assumed scheduling delay.
        async with asyncio.timeout(2):
            while (await am.get_application(row["id"]))["deletion"] is None:
                await asyncio.sleep(0)
        assert Path(row["app_dir"]).exists()
        assert not deletion.done()
        if delegated_chat:
            with pytest.raises(ApplicationDeleting):
                await db.require_application_session_writable(sid)
            with pytest.raises(ApplicationDeleting):
                await db.save_session("late", "late", directory, "now", origin="delegation",
                                      parent_session_id=sid, user_id=row["user_id"])
            assert await db.get_session_binding("late") is None
        release.set()
        await startup
        await asyncio.wait_for(deletion, 5)
        assert processes[0].returncode is not None
        assert not Path(directory).exists()
        assert not Path(row["app_dir"]).exists()
    finally:
        release.set()
        await asyncio.gather(startup, *([deletion] if deletion else []), return_exceptions=True)
        await background.shutdown()


@pytest.mark.parametrize("phase", ["retiring", "files"])
async def test_account_snapshot_keeps_unfinished_deletion_without_execution_authority(
    am, db, sent, tmp_path, phase,
):
    import sqlite3
    from contextlib import closing

    from server.crypto import master_key
    from server.db.portability import snapshot_account
    from server.db.schema import CURRENT_VERSION
    from server.storage_verification import verify_main

    row = await _create_app(am, db)
    state = {"phase": phase, "keep_files": True, "error": "original cleanup failure"}
    await db.set_application_deletion(row["id"], state)
    target = tmp_path / "export.sqlite3"
    with closing(sqlite3.connect(":memory:")) as source:
        source.row_factory = sqlite3.Row
        await db.conn.backup(source)
        snapshot_account(source, target, row["user_id"], key=master_key())
    with closing(sqlite3.connect(target)) as copy:
        assert verify_main(copy) == CURRENT_VERSION
        assert copy.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        saved = copy.execute("SELECT session_id,deletion FROM applications WHERE id=?", (row["id"],)).fetchone()
        assert saved[0] is None
        assert json.loads(saved[1]) == state
    restored = Database(str(target))
    await restored.initialize()
    try:
        assert (await restored.get_application(row["id"]))["deletion"] == state
    finally:
        await restored.close()


@pytest.mark.asyncio
async def test_delete_refuses_to_touch_a_dir_outside_the_root(
    am, db, tmp_path, sent
):
    row = await _create_app(am, db)
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "keepme.txt").write_text("hi")
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE applications SET app_dir=? WHERE id=?", (str(outside), row["id"]))
    assert (await db.get_application(row["id"]))["app_dir"] == str(outside)

    with pytest.raises(ApplicationError, match="outside"):
        await am.delete_application(row["id"])
    assert (await db.get_application(row["id"]))["deletion"]["phase"] == "retiring"
    assert (outside / "keepme.txt").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["other-account", "installation"])
async def test_owned_application_cannot_delete_another_managed_roots_files(
    am, db, sent, apps_root, destination,
):
    from server.workspace import paths_for

    row = await _create_app(am, db)
    if destination == "other-account":
        other, _ = await create_account(db, username="another-owner")
        root = paths_for(other["id"]).applications
    else:
        root = apps_root
    outside = root / "precious"
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_text("other resources")
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE applications SET app_dir=? WHERE id=?", (str(outside), row["id"]))
    assert (await db.get_application(row["id"]))["app_dir"] == str(outside)

    with pytest.raises(ApplicationError, match="outside"):
        await am.delete_application(row["id"], user_id=row["user_id"])
    assert (await db.get_application(row["id"]))["deletion"]["phase"] == "retiring"
    assert (outside / "keep.txt").read_text() == "other resources"


@pytest.mark.asyncio
async def test_delete_keeps_the_build_session(am, db, mgr, sent):
    row = await _create_app(am, db)
    await am.delete_application(row["id"])
    assert mgr.get_session(row["session_id"]) is not None


async def test_reorder_reports_its_committed_rows_when_membership_changes_after_commit(am, db, mgr, sent, monkeypatch):
    first = await _create_app(am, db, name="First")
    second = await _create_app(am, db, name="Second")
    reorder = db.reorder_application_pins
    events = []
    mgr.on_broadcast("order-test", lambda message: _capture(events, message))

    async def interleaved(ids, **kwargs):
        result = await reorder(ids, **kwargs)
        await db.save_application(app_id="late", name="Late", app_dir=first["app_dir"] + "-late",
                                  created_at="later", updated_at="later", user_id=first["user_id"])
        return result

    monkeypatch.setattr(db, "reorder_application_pins", interleaved)
    result = await am.reorder_pins([second["id"], first["id"]], user_id=first["user_id"])
    assert {row["id"] for row in result} == {first["id"], second["id"]}
    assert {event["application_id"] for event in events} == {first["id"], second["id"]}
    assert (await db.get_application("late"))["pinned"]


async def test_reorder_keeps_pins_added_by_the_writer_it_waits_for(db):
    owner = (await db.get_system_agent())["user_id"]
    for index, app_id in enumerate(("first", "second", "kept", "new-a", "new-z"), start=1):
        timestamp = f"2026-01-{index:02d}"
        await db.save_application(app_id=app_id, name=app_id, app_dir=f"/tmp/{app_id}",
                                  created_at=timestamp, updated_at=timestamp, user_id=owner)
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE applications SET pinned = 0 WHERE id IN ('new-a', 'new-z')")

    started = asyncio.Event()

    async def reorder():
        started.set()
        return await db.reorder_application_pins(["second", "first"], user_id=owner)

    async with asyncio.TaskGroup() as concurrent:
        async with db.transaction(write=True) as tx:
            pending = concurrent.create_task(reorder())
            await asyncio.wait_for(started.wait(), 2)
            assert not pending.done()
            # Pin in the opposite order to creation to check the saved order.
            await tx.execute_many("UPDATE applications SET pinned = 1, pin_order = ? WHERE id = ?", (
                (6, "new-z"), (7, "new-a"),
            ))

    rows, _ = pending.result()
    expected = {"second": 1, "first": 2, "kept": 3, "new-z": 4, "new-a": 5}
    for snapshot in (rows, await db.load_applications(user_id=owner)):
        assert {row["id"]: row["pin_order"] for row in snapshot if row["pinned"]} == expected


# ---------------------------------------------------------------------------
# REST routes
# ---------------------------------------------------------------------------


@pytest.fixture
async def client(models, apps_root, monkeypatch, db):
    """The real app wired to a fresh DB + the singleton managers, with
    `start_message` stubbed so no harness ever spawns."""
    owner = await db.get_system_agent()
    bearer = await deps.get_user_manager().issue_token(owner["user_id"])
    session_manager.sessions.clear()
    session_manager._admission_closed = False
    await session_manager.initialize(db)

    agents_mod.set_manager(AgentManager(db))
    singleton_application_manager.bind(session_mgr=session_manager, db=db)
    app_agent_manager.bind(session_mgr=session_manager, db=db, app_mgr=singleton_application_manager)
    applications_mod.set_manager(singleton_application_manager)

    calls: list[tuple[str, str]] = []

    async def fake_start_message(session_id, prompt, attachment_ids=None, *, source, **kwargs):
        assert source == "application"
        calls.append((session_id, prompt))
        return await models.start_message(session_manager, session_id, prompt, source=source, **kwargs)

    monkeypatch.setattr(session_manager, "start_message", fake_start_message)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"Authorization": f"Bearer {bearer}"}) as c:
        c.sent = calls  # type: ignore[attr-defined]
        yield c

    app_agent_manager.shutdown()
    singleton_application_manager.shutdown()


async def _api_create(client, name="Todo App", **extra) -> dict:
    agents = (await client.get("/api/agents", headers=client.headers)).json()
    body = {
        "name": name,
        "description": "A todo list",
        "agent_id": extra.pop("agent_id", agents[0]["id"]),
        **extra,
    }
    resp = await client.post("/api/applications", json=body, headers=client.headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_api_auth_required(client):
    assert (await client.get("/api/applications", headers={"Authorization": ""})).status_code in (401, 403)


@pytest.mark.asyncio
async def test_api_create_list_get(client):
    created = await _api_create(client)
    assert created["status"] == "building"
    assert created["session_id"]

    listed = (await client.get("/api/applications", headers=client.headers)).json()
    assert [a["id"] for a in listed] == [created["id"]]

    one = await client.get(f"/api/applications/{created['id']}", headers=client.headers)
    assert one.status_code == 200
    assert one.json()["name"] == "Todo App"

    assert (
        await client.get("/api/applications/missing", headers=client.headers)
    ).status_code == 404


@pytest.mark.parametrize("deletion_still_running", [False, True], ids=["deleted", "deleting"])
async def test_api_create_reports_deletion_during_creation_notice(client, db, monkeypatch, deletion_still_running):
    builder = await db.get_system_agent()
    noticed = asyncio.Future()
    release = asyncio.Event()
    retiring = asyncio.Event()
    finish_delete = asyncio.Event()
    retire = session_manager.retire_application_writers

    async def hold_notice(event):
        if event["type"] == "application_created":
            noticed.set_result(event["application_id"])
            await release.wait()

    async def hold_retirement(session_ids):
        retiring.set()
        await finish_delete.wait()
        return await retire(session_ids)

    if deletion_still_running:
        monkeypatch.setattr(session_manager, "retire_application_writers", hold_retirement)
    session_manager.on_broadcast("hold-create-for-deletion", hold_notice)
    creating = asyncio.create_task(client.post("/api/applications", json={
        "name": "Deleted during creation", "description": "Race the creation notice", "agent_id": builder["id"],
    }))
    deleting = None
    try:
        app_id = await asyncio.wait_for(noticed, 3)
        deleting = asyncio.create_task(client.delete(f"/api/applications/{app_id}?keep_files=true"))
        if deletion_still_running:
            await asyncio.wait_for(retiring.wait(), 3)
        else:
            assert (await asyncio.wait_for(deleting, 3)).status_code == 204
        release.set()
        receipt = await asyncio.wait_for(creating, 3)
        if deletion_still_running:
            assert receipt.status_code == 201, receipt.text
            assert receipt.json()["id"] == app_id
            assert receipt.json()["deletion"] == {"phase": "retiring", "keep_files": True, "error": None}
            finish_delete.set()
            assert (await asyncio.wait_for(deleting, 3)).status_code == 204
        else:
            assert receipt.status_code == 409, receipt.text
            assert receipt.json()["detail"]["code"] == "application_deleted_during_creation"
            assert receipt.json()["detail"]["application_id"] == app_id
        assert (await client.get(f"/api/applications/{app_id}")).status_code == 404
    finally:
        release.set()
        finish_delete.set()
        await asyncio.gather(*(task for task in (creating, deleting) if task is not None), return_exceptions=True)
        session_manager.remove_broadcast("hold-create-for-deletion")


async def test_api_archived_builder_is_refused_before_application_effects(client, db):
    from server.workspace import paths_for

    owner = await db.get_system_agent()
    builder = await AgentManager(db).create_agent(name="Closed builder", user_id=owner["user_id"])
    await session_manager.archive_agent(builder["id"])
    directory = paths_for(owner["user_id"]).applications
    before = sorted(str(path) for path in directory.rglob("*")) if directory.exists() else []
    response = await client.post("/api/applications", json={"name": "Refused app", "description": "Must not build",
        "agent_id": builder["id"]})
    assert response.status_code == 409, response.text
    assert (await client.get("/api/applications")).json() == []
    assert (sorted(str(path) for path in directory.rglob("*")) if directory.exists() else []) == before
    assert client.sent == []


@pytest.mark.asyncio
async def test_api_create_validation(client):
    agents = (await client.get("/api/agents", headers=client.headers)).json()
    # Pydantic rejects the empty name/description before the manager sees them.
    resp = await client.post(
        "/api/applications",
        json={"name": "", "description": "d", "agent_id": agents[0]["id"]},
        headers=client.headers,
    )
    assert resp.status_code == 422
    resp = await client.post(
        "/api/applications",
        json={"name": "X", "description": "d", "agent_id": "ghost"},
        headers=client.headers,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_api_duplicate_name_is_409(client):
    first = await _api_create(client, name="Dup")
    app_dir = Path(first["app_dir"])
    before = set(app_dir.parent.iterdir())
    agents = (await client.get("/api/agents", headers=client.headers)).json()
    resp = await client.post(
        "/api/applications",
        json={"name": "dup", "description": "d", "agent_id": agents[0]["id"]},
        headers=client.headers,
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == "An application named 'dup' already exists"
    assert set(app_dir.parent.iterdir()) == before


async def test_api_create_rejects_nul_entrypoint_before_application_effects(client, db):
    from server.workspace import paths_for

    owner = await db.get_system_agent()
    directory = paths_for(owner["user_id"]).applications
    directory_existed = directory.exists()
    files = set(directory.rglob("*"))

    response = await client.post("/api/applications", json={
        "name": "Invalid entrypoint",
        "description": "Must not start a build",
        "agent_id": owner["id"],
        "entrypoint": "index\x00.html",
    })

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "entrypoint must be a path inside the app"
    assert (await client.get("/api/applications")).json() == []
    assert directory.exists() == directory_existed
    assert set(directory.rglob("*")) == files
    assert client.sent == []


async def test_api_patch_rejects_nul_entrypoint_without_changing_application(client, models):
    created = await _api_create(client)
    app_dir = Path(created["app_dir"])
    entrypoint = app_dir / "index.html"
    entrypoint.write_text("Original app", encoding="utf-8")
    await models.emit(session_manager, {"type": "result", "session_id": created["session_id"]})
    url = f"/api/applications/{created['id']}"
    original = (await client.get(url)).json()
    assert original["status"] == "ready"
    files = set(app_dir.rglob("*"))
    sent = list(client.sent)

    response = await client.patch(url, json={
        "entrypoint": "index\x00.html",
        "description": "Must not be saved",
    })

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "entrypoint must be a path inside the app"
    assert (await client.get(url)).json() == original
    assert set(app_dir.rglob("*")) == files
    assert entrypoint.read_text(encoding="utf-8") == "Original app"
    assert client.sent == sent


async def test_api_application_id_collision_preserves_the_other_row_and_cleans_up(client, db, monkeypatch):
    first = await _api_create(client, name="Existing")
    root = Path(first["app_dir"]).parent
    before = set(root.iterdir())
    other, _ = await create_account(db, username="other-app-owner")
    identifier = UUID("01234567-89ab-4000-8000-000000000000")
    app_id = identifier.hex[:12]
    await db.save_application(
        app_id=app_id, name="Independent", app_dir="/unused/independent-app",
        created_at=first["created_at"], updated_at=first["updated_at"], user_id=other["id"],
    )
    other_app = await db.get_application(app_id, other["id"])
    monkeypatch.setattr("server.applications.uuid", SimpleNamespace(uuid4=lambda: identifier))

    with pytest.raises(sqlite3.IntegrityError) as raised:
        await _api_create(client, name="New app")

    assert raised.value.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY
    assert set(root.iterdir()) == before
    assert await db.get_application(app_id, other["id"]) == other_app


@pytest.mark.asyncio
async def test_api_patch_and_build_and_delete(client):
    created = await _api_create(client)

    patched = await client.patch(
        f"/api/applications/{created['id']}",
        json={"name": "Renamed", "icon": "🧮"},
        headers=client.headers,
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Renamed"
    assert patched.json()["icon"] == "🧮"

    client.sent.clear()  # type: ignore[attr-defined]
    built = await client.post(
        f"/api/applications/{created['id']}/build",
        json={"prompt": "make it blue"},
        headers=client.headers,
    )
    assert built.status_code == 200
    assert built.json()["status"] == "building"
    assert "make it blue" in client.sent[0][1]  # type: ignore[attr-defined]

    resp = await client.delete(
        f"/api/applications/{created['id']}", headers=client.headers
    )
    assert resp.status_code == 204
    assert (await client.get("/api/applications", headers=client.headers)).json() == []


@pytest.mark.asyncio
async def test_api_archive_and_restore(client):
    created = await _api_create(client, name="Archivable")

    resp = await client.post(
        f"/api/applications/{created['id']}/archive", headers=client.headers
    )
    assert resp.status_code == 200
    assert resp.json()["archived"] is True
    assert (await client.get("/api/applications", headers=client.headers)).json() == []
    archived = await client.get(
        "/api/applications", params={"archived": "true"}, headers=client.headers
    )
    assert [a["id"] for a in archived.json()] == [created["id"]]

    resp = await client.post(
        f"/api/applications/{created['id']}/unarchive", headers=client.headers
    )
    assert resp.status_code == 200
    assert resp.json()["archived"] is False
    live = (await client.get("/api/applications", headers=client.headers)).json()
    assert [a["id"] for a in live] == [created["id"]]


async def test_api_concurrent_restore_returns_renameable_conflict(client, db, monkeypatch):
    archived_rows = {}
    for name in ("Notes", "notes"):
        created = await _api_create(client, name=name)
        url = f"/api/applications/{created['id']}"
        assert (await client.post(f"{url}/unpin")).status_code == 200
        response = await client.post(f"{url}/archive")
        assert response.status_code == 200
        archived_rows[created["id"]] = response.json()

    writers = asyncio.Barrier(2)
    set_visibility = db.set_application_visibility

    async def restore_together(*args, **kwargs):
        if kwargs["field"] == "archived" and not kwargs["value"]:
            await asyncio.wait_for(writers.wait(), 3)
        return await set_visibility(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(db, "set_application_visibility", restore_together)
        async with asyncio.timeout(5):
            responses = await asyncio.gather(*(
                client.post(f"/api/applications/{app_id}/unarchive") for app_id in archived_rows
            ))

    assert sorted(response.status_code for response in responses) == [200, 409]
    (restored, winner_id), (conflict, loser_id) = sorted(
        zip(responses, archived_rows, strict=True), key=lambda result: result[0].status_code,
    )
    assert "rename" in conflict.json()["detail"].lower()
    assert restored.json()["pinned"] is True
    live = (await client.get("/api/applications")).json()
    archived = (await client.get("/api/applications", params={"archived": "true"})).json()
    assert live == [restored.json()]
    assert live[0]["id"] == winner_id
    assert archived == [archived_rows[loser_id]]

    renamed = await client.patch(f"/api/applications/{loser_id}", json={"name": "Work Notes"})
    assert renamed.status_code == 200
    assert renamed.json()["archived"] is True
    restored = await client.post(f"/api/applications/{loser_id}/unarchive")
    assert restored.status_code == 200
    assert restored.json()["name"] == "Work Notes"
    assert restored.json()["archived"] is False


async def test_api_restore_commits_archive_and_pin_changes_together(client, db):
    created = await _api_create(client)
    url = f"/api/applications/{created['id']}"
    assert (await client.post(f"{url}/unpin")).status_code == 200
    assert (await client.post(f"{url}/archive")).status_code == 200

    statements = []
    await db.conn.set_trace_callback(statements.append)
    try:
        restored = await client.post(f"{url}/unarchive")
        assert restored.status_code == 200
        assert (restored.json()["archived"], restored.json()["pinned"]) == (False, True)
    finally:
        await db.conn.set_trace_callback(None)

    writes = [sql for sql in statements if sql in {"BEGIN IMMEDIATE", "COMMIT"}
              or sql.startswith("UPDATE applications SET")]
    archive = next(index for index, sql in enumerate(writes) if sql.startswith("UPDATE applications SET archived"))
    assert writes[archive - 1] == "BEGIN IMMEDIATE"
    assert writes[archive + 1].startswith("UPDATE applications SET pinned")
    assert writes[archive + 2] == "COMMIT"


@pytest.mark.parametrize("changed", ["deletion", "account"])
async def test_api_app_metadata_rechecks_write_eligibility_in_transaction(client, db, monkeypatch, changed):
    from server import users

    created = await _api_create(client)
    app_id = created["id"]
    url = f"/api/applications/{app_id}"
    owner_id = (await db.get_system_agent())["user_id"]
    checked, release = asyncio.Event(), asyncio.Event()
    owner_is_available = users.owner_is_available
    notices = []

    async def hold_after_check(db, user_id):
        available = await owner_is_available(db, user_id)
        checked.set()
        await release.wait()
        return available

    async def observe(event):
        if event.get("application_id") == app_id:
            notices.append(event)

    monkeypatch.setattr(users, "owner_is_available", hold_after_check)
    session_manager.on_broadcast("app-metadata-transaction-refusal", observe)
    request = asyncio.create_task(client.post(f"{url}/archive"))
    try:
        await asyncio.wait_for(checked.wait(), 3)
        if changed == "deletion":
            await db.set_application_deletion(app_id, {"phase": "retiring", "keep_files": True, "error": None})
        else:
            assert await db.set_user_disabled(owner_id, at="2026-01-01T00:00:00+00:00")
        release.set()
        assert (await asyncio.wait_for(request, 3)).status_code == (409 if changed == "deletion" else 403)
        row = await db.get_application(app_id, owner_id)
        assert (row["archived"], row["pinned"], row["updated_at"]) == (False, True, created["updated_at"])
        assert not notices
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        session_manager.remove_broadcast("app-metadata-transaction-refusal")


@pytest.mark.parametrize("next_action", ["restore", "delete"])
@pytest.mark.parametrize("subscriber_fails", [False, True])
async def test_api_archive_snapshot_and_followup_notice_stay_ordered(client, next_action, subscriber_fails):
    created = await _api_create(client)
    app_id = created["id"]
    url = f"/api/applications/{app_id}"
    assert (await client.post(f"{url}/unpin")).status_code == 200
    followups, notices = [], []

    async def follow_up(event):
        if event.get("application_id") == app_id and event["type"] == "application_archived":
            if next_action == "restore":
                followups.append(await client.post(f"{url}/unarchive"))
            else:
                followups.append(await client.delete(url))
            if subscriber_fails:
                raise RuntimeError("Archive subscriber failed after the follow-up")

    async def observe(event):
        if event.get("application_id") == app_id:
            notices.append((event["type"], event["application"]["archived"], event["application"]["pinned"]))

    session_manager.on_broadcast("archive-followup", follow_up, required=True)
    session_manager.on_broadcast("archive-followup-observer", observe)
    try:
        archived = await asyncio.wait_for(client.post(f"{url}/archive"), 3)
        assert archived.status_code == 200
        assert (archived.json()["archived"], archived.json()["pinned"]) == (True, False)
        assert len(followups) == 1
        current = await client.get(url)
        if next_action == "restore":
            assert followups[0].status_code == current.status_code == 200
            assert followups[0].json() == current.json()
            assert notices[-1:] == [("application_updated", False, True)]
        else:
            assert followups[0].status_code == 204
            assert current.status_code == 404
            assert [kind for kind, _, _ in notices[-1:]] == ["application_deleted"]
        assert notices[:-1] == ([] if subscriber_fails else [("application_archived", True, False)])
    finally:
        session_manager.remove_broadcast("archive-followup")
        session_manager.remove_broadcast("archive-followup-observer")


async def test_application_list_reads_entry_icon_and_start_script_off_loop(client, db, monkeypatch):
    import threading

    from server import app_backends, applications

    row = await _api_create(client)
    uri = "data:image/png;base64,AAAA"
    (Path(row["app_dir"]) / "index.html").write_text(f'<link rel="icon" href="{uri}">')
    await db.update_application(row["id"], status="ready", icon_src=uri)
    loop_thread = threading.get_ident()
    reads = {}

    def watch(module, name):
        read = getattr(module, name)

        def checked(*args, **kwargs):
            reads[name] = threading.get_ident()
            return read(*args, **kwargs)

        monkeypatch.setattr(module, name, checked)

    watch(applications, "entry_available")
    watch(applications, "entry_icon_src")
    watch(app_backends, "backend_script")
    response = await client.get("/api/applications")
    assert response.status_code == 200
    item, = response.json()
    assert (item["status"], item["icon_src"], item["backend"]["state"]) == ("ready", uri, "absent")
    assert set(reads) == {"entry_available", "entry_icon_src", "backend_script"}
    assert loop_thread not in reads.values()


async def test_management_read_never_waits_for_a_fifo_substituted_for_an_inline_icon_page(client, db, monkeypatch):
    created = await _api_create(client)
    entry = Path(created["app_dir"]) / "index.html"
    uri = "data:image/png;base64,AAAA"
    entry.write_text(f'<link rel="icon" href="{uri}">')
    await db.update_application(created["id"], status="ready", icon_src=uri)
    fifo = entry.with_name("pipe")
    os.mkfifo(fifo)
    file_open, fd_open = open, os.open

    def substitute(path, flags):
        if path in (entry, str(entry)):
            fifo.replace(entry)
            # Refuse a blocking open here so the regression cannot hang pytest.
            assert flags & (os.O_PATH | os.O_NONBLOCK), "opening a FIFO would wait for a writer"

    def open_file(path, *args, **kwargs):
        substitute(path, os.O_RDONLY)
        return file_open(path, *args, **kwargs)

    def open_fd(path, flags, *args, **kwargs):
        substitute(path, flags)
        return fd_open(path, flags, *args, **kwargs)

    monkeypatch.setattr("builtins.open", open_file)
    monkeypatch.setattr(os, "open", open_fd)
    response = await client.get(f"/api/applications/{created['id']}")
    assert entry.is_fifo()
    assert response.status_code == 200 and response.json()["icon_src"] is None


@pytest.mark.parametrize("hidden", [True, False])
async def test_archived_inline_icon_requires_a_visible_entry_at_publication(client, db, hidden):
    created = await _api_create(client, icon="🌱")
    app_id = created["id"]
    url = f"/api/applications/{app_id}"
    root = Path(created["app_dir"])
    entry = root / "index.html"
    uri = "data:image/png;base64,AAAA"
    entry.write_text(f'<link rel="icon" href="{uri}">')
    await db.update_application(app_id, status="ready", icon_src=uri)
    assert (await client.post(f"{url}/archive")).status_code == 200
    if hidden:
        (root / ".git").mkdir()
        entry.rename(root / ".git" / "page")
        entry.symlink_to(".git/page")
    notices = []

    async def observe(event):
        if event.get("type") == "application_updated" and event.get("application_id") == app_id:
            notices.append(event["application"])

    session_manager.on_broadcast("restore-icon", observe)
    try:
        archived = (await client.get("/api/applications?archived=true")).json()
        listed = next(row for row in archived if row["id"] == app_id)
        detail = (await client.get(url)).json()
        if hidden:
            entry.unlink()
            entry.write_text("<p>Restored page without the old icon</p>")
        current = (await client.get(url)).json()
        assert current["status"] == "ready"
        restored = (await client.post(f"{url}/unarchive")).json()
        assert notices
        for row in (listed, detail, current, restored, *notices):
            assert row["icon_src"] == (None if hidden else uri)
            assert row["icon"] == "🌱"
        assert (await db.get_application(app_id))["icon_src"] == uri
    finally:
        session_manager.remove_broadcast("restore-icon")


async def test_api_archived_app_patch_and_new_builder_publish_updates(client):
    created = await _api_create(client)
    app_id = created["id"]
    url = f"/api/applications/{app_id}"
    assert (await client.post(f"{url}/archive")).status_code == 200
    original = created["session_id"]
    assert (await client.delete(f"/api/sessions/{original}")).status_code == 204
    notices = []

    async def observe(event):
        if event.get("application_id") == app_id:
            notices.append((event["type"], event["application"]))

    session_manager.on_broadcast("archived-app-updates", observe)
    try:
        patched = await client.patch(url, json={"name": "Renamed archived app"})
        assert patched.status_code == 200
        assert notices[-1][0] == "application_updated"
        assert notices[-1][1]["name"] == patched.json()["name"]
        assert notices[-1][1]["archived"] is True

        rebuilt = await client.post(f"{url}/build", json={"prompt": "Use a new build session"})
        assert rebuilt.status_code == 200
        successor = rebuilt.json()["session_id"]
        assert successor and successor != original
        assert notices[-1][0] == "application_updated"
        assert notices[-1][1]["session_id"] == successor
        assert notices[-1][1]["archived"] is True
    finally:
        session_manager.remove_broadcast("archived-app-updates")


async def test_api_app_metadata_does_not_expose_other_accounts_deletion(client, db, monkeypatch):
    created = await _api_create(client)
    app_id = created["id"]
    url = f"/api/applications/{app_id}"
    _, token = await create_account(db, username="other-app-observer")
    foreign = {"Authorization": f"Bearer {token}"}
    entered, release = asyncio.Event(), asyncio.Event()
    retire_writers = session_manager.retire_application_writers

    async def hold_deletion(session_ids):
        entered.set()
        await release.wait()
        await retire_writers(session_ids)

    monkeypatch.setattr(session_manager, "retire_application_writers", hold_deletion)
    deletion = asyncio.create_task(client.delete(url))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (await client.get(url)).json()["deletion"]["phase"] == "retiring"
        for action in ("archive", "unarchive", "pin", "unpin"):
            missing = await client.post(f"/api/applications/missing/{action}", headers=foreign)
            denied = await client.post(f"{url}/{action}", headers=foreign)
            assert (denied.status_code, denied.json()) == (missing.status_code, missing.json())
            assert denied.status_code == 404
            assert (await client.post(f"{url}/{action}")).status_code == 409
    finally:
        release.set()
        assert (await asyncio.wait_for(deletion, 3)).status_code == 204


async def test_api_cancelled_archive_commits_and_publishes_once(client, db, monkeypatch):
    from server.db.transaction import Transaction

    created = await _api_create(client)
    app_id = created["id"]
    url = f"/api/applications/{app_id}"
    entered, release, published = (asyncio.Event() for _ in range(3))
    notices = []
    async with db.transaction(write=True) as tx:
        await tx.execute("CREATE TEMP TABLE archive_writes (id TEXT, archived INTEGER)")
        await tx.execute(
            "CREATE TEMP TRIGGER archive_writes_audit AFTER UPDATE OF archived ON applications "
            "BEGIN INSERT INTO archive_writes VALUES (NEW.id, NEW.archived); END"
        )

    execute = Transaction.execute

    async def hold_archive(tx, sql, parameters=()):
        cursor = await execute(tx, sql, parameters)
        if sql.startswith("UPDATE applications SET archived"):
            entered.set()
            await release.wait()
        return cursor

    async def observe(event):
        if event.get("application_id") == app_id:
            notices.append((event["type"], event["application"]["archived"]))
            published.set()

    monkeypatch.setattr(Transaction, "execute", hold_archive)
    session_manager.on_broadcast("cancelled-archive-observer", observe)
    request = asyncio.create_task(client.post(f"{url}/archive"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, 3)
        release.set()
        await asyncio.wait_for(published.wait(), 3)
        assert (await client.get(url)).json()["archived"] is True
        async with db.transaction(write=False) as tx:
            rows = await tx.fetch_all("SELECT id, archived FROM archive_writes")
        assert [tuple(row) for row in rows] == [(app_id, 1)]
        assert notices == [("application_archived", True)]
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        session_manager.remove_broadcast("cancelled-archive-observer")


@pytest.mark.asyncio
async def test_api_build_requires_a_prompt(client):
    created = await _api_create(client)
    resp = await client.post(
        f"/api/applications/{created['id']}/build", json={"prompt": ""}, headers=client.headers
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Static serving
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_static_serves_the_entrypoint_for_the_app_root(client):
    created = await _api_create(client, name="Served")
    with open(os.path.join(created["app_dir"], "index.html"), "w") as f:
        f.write("<h1>Hello Octopus</h1>")

    resp = await client.get(f"/apps/{created['id']}/", headers=client.headers)
    assert resp.status_code == 200
    assert "Hello Octopus" in resp.text
    assert resp.headers["content-type"].startswith("text/html")
    assert resp.headers["cache-control"] == "no-store"


@pytest.mark.skipif(os.geteuid() == 0, reason="Needs ordinary POSIX file permissions")
async def test_unreadable_app_files_are_unavailable_in_management_and_static_get(client, db):
    row = await _api_create(client, name="Restricted files")
    root = Path(row["app_dir"])
    for name in ("index.html", "icon.svg"):
        (root / name).write_text("private")
        (root / name).chmod(0o044)
    await db.update_application(row["id"], status="ready", icon_src="icon.svg")
    detail = (await client.get(f"/api/applications/{row['id']}")).json()
    assert detail["status"] == "failed"
    assert detail["icon_src"] is None
    for name in ("", "index.html", "icon.svg"):
        assert (await client.get(f"/apps/{row['id']}/{name}")).status_code == 404


async def test_saved_ready_git_entry_is_unavailable_in_management_without_losing_the_diagnostic(client, db):
    row = await _api_create(client, name="Hidden entry")
    root = Path(row["app_dir"])
    (root / ".git").mkdir()
    (root / ".git/index.html").write_text("private")
    (root / "reader.html").symlink_to(".git/index.html")
    await db.update_application(row["id"], status="ready", entrypoint="reader.html", error="prior build error")
    assert (await client.get(f"/apps/{row['id']}/")).status_code == 404
    detail = (await client.get(f"/api/applications/{row['id']}")).json()
    listed = next(app for app in (await client.get("/api/applications")).json() if app["id"] == row["id"])
    for observed in (detail, listed):
        assert observed["status"] == "failed" and observed["error"] == "prior build error"
    assert (await db.get_application(row["id"]))["status"] == "ready"


async def test_git_metadata_is_never_static_content_even_under_aliases(client, db):
    from server.applications import discover_icon_src

    row = await _api_create(client, name="Local repository")
    root = Path(row["app_dir"])
    url = f"/apps/{row['id']}/"
    (root / ".git").mkdir()
    (root / ".git/index.html").write_text('<link rel="icon" href="data:image/png;base64,private">')
    (root / "alias").symlink_to(".git")
    (root / "icon.svg").symlink_to(".git/index.html")
    await db.update_application(row["id"], icon_src="icon.svg")
    assert (await client.get(f"/api/applications/{row['id']}")).json()["icon_src"] is None
    (root / "nested").mkdir()
    (root / "nested/.git").write_text("gitdir: private")
    (root / "nested/index.html").write_text("public")
    (root / "public").symlink_to("nested")
    (root / ".gitignore").write_text("public")
    (root / "linked").mkdir()
    (root / "linked/.git").symlink_to("../nested")
    for path in (".git", ".git/", ".git/index.html", "%2egit/index.html", "alias/", "alias/index.html",
                 "icon.svg", "nested/.git", "public/.git", "linked/.git/", "linked/.git/index.html"):
        assert (await client.get(url + path)).status_code == 404, path
    for path in (".gitignore", "public/", "nested/index.html"):
        assert (await client.get(url + path)).text == "public"
    for entry in ("alias/index.html", "linked/.git/index.html", "nested/.git"):
        response = await client.patch(f"/api/applications/{row['id']}", json={"entrypoint": entry})
        assert response.status_code == 400
        await db.update_application(row["id"], entrypoint=entry)
        assert (await client.get(url)).status_code == 404
        assert not singleton_application_manager.is_built({**row, "entrypoint": entry})
        assert discover_icon_src(str(root), entry) is None
        (root / "index.html").write_text(f'<link rel="icon" href="{entry}">')
        assert discover_icon_src(str(root), "index.html") is None


async def test_static_does_not_publish_instance_metrics(client, monkeypatch):
    from server.applications import app_scope_token, discover_icon_src

    created = await _api_create(client, name="Local metrics")
    root = Path(created["app_dir"])
    url = f"/apps/{created['id']}/"
    scoped = {"Authorization": "", "X-Octopus-App-Token": app_scope_token(created["id"])}
    (root / "page.html").write_text("ordinary")
    monkeypatch.setattr(settings, "metrics_db_path", str(root / "local.db"))
    for suffix in ("", "-wal", "-shm", "-journal"):
        target = root / ("local.db" + suffix)
        target.write_bytes(b"instance only")
        hard = root / ("hard" + suffix)
        hard.hardlink_to(target)
        link = root / ("link" + suffix)
        link.symlink_to(hard)
        for headers in (scoped, client.headers):
            assert (await client.get(url + "page.html", headers=headers)).text == "ordinary"
            for path in (target, hard, link):
                assert (await client.get(url + path.name, headers=headers)).status_code == 404
    (root / "index.html").symlink_to("local.db")
    assert (await client.get(url, headers=scoped)).status_code == 404
    (root / "local.db").write_text('<link rel="icon" href="data:image/png;base64,private">')
    assert discover_icon_src(str(root), "index.html") is None


@pytest.mark.parametrize("when", ["before-open", "before-send"])
async def test_scoped_static_range_stays_on_checked_file_during_rebuild(client, monkeypatch, when):
    from fastapi.responses import FileResponse

    from server.applications import app_scope_token

    created = await _api_create(client, name="Concurrent rebuild")
    page = Path(created["app_dir"]) / "page.html"
    page.write_bytes(b"ordinary")
    private = page.with_name("local.db")
    private.write_bytes(b"personal")
    monkeypatch.setattr(settings, "metrics_db_path", str(private))
    deliver = FileResponse.__call__
    open_file = os.open

    def rebuild():
        page.unlink()
        page.hardlink_to(private)

    def replace_before_open(path, *args, **kwargs):
        if path == page:
            rebuild()
        return open_file(path, *args, **kwargs)

    async def replace_before_send(response, *args, **kwargs):
        rebuild()
        await deliver(response, *args, **kwargs)

    if when == "before-open":
        monkeypatch.setattr(os, "open", replace_before_open)
    else:
        monkeypatch.setattr(FileResponse, "__call__", replace_before_send)
    scoped = {"Authorization": "", "X-Octopus-App-Token": app_scope_token(created["id"]), "Range": "bytes=1-4"}
    url = f"/apps/{created['id']}/page.html"
    response = await client.get(url, headers=scoped)
    assert page.samefile(private)
    if when == "before-open":
        assert response.status_code == 404
    else:
        assert response.status_code == 206 and response.content == b"rdin"
    assert (await client.get(url, headers=scoped)).status_code == 404


async def test_static_still_works_when_metrics_parent_is_a_file(client, monkeypatch):
    created = await _api_create(client, name="Unavailable metrics")
    root = Path(created["app_dir"])
    (root / "index.html").write_text("ordinary")
    monkeypatch.setattr(settings, "metrics_db_path", str(root / "index.html/local.db"))
    assert (await client.get(f"/apps/{created['id']}/")).text == "ordinary"


async def test_static_handles_legacy_nul_entrypoint_and_patch_repairs_it(client, db, models):
    original_entrypoint = "pages/原始 页面.html"
    created = await _api_create(client, entrypoint=original_entrypoint)
    app_id = created["id"]
    api_url = f"/api/applications/{app_id}"
    app_url = f"/apps/{app_id}/"
    app_dir = Path(created["app_dir"])
    (app_dir / "pages").mkdir()
    (app_dir / original_entrypoint).write_text("Original app", encoding="utf-8")
    original = await client.get(app_url)
    assert created["entrypoint"] == original_entrypoint
    assert original.status_code == 200
    assert original.text == "Original app"

    # Reproduce an existing row saved before the request validation applied.
    await db.update_application(app_id, entrypoint="pages/old\x00.html")
    metadata = await client.get(api_url)
    assert metadata.status_code == 200
    assert metadata.json()["entrypoint"] == "pages/old\x00.html"
    missing = await client.get(app_url)
    assert missing.status_code == 404, missing.text
    await models.emit(session_manager, {"type": "result", "session_id": created["session_id"]})
    assert (await client.get(api_url)).json()["status"] == "failed"

    repaired_entrypoint = "pages/修复 页面.html"
    (app_dir / repaired_entrypoint).write_text("Repaired app", encoding="utf-8")
    repaired = await client.patch(api_url, json={"entrypoint": repaired_entrypoint})

    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["id"] == app_id
    assert repaired.json()["entrypoint"] == repaired_entrypoint
    assert repaired.json()["status"] == "ready"
    page = await client.get(app_url)
    assert page.status_code == 200
    assert page.text == "Repaired app"


@pytest.mark.asyncio
async def test_static_serves_nested_assets(client):
    created = await _api_create(client, name="Assets")
    os.makedirs(os.path.join(created["app_dir"], "assets"))
    with open(os.path.join(created["app_dir"], "assets", "app.js"), "w") as f:
        f.write("console.log(1)")

    resp = await client.get(f"/apps/{created['id']}/assets/app.js", headers=client.headers)
    assert resp.status_code == 200
    assert resp.text == "console.log(1)"
    assert "javascript" in resp.headers["content-type"]


@pytest.mark.parametrize("mount", [
    "none", "included", "stripped", "synthesized", "synthesized-trailing-slash",
    "synthesized-with-child-mount", "without-raw-path",
])
async def test_static_redirects_encoded_directory_and_serves_relative_asset(client, mount):
    created = await _api_create(client, name="Directory URLs")
    app_dir = Path(created["app_dir"])
    directory = app_dir / "课 # %2F"
    directory.mkdir()
    (directory / "index.html").write_text('<script src="./script.js"></script>')
    (directory / "script.js").write_text("console.log('nested')")
    server_root = {
        "none": "",
        "synthesized": "/site #1%2f",
        "synthesized-trailing-slash": "/portal/",
        "synthesized-with-child-mount": "/site #1%2f",
    }.get(mount, "/挂 载")
    child_mount = "/child space" if mount == "synthesized-with-child-mount" else ""
    external_root = server_root.rstrip("/")
    prefix = external_root + child_mount
    encoded_prefix = quote(prefix)
    raw_prefix = encoded_prefix.lower() if mount == "included" else encoded_prefix
    raw_prefix_bytes = raw_prefix.encode("ascii")
    routed_app = Router(routes=[Mount(child_mount, app=app)]) if child_mount else app
    app_url = f"{raw_prefix}/apps/{created['id']}"
    encoded_directory = "%e8%af%be%20%23%20%252F%2f"
    if mount == "without-raw-path":
        encoded_directory = "%E8%AF%BE%20%23%20%252F"
    directory_url = f"{app_url}/{encoded_directory}"
    query = "view=a%2fb&view=b+c&empty=&flag"
    token = client.headers["Authorization"].removeprefix("Bearer ")

    async def entry(scope, receive, send):
        if mount == "stripped":
            scope["path"] = scope["path"].removeprefix(prefix)
            scope["raw_path"] = scope["raw_path"].removeprefix(raw_prefix_bytes)
        elif mount.startswith("synthesized"):
            # The proxy strips its external prefix, then Uvicorn prepends its configured root_path.
            scope["path"] = server_root + scope["path"].removeprefix(external_root)
            raw_request = scope["raw_path"].removeprefix(quote(external_root).encode("ascii"))
            scope["raw_path"] = server_root.encode("ascii") + raw_request
        elif mount == "without-raw-path":
            scope.pop("raw_path")
        await routed_app(scope, receive, send)

    transport = ASGITransport(app=entry, root_path=server_root)
    async with AsyncClient(transport=transport, base_url="http://test") as browser:
        browser.cookies.set("octopus_app_token", token, path=f"{encoded_prefix}/apps")
        response = await browser.get(f"{directory_url}?{query}", follow_redirects=True)
        assert response.status_code == 200, response.text
        assert [item.status_code for item in response.history] == [307]
        assert response.history[0].headers["location"] == f"{directory_url}/?{query}"
        assert response.text == '<script src="./script.js"></script>'
        script = await browser.get(response.url.join("./script.js"))
        assert script.status_code == 200
        assert script.text == "console.log('nested')"
        assert not script.history
        canonical = await browser.get(f"{directory_url}/?{query}", follow_redirects=True)
        assert canonical.status_code == 200
        assert not canonical.history


@pytest.mark.asyncio
async def test_static_accepts_query_token_and_cookie(client):
    token = client.headers["Authorization"].removeprefix("Bearer ")
    created = await _api_create(client, name="Authy")
    with open(os.path.join(created["app_dir"], "index.html"), "w") as f:
        f.write("ok")

    # No credentials at all.
    client.headers.pop("Authorization")
    assert (await client.get(f"/apps/{created['id']}/")).status_code == 401
    # ?token= — what an "open in a new tab" link uses.
    assert (
        await client.get(f"/apps/{created['id']}/", params={"token": token})
    ).status_code == 200
    # The cookie the SPA sets before mounting the iframe. Set on the client
    # rather than per request: httpx deprecated per-request `cookies=` because
    # what it should do about persistence is ambiguous, and a browser sends the
    # cookie jar it has — which is what setting it on the client models.
    client.cookies.set("octopus_app_token", token)
    assert (await client.get(f"/apps/{created['id']}/")).status_code == 200
    client.cookies.set("octopus_app_token", "wrong")
    assert (await client.get(f"/apps/{created['id']}/")).status_code == 401
    client.cookies.clear()


@pytest.mark.asyncio
async def test_static_cookie_survives_a_token_javascript_encodes(client, monkeypatch):
    """A token containing `@` must still open the iframe.

    The SPA writes this cookie with `encodeURIComponent`, and has to: a raw `;`
    or `,` in the value would truncate the header. Starlette's cookie parser
    strips quoting but does not decode percent escapes, so `@` reached the check
    as `%40`, matched nothing, and every `/apps/*` request 401'd — the iframe,
    its scripts and its own fetches with it.

    Nothing caught it because every token in the suite, and the one on the box
    that found it, happened to encode to itself. It appears the first time
    someone rotates to a token that does not — which is exactly how it appeared.
    """
    from server import users as users_module

    created = await _api_create(client, name="Encoded")
    with open(os.path.join(created["app_dir"], "index.html"), "w") as f:
        f.write("ok")

    # Any token with a character JS encodes reproduces it; never a real one.
    rotated = "an@encoded-token!"
    monkeypatch.setattr(users_module, "new_token", lambda: rotated)
    owner = await session_manager.db.get_system_agent()
    assert await deps.get_user_manager().issue_token(owner["user_id"]) == rotated
    client.headers.pop("Authorization")
    # Character for character what the browser stores: encodeURIComponent
    # leaves !*()' alone and percent-encodes the rest.
    encoded = quote(rotated, safe="!*()'")
    assert encoded != rotated, "pick a token JS actually encodes"

    client.cookies.set("octopus_app_token", encoded)
    assert (await client.get(f"/apps/{created['id']}/")).status_code == 200
    client.cookies.set("octopus_app_token", quote("nope@wrong", safe="!*()'"))
    assert (await client.get(f"/apps/{created['id']}/")).status_code == 401
    client.cookies.clear()


@pytest.mark.asyncio
async def test_static_traversal_is_a_404(client, tmp_path):
    """Encoded traversal is what actually reaches the server — HTTP clients
    (httpx here, every browser in the wild) collapse literal `..` segments
    before sending. Both shapes are covered: the encoded ones must 404, and
    none of them may ever return the file outside the app."""
    created = await _api_create(client, name="Locked")
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")

    for path in ("..%2Fsecret.txt", "%2e%2e/secret.txt", "....//secret.txt"):
        resp = await client.get(f"/apps/{created['id']}/{path}", headers=client.headers)
        assert resp.status_code == 404, path

    for path in ("../secret.txt", "a/../../secret.txt"):
        resp = await client.get(f"/apps/{created['id']}/{path}", headers=client.headers)
        assert "top secret" not in resp.text, path


@pytest.mark.asyncio
async def test_static_refuses_a_symlink_out_of_the_app(client, tmp_path):
    created = await _api_create(client, name="Linked")
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    os.symlink(str(secret), os.path.join(created["app_dir"], "link.txt"))

    resp = await client.get(f"/apps/{created['id']}/link.txt", headers=client.headers)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_static_missing_file_and_missing_app_are_404(client):
    created = await _api_create(client, name="Empty")
    assert (
        await client.get(f"/apps/{created['id']}/", headers=client.headers)
    ).status_code == 404
    assert (await client.get("/apps/ghost/x.html", headers=client.headers)).status_code == 404


@pytest.mark.asyncio
async def test_static_bare_app_url_redirects_to_a_trailing_slash(client):
    created = await _api_create(client, name="Redirected", entrypoint="pages/index.html")
    app_url = f"/apps/{created['id']}"
    app_dir = Path(created["app_dir"])
    (app_dir / "pages").mkdir()
    (app_dir / "pages" / "index.html").write_text('<script src="./root.js"></script>')
    (app_dir / "root.js").write_text("console.log('root')")
    token = client.headers["Authorization"].removeprefix("Bearer ")

    response = await client.get(
        f"{app_url}?token={token}&path=missing", headers={"Authorization": ""}, follow_redirects=True,
    )
    assert [item.status_code for item in response.history] == [307]
    assert response.history[0].headers["location"] == f"{app_url}/?token={token}&path=missing"
    assert response.status_code == 200
    assert response.text == '<script src="./root.js"></script>'
    script = await client.get(response.url.join("./root.js"))
    assert script.status_code == 200
    assert script.text == "console.log('root')"


async def test_directory_redirect_requires_authorization_and_a_servable_entrypoint(client, tmp_path):
    created = await _api_create(client, name="Directory boundaries")
    app_dir = Path(created["app_dir"])
    (app_dir / "valid").mkdir()
    (app_dir / "valid" / "index.html").write_text("nested")
    (app_dir / "empty").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "index.html").write_text("outside")
    (app_dir / "escape").symlink_to(outside, target_is_directory=True)
    (app_dir / "empty" / "index.html").symlink_to(outside / "index.html")
    app_url = f"/apps/{created['id']}"

    for path in ("", "/valid"):
        response = await client.get(app_url + path, headers={"Authorization": ""})
        assert response.status_code == 401
        assert "location" not in response.headers
    for path in ("", "/missing", "/escape", "/empty", "/%2e%2e"):
        response = await client.get(app_url + path)
        assert response.status_code == 404
        assert "location" not in response.headers


# --------------------------------------------------------------------------- #
# Icon discovery — an application supplying its own icon
# --------------------------------------------------------------------------- #


def _app(tmp_path, name="app"):
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def test_icon_found_by_convention_at_the_root(tmp_path):
    """`icon.svg` at the root is what compose_build_prompt asks agents for."""
    from server.applications import discover_icon_src

    d = _app(tmp_path)
    (Path(d) / "index.html").write_text("<html></html>")
    (Path(d) / "icon.svg").write_text("<svg/>")
    assert discover_icon_src(d, "index.html") == "icon.svg"


def test_convention_candidates_are_tried_in_priority_order(tmp_path):
    from server.applications import discover_icon_src

    d = _app(tmp_path)
    (Path(d) / "index.html").write_text("<html></html>")
    (Path(d) / "favicon.png").write_text("x")
    (Path(d) / "apple-touch-icon.png").write_text("x")
    assert discover_icon_src(d, "index.html") == "favicon.png"
    (Path(d) / "icon.svg").write_text("<svg/>")
    assert discover_icon_src(d, "index.html") == "icon.svg"


def test_icon_found_via_the_link_tag_in_a_subdirectory(tmp_path):
    """The case a convention-only implementation misses. Real apps declare
    their mark with <link rel="icon"> and keep it in a subdirectory — both apps
    on the machine this feature was requested from do exactly that."""
    from server.applications import discover_icon_src

    d = _app(tmp_path)
    (Path(d) / "assets").mkdir()
    (Path(d) / "assets" / "mark.svg").write_text("<svg/>")
    (Path(d) / "index.html").write_text(
        '<html><head><link rel="icon" href="assets/mark.svg" '
        'type="image/svg+xml" /></head></html>'
    )
    assert discover_icon_src(d, "index.html") == "assets/mark.svg"


def test_inline_data_uri_icon_is_kept_verbatim(tmp_path):
    """An inline SVG favicon IS the app's real mark. Rendered through <img
    src>, so scripts inside the SVG don't execute."""
    from server.applications import discover_icon_src

    d = _app(tmp_path)
    uri = "data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%3E%3C/svg%3E"
    (Path(d) / "index.html").write_text(
        f'<html><head><link rel="icon" href="{uri}"></head></html>'
    )
    assert discover_icon_src(d, "index.html") == uri


def test_non_image_data_uri_is_rejected(tmp_path):
    from server.applications import discover_icon_src

    d = _app(tmp_path)
    (Path(d) / "index.html").write_text(
        '<html><head><link rel="icon" href="data:text/html,<script>alert(1)</script>">'
        "</head></html>"
    )
    assert discover_icon_src(d, "index.html") is None


def test_remote_icon_is_not_adopted(tmp_path):
    """Not ours to serve, and not always reachable."""
    from server.applications import discover_icon_src

    d = _app(tmp_path)
    (Path(d) / "index.html").write_text(
        '<html><head><link rel="icon" href="https://example.com/i.png"></head></html>'
    )
    assert discover_icon_src(d, "index.html") is None


def test_icon_escaping_the_app_dir_is_rejected(tmp_path):
    """Same guard as the static route: `..` and symlinks pointing out are
    refused, so an app can't nominate a file it was never given."""
    from server.applications import discover_icon_src

    outside = tmp_path / "secret.svg"
    outside.write_text("<svg/>")
    d = _app(tmp_path, "escaper")
    (Path(d) / "index.html").write_text(
        '<html><head><link rel="icon" href="../secret.svg"></head></html>'
    )
    assert discover_icon_src(d, "index.html") is None

    # ...and via a symlink that points outside.
    d2 = _app(tmp_path, "linker")
    (Path(d2) / "index.html").write_text(
        '<html><head><link rel="icon" href="link.svg"></head></html>'
    )
    os.symlink(str(outside), str(Path(d2) / "link.svg"))
    assert discover_icon_src(d2, "index.html") is None


def test_oversized_icon_file_is_skipped(tmp_path):
    """A stray large asset isn't a sidebar icon, and would be fetched on every
    render of every row."""
    from server.application_static import _MAX_ICON_BYTES, discover_icon_src

    d = _app(tmp_path)
    (Path(d) / "index.html").write_text("<html></html>")
    (Path(d) / "icon.png").write_bytes(b"x" * (_MAX_ICON_BYTES + 1))
    assert discover_icon_src(d, "index.html") is None


def test_oversized_inline_icon_is_skipped(tmp_path):
    """An inline icon ships in every API response, so it has to stay small."""
    from server.application_static import _MAX_DATA_ICON_CHARS, discover_icon_src

    d = _app(tmp_path)
    huge = "data:image/svg+xml," + ("a" * (_MAX_DATA_ICON_CHARS + 1))
    (Path(d) / "index.html").write_text(
        f'<html><head><link rel="icon" href="{huge}"></head></html>'
    )
    assert discover_icon_src(d, "index.html") is None


def test_no_icon_anywhere_is_none(tmp_path):
    from server.applications import discover_icon_src

    d = _app(tmp_path)
    (Path(d) / "index.html").write_text("<html><head></head></html>")
    assert discover_icon_src(d, "index.html") is None


def test_missing_entrypoint_does_not_throw(tmp_path):
    """Discovery runs even for a failed build, where the entrypoint may never
    have been written."""
    from server.applications import discover_icon_src

    d = _app(tmp_path)
    assert discover_icon_src(d, "index.html") is None
    (Path(d) / "icon.svg").write_text("<svg/>")
    assert discover_icon_src(d, "index.html") == "icon.svg"


async def test_current_reopen_preserves_a_missing_discovered_icon(tmp_path):
    """Opening a complete baseline keeps the original app and nullable icon."""
    db_file = str(tmp_path / "old.db")
    seed = Database(db_file)
    await seed.initialize()
    owner, _ = await create_account(seed, extra_roots=[tmp_path])
    await seed.save_application(app_id="a1", name="Legacy", app_dir="/tmp/legacy",
                                entrypoint="index.html", status="ready", created_at="t",
                                updated_at="t", user_id=owner["id"])
    expected = await seed.get_application("a1", owner["id"])
    await seed.close()

    db = Database(db_file)
    await db.initialize()
    try:
        row = await db.get_application("a1")
        assert row is not None
        assert row == expected
        assert row["user_id"] == owner["id"]
        assert row["name"] == "Legacy"    # the old row survived
        assert row["icon_src"] is None    # and simply has no icon yet
    finally:
        await db.close()


async def test_evaluate_discovers_and_clears_the_icon(am, db, mgr, sent, models):
    """The icon refreshes on every evaluation: it appears when the agent writes
    one, and clears when the file is removed — without ever touching the emoji
    a user typed."""
    app = await _create_app(am, db, name="Iconic")
    app_dir = app["app_dir"]
    Path(app_dir, "index.html").write_text("<html></html>")
    Path(app_dir, "icon.svg").write_text("<svg/>")

    await models.emit(mgr, {"type": "result", "session_id": app["session_id"]})
    assert (await db.get_application(app["id"]))["icon_src"] == "icon.svg"

    # Agent removes it in a later build → the record must not keep pointing at
    # a file that no longer exists.
    os.remove(Path(app_dir, "icon.svg"))
    await am._evaluate(app)
    assert (await db.get_application(app["id"]))["icon_src"] is None


async def test_discovered_icon_never_overwrites_a_user_emoji(am, db, mgr, sent, models):
    """`icon` is the user's; `icon_src` is the app's. A rebuild touches only
    the second."""
    app = await _create_app(am, db, name="Emoji Keeper", icon="💠")
    Path(app["app_dir"], "index.html").write_text("<html></html>")
    Path(app["app_dir"], "icon.svg").write_text("<svg/>")

    await models.emit(mgr, {"type": "result", "session_id": app["session_id"]})
    row = await db.get_application(app["id"])
    assert row["icon"] == "💠"          # untouched
    assert row["icon_src"] == "icon.svg"  # and the file was still found


# --------------------------------------------------------------------------- #
# Backends (application-backends.md)
# --------------------------------------------------------------------------- #


def _script(app_dir: str, name: str, body: str, executable: bool = True) -> None:
    import stat

    path = Path(app_dir) / name
    path.write_text(body)
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IXUSR)


async def test_static_entrypoint_patch_keeps_backend_request_and_installation(client, models, monkeypatch):
    row = await _api_create(client, name="Entrypoint with a running backend")
    directory = Path(row["app_dir"])
    api_url = f"/api/applications/{row['id']}"
    app_url = f"/apps/{row['id']}"
    data = directory.with_name(directory.name + ".data")
    (directory / "index.html").write_text("Original entrypoint")
    (directory / "other.html").write_text('<link rel="icon" href="new.svg">New entrypoint')
    (directory / "new.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    _script(row["app_dir"], "install.sh", '#!/bin/sh\necho installed >> "$APP_DATA_DIR/installs"\n')
    backend = """
import http.server, os, time
from pathlib import Path
class Handler(http.server.BaseHTTPRequestHandler):
 def do_GET(self):
  if self.path == '/api/held':
   Path('request-entered').touch()
   while not Path('release-request').exists():
    time.sleep(0.01)
  self.send_response(200)
  self.end_headers()
  self.wfile.write(b'original backend')
 def log_message(self, *args): pass
http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), Handler).serve_forever()
"""
    write_backend(directory, backend)
    await models.emit(session_manager, {"type": "result", "session_id": row["session_id"]})
    original = (await client.get(api_url)).json()

    held = asyncio.create_task(client.get(f"{app_url}/api/held"))
    try:
        async with asyncio.timeout(8):
            while not (directory / "request-entered").exists():
                await asyncio.sleep(0.01)
        patched = await client.patch(api_url, json={"entrypoint": "other.html"})
        assert patched.status_code == 200, patched.text
        assert patched.json()["status"] == "ready"
        assert patched.json()["icon_src"] == "new.svg"
        assert "New entrypoint" in (await client.get(f"{app_url}/")).text
        assert not held.done()
        (directory / "release-request").touch()
        response = await asyncio.wait_for(asyncio.shield(held), 5)
        assert (response.status_code, response.text) == (200, "original backend")
        assert (await client.get(f"{app_url}/api/current")).text == "original backend"
        assert (data / "installs").read_text().splitlines() == ["installed"]

        build = await client.post(f"{api_url}/build", json={"prompt": "Update the backend"})
        assert build.json()["status"] == "building"
        build_session = session_manager.get_session(row["session_id"])
        assert build_session is not None
        # This test stubs start_message with CompletionModels (bypassing
        # OwnerRuntime), so drive the write lease explicitly around the edit.
        holder = singleton_application_manager.try_claim_write_turn(
            row["id"], build_session, "req-static-patch", "work-static-patch",
        )
        assert holder is not None
        await singleton_application_manager.prepare_write_lease(holder)
        assert (await client.get(api_url)).json()["backend"]["state"] == "stopped"
        write_backend(directory, backend.replace("original backend", "rebuilt backend"))
        projection_entered, project = asyncio.Event(), asyncio.Event()
        original_projection = singleton_application_manager._project_completion

        async def wait_to_project(app_id, session_id, completion, *args, **kwargs):
            assert completion.recording_state == "committed"
            projection_entered.set()
            await project.wait()
            return await original_projection(app_id, session_id, completion, *args, **kwargs)

        monkeypatch.setattr(singleton_application_manager, "_project_completion", wait_to_project)
        finishing = asyncio.create_task(models.emit(session_manager, {"type": "result", "session_id": row["session_id"]}))
        try:
            await asyncio.wait_for(projection_entered.wait(), 5)
            during_projection = await client.patch(api_url, json={"entrypoint": "index.html"})
            assert during_projection.json()["status"] == "building"
        finally:
            project.set()
            await asyncio.wait_for(finishing, 5)
            await singleton_application_manager.release_write_holder(holder)
        async with asyncio.timeout(8):
            while (await client.get(api_url)).json()["backend"]["state"] != "stopped":
                await asyncio.sleep(0.01)
        assert (await client.get(f"{app_url}/api/current")).text == "rebuilt backend"
        assert (data / "installs").read_text().splitlines() == ["installed", "installed"]
        assert patched.json()["last_built_at"] == original["last_built_at"]
        final = (await client.get(api_url)).json()
        assert final["status"] == "ready" and final["entrypoint"] == "index.html"
        assert final["last_built_at"] != original["last_built_at"]
    finally:
        (directory / "release-request").touch()
        if not held.done():
            held.cancel()
        await asyncio.gather(held, return_exceptions=True)
        await client.delete(api_url)


def test_a_backend_is_declared_by_an_executable_start_script(tmp_path):
    """Presence of `start.sh` IS the declaration — there is no manifest. A
    non-executable one reports as absent rather than being run, so a forgotten
    chmod fails as "no backend" instead of a confusing exec error."""
    from server.applications import has_backend

    d = tmp_path / "app"
    d.mkdir()
    assert has_backend(str(d)) is False

    _script(str(d), "start.sh", "#!/bin/sh\nsleep 1\n", executable=False)
    assert has_backend(str(d)) is False

    _script(str(d), "start.sh", "#!/bin/sh\nsleep 1\n")
    assert has_backend(str(d)) is True


def test_script_environment_excludes_the_servers_own(monkeypatch):
    """The server's environment holds the Octopus token, credentials and tunnel
    config. A backend has no business seeing any of it, and inheriting it
    wholesale is invisible until it isn't."""
    from server.app_backends import script_env

    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "super-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    env = script_env("a1", "/apps/demo", port=4100)

    assert "OCTOPUS_AUTH_TOKEN" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert env["APP_DATA_DIR"] == "/apps/demo.data"
    assert env["APP_RUNTIME_DIR"] == "/apps/demo.runtime"
    assert env["PORT"] == "4100"


def test_data_and_runtime_are_siblings_not_subdirectories(tmp_path):
    """The data directory must survive a rebuild rewriting the code directory,
    which a subdirectory of it would not."""
    from server.applications import data_dir_for, runtime_dir_for

    app = str(tmp_path / "demo")
    assert data_dir_for(app) == str(tmp_path / "demo.data")
    assert runtime_dir_for(app) == str(tmp_path / "demo.runtime")
    for d in (data_dir_for(app), runtime_dir_for(app)):
        assert not d.startswith(app + os.sep)


@pytest.mark.parametrize("first", ["observer", "lru", "idle"])
async def test_application_get_reports_crash_even_when_reclaimed_first(client, tmp_path, monkeypatch, first):
    from server import app_backends

    supervisor = app_backends.BackendSupervisor()
    monkeypatch.setattr(applications_mod, "backend_supervisor", supervisor)
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    if first != "observer":
        monkeypatch.setattr(supervisor, "_watch_exit", paused_observer)
    row = await _api_create(client, name="Crash status")
    app_id, directory = row["id"], Path(row["app_dir"])
    write_backend(directory, """
import os, socket, time
from pathlib import Path
Path('starts').open('a').write('once\\n')
listener = socket.socket()
listener.bind(('127.0.0.1', int(os.environ['PORT'])))
listener.listen()
while not Path('exit').exists(): time.sleep(.01)
print('last output before exit')
os._exit(23)
""")
    try:
        state = await supervisor.ensure_running(app_id, str(directory))
        process = state.process
        (directory / "exit").touch()
        assert await asyncio.wait_for(process.wait(), 3) == 23
        if first == "lru":
            other = await supervisor.ensure_running("other", str(application(tmp_path, "other")))
            assert other.state == app_backends.RUNNING
        elif first == "idle":
            monkeypatch.setattr(app_backends, "IDLE_TIMEOUT_S", 0)
            assert await supervisor.reap_idle() == 1
        async with asyncio.timeout(3):
            while True:
                result = await client.get(f"/api/applications/{app_id}")
                assert result.status_code == 200
                backend = result.json()["backend"]
                if backend["state"] != "running":
                    break
                await asyncio.sleep(.01)
        assert backend["state"] == "failed" and "exited 23" in backend["error"]
        assert any("last output before exit" in line for line in backend["log_tail"])
        assert (directory / "starts").read_text() == "once\n"
    finally:
        await supervisor.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("query_contract", ["baseline", "multiplicity", "credentials"])
async def test_a_real_backend_answers_through_the_proxy(client, query_contract):
    """The whole feature, end to end: an application ships `start.sh`, Octopus
    starts it, and `/apps/{id}/api/…` reaches it.

    The backend here is a real HTTP server in a real subprocess — a stub would
    prove the routing and none of the contract (port binding, foreground
    execution, readiness, teardown).
    """
    from server.app_backends import backend_supervisor

    app_row = await _api_create(client, name="With Backend")
    app_dir = app_row["app_dir"]
    Path(app_dir, "index.html").write_text("<html>ui</html>")
    _script(
        app_dir,
        "start.sh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "cat > \"$APP_RUNTIME_DIR/serve.py\" <<'EOF'\n"
        "import json, os\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        body = json.dumps({'path': self.path,\n"
        "                           'authorization': self.headers.get('authorization'),\n"
        "                           'cookie': self.headers.get('cookie'),\n"
        "                           'data_dir': os.environ['APP_DATA_DIR']}).encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('content-type', 'application/json')\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "    def log_message(self, *a):\n"
        "        pass\n"
        "HTTPServer(('127.0.0.1', int(os.environ['PORT'])), H).serve_forever()\n"
        "EOF\n"
        'exec python3 "$APP_RUNTIME_DIR/serve.py"\n',
    )
    os.makedirs(Path(app_dir + ".runtime"), exist_ok=True)

    try:
        resp = await client.get(
            f"/apps/{app_row['id']}/api/notes?limit=2", headers=client.headers
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        # The prefix is preserved, so a backend routes on the path it declared.
        assert payload["path"] == "/api/notes?limit=2"
        # And it ran with the data directory the contract promises.
        assert payload["data_dir"] == app_dir + ".data"

        if query_contract == "multiplicity":
            pairs = [
                ("tag", "alpha"), ("limit", "2"), ("tag", "beta"), ("empty", ""),
                ("text", "中文 + & ="), ("limit", "3"), ("token_hint", "visible"), ("Token", "ordinary-value"),
            ]
            # Build the actual incoming URL: httpx's params helper itself groups
            # repeated keys, hiding the interleaving this contract protects.
            echoed = await client.get(f"/apps/{app_row['id']}/api/notes?{urlencode(pairs)}", headers=client.headers)
            assert echoed.status_code == 200, echoed.text
            assert parse_qsl(urlsplit(echoed.json()["path"]).query, keep_blank_values=True) == pairs
        elif query_contract == "credentials":
            from server.applications import app_scope_token

            cases = [
                (client.headers, ["discarded-first", "discarded-last"]),
                ({"Authorization": ""}, ["discarded-first", client.headers["Authorization"].removeprefix("Bearer ")]),
                ({"Authorization": "", "Cookie": f"octopus_app_token={client.headers['Authorization'].removeprefix('Bearer ')}; private_cookie=private"}, [""]),
                ({"Authorization": "", "X-Octopus-App-Token": app_scope_token(app_row["id"])}, ["discarded-first", "discarded-last"]),
            ]
            for headers, tokens in cases:
                pairs = [("tag", "visible"), *[("token", token) for token in tokens], ("token_hint", "kept")]
                echoed = await client.get(f"/apps/{app_row['id']}/api/notes?{urlencode(pairs)}", headers=headers)
                assert echoed.status_code == 200, echoed.text
                observed = echoed.json()
                assert parse_qsl(urlsplit(observed["path"]).query, keep_blank_values=True) == [("tag", "visible"), ("token_hint", "kept")]
                assert observed["authorization"] is None and observed["cookie"] is None

        # Static files still come from the code directory, unproxied.
        page = await client.get(f"/apps/{app_row['id']}/index.html", headers=client.headers)
        assert page.status_code == 200
        assert "ui" in page.text

        # The row reports the backend as running, with its port.
        detail = (await client.get(
            f"/api/applications/{app_row['id']}", headers=client.headers
        )).json()
        assert detail["backend"]["state"] == "running"
        assert detail["backend"]["port"]
    finally:
        await backend_supervisor.stop_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_path", ["", "/mounted", "/挂 载"])
@pytest.mark.parametrize("omit_raw_path", [False, True])
async def test_proxy_preserves_raw_target_through_asgi_and_local_backend(client, root_path, omit_raw_path):
    from server.app_backends import backend_supervisor
    from tests.app_proxy import write_backend

    row = await _api_create(client, name="Raw Target")
    write_backend(Path(row["app_dir"]), """
import http.server, json, os
class Handler(http.server.BaseHTTPRequestHandler):
 def do_POST(self):
  body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
  data = json.dumps({'target': self.path, 'body': body.decode()}).encode()
  self.send_response(200)
  self.send_header('Content-Length', str(len(data)))
  self.end_headers()
  self.wfile.write(data)
 def log_message(self, *args): pass
http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), Handler).serve_forever()
""")
    async def entry(scope, receive, send):
        if omit_raw_path:
            scope.pop("raw_path", None)
        await app(scope, receive, send)

    transport = ASGITransport(app=entry, root_path=root_path)
    try:
        async with AsyncClient(transport=transport, base_url="http://test", headers=client.headers) as mounted:
            # Real servers may supply the mounted prefix in path/raw_path;
            # stripped reverse-proxy paths are also supported by Starlette.
            for mount in dict.fromkeys(["", quote(root_path)]):
                for raw in [
                    "plain", "a%20b", "%E4%B8%AD%E6%96%87", "%23", "%3F", "%25", "%252F", "nested/api/%23",
                    ".config/v1.2/.../file..", "save/", "/save", "a%252Eb/",
                ]:
                    response = await mounted.post(
                        f"{mount}/apps/{row['id']}/api/{raw}?tag=a&token=discard&x=1&tag=b",
                        content="正文 # ? %",
                    )
                    assert response.status_code == 200, response.text
                    assert response.json() == {"target": f"/api/{raw}?tag=a&x=1&tag=b", "body": "正文 # ? %"}
    finally:
        await backend_supervisor.stop_all()


@pytest.mark.parametrize("omit_raw_path", [False, True])
async def test_proxy_rejects_invalid_segments_before_backend_acquisition(client, omit_raw_path):
    from server.app_backends import backend_supervisor

    row = await _api_create(client, name="Invalid Target")
    prefix = f"/apps/{row['id']}/api/"

    async def entry(scope, receive, send):
        # Supply the original path before a client can remove dot segments.
        scope["path"] = prefix + unquote(suffix)
        if omit_raw_path:
            scope.pop("raw_path", None)
        else:
            scope["raw_path"] = (prefix + suffix).encode("ascii")
        await app(scope, receive, send)

    async with AsyncClient(transport=ASGITransport(app=entry), base_url="http://test", headers=client.headers) as proxy:
        for suffix in (
            "a/../b", "./", "a/%2e", "%2E%2e/file", "a%252F%252E.%252fb",
            "a\\b", "a%255cb", "%0A", "a%0Ab", "a%00", "a%257F", "%C2%85",
        ):
            response = await proxy.post("/target")
            assert response.status_code == 400, (suffix, response.text)
            assert backend_supervisor.get(row["id"]) is None
    assert not backend_supervisor.drain_blockers()


async def test_proxy_enforces_eight_pass_decode_limit_before_backend_acquisition(client, monkeypatch):
    from server.app_backends import backend_supervisor
    from tests.app_proxy import write_backend

    def encode_layers(value: str, layers: int) -> str:
        out = value
        for _ in range(layers):
            out = quote(out, safe="/")
        return out

    row = await _api_create(client, name="Decode Limit")
    write_backend(Path(row["app_dir"]), """
import http.server, json, os
class Handler(http.server.BaseHTTPRequestHandler):
 def do_GET(self):
  data = json.dumps({'target': self.path}).encode()
  self.send_response(200)
  self.send_header('Content-Length', str(len(data)))
  self.end_headers()
  self.wfile.write(data)
 def log_message(self, *args): pass
http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), Handler).serve_forever()
""")
    prefix = f"/apps/{row['id']}/api/"
    acquire_calls: list[str] = []
    real_acquire = backend_supervisor.acquire

    async def tracked_acquire(app_id, app_dir):
        acquire_calls.append(app_id)
        return await real_acquire(app_id, app_dir)

    monkeypatch.setattr(backend_supervisor, "acquire", tracked_acquire)

    async def send_raw(suffix: str):
        async def entry(scope, receive, send):
            scope["path"] = prefix + unquote(suffix)
            scope["raw_path"] = (prefix + suffix).encode("ascii")
            await app(scope, receive, send)

        async with AsyncClient(transport=ASGITransport(app=entry), base_url="http://test", headers=client.headers) as proxy:
            return await proxy.get("/target")

    try:
        eight_layers_bad = encode_layers("%2e%2e", 7)
        assert (await send_raw(eight_layers_bad)).status_code == 400
        nine_layers = encode_layers("a b", 9)
        assert (await send_raw(nine_layers)).status_code == 400
        deep_percent = encode_layers("a b", 150)
        assert (await send_raw(deep_percent)).status_code == 400
        assert acquire_calls == []

        eight_layers = encode_layers("a b", 8)
        ok = await send_raw(eight_layers)
        assert ok.status_code == 200, ok.text
        assert ok.json() == {"target": f"/api/{eight_layers}"}

        for legal in (
            "/".join(f"d{i}" for i in range(12)),
            "%E4%B8%AD%E6%96%87",
            "100%25",
        ):
            res = await send_raw(legal)
            assert res.status_code == 200, (legal, res.text)
            assert res.json() == {"target": f"/api/{legal}"}
    finally:
        await backend_supervisor.stop_all()


async def test_proxy_url_construction_failure_releases_backend_use_and_drain(client):
    from httpx import InvalidURL

    from server.app_backends import backend_supervisor
    from tests.app_proxy import write_backend

    row = await _api_create(client, name="Long Target")
    # Keep the real process and acquire/cleanup boundary, including idle reclaim.
    write_backend(Path(row["app_dir"]), "import http.server, os\nhttp.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), http.server.BaseHTTPRequestHandler).serve_forever()")

    async def long_target(scope, receive, send):
        scope["path"] = f"/apps/{row['id']}/api/" + "中" * 8000
        scope["raw_path"] = quote(scope["path"]).encode("ascii")
        await app(scope, receive, send)

    try:
        async with AsyncClient(transport=ASGITransport(app=long_target), base_url="http://test", headers=client.headers) as large:
            request = asyncio.create_task(large.get("/long"))
            with pytest.raises(InvalidURL):
                await request
        assert not backend_supervisor.drain_blockers()
        assert not backend_supervisor.get(row["id"])._uses
    finally:
        await backend_supervisor.stop_all()


async def test_proxy_rejects_raw_prefix_mismatch_before_backend_acquisition(client):
    from server.app_backends import backend_supervisor

    row = await _api_create(client, name="Mismatched Target")

    async def inconsistent(scope, receive, send):
        scope["raw_path"] = b"/apps/other/api/plain"
        await app(scope, receive, send)

    async with AsyncClient(transport=ASGITransport(app=inconsistent), base_url="http://test", headers=client.headers) as broken:
        response = await broken.get(f"/apps/{row['id']}/api/plain")
    assert response.status_code == 400
    assert backend_supervisor.get(row["id"]) is None
    assert not backend_supervisor.drain_blockers()


@pytest.mark.asyncio
async def test_proxy_is_404_when_the_app_has_no_backend(client):
    app_row = await _api_create(client, name="Static Only")
    app_dir = Path(app_row["app_dir"])
    (app_dir / "api" / "anything").mkdir(parents=True)
    (app_dir / "api" / "index.html").write_text("Static API alias")
    (app_dir / "api" / "anything" / "index.html").write_text("Static directory")
    app_url = f"/apps/{app_row['id']}"

    resp = await client.get(f"{app_url}/api/anything")
    assert resp.status_code == 404
    assert "no backend" in resp.text.lower()
    assert "location" not in resp.headers
    assert "no backend" in (await client.get(f"{app_url}/api/")).text.lower()
    alias = await client.get(f"{app_url}/api")
    assert alias.status_code == 200
    assert alias.text == "Static API alias"


async def test_static_directory_does_not_override_the_agent_client(client):
    row = await _api_create(client, name="Agent client routing")
    directory = Path(row["app_dir"], "agent", "client.js")
    directory.mkdir(parents=True)
    (directory / "index.html").write_text("Static directory")

    response = await client.get(f"/apps/{row['id']}/agent/client.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    assert "export function createAgentClient(" in response.text


async def test_static_directory_does_not_override_wiki_routes(client):
    row = await _api_create(client, name="Wiki routing")
    directory = Path(row["app_dir"], "wiki")
    (directory / "read").mkdir(parents=True)
    (directory / "index.html").write_text("Static Wiki alias")
    (directory / "read" / "index.html").write_text("Static directory")
    wiki_url = f"/apps/{row['id']}/wiki"

    for suffix in ("/", "/read"):
        response = await client.get(wiki_url + suffix)
        assert response.status_code == 404
        assert response.json()["detail"] == "No local wiki is registered for this account"
        assert "location" not in response.headers
    alias = await client.get(wiki_url, follow_redirects=True)
    assert alias.status_code == 200
    assert alias.text == "Static Wiki alias"
    assert not alias.history


@pytest.mark.asyncio
async def test_proxy_reports_a_broken_backend_rather_than_hanging(client):
    """A backend that exits immediately is a 503 naming the reason, not a 500
    and not a wait — "it doesn't work" with no output is the failure this
    feature exists to avoid."""
    from server.app_backends import backend_supervisor

    app_row = await _api_create(client, name="Broken Backend")
    _script(app_row["app_dir"], "start.sh", "#!/bin/sh\necho 'boom' >&2\nexit 7\n")
    try:
        resp = await client.get(f"/apps/{app_row['id']}/api/x", headers=client.headers)
        assert resp.status_code == 503
        assert "exited 7" in resp.text

        detail = (await client.get(
            f"/api/applications/{app_row['id']}", headers=client.headers
        )).json()
        assert detail["backend"]["state"] == "failed"
        assert any("boom" in line for line in detail["backend"]["log_tail"])
    finally:
        await backend_supervisor.stop_all()


@pytest.mark.asyncio
async def test_proxy_requires_auth(client):
    app_row = await _api_create(client, name="Guarded")
    _script(app_row["app_dir"], "start.sh", "#!/bin/sh\nsleep 5\n")
    resp = await client.get(f"/apps/{app_row['id']}/api/x", headers={"Authorization": ""})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_deleting_an_application_stops_its_backend(client):
    """A running server must not outlive its application. Nothing points at it
    afterwards, so neither the reaper nor shutdown could ever reach it — it
    would keep its port and hold files open under a deleted directory."""
    from server.app_backends import RUNNING, backend_supervisor

    app_row = await _api_create(client, name="Doomed Backend")
    _script(
        app_row["app_dir"],
        "start.sh",
        '#!/usr/bin/env bash\nexec python3 -m http.server "$PORT" --bind 127.0.0.1\n',
    )
    try:
        resp = await client.get(f"/apps/{app_row['id']}/api/x", headers=client.headers)
        assert resp.status_code in (200, 404)  # the stub server's own answer
        state = backend_supervisor.get(app_row["id"])
        assert state and state.state == RUNNING
        proc = state.process
        assert proc is not None and proc.returncode is None

        await client.delete(f"/api/applications/{app_row['id']}", headers=client.headers)

        await asyncio.sleep(0.3)
        assert proc.returncode is not None, "the backend process outlived its app"
    finally:
        await backend_supervisor.stop_all()


@pytest.mark.asyncio
async def test_deleting_an_application_removes_its_data_and_runtime(client):
    """The data and runtime directories are siblings, so removing the code
    directory leaves them behind unless we say otherwise."""
    app_row = await _api_create(client, name="Sibling Cleanup")
    app_dir = app_row["app_dir"]
    Path(app_dir, "index.html").write_text("<html></html>")
    os.makedirs(app_dir + ".data", exist_ok=True)
    os.makedirs(app_dir + ".runtime", exist_ok=True)
    Path(app_dir + ".data", "notes.json").write_text("[]")

    await client.delete(f"/api/applications/{app_row['id']}", headers=client.headers)

    assert not os.path.exists(app_dir)
    assert not os.path.exists(app_dir + ".data")
    assert not os.path.exists(app_dir + ".runtime")


def test_build_prompt_states_the_home_screen_icon_rules():
    """The four rules an agent gets wrong otherwise. Each one produces a
    silently broken icon rather than an error, which is why they're spelled out
    rather than left to "ship an icon"."""
    prompt = ApplicationManager.compose_build_prompt({
        "name": "X", "description": "d", "app_dir": "/tmp/x", "entrypoint": "index.html",
        "user_id": "owner", "id": "app",
    })
    assert "apple-touch-icon.png" in prompt
    assert "PNG" in prompt and "SVG" in prompt      # Safari ignores SVG here
    assert "opaque" in prompt                        # alpha composites to black
    assert "180x180" in prompt
    assert "full-bleed" in prompt                    # iOS applies its own mask
    # And the trap specific to us: apps live under /apps/<id>/, so an absolute
    # href resolves against Octopus instead of the app.
    assert "RELATIVE" in prompt


def test_apple_touch_icon_is_discovered_for_the_sidebar_too(tmp_path):
    """The same file doubles as the sidebar icon when an app ships nothing
    else — it's already in the candidate list, ahead of favicon.ico."""
    from server.applications import discover_icon_src

    d = tmp_path / "app"
    d.mkdir()
    (d / "index.html").write_text("<html></html>")
    (d / "apple-touch-icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (d / "favicon.ico").write_bytes(b"\x00")
    assert discover_icon_src(str(d), "index.html") == "apple-touch-icon.png"


# ---------------------------------------------------------------------------
# Sidebar pins (sidebar-pins.md)
# ---------------------------------------------------------------------------


def _pinned_ids(apps: list[dict]) -> list[str]:
    return [a["id"] for a in sorted(
        (a for a in apps if a["pinned"]), key=lambda a: a["pin_order"]
    )]


@pytest.mark.asyncio
async def test_new_applications_are_pinned_at_the_bottom(am, db, sent):
    first = await _create_app(am, db, name="First")
    second = await _create_app(am, db, name="Second")
    assert first["pinned"] and second["pinned"]
    assert _pinned_ids(await db.load_applications()) == [first["id"], second["id"]]


@pytest.mark.asyncio
async def test_unpin_and_repin_broadcast_and_append(am, db, mgr, sent, monkeypatch):
    a = await _create_app(am, db, name="A")
    b = await _create_app(am, db, name="B")
    events: list[dict] = []

    # `**_` so the double keeps matching `_broadcast`, which now takes the
    # frame's owner as a keyword (multi-tenancy.md §7). A stub that does not
    # accept what the real thing is called with is how the Telegram
    # Allow/Deny bug shipped green.
    async def capture(msg, **_):
        events.append(msg)

    monkeypatch.setattr(mgr, "_broadcast", capture)

    unpinned = await am.set_pinned(a["id"], False)
    assert unpinned["pinned"] is False
    # Still live — listed, servable — just not a shortcut.
    assert [x["id"] for x in await db.load_applications()] == [a["id"], b["id"]]
    assert events[-1]["type"] == "application_updated"
    assert events[-1]["application"]["pinned"] is False

    await am.set_pinned(a["id"], True)
    assert _pinned_ids(await db.load_applications()) == [b["id"], a["id"]]


@pytest.mark.asyncio
async def test_pinning_an_archived_application_is_refused(am, db, sent):
    a = await _create_app(am, db, name="Shelved")
    await am.set_archived(a["id"], True)
    with pytest.raises(ApplicationError, match="Restore"):
        await am.set_pinned(a["id"], True)


@pytest.mark.asyncio
async def test_restoring_an_application_pins_it(am, db, sent):
    a = await _create_app(am, db, name="Returning")
    await am.set_pinned(a["id"], False)
    await am.set_archived(a["id"], True)
    restored = await am.set_archived(a["id"], False)
    assert restored["pinned"] is True


@pytest.mark.asyncio
async def test_reorder_broadcasts_only_the_rows_that_moved(
    am, db, mgr, sent, monkeypatch
):
    a = await _create_app(am, db, name="A")
    b = await _create_app(am, db, name="B")
    c = await _create_app(am, db, name="C")
    events: list[dict] = []

    # `**_` so the double keeps matching `_broadcast`, which now takes the
    # frame's owner as a keyword (multi-tenancy.md §7). A stub that does not
    # accept what the real thing is called with is how the Telegram
    # Allow/Deny bug shipped green.
    async def capture(msg, **_):
        events.append(msg)

    monkeypatch.setattr(mgr, "_broadcast", capture)

    # [A, B, C] -> [A, C, B]: A keeps position 1, so only B and C travel.
    rows = await am.reorder_pins([a["id"], c["id"], b["id"]])
    assert _pinned_ids(rows) == [a["id"], c["id"], b["id"]]
    assert sorted(e["application_id"] for e in events) == sorted([b["id"], c["id"]])


@pytest.mark.asyncio
async def test_reorder_rejects_unpinned_unknown_and_repeated(am, db, sent):
    a = await _create_app(am, db, name="A")
    b = await _create_app(am, db, name="B")
    await am.set_pinned(b["id"], False)
    for ids in ([a["id"], b["id"]], [a["id"], "ghost"], [a["id"], a["id"]]):
        with pytest.raises(ApplicationError):
            await am.reorder_pins(ids)


@pytest.mark.asyncio
async def test_api_pin_unpin_and_order(client):
    one = await _api_create(client, name="One")
    two = await _api_create(client, name="Two")

    resp = await client.post(
        f"/api/applications/{one['id']}/unpin", headers=client.headers
    )
    assert resp.status_code == 200
    assert resp.json()["pinned"] is False
    # The response carries live backend state like every other read.
    assert resp.json()["backend"]["state"] == "absent"

    resp = await client.post(f"/api/applications/{one['id']}/pin", headers=client.headers)
    assert resp.json()["pinned"] is True

    resp = await client.put(
        "/api/applications/pin-order",
        json={"ids": [one["id"], two["id"]]},
        headers=client.headers,
    )
    assert resp.status_code == 200
    assert _pinned_ids(resp.json()) == [one["id"], two["id"]]

    resp = await client.put(
        "/api/applications/pin-order", json={"ids": ["ghost"]}, headers=client.headers
    )
    assert resp.status_code == 400
    assert (
        await client.post("/api/applications/ghost/pin", headers=client.headers)
    ).status_code == 404


async def test_api_reorders_only_the_current_accounts_live_pins(client, db):
    owner = (await db.get_system_agent())["user_id"]
    other, _ = await create_account(db, username="another-owner")
    for index, (app_id, user_id) in enumerate((
        ("a-first", owner), ("a-second", owner),
        ("b-first", other["id"]), ("b-second", other["id"]),
        ("a-unpinned", owner), ("a-archived", owner),
    ), start=1):
        timestamp = f"2026-01-{index:02d}"
        await db.save_application(app_id=app_id, name=app_id, app_dir=f"/tmp/{app_id}",
                                  created_at=timestamp, updated_at=timestamp, user_id=user_id)
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE applications SET pinned = 0 WHERE id = 'a-unpinned'")
        await tx.execute("UPDATE applications SET archived = 1 WHERE id = 'a-archived'")
        await tx.execute("CREATE TEMP TABLE pin_writes (id TEXT, before INTEGER, after INTEGER)")
        await tx.execute(
            "CREATE TEMP TRIGGER audit_pin_order AFTER UPDATE OF pin_order ON applications "
            "BEGIN INSERT INTO pin_writes VALUES (NEW.id, OLD.pin_order, NEW.pin_order); END"
        )

    reads = Counter()
    app_ids = {"a-first", "a-second", "a-unpinned", "a-archived", "b-first", "b-second"}
    writing = False

    def observe_transaction(sql):
        nonlocal writing
        if sql == "BEGIN IMMEDIATE":
            writing = True
        elif sql in {"COMMIT", "ROLLBACK"}:
            writing = False

    def observe_application_rows(cursor, row):
        if writing:
            for index, column in enumerate(cursor.description):
                if column[0] == "id" and row[index] in app_ids:
                    reads[row[index]] += 1
        return row

    previous_factory = db.conn.row_factory
    db.conn.row_factory = observe_application_rows
    await db.conn.set_trace_callback(observe_transaction)
    try:
        response = await client.put("/api/applications/pin-order", json={"ids": ["a-second", "a-first"]})
    finally:
        await db.conn.set_trace_callback(None)
        db.conn.row_factory = previous_factory

    assert response.status_code == 200, response.text
    rows = response.json()
    assert [row["id"] for row in rows] == ["a-first", "a-second", "a-unpinned"]
    assert _pinned_ids(rows) == ["a-second", "a-first"]
    assert rows[-1]["pinned"] is False
    assert [(row["id"], row["pin_order"]) for row in await db.load_applications(user_id=other["id"])] == [
        ("b-first", 3), ("b-second", 4),
    ]
    async with db.transaction(write=False) as tx:
        writes = await tx.fetch_all("SELECT id, before, after FROM pin_writes")
    # Each returned app is observed once more in the response snapshot.
    assert (reads, {app_id for app_id, _, _ in writes}) == (
        {"a-first": 2, "a-second": 2, "a-unpinned": 1}, {"a-first", "a-second"},
    ), writes
