"""Build feedback, list projection and atomic session unbinding."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from server.agent_manager import AgentManager
from server.applications import ApplicationManager
from server.config import settings
from server.database import Database
from server.db.schedules import ScheduleFireDeletionPending
from server.db.sessions import ApplicationEntryChanged, ApplicationEntryCheck
from server.models import TurnOutcome
from server.session_manager import SessionManager
from server.sessions.submission import RequestCompletion
from tests.accounts import create_account
from tests.completion_models import CompletionModels


@pytest.fixture
def models():
    return CompletionModels()


@pytest.fixture
def apps_root(tmp_path, monkeypatch):
    root = tmp_path / "applications"
    monkeypatch.setattr(settings, "applications_dir", str(root))
    return root


@pytest.fixture
async def db(tmp_path, stable_test_master_key, initialize_without_message_prewarm):
    database = Database(":memory:")
    await initialize_without_message_prewarm(database)
    await create_account(database, extra_roots=[tmp_path])
    yield database
    await database.close()


@pytest.fixture
async def mgr(db):
    manager = SessionManager()
    await manager.initialize(db)
    yield manager


@pytest.fixture
async def am(mgr, db, apps_root):
    manager = ApplicationManager()
    manager.bind(session_mgr=mgr, db=db)
    yield manager
    manager.shutdown()


@pytest.fixture
def sent(mgr, monkeypatch, models):
    calls: list[tuple[str, str]] = []

    async def fake_start_message(session_id, prompt, attachment_ids=None, *, source, **kwargs):
        calls.append((session_id, prompt))
        return await models.start_message(mgr, session_id, prompt, source=source, **kwargs)

    monkeypatch.setattr(mgr, "start_message", fake_start_message)
    return calls


async def _make_app(am, db, name: str = "Feedback App") -> dict:
    owner = await db.get_system_agent()
    agent = await AgentManager(db).create_agent(name=f"{name} Agent", user_id=owner["user_id"])
    return await am.create_application(name=name, description="Build feedback test", agent_id=agent["id"])


async def _insert_submission(
    db,
    session_id: str,
    client_id: str,
    request_id: str,
    *,
    receipt: dict | str | None = None,
    payload: dict | str | None = None,
    execution_state: str = "done",
    execution_owner: str | None = None,
    delivery_state: str = "confirmed",
    reason_code: str | None = None,
    native_inputs: list | None = None,
) -> None:
    if receipt is None:
        receipt_val = json.dumps({"accepted": True, "disposition": "accepted"})
    elif isinstance(receipt, str):
        receipt_val = receipt
    else:
        receipt_val = json.dumps(receipt)
    if payload is None:
        payload_val = json.dumps({"operation": {"kind": "message", "content": f"req {request_id}", "attachment_ids": []}, "source": "human"})
    elif isinstance(payload, str):
        payload_val = payload
    else:
        payload_val = json.dumps(payload)
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "INSERT INTO client_submissions "
            "(session_id, client_id, payload_sha256, request_id, receipt, payload, "
            " execution_state, execution_owner, delivery_state, reason_code, native_inputs, created_at, updated_at) "
            "VALUES (?, ?, 'sha', ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00')",
            (
                session_id, client_id, request_id, receipt_val, payload_val,
                execution_state, execution_owner, delivery_state, reason_code,
                json.dumps(native_inputs or []),
            ),
        )


async def _insert_null_column_submission(
    db, session_id: str, client_id: str, request_id: str, *, null_receipt: bool = False, null_payload: bool = False,
) -> None:
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "INSERT INTO client_submissions "
            "(session_id, client_id, payload_sha256, request_id, receipt, payload, execution_state, delivery_state) "
            "VALUES (?, ?, 'sha', ?, ?, ?, 'done', 'confirmed')",
            (
                session_id, client_id, request_id,
                None if null_receipt else json.dumps({"accepted": True, "disposition": "accepted"}),
                None if null_payload else json.dumps({"operation": {"kind": "message", "content": "x", "attachment_ids": []}}),
            ),
        )


async def _insert_terminal(
    db, session_id: str, seq: int, request_id: str, status: str, message: str | None = None,
) -> None:
    outcome = TurnOutcome(request_id=request_id, status=status, message=message).model_dump()
    await db.record_terminal(
        request_id=request_id, session_id=session_id, seq=seq, role="system", type="result",
        content=outcome, is_error=(status != "success"), created_at="2026-12-28T00:00:01+00:00",
    )


async def _fresh_session_app(db, mgr, apps_root, name: str = "Raw App") -> tuple[dict, str]:
    owner = await db.get_system_agent()
    agent = await AgentManager(db).create_agent(name=f"{name} Agent", user_id=owner["user_id"])
    app_dir = apps_root / name.replace(" ", "-").lower()
    app_dir.mkdir(parents=True, exist_ok=True)
    session = await mgr.create_session(agent_id=agent["id"], working_dir=str(app_dir), origin="application")
    app_id = name.replace(" ", "-").lower()[:12]
    await db.save_application(
        app_id=app_id, name=name, app_dir=str(app_dir), created_at="2026-12-28T00:00:00+00:00",
        updated_at="2026-12-28T00:00:00+00:00", user_id=owner["user_id"], agent_id=agent["id"],
        session_id=session.id, status="ready",
    )
    row = await db.get_application(app_id, include_latest_build=True)
    assert row is not None
    return row, session.id


@pytest.mark.asyncio
async def test_latest_build_states_and_candidate_filtering(db, mgr, apps_root):
    row, sid = await _fresh_session_app(db, mgr, apps_root, "States")
    # No independent requests yet -> unknown
    assert row["latest_build"] == {"state": "unknown", "request_id": None, "error": None}

    # Legacy flat payload + receipt without explicit 'accepted' key
    await _insert_submission(
        db, sid, "c1", "r1",
        receipt={"disposition": "accepted"},
        payload={"content": "legacy", "attachment_ids": []},
        execution_state="done",
    )
    await _insert_terminal(db, sid, 10, "r1", "success")
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"] == {"state": "succeeded", "request_id": "r1", "error": None}

    # Explicit refusal, compact, active steered, and carrier-owned input are skipped
    await _insert_null_column_submission(db, sid, "c2-refused-null", "r2-refused")
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "UPDATE client_submissions SET receipt=?, execution_state='withdrawn' WHERE session_id=? AND client_id=?",
            (json.dumps({"accepted": False, "code": "handoff_admission_closed"}), sid, "c2-refused-null"),
        )
    await _insert_submission(
        db, sid, "c3-compact", "r3-compact",
        payload={"operation": {"kind": "compact"}},
        execution_state="done",
    )
    await _insert_submission(
        db, sid, "c4-steered", "r4-steered",
        receipt={"accepted": True, "disposition": "steered"},
        execution_state="running",
        execution_owner=None,
    )
    await _insert_submission(
        db, sid, "c5-carried", "r5-carried",
        receipt={"accepted": True, "disposition": "steered"},
        execution_state="done",
        execution_owner="r1",
    )
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"] == {"state": "succeeded", "request_id": "r1", "error": None}

    # Requeued steer becomes its own independent request
    await _insert_submission(
        db, sid, "c6-requeued", "r6-requeued",
        receipt={"accepted": True, "disposition": "steered"},
        execution_state="pending",
        execution_owner=None,
        delivery_state="none",
        reason_code="steer_requeued",
    )
    await db.update_application(row["id"], status="building")
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"] == {"state": "building", "request_id": "r6-requeued", "error": None}

    # Same request still pending after leaving building -> unconfirmed (does not revert to r1)
    await db.update_application(row["id"], status="ready")
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"]["state"] == "unconfirmed"
    assert got["latest_build"]["request_id"] == "r6-requeued"

    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET app_id=? WHERE id=?", (row["id"], sid))
    await db.archive_retired_builder(sid, row["id"], ("r6-requeued",), mgr._dispatch_generation)
    archived = await db.get_application(row["id"], include_latest_build=True)
    assert archived["latest_build"] == got["latest_build"]

    # Delivery unknown blocks borrowing terminal success
    await _insert_submission(
        db, sid, "c7-deliv-unknown", "r7-deliv-unknown",
        execution_state="done",
        delivery_state="unknown",
        reason_code="steer_delivery_unknown",
    )
    await _insert_terminal(db, sid, 11, "r7-deliv-unknown", "success")
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"]["state"] == "unconfirmed"
    assert got["latest_build"]["request_id"] == "r7-deliv-unknown"

    # Pre-execution withdrawal -> interrupted with explicit wording
    await _insert_submission(
        db, sid, "c8-withdrawn", "r8-withdrawn",
        execution_state="withdrawn",
        delivery_state="none",
        reason_code="withdrawn",
    )
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"] == {
        "state": "interrupted",
        "request_id": "r8-withdrawn",
        "error": "Withdrawn before execution started.",
    }

    # Direct chat committed failure terminal
    await _insert_submission(
        db, sid, "c9-chat-fail", "r9-chat-fail",
        payload={"operation": {"kind": "message", "content": "direct chat", "attachment_ids": []}, "source": "human"},
        execution_state="done",
    )
    await _insert_terminal(db, sid, 12, "r9-chat-fail", "failed", "Syntax error in script")
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"] == {
        "state": "failed",
        "request_id": "r9-chat-fail",
        "error": "Syntax error in script",
    }

    # Suspicious newer row (NULL payload or NULL receipt) MUST NOT skip backward to r9
    await _insert_null_column_submission(db, sid, "c10-bad-payload", "r10-bad", null_payload=True)
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"] == {"state": "unknown", "request_id": None, "error": None}

    await _insert_null_column_submission(db, sid, "c11-bad-receipt", "r11-bad", null_receipt=True)
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"] == {"state": "unknown", "request_id": None, "error": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    {"operation": {"kind": "compact"}, "content": "A message attached to compaction"},
    {"operation": {"kind": "compact", "content": "Not part of a compact operation"}},
])
async def test_ambiguous_compaction_hides_an_older_success(am, db, mgr, apps_root, invalid):
    row, sid = await _fresh_session_app(db, mgr, apps_root)
    await _insert_submission(db, sid, "first", "first")
    await _insert_terminal(db, sid, 1, "first", "success")
    await _insert_submission(db, sid, "valid", "valid", payload={"operation": {"kind": "compact"}})
    first = await am.get_application(row["id"], include_latest_build=True)
    assert first["latest_build"] == {"state": "succeeded", "request_id": "first", "error": None}

    await _insert_submission(db, sid, "invalid", "invalid", payload=invalid)
    detail = await am.get_application(row["id"], include_latest_build=True)
    listed, = await am.list_applications(user_id=row["user_id"], include_latest_build=True)
    pinned = await am.set_pinned(row["id"], not row["pinned"], row["user_id"])
    for current in (detail, listed, pinned):
        assert current["latest_build"] == {"state": "unknown", "request_id": None, "error": None}


@pytest.mark.asyncio
async def test_execution_state_alone_does_not_prove_admission(db, mgr, apps_root):
    row, sid = await _fresh_session_app(db, mgr, apps_root)
    await _insert_submission(db, sid, "old", "old")
    await _insert_terminal(db, sid, 1, "old", "success")
    await _insert_submission(db, sid, "new", "new", receipt={})
    latest = await db.get_application(row["id"], include_latest_build=True)
    assert latest["latest_build"] == {"state": "unknown", "request_id": None, "error": None}


@pytest.mark.asyncio
async def test_latest_build_rejects_mismatched_session_app_binding(db, mgr, apps_root):
    row, sid = await _fresh_session_app(db, mgr, apps_root, "Mismatch")
    await _insert_submission(db, sid, "c1", "r1", execution_state="done")
    await _insert_terminal(db, sid, 1, "r1", "success")
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET app_id='another-app' WHERE id=?", (sid,))
    got = await db.get_application(row["id"], include_latest_build=True)
    assert got["latest_build"] == {"state": "unknown", "request_id": None, "error": None}


@pytest.mark.asyncio
async def test_entrypoint_and_request_outcome_stay_separate_and_wait_for_retirement(am, db, mgr, sent, models):
    row = await _make_app(am, db, "Sep App")
    sid = row["session_id"]
    entry = Path(row["app_dir"]) / "index.html"
    entry.write_text("<h1>Existing v1</h1>")

    # First build succeeds and sets last_built_at
    await models.emit(mgr, {"type": "result", "session_id": sid})
    after_first = await am.get_application(row["id"], include_latest_build=True)
    assert after_first["status"] == "ready"
    assert after_first["latest_build"]["state"] == "succeeded"
    first_built_at = after_first["last_built_at"]
    assert first_built_at is not None

    # Unconfirmed completion with entrypoint present: status=ready, last_built_at unchanged,
    # and retirement gate must finish before projecting ready.
    retired = asyncio.Event()
    gate_task = asyncio.create_task(retired.wait())
    orig_retirement = mgr.active_request_retirement
    mgr.active_request_retirement = lambda s, r: gate_task if s == sid else orig_retirement(s, r)
    try:
        updated_req = await am.request_build(row["id"], "Second tweak")
        req_id = updated_req["latest_build"]["request_id"]
        assert updated_req["status"] == "building"
        assert updated_req["latest_build"]["state"] == "building"
        assert req_id != after_first["latest_build"]["request_id"]

        # Simulate withdrawn/unconfirmed completion while retirement task is still open
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET execution_state='withdrawn', delivery_state='none', reason_code='withdrawn' "
                "WHERE session_id=? AND request_id=?",
                (sid, req_id),
            )
        completion = RequestCompletion(
            input_request_id=req_id, request_id=req_id, operation="message",
            state="withdrawn", reason="withdrawn", recording_state="none",
        )
        proj_task = asyncio.create_task(
            am._project_completion(row["id"], sid, completion, mgr.completion_storage_admission),
        )
        await asyncio.sleep(0.05)
        assert not proj_task.done(), "Must wait for active_request_retirement before reopening"
        retired.set()
        projected = await proj_task
        assert projected is not None
        assert projected["status"] == "ready"
        assert projected["error"] is None
        assert projected["last_built_at"] == first_built_at
        assert projected["latest_build"]["state"] == "interrupted"
    finally:
        retired.set()
        await gate_task
        mgr.active_request_retirement = orig_retirement

    # Removing entrypoint and patching preserves latest_build & last_built_at
    entry.unlink()
    presented = am.presentation(await am.get_application(row["id"], include_latest_build=True))
    assert presented["status"] == "failed"
    assert presented["latest_build"]["state"] == "interrupted"
    patched = await am.update_application(row["id"], description="Renamed description")
    assert patched["last_built_at"] == first_built_at
    assert patched["latest_build"]["state"] == "interrupted"


@pytest.mark.asyncio
async def test_lightweight_get_application_skips_submission_and_message_queries(db, mgr, apps_root, monkeypatch):
    row, sid = await _fresh_session_app(db, mgr, apps_root, "Light")
    await _insert_submission(db, sid, "c1", "r1", execution_state="done")
    await _insert_terminal(db, sid, 1, "r1", "success")

    sql_seen: list[str] = []
    orig_exec = db.conn.execute

    def spy_exec(sql, params=()):
        sql_seen.append(str(sql))
        return orig_exec(sql, params)

    monkeypatch.setattr(db.conn, "execute", spy_exec)
    light = await db.get_application(row["id"])
    assert light is not None
    assert "latest_build" not in light
    assert not any("client_submissions" in s or "FROM messages" in s for s in sql_seen)


@pytest.mark.asyncio
async def test_list_uses_each_bound_sessions_latest_request(db, mgr, apps_root):
    first, sid = await _fresh_session_app(db, mgr, apps_root, "First")
    other, other_sid = await _fresh_session_app(db, mgr, apps_root, "Other")
    await _insert_submission(db, sid, "old", "old")
    await _insert_terminal(db, sid, 1, "old", "success")
    await _insert_submission(db, sid, "current", "current")
    await _insert_terminal(db, sid, 2, "current", "success")
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE messages SET content='{' WHERE session_id=? AND terminal_request_id='current'", (sid,))
    await _insert_submission(db, other_sid, "current", "other-request")
    await _insert_terminal(db, other_sid, 1, "other-request", "failed", "Broken script")

    rows = await db.load_applications(user_id=first["user_id"], include_latest_build=True)
    builds = {row["id"]: row["latest_build"] for row in rows}
    assert builds[first["id"]]["request_id"] == "current"
    assert builds[first["id"]]["state"] == "unconfirmed"
    assert builds[other["id"]] == {"state": "failed", "request_id": "other-request", "error": "Broken script"}


@pytest.mark.parametrize(("delivery", "state", "native", "expected"), [
    ("unknown", "done", ["input"], "unconfirmed"), ("none", "withdrawn", ["input"], "interrupted"),
    ("none", "withdrawn", [], "interrupted"),
])
async def test_unproven_delivery_cannot_version_a_build(am, db, mgr, apps_root, delivery, state, native, expected):
    from server.app_backends import backend_supervisor

    row, sid = await _fresh_session_app(db, mgr, apps_root)
    Path(row["app_dir"], "index.html").write_text("Existing")
    await db.update_application(row["id"], status="building")
    await _insert_submission(db, sid, "c", "r", execution_state=state, delivery_state=delivery,
                             native_inputs=native, reason_code="withdrawn" if state == "withdrawn" else None)
    await _insert_terminal(db, sid, 1, "r", "success")
    await am._on_completion(sid, RequestCompletion(
        input_request_id="r", request_id="r", operation="message", state="completed",
        recording_state="committed", outcome=TurnOutcome(request_id="r", status="success"),
    ))
    updated = await db.get_application(row["id"], include_latest_build=True)
    assert updated["status"] == "ready" and updated["latest_build"]["state"] == expected
    assert updated["last_built_at"] is None
    assert not backend_supervisor.is_build_paused(row["id"])


@pytest.mark.parametrize("entry_exists", [True, False])
async def test_delete_online_build_session_atomically_unbinds_and_converges(am, db, mgr, sent, models, entry_exists):
    broadcasts: list[dict] = []

    async def observe(event):
        if event.get("type") == "application_updated":
            broadcasts.append(event)

    mgr.on_broadcast("unbind-obs", observe)
    try:
        row = await _make_app(am, db, f"Unbind-{entry_exists}")
        sid = row["session_id"]
        if entry_exists:
            (Path(row["app_dir"]) / "index.html").write_text("<h1>Keep me</h1>")
        before_built_at = row["last_built_at"]
        if entry_exists:
            async with db.transaction(write=True) as tx:
                await tx.execute("CREATE TEMP TRIGGER refuse_convergence BEFORE UPDATE OF status ON applications "
                                 "WHEN NEW.session_id IS NULL BEGIN SELECT RAISE(ABORT,'convergence refused'); END")
            with pytest.raises(sqlite3.IntegrityError, match="convergence refused"):
                await mgr.delete_session(sid)
            assert await db.get_session_binding(sid) is not None
            retained = await db.get_application(row["id"])
            assert retained["status"] == "building" and retained["session_id"] == sid
            async with db.transaction(write=True) as tx:
                await tx.execute("DROP TRIGGER refuse_convergence")
        else:
            calls = []

            def fail_once(deleted_id):
                calls.append(deleted_id)
                if len(calls) == 1:
                    raise OSError("postcommit failure")

            db.add_session_delete_hook(fail_once)
            with pytest.raises(OSError, match="postcommit failure"):
                await mgr.delete_session(sid)
            assert await db.get_session_binding(sid) is None
            assert (await db.get_application(row["id"]))["session_id"] is None
        assert await mgr.delete_session(sid)
        after = await am.get_application(row["id"], include_latest_build=True)
        assert after["session_id"] is None
        assert after["status"] == ("ready" if entry_exists else "failed")
        assert after["last_built_at"] == before_built_at
        assert after["latest_build"] == {"state": "unknown", "request_id": None, "error": None}
        matching = [e["application"] for e in broadcasts if e.get("application_id") == row["id"]]
        assert matching and matching[-1]["session_id"] is None
        assert matching[-1]["latest_build"] == {"state": "unknown", "request_id": None, "error": None}
    finally:
        mgr.remove_broadcast("unbind-obs")


@pytest.mark.asyncio
async def test_delete_old_session_leaves_rebound_app_and_rolls_back_on_failure(am, db, mgr, sent, models):
    row = await _make_app(am, db, "Rebind Safe")
    old_sid = row["session_id"]
    new_session = await mgr.create_session(agent_id=row["agent_id"], working_dir=row["app_dir"], origin="application", app_id=row["id"])
    await db.update_application(row["id"], session_id=new_session.id)
    assert await mgr.delete_session(old_sid)
    current = await am.get_application(row["id"], include_latest_build=True)
    assert current["session_id"] == new_session.id

    # Entrypoint mismatch during atomic transaction rolls back cleanly with ApplicationEntryChanged
    stale_spec = ApplicationEntryCheck(
        app_id=row["id"], user_id=row["user_id"], session_id=new_session.id,
        app_dir=row["app_dir"], entrypoint="wrong.html", built=True, icon_src=None,
        updated_at="2026-12-28T00:00:00+00:00",
    )
    with pytest.raises(ApplicationEntryChanged):
        await db.delete_session_and_unbind_applications(
            new_session.id, user_id=row["user_id"], writers_retired=True,
            unbind_specs={row["id"]: stale_spec},
        )
    assert (await am.get_application(row["id"]))["session_id"] == new_session.id
    assert mgr.get_session(new_session.id) is not None

    # Active schedule link rolls back session delete without unbinding
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "INSERT INTO schedules(id, agent_id, name, cron, prompt, active_fire_id, active_request_id, "
            "active_session_id, active_fired_at, created_at) "
            "VALUES ('sched-1', ?, 's', '* * * * *', 'p', 'fire-1', 'req-1', ?, '2026-12-28T00:00:00+00:00', '2026-12-28T00:00:00+00:00')",
            (row["agent_id"], new_session.id),
        )
    with pytest.raises(ScheduleFireDeletionPending):
        await db.delete_session_and_unbind_applications(
            new_session.id, user_id=row["user_id"], writers_retired=True,
            unbind_specs={
                row["id"]: ApplicationEntryCheck(
                    app_id=row["id"], user_id=row["user_id"], session_id=new_session.id,
                    app_dir=row["app_dir"], entrypoint=row["entrypoint"], built=False, icon_src=None,
                    updated_at="2026-12-28T00:00:00+00:00",
                ),
            },
        )
    still = await am.get_application(row["id"], include_latest_build=True)
    assert still["session_id"] == new_session.id
    assert still["status"] == "building"


@pytest.mark.asyncio
async def test_noop_patch_and_broadcast_preserve_latest_build(am, db, mgr, sent, models):
    row = await _make_app(am, db, "Noop Patch")
    sid = row["session_id"]
    (Path(row["app_dir"]) / "index.html").write_text("<h1>v1</h1>")
    await models.emit(mgr, {"type": "result", "session_id": sid})

    events: list[dict] = []

    async def observe(event):
        if event.get("type") == "application_updated" and event.get("application_id") == row["id"]:
            events.append(event)

    mgr.on_broadcast("noop-latest-build", observe)
    try:
        patched = await am.update_application(row["id"])
        assert patched["latest_build"]["state"] == "succeeded"
        assert patched["latest_build"]["request_id"] is not None
        assert events, "expected application_updated broadcast"
        assert events[-1]["application"]["latest_build"] == patched["latest_build"]
    finally:
        mgr.remove_broadcast("noop-latest-build")
