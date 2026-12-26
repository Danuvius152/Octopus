"""A handoff observation preserves the authoritative storage failure boundary."""

import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_service_runtime import installation_settings

PROGRAM = r'''
import json, os, sqlite3, sys
from pathlib import Path
from server.config import Settings, settings
base = Path(sys.argv[1]).parent
os.environ["CODEX_HOME"] = str(base / "default-codex")
os.environ["CLAUDE_CONFIG_DIR"] = str(base / "default-claude")
config = Settings(_env_file=None, **json.loads(Path(sys.argv[1]).read_text()))
for name, value in config.model_dump().items():
    setattr(settings, name, value)
from server.wiki.registry import WikiRegistry
from server.wiki import job_notifications
registry = WikiRegistry()
root = base / "vault"
root.mkdir()
registry.configure("a" * 12, root, "curator")
registry.health.open_admission()
job_notifications.registry = registry
real_connect = sqlite3.connect
fault = sys.argv[2].upper()
stage = sys.argv[4]
code = getattr(sqlite3, "SQLITE_" + fault)

class Failure(sqlite3.Connection):
    def execute(self, sql, *args, **kwargs):
        hit = (
            (stage == "query" and sql.startswith("SELECT 1 FROM wiki_job_deliveries"))
            or (stage == "setup" and sql.startswith("PRAGMA recursive_triggers"))
        )
        if hit:
            error = sqlite3.OperationalError("Injected authoritative observation failure")
            error.sqlite_errorcode = code
            raise error
        return super().execute(sql, *args, **kwargs)

    def close(self):
        if stage == "close":
            error = sqlite3.OperationalError("Injected authoritative close failure")
            error.sqlite_errorcode = code
            super().close()
            raise error
        return super().close()

def connect(*args, **kwargs):
    if stage == "open":
        error = sqlite3.OperationalError("Injected authoritative open failure")
        error.sqlite_errorcode = code
        raise error
    kwargs["factory"] = Failure
    return real_connect(*args, **kwargs)

sqlite3.connect = connect
assert job_notifications.drain_blockers()
assert registry.health.state == "ready"
Path(sys.argv[3]).write_text("ordinary busy refusal")
registry.close()
'''


@pytest.mark.parametrize("stage", ["open", "setup", "query"])
@pytest.mark.parametrize("fault", ["busy", "locked", "ioerr", "corrupt", "notadb"])
def test_notice_drain_refuses_normal_competition_but_exits_on_untrusted_storage(tmp_path, stage, fault):
    _config, config_file = installation_settings(tmp_path / "installation")
    marker = tmp_path / "continued"
    result = subprocess.run(
        [sys.executable, "-c", PROGRAM, str(config_file), fault, str(marker), stage],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    fatal = fault not in {"busy", "locked"}
    assert result.returncode == (70 if fatal else 0), result.stderr
    assert marker.exists() is not fatal


@pytest.mark.parametrize("fault", ["busy", "ioerr"])
def test_notice_drain_exits_on_close_failure(tmp_path, fault):
    _config, config_file = installation_settings(tmp_path / "installation")
    marker = tmp_path / "continued"
    result = subprocess.run(
        [sys.executable, "-c", PROGRAM, str(config_file), fault, str(marker), "close"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 70, result.stderr
    assert not marker.exists()


def test_notice_drain_exits_on_cantopen_directory_replacing_ledger(tmp_path):
    program = r'''
import json, os, sys
from pathlib import Path
from server.config import Settings, settings
base = Path(sys.argv[1]).parent
os.environ["CODEX_HOME"] = str(base / "default-codex")
os.environ["CLAUDE_CONFIG_DIR"] = str(base / "default-claude")
config = Settings(_env_file=None, **json.loads(Path(sys.argv[1]).read_text()))
for name, value in config.model_dump().items():
    setattr(settings, name, value)
from server.wiki.registry import WikiRegistry
from server.wiki import job_notifications
registry = WikiRegistry()
root = base / "vault"
root.mkdir()
user_id = "a" * 12
registry.configure(user_id, root, "curator")
registry.health.open_admission()
state = registry.state(user_id)
ledger = state / "index.sqlite3"
registry.close()
ledger.unlink()
ledger.mkdir()
job_notifications.registry = registry
job_notifications.drain_blockers()
'''
    _config, config_file = installation_settings(tmp_path / "installation")
    result = subprocess.run(
        [sys.executable, "-c", program, str(config_file)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 70, result.stderr


def test_notice_drain_blocks_on_blocked_account_unacked_delivery_and_passes_when_clean(tmp_path, monkeypatch):
    from server.config import settings
    from server.wiki import job_notifications
    from server.wiki.registry import WikiRegistry

    config, _ = installation_settings(tmp_path / "installation")
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    reg = WikiRegistry()
    uid = "b" * 12
    root = tmp_path / "vault"
    root.mkdir()
    reg.configure(uid, root, "curator")
    store = reg.store(uid)
    db_path = store.db_path
    reg.block(uid)
    monkeypatch.setattr(job_notifications, "registry", reg)
    try:
        assert job_notifications.drain_blockers() == ()
        with closing_sqlite(db_path) as db:
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute(
                "INSERT INTO jobs(id,request_key,payload_hash,payload,status,items,created_at,updated_at) "
                "VALUES('j1','rk1','ph1','{}','queued','[]','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
            )
            gen = db.execute("SELECT dispatch_generation FROM wiki_job_state WHERE job_id='j1'").fetchone()[0]
            db.execute(
                "INSERT INTO wiki_job_subscribers(id, job_id, owner, kind, target, request_id, client_id, created_at, dispatch_generation) "
                "VALUES('s1','j1',?,'chat','c1','r1','cl1','2026-01-01T00:00:00+00:00',?)",
                (uid, gen),
            )
            db.commit()
        assert job_notifications.drain_blockers() == ("unacknowledged notification",)
    finally:
        reg.close()


def closing_sqlite(path):
    import sqlite3
    from contextlib import closing

    return closing(sqlite3.connect(path))
