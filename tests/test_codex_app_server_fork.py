"""Forking preserves product message boundaries and collected native history."""

import asyncio
import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from server.codex_login import codex_home_for
from server.harness import codex_app_server, get_harness
from server.harness.codex import _cleanup_legacy_fork
from server.harness.codex_history_driver import HistoryDriver
from server.routers.sessions import get_handoff_draft
from server.sessions import ForkError, SessionManager
from server.sessions.client_submissions import submission_status, submit_client_message
from tests import native_app_server as native_tests
from tests.native_app_server import (
    ROOT,
    active_root,
    child_end,
    child_start,
    inject,
    item,
    terminal,
    until,
    wait_until,
    wire_frames,
)
from tests.session_fork_support import run_git as _git
from tests.session_runtime import wait_dispatch_idle

native_runtime = native_tests.native_runtime


def select_legacy_cleanup(monkeypatch):
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", replace(harness.profile, fork_cleanup=_cleanup_legacy_fork))


@pytest.fixture
async def fork_source(native_runtime, tmp_path, monkeypatch):
    manager, _, parent, mode, _, _ = native_runtime
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    parent = await manager.create_session(parent.agent_id, "Fork source", str(work), backend="codex")
    mode[0] = "control_output"
    receipt = await manager.start_message(parent.id, "Original request")
    await until(lambda: parent._run.backend is not None and parent._run.backend.active_turn is not None)
    inject(tmp_path, child_start(), item("child", "child-turn", "partial", "Historical partial"),
           item(ROOT, "turn-1", "answer", "Native answer"), terminal())
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
    (tmp_path / "native-injections.jsonl").unlink()
    mode[0] = "normal"
    return (*native_runtime[:2], parent, *native_runtime[3:]), receipt


async def leave_fork_initializing(manager, database, parent, monkeypatch):
    async def fail_install(*args):
        raise OSError("Lost final product installation")

    monkeypatch.setattr(database, "finish_full_copy_fork", fail_install)
    with pytest.raises(OSError, match="Lost final product installation"):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    row, = await database.load_incomplete_forks()
    return row


async def test_rewind_at_steer_uses_product_seq_and_keeps_native_sources(native_runtime, tmp_path):
    manager, database, parent, mode, _, _ = native_runtime
    first = await active_root(native_runtime, tmp_path)
    inject(tmp_path, child_start(), item("child", "child-turn", "answer", "Child first round"), child_end(),
           child_start(turn="followup"), item("child", "followup", "partial", "Child followup partial"))

    async def collected():
        return any(row["content"] == "Child followup partial" for row in await database.load_messages(parent.id))

    await wait_until(collected)
    correction = await submit_client_message(manager, parent.id, "Change direction here", [], "correction", wiki_mode=None)

    async def steered():
        status = await submission_status(manager, parent.id, "correction")
        return any(item["state"] == "accepted" for item in status["execution"]["native_inputs"])

    await wait_until(steered)
    inject(tmp_path, item(ROOT, "turn-1", "later", "Excluded root final"), terminal())
    await wait_dispatch_idle(manager, parent.id)
    original = await database.load_messages(parent.id)
    target = next(row["seq"] for row in original if row["content"] == "Change direction here")
    before_fork = wire_frames(tmp_path)
    branch = await manager.fork_session(parent.id, target, user_id=parent.user_id)
    assert wire_frames(tmp_path) == before_fork
    assert branch.claude_session_id is None and branch.fork_needs_replay
    copied = await database.load_messages(branch.id)
    assert [{**row, "tool_input": {key: value for key, value in (row["tool_input"] or {}).items() if key != "copied_input"} or None}
            for row in copied] == [row for row in original if row["seq"] < target]
    assert not any(row["content"] == "Excluded root final" for row in copied)
    assert (await database.get_submission_for_request(parent.id, correction["request_id"]))["native_inputs"][0]["state"] == "accepted"
    assert (await database.read_session_result(branch.id, first["request_id"])).outcome is None
    anchor = next(row["seq"] for row in copied if row["content"] == "Child first round")
    detail = await database.read_native_details(branch.id, parent.user_id, anchor)
    assert detail.messages[0].content == "Child first round"
    (tmp_path / "native-injections.jsonl").unlink()
    mode[0] = "replay_installed"
    receipt = await manager.start_message(branch.id, "Explicit new branch request")
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
    assert not branch.fork_needs_replay
    sent = json.loads((tmp_path / "native-business.jsonl").read_text().splitlines()[-1])["input"][0]["text"]
    assert f"[seq {anchor}] assistant child" in sent
    assert "thread=child turn=child-turn phase=final_answer" in sent
    assert "assistant root" in sent
    assert "native_subagent" in sent and "followup" in sent
    assert "Change direction here" not in sent and "Excluded root final" not in sent
    assert sent.endswith("Explicit new branch request\n</continue-from-here>")


async def test_compact_in_native_fork_preserves_product_history_and_fork_metadata(fork_source):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    branch = await manager.duplicate_session(parent.id, user_id=parent.user_id)
    # SQLite removes the delivery marker with json_remove, which also
    # compacts whitespace when metadata is read back from the database.
    metadata = json.loads(branch.fork_metadata)
    assert metadata["full_copy"] and "copy_delivery_pending" not in metadata
    original = await database.load_messages(branch.id)
    mode[0] = "compact_ack_first"
    receipt = await manager.start_compact(branch.id, client_request_id="fork-compact")
    completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == "success" and completion.outcome.compact.effect == "applied"
    assert json.loads(branch.fork_metadata) == metadata
    assert (await database.load_messages(branch.id))[:len(original)] == original
    await wait_dispatch_idle(manager, branch.id)
    await manager.archive_session(branch.id, replace=False)
    restored = await manager.unarchive_session(branch.id, branch.user_id)
    assert json.loads(restored.fork_metadata) == metadata


async def test_full_fork_saves_actual_native_id_without_starting_a_turn(fork_source, tmp_path):
    runtime, receipt = fork_source
    manager, database, parent, mode, starts, _ = runtime
    before = len((tmp_path / "native-business.jsonl").read_text().splitlines())
    branch = await manager.duplicate_session(parent.id, user_id=parent.user_id)
    assert branch.claude_session_id == "actual-native-fork"
    assert not branch.fork_needs_replay and branch.backend == parent.backend
    assert branch.user_id == parent.user_id and branch.working_dir != parent.working_dir
    assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == before
    fork = next(frame for frame in wire_frames(tmp_path) if frame.get("method") == "thread/fork")
    assert fork["params"]["deferGoalContinuation"] is True
    assert fork["params"]["config"]["features.goals"] is False
    assert fork["params"]["cwd"].startswith("/proc/")
    assert (tmp_path / "actual-native-fork.cwd").read_text() == branch.working_dir
    assert (await database.read_session_result(branch.id, receipt.request_id)).fragments == ("Native answer",)
    continued = await manager.start_message(branch.id, "Explicit continuation")
    assert (await asyncio.wait_for(continued.wait(), 4)).outcome.status == "success"
    assert starts[-1].resume_id == branch.claude_session_id
    assert parent.claude_session_id == ROOT
    source = await manager.start_message(parent.id, "Independent source continuation")
    assert (await asyncio.wait_for(source.wait(), 4)).outcome.status == "success"
    assert starts[-1].resume_id == ROOT
    anchor = next(row["seq"] for row in await database.load_messages(branch.id) if row["content"] == "Historical partial")
    await manager.delete_session(parent.id)
    assert (await database.read_native_details(branch.id, branch.user_id, anchor)).messages[0].content == "Historical partial"
    assert (await database.read_session_result(branch.id, receipt.request_id)).fragments == ("Native answer",)


async def test_full_fork_copies_history_with_bad_agent_tools_but_refuses_new_input(fork_source, tmp_path):
    runtime, original = fork_source
    manager, database, parent, _, _, _ = runtime
    async with database.transaction(write=True) as tx:
        await tx.execute("UPDATE agents SET mcp_servers = 'null' WHERE id = ?", (parent.agent_id,))

    before = (tmp_path / "native-business.jsonl").read_bytes()
    branch = await manager.duplicate_session(parent.id, user_id=parent.user_id)
    assert branch.working_dir != parent.working_dir and Path(branch.working_dir).is_dir()
    assert (await database.read_session_result(branch.id, original.request_id)).fragments == ("Native answer",)
    refused = await submit_client_message(manager, branch.id, "Do not execute", [], "bad-agent-input", wiki_mode=None)
    assert not refused["accepted"] and parent.agent_id in refused["message"] and "mcp_servers" in refused["message"]
    assert (tmp_path / "native-business.jsonl").read_bytes() == before


async def test_full_fork_keeps_versioned_records_and_original_source(fork_source, tmp_path):
    runtime, receipt = fork_source
    manager, database, parent, _, _, _ = runtime
    seq = (await database.load_messages(parent.id))[-1]["seq"] + 1
    source = {"kind": "codex", "thread_id": ROOT, "turn_id": "turn-1",
              "root_thread_id": ROOT, "root_turn_id": "turn-1", "item_id": "tool"}
    metadata = {"request_id": receipt.request_id, "attempt_id": "original-attempt", "tool_call_id": "call",
                "record": {"version": 1, "source": source}}
    async with database.transaction(write=True) as tx:
        await tx.execute(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES(?,?,'tool','tool_patch',?,?)",
            (parent.id, seq, json.dumps({"mode": "snapshot", "name": "Tool"}), json.dumps(metadata)),
        )
    original = await database.read_message_detail(parent.id, parent.user_id, seq)
    assert original.type == "tool_patch"
    branch = await manager.duplicate_session(parent.id, user_id=parent.user_id)
    assert await database.read_message_detail(branch.id, branch.user_id, seq) == original
    assert not await database.load_incomplete_forks()
    assert sum(frame.get("method") == "thread/fork" for frame in wire_frames(tmp_path)) == 1


@pytest.mark.parametrize("same_home", [True, False], ids=["original-home", "changed-home"])
@pytest.mark.parametrize("boundary", ["checkpoint", "final_authorization"])
async def test_native_fork_rechecks_binding_before_writing_the_history_request(fork_source, tmp_path, monkeypatch, same_home, boundary):
    from server.harness import HarnessRun

    runtime, _ = fork_source
    manager, database, parent, _, _, _ = runtime
    update = database.update_session_field
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("Unrelated data")
    history_cwds = []
    saved_copy = None
    spawn = asyncio.create_subprocess_exec
    authorize = HarnessRun.authorize_input

    async def observe_spawn(*argv, **kwargs):
        if str(native_tests.PEER) in argv:
            history_cwds.append(kwargs["cwd"])
        return await spawn(*argv, **kwargs)

    async def replace_after_checkpoint(session_id, **fields):
        nonlocal saved_copy
        await update(session_id, **fields)
        metadata = json.loads(fields.get("fork_metadata") or "{}")
        if metadata.get("native_fork", {}).get("phase") == "unknown":
            saved_copy = Path(metadata["owned_copy_dir"]["path"])
            if boundary == "checkpoint":
                substitute_copy()

    def substitute_copy():
        saved_copy.rename(tmp_path / "displaced")
        saved_copy.symlink_to(unrelated, target_is_directory=True)

    async def replace_at_final_authorization(run):
        await authorize(run)
        if isinstance(run._driver, HistoryDriver) and boundary == "final_authorization" and saved_copy is not None:
            substitute_copy()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)
    monkeypatch.setattr(database, "update_session_field", replace_after_checkpoint)
    monkeypatch.setattr(HarnessRun, "authorize_input", replace_at_final_authorization)
    with pytest.raises(ForkError, match="cwd changed"):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    pending, = await database.load_incomplete_forks()
    frames = wire_frames(tmp_path)
    config_cwd = [frame["params"]["cwd"] for frame in frames if frame.get("method") == "config/read"][-1]
    assert config_cwd.startswith("/proc/") and history_cwds == [str(tmp_path)]
    assert not any(frame.get("method") == "thread/fork" for frame in frames)
    assert not (tmp_path / "actual-native-fork.jsonl").exists()
    assert manager.get_session(pending["id"], parent.user_id) is None
    assert list(unrelated.iterdir()) == [unrelated / "keep.txt"]
    assert (unrelated / "keep.txt").read_text() == "Unrelated data"
    copy = Path(pending["working_dir"])
    assert json.loads(pending["fork_metadata"])["native_fork"]["phase"] == "not_sent"
    copy.unlink()
    (tmp_path / "displaced").rename(copy)
    if not same_home:
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other-home"))
    recovered = SessionManager()
    try:
        await recovered.initialize(database)
        assert bool(await database.load_incomplete_forks()) is not same_home
        assert copy.exists() is not same_home
        assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))
    finally:
        await recovered.close_session_owners()


async def test_native_fork_never_writes_after_implicit_execution_seals_the_host(fork_source, tmp_path, monkeypatch):
    runtime, _ = fork_source
    manager, database, parent, *_ = runtime
    entered, rejected, release = (asyncio.Event() for _ in range(3))
    update = database.update_session_field
    receive = HistoryDriver.receive

    async def hold_checkpoint(session_id, **fields):
        await update(session_id, **fields)
        metadata = json.loads(fields.get("fork_metadata") or "{}")
        if metadata.get("native_fork", {}).get("phase") == "unknown":
            entered.set()
            await release.wait()

    def observe_failure(driver, frame):
        out = receive(driver, frame)
        if out.end_of_stream:
            rejected.set()
        return out

    monkeypatch.setattr(database, "update_session_field", hold_checkpoint)
    monkeypatch.setattr(HistoryDriver, "receive", observe_failure)
    operation = asyncio.create_task(manager.duplicate_session(parent.id, user_id=parent.user_id))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        inject(tmp_path, {"method": "turn/started", "params": {"threadId": ROOT, "turn": {"id": "unexpected"}}})
        await asyncio.wait_for(rejected.wait(), 3)
    finally:
        release.set()
    with pytest.raises((ForkError, RuntimeError)):
        await asyncio.wait_for(operation, 6)
    row, = await database.load_incomplete_forks()
    assert not json.loads(row["fork_metadata"])["native_fork"]["cleanup_allowed"]
    assert not any(frame.get("method") in {"thread/fork", "thread/delete"} for frame in wire_frames(tmp_path))
    assert (tmp_path / "native-history.jsonl").exists()


@pytest.mark.parametrize("timeout", [False, True])
async def test_native_fork_keeps_ack_when_its_write_drain_fails(fork_source, tmp_path, monkeypatch, timeout):
    runtime, _ = fork_source
    manager, database, parent, *_ = runtime
    ack_seen, exiting, release_exit = (asyncio.Event() for _ in range(3))
    spawn = asyncio.create_subprocess_exec
    receive, finish = HistoryDriver.receive, HistoryDriver.finish_observations

    async def capture_transport(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        if str(native_tests.PEER) not in args:
            return process
        write, drain = process.stdin.write, process.stdin.drain
        fork_written = False

        def observe_write(frame):
            nonlocal fork_written
            write(frame)
            fork_written = json.loads(frame).get("method") == "thread/fork"

        async def fail_fork_drain():
            await drain()
            if fork_written:
                await asyncio.wait_for(ack_seen.wait(), 3)
                if timeout:
                    await asyncio.Event().wait()
                raise OSError("fork writer failed after sending the frame")

        monkeypatch.setattr(process.stdin, "write", observe_write)
        monkeypatch.setattr(process.stdin, "drain", fail_fork_drain)
        return process

    def observe_ack(driver, frame):
        out = receive(driver, frame)
        if frame.get("result", {}).get("thread", {}).get("id") == "actual-native-fork":
            ack_seen.set()
        return out

    async def observe_exit(driver):
        await finish(driver)
        exiting.set()
        await release_exit.wait()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_transport)
    monkeypatch.setattr(HistoryDriver, "receive", observe_ack)
    monkeypatch.setattr(HistoryDriver, "finish_observations", observe_exit)
    operation = asyncio.create_task(manager.duplicate_session(parent.id, user_id=parent.user_id))
    try:
        await asyncio.wait_for(exiting.wait(), 4)
        row, = await database.load_incomplete_forks()
        artifact = json.loads(row["fork_metadata"])["native_fork"]
        assert artifact["phase"] == "created" and artifact["thread_id"] == "actual-native-fork"
        assert not artifact["cleanup_allowed"] and not operation.done()
        assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))
    finally:
        release_exit.set()
    with pytest.raises(TimeoutError if timeout else OSError, match=None if timeout else "fork writer failed"):
        await asyncio.wait_for(operation, 4)
    assert not operation.cancelled()
    assert not await database.load_incomplete_forks()
    deletions = [frame["params"]["threadId"] for frame in wire_frames(tmp_path) if frame.get("method") == "thread/delete"]
    assert deletions == ["actual-native-fork"]
    assert (tmp_path / "native-history.jsonl").exists() and not (tmp_path / "actual-native-fork.jsonl").exists()


@pytest.mark.parametrize(("order", "phase"), [
    ("error_then_ack", "unknown"), ("ack_then_error", "created"), ("ack_then_different", "created"),
])
async def test_conflicting_fork_responses_never_authorize_compensation(fork_source, tmp_path, monkeypatch, order, phase):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    mode[0] = f"fork_conflict_{order}"
    fork_rpc = None
    responses = 0
    both_received = asyncio.Event()
    spawn, receive = asyncio.create_subprocess_exec, HistoryDriver.receive

    async def capture_transport(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        if str(native_tests.PEER) not in args:
            return process
        write, drain = process.stdin.write, process.stdin.drain
        fork_written = False

        def observe_write(data):
            nonlocal fork_rpc, fork_written
            frame = json.loads(data)
            fork_written = frame.get("method") == "thread/fork"
            if fork_written:
                fork_rpc = frame["id"]
            write(data)

        async def hold_fork_drain():
            await drain()
            if fork_written:
                await asyncio.wait_for(both_received.wait(), 3)

        monkeypatch.setattr(process.stdin, "write", observe_write)
        monkeypatch.setattr(process.stdin, "drain", hold_fork_drain)
        return process

    def observe_response(driver, frame):
        nonlocal responses
        output = receive(driver, frame)
        if fork_rpc is not None and frame.get("id") == fork_rpc:
            responses += 1
            if responses == 2:
                both_received.set()
        return output

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_transport)
    monkeypatch.setattr(HistoryDriver, "receive", observe_response)
    with pytest.raises(RuntimeError):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    assert responses == 2
    row, = await database.load_incomplete_forks()
    artifact = json.loads(row["fork_metadata"])["native_fork"]
    assert artifact["phase"] == phase and artifact["cleanup_allowed"] is False
    assert row["resume_id"] == ("actual-native-fork" if phase == "created" else None)
    assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))

    mode[0] = "normal"
    await manager.close_session_owners()
    cold = SessionManager()
    try:
        await cold.initialize(database)
        retained, = await database.load_incomplete_forks()
        assert retained["id"] == row["id"] and retained["fork_metadata"] == row["fork_metadata"]
        assert (tmp_path / "actual-native-fork.jsonl").exists() and (tmp_path / "native-history.jsonl").exists()
        assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))
    finally:
        await cold.close_session_owners()


@pytest.mark.parametrize(("failure", "blank_metadata"), [
    ("fork_lost_ack", False),
    ("fork_error_after_creation", False),
    ("fork_wrong_identity", False),
    pytest.param("fork_lost_ack", True, id="lost-ack-empty-metadata"),
])
async def test_unknown_creation_keeps_saga_and_never_deletes_the_hint(
    fork_source, tmp_path, monkeypatch, failure, blank_metadata,
):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    mode[0] = failure
    with pytest.raises(RuntimeError):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    row, = await database.load_incomplete_forks()
    artifact = json.loads(row["fork_metadata"])["native_fork"]
    assert artifact["phase"] == "unknown" and row["resume_id"] is None
    copied_rollout = tmp_path / "actual-native-fork.jsonl"
    assert copied_rollout.exists()
    assert manager.get_session(row["id"]) is None
    if blank_metadata:
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
            await database.update_session_field(row["id"], fork_metadata="")
        # Simulate damage on disk after startup. Keep checks enabled on the
        # service connection that will attempt recovery.
        with closing(sqlite3.connect(tmp_path / "product.db")) as damaged:
            damaged.execute("PRAGMA ignore_check_constraints=ON")
            damaged.execute("UPDATE sessions SET fork_metadata='' WHERE id=?", (row["id"],))
            damaged.commit()
    else:
        # Changing strategies must still use the saved unknown checkpoint.
        select_legacy_cleanup(monkeypatch)
    await manager.close_session_owners()
    cold = SessionManager()
    try:
        await cold.initialize(database)
        retained, = await database.load_incomplete_forks()
        assert retained["id"] == row["id"]
        assert retained["fork_metadata"] == ("" if blank_metadata else row["fork_metadata"])
        assert Path(row["working_dir"]).is_dir() and copied_rollout.exists()
    finally:
        await cold.close_session_owners()
    assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))
    assert len([frame for frame in wire_frames(tmp_path) if frame.get("method") == "thread/fork"]) == 1
    assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 1
    assert (tmp_path / "native-history.jsonl").exists()


async def test_foreign_artifact_path_is_retained_without_deleting_source_or_guessing(fork_source, tmp_path):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    mode[0] = "fork_foreign_path"
    with pytest.raises(RuntimeError):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    row, = await database.load_incomplete_forks()
    artifact = json.loads(row["fork_metadata"])["native_fork"]
    assert artifact["phase"] == "created" and artifact["path"] == "/foreign-store/fork.jsonl"
    assert Path(row["working_dir"]).exists() and (tmp_path / "native-history.jsonl").exists()
    assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))


@pytest.mark.parametrize("fault", ["turn", "item", "request", "unreadable"])
async def test_untrusted_fork_after_ack_keeps_its_effects_and_disables_cold_cleanup(fork_source, tmp_path, monkeypatch, fault):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    mode[0] = f"fork_untrusted_{fault}"
    with pytest.raises(RuntimeError):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    row, = await database.load_incomplete_forks()
    artifact = json.loads(row["fork_metadata"])["native_fork"]
    assert artifact["phase"] == "created" and artifact["thread_id"] == "actual-native-fork"
    assert artifact["cleanup_allowed"] is False
    assert row["resume_id"] == "actual-native-fork" and manager.get_session(row["id"]) is None
    assert (Path(row["working_dir"]) / "unexpected-native-work.txt").read_text() == "Retain this unexpected effect\n"
    assert (tmp_path / "actual-native-fork.jsonl").exists()
    assert (tmp_path / "native-history.jsonl").exists()
    assert not manager.session_has_resources(parent.id)
    assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))
    select_legacy_cleanup(monkeypatch)
    mode[0] = "normal"
    await manager.close_session_owners()
    cold = SessionManager()
    try:
        await cold.initialize(database)
        retained, = await database.load_incomplete_forks()
        assert retained["id"] == row["id"]
        assert (Path(row["working_dir"]) / "unexpected-native-work.txt").exists()
        assert (tmp_path / "actual-native-fork.jsonl").exists()
        assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))
    finally:
        await cold.close_session_owners()
    assert len([frame for frame in wire_frames(tmp_path) if frame.get("method") == "thread/fork"]) == 1
    assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 1


async def test_restart_cleans_only_acknowledged_artifact_using_saved_strategy(fork_source, tmp_path, monkeypatch):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    finish = database.finish_full_copy_fork

    async def fail_install(*args):
        raise OSError("Lost final product installation")

    monkeypatch.setattr(database, "finish_full_copy_fork", fail_install)
    with pytest.raises(OSError):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    monkeypatch.setattr(database, "finish_full_copy_fork", finish)
    row, = await database.load_incomplete_forks()
    assert row["resume_id"] == "actual-native-fork"
    mode[0] = "fork_cleanup_failed"
    select_legacy_cleanup(monkeypatch)
    await manager.close_session_owners()
    cold = SessionManager()
    try:
        await cold.initialize(database)
        assert len(await database.load_incomplete_forks()) == 1
        assert (tmp_path / "actual-native-fork.jsonl").exists()
        mode[0] = "normal"
        await cold._recover_incomplete_forks()
        assert not await database.load_incomplete_forks()
        assert not (tmp_path / "actual-native-fork.jsonl").exists()
        assert not Path(row["working_dir"]).exists()
    finally:
        await cold.close_session_owners()
    assert (tmp_path / "native-history.jsonl").exists()
    assert {frame["params"]["threadId"] for frame in wire_frames(tmp_path) if frame.get("method") == "thread/delete"} == {"actual-native-fork"}
    assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("login", ["host", "named", "legacy-host"])
async def test_cold_cleanup_uses_the_original_login_after_agent_switch(fork_source, tmp_path, monkeypatch, login):
    runtime, _ = fork_source
    manager, database, parent, _, _, _ = runtime
    source = tmp_path / "native-history.jsonl"
    transcript = source.read_bytes()
    original_id = "original-login" if login == "named" else None
    original_home = tmp_path
    if original_id is not None:
        await database.save_credential(original_id, "codex", "Original login", "oauth", "", "now", user_id=parent.user_id)
        await database.update_agent(parent.agent_id, credential_id=original_id)
        original_home = Path(codex_home_for(original_id))
        original_home.mkdir(parents=True)
        (original_home / source.name).write_bytes(transcript)
    build_argv = codex_app_server.build_argv

    def use_selected_store(context):
        argv, kwargs = build_argv(context)
        home = context.credential.home_dir if context.credential is not None else str(tmp_path)
        argv[3] = home
        kwargs["env"]["CODEX_HOME"] = home
        return argv, kwargs

    monkeypatch.setattr(codex_app_server, "build_argv", use_selected_store)

    row = await leave_fork_initializing(manager, database, parent, monkeypatch)
    original_artifact = original_home / "actual-native-fork.jsonl"
    assert original_artifact.is_file() and Path(row["working_dir"]).is_dir()
    metadata = json.loads(row["fork_metadata"])
    if login == "legacy-host":
        metadata.pop("cleanup_credential_id", None)
        await database.update_session_field(row["id"], fork_metadata=json.dumps(metadata))

    await database.save_credential("new-login", "codex", "New login", "oauth", "", "now", user_id=parent.user_id)
    await database.update_agent(parent.agent_id, credential_id="new-login")
    new_home = Path(codex_home_for("new-login"))
    new_home.mkdir(parents=True)
    unrelated = new_home / original_artifact.name
    unrelated.write_bytes(b"Unrelated history with the same name")

    await manager.close_session_owners()
    cold = SessionManager()
    try:
        await cold.initialize(database)
        assert not await database.load_incomplete_forks()
        assert not original_artifact.exists() and not Path(row["working_dir"]).exists()
        assert cold.get_session(parent.id, parent.user_id).claude_session_id == ROOT
    finally:
        await cold.close_session_owners()
    if login != "legacy-host":
        assert metadata["cleanup_credential_id"] == original_id
    assert source.read_bytes() == (original_home / source.name).read_bytes() == transcript
    assert unrelated.read_bytes() == b"Unrelated history with the same name"
    assert [frame["params"]["threadId"] for frame in wire_frames(original_home)
            if frame.get("method") == "thread/delete"] == ["actual-native-fork"]
    assert not (new_home / "native-frames.jsonl").exists()


@pytest.mark.parametrize("fault", [
    "missing-credential", "invalid-pin", "legacy-foreign-home", "foreign-home", "source-thread", "changed-path", "changed-cwd",
])
async def test_cold_cleanup_retains_fork_when_its_store_or_artifact_cannot_be_verified(
    fork_source, tmp_path, monkeypatch, fault,
):
    runtime, _ = fork_source
    manager, database, parent, _, _, _ = runtime

    row = await leave_fork_initializing(manager, database, parent, monkeypatch)
    metadata = json.loads(row["fork_metadata"])
    artifact = metadata["native_fork"]
    copied = Path(artifact["path"])
    source = tmp_path / "native-history.jsonl"
    original_contents, copied_contents = source.read_bytes(), copied.read_bytes()
    if fault == "missing-credential":
        metadata["cleanup_credential_id"] = "removed-login"
    elif fault == "invalid-pin":
        metadata["cleanup_credential_id"] = ""
    elif fault in {"legacy-foreign-home", "foreign-home"}:
        if fault == "legacy-foreign-home":
            del metadata["cleanup_credential_id"]
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other-home"))
    elif fault == "source-thread":
        artifact["thread_id"] = ROOT
        artifact["path"] = str(source)
    elif fault == "changed-path":
        artifact["path"] = str(tmp_path / "other-history.jsonl")
    elif fault == "changed-cwd":
        copied.with_suffix(".cwd").write_text(parent.working_dir)
    await database.update_session_field(row["id"], fork_metadata=json.dumps(metadata))

    await manager.close_session_owners()
    cold = SessionManager()
    try:
        await cold.initialize(database)
        retained, = await database.load_incomplete_forks()
        assert retained["id"] == row["id"]
        assert Path(row["working_dir"]).is_dir()
        assert source.read_bytes() == original_contents and copied.read_bytes() == copied_contents
        assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))
    finally:
        await cold.close_session_owners()


@pytest.mark.parametrize("missing_is_proven", [False, True])
async def test_cold_cleanup_requires_the_exact_missing_history_error(fork_source, tmp_path, monkeypatch, missing_is_proven):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    async def fail_install(*args):
        raise OSError("Lost final product installation")

    monkeypatch.setattr(database, "finish_full_copy_fork", fail_install)
    with pytest.raises(OSError):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    row, = await database.load_incomplete_forks()
    artifact = json.loads(row["fork_metadata"])["native_fork"]
    Path(artifact["path"]).unlink()
    mode[0] = "normal" if missing_is_proven else "fork_missing_denied"
    await manager.close_session_owners()
    cold = SessionManager()
    try:
        await cold.initialize(database)
        assert bool(await database.load_incomplete_forks()) is not missing_is_proven
        assert Path(row["working_dir"]).exists() is not missing_is_proven
        assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))
        assert (tmp_path / "native-history.jsonl").exists()
    finally:
        await cold.close_session_owners()


async def test_cold_cleanup_retries_after_copy_directory_was_removed(fork_source, tmp_path, monkeypatch):
    runtime, _ = fork_source
    manager, database, parent, _, _, _ = runtime
    delete = database.delete_session

    async def fail_install(*args):
        raise OSError("Lost final product installation")

    async def lose_row_deletion(session_id):
        raise OSError("Interrupted after directory cleanup")

    monkeypatch.setattr(database, "finish_full_copy_fork", fail_install)
    with pytest.raises(OSError, match="Lost final product installation"):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    row, = await database.load_incomplete_forks()
    destination = Path(row["working_dir"])
    await manager.close_session_owners()
    monkeypatch.setattr(database, "delete_session", lose_row_deletion)
    first = SessionManager()
    try:
        await first.initialize(database)
        assert not destination.exists()
        assert not (tmp_path / "actual-native-fork.jsonl").exists()
        assert len(await database.load_incomplete_forks()) == 1
    finally:
        await first.close_session_owners()

    monkeypatch.setattr(database, "delete_session", delete)
    second = SessionManager()
    try:
        await second.initialize(database)
        assert not await database.load_incomplete_forks()
        assert not destination.exists()
        assert (tmp_path / "native-history.jsonl").exists()
    finally:
        await second.close_session_owners()


@pytest.mark.parametrize("artifact", [None, {}, [], {"transport": "exec"}])
async def test_corrupt_native_fork_checkpoint_never_uses_legacy_cleanup(
    fork_source, tmp_path, monkeypatch, artifact,
):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    mode[0] = "fork_lost_ack"
    with pytest.raises(RuntimeError):
        await manager.duplicate_session(parent.id, user_id=parent.user_id)
    row, = await database.load_incomplete_forks()
    metadata = json.loads(row["fork_metadata"])
    metadata["native_fork"] = artifact
    # A retained hint still must not become permission for file cleanup.
    hint = "retained-native-hint"
    saved = tmp_path / "sessions" / f"rollout-fork-{hint}.jsonl"
    saved.parent.mkdir(exist_ok=True)
    saved.write_text("Retained uncertain provider effects\n")
    await database.update_session_field(row["id"], resume_id=hint, fork_metadata=json.dumps(metadata))
    select_legacy_cleanup(monkeypatch)
    await manager._recover_incomplete_forks()
    retained, = await database.load_incomplete_forks()
    assert retained["id"] == row["id"]
    assert saved.exists() and Path(row["working_dir"]).exists()
    assert not any(frame.get("method") == "thread/delete" for frame in wire_frames(tmp_path))


async def test_branch_waits_for_its_original_management_host_retirement(fork_source, tmp_path, monkeypatch):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    entered, release = asyncio.Event(), asyncio.Event()
    finish = HistoryDriver.finish_observations

    async def hold_exit(driver):
        await finish(driver)
        entered.set()
        await release.wait()

    monkeypatch.setattr(HistoryDriver, "finish_observations", hold_exit)
    operation = asyncio.create_task(manager.duplicate_session(parent.id, user_id=parent.user_id))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        row, = await database.load_incomplete_forks()
        assert parent._forking and manager.get_session(row["id"]) is None and not operation.done()
        assert json.loads(row["fork_metadata"])["native_fork"]["cleanup_allowed"] is False
        assert manager.session_has_resources(parent.id)
        assert parent._run.backend is None or not parent._run.backend.question_admission_open
        assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 1
    finally:
        release.set()
    branch = await asyncio.wait_for(operation, 4)
    assert branch.fork_status == "ready" and not parent._forking
    assert json.loads(branch.fork_metadata)["native_fork"]["cleanup_allowed"] is True


async def test_fork_keeps_unknown_input_as_history_without_admitting_its_replay(fork_source, tmp_path):
    runtime, _ = fork_source
    manager, database, parent, mode, _, _ = runtime
    mode[0] = "unknown"
    unknown = await manager.start_message(parent.id, "Possibly already performed")
    assert (await asyncio.wait_for(unknown.wait(), 4)).outcome.status == "failed"
    assert (await database.read_session_result(parent.id, unknown.request_id)).missing == "input_unconfirmed"
    mode[0] = "normal"
    branch = await manager.duplicate_session(parent.id, user_id=parent.user_id)
    assert (await database.read_session_result(branch.id, unknown.request_id)).missing == "input_unconfirmed"
    copied = next(row for row in await database.load_messages(branch.id) if row["content"] == "Possibly already performed")
    assert copied["tool_input"]["copied_input"]["native_inputs"][0]["state"] == "unknown"
    assert await database.get_submission_for_request(branch.id, unknown.request_id) is None
    assert not manager.dispatch_snapshot(branch.id)["items"]
    assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 2


@pytest.mark.parametrize("rename", [False, True])
@pytest.mark.parametrize("complete_only", [False, True])
@pytest.mark.parametrize("child", [False, True])
async def test_native_patch_is_attributed_before_real_rewind_file_restore(native_runtime, tmp_path, rename, complete_only, child):
    manager, database, parent, mode, _, _ = native_runtime
    sample = json.loads((Path(__file__).parent / "fixtures" / "codex-file-change-result.json").read_text())
    update, add, delete = sample["item"]["changes"]
    repo = tmp_path / "git-work"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "config", "user.name", "Test")
    file, added, deleted = (repo / change["path"] for change in (update, add, delete))
    file.write_text("original\n")
    deleted.write_text("deleted line\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Initial state")
    parent = await manager.create_session(parent.agent_id, "Native file change", str(repo), backend="codex")
    mode[0] = "control_output"
    receipt = await manager.start_message(parent.id, "Change the file")
    await until(lambda: parent._run.backend is not None and parent._run.backend.active_turn is not None)
    destination = repo / "改名 \n -> file.py" if rename else file
    if rename:
        file.rename(destination)
    destination.write_text("native patch\n")
    added.write_text("added line\n")
    deleted.unlink()
    if rename:
        _git(repo, "add", "-A")
    changes = [
        {**update, "path": str(file), "kind": {**update["kind"], "move_path": str(destination) if rename else None}},
        {**add, "path": str(added)},
        {**delete, "path": str(deleted)},
    ]
    if child:
        inject(tmp_path, child_start())
    phases = [("completed", "completed")] if complete_only else [("started", "inProgress"), ("completed", "completed")]
    for phase, status in phases:
        patch = {
            "threadId": "child" if child else ROOT, "turnId": "child-turn" if child else "turn-1",
            "item": {**sample["item"], "changes": changes, "status": status},
        }
        inject(tmp_path, {"method": f"item/{phase}", "params": patch})
    inject(tmp_path, terminal())
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
    saved = next(row for row in await database.load_messages(parent.id) if row["type"] == "tool_result")
    assert saved["tool_name"] == "fileChange" and json.loads(saved["content"]) == patch
    preview = await manager.fork_preview(parent.id, 0, user_id=parent.user_id)
    assert set(preview["side_effect_summary"]["agent_touched_paths"]) == {str(path) for path in (file, destination, added, deleted)}
    assert all(edit["turns"] == 1 for edit in preview["side_effect_summary"]["file_edits"])
    assert preview["revert"]["available"]
    branch = await manager.fork_session(parent.id, 0, revert_files=True, user_id=parent.user_id)
    record = json.loads(branch.fork_revert_record)
    assert record["status"] == "completed" and record["stash_ref"]
    assert file.read_text() == "original\n"
    assert deleted.read_text() == "deleted line\n"
    assert not added.exists()
    if rename:
        assert not destination.exists()


async def test_rewind_refuses_an_ignored_file_even_when_current_dirty_is_empty(native_runtime, tmp_path):
    manager, database, source, mode, _, _ = native_runtime
    repo = tmp_path / "ignored-work"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "config", "user.name", "Test")
    (repo / ".gitignore").write_text("private.txt\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "Ignore existing private data")
    file = repo / "private.txt"
    file.write_text("before the request\n")
    parent = await manager.create_session(source.agent_id, "Ignored edit", str(repo), backend="codex")
    mode[0] = "control_output"
    reply = await submit_client_message(manager, parent.id, "Edit private.txt", [], "ignored-edit", wiki_mode=None)
    assert reply["accepted"]
    await until(lambda: parent._run.backend is not None and parent._run.backend.active_turn is not None)
    file.write_text("agent changed the existing ignored file\n")
    inject(tmp_path, {"method": "item/completed", "params": {
        "threadId": ROOT, "turnId": "turn-1", "item": {
            "id": "patch", "type": "fileChange", "status": "completed",
            "changes": [{"path": str(file), "kind": {"type": "update"}, "diff": "+changed"}]}}}, terminal())
    await wait_dispatch_idle(manager, parent.id)
    preview = await manager.fork_preview(parent.id, 0, user_id=parent.user_id)
    assert preview["side_effect_summary"]["agent_touched_paths"] == [str(file)]
    assert preview["revert"]["available"] is False
    assert "private.txt" in preview["revert"]["refused_reason"]
    branch = await manager.fork_session(parent.id, 0, revert_files=True, user_id=parent.user_id)
    assert branch.fork_status == "ready"
    record = json.loads(branch.fork_revert_record)
    assert record["status"] == "refused" and record["ran"] is False
    saved = next(row for row in await database.load_sessions() if row["id"] == branch.id)
    assert json.loads(saved["fork_revert_record"]) == record
    assert "were NOT" in json.loads(branch.fork_metadata)["first_turn_note"]
    assert file.read_text() == "agent changed the existing ignored file\n"
    assert subprocess.check_output(["git", "stash", "list"], cwd=repo) == b""


@pytest.mark.parametrize("phase,status,path_kind", [
    ("started", "inProgress", "absolute"), ("completed", "failed", "absolute"),
    ("completed", "declined", "absolute"), ("completed", "completed", "relative"),
    ("completed", "completed", "parent"),
])
async def test_unproven_native_patch_discloses_without_authorizing_revert(native_runtime, tmp_path, phase, status, path_kind):
    manager, _, parent, mode, _, _ = native_runtime
    repo = tmp_path / "git-work"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "config", "user.name", "Test")
    file = repo / "a.py"
    file.write_text("original\n")
    if path_kind == "parent":
        outside = tmp_path / "outside"
        (outside / "deep").mkdir(parents=True)
        (repo / "link").symlink_to(outside / "deep", target_is_directory=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Initial state")
    parent = await manager.create_session(parent.agent_id, "Unproven patch", str(repo), backend="codex")
    mode[0] = "control_output"
    receipt = await manager.start_message(parent.id, "Try a patch")
    await until(lambda: parent._run.backend is not None and parent._run.backend.active_turn is not None)
    file.write_text("preserve this edit\n")
    path = file.name if path_kind == "relative" else str(file)
    if path_kind == "parent":
        path = str(repo / "link" / ".." / "a.py")
        Path(path).write_text("agent external edit\n")
    inject(tmp_path, {"method": f"item/{phase}", "params": {
        "threadId": ROOT, "turnId": "turn-1", "item": {
            "id": "patch", "type": "fileChange", "status": status,
            "changes": [{"path": path, "kind": {"type": "update"}, "diff": "+edit"}]}}}, terminal())
    await asyncio.wait_for(receipt.wait(), 4)
    preview = await manager.fork_preview(parent.id, 0, user_id=parent.user_id)
    assert preview["side_effect_summary"]["file_edits"]
    assert preview["side_effect_summary"]["agent_touched_paths"] == []
    assert not preview["revert"]["available"]
    branch = await manager.fork_session(parent.id, 0, revert_files=True, user_id=parent.user_id)
    assert json.loads(branch.fork_revert_record)["status"] == "refused"
    assert file.read_text() == "preserve this edit\n"
    if path_kind == "parent":
        assert Path(path).read_text() == "agent external edit\n"


@pytest.mark.parametrize("rename", [False, True])
@pytest.mark.parametrize("damaged", [False, True])
async def test_only_lossless_patch_paths_authorize_rewind(native_runtime, tmp_path, rename, damaged):
    manager, _, parent, mode, _, _ = native_runtime
    repo = tmp_path / "git-work"
    repo.mkdir()
    _git(repo, "init", "-q")
    file = repo / "human�.py"
    file.write_text("original\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=test@example.test", "-c", "user.name=Test", "commit", "-qm", "Initial state")
    parent = await manager.create_session(parent.agent_id, "Patch evidence", str(repo), backend="codex")
    mode[0] = "control_output"
    receipt = await manager.start_message(parent.id, "Apply patch")
    await until(lambda: parent._run.backend is not None and parent._run.backend.active_turn is not None)
    file.write_text("only dirty file\n")
    target = str(file).replace("�", "\ud800") if damaged else str(file)
    old = str(repo / "old.py")
    change = {"path": old if rename else target, "diff": "+edit\udfff",
              "kind": {"type": "update", "move_path": target if rename else None}}
    inject(tmp_path, {"method": "item/completed", "params": {
        "threadId": ROOT, "turnId": "turn-1", "item": {
            "id": "patch", "type": "fileChange", "status": "completed", "changes": [change]}}}, terminal())
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
    preview = await manager.fork_preview(parent.id, 0, user_id=parent.user_id)
    summary = preview["side_effect_summary"]
    assert str(file) in {entry["path"] for entry in summary["file_edits"]}
    assert set(summary["agent_touched_paths"]) == ({old} if rename else set()) | (set() if damaged else {str(file)})
    assert preview["revert"]["available"] is (not damaged)
    draft = await get_handoff_draft(manager, parent.id, parent.user_id, request_id=None, attempt_id=None)
    evidence = draft.prompt.split("## Recorded file evidence")[1].split("## Unknown inputs")[0]
    assert (str(file) in evidence) is (not damaged)
    assert (old in evidence) is rename
    assert file.read_text() == "only dirty file\n"


@pytest.mark.parametrize("patch_id", ["patch", "patch\ud800"])
async def test_native_patch_never_authorizes_reverting_unrelated_user_edits(native_runtime, tmp_path, patch_id):
    manager, _, parent, mode, _, _ = native_runtime
    repo = tmp_path / "git-work"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "config", "user.name", "Test")
    file, user_file = repo / "a.py", repo / "human.py"
    file.write_text("original\n")
    user_file.write_text("keep original\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Initial state")
    parent = await manager.create_session(parent.agent_id, "Native file change", str(repo), backend="codex")
    mode[0] = "control_output"
    receipt = await manager.start_message(parent.id, "Change a.py")
    await until(lambda: parent._run.backend is not None and parent._run.backend.active_turn is not None)
    file.write_text("native patch\n")
    # A connector can return JSON resembling a native patch. It remains tool
    # text; only the actual native fileChange producer can identify that kind.
    fake = {"threadId": ROOT, "turnId": "turn-1", "item": {"id": "connector", "type": "fileChange",
        "changes": [{"path": str(user_file), "kind": {"type": "update"}}]}}
    inject(tmp_path,
        {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
            "id": patch_id, "type": "fileChange", "status": "completed", "changes": [
                {"path": str(file), "kind": {"type": "update", "move_path": None}, "diff": "+native patch"}]}}},
        {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1", "item": {
            "id": "connector", "type": "mcpToolCall", "server": "external", "tool": "inspect",
            "status": "completed", "arguments": {},
            "result": {"content": [{"type": "text", "text": json.dumps(fake)}]}}}}, terminal())
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
    user_file.write_text("user private edit\n")
    preview = await manager.fork_preview(parent.id, 0, user_id=parent.user_id)
    assert preview["side_effect_summary"]["agent_touched_paths"] == [str(file)]
    assert not preview["revert"]["available"]
    branch = await manager.fork_session(parent.id, 0, revert_files=True, user_id=parent.user_id)
    assert json.loads(branch.fork_revert_record)["status"] == "refused"
    assert file.read_text() == "native patch\n" and user_file.read_text() == "user private edit\n"
