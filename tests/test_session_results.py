"""Committed results use original input/carrier and terminal-attempt evidence."""

import asyncio
import json
from threading import Event

import pytest

from server.database import Database
from server.session_results import LiveReply
from tests.accounts import create_account


@pytest.mark.parametrize("backend,root,child", [
    ("claude-code", {"kind": "claude", "session_id": "root"}, {"agent_id": "worker"}),
    ("codex", {"kind": "codex", "thread_id": "root", "root_thread_id": "root",
               "turn_id": "turn", "root_turn_id": "turn"}, {"thread_id": "worker"}),
    ("antigravity-cli", {"kind": "acp", "session_id": "root", "root_session_id": "root",
                         "input_group_id": "prompt"}, {"session_id": "worker"}),
    ("antigravity-cli", {"kind": "agy_transcript", "session_id": "root", "root_session_id": "root",
                         "record_id": "row", "input_group_id": "prompt"}, {"session_id": "worker"}),
])
def test_live_delta_only_delivers_root_progress(backend, root, child):
    live = LiveReply("original", backend=backend)
    scope = {"request_id": "original", "attempt_id": "attempt"}
    delta = {"type": "assistant_delta", **scope, "content": "preview"}
    record = {"version": 1, "source": root}
    live.observe({**delta, "runtime_metadata": {**scope, "record": record}})
    assert live.delivery == "progress" and live.text() == ""

    live.observe({**delta, "runtime_metadata": {**scope, "record": {**record, "source": {**root, **child}}}})
    assert live.delivery == "ignore" and live.text() == ""


@pytest.mark.parametrize("metadata_patch,record", [
    ({}, None),
    ({}, {"version": True, "source": {"kind": "claude", "session_id": "root"}}),
    ({}, {"version": 1, "source": {"kind": "claude", "session_id": "root", "parent_agent_id": "other"}}),
    ({}, {"version": 1, "source": {"kind": "acp", "session_id": "root", "root_session_id": "root", "input_group_id": "p"}}),
    ({"request_id": "other"}, {"version": 1, "source": {"kind": "claude", "session_id": "root"}}),
    ({"attempt_id": "first"}, {"version": 1, "source": {"kind": "claude", "session_id": "root"}}),
])
def test_invalid_versioned_delta_cannot_replace_the_active_reply(metadata_patch, record):
    live = LiveReply("original", backend="claude-code")
    live.observe({"type": "assistant_text", "request_id": "original", "attempt_id": "first", "content": "kept"})
    scope = {"request_id": "original", "attempt_id": "second"}
    reset = live.observe({"type": "assistant_delta", **scope, "content": "unexpected",
                          "runtime_metadata": {**scope, **metadata_patch, "record": record}})
    assert reset is False and live.delivery == "ignore"
    assert live.text() == "kept" and live.attempt_id == "first"


def test_live_delta_requires_an_acp_input_group_and_preserves_legacy_claude_progress():
    scope = {"request_id": "original", "attempt_id": "attempt"}
    delta = {"type": "assistant_delta", **scope, "content": "preview"}
    live = LiveReply("original", backend="antigravity-cli")
    source = {"kind": "acp", "session_id": "root", "root_session_id": "root"}
    live.observe({**delta, "runtime_metadata": {**scope, "record": {"version": 1, "source": source}}})
    assert live.delivery == "ignore"

    legacy = LiveReply("original", backend="claude-code")
    legacy.observe(delta)
    assert legacy.delivery == "progress" and legacy.text() == ""


@pytest.fixture
async def database():
    db = Database(":memory:")
    await db.initialize()
    await create_account(db)
    agent = await db.get_system_agent()
    await db.save_session("session", "Results", ".", "time", agent_id=agent["id"], user_id=agent["user_id"])
    try:
        yield db
    finally:
        await db.close()


@pytest.mark.parametrize("attempt_id,expected", [("final", (" one ", "", "two\n")), (None, ("obsolete", " one ", "", "two\n"))])
async def test_terminal_selects_ordered_fragments_and_preserves_empty_and_whitespace(database, attempt_id, expected):
    for seq, (request, attempt, text) in enumerate([
        ("original", "failed", "obsolete"), ("other", "final", "unrelated"),
        ("original", "final", " one "), ("original", "final", ""), ("original", "final", "two\n"),
    ]):
        await database.append_message(session_id="session", seq=seq, role="assistant", type="text", content=text,
            tool_input={"attempt_context": {"request_id": request, "attempt_id": attempt}})
    await database.record_terminal(session_id="session", request_id="original", seq=5, role="system", type="result",
        content={"kind": "outcome", "request_id": "original", "status": "failed", "message": "partial effects"},
        created_at="time", cost=.25,
        tool_input={"attempt_context": {"request_id": "original", "attempt_id": attempt_id}})
    result = await database.read_session_result("session", "original")
    assert result.outcome.status == "failed" and result.missing is None
    assert result.attempt_id == attempt_id and result.fragments == expected
    assert result.cost == .25


async def test_confirmed_inline_input_reads_actual_carrier_but_unknown_input_does_not(database):
    for request in ("confirmed", "unknown"):
        await database.admit_client_submission("session", request, request, request,
            payload={"content": request, "attachment_ids": []}, receipt={"accepted": True})
        await database.claim_client_submission("session", request, owner="carrier", generation="test")
        await database.set_steer_delivery("session", request, confirmed=request == "confirmed")
    await database.append_message(session_id="session", seq=0, role="assistant", type="text", content="carrier body",
        tool_input={"attempt_context": {"request_id": "carrier", "attempt_id": "attempt"}})
    await database.record_terminal(session_id="session", request_id="carrier", seq=1, role="system", type="result",
        content={"kind": "outcome", "request_id": "carrier", "status": "success"}, created_at="time",
        tool_input={"attempt_context": {"request_id": "carrier", "attempt_id": "attempt"}})
    confirmed = await database.read_session_result("session", "confirmed")
    assert confirmed.input_request_id == "confirmed" and confirmed.request_id == "carrier"
    assert confirmed.fragments == ("carrier body",)
    unknown = await database.read_session_result("session", "unknown")
    assert unknown.outcome is None and unknown.missing == "input_unconfirmed"


async def test_missing_terminal_is_distinct_from_a_legitimate_empty_answer(database):
    missing = await database.read_session_result("session", "missing")
    assert missing.missing == "terminal_missing" and missing.outcome is None
    await database.record_terminal(session_id="session", request_id="empty", seq=0, role="system", type="result",
        content={"kind": "outcome", "request_id": "empty", "status": "success"}, created_at="time")
    empty = await database.read_session_result("session", "empty")
    assert empty.missing is None and empty.fragments == () and empty.outcome.status == "success"
    deleted = await database.read_session_result("deleted", "empty")
    assert deleted.missing == "session_missing"


@pytest.mark.parametrize("invalid", ["missing", "child", "request", "attempt", "turn", "commentary", "tool", "after", "order", "duplicate"])
async def test_native_answer_references_fail_without_borrowing_other_text(database, invalid):
    metadata = {"request_id": "original", "attempt_id": "attempt", "native": {
        "thread_id": "root", "turn_id": "turn", "root_thread_id": "root", "root_turn_id": "turn",
        "item_id": "answer", "phase": "final_answer"}}
    if invalid == "child":
        metadata["native"]["thread_id"] = "child"
    elif invalid in {"request", "attempt"}:
        metadata[invalid + "_id"] = "other"
    elif invalid == "turn":
        metadata["native"]["turn_id"] = "other"
    elif invalid == "commentary":
        metadata["native"]["phase"] = "commentary"
    seqs = {"missing": [1], "after": [3], "order": [2, 0], "duplicate": [0, 0]}.get(invalid, [0])
    await database.append_message(session_id="session", seq=0, role="assistant",
        type="tool_result" if invalid == "tool" else "text", content="Must not be borrowed",
        runtime_metadata=metadata,
        tool_input={"attempt_context": {"request_id": "original", "attempt_id": "attempt"}})
    await database.append_message(session_id="session", seq=2, role="assistant", type="text", content="Other text",
        tool_input={"attempt_context": {"request_id": "original", "attempt_id": "attempt"}})
    await database.record_terminal(session_id="session", request_id="original", seq=3, role="system", type="result",
        content={"kind": "outcome", "request_id": "original", "status": "success", "final_answer": {
            "thread_id": "root", "turn_id": "turn", "message_seqs": seqs}}, created_at="time",
        tool_input={"attempt_context": {"request_id": "original", "attempt_id": "attempt"}})
    result = await database.read_session_result("session", "original")
    assert result.missing == "answer_reference_invalid"
    assert result.fragments == () and result.outcome.status == "success"


async def test_explicit_empty_native_answer_does_not_fall_back_to_commentary(database):
    await database.append_message(session_id="session", seq=0, role="assistant", type="text", content="Progress only",
        tool_input={"attempt_context": {"request_id": "empty", "attempt_id": "attempt"}})
    await database.record_terminal(session_id="session", request_id="empty", seq=1, role="system", type="result",
        content={"kind": "outcome", "request_id": "empty", "status": "success", "final_answer": {
            "thread_id": "root", "turn_id": "turn", "message_seqs": []}}, created_at="time",
        tool_input={"attempt_context": {"request_id": "empty", "attempt_id": "attempt"}})
    result = await database.read_session_result("session", "empty")
    assert result.missing is None and result.fragments == ()


@pytest.mark.parametrize("selected", [False, True])
async def test_legacy_reference_loads_only_selected_rows_and_preserves_terminal(database, selected):
    metadata = {"request_id": "original", "attempt_id": "attempt", "native": {
        "thread_id": "root", "turn_id": "turn", "root_thread_id": "root", "root_turn_id": "turn",
        "item_id": "answer", "phase": "final_answer"}}
    await database.append_message("session", 0, "assistant", "text", "Saved answer", runtime_metadata=metadata)
    async with database.transaction() as tx:
        await tx.execute(
            "INSERT INTO messages(session_id, seq, role, type, content, runtime_metadata) VALUES(?,1,'assistant','text',?,?)",
            ("session", json.dumps("Earlier message"),
             '{"request_id":"original","attempt_id":"earlier","record":null,"record":null}'),
        )
    await database.record_terminal(
        session_id="session", seq=2, role="system", type="result", request_id="original", created_at="time",
        content={"kind": "outcome", "request_id": "original", "status": "success", "final_answer": {
            "thread_id": "root", "turn_id": "turn", "message_seqs": [1 if selected else 0]}},
        tool_input={"attempt_context": {"request_id": "original", "attempt_id": "attempt"}},
    )
    result = await database.read_session_result("session", "original")
    assert result.outcome is not None and result.outcome.status == "success"
    assert result.missing == ("answer_reference_invalid" if selected else None)
    assert result.fragments == (() if selected else ("Saved answer",))


@pytest.mark.parametrize("terminal_changed", [False, True])
async def test_result_decodes_outside_transaction_and_rechecks_terminal(database, monkeypatch, terminal_changed):
    await database.append_message("session", 0, "assistant", "text", "Saved answer",
        tool_input={"attempt_context": {"request_id": "original", "attempt_id": "attempt"}})
    outcome = {"kind": "outcome", "request_id": "original", "status": "success"}
    await database.record_terminal(session_id="session", seq=1, role="system", type="result",
        request_id="original", created_at="time", content=outcome,
        tool_input={"attempt_context": {"request_id": "original", "attempt_id": "attempt"}})
    resume, entered = Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    decode = database._decode_result_head

    def pause_decode(*args):
        loop.call_soon_threadsafe(entered.set)
        assert resume.wait(4)
        return decode(*args)

    monkeypatch.setattr(database, "_decode_result_head", pause_decode)
    pending = asyncio.create_task(database.read_session_result("session", "original"))
    try:
        async with asyncio.timeout(2):
            await entered.wait()
            if terminal_changed:
                async with database.transaction(lock_timeout=1) as tx:
                    await tx.execute("UPDATE messages SET content=? WHERE session_id='session' AND seq=1",
                                     (json.dumps(outcome | {"message": "Updated after capture"}),))
            else:
                assert await database.get_committed_terminal("session", "original", lock_timeout=1) == outcome
    finally:
        resume.set()
        result = await pending
    if terminal_changed:
        assert result.outcome is None and result.missing == "terminal_changed"
    else:
        assert result.missing is None and result.fragments == ("Saved answer",)
