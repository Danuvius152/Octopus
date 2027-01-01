"""Persist an exact worker request before admission; late facts use its coordinates."""

import asyncio
import json
from datetime import UTC, datetime

from . import job_items
from .maintenance_contract import MAINTENANCE_OPERATIONS
from .registry import registry
from .store import WikiDatabaseBusy, WikiError


def item_key(item):
    return ("reservation", item["reservation_id"]) if item.get("kind") == "creation" else ("document", item["doc"])


def coordinates(reference):
    return tuple(reference.get(key) for key in ("attempt", "session_id", "request_id"))


def save_progress(jobs, job_id, attempt, batch, *, release=False):
    """Merge this worker's items only. A later claim or reread owns its own budget."""
    updates = {item_key(item): item for item in batch}
    with jobs.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = jobs.get(job_id, db=db)
        if current["status"] != "running" or current["attempt"] != attempt:
            return False
        for index, prior in enumerate(current["items"]):
            item = updates.get(item_key(prior))
            if item is None or item == prior:
                continue
            if (prior["status"] not in {"pending", "verifying"}
                    or prior.get("retry_count", 0) != item.get("retry_count", 0)
                    or coordinates(prior.get("worker_request", {})) != coordinates(item.get("worker_request", {}))):
                continue
            current["items"][index] = item
        db.execute("UPDATE jobs SET items=?,session_id=?,updated_at=? WHERE id=?",
                   (job_items.encode(current["items"]), None if release else current["session_id"],
                    datetime.now(UTC).isoformat(), job_id))
        return True


def is_current(job, reference):
    return (reference.get("attempt") == job["attempt"]
            and any(coordinates(item.get("worker_request", {})) == coordinates(reference) for item in job["items"]))


def control_jobs(captured):
    """Reacquire control metadata in the same vault, without renewing write grants."""
    if not captured.store._retired and registry.config(captured.user_id) == captured.registration:
        return captured
    if captured.caller is not None:
        raise WikiError("The original Wiki control registration changed", 409)
    from .jobs import WikiJobs

    current = WikiJobs(captured.user_id)
    if (current.store.state.resolve() != captured.store.state.resolve()
            or current.registration["vault_id"] != captured.registration["vault_id"]):
        raise WikiError("Original worker control belongs to another vault", 409)
    return current


def prepare(jobs, job, batch, session_id, request_id):
    """One final writer CAS, before either assignment or start_message exists."""
    reference = {"attempt": job["attempt"], "session_id": session_id, "request_id": request_id,
                 "work_id": f"wiki-{request_id}", "phase": "prepared"}
    expected = {item_key(item): item for item in batch}
    if not batch or len(expected) != len(batch) or len(batch) > 3:
        raise ValueError("Worker admission needs its exact bounded batch")
    with registry._account_lock(jobs.user_id), registry.registration_lock(jobs.user_id), jobs.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if registry.config(jobs.user_id) != jobs.registration:
            raise WikiError("Wiki registration changed before worker admission", 409)
        current = jobs.get(job["id"], db=db)
        if jobs.unconfirmed(current):
            raise WikiError("Verify the original unknown execution or effect before another admission", 409)
        if ((current["attempt"], current["status"], current["session_id"])
                != (job["attempt"], "running", job["session_id"])):
            raise WikiError("Original maintenance attempt changed before worker admission", 409)
        selected = [item for item in current["items"] if item_key(item) in expected]
        if len(selected) != len(batch):
            raise WikiError("Original worker batch changed before admission", 409)
        for item in selected:
            if item != expected[item_key(item)] or item["status"] != "pending":
                raise WikiError("Original worker item changed before admission", 409)
            prior = item.get("worker_request")
            if prior and prior.get("phase") not in {"settled", "rejected"}:
                raise WikiError("Verify the original worker request before another admission", 409)
            if prior:
                item.setdefault("previous_worker_requests", []).append(prior)
            item["worker_request"] = dict(reference)
        db.execute("UPDATE jobs SET session_id=?,items=?,updated_at=? WHERE id=?", (
            session_id, job_items.encode(current["items"]), datetime.now(UTC).isoformat(), job["id"],
        ))
    # Only reflect a prepared intent in the caller after its durable commit.
    for item in batch:
        prior = item.get("worker_request")
        if prior:
            item.setdefault("previous_worker_requests", []).append(prior)
        item["worker_request"] = dict(reference)
    job["session_id"] = session_id
    return reference


def transition(jobs, job_id, reference, phase, *, recording_state=None, disposition=None, terminal=None, retired=False):
    """Merge only original execution metadata, never stale item outcomes or status."""
    jobs = control_jobs(jobs)
    allowed = {
        "prepared": {"prepared", "accepted", "rejected", "unknown", "settled"},
        "accepted": {"accepted", "unknown", "settled"},
        "unknown": {"unknown", "accepted", "rejected", "settled"},
        "rejected": {"rejected"}, "settled": {"settled"},
    }
    with jobs.admission_write() as db:
        current = jobs.get(job_id, db=db)
        if current["attempt"] != reference["attempt"]:
            raise WikiError("Original worker attempt was superseded", 409)
        matched = [item for item in current["items"]
                   if coordinates(item.get("worker_request", {})) == coordinates(reference)]
        if not matched:
            raise WikiError("Original worker session/request was superseded", 409)
        changed = False
        for item in matched:
            before = json.dumps(item, ensure_ascii=False, sort_keys=True)
            prior = item["worker_request"]
            if phase not in allowed.get(prior.get("phase"), set()):
                raise WikiError("Original worker handoff phase changed", 409)
            following = prior | {"phase": phase}
            if recording_state is not None:
                following["recording_state"] = recording_state
            if disposition is not None:
                following["disposition"] = disposition
            if terminal is not None:
                if terminal.get("request_id") != reference["request_id"] or phase != "settled":
                    raise WikiError("Original worker terminal does not match its execution", 409)
                following["terminal"] = terminal
            if retired:
                following["retired"] = True
            if phase == "unknown":
                item["status"] = "unknown"
                item["error"] = "Original request admission or result recording is unconfirmed; verify it without rerunning the model"
            item["worker_request"] = following
            changed |= json.dumps(item, ensure_ascii=False, sort_keys=True) != before
        if changed:
            db.execute("UPDATE jobs SET items=?,updated_at=? WHERE id=?", (
                job_items.encode(current["items"]), datetime.now(UTC).isoformat(), job_id,
            ))
    reference.update(phase=phase)
    if recording_state is not None:
        reference["recording_state"] = recording_state
    if disposition is not None:
        reference["disposition"] = disposition
    if terminal is not None:
        reference["terminal"] = terminal
    if retired:
        reference["retired"] = True
    return reference


def require_completion(reference, completion):
    request_id = reference["request_id"]
    if (completion.operation != "message" or completion.input_request_id != request_id or completion.request_id != request_id
            or completion.outcome is not None and completion.outcome.request_id != request_id):
        raise WikiError("Original worker completion request does not match its prepared intent", 409)


async def retire(manager, reference):
    """Join the original work's captured resources, including a held backend."""
    from ..bg_tasks import bg_task_manager
    from ..mcp_identity import close_work

    work_id = reference["work_id"]
    close_work(work_id)

    async def sessions():
        affected = await manager.close_work(work_id)
        await manager.finish_work_cancellation([affected])

    await join_retirement(bg_task_manager.cancel_work(work_id), sessions())


async def join_retirement(*operations):
    """Report failures after every captured cleanup and join has finished."""
    results = await asyncio.gather(*operations, return_exceptions=True)
    errors = [result for result in results if isinstance(result, BaseException)]
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise BaseExceptionGroup("Original maintenance resource retirement failed", errors)


async def cancel_requests(manager, references):
    from ..mcp_identity import close_work
    from ..sessions.runtime_types import SessionOwnerUnavailable

    unavailable = {}

    async def stop(ref):
        try:
            await manager.cancel_request(ref["session_id"], ref["request_id"])
        except SessionOwnerUnavailable as exc:
            if not manager.session_owner_failed(ref["session_id"]):
                raise
            # A failed owner may have committed before its projection failed.
            # Settlement must verify this exact request after joining retirement.
            unavailable[coordinates(ref)] = exc

    operations = []
    for reference in references:
        if reference.get("session_id") and reference.get("request_id") and reference.get("phase") != "rejected":
            operations.append(stop(reference))
            if work_id := reference.get("work_id"):
                close_work(work_id)
                operations.append(retire(manager, reference))
    await join_retirement(*operations)
    return unavailable


def require_retired(store, job, *, manager=None):
    """Use the original live and durable retirement facts, never job status."""
    from .jobs import WikiWorker, worker
    from .tasks import tasks

    if ((str(store.state.resolve()), job["id"]) in WikiWorker.executing
            or tasks.owns_job(job["id"])):
        raise WikiError("The previous maintenance assignment has not retired", 409)
    manager = manager or worker.manager
    references = job_items.references(job.get("items", []))
    legacy_session = job.get("session_id")
    if manager and legacy_session and not any(ref.get("work_id") and ref.get("session_id") == legacy_session
                                              for ref in references):
        exact = {ref["request_id"] for ref in references
                 if ref.get("session_id") == legacy_session and ref.get("request_id")}
        if manager.session_has_resources(legacy_session, exact or None):
            raise WikiError("The previous maintenance execution has not retired", 409)
    for reference in references:
        active = manager and (
            manager.work_has_resources(reference["work_id"]) if reference.get("work_id") else
            manager.session_has_resources(reference["session_id"], {reference["request_id"]})
            if reference.get("session_id") and reference.get("request_id") else False
        )
        if active:
            raise WikiError("The previous maintenance execution has not retired", 409)
        if reference.get("retired") or reference.get("phase") == "rejected":
            continue
        raise WikiError("Original execution retirement is not proven; inspect the retained evidence", 409)


def possible_effects(job):
    """Keep rejected receipts in history, but exclude them from effect settlement."""
    return [receipt for receipt in job["receipts"] if receipt["status"] != "rejected"]


def pending_index_count(db, job_id, checked=None):
    """Only a continuous chain to a verified output supersedes an old index.

    The index holds the current document. Keep earlier publications' actual
    indexed bits, including failures. Walk the original receipts backwards
    because job_publications.input_revision points to the first job input.
    """
    pending = {}
    expected = {} if checked is None else dict(checked)
    for row in db.execute("""SELECT p.change_id,r.document_id,p.output_revision,p.indexed,c.after_hash
            FROM job_publications p JOIN changes c ON c.id=p.change_id
            LEFT JOIN change_retention r ON r.change_id=p.change_id
            WHERE p.job_id=? AND c.status='applied' ORDER BY p.rowid""", (job_id,)):
        doc = row["document_id"]
        if not row["indexed"]:
            pending[row["change_id"]] = (doc, row["output_revision"])
        elif checked is None and doc and row["after_hash"] == row["output_revision"]:
            # Observation is read-only. Only cancellation can check files
            # afresh; the card needs a persisted successful index receipt.
            expected[doc] = row["output_revision"]
    if not pending:
        return 0
    successors = set()
    for receipt in db.execute("""SELECT o.doc_id,o.change_id,o.input_revision,o.output_revision,
            CASE WHEN o.change_id IS NULL THEN 'applied' ELSE c.status END AS status
            FROM operation_receipts o LEFT JOIN changes c ON c.id=o.change_id
            WHERE o.job_id=? AND c.status IS NOT 'rejected' ORDER BY o.rowid DESC""", (job_id,)):
        doc = receipt["doc_id"]
        if doc not in expected:
            continue
        if receipt["status"] != "applied" or receipt["output_revision"] != expected[doc]:
            del expected[doc]
            continue
        change = receipt["change_id"]
        if not change:
            continue
        if doc in successors and pending.get(change) == (doc, expected[doc]):
            del pending[change]
        successors.add(doc)
        expected[doc] = receipt["input_revision"]
    return len(pending)


def reconcile_cancelled_effects(jobs, captured, *, manager):
    """Verify accepted effects and repair derived indexing, with no new work.

    Operation receipts remain unchanged. Items record the actual verification
    result; a saved framework input still awaits its original organization.
    """
    from .history import WikiHistory

    # Verification must not run the history writer's implicit recovery of
    # prepared changes. Such a proposal remains uncertain and retained.
    with WikiHistory(jobs.store).locked(), registry._account_lock(jobs.user_id), registry.registration_lock(jobs.user_id):
        if registry.config(jobs.user_id) != jobs.registration:
            raise WikiError("Wiki registration changed before cancellation verification", 409)
        job = jobs.get(captured["id"])
        if (job["attempt"], job["status"]) != (captured["attempt"], "cancelled"):
            raise WikiError("Original cancellation changed before output verification", 409)
        jobs.require_retired(job, manager=manager)
        before = json.dumps(job["items"], ensure_ascii=False)
        receipts = possible_effects(job)
        verified = all(receipt["status"] == "applied" for receipt in receipts)
        for item in job["items"]:
            item.pop("cancellation_effect_error", None)
            if item["status"] == "excluded":
                # Its original receipts are still verified below; finite
                # re-admission has removed this item from result settlement.
                continue
            if item.get("kind") == "creation":
                effects = [receipt for receipt in receipts
                           if receipt["details"].get("creation_reservation_id") == item["reservation_id"]
                           or (item.get("doc") and receipt["item_doc"] == item["doc"]
                               and receipt["operation"] in MAINTENANCE_OPERATIONS)]
            elif item.get("doc"):
                effects = [receipt for receipt in receipts if receipt["item_doc"] == item["doc"]]
            else:
                effects = []
            if any(receipt["status"] != "applied" for receipt in effects):
                item.update(status="unknown", index_complete=False, error="Original operation has no confirmed applied marker")
                continue
            if not effects:
                if item["status"] in {"unknown", "verifying"}:
                    jobs.settle_execution(item, recovered=False, unknown=True)
                continue
            if jobs.settle_item(job["id"], item) and not item.get("index_complete"):
                verified = False

        latest = {receipt["doc_id"]: receipt for receipt in receipts if receipt["doc_id"]}
        checked = {}
        for receipt in latest.values():
            related = [item for item in job["items"] if item.get("doc") and item["doc"] in {receipt["item_doc"], receipt["doc_id"]}]
            try:
                if receipt["status"] != "applied":
                    raise WikiError("Original operation has no confirmed applied marker", 409)
                if receipt["output_revision"] is None:
                    with jobs.store.connect() as db:
                        identity = db.execute("SELECT path FROM document_identities WHERE id=?", (receipt["doc_id"],)).fetchone()
                    if (not receipt["change_id"] or identity is None or identity["path"] is not None
                            or jobs.store.path(receipt["path"]).exists()):
                        raise WikiError("Original removal could not be verified", 409)
                    continue
                output = jobs.store.read(receipt["doc_id"], length=1, expected_revision=receipt["output_revision"])
                if output["path"] != receipt["path"]:
                    raise WikiError("Original output path or identity changed", 409)
                with jobs.admission_write() as db:
                    jobs.settle_index(db, job["id"], output)
                checked[output["id"]] = output["revision"]
                if receipt["operation"] == "ingest":
                    for item in related:
                        if not jobs.publication(job["id"], item.get("doc")):
                            item.update(output=output["path"], output_revision=output["revision"],
                                        receipt_id=receipt["id"], operation="ingest", index_complete=True)
            except WikiDatabaseBusy:
                raise
            except WikiError as exc:
                verified = False
                for item in related:
                    item.update(index_complete=False, cancellation_effect_error=str(exc))
                    if item["status"] not in {"excluded", "unknown"}:
                        item["status"] = "attention"
        with jobs.store.connect() as db:
            verified = verified and pending_index_count(db, job["id"], checked) == 0
        after = json.dumps(job["items"], ensure_ascii=False)
        if after != before:
            with jobs.admission_write() as db:
                current = jobs.get(job["id"], db=db)
                jobs.require_retired(current, manager=manager)
                if ((current["attempt"], current["status"]) != (job["attempt"], "cancelled")
                        or json.dumps(current["items"], ensure_ascii=False) != before
                        or registry.config(jobs.user_id) != jobs.registration):
                    raise WikiError("Original cancellation changed during output verification", 409)
                db.execute("UPDATE jobs SET items=? WHERE id=?", (job_items.encode(job["items"]), job["id"]))
        return verified
