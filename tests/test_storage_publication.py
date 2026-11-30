"""Publication checks current declarations and facts without changing storage."""

import json
import sqlite3
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from server.config import settings
from server.crypto import master_key
from server.database import Database
from server.db.portability import snapshot_account
from server.db.schema import CURRENT_VERSION
from server.portability import export_account, import_account
from server.service_installation import InstallationError, configure_service
from server.storage_verification import verify_main, verify_storage
from tests.accounts import create_account
from tests.test_service_runtime import installation_settings


@pytest.fixture
async def installation(tmp_path, monkeypatch):
    config, _ = installation_settings(tmp_path / 'installation')
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    owner, _ = await create_account(database)
    await database.save_session('original', 'Saved session', str(tmp_path), 'time', user_id=owner['id'])
    await database.append_message('original', 2, 'user', 'text', 'Original input 原文')
    await database.admit_client_submission('original', 'input', 'digest', 'original-request',
                                            payload={'content': 'Retained input', 'attachment_ids': [], 'wiki_mode': 'read'}, receipt={'accepted': True})
    await database.close()
    return config


@pytest.mark.parametrize('damage', ['missing-index', 'missing-active-session-index', 'retained-index', 'extra-column', 'unknown-trigger',
                                   'quoted-primary', 'quoted-default', 'missing-unique', 'retired-input', 'nested-retired-input'])
async def test_publication_rejects_incompatible_current_structure_or_facts_without_repair(installation, damage):
    path = Path(installation.db_path)
    with sqlite3.connect(path) as db:
        if damage == 'missing-index':
            db.execute('DROP INDEX messages_unique_sequence')
        elif damage == 'missing-active-session-index':
            db.execute('DROP INDEX idx_sessions_active_agent')
        elif damage == 'retained-index':
            db.execute('CREATE INDEX idx_messages_session ON messages(session_id, seq)')
        elif damage == 'extra-column':
            db.execute('ALTER TABLE agents ADD COLUMN unknown_configuration TEXT')
        elif damage == 'unknown-trigger':
            db.execute('CREATE TRIGGER unknown_effect AFTER INSERT ON agents BEGIN DELETE FROM messages; END')
        elif damage == 'retired-input':
            db.execute("UPDATE client_submissions SET payload='{\"wiki_mode\":\"off\"}'")
        elif damage == 'nested-retired-input':
            db.execute("UPDATE client_submissions SET payload='{\"operation\":{\"kind\":\"message\",\"wiki_mode\":\"off\"}}'")
        else:
            table = {'quoted-primary': 'agents', 'quoted-default': 'backend_credentials', 'missing-unique': 'users'}[damage]
            original = db.execute('SELECT sql FROM sqlite_schema WHERE name=?', (table,)).fetchone()[0]
            replacements = {
                'quoted-primary': ('id TEXT PRIMARY KEY', 'id TEXT "PRIMARY" "KEY"'),
                'quoted-default': ("DEFAULT 'active'", '''DEFAULT "'active'"'''),
                'missing-unique': ('username TEXT NOT NULL UNIQUE COLLATE NOCASE', 'username TEXT NOT NULL COLLATE NOCASE'),
            }
            changed = original.replace(*replacements[damage])
            assert changed != original
            rows = db.execute(f'SELECT * FROM {table}').fetchall()
            dependents = [row[0] for row in db.execute(
                "SELECT sql FROM sqlite_schema WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL", (table,))]
            db.execute(f'DROP TABLE {table}')
            db.execute(changed)
            for declaration in dependents:
                db.execute(declaration)
            for row in rows:
                db.execute(f'INSERT INTO {table} VALUES({",".join("?" for _ in row)})', row)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='current'):
        verify_storage(installation)
    assert path.read_bytes() == before


async def test_publication_verification_leaves_current_messages_and_input_facts_unchanged(installation):
    path = Path(installation.db_path)
    before = path.read_bytes()
    assert verify_storage(installation)['main_format_version'] == CURRENT_VERSION
    assert path.read_bytes() == before
    database = Database(str(path))
    await database.initialize()
    try:
        assert (await database.load_messages('original'))[0]['content'] == 'Original input 原文'
        submission = await database.get_client_submission('original', 'input')
        assert submission['payload'] == {'operation': {'kind': 'message', 'content': 'Retained input',
                                                     'attachment_ids': [], 'wiki_mode': 'read'}}
        assert submission['request_id'] == 'original-request'
    finally:
        await database.close()


@pytest.mark.parametrize("field", ["backend", "origin"])
@pytest.mark.parametrize("raw", ["", "unsupported", sqlite3.Binary(b"codex")])
async def test_publication_rejects_invalid_original_session_field(installation, field, raw):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        stored.execute(f"UPDATE sessions SET {field}=? WHERE id='original'", (raw,))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=f"Session original: invalid {field}"):
        verify_storage(installation)
    assert path.read_bytes() == before


async def test_publication_checks_configuration_in_committed_wal(installation):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored:
        assert stored.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        stored.execute("PRAGMA wal_autocheckpoint=0")
        before = path.read_bytes()
        with stored:
            agent_id, = stored.execute("SELECT id FROM agents").fetchone()
            stored.execute("UPDATE agents SET backend='invalid' WHERE id=?", (agent_id,))
        assert path.read_bytes() == before
        with pytest.raises(RuntimeError, match=f"Agent {agent_id}: invalid configuration field backend"):
            verify_storage(installation)
        assert path.read_bytes() == before


async def test_restored_copy_must_pass_offline_verification_after_in_place_agent_repair(installation, tmp_path):
    source = Path(installation.db_path)
    backup = tmp_path / "restore-target" / "main.db"
    backup.parent.mkdir()
    with closing(sqlite3.connect(source)) as stored, closing(sqlite3.connect(backup)) as copied:
        agent_id, = stored.execute("SELECT id FROM agents").fetchone()
        with stored:
            stored.execute("UPDATE agents SET subagents='null' WHERE id=?", (agent_id,))
            stored.execute("UPDATE sessions SET agent_id=?, backend='codex', origin='application'", (agent_id,))
        stored.backup(copied)
    restored = installation.model_copy(update={"db_path": str(backup)})
    before = backup.read_bytes()
    with pytest.raises(RuntimeError, match=f"Agent {agent_id}: invalid configuration field subagents"):
        verify_storage(restored)
    assert backup.read_bytes() == before

    with closing(sqlite3.connect(backup)) as copied, copied:
        copied.execute("UPDATE agents SET subagents='[]' WHERE id=?", (agent_id,))

    assert verify_storage(restored)["main_format_version"] == CURRENT_VERSION
    with closing(sqlite3.connect(backup)) as copied:
        assert copied.execute("SELECT id, subagents FROM agents").fetchall() == [(agent_id, "[]")]
        assert copied.execute("SELECT id, agent_id FROM sessions").fetchall() == [("original", agent_id)]
    with pytest.raises(RuntimeError, match=f"Agent {agent_id}: invalid configuration field subagents"):
        verify_storage(installation)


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


@pytest.mark.parametrize('raw', ['{}', '{"version":true,"paths":[]}', '{"version":2,"paths":[]}',
                                '{"version":1,"paths":["../outside"]}', '{"version":1,"paths":["a","a"]}',
                                '{"version":1,"paths":["unfinished"', '{"version":1,"paths":["' + 'x' * 262144 + '"]}'])
async def test_publication_refuses_incomplete_or_invalid_ignored_baseline(installation, raw):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        stored.execute('UPDATE messages SET git_ignored_baseline=?', (raw,))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='ignored-path baseline'):
        verify_storage(installation)
    assert path.read_bytes() == before


async def test_full_database_backup_preserves_ignored_proof_while_account_transfer_excludes_chats(installation, tmp_path):
    baseline = '{"version":1,"paths":["private/existing"]}'
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as source, source:
        source.execute('UPDATE messages SET git_ignored_baseline=?', (baseline,))
    backup = tmp_path / 'full-backup.db'
    transfer = tmp_path / 'account.db'
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
        source.row_factory = sqlite3.Row
        owner = source.execute('SELECT id FROM users').fetchone()[0]
        snapshot_account(source, transfer, owner, key=master_key())
    with closing(sqlite3.connect(backup)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute('SELECT git_ignored_baseline FROM messages').fetchall() == [(baseline,)]
    with closing(sqlite3.connect(transfer)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute('SELECT * FROM messages').fetchall() == []
        assert reader.execute('SELECT * FROM sessions').fetchall() == []
        assert reader.execute('SELECT id FROM users').fetchall() == [(owner,)]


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
    installation.metrics_db_path = str(home / "model-support" / "metrics.db")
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


async def test_publication_uses_the_same_main_database_alias_as_current_startup(installation, tmp_path):
    original = Path(installation.db_path)
    alias = tmp_path / 'main-alias.db'
    alias.symlink_to(original)
    installation.db_path = str(alias)
    before = original.read_bytes()
    assert verify_storage(installation)['main_format_version'] == CURRENT_VERSION
    assert original.read_bytes() == before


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


@pytest.mark.parametrize("variable", ["CODEX_HOME", "CLAUDE_CONFIG_DIR"])
def test_service_setup_rejects_a_provider_alias_to_antigravity_home(installation, tmp_path, monkeypatch, variable):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    native_home = tmp_path / ".gemini"
    native_home.mkdir()
    login = native_home / "history.json"
    login.write_text("target history")
    alias = tmp_path / "provider-alias"
    alias.symlink_to(native_home, target_is_directory=True)
    monkeypatch.setenv(variable, str(alias))
    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert list(native_home.iterdir()) == [login]
    assert not (tmp_path / ".gemini.installation").exists()


@pytest.mark.parametrize("destination", ["provider-marker", "directory-marker", "owner", "profile", "environment"])
@pytest.mark.parametrize("through_parent", [False, True], ids=["direct", "through-parent"])
def test_service_setup_does_not_create_a_derived_file_at_the_future_antigravity_home(
    installation, tmp_path, monkeypatch, destination, through_parent,
):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    db_path = Path(installation.db_path)
    owner_lock = db_path.with_suffix(db_path.suffix + ".owner")
    conflict = {
        "provider-marker": tmp_path / "codex.installation",
        "directory-marker": Path(installation.users_root) / ".octopus-installation",
        "owner": owner_lock,
        "profile": db_path.with_suffix(db_path.suffix + ".service.json"),
        "environment": db_path.with_suffix(db_path.suffix + ".service.env"),
    }[destination]
    expected_home = conflict / ".." / "host-login" if through_parent else conflict
    host_alias = tmp_path / ".gemini"
    host_alias.symlink_to(expected_home, target_is_directory=True)
    assert not expected_home.exists()

    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")

    assert host_alias.readlink() == expected_home
    assert not expected_home.exists()
    assert not conflict.exists()
    assert not owner_lock.exists()


@pytest.mark.parametrize("name", ["db_path", "metrics_db_path", "attachments_dir"])
def test_service_setup_rejects_storage_inside_antigravity_home(installation, tmp_path, monkeypatch, name):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    native_home = tmp_path / ".gemini"
    native_home.mkdir()
    login = native_home / "history.json"
    login.write_text("target history")
    alias = tmp_path / "antigravity-alias"
    alias.symlink_to(native_home, target_is_directory=True)
    setattr(installation, name, str(alias / name))
    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert list(native_home.iterdir()) == [login]


def test_service_setup_does_not_claim_a_vault_inside_antigravity_home(installation, tmp_path, monkeypatch):
    from server.wiki.registry import registry

    native_home = tmp_path / ".gemini"
    vault = native_home / "vault"
    vault.mkdir(parents=True)
    registry.configure(None, vault, "curator")
    before = sorted(vault.iterdir())
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(InstallationError, match="Wiki vault overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert sorted(vault.iterdir()) == before
    assert not (Path(installation.users_root) / ".octopus-installation").exists()


def test_repeated_service_setup_preserves_the_owners_of_a_nested_vault(installation):
    from server.service_installation import read_service_profile
    from server.wiki.registry import registry

    with closing(sqlite3.connect(installation.db_path)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    users_root = Path(installation.users_root)
    vault = users_root / owner / "workspace" / "vault"
    vault.mkdir(parents=True)
    registry.configure(owner, vault, "curator")
    expected_state = registry.state(owner).resolve()
    database = Path(installation.db_path)
    expected_profile = database.with_name(database.name + ".service.json")

    for _ in range(2):
        profile = configure_service(installation, unit="octopus-test.service", manager="user")
        assert read_service_profile(installation) == profile
        assert (users_root / ".octopus-installation").read_text().strip() == str(expected_profile)
        assert (vault / ".octopus-installation").read_text().strip() == str(expected_profile)
        assert (vault / ".octopus-vault").read_text().strip() == str(expected_state)


def test_service_setup_rejects_registered_wiki_state_at_antigravity_home(installation, tmp_path, monkeypatch):
    from server.wiki.registry import registry

    vault = tmp_path / "notes"
    vault.mkdir()
    registry.configure("owner", vault, "curator")
    state = registry.state("owner")
    host = tmp_path / "host"
    host.mkdir()
    (host / ".gemini").symlink_to(state, target_is_directory=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host))
    before = sorted(state.iterdir())
    with pytest.raises(InstallationError, match="Wiki state overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert sorted(state.iterdir()) == before
    assert not (vault / ".octopus-installation").exists()


@pytest.mark.parametrize('external_id', [None, 'octocat:123', '01', '1\x00tail'])
async def test_current_verifier_rejects_invalid_github_facts_even_if_constraints_were_bypassed(installation, external_id):
    with sqlite3.connect(installation.db_path) as db:
        db.execute('PRAGMA ignore_check_constraints=ON')
        db.execute('INSERT INTO connector_installations(id,kind,label,auth_type,external_account_id,created_at) '
                   'VALUES(?,?,?,?,?,?)', ('bad-github', 'github', 'Original label', 'oauth', external_id, 'time'))
        with pytest.raises(RuntimeError, match='GitHub identity'):
            verify_main(db)


@pytest.mark.parametrize('damage', ['unknown-disposition', 'missing-error', 'invalid-error-type'])
async def test_publication_rejects_invalid_current_return_diagnostics_without_repair(installation, damage):
    snapshot = {
        'work_id': 'original-work', 'parent_work_id': None, 'target_agent_name': 'Worker',
        'request': 'Retained request', 'created_at': 'time', 'state': 'completed', 'finished_at': 'later',
        'error': None, 'awaiting_sub_relay': False, 'deferred_request_id': None,
        'terminal_disposition': 'unknown', 'terminal_delivery_error': 'Original ACK lost',
        'knowledge_context': None,
    }
    if damage == 'unknown-disposition':
        snapshot['terminal_disposition'] = 'replay_forever'
    elif damage == 'missing-error':
        del snapshot['terminal_delivery_error']
    else:
        snapshot['terminal_delivery_error'] = []
    path = Path(installation.db_path)
    with sqlite3.connect(path) as db:
        db.execute('UPDATE sessions SET delegation_state=? WHERE id=?', (json.dumps(snapshot), 'original'))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='invalid current delegation snapshot'):
        verify_storage(installation)
    assert path.read_bytes() == before


@pytest.mark.parametrize('damage', ['missing-root', 'wrong-input', 'repeated-attempt'])
async def test_publication_checks_native_input_correlations_without_backfilling(installation, damage):
    evidence = {'attempt_id': 'attempt-1', 'input_id': 'original-request', 'state': 'accepted',
                'rpc_id': 'rpc-1', 'thread_id': 'thread-1', 'turn_id': 'turn-1', 'acceptance_source': 'start_response'}
    if damage == 'missing-root':
        evidence.pop('turn_id')
    elif damage == 'wrong-input':
        evidence['input_id'] = 'another-request'
    entries = [evidence, evidence] if damage == 'repeated-attempt' else [evidence]
    path = Path(installation.db_path)
    with sqlite3.connect(path) as db:
        db.execute('UPDATE client_submissions SET native_inputs=?', (json.dumps(entries),))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='invalid current native input evidence'):
        verify_storage(installation)
    assert path.read_bytes() == before


@pytest.mark.parametrize(("damage", "diagnostic"), [
    ("credential-row", "credential for an invalid or host-login backend"),
    ("agent-binding", "binding for a host-login backend in agents"),
    ("session-binding", "binding for a host-login backend in sessions"),
    ("acp-in-claude", "invalid current native input evidence"),
    ("codex-in-acp", "invalid current native input evidence"),
])
def test_publication_checks_native_transport_and_host_login_ownership(installation, damage, diagnostic):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
        if damage in {"acp-in-claude", "codex-in-acp"}:
            evidence = {"attempt_id": "attempt", "input_id": "original-request"}
            if damage == "acp-in-claude":
                evidence["transport"] = "antigravity-acp"
            else:
                stored.execute("UPDATE sessions SET backend='antigravity-cli'")
            stored.execute("UPDATE client_submissions SET native_inputs=?", (json.dumps([evidence]),))
        else:
            backend = "antigravity-cli" if damage == "credential-row" else "codex"
            stored.execute("""INSERT INTO backend_credentials(user_id,id,backend,label,auth_type,created_at)
                                VALUES(?,'fixture',?,'Fixture','oauth','time')""", (owner, backend))
            if damage == "agent-binding":
                stored.execute("UPDATE agents SET backend='antigravity-cli',credential_id='fixture'")
            elif damage == "session-binding":
                stored.execute("UPDATE sessions SET backend='antigravity-cli',credential_id='fixture'")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=diagnostic):
        verify_storage(installation)
    assert path.read_bytes() == before


@pytest.mark.parametrize('progress_ids', [None, 'input', {'id': 'input'}, [''], ['input', 1], ['input', 'input']])
async def test_publication_rejects_malformed_handoff_progress_ids(installation, progress_ids):
    path = Path(installation.db_path)
    payload = {
        'source': 'handoff', 'operation': {'kind': 'message', 'content': 'Next ticket', 'attachment_ids': []},
        'handoff_backend': 'codex', 'delivery_id': 'handoff-id', 'handoff_from': 'parent',
        'previous_native_id': 'native-parent', 'knowledge': '{}', 'trusted_request': 'Original batch',
        'answered_progress_request_ids': progress_ids,
    }
    with sqlite3.connect(path) as db:
        db.execute('UPDATE client_submissions SET payload=?', (json.dumps(payload),))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='invalid current native input evidence'):
        verify_storage(installation)
    assert path.read_bytes() == before
