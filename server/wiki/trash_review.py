"""Stopped-installation inspection and completion of an original delete."""

import fcntl
import hashlib
import json
import os
import stat
from contextlib import ExitStack, closing
from pathlib import Path

from ..config import settings
from ..service_installation import InstallationOwner
from ..storage_verification import _reader, verify_wiki
from . import app_trash, protocols
from .history import WikiHistory, atomic, decode_external
from .registry import WikiRegistry
from .storage import file_effect
from .store import WikiError, WikiStore, file_revision, vault_path


def _registration(database, user_id, state):
    config = protocols.read_registration(state)
    with _reader(database) as db:
        app = db.execute("""
            SELECT a.app_dir FROM applications a JOIN users u ON a.user_id=u.id
            JOIN agents g ON g.user_id=u.id AND g.id=?
            WHERE u.id=? AND u.disabled_at IS NULL AND a.id=? AND a.deletion IS NULL
                AND a.status='ready' AND g.deletion_pending=0
        """, (config["curator_agent_id"], user_id, config["app_id"])).fetchone()
    if not app:
        raise WikiError("Active account, application and curator ownership required", 403)
    data = Path(app["app_dir"] + ".data").resolve(strict=True)
    root = Path(config["root"])
    marker = root / ".octopus-vault"
    if (root != data / "vaults" / root.parent.name / "repo" or root.resolve() != root
            or marker.is_symlink() or marker.read_text().strip() != str(state)):
        raise app_trash.conflict("vault ownership changed")
    return config, root, data / "trash" / root.parent.name


def _candidates(db, trash, relative, old):
    if trash.resolve() != trash:
        raise app_trash.conflict("directory redirected")
    for folder in sorted(trash.iterdir()) if trash.is_dir() else ():
        tid = folder.name
        if not app_trash.valid_id(tid):
            continue
        try:
            item = app_trash.snapshot(trash, tid)
        except WikiError:
            yield {"trash_id": tid, "unverified": True}
            continue
        if item["path"] == relative:
            row = db.execute("SELECT document_id FROM app_trash WHERE trash_id=?", (tid,)).fetchone()
            yield {"trash_id": tid, "same_bytes": item["hash"] == old["hash"],
                   "bound": row is not None, "document_id": row[0] if row else None}


def _original(path, old, key):
    if path.is_symlink() or not path.is_file() or file_revision(path) != old["hash"]:
        raise app_trash.conflict("original file has changed")
    stat = path.stat()
    if stat.st_nlink != 1 or WikiStore.file_key(stat) != key:
        raise app_trash.conflict("original file identity has changed")
    return stat.st_ctime_ns


def reconcile(user_id: str, receipt: Path | None = None) -> dict:
    """The local installation owner supplies an independently retained HTTP record.

    Neither a value copied from v2 nor the operator's choice of candidate
    establishes provenance. Also require the file key saved by the ledger
    before the move, still attached to the original document.
    """
    registry = WikiRegistry()
    with closing(InstallationOwner(settings)) as owner:
        owner.acquire_offline()
        database = owner.offline_database()
        with _reader(database) as db:
            if (not user_id or Path(user_id).name != user_id or user_id in (".", "..")
                    or not db.execute("SELECT 1 FROM users WHERE id=? AND disabled_at IS NULL", (user_id,)).fetchone()):
                raise WikiError("Active account required", 403)
        state = registry.state(user_id)
        lock = state / "vault.lock"
        if state.resolve() != state:
            raise WikiError("Original Wiki lock is unavailable", 409)
        try:
            descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise WikiError("Original Wiki lock is unavailable", 409) from exc
        try:
            is_regular = stat.S_ISREG(os.fstat(descriptor).st_mode)
        except OSError as exc:
            os.close(descriptor)
            raise WikiError("Original Wiki lock is unavailable", 409) from exc
        if not is_regular:
            os.close(descriptor)
            raise WikiError("Original Wiki lock is unavailable", 409)
        try:
            lock_handle = os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise
        with lock_handle as handle, ExitStack() as locks:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise WikiError("Original Wiki lock is unavailable", 409) from exc
            locks.enter_context(registry.registration_lock(user_id))
            config, root, trash = _registration(database, user_id, state)
            journal = state / "external-change.json"
            guard = state / "external-withdrawal.json"
            if journal.is_symlink() or not journal.is_file() or guard.exists() or guard.is_symlink():
                raise WikiError("No original application intent available", 409)
            raw = journal.read_bytes()
            entry = decode_external(raw, state, root, config["vault_id"])
            if (entry["reason"] != "delete" or entry["actor"] != "app:" + config["app_id"]
                    or entry["trash_root"] != str(trash) or len(entry["before"]) != 1
                    or entry["paths"] != list(entry["before"]) or entry.get("restored") is not None
                    or entry.get("delete_receipt") is not None or entry.get("phase") in ("prepared", "rejected")):
                raise app_trash.conflict("intent is not a deletion missing its receipt")
            relative, old = next(iter(entry["before"].items()))
            path = vault_path(root, relative)
            context = {"user_id": user_id, "app_id": config["app_id"], "vault_id": config["vault_id"],
                       "registration_generation": config["registration_generation"], "operation_id": entry["id"],
                       "document_id": old["document_id"], "path": relative, "revision": old["hash"]}
            with _reader(state / "index.sqlite3") as db:
                verify_wiki(db, config)
                identity = db.execute("SELECT file_key FROM document_identities WHERE id=? AND path=?",
                                      (old["document_id"], relative)).fetchone()
                candidates = list(_candidates(db, trash, relative, old))
                if receipt is None:
                    return context | {"version": entry["version"], "candidates": candidates,
                                      "missing": "signed independent terminal delete or non-dispatch record",
                                      "path_present": path.exists(), "original_key_available": bool(identity and identity[0])}
                envelope = json.loads(receipt.read_bytes())
                if not isinstance(envelope, dict) or set(envelope) != {"record", "signature"}:
                    raise app_trash.conflict("signed audit record required")
                record = envelope["record"]
                app_trash.verify_audit(record, envelope["signature"])
                if (not identity or not identity[0] or entry["version"] == 3
                        and (old.get("file_key") != identity[0] or old.get("links") != 1)):
                    raise app_trash.conflict("original identity unavailable")
                key = identity[0]
                expected = context | {"file_key": key, "journal_sha256": hashlib.sha256(raw).hexdigest()}
                updated = entry | {"version": 3, "trash_id": None, "offline_receipt": record,
                                   "audit_signature": envelope["signature"]}
                tid = record.get("trash_id")
                item = None
                if record.get("outcome") == "not_dispatched":
                    ctime = _original(path, old, key)
                    if (entry["version"] != 2 or "source_policies" in entry
                            or record != expected | {"outcome": "not_dispatched", "ctime_ns": ctime}):
                        raise app_trash.conflict("non-dispatch evidence does not match the original file")
                    updated.update(phase="prepared", before={relative: old | {"file_key": key, "ctime_ns": ctime, "links": 1}})
                else:
                    if (not app_trash.valid_id(tid) or type(record.get("status")) is not int
                            or record != expected | {"status": 200, "trash_id": tid}
                            or path.exists() or db.execute("SELECT 1 FROM app_trash WHERE trash_id=?", (tid,)).fetchone()):
                        raise app_trash.conflict("independent receipt or original identity does not match")
                    item = app_trash.snapshot(trash, tid)
                    app_trash.check_binding(old | {"path": relative}, item)
                    if item["file_key"] != key or item["hash"] != old["hash"] or item["path"] != relative:
                        raise app_trash.conflict("original file was not transferred to this item")
                    updated.update(phase="dispatched", before={relative: old | {"file_key": key}},
                                   delete_receipt=app_trash.receipt(entry, tid))

            with closing(WikiStore(root, state, config["vault_id"], defer_recovery=True)) as store:
                history = WikiHistory(store)
                with history.under_existing_lock(handle):
                    def recheck():
                        if (_registration(database, user_id, state) != (config, root, trash)
                                or journal.is_symlink() or journal.read_bytes() != raw
                                or vault_path(root, relative) != path
                                or (item is None and _original(path, old, key) != record["ctime_ns"])
                                or (item is not None and (path.exists() or app_trash.snapshot(trash, tid) != item))):
                            raise app_trash.conflict("evidence changed during review")

                    with file_effect(store.health):
                        encoded = json.dumps(updated).encode()
                        decode_external(encoded, state, root, config["vault_id"])
                        atomic(journal, encoded, before_replace=recheck)
                    history.recover()
            return context | {"settled": True, "trash_id": tid}
