"""Admission intent, exact original completion and cancellation crash windows."""

import asyncio
import sqlite3
from contextlib import closing

import pytest

from server.database import Database
from server.mcp_identity import work_is_open
from server.models import TurnOutcome
from server.wiki import job_execution
from server.wiki.jobs import JobOwner, WikiWorker
from server.wiki.store import WikiError
from server.wiki.tasks import tasks
from tests import wiki_api as wiki_api
from tests.test_wiki_job_events import enqueue
from tests.wiki_job_runtime import Curator, process
from tests.wiki_job_runtime import client as client
from tests.wiki_job_runtime import jobs as jobs


async def test_reading_summary_keeps_one_snapshot_while_the_run_is_replaced():
    import threading
    from types import SimpleNamespace

    from server.wiki.tasks import WikiTasks

    grants = WikiTasks()
    session = SimpleNamespace(id="session", user_id="owner", agent_id="agent")
    token = grants.open(session, "read")
    task = grants.active[token]
    note = dict(id="doc", path="note.md", revision="r", text_revision="t", start=0, end=1,
                characters=2, quality="ok")
    grants.record_read(task, note)
    grants.record_raw_read(task, note, 0, 1, 2)
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def lookup(*_, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        return note

    pending = asyncio.create_task(asyncio.to_thread(grants.reading_summary, task, SimpleNamespace(read=lookup)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        grants.close(token)
        replacement = grants.open(session, "maintain")
        grants.record_read(task, note | {"start": 1, "end": 2})
        grants.record_raw_read(task, note, 1, 2, 2)
    finally:
        release.set()
    summary, = (await pending)["documents"]
    assert not summary["full_text_delivered"] and not summary["full_raw_delivered"]
    assert grants.reading_summary(grants.active[replacement], None)["documents"] == []
    assert grants.resolve(SimpleNamespace(wiki_task_id=token)) is None


@pytest.fixture
async def disk_manager(jobs, tmp_path):
    path = tmp_path / "execution-main.db"
    # Recovery reopens the original account and curator together with its rows.
    with closing(sqlite3.connect(path, check_same_thread=False)) as target:
        await wiki_api.session_manager.db.conn.backup(target)
    database = Database(str(path))
    await database.initialize()
    agent_id = jobs.registration["curator_agent_id"]
    assert (await database.get_agent(agent_id))["user_id"] == jobs.user_id
    await database.save_session("original-worker", "Original worker", str(tmp_path), "time", agent_id=agent_id, origin="wiki", user_id=jobs.user_id)

    class RecoveryOnly(Curator):
        async def start_message(self, *args, **kwargs):
            raise AssertionError("Original execution recovery must not admit a model")

        async def create_session(self, *args, **kwargs):
            raise AssertionError("Original execution recovery must not create another worker")

    manager = RecoveryOnly(jobs)
    manager.db = database
    try:
        yield manager
    finally:
        await manager.db.close()


def prepare(jobs, job):
    running = jobs.update(job["id"], status="running")
    reference = job_execution.prepare(jobs, running, running["items"], "original-worker", "original-request")
    return jobs.get(job["id"]), reference


async def pause_human_before_claim(manager, session_id, prompt, request_id):
    """Keep a real accepted correction unstarted through the public Stop path."""
    paused = asyncio.Event()

    async def stop_original_claim(event):
        if (event.get("session_id") == session_id and event.get("request_id") == request_id
                and event.get("type") == "dequeued" and not paused.is_set()):
            await manager.interrupt(session_id)
            paused.set()

    manager.on_broadcast(request_id, stop_original_claim)
    try:
        receipt = await manager.start_message(session_id, prompt, request_id=request_id)
        assert receipt.accepted
        await asyncio.wait_for(paused.wait(), 5)
        await manager.await_session_execution(session_id, timeout=5)
        return receipt
    finally:
        manager.remove_broadcast(request_id)


async def record_terminal(database, request_id="original-request", *, content_id=None):
    outcome = TurnOutcome(request_id=content_id or request_id, status="success").model_dump()
    await database.record_terminal(session_id="original-worker", request_id=request_id, seq=0,
                                   role="assistant", type="result", content=outcome, created_at="time")


async def test_exact_request_is_committed_before_model_admission_and_matches_assignment(jobs):
    job = enqueue(jobs)
    seen = []

    class Observed(Curator):
        async def start_message(self, session_id, prompt, **kwargs):
            current = self.jobs.get(job["id"])
            reference = current["items"][0]["worker_request"]
            assert reference["phase"] == "prepared"
            assert reference["attempt"] == current["attempt"]
            assert reference["session_id"] == current["session_id"] == session_id
            assert reference["request_id"] == kwargs["request_id"]
            assert reference["work_id"] == kwargs["work_id"]
            assert work_is_open(reference["work_id"])
            assignment = tasks.assignments[session_id]
            assert assignment["assigned_request_id"] == reference["request_id"]
            assert assignment["assigned_attempt"] == reference["attempt"]
            seen.append(dict(reference))
            return await super().start_message(session_id, prompt, **kwargs)

    manager = Observed(jobs)
    finished = await process(jobs, job, manager)
    assert finished["status"] == "completed" and manager.turns == 1
    reference = finished["items"][0]["worker_request"]
    assert reference["request_id"] == seen[0]["request_id"]
    assert reference["phase"] == "settled" and reference["recording_state"] == "committed"
    assert not work_is_open(reference["work_id"])


@pytest.mark.parametrize("stage", ["settled", "retired", "archive", "terminal", "after_archive", "after_progress"])
async def test_busy_after_publication_never_repeats_curator_or_effect(jobs, monkeypatch, stage):
    from server.wiki.jobs import WikiJobs
    from server.wiki.store import WikiDatabaseBusy

    job = enqueue(jobs)
    curator = Curator(jobs)
    worker = WikiWorker()
    worker.manager = curator
    worker.RETRY_INITIAL_SECONDS = 0.001
    transition, update = job_execution.transition, WikiJobs.update
    faults = []

    def contend(at):
        if stage == at and len(faults) < 2:
            faults.append(at)
            raise WikiDatabaseBusy("busy after publication", 503)

    def record(current, job_id, ref, phase, **kwargs):
        contend("retired" if kwargs.get("retired") else phase)
        return transition(current, job_id, ref, phase, **kwargs)

    def terminal(self, job_id, **fields):
        if fields.get("status") == "completed":
            contend("terminal")
        return update(self, job_id, **fields)

    get, save = WikiJobs.get, job_execution.save_progress
    boundary = None

    def read(self, job_id, *, db=None):
        if db is None:
            contend(boundary)
        return get(self, job_id, db=db)

    def progress(*args, **kwargs):
        nonlocal boundary
        result = save(*args, **kwargs)
        if kwargs.get("release"):
            boundary = "after_progress"
        return result

    async def archive(*args, **kwargs):
        nonlocal boundary
        contend("archive")
        boundary = "after_archive"

    monkeypatch.setattr(WikiJobs, "get", read)
    monkeypatch.setattr(job_execution, "save_progress", progress)

    monkeypatch.setattr(job_execution, "transition", record)
    monkeypatch.setattr(WikiJobs, "update", terminal)
    monkeypatch.setattr(curator, "archive_session", archive)
    await asyncio.wait_for(worker.run(jobs.user_id), 5)
    result = jobs.get(job["id"])
    assert result["status"] == "completed", result["error"]
    assert faults == [stage, stage]
    assert curator.sessions == curator.turns == 1
    assert len(result["receipts"]) == 1
    ref = result["items"][0]["worker_request"]
    assert ref["retired"] and ref["phase"] == "settled"


@pytest.mark.parametrize("stage", ["prepare", "index"])
async def test_worker_retries_refused_wiki_writer_with_original_request(jobs, monkeypatch, stage):
    from contextlib import contextmanager

    from server.wiki.jobs import WikiJobs
    from server.wiki.store import WikiDatabaseBusy

    job = enqueue(jobs)
    curator = Curator(jobs)
    worker = WikiWorker()
    worker.manager = curator
    worker.RETRY_INITIAL_SECONDS = 0.001
    connect, prepare_request, write = sqlite3.connect, job_execution.prepare, WikiJobs.admission_write
    attempts = []

    def immediate(*args, **kwargs):
        return connect(*args, **(kwargs | {"timeout": 0}))

    @contextmanager
    def contend(identity):
        with closing(connect(jobs.store.db_path)) as peer:
            if len(attempts) < 2:
                peer.execute("BEGIN IMMEDIATE")
            try:
                yield
            except WikiDatabaseBusy:
                attempts.append(identity)
                raise

    def prepare_same(current, running, batch, session_id, request_id):
        with contend((session_id, request_id)):
            return prepare_request(current, running, batch, session_id, request_id)

    @contextmanager
    def index_write(current):
        item = current.get(job["id"])["items"][0]
        ref = item.get("worker_request", {})
        if ref.get("retired"):
            with contend((ref["session_id"], ref["request_id"])), write(current) as db:
                yield db
        else:
            with write(current) as db:
                yield db

    monkeypatch.setattr(sqlite3, "connect", immediate)
    if stage == "prepare":
        monkeypatch.setattr(job_execution, "prepare", prepare_same)
    else:
        monkeypatch.setattr(WikiJobs, "admission_write", index_write)
    await asyncio.wait_for(worker.run(jobs.user_id), 5)
    result = jobs.get(job["id"])
    assert result["status"] == "completed", result["error"]
    ref = result["items"][0]["worker_request"]
    assert attempts == [(ref["session_id"], ref["request_id"])] * 2
    assert curator.sessions == curator.turns == len(result["receipts"]) == 1
    assert result["items"][0]["index_complete"]


async def test_prepared_commit_without_terminal_never_readmits_or_resets_budget(jobs, disk_manager):
    job, reference = prepare(jobs, enqueue(jobs))
    before = jobs.store.path(job["items"][0]["path"]).read_bytes()
    jobs.recover_jobs(previous_writers_retired=True)
    assert jobs.next_queued() == job["id"]
    worker = WikiWorker()
    worker.manager = disk_manager
    await worker.process(jobs, job["id"])
    attention = jobs.get(job["id"])
    item = attention["items"][0]
    assert attention["attempt"] == reference["attempt"]
    assert attention["status"] == "completed_with_attention"
    assert item["worker_request"]["request_id"] == reference["request_id"]
    assert item.get("retry_count", 0) == 0
    assert disk_manager.turns == disk_manager.sessions == 0
    assert jobs.store.path(item["path"]).read_bytes() == before
    assert item["status"] == "unknown"
    with pytest.raises(WikiError, match="unknown"):
        jobs.retry(job["id"])
    verified = await jobs.verify(job["id"], disk_manager)
    assert verified["items"][0]["status"] == "unknown" and verified["attempt"] == attention["attempt"]


async def test_archived_curator_pauses_claims_until_restored(jobs, disk_manager):
    agent = jobs.registration["curator_agent_id"]
    await disk_manager.db.archive_agent(agent)
    job = jobs.enqueue("waiting", {"kind": "curation", "scope": "empty"}, [])
    worker = WikiWorker()
    worker.manager = disk_manager
    await worker.run(jobs.user_id)
    assert jobs.get(job["id"])["status"] == "queued"
    await disk_manager.db.unarchive_agent(agent)
    await worker.run(jobs.user_id)
    assert jobs.get(job["id"])["status"] == "completed"


@pytest.mark.parametrize("stage", ["normal", "read", "archive", "cancel"])
async def test_committed_original_terminal_and_publication_resume_without_new_request(jobs, disk_manager, monkeypatch, stage):
    from types import SimpleNamespace

    from server.db.base import DatabaseBusy
    job, reference = prepare(jobs, enqueue(jobs))
    tasks.assign(reference["session_id"], job["id"], job["items"], registration=jobs.registration,
                 request_id=reference["request_id"], attempt=reference["attempt"])
    try:
        async for _ in Curator(jobs)._events(reference["session_id"], "Publish original output", request_id=reference["request_id"]):
            pass
    finally:
        tasks.unassign(reference["session_id"])
    raw = jobs.store.path(job["items"][0]["path"]).read_bytes()
    await record_terminal(disk_manager.db)
    path = disk_manager.db._db_path
    await disk_manager.db.close()
    disk_manager.db = Database(path)
    await disk_manager.db.initialize()
    assert (await disk_manager.db.get_user(jobs.user_id))["id"] == jobs.user_id
    assert await disk_manager.db.get_session_owner("original-worker") == jobs.user_id
    jobs.recover_jobs(previous_writers_retired=True)
    assert jobs.next_queued() == job["id"]
    worker = WikiWorker()
    worker.manager = disk_manager
    worker.RETRY_INITIAL_SECONDS = 0.001
    session = SimpleNamespace(id=reference["session_id"])
    read = disk_manager.db.get_committed_terminal
    faults, archived = [], []

    def contend(at):
        if stage == at and len(faults) < 2:
            faults.append(at)
            raise DatabaseBusy("busy during verification")

    async def terminal(*args):
        contend("read")
        return await read(*args)

    async def archive(session_id, *, only_request_id, authorize=None, **kwargs):
        contend("archive")
        if stage == "cancel":
            jobs.mark_cancelled(job["id"])
        if authorize:
            (await authorize())()
        archived.append((session_id, only_request_id))

    monkeypatch.setattr(disk_manager, "get_session", lambda sid: session)
    monkeypatch.setattr(disk_manager.db, "get_committed_terminal", terminal)
    monkeypatch.setattr(disk_manager, "archive_session", archive)
    await worker.process(jobs, job["id"])
    done = jobs.get(job["id"])
    if stage == "cancel":
        assert done["status"] == "cancelled" and not archived
        return
    assert archived == [(session.id, reference["request_id"])]
    if stage != "normal":
        assert faults == [stage, stage]
    assert done["status"] == "completed" and done["attempt"] == reference["attempt"]
    assert done["items"][0]["worker_request"]["phase"] == "settled"
    assert done["items"][0]["index_complete"] is True
    assert done["items"][0].get("retry_count", 0) == 0
    assert jobs.store.path(job["items"][0]["path"]).read_bytes() == raw
    assert disk_manager.turns == disk_manager.sessions == 0


async def test_startup_recovers_original_batch_before_refusing_conflicting_later_aliases(jobs, disk_manager):
    from server.wiki.history import WikiHistory

    paths = [f"Library/note-{number}.md" for number in range(5)]
    for path in paths:
        WikiHistory(jobs.store).write(path, b"# Note\nOriginal words.\n", None, "human", "create")
    job = jobs.maintain("mixed-original", "", "Review originals", paths[:4], None, [], "human")
    duplicate = job["items"][-1] | {"quality": "error"}
    running = jobs.update(job["id"], status="running", items=[*job["items"], duplicate])
    original_batch = running["items"][:3]
    reference = job_execution.prepare(jobs, running, original_batch, "original-worker", "original-request")
    tasks.assign(reference["session_id"], job["id"], original_batch, registration=jobs.registration,
                 request_id=reference["request_id"], attempt=reference["attempt"])
    try:
        async for _ in Curator(jobs)._events(reference["session_id"], "Publish the first batch", request_id=reference["request_id"]):
            pass
    finally:
        tasks.unassign(reference["session_id"])
    await record_terminal(disk_manager.db)
    jobs.recover_jobs(previous_writers_retired=True)
    recovered = jobs.get(job["id"])
    assert [item["status"] for item in recovered["items"]] == ["verifying", "verifying", "verifying", "unknown", "unknown"]
    assert len(recovered["receipts"]) == 3
    following = jobs.maintain("after-recovery", "", "Review the next note", paths[4:], None, [], "human")

    class ResumingCurator(Curator):
        async def get_committed_terminal(self, session_id, request_id):
            if session_id == reference["session_id"]:
                return await disk_manager.db.get_committed_terminal(session_id, request_id)
            return await super().get_committed_terminal(session_id, request_id)

    curator = ResumingCurator(jobs)
    worker = WikiWorker()
    worker.manager = curator
    await worker.run(jobs.user_id)

    result = jobs.get(job["id"])
    assert result["status"] == "failed"
    assert [item["status"] for item in result["items"][:3]] == ["done"] * 3
    assert all(item["index_complete"] and item["worker_request"]["phase"] == "settled" for item in result["items"][:3])
    assert result["items"][3:] == recovered["items"][3:]
    assert result["receipts"] == recovered["receipts"]
    assert "Duplicate maintenance items disagree" in result["error"]
    assert jobs.get(following["id"])["status"] == "completed"
    assert curator.turns == curator.sessions == 1


async def test_mismatched_original_terminal_is_not_proof(jobs, disk_manager):
    job, reference = prepare(jobs, enqueue(jobs))
    await record_terminal(disk_manager.db, content_id="another-request")
    await jobs.cancel(job["id"], disk_manager)
    await jobs.settle_cancelled(job["id"], disk_manager)
    assert jobs.get(job["id"])["settlement_phase"] == "attention"
    with pytest.raises(WikiError, match="Confirm the original cancellation"):
        jobs.retry(job["id"])
    with pytest.raises(WikiError, match="Confirm the original cancellation"):
        jobs.readmit(job["id"], [])
    assert jobs.get(job["id"])["items"][0]["worker_request"] == reference
    job_execution.transition(jobs, job["id"], reference, "unknown", retired=True)
    await jobs.settle_cancelled(job["id"], disk_manager)
    assert jobs.get(job["id"])["settlement_phase"] == "attention"
    assert WikiWorker.cancellation_key(jobs, job) not in WikiWorker.cancellations


async def test_accepted_original_is_not_settled_while_writer_is_owned(jobs, disk_manager):
    job, reference = prepare(jobs, enqueue(jobs))
    job_execution.transition(jobs, job["id"], reference, "accepted", disposition="accepted")
    await record_terminal(disk_manager.db)
    key = (str(jobs.store.state.resolve()), job["id"])
    owner = JobOwner(entered_attempt=job["attempt"])
    WikiWorker.executing[key] = owner
    try:
        await jobs.cancel(job["id"], disk_manager)
        assert jobs.get(job["id"])["settlement_phase"] == "pending"
    finally:
        assert WikiWorker.executing.pop(key) is owner
        job_execution.transition(jobs, job["id"], reference, reference["phase"], retired=True)
        owner.retired.set()
    await jobs.settle_cancelled(job["id"], disk_manager)
    assert jobs.get(job["id"])["settlement_phase"] == "confirmed"


async def test_cancel_before_admission_closes_exact_work_and_rejection_keeps_original_id(jobs, tmp_path):
    job = enqueue(jobs)
    manager = wiki_api.session_manager
    session = await manager.create_session(jobs.registration["curator_agent_id"], "Pending admission", str(tmp_path))
    running = jobs.update(job["id"], status="running")
    reference = job_execution.prepare(jobs, running, running["items"], session.id, "unadmitted-original")
    jobs.mark_cancelled(job["id"])
    assert not work_is_open(reference["work_id"])
    receipt = await manager.start_message(session.id, "Must not run", request_id=reference["request_id"],
                                          source="wiki", work_id=reference["work_id"])
    assert not receipt.accepted and receipt.request_id == reference["request_id"]
    completion = await receipt.wait()
    job_execution.require_completion(reference, completion)
    job_execution.transition(jobs, job["id"], reference, "rejected", disposition=receipt.disposition)
    await jobs.settle_cancelled(job["id"], manager)
    assert jobs.get(job["id"])["settlement_phase"] == "confirmed"
    assert manager.dispatch_snapshot(session.id)["items"] == []
    assert await manager.db.load_messages(session.id) == []


async def test_late_old_attempt_cannot_overwrite_a_new_claim(jobs):
    job, reference = prepare(jobs, enqueue(jobs))
    job_execution.transition(jobs, job["id"], reference, "settled", recording_state="committed", retired=True)
    jobs.update(job["id"], status="failed", session_id=None)
    jobs.retry(job["id"])
    assert jobs.next_queued() == job["id"]
    before = jobs.get(job["id"])
    assert before["attempt"] == reference["attempt"] + 1
    with pytest.raises(WikiError, match="superseded"):
        job_execution.transition(jobs, job["id"], reference, "settled", recording_state="committed")
    assert jobs.get(job["id"])["state_version"] == before["state_version"]


async def test_cancelled_attempt_rejects_prepare_without_saving_new_identity(jobs):
    job = jobs.update(enqueue(jobs)["id"], status="running")
    jobs.mark_cancelled(job["id"])
    with pytest.raises(WikiError, match="attempt changed"):
        job_execution.prepare(jobs, job, job["items"], "never-admitted", "never-prepared")
    current = jobs.get(job["id"])
    assert current["session_id"] is None
    assert "worker_request" not in current["items"][0]


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("target", ["previous", "current", None, "lookup-error"])
async def test_archive_checks_original_before_revoked_permission(jobs, monkeypatch, failed, target):
    from tests.session_runtime import fail_destination_owner

    manager = wiki_api.session_manager
    session = await manager.create_session(jobs.registration["curator_agent_id"], "Correction", origin="wiki")
    await pause_human_before_claim(manager, session.id, "Keep this instruction", "current")
    if failed:
        owner = await fail_destination_owner(manager, session, monkeypatch)
        await owner.state_cleanup

    def revoked():
        raise PermissionError("close revoked")

    acquired = False

    async def authorize():
        nonlocal acquired
        if target == "lookup-error":
            raise PermissionError("lookup failed")
        if acquired:
            raise PermissionError("unexpected write authorization")
        acquired = True
        return revoked

    operation = manager.archive_session(session.id, replace=False, only_request_id=target, authorize=authorize)
    if target == "previous":
        assert await operation is None
    else:
        with pytest.raises(PermissionError, match="lookup failed" if target == "lookup-error" else "close revoked"):
            await operation
    assert manager.get_session(session.id) is session
    assert not (await manager.db.get_session_binding(session.id))["archived"]
    assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == ["current"]


async def test_human_correction_does_not_inherit_assignment_and_blocks_automatic_archive(jobs, tmp_path):
    manager = wiki_api.session_manager
    session = await manager.create_session(jobs.registration["curator_agent_id"], "Human correction", str(tmp_path))
    tasks.assign(session.id, "old-job", [], registration=jobs.registration, request_id="wiki-original", attempt=1)
    token = tasks.open(session, "auto", request_id="human-correction")
    archive = None
    try:
        assert tasks.active[token].job_id is None
        assert tasks.mode_for(session, None, request_id="human-correction") == "auto"
        correction = await pause_human_before_claim(manager, session.id, "Keep this new condition", "human-correction")
        archive = asyncio.create_task(manager.archive_session(session.id, replace=False, only_request_id="wiki-original"))
        await archive
        assert manager.get_session(session.id) is session
        assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == [correction.request_id]
        assert not session._admission_closed
    finally:
        tasks.close(token)
        tasks.unassign(session.id)
        await manager.cancel_request(session.id, "human-correction")
        if archive is not None:
            await asyncio.gather(archive, return_exceptions=True)


@pytest.fixture
async def restart_manager(jobs, tmp_path):
    from server.session_manager import SessionManager

    path = tmp_path / "worker-restart.db"
    with closing(sqlite3.connect(path, check_same_thread=False)) as target:
        await wiki_api.session_manager.db.conn.backup(target)
    current = None

    async def close():
        if current is not None:
            await current.drain_turns()
            await current.stop_all_held_processes()
            await current.close_session_owners()
            await current.db.close()

    async def start():
        nonlocal current
        await close()
        database = Database(str(path))
        await database.initialize()
        current = SessionManager()
        await current.initialize(database, previous_writers_retired=True)
        return current

    try:
        yield start
    finally:
        await close()


@pytest.mark.parametrize("restart", [False, True])
async def test_worker_resumes_failed_session_archive_after_busy(jobs, monkeypatch, restart, restart_manager):
    from server.wiki.jobs import WikiJobs
    from server.wiki.registry import registry
    from server.wiki.store import WikiDatabaseBusy

    manager = await restart_manager()
    job = jobs.maintain("original", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    following = jobs.enqueue("next", {"kind": "curation", "scope": "empty"}, [])
    worker = WikiWorker()
    worker.manager = manager
    worker.RETRY_INITIAL_SECONDS = 0.001
    starts, retirements, archives = [], [], []
    retirement_faults = []
    blocked = asyncio.Event()
    retire, archive = manager._await_backend_retirement, manager.archive_session

    async def fail(session_id, prompt, **kwargs):
        starts.append((session_id, kwargs["request_id"]))
        raise RuntimeError("controlled admission failure")

    async def retire_session(session, *, timeout=None):
        if timeout is not None:
            return await retire(session, timeout=timeout)
        if len(retirement_faults) < 2:
            retirement_faults.append((jobs.get(job["id"])["status"], jobs.get(following["id"])["status"]))
            raise WikiDatabaseBusy("busy before retirement", 503)
        await retire(session)
        retirements.append(session.id)

    async def archive_session(session_id, **kwargs):
        # The session manager joins its own resources inside archive().
        # The worker's earlier retirement must not repeat between attempts.
        retirement_count = len(retirements)
        archives.append((session_id, kwargs["only_request_id"], jobs.get(following["id"])["status"], retirement_count))
        if len(archives) <= 2:
            if len(archives) == 2:
                blocked.set()
            raise WikiDatabaseBusy("busy before archive", 503)
        return await archive(session_id, **kwargs)

    monkeypatch.setattr(manager, "start_message", fail)
    monkeypatch.setattr(manager, "_await_backend_retirement", retire_session)
    monkeypatch.setattr(manager, "archive_session", archive_session)
    if restart:
        worker.tasks[jobs.user_id] = asyncio.create_task(worker.run(jobs.user_id))
        try:
            await asyncio.wait_for(blocked.wait(), 5)
        finally:
            await worker.stop()
        assert jobs.get(following["id"])["status"] == "queued"
        assert not (await manager.db.get_session_binding(starts[0][0]))["archived"]
        assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "reserved"
        await registry.stop()
        manager = await restart_manager()
        assert manager.get_session(starts[0][0]) is not None
        archive = manager.archive_session
        monkeypatch.setattr(manager, "archive_session", archive_session)
        monkeypatch.setattr(manager, "start_message", fail)
        registry.bind_health(manager.db.health)
        await registry.start(paused=True, previous_writers_retired=True)
        jobs = WikiJobs(jobs.user_id)
        worker = WikiWorker()
        await worker.start(manager, paused=True)
    await asyncio.wait_for(worker.run(jobs.user_id), 5)
    assert len(starts) == 1
    session_id, request_id = starts[0]
    assert jobs.get(job["id"])["status"] == "failed"
    assert jobs.get(job["id"])["grant"]["reservations"][0]["state"] == "released"
    assert jobs.get(following["id"])["status"] == "completed"
    assert (await manager.db.get_session_binding(session_id))["archived"]
    assert retirement_faults == [("failed", "queued")] * 2
    assert not jobs.pending_archives()
    assert archives[:2] == [(session_id, request_id, "queued", 1)] * 2
    assert [entry[:3] for entry in archives] == [(session_id, request_id, "queued")] * 3
    if not restart:
        assert archives[-1][-1] == 1
    await worker.stop()


@pytest.mark.parametrize("change", ["redispatch", "rollback", "cancel", "cancel_before_admission"])
async def test_archive_obeys_committed_dispatch_and_cancellation(jobs, monkeypatch, change):
    from contextlib import contextmanager

    manager = wiki_api.session_manager
    session = await manager.create_session(jobs.registration["curator_agent_id"], "Original", origin="wiki")
    job = jobs.maintain("requeue", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    claim = jobs.claim_next()
    running = jobs.get(job["id"])
    ref = job_execution.prepare(jobs, running, running["items"], session.id, "original")
    job_execution.transition(jobs, job["id"], ref, "rejected", disposition="closed", retired=True)
    update = manager.db.update_session_field
    write, archive = jobs.admission_write, manager.archive_session
    successors = []

    @contextmanager
    def rollback():
        with write() as db:
            yield db
            raise WikiError("dispatch revoked", 403)

    async def cancel_before_admission(session_id, **kwargs):
        await jobs.cancel(job["id"], manager)
        return await archive(session_id, **kwargs)

    async def redispatch(session_id, **kwargs):
        if session_id == session.id and kwargs.get("archived") and not successors:
            if change == "rollback":
                with monkeypatch.context() as patch, pytest.raises(WikiError, match="dispatch revoked"):
                    patch.setattr(jobs, "admission_write", rollback)
                    jobs.retry(job["id"])
                successors.append(jobs.get(job["id"]))
            elif change == "cancel":
                successors.append(await jobs.cancel(job["id"], manager))
            elif change == "redispatch":
                successors.append(jobs.retry(job["id"]))
        return await update(session_id, **kwargs)

    if change == "cancel_before_admission":
        monkeypatch.setattr(manager, "archive_session", cancel_before_admission)
    monkeypatch.setattr(manager.db, "update_session_field", redispatch)
    worker = WikiWorker()
    worker.manager = manager
    await worker._finish_failed_job(jobs.user_id, claim, "failed", "admission closed")
    if change == "rollback":
        assert len(successors) == 1
        assert (await manager.db.get_session_binding(session.id))["archived"]
        assert not jobs.pending_archives()
        return
    if change == "redispatch":
        assert len(successors) == 1
        assert jobs.get(job["id"]) == successors[0]
        assert successors[0]["attempt"] == running["attempt"]
        assert successors[0]["grant"]["reservations"][0]["state"] == "reserved"
    else:
        assert jobs.get(job["id"])["status"] == "cancelled"
    assert manager.get_session(session.id) is session
    assert not (await manager.db.get_session_binding(session.id))["archived"]


async def test_failed_worker_cleanup_keeps_a_later_human_correction(jobs, tmp_path, monkeypatch):
    manager = wiki_api.session_manager
    session = await manager.create_session(jobs.registration["curator_agent_id"], "Worker failure", str(tmp_path))
    enqueue(jobs)
    claim = jobs.claim_next()
    running = jobs.get(claim.job_id)
    reference = job_execution.prepare(jobs, running, running["items"], session.id, "failed-original")
    correction = await pause_human_before_claim(manager, session.id, "Preserve this new instruction", "later-human")
    archive = manager.archive_session

    async def guarded_archive(session_id, **kwargs):
        assert kwargs.get("only_request_id") == reference["request_id"]
        return await archive(session_id, **kwargs)

    monkeypatch.setattr(manager, "archive_session", guarded_archive)
    worker = WikiWorker()
    worker.manager = manager
    try:
        await worker._finish_failed_job(jobs.user_id, claim, "failed", "Worker stopped")
        assert manager.get_session(session.id) is session
        assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == [correction.request_id]
        assert not session._admission_closed
    finally:
        await manager.cancel_request(session.id, correction.request_id)


async def test_cancel_during_session_creation_is_confirmed_only_after_live_worker_retires(jobs):
    job = enqueue(jobs)
    assert jobs.next_queued() == job["id"]
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedBeforePrepare(Curator):
        async def create_session(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return await super().create_session(*args, **kwargs)

        async def start_message(self, *args, **kwargs):
            raise AssertionError("A cancelled unprepared worker must never admit a request")

    manager = PausedBeforePrepare(jobs)
    worker = WikiWorker()
    worker.manager = manager
    process = asyncio.create_task(worker.process(jobs, job["id"]))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        cancelled = await jobs.cancel(job["id"], manager)
        assert cancelled["settlement_phase"] == "pending"
        release.set()
        await process
        current = jobs.get(job["id"])
        assert current["settlement_phase"] == "confirmed"
        assert current["attempt"] == 1
        assert current["items"][0]["worker_request"]["disposition"] == "not_admitted"
        assert manager.turns == 0
    finally:
        release.set()
        await asyncio.gather(process, return_exceptions=True)
