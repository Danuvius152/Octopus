"""Shared temporary installation preparation; no resources at import time."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def provider_homes(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "default-codex-home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "default-claude-home"))


def installation_settings(tmp_path):
    from server.config import Settings

    tmp_path.mkdir(parents=True, exist_ok=True)
    paths = {
        "db_path": str(tmp_path / "main.db"),
        "metrics_db_path": str(tmp_path / "metrics.db"),
        "master_key_file": str(tmp_path / "master.key"),
        "users_root": str(tmp_path / "users"),
        "attachments_dir": str(tmp_path / "attachments"),
        "large_prompts_dir": str(tmp_path / "prompts"),
        "codex_home_dir": str(tmp_path / "codex"),
        "wiki_dir": str(tmp_path / "wiki"),
        "agents_dir": str(tmp_path / "agents"),
        "applications_dir": str(tmp_path / "apps"),
        "default_working_dir": str(tmp_path / "workspace"),
        "host": "127.0.0.1", "port": 43211, "enable_tunnel": False, "debug": False,
    }
    config_file = tmp_path / "settings.json"
    config_file.write_text(json.dumps(paths))
    return Settings(_env_file=None, **paths), config_file


async def verify_storage_offline(db_path: str | Path, users_root: str | Path, wiki_dir: str | Path) -> dict:
    """Inspect the installation in a fresh process without registering model backends."""
    program = """
import json
import sys
from server.config import Settings
from server.storage_verification import verify_storage

config = Settings(_env_file=None, db_path=sys.argv[1], users_root=sys.argv[2], wiki_dir=sys.argv[3])
report = verify_storage(config)
assert "server.harness" not in sys.modules
print(json.dumps(report))
"""
    result = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", program, db_path, users_root, wiki_dir],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def main_table_rows(path: Path) -> dict[str, list[tuple]]:
    """Capture each stored value, preserving row IDs where the table has them."""
    with closing(sqlite3.connect(path)) as reader:
        tables = reader.execute("SELECT name,wr FROM pragma_table_list "
                                "WHERE schema='main' AND type='table' AND name NOT GLOB 'sqlite_*'")
        snapshot = {}
        for name, without_rowid in tables:
            table = '"' + name.replace('"', '""') + '"'
            if without_rowid:
                snapshot[name] = sorted(reader.execute(f"SELECT * FROM {table}"), key=repr)  # noqa: S608
            else:
                snapshot[name] = reader.execute(f"SELECT rowid,* FROM {table} ORDER BY rowid").fetchall()  # noqa: S608
        return snapshot


def initialize_format_18(db: sqlite3.Connection) -> None:
    """Source layout used to exercise the final handoff to format 19."""
    from server.db.schema import _SCHEMA
    from server.message_relations import rebuild_message_relations

    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(_SCHEMA.replace('"ask_agent","schedule"', '"ask_agent","research","schedule"'))
    db.executescript("""
        CREATE TABLE research_jobs (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, question TEXT NOT NULL,
            status TEXT NOT NULL, phase TEXT, error TEXT, report_path TEXT, cost REAL,
            created_at TEXT NOT NULL, completed_at TEXT, injection_status TEXT NOT NULL DEFAULT 'pending',
            injected_at TEXT, delivery_receipt TEXT, knowledge_context TEXT,
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
        );
        CREATE INDEX idx_research_jobs_session ON research_jobs(session_id, created_at);
        PRAGMA user_version=18;
        """)
    db.execute("BEGIN")
    rebuild_message_relations(db)
    db.commit()


@pytest.fixture
def finished_release(tmp_path):
    db = tmp_path / "main.db"
    with closing(sqlite3.connect(db)) as source:
        initialize_format_18(source)
    release = tmp_path / "release-result.json"
    commit, digest = "a" * 40, "b" * 64
    candidate = str(tmp_path / "release")
    binding = {"db_path": str(db), "device": db.stat().st_dev, "inode": db.stat().st_ino}
    records = {
        "release-result": {
            "commit": commit, "candidate": candidate, "main_format": 18,
            "converted_baseline_sha256": digest, "handoff_request_id": "prior",
            "candidate_verified": True, "deployed": True, "browser_passed": True, "storage_current": True,
            "saved_agents_and_sessions_preserved": True, "served_assets_match": True,
            "credential_cleanup": {"db_path": str(db), "revoked": True,
                                   "fresh_connection_revocation_confirmed": True, "raw_credential_removed": True},
        },
        "storage-before-start": {"commit": commit, "database": binding, "handoff": "prior", "proof_sha256": digest},
        "storage-after-start": {"passed": True, "main_format_version": 18},
        "handoff-receipt": {"commit": commit, "request_id": "prior"},
        "old-source-retirement": {"commit": commit, "candidate": candidate, "deployed": True,
                                  "retired": True, "status": "retired", "release_result": str(release),
                                  "forced": False, "persistent_data_removed": False},
    }
    for name, data in records.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(data))
    return db
