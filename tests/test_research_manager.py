"""ResearchManager + research_jobs persistence (native-deep-research.md §6).

The initial pipeline tests use a fake report. Shutdown regressions exercise
the actual pipeline, harness and SQLite with a synthetic provider CLI.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import sqlite3
import subprocess
import sys
import traceback
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from server.database import Database
from server.harness import Harness, OneshotAdapter, get_harness
from server.harness.launch_limits import LaunchConfigurationError
from server.harness.registry import _REGISTRY
from server.research import manager as rm_mod
from server.research.manager import ResearchManager
from server.research.orchestrator import ResearchProgress, ResearchReport
from server.session_manager import SessionManager
from tests.accounts import create_account
from tests.harness_profiles import oneshot_with_builder
from tests.native_app_server import codex_catalog_peer as codex_catalog_peer
from tests.submission import accepted_receipt


@pytest.fixture
async def db(tmp_path, stable_test_master_key, initialize_without_message_prewarm):
    d = Database(":memory:")
    await initialize_without_message_prewarm(d)
    await create_account(d, extra_roots=[tmp_path])
    yield d
    await d.close()


@pytest.fixture
async def mgr(db):
    m = SessionManager()
    await m.initialize(db)
    yield m


@pytest.fixture
async def rm(mgr, db):
    r = ResearchManager()
    r.bind(session_mgr=mgr, db=db)
    yield r


@pytest.fixture
async def research_api(rm, mgr, db, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.deps import get_session_manager
    from server.routers import research, sessions
    from server.users import UserManager

    app = FastAPI()
    app.include_router(research.router)
    app.include_router(sessions.router)
    app.dependency_overrides[get_session_manager] = lambda: mgr
    monkeypatch.setattr(research, "research_manager", rm)
    monkeypatch.setattr("server.research.research_manager", rm)
    owner = (await db.get_system_agent())["user_id"]
    token = await UserManager(db).issue_token(owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"}) as client:
        yield client


async def _session(mgr, db, *, backend="claude-code"):
    agent = await db.get_system_agent()
    return await mgr.create_session(agent["id"], "S", backend=backend)


@pytest.mark.parametrize("kind", ["conflict", "value", "program"])
async def test_unclassified_delivery_error_preserves_original_exception_and_completed_report(rm, mgr, db, monkeypatch, kind):
    from server.submission_models import SubmissionConflict

    session = await _session(mgr, db)
    failure = SubmissionConflict("Original identity conflict") if kind == "conflict" else ValueError("Original value bug") if kind == "value" else RuntimeError("Original programming bug")
    attempts = []

    async def report(*args, **kwargs):
        return _fake_report()

    async def reject(*args, **kwargs):
        attempts.append(kwargs["delivery_id"])
        raise failure

    monkeypatch.setattr(rm_mod, "run_research", report)
    monkeypatch.setattr(mgr, "start_message", reject)
    job = await rm.start(session.id, "Preserve the original exception")
    with pytest.raises(type(failure)) as caught:
        await asyncio.wait_for(asyncio.shield(rm._task(job["id"])), 2)
    assert caught.value is failure
    row = await db.get_research_job(job["id"])
    assert row["status"] == "completed"
    assert type(failure).__name__ in row["error"] and str(failure) in row["error"]
    assert "Final report" in Path(row["report_path"]).read_text()
    assert attempts == [f"research:{job['id']}"]
    with pytest.raises(type(failure)):
        await rm.shutdown()


async def test_unavailable_binding_finishes_job_and_does_not_poison_shutdown(rm, mgr, db, monkeypatch):
    session = await _session(mgr, db)
    await db.save_credential("revoked", session.backend, "owned", "api_key", "", "now", user_id=session.user_id)
    session.credential_id = "revoked"
    await db.update_credential("revoked", needs_reconnect=True)

    async def forbidden_pipeline(*args, **kwargs):
        pytest.fail("Unavailable authentication must be rejected before the pipeline")

    monkeypatch.setattr(rm_mod, "run_research", forbidden_pipeline)
    job = await rm.start(session.id, "A rejected research job")
    await rm._task(job["id"])
    row = await db.get_research_job(job["id"])
    assert row["status"] == "failed"
    assert "unavailable" in row["error"]
    assert rm._task(job["id"]) is None
    await rm.shutdown()


async def test_oversized_configuration_finishes_research_and_releases_owner(rm, mgr, db, monkeypatch):
    from server.harness.launch_limits import validate_launch

    session = await _session(mgr, db)
    profile = get_harness(session.backend).profile
    spawned = []

    def oversized_turn(ctx):
        return [sys.executable, "x" * 150000], {"cwd": ctx.working_dir}

    def oversized_oneshot(ctx):
        return [sys.executable, "x" * 150000], {"cwd": ctx.working_dir}

    async def forbidden_spawn(*args, **kwargs):
        spawned.append(args)
        pytest.fail("Refused research configuration must never spawn")

    # Native launch refusal is known before a process exists.
    with pytest.raises(LaunchConfigurationError):
        validate_launch([sys.executable, "x" * 150000], {})
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_spawn)
    monkeypatch.setitem(_REGISTRY, session.backend, Harness(replace(profile,
        build_turn_argv=oversized_turn, oneshot=oneshot_with_builder(profile, oversized_oneshot), activity_observer=None)))
    job = await rm.start(session.id, "A refused research configuration")
    await rm._task(job["id"])
    row = await db.get_research_job(job["id"])
    assert row["status"] == "failed" and "bytes" in row["error"]
    assert rm._task(job["id"]) is None
    assert not spawned
    await rm.shutdown()


async def test_closed_work_cancellation_joins_research_cleanup(rm, mgr, db, monkeypatch):
    from server.mcp_identity import close_work

    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def blocked_pipeline(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleaning.set()
            await release.wait()

    monkeypatch.setattr(rm_mod, "run_research", blocked_pipeline)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "Retire this research")
    await asyncio.wait_for(started.wait(), 3)
    work_id = rm._jobs[job["id"]].work_id
    close_work(work_id)
    stopping = asyncio.create_task(rm.cancel_work(work_id))
    try:
        await asyncio.wait_for(cleaning.wait(), 3)
        assert not stopping.done(), "Cancellation acknowledgement must wait for tool cleanup"
        release.set()
        await stopping
        assert (await db.get_research_job(job["id"]))["status"] == "cancelled"
    finally:
        release.set()
        await asyncio.gather(stopping, return_exceptions=True)
        await rm.shutdown()


def _fake_report(question="q"):
    return ResearchReport(
        question=question, report="# Final report\nThe answer [http://a].",
        findings=[], sources=["http://a"], angles=["x"], claims_examined=3, cost=0.05,
    )


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize(("failure_source", "material_available"), [
    ("synthesis", False), ("synthesis", True), ("scratch", None),
])
def test_research_failure_outcome_commit_failure_keeps_storage_fail_stop(tmp_path, committed, failure_source, material_available):
    program = """
import asyncio
import builtins
import os
import sys
from pathlib import Path
from server.database import Database
from server.research import orchestrator
from server.research.leaf import LeafResult
from server.research.manager import ResearchManager
from server.session_manager import SessionManager
from server.workspace import paths_for
from tests.accounts import create_account

async def main():
    database = Database(sys.argv[1])
    await database.initialize()
    await create_account(database)
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], "Original research")
    research = ResearchManager()
    research.bind(manager, database)
    if sys.argv[6] == "scratch":
        root = paths_for(session.user_id).research
        make_dirs = os.makedirs
        def refuse_scratch(path, *args, **kwargs):
            if Path(path) == root:
                Path(sys.argv[4]).touch()
                raise PermissionError("controlled scratch refusal before failure commit")
            return make_dirs(path, *args, **kwargs)
        os.makedirs = refuse_scratch
    async def reason(*args, prompt, **kwargs):
        return LeafResult(text='["safety"]') if "Decompose" in prompt else LeafResult(text="", error="original synthesis refusal")
    async def search(*args, **kwargs):
        return LeafResult(text="[]")
    orchestrator.run_reason_leaf, orchestrator.run_web_leaf = reason, search
    original_open = builtins.open
    def open_material(path, mode="r", *args, **kwargs):
        if str(path).endswith("synthesis-failure.json") and "w" in mode:
            Path(sys.argv[4]).touch()
            if sys.argv[5] == "False":
                raise OSError("diagnostic material unavailable before terminal commit")
        return original_open(path, mode, *args, **kwargs)
    builtins.open = open_material
    async def observe(event):
        if event["type"] in {"research_failed", "research_completed"}:
            Path(sys.argv[3]).touch()
    manager.on_broadcast("terminal-publication", observe)
    execute, commit = database.conn._execute, database.conn.commit
    terminal_write = False
    async def track_execute(function, *args, **kwargs):
        nonlocal terminal_write
        result = await execute(function, *args, **kwargs)
        if args and isinstance(args[0], str) and args[0].startswith("UPDATE research_jobs SET status=") and args[1][0] == "failed":
            terminal_write = True
        return result
    async def failed_commit():
        if terminal_write:
            if sys.argv[2] == "True":
                await commit()
            raise OSError("original research terminal COMMIT unacknowledged")
        await commit()
    database.conn._execute, database.conn.commit = track_execute, failed_commit
    await research.start(session.id, "Original synthesis failure")
    await research.wait_for_idle()
    Path(sys.argv[3]).touch()

asyncio.run(main())
"""
    path, marker, attempted = tmp_path / "research.db", tmp_path / "terminal-published", tmp_path / "material-attempted"
    result = subprocess.run(
        [sys.executable, "-c", program, str(path), str(committed), str(marker), str(attempted), str(material_available), failure_source],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 70, result.stderr
    assert attempted.exists() and not marker.exists()
    with closing(sqlite3.connect(path)) as stored:
        row = stored.execute("SELECT status, completed_at, error FROM research_jobs").fetchone()
    if committed:
        assert row[0] == "failed" and row[1]
        if failure_source == "scratch":
            assert row[2] == "Could not prepare research scratch directory: controlled scratch refusal before failure commit"
        elif material_available:
            assert row[2] == "Report synthesis failed: original synthesis refusal"
        else:
            assert row[2].startswith("Report synthesis failed: original synthesis refusal")
            assert "Synthesis diagnostic material unavailable: OSError: diagnostic material unavailable before terminal commit" in row[2]
    else:
        assert row == ("running", None, None)


@pytest.fixture
async def pending_report(rm, mgr, db, monkeypatch):
    from server.sessions.submission import SubmissionReceipt

    completion = asyncio.get_running_loop().create_future()
    async def pipeline(*args, **kwargs):
        return _fake_report()
    async def accept(*args, **kwargs):
        return SubmissionReceipt("accepted", "observed-report", completion)
    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(mgr, "start_message", accept)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "Wait for report processing")
    await rm._task(job["id"])  # Establish that the primary pipeline has ended.
    yield job, completion


async def test_report_observer_failure_remains_visible_to_shutdown(rm, db, pending_report, monkeypatch):
    from server.models import TurnOutcome
    from server.sessions.submission import RequestCompletion

    job, completion = pending_report
    failed = asyncio.Event()
    advance = db.advance_research_delivery
    async def reject_terminal(job_id, request_id, stage, **kwargs):
        if stage == "processed":
            failed.set()
            raise OSError("report observation recording failed")
        return await advance(job_id, request_id, stage, **kwargs)
    monkeypatch.setattr(db, "advance_research_delivery", reject_terminal)
    completion.set_result(RequestCompletion("observed-report", "observed-report", "completed",
        TurnOutcome(request_id="observed-report", status="success"), "committed"))
    await asyncio.wait_for(failed.wait(), 2)
    await asyncio.sleep(0)
    with pytest.raises(OSError, match="observation recording failed"):
        await rm.shutdown()
    assert (await db.get_research_job(job["id"]))["delivery_receipt"]["stage"] == "queued"


async def test_natural_drain_waits_for_report_processing_without_a_browser(rm, db, pending_report):
    from server.models import TurnOutcome
    from server.sessions.submission import RequestCompletion

    job, completion = pending_report
    draining = asyncio.create_task(rm.wait_for_idle())
    await asyncio.sleep(0)
    assert not draining.done()
    assert (await db.get_research_job(job["id"]))["status"] == "completed"
    completion.set_result(RequestCompletion("observed-report", "observed-report", "completed",
        TurnOutcome(request_id="observed-report", status="success"), "committed"))
    await asyncio.wait_for(draining, 2)
    receipt = (await db.get_research_job(job["id"]))["delivery_receipt"]
    assert receipt["stage"] == "processed"
    assert "browser_confirmed_version" not in receipt


@pytest.mark.parametrize("retirement", ["delete_claimed", "delete_finished", "work_closed", "work_retiring_send"])
async def test_research_drain_follows_a_committed_late_receipt_into_its_send(
    rm, mgr, db, research_api, monkeypatch, caplog, tmp_path, retirement,
):
    from server.mcp_identity import close_work
    from server.models import TurnOutcome
    from server.sessions.submission import RequestCompletion, SubmissionReceipt

    session = await _session(mgr, db)
    job_id, request_id, work_id = "late-research", "observed-report", f"work:{session.id}"
    completion = asyncio.get_running_loop().create_future()
    report = tmp_path / "report.md"
    report.write_text("Original report")
    await db.create_research_job(job_id, session.id, "Original report", "now")
    await db.confirm_research_outcome(job_id, "completed", completed_at="now", report_path=str(report))
    await rm._start_delivery_observer(job_id, session.id, work_id,
                                      SubmissionReceipt("accepted", request_id, completion))
    committed, return_commit = asyncio.Event(), asyncio.Event()
    entered_retirement, finish_retirement = asyncio.Event(), asyncio.Event()
    sending, finish_send = asyncio.Event(), asyncio.Event()
    advance, retire = db.advance_research_delivery, rm.retire_session
    observed = []

    async def hold_committed_progress(research_id, input_id, stage, **kwargs):
        result = await advance(research_id, input_id, stage, **kwargs)
        if stage == "processing":
            assert result["stage"] == "processing"
            committed.set()
            await return_commit.wait()
        return result

    async def hold_source_retirement(session_id):
        if retirement == "delete_claimed":
            entered_retirement.set()
            await finish_retirement.wait()
        await retire(session_id)

    async def hold_late_send(event):
        receipt = event.get("delivery_receipt")
        if event["type"] == "research_delivery" and receipt and receipt["stage"] == "processing":
            observed.append((event["research_id"], receipt["request_id"], receipt["version"]))
            sending.set()
            await finish_send.wait()
            raise RuntimeError("late Research progress send failed")

    monkeypatch.setattr(db, "advance_research_delivery", hold_committed_progress)
    monkeypatch.setattr(rm, "retire_session", hold_source_retirement)
    mgr.on_broadcast("late Research progress", hold_late_send, user_id=session.user_id, required=True)
    progress = asyncio.create_task(
        mgr._broadcast({"type": "dequeued", "session_id": session.id, "request_id": request_id}),
    )
    deletion = draining = None
    try:
        await asyncio.wait_for(committed.wait(), 3)
        observer = rm._task(job_id, "delivery")
        assert observer is not None
        completion.set_result(RequestCompletion(request_id, request_id, "completed",
            TurnOutcome(request_id=request_id, status="success"), "committed"))
        await asyncio.wait_for(asyncio.shield(observer), 3)
        assert job_id not in rm._jobs and request_id not in rm._delivery_jobs
        assert not rm._publications.pending

        if retirement == "work_closed":
            close_work(work_id)
            assert mgr.get_session(session.id) is session
        elif retirement != "work_retiring_send":
            deletion = asyncio.create_task(research_api.delete(f"/api/sessions/{session.id}"))
            if retirement == "delete_claimed":
                await asyncio.wait_for(entered_retirement.wait(), 3)
                assert mgr.session_deleting(session.id)
            else:
                assert (await asyncio.wait_for(asyncio.shield(deletion), 3)).status_code == 204
                assert await db.get_research_job(job_id) is None
                assert mgr.get_session(session.id) is None

        draining = asyncio.create_task(rm.wait_for_idle())
        await asyncio.sleep(0)
        drain_waited_for_callback = not draining.done() and bool(rm.drain_blockers())
        return_commit.set()
        await asyncio.wait_for(sending.wait(), 3)
        if retirement == "work_retiring_send":
            assert not progress.done()
            close_work(work_id)
            await asyncio.wait_for(rm.cancel_work(work_id), 3)
            assert mgr.get_session(session.id) is session
        await asyncio.wait_for(asyncio.shield(progress), 3)
        assert drain_waited_for_callback
        assert not draining.done() and rm.drain_blockers()
        assert observed == [(job_id, request_id, 2)]
        finish_send.set()
        await asyncio.wait_for(draining, 3)
        assert "late Research progress send failed" in caplog.text
        finish_retirement.set()
        if deletion is not None:
            assert (await asyncio.wait_for(deletion, 3)).status_code == 204
    finally:
        return_commit.set()
        finish_send.set()
        finish_retirement.set()
        if not completion.done():
            completion.set_result(RequestCompletion(request_id, request_id, "unavailable"))
        await asyncio.gather(*(task for task in (progress, deletion, draining) if task is not None), return_exceptions=True)
        mgr.remove_broadcast("late Research progress")
        await rm.shutdown()


async def test_observer_shutdown_timeout_retains_original_cancellation_cleanup(rm, mgr, db, pending_report, monkeypatch):
    job, _ = pending_report
    cleaning, release = asyncio.Event(), asyncio.Event()
    advance = db.advance_research_delivery
    async def held_unknown(job_id, request_id, stage, **kwargs):
        if stage == "unknown":
            cleaning.set()
            await release.wait()
        return await advance(job_id, request_id, stage, **kwargs)
    monkeypatch.setattr(db, "advance_research_delivery", held_unknown)
    retry = None
    try:
        with pytest.raises(TimeoutError, match=job["id"]):
            await rm.shutdown(timeout=.01)
        assert cleaning.is_set()
        with pytest.raises(rm_mod.ResearchError, match="shutting down"):
            await rm.start((await db.get_research_job(job["id"]))["session_id"], "refused")
        retry = asyncio.create_task(rm.shutdown())
        await asyncio.sleep(0)
        assert not retry.done()
        release.set()
        await asyncio.wait_for(retry, 2)
        row = await db.get_research_job(job["id"])
        assert row["status"] == "completed" and row["delivery_receipt"]["stage"] == "unknown"
    finally:
        release.set()
        if retry is not None:
            await retry


async def test_old_task_callback_cannot_retire_its_replacement(rm):
    first, second = asyncio.Event(), asyncio.Event()
    retired = []
    old = asyncio.create_task(first.wait())
    replacement = asyncio.create_task(second.wait())
    rm._register_task("same-owner", old, on_retired=lambda: retired.append("old"))
    rm._register_task("same-owner", replacement, on_retired=lambda: retired.append("replacement"))
    first.set()
    await old
    draining = asyncio.create_task(rm.wait_for_idle())
    await asyncio.sleep(0)
    assert not draining.done() and retired == []
    second.set()
    await asyncio.wait_for(draining, 2)
    assert retired == ["replacement"]


async def test_shutdown_joins_observer_created_by_original_pipeline_cleanup(rm, mgr, db, monkeypatch):
    from server.sessions.submission import RequestCompletion, SubmissionReceipt

    accepted, release, cleaning, cleaned = (asyncio.Event() for _ in range(4))
    completion = asyncio.get_running_loop().create_future()
    advance = db.advance_research_delivery
    async def pipeline(*args, **kwargs):
        return _fake_report()
    async def accept(*args, **kwargs):
        return SubmissionReceipt("accepted", "late-observer", completion)
    async def held_unknown(job_id, request_id, stage, **kwargs):
        if stage == "queued":
            result = await advance(job_id, request_id, stage, **kwargs)
            accepted.set()
            await release.wait()
            return result
        if stage == "unknown":
            cleaning.set()
            await cleaned.wait()
        return await advance(job_id, request_id, stage, **kwargs)
    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(mgr, "start_message", accept)
    monkeypatch.setattr(db, "advance_research_delivery", held_unknown)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "Admission already committed")
    await asyncio.wait_for(accepted.wait(), 2)
    rm.begin_shutdown()
    release.set()
    try:
        with pytest.raises(TimeoutError, match=job["id"]):
            await rm.shutdown(timeout=.02)
        assert cleaning.is_set()
        cleaned.set()
        await rm.shutdown()
        row = await db.get_research_job(job["id"])
        assert row["status"] == "completed" and row["delivery_receipt"]["stage"] == "unknown"
    finally:
        release.set()
        cleaned.set()
        if not completion.done():
            completion.set_result(RequestCompletion("late-observer", "late-observer", "unavailable"))
        await rm.wait_for_idle()


async def test_session_delete_joins_research_observer_registered_during_retirement(rm, mgr, db, monkeypatch):
    monkeypatch.setattr("server.research.research_manager", rm)
    accepted, resume_pipeline, observing, finish_observation = (asyncio.Event() for _ in range(4))
    retiring, settled = asyncio.Event(), asyncio.Event()
    advance, retire, delete = db.advance_research_delivery, rm.retire_session, db.delete_session

    async def pipeline(*args, **kwargs):
        return _fake_report()

    async def hold_delivery(job_id, request_id, stage, **kwargs):
        if stage == "queued":
            result = await advance(job_id, request_id, stage, **kwargs)
            accepted.set()
            await resume_pipeline.wait()
            return result
        if stage in {"failed", "unknown"}:
            observing.set()
            await finish_observation.wait()
            result = await advance(job_id, request_id, stage, **kwargs)
            settled.set()
            return result
        return await advance(job_id, request_id, stage, **kwargs)

    async def observe_retirement(session_id):
        retiring.set()
        await retire(session_id)

    async def delete_after_settlement(session_id):
        assert settled.is_set(), "The original receipt must settle before its row is deleted"
        await delete(session_id)

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(db, "advance_research_delivery", hold_delivery)
    monkeypatch.setattr(rm, "retire_session", observe_retirement)
    monkeypatch.setattr(db, "delete_session", delete_after_settlement)
    session = await _session(mgr, db)
    await mgr.interrupt(session.id)
    job = await rm.start(session.id, "Settle the accepted report during deletion")
    deletion = None
    try:
        await asyncio.wait_for(accepted.wait(), 3)
        deletion = asyncio.create_task(mgr.delete_session(session.id))
        await asyncio.wait_for(retiring.wait(), 3)
        assert not observing.is_set()
        resume_pipeline.set()
        await asyncio.wait_for(observing.wait(), 3)
        assert not deletion.done()
        row = await db.get_research_job(job["id"])
        assert row["status"] == "completed" and row["delivery_receipt"]["stage"] == "queued"
        finish_observation.set()
        assert await asyncio.wait_for(deletion, 3)
        assert await db.get_research_job(job["id"]) is None
        assert Path(row["report_path"]).is_file()
    finally:
        resume_pipeline.set()
        finish_observation.set()
        if deletion is not None:
            await asyncio.gather(deletion, return_exceptions=True)
        await rm.shutdown()


@pytest.mark.parametrize("ack_lost", [False, True], ids=["before-commit", "after-commit"])
async def test_session_delete_retries_selected_research_failure(rm, mgr, db, monkeypatch, ack_lost):
    monkeypatch.setattr("server.research.research_manager", rm)
    confirm = db.confirm_research_outcome
    attempts = []
    events = []

    async def observe(event):
        if event["type"] == "research_failed":
            events.append((event["research_id"], event["status"], event["error"]))

    mgr.on_broadcast("original Research failure", observe)

    async def pipeline(*args, **kwargs):
        raise rm_mod.ResearchError("Research was refused before any leaf started")

    async def fail_once(job_id, status, **kwargs):
        attempts.append((job_id, status, kwargs))
        if len(attempts) == 1:
            if ack_lost:
                await confirm(job_id, status, **kwargs)
            raise OSError("Transient Research failure recording error")
        return await confirm(job_id, status, **kwargs)

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(db, "confirm_research_outcome", fail_once)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "Record the selected Research failure")
    with pytest.raises(OSError, match="Transient Research failure recording error"):
        await rm.wait_for_idle()
    assert (await db.get_research_job(job["id"]))["status"] == ("failed" if ack_lost else "running")
    assert await asyncio.wait_for(mgr.delete_session(session.id), 3)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0][:2] == (job["id"], "failed")
    assert await db.get_research_job(job["id"]) is None
    await rm.shutdown()
    assert events == [(job["id"], "failed", "Research was refused before any leaf started")]


@pytest.mark.parametrize("archived", [False, True], ids=["live", "archived"])
async def test_first_cancel_notice_without_a_pipeline_can_delete_its_session(
    rm, mgr, db, research_api, archived,
):
    session = await _session(mgr, db)
    sid, job_id = session.id, "saved-job"
    await db.create_research_job(job_id, sid, "Persisted job without a pipeline", "now")
    if archived:
        await mgr.archive_session(sid, replace=False)
    deleted = asyncio.get_running_loop().create_future()
    sending, finish_send = asyncio.Event(), asyncio.Event()

    async def delete_from_notice(event):
        if event["type"] == "research_failed" and event["research_id"] == job_id:
            assert (await db.get_research_job(job_id))["status"] == "cancelled"
            if archived:
                removed = await mgr.delete_session(sid)
            else:
                response = await research_api.delete(f"/api/sessions/{sid}")
                removed = response.status_code == 204
            deleted.set_result(removed)

    async def receive_after_delete(event):
        if event["type"] == "research_failed" and event["research_id"] == job_id:
            sending.set()
            await finish_send.wait()

    audience = None if archived else session.user_id
    mgr.on_broadcast("delete from the first cancellation notice", delete_from_notice, user_id=audience, required=True)
    mgr.on_broadcast("cancellation notice after deletion", receive_after_delete, user_id=session.user_id, required=True)
    try:
        response = await asyncio.wait_for(research_api.post(f"/api/sessions/{sid}/research/{job_id}/cancel"), 3)
        assert response.status_code == 200 and response.json()["status"] == "cancelled"
        assert await asyncio.wait_for(asyncio.shield(deleted), 3)
        assert await db.get_research_job(job_id) is None
        await asyncio.wait_for(sending.wait(), 3)
        draining = asyncio.create_task(rm.wait_for_idle())
        await asyncio.sleep(0)
        assert not draining.done()
        finish_send.set()
        await asyncio.wait_for(draining, 3)
    finally:
        finish_send.set()
        mgr.remove_broadcast("delete from the first cancellation notice")
        mgr.remove_broadcast("cancellation notice after deletion")
        await rm.shutdown()


async def test_delete_after_research_insert_keeps_the_original_cancel_candidate(rm, mgr, db, research_api, monkeypatch):
    session = await _session(mgr, db)
    created = asyncio.get_running_loop().create_future()
    finish_start = asyncio.Event()
    entered_retirement, finish_retirement = asyncio.Event(), asyncio.Event()
    create, confirm, delete = db.create_research_job, db.confirm_research_outcome, db.delete_session
    retire, attempts = rm.retire_session, []

    async def hold_after_insert(job_id, *args, **kwargs):
        await create(job_id, *args, **kwargs)
        created.set_result(job_id)
        await finish_start.wait()

    async def fail_original_write(job_id, status, **kwargs):
        attempts.append((job_id, status, kwargs["completed_at"]))
        if len(attempts) == 1:
            raise OSError("Original cancellation write failed")
        return await confirm(job_id, status, **kwargs)

    async def hold_before_retirement(session_id):
        entered_retirement.set()
        await finish_retirement.wait()
        await retire(session_id)

    async def delete_after_original_cancellation(session_id):
        job_id = created.result()
        saved = await db.get_research_job(job_id)
        assert (saved["status"], saved["completed_at"], saved["error"]) == ("cancelled", attempts[0][2], "cancelled by user")
        await delete(session_id)

    monkeypatch.setattr(db, "create_research_job", hold_after_insert)
    monkeypatch.setattr(db, "confirm_research_outcome", fail_original_write)
    monkeypatch.setattr(db, "delete_session", delete_after_original_cancellation)
    monkeypatch.setattr(rm, "retire_session", hold_before_retirement)
    session_url = f"/api/sessions/{session.id}"
    starting = asyncio.create_task(research_api.post(f"{session_url}/research", json={"question": "Persist the original job"}))
    deleting = None
    try:
        job_id = await asyncio.wait_for(asyncio.shield(created), 3)
        with pytest.raises(OSError, match="Original cancellation write failed"):
            await research_api.post(f"{session_url}/research/{job_id}/cancel")
        deleting = asyncio.create_task(research_api.delete(session_url))
        await asyncio.wait_for(entered_retirement.wait(), 3)
        finish_start.set()
        assert (await asyncio.wait_for(asyncio.shield(starting), 3)).status_code == 409
        finish_retirement.set()
        assert (await asyncio.wait_for(asyncio.shield(deleting), 3)).status_code == 204
        assert attempts == [(job_id, "cancelled", attempts[0][2])] * 2
    finally:
        finish_start.set()
        finish_retirement.set()
        await asyncio.gather(*(task for task in (starting, deleting) if task is not None), return_exceptions=True)
        await rm.shutdown()


@pytest.mark.parametrize("ack_lost", [False, True], ids=["failed-write", "lost-ack"])
@pytest.mark.parametrize(("retirement", "control_first"), [
    ("session", False), ("work", False), ("session", True),
], ids=["session-pipeline-first", "work-pipeline-first", "session-control-first"])
async def test_retirement_finishes_the_original_failed_cancellation(
    rm, mgr, db, research_api, monkeypatch, ack_lost, retirement, control_first,
):
    from server.mcp_identity import close_work

    entered, retrying, allow_retry = asyncio.Event(), asyncio.Event(), asyncio.Event()
    allow_pipeline_exit = asyncio.Event()
    if not control_first:
        allow_pipeline_exit.set()
    confirm, attempts, events = db.confirm_research_outcome, [], []
    failure = OSError("Original cancellation write failed")
    original_timestamp = None

    async def pipeline(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            await allow_pipeline_exit.wait()

    async def fail_first(job_id, status, **kwargs):
        nonlocal original_timestamp
        stamp = kwargs["completed_at"]
        attempts.append((job_id, status, stamp))
        if original_timestamp is None:
            original_timestamp = stamp
            if ack_lost:
                await confirm(job_id, status, **kwargs)
            raise failure
        if stamp != original_timestamp:
            raise OSError("Unexpected cancellation write from pipeline cleanup")
        retrying.set()
        await allow_retry.wait()
        return await confirm(job_id, status, **kwargs)

    async def observe(event):
        if event["type"] == "research_failed":
            events.append((event["research_id"], event["status"]))

    mgr.on_broadcast("original cancelled Research", observe)
    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(db, "confirm_research_outcome", fail_first)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "Cancel the original job once")
    job_id = job["id"]
    original = rm._task(job_id)
    cancel_url = f"/api/sessions/{session.id}/research/{job_id}/cancel"
    await asyncio.wait_for(entered.wait(), 3)
    for _ in range(2):
        with pytest.raises(OSError) as error:
            await research_api.post(cancel_url)
        assert error.value is failure
    assert attempts == [(job_id, "cancelled", original_timestamp)]
    assert (await db.get_research_job(job_id))["status"] == ("cancelled" if ack_lost else "running")

    if retirement == "work":
        work_id = rm._jobs[job_id].work_id
        close_work(work_id)
        retiring = asyncio.create_task(rm.cancel_work(work_id))
    else:
        delete = db.delete_session

        async def delete_after_recovery(sid):
            saved = await db.get_research_job(job_id)
            assert (saved["status"], saved["completed_at"]) == ("cancelled", original_timestamp)
            await delete(sid)

        monkeypatch.setattr(db, "delete_session", delete_after_recovery)
        retiring = asyncio.create_task(research_api.delete(f"/api/sessions/{session.id}"))
    try:
        await asyncio.wait_for(retrying.wait(), 3)
        if control_first:
            control = rm._task(job_id, "control")
            allow_retry.set()
            await asyncio.wait_for(asyncio.shield(control), 3)
            assert rm._task(job_id, "control") is None
            assert not retiring.done() and not original.done()
            allow_pipeline_exit.set()
        else:
            await asyncio.wait_for(asyncio.gather(original, return_exceptions=True), 3)
            allow_retry.set()
        response = await asyncio.wait_for(asyncio.shield(retiring), 3)
        if retirement == "session":
            assert response.status_code == 204
        else:
            saved = await db.get_research_job(job_id)
            assert (saved["status"], saved["completed_at"]) == ("cancelled", original_timestamp)
        await rm.shutdown()
        assert attempts == [(job_id, "cancelled", original_timestamp)] * 2
        assert events == [(job_id, "cancelled")]
    finally:
        allow_retry.set()
        allow_pipeline_exit.set()
        await asyncio.gather(retiring, return_exceptions=True)
        mgr.remove_broadcast("original cancelled Research")
        await asyncio.gather(rm.shutdown(), return_exceptions=True)


async def test_session_delete_from_research_result_publication_observes_the_committed_receipt(rm, mgr, db, monkeypatch):
    monkeypatch.setattr("server.research.research_manager", rm)
    _completed_research_cli(monkeypatch)
    session = await _session(mgr, db)
    registered = asyncio.Event()
    deleted = asyncio.get_running_loop().create_future()
    observe, delete = rm._observe_delivery, db.delete_session
    terminal_at_delete = []

    async def pipeline(*args, **kwargs):
        return _fake_report()

    async def original_observation(delivery, receipt):
        registered.set()
        await observe(delivery, receipt)

    async def capture_delete(session_id):
        row, = await db.list_research_jobs_for_session(session_id)
        terminal_at_delete.append(row["delivery_receipt"]["stage"])
        await delete(session_id)

    async def delete_from_publication(event):
        if event.get("type") == "result" and event.get("session_id") == session.id:
            try:
                async with asyncio.timeout(3):
                    await registered.wait()
                    removed = await mgr.delete_session(session.id)
            except Exception as error:
                deleted.set_exception(error)
            else:
                deleted.set_result(removed)

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(rm, "_observe_delivery", original_observation)
    monkeypatch.setattr(db, "delete_session", capture_delete)
    mgr.on_broadcast("delete from original research result", delete_from_publication)
    try:
        await rm.start(session.id, "Delete from the result subscriber")
        assert await asyncio.wait_for(deleted, 5)
        assert terminal_at_delete == ["processed"]
    finally:
        mgr.remove_broadcast("delete from original research result")
        await rm.shutdown()


@pytest.mark.parametrize("read_number", [1, 2], ids=["source-identity", "body-preparation"])
async def test_delete_resumes_a_report_after_a_pre_admission_read_timeout(rm, mgr, db, monkeypatch, read_number):
    monkeypatch.setattr("server.research.research_manager", rm)
    session = await _session(mgr, db)
    get_job = db.get_research_job
    completed, reads, settled = [], [], []

    async def report(*args, **kwargs):
        return _fake_report()

    async def observe(event):
        if event["type"] == "research_completed":
            completed.append(event["research_id"])
        if event["type"] == "research_delivery" and event["injection_status"] == "failed":
            settled.append(event["research_id"])

    async def timeout_before_admission(job_id):
        if job_id in completed:
            reads.append(job_id)
            if len(reads) == read_number:
                raise TimeoutError("Original source read timed out")
        return await get_job(job_id)

    mgr.on_broadcast("completed report awaiting admission", observe)
    monkeypatch.setattr(rm_mod, "run_research", report)
    monkeypatch.setattr(db, "get_research_job", timeout_before_admission)
    job = await rm.start(session.id, "Retain the selected report across a pre-admission read failure")
    with pytest.raises(TimeoutError, match="Original source read timed out"):
        await rm.wait_for_idle()
    assert (await get_job(job["id"]))["status"] == "completed"
    assert await db.get_source_submission("research", f"research:{job['id']}", session_id=session.id) is None
    assert await asyncio.wait_for(mgr.delete_session(session.id), 3)
    await rm.wait_for_idle()
    assert completed == settled == [job["id"]]


async def test_research_completed_subscriber_can_delete_the_session(rm, mgr, db, monkeypatch, caplog):
    monkeypatch.setattr("server.research.research_manager", rm)
    session = await _session(mgr, db)
    deleted = asyncio.get_running_loop().create_future()
    secret = "private-research-credential"
    monkeypatch.setattr("server.config.settings.auth_token", secret)

    async def pipeline(*args, **kwargs):
        return _fake_report()

    async def subscriber(event):
        if event["type"] == "research_completed" and event["session_id"] == session.id:
            try:
                deleted.set_result(await asyncio.wait_for(mgr.delete_session(session.id), 3))
            except Exception as error:
                deleted.set_exception(error)
            raise ValueError(f"Research projection failed ({secret})")

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    mgr.on_broadcast("delete completed research", subscriber, required=True)
    try:
        await rm.start(session.id, "An independent completed report")
        assert await asyncio.wait_for(deleted, 4)
        assert await db.get_session_binding(session.id) is None
        await rm.wait_for_idle()
        assert "Research projection failed ([redacted])" in caplog.text and secret not in caplog.text
    finally:
        mgr.remove_broadcast("delete completed research")
        await rm.shutdown()


@pytest.mark.parametrize("fault", ["write", "mailbox", "notice-ack"])
async def test_research_delivery_refusal_write_reenters_the_original_record_on_delete(rm, mgr, db, monkeypatch, fault):
    from server.sessions.runtime_types import SessionMailboxFull
    from server.sessions.submission import ReturnRefused

    monkeypatch.setattr("server.research.research_manager", rm)
    session = await _session(mgr, db)
    returning, release = asyncio.Event(), asyncio.Event()
    attempts, events, retained = [], [], []
    update = db.update_research_job
    retain, delete = mgr.retain_result_notice, db.delete_session

    async def pipeline(*args, **kwargs):
        return _fake_report()

    async def refused(target, **kwargs):
        returning.set()
        await release.wait()
        return ReturnRefused("admission_closed")

    async def fail_once(job_id, **fields):
        if fields.get("injection_status") == "failed":
            attempts.append((job_id, fields.copy()))
            if len(attempts) == 1 and fault == "write":
                raise OSError("Transient delivery refusal write failure")
        await update(job_id, **fields)

    async def retained_notice(sid, delivery_id, content):
        if len(attempts) == 1 and fault == "mailbox":
            raise SessionMailboxFull("Original notice mailbox full")
        saved = await retain(sid, delivery_id, content)
        if len(attempts) == 1 and fault == "notice-ack":
            raise OSError("Lost material notice acknowledgement")
        return saved

    async def capture_delete(sid):
        retained.append(await db.has_delivery_notice(sid, f"research:{job['id']}"))
        await delete(sid)

    async def observe(event):
        if event["type"] in {"research_delivery", "delivery_notice"}:
            events.append(event)

    mgr.on_broadcast("visible Research refusal", observe)
    monkeypatch.setattr(mgr, "retain_result_notice", retained_notice)
    monkeypatch.setattr(db, "delete_session", capture_delete)
    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(mgr, "admit_return", refused)
    monkeypatch.setattr(db, "update_research_job", fail_once)
    job = await rm.start(session.id, "Settle the original report refusal")
    original = rm._task(job["id"])
    deleting = None
    try:
        await asyncio.wait_for(returning.wait(), 3)
        deleting = asyncio.create_task(mgr.delete_session(session.id))
        async with asyncio.timeout(3):
            while not original.cancelling():
                await asyncio.sleep(0)
        release.set()
        with pytest.raises(SessionMailboxFull if fault == "mailbox" else OSError,
                           match={"mailbox": "mailbox full", "write": "write failure", "notice-ack": "notice acknowledgement"}[fault]):
            await asyncio.wait_for(deleting, 3)
        row = await db.get_research_job(job["id"])
        assert row["status"] == "completed" and row["injection_status"] == ("pending" if fault == "write" else "failed")
        assert await asyncio.wait_for(mgr.delete_session(session.id), 3)
        await rm.wait_for_idle()
        await mgr.drain_turns()
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert retained == [True]
        assert [e["tool_input"]["delivery_id"] for e in events if e["type"] == "delivery_notice"] == [f"research:{job['id']}"]
        # A pre-commit write error also exposes the still-pending row's diagnostic.
        states = [e["injection_status"] for e in events if e["type"] == "research_delivery" and e["research_id"] == job["id"]]
        assert states == (["pending", "failed"] if fault == "write" else ["failed"])
        assert await db.get_session_binding(session.id) is None
    finally:
        release.set()
        if deleting is not None:
            await asyncio.gather(deleting, return_exceptions=True)
        await rm.shutdown()


async def test_cancel_confirmed_before_report_commit_cannot_become_completed(rm, mgr, db, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    complete = rm._complete_report

    async def held_completion(*args, **kwargs):
        entered.set()
        await release.wait()
        await complete(*args, **kwargs)

    async def pipeline(*args, **kwargs):
        return _fake_report()

    injected = []
    async def deliver(*args, **kwargs):
        injected.append(args)
        return accepted_receipt()

    monkeypatch.setattr(rm, "_complete_report", held_completion)
    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(mgr, "start_message", deliver)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "cancel before commit")
    task = rm._task(job["id"])
    await asyncio.wait_for(entered.wait(), 2)
    try:
        assert (await rm.cancel(job["id"]))["status"] == "cancelled"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert (await db.get_research_job(job["id"]))["status"] == "cancelled"
    assert not injected


async def test_report_write_failure_never_completes_or_delivers(rm, mgr, db, monkeypatch):
    async def pipeline(*args, **kwargs):
        return _fake_report()

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    def reject_report_sync(fd):
        raise OSError("Report persistence refused")

    monkeypatch.setattr(os, "fsync", reject_report_sync)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "must save the report")
    await rm._task(job["id"])
    row = await db.get_research_job(job["id"])
    assert row["status"] == "failed"
    assert row["injection_status"] == "pending"


async def test_cancel_after_completion_preserves_pending_delivery(rm, mgr, db, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    delivered = []

    async def pipeline(*args, **kwargs):
        return _fake_report()

    async def deliver(*args, **kwargs):
        entered.set()
        await release.wait()
        delivered.append(args)
        return accepted_receipt()

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(mgr, "start_message", deliver)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "completed before cancel")
    task = rm._task(job["id"])
    await asyncio.wait_for(entered.wait(), 2)
    try:
        row = await rm.cancel(job["id"])
        assert row["status"] == "completed"
        assert Path(row["report_path"]).read_text().startswith("# Final report")
    finally:
        release.set()
        await task
    assert delivered
    assert (await db.get_research_job(job["id"]))["injection_status"] == "delivered"


@pytest.mark.parametrize("phase", ["sql", "committed"])
async def test_cancel_waiter_cannot_leave_a_committed_cancellation_without_pipeline_stop(rm, mgr, db, monkeypatch, phase):
    started, stopping, retired = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release_cleanup, entered, release_sql = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def pipeline(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopping.set()
            await release_cleanup.wait()
            retired.set()

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "cancel across the real transaction")
    original = rm._task(job["id"])
    await asyncio.wait_for(started.wait(), 2)
    execute, commit = db.conn._execute, db.conn.commit
    updating = False

    async def gated_execute(function, *args, **kwargs):
        nonlocal updating
        result = await execute(function, *args, **kwargs)
        if args and isinstance(args[0], str) and args[0].startswith("UPDATE research_jobs SET status=") and not entered.is_set():
            updating = True
            if phase == "sql":
                entered.set()
                await release_sql.wait()
        return result

    async def gated_commit():
        await commit()
        if updating and phase == "committed" and not entered.is_set():
            entered.set()
            await release_sql.wait()

    monkeypatch.setattr(db.conn, "_execute", gated_execute)
    monkeypatch.setattr(db.conn, "commit", gated_commit)
    waiter = asyncio.create_task(rm.cancel(job["id"]))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        waiter.cancel()
        release_sql.set()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert (await db.get_research_job(job["id"]))["status"] == "cancelled"
        await asyncio.wait_for(stopping.wait(), 1)
        assert not retired.is_set()
        assert rm.drain_blockers(), "A cancelled result is not pipeline retirement"
        release_cleanup.set()
        await rm.wait_for_idle()
        assert retired.is_set() and original.done()
    finally:
        release_sql.set()
        release_cleanup.set()
        await asyncio.gather(waiter, return_exceptions=True)
        await rm.shutdown()


async def test_repeated_cancel_stops_a_previously_cancelled_job_and_joins_original_cleanup(rm, mgr, db, monkeypatch):
    started, stopping, release, retired = (asyncio.Event() for _ in range(4))

    async def pipeline(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopping.set()
            await release.wait()
            retired.set()

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "finish the original cancellation")
    original = rm._task(job["id"])
    await asyncio.wait_for(started.wait(), 2)
    # A prior transaction can have committed without its old waiter signalling.
    won, saved = await db.confirm_research_outcome(job["id"], "cancelled", completed_at="original cancellation")
    assert won
    draining = None
    try:
        first = await rm.cancel(job["id"])
        await asyncio.wait_for(stopping.wait(), 2)
        second = await rm.cancel(job["id"])
        assert first == second == saved
        assert original.cancelling() == 1, "A repeat signal would interrupt original cleanup"
        draining = asyncio.create_task(rm.wait_for_idle())
        with pytest.raises(TimeoutError, match=job["id"]):
            await rm.shutdown(timeout=.01)
        assert not draining.done() and not retired.is_set()
        assert rm.drain_blockers()
        release.set()
        await asyncio.wait_for(draining, 2)
        await rm.shutdown()
        assert retired.is_set() and not rm.drain_blockers()
    finally:
        release.set()
        if draining is not None:
            await draining
        await rm.shutdown()


async def test_shutdown_joins_admitted_cancellation_without_cancelling_its_transaction(rm, mgr, db, monkeypatch):
    started = asyncio.Event()

    async def pipeline(*args, **kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "cancel before shutdown")
    await asyncio.wait_for(started.wait(), 2)
    async with db._write_lock:
        waiter = asyncio.create_task(rm.cancel(job["id"]))
        async with asyncio.timeout(2):
            while rm._task(job["id"], "control") is None:
                await asyncio.sleep(0)
        # Let its original control reach the actual held database lock first.
        await asyncio.sleep(0)
        control = rm._task(job["id"], "control")
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        with pytest.raises(TimeoutError, match=job["id"]):
            await rm.shutdown(timeout=.01)
        assert not control.done() and control.cancelling() == 0
        assert any(job["id"] in blocker for blocker in rm.drain_blockers())
    await rm.shutdown()
    assert control.done() and not control.cancelled()
    assert (await db.get_research_job(job["id"]))["status"] == "cancelled"
    assert not rm.drain_blockers()


async def test_late_cancellation_signals_only_its_captured_pipeline(rm, mgr, db):
    session = await _session(mgr, db)
    await db.create_research_job("original-job", session.id, "q", "now")
    original = asyncio.create_task(asyncio.Event().wait())
    replacement_release = asyncio.Event()
    replacement = asyncio.create_task(replacement_release.wait())
    rm._register_task("original-job", original)
    waiter = None
    try:
        async with db._write_lock:
            waiter = asyncio.create_task(rm.cancel("original-job"))
            async with asyncio.timeout(2):
                while rm._task("original-job", "control") is None:
                    await asyncio.sleep(0)
            rm._register_task("original-job", replacement)
        assert (await waiter)["status"] == "cancelled"
        await asyncio.gather(original, return_exceptions=True)
        assert original.cancelled()
        assert not replacement.done() and replacement.cancelling() == 0
        assert rm._task("original-job") is replacement
    finally:
        replacement_release.set()
        await asyncio.gather(*(task for task in (original, replacement, waiter) if task is not None), return_exceptions=True)
        await rm.shutdown()


async def test_missing_job_cancellation_is_a_domain_error_during_shutdown(rm, db):
    async with db._write_lock:
        waiter = asyncio.create_task(rm.cancel("missing-job"))
        async with asyncio.timeout(2):
            while rm._task("missing-job", "control") is None:
                await asyncio.sleep(0)
        rm.begin_shutdown()
    with pytest.raises(rm_mod.ResearchError) as error:
        await waiter
    assert error.value.status_code == 404
    await rm.shutdown()
    assert not rm.drain_blockers()


@pytest.mark.parametrize("completion_kind", ["delivered", "notification_failed", "unavailable"])
async def test_delivery_receipts_distinguish_queue_processing_and_current_browser_confirmation(
    rm, mgr, db, monkeypatch, completion_kind,
):
    from server.models import TurnOutcome
    from server.sessions.submission import RequestCompletion, SubmissionReceipt
    future = asyncio.get_running_loop().create_future()
    async def fake_start(*args, **kwargs):
        return SubmissionReceipt("accepted", "report-follow-up", future)
    async def fake_run(*args, **kwargs):
        return _fake_report()
    monkeypatch.setattr(mgr, "start_message", fake_start)
    monkeypatch.setattr(rm_mod, "run_research", fake_run)
    session = await _session(mgr, db)
    row = await rm.start(session.id, "question")
    await rm._task(row["id"])
    receipt = (await db.get_research_job(row["id"]))["delivery_receipt"]
    assert receipt["stage"] == "queued" and "processed_at" not in receipt
    assert await db.acknowledge_research_delivery(row["id"], "wrong-request", receipt["version"]) is None
    await mgr._broadcast({"type": "dequeued", "session_id": session.id, "request_id": "report-follow-up"})
    processing = (await db.get_research_job(row["id"]))["delivery_receipt"]
    assert processing["stage"] == "processing"
    if completion_kind == "unavailable":
        future.set_result(RequestCompletion("report-follow-up", "report-follow-up", "unavailable",
            reason="The original writer ended without an acknowledged result", notification_state="unavailable"))
    else:
        future.set_result(RequestCompletion("report-follow-up", "report-follow-up", "completed",
            TurnOutcome(request_id="report-follow-up", status="success"), "committed",
            notification_state="failed" if completion_kind == "notification_failed" else "delivered"))
    await rm.wait_for_idle()
    final = (await db.get_research_job(row["id"]))["delivery_receipt"]
    if completion_kind == "unavailable":
        assert final["stage"] == "unknown" and "processed_at" not in final
        assert final["error"] == "The original writer ended without an acknowledged result"
        assert (await db.get_research_job(row["id"]))["status"] == "completed"
    else:
        assert final["stage"] == "processed" and final["processed_at"]
    assert await db.acknowledge_research_delivery(row["id"], "report-follow-up", receipt["version"]) is None
    acknowledged = await db.acknowledge_research_delivery(row["id"], "report-follow-up", final["version"])
    assert acknowledged["browser_confirmed_version"] == final["version"]
    if completion_kind != "unavailable":
        assert (await db.advance_research_delivery(row["id"], "report-follow-up", "processing"))["stage"] == "processed"
    await rm.shutdown()


@pytest.mark.asyncio
async def test_research_jobs_crud_and_sweep(mgr, db):
    session = await _session(mgr, db)  # research_jobs.session_id FKs to sessions
    await db.create_research_job("j1", session.id, "what?", "2026-06-13T00:00:00Z")
    row = await db.get_research_job("j1")
    assert row["status"] == "running" and row["injection_status"] == "pending"
    await db.update_research_job("j1", phase="verify", cost=0.1)
    assert (await db.get_research_job("j1"))["phase"] == "verify"
    # boot sweep flips running → interrupted
    n = await db.mark_in_flight_research_jobs_interrupted("2026-06-13T01:00:00Z")
    assert n == 1
    assert (await db.get_research_job("j1"))["status"] == "interrupted"


@pytest.mark.asyncio
async def test_start_completes_and_injects_report(rm, mgr, db, monkeypatch):
    injected: list[tuple[str, str]] = []

    async def fake_start_message(session_id, prompt, *, source, delivery_id, work_id, knowledge_context, return_parent,
                                 steerable,
                                 question_session_id=None, question_id=None):
        assert source == "research"
        assert steerable is True
        assert delivery_id.startswith("research:")
        assert knowledge_context.trusted_request == "what is X?"
        assert work_id is None
        assert return_parent.reference == knowledge_context.origin
        assert return_parent.context == knowledge_context and return_parent.work_id is None
        assert (question_session_id, question_id) == (None, None)
        injected.append((session_id, prompt))
        return accepted_receipt()

    monkeypatch.setattr(mgr, "start_message", fake_start_message)

    async def fake_run_research(question, *, on_progress=None, **kw):
        if on_progress:
            await on_progress(ResearchProgress(phase="search", detail="…"))
            await on_progress(ResearchProgress(phase="done", detail="done"))
        return _fake_report(question)

    monkeypatch.setattr(rm_mod, "run_research", fake_run_research)

    session = await _session(mgr, db)
    row = await rm.start(session.id, "what is X?")
    rid = row["id"]
    # let the background task finish
    await asyncio.wait_for(rm._task(rid), timeout=5)

    final = await db.get_research_job(rid)
    assert final["status"] == "completed" and final["phase"] == "done"
    assert final["injection_status"] == "delivered"
    assert final["cost"] == pytest.approx(0.05)
    assert injected and injected[0][0] == session.id
    assert injected[0][1].startswith(f"[deep-research:{rid}]")
    assert "Final report" in injected[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["web", "strict text"])
async def test_start_requires_web_and_strict_text(rm, mgr, db, monkeypatch, missing):
    session = await _session(mgr, db)
    profile = get_harness(session.backend).profile
    if missing == "web":
        profile = replace(profile, web=None)
    else:
        profile = replace(profile, oneshot=OneshotAdapter("permission_denied_headless", lambda *_: ([], {}), str))

    monkeypatch.setattr(rm_mod, "get_harness", lambda _b: Harness(profile))
    with pytest.raises(rm_mod.ResearchError) as ei:
        await rm.start(session.id, "q")
    assert ei.value.status_code == 409
    assert await db.list_research_jobs_for_session(session.id) == []


@pytest.mark.asyncio
async def test_cancel_marks_cancelled(rm, mgr, db, monkeypatch):
    started = asyncio.Event()

    async def fake_run_research(question, *, on_progress=None, **kw):
        started.set()
        await asyncio.sleep(30)  # block until cancelled
        return _fake_report()

    monkeypatch.setattr(rm_mod, "run_research", fake_run_research)
    monkeypatch.setattr(mgr, "start_message", lambda *a, **k: asyncio.sleep(0))

    session = await _session(mgr, db)
    row = await rm.start(session.id, "q")
    rid = row["id"]
    await asyncio.wait_for(started.wait(), timeout=5)
    # cancel() records the state transition BEFORE interrupting, so the
    # returned row is already cancelled (no stale "running") — Vera review.
    cancelled = await rm.cancel(rid)
    assert cancelled["status"] == "cancelled"
    assert (await db.get_research_job(rid))["status"] == "cancelled"


@pytest.mark.asyncio
async def test_recover_interrupted(rm, mgr, db):
    session = await _session(mgr, db)
    await db.create_research_job("old", session.id, "q", "2026-06-13T00:00:00Z")
    n = await rm.recover_interrupted()
    assert n == 1
    assert (await db.get_research_job("old"))["status"] == "interrupted"


@pytest.mark.parametrize("retired,original,valid,expected", [
    (True, "pending", True, "failed"),
    (False, "pending", True, "unknown"),
    (True, "unknown", True, "unknown"),
    (True, "pending", False, "unknown"),
])
async def test_restart_reconciles_saved_report_without_replaying_input(
    rm, mgr, db, tmp_path, monkeypatch, retired, original, valid, expected,
):
    from server.knowledge import capture, derive, encode

    session = await _session(mgr, db)
    context = encode(derive(capture(session, None, prompt="q"), "q")) if valid else None
    report = tmp_path / "retained-report.md"
    report.write_text("# Already completed")
    await db.create_research_job("crashed-report", session.id, "q", "now", context)
    await db.confirm_research_outcome("crashed-report", "completed", completed_at="then", report_path=str(report))
    await db.update_research_job("crashed-report", injection_status=original)

    async def no_new_work(*args, **kwargs):
        pytest.fail("Restart recovery must only observe the original input")

    monkeypatch.setattr(mgr, "start_message", no_new_work)
    monkeypatch.setattr(mgr, "admit_return", no_new_work)
    monkeypatch.setattr(mgr, "retain_result_notice", no_new_work)
    monkeypatch.setattr(mgr, "_session_owner", no_new_work)
    for _ in range(2):
        assert await rm.recover_interrupted(previous_writers_retired=retired) == 0
        saved = await db.get_research_job("crashed-report")
        assert saved["status"] == "completed" and saved["injection_status"] == expected
        assert saved["delivery_receipt"] is None
        assert Path(saved["report_path"]).read_text() == "# Already completed"
        assert await db.get_source_submission("research", "research:crashed-report", session_id=session.id) is None
    assert "not replayed" in saved["error"]


@pytest.mark.parametrize("state,stage", [("pending", "failed"), ("running", "unknown"), ("success", "processed"), ("failed", "failed")])
@pytest.mark.parametrize("linked", [False, True])
async def test_restart_links_original_persisted_input_and_its_real_completion(
    rm, mgr, db, tmp_path, monkeypatch, state, stage, linked,
):
    session = await _session(mgr, db)
    report = tmp_path / "saved.md"
    report.write_text("# Original report")
    await db.create_research_job("saved", session.id, "q", "now")
    await db.confirm_research_outcome("saved", "completed", completed_at="then", report_path=str(report))
    await db.admit_client_submission(session.id, "research:research:saved", "digest", "original-input",
        payload={"source": "research", "delivery_id": "research:saved", "content": "Original report", "attachment_ids": []},
        receipt={"accepted": True, "disposition": "accepted"})
    if state == "running":
        await db.claim_client_submission(session.id, "original-input", "original-input", "old-service")
    elif state in {"success", "failed"}:
        await db.append_message(session.id, 0, "system", "result", {"request_id": "original-input", "status": state},
                                terminal_request_id="original-input")
        await db.complete_client_submission(session.id, "original-input", owner="original-input", state="done")
    if linked:
        await db.advance_research_delivery("saved", "original-input", "queued")
        await db.update_research_job("saved", injection_status="pending")  # Prior split-write window.
    await db.recover_client_submissions()
    async def no_dispatch(*args, **kwargs):
        pytest.fail("Observing a committed input cannot submit or wake any session")
    monkeypatch.setattr(mgr, "admit_return", no_dispatch)
    monkeypatch.setattr(mgr, "start_message", no_dispatch)
    monkeypatch.setattr(mgr, "_session_owner", no_dispatch)
    for _ in range(2):
        await rm.recover_interrupted(previous_writers_retired=True)
        row = await db.get_research_job("saved")
        assert row["status"] == "completed" and row["injection_status"] == "delivered"
        assert row["delivery_receipt"]["request_id"] == "original-input"
        assert row["delivery_receipt"]["stage"] == stage
        assert Path(row["report_path"]).read_text() == "# Original report"
    async with db.transaction(write=False) as tx:
        assert await tx.fetch_one("SELECT COUNT(*) FROM client_submissions") == (1,)


async def test_restart_repairs_injection_even_when_confirmed_receipt_is_already_terminal(rm, mgr, db):
    session = await _session(mgr, db)
    await db.create_research_job("done", session.id, "q", "now")
    await db.confirm_research_outcome("done", "completed", completed_at="then", report_path="saved.md")
    receipt = await db.advance_research_delivery("done", "original-input", "processed")
    confirmed = await db.acknowledge_research_delivery("done", "original-input", receipt["version"])
    await db.update_research_job("done", injection_status="pending")
    for _ in range(2):
        await rm.recover_interrupted(previous_writers_retired=True)
        row = await db.get_research_job("done")
        assert row["injection_status"] == "delivered" and row["delivery_receipt"] == confirmed


async def test_failed_source_read_cannot_be_used_as_proof_of_no_admission(rm, mgr, db, monkeypatch):
    from server.knowledge import capture, derive, encode
    session = await _session(mgr, db)
    await db.create_research_job("unreadable", session.id, "q", "now", encode(derive(capture(session, None, prompt="q"), "q")))
    await db.confirm_research_outcome("unreadable", "completed", completed_at="then", report_path="saved.md")
    async def unavailable(*args, **kwargs):
        raise TimeoutError("source unavailable")
    monkeypatch.setattr(db, "get_source_submission", unavailable)
    await rm.recover_interrupted(previous_writers_retired=True)
    row = await db.get_research_job("unreadable")
    assert row["injection_status"] == "unknown" and "source unavailable" in row["error"]


@pytest.mark.asyncio
async def test_shutdown_closes_research_admission_before_awaiting(rm, mgr, db):
    session = await _session(mgr, db)

    rm.begin_shutdown()

    with pytest.raises(rm_mod.ResearchError, match="shutting down") as error:
        await rm.start(session.id, "new research")
    assert error.value.status_code == 503
    await rm.shutdown()


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("revoke", [False, True])
async def test_queued_research_keeps_admitted_choices_and_rechecks_authority(
    rm, mgr, db, monkeypatch, override, revoke,
):
    from server.agent_manager import AgentManager
    from server.crypto import encrypt
    from server.users import UserManager

    session = await _session(mgr, db)
    key = await UserManager(db).data_key_for(session.user_id)
    for identifier in ("original", "replacement"):
        await db.save_credential(identifier, session.backend, identifier, "api_key",
                                 encrypt(identifier, key), "now", user_id=session.user_id)
    agents = AgentManager(db)
    await agents.update_agent(session.agent_id, model="agent-original", credential_id="original")
    if override:
        await mgr.update_session_configuration(session.id, {"expected_backend": session.backend, "expected_configuration_version": session.configuration_version, "model": "session-original"}, session.user_id)
    launched = []

    async def pipeline(question, *, credential, model, authorize_spawn, **kwargs):
        assert not db.configuration_lock.locked()
        await authorize_spawn()
        launched.append((question, model, credential.secret))
        return _fake_report(question)

    async def accept(*args, **kwargs):
        return accepted_receipt()

    monkeypatch.setattr(rm_mod, "run_research", pipeline)
    monkeypatch.setattr(mgr, "start_message", accept)
    rm._job_sem = asyncio.Semaphore(0)
    first = await rm.start(session.id, "old job")
    await agents.update_agent(session.agent_id, model="agent-replacement", credential_id="replacement")
    if override:
        await mgr.update_session_configuration(session.id, {"expected_backend": session.backend, "expected_configuration_version": session.configuration_version, "model": "session-replacement"}, session.user_id)
    if revoke:
        await mgr.delete_credential_binding("original", session.user_id)
    second = await rm.start(session.id, "new job")
    rm._job_sem.release()
    await asyncio.wait_for(rm.wait_for_idle(), 3)

    expected_new = ("new job", "session-replacement" if override else "agent-replacement", "replacement")
    if revoke:
        assert launched == [expected_new]
        failed = await db.get_research_job(first["id"])
        assert failed["status"] == "failed" and "credential" in failed["error"].lower()
    else:
        assert launched == [
            ("old job", "session-original" if override else "agent-original", "original"), expected_new,
        ]
        assert (await db.get_research_job(first["id"]))["status"] == "completed"
    assert (await db.get_research_job(second["id"]))["status"] == "completed"


async def test_research_waiting_for_configuration_cannot_admit_after_shutdown(rm, mgr, db):
    session = await _session(mgr, db)
    async with db.configuration_lock:
        admission = asyncio.create_task(rm.start(session.id, "waiting configuration"))
        await asyncio.sleep(0)
        rm.begin_shutdown()
    with pytest.raises(rm_mod.ResearchError, match="shutting down"):
        await admission
    await rm.shutdown()
    assert not rm.drain_blockers()
    async with db.transaction(write=False) as tx:
        assert await tx.fetch_one("SELECT id FROM research_jobs") is None


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("backend", ["claude-code", "codex"])
@pytest.mark.parametrize("revoke_after_scope", [False, True])
async def test_queued_research_passes_original_choices_to_every_leaf(
    rm, mgr, db, monkeypatch, tmp_path, override, backend, revoke_after_scope, codex_catalog_peer,
):
    from server.agent_manager import AgentManager
    from server.codex_login import codex_home_for
    from server.config import settings
    from server.crypto import encrypt
    from server.harness import RunConfig
    from server.harness import run as run_mod
    from server.users import UserManager
    from tests.harness_profiles import process_profile

    agent = await db.get_system_agent()
    await db.update_agent(agent["id"], backend=backend)
    session = await _session(mgr, db, backend=backend)
    native = get_harness(session.backend).profile
    web_native = get_harness(backend).runtime_profile(RunConfig(transport="exec")) if backend == "codex" else native
    monkeypatch.setattr(settings, "codex_home_dir", str(tmp_path / "credential-homes"))
    which = run_mod._which_with_fallback
    monkeypatch.setattr(run_mod, "_which_with_fallback", lambda binary: sys.executable if binary == "codex" else which(binary))
    key = await UserManager(db).data_key_for(session.user_id)
    for identifier in ("agent-original", "agent-replacement", "session-original", "session-replacement"):
        await db.save_credential(identifier, session.backend, identifier, "api_key", encrypt(identifier, key), "now", user_id=session.user_id)
        if backend == "codex":
            home = Path(codex_home_for(identifier))
            home.mkdir(parents=True)
            (home / "auth.json").write_text('{"OPENAI_API_KEY":"controlled-offline-auth"}')
    agents = AgentManager(db)
    await agents.update_agent(session.agent_id, backend=backend, model="agent-original", reasoning_effort="high",
                              service_tier="fast" if backend == "codex" else None, credential_id="agent-original")
    if override:
        await mgr.update_session_configuration(session.id, {
            "expected_backend": session.backend, "expected_configuration_version": session.configuration_version,
            "model": "session-original", "reasoning_effort": "medium", "credential_id": "session-original",
            "service_tier": "default" if backend == "codex" else None,
        }, session.user_id)
    rendered, spawned = [], []
    spawn = asyncio.create_subprocess_exec

    async def observe_spawn(*args, **kwargs):
        spawned.append(Path(kwargs["cwd"]).parent.name)
        return await spawn(*args, **kwargs)

    def reason_argv(context):
        assert native.oneshot is not None
        argv, kwargs = native.oneshot.build_argv(context, None)
        rendered.append(("reason", context, argv, kwargs["env"]))
        return [sys.executable, "-c", 'print(\'["one angle"]\')'], {"cwd": context.working_dir}

    def web_argv(context):
        if not context.web_research:
            return native.build_turn_argv(context)  # Pure validation of saved Agent configuration.
        argv, kwargs = web_native.build_turn_argv(context)
        rendered.append(("web", context, argv, kwargs["env"]))
        records = ([{"type": "thread.started", "thread_id": "research-leaf"},
                    {"type": "item.completed", "item": {"id": "answer", "type": "agent_message", "text": "[]"}},
                    {"type": "turn.completed", "usage": {}}] if backend == "codex" else
                   [{"type": "result", "subtype": "success", "result": "[]"}])
        program = "\n".join(f"print({json.dumps(json.dumps(record))}, flush=True)" for record in records)
        return [sys.executable, "-c", program], {"cwd": context.working_dir}

    profile = process_profile(web_native, binary=sys.executable,
        discover_model_settings=native.discover_model_settings,
        oneshot=OneshotAdapter.strict(reason_argv, str), build_turn_argv=web_argv,
        activity_observer=None, prepare_resume=None,
        select_transport=(lambda profile, transport: profile) if backend == "codex" else None)
    monkeypatch.setitem(_REGISTRY, backend, Harness(profile))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)

    async def accept(*args, **kwargs):
        return accepted_receipt()

    monkeypatch.setattr(mgr, "start_message", accept)
    rm._job_sem = asyncio.Semaphore(0)
    first = await rm.start(session.id, "old job")
    await agents.update_agent(session.agent_id, model="agent-replacement", reasoning_effort="low",
                              service_tier="default" if backend == "codex" else None, credential_id="agent-replacement")
    if override:
        await mgr.update_session_configuration(session.id, {
            "expected_backend": session.backend, "expected_configuration_version": session.configuration_version,
            "model": "session-replacement", "reasoning_effort": "high", "credential_id": "session-replacement",
            "service_tier": "fast" if backend == "codex" else None,
        }, session.user_id)
    second = await rm.start(session.id, "new job")

    async def revoke_at_search(event):
        if revoke_after_scope and event.get("research_id") == first["id"] and event.get("phase") == "search":
            await db.update_credential("session-original" if override else "agent-original", needs_reconnect=True)

    mgr.on_broadcast("revoke-research-after-scope", revoke_at_search)
    rm._job_sem.release()
    await asyncio.wait_for(rm.wait_for_idle(), 8)
    for job, selection, effort in (
        (first, "session-original" if override else "agent-original", "medium" if override else "high"),
        (second, "session-replacement" if override else "agent-replacement", "high" if override else "low"),
    ):
        leaves = [entry for entry in rendered if Path(entry[1].working_dir).parent.name == job["id"]]
        assert {entry[0] for entry in leaves} == {"web", "reason"}
        tier = ("default" if override else "fast") if job is first else ("fast" if override else "default")
        for kind, context, argv, env in leaves:
            assert (context.model, context.reasoning_effort, context.service_tier) == (selection, effort, tier if backend == "codex" else None)
            if backend == "codex":
                assert context.credential.home_dir == codex_home_for(selection) and env["CODEX_HOME"] == codex_home_for(selection)
                if kind == "web":
                    assert argv[argv.index("-m") + 1] == selection
                    assert f'model_reasoning_effort="{effort}"' in argv and f'service_tier="{tier}"' in argv
                else:
                    assert argv[argv.index("--model") + 1] == selection
                    assert argv[argv.index("--effort") + 1] == effort and argv[argv.index("--tier") + 1] == tier
            else:
                assert context.credential.secret == selection and env["ANTHROPIC_API_KEY"] == selection
                assert argv[argv.index("--model") + 1] == selection
                assert argv[argv.index("--effort") + 1] == effort and env["CLAUDE_CODE_EFFORT_LEVEL"] == effort
            if kind == "web":
                assert context.memory_dir is None and context.mcp_servers == [] and context.web_research
                assert context.working_dir != session.working_dir
        refused = revoke_after_scope and job is first
        assert (await db.get_research_job(job["id"]))["status"] == ("failed" if refused else "completed")
        assert spawned.count(job["id"]) == (1 if refused else 3)


_PUBLISH_CLI_PID = (
    "import os, pathlib, sys, time; "
    "path = pathlib.Path(sys.argv[1]); pending = path.with_suffix('.pending'); "
    "pending.write_text(str(os.getpid())); pending.replace(path); "
)


def _blocking_research_cli(monkeypatch, tmp_path: Path, *, stage: str) -> Path:
    """Install a synthetic provider at the actual subprocess boundary."""
    pid_file = tmp_path / "research-cli.pid"
    block = _PUBLISH_CLI_PID + "time.sleep(60)"
    original = get_harness("claude-code").profile
    profile = replace(
        original,
        binary=sys.executable,
        oneshot=OneshotAdapter.strict(lambda ctx: (
            [sys.executable, "-c", block, str(pid_file)]
            if stage == "reason"
            else [sys.executable, "-c", 'print(\'["one angle"]\')'],
            {"cwd": ctx.working_dir},
        ), lambda output: output),
        build_turn_argv=lambda ctx: (
            [sys.executable, "-c", block, str(pid_file)],
            {"cwd": ctx.working_dir},
        ),
    )
    monkeypatch.setitem(_REGISTRY, "claude-code", Harness(profile))
    return pid_file


def _completed_research_cli(monkeypatch) -> None:
    original = get_harness("claude-code").profile
    profile = replace(
        original, binary=sys.executable,
        oneshot=OneshotAdapter.strict(lambda ctx: (
            [sys.executable, "-c", 'print(\'["one angle"]\')'], {"cwd": ctx.working_dir},
        ), lambda output: output),
        build_turn_argv=lambda ctx: (
            [sys.executable, "-c", 'print(\'{"type":"result","subtype":"success","result":"[]"}\')'],
            {"cwd": ctx.working_dir},
        ),
    )
    monkeypatch.setitem(_REGISTRY, "claude-code", Harness(profile))


@pytest.mark.parametrize("boundary", ["root", "cwd"])
@pytest.mark.parametrize("error_number", [errno.ENOSPC, errno.EACCES])
async def test_scratch_preparation_failure_retires_without_starting_a_leaf(
    rm, mgr, db, monkeypatch, boundary, error_number,
):
    session = await _session(mgr, db)
    _completed_research_cli(monkeypatch)
    root = rm_mod.paths_for(session.user_id).research
    make_dirs = os.makedirs
    spawn = asyncio.create_subprocess_exec
    started = []

    def refuse_scratch(path, *args, **kwargs):
        target = Path(path)
        matches = target == root if boundary == "root" else root in target.parents and target.name == "cwd"
        if matches:
            raise OSError(error_number, "controlled scratch preparation refusal", str(target))
        return make_dirs(path, *args, **kwargs)

    async def observe_spawn(*args, **kwargs):
        started.append(args)
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(os, "makedirs", refuse_scratch)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)
    job = await rm.start(session.id, "A scratch directory cannot be prepared")
    await asyncio.wait_for(rm.wait_for_idle(), 3)
    row = await db.get_research_job(job["id"])
    assert row["status"] == "failed"
    assert "prepare research scratch directory" in row["error"].lower()
    assert "controlled scratch preparation refusal" in row["error"]
    assert started == []
    assert job["id"] not in rm._jobs
    assert not rm.drain_blockers()
    await rm.shutdown()


@pytest.mark.parametrize("winner", ["failed", "cancelled"])
async def test_cancellation_and_scratch_failure_select_one_original_outcome(rm, mgr, db, monkeypatch, winner):
    session = await _session(mgr, db)
    _completed_research_cli(monkeypatch)
    root = rm_mod.paths_for(session.user_id).research
    make_dirs = os.makedirs
    confirm = db.confirm_research_outcome
    entered, release = asyncio.Event(), asyncio.Event()
    published = []

    def refuse_scratch(path, *args, **kwargs):
        if Path(path) == root:
            raise OSError(errno.ENOSPC, "scratch failure competing with cancellation")
        return make_dirs(path, *args, **kwargs)

    async def gate_failure(job_id, status, **kwargs):
        if status == "failed" and winner == "cancelled":
            entered.set()
            await release.wait()
        outcome = await confirm(job_id, status, **kwargs)
        if status == "failed" and winner == "failed":
            entered.set()
            await release.wait()
        return outcome

    async def observe(event):
        if event["type"] == "research_failed":
            published.append(event)

    monkeypatch.setattr(os, "makedirs", refuse_scratch)
    monkeypatch.setattr(db, "confirm_research_outcome", gate_failure)
    mgr.on_broadcast("scratch-outcome-race", observe)
    job = await rm.start(session.id, "Preserve the original failed or cancelled decision")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        selected = await rm.cancel(job["id"])
        assert selected["status"] == winner
        release.set()
        await asyncio.wait_for(rm.wait_for_idle(), 3)
        final = await db.get_research_job(job["id"])
        assert final["id"] == job["id"] and final["status"] == winner
        assert final["completed_at"] == selected["completed_at"]
        assert [(event["research_id"], event["status"]) for event in published] == [(job["id"], winner)]
        assert job["id"] not in rm._jobs
        assert not rm.drain_blockers()
    finally:
        release.set()
        await rm.shutdown()


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
async def test_unknown_pipeline_failure_after_scratch_keeps_its_original_owner(rm, mgr, db, monkeypatch, error_type):
    session = await _session(mgr, db)
    _completed_research_cli(monkeypatch)
    failure = error_type("Unclassified pipeline failure after scratch preparation")

    def refuse_oneshot(context):
        raise failure

    harness = get_harness(session.backend)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, oneshot=oneshot_with_builder(harness.profile, refuse_oneshot)))
    job = await rm.start(session.id, "Do not reinterpret an unknown pipeline failure as preparation")
    with pytest.raises(error_type) as error:
        await asyncio.wait_for(rm.wait_for_idle(), 3)
    assert error.value is failure
    assert (rm_mod.paths_for(session.user_id).research / job["id"] / "cwd").is_dir()
    assert (await db.get_research_job(job["id"]))["status"] == "failed"
    assert rm._task(job["id"]) is not None and rm.drain_blockers()
    with pytest.raises(error_type) as shutdown_error:
        await rm.shutdown()
    assert shutdown_error.value is failure


async def _cli_pid(pid_file: Path) -> int:
    async with asyncio.timeout(5):
        while not pid_file.exists():
            await asyncio.sleep(0.01)
    return int(pid_file.read_text())


@pytest.mark.parametrize("stage", ["reason", "web"])
async def test_cancelled_http_waiter_still_retires_original_research_cli(
    rm, mgr, db, monkeypatch, tmp_path, stage, short_process_shutdown,
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from server.deps import get_session_manager
    from server.routers import research
    from server.users import UserManager

    pid_file = _blocking_research_cli(monkeypatch, tmp_path, stage=stage)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "HTTP cancellation owns the original leaf")
    pid = await _cli_pid(pid_file)
    pipeline = rm._task(job["id"])
    app = FastAPI()
    app.include_router(research.router)
    app.dependency_overrides[get_session_manager] = lambda: mgr
    monkeypatch.setattr(research, "research_manager", rm)
    token = await UserManager(db).issue_token(session.user_id)
    entered, release = asyncio.Event(), asyncio.Event()
    execute = db.conn._execute

    async def after_sql(function, *args, **kwargs):
        result = await execute(function, *args, **kwargs)
        if args and isinstance(args[0], str) and args[0].startswith("UPDATE research_jobs SET status=") and not entered.is_set():
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(db.conn, "_execute", after_sql)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"}) as api:
        url = f"/api/sessions/{session.id}/research/{job['id']}"
        waiter = asyncio.create_task(api.post(f"{url}/cancel"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            waiter.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            repeated = await api.post(f"{url}/cancel")
            assert repeated.status_code == 200 and repeated.json()["status"] == "cancelled"
            await asyncio.wait_for(rm.wait_for_idle(), 5)
            assert pipeline.done() and not rm.drain_blockers()
            assert (await api.get(url)).json()["status"] == "cancelled"
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert int(pid_file.read_text()) == pid, "Cancellation must not start a replacement leaf"
        finally:
            release.set()
            await asyncio.gather(waiter, return_exceptions=True)
            await rm.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["reason", "web"])
async def test_research_shutdown_interrupts_job_after_cli_retires(
    rm, mgr, db, monkeypatch, tmp_path, stage, short_process_shutdown
):
    pid_file = _blocking_research_cli(monkeypatch, tmp_path, stage=stage)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "research before shutdown")
    pid = await _cli_pid(pid_file)

    try:
        rm.begin_shutdown()
        await rm.shutdown()

        final = await db.get_research_job(job["id"])
        assert final["status"] == "interrupted"
        assert final["injection_status"] == "pending"
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        await rm.shutdown()


@pytest.mark.asyncio
async def test_research_shutdown_owns_job_while_start_notification_is_pending(
    rm, mgr, db, monkeypatch, tmp_path
):
    pid_file = _blocking_research_cli(monkeypatch, tmp_path, stage="reason")
    session = await _session(mgr, db)
    notifying = asyncio.Event()
    release = asyncio.Event()
    jobs = []

    async def slow_started(event):
        if event["type"] == "research_started":
            jobs.append(event["research_id"])
            notifying.set()
            await release.wait()

    mgr.on_broadcast("slow-research-start", slow_started)
    admission = asyncio.create_task(rm.start(session.id, "pending notification"))
    try:
        await asyncio.wait_for(notifying.wait(), timeout=5)
        rm.begin_shutdown()
        await rm.shutdown()

        assert (await db.get_research_job(jobs[0]))["status"] == "interrupted"
        with pytest.raises(rm_mod.ResearchError, match="shutting down"):
            await admission
        assert not pid_file.exists()
    finally:
        release.set()
        admission.cancel()
        await asyncio.gather(admission, return_exceptions=True)
        await rm.shutdown()


@pytest.mark.asyncio
async def test_research_shutdown_reports_selected_result_recording_failure(
    rm, mgr, db, monkeypatch
):
    _completed_research_cli(monkeypatch)
    await db.conn.executescript("""
        CREATE TRIGGER reject_completed_report BEFORE UPDATE OF status ON research_jobs
        WHEN NEW.status = 'completed'
        BEGIN SELECT RAISE(ABORT, 'selected report write rejected'); END;
    """)
    selected = asyncio.Event()

    async def done_progress(event):
        if event["type"] == "research_progress" and event["phase"] == "done":
            selected.set()

    mgr.on_broadcast("selected-research-result", done_progress)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "complete research")
    await asyncio.wait_for(selected.wait(), timeout=5)

    with pytest.raises(Exception, match="selected report write rejected"):
        await rm.shutdown()
    final = await db.get_research_job(job["id"])
    assert final["status"] == "running"
    assert final["injection_status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_before_shutdown", [False, True])
async def test_research_shutdown_reports_web_cli_retirement_failure(
    rm, mgr, db, monkeypatch, tmp_path, cancel_before_shutdown, short_process_shutdown
):
    pid_file = _blocking_research_cli(monkeypatch, tmp_path, stage="web")
    session = await _session(mgr, db)
    job = await rm.start(session.id, "web research")
    original = rm._task(job["id"])
    pid = await _cli_pid(pid_file)
    killpg = os.killpg

    def failing_signal(group, sig):
        if group == pid:
            raise OSError("web CLI retirement unconfirmed")
        return killpg(group, sig)

    monkeypatch.setattr(os, "killpg", failing_signal)
    try:
        if cancel_before_shutdown:
            owner = rm._task(job["id"])
            await rm.cancel(job["id"])
            await asyncio.gather(owner, return_exceptions=True)
        with pytest.raises(Exception) as error:
            await rm.shutdown()
        assert "web CLI retirement unconfirmed" in "".join(traceback.format_exception(error.value))
        assert (await db.get_research_job(job["id"]))["status"] == (
            "cancelled" if cancel_before_shutdown else "running"
        )
        assert rm._task(job["id"]) is original
        assert rm.drain_blockers()
        with pytest.raises(Exception) as idle_error:
            await rm.wait_for_idle()
        assert "Web leaf execution retirement is unconfirmed" in "".join(traceback.format_exception(idle_error.value))
    finally:
        monkeypatch.setattr(os, "killpg", killpg)
        try:
            killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        async with asyncio.timeout(5):
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_research_shutdown_preserves_selected_completion_with_closed_delivery(
    rm, mgr, db, monkeypatch
):
    _completed_research_cli(monkeypatch)
    selected = asyncio.Event()

    async def done_progress(event):
        if event["type"] == "research_progress" and event["phase"] == "done":
            selected.set()

    mgr.on_broadcast("selected-completion", done_progress)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "selected report")
    await asyncio.wait_for(selected.wait(), timeout=5)
    mgr.close_admission()

    await rm.shutdown()

    final = await db.get_research_job(job["id"])
    assert final["status"] == "completed"
    assert final["injection_status"] == "failed"
    assert final["error"] == "delivery suppressed: session admission is closed"
    assert Path(final["report_path"]).read_text().strip().endswith('["one angle"]')
    assert "Evidence and gaps" in Path(final["report_path"]).read_text()


@pytest.mark.asyncio
async def test_research_shutdown_preserves_user_cancellation(
    rm, mgr, db, monkeypatch, tmp_path
):
    pid_file = _blocking_research_cli(monkeypatch, tmp_path, stage="reason")
    session = await _session(mgr, db)
    job = await rm.start(session.id, "cancelled by user")
    pid = await _cli_pid(pid_file)
    await rm.cancel(job["id"])

    await rm.shutdown()

    final = await db.get_research_job(job["id"])
    assert final["status"] == "cancelled"
    assert final["error"] == "cancelled by user"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.parametrize(("stage", "recording_failure"), [("reason", False), ("web", False), ("web", True)])
async def test_permanent_session_delete_confirms_original_research_leaf_exit(
    rm, mgr, db, monkeypatch, tmp_path, stage, recording_failure,
):
    monkeypatch.setattr("server.research.research_manager", rm)
    pid_file = _blocking_research_cli(monkeypatch, tmp_path, stage=stage)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "Delete with an active research leaf")
    try:
        pid = await _cli_pid(pid_file)
        if recording_failure:
            confirm = db.confirm_research_outcome

            async def fail_cancelled_outcome(job_id, status, **kwargs):
                if status == "cancelled":
                    raise OSError("Transient Research recording failure")
                return await confirm(job_id, status, **kwargs)

            with monkeypatch.context() as fault:
                fault.setattr(db, "confirm_research_outcome", fail_cancelled_outcome)
                with pytest.raises(OSError, match="Transient Research recording failure"):
                    await asyncio.wait_for(mgr.delete_session(session.id), 5)
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            assert mgr.get_session(session.id) is session
            assert (await db.get_research_job(job["id"]))["status"] == "running"
        assert await asyncio.wait_for(mgr.delete_session(session.id), 5)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert await db.get_research_job(job["id"]) is None
        assert not rm.drain_blockers()
    finally:
        await rm.shutdown()


@pytest.mark.asyncio
async def test_research_shutdown_timeout_keeps_pending_cleanup_for_later_join(
    rm, mgr, db, monkeypatch, tmp_path
):
    pid_file = _blocking_research_cli(monkeypatch, tmp_path, stage="reason")
    cleaning = asyncio.Event()
    release = asyncio.Event()

    async def slow_interruption(event):
        if event["type"] == "research_failed" and event["status"] == "interrupted":
            cleaning.set()
            await release.wait()

    mgr.on_broadcast("slow-interruption", slow_interruption)
    session = await _session(mgr, db)
    job = await rm.start(session.id, "slow cleanup")
    retry = None
    try:
        await _cli_pid(pid_file)
        rm.begin_shutdown()
        await asyncio.wait_for(cleaning.wait(), timeout=3)
        with pytest.raises(TimeoutError, match=job["id"]):
            await rm.shutdown(timeout=0)
        retry = asyncio.create_task(rm.shutdown())
        await asyncio.sleep(0)
        assert not retry.done()

        release.set()
        await retry
        assert (await db.get_research_job(job["id"]))["status"] == "interrupted"
    finally:
        release.set()
        if retry is not None:
            await retry
        else:
            await rm.shutdown()


@pytest.mark.asyncio
async def test_research_shutdown_joins_every_parallel_web_cli_retirement(
    rm, mgr, db, monkeypatch, tmp_path, short_process_shutdown
):
    original = get_harness("claude-code").profile
    script = _PUBLISH_CLI_PID + "sys.stdin.read() if sys.argv[2] == 'fast' else time.sleep(60)"

    def web_argv(context):
        angle = "slow" if "ANGLE: slow\n" in context.prompt else "fast"
        return (
            [sys.executable, "-c", script, str(tmp_path / f"{angle}.pid"), angle],
            {"cwd": context.working_dir},
        )

    profile = replace(
        original, binary=sys.executable,
        oneshot=OneshotAdapter.strict(lambda context: (
            [sys.executable, "-c", 'print(\'["fast", "slow"]\')'],
            {"cwd": context.working_dir},
        ), lambda output: output),
        build_turn_argv=web_argv,
    )
    monkeypatch.setitem(_REGISTRY, "claude-code", Harness(profile))
    session = await _session(mgr, db)
    job = await rm.start(session.id, "parallel research")
    pids = [await _cli_pid(tmp_path / f"{angle}.pid") for angle in ("fast", "slow")]
    try:
        await rm.shutdown()

        assert (await db.get_research_job(job["id"]))["status"] == "interrupted"
        for pid in pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        for pid in pids:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        async with asyncio.timeout(5):
            for pid in pids:
                while True:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    await asyncio.sleep(0.01)


class TestResearchLivesUnderItsOwner:
    """A job's scratch cwd and report are the user's data (multi-tenancy.md §6).

    They used to go to a hardcoded `~/.octopus/research` — which pooled every
    account's research in one directory no confinement check covers, and which
    an ordinary test run wrote into on whatever box it ran on.
    """

    def test_each_account_researches_in_its_own_directory(self, tmp_path, monkeypatch):
        from server.config import settings
        from server.research.manager import _research_dir

        monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
        one, two = _research_dir("u1"), _research_dir("u2")
        assert one != two
        assert not one.startswith(two) and not two.startswith(one)
        assert os.path.isdir(one) and os.path.isdir(two)

    def test_before_accounts_it_is_where_it_has_always_been(self, tmp_path, monkeypatch):
        from server.config import settings
        from server.research.manager import _research_dir

        monkeypatch.setattr(settings, "research_dir", str(tmp_path / "legacy"))
        assert _research_dir(None) == str(tmp_path / "legacy")
