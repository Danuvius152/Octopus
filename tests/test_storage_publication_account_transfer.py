"""Account export and import preserve selected storage and respect host path ownership."""

import json
import shutil
import sqlite3
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from server.crypto import master_key
from server.database import Database
from server.db.portability import snapshot_account
from server.db.schema import CURRENT_VERSION
from server.db.tool_grants import ToolGrant
from server.portability import export_account, import_account
from server.service_installation import InstallationError, InstallationOwner
from server.storage_verification import verify_main, verify_storage
from tests.accounts import create_account
from tests.storage_publication_support import admit_periodic_schedule
from tests.storage_publication_support import installation as installation


@pytest.mark.parametrize("late", [False, True])
async def test_export_checks_other_accounts_registered_metrics_overlap(installation, tmp_path, late):
    from server.monitor.files import installed_metrics_path

    database = Database(installation.db_path)
    await database.initialize()
    home = Path(installation.db_path).parent
    reserved = installation.metrics_db_path + "-wal"
    try:
        owner, = await database.list_users()
        neighbor, _ = await create_account(database, username="neighbor")
        await database.save_application(app_id="neighbor-app", name="Neighbor", app_dir=(
            str(home / "separate") if late else reserved
        ), status="ready", created_at="time", updated_at="time", user_id=neighbor["id"])
    finally:
        await database.close()

    @contextmanager
    def pause():
        assert late
        with closing(sqlite3.connect(installation.db_path)) as db, db:
            db.execute("UPDATE applications SET app_dir=? WHERE id='neighbor-app'", (reserved,))
        yield

    archive = tmp_path / "refused.zip"
    with pytest.raises(ValueError, match="metrics"):
        export_account(installation, owner["id"], archive, home=home, pause=pause())
    with pytest.raises(ValueError, match="metrics"):
        installed_metrics_path(installation)
    assert not archive.exists()
    assert not Path(reserved).exists()


def test_account_transfer_keeps_metrics_local_and_refuses_aliases(installation, tmp_path):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    account = Path(installation.users_root) / user
    legacy = account / "codex"
    legacy.mkdir()
    (legacy / "state").write_text("local only")
    (account / "keep.txt").write_text("ordinary")
    archive = tmp_path / "account.zip"
    metrics = Path(installation.metrics_db_path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        file = home / (metrics.name + suffix)
        file.write_bytes(b"instance only")
        alias = account / "alias"
        alias.hardlink_to(file)
        with pytest.raises(ValueError, match="metrics"):
            export_account(installation, user, archive, home=home)
        assert not archive.exists()
        alias.unlink()

    alias.symlink_to(metrics)
    with pytest.raises(ValueError, match="metrics"):
        export_account(installation, user, archive, home=home)
    assert not archive.exists()
    alias.unlink()

    export_account(installation, user, archive, home=home)
    restored = import_account(archive, home=tmp_path / "target")
    assert (Path(restored.users_root) / user / "keep.txt").read_text() == "ordinary"
    assert not (Path(restored.users_root) / user / "codex").exists()
    assert (legacy / "state").read_text() == "local only"
    assert not list((tmp_path / "target").rglob(metrics.name + "*"))
    assert metrics.read_bytes() == b"instance only"


@pytest.mark.parametrize("location", ["account", "other", "master_key_file", "db_path"])
def test_export_refuses_mixed_metrics_layout(installation, tmp_path, location):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    if location in {"account", "other"}:
        root = Path(installation.users_root) / user if location == "account" else home / "other"
        installation.metrics_db_path = str(root / "metrics.db")
    else:
        installation.metrics_db_path = getattr(installation, location)
    archive = tmp_path / "mixed.zip"
    with pytest.raises(ValueError, match="metrics"):
        export_account(installation, user, archive, home=home)
    assert not archive.exists()


@pytest.mark.parametrize("setting", ["db_path", "metrics_db_path"])
def test_export_refuses_database_path_through_file(installation, tmp_path, setting):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    blocker = home / "ordinary"
    blocker.write_text("ordinary")
    path = blocker / ".." / Path(getattr(installation, setting)).name
    setattr(installation, setting, str(path))
    archive = tmp_path / "account.zip"

    @contextmanager
    def pause():
        pytest.fail("Invalid database paths must be rejected before pausing")
        yield

    with pytest.raises(NotADirectoryError):
        export_account(installation, user, archive, home=home, pause=pause())
    assert not archive.exists() and blocker.read_text() == "ordinary"


def test_export_rejects_broken_metrics_sidecar_without_following_it(installation, tmp_path):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    account = Path(installation.users_root) / user
    (account / "keep.txt").write_text("ordinary")
    metrics = Path(installation.metrics_db_path)
    metrics.write_bytes(b"instance only")
    wal = metrics.with_name("metrics.db-wal")
    wal.symlink_to(metrics / "not-a-directory")
    with pytest.raises(NotADirectoryError):
        wal.stat()

    archive = tmp_path / "account.zip"
    with pytest.raises(ValueError, match="metrics"):
        export_account(installation, user, archive, home=home)
    assert not archive.exists()
    assert wal.is_symlink() and metrics.read_bytes() == b"instance only"
    wal.unlink()
    export_account(installation, user, archive, home=home)
    restored = import_account(archive, home=tmp_path / "target")
    assert (Path(restored.users_root) / user / "keep.txt").read_text() == "ordinary"
    assert not Path(restored.metrics_db_path).exists()


def test_export_refuses_unverifiable_external_metrics_sidecar(installation, tmp_path, monkeypatch):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    wal = Path(installation.metrics_db_path + "-wal")
    wal.write_bytes(b"instance only")
    original = Path.lstat

    def deny_sidecar(path, *args, **kwargs):
        if path == wal:
            raise PermissionError("metrics sidecar inaccessible")
        return original(path, *args, **kwargs)

    archive = tmp_path / "account.zip"
    monkeypatch.setattr(Path, "lstat", deny_sidecar)
    with pytest.raises(PermissionError, match="metrics sidecar inaccessible"):
        export_account(installation, user, archive, home=home)
    assert not archive.exists() and wal.read_bytes() == b"instance only"


@pytest.mark.parametrize("timing", ["preflight", "after-lock"])
def test_import_checks_external_metrics_target_before_publication(installation, tmp_path, monkeypatch, timing):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    archive = tmp_path / "account.zip"
    export_account(installation, user, archive, home=home)
    acquire = InstallationOwner.acquire_offline
    for suffix in ("", "-wal", "-shm", "-journal"):
        target = tmp_path / ("target" + suffix)
        occupied = target / ("metrics.db" + suffix)
        occupied.parent.mkdir(parents=True)

        def enter(owner, path=occupied):
            if timing == "preflight":
                pytest.fail("preflight must reject before taking the installation lock")
            acquire(owner)
            path.write_bytes(b"old instance")

        if timing == "preflight":
            occupied.write_bytes(b"old instance")
        with monkeypatch.context() as patch:
            patch.setattr(InstallationOwner, "acquire_offline", enter)
            with pytest.raises(ValueError, match="metrics"):
                import_account(archive, home=target)
        assert occupied.read_bytes() == b"old instance"
        assert not (target / "users").exists() and not (target / "main.db.import.env").exists()
        assert not (target / "main.db").exists()
    fresh = import_account(archive, home=tmp_path / "fresh")
    assert not Path(fresh.metrics_db_path).exists()


def test_import_rechecks_home_against_offline_owner(installation, tmp_path, monkeypatch):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    archive = tmp_path / "account.zip"
    export_account(installation, user, archive, home=home)
    left, right, route = (tmp_path / name for name in ("left", "right", "route"))
    (left / "target").mkdir(parents=True)
    (right / "target").mkdir(parents=True)
    route.symlink_to(left)
    usage = shutil.disk_usage

    def redirect(path):
        route.unlink()
        route.symlink_to(right)
        return usage(path)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "disk_usage", redirect)
        with pytest.raises(ValueError, match="Target home"):
            import_account(archive, home=route / "target")
    for root in (left, right):
        for name in ("main.db", "main.db.import.env", "users"):
            assert not (root / "target" / name).exists()
    restored = import_account(archive, home=route / "target")
    assert Path(restored.db_path).samefile(right / "target/main.db")


@pytest.mark.parametrize("rollback", [False, True])
def test_import_stays_on_physical_home_after_final_check(installation, tmp_path, monkeypatch, rollback):
    from server import portability

    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    archive = tmp_path / "account.zip"
    export_account(installation, user, archive, home=home)
    left, right, route = (tmp_path / name for name in ("left", "right", "route"))
    target = left / "target"
    other = right / "target"
    target.mkdir(parents=True)
    other.mkdir(parents=True)
    (other / "main.db").write_bytes(b"unrelated")
    route.symlink_to(left)
    sync = portability._sync_directory

    def redirect(path):
        sync(path)
        if (target / "main.db.importing").exists() and route.resolve() == left:
            if rollback and not (target / "main.db").exists():
                return
            route.unlink()
            route.symlink_to(right)
            if rollback:
                raise OSError("publication interrupted")

    monkeypatch.setattr(portability, "_sync_directory", redirect)
    if rollback:
        with pytest.raises(OSError, match="publication interrupted"):
            import_account(archive, home=route / "target")
        assert not (target / "main.db").exists()
        assert not (target / "users").exists()
    else:
        restored = import_account(archive, home=route / "target")
        assert Path(restored.db_path).samefile(target / "main.db")
        assert Path(restored.metrics_db_path).is_relative_to(target)
    assert route.resolve() == right
    assert not (target / "main.db.importing").exists()
    assert not list(target.glob(".octopus-import-*"))
    assert list(other.iterdir()) == [other / "main.db"]
    assert (other / "main.db").read_bytes() == b"unrelated"


def test_import_rejects_mixed_metrics_or_control_paths(installation, tmp_path):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as db:
        user, = db.execute("SELECT id FROM users").fetchone()
    account = Path(installation.users_root) / user
    archive = tmp_path / "account.zip"
    export_account(installation, user, archive, home=home)
    with zipfile.ZipFile(archive) as original:
        for directory in ("workspace", ".owner", ".importing", ".import.env", ".installation", ".service.json"):
            manifest = json.loads(original.read("manifest.json"))
            manifest["config"]["metrics_db_path"] = (
                installation.db_path + directory if directory.startswith(".") else str(account / directory / "metrics.db")
            )
            altered = tmp_path / f"{directory}.zip"
            with zipfile.ZipFile(altered, "w") as package:
                package.writestr("manifest.json", json.dumps(manifest))
                for name in original.namelist():
                    if name != "manifest.json":
                        package.writestr(name, original.read(name))
            with pytest.raises(ValueError, match="metrics"):
                import_account(altered, home=tmp_path / directory)
            assert not (tmp_path / directory).exists()


@pytest.mark.parametrize(("field", "assignment"), [
    ("mcp_servers", "'null'"),
    ("description", "CAST(X'736563726574FF' AS TEXT)"),
])
async def test_account_export_checks_only_its_selected_agent_configuration(installation, tmp_path, field, assignment):
    database = Database(installation.db_path)
    await database.initialize()
    try:
        neighbor, _ = await create_account(database, username="neighbor")
        agent = await database.get_system_agent(neighbor["id"])
    finally:
        await database.close()
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        owner, = stored.execute("SELECT user_id FROM sessions WHERE id='original'").fetchone()
        stored.execute(f"UPDATE agents SET {field}={assignment} WHERE id=?", (agent["id"],))
        stored.execute("UPDATE sessions SET origin='' WHERE id='original'")
    message = f"Agent {agent['id']}: invalid configuration field {field}"
    with pytest.raises(RuntimeError, match=message):
        verify_storage(installation)
    good_archive = tmp_path / "good.zip"
    export_account(installation, owner, good_archive, home=path.parent)
    restored = import_account(good_archive, home=tmp_path / "target")
    with closing(sqlite3.connect(restored.db_path)) as copied:
        assert copied.execute("SELECT id FROM users").fetchall() == [(owner,)]
        assert copied.execute("SELECT user_id FROM agents").fetchall() == [(owner,)]
        assert copied.execute("SELECT id FROM sessions").fetchall() == []
    bad_archive = tmp_path / "bad.zip"
    with pytest.raises(RuntimeError, match=message) as refused:
        export_account(installation, neighbor["id"], bad_archive, home=path.parent)
    assert str(refused.value) == message
    assert not bad_archive.exists()


@pytest.mark.parametrize(("damage", "diagnostic"), [
    ("revision", "context settings revision"),
    ("relationship", "relationships"),
])
async def test_account_export_retains_existing_full_database_checks(installation, tmp_path, damage, diagnostic):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
        stored.execute("""INSERT INTO agents(user_id,id,name,created_at,updated_at)
                          VALUES('adjacent','neighbor','Neighbor','time','time')""")
        if damage == "revision":
            stored.execute("UPDATE agents SET context_settings_revision=-1 WHERE id='neighbor'")
        else:
            stored.execute("INSERT INTO agent_connectors VALUES('neighbor','missing-installation')")
    archive = tmp_path / "refused.zip"
    with pytest.raises(RuntimeError, match=diagnostic):
        export_account(installation, owner, archive, home=path.parent)
    assert not archive.exists()


async def test_full_database_backup_preserves_ignored_proof_while_account_transfer_excludes_chats(installation, tmp_path):
    baseline = '{"version":1,"paths":["private/existing"]}'
    path = Path(installation.db_path)
    database = Database(str(path))
    await database.initialize()
    try:
        fire = await admit_periodic_schedule(database, tmp_path)
    finally:
        await database.close()
    with closing(sqlite3.connect(path)) as source, source:
        source.execute('UPDATE messages SET git_ignored_baseline=?', (baseline,))
        source.execute("""INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata)
            VALUES ('schedule-carrier',1,'tool','tool_use','{}',?)""",
                       (json.dumps({"request_id": fire.request_id, "attempt_id": "attempt", "tool_call_id": "test-tool"}),))
    backup = tmp_path / 'full-backup.db'
    transfer = tmp_path / 'account.db'
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
        source.row_factory = sqlite3.Row
        owner = source.execute('SELECT id FROM users').fetchone()[0]
        snapshot_account(source, transfer, owner, key=master_key())
    with closing(sqlite3.connect(backup)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute("SELECT git_ignored_baseline FROM messages WHERE session_id='original'").fetchall() == [(baseline,)]
        assert reader.execute("SELECT active_fire_id FROM schedules WHERE id='plan'").fetchone() == (fire.fire_id,)
        assert reader.execute("SELECT request_id FROM client_submissions WHERE session_id='schedule-carrier'").fetchone() == (fire.request_id,)
        assert reader.execute("SELECT 1 FROM message_runtime_relations WHERE session_id='schedule-carrier'").fetchone()
    with closing(sqlite3.connect(transfer)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute('SELECT * FROM messages').fetchall() == []
        assert reader.execute('SELECT * FROM sessions').fetchall() == []
        assert reader.execute('SELECT * FROM schedules').fetchall() == []
        assert reader.execute('SELECT * FROM client_submissions').fetchall() == []
        assert reader.execute('SELECT * FROM message_runtime_relations').fetchall() == []
        assert reader.execute('SELECT * FROM message_relation_command_events').fetchall() == []
        assert reader.execute('SELECT writing,dirty,working_id FROM message_relation_integrity').fetchall() == [(0, 0, None)]
        assert reader.execute('SELECT id FROM users').fetchall() == [(owner,)]


async def test_account_transfer_preserves_retired_reports_and_restricted_agents(installation, tmp_path):
    source = Path(installation.db_path)
    rule = "mcp__research__deep_research"
    prompt = "My /research notes 原文"
    with closing(sqlite3.connect(source)) as stored, stored:
        owner, agent = stored.execute("SELECT user_id,id FROM agents WHERE is_system=1").fetchone()
        stored.execute("""UPDATE agents SET mcp_servers='["ask"]', tool_allow=?, system_prompt=?
                          WHERE id=?""", (rule, prompt, agent))
        stored.execute("""INSERT INTO agents(user_id,id,name,mcp_servers,created_at,updated_at)
                          VALUES(?,'empty','No tools','[]','time','time')""", (owner,))
    reports = Path(installation.users_root) / owner / "research"
    assert not reports.exists()
    material = {
        "job.md": "# 原始报告\r\n".encode(),
        "job/evidence.json": b'{"sources": [1, 2]}\n',
        "failed/synthesis-failure.json": b'{"failed": true}',
    }
    for name, data in material.items():
        path = reports / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o600)
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=source.parent)
    target = import_account(archive, home=tmp_path / "destination")
    restored = Path(target.users_root) / owner / "research"
    for name, data in material.items():
        assert (reports / name).read_bytes() == (restored / name).read_bytes() == data
        assert (restored / name).stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(target.db_path)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute("SELECT id FROM users").fetchall() == [(owner,)]
        for table in ("sessions", "messages", "client_submissions", "bg_tasks"):
            assert reader.execute(f"SELECT 1 FROM {table}").fetchone() is None
    database = Database(target.db_path)
    await database.initialize()
    try:
        assert (await database.get_agent("empty"))["mcp_servers"] == []
        grant = ToolGrant(database, agent, owner, frozenset({"ask", "bg"}), lambda: None, lambda: True)
        saved = await database.capture_run_agent(grant)
        assert (saved["mcp_servers"], saved["tool_allow"], saved["system_prompt"]) == (["ask"], rule, prompt)
        assert not grant.permits("ask", None, "user")
        assert not grant.permits("research", None, "deep_research")
    finally:
        await database.close()


def test_publication_guard_precedes_conflicting_metrics_configuration(installation, tmp_path):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    receipt = Path(installation.db_path + ".publication-start")
    receipt.write_bytes(b"reserved")
    installation.metrics_db_path = str(receipt)
    with pytest.raises(InstallationError, match="original release"):
        export_account(installation, owner, tmp_path / "refused.zip", home=source.parent)
    assert receipt.read_bytes() == b"reserved"
    assert not (tmp_path / "refused.zip").exists()


@pytest.mark.parametrize("during_pause", [False, True])
def test_account_export_preserves_an_unfinished_publication(installation, tmp_path, during_pause):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    archive = tmp_path / "refused.zip"
    receipt = Path(installation.db_path + ".publication-start")
    events = []

    @contextmanager
    def pause():
        events.append("pause")
        if during_pause:
            receipt.write_bytes(b"reserved")
        try:
            yield
        finally:
            events.append("resume")

    if not during_pause:
        receipt.write_bytes(b"reserved")
    with pytest.raises(InstallationError, match="original release"):
        export_account(installation, owner, archive, home=source.parent, pause=pause())
    assert events == (["pause", "resume"] if during_pause else [])
    assert not archive.exists()
    assert receipt.read_bytes() == b"reserved"


def test_account_export_rejects_format_18_without_modifying_source(installation, tmp_path):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored, stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
        stored.execute("PRAGMA user_version=18")
    original = source.read_bytes()
    archive = tmp_path / "refused.zip"
    with pytest.raises(RuntimeError, match="current storage format"):
        export_account(installation, owner, archive, home=source.parent)
    assert not archive.exists()
    assert source.read_bytes() == original


@pytest.mark.parametrize("alternate_layout", [False, True])
def test_account_archive_skips_the_host_antigravity_home_even_inside_account_files(
    installation, tmp_path, monkeypatch, alternate_layout,
):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    account = Path(installation.users_root) / owner
    provider = account / "host-login"
    provider.mkdir()
    (provider / "history.json").write_text("source host history")
    host_home = tmp_path / "host" if alternate_layout else home
    host_home.mkdir(exist_ok=True)
    (host_home / ".gemini").symlink_to(provider, target_is_directory=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))
    (account / "provider-link").symlink_to(provider, target_is_directory=True)
    (account / "keep.md").write_text("account data")

    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=home)
    with zipfile.ZipFile(archive) as package:
        entries = json.loads(package.read("manifest.json"))["entries"]
        assert str((account / "keep.md").relative_to(home)) in entries
        assert not any(Path(name).is_relative_to(provider.relative_to(home)) for name in entries)
        assert str((account / "provider-link").relative_to(home)) not in entries

    destination = tmp_path / "target"
    target_provider = destination / ".gemini"
    target_provider.mkdir(parents=True)
    login = target_provider / "history.json"
    login.write_text("target host history")
    import_account(archive, home=destination)
    assert login.read_text() == "target host history"
    assert sorted(target_provider.iterdir()) == [login]
    assert not (destination / ".gemini.installation").exists()


def test_account_import_rejects_rebound_settings_inside_the_target_host_antigravity_home(installation, tmp_path):
    home = Path(installation.db_path).parent
    installation.attachments_dir = str(home / "model-support" / "attachments")
    with closing(sqlite3.connect(installation.db_path)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=home)

    destination = tmp_path / "target"
    native_home = destination / "model-support"
    native_home.mkdir(parents=True)
    (destination / ".gemini").symlink_to(native_home, target_is_directory=True)
    with pytest.raises(ValueError, match="settings overlap the host Antigravity home"):
        import_account(archive, home=destination)
    assert list(native_home.iterdir()) == []
    assert not (destination / Path(installation.db_path).name).exists()


@pytest.mark.parametrize("destination", ["lock", "archive"])
@pytest.mark.parametrize("through_parent", [False, True], ids=["direct", "through-parent"])
def test_account_export_checks_the_future_antigravity_home_before_pausing(
    installation, tmp_path, monkeypatch, destination, through_parent,
):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.setenv("HOME", str(host))
    lock = source.with_name(source.name + ".owner")
    archive = tmp_path / "account.zip"
    conflict = lock if destination == "lock" else archive
    expected_home = conflict / ".." / "host-login" if through_parent else conflict
    host_alias = host / ".gemini"
    host_alias.symlink_to(expected_home, target_is_directory=True)

    @contextmanager
    def pause():
        pytest.fail("Export paused before checking its write paths")
        yield

    with pytest.raises(ValueError, match="overlap the host Antigravity home"):
        export_account(installation, owner, archive, home=source.parent, pause=pause())

    assert not lock.exists()
    assert not archive.exists()
    assert host_alias.readlink() == expected_home


@pytest.mark.parametrize("operation", ["export", "import"])
def test_account_migration_rejects_a_non_directory_in_the_antigravity_home_path(
    installation, tmp_path, monkeypatch, operation,
):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    host = tmp_path / "host"
    host.mkdir()
    archive = tmp_path / "account.zip"
    if operation == "import":
        export_account(installation, owner, archive, home=source.parent)
    component = host / "component"
    component.write_text("ordinary file")
    alias = host / ".gemini"
    alias.symlink_to("component/../login")

    @contextmanager
    def pause():
        pytest.fail("Export paused before checking the host Antigravity home")
        yield

    with pytest.raises(InstallationError, match="Cannot resolve the host Antigravity home"):
        if operation == "export":
            monkeypatch.setenv("HOME", str(host))
            export_account(installation, owner, archive, home=source.parent, pause=pause())
        else:
            import_account(archive, home=host)
    assert set(host.iterdir()) == {alias, component}
    assert component.read_text() == "ordinary file"
    if operation == "export":
        assert not source.with_name(source.name + ".owner").exists()
        assert not archive.exists()


@pytest.mark.parametrize("entry_kind", ["symlink", "file", "directory"])
@pytest.mark.parametrize("through_parent", [False, True], ids=["direct", "through-parent"])
def test_account_import_checks_archive_ancestors_of_the_future_antigravity_home(
    installation, tmp_path, entry_kind, through_parent,
):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    account = Path(installation.users_root) / owner
    content = account / "ordinary-content"
    for login in (content / "login", content / "vault" / "login"):
        login.mkdir(parents=True)
        (login / "history.json").write_text("copied account content")
    entry = account / "entry"
    if entry_kind == "symlink":
        entry.symlink_to(content / "vault", target_is_directory=True)
    elif entry_kind == "directory":
        entry.mkdir()
        (entry / "account.txt").write_text("ordinary account data")
    else:
        entry.write_text("ordinary account file")
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=source.parent)
    destination = tmp_path / "target"
    destination.mkdir()
    published_entry = destination / entry.relative_to(source.parent)
    host_alias = destination / ".gemini"
    if through_parent:
        expected_home = published_entry / ".." / "login"
        relay = destination / "host-link"
        relay.symlink_to(expected_home.relative_to(destination), target_is_directory=True)
        host_alias.symlink_to(relay.name, target_is_directory=True)
        initial_files = {host_alias, relay}
    else:
        expected_home = published_entry / "login"
        host_alias.symlink_to(expected_home, target_is_directory=True)
        initial_files = {host_alias}
    alias_target = host_alias.readlink()

    if entry_kind == "directory":
        import_account(archive, home=destination)
        assert (published_entry / "account.txt").read_text() == "ordinary account data"
    else:
        with pytest.raises(ValueError, match="Archive overlaps the host Antigravity home"):
            import_account(archive, home=destination)
        assert set(destination.iterdir()) == initial_files
    assert host_alias.readlink() == alias_target
    assert not expected_home.exists()


@pytest.mark.parametrize("suffix", [".owner", ".import.env", ".importing"])
def test_account_import_does_not_create_derived_files_at_the_future_antigravity_home(installation, tmp_path, suffix):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=source.parent)
    destination = tmp_path / "target"
    destination.mkdir()
    expected_home = destination / (source.name + suffix)
    host_alias = destination / ".gemini"
    host_alias.symlink_to(expected_home, target_is_directory=True)

    with pytest.raises(ValueError, match="overlap the host Antigravity home"):
        import_account(archive, home=destination)

    assert list(destination.iterdir()) == [host_alias]
    assert host_alias.readlink() == expected_home


def test_account_import_rejects_an_unpacked_root_that_overlaps_target_antigravity_home(installation, tmp_path):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
        stored.execute("UPDATE users SET extra_roots=? WHERE id=?", (json.dumps([str(home / "project")]), owner))
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=home)

    destination = tmp_path / "target"
    native_home = destination / "project" / "host-login"
    native_home.mkdir(parents=True)
    login = native_home / "history.json"
    login.write_text("target history")
    (destination / ".gemini").symlink_to(native_home, target_is_directory=True)
    with pytest.raises(ValueError, match="workspace grant overlaps the host Antigravity home"):
        import_account(archive, home=destination)
    assert login.read_text() == "target history"
    assert not (destination / Path(installation.db_path).name).exists()
