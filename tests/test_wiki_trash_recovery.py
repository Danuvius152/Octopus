"""Sapphire renames one physical file per deletion, even for identical text."""

import asyncio
import hashlib
import json
import sqlite3
import sys
import uuid
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.config import settings
from server.database import Database
from server.portability import export_account, import_account
from server.wiki import app_bridge, app_trash, origins, source_bindings
from server.wiki.curation import WikiCuration
from server.wiki.history import WikiHistory
from server.wiki.portability import inspect_wiki
from server.wiki.registry import WikiRegistry, registry
from server.wiki.store import WikiError
from server.wiki.trash_review import reconcile
from tests.accounts import create_account
from tests.installation_settings import installation_settings, seed_writer_coverage
from tests.wiki_app import archive
from tests.wiki_app import sapphire as sapphire

A, B = "a" * 32, "b" * 32
WITH_SOURCE = b"---\nsources: [{resource: source.md, location: L1}]\n---\n# Cited note\n"


@pytest.fixture
def auditor(monkeypatch):
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(app_trash, "_audit_key", key.public_key, raising=False)

    def envelope(record, signer=key):
        data = b"octopus.wiki.delete.v1\n" + json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        return json.dumps({"record": record, "signature": signer.sign(data).hex()})

    return envelope


@pytest.fixture
async def installation(tmp_path, monkeypatch):
    home = tmp_path / "source"
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    db = Database(config.db_path)
    await db.initialize()
    seed_writer_coverage(config.db_path)
    app = home / "apps/sapphire"
    app.mkdir(parents=True)
    root = app.parent / "sapphire.data/vaults/obv/repo"
    root.mkdir(parents=True)
    try:
        user, _ = await create_account(db, extra_roots=[app.parent])
        agent = await db.get_system_agent(user["id"])
        row = {"id": "sapphire", "app_dir": str(app), "user_id": user["id"]}
        await db.save_application(app_id=row["id"], name="Sapphire", app_dir=str(app), status="ready",
                                  created_at="time", updated_at="time", user_id=user["id"])
    finally:
        await db.close()
    try:
        registry.configure(user["id"], root, agent["id"], row["id"])
        history = WikiHistory(registry.store(user["id"]))
        history.write("source.md", b"evidence", None, "human", "create")
        history.write("note.md", WITH_SOURCE, None, "human", "create")
        yield home, row, history
    finally:
        registry.close()


def label(history, tag):
    doc = history.store.read("note.md")
    with history.store.connect() as db:
        origins.put(db, doc["id"], {
            "version": 1, "doc_id": doc["id"], "revision": doc["revision"], "status": "valid",
            "proof": {"version": 739, "tag": tag},
        })
        db.execute("INSERT INTO managed_notes VALUES(?,?,?,?,?)",
                   ("note.md", doc["revision"], doc["revision"], "[]", json.dumps({"tag": tag})))
    return doc["id"]


async def delete(row, history, tid):
    operation = await app_bridge.begin(row, "POST", "delete", {"vault": "obv"}, b'{"path":"note.md"}')
    item = archive(row, history, tid)
    await operation.receipt({"id": tid})
    await operation.finish()
    return item


async def test_export_rejects_metrics_collisions_with_entrypoint_or_bound_trash(
    installation, tmp_path, monkeypatch,
):
    home, row, history = installation
    entry = Path(row["app_dir"]) / "index.html"
    entry.write_text("app page")
    item = await delete(row, history, A)
    registry.close()
    archive = tmp_path / "conflict.zip"
    for required in (entry, item / "file", item / "info.json"):
        alias = home / "private.db"
        alias.symlink_to(required)
        monkeypatch.setattr(settings, "metrics_db_path", str(alias))
        with pytest.raises(ValueError, match="metrics"):
            export_account(settings, row["user_id"], archive, home=home)
        assert not archive.exists()
        alias.unlink()
    alias.hardlink_to(entry)
    with pytest.raises(ValueError, match="metrics"):
        export_account(settings, row["user_id"], archive, home=home)
    assert not archive.exists()


async def restore(row, history, item):
    operation = await app_bridge.begin(row, "POST", "restore", {"vault": "obv"}, json.dumps({"id": item.name}).encode())
    await operation.confirm_dispatch()
    (item / "file").rename(history.store.path("note.md"))
    (item / "info.json").unlink()
    item.rmdir()
    await operation.finish()


def verify_restored(store, identity, tag):
    current = store.read("note.md")
    assert current["id"] == identity and current["metadata"]["tag"] == tag
    with store.connect() as db:
        assert origins.get(db, identity)["proof"]["tag"] == tag
        assert source_bindings.current(db, identity)["source_doc"] == identity


async def test_import_refuses_redirect_inside_staged_trash(installation, tmp_path, monkeypatch):
    home, row, history = installation
    item = await delete(row, history, A)
    registry.close()
    package = tmp_path / "account.zip"
    export_account(settings, row["user_id"], package, home=home)
    snapshot = app_trash.snapshot
    redirected = False

    def redirect(root, tid, **kwargs):
        nonlocal redirected
        original = root / tid
        assert original.resolve() != item and original.is_dir()
        original.rename(root / "moved")
        original.symlink_to("moved")
        redirected = True
        return snapshot(root, tid, **kwargs)

    monkeypatch.setattr(app_trash, "snapshot", redirect)
    with pytest.raises(ValueError, match="trash binding"):
        import_account(package, home=tmp_path / "target")
    assert redirected and not (tmp_path / "target").exists()


async def test_offline_legacy_review_and_account_transfer(installation, tmp_path, monkeypatch, capsys, auditor):
    from server import cli

    home, row, history = installation
    uid = row["user_id"]
    config = registry.config(uid)
    await delete(row, history, A)
    history.write("note.md", WITH_SOURCE, None, "human", "new")
    second = label(history, "B")
    with history.locked():
        old = history.capture_external(["note.md"])["note.md"]
        key = old.pop("file_key")
        old.pop("ctime_ns")
        old.pop("links")
        operation = uuid.uuid4().hex
        item = archive(row, history, B)
        journal = history.state / "external-change.json"
        raw = json.dumps({
            "id": operation, "version": 2, "source_binding_protocol": 1, "paths": ["note.md"],
            "before": {"note.md": old}, "actor": "app:sapphire", "reason": "delete", "restored": None,
            "trash_id": A, "trash_root": str(item.parent),
        }).encode()
        journal.write_bytes(raw)
    registry.close()
    for _ in range(2):
        cold = WikiRegistry()
        with pytest.raises(WikiError) as conflict:
            cold.store(uid)
        assert conflict.value.status == 409
        cold.close()
    package = tmp_path / "account.zip"
    with pytest.raises(ValueError, match="unfinished writes"):
        export_account(settings, uid, package, home=home)
    assert not package.exists()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "argv", ["octopus", "review-wiki-delete", uid])
        cli.main()
    review = json.loads(capsys.readouterr().out)
    assert review["operation_id"] == operation and review["document_id"] == second
    assert [candidate["trash_id"] for candidate in review["candidates"]] == [A, B]
    assert "terminal" in review["missing"]
    proof = {
        "user_id": uid, "app_id": row["id"], "vault_id": config["vault_id"],
        "registration_generation": config["registration_generation"],
        "operation_id": operation, "journal_sha256": hashlib.sha256(raw).hexdigest(),
        "document_id": second, "path": "note.md", "file_key": key, "revision": old["hash"],
        "status": 200, "trash_id": B,
    }
    evidence = tmp_path / "independent.json"
    for unverifiable in (json.dumps(proof), auditor(proof, Ed25519PrivateKey.generate()),
                         auditor(proof | {"trash_id": A}).replace(A, B)):
        evidence.write_text(unverifiable)
        with pytest.raises(WikiError) as rejected:
            reconcile(uid, evidence)
        assert rejected.value.status == 409 and journal.read_bytes() == raw
    for patch in ({"status": 202}, {"trash_id": A}, {"operation_id": A}, {"file_key": "other"},
                  {"app_id": "other"}, {"journal_sha256": "outdated"}, {"document_id": A}):
        evidence.write_text(auditor(proof | patch))
        with pytest.raises(WikiError):
            reconcile(uid, evidence)
        assert journal.read_bytes() == raw
    evidence.write_text(auditor(proof))
    with closing(sqlite3.connect(settings.db_path)) as db:
        db.execute("UPDATE users SET disabled_at='now' WHERE id=?", (uid,))
        db.commit()
        with pytest.raises(WikiError) as denied:
            reconcile(uid, evidence)
        assert denied.value.status == 403 and journal.read_bytes() == raw
        db.execute("UPDATE users SET disabled_at=NULL WHERE id=?", (uid,))
        db.commit()
    successor = history.store.root / "note.md"
    successor.write_bytes(b"external")
    with pytest.raises(WikiError):
        reconcile(uid, evidence)
    assert successor.read_bytes() == b"external" and journal.read_bytes() == raw
    successor.unlink()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "argv", ["octopus", "review-wiki-delete", uid, "--receipt", str(evidence)])
        cli.main()
    assert json.loads(capsys.readouterr().out)["settled"]
    assert not journal.exists()
    registry.close()
    history = WikiHistory(registry.store(uid))
    history.store.path("source.md").rename(history.store.path("moved.md"))
    history.store.refresh()
    history.write("source.md", b"replacement", None, "human", "new")
    history.write("later.md", b"allowed", None, "human", "create")
    history.store.refresh()
    registry.close()
    info = item / "info.json"
    original_info = info.read_bytes()
    info.write_text(json.dumps({"id": A, "path": "note.md"}))
    with pytest.raises(ValueError, match="trash"):
        inspect_wiki(history.state)
    info.write_bytes(original_info)
    export_account(settings, uid, package, home=home)
    target = tmp_path / "target"
    restored = import_account(package, home=target)
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    row["app_dir"] = str(target / Path(row["app_dir"]).relative_to(home))
    history = WikiHistory(registry.store(uid))
    assert history.store.root.is_relative_to(target)
    assert history.store.read("later.md")["content"] == "allowed"
    with history.store.connect() as db:
        saved = db.execute("SELECT source_plan FROM app_trash WHERE trash_id=?", (B,)).fetchone()[0]
        assert json.loads(saved) == old["source_plan"] and old["source_plan"]["entries"]
    await restore(row, history, target / item.relative_to(home))
    verify_restored(history.store, second, "B")
    with history.store.connect() as db:
        current, = source_bindings.current(db, second)["entries"]
        previous, = old["source_plan"]["entries"]
        assert current["occurrence_id"] != previous["occurrence_id"]
        assert current == previous | {"occurrence_id": current["occurrence_id"]}
    assert current["target_doc"] == history.store.read("moved.md")["id"]


@pytest.mark.parametrize("response", ["before-reply", "job", "terminal", "missing-id"])
async def test_only_terminal_delete_reply_supplies_a_trash_receipt(sapphire, response):
    row, history = sapphire
    await delete(row, history, A)
    history.write("note.md", b"original", None, "human", "new")
    second = label(history, "B")
    request = httpx.Request("POST", "http://local/api/delete?vault=obv", json={"path": "note.md", "id": A})
    mutation = await app_bridge.begin(row, "POST", "delete", {"vault": "obv"}, request.content)
    # Pause the original use just before teardown. A crash at this boundary
    # leaves only the file transfer and whatever the bridge actually persisted.
    observed = asyncio.Event()
    resume = asyncio.Event()

    class Use:
        dispatched = True
        retired = False

        def __init__(self):
            self.cleanup = []

        def add_cleanup(self, action):
            self.cleanup.append(action)

        async def release_cleanup(self, action):
            self.cleanup.remove(action)
            await action()

        async def send(self, client, request):
            if request.method == "GET":
                return httpx.Response(200, json={"id": A, "status": "done"}, request=request)
            archive(row, history, B)
            if response == "before-reply":
                raise httpx.ReadError("lost response")
            if response == "job":
                return httpx.Response(202, json={"id": A}, request=request)
            if response == "missing-id":
                return httpx.Response(200, json={}, request=request)
            return httpx.Response(200, json={"id": B}, request=request)

        async def abort(self):
            pass

        async def finish(self):
            observed.set()
            await resume.wait()
            try:
                while self.cleanup:
                    await self.cleanup.pop()()
            finally:
                self.retired = True
                while self.cleanup:
                    await self.cleanup.pop()()

    use = Use()
    task = asyncio.create_task(mutation.forward(use, request))
    try:
        await asyncio.wait_for(observed.wait(), 5)
        at_crash = mutation.journal.read_bytes()
    finally:
        resume.set()
    if response == "job":
        assert (await task).status_code == 202
        task = use.owner
    if response == "terminal":
        assert (await task).status_code == 200
    elif response == "before-reply":
        with pytest.raises(httpx.ReadError, match="lost response"):
            await task
        assert mutation.journal.read_bytes() == at_crash
    else:
        with pytest.raises(WikiError):
            await task
    entry = json.loads(at_crash)
    assert entry.get("trash_id") is None
    assert ("delete_receipt" in entry) == (response == "terminal")
    registry.close()
    mutation.journal.write_bytes(at_crash)
    cold = WikiRegistry()
    try:
        if response == "terminal":
            with cold.store(row["user_id"]).connect() as db:
                assert db.execute("SELECT document_id FROM app_trash WHERE trash_id=?", (B,)).fetchone()[0] == second
            assert not mutation.journal.exists()
        else:
            with pytest.raises(WikiError) as failure:
                cold.store(row["user_id"])
            assert failure.value.status == 409 and mutation.journal.read_bytes() == at_crash
    finally:
        cold.close()


@pytest.mark.parametrize("reason", ["save", "delete", "delete-crash"])
async def test_legacy_unconfirmed_intent(installation, tmp_path, auditor, reason, monkeypatch):
    interrupted = reason == "delete-crash"
    if interrupted:
        reason = "delete"
    _, row, history = installation
    uid = row["user_id"]
    config = registry.config(uid)
    path = history.store.path("note.md")
    old = history.capture_external(["note.md"])["note.md"]
    key, ctime = old.pop("file_key"), old.pop("ctime_ns")
    old.pop("links")
    operation = uuid.uuid4().hex
    journal = history.state / "external-change.json"
    registry.close()
    raw = json.dumps({
        "version": 2, "source_binding_protocol": 1, "id": operation, "before": {"note.md": old},
        "actor": "app:sapphire", "reason": reason, "paths": ["note.md"], "restored": None,
        "trash_root": str(Path(row["app_dir"] + ".data") / "trash/obv"), "trash_id": None,
    }).encode()
    journal.write_bytes(raw)
    if reason == "save":
        path.write_bytes(b"outside")
    for _ in range(2):
        cold = WikiRegistry()
        try:
            with pytest.raises(WikiError) as conflict:
                cold.store(uid)
            assert conflict.value.status == 409 and journal.read_bytes() == raw
        finally:
            cold.close()
    if reason == "save":
        assert path.read_bytes() == b"outside"
        return
    review = reconcile(uid)
    assert review["path_present"] and not review["candidates"]
    proof = {
        "operation_id": operation, "user_id": uid, "app_id": row["id"], "vault_id": config["vault_id"],
        "registration_generation": config["registration_generation"], "journal_sha256": hashlib.sha256(raw).hexdigest(),
        "path": "note.md", "document_id": old["document_id"], "file_key": key, "revision": old["hash"],
        "outcome": "not_dispatched", "ctime_ns": ctime,
    }
    evidence = tmp_path / "cancelled.json"
    evidence.write_text(auditor(proof | {"ctime_ns": ctime - 1}))
    with pytest.raises(WikiError):
        reconcile(uid, evidence)
    assert journal.read_bytes() == raw
    evidence.write_text(auditor(proof))
    if interrupted:
        def crash(writer):
            raise RuntimeError("lost after upgrade")

        with monkeypatch.context() as patch:
            patch.setattr(WikiHistory, "recover", crash)
            with pytest.raises(RuntimeError, match="lost after upgrade"):
                reconcile(uid, evidence)
        upgraded = journal.read_bytes()
        assert json.loads(upgraded)["offline_receipt"] == proof
        with monkeypatch.context() as patch:
            patch.setattr(app_trash, "_audit_key", Ed25519PrivateKey.generate().public_key)
            cold = WikiRegistry()
            try:
                with pytest.raises(WikiError):
                    cold.store(uid)
                assert journal.read_bytes() == upgraded
            finally:
                cold.close()
        cold = WikiRegistry()
        try:
            assert cold.store(uid).read("note.md")["id"] == old["document_id"]
        finally:
            cold.close()
    else:
        assert reconcile(uid, evidence)["settled"]
    assert not journal.exists()
    reopened = WikiHistory(registry.store(uid))
    assert reopened.store.read("note.md")["id"] == old["document_id"]
    with reopened.store.connect() as db:
        assert not db.execute("SELECT 1 FROM changes WHERE reason='delete'").fetchone()
    reopened.write("next.md", b"ok", None, "human", "create")


def managed_source(store, path):
    source = store.read("unchanged.md")
    note = store.read(path)
    WikiCuration(store).organize(
        path, note["revision"], None, ["managed"], [],
        [{"doc": source["id"], "revision": source["revision"], "location": "L1"}],
        "human", "organize", reuse_existing_summary=True,
    )
    assert source["id"].encode() not in store.path(path).read_bytes()
    with store.connect() as db:
        plan = source_bindings.current(db, note["id"])
        assert plan["entries"] and plan["entries"][0]["target_doc"] == source["id"]
        return note["id"], plan["entries"][0]["binding_id"]


def verify_managed_source(store, expected):
    doc = store.read("note.md")
    assert doc["id"] == expected[0]
    assert doc["metadata"]["author"] == "Weber 整理"
    assert doc["metadata"]["source_refs"][0]["status"] == "indexed"
    with store.connect() as db:
        assert source_bindings.current(db, doc["id"])["entries"][0]["binding_id"] == expected[1]


async def test_restore_managed_source_only_in_ledger(sapphire):
    row, history = sapphire
    expected = managed_source(history.store, "note.md")
    item = await delete(row, history, A)
    await restore(row, history, item)
    verify_managed_source(history.store, expected)
    registry.close()
    cold = WikiRegistry()
    try:
        verify_managed_source(cold.store(row["user_id"]), expected)
    finally:
        cold.close()


@pytest.mark.parametrize("crash", [None, "before-sync", "after-sync"])
async def test_delete_preserves_managed_successor_arriving_during_settlement(sapphire, monkeypatch, crash):
    row, history = sapphire
    store = history.store
    original = store.read("note.md")["id"]
    history.write("incoming.md", b"# Later\nEvidence.", None, "human", "create")
    successor = managed_source(store, "incoming.md")
    bind = app_trash.bind_delete
    sync = store.synchronize

    def move_after_binding(*args):
        bind(*args)
        store.path("incoming.md").rename(store.path("note.md"))
        if crash == "before-sync":
            raise RuntimeError("interrupted before sync")

    def stop_after_sync(**kwargs):
        sync(**kwargs)
        if kwargs.get("external") and crash == "after-sync":
            raise RuntimeError("interrupted after sync")

    with monkeypatch.context() as patch:
        patch.setattr(app_trash, "bind_delete", move_after_binding)
        patch.setattr(store, "synchronize", stop_after_sync)
        if crash:
            with pytest.raises(RuntimeError, match="interrupted"):
                await delete(row, history, A)
        else:
            await delete(row, history, A)
    if crash:
        registry.close()
        cold = WikiRegistry()
        try:
            store = cold.store(row["user_id"])
            verify_managed_source(store, successor)
        finally:
            cold.close()
        store = registry.store(row["user_id"])
    verify_managed_source(store, successor)
    with store.connect() as db:
        assert dict(db.execute("SELECT trash_id,document_id FROM app_trash")) == {A: original}
        deleted = db.execute("""SELECT r.document_id,m.after_state FROM changes c
            JOIN change_retention r ON r.change_id=c.id JOIN change_management m ON m.change_id=c.id
            WHERE c.reason='delete' AND c.status='applied'""").fetchall()
        assert [tuple(r) for r in deleted] == [(original, "null")]
    assert not (history.state / "external-change.json").exists()


async def test_same_bytes_restore_second_identity_and_replay_receipt(sapphire):
    row, history = sapphire
    first = label(history, "A")
    await delete(row, history, A)
    history.write("note.md", b"original", None, "human", "new")
    second = label(history, "B")
    assert first != second
    mutation = await app_bridge.begin(row, "POST", "delete", {"vault": "obv"}, b'{"path":"note.md","id":"spoof"}')
    item = archive(row, history, B)
    await mutation.receipt({"id": B})
    raw = mutation.journal.read_bytes()
    await mutation.finish()
    mutation.journal.write_bytes(raw)
    history.recover()
    with history.store.connect() as db:
        assert dict(db.execute("SELECT trash_id,document_id FROM app_trash")) == {A: first, B: second}
    await restore(row, history, item)
    verify_restored(history.store, second, "B")


@pytest.mark.parametrize("window", ["sync", "final-index", "after-index"])
async def test_restore_rechecks_destination_before_consuming_binding(sapphire, monkeypatch, window):
    row, history = sapphire
    original = label(history, "A")
    item = await delete(row, history, A)
    path = history.store.path("note.md")
    synchronize = history.store.synchronize
    index = history.store._index

    def replace():
        other = path.with_suffix(".tmp")
        other.write_bytes(path.read_bytes())
        other.replace(path)

    def replace_after_sync(**kwargs):
        synchronize(**kwargs)
        if kwargs.get("external") and window == "sync":
            replace()

    def around_index(db, relative, **kwargs):
        final = relative == "note.md" and kwargs.get("raw") is not None
        if final and window == "final-index":
            replace()
        result = index(db, relative, **kwargs)
        if final and window == "after-index":
            replace()
        return result

    monkeypatch.setattr(history.store, "synchronize", replace_after_sync)
    monkeypatch.setattr(history.store, "_index", around_index)
    with pytest.raises(WikiError) as conflict:
        await restore(row, history, item)
    assert conflict.value.status == 409
    assert (history.state / "external-change.json").exists()
    with history.store.connect() as db:
        assert dict(db.execute("SELECT trash_id,document_id FROM app_trash")) == {A: original}
        assert db.execute("SELECT path FROM document_identities WHERE id=?", (original,)).fetchone()[0] is None
        assert not db.execute("SELECT 1 FROM managed_notes WHERE path='note.md'").fetchone()
        assert not db.execute("SELECT 1 FROM changes WHERE reason='restore' AND status='applied'").fetchone()
    with pytest.raises(WikiError):
        history.recover()


async def test_replaced_restore_input_does_not_inherit_trashed_identity(sapphire):
    row, history = sapphire
    first = label(history, "A")
    item = await delete(row, history, A)
    replacement = item / "other"
    replacement.write_bytes(b"original")
    mutation = await app_bridge.begin(row, "POST", "restore", {"vault": "obv"}, json.dumps({"id": A}).encode())
    replacement.replace(item / "file")
    await mutation.finish()
    assert mutation.journal.exists()
    with pytest.raises(WikiError):
        history.recover()
    with history.store.connect() as db:
        assert dict(db.execute("SELECT trash_id,document_id FROM app_trash")) == {A: first}


@pytest.mark.parametrize("fault", ["unbound", "bound", "changed-info", "same-bytes-replacement", "successor", "wrong-receipt"])
async def test_ambiguous_or_conflicting_delete_never_consumes_evidence(sapphire, fault):
    row, history = sapphire
    first = label(history, "A")
    item = await delete(row, history, A)
    if fault == "unbound":
        with history.store.connect() as db:
            db.execute("DELETE FROM app_trash")
    history.write("note.md", b"original", None, "human", "new")
    second = label(history, "B")
    body = json.dumps({"path": "note.md", "id": A}).encode()
    mutation = await app_bridge.begin(row, "POST", "delete", {"vault": "obv"}, body)
    await mutation.confirm_dispatch()
    path = history.store.path("note.md")
    if fault in {"bound", "unbound"}:
        path.unlink()
    else:
        if fault == "same-bytes-replacement":
            other = path.with_suffix(".tmp")
            other.write_bytes(path.read_bytes())
            other.replace(path)
        new = archive(row, history, B)
        if fault == "changed-info":
            (new / "info.json").write_text(json.dumps({"id": A, "path": "note.md"}))
        if fault == "successor":
            path.write_bytes(b"successor")
        await mutation.receipt({"id": A if fault == "wrong-receipt" else B})
    raw = mutation.journal.read_bytes()
    with pytest.raises(WikiError) as error:
        await mutation.finish()
    assert error.value.status == 409
    for _ in range(2):
        with pytest.raises(WikiError):
            history.recover()
        assert mutation.journal.read_bytes() == raw
        assert (item / "file").read_bytes() == b"original"
        with history.store.connect() as db:
            assert dict(db.execute("SELECT trash_id,document_id FROM app_trash")) == (
                {} if fault == "unbound" else {A: first}
            )
            assert db.execute("SELECT id FROM document_identities WHERE path='note.md'").fetchone()[0] == second
    registry.close()
    cold = WikiRegistry()
    try:
        for _ in range(2):
            with pytest.raises(WikiError) as conflict:
                cold.store(row["user_id"])
            assert conflict.value.status == 409
        assert mutation.journal.read_bytes() == raw
    finally:
        cold.close()


@pytest.mark.parametrize("kind", ["fifo", "symlink", "held", "normal"])
def test_offline_review_rejects_special_or_busy_lock_without_hanging_and_releases_install_lock(
    installation, tmp_path, kind,
):
    import fcntl
    import os
    import subprocess

    from server.service_installation import InstallationOwner

    home, row, history = installation
    uid = row["user_id"]
    state = history.state
    lock = state / "vault.lock"
    registry.close()

    held_handle = None
    if kind == "fifo":
        lock.unlink(missing_ok=True)
        os.mkfifo(lock)
    elif kind == "symlink":
        target = tmp_path / "real-lock"
        target.write_bytes(b"")
        lock.unlink(missing_ok=True)
        lock.symlink_to(target)
    elif kind == "held":
        lock.unlink(missing_ok=True)
        lock.write_bytes(b"")
        held_handle = lock.open("rb")
        fcntl.flock(held_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        lock.unlink(missing_ok=True)
        lock.write_bytes(b"")

    program = r'''
import json, os, sys
from pathlib import Path
from server.config import settings
for name, value in json.loads(sys.argv[1]).items():
    setattr(settings, name, value)
from server.wiki.store import WikiError
from server.wiki.trash_review import reconcile
try:
    reconcile(sys.argv[2])
except WikiError as exc:
    print(f"WIKI:{exc.status}:{exc}")
    raise SystemExit(0 if exc.status == 409 else 2)
except BaseException as exc:
    print(f"OTHER:{type(exc).__name__}:{exc}")
    raise SystemExit(3)
raise SystemExit(4)
'''
    try:
        result = subprocess.run(
            [sys.executable, "-c", program, json.dumps(settings.model_dump(mode="json")), uid],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        output = result.stdout.strip()
        if kind == "normal":
            assert output == "WIKI:409:No original application intent available"
        else:
            assert output == "WIKI:409:Original Wiki lock is unavailable"
        # Installation lock must be released on every failure path.
        with closing(InstallationOwner(settings)) as next_owner:
            next_owner.acquire_offline()
    finally:
        if held_handle is not None:
            held_handle.close()
        if kind in {"fifo", "symlink"}:
            lock.unlink(missing_ok=True)
