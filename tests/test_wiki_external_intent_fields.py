"""Operation-specific intent fields are checked before any recovery effect."""

import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.wiki.history import atomic
from server.wiki.store import WikiError
from tests.test_wiki_external_journal_format import history as history


def durable_facts(history):
    with history.store.connect() as db:
        return {name: [tuple(row) for row in db.execute(f"SELECT * FROM {name} ORDER BY rowid")]
                for name in ("changes", "change_retention", "document_identities", "material_origins",
                             "source_binding_observations", "source_binding_head")}


@pytest.mark.parametrize("malformed", [
    "delete-missing-root", "delete-null-root", "delete-empty-root", "delete-list-root",
    "restore-list", "restore-string", "restore-missing-path", "restore-null-path",
    "restore-empty-path", "restore-escape-path", "restore-nontext-path", "restore-list-path",
    "restore-numeric-id", "restore-empty-id", "restore-missing-trash-id",
])
def test_malformed_operation_is_refused_before_policy_write_or_synchronization(history, malformed):
    original = b"# Original\nOriginal preimage and identity.\n"
    history.write("note.md", original, None, "human", "create")
    journal = history.state / "external-change.json"
    with history.locked():
        entry = {"version": 2, "source_binding_protocol": 1, "id": uuid.uuid4().hex,
                 "before": history.capture_external(["note.md"]), "paths": ["note.md"],
                 "actor": "app:sapphire", "reason": "delete" if malformed.startswith("delete") else "restore",
                 "trash_root": str(history.state / "nonexistent-trash")}
        if malformed.startswith("delete"):
            if malformed == "delete-missing-root":
                del entry["trash_root"]
            else:
                entry["trash_root"] = {"delete-null-root": None, "delete-empty-root": "", "delete-list-root": []}[malformed]
        else:
            restored = {"path": "note.md", "document_id": None}
            if malformed == "restore-list":
                restored = []
            elif malformed == "restore-string":
                restored = "invalid row"
            elif malformed == "restore-missing-path":
                del restored["path"]
            elif malformed == "restore-missing-trash-id":
                restored["document_id"] = entry["before"]["note.md"]["document_id"]
            elif malformed.endswith("-path"):
                restored["path"] = {"restore-null-path": None, "restore-empty-path": "",
                                    "restore-escape-path": "../outside.md", "restore-nontext-path": "image.png",
                                    "restore-list-path": []}[malformed]
            else:
                restored["document_id"] = 7 if malformed == "restore-numeric-id" else ""
            entry["restored"] = restored
        raw = json.dumps(entry, indent=2).encode()
        atomic(journal, raw)
        history.store.path("note.md").unlink()
    facts = durable_facts(history)
    blobs = {path.name: path.read_bytes() for path in history.blobs.iterdir()}

    with pytest.raises(WikiError, match="external.*format") as failure:
        history.recover()

    assert failure.value.status == 503
    assert journal.read_bytes() == raw
    assert not history.store.path("note.md").exists()
    assert durable_facts(history) == facts
    assert {path.name: path.read_bytes() for path in history.blobs.iterdir()} == blobs


def test_legacy_delete_without_trash_evidence_retains_original_intent(history):
    original = b"# Deleted\nOriginal deletion bytes.\n"
    history.write("note.md", original, None, "human", "create")
    journal = history.state / "external-change.json"
    with history.locked():
        trash_root = history.state / "nonexistent-trash"
        assert not trash_root.exists()
        entry = {"version": 2, "source_binding_protocol": 1, "id": uuid.uuid4().hex,
                 "before": history.capture_external(["note.md"]), "paths": ["note.md"],
                 "actor": "app:sapphire", "reason": "delete", "trash_root": str(trash_root)}
        atomic(journal, json.dumps(entry).encode())
        history.store.path("note.md").unlink()
    with pytest.raises(WikiError) as conflict:
        history.recover()
    assert conflict.value.status == 409
    assert json.loads(journal.read_bytes()) == entry and not trash_root.exists()
    assert not history.store.path("note.md").exists()
    with history.store.connect() as db:
        assert not db.execute("SELECT 1 FROM changes WHERE reason='delete'").fetchone()


@pytest.mark.parametrize("reason", ["rename", "upload", "restore", "git"])
def test_unconfirmed_legacy_app_effect_is_not_attributed(history, reason):
    history.write("old.md", b"original", None, "human", "create")
    before = history.capture_external(["old.md"])
    journal = history.state / "external-change.json"
    entry = {"version": 2, "source_binding_protocol": 1, "id": uuid.uuid4().hex,
             "before": before if reason in {"rename", "git"} else {},
             "paths": {"git": None, "rename": ["old.md", "new.md"]}.get(reason, ["new.md"]),
             "actor": "app:sapphire", "reason": reason, "restored": None}
    raw = json.dumps(entry).encode()
    atomic(journal, raw)
    if reason in {"rename", "git"}:
        history.store.path("old.md").rename(history.store.path("new.md"))
    else:
        history.store.path("new.md").write_bytes(b"outside")
    facts = durable_facts(history)
    for _ in range(2):
        with pytest.raises(WikiError) as blocked:
            history.recover()
        assert blocked.value.status == 409
        assert journal.read_bytes() == raw and durable_facts(history) == facts


def substitute_once(monkeypatch, target, other):
    """Return a foreign open handle while putting the original back at its path."""
    parked = other.with_name("parked")
    original_open = Path.open

    def substitute_handle(path, *args, **kwargs):
        if path != target or not other.exists():
            return original_open(path, *args, **kwargs)
        target.rename(parked)
        other.rename(target)
        try:
            return original_open(path, *args, **kwargs)
        finally:
            parked.replace(target)

    monkeypatch.setattr(Path, "open", substitute_handle)


@pytest.mark.parametrize("name", ["file", "info.json"])
def test_trash_snapshot_rejects_transient_read(tmp_path, monkeypatch, name):
    from server.wiki import app_trash

    item = tmp_path / uuid.uuid4().hex
    item.mkdir()
    (item / "file").write_bytes(b"original")
    (item / "info.json").write_text(json.dumps({"id": item.name, "path": "note.md"}))
    other = tmp_path / "other"
    other.write_text(json.dumps({"id": item.name, "path": "other.md"}))
    substitute_once(monkeypatch, item / name, other)
    with pytest.raises(WikiError) as conflict:
        app_trash.snapshot(tmp_path, item.name)
    assert conflict.value.status == 409 and not other.exists()


@pytest.mark.parametrize("window", [None, "before", "after", "transient", "transient-same", "move-out-in"])
@pytest.mark.parametrize("restored", [None, {"path": "note.md", "document_id": None}])
def test_current_restore_preserves_nullable_document_identity(history, restored, window, monkeypatch):
    from server.wiki import app_trash

    raw = b"# Returned\nCurrent returned bytes without an old document identity.\n"
    journal = history.state / "external-change.json"
    with history.locked():
        tid = uuid.uuid4().hex
        archive = history.state / "trash" / tid
        archive.mkdir(parents=True)
        (archive / "file").write_bytes(raw)
        (archive / "info.json").write_text(json.dumps({"id": tid, "path": "note.md"}))
        if restored:
            with history.store.connect() as db:
                db.execute("INSERT INTO app_trash(trash_id,path) VALUES(?,?)", (tid, "note.md"))
                restored = dict(db.execute("SELECT * FROM app_trash WHERE trash_id=?", (tid,)).fetchone())
        entry = {"version": 3, "phase": "dispatched", "source_binding_protocol": 1, "id": uuid.uuid4().hex,
                 "before": history.capture_external(["note.md"]), "paths": ["note.md"],
                 "actor": "app:sapphire", "reason": "restore", "restored": restored,
                 "trash_id": tid, "trash_root": str(archive.parent), "restore_input": app_trash.snapshot(archive.parent, tid)}
        atomic(journal, json.dumps(entry).encode())
        (archive / "file").rename(history.store.path("note.md"))
    if window in ("transient", "transient-same"):
        # The correct name and object are back before any subsequent path check.
        target = history.store.path("note.md")
        other = history.state / "other"
        other.write_bytes(raw if window == "transient-same" else b"# Unrelated\n")
        evidence = journal.read_bytes()
        with monkeypatch.context() as patch:
            substitute_once(patch, target, other)
            with pytest.raises(WikiError) as conflict:
                history.recover()
        assert conflict.value.status == 409 and not other.exists()
        assert journal.read_bytes() == evidence and target.read_bytes() == raw
        with history.store.connect() as db:
            assert not db.execute("SELECT 1 FROM changes WHERE status='applied'").fetchone()
            assert not db.execute("SELECT 1 FROM documents WHERE path='note.md'").fetchone()
            assert bool(db.execute("SELECT 1 FROM app_trash").fetchone()) == bool(restored)
    elif window in ("before", "after"):
        index = history.store._index

        def replace():
            replacement = history.store.root / "other.tmp"
            replacement.write_bytes(raw)
            replacement.replace(history.store.path("note.md"))

        def substitute(db, relative, **kwargs):
            if kwargs.get("raw") and window == "before":
                replace()
            result = index(db, relative, **kwargs)
            if kwargs.get("raw") and window == "after":
                replace()
            return result

        monkeypatch.setattr(history.store, "_index", substitute)
        with pytest.raises(WikiError) as conflict:
            history.recover()
        assert conflict.value.status == 409 and journal.exists()
        with history.store.connect() as db:
            assert not db.execute("SELECT 1 FROM changes WHERE status='applied'").fetchone()
            assert bool(db.execute("SELECT 1 FROM app_trash").fetchone()) == bool(restored)
        return
    history.finish_external(entry)
    with history.store.connect() as db:
        assert not db.execute("SELECT 1 FROM app_trash").fetchone()
        first = db.execute("SELECT id FROM document_identities WHERE path='note.md'").fetchone()[0]
        applied = db.execute("""SELECT t.document_id FROM changes c JOIN change_retention t ON t.change_id=c.id
                                WHERE c.path='note.md' AND c.status='applied'""").fetchone()
        assert applied["document_id"] == first
    if window == "move-out-in":
        from server.wiki import events

        evidence = journal.read_bytes()
        target = history.store.path("note.md")
        outside = history.state / "outside-vault.md"
        clock = [0.0]
        with history.locked(), monkeypatch.context() as timeout:
            timeout.setattr(events, "time", SimpleNamespace(monotonic=lambda: clock[0]))
            target.rename(outside)
            assert history.store.events.drain().pending_moves
            outside.rename(target)
            clock[0] = 2.0
            with pytest.raises(WikiError, match="restore binding changed") as failure:
                history.recover()
        assert failure.value.status == 409 and journal.read_bytes() == evidence
        assert target.read_bytes() == raw
        with history.store.connect() as db:
            assert db.execute("SELECT path FROM document_identities WHERE id=?", (first,)).fetchone()[0] is None
            assert not db.execute("SELECT 1 FROM document_identities WHERE path='note.md'").fetchone()
            assert [row[0] for row in db.execute("SELECT document_id FROM change_retention")] == [first]
        return
    history.recover()
    assert not journal.exists() and history.store.path("note.md").read_bytes() == raw
    assert history.store.read("note.md")["id"] == first
    with history.store.connect() as db:
        hashes = db.execute("SELECT after_hash FROM changes WHERE status='applied'").fetchall()
        assert [row[0] for row in hashes] == [entry["restore_input"]["hash"]]
        assert db.execute("SELECT revision FROM documents WHERE path='note.md'").fetchone()[0] == hashes[0][0]
    assert history.store.read("note.md")["content"] == raw.decode()
