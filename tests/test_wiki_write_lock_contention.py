"""Real external SQLite write locks exercise all nine Wiki independent write blocks (B7/B13)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.config import settings
from server.wiki import (
    job_execution,
    job_items,
    materials,
    protocols,
    revise,
    storage,
)
from server.wiki.history import WikiHistory
from server.wiki.jobs import WikiJobs
from server.wiki.registry import WikiRegistry
from server.wiki.store import WikiDatabaseBusy, WikiError, WikiStore, revision


@contextlib.contextmanager
def external_write_lock(db_path: Path):
    conn = sqlite3.connect(db_path, timeout=0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture
def fast_busy(monkeypatch):
    real_connect = storage.connect

    @contextlib.contextmanager
    def short_connect(path, health, *, write=True, create=False, timeout=30):
        with real_connect(path, health, write=write, create=create, timeout=min(timeout, 0.05)) as db:
            yield db

    monkeypatch.setattr(storage, "connect", short_connect)


@pytest.fixture
def wiki_env(tmp_path, monkeypatch, fast_busy):
    monkeypatch.setattr(settings, "wiki_dir", str(tmp_path / "state"))
    root = tmp_path / "vault"
    root.mkdir()
    (root / "note.md").write_bytes(b"# Note\nOriginal body.\n")
    reg = WikiRegistry()
    reg.configure(None, root, "curator")
    reg.health.open_admission()
    store = reg.store(None)
    history = WikiHistory(store)
    jobs = WikiJobs(None, store=store, registration=reg.config(None))
    try:
        yield reg, store, history, jobs, root
    finally:
        reg.close()


def test_revise_no_change_under_external_write_lock(wiki_env, monkeypatch):
    reg, store, history, _jobs, _root = wiki_env
    doc = store.read("note.md")
    curation = SimpleNamespace(store=store, history=history)
    body = SimpleNamespace(
        doc=doc["id"], expected_revision=doc["revision"], operation="no_change",
        reason="checked", item_doc=None,
    )
    entered = False
    locker = None
    real_blob = history.blob

    def lock_before_write(data):
        nonlocal entered, locker
        res = real_blob(data)
        entered = True
        locker = sqlite3.connect(store.db_path, timeout=0)
        locker.execute("BEGIN IMMEDIATE")
        return res

    monkeypatch.setattr(history, "blob", lock_before_write)
    try:
        with pytest.raises(WikiError) as exc:
            revise.revise(curation, body, "human", None)
        assert entered
        assert exc.value.status == 503
        assert reg.health.cause is None
    finally:
        monkeypatch.setattr(history, "blob", real_blob)
        if locker is not None:
            locker.rollback()
            locker.close()

    result = revise.revise(curation, body, "human", None)
    assert result["changed"] is False and result["receipt_id"]


def test_cold_recovery_can_retry_after_external_writer_exits(wiki_env, monkeypatch):
    original, _, _, _, _ = wiki_env
    original.close()
    registry = WikiRegistry()
    recover = WikiHistory.recover

    def contested(history):
        with history.locked(), external_write_lock(history.store.db_path):
            return recover(history)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(WikiHistory, "recover", contested)
            with pytest.raises(WikiError, match="busy") as exc:
                registry.store(None)
            assert exc.value.status == 503
        assert registry.store(None).read("note.md")["path"] == "note.md"
    finally:
        registry.close()


@pytest.mark.parametrize("external", [False, True], ids=["refresh", "external-sync"])
def test_cold_index_contention_does_not_poison_recovery(wiki_env, monkeypatch, external):
    original, store, history, _, root = wiki_env
    doc_id = store.read("note.md")["id"]
    journal = history.state / "external-change.json"
    if external:
        with history.locked():
            paths = ["note.md", "moved.md"]
            journal.write_text(json.dumps({
                "version": 3, "phase": "dispatched", "id": uuid.uuid4().hex,
                "source_binding_protocol": 1, "before": history.capture_external(paths),
                "paths": paths, "actor": "app:sapphire", "reason": "rename",
            }))
            (root / "note.md").rename(root / "moved.md")
    original.close()
    registry = WikiRegistry()
    pending = WikiStore.pending_changes
    try:
        with contextlib.ExitStack() as stack:
            def contend_after_observation(candidate, **kwargs):
                changes = pending(candidate, **kwargs)
                stack.enter_context(external_write_lock(store.db_path))
                return changes

            patch = stack.enter_context(monkeypatch.context())
            patch.setattr(WikiStore, "pending_changes", contend_after_observation)
            with pytest.raises(WikiError, match="busy") as exc:
                registry.store(None)
            assert exc.value.status == 503 and registry.health.cause is None
            assert journal.exists() is external
        path = "moved.md" if external else "note.md"
        assert registry.store(None).read(doc_id)["path"] == path
        assert not journal.exists()
    finally:
        registry.close()


def test_history_recover_and_write_locked_under_external_write_lock(wiki_env, monkeypatch):
    reg, store, history, _jobs, _root = wiki_env

    # 1. history.recover() line ~696: lock right before protocols.set_withdrawal(db, False)
    with history.locked():
        with external_write_lock(store.db_path):
            with pytest.raises(WikiError) as exc:
                history.recover()
        assert exc.value.status == 503
        assert reg.health.cause is None
    history.recover()

    # 2. history.write_locked() line ~803 (creating new file -> detach_path)
    entered = False
    locker = None
    real_sync = store.synchronize

    def lock_after_sync(*args, **kwargs):
        nonlocal entered, locker
        res = real_sync(*args, **kwargs)
        entered = True
        locker = sqlite3.connect(store.db_path, timeout=0)
        locker.execute("BEGIN IMMEDIATE")
        return res

    monkeypatch.setattr(store, "synchronize", lock_after_sync)
    try:
        with pytest.raises(WikiError) as exc:
            history.write("created.md", b"# Created\n", None, "human", "create")
        assert entered
        assert exc.value.status == 503
        assert reg.health.cause is None
    finally:
        if locker is not None:
            locker.rollback()
            locker.close()

    assert not (store.root / "created.md").exists()
    monkeypatch.setattr(store, "synchronize", real_sync)
    history.write("created.md", b"# Created\n", None, "human", "create")
    assert (store.root / "created.md").read_bytes() == b"# Created\n"


def test_history_withdraw_external_both_sites_under_external_write_lock(wiki_env, monkeypatch):
    reg, store, history, _jobs, _root = wiki_env
    store.read("note.md")
    with history.locked():
        before = history.capture_external(["note.md"])
        entry = {
            "id": uuid.uuid4().hex, "version": 3, "source_binding_protocol": 1,
            "paths": ["note.md"], "before": before, "actor": "app:sapphire",
            "reason": "save", "restored": None, "phase": "prepared",
        }
        journal = history.state / "external-change.json"
        journal.write_text(json.dumps(entry))

        # Site A (~1413): lock right after 2nd read_external (right before set_withdrawal(True))
        reads = 0
        locker = None
        real_read = history.read_external

        def lock_on_second_read(*args, **kwargs):
            nonlocal reads, locker
            res = real_read(*args, **kwargs)
            reads += 1
            if reads == 2:
                locker = sqlite3.connect(store.db_path, timeout=0)
                locker.execute("BEGIN IMMEDIATE")
            return res

        monkeypatch.setattr(history, "read_external", lock_on_second_read)
        try:
            with pytest.raises(WikiError) as exc:
                history.withdraw_external(entry)
            assert reads == 2
            assert exc.value.status == 503
            assert reg.health.cause is None
        finally:
            monkeypatch.setattr(history, "read_external", real_read)
            if locker is not None:
                locker.rollback()
                locker.close()

        assert journal.exists()
        assert (history.state / "external-withdrawal.json").exists()
        # Recovering the interrupted withdrawal finishes cleanly once the lock is released.
        history.recover()
        assert not (history.state / "external-withdrawal.json").exists()
        assert not journal.exists()
        # Recreate the intent to exercise Site B (~1423) directly.
        journal.write_text(json.dumps(entry))

        # Site B (~1423): lock right after 2nd _unchanged_external (right before set_withdrawal(False))
        checks = 0
        real_unchanged = history._unchanged_external

        def lock_on_second_unchanged(*args, **kwargs):
            nonlocal checks, locker
            res = real_unchanged(*args, **kwargs)
            checks += 1
            if checks == 2:
                locker = sqlite3.connect(store.db_path, timeout=0)
                locker.execute("BEGIN IMMEDIATE")
            return res

        monkeypatch.setattr(history, "_unchanged_external", lock_on_second_unchanged)
        try:
            with pytest.raises(WikiError) as exc:
                history.withdraw_external(entry)
            assert checks == 2
            assert exc.value.status == 503
            assert reg.health.cause is None
        finally:
            monkeypatch.setattr(history, "_unchanged_external", real_unchanged)
            if locker is not None:
                locker.rollback()
                locker.close()

        assert not journal.exists()
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            protocols.set_withdrawal(db, False)
        assert not (history.state / "external-withdrawal.json").exists()


def test_jobs_recover_publication_and_creation_and_cancel_under_external_write_lock(wiki_env, monkeypatch):
    reg, store, history, jobs, root = wiki_env
    doc = store.read("note.md")
    job_id = uuid.uuid4().hex
    change_id = uuid.uuid4().hex
    out_raw = b"# Note\nUpdated body.\n"
    out_rev = revision(out_raw)
    (root / "note.md").write_bytes(out_raw)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO jobs(id,request_key,payload_hash,payload,status,items,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (job_id, f"req-{job_id}", "hash-" + job_id,
             json.dumps({"request": {}, "attempt": 1}), "verifying",
             job_items.encode([{"version": 1, "doc": doc["id"], "path": "note.md", "status": "verifying"}]),
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        db.execute(
            "INSERT INTO changes(id,path,before_hash,after_hash,actor,reason,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (change_id, "note.md", doc["revision"], out_rev, "agent", "organize", "applied", "2026-01-01T00:00:00+00:00"),
        )
        db.execute(
            "INSERT INTO change_retention(change_id,document_id,before_available,after_available,resolved_at) VALUES(?,?,?,?,NULL)",
            (change_id, doc["id"], 0, 1),
        )
        db.execute(
            "INSERT INTO job_publications(change_id,job_id,source_doc,output_path,input_revision,output_revision,indexed) VALUES(?,?,?,?,?,?,0)",
            (change_id, job_id, doc["id"], "note.md", doc["revision"], out_rev),
        )
        db.execute(
            "INSERT INTO operation_receipts(id,job_id,item_doc,doc_id,path,input_revision,output_revision,operation,reason,change_id,created_at,details) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, job_id, doc["id"], doc["id"], "note.md", doc["revision"], out_rev,
             "organize", "test", change_id, "2026-01-01T00:00:00+00:00", "{}"),
        )

    # 1. jobs.recover_publication (~1357): lock right after store.read() returns.
    real_read = store.read
    locker = None
    armed = False

    def lock_after_read(*args, **kwargs):
        nonlocal locker, armed
        res = real_read(*args, **kwargs)
        armed = True
        locker = sqlite3.connect(store.db_path, timeout=0)
        locker.execute("BEGIN IMMEDIATE")
        return res

    item = {"doc": doc["id"], "path": "note.md", "status": "running"}
    monkeypatch.setattr(store, "read", lock_after_read)
    try:
        with pytest.raises(WikiDatabaseBusy):
            jobs.recover_publication(job_id, item)
        assert armed
        assert item["status"] == "running" and not item.get("index_complete")
        assert reg.health.cause is None
    finally:
        monkeypatch.setattr(store, "read", real_read)
        if locker is not None:
            locker.rollback()
            locker.close()

    assert jobs.recover_publication(job_id, item) is True
    assert item["status"] == "done" and item["index_complete"] is True
    with store.connect() as db:
        assert db.execute("SELECT indexed FROM job_publications WHERE change_id=?", (change_id,)).fetchone()[0] == 1

    # 2. job_execution cancel verify (~346): lock right after store.read(..., expected_revision=...) returns.
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (job_id,))
        db.execute("UPDATE job_publications SET indexed=0 WHERE change_id=?", (change_id,))
    job = jobs.get(job_id)
    armed = False

    def lock_after_cancel_read(*args, **kwargs):
        nonlocal locker, armed
        res = real_read(*args, **kwargs)
        if kwargs.get("expected_revision") == out_rev:
            armed = True
            locker = sqlite3.connect(store.db_path, timeout=0)
            locker.execute("BEGIN IMMEDIATE")
        return res

    monkeypatch.setattr(job_execution, "registry", reg)
    monkeypatch.setattr(store, "read", lock_after_cancel_read)
    try:
        with pytest.raises(WikiError) as exc:
            job_execution.reconcile_cancelled_effects(jobs, job, manager=None)
        assert armed
        assert exc.value.status == 503
        assert reg.health.cause is None
    finally:
        monkeypatch.setattr(store, "read", real_read)
        if locker is not None:
            locker.rollback()
            locker.close()

    assert job_execution.reconcile_cancelled_effects(jobs, jobs.get(job_id), manager=None) is True
    with store.connect() as db:
        assert db.execute("SELECT indexed FROM job_publications WHERE change_id=?", (change_id,)).fetchone()[0] == 1

    # 3. jobs.recover_creation (~1434): bound reservation -> lock right after store.read() returns.
    new_raw = b"# Created Note\nBody.\n"
    new_rev = revision(new_raw)
    (root / "new.md").write_bytes(new_raw)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        created_row = store._index(db, "new.md", raw=new_raw)
        res_id = uuid.uuid4().hex
        create_change = uuid.uuid4().hex
        db.execute(
            "INSERT INTO wiki_job_grants(job_id,version,vault_id,registration_generation,creation_purpose,policy,created_at) VALUES(?,2,?,?,'requested_knowledge_page','{}',?)",
            (job_id, jobs.registration["vault_id"], jobs.registration["registration_generation"],
             "2026-01-01T00:00:00+00:00"),
        )
        db.execute(
            "INSERT INTO wiki_path_reservations(id,job_id,path,path_key,purpose,state,document_id,change_id,output_revision) VALUES(?,?,?,?,?,'reserved',NULL,NULL,NULL)",
            (res_id, job_id, "new.md", "new.md", "requested_knowledge_page"),
        )
        db.execute(
            "INSERT INTO changes(id,path,before_hash,after_hash,actor,reason,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (create_change, "new.md", None, new_rev, "agent", "create", "prepared", "2026-01-01T00:00:00+00:00"),
        )
        db.execute(
            "INSERT INTO change_retention(change_id,document_id,before_available,after_available,resolved_at) VALUES(?,?,?,?,NULL)",
            (create_change, created_row["id"], 0, 1),
        )
        db.execute(
            "UPDATE wiki_path_reservations SET state='prepared',document_id=?,change_id=?,output_revision=? WHERE id=?",
            (created_row["id"], create_change, new_rev, res_id),
        )
        db.execute("UPDATE changes SET status='applied' WHERE id=?", (create_change,))
        db.execute("UPDATE wiki_path_reservations SET state='bound' WHERE id=?", (res_id,))
        db.execute(
            "INSERT INTO operation_receipts(id,job_id,item_doc,doc_id,path,input_revision,output_revision,operation,reason,change_id,created_at,details) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, job_id, created_row["id"], created_row["id"], "new.md", None, new_rev,
             "save", "create", create_change, "2026-01-01T00:00:00+00:00",
             json.dumps({"creation_reservation_id": res_id})),
        )

    c_item = {"kind": "creation", "reservation_id": res_id, "path": "new.md", "status": "running"}
    armed = False
    monkeypatch.setattr(store, "read", lock_after_read)
    try:
        with pytest.raises(WikiDatabaseBusy):
            jobs.recover_creation(job_id, c_item)
        assert armed
        assert c_item["status"] == "running" and not c_item.get("index_complete")
        assert reg.health.cause is None
    finally:
        monkeypatch.setattr(store, "read", real_read)
        if locker is not None:
            locker.rollback()
            locker.close()

    assert jobs.recover_creation(job_id, c_item) is True
    assert c_item["status"] == "done" and c_item["index_complete"] is True


def test_materials_find_pure_read_hit_stale_lock_and_concurrent_change(wiki_env, monkeypatch):
    reg, store, history, _jobs, root = wiki_env
    raw = (root / "note.md").read_bytes()
    indexed_calls = 0
    real_index = store._index

    def spy_index(*args, **kwargs):
        nonlocal indexed_calls
        indexed_calls += 1
        return real_index(*args, **kwargs)

    monkeypatch.setattr(store, "_index", spy_index)

    # 1. Fresh candidate hit is pure read-only under an external write lock.
    with external_write_lock(store.db_path):
        found = materials._find_current(store, raw, markdown_only=False)
    assert found is not None and found["path"] == "note.md"
    assert indexed_calls == 0

    # 2. Stale index signature triggers write refresh; external lock yields 503 without failing service health.
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE documents SET signature='stale:0:v3' WHERE path='note.md'")
    with external_write_lock(store.db_path):
        with pytest.raises(WikiError) as exc:
            materials._find_current(store, raw, markdown_only=False)
    assert exc.value.status == 503
    assert reg.health.cause is None
    assert indexed_calls == 0

    # Once unlocked, stale refresh succeeds and updates signature.
    found = materials._find_current(store, raw, markdown_only=False)
    assert found is not None and found["path"] == "note.md"
    assert indexed_calls == 1


@pytest.mark.parametrize("phase", ["fresh", "before-lock", "during-index"])
def test_material_change_during_lookup_rolls_back_stale_projection(wiki_env, monkeypatch, phase):
    _, store, _, _, root = wiki_env
    path = root / "note.md"
    raw = path.read_bytes()
    stamp = path.stat()
    if phase != "fresh":
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE documents SET signature='stale:1:v3' WHERE path='note.md'")
    verify = materials._verified_snapshot

    def change_after_read(*args):
        row = verify(*args)
        path.write_bytes(raw.replace(b"Original", b"Modified"))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        return row

    if phase == "during-index":
        index = store._index

        def change_before_index(*args, **kwargs):
            path.write_bytes(b"new file contents")
            return index(*args, **kwargs)

        monkeypatch.setattr(store, "_index", change_before_index)
    else:
        monkeypatch.setattr(materials, "_verified_snapshot", change_after_read)
    assert materials._find_current(store, raw, markdown_only=False) is None
    if phase != "fresh":
        with store.connect() as db:
            assert db.execute("SELECT signature FROM documents WHERE path='note.md'").fetchone()[0] == "stale:1:v3"
    assert materials.find(store, raw) is None
    with store.connect() as db:
        assert db.execute("SELECT revision FROM documents WHERE path='note.md'").fetchone()[0] == revision(path.read_bytes())
