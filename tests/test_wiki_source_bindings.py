"""Historical source facts survive graph loss, path reuse and exact-side recovery."""

import json
import re
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from server.wiki import format, source_bindings
from server.wiki import history as history_module
from server.wiki.history import WikiHistory
from server.wiki.store import WikiError, WikiStore
from tests.wiki_app import journal_delete


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    store = WikiStore(root, tmp_path / "state", uuid.uuid4().hex, create=True)
    try:
        yield WikiHistory(store)
    finally:
        store.close()


def source(path="a.md", *, label="one", location="L1", recorded="old"):
    return (f"---\nsources:\n  - resource: {path}\n    id: {label}\n"
            f"    location: {location}\n    revision: {recorded}\n---\n# Consumer\nA conditional claim.\n").encode()


def setup_replacement(history):
    history.write("a.md", b"# A\nOriginal evidence.\n", None, "human", "create")
    a = history.store.read("a.md")
    raw = source(recorded=a["revision"])
    receipt = history.write("consumer.md", raw, None, "human", "create")
    consumer = history.store.read("consumer.md")
    history.store.path("a.md").rename(history.store.path("moved.md"))
    history.store.refresh()
    history.write("a.md", b"# B\nDifferent evidence.\n", None, "human", "replacement")
    return a, consumer, raw, receipt


def head(store, doc):
    with store.connect() as db:
        return source_bindings.current(db, doc)


def dependency(store, doc="consumer.md"):
    return store.read(doc)["metadata"]["source_refs"][0]


def reopen(store):
    store.close()
    return WikiStore(store.root, store.state, store.vault_id, health=store.health)


@pytest.fixture
def v12_header(monkeypatch):
    """Write real plans with the exact pre-upgrade delimiter grammar."""
    with monkeypatch.context() as old:
        old.setattr(format, "VERSION", "okf-parser-v12")
        old.setattr(format, "_FRONT", re.compile(r"\A\ufeff?---\r?\n(.*?)\r?\n---(?:\r?\n|$)", re.S))
        yield old


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("declaration", [b"sources: [{resource: a.md}]", b"x_wiki: {representation_of: a.md}"])
def test_restore_v12_empty_header_keeps_old_observation_out_of_current_sources(history, v12_header, side, declaration):
    path = "consumer.md"
    raw = b"---\n---\n" + declaration + b"\n---\n# Original\n"
    history.write("a.md", b"# Evidence", None, "human", "Target")
    first = history.write(path, raw, None, "human", "Original")
    doc = history.store.read(path)["id"]
    second = history.write(path, b"# Replacement", first["revision"], "human", "Edit")
    change_id = (first if side == "after" else second)["change_id"]
    with history.store.connect() as db:
        saved = source_bindings.change_plan(db, change_id, side)
        assert saved["confirmed"] and len(saved["entries"]) == 1
        binding = db.execute("SELECT * FROM source_bindings WHERE id=?", (saved["entries"][0]["binding_id"],)).fetchone()
    v12_header.undo()
    store = reopen(history.store)
    try:
        WikiHistory(store).restore(change_id, second["revision"], side, "human")
        assert store.path(path).read_bytes() == raw
        assert not store.read(doc)["metadata"].get("source_refs")
        assert head(store, doc)["entries"] == []
        with store.connect() as db:
            assert source_bindings.change_plan(db, change_id, side) == source_bindings.observation(db, saved["id"]) == saved
            assert db.execute("SELECT * FROM source_bindings WHERE id=?", (binding["id"],)).fetchone() == binding
    finally:
        store.close()


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("damage", ["revision", "owner", "entry", "binding", "removed"])
def test_v12_empty_header_does_not_excuse_damaged_restore_evidence(history, v12_header, damage, retained):
    if retained:
        original, _ = retained_version(history)
    else:
        raw = b"---\n---\nsources: [{resource: a.md}]\n---\n# Original"
        original = history.write("consumer.md", raw, None, "human", "Original")
    changed = history.write("consumer.md", b"# Edited", original["revision"], "human", "Edit")
    v12_header.undo()
    with history.store.connect() as db:
        saved = source_bindings.change_plan(db, changed["change_id"], "before")
        if damage == "binding":
            db.execute("DELETE FROM source_bindings WHERE id=?", (saved["entries"][0]["binding_id"],))
        elif damage == "entry":
            saved["entries"][0]["source"]["resource"] = "other.md"
        elif damage == "removed":
            saved["entries"] = []
        else:
            saved["source_doc" if damage == "owner" else "revision"] = "wrong"
        db.execute("UPDATE change_source_bindings SET before_plan=? WHERE change_id=?",
                   (source_bindings.encoded(saved), changed["change_id"]))
    with pytest.raises(WikiError) as rejected:
        history.restore(changed["change_id"], changed["revision"], "before", "human")
    assert rejected.value.status == 503
    assert history.store.path("consumer.md").read_bytes() == b"# Edited"


PORTABLE_PROSE = b'---\n---\n<!-- octopus-wiki {"sources":[{"resource":"a.md"}]} -->\n---\n# Body'


def test_v12_yaml_error_does_not_import_current_sources_into_restored_observation(history, v12_header):
    history.write("a.md", b"# Current target", None, "human", "Target")
    first = history.write("consumer.md", PORTABLE_PROSE, None, "human", "Original")
    consumer = history.store.read("consumer.md")
    assert consumer["metadata"]["frontmatter_error"]
    old = head(history.store, consumer["id"])
    assert old["entries"] == []
    second = history.write("consumer.md", b"---\nsources: [{resource: a.md}]\n---\n# Edited",
                           first["revision"], "human", "Declare a source")
    assert dependency(history.store)["doc"] == history.store.read("a.md")["id"]
    v12_header.undo()
    history.restore(first["change_id"], second["revision"], "after", "human")
    assert history.store.path("consumer.md").read_bytes() == PORTABLE_PROSE
    assert dependency(history.store)["status"] == "unknown"
    with history.store.connect() as db:
        assert source_bindings.observation(db, old["id"]) == old


RETAINED_PROSE = b"---\n---\nOrdinary prose\n---\n# Body"


def retained_version(history, *, filesystem=False, original=None, raw=RETAINED_PROSE):
    path = "consumer.md"
    history.write("a.md", b"# Evidence", None, "human", "Target")
    first = history.write(path, original or source(), None, "human", "Declare source")
    previous = head(history.store, history.store.read(path)["id"])
    if filesystem:
        history.store.path(path).write_bytes(raw)
        history.store.refresh()
        change = history.store.read(path)
    else:
        change = history.write(path, raw, first["revision"], "human", "Old parser error")
    note = history.store.read(path)
    assert note["metadata"]["frontmatter_retained_from"] == {"doc": note["id"], "revision": first["revision"]}
    saved = head(history.store, note["id"])
    assert saved["confirmed"] and saved["revision"] == change["revision"]
    assert previous["entries"][0]["binding_id"] in {item["binding_id"] for item in saved["entries"]}
    return change, saved


@pytest.mark.parametrize(("side", "filesystem"), [("before", False), ("after", False), ("before", True)])
def test_v12_retained_sources_stay_historical_on_either_restore_side(history, v12_header, side, filesystem):
    change, saved = retained_version(history, filesystem=filesystem)
    edit = history.write("consumer.md", source("other.md"), change["revision"], "human", "Edit")
    selected = change if side == "after" else edit
    v12_header.undo()
    history.restore(selected["change_id"], edit["revision"], side, "human")
    assert history.store.path("consumer.md").read_bytes() == RETAINED_PROSE
    assert not history.store.read("consumer.md")["metadata"].get("source_refs")
    assert head(history.store, saved["source_doc"])["entries"] == []
    with history.store.connect() as db:
        assert source_bindings.observation(db, saved["id"]) == saved
        historical = source_bindings.change_plan(db, selected["change_id"], side)
        assert historical["entries"][0]["binding_id"] == saved["entries"][0]["binding_id"]


@pytest.mark.parametrize("external", [False, True], ids=["restore", "save"])
@pytest.mark.parametrize(("header", "portable", "expected"), [
    ("sources: [{resource: a.md}]", '{"x_wiki":{"representation_of":"b.md"}}', ["a.md", "b.md"]),
    ("x_wiki: {representation_of: a.md}", '{"sources":[{"resource":"b.md"}]}', ["b.md", "a.md"]),
    ("sources: [{resource: a.md, id: one}, {resource: a.md, id: two}]", "", ["a.md", "a.md"]),
    ("sources: [{resource: a.md}]\nx_wiki: {profile: article-v1}",
     '{"x_wiki":{"representation_of":"b.md"}}', ["a.md"]),
    ("sources: []\nx_wiki: {representation_of: a.md}", '{"sources":[{"resource":"b.md"}]}', ["a.md"]),
], ids=["retained-sources", "retained-representation", "duplicate-selector", "profile", "empty-list"])
def test_v12_replays_retained_fields_and_binding_choices(history, v12_header, external, header, portable, expected):
    path = "consumer.md"
    history.write("b.md", b"# Other evidence", None, "human", "Target")
    original = f"---\n{header}\n---\n# Previous".encode()
    raw = RETAINED_PROSE + (f"\n\n<!-- octopus-wiki {portable} -->".encode() if portable else b"")
    _, saved = retained_version(history, filesystem=True, original=original, raw=raw)
    assert [item["source"]["resource"] for item in saved["entries"]] == expected
    assert all(item["policy"] == "bound" for item in saved["entries"])
    if not portable:
        assert [item["label"] for item in saved["entries"]] == ["one", "two"]
        assert len({item["binding_id"] for item in saved["entries"]}) == 1
    replacement = b"# Replacement"
    if external:
        journal = pending_external_save(history, replacement)
    else:
        edit = history.write(path, replacement, saved["revision"], "human", "Edit")
    v12_header.undo()
    if not external:
        history.restore(edit["change_id"], edit["revision"], "before", "human")
    history.store.close()
    for _ in range(2):
        store = WikiStore(history.store.root, history.store.state, history.store.vault_id)
        try:
            assert store.path(path).read_bytes() == (replacement if external else raw)
            assert store.read(path)["id"] == saved["source_doc"]
            with store.connect() as db:
                assert source_bindings.observation(db, saved["id"]) == saved
                active = source_bindings.current(db, saved["source_doc"])
                if external:
                    assert not journal.exists() and active["entries"] == []
                    changes = db.execute("SELECT id FROM changes WHERE reason='save'").fetchall()
                    assert len(changes) == 1
                    active = source_bindings.change_plan(db, changes[0][0], "before")
                assert [(item["source"]["resource"], item["policy"]) for item in active["entries"]] == (
                    [("b.md", "unknown")] if portable else [])
        finally:
            store.close()


def test_v12_retention_checks_both_bindings_even_when_only_the_first_was_reused(history, v12_header):
    original = b"---\nsources: [{resource: a.md, id: one}, {resource: a.md, id: two}]\n---\n# Original"
    change, saved = retained_version(history, filesystem=True, original=original)
    edit = history.write("consumer.md", b"# Edited", change["revision"], "human", "Edit")
    v12_header.undo()
    with history.store.connect() as db:
        reused = saved["entries"][0]["binding_id"]
        assert saved["entries"][1]["binding_id"] == reused
        deleted = db.execute("DELETE FROM source_bindings WHERE source_doc=? AND id<>?", (saved["source_doc"], reused))
        assert deleted.rowcount == 1
    with pytest.raises(WikiError) as rejected:
        history.restore(edit["change_id"], edit["revision"], "before", "human")
    assert rejected.value.status == 503
    assert history.store.path("consumer.md").read_bytes() == b"# Edited"


def test_later_matching_binding_cannot_prove_v12_retention(history, v12_header):
    path = "consumer.md"
    history.write("a.md", b"# Evidence", None, "human", "Target")
    first = history.write(path, RETAINED_PROSE, None, "human", "Original")
    doc = history.store.read(path)["id"]
    # Simulate an inconsistent historical selection with a genuine observation
    # and binding, but no preceding revision that declared the source.
    with history.store.connect() as db:
        items = source_bindings.entries({"sources": [{"resource": "a.md"}]})
        draft = source_bindings.plan(db, doc, path, first["revision"], items, "capture:" + uuid.uuid4().hex)
        saved = source_bindings.seal(db, draft)
        db.execute("UPDATE change_source_bindings SET after_plan=? WHERE change_id=?",
                   (source_bindings.encoded(saved), first["change_id"]))
    raw = b"---\nsources: [{resource: a.md}]\n---\n# Later"
    edit = history.write(path, raw, first["revision"], "human", "Declare source later")
    assert head(history.store, doc)["entries"][0]["binding_id"] == saved["entries"][0]["binding_id"]
    v12_header.undo()
    with pytest.raises(WikiError) as rejected:
        history.restore(first["change_id"], edit["revision"], "after", "human")
    assert rejected.value.status == 503
    assert history.store.path(path).read_bytes() == raw


def pending_external_save(history, raw, path="consumer.md"):
    journal = history.state / "external-change.json"
    with history.locked():
        history_module.atomic(journal, json.dumps({
            "version": 3, "phase": "dispatched", "source_binding_protocol": 1, "id": uuid.uuid4().hex,
            "before": history.capture_external([path]), "paths": [path], "actor": "app:sapphire", "reason": "save",
        }).encode())
        history.store.path(path).write_bytes(raw)
    return journal


def rename_consumer(history, target):
    paths = ["consumer.md", target]
    with history.locked():
        journal = history.state / "external-change.json"
        history_module.atomic(journal, json.dumps({
            "version": 3, "phase": "dispatched", "source_binding_protocol": 1, "id": uuid.uuid4().hex,
            "before": history.capture_external(paths), "paths": paths, "actor": "app:sapphire", "reason": "rename",
        }).encode())
        history.store.path(paths[0]).rename(history.store.path(target))
        history.recover()
    assert not journal.exists()


@pytest.mark.parametrize("target", ["0.md", "z.md"])
@pytest.mark.parametrize("external", [False, True], ids=["restore", "save"])
def test_v12_retention_survives_rename_in_either_path_order(history, v12_header, target, external):
    if external:
        history.write("a.md", b"# Evidence", None, "human", "Target")
        first = history.write("consumer.md", source(), None, "human", "Declare source")
        doc = history.store.read("consumer.md")["id"]
        prior = head(history.store, doc)
        rename_consumer(history, target)
        history.store.path(target).write_bytes(RETAINED_PROSE)
        history.store.refresh()
        assert history.store.read(target)["metadata"]["frontmatter_retained_from"] == {
            "doc": doc, "revision": first["revision"]}
        saved = head(history.store, doc)
        assert saved["entries"][0]["binding_id"] == prior["entries"][0]["binding_id"]
        journal = pending_external_save(history, source(), target)
    else:
        change, saved = retained_version(history)
        doc = saved["source_doc"]
        rename_consumer(history, target)
        edit = history.write(target, source(), change["revision"], "human", "Edit")
    v12_header.undo()
    if not external:
        history.restore(edit["change_id"], edit["revision"], "before", "human")
    history.store.close()
    for _ in range(2):
        store = WikiStore(history.store.root, history.store.state, history.store.vault_id)
        try:
            assert store.path(target).read_bytes() == (source() if external else RETAINED_PROSE)
            assert store.read(target)["id"] == doc
            with store.connect() as db:
                assert source_bindings.observation(db, saved["id"]) == saved
                if external:
                    assert not journal.exists()
                    changes = db.execute("SELECT id FROM changes WHERE reason='save'").fetchall()
                    assert len(changes) == 1
                    assert source_bindings.change_plan(db, changes[0][0], "before")["entries"] == []
                else:
                    assert source_bindings.current(db, doc)["entries"] == []
        finally:
            store.close()


@pytest.mark.parametrize("damage", ["owner", "digest", "plan", "malformed"])
def test_v12_retention_requires_an_intact_rename_destination(history, v12_header, damage):
    change, _ = retained_version(history)
    rename_consumer(history, "z.md")
    edit = history.write("z.md", source(), change["revision"], "human", "Edit")
    v12_header.undo()
    with history.store.connect() as db:
        move = db.execute("SELECT id FROM changes WHERE path='z.md' AND reason='rename'").fetchone()[0]
        if damage == "owner":
            db.execute("UPDATE change_retention SET document_id='other' WHERE change_id=?", (move,))
        elif damage == "digest":
            db.execute("UPDATE changes SET after_hash=? WHERE id=?", (edit["revision"], move))
        elif damage == "malformed":
            db.execute("UPDATE change_source_bindings SET after_plan='{' WHERE change_id=?", (move,))
        else:
            db.execute("UPDATE change_source_bindings SET after_plan=before_plan WHERE change_id=?", (move,))
    with pytest.raises(WikiError) as rejected:
        history.restore(edit["change_id"], edit["revision"], "before", "human")
    assert rejected.value.status == 503
    assert history.store.path("z.md").read_bytes() == source()


def test_v12_retention_cannot_cross_a_real_deletion(history, v12_header):
    path = "consumer.md"
    history.write("a.md", b"# Evidence", None, "human", "Target")
    seed = history.write(path, RETAINED_PROSE, None, "human", "Original prose")
    first = history.write(path, source(), seed["revision"], "human", "Declare source")
    doc = history.store.read(path)["id"]
    prior = head(history.store, doc)
    history.write(path, None, first["revision"], "human", "Delete")
    assert head(history.store, doc)["revision"] is None
    created = history.restore(seed["change_id"], None, "after", "human")
    assert history.store.read(path)["id"] == doc
    assert head(history.store, doc)["entries"] == []
    # A valid binding from the same identity predates the deletion. It
    # cannot substantiate a claim of retention on the recreated side.
    with history.store.connect() as db:
        draft = source_bindings.plan(db, doc, path, created["revision"], prior["entries"],
                                     "capture:" + uuid.uuid4().hex, prior=prior)
        saved = source_bindings.seal(db, draft)
        db.execute("UPDATE change_source_bindings SET after_plan=? WHERE change_id=?",
                   (source_bindings.encoded(saved), created["change_id"]))
    edit = history.write(path, source(), created["revision"], "human", "Edit")
    v12_header.undo()
    with pytest.raises(WikiError) as rejected:
        history.restore(created["change_id"], edit["revision"], "after", "human")
    assert rejected.value.status == 503
    assert history.store.path(path).read_bytes() == source()


@pytest.mark.parametrize("interrupted_sync", [False, True])
def test_external_save_with_v12_retained_sources_settles_once(history, v12_header, interrupted_sync):
    if interrupted_sync:
        history.write("a.md", b"# Evidence", None, "human", "Target")
        history.write("consumer.md", source(), None, "human", "Declare source")
        raw = RETAINED_PROSE
        journal = pending_external_save(history, raw)
        sync = history.store.synchronize

        def interrupt(*args, **kwargs):
            sync(*args, **kwargs)
            if kwargs.get("source_plans"):
                raise RuntimeError("after sync")

        v12_header.setattr(history.store, "synchronize", interrupt)
        with pytest.raises(RuntimeError, match="after sync"):
            history.recover()
        intent = json.loads(journal.read_text())
        prior = intent["before"]["consumer.md"]["source_plan"]
        saved = head(history.store, prior["source_doc"])
        assert saved["context"] == intent["source_policies"]["consumer.md"]["context"]
        assert saved["entries"][0]["binding_id"] == prior["entries"][0]["binding_id"]
    else:
        _, saved = retained_version(history)
        raw = b"# Replacement"
        journal = pending_external_save(history, raw)
        assert json.loads(journal.read_text())["before"]["consumer.md"]["source_plan"] == saved
    v12_header.undo()
    history.store.close()
    for _ in range(2):
        store = WikiStore(history.store.root, history.store.state, history.store.vault_id)
        try:
            assert not journal.exists()
            assert store.path("consumer.md").read_bytes() == raw
            assert store.read("consumer.md")["id"] == saved["source_doc"]
            assert head(store, saved["source_doc"])["entries"] == []
            with store.connect() as db:
                assert source_bindings.observation(db, saved["id"]) == saved
                changes = db.execute("SELECT id FROM changes WHERE reason='save'").fetchall()
                assert len(changes) == 1
                side = "after" if interrupted_sync else "before"
                assert source_bindings.change_plan(db, changes[0][0], side)["entries"] == []
        finally:
            store.close()


def test_restore_after_identical_save_accepts_the_existing_observation(history):
    raw = source()
    first = history.write("consumer.md", raw, None, "human", "Original")
    same = history.write("consumer.md", raw, first["revision"], "human", "Save unchanged")
    changed = history.write("consumer.md", b"# Edited", same["revision"], "human", "Edit")
    history.restore(same["change_id"], changed["revision"], "after", "human")
    assert history.store.path("consumer.md").read_bytes() == raw


def test_bound_source_survives_complete_derived_graph_loss_and_reopen(history):
    a, consumer, _, _ = setup_replacement(history)
    before = head(history.store, consumer["id"])
    with history.store.connect() as db:
        db.execute("DROP TABLE wiki_edges")
        db.execute("DROP TABLE wiki_edge_lookups")
    current = reopen(history.store)
    try:
        assert dependency(current)["doc"] == a["id"]
        assert head(current, consumer["id"]) == before
        assert current.graph(consumer["id"])["edges"][0]["to"] == a["id"]
    finally:
        current.close()


def test_equal_bytes_snapshot_unknown_and_exact_history_side_are_distinct_observations(history):
    a, consumer, raw, original = setup_replacement(history)
    proved = head(history.store, consumer["id"])
    snapshot = uuid.uuid4().hex
    folder = history.state / "snapshots"
    folder.mkdir(exist_ok=True)
    (folder / (snapshot + ".json")).write_text(json.dumps({
        "id": snapshot, "files": {"consumer.md": history.blob(raw)},
    }))
    history.restore_snapshot(snapshot, ["consumer.md"], {"consumer.md": consumer["revision"]})
    unknown = head(history.store, consumer["id"])
    assert proved["revision"] == unknown["revision"]
    assert proved["id"] != unknown["id"]
    assert dependency(history.store)["doc"] is None
    assert dependency(history.store)["status"] == "unknown"
    history.write("consumer.md", raw.replace(b"L1", b"L2"), consumer["revision"], "human", "locator edit")
    assert dependency(history.store)["status"] == "unknown"
    current = history.store.read("consumer.md")
    history.restore(original["change_id"], current["revision"], "after", "human")
    assert dependency(history.store)["doc"] == a["id"]
    with history.store.connect() as db:
        assert source_bindings.observation(db, unknown["id"]) == unknown


def test_history_restore_copy_reowns_proof_and_preserves_target(history):
    a, consumer, raw, original = setup_replacement(history)
    history.store.path("consumer.md").rename(history.store.path("other.md"))
    history.store.refresh()
    history.restore(original["change_id"], None, "after", "human")
    copy = history.store.read("consumer.md")
    assert copy["id"] != consumer["id"]
    assert history.store.path("consumer.md").read_bytes() == raw
    assert dependency(history.store)["doc"] == a["id"]
    assert dependency(history.store, "other.md")["doc"] == a["id"]
    with history.store.connect() as db:
        entry = head(history.store, copy["id"])["entries"][0]
        assert db.execute("SELECT source_doc FROM source_bindings WHERE id=?", (entry["binding_id"],)).fetchone()[0] == copy["id"]


def test_history_restore_copy_preserves_target_confirmed_after_selected_observation(history):
    raw = source("future.md")
    original = history.write("consumer.md", raw, None, "human", "create before target")
    consumer = history.store.read("consumer.md")
    selected = head(history.store, consumer["id"])
    assert selected["entries"][0]["policy"] == "unresolved"
    history.write("future.md", b"# A\nOriginal evidence.\n", None, "human", "create target")
    a = history.store.read("future.md")
    assert dependency(history.store)["doc"] == a["id"]
    history.store.path("future.md").rename(history.store.path("moved.md"))
    history.store.refresh()
    history.write("future.md", b"# B\nDifferent evidence.\n", None, "human", "reuse path")
    b = history.store.read("future.md")
    assert b["id"] != a["id"]
    history.store.path("consumer.md").rename(history.store.path("other.md"))
    history.store.refresh()
    history.restore(original["change_id"], None, "after", "human")
    copy = history.store.read("consumer.md")
    assert copy["id"] != consumer["id"]
    assert history.store.path("consumer.md").read_bytes() == raw
    assert dependency(history.store)["doc"] == a["id"]
    assert dependency(history.store, "other.md")["doc"] == a["id"]
    with history.store.connect() as db:
        # The old occurrence remains unresolved evidence; the durable binding
        # records its later confirmation, which a copy must preserve.
        assert source_bindings.observation(db, selected["id"]) == selected
        assert source_bindings.change_plan(db, original["change_id"], "after") == selected
        copied = source_bindings.current(db, copy["id"])["entries"][0]
        assert copied["binding_id"] != selected["entries"][0]["binding_id"]
        assert db.execute("SELECT source_doc,target_doc FROM source_bindings WHERE id=?",
                          (copied["binding_id"],)).fetchone()[:] == (copy["id"], a["id"])
        db.execute("DROP TABLE wiki_edges")
        db.execute("DROP TABLE wiki_edge_lookups")
    current = reopen(history.store)
    try:
        assert dependency(current)["doc"] == a["id"]
        assert dependency(current, "other.md")["doc"] == a["id"]
        with current.connect() as db:
            assert source_bindings.observation(db, selected["id"]) == selected
    finally:
        current.close()


@pytest.mark.parametrize("damage", ["missing", "owner", "selector"])
def test_history_restore_copy_rejects_missing_or_mismatched_binding_proof(history, damage):
    _, consumer, _, original = setup_replacement(history)
    history.write("unrelated.md", source("other-target.md"), None, "human", "unrelated source")
    unrelated = head(history.store, history.store.read("unrelated.md")["id"])
    history.store.path("consumer.md").rename(history.store.path("other.md"))
    history.store.refresh()
    with history.store.connect() as db:
        selected = source_bindings.change_plan(db, original["change_id"], "after")
        if damage == "missing":
            selected["entries"][0]["binding_id"] = uuid.uuid4().hex
        elif damage == "owner":
            selected["source_doc"] = unrelated["source_doc"]
        else:
            # Same owner, different selector: a valid proof for a different
            # reference must not authorize this occurrence.
            history_entry = unrelated["entries"][0]
            selected["entries"][0]["binding_id"] = history_entry["binding_id"]
            selected["source_doc"] = unrelated["source_doc"]
        db.execute("UPDATE change_source_bindings SET after_plan=? WHERE change_id=?",
                   (source_bindings.encoded(selected), original["change_id"]))
    with pytest.raises(WikiError, match="proof") as rejected:
        history.restore(original["change_id"], None, "after", "human")
    assert rejected.value.status == 503
    assert not history.store.path("consumer.md").exists()
    assert head(history.store, consumer["id"])["source_doc"] == consumer["id"]


@pytest.mark.parametrize("window", ["prepared", "replaced"])
def test_prepared_proposal_confirms_source_only_when_applied_and_recovers_exact_plan(history, monkeypatch, window):
    history.write("a.md", b"# A\nEvidence A.\n", None, "human", "create")
    history.write("b.md", b"# B\nEvidence B.\n", None, "human", "create")
    a, b = history.store.read("a.md"), history.store.read("b.md")
    history.write("consumer.md", source(), None, "human", "create")
    consumer = history.store.read("consumer.md")
    atomic = history_module.atomic

    def interrupted(path, raw, **kwargs):
        if path == history.store.path("consumer.md"):
            if window == "replaced":
                atomic(path, raw, **kwargs)
            raise RuntimeError("synthetic writer crash")
        return atomic(path, raw, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(history_module, "atomic", interrupted)
        with pytest.raises(RuntimeError, match="synthetic writer crash"):
            history.write("consumer.md", source("b.md"), consumer["revision"], "human", "proposed change")
    with history.store.connect() as db:
        assert not db.execute("SELECT 1 FROM source_bindings WHERE source_doc=? AND target_doc=?", (consumer["id"], b["id"])).fetchone()
        pending = db.execute("SELECT id FROM changes WHERE status='prepared'").fetchone()[0]
        assert source_bindings.change_plan(db, pending, "after")["confirmed"] is False
    current = reopen(history.store)
    try:
        WikiHistory(current).recover()
        assert dependency(current)["doc"] == (a["id"] if window == "prepared" else b["id"])
        with current.connect() as db:
            status = db.execute("SELECT status FROM changes WHERE id=?", (pending,)).fetchone()[0]
            assert status == ("interrupted" if window == "prepared" else "applied")
            assert source_bindings.change_plan(db, pending, "after")["confirmed"] == (window == "replaced")
    finally:
        current.close()


def test_duplicate_reordered_occurrences_preserve_immutable_evidence(history):
    history.write("a.md", b"# A\nEvidence.\n", None, "human", "create")
    original = (b"---\nsources:\n  - resource: a.md\n    id: first\n    location: L1\n"
                b"  - resource: ./a.md\n    id: second\n    location: L2\n---\n# Consumer\n")
    history.write("consumer.md", original, None, "human", "create")
    consumer = history.store.read("consumer.md")
    before = head(history.store, consumer["id"])
    changed = original.replace(b"id: first\n    location: L1", b"id: second\n    location: L3").replace(
        b"id: second\n    location: L2", b"id: first\n    location: L4")
    history.write("consumer.md", changed, consumer["revision"], "human", "reorder references")
    after = head(history.store, consumer["id"])
    assert [item["label"] for item in before["entries"]] == ["first", "second"]
    assert [item["label"] for item in after["entries"]] == ["second", "first"]
    assert {item["occurrence_id"] for item in before["entries"]}.isdisjoint(item["occurrence_id"] for item in after["entries"])
    assert {item["binding_id"] for item in after["entries"]} <= {item["binding_id"] for item in before["entries"]}
    assert [item["target_doc"] for item in after["entries"]] == [item["target_doc"] for item in before["entries"]]
    with history.store.connect() as db:
        assert source_bindings.observation(db, before["id"]) == before
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE source_binding_observations SET occurrences='[]' WHERE id=?", (before["id"],))


def test_unresolved_source_retains_its_original_parent_when_source_moves(history):
    history.write("Library/consumer.md", source("evidence/future.md"), None, "human", "create")
    history.store.path("Other").mkdir()
    history.store.path("Library/consumer.md").rename(history.store.path("Other/consumer.md"))
    history.store.refresh()
    history.write("Other/evidence/future.md", b"# B\nWrong parent.\n", None, "human", "create")
    assert dependency(history.store, "Other/consumer.md")["doc"] is None
    history.write("Library/evidence/future.md", b"# A\nOriginal parent.\n", None, "human", "create")
    assert dependency(history.store, "Other/consumer.md")["doc"] == history.store.read("Library/evidence/future.md")["id"]


def test_unsupported_source_format_is_retained_without_promoting_derived_edges(history):
    a, consumer, raw, _ = setup_replacement(history)
    extra = raw.replace(b"---\n# Consumer", b"  - resource: a.md\n    id: missing\n---\n# Consumer")
    history.write("consumer.md", extra, consumer["revision"], "human", "add duplicate")
    store = history.store
    store.close()
    with sqlite3.connect(store.db_path) as db:
        db.execute("PRAGMA recursive_triggers=ON")
        db.execute("DELETE FROM wiki_edges WHERE source_doc=? AND ordinal=1", (consumer["id"],))
        db.execute("PRAGMA user_version=14")
    retained = store.db_path.read_bytes()
    bodies = {p.relative_to(store.root): p.read_bytes() for p in store.root.rglob("*.md")}
    for _ in range(2):
        with pytest.raises(WikiError, match="retained") as refused:
            WikiStore(store.root, store.state, store.vault_id)
        assert refused.value.status == 503
        assert store.db_path.read_bytes() == retained
        assert {p.relative_to(store.root): p.read_bytes() for p in store.root.rglob("*.md")} == bodies


@pytest.mark.parametrize("missing", [*source_bindings.TABLES, "operation_receipts", "wiki_protocols"])
def test_publication_rejects_missing_source_authority_without_recreating_it(history, missing):
    from server.storage_verification import verify_wiki

    setup_replacement(history)
    history.store.close()
    with sqlite3.connect(history.store.db_path) as db:
        db.execute("DROP TABLE " + missing)
        db.execute("DROP TABLE wiki_edges")
        before = list(db.iterdump())
    retained = history.store.db_path.read_bytes()
    with sqlite3.connect(history.store.db_path.as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        with pytest.raises(RuntimeError, match='current durable structure'):
            verify_wiki(db, {'root': str(history.store.root), 'vault_id': history.store.vault_id})
    assert history.store.db_path.read_bytes() == retained
    with sqlite3.connect(history.store.db_path) as db:
        assert list(db.iterdump()) == before
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='wiki_edges'").fetchone() is None


def pending_trash_restore(history, tmp_path, missing_source_plan=False):
    journal = history.state / "external-change.json"
    with history.locked():
        before = history.capture_external(["consumer.md"])
        archive, deletion = journal_delete(history, before, tmp_path / "trash")
        history.finish_external(deletion)
        history.recover()
        assert not journal.exists()
        with history.store.connect() as db:
            if missing_source_plan:
                db.execute("UPDATE app_trash SET source_plan=NULL")
            restored = dict(db.execute("SELECT * FROM app_trash WHERE trash_id=?", (archive.name,)).fetchone())
        history_module.atomic(journal, json.dumps({
            "version": 2, "source_binding_protocol": 1, "id": uuid.uuid4().hex, "before": {},
            "paths": ["consumer.md"], "actor": "human", "reason": "trash/restore",
            "restored": restored, "trash_id": archive.name,
        }).encode())
        (archive / "file").rename(history.store.path("consumer.md"))
    return journal


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("raw", [
    b"---\r\n---\r\nsources: [{resource: a.md}]\r\n---\r\n# Original", PORTABLE_PROSE,
])
def test_cold_recovery_of_v12_trash_keeps_empty_header_and_does_not_rebind_prose(
    history, tmp_path, v12_header, committed, raw,
):
    history.write("a.md", b"# Evidence", None, "human", "Target")
    history.write("consumer.md", raw, None, "human", "Original")
    doc = history.store.read("consumer.md")["id"]
    journal = pending_trash_restore(history, tmp_path)
    saved = json.loads(json.loads(journal.read_text())["restored"]["source_plan"])
    assert saved["source_doc"] == doc and len(saved["entries"]) == (0 if raw == PORTABLE_PROSE else 1)
    if committed:
        sync = history.store.synchronize

        def crash_after_index(*args, **kwargs):
            sync(*args, **kwargs)
            if kwargs.get("source_plans"):
                raise RuntimeError("interrupted before trash identity reattachment")

        v12_header.setattr(history.store, "synchronize", crash_after_index)
        with pytest.raises(RuntimeError, match="before trash identity"):
            history.recover()
        context = json.loads(journal.read_text())["source_policies"]["consumer.md"]["context"]
        with history.store.connect() as db:
            provisional = db.execute("SELECT id FROM document_identities WHERE path='consumer.md'").fetchone()[0]
            prior = source_bindings.current(db, provisional)
            assert provisional != doc and prior["context"] == context
    v12_header.undo()
    store = reopen(history.store)
    try:
        assert not journal.exists()
        WikiHistory(store).recover()
        assert store.path("consumer.md").read_bytes() == raw
        assert store.read("consumer.md")["id"] == doc
        if raw == PORTABLE_PROSE:
            assert dependency(store)["status"] == "unknown"
        else:
            assert head(store, doc)["entries"] == []
        with store.connect() as db:
            assert source_bindings.observation(db, saved["id"]) == saved
            if committed:
                assert source_bindings.observation(db, prior["id"]) == prior
            assert db.execute("SELECT count(*) FROM changes WHERE reason='trash/restore'").fetchone()[0] == 1
    finally:
        store.close()


@pytest.mark.parametrize("missing_source_plan", [False, True])
def test_trash_restore_preserves_exact_captured_source_or_durable_unknown(history, tmp_path, missing_source_plan):
    a, consumer, raw, _ = setup_replacement(history)
    journal = pending_trash_restore(history, tmp_path, missing_source_plan)
    history.recover()
    assert not journal.exists()
    assert history.store.path("consumer.md").read_bytes() == raw
    assert history.store.read("consumer.md")["id"] == consumer["id"]
    restored_ref = dependency(history.store)
    assert restored_ref["doc"] == (None if missing_source_plan else a["id"])
    assert restored_ref["status"] == ("unknown" if missing_source_plan else "indexed")


def test_external_restore_without_source_plan_persists_selected_policy_before_first_index_and_replays(history, monkeypatch):
    _, consumer, raw, _ = setup_replacement(history)
    journal = history.state / "external-change.json"
    with history.locked():
        entry = {
            "version": 2, "source_binding_protocol": 1, "id": uuid.uuid4().hex,
            "before": history.capture_external(["consumer.md"]),
            "paths": ["consumer.md"], "actor": "human", "reason": "trash/restore",
            "restored": {"path": "consumer.md", "document_id": consumer["id"], "source_plan": None},
            "trash_id": "without-source-plan",
        }
        history_module.atomic(journal, json.dumps(entry).encode())
    policy = {"mode": "selected", "prior": None, "context": entry["id"] + ":external:consumer.md"}
    synchronize = history.store.synchronize
    indexed = []

    def index_with_durable_policy(*args, **kwargs):
        if kwargs.get("source_plans") is not None:
            assert json.loads(journal.read_text())["source_policies"] == {"consumer.md": policy}
            assert kwargs["source_plans"] == {"consumer.md": policy}
            indexed.append(True)
        return synchronize(*args, **kwargs)

    def interrupted(*args, **kwargs):
        assert indexed == [True]
        raise RuntimeError("crash after first external index")

    with monkeypatch.context() as patch:
        patch.setattr(history.store, "synchronize", index_with_durable_policy)
        patch.setattr(history, "record", interrupted)
        with pytest.raises(RuntimeError, match="crash after first external index"):
            history.recover()
    assert json.loads(journal.read_text())["source_policies"] == {"consumer.md": policy}
    first_indexed = head(history.store, consumer["id"])
    assert first_indexed["entries"][0]["policy"] == "unknown"
    current = reopen(history.store)
    try:
        WikiHistory(current).recover()
        assert current.path("consumer.md").read_bytes() == raw
        assert dependency(current)["doc"] is None
        assert dependency(current)["status"] == "unknown"
        change_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{entry['id']}:consumer.md").hex
        with current.connect() as db:
            assert source_bindings.observation(db, first_indexed["id"]) == first_indexed
            replayed = source_bindings.change_plan(db, change_id, "after")
            assert replayed == source_bindings.current(db, consumer["id"])
            assert replayed["entries"][0]["policy"] == "unknown"
        assert not journal.exists()
    finally:
        current.close()


def test_prepared_after_without_exact_source_plan_stays_unknown(history):
    _, consumer, raw, _ = setup_replacement(history)
    proposed = raw + b"An applied pre-upgrade edit.\n"
    with history.locked():
        receipt = history.record("consumer.md", raw, proposed, "human", "legacy preparation", "prepared")
        history.store.path("consumer.md").write_bytes(proposed)
    history.store.close()
    with sqlite3.connect(history.store.db_path) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        # A missing exact source plan remains a current recovery obligation.
        db.execute("DELETE FROM change_source_bindings WHERE change_id=?", (receipt["id"],))
        assert db.execute("SELECT 1 FROM change_source_bindings WHERE change_id=?", (receipt["id"],)).fetchone() is None
    current = WikiStore(history.store.root, history.store.state, history.store.vault_id, health=history.store.health)
    try:
        WikiHistory(current).recover()
        assert dependency(current)["doc"] is None
        assert dependency(current)["status"] == "unknown"
        with current.connect() as db:
            assert db.execute("SELECT status FROM changes WHERE id=?", (receipt["id"],)).fetchone()[0] == "applied"
        assert current.path("consumer.md").read_bytes() == proposed
    finally:
        current.close()


@pytest.mark.parametrize("retry", ["uninterrupted", "read", "reopen"])
def test_legacy_html_recovery_waits_for_declarations_before_sealing_unknown(history, monkeypatch, retry):
    store = history.store
    path = "consumer.html"
    history.write("a.md", b"# Today's target", None, "human", "create")
    before = b"<p>No sources</p>"
    history.write(path, before, None, "human", "create")
    doc = store.read(path)["id"]
    proposed = source() + b'<p id="live">Body</p>'
    with history.locked():
        receipt = history.record(path, before, proposed, "human", "legacy preparation", "prepared")
        store.path(path).write_bytes(proposed)
    store.close()
    with sqlite3.connect(store.db_path) as db:
        db.execute("DELETE FROM change_source_bindings WHERE change_id=?", (receipt["id"],))

    def fail_parse(text):
        raise MemoryError("interrupted anchor extraction")

    current = store
    try:
        with monkeypatch.context() as fault:
            if retry != "uninterrupted":
                fault.setattr(format, "html_anchors", fail_parse)
            current = WikiStore(store.root, store.state, store.vault_id, health=store.health)
            if retry != "uninterrupted":
                assert current.read(path)["quality"] == "error"
                with current.connect() as db:
                    pending = db.execute("SELECT pending_plan FROM source_binding_head WHERE source_doc=?", (doc,)).fetchone()[0]
                    assert pending and json.loads(pending)["unknown_current"]
        if retry == "reopen":
            current = reopen(current)
        ref = dependency(current, path)
        assert ref["doc"] is None and ref["status"] == "unknown"
        with current.connect() as db:
            assert db.execute("SELECT pending_plan FROM source_binding_head WHERE source_doc=?", (doc,)).fetchone()[0] is None
            assert not db.execute("SELECT 1 FROM source_bindings WHERE source_doc=? AND policy='bound'", (doc,)).fetchone()
    finally:
        current.close()


@pytest.mark.parametrize("failed_table", ["source_binding_observations", "source_binding_head"])
def test_source_record_failure_rolls_back_new_facts_and_keeps_original_proof(history, failed_table, tmp_path):
    original, _consumer, _raw, _receipt = setup_replacement(history)
    store = history.store
    store.close()
    with sqlite3.connect(store.db_path) as db:
        before = list(db.iterdump())
    bodies = {path.relative_to(store.root): path.read_bytes() for path in store.root.rglob("*.md")}
    marker = tmp_path / "admitted-after-migration-failure"
    program = """
import sqlite3,sys
from pathlib import Path
from urllib.parse import unquote,urlsplit
from server.wiki.history import WikiHistory
from server.wiki.store import WikiStore
root,state,vault_id,failed_table,marker=sys.argv[1:]
marker=Path(marker)
store=WikiStore(Path(root),Path(state),vault_id)
target=store.db_path.resolve()
connect=sqlite3.connect
def authorize(action,table,*args):
    if action==sqlite3.SQLITE_INSERT and table==failed_table:
        marker.with_suffix('.fault-started').touch()
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK
def denied(*args,**kwargs):
    db=connect(*args,**kwargs)
    raw=str(args[0]);location=unquote(urlsplit(raw).path) if raw.startswith('file:') else raw
    if location!=':memory:' and Path(location).resolve()==target and 'mode=ro' not in raw:
        db.set_authorizer(authorize)
    return db
sqlite3.connect=denied
try:
    history=WikiHistory(store)
    raw=store.path('consumer.md').read_bytes()
    history.record('consumer.md',raw,raw,'human','uncommitted source record','applied')
except Exception: pass
marker.touch()
"""
    failed = subprocess.run(
        [sys.executable, "-c", program, str(store.root), str(store.state), store.vault_id, failed_table, str(marker)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert marker.with_suffix(".fault-started").is_file(), failed.stderr
    assert failed.returncode == 70, failed.stderr
    assert not marker.exists()
    with sqlite3.connect(store.db_path) as db:
        assert list(db.iterdump()) == before
    restarted = subprocess.run(
        [sys.executable, "-c", """
import json,sys
from pathlib import Path
from server.wiki.store import WikiStore
root,state,vault_id,original_id=sys.argv[1:]
observations=[]
for attempt in range(2):
    store=WikiStore(Path(root),Path(state),vault_id)
    store.refresh()
    assert store.read('consumer.md')['metadata']['source_refs'][0]['doc']==original_id
    assert store.read('a.md')['id']!=original_id
    with store.connect() as db:
        observations.append([tuple(row) for row in db.execute('SELECT source_doc,observation_id FROM source_binding_head ORDER BY source_doc')])
    store.close()
assert observations[0]==observations[1]
print(json.dumps({'observations':observations}))
""", str(store.root), str(store.state), store.vault_id, original["id"]],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert restarted.returncode == 0, restarted.stderr
    assert {path.relative_to(store.root): path.read_bytes() for path in store.root.rglob("*.md")} == bodies


def test_external_git_oversized_html_keeps_history_and_sources_without_building_anchor_tree(history, monkeypatch):
    from server.wiki import store as store_module

    store = history.store
    monkeypatch.setattr(store_module, "MAX_DOCUMENT_BYTES", 512)
    history.write("a.md", b"# Evidence", None, "human", "create")
    before = source() + b'<p id="original">Original</p>'
    history.write("consumer.html", before, None, "human", "create")
    target = store.read("a.md")
    assert dependency(store, "consumer.html")["doc"] == target["id"]
    journal = history.state / "external-change.json"
    after = before + b'<p id="large">' + b"x" * 512 + b"</p>"
    with history.locked():
        entry = {"version": 3, "phase": "dispatched", "source_binding_protocol": 1, "id": uuid.uuid4().hex,
                 "before": history.capture_external(), "paths": None,
                 "actor": "app:sapphire", "reason": "git"}
        history_module.atomic(journal, json.dumps(entry).encode())
        store.path("consumer.html").write_bytes(after)

    parsed = []
    anchors = format.html_anchors

    def observe_parse(text):
        parsed.append(len(text))
        return anchors(text)

    monkeypatch.setattr(format, "html_anchors", observe_parse)
    history.recover()
    assert not journal.exists() and store.path("consumer.html").read_bytes() == after
    change, = [item for item in history.history("consumer.html")["items"] if item["reason"] == "git"]
    assert history.read_blob(change["before_hash"]) == before
    assert history.read_blob(change["after_hash"]) == after
    with store.connect() as db:
        for side in ("before", "after"):
            plan = source_bindings.change_plan(db, change["id"], side)
            assert plan["entries"][0]["target_doc"] == target["id"]
    assert store.index_state()["index_error_count"] == 1
    assert not parsed


def test_external_git_bad_encoding_is_settled_once_and_preserves_previous_source(history):
    target, consumer, original, _ = setup_replacement(history)
    journal = history.state / "external-change.json"
    with history.locked():
        entry = {"version": 3, "phase": "dispatched", "source_binding_protocol": 1, "id": uuid.uuid4().hex,
                 "before": history.capture_external(), "paths": None,
                 "actor": "app:sapphire", "reason": "git"}
        history_module.atomic(journal, json.dumps(entry).encode())
        history.store.path("consumer.md").write_bytes(b"\xff")

    store = reopen(history.store)
    try:
        assert not journal.exists()
        assert store.read(target["id"])["path"] == "moved.md"
        failed = store.read(consumer["id"])
        assert failed["quality"] == "error" and failed["index_error_count"] == 1
        assert store.path("consumer.md").read_bytes() == b"\xff"
        assert not failed["metadata"]["source_refs"]
        store = reopen(store)
        recovered = WikiHistory(store)
        recovered.recover()
        assert store.read(consumer["id"])["index_epoch"] == failed["index_epoch"]
        changes = recovered.history("consumer.md")["items"]
        change, = [item for item in changes if item["reason"] == "git"]
        assert change["status"] == "applied"
        assert recovered.read_blob(change["after_hash"]) == b"\xff"
        assert recovered.read_blob(change["before_hash"]) == original
        recovered.restore(change["id"], failed["revision"], "before", "human")
        assert dependency(store)["doc"] == target["id"]
        assert store.index_state()["index_error_count"] == 0
    finally:
        store.close()


def test_vault_wide_external_move_preserves_proof_for_an_unchanged_related_note(history):
    a, consumer, raw, _ = setup_replacement(history)
    history.write("unrelated.md", b"# Unrelated\nOther evidence.\n", None, "human", "create")
    saved = head(history.store, consumer["id"])
    journal = history.state / "external-change.json"
    with history.locked():
        before = history.capture_external()
        history_module.atomic(journal, json.dumps({
            "version": 3, "phase": "dispatched", "source_binding_protocol": 1, "id": uuid.uuid4().hex,
            "before": before, "paths": None, "actor": "app:sapphire", "reason": "rename",
        }).encode())
        history.store.path("unrelated.md").rename(history.store.path("renamed.md"))
    history.recover()
    assert not journal.exists()
    assert history.store.path("consumer.md").read_bytes() == raw
    assert dependency(history.store)["doc"] == a["id"]
    assert head(history.store, consumer["id"]) == saved


def test_external_restore_uses_selected_observation_even_when_live_bytes_are_identical(history):
    _, consumer, raw, original = setup_replacement(history)
    snapshot = uuid.uuid4().hex
    folder = history.state / "snapshots"
    folder.mkdir(exist_ok=True)
    (folder / (snapshot + ".json")).write_text(json.dumps({
        "id": snapshot, "files": {"consumer.md": history.blob(raw)},
    }))
    history.restore_snapshot(snapshot, ["consumer.md"], {"consumer.md": consumer["revision"]})
    selected = head(history.store, consumer["id"])
    assert selected["entries"][0]["policy"] == "unknown"
    history.restore(original["change_id"], consumer["revision"], "after", "human")
    proved = head(history.store, consumer["id"])
    assert proved["entries"][0]["policy"] == "bound"
    before = history.capture_external(["consumer.md"])
    journal = history.state / "external-change.json"
    history_module.atomic(journal, json.dumps({
        "version": 2, "source_binding_protocol": 1, "id": uuid.uuid4().hex, "before": before,
        "paths": ["consumer.md"], "actor": "human", "reason": "trash/restore",
        "restored": {"path": "consumer.md", "document_id": consumer["id"],
                     "source_plan": json.dumps(selected)}, "trash_id": "same-bytes",
    }).encode())
    history.recover()
    assert not journal.exists()
    assert history.store.path("consumer.md").read_bytes() == raw
    assert dependency(history.store)["status"] == "unknown"
    restored = head(history.store, consumer["id"])
    assert restored["revision"] == proved["revision"] == selected["revision"]
    assert restored["id"] not in {proved["id"], selected["id"]}
    with history.store.connect() as db:
        receipt = db.execute("SELECT id FROM changes WHERE reason='trash/restore'").fetchone()
        assert receipt is not None
        before_plan = source_bindings.change_plan(db, receipt[0], "before")
        after_plan = source_bindings.change_plan(db, receipt[0], "after")
        assert before_plan["entries"][0]["target_doc"] is not None
        assert after_plan["entries"][0]["policy"] == "unknown"
