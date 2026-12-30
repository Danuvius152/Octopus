"""At-least-once cross-database delivery; the receiver commits before ACK."""

import asyncio
import logging
import sqlite3

from ..aio import complete_cleanup
from . import job_events, job_returns, storage
from .registry import registry
from .store import WikiError

logger = logging.getLogger(__name__)
_active = 0


def active_blockers() -> tuple[str, ...]:
    if _active:
        return ("notification receive, return or ACK",)
    return ()


def drain_blockers() -> tuple[str, ...]:
    """Read original ACK obligations, including polling and failure gaps."""
    if busy := active_blockers():
        return busy
    for _user_id, state in registry.states(include_blocked=True):
        if not (state / "config.json").is_file():
            continue
        try:
            # A read-only, zero-wait inspection neither constructs a Store nor
            # waits on a live writer. The outbox remains the sole authority.
            with storage.connect(state / "index.sqlite3", registry.health, write=False, timeout=0) as db:
                if db.execute("SELECT 1 FROM wiki_job_deliveries WHERE acknowledged=0 LIMIT 1").fetchone():
                    return ("unacknowledged notification",)
        except (OSError, sqlite3.Error):
            return ("notification ledger inspection unavailable",)
    return ()


async def _io(function, *args):
    return await registry.run_sync(function, *args)


def _pending(jobs, cursor):
    with jobs.store.connect() as db:
        after, through = cursor if cursor else (None, db.execute("SELECT coalesce(max(rowid),0) FROM wiki_job_outbox").fetchone()[0])
        deliveries = job_events.pending(db, after=after, through=through)
        if not deliveries and after is not None:
            through = db.execute("SELECT coalesce(max(rowid),0) FROM wiki_job_outbox").fetchone()[0]
            deliveries = job_events.pending(db, through=through)
        return deliveries, through


def _acknowledge(jobs, delivery, outcome):
    with registry._account_lock(jobs.user_id), registry.registration_lock(jobs.user_id), jobs.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if registry.config(jobs.user_id) != jobs.registration:
            raise WikiError("Wiki registration changed before notification acknowledgement", 409)
        job_events.acknowledge(db, delivery["event_id"], delivery["subscriber_id"], outcome)


async def dispatch(jobs, manager):
    global _active
    _active += 1
    try:
        return await _dispatch(jobs, manager)
    finally:
        _active -= 1


async def _dispatch(jobs, manager):
    """One fair bounded batch. Failed deliveries keep their original identity.

    A fixed high watermark bounds each pass even while new events arrive.
    The cursor only schedules attempts; durable ACKs remain the sole truth.
    """
    if not hasattr(manager, "_wiki_notice_cursors"):
        manager._wiki_notice_cursors = {}
    key = (jobs.user_id, jobs.registration["vault_id"], str(jobs.store.state))
    deliveries, through = await _io(_pending, jobs, manager._wiki_notice_cursors.get(key))
    failure = None
    for delivery in deliveries:
        try:
            outcome = await complete_cleanup(manager.db.receive_wiki_job_notice(
                jobs.registration["vault_id"], jobs.user_id, delivery,
            ))
            if outcome == "delivered" and delivery["kind"] in {"chat", "schedule"}:
                # An invalidation only; reconnect reads the committed card.
                await manager._broadcast({
                    "type": "wiki_job_changed", "session_id": delivery["target"],
                    "vault_id": jobs.registration["vault_id"], "job_id": delivery["job_id"],
                    "state_version": delivery["state_version"],
                }, user_id=jobs.user_id)
                outcome = await job_returns.deliver(jobs, manager, delivery, _io)
            if outcome is not None:
                await _io(_acknowledge, jobs, delivery, outcome)
        except Exception as exc:
            failure = failure or exc
        manager._wiki_notice_cursors[key] = ((delivery["outbox_order"], delivery["subscriber_id"]), through)
    if failure is not None:
        raise failure
    return len(deliveries)


async def run(manager):
    """A worker-owned receiver survives jobs finishing and resumes after restart."""
    from .jobs import WikiJobs

    while True:
        for user_id in await _io(registry.configured_users):
            try:
                jobs = await _io(WikiJobs, user_id)
                await dispatch(jobs, manager)
            except Exception as error:
                logger.exception("Wiki notification delivery remains pending for account=%s", user_id)
                # The joined I/O can fail after cleanup deferred cancellation.
                # Its domain error must not restart a cancelled receiver.
                if (receiver := asyncio.current_task()) is not None and receiver.cancelling():
                    raise asyncio.CancelledError from error
        await asyncio.sleep(1)
