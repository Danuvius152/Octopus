"""Dispatch behavior through the public session APIs and harness boundary."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from server import monitor
from server.agent_manager import AgentManager
from server.database import Database
from server.deps import get_session_manager
from server.harness import HarnessEvent
from server.routers.sessions import router
from server.session_manager import ForkError, SessionManager
from tests.accounts import create_account
from tests.fake_run import FakeRunBase, model_run_factory
from tests.request_metrics import lose_withdrawal_confirmation
from tests.request_metrics import outcomes as outcomes


@pytest.fixture
async def dispatch(monkeypatch, request, tmp_path):
    manager = SessionManager()
    database = Database(":memory:")
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], "Dispatch")
    started: asyncio.Queue[str] = asyncio.Queue()
    holds = {name: asyncio.Event() for name in ("first", "correction held")}
    holds.update({"frame entered": asyncio.Event(), "frame": asyncio.Event()})
    holds.update({"stop entered": asyncio.Event(), "stop": asyncio.Event(), "stop calls": []})
    holds["resume ids"] = []
    holds["stop"].set()

    class Run(FakeRunBase):
        reusable = bool(getattr(request, "param", False))
        can_steer = bool(getattr(request, "param", False))

        def __init__(self):
            super().__init__()
            self.input_ready = asyncio.Event()
            self.prompt = ""

        def prepare_turn_stream(self):
            super().prepare_turn_stream()
            self.input_ready.clear()

        async def _start(self, prompt, *args, **kwargs):
            self.prompt = prompt
            holds["resume ids"].append(args[1] if len(args) > 1 else kwargs.get("resume_id"))
            self.input_ready.set()

        async def _write_turn_input(self, prompt):
            self.prompt = prompt
            holds["resume ids"].append("context")
            self.input_ready.set()

        async def send_input(self, prompt):
            holds["frame entered"].set()
            await holds["frame"].wait()

        async def _stream(self):
            await self.input_ready.wait()
            started.put_nowait(self.prompt)
            yield HarnessEvent(type="session_started", session_id="context")
            if self.prompt in holds:
                await holds[self.prompt].wait()
            yield HarnessEvent(type="result", session_id="context", is_error=False)

        async def _stop_process(self):
            holds["stop calls"].append(self.prompt)
            holds["stop entered"].set()
            await holds["stop"].wait()

        async def interrupt(self):
            pass

    monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *a, **k: Run()))
    try:
        yield manager, session, started, holds
    finally:
        for hold in holds.values():
            if isinstance(hold, asyncio.Event):
                hold.set()
        await database.close()


async def test_commit_is_visible_before_midnight_projection_and_owner_failure(dispatch, outcomes, monkeypatch, tmp_path):
    from server.monitor import query
    from server.sessions import owner_runtime

    manager, session, _, _ = dispatch
    store = monitor.MetricsStore(str(tmp_path / "metrics.db"))
    await store.initialize()
    monkeypatch.setattr(monitor, "monitor", store)
    chosen = datetime.now(UTC).replace(hour=23, minute=59, second=59, microsecond=0)
    committed, blocked, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    record, project = manager.db.record_terminal, manager.db.message_sequence_state

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return chosen + timedelta(seconds=30 if committed.is_set() else 0)

    async def commit(**proposal):
        assert not outcomes
        result = await record(**proposal)
        committed.set()
        return result

    async def project_after_midnight(*args):
        if committed.is_set():
            blocked.set()
            await release.wait()
            raise RuntimeError("projection lost")
        return await project(*args)

    monkeypatch.setattr(owner_runtime, "datetime", Clock)
    monkeypatch.setattr(manager.db, "record_terminal", commit)
    monkeypatch.setattr(manager.db, "message_sequence_state", project_after_midnight)
    try:
        receipt = await manager.start_message(session.id, "once")
        await asyncio.wait_for(blocked.wait(), 3)
        assert manager.dispatch_health().active == 1
        await store.drain()
        start = chosen.timestamp()
        row, = await query.request_summary(store.conn, start, start + 1)
        assert row["success"] == row["timed"] == 1 and row["p95_ms"] < 3000
        assert not await query.request_summary(store.conn, start - 1, start)
        release.set()
        assert (await asyncio.wait_for(receipt.wait(), 2)).recording_state == "committed"
        assert [r.outcome for r in outcomes] == ["success"]
    finally:
        release.set()
        await manager.drain_turns()
        await store.stop()


async def test_conflicting_terminal_counts_only_original_commit(dispatch, outcomes, monkeypatch):
    manager, session, started, _ = dispatch
    record = manager.db.record_terminal
    original_time = datetime(2026, 10, 14, 23, 59, 59, tzinfo=UTC)

    async def conflict(**proposal):
        original = {**proposal["content"], "status": "interrupted"}
        await record(**{**proposal, "content": original, "is_error": True, "created_at": original_time.isoformat()})
        return await record(**proposal)

    monkeypatch.setattr(manager.db, "record_terminal", conflict)
    receipt = await manager.start_message(session.id, "single execution")
    completion = await asyncio.wait_for(receipt.wait(), 2)
    assert completion.state == "recording_failed"
    assert started.get_nowait() == "single execution" and started.empty()
    observed, = outcomes
    assert (observed.session_id, observed.request_id) == (session.id, receipt.request_id)
    assert observed.outcome == "interrupted" and observed.duration_ms is None
    assert observed.time_basis == "selected" and observed.completed_at == original_time.timestamp()


async def test_sqlite_rejection_is_definite_even_when_owner_exits(dispatch, outcomes):
    manager, session, started, _ = dispatch
    async with manager.db.transaction(write=True) as tx:
        await tx.execute("CREATE TRIGGER reject_terminal BEFORE INSERT ON messages "
                         "WHEN NEW.terminal_request_id IS NOT NULL BEGIN SELECT RAISE(ABORT, 'refused'); END")
    receipt = await manager.start_message(session.id, "refused")
    assert (await asyncio.wait_for(receipt.wait(), 3)).state == "unavailable"
    await manager.drain_turns()
    assert await manager.db.get_committed_terminal(session.id, receipt.request_id) is None
    assert started.get_nowait() == "refused" and started.empty()
    assert [(r.request_id, r.outcome) for r in outcomes] == [(receipt.request_id, "record_failed")]


@pytest.mark.parametrize("proof", ["different", "lost", "rejected", "original"])
async def test_owner_loss_counts_final_terminal_evidence_once(dispatch, outcomes, monkeypatch, proof):
    from server.db.base import DatabaseBusy

    manager, session, _, _ = dispatch
    record, read = manager.db.record_terminal, manager.db.get_terminal_record
    previous = datetime(2026, 10, 14, 23, 59, 59, tzinfo=UTC)
    reads = []

    async def lose_ack(**proposal):
        if proof == "rejected":
            return await record(**{**proposal, "answer_promotions": {1: {}}})
        if proof == "different":
            proposal.update(created_at=previous.isoformat(), content={**proposal["content"], "status": "failed"})
        if proof != "lost":
            await record(**proposal)
        raise RuntimeError("lost confirmation")

    async def recover(*args, **kwargs):
        reads.append(kwargs["lock_timeout"])
        if len(reads) == 1 or proof == "lost":
            raise DatabaseBusy("busy")
        return await read(*args, **kwargs)

    async def fail_receipt(*args, **kwargs):
        raise RuntimeError("failed after definite rejection")

    monkeypatch.setattr(manager.db, "record_terminal", lose_ack)
    monkeypatch.setattr(manager.db, "get_terminal_record", recover)
    if proof == "rejected":
        monkeypatch.setattr(manager.db, "complete_client_submission", fail_receipt)
    receipt = await manager.start_message(session.id, "one")
    completion = await asyncio.wait_for(receipt.wait(), 3)
    await manager.drain_turns()
    assert completion.state == ("unavailable" if proof in {"lost", "rejected"} else "completed")
    assert len(reads) == (0 if proof == "rejected" else 2)
    observed, = outcomes
    assert observed.outcome == {"lost": "unconfirmed", "rejected": "record_failed",
                                "different": "failure", "original": "success"}[proof]
    assert observed.time_basis == "selected"
    if proof == "different":
        assert observed.completed_at == previous.timestamp() and observed.backend is None and observed.duration_ms is None
    if proof == "original":
        assert observed.duration_ms is not None and observed.backend == session.backend


@pytest.mark.parametrize("failed", [False, True])
async def test_released_account_slot_progresses_all_queued_sessions(dispatch, monkeypatch, failed):
    from server.config import settings
    from tests.session_runtime import fail_destination_owner

    manager, active, started, holds = dispatch
    monkeypatch.setattr(settings, "max_concurrent_turns_per_user", 1)
    waiting = [await manager.create_session(active.agent_id, f"waiter-{i}") for i in range(3)]
    await manager.start_message(active.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    receipts = [await manager.start_message(s.id, s.name, source="bg") for s in waiting]
    assert all(receipt.accepted for receipt in receipts)
    assert started.empty()
    if failed:
        owner = await fail_destination_owner(manager, active, monkeypatch)
        await owner.join_failed_cleanup()
        assert await manager.delete_session(active.id)
    else:
        holds["first"].set()
    async with asyncio.timeout(4):
        await asyncio.gather(*(receipt.wait() for receipt in receipts))
    assert sorted(started.get_nowait() for _ in receipts) == [s.name for s in waiting]
    assert started.empty()


@pytest.mark.parametrize("dispatch", [True], indirect=True)
async def test_last_held_backend_exit_releases_slot_for_paused_priority(dispatch, monkeypatch):
    from server.config import settings
    from server.sessions.runtime_types import QuotaExceeded

    manager, active, started, holds = dispatch
    monkeypatch.setattr(settings, "max_concurrent_turns_per_user", 1)
    monkeypatch.setattr("server.sessions.processes._HELD_PROCESS_IDLE_SECONDS", 0)
    paused = await manager.create_session(active.agent_id, "Paused")
    warm = await manager.start_message(active.id, "warm")
    assert await asyncio.wait_for(started.get(), 2) == "warm"
    await asyncio.wait_for(warm.wait(), 2)
    await manager.await_session_execution(active.id, timeout=2)
    await manager.interrupt(paused.id)
    blocked = await manager.start_message(paused.id, "ordinary", source="bg")
    current = await manager.start_message(paused.id, "correction held")
    assert await asyncio.wait_for(started.get(), 2) == "correction held"
    priority = await manager.start_message(paused.id, "priority")
    waiting = asyncio.Event()
    check = manager._check_turn_quota

    def observe_quota(session):
        try:
            check(session)
        except QuotaExceeded:
            if session is paused:
                waiting.set()
            raise

    monkeypatch.setattr(manager, "_check_turn_quota", observe_quota)
    holds["stop"].clear()
    reaper = asyncio.create_task(manager.reap_held_processes())
    try:
        await asyncio.wait_for(holds["stop entered"].wait(), 2)
        assert holds["stop calls"] == ["warm"]
        holds["correction held"].set()
        await asyncio.wait_for(current.wait(), 2)
        await asyncio.wait_for(waiting.wait(), 2)
        assert manager.session_is_executing(active) and not manager.session_is_executing(paused)
        assert manager.dispatch_health().waiting == 1
        assert started.empty()
    finally:
        holds["stop"].set()
        await asyncio.wait_for(reaper, 2)
    assert await asyncio.wait_for(started.get(), 2) == "priority"
    assert (await asyncio.wait_for(priority.wait(), 2)).outcome.status == "success"
    snapshot = manager.dispatch_snapshot(paused.id)
    assert snapshot["paused"] and [item["request_id"] for item in snapshot["items"]] == [blocked.request_id]
    assert await manager.cancel_request(paused.id, blocked.request_id)
    await manager.drain_turns()


async def test_dispatch_health_counts_messages_and_blocked_sessions_separately(dispatch, monkeypatch):
    from server.config import settings

    manager, active, started, holds = dispatch
    monkeypatch.setattr(settings, "max_concurrent_turns_per_user", 2)
    paused = await manager.create_session(active.agent_id, "paused")
    empty = await manager.create_session(active.agent_id, "empty")
    await manager.interrupt(empty.id)
    await manager.interrupt(paused.id)
    await manager.start_message(active.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    await manager.start_message(active.id, "waiting one")
    await manager.start_message(active.id, "waiting two")
    await manager.start_message(paused.id, "blocked one", source="bg")
    await manager.start_message(paused.id, "blocked two", source="bg")
    correction = await manager.start_message(paused.id, "correction held")
    assert await asyncio.wait_for(started.get(), 2) == "correction held"
    await manager.start_message(paused.id, "priority")
    monkeypatch.setattr(settings, "max_concurrent_turns_per_user", 1)
    holds["correction held"].set()
    await asyncio.wait_for(correction.wait(), 2)
    health = manager.dispatch_health()
    assert (health.active, health.waiting, health.paused) == (1, 3, 1)
    await manager.interrupt(active.id)
    holds["first"].set()
    await manager.drain_turns()


async def test_archive_waits_for_committed_correction_after_lost_receipt(dispatch, monkeypatch):
    from server.sessions.owner import SessionOwnerUnavailable

    manager, session, started, _ = dispatch
    admit, read = manager.db.admit_client_submission, manager.db.ended_queue_inputs
    reviewing, release = asyncio.Event(), asyncio.Event()

    async def lose_receipt(*args, **kwargs):
        await admit(*args, **kwargs)
        raise asyncio.CancelledError

    async def hold_review(*args):
        reviewing.set()
        await release.wait()
        return await read(*args)

    def revoked():
        raise PermissionError("The superseded archive must skip its permission check")

    async def authorize():
        assert not manager.dispatch_snapshot(session.id)["items"]
        release.set()
        return revoked

    monkeypatch.setattr(manager.db, "admit_client_submission", lose_receipt)
    monkeypatch.setattr(manager.db, "ended_queue_inputs", hold_review)
    try:
        with pytest.raises(SessionOwnerUnavailable):
            await manager.start_message(session.id, "Correction", request_id="later")
        await asyncio.wait_for(reviewing.wait(), 2)
        assert await manager.archive_session(
            session.id, replace=False, only_request_id="original", authorize=authorize,
        ) is None
    finally:
        release.set()
    assert not (await manager.db.get_session_binding(session.id))["archived"]
    assert (await manager.db.get_submission_for_request(session.id, "later"))["execution_state"] == "pending"
    assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == ["later"]
    assert started.empty()


async def test_dispatch_health_during_failed_owner_retirement(dispatch, monkeypatch, outcomes):
    manager, session, started, holds = dispatch
    await manager.interrupt(session.id)
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    await manager.start_message(session.id, "paused", source="bg")
    await manager.start_message(session.id, "priority")
    owner = manager._session_owners[id(session)]
    entered, release = asyncio.Event(), asyncio.Event()
    read = manager.db.ended_queue_inputs

    async def block_review(*args):
        entered.set()
        await release.wait()
        return await read(*args)

    monkeypatch.setattr(manager.db, "ended_queue_inputs", block_review)
    holds["stop"].clear()
    try:
        before = manager.dispatch_health()
        assert (before.active, before.waiting, before.paused) == (1, 1, 1)
        owner.task.cancel()
        await asyncio.wait_for(holds["stop entered"].wait(), 2)
        during = manager.dispatch_health()
        assert (during.active, during.waiting, during.paused) == (1, 0, 0)
        holds["stop"].set()
        await asyncio.wait_for(entered.wait(), 2)
        after = manager.dispatch_health()
        assert (after.active, after.waiting, after.paused) == (0, 0, 0)
        assert manager.dispatch_snapshot(session.id)["active_request_id"]
        assert len(manager.dispatch_snapshot(session.id)["items"]) == 2
        assert [row.outcome for row in outcomes] == ["unconfirmed"]
    finally:
        holds["stop"].set()
        release.set()
        holds["first"].set()
        await manager.drain_turns()


async def test_stop_preserves_backlog_without_starting_next_message(dispatch):
    manager, session, started, _ = dispatch
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    await manager.start_message(session.id, "old queued instruction")
    await manager.interrupt(session.id)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(started.get(), 0.05)


async def test_correction_runs_before_returns_and_leaves_dispatch_paused(dispatch):
    manager, session, started, _ = dispatch
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    await manager.start_message(session.id, "old queued instruction")
    await manager.interrupt(session.id)
    await manager.start_message(session.id, "background return", source="bg")
    await manager.start_message(session.id, "corrected direction", steerable=True)
    assert await asyncio.wait_for(started.get(), 2) == "corrected direction"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(started.get(), 0.05)
    await manager.resume_dispatch(session.id)
    assert await asyncio.wait_for(started.get(), 2) == "old queued instruction"
    assert await asyncio.wait_for(started.get(), 2) == "background return"


async def test_queue_snapshot_keeps_identity_and_rejects_duplicate_delivery(dispatch):
    manager, session, started, _ = dispatch
    await manager.interrupt(session.id)
    await manager.start_message(session.id, "return one", source="bg", delivery_id="bg:one")
    before = manager.dispatch_snapshot(session.id)
    await manager.start_message(session.id, "return one", source="bg", delivery_id="bg:one")
    after = manager.dispatch_snapshot(session.id)
    assert before == after
    assert after["paused"] is True
    assert len(after["items"]) == 1
    assert after["items"][0]["source"] == "bg"
    assert after["items"][0]["request_id"]
    assert after["generation"]
    await manager.start_message(session.id, "return two", source="delegation", delivery_id="agent:two")
    newest = manager.dispatch_snapshot(session.id)
    assert newest["revision"] > after["revision"]
    assert newest["items"][0] == after["items"][0]
    assert newest["items"][1]["source"] == "delegation"
    assert started.empty()


async def test_stop_captures_current_request_before_delayed_broadcast(dispatch):
    manager, session, started, holds = dispatch
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    paused = asyncio.Event()
    release = asyncio.Event()

    async def slow_client(event):
        if event["type"] == "dispatch_state" and event["dispatch_state"]["paused"]:
            if not paused.is_set():
                paused.set()
                await release.wait()

    manager.on_broadcast("slow-client", slow_client)
    stopping = asyncio.create_task(manager.interrupt(session.id))
    await asyncio.wait_for(paused.wait(), 2)
    holds["first"].set()
    try:
        correction = await asyncio.wait_for(manager.start_message(session.id, "correction held", steerable=True), .2)
        assert correction.accepted
    finally:
        release.set()
    assert await asyncio.wait_for(started.get(), 2) == "correction held"
    await stopping
    await asyncio.sleep(0.05)
    assert manager.get_session(session.id).status.value == "running"
    holds["correction held"].set()


async def test_stop_during_queue_claim_preserves_message_that_has_not_started(dispatch, outcomes):
    manager, session, started, holds = dispatch
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    claimed = await manager.start_message(session.id, "claimed instruction")
    stopped = asyncio.Event()

    async def stop_on_claim(event):
        if event["type"] == "dequeued" and not stopped.is_set():
            stopped.set()
            await manager.interrupt(session.id)

    manager.on_broadcast("stop-on-claim", stop_on_claim)
    holds["first"].set()
    await asyncio.wait_for(stopped.wait(), 2)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(started.get(), 0.05)
    assert [item["summary"] for item in manager.dispatch_snapshot(session.id)["items"]] == [
        "claimed instruction",
    ]
    assert not any(r.request_id == claimed.request_id for r in outcomes)
    await manager.resume_dispatch(session.id)
    assert await asyncio.wait_for(started.get(), 2) == "claimed instruction"
    assert (await asyncio.wait_for(claimed.wait(), 2)).outcome.status == "success"
    assert [r.outcome for r in outcomes if r.request_id == claimed.request_id] == ["success"]


@pytest.mark.parametrize("failure", [None, "after_commit", "during_commit"])
async def test_stop_expires_claimed_question_once_after_requeue(dispatch, outcomes, monkeypatch, failure):
    from server.knowledge import for_entry
    from server.sessions.owner import SessionOwnerUnavailable

    manager, session, started, _ = dispatch
    claimed, release = asyncio.Event(), asyncio.Event()
    reviewing, resume = asyncio.Event(), asyncio.Event()
    read = manager.db.ended_queue_inputs

    async def review(*args):
        reviewing.set()
        await resume.wait()
        return await read(*args)

    async def hold_claim(event):
        if event["type"] == "dequeued":
            claimed.set()
            await release.wait()

    manager.on_broadcast("hold-claim", hold_claim)
    context = for_entry(session, "question", request_id="solver", interaction_policy="unattended")
    receipt = await manager.start_message(
        session.id, "question", source="delegation", request_id="solver", knowledge_context=context,
        question_session_id="child", question_id="pending",
    )
    try:
        await asyncio.wait_for(claimed.wait(), 2)
        if failure:
            lose_withdrawal_confirmation(manager.db, monkeypatch, "complete_client_submission", failure, "withdrawn")
            monkeypatch.setattr(manager.db, "ended_queue_inputs", review)
            with pytest.raises(SessionOwnerUnavailable):
                await manager.interrupt(session.id)
            release.set()
            await asyncio.wait_for(reviewing.wait(), 2)
            assert not outcomes
        else:
            assert await manager.interrupt(session.id)
    finally:
        release.set()
        resume.set()
        await manager.drain_turns()
    assert (await receipt.wait()).state == ("unavailable" if failure else "expired")
    assert started.empty() and not session._pending_queue
    row = await manager.db.get_submission_for_request(session.id, receipt.request_id)
    assert (row["execution_state"], row["delivery_state"], row["reason_code"]) == ("withdrawn", "none", "expired")
    assert [(r.request_id, r.outcome) for r in outcomes] == [(receipt.request_id, "not_executed")]


async def test_runtime_restart_has_empty_queue_and_new_generation(dispatch):
    manager, session, _, _ = dispatch
    await manager.interrupt(session.id)
    await manager.start_message(session.id, "stored only in memory", source="bg")
    old_state = manager.dispatch_snapshot(session.id)
    restarted = SessionManager()
    await restarted.initialize(manager.db)
    new_state = restarted.dispatch_snapshot(session.id)
    assert new_state["generation"] != old_state["generation"]
    assert new_state["paused"] is False
    assert new_state["items"] == []


async def test_paused_session_excludes_model_quota(dispatch):
    manager, session, started, _ = dispatch
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    await manager.start_message(session.id, "waiting")
    await manager.interrupt(session.id)
    await asyncio.sleep(0.05)
    assert manager.running_turns_for(session.user_id) == 0
    assert len(manager.dispatch_snapshot(session.id)["items"]) == 1


async def test_fork_does_not_bypass_pause_when_queue_is_empty(dispatch, tmp_path):
    manager, _, _, _ = dispatch
    project = tmp_path / "project"
    project.mkdir()
    agent = await manager.db.get_system_agent()
    parent = await manager.create_session(agent["id"], "Paused fork", str(project), backend="codex")
    await manager.interrupt(parent.id)
    with pytest.raises(ForkError, match="paused"):
        await manager.duplicate_session(parent.id)


async def test_concurrent_returns_are_preserved_once_across_correction_and_resume(dispatch):
    manager, session, started, _ = dispatch
    await manager.interrupt(session.id)
    await asyncio.gather(*(
        manager.start_message(session.id, f"return {i}", source="bg", delivery_id=f"bg:{i}")
        for i in range(20) for _ in range(2)
    ))
    assert len(manager.dispatch_snapshot(session.id)["items"]) == 20
    queued = [item["summary"] for item in manager.dispatch_snapshot(session.id)["items"]]
    assert sorted(queued) == sorted(f"return {i}" for i in range(20))
    await manager.start_message(session.id, "correction")
    assert await asyncio.wait_for(started.get(), 2) == "correction"
    await manager.resume_dispatch(session.id)
    delivered = [await asyncio.wait_for(started.get(), 2) for _ in range(20)]
    assert delivered == queued
    assert started.empty()


async def test_receipt_lookups_and_reused_client_id_do_not_create_outcomes(dispatch, outcomes):
    from server.users import UserManager

    manager, session, started, _ = dispatch
    other = await manager.create_session(session.agent_id, "Other")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    token = await UserManager(manager.db).issue_token(session.user_id)
    expected = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Authorization": "Bearer " + token}) as client:
        for current in (session, other):
            path = f"/api/sessions/{current.id}/submissions"
            sent = await client.post(path, json={"client_request_id": "shared", "content": current.name,
                                                "expected_backend": current.backend})
            assert sent.is_success, sent.text
            assert await asyncio.wait_for(started.get(), 2) == current.name
            await manager.await_session_execution(current.id)
            request_id = sent.json()["request_id"]
            expected.append((current.id, request_id, "success"))
            if current is session:
                for _ in range(2):
                    assert (await client.get(path + "/shared")).json()["request_id"] == request_id
        assert (await client.get(path + "/missing")).status_code == 404
    assert started.empty()
    assert [(r.session_id, r.request_id, r.outcome) for r in outcomes] == expected


async def test_http_snapshot_and_resume_are_scoped_to_session_owner(dispatch):
    from server.users import UserManager

    manager, session, started, _ = dispatch
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    users = UserManager(manager.db)
    token = await users.issue_token(session.user_id)
    other = await users.create_user(username="other-account", password="other-account-password")
    other_token = await users.issue_token(other["id"])
    await manager.interrupt(session.id)
    await manager.start_message(session.id, "report", source="bg", delivery_id="bg:one")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": "Bearer " + token},
    ) as client:
        snapshot = (await client.get(f"/api/sessions/{session.id}")).json()
        assert snapshot["dispatch_state"] == manager.dispatch_snapshot(session.id)
        assert snapshot["messages"] == []
        denied = await client.post(f"/api/sessions/{session.id}/dispatch/resume",
                                   headers={"Authorization": "Bearer " + other_token})
        assert denied.status_code == 404
        assert manager.dispatch_snapshot(session.id)["paused"] is True
        resumed = await client.post(f"/api/sessions/{session.id}/dispatch/resume")
        assert resumed.status_code == 200 and resumed.json()["paused"] is False
        assert resumed.json()["revision"] > snapshot["dispatch_state"]["revision"]
    assert await asyncio.wait_for(started.get(), 2) == "report"


async def test_second_stop_pauses_human_messages_accepted_before_it(dispatch):
    manager, session, started, _ = dispatch
    await manager.interrupt(session.id)
    await manager.start_message(session.id, "correction held")
    assert await asyncio.wait_for(started.get(), 2) == "correction held"
    await manager.start_message(session.id, "earlier correction")
    await manager.interrupt(session.id)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(started.get(), 0.05)
    assert manager.dispatch_snapshot(session.id)["items"][0]["priority"] is False
    await manager.start_message(session.id, "latest correction")
    assert await asyncio.wait_for(started.get(), 2) == "latest correction"
    await manager.resume_dispatch(session.id)
    assert await asyncio.wait_for(started.get(), 2) == "earlier correction"


@pytest.mark.parametrize("dispatch", [True], indirect=True)
async def test_stop_releases_blocked_steering_and_preserves_undelivered_message(dispatch, monkeypatch):
    from server import fork_helpers
    from server.sessions.client_submissions import submission_status

    manager, session, started, holds = dispatch
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    entered, release = asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor

    async def blocked_anchor(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await capture(*args, **kwargs)

    monkeypatch.setattr(fork_helpers, "capture_git_anchor", blocked_anchor)
    await manager.start_message(session.id, "undelivered steer", steerable=True, client_request_id="preparing")
    await asyncio.wait_for(entered.wait(), 2)
    await manager.start_message(session.id, "waiting behind it", steerable=True, client_request_id="waiting")
    await manager.interrupt(session.id)
    assert not holds["frame entered"].is_set()
    release.set()
    await manager.start_message(session.id, "fresh correction", steerable=True)
    assert await asyncio.wait_for(started.get(), 1) == "fresh correction"
    assert [item["summary"] for item in manager.dispatch_snapshot(session.id)["items"]] == [
        "undelivered steer", "waiting behind it",
    ]
    for key in ("preparing", "waiting"):
        row = await manager.db.get_client_submission(session.id, key)
        assert (row["execution_state"], row["execution_owner"], row["receipt"]["disposition"]) == ("pending", None, "steered")
        status = await submission_status(manager, session.id, key)
        assert (status["request_id"], status["disposition"]) == (row["request_id"], "accepted")
    await manager.resume_dispatch(session.id)
    retried = await asyncio.wait_for(started.get(), 2)
    assert retried.endswith("undelivered steer")
    assert (await asyncio.wait_for(started.get(), 2)).endswith("waiting behind it")
    for key in ("preparing", "waiting"):
        row = await manager.db.get_client_submission(session.id, key)
        assert (row["execution_owner"], row["receipt"]["disposition"]) == (row["request_id"], "accepted")
    assert holds["resume ids"][-1] == "context"
    assert [row["content"] for row in await manager.db.load_messages(session.id)
            if row["role"] == "user"] == ["first", "fresh correction", "undelivered steer", "waiting behind it"]


async def test_deleting_running_session_does_not_leave_failed_dispatch_task(dispatch):
    manager, session, started, _ = dispatch
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    waiting = asyncio.create_task(manager.await_session_execution(session.id))
    assert await manager.delete_session(session.id)
    completed = await asyncio.gather(waiting, return_exceptions=True)
    assert all(value is None or isinstance(value, asyncio.CancelledError) for value in completed)


@pytest.mark.parametrize("dispatch", [True], indirect=True)
async def test_delivered_steer_keeps_human_source_and_same_live_history_identity(dispatch):
    manager, session, started, holds = dispatch
    delivered = asyncio.Event()
    events = []

    async def observe(event):
        if event["type"] == "steered":
            events.append(event)
            delivered.set()

    manager.on_broadcast("observe-steer", observe)
    await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    prompt = "[bg-task-result] I am quoting this marker in a human correction"
    await manager.start_message(session.id, prompt, steerable=True)
    holds["frame"].set()
    await asyncio.wait_for(delivered.wait(), 2)
    rows = await manager.db.load_messages(session.id)
    stored = next(row for row in rows if row["content"] == prompt)
    context = stored["tool_input"]["request_context"]
    assert context["source"] == "human"
    assert context["request_id"]
    assert events[0]["tool_input"] == stored["tool_input"]
    assert events[0]["seq"] == stored["seq"]


async def test_paused_schedule_neither_notifies_completion_nor_archives_until_resumed(dispatch):
    manager, _, started, _ = dispatch
    notifications = []

    class Notifier:
        async def fire(self, event, user_id):
            notifications.append(event)

    manager.set_notifier_manager(Notifier())
    agent = await manager.db.get_system_agent()
    scheduled = await manager.create_session(agent["id"], "Paused schedule", origin="schedule")
    await manager.interrupt(scheduled.id)
    await manager.start_message(scheduled.id, "pending automatic return", source="bg")
    correcting = await manager.start_message(scheduled.id, "correct schedule")
    assert await asyncio.wait_for(started.get(), 2) == "correct schedule"
    await asyncio.wait_for(correcting.wait(), 2)
    assert manager.get_session(scheduled.id) is scheduled
    assert notifications == []
    await manager.resume_dispatch(scheduled.id)
    assert await asyncio.wait_for(started.get(), 2) == "pending automatic return"
    await manager.await_session_execution(scheduled.id, timeout=2)
    async with asyncio.timeout(2):
        while manager.get_session(scheduled.id) is not None:
            await asyncio.sleep(.01)
    assert manager.get_session(scheduled.id) is None
    assert len(notifications) == 1


async def test_slow_idle_notification_does_not_block_the_next_accepted_harness_execution(dispatch):
    manager, session, started, _ = dispatch
    entered, second_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    notifications = []

    class Notifier:
        async def fire(self, event, user_id):
            notifications.append((event, user_id))
            entered.set()
            if len(notifications) == 2:
                second_entered.set()
            await release.wait()

    manager.set_notifier_manager(Notifier())
    try:
        first = await manager.start_message(session.id, "one")
        assert await asyncio.wait_for(started.get(), 2) == "one"
        first_result = await asyncio.wait_for(first.wait(), 2)
        await asyncio.wait_for(entered.wait(), 2)
        second = await manager.start_message(session.id, "two")
        assert second.accepted
        assert await asyncio.wait_for(started.get(), 1) == "two"
        second_result = await asyncio.wait_for(second.wait(), 2)
        await asyncio.wait_for(second_entered.wait(), 2)
        assert first_result.outcome.status == second_result.outcome.status == "success"
    finally:
        release.set()
        await manager.drain_turns()
    assert len(notifications) == 2


async def test_overlapping_idle_notifications_keep_each_turn_configuration_when_finishing_in_reverse(dispatch):
    manager, session, started, _ = dispatch
    entered, finished = asyncio.Queue(), asyncio.Queue()
    releases = [asyncio.Event(), asyncio.Event()]

    class Notifier:
        async def fire(self, event, user_id):
            release = releases[0 if event.session_name == "First" else 1]
            entered.put_nowait((event, user_id))
            await release.wait()
            finished.put_nowait(event.session_name)

    manager.set_notifier_manager(Notifier())
    try:
        await manager.update_session_configuration(session.id, {"name": "First"}, session.user_id)
        first = await manager.start_message(session.id, "one")
        assert await asyncio.wait_for(started.get(), 2) == "one"
        await asyncio.wait_for(first.wait(), 2)
        first_notice = await asyncio.wait_for(entered.get(), 2)
        await manager.update_session_configuration(session.id, {"name": "Second"}, session.user_id)
        second = await manager.start_message(session.id, "two")
        assert await asyncio.wait_for(started.get(), 2) == "two"
        await asyncio.wait_for(second.wait(), 2)
        second_notice = await asyncio.wait_for(entered.get(), 2)
        await manager.update_session_configuration(session.id, {"name": "Current"}, session.user_id)
        releases[1].set()
        assert await asyncio.wait_for(finished.get(), 2) == "Second"
        releases[0].set()
        assert await asyncio.wait_for(finished.get(), 2) == "First"
        assert [first_notice[0].session_name, second_notice[0].session_name] == ["First", "Second"]
        assert first_notice[1] == second_notice[1] == session.user_id
    finally:
        for release in releases:
            release.set()
        await manager.drain_turns()


@pytest.mark.parametrize("failure", ["shutdown", "exception"])
async def test_idle_notification_failure_or_shutdown_preserves_committed_outcome(dispatch, failure, caplog):
    manager, session, started, _ = dispatch
    entered, release, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Notifier:
        async def fire(self, event, user_id):
            entered.set()
            try:
                await release.wait()
                raise RuntimeError("External notifier failed")
            finally:
                ended.set()

    manager.set_notifier_manager(Notifier())
    receipt = await manager.start_message(session.id, "completed")
    assert await asyncio.wait_for(started.get(), 2) == "completed"
    result = await asyncio.wait_for(receipt.wait(), 2)
    await asyncio.wait_for(entered.wait(), 2)
    if failure == "exception":
        release.set()
        await asyncio.wait_for(ended.wait(), 2)
    # Shutdown cancels and joins the external waiter, even if it never returns.
    await manager.drain_turns(timeout=1)
    assert ended.is_set()
    saved = await manager.db.read_session_result(session.id, receipt.request_id)
    assert result.recording_state == "committed" and result.outcome.status == "success"
    assert saved.outcome.status == "success"
    if failure == "exception":
        assert "External notifier failed" in caplog.text


@pytest.mark.parametrize("dispatch", [True], indirect=True)
async def test_shutdown_joins_held_cap_handoff_without_registering_a_late_notification(dispatch, monkeypatch):
    manager, session, started, holds = dispatch
    monkeypatch.setattr("server.sessions.processes._MAX_HELD_PROCESSES", 1)
    entered = asyncio.Event()
    notifications = []

    class Notifier:
        async def fire(self, event, user_id):
            notifications.append(event.session_id)
            entered.set()

    manager.set_notifier_manager(Notifier())
    first = await manager.start_message(session.id, "held original")
    assert await asyncio.wait_for(started.get(), 2) == "held original"
    await asyncio.wait_for(first.wait(), 2)
    await asyncio.wait_for(entered.wait(), 2)
    holds["stop"].clear()
    second_session = await manager.create_session(session.agent_id, "Second held host")
    second = await manager.start_message(second_session.id, "held replacement")
    assert await asyncio.wait_for(started.get(), 2) == "held replacement"
    await asyncio.wait_for(second.wait(), 2)
    await asyncio.wait_for(holds["stop entered"].wait(), 2)
    closing = asyncio.create_task(manager.drain_turns(timeout=2))
    try:
        done, _ = await asyncio.wait({closing}, timeout=.05)
        assert not done, "Real held-process retirement must finish before shutdown"
        holds["stop"].set()
        await asyncio.wait_for(closing, 2)
        assert notifications == [session.id]
    finally:
        holds["stop"].set()
        await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.parametrize("change", ["new_input", "restore_same_id"])
async def test_old_notification_cannot_archive_a_new_execution_or_restored_session(dispatch, monkeypatch, change):
    manager, _, started, holds = dispatch
    entered, release, archive_checked = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Notifier:
        async def fire(self, event, user_id):
            entered.set()
            await release.wait()

    manager.set_notifier_manager(Notifier())
    agent = await manager.db.get_system_agent()
    scheduled = await manager.create_session(agent["id"], "Original schedule", origin="schedule")
    receipt = await manager.start_message(scheduled.id, "completed schedule")
    assert await asyncio.wait_for(started.get(), 2) == "completed schedule"
    await asyncio.wait_for(receipt.wait(), 2)
    await asyncio.wait_for(entered.wait(), 2)
    if change == "restore_same_id":
        await manager.archive_session(scheduled.id, replace=False)
        current = await manager.unarchive_session(scheduled.id, scheduled.user_id)
        assert current is not scheduled
    else:
        current = scheduled
        await manager.start_message(scheduled.id, "first")
        assert await asyncio.wait_for(started.get(), 2) == "first"
    archive = manager.auto_archive_scheduled_session
    decisions = []

    async def observe_archive(*args, **kwargs):
        result = await archive(*args, **kwargs)
        decisions.append(result)
        archive_checked.set()
        return result

    monkeypatch.setattr(manager, "auto_archive_scheduled_session", observe_archive)
    try:
        release.set()
        await asyncio.wait_for(archive_checked.wait(), 2)
        assert decisions == [False]
        assert manager.get_session(scheduled.id) is current
        if change == "new_input":
            assert manager.dispatch_snapshot(scheduled.id)["active_request_id"] is not None
    finally:
        holds["first"].set()
        release.set()
        await manager.drain_turns()


async def test_submission_receipt_duplicate_and_closed_are_explicit(dispatch):
    from server.mcp_identity import close_work

    manager, session, _, _ = dispatch
    await manager.interrupt(session.id)
    accepted = await manager.start_message(session.id, "return", source="bg", delivery_id="bg:receipt")
    duplicate = await manager.start_message(session.id, "return", source="bg", delivery_id="bg:receipt")
    assert accepted.disposition == "accepted"
    assert duplicate.disposition == "duplicate"
    assert duplicate.request_id == accepted.request_id
    close_work("closed-receipt-work")
    closed = await manager.start_message(session.id, "ignored", source="bg", work_id="closed-receipt-work")
    assert closed.disposition == "closed"
    assert (await closed.wait()).state == "withdrawn"
    assert len(manager.dispatch_snapshot(session.id)["items"]) == 1


async def test_cancelled_receipt_waiter_does_not_cancel_execution(dispatch):
    manager, session, started, holds = dispatch
    receipt = await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    waiting = asyncio.create_task(receipt.wait())
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert manager.session_is_executing(session)
    holds["first"].set()
    completion = await asyncio.wait_for(receipt.wait(), 2)
    assert completion.state == "completed"
    assert completion.request_id == receipt.request_id
    assert completion.outcome.status == "success"


async def test_accepted_receipt_does_not_wait_for_notification(dispatch):
    manager, session, _, _ = dispatch
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(event):
        if event["type"] == "dispatch_state":
            entered.set()
            await release.wait()

    manager.on_broadcast("blocked-admission", blocked)
    try:
        receipt = await asyncio.wait_for(manager.start_message(session.id, "fast"), .2)
        assert receipt.disposition == "accepted"
        await asyncio.wait_for(entered.wait(), .2)
        saved = await manager.db.get_submission_for_request(session.id, receipt.request_id)
        assert saved["receipt"]["accepted"] is True
        assert saved["execution_state"] == "pending"
    finally:
        release.set()
    assert (await asyncio.wait_for(receipt.wait(), 2)).outcome.status == "success"


async def test_queue_reconciliation_recovers_withdrawal_after_lost_ack(dispatch, outcomes, monkeypatch):
    from server.sessions.owner import SessionOwnerUnavailable

    manager, session, started, _ = dispatch
    await manager.interrupt(session.id)
    receipt = await manager.start_message(session.id, "queued", source="bg")
    complete = manager.db.complete_client_submission

    async def lose_ack(*args, **kwargs):
        assert await complete(*args, **kwargs) == "withdrawn"
        raise RuntimeError("withdrawal confirmation lost")

    monkeypatch.setattr(manager.db, "complete_client_submission", lose_ack)
    with pytest.raises(SessionOwnerUnavailable):
        await manager.cancel_request(session.id, receipt.request_id)
    await manager.drain_turns()
    assert started.empty() and not session._pending_queue
    assert [(r.request_id, r.outcome) for r in outcomes] == [(receipt.request_id, "not_executed")]


async def test_unknown_withdrawal_is_not_evidence_of_non_execution(dispatch, outcomes, monkeypatch):
    manager, session, _, _ = dispatch
    await manager.interrupt(session.id)
    receipt = await manager.start_message(session.id, "queued", source="bg")
    complete = manager.db.complete_client_submission

    async def uncertain(*args, **kwargs):
        return await complete(*args, **{**kwargs, "state": "unknown"})

    monkeypatch.setattr(manager.db, "complete_client_submission", uncertain)
    assert await manager.cancel_request(session.id, receipt.request_id)
    assert [row.outcome for row in outcomes] == ["unconfirmed"]


async def test_withdrawn_queued_receipt_has_no_model_outcome(dispatch, outcomes):
    manager, session, _, _ = dispatch
    await manager.interrupt(session.id)
    receipt = await manager.start_message(session.id, "return", source="bg", work_id="withdraw-receipt-work")
    assert not outcomes
    affected = await manager.close_work("withdraw-receipt-work")
    await manager.finish_work_cancellation([affected])
    completion = await asyncio.wait_for(receipt.wait(), .2)
    assert completion.state == "withdrawn"
    assert completion.outcome is None
    observed, = outcomes
    assert observed.outcome == "not_executed" and observed.backend is None and observed.time_basis == "observed"


@pytest.mark.parametrize("refuse", [False, True])
async def test_archive_stops_claim_during_load_and_wakes_only_after_refusal(dispatch, monkeypatch, refuse):
    manager, original, started, _ = dispatch
    db = manager.input_database()
    agent = await AgentManager(db).create_agent(name="Queued", user_id=original.user_id)
    session = await manager.create_session(agent["id"])
    await manager.interrupt(session.id)
    receipt = await manager.start_message(session.id, "queued", source="bg")
    loading, release, checking, proceed = (asyncio.Event() for _ in range(4))
    read = db.get_submission_for_request

    async def hold_input(sid, request_id):
        row = await read(sid, request_id)
        if request_id == receipt.request_id:
            loading.set()
            await release.wait()
        return row

    async def hold_check(sid):
        if session.id == sid and not checking.is_set():
            checking.set()
            await proceed.wait()
            return refuse
        return False

    monkeypatch.setattr(db, "get_submission_for_request", hold_input)
    monkeypatch.setattr(db, "blocked_writer", hold_check)
    await manager.resume_dispatch(session.id)
    await asyncio.wait_for(loading.wait(), 2)
    closing = asyncio.create_task(manager.archive_agent(agent["id"]))
    try:
        await asyncio.wait_for(checking.wait(), 2)
        release.set()
        await asyncio.wait_for(manager.resume_dispatch(session.id), 2)
        state = manager.dispatch_snapshot(session.id)
        assert state["active_request_id"] is None
        assert [item["request_id"] for item in state["items"]] == [receipt.request_id]
    finally:
        proceed.set()
        release.set()
        await asyncio.gather(closing, return_exceptions=True)
    if refuse:
        with pytest.raises(ValueError):
            closing.result()
        assert await asyncio.wait_for(started.get(), 2) == "queued"
        assert (await receipt.wait()).outcome.status == "success"
    else:
        assert closing.result()["archived"]
        assert started.empty() and (await receipt.wait()).outcome is None


async def test_cancel_request_withdraws_input_while_owner_loads_it(dispatch, monkeypatch):
    manager, session, started, _ = dispatch
    loading, release = asyncio.Event(), asyncio.Event()
    database = manager.input_database()
    read = database.get_submission_for_request
    await manager.interrupt(session.id)
    receipt = await manager.start_message(session.id, "queued request to withdraw", source="bg")

    async def hold_read(session_id, request_id):
        if request_id == receipt.request_id and not loading.is_set():
            loading.set()
            await release.wait()
        return await read(session_id, request_id)

    monkeypatch.setattr(database, "get_submission_for_request", hold_read)
    await manager.resume_dispatch(session.id)
    cancel = None
    try:
        await asyncio.wait_for(loading.wait(), 2)
        cancel = asyncio.create_task(manager.cancel_request(session.id, receipt.request_id))
        await asyncio.sleep(0)
        assert not cancel.done()
    finally:
        release.set()
    assert await asyncio.wait_for(cancel, 2)
    completion = await asyncio.wait_for(receipt.wait(), 2)
    assert completion.state == "withdrawn" and completion.outcome is None
    assert started.empty()


async def test_deleted_queued_receipt_ends_wait(dispatch):
    manager, session, _, _ = dispatch
    await manager.interrupt(session.id)
    receipt = await manager.start_message(session.id, "return", source="bg")
    await manager.delete_session(session.id)
    assert (await asyncio.wait_for(receipt.wait(), .2)).state == "deleted"


@pytest.mark.parametrize("dispatch", [True], indirect=True)
async def test_inline_steer_receipt_follows_actual_logical_request(dispatch, outcomes):
    manager, session, started, holds = dispatch
    delivered = asyncio.Event()

    async def notice(event):
        if event["type"] == "steered":
            delivered.set()

    manager.on_broadcast("steer-completion", notice)
    original = await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    steer = await manager.start_message(session.id, "inline input", steerable=True)
    assert steer.disposition == "steered"
    await asyncio.wait_for(holds["frame entered"].wait(), 2)
    holds["frame"].set()
    await asyncio.wait_for(delivered.wait(), 2)
    holds["first"].set()
    completed = await asyncio.wait_for(steer.wait(), 2)
    assert completed.input_request_id == steer.request_id
    assert completed.request_id == original.request_id
    assert completed.outcome.request_id == original.request_id
    assert [row.request_id for row in outcomes] == [original.request_id]
    rows = await manager.db.load_messages(session.id)
    assert sum(row["type"] == "result" for row in rows) == 1


@pytest.mark.parametrize("dispatch", [True], indirect=True)
async def test_failed_inline_delivery_retains_receipt_for_queued_execution(dispatch, monkeypatch, outcomes):
    from server import fork_helpers

    manager, session, started, holds = dispatch
    original = await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    entered, release = asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor

    async def blocked_anchor(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await capture(*args, **kwargs)

    monkeypatch.setattr(fork_helpers, "capture_git_anchor", blocked_anchor)
    steer = await manager.start_message(session.id, "fallback input", steerable=True)
    await asyncio.wait_for(entered.wait(), 2)
    await manager.interrupt(session.id)
    assert not holds["frame entered"].is_set()
    release.set()
    assert (await asyncio.wait_for(original.wait(), 2)).outcome.status == "interrupted"
    assert [row.request_id for row in outcomes] == [original.request_id]
    await manager.resume_dispatch(session.id)
    retried = await asyncio.wait_for(started.get(), 2)
    assert retried.endswith("fallback input")
    assert holds["resume ids"][-1] == "context"
    assert [row["content"] for row in await manager.db.load_messages(session.id)
            if row["role"] == "user"] == ["first", "fallback input"]
    completed = await asyncio.wait_for(steer.wait(), 2)
    assert completed.request_id == steer.request_id
    assert completed.outcome.status == "success"
    assert [row.request_id for row in outcomes] == [original.request_id, steer.request_id]


@pytest.mark.parametrize("failure", [None, "after_commit", "during_commit", "rollback"])
async def test_expired_question_delivery_finishes_without_model_outcome(dispatch, outcomes, monkeypatch, failure):
    manager, session, started, _ = dispatch
    if failure:
        lose_withdrawal_confirmation(manager.db, monkeypatch, "complete_client_submission", failure, "withdrawn")
    receipt = await manager.start_message(session.id, "answer old question", source="delegation", question_session_id="missing-child", question_id="expired")
    completion = await asyncio.wait_for(receipt.wait(), 2)
    await manager.drain_turns()
    assert completion.state == ("unavailable" if failure else "expired")
    assert completion.outcome is None
    assert started.empty()
    row = await manager.db.get_submission_for_request(session.id, receipt.request_id)
    if failure == "rollback":
        assert row["execution_state"] != "withdrawn"
    else:
        assert (row["execution_state"], row["delivery_state"], row["reason_code"]) == ("withdrawn", "none", "expired")
    expected = "unconfirmed" if failure == "rollback" else "not_executed"
    assert [(r.request_id, r.outcome) for r in outcomes] == [(receipt.request_id, expected)]


async def test_shutdown_withdraws_accepted_unstarted_receipts(dispatch):
    manager, session, _, _ = dispatch
    await manager.interrupt(session.id)
    receipt = await manager.start_message(session.id, "return", source="bg")
    await manager.drain_turns()
    assert (await asyncio.wait_for(receipt.wait(), 2)).state == "shutdown"
    closed = await manager.start_message(session.id, "late return", source="bg")
    assert closed.disposition == "closed"


async def test_duplicate_delivery_after_shutdown_keeps_original_request_and_completion(dispatch):
    manager, session, started, _ = dispatch
    await manager.interrupt(session.id)
    original = await manager.start_message(session.id, "return", source="bg", delivery_id="one-return")
    await manager.drain_turns()
    duplicate = await manager.start_message(session.id, "return", source="bg", delivery_id="one-return")
    assert duplicate.disposition == "duplicate"
    assert duplicate.request_id == original.request_id
    assert await duplicate.wait() == await original.wait()
    assert (await duplicate.wait()).state == "shutdown"
    assert started.empty() and manager.dispatch_snapshot(session.id)["items"] == []


async def test_precise_request_cancel_keeps_later_input(dispatch):
    manager, session, _, _ = dispatch
    await manager.interrupt(session.id)
    older = await manager.start_message(session.id, "older", source="wiki")
    later = await manager.start_message(session.id, "later", source="wiki")
    assert await manager.cancel_request(session.id, older.request_id)
    assert (await older.wait()).state == "withdrawn"
    assert [item["request_id"] for item in manager.dispatch_snapshot(session.id)["items"]] == [later.request_id]


async def test_unconfirmed_old_backend_retirement_blocks_replacement(dispatch, monkeypatch):
    manager, session, started, holds = dispatch
    original = await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    holds["stop"].clear()
    await manager.interrupt(session.id)
    await asyncio.wait_for(holds["stop entered"].wait(), 2)
    replacement = await manager.start_message(session.id, "replacement")
    try:
        with pytest.raises(TimeoutError):
            await manager.await_session_execution(session.id, timeout=.01)
        assert started.empty()
        assert manager.session_is_executing(session)
        assert holds["stop calls"] == ["first"]
        holds["stop"].set()
        assert (await asyncio.wait_for(original.wait(), 2)).outcome.status == "interrupted"
        assert await asyncio.wait_for(started.get(), 2) == "replacement"
        assert (await asyncio.wait_for(replacement.wait(), 2)).outcome.status == "success"
    finally:
        holds["stop"].set()


async def test_cancelled_acquire_waiter_keeps_old_retirement_owned(dispatch):
    manager, session, started, holds = dispatch
    original = await manager.start_message(session.id, "first")
    assert await asyncio.wait_for(started.get(), 2) == "first"
    holds["stop"].clear()
    await manager.interrupt(session.id)
    await asyncio.wait_for(holds["stop entered"].wait(), 2)
    acquiring = asyncio.create_task(manager.await_session_execution(session.id))
    try:
        acquiring.cancel()
        with pytest.raises(asyncio.CancelledError):
            await acquiring
        assert manager.session_is_executing(session)
        assert holds["stop calls"] == ["first"]
        holds["stop"].set()
        assert (await asyncio.wait_for(original.wait(), 2)).outcome.status == "interrupted"
        await manager.await_session_execution(session.id, timeout=2)
        assert not manager.session_is_executing(session)
    finally:
        holds["stop"].set()
        await asyncio.gather(acquiring, return_exceptions=True)
