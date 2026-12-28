"""Application writer evidence across a service restart."""

import asyncio
import errno
import json
import os
import signal
import sqlite3
from contextlib import closing

import pytest

from server.applications import ApplicationError, ApplicationManager
from server.bg_tasks import BgTaskManager
from server.conversation_handoff import unconfirmed_history_writers
from server.database import Database
from server.execution_identity import boot_identity
from server.service_scope import GitWriterScope
from server.session_manager import SessionManager
from server.sessions import ForkError
from server.sessions.client_submissions import require_retired_writers
from server.sessions.submission import ReturnRefused
from tests.accounts import create_account

NOW = "2026-12-28T01:00:00+00:00"


@pytest.fixture
async def project(tmp_path, stable_test_master_key, initialize_without_message_prewarm):
    db = Database(str(tmp_path / "test.db"))
    await initialize_without_message_prewarm(db)
    try:
        account, _ = await create_account(db, extra_roots=[tmp_path])
        code = tmp_path / "app"
        code.mkdir()
        (code / "index.html").write_text("hello")
        user_id = account["id"]
        for sid, origin, parent in (("builder", "application", None), ("child", "delegation", "builder")):
            await db.save_session(sid, sid, str(code), NOW, origin=origin, user_id=user_id,
                                  parent_session_id=parent)
        await db.save_application(app_id="project", user_id=user_id, name="project", app_dir=str(code),
                                  session_id="builder", created_at=NOW, updated_at=NOW)
        yield db, code, user_id
    finally:
        await db.close()


@pytest.mark.parametrize("sid", ["child", "conversation"])
async def test_background_writer_has_installation_handle(project, tmp_path, sid):
    db, code, user = project
    if sid == "conversation":
        code = tmp_path / "app.data"
        code.mkdir()
        await db.save_session(sid, sid, str(code), NOW, origin="app", user_id=user, app_id="project")
    manager = BgTaskManager()

    async def deliver(record):
        return ReturnRefused("source_withdrawn")

    async def broadcast(event):
        pass

    manager.bind(db=db, deliver_cb=deliver, broadcast_cb=broadcast)
    await manager.start()
    try:
        task = await manager.start_task(session_id=sid, working_dir=str(code),
                                        command="echo $$ > pid && exec sleep 30")
        async with asyncio.timeout(3):
            while not (code / "pid").exists():
                await asyncio.sleep(.01)
        [path] = (tmp_path / "test.db.runtime").rglob(f"{task.id}.json")
        handle = json.loads(path.read_text())
        assert handle["app_id"] == "project" and handle["kind"] == "bg"
        assert handle["pgid"] == int((code / "pid").read_text())
    finally:
        await manager.shutdown()
    assert not path.exists()


async def test_known_live_group_is_distinct_from_missing_exit_evidence(monkeypatch):
    from server.execution_identity import process_group_status

    proc = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
    boot = boot_identity()
    try:
        assert process_group_status(proc.pid, boot) == "live"
        assert process_group_status(proc.pid, "earlier-boot") == "exited"
        assert process_group_status(None, boot) == "unknown"

        def denied(group, sig):
            raise PermissionError(errno.EPERM, "Operation not permitted")

        with monkeypatch.context() as restricted:
            restricted.setattr(os, "killpg", denied)
            assert process_group_status(proc.pid, boot) == "live"
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
    assert process_group_status(proc.pid, boot) == "exited"


async def restart(db, *confirm, scope=None):
    sessions = SessionManager()
    apps = ApplicationManager()
    await apps.recover_startup(sessions, db, confirm=frozenset(confirm), git_writer_scope=scope)
    return apps, sessions


async def test_startup_refreshes_icons_once_without_changing_build_or_emoji(project):
    db, code, _ = project
    await db.update_application("project", status="ready", icon="💠", last_built_at=NOW)
    (code / "icon.svg").write_text("<svg/>")
    assert (await db.get_application("project"))["icon_src"] is None
    apps, _ = await restart(db, "project")
    apps.shutdown()
    row = await db.get_application("project")
    assert row["icon_src"] == "icon.svg" and row["icon"] == "💠"
    assert row["status"] == "ready" and row["last_built_at"] == NOW
    apps, _ = await restart(db)
    apps.shutdown()
    assert await db.get_application("project") == row


async def test_first_upgrade_cannot_infer_exit_from_ready_or_missing_script(project):
    db, code, user = project
    await db.update_application("project", status="ready")
    apps, sessions = await restart(db)
    try:
        row = await apps.get_application("project", user)
        assert row["status"] == "ready" and apps.presentation(row)["writer_exit_unconfirmed"]
        async with db.transaction(write=False) as tx:
            assert await unconfirmed_history_writers(tx, sessions, "child")
        with pytest.raises(ApplicationError, match="exit"):
            await apps.request_build("project", "change", user)
        with pytest.raises(ApplicationError, match="exit"):
            await apps.delete_application("project", user_id=user)
        assert (code / "index.html").is_file()
    finally:
        apps.shutdown()
    apps, _ = await restart(db, "project")
    apps.shutdown()
    apps, _ = await restart(db)
    try:
        assert not apps.presentation(await apps.get_application("project", user))["writer_exit_unconfirmed"]
    finally:
        apps.shutdown()


async def test_only_last_group_exit_reopens_project_and_damaged_handle_needs_proof(project, tmp_path, monkeypatch):
    db, code, user = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    other = tmp_path / "other"
    other.mkdir()
    await db.save_application(app_id="other", name="Other", app_dir=str(other), user_id=user,
                              created_at=NOW, updated_at=NOW, status="ready")
    directory = tmp_path / "app.runtime" / "writers"
    directory.mkdir(parents=True)
    procs = [await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True) for _ in range(2)]
    try:
        for i, proc in enumerate(procs):
            (directory / f"{i}.json").write_text(json.dumps(dict(
                app_id="project", kind="start", boot_id=boot_identity(), start_time=1, pgid=proc.pid)))
        procs[0].kill()
        await procs[0].wait()
        apps, _ = await restart(db)
        try:
            assert not (directory / "0.json").exists() and (directory / "1.json").is_file()
            assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
            untouched = await apps.get_application("other")
            assert not apps.presentation(untouched)["writer_exit_unconfirmed"] and untouched["status"] == "failed"
        finally:
            apps.shutdown()
        with pytest.raises(ValueError, match="live"):
            await restart(db, "project")
        with monkeypatch.context() as restricted:
            def denied(group, sig):
                raise PermissionError(errno.EPERM, "Operation not permitted")

            restricted.setattr(os, "killpg", denied)
            with pytest.raises(ValueError, match="live"):
                await restart(db, "project")
            assert (directory / "1.json").is_file()
    finally:
        for proc in procs:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    (directory / "corrupt.json").write_text("{")
    apps, _ = await restart(db)
    assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
    apps.shutdown()
    apps, _ = await restart(db, "project")
    apps.shutdown()
    assert not list(directory.iterdir())


async def test_rebound_builder_cannot_lose_delegated_writer_evidence(project):
    db, code, user = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    await db.retain_application_session_owner("builder")
    await db.update_session_field("builder", archived=True)
    await db.save_session("new", "new", str(code), NOW, origin="application", user_id=user, app_id="project")
    await db.update_application("project", session_id="new", status="ready")
    proc = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
    try:
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state,"
                "execution_generation,execution_boot,process_group,dismissed) "
                "VALUES ('child','c','hash','request','unknown','original',?,?,1)", (boot_identity(), proc.pid))
        apps, sessions = await restart(db)
        assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
        with pytest.raises(ForkError, match="exit"):
            await sessions.delete_session("builder", archived_user_id=user)
        assert await db.get_session_binding("builder")
        with pytest.raises(ApplicationError, match="exit"):
            await apps.request_build("project", "change", user)
        apps.shutdown()
        with pytest.raises(ValueError, match="live"):
            await restart(db, "project")
    finally:
        proc.kill()
        await proc.wait()
    apps, sessions = await restart(db)
    assert not apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
    assert await sessions.delete_session("builder", archived_user_id=user)
    apps.shutdown()


async def test_confirmation_retires_only_original_execution_and_rechecks_entry(project):
    db, code, user = project
    payload = {"operation": {"kind": "message", "content": "build", "attachment_ids": []}, "source": "human"}
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,receipt,payload,"
            "execution_state,execution_owner,execution_generation,execution_boot,delivery_state) "
            "VALUES ('builder','c','hash','request',?,?,'running','request','old',?,'confirmed')",
            (json.dumps({"accepted": True}), json.dumps(payload), boot_identity()))
    apps, _ = await restart(db)
    assert (await apps.get_application("project"))["status"] == "building"
    apps.shutdown()
    for i in range(3):
        apps, sessions = await restart(db, *(["project"] if i == 0 else []))
        try:
            await require_retired_writers(sessions, "builder")
            async with db.transaction(write=False) as tx:
                assert not await unconfirmed_history_writers(tx, sessions, "builder")
            row = await apps.get_application("project", user, include_latest_build=True)
            assert row["status"] == ("failed" if i == 1 else "ready")
            assert row["latest_build"]["state"] == "unconfirmed" and not row["last_built_at"]
        finally:
            apps.shutdown()
        if i == 0:
            (code / "index.html").unlink()
        else:
            (code / "index.html").write_text("restored")


async def test_delete_unloaded_builder_rechecks_exit_before_cascading_the_input(project):
    db, _, user = project
    await db.update_session_field("builder", archived=True)
    mgr = SessionManager()
    await mgr.initialize(db)
    apps = ApplicationManager()
    apps.bind(mgr, db)
    proc = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
    try:
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state,"
                "execution_generation,execution_boot,process_group) "
                "VALUES ('builder','c','hash','request','unknown','original',?,?)", (boot_identity(), proc.pid))
        with pytest.raises(ForkError, match="exit"):
            await mgr.delete_session("builder", archived_user_id=user)
        assert (await apps.get_application("project"))["session_id"] == "builder"
    finally:
        proc.kill()
        await proc.wait()
    try:
        assert await mgr.delete_session("builder", archived_user_id=user)
        row = await apps.get_application("project")
        assert row["session_id"] is None and row["status"] == "ready"
    finally:
        apps.shutdown()


async def test_managed_proof_must_cover_actual_invocation_and_git_is_independent(project, tmp_path, monkeypatch):
    db, code, user = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    directory = tmp_path / "app.runtime" / "writers"
    directory.mkdir(parents=True)
    for installation in ("same", "different"):
        (directory / f"{installation}.json").write_text(json.dumps(dict(
            app_id="project", kind="install", boot_id=boot_identity(), start_time=1, pgid=4567,
            scope=dict(installation=installation, invocation="old"))))

    def denied(group, sig):
        raise OSError(errno.EIO, "group probe unavailable")

    with monkeypatch.context() as restricted:
        restricted.setattr(os, "killpg", denied)
        apps, _ = await restart(db, scope=GitWriterScope("same", "current"))
        assert not (directory / "same.json").exists()
        assert (directory / "different.json").exists()
        assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
        apps.shutdown()
    await db.save_session("rewind", "rewind", str(code), NOW, origin="fork", app_id="project", user_id=user)
    await db.update_session_field("rewind", fork_status="reverting", fork_metadata="{}")
    with pytest.raises(ValueError, match="Git"):
        await restart(db, "project")


@pytest.mark.parametrize("record,other_request", [("retired.tmp", False), ("retired.json", False), ("retired.tmp", True)])
async def test_managed_exit_survives_inaccessible_receipt_until_recovery_and_export(
    project, tmp_path, record, other_request,
):
    from server.app_writers import writer_directory
    from server.db.portability import require_retired_application_writers

    db, code, user = project
    apps, sessions = await restart(db, "project", scope=GitWriterScope("service", "original"))
    apps.shutdown()
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state,"
            "execution_generation,execution_boot,execution_owner) "
            "VALUES ('builder','c','h','r','unknown',?,?,'r')", (sessions._dispatch_generation, boot_identity()))
    broken = writer_directory(db.installation_runtime, "project", str(code)) / record
    broken.unlink(missing_ok=True)
    broken.mkdir()
    invocations = ("successor", "retry") if record == "retired.json" else ("successor",)
    for invocation in invocations:
        apps, _ = await restart(db, scope=GitWriterScope("service", invocation))
        try:
            assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
        finally:
            apps.shutdown()
    broken.rmdir()
    with closing(sqlite3.connect(tmp_path / "test.db")) as source:
        with pytest.raises(ValueError, match="project.*exit"):
            require_retired_application_writers(source, user, db.installation_runtime)
    if record == "retired.json":
        apps, _ = await restart(db, scope=GitWriterScope("different", "unrelated"))
        try:
            assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
        finally:
            apps.shutdown()
    if other_request:
        # A different request in that same generation cannot inherit a deferred proof.
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state,"
                "execution_generation,execution_boot,execution_owner) "
                "VALUES ('builder','other','h','other','unknown',?,?,'other')",
                (sessions._dispatch_generation, boot_identity()))
    apps, sessions = await restart(db, scope=GitWriterScope("service", "repaired"))
    try:
        if other_request:
            assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
            return
        assert not apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
        await require_retired_writers(sessions, "builder")
    finally:
        apps.shutdown()
    with closing(sqlite3.connect(tmp_path / "test.db")) as source:
        require_retired_application_writers(source, user, db.installation_runtime)


@pytest.mark.parametrize("reboot", [False, True])
async def test_retirement_survives_marker_replacement_and_group_reuse(project, tmp_path, monkeypatch, reboot):
    from server import app_writers

    db, _, _ = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state,"
            "execution_generation,execution_boot,process_group,execution_owner) "
            "VALUES ('builder','c','h','r','unknown','old',?,?,'r')",
            (None, None) if reboot else (boot_identity(), 4321))
    if reboot:
        apps, _ = await restart(db)
        apps.shutdown()
        [path] = (tmp_path / "test.db.runtime").rglob("blocked.json")
        path.write_text(json.dumps({**json.loads(path.read_text()), "boot_id": "00000000-0000-0000-0000-000000000001"}))
        save = app_writers.save_writer_record

        def crash_after_replace(target, record):
            save(target, record)
            if target == path:
                # File errors are isolated to the App. Interrupt startup itself.
                raise asyncio.CancelledError("startup interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(app_writers, "save_writer_record", crash_after_replace)
            with pytest.raises(asyncio.CancelledError, match="startup interrupted"):
                await restart(db)
    else:
        def exited(group, sig):
            raise ProcessLookupError

        monkeypatch.setattr(os, "killpg", exited)
        apps, _ = await restart(db)
        apps.shutdown()
        monkeypatch.setattr(os, "killpg", lambda group, sig: None)
    apps, sessions = await restart(db)
    try:
        assert not apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
        await require_retired_writers(sessions, "builder")
    finally:
        apps.shutdown()


async def test_live_conversation_writer_protects_app_data_and_builder(project, tmp_path):
    from server.sessions.runtime_types import PreviousWriterUnconfirmed

    db, _, user = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    data = tmp_path / "app.data"
    data.mkdir()
    (data / "state").write_text("keep")
    await db.save_session("chat", "chat", str(data), NOW, origin="app", user_id=user, app_id="project")
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state,"
            "execution_generation,execution_boot,process_group) VALUES ('chat','c','h','r','unknown','old',?,?)",
            (boot_identity(), os.getpgrp()))
    apps, sessions = await restart(db)
    try:
        with pytest.raises(PreviousWriterUnconfirmed, match="exit"):
            await require_retired_writers(sessions, "builder")
        with pytest.raises(ApplicationError, match="exit"):
            await apps.delete_application("project", user_id=user)
        assert (data / "state").read_text() == "keep"
        assert await db.get_submission_for_request("chat", "r")
    finally:
        apps.shutdown()


async def test_deleting_parent_keeps_child_that_starts_after_preflight(project, monkeypatch):
    db, _, user = project
    await db.update_session_field("builder", archived=True)
    apps, sessions = await restart(db, "project")
    deleting, release = asyncio.Event(), asyncio.Event()
    commit = db.delete_session_and_unbind_applications

    async def paused(*args, **kwargs):
        deleting.set()
        await release.wait()
        return await commit(*args, **kwargs)

    monkeypatch.setattr(db, "delete_session_and_unbind_applications", paused)
    deletion = asyncio.create_task(sessions.delete_session("builder", archived_user_id=user))
    try:
        await asyncio.wait_for(deleting.wait(), 2)
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state,"
                "execution_generation,execution_boot,process_group) VALUES ('child','c','h','r','running','old',?,?)",
                (boot_identity(), os.getpgrp()))
    finally:
        release.set()
        assert await deletion
        apps.shutdown()
    apps, _ = await restart(db)
    try:
        assert await db.writer_app_id("child") == "project"
        with pytest.raises(ApplicationError, match="exit"):
            await apps.delete_application("project", user_id=user)
    finally:
        apps.shutdown()


async def test_entry_correction_while_blocked_waits_for_exit_before_recheck(project):
    db, code, user = project
    (code / "fixed.html").write_text("usable")
    await db.update_application("project", status="failed", error="missing")
    apps, _ = await restart(db)
    try:
        before = await apps.get_application("project", user, include_latest_build=True)
        updated = await apps.update_application("project", user, entrypoint="fixed.html")
        assert updated["entrypoint"] == "fixed.html"
        assert updated["latest_build"] == before["latest_build"]
        assert updated["status"] == "failed" and apps.presentation(updated)["writer_exit_unconfirmed"]
        with pytest.raises(ApplicationError, match="exit"):
            await apps.request_build("project", "change", user)
        with pytest.raises(ApplicationError, match="exit"):
            await apps.update_application("project", user, name="different")
    finally:
        apps.shutdown()
    apps, _ = await restart(db, "project")
    try:
        assert (await apps.get_application("project", user))["status"] == "ready"
    finally:
        apps.shutdown()


@pytest.mark.parametrize("record", ["blocked.json", "retired.json", "blocked.tmp", "retired.tmp"])
async def test_first_upgrade_preserves_legacy_hold_until_evidence_can_be_read_and_saved(project, record):
    from server.app_writers import writer_directory

    db, code, _ = project
    path = writer_directory(db.installation_runtime, "project", str(code)) / record
    path.mkdir(parents=True)
    apps, _ = await restart(db)
    apps.shutdown()
    with pytest.raises(ValueError, match="inaccessible"):
        await restart(db, "project")
    path.rmdir()
    apps, _ = await restart(db)
    try:
        assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
    finally:
        apps.shutdown()
    apps, _ = await restart(db, "project")
    apps.shutdown()
    apps, _ = await restart(db)
    try:
        assert not apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
    finally:
        apps.shutdown()


async def test_unreadable_handle_directory_isolated_to_affected_app(project, tmp_path):
    db, _, user = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    await db.save_application(app_id="other", name="Other", app_dir=str(tmp_path / "other"), user_id=user,
                              created_at=NOW, updated_at=NOW, status="ready")
    path = tmp_path / "app.runtime" / "writers"
    path.parent.mkdir(exist_ok=True)
    path.write_text("existing file")
    apps, _ = await restart(db)
    try:
        assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
        with pytest.raises(ApplicationError, match="exit"):
            await apps.delete_application("project", user_id=user)
        assert (await apps.update_application("other", user, name="usable"))["name"] == "usable"
        assert path.read_text() == "existing file"
    finally:
        apps.shutdown()
    path.rename(path.with_name("saved"))
    apps, _ = await restart(db, "project")
    apps.shutdown()


@pytest.mark.parametrize("manual", [True, False])
async def test_failed_handle_cleanup_retries_without_renewing_consent(project, tmp_path, monkeypatch, manual):
    from pathlib import Path

    db, _, user = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    await db.save_application(app_id="other", name="Other", app_dir=str(tmp_path / "other"), user_id=user,
                              created_at=NOW, updated_at=NOW, status="ready")
    directory = tmp_path / "app.runtime" / "writers"
    directory.mkdir(parents=True)
    handle = directory / "old.json"
    handle.write_text("{")
    apps, _ = await restart(db)
    apps.shutdown()
    if not manual:
        [marker] = (tmp_path / "test.db.runtime").rglob("blocked.json")
        marker.write_text(json.dumps({**json.loads(marker.read_text()), "boot_id": "00000000-0000-0000-0000-000000000001"}))
    unlink = Path.unlink

    def deny(path, **kwargs):
        if path == handle:
            raise PermissionError("read only")
        return unlink(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny)
        apps, _ = await restart(db, *(["project"] if manual else []))
        try:
            assert handle.exists()
            assert (await apps.update_application("other", user, name="usable"))["name"] == "usable"
        finally:
            apps.shutdown()
    apps, _ = await restart(db)
    try:
        assert not handle.exists()
        assert not apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
    finally:
        apps.shutdown()
    handle.write_text("{")
    apps, _ = await restart(db)
    try:
        assert apps.presentation(await apps.get_application("project"))["writer_exit_unconfirmed"]
    finally:
        apps.shutdown()
