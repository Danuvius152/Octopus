"""Exact file transfers between a registered Sapphire vault and its trash."""

import hashlib
import json
import os
import re
import stat
import uuid
from contextlib import ExitStack
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ..directory_cleanup import OPEN_DIRECTORY
from .store import WikiError, WikiStore, file_revision, open_wiki_file, revision


def conflict(detail):
    return WikiError(f"Application trash {detail}; original journal retained for reconciliation", 409)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{32}", value) is not None


def _audit_key() -> Ed25519PublicKey:
    # This host trust anchor belongs to the independent audit operator.
    # Neither an account export nor a receipt may provide its own key.
    path = Path("/etc/octopus/wiki-delete-audit.pub")
    for part in (path.parent, path):
        stat = part.stat(follow_symlinks=False)
        if part.is_symlink() or stat.st_uid != 0 or stat.st_mode & 0o022:
            raise conflict("audit trust anchor is not host controlled")
    if not path.is_file():
        raise conflict("audit trust anchor unavailable")
    return Ed25519PublicKey.from_public_bytes(bytes.fromhex(path.read_text(encoding="ascii")))


def verify_audit(record, signature):
    """Authenticate the original observer's terminal record, including on replay."""
    if not isinstance(record, dict) or not isinstance(signature, str):
        raise conflict("signed audit record required")
    try:
        data = b"octopus.wiki.delete.v1\n" + json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        _audit_key().verify(bytes.fromhex(signature), data)
    except (InvalidSignature, OSError, ValueError) as error:
        raise conflict("independent audit record could not be authenticated") from error


def verify_offline_intent(entry, state, registration):
    record = entry.get("offline_receipt")
    verify_audit(record, entry.get("audit_signature"))
    if (entry["reason"] != "delete" or len(entry["before"]) != 1
            or record.get("registration_generation") != registration["registration_generation"]
            or record.get("operation_id") != entry["id"] or record.get("vault_id") != registration["vault_id"]
            or record.get("user_id") != state.parent.name or record.get("app_id") != registration["app_id"]):
        raise conflict("audit record does not match the original operation")
    relative, old = next(iter(entry["before"].items()))
    if (not isinstance(old, dict) or record.get("path") != relative
            or record.get("document_id") != old.get("document_id")
            or record.get("revision") != old.get("hash") or record.get("file_key") != old.get("file_key")):
        raise conflict("audit record does not match the original document")
    if record.get("outcome") == "not_dispatched":
        if (entry["phase"] != "prepared" or record.get("ctime_ns") != old.get("ctime_ns")
                or entry.get("delete_receipt") is not None):
            raise conflict("audit non-dispatch evidence changed")
    elif (entry["phase"] != "dispatched" or record.get("status") != 200
          or not valid_id(record.get("trash_id")) or entry["paths"] != [relative]
          or entry.get("delete_receipt") != receipt(entry, record["trash_id"])):
        raise conflict("audit terminal receipt changed")


def _inspect_file(path, *, capture=False, dir_fd=None):
    """Bind the digest and any retained bytes to one open, singly linked file."""
    def identity(info):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise conflict("file is redirected or has ambiguous links")
        return WikiStore.file_key(info), info.st_ctime_ns, info.st_size

    def current():
        return identity(os.stat(path, dir_fd=dir_fd, follow_symlinks=False))

    expected = current()
    try:
        with open_wiki_file(path, dir_fd=dir_fd) as (handle, opened):
            if identity(opened) != expected:
                raise conflict("file changed while opening")
            raw = handle.read() if capture else None
            digest = revision(raw) if raw is not None else hashlib.file_digest(handle, "sha256").hexdigest()
            if identity(os.fstat(handle.fileno())) != expected or current() != expected:
                raise conflict("file changed while reading")
            return opened, digest, raw
    except WikiError as error:
        if error.status != 404:
            raise
        raise conflict("file changed while opening") from error


def snapshot(root, tid, *, staging=None):
    """Sapphire writes info.json and renames the original file into this directory."""
    if not valid_id(tid):
        raise conflict("ID is invalid")
    directory = root / tid
    try:
        with ExitStack() as stack:
            fd = None
            base = directory
            if staging is not None:
                # Only the trusted staging prefix may be a descriptor alias.
                physical = staging.resolve(strict=True) / directory.relative_to(staging)
                fd = os.open(directory, OPEN_DIRECTORY)
                stack.callback(os.close, fd)
                if os.readlink(f"/proc/self/fd/{fd}") != str(physical):
                    raise conflict("item is missing or redirected")
                base = Path()
            elif directory.resolve() != directory:
                raise conflict("item is missing or redirected")
            _, info_hash, info_bytes = _inspect_file(base / "info.json", capture=True, dir_fd=fd)
            metadata = json.loads(info_bytes)
            if (not isinstance(metadata, dict) or metadata.get("id") != tid
                    or not isinstance(metadata.get("path"), str)):
                raise conflict("metadata does not identify the item")
            archived, digest, _ = _inspect_file(base / "file", dir_fd=fd)
        return {"path": metadata["path"], "file_key": WikiStore.file_key(archived),
                "hash": digest, "ctime_ns": archived.st_ctime_ns, "info_hash": info_hash}
    except (OSError, ValueError) as error:
        raise conflict("item cannot be verified") from error


def receipt(entry, tid):
    relative, = entry["paths"]
    return {"source": "sapphire.delete.200", "operation_id": entry["id"],
            "document_id": entry["before"][relative]["document_id"], "trash_id": tid}


def check_binding(row, item):
    if not row:
        return
    raw = row["source_plan"]
    plan = json.loads(raw) if isinstance(raw, str) else raw
    if (row["path"] != item["path"] or plan is not None and (
            not isinstance(plan, dict) or plan.get("source_doc") != row["document_id"]
            or plan.get("revision") != item["hash"])):
        raise conflict("archive differs from the bound document")


def verify_destination(store, entry, *, capture=False):
    """Capture once for history and indexing. Stream subsequent rechecks."""
    item = entry["restore_input"]
    path = store.path(item["path"])
    archive = Path(entry["trash_root"]) / entry["trash_id"] / "file"
    try:
        opened, digest, raw = _inspect_file(path, capture=capture)
        if archive.exists() or archive.is_symlink() or digest != item["hash"]:
            raise conflict("restored file is not the selected item")
        if store.file_key(opened) != item["file_key"]:
            raise conflict("restored file identity changed")
        return raw
    except OSError as error:
        raise conflict("restored file unavailable") from error


def restore_after(store, entry):
    item = entry["restore_input"]
    relative = item["path"]
    tid = entry["trash_id"]
    root = Path(entry["trash_root"])
    check_binding(entry["restored"], item)
    moved = relative not in entry["before"]
    if moved:
        raw = verify_destination(store, entry, capture=True)
    else:
        # A refused overwrite leaves both the occupant and the archive intact.
        old = entry["before"][relative]
        try:
            opened, digest, raw = _inspect_file(store.path(relative), capture=True)
        except OSError as error:
            raise conflict("restore occupant unavailable") from error
        if (snapshot(root, tid) != item or digest != old["hash"]
                or store.file_key(opened) != old.get("file_key")):
            raise conflict("restore input changed")
    with store.connect() as db:
        verify_restore_binding(db, entry, moved)
    return {relative: raw}


def verify_restore_binding(db, entry, moved) -> bool:
    """Return whether the original transfer already committed."""
    item = entry["restore_input"]
    relative = item["path"]
    row = db.execute("SELECT * FROM app_trash WHERE trash_id=?", (entry["trash_id"],)).fetchone()
    change = uuid.uuid5(uuid.NAMESPACE_URL, f"{entry['id']}:{relative}").hex
    committed = db.execute("""
        SELECT c.status,c.reason,c.actor,c.path,c.before_hash,c.after_hash,
               r.document_id,i.path AS bound_path,i.file_key
        FROM changes c LEFT JOIN change_retention r ON r.change_id=c.id
        LEFT JOIN document_identities i ON i.id=r.document_id
        WHERE c.id=?
    """, (change,)).fetchone()
    if committed is None:
        if (dict(row) if row else None) != entry["restored"]:
            raise conflict("restore binding changed")
        return False
    # Missing trash rows are valid at first admission and after commit. The
    # original history determines whether this is a replay in either case.
    expected_doc = (entry["restored"] or {}).get("document_id")
    if (not moved or row is not None or committed["status"] != "applied"
            or committed["reason"] != "restore" or committed["actor"] != entry["actor"]
            or committed["path"] != relative or committed["before_hash"] is not None
            or committed["after_hash"] != item["hash"] or committed["bound_path"] != relative
            or committed["file_key"] != item["file_key"]
            or expected_doc not in (None, committed["document_id"])):
        raise conflict("restore binding changed")
    return True


def bind_delete(history, entry, before, after):
    """Validate the transfer before synchronization can retire the old identity."""
    store = history.store
    proof = entry.get("delete_receipt")
    if not before:
        if after or proof:
            raise conflict("deletion lacks a preimage")
        return
    if len(before) != 1 or entry["paths"] != list(before):
        raise conflict("deletion has ambiguous paths")
    relative, old = next(iter(before.items()))
    path = store.path(relative)
    if relative in after and proof is None:
        if file_revision(path) != old["hash"] or store.file_key(path.stat()) != old.get("file_key"):
            raise conflict("original path changed during deletion")
        return
    if (entry["version"] != 3 or not isinstance(proof, dict) or not valid_id(proof.get("trash_id"))
            or proof != receipt(entry, proof["trash_id"])):
        raise conflict("deletion lacks an independent terminal receipt")
    tid = proof["trash_id"]
    root = Path(entry["trash_root"])
    item = snapshot(root, tid)
    if (item["path"] != relative or item["hash"] != old["hash"]
            or item["file_key"] != old.get("file_key") or "offline_receipt" not in entry and old.get("links") != 1):
        raise conflict("file does not match the original document")
    expected = {"trash_id": tid, "path": relative, "document_id": old["document_id"],
                **{name: json.dumps(old[name]) for name in ("management", "origin_state", "source_plan")}}
    check_binding(expected, item)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT * FROM app_trash WHERE trash_id=?", (tid,)).fetchone()
        identity = db.execute("SELECT path,file_key FROM document_identities WHERE id=?", (old["document_id"],)).fetchone()
        if prior and dict(prior) != expected:
            raise conflict("binding conflicts with the original document")
        # Only an exact previous commit proves the old path was vacant
        # during this transfer. A later occupant belongs to event recovery.
        if not prior and (relative in after or path.exists()):
            raise conflict("original path changed during deletion")
        if (not identity or identity["path"] not in (None, relative)
                or (identity["path"] is None and not prior)
                or (identity["path"] is not None and identity["file_key"] != item["file_key"])):
            raise conflict("ledger identity differs from the deletion")
        history.sync_trash(root / tid)
        history.read_external(expected=entry)
        if snapshot(root, tid) != item or (not prior and path.exists()):
            raise conflict("item changed during verification")
        if not prior:
            db.execute("""INSERT INTO app_trash(trash_id,path,document_id,management,origin_state,source_plan)
                          VALUES(:trash_id,:path,:document_id,:management,:origin_state,:source_plan)""", expected)
