"""Process-level service ownership and failure boundaries."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from tests.installation_settings import installation_settings
from tests.installation_settings import provider_homes as provider_homes


@pytest.mark.parametrize("origin", ["task", "thread"])
def test_storage_failure_exits_the_process_without_waiting_for_cleanup(origin):
    program = """
import asyncio
import sys
import threading
import time
from server.service_health import ServiceHealth

async def main():
    health = ServiceHealth()
    try:
        if sys.argv[1] == "thread":
            threading.Thread(target=lambda: health.fail(OSError("storage outcome unknown"))).start()
            time.sleep(60)
        else:
            async def failed_writer():
                health.fail(OSError("storage outcome unknown"))
            asyncio.create_task(failed_writer())
            await asyncio.Event().wait()
    finally:
        print("ordinary cleanup entered", flush=True)
        await asyncio.Event().wait()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", program, origin],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
    assert "ordinary cleanup entered" not in result.stdout


def test_metrics_coverage_starts_only_after_successful_startup_cleanup(tmp_path):
    config, config_file = installation_settings(tmp_path)
    with closing(sqlite3.connect(config.metrics_db_path)) as db, db:
        db.execute("CREATE TABLE samples(ts REAL, metric TEXT, value REAL, labels TEXT)")
        db.execute("INSERT INTO samples VALUES (0, 'old', 0, NULL)")
        db.execute("CREATE TRIGGER keep_samples BEFORE DELETE ON samples "
                   "BEGIN SELECT RAISE(ABORT, 'cleanup failed'); END")
    program = """
import asyncio, json, sys
from pathlib import Path
from server.config import settings
for name, value in json.loads(Path(sys.argv[1]).read_text()).items():
    setattr(settings, name, value)
from server import monitor
from server.main import app

async def main():
    async with app.router.lifespan_context(app):
        async with monitor.read_snapshot(settings.metrics_db_path, 30) as snapshot:
            Path(sys.argv[2]).write_text(json.dumps([monitor.monitor.available, snapshot.enabled_at]))

asyncio.run(main())
"""
    observed = tmp_path / "observed.json"

    def start():
        result = subprocess.run(
            [sys.executable, "-c", program, config_file, observed], capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(observed.read_text())

    assert start() == [False, None]
    with closing(sqlite3.connect(config.metrics_db_path)) as db, db:
        assert db.execute("SELECT metric FROM samples").fetchall() == [("old",)]
        db.execute("DROP TRIGGER keep_samples")
    retry_at = time.time()
    available, enabled_at = start()
    assert available and enabled_at >= retry_at
    assert start() == [True, enabled_at]


@pytest.mark.parametrize("failed_sync", ["file", "directory", "ancestor"])
def test_startup_cannot_admit_work_with_an_unconfirmed_master_key(tmp_path, failed_sync):
    config, config_file = installation_settings(tmp_path)
    if failed_sync == "ancestor":
        config.master_key_file = str(tmp_path / "created" / "nested" / "master.key")
        values = json.loads(config_file.read_text())
        values["master_key_file"] = config.master_key_file
        config_file.write_text(json.dumps(values))
    program = """
import asyncio,json,os,stat,sys
from pathlib import Path
from server.config import settings
for name,value in json.loads(Path(sys.argv[1]).read_text()).items(): setattr(settings,name,value)
settings.master_key=''
key=Path(settings.master_key_file)
fsync=os.fsync
def interrupted_sync(fd):
    name=Path(os.readlink('/proc/self/fd/'+str(fd)))
    directory=stat.S_ISDIR(os.fstat(fd).st_mode)
    is_key=(name==key or name.name.startswith('.master-key-'))
    if ((sys.argv[2]=='file' and is_key)
        or (sys.argv[2]=='directory' and directory and name==key.parent)
        or (sys.argv[2]=='ancestor' and directory and name==key.parent.parent)):
        raise OSError('master key durability unconfirmed')
    return fsync(fd)
os.fsync=interrupted_sync
from server.main import app
async def main():
    async with app.router.lifespan_context(app):
        Path(sys.argv[3]).touch()
asyncio.run(main())
"""
    admitted = tmp_path / "admitted"
    previous = None
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-c", program, str(config_file), failed_sync, str(admitted)],
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 70, result.stderr
        assert not admitted.exists()
        key = Path(config.master_key_file)
        if key.exists():
            current = key.read_bytes()
            assert previous is None or previous == current
            previous = current
    recovered = subprocess.run(
        [sys.executable, "-c", program, str(config_file), "available", str(admitted)],
        capture_output=True, text=True, timeout=10,
    )
    assert recovered.returncode == 0, recovered.stderr
    assert admitted.exists()
    if previous is not None:
        assert Path(config.master_key_file).read_bytes() == previous


@pytest.mark.parametrize("entry", ["service", "offline", "setup"])
def test_unfinished_publication_requires_its_original_release(tmp_path, entry):
    from server.service_installation import (
        InstallationError,
        InstallationOwner,
        configure_service,
        environment_path,
        profile_path,
    )

    config, _ = installation_settings(tmp_path)
    receipt = Path(config.db_path + ".publication-start")
    receipt.write_bytes(b'{"format":19,"writer_started":true}')
    receipt.chmod(0o600)
    owner = InstallationOwner(config)
    try:
        with pytest.raises(InstallationError, match="original release"):
            if entry == "service":
                owner.acquire()
            elif entry == "offline":
                owner.acquire_offline()
            else:
                configure_service(config, unit="octopus.service", manager="user")
        assert receipt.read_bytes() == b'{"format":19,"writer_started":true}'
        assert not profile_path(config).exists() and not environment_path(config).exists()
        receipt.unlink()
        receipt.symlink_to(tmp_path / "missing")
        with pytest.raises(InstallationError, match="original release"):
            owner.acquire()
        assert receipt.is_symlink()
        receipt.unlink()
        owner.acquire()
    finally:
        owner.close()


@pytest.mark.parametrize("managed", [True, False])
def test_startup_preserves_committed_wal_and_refuses_reserved_storage(tmp_path, managed):
    from server import service_installation

    config, settings_file = installation_settings(tmp_path)
    if managed:
        service_installation.configure_service(config, unit="octopus.service", manager="user")
    outside = tmp_path / "outside"
    shadow = outside / "scripts"
    shadow.mkdir(parents=True)
    (shadow / "__init__.py").write_text('raise AssertionError("imported scripts from cwd")')
    program = """
import asyncio, json, sys
from pathlib import Path
sys.path.insert(1, sys.argv[1])
from server import service_installation
from server.config import settings
assert Path(service_installation.__file__).resolve().parents[1] == Path(sys.argv[1])
for name, value in json.loads(Path(sys.argv[2]).read_text()).items():
    setattr(settings, name, value)
service_installation._verify_service = lambda profile: None
from server.main import app

async def start():
    async with app.router.lifespan_context(app):
        print("admitted")

asyncio.run(start())
"""
    release = Path(service_installation.__file__).resolve().parents[1]

    def start():
        return subprocess.run([sys.executable, "-c", program, release, settings_file],
                              cwd=outside, capture_output=True, text=True, timeout=15)

    receipt = Path(config.db_path + ".publication-start")
    receipt.write_bytes(b"reserved")
    refused = start()
    assert refused.returncode != 0 and "original release" in refused.stderr
    assert "admitted" not in refused.stdout and not Path(config.db_path).exists()
    assert receipt.read_bytes() == b"reserved"
    receipt.unlink()
    initial = start()
    assert initial.returncode == 0 and "admitted" in initial.stdout, initial.stderr
    with closing(sqlite3.connect(config.db_path)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO users(id,username,password_hash,created_at) VALUES ('new','new','test','now')")
        writer.commit()
        assert Path(config.db_path + "-wal").stat().st_size > 0
        restarted = start()
        assert restarted.returncode == 0 and "admitted" in restarted.stdout, restarted.stderr
        # The pre-restart connection could still see a displaced database.
        with closing(sqlite3.connect(Path(config.db_path).as_uri() + "?mode=ro", uri=True)) as reader:
            assert reader.execute("SELECT id FROM users WHERE id='new'").fetchone() == ("new",)


@pytest.fixture
def journal_socket(tmp_path):
    # Use a short kernel address while keeping the socket in pytest's private directory.
    directory = os.open(tmp_path, os.O_DIRECTORY)
    try:
        path = f"/proc/self/fd/{directory}/journal"
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind(path)
            receiver.settimeout(.5)
            yield receiver, path, directory
    finally:
        os.close(directory)


@pytest.mark.parametrize("journal", ["available", "full"])
def test_fatal_diagnostic_is_redacted_and_a_full_journal_cannot_delay_exit(journal, journal_socket):
    receiver, path, directory = journal_socket
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK) as filler:
        if journal == "full":
            for _ in range(10000):
                try:
                    filler.sendto(b"fill", path)
                except BlockingIOError:
                    break
            else:
                pytest.fail("the journal socket was not held full")
        program = (
            "import sys\nfrom server import service_health as health\n"
            "health._JOURNAL_SOCKET=sys.argv[1]\n"
            "health.ServiceHealth().fail(OSError('never-log-this-secret'))\n"
        )
        result = subprocess.run([sys.executable, "-c", program, path], capture_output=True, timeout=5, pass_fds=(directory,))
        assert result.returncode == 70
        if journal == "available":
            record = receiver.recv(4096)
            assert b"OCTOPUS_CAUSE=OSError" in record
            assert b"exit=70" in record
            assert b"never-log-this-secret" not in record


@pytest.mark.parametrize(("retirement", "oversized"), [("failed", False), ("unconfirmed", False), ("failed", True)])
def test_fatal_retirement_preserves_the_agy_attempt_in_journal(tmp_path, retirement, oversized, journal_socket):
    database = tmp_path / "metrics.sqlite"
    program = r'''
import asyncio, sys
from types import SimpleNamespace
from server import monitor, service_health
from server.harness._agy_acp_codec import AcpRpcError, require_envelope
from server.sessions import ownership

service_health._JOURNAL_SOCKET, path, state, large_code = sys.argv[1:]
ownership._BACKEND_RETIRE_TIMEOUT = .05
error = {"code": 10 ** 2299, "message": "private provider diagnostics"}
require_envelope({"jsonrpc": "2.0", "id": "original", "error": error})
end_reason = AcpRpcError("session/prompt", error).error_code if large_code == "True" else "idle"

class Runtime:
    async def cleanup(self):
        if state == "unconfirmed":
            await asyncio.Event().wait()
        raise RuntimeError("private provider diagnostics")

    def failed_attempt_event(self):
        return monitor.Event(kind="antigravity_attempt", session_id="original-session",
                             error_code=end_reason if large_code == "True" else None, detail={
            "request_id": "original-request", "attempt_id": "original-attempt", "end_reason": end_reason,
            "resource_state": state, "native_stop_reason": "end_turn",
            "last_activity_scope": "child", "observations_intact": True,
        })

async def main():
    store = monitor.MetricsStore(path)
    await store.initialize()
    monitor.set_store(store)
    await ownership.OwnershipMixin._retire_failed_owner(
        SimpleNamespace(db=None), SimpleNamespace(runtime=Runtime()),
    )

asyncio.run(main())
'''
    receiver, journal, directory = journal_socket
    result = subprocess.run(
        [sys.executable, "-c", program, journal, str(database), retirement, str(oversized)],
        capture_output=True, text=True, timeout=5, pass_fds=(directory,),
    )
    assert result.returncode == 70, result.stderr
    record = dict(line.split("=", 1) for line in receiver.recv(4096).decode().splitlines())
    assert "private provider diagnostics" not in json.dumps(record)
    assert json.loads(record["OCTOPUS_AGY_ATTEMPT"]) == {
        "session_id": "original-session", "request_id": "original-request", "attempt_id": "original-attempt",
        "error_code": "oversized" if oversized else None,
        "end_reason": "oversized" if oversized else "idle",
        "resource_state": retirement, "native_stop_reason": "end_turn",
        "last_activity_scope": "child", "observations_intact": True,
    }
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(*) FROM events").fetchone() == (0,)


def test_another_process_cannot_own_the_same_installation(tmp_path):
    from server.service_installation import InstallationOwner

    config, config_file = installation_settings(tmp_path)
    owner = InstallationOwner(config)
    owner.acquire()
    program = """
import json
import sys
from pathlib import Path
from server.config import Settings
from server.service_installation import InstallationError, InstallationOwner

config = Settings(_env_file=None, **json.loads(Path(sys.argv[1]).read_text()))
try:
    owner = InstallationOwner(config)
    owner.acquire()
except InstallationError as error:
    print(str(error), file=sys.stderr)
    raise SystemExit(78)
owner.close()
"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", program, str(config_file)],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
        )
        assert result.returncode == 78 and "already owned" in result.stderr, result.stderr
        assert not Path(config.db_path).exists()
    finally:
        owner.close()
    successor = InstallationOwner(config)
    successor.acquire()
    successor.close()
    assert not Path(config.db_path).exists()


def test_managed_resources_cannot_be_reopened_as_standalone(tmp_path):
    from server.service_installation import (
        InstallationError,
        InstallationOwner,
        configure_service,
    )

    config, _ = installation_settings(tmp_path)
    configure_service(config, unit="octopus-managed-test.service", manager="user")
    with pytest.raises(InstallationError, match="managed-test.service"):
        InstallationOwner(config).acquire()
    # Merely changing the DB still shares Wiki, attachments and provider state.
    changed_db = config.model_copy(update={"db_path": str(tmp_path / "other.db")})
    with pytest.raises(InstallationError, match="managed installation"):
        InstallationOwner(changed_db).acquire()
    assert not Path(config.db_path).exists()
    assert not Path(changed_db.db_path).exists()


def test_installation_lock_does_not_live_on_in_an_executed_child(tmp_path):
    from server.service_installation import InstallationOwner

    config, _ = installation_settings(tmp_path)
    owner = InstallationOwner(config)
    owner.acquire()
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, close_fds=False,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        owner.close()
        successor = InstallationOwner(config)
        successor.acquire()
        successor.close()
        assert child.poll() is None
    finally:
        owner.close()
        child.communicate(timeout=5)


def test_ephemeral_metrics_do_not_require_a_persistent_installation_marker(tmp_path):
    from server.service_installation import InstallationOwner

    config, _ = installation_settings(tmp_path)
    owner = InstallationOwner(config.model_copy(update={"metrics_db_path": ":memory:"}))
    owner.acquire()
    owner.close()


@pytest.mark.parametrize("override", ["reload", "workers"])
def test_managed_profile_refuses_development_process_modes(tmp_path, override, monkeypatch):
    from server.service_installation import (
        InstallationError,
        configure_service,
        read_service_profile,
    )

    config, _ = installation_settings(tmp_path)
    configure_service(config, unit="octopus-managed-test.service", manager="user")
    if override == "reload":
        config = config.model_copy(update={"debug": True})
    else:
        monkeypatch.setenv("WEB_CONCURRENCY", "2")
    with pytest.raises(InstallationError, match="reload|workers"):
        read_service_profile(config)


def test_cli_rejects_service_process_without_a_managed_profile(tmp_path, monkeypatch, capsys):
    from server import cli, config

    isolated, _ = installation_settings(tmp_path)
    monkeypatch.setattr(config, "settings", isolated)
    args = cli.build_parser().parse_args(["serve", "--service-process"])
    with pytest.raises(SystemExit) as error:
        cli.do_serve(args)
    assert error.value.code == 78
    assert "managed" in capsys.readouterr().err.lower()
    assert not Path(isolated.db_path).exists()


def test_isolated_settings_cannot_reuse_the_managed_default_provider_home(tmp_path):
    from server.service_installation import (
        InstallationError,
        configure_service,
        read_service_profile,
    )

    managed, _ = installation_settings(tmp_path / "managed")
    isolated, _ = installation_settings(tmp_path / "development")
    configure_service(managed, unit="octopus-managed-test.service", manager="user")
    with pytest.raises(InstallationError, match="managed installation"):
        read_service_profile(isolated)


def test_isolated_settings_cannot_share_the_managed_working_directory(tmp_path, monkeypatch):
    from server.service_installation import (
        InstallationError,
        configure_service,
        read_service_profile,
    )

    managed, _ = installation_settings(tmp_path / "managed")
    isolated, _ = installation_settings(tmp_path / "development")
    isolated.default_working_dir = managed.default_working_dir
    configure_service(managed, unit="octopus-managed-test.service", manager="user")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "development-provider-home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "development-claude-home"))
    with pytest.raises(InstallationError, match="managed installation"):
        read_service_profile(isolated)


def test_setup_cannot_replace_the_active_token_with_stale_inputs(tmp_path):
    from dotenv import dotenv_values

    from server.service_installation import (
        InstallationError,
        configure_service,
        environment_path,
    )

    config, _ = installation_settings(tmp_path)
    config.auth_token = "current-service-token"
    configure_service(config, unit="octopus-managed-test.service", manager="user")
    config.auth_token = "obsolete-setup-token"
    with pytest.raises(InstallationError, match="token differs"):
        configure_service(config, unit="octopus-managed-test.service", manager="user")
    assert dotenv_values(environment_path(config), interpolate=False)["OCTOPUS_AUTH_TOKEN"] == "current-service-token"


def test_setup_does_not_publish_a_unit_at_the_future_antigravity_home(tmp_path, monkeypatch, capsys):
    from server.config import settings
    from server.service_installation import main

    config, _ = installation_settings(tmp_path / "installation")
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    unit = "octopus-isolated-test.service"
    host = tmp_path / "host"
    host.mkdir()
    unit_path = host / ".config/systemd/user" / unit
    host_alias = host / ".gemini"
    host_alias.symlink_to(unit_path, target_is_directory=True)
    monkeypatch.setenv("HOME", str(host))
    monkeypatch.setattr(sys, "argv", ["service_installation", "--apply", "--unit", unit])
    # The fixture never consults or changes the user's service manager.
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args[0], 0, stdout="ActiveState=inactive\nDropInPaths=\n"))

    assert main() == 78
    assert "overlaps the host Antigravity home" in capsys.readouterr().err
    assert host_alias.readlink() == unit_path
    assert not unit_path.exists()
    assert not Path(config.db_path + ".owner").exists()


@pytest.mark.parametrize(("component_kind", "suffix"), [
    pytest.param("directory", "/../login", id="directory"),
    pytest.param("missing", "/../login", id="missing"),
    pytest.param("file", "/../login", id="file-parent"),
    pytest.param("file", "/.", id="file-dot"),
    pytest.param("file", "/", id="file-trailing-slash"),
])
def test_setup_validates_antigravity_home_components_before_claiming(tmp_path, monkeypatch, component_kind, suffix):
    from server.service_installation import (
        InstallationError,
        configure_service,
        profile_path,
    )

    config, _ = installation_settings(tmp_path / "installation")
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.setenv("HOME", str(host))
    component = host / "component"
    if component_kind == "directory":
        component.mkdir()
    elif component_kind == "file":
        component.write_text("ordinary file")
    target = str(component) + suffix
    alias = host / ".gemini"
    alias.symlink_to(target, target_is_directory=True)

    if component_kind == "file":
        with pytest.raises(InstallationError, match="Cannot resolve the host Antigravity home"):
            configure_service(config, unit="octopus-isolated-test.service", manager="user")
        assert not profile_path(config).exists()
        assert not Path(config.db_path + ".owner").exists()
        assert component.read_text() == "ordinary file"
    else:
        configure_service(config, unit="octopus-isolated-test.service", manager="user")
        assert profile_path(config).is_file()
    assert os.readlink(alias) == target
    assert not (host / "login").exists()


def test_cleared_optional_configuration_is_owned_by_the_active_file(tmp_path):
    from dotenv import dotenv_values

    from server.service_installation import configure_service, environment_path

    config, _ = installation_settings(tmp_path)
    config.public_base_url = "https://original.example"
    config.antigravity_mcp_bwrap_binary = "/opt/original/bwrap"
    configure_service(config, unit="octopus-managed-test.service", manager="user")
    config.public_base_url = None
    config.antigravity_mcp_bwrap_binary = None
    # Stop after the active file is published, before any replacement unit is
    # installed. EnvironmentFile must override an older inherited value too.
    configure_service(config, unit="octopus-managed-test.service", manager="user")
    inherited = dict(os.environ, OCTOPUS_PUBLIC_BASE_URL="https://inherited.example",
                     OCTOPUS_ANTIGRAVITY_MCP_BWRAP_BINARY="/opt/inherited/bwrap")
    inherited.update({key: value for key, value in dotenv_values(environment_path(config), interpolate=False).items()
                      if value is not None})
    inherited["OCTOPUS_ENV_FILE"] = str(environment_path(config))
    result = subprocess.run(
        [sys.executable, "-c", "import json; from server.config import settings; "
         "print(json.dumps([settings.public_base_url, settings.antigravity_mcp_bwrap_binary]))"],
        env=inherited, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [None, None]


def test_a_different_installation_cannot_register_the_same_managed_vault(tmp_path, monkeypatch):
    from server.config import settings
    from server.service_installation import configure_service
    from server.wiki.registry import registry
    from server.wiki.store import WikiError

    managed, _ = installation_settings(tmp_path / "managed")
    isolated, _ = installation_settings(tmp_path / "development")
    vault = tmp_path / "notes"
    vault.mkdir()
    note = vault / "note.md"
    note.write_text("# Original\nKeep these words.\n")
    for name, value in managed.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry.configure(None, vault, "curator")
    configure_service(managed, unit="octopus-managed-test.service", manager="user")

    for name, value in isolated.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "development-provider-home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "development-claude-home"))
    with pytest.raises(WikiError, match="managed installation"):
        registry.configure(None, vault, "another-curator")
    assert not Path(isolated.wiki_dir, "index.sqlite3").exists()
    assert note.read_text() == "# Original\nKeep these words.\n"


@pytest.mark.parametrize("parent_first", [False, True])
def test_managed_vaults_cannot_overlap_across_installations(tmp_path, monkeypatch, parent_first):
    from server.config import settings
    from server.service_installation import configure_service
    from server.wiki.registry import registry
    from server.wiki.store import WikiError

    parent = tmp_path / "notes"
    child = parent / "nested"
    child.mkdir(parents=True)
    original = child / "note.md"
    original.write_text("# Retained\nOriginal words.\n")
    roots = (parent, child) if parent_first else (child, parent)
    for index, root in enumerate(roots):
        config, _ = installation_settings(tmp_path / str(index))
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / str(index) / "default-codex"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / str(index) / "default-claude"))
        configure_service(config, unit=f"octopus-overlap-{index}.service", manager="user")
        for name, value in config.model_dump().items():
            monkeypatch.setattr(settings, name, value)
        if index == 0:
            registry.configure(None, root, "curator")
        else:
            with pytest.raises(WikiError) as error:
                registry.configure(None, root, "other-curator")
            assert error.value.status == 409
            assert not Path(config.wiki_dir, "index.sqlite3").exists()
    assert original.read_text() == "# Retained\nOriginal words.\n"


def test_one_managed_vault_cannot_have_two_account_ledgers(tmp_path, monkeypatch):
    from server.config import settings
    from server.service_installation import configure_service
    from server.wiki.registry import registry
    from server.wiki.store import WikiError

    config, _ = installation_settings(tmp_path / "managed")
    configure_service(config, unit="octopus-managed-test.service", manager="user")
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    vault = tmp_path / "notes"
    vault.mkdir()
    first = registry.configure("owner-a", vault, "curator-a")
    with pytest.raises(WikiError) as error:
        registry.configure("owner-b", vault, "curator-b")
    assert error.value.status == 409
    assert registry.config("owner-a") == first
    assert not (registry.state("owner-b") / "index.sqlite3").exists()
    registry.close()
    assert registry.store("owner-a").vault_id == first["vault_id"]


@pytest.mark.parametrize("operation", ["open", "setup"])
@pytest.mark.parametrize("nested", [False, True])
def test_existing_conflicting_registrations_do_not_elect_the_first_opener(tmp_path, monkeypatch, operation, nested):
    from server.config import settings
    from server.service_installation import (
        InstallationError,
        configure_service,
        profile_path,
    )
    from server.wiki.registry import registry
    from server.wiki.store import WikiError, WikiStore

    config, _ = installation_settings(tmp_path / "legacy")
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    parent = tmp_path / "notes"
    child = parent / "nested" if nested else parent
    child.mkdir(parents=True)
    registrations = {}
    for owner, root in ((None, child), ("owner-b", parent)):
        state = registry.state(owner)
        state.mkdir(parents=True, exist_ok=True)
        vault_id = "00000000-0000-0000-0000-000000000001"
        ledger = state / "index.sqlite3"
        WikiStore.create_database(root, state, vault_id, ledger, health=registry.health)
        raw = json.dumps({"root": str(root), "curator_agent_id": "curator", "vault_id": vault_id,
                          "registration_protocol": 1, "registration_generation": "00000000000000000000000000000002"})
        (state / "config.json").write_text(raw)
        registrations[state] = raw, ledger.read_bytes()
    if operation == "open":
        for owner in (None, "owner-b"):
            with pytest.raises(WikiError, match="conflicting registrations"):
                registry.store(owner)
    else:
        with pytest.raises(InstallationError, match="conflicting registrations"):
            configure_service(config, unit="octopus-legacy-test.service", manager="user")
        assert not profile_path(config).exists()
    for state, (raw, ledger) in registrations.items():
        assert (state / "config.json").read_text() == raw
        assert (state / "index.sqlite3").read_bytes() == ledger
    assert not (parent / ".octopus-vault").exists()
    assert not (child / ".octopus-vault").exists()


def test_valid_registration_keeps_its_body_range_when_the_ledger_is_damaged(tmp_path, monkeypatch):
    from server.config import settings
    from server.service_installation import configure_service
    from server.wiki.registry import registry
    from server.wiki.store import WikiError

    config, _ = installation_settings(tmp_path / "managed")
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    vault = tmp_path / "notes"
    vault.mkdir()
    (vault / "note.md").write_bytes(b"# Original retained body\n")
    state = registry.state(None)
    state.mkdir(parents=True)
    raw = json.dumps({"root": str(vault), "curator_agent_id": "curator",
                      "vault_id": "00000000-0000-0000-0000-000000000001",
                      "registration_protocol": 1, "registration_generation": "00000000000000000000000000000002"})
    (state / "config.json").write_text(raw)
    damaged = b"Original damaged ledger; retain for operator verification\n"
    (state / "index.sqlite3").write_bytes(damaged)
    with pytest.raises(WikiError, match="conflicting registrations") as error:
        registry.configure("other-owner", vault, "other-curator")
    assert error.value.status == 409
    assert not (vault / ".octopus-vault").exists()
    configure_service(config, unit="octopus-damaged-ledger-test.service", manager="user")
    assert (vault / ".octopus-vault").read_text().strip() == str(state.resolve())
    assert (state / "config.json").read_text() == raw
    assert (state / "index.sqlite3").read_bytes() == damaged
    assert not (registry.state("other-owner") / "index.sqlite3").exists()
    assert (vault / "note.md").read_bytes() == b"# Original retained body\n"


@pytest.mark.parametrize("failure", ["lock", "scan"])
def test_unavailable_claim_boundaries_do_not_publish_a_writer(tmp_path, monkeypatch, failure):
    import fcntl

    from server.config import settings
    from server.wiki.registry import registry

    config, _ = installation_settings(tmp_path / "isolated")
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    vault = tmp_path / "notes"
    vault.mkdir()
    (vault / "note.md").write_bytes(b"# Original retained body\n")
    flock, scandir = fcntl.flock, os.scandir

    def unavailable_lock(descriptor, mode):
        number = descriptor if isinstance(descriptor, int) else descriptor.fileno()
        if Path(os.readlink(f"/proc/self/fd/{number}")) == vault:
            raise PermissionError("claim lock unavailable")
        return flock(descriptor, mode)

    def unavailable_scan(path):
        if Path(path) == vault:
            raise PermissionError("claim scan unavailable")
        return scandir(path)

    with monkeypatch.context() as fault:
        if failure == "lock":
            fault.setattr(fcntl, "flock", unavailable_lock)
        else:
            fault.setattr(os, "scandir", unavailable_scan)
        with pytest.raises(PermissionError, match=f"claim {failure} unavailable"):
            registry.configure(None, vault, "curator")
        assert not (vault / ".octopus-vault").exists()
        assert not (registry.state(None) / "config.json").exists()
        assert not (registry.state(None) / "index.sqlite3").exists()
    registered = registry.configure(None, vault, "curator")
    assert registry.store(None).vault_id == registered["vault_id"]
    assert (vault / "note.md").read_bytes() == b"# Original retained body\n"


@pytest.mark.parametrize("first_scope", ["same", "parent", "child"])
def test_two_processes_cannot_claim_overlapping_vaults(tmp_path, first_scope):
    vault = tmp_path / "shared-vault"
    child = vault / "nested"
    child.mkdir(parents=True)
    roots = (vault, vault) if first_scope == "same" else ((vault, child) if first_scope == "parent" else (child, vault))
    barrier = tmp_path / "barrier"
    barrier.mkdir()
    program = """
import asyncio,fcntl,json,os,sys,time
from pathlib import Path
label,config_file,vault,first_root,barrier=sys.argv[1:]
vault,first_root,barrier=Path(vault),Path(first_root),Path(barrier)
os.environ['CODEX_HOME']=str(Path(config_file).parent/'default-codex')
os.environ['CLAUDE_CONFIG_DIR']=str(Path(config_file).parent/'default-claude')
from server.config import Settings,settings
from server.service_installation import configure_service
from server.wiki.registry import registry
from server.wiki.store import WikiError
config=Settings(_env_file=None,**json.loads(Path(config_file).read_text()))
for name,value in config.model_dump().items(): setattr(settings,name,value)
configure_service(config,unit='octopus-'+label+'.service',manager='user')
flock=fcntl.flock
def controlled_flock(descriptor,mode):
    actual=os.fstat(descriptor if isinstance(descriptor,int) else descriptor.fileno())
    coordinates={(path.stat().st_dev,path.stat().st_ino) for path in (vault,first_root)}
    relevant=(actual.st_dev,actual.st_ino) in coordinates
    if label=='b' and relevant and not mode & fcntl.LOCK_UN:
        (barrier/'b.attempted').touch()
    result=flock(descriptor,mode)
    if label=='a' and relevant and mode & fcntl.LOCK_EX:
        (barrier/'a.locked').touch()
        deadline=time.monotonic()+5
        while not (barrier/'b.result').exists():
            if time.monotonic()>deadline: raise TimeoutError('claim interleave')
            time.sleep(.01)
    return result
fcntl.flock=controlled_flock
if label=='b':
    deadline=time.monotonic()+5
    while not (barrier/'a.locked').exists():
        if time.monotonic()>deadline: raise TimeoutError('first range was not locked')
        time.sleep(.01)
try:
    registry.configure(None,vault,'curator')
except WikiError as error:
    result={'accepted':False,'status':error.status}
else:
    result={'accepted':True}
pending=barrier/(label+'.tmp')
pending.write_text(json.dumps(result))
pending.replace(barrier/(label+'.result'))
deadline=time.monotonic()+8
while not (barrier/'stop').exists():
    if time.monotonic()>deadline: raise TimeoutError('writer release')
    time.sleep(.01)
asyncio.run(registry.stop())
"""
    processes = []
    try:
        for label, root in zip(("a", "b"), roots, strict=True):
            _, config_file = installation_settings(tmp_path / label)
            processes.append(subprocess.Popen(
                [sys.executable, "-c", program, label, str(config_file), str(root), str(roots[0]), str(barrier)],
                cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ))
        deadline = time.monotonic() + 8
        while not all((barrier / (label + ".result")).exists() for label in ("a", "b")):
            assert time.monotonic() < deadline, "registration processes did not report their outcomes"
            time.sleep(.01)
        results = [json.loads((barrier / (label + ".result")).read_text()) for label in ("a", "b")]
        assert (barrier / "a.locked").exists()
        assert (barrier / "b.attempted").exists()
        assert results == [{"accepted": True}, {"accepted": False, "status": 409}]
    finally:
        (barrier / "stop").touch()
        outcomes = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=10)
            outcomes.append((process.returncode, stdout + stderr))
        assert all(code == 0 for code, _ in outcomes), outcomes


def test_rejected_vault_change_leaves_the_other_directory_available(tmp_path, monkeypatch):
    from server.config import settings
    from server.service_installation import configure_service
    from server.wiki.registry import registry
    from server.wiki.store import WikiError

    managed, _ = installation_settings(tmp_path / "managed")
    isolated, _ = installation_settings(tmp_path / "development")
    first, other = tmp_path / "first", tmp_path / "other"
    first.mkdir()
    other.mkdir()
    for name, value in managed.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry.configure(None, first, "curator")
    configure_service(managed, unit="octopus-managed-test.service", manager="user")
    with pytest.raises(WikiError, match="requires a separate migration"):
        registry.configure(None, other, "curator")

    for name, value in isolated.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "development-provider-home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "development-claude-home"))
    assert registry.configure(None, other, "other-curator")["root"] == str(other)


@pytest.mark.parametrize("invalid", ["partial", "identity", "protocol"])
def test_service_setup_does_not_claim_a_vault_from_invalid_registration(tmp_path, monkeypatch, invalid):
    from server.config import settings
    from server.service_installation import configure_service
    from server.wiki.registry import registry
    from server.wiki.store import WikiError

    managed, _ = installation_settings(tmp_path / "managed")
    isolated, _ = installation_settings(tmp_path / "development")
    vault = tmp_path / "notes"
    vault.mkdir()
    registration = {"root": str(vault)}
    if invalid != "partial":
        registration |= {"vault_id": "bad-uuid", "curator_agent_id": "curator"}
    if invalid == "protocol":
        registration |= {"vault_id": "00000000-0000-0000-0000-000000000001", "registration_protocol": 99}
    state = Path(managed.wiki_dir)
    state.mkdir()
    raw = json.dumps(registration)
    (state / "config.json").write_text(raw)
    for name, value in managed.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    with pytest.raises(WikiError, match="registration is invalid"):
        registry.config(None)
    configure_service(managed, unit="octopus-managed-test.service", manager="user")
    assert (state / "config.json").read_text() == raw

    for name, value in isolated.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "development-provider-home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "development-claude-home"))
    assert registry.configure(None, vault, "other-curator")["root"] == str(vault)


@pytest.mark.parametrize("path", ["main.db.runtime", "main.db.runtime/coverage.json"])
def test_writer_runtime_cannot_overlap_an_installation_resource(tmp_path, path):
    from server.service_installation import (
        InstallationError,
        InstallationOwner,
        configure_service,
    )

    config, _ = installation_settings(tmp_path)
    runtime = tmp_path / "main.db.runtime"
    runtime.mkdir()
    existing = runtime / "coverage.json"
    existing.write_text("another resource")
    config.master_key_file = str(tmp_path / path)
    owner = InstallationOwner(config)
    try:
        with pytest.raises(InstallationError, match="writer runtime"):
            owner.acquire()
    finally:
        owner.close()
    with pytest.raises(InstallationError, match="writer runtime"):
        configure_service(config, unit="octopus-test.service", manager="user")
    assert existing.read_text() == "another resource"
    assert list(runtime.iterdir()) == [existing]


def test_old_managed_profile_claims_writer_directory_before_first_recovery(tmp_path, monkeypatch):
    from server import service_installation as installation

    config, _ = installation_settings(tmp_path)
    profile = installation.configure_service(config, unit="octopus-test.service", manager="user")
    runtime = Path(profile.paths.pop("writer_runtime"))
    marker = runtime / ".octopus-installation"
    target = installation.profile_path(config)
    target.write_text(profile.model_dump_json())
    marker.unlink()
    monkeypatch.setattr(installation, "_verify_service", lambda profile: None)
    owner = installation.InstallationOwner(config)
    try:
        owner.acquire()
        assert marker.read_text().strip() == str(target)
    finally:
        owner.close()
    other, _ = installation_settings(tmp_path / "other")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other-codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other-claude"))
    other.attachments_dir = str(runtime / "apps")
    with pytest.raises(installation.InstallationError, match="another managed installation"):
        installation.InstallationOwner(other).acquire()


def test_managed_unit_cannot_save_writer_confirmation(tmp_path, monkeypatch):
    from server import cli, config, main
    from server.service_installation import configure_service

    isolated, _ = installation_settings(tmp_path)
    configure_service(isolated, unit="octopus-test.service", manager="user")
    monkeypatch.setattr(config, "settings", isolated)
    monkeypatch.setattr(main, "run", lambda: pytest.fail("unit accepted persistent confirmation"))
    args = cli.build_parser().parse_args(["serve", "--service-process", "--confirm-app-writers-exited", "legacy"])
    with pytest.raises(SystemExit) as error:
        cli.do_serve(args)
    assert error.value.code == 78


@pytest.mark.parametrize("operation", ["setup", "standalone", "upgrade", "register"])
def test_vault_and_writer_runtime_cannot_claim_each_other(tmp_path, monkeypatch, operation):
    from server import service_installation as installation

    config, _ = installation_settings(tmp_path)
    runtime = tmp_path / "main.db.runtime"
    if operation == "upgrade":
        profile = installation.configure_service(config, unit="octopus-test.service", manager="user")
        profile.paths.pop("writer_runtime")
        installation.profile_path(config).write_text(profile.model_dump_json())
        (runtime / ".octopus-installation").unlink()
        monkeypatch.setattr(installation, "_verify_service", lambda profile: None)
    runtime.mkdir(exist_ok=True)
    saved = runtime / "coverage.json"
    saved.write_text("original vault file")
    state = Path(config.wiki_dir)
    state.mkdir(exist_ok=True)
    if operation != "register":
        (state / "config.json").write_text(json.dumps({
            "root": str(runtime), "curator_agent_id": "curator",
            "vault_id": "00000000-0000-0000-0000-000000000001",
            "registration_protocol": 1, "registration_generation": "00000000000000000000000000000002",
        }))
    owner = installation.InstallationOwner(config)
    try:
        with pytest.raises(installation.InstallationError, match="writer runtime"):
            if operation == "register":
                installation.guard_vault(config, runtime, state, bind=True)
            elif operation == "setup":
                installation.configure_service(config, unit="octopus-test.service", manager="user")
            else:
                owner.acquire()
    finally:
        owner.close()
    assert list(runtime.iterdir()) == [saved]
    assert saved.read_text() == "original vault file"


def test_old_profile_cannot_claim_a_vault_registered_after_discovery(tmp_path, monkeypatch):
    from server import service_installation as installation

    managed, _ = installation_settings(tmp_path / "managed")
    other, _ = installation_settings(tmp_path / "standalone")
    profile = installation.configure_service(managed, unit="octopus-test.service", manager="user")
    runtime = Path(profile.paths.pop("writer_runtime"))
    installation.profile_path(managed).write_text(profile.model_dump_json())
    marker = runtime / ".octopus-installation"
    marker.unlink()
    original = runtime / "coverage.json"
    original.write_text("vault body")
    state = Path(other.wiki_dir)
    state.mkdir()

    def register_between_scan_and_claim(_profile):
        with monkeypatch.context() as env:
            env.setenv("CODEX_HOME", str(tmp_path / "other-codex"))
            env.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other-claude"))
            installation.guard_vault(other, runtime, state, bind=True)
        assert not marker.exists()

    monkeypatch.setattr(installation, "_verify_service", register_between_scan_and_claim)
    owner = installation.InstallationOwner(managed)
    try:
        with pytest.raises(installation.InstallationError, match="writer runtime.*Wiki vault"):
            owner.acquire()
    finally:
        owner.close()
    assert (runtime / ".octopus-vault").read_text().strip() == str(state)
    assert not marker.exists()
    assert original.read_text() == "vault body"


@pytest.mark.parametrize("location", ["root", "ancestor", "descendant"])
def test_standalone_reserves_writer_runtime_until_close(tmp_path, location):
    from server import service_installation as installation

    config, _ = installation_settings(tmp_path / "first")
    other, _ = installation_settings(tmp_path / "second")
    state = Path(other.wiki_dir)
    state.mkdir()
    runtime = Path(config.db_path + ".runtime")
    sibling = runtime.parent / "unrelated"
    sibling.mkdir()
    if location != "root":
        runtime.mkdir()
    original = runtime / "coverage.json"
    if location == "ancestor":
        original.write_text("original evidence")
    with closing(installation.InstallationOwner(config)) as owner:
        owner.acquire()
        # A competing registration occurs after discovery and before recovery.
        runtime.mkdir(exist_ok=True)
        root = {"root": runtime, "ancestor": runtime.parent, "descendant": runtime / "bg"}[location]
        root.mkdir(exist_ok=True)
        with pytest.raises(installation.InstallationError, match="overlapping resource claim"):
            installation.guard_vault(other, root, state, bind=True)
        assert not (root / ".octopus-vault").exists()
        if location == "ancestor":
            assert original.read_text() == "original evidence"
        else:
            assert not original.exists()
            installation.guard_vault(other, sibling, state, bind=True)
    installation.guard_vault(other, root, state, bind=True)
    assert (root / ".octopus-vault").read_text().strip() == str(state)
    with closing(installation.InstallationOwner(config)) as successor:
        with pytest.raises(installation.InstallationError, match="writer runtime"):
            successor.acquire()


def test_standalone_writer_claim_allows_independent_installation_with_missing_sibling_roots(tmp_path, monkeypatch):
    from server.service_installation import InstallationOwner

    first, _ = installation_settings(tmp_path / "first")
    second, _ = installation_settings(tmp_path / "second")
    with closing(InstallationOwner(first)) as a, closing(InstallationOwner(second)) as b:
        for name, owner in (("first", a), ("second", b)):
            monkeypatch.setenv("CODEX_HOME", str(tmp_path / f"{name}-codex"))
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / f"{name}-claude"))
            owner.acquire()
