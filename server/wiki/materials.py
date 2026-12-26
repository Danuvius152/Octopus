"""Rebuildable exact original-material hashes; current files decide reuse."""

import json
import os
import sqlite3
from typing import Any

from . import (
    extract as extraction_rules,
)
from . import (
    material_proof,
    origins,
    portable_metadata,
    search_index,
)
from .extract import SUPPORTED
from .formats import is_markdown_maintenance
from .sections import original_text
from .store import (
    WikiError,
    asset_reason,
    observation_stamp,
    read_regular_document,
    require_document_bytes,
    revision,
)


def initialize(db):
    missing = db.execute("SELECT 1 FROM sqlite_schema WHERE name='raw_materials'").fetchone() is None
    db.execute("""CREATE TABLE IF NOT EXISTS raw_materials (
      doc_id TEXT PRIMARY KEY,path TEXT NOT NULL,revision TEXT NOT NULL,
      original_hash TEXT NOT NULL,ownership TEXT NOT NULL
    )""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS raw_material_hash ON raw_materials(original_hash)"
    )
    db.execute("""CREATE TRIGGER IF NOT EXISTS raw_material_delete
      AFTER DELETE ON documents BEGIN
      DELETE FROM raw_materials WHERE doc_id=old.id; END""")
    return missing


def original(raw, owned):
    if owned is None:
        return raw
    try:
        return original_text(raw.decode("utf-8"), json.loads(owned)).encode("utf-8")
    except (UnicodeError, WikiError):
        # Human edits and untrusted control comments remain material bytes.
        return raw


def ownership(regions, encoded_origin):
    """A derived cache also depends on private proof changes, not just regions."""
    if encoded_origin is None:
        return regions or ""
    return json.dumps([2, regions or "", revision(encoded_origin.encode())])


def current_material(db, row, raw, regions, *, verify_history=False):
    """Only an unclaimed file can use the plain or managed-note fallback."""
    state = origins.get(db, row["id"])
    if state is None and verify_history:
        # Limit historical lookups to actual reuse candidates, not every
        # unclaimed file during a vault-wide projection rebuild.
        state, _ = material_proof.historical_preimage(db, row["id"], raw)
    if state is not None:
        return material_proof.reconstruct(state, row["id"], raw)
    return original(raw, regions)


def index(db, row, raw):
    if asset_reason(row["path"]):
        db.execute("DELETE FROM raw_materials WHERE doc_id=?", (row["id"],))
        return
    owned = db.execute(
        "SELECT regions FROM managed_notes WHERE path=?", (row["path"],)
    ).fetchone()
    regions = owned[0] if owned else None
    origin = db.execute("SELECT state FROM material_origins WHERE doc_id=?", (row["id"],)).fetchone()
    # Compute from the current bytes and proof on every read. Only the write
    # can be omitted; an unchanged revision alone cannot certify the proof.
    material = current_material(db, row, raw, regions)
    values = (
        row["id"], row["path"], row["revision"],
        revision(material) if material is not None else "unverified",
        ownership(regions, origin[0] if origin else None),
    )
    previous = db.execute("SELECT doc_id,path,revision,original_hash,ownership FROM raw_materials WHERE doc_id=?",
                          (row["id"],)).fetchone()
    if previous is not None and tuple(previous) == values:
        return
    db.execute(
        "INSERT OR REPLACE INTO raw_materials VALUES(?,?,?,?,?)",
        values,
    )


def find(store, raw, *, markdown_only=False):
    """Caller holds the writer lock. Recheck candidate bytes before reusing."""
    require_document_bytes(raw, "submitted material")
    store.synchronize()
    found = _find_current(store, raw, markdown_only=markdown_only)
    if found is not None:
        return found
    # A miss still needs compensation: an existing file can change through
    # an outside hardlink without notifying this vault's directory watches.
    store.refresh()
    return _find_current(store, raw, markdown_only=markdown_only)


def _matches_raw(db: sqlite3.Connection, row: sqlite3.Row, live: bytes, raw: bytes) -> bool:
    owned = db.execute(
        "SELECT regions FROM managed_notes WHERE path=?", (row["path"],)
    ).fetchone()
    return current_material(
        db, row, live, owned[0] if owned else None, verify_history=True,
    ) == raw


def _verified_snapshot(
    db: sqlite3.Connection,
    store: Any,
    candidate: sqlite3.Row,
    stat: os.stat_result,
    live_digest: str,
) -> sqlite3.Row | None:
    path = candidate["path"]
    row = db.execute("SELECT * FROM documents WHERE path=?", (path,)).fetchone()
    identity = db.execute(
        "SELECT id,file_key FROM document_identities WHERE path=?", (path,)
    ).fetchone()
    if (
        row is None
        or identity is None
        or row["id"] != candidate["doc_id"]
        or identity["id"] != candidate["doc_id"]
        or identity["file_key"] != store.file_key(stat)
        or row["revision"] != live_digest
        or row["signature"] != f"{stat.st_mtime_ns}:{stat.st_size}:v3"
    ):
        return None
    metadata = json.loads(row["metadata"])
    if (
        metadata.get("resource_error")
        or not extraction_rules.current(path, metadata)
        or metadata.get("metadata_validation_version") != portable_metadata.VERSION
    ):
        return None
    origin_state = origins.get(db, row["id"])
    if origin_state is not None and origin_state.get("revision") != live_digest:
        return None
    if not search_index.current(db, row):
        return None
    cat = db.execute("SELECT pending FROM catalog_state WHERE singleton=1").fetchone()
    if (
        (cat and cat[0])
        or db.execute("SELECT 1 FROM catalog_dirty LIMIT 1").fetchone() is not None
        or db.execute("SELECT 1 FROM wiki_uid_dirty LIMIT 1").fetchone() is not None
    ):
        return None
    return row


class _CandidateChanged(Exception):
    """Roll back the entire derived projection before checking another file."""


def _find_current(store, raw, *, markdown_only):
    with store.connect() as db:
        candidates = db.execute(
            "SELECT doc_id,path FROM raw_materials WHERE original_hash=? ORDER BY path",
            (revision(raw),),
        ).fetchall()
    for candidate in candidates:
        path = candidate["path"]
        if markdown_only and not is_markdown_maintenance(path):
            continue
        try:
            file_path = store.path(path)
            if not file_path.is_file() or file_path.suffix.lower() not in SUPPORTED:
                continue
            live, stat = read_regular_document(file_path, label=path)
            stamp = observation_stamp(stat)
            live_digest = revision(live)
            with store.connect() as db:
                row = _verified_snapshot(db, store, candidate, stat, live_digest)
                if row is not None and not _matches_raw(db, row, live, raw):
                    continue
            if row is None:
                with store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if observation_stamp(file_path.lstat()) != stamp:
                        continue
                    row = store._index(db, path, raw=live)
                    matched = (row["id"] == candidate["doc_id"] and live_digest == row["revision"]
                               and _matches_raw(db, row, live, raw))
                    if observation_stamp(file_path.lstat()) != stamp:
                        raise _CandidateChanged
                if not matched:
                    continue
            if observation_stamp(file_path.lstat()) == stamp:
                return store.public(row, raw=live)
        except (_CandidateChanged, FileNotFoundError, WikiError) as exc:
            if isinstance(exc, WikiError) and exc.status not in {404, 413}:
                raise
            continue
    return None
