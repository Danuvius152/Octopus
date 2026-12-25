"""Supported recovery metadata stays readable before ordinary Store admission."""

import sqlite3
from contextlib import closing

import pytest

from server.config import settings
from server.storage_verification import verify_storage
from server.wiki import recovery_state, schema
from server.wiki.recovery import Metadata
from server.wiki.registry import WikiRegistry
from server.wiki.store import WikiError
from tests.test_wiki_format_admission import registered_account as registered_account
from tests.test_wiki_job_event_migration import baseline as baseline
from tests.wiki_current_storage import facts


async def test_current_uncertain_metadata_is_available_without_opening_an_ordinary_store(registered_account, monkeypatch):
    root, state, registration, owner = registered_account
    path = state / "index.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE filesystem_state SET uncertain='Original unresolved filesystem reception'")
        db.commit()
        original = facts(db)
    original_bytes, config_bytes = path.read_bytes(), (state / "config.json").read_bytes()
    registry = WikiRegistry()

    def no_store(*args, **kwargs):
        raise AssertionError("Recovery metadata must not depend on ordinary Store admission")

    monkeypatch.setattr(registry, "store", no_store)
    try:
        snapshot = Metadata(registry, owner).snapshot()
        assert snapshot["filesystem"]["uncertain"] == "Original unresolved filesystem reception"
        assert snapshot["vault_id"] == registration["vault_id"]
        assert path.read_bytes() == original_bytes and (state / "config.json").read_bytes() == config_bytes
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION
            assert facts(db) == original
    finally:
        registry.close()


@pytest.mark.parametrize("loss", [*recovery_state.TABLES, "guard", "protocol"])
async def test_index_repair_does_not_recreate_lost_recovery_facts(baseline, loss):
    root, state, registration = baseline
    path = state / "index.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        original_jobs = list(db.execute("SELECT * FROM jobs ORDER BY id"))
        db.execute("DROP TABLE search_fts")
        if loss == "guard":
            db.execute("DROP TRIGGER filesystem_recovery_update_guard")
        elif loss == "protocol":
            db.execute("DELETE FROM wiki_protocols WHERE name='filesystem_recovery'")
        else:
            db.execute("DROP TABLE " + loss)
        db.commit()
    original_bytes = path.read_bytes()
    with pytest.raises((WikiError, RuntimeError)):
        verify_storage(settings)
    assert path.read_bytes() == original_bytes
    with closing(sqlite3.connect(path)) as db:
        assert list(db.execute("SELECT * FROM jobs ORDER BY id")) == original_jobs
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='search_fts'").fetchone() is None


async def test_completed_recovery_remains_readable_after_cross_home_transfer(tmp_path, monkeypatch):
    from server.database import Database
    from server.portability import export_account, import_account
    from server.wiki.recovery import RecoveryManager
    from tests.accounts import create_account
    from tests.installation_settings import installation_settings

    home = tmp_path / "source"
    config, _ = installation_settings(home)
    working = home / "workspace"
    working.mkdir()
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    try:
        owner, _ = await create_account(database, extra_roots=[working])
        agent = await database.get_system_agent(owner["id"])
    finally:
        await database.close()

    vault = home / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Note\nBody.\n")
    registry = WikiRegistry()
    try:
        registry.configure(owner["id"], vault, agent["id"])
        store = registry.store(owner["id"])
        store.refresh()
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE filesystem_state SET uncertain='Lost event' WHERE singleton=1")
        registry.block(owner["id"])
        manager = RecoveryManager(registry)
        planned = manager.plan(owner["id"])
        rid = planned["recovery_id"]
        approved = manager.approve(owner["id"], rid, planned["plan_hash"])
        # Advance through mapping_applied -> rebuilding/handoff -> complete.
        state_row = manager.apply(owner["id"], rid, approved["plan_hash"])
        while state_row["phase"] != "complete":
            state_row = manager.apply(owner["id"], rid, approved["plan_hash"])
        assert state_row["phase"] == "complete"
        source_root = str(vault)
    finally:
        registry.close()

    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    target_home = tmp_path / "target"
    restored = import_account(archive, home=target_home)
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)

    registry = WikiRegistry()
    try:
        manager = RecoveryManager(registry)
        snap = manager.inspect(owner["id"])
        assert snap["recovery"]["recovery_id"] == rid
        assert snap["recovery"]["phase"] == "complete"
        assert manager.status(owner["id"], rid)["phase"] == "complete"
        assert manager.full_plan(owner["id"], rid)["plan_hash"] == planned["plan_hash"]
        exported = manager.export(owner["id"])
        assert exported["path"]
        metadata = Metadata(registry, owner["id"])
        with metadata.connect() as db:
            row = metadata.record(db, rid)
            assert row["root"] == source_root
            assert row["root"] != str(metadata.root)

        # Incomplete recovery with mismatched root must still raise 409.
        with closing(sqlite3.connect(metadata.db_path)) as db, db:
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute("DROP TRIGGER filesystem_recovery_update_guard")
            db.execute("UPDATE filesystem_recoveries SET phase='prepared' WHERE id=?", (rid,))
            db.execute(recovery_state.TRIGGERS["filesystem_recovery_update_guard"])
        with metadata.connect() as db:
            with pytest.raises(WikiError, match="binding") as exc:
                metadata.record(db, rid)
            assert exc.value.status == 409

        # Completed recovery with mismatched vault_id must still raise 409.
        with closing(sqlite3.connect(metadata.db_path)) as db, db:
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute("DROP TRIGGER filesystem_recovery_update_guard")
            db.execute("UPDATE filesystem_recoveries SET phase='complete', vault_id='other-vault' WHERE id=?", (rid,))
            db.execute(recovery_state.TRIGGERS["filesystem_recovery_update_guard"])
        with metadata.connect() as db:
            with pytest.raises(WikiError, match="binding") as exc:
                metadata.record(db, rid)
            assert exc.value.status == 409
    finally:
        registry.close()
