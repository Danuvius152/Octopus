"""Registered Sapphire account and disk-backed Wiki for bridge tests."""

import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from server.config import settings
from server.database import Database
from server.wiki.history import WikiHistory, atomic
from server.wiki.registry import registry
from tests.accounts import create_account


def archive(row, history, tid):
    item = Path(row["app_dir"] + ".data") / "trash/obv" / tid
    item.mkdir(parents=True)
    (item / "info.json").write_text(json.dumps({"id": tid, "path": "note.md"}))
    history.store.path("note.md").rename(item / "file")
    return item


def journal_delete(history, before, root):
    relative, = before
    tid, operation = uuid.uuid4().hex, uuid.uuid4().hex
    archive = root / tid
    archive.mkdir(parents=True)
    (archive / "info.json").write_text(json.dumps({"id": tid, "path": relative}))
    entry = {
        "version": 3, "phase": "dispatched", "source_binding_protocol": 1,
        "id": operation, "before": before, "paths": [relative], "actor": "app:sapphire",
        "reason": "delete", "trash_root": str(root),
        "delete_receipt": {"source": "sapphire.delete.200", "operation_id": operation,
                           "document_id": before[relative]["document_id"], "trash_id": tid},
    }
    history.store.path(relative).rename(archive / "file")
    atomic(history.state / "external-change.json", json.dumps(entry).encode())
    return archive, entry


@asynccontextmanager
async def sapphire_account(tmp_path, monkeypatch):
    database = Database(":memory:")
    await database.initialize()
    owner, token = await create_account(database, extra_roots=[tmp_path])
    agent = await database.get_system_agent(owner["id"])
    app_dir = tmp_path / "sapphire"
    app_dir.mkdir()
    root = tmp_path / "sapphire.data" / "vaults" / "obv" / "repo"
    root.mkdir(parents=True)
    data = tmp_path / "sapphire.data"
    (data / "registry.json").write_text(json.dumps({"vaults": [{"id": "obv"}]}))
    monkeypatch.setattr(settings, "wiki_dir", str(tmp_path / "state"))
    registry.configure(owner["id"], root, agent["id"], "sapphire")
    store = registry.store(owner["id"])
    (root / "note.md").write_bytes(b"original")
    (root / "unchanged.md").write_bytes(b"unrelated text")
    (root / "huge.pdf").write_bytes(b"unread PDF")
    (root / "video.mp4").write_bytes(b"unread video")
    store.refresh()
    try:
        yield {"id": "sapphire", "app_dir": str(app_dir), "user_id": owner["id"]}, WikiHistory(store), database, owner, token
    finally:
        registry.close()
        await database.close()


@pytest.fixture
async def sapphire(tmp_path, monkeypatch):
    async with sapphire_account(tmp_path, monkeypatch) as (row, history, *_):
        yield row, history
