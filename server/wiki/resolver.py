"""Connection-local indexed resolution of already parsed references."""

import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from . import format
from .extract import TEXT_SUFFIXES
from .links import AnchorProjection, HTMLAnchors, anchor_status, note_name
from .references import candidate_keys, uid_key


@dataclass(frozen=True)
class Resolution:
    target: str | None
    status: str
    keys: tuple[tuple[str, str], ...]


class TargetDocuments:
    """Narrow rows and anchor facts owned by one operation's connection."""

    def __init__(self, db):
        self.db = db
        self.rows = {}
        self.projections = {}

    def document(self, target):
        if target not in self.rows:
            self.rows[target] = self.db.execute("SELECT id,path,revision FROM documents WHERE id=?", (target,)).fetchone()
        return self.rows[target]

    def remember_parse(self, row, parsed):
        # HTML fragments belong to original attributes, never to the text
        # parsed for outgoing references. Load them only on demand.
        key = row["id"], row["revision"]
        if key not in self.projections and not row["path"].lower().endswith((".html", ".htm")):
            self.projections[key] = None if row["quality"] == "error" else AnchorProjection.from_parsed(parsed)

    def anchors(self, row):
        key = row["id"], row["revision"]
        if key not in self.projections:
            html = row["path"].lower().endswith((".html", ".htm"))
            field = "json_extract(metadata,'$.html_anchors.names')" if html else "text"
            quality, value = self.db.execute(f"SELECT quality,{field} FROM documents WHERE id=?",
                                             (row["id"],)).fetchone()
            if quality == "error" or value is None:
                self.projections[key] = None
            elif html:
                self.projections[key] = HTMLAnchors(frozenset(json.loads(value)))
            else:
                self.projections[key] = AnchorProjection.from_parsed(format.parse(value))
        return self.projections[key]


def initialize(db):
    missing = db.execute("SELECT 1 FROM sqlite_master WHERE name='wiki_lookup_names'").fetchone() is None
    db.execute("""CREATE TABLE IF NOT EXISTS wiki_lookup_names(
        namespace TEXT NOT NULL,key TEXT NOT NULL,doc_id TEXT NOT NULL,
        PRIMARY KEY(namespace,key,doc_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS wiki_lookup_document ON wiki_lookup_names(doc_id)")
    db.execute("""CREATE TRIGGER IF NOT EXISTS wiki_lookup_delete AFTER DELETE ON documents
        BEGIN DELETE FROM wiki_lookup_names WHERE doc_id=old.id; END""")
    return missing


def names(row, metadata):
    result = {("path", row["path"]), ("name", note_name(row["path"])), ("name", row["title"])}
    for source in (json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"], metadata):
        result.update(("name", value) for value in source.get("aliases", []) if isinstance(value, str))
    return result


def index(db, row, metadata):
    previous = {(item[0], item[1]) for item in db.execute("SELECT namespace,key FROM wiki_lookup_names WHERE doc_id=?", (row["id"],))}
    current = names(row, metadata)
    db.execute("DELETE FROM wiki_lookup_names WHERE doc_id=?", (row["id"],))
    db.executemany("INSERT INTO wiki_lookup_names VALUES(?,?,?)", [(namespace, key, row["id"]) for namespace, key in current])
    return previous | current


def resolve(db: Any, reference: Any, parent: str, *, source_doc: str | None = None, overlay: dict[str, Any] | None = None,
            check_anchor: bool = True, documents: TargetDocuments | None = None) -> Resolution:
    """Resolve indexed identities, loading anchor facts only for fragments."""
    keys = candidate_keys(reference, parent, source_doc)
    if reference.namespace == "external":
        return Resolution(None, "external", keys)
    if reference.namespace in {"unknown", "invalid"}:
        return Resolution(None, reference.diagnostic or reference.namespace, keys)
    overlay_id = overlay["id"] if overlay is not None else None
    overlay_names = names(overlay, overlay["metadata"]) if overlay is not None else set()
    overlay_uid = uid_key(overlay["metadata"].get("uid")) if overlay is not None else None
    selected: list[str] = []
    for namespace, key in keys:
        if namespace == "doc":
            targets = [item[0] for item in db.execute("SELECT id FROM document_identities WHERE id=?", (key,))]
            if overlay_id == key:
                targets = [key]
        elif namespace == "uid":
            targets = [item[0] for item in db.execute("SELECT doc_id FROM uid_aliases WHERE uid=?", (key,))]
            if not targets and overlay_uid == key:
                competing = db.execute("SELECT 1 FROM wiki_uid_claims WHERE uid=? AND doc_id<>? LIMIT 1",
                                       (key, overlay_id)).fetchone()
                if competing is None:
                    targets = [overlay_id]
        else:
            targets = [item[0] for item in db.execute("SELECT doc_id FROM wiki_lookup_names WHERE namespace=? AND key=?", (namespace, key)) if item[0] != overlay_id]
            if (namespace, key) in overlay_names:
                targets.append(overlay_id)
        if reference.identities:
            # Every explicit identity must resolve and agree; never fall back
            # to a display path or a later successful identity.
            if len(targets) != 1:
                return Resolution(None, "identity_conflict" if selected else "unresolved", keys)
            selected.extend(targets)
            continue
        if len(targets) > 1:
            return Resolution(None, "ambiguous", keys)
        if targets:
            selected = targets
            break
    if len(set(selected)) > 1:
        return Resolution(None, "identity_conflict", keys)
    target = selected[0] if selected else None
    if target is None:
        return Resolution(None, "unresolved", keys)
    documents = documents if documents is not None else TargetDocuments(db)
    current = overlay if target == overlay_id else documents.document(target)
    if current is None:
        return Resolution(target, "missing", keys)
    if check_anchor and reference.fragment and reference.relation in {"wikilink", "markdown_link"}:
        if PurePosixPath(current["path"]).suffix.lower() not in TEXT_SUFFIXES:
            return Resolution(target, "missing_anchor", keys)
        # Candidate facts belong to that candidate, never the indexed directory.
        if target == overlay_id:
            status = anchor_status(current["text"], reference.fragment)
        else:
            anchors = documents.anchors(current)
            status = "version_unknown" if anchors is None else anchors.status(reference.fragment)
        if status != "resolved":
            return Resolution(target, status, keys)
    return Resolution(target, "resolved", keys)
