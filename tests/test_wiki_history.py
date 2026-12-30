"""Targeted app text journaling and bounded recovery, including crash windows."""

import asyncio
import contextlib
import errno
import fcntl
import json
import os
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from server.wiki import origins, source_bindings
from server.wiki.app_bridge import begin
from server.wiki.history import WikiHistory, atomic
from server.wiki.store import WikiError, WikiStore, revision
from tests.wiki_app import sapphire as sapphire


@pytest.fixture
def history(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    return WikiHistory(WikiStore(root, tmp_path / "state", str(uuid.uuid4()), create=True))


@pytest.mark.parametrize("reader", ["document", "revision", "history", "regular"])
@pytest.mark.parametrize("swap", ["parent", "leaf", "fifo"])
def test_opened_wiki_file_must_match_the_checked_path(tmp_path, monkeypatch, reader, swap):
    from server.wiki.history import _history_bytes
    from server.wiki.store import (
        file_revision,
        read_document_bytes,
        read_regular_document,
    )

    directory = tmp_path / "vault"
    directory.mkdir()
    target = directory / "note.md"
    target.write_bytes(b"original")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / target.name).write_bytes(b"foreign")
    read = {"document": read_document_bytes, "revision": file_revision, "history": _history_bytes,
            "regular": lambda path: read_regular_document(path, label=path.name)[0]}[reader]
    assert read(target) == (revision(b"original") if reader == "revision" else b"original")
    assert target.is_file()
    target.unlink()
    if swap == "parent":
        directory.rmdir()
        directory.symlink_to(outside, target_is_directory=True)
    elif swap == "leaf":
        target.symlink_to(outside / target.name)
    else:
        os.mkfifo(target)
        original = os.open

        def guarded_open(path, flags, *args, **kwargs):
            assert flags & os.O_NONBLOCK
            return original(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", guarded_open)
        monkeypatch.setattr(Path, "open", lambda *_: pytest.fail("Blocking open on FIFO"))
    with pytest.raises(WikiError):
        read(target)


async def test_application_binding_waits_off_loop_and_rejects_redirected_trash(sapphire, monkeypatch):
    from server.wiki import app_bridge

    row, history = sapphire
    root = history.store.root
    data = root.parent.parent.parent
    (data / "trash").symlink_to(root, target_is_directory=True)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    original = app_bridge.registry.config
    loop_thread = threading.get_ident()

    def slow(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(app_bridge.registry, "config", slow)
    request = asyncio.create_task(begin(row, "POST", "delete", {"vault": "obv"}, b'{"path":"note.md"}'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert app_bridge.registry.drain_blockers()
    finally:
        release.set()
    with pytest.raises(WikiError, match="trash"):
        await request
    assert not (history.state / "external-change.json").exists()
    assert (root / "note.md").read_bytes() == b"original"


def test_legacy_same_byte_preparation_cannot_prove_commit(history):
    raw = b"# Article\n\nOriginal evidence.\n"
    saved = history.write("note.md", raw, None, "human", "Create")
    pending = history.record("note.md", raw, raw, "human", "Legacy preparation", "prepared")

    for _ in range(2):
        history.recover()
        assert history.history("note.md")["items"][0]["status"] == "interrupted"
        assert history.store.read("note.md")["revision"] == saved["revision"]
        assert history.history("note.md")["items"][0]["id"] == pending["id"]


def test_restore_does_not_publish_an_edited_postimage(history, monkeypatch):
    saved = history.write("note.md", b"Original", None, "human", "Create")
    original = history.store.read("note.md")["id"]
    history.write("note.md", None, saved["revision"], "human", "Delete")
    replace = os.replace

    def edit_immediately(source, destination):
        replace(source, destination)
        if isinstance(destination, Path) and destination.name == "note.md":
            destination.write_bytes(b"Modified")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", edit_immediately)
        with pytest.raises(WikiError, match="awaits verification") as error:
            history.restore(saved["change_id"], None, "after", "human")
    history.recover()
    live = history.store.read("note.md")
    assert live["id"] != original and live["content"] == "Modified"
    pending = history.history("note.md")["items"][0]
    assert pending["id"] == error.value.response["change_id"] and pending["status"] == "prepared"


def test_history_restore_refused_before_replace_leaves_no_identity_binding(history, monkeypatch):
    from server.wiki import history as journal

    raw = b"# Article\n\nOriginal evidence.\n"
    saved = history.write("note.md", raw, None, "human", "Create")
    original = history.store.read("note.md")["id"]
    history.write("note.md", None, saved["revision"], "human", "Delete")
    path = history.store.path("note.md")
    replace = journal.os.replace

    def refuse(source, destination):
        if isinstance(destination, Path) and destination.name == path.name and destination.parent.samefile(path.parent):
            raise WikiError("Replacement refused", 409)
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(journal.os, "replace", refuse)
        with pytest.raises(WikiError, match="Replacement refused"):
            history.restore(saved["change_id"], None, "after", "human")
    path.write_bytes(raw)  # Even matching bytes cannot inherit the old identity.
    history.recover()
    assert history.store.read("note.md")["id"] != original
    assert history.history("note.md")["items"][0]["status"] != "applied"


@pytest.mark.parametrize("window", ["prepared", "before_receipt", "before_receipt_after_external_delete"])
def test_recovery_with_an_old_unconfirmed_restore_does_not_adopt_matching_bytes(history, window):
    raw = b"# Article\n\nOriginal evidence.\n"
    saved = history.write("note.md", raw, None, "human", "Create")
    original = history.store.read("note.md")["id"]
    if window == "before_receipt_after_external_delete":
        history.store.path("note.md").unlink()
        history.store.refresh()
    else:
        history.write("note.md", None, saved["revision"], "human", "Delete")
    with history.store.connect() as db:
        db.execute("UPDATE document_identities SET path='note.md',file_key='' WHERE id=?", (original,))
    if window == "prepared":
        pending = history.record("note.md", None, raw, "human",
                                 f"Restore {saved['change_id']} after as a new revision", "prepared")

    history.store.path("note.md").write_bytes(raw)
    root, state, vault_id = history.store.root, history.state, history.store.vault_id
    history.store.close()
    history = WikiHistory(WikiStore(root, state, vault_id))
    for _ in range(2):
        history.recover()
    assert history.store.read("note.md")["id"] != original
    with pytest.raises(WikiError, match="Document not found"):
        history.store.read(original)
    if window == "prepared":
        with pytest.raises(WikiError, match="awaits verification") as error:
            history.restore(saved["change_id"], saved["revision"], "after", "human")
        assert error.value.response["change_id"] == pending["id"]
    else:
        assert len(history.history("note.md")["items"]) == (1 if window.endswith("external_delete") else 2)


def test_legacy_unindexed_creation_does_not_renew_an_ended_binding(history, monkeypatch):
    path, raw = "note.md", b"Created document"

    def interrupt(*args, **kwargs):
        raise RuntimeError("Interrupted before indexing")

    with monkeypatch.context() as fault:
        fault.setattr(history, "index_applied", interrupt)
        with pytest.raises(RuntimeError, match="before indexing"):
            history.write(path, raw, None, "human", "Create")
    applied = history.history(path)["items"][0]
    with history.store.connect() as db:
        old_id = db.execute("SELECT doc_id FROM operation_receipts WHERE change_id=?", (applied["id"],)).fetchone()[0]
        # Older writers had no physical key before their first index.
        db.execute("UPDATE document_identities SET file_key='' WHERE id=?", (old_id,))
    history.store.path(path).unlink()
    history.store.refresh()
    with history.store.connect() as db:
        assert db.execute("SELECT path FROM document_identities WHERE id=?", (old_id,)).fetchone()[0] is None
        # The older restore stopped after reattaching the ID and before issuing a receipt.
        db.execute("UPDATE document_identities SET path=?,file_key='' WHERE id=?", (path, old_id))
    history.store.path(path).write_bytes(raw)
    root, state, vault_id = history.store.root, history.state, history.store.vault_id
    history.store.close()
    history = WikiHistory(WikiStore(root, state, vault_id))
    assert history.store.read(path)["id"] != old_id
    assert history.history(path)["items"][0]["id"] == applied["id"]


@pytest.mark.parametrize("legacy_placeholder", [False, True])
def test_creation_confirmation_refusal_does_not_let_index_prove_the_effect(history, monkeypatch, legacy_placeholder):
    path, raw = "note.md", b"Created document"
    target = history.store.path(path)
    confirm = history.confirm_creation

    def replace_before_confirmation(row, path, installed):
        atomic(target, raw)
        return confirm(row, path, installed)

    with monkeypatch.context() as fault:
        fault.setattr(history, "confirm_creation", replace_before_confirmation)
        with pytest.raises(WikiError, match="created file changed") as rejected:
            history.write(path, raw, None, "human", "Create")
    change = rejected.value.response["change_id"]
    with history.store.connect() as db:
        receipt = db.execute("SELECT id,doc_id FROM operation_receipts WHERE change_id=?", (change,)).fetchone()
        if legacy_placeholder:
            db.execute("UPDATE document_identities SET path=?,file_key='' WHERE id=?", (path, receipt["doc_id"]))
    successor = history.store.read(path)
    assert successor["id"] != receipt["doc_id"] and successor["content"] == raw.decode()
    history.recover()
    assert history.store.read(path)["id"] == successor["id"]
    latest = history.history(path)["items"][0]
    assert latest["status"] == "interrupted" and latest["id"] == change
    with history.store.connect() as db:
        retained = db.execute("SELECT id,details FROM operation_receipts WHERE change_id=?", (change,)).fetchone()
        assert retained["id"] == receipt["id"] and json.loads(retained["details"])["creation_effect"] is None


def test_unproven_creation_receipt_does_not_adopt_a_same_byte_file(history):
    path, raw = "note.md", b"Original proposal"
    prepared = history.record(path, None, raw, "human", "Older creation", "prepared")
    with history.store.connect() as db:
        previous_id = db.execute("SELECT doc_id FROM operation_receipts WHERE change_id=?", (prepared["id"],)).fetchone()[0]
    history.store.path(path).write_bytes(raw)
    history.recover()
    assert history.store.read(path)["id"] != previous_id
    latest = history.history(path)["items"][0]
    assert latest["status"] == "interrupted" and latest["id"] == prepared["id"]


@pytest.mark.parametrize("phase", ["prepared", "applied"])
def test_ordinary_creation_can_finish_its_receipt_after_reopen(history, monkeypatch, phase):
    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as fault:
        fault.setattr(history, "status" if phase == "prepared" else "index_applied", interrupt)
        with pytest.raises(Interrupted):
            history.write("note.md", b"Created document", None, "human", "Create")
    pending = history.history("note.md")["items"][0]
    assert pending["status"] == phase
    with history.store.connect() as db:
        original = db.execute("SELECT doc_id FROM operation_receipts WHERE change_id=?", (pending["id"],)).fetchone()[0]
    root, state, vault_id = history.store.root, history.state, history.store.vault_id
    history.store.close()
    history = WikiHistory(WikiStore(root, state, vault_id))
    assert history.store.read("note.md")["id"] == original
    latest = history.history("note.md")["items"][0]
    assert latest["status"] == "applied" and latest["id"] == pending["id"]


@pytest.mark.parametrize("phase", ["confirmed_creation", "unconfirmed_creation", "existing_save"])
def test_save_with_a_legacy_restore_reason_recovers_as_a_save(history, monkeypatch, phase):
    from server.wiki import history_restore, protocols

    path, raw = "note.md", b"Earlier content"
    expected = None
    if phase == "existing_save":
        history.store.path(path).write_bytes(b"Preexisting document")
        initial = history.store.read(path)["revision"]
        original = history.write(path, raw, initial, "human", "Edit")
        expected = history.write(path, b"Newer content", original["revision"], "human", "Edit")["revision"]
        with history.store.connect() as db:
            protocols.require(db, "registration_config", 1)
    else:
        original = history.write(path, raw, None, "human", "Create")
        history.write(path, None, original["revision"], "human", "Delete")
    reason = history_restore.selection_reason(original["change_id"], "after")

    def interrupt(*args, **kwargs):
        raise RuntimeError("Interrupted before settlement")

    with monkeypatch.context() as fault:
        fault.setattr(history, "confirm_creation" if phase == "unconfirmed_creation" else "status", interrupt)
        with pytest.raises(RuntimeError, match="before settlement"):
            history.write(path, raw, expected, "human", reason)
    change = history.history(path)["items"][0]
    assert change["status"] == "prepared"
    with history.store.connect() as db:
        receipt = db.execute("SELECT id,doc_id,operation,details FROM operation_receipts WHERE change_id=?",
                             (change["id"],)).fetchone()
        assert receipt["operation"] == "save"
    root, state, vault_id = history.store.root, history.state, history.store.vault_id
    history.store.close()
    history = WikiHistory(WikiStore(root, state, vault_id))
    observed = history.store.read(path)
    if phase == "unconfirmed_creation":
        assert observed["id"] != receipt["doc_id"]
        status = "interrupted"
    else:
        assert observed["id"] == receipt["doc_id"]
        status = "applied"
    assert observed["content"] == raw.decode()
    latest = history.history(path)["items"][0]
    assert latest["status"] == status and latest["id"] == change["id"]
    with history.store.connect() as db:
        retained = db.execute("SELECT id,doc_id,operation,details FROM operation_receipts WHERE change_id=?",
                              (change["id"],)).fetchone()
        assert tuple(retained) == tuple(receipt)
    history.store.close()
    assert protocols.registration_preflight(state, complete=True)
    next_store = WikiStore(root, state, vault_id)
    try:
        with next_store.connect() as db:
            protocols.require(db, "registration_config", 5)
        assert next_store.read(path)["id"] == observed["id"]
    finally:
        next_store.close()


@pytest.mark.parametrize("damage", ["old_reader", "invalid_effect", "wrong_binding"])
def test_creation_receipt_admission_checks_the_original_effect(history, monkeypatch, damage):
    from server.wiki import protocols

    def interrupt(*args, **kwargs):
        raise RuntimeError("Interrupted before settlement")

    with monkeypatch.context() as fault:
        fault.setattr(history, "status", interrupt)
        with pytest.raises(RuntimeError, match="before settlement"):
            history.write("note.md", b"Created bytes", None, "human", "Create")
    assert protocols.registration_preflight(history.state, complete=True)
    with history.store.connect() as db:
        if damage == "old_reader":
            db.execute("UPDATE wiki_protocols SET version=4 WHERE name='registration_config'")
        elif damage == "invalid_effect":
            db.execute("UPDATE operation_receipts SET details=json_set(details,'$.creation_effect','invalid')")
        else:
            db.execute("UPDATE operation_receipts SET path='other.md'")
    with pytest.raises(WikiError, match="incompatible"):
        protocols.registration_preflight(history.state, complete=True)
    if damage != "old_reader":
        with pytest.raises(WikiError, match="incompatible"):
            history.recover()


def test_later_index_observation_does_not_replace_creation_receipt_evidence(history, monkeypatch):
    path, raw = "note.md", b"Identical text"

    def interrupt(*args, **kwargs):
        raise RuntimeError("Interrupted before settlement")

    with monkeypatch.context() as fault:
        fault.setattr(history, "status", interrupt)
        with pytest.raises(RuntimeError, match="before settlement"):
            history.write(path, raw, None, "human", "Create")
    change = history.history(path)["items"][0]["id"]
    with history.store.connect() as db:
        saved = db.execute("SELECT details FROM operation_receipts WHERE change_id=?", (change,)).fetchone()[0]
        assert json.loads(saved)["creation_effect"]
    atomic(history.store.path(path), raw)
    assert history.store.read(path)["content"] == raw.decode()
    history.recover()
    latest = history.history(path)["items"][0]
    assert latest["id"] == change and latest["status"] == "interrupted"
    with history.store.connect() as db:
        assert db.execute("SELECT details FROM operation_receipts WHERE change_id=?", (change,)).fetchone()[0] == saved


@pytest.mark.parametrize("window", ["success", "replacement_error", "io_error", "same_process", "effect_receipt_lost", "moved", "symlink"])
def test_history_restore_only_attaches_confirmed_original_effect(history, monkeypatch, window):
    from server.wiki import history as journal

    raw = b"# Article\n\nOriginal evidence.\n"
    saved = history.write("note.md", raw, None, "human", "Create")
    original = history.store.read("note.md")["id"]
    history.write("note.md", None, saved["revision"], "human", "Delete")
    path = history.store.path("note.md")
    replace = journal.os.replace

    class Interrupted(BaseException):
        pass

    def late_error(source, destination):
        replace(source, destination)
        if isinstance(destination, Path) and destination.name == path.name and destination.parent.samefile(path.parent):
            raise RuntimeError("Effect completed before reply")

    def late_io_error(source, destination):
        replace(source, destination)
        if isinstance(destination, Path) and destination.name == path.name and destination.parent.samefile(path.parent):
            raise OSError("Lost confirmation after replacement")

    def lose_receipt(*args, **kwargs):
        raise Interrupted

    def observe_fatal_exit(code):
        raise SystemExit(code)

    with monkeypatch.context() as fault:
        if window == "replacement_error":
            fault.setattr(journal.os, "replace", late_error)
        if window == "io_error":
            fault.setattr(journal.os, "replace", late_io_error)
            fault.setattr(history.store.health, "_exit_process", observe_fatal_exit)
            with pytest.raises(SystemExit, match="70"):
                history.restore(saved["change_id"], None, "after", "human")
            assert isinstance(history.store.health.cause, OSError)
        elif window in {"effect_receipt_lost", "moved", "symlink", "same_process"}:
            if window == "effect_receipt_lost":
                fault.setattr(history, "restore_effect", lose_receipt)
            else:
                fault.setattr(history, "settle_restore", lose_receipt)
            with pytest.raises(Interrupted):
                history.restore(saved["change_id"], None, "after", "human")
        else:
            restored = history.restore(saved["change_id"], None, "after", "human")
            assert restored["receipt_id"]
    assert path.read_bytes() == raw
    if window == "same_process":
        assert history.store.read("note.md")["id"] == original
    if window in {"moved", "symlink"}:
        path.rename(path.with_name("moved.md"))
        if window == "symlink":
            path.symlink_to("moved.md")
    if window in {"io_error", "moved", "symlink"}:
        root, state, vault_id = history.store.root, history.state, history.store.vault_id
        history.store.close()
        history = WikiHistory(WikiStore(root, state, vault_id))
    for _ in range(2):
        history.recover()
    if window in {"effect_receipt_lost", "moved", "symlink"}:
        live_doc = "note.md" if window == "effect_receipt_lost" else "moved.md"
        assert history.store.read(live_doc)["id"] != original
        pending = history.history("note.md")["items"][0]
        assert pending["status"] == "prepared"
        with pytest.raises(WikiError, match="awaits verification") as error:
            history.restore(saved["change_id"], saved["revision"], "after", "human")
        assert error.value.response["change_id"] == pending["id"]
        assert error.value.response["receipt_id"]
    else:
        assert history.store.read("note.md")["id"] == original
        latest = history.history("note.md")["items"][0]
        assert latest["status"] == "applied"
        if window in {"success", "replacement_error"}:
            assert latest["id"] == restored["change_id"]


@pytest.mark.parametrize("unlinked", [False, True])
def test_history_unlink_only_blocks_replay_of_an_uncertain_effect(history, monkeypatch, unlinked):
    raw = b"# Article\n\nOriginal evidence.\n"
    saved = history.write("note.md", raw, None, "human", "Create")
    path = history.store.path("note.md")
    unlink = os.unlink

    def reject(selected, *args, **kwargs):
        if selected == path.name and kwargs.get("dir_fd") is not None:
            if unlinked:
                unlink(selected, *args, **kwargs)
            raise WikiError("Unlink refused", 409)
        return unlink(selected, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "unlink", reject)
        with pytest.raises(WikiError, match="Unlink refused"):
            history.restore(saved["change_id"], saved["revision"], "before", "human")
    history.recover()
    pending = history.history("note.md")["items"][0]
    if unlinked:
        assert not path.exists() and pending["status"] == "prepared"
        with pytest.raises(WikiError, match="awaits verification") as error:
            history.restore(saved["change_id"], None, "before", "human")
        assert error.value.response["change_id"] == pending["id"]
    else:
        assert path.read_bytes() == raw and pending["status"] == "rejected"
        restored = history.restore(saved["change_id"], saved["revision"], "before", "human")
        assert restored["receipt_id"] and not path.exists()


@pytest.mark.parametrize("operation", ["organize", "restore"])
def test_same_byte_commit_requires_the_bound_file_at_the_current_name(history, monkeypatch, operation):
    from server.wiki import history_restore
    from server.wiki.curation import WikiCuration

    path = history.store.path("note.md")
    raw = b"# Article\n\nKeep the original evidence.\n"
    saved = history.write("note.md", raw, None, "human", "Create")
    sync = history.store.synchronize
    read = history_restore.read_preimage
    samples = 0

    def replace_before_sample(*args, **kwargs):
        sync(*args, **kwargs)
        if kwargs.get("dirty") is False:
            atomic(path, raw)

    def replace_after_sample(*args):
        nonlocal samples
        result = read(*args)
        samples += 1
        if samples == 2:
            atomic(path, raw)
        return result

    with monkeypatch.context() as fault:
        if operation == "organize":
            fault.setattr(history.store, "synchronize", replace_before_sample)
            with pytest.raises(WikiError, match="changed"):
                WikiCuration(history.store).organize("note.md", saved["revision"], None, None, None, None,
                                                   "human", "Reuse existing points", reuse_existing_summary=True)
        else:
            fault.setattr(history_restore, "read_preimage", replace_after_sample)
            with pytest.raises(WikiError, match="changed"):
                history.restore(saved["change_id"], saved["revision"], "after", "human")
    assert [item["id"] for item in history.history("note.md")["items"] if item["status"] == "applied"] == [saved["change_id"]]
    assert history.store.read("note.md")["metadata"].get("author") != "Weber 整理"
    with history.store.connect() as db:
        assert db.execute("SELECT count(*) FROM operation_receipts").fetchone()[0] == 1


@pytest.mark.parametrize("window", ["transaction", "index", "external_edit", "reverted_edit"])
def test_same_byte_organize_commits_ownership_once_and_only_indexes_live_bytes(history, monkeypatch, window):
    from server.wiki.curation import WikiCuration

    raw = b"# Article\n\nKeep the original evidence.\n"
    saved = history.write("note.md", raw, None, "human", "Create")
    curation = WikiCuration(history.store)
    path = history.store.path("note.md")
    preimage = path.stat()
    status = curation.history.status
    record = curation.history.record
    origin = history.store.read("note.md")["id"]

    def after_record(*args, **kwargs):
        result = record(*args, **kwargs)
        path.write_bytes(raw + b"Human edit\n")
        if window == "reverted_edit":
            path.write_bytes(raw)
        return result

    def crash_after_status(*args, **kwargs):
        status(*args, **kwargs)
        raise RuntimeError("Interrupted")

    def crash_at_index(*args, **kwargs):
        raise RuntimeError("Interrupted")

    with monkeypatch.context() as fault:
        if window == "transaction":
            fault.setattr(curation.history, "status", crash_after_status)
        elif window == "index":
            # Link validation may index inputs. This injected fault is for the
            # mutation's final index, after its history has been committed.
            def after_status(*args, **kwargs):
                status(*args, **kwargs)
                fault.setattr(history.store, "_index", crash_at_index)

            fault.setattr(curation.history, "status", after_status)
        else:
            fault.setattr(curation.history, "record", after_record)
        expected_error = WikiError if window.endswith("edit") else RuntimeError
        with pytest.raises(expected_error):
            curation.organize("note.md", saved["revision"], None, None, None, None,
                              "human", "Reuse existing points", reuse_existing_summary=True)

    if window == "index":
        assert path.stat().st_ino == preimage.st_ino
        assert path.stat().st_ctime_ns == preimage.st_ctime_ns
    if window == "index":
        path.write_bytes(raw + b"Subsequent human edit\n")
    for _ in range(2):
        history.recover()
        current = history.store.read("note.md")
        entries = history.history("note.md")["items"]
        applied = [item for item in entries if item["reason"] == "Reuse existing points" and item["status"] == "applied"]
        assert current["id"] == origin
        assert len(applied) == (1 if window == "index" else 0)
        assert (current["metadata"].get("author") == "Weber 整理") == (window == "index")
        assert current["content"].encode() == path.read_bytes()


@pytest.mark.parametrize("reopen", [False, True])
def test_pending_history_delete_without_parent_keeps_other_documents_available(history, monkeypatch, reopen):
    from server.service_health import ServiceHealth

    def stop(code):
        raise SystemExit(code)

    path = "folder/note.md"
    saved = history.write(path, b"Original body", None, "human", "Create")
    history.write("outside.md", b"Other evidence", None, "human", "Create")
    with monkeypatch.context() as fault:
        fault.setattr(history, "settle_restore", lambda *args, **kwargs: False)
        with pytest.raises(WikiError, match="awaits verification"):
            history.restore(saved["change_id"], saved["revision"], "before", "human")
    history.store.path("folder").rename(history.store.path("renamed"))
    if reopen:
        root, state, vault_id = history.store.root, history.state, history.store.vault_id
        history.store.close()
        history = WikiHistory(WikiStore(root, state, vault_id, health=ServiceHealth(exit_process=stop)))
    else:
        monkeypatch.setattr(history.store.health, "_exit_process", stop)
    assert history.store.read("outside.md")["content"] == "Other evidence"
    assert history.history(path)["items"][0]["status"] == "prepared"


@pytest.mark.parametrize("reopen", [False, True])
def test_pending_delete_settles_after_directory_read_access_returns(history, monkeypatch, reopen):
    from server.service_health import ServiceHealth
    from server.wiki import history_restore

    path = "folder/note.md"
    saved = history.write(path, b"# Original", None, "human", "Create")
    history.write("other.md", b"# Other", None, "human", "Create")
    with monkeypatch.context() as fault:
        fault.setattr(history, "settle_restore", lambda *args, **kwargs: False)
        with pytest.raises(WikiError, match="awaits verification") as pending:
            history.restore(saved["change_id"], saved["revision"], "before", "human")
    def stop(code):
        raise SystemExit(code)

    @contextlib.contextmanager
    def denied(*args, **kwargs):
        # Isolate the recovery directory open from the separate watch owner's
        # refusal to make lifecycle claims when it cannot observe a directory.
        raise PermissionError(errno.EACCES, "Recovery directory open denied")
        yield

    with monkeypatch.context() as fault:
        fault.setattr(history_restore, "open_directories", denied)
        if reopen:
            root, state, vault_id = history.store.root, history.state, history.store.vault_id
            history.store.close()
            history = WikiHistory(WikiStore(root, state, vault_id, health=ServiceHealth(exit_process=stop)))
        else:
            fault.setattr(history.store.health, "_exit_process", stop)
        assert history.store.read("other.md")["content"] == "# Other"
        last = history.history(path)["items"][0]
        assert last["id"] == pending.value.response["change_id"] and last["status"] == "prepared"
    history.recover()
    assert history.history(path)["items"][0]["status"] == "applied"


@pytest.mark.parametrize("finish", ["synchronize", "startup", "commit_before_startup", "successor"])
def test_pending_restore_keeps_its_original_file_for_settlement(history, monkeypatch, finish):
    from server.wiki import history_restore

    path = "folder/note.md"
    saved = history.write(path, b"# Original", None, "human", "Create")
    original = history.store.read(path)["id"]
    history.write(path, None, saved["revision"], "human", "Delete")
    history.write("other.md", b"# Other", None, "human", "Create")
    with monkeypatch.context() as fault:
        fault.setattr(history, "settle_restore", lambda *args, **kwargs: False)
        with pytest.raises(WikiError, match="awaits verification") as pending:
            history.restore(saved["change_id"], None, "after", "human")
    change = pending.value.response["change_id"]

    @contextlib.contextmanager
    def denied(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Recovery directory open denied")
        yield

    with monkeypatch.context() as fault:
        fault.setattr(history_restore, "open_directories", denied)
        assert history.store.read("other.md")["content"] == "# Other"
        history.store.refresh()
        with pytest.raises(WikiError, match="awaits verification") as blocked:
            history.store.read(path)
        assert blocked.value.response["change_id"] == change
        with pytest.raises(WikiError, match="awaits verification"):
            history.write(path, b"# Edited", saved["revision"], "human", "Edit while pending")
        assert history.history(path)["items"][0]["status"] == "prepared"
    if finish == "successor":
        # An independent file with the same text may use the path.
        atomic(history.store.path(path), b"# Original")
        assert history.store.read(path)["id"] != original
        latest = history.history(path)["items"][0]
        assert latest["status"] == "prepared" and latest["id"] == change
        return
    if finish == "commit_before_startup":
        history.recover()
        assert history.history(path)["items"][0]["status"] == "applied"
    if finish != "synchronize":
        root, state, vault_id = history.store.root, history.state, history.store.vault_id
        history.store.close()
        history = WikiHistory(WikiStore(root, state, vault_id))
    listed = history.store.documents(view="full")["items"]
    assert any(item["path"] == path and item["id"] == original for item in listed)
    assert history.store.read(path)["id"] == original
    latest = history.history(path)["items"][0]
    assert latest["status"] == "applied" and latest["id"] == change


def test_pending_delete_directory_sync_failure_still_stops_the_writer(history, monkeypatch):
    path = "folder/note.md"
    saved = history.write(path, b"# Original", None, "human", "Create")
    with monkeypatch.context() as fault:
        fault.setattr(history, "settle_restore", lambda *args, **kwargs: False)
        with pytest.raises(WikiError, match="awaits verification"):
            history.restore(saved["change_id"], saved["revision"], "before", "human")
    parent = history.store.path(path).parent.stat()
    sync = os.fsync

    def fail_directory_sync(fd):
        if os.path.samestat(os.fstat(fd), parent):
            raise OSError(errno.EIO, "Directory sync failed")
        sync(fd)

    def stop(code):
        raise SystemExit(code)

    with monkeypatch.context() as fault:
        fault.setattr(os, "fsync", fail_directory_sync)
        fault.setattr(history.store.health, "_exit_process", stop)
        with pytest.raises(SystemExit, match="70"):
            history.recover()
    assert isinstance(history.store.health.cause, OSError)
    assert history.store.health.cause.errno == errno.EIO


def test_pending_delete_preserves_the_moved_successor_identity(history, monkeypatch):
    from server.wiki.curation import WikiCuration

    path = "folder/note.md"
    saved = history.write(path, b"# Original", None, "human", "Create")
    original = history.store.read(path)["id"]
    with monkeypatch.context() as fault:
        fault.setattr(history, "settle_restore", lambda *args, **kwargs: False)
        with pytest.raises(WikiError, match="awaits verification") as pending:
            history.restore(saved["change_id"], saved["revision"], "before", "human")
    root = history.store.root
    (root / "folder").rename(root / "original")
    history.store.refresh()
    successor = history.write(path, b"# Successor\n\nIndependent evidence.", None, "human", "New note")
    WikiCuration(history.store).organize(path, successor["revision"], None, None, None, None,
                                       "human", "Reuse existing points", reuse_existing_summary=True)
    successor_doc = history.store.read(path)
    assert successor_doc["id"] != original
    (root / "folder").rename(root / "moved")
    (root / "original").rename(root / "folder")
    moved = history.store.read("moved/note.md")
    assert moved["id"] == successor_doc["id"]
    assert moved["metadata"]["author"] == successor_doc["metadata"]["author"]
    latest = next(item for item in history.history(path)["items"] if item["id"] == pending.value.response["change_id"])
    assert latest["status"] == "applied"


@pytest.mark.parametrize("damage", ["different_document", "missing_selection", "other_proposal", "other_side"])
def test_restore_receipt_requires_its_original_history_selection(history, monkeypatch, damage):
    from server.wiki import protocols

    raw = b"Identical text across historical selections"
    first = history.write("first.md", raw, None, "human", "Create first")
    if damage in {"other_proposal", "other_side"}:
        selected = history.record("first.md", raw, raw, "human", "First proposal", "conflict")["id"]
        other = history.record("first.md", raw, raw, "human", "Second proposal", "conflict")["id"]
    else:
        selected = first["change_id"]
        other = history.write("second.md", raw, None, "human", "Create second")["change_id"]
    history.write("first.md", None, first["revision"], "human", "Delete first")
    with monkeypatch.context() as fault:
        fault.setattr(history, "settle_restore", lambda *args, **kwargs: False)
        with pytest.raises(WikiError, match="awaits verification"):
            history.restore(selected, None, "after", "human")
    with history.store.connect() as db:
        if damage == "other_side":
            db.execute("UPDATE operation_receipts SET details=json_set(details,'$.history_restore.side','before') WHERE operation='restore'")
        elif damage in {"different_document", "other_proposal"}:
            db.execute("UPDATE operation_receipts SET details=json_set(details,'$.history_restore.change_id',?) WHERE operation='restore'",
                       (other,))
        else:
            db.execute("UPDATE operation_receipts SET details=json_remove(details,'$.history_restore.change_id','$.history_restore.side') WHERE operation='restore'")
    with pytest.raises(WikiError, match="incompatible"):
        protocols.registration_preflight(history.state, complete=True)
    with pytest.raises(WikiError, match="incompatible"):
        history.recover()


@pytest.mark.parametrize("side", ["before", "after"])
def test_history_restore_refuses_a_substituted_parent_even_with_the_same_file(history, monkeypatch, side):
    path = "folder/note.md"
    saved = history.write(path, b"Historical bytes", None, "human", "Create")
    current = history.write(path, b"Current bytes", saved["revision"], "human", "Edit")
    root = history.store.root
    replacement = root / "replacement"
    replacement.mkdir()
    (replacement / "note.md").hardlink_to(root / path)
    record = history.record

    def swap_after_preparation(*args, **kwargs):
        prepared = record(*args, **kwargs)
        if kwargs.get("operation") == "restore":
            (root / "folder").rename(root / "moved")
            replacement.rename(root / "folder")
        return prepared

    monkeypatch.setattr(history, "record", swap_after_preparation)
    with pytest.raises(WikiError, match="changed"):
        history.restore(saved["change_id"], current["revision"], side, "human")
    assert (root / path).read_bytes() == (root / "moved/note.md").read_bytes() == b"Current bytes"
    assert history.history(path)["items"][0]["status"] == "rejected"


@pytest.mark.parametrize("side", ["before", "after"])
def test_history_restore_effect_uses_original_parent_after_its_final_check(history, monkeypatch, side):
    path = "folder/note.md"
    saved = history.write(path, b"Historical bytes", None, "human", "Create")
    current = history.write(path, b"Current bytes", saved["revision"], "human", "Edit")
    root = history.store.root
    replacement = root / "replacement"
    replacement.mkdir()
    (replacement / "note.md").hardlink_to(root / path)
    unlink, replace = os.unlink, os.replace

    def swap():
        (root / "folder").rename(root / "moved")
        replacement.rename(root / "folder")

    def unlink_after_swap(name, *, dir_fd=None):
        if name == "note.md" and dir_fd is not None:
            swap()
        unlink(name, dir_fd=dir_fd)

    def replace_after_swap(source, destination):
        if isinstance(destination, Path) and destination.name == "note.md":
            swap()
        replace(source, destination)

    with monkeypatch.context() as fault:
        if side == "before":
            fault.setattr(os, "unlink", unlink_after_swap)
        else:
            fault.setattr(os, "replace", replace_after_swap)
        with pytest.raises(WikiError, match="awaits verification"):
            history.restore(saved["change_id"], current["revision"], side, "human")
    assert (root / path).read_bytes() == b"Current bytes"
    original = root / "moved/note.md"
    if side == "before":
        assert not original.exists()
    else:
        assert original.read_bytes() == b"Historical bytes"
    history.recover()
    assert history.history(path)["items"][0]["status"] == "prepared"


def test_history_restore_can_recreate_a_missing_parent(history):
    path = "folder/nested/note.md"
    raw = b"Historical bytes"
    saved = history.write(path, raw, None, "human", "Create")
    original = history.store.read(path)["id"]
    history.write(path, None, saved["revision"], "human", "Delete")
    target = history.store.path(path)
    target.parent.rmdir()
    target.parent.parent.rmdir()

    restored = history.restore(saved["change_id"], None, "after", "human")
    history.recover()
    assert restored["receipt_id"] and target.read_bytes() == raw
    assert history.store.read(path)["id"] == original


@pytest.mark.parametrize("side", ["before", "after"])
def test_restore_samples_original_parent_and_file_together(history, monkeypatch, side):
    from server.wiki import history_restore

    path = "folder/note.md"
    saved = history.write(path, b"Historical bytes", None, "human", "Create")
    current = history.write(path, b"Current bytes", saved["revision"], "human", "Edit")
    root = history.store.root
    replacement = root / "replacement"
    replacement.mkdir()
    (replacement / "note.md").hardlink_to(root / path)
    original_read = history_restore.read_preimage

    def swap_during_sample(parent, name, relative):
        if replacement.exists():
            (root / "folder").rename(root / "moved")
            replacement.rename(root / "folder")
        return original_read(parent, name, relative)

    monkeypatch.setattr(history_restore, "read_preimage", swap_during_sample)
    with pytest.raises(WikiError, match="changed"):
        history.restore(saved["change_id"], current["revision"], side, "human")
    assert (root / path).read_bytes() == (root / "moved/note.md").read_bytes() == b"Current bytes"


def test_restore_read_denied_before_mutation_rejects_only_this_change(history, monkeypatch):
    saved = history.write("note.md", b"Original", None, "human", "Create")
    history.write("other.md", b"Available", None, "human", "Other")
    opened = os.open
    samples = 0

    def deny_final_read(name, flags, *args, **kwargs):
        nonlocal samples
        if name == "note.md" and "dir_fd" in kwargs:
            samples += 1
            if samples == 2:
                raise PermissionError(13, "Read denied")
        return opened(name, flags, *args, **kwargs)

    def stop(code):
        raise SystemExit(code)

    with monkeypatch.context() as fault:
        fault.setattr(os, "open", deny_final_read)
        fault.setattr(history.store.health, "_exit_process", stop)
        with pytest.raises(WikiError, match="changed"):
            history.restore(saved["change_id"], saved["revision"], "before", "human")
    assert history.history("note.md")["items"][0]["status"] == "rejected"
    assert history.store.read("note.md")["content"] == "Original"
    assert history.store.read("other.md")["content"] == "Available"


def test_restore_rejection_survives_staging_cleanup_denial(history, monkeypatch, caplog):
    if os.geteuid() == 0:
        pytest.skip("Needs ordinary POSIX directory permissions")
    from server.wiki import history_restore

    path = "folder/note.md"
    saved = history.write(path, b"Original", None, "human", "Create")
    current = history.write(path, b"Current", saved["revision"], "human", "Edit")
    target = history.store.path(path)
    read = history_restore.read_preimage
    samples = 0
    mode = target.parent.stat().st_mode & 0o777

    def lose_search_access(*args):
        nonlocal samples
        samples += 1
        if samples == 2:
            target.parent.chmod(0o600)
        return read(*args)

    def stop(code):
        raise SystemExit(code)

    with monkeypatch.context() as fault:
        fault.setattr(history_restore, "read_preimage", lose_search_access)
        fault.setattr(history.store.health, "_exit_process", stop)
        try:
            with pytest.raises(WikiError, match="changed"):
                history.restore(saved["change_id"], current["revision"], "after", "human")
        finally:
            target.parent.chmod(mode)
    assert "Could not remove restore staging file" in caplog.text
    assert all(file.name.startswith(".") for file in target.parent.iterdir() if file != target)
    assert history.history(path)["items"][0]["status"] == "rejected"
    assert history.store.read(path)["content"] == "Current"


def test_restore_can_replace_while_its_staged_mode_disallows_owner_reads(tmp_path):
    target = tmp_path / "note.md"
    target.write_bytes(b"Original bytes")
    target.chmod(0o040)
    observed = []
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        atomic(target, b"Recovered bytes", parent_fd=descriptor, on_replace=observed.append)
        assert observed and target.stat().st_mode & 0o777 == 0o040
    finally:
        os.close(descriptor)
        target.chmod(0o640)
    assert target.read_bytes() == b"Recovered bytes"


@pytest.mark.parametrize("reopen", [False, True])
def test_restore_preserves_read_access_when_the_replacement_changes_owner(history, monkeypatch, reopen):
    from types import SimpleNamespace

    saved = history.write("note.md", b"Original", None, "human", "Create")
    current = history.write("note.md", b"Current", saved["revision"], "human", "Edit")
    target = history.store.path("note.md")
    original = history.store.read("note.md")["id"]
    stat = Path.stat

    # Simulate the foreign owner's mode at the mode-copy boundary only.
    # The replacement, indexing and restart all use actual file permissions.
    def foreign_mode(path, **kwargs):
        observed = stat(path, **kwargs)
        if path.name == target.name and path.parent != target.parent and not kwargs:
            return SimpleNamespace(st_mode=0o100040, st_uid=os.geteuid() + 1)
        return observed

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as fault:
        fault.setattr(Path, "stat", foreign_mode)
        if reopen:
            fault.setattr(history, "settle_restore", interrupt)
            with pytest.raises(Interrupted):
                history.restore(saved["change_id"], current["revision"], "after", "human")
        else:
            result = history.restore(saved["change_id"], current["revision"], "after", "human")
            assert result["receipt_id"]
    change = history.history("note.md")["items"][0]["id"]
    assert target.stat().st_mode & 0o777 == 0o440
    if reopen:
        root, state, vault_id = history.store.root, history.state, history.store.vault_id
        history.store.close()
        history = WikiHistory(WikiStore(root, state, vault_id))
    document = history.store.read("note.md")
    assert document["id"] == original and document["content"] == "Original"
    latest = history.history("note.md")["items"][0]
    assert latest["id"] == change and latest["status"] == "applied"


def test_restore_absence_to_absence_never_unlinks_a_successor(history, monkeypatch):
    from server.wiki import history_restore

    saved = history.write("note.md", b"Original bytes", None, "human", "Create")
    history.write("note.md", None, saved["revision"], "human", "Delete")
    target = history.store.path("note.md")
    read = history_restore.read_preimage

    def create_after_observation(*args, **kwargs):
        observed = read(*args, **kwargs)
        target.write_bytes(b"New independent document")
        return observed

    monkeypatch.setattr(history_restore, "read_preimage", create_after_observation)
    result = history.restore(saved["change_id"], None, "before", "human")
    assert result["changed"] is False and result["change_id"] is None
    assert target.read_bytes() == b"New independent document"


def test_unconfirmed_delete_does_not_detach_an_edited_original_file(history, monkeypatch):
    path = "note.md"
    saved = history.write(path, b"Original bytes", None, "human", "Create")
    target = history.store.path(path)
    original = history.store.read(path)["id"]
    parked = target.with_name(".test-original")
    parked.hardlink_to(target)
    sync = os.fsync

    class Interrupted(BaseException):
        pass

    def lose_namespace_sync(descriptor):
        if os.path.samestat(os.fstat(descriptor), history.store.root.stat()) and not target.exists():
            raise Interrupted
        sync(descriptor)

    with monkeypatch.context() as fault:
        fault.setattr(os, "fsync", lose_namespace_sync)
        with pytest.raises(Interrupted):
            history.restore(saved["change_id"], saved["revision"], "before", "human")
    parked.rename(target)
    target.write_bytes(b"The original file was subsequently edited")
    history.recover()
    assert history.history(path)["items"][0]["status"] == "prepared"
    with history.store.connect() as db:
        assert db.execute("SELECT id FROM document_identities WHERE path=?", (path,)).fetchone()[0] == original


@pytest.mark.parametrize("side", ["before", "after"])
def test_legacy_replacement_or_deletion_requires_original_effect_evidence(history, side):
    path = "note.md"
    saved = history.write(path, b"Original bytes", None, "human", "Create")
    current = history.write(path, b"Current bytes", saved["revision"], "human", "Edit")
    proposed = None if side == "before" else b"Original bytes"
    pending = history.record(path, b"Current bytes", proposed, "human", f"Restore {saved['change_id']} {side} as a new revision", "prepared")
    target = history.store.path(path)
    if proposed is None:
        target.unlink()
    else:
        target.write_bytes(proposed)
    history.recover()
    with pytest.raises(WikiError, match="awaits verification") as blocked:
        history.restore(saved["change_id"], current["revision"], side, "human")
    assert blocked.value.response["change_id"] == pending["id"]
    assert history.history(path)["items"][0]["status"] == "prepared"


def test_restore_revision_conflict_on_missing_path_keeps_its_proposal_unbound(history):
    path = "note.md"
    raw = b"Original bytes"
    saved = history.write(path, raw, None, "human", "Create")
    history.write(path, None, saved["revision"], "human", "Delete")
    with pytest.raises(WikiError, match="Revision conflict"):
        history.restore(saved["change_id"], saved["revision"], "after", "human")
    proposal = history.history(path)["items"][0]
    assert proposal["status"] == "conflict"
    with history.store.connect() as db:
        rejected_doc = db.execute("SELECT document_id FROM change_retention WHERE change_id=?", (proposal["id"],)).fetchone()[0]
        assert db.execute("SELECT id FROM document_identities WHERE path=?", (path,)).fetchone() is None
    history.store.path(path).write_bytes(raw)
    assert history.store.read(path)["id"] != rejected_doc


def date_changes(history, changes, when):
    with history.store.connect() as db:
        for change in changes:
            db.execute(
                "UPDATE changes SET created_at=? WHERE id=?",
                (when.isoformat(), change["change_id"]),
            )


def legacy_snapshot(history, files):
    manifest = {
        "id": uuid.uuid4().hex,
        "created_at": datetime.now(UTC).isoformat(),
        "reason": "legacy fixture",
        "files": {path: history.blob(raw) for path, raw in files.items()},
    }
    atomic(
        history.state / "snapshots" / f"{manifest['id']}.json",
        json.dumps(manifest).encode(),
    )
    return manifest


@pytest.mark.parametrize("operation", ["list", "retired", "restore", "scan"])
def test_snapshot_and_recovery_refuse_redirected_evidence(history, operation, monkeypatch):
    from server.wiki.recovery import RecoveryManager

    manifest = legacy_snapshot(history, {"note.md": b"original"})
    snapshot_id = manifest["id"]
    path = history.state / "snapshots" / f"{snapshot_id}.json"
    observe = history.snapshots
    if operation == "retired":
        history.retire_snapshot(snapshot_id, "retired")
        path = history.state / "retired-snapshots" / path.name
    elif operation == "restore":
        def observe():
            return history.restore_snapshot(snapshot_id, ["note.md"], {"note.md": None})
    elif operation == "scan":
        path = history.store.path("note.md")
        path.write_bytes(b"original")
        assert RecoveryManager._file(history.store.root, "note.md")[0]["revision"] == revision(b"original")

        def observe():
            return RecoveryManager._file(history.store.root, "note.md")

    foreign = history.state / "foreign"
    def redirect():
        path.rename(foreign)
        path.symlink_to(foreign)

    if operation == "scan":
        resolve = Path.resolve

        def checked(target, *args, **kwargs):
            result = resolve(target, *args, **kwargs)
            if path == target and not foreign.exists():
                redirect()
            return result

        original_open = Path.open

        def checked_open(target, *args, **kwargs):
            if target == path and target.is_symlink():
                pytest.fail("Recovery tried to read redirected bytes before checking its final stamp")
            return original_open(target, *args, **kwargs)

        monkeypatch.setattr(Path, "open", checked_open)
        monkeypatch.setattr(Path, "resolve", checked)
    else:
        redirect()
    with pytest.raises(WikiError):
        observe()
    assert foreign.exists()


@pytest.mark.parametrize("current_b,restored_b", [
    (b"current B", b"x" * 129),
    (b"x" * 129, b"restored B"),
])
def test_snapshot_size_admission_precedes_every_selected_file_effect(history, monkeypatch, current_b, restored_b):
    from server.wiki import store as storage

    first = history.write("a.md", b"current A", None, "human", "create")
    second = history.write("b.md", current_b, None, "human", "create")
    manifest = legacy_snapshot(history, {"a.md": b"restored A", "b.md": restored_b})
    with history.store.connect() as db:
        counts = [db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                  for table in ("changes", "operation_receipts", "job_publications")]
    monkeypatch.setattr(storage, "MAX_DOCUMENT_BYTES", 128)
    with pytest.raises(WikiError) as error:
        history.restore_snapshot(manifest["id"], ["a.md", "b.md"],
                                 {"a.md": first["revision"], "b.md": second["revision"]})
    assert error.value.status == 413
    assert history.store.path("a.md").read_bytes() == b"current A"
    assert history.store.path("b.md").read_bytes() == current_b
    with history.store.connect() as db:
        assert [db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("changes", "operation_receipts", "job_publications")] == counts
    assert (history.blobs / manifest["files"]["b.md"]).read_bytes() == restored_b


def test_retention_distinct_versions_repeated_hashes_and_30_day_boundary(history):
    now = datetime.now(UTC)
    current = None
    receipts = []
    for n in range(14):
        current = history.write(
            "note.md", f"version {n}".encode(), current, "human", "edit"
        )["revision"]
    # Repeated saves consume no extra version slots.
    for _ in range(5):
        receipts.append(
            history.write("note.md", b"version 13", current, "human", "repeat")
        )
    result = history.cleanup(now)
    assert result["removed_objects"] == 3  # current + ten historical versions
    recoverable = history.history("note.md")["items"]
    hashes = {
        row[f"{side}_hash"]
        for row in recoverable
        for side in ("before", "after")
        if row["recoverable"][side] and row[f"{side}_hash"] is not None
    }
    assert len(hashes - {current}) == 10
    assert history.cleanup(now)["removed_objects"] == 0
    date_changes(history, receipts, now - timedelta(days=30))
    history.cleanup(now)
    assert history.history("note.md")["items"][0]["recoverable"]["after"]
    # Every remaining record is outside the time window, not just repeats.
    with history.store.connect() as db:
        db.execute(
            "UPDATE changes SET created_at=?",
            ((now - timedelta(days=30, seconds=1)).isoformat(),),
        )
    history.cleanup(now)
    assert not any(
        row["recoverable"]["after"] for row in history.history("note.md")["items"]
    )
    assert history.store.path("note.md").read_bytes() == b"version 13"
    with pytest.raises(WikiError) as error:
        history.restore(receipts[0]["change_id"], current, "after", "human")
    assert error.value.status == 410


def test_expired_absence_side_cannot_delete_current_document(history):
    receipt = history.write("note.md", b"original", None, "human", "create")
    now = datetime.now(UTC)
    date_changes(history, [receipt], now - timedelta(days=31))
    history.cleanup(now)
    with pytest.raises(WikiError) as error:
        history.restore(receipt["change_id"], receipt["revision"], "before", "human")
    assert error.value.status == 410
    assert history.store.path("note.md").read_bytes() == b"original"


def test_daily_gc_counts_current_external_edit_before_selecting_ten_history_versions(history):
    current = None
    for number in range(14):
        current = history.write("note.md", f"version {number}".encode(), current, "human", "edit")["revision"]
    external = b"version 14 written outside the app"
    history.store.path("note.md").write_bytes(external)
    history.cleanup(datetime.now(UTC))
    hashes = {
        row[f"{side}_hash"]
        for row in history.history("note.md")["items"] for side in ("before", "after")
        if row["recoverable"][side] and row[f"{side}_hash"]
    }
    assert len(hashes - {revision(external)}) == 10
    assert history.store.path("note.md").read_bytes() == external


def test_retirement_tombstone_immediately_wins_over_an_unremoved_old_manifest(history):
    manifest = legacy_snapshot(history, {"note.md": b"original"})
    history.retire_snapshot(manifest["id"], "retire redundant full copy")
    # The durable tombstone can precede unlinking the legacy manifest.
    atomic(history.state / "snapshots" / f"{manifest['id']}.json", json.dumps(manifest).encode())
    entries = history.snapshots()["items"]
    assert len(entries) == 1 and entries[0]["id"] == manifest["id"]
    assert entries[0]["recoverable"] is False
    with pytest.raises(WikiError) as error:
        history.restore_snapshot(manifest["id"], ["note.md"], {"note.md": None})
    assert error.value.status == 410


def test_rejected_proposals_do_not_displace_real_versions(history):
    first = history.write("note.md", b"first", None, "human", "create")
    history.write("note.md", b"current", first["revision"], "human", "edit")
    for n in range(11):
        history.record("note.md", b"current", f"proposal {n}".encode(), "agent", "refused", "rejected")
    history.cleanup()
    assert history.read_blob(first["revision"]) == b"first"


def test_unresolved_conflict_90_days_resolved_candidate_and_management_expiry(history):
    receipt = history.write("note.md", b"original", None, "human", "create")
    with pytest.raises(WikiError):
        history.write("note.md", b"candidate", "wrong", "human", "conflict")
    conflict = history.history("note.md")["items"][0]
    now = datetime.now(UTC)
    date_changes(
        history, [{"change_id": conflict["id"]}, receipt], now - timedelta(days=90)
    )
    history.cleanup(now)
    assert history.history("note.md")["items"][0]["proposed_content"] == "candidate"
    history.cleanup(now + timedelta(seconds=1))
    assert "proposed_content" not in history.history("note.md")["items"][0]
    with history.store.connect() as db:
        states = db.execute(
            "SELECT before_state,after_state FROM change_management"
        ).fetchall()
        assert all(tuple(row) == (None, None) for row in states)
    assert history.store.path("note.md").read_bytes() == b"original"


def test_restore_resolves_rejected_proposal_and_releases_unused_bytes(history):
    first = history.write("note.md", b"original", None, "human", "create")
    rejected = history.record("note.md", b"original", b"proposal", "agent", "refused", "rejected")
    current = history.write("note.md", b"later", first["revision"], "human", "edit")
    history.restore(rejected["id"], current["revision"], "before", "human")
    history.cleanup()
    assert history.store.path("note.md").read_bytes() == b"original"
    assert not (history.blobs / rejected["after_hash"]).exists()
    assert history.read_blob(current["revision"]) == b"later"


def test_resolved_candidate_loses_special_protection(history):
    history.write("note.md", b"original", None, "human", "create")
    with pytest.raises(WikiError):
        history.write("note.md", b"candidate", "wrong", "human", "conflict")
    conflict = history.history("note.md")["items"][0]
    history.resolve_proposals([conflict["id"]])
    history.cleanup()
    assert not (history.blobs / revision(b"candidate")).exists()
    assert "proposed_content" not in history.history("note.md")["items"][0]


def test_prepared_write_and_active_job_receipts_survive_cleanup(history):
    old = datetime.now(UTC) - timedelta(days=100)
    receipt = history.write("note.md", b"original", None, "human", "create")
    prepared = history.record(
        "note.md", b"original", b"pending", "human", "pending", "prepared"
    )
    atomic(history.store.path("note.md"), b"pending")
    # Explicit startup recovery confirms the landed write. An active job keeps
    # protecting its input and creation receipt beyond ordinary retention.
    history.recover()
    with history.store.connect() as db:
        db.execute(
            """INSERT INTO jobs(id,request_key,payload_hash,status,items,payload,created_at,updated_at)
               VALUES(?,'active-key','active-digest',?,?,?,'original-time','original-time')""",
            (
                "active",
                "running",
                json.dumps(
                    [{"version": 1, "status": "pending", "revision": revision(b"pending"), "change_id": prepared["id"]}]
                ),
                json.dumps(
                    {"request": {"created_changes": {"note.md": receipt["change_id"]}}}
                ),
            ),
        )
        db.execute("UPDATE changes SET created_at=?", (old.isoformat(),))
    history.cleanup()
    assert (history.blobs / revision(b"original")).is_file()
    assert (history.blobs / revision(b"pending")).is_file()
    restored = history.restore(
        receipt["change_id"], revision(b"pending"), "after", "human"
    )
    assert restored["revision"] == revision(b"original")


def test_old_snapshot_root_retirement_and_interrupted_gc(history, monkeypatch):
    manifest = legacy_snapshot(history, {"note.md": b"original", "video.mp4": b"video"})
    history.store.path("note.md").write_bytes(b"original")
    history.store.path("video.mp4").write_bytes(b"video")
    assert history.cleanup()["removed_objects"] == 0
    with pytest.raises(WikiError) as error:
        history.snapshot("new snapshots prohibited")
    assert error.value.status == 410
    history.retire_snapshot(manifest["id"], "accepted migration")
    real_unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path.parent == history.blobs:
            raise OSError("Interrupted GC")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", interrupt)
    with pytest.raises(OSError, match="Interrupted GC"):
        history.cleanup()
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert history.cleanup()["removed_objects"] == 2
    assert history.cleanup()["removed_objects"] == 0
    assert history.store.path("note.md").read_bytes() == b"original"
    assert history.store.path("video.mp4").read_bytes() == b"video"
    assert history.snapshots()["items"][0]["recoverable"] is False
    with pytest.raises(WikiError) as error:
        history.restore_snapshot(
            manifest["id"], ["note.md"], {"note.md": revision(b"original")}
        )
    assert error.value.status == 410


def test_gc_and_restore_blob_read_share_the_same_lock(history, monkeypatch):
    receipt = history.write("note.md", b"original", None, "human", "create")
    entered, release, cleanup_done = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    original_open = os.open

    def paused(path, *args, **kwargs):
        if (
            path == history.blobs / receipt["revision"]
            and threading.current_thread().name == "restore-test"
        ):
            entered.set()
            assert release.wait(5)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", paused)
    errors = []

    def restore():
        try:
            history.restore(receipt["change_id"], receipt["revision"], "after", "human")
        except BaseException as error:
            errors.append(error)

    def cleanup():
        try:
            history.cleanup(datetime.now(UTC) + timedelta(days=100))
        except BaseException as error:
            errors.append(error)
        finally:
            cleanup_done.set()

    reader = threading.Thread(target=restore, name="restore-test")
    collector = threading.Thread(target=cleanup)
    reader.start()
    try:
        assert entered.wait(2)
        collector.start()
        assert not cleanup_done.wait(0.1)
    finally:
        release.set()
        reader.join(5)
        if collector.ident is not None:
            collector.join(5)
    assert not errors
    assert cleanup_done.is_set()
    assert history.store.path("note.md").read_bytes() == b"original"


@pytest.mark.parametrize("finish", ["live", "recover"])
async def test_sapphire_save_settles_with_an_independent_pending_restore(sapphire, monkeypatch, finish):
    from server.wiki import history_restore

    row, history = sapphire
    selected = "folder/restored.md"
    saved = history.write(selected, b"# Historical", None, "human", "Create")
    original = history.store.read(selected)["id"]
    history.write(selected, None, saved["revision"], "human", "Delete")
    with monkeypatch.context() as fault:
        fault.setattr(history, "settle_restore", lambda *args, **kwargs: False)
        with pytest.raises(WikiError, match="awaits verification") as pending:
            history.restore(saved["change_id"], None, "after", "human")
    original_change = pending.value.response["change_id"]
    with history.store.connect() as db:
        original_receipt = db.execute("SELECT id FROM operation_receipts WHERE change_id=?", (original_change,)).fetchone()[0]
    restore_directories = history_restore.open_directories
    target_directory = history.store.path(selected).parent

    @contextlib.contextmanager
    def denied(root, path, **kwargs):
        if path.parent == target_directory:
            raise PermissionError(errno.EACCES, "Recovery directory open denied")
        with restore_directories(root, path, **kwargs) as descriptors:
            yield descriptors

    def interrupt(*args, **kwargs):
        raise RuntimeError("Interrupted before application settlement")

    with monkeypatch.context() as fault:
        fault.setattr(history_restore, "open_directories", denied)
        body = json.dumps({"path": "note.md", "content": "Separate Sapphire edit"}).encode()
        mutation = await begin(row, "POST", "save", {"vault": "obv"}, body)
        await mutation.confirm_dispatch()
        history.store.path("note.md").write_bytes(b"Separate Sapphire edit")
        os.utime(target_directory, None)
        if finish == "recover":
            with monkeypatch.context() as crash:
                crash.setattr(mutation.history, "settle_external", interrupt)
                with pytest.raises(RuntimeError, match="before application settlement"):
                    await mutation.finish()
            history.recover()
        else:
            await mutation.finish()

        assert not (history.state / "external-change.json").exists()
        assert history.store.read("note.md")["content"] == "Separate Sapphire edit"
        application_changes = history.history("note.md")["items"]
        assert len(application_changes) == 1 and application_changes[0]["status"] == "applied"
        assert application_changes[0]["id"] == uuid.uuid5(uuid.NAMESPACE_URL, f"{mutation.before['id']}:note.md").hex
        assert history.history(selected)["items"][0]["status"] == "prepared"

    assert history.store.read(selected)["id"] == original
    restored = history.history(selected)["items"][0]
    assert restored["id"] == original_change and restored["status"] == "applied"
    with history.store.connect() as db:
        assert db.execute("SELECT id FROM operation_receipts WHERE change_id=?", (original_change,)).fetchone()[0] == original_receipt
    assert history.history("note.md")["items"][0]["id"] == application_changes[0]["id"]


async def test_sapphire_save_only_captures_modified_text_and_never_reads_attachments(
    sapphire, monkeypatch
):
    row, history = sapphire
    import os

    original = Path.read_bytes
    original_walk = os.walk
    scans = []

    def forbid(path):
        if path.is_relative_to(history.store.root) and path.name != "note.md":
            raise AssertionError(f"Unrelated file read: {path.name}")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", forbid)
    def observe_walk(path, *args, **kwargs):
        if path == history.store.root:
            scans.append(path)
        return original_walk(path, *args, **kwargs)

    monkeypatch.setattr(os, "walk", observe_walk)
    body = json.dumps({"path": "note.md", "content": "edited"}).encode()
    mutation = await begin(row, "POST", "save", {"vault": "obv"}, body)
    await mutation.confirm_dispatch()
    history.store.path("note.md").write_bytes(b"edited")
    await mutation.finish()
    assert {file.name for file in history.blobs.iterdir()} == {
        revision(b"original"),
        revision(b"edited"),
    }
    assert history.history("note.md")["items"][0]["after_hash"] == revision(b"edited")
    assert not (history.state / "external-change.json").exists()
    assert scans == []


async def test_attachment_upload_and_git_commit_hold_lock_without_text_capture(
    sapphire, monkeypatch
):
    row, history = sapphire

    def forbid(*args):
        raise AssertionError("Unexpected inventory")

    monkeypatch.setattr(WikiHistory, "capture_external", forbid)
    for endpoint, body in [
        ("upload", {"path": "image.png", "data": "AA=="}),
        ("git", {"action": "commit"}),
        ("git", {"action": "push"}),
    ]:
        mutation = await begin(
            row, "POST", endpoint, {"vault": "obv"}, json.dumps(body).encode()
        )
        assert mutation is not None and mutation.before is None
        with (history.state / "vault.lock").open("a+b") as contender:
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                await mutation.finish()
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert list(history.blobs.glob("*")) == []
    assert history.history("note.md")["items"] == []
    assert not (history.state / "external-change.json").exists()


async def test_sapphire_rename_delete_restore_preserve_identity_and_owned_additions(
    sapphire,
):
    row, history = sapphire
    original = history.store.read("note.md")
    origin_state = {
        "version": 1, "doc_id": original["id"], "revision": original["revision"],
        "status": "valid", "proof": {"version": 739, "opaque": "private source state"},
    }
    managed = {
        "path": "note.md",
        "base_hash": original["revision"],
        "rendered_revision": original["revision"],
        "regions": "[]",
        "metadata": json.dumps({"author": "Weber 整理"}),
    }
    with history.store.connect() as db:
        origins.put(db, original["id"], origin_state)
        db.execute(
            "INSERT INTO managed_notes VALUES(:path,:base_hash,:rendered_revision,:regions,:metadata)",
            managed,
        )
    rename = await begin(
        row,
        "POST",
        "rename",
        {"vault": "obv"},
        json.dumps({"path": "note.md", "to": "renamed.md"}).encode(),
    )
    await rename.confirm_dispatch()
    history.store.path("note.md").rename(history.store.path("renamed.md"))
    await rename.finish()
    assert history.store.read(original["id"])["path"] == "renamed.md"
    with history.store.connect() as db:
        assert origins.get(db, original["id"]) == origin_state
    delete = await begin(
        row, "POST", "delete", {"vault": "obv"}, json.dumps({"path": "renamed.md"}).encode()
    )
    await delete.confirm_dispatch()
    tid = uuid.uuid4().hex
    trash = Path(row["app_dir"] + ".data") / "trash" / "obv" / tid
    trash.mkdir(parents=True)
    (trash / "info.json").write_text(json.dumps({"id": tid, "path": "renamed.md"}))
    history.store.path("renamed.md").rename(trash / "file")
    await delete.receipt({"id": tid})
    await delete.finish()
    with history.store.connect() as db:
        assert origins.get(db, original["id"])["status"] == "invalid"
        assert json.loads(db.execute("SELECT origin_state FROM app_trash WHERE trash_id=?", (tid,)).fetchone()[0]) == origin_state
    # Same path reused for another document must not steal the old identity.
    other = history.write(
        "renamed.md", b"other document", None, "human", "create other"
    )
    replacement_id = history.store.read("renamed.md")["id"]
    assert replacement_id != original["id"]
    with history.store.connect() as db:
        replacement_sources = source_bindings.current(db, replacement_id)
        changes = list(db.execute("SELECT id FROM changes ORDER BY rowid"))
        retained = db.execute("SELECT * FROM app_trash WHERE trash_id=?", (tid,)).fetchone()
    failed_restore = await begin(
        row, "POST", "restore", {"vault": "obv"}, json.dumps({"id": tid}).encode()
    )
    await failed_restore.finish()  # app rejects because destination exists
    assert history.store.read("renamed.md")["revision"] == other["revision"]
    assert history.store.read("renamed.md")["id"] == replacement_id
    assert not (history.state / "external-change.json").exists()
    with history.store.connect() as db:
        assert source_bindings.current(db, replacement_id) == replacement_sources
        assert list(db.execute("SELECT id FROM changes ORDER BY rowid")) == changes
        assert db.execute("SELECT * FROM app_trash WHERE trash_id=?", (tid,)).fetchone() == retained
    history.store.path("renamed.md").unlink()
    history.store.refresh()
    restore = await begin(row, "POST", "restore", {"vault": "obv"}, json.dumps({"id": tid}).encode())
    await restore.confirm_dispatch()
    (trash / "file").rename(history.store.path("renamed.md"))
    (trash / "info.json").unlink()
    trash.rmdir()
    await restore.finish()
    restored = history.store.read("renamed.md")
    assert restored["id"] == original["id"]
    assert restored["metadata"]["author"] == "Weber 整理"
    assert restored["content"] == original["content"]
    with history.store.connect() as db:
        assert origins.get(db, original["id"]) == origin_state
        assert origins.get(db, replacement_id) is None


async def test_sync_partial_failure_records_only_actual_text_changes_and_crash_replays_once(
    sapphire,
):
    row, history = sapphire
    mutation = await begin(
        row, "POST", "git", {"vault": "obv"}, json.dumps({"action": "sync"}).encode()
    )
    await mutation.confirm_dispatch()
    history.store.path("note.md").write_bytes(b"merge succeeded; push failed")
    # Simulate a process restart after journaling, before final journal unlink.
    await asyncio.to_thread(mutation._finish)
    # Recreate the journal to model an interrupted unlink; deterministic ids
    # prevent duplicate applied records during its replay.
    atomic(history.state / "external-change.json", json.dumps(mutation.before).encode())
    await mutation.finish()
    with history.locked():
        pass
    changes = history.history("note.md")["items"]
    assert len(changes) == 1
    assert changes[0]["reason"] == "git"
    assert {file.name for file in history.blobs.iterdir()} == {
        revision(b"original"),
        revision(b"merge succeeded; push failed"),
    }
    assert history.history("unchanged.md")["items"] == []


async def test_startup_daily_sweep_preserves_originals_and_does_not_call_models(
    sapphire,
):
    from server.wiki.cleanup import sweep

    _, history = sapphire
    receipt = history.write(
        "note.md", b"edited", revision(b"original"), "human", "edit"
    )
    date_changes(history, [receipt], datetime.now(UTC) - timedelta(days=31))
    results = await sweep()
    assert results[0]["removed_objects"] == 2
    assert history.store.path("note.md").read_bytes() == b"edited"
    assert (history.state / "last-cleanup.json").is_file()
