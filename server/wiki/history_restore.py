"""Durable intent and file-effect evidence for a history restore."""

import contextlib
import errno
import json
import os
import re
from pathlib import Path

from . import protocols

RECEIPT_CHANGES = """SELECT r.id AS receipt_id,r.doc_id,r.path,r.input_revision,r.output_revision,r.details,r.operation,
    c.id AS change_id,c.path AS change_path,c.before_hash,c.after_hash,c.status,t.document_id,
    c.reason AS change_reason,r.reason AS receipt_reason
    FROM operation_receipts r LEFT JOIN changes c ON c.id=r.change_id
    LEFT JOIN change_retention t ON t.change_id=c.id"""
RECEIPTS = RECEIPT_CHANGES + " WHERE r.operation='restore'"
CREATION_FIELD = "json_type(CASE WHEN json_valid(r.details) THEN r.details END,'$.creation_effect') IS NOT NULL"
ORDINARY_SAVE_FIELD = "json_type(CASE WHEN json_valid(r.details) THEN r.details END,'$.ordinary_save') IS NOT NULL"
CREATION_RECEIPTS = RECEIPT_CHANGES + " WHERE " + CREATION_FIELD
ORDINARY_SAVES = RECEIPT_CHANGES + " WHERE " + ORDINARY_SAVE_FIELD


def _stamp(value):
    return isinstance(value, list) and len(value) == 5 and all(type(part) is int for part in value)


def directory_key(stat):
    return stat.st_dev, stat.st_ino


def pinned_path(parent, name):
    return Path("/proc/self/fd") / str(parent) / name


@contextlib.contextmanager
def open_directories(root, path, *, allow_missing=False):
    """Pin the actual directory chain, rejecting symlinks at every component."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        descriptors = [os.open(root, flags)]
        stack.callback(os.close, descriptors[0])
        for part in path.parent.relative_to(root).parts:
            parent = descriptors[-1]
            try:
                descriptor = os.open(part, flags, dir_fd=parent)
            except FileNotFoundError:
                if not allow_missing:
                    raise
                break
            descriptors.append(descriptor)
            stack.callback(os.close, descriptor)
        yield descriptors


def create_missing_directories(root, path, directories, stack):
    """Extend the captured chain only through its still-missing components."""
    for part in path.parent.relative_to(root).parts[len(directories) - 1:]:
        os.mkdir(part, dir_fd=directories[-1])
        descriptor = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directories[-1])
        stack.callback(os.close, descriptor)
        directories.append(descriptor)


def target_unavailable(error):
    return error.errno in {errno.EACCES, errno.EPERM, errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.ELOOP}


@contextlib.contextmanager
def observe_target():
    """Only a pre-write observation can reject a changed target this way."""
    from .store import WikiError

    try:
        yield
    except OSError as error:
        if not target_unavailable(error):
            raise
        raise WikiError("The history restore target or parent directory changed", 409) from error


def read_preimage(parent, name, relative):
    """Read bytes and their physical stamp through a single opened file."""
    from .store import read_regular_document

    try:
        return read_regular_document(name, label=relative, dir_fd=parent)
    except FileNotFoundError:
        return None, None


def selection_reason(change_id, side):
    return f"Restore {change_id} {side} as a new revision"


def legacy_selection(reason):
    return re.fullmatch(r"Restore ([0-9a-f]{32}) (before|after) as a new revision", reason)


def decode(db, receipt):
    """Check the same original receipt during recovery and offline admission."""
    try:
        details = json.loads(receipt["details"])
        intent = details["history_restore"]
        if ("creation_effect" in details or "ordinary_save" in details
                or not receipt["change_id"] or receipt["doc_id"] != receipt["document_id"]
                or receipt["path"] != receipt["change_path"]
                or receipt["input_revision"] != receipt["before_hash"]
                or receipt["output_revision"] != receipt["after_hash"]
                or type(intent["reattach"]) is not bool
                or set(intent) - {"reattach", "change_id", "side", "source_doc", "before", "parent", "effect", "legacy"}
                or not re.fullmatch(r"[0-9a-f]{32}", intent["source_doc"])
                or intent["reattach"] and intent["source_doc"] != receipt["doc_id"]
                or (intent["reattach"] and (receipt["before_hash"] is not None or receipt["after_hash"] is None))
                or receipt["status"] not in {"prepared", "applied", "rejected", "conflict"}):
            raise ValueError
        if not re.fullmatch(r"[0-9a-f]{32}", intent["change_id"]) or intent["side"] not in {"before", "after"}:
            raise ValueError
        # Distinct proposals (or both sides) can have identical bytes.
        if not receipt["change_reason"] == receipt["receipt_reason"] == selection_reason(intent["change_id"], intent["side"]):
            raise ValueError
        original = db.execute("""SELECT c.before_hash,c.after_hash,t.document_id FROM changes c
            JOIN change_retention t ON t.change_id=c.id WHERE c.id=? AND c.id<>?""",
                              (intent["change_id"], receipt["change_id"])).fetchone()
        if (original is None or original["document_id"] != intent["source_doc"]
                or original[intent["side"] + "_hash"] != receipt["after_hash"]):
            raise ValueError
        if "legacy" in intent:
            if (intent["legacy"] is not True or receipt["status"] != "prepared" or intent["reattach"]
                    or any(key in intent for key in ("before", "parent", "effect"))):
                raise ValueError
            return intent
        parent = intent.get("parent")
        if ("parent" in intent or "effect" in intent or receipt["after_hash"] is None) and (
                not isinstance(parent, list) or len(parent) != 2 or any(type(part) is not int for part in parent)):
            raise ValueError
        if receipt["after_hash"] is None:
            if not _stamp(intent.get("before")) or intent.get("effect") is not None:
                raise ValueError
        elif "before" in intent or "effect" in intent and not _stamp(intent["effect"]):
            raise ValueError
        if receipt["status"] == "applied" and "effect" not in intent:
            raise ValueError
        if receipt["status"] in {"conflict", "rejected"} and "effect" in intent:
            raise ValueError
        return intent
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise protocols.unavailable() from None


def decode_creation(receipt):
    """Read the original writer's observation without consulting the live binding."""
    try:
        details = json.loads(receipt["details"])
        stamp = details["creation_effect"]
        if (not receipt["change_id"] or receipt["operation"] == "restore"
                or "ordinary_save" in details or "history_restore" in details
                or receipt["doc_id"] != receipt["document_id"] or receipt["path"] != receipt["change_path"]
                or receipt["before_hash"] is not None or receipt["input_revision"] is not None
                or not receipt["after_hash"] or receipt["output_revision"] != receipt["after_hash"]
                or receipt["status"] not in {"prepared", "applied", "interrupted", "conflict", "rejected"}
                or (stamp is None and receipt["status"] == "applied")
                or (stamp is not None and not _stamp(stamp))):
            raise ValueError
        return stamp
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise protocols.unavailable() from None


def creation_stamp(receipt, original, identity):
    """Only a verified account transfer can replace the local observation."""
    if identity is None:
        return original
    if (not isinstance(identity, dict) or identity.get("change_id") != receipt["change_id"]
            or identity.get("original") != original or not _stamp(identity.get("local"))
            or identity.get("receipt_id") != receipt["receipt_id"] or receipt["status"] != "applied"
            or identity.get("revision") != receipt["output_revision"]):
        return None
    return identity["local"]


def require_ordinary_save(receipt):
    try:
        details = json.loads(receipt["details"])
        if (details["ordinary_save"] is not True or "creation_effect" in details or "history_restore" in details
                or receipt["operation"] != "save" or not receipt["change_id"]
                or receipt["doc_id"] != receipt["document_id"] or receipt["path"] != receipt["change_path"]
                or receipt["input_revision"] != receipt["before_hash"] or receipt["output_revision"] != receipt["after_hash"]
                or receipt["receipt_reason"] != receipt["change_reason"]
                or legacy_selection(receipt["change_reason"]) is None):
            raise ValueError
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise protocols.unavailable() from None


def require_receipts(db, enabled):
    changes = set()
    for query, validate in (
        (RECEIPTS, lambda receipt: decode(db, receipt)),
        (CREATION_RECEIPTS, decode_creation),
        (ORDINARY_SAVES, require_ordinary_save),
    ):
        for receipt in db.execute(query):
            if not enabled or receipt["change_id"] in changes:
                raise protocols.unavailable()
            validate(receipt)
            changes.add(receipt["change_id"])


def require_unreserved_file(db, relative, observed):
    """Leave the first binding of the recorded file to the restore transaction."""
    from .store import RestorePublicationPending, observation_stamp

    stamp = list(observation_stamp(observed))
    for row in db.execute(RECEIPTS + " AND c.status='prepared' AND c.before_hash IS NULL AND c.path=?",
                          (relative,)):
        if decode(db, row).get("effect") == stamp:
            raise RestorePublicationPending(row["change_id"], row["receipt_id"])
