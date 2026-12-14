"""Fork capacity readers and copying use the same projected, frozen messages."""

import subprocess

import pytest

from server.browser_messages import message_view
from server.database import Database
from server.models import MessageContent
from server.sessions import SessionManager
from server.sessions.client_submissions import submit_client_message
from server.submission_models import CodexNativeInputEvidence
from tests.accounts import create_account
from tests.fake_run import capture_model_runs
from tests.session_runtime import wait_dispatch_idle


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
async def test_admitted_anchor_survives_chained_copy_and_database_reopen(tmp_path, monkeypatch, backend):
    path = tmp_path / "retained.db"
    db = Database(str(path))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    capture_model_runs(manager, monkeypatch)
    repo = tmp_path / "tree"
    repo.mkdir()
    for args in [("init", "-q"), ("config", "user.email", "test@example.test"), ("config", "user.name", "Test")]:
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / ".gitignore").write_text("*.private\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    (repo / "first.private").write_text("existing first")
    agent = await db.get_system_agent()
    parent = await manager.create_session(agent["id"], "Original", str(repo), backend=backend)
    try:
        for number in range(3):
            await submit_client_message(manager, parent.id, f"Input {number}", [], f"input-{number}", wiki_mode=None)
            await wait_dispatch_idle(manager, parent.id)
            (repo / "later.private").write_text("existing later")
        users = [row for row in await db.load_messages(parent.id) if row["role"] == "user"]
        assert users[0]["git_ignored_baseline"] == '{"version":1,"paths":["first.private"]}'
        expected = users[0]["git_ignored_baseline"]
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE messages SET tool_input=json_set(tool_input,'$.acp_history_observation',"
                "json_object('state','ordinary historical data')) WHERE session_id=? AND seq=?",
                (parent.id, users[0]["seq"]),
            )
        branch = await manager.fork_session(parent.id, users[2]["seq"])
        assert (await db.load_messages(branch.id))[0]["git_ignored_baseline"] == expected
        again = await manager.fork_session(branch.id, users[1]["seq"])
        assert (await db.load_messages(again.id))[0]["git_ignored_baseline"] == expected
        for sid in (branch.id, again.id):
            fields = (await db.load_messages(sid))[0]["tool_input"]
            assert fields["copied_input"]["source_session_id"] == parent.id
            assert fields["acp_history_observation"] == {"state": "ordinary historical data"}
    finally:
        await manager.close_session_owners()
        await db.close()
    reopened = Database(str(path))
    await reopened.initialize()
    restored = SessionManager()
    try:
        await restored.initialize(reopened)
        assert restored.get_session(again.id) is not None
        assert (await reopened.load_messages(again.id))[0]["git_ignored_baseline"] == expected
    finally:
        await restored.close_session_owners()
        await reopened.close()


async def test_fork_copy_installs_the_verified_input_projection(tmp_path):
    db = Database(str(tmp_path / "fork.db"))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    try:
        agent = await db.get_system_agent()
        parent = await manager.create_session(agent["id"], "Parent", str(tmp_path), backend="codex")
        await db.admit_client_submission(parent.id, "original", "digest", "request",
            payload={"content": "你好", "attachment_ids": [], "order": 1}, receipt={"accepted": True})
        await db.claim_client_submission(parent.id, "request", "request", "generation")
        await db.record_native_input(parent.id, "request", CodexNativeInputEvidence(
            input_id="request", attempt_id="attempt"))
        await db.append_message(session_id=parent.id, seq=0, role="user", type="text", content="你好",
            tool_input={"request_context": {"request_id": "request"}})
        snapshot = await db.snapshot_fork_messages(parent.id, 0)
        projected = snapshot.messages[0]["tool_input"]["copied_input"]
        assert projected["source_session_id"] == parent.id
        assert projected["native_inputs"][0]["state"] == "not_sent"

        # Late original evidence must not change an already verified payload.
        await db.record_native_input(parent.id, "request", CodexNativeInputEvidence(
            input_id="request", attempt_id="attempt", thread_id="native", rpc_id="rpc", state="unknown"))
        await db.create_fork_session(fork_id="fork", name="Fork", working_dir=str(tmp_path),
            created_at="2026-11-10T00:00:00Z", parent_id=parent.id, backend="codex",
            agent_id=agent["id"], user_id=parent.user_id, credential_id=None, resume_id=None, fork_after_seq=0,
            message_snapshot=snapshot)
        copied = await db.load_messages("fork", include_terminal_identity=True)
        assert copied == snapshot.messages
        assert copied[0]["tool_input"]["copied_input"] == projected
        # A chained fork keeps the original input's provenance, not a new grant.
        again = await db.snapshot_fork_messages("fork", 0)
        assert again.messages == copied
    finally:
        await manager.close_session_owners()
        await db.close()


async def test_forked_managed_return_uses_only_evidence_at_the_copied_boundary(tmp_path):
    db = Database(str(tmp_path / "managed-fork.db"))
    await db.initialize()
    await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    try:
        agent = await db.get_system_agent()
        parent = await manager.create_session(agent["id"], "Original", str(tmp_path), backend="codex")
        payload = {"content": "[bg-task-result]\nOriginal result", "attachment_ids": [],
                   "order": 1, "source": "bg", "delivery_id": "bg:job"}
        client_id = "bg:bg:job"
        await db.admit_client_submission(parent.id, client_id, "digest", "return", payload=payload,
                                         receipt={"accepted": True, "disposition": "steered"})
        await db.claim_client_submission(parent.id, "return", "carrier", "generation")
        await db.record_native_input(parent.id, "return", CodexNativeInputEvidence(
            input_id="return", attempt_id="attempt", kind="steer", connection_generation="connection",
            thread_id="native", target_turn_id="turn", state="accepted", rpc_id="rpc",
            turn_id="turn", acceptance_source="steer_response",
        ))
        await db.append_message(
            session_id=parent.id, seq=0, role="user", type="text", content=payload["content"],
            tool_input={"request_context": {"request_id": "return", "source": "bg", "delivery_id": "bg:job",
                                           "knowledge": {"private": "trusted user request"}}},
        )
        await db.append_message(session_id=parent.id, seq=1, role="system", type="result",
                                content={"status": "success"}, terminal_request_id="carrier")
        await db.complete_client_submission(parent.id, "return", owner="carrier", state="done")

        def projected(session_id, row):
            return message_view(session_id, MessageContent.model_validate(row), minimal=True).tool_input["request_context"]

        original, _ = await db.load_messages(parent.id)
        live = projected(parent.id, original)
        assert live["return_client_id"] == client_id and "knowledge" not in live
        for cutoff, expected in [(0, "unknown"), (1, "done")]:
            fork_id = f"managed-fork-{cutoff}"
            await db.create_fork_session(fork_id=fork_id, name="Fork", working_dir=str(tmp_path),
                created_at="2026-11-10T00:00:00Z", parent_id=parent.id, backend="codex",
                agent_id=agent["id"], user_id=parent.user_id, credential_id=None, resume_id=None, fork_after_seq=cutoff)
            copied = await db.load_messages(fork_id, include_terminal_identity=True)
            assert await db.get_source_submission("bg", "bg:job", session_id=fork_id) is None
            context = projected(fork_id, copied[0])
            assert context["copied_return"] == {"state": expected, "delivery_state": "confirmed"}
            assert "return_client_id" not in context
            assert (await db.snapshot_fork_messages(fork_id, cutoff)).messages == copied
    finally:
        await manager.close_session_owners()
        await db.close()
