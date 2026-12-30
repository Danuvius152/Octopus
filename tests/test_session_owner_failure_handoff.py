"""Failed writers hand original resources and lifecycle results to Manager."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from server import fork_git
from server.config import settings
from server.database import Database
from server.harness import get_harness
from server.mcp_identity import McpScope, register_run, revoke_run
from server.sessions import SessionManager
from server.sessions.owner import SessionOwnerUnavailable
from tests.accounts import create_account
from tests.session_fork_support import installation as installation
from tests.session_held_process import held_rewind as held_rewind
from tests.session_runtime import fail_destination_owner


async def test_drain_timeout_preserves_failed_cleanup_and_peers_but_retires_mcp_and_git(installation, monkeypatch):
    manager, session_id, _, directory = installation
    session = manager.get_session(session_id)
    other = await manager.create_session(session.agent_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_notice(event):
        if event.get("type") == "delivery_notice" and event.get("session_id") == session_id:
            entered.set()
            await release.wait()

    manager.on_broadcast("hold-drain", hold_notice)
    await manager.retain_result_notice(session_id, "original", "Keep this notice")
    await asyncio.wait_for(entered.wait(), 2)
    owner = await fail_destination_owner(manager, session, monkeypatch)
    await owner.state_cleanup
    cleanup = owner.cleanup
    peer = asyncio.create_task(release.wait(), name="pending-peer")
    manager._own_task(peer)
    register_run("drain-lease", other.id, other.user_id, None)
    scope = McpScope(other.id, user_id=other.user_id, run_lease_id="drain-lease")
    call = manager.register_mcp_question_call(scope, {})

    async def runner():
        call.started = True
        try:
            await asyncio.Future()
        finally:
            await call.finish("cancelled")

    call.task = asyncio.create_task(runner())
    subprocess.run(["git", "init", "-q"], cwd=directory, check=True)
    git = asyncio.create_task(fork_git.run_git(str(directory), "-c", "alias.hold=!touch started && exec sleep 10", "hold"))
    try:
        async with asyncio.timeout(2):
            while not (directory / "started").exists():
                await asyncio.sleep(.005)
        with pytest.raises(TimeoutError) as stopped:
            await asyncio.wait_for(manager.drain_turns(timeout=.3), 1)
        assert session_id in str(stopped.value) and "pending-peer" in str(stopped.value)
        assert not cleanup.done() and not peer.done()
        assert call.task.cancelled() and call.consumed.is_set()
        assert git.done() and git.result().returncode != 0 and not fork_git.git_executions_pending()
        cancelled = asyncio.create_task(manager.drain_turns())
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not cleanup.done() and not peer.done()
        release.set()
        await manager.drain_turns(timeout=2)
        assert owner.cleanup is cleanup and cleanup.done() and peer.result()
        assert not manager.drain_blockers()
    finally:
        release.set()
        revoke_run("drain-lease")
        call.cancel()
        await fork_git.drain_git_executions()
        await asyncio.gather(peer, git, call.task, return_exceptions=True)


async def test_drain_uses_remaining_service_budget_for_original_git_exit(installation, monkeypatch):
    manager, _, _, directory = installation
    subprocess.run(["git", "init", "-q"], cwd=directory, check=True)
    retiring, release = asyncio.Event(), asyncio.Event()
    retire = fork_git._retire_git_process

    async def delay_exit_proof(process, stopping):
        result = await retire(process, stopping)
        retiring.set()
        await release.wait()
        return result

    monkeypatch.setattr(fork_git, "_retire_git_process", delay_exit_proof)
    monkeypatch.setattr(fork_git, "_RETIRE_TIMEOUT", .02)
    git = asyncio.create_task(fork_git.run_git(str(directory), "status", "--short"))
    try:
        await asyncio.wait_for(retiring.wait(), 2)
        draining = asyncio.create_task(manager.drain_turns(timeout=1))
        done, _ = await asyncio.wait({draining}, timeout=.1)
        release.set()
        await draining
        assert not done and not fork_git.git_executions_pending()
    finally:
        release.set()
        await git


async def test_drain_joins_late_git_and_reuses_the_pending_shutdown_command(installation, monkeypatch):
    manager, session_id, _, directory = installation
    subprocess.run(["git", "init", "-q"], cwd=directory, check=True)
    entered, release = asyncio.Event(), asyncio.Event()
    read = manager.db.has_delivery_notice

    async def hold_read(*args):
        result = await read(*args)
        entered.set()
        await release.wait()
        return result

    async def late_git():
        await entered.wait()
        while not manager._admission_closed:
            await asyncio.sleep(0)
        # Already admitted work reaches Git after the first drain snapshot.
        await asyncio.sleep(.05)
        return await fork_git.run_git(str(directory), "-c", "alias.hold=!exec sleep 10", "hold")

    monkeypatch.setattr(manager.db, "has_delivery_notice", hold_read)
    notice = asyncio.create_task(manager.retain_result_notice(session_id, "late", "Accepted before shutdown"))
    await asyncio.wait_for(entered.wait(), 2)
    peer = asyncio.create_task(late_git(), name="late-git-producer")
    manager._own_task(peer)
    try:
        with pytest.raises(TimeoutError, match=session_id):
            await manager.drain_turns(timeout=.35)
        assert peer.done() and peer.result().returncode != 0
        release.set()
        assert await notice
        await manager.drain_turns()
        revision = manager.dispatch_snapshot(session_id)["revision"]
        await manager.drain_turns()
        assert manager.dispatch_snapshot(session_id)["revision"] == revision
    finally:
        release.set()
        await fork_git.drain_git_executions()
        await asyncio.gather(notice, peer, return_exceptions=True)


@pytest.mark.parametrize("held_rewind", [.2], indirect=True)
async def test_drain_joins_original_process_when_owner_dies_with_shutdown_queued(held_rewind, monkeypatch):
    env = held_rewind
    manager, session = env.manager, env.parent
    owner = manager._session_owners[id(session)]
    other = await manager.create_session(session.agent_id)
    question = await manager.create_pending_question(other.id, [{"question": "Still pending"}])
    assert question is not None
    entered, release = asyncio.Event(), asyncio.Event()
    read = env.database.has_delivery_notice

    async def fail_read(*args):
        await read(*args)
        entered.set()
        await release.wait()
        raise RuntimeError("Owner failed with shutdown queued")

    monkeypatch.setattr(env.database, "has_delivery_notice", fail_read)
    failing = asyncio.create_task(manager.retain_result_notice(session.id, "fail-on-drain", "Never saved"))
    await asyncio.wait_for(entered.wait(), 2)
    draining = asyncio.create_task(manager.drain_turns(timeout=3))
    try:
        async with asyncio.timeout(1):
            while manager.has_pending_question(other.id, question):
                await asyncio.sleep(.005)
        release.set()
        with pytest.raises(SessionOwnerUnavailable):
            await failing
        assert await draining == 0
        assert owner.failed and owner.cleanup.done() and owner.cleanup.exception() is None
        assert env.processes[0].returncode == 0 and env.retirement_path.exists()
        assert len(env.processes) == 1 and not manager.drain_blockers()
    finally:
        release.set()
        await asyncio.gather(failing, draining, return_exceptions=True)


@pytest.mark.parametrize("held_rewind", [.4], indirect=True)
@pytest.mark.parametrize("during_close", [False, True])
async def test_delete_joins_original_failed_owner_before_removing_its_row(held_rewind, monkeypatch, during_close):
    env = held_rewind
    owner = env.manager._session_owners[id(env.parent)]
    entered, release, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read, call = env.database.has_delivery_notice, owner.call_runtime

    async def fail_original_read(*args):
        await read(*args)
        entered.set()
        await release.wait()
        raise RuntimeError("Original owner failed during deletion")

    async def observe_close(command):
        closing.set()
        return await call(command)

    monkeypatch.setattr(env.database, "has_delivery_notice", fail_original_read)
    monkeypatch.setattr(owner, "call_runtime", observe_close)
    failing = asyncio.create_task(env.manager.retain_result_notice(env.parent.id, "fail-for-delete", "No notice"))
    deleting = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if during_close:
            deleting = asyncio.create_task(env.manager.delete_session(env.parent.id))
            await asyncio.wait_for(closing.wait(), 2)
        release.set()
        with pytest.raises(SessionOwnerUnavailable):
            await failing
        if deleting is None:
            deleting = asyncio.create_task(env.manager.delete_session(env.parent.id))
        done, _ = await asyncio.wait({deleting}, timeout=.05)
        assert not done, "Deleting a row must wait for the original resource, even after Owner failure"
        assert await env.database.get_session_binding(env.parent.id) is not None
        assert env.processes[0].returncode is None
        assert await asyncio.wait_for(deleting, 3)
        assert env.processes[0].returncode == 0 and not Path(f"/proc/{env.identity['pid']}").exists()
        assert all(task.done() for task in env.readers | env.stdout)
        assert await env.database.get_session_binding(env.parent.id) is None
        await owner.join_failed_cleanup()
        assert owner.failed and not env.manager.session_owner_failed(env.parent.id)
        assert len(env.processes) == 1
        assert env.source.read_text() == "Keep the original workspace bytes.\n"
    finally:
        release.set()
        await asyncio.gather(failing, *([deleting] if deleting else []), return_exceptions=True)


@pytest.mark.parametrize("held_rewind", [.3], indirect=True)
@pytest.mark.parametrize("consumer", ["application", "agent"])
async def test_original_close_handoff_reaches_application_delete_and_agent_archive(held_rewind, monkeypatch, consumer):
    from server.agent_manager import AgentManager
    from server.applications import ApplicationManager

    env = held_rewind
    owner = env.manager._session_owners[id(env.parent)]
    apps = ApplicationManager()
    apps.bind(env.manager, env.database)
    agent = await AgentManager(env.database).create_agent(name="Retiring agent", backend="codex", user_id=env.parent.user_id)
    env.parent.agent_id = agent["id"]
    await env.database.update_session_field(env.parent.id, agent_id=agent["id"])
    if consumer == "application":
        await env.database.save_application(app_id="retiring-app", name="Original app", app_dir=str(env.source.parent),
            user_id=env.parent.user_id, agent_id=agent["id"], session_id=env.parent.id, created_at="now", updated_at="now")
    entered, release, closing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read, call = env.database.has_delivery_notice, owner.call_runtime

    async def fail_original_read(*args):
        await read(*args)
        entered.set()
        await release.wait()
        raise RuntimeError("Original application/agent writer failed")
    async def observe_close(command):
        closing.set()
        return await call(command)
    monkeypatch.setattr(env.database, "has_delivery_notice", fail_original_read)
    monkeypatch.setattr(owner, "call_runtime", observe_close)
    failing = asyncio.create_task(env.manager.retain_result_notice(env.parent.id, "fail-consumer", "No notice"))
    retiring = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        retiring = asyncio.create_task(apps.delete_application("retiring-app", keep_files=True, user_id=env.parent.user_id)
            if consumer == "application" else env.manager.archive_agent(agent["id"]))
        await asyncio.wait_for(closing.wait(), 2)
        release.set()
        with pytest.raises(SessionOwnerUnavailable):
            await failing
        assert env.processes[0].returncode is None
        await asyncio.wait_for(retiring, 3)
        assert env.processes[0].returncode == 0 and len(env.processes) == 1
        assert env.manager._session_owners[id(env.parent)] is owner
        assert env.source.read_text() == "Keep the original workspace bytes.\n"
        if consumer == "application":
            assert await env.database.get_application("retiring-app") is None
        else:
            assert (await env.database.get_agent(agent["id"]))["archived"]
            assert env.manager.get_session(env.parent.id) is None
    finally:
        release.set()
        await asyncio.gather(failing, *([retiring] if retiring else []), return_exceptions=True)
        apps.shutdown()


@pytest.mark.parametrize("held_rewind", [.25], indirect=True)
async def test_failed_owner_delete_inside_publication_does_not_wait_for_its_own_subscriber(held_rewind, monkeypatch):

    env = held_rewind
    entered, allow_delete, deleted, finish_publication = (asyncio.Event() for _ in range(4))
    async def subscriber(event):
        if event.get("type") == "delivery_notice":
            entered.set()
            await allow_delete.wait()
            assert await env.manager.delete_session(env.parent.id)
            deleted.set()
            await finish_publication.wait()
    env.manager.on_broadcast("delete-from-subscriber", subscriber)
    try:
        await env.manager.retain_result_notice(env.parent.id, "original-publication", "Original material")
        await asyncio.wait_for(entered.wait(), 2)
        owner = await fail_destination_owner(env.manager, env.parent, monkeypatch)
        allow_delete.set()
        await asyncio.wait_for(deleted.wait(), 3)
        assert env.processes[0].returncode == 0
        assert not owner.cleanup.done(), "External publication still belongs to its original subscriber"
        assert env.manager.session_owner_failed(env.parent.id)
        assert await env.database.get_session_binding(env.parent.id) is None
    finally:
        allow_delete.set()
        finish_publication.set()
    await asyncio.wait_for(owner.join_failed_cleanup(), 2)
    assert not env.manager.session_owner_failed(env.parent.id)


async def test_failed_writer_evidence_survives_archive_until_permanent_deletion(installation, monkeypatch):
    manager, sid, _, _ = installation
    session = manager.get_session(sid)
    owner = await fail_destination_owner(manager, session, monkeypatch)
    await owner.join_failed_cleanup()
    await manager.archive_session(sid, replace=False)
    assert manager.session_owner_failed(sid)
    assert await manager.delete_session(sid, archived_user_id=session.user_id)
    assert not manager.session_owner_failed(sid)


@pytest.mark.parametrize("reservation", ["fork", "archive"])
async def test_failed_owner_deletion_keeps_existing_lifecycle_reservations(tmp_path, monkeypatch, reservation):
    from server.sessions.base import ForkError
    from server.sessions.owner import RetainResultNotice
    from server.sessions.owner_runtime import (
        CloseExecution,
        ReleaseArchive,
        ReserveFork,
    )

    database = Database(str(tmp_path / "reservation.sqlite3"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    session = await manager.create_session((await database.get_system_agent())["id"])
    owner = manager._session_owner(session)
    claim = object()
    try:
        await owner.call_runtime(ReserveFork(True) if reservation == "fork" else CloseExecution("archived", claim))
        read = database.has_delivery_notice
        async def fail_original_read(*args):
            await read(*args)
            raise RuntimeError("Original reserved writer failed")
        with monkeypatch.context() as patch:
            patch.setattr(database, "has_delivery_notice", fail_original_read)
            with pytest.raises(SessionOwnerUnavailable):
                await owner.call(RetainResultNotice("fail-reserved-owner", "No notice"))
        with pytest.raises(ForkError, match="fork or archive"):
            await manager.delete_session(session.id)
        assert await database.get_session_binding(session.id) is not None
        assert session._forking if reservation == "fork" else session._archive_reservation is claim
        await manager._release_session_reservation(owner, ReserveFork(False) if reservation == "fork" else ReleaseArchive(claim))
        assert await manager.delete_session(session.id)
    finally:
        await database.close()


@pytest.mark.parametrize("failure", ["missing", "failed", "timeout"])
async def test_delete_keeps_session_when_original_cleanup_cannot_confirm_retirement(tmp_path, monkeypatch, failure):
    from server.sessions import lifecycle

    database = Database(str(tmp_path / "unconfirmed.sqlite3"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    session = await manager.create_session((await database.get_system_agent())["id"])
    owner = await fail_destination_owner(manager, session, monkeypatch)
    await owner.cleanup
    original = owner.resource_cleanup
    replacement = None
    async def unconfirmed():
        if failure == "failed":
            raise RuntimeError("Original resource exit could not be confirmed")
        await asyncio.Future()
    if failure != "missing":
        replacement = asyncio.create_task(unconfirmed())
    owner.resource_cleanup = replacement
    monkeypatch.setattr(lifecycle, "_BACKEND_RETIRE_TIMEOUT", .03)
    try:
        with pytest.raises((RuntimeError, TimeoutError)):
            await manager.delete_session(session.id)
        assert "failed owner cleanup" in owner.drain_blockers()
        assert manager.get_session(session.id) is session
        assert await database.get_session_binding(session.id) is not None
        assert manager._session_owners[id(session)] is owner
        if failure == "timeout":
            assert not replacement.done(), "A timeout of the deletion waiter must not cancel original cleanup"
    finally:
        if replacement is not None:
            replacement.cancel()
            await asyncio.gather(replacement, return_exceptions=True)
        owner.resource_cleanup = original
        await database.close()


@pytest.mark.parametrize("held_rewind", [1.0], indirect=True)
@pytest.mark.parametrize("fail_during_close", [False, True], ids=["failed-before-close", "failed-during-close"])
async def test_work_cancellation_joins_the_failed_writers_original_process(
    held_rewind, monkeypatch, fail_during_close,
):
    env = held_rewind
    read = env.database.has_delivery_notice
    read_entered, release_failure = asyncio.Event(), asyncio.Event()

    async def fail_after_original_read(session_id, delivery_id):
        await read(session_id, delivery_id)
        read_entered.set()
        await release_failure.wait()
        raise RuntimeError("Original writer failed before its held process retired")

    monkeypatch.setattr(env.database, "has_delivery_notice", fail_after_original_read)
    failing = asyncio.create_task(env.manager.retain_result_notice(env.parent.id, "fail-work-owner", "Unconfirmed"))
    closing = finishing = None
    try:
        await asyncio.wait_for(read_entered.wait(), 2)
        if fail_during_close:
            closing = asyncio.create_task(env.manager.close_work(f"original-work-{env.parent.id}"))
            done, _ = await asyncio.wait({closing}, timeout=.05)
            assert not done, "The original writer must still own its suspended read"
        release_failure.set()
        with pytest.raises(SessionOwnerUnavailable):
            await asyncio.wait_for(failing, 2)
        assert env.processes[0].returncode is None
        assert Path(f"/proc/{env.identity['pid']}").exists()
        original = (await asyncio.wait_for(closing, 2) if closing is not None
                    else await env.manager.close_work(f"original-work-{env.parent.id}"))
        finishing = asyncio.create_task(env.manager.finish_work_cancellation([original]))
        done, _ = await asyncio.wait({finishing}, timeout=.1)
        assert not done, "Work cancellation returned while its failed writer's original PID was live"
        assert env.processes[0].returncode is None
        await asyncio.wait_for(finishing, 3)
        assert env.processes[0].returncode == 0
        assert not Path(f"/proc/{env.identity['pid']}").exists()
        assert all(task.done() for task in env.readers | env.stdout)
        assert len(env.processes) == 1
        terminal = await env.database.get_committed_terminal(env.parent.id, env.receipt.request_id)
        assert terminal["status"] == "success"
    finally:
        release_failure.set()
        await asyncio.gather(failing, *([closing] if closing is not None else []), return_exceptions=True)
        if finishing is not None:
            await asyncio.gather(finishing, return_exceptions=True)


@pytest.mark.parametrize("full_copy", [False, True], ids=["rewind", "duplicate"])
async def test_parent_writer_failure_during_preparation_preserves_the_ready_child(
    installation, monkeypatch, full_copy,
):
    manager, parent_id, client, directory = installation
    entered, release = asyncio.Event(), asyncio.Event()
    target = get_harness("codex") if full_copy else manager.db
    preparation = "prepare_fork_copy" if full_copy else "create_fork_session"
    prepare = getattr(target, preparation)
    read = manager.db.has_delivery_notice
    captured = []

    async def hold_original_preparation(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        captured.extend(row["id"] for row in await manager.db.load_incomplete_forks())
        entered.set()
        await release.wait()
        return result

    async def fail_after_original_read(session_id, delivery_id):
        result = await read(session_id, delivery_id)
        if session_id == parent_id and delivery_id == "fail-parent-owner":
            raise RuntimeError("Original parent writer failed while its prepared fork was owned")
        return result

    monkeypatch.setattr(target, preparation, hold_original_preparation)
    creating = asyncio.create_task(
        manager.duplicate_session(parent_id) if full_copy else manager.fork_session(parent_id, 0)
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert len(captured) == 1
        monkeypatch.setattr(manager.db, "has_delivery_notice", fail_after_original_read)
        with pytest.raises(SessionOwnerUnavailable):
            await manager.retain_result_notice(parent_id, "fail-parent-owner", "Unconfirmed")
        release.set()
        child = await asyncio.wait_for(creating, 3)
        assert child.id == captured[0] and child.fork_status == "ready"
        detail = await client.get(f"/api/sessions/{child.id}")
        assert detail.status_code == 200 and detail.json()["forked_from_session_id"] == parent_id
        parent = await client.get(f"/api/sessions/{parent_id}")
        assert parent.status_code == 200
        assert [row["content"] for row in parent.json()["messages"]] == ["Original request."]
        assert (directory / "original.txt").read_text() == "Source bytes remain unchanged.\n"
        if full_copy:
            assert (Path(child.working_dir) / "original.txt").read_text() == "Source bytes remain unchanged.\n"
        assert await manager.retain_result_notice(child.id, "child-still-available", "Ready child remains usable")
    finally:
        release.set()
        await asyncio.gather(creating, return_exceptions=True)


async def test_refused_auto_archive_drains_original_publication_before_first_close(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "failed-auto-archive.sqlite3"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], origin="schedule")
    entered, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()
    update = database.update_session_field
    original_tasks = set()
    closing = None
    refusal = ValueError("Original automatic archive was refused before its effect")

    async def hold_original_notice(event):
        if event.get("session_id") == session.id and event.get("type") == "delivery_notice":
            entered.set()
            await release.wait()

    async def receive_original_notice(event):
        if event.get("session_id") == session.id and event.get("type") == "delivery_notice":
            received.set()

    async def refuse_before_archive_effect(session_id, **fields):
        if session_id == session.id and fields.get("archived"):
            row = await database.get_session_binding(session_id)
            assert row is not None
            raise refusal
        await update(session_id, **fields)

    manager.on_broadcast("hold-auto-archive-prefix", hold_original_notice)
    manager.on_broadcast("receive-auto-archive-prefix", receive_original_notice)
    try:
        assert await manager.retain_result_notice(session.id, "kept-auto-archive-material", "Original committed material")
        await asyncio.wait_for(entered.wait(), 2)
        original_tasks = {
            task for task in asyncio.all_tasks()
            if task.get_name() in {f"session-owner-{session.id}", "session-publication"}
        }
        assert len(original_tasks) == 2
        monkeypatch.setattr(database, "update_session_field", refuse_before_archive_effect)
        with pytest.raises(ValueError, match="refused before its effect") as caught:
            await asyncio.wait_for(manager.auto_archive_scheduled_session(session.id), 3)
        assert caught.value is refusal
        owner_task = next(task for task in original_tasks if task.get_name() != "session-publication")
        await asyncio.wait_for(asyncio.gather(owner_task, return_exceptions=True), 2)
        assert owner_task.exception() is refusal and manager.session_owner_failed(session.id)
        with pytest.raises(SessionOwnerUnavailable):
            await manager.retain_result_notice(session.id, "refused", "Never admitted")
        assert manager.drain_blockers()
        closing = asyncio.create_task(manager.close_session_owners())
        done, _ = await asyncio.wait({closing}, timeout=.1)
        assert not done, "The automatic archive error escaped before its original publisher drained"
        assert not received.is_set()
        release.set()
        await asyncio.wait_for(closing, 2)
        assert received.is_set()
        assert all(task.done() for task in original_tasks)
        assert not manager.drain_blockers()
        assert owner_task.exception() is refusal and manager.session_owner_failed(session.id)
        assert [row["content"] for row in await database.load_messages(session.id)] == ["Original committed material"]
        row = await database.get_session_binding(session.id)
        assert row is not None and not row["archived"]
        await database.close()
        assert database._conn is None
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        if database._conn is not None:
            await database.conn.close()


async def test_committed_archive_notice_failure_does_not_replay_or_fail_removed_owner(installation, monkeypatch):
    manager, parent_id, _, _ = installation
    session = await manager.create_session(manager.get_session(parent_id).agent_id, origin="schedule")
    entered, release = asyncio.Event(), asyncio.Event()
    refused = ValueError("Original required notice failed")
    writes, notices = [], []
    update = manager.db.update_session_field

    async def observe(session_id, **fields):
        if session_id == session.id and "archived" in fields:
            writes.append(fields["archived"])
        return await update(session_id, **fields)

    async def refuse_notice(event):
        if event.get("old_session_id") == session.id:
            notices.append(event["type"])
            entered.set()
            await release.wait()
            raise refused

    monkeypatch.setattr(manager.db, "update_session_field", observe)
    manager.on_broadcast("archive-notice", refuse_notice, required=True)
    archiving = asyncio.create_task(manager.auto_archive_scheduled_session(session.id))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert manager.get_session(session.id) is None
        assert (await manager.db.get_session_binding(session.id))["archived"]
        assert manager.drain_blockers()
        with pytest.raises(TimeoutError):
            await manager.drain_turns(timeout=.05)
        release.set()
        with pytest.raises(ValueError) as caught:
            await archiving
        assert caught.value is refused
        await manager.drain_turns()
        await manager.db.close()
        assert not manager.session_owner_failed(session.id)
        assert writes == [True] and notices == ["session_archived"]
    finally:
        release.set()
        await asyncio.gather(archiving, return_exceptions=True)


async def test_archive_refusal_cannot_discard_input_retained_during_reservation(installation, monkeypatch):
    manager, parent_id, _, _ = installation
    session = await manager.create_session(manager.get_session(parent_id).agent_id, origin="schedule")
    update = manager.db.update_session_field
    entered, release = asyncio.Event(), asyncio.Event()

    async def refuse(session_id, **fields):
        if session_id == session.id and fields.get("archived"):
            entered.set()
            await release.wait()
            raise ValueError("Refused before SQL")
        return await update(session_id, **fields)

    monkeypatch.setattr(manager.db, "update_session_field", refuse)
    archiving = asyncio.create_task(manager.auto_archive_scheduled_session(session.id))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await manager.interrupt(session.id)
        receipt = await manager.start_message(session.id, "Retained return", source="bg")
        assert receipt.accepted
        release.set()
        with pytest.raises(ValueError, match="Refused before SQL"):
            await archiving
        owner = manager._session_owners[id(session)]
        await asyncio.wait({owner.task})
        await owner.cleanup
        assert "retained input" in owner.drain_blockers()
        with pytest.raises(RuntimeError, match="retained input"):
            await manager.drain_turns()
        with pytest.raises(RuntimeError, match="Database teardown remains unconfirmed"):
            await manager.db.close()
        assert manager.dispatch_snapshot(session.id)["items"][0]["request_id"] == receipt.request_id
    finally:
        release.set()
        await asyncio.gather(archiving, return_exceptions=True)
        monkeypatch.setattr(manager.db, "update_session_field", update)
        await manager.archive_session(session.id, replace=False)


@pytest.mark.parametrize("fault", ["lost-ack", "late", "compensation"])
async def test_drain_blocks_unconfirmed_archive_after_shutdown_started(tmp_path, monkeypatch, fault):
    database = Database(str(tmp_path / "unknown-archive.sqlite3"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    session = await manager.create_session((await database.get_system_agent())["id"], origin="schedule")
    update = database.update_session_field
    written, release = asyncio.Event(), asyncio.Event()
    late = fault == "late"
    failure = ValueError("Compensation refused" if fault == "compensation" else "Missing archive acknowledgement")
    writes = []

    async def lose_result(session_id, **fields):
        if session_id == session.id and "archived" in fields:
            writes.append(fields["archived"])
            if not fields["archived"]:
                raise failure
        await update(session_id, **fields)
        if session_id == session.id and fields.get("archived"):
            written.set()
            await release.wait()
            if fault != "compensation":
                raise failure

    monkeypatch.setattr(database, "update_session_field", lose_result)

    async def retire():
        if late:
            while not manager._admission_closed:
                await asyncio.sleep(0)
            await asyncio.sleep(.05)
        return await manager.auto_archive_scheduled_session(session.id)

    archiving = asyncio.create_task(retire())
    manager._own_task(archiving)
    draining = asyncio.create_task(manager.drain_turns()) if late else None
    try:
        await asyncio.wait_for(written.wait(), 2)
        if draining is None:
            draining = asyncio.create_task(manager.drain_turns())
            async with asyncio.timeout(1):
                while not session._dispatch_paused:
                    await asyncio.sleep(.005)
        release.set()
        with pytest.raises(ValueError) as caught:
            await archiving
        assert caught.value is failure
        with pytest.raises(ValueError) as blocked:
            await draining
        assert blocked.value is failure
        assert manager.drain_blockers()
        with pytest.raises(RuntimeError, match="Database teardown remains unconfirmed"):
            await database.close()
        assert writes == ([True, False] if fault == "compensation" else [True])
        assert (await database.get_session_binding(session.id))["archived"]
    finally:
        release.set()
        await asyncio.gather(archiving, *([draining] if draining else []), return_exceptions=True)
        if database._conn is not None:
            await database.conn.close()


@pytest.mark.parametrize("peer_blocked", [False, True], ids=["settled", "peer-timeout"])
async def test_database_close_preserves_shutdown_and_archive_errors_for_one_owner(tmp_path, monkeypatch, peer_blocked):
    database = Database(str(tmp_path / "shutdown-and-archive.db"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    session = await manager.create_session((await database.get_system_agent())["id"], origin="schedule")
    question = await manager.create_pending_question(session.id, [{"question": "Pending at shutdown"}])
    assert question is not None
    archive_entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    shutdown_error = OSError("Failed to save question closure")
    archive_error = ValueError("Archive refused during shutdown")
    append, update = database.append_message, database.update_session_field

    async def fail_closure(*args, **fields):
        if fields.get("type") == "question_closed" and fields.get("tool_use_id") == question:
            closing.set()
            raise shutdown_error
        return await append(*args, **fields)

    async def refuse_archive(session_id, **fields):
        if session_id == session.id and fields.get("archived"):
            archive_entered.set()
            await closing.wait()
            raise archive_error
        return await update(session_id, **fields)

    monkeypatch.setattr(database, "append_message", fail_closure)
    monkeypatch.setattr(database, "update_session_field", refuse_archive)
    archiving = asyncio.create_task(manager.auto_archive_scheduled_session(session.id))
    peer = asyncio.create_task(release.wait(), name="waiting-peer")
    manager._own_task(peer)
    if not peer_blocked:
        release.set()
    try:
        await asyncio.wait_for(archive_entered.wait(), 2)
        with pytest.raises(RuntimeError, match="teardown remains unconfirmed") as blocked:
            await database.close(timeout=.5)
        with pytest.raises(ValueError) as refused:
            await asyncio.wait_for(archiving, 2)
        assert refused.value is archive_error
        assert not (await database.get_session_binding(session.id))["archived"]
        cause = blocked.value.__cause__
        if peer_blocked:
            assert isinstance(cause, TimeoutError) and "waiting-peer" in str(cause)
            assert not peer.done()
            cause = cause.__cause__
        assert isinstance(cause, ExceptionGroup)
        assert session.id in str(cause)
        assert set(cause.exceptions) == {shutdown_error, archive_error}
    finally:
        closing.set()
        release.set()
        await asyncio.gather(archiving, peer, return_exceptions=True)
        if database._conn is not None:
            await database.conn.close()


async def test_archive_release_hands_off_when_the_original_deadline_writer_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", .2)
    database = Database(str(tmp_path / "archive-release-death.sqlite3"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], origin="schedule")
    question_published = asyncio.Event()
    deadline_entered, deadline_release, domain_refused = asyncio.Event(), asyncio.Event(), asyncio.Event()
    append, update = database.append_message, database.update_session_field
    archiving = None
    original_error = ValueError("Original archive refusal survives its writer's death")
    faulted = False

    async def question_observer(event):
        if event.get("session_id") == session.id and event.get("type") == "question_request":
            question_published.set()

    async def fail_deadline_after_real_read(*args, **fields):
        if fields.get("session_id") == session.id and fields.get("type") == "question_answer":
            row = await database.get_session_binding(session.id)
            assert row is not None
            deadline_entered.set()
            await deadline_release.wait()
            raise RuntimeError("Original deadline writer failed before writing its answer")
        return await append(*args, **fields)

    async def refuse_archive_after_the_deadline_started(session_id, **fields):
        nonlocal faulted
        if session_id == session.id and fields.get("archived") and not faulted:
            row = await database.get_session_binding(session_id)
            assert row is not None and not row["archived"]
            await asyncio.wait_for(deadline_entered.wait(), 2)
            faulted = True
            domain_refused.set()
            raise original_error
        return await update(session_id, **fields)

    manager.on_broadcast("observe-original-deadline-question", question_observer)
    try:
        assert await manager.retain_result_notice(session.id, "original-before-release", "Original committed material")
        question_id = await manager.create_pending_question(session.id, [{"question": "Original timed question"}])
        assert question_id is not None
        await asyncio.wait_for(question_published.wait(), 2)
        original_history = await database.load_messages(session.id)
        monkeypatch.setattr(database, "append_message", fail_deadline_after_real_read)
        monkeypatch.setattr(database, "update_session_field", refuse_archive_after_the_deadline_started)
        archiving = asyncio.create_task(manager.auto_archive_scheduled_session(session.id))
        await asyncio.wait_for(domain_refused.wait(), 3)
        assert not archiving.done(), "Archive release must still await the original live writer"
        deadline_release.set()
        with pytest.raises(ValueError, match="Original archive refusal") as failure:
            await asyncio.wait_for(archiving, 3)
        assert failure.value is original_error
        assert await database.load_messages(session.id) == original_history
        with pytest.raises(SessionOwnerUnavailable):
            await manager.retain_result_notice(session.id, "failed-admission-stays-closed", "Never admitted")
        with pytest.raises(ValueError) as blocked:
            await manager.drain_turns()
        assert blocked.value is original_error
        assert manager.drain_blockers()
        assert await manager.archive_session(session.id, replace=False) is None
        assert manager.get_session(session.id) is None
        detail = await manager.load_archived_session_detail(session.id)
        assert detail is not None
        assert [message.content for message in detail.messages] == [row["content"] for row in original_history]
    finally:
        deadline_release.set()
        if archiving is not None:
            await asyncio.gather(archiving, return_exceptions=True)
        owner = manager._session_owners.get(id(session))
        if owner is not None:
            await asyncio.wait_for(owner.publisher.close(), 2)
            await asyncio.gather(
                owner.task, *([owner.cleanup] if owner.cleanup is not None else []),
                return_exceptions=True,
            )
        await database.conn.close()
