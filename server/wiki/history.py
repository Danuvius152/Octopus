"""Durable mutation journal, content-addressed originals and vault locking."""

import base64
import contextlib
import fcntl
import json
import os
import tempfile
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from . import app_trash, job_items, origins, protocols, source_bindings
from .storage import file_effect
from .store import (
    DocumentTooLarge,
    WikiError,
    file_revision,
    is_maintainable_text,
    read_document_bytes,
    require_document_bytes,
    revision,
    vault_path,
)

_owners = threading.local()
_UNCHANGED = object()


def history_text(path: str) -> bool:
    return is_maintainable_text(path)


def atomic(path: Path, raw: bytes, *, before_replace=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            os.chmod(temporary, path.stat().st_mode & 0o777)
        if before_replace is not None:
            before_replace()
        os.replace(temporary, path)
        temporary = None
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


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
    def __init__(self, store):
        self.store = store
        self.state = store.state
        self.blobs = self.state / "blobs"

    @contextlib.contextmanager
    def under_existing_lock(self, handle, lease=None):
        with self.store.operation(lease), self._under_existing_lock(handle):
            yield

    @contextlib.contextmanager
    def _under_existing_lock(self, handle):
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
    def _locked(self, *, shared=False):
        held: dict[str, bool] = getattr(_owners, "held", {})
        key = str(self.state.resolve())
        if key in held:
            if held[key] and not shared:
                raise RuntimeError("An exclusive vault lock is required; shared lock upgrades are forbidden")
            yield
            return
        with (self.state / "vault.lock").open("a+b") as handle:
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
                with path.open("rb") as handle:
                    os.fsync(handle.fileno())
                sync_directory(self.blobs)
        return digest

    def read_blob(self, digest: str) -> bytes:
        """Read verified original bytes under the same lifetime and lock as GC."""
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise WikiError("Invalid historical output digest", 409)
        with self.locked(shared=True):
            try:
                raw = (self.blobs / digest).read_bytes()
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
                        (document_id, path, ""),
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
        return row

    def status(self, change_id, value):
        with self.store.connect() as db:
            db.execute("UPDATE changes SET status=? WHERE id=?", (value, change_id))
            if value == "applied":
                change = db.execute(
                    "SELECT path,after_hash FROM changes WHERE id=?", (change_id,)
                ).fetchone()
                origins.apply(db, change_id)
                source_bindings.apply(db, change_id)
                if change and change["after_hash"] is None and not self.store.path(change["path"]).is_file():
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
            protocols.set_withdrawal(db, False)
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
                "SELECT * FROM changes WHERE status='prepared'"
            ).fetchall()
        for row in pending:
            path = self.store.path(row["path"])
            current = file_revision(path) if path.is_file() else None
            self.status(
                row["id"],
                "applied"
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
            entry = decode_external(journal.read_bytes(), self.state, self.store.root, self.store.vault_id)
        if expected is not None and entry != expected:
            raise WikiError("The original application mutation intent changed; retained without replacement", 409)
        return entry

    def write(self, relative, raw, expected_revision, actor, reason):
        with self.locked():
            return self.write_locked(relative, raw, expected_revision, actor, reason)

    def write_locked(
        self, relative, raw, expected_revision, actor, reason, management=_UNCHANGED,
        publication=None, restore_document_id=None, target_document_id=None,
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
        if target_document_id is not None:
            target = self.store.resolve_identity(target_document_id)
            if target is None or target["id"] != target_document_id or target["path"] is None:
                raise WikiError("The selected candidate document is unavailable; evidence retained for manual review", 409)
            relative = target["path"]
            if isinstance(management, dict):
                management = {**management, "path": relative}
        path = self.store.path(relative)
        if path.exists() and not path.is_file():
            raise WikiError("The target is not a regular file", 409)
        before = read_document_bytes(path, label=relative) if path.is_file() else None
        identity = path.stat() if before is not None else None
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
                restored = db.execute(
                    "SELECT path FROM document_identities WHERE id=?", (restore_document_id,)
                ).fetchone() if restore_document_id else None
                self.store.detach_path(db, relative)
                if restored is not None and restored["path"] in {None, relative}:
                    db.execute(
                        "UPDATE document_identities SET path=?,file_key='' WHERE id=?",
                        (relative, restore_document_id),
                    )
        if raw is None and management is _UNCHANGED:
            management = None
        if operation not in {"save", "organize"} and before is not None and before == raw:
            from .operations import record

            document = self.store.read(relative, length=1, expected_revision=current)
            self.blob(before)
            with self.store.connect() as db:
                receipt = record(db, doc_id=document["id"], path=relative, before=current, after=current, operation=operation, reason=reason, publication=publication, details=operation_details, store=self.store)
            from .readback import response

            return response(self.store, {"path": relative, "revision": current, "change_id": None, "receipt_id": receipt, "changed": False, **self.store.index_state()})
        row = self.record(relative, before, raw, actor, reason, "prepared", management, publication=publication, operation=operation, operation_details=operation_details, origin_state=origin_state, origin_builder=origin_builder, source_plan=source_plan)
        # flock coordinates Octopus writers, not an external editor. Preparing
        # the durable journal can take time: validate both identity and bytes
        # again before changing the live file. This is not a filesystem CAS;
        # an editor ignoring the lock can still race the final syscall.
        # Only the live writer can prove it rejected an existing-document
        # publication before replacement. Recovery cannot infer this from bytes.
        refused = "rejected" if publication and not publication.get("reservation_id") else "conflict"

        def check_target():
            if publication:
                from . import grants

                try:
                    with self.store.connect() as db:
                        grants.check_write(db, self.store, publication, relative, change_id=row["id"])
                except grants.NavigationDrift:
                    # The navigation proof includes the live target and all
                    # link inputs. A revoked writer must leave preparation intact.
                    self.status(row["id"], refused)
                    raise
            live = None
            try:
                target = self.store.path(relative)
                live = read_document_bytes(target, label=relative) if target.is_file() else None
                stat = target.stat() if target.exists() else None
                def fingerprint(value):
                    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns) if value else None
                unchanged = target == path and live == before and fingerprint(stat) == fingerprint(identity)
            except DocumentTooLarge:
                self.status(row["id"], refused)
                raise
            except (OSError, WikiError):
                unchanged = False
            if not unchanged:
                self.status(row["id"], refused)
                # Keep the original preimage and proposal, and separately
                # retain the observed human bytes. Recovery never applies a
                # conflict, including one whose bytes equal our proposed bytes.
                self.record(relative, live, raw, actor, reason + "; target changed during journal preparation", "conflict", proposal={
                    "job_id": publication["job_id"], "source_doc": publication["source_doc"], "source_path": publication["source_path"],
                    "expected_revision": expected_revision,
                } if publication else None)
                raise WikiError(f"Target changed during journal preparation; proposal retained as change {row['id']}", 409)
        check_target()
        with file_effect(self.store.health):
            if raw is None:
                path.unlink(missing_ok=True)
            else:
                atomic(path, raw, before_replace=check_target)
            # A new nested path also publishes its ancestor directory entries.
            for directory in path.parents:
                sync_directory(directory)
                if directory == self.store.root:
                    break
        self.status(row["id"], "applied")
        if raw is not None and history_text(relative):
            try:
                with self.store.connect() as db:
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
                # An external replacement can prevent status() from detaching
                # the path. Retiring its old projection still invalidates pages.
                self.store._remove_projection(db, relative)
                from . import catalog

                catalog.finish(db)
        return self.applied_result(row, relative, raw)

    def applied_result(self, row, relative, raw):
        with self.store.connect() as db:
            receipt = db.execute("SELECT id FROM operation_receipts WHERE change_id=?", (row["id"],)).fetchone()
        from .readback import response

        result = {"change_id": row["id"], "path": relative, "revision": row["after_hash"], "receipt_id": receipt[0] if receipt else None, "changed": True, **self.store.index_state()}
        return response(self.store, result) if raw is not None else result

    def history(self, path, offset=0, limit=50):
        with self.locked():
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
                raw = (self.blobs / row["after_hash"]).read_bytes()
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
            result = self.write_locked(
                row["path"],
                raw,
                expected_revision,
                actor,
                f"Restore {change_id} {side} as a new revision",
                management,
                restore_document_id=row["document_id"],
                target_document_id=row["document_id"] if proposal and proposal.get("operation") == "reread-and-organize" else None,
                origin_builder=restored_origin,
                source_plan={"plan": selected_sources},
            )
            self.resolve_proposals([change_id])
            return result

    def resolve_proposals(self, change_ids):
        with self.locked():
            with self.store.connect() as db:
                for change_id in change_ids:
                    db.execute(
                        "UPDATE change_retention SET resolved_at=? WHERE change_id=? AND EXISTS(SELECT 1 FROM changes WHERE id=? AND status IN ('conflict','rejected'))",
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
                with (directory / name).open("rb") as handle:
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
            relative: self.store.path(relative).read_bytes()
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
                    with path.open("rb") as handle:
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
                    app_trash.verify_restore_binding(db, entry, True)
                else:
                    key = self.store.file_key(self.store.path(target_path).stat())
                if restored and restored.get("document_id"):
                    self._attach_restored(db, restored, key)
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
                    # The event stream may have moved a successor here since
                    # the deletion snapshot. Only the original binding ends.
                    if db.execute("SELECT 1 FROM document_identities WHERE path=? AND id=?",
                                  (relative, doc_id)).fetchone():
                        self.store.detach_path(db, relative)
            elif raw is not None:
                with self._connection(transaction) as db:
                    self.store._index(db, relative, raw=raw)
                    if entry["version"] == 3 and entry["reason"] == "restore":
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
        with self.locked():
            return self._snapshots()

    def _snapshots(self):
        directory = self.state / "snapshots"
        retired = {
            path.stem: json.loads(path.read_text())
            for path in (self.state / "retired-snapshots").glob("*.json")
        }
        return {
            "items": [
                json.loads(path.read_text()) | {"recoverable": True}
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
        manifest = json.loads(file.read_text())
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
