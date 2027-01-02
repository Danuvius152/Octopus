"""Persistent, account-scoped curator work with observable item outcomes."""

import asyncio
import copy
import hashlib
import json
import logging
import threading
import uuid
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..aio import complete_cleanup
from ..config import settings
from ..db.base import DatabaseAdmissionExpired, DatabaseBusy
from ..mcp_identity import McpScope, close_work
from ..sessions.runtime_types import SessionOwnerUnavailable
from . import (
    grants,
    job_controls,
    job_events,
    job_execution,
    job_items,
    materials,
    source_details,
)
from .curation import WikiCuration
from .formats import MARKDOWN_SQL, is_markdown_maintenance, require_markdown_maintenance
from .history import WikiHistory
from .maintenance_contract import MAINTENANCE_OPERATIONS
from .registry import registry
from .store import WikiDatabaseBusy, WikiError, asset_reason

if TYPE_CHECKING:
    from ..sessions import SessionManager

logger = logging.getLogger(__name__)
DUPLICATE_ITEM_CONFLICT = "Duplicate maintenance items disagree on their observation or retained evidence"


async def _io(function, *args, **kwargs):
    # Native asyncio cancellation must join a writer before its worker is reaped.
    return await registry.run_sync(function, *args, **kwargs)


@dataclass
class JobOwner:
    entered_attempt: int | None = None
    retired: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True)
class JobClaim:
    job_id: str
    vault_id: str
    dispatch: tuple[int, int]


class WikiJobs:
    def __init__(self, user_id, *, store=None, registration=None, caller=None):
        self.user_id = user_id
        self.caller = caller
        self.store = store if store is not None else registry.store(user_id)
        if registration is None:
            with registry.registered(user_id, self.store, caller=caller) as current:
                registration = dict(current)
        self.registration = registration
        with self.store.connect():
            pass  # Check the captured Store's connection guard even with a supplied registration.

    @contextmanager
    def admission_write(self):
        """Keep the request's tool permission through the job admission commit."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.caller is not None:
                self.caller.require_access()
            yield db
            if self.caller is not None:
                self.caller.require_access()

    @staticmethod
    def encode_payload(db, payload, task):
        """Freeze the supplement and its reader requirement with the original job."""
        from . import protocols
        from .tasks import tasks

        note = tasks.maintenance_note(task, payload.get("material", ""))
        if note:
            protocols.advance_registration(db, protocols.COMMAND_NOTES)
            payload = payload | {"command_note": note}
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def request_hash(request):
        return hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def previous_request(self, key, request, *, db=None):
        if db is None:
            with self.store.connect() as connection:
                return self.previous_request(key, request, db=connection)
        alias = db.execute("SELECT * FROM job_requests WHERE request_key=?", (key,)).fetchone()
        previous = db.execute("SELECT * FROM jobs WHERE request_key=?", (key,)).fetchone()
        if alias:
            if alias["request_hash"] != self.request_hash(request):
                raise WikiError("Idempotency key already names a different maintenance request", 409)
            return self.get(alias["job_id"], db=db)
        if previous:
            if job_items.decode_payload(previous["payload"]).get("request") != request:
                raise WikiError("Idempotency key already names a different maintenance request", 409)
            return self.get(previous["id"], db=db)
        return None

    def app_replay_actor(self, actor):
        """Old App routes recorded both credentials as the bound App.

        Only an authenticated owner on that route can recover an exact receipt.
        Never use this actor for a new admission, alias or subscription.
        """
        caller = self.caller
        if (caller is None or caller.app_id is None or caller.account is None
                or caller.account.token_hash is None or actor != "human"):
            return None
        from .maintenance_contract import actor_for

        return actor_for(None, caller.app_id)

    def app_replay_request(self, db, key, request):
        actor = self.app_replay_actor(request.get("actor"))
        if actor is None:
            return None
        original = request | {"actor": actor}
        if db.execute("SELECT 1 FROM job_requests WHERE request_key=? AND request_hash=?",
                      (key, self.request_hash(original))).fetchone():
            return original
        return None

    def subscribe(self, db, job_id, requester):
        if requester is not None and requester.owner != self.user_id:
            raise WikiError("Maintenance notifications belong to the original account", 403)
        return job_events.subscribe(db, job_id, requester)

    @staticmethod
    def effect_paths(db, job):
        """Include effective destinations even when the submitted paths were empty."""
        grant = job.get("grant") or {}
        return tuple(dict.fromkeys(
            [item["path"] for item in job["items"] if item.get("path")]
            + [row[0] for row in db.execute("SELECT path FROM wiki_path_reservations WHERE job_id=?", (job["id"],))]
            + [item["current_path"] for item in grant.get("selected_documents", ()) if item.get("current_path")]
        ))

    @staticmethod
    def source_intent(sources):
        """Validated sources have stable IDs; their current paths are presentation."""
        return [(source["doc"], source["revision"], source["location"]) for source in sources]

    def replay(self, key, request, *, task=None, mcp_scope=None, requester=None, alias_job=None, alias_sources=None):
        """Even an idempotent return admits its subscriber in the final writer TX."""
        with registry.registered(self.user_id, self.store, self.registration, caller=self.caller), self.admission_write() as db:
            from .tasks import tasks

            tasks.require_submission(task, request, self.store, db, mcp_scope, self.registration)
            original = self.app_replay_request(db, key, request)
            previous = self.previous_request(key, original or request, db=db)
            new_alias = previous is None and alias_job is not None
            if new_alias:
                previous = self.get(alias_job, db=db)
            if previous is not None:
                tasks.require_submission(task, request, self.store, db, mcp_scope, self.registration,
                                         actual_paths=self.effect_paths(db, previous))
            if original is not None:
                return previous
            if new_alias and previous["status"] in {"queued", "running", "interrupted"}:
                payload = previous["payload"]
                if (payload["scope"] != request["scope"]
                        or payload.get("command_note", "") != tasks.maintenance_note(task, request["material"])
                        or self.source_intent(payload["sources"]) != self.source_intent(alias_sources)):
                    raise WikiError(
                        "The existing material has a pending job with different maintenance intent; inspect it before submitting article maintenance",
                        409, response={"code": "maintenance_intent_conflict", "existing_job": self.summary(previous)},
                    )
            if new_alias:
                db.execute("INSERT INTO job_requests VALUES(?,?,?)", (key, self.request_hash(request), alias_job))
            if previous is not None:
                self.subscribe(db, previous["id"], requester)
        if previous is not None and previous["status"] == "queued":
            worker.wake(self.user_id)
        return previous

    @staticmethod
    def public(row):
        result = dict(row)
        result["payload"] = job_items.decode_payload(result["payload"])
        result["items"] = job_items.decode(result["items"])
        try:
            result["attempt_errors"] = json.loads(result["attempt_errors"])
        except (TypeError, ValueError) as error:
            raise WikiError("Original attempt diagnostics are malformed; durable evidence retained", 503) from error
        if (not isinstance(result["attempt_errors"], dict)
                or any(not key.isdecimal() or not isinstance(error, str) for key, error in result["attempt_errors"].items())):
            raise WikiError("Original attempt diagnostics are malformed; durable evidence retained", 503)
        result["progress"] = {
            "total": len(result["items"]),
            "completed": sum(i["status"] == "done" for i in result["items"]),
            "attention": sum(i["status"] in {"attention", "unknown", "verifying", "excluded"} for i in result["items"]),
            "failed": sum(i["status"] == "failed" for i in result["items"]),
        }
        return result

    def get(self, job_id, *, db=None):
        from .maintenance_selections import evidence

        if db is None:
            with self.store.connect() as connection:
                # Job items, receipts, grant and version must describe one commit.
                connection.execute("BEGIN")
                return self.get(job_id, db=connection)
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        receipts = [dict(receipt) for receipt in db.execute("""SELECT r.*,
            CASE WHEN r.change_id IS NULL THEN 'applied' ELSE coalesce(c.status,'unknown') END AS status
            FROM operation_receipts r LEFT JOIN changes c ON c.id=r.change_id WHERE r.job_id=? ORDER BY r.rowid""", (job_id,))]
        if row is None:
            raise WikiError("Maintenance job not found", 404)
        for receipt in receipts:
            receipt["details"] = json.loads(receipt["details"])
        return self.public(row) | job_events.metadata(db, job_id) | {
            "receipts": receipts, "selection_evidence": evidence(db, job_id), "grant": grants.view(db, job_id)}

    @staticmethod
    def summary(row, *, exact_key=False):
        """Navigation omits source material, instructions and individual receipts."""
        result = {key: row[key] for key in ("id", "request_key", "status", "session_id", "created_at", "updated_at")}
        result.update({key: row[key] for key in ("state_version", "attempt", "settlement_phase") if key in row.keys()})
        if not exact_key and len(result["request_key"]) > 1024:
            result["request_key"] = result["request_key"][:1024]
            result["request_key_truncated"] = True
        items = job_items.decode(row["items"])
        result["progress"] = {
            "total": len(items),
            "completed": sum(item["status"] == "done" for item in items),
            "attention": sum(item["status"] in {"attention", "unknown", "verifying", "excluded"} for item in items),
            "failed": sum(item["status"] == "failed" for item in items),
        }
        error = row.get("error") if isinstance(row, dict) else row["error"]
        if error:
            result["error"] = error[:1024]
            result["error_truncated"] = len(error) > 1024
        return result

    def list(self, offset: int = 0, limit: int = 30, *, view: str = "full",
             idempotency_key: str | None = None, model_response: bool = False) -> dict[str, Any]:
        if offset < 0 or not 1 <= limit <= 100:
            raise WikiError("Invalid maintenance pagination", 422)
        if view not in {"compact", "full"}:
            raise WikiError("Invalid maintenance view", 422)
        columns = "j.*" if view == "full" else "j.id,j.request_key,j.status,j.error,j.session_id,j.created_at,j.updated_at,j.items"
        columns += ",s.state_version,s.attempt,s.settlement_phase"
        condition = ""
        parameters: list[str | int] = []
        if idempotency_key is not None:
            condition = " WHERE j.request_key=? OR j.id=(SELECT job_id FROM job_requests WHERE request_key=?)"
            parameters.extend((idempotency_key, idempotency_key))
        with self.store.connect() as db:
            rows = db.execute(
                f"SELECT {columns} FROM jobs j JOIN wiki_job_state s ON s.job_id=j.id{condition} ORDER BY j.created_at DESC LIMIT ? OFFSET ?",  # noqa: S608
                (*parameters, limit + 1, offset),
            ).fetchall()
        result = {
            "items": [(self.summary(row, exact_key=model_response) if view == "compact" else self.public(row)) for row in rows[:limit]],
            "next_offset": offset + limit if len(rows) > limit else None,
        }
        if model_response and view == "compact":
            from .model_response import page

            return page(result["items"], result, offset, offset + len(rows), lambda following: None)
        return result

    def require_current_selection(self, db, item, selector=None):
        current = db.execute("SELECT path,revision FROM documents WHERE id=?", (item["doc"],)).fetchone()
        identity = self.store.resolve_identity(selector, db=db) if selector is not None else None
        if (current is None or (current["path"], current["revision"]) != (item["path"], item["revision"])
                or selector is not None and (identity is None or (identity["id"], identity["path"]) != (item["doc"], item["path"]))):
            raise WikiError("Selected document identity or revision changed before admission", 409)

    @staticmethod
    def inspect_item_matches(items):
        unique = {}
        conflicts = set()
        for item in items:
            key = job_execution.item_key(item)
            existing = unique.setdefault(key, item)
            if existing is not item and json.dumps(existing, sort_keys=True) != json.dumps(item, sort_keys=True):
                conflicts.add(key)
        return list(unique.values()), conflicts

    @classmethod
    def merge_matching_items(cls, items):
        unique, conflicts = cls.inspect_item_matches(items)
        if conflicts:
            raise WikiError(DUPLICATE_ITEM_CONFLICT, 409)
        return unique

    def enqueue(self, key, payload, items, *, task=None, mcp_scope=None, requester=None, selectors=None,
                initial_status: str = "queued"):
        if initial_status not in {"queued", "completed"}:
            raise ValueError("Unsupported initial job status")
        creation = payload.get("creation")
        grants.creation_policy(task, creation)
        replayed = self.replay(key, payload.get("request", payload), task=task, mcp_scope=mcp_scope, requester=requester)
        if replayed is not None:
            return replayed
        job_id = uuid.uuid4().hex
        outputs = grants.targets(self.store, creation.get("paths") or [f"Library/Inbox/{job_id}-knowledge.md"]) if creation else []
        material = (grants.targets(self.store, [payload.get("target") or f"Library/Inbox/{job_id}.md"])[0]
                    if payload.get("material") and not items else None)
        with WikiHistory(self.store).locked(), registry.registered(self.user_id, self.store, self.registration, caller=self.caller), self.admission_write() as db:
            from .tasks import tasks

            effects = [item["path"] for item in items if item.get("path")]
            effects += [item["path"] for item in outputs]
            if material is not None:
                effects.append(material["path"])
            policy = tasks.require_submission(task, payload, self.store, db, mcp_scope, self.registration,
                                              actual_paths=effects)
            if selectors is not None:
                for selector, item in zip(selectors, items, strict=True):
                    self.require_current_selection(db, item, selector)
                items = self.merge_matching_items(items)
            else:
                for item in items:
                    if item.get("doc") and item.get("revision") and item.get("status") != "done":
                        self.require_current_selection(db, item)
            alias = db.execute("SELECT * FROM job_requests WHERE request_key=?", (key,)).fetchone()
            if alias:
                if alias["request_hash"] != self.request_hash(payload.get("request", payload)):
                    raise WikiError("Idempotency key already names a different submission", 409)
                previous_job = self.get(alias["job_id"], db=db)
                tasks.require_submission(task, payload, self.store, db, mcp_scope, self.registration,
                                         actual_paths=self.effect_paths(db, previous_job))
                self.subscribe(db, alias["job_id"], requester)
                return self.get(alias["job_id"], db=db)
            raw = self.encode_payload(db, payload, task)
            digest = hashlib.sha256(raw.encode()).hexdigest()
            previous = db.execute(
                "SELECT * FROM jobs WHERE request_key=?", (key,)
            ).fetchone()
            if previous:
                if previous["payload_hash"] != digest:
                    raise WikiError(
                        "Idempotency key already names a different submission", 409
                    )
                previous_job = self.get(previous["id"], db=db)
                tasks.require_submission(task, payload, self.store, db, mcp_scope, self.registration,
                                         actual_paths=self.effect_paths(db, previous_job))
                self.subscribe(db, previous["id"], requester)
                return self.get(previous["id"], db=db)
            now = datetime.now(UTC).isoformat()
            db.execute(
                "INSERT INTO jobs(id,request_key,payload_hash,payload,status,items,error,session_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    key,
                    digest,
                    raw,
                    initial_status,
                    job_items.encode(items),
                    None,
                    None,
                    now,
                    now,
                ),
            )
            db.execute("INSERT INTO job_requests VALUES(?,?,?)", (key, self.request_hash(payload.get("request", payload)), job_id))
            created = grants.issue(db, self.registration, job_id, items, policy=policy,
                                   creation=creation, outputs=outputs, material=material)
            if created:
                db.execute("UPDATE jobs SET items=? WHERE id=?", (job_items.encode([*items, *created]), job_id))
            self.subscribe(db, job_id, requester)
        if initial_status == "queued":
            worker.wake(self.user_id)
        return self.get(job_id)

    def update(self, job_id, *, expected_status=None, dispatch=None, **fields):
        permitted = {"status", "items", "error", "session_id"}
        if set(fields) - permitted:
            raise ValueError("Invalid job update")
        if (dispatch is not None and expected_status == "running"
                and fields.get("status") in {"failed", "completed_with_attention"}
                and "items" in fields):
            raise ValueError("Terminal dispatch update cannot accept full items override")
        fields["updated_at"] = datetime.now(UTC).isoformat()
        if "items" in fields:
            fields["items"] = job_items.encode(fields["items"])
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if dispatch is not None and job_events.dispatch_identity(db, job_id) != dispatch:
                return self.get(job_id, db=db)
            if (dispatch is not None and expected_status == "running"
                    and fields.get("status") in {"failed", "completed_with_attention"}):
                # A live worker can prove no request was prepared for these
                # paths. Cold recovery of a running job cannot make that claim.
                row = db.execute("SELECT items,session_id FROM jobs WHERE id=? AND status='running'", (job_id,)).fetchone()
                if row is not None:
                    items = job_items.decode(row["items"])
                    pending = [item for item in items if self._pending_creation(item)]
                    for item in pending:
                        item["worker_request"] = {"attempt": dispatch[0], "phase": "rejected",
                                                  "disposition": "not_admitted"}
                    for item in items:
                        ref = item.get("worker_request")
                        if (fields["status"] == "failed" and ref and ref.get("request_id") and ref.get("attempt") == dispatch[0]
                                and row["session_id"] and ref.get("session_id") == row["session_id"]):
                            ref["pending_archive_dispatch"] = dispatch[1]
                    fields["items"] = job_items.encode(items)
            retained_error = (",attempt_errors=CASE WHEN error IS NULL THEN attempt_errors ELSE json_set(attempt_errors,"
                              "'$.\"'||(SELECT attempt FROM wiki_job_state WHERE job_id=jobs.id)||'\"',error) END"
                              if "error" in fields else "")
            db.execute(
                "UPDATE jobs SET "
                + ",".join(f"{key}=?" for key in fields)
                + retained_error
                + " WHERE id=?"
                + (" AND status=?" if expected_status else ""),
                [
                    *fields.values(),
                    job_id,
                    *([expected_status] if expected_status else []),
                ],
            )
        return self.get(job_id)

    def maintain(
        self, key, material, scope, paths, target, sources, actor, created_changes=None, *, review=None, selection_task=None,
        selection_id=None, selection_ordinal=None, mcp_scope: McpScope | None = None, creation=None, requester=None
    ):
        from .maintenance_selections import validate_pair

        validate_pair(selection_id, selection_ordinal, review)
        if requester is None and selection_task is not None:
            requester = job_events.from_task(selection_task)
        if review is not None:
            if creation is not None:
                raise WikiError("Checked daily maintenance cannot request new pages", 422)
            from .maintenance_admission import admit

            return admit(self, key, material, paths, target, sources, actor, created_changes or {}, review,
                         selection_task, selection_id=selection_id, selection_ordinal=selection_ordinal,
                         mcp_scope=mcp_scope, requester=requester)
        with WikiHistory(self.store).locked():
            return self._maintain(key, material, scope, paths, target, sources, actor, created_changes,
                                  task=selection_task, mcp_scope=mcp_scope, creation=creation, requester=requester)

    def _maintain(
        self, key, material, scope, paths, target, sources, actor, created_changes=None, *, task=None, mcp_scope=None, creation=None, requester=None
    ):
        created_changes = created_changes or {}
        if not key.strip() or not (material.strip() or paths or creation):
            raise WikiError(
                "Maintenance requires a key and material or explicit paths", 422
            )
        if material and paths:
            raise WikiError("Choose new material or explicitly selected files", 422)
        if not material and not paths and not creation:
            raise WikiError(
                "Select files for maintenance; citations are read-only sources", 422
            )
        request = {
            "material": material,
            "scope": scope,
            "paths": paths,
            "target": target,
            "sources": sources,
            "actor": actor,
            "created_changes": created_changes,
        }
        if creation is not None:
            from .contracts import CreationRequest

            creation = CreationRequest.model_validate(creation).model_dump()
            grants.creation_policy(task, creation)
            request["creation"] = creation
        previous = self.replay(key, request, task=task, mcp_scope=mcp_scope, requester=requester)
        if previous:
            return previous
        refs = WikiCuration(self.store).sources(sources)
        if target:
            self.store.path(target)
            if (
                not target.startswith("Library/")
                or Path(target).suffix.lower() != ".md"
                or asset_reason(target)
            ):
                raise WikiError(
                    "New notes belong in a Library category or Library/Inbox", 422
                )
        selected = []
        if created_changes and (material or set(created_changes) != set(paths)):
            raise WikiError("The new-file manifest must match the selected files", 422)
        for path in paths:
            self.store.path(path)
            document = self.store.read(path, length=1)
            require_markdown_maintenance(document["path"])
            if created_changes:
                with self.store.connect() as db:
                    change = db.execute(
                        "SELECT c.path, c.before_hash, c.status, c.after_hash, "
                        "r.document_id AS retention_document_id "
                        "FROM changes c LEFT JOIN change_retention r ON r.change_id = c.id "
                        "WHERE c.id=?",
                        (created_changes[path],),
                    ).fetchone()
                if (
                    not change
                    or change["path"] != path
                    or change["before_hash"] is not None
                    or change["status"] != "applied"
                    or change["after_hash"] != document["revision"]
                ):
                    raise WikiError(
                        "A new-file manifest requires the current creation change for each file",
                        403,
                    )
                if not change["retention_document_id"] or change["retention_document_id"] != document["id"]:
                    raise WikiError("The creation receipt belongs to a different document identity", 403)
            item = {
                    "status": "pending",
                    "path": document["path"],
                    "doc": document["id"],
                    "revision": document["revision"],
                    "quality": document["quality"],
                }
            selected.append(item)
        payload = {
            "kind": "submission" if material else "curation",
            "new_only": bool(material or created_changes),
            "material": material,
            "scope": scope,
            "paths": list(dict.fromkeys(paths)),
            "target": target,
            "sources": refs,
            "actor": actor,
            "request": request,
        }
        if creation is not None:
            payload["creation"] = creation
        if material:
            with self.store.connect() as db:
                pending = db.execute("SELECT id,payload,items FROM jobs WHERE status IN ('queued','running','interrupted') ORDER BY created_at").fetchall()
            for job in pending:
                pending_payload = job_items.decode_payload(job["payload"])
                eligible = (
                    pending_payload.get("kind") == "submission"
                    and (not pending_payload.get("target") or is_markdown_maintenance(pending_payload["target"]))
                    and all(is_markdown_maintenance(item["path"]) for item in job_items.decode(job["items"]))
                )
                if eligible and pending_payload.get("material") == material and pending_payload.get("creation") == creation:
                    return self.replay(key, request, task=task, mcp_scope=mcp_scope,
                                       requester=requester, alias_job=job["id"], alias_sources=refs)
            reused = materials.find(self.store, material.encode(), markdown_only=True)
            if reused and creation is None:
                return self.enqueue(key, payload, [{
                    "doc": reused["id"], "path": reused["path"], "revision": reused["revision"],
                    "quality": reused["quality"], "status": "done", "reused": True,
                    "output": reused["path"], "output_revision": reused["revision"],
                }], task=task, mcp_scope=mcp_scope, requester=requester, initial_status="completed")
            if target and self.store.path(target).exists():
                raise WikiError("New-note target already exists with different material", 409)
        return self.enqueue(key, payload, selected, task=task, mcp_scope=mcp_scope, requester=requester, selectors=paths)

    def curate(self, key, scope, *, requester=None, task=None, mcp_scope=None):
        from .maintenance_contract import actor_for

        if task is not None or mcp_scope is not None:
            raise WikiError("This operation requires the account owner", 403)
        with self.store.connect() as db:
            existing = db.execute(
                "SELECT id FROM jobs WHERE request_key=?", (key,)
            ).fetchone()
        if existing:
            job = self.get(existing[0])
            if (
                job["payload"]["kind"] != "curation"
                or job["payload"]["scope"] != scope
                or job["payload"].get("paths")
            ):
                raise WikiError("Idempotency key already names a different task", 409)
            with registry.registered(self.user_id, self.store, self.registration, caller=self.caller), self.admission_write() as db:
                from .tasks import tasks

                tasks.require_submission(task, {"actor": actor_for(task)}, self.store, db, mcp_scope, self.registration,
                                         actual_paths=self.effect_paths(db, job))
                self.subscribe(db, job["id"], requester)
                result = self.get(job["id"], db=db)
            if result["status"] == "queued":
                worker.wake(self.user_id)
            return result
        self.store.refresh()
        with self.store.connect() as db:
            documents = db.execute(
                "SELECT d.* FROM documents d WHERE d.kind='original' AND " + MARKDOWN_SQL + " ORDER BY d.path"
            ).fetchall()
        items = [
            {
                "doc": row["id"],
                "path": row["path"],
                "revision": row["revision"],
                "quality": row["quality"],
                "status": "pending",
            }
            for row in documents
            if is_markdown_maintenance(row["path"])
        ]
        return self.enqueue(
            key,
            {
                "kind": "curation",
                "scope": scope,
                "new_only": False,
                "actor": actor_for(task),
            },
            items,
            requester=requester,
            task=task,
            mcp_scope=mcp_scope,
        )

    def require_control(self, job, expected_attempt=None, expected_vault_id=None):
        if ((expected_attempt is not None and expected_attempt != job["attempt"])
                or expected_vault_id is not None and expected_vault_id != self.registration["vault_id"]):
            raise WikiError("The displayed maintenance attempt or vault changed; review current state before controlling it", 409)

    def mark_cancelled(self, job_id, **options):
        job, _ = self._commit_cancel(job_id, **options)
        return job

    def _commit_cancel(self, job_id, *, expected_attempt=None, expected_vault_id=None, operation_id=None, task=None, mcp_scope=None):
        control = job_controls.identity(operation_id, "cancel", {
            "expected_attempt": expected_attempt, "expected_vault_id": expected_vault_id,
        })
        with registry.registered(self.user_id, self.store, self.registration, caller=self.caller):
            with self.admission_write() as db:
                self.require_job_caller(job_id, task, mcp_scope, db=db)
                if job_controls.replay(db, job_id, control):
                    return self.get(job_id, db=db), None
                self.require_control(self.get(job_id, db=db), expected_attempt, expected_vault_id)
                changed = db.execute(
                    "UPDATE jobs SET status='cancelled',updated_at=? WHERE id=? AND status NOT IN ('completed','completed_with_attention','cancelled')",
                    (datetime.now(UTC).isoformat(), job_id),
                ).rowcount
                if changed:
                    # Fence an in-flight archive before commit. Subscribers
                    # re-read under the account lock after commit or rollback.
                    registry.invalidate_dispatch(self.store, job_id)
                job = self.get(job_id, db=db)
                job_controls.record(db, job_id, control)
            # Close the captured Work only after cancellation commits, including
            # when the authorized caller is the same worker being cancelled.
            if job["status"] == "cancelled":
                for item in job["items"]:
                    if work_id := item.get("worker_request", {}).get("work_id"):
                        close_work(work_id)
            # A retry can be cancelled again before claim advances the attempt.
            return job, registry.dispatch_change(self.store, job_id)

    async def cancel(self, job_id, manager, *, expected_attempt=None, expected_vault_id=None, operation_id=None, task=None, mcp_scope=None,
                     effects=None):
        async def mark_and_transfer():
            job, redispatched = await _io(self._commit_cancel, job_id, expected_attempt=expected_attempt,
                                          expected_vault_id=expected_vault_id, operation_id=operation_id, task=task, mcp_scope=mcp_scope)
            if redispatched is not None and job["status"] == "cancelled" and job["settlement_phase"] != "confirmed":
                return WikiWorker.cancel_attempt(self, job, manager, redispatched=redispatched)

        async def begin():
            return await registry.dispatch(mark_and_transfer)

        # A disconnected waiter cannot leave a committed cancellation ownerless.
        stopping = await complete_cleanup(effects.run(begin) if effects is not None else begin())
        if stopping is not None:
            await asyncio.wait({stopping}, timeout=0.05)
            if stopping.done():
                stopping.result()
        return await _io(self.get, job_id)

    def _capture_dispatch(self, job_id, claim=None):
        with registry.registered(self.user_id, self.store, self.registration, caller=self.caller):
            job = self.claimed_job(claim) if claim is not None else self.get(job_id)
            return job, registry.dispatch_change(self.store, job_id)

    async def settle_cancelled(self, job_id, manager, *, io=_io):
        """Explicit evidence verification joins the same original cancellation."""
        job, redispatched = await io(self._capture_dispatch, job_id)
        if job["status"] != "cancelled":
            return
        if self.caller is not None:
            self.caller.require_access()
        cleanup = WikiWorker.cancel_attempt(self, job, manager, verify=True, io=io, redispatched=redispatched)
        if cleanup is not None:
            await asyncio.shield(cleanup)

    async def _finish_cancelled(self, job, manager, *, unprepared=False, io=_io, retry=None) -> bool:
        """Report cleanup completion independently of evidence awaiting human review."""
        job_id = job["id"]
        job = await io(self.get, job_id)
        if job["settlement_phase"] == "confirmed" and not self.unconfirmed(job):
            return True
        try:
            await io(self.require_retired, job, manager=manager)
        except WikiError as error:
            if error.status == 409:
                refs = job_items.references(job["items"])
                if refs and any(not ref.get("retired") and ref.get("phase") != "rejected" for ref in refs):
                    await io(self._record_cancellation_phase, job, "attention", manager=manager)
                return False
            raise
        refs = job_items.references(job["items"])
        unprepared = unprepared or not refs and not job["session_id"] and job["attempt"] == 0
        phase = "confirmed" if unprepared else "attention"
        confirmed = []
        for ref in refs:
            if ref.get("phase") == "rejected" and ref.get("disposition") in {"closed", "not_admitted"}:
                confirmed.append(True)
                continue
            read = partial(self.original_terminal, manager, ref)
            outcome = await retry(read) if retry else await read()
            confirmed.append(outcome is not None)
            if confirmed[-1] and job_execution.is_current(job, ref):
                await io(job_execution.transition, self, job_id, ref, "settled", recording_state="committed", terminal=outcome)
        if refs and all(confirmed):
            phase = "confirmed"
        # Framework ingestion precedes both the material item and the first
        # session. A cold cancellation can prove this boundary from its receipt.
        missing_material = (not job["session_id"] and self.needs_material(job)
                            and all(self._pending_creation(item) for item in job["items"]))
        if not refs and (unprepared or missing_material):
            if await io(self._not_admitted, job, unprepared):
                phase = "confirmed"
            else:
                phase = "attention"
            job = await io(self.get, job_id)
        if not await io(job_execution.reconcile_cancelled_effects, self, job, manager=manager):
            phase = "attention"
        # A confirmed cancellation includes release of its unused creation paths;
        # callers must not observe completion before this owner's cleanup ends.
        await io(self.release_unused, job_id)
        return await io(self._record_cancellation_phase, job, phase, manager=manager)

    def _not_admitted(self, job, unprepared):
        """Require owner proof or an exact framework write before session creation."""
        with WikiHistory(self.store).locked(), registry._account_lock(self.user_id), registry.registration_lock(self.user_id), self.admission_write() as db:
            current = self.get(job["id"], db=db)
            self.require_control(current, job["attempt"], self.registration["vault_id"])
            if (current["status"] != "cancelled" or job_items.references(current["items"])
                    or self.verification_input(current) != self.verification_input(job)
                    or current["session_id"] != job["session_id"] or registry.config(self.user_id) != self.registration):
                raise WikiError("Original cancellation changed before settlement", 409)
            effects = job_execution.possible_effects(current)
            if not unprepared and not effects:
                return False
            if self.needs_material(current) and effects:
                if len(effects) != 1 or effects[0]["operation"] != "ingest":
                    return False
                material = self._verify_ingest(db, current, effects[0])
                current["items"].append(material)
                unprepared = material["status"] == "pending"
            if unprepared:
                for item in current["items"]:
                    item["worker_request"] = {"attempt": current["attempt"], "phase": "rejected", "disposition": "not_admitted"}
            db.execute("UPDATE jobs SET items=? WHERE id=?", (job_items.encode(current["items"]), current["id"]))
            return unprepared

    def _record_cancellation_phase(self, job, phase, *, manager=None) -> bool:
        if phase == "confirmed":
            self.require_retired(job, manager=manager)
        with registry._account_lock(self.user_id), registry.registration_lock(self.user_id), self.admission_write() as db:
            if registry.config(self.user_id) != self.registration:
                raise WikiError("Wiki registration changed before cancellation confirmation", 409)
            # A zero release count can mean a skipped write. Prepared paths
            # retain their evidence, but untouched reservations still need cleanup.
            reserved = db.execute(
                "SELECT 1 FROM wiki_path_reservations WHERE job_id=? AND state='reserved' LIMIT 1", (job["id"],),
            ).fetchone()
            if reserved and phase == "confirmed":
                return False
            job_events.settlement(db, job["id"], job["attempt"], phase)
            return reserved is None

    def release_unused(self, job_id, *, dispatch=None):
        """Release only unstarted paths after the stopped execution has retired."""
        if registry.config(self.user_id) != self.registration:
            return 0
        with self.store.connect() as db:
            grants.require(db)
            job = self.get(job_id, db=db)
            if (job["status"] not in {"cancelled", "failed", "interrupted", "completed", "completed_with_attention"}
                    or not db.execute("SELECT 1 FROM wiki_path_reservations WHERE job_id=? AND state='reserved' LIMIT 1", (job_id,)).fetchone()):
                return 0
        try:
            self.require_retired(job)
        except WikiError as error:
            if error.status == 409:
                return 0
            raise
        # Join existing writers, but do not run publication recovery merely to
        # release an unrelated unstarted path. Its original uncertainty stays put.
        with WikiHistory(self.store).locked(shared=True), registry._account_lock(self.user_id), registry.registration_lock(self.user_id):
            if registry.config(self.user_id) != self.registration:
                return 0
            with self.admission_write() as db:
                if dispatch is not None and job_events.dispatch_identity(db, job_id) != dispatch:
                    return 0
                current = db.execute("SELECT status,session_id,updated_at FROM jobs WHERE id=?", (job_id,)).fetchone()
                if (current["status"], current["session_id"], current["updated_at"]) != (job["status"], job["session_id"], job["updated_at"]):
                    return 0
                return self._release_reserved(db, job)

    def _release_reserved(self, db, job):
        self.require_retired(job)
        return db.execute("UPDATE wiki_path_reservations SET state='released' WHERE job_id=? AND state='reserved'", (job["id"],)).rowcount

    @staticmethod
    def _pending_creation(item):
        return item.get("kind") == "creation" and item["status"] == "pending" and not item.get("worker_request")

    def recover_jobs(self, *, previous_writers_retired=False, db=None):
        """The opening registry holds History and registration through commit."""
        with self.admission_write() if db is None else nullcontext(db) as db:
            grants.block_ungranted(db, self.registration)
            rows = db.execute("SELECT id,items,session_id,status FROM jobs").fetchall()
            for row in rows:
                items = job_items.decode(row["items"])
                before = copy.deepcopy(items)
                if previous_writers_retired:
                    for item in items:
                        for reference in [*item.get("previous_worker_requests", []), *([item["worker_request"]] if item.get("worker_request") else [])]:
                            reference["retired"] = True
                if row["status"] not in {"running", "interrupted"}:
                    if items != before:
                        db.execute("UPDATE jobs SET items=? WHERE id=?", (job_items.encode(items), row["id"]))
                    if row["status"] == "cancelled" and job_events.metadata(db, row["id"])["settlement_phase"] == "pending":
                        job_events.settlement(db, row["id"], job_events.metadata(db, row["id"])["attempt"], "attention")
                    continue
                verify_creation = False
                for item in items:
                    reference = item.get("worker_request")
                    if item.get("status") in {"done", "excluded"}:
                        continue
                    if self._pending_creation(item):
                        reservation = db.execute("""SELECT state FROM wiki_path_reservations
                            WHERE job_id=? AND id=? AND purpose='requested_knowledge_page' AND path=?""",
                            (row["id"], item["reservation_id"], item["path"])).fetchone()
                        if reservation and reservation["state"] != "released":
                            verify_creation = True
                            if reservation["state"] != "reserved":
                                item.update(status="verifying")
                            continue
                    if reference and reference.get("session_id") and reference.get("request_id") and (previous_writers_retired or reference.get("retired")):
                        item.update(status="verifying")
                    else:
                        item.update(status="unknown",
                                    error="Restart found no durable original execution identity; inspect the retained job before new work")
                # A committed framework write can precede the worker's item
                # update. It must be verified before a fresh claim can ingest.
                missing_input = not any(item.get("kind") != "creation" for item in items) and db.execute(
                    "SELECT 1 FROM operation_receipts WHERE job_id=? AND operation='ingest' LIMIT 1",
                    (row["id"],),
                ).fetchone()
                # Interrupted jobs are automatically claimed. A creation with
                # no request needs explicit verification and must stay cancellable.
                if verify_creation:
                    status, reason = "failed", "Verify the original creation reservations before retrying"
                elif missing_input:
                    status, reason = "completed_with_attention", "Verify the original material receipt"
                elif any(item["status"] == "unknown" for item in items) and not any(
                        item["status"] == "verifying" for item in items):
                    status, reason = "completed_with_attention", "No original execution is available for automatic verification"
                else:
                    status, reason = "interrupted", "Verifying original work after server restart"
                db.execute(
                    "UPDATE jobs SET status=?,error=coalesce(error,?),items=? WHERE id=? AND status IN ('running','interrupted')",
                    (status, reason, job_items.encode(items), row["id"]),
                )
            stopped = db.execute("""SELECT id,status,items FROM jobs
                WHERE status IN ('cancelled','failed','completed','completed_with_attention')
                  AND id IN (SELECT job_id FROM wiki_path_reservations WHERE state='reserved')""").fetchall()
            for row in stopped:
                if row["status"] != "cancelled" and any(self._pending_creation(i) for i in job_items.decode(row["items"])):
                    continue
                job = self.get(row["id"], db=db)
                try:
                    self._release_reserved(db, job)
                except WikiError as error:
                    if error.status != 409:
                        raise

    def pending_archives(self) -> Sequence[JobClaim]:
        with self.store.connect() as db:
            rows = db.execute("""SELECT j.id,s.attempt,s.dispatch_generation
                FROM jobs j JOIN wiki_job_state s ON s.job_id=j.id
                WHERE j.status='failed' AND j.session_id IS NOT NULL AND EXISTS (
                    SELECT 1 FROM json_each(j.items) i
                    WHERE json_extract(i.value,'$.worker_request.pending_archive_dispatch')=s.dispatch_generation
                    AND json_extract(i.value,'$.worker_request.attempt')=s.attempt
                    AND json_extract(i.value,'$.worker_request.session_id')=j.session_id)""")
            return [JobClaim(row[0], self.registration["vault_id"], (row[1], row[2])) for row in rows]

    def finish_archive(self, claim):
        with self.admission_write() as db:
            if job_events.dispatch_identity(db, claim.job_id) != claim.dispatch:
                return
            row = db.execute("SELECT items FROM jobs WHERE id=? AND status='failed'", (claim.job_id,)).fetchone()
            if row is None:
                return
            items = job_items.decode(row[0])
            changed = False
            for item in items:
                ref = item.get("worker_request", {})
                if (ref.get("attempt"), ref.get("pending_archive_dispatch")) == claim.dispatch:
                    del ref["pending_archive_dispatch"]
                    changed = True
            if changed:
                db.execute("UPDATE jobs SET items=? WHERE id=?", (job_items.encode(items), claim.job_id))

    def capture_claim(self, job_id) -> JobClaim:
        with self.store.connect() as db:
            return JobClaim(job_id, self.registration["vault_id"], job_events.dispatch_identity(db, job_id))

    def claimed_job(self, claim: JobClaim):
        if claim.vault_id != self.registration["vault_id"]:
            return None
        with self.store.connect() as db:
            db.execute("BEGIN")
            if job_events.dispatch_identity(db, claim.job_id) != claim.dispatch:
                return None
            return self.get(claim.job_id, db=db)

    def next_queued(self):
        claim = self.claim_next()
        return claim.job_id if claim else None

    def claim_next(self) -> JobClaim | None:
        """Read the resulting attempt and generation in the claim transaction."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            grants.block_ungranted(db, self.registration)
            row = db.execute(
                """UPDATE jobs SET status='running',error=NULL,
                attempt_errors=CASE WHEN error IS NULL THEN attempt_errors ELSE json_set(attempt_errors,
                  '$."'||(SELECT attempt FROM wiki_job_state WHERE job_id=jobs.id)||'"',error) END
                WHERE id=(SELECT id FROM jobs WHERE status IN ('queued','interrupted') ORDER BY created_at LIMIT 1)
                  AND status IN ('queued','interrupted') RETURNING id"""
            ).fetchone()
            if row is None:
                return None
            return JobClaim(row[0], self.registration["vault_id"], job_events.dispatch_identity(db, row[0]))

    def prepare_claimed_items(self, job):
        """Coalesce identical entries, or identify the keys too ambiguous to recover."""
        items, conflicts = self.inspect_item_matches(job["items"])
        if conflicts or len(items) == len(job["items"]):
            return job, conflicts
        with registry.registered(self.user_id, self.store, self.registration), self.admission_write() as db:
            current = self.get(job["id"], db=db)
            if current["status"] == "cancelled":
                return current, conflicts
            if current["status"] != "running" or current["state_version"] != job["state_version"]:
                raise WikiError("The claimed maintenance job changed before its duplicate items could be merged", 409)
            db.execute("UPDATE jobs SET items=?,updated_at=? WHERE id=?",
                       (job_items.encode(items), datetime.now(UTC).isoformat(), job["id"]))
            return self.get(job["id"], db=db), conflicts

    def ingest(self, job_id):
        history = WikiHistory(self.store)
        with history.locked(), registry._account_lock(self.user_id), registry.registration_lock(self.user_id):
            if registry.config(self.user_id) != self.registration:
                raise WikiError("Wiki registration changed before material ingestion", 409)
            job = self.get(job_id)
            if job["status"] == "cancelled":
                return None
            payload = job["payload"]
            path = payload.get("target") or f"Library/Inbox/{job_id}.md"
            require_markdown_maintenance(path)
            existing = materials.find(self.store, payload["material"].encode(), markdown_only=True)
            if existing:
                with self.store.connect() as db:
                    own_creation = db.execute("""SELECT 1 FROM changes c JOIN change_retention r ON r.change_id=c.id
                      WHERE c.path=? AND c.reason=? AND c.status='applied' AND c.before_hash IS NULL
                        AND r.document_id=?""", (existing["path"], f"Ingest job {job_id}", existing["id"])).fetchone()
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    grants.bind_document(db, job_id, existing["id"], existing["path"], existing["revision"], "material")
                return existing | {"reused": not bool(own_creation)}
            target = self.store.path(path)
            if target.exists():
                current = self.store.read(path, length=1)
                with self.store.connect() as db:
                    receipt = db.execute("""SELECT 1 FROM changes c JOIN change_retention r ON r.change_id=c.id
                      WHERE c.path=? AND c.reason=? AND c.status='applied' AND c.before_hash IS NULL
                        AND r.document_id=?""", (path, f"Ingest job {job_id}", current["id"])).fetchone()
                if not receipt:
                    raise WikiError(
                        "New-note target already exists; the original was not overwritten",
                        409,
                    )
            else:
                from .material_proof import ingest

                with self.store.connect() as db:
                    reservation = db.execute("SELECT id FROM wiki_path_reservations WHERE job_id=? AND purpose='framework_material' AND state='reserved'", (job_id,)).fetchone()
                if not reservation:
                    raise WikiError("Material creation needs verification of its admitted reservation", 409)
                history.write_locked(
                    path,
                    payload["material"].encode(),
                    None,
                    payload["actor"],
                    f"Ingest job {job_id}",
                    origin_builder=ingest(job_id),
                    operation="ingest",
                    publication={"job_id": job_id, "session_id": None, "source_doc": None,
                                 "source_path": path, "input_revision": None,
                                 "reservation_id": reservation[0], "framework_material": True},
                )
            return self.store.read(path, length=1)

    def require_retired(self, job, *, manager=None):
        """A terminal database row cannot stand in for execution retirement."""
        job_execution.require_retired(self.store, job, manager=manager)

    def readmit(self, job_id: str, paths: Sequence[str], creation: Any = None, *,
                expected_attempt: int | None = None, expected_vault_id: str | None = None,
                operation_id: str | None = None, requester: Any = None) -> dict[str, Any]:
        """Owner-only re-admission preserves the old job, key, payload and receipts."""
        from .contracts import GrantReadmissionRequest

        intent = GrantReadmissionRequest(paths=list(paths), creation=creation).model_dump()
        intent = {key: intent[key] for key in ("paths", "creation")}
        paths = intent["paths"]
        creation = intent["creation"]
        encoded = json.dumps(intent, ensure_ascii=False, sort_keys=True)
        request_hash = hashlib.sha256(encoded.encode()).hexdigest()
        control = job_controls.identity(operation_id, "readmit", intent | {
            "expected_attempt": expected_attempt, "expected_vault_id": expected_vault_id,
        })
        with WikiHistory(self.store).locked(), registry.registered(self.user_id, self.store, self.registration, caller=self.caller):
            job = self.get(job_id)
            with self.store.connect() as db:
                if job_controls.replay(db, job_id, control):
                    return job
            self.require_control(job, expected_attempt, expected_vault_id)
            with self.store.connect() as db:
                accepted = db.execute("SELECT request_hash FROM wiki_grant_readmissions WHERE job_id=? AND registration_generation=?",
                                      (job_id, self.registration["registration_generation"])).fetchone()
                if accepted:
                    if accepted[0] != request_hash:
                        raise WikiError("This job was already re-admitted with a different finite scope", 409)
                    return job
            if reason := self.control_blockers(job)["readmit"]:
                raise WikiError(reason, 409)
            payload = job["payload"]
            selected = []
            material_target = None
            material = payload.get("material", "")
            if material:
                if paths:
                    raise WikiError("Material re-admission retains its original input; do not select other existing files", 422)
                if job["grant"]:
                    with self.store.connect() as db:
                        recorded = db.execute("SELECT path,output_revision,change_id FROM wiki_path_reservations WHERE job_id=? AND purpose='framework_material' AND state IN ('prepared','blocked')", (job_id,)).fetchone()
                    if recorded:
                        self.store.read(recorded["path"], length=1, expected_revision=recorded["output_revision"])
                        with self.admission_write() as db:
                            grants.settle_creation(db, self.store, recorded["change_id"])
                        job = self.get(job_id)
                reused = materials.find(self.store, material.encode(), markdown_only=True)
                if reused:
                    selected = [{"doc": reused["id"], "path": reused["path"], "revision": reused["revision"],
                                 "quality": reused["quality"], "status": "pending"}]
                else:
                    material_target = grants.targets(self.store, [payload.get("target") or f"Library/Inbox/{job_id}.md"])[0]
            else:
                if not paths and not creation:
                    raise WikiError("Select a finite set of existing notes or explicit new pages", 422)
                for path in paths:
                    current = self.store.read(path, length=1)
                    if not grants._literal_target(current["path"], existing=True):
                        raise WikiError("Re-admission is limited to exact Library Markdown targets", 422)
                    selected.append({"doc": current["id"], "path": current["path"], "revision": current["revision"],
                                     "quality": current["quality"], "status": "pending"})
            previous_reservations = job["grant"]["reservations"] if job["grant"] else []
            eligible = self.retry_targets(job, readmission=True)
            existing_creations = []
            reacquire = []
            if creation and job["grant"]:
                requested = creation.get("paths") or [f"Library/Inbox/{job_id}-knowledge.md"]
                by_path = {row["path"]: row for row in previous_reservations}
                for path in requested:
                    reservation = by_path.get(path)
                    item = next((item for item in job["items"] if item.get("reservation_id") == (reservation or {}).get("id")), None)
                    if reservation is None or item is None or job_execution.item_key(item) not in eligible:
                        raise WikiError("Re-admission must retain an original unfinished creation target", 409)
                    existing_creations.append(dict(item, status="pending"))
                    if reservation["state"] == "released":
                        prepared = grants.targets(self.store, [path])[0]
                        if prepared["path_key"] != reservation["path_key"]:
                            raise WikiError("The original physical creation target changed before re-admission", 409)
                        reacquire.append(reservation)
                outputs: list[dict[str, str]] = []
            else:
                outputs = grants.targets(self.store, creation.get("paths") or [f"Library/Inbox/{job_id}-knowledge.md"]) if creation else []
            with self.admission_write() as db:
                current = db.execute("SELECT status,error,items,session_id FROM jobs WHERE id=?", (job_id,)).fetchone()
                if (current["status"] != job["status"] or current["error"] != job["error"]
                        or current["session_id"] != job["session_id"] or job_items.decode(current["items"]) != job["items"]):
                    raise WikiError("The retained job changed before scope re-admission", 409)
                self.require_retired(job)
                if material:
                    for item in selected:
                        self.require_current_selection(db, item)
                else:
                    for selector, item in zip(paths, selected, strict=True):
                        self.require_current_selection(db, item, selector)
                header = db.execute("SELECT * FROM wiki_job_grants WHERE job_id=?", (job_id,)).fetchone()
                if header is not None:
                    if header["vault_id"] != self.registration["vault_id"]:
                        raise WikiError("Re-admission cannot transfer work to another vault", 409)
                    allowed = {row[0] for row in db.execute("SELECT doc_id FROM wiki_grant_documents WHERE job_id=?", (job_id,))}
                    if any(item["doc"] not in allowed for item in selected):
                        raise WikiError("The retained grant does not name these identities; submit a new explicit task", 409)
                selected = self.merge_matching_items(selected)
                retained_items = self.merge_matching_items(job["items"])
                if header is None:
                    created = grants.issue(db, self.registration, job_id, [] if material else selected, policy="owner-readmission",
                                           creation=creation, outputs=outputs, material=material_target)
                    if material:
                        for item in selected:
                            grants.bind_document(db, job_id, item["doc"], item["path"], item["revision"], "material")
                else:
                    if material_target:
                        reserved = db.execute("SELECT * FROM wiki_path_reservations WHERE job_id=? AND purpose='framework_material' AND path=? AND state IN ('reserved','released')",
                                              (job_id, material_target["path"])).fetchone()
                        if not reserved:
                            raise WikiError("The original material reservation needs verification", 409)
                        if reserved["path_key"] != material_target["path_key"]:
                            raise WikiError("The original material target changed before re-admission", 409)
                        if reserved["state"] == "released":
                            reacquire.append(dict(reserved))
                    created = existing_creations
                grants.reacquire(db, reacquire)
                db.execute("INSERT INTO wiki_grant_readmissions VALUES(?,?,?,?,?,?)", (
                    job_id, self.registration["registration_generation"], request_hash, encoded, job["error"], datetime.now(UTC).isoformat()))
                WikiHistory(self.store).preserve_candidate_owners(db, job)
                for item in retained_items:
                    self.retain_item_result(item)
                completed = [item for item in retained_items if item.get("status") == "done"]
                done_ids = {item.get("doc") for item in completed}
                selected = [item for item in selected if item["doc"] not in done_ids]
                # Keep original execution evidence attached to the same identity.
                retained = {item["doc"]: item for item in retained_items if item.get("doc")}
                for item in selected:
                    prior = retained.get(item["doc"], {})
                    if prior and job_execution.item_key(prior) not in eligible:
                        item.update(prior)
                        if item["status"] in {"pending", "excluded"}:
                            item.update(status="attention", error="Verify the retained effect or exhausted reread budget")
                        continue
                    if prior.get("revision") != item["revision"] and prior.get("revision"):
                        prior.setdefault("previous_revisions", []).append(prior["revision"])
                    item.update(prior | item)
                included = {job_execution.item_key(item) for item in [*completed, *selected, *created]}
                excluded = [item for item in retained_items if job_execution.item_key(item) not in included]
                for item in excluded:
                    # Finite re-admission removes this item from dispatch, while
                    # its original request and result remain inspectable.
                    item["status"] = "excluded"
                    if item.get("reservation_id"):
                        db.execute("UPDATE wiki_path_reservations SET state='released' WHERE id=? AND state='reserved'",
                                   (item["reservation_id"],))
                items = [*completed, *selected, *created, *excluded]
                self._next_dispatch(db, job, items)
                db.execute("UPDATE jobs SET status=?,error=NULL,session_id=?,items=?,attempt_errors=?,updated_at=? WHERE id=?",
                           ("queued", None,
                            job_items.encode(items), self.retain_error(job), datetime.now(UTC).isoformat(), job_id))
                self.subscribe(db, job_id, requester)
                job_controls.record(db, job_id, control)
        worker.wake(self.user_id)
        return self.get(job_id)

    def retry(self, job_id, *, expected_attempt=None, expected_vault_id=None, operation_id=None,
              requester=None, task=None, mcp_scope=None):
        control = job_controls.identity(operation_id, "retry", {
            "expected_attempt": expected_attempt, "expected_vault_id": expected_vault_id,
        })
        with WikiHistory(self.store).locked(), registry.registered(self.user_id, self.store, self.registration, caller=self.caller):
            self.require_job_caller(job_id, task, mcp_scope)
            job = self.get(job_id)
            with self.store.connect() as db:
                if job_controls.replay(db, job_id, control):
                    return job
            self.require_control(job, expected_attempt, expected_vault_id)
            return self._retry(job_id, control, requester=requester, task=task, mcp_scope=mcp_scope)

    def require_control_caller(self, task, mcp_scope):
        """Cancellation/verification need a live caller, not submission rights."""
        from ..mcp_identity import scope_is_live

        if mcp_scope is not None and (task is None or not scope_is_live(mcp_scope)):
            raise WikiError("The original control caller is no longer active", 403)
        if task is not None:
            from .tasks import tasks

            original = task.active_task or task
            if tasks.require(mcp_scope, write=True) is not original:
                raise WikiError("The original control caller is no longer active", 403)

    def require_dispatch_caller(self, task, mcp_scope):
        self.require_control_caller(task, mcp_scope)
        if task is not None and not task.job_id:
            from .tasks import tasks

            tasks.require_submitter(task, self.registration)

    def require_job_caller(self, job_id, task, mcp_scope, *, db=None):
        self.require_control_caller(task, mcp_scope)
        if task is not None and task.job_id:
            if task.job_id != job_id:
                raise WikiError("A worker can control only its original assigned job", 403)
            if (task.assigned_attempt is not None and self.get(job_id, db=db)["attempt"] != task.assigned_attempt
                    or task.assigned_request_id is not None and task.request_id != task.assigned_request_id):
                raise WikiError("The original worker attempt is no longer current", 403)

    @staticmethod
    def retry_targets(job, *, readmission=False):
        published = {r["item_doc"] for r in job_execution.possible_effects(job) if r["operation"] in MAINTENANCE_OPERATIONS}
        reservations = job["grant"]["reservations"] if job["grant"] else ()
        available = {r["id"] for r in reservations if r["state"] in {"reserved", "released"}}
        targets = set()
        for item in job["items"]:
            if item["status"] in {"done", "verifying"} or (item["status"] == "excluded" and not readmission):
                continue
            if item.get("kind") == "creation":
                if item["reservation_id"] not in available:
                    continue
            elif (item["doc"] in published or item.get("retry_count", 0) >= 2
                  or (item.get("receipt_id") or item.get("output_change_id")) and item.get("operation") != "ingest"):
                continue
            targets.add(job_execution.item_key(item))
        return targets

    @staticmethod
    async def original_terminal(manager, reference):
        """Account transfers retain the exact settled outcome but omit sessions."""
        session, request = reference.get("session_id"), reference.get("request_id")
        if not session or not request:
            return None
        recorded = reference.get("terminal")
        live = await manager.db.get_committed_terminal(session, request) if manager else None
        if reference.get("phase") == "settled" and reference.get("recording_state") == "committed" and recorded:
            if (not isinstance(recorded, dict) or recorded.get("request_id") != request
                    or live is not None and live.get("status") != recorded.get("status")):
                return None
            if (live is None and type(reference.get("attempt")) is int
                    and recorded.get("status") in {"success", "failed", "interrupted"}):
                return recorded
        return live if live and live.get("request_id") == request else None

    @staticmethod
    def unconfirmed(job):
        return (any(item["status"] in {"unknown", "verifying"} or job_items.unresolved(item) for item in job["items"])
                or any(receipt["status"] != "applied" for receipt in job_execution.possible_effects(job)))

    @classmethod
    def completion_status(cls, job):
        # An empty curation has nothing to do. A submission may still need
        # ingestion before its first document item exists.
        if not cls.needs_material(job) and all(item["status"] == "done" for item in job["items"]) and not cls.unconfirmed(job):
            return "completed"
        return "completed_with_attention"

    def control_blockers(self, job):
        """Detail and both dispatch paths use the same whole-job decision."""
        retirement = None
        active = job["status"] in {"running", "queued"}
        if not active:
            try:
                self.require_retired(job)
            except WikiError as error:
                if error.status != 409:
                    raise
                retirement = str(error)
        blocked = retirement
        if (job["settlement_phase"] in {"pending", "attention", "unconfirmed"}
                or job["status"] == "cancelled" and WikiWorker.settling(self, job)):
            blocked = "Confirm the original cancellation and result recording before retry"
        elif not blocked and self.unconfirmed(job):
            blocked = "Inspect the original unknown execution; a new explicit task is required for new work"
        elif self.needs_material(job) and any(r["operation"] == "ingest" for r in job_execution.possible_effects(job)):
            blocked = "Verify the original material receipt before admitting more work"
        elif active or job["status"] == "completed":
            blocked = "Only cancelled, failed, interrupted or attention jobs can be retried"
        if not blocked and self.inspect_item_matches(job["items"])[1]:
            blocked = DUPLICATE_ITEM_CONFLICT
        retry = readmit = blocked
        if not blocked:
            if job["grant"] is None or grants.scope_blocked(job.get("error")):
                retry = "Complete trusted scope re-admission before retrying this job"
            elif job["grant"]["registration_generation"] != self.registration["registration_generation"]:
                retry = "Complete trusted scope re-admission for the current registration"
            else:
                readmit = "This job already has a current grant; use retry"
                if not self.retry_targets(job) and not self.needs_material(job):
                    retry = "No proven unfinished work remains; verify the original effects instead"
        return {"retirement": retirement, "retry": retry, "readmit": readmit}

    @staticmethod
    def needs_material(job):
        return bool(job["payload"].get("material") and not any(item.get("kind") != "creation" for item in job["items"]))

    def _next_dispatch(self, db, job, items):
        # The read or material lookup preceding this transaction may have
        # refreshed the index with a same-byte replacement under the old ID.
        recovered = [item for item in job["items"] if item.get("operation") == "ingest" and item["status"] != "done"]
        if recovered and any(item["status"] == "pending" and item.get("kind") != "creation" for item in items):
            current_job = self.get(job["id"], db=db)
            receipts = [r for r in job_execution.possible_effects(current_job) if r["operation"] == "ingest"]
            if len(receipts) != 1 or any(receipts[0]["id"] != item.get("receipt_id") for item in recovered):
                raise WikiError("Original material receipt changed before dispatch", 409)
            verified = self._verify_ingest(db, current_job, receipts[0])
            keys = ("doc", "path", "revision", "receipt_id", "status")
            if verified["status"] != "pending" or not any(all(i.get(k) == verified[k] for k in keys) for i in items):
                raise WikiError("Original material changed before dispatch", 409)
        # Requeue clears the settlement phase. Confirm the old cleanup while
        # the transaction can still prove its identity and final state.
        if job["status"] == "cancelled":
            current = job_events.metadata(db, job["id"])
            if current["attempt"] != job["attempt"] or current["settlement_phase"] != "confirmed":
                raise WikiError("Confirm the original cancellation before retry", 409)
            if self.caller is not None:
                self.caller.require_access()
            WikiWorker.retire_confirmed(self, job)
        else:
            registry.invalidate_dispatch(self.store, job["id"])
        job_events.next_dispatch(db, job["id"])

    def _retry(self, job_id, control=None, *, requester=None, task=None, mcp_scope=None):
        job = self.get(job_id)
        if job["status"] == "completed" and not self.unconfirmed(job):
            with self.admission_write() as db:
                self.require_dispatch_caller(task, mcp_scope)
                self.subscribe(db, job_id, requester)
                job_controls.record(db, job_id, control)
                return self.get(job_id, db=db)
        if reason := self.control_blockers(job)["retry"]:
            raise WikiError(reason, 409)
        items = copy.deepcopy(self.merge_matching_items(job["items"]))
        with self.store.connect() as db:
            released = [dict(row) for row in db.execute("SELECT * FROM wiki_path_reservations WHERE job_id=? AND state='released'", (job_id,))]
        targets = self.retry_targets(job)
        pending = {key for kind, key in targets if kind == "reservation"}
        needs_material = self.needs_material(job)
        reacquire = [row for row in released if row["id"] in pending or row["purpose"] == "framework_material" and needs_material]
        for row in reacquire:
            target = grants.targets(self.store, [row["path"]])[0]
            if target["path_key"] != row["path_key"]:
                raise WikiError("The original physical creation target changed before retry", 409)
        for item in items:
            if job_execution.item_key(item) not in targets:
                if item["status"] == "pending":
                    item.update(status="attention", error="Verify the retained effect or exhausted reread budget")
                continue
            self.retain_item_result(item)
            if item.get("kind") != "creation":
                current = self.store.read(item["doc"], length=1)
                if current["revision"] != item["revision"]:
                    item.setdefault("previous_revisions", []).append(item["revision"])
                    item["revision"] = current["revision"]
                elif item.get("worker_request", {}).get("disposition") == "not_admitted":
                    item.update(status="pending", quality=current["quality"])
                    item.pop("error", None)
                    continue
                item["retry_count"] = item.get("retry_count", 0) + 1
                item["quality"] = current["quality"]
            item.pop("error", None)
            item["status"] = "pending"
        with self.admission_write() as db:
            current = db.execute("SELECT status,error,session_id,updated_at FROM jobs WHERE id=?", (job_id,)).fetchone()
            if (tuple(current) != (job["status"], job["error"], job["session_id"], job["updated_at"])
                    or job_events.metadata(db, job_id)["state_version"] != job["state_version"]):
                raise WikiError("The retained maintenance job changed before retry", 409)
            self.require_retired(job)
            header = db.execute("SELECT * FROM wiki_job_grants WHERE job_id=?", (job_id,)).fetchone()
            if not header or grants.current_generation(db, header) != self.registration["registration_generation"]:
                raise WikiError("The retained grant changed before retry", 409)
            self.require_dispatch_caller(task, mcp_scope)
            grants.reacquire(db, reacquire)
            self._next_dispatch(db, job, items)
            db.execute("UPDATE jobs SET status=?,items=?,error=NULL,session_id=?,attempt_errors=?,updated_at=? WHERE id=?",
                       ("queued", job_items.encode(items),
                        None, self.retain_error(job), datetime.now(UTC).isoformat(), job_id))
            self.subscribe(db, job_id, requester)
            job_controls.record(db, job_id, control)
        worker.wake(self.user_id)
        return self.get(job_id)

    @staticmethod
    def retain_error(job):
        """The job owns diagnostics even when admission never produced a ref."""
        errors = dict(job["attempt_errors"])
        if job["error"] is not None:
            errors[str(job["attempt"])] = job["error"]
        return json.dumps(errors, ensure_ascii=False)

    @staticmethod
    def retain_item_result(item):
        if reference := item.get("worker_request"):
            reference.setdefault("item_result", {key: value for key, value in item.items()
                                                  if key not in {"worker_request", "previous_worker_requests"}})

    async def verify(self, job_id, manager, *, expected_attempt=None, expected_vault_id=None, operation_id=None, task=None, mcp_scope=None):
        """Reconcile the captured effects and indexes without admitting model work."""
        control = job_controls.identity(operation_id, "verify", {
            "expected_attempt": expected_attempt, "expected_vault_id": expected_vault_id,
        })

        def capture():
            with self.store.connect() as db:
                db.execute("BEGIN")
                job = self.get(job_id, db=db)
                dispatch = job_events.dispatch_identity(db, job_id)
                if job_controls.replay(db, job_id, control):
                    return job, dispatch, True
            self.require_control(job, expected_attempt, expected_vault_id)
            if job["status"] in {"running", "queued"}:
                raise WikiError("Stop the original maintenance work before verifying its effects", 409)
            self.require_retired(job, manager=manager)
            # The grant view includes current paths. Apply pending moves and
            # deletions before freezing that view under the same registration.
            self.store.refresh()
            return self.get(job_id), dispatch, False

        job, dispatch, replay = await _io(self._verification_effect, job_id, None, task, mcp_scope, capture)
        if replay:
            return job

        async def verify_io(function, *args, **kwargs):
            return await _io(self._verification_effect, job_id, dispatch, task, mcp_scope, function, *args, **kwargs)

        async def authorize_archive():
            binding, redispatched = await verify_io(registry.archive_changes, self.store, job_id)

            def check():
                # Owner admission and main-database commit cannot await Wiki I/O.
                if self.caller is not None:
                    self.caller.require_access()
                if binding.is_set() or redispatched.is_set():
                    raise WikiError("Wiki binding or dispatch changed before session archive", 409)

            return check

        if job["status"] == "cancelled":
            await self.settle_cancelled(job_id, manager, io=verify_io)
            # Settlement can change items and reservations, never the dispatch
            # this request is allowed to verify.
            job = await verify_io(self.get, job_id)
            original = self.verification_input(job)
        else:
            original = await verify_io(self._verify_unrecorded, job)
            verifier = WikiWorker()
            verifier.manager = manager
            for item in job["items"]:
                if item["status"] in {"done", "excluded"}:
                    continue
                if item.get("worker_request", {}).get("request_id"):
                    await verifier._recover_recorded_item(self, job_id, item, io=verify_io, authorize_archive=authorize_archive)
                elif self._pending_creation(item):
                    # An untouched reservation has no execution to settle.
                    await verify_io(self.recover_creation, job_id, item)
                elif item["status"] != "pending" or await verify_io(self.publication, job_id, item.get("doc")):
                    await verify_io(self.settle_item, job_id, item)
        return await _io(self._commit_verification, job, control, original, dispatch, task=task, mcp_scope=mcp_scope)

    def _verify_unrecorded(self, job):
        """Bind applied creations under the original grant before comparing later results."""
        original = self.verification_input(job)
        creations = {i["reservation_id"] for i in job["items"] if i.get("kind") == "creation"
                     and i["status"] not in {"done", "excluded"}}
        unsettled = [r for r in (job["grant"] or {}).get("reservations", ())
                     if r["id"] in creations and r["state"] in {"prepared", "blocked"}]
        ingested = [r for r in job_execution.possible_effects(job) if r["operation"] == "ingest"] if self.needs_material(job) else []
        if not unsettled and not ingested:
            return original
        with self.admission_write() as db:
            current = self.get(job["id"], db=db)
            if self.verification_input(current) != original:
                raise WikiError("Original work or authority changed during verification; inspect current state", 409)
            if ingested:
                if len(ingested) != 1 or current["receipts"] != job["receipts"]:
                    raise WikiError("Conflicting material receipts; inspect the original work", 409)
                job["items"].append(self._verify_ingest(db, job, ingested[0]))
            applied = {(r["change_id"], r["details"].get("creation_reservation_id"), r["doc_id"], r["output_revision"])
                       for r in current["receipts"] if r["status"] == "applied"}
            for reservation in unsettled:
                if (reservation["change_id"], reservation["id"], reservation["document_id"], reservation["output_revision"]) in applied:
                    self._verify_creation(db, reservation["change_id"])
            return self.verification_input(self.get(job["id"], db=db))

    def _verify_creation(self, db, change_id):
        """An absent or changed output cannot invalidate the other items."""
        db.execute("SAVEPOINT verify_creation")
        try:
            grants.settle_creation(db, self.store, change_id)
        except WikiError as error:
            if error.status not in {404, 409}:
                raise
            db.execute("ROLLBACK TO verify_creation")
            db.execute("RELEASE verify_creation")
            return False
        db.execute("RELEASE verify_creation")
        return True

    def _verify_ingest(self, db, job, receipt):
        """Restore the framework input, never generate or claim its organization."""
        item = {"doc": receipt["doc_id"], "path": receipt["path"], "revision": receipt["output_revision"],
                "receipt_id": receipt["id"], "operation": "ingest", "index_complete": False,
                "status": "unknown", "error": "Original material identity, change or index is unconfirmed"}
        reservation = db.execute("""SELECT r.*,d.quality FROM wiki_path_reservations r
            JOIN changes c ON c.id=r.change_id AND c.status='applied' AND c.path=r.path AND c.after_hash=r.output_revision
            JOIN change_retention t ON t.change_id=c.id AND t.document_id=r.document_id
            JOIN documents d ON d.id=r.document_id AND d.path=r.path AND d.revision=r.output_revision
            WHERE r.job_id=? AND r.purpose='framework_material' AND r.id=? AND r.change_id=?
              AND r.path=? AND r.document_id=? AND r.output_revision=?""",
            (job["id"], receipt["details"].get("creation_reservation_id"), receipt["change_id"],
             item["path"], item["doc"], item["revision"])).fetchone()
        if (not reservation or receipt["item_doc"] != item["doc"]
                or item["revision"] != hashlib.sha256(job["payload"]["material"].encode()).hexdigest()):
            return item
        if not self._verify_creation(db, receipt["change_id"]):
            return item
        item.update(status="pending", index_complete=True, quality=reservation["quality"])
        item.pop("error")
        return item

    def _verification_effect(self, job_id, dispatch, task, mcp_scope, function, *args, **kwargs):
        """Recheck the request before each recovery effect following an async wait."""
        with WikiHistory(self.store).locked(), registry.registered(self.user_id, self.store, self.registration, caller=self.caller):
            self.require_job_caller(job_id, task, mcp_scope)
            if dispatch is not None:
                with self.store.connect() as db:
                    job_events.require_dispatch(db, job_id, dispatch)
            return function(*args, **kwargs)

    @staticmethod
    def verification_input(job):
        return json.dumps({"attempt": job["attempt"], "status": job["status"], "grant": job["grant"],
                           "items": [{key: value for key, value in item.items() if key != "worker_request"}
                                     for item in job["items"]]}, sort_keys=True)

    def _commit_verification(self, job, control, original, dispatch, *, task=None, mcp_scope=None):
        with WikiHistory(self.store).locked(), registry.registered(self.user_id, self.store, self.registration, caller=self.caller), self.admission_write() as db:
            self.require_job_caller(job["id"], task, mcp_scope, db=db)
            job_events.require_dispatch(db, job["id"], dispatch)
            current = self.get(job["id"], db=db)
            if job_controls.replay(db, job["id"], control):
                return current
            self.require_retired(current)
            if self.verification_input(current) != original:
                raise WikiError("Original work or authority changed during verification; inspect current state", 409)
            if current["status"] in {"running", "queued"}:
                raise WikiError("The original work changed during verification", 409)
            if current["status"] != "cancelled":
                # Keep cancellation available until the owner either retries
                # or explicitly gives up the untouched reservation.
                status = ("failed" if any(self._pending_creation(item) for item in job["items"])
                          else self.completion_status(current | {"items": job["items"]}))
                db.execute("UPDATE jobs SET items=?,status=?,updated_at=? WHERE id=?",
                           (job_items.encode(job["items"]), status, datetime.now(UTC).isoformat(), job["id"]))
            job_controls.record(db, job["id"], control)
            return self.get(job["id"], db=db)

    def conflicts(self, job_id, document_id):
        history = WikiHistory(self.store)
        with self.store.connect() as db:
            rows = db.execute("""SELECT p.change_id AS id,p.operation,r.document_id FROM change_proposals p
              JOIN change_retention r ON r.change_id=p.change_id
              WHERE json_extract(p.operation,'$.job_id')=?
                AND (json_extract(p.operation,'$.source_doc')=?
                  OR (json_extract(p.operation,'$.source_doc') IS NULL AND r.document_id=?))
                AND r.resolved_at IS NULL""", (job_id, document_id, document_id)).fetchall()
            return [row["id"] for row in rows if history.candidate_recovery_error(db, row, json.loads(row["operation"])) is None]

    def resolve_conflicts(self, job_id, document_id):
        history = WikiHistory(self.store)
        with history.locked():
            proposals = self.conflicts(job_id, document_id)
            with self.admission_write() as db:
                history.resolve_proposals_in_transaction(db, proposals)

    def has_conflict(self, job_id, document_id):
        return bool(self.conflicts(job_id, document_id))

    def publication(self, job_id, document_id, reference=None):
        exact = ""
        parameters = ()
        if reference and reference.get("request_id"):
            exact = " AND json_extract(r.details,'$.execution.request_id')=? AND json_extract(r.details,'$.execution.session_id')=? AND json_extract(r.details,'$.execution.attempt')=?"
            parameters = (reference["request_id"], reference.get("session_id"), reference.get("attempt"))
        with self.store.connect() as db:
            receipt = db.execute("""SELECT r.id AS receipt_id,r.job_id,r.item_doc AS source_doc,
                coalesce(json_extract(r.details,'$.input_source_revision'),p.input_revision,r.input_revision) AS input_revision,r.path AS output_path,r.output_revision,r.change_id,
                coalesce(p.indexed,0) AS indexed,
                CASE WHEN r.change_id IS NULL THEN 'applied' ELSE coalesce(c.status,'unknown') END AS change_status,
                r.doc_id AS output_doc,r.operation FROM operation_receipts r
                LEFT JOIN changes c ON c.id=r.change_id
                LEFT JOIN job_publications p ON p.change_id=r.change_id
                WHERE c.status IS NOT 'rejected' AND r.job_id=? AND r.item_doc=?
                AND r.operation IN (""" + ",".join("?" for _ in MAINTENANCE_OPERATIONS)
                + ")" + exact + " ORDER BY r.rowid DESC LIMIT 1", (job_id, document_id, *MAINTENANCE_OPERATIONS, *parameters)).fetchone()
            if receipt:
                return receipt
            if exact:
                return None
            return db.execute("""SELECT p.*,c.status AS change_status,r.document_id AS output_doc
                FROM job_publications p JOIN changes c ON c.id=p.change_id JOIN change_retention r ON r.change_id=c.id
                WHERE c.status != 'rejected' AND p.job_id=? AND p.source_doc=? ORDER BY p.rowid DESC LIMIT 1""",
                (job_id, document_id)).fetchone()

    def settle_index(self, db, job_id, output):
        """An unchanged review can be the latest receipt for an earlier write."""
        indexed = self.store.require_indexed(db, output["path"])
        if (indexed["id"], indexed["revision"]) != (output["id"], output["revision"]):
            raise WikiError("Published identity or revision changed during index verification", 409)
        db.execute("""UPDATE job_publications SET indexed=1
            WHERE job_id=? AND output_revision=? AND indexed=0 AND change_id IN (
                SELECT c.id FROM changes c JOIN change_retention r ON r.change_id=c.id
                WHERE c.status='applied' AND r.document_id=? AND c.after_hash=?)""",
            (job_id, output["revision"], output["id"], output["revision"]))

    def recover_publication(self, job_id, item):
        """Recognize our durable publication before treating it as input drift."""
        history = WikiHistory(self.store)
        with history.locked():
            published = self.publication(job_id, item["doc"], item.get("worker_request"))
            if not published:
                return False
            item.update(input_revision=published["input_revision"], output=published["output_path"],
                        output_revision=published["output_revision"], output_change_id=published["change_id"],
                        index_complete=False)
            operation = published["operation"] if "operation" in published.keys() else "organize"
            item["operation"] = operation
            if "receipt_id" in published.keys():
                item["receipt_id"] = published["receipt_id"]
            if published["change_status"] != "applied":
                # The receipt precedes the atomic write. A crash followed by
                # editing or reverting the file cannot prove whether it landed.
                # Preserve that uncertainty instead of generating another draft.
                item.update(status="unknown", error="Publication interrupted before its applied marker; review the retained change and current text without regenerating the note")
                return True
            try:
                output = self.store.read(published["output_doc"], length=1)
                item["output"] = output["path"]
                if output["revision"] != published["output_revision"]:
                    raise WikiError("Published output changed; review the existing publication", 409)
                if published["output_doc"] != item["doc"]:
                    self.store.read(item["doc"], length=1, expected_revision=published["input_revision"])
                if output["id"] != published["output_doc"]:
                    raise WikiError("Published output identity was replaced", 409)
                if operation in {"save", "organize"} and output["stale"]:
                    raise WikiError("Published output or its cited sources changed; review the existing publication", 409)
                with self.admission_write() as db:
                    self.settle_index(db, job_id, output)
            except WikiDatabaseBusy:
                raise
            except WikiError as exc:
                item.update(status="attention", index_complete=False,
                            output_revision=published["output_revision"],
                            output_change_id=published["change_id"], error=str(exc))
                return True
            item.update(status="done", input_revision=published["input_revision"], output=output["path"], output_revision=published["output_revision"], output_change_id=published["change_id"], index_complete=True)
            item.pop("error", None)
            self.resolve_conflicts(job_id, item["doc"])
            return True

    def settle_item(self, job_id, item, terminal=None):
        """One rule for normal completion, cancellation and startup verification."""
        unknown = item["status"] == "unknown"
        recovered = (self.recover_creation(job_id, item) if item.get("kind") == "creation"
                     else self.recover_publication(job_id, item))
        return self.settle_execution(item, recovered, unknown, terminal)

    @staticmethod
    def settle_execution(item, recovered, unknown, terminal=None):
        """A terminal can settle an execution even if it produced no file."""
        if recovered and item["status"] == "unknown":
            return True
        reference = item.get("worker_request") or {}
        if reference.get("phase") == "rejected" and reference.get("disposition") in {"closed", "not_admitted"}:
            if not recovered:
                item.update(status="attention", error="The original request was not admitted")
            return recovered
        if unknown and not reference.get("request_id"):
            item.update(status="unknown", error="No original execution identity is available; inspect the retained evidence")
            return recovered
        if reference.get("request_id"):
            terminal = terminal or reference.get("terminal")
            if (reference.get("phase") != "settled" or reference.get("recording_state") != "committed"
                    or not terminal or terminal.get("request_id") != reference["request_id"]):
                item.update(status="unknown", error="Original execution terminal is not verified; saved effects are retained without rerunning the model")
                return recovered
            if terminal.get("status") != "success":
                item.update(status="attention", error=terminal.get("message") or terminal.get("code") or "Original execution did not complete successfully; saved effects are retained")
                return recovered
        if not recovered:
            item.update(status="attention", error="Original execution has no matching durable effect receipt; inspect without regenerating content")
        return recovered

    def recover_creation(self, job_id, item):
        """Verify the original create operation; never draft its content again."""
        with WikiHistory(self.store).locked():
            with self.store.connect() as db:
                row = db.execute("SELECT * FROM wiki_path_reservations WHERE id=? AND job_id=?",
                                 (item["reservation_id"], job_id)).fetchone()
            if row is None or row["purpose"] != "requested_knowledge_page" or row["path"] != item["path"]:
                item.update(status="attention", error="The exact creation reservation is unavailable")
                return True
            if row["state"] == "reserved":
                return False
            if row["state"] == "released":
                item.update(status="attention", error="The creation path must be reserved again by trusted re-admission")
                return True
            try:
                if row["state"] != "bound":
                    self.store.read(row["path"], length=1, expected_revision=row["output_revision"])
                    with self.admission_write() as db:
                        grants.settle_creation(db, self.store, row["change_id"])
                        state = db.execute("SELECT state FROM wiki_path_reservations WHERE id=?", (row["id"],)).fetchone()[0]
                        if state != "bound":
                            raise WikiError("The original creation did not reach a verified applied state", 409)
                output = self.store.read(row["document_id"], length=1)
                if output["stale"]:
                    raise WikiError("Created output or its cited sources changed; review the existing publication", 409)
                reference = item.get("worker_request") or {}
                exact = ""
                parameters = ()
                if reference.get("request_id"):
                    exact = " AND json_extract(r.details,'$.execution.request_id')=? AND json_extract(r.details,'$.execution.session_id')=? AND json_extract(r.details,'$.execution.attempt')=?"
                    parameters = (reference["request_id"], reference.get("session_id"), reference.get("attempt"))
                with self.admission_write() as db:
                    # Only B's original creation or a later primary review of B
                    # can settle it. Auxiliary navigation receipts prove neither.
                    receipt = db.execute("""SELECT r.*,c.status AS change_status,p.indexed FROM operation_receipts r
                        LEFT JOIN changes c ON c.id=r.change_id LEFT JOIN job_publications p ON p.change_id=r.change_id
                        WHERE r.job_id=? AND r.doc_id=? AND r.output_revision=?
                          AND r.item_doc=? AND r.operation IN (""" + ",".join("?" for _ in MAINTENANCE_OPERATIONS) + """)
                          AND ((r.change_id=? AND json_extract(r.details,'$.creation_reservation_id')=?)
                            OR json_extract(r.details,'$.input_source_doc')=?)
                          AND (r.change_id IS NULL OR c.status='applied')
                          AND (r.change_id=? OR p.job_id=r.job_id OR r.change_id IS NULL)""" + exact + " ORDER BY r.rowid DESC LIMIT 1",
                        (job_id, row["document_id"], output["revision"], row["document_id"], *MAINTENANCE_OPERATIONS,
                         row["change_id"], row["id"], row["document_id"], row["change_id"], *parameters)).fetchone()
                    if receipt is None or output["id"] != row["document_id"]:
                        raise WikiError("The created identity or its recorded output changed; verify without recreating it", 409)
                    self.settle_index(db, job_id, output)
            except WikiDatabaseBusy:
                raise
            except WikiError as exc:
                item.update(status="attention" if row["state"] == "bound" else "unknown", index_complete=False, error=str(exc))
                return True
            item.update(status="done", doc=output["id"], output=output["path"], output_revision=output["revision"],
                        input_revision=receipt["input_revision"], receipt_id=receipt["id"],
                        output_change_id=receipt["change_id"], operation=receipt["operation"],
                        index_complete=True)
            item.pop("error", None)
            return True

    def require_maintenance_health(self, identifier):
        from .index_state import maintenance_blockers
        from .maintenance_projection import readiness

        with self.store.connect() as db:
            db.execute("BEGIN")
            if readiness(db, self.store)["index_status"] not in {"ready", "partial"}:
                raise WikiError("Current index must settle before worker admission", 503)
            if maintenance_blockers(db, [identifier]):
                raise WikiError("The target or its current source chain needs repair before maintenance", 409)

    def reread(self, job_id, item, error, *, attempt):
        finish = self.begin_reread(job_id, item, error, attempt=attempt)
        if finish is not None:
            finish()

    def begin_reread(self, job_id, item, error, *, attempt):
        """Return the remaining operation only after the budget charge commits."""
        history = WikiHistory(self.store)
        with history.locked():
            key = job_execution.item_key(item)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                fresh = self.get(job_id, db=db)
                matches = [entry for entry in fresh["items"] if job_execution.item_key(entry) == key]
                if len(matches) != 1 or key[0] != "document":
                    item.update(status="attention", error="Original reread target is missing or ambiguous")
                    return
                persisted = matches[0]
                if (fresh["status"] != "running" or fresh["attempt"] != attempt or persisted["status"] != "pending"
                        or persisted.get("revision") != item.get("revision")
                        or persisted.get("retry_count", 0) != item.get("retry_count", 0)
                        or job_items.unresolved(persisted) or job_items.unresolved(item)
                        or job_execution.coordinates(persisted.get("worker_request", {}))
                        != job_execution.coordinates(item.get("worker_request", {}))):
                    item.clear()
                    item.update(persisted)
                    return
                retry_count = persisted.get("retry_count", 0)
                retrying = retry_count < 2
                if retrying:
                    # Commit the charge before reading. A restart cannot reset it.
                    retry_count += 1
                    persisted["retry_count"] = retry_count
                    db.execute("UPDATE jobs SET items=?,updated_at=? WHERE id=?",
                               (job_items.encode(fresh["items"]), datetime.now(UTC).isoformat(), job_id))
            item["retry_count"] = retry_count
        return partial(self._finish_reread, job_id, item, error, attempt, persisted, retrying)

    def _finish_reread(self, job_id, item, error, attempt, persisted, retrying):
        history = WikiHistory(self.store)
        with history.locked():
            try:
                snapshot = self.store.read_snapshot(item["doc"], length=1)
            except WikiDatabaseBusy:
                raise
            except WikiError as exc:
                item.update(status="attention", error=str(exc))
                job_execution.save_progress(self, job_id, attempt, [item])
                return
            # Cancellation takes the same registration lock. Keep the spent
            # budget but never attach a proposal to a stopped or replaced item.
            with registry.registered(self.user_id, self.store, self.registration, caller=self.caller), self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                active = self.get(job_id, db=db)
                if (active["status"] != "running" or active["attempt"] != attempt
                        or persisted not in active["items"]):
                    return
                # Proposal and item progress commit together. A failed attempt
                # must leave the caller's item unchanged for the next retry.
                updated = copy.deepcopy(item)
                current, raw = snapshot.document, snapshot.raw
                candidate = history.record(current["path"], raw, raw, "curator-worker", error, "conflict", document_id=current["id"], transaction=db, proposal={
                    "job_id": job_id, "source_doc": current["id"], "source_path": current["path"], "expected_revision": item["revision"],
                    "source_revision": current["revision"],
                    "operation": "reread-and-organize", "reason": error,
                })
                updated.setdefault("candidate_changes", []).append(candidate["id"])
                updated.setdefault("input_revision", item["revision"])
                updated["path"] = current["path"]
                if not retrying:
                    updated.update(status="attention", error=error + "; retained candidate for review")
                else:
                    if current["revision"] != item["revision"]:
                        updated.setdefault("previous_revisions", []).append(item["revision"])
                    updated.update(status="pending", revision=current["revision"], quality=current["quality"], retry_reason=error)
                    updated.pop("error", None)
                active["items"][active["items"].index(persisted)] = updated
                db.execute("UPDATE jobs SET items=?,updated_at=? WHERE id=?",
                           (job_items.encode(active["items"]), datetime.now(UTC).isoformat(), job_id))
            item.clear()
            item.update(updated)


class WikiWorker:
    RETRY_INITIAL_SECONDS = 5.0
    RETRY_MAX_SECONDS = 60.0
    executing: dict[tuple[str, str], object] = {}
    cancellations: dict[tuple[str, str, int], asyncio.Task] = {}
    # Dispatch runs in a thread. Only the event loop observes Task outcomes.
    _cancellation_lock = threading.Lock()
    _settling: set[tuple[str, str, int]] = set()
    # Verification can displace an incomplete cleanup, including a normal
    # return with retirement still unproven. Keep it until cleanup succeeds.
    _verifying: dict[asyncio.Task, asyncio.Task | None] = {}

    @staticmethod
    def _verification_refused(error: BaseException) -> bool:
        return isinstance(error, WikiError) and error.status in (401, 403)

    @staticmethod
    def cancellation_key(jobs, job) -> tuple[str, str, int]:
        return str(jobs.store.state), job["id"], job["attempt"]

    @classmethod
    def settling(cls, jobs, job):
        with cls._cancellation_lock:
            return cls.cancellation_key(jobs, job) in cls._settling

    @classmethod
    def retire_confirmed(cls, jobs, job):
        key = cls.cancellation_key(jobs, job)
        with cls._cancellation_lock:
            if key in cls._settling:
                raise WikiError("Wait for the original cancellation cleanup before retry", 409)
            # Invalidate delayed handoffs under the same lock as registration.
            # Once registered, _settling excludes requeue through the final write.
            registry.invalidate_dispatch(jobs.store, job["id"])
            if retired := cls.cancellations.pop(key, None):
                cls._verifying.pop(retired, None)

    @classmethod
    def cancel_attempt(cls, jobs, job, manager, *, verify=False, owner=None, io=_io, redispatched=None):
        with cls._cancellation_lock:
            if redispatched is not None and redispatched.is_set():
                if verify:
                    raise WikiError("The original maintenance dispatch changed during verification", 409)
                return None
            return cls._register_cancellation(jobs, job, manager, verify=verify, owner=owner, io=io)

    @classmethod
    def _register_cancellation(cls, jobs, job, manager, *, verify, owner, io):
        key = cls.cancellation_key(jobs, job)
        stopping = cls.cancellations.get(key)
        # A confirmed row can still have a failed owner after a lost reply.
        # Test membership and install its verifier under the same dispatch guard.
        if verify and stopping is None and job["settlement_phase"] == "confirmed" and not jobs.unconfirmed(job):
            return None
        # A committed cancellation can be joined. A verification only owns
        # its request: wait for its exit without inheriting its refusal.
        previous = stopping if stopping in cls._verifying else None
        if stopping is None or previous is not None or verify and stopping.done():
            failed = cls._verifying[previous] if previous is not None else None
            if (stopping is not None and previous is None
                    and (stopping.cancelled() or stopping.exception() is not None or not stopping.result())):
                failed = stopping
            owner = owner or cls.executing.get(key[:2])
            stopping = registry.dispatch(partial(cls._cancel_attempt, verify=verify, io=io, previous=previous), jobs, job, manager, owner,
                                         name=f"wiki-cancel-{job['id']}-{job['attempt']}")
            cls.cancellations[key] = stopping
            if previous is not None:
                cls._verifying.pop(previous)
            cls._settling.add(key)
            if verify:
                cls._verifying[stopping] = failed
            # Retrieve failures even if every HTTP waiter disconnects. Evidence
            # stays pending and an explicit verification can report the error.
            def observed(task):
                if (not task.cancelled() and (error := task.exception()) is not None
                        and not (verify and cls._verification_refused(error))):
                    logger.error("Wiki cancellation failed for job=%s", job["id"],
                                 exc_info=(type(error), error, error.__traceback__))
                cleaned = not task.cancelled() and task.exception() is None and task.result()
                with cls._cancellation_lock:
                    if cls.cancellations.get(key) is not task:
                        return
                    cls._settling.discard(key)
                    if not cleaned and failed is not None:
                        cls.cancellations[key] = failed
                    elif cleaned or (verify and not task.cancelled() and cls._verification_refused(task.exception())):
                        cls.cancellations.pop(key)
                    else:
                        # Keep a failed verifier identifiable until replaced. A
                        # new cancellation must not inherit its request failure.
                        return
                    cls._verifying.pop(task, None)
            stopping.add_done_callback(observed)
        return stopping

    @staticmethod
    async def _cancel_attempt(jobs, job, manager, owner, *, verify=False, io=_io, previous=None):
        if previous is not None:
            await asyncio.wait({previous})
            if not previous.cancelled() and previous.exception() is None and previous.result():
                return True
        if not verify and jobs.caller is not None:
            # The committed cancellation handed responsibility to this owner;
            # it no longer borrows the HTTP request's application identity.
            jobs = copy.copy(jobs)
            jobs.caller = None
        unavailable = None
        try:
            if not verify and manager is not None:
                unavailable = await job_execution.cancel_requests(manager, job_items.references(job["items"]))
        finally:
            if isinstance(owner, JobOwner) and owner.entered_attempt in (None, job["attempt"]):
                await owner.retired.wait()
        if not verify:
            # Keep the committed cancellation's original registration while
            # waiting. Rejoining a failed task cannot advance its cleanup.
            submit = io

            async def retry_io(function, *args, **kwargs):
                return await worker._retry_busy(partial(submit, function, *args, **kwargs))

            io = retry_io
        if jobs.caller is None:
            jobs = await (io if not verify else _io)(job_execution.control_jobs, jobs)
        current = await io(jobs.get, job["id"])
        # Another waiter can finish the same cancellation and requeue the
        # job before this committed handoff resumes. Only a confirmed attempt
        # can be requeued. Never settle its successor or release its paths.
        if not verify and (current["attempt"] > job["attempt"]
                           or current["attempt"] == job["attempt"] and current["status"] == "queued"):
            return True
        jobs.require_control(current, job["attempt"], jobs.registration["vault_id"])
        if unavailable:
            await io(jobs.require_retired, current, manager=manager)
            refs = {job_execution.coordinates(ref): ref for ref in job_items.references(current["items"])}
            for identity, failure in unavailable.items():
                ref = refs.get(identity)
                if not ref or not ref.get("retired") or not await worker._retry_busy(
                    partial(jobs.original_terminal, manager, ref)
                ):
                    raise failure
        unprepared = (isinstance(owner, JobOwner) and owner.entered_attempt == current["attempt"]
                      and not job_items.references(current["items"]))
        return await jobs._finish_cancelled(current, manager, unprepared=unprepared, io=io,
                                            retry=None if verify else worker._retry_busy)

    def __init__(self) -> None:
        self.manager: SessionManager | None = None
        self.loop = None
        self.tasks: dict[str | None, asyncio.Task] = {}
        self.pending: set[str | None] = set()
        self._stopping = False
        self._shutdown = asyncio.Event()
        self.notice_task: asyncio.Task | None = None

    async def recover(self):
        """Recover configured vaults before any curator or notice receiver runs."""
        for user_id in await _io(registry.configured_users):
            self.pending.add(user_id)
            try:
                await _io(WikiJobs, user_id)
            except WikiError:
                # Invalid registration or document evidence blocks this
                # vault, while its authenticated diagnostic remains usable.
                # Storage failures enter ServiceHealth before being wrapped.
                logger.exception("Wiki recovery blocked for account=%s; inspect its registration and recovery diagnostics", user_id)

    async def start(self, manager, *, paused=False):
        if self._stopping and (self.tasks or self.notice_task is not None or self.cancellations):
            raise RuntimeError("Wiki curator teardown remains unconfirmed")
        if self.notice_task is not None:
            raise RuntimeError("Wiki notification receiver is already running")
        self._stopping = False
        self._shutdown = asyncio.Event()
        await self.recover()
        self.manager = manager
        self.loop = asyncio.get_running_loop()
        if not paused:
            self.start_producing()

    def start_producing(self):
        if self._stopping or self.manager is None or self.notice_task is not None:
            raise RuntimeError("Wiki worker is not prepared for startup")
        from .job_notifications import run as receive_notices

        self.notice_task = self.loop.create_task(receive_notices(self.manager), name="wiki-job-notifications")
        for user_id in tuple(self.pending):
            self.wake(user_id)

    def wake(self, user_id):
        if self._stopping:
            return
        if self.loop is not None:
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is not self.loop:
                self.loop.call_soon_threadsafe(self.wake, user_id)
                return
        if self.manager is not None:
            self.pending.add(user_id)
        if self.notice_task is not None and self.manager is not None and (
            user_id not in self.tasks or self.tasks[user_id].done()
        ):
            self.tasks[user_id] = asyncio.get_running_loop().create_task(
                self.run(user_id), name=f"wiki-curator-{user_id}"
            )

    def drain_blockers(self) -> tuple[str, ...]:
        if self.pending or self.executing or self.cancellations or any(not task.done() or not task.cancelled() and task.exception() is not None for task in self.tasks.values()):
            return ("curator, queued wake or cancellation cleanup",)
        return ()

    def begin_shutdown(self) -> None:
        """Seal wakes and issue curator cancellation before execution is drained."""
        self._stopping = True
        self._shutdown.set()
        self.pending.clear()
        for task in self.tasks.values():
            if not task.done() and not task.cancelling():
                task.cancel("shutdown")
        if self.notice_task is not None and not self.notice_task.done() and not self.notice_task.cancelling():
            self.notice_task.cancel("shutdown")

    async def stop(self, *, timeout: float = 8.0) -> None:
        """Join captured owners without cancelling their shielded cleanup."""
        self.begin_shutdown()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        tasks = set(self.tasks.values())
        if self.notice_task is not None:
            tasks.add(self.notice_task)
        while True:
            # Include verification callbacks still queued after task completion:
            # they may restore a failed owner. Inspect all registered outcomes.
            with self._cancellation_lock:
                cancellations = set(self.cancellations.values())
                settling = {task for key, task in self.cancellations.items() if key in self._settling}
                verifying = cancellations.intersection(self._verifying)
            tasks.update(cancellations)
            waiting = settling | {task for task in tasks if not task.done()}
            if waiting:
                _, pending = await asyncio.wait(waiting, timeout=max(0.0, deadline - loop.time()))
                if pending:
                    names = ", ".join(sorted(task.get_name() for task in pending))
                    raise RuntimeError(f"Wiki curator teardown remains unconfirmed: {names}")
            for task in tasks:
                if task.cancelled():
                    if task in cancellations and task not in verifying:
                        raise RuntimeError(f"Wiki curator teardown remains unconfirmed: {task.get_name()}")
                    continue
                error = task.exception()
                if error is not None and not (task in verifying and self._verification_refused(error)):
                    raise RuntimeError("Wiki curator teardown remains unconfirmed") from error
            with self._cancellation_lock:
                if not self.cancellations:
                    break
                if not self._settling and cancellations.issuperset(self.cancellations.values()):
                    raise RuntimeError("Wiki curator teardown remains unconfirmed: cancellation cleanup")
            tasks.clear()
        self.tasks.clear()
        self.notice_task = None
        self.pending.clear()
        self.manager = None
        self.loop = None

    async def run(self, user_id):
        retry_delay = self.RETRY_INITIAL_SECONDS
        unfinished = None
        recovering = True
        while not self._stopping:
            self.pending.discard(user_id)
            try:
                # Control-plane state must use the live registration. Content
                # processing below keeps its captured Store and grants.
                jobs = await _io(WikiJobs, user_id)
                if recovering:
                    for pending in await _io(jobs.pending_archives):
                        if self._stopping:
                            return
                        await self._finish_claim(jobs, pending)
                    recovering = False
                if unfinished is not None:
                    await self._finish_failed_job(user_id, *unfinished)
                    unfinished = None
                agent = await self._curator(jobs)
                if self._stopping:
                    return
                claim = await self._claim_job(jobs)
            except Exception as exc:
                registry.health.require_healthy()
                if self._stopping and isinstance(exc, WikiDatabaseBusy):
                    logger.warning("Wiki worker stopped during contention for account=%s; startup recovery required", user_id)
                    return
                if isinstance(exc, WikiError) and not isinstance(exc, WikiDatabaseBusy):
                    logger.exception("Wiki worker blocked for account=%s; inspect its registration and recovery diagnostics", user_id)
                    return
                logger.exception("Wiki worker unavailable for account=%s; retrying in %.1fs", user_id, retry_delay)
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, self.RETRY_MAX_SECONDS)
                continue
            retry_delay = self.RETRY_INITIAL_SECONDS
            if claim is None:
                if user_id in self.pending:
                    continue
                return
            try:
                await self.process(jobs, claim.job_id, claim, agent)
            except asyncio.CancelledError:
                try:
                    await self._finish_failed_job(user_id, claim, "interrupted", "Worker stopped; retry resumes unfinished items")
                except Exception:
                    logger.exception("Wiki interruption recording unavailable for account=%s job=%s; startup recovery required", user_id, claim.job_id)
                raise
            except Exception as exc:
                unfinished = (claim, "interrupted" if self._stopping else "failed", f"{type(exc).__name__}: {exc}")
                if self._stopping:
                    await self._finish_failed_job(user_id, *unfinished)
                    raise

    async def _claim_job(self, jobs):
        # A cancelled thread join still has to retain the committed claim's
        # identity. Otherwise shutdown can leave a job permanently running.
        claim = asyncio.create_task(_io(jobs.claim_next))
        try:
            return await asyncio.shield(claim)
        except asyncio.CancelledError:
            async def settle_claim():
                captured = await claim
                if captured is not None:
                    await self._finish_failed_job(jobs.user_id, captured, "interrupted", "Worker stopped while claiming this job; retry resumes unfinished items")
            try:
                await complete_cleanup(settle_claim())
            except Exception:
                logger.exception("Wiki claim interruption recording unavailable for account=%s; startup recovery required", jobs.user_id)
            raise

    async def _finish_failed_job(self, user_id, claim: JobClaim, status, error):
        jobs = await _io(WikiJobs, user_id)
        await self._write_terminal(jobs, claim, status=status, error=error)
        await self._finish_claim(jobs, claim)

    async def _finish_claim(self, jobs, claim):
        job = await _io(jobs.claimed_job, claim)
        if job is None:
            return
        if job["session_id"] and job["status"] != "cancelled":
            if self.manager is None:
                raise RuntimeError("Wiki worker cannot retire a session without its manager")
            session = self.manager.get_session(job["session_id"])
            if session is not None:
                await complete_cleanup(self.manager._await_backend_retirement(session))
                original = {ref["request_id"] for item in job["items"]
                            if (ref := item.get("worker_request"))
                            and ref.get("session_id") == session.id}
                # A legacy job without an exact original request cannot
                # safely retire a session now used by a human correction.
                if len(original) == 1:
                    await self._archive_execution(jobs, claim, session, original.pop(), recovering=True)
            if job["status"] == "failed":
                await self._retry_busy(partial(_io, jobs.finish_archive, claim))
        await self._retry_busy(partial(self._settle_claim, jobs, claim))

    async def _archive_execution(self, jobs, claim, session, request_id, *, recovering=False, interrupted_owner=False):
        manager = self.manager
        assert manager is not None

        def capture():
            current = job_execution.control_jobs(jobs)
            with registry.registered(current.user_id, current.store, current.registration):
                job = current.claimed_job(claim)
                if job is None or job["session_id"] != session.id:
                    return None
                if job["status"] == "cancelled" and not interrupted_owner:
                    return None
                return registry.archive_changes(current.store, claim.job_id)

        async def archive():
            signals = await _io(capture)
            if signals is None or recovering and manager.get_session(session.id) is not session:
                return True

            def check():
                if any(signal.is_set() for signal in signals):
                    raise WikiError("Wiki binding or dispatch changed before session archive", 409)

            async def authorize():
                return check

            try:
                await manager.archive_session(session.id, replace=False, only_request_id=request_id,
                                              authorize=authorize)
            except WikiError:
                if not any(signal.is_set() for signal in signals):
                    raise
                return False
            return True

        # Early invalidation also covers a requeue that subsequently rolled
        # back. Only the next snapshot can release the archive obligation.
        while not await self._retry_busy(archive):
            if self._stopping:
                raise asyncio.CancelledError("shutdown")

    async def _settle_claim(self, jobs, claim, owner=None):
        jobs = await _io(job_execution.control_jobs, jobs)
        current, redispatched = await _io(jobs._capture_dispatch, claim.job_id, claim)
        if current is None:
            return
        if current["status"] == "cancelled":
            async def finish_cancellation():
                cleanup = self.cancel_attempt(jobs, current, self.manager, owner=owner, redispatched=redispatched)
                if cleanup is not None:
                    await asyncio.shield(cleanup)
            await complete_cleanup(finish_cancellation())
        elif current["status"] != "running":
            try:
                await _io(jobs.release_unused, claim.job_id, dispatch=claim.dispatch)
            except WikiDatabaseBusy:
                registry.health.require_healthy()
                if not self._stopping or current["status"] not in {"completed", "completed_with_attention", "failed"}:
                    raise
                # recover_jobs scans committed terminal rows before opening the queue.
                logger.warning("Startup must resume reservation release for job=%s", claim.job_id)

    async def process(self, jobs, job_id, claim=None, agent=None):
        key = (str(jobs.store.state), job_id)
        if key in self.executing:
            raise WikiError("The previous maintenance execution has not retired", 409)
        owner = JobOwner()
        self.executing[key] = owner
        try:
            if claim is None:
                claim = await self._retry_io(jobs.capture_claim, job_id)
            elif await self._retry_io(jobs.claimed_job, claim) is None:
                return
            owner.entered_attempt = claim.dispatch[0]
            return await self._process(jobs, claim, agent)
        finally:
            if self.executing.get(key) is owner:
                self.executing.pop(key)
            owner.retired.set()
            if claim is not None:
                await self._retry_busy(partial(self._settle_claim, jobs, claim, owner))

    async def _retry_busy(self, operation):
        delay = self.RETRY_INITIAL_SECONDS
        while True:
            try:
                return await operation()
            except (WikiDatabaseBusy, DatabaseBusy, DatabaseAdmissionExpired):
                registry.health.require_healthy()
                if self._stopping:
                    raise
                logger.warning("Wiki worker storage busy; retrying in %.2fs", delay)
                # A committed cancellation is joined, never cancelled by
                # stop(). Wake it for one last attempt inside the drain budget.
                try:
                    await asyncio.wait_for(self._shutdown.wait(), delay)
                except TimeoutError:
                    pass
                delay = min(delay * 2, self.RETRY_MAX_SECONDS)

    async def _retry_io(self, function, *args, **kwargs):
        """Only for reads and writes with their own original-work check."""
        return await self._retry_busy(partial(_io, function, *args, **kwargs))

    async def _reread(self, jobs, job_id, item, error, *, attempt):
        finish = await self._retry_io(jobs.begin_reread, job_id, item, error, attempt=attempt)
        if finish is not None:
            await self._retry_io(finish)

    async def _write_terminal(self, jobs, claim, **fields):
        async def write():
            current = await _io(job_execution.control_jobs, jobs)
            job = await _io(current.claimed_job, claim)
            if job is not None and job["status"] == "running":
                await _io(current.update, claim.job_id, expected_status="running",
                          dispatch=claim.dispatch, **fields)

        await self._retry_busy(write)

    async def _record_execution(self, jobs, job_id, reference, phase, **fields):
        # transition re-reads the original coordinates in its write transaction.
        # Neither the admission call nor the receipt wait belongs in this loop.
        await self._retry_io(job_execution.transition, jobs, job_id, reference, phase, **fields)

    async def _curator(self, jobs):
        agent = await self._retry_busy(partial(self.manager.db.get_agent,
                                               jobs.registration["curator_agent_id"], jobs.user_id))
        if agent is None or agent.get("archived"):
            raise WikiError("Configured curator is no longer available", 409)
        return agent

    async def _process(self, jobs, claim, agent=None):
        job_id = claim.job_id
        config = await self._retry_io(registry.config, jobs.user_id)
        if config != jobs.registration:
            raise WikiError("Wiki registration changed; retry with the current binding", 409)
        if agent is None:
            agent = await self._curator(jobs)
        job = await self._retry_io(jobs.get, job_id)
        if job["status"] == "cancelled":
            return
        if (job["grant"] is None or job["grant"]["registration_generation"] != config["registration_generation"]
                or job["grant"]["vault_id"] != config["vault_id"]):
            await self._write_terminal(
                jobs, claim, status="failed", session_id=None,
                error=json.dumps({"code": "scope_review_required", "reason": "A current trusted V2 grant is required"}),
            )
            return
        job, conflicts = await self._retry_io(jobs.prepare_claimed_items, job)
        if job["status"] == "cancelled":
            return
        payload = job["payload"]
        if not conflicts and payload["kind"] == "submission" and payload["material"] and not jobs.unconfirmed(job):
            if not any(item.get("kind") != "creation" for item in job["items"]):
                doc = await _io(jobs.ingest, job_id)
                if (
                    doc is None
                    or (await self._retry_io(jobs.get, job_id))["status"] == "cancelled"
                ):
                    return
                job["items"].append(
                    {
                        "doc": doc["id"],
                        "path": doc["path"],
                        "revision": doc["revision"],
                        "quality": doc["quality"],
                        "status": "done" if doc.get("reused") else "pending",
                        **({"reused": True, "output": doc["path"], "output_revision": doc["revision"]} if doc.get("reused") else {}),
                    }
                )
                await _io(
                    jobs.update, job_id, expected_status="running", items=job["items"]
                )
        while True:
            job = await self._retry_io(jobs.get, job_id)
            if job["status"] == "cancelled":
                return
            # Recovery can inspect original work while admission is blocked.
            # Never mix that pass with a fresh request for other items.
            verifying = {job_execution.item_key(item): item for item in job["items"]
                         if item["status"] == "verifying" and job_execution.item_key(item) not in conflicts}
            batch = list(verifying.values())[:3]
            if not batch and conflicts:
                raise WikiError(DUPLICATE_ITEM_CONFLICT, 409)
            if not batch and not jobs.unconfirmed(job):
                batch = [i for i in job["items"] if i["status"] == "pending"][:3]
            if not batch:
                status = jobs.completion_status(job)
                await self._write_terminal(
                    jobs, claim,
                    status=status,
                    session_id=None,
                    **({"error": None} if status == "completed" else {}),
                )
                return
            briefing = []
            readable = []
            review_observations = payload.get('request', {}).get('reviews') or ([payload['request']['review']] if payload.get('request', {}).get('review') else [])
            review_by_doc = {review['doc']: review for review in review_observations}
            for item in batch:
                if item["status"] == "verifying":
                    if item.get("worker_request", {}).get("request_id"):
                        await self._recover_recorded_item(jobs, job_id, item, io=self._retry_io, claim=claim)
                    else:
                        item.update(status="unknown", error="Original request identity is unavailable; inspect the retained evidence")
                        await self._retry_io(jobs.settle_item, job_id, item)
                    continue
                if item.get("kind") == "creation":
                    if await self._retry_io(jobs.recover_creation, job_id, item):
                        await self._retry_io(jobs.settle_item, job_id, item)
                        continue
                    readable.append(item)
                    briefing.append({key: item[key] for key in ("kind", "path", "reservation_id")})
                    continue
                if await self._retry_io(jobs.recover_publication, job_id, item):
                    await self._retry_io(jobs.settle_item, job_id, item)
                    continue
                try:
                    require_markdown_maintenance(item["path"])
                    doc = await self._retry_io(jobs.store.read, item["doc"], length=1)
                    require_markdown_maintenance(doc["path"])
                    await self._retry_io(jobs.require_maintenance_health, doc["id"])
                except WikiError as exc:
                    item.update(status="attention", error=str(exc))
                    continue
                if doc["revision"] != item["revision"]:
                    await self._reread(jobs, job_id, item, "Source changed since this task was submitted", attempt=job["attempt"])
                elif doc["quality"] == "error" or doc["characters"] == 0:
                    item.update(
                        status="attention",
                        error=doc["metadata"].get(
                            "error",
                            "No extracted text; original retained, OCR/manual review required",
                        ),
                    )
                else:
                    item["quality"] = doc["quality"]
                    readable.append(item)
                    briefing.append(
                        {
                            key: doc[key]
                            for key in (
                                "id",
                                "path",
                                "revision",
                                "title",
                                "quality",
                                "characters",
                                "pages",
                            )
                        }
                    )
                    if doc['id'] in review_by_doc:
                        briefing[-1]['review_context'] = await self._retry_io(source_details.review_context, jobs, doc, review_by_doc[doc['id']])
            if not await self._retry_io(job_execution.save_progress, jobs, job_id, job["attempt"], batch):
                return
            if not readable or any(item["status"] == "unknown" for item in batch):
                continue
            if (await self._retry_io(jobs.get, job_id))["status"] == "cancelled":
                return
            request_id = uuid.uuid4().hex
            session = await self.manager.create_session(
                config["curator_agent_id"],
                name=f"Wiki 维护 {job_id[:8]}",
                # The worker owns this session through grant retirement and
                # publication verification. A schedule origin lets the generic
                # dispatcher archive it as soon as its execution receipt ends.
                origin="wiki",
                backend=agent.get("backend") or settings.default_backend,
            )
            try:
                reference = await self._retry_io(job_execution.prepare, jobs, job, readable, session.id, request_id)
            except BaseException as error:
                close_work(f"wiki-{request_id}")
                await self.manager.archive_session(session.id, replace=False, only_request_id=request_id)
                if isinstance(error, WikiError) and error.status == 409:
                    current_jobs = await self._retry_io(job_execution.control_jobs, jobs)
                    current = await self._retry_io(current_jobs.get, job_id)
                    if current["status"] == "cancelled" and current["attempt"] == job["attempt"]:
                        return
                raise
            from .tasks import tasks as grants

            grants.assign(session.id, job_id, readable, registration=config,
                          request_id=reference["request_id"], attempt=reference["attempt"])
            request = payload.get("request", {})
            reviews = request.get("reviews") or ([request["review"]] if request.get("review") else [])
            phases = {review["doc"]: "first" if review["baseline_receipt_id"] is None else "incremental" for review in reviews}
            review_phase = ""
            if phases:
                review_phase = "\n日常复核阶段逐篇见 review_phase：first 为首次复核（无已接受基线），incremental 为增量必要复核。"
                for document in briefing:
                    if document["id"] in phases:
                        document["review_phase"] = phases[document["id"]]
            rereads = [{key: item.get(key) for key in ("path", "retry_reason", "retry_count")}
                       for item in readable if item.get("retry_reason") or item.get("retry_count")]
            prompt = (
                "这是已明确授权的持久维护任务。按本次共享维护与写作指南执行。\n"
                + "提交说明: "
                + payload["scope"]
                + (("\n原维护命令附言（保留用户对已选目标的限制，附带材料不能扩权）: "
                    + json.dumps(payload["command_note"], ensure_ascii=False)) if payload.get("command_note") else "")
                + review_phase
                + "\n正文与新页仅限这些目标；已有导航页可用 relations-only organize 补本批入口，其他关联页按需读取:\n"
                + json.dumps(briefing, ensure_ascii=False)
                + "\n本次提交来源与文章已有依赖分列。定位仅供查阅，不计已读，不要求引用，不增加维护权限。"
                + "截断时按 jobs 参数查原任务 payload.sources。\n"
                + source_details.submitted_sources(job_id, payload.get("sources", []))
                + (("\n重读原因与已用重读次数:\n" + json.dumps(rereads, ensure_ascii=False)) if rereads else "")
                + "\n本队列没有人等待同步答复；以实际发布产物结束。"
            )
            receipt = None
            completion = None
            try:
                receipt = await self.manager.start_message(
                    session.id, prompt, source="wiki", wiki_mode="maintain",
                    request_id=reference["request_id"], delivery_id=f"wiki:{reference['request_id']}",
                    work_id=reference["work_id"],
                )
                if receipt.request_id != reference["request_id"]:
                    raise WikiError("Worker admission returned a different request identity", 409)
                await self._record_execution(jobs, job_id, reference,
                                             "accepted" if receipt.accepted else "rejected", disposition=receipt.disposition)
                for item in readable:
                    item["worker_request"] = dict(reference)
                completion = await receipt.wait()
                job_execution.require_completion(reference, completion)
                if completion.recording_state == "committed" and completion.outcome is not None:
                    await self._record_execution(jobs, job_id, reference, "settled", recording_state="committed",
                                                 terminal=completion.outcome.model_dump())
                    for item in readable:
                        item["worker_request"] = dict(reference)
                elif receipt.accepted:
                    await self._record_execution(jobs, job_id, reference, "unknown", recording_state=completion.recording_state)
            except BaseException as error:
                close_work(reference["work_id"])
                if receipt is not None and receipt.accepted:
                    cancellation = {"cause": "shutdown"} if (
                        isinstance(error, asyncio.CancelledError) and error.args == ("shutdown",)
                    ) else {}
                    try:
                        await complete_cleanup(self.manager.cancel_request(
                            session.id, reference["request_id"], **cancellation,
                        ))
                    except SessionOwnerUnavailable:
                        # The original writer has ended. Its receipt below
                        # still owns the result; finally joins its resources.
                        pass
                    if receipt.request_id != reference["request_id"]:
                        await self._record_execution(jobs, job_id, reference, "unknown")
                        raise
                    completion = await receipt.wait()
                    job_execution.require_completion(reference, completion)
                    if completion.state in {"recording_failed", "unavailable"}:
                        await self._mark_recording_failure(jobs, job_id, reference, completion)
                    else:
                        if completion.recording_state == "committed" and completion.outcome is not None:
                            await self._record_execution(jobs, job_id, reference, "settled", recording_state="committed",
                                                         terminal=completion.outcome.model_dump())
                        # The interrupted execution still owns this accepted
                        # request until finally retires its grant. Close its
                        # session before cancellation settlement joins it.
                        await self._archive_execution(
                            jobs, claim, session, reference["request_id"],
                            interrupted_owner=isinstance(error, asyncio.CancelledError),
                        )
                elif receipt is None:
                    await self._record_execution(jobs, job_id, reference, "unknown")
                raise
            finally:
                # Stop remains fast; the grants owner waits for captured old
                # process retirement before removing its authority.
                await complete_cleanup(job_execution.retire(self.manager, reference))
                close_work(reference["work_id"])
                grants.unassign(session.id)
                await self._record_execution(jobs, job_id, reference, reference["phase"], retired=True)
            if completion.state == "recording_failed" or receipt.accepted and completion.recording_state != "committed":
                await self._mark_recording_failure(jobs, job_id, reference, completion)
                continue
            errors = []
            if completion.outcome is None:
                errors.append(completion.reason or "Maintenance request was not executed")
            elif completion.outcome.status != "success":
                errors.append(completion.outcome.message or completion.outcome.code or "Maintenance execution failed")
            await self._archive_execution(jobs, claim, session, reference["request_id"])
            if (await self._retry_io(jobs.get, job_id))["status"] == "cancelled":
                return
            for item in readable:
                item["worker_request"] = dict(reference)
                if await self._settle_original_item(jobs, job_id, item, io=self._retry_io, claim=claim):
                    continue
                if item.get("kind") == "creation":
                    continue
                # A rejected publication can be reread within the existing
                # finite budget. Applied or uncertain effects never enter here.
                try:
                    current = await self._retry_io(jobs.store.read, item["doc"], length=1)
                except WikiError:
                    continue
                conflict = await self._retry_io(jobs.has_conflict, job_id, item["doc"])
                if current["revision"] != item["revision"] or conflict:
                    await self._reread(jobs, job_id, item, "; ".join(errors) or item["error"], attempt=job["attempt"])
            if not await self._retry_io(job_execution.save_progress, jobs, job_id, job["attempt"], readable, release=True):
                return

    async def _mark_recording_failure(self, jobs, job_id, reference, completion):
        reference = dict(reference)
        job_execution.require_completion(reference, completion)
        # This reference is control metadata, not authority to publish through
        # a replacement binding. Preserve it even if the captured Store retired.
        await self._record_execution(jobs, job_id, reference, "unknown", recording_state=completion.recording_state)

    async def _recover_recorded_item(self, jobs, job_id, item, *, io=_io, authorize_archive=None, claim=None):
        """Storage/publication verification only; never start another model."""
        reference = item["worker_request"]
        if reference.get("phase") == "rejected" and reference.get("disposition") in {"closed", "not_admitted"}:
            await io(jobs.settle_item, job_id, item)
            return
        session_id, request_id = reference.get("session_id"), reference["request_id"]
        if not session_id:
            item.update(status="unknown", error="Original session identity is unavailable; inspect the retained evidence")
            return
        session = self.manager.get_session(session_id)
        if not reference.get("retired"):
            item.update(status="unknown", error="Original execution retirement is not proven; content was not regenerated")
            return
        terminal = partial(jobs.original_terminal, self.manager, reference)
        outcome = await self._retry_busy(terminal) if claim is not None else await terminal()
        if outcome is None:
            # A missing model terminal does not prevent verifying the file and index.
            await io(jobs.settle_item, job_id, item)
            item.update(status="unknown", error="Original execution result is not committed; content was not regenerated")
            return
        reference = dict(reference)
        current = await io(jobs.get, job_id)
        if job_execution.is_current(current, reference):
            await io(job_execution.transition, jobs, job_id, reference, "settled", recording_state="committed", terminal=outcome)
        else:
            # A retained original request supplies evidence, never admission or
            # a state transition in the replacement maintenance attempt.
            reference.update(phase="settled", recording_state="committed", terminal=outcome)
        item["worker_request"] = reference
        await self._settle_original_item(jobs, job_id, item, outcome, io=io, claim=claim)
        if session is not None and claim is not None:
            await self._archive_execution(jobs, claim, session, request_id, recovering=True)
        elif session is not None:
            await self.manager.archive_session(session_id, replace=False, only_request_id=request_id,
                                               authorize=authorize_archive)

    async def _settle_original_item(self, jobs, job_id, item, outcome=None, *, io=_io, claim=None):
        recovered = await io(jobs.settle_item, job_id, item, outcome)
        reference = item.get("worker_request") or {}
        if not recovered and reference.get("request_id"):
            read = partial(self.manager.db.get_request_missing_decisions, reference["session_id"], reference["request_id"])
            decisions = await self._retry_busy(read) if claim is not None else await read()
            if decisions:
                terminal = outcome or reference.get("terminal")
                failure = [item["error"]] if terminal and terminal.get("status") != "success" and item.get("error") else []
                item.update(status="attention", error="\n\n".join([*failure, *decisions]))
                return True  # Settled attention; missing input never authorizes another model pass.
        return recovered


worker = WikiWorker()
