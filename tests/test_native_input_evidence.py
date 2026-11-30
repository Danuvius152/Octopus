"""Original submission evidence survives terminal publication and reopening."""

import json
from itertools import permutations

import pytest

from server.database import Database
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
