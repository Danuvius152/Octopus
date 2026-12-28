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


def seed_writer_coverage(db_path: str) -> None:
    """Model a fresh installation that registered writers before its first App."""
    runtime = Path(db_path + ".runtime")
    runtime.mkdir(exist_ok=True)
    with (runtime / "coverage.json").open("x") as stream:
        json.dump({"handles": True}, stream)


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
