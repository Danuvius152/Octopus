"""Shared temporary installation preparation; no resources at import time."""

import json
import sqlite3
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
        "research_dir": str(tmp_path / "research"),
        "wiki_dir": str(tmp_path / "wiki"),
        "agents_dir": str(tmp_path / "agents"),
        "applications_dir": str(tmp_path / "apps"),
        "default_working_dir": str(tmp_path / "workspace"),
        "host": "127.0.0.1", "port": 43211, "enable_tunnel": False, "debug": False,
    }
    config_file = tmp_path / "settings.json"
    config_file.write_text(json.dumps(paths))
    return Settings(_env_file=None, **paths), config_file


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
