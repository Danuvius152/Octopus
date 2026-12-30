"""Offline Wiki copying preserves proofs and rebinds only current local identity."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from ..storage_verification import _reader, verify_wiki
from . import (
    app_trash,
    grants,
    history_restore,
    job_events,
    origins,
    protocols,
)
from . import store as document_storage
from .event_inbox import read_state
from .store import WikiError, WikiStore, file_revision, observation_stamp, stat_revision


def _within(root: Path, name: str) -> Path:
    path = root / name
    if Path(name).is_absolute() or ".." in Path(name).parts or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Wiki contains a path outside its declared vault")
    return path


def _verified_revision(path: Path, metrics: set[Path] | None, staging: Path | None) -> str:
    try:
        if staging is None:
            return file_revision(path)
        # Verify the physical spelling relative to the private directory,
        # preserving the no-symlink checks on all names below it.
        # The importer supplies a pinned /proc/self/fd directory alias.
        fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return file_revision(path.relative_to(staging), dir_fd=fd)
        finally:
            os.close(fd)
    except WikiError as error:
        # Verification precedes the account copier's link checks. Diagnose
        # using the source installation, without opening the redirect.
        if metrics and path.resolve() in metrics:
            raise ValueError("Account link targets instance metrics") from error
        raise ValueError("Wiki file cannot be verified for account transfer") from error


def _stable(db: sqlite3.Connection, registration: dict, root: Path, state: Path, *, staging: Path | None = None,
            application_data: dict[str, Path] | None = None, metrics: set[Path] | None = None) -> None:
    source = staging is None
    # Job payloads (including optional command_note) are verified on both sides
    # and copied verbatim. No task text is a local path to rebind.
    verify_wiki(db, registration)
    reception = read_state(db, registration["root"], registration["vault_id"])
    pending = (reception["received_seq"] != reception["applied_seq"] or reception["armed_epoch"] or reception["uncertain"]
               or db.execute("SELECT 1 FROM filesystem_recoveries WHERE phase<>'complete' LIMIT 1").fetchone()
               or db.execute("SELECT 1 FROM changes WHERE status='prepared' LIMIT 1").fetchone()
               or db.execute("SELECT 1 FROM jobs WHERE status IN ('queued','running','interrupted') LIMIT 1").fetchone()
               or db.execute("SELECT 1 FROM wiki_job_state WHERE settlement_phase='pending' LIMIT 1").fetchone())
    if pending or protocols.external_pending(state) or protocols.require_store_reader(db):
        raise ValueError("Wiki has unfinished writes or filesystem reception; settle them on the source before exporting")
    for binding in db.execute("SELECT * FROM app_trash WHERE document_id IS NOT NULL"):
        data = root.parent.parent.parent
        app_id = registration.get("app_id")
        if (not app_id or root.parent.parent.name != "vaults" or root.name != "repo"
                or application_data is not None and application_data.get(app_id) != data):
            raise ValueError("Wiki trash is outside the registered application's data")
        try:
            item = app_trash.snapshot(data / "trash" / root.parent.name, binding["trash_id"], staging=staging)
            app_trash.check_binding(binding, item)
        except (WikiError, KeyError, TypeError, ValueError) as error:
            raise ValueError("Wiki trash binding cannot be verified against application data") from error
        if not db.execute("SELECT 1 FROM document_identities WHERE id=?", (binding["document_id"],)).fetchone():
            raise ValueError("Wiki trash binding refers to a missing identity")
    for row in db.execute("SELECT path,revision,json_extract(metadata,'$.resource_error'),json_extract(metadata,'$.revision_kind') FROM documents"):
        path = _within(root, row[0])
        # This projection explicitly has no accepted current revision. Archive
        # manifests verify the actual bytes independently; don't make a retained
        # oversized original or an empty error projection unportable.
        rejected = path.is_file() and row[2] == "document_too_large" and path.stat().st_size > document_storage.MAX_DOCUMENT_BYTES
        if not path.is_file():
            raise ValueError("Wiki content requires source reconciliation before exporting")
        if rejected:
            continue
        if row[3] == "stat" and path.suffix.lower() == ".pdf":
            # Import already verified the manifest's original bytes. New local
            # stats cannot certify the source revision; rebind invalidates the
            # projection so the ordinary refresh rebuilds it before use.
            if not source:
                continue
            current = stat_revision(path.stat())
        else:
            current = _verified_revision(path, metrics, staging)
        if current != row[1]:
            raise ValueError("Wiki content requires source reconciliation before exporting")
    if source:
        for path, key in db.execute("SELECT path,file_key FROM document_identities WHERE path IS NOT NULL"):
            target = _within(root, path)
            if not target.is_file() or key != WikiStore.file_key(target.stat()):
                raise ValueError("Wiki file identity requires source reconciliation before exporting")
    for row in db.execute("""SELECT c.before_hash,c.after_hash,r.before_available,r.after_available
        FROM changes c JOIN change_retention r ON r.change_id=c.id"""):
        for digest, available in ((row[0], row[2]), (row[1], row[3])):
            if digest and available:
                if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                    raise ValueError("Wiki history contains an invalid blob identity")
                blob = state / "blobs" / digest
                if not blob.is_file() or _verified_revision(blob, metrics, staging) != digest:
                    raise ValueError("Wiki history contains a missing or corrupted retained blob")


def inspect_wiki(state: Path, *, application_data: dict[str, Path] | None = None, metrics: set[Path] | None = None) -> dict:
    """Read-only source admission; no recovery or key/ledger creation."""
    registration = protocols.read_registration(state)
    with _reader(state / "index.sqlite3") as db:
        _stable(db, registration, Path(registration["root"]), state, application_data=application_data,
                metrics=metrics)
    return registration


def transfer_creation_identities(db: sqlite3.Connection, root: Path, *, exporting: bool) -> None:
    """Carry the applied creation evidence needed for binding and dispatch.

    Both writes are private. Export verifies the live source against its last
    trusted observation in the backup. Import sees only the verified copy and
    replaces that observation with the local one before publication.
    """
    candidates = db.execute("""SELECT p.change_id,p.document_id,p.path,p.output_revision,p.job_id,p.id
        FROM wiki_path_reservations p
        JOIN document_identities i ON i.id=p.document_id AND i.path=p.path
        JOIN documents d ON d.id=i.id AND d.path=p.path AND d.revision=p.output_revision
        WHERE p.state IN ('prepared','blocked') OR (p.state='bound' AND p.purpose='framework_material')""")
    for change_id, doc_id, path, digest, job_id, reservation in candidates:
        receipt = db.execute(history_restore.CREATION_RECEIPTS + """
            AND c.id=? AND c.status='applied' AND r.doc_id=? AND r.path=? AND r.output_revision=?
            AND r.job_id=? AND json_extract(r.details,'$.creation_reservation_id')=?""",
            (change_id, doc_id, path, digest, job_id, reservation)).fetchone()
        if receipt is None or (original := history_restore.decode_creation(receipt)) is None:
            continue
        state, identity = origins.current(db, doc_id)
        local = list(observation_stamp(_within(root, path).stat(follow_symlinks=False)))
        previous = history_restore.creation_stamp(receipt, original, identity)
        if exporting:
            # A same-byte replacement must not regain trust on a later transfer.
            if previous != local:
                if identity is not None:
                    origins.put(db, doc_id, state)
                continue
        elif identity is None or previous is None:
            continue
        observation = {"change_id": change_id, "receipt_id": receipt["receipt_id"], "revision": digest,
                       "original": original, "local": local}
        origins.put(db, doc_id, state, local_creation=observation)


def rebind_wiki(staging: Path, home: Path, source_home: Path, registration: dict, target_state: Path,
                *, application_data: dict[str, Path]) -> None:
    """Rebind a private copy without rewriting immutable historical evidence."""
    def relative(value: Path) -> Path:
        path = value.relative_to(source_home)
        if path == Path(".") or ".." in path.parts:
            raise ValueError("Wiki binding is outside the selected home layout")
        return path

    state = staging / target_state.relative_to(home)
    root_relative = relative(Path(registration["root"]))
    root = staging / root_relative
    stored = protocols.read_registration(state, require_root=False)
    if stored != registration:
        raise ValueError("Wiki registration differs from the archive's declared binding")
    marker = root / ".octopus-vault"
    if marker.is_symlink() or (marker.exists() and marker.read_text().strip() != str(source_home / target_state.relative_to(home))):
        raise ValueError("Wiki vault belongs to another authoritative state")
    with _reader(state / "index.sqlite3") as db:
        _stable(db, registration, root, state, staging=staging, application_data=application_data)
    restored = registration | {"root": str(home / root_relative), "registration_generation": uuid.uuid4().hex}
    with closing(sqlite3.connect(state / "index.sqlite3")) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA recursive_triggers=ON")
        db.execute("BEGIN IMMEDIATE")
        source_root = Path(registration["root"])
        target_root = Path(restored["root"])
        reservations = db.execute("SELECT id, path, path_key FROM wiki_path_reservations").fetchall()
        for row in reservations:
            expected_source = grants.reservation_path_key(source_root, row["path"])
            if row["path_key"] != expected_source:
                raise ValueError("Wiki path reservation belongs to another vault root")
        if reservations and restored["root"] != registration["root"]:
            rebound = [
                (grants.reservation_path_key(target_root, row["path"]), row["id"])
                for row in reservations
            ]
            db.execute("DROP TRIGGER wiki_reservation_transition")
            db.executemany("UPDATE wiki_path_reservations SET path_key=? WHERE id=?", rebound)
            db.execute(grants.TRIGGERS["wiki_reservation_transition"])
        db.execute("UPDATE filesystem_state SET root=? WHERE singleton=1", (restored["root"],))
        transfer_creation_identities(db, root, exporting=False)
        for identifier, path in db.execute("SELECT id,path FROM document_identities WHERE path IS NOT NULL").fetchall():
            target = _within(root, path)
            if target.is_file():
                db.execute("UPDATE document_identities SET file_key=? WHERE id=?", (WikiStore.file_key(target.stat()), identifier))
        # Original targets were excluded by the account contract. Record that
        # fact through the existing acknowledgement owner, never replay them.
        for event, subscriber in db.execute("SELECT event_id,subscriber_id FROM wiki_job_deliveries WHERE acknowledged=0").fetchall():
            job_events.acknowledge(db, event, subscriber, "unavailable")
        db.execute("UPDATE documents SET signature=''")
        db.execute("UPDATE index_state SET checked_at=NULL")
        verify_wiki(db, restored)
    (state / "config.json").write_text(json.dumps(restored, ensure_ascii=False))
    marker.write_text(str(target_state))
