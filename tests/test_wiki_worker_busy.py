"""Queue progress after temporary contention on healthy Wiki storage."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from server.service_health import ServiceHealth
from server.wiki.jobs import WikiJobs, WikiWorker
from server.wiki.registry import registry
from server.wiki.store import WikiDatabaseBusy, WikiError
from tests.wiki_jobs import jobs as jobs


async def curator(agent_id, user_id):
    return {"id": agent_id}


async def refuse_session(*args, **kwargs):
    raise RuntimeError("Session creation refused")


async def test_configuration_error_stops_the_queue_and_reports(jobs, monkeypatch, caplog):
    job = jobs.enqueue("blocked", {"kind": "curation", "scope": "empty selection"}, [])
    opens = []

    def invalid(user_id):
        opens.append(user_id)
        raise WikiError("Invalid retained registration", 503)

    with monkeypatch.context() as patch:
        patch.setattr(registry, "store", invalid)
        await asyncio.wait_for(WikiWorker().run(jobs.user_id), 2)
    assert opens == [jobs.user_id]
    assert "Invalid retained registration" in caplog.text
    assert jobs.get(job["id"])["status"] == "queued"


async def test_deleted_curator_blocks_queue_until_configuration_is_repaired(jobs, caplog):
    first, second = [jobs.enqueue(name, {"kind": "curation", "scope": name}, []) for name in ("a", "b")]

    async def missing(*args):
        return None

    worker = WikiWorker()
    worker.manager = SimpleNamespace(db=SimpleNamespace(get_agent=missing))
    await asyncio.wait_for(worker.run(jobs.user_id), 3)
    assert jobs.get(second["id"])["status"] == "queued"
    assert jobs.get(first["id"])["status"] == "queued"
    assert "Configured curator" in caplog.text


async def test_busy_after_failure_releases_before_next_claim(jobs, monkeypatch):
    first, second = [
        jobs.maintain(name, "", "Create", [], None, [], "human",
                      creation={"purpose": "requested_knowledge_page", "paths": [f"Library/{name}.md"]})
        for name in ("first", "second")
    ]
    worker = WikiWorker()
    worker.RETRY_INITIAL_SECONDS = 0.001
    release = WikiJobs.release_unused
    attempts = []
    executions = []

    async def refuse(*args, **kwargs):
        executions.append(jobs.get(first["id"])["grant"]["reservations"][0]["state"])
        await refuse_session()

    def busy(self, job_id, **kwargs):
        if job_id == first["id"] and self.get(job_id)["status"] == "failed" and len(attempts) < 2:
            attempts.append(self.get(second["id"])["status"])
            raise WikiDatabaseBusy("busy during release", 503)
        return release(self, job_id, **kwargs)

    worker.manager = SimpleNamespace(db=SimpleNamespace(get_agent=curator), create_session=refuse)
    monkeypatch.setattr(WikiJobs, "release_unused", busy)
    await asyncio.wait_for(worker.run(jobs.user_id), 3)
    assert attempts == ["queued", "queued"]
    assert executions == ["reserved", "released"]
    for job in (first, second):
        result = jobs.get(job["id"])
        assert result["status"] == "failed"
        assert "Session creation refused" in result["error"]
        assert result["grant"]["reservations"][0]["state"] == "released"


@pytest.mark.parametrize("stage", ["open", "claim", "terminal", "readback"])
async def test_busy_preserves_completion_without_another_wake(jobs, monkeypatch, stage):
    job = jobs.enqueue("empty", {"kind": "curation", "scope": "empty selection"}, [])
    worker = WikiWorker()
    worker.RETRY_INITIAL_SECONDS = 0.001
    terminals = []
    faults = []

    def contend(at):
        if stage == at and len(faults) < 2:
            faults.append(at)
            raise WikiDatabaseBusy("temporary contention", 503)

    store, claim, update = registry.store, WikiJobs.claim_next, WikiJobs.update

    def open_store(*args, **kwargs):
        contend("open")
        return store(*args, **kwargs)

    def claim_next(self):
        contend("claim")
        return claim(self)

    def write(self, job_id, **fields):
        if fields.get("status") == "completed":
            contend("terminal")
            terminals.append(job_id)
            result = update(self, job_id, **fields)
            contend("readback")
            return result
        return update(self, job_id, **fields)

    worker.manager = SimpleNamespace(db=SimpleNamespace(get_agent=curator))
    monkeypatch.setattr(registry, "store", open_store)
    monkeypatch.setattr(WikiJobs, "claim_next", claim_next)
    monkeypatch.setattr(WikiJobs, "update", write)
    await asyncio.wait_for(worker.run(jobs.user_id), 3)
    assert jobs.get(job["id"])["status"] == "completed"
    assert terminals == [job["id"]]
    assert jobs.get(job["id"])["attempt"] == 1
    assert len(faults) == (1 if stage == "readback" else 2)


@pytest.mark.parametrize("status", ["failed", "completed_with_attention"])
async def test_shutdown_during_busy_release_recovers_only_unused_paths(jobs, monkeypatch, status):
    def create(name):
        return jobs.maintain(name, "", "Create", [], None, [], "human",
                             creation={"purpose": "requested_knowledge_page", "paths": [f"Library/{name}.md"]})

    if status == "failed":
        first = create("first")
    else:
        first = jobs.maintain("first", "", "Create", [], None, [], "human",
                              creation={"purpose": "requested_knowledge_page",
                                        "paths": ["Library/first.md", "Library/unknown.md"]})
        first["items"][1]["status"] = "unknown"
        jobs.update(first["id"], items=first["items"])
    following = create("following")
    worker = WikiWorker()
    loop = asyncio.get_running_loop()
    blocked = asyncio.Event()
    release = WikiJobs.release_unused

    def busy(self, job_id, **kwargs):
        if self.get(job_id)["status"] == status:
            loop.call_soon_threadsafe(blocked.set)
            raise WikiDatabaseBusy("busy during shutdown", 503)
        return release(self, job_id, **kwargs)

    worker.manager = SimpleNamespace(db=SimpleNamespace(get_agent=curator), create_session=refuse_session)
    with monkeypatch.context() as patch:
        patch.setattr(WikiJobs, "release_unused", busy)
        worker.tasks[jobs.user_id] = asyncio.create_task(worker.run(jobs.user_id))
        try:
            await asyncio.wait_for(blocked.wait(), 3)
        finally:
            await worker.stop()
    assert jobs.get(first["id"])["status"] == status
    assert jobs.get(first["id"])["grant"]["reservations"][0]["state"] == "reserved"
    assert jobs.get(following["id"])["status"] == "queued"
    await registry.stop()
    registry.bind_health(ServiceHealth())
    await registry.start(paused=True, previous_writers_retired=True)
    reopened = WikiJobs(jobs.user_id)
    assert reopened.get(first["id"])["grant"]["reservations"][0]["state"] == "released"
    assert reopened.get(following["id"])["grant"]["reservations"][0]["state"] == "reserved"
    assert reopened.next_queued() == following["id"]


async def test_cancel_wins_during_terminal_contention_and_owns_busy_release(jobs, monkeypatch):
    job = jobs.maintain("cancel", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    following = jobs.enqueue("next", {"kind": "curation", "scope": "empty"}, [])
    loop = asyncio.get_running_loop()
    entered, resume = asyncio.Event(), threading.Event()
    update, release = WikiJobs.update, WikiJobs.release_unused
    waits = []

    def terminal(self, job_id, **fields):
        if job_id == job["id"] and fields.get("status") == "failed":
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(4)
            raise WikiDatabaseBusy("busy before terminal", 503)
        return update(self, job_id, **fields)

    def busy(self, job_id, **kwargs):
        if job_id == job["id"] and len(waits) < 2:
            waits.append(self.get(following["id"])["status"])
            raise WikiDatabaseBusy("busy releasing cancelled job", 503)
        return release(self, job_id, **kwargs)

    monkeypatch.setattr(WikiWorker, "RETRY_INITIAL_SECONDS", 0.001)
    worker = WikiWorker()
    worker.manager = SimpleNamespace(db=SimpleNamespace(get_agent=curator), create_session=refuse_session)
    with monkeypatch.context() as patch:
        patch.setattr(WikiJobs, "update", terminal)
        patch.setattr(WikiJobs, "release_unused", busy)
        running = asyncio.create_task(worker.run(jobs.user_id))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait_for(jobs.cancel(job["id"], None, operation_id="cancel"), 3)
            resume.set()
            await asyncio.wait_for(asyncio.shield(running), 3)
        finally:
            resume.set()
            worker.begin_shutdown()
            if not running.done():
                running.cancel()
            await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), 4)
            if worker.cancellations:
                patch.undo()
                await jobs.verify(job["id"], None)
    assert waits == ["queued", "queued"]
    assert jobs.get(job["id"])["status"] == "cancelled"
    assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "released"
    assert jobs.get(following["id"])["status"] == "completed"
    assert not worker.drain_blockers()
