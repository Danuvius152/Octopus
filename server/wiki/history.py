"""Durable mutation journal, content-addressed originals and vault locking."""

import base64
import contextlib
import errno
import fcntl
import json
import logging
import os
import tempfile
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..fs_sync import sync_directory
from . import (
    app_trash,
    history_restore,
    job_items,
    origins,
    protocols,
    source_bindings,
    storage,
)
from .storage import file_effect
from .store import (
    DocumentTooLarge,
    WikiError,
    file_revision,
    is_maintainable_text,
    observation_stamp,
    open_wiki_file,
    read_document_bytes,
    read_regular_document,
    require_document_bytes,
    revision,
    vault_path,
)

_owners = threading.local()
_UNCHANGED = object()
logger = logging.getLogger(__name__)


def _history_bytes(path: Path) -> bytes:
    """Historical originals and legacy settlement may exceed today's edit limit."""
    with open_wiki_file(path) as (handle, _):
        return handle.read()


class TargetDrift(Exception):
    def __init__(self, live):
        self.live = live


def file_stamp(stat: os.stat_result | None) -> tuple[int, int, int, int, int] | None:
    if stat is not None:
        return observation_stamp(stat)
    return None


def history_text(path: str) -> bool:
    return is_maintainable_text(path)


def target_binding(db, relative):
    return db.execute("SELECT id,file_key FROM document_identities WHERE path=?", (relative,)).fetchone()


def atomic(path: Path, raw: bytes, *, before_replace=None, on_replace=None, parent_fd=None) -> os.stat_result | None:
    destination = path
    if parent_fd is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    else:
        path = history_restore.pinned_path(parent_fd, path.name)
    temporary = None
    replace_started = False
    restore_rejected = False
    installed = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False,
                                         prefix=".octopus-restore-" if on_replace is not None else None) as handle:
            temporary = Path(handle.name)
            handle.write(raw)
            handle.flush()
            with history_restore.observe_target() if on_replace is not None else contextlib.nullcontext():
                previous = path.stat() if path.exists() else None
            if previous is not None:
                mode = previous.st_mode & 0o777
                if on_replace is not None and previous.st_uid != os.fstat(handle.fileno()).st_uid:
                    # The restore reader may have used group access. The new
                    # owner needs that read access for indexing and recovery.
                    mode |= 0o400
                os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
            if before_replace is not None:
                before_replace()
            replace_started = True
            if on_replace is None:
                os.replace(temporary, path)
                installed = os.fstat(handle.fileno())
            else:
                # The original handle proves the staged inode independent of
                # the restored mode or any late error from the filesystem.
                try:
                    os.replace(temporary, path)
                finally:
                    staged_stat = os.fstat(handle.fileno())
                    observed: os.stat_result | None
                    try:
                        observed = path.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        observed = None
                    if observed is not None and os.path.samestat(observed, staged_stat):
                        # A concurrent editor can change the same inode as
                        # soon as it becomes visible. Verify the held output.
                        handle.seek(0)
                        if (handle.read(len(raw) + 1) == raw
                                and file_stamp(staged_stat) == file_stamp(os.fstat(handle.fileno()))
                                == file_stamp(observed)):
                            on_replace(file_stamp(observed))
                    else:
                        try:
                            still_staged = os.path.samestat(temporary.stat(follow_symlinks=False), staged_stat)
                        except FileNotFoundError:
                            still_staged = False
                        if still_staged:
                            on_replace(rejected=True)
        temporary = None
        if parent_fd is not None:
            return installed  # The restore writer syncs its pinned directory chain.
        sync_directory(path.parent)
        return installed
    except WikiError:
        restore_rejected = on_replace is not None and not replace_started
        raise
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as error:
                if not restore_rejected or not history_restore.target_unavailable(error):
                    raise
                logger.warning("Could not remove restore staging file %s for %s: %s",
                               temporary.name, destination, error.strerror)


def decode_external(raw, state, root, vault_id):
    """Use the same intent protocol for offline inspection and live recovery."""
    try:
        entry = json.loads(raw)
        valid = (isinstance(entry, dict) and type(entry.get("version")) is int and entry["version"] in (2, 3)
                 and type(entry.get("source_binding_protocol")) is int and entry["source_binding_protocol"] == 1
                 and all(isinstance(entry.get(key), str) and entry[key] for key in ("id", "actor", "reason"))
                 and isinstance(entry.get("before"), dict)
                 and "paths" in entry and (entry["paths"] is None or isinstance(entry["paths"], list)))
        if not valid:
            raise ValueError
        if entry["version"] == 3:
            if entry.get("phase") not in ("prepared", "sending", "dispatched", "rejected"):
                raise ValueError
            if entry["reason"] == "restore":
                item = entry.get("restore_input")
                if (not isinstance(item, dict) or not app_trash.valid_id(entry.get("trash_id"))
                        or not isinstance(entry.get("trash_root"), str) or "restored" not in entry
                        or not all(isinstance(item.get(key), str) for key in ("hash", "path", "file_key"))
                        or entry["paths"] != [item["path"]]):
                    raise ValueError
            offline = "offline_receipt" in entry or "audit_signature" in entry
            if offline or entry["reason"] in {"restore", "delete"} and (state / "config.json").exists():
                registration = protocols.read_registration(state)
                if (registration["vault_id"] != vault_id or registration["root"] != str(root)
                        or entry["actor"] != f"app:{registration['app_id']}"
                        or entry.get("trash_root") != str(root.parent.parent.parent / "trash" / root.parent.name)):
                    raise ValueError
                if offline:
                    app_trash.verify_offline_intent(entry, state, registration)
        elif "phase" in entry:
            raise ValueError
        if entry["reason"] == "delete" and (
            not isinstance(entry.get("trash_root"), str) or not entry["trash_root"]
        ):
            raise ValueError
        restored = entry.get("restored")
        if restored is not None:
            if not isinstance(restored, dict) or not isinstance(restored.get("path"), str):
                raise ValueError
            identity = restored.get("document_id")
            if identity is not None and (not isinstance(identity, str) or not identity):
                raise ValueError
            if identity is not None and (
                not isinstance(entry.get("trash_id"), str) or not entry["trash_id"]
            ):
                raise ValueError
        for relative in (*entry["before"], *(entry["paths"] or []), *([restored["path"]] if restored is not None else [])):
            if not isinstance(relative, str) or not history_text(relative):
                raise ValueError
            vault_path(root, relative)
        if entry["paths"] is not None and not set(entry["before"]) <= set(entry["paths"]):
            raise ValueError
        required = {"hash", "content", "document_id", "management", "origin_state", "source_plan"}
        for old in entry["before"].values():
            if entry.get("phase") in ("prepared", "rejected") and (
                not isinstance(old, dict) or not isinstance(old.get("file_key"), str)
                or type(old.get("ctime_ns")) is not int
            ):
                raise ValueError
            if (not isinstance(old, dict) or not required <= old.keys()
                    or not isinstance(old["content"], str)
                    or not isinstance(old["document_id"], str) or not old["document_id"]
                    or any(old[key] is not None and not isinstance(old[key], dict)
                           for key in ("management", "origin_state", "source_plan"))
                    or revision(base64.b64decode(old["content"], validate=True)) != old["hash"]):
                raise ValueError
        if "source_policies" in entry and not isinstance(entry["source_policies"], dict):
            raise ValueError
    except (ValueError, TypeError, WikiError):
        raise WikiError("Unsupported external mutation format; original intent requires settlement", 503) from None
    return entry


class WikiHistory:
    def __init__(self, store, *, require_write=None):
        self.store = store
        self.state = store.state
        self.blobs = self.state / "blobs"
        self.require_write = require_write or (lambda: None)

    @contextlib.contextmanager
    def under_existing_lock(self, handle, lease=None):
        with self.store.operation(lease), self._under_existing_lock(handle):
            yield

    @contextlib.contextmanager
    def _under_existing_lock(self, handle: Any) -> Iterator[None]:
        """The app bridge transfers its already-held exclusive flock to a worker."""
        if handle.closed:
            raise RuntimeError("The external vault lock has already been released")
        held: dict[str, bool] = getattr(_owners, "held", {})
        key = str(self.state.resolve())
        if held.get(key):
            raise RuntimeError("An exclusive vault lock cannot be transferred inside a shared lock")
        _owners.held = held | {key: False}
        try:
            yield
        finally:
            _owners.held = held

    @contextlib.contextmanager
    def locked(self, *, shared=False):
        with self.store.operation(), self._locked(shared=shared):
            yield

    @contextlib.contextmanager
    def _locked(self, *, shared: bool = False) -> Iterator[None]:
        held: dict[str, bool] = getattr(_owners, "held", {})
        key = str(self.state.resolve())
        if key in held:
            if held[key] and not shared:
                raise RuntimeError("An exclusive vault lock is required; shared lock upgrades are forbidden")
            yield
            return
        try:
            handle = storage.open_lock_file(self.state / "vault.lock")
        except OSError as exc:
            raise WikiError("Wiki vault lock unavailable; state retained", 503) from exc
        with handle:
            fcntl.flock(handle, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            _owners.held = held | {key: shared}
            try:
                yield
            finally:
                _owners.held = held
                fcntl.flock(handle, fcntl.LOCK_UN)

    def blob(self, raw: bytes | None) -> str | None:
        if raw is None:
            return None
        digest = revision(raw)
        path = self.blobs / digest
        with self.store.operation(), file_effect(self.store.health):
            self.blobs.mkdir(exist_ok=True)
            sync_directory(self.state)
            if not path.exists():
                atomic(path, raw)
            else:
                # A prior process may have lost the directory-sync receipt.
                with open_wiki_file(path) as (handle, _):
                    os.fsync(handle.fileno())
                sync_directory(self.blobs)
        return digest

    def read_blob(self, digest: str) -> bytes:
        """Read verified original bytes under the same lifetime and lock as GC."""
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise WikiError("Invalid historical output digest", 409)
        with self.locked(shared=True):
            try:
                raw = _history_bytes(self.blobs / digest)
            except FileNotFoundError as error:
                raise WikiError("Historical output bytes are unavailable; the original receipt is retained", 410) from error
            if revision(raw) != digest:
                raise WikiError("Historical output hash mismatch; current content was preserved", 409)
            return raw

    def record(self, *args, **kwargs):
        with self.locked():
            return self._record(*args, **kwargs)

    def _connection(self, transaction):
        return self.store.connect() if transaction is None else contextlib.nullcontext(transaction)

    def _record(
        self,
        path,
        before,
        after,
        actor,
        reason,
        status,
        management=_UNCHANGED,
        proposal=None,
        before_management=_UNCHANGED,
        document_id=None,
        change_id=None,
        publication=None,
        operation="save",
        operation_details=None,
        origin_state=origins.UNCHANGED,
        before_origin=origins.UNCHANGED,
        origin_builder=None,
        source_plan=None,
        before_source_plan=None,
        source_transition=None,
        transaction=None,
    ):
        if change_id:
            with self._connection(transaction) as db:
                previous_record = db.execute(
                    "SELECT * FROM changes WHERE id=?", (change_id,)
                ).fetchone()
            if previous_record:
                return dict(previous_record)
        row = {
            "id": change_id or uuid.uuid4().hex,
            "path": path,
            "before_hash": self.blob(before)
            if history_text(path)
            else revision(before)
            if before is not None
            else None,
            "after_hash": self.blob(after)
            if history_text(path)
            else revision(after)
            if after is not None
            else None,
            "actor": actor,
            "reason": reason,
            "status": status,
            "created_at": datetime.now(UTC).isoformat(),
        }
        with self._connection(transaction) as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if publication:
                from . import grants

                if publication.get("authority"):
                    if publication.get("supporting_navigation"):
                        grants.check_navigation(db, self.store, publication, path)
                    else:
                        grants.active(db, publication["authority"], self.store)
                    if not publication.get("reservation_id") and not publication.get("supporting_navigation"):
                        grants.authorize(db, publication["authority"], self.store, path)
            identity = db.execute(
                "SELECT id FROM document_identities WHERE path=?", (path,)
            ).fetchone()
            if document_id is None:
                document_id = identity[0] if identity else uuid.uuid4().hex
                if identity is None and history_text(path):
                    db.execute(
                        "INSERT INTO document_identities VALUES(?,?,?)",
                        (document_id, None, ""),
                    )
            previous = db.execute(
                "SELECT * FROM managed_notes WHERE path=?", (path,)
            ).fetchone()
            before_state = (
                (dict(previous) if previous else None)
                if before_management is _UNCHANGED
                else before_management
            )
            after_state = (
                (dict(previous) if previous else None)
                if management is _UNCHANGED
                else management
            )
            db.execute(
                "INSERT INTO changes VALUES(:id,:path,:before_hash,:after_hash,:actor,:reason,:status,:created_at)",
                row,
            )
            db.execute(
                "INSERT INTO change_retention VALUES(?,?,?,?,NULL)",
                (
                    row["id"],
                    document_id,
                    int(
                        row["before_hash"] is None
                        or (self.blobs / row["before_hash"]).is_file()
                    ),
                    int(
                        row["after_hash"] is None
                        or (self.blobs / row["after_hash"]).is_file()
                    ),
                ),
            )
            db.execute(
                "INSERT INTO change_management VALUES(?,?,?)",
                (row["id"], json.dumps(before_state), json.dumps(after_state)),
            )
            if after_state:
                from . import relations

                if relations.ownership(json.loads(after_state["metadata"])):
                    # Older writers cannot distinguish native and managed citations.
                    protocols.advance_registration(db, protocols.SOURCE_OWNERSHIP)
            if origin_builder is not None:
                if origin_state is not origins.UNCHANGED or before_origin is not origins.UNCHANGED:
                    raise WikiError("Choose a material transition or an explicit recovery state", 409)
                before_origin, origin_state = origin_builder(db, document_id, before, after)
            origins.record(
                db, row["id"], document_id, row["before_hash"], row["after_hash"],
                before_state=before_origin, after_state=origin_state,
            )
            source_bindings.record(db, row["id"], document_id, path, before, after,
                                   before_state, after_state, selected=source_plan,
                                   before_selected=before_source_plan, transition=source_transition)
            if status == "applied":
                origins.apply(db, row["id"])
                source_bindings.apply(db, row["id"])
            if publication and not publication.get("supporting_navigation") and publication["source_doc"] is not None:
                first = db.execute("""SELECT p.input_revision FROM job_publications p
                    JOIN changes c ON c.id=p.change_id WHERE p.job_id=? AND p.source_doc=?
                    AND c.status != 'rejected' ORDER BY p.rowid LIMIT 1""",
                    (publication["job_id"], publication["source_doc"])).fetchone()
                db.execute("INSERT INTO job_publications VALUES(?,?,?,?,?,?,0)", (
                    publication["job_id"], publication["source_doc"], first[0] if first else publication["input_revision"],
                    row["id"], path, row["after_hash"],
                ))
            if status == "prepared":
                from .operations import record
                from .readback import transition

                operation_details = dict(operation_details or {})
                if operation == "restore" or "creation_effect" in operation_details or "ordinary_save" in operation_details:
                    protocols.advance_registration(db, protocols.HISTORY_FILE_EFFECTS)
                if publication and after is not None:
                    trace = getattr(origin_builder, 'trace', None)
                    operation_details['readback_transition'] = transition(
                        before, after, trace, fixed=operation == 'navigation_link',
                        managed_before=before_state, managed_after=after_state)

                if publication and publication.get("reservation_id"):
                    from . import grants

                    grants.prepare_creation(db, publication, self.store, path, document_id, row["id"], row["after_hash"])
                record(db, doc_id=document_id, path=path, before=row["before_hash"], after=row["after_hash"], operation=operation, reason=reason, publication=publication, change_id=row["id"], details=operation_details, store=self.store)
            if proposal is not None:
                db.execute(
                    "INSERT INTO change_proposals VALUES(?,?)",
                    (row["id"], json.dumps(proposal, ensure_ascii=False)),
                )
            self.require_write()
        return row

    def status(self, change_id, value, *, transaction=None, unchanged_stamp=None):
        with self._connection(transaction) as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE changes SET status=? WHERE id=?", (value, change_id))
            if value == "applied":
                change = db.execute(
                    """SELECT c.path,c.after_hash,t.document_id
                    FROM changes c JOIN change_retention t ON t.change_id=c.id WHERE c.id=?""", (change_id,)
                ).fetchone()
                origins.apply(db, change_id, unchanged_stamp=unchanged_stamp)
                source_bindings.apply(db, change_id)
                if change and change["after_hash"] is None:
                    binding = target_binding(db, change["path"])
                    if binding is None or binding["id"] != change["document_id"]:
                        return
                    if (path := self.store.observed_path(change["path"])) is not None and not path.is_file():
                        self.store.detach_path(db, change["path"])
                        return
                entry = db.execute(
                    "SELECT after_state FROM change_management WHERE change_id=?",
                    (change_id,),
                ).fetchone()
                if entry:
                    state = json.loads(entry[0])
                    if state:
                        protocols.require_management(db, state)
                        db.execute(
                            "INSERT OR REPLACE INTO managed_notes VALUES(:path,:base_hash,:rendered_revision,:regions,:metadata)",
                            state,
                        )
                    else:
                        db.execute(
                            "DELETE FROM managed_notes WHERE path=(SELECT path FROM changes WHERE id=?)",
                            (change_id,),
                        )

    def restore_effect(self, change_id, stamp=None, *, parent=None, rejected=False):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if rejected:
                db.execute("UPDATE changes SET status='rejected' WHERE id=? AND status='prepared'", (change_id,))
            else:
                db.execute("""UPDATE operation_receipts SET details=json_set(details,'$.history_restore.effect',json(?),
                    '$.history_restore.parent', json(?)) WHERE change_id=? AND operation='restore'""",
                    (json.dumps(stamp), json.dumps(parent), change_id))

    def sync_parent_directories(self, path):
        for directory in path.parents:
            sync_directory(directory)
            if directory == self.store.root:
                break

    def restore_parent_matches(self, relative, path, parent, *, directory=None):
        try:
            if self.store.observed_path(relative) != path:
                return False
            observed = (directory or path.parent).stat(follow_symlinks=False)
        except OSError as error:
            if not history_restore.target_unavailable(error):
                raise
            return False
        return tuple(parent) == history_restore.directory_key(observed)

    def sync_restore_directories(self, relative, path, parent):
        with contextlib.ExitStack() as stack:
            try:
                if not self.restore_parent_matches(relative, path, parent):
                    return False
                directories = stack.enter_context(history_restore.open_directories(self.store.root, path))
                if history_restore.directory_key(os.fstat(directories[-1])) != tuple(parent):
                    return False
            except OSError as error:
                if not history_restore.target_unavailable(error):
                    raise
                return False
            with file_effect(self.store.health):
                for descriptor in reversed(directories):
                    os.fsync(descriptor)
            return self.restore_parent_matches(relative, path, parent)

    def settle_restore(self, row, *, sync):
        try:
            path = self.store.observed_path(row["path"])
        except OSError as error:
            if not history_restore.target_unavailable(error):
                raise
            return False
        if path is None:
            return False
        with self.store.connect() as db:
            receipt = db.execute(history_restore.RECEIPTS + " AND c.id=?", (row["id"],)).fetchone()
            if receipt is None:
                raise protocols.unavailable()
            intent = history_restore.decode(db, receipt)
            if "effect" not in intent:
                return False

            def check_effect():
                try:
                    observed = path.stat(follow_symlinks=False)
                    if intent["effect"] is None:
                        # The live writer already confirmed directory sync.
                        # Recovery after interruption checks that the preimage
                        # did not survive a lost namespace write.
                        present_before = history_restore.directory_key(observed) == tuple(intent["before"][:2])
                        return not sync or not present_before, None
                    stamp = file_stamp(observed)
                    if intent["effect"] != list(stamp):
                        return False, None
                    if sync:
                        raw, opened = read_regular_document(path, label=row["path"])
                        if stamp != file_stamp(opened) or revision(raw) != row["after_hash"]:
                            return False, None
                    return stamp == file_stamp(path.stat(follow_symlinks=False)), observed
                except FileNotFoundError:
                    return intent["effect"] is None and row["after_hash"] is None, None
                except (OSError, WikiError):
                    return False, None

            if sync:
                if not check_effect()[0]:
                    return False
                if not self.sync_restore_directories(row["path"], path, intent.get("parent")):
                    return False
            db.execute("BEGIN IMMEDIATE")
            binding = db.execute("SELECT id FROM document_identities WHERE path=?", (row["path"],)).fetchone()
            if not self.restore_parent_matches(row["path"], path, intent.get("parent")):
                return False
            confirmed, stat = check_effect()
            if not confirmed:
                return False
            if row["before_hash"] is None and stat is not None:
                if binding is not None:
                    return False
                key = self.store.file_key(stat)
                if intent["reattach"]:
                    if not db.execute("UPDATE document_identities SET path=?,file_key=? WHERE id=? AND path IS NULL",
                                      (row["path"], key, receipt["doc_id"])).rowcount:
                        return False
                else:
                    db.execute("INSERT INTO document_identities VALUES(?,?,?)", (receipt["doc_id"], row["path"], key))
            elif row["after_hash"] is not None and (binding is None or binding["id"] != receipt["doc_id"]):
                return False
            self.status(row["id"], "applied", transaction=db)
            if row["after_hash"] is None and binding is not None and binding["id"] == receipt["doc_id"]:
                self.store.detach_path(db, row["path"])
            self.resolve_proposals_in_transaction(db, [intent["change_id"]])
            return True

    def recover_restores(self) -> tuple[set[str], bool]:
        with self.store.connect() as db:
            # The file event may have been consumed while the effect was
            # pending. Find a committed binding still missing its first index
            # even after restarting between settlement and projection.
            entries = db.execute("""SELECT c.*,
                json_type(CASE WHEN json_valid(r.details) THEN r.details END,'$.history_restore.effect') IS NOT NULL AS has_effect
                FROM operation_receipts r JOIN changes c ON c.id=r.change_id
                WHERE r.operation='restore' AND (c.status='prepared' OR (
                    c.status='applied' AND c.before_hash IS NULL AND c.after_hash IS NOT NULL
                    AND EXISTS(SELECT 1 FROM document_identities i WHERE i.id=r.doc_id AND i.path=r.path)
                    AND NOT EXISTS(SELECT 1 FROM documents d WHERE d.id=r.doc_id AND d.path=r.path)))""").fetchall()
        recovered = set()
        deferred = False
        for row in entries:
            if row["status"] == "applied" or self.settle_restore(row, sync=True):
                recovered.add(row["path"])
            elif row["has_effect"]:
                deferred = True
        return recovered, deferred

    def retire_legacy_placeholders(self, db):
        """A receipt alone cannot distinguish an old creation from a later reservation."""
        rows = db.execute("""SELECT i.path FROM document_identities i
            WHERE i.path IS NOT NULL AND i.file_key=''
            AND NOT EXISTS(SELECT 1 FROM documents d WHERE d.id=i.id AND d.path=i.path)""").fetchall()
        for row in rows:
            # Keep the ID and all history as a tombstone.
            self.store.detach_path(db, row["path"])

    def retain_legacy_restore(self, row):
        """An older prepare could grant an absent path before any file effect."""
        restore = history_restore.legacy_selection(row["reason"])
        if row["operation"] != "save" or not restore:
            return False
        original, side = restore.groups()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("""SELECT c.*,t.document_id FROM changes c JOIN change_retention t ON t.change_id=c.id
                WHERE c.id=?""", (original,)).fetchone()
            if (previous is None or previous[f"{side}_hash"] != row["after_hash"]
                    or (previous["path"] != row["path"] and previous["document_id"] != row["receipt_doc"])):
                return False
            db.execute("UPDATE document_identities SET path=NULL WHERE id=? AND path=? AND file_key=''",
                       (row["receipt_doc"], row["path"]))
            protocols.advance_registration(db, protocols.HISTORY_FILE_EFFECTS)
            db.execute("""UPDATE operation_receipts SET operation='restore',
                details=json_set(details,'$.history_restore',json(?)) WHERE id=?""",
                (json.dumps({"change_id": original, "side": side, "source_doc": previous["document_id"],
                             "reattach": False, "legacy": True}), row["receipt_id"]))
            return True

    def recover(self):
        if str(self.state.resolve()) not in getattr(_owners, "held", set()):
            # Direct recovery enters the same exclusive owner as writer/read
            # recovery. Nested synchronization must not replay the journal.
            with self.locked():
                return self.recover()
        external = self.state / "external-change.json"
        guard = self.state / "external-withdrawal.json"
        if guard.exists() or guard.is_symlink():
            # A crash during withdrawal must return the same intent to the
            # normal recovery path, even after the primary name disappeared.
            if (guard.is_symlink() or not guard.is_file() or external.is_symlink()
                    or external.exists() and not external.samefile(guard)):
                raise WikiError("Application withdrawal identity changed; retained for review", 409)
            with file_effect(self.store.health):
                if not external.exists():
                    external.hardlink_to(guard)
                    sync_directory(self.state)
                self.read_external()
                guard.unlink()
                sync_directory(self.state)
        # The old reader now sees either the primary journal or a completed
        # withdrawal. Never lower its admission requirement before this point.
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            protocols.set_withdrawal(db, False)
            self.retire_legacy_placeholders(db)
        if external.exists() or external.is_symlink():
            entry = self.read_external()
            if entry.get("phase") in ("prepared", "rejected"):
                if not self.withdraw_external(entry):
                    raise WikiError("Unsent or rejected application mutation has filesystem changes; journal retained", 409)
            else:
                self.settle_external(entry)
                self.store.refresh()
        with self.store.connect() as db:
            pending = db.execute(
                f"""SELECT c.*,r.operation,r.doc_id AS receipt_doc,r.id AS receipt_id,
                {history_restore.CREATION_FIELD} AS current_creation,
                {history_restore.ORDINARY_SAVE_FIELD} AS ordinary_save
                FROM changes c LEFT JOIN operation_receipts r ON r.change_id=c.id
                WHERE c.status='prepared'"""
            ).fetchall()
        for row in pending:
            if row["operation"] == "restore":
                self.settle_restore(row, sync=True)
                continue
            if row["current_creation"]:
                with self.store.connect() as db:
                    applied = self.creation_effect_matches(db, row["id"])
                self.status(row["id"], "applied" if applied else "interrupted")
                continue
            if row["ordinary_save"]:
                with self.store.connect() as db:
                    receipt = db.execute(history_restore.ORDINARY_SAVES + " AND c.id=?", (row["id"],)).fetchone()
                    if receipt is None:
                        raise protocols.unavailable()
                    history_restore.require_ordinary_save(receipt)
            elif self.retain_legacy_restore(row):
                continue
            if row["before_hash"] is None and row["after_hash"] is not None and history_text(row["path"]):
                self.status(row["id"], "interrupted")
                continue
            path = self.store.path(row["path"])
            current = file_revision(path) if path.is_file() else None
            self.status(
                row["id"],
                "interrupted"
                if row["before_hash"] == row["after_hash"]
                else "applied"
                if current == row["after_hash"]
                else "interrupted"
                if current == row["before_hash"]
                else "conflict",
            )

    def require_settled(self):
        """Check under the vault lock before consuming pending filesystem events."""
        if protocols.external_pending(self.state):
            raise WikiError("An earlier application mutation needs explicit recovery before another write", 409)

    def read_external(self, *, expected=None):
        """Read the current intent under its original vault owner, without repair."""
        journal = self.state / "external-change.json"
        if journal.is_symlink():
            raise WikiError("Unsupported external mutation format; original intent requires settlement", 503)
        if not journal.is_file():
            raise WikiError("The original application mutation intent changed; retained without replacement", 409)
        with file_effect(self.store.health):
            entry = decode_external(_history_bytes(journal), self.state, self.store.root, self.store.vault_id)
        if expected is not None and entry != expected:
            raise WikiError("The original application mutation intent changed; retained without replacement", 409)
        return entry

    def write(self, relative, raw, expected_revision, actor, reason):
        with self.locked():
            return self.write_locked(relative, raw, expected_revision, actor, reason)

    def write_locked(
        self, relative, raw, expected_revision, actor, reason, management=_UNCHANGED,
        publication=None,
        operation="save",
        operation_details=None,
        origin_state=origins.UNCHANGED,
        origin_builder=None,
        source_plan=None,
    ):
        if raw is not None:
            require_document_bytes(raw, relative)
        # Consume earlier notifications before attaching/restoring a binding.
        # In particular, a journalled delete must not later retire its successor.
        self.store.synchronize(dirty=False)
        path = self.store.path(relative)
        if path.exists() and not path.is_file():
            raise WikiError("The target is not a regular file", 409)
        before = read_document_bytes(path, label=relative) if path.is_file() else None
        identity = path.stat(follow_symlinks=False) if before is not None else None
        binding = None
        if identity is not None:
            with self.store.connect() as db:
                binding = target_binding(db, relative)
                if binding is None or not binding["file_key"]:
                    history_restore.require_unreserved_file(db, relative, identity)
        current = revision(before) if before is not None else None
        if current != expected_revision:
            row = self.record(relative, before, raw, actor, reason, "conflict", proposal={
                "job_id": publication["job_id"], "source_doc": publication["source_doc"], "source_path": publication["source_path"],
                "expected_revision": expected_revision,
            } if publication else None)
            raise WikiError(
                f"Revision conflict; proposal retained as change {row['id']}", 409
            )
        if before is None and raw is not None:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.store.detach_path(db, relative)
        if raw is None and management is _UNCHANGED:
            management = None
        creates_document = before is None and raw is not None and history_text(relative)
        if creates_document:
            operation_details = {**(operation_details or {}), "creation_effect": None}
        elif operation == "save" and history_restore.legacy_selection(reason) is not None:
            # Current ordinary saves never leave their type to the legacy
            # restore convention for human-visible reasons.
            operation_details = {**(operation_details or {}), "ordinary_save": True}
        def prepare(transaction=None):
            return self.record(relative, before, raw, actor, reason, "prepared", management,
                               publication=publication, operation=operation, operation_details=operation_details,
                               origin_state=origin_state, origin_builder=origin_builder, source_plan=source_plan,
                               transaction=transaction)
        # flock coordinates Octopus writers, not an external editor. Preparing
        # the durable journal can take time: validate both identity and bytes
        # again before changing the live file. This is not a filesystem CAS;
        # an editor ignoring the lock can still race the final syscall.
        # Only the live writer can prove it rejected an existing-document
        # publication before replacement. Recovery cannot infer this from bytes.
        refused = "rejected" if publication and not publication.get("reservation_id") else "conflict"

        def verify_target():
            live = None
            try:
                target = self.store.path(relative)
                live = read_document_bytes(target, label=relative) if target.is_file() else None
                stat = target.stat(follow_symlinks=False) if target.exists() else None
                unchanged = target == path and live == before and file_stamp(stat) == file_stamp(identity)
            except DocumentTooLarge:
                raise
            except (OSError, WikiError):
                unchanged = False
            return unchanged, live

        def authorize(db, change_id):
            if publication:
                from . import grants

                grants.check_write(db, self.store, publication, relative, change_id=change_id)

        def retain_conflict(live):
            return self.record(relative, live, raw, actor, reason + "; target changed during journal preparation", "conflict", proposal={
                "job_id": publication["job_id"], "source_doc": publication["source_doc"], "source_path": publication["source_path"],
                "expected_revision": expected_revision,
            } if publication else None)

        def check_target():
            from . import grants

            def settle_refusal(status):
                # No file operation has started. A prepared creation cannot
                # return to reserved or be attributed to a later writer.
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.status(row["id"], status, transaction=db)
                    if publication and publication.get("reservation_id"):
                        grants.settle_creation(db, self.store, row["id"])

            try:
                with self.store.connect() as db:
                    authorize(db, row["id"])
                unchanged, live = verify_target()
                self.require_write()
            except WikiError as error:
                settle_refusal(refused if isinstance(error, (grants.NavigationDrift, DocumentTooLarge)) else "rejected")
                raise
            if not unchanged:
                settle_refusal(refused)
                # Keep the original preimage and proposal, and separately
                # retain the observed human bytes. Recovery never applies a
                # conflict, including one whose bytes equal our proposed bytes.
                retain_conflict(live)
                raise WikiError(f"Target changed during journal preparation; proposal retained as change {row['id']}", 409)

        if before is not None and before == raw:
            receipt_only = operation not in {"save", "organize", "normalize"}
            if receipt_only:
                from .operations import record

                document = self.store.read(relative, length=1, expected_revision=current)
                self.blob(before)
            try:
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if receipt_only:
                        receipt = record(db, doc_id=document["id"], path=relative, before=current, after=current,
                                         operation=operation, reason=reason, publication=publication,
                                         details=operation_details, store=self.store)
                    else:
                        row = prepare(db)
                    authorize(db, None if receipt_only else row["id"])
                    current_binding = target_binding(db, relative)
                    unchanged, live = verify_target()
                    if (not unchanged or binding is None or binding != current_binding
                            or binding["file_key"] != self.store.file_key(identity)):
                        raise TargetDrift(live)
                    if not receipt_only:
                        self.status(row["id"], "applied", transaction=db, unchanged_stamp=file_stamp(identity))
                        db.execute("UPDATE documents SET signature='' WHERE path=?", (relative,))
                    self.require_write()
            except TargetDrift as error:
                conflict = retain_conflict(error.live)
                raise WikiError(f"Target changed during journal preparation; proposal retained as change {conflict['id']}", 409) from None
            if receipt_only:
                from .readback import response

                return response(self.store, {"path": relative, "revision": current, "change_id": None, "receipt_id": receipt,
                                             "changed": False, **self.store.index_state()})
        else:
            row = prepare()
            check_target()
            installed = None
            with file_effect(self.store.health):
                if raw is None:
                    path.unlink(missing_ok=True)
                else:
                    installed = atomic(path, raw, before_replace=check_target)
                self.sync_parent_directories(path)
            if creates_document:
                self.confirm_creation(row, path, installed)
            self.status(row["id"], "applied")
        return self.index_applied(row, relative, raw, publication)

    def observe_creation(self, row, path, stamp):
        """Read the writer's output without allowing a path lookup to supply evidence."""
        try:
            if path is None or self.store.observed_path(row["path"]) != path:
                return None
            raw, observed = read_regular_document(path, label=row["path"])
            if (stamp == file_stamp(observed) == file_stamp(path.stat(follow_symlinks=False))
                    and revision(raw) == row["after_hash"]):
                return observed
        except (OSError, WikiError):
            return None
        return None

    def creation_effect_matches(self, db, change_id):
        """Check the writer's receipt and the physical object in this installation."""
        receipt = db.execute(history_restore.CREATION_RECEIPTS + " AND c.id=?", (change_id,)).fetchone()
        if receipt is None or (stamp := history_restore.decode_creation(receipt)) is None:
            return False
        _, identity = origins.current(db, receipt["doc_id"])
        stamp = history_restore.creation_stamp(receipt, stamp, identity)
        if stamp is None:
            return False
        binding = target_binding(db, receipt["path"])
        if binding is None or binding["id"] != receipt["doc_id"]:
            return False
        observed = self.observe_creation(receipt, self.store.root / receipt["path"], tuple(stamp))
        return observed is not None and binding["file_key"] == self.store.file_key(observed)

    def confirm_creation(self, row, path, installed):
        """Record the original creation effect and binding in the same transaction."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            receipt = db.execute(history_restore.CREATION_RECEIPTS + " AND c.id=?", (row["id"],)).fetchone()
            if (receipt is None or receipt["status"] != "prepared"
                    or history_restore.decode_creation(receipt) is not None):
                raise protocols.unavailable()
            pending = WikiError("The created file changed before publication; original receipt retained", 409,
                                response={"change_id": row["id"], "receipt_id": receipt["receipt_id"]})
            stamp = file_stamp(installed)
            observed = self.observe_creation(row, path, stamp) if stamp is not None else None
            if observed is None or target_binding(db, row["path"]) is not None:
                raise pending
            if not db.execute("""UPDATE document_identities SET path=?,file_key=? WHERE id=? AND path IS NULL""",
                              (row["path"], self.store.file_key(observed), receipt["doc_id"])).rowcount:
                raise pending
            db.execute("""UPDATE operation_receipts SET details=json_set(details,'$.creation_effect',json(?))
                WHERE id=?""", (json.dumps(stamp), receipt["receipt_id"]))

    def index_applied(self, row, relative, raw, publication=None):
        if raw is not None and history_text(relative):
            try:
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if publication:
                        self.store.require_indexed(db, relative)
                        db.execute("UPDATE job_publications SET indexed=1 WHERE change_id=?", (row["id"],))
                        if publication.get("reservation_id"):
                            from . import grants

                            grants.settle_creation(db, self.store, row["id"])
                    else:
                        self.store._index(db, relative)
            except WikiError as error:
                if publication:
                    error.response.update(self.applied_result(row, relative, raw), index_complete=False,
                                          readback_complete=False)
                raise
        elif raw is None:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                # An external replacement can prevent status() from detaching
                # the path. Retiring its old projection still invalidates pages.
                self.store._remove_projection(db, relative)
                from . import catalog

                catalog.finish(db)
        return self.applied_result(row, relative, raw)

    def write_restore_locked(self, original, side, raw, expected_revision, actor, management, origin_builder, source_plan,
                             *, follow_identity):
        relative = original["path"]
        original_id, source_doc = original["id"], original["document_id"]
        reason = history_restore.selection_reason(original_id, side)
        if raw is not None:
            require_document_bytes(raw, relative)
        self.store.synchronize(dirty=False)
        if follow_identity:
            target = self.store.resolve_identity(source_doc)
            if target is None or target["id"] != source_doc or target["path"] is None:
                raise WikiError("The selected candidate document is unavailable; evidence retained for manual review", 409)
            relative = target["path"]
            if isinstance(management, dict):
                management = {**management, "path": relative}

        with self.store.connect() as db:
            pending = db.execute("""SELECT r.id AS receipt_id,c.id AS change_id FROM changes c
                JOIN operation_receipts r ON r.change_id=c.id AND r.operation='restore'
                WHERE c.status='prepared' AND (c.path=? OR
                    (json_extract(r.details,'$.history_restore.change_id')=? AND
                     json_extract(r.details,'$.history_restore.side')=?)) LIMIT 1""", (relative, original_id, side)).fetchone()
        if pending:
            raise WikiError("The original history restore awaits verification", 409, response=dict(pending))
        path = self.store.path(relative)
        with contextlib.ExitStack() as stack:
            with history_restore.observe_target():
                directories = stack.enter_context(history_restore.open_directories(self.store.root, path, allow_missing=True))
                complete_parent = len(directories) == len(path.parent.relative_to(self.store.root).parts) + 1
                if complete_parent:
                    parent = history_restore.directory_key(os.fstat(directories[-1]))
                    before, identity = history_restore.read_preimage(directories[-1], path.name, relative)
                else:
                    parent, before, identity = None, None, None
            current = revision(before) if before is not None else None
            stamp = file_stamp(identity)
            with self.store.connect() as db:
                selected = target_binding(db, relative)
            if follow_identity and (identity is None or selected is None or selected["id"] != source_doc):
                raise WikiError("The selected candidate document changed; evidence retained for manual review", 409)
            if identity is not None and (selected is None or selected["file_key"] != self.store.file_key(identity)):
                raise WikiError("The history restore target changed; reconcile its identity first", 409)
            if current != expected_revision:
                row = self.record(relative, before, raw, actor, reason, "conflict",
                                  document_id=uuid.uuid4().hex if before is None else None)
                raise WikiError(f"Revision conflict; proposal retained as change {row['id']}", 409)
            if before is None and raw is None:
                self.require_write()
                return {"path": relative, "revision": None, "change_id": None, "receipt_id": None,
                        "changed": False, **self.store.index_state()}
            if before == raw:
                try:
                    with self.store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        row = self.record(relative, before, raw, actor, reason, "prepared", management,
                                          origin_builder=origin_builder, source_plan=source_plan, transaction=db)
                        live = self._restore_target_drift(relative, path, directories[-1], parent, before, stamp)
                        if selected != target_binding(db, relative) or live is not _UNCHANGED:
                            raise TargetDrift(before if live is _UNCHANGED else live)
                        self.status(row["id"], "applied", transaction=db, unchanged_stamp=stamp)
                        db.execute("UPDATE documents SET signature='' WHERE path=?", (relative,))
                        self.require_write()
                except TargetDrift as error:
                    conflict = self.record(
                        relative, error.live, raw, actor,
                        reason + "; target changed during journal preparation", "conflict",
                        document_id=uuid.uuid4().hex if error.live is None else None,
                    )
                    raise WikiError(
                        f"Target changed during journal preparation; proposal retained as change {conflict['id']}", 409,
                    ) from None
            else:
                restored_id, reattach = None, False
                if before is None:
                    with self.store.connect() as db:
                        restored = db.execute("SELECT path FROM document_identities WHERE id=?", (source_doc,)).fetchone()
                        # Only lifecycle observation may retire a binding.
                        # A missing name could be a move still in the inbox.
                        if selected is not None:
                            raise WikiError("The history restore target changed; reconcile its identity first", 409)
                        reattach = restored is not None and restored["path"] is None
                        restored_id = source_doc if reattach else uuid.uuid4().hex
                intent = {"reattach": reattach, "source_doc": source_doc, "change_id": original_id, "side": side}
                if parent is not None:
                    intent["parent"] = parent
                if raw is None:
                    intent["before"] = stamp
                    if management is _UNCHANGED:
                        management = None
                row = self.record(relative, before, raw, actor, reason, "prepared", management, document_id=restored_id,
                                  operation="restore", operation_details={"history_restore": intent},
                                  origin_builder=origin_builder, source_plan=source_plan)
                self.apply_restore_file(row, path, raw, before, stamp, directories, stack)
        return self.index_applied(row, relative, raw)

    def _restore_target_drift(self, relative, path, descriptor, parent, before, stamp):
        with history_restore.observe_target():
            live, observed = history_restore.read_preimage(descriptor, path.name, relative)
            if (not self.restore_parent_matches(relative, path, parent)
                    or live != before or file_stamp(observed) != stamp
                    or self.named_stamp(descriptor, path) != stamp):
                return live
        return _UNCHANGED

    def verify_restore_target(self, relative, path, descriptor, parent, before, stamp):
        if self._restore_target_drift(relative, path, descriptor, parent, before, stamp) is not _UNCHANGED:
            raise WikiError("The history restore target or parent directory changed", 409)

    @staticmethod
    def named_stamp(descriptor, path):
        try:
            return file_stamp(os.stat(path.name, dir_fd=descriptor, follow_symlinks=False))
        except FileNotFoundError:
            return None

    def apply_restore_file(self, row, path, raw, before, before_stamp, directories, stack):
        ready = False
        pinned_parent = None

        def before_replace():
            nonlocal ready
            self.verify_restore_target(row["path"], path, descriptor, pinned_parent, before, before_stamp)
            self.require_write()
            ready = True

        def on_replace(stamp=None, *, rejected=False):
            self.restore_effect(row["id"], stamp, parent=pinned_parent, rejected=rejected)

        try:
            with file_effect(self.store.health):
                try:
                    parts = path.parent.relative_to(self.store.root).parts
                    if len(directories) <= len(parts):
                        captured = self.store.root.joinpath(*parts[:len(directories) - 1])
                        key = history_restore.directory_key(os.fstat(directories[-1]))
                        if not self.restore_parent_matches(row["path"], path, key, directory=captured):
                            raise WikiError("The history restore parent directory changed", 409)
                        try:
                            history_restore.create_missing_directories(self.store.root, path, directories, stack)
                        except (FileExistsError, FileNotFoundError, NotADirectoryError) as error:
                            raise WikiError("The history restore parent directory changed", 409) from error
                    descriptor = directories[-1]
                    pinned_parent = history_restore.directory_key(os.fstat(descriptor))
                    if raw is None:
                        before_replace()
                        try:
                            os.unlink(path.name, dir_fd=descriptor)
                        except Exception:
                            if self.named_stamp(descriptor, path) == before_stamp:
                                on_replace(rejected=True)
                            raise
                        on_replace()
                    else:
                        atomic(path, raw, before_replace=before_replace, on_replace=on_replace, parent_fd=descriptor)
                except Exception as error:
                    if not ready:
                        on_replace(rejected=True)
                    if (isinstance(error, OSError) and error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}
                            and pinned_parent is not None
                            and not self.restore_parent_matches(row["path"], path, pinned_parent)):
                        raise WikiError("The history restore parent directory changed", 409) from error
                    raise
                for descriptor in reversed(directories):
                    os.fsync(descriptor)
        except OSError:
            # A storage error takes this service out of write admission. The
            # next Store verifies the original receipt before indexing.
            raise
        except Exception:
            if ready and self.settle_restore(row, sync=True):
                return
            raise
        if not self.settle_restore(row, sync=False):
            raise WikiError("History restore effect awaits verification; original receipt retained", 409,
                            response={"change_id": row["id"]})

    def applied_result(self, row, relative, raw):
        with self.store.connect() as db:
            receipt = db.execute("SELECT id FROM operation_receipts WHERE change_id=?", (row["id"],)).fetchone()
        from .readback import response

        result = {"change_id": row["id"], "path": relative, "revision": row["after_hash"], "receipt_id": receipt[0] if receipt else None, "changed": True, **self.store.index_state()}
        return response(self.store, result) if raw is not None else result

    def history(self, path, offset=0, limit=50):
        with self.locked(shared=True):
            return self._history(path, offset, limit)

    def candidate_recovery_error(self, db, row, proposal):
        if not proposal or proposal.get("operation") != "reread-and-organize":
            return None
        source_doc = proposal.get("source_doc")
        if source_doc is None:
            # Legacy rereads inferred retention ownership from a mutable path.
            # The job's exact candidate association can prove the selected ID;
            # neither current path occupants nor matching bytes can prove it.
            job = None
            if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='jobs'").fetchone():
                job = db.execute("SELECT items FROM jobs WHERE id=?", (proposal.get("job_id"),)).fetchone()
            owners = {
                item["doc"] for item in job_items.decode(job["items"]) if row["id"] in item.get("candidate_changes", [])
            } if job else set()
            if len(owners) != 1:
                return "Legacy candidate ownership cannot be verified; evidence retained for manual review"
            source_doc = owners.pop()
        if source_doc != row["document_id"]:
            return "Candidate belongs to a different selected document; evidence retained for manual review"
        return None

    def preserve_candidate_owners(self, db, job):
        """Retain proven legacy ownership before re-admission replaces items."""
        candidates = {change for item in job["items"] for change in item.get("candidate_changes", [])}
        for change in candidates:
            row = db.execute(
                "SELECT p.change_id AS id,p.operation,r.document_id FROM change_proposals p "
                "JOIN change_retention r ON r.change_id=p.change_id WHERE p.change_id=?", (change,),
            ).fetchone()
            if row is None:
                continue
            try:
                proposal = json.loads(row["operation"])
            except (ValueError, TypeError):
                continue
            if (not isinstance(proposal, dict) or proposal.get("operation") != "reread-and-organize"
                    or proposal.get("job_id") != job["id"] or proposal.get("source_doc") is not None):
                continue
            if self.candidate_recovery_error(db, row, proposal) is None:
                proposal["source_doc"] = row["document_id"]
                db.execute("UPDATE change_proposals SET operation=? WHERE change_id=?",
                           (json.dumps(proposal, ensure_ascii=False), change))

    def _history(self, path, offset=0, limit=50):
        if offset < 0 or not 1 <= limit <= 100:
            raise WikiError("Invalid history pagination", 422)
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT c.*,r.document_id,r.before_available,r.after_available,r.resolved_at,p.operation AS proposal_operation FROM changes c JOIN change_retention r ON r.change_id=c.id LEFT JOIN change_proposals p ON p.change_id=c.id WHERE path=? ORDER BY created_at DESC,c.rowid DESC LIMIT ? OFFSET ?",
                (path, limit + 1, offset),
            ).fetchall()
            recovery_errors = {
                row["id"]: self.candidate_recovery_error(db, row, json.loads(row["proposal_operation"]))
                for row in rows[:limit] if row["proposal_operation"] is not None and not row["resolved_at"]
            }
        items = []
        for row in rows[:limit]:
            item = dict(row)
            item.pop("document_id")
            proposal = item.pop("proposal_operation")
            item["recoverable"] = {
                side: bool(row[f"{side}_available"])
                and (
                    row[f"{side}_hash"] is None
                    or (self.blobs / row[f"{side}_hash"]).is_file()
                )
                for side in ("before", "after")
            }
            if proposal is not None and not row["resolved_at"]:
                item["proposed_operation"] = json.loads(proposal)
            if proposal is not None:
                item["recoverable"]["after"] = False
            if error := recovery_errors.get(row["id"]):
                item["recoverable"] = {"before": False, "after": False}
                item["recovery_error"] = error
            if (
                proposal is None
                and not row["resolved_at"]
                and row["status"] == "conflict"
                and row["after_hash"]
                and item["recoverable"]["after"]
            ):
                raw = _history_bytes(self.blobs / row["after_hash"])
                item["proposed_content"] = raw.decode("utf-8", errors="replace")[:24000]
            items.append(item)
        return {
            "items": items,
            "next_offset": offset + limit if len(rows) > limit else None,
        }

    def restore(self, change_id, expected_revision, side, actor):
        with self.locked():
            return self._restore(change_id, expected_revision, side, actor)

    def _restore(self, change_id, expected_revision, side, actor):
        with self.store.connect() as db:
            row = db.execute(
                "SELECT c.*,r.document_id,r.before_available,r.after_available FROM changes c JOIN change_retention r ON r.change_id=c.id WHERE c.id=?",
                (change_id,),
            ).fetchone()
        if row is None:
            raise WikiError("Change not found", 404)
        if side not in {"before", "after"}:
            raise WikiError("Restore side must be before or after")
        with self.store.connect() as db:
            entry = db.execute(
                "SELECT operation FROM change_proposals WHERE change_id=?", (change_id,)
            ).fetchone()
            proposal = json.loads(entry["operation"]) if entry else None
            if error := self.candidate_recovery_error(db, row, proposal):
                raise WikiError(error, 409)
        if proposal and side == "after":
            raise WikiError(
                "This is a structured proposal; re-read and organize after review", 409
            )
        digest = row[f"{side}_hash"]
        if not row[f"{side}_available"] or (
            digest and not (self.blobs / digest).is_file()
        ):
            raise WikiError("This recovery version has expired or is unavailable", 410)
        raw = read_document_bytes(self.blobs / digest, label=row["path"]) if digest else None
        if raw is not None and revision(raw) != digest:
            raise WikiError("Recovery content hash mismatch; current document and evidence retained", 409)
        with self.locked():
            with self.store.connect() as db:
                entry = db.execute(
                    f"SELECT {side}_state FROM change_management WHERE change_id=?",
                    (change_id,),
                ).fetchone()
                origin_state = origins.change_state(db, change_id, side)
                selected_sources = source_bindings.change_plan(db, change_id, side)
            origins.bound(origin_state, row["document_id"], digest)
            if selected_sources and selected_sources["source_doc"] != row["document_id"]:
                raise source_bindings.unavailable("restore proof belongs to another document")

            def restored_origin(db, document_id, before, after):
                # Restored bytes may form a copy while the source identity is
                # still active elsewhere. Preserve its payload without giving
                # the copy the source's material qualification.
                return origins.UNCHANGED, origins.preimage(origin_state, document_id, digest)

            management = json.loads(entry[0]) if entry else _UNCHANGED
            result = self.write_restore_locked(row, side, raw, expected_revision, actor, management, restored_origin,
                                               {"plan": selected_sources},
                                               follow_identity=bool(proposal and proposal.get("operation") == "reread-and-organize"))
            self.resolve_proposals([change_id])
            return result

    def resolve_proposals(self, change_ids):
        with self.locked():
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.resolve_proposals_in_transaction(db, change_ids)

    @staticmethod
    def resolve_proposals_in_transaction(db, change_ids):
        for change_id in change_ids:
            db.execute(
                "UPDATE change_retention SET resolved_at=? WHERE change_id=? AND resolved_at IS NULL AND EXISTS(SELECT 1 FROM changes WHERE id=? AND status IN ('conflict','rejected'))",
                (datetime.now(UTC).isoformat(), change_id, change_id),
            )

    def text_paths(self):
        result = []
        for directory, dirs, files in os.walk(self.store.root, followlinks=False):
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".") and not (Path(directory) / d).is_symlink()
            )
            for name in sorted(files):
                path = Path(directory) / name
                relative = path.relative_to(self.store.root).as_posix()
                if (
                    not name.startswith(".")
                    and not path.is_symlink()
                    and history_text(relative)
                ):
                    result.append(relative)
        return result

    def capture_external(self, paths=None):
        """Temporary crash-safe preimages; unchanged text never enters blobs."""
        self.store.synchronize()
        result = {}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for relative in self.text_paths() if paths is None else paths:
                path = self.store.path(relative)
                if not history_text(relative) or not path.is_file():
                    continue
                stat = path.stat()
                raw = read_document_bytes(path, label=relative)
                current = path.stat()
                if self.store.file_key(current) != self.store.file_key(stat) or current.st_ctime_ns != stat.st_ctime_ns:
                    raise WikiError("Application preimage changed during capture", 409)
                identity = self.store.identity(db, relative, stat)
                owned = db.execute(
                    "SELECT * FROM managed_notes WHERE path=?", (relative,)
                ).fetchone()
                result[relative] = {
                    "file_key": self.store.file_key(stat),
                    "ctime_ns": stat.st_ctime_ns,
                    "links": stat.st_nlink,
                    "hash": revision(raw),
                    "content": base64.b64encode(raw).decode(),
                    "document_id": identity,
                    "management": dict(owned) if owned else None,
                    "origin_state": origins.preimage(origins.get(db, identity), identity, revision(raw)),
                    "source_plan": source_bindings.capture(db, identity, relative, raw, dict(owned) if owned else None),
                }
        return result

    def withdraw_external(self, entry):
        """An unsent or explicitly rejected request cannot own an external edit."""
        self.read_external(expected=entry)
        if entry.get("phase") not in ("prepared", "rejected"):
            raise WikiError("Cannot withdraw an application mutation with possible effects", 409)
        if not self._unchanged_external(entry):
            return False
        journal = self.state / "external-change.json"
        guard = self.state / "external-withdrawal.json"
        # Keep a durable second name until we have checked both sides of
        # retiring the primary name. Editors do not acquire the vault lock.
        with file_effect(self.store.health):
            guard.hardlink_to(journal)
            sync_directory(self.state)
            self.read_external(expected=entry)
            if not journal.samefile(guard):
                raise WikiError("Application intent changed during withdrawal", 409)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                protocols.set_withdrawal(db, True)
            journal.unlink()
            sync_directory(self.state)
            unchanged = self._unchanged_external(entry)
            if not unchanged:
                journal.hardlink_to(guard)
                sync_directory(self.state)
            guard.unlink()
            sync_directory(self.state)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                protocols.set_withdrawal(db, False)
        return unchanged

    def _unchanged_external(self, entry):
        before = entry["before"]
        paths = self.text_paths() if entry["paths"] is None else entry["paths"]
        if not self.store.root.is_dir() or self.store.root.is_symlink() or not before.keys() <= set(paths):
            return False
        for relative in paths:
            path = self.store.path(relative)
            old = before.get(relative)
            if old is None:
                if path.exists():
                    return False
                continue
            if not path.is_file() or file_revision(path) != old["hash"]:
                return False
        # Recheck identity after the content pass. An editor can replace the
        # path even with identical bytes, without taking the vault lock.
        if entry["paths"] is None and self.text_paths() != paths:
            return False
        if entry["reason"] == "restore" and app_trash.snapshot(
                Path(entry["trash_root"]), entry["trash_id"]) != entry["restore_input"]:
            return False
        with self.store.connect() as db:
            for relative in paths:
                path = self.store.path(relative)
                old = before.get(relative)
                if old is None:
                    if path.exists():
                        return False
                    continue
                if not path.is_file():
                    return False
                stat = path.stat()
                if self.store.file_key(stat) != old["file_key"] or stat.st_ctime_ns != old["ctime_ns"]:
                    return False
                identity = db.execute("SELECT id FROM document_identities WHERE path=?", (relative,)).fetchone()
                if not identity or identity[0] != old["document_id"]:
                    return False
        return True

    def sync_trash(self, directory):
        with file_effect(self.store.health):
            for name in ("file", "info.json"):
                with open_wiki_file(directory / name) as (handle, _):
                    os.fsync(handle.fileno())
            for parent in (directory, directory.parent, directory.parent.parent, directory.parent.parent.parent):
                sync_directory(parent)

    def settle_external(self, entry):
        """Only retire evidence after the original transaction and final file check."""
        with self.locked():
            self.finish_external(entry)
            self.read_external(expected=entry)
            if entry["version"] == 3 and entry["reason"] == "restore":
                target = entry["restore_input"]["path"]
                if target not in entry["before"]:
                    app_trash.verify_destination(self.store, entry)
            with file_effect(self.store.health):
                (self.state / "external-change.json").unlink()
                sync_directory(self.state)

    def finish_external(self, entry):
        with self.locked():
            self.read_external(expected=entry)
            if entry["version"] == 3 and entry["phase"] != "dispatched":
                raise WikiError("Application dispatch is unconfirmed; journal retained", 409)
            if entry["version"] == 2 and entry["actor"].startswith("app:"):
                raise WikiError("Legacy application mutation lacks dispatch evidence; journal retained", 409)
            return self._finish_external(entry)

    def _finish_external(self, entry):
        # Recheck claims at consumption as well as at capture boundaries.
        with self.store.connect() as db:
            for old in entry["before"].values():
                protocols.require_management(db, old["management"])
            if (entry.get("restored") or {}).get("management"):
                protocols.require_management(db, json.loads(entry["restored"]["management"]))
        before = {
            path: old | {"origin_state": origins.preimage(
                old["origin_state"], old["document_id"], old["hash"],
            )}
            for path, old in entry["before"].items()
        }
        paths = self.text_paths() if entry["paths"] is None else entry["paths"]
        transfer = entry["version"] == 3 and entry["reason"] == "restore"
        after = app_trash.restore_after(self.store, entry) if transfer else {
            # This is settlement of an already accepted external mutation,
            # including pre-policy journals. Preserve its complete original
            # bytes; new captures and structured writes enforce admission.
            relative: _history_bytes(self.store.path(relative))
            for relative in paths
            if history_text(relative) and self.store.path(relative).is_file()
        }
        if not self.store.root.is_dir() or self.store.root.is_symlink():
            raise WikiError("Vault root is unavailable; external mutation evidence retained", 503)
        if entry["reason"] == "delete":
            app_trash.bind_delete(self, entry, before, after)
            if entry.get("delete_receipt"):
                # The terminal transfer ends this document. A successor at
                # the same path cannot be its after-image, even on replay.
                after = {}
        # Sapphire owns the file effect; Octopus confirms its durability before
        # publishing applied history or retiring the external intent.
        # A same-byte rewrite still has a file effect. The intent's paths
        # determine confirmation; byte differences determine history records.
        affected = set(before) | set(paths)
        with file_effect(self.store.health):
            directories = set()
            for relative in affected:
                path = self.store.path(relative)
                if relative in after:
                    with open_wiki_file(path) as (handle, _):
                        os.fsync(handle.fileno())
                for directory in path.parents:
                    if directory.is_dir():
                        directories.add(directory)
                    if directory == self.store.root:
                        break
            for directory in sorted(directories, key=lambda value: len(value.parts), reverse=True):
                sync_directory(directory)
        # Rename is trusted from the request, with bytes validated after success.
        moves = []
        for old in set(before) - set(after):
            candidates = [
                new
                for new in set(after) - set(before)
                if revision(after[new]) == before[old]["hash"]
            ]
            if (
                len(candidates) == 1
                and sum(v["hash"] == before[old]["hash"] for v in before.values()) == 1
            ):
                moves.append((old, candidates[0]))
        # A verified journal rename can be implemented as copy/unlink. Preserve
        # that one transition in event order; do not discard unrelated deletes
        # or a later replacement of its destination.
        restored = entry.get("restored")
        policies = entry.get("source_policies")
        if restored and restored["path"] in before and restored["path"] in after:
            target = restored["path"]
            occupant = before[target]
            if occupant["document_id"] != restored.get("document_id") and occupant["hash"] == revision(after[target]):
                # The application refused to overwrite another document.
                # A replay may already have journaled the attempted selection.
                restored = None
                if policies is not None:
                    policies = {path: policy for path, policy in policies.items() if path != target}
        if policies is None:
            policies = {}
            for relative in after:
                if relative in before and before[relative]["hash"] == revision(after[relative]) and not (restored and restored["path"] == relative):
                    # An unchanged note keeps its exact current observation;
                    # recovering another file cannot replace its source proof.
                    continue
                old_path = next((old for old, new in moves if new == relative), relative)
                if restored and restored["path"] == relative:
                    raw_plan = restored.get("source_plan")
                    prior = json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
                    mode = "selected"
                elif old_path in before:
                    prior = before[old_path]["source_plan"]
                    mode = "continuation"
                else:
                    prior = None
                    mode = "fresh"
                policies[relative] = {"mode": mode, "prior": prior, "context": entry["id"] + ":external:" + relative}
            self.read_external(expected=entry)
            entry["source_policies"] = policies
            journal = self.state / "external-change.json"
            with file_effect(self.store.health):
                atomic(journal, json.dumps(entry).encode())
        if restored and restored.get("document_id") and restored["path"] in after:
            prior = policies[restored["path"]].get("prior")
            if prior and prior["source_doc"] != restored["document_id"]:
                raise source_bindings.unavailable("trash proof belongs to another document")
        self.store.synchronize(
            dirty=False, removed_paths=set(before) - set(after), external=entry,
            journal_moves=[(old, new, before[old]["document_id"]) for old, new in moves],
            source_plans=policies,
        )
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for old, new in moves:
                expected = before[old]["document_id"]
                source = db.execute("SELECT id FROM document_identities WHERE path=?", (old,)).fetchone()
                target = db.execute("SELECT id FROM document_identities WHERE path=?", (new,)).fetchone()
                if source and source[0] == expected:
                    self.store.move_identity(old, new, db)
                elif not target or target[0] != expected:
                    raise WikiError(
                        f"External move identity changed for {old} -> {new}; journal retained", 409,
                    )
        target_path = entry["restore_input"]["path"] if transfer else (restored or {}).get("path")
        if target_path not in before and target_path in after and (transfer or restored.get("document_id")):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if transfer:
                    app_trash.verify_destination(self.store, entry)
                    key = entry["restore_input"]["file_key"]
                    if app_trash.verify_restore_binding(db, entry, True):
                        self.read_external(expected=entry)
                        return
                else:
                    key = self.store.file_key(self.store.path(target_path).stat())
                if restored and restored.get("document_id"):
                    self._attach_restored(db, restored, key)
                elif transfer:
                    # The verified archive has no retained document ID.
                    # Bind it before history and indexing consume the path.
                    binding = target_binding(db, target_path)
                    if binding is None:
                        db.execute("INSERT INTO document_identities VALUES(?,?,?)",
                                   (uuid.uuid4().hex, target_path, key))
                    elif binding["file_key"] != key:
                        raise app_trash.conflict("destination has a different document binding")
                # Restoration has a single commit point for identity, history,
                # ownership, final indexing and consumption of the trash row.
                self._record_external_changes(entry, before, after, moves, restored, policies, transaction=db)
                db.execute(
                    "DELETE FROM app_trash WHERE trash_id=?", (entry["trash_id"],)
                )
                if transfer:
                    self.read_external(expected=entry)
                    app_trash.verify_destination(self.store, entry)
            return
        self._record_external_changes(entry, before, after, moves, restored, policies)

    def _attach_restored(self, db, restored, key):
        target, doc_id = restored["path"], restored["document_id"]
        identity = db.execute("SELECT path FROM document_identities WHERE id=?", (doc_id,)).fetchone()
        if identity is None or identity["path"] not in {None, target}:
            raise WikiError("Restored document identity changed; journal retained", 409)
        if identity["path"] != target:
            # Older recovery may have indexed the destination provisionally.
            self.store.detach_path(db, target)
        db.execute("UPDATE document_identities SET path=?,file_key=? WHERE id=?", (target, key, doc_id))
        if restored.get("management"):
            managed = json.loads(restored["management"])
            if managed:
                protocols.require_management(db, managed)
                db.execute(
                    "INSERT OR REPLACE INTO managed_notes VALUES(:path,:base_hash,:rendered_revision,:regions,:metadata)",
                    managed,
                )

    def _record_external_changes(self, entry, before, after, moves, restored, policies, *, transaction=None):
        for relative in sorted(set(before) | set(after)):
            previous = before.get(relative)
            raw = after.get(relative)
            if (previous["hash"] if previous else None) == (
                revision(raw) if raw is not None else None
            ) and not (restored and restored["path"] == relative):
                continue
            doc_id = (
                previous["document_id"]
                if previous
                else next(
                    (
                        before[old]["document_id"]
                        for old, new in moves
                        if new == relative
                    ),
                    None,
                )
            )
            moved_from = next((old for old, new in moves if new == relative), None)
            origin_state = origins.UNCHANGED
            if moved_from is not None:
                origin_state = before[moved_from].get("origin_state")
            elif restored and restored["path"] == relative and previous is None:
                encoded_origin = restored.get("origin_state")
                doc_id = restored["document_id"]
                origin_state = origins.preimage(
                    json.loads(encoded_origin) if encoded_origin is not None else None,
                    doc_id, revision(raw),
                )
            verifies_destination = raw is not None and entry["version"] == 3 and entry["reason"] == "restore"
            if verifies_destination and doc_id is None:
                with self._connection(transaction) as db:
                    binding = target_binding(db, relative)
                    if binding is None:
                        raise app_trash.conflict("verified destination lacks a document binding")
                    doc_id = binding["id"]
            self.record(
                relative,
                base64.b64decode(previous["content"]) if previous else None,
                raw,
                entry["actor"],
                entry["reason"],
                "applied",
                management=None if raw is None else _UNCHANGED,
                before_management=previous["management"] if previous else None,
                before_origin=previous.get("origin_state") if previous else None,
                origin_state=origin_state,
                document_id=doc_id,
                change_id=uuid.uuid5(
                    uuid.NAMESPACE_URL, f"{entry['id']}:{relative}"
                ).hex,
                before_source_plan={"plan": previous.get("source_plan")} if previous else {"plan": None},
                source_transition=policies.get(relative, {"mode": "unknown", "context": entry["id"] + ":deleted:" + relative}),
                transaction=transaction,
            )
            if raw is None and not any(old == relative for old, _ in moves):
                with self._connection(transaction) as db:
                    if not db.in_transaction:
                        db.execute("BEGIN IMMEDIATE")
                    # The event stream may have moved a successor here since
                    # the deletion snapshot. Only the original binding ends.
                    if db.execute("SELECT 1 FROM document_identities WHERE path=? AND id=?",
                                  (relative, doc_id)).fetchone():
                        self.store.detach_path(db, relative)
            elif raw is not None:
                with self._connection(transaction) as db:
                    if not db.in_transaction:
                        db.execute("BEGIN IMMEDIATE")
                    self.store._index(db, relative, raw=raw)
                    if verifies_destination:
                        app_trash.verify_destination(self.store, entry)
                        key = entry["restore_input"]["file_key"]
                        row = db.execute("SELECT id,file_key FROM document_identities WHERE path=?", (relative,)).fetchone()
                        if not row or row["file_key"] != key or (doc_id and row["id"] != doc_id):
                            raise app_trash.conflict("final index does not identify the restored file")

    def snapshot(self, reason):
        raise WikiError(
            "Full-vault snapshot creation is retired; use per-text change history", 410
        )

    def snapshots(self):
        with self.locked(shared=True):
            return self._snapshots()

    def _snapshots(self):
        directory = self.state / "snapshots"
        retired = {
            path.stem: json.loads(_history_bytes(path))
            for path in (self.state / "retired-snapshots").glob("*.json")
        }
        return {
            "items": [
                json.loads(_history_bytes(path)) | {"recoverable": True}
                for path in sorted(
                    directory.glob("*.json"),
                    key=lambda p: p.stat().st_mtime_ns,
                    reverse=True,
                )
                if path.stem not in retired
            ]
            + list(retired.values())
        }

    def cleanup(self, now=None):
        from .retention import collect

        return collect(self, now)

    def retire_snapshot(self, snapshot_id, reason):
        from .retention import retire

        return retire(self, snapshot_id, reason)

    def restore_snapshot(self, snapshot_id, paths, expected_revisions):
        with self.locked():
            return self._restore_snapshot(snapshot_id, paths, expected_revisions)

    def _restore_snapshot(self, snapshot_id, paths, expected_revisions):
        if len(snapshot_id) != 32 or any(
            c not in "0123456789abcdef" for c in snapshot_id
        ):
            raise WikiError("Invalid snapshot id")
        file = self.state / "snapshots" / f"{snapshot_id}.json"
        if (self.state / "retired-snapshots" / file.name).is_file():
            raise WikiError("This full-vault snapshot has been retired", 410)
        if not file.is_file():
            raise WikiError("Snapshot not found", 404)
        manifest = json.loads(_history_bytes(file))
        if (
            not paths
            or len(paths) != len(set(paths))
            or set(paths) != set(expected_revisions)
        ):
            raise WikiError("Select unique paths with an expected revision for each")
        with self.locked():
            for relative in paths:
                if relative not in manifest["files"]:
                    raise WikiError("Path not present in this snapshot", 404)
                path = self.store.path(relative)
                current = revision(read_document_bytes(path, label=relative)) if path.is_file() else None
                if current != expected_revisions[relative]:
                    raise WikiError(f"Snapshot restore conflict: {relative}", 409)
                digest = manifest["files"][relative]
                if not (self.blobs / digest).is_file():
                    raise WikiError("Snapshot recovery bytes are unavailable", 410)
                candidate = read_document_bytes(self.blobs / digest, label=relative)
                if revision(candidate) != digest:
                    raise WikiError("Snapshot recovery bytes are unavailable", 410)
            results = []
            for relative in paths:
                raw = read_document_bytes(self.blobs / manifest["files"][relative], label=relative)
                results.append(
                    self.write_locked(
                        relative,
                        raw,
                        expected_revisions[relative],
                        "human",
                        f"Restore snapshot {snapshot_id}",
                        manifest.get("managed_notes", {}).get(relative),
                        origin_state=None,
                        source_plan={"plan": None},
                    )
                )
            return {"items": results}
