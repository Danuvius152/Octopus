"""Original submission evidence survives terminal publication and reopening."""

import json
from itertools import permutations

import pytest

from server.database import Database
from server.db.transaction import OptionalReadBudgetExceeded, TransactionCursor
from server.harness.antigravity_resume import AcpResumeInputProof
from server.runtime_record_reads import runtime_acp_command_delta, runtime_relation_keys
from server.sessions import SessionManager
from server.submission_models import (
    AcpNativeInputEvidence,
    CodexNativeInputEvidence,
    decode_native_input,
)
from tests.accounts import create_account


@pytest.fixture
async def native_input(tmp_path):
    db = Database(str(tmp_path / "inputs.db"))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "Native input", str(tmp_path), backend="codex")
    await db.admit_client_submission(
        session.id, "browser-input", "digest", "request-1",
        payload={"content": "Keep this exact input", "attachment_ids": [], "order": 1}, receipt={"accepted": True},
    )
    assert await db.claim_client_submission(session.id, "request-1", "request-1", "generation-1")
    try:
        yield db, session.id
    finally:
        await manager.close_session_owners()
        await db.close()


async def test_missing_transport_is_read_as_codex_and_acp_without_thread_is_rejected(native_input):
    db, session_id = native_input
    legacy = {"attempt_id": "old", "input_id": "request-1"}
    assert decode_native_input(legacy).transport == "codex-app-server"
    with pytest.raises(ValueError):
        decode_native_input({**legacy, "transport": "unrecognized"})
    acp = AcpNativeInputEvidence(attempt_id="new", input_id="request-1")
    with pytest.raises(ValueError, match="backend"):
        await db.record_native_input(session_id, "request-1", acp)
    assert (await db.get_client_submission(session_id, "browser-input"))["native_inputs"] == []
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE client_submissions SET native_inputs=? WHERE session_id=?",
                         (json.dumps([legacy]), session_id))
    restored = await db.get_client_submission(session_id, "browser-input")
    assert restored["native_inputs"][0]["transport"] == "codex-app-server"


async def test_cold_resume_closes_its_history_cursor_at_the_first_blocking_batch(native_input, monkeypatch):
    db, session_id = native_input
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET claude_session_id=? WHERE id=?", ("resumed-history", session_id))
        evidence = AcpNativeInputEvidence(
            attempt_id="attempt", input_id="request-1", thread_id="resumed-history",
            connection_generation="connection", rpc_id="rpc", state="unknown",
        ).model_dump()
        await tx.execute("UPDATE client_submissions SET native_inputs=? WHERE session_id=?",
                         (json.dumps([evidence] * 257), session_id))

    reads = []
    many, all_rows, close = TransactionCursor.fetchmany, TransactionCursor.fetchall, TransactionCursor.close

    async def fetchmany(cursor, size):
        rows = await many(cursor, size)
        reads.append((cursor, "batch", len(rows)))
        return rows

    async def fetchall(cursor):
        rows = await all_rows(cursor)
        if any(read[0] is cursor for read in reads):
            reads.append((cursor, "drain", len(rows)))
        return rows

    async def close_cursor(cursor):
        await close(cursor)
        if any(read[0] is cursor for read in reads):
            reads.append((cursor, "close", 0))

    monkeypatch.setattr(TransactionCursor, "fetchmany", fetchmany)
    monkeypatch.setattr(TransactionCursor, "fetchall", fetchall)
    monkeypatch.setattr(TransactionCursor, "close", close_cursor)
    facts = await db.read_resume_facts(session_id, proof=AcpResumeInputProof())
    assert facts.history_id == "resumed-history" and facts.risk == "input_unconfirmed"
    cursor = reads[-1][0]
    assert reads[-2:] == [(cursor, "batch", 64), (cursor, "close", 0)]
    assert all(prior is not cursor and size == 0 and op in {"batch", "close"} for prior, op, size in reads[:-2])


@pytest.mark.parametrize("oversized", [False, True])
async def test_cold_resume_scans_legacy_audit_once_and_bounds_tool_payloads(native_input, oversized):
    db, session_id = native_input
    inputs, messages = [], []
    history = "legacy-history"
    for index in range(130):
        request, attempt, rpc, connection = (f"legacy-{key}-{index}" for key in ("request", "attempt", "rpc", "conn"))
        evidence = AcpNativeInputEvidence(attempt_id=attempt, input_id=request, thread_id=history,
            connection_generation=connection, rpc_id=rpc, state="accepted", acceptance_source="prompt_response",
            stop_reason="end_turn")
        inputs.append((session_id, f"legacy-{index}", "digest", request, json.dumps([evidence.model_dump()])))
        identity = {"request_id": request, "attempt_id": attempt, "tool_call_id": f"tool-{index}",
                    "record": {"version": 1, "source": {"kind": "acp", "session_id": history, "root_session_id": history,
                                "input_group_id": rpc, "connection_generation": connection}}}
        if not oversized or index != 129:
            wrong = {**identity, "record": {**identity["record"], "source": {
                **identity["record"]["source"], "connection_generation": "other-connection"}}}
        else:
            wrong = identity
        start = index * 4
        messages.extend([
            (session_id, start, "assistant", "tool_use", json.dumps(identity), None, "inspect", "{}", None, None),
            (session_id, start + 1, "tool", "tool_result", json.dumps(identity), "x" * (270_000 if index == 129 else 1), "inspect",
             '{"_acp":{"status":"completed"}}', 0, None),
            (session_id, start + 2, "tool", "tool_patch", json.dumps(wrong), "y" * (270_000 if index == 129 else 1),
             "inspect", None, None, None),
            (session_id, start + 3, "system", "result", None,
             json.dumps({"request_id": request, "status": "success"}), None,
             json.dumps({"attempt_context": {"request_id": request, "attempt_id": attempt}}), None, request),
        ])
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET claude_session_id=? WHERE id=?", (history, session_id))
        await tx.execute_many("INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,native_inputs) "
                              "VALUES (?,?,?,?,?)", inputs)
        await tx.execute_many("INSERT INTO messages(session_id,seq,role,type,runtime_metadata,content,tool_name,tool_input,"
                              "is_error,terminal_request_id) VALUES (?,?,?,?,?,?,?,?,?,?)", messages)

    decoded, projected = [], []

    def relation(raw, kind, *args):
        decoded.append(kind)
        return runtime_relation_keys(raw, kind, *args)

    def body(seq, role, kind, name, content, *args):
        projected.append((kind, content))
        return runtime_acp_command_delta(seq, role, kind, name, content, *args)

    await db.conn.create_function("octopus_runtime_relation_keys", 5, relation, deterministic=True)
    await db.conn.create_function("octopus_acp_command_delta", 8, body, deterministic=True)
    result = await db.read_resume_facts(session_id, proof=AcpResumeInputProof())
    assert result.history_id == history and result.risk is None
    assert result.read_budget_exceeded is oversized
    assert result.missing_evidence == (("completed_audit",) if oversized else ())
    assert len(decoded) == 130 * 3
    assert projected == ([] if oversized else [("tool_use", None), ("tool_result", None)] * 130)
    assert db.health.cause is None


async def test_optional_audit_deadline_interrupts_sql_without_retiring_the_database(native_input):
    db, session_id = native_input
    count = "WITH RECURSIVE items(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM items WHERE n<?) SELECT sum(n) FROM items"
    async with db.transaction(write=False) as tx:
        with pytest.raises(OptionalReadBudgetExceeded):
            async with tx.optional_read(0.005):
                await tx.fetch_one(count, (10_000_000,))
        # Run past the progress callback interval on the very same connection.
        assert (await tx.fetch_one(count, (1_000,)))[0] == 500_500
    assert db.health.cause is None

    await db.append_message(session_id, 1, "assistant", "text", "After the audit")
    # On disk, export opens a separate read-only connection and sees only commits.
    owner = await db.get_session_owner(session_id)
    saved, = [json.loads(row) async for row in db.raw_message_rows(session_id, owner)]
    assert json.loads(saved["content"]) == "After the audit"
    assert db.health.cause is None


@pytest.mark.parametrize("same_history", [False, True])
async def test_cold_resume_projects_terminal_only_for_installed_history(native_input, same_history):
    db, session_id = native_input
    history = "installed-history"
    old = AcpNativeInputEvidence(attempt_id="original", input_id="request-1",
                                 thread_id=history if same_history else "previous-history", connection_generation="old",
                                 rpc_id="old-prompt", state="accepted", acceptance_source="prompt_response", stop_reason="end_turn")
    current = AcpNativeInputEvidence(attempt_id="installed", input_id="next-request", thread_id=history,
                                     connection_generation="current", rpc_id="current-prompt", state="accepted",
                                     acceptance_source="prompt_response", stop_reason="end_turn")
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET claude_session_id=? WHERE id=?", (history, session_id))
        await tx.execute("UPDATE client_submissions SET native_inputs=? WHERE session_id=? AND request_id='request-1'",
                         (json.dumps([old.model_dump()]), session_id))
        await tx.execute("INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,native_inputs) "
                         "VALUES (?,?,?,?,?)", (session_id, "next", "digest", "next-request", json.dumps([current.model_dump()])))
        for seq, item in enumerate((old, current), 1):
            fields = {"attempt_context": {"request_id": item.input_id, "attempt_id": item.attempt_id}}
            if item is old:
                fields["native_response_fixture"] = "x" * 270_000
            await tx.execute("INSERT INTO messages(session_id,seq,role,type,content,tool_input,terminal_request_id) "
                             "VALUES (?,?,'system','result',?,?,?)", (session_id, seq,
                             json.dumps({"request_id": item.input_id, "status": "success"}), json.dumps(fields), item.input_id))
    result = await db.read_resume_facts(session_id, proof=AcpResumeInputProof())
    assert result.history_id == history and result.risk is None
    assert result.read_budget_exceeded is same_history
    assert result.missing_evidence == (("completed_audit",) if same_history else ())


@pytest.mark.parametrize("earlier_unknown", [False, True])
async def test_final_attempt_does_not_supply_recovery_proof_for_earlier_input(native_input, earlier_unknown):
    db, session_id = native_input
    history = "same-history"
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET backend='antigravity-cli' WHERE id=?", (session_id,))
    attempts = ("attempt-1", "attempt-2") if earlier_unknown else ("attempt-2",)
    for index, attempt in enumerate(attempts):
        evidence = AcpNativeInputEvidence(
            attempt_id=attempt, input_id="request-1", thread_id=history, connection_generation=f"connection-{index}",
        )
        identity = {"execution_identity": ("request-1", attempt)}
        await db.record_native_input(session_id, "request-1", evidence, **identity)
        evidence = evidence.model_copy(update={"rpc_id": f"rpc-{index}", "state": "unknown"})
        await db.record_native_input(session_id, "request-1", evidence, **identity)
        if attempt == "attempt-2":
            await db.record_native_input(session_id, "request-1", evidence.model_copy(update={
                "state": "accepted", "acceptance_source": "prompt_response", "stop_reason": "end_turn",
            }), **identity)
    # The final attempt has the ordinary v1 history shape from before exit facts.
    await db.record_terminal(
        session_id=session_id, request_id="request-1", attempt_id="attempt-2", seq=1, role="system", type="result",
        created_at="2026-10-01T00:00:00+00:00",
        content={"kind": "outcome", "request_id": "request-1", "status": "success"},
        tool_input={"attempt_context": {"request_id": "request-1", "attempt_id": "attempt-2"}},
    )
    result = await db.read_resume_facts(session_id, proof=AcpResumeInputProof())
    assert result.history_id == history
    assert result.risk == ("input_unconfirmed" if earlier_unknown else None)


@pytest.mark.parametrize("reason", ["steer_pending_limit", "steer_retention_limit"])
async def test_acp_unwritten_opening_preserves_queue_reason_until_claim(native_input, reason):
    db, session_id = native_input
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET backend='antigravity-cli' WHERE id=?", (session_id,))
    await db.admit_client_submission(session_id, "queued-browser", "digest", "queued",
        payload={"content": "Queued correction", "attachment_ids": [], "order": 2},
        receipt={"accepted": True, "disposition": "accepted"}, reason_code=reason)
    evidence = AcpNativeInputEvidence(input_id="queued", attempt_id="opening", kind="start",
        connection_generation="connection", thread_id="resumed-session")
    await db.record_native_input(session_id, "queued", evidence, execution_identity=("queued", "opening"))
    pending = await db.get_client_submission(session_id, "queued-browser")
    assert (pending["execution_state"], pending["reason_code"]) == ("pending", reason)
    assert pending["native_inputs"][0]["state"] == "not_sent"
    assert await db.claim_client_submission(session_id, "queued", "queued", "generation-1")
    claimed = await db.get_client_submission(session_id, "queued-browser")
    assert (claimed["execution_state"], claimed["reason_code"]) == ("running", None)


async def test_acp_steer_reservations_preserve_original_owner_across_requeue(native_input):
    db, session_id = native_input
    # The persistence contract can be exercised before an ACP runtime is registered.
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET backend='antigravity-cli' WHERE id=?", (session_id,))
    await db.admit_client_submission(session_id, "steer-browser", "digest", "steer",
        payload={"content": "same input", "attachment_ids": [], "order": 2}, receipt={"accepted": True})
    assert await db.claim_client_submission(session_id, "steer", "request-1", "generation-1")
    first = AcpNativeInputEvidence(input_id="steer", attempt_id="attempt-1", kind="steer",
        connection_generation="connection-1", thread_id="real-session", owner_request_id="request-1")
    assert first.native_session_id == "real-session"
    with pytest.raises(ValueError, match="attempt"):
        await db.record_native_input(session_id, "steer", first, execution_identity=("request-1", "another-attempt"))
    wrong_owner = first.model_copy(update={"owner_request_id": "another-request"})
    with pytest.raises(ValueError, match="submission execution owner"):
        await db.record_native_input(session_id, "steer", wrong_owner, execution_identity=("another-request", "attempt-1"))
    with pytest.raises(ValueError):
        decode_native_input({**first.model_dump(), "turn_id": None})
    await db.record_native_input(session_id, "steer", first, execution_identity=("request-1", "attempt-1"))
    failed = first.model_copy(update={"state": "rejected", "rpc_id": "rpc-1"})
    await db.record_native_input(session_id, "steer", failed, execution_identity=("request-1", "attempt-1"))
    assert await db.requeue_unaccepted_input(session_id, "steer")
    assert await db.claim_client_submission(session_id, "steer", "next-request", "generation-1")
    second = first.model_copy(update={"attempt_id": "attempt-2", "owner_request_id": "next-request",
                                      "connection_generation": "connection-2"})
    await db.record_native_input(session_id, "steer", second, execution_identity=("next-request", "attempt-2"))
    submitted = second.model_copy(update={"state": "unknown", "rpc_id": "rpc-2"})
    await db.record_native_input(session_id, "steer", submitted, execution_identity=("next-request", "attempt-2"))
    accepted = submitted.model_copy(update={"state": "accepted", "acceptance_source": "prompt_response", "stop_reason": "end_turn"})
    await db.record_native_input(session_id, "steer", accepted, execution_identity=("next-request", "attempt-2"))
    changed = accepted.model_copy(update={"stop_reason": "cancelled"})
    with pytest.raises(ValueError, match="stop_reason"):
        await db.record_native_input(session_id, "steer", changed, execution_identity=("next-request", "attempt-2"))
    row = await db.get_client_submission(session_id, "steer-browser")
    assert row["native_inputs"] == [failed.model_dump(), accepted.model_dump()]


@pytest.mark.parametrize("order", list(permutations(("complete", "reject", "terminal"))))
async def test_acp_steer_rejection_survives_all_terminal_commit_orders(native_input, order):
    db, session_id = native_input
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET backend='antigravity-cli' WHERE id=?", (session_id,))
    await db.admit_client_submission(
        session_id, "steer-browser", "digest", "steer",
        payload={"content": "Keep rejected input", "attachment_ids": [], "order": 2},
        receipt={"accepted": True, "disposition": "steered"},
    )
    assert await db.claim_client_submission(session_id, "steer", "request-1", "generation-1")
    reserved = AcpNativeInputEvidence(
        input_id="steer", attempt_id="attempt-1", kind="steer", connection_generation="connection",
        thread_id="real-session", owner_request_id="request-1",
    )
    identity = ("request-1", "attempt-1")
    await db.record_native_input(session_id, "steer", reserved, execution_identity=identity)
    sent = reserved.model_copy(update={"rpc_id": "steer-rpc", "state": "unknown"})
    await db.record_native_input(session_id, "steer", sent, execution_identity=identity)
    assert await db.complete_client_submission(session_id, "steer", owner="other-request", state="done") is None
    for step in order:
        if step == "complete":
            await db.complete_client_submission(session_id, "steer", owner="request-1", state="unknown")
        elif step == "reject":
            await db.record_native_input(
                session_id, "steer", sent.model_copy(update={"state": "rejected"}), execution_identity=identity,
            )
        else:
            await db.record_terminal(
                session_id=session_id, request_id="request-1", seq=0, role="system", type="result",
                content={"request_id": "request-1", "status": "success"}, created_at="2026-11-01T00:00:00Z",
            )
    await db.recover_client_submissions()
    row = await db.get_client_submission(session_id, "steer-browser")
    assert (row["execution_state"], row["delivery_state"], row["execution_owner"]) == (
        "withdrawn", "none", "request-1",
    )
    recovery, _ = await db.list_recoverable_submissions(session_id)
    assert [item["client_id"] for item in recovery] == ["steer-browser"]


async def test_successful_terminal_cannot_erase_unknown_first_input(native_input):
    db, session_id = native_input
    evidence = CodexNativeInputEvidence(
        attempt_id="attempt-1", input_id="request-1", rpc_id="rpc-4",
        thread_id="native-thread", state="unknown",
    )
    await db.record_native_input(session_id, "request-1", evidence)
    await db.record_terminal(
        session_id=session_id, request_id="request-1", seq=0, role="system", type="result",
        content={"request_id": "request-1", "status": "success"}, created_at="2026-11-01T00:00:00Z",
    )
    row = await db.get_client_submission(session_id, "browser-input")
    assert row["execution_state"] == "unknown"
    assert row["delivery_state"] == "unknown"
    assert row["payload"]["operation"]["content"] == "Keep this exact input"
    assert row["native_inputs"] == [evidence.model_dump()]
    result = await db.read_session_result(session_id, "request-1")
    assert result.outcome is None and result.missing == "input_unconfirmed"
    rows, _ = await db.list_recoverable_submissions(session_id)
    assert [item["client_id"] for item in rows] == ["browser-input"]


@pytest.mark.parametrize("state,expected", [("not_sent", "withdrawn"), ("unknown", "unknown"), ("accepted", "unknown")])
async def test_restart_uses_native_input_evidence_without_replaying(native_input, state, expected):
    db, session_id = native_input
    evidence = CodexNativeInputEvidence(attempt_id="attempt-1", input_id="request-1", state=state,
        rpc_id="rpc-1" if state != "not_sent" else None, thread_id="native-thread",
        turn_id="turn-1" if state == "accepted" else None,
        acceptance_source="start_response" if state == "accepted" else None)
    await db.record_native_input(session_id, "request-1", evidence)
    await db.recover_client_submissions()
    row = await db.get_client_submission(session_id, "browser-input")
    assert row["execution_state"] == expected
    assert row["native_inputs"] == [evidence.model_dump()]
    assert row["payload"]["operation"]["content"] == "Keep this exact input"
    assert (await db.load_sessions())[0]["claude_session_id"] == "native-thread"


@pytest.mark.parametrize("change", ["new_attempt", "changed_rpc", "send_again"])
async def test_closed_submission_rejects_new_sending_or_unrelated_proof(native_input, change):
    db, session_id = native_input
    original = CodexNativeInputEvidence(attempt_id="attempt-1", input_id="request-1", rpc_id="rpc-1",
                                   thread_id="native-thread", state="unknown")
    await db.record_native_input(session_id, "request-1", original)
    await db.record_terminal(session_id=session_id, request_id="request-1", seq=0, role="system", type="result",
                            content={"request_id": "request-1", "status": "interrupted"}, created_at="2026-11-01T00:00:00Z")
    proof = original.model_copy(update={"state": "accepted", "turn_id": "turn-1", "acceptance_source": "start_response"})
    if change == "new_attempt":
        proof = proof.model_copy(update={"attempt_id": "another-attempt"})
    elif change == "changed_rpc":
        proof = proof.model_copy(update={"rpc_id": "another-rpc"})
    else:
        proof = original
    with pytest.raises(ValueError):
        await db.record_native_input(session_id, "request-1", proof)
    row = await db.get_client_submission(session_id, "browser-input")
    assert row["native_inputs"] == [original.model_dump()]
    assert row["execution_state"] == "unknown"


@pytest.mark.parametrize("mismatch", [None, "backend", "owner", "generation"])
async def test_stopped_session_input_history_reads_backend_without_join_and_rejects_mismatches(native_input, mismatch):
    from server.sessions.base import PendingInputHistory

    db, session_id = native_input
    statements: list[str] = []
    await db.conn.set_trace_callback(statements.append)
    stopped = PendingInputHistory(
        request_id="request-1",
        generation="other-gen" if mismatch == "generation" else "generation-1",
        backend="claude-code" if mismatch == "backend" else "codex",
        replay_attempt=None,
    )
    if mismatch == "owner":
        stopped = PendingInputHistory("other-request", "generation-1", "codex", None)
    try:
        if mismatch is None:
            result = await db.session_input_history(session_id, "request-1", stopped=stopped)
            assert result == (None, False, None, None)
        else:
            with pytest.raises(ValueError, match="binding changed"):
                await db.session_input_history(session_id, "request-1", stopped=stopped)
    finally:
        await db.conn.set_trace_callback(None)
    assert not any("JOIN sessions" in sql for sql in statements)
