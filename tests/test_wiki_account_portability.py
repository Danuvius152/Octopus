"""Account transfer keeps Wiki originals and historical proofs independent of local stats."""

import hashlib
import os
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from server.config import settings
from server.database import Database
from server.portability import export_account, import_account
from server.sessions import SessionManager, fork_directory, forking
from server.wiki import material_proof, materials, origins
from server.wiki.history import WikiHistory
from server.wiki.portability import inspect_wiki
from server.wiki.registry import WikiRegistry
from server.wiki.store import MAX_DOCUMENT_BYTES, DocumentTooLarge
from tests.accounts import create_account
from tests.installation_settings import installation_settings


async def test_recovery_restores_redirected_retirement_and_export_refuses_to_drop_it(tmp_path, monkeypatch):
    home = tmp_path / "source"
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    manager = SessionManager()
    recovered = SessionManager()
    try:
        account, _ = await create_account(database)
        agent = await database.get_system_agent(account["id"])
        await manager.initialize(database)
        parent = await manager.create_session(agent["id"], "Source workspace")
        move = fork_directory._move
        displaced = tmp_path / "owned-copy"

        def replace_during_retirement(source_parent, source, dest_parent, dest):
            if dest == "copy" and source.startswith("workspace-"):
                public = fork_directory.fd_path(source_parent) / source
                public.rename(displaced)
                public.mkdir()
                (public / "foreign.txt").write_text("Unrelated staged files")
                move(source_parent, source, dest_parent, dest)
                public.mkdir()
                (public / "another.txt").write_text("Another directory")
                return
            move(source_parent, source, dest_parent, dest)

        async def reject_history(*args, **kwargs):
            raise RuntimeError("Native preparation refused")

        harness = forking.get_harness(parent.backend)
        monkeypatch.setattr(harness, "prepare_fork_copy", reject_history)
        monkeypatch.setattr(fork_directory, "_move", replace_during_retirement)
        with pytest.raises(RuntimeError, match="Native preparation refused"):
            await manager.duplicate_session(parent.id, user_id=account["id"])
        row, = await database.load_incomplete_forks()
        public = Path(row["working_dir"])
        retirement, = public.parent.glob(".fork-remove-*")
        assert (retirement / "copy" / "foreign.txt").read_text() == "Unrelated staged files"
        assert (public / "another.txt").read_text() == "Another directory"
        archive = tmp_path / "account.zip"
        with pytest.raises(ValueError, match="unverified fork retirement"):
            export_account(config, account["id"], archive, home=home)
        assert not archive.exists()

        await recovered.initialize(database)
        assert (retirement / "copy" / "foreign.txt").read_text() == "Unrelated staged files"
        assert (public / "another.txt").read_text() == "Another directory"
        public.rename(tmp_path / "additional-directory")
        await recovered._recover_incomplete_forks()
        assert not retirement.exists()
        assert (public / "foreign.txt").read_text() == "Unrelated staged files"
        assert (tmp_path / "additional-directory" / "another.txt").read_text() == "Another directory"
        assert [item["id"] for item in await database.load_incomplete_forks()] == [row["id"]]
        export_account(config, account["id"], archive, home=home)
        with zipfile.ZipFile(archive) as package:
            recovered_file = (public / "foreign.txt").relative_to(home).as_posix()
            assert package.read(f"files/{recovered_file}") == b"Unrelated staged files"
    finally:
        await recovered.close_session_owners()
        await manager.close_session_owners()
        await database.close()


@pytest.mark.parametrize("vault_scope", ["nested", "account"])
async def test_account_round_trip_keeps_registered_material_in_a_fork(tmp_path, monkeypatch, vault_scope):
    home = tmp_path / "source"
    config, _ = installation_settings(home)
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    manager = SessionManager()
    try:
        account, _ = await create_account(database)
        agent = await database.get_system_agent(account["id"])
        await manager.initialize(database)
        parent = await manager.create_session(agent["id"], "Source workspace")
        fork = await manager.duplicate_session(parent.id, user_id=account["id"])
        old_fork = await manager.duplicate_session(parent.id, user_id=account["id"])
        await manager.delete_session(old_fork.id)
    finally:
        await manager.close_session_owners()
        await database.close()

    copy = Path(fork.working_dir)
    (copy / "session-only.txt").write_text("Excluded session material")
    old_copy = Path(old_fork.working_dir)
    (old_copy / "notes.txt").write_text("Another old session")
    ordinary = copy.parent / "manual-project" / "notes.txt"
    ordinary.parent.mkdir()
    ordinary.write_text("Preexisting ordinary files")
    knowledge = copy / "knowledge" / "vault"
    knowledge.mkdir(parents=True)
    vault = copy.parent.parent if vault_scope == "account" else knowledge
    document = (knowledge / "notes.md").relative_to(vault).as_posix()
    registry = WikiRegistry()
    try:
        registration = registry.configure(account["id"], vault, agent["id"])
        WikiHistory(registry.store(account["id"])).write(
            document, b"# Portable knowledge\n", None, "human", "create",
        )
    finally:
        registry.close()

    archive = tmp_path / "account.zip"
    target = tmp_path / "target"
    export_account(config, account["id"], archive, home=home)
    restored = import_account(archive, home=target)
    new_copy = target / copy.relative_to(home)
    assert (new_copy / "session-only.txt").exists() is (vault_scope == "account")
    assert (target / old_copy.relative_to(home)).exists() is (vault_scope == "account")
    assert (target / ordinary.relative_to(home)).read_text() == "Preexisting ordinary files"
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry = WikiRegistry()
    try:
        store = registry.store(account["id"])
        assert registry.config(account["id"])["vault_id"] == registration["vault_id"]
        assert store.path(document) == target / knowledge.relative_to(home) / "notes.md"
        assert store.read(document)["content"] == "# Portable knowledge\n"
    finally:
        registry.close()


@pytest.mark.parametrize("suffix", [".pdf", ".PDF"])
async def test_account_round_trip_preserves_pdf_and_markdown_but_rebuilds_local_revisions(tmp_path, monkeypatch, suffix):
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
    pdf = vault / ("attachment" + suffix)
    # Larger than the text limit; this asset must never be loaded as a text body.
    with pdf.open("wb") as stream:
        for _ in range(128):
            stream.write(b"%PDF-opaque-original\x00\xff\n" * 2048)
    os.utime(pdf, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    with pdf.open("rb") as stream:
        original_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    registry = WikiRegistry()
    try:
        registration = registry.configure(owner["id"], vault, agent["id"])
        store = registry.store(owner["id"])
        history = WikiHistory(store)
        first = history.write("original.md", b"# Knowledge\n\nOriginal knowledge.\n", None, "human", "create")
        second = history.write("original.md", b"# Knowledge\n\nPortable knowledge.\n", first["revision"], "human", "edit")
        assert first["receipt_id"] and second["receipt_id"]
        original_history = history.history("original.md")
        documents = {row["path"]: row for row in store.documents(include_assets=True)["items"]}
        receipt_ids = (first["receipt_id"], second["receipt_id"])
        receipt_query = """SELECT id,doc_id,path,input_revision,output_revision,change_id
            FROM operation_receipts WHERE id IN (?,?) ORDER BY rowid"""
        expected_receipts = [
            (first["receipt_id"], documents["original.md"]["id"], "original.md", None,
             first["revision"], first["change_id"]),
            (second["receipt_id"], documents["original.md"]["id"], "original.md", first["revision"],
             second["revision"], second["change_id"]),
        ]
        with store.connect() as db:
            assert [tuple(row) for row in db.execute(receipt_query, receipt_ids)] == expected_receipts
        old_pdf = store.read(pdf.name)
        assert old_pdf["metadata"]["revision_kind"] == "stat" and old_pdf["quality"] == "excluded"
    finally:
        registry.close()

    read_bytes = Path.read_bytes

    def no_pdf_body(path):
        if path.suffix.lower() == ".pdf":
            raise AssertionError("PDF originals require streaming integrity checks")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", no_pdf_body)
    file_reads = []
    opened = Path.open

    class StreamingOriginal:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size=-1):
            assert 0 < size <= 256 * 1024, "Original integrity must stream large files"
            file_reads.append(("read", size))
            return self.handle.read(size)

        def readinto(self, buffer):
            assert 0 < len(buffer) <= 256 * 1024, "Original integrity must use bounded buffers"
            file_reads.append(("readinto", len(buffer)))
            return self.handle.readinto(buffer)

    def bounded_original_open(path, mode="r", *args, **kwargs):
        handle = opened(path, mode, *args, **kwargs)
        return StreamingOriginal(handle) if path.suffix.lower() == ".pdf" and mode == "rb" else handle

    monkeypatch.setattr(Path, "open", bounded_original_open)
    archive_reads = []
    read = zipfile.ZipExtFile.read
    readinto = zipfile.ZipExtFile.readinto

    def bounded_archive_read(stream, size=-1):
        if Path(stream.name).suffix.lower() == ".pdf":
            assert 0 < size <= 256 * 1024, "Archive integrity must stream large originals"
            archive_reads.append(("read", size))
        return read(stream, size)

    def bounded_archive_readinto(stream, buffer):
        if Path(stream.name).suffix.lower() == ".pdf":
            assert 0 < len(buffer) <= 256 * 1024, "Archive integrity must use bounded buffers"
            archive_reads.append(("readinto", len(buffer)))
        return readinto(stream, buffer)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", bounded_archive_read)
    monkeypatch.setattr(zipfile.ZipExtFile, "readinto", bounded_archive_readinto)
    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    assert any(operation == "readinto" for operation, _ in file_reads)
    restored_home = tmp_path / "restored"
    restored = import_account(archive, home=restored_home)
    assert {operation for operation, _ in archive_reads} == {"read", "readinto"}
    copied_pdf = restored_home / pdf.relative_to(home)
    assert copied_pdf.stat().st_mtime_ns != pdf.stat().st_mtime_ns
    with copied_pdf.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == original_hash
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry = WikiRegistry()
    try:
        copied = registry.store(owner["id"])
        # Admission after construction proves refresh rebuilt the local stat
        # projection, before read() can independently index this PDF again.
        assert inspect_wiki(copied.state)["vault_id"] == registration["vault_id"]
        assert registry.config(owner["id"])["vault_id"] == registration["vault_id"]
        assert copied.path("original.md").read_bytes() == b"# Knowledge\n\nPortable knowledge.\n"
        assert WikiHistory(copied).history("original.md") == original_history
        with copied.connect() as db:
            assert [tuple(row) for row in db.execute(receipt_query, receipt_ids)] == expected_receipts
        assert copied.search("Portable")["items"][0]["id"] == documents["original.md"]["id"]
        current_pdf = copied.read(pdf.name)
        assert current_pdf["id"] == old_pdf["id"]
        assert current_pdf["revision"] != old_pdf["revision"]
        assert current_pdf["quality"] == "excluded" and current_pdf["characters"] == 0
        assert current_pdf["metadata"]["revision_kind"] == "stat"
    finally:
        registry.close()


@pytest.fixture
async def transferable_wiki(tmp_path, monkeypatch):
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
    (vault / "attachment.PDF").write_bytes(b"%PDF-retained-original\x00\xff\n")
    (vault / "original.md").write_text("# Knowledge\n\nEarlier version.\n")
    registry = WikiRegistry()
    try:
        registry.configure(owner["id"], vault, agent["id"])
        store = registry.store(owner["id"])
        history = WikiHistory(store)
        previous = store.read("original.md")["revision"]
        receipt = history.write("original.md", b"# Knowledge\n\nPortable knowledge.\n", previous, "human", "edit")
        state = store.state
    finally:
        registry.close()
    return home, config, owner, vault, state, receipt


async def test_html_receipt_survives_transfer_but_continuation_and_old_reader_do_not(
    transferable_wiki, tmp_path, monkeypatch,
):
    from server.wiki import operations, protocols, source_bindings
    from server.wiki.contracts import ConfirmRevision
    from server.wiki.curation import WikiCuration
    from server.wiki.revise import revise
    from server.wiki.store import WikiError

    home, config, owner, vault, _, _ = transferable_wiki
    (vault / "source.htm").write_text("<p>Scope<p>Except R&D")
    registry = WikiRegistry()
    try:
        store = registry.store(owner["id"])
        source = store.read("source.htm")
        note = ("---\nsources:\n  - {resource: source.htm, location: L2, revision: '"
                + source["revision"] + "'}\n---\n# Scope\n")
        (vault / "scope.md").write_text(note)
        document = store.read("scope.md")
        assert document["stale"]
        # A previous writer accepted an empty expected revision and saved it verbatim.
        with store.connect() as db:
            protocols.require(db, "registration_config", 1)
            observation = source_bindings.current(db, document["id"])
            entry = observation["entries"][0]
            legacy = operations.record(db, doc_id=document["id"], path=document["path"],
                                       before=document["revision"], after=document["revision"],
                                       operation="confirm_sources", reason="Prior check",
                                       details={"source_confirmation": {"observation": observation["id"], "checks": [{
                                           "ordinal": 0, "occurrence": entry["occurrence_id"], "binding": entry["binding_id"],
                                           "doc": source["id"], "revision": "", "location": "L2"}]}})
            original = db.execute("SELECT details FROM operation_receipts WHERE id=?", (legacy,)).fetchone()[0]
        registry.close()
        inspect_wiki(store.state)
        registry = WikiRegistry()
        store = registry.store(owner["id"])
        pending = store.read(document["id"])
        assert pending["stale"] and pending["metadata"]["source_refs"][0]["status"] == "version_unknown"
        body = ConfirmRevision.model_validate({
            "doc": document["id"], "expected_revision": document["revision"],
            "operation": "confirm_sources", "reason": "Check exception",
            "checks": [{"resource": "source.htm", "doc": source["id"], "revision": source["revision"],
                        "text_revision": source["text_revision"], "location": "L2"}]})
        receipt = revise(WikiCuration(store), body, "human", None, owner=True)
        with store.connect() as db, pytest.raises(WikiError, match="incompatible"):
            protocols.require(db, "registration_config", 1)
    finally:
        registry.close()
    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    restored = import_account(archive, home=tmp_path / "target")
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry = WikiRegistry()
    try:
        store = registry.store(owner["id"])
        assert store.read(source["id"])["text_revision"] != source["text_revision"]
        with pytest.raises(WikiError, match="restart"):
            store.read(source["id"], start=1, expected_revision=source["revision"],
                       expected_text_revision=source["text_revision"])
        current = store.read(document["id"])
        assert not current["stale"] and current["content"] == note
        assert current["metadata"]["source_refs"][0]["confirmation_receipt_id"] == receipt["receipt_id"]
        with store.connect() as db:
            assert db.execute("SELECT details FROM operation_receipts WHERE id=?", (legacy,)).fetchone()[0] == original
    finally:
        registry.close()


async def test_transfer_keeps_conflicting_prefix_evidence_without_reusing_material(
    transferable_wiki, tmp_path, monkeypatch,
):
    home, config, owner, _, _, _ = transferable_wiki
    raw = b"---\n---\ntitle: prose\n---\n# Original\n"
    registry = WikiRegistry()
    try:
        store = registry.store(owner["id"])
        history = WikiHistory(store)
        history.write("old.md", raw, None, "human", "Input")
        doc = store.read("old.md")
        state = material_proof.seeded(doc["id"], raw, {"kind": "maintenance_revision"})
        state["proof"]["source_prefix_size"] = len(b"---\n---\ntitle: prose\n---\n")
        with history.locked():
            change = history.write_locked("old.md", raw, doc["revision"], "human", "Legacy proof", origin_state=state)
    finally:
        registry.close()

    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    restored = import_account(archive, home=tmp_path / "target")
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry = WikiRegistry()
    try:
        store = registry.store(owner["id"])
        assert store.path("old.md").read_bytes() == raw
        assert store.read(doc["id"])["title"] == "Original"
        with WikiHistory(store).locked():
            assert materials.find(store, raw) is None
        with store.connect() as db:
            assert origins.get(db, doc["id"]) == origins.change_state(db, change["change_id"], "after") == state
    finally:
        registry.close()


async def test_import_refuses_wiki_rebind_at_an_absent_application_address(transferable_wiki, tmp_path):
    home, config, owner, vault, _, _ = transferable_wiki
    marker = vault / ".octopus-vault"
    marker.unlink()
    database = Database(config.db_path)
    await database.initialize()
    try:
        await database.save_application(app_id="removed", name="Removed", app_dir=str(marker), status="ready",
                                        created_at="time", updated_at="time", user_id=owner["id"])
        await database.set_application_deletion("removed", {"phase": "files", "keep_files": False, "error": "cleanup failed"})
    finally:
        await database.close()
    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)

    target = tmp_path / "target"
    with pytest.raises(ValueError, match="Undeclared application path already exists"):
        import_account(archive, home=target)
    assert not (target / marker.relative_to(home)).exists()
    assert not (target / Path(config.db_path).relative_to(home)).exists()


@pytest.mark.parametrize("change", ["mtime", "size", "missing"])
async def test_export_refuses_pdf_source_drift_without_rewriting_originals(transferable_wiki, tmp_path, change):
    home, config, owner, vault, state, _ = transferable_wiki
    pdf = vault / "attachment.PDF"
    if change == "mtime":
        stat = pdf.stat()
        os.utime(pdf, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    elif change == "size":
        stat = pdf.stat()
        with pdf.open("ab") as stream:
            stream.write(b"changed original")
        # Identity's existing file_key includes mtime, so hold that fact fixed:
        # the PDF stat revision must independently detect the changed size.
        os.utime(pdf, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    else:
        pdf.unlink()
    original = pdf.read_bytes() if pdf.exists() else None
    ledger = (state / "index.sqlite3").read_bytes()
    archive = tmp_path / "refused.zip"
    with pytest.raises(ValueError, match="requires source reconciliation"):
        export_account(config, owner["id"], archive, home=home)
    assert not archive.exists()
    assert (pdf.read_bytes() if pdf.exists() else None) == original
    assert (state / "index.sqlite3").read_bytes() == ledger


@pytest.mark.parametrize("damage", ["same-size", "truncated"])
async def test_import_rejects_damaged_pdf_before_creating_target(transferable_wiki, tmp_path, damage):
    home, config, owner, vault, _, _ = transferable_wiki
    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    pdf_name = "files/" + (vault / "attachment.PDF").relative_to(home).as_posix()
    damaged = tmp_path / "damaged.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(damaged, "w") as target:
        for entry in source.infolist():
            raw = source.read(entry)
            if entry.filename == pdf_name:
                raw = b"X" + raw[1:] if damage == "same-size" else raw[:-1]
            target.writestr(entry, raw)
    restored_home = tmp_path / "refused"
    with pytest.raises(ValueError, match="Archive file (integrity|size) mismatch"):
        import_account(damaged, home=restored_home)
    assert not restored_home.exists()
    assert (vault / "attachment.PDF").read_bytes() == b"%PDF-retained-original\x00\xff\n"


@pytest.mark.parametrize("existing", [False, True])
async def test_account_round_trip_retains_resource_rejected_text_without_accepting_new_revision(
    transferable_wiki, tmp_path, monkeypatch, existing,
):
    home, config, owner, vault, _, receipt = transferable_wiki
    name = "original.md" if existing else "oversized.md"
    raw = b"x" * (MAX_DOCUMENT_BYTES + 1)
    (vault / name).write_bytes(raw)
    registry = WikiRegistry()
    try:
        store = registry.store(owner["id"])
        store.refresh()
        rejected = next(row for row in store.documents()["items"] if row["path"] == name)
        assert rejected["metadata"]["resource_error"] == "document_too_large"
        assert rejected["revision"] == (receipt["revision"] if existing else "")
        history = WikiHistory(store).history(name)
    finally:
        registry.close()
    archive = tmp_path / "account.zip"
    export_account(config, owner["id"], archive, home=home)
    restored_home = tmp_path / "restored"
    restored = import_account(archive, home=restored_home)
    for key, value in restored.model_dump().items():
        monkeypatch.setattr(settings, key, value)
    registry = WikiRegistry()
    try:
        copied = registry.store(owner["id"])
        current = next(row for row in copied.documents()["items"] if row["path"] == name)
        assert (current["id"], current["revision"]) == (rejected["id"], rejected["revision"])
        assert current["metadata"]["resource_error"] == "document_too_large"
        with pytest.raises(DocumentTooLarge):
            copied.read(name)
        assert copied.path(name).read_bytes() == raw
        assert WikiHistory(copied).history(name) == history
    finally:
        registry.close()


async def test_rejected_proposal_survives_collection_and_transfer(transferable_wiki, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from server.wiki import retention
    from server.wiki.job_details import output_page
    from server.wiki.jobs import WikiJobs

    home, config, owner, vault, _, _ = transferable_wiki
    user = owner["id"]
    path = "original.md"
    before = (vault / path).read_bytes()
    proposal = b"# Rejected proposal\n"
    now = datetime.now(UTC)

    def check(jobs):
        receipt, = jobs.get(job["id"])["receipts"]
        assert receipt["status"] == "rejected"
        assert WikiHistory(jobs.store).read_blob(receipt["input_revision"]) == before
        assert output_page(jobs, job["id"], receipt["id"], attempt=job["attempt"])["content"] == proposal.decode()

    registry = WikiRegistry()
    try:
        jobs = WikiJobs(user, store=registry.store(user), registration=registry.config(user))
        job = jobs.maintain("rejected", "", "review", [path], None, [], "human")
        history = WikiHistory(jobs.store)
        # Reconstruct the original prepared receipt with no second conflict
        # row, as when the live file grew beyond the reader limit.
        change = history.record(path, before, proposal, "agent", "review", "prepared")
        with jobs.store.connect() as db:
            assert db.execute("UPDATE operation_receipts SET job_id=? WHERE change_id=?",
                              (job["id"], change["id"])).rowcount == 1
        history.status(change["id"], "rejected")
        jobs.update(job["id"], status="completed_with_attention")
        history.write(path, b"# New version\n", change["before_hash"], "human", "edit")
        retention.collect(history, now + timedelta(days=89))
        check(jobs)
    finally:
        registry.close()
    archive = tmp_path / "rejected.zip"
    export_account(config, user, archive, home=home)
    restored = import_account(archive, home=tmp_path / "restored")
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry = WikiRegistry()
    try:
        jobs = WikiJobs(user, store=registry.store(user), registration=registry.config(user))
        check(jobs)
        retention.collect(WikiHistory(jobs.store), now + timedelta(days=91))
        with jobs.store.connect() as db:
            assert tuple(db.execute("SELECT before_available,after_available FROM change_retention WHERE change_id=?",
                                    (change["id"],)).fetchone()) == (0, 0)
    finally:
        registry.close()


async def test_export_rejects_corrupt_retained_wiki_history(transferable_wiki, tmp_path):
    home, config, owner, vault, state, receipt = transferable_wiki
    blob = state / "blobs" / receipt["revision"]
    blob.write_bytes(b"corrupt retained historical proof")
    original = (vault / "original.md").read_bytes()
    archive = tmp_path / "refused.zip"
    with pytest.raises(ValueError, match="missing or corrupted retained blob"):
        export_account(config, owner["id"], archive, home=home)
    assert not archive.exists()
    assert (vault / "original.md").read_bytes() == original
    assert blob.read_bytes() == b"corrupt retained historical proof"


async def test_stat_metadata_cannot_bypass_markdown_byte_stability(transferable_wiki, tmp_path):
    home, config, owner, vault, state, _ = transferable_wiki
    original = vault / "original.md"
    stat = original.stat()
    original.write_bytes(b"# Knowledge\n\nChanged! knowledge.\n")
    os.utime(original, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    # An arbitrary metadata claim is not authority to turn a text revision into
    # a stat revision. File identity, size and mtime deliberately remain equal.
    assert original.stat().st_size == stat.st_size
    with closing(sqlite3.connect(state / "index.sqlite3")) as db, db:
        db.execute("PRAGMA recursive_triggers=ON")
        db.execute("UPDATE documents SET metadata=json_set(metadata,'$.revision_kind','stat') WHERE path='original.md'")
    archive = tmp_path / "refused.zip"
    with pytest.raises(ValueError, match="requires source reconciliation"):
        export_account(config, owner["id"], archive, home=home)
    assert not archive.exists()
    assert original.read_bytes() == b"# Knowledge\n\nChanged! knowledge.\n"


async def test_transfer_keeps_settled_outcome_without_reconstructing_missing_terminals(transferable_wiki, tmp_path, monkeypatch):
    from server.wiki.jobs import WikiJobs
    from tests.wiki_job_runtime import Curator

    home, config, owner, _, _, _ = transferable_wiki
    user = owner["id"]
    registry = WikiRegistry()
    try:
        jobs = WikiJobs(user, store=registry.store(user), registration=registry.config(user))
        ids = {}
        for case in ("settled", "unconfirmed", "conflict"):
            job = jobs.maintain(case, "", case, ["original.md"], None, [], "human")
            job = jobs.update(job["id"], status="running")
            ref = {"attempt": job["attempt"], "session_id": "retired-session", "request_id": case,
                   "retired": True, "phase": "unknown"}
            if case != "unconfirmed":
                ref.update(phase="settled", recording_state="committed", terminal={"request_id": case, "status": "failed"})
            job["items"][0].update(status="attention", worker_request=ref)
            jobs.update(job["id"], status="completed_with_attention", items=job["items"])
            ids[case] = job["id"]
        archive = tmp_path / "jobs.zip"
        export_account(config, user, archive, home=home)
    finally:
        registry.close()
    restored = import_account(archive, home=tmp_path / "target")
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry = WikiRegistry()
    db = Database(restored.db_path)
    await db.initialize()
    try:
        copied = WikiJobs(user, store=registry.store(user), registration=registry.config(user))
        manager = Curator(copied)
        manager.db = db
        assert await db.get_committed_terminal("retired-session", "settled") is None
        for case, job_id in ids.items():
            if case == "conflict":
                manager.db = manager
                manager.terminals["retired-session", case] = {"request_id": case, "status": "success"}
            for _ in range(2):
                result = await copied.verify(job_id, manager)
                assert result["items"][0]["status"] == ("attention" if case == "settled" else "unknown")
                assert (copied.control_blockers(result)["readmit"] is None) == (case == "settled")
        assert manager.sessions == manager.turns == 0
    finally:
        await db.close()
        registry.close()


async def test_relation_ownership_survives_restore_and_account_transfer(transferable_wiki, tmp_path, monkeypatch):
    from server.wiki import history_restore, protocols
    from server.wiki.curation import WikiCuration
    from server.wiki.store import WikiError

    home, config, owner, vault, state, _ = transferable_wiki
    user = owner["id"]
    path = "Library/note.md"
    (vault / "Library").mkdir()
    manual = "# Note\nOriginal.\n\n## 相关笔记\n\nManual context.\n"
    (vault / path).write_text(manual)

    def organize(store, relations, *, modern=False):
        doc = store.read(path)
        return WikiCuration(store).organize(path, doc["revision"], None, None, relations, None, "human",
                                             "Review", reuse_existing_summary=True,
                                             frontmatter_patch={} if modern else None)

    registry = WikiRegistry()
    try:
        store = registry.store(user)
        target = store.read("original.md")
        relation = {"doc": target["id"], "revision": target["revision"], "location": "L1", "explanation": "Support"}
        added = organize(store, [relation], modern=True)
        with store.connect() as db:
            protocols.require(db, "registration_config", 4)
            with pytest.raises(WikiError, match="incompatible"):
                protocols.require(db, "registration_config", 3)
        history = WikiHistory(store)
        restored = history.restore(added["change_id"], added["revision"], "before", "human")
        assert (vault / path).read_text() == manual
        with store.connect() as db:
            assert protocols.require_registration(db) == 5
            with pytest.raises(WikiError, match="incompatible"):
                protocols.require(db, "registration_config", 4)
            db.execute("SAVEPOINT damaged_restore")
            db.execute("UPDATE operation_receipts SET details='{}' WHERE id=?", (restored["receipt_id"],))
            with pytest.raises(WikiError, match="incompatible"):
                protocols.require_registration(db)
            db.execute("ROLLBACK TO damaged_restore")
            db.execute("RELEASE damaged_restore")
            db.execute("BEGIN IMMEDIATE")
            payload = db.execute("SELECT after_state FROM change_management WHERE change_id=?", (added["change_id"],)).fetchone()[0]
            for location in ("history", "trash"):
                if location == "trash":
                    db.execute("UPDATE change_management SET before_state='null',after_state='null'")
                    db.execute("INSERT INTO app_trash(trash_id,path,management) VALUES('old',?,?)", (path, payload))
                db.execute("SAVEPOINT damaged")
                db.execute("UPDATE wiki_protocols SET version=3 WHERE name='registration_config'")
                with pytest.raises(WikiError, match="incompatible"):
                    protocols.require_registration(db)
                db.execute("ROLLBACK TO damaged")
                if location == "history":
                    db.execute("""UPDATE change_management SET after_state=json_set(after_state,'$.metadata',
                        CAST(json_set(json_extract(after_state,'$.metadata'),'$.source_ownership.roles',42) AS TEXT))
                        WHERE change_id=?""", (added["change_id"],))
                else:
                    db.execute("""UPDATE app_trash SET management=json_set(management,'$.metadata',
                        CAST(json_set(json_extract(management,'$.metadata'),'$.source_ownership.roles',42) AS TEXT))""")
                with pytest.raises(WikiError, match="ownership"):
                    protocols.require_registration(db)
                db.execute("ROLLBACK TO damaged")
                db.execute("RELEASE damaged")
            db.rollback()
        with monkeypatch.context() as fault:
            fault.setattr(WikiHistory, "settle_restore", lambda *args, **kwargs: False)
            with pytest.raises(WikiError, match="awaits verification"):
                history.restore(added["change_id"], restored["revision"], "after", "human")
            store.refresh()
            with pytest.raises(ValueError, match="unfinished writes"):
                export_account(config, user, tmp_path / "pending.zip", home=home)
        history.recover()
        assert len(store.read(path)["metadata"]["source_refs"]) == 1
        independent, raw = "independent.md", b"# Created document"
        first = history.write(independent, raw, None, "human", "Separate creation")
        history.write(independent, None, first["revision"], "human", "Remove")
        reason = history_restore.selection_reason(first["change_id"], "after")

        def interrupt(*args, **kwargs):
            raise RuntimeError("Interrupted before settling ordinary save")

        with monkeypatch.context() as fault:
            fault.setattr(history, "status", interrupt)
            with pytest.raises(RuntimeError, match="before settling ordinary save"):
                history.write(independent, raw, None, "human", reason)
        pending = history.history(independent)["items"][0]["id"]
        with store.connect() as db:
            receipt = db.execute("SELECT id,doc_id,operation,details FROM operation_receipts WHERE change_id=?",
                                 (pending,)).fetchone()
            assert receipt["operation"] == "save"
        history.recover()
        assert history.history(independent)["items"][0]["status"] == "applied"
        assert store.read(independent)["id"] == receipt["doc_id"]
        with store.connect() as db:
            receipts = [tuple(row) for row in db.execute("SELECT * FROM operation_receipts WHERE operation='restore' ORDER BY rowid")]
            assert len(receipts) == 2
        archive = tmp_path / "account.zip"
        export_account(config, user, archive, home=home)
        with store.connect() as db:
            db.execute("UPDATE managed_notes SET metadata=json_set(metadata,'$.source_ownership.roles',42) WHERE path=?", (path,))
        with pytest.raises(WikiError, match="ownership"):
            inspect_wiki(state)
    finally:
        registry.close()
    restored_config = import_account(archive, home=tmp_path / "target")
    for name, value in restored_config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry = WikiRegistry()
    try:
        store = registry.store(user)
        with store.connect() as db:
            assert protocols.require_registration(db) == 5
            assert receipts == [tuple(row) for row in db.execute(
                "SELECT * FROM operation_receipts WHERE operation='restore' ORDER BY rowid")]
            actual = db.execute("SELECT id,doc_id,operation,details FROM operation_receipts WHERE change_id=?",
                                (pending,)).fetchone()
            assert tuple(actual) == tuple(receipt)
        assert store.read(independent)["id"] == receipt["doc_id"]
        organize(store, [])
        assert not store.read(path)["metadata"]["source_refs"]
        assert store.path(path).read_text().endswith(manual)
    finally:
        registry.close()


async def test_job_command_note_survives_transfer_and_is_verified(transferable_wiki, tmp_path, monkeypatch):
    from server.wiki.jobs import WikiJobs
    from server.wiki.store import WikiError
    from server.wiki.tasks import WikiTask

    home, config, owner, _, state, _ = transferable_wiki
    user = owner["id"]
    registry = WikiRegistry()
    try:
        store = registry.store(user)
        jobs = WikiJobs(user, store=store, registration=registry.config(user))
        task = WikiTask("session", user, "reader", "maintain", "/wiki维护 original.md\n保留标题")
        for key in ("legacy", "note"):
            job = jobs.maintain(key, "", "organize", ["original.md"], None, [], "human")
            jobs.update(job["id"], status="completed")
        payload = jobs.get(job["id"])["payload"]
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            raw = jobs.encode_payload(db, payload, task)
            db.execute("UPDATE jobs SET payload=?,payload_hash=? WHERE id=?",
                       (raw, hashlib.sha256(raw.encode()).hexdigest(), job["id"]))
            db.commit()
        archive = tmp_path / "account.zip"
        export_account(config, user, archive, home=home)
        with store.connect() as db:
            db.execute("UPDATE jobs SET payload=json_set(payload,'$.command_note',42) WHERE id=?", (job["id"],))
            db.commit()
        with pytest.raises(WikiError, match="command_note"):
            jobs.get(job["id"])
        with pytest.raises(WikiError, match="command_note"):
            inspect_wiki(state)
    finally:
        registry.close()
    restored = import_account(archive, home=tmp_path / "target")
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    registry = WikiRegistry()
    try:
        copied = WikiJobs(user, store=registry.store(user), registration=registry.config(user))
        assert copied.get(job["id"])["payload"]["command_note"] == "保留标题"
        with copied.store.connect() as db:
            legacy = db.execute("SELECT id FROM jobs WHERE request_key='legacy'").fetchone()[0]
        assert "command_note" not in copied.get(legacy)["payload"]
    finally:
        registry.close()


def _rewrite_manifest(archive: Path, target: Path, mutate) -> None:
    import json

    with zipfile.ZipFile(archive) as package:
        contents = {name: package.read(name) for name in package.namelist()}
    manifest = json.loads(contents["manifest.json"])
    mutate(manifest, contents)
    contents["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(target, "w") as package:
        for name, data in contents.items():
            package.writestr(name, data)


@pytest.mark.parametrize("wiki_value", [None, {}, "invalid", []])
async def test_import_rejects_empty_or_invalid_wiki_manifest_with_undeclared_wiki_files(
    transferable_wiki, tmp_path, wiki_value,
):
    home, config, owner, _, _, _ = transferable_wiki
    archive = tmp_path / "source.zip"
    export_account(config, owner["id"], archive, home=home)
    tampered = tmp_path / "tampered.zip"
    _rewrite_manifest(archive, tampered, lambda manifest, _contents: manifest.__setitem__("wiki", wiki_value))
    destination = tmp_path / "target"
    with pytest.raises(ValueError, match="Wiki"):
        import_account(tampered, home=destination)
    assert not destination.exists()


async def test_import_rejects_undeclared_wiki_files_in_default_wiki_dir(transferable_wiki, tmp_path, monkeypatch):
    home, config, owner, _, state, _ = transferable_wiki
    default_wiki = Path(config.wiki_dir)
    default_wiki.mkdir(parents=True, exist_ok=True)
    archive = tmp_path / "source.zip"
    export_account(config, owner["id"], archive, home=home)
    account_wiki_rel = state.relative_to(home).as_posix()
    default_wiki_rel = default_wiki.relative_to(home).as_posix()
    tampered = tmp_path / "tampered-default.zip"

    def move_to_default_and_clear(manifest, contents):
        manifest["wiki"] = None
        new_entries = {}
        for name, meta in list(manifest["entries"].items()):
            if name == account_wiki_rel or name.startswith(account_wiki_rel + "/"):
                suffix = name[len(account_wiki_rel):]
                target_name = default_wiki_rel + suffix
                new_entries[target_name] = meta
                if "files/" + name in contents:
                    contents["files/" + target_name] = contents.pop("files/" + name)
            else:
                new_entries[name] = meta
        manifest["entries"] = new_entries
        parent = Path(default_wiki_rel).parent.as_posix()
        if parent != "." and parent not in manifest["entries"]:
            manifest["entries"][parent] = {"kind": "directory", "mode": 0o700}
        if default_wiki_rel not in manifest["roots"]:
            manifest["roots"].append(default_wiki_rel)

    _rewrite_manifest(archive, tampered, move_to_default_and_clear)
    destination = tmp_path / "target"
    with pytest.raises(ValueError, match="Wiki"):
        import_account(tampered, home=destination)
    assert not destination.exists()


async def test_export_excludes_wiki_journal_and_config_lock_and_import_rejects_wiki_sidecars(
    transferable_wiki, tmp_path,
):
    home, config, owner, _, state, _ = transferable_wiki
    # An empty rollback journal does not trigger hot-journal recovery on mode=ro
    # while still verifying _copy_source's exclusion list.
    (state / "index.sqlite3-journal").write_bytes(b"")
    (state / "config.lock").write_bytes(b"")
    archive = tmp_path / "source.zip"
    export_account(config, owner["id"], archive, home=home)
    wiki_rel = state.relative_to(home).as_posix()
    with zipfile.ZipFile(archive) as package:
        names = set(package.namelist())
    assert f"files/{wiki_rel}/index.sqlite3-journal" not in names
    assert f"files/{wiki_rel}/config.lock" not in names

    tampered = tmp_path / "with-sidecar.zip"
    sidecar_rel = f"{wiki_rel}/index.sqlite3-wal"
    raw = b"wal-bytes"

    def inject_sidecar(manifest, contents):
        manifest["entries"][sidecar_rel] = {
            "kind": "file", "mode": 0o600, "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        contents["files/" + sidecar_rel] = raw

    _rewrite_manifest(archive, tampered, inject_sidecar)
    destination = tmp_path / "target"
    with pytest.raises(ValueError, match="sidecar"):
        import_account(tampered, home=destination)
    assert not destination.exists()


async def test_cross_home_transfer_rebinds_path_reservations_and_allows_retry_and_readmit(
    transferable_wiki, tmp_path, monkeypatch,
):
    from server.storage_verification import verify_wiki
    from server.wiki import grants, schema
    from server.wiki.jobs import WikiJobs
    from server.wiki.store import WikiError

    home, config, owner, _, state, _ = transferable_wiki
    user = owner["id"]
    registry = WikiRegistry()
    try:
        store = registry.store(user)
        jobs = WikiJobs(user, store=store, registration=registry.config(user))
        job = jobs.maintain(
            "reserve-retry", "", "create page", [], None, [], "human",
            creation={"purpose": "requested_knowledge_page", "paths": ["Library/created.md"]},
        )
        failed = jobs.update(job["id"], status="failed", error="transient error")
        readmit_job = jobs.maintain(
            "reserve-readmit", "", "create another", [], None, [], "human",
            creation={"purpose": "requested_knowledge_page", "paths": ["Library/readmit.md"]},
        )
        jobs.update(readmit_job["id"], status="cancelled")
        jobs.release_unused(failed["id"])
        await jobs.settle_cancelled(readmit_job["id"], None)
        with store.connect() as db:
            res_before = {r["id"]: dict(r) for r in db.execute("SELECT * FROM wiki_path_reservations")}
        assert len(res_before) == 2
        assert all(r["state"] == "released" for r in res_before.values())
    finally:
        registry.close()

    archive = tmp_path / "account.zip"
    export_account(config, user, archive, home=home)
    target_home = tmp_path / "target"
    restored = import_account(archive, home=target_home)
    for name, value in restored.model_dump().items():
        monkeypatch.setattr(settings, name, value)

    registry = WikiRegistry()
    try:
        copied_store = registry.store(user)
        copied_config = registry.config(user)
        assert copied_store.root == target_home / "vault"
        with closing(sqlite3.connect(copied_store.db_path)) as db:
            db.row_factory = sqlite3.Row
            assert verify_wiki(db, copied_config) == schema.VERSION
            db.execute("PRAGMA recursive_triggers=ON")
            rows = list(db.execute("SELECT id, path, path_key FROM wiki_path_reservations"))
            assert len(rows) == 2
            for _rid, path, path_key in rows:
                assert path_key == grants.reservation_path_key(copied_store.root, path)
                assert str(home) not in path_key
            # Immutability trigger must still reject updating path_key directly.
            with pytest.raises(sqlite3.IntegrityError, match="Invalid Wiki reservation transition"):
                db.execute("UPDATE wiki_path_reservations SET path_key='tampered'")

        copied_jobs = WikiJobs(user, store=copied_store, registration=copied_config)
        # Re-admit historical failed job under rotated generation (reacquires reservation under target path_key).
        readmitted_failed = copied_jobs.readmit(
            failed["id"], [],
            creation={"purpose": "requested_knowledge_page", "paths": ["Library/created.md"]},
        )
        assert readmitted_failed["status"] == "queued"
        # A new job cannot reserve the same logical path on the target home.
        with pytest.raises(WikiError) as conflict:
            copied_jobs.maintain(
                "duplicate-path", "", "compete", [], None, [], "human",
                creation={"purpose": "requested_knowledge_page", "paths": ["Library/created.md"]},
            )
        assert conflict.value.status == 409
        # Failing and retrying the migrated job succeeds under the rebound path_key.
        copied_jobs.update(failed["id"], status="failed", error="retry check")
        copied_jobs.release_unused(failed["id"])
        retried = copied_jobs.retry(failed["id"])
        assert retried["status"] == "queued"
        # Re-admit historical cancelled job also succeeds under rotated generation.
        readmitted = copied_jobs.readmit(
            readmit_job["id"], [],
            creation={"purpose": "requested_knowledge_page", "paths": ["Library/readmit.md"]},
        )
        assert readmitted["status"] == "queued"
    finally:
        registry.close()
