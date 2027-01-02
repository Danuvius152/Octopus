"""Authenticated rewind previews read stored history and preflight the real worktree."""

import asyncio
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from server import fork_helpers
from server.database import Database
from server.db import sessions as session_storage
from server.deps import get_session_manager
from server.main import app
from server.sessions import SessionManager
from tests.accounts import create_account
from tests.fake_run import capture_model_runs


@pytest.fixture
async def preview_runtime(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "preview.sqlite3"))
    await db.initialize()
    try:
        owner, bearer = await create_account(db, extra_roots=[tmp_path])
        manager = SessionManager()
        await manager.initialize(db)
        agent = await db.get_system_agent(owner["id"])
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        parent = await manager.create_session(agent["id"], "Rewind preview", str(worktree), backend="claude-code")
        monkeypatch.setitem(app.dependency_overrides, get_session_manager, lambda: manager)
        async with AsyncClient(transport=ASGITransport(app), base_url="http://test",
                               headers={"Authorization": f"Bearer {bearer}"}) as client:
            yield db, parent, client, f"/api/sessions/{parent.id}/fork-preview"
    finally:
        await db.close()


@pytest.mark.parametrize("seq", [0, 16])
async def test_valid_preview_reads_one_target_then_the_full_history(preview_runtime, monkeypatch, seq):
    db, parent, client, url = preview_runtime
    for index in range(32):
        await db.append_message(parent.id, index, "assistant" if index % 2 else "user", "text", f"Message {index}")

    statements, decoded = [], []
    decode = session_storage._decode_message

    def count(row, *, retain_import_provenance=False):
        decoded.append(row[0])
        return decode(row, retain_import_provenance=retain_import_provenance)

    monkeypatch.setattr(session_storage, "_decode_message", count)
    await db.conn.set_trace_callback(statements.append)
    try:
        response = await client.get(url, params={"rewind_to_msg_seq": seq})
    finally:
        await db.conn.set_trace_callback(None)

    assert response.status_code == 200, response.text
    assert response.json()["prefilled_prompt"] == f"Message {seq}"
    assert response.json()["rewind_to_msg_seq"] == seq
    assert decoded == [seq, *range(32)]
    target, history = [
        index for index, sql in enumerate(statements)
        if sql.startswith("SELECT seq, role, type, content,") and "FROM messages" in sql
    ]
    between = statements[target + 1:history]
    assert between.index("COMMIT") < between.index("BEGIN")
    assert "ORDER BY seq" in statements[history]
    async with db.transaction(write=False) as tx:
        plan = await tx.fetch_all("EXPLAIN QUERY PLAN " + statements[target])
    assert any("SEARCH messages USING INDEX messages_unique_sequence (session_id=? AND seq=?)" in row[3] for row in plan)


@pytest.mark.parametrize(("seq", "reason"), [
    (-1, "invalid_rewind_seq"), (1, "target_not_user_message"), (2, "invalid_rewind_seq"),
    (2**63, "invalid_rewind_seq"),
])
async def test_invalid_preview_validates_the_saved_history(preview_runtime, seq, reason):
    db, parent, client, url = preview_runtime
    await db.append_message(parent.id, -1, "user", "text", "Negative saved sequence")
    await db.append_message(parent.id, 1, "assistant", "text", "Assistant reply")
    await db.append_message(parent.id, 3, "user", "text", "An intact user message")
    await db.append_message(parent.id, 4, "assistant", "text", "An unrelated saved reply")

    statements = []
    await db.conn.set_trace_callback(statements.append)
    try:
        response = await client.get(url, params={"rewind_to_msg_seq": seq})
    finally:
        await db.conn.set_trace_callback(None)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["reason"] == reason
    if seq in (1, 2):
        target, history = [
            index for index, sql in enumerate(statements)
            if sql.startswith("SELECT seq, role, type, content,") and "FROM messages" in sql
        ]
        assert "ORDER BY seq" in statements[history]
        assert "COMMIT" not in statements[target + 1:history]

    async with db.transaction() as tx:
        await tx.execute("UPDATE messages SET runtime_metadata='{' WHERE session_id=? AND seq=4", (parent.id,))
    for target in (seq, 3):
        response = await client.get(url, params={"rewind_to_msg_seq": target})
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == {"code": "invalid_runtime_record"}


async def test_rewind_keeps_sqlite_upper_boundary_and_refuses_boolean_or_fractional_targets(preview_runtime):
    db, parent, client, url = preview_runtime
    maximum = 2**63 - 1
    await db.append_message(parent.id, maximum, "user", "text", "Last possible message")
    response = await client.get(url, params={"rewind_to_msg_seq": maximum})
    assert response.status_code == 200, response.text
    assert response.json()["prefilled_prompt"] == "Last possible message"
    before = await db.load_sessions(include_archived=True)
    for value in (False, True, 1.5):
        response = await client.post(url.removesuffix("-preview"), json={"rewind_to_msg_seq": value})
        assert response.status_code == 422
    for value in (-1, 2**63):
        response = await client.post(url.removesuffix("-preview"), json={"rewind_to_msg_seq": value})
        assert response.status_code == 400 and response.json()["detail"]["reason"] == "invalid_rewind_seq"
    assert await db.load_sessions(include_archived=True) == before


async def test_rewind_reads_one_target_before_classifying_the_history(preview_runtime):
    db, parent, client, url = preview_runtime
    for index in range(32):
        await db.append_message(parent.id, index, "user", "text", f"Prompt {index}")
    statements = []
    await db.conn.set_trace_callback(statements.append)
    try:
        response = await client.post(url.removesuffix("-preview"), json={"rewind_to_msg_seq": 0})
    finally:
        await db.conn.set_trace_callback(None)
    assert response.status_code == 201, response.text
    assert response.json()["fork_prefilled_prompt"] == "Prompt 0"
    reads = [sql for sql in statements if sql.startswith("SELECT seq, role, type, content,") and "FROM messages" in sql]
    assert "seq=0" in reads[0]
    assert sum("ORDER BY seq" in sql for sql in reads) == 1


@pytest.mark.parametrize("state", ["idle", "executing", "paused"])
async def test_rewind_history_damage_precedes_reservation_refusal(preview_runtime, state, monkeypatch):
    db, parent, client, url = preview_runtime
    manager = app.dependency_overrides[get_session_manager]()
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    receipt = None
    if state == "executing":
        receipt = await manager.start_message(parent.id, "In progress")
        async with asyncio.timeout(3):
            while not runs:
                await asyncio.sleep(.01)
    elif state == "paused":
        await manager.interrupt(parent.id)
    try:
        assert manager.session_is_executing(parent) == (state == "executing")
        await db.append_message(parent.id, 11, "assistant", "text", "Damaged")
        await db.append_message(parent.id, 12, "user", "text", "Intact")
        if state != "idle":
            refused = await client.post(url.removesuffix("-preview"), json={"rewind_to_msg_seq": 12})
            assert refused.status_code == 409
            assert refused.json()["detail"]["reason"] == "fork_blocked_parent_turn_active"
        async with db.transaction() as tx:
            await tx.execute("UPDATE messages SET runtime_metadata='{' WHERE session_id=? AND seq=11", (parent.id,))
        before = set(Path(parent.working_dir).iterdir())
        for target in (12, 11, 13):
            response = await client.post(url.removesuffix("-preview"),
                                         json={"rewind_to_msg_seq": target, "revert_files": True})
            assert response.status_code == 409, response.text
            # POST wraps ValueError in the existing ForkError envelope.
            assert response.json()["detail"] == {
                "reason": "agent_admission_closed", "message": "invalid_runtime_record",
            }
        assert manager.get_session(parent.id) is parent
        assert not await manager.fork_descendant_ids(parent.id)
        assert set(Path(parent.working_dir).iterdir()) == before
    finally:
        if receipt:
            runs[0].release.set()
            await asyncio.wait_for(receipt.wait(), 3)


async def test_rewind_keeps_whole_history_error_order_when_the_target_is_also_damaged(preview_runtime):
    db, parent, client, url = preview_runtime
    manager = app.dependency_overrides[get_session_manager]()
    await db.append_message(parent.id, 0, "assistant", "text", "Bad metadata")
    await db.append_message(parent.id, 1, "user", "text", "Wrong backend", tool_input={
        "acp_history_observation": {
            "kind": "antigravity_history_installation", "version": 1, "state": "confirmed",
            "source_session_id": parent.id, "request_id": "request", "attempt_id": "attempt",
        },
    })
    async with db.transaction() as tx:
        await tx.execute("UPDATE messages SET runtime_metadata='{' WHERE session_id=? AND seq=0", (parent.id,))
    preview = await client.get(url, params={"rewind_to_msg_seq": 1})
    assert preview.status_code == 409
    assert preview.json()["detail"] == {"code": "invalid_acp_history_observation"}

    before = set(Path(parent.working_dir).iterdir())
    statements = []
    await db.conn.set_trace_callback(statements.append)
    try:
        result = await client.post(url.removesuffix("-preview"), json={"rewind_to_msg_seq": 1, "revert_files": True})
    finally:
        await db.conn.set_trace_callback(None)
    assert result.status_code == 409
    assert result.json()["detail"] == {"reason": "agent_admission_closed", "message": "invalid_runtime_record"}
    target, history = [i for i, sql in enumerate(statements) if sql.startswith("SELECT seq, role, type, content,")]
    assert "seq=1" in statements[target] and "ORDER BY seq" in statements[history]
    assert not {"COMMIT", "ROLLBACK", "BEGIN"}.intersection(statements[target + 1:history])
    assert manager.get_session(parent.id) is parent
    assert not await manager.fork_descendant_ids(parent.id)
    assert set(Path(parent.working_dir).iterdir()) == before


async def test_preview_refuses_another_account_and_duplicates_outside_the_target(preview_runtime):
    db, parent, client, url = preview_runtime
    await db.append_message(parent.id, 0, "user", "text", "Private prompt")
    await db.append_message(parent.id, 3, "assistant", "text", "Retained reply")
    _, other_bearer = await create_account(db, username="other-preview-account")
    async with db.transaction() as tx:
        await tx.execute("DROP INDEX messages_unique_sequence")
        await tx.execute(
            "INSERT INTO messages(session_id, seq, role, type, content) VALUES(?, 3, 'assistant', 'text', '\"Duplicate\"')",
            (parent.id,),
        )

    response = await client.get(url, params={"rewind_to_msg_seq": 0},
                                headers={"Authorization": f"Bearer {other_bearer}"})
    assert response.status_code == 404, response.text
    assert response.json()["detail"]["reason"] == "parent_not_found"
    response = await client.get(url, params={"rewind_to_msg_seq": 0})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "duplicate_message_sequences"


@pytest.mark.parametrize("reuse_id", [False, True])
async def test_preview_uses_private_git_baseline_and_tool_identity_across_the_cut(preview_runtime, reuse_id):
    db, parent, client, url = preview_runtime
    repo = Path(parent.working_dir)
    subprocess.run(["git", "init", "-q"], cwd=repo, capture_output=True, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.test",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=repo, capture_output=True, check=True)
    (repo / ".git/info/exclude").write_text("private-baseline.txt\n")
    (repo / "private-baseline.txt").write_text("Existing ignored file")
    head, clean, ignored = await fork_helpers.capture_git_anchor(str(repo))
    assert head and clean and ignored and "private-baseline.txt" in ignored

    changed = repo / "created.txt"
    changed.write_text("Agent created this file")
    path = {"file_path": str(changed)}
    read = {"request_id": "request", "attempt_id": "attempt", "tool_call_id": "read"}
    edit = {**read, "tool_call_id": "edit"}
    edit_id = "edit"
    await db.append_message(parent.id, 0, "assistant", "tool_use", tool_name="Read",
                            tool_input=path, tool_use_id=edit_id if reuse_id else "read", runtime_metadata=read)
    await db.append_message(parent.id, 1, "user", "text", "Continue with the edit",
                            git_head=head, git_status_clean=clean, git_ignored_baseline=ignored)
    await db.append_message(parent.id, 2, "assistant", "tool_use", tool_name="Edit",
                            tool_input=path, tool_use_id=edit_id, runtime_metadata=edit)
    await db.append_message(parent.id, 3, "tool", "tool_result", "Edited",
                            tool_use_id=edit_id, is_error=False, runtime_metadata=edit)

    response = await client.get(url, params={"rewind_to_msg_seq": 1})
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["prefilled_prompt"] == "Continue with the edit"
    assert preview["can_fork"] is True
    assert preview["side_effect_summary"]["file_edits"] == [{"path": str(changed), "turns": 1}]
    assert preview["side_effect_summary"]["agent_touched_paths"] == ([] if reuse_id else [str(changed)])
    assert preview["side_effect_summary"]["other_tools"] == []
    assert preview["revert"]["available"] is not reuse_id
    if reuse_id:
        assert "the agent didn't touch" in preview["revert"]["refused_reason"]
    else:
        assert preview["revert"]["refused_reason"] is None
    for private in (head, "private-baseline.txt", "git_head", "git_status_clean", "git_ignored_baseline"):
        assert private not in response.text
    assert changed.read_text() == "Agent created this file"


@pytest.mark.parametrize("corrupt_other", [False, True])
async def test_active_replay_preview_distinguishes_busy_from_history_damage(preview_runtime, monkeypatch, corrupt_other):
    db, parent, client, _ = preview_runtime
    manager = app.dependency_overrides[get_session_manager]()
    await db.append_message(parent.id, 0, "user", "text", "First prompt")
    await db.append_message(parent.id, 1, "assistant", "text", "Other reply")
    await db.append_message(parent.id, 2, "user", "text", "Branch here")
    parent._next_message_seq = 3
    child = await manager.fork_session(parent.id, 2)
    assert child.fork_needs_replay is True
    url = f"/api/sessions/{child.id}/fork-preview"
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    receipt = await manager.start_message(child.id, "First turn")
    async with asyncio.timeout(3):
        while not runs:
            await asyncio.sleep(0.01)
    if corrupt_other:
        async with db.transaction() as tx:
            await tx.execute("UPDATE messages SET runtime_metadata='{' WHERE session_id=? AND seq=1", (child.id,))
    try:
        response = await client.get(url, params={"rewind_to_msg_seq": 0})
        if corrupt_other:
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == {"code": "invalid_runtime_record"}
        else:
            assert response.status_code == 409, response.text
            assert response.json()["detail"]["reason"] == "fork_blocked_parent_turn_active"
        assert child.fork_needs_replay is True
        assert not runs[0].release.is_set()
    finally:
        runs[0].release.set()
        await asyncio.wait_for(receipt.wait(), 3)
    if not corrupt_other:
        child.fork_needs_replay = False
        retried = await client.get(url, params={"rewind_to_msg_seq": 0})
        assert retried.status_code == 200, retried.text
        assert retried.json()["prefilled_prompt"] == "First prompt"


async def test_retirement_only_busy_blocks_replay_preview_without_mutating_history(preview_runtime):
    from server.sessions.base import BackendRetirement
    from server.sessions.owner_runtime import PendingInputHistory

    db, parent, client, url = preview_runtime
    await db.append_message(parent.id, 0, "user", "text", "First prompt")
    parent._next_message_seq = 1
    parent._pending_input_history = PendingInputHistory("req-1", 1, "claude-code", "attempt-1")
    parent.fork_needs_replay = True
    blocker = asyncio.Event()

    async def wait_retirement():
        await blocker.wait()

    task = asyncio.create_task(wait_retirement())
    parent._run.retirements[1] = BackendRetirement(object(), task)  # type: ignore[arg-type]
    try:
        response = await client.get(url, params={"rewind_to_msg_seq": 0})
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["reason"] == "fork_blocked_parent_turn_active"
        assert parent._pending_input_history is not None
        assert parent.fork_needs_replay is True
    finally:
        blocker.set()
        await task
        parent._run.retirements.pop(1, None)


async def test_paused_idle_replay_preview_still_verifies_pending_history(preview_runtime):
    from server.sessions.owner_runtime import PendingInputHistory

    db, parent, client, url = preview_runtime
    manager = app.dependency_overrides[get_session_manager]()
    await db.append_message(parent.id, 0, "user", "text", "First prompt")
    parent._next_message_seq = 1
    await manager.interrupt(parent.id)
    parent._pending_input_history = PendingInputHistory("missing-req", 1, "claude-code", "attempt-1")
    parent.fork_needs_replay = True

    response = await client.get(url, params={"rewind_to_msg_seq": 0})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "input_history_unconfirmed"


async def test_ordinary_active_preview_succeeds_without_extra_history_load(preview_runtime, monkeypatch):
    db, parent, client, url = preview_runtime
    manager = app.dependency_overrides[get_session_manager]()
    await db.append_message(parent.id, 0, "user", "text", "First prompt")
    parent._next_message_seq = 1
    load_messages = db.load_messages
    calls = 0

    async def count_loads(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await load_messages(*args, **kwargs)

    monkeypatch.setattr(db, "load_messages", count_loads)
    runs = capture_model_runs(manager, monkeypatch, hold=True)
    receipt = await manager.start_message(parent.id, "Normal turn")
    async with asyncio.timeout(3):
        while not runs:
            await asyncio.sleep(0.01)
    try:
        calls = 0
        response = await client.get(url, params={"rewind_to_msg_seq": 0})
        assert response.status_code == 200, response.text
        assert response.json()["prefilled_prompt"] == "First prompt"
        assert calls == 1
    finally:
        runs[0].release.set()
        await asyncio.wait_for(receipt.wait(), 3)


async def test_reserve_fork_rejects_closed_session_before_history_check(preview_runtime, monkeypatch):
    from server.sessions.base import ForkError
    from server.sessions.owner_runtime import PendingInputHistory, ReserveFork

    db, parent, _, _ = preview_runtime
    manager = app.dependency_overrides[get_session_manager]()
    parent._pending_input_history = PendingInputHistory("req-1", 1, "claude-code", "attempt-1")
    parent._admission_closed = True
    read_calls = 0
    original = db.session_input_history

    async def count_reads(*args, **kwargs):
        nonlocal read_calls
        read_calls += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(db, "session_input_history", count_reads)
    owner = manager._session_owner(parent)
    with pytest.raises(ForkError) as exc_info:
        await owner.call_runtime(ReserveFork(True))
    assert exc_info.value.status_code == 409
    assert exc_info.value.reason == "fork_blocked_parent_turn_active"
    assert read_calls == 0
