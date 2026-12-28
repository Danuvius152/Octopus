"""Complete account transfer preserves unfinished application cleanup safely."""

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from server.app_writers import WriterHandle, writer_directory
from server.applications import (
    ApplicationError,
    ApplicationManager,
    allocate_app_dir,
    data_dir_for,
    runtime_dir_for,
)
from server.config import settings
from server.database import Database
from server.execution_identity import boot_identity
from server.portability import export_account, import_account
from server.service_installation import (
    InstallationError,
    InstallationOwner,
    guard_vault,
)
from server.sessions import SessionManager
from tests.accounts import create_account
from tests.installation_settings import (
    installation_settings,
    main_table_rows,
    seed_writer_coverage,
)


@pytest.fixture
async def portable_app(tmp_path, monkeypatch):
    home = tmp_path / "source"
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    manager = SessionManager()
    applications = ApplicationManager()
    try:
        await applications.recover_startup(manager, database)
        owner, _ = await create_account(database)
        code = home / "project"
        code.mkdir()
        (code / "index.html").write_text("hello")
        await database.save_application(app_id="demo", name="Demo", app_dir=str(code), status="ready",
                                        created_at="time", updated_at="time", user_id=owner["id"])
    finally:
        applications.shutdown()
        await manager.close_session_owners()
        await database.close()
    return config, owner["id"], code


async def test_export_requires_backend_exit_before_discarding_handles(tmp_path, portable_app):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    handle = WriterHandle.backend(runtime_dir_for(str(code)), "demo", "start", None)
    before = main_table_rows(Path(config.db_path))
    proc = await handle.spawn("/bin/sleep", "30")
    try:
        original = handle.path.read_bytes()
        with pytest.raises(ValueError, match="demo.*exit"):
            export_account(config, user, archive, home=code.parent)
        assert not archive.exists()
    finally:
        proc.terminate()
        await proc.wait()
    export_account(config, user, archive, home=code.parent)
    with zipfile.ZipFile(archive) as package:
        assert not any(".runtime/" in name for name in json.loads(package.read("manifest.json"))["entries"])
    assert handle.path.read_bytes() == original
    assert main_table_rows(Path(config.db_path)) == before


async def test_export_ignores_another_accounts_active_app_writer(tmp_path, portable_app):
    config, user, code = portable_app
    db = Database(config.db_path)
    await db.initialize()
    other = code.with_name("neighbor")
    other.mkdir()
    try:
        neighbor, _ = await create_account(db, username="neighbor")
        await db.save_application(app_id="neighbor", name="Neighbor", app_dir=str(other), status="ready",
                                  created_at="time", updated_at="time", user_id=neighbor["id"])
    finally:
        await db.close()
    archive = tmp_path / "copy.zip"
    handle = WriterHandle.backend(runtime_dir_for(str(other)), "neighbor", "start", None)
    proc = await handle.spawn("/bin/sleep", "30")
    try:
        export_account(config, user, archive, home=code.parent)
        with zipfile.ZipFile(archive) as package:
            assert set(json.loads(package.read("manifest.json"))["applications"]) == {"demo"}
        assert handle.path.is_file() and proc.returncode is None
    finally:
        proc.terminate()
        await proc.wait()


@pytest.mark.parametrize("writer", ["input", "bg"])
async def test_export_inspects_retained_writers_before_stripping_sessions(tmp_path, portable_app, writer):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    runtime = Path(config.db_path + ".runtime")
    directory = writer_directory(runtime, "demo", str(code))
    db = Database(config.db_path)
    await db.initialize()
    try:
        await db.save_session("old", "Old", str(code), "time", origin="application", user_id=user, app_id="demo")
        await db.save_session("child", "Child", str(code), "time", origin="delegation", user_id=user,
                              parent_session_id="old")
        await db.update_session_field("old", archived=True)
        if writer == "bg":
            await db.create_bg_task("job", "child", "sleep", None, str(code), "time")
            await db.update_bg_task("job", status="interrupted")
            await db.set_application_deletion("demo", {"phase": "files", "keep_files": False, "error": "remaining"})
            shutil.rmtree(code)
    finally:
        await db.close()
    if writer == "bg":
        proc = await WriterHandle(directory / "bg", "demo", "bg", "job").spawn("/bin/sleep", "30")
    else:
        proc = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
    try:
        with closing(sqlite3.connect(config.db_path)) as source, source:
            source.execute(
                "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state,"
                "execution_generation,execution_boot,process_group,dismissed) "
                "VALUES ('child','c','hash','request','unknown','original',?,?,1)",
                (boot_identity(), proc.pid) if writer == "input" else ("00000000-0000-0000-0000-000000000001", None))
        before = main_table_rows(Path(config.db_path))
        with pytest.raises(ValueError, match="demo.*exit"):
            export_account(config, user, archive, home=code.parent)
        assert not archive.exists()
    finally:
        proc.terminate()
        await proc.wait()
    export_account(config, user, archive, home=code.parent)
    assert main_table_rows(Path(config.db_path)) == before
    assert not (directory / "blocked.json").exists()


async def test_export_respects_legacy_barrier_and_reboot_without_mutating_evidence(tmp_path, portable_app):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    runtime = Path(config.db_path + ".runtime")
    (runtime / "coverage.json").unlink()
    with pytest.raises(ValueError, match="demo.*exit"):
        export_account(config, user, archive, home=code.parent)
    db = Database(config.db_path)
    await db.initialize()
    apps = ApplicationManager()
    manager = SessionManager()
    try:
        await apps.recover_startup(manager, db)
    finally:
        apps.shutdown()
        await manager.close_session_owners()
        await db.close()
    marker = writer_directory(runtime, "demo", str(code)) / "blocked.json"
    previous = marker.read_bytes()
    with pytest.raises(ValueError, match="demo.*exit"):
        export_account(config, user, archive, home=code.parent)
    assert marker.read_bytes() == previous
    old = json.dumps({**json.loads(previous), "boot_id": "00000000-0000-0000-0000-000000000001"})
    marker.write_text(old)
    export_account(config, user, archive, home=code.parent)
    assert marker.read_text() == old


async def test_export_rechecks_git_before_preserving_deletion_progress(tmp_path, portable_app):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    db = Database(config.db_path)
    await db.initialize()
    try:
        await db.save_session("rewind", "rewind", str(code), "time", origin="fork", app_id="demo", user_id=user)
        await db.update_session_field("rewind", fork_status="reverting", fork_metadata="{}")
        await db.update_application("demo", status="building")
    finally:
        await db.close()
    directory = writer_directory(Path(config.db_path + ".runtime"), "demo", str(code))
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / "blocked.json"
    marker.write_text(json.dumps({"boot_id": boot_identity(), "app_id": "demo", "unconfirmed": ["git"]}))
    with pytest.raises(ValueError, match="Git retirement"):
        export_account(config, user, archive, home=code.parent)
    with closing(sqlite3.connect(config.db_path)) as source, source:
        source.execute("UPDATE sessions SET fork_metadata=? WHERE id='rewind'", (json.dumps({"revert_git_retired": True}),))
    with pytest.raises(ValueError, match="build must settle"):
        export_account(config, user, archive, home=code.parent)
    deletion = {"phase": "retiring", "keep_files": True, "error": "cleanup interrupted"}
    with closing(sqlite3.connect(config.db_path)) as source, source:
        source.execute("UPDATE applications SET deletion=?", (json.dumps(deletion),))
    export_account(config, user, archive, home=code.parent)
    assert marker.exists()
    restored = import_account(archive, home=tmp_path / "target")
    with closing(sqlite3.connect(restored.db_path)) as target:
        status, saved = target.execute("SELECT status,deletion FROM applications").fetchone()
        assert status == "building" and json.loads(saved) == deletion


@pytest.mark.parametrize("entry", ["page", "hidden", "missing"])
async def test_import_rechecks_the_staged_project_before_startup(tmp_path, portable_app, entry):
    config, user, code = portable_app
    alias = code.with_name("alias")
    alias.symlink_to(code, target_is_directory=True)
    (code / ".git").mkdir()
    (code / ".git/index").write_bytes(b"index\0bytes")
    (code / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (code / "start.sh").write_text("exit 1")
    (code / "start.sh").chmod(0o751)
    (code / "ui").mkdir()
    page = code / "ui/app.html"
    if entry == "page":
        page.write_text('<link rel="icon" href="/ui/logo.svg">')
        (page.parent / "logo.svg").write_text("<svg/>")
    elif entry == "hidden":
        page.symlink_to("../.git/HEAD")
    with closing(sqlite3.connect(config.db_path)) as db, db:
        db.execute("""UPDATE applications SET app_dir=?,entrypoint='ui/app.html',icon_src='old.png',
                      status=?,error='old diagnostic'""", (str(alias), "failed" if entry == "page" else "ready"))
    archive = tmp_path / "archive.zip"
    export_account(config, user, archive, home=code.parent)
    target = tmp_path / "target"
    restored = import_account(archive, home=target)
    copied = Database(restored.db_path)
    await copied.initialize()
    try:
        row = await copied.get_application("demo", include_latest_build=True)
        assert row["app_dir"] == str(target / "alias")
        assert row["session_id"] is None and row["latest_build"]["state"] == "unknown"
        if entry == "page":
            assert (row["status"], row["error"], row["icon_src"]) == ("ready", None, "ui/logo.svg")
        else:
            assert (row["status"], row["error"], row["icon_src"]) == ("failed", "ui/app.html is unavailable.", None)
        assert (target / "alias/.git/index").read_bytes() == b"index\0bytes"
        assert (target / "alias/.git/HEAD").read_bytes() == b"ref: refs/heads/main\n"
        assert (target / "alias/start.sh").stat().st_mode & 0o777 == 0o751
    finally:
        await copied.close()


async def test_import_initializes_local_writer_coverage_before_first_start(tmp_path, portable_app, monkeypatch):
    config, user, code = portable_app
    archive = tmp_path / "archive.zip"
    export_account(config, user, archive, home=code.parent)
    target = tmp_path / "target"
    restored = import_account(archive, home=target)
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    copied = Database(restored.db_path)
    await copied.initialize()
    apps = ApplicationManager()
    manager = SessionManager()
    try:
        await apps.recover_startup(manager, copied)
        row = await apps.get_application("demo", user)
        assert not apps.presentation(row)["writer_exit_unconfirmed"]
    finally:
        apps.shutdown()
        await manager.close_session_owners()
        await copied.close()


@pytest.mark.parametrize("suffix", ["", "/coverage.json", "/subdir/../../login"])
async def test_import_does_not_publish_coverage_on_the_antigravity_route(tmp_path, portable_app, suffix):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    export_account(config, user, archive, home=code.parent)
    target = tmp_path / "target"
    target.mkdir()
    alias = target / ".gemini"
    destination = target / ("main.db.runtime" + suffix)
    alias.symlink_to(destination, target_is_directory=True)
    with pytest.raises(ValueError, match="Antigravity home"):
        import_account(archive, home=target)
    assert list(target.iterdir()) == [alias]
    assert alias.readlink() == destination


async def test_import_rechecks_redirected_login_home_under_the_target_lock(tmp_path, portable_app, monkeypatch):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    export_account(config, user, archive, home=code.parent)
    target = tmp_path / "target"
    acquire = InstallationOwner.acquire_offline

    def redirect_login(owner):
        acquire(owner)
        (target / ".gemini").symlink_to("main.db.runtime", target_is_directory=True)

    monkeypatch.setattr(InstallationOwner, "acquire_offline", redirect_login)
    with pytest.raises(ValueError, match="Antigravity home"):
        import_account(archive, home=target)
    assert (target / ".gemini").is_symlink()
    assert not (target / "main.db.runtime").exists()
    assert not (target / "main.db").exists()


@pytest.mark.parametrize("runtime", ["main.db.runtime", "project.runtime"])
async def test_import_keeps_existing_target_writer_evidence(tmp_path, portable_app, runtime):
    config, user, code = portable_app
    archive = tmp_path / "archive.zip"
    export_account(config, user, archive, home=code.parent)
    target = tmp_path / "target"
    proof = target / runtime / "writers/old.json"
    proof.parent.mkdir(parents=True)
    proof.write_bytes(b"original evidence")
    with pytest.raises(ValueError, match="runtime"):
        import_account(archive, home=target)
    assert proof.read_bytes() == b"original evidence"
    assert not (target / "main.db").exists()
    assert not (target / "project").exists()


async def test_import_rechecks_late_vault_claim_before_publishing_writer_coverage(tmp_path, portable_app, monkeypatch):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    export_account(config, user, archive, home=code.parent)
    target = tmp_path / "target"
    other, _ = installation_settings(tmp_path / "other")
    state = Path(other.wiki_dir)
    state.mkdir()
    acquire = InstallationOwner.acquire_offline

    def late_registration(owner):
        acquire(owner)
        guard_vault(other, target, state, bind=True)

    monkeypatch.setattr(InstallationOwner, "acquire_offline", late_registration)
    with pytest.raises(InstallationError, match="writer runtime.*Wiki vault"):
        import_account(archive, home=target)
    assert (target / ".octopus-vault").read_text().strip() == str(state)
    for name in ("main.db", "main.db.runtime", "main.db.importing", "project"):
        assert not (target / name).exists()


async def test_import_rolls_back_new_writer_coverage_with_the_database(tmp_path, portable_app, monkeypatch):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    export_account(config, user, archive, home=code.parent)
    target = tmp_path / "target"
    link = os.link
    other, _ = installation_settings(tmp_path / "other")
    state = Path(other.wiki_dir)
    state.mkdir()

    def interrupt_publish(source, destination, **kwargs):
        if destination == target / "main.db.import.env":
            marker = json.loads((target / "main.db.importing").read_bytes())
            assert "main.db.runtime" in marker["roots"]
            assert json.loads((target / "main.db.runtime/coverage.json").read_bytes()) == {"handles": True}
            with pytest.raises(InstallationError, match="overlapping resource claim"):
                guard_vault(other, target, state, bind=True)
            raise OSError("publication interrupted")
        return link(source, destination, **kwargs)

    monkeypatch.setattr(os, "link", interrupt_publish)
    with pytest.raises(OSError, match="publication interrupted"):
        import_account(archive, home=target)
    guard_vault(other, target, state, bind=True)
    for name in ("main.db", "main.db.runtime", "main.db.importing", "project"):
        assert not (target / name).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="Needs ordinary POSIX file permissions")
async def test_transfer_keeps_unreadable_entry_and_icon_repairable(tmp_path, portable_app, monkeypatch):
    config, user, code = portable_app
    (code / "icon.svg").write_text("<svg/>")
    archive = tmp_path / "copy.zip"
    # Simulate foreign ownership only at source metadata capture. All copies,
    # archive reads and restored permissions use the actual unprivileged user.
    lstat = Path.lstat

    def foreign_mode(path):
        info = lstat(path)
        if path in (code / "index.html", code / "icon.svg"):
            return os.stat_result((0o100044, *info[1:4], os.geteuid() + 1, *info[5:]))
        return info

    with monkeypatch.context() as source:
        source.setattr(Path, "lstat", foreign_mode)
        export_account(config, user, archive, home=code.parent)
    target = tmp_path / "target"
    restored = import_account(archive, home=target)
    for path in (target / "project/index.html", target / "project/icon.svg"):
        assert path.stat().st_mode & 0o777 == 0o044
    with closing(sqlite3.connect(restored.db_path)) as db:
        assert db.execute("SELECT status,error,icon_src FROM applications").fetchone() == (
            "failed", "index.html is unavailable.", None,
        )


@pytest.mark.skipif(os.geteuid() == 0, reason="Needs ordinary POSIX directory permissions")
@pytest.mark.parametrize("mode", [0o155, 0o055])
async def test_transfer_preserves_git_objects_when_directory_owner_changes(tmp_path, portable_app, monkeypatch, mode):
    config, user, code = portable_app
    objects = code / ".git/objects"
    (objects / "pack").mkdir(parents=True)
    payload = b"PACK\x00\x01\xff"
    (objects / "pack/history.pack").write_bytes(payload)
    archive = tmp_path / "copy.zip"
    lstat = Path.lstat

    def foreign_directory(path):
        info = lstat(path)
        if path == objects:
            return os.stat_result((0o040000 | mode, *info[1:4], os.geteuid() + 1, *info[5:]))
        return info

    with monkeypatch.context() as source:
        source.setattr(Path, "lstat", foreign_directory)
        if mode == 0o055:
            # The new owner would not be able to reach the archived children.
            with pytest.raises(ValueError, match="Cannot traverse restored directory"):
                export_account(config, user, archive, home=code.parent)
            assert not archive.exists()
            return
        export_account(config, user, archive, home=code.parent)
    with zipfile.ZipFile(archive) as package:
        entries = json.loads(package.read("manifest.json"))["entries"]
        assert entries["project/.git/objects"]["mode"] == 0o155
        assert package.read("files/project/.git/objects/pack/history.pack") == payload
    target = tmp_path / "target"
    restored = target / "project/.git/objects"
    try:
        import_account(archive, home=target)
        assert restored.stat().st_mode & 0o777 == 0o155
        assert (restored / "pack/history.pack").read_bytes() == payload
    finally:
        if restored.is_dir():
            restored.chmod(0o700)


async def test_export_aborts_on_incomplete_staging_inventory(tmp_path, portable_app, monkeypatch):
    config, user, code = portable_app
    objects = code / ".git/objects"
    objects.mkdir(parents=True)
    (objects / "blob").write_bytes(b"retained")
    archive = tmp_path / "copy.zip"
    scandir = os.scandir

    def unavailable(path):
        if not isinstance(path, int):
            directory = Path(path)
            if directory.name == "objects" and any(p.name.startswith("octopus-export-") for p in directory.parents):
                raise PermissionError("cannot enumerate staged objects")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", unavailable)
    with pytest.raises(PermissionError, match="cannot enumerate staged objects"):
        export_account(config, user, archive, home=code.parent)
    assert not archive.exists()
    assert (objects / "blob").read_bytes() == b"retained"


@pytest.mark.skipif(os.geteuid() == 0, reason="Needs ordinary POSIX directory permissions")
async def test_import_can_roll_back_after_restricting_nested_directories(tmp_path, portable_app, monkeypatch):
    config, user, code = portable_app
    (code / "assets").mkdir()
    (code / "assets/page").write_bytes(b"content")
    archive = tmp_path / "copy.zip"
    for directory in (code, code / "assets"):
        directory.chmod(0o555)
    try:
        export_account(config, user, archive, home=code.parent)
    finally:
        for directory in (code, code / "assets"):
            directory.chmod(0o700)
    target = tmp_path / "target"
    project = target / "project"
    sync = os.fsync

    def fail_final_sync(fd):
        if os.readlink(f"/proc/self/fd/{fd}") == str(project) and os.fstat(fd).st_mode & 0o777 == 0o555:
            raise OSError("final mode sync failed")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_final_sync)
    try:
        with pytest.raises(OSError, match="final mode sync failed"):
            import_account(archive, home=target)
        assert not project.exists()
        assert not (target / "main.db").exists()
        assert not (target / "main.db.importing").exists()
    finally:
        for directory in (project, project / "assets"):
            if directory.is_dir():
                directory.chmod(0o700)


async def test_import_rejects_a_nontraversable_staged_entry(tmp_path, portable_app):
    config, user, code = portable_app
    archive = tmp_path / "copy.zip"
    export_account(config, user, archive, home=code.parent)
    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    manifest["entries"]["project"]["mode"] = 0o600
    damaged = tmp_path / "hidden.zip"
    _write_modified_archive(damaged, manifest, members)
    target = tmp_path / "target"
    with pytest.raises(ValueError, match="traverse"):
        import_account(damaged, home=target)
    assert not (target / "main.db").exists()


async def test_current_github_account_archive_preserves_installation_grant_and_agent_links(tmp_path, monkeypatch):
    from server.connector_manager import ConnectorManager
    from server.crypto import encrypt
    from server.users import UserManager

    home = tmp_path / "source"
    home.mkdir()
    working = home / "workspace"
    working.mkdir()
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    try:
        owner, _ = await create_account(database, extra_roots=[working])
        agent = await database.get_system_agent(owner["id"])
        key = await UserManager(database).data_key_for(owner["id"])
        await database.save_connector_installation(installation_id="github-original", kind="github", label="Renamed login",
            auth_type="oauth", external_account_id="91001", scopes=["repo"], enable_by_default=True,
            secret_encrypted=encrypt(json.dumps({"access_token": "original-account-grant", "refresh_token": None,
                "expires_at_epoch": 0, "scopes": ["repo"]}), key), created_at="original-time", user_id=owner["id"])
        await database.set_owned_agent_connector(agent["id"], "github-original", True, owner["id"])
        original = await database.get_connector_installation("github-original", owner["id"])
        await database.save_session("excluded-chat", "Source conversation", str(working), "time", user_id=owner["id"])
        await database.create_bg_task("excluded-task", "excluded-chat", "echo saved", None, str(working), "time")
        await database.update_bg_task("excluded-task", status="completed", stdout="Saved command output")
        summary = await database.get_bg_task_summary("excluded-chat", "excluded-task")
        assert summary["output_preview"] == "Saved command output"
    finally:
        await database.close()
    archive = tmp_path / "current-account.zip"
    export_account(config, owner["id"], archive, home=home)
    restored = import_account(archive, home=tmp_path / "restored")
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    copied = Database(restored.db_path)
    await copied.initialize()
    try:
        assert await copied.get_connector_installation("github-original", owner["id"]) == original
        enabled = await ConnectorManager(copied).enabled_installations_for_agent(agent["id"])
        assert [row.id for row in enabled] == ["github-original"]
        token = await ConnectorManager(copied).get_access_token(enabled[0].id, owner["id"])
        assert token["access_token"] == "original-account-grant"
        assert await copied.load_sessions(user_id=owner["id"], include_archived=True) == []
        assert await copied.get_bg_task("excluded-task") is None
    finally:
        await copied.close()

    # A correctly inventoried archive with an old marker must be refused before
    # creating target files. Import is not a second publication converter.
    with zipfile.ZipFile(archive) as package:
        entries = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(entries["manifest.json"])
    db_name = Path(config.db_path).relative_to(home).as_posix()
    with sqlite3.connect(":memory:") as old:
        old.deserialize(entries["files/" + db_name])
        old.execute("PRAGMA user_version=8")
        old_bytes = old.serialize()
    entries["files/" + db_name] = old_bytes
    manifest["entries"][db_name].update(size=len(old_bytes), sha256=hashlib.sha256(old_bytes).hexdigest())
    entries["manifest.json"] = json.dumps(manifest).encode()
    old_archive = tmp_path / "old-marker-account.zip"
    with zipfile.ZipFile(old_archive, "w") as package:
        for name, content in entries.items():
            package.writestr(name, content)
    target = tmp_path / "refused"
    with pytest.raises(RuntimeError, match="current storage format"):
        import_account(old_archive, home=target)
    assert not target.exists()


@pytest.mark.parametrize("connected", [False, True])
async def test_account_archive_carries_only_portable_configuration(tmp_path, monkeypatch, connected):
    from dotenv import dotenv_values

    from server.config import Settings
    from server.connector_manager import ConnectorManager
    from server.crypto import encrypt
    from server.users import UserManager

    home = tmp_path / "source"
    config, _ = installation_settings(home)
    host_settings = {
        "auth_token": "source-setup-token", "master_key": "source-wrapping-key", "debug": True,
        "host": "192.0.2.10", "port": 19991, "cors_origins": ["https://source.example"],
        "enable_tunnel": True, "public_base_url": "https://source.example",
        "gmail_oauth_client_id": "source-gmail-id", "gmail_oauth_client_secret": "source-gmail-secret",
        "github_oauth_client_id": "source-github-id", "github_oauth_client_secret": "source-github-secret",
        "codex_app_server_binary": "/source/codex", "antigravity_cli_binary": "/source/agy",
        "antigravity_mcp_bwrap_binary": "/source/bwrap", "metrics_retention_days": 80,
    }
    config = config.model_copy(update=host_settings | {"default_backend": "codex", "turn_idle_timeout_seconds": 123})
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    try:
        owner, _ = await create_account(database)
        definition = await database.create_custom_connector(
            kind="tracker", display_name="Tracker", authorize_url="https://tracker.example/authorize",
            token_url="https://tracker.example/token", scopes=["read"], pkce=True,
            api_base="https://tracker.example", client_id="tracker-client",
            client_secret_encrypted=encrypt("tracker-secret", config.master_key), now="time",
        )
        if connected:
            key = await UserManager(database).data_key_for(owner["id"])
            for kind in ("github", "tracker"):
                await database.save_connector_installation(
                    installation_id=f"retained-{kind}", kind=kind, label="Octopus", auth_type="oauth",
                    external_account_id="91", scopes=["read"], enable_by_default=False,
                    secret_encrypted=encrypt('{"access_token":"account-grant"}', key),
                    created_at="time", user_id=owner["id"],
                )
    finally:
        await database.close()

    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    with zipfile.ZipFile(archive) as package:
        manifest = json.loads(package.read("manifest.json"))
    assert manifest["config"].keys().isdisjoint(host_settings)
    assert manifest["config"]["default_backend"] == "codex"
    assert manifest["config"]["turn_idle_timeout_seconds"] == 123

    monkeypatch.setenv("OCTOPUS_GITHUB_OAUTH_CLIENT_ID", "target-github-id")
    monkeypatch.setenv("OCTOPUS_GITHUB_OAUTH_CLIENT_SECRET", "target-github-secret")
    monkeypatch.setenv("OCTOPUS_HOST", "192.0.2.20")
    restored = import_account(archive, home=tmp_path / "target")
    assert restored.github_oauth_client_id is None and restored.github_oauth_client_secret is None
    assert not restored.master_key
    environment = restored.db_path + ".import.env"
    generated = dotenv_values(environment)
    assert generated.keys().isdisjoint("OCTOPUS_" + name.upper() for name in host_settings)
    for name in generated:
        monkeypatch.delenv(name, raising=False)
    effective = Settings(_env_file=environment)
    assert effective.github_oauth_client_id == "target-github-id"
    assert effective.github_oauth_client_secret == "target-github-secret"
    assert effective.gmail_oauth_client_id is None and effective.gmail_oauth_client_secret is None
    assert effective.host == "192.0.2.20"
    assert effective.db_path == restored.db_path
    assert effective.default_backend == "codex" and effective.turn_idle_timeout_seconds == 123
    assert not effective.master_key
    assert Path(effective.master_key_file).read_text().strip() == "source-wrapping-key"

    for name, value in effective.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    copied = Database(effective.db_path)
    await copied.initialize()
    try:
        installations = await copied.load_connector_installations(user_id=owner["id"])
        manager = ConnectorManager(copied)
        assert await manager.resolve_client_creds("github") == ("target-github-id", "target-github-secret")
        if connected:
            assert {row["id"] for row in installations} == {"retained-github", "retained-tracker"}
            assert await copied.get_custom_connector("tracker") == definition
            assert await manager.resolve_client_creds("tracker") == ("tracker-client", "tracker-secret")
        else:
            assert installations == []
            assert await copied.get_custom_connector("tracker") is None
            assert await copied.get_connector_oauth_client("tracker") is None
    finally:
        await copied.close()


@pytest.mark.parametrize("rotation", ["unchanged", "replaced-linked", "replaced-unlinked"])
async def test_account_archive_excludes_the_installation_environment_and_its_aliases(
    tmp_path, monkeypatch, rotation,
):
    import os

    from server.config import Settings
    from server.service_installation import environment_path

    home = tmp_path / "source"
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    try:
        owner, _ = await create_account(database)
    finally:
        await database.close()

    workspace = Path(config.users_root) / owner["id"] / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    actual = workspace / "installation.env"
    actual.write_text("OCTOPUS_GITHUB_OAUTH_CLIENT_SECRET=synthetic-source-client-secret\n")
    configured = workspace / "installed.env"
    configured.symlink_to(actual.name)
    historical_alias = workspace / "same-inode.env"
    if rotation != "replaced-unlinked":
        os.link(actual, historical_alias)
    managed = environment_path(config)
    managed.write_text("OCTOPUS_GMAIL_OAUTH_CLIENT_SECRET=synthetic-source-client-secret\n")
    os.link(managed, workspace / "managed-settings.env")
    ordinary_dotenv = workspace / ".env"
    ordinary_dotenv.write_text("ACCOUNT_OPTION=retained\n")
    monkeypatch.setenv("OCTOPUS_ENV_FILE", str(ordinary_dotenv))
    monkeypatch.delenv("OCTOPUS_GITHUB_OAUTH_CLIENT_SECRET", raising=False)
    source = Settings(_env_file=configured, **config.model_dump(exclude={"github_oauth_client_secret"})).model_copy(deep=True)
    assert source.github_oauth_client_secret == "synthetic-source-client-secret"
    if rotation != "unchanged":
        replacement = workspace / "rotated.env"
        replacement.write_text("OCTOPUS_GITHUB_OAUTH_CLIENT_SECRET=synthetic-replacement-secret\n")
        replacement.replace(actual)
    (workspace / "ordinary.md").write_text("ordinary account note\n")
    os.link(actual, workspace / "current-inode.env")

    archive = tmp_path / "account.zip"
    relative = workspace.relative_to(home)
    export_account(source, owner["id"], archive, home=home)
    target = tmp_path / "restored"
    import_account(archive, home=target)
    with zipfile.ZipFile(archive) as package:
        manifest = json.loads(package.read("manifest.json"))
        assert (relative / "ordinary.md").as_posix() in manifest["entries"]
        for member in package.namelist():
            content = package.read(member)
            assert b"synthetic-source-client-secret" not in content
            assert b"synthetic-replacement-secret" not in content
        for name in ("installation.env", "installed.env", "same-inode.env", "current-inode.env", "managed-settings.env"):
            assert (relative / name).as_posix() not in manifest["entries"]
            assert not (target / relative / name).exists()
    assert (target / relative / ".env").read_text() == "ACCOUNT_OPTION=retained\n"
    assert (target / relative / "ordinary.md").read_text() == "ordinary account note\n"
    assert configured.read_text() == actual.read_text()
    if rotation != "replaced-unlinked":
        assert "synthetic-source-client-secret" in historical_alias.read_text()


@pytest.mark.parametrize(("phase", "identity_path"), [
    (phase, path) for phase in ("retiring", "files") for path in (False, True, "alias")
] + [("link", "alias")])
async def test_export_import_preserves_remaining_application_files_and_explicit_retry(
    tmp_path, monkeypatch, phase, identity_path,
):
    home = tmp_path / "source"
    home.mkdir()
    working = home / "workspace"
    working.mkdir()
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    seed_writer_coverage(config.db_path)
    owner, _ = await create_account(database, extra_roots=[working])
    code = (Path(allocate_app_dir("Partial", "partial", owner["id"])) if identity_path
            else Path(config.users_root) / owner["id"] / "applications" / "partial")
    if identity_path == "alias":
        content = code.with_name("original-code")
        content.mkdir(parents=True)
        code.symlink_to(content, target_is_directory=True)
    data, runtime = Path(data_dir_for(str(code))), Path(runtime_dir_for(str(code)))
    for directory in (code, data, runtime):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "original.txt").write_text(directory.name)
    await database.save_application(app_id="partial", name="Partial", app_dir=str(code),
                                    created_at="time", updated_at="time", user_id=owner["id"])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent(owner["id"])
    await database.update_agent(agent["id"], model="source-model")
    await database.update_agent(agent["id"], model="source-model-updated")
    assert (await database.get_agent(agent["id"]))["context_settings_revision"] == 2
    conversation = await manager.create_session(agent["id"], "Source context", str(working))
    assert conversation.configuration_version == 0
    await manager.update_session_configuration(conversation.id, {"expected_backend": conversation.backend, "expected_configuration_version": conversation.configuration_version, "model": "conversation-model"}, owner["id"])
    assert (await database.load_sessions())[0]["context_state"] is not None
    assert conversation.configuration_version == 1
    applications = ApplicationManager()
    applications.bind(manager, database)
    try:
        with monkeypatch.context() as faults:
            if phase == "files":
                original = shutil.rmtree

                def fail_data(path, *args, **kwargs):
                    if Path(path) == data:
                        raise PermissionError("remaining application data")
                    return original(path, *args, **kwargs)

                faults.setattr(shutil, "rmtree", fail_data)
            elif phase == "link":
                unlink = Path.unlink

                def fail_link(path, *args, **kwargs):
                    if path == code:
                        raise PermissionError("remaining application access link")
                    return unlink(path, *args, **kwargs)

                faults.setattr(Path, "unlink", fail_link)
            else:
                from server.app_backends import backend_supervisor

                async def fail_stop(_):
                    raise RuntimeError("reader still retained")

                faults.setattr(backend_supervisor, "stop", fail_stop)
            with pytest.raises(ApplicationError):
                await applications.delete_application("partial")
        state = (await database.get_application("partial"))["deletion"]
        assert state["phase"] == ("files" if phase == "link" else phase)
    finally:
        applications.shutdown()
        await database.close()

    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    if phase == "files" and identity_path is False:
        with zipfile.ZipFile(archive) as package:
            members = {name: package.read(name) for name in package.namelist()}
        manifest = json.loads(members["manifest.json"])
        _remove_archive_resource(manifest, members, data.relative_to(home).as_posix())
        incomplete = tmp_path / "lost-remaining-data.zip"
        _write_modified_archive(incomplete, manifest, members)
        refused = tmp_path / "refused"
        with pytest.raises(ValueError, match="missing declared data"):
            import_account(incomplete, home=refused)
        assert not (refused / Path(config.db_path).relative_to(home)).exists()
    target_home = tmp_path / "restored"
    restored = import_account(archive, home=target_home)
    restored_code = target_home / code.relative_to(home)
    assert restored_code.exists() is (phase == "retiring")
    assert (Path(data_dir_for(str(restored_code))) / "original.txt").read_text() == data.name
    assert not Path(runtime_dir_for(str(restored_code))).exists()
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    copied = Database(restored.db_path)
    await copied.initialize()
    replacement = SessionManager()
    await replacement.initialize(copied)
    retry = ApplicationManager()
    retry.bind(replacement, copied)
    try:
        row = await copied.get_application("partial")
        assert row["deletion"] == state and row["session_id"] is None
        assert await copied.load_sessions(include_archived=True) == []
        imported_agent = await copied.get_agent(agent["id"])
        assert imported_agent["context_settings_revision"] == 0
        assert imported_agent["model"] == "source-model-updated"
        with pytest.raises(ApplicationError, match="delet"):
            await retry.request_build("partial", "must not restart a writer")
        await retry.delete_application("partial")
        assert await copied.get_application("partial") is None
        assert not restored_code.exists() and not Path(data_dir_for(str(restored_code))).exists()
        new_session = await replacement.create_session(imported_agent["id"], "Restored account conversation")
        assert new_session.configuration_version == 0
    finally:
        retry.shutdown()
        await copied.close()


@pytest.mark.parametrize("resource", ["code", "data", "other-code", "other-data"])
@pytest.mark.parametrize("overlap", ["same", "ancestor", "descendant"])
async def test_export_refuses_runtime_overlaps_required_resources(tmp_path, monkeypatch, resource, overlap):
    home = tmp_path / "source"
    home.mkdir()
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    owner, _ = await create_account(database)
    root = Path(config.users_root) / owner["id"] / "applications"
    resources = {}
    for app_id in ("original", "other"):
        code = root / app_id
        for label, path in (("code", code), ("data", Path(data_dir_for(str(code))))):
            path.mkdir(parents=True)
            (path / "original.txt").write_text(app_id + label)
            resources[(app_id, label)] = path
        await database.save_application(app_id=app_id, name=app_id, app_dir=str(code), status="ready",
                                        created_at="time", updated_at="time", user_id=owner["id"])
    target = resources[("other" if resource.startswith("other-") else "original", resource.split("-")[-1])]
    if overlap == "ancestor":
        target = target.parent
    elif overlap == "descendant":
        target = target / "durable-directory"
        target.mkdir()
        (target / "original.txt").write_text("durable descendant")
    runtime = Path(runtime_dir_for(str(root / "original")))
    runtime.symlink_to(target, target_is_directory=True)
    await database.close()

    archive = tmp_path / "account.zip"
    with pytest.raises(ValueError, match="original") as refused:
        export_account(config, owner["id"], archive, home=home)
    assert str(target) in str(refused.value)
    assert "runtime" in str(refused.value).lower()
    assert not archive.exists()
    assert runtime.is_symlink()
    for (app_id, label), path in resources.items():
        assert (path / "original.txt").read_text() == app_id + label


@pytest.mark.parametrize("sibling_aliases", [False, True])
@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("layout", ["leaf", "parent", "parent-and-leaf"])
async def test_account_transfer_preserves_app_directory_alias_and_its_actual_siblings(
    tmp_path, monkeypatch, sibling_aliases, external, layout,
):
    home = tmp_path / "source"
    home.mkdir()
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    seed_writer_coverage(config.db_path)
    owner, _ = await create_account(database)
    root = home / "legacy-applications" if external else Path(config.users_root) / owner["id"] / "applications"
    root.mkdir(parents=True, exist_ok=True)
    code_parent = root if layout == "leaf" else root / "actual-parent"
    code_parent.mkdir(exist_ok=True)
    code = code_parent / "actual-code"
    code.mkdir()
    (code / "index.html").write_text("original code")
    if layout == "leaf":
        alias = root / "alias"
        alias.symlink_to(code, target_is_directory=True)
    else:
        parent_alias = root / "parent-alias"
        parent_alias.symlink_to(code_parent, target_is_directory=True)
        alias = parent_alias / ("actual-code" if layout == "parent" else "alias")
        if layout == "parent-and-leaf":
            alias.symlink_to(code, target_is_directory=True)
    data = Path(data_dir_for(str(alias)))
    runtime = Path(runtime_dir_for(str(alias)))
    if sibling_aliases:
        for path, target in ((data, root / "actual-data"), (runtime, root / "actual-runtime")):
            target.mkdir()
            path.symlink_to(target, target_is_directory=True)
    else:
        data.mkdir()
        runtime.mkdir()
    (data / "original.txt").write_text("durable state")
    (runtime / "excluded.txt").write_text("derived dependencies")
    await database.save_application(app_id="alias-app", name="Alias", app_dir=str(alias), status="ready",
                                    created_at="time", updated_at="time", user_id=owner["id"])
    await database.close()

    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    target_home = tmp_path / "restored"
    restored = import_account(archive, home=target_home)
    restored_alias = target_home / alias.relative_to(home)
    assert restored_alias.is_symlink() == (layout != "parent")
    if layout != "leaf":
        assert restored_alias.parent.is_symlink()
    assert (restored_alias / "index.html").read_text() == "original code"
    assert (Path(data_dir_for(str(restored_alias))) / "original.txt").read_text() == "durable state"
    assert not Path(runtime_dir_for(str(restored_alias))).is_symlink()
    assert not Path(runtime_dir_for(str(restored_alias))).exists()
    assert not (target_home / root.relative_to(home) / "actual-runtime").exists()
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    copied = Database(restored.db_path)
    await copied.initialize()
    manager = SessionManager()
    await manager.initialize(copied)
    applications = ApplicationManager()
    applications.bind(manager, copied)
    try:
        assert (await copied.get_application("alias-app"))["app_dir"] == str(restored_alias)
        if not external:
            original_code = restored_alias.resolve()
            restored_data = Path(data_dir_for(str(restored_alias)))
            original_data = restored_data.resolve()
            await applications.delete_application("alias-app")
            assert await copied.get_application("alias-app") is None
            assert not original_code.exists() and not original_data.exists()
            assert not restored_alias.exists() and not restored_alias.is_symlink()
            assert not restored_data.exists() and not restored_data.is_symlink()
    finally:
        applications.shutdown()
        await manager.close_session_owners()
        await copied.close()


async def _export_parent_link_account(tmp_path, monkeypatch, *, external=True, include_data=True,
                                      runtime_link=False, key_in_traversal=False, db_in_project=False,
                                      removed_app=None):
    source_home = tmp_path / "old user"
    source_home.mkdir()
    config, _ = installation_settings(source_home)
    if db_in_project:
        instance = source_home / "project files"
        instance.mkdir()
        config.db_path = str(instance / "main.db")
        config.metrics_db_path = str(instance / "metrics.db")
    if key_in_traversal:
        config = config.model_copy(update={"master_key_file": str(source_home / "project files" / "nested" / "master.key")})
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    seed_writer_coverage(config.db_path)
    try:
        owner, _ = await create_account(database)
        actual = (source_home / "project files" if external else
                  Path(config.users_root) / owner["id"] / "applications" / "actual")
        traversal = actual / ("other.runtime" if runtime_link else "nested")
        traversal.mkdir(parents=True, exist_ok=True)
        (traversal / "unrelated.txt").write_text("not application content")
        access = source_home / "entry points"
        access.mkdir()
        (access / "jump").symlink_to(traversal, target_is_directory=True)
        stored = access / "jump" / ".." / "demo"
        for suffix, content in (("", "declared code"), (".data", "durable state"), (".runtime", "excluded runtime")):
            if suffix == ".data" and not include_data:
                continue
            directory = actual / ("demo" + suffix)
            directory.mkdir()
            (directory / "marker.txt").write_text(content)
        await database.save_application(app_id="demo", name="Demo", app_dir=str(stored), status="ready",
                                        created_at="time", updated_at="time", user_id=owner["id"])
        if removed_app:
            # Only the target host supplies bridge. Crossing it makes the
            # archived jump usable by this app's unfinished cleanup.
            orphan = source_home / "bridge" / ".." / "entry points" / "jump" / ".." / removed_app
            await database.save_application(app_id="removed", name="Removed", app_dir=str(orphan), status="ready",
                                            created_at="time", updated_at="time", user_id=owner["id"])
            await database.set_application_deletion("removed", {
                "phase": "files", "keep_files": False, "error": "unfinished cleanup",
            })
        if runtime_link:
            other = actual / "other"
            other.mkdir()
            await database.save_application(app_id="other", name="Other", app_dir=str(other), status="ready",
                                            created_at="time", updated_at="time", user_id=owner["id"])
    finally:
        await database.close()

    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=source_home)
    return archive, Path(config.db_path).relative_to(source_home)


@pytest.mark.parametrize("external", [False, True])
async def test_account_transfer_resolves_parent_link_before_parent_step(tmp_path, monkeypatch, external):
    archive, _ = await _export_parent_link_account(tmp_path, monkeypatch, external=external)
    target_home = tmp_path / "new host" / "new user"
    decoy = target_home / "entry points" / "demo"
    decoy.mkdir(parents=True)
    (decoy / "marker.txt").write_text("unrelated target directory")
    (decoy / "index.html").write_text("target-only entry")
    restored = import_account(archive, home=target_home)

    copied = Database(restored.db_path)
    await copied.initialize()
    try:
        row = await copied.get_application("demo", include_latest_build=True)
        assert row is not None
        assert (row["status"], row["error"]) == ("failed", "index.html is unavailable.")
        assert row["latest_build"]["state"] == "unknown"
        restored_address = Path(row["app_dir"])
        assert restored_address == target_home / "entry points" / "jump" / ".." / "demo"
        assert (restored_address / "marker.txt").read_text() == "declared code"
        assert (Path(data_dir_for(str(restored_address))) / "marker.txt").read_text() == "durable state"
        assert not Path(runtime_dir_for(str(restored_address))).exists()
        assert (decoy / "marker.txt").read_text() == "unrelated target directory"
        if external:
            jump = target_home / "entry points" / "jump"
            assert jump.is_symlink() and jump.resolve() == target_home / "project files" / "nested"
            assert list(jump.iterdir()) == []
    finally:
        await copied.close()


def _remove_archive_resource(manifest, members, resource):
    manifest["roots"] = [name for name in manifest["roots"] if name != resource]
    for name in tuple(manifest["entries"]):
        if Path(name).is_relative_to(resource):
            del manifest["entries"][name]
            members.pop("files/" + name, None)


def _write_modified_archive(archive, manifest, members):
    members["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(archive, "w") as package:
        for name, content in members.items():
            package.writestr(name, content)


@pytest.mark.parametrize("field", ["github_oauth_client_secret", "future_installation_setting"])
def test_account_import_rejects_configuration_outside_the_allowlist(account_package, tmp_path, field):
    archive, _, _, _ = account_package
    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    manifest["config"][field] = "must-not-be-imported"
    modified = tmp_path / "with-host-config.zip"
    _write_modified_archive(modified, manifest, members)
    target = tmp_path / "refused"
    with pytest.raises(ValueError, match="outside the account migration allowlist"):
        import_account(modified, home=target)
    assert not target.exists()


@pytest.fixture
async def account_package(tmp_path, monkeypatch):
    home = tmp_path / "source"
    home.mkdir()
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    try:
        owner, _ = await create_account(database)
        agent = await database.get_system_agent(owner["id"])
    finally:
        await database.close()
    with closing(sqlite3.connect(config.db_path)) as stored, stored:
        stored.execute("UPDATE agents SET context_settings_revision=7 WHERE id=?", (agent["id"],))
        stored.execute("""INSERT INTO backend_credentials
            (user_id,id,backend,label,auth_type,created_at,token_expires_at)
            VALUES(?,'source-oauth','codex','OAuth','oauth','time','later')""", (owner["id"],))
        stored.execute(
            "INSERT INTO sessions(id,name,working_dir,created_at,user_id,agent_id) VALUES(?,?,?,?,?,?)",
            ("source-history", "Retained history", str(home), "time", owner["id"], agent["id"]),
        )
        stored.execute("""
            INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata)
            VALUES('source-history',1,'assistant','text','"Original reply"',
                   '{"request_id":"source-request","attempt_id":"source-attempt"}')
        """)
        assert stored.execute("SELECT 1 FROM message_runtime_relations LIMIT 1").fetchone()
        stored.execute("UPDATE sessions SET backend='antigravity-cli' WHERE id='source-history'")
        command = {"request_id": "source-request", "attempt_id": "source-attempt", "tool_call_id": "call",
                   "record": {"version": 1, "source": {"kind": "acp", "session_id": "native", "root_session_id": "native",
                                                     "input_group_id": "group", "connection_generation": "connection"}}}
        stored.execute("""
            INSERT INTO messages(session_id,seq,role,type,tool_name,runtime_metadata)
            VALUES('source-history',2,'assistant','tool_use','run_command',?)
        """, (json.dumps(command),))
        assert stored.execute("SELECT 1 FROM message_relation_command_events LIMIT 1").fetchone()
    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    return archive, Path(config.db_path).relative_to(home), owner["id"], agent["id"]


def test_account_import_publishes_new_context_and_reconnect_state(tmp_path, account_package):
    archive, _, _, agent = account_package
    restored = import_account(archive, home=tmp_path / "restored")
    with closing(sqlite3.connect(restored.db_path)) as database:
        assert database.execute("SELECT id, context_settings_revision FROM agents").fetchall() == [(agent, 0)]
        assert database.execute("""SELECT status, needs_reconnect, token_expires_at, last_refresh_error_code
            FROM backend_credentials WHERE id='source-oauth'""").fetchall() == [("needs_reconnect", 1, None, None)]
        assert database.execute("SELECT 1 FROM message_runtime_relations LIMIT 1").fetchone() is None
        assert database.execute("SELECT 1 FROM message_relation_command_events LIMIT 1").fetchone() is None


async def test_process_interruption_after_first_import_root_fences_startup_until_inventory_cleanup(
    tmp_path, monkeypatch, account_package,
):
    from server import main
    from server.service_installation import InstallationError

    archive, db_relative, _, _ = account_package
    target = tmp_path / "interrupted"
    target.mkdir()
    unrelated = target / "keep.txt"
    unrelated.write_text("target-owned")
    db_path = target / db_relative
    marker = db_path.with_suffix(".db.importing")
    program = """
import os
import sys
from pathlib import Path
from server.portability import import_account

archive, target, first_root = map(Path, sys.argv[1:])
link = os.link

def crash_after_link(source, destination, **kwargs):
    link(source, destination, **kwargs)
    if destination == first_root:
        os._exit(73)

os.link = crash_after_link
import_account(archive, home=target)
"""
    result = subprocess.run(
        [sys.executable, "-c", program, archive, target, db_path], capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 73, result.stderr
    assert db_path.is_file()
    assert not (target / "master.key").exists()
    inventory = marker.read_bytes()
    cleanup = json.loads(inventory)
    with zipfile.ZipFile(archive) as package:
        manifest = json.loads(package.read("manifest.json"))
    assert cleanup["archive"] == str(archive)
    assert cleanup["roots"] == manifest["roots"]
    assert cleanup["environment"] == str(db_relative) + ".import.env"
    monkeypatch.setattr(settings, "db_path", str(db_path))
    monkeypatch.setattr(settings, "master_key_file", str(target / "master.key"))

    def fail_on_initialization(*args, **kwargs):
        pytest.fail("Startup initialized storage before rejecting the incomplete import")

    monkeypatch.setattr(main, "Database", fail_on_initialization)
    monkeypatch.setattr(main, "master_key", fail_on_initialization)
    with pytest.raises(InstallationError, match="Incomplete account import"):
        async with main.lifespan(main.app):
            pytest.fail("Startup admitted an incomplete import")
    assert marker.read_bytes() == inventory
    assert not (target / "master.key").exists()
    db_path.unlink()
    staged, = target.glob(".octopus-import-*")
    shutil.rmtree(staged)
    marker.unlink()
    restored = import_account(archive, home=target)
    assert Path(restored.db_path).is_file() and Path(restored.master_key_file).is_file()
    assert unrelated.read_text() == "target-owned"


def test_failed_guard_removal_retains_complete_account_import(tmp_path, monkeypatch, account_package):
    from server.config import Settings
    from server.storage_verification import verify_storage

    archive, db_relative, _, _ = account_package
    target = tmp_path / "complete"
    marker = target / (str(db_relative) + ".importing")
    unlink = Path.unlink

    def refuse_guard_removal(path, *args, **kwargs):
        if path == marker:
            raise OSError("guard removal interrupted")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse_guard_removal)
        with pytest.raises(OSError, match="guard removal interrupted"):
            import_account(archive, home=target)

    complete = json.loads(marker.read_text())
    assert all((target / name).exists() for name in complete["roots"])
    assert (target / "master.key").is_file()
    environment = target / complete["environment"]
    assert environment.is_file()
    monkeypatch.delenv("OCTOPUS_DB_PATH", raising=False)
    effective = Settings(_env_file=environment)
    assert effective.db_path == str(target / db_relative)
    assert verify_storage(effective)["passed"]


@pytest.mark.parametrize(("damage", "diagnostic"), [
    ("old-format", "current storage format"),
    ("retired-server", "mcp_servers"),
    ("old-package", "matching Octopus version"),
    ("second-account", "users"),
    ("foreign-agent-with-bad-config", "users"),
    ("unowned-agent", "agents"),
    ("archived-agent-bad-config", "archive-bad.*mcp_servers"),
    ("unrelated-kind", "custom_connectors"),
    ("oauth-provider-secret", "credential_secrets"),
    ("agent-context-revision", "Agent context settings revision"),
    ("oauth-connected-state", "OAuth credential state"),
    ("execution-history", "sessions"),
    ("missing-installation", "relationships"),
])
async def test_account_import_rejects_database_outside_archive_contract(tmp_path, account_package, damage, diagnostic):
    archive, db_relative, owner, agent = account_package
    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    member = "files/" + db_relative.as_posix()
    with closing(sqlite3.connect(":memory:")) as database:
        database.deserialize(members[member])
        if damage == "old-format":
            database.execute("PRAGMA user_version=18")
        elif damage == "retired-server":
            database.execute("UPDATE agents SET mcp_servers=?", ('["research"]',))
        elif damage == "old-package":
            manifest["software"] = "older-build"
        elif damage == "second-account":
            database.execute("INSERT INTO users(id,username,password_hash,created_at) VALUES('extra','other','unused','time')")
        elif damage in {"foreign-agent-with-bad-config", "unowned-agent", "archived-agent-bad-config"}:
            if damage == "foreign-agent-with-bad-config":
                database.execute("INSERT INTO users(id,username,password_hash,created_at) VALUES('extra','other','unused','time')")
            user_id = {"foreign-agent-with-bad-config": "extra", "unowned-agent": None,
                       "archived-agent-bad-config": owner}[damage]
            database.execute("""INSERT INTO agents(user_id,id,name,archived,mcp_servers,created_at,updated_at)
                VALUES(?,'archive-bad','Archive Agent',1,'null','time','time')""", (user_id,))
        elif damage == "unrelated-kind":
            database.execute("""INSERT INTO custom_connectors(kind,display_name,authorize_url,token_url,api_base,created_at,updated_at)
                VALUES('unused','Unused','https://example.com','https://example.com','https://example.com','time','time')""")
        elif damage == "oauth-provider-secret":
            database.execute("""INSERT INTO backend_credentials
                (user_id,id,backend,label,auth_type,created_at,status,needs_reconnect)
                VALUES(?,'oauth','codex','OAuth','oauth','time','needs_reconnect',1)""", (owner,))
            database.execute("INSERT INTO credential_secrets VALUES('oauth','excluded provider secret')")
        elif damage == "agent-context-revision":
            database.execute("UPDATE agents SET context_settings_revision=7 WHERE id=?", (agent,))
        elif damage == "oauth-connected-state":
            database.execute("""INSERT INTO backend_credentials
                (user_id,id,backend,label,auth_type,created_at,token_expires_at)
                VALUES(?,'oauth','codex','OAuth','oauth','time','later')""", (owner,))
        elif damage == "execution-history":
            database.execute("""INSERT INTO sessions(user_id,id,name,working_dir,created_at)
                VALUES(?,'extra','Excluded chat','/unused','time')""", (owner,))
        else:
            database.execute("INSERT INTO agent_connectors VALUES(?,'missing-installation')", (agent,))
        database.commit()
        db_bytes = database.serialize()
    members[member] = db_bytes
    manifest["entries"][db_relative.as_posix()].update(size=len(db_bytes), sha256=hashlib.sha256(db_bytes).hexdigest())
    modified = tmp_path / "modified.zip"
    _write_modified_archive(modified, manifest, members)
    target = tmp_path / "refused"
    original = modified.read_bytes()
    with pytest.raises((ValueError, RuntimeError), match=diagnostic):
        import_account(modified, home=target)
    assert modified.read_bytes() == original
    assert not (target / db_relative).exists()
    assert not (target / (str(db_relative) + ".import.env")).exists()
    assert not (target / (str(db_relative) + ".importing")).exists()


@pytest.mark.parametrize("location", ["archive", "target", "target-after-lock"])
def test_account_import_requires_a_standalone_primary_database(tmp_path, monkeypatch, account_package, location):
    archive, db_relative, _, _ = account_package
    sidecar = Path(str(db_relative) + "-wal")
    target = tmp_path / "refused"
    marker = target / (str(db_relative) + ".importing")
    sidecar_bytes = b"external SQLite state"
    if location == "archive":
        with zipfile.ZipFile(archive) as package:
            members = {name: package.read(name) for name in package.namelist()}
        manifest = json.loads(members["manifest.json"])
        manifest["roots"].append(sidecar.as_posix())
        manifest["entries"][sidecar.as_posix()] = {
            "kind": "file", "mode": 0o600, "size": len(sidecar_bytes), "sha256": hashlib.sha256(sidecar_bytes).hexdigest(),
        }
        members["files/" + sidecar.as_posix()] = sidecar_bytes
        archive = tmp_path / "with-wal.zip"
        _write_modified_archive(archive, manifest, members)
    elif location == "target":
        (target / sidecar).parent.mkdir(parents=True)
        (target / sidecar).write_bytes(sidecar_bytes)
    else:
        acquire = InstallationOwner.acquire_offline

        def attach_sidecar_after_lock(owner):
            acquire(owner)
            (target / sidecar).write_bytes(sidecar_bytes)
            marker.write_bytes(b"another attempt's inventory")

        monkeypatch.setattr(InstallationOwner, "acquire_offline", attach_sidecar_after_lock)
    with pytest.raises(ValueError, match="SQLite sidecar"):
        import_account(archive, home=target)
    assert not (target / db_relative).exists()
    assert not (target / (str(db_relative) + ".import.env")).exists()
    if location != "archive":
        assert (target / sidecar).read_bytes() == sidecar_bytes
    if location == "target-after-lock":
        assert marker.read_bytes() == b"another attempt's inventory"


def _set_archived_application_address(manifest, members, db_relative, address):
    db_name = "files/" + db_relative.as_posix()
    with closing(sqlite3.connect(":memory:")) as database:
        database.deserialize(members[db_name])
        with database:
            database.execute("UPDATE applications SET app_dir=? WHERE id='demo'", (address,))
        db_bytes = database.serialize()
    members[db_name] = db_bytes
    manifest["entries"][db_relative.as_posix()].update(size=len(db_bytes), sha256=hashlib.sha256(db_bytes).hexdigest())


@pytest.mark.parametrize(("problem", "message"), [
    ("link", "missing declared code"),
    ("data", "missing declared data"),
    ("code-scaffold", "missing declared code"),
    ("traversal-mode", "Cannot traverse restored directory"),
    ("removed-code", "missing required code"),
    ("escape", "steps outside the selected home"),
])
async def test_account_import_refuses_unverified_application_paths(tmp_path, monkeypatch, problem, message):
    archive, db_relative = await _export_parent_link_account(tmp_path, monkeypatch)
    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    if problem == "link":
        _remove_archive_resource(manifest, members, "entry points/jump")
        del manifest["entries"]["entry points"]
    elif problem == "data":
        _remove_archive_resource(manifest, members, "project files/demo.data")
    elif problem == "code-scaffold":
        root = manifest["roots"].index("project files/demo")
        manifest["roots"][root] = "project files/demo/marker.txt"
    elif problem == "traversal-mode":
        manifest["entries"]["project files/nested"]["mode"] = 0o600
    elif problem == "removed-code":
        _remove_archive_resource(manifest, members, "project files/demo")
        manifest["applications"]["demo"]["code"] = None
    else:
        source_home = Path(manifest["source_home"])
        escaped = source_home / "entry points" / ".." / ".." / source_home.name / "entry points" / "jump" / ".." / "demo"
        _set_archived_application_address(manifest, members, db_relative, str(escaped))
    modified = tmp_path / "incomplete.zip"
    _write_modified_archive(modified, manifest, members)

    target_home = tmp_path / "unrelated host"
    decoy = target_home / "project files" / "demo.data" if problem == "data" else target_home / "entry points" / "demo"
    decoy.mkdir(parents=True)
    (decoy / "keep.txt").write_text("unrelated")
    if problem == "link":
        (decoy.parent / "jump").mkdir()
    with pytest.raises(ValueError, match=message):
        import_account(modified, home=target_home)
    assert (decoy / "keep.txt").read_text() == "unrelated"
    assert not (target_home / db_relative).exists()
    assert not (target_home / db_relative.parent / (db_relative.name + ".import.env")).exists()


@pytest.mark.parametrize(("removed", "metrics"), [
    ("orphan", "orphan.data"), ("orphan", "orphan.runtime"),
    ("orphan-wal", "orphan"), ("orphan-shm", "orphan"), ("orphan-journal", "orphan"),
])
async def test_import_checks_metrics_after_target_completes_missing_traversal(tmp_path, monkeypatch, removed, metrics):
    archive, db_relative = await _export_parent_link_account(
        tmp_path, monkeypatch, db_in_project=True, removed_app=removed,
    )
    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    reserved = db_relative.with_name(metrics)
    manifest["config"]["metrics_db_path"] = str(Path(manifest["source_home"]) / reserved)
    modified = tmp_path / "mixed.zip"
    _write_modified_archive(modified, manifest, members)
    # The reserved address must also remain safe if bridge appears after import.
    empty = tmp_path / "empty"
    with pytest.raises(ValueError, match="metrics"):
        import_account(modified, home=empty)
    assert not (empty / db_relative).exists()
    target = tmp_path / "target"
    bridge = target / "bridge"
    bridge.mkdir(parents=True)
    keep = bridge / "keep"
    keep.write_text("untouched")
    with pytest.raises(ValueError, match="metrics"):
        import_account(modified, home=target)
    assert keep.read_text() == "untouched"
    assert not (target / db_relative).exists()
    assert not (target / reserved).exists()
    assert not (target / "users").exists()
    assert not (target / "entry points").exists()
    restored = import_account(archive, home=target)
    assert Path(restored.db_path) == target / db_relative
    assert keep.read_text() == "untouched"


async def test_import_refuses_metrics_at_resolved_absent_app_directory(tmp_path, monkeypatch):
    archive, db_relative = await _export_parent_link_account(
        tmp_path, monkeypatch, include_data=False, db_in_project=True,
    )
    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    # The absent data directory uses entry points/jump/../demo.data.
    physical = db_relative.with_name("demo.data")
    manifest["config"]["metrics_db_path"] = str(Path(manifest["source_home"]) / physical)
    modified = tmp_path / "mixed.zip"
    _write_modified_archive(modified, manifest, members)
    target = tmp_path / "refused"
    with pytest.raises(ValueError, match="metrics"):
        import_account(modified, home=target)
    assert not target.exists()
    restored = import_account(archive, home=target)
    assert Path(restored.db_path) == target / db_relative
    assert not (target / physical).exists()


@pytest.mark.parametrize("stored_suffix", ["", "/."])
async def test_account_import_refuses_existing_data_at_an_absent_application_resource(tmp_path, monkeypatch, stored_suffix):
    archive, db_relative = await _export_parent_link_account(tmp_path, monkeypatch, include_data=False)
    if stored_suffix:
        with zipfile.ZipFile(archive) as package:
            members = {name: package.read(name) for name in package.namelist()}
        manifest = json.loads(members["manifest.json"])
        stored = Path(manifest["source_home"]) / "entry points" / "jump" / ".." / "demo"
        _set_archived_application_address(manifest, members, db_relative, str(stored) + stored_suffix)
        archive = tmp_path / "stored-suffix.zip"
        _write_modified_archive(archive, manifest, members)
    empty_home = tmp_path / "empty user"
    import_account(archive, home=empty_home)
    assert (empty_home / "project files" / "demo").is_dir()
    assert not (empty_home / "project files" / "demo.data").exists()

    target_home = tmp_path / "existing user"
    existing_data = target_home / "project files" / "demo.data"
    existing_data.mkdir(parents=True)
    (existing_data / "keep.txt").write_text("unrelated")
    with pytest.raises(ValueError, match="Undeclared application path already exists"):
        import_account(archive, home=target_home)
    assert (existing_data / "keep.txt").read_text() == "unrelated"
    assert not (target_home / db_relative).exists()


async def test_account_import_reuses_shared_parent_of_key_and_application_link(tmp_path, monkeypatch):
    archive, _ = await _export_parent_link_account(tmp_path, monkeypatch, key_in_traversal=True)
    target_home = tmp_path / "new user"
    shared = target_home / "project files" / "nested"
    shared.mkdir(parents=True)
    (shared / "keep.txt").write_text("unrelated target file")
    copied = import_account(archive, home=target_home)

    jump = target_home / "entry points" / "jump"
    assert jump.resolve() == shared
    assert Path(copied.master_key_file) == shared / "master.key"
    assert {child.name for child in shared.iterdir()} == {"master.key", "keep.txt"}
    assert (shared / "keep.txt").read_text() == "unrelated target file"
    assert (jump / ".." / "demo" / "marker.txt").read_text() == "declared code"


@pytest.mark.parametrize("layout", [
    "retained-link", "generated-environment", "shared-parent", "undeclared-parent-link", "occupied-data",
])
async def test_account_transfer_checks_paths_after_application_files_were_removed(tmp_path, monkeypatch, layout):
    source_home = tmp_path / "old user"
    config, _ = installation_settings(source_home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    if layout == "retained-link":
        directory = source_home / "project files" / "parent" / "nested"
        directory.mkdir(parents=True)
        (source_home / "jump").symlink_to(directory, target_is_directory=True)
        stored = source_home / "jump" / ".." / ".." / "demo"
    elif layout == "generated-environment":
        stored = Path(config.db_path + ".import.env")
    else:
        stored = source_home / "projects" / "demo"
        stored.parent.mkdir()
    deletion = {"phase": "files", "keep_files": False, "error": "unfinished cleanup"}
    database = Database(config.db_path)
    await database.initialize()
    seed_writer_coverage(config.db_path)
    try:
        owner, _ = await create_account(database)
        await database.save_application(app_id="removed", name="Removed", app_dir=str(stored), status="ready",
                                        created_at="time", updated_at="time", user_id=owner["id"])
        await database.set_application_deletion("removed", deletion)
    finally:
        await database.close()
    archive = tmp_path / "removed.zip"
    export_account(config, owner["id"], archive, home=source_home)

    target_home = tmp_path / "new user"
    restored_address = target_home / stored.relative_to(source_home)
    if layout in {"shared-parent", "undeclared-parent-link", "occupied-data"}:
        target_home.mkdir()
        projects = target_home / "projects"
        if layout == "undeclared-parent-link":
            other = target_home / "other"
            other.mkdir()
            projects.symlink_to(other, target_is_directory=True)
        else:
            projects.mkdir()
        (projects / "keep.txt").write_text("unrelated target file")
        if layout == "occupied-data":
            Path(data_dir_for(str(restored_address))).mkdir()
    if layout in {"generated-environment", "undeclared-parent-link", "occupied-data"}:
        with pytest.raises(ValueError, match="Undeclared application path already exists"):
            import_account(archive, home=target_home)
        if layout != "generated-environment":
            assert (target_home / "projects" / "keep.txt").read_text() == "unrelated target file"
        assert not restored_address.exists()
        assert not (target_home / Path(config.db_path).relative_to(source_home)).exists()
        return

    restored = import_account(archive, home=target_home)
    copied = Database(restored.db_path)
    await copied.initialize()
    try:
        row = await copied.get_application("removed")
        assert row is not None and row["deletion"] == deletion
        assert row["app_dir"] == str(restored_address)
        if layout == "retained-link":
            assert (target_home / "jump").resolve(strict=True) == target_home / "project files" / "parent" / "nested"
        else:
            assert list(restored_address.parent.iterdir()) == [restored_address.parent / "keep.txt"]
            assert (restored_address.parent / "keep.txt").read_text() == "unrelated target file"
        assert not restored_address.exists()
        assert not Path(data_dir_for(str(restored_address))).exists()
        assert not Path(runtime_dir_for(str(restored_address))).exists()
    finally:
        await copied.close()


async def test_account_export_refuses_runtime_used_as_a_traversal_directory(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="runtime exclusion .* traversal directory"):
        await _export_parent_link_account(tmp_path, monkeypatch, runtime_link=True)
    assert not (tmp_path / "account.zip").exists()


@pytest.mark.parametrize("outcome", ["delete", "retry", "keep"])
async def test_transferred_shared_link_chain_preserves_other_application_and_cleanup_retry(tmp_path, monkeypatch, outcome):
    home = tmp_path / "source"
    home.mkdir()
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    seed_writer_coverage(config.db_path)
    owner, _ = await create_account(database)
    root = Path(config.users_root) / owner["id"] / "applications"
    actual = root / "actual"
    actual.mkdir(parents=True)
    inner, outer = root / "inner", root / "outer"
    inner.symlink_to(actual, target_is_directory=True)
    outer.symlink_to(inner, target_is_directory=True)
    for name in ("selected", "other"):
        stored = outer / name
        for suffix in ("", ".data", ".runtime"):
            directory = Path(str(stored) + suffix)
            directory.mkdir()
            (directory / "original.txt").write_text(name + suffix)
        await database.save_application(app_id=name, name=name, app_dir=str(stored), status="ready",
                                        created_at="time", updated_at="time", user_id=owner["id"])
    await database.close()
    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    target = tmp_path / "restored"
    restored = import_account(archive, home=target)
    imported_root = target / root.relative_to(home)
    imported_inner, imported_outer = imported_root / "inner", imported_root / "outer"
    # Import may flatten aliases. Reintroduce the equivalent chain to exercise
    # effect-time interpretation rather than relying on an export-time plan.
    imported_outer.unlink()
    imported_outer.symlink_to(imported_inner, target_is_directory=True)
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    copied = Database(restored.db_path)
    await copied.initialize()
    manager = SessionManager()
    await manager.initialize(copied)
    applications = ApplicationManager()
    applications.bind(manager, copied)
    selected = imported_outer / "selected"
    data = Path(data_dir_for(str(selected))).resolve()
    try:
        if outcome == "retry":
            remove = shutil.rmtree

            def fail_data(path, *args, **kwargs):
                if Path(path) == data:
                    raise PermissionError("selected data is locked")
                return remove(path, *args, **kwargs)

            with monkeypatch.context() as faults:
                faults.setattr(shutil, "rmtree", fail_data)
                with pytest.raises(ApplicationError, match="locked"):
                    await applications.delete_application("selected")
            assert (await copied.get_application("selected"))["deletion"]["phase"] == "files"
            assert not selected.exists() and (data / "original.txt").read_text() == "selected.data"
        await applications.delete_application("selected", keep_files=outcome == "keep")
        assert await copied.get_application("selected") is None
        assert imported_inner.is_symlink() and imported_outer.is_symlink()
        assert (imported_outer / "other" / "original.txt").read_text() == "other"
        assert (Path(str(imported_outer / "other") + ".data") / "original.txt").read_text() == "other.data"
        assert not Path(str(imported_outer / "other") + ".runtime").exists()
        assert selected.exists() is (outcome == "keep")
        assert data.exists() is (outcome == "keep")
    finally:
        applications.shutdown()
        await manager.close_session_owners()
        await copied.close()


def _inject_app_file(manifest, members, relative_path: str, raw: bytes = b"smuggled", *, add_root: bool = False):
    rel = Path(relative_path)
    for parent in reversed(rel.parents):
        if str(parent) != "." and parent.as_posix() not in manifest["entries"]:
            manifest["entries"][parent.as_posix()] = {"kind": "directory", "mode": 0o700}
    manifest["entries"][relative_path] = {
        "kind": "file", "mode": 0o600, "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    members["files/" + relative_path] = raw
    if add_root and relative_path not in manifest["roots"]:
        manifest["roots"].append(relative_path)


def _inject_app_symlink(manifest, relative_path: str, target: str, *, add_root: bool = False):
    rel = Path(relative_path)
    for parent in reversed(rel.parents):
        if str(parent) != "." and parent.as_posix() not in manifest["entries"]:
            manifest["entries"][parent.as_posix()] = {"kind": "directory", "mode": 0o700}
    manifest["entries"][relative_path] = {"kind": "symlink", "target": target}
    if add_root and relative_path not in manifest["roots"]:
        manifest["roots"].append(relative_path)


@pytest.mark.parametrize("destination", ["users/other/workspace", "users"])
async def test_application_data_cannot_claim_other_accounts(tmp_path, monkeypatch, destination):
    archive, _ = await _export_parent_link_account(tmp_path, monkeypatch, include_data=False)
    with zipfile.ZipFile(archive) as package:
        manifest = json.loads(package.read("manifest.json"))
    home = Path(manifest["source_home"])
    original = home / "users/other/workspace/other.txt"
    original.parent.mkdir(parents=True)
    original.write_text("other account")
    (home / "project files/demo.data").symlink_to(home / destination, target_is_directory=True)
    rejected = tmp_path / "rejected.zip"
    with pytest.raises(ValueError, match="outside the selected account"):
        export_account(settings, manifest["user_id"], rejected, home=home)
    assert original.read_text() == "other account"
    assert not rejected.exists()


@pytest.mark.parametrize("destination", ["users/other/workspace", "users"])
async def test_account_import_rejects_cross_account_app_data(tmp_path, monkeypatch, destination):
    archive, _ = await _export_parent_link_account(tmp_path, monkeypatch, include_data=False)
    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    _inject_app_file(manifest, members, "users/other/workspace/other.txt")
    _inject_app_symlink(manifest, "project files/demo.data", destination, add_root=True)
    manifest["applications"]["demo"]["data"] = destination
    if destination == "users":
        manifest["roots"].remove("users/" + manifest["user_id"])
    manifest["roots"].append(destination)
    modified = tmp_path / "cross-account.zip"
    _write_modified_archive(modified, manifest, members)
    target = tmp_path / "target"
    with pytest.raises(ValueError, match="outside the selected account"):
        import_account(modified, home=target)
    assert not target.exists()


@pytest.mark.parametrize("case", [
    "users-parent-root",
    "project-files-root",
    "entry-points-root",
    "nested-traversal-root",
    "entry-points-sibling",
    "traversal-nested-sibling",
    "traversal-nested-sibling-no-key",
])
async def test_account_import_rejects_overbroad_roots_and_traversal_siblings(tmp_path, monkeypatch, case):
    key_in_traversal = case in {"nested-traversal-root", "traversal-nested-sibling"}
    archive, db_relative = await _export_parent_link_account(
        tmp_path, monkeypatch, key_in_traversal=key_in_traversal,
    )
    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    if case == "users-parent-root":
        account_root = next(r for r in manifest["roots"] if r.startswith("users/"))
        manifest["roots"] = ["users" if r == account_root else r for r in manifest["roots"]]
    elif case == "project-files-root":
        manifest["roots"] = [r for r in manifest["roots"] if not r.startswith("project files/")]
        manifest["roots"].append("project files")
    elif case == "entry-points-root":
        manifest["roots"] = [r for r in manifest["roots"] if r != "entry points/jump"]
        manifest["roots"].append("entry points")
    elif case == "nested-traversal-root":
        manifest["roots"] = [
            "project files/nested" if r == "project files/nested/master.key" else r
            for r in manifest["roots"]
        ]
    elif case == "entry-points-sibling":
        _inject_app_file(manifest, members, "entry points/smuggled.txt", b"sibling")
    else:
        _inject_app_file(manifest, members, "project files/nested/smuggled.txt", b"sibling")
    modified = tmp_path / f"overbroad-{case}.zip"
    _write_modified_archive(modified, manifest, members)
    target = tmp_path / "target"
    with pytest.raises(ValueError):
        import_account(modified, home=target)
    assert not (target / db_relative).exists()
    assert not target.exists()


@pytest.mark.parametrize("case", [
    "internal-runtime-dir",
    "internal-runtime-symlink",
    "external-runtime-symlink",
    "app-code-marker",
    "app-data-marker",
    "runtime-under-shared-parent",
    "runtime-overlaps-required",
])
async def test_account_import_rejects_smuggled_runtime_and_marker(tmp_path, monkeypatch, case):
    if case in {"internal-runtime-dir", "internal-runtime-symlink"}:
        archive, db_relative = await _export_parent_link_account(tmp_path, monkeypatch, external=False)
    elif case in {"runtime-under-shared-parent", "runtime-overlaps-required"}:
        home = tmp_path / "old user"
        config, _ = installation_settings(home)
        for name, value in config.model_dump().items():
            monkeypatch.setattr(settings, name, value)
        database = Database(config.db_path)
        await database.initialize()
        seed_writer_coverage(config.db_path)
        try:
            owner, _ = await create_account(database)
            actual = home / "project files"
            nested = actual / "nested"
            nested.mkdir(parents=True)
            (home / "entry points").mkdir()
            (home / "entry points" / "jump").symlink_to(nested, target_is_directory=True)
            demo = actual / "demo"
            demo.mkdir()
            (demo / "marker.txt").write_text("code")
            other = actual / "other"
            other.mkdir()
            (other / "marker.txt").write_text("other")
            await database.save_application(
                app_id="demo", name="Demo", app_dir=str(home / "entry points" / "jump" / ".." / "demo"),
                status="ready", created_at="time", updated_at="time", user_id=owner["id"],
            )
            await database.save_application(
                app_id="other", name="Other", app_dir=str(other),
                status="ready", created_at="time", updated_at="time", user_id=owner["id"],
            )
        finally:
            await database.close()
        archive = tmp_path / "account.zip"
        export_account(config, owner["id"], archive, home=home)
        db_relative = Path(config.db_path).relative_to(home)
    else:
        archive, db_relative = await _export_parent_link_account(tmp_path, monkeypatch, external=True)

    with zipfile.ZipFile(archive) as package:
        members = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(members["manifest.json"])
    if case == "internal-runtime-dir":
        account_root = next(r for r in manifest["roots"] if r.startswith("users/"))
        _inject_app_file(manifest, members, f"{account_root}/applications/actual/demo.runtime/evil.txt", b"rt")
    elif case == "internal-runtime-symlink":
        account_root = next(r for r in manifest["roots"] if r.startswith("users/"))
        _inject_app_file(manifest, members, f"{account_root}/shared-target/evil.txt", b"rt")
        _inject_app_symlink(manifest, f"{account_root}/applications/actual/demo.runtime", f"{account_root}/shared-target")
    elif case == "external-runtime-symlink":
        _inject_app_file(manifest, members, "project files/runtime-target/evil.txt", b"rt", add_root=True)
        _inject_app_symlink(manifest, "project files/demo.runtime", "project files/runtime-target", add_root=True)
    elif case == "app-code-marker":
        _inject_app_file(manifest, members, "project files/demo/.octopus-installation", b"marker")
    elif case == "app-data-marker":
        _inject_app_file(manifest, members, "project files/demo.data/.octopus-installation", b"marker")
    elif case == "runtime-under-shared-parent":
        # Point other.runtime to project files/nested, which demo traverses.
        _inject_app_symlink(manifest, "project files/other.runtime", "project files/nested", add_root=True)
    else:
        # Point other.runtime to project files/demo, which is demo's required code.
        _inject_app_symlink(manifest, "project files/other.runtime", "project files/demo", add_root=True)
    modified = tmp_path / f"smuggled-{case}.zip"
    _write_modified_archive(modified, manifest, members)
    target = tmp_path / "target"
    with pytest.raises(ValueError):
        import_account(modified, home=target)
    assert not (target / db_relative).exists()
    assert not target.exists()


@pytest.mark.parametrize("route", ["external", "foreign-link", "foreign-traversal"])
async def test_account_transfer_checks_multi_hop_external_app_links(tmp_path, monkeypatch, route):
    home = tmp_path / "source"
    home.mkdir()
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    seed_writer_coverage(config.db_path)
    try:
        owner, _ = await create_account(database)
        actual = home / "actual-apps" / "demo"
        actual.mkdir(parents=True)
        (actual / "index.html").write_text("multi-hop code")
        data = home / "actual-apps" / "demo.data"
        data.mkdir()
        (data / "state.txt").write_text("multi-hop data")
        inner = home / "links" / "inner"
        outer = home / "links" / "outer"
        outer.parent.mkdir(parents=True)
        other = Path(config.users_root) / "other"
        if route == "foreign-link":
            inner = other / "inner"
            inner.parent.mkdir(parents=True)
        destination = actual.parent
        if route == "foreign-traversal":
            other.mkdir(parents=True)
            destination = other / ".." / ".." / actual.parent.name
        inner.symlink_to(destination, target_is_directory=True)
        outer.symlink_to(inner, target_is_directory=True)
        stored = outer / "demo"
        await database.save_application(
            app_id="demo", name="Demo", app_dir=str(stored), status="ready",
            created_at="time", updated_at="time", user_id=owner["id"],
        )
    finally:
        await database.close()
    archive = tmp_path / "multi-hop.zip"
    if route != "external":
        assert stored.resolve(strict=True) == actual
        with pytest.raises(ValueError, match="outside the selected account"):
            export_account(config, owner["id"], archive, home=home)
        assert not archive.exists()
        assert outer.is_symlink() and inner.is_symlink()
        assert (data / "state.txt").read_text() == "multi-hop data"
        return
    export_account(config, owner["id"], archive, home=home)
    target = tmp_path / "target"
    restored = import_account(archive, home=target)
    restored_app = target / stored.relative_to(home)
    assert (restored_app / "index.html").read_text() == "multi-hop code"
    assert (Path(data_dir_for(str(restored_app))) / "state.txt").read_text() == "multi-hop data"
    copied = Database(restored.db_path)
    await copied.initialize()
    try:
        assert (await copied.get_application("demo"))["app_dir"] == str(restored_app)
    finally:
        await copied.close()
