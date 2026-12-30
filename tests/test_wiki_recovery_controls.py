"""Recovery interruption and source controls never use a registered real vault."""

import asyncio
import hashlib
import json
import os
import sqlite3
import struct
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.wiki import job_events, job_notifications, origins, recovery_state, registry
from server.wiki.events import FileChanges
from server.wiki.jobs import WikiJobs
from server.wiki.store import WikiError, WikiStore
from tests import wiki_api as wiki_api
from tests.test_wiki_owner_recovery import apply, approve, finish, plan, sql
from tests.test_wiki_owner_recovery import client as client
from tests.test_wiki_owner_recovery import uncertain as uncertain
from tests.test_wiki_source_bindings import source
from tests.wiki_current_storage import remove_job_id_uniqueness


def handle():
    return next(iter(registry.recoveries()._handles.values()))


async def stage(client, result, wanted):
    for _ in range(12):
        status = (await client.get(f"/api/wiki/recovery/{result['recovery_id']}", headers=client.headers)).json()
        if status["phase"] == wanted:
            return status
        response = await apply(client, result)
        assert response.status_code == 200, response.text
    raise AssertionError("Recovery did not reach its bounded stage")


async def test_recovery_records_an_oversized_file_without_reopening_uncertainty(uncertain, monkeypatch):
    from server.wiki import store as storage

    client, root, _, _, _ = uncertain
    monkeypatch.setattr(storage, "MAX_DOCUMENT_BYTES", 128)
    oversized = root / "Library/oversized.md"
    oversized.write_bytes(b"x" * 129)
    read_bytes = Path.read_bytes

    def no_unbounded_body(path):
        assert path != oversized, "Recovery must reject before loading the whole original body"
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", no_unbounded_body)
    result = await plan(client)
    await approve(client, result)
    completed = await finish(client, result)
    assert completed["phase"] == "complete"
    read = await client.get("/api/wiki/read", headers=client.headers, params={"doc": "Library/oversized.md"})
    assert read.status_code == 413, read.text
    healthy = await client.get("/api/wiki/read", headers=client.headers, params={"doc": "Library/note.md"})
    assert healthy.status_code == 200, healthy.text
    assert healthy.json()["index_status"] == "partial"
    assert read_bytes(oversized) == b"x" * 129


@pytest.mark.parametrize("complete", [False, True])
async def test_recovery_receivers_keep_service_health_through_registration_replacement(uncertain, complete):
    client, root, _, original, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    if complete:
        await approve(client, result)
        await finish(client, result)
        receiver = registry.store(owner).events.journal
    else:
        receiver = handle().observer.journal
    if not complete:
        assert receiver.health is registry.health
        return
    current = registry.store(owner).read(original["path"])
    from server.agent_manager import AgentManager

    created = await AgentManager(wiki_api.session_manager.db).create_agent(name="Replacement curator", user_id=owner)
    configured = await client.put("/api/wiki/config", headers=client.headers,
                                  json={"root": str(root), "curator_agent_id": created["id"]})
    assert configured.status_code == 200, configured.text
    read = await client.get("/api/wiki/read", params={"doc": original["path"]}, headers=client.headers)
    assert read.status_code == 200, read.text
    assert read.json()["id"] == current["id"]
    assert read.json()["content"] == "# Original\nKeep this argument and its conditions.\n"
    assert registry.store(owner).events.journal.health is registry.health


async def test_offline_body_root_keeps_recovery_diagnostics_and_evidence_available(uncertain):
    client, root, store, original, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    registry.recoveries().close()
    registry.recoveries().resume()
    before = sql(store, "SELECT * FROM filesystem_state")
    identities = sql(store, "SELECT * FROM document_identities")
    offline = root.with_name("offline-vault")
    root.rename(offline)
    try:
        inspected = await client.get("/api/wiki/recovery", headers=client.headers)
        assert inspected.status_code == 200, inspected.text
        assert inspected.json()["root_available"] is False
        assert inspected.json()["filesystem"] == before[0]
        status = await client.get(f"/api/wiki/recovery/{result['recovery_id']}", headers=client.headers)
        assert status.status_code == 200, status.text
        saved = await client.get(result["plan_url"], headers=client.headers)
        assert saved.status_code == 200 and saved.json()["plan_hash"] == result["plan_hash"]
        exported = await client.post("/api/wiki/recovery/export", headers=client.headers)
        assert exported.status_code == 200, exported.text
        receipt = exported.json()
        raw = Path(receipt["path"]).read_bytes()
        assert len(raw) == receipt["bytes"] and hashlib.sha256(raw).hexdigest() == receipt["sha256"]
        assert json.loads(raw)["root_available"] is False
        refused = await client.post("/api/wiki/recovery/plan", headers=client.headers, json={"retain": []})
        assert refused.status_code in {409, 503}, refused.text
        refused = await apply(client, result)
        assert refused.status_code in {409, 503}, refused.text
        assert sql(store, "SELECT * FROM filesystem_state") == before
        assert sql(store, "SELECT * FROM document_identities") == identities
        assert not root.exists()
        assert (offline / original["path"]).read_bytes() == b"# Original\nKeep this argument and its conditions.\n"
    finally:
        offline.rename(root)


@pytest.mark.parametrize("when", ["prepared", "mapping_applied", "rebuilding", "handoff"])
async def test_new_after_cutoff_receipt_survives_until_ordinary_application(uncertain, monkeypatch, when):
    client, root, store, original, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    await approve(client, result)
    manager = registry.recoveries()
    h = handle()
    path, raw = "Library/after-cutoff.md", b"# New\nThis arrived after the approved prefix.\n"

    def receive_new():
        (root / path).write_bytes(raw)
        manager.flush(owner)

    if when in {"prepared", "mapping_applied", "handoff"}:
        await stage(client, result, when)
        receive_new()
    else:
        prepare = manager._prepare
        received = False

        def during_prepare(*args):
            nonlocal received
            if not received:
                receive_new()
                received = True
            return prepare(*args)

        monkeypatch.setattr(manager, "_prepare", during_prepare)
    completed = await finish(client, result)
    assert completed["completion_receipt"]
    batches = sql(store, "SELECT * FROM filesystem_inbox WHERE seq>?", (result["cutoff"],))
    assert batches and all(row["status"] == "pending" and row["payload"] for row in batches)
    assert any(record.get("path") == path for row in batches for record in json.loads(row["payload"])["records"])
    observed = h.observer
    current = registry.store(owner)
    assert current.events is observed and not observed._closed and observed.journal.recovery is None
    assert current.read(original["path"])["id"] == result["files"][0]["document_id"]
    assert current.read(path)["revision"] == hashlib.sha256(raw).hexdigest()
    assert (root / path).read_bytes() == raw
    assert all(row["status"] == "applied" for row in sql(store, "SELECT status FROM filesystem_inbox WHERE seq>?", (result["cutoff"],)))


async def test_explicit_retention_preserves_identity_aliases_history_and_opaque_origin(uncertain):
    client, root, store, original, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    opaque = {"doc_id": original["id"], "revision": original["revision"], "status": "invalid",
              "proof": {"format": "unknown-test-version", "opaque": ["retain", 42]}}
    with sqlite3.connect(store.db_path) as db:
        db.execute("PRAGMA recursive_triggers=ON")
        origins.put(db, original["id"], opaque)
    aliases = sql(store, "SELECT * FROM uid_aliases")
    history = sql(store, "SELECT * FROM changes")
    raw = (root / original["path"]).read_bytes()
    result = await plan(client, [{"doc": original["id"], "path": original["path"], "expected_revision": original["revision"]}])
    assert result["files"][0]["document_id"] == original["id"] and result["files"][0]["retained"]
    full = await client.get(result["plan_url"], headers=client.headers)
    assert full.status_code == 200 and recovery_state.digest(full.json()["plan"]) == result["plan_hash"]
    await approve(client, result)
    await finish(client, result)
    assert registry.store(owner).read(original["id"])["id"] == original["id"]
    assert sql(store, "SELECT * FROM uid_aliases") == aliases
    assert sql(store, "SELECT * FROM changes") == history
    with registry.store(owner).connect() as db:
        after = origins.get(db, original["id"])
    assert after["proof"] == opaque["proof"] and after["status"] == "invalid"
    assert (root / original["path"]).read_bytes() == raw


@pytest.mark.parametrize("interrupted", [False, True])
async def test_retained_consumer_never_rebinds_to_replacement_at_old_source_path(client, tmp_path, monkeypatch, interrupted):
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    root = tmp_path / "source-case"
    (root / "Library").mkdir(parents=True)
    (root / "Library/note.md").write_bytes(b"# Source\nThe original condition.\n")
    (root / "Library/consumer.md").write_bytes(source("note.md"))
    await wiki_api.configure(client, root)
    store = registry.store(owner)
    original, consumer = store.read("Library/note.md"), store.read("Library/consumer.md")
    assert consumer["metadata"]["source_refs"][0]["doc"] == original["id"]
    observation = sql(store, "SELECT observation_id FROM source_binding_head WHERE source_doc=?", (consumer["id"],))
    with store.connect() as db:
        bindings = [dict(row) for row in db.execute("SELECT * FROM source_bindings")]
        db.execute("UPDATE filesystem_state SET uncertain='Unknown replacement interval' WHERE singleton=1")
    consumer_raw = (root / consumer["path"]).read_bytes()
    with (root / original["path"]).open("rb"):
        (root / original["path"]).unlink()
        replacement = b"# Replacement\nA different condition at the old path.\n"
        (root / original["path"]).write_bytes(replacement)
    result = await plan(client, [{"doc": consumer["id"], "path": consumer["path"], "expected_revision": consumer["revision"]}])
    await approve(client, result)
    if interrupted:
        from server.wiki import store as store_module

        await stage(client, result, "mapping_applied")
        extract = store_module.extract

        def fail_consumer(raw, suffix):
            if raw == consumer_raw:
                raise MemoryError("temporary extraction failure")
            return extract(raw, suffix)

        with monkeypatch.context() as fault:
            fault.setattr(store_module, "extract", fail_consumer)
            response = await apply(client, result)
            assert response.status_code == 503 and "extraction interrupted" in response.text
            row, = sql(store, "SELECT phase,rebuild_cursor FROM filesystem_recoveries")
            assert row == {"phase": "mapping_applied", "rebuild_cursor": 0}
    await finish(client, result)
    current = registry.store(owner)
    assert current.read(original["path"])["id"] != original["id"]
    ref = current.read(consumer["id"])["metadata"]["source_refs"][0]
    assert ref["doc"] == original["id"] and ref["status"] == "missing"
    assert sql(store, "SELECT observation_id FROM source_binding_head WHERE source_doc=?", (consumer["id"],)) == observation
    for binding in bindings:
        assert sql(store, "SELECT * FROM source_bindings WHERE id=?", (binding["id"],)) == [binding]
    assert (root / consumer["path"]).read_bytes() == consumer_raw
    assert (root / original["path"]).read_bytes() == replacement


@pytest.mark.parametrize("retain_consumer", [False, True])
async def test_late_consumer_edit_keeps_source_policy_through_ordinary_handoff(client, tmp_path, retain_consumer):
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    root = tmp_path / "late-source-case"
    (root / "Library").mkdir(parents=True)
    (root / "Library/source.md").write_bytes(b"# Source\nThe original condition.\n")
    (root / "Library/consumer.md").write_bytes(source("source.md"))
    await wiki_api.configure(client, root)
    store = registry.store(owner)
    original, consumer = store.read("Library/source.md"), store.read("Library/consumer.md")
    with store.connect() as db:
        old_bindings = [dict(row) for row in db.execute("SELECT * FROM source_bindings")]
        db.execute("UPDATE filesystem_state SET uncertain='Unknown source replacement interval' WHERE singleton=1")
    (root / original["path"]).unlink()
    (root / original["path"]).write_bytes(b"# Replacement\nA different source at the same path.\n")
    retention = [{"doc": consumer["id"], "path": consumer["path"], "expected_revision": consumer["revision"]}] if retain_consumer else []
    result = await plan(client, retention)
    await approve(client, result)
    await stage(client, result, "mapping_applied")
    mapped = next(entry for entry in result["files"] if entry["path"] == consumer["path"])
    inode = (root / consumer["path"]).stat().st_ino
    with (root / consumer["path"]).open("ab") as target:
        target.write(b"\nA later body qualification; the source field is unchanged.\n")
    assert (root / consumer["path"]).stat().st_ino == inode
    registry.recoveries().flush(owner)
    late = sql(store, "SELECT * FROM filesystem_inbox WHERE seq>?", (result["cutoff"],))
    assert late and all(row["status"] == "pending" for row in late)
    await finish(client, result)
    assert sql(store, "SELECT * FROM filesystem_recovery_audit WHERE kind='pending_after_cutoff'")
    for received in late:
        handed_off = sql(store, "SELECT * FROM filesystem_inbox WHERE seq=?", (received["seq"],))[0]
        assert handed_off == received
    current = registry.store(owner)
    replacement = current.read(original["path"])
    after = current.read(consumer["path"])
    assert after["id"] == mapped["document_id"]
    ref = after["metadata"]["source_refs"][0]
    assert ref.get("doc") != replacement["id"]
    if retain_consumer:
        assert after["id"] == consumer["id"] and ref["doc"] == original["id"] and ref["status"] == "missing"
    else:
        assert after["id"] != consumer["id"] and ref["status"] == "unknown"
    assert sql(store, "SELECT path FROM document_identities WHERE id=?", (original["id"],)) == [{"path": None}]
    for binding in old_bindings:
        assert sql(store, "SELECT * FROM source_bindings WHERE id=?", (binding["id"],)) == [binding]
    for received in late:
        replayed = sql(store, "SELECT * FROM filesystem_inbox WHERE seq=?", (received["seq"],))[0]
        assert replayed["status"] == "applied"
        assert replayed["payload"] in ("", received["payload"])
        assert all(replayed[key] == received[key] for key in ("seq", "batch_id", "observer_epoch", "root_generation", "payload_hash"))


@pytest.mark.parametrize("when", ["prepared", "mapping_applied", "handoff"])
async def test_new_overflow_invalidates_approval_but_preserves_old_receipts(uncertain, when):
    client, _, store, _, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, when)
    audit = sql(store, "SELECT * FROM filesystem_recovery_audit ORDER BY rowid")
    h = handle()
    with h.observer._lock:
        h.observer.persist([{"type": "overflow"}])
        h.observer.process_record({"type": "overflow"})
    registry.recoveries().flush(owner)
    refused = await apply(client, result)
    assert refused.status_code in {409, 503}, refused.text
    assert sql(store, "SELECT uncertain FROM filesystem_state")[0]["uncertain"]
    assert sql(store, "SELECT * FROM filesystem_recovery_audit ORDER BY rowid")[:len(audit)] == audit
    revised = await plan(client)
    assert revised["recovery_id"] == result["recovery_id"] and revised["generation"] == result["generation"] + 1
    assert revised["plan_hash"] != result["plan_hash"] and not revised["approved"]
    assert (await apply(client, result)).status_code == 409
    await approve(client, revised)
    await finish(client, revised)


async def test_restart_reobserves_same_recovery_with_new_generation_and_never_replays_old_mapping(uncertain):
    client, _, store, original, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    await approve(client, result)
    mapped = await stage(client, result, "mapping_applied")
    old_epoch = handle().observer.epoch
    registry.close()
    registry.resume_access()
    assert (await client.get("/api/wiki/recovery", headers=client.headers)).status_code == 200
    assert (await apply(client, result)).status_code == 409
    revised = await plan(client)
    assert handle().observer.epoch != old_epoch
    assert revised["recovery_id"] == result["recovery_id"] and revised["generation"] == result["generation"] + 1
    await approve(client, revised)
    await finish(client, revised)
    mappings = sql(store, "SELECT sha256 FROM filesystem_recovery_audit WHERE kind='mapping' ORDER BY rowid")
    assert len(mappings) == 2 and mappings[0]["sha256"] == mapped["mapping_receipt"]
    assert registry.store(owner).read(original["path"])["id"] == revised["files"][0]["document_id"]


@pytest.mark.parametrize("committed", [False, True])
async def test_mapping_failure_before_or_after_commit_does_not_repeat_accepted_mapping(uncertain, monkeypatch, committed):
    client, root, store, original, _ = uncertain
    clock = SimpleNamespace(monotonic=lambda: 10)
    monkeypatch.setattr("server.wiki.events.time", clock)
    path = root / original["path"]
    path.rename(root.parent / "removed.md")
    path.write_bytes(b"# Replacement\n")
    result = await plan(client)
    assert result["cutoff"] > 0
    await approve(client, result)
    connect = WikiStore.connect

    @contextmanager
    def interrupt_mapping(current):
        with connect(current) as db:
            yield db
            mapping = db.in_transaction and db.execute(
                "SELECT 1 FROM filesystem_recoveries WHERE phase='mapping_applied'"
            ).fetchone()
            if mapping and not committed:
                raise RuntimeError("Before mapping commit")
        if mapping:
            raise RuntimeError("After mapping commit")

    with monkeypatch.context() as patch:
        patch.setattr(WikiStore, "connect", interrupt_mapping)
        with pytest.raises(RuntimeError, match="mapping commit"):
            await apply(client, result)
    row = sql(store, "SELECT * FROM filesystem_recoveries")[0]
    assert row["phase"] == ("mapping_applied" if committed else "prepared")
    assert len(sql(store, "SELECT * FROM filesystem_recovery_audit WHERE kind='mapping'")) == int(committed)
    clock.monotonic = lambda: 12
    (root / "Library/later.md").write_bytes(b"# Later\n")
    await finish(client, result)
    assert len(sql(store, "SELECT * FROM filesystem_recovery_audit WHERE kind='mapping'")) == 1
    read = await client.get("/api/wiki/read", params={"doc": original["path"]})
    assert read.status_code == 200 and read.json()["content"] == "# Replacement\n"
    assert read.json()["id"] == result["files"][0]["document_id"] != original["id"]
    assert (await client.get("/api/wiki/read", params={"doc": "Library/later.md"})).status_code == 200
    assert not sql(store, "SELECT seq FROM filesystem_inbox WHERE status='pending'")


async def test_same_observer_directory_move_can_finish_after_handoff(uncertain, monkeypatch):
    client, root, store, original, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    h.stop_pump()
    # Hold the second half of one kernel rename across receiver publication.
    read = os.read
    tail = []

    def split(fd, size):
        if fd != h.observer._fd:
            return read(fd, size)
        if tail:
            raise BlockingIOError
        data = read(fd, size)
        _, mask, cookie, length = struct.unpack_from("iIII", data)
        assert mask & 0x40 and cookie
        tail.append(data[16 + length:])
        return data[:16 + length]

    with monkeypatch.context() as patch:
        patch.setattr("server.wiki.events.time", SimpleNamespace(monotonic=lambda: 10))
        patch.setattr(os, "read", split)
        (root / "Library").rename(root / "Moved")
        await finish(client, result)
        assert tail and tail[0]
        patch.setattr(os, "read", lambda fd, n: tail.pop() if fd == h.observer._fd and tail else read(fd, n))
        (root / "Moved/note.md").touch()
        moved = await client.get("/api/wiki/read", params={"doc": "Moved/note.md"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["id"] == result["files"][0]["document_id"] != original["id"]
    rows = sql(store, "SELECT * FROM filesystem_inbox WHERE seq>? ORDER BY seq", (result["cutoff"],))
    assert len(rows) >= 2 and all(row["status"] == "applied" for row in rows)
    assert len({row["observer_epoch"] for row in rows}) == 1


@pytest.mark.parametrize("replace_immediately", [False, True])
async def test_directory_leaving_between_scan_and_cutoff_requires_a_new_plan(uncertain, monkeypatch, replace_immediately):
    client, root, store, _, _ = uncertain
    directory = root / "Spare"
    directory.mkdir()
    outside = root.parent / "outside"
    manager = registry.recoveries()
    scan = manager._scan

    def move_after_scan(h):
        snapshot = scan(h)
        directory.rename(outside)
        if replace_immediately:
            directory.mkdir()
        return snapshot

    monkeypatch.setattr("server.wiki.events.time", SimpleNamespace(monotonic=lambda: 10))
    with monkeypatch.context() as patch:
        patch.setattr(manager, "_scan", move_after_scan)
        refused = await client.post("/api/wiki/recovery/plan", json={"retain": []})
    assert refused.status_code == 409, refused.text
    pending = sql(store, "SELECT * FROM filesystem_inbox WHERE status='pending' ORDER BY seq")
    assert any(record.get("path") == "Spare" and record.get("mask", 0) & 0x40
               for row in pending for record in json.loads(row["payload"])["records"])
    assert (await client.get("/api/wiki/read", params={"doc": "Library/note.md"})).status_code == 503
    directory.mkdir(exist_ok=True)
    (directory / "note.md").write_text("# Replacement\n")
    (outside / "note.md").write_text("# Outside\n")
    result = await plan(client)
    assert sql(store, "SELECT * FROM filesystem_inbox WHERE status='pending' ORDER BY seq")[:len(pending)] == pending
    await approve(client, result)
    await finish(client, result)
    expected = next(item["document_id"] for item in result["files"] if item["path"] == "Spare/note.md")
    for removed in (False, True):
        if removed:
            (outside / "note.md").unlink()
        response = await client.get("/api/wiki/read", params={"doc": "Spare/note.md"})
        assert response.status_code == 200 and response.json()["id"] == expected
        assert response.json()["content"] == "# Replacement\n"


@pytest.mark.parametrize("before_plan", [True, False])
async def test_directory_move_out_preserves_watches_on_the_replacement(uncertain, monkeypatch, before_plan):
    client, root, _, original, _ = uncertain
    clock = SimpleNamespace(monotonic=lambda: 10)
    monkeypatch.setattr("server.wiki.events.time", clock)
    monkeypatch.setattr("server.wiki.recovery.Handle.start", lambda self: None)
    outside = root.parent / "moved"
    if before_plan:
        (root / "Library").rename(outside)
        (root / "Library").mkdir()
        (root / original["path"]).write_text("# First replacement\n")
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    if not before_plan:
        (root / "Library").rename(outside)
        registry.recoveries().flush(handle().metadata.user_id)
    await finish(client, result)
    if not before_plan:
        clock.monotonic = lambda: 12
        (root / "Library").mkdir()
        (root / original["path"]).write_text("# First replacement\n")

    async def identity():
        response = await client.get("/api/wiki/read", params={"doc": original["path"]})
        assert response.status_code == 200, response.text
        return response.json()["id"]

    first = await identity()
    assert first != original["id"]
    (outside / "note.md").unlink()
    assert await identity() == first
    path = root / original["path"]
    with path.open("rb"):
        path.unlink()
        path.write_text("# Second replacement\n")
    assert await identity() != first


@pytest.mark.parametrize("side", ["prefix", "tail"])
async def test_recovery_refuses_a_replaced_observer_epoch_without_consuming_receipts(uncertain, side):
    client, root, store, _, _ = uncertain
    result = await plan(client)
    (root / "Library/new.md").write_text("# New\n")
    registry.recoveries().flush(handle().metadata.user_id)
    if side == "prefix":
        result = await plan(client)
    await approve(client, result)
    row = sql(store, "SELECT * FROM filesystem_inbox WHERE status='pending' ORDER BY seq DESC")[0]
    assert (row["seq"] <= result["cutoff"]) == (side == "prefix")
    sql(store, "UPDATE filesystem_inbox SET observer_epoch='other' WHERE seq=?", (row["seq"],))
    refused = await apply(client, result)
    assert refused.status_code == 409, refused.text
    assert sql(store, "SELECT phase FROM filesystem_recoveries") == [{"phase": "prepared"}]
    sql(store, "UPDATE filesystem_inbox SET observer_epoch=? WHERE seq=?", (row["observer_epoch"], row["seq"]))
    assert sql(store, "SELECT * FROM filesystem_inbox WHERE seq=?", (row["seq"],)) == [row]
    await finish(client, result)
    assert (await client.get("/api/wiki/read", params={"doc": "Library/new.md"})).status_code == 200


async def test_derived_rebuild_failure_retains_mapping_and_continuous_reception(uncertain, monkeypatch):
    client, root, store, original, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    await approve(client, result)
    mapped = await stage(client, result, "mapping_applied")
    h = handle()

    def fail_index(*args, **kwargs):
        (root / "Library/while-failing.md").write_bytes(b"# Received during indexing failure\n")
        raise RuntimeError("Injected derived rebuild fault")

    with monkeypatch.context() as patch:
        patch.setattr(h.store, "_index", fail_index)
        with pytest.raises(RuntimeError, match="derived rebuild fault"):
            await apply(client, result)
    registry.recoveries().flush(owner)
    row = sql(store, "SELECT * FROM filesystem_recoveries")[0]
    assert row["phase"] == "mapping_applied" and row["rebuild_cursor"] == 0
    assert row["mapping_receipt"] == mapped["mapping_receipt"]
    assert not h.observer._closed and sql(store, "SELECT * FROM filesystem_inbox WHERE status='pending'")
    await finish(client, result)
    assert registry.store(owner).read(original["path"])["id"] == result["files"][0]["document_id"]
    assert registry.store(owner).read("Library/while-failing.md")["characters"] > 0


async def test_handoff_retry_keeps_receiving_on_the_installed_permit(uncertain, monkeypatch):
    from server.wiki.event_inbox import EventInbox

    client, root, store, original, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    h.stop_pump()

    def unavailable(*args, **kwargs):
        raise WikiError("Handoff interrupted", 503)

    with monkeypatch.context() as patch:
        patch.setattr(EventInbox, "arm", unavailable)
        assert (await apply(client, result)).status_code == 503
        patch.setattr(EventInbox, "__init__", unavailable)
        assert (await apply(client, result)).status_code == 503
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 503
    (root / "Library/new.md").write_text("# During handoff\n")
    registry.recoveries().flush(h.metadata.user_id)
    pending = sql(store, "SELECT * FROM filesystem_inbox WHERE status='pending'")
    assert pending and all(batch["seq"] > result["cutoff"] for batch in pending)
    await finish(client, result)
    assert sql(store, "SELECT * FROM filesystem_inbox WHERE status='pending'") == pending
    read = await client.get("/api/wiki/read", params={"doc": "Library/new.md"})
    assert read.status_code == 200 and read.json()["content"] == "# During handoff\n"


@pytest.mark.parametrize("timeout", [False, True])
async def test_publication_waits_for_the_last_receiver_outside_observer_lock(uncertain, monkeypatch, timeout):
    client, root, store, _, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    owner, thread, drain, publish = h.metadata.user_id, h.thread, h.drain, registry.publish_recovery
    entered, resume, drained = threading.Event(), threading.Event(), threading.Event()
    join = thread.join
    publications = []

    def slow_receiver():
        if threading.current_thread() is thread:
            entered.set()
            assert resume.wait(5)
            drain()
            drained.set()
        else:
            drain()

    def wait_for_receiver(seconds):
        if not timeout:
            resume.set()
            assert drained.wait(3), "stop waited while holding the observer lock"
            join(seconds)

    def publish_after_stop(*args):
        publications.append(thread.is_alive())
        (root / "Library/final.md").write_text("# Final\nBefore publication.\n")
        publish(*args)
        (root / "Library/final.md").rename(root / "Library/online.md")

    with monkeypatch.context() as patch:
        patch.setattr(h, "drain", slow_receiver)
        patch.setattr(thread, "join", wait_for_receiver)
        patch.setattr(registry, "publish_recovery", publish_after_stop)
        assert await asyncio.to_thread(entered.wait, 3)
        try:
            response = await apply(client, result)
            if timeout:
                assert response.status_code == 503
                assert not publications and handle() is h
                with pytest.raises(WikiError):
                    registry.store(owner)
                resume.set()
                await asyncio.to_thread(join, 3)
                response = await apply(client, result)
            assert response.status_code == 200, response.text
        finally:
            resume.set()
    assert publications == [False] and not thread.is_alive()
    assert sql(store, "SELECT seq FROM filesystem_inbox WHERE status='pending'")
    current = registry.store(owner)
    assert current.events is h.observer
    with pytest.raises(WikiError, match="transferred"):
        h.drain()
    assert current.search("publication")["items"][0]["path"] == "Library/online.md"
    assert not sql(store, "SELECT seq FROM filesystem_inbox WHERE status='pending'")


async def test_caller_revoked_while_retiring_intake_cannot_publish(uncertain, monkeypatch):
    from server import deps

    client, _, store, _, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    entered, release = threading.Event(), threading.Event()
    stop = h.stop_pump

    def pause(**kwargs):
        entered.set()
        assert release.wait(5)
        stop(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(h, "stop_pump", pause)
        pending = asyncio.create_task(apply(client, result))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
        finally:
            release.set()
            response = await pending
    assert response.status_code == 403 and not h.published
    assert h.thread.is_alive() and sql(store, "SELECT uncertain FROM filesystem_state")[0]["uncertain"]
    with pytest.raises(WikiError):
        registry.store(h.metadata.user_id)


@pytest.mark.parametrize("boundary", ["stop", "classified"])
async def test_cold_publication_revocation_preserves_original_jobs(client, tmp_path, monkeypatch, boundary):
    from server import deps

    root = tmp_path / "vault"
    root.mkdir()
    await wiki_api.configure(client, root)
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    jobs = WikiJobs(owner)
    running = jobs.maintain("running", "", "Review", [], None, [], "human",
                            creation={"purpose": "requested_knowledge_page", "paths": ["Library/a.md"]})
    assert jobs.next_queued() == running["id"]
    cancelled = jobs.maintain("cancelled", "", "Review", [], None, [], "human",
                              creation={"purpose": "requested_knowledge_page", "paths": ["Library/b.md"]})
    jobs.mark_cancelled(cancelled["id"])
    store = jobs.store
    with store.connect() as db:
        db.execute("UPDATE filesystem_state SET uncertain='cold loss' WHERE singleton=1")
    registry.close()
    registry._recovery_results.clear()
    registry.resume_access()
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    before = [sql(store, f"SELECT * FROM {table}") for table in ("jobs", "wiki_job_state", "wiki_path_reservations")]
    entered, release = threading.Event(), threading.Event()
    target, name = (h, "stop_pump") if boundary == "stop" else (WikiJobs, "recover_jobs")
    original = getattr(target, name)

    def pause(*args, **kwargs):
        original(*args, **kwargs)
        entered.set()
        assert release.wait(5)

    with monkeypatch.context() as patch:
        patch.setattr(target, name, pause)
        pending = asyncio.create_task(apply(client, result))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
        finally:
            release.set()
            response = await pending
    assert response.status_code == 403 and not h.published
    assert before == [sql(store, f"SELECT * FROM {table}") for table in ("jobs", "wiki_job_state", "wiki_path_reservations")]
    assert not sql(store, "SELECT 1 FROM filesystem_recovery_audit WHERE kind='published'")
    client.headers["Authorization"] = "Bearer " + await deps.get_user_manager().issue_token(owner)
    await finish(client, result)
    jobs = WikiJobs(owner)
    assert jobs.get(running["id"])["status"] == "failed"
    assert jobs.get(cancelled["id"])["grant"]["reservations"][0]["state"] == "released"


async def test_lost_publish_response_does_not_restore_recovery_ownership(uncertain, monkeypatch):
    client, root, _, _, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    publish = registry.publish_recovery

    def lost(*args):
        publish(*args)
        raise RuntimeError("lost after transfer")

    with monkeypatch.context() as patch:
        patch.setattr(registry, "publish_recovery", lost)
        with pytest.raises(RuntimeError, match="lost after transfer"):
            await apply(client, result)
    assert h.thread is None and not registry.recoveries().owns(h)
    (root / "Library/online.md").write_text("# Online\nAfter takeover.\n")
    assert (await apply(client, result)).status_code == 200
    assert registry.store(h.metadata.user_id).read("Library/online.md")["characters"] > 0


async def test_completion_commit_before_publish_is_retried_by_its_exact_receipt(uncertain, monkeypatch):
    client, root, store, _, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")

    h = handle()
    thread, drain = h.thread, h.drain
    received = threading.Event()

    def receive_again():
        written = (root / "Library/again.md").is_file()
        drain()
        if threading.current_thread() is h.thread and written:
            received.set()

    def fail_publish(*args):
        assert not thread.is_alive()
        raise RuntimeError("Publish response lost after completion commit")

    with monkeypatch.context() as patch:
        patch.setattr(registry, "publish_recovery", fail_publish)
        patch.setattr(h, "drain", receive_again)
        with pytest.raises(RuntimeError, match="completion commit"):
            await apply(client, result)
        replacement = h.thread
        assert handle() is h and replacement is not thread
        (root / "Library/again.md").write_text("# Again\nReceived during retry.\n")
        assert await asyncio.to_thread(received.wait, 3)
        assert sql(store, "SELECT seq FROM filesystem_inbox WHERE status='pending'")
    receipt = sql(store, "SELECT completion_receipt FROM filesystem_recoveries")[0]["completion_receipt"]
    assert receipt and not handle().observer._closed
    repeated = await apply(client, result)
    assert repeated.status_code == 200 and repeated.json()["completion_receipt"] == receipt
    assert not replacement.is_alive() and registry.store(h.metadata.user_id).events is h.observer
    assert registry.store(h.metadata.user_id).read("Library/again.md")["characters"] > 0
    assert len(sql(store, "SELECT * FROM filesystem_recovery_audit WHERE kind='complete'")) == 1
    assert len(sql(store, "SELECT * FROM filesystem_recovery_audit WHERE kind='mapping'")) == 1


@pytest.mark.parametrize("replace_root", [False, True], ids=["same-root", "replacement-root"])
async def test_job_ledger_damage_blocks_ordinary_admission_after_filesystem_recovery(uncertain, replace_root):
    client, root, store, original, _ = uncertain
    manager = wiki_api.session_manager
    owner = (await manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    if replace_root:
        old_observer = handle().observer
        root.rename(root.with_name("retained-original-root"))
        (root / "Library").mkdir(parents=True)
        (root / original["path"]).write_bytes(b"# Replacement root\n")
        result = await plan(client)
        assert handle().observer is not old_observer and old_observer._closed
    await approve(client, result)
    await stage(client, result, "handoff")
    original_handle = handle()
    observer, recovery_store = original_handle.observer, original_handle.store
    trigger = sql(store, "SELECT sql FROM sqlite_schema WHERE name='wiki_job_insert_state'")[0]["sql"]
    sql(store, "DROP TRIGGER wiki_job_insert_state")

    failed = await apply(client, result)
    assert failed.status_code == 503 and "job notification ledger" in failed.text
    status = await client.get(f"/api/wiki/recovery/{result['recovery_id']}")
    assert status.status_code == 200, status.text
    completed = status.json()
    assert completed["phase"] == "complete" and completed["completion_receipt"] and completed["mapping_receipt"]
    refused = await client.get("/api/wiki/read", params={"doc": original["path"]})
    assert refused.status_code == 503, refused.text
    assert owner not in {user_id for user_id, _ in registry.states()}
    with pytest.raises(WikiError, match="account transition") as poll:
        await registry.run_sync(WikiJobs, owner)
    assert poll.value.status == 503

    # Intake still belongs to recovery while ordinary publishing is blocked.
    assert handle() is original_handle and handle().observer is observer and handle().store is recovery_store
    assert observer.journal.recovery is original_handle.handoff_permit and original_handle.handoff_permit.active
    assert recovery_store._recovery is original_handle.permit and original_handle.permit.active
    receiver = observer.journal
    (root / "Library/after-handoff.md").write_text("# Received while recovery owns intake\n")
    await asyncio.to_thread(registry.recoveries().flush, owner)
    pending = sql(store, "SELECT payload FROM filesystem_inbox WHERE status='pending'")
    assert any(record.get("path") == "Library/after-handoff.md"
               for row in pending for record in json.loads(row["payload"])["records"])

    sql(store, trigger)
    repeated = await apply(client, result)
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["completion_receipt"] == completed["completion_receipt"]
    assert observer.journal is receiver and receiver.recovery is None
    read = await client.get("/api/wiki/read", params={"doc": original["path"]})
    assert read.status_code == 200 and read.json()["id"] == result["files"][0]["document_id"]
    assert (await client.get("/api/wiki/read", params={"doc": "Library/after-handoff.md"})).status_code == 200
    jobs = await registry.run_sync(WikiJobs, owner)
    assert await job_notifications.dispatch(jobs, manager) == 0


async def test_live_control_definition_drift_preserves_work_and_recovery_evidence(uncertain):
    client, _, store, original, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    owner = handle().metadata.user_id
    await finish(client, result)
    jobs = WikiJobs(owner)
    job = jobs.maintain("review", "", "Review", [original["path"]], None, [], "human")
    first = jobs.mark_cancelled(job["id"], operation_id="original")
    queued = jobs.maintain("second", "", "Review", [original["path"]], None, [], "human")

    def evidence():
        with sqlite3.connect(store.db_path) as db:
            return {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                    for table in ("jobs", "wiki_job_outbox",
                                  "filesystem_recovery_audit", "filesystem_recoveries")} | {
                "controls": db.execute("SELECT job_id,operation_id,request_hash FROM wiki_job_controls").fetchall(),
                "triggers": db.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger' ORDER BY name").fetchall(),
            }

    before = evidence()
    assert all(before.values())
    sql(store, "ALTER TABLE wiki_job_controls ADD COLUMN unexpected TEXT")
    for target, operation in ((job, "original"), (queued, "another")):
        with pytest.raises(WikiError, match="control receipts") as refused:
            jobs.mark_cancelled(target["id"], operation_id=operation)
        assert refused.value.status == 503
    assert evidence() == before
    sql(store, "ALTER TABLE wiki_job_controls DROP COLUMN unexpected")
    assert jobs.mark_cancelled(job["id"], operation_id="original") == first
    assert evidence() == before


async def test_completed_recovery_retry_cannot_publish_a_later_recovery(uncertain, monkeypatch):
    client, _, store, original, _ = uncertain
    first = await plan(client)
    await approve(client, first)
    receipt = (await finish(client, first))["completion_receipt"]
    sql(store, "UPDATE filesystem_state SET uncertain='Second filesystem loss' WHERE singleton=1")
    second = await plan(client)
    assert second["recovery_id"] != first["recovery_id"]
    assert len(sql(store, "SELECT DISTINCT observer_epoch FROM filesystem_recoveries")) == 1
    await approve(client, second)
    await stage(client, second, "handoff")

    def refuse_publish(*args):
        raise WikiError("Injected publication refusal", 503)

    with monkeypatch.context() as patch:
        patch.setattr(registry, "publish_recovery", refuse_publish)
        assert (await apply(client, second)).status_code == 503
    second_handle = handle()

    repeated = await apply(client, first)
    assert repeated.status_code == 200 and repeated.json()["completion_receipt"] == receipt
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 503
    assert handle() is second_handle
    assert (await apply(client, second)).status_code == 200
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 200


async def test_publication_job_constraints_do_not_disqualify_the_recovery_store(uncertain):
    client, _, store, original, _ = uncertain
    manager = wiki_api.session_manager
    owner = (await manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    await approve(client, result)
    assert handle().store is None
    remove_job_id_uniqueness(store.db_path)

    await stage(client, result, "handoff")
    refused = await apply(client, result)
    assert refused.status_code == 503 and "job ledger constraints" in refused.text
    status = await client.get(f"/api/wiki/recovery/{result['recovery_id']}")
    assert status.status_code == 200 and status.json()["phase"] == "complete"
    receipt = status.json()["completion_receipt"]
    assert receipt
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 503
    with pytest.raises(WikiError, match="account transition"):
        await registry.run_sync(WikiJobs, owner)

    sql(store, "CREATE UNIQUE INDEX jobs_repaired_id ON jobs(id)")
    repeated = await apply(client, result)
    assert repeated.status_code == 200 and repeated.json()["completion_receipt"] == receipt
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 200
    jobs = await registry.run_sync(WikiJobs, owner)
    assert await job_notifications.dispatch(jobs, manager) == 0


@pytest.mark.parametrize("recorded", [True, False], ids=["persisted", "still-queued"])
async def test_recovery_publication_observes_uncertainty_after_completion(uncertain, monkeypatch, recorded):
    client, _, store, original, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    h.stop_pump()
    publish = registry.publish_recovery

    def overflow_before_publish(*args):
        with h.observer._lock:
            h.observer.process_record({"type": "overflow"})
            if recorded:
                with pytest.raises(WikiError, match="history is uncertain"):
                    h.drain()
        return publish(*args)

    monkeypatch.setattr(registry, "publish_recovery", overflow_before_publish)
    refused = await apply(client, result)
    assert refused.status_code == 503, refused.text
    status = await client.get(f"/api/wiki/recovery/{result['recovery_id']}")
    assert status.status_code == 200 and status.json()["completion_receipt"]
    assert sql(store, "SELECT uncertain FROM filesystem_state")[0]["uncertain"]
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 503
    registry.recoveries().close()
    registry.recoveries().resume()
    assert (await apply(client, result)).status_code == 409
    assert (await plan(client))["recovery_id"] != result["recovery_id"]


@pytest.mark.parametrize("root_loss", ["replacement", "after-drain", "absent-on-drain", "absent-on-stat", "absent-before-registry", "absent-before-registry-with-pump"])
async def test_root_replaced_during_publication_requires_a_new_recovery_plan(uncertain, monkeypatch, root_loss):
    client, root, store, original, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    old_observer = h.observer
    old_path = root.with_name("old-root-after-completion")
    validate = job_events.require

    def create_replacement():
        (root / "Library").mkdir(parents=True)
        (root / original["path"]).write_bytes(b"# Replacement during publication\n")

    def replace_after_validation(db):
        validate(db)
        root.rename(old_path)
        if root_loss == "replacement":
            create_replacement()

    def remove_before_publication(*args):
        root.rename(old_path)
        if root_loss == "absent-before-registry-with-pump":
            with pytest.raises(WikiError):
                h.drain()
        return publish(*args)

    publish = registry.publish_recovery
    with monkeypatch.context() as patch:
        if root_loss == "after-drain":
            original_drain = h.drain

            def drain_then_replace():
                original_drain()
                root.rename(old_path)
                create_replacement()

            def swap_at_transfer(*args):
                patch.setattr(h, "drain", drain_then_replace)
                return publish(*args)

            patch.setattr(registry, "publish_recovery", swap_at_transfer)
        elif root_loss.startswith("absent-before-registry"):
            h.stop_pump()
            patch.setattr(registry, "publish_recovery", remove_before_publication)
        else:
            patch.setattr(job_events, "require", replace_after_validation)
        if root_loss == "absent-on-stat":
            # Let the root stat detect the loss while the observer has no receipt ready to deliver.
            drain = old_observer.drain
            patch.setattr(old_observer, "drain", lambda: drain() if root.is_dir() else FileChanges())
        refused = await apply(client, result)
    assert refused.status_code in {409, 503}, refused.text
    status = await client.get(f"/api/wiki/recovery/{result['recovery_id']}")
    assert status.status_code == 200 and status.json()["completion_receipt"]
    assert sql(store, "SELECT uncertain FROM filesystem_state")[0]["uncertain"]
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 503

    assert not sql(store, "SELECT 1 FROM filesystem_recovery_audit WHERE kind='published'")
    if root_loss == "after-drain":
        assert "root changed" in sql(store, "SELECT uncertain FROM filesystem_state")[0]["uncertain"]
    if root_loss not in {"replacement", "after-drain"}:
        create_replacement()
    revised = await plan(client)
    assert revised["recovery_id"] != result["recovery_id"]
    assert handle().observer is not old_observer and old_observer._closed
    await approve(client, revised)
    await finish(client, revised)
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 200


@pytest.mark.parametrize("check", ["registry", "receiver"])
async def test_root_probe_oserror_preserves_recovery_and_allows_replan(uncertain, monkeypatch, check):
    client, root, store, original, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    h.stop_pump()
    is_dir = Path.is_dir
    publish = registry.publish_recovery

    def inaccessible(path):
        if path == root:
            raise PermissionError("Isolated root probe denial")
        return is_dir(path)

    def lose_root_access(*args):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "is_dir", inaccessible)
            if check == "receiver":
                (root / "Library/queued.md").write_bytes(b"# Queued before access recovered\n")
                with pytest.raises(WikiError, match="root is unavailable"):
                    h.drain()
                assert sql(store, "SELECT uncertain,armed_epoch FROM filesystem_state") == [
                    {"uncertain": "Filesystem recovery root is unavailable; evidence retained", "armed_epoch": None}
                ]
                assert isinstance(h.error.__cause__, PermissionError)
            return publish(*args)

    with monkeypatch.context() as patch:
        patch.setattr(registry, "publish_recovery", lose_root_access)
        refused = await apply(client, result)
    assert refused.status_code == 503, refused.text
    status = await client.get(f"/api/wiki/recovery/{result['recovery_id']}")
    assert status.status_code == 200 and status.json()["completion_receipt"]
    assert sql(store, "SELECT uncertain FROM filesystem_state")[0]["uncertain"]
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 503

    revised = await plan(client)
    assert revised["recovery_id"] != result["recovery_id"]
    await approve(client, revised)
    await finish(client, revised)
    assert (await client.get("/api/wiki/read", params={"doc": original["path"]})).status_code == 200


@pytest.mark.parametrize("loss", ["filesystem_recoveries", "filesystem_recovery_audit", "guard", "protocol"])
async def test_initialized_recovery_facts_are_not_rebuilt_empty(uncertain, loss):
    client, _, store, original, _ = uncertain
    await plan(client)
    with sqlite3.connect(store.db_path) as db:
        if loss == "guard":
            db.execute("DROP TRIGGER filesystem_recovery_audit_immutable")
        elif loss == "protocol":
            db.execute("DELETE FROM wiki_protocols WHERE name='filesystem_recovery'")
        else:
            db.execute("DROP TABLE " + loss)
    identities = sql(store, "SELECT * FROM document_identities")
    assert (await client.get("/api/wiki/recovery", headers=client.headers)).status_code == 503
    assert (await client.post("/api/wiki/recovery/export", headers=client.headers)).status_code == 503
    assert (await client.get("/api/wiki/read", params={"doc": original["id"]}, headers=client.headers)).status_code == 503
    assert sql(store, "SELECT * FROM document_identities") == identities


async def test_changed_root_requires_new_observer_and_owner_plan(uncertain):
    client, root, store, original, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    await approve(client, result)
    old_epoch = handle().observer.epoch
    root.rename(root.with_name("retained-old-root"))
    (root / "Library").mkdir(parents=True)
    raw = b"# New root\nA different document in the registered root.\n"
    (root / original["path"]).write_bytes(raw)
    refused = await apply(client, result)
    assert refused.status_code in {409, 503}
    revised = await plan(client)
    assert handle().observer.epoch != old_epoch
    assert revised["generation"] > result["generation"] and not revised["approved"]
    await approve(client, revised)
    await finish(client, revised)
    assert registry.store(owner).read(original["path"])["id"] != original["id"]
    assert (root / original["path"]).read_bytes() == raw
    assert sql(store, "SELECT path FROM document_identities WHERE id=?", (original["id"],)) == [{"path": None}]


async def test_replaced_root_does_not_close_another_captured_observer_lease(uncertain):
    client, root, store, original, config = uncertain
    extra = WikiStore(root, store.state, config["vault_id"], health=store.health)
    try:
        result = await plan(client)
        old = handle().observer
        root.rename(root.with_name("old-root-with-captured-lease"))
        (root / "Library").mkdir(parents=True)
        (root / original["path"]).write_bytes(b"# New root after unknown history\n")
        refused = await client.post("/api/wiki/recovery/plan", headers=client.headers, json={"retain": []})
        assert refused.status_code == 503 and "leases" in refused.text
        assert not old._closed and extra.events is old
        assert sql(store, "SELECT uncertain FROM filesystem_state")[0]["uncertain"]
        extra.close()
        revised = await plan(client)
        assert old._closed and handle().observer is not old
        assert revised["generation"] > result["generation"]
        await approve(client, revised)
        await finish(client, revised)
    finally:
        extra.close()


async def test_registration_change_invalidates_old_approval_and_requires_new_generation(uncertain):
    client, _, store, _, _ = uncertain
    result = await plan(client)
    await approve(client, result)
    config_path = store.state / "config.json"
    config = json.loads(config_path.read_text())
    config["registration_generation"] = uuid.uuid4().hex
    config_path.write_text(json.dumps(config))  # Isolated operator reconfiguration fault.
    assert (await apply(client, result)).status_code == 409
    revised = await plan(client)
    assert revised["generation"] == result["generation"] + 1 and not revised["approved"]
    await approve(client, revised)
    await finish(client, revised)


@pytest.mark.parametrize("operation", ["export", "flush", "publish"])
async def test_registration_wait_does_not_pin_observer_or_accept_rebind(uncertain, monkeypatch, operation):
    client, _, store, _, _ = uncertain
    result = await plan(client)
    manager = registry.recoveries()
    h = handle()
    owner = h.metadata.user_id
    h.stop_pump()
    if operation == "publish":
        await approve(client, result)
        await stage(client, result, "handoff")
    waiting = threading.Event()
    lock_name = "_account_lock" if operation == "publish" else "registration_lock"
    lock = getattr(registry, lock_name)

    def observe(*args, **kwargs):
        waiting.set()
        return lock(*args, **kwargs)

    def run():
        if operation == "publish":
            return manager.apply(owner, result["recovery_id"], result["plan_hash"])
        return getattr(manager, operation)(owner)

    with monkeypatch.context() as patch:
        patch.setattr(registry, lock_name, observe)
        with lock(owner) if operation == "publish" else lock(owner, shared=False):
            running = asyncio.create_task(asyncio.to_thread(run))
            assert await asyncio.to_thread(waiting.wait, 3)
            assert h.observer._lock.acquire(timeout=2)
            try:
                path = store.state / "config.json"
                config = json.loads(path.read_text())
                config["registration_generation"] = uuid.uuid4().hex
                path.write_text(json.dumps(config))
            finally:
                h.observer._lock.release()
        with pytest.raises(WikiError, match="registration|binding"):
            await running
    assert handle() is h and not h.published
    assert not (store.state / "recovery-exports").exists()


@pytest.mark.parametrize("operation", ["export", "flush"])
async def test_close_fences_waiting_recovery_controls(uncertain, monkeypatch, operation):
    client, _, store, _, _ = uncertain
    await plan(client)
    manager = registry.recoveries()
    owner = handle().metadata.user_id
    entered, closing = threading.Event(), threading.Event()
    gate = manager._gates[manager.key(owner)]

    class Gate:
        def __enter__(self):
            (closing if manager._closing else entered).set()
            return gate.__enter__()

        def __exit__(self, *args):
            return gate.__exit__(*args)

    with monkeypatch.context() as patch:
        patch.setitem(manager._gates, manager.key(owner), Gate())
        with gate:
            blocked = asyncio.create_task(asyncio.to_thread(getattr(manager, operation), owner))
            queued = await asyncio.to_thread(entered.wait, 2)
            close = asyncio.create_task(asyncio.to_thread(manager.close))
            assert await asyncio.to_thread(closing.wait, 3)
        await close
        with pytest.raises(WikiError, match="cleanup"):
            await blocked
        assert queued
    with pytest.raises(WikiError, match="cleanup"):
        getattr(manager, operation)(owner)
    assert not (store.state / "recovery-exports").exists()


@pytest.mark.parametrize("operation", ["flush", "export"])
async def test_close_while_control_waits_for_registration_with_history_reader(uncertain, monkeypatch, operation):
    from server.wiki.history import WikiHistory
    from server.wiki.registry import WikiRegistry

    client, root, store, _, config = uncertain
    result = await plan(client)
    await approve(client, result)
    await stage(client, result, "handoff")
    h = handle()
    h.stop_pump()
    owner = h.metadata.user_id
    manager = registry.recoveries()
    writer = WikiRegistry()
    writing, release, waiting, closing = (threading.Event() for _ in range(4))
    gate = manager._gates[manager.key(owner)]
    registration_lock = registry.registration_lock

    def authorize():
        writing.set()
        assert release.wait(8)

    def observe(*args, **kwargs):
        waiting.set()
        return registration_lock(*args, **kwargs)

    class Gate:
        def __enter__(self):
            if manager._closing:
                closing.set()
            return gate.__enter__()

        def __exit__(self, *args):
            return gate.__exit__(*args)

    monkeypatch.setitem(manager._gates, manager.key(owner), Gate())
    monkeypatch.setattr(registry, "registration_lock", observe)
    monkeypatch.setattr(h, "drain", lambda: pytest.fail("old binding drained after close"))
    history = WikiHistory(h.store)
    with history.locked(shared=True):
        history.snapshots()
        change = asyncio.create_task(asyncio.to_thread(writer.configure, owner, root, "other-curator", authorize=authorize))
        try:
            assert await asyncio.to_thread(writing.wait, 3)
            control = asyncio.create_task(asyncio.to_thread(getattr(manager, operation), owner))
            assert await asyncio.to_thread(waiting.wait, 3)
            assert h.observer._lock.acquire(timeout=2)
            h.observer._lock.release()
            close = asyncio.create_task(asyncio.to_thread(manager.close))
            assert await asyncio.to_thread(closing.wait, 3)
        finally:
            release.set()
        with pytest.raises(WikiError, match="cleanup"):
            await asyncio.wait_for(control, 3)
    await asyncio.wait_for(close, 3)
    with pytest.raises(WikiError, match="registration committed"):
        await asyncio.wait_for(change, 3)
    writer.close()
    assert registry.config(owner)["registration_generation"] != config["registration_generation"]
    assert not (store.state / "recovery-exports").exists()


async def test_export_rejects_symlink_destination_without_touching_other_files(uncertain, tmp_path):
    client, _, store, _, _ = uncertain
    outside = tmp_path / "outside-export"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"Preserve this unrelated file")
    (store.state / "recovery-exports").symlink_to(outside, target_is_directory=True)
    before = sql(store, "SELECT * FROM filesystem_state")
    refused = await client.post("/api/wiki/recovery/export", headers=client.headers)
    assert refused.status_code == 409
    assert [entry.name for entry in outside.iterdir()] == ["keep.txt"]
    assert (outside / "keep.txt").read_bytes() == b"Preserve this unrelated file"
    assert sql(store, "SELECT * FROM filesystem_state") == before


async def test_close_joins_an_owner_plan_that_has_not_created_its_receiver_yet(uncertain, monkeypatch):
    client, _, _, _, _ = uncertain
    manager = registry.recoveries()
    entered, release, started, finished = (threading.Event() for _ in range(4))
    begin = manager._begin
    observed = []

    def paused_begin(metadata, **kwargs):
        entered.set()
        assert release.wait(5)
        receiver = begin(metadata, **kwargs)
        observed.append(receiver)
        return receiver

    def close_owner():
        started.set()
        manager.close()
        finished.set()

    monkeypatch.setattr(manager, "_begin", paused_begin)
    planning = asyncio.create_task(plan(client))
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        closing = asyncio.create_task(asyncio.to_thread(close_owner))
        assert await asyncio.to_thread(started.wait, 5)
        retired_early = await asyncio.to_thread(finished.wait, 0.1)
        release.set()
        await planning
        await closing
        assert not retired_early
        assert observed and not manager._handles
        assert all(receiver.observer._closed and receiver.thread is None for receiver in observed)
    finally:
        release.set()
        await asyncio.gather(planning, *([closing] if closing else []), return_exceptions=True)
        await asyncio.to_thread(manager.close)


async def test_replan_timeout_invalidates_old_plan_after_receiver_exits(uncertain, monkeypatch):
    client, *_ = uncertain
    original = await plan(client)
    live = handle()
    entered, release = threading.Event(), threading.Event()

    def slow_drain():
        entered.set()
        release.wait(5)

    with monkeypatch.context() as patch:
        patch.setattr(live, "drain", slow_drain)
        thread = live.thread
        assert await asyncio.to_thread(entered.wait, 2)
        patch.setattr(thread, "join", lambda timeout: None)
        try:
            response = await client.post("/api/wiki/recovery/plan", headers=client.headers, json={"retain": []})
            assert response.status_code == 503
        finally:
            release.set()
    thread.join(2)
    assert not thread.is_alive()
    assert (await apply(client, original)).status_code == 503
    with pytest.raises(WikiError), registry.recoveries().handoff_guard():
        pass
    replacement = await plan(client)
    await approve(client, replacement)


async def test_begin_releases_new_handle_and_lock_on_precommit_failure(uncertain, monkeypatch):
    from server.wiki import recovery as recovery_mod

    client, _, _, _, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    metadata = recovery_mod.Metadata(registry, owner, health=registry.health)
    # Close cached normal store so VaultEvents.acquire must actually open observer.lock.
    registry.close()
    manager = registry.recoveries()
    if manager._closing:
        manager.resume()
    caller = recovery_mod.WikiCaller()
    key = manager.key(owner)
    assert key not in manager._handles

    # 1. Symlink observer.lock fails with WikiError 503 (not raw OSError) and leaks no handle.
    observer_lock = metadata.state / "observer.lock"
    outside = metadata.state / "observer-target"
    outside.write_bytes(b"")
    observer_lock.unlink(missing_ok=True)
    observer_lock.symlink_to(outside)
    try:
        try:
            with manager.gate(owner), pytest.raises(WikiError) as exc_info:
                manager._begin(metadata, caller=caller)
            assert exc_info.value.status == 503
            assert key not in manager._handles
            with manager.handoff_guard():
                pass
        finally:
            observer_lock.unlink(missing_ok=True)

        # 1b. Contested observer.lock fails with WikiError 503 and leaks no handle.
        import fcntl

        observer_lock.write_bytes(b"")
        held = observer_lock.open("rb")
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with manager.gate(owner), pytest.raises(WikiError) as exc_info:
                manager._begin(metadata, caller=caller)
            assert exc_info.value.status == 503
            assert key not in manager._handles
            with manager.handoff_guard():
                pass
        finally:
            held.close()

        # 2. Pre-commit failure (invalid observer mode) releases observer & removes handle, allowing re-acquire & handoff.
        real_mode = recovery_mod.VaultEvents.mode.fget
        monkeypatch.setattr(recovery_mod.VaultEvents, "mode", property(lambda self: "disabled"))
        with manager.gate(owner), pytest.raises(WikiError) as exc_info:
            manager._begin(metadata, caller=caller)
        assert exc_info.value.status == 503
        assert key not in manager._handles
        with manager.handoff_guard():
            pass

        # 2b. Unconfirmed release during pre-commit failure keeps the handle registered (blocking handoff).
        real_close = recovery_mod.Handle.close
        failed_close_once = False

        def fail_close_once(self):
            nonlocal failed_close_once
            if not failed_close_once:
                failed_close_once = True
                raise RuntimeError("observer release failed")
            return real_close(self)

        monkeypatch.setattr(recovery_mod.Handle, "close", fail_close_once)
        with manager.gate(owner), pytest.raises(RuntimeError, match="observer release failed"):
            manager._begin(metadata, caller=caller)
        assert key in manager._handles
        with pytest.raises(WikiError) as exc_info, manager.handoff_guard():
            pass
        assert exc_info.value.status == 409
        monkeypatch.setattr(recovery_mod.Handle, "close", real_close)
        manager.close()
        manager.resume()
        assert key not in manager._handles

        # 3. After restoring observer mode, _begin succeeds and replan failure keeps the live receiver pumping.
        monkeypatch.setattr(recovery_mod.VaultEvents, "mode", property(real_mode))
        with manager.gate(owner):
            live = manager._begin(metadata, caller=caller)
        assert live.thread is not None and live.thread.is_alive()
        assert manager._handles.get(key) is live
        # As in plan(), replan has its own metadata. The old pump must not
        # consume the failure meant for the new registration check.
        metadata = recovery_mod.Metadata(registry, owner, health=registry.health)
        real_check = metadata.check_binding
        calls = 0

        def fail_inside_tx(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise WikiError("binding changed during replan", 409)
            return real_check(*args, **kwargs)

        monkeypatch.setattr(metadata, "check_binding", fail_inside_tx)
        with manager.gate(owner), pytest.raises(WikiError) as exc_info:
            manager._begin(metadata, caller=caller)
        assert exc_info.value.status == 409
        assert manager._handles.get(key) is live
        assert live.thread is not None and live.thread.is_alive()
        assert live.permit is not None and live.permit.active

        monkeypatch.setattr(metadata, "check_binding", real_check)
        # 4. Post-commit failure keeps the handle registered so handoff stays blocked.
        manager.close()
        manager.resume()
        real_block = registry.block

        def fail_after_commit(user_id):
            raise WikiError("post-commit block failed", 503)

        monkeypatch.setattr(registry, "block", fail_after_commit)
        with manager.gate(owner), pytest.raises(WikiError) as exc_info:
            manager._begin(metadata, caller=caller)
        assert exc_info.value.status == 503
        assert key in manager._handles
        with pytest.raises(WikiError) as exc_info, manager.handoff_guard():
            pass
        assert exc_info.value.status == 409
        monkeypatch.setattr(registry, "block", real_block)
    finally:
        manager.close()
