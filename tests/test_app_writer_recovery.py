"""Application writer evidence across a service restart."""

import asyncio
import errno
import json
import os
import signal
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest

from server.app_writers import WriterHandle
from server.applications import ApplicationError, ApplicationManager
from server.bg_tasks import BgTaskError, BgTaskManager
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


@asynccontextmanager
async def background_manager(db):
    manager = BgTaskManager()

    async def deliver(record):
        return ReturnRefused("source_withdrawn")

    async def broadcast(event):
        pass

    manager.bind(db=db, deliver_cb=deliver, broadcast_cb=broadcast)
    await manager.start()
    try:
        yield manager
    finally:
        await manager.shutdown()


@pytest.mark.parametrize("sid", ["child", "conversation"])
async def test_background_writer_has_installation_handle(project, tmp_path, sid):
    db, code, user = project
    if sid == "conversation":
        code = tmp_path / "app.data"
        code.mkdir()
        await db.save_session(sid, sid, str(code), NOW, origin="app", user_id=user, app_id="project")
    async with background_manager(db) as manager:
        task = await manager.start_task(session_id=sid, working_dir=str(code),
                                        command="echo $$ > pid && exec sleep 30")
        async with asyncio.timeout(3):
            while not (code / "pid").exists():
                await asyncio.sleep(.01)
        [path] = (tmp_path / "test.db.runtime").rglob(f"{task.id}.json")
        handle = json.loads(path.read_text())
        assert handle["app_id"] == "project" and handle["kind"] == "bg"
        assert handle["pgid"] == int((code / "pid").read_text())
    assert not path.exists()


async def test_aborted_background_start_preserves_existing_handle(project, tmp_path, monkeypatch):
    db, code, _ = project
    link = os.link
    originals = []

    def collide(source, target, **kwargs):
        if Path(target).parent.name == "bg":
            Path(target).write_text("previous writer")
            originals.append(Path(target).stat())
        return link(source, target, **kwargs)

    monkeypatch.setattr(os, "link", collide)
    async with background_manager(db) as manager:
        with pytest.raises(BgTaskError, match="failed to spawn"):
            await manager.start_task(session_id="child", working_dir=str(code), command="touch ran")
    assert not (code / "ran").exists()
    [path] = (tmp_path / "test.db.runtime").rglob("bg/*")
    assert os.path.samestat(originals[0], path.stat())
    assert path.read_text() == "previous writer"
    row = await db.get_bg_task(path.stem)
    assert row["status"] == "failed" and row["stop_reason"] == "startup_failed"


@pytest.mark.parametrize("replaced", [False, True])
async def test_cancelled_background_start_retires_only_its_returned_writer(project, tmp_path, monkeypatch, replaced):
    db, code, _ = project
    write = os.write
    released = []

    def cancel_at_release(fd, data):
        count = write(fd, data)
        if data == b"1":
            [path] = (tmp_path / "test.db.runtime").rglob("bg/*.json")
            released.append((path, json.loads(path.read_text())["pgid"]))
            if replaced:
                replacement = path.with_suffix(".new")
                replacement.write_text("another writer")
                replacement.replace(path)
            starting.cancel()
        return count

    async with background_manager(db) as manager:
        monkeypatch.setattr(os, "write", cancel_at_release)
        starting = asyncio.create_task(manager.start_task(
            session_id="child", working_dir=str(code), command="exec sleep 30",
        ))
        with pytest.raises(asyncio.CancelledError):
            await starting
    [(path, pid)] = released
    assert not Path(f"/proc/{pid}").exists()
    assert (await db.get_bg_task(path.stem))["status"] in {"failed", "interrupted"}
    if replaced:
        assert path.read_text() == "another writer"
    else:
        assert not path.exists()


@pytest.mark.parametrize("reuse_pid", [False, True])
async def test_second_launch_cannot_retire_the_first_process_handle(tmp_path, monkeypatch, reuse_pid):
    handle = WriterHandle.backend(str(tmp_path), "project", "start", None)
    proc = await handle.spawn("/bin/true") if reuse_pid else await handle.spawn("/bin/sleep", "30")
    try:
        if reuse_pid:
            await proc.wait()
            spawn = asyncio.create_subprocess_exec

            async def reused_number(*args, **kwargs):
                launcher = await spawn(*args, **kwargs)
                launcher.pid = proc.pid
                return launcher

            monkeypatch.setattr(asyncio, "create_subprocess_exec", reused_number)
        with pytest.raises(FileExistsError):
            await handle.spawn("/bin/true")
        assert json.loads(handle.path.read_text())["pgid"] == proc.pid
        assert (proc.returncode is not None) == reuse_pid
    finally:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        handle.retired()
    assert not handle.path.exists()


@pytest.mark.parametrize("collision", [False, True])
async def test_failed_temporary_unlink_retries_after_launcher_exit(tmp_path, monkeypatch, collision):
    handle = WriterHandle.backend(str(tmp_path), "project", "install", None)
    handle.directory.mkdir()
    if collision:
        handle.path.write_text("previous writer")
    unlink = os.unlink
    attempts = []

    def unavailable(name, *args, **kwargs):
        path = Path(name)
        if path.parent == handle.directory and path != handle.path:
            pid = json.loads(path.read_text())["pgid"]
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError("temporary name busy")
            assert not Path(f"/proc/{pid}").exists()
        return unlink(name, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unavailable)
    with pytest.raises(PermissionError, match="temporary name busy"):
        await handle.spawn("/bin/touch", str(tmp_path / "ran"))
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert not (tmp_path / "ran").exists()
    assert list(handle.directory.iterdir()) == ([handle.path] if collision else [])
    if collision:
        assert handle.path.read_text() == "previous writer"


async def test_missing_boot_identity_cannot_release_a_writer(tmp_path, monkeypatch):
    handle = WriterHandle.backend(str(tmp_path), "project", "start", None)
    effect = tmp_path / "ran"
    read = Path.read_text

    def unavailable(path, *args, **kwargs):
        if path == Path("/proc/sys/kernel/random/boot_id"):
            raise PermissionError("boot ID unavailable")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unavailable)
    with pytest.raises(OSError, match="identity"):
        proc = await handle.spawn("/bin/touch", str(effect))
        await proc.wait()
    assert not effect.exists() and not handle.path.exists()


@pytest.mark.parametrize("kind", ["start", "bg"])
async def test_writer_gate_failure_reaps_before_removing_published_handle(project, monkeypatch, kind):
    from server.app_backends import BackendSupervisor

    db, code, _ = project
    link, write, unlink = os.link, os.write, Path.unlink
    published = []

    def publish(source, target, **kwargs):
        if Path(target).parent.name in {"writers", "bg"}:
            assert Path(source).parent == Path(target).parent and not Path(target).exists()
            published.append((Path(target), json.loads(Path(source).read_text())))
        return link(source, target, **kwargs)

    def fail_gate(fd, data):
        if data == b"1":
            [(path, record)] = published
            assert list(path.parent.iterdir()) == [path]
            assert json.loads(path.read_text()) == record and record["kind"] == kind
            raise BrokenPipeError("gate closed")
        return write(fd, data)

    def remove(path, **kwargs):
        if published and path == published[0][0]:
            assert not Path(f"/proc/{published[0][1]['pgid']}").exists()
        return unlink(path, **kwargs)

    monkeypatch.setattr(os, "link", publish)
    monkeypatch.setattr(os, "write", fail_gate)
    monkeypatch.setattr(Path, "unlink", remove)
    if kind == "bg":
        async with background_manager(db) as manager:
            with pytest.raises(BgTaskError, match="gate closed"):
                await manager.start_task(session_id="child", working_dir=str(code), command="touch ran")
            assert (await db.get_bg_task(published[0][0].stem))["status"] == "failed"
    else:
        script = code / "start.sh"
        script.write_text("#!/bin/sh\ntouch ran\n")
        script.chmod(0o700)
        supervisor = BackendSupervisor()
        try:
            state = await supervisor.ensure_running("project", str(code))
            assert "gate closed" in state.error
            assert not supervisor.drain_blockers()
        finally:
            await supervisor.shutdown()
    assert not (code / "ran").exists() and not list(published[0][0].parent.iterdir())


async def test_cancelling_failed_launch_joins_original_wait_before_cleanup(tmp_path, monkeypatch):
    handle = WriterHandle.backend(str(tmp_path), "project", "install", None)
    waiting, release = asyncio.Event(), asyncio.Event()
    wait, write = asyncio.subprocess.Process.wait, os.write

    def fail_gate(fd, data):
        if data == b"1":
            raise BrokenPipeError("gate closed")
        return write(fd, data)

    async def held_wait(proc):
        waiting.set()
        await release.wait()
        return await wait(proc)

    monkeypatch.setattr(os, "write", fail_gate)
    monkeypatch.setattr(asyncio.subprocess.Process, "wait", held_wait)
    launch = asyncio.create_task(handle.spawn("/bin/touch", str(tmp_path / "ran")))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        pid = json.loads(handle.path.read_text())["pgid"]
        launch.cancel()
        await asyncio.sleep(0)
        assert handle.path.exists() and not launch.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await launch
    assert not Path(f"/proc/{pid}").exists()
    assert not handle.path.exists() and not (tmp_path / "ran").exists()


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


async def test_damaged_handles_never_probe_an_unrelated_group(project, tmp_path, monkeypatch):
    db, _, _ = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    directory = tmp_path / "app.runtime" / "writers"
    directory.mkdir(parents=True)
    group = os.getpgrp()
    record = dict(app_id="project", kind="start", boot_id=boot_identity(), start_time=1, pgid=group)
    damaged = [
        '{"pgid": ' + str(group),
        json.dumps({"pgid": group}),
        *(json.dumps({**record, **change}) for change in (
            {"app_id": "other"}, {"kind": "bg"}, {"boot_id": "broken"}, {"start_time": True},
            {"start_time": float("inf")}, {"pgid": 2**64}, {"scope": {"installation": "service"}},
        )),
    ]
    for i, data in enumerate(damaged):
        (directory / f"{i}.json").write_text(data)
    signals = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    apps, _ = await restart(db)
    try:
        assert signals == []
        assert db.blocked_app_writers == {"project"}
        assert len(list(directory.iterdir())) == len(damaged)
    finally:
        apps.shutdown()
    apps, _ = await restart(db, "project")
    apps.shutdown()
    assert signals == [] and not list(directory.iterdir())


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
    async with db.transaction() as tx:
        await tx.execute("INSERT INTO sessions(id,name,working_dir,created_at,origin,app_id,user_id,"
                         "forked_from_session_id,fork_after_seq,fork_status,app_role) "
                         "VALUES('rewind','rewind',?,?,'fork','project',?,'parent',-1,'reverting','code')",
                         (str(code), NOW, user))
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


@pytest.mark.parametrize("case", ["original", "replacement", "name_only"])
async def test_reboot_evidence_belongs_to_the_observed_handle(project, tmp_path, monkeypatch, case):
    from server.db.portability import require_retired_application_writers

    db, _, user = project
    apps, _ = await restart(db, "project")
    apps.shutdown()
    directory = tmp_path / "app.runtime" / "writers"
    directory.mkdir(parents=True)
    path = directory / "writer.json"
    path.write_text(json.dumps({"pgid": os.getpgrp()}))
    signals = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    apps, _ = await restart(db)
    apps.shutdown()
    [marker] = (tmp_path / "test.db.runtime").rglob("blocked.json")
    previous = json.loads(marker.read_text())
    if case == "name_only":
        previous = dict(app_id="project", unconfirmed=["backend:writer"])
    previous["boot_id"] = "00000000-0000-0000-0000-000000000001"
    marker.write_text(json.dumps(previous))
    if case == "replacement":
        replacement = directory / "new"
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
    with closing(sqlite3.connect(tmp_path / "test.db")) as source:
        if case == "original":
            require_retired_application_writers(source, user, db.installation_runtime)
        else:
            with pytest.raises(ValueError, match="project.*exit"):
                require_retired_application_writers(source, user, db.installation_runtime)
    assert path.exists() and json.loads(marker.read_text()) == previous
    apps, _ = await restart(db)
    apps.shutdown()
    assert signals == []
    assert path.exists() == ("project" in db.blocked_app_writers) == (case != "original")


@pytest.mark.parametrize("manual", [True, False])
async def test_failed_handle_cleanup_retries_without_renewing_consent(project, tmp_path, monkeypatch, manual):
    from server.db.portability import require_retired_application_writers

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
    [receipt] = (tmp_path / "test.db.runtime").rglob("retired.json")
    marker = receipt.with_name("blocked.json")
    marker.write_text(json.dumps(dict(app_id="project", boot_id=boot_identity(), unconfirmed=[])))
    before = receipt.read_bytes(), marker.read_bytes()
    # A failure in the second directory must also prevent removal of an
    # already scanned backend handle.
    bg = receipt.parent / "bg"
    bg.mkdir(exist_ok=True)
    # chmod on the handle itself would change its ctime and invalidate the receipt.
    inaccessible, operation = (handle, "read_text") if manual else (bg, "iterdir")
    access = getattr(Path, operation)

    def unavailable(path, *args, **kwargs):
        if path == inaccessible:
            raise PermissionError("temporarily inaccessible")
        return access(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, operation, unavailable)
        with closing(sqlite3.connect(tmp_path / "test.db")) as source:
            with pytest.raises(ValueError, match="project.*exit"):
                require_retired_application_writers(source, user, db.installation_runtime)
        assert (receipt.read_bytes(), marker.read_bytes()) == before
        apps, _ = await restart(db)
        try:
            assert db.blocked_app_writers == {"project"}
            assert (await apps.update_application("other", user, name="available"))["name"] == "available"
        finally:
            apps.shutdown()
        with pytest.raises(ValueError, match="inaccessible"):
            await restart(db, "project")
        assert (receipt.read_bytes(), marker.read_bytes()) == before
        assert handle.exists()
    with closing(sqlite3.connect(tmp_path / "test.db")) as source:
        require_retired_application_writers(source, user, db.installation_runtime)
    assert handle.exists() and (receipt.read_bytes(), marker.read_bytes()) == before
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
