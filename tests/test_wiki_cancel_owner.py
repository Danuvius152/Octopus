"""Waiting HTTP callers never own or duplicate retirement of a Wiki request."""

import asyncio
import threading

import pytest

from server.wiki import job_execution
from server.wiki.jobs import WikiJobs, WikiWorker
from tests.test_wiki_job_events import enqueue
from tests.wiki_job_runtime import Curator
from tests.wiki_job_runtime import client as client
from tests.wiki_jobs import jobs as jobs


async def test_registry_waits_for_committed_cancel_between_thread_dispatches(jobs, monkeypatch):
    from server.wiki.registry import registry
    from server.wiki.store import WikiError

    job = jobs.maintain("shutdown", "", "Create requested knowledge", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    entered, release = asyncio.Event(), asyncio.Event()
    original = job_execution.cancel_requests

    async def held(manager, references):
        entered.set()
        await release.wait()
        await original(manager, references)

    monkeypatch.setattr(job_execution, "cancel_requests", held)
    cancelled = await jobs.cancel(job["id"], object())
    assert cancelled["settlement_phase"] == "pending"
    await asyncio.wait_for(entered.wait(), 2)
    stopping = asyncio.create_task(registry.stop())
    try:
        async with asyncio.timeout(2):
            while not registry._stopped:
                await asyncio.sleep(0)
        with pytest.raises(WikiError, match="closed"):
            await registry.run_sync(lambda: None)
        await asyncio.wait({stopping}, timeout=0.1)
        assert not stopping.done()
    finally:
        release.set()
        await asyncio.wait_for(stopping, 4)
    registry.resume_access()
    result = WikiJobs(jobs.user_id).get(job["id"])
    assert result["settlement_phase"] == "confirmed"
    assert result["grant"]["reservations"][0]["state"] == "released"


async def test_cancelled_claim_needs_manual_verification_but_no_longer_blocks_drain(jobs):
    job = jobs.maintain("claimed", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    assert jobs.next_queued() == job["id"]
    await jobs.cancel(job["id"], None)
    await asyncio.gather(*WikiWorker.cancellations.values())
    current = jobs.get(job["id"])
    assert current["settlement_phase"] == "attention"
    assert current["grant"]["reservations"][0]["state"] == "released"
    assert jobs.control_blockers(current)["retry"]
    assert not WikiWorker().drain_blockers()


async def test_new_cancel_takes_over_after_transient_verification_failure(jobs, monkeypatch):
    from server.wiki.store import WikiError

    job = jobs.maintain("busy-verify", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    assert jobs.next_queued() == job["id"]
    await jobs.cancel(job["id"], None, operation_id="first")
    await asyncio.gather(*WikiWorker.cancellations.values())
    assert not WikiWorker().drain_blockers()

    def busy(*args, **kwargs):
        raise WikiError("Wiki storage busy", 503)

    with monkeypatch.context() as patch:
        patch.setattr(WikiJobs, "_record_cancellation_phase", busy)
        with pytest.raises(WikiError, match="storage busy"):
            await jobs.verify(job["id"], None)
    assert WikiWorker().drain_blockers()
    await jobs.cancel(job["id"], None, operation_id="second")
    await asyncio.gather(*WikiWorker.cancellations.values())
    assert jobs.get(job["id"])["settlement_phase"] == "attention"
    assert not WikiWorker().drain_blockers()


async def test_cancel_receipt_replay_does_not_interrupt_another_attempt(jobs):
    job = enqueue(jobs)
    await jobs.cancel(job["id"], None, operation_id="first")
    await jobs.settle_cancelled(job["id"], None)
    jobs.retry(job["id"])
    assert jobs.next_queued() == job["id"]
    running = jobs.get(job["id"])
    job_execution.prepare(jobs, running, running["items"], "next-worker", "next-request")
    current = jobs.mark_cancelled(job["id"], operation_id="second")

    class Manager(Curator):
        async def cancel_request(self, *args):
            pytest.fail("Receipt replay cancelled the next request")

    assert await jobs.cancel(job["id"], Manager(jobs), operation_id="first") == current
    assert not WikiWorker().drain_blockers()


async def test_unretired_attention_blocks_shutdown_until_verification_releases_paths(jobs):
    from server.wiki.store import WikiError

    worker = WikiWorker()
    job = jobs.maintain("unretired", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    running = jobs.update(job["id"], status="running")
    ref = job_execution.prepare(jobs, running, running["items"], "original-worker", "pending-retirement")
    await jobs.cancel(job["id"], None)
    await asyncio.gather(*worker.cancellations.values())
    pending = jobs.get(job["id"])
    assert pending["settlement_phase"] == "attention"
    assert pending["grant"]["reservations"][0]["state"] == "reserved"
    assert worker.drain_blockers()
    with pytest.raises(WikiError, match="retirement"):
        await jobs.verify(job["id"], None)
    await jobs.settle_cancelled(job["id"], None)
    assert worker.drain_blockers()
    with pytest.raises(RuntimeError, match="teardown remains unconfirmed"):
        await worker.stop()
    assert worker.drain_blockers()
    job_execution.transition(jobs, job["id"], ref, "unknown", retired=True)
    verified = await jobs.verify(job["id"], None)
    assert verified["settlement_phase"] == "attention"
    assert verified["grant"]["reservations"][0]["state"] == "released"
    assert not worker.drain_blockers()
    await worker.stop()


@pytest.mark.parametrize("shutdown", [False, True])
async def test_original_cancellation_resumes_terminal_read_during_drain(jobs, monkeypatch, shutdown):
    from server.db.base import DatabaseBusy
    from server.wiki import jobs as module

    worker = WikiWorker()
    monkeypatch.setattr(module, "worker", worker)
    worker.RETRY_INITIAL_SECONDS = 60 if shutdown else 0.001
    job = jobs.maintain("terminal-busy", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    running = jobs.update(job["id"], status="running")
    ref = job_execution.prepare(jobs, running, running["items"], "original", "request")
    job_execution.transition(jobs, job["id"], ref, "unknown", retired=True)
    curator = Curator(jobs)
    reads, stopped = [], []
    entered = asyncio.Event()

    async def read(session_id, request_id):
        reads.append((session_id, request_id))
        if len(reads) == 1:
            entered.set()
            raise DatabaseBusy("terminal read waiting for admission")
        return None

    async def stop(session_id, request_id):
        stopped.append((session_id, request_id))

    monkeypatch.setattr(curator, "cancel_request", stop)
    monkeypatch.setattr(curator, "get_committed_terminal", read)
    cancelled = jobs.mark_cancelled(job["id"])
    owner = worker.cancel_attempt(jobs, cancelled, curator)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if shutdown:
            await worker.stop(timeout=1)
        else:
            await asyncio.wait_for(asyncio.shield(owner), 2)
        assert reads == [("original", "request")] * 2
        assert stopped == [("original", "request")]
        result = jobs.get(job["id"])
        assert result["settlement_phase"] == "attention"
        assert result["grant"]["reservations"][0]["state"] == "released"
        assert not worker.drain_blockers()
    finally:
        if not owner.done():
            owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
        if worker.cancellations:
            await jobs.verify(job["id"], curator)


async def test_skipped_reservation_release_keeps_cleanup_pending(jobs, monkeypatch):
    job = jobs.maintain("release-race", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    # release_unused returns zero when the original row changes under its lock.
    with monkeypatch.context() as patch:
        patch.setattr(WikiJobs, "release_unused", lambda owner, job_id: 0)
        await jobs.cancel(job["id"], None)
        await asyncio.gather(*WikiWorker.cancellations.values())
    pending = jobs.get(job["id"])
    assert pending["grant"]["reservations"][0]["state"] == "reserved"
    assert pending["settlement_phase"] != "confirmed"
    assert WikiWorker().drain_blockers()
    verified = await jobs.verify(job["id"], None)
    assert verified["grant"]["reservations"][0]["state"] == "released"
    assert not WikiWorker().drain_blockers()


async def test_confirmed_cancellations_release_finished_task_references(jobs):
    root = str(jobs.store.state.resolve())
    for index in range(4):
        job = jobs.maintain(f"retire-{index}", "", "Create requested knowledge", [], None, [], "human",
                            creation={"purpose": "requested_knowledge_page", "paths": [f"Library/new-{index}.md"]})
        await jobs.cancel(job["id"], None)
        await jobs.settle_cancelled(job["id"], None)
        assert jobs.get(job["id"])["settlement_phase"] == "confirmed"
    retiring = [task for key, task in WikiWorker.cancellations.items() if key[0] == root]
    await asyncio.wait_for(asyncio.gather(*(asyncio.shield(task) for task in retiring)), 3)
    await asyncio.sleep(0)
    assert not [key for key in WikiWorker.cancellations if key[0] == root]


async def test_old_completion_does_not_remove_new_verification_owner(jobs, monkeypatch):
    job = jobs.maintain("replacement-owner", "", "Create requested knowledge", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    key = (str(jobs.store.state.resolve()), job["id"], job["attempt"])
    create_task = asyncio.create_task
    finish = WikiJobs._finish_cancelled
    replacement, entered, release = [], asyncio.Event(), asyncio.Event()

    async def held_verification(owner, current, manager, **kwargs):
        if replacement:
            entered.set()
            await release.wait()
        return await finish(owner, current, manager, **kwargs)

    def register_before_observer(coro, **kwargs):
        task = create_task(coro, **kwargs)
        if (kwargs.get("name") or "").startswith("wiki-cancel-") and not replacement:
            def replace_finished(done):
                if not replacement:
                    replacement.append(WikiWorker.cancel_attempt(jobs, jobs.get(job["id"]), None, verify=True))
            task.add_done_callback(replace_finished)
        return task

    monkeypatch.setattr(WikiJobs, "_finish_cancelled", held_verification)
    monkeypatch.setattr(asyncio, "create_task", register_before_observer)
    try:
        await jobs.cancel(job["id"], None)
        await asyncio.wait_for(entered.wait(), 3)
        assert WikiWorker.cancellations[key] is replacement[0]
    finally:
        release.set()
        await asyncio.gather(*replacement, return_exceptions=True)


@pytest.mark.parametrize(("verify", "status", "failed_first"), [
    (True, 503, False), (False, 403, False), (False, 403, True),
])
async def test_stop_reports_real_cancellation_cleanup_failure(jobs, verify, status, failed_first):
    from server.wiki.store import WikiError

    worker = WikiWorker()
    job = jobs.maintain("cleanup-failure", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    cancelled = jobs.mark_cancelled(job["id"])
    entered, release = asyncio.Event(), asyncio.Event()

    async def fail(function, *args, **kwargs):
        entered.set()
        await release.wait()
        raise WikiError("Cleanup failed", status)

    cleanup = worker.cancel_attempt(jobs, cancelled, None, verify=verify, io=fail)
    key = (str(jobs.store.state), job["id"], job["attempt"])
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if failed_first:
            release.set()
            await asyncio.gather(cleanup, return_exceptions=True)
            stopping = asyncio.create_task(worker.stop())
        else:
            stopping = asyncio.create_task(worker.stop())
            await asyncio.sleep(0)
            assert worker._stopping and not stopping.done()
            release.set()
        with pytest.raises(RuntimeError, match="teardown remains unconfirmed") as raised:
            await asyncio.wait_for(stopping, 3)
        assert raised.value.__cause__ is cleanup.exception()
        if not verify:
            assert worker.cancellations[key] is cleanup and worker.drain_blockers()
            with pytest.raises(RuntimeError, match="teardown remains unconfirmed") as repeated:
                await worker.stop(timeout=0)
            assert repeated.value.__cause__ is cleanup.exception()
            assert worker.cancellations[key] is cleanup
            assert jobs.get(job["id"])["settlement_phase"] == "pending"
            with pytest.raises(RuntimeError, match="teardown remains unconfirmed"):
                await worker.start(None, paused=True)
    finally:
        release.set()
        await asyncio.gather(cleanup, return_exceptions=True)
        await jobs.settle_cancelled(job["id"], None)
        assert jobs.get(job["id"])["settlement_phase"] == "confirmed"
        assert key not in worker.cancellations
        await worker.stop()


@pytest.mark.parametrize("stop_before_callback", [False, True])
@pytest.mark.parametrize("cancelled_cleanup", [False, True])
async def test_refused_verification_preserves_original_cleanup_failure(jobs, stop_before_callback, cancelled_cleanup):
    from server.wiki.store import WikiError

    worker = WikiWorker()
    job = jobs.maintain("failed-then-refused", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    cancelled = jobs.mark_cancelled(job["id"])
    key = (str(jobs.store.state), job["id"], job["attempt"])

    async def fail(function, *args, **kwargs):
        if cancelled_cleanup:
            raise asyncio.CancelledError
        raise RuntimeError("Original cleanup failed")

    stopping = None

    async def refuse(function, *args, **kwargs):
        nonlocal stopping
        if stop_before_callback:
            # Queue shutdown just before the verification schedules its exit callback.
            stopping = asyncio.create_task(worker.stop())
        raise WikiError("Verification revoked", 403)

    original = worker.cancel_attempt(jobs, cancelled, None, io=fail)
    try:
        with pytest.raises(asyncio.CancelledError if cancelled_cleanup else RuntimeError):
            await original
        with pytest.raises(WikiError, match="Verification revoked"):
            await worker.cancel_attempt(jobs, cancelled, None, verify=True, io=refuse)
        with pytest.raises(RuntimeError, match="teardown remains unconfirmed") as raised:
            await (stopping or worker.stop())
        if cancelled_cleanup:
            assert original.cancelled()
        else:
            assert raised.value.__cause__ is original.exception()
            assert str(original.exception()) == "Original cleanup failed"
        assert worker.cancellations.get(key) is original
    finally:
        await jobs.settle_cancelled(job["id"], None)
        await worker.stop()
    assert jobs.get(job["id"])["settlement_phase"] == "confirmed"
    assert key not in worker.cancellations


@pytest.mark.parametrize("action", ["verify", "retry", "readmit"])
async def test_confirm_cleanup_after_lost_settlement_response(jobs, monkeypatch, action):
    from server.wiki.registry import registry

    worker = WikiWorker()
    creation = {"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]}
    job = jobs.maintain("lost-settlement", "", "Create", [], None, [], "human", creation=creation)
    cancelled = jobs.mark_cancelled(job["id"])
    key = (str(jobs.store.state), job["id"], job["attempt"])
    record = WikiJobs._record_cancellation_phase

    def lose_response(*args, **kwargs):
        record(*args, **kwargs)
        raise RuntimeError("Lost settlement response")

    with monkeypatch.context() as patch:
        patch.setattr(WikiJobs, "_record_cancellation_phase", lose_response)
        with pytest.raises(RuntimeError, match="Lost settlement response"):
            await worker.cancel_attempt(jobs, cancelled, None)
    assert jobs.get(job["id"])["settlement_phase"] == "confirmed"
    with pytest.raises(RuntimeError, match="teardown remains unconfirmed"):
        await worker.stop()
    if action == "verify":
        verified = await jobs.verify(job["id"], None, expected_attempt=job["attempt"])
        assert verified["settlement_phase"] == "confirmed"
    else:
        if action == "readmit":
            registry.configure(jobs.user_id, jobs.store.root, "new-curator")
            jobs = WikiJobs(jobs.user_id)
        assert jobs.control_blockers(jobs.get(job["id"]))[action] is None
        if action == "readmit":
            queued = await registry.run_sync(jobs.readmit, job["id"], [], creation, expected_attempt=job["attempt"])
        else:
            queued = await registry.run_sync(jobs.retry, job["id"], expected_attempt=job["attempt"])
        assert queued["status"] == "queued"
        assert queued["grant"]["reservations"][0]["state"] == "reserved"
        assert jobs.next_queued() == job["id"]
        assert jobs.get(job["id"])["attempt"] == job["attempt"] + 1
    await worker.stop()
    assert key not in worker.cancellations
    await worker.start(None, paused=True)
    await worker.stop()


@pytest.mark.parametrize("successor", ["queued", "claimed", "cancelled"])
async def test_late_cancel_handoff_cannot_follow_a_retry(jobs, monkeypatch, successor):
    from server.wiki import jobs as module

    job = jobs.maintain("late-handoff", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    marked, release = asyncio.Event(), asyncio.Event()
    original = module._io

    async def delayed(function, *args, **kwargs):
        result = await original(function, *args, **kwargs)
        if function == jobs._commit_cancel and not marked.is_set():
            marked.set()
            await release.wait()
        return result

    monkeypatch.setattr(module, "_io", delayed)
    first = asyncio.create_task(jobs.cancel(job["id"], None))
    try:
        await asyncio.wait_for(marked.wait(), 3)
        await jobs.cancel(job["id"], None)
        await jobs.settle_cancelled(job["id"], None)
        jobs.retry(job["id"])
        if successor == "cancelled":
            jobs.mark_cancelled(job["id"], operation_id="successor")
        elif successor == "claimed":
            assert jobs.next_queued() == job["id"]
        before = jobs.get(job["id"])
    finally:
        release.set()
        await first
    await WikiWorker().stop()
    assert jobs.get(job["id"]) == before
    if successor == "cancelled":
        assert before["grant"]["reservations"][0]["state"] == "reserved"
        await jobs.settle_cancelled(job["id"], None)
        assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "released"


@pytest.mark.parametrize("rollback", [False, True])
async def test_worker_exit_releases_only_its_committed_dispatch(jobs, monkeypatch, rollback):
    from contextlib import contextmanager

    from server.wiki import jobs as module
    from server.wiki.store import WikiError

    job = jobs.maintain("late-release", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    worker = WikiWorker()
    offload = module._io

    async def finish(jobs, claim, agent):
        jobs.update(claim.job_id, status="failed")

    write = jobs.admission_write

    @contextmanager
    def rejected_commit():
        with write() as db:
            yield db
            assert jobs.get(job["id"], db=db)["status"] == "queued"
            raise WikiError("Permission revoked before commit", 403)

    async def delayed(function, *args, **kwargs):
        if function == jobs.release_unused and rollback:
            with monkeypatch.context() as patch:
                patch.setattr(jobs, "admission_write", rejected_commit)
                with pytest.raises(WikiError, match="Permission revoked"):
                    jobs.retry(job["id"])
        elif function == jobs.release_unused:
            jobs.retry(job["id"])
            successor = jobs.mark_cancelled(job["id"], operation_id="second")
            assert successor["grant"]["reservations"][0]["state"] == "reserved"
        return await offload(function, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_process", finish)
        patch.setattr(module, "_io", delayed)
        await worker.process(jobs, job["id"])
    current = jobs.get(job["id"])
    if rollback:
        assert current["status"] == "failed"
        assert current["grant"]["reservations"][0]["state"] == "released"
        return
    assert current["settlement_phase"] == "pending"
    assert current["grant"]["reservations"][0]["state"] == "reserved"
    assert not worker.drain_blockers()
    await jobs.settle_cancelled(job["id"], None)
    assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "released"


async def test_deferred_failure_keeps_the_original_claim_after_retry(jobs, monkeypatch):
    job = jobs.maintain("late-failure", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    worker = WikiWorker()
    pending, release = asyncio.Event(), asyncio.Event()
    finish = worker._finish_failed_job

    worker.manager = Curator(jobs)

    async def fail(original, claim, agent):
        original.mark_cancelled(claim.job_id, operation_id="first")
        raise RuntimeError("Worker failed after cancellation")

    async def delayed(*args):
        pending.set()
        await release.wait()
        await finish(*args)

    monkeypatch.setattr(worker, "_process", fail)
    monkeypatch.setattr(worker, "_finish_failed_job", delayed)
    running = asyncio.create_task(worker.run(jobs.user_id))
    try:
        await asyncio.wait_for(pending.wait(), 3)
        assert jobs.get(job["id"])["settlement_phase"] == "confirmed"
        jobs.retry(job["id"])
        successor = jobs.mark_cancelled(job["id"], operation_id="second")
        assert successor["grant"]["reservations"][0]["state"] == "reserved"
    finally:
        release.set()
        await asyncio.wait_for(running, 3)
    assert jobs.get(job["id"]) == successor
    assert not worker.drain_blockers()
    await jobs.settle_cancelled(job["id"], None)
    assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "released"


async def test_retry_waits_for_owner_even_after_settlement_commit(jobs, monkeypatch):
    from server.wiki.registry import registry
    from server.wiki.store import WikiError

    worker = WikiWorker()
    job = jobs.maintain("late-response", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    cancelled = jobs.mark_cancelled(job["id"])
    entered, release = asyncio.Event(), asyncio.Event()
    finish = WikiJobs._finish_cancelled

    async def hold_after_commit(*args, **kwargs):
        cleaned = await finish(*args, **kwargs)
        entered.set()
        await release.wait()
        return cleaned

    monkeypatch.setattr(WikiJobs, "_finish_cancelled", hold_after_commit)
    cleanup = worker.cancel_attempt(jobs, cancelled, None)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        current = jobs.get(job["id"])
        assert current["settlement_phase"] == "confirmed"
        assert jobs.control_blockers(current)["retry"]
        with pytest.raises(WikiError, match="cancellation"):
            await registry.run_sync(jobs.retry, job["id"])
        assert jobs.get(job["id"]) == current
    finally:
        release.set()
        await cleanup
    assert jobs.retry(job["id"])["status"] == "queued"
    await worker.stop()


async def test_accepted_cancel_outlives_overlapping_verification_refusal(jobs, monkeypatch):
    from server.wiki.store import WikiError

    job = jobs.maintain("overlapping-verification", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    job = jobs.mark_cancelled(job["id"])
    entered, release = asyncio.Event(), asyncio.Event()
    releases = []
    release_unused = WikiJobs.release_unused

    def counted(owner, job_id):
        releases.append(job_id)
        return release_unused(owner, job_id)

    async def refuse(function, *args, **kwargs):
        entered.set()
        await release.wait()
        raise WikiError("Verification revoked", 403)

    monkeypatch.setattr(WikiJobs, "release_unused", counted)
    verification = WikiWorker.cancel_attempt(jobs, job, None, verify=True, io=refuse)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        accepted = await jobs.cancel(job["id"], None, operation_id="new-owner")
        assert accepted["settlement_phase"] == "pending" and not releases
        key = (str(jobs.store.state), job["id"], job["attempt"])
        cleanup = WikiWorker.cancellations[key]
    finally:
        release.set()
        await asyncio.gather(verification, return_exceptions=True)
    assert verification.exception().status == 403
    assert await asyncio.wait_for(asyncio.shield(cleanup), 3)
    assert releases == [job["id"]] and key not in WikiWorker.cancellations
    assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "released"


async def test_confirmation_waits_for_original_unused_path_release(jobs, monkeypatch):
    job = jobs.maintain("cancel-before-creation", "", "Create requested knowledge", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    releasing, release, released = threading.Event(), threading.Event(), threading.Event()
    release_unused = WikiJobs.release_unused
    calls = []

    def blocked(owner, job_id):
        calls.append(job_id)
        releasing.set()
        try:
            assert release.wait(5)
            return release_unused(owner, job_id)
        finally:
            released.set()

    monkeypatch.setattr(WikiJobs, "release_unused", blocked)
    verification = None
    try:
        returned = await jobs.cancel(job["id"], None)
        assert await asyncio.to_thread(releasing.wait, 3)
        assert returned["status"] == "cancelled" and returned["settlement_phase"] == "pending"
        assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "reserved"
        verification = asyncio.create_task(jobs.settle_cancelled(job["id"], None))
        await asyncio.wait({verification}, timeout=0.05)
        assert not verification.done(), "Verification must join the original cancellation's cleanup"
        release.set()
        await asyncio.wait_for(verification, 3)
        current = jobs.get(job["id"])
        assert current["settlement_phase"] == "confirmed"
        assert current["grant"]["reservations"][0]["state"] == "released"
        assert calls == [job["id"]]
    finally:
        release.set()
        if verification is not None:
            await asyncio.gather(verification, return_exceptions=True)
        assert await asyncio.to_thread(released.wait, 3)
        await jobs.settle_cancelled(job["id"], None)


async def test_cancel_waiter_timeout_and_repeat_join_one_original_retirement(jobs):
    entered, stop_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Blocked(Curator):
        stops = 0

        async def _events(self, *args, **kwargs):
            entered.set()
            await release.wait()
            yield {"type": "result", "content": "Stopped", "is_error": True}

        async def cancel_request(self, *args):
            self.stops += 1
            stop_entered.set()
            await release.wait()
            return True

    job = jobs.update(enqueue(jobs)["id"], status="running")
    manager = Blocked(jobs)
    worker = WikiWorker()
    worker.manager = manager
    running = asyncio.create_task(worker.process(jobs, job["id"]))
    first = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        first = asyncio.create_task(jobs.cancel(job["id"], manager))
        await asyncio.wait_for(stop_entered.wait(), 5)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        repeated = await asyncio.wait_for(jobs.cancel(job["id"], manager), 1)
        assert repeated["settlement_phase"] == "pending"
        assert manager.stops == 1
        release.set()
        await running
        await jobs.settle_cancelled(job["id"], manager)
        assert jobs.get(job["id"])["settlement_phase"] == "confirmed"
        version = jobs.get(job["id"])["state_version"]
        await jobs.cancel(job["id"], manager)
        assert jobs.get(job["id"])["state_version"] == version
        assert manager.stops == 1
    finally:
        release.set()
        if first is not None:
            await asyncio.gather(first, return_exceptions=True)
        await asyncio.gather(running, return_exceptions=True)


async def test_cancel_during_ingest_joins_original_file_thread_before_settlement(jobs, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    ingest = WikiJobs.ingest

    def blocked(owner, job_id):
        result = ingest(owner, job_id)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(WikiJobs, "ingest", blocked)
    job = jobs.maintain("ingest-thread", "# Material\nRetain the original.\n", "Review", [], None, [], "human")
    jobs.next_queued()
    manager = Curator(jobs)
    worker = WikiWorker()
    worker.manager = manager
    running = asyncio.create_task(worker.process(jobs, job["id"]))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(jobs.cancel(job["id"], manager), 0.01)
        current = await jobs.cancel(job["id"], manager)
        assert current["settlement_phase"] == "pending"
        assert not running.done()
        assert manager.turns == 0
        release.set()
        await running
        settled = jobs.get(job["id"])
        assert settled["settlement_phase"] == "confirmed"
        assert settled["receipts"][0]["operation"] == "ingest"
        assert settled["items"][0]["worker_request"]["disposition"] == "not_admitted"
        assert manager.turns == manager.sessions == 0
    finally:
        release.set()
        await asyncio.gather(running, return_exceptions=True)


async def test_failed_bg_cleanup_still_cancels_and_joins_every_original_resource(jobs, monkeypatch):
    from server.bg_tasks import bg_task_manager
    from server.wiki.history import WikiHistory

    # This installation deliberately retains the failed owner through shutdown.
    monkeypatch.setattr(WikiWorker, "cancellations", {})

    for path in ("Library/first.md", "Library/second.md"):
        WikiHistory(jobs.store).write(path, b"# Input\nRetain the condition.\n", None, "human", "create")
    job = jobs.maintain("cleanup-failure", "", "Review both", ["Library/first.md", "Library/second.md"], None, [], "human")
    job = jobs.update(job["id"], status="running")
    first = job_execution.prepare(jobs, job, job["items"][:1], "first-session", "first-request")
    # Another admission requires a known original outcome. Cancellation still
    # has to drain both scopes, including cleanup left by the settled request.
    job_execution.transition(jobs, job["id"], first, "settled",
                             terminal={"request_id": "first-request", "status": "success"})
    job = jobs.get(job["id"])
    job_execution.prepare(jobs, job, job["items"][1:], "second-session", "second-request")
    entered, release = asyncio.Event(), asyncio.Event()
    stopped, backend = set(), []

    async def bg_cleanup(work_id):
        if work_id == first["work_id"]:
            raise RuntimeError("Original BG cleanup failed")

    class Captured(Curator):
        async def cancel_request(self, session_id, request_id):
            stopped.add((session_id, request_id))

        async def finish_work_cancellation(self, affected):
            entered.set()
            await release.wait()
            backend.append(affected)

    monkeypatch.setattr(bg_task_manager, "cancel_work", bg_cleanup)
    manager = Captured(jobs)
    cancelling = asyncio.create_task(jobs.cancel(job["id"], manager))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert (await cancelling)["settlement_phase"] == "pending"
        release.set()
        with pytest.raises(RuntimeError, match="Original BG cleanup failed"):
            await jobs.cancel(job["id"], manager)
        assert stopped == {("first-session", "first-request"), ("second-session", "second-request")}
        assert len(backend) == 2
        assert jobs.get(job["id"])["settlement_phase"] != "confirmed"
        worker = WikiWorker()
        key = (str(jobs.store.state), job["id"], job["attempt"])
        failed = worker.cancellations[key]
        with pytest.raises(RuntimeError, match="teardown remains unconfirmed") as raised:
            await worker.stop()
        assert raised.value.__cause__ is failed.exception()
        assert worker.cancellations[key] is failed
    finally:
        release.set()
        await asyncio.gather(cancelling, return_exceptions=True)


@pytest.mark.parametrize("committed", [False, True])
async def test_failed_session_owner_needs_original_terminal_before_release(jobs, committed):
    from server.sessions.runtime_types import SessionOwnerUnavailable

    class FailedOwner(Curator):
        def session_owner_failed(self, session_id):
            return session_id == "original"

        async def cancel_request(self, session_id, request_id):
            raise SessionOwnerUnavailable("original owner failed")

    manager = FailedOwner(jobs)
    job = jobs.maintain("failed-session", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    running = jobs.update(job["id"], status="running")
    ref = job_execution.prepare(jobs, running, running["items"], "original", "request")
    job_execution.transition(jobs, job["id"], ref, "unknown", retired=True)
    if committed:
        manager.terminals["original", "request"] = {"request_id": "request", "status": "interrupted"}
    cancelled = jobs.mark_cancelled(job["id"])
    key = WikiWorker.cancellation_key(jobs, cancelled)
    cleanup = WikiWorker.cancel_attempt(jobs, cancelled, manager)
    if committed:
        assert await cleanup
    else:
        with pytest.raises(SessionOwnerUnavailable, match="original owner failed"):
            await cleanup
        assert WikiWorker.cancellations[key] is cleanup
        assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "reserved"
        await jobs.verify(job["id"], manager)
    assert key not in WikiWorker.cancellations
    assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "released"
