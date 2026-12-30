"""Source rechecks are durable operation facts, not another article version."""

import json
import re

from . import extract, source_bindings
from .maintenance_contract import digest

REVIEW_STATUSES = frozenset({"changed", "missing", "unknown", "version_unknown"})


def extraction(path, metadata):
    """Only the extraction rules survive a move or registration change."""
    if path and path.lower().endswith((".html", ".htm")):
        return digest(extract.versions(path, metadata))
    return None


def prepare(store, document, requested, task, owner):
    from .store import WikiError
    from .tasks import tasks

    with store.connect() as db:
        observation = source_bindings.current(db, document["id"])
    if observation is None or observation["revision"] != document["revision"]:
        raise source_bindings.unavailable("current source observation is not settled")
    checks, seen = [], set()
    versions = {document["id"]: document["text_revision"]}
    for check in requested:
        source = tasks.require_source_read(task, store, check.model_dump(), confirming=True)
        target = source.document
        if source.extraction and not owner and (task is None or not task.job_id):
            raise WikiError("HTML confirmation requires the account owner or assigned worker", 403)
        matched = [entry for entry in observation["entries"]
                   if entry["reference"]["relation"] == "derived_from"
                   and entry["reference"]["raw_resource"] == check.resource]
        if check.occurrence is not None:
            matched = [entry for entry in matched if entry["occurrence_id"] == check.occurrence]
        original = check.original_location
        if original is None and not source.extraction and len(matched) > 1:
            original = check.location
        if original is not None:
            matched = [entry for entry in matched if entry["reference"]["fragment"] == original]
        if len(matched) != 1 or matched[0]["ordinal"] in seen:
            raise WikiError("Select one original occurrence or original_location for each dependency", 422)
        entry = matched[0]
        seen.add(entry["ordinal"])
        if versions.setdefault(target["id"], target["text_revision"]) != target["text_revision"]:
            raise WikiError("Source changed during confirmation", 409)
        checks.append({"ordinal": entry["ordinal"], "occurrence": entry["occurrence_id"],
                       "binding": entry["binding_id"], "doc": target["id"],
                       "revision": target["revision"], "location": check.location,
                       **({"extraction": source.extraction} if source.extraction else {})})
    return {"observation": observation["id"], "checks": checks}, versions


def _bound(db, doc_id, check):
    return db.execute("""SELECT 1 FROM source_bindings
        WHERE id=? AND source_doc=? AND policy='bound' AND target_doc=?""",
        (check["binding"], doc_id, check["doc"])).fetchone() is not None


def validate(db, store, document, confirmation, versions):
    """Last check inside the receipt transaction, while History still owns the vault."""
    from .store import WikiError

    head = db.execute("SELECT observation_id,pending_plan FROM source_binding_head WHERE source_doc=?",
                      (document["id"],)).fetchone()
    if not head or head["pending_plan"] or head["observation_id"] != confirmation["observation"]:
        raise WikiError("Article dependencies changed during confirmation", 409)
    for check in confirmation["checks"]:
        if not _bound(db, document["id"], check):
            raise WikiError("Confirm an existing direct dependency; it cannot be rebound", 422)
    if any("extraction" in check for check in confirmation["checks"]):
        from . import protocols

        # Advance the registered reader requirement atomically with the first
        # extraction-bound receipt. An old reader would silently ignore it.
        protocols.advance_registration(db, protocols.EXTRACTION_RECEIPTS)
    validate_versions(db, store, versions)


def validate_versions(db, store, versions):
    """Confirm both the indexed identity and the live bytes at receipt commit."""
    from .store import WikiError, read_regular_document, revision

    for identifier, version in versions.items():
        row = db.execute("""SELECT d.id,d.path,d.revision,d.quality,d.metadata,i.file_key FROM documents d
            JOIN document_identities i ON i.id=d.id AND i.path=d.path WHERE d.id=?""", (identifier,)).fetchone()
        metadata = json.loads(row["metadata"]) if row else {}
        if (not row or not extract.current(row["path"], metadata)
                or store.text_version(row, metadata).get("text_revision") != version):
            raise WikiError("Document text changed during confirmation", 409)
        try:
            path = store.path(row["path"])
            raw, opened = read_regular_document(path, label=row["path"])
            current_key = store.file_key(opened)
        except OSError as exc:
            raise WikiError("Document unavailable during confirmation", 409) from exc
        if current_key != row["file_key"] or revision(raw) != row["revision"]:
            raise WikiError("Document changed during confirmation", 409)


# Verify the observation as it was recorded, including after a move or edit.
# Current reads additionally restrict which of these facts may still apply.
_RECEIPTS = """
    FROM operation_receipts r LEFT JOIN source_binding_observations o
    ON o.id=CASE WHEN json_valid(r.details) THEN json_extract(r.details,'$.source_confirmation.observation') END
    AND o.source_doc=r.doc_id AND o.revision=r.input_revision AND o.revision=r.output_revision"""


def decode(db, doc_id, details, observation, occurrences):
    """Legacy receipts may omit the confirmation or the extraction digest."""
    try:
        payload = json.loads(details)
        if isinstance(payload, dict) and "source_confirmation" not in payload:
            return None  # Earlier confirmations rewrote source metadata.
        confirmation = payload["source_confirmation"]
        if not isinstance(confirmation["observation"], str) or confirmation["observation"] != observation:
            raise ValueError("invalid source observation")
        entries = json.loads(occurrences)
        checks = confirmation["checks"]
        if not isinstance(checks, list) or not checks:
            raise ValueError("invalid source checks")
        seen = set()
        for check in checks:
            ordinal = check["ordinal"]
            if type(ordinal) is not int or ordinal < 0 or ordinal in seen:
                raise ValueError("invalid source ordinal")
            seen.add(ordinal)
            entry = entries[ordinal]
            if (not all(isinstance(check[key], str) and check[key] for key in ("occurrence", "binding", "doc"))
                    or not isinstance(check["revision"], str) or not isinstance(check["location"], str)
                    or entry["occurrence_id"] != check["occurrence"] or entry["binding_id"] != check["binding"]):
                raise ValueError("source check does not belong to this occurrence")
            # An unresolved observation can acquire its permanent target later.
            target = entry["target_doc"]
            matches_target = _bound(db, doc_id, check) if target is None else target == check["doc"]
            if not matches_target:
                raise ValueError("source check belongs to another target")
            # Old writers could persist an empty expected revision or match an
            # empty heading slug. Preserve those strings only as historical facts.
            if "extraction" in check and (not check["location"].strip()
                    or not re.fullmatch("[0-9a-f]{64}", check["revision"])
                    or not re.fullmatch("[0-9a-f]{64}", check["extraction"])):
                raise ValueError("invalid extraction-bound source check")
        return confirmation
    except (ValueError, TypeError, KeyError, IndexError, RecursionError) as error:
        raise source_bindings.unavailable("source confirmation is missing or incompatible") from error


def verify_receipts(db, protocol):
    from . import protocols

    rows = db.execute("SELECT r.doc_id,r.details,o.id,o.occurrences" + _RECEIPTS + " WHERE r.operation='confirm_sources'")
    for row in rows:
        confirmation = decode(db, *row)
        if protocol == 1 and confirmation and any("extraction" in check for check in confirmation["checks"]):
            raise protocols.unavailable()


def read(db, identifiers):
    """Latest checks for each current source occurrence, in the caller's snapshot."""
    if not identifiers:
        return {}
    rows = db.execute("SELECT r.id,r.doc_id,r.details,o.id,o.occurrences,h.observation_id" + _RECEIPTS + """
        JOIN documents d ON d.id=r.doc_id
        JOIN source_binding_head h ON h.source_doc=d.id
        WHERE r.doc_id IN (""" + ",".join("?" for _ in identifiers) + """)
        AND r.operation='confirm_sources' AND r.change_id IS NULL
        AND r.input_revision=d.revision AND r.output_revision=d.revision
        AND h.pending_plan IS NULL
        ORDER BY r.rowid DESC""", list(identifiers))
    result = {}
    for receipt, doc_id, details, observation, occurrences, current in rows:
        confirmation = decode(db, doc_id, details, observation, occurrences)
        if confirmation is None or observation != current:
            continue
        for check in confirmation["checks"]:
            result.setdefault((doc_id, check["ordinal"]), {
                "confirmed_revision": check["revision"],
                "confirmed_location": check["location"],
                "confirmation_receipt_id": receipt,
                **({"confirmed_extraction": check["extraction"]} if "extraction" in check else {}),
            })
    return result


def reviewed_revision(recorded, confirmation):
    """A legacy receipt without a usable location cannot prove a version."""
    if not confirmation or "confirmed_revision" not in confirmation:
        return recorded
    if not confirmation["confirmed_location"].strip():
        return None
    return confirmation["confirmed_revision"] or None


def status(policy, recorded, current, confirmation=None, *, path, metadata=None, quality=None):
    """Identity resolution still wins over a recorded or subsequently checked version."""
    from .store import is_maintainable_text

    if policy in {"external", "unknown"}:
        return policy
    if current is None:
        return "missing"
    if not path or not is_maintainable_text(path) or quality in {"error", "excluded"}:
        return "version_unknown"
    checked = reviewed_revision(recorded, confirmation)
    if not checked:
        return "version_unknown"
    metadata = metadata or {}
    rule = extraction(path, metadata)
    if checked != current or rule != (confirmation or {}).get("confirmed_extraction"):
        return "changed"
    return "changed" if rule and not extract.current(path, metadata) else "indexed"


def is_stale(reference):
    """Unavailable evidence invalidates both original and subsequently checked versions."""
    if reference.get("resource_error") or reference["status"] == "changed":
        return True
    return reference["status"] in {"missing", "version_unknown"} and (
        "confirmed_revision" in reference or bool(reference.get("revision")))
