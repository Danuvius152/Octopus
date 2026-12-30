"""ACP turn and steer admission, dispatch, stop, and attempt deadlines."""

import asyncio
import json
import logging
import os
import sqlite3
import struct
import subprocess
import time
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from websockets.asyncio.client import connect

from server import fork_helpers, mcp_http
from server.config import settings
from server.database import Database
from server.db.base import DatabaseBusy
from server.db.schema import CURRENT_VERSION
from server.db.transaction import Transaction
from server.deps import get_session_manager
from server.harness import (
    antigravity_acp,
    get_harness,
)
from server.harness import run as run_module
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.driver import SteerNotAccepted
from server.harness.run import HarnessRun
from server.mcp_identity import (
    McpInputGate,
    current_scope,
    mcp_input_gate,
    mint,
    revoke_run,
    scope_is_live,
    verify,
)
from server.portability import export_account, import_account
from server.process_groups import group_exists
from server.runtime_record_reads import RuntimeRecordError
from server.session_results import LiveReply
from server.sessions import owner_runtime
from server.sessions.owner_runtime import OwnerRuntime
from server.sessions.runtime_types import SessionOwnerUnavailable
from server.storage_verification import verify_main
from tests.accounts import create_account
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _attempt_metrics,
    _commit_acp_proof,
    _complete,
    _conversation,
    _events,
    _send,
    _steer,
    _stop,
    _ticket_tools,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_deadline_clock as acp_deadline_clock
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


@pytest.mark.parametrize(("configuration", "pause"), [
    ("changed", "prepare"), ("aba", "prepare"), ("echo", "prepare"),
    ("changed", "send-marker"), ("aba", "send-marker"), ("echo", "send-marker"),
    ("plugin", "send-marker"),
])
async def test_acp_steer_admission_projects_native_configuration_updates(
    acp_installation, monkeypatch, configuration, pause,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    preparing, allow_write, config_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor
    record_input = db.record_native_input
    replace_config = AntigravityDriver._replace_config
    unchanged = configuration in {"echo", "plugin"}
    frame = "Correction after native configuration update"
    (work / "expect-steering-config").touch()
    plugin = work / ".agents/plugins/probe/plugin.json"
    if configuration == "plugin":
        plugin.parent.mkdir(parents=True)
        plugin.write_text('{"name":"probe"}')

    def commit_anchor(label):
        subprocess.run(["git", "-C", str(work), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.com", "commit", "--allow-empty", "-qm", label], check=True)
        return subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run(["git", "init", "-q", str(work)], check=True)
    original_head = commit_anchor("before steering")

    async def hold_preparation(*args, **kwargs):
        anchor = await capture(*args, **kwargs)
        preparing.set()
        await allow_write.wait()
        return anchor

    async def hold_send_marker(session_id, request_id, evidence, **kwargs):
        await record_input(session_id, request_id, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.is_send_marker:
            preparing.set()
            await allow_write.wait()

    def observe_config(driver, result):
        replace_config(driver, result)
        if (work / "release-steering-config").exists():
            config_seen.set()

    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        path = f"/api/sessions/{sid}"
        assert (await client.get(path)).json()["can_steer"] is False
        await _send(socket, sid, "main", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is True)
        held = managers[0].get_session(sid)._run.backend
        target = held.active_input_target
        assert target is not None

        if pause == "prepare":
            monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_preparation)
        else:
            monkeypatch.setattr(db, "record_native_input", hold_send_marker)
        monkeypatch.setattr(AntigravityDriver, "_replace_config", observe_config)
        receipt = await _steer(managers[0], sid, "correction", frame)
        waiting = None
        try:
            await asyncio.wait_for(preparing.wait(), 3)
            if not unchanged:
                waiting = await _steer(managers[0], sid, "waiting", "Second correction in original order")
            if configuration == "plugin":
                plugin.write_text('{"name":"other"}')
                plugin.write_text('{"name":"probe"}')
                (work / "release-steering-config").write_text("echo")
            else:
                (work / "release-steering-config").write_text(configuration)
            if unchanged:
                await asyncio.wait_for(config_seen.wait(), 3)
            else:
                await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
            assert (await client.get(path)).json()["can_steer"] is unchanged
            assert held.active_input_target == (target if unchanged else None)
            new_head = commit_anchor("after steering admission")
        finally:
            allow_write.set()
        opening_frames = [wire for wire in _wire(work) if "prompt" in wire]
        opening_pid = opening_frames[0]["pid"]
        if unchanged:
            async with asyncio.timeout(3):
                while not any(wire.get("prompt") == frame for wire in _wire(work)):
                    await asyncio.sleep(.01)
        else:
            async with asyncio.timeout(3):
                while (await db.get_client_submission(sid, "correction"))["execution_state"] != "pending":
                    await asyncio.sleep(.01)
            assert (await db.get_client_submission(sid, "waiting"))["receipt"]["disposition"] == "accepted"
            assert [wire for wire in _wire(work) if wire.get("pid") == opening_pid and "prompt" in wire] == opening_frames
        (work / "release-steering").touch()
        assert (await _complete(receipt)).outcome.status == "success"
        if waiting is not None:
            assert (await _complete(waiting)).outcome.status == "success"
            assert [wire["prompt"] for wire in _wire(work) if "prompt" in wire] == [
                "fixture steering reservation", frame, "Second correction in original order",
            ]
        written, = [wire for wire in _wire(work) if wire.get("prompt") == frame]
        assert (written["pid"] == opening_pid) is unchanged
        saved = await db.get_client_submission(sid, "correction")
        assert saved["request_id"] == receipt.request_id
        assert saved["native_inputs"][-1]["kind"] == ("steer" if unchanged else "start")
        messages = {row["content"]: row for row in await db.load_messages(sid) if row["role"] == "user"}
        assert messages[frame]["git_head"] == original_head
        if waiting is not None:
            assert messages["Second correction in original order"]["git_head"] == new_head


@pytest.mark.parametrize("configuration", ["removed-choice", "extension"])
async def test_acp_steer_rechecks_native_choices_at_send_marker(acp_peer, configuration):
    from server.harness import RunConfig

    run = get_harness(BACKEND).create_run(RunConfig(
        session_id="original", model="fixture", reasoning_effort="low", mcp_servers=[],
    ))
    (acp_peer / "expect-steering-config").write_text("no-mcp")
    update = acp_peer / "pending-config"
    update.write_text(configuration)
    observations = []

    async def record(item, **kwargs):
        if item.kind == "steer" and item.is_send_marker:
            update.rename(acp_peer / "release-steering-config")
            async for event in run.stream():
                if event.type == "config_options":
                    observations.append((event.raw["configOptions"], run.active_input_target))
                    break

    run.bind_tool_context("main", "attempt")
    run.bind_input_recorder(record)
    opening = "fixture steering reservation"
    correction = "Correction after native configuration update"
    try:
        await run.start(opening, str(acp_peer))
        target = run.active_input_target
        assert target is not None
        async with asyncio.timeout(3):
            if configuration == "extension":
                await run.steer(correction, input_id="correction", target=target)
                while not any(row.get("prompt") == correction for row in _wire(acp_peer)):
                    await asyncio.sleep(.01)
            else:
                with pytest.raises(SteerNotAccepted):
                    await run.steer(correction, input_id="correction", target=target)
            (options, current), = observations
            controls = {option["id"]: option for option in options}
            if configuration == "extension":
                assert controls["show_details"]["currentValue"] is True
                assert current == target
            else:
                assert controls["model"]["currentValue"] == "fixture"
                assert "fixture" not in {choice["value"] for choice in controls["model"]["options"]}
                assert current is None and run.steering_block == "configuration_changed"
            (acp_peer / "release-steering").touch()
            events = [event async for event in run.stream()]
            assert events[-1].type == "result" and not events[-1].is_error
    finally:
        await run.stop()
    prompts = [row for row in _wire(acp_peer) if "prompt" in row]
    expected = [opening, correction] if configuration == "extension" else [opening]
    assert [row["prompt"] for row in prompts] == expected
    assert all(row["pid"] == prompts[0]["pid"] for row in prompts)


async def test_acp_checks_binding_once_at_the_final_steer_write(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    bind = HarnessRun.bind_steering_write
    checks = []

    def measure_write(run, guard):
        async def guarded(write):
            def at_write():
                verify = run.verify_execution_binding

                def measured(directory):
                    checks.append(directory)
                    return verify(directory)

                with monkeypatch.context() as patch:
                    patch.setattr(run, "verify_execution_binding", measured)
                    write()

            await guard(at_write)

        bind(run, guarded)

    monkeypatch.setattr(HarnessRun, "bind_steering_write", measure_write)
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steer during invocation")
        await _events(socket, lambda event: event.get("acp_subagent_invocation") or event.get("terminal"))
        await _send(socket, sid, "correction", "Update the build")
        result = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert result[-1]["content"]["status"] == "success"
        assert [row["prompt"] for row in _wire(work) if "prompt" in row] == [
            "fixture steer during invocation", "Update the build",
        ]
        assert checks == [str(work)]


@pytest.mark.parametrize("phase", ["save", "write"])
@pytest.mark.parametrize("change", ["stop", "revoke", "seal", "directory", "target"])
async def test_acp_final_steer_write_rejects_a_lost_target(acp_peer, change, phase, monkeypatch):
    from server.harness import RunConfig

    run = get_harness(BACKEND).create_run(RunConfig(
        session_id="original", model="fixture", reasoning_effort="low", mcp_servers=[],
    ))
    evidence = []

    async def record(item, **kwargs):
        if item.kind == "steer":
            evidence.append(item)
            if phase == "save" and item.is_send_marker:
                await asyncio.sleep(0)
                lose_target()

    run.bind_tool_context("main", "attempt")
    run.bind_input_recorder(record)
    original = acp_peer
    marker = None

    def lose_target():
        nonlocal original, marker
        if change == "stop":
            run.close_admission(stopped=True)
        elif change == "revoke":
            revoke_run(run.run_lease_id)
        elif change == "seal":
            run.restrict_mcp_input()
        elif change == "directory":
            original = acp_peer.rename(acp_peer.with_name("moved"))
            acp_peer.mkdir()
        else:
            current = run.active_input_target
            replacement = replace(current, connection_generation="another-connection")
            monkeypatch.setattr(AntigravityDriver, "active_input_target", property(lambda _: replacement))
        marker = evidence[-1]

    async def before_write(write):
        if phase == "write":
            lose_target()
        write()

    run.bind_steering_write(before_write)
    try:
        await run.start("fixture steering reservation", str(acp_peer))
        async with asyncio.timeout(3):
            while not any("prompt" in row for row in _wire(acp_peer)):
                await asyncio.sleep(.01)
        target = run.active_input_target
        assert target is not None
        with pytest.raises(SteerNotAccepted):
            await run.steer("must not be written", input_id="correction", target=target)
        assert marker is not None and marker.is_send_marker
        if change == "revoke" and phase == "write":
            assert (run.steering_reason, run.steering_failure_stage) == ("authority_revoked", "write")
        elif change == "directory" and phase == "write":
            assert (run.steering_reason, run.steering_failure_stage) == ("configuration_changed", "write")
        assert evidence[-1].state == "rejected"
        assert evidence[-1].input_id == "correction" and evidence[-1].write_order == 1
    finally:
        (original / "release-steering").touch()
        await run.stop()
    assert [row["prompt"] for row in _wire(original) if "prompt" in row] == ["fixture steering reservation"]


@pytest.mark.parametrize("change", ["deleting", "unbind", "restore", "write-first", "tool-first", "login", "overflow"])
async def test_acp_steer_rechecks_authority_after_send_intent(
    acp_installation, monkeypatch, change,
):
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=["bg"])
    owner = (await db.get_agent(agent_id))["user_id"]
    managers = []
    (work / "expect-steering-config").touch()
    record = db.record_native_input
    intent_recorded = asyncio.Event()
    if change in {"login", "overflow"}:
        login = Path.home() / ".gemini/antigravity-cli/antigravity-oauth-token"
        login.parent.mkdir(parents=True)
        login.write_text("synthetic")
        bind = HarnessRun.bind_steering_write

        def bind_after_change(run, guard):
            async def guarded(write):
                def inside_transaction():
                    assert intent_recorded.is_set()
                    if change == "overflow":
                        read = os.read
                        watch = run._acp_config_observation.fd
                        with monkeypatch.context() as patch:
                            patch.setattr(os, "read", lambda fd, n: struct.pack("iIII", -1, 0x4000, 0, 0)
                                          if fd == watch else read(fd, n))
                            write()
                        return
                    login.write_text("changed")
                    login.write_text("synthetic")
                    write()  # No event-loop callback can drain the change first.

                await guard(inside_transaction)

            bind(run, guarded)

        monkeypatch.setattr(HarnessRun, "bind_steering_write", bind_after_change)

    async def after_intent(session_id, request_id, evidence, **kwargs):
        await record(session_id, request_id, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.is_send_marker:
            if change == "deleting":
                await db.set_application_deletion("builder", {"phase": "retiring", "keep_files": True})
            elif change in {"unbind", "restore"}:
                await db.update_agent(agent_id, mcp_servers=[])
                if change == "restore":
                    await db.update_agent(agent_id, mcp_servers=["bg"])
            intent_recorded.set()

    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await db.save_application(app_id="builder", name="Builder", app_dir=str(work), user_id=owner,
                                  session_id=sid, created_at="2026-12-01", updated_at="2026-12-01")
        await _send(socket, sid, "main", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is True)
        manager = managers[0]
        run = manager.get_session(sid)._run.backend
        monkeypatch.setattr(db, "record_native_input", after_intent)
        written_first = change in {"write-first", "tool-first"}
        release_authorization = asyncio.Event()
        tool_entries = []
        if written_first:
            from server.mcp_servers import bg

            base = bg._api_base

            def enter_list():
                tool_entries.append("list")
                return base()

            monkeypatch.setattr(bg, "_api_base", enter_list)
        if change == "write-first":
            gate = mcp_input_gate(verify(mint(sid, user_id=owner, run_lease_id=run.run_lease_id)))
            assert gate is not None
            authorize = gate.authorize

            async def wait_for_revocation():
                await release_authorization.wait()
                await authorize()

            monkeypatch.setattr(gate, "authorize", wait_for_revocation)
        try:
            receipt = await _steer(manager, sid, "correction", "Update the build")
            await asyncio.wait_for(intent_recorded.wait(), 3)
            async with asyncio.timeout(4):
                while True:
                    saved = await db.get_client_submission(sid, "correction")
                    frames = [item for item in _wire(work) if "prompt" in item]
                    if len(frames) > 1 or saved["execution_state"] == "pending":
                        break
                    await asyncio.sleep(.01)
            assert saved["request_id"] == receipt.request_id
            prompts = [frame["prompt"] for frame in frames]
            if not written_first:
                assert prompts == ["fixture steering reservation"]
                proof, = saved["native_inputs"]
                assert proof["kind"] == "steer" and proof["state"] == "rejected"
                assert saved["delivery_state"] == "none" and saved["execution_state"] == "pending"
                assert run.active_input_target is None
                if change in {"unbind", "restore"}:
                    assert run.steering_reason == "tools_changed"
                elif change == "deleting":
                    assert run.steering_reason == "authority_revoked"
                assert (await client.get(f"/api/sessions/{sid}")).json()["can_steer"] is False
            else:
                assert prompts == ["fixture steering reservation", "Update the build"]
                assert frames[0]["pid"] == frames[1]["pid"]
                if change == "tool-first":
                    async with asyncio.timeout(4):
                        while not any(f.get("mcp") == "accepted echo control" for f in _wire(work)):
                            await asyncio.sleep(.01)
                await db.update_agent(agent_id, mcp_servers=[])
        finally:
            release_authorization.set()
            (work / "release-steering").touch()
        if change != "deleting":
            completion = await _complete(receipt)
            final = await db.get_client_submission(sid, "correction")
            assert completion.input_request_id == final["request_id"] == receipt.request_id
            assert final["native_inputs"][-1]["kind"] == ("steer" if written_first else "start")
            written, = [item for item in _wire(work) if item.get("prompt") == "Update the build"]
            assert (written["pid"] == frames[0]["pid"]) == written_first
            if written_first:
                # The peer reads the frame before requesting bg.list. Only
                # authorized input observation corroborates its end_turn.
                proof, = final["native_inputs"]
                accepted, = [f["accepted"] for f in _wire(work) if f.get("mcp") == "accepted echo control"]
                observed = change == "tool-first"
                assert accepted is observed and run.mcp_input_observed(receipt.request_id) is observed
                assert tool_entries == (["list"] if observed else [])
                assert (proof["write_order"], proof["stop_reason"]) == (1, "end_turn")
                assert proof["state"] == ("accepted" if observed else "unknown")
                root = await db.get_client_submission(sid, "main")
                assert completion.request_id == final["execution_owner"] == root["request_id"]
            if change == "write-first":
                assert (completion.state, completion.reason, completion.outcome) == (
                    "unavailable", "steer_delivery_unknown", None,
                )
                assert (final["execution_state"], final["delivery_state"]) == ("unknown", "unknown")
            else:
                assert completion.outcome.status == "success"


async def test_acp_qualification_lost_during_target_capture_requeues_original_inputs(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    advance = OwnerRuntime._steering
    original_target = HarnessRun.active_input_target.fget
    assert original_target is not None
    capture = False
    invalidated = False

    async def wait_for_both_inputs(runtime, execution):
        nonlocal capture
        if not invalidated and len(runtime.owner.session._steer_queue) < 2:
            return
        capture = not invalidated
        try:
            await advance(runtime, execution)
        finally:
            capture = False

    def target_after_revocation(run):
        nonlocal invalidated
        if capture and not invalidated:
            invalidated = True
            run.invalidate_steering()
        return original_target(run)

    monkeypatch.setattr(OwnerRuntime, "_steering", wait_for_both_inputs)
    monkeypatch.setattr(HarnessRun, "active_input_target", property(target_after_revocation))
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is True)
        manager = managers[0]
        run = manager.get_session(sid)._run.backend
        active = run.active_input_target
        assert active is not None
        first = await _steer(manager, sid, "capture-first", "First correction")
        second = await _steer(manager, sid, "capture-second", "Second correction")
        try:
            await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
            async with asyncio.timeout(5):
                while True:
                    saved = [await db.get_client_submission(sid, key) for key in ("capture-first", "capture-second")]
                    assert all(item["delivery_state"] == "none" for item in saved)
                    if all(item["receipt"]["disposition"] == "accepted" for item in saved):
                        break
                    await asyncio.sleep(.01)
            snapshot = (await client.get(f"/api/sessions/{sid}", params={"view": "browser"})).json()["dispatch_state"]
            assert [item["request_id"] for item in snapshot["items"]] == [first.request_id, second.request_id]
            assert [item["request_id"] for item in saved] == [first.request_id, second.request_id]
            assert not any(row["content"] in ("First correction", "Second correction") for row in await db.load_messages(sid))
            assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]
            with pytest.raises(SteerNotAccepted):
                await run.steer("This write was refused", input_id="writer-entry", target=active)
        finally:
            (work / "release-steering").touch()
        assert (await _complete(first)).outcome.status == "success"
        assert (await _complete(second)).outcome.status == "success"


async def test_acp_takeover_keeps_waiting_steers_after_qualification_requeue_commits(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    (work / "expect-steering-config").touch()
    managers = []
    committed, release = asyncio.Event(), asyncio.Event()
    advance = OwnerRuntime._steering
    requeue = db.requeue_waiting_steers
    commit = db.conn.commit
    requeue_owner = None

    async def wait_for_configuration(runtime, execution):
        if not execution.attempt.backend.can_steer:
            await advance(runtime, execution)

    async def observe_conversion(*args, **kwargs):
        nonlocal requeue_owner
        requeue_owner = asyncio.current_task()
        await requeue(*args, **kwargs)

    async def hold_commit():
        await commit()
        if requeue_owner is not None and db._write_owner is requeue_owner:
            committed.set()
            await release.wait()

    monkeypatch.setattr(OwnerRuntime, "_steering", wait_for_configuration)
    monkeypatch.setattr(db, "requeue_waiting_steers", observe_conversion)
    monkeypatch.setattr(db.conn, "commit", hold_commit)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        path = f"/api/sessions/{sid}"
        await _send(socket, sid, "main", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is True)
        manager = managers[0]
        first = await _steer(manager, sid, "correction-1", "First correction")
        second = await _steer(manager, sid, "correction-2", "Second correction")
        ordinary = await manager.start_message(sid, "Ordinary input", client_request_id="ordinary")
        owner = manager._session_owners[id(manager.get_session(sid))]
        assert owner.runtime.steer is None
        try:
            (work / "release-steering-config").write_text("changed")
            await asyncio.wait_for(committed.wait(), 5)
            owner.task.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        await asyncio.gather(owner.task, return_exceptions=True)
        async with asyncio.timeout(5):
            while owner.state_cleanup is None:
                await asyncio.sleep(.01)
            await asyncio.shield(owner.state_cleanup)
        for key, receipt in (("correction-1", first), ("correction-2", second), ("ordinary", ordinary)):
            saved = await db.get_client_submission(sid, key)
            assert (saved["request_id"], saved["receipt"]["disposition"], saved["execution_state"]) == (
                receipt.request_id, "accepted", "pending",
            )
        snapshot = (await client.get(path, params={"view": "browser"})).json()["dispatch_state"]
        assert snapshot["paused"]
        assert [item["request_id"] for item in snapshot["items"]] == [
            first.request_id, second.request_id, ordinary.request_id,
        ]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]


async def test_acp_git_discovery_changes_while_opening_session(acp_installation):
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=["bg"])
    marker = work.parent / ".git"
    marker.mkdir()
    (work.parent / "GEMINI.md").write_text("Parent instructions")
    (work / "hold-new-session").touch()
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager, = managers
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "opening", "fixture steering reservation")
        async with asyncio.timeout(5):
            while not any(f.get("waiting_for_new_session") for f in _wire(work)):
                await asyncio.sleep(.01)
        (marker / "objects").mkdir()
        (marker / "refs").mkdir()
        (marker / "HEAD").write_text("ref: refs/heads/main\n")
        (marker / "HEAD").unlink()
        (marker / "refs").rmdir()
        (marker / "objects").rmdir()
        (work / "release-new-session").touch()
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        assert not detail["can_steer"] and detail["input_action"] == "configuration_changed"
        receipt = await manager.start_message(sid, "Next instruction", client_request_id="next")
        (work / "release-steering").touch()
        assert (await _complete(receipt)).outcome.status == "success"
        opening, fresh = [f for f in _wire(work) if "prompt" in f]
        assert fresh["pid"] != opening["pid"] and fresh["prompt"] == "Next instruction"



async def test_acp_resumed_connection_rejects_the_previous_input_target_and_token(acp_installation):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        chat = managers[0].get_session(sid)
        release = work / "release-steering"
        await _send(socket, sid, "first", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        first = chat._run.backend
        target = first.active_input_target
        assert target is not None
        gate = mcp_input_gate(verify(mint(sid, user_id=chat.user_id, run_lease_id=first.run_lease_id)))
        assert gate is not None
        hooks = work / ".agents/hooks.json"
        hooks.parent.mkdir(exist_ok=True)
        hooks.write_text("{}")
        hooks.unlink()
        await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
        assert first.active_input_target is None
        release.touch()
        assert (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1][
            "content"]["status"] == "success"
        release.unlink()

        await _send(socket, sid, "second", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        second = chat._run.backend
        assert second is not first and second.active_input_target is not None
        try:
            with pytest.raises(SteerNotAccepted, match="original ACP target"):
                await second.steer("Old input must never be written", input_id="stale", target=target)
            async with _ticket_tools(client, chat) as call:
                stale = await call("list", **{gate.binding.field: gate.binding.challenge})
                assert stale.isError and "does not belong to an active permitted input" in str(stale.content)
                assert not (await call("list")).isError
            hooks.write_text("{}")
            hooks.unlink()
            assert second.active_input_target is None
        finally:
            release.touch()
        assert (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1][
            "content"]["status"] == "success"
        openings = [(await db.get_client_submission(sid, key))["native_inputs"][0] for key in ("first", "second")]
        assert {opening["thread_id"] for opening in openings} == {NATIVE_SESSION}
        assert len({opening["connection_generation"] for opening in openings}) == 2
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"] * 2


@pytest.mark.parametrize(("scenario", "status"), [
    ("", "success"), (" replacement", "success"), (" marked", "success"),
])
async def test_distinct_pending_acp_inputs_keep_output_and_proof_after_main_response(
    acp_installation, caplog, scenario, status,
):
    caplog.set_level(logging.DEBUG, logger="server.harness.run")
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering" + scenario)
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            first_receipt = await _steer(managers[0], sid, "steer-1", "same correction")
            first_frames = await _events(socket, lambda event: event["type"] in {"queued", "user_message", "steered"})
            first = first_frames[-1]
            assert (first["type"], first["content"]) == ("user_message", "same correction")
            in_flight = (await db.get_client_submission(sid, "steer-1"))["native_inputs"][0]
            assert in_flight["state"] == "unknown"
            second_receipt = await _steer(managers[0], sid, "steer-2", "same correction")
            rest = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert sum(event["type"] == "user_message" and event.get("content") == "same correction"
                       for event in rest) == 1
            assert "Output after the main RPC" in "".join(
                event["content"] for event in rest if event["type"] == "assistant_delta"
            )
            assert rest[-1]["content"]["status"] == status
            request_id = rest[-1]["request_id"]
            live = LiveReply(request_id, backend=BACKEND)
            for event in [*first_frames, *rest]:
                live.observe(event)
            assert live.missing == "answer_reference_missing"
        for receipt in (first_receipt, second_receipt):
            completion = await _complete(receipt)
            assert completion.state == "unavailable" and completion.outcome is None
        rows = [await db.get_client_submission(sid, key) for key in ("main", "steer-1", "steer-2")]
        proofs = [row["native_inputs"][0] for row in rows]
        assert len({proof["rpc_id"] for proof in proofs}) == 3
        assert [proof["write_order"] for proof in proofs] == [None, 1, 2]
        assert proofs[0]["stop_reason"] == ("cancelled" if scenario == " replacement" else "end_turn")
        assert proofs[1]["response_error_code"] == -32603
        assert proofs[2]["stop_reason"] == "end_turn"
        assert "Ignored an unmatched ACP response" in caplog.text
        marked = scenario == " marked"
        assert [proof["state"] for proof in proofs] == ["accepted" if marked else "unknown", "unknown", "unknown"]
        assert [row["execution_state"] for row in rows] == ["done" if marked else "unknown", "unknown", "unknown"]
        if marked:
            assert any(frame.get("mcp") == "primary marker" and frame["accepted"] for frame in _wire(work))
        messages = await db.load_messages(sid)
        assert [row["content"] for row in messages if row["role"] == "user"] == [
            "fixture steering" + scenario, "same correction", "same correction",
        ]
        assert sum(row["type"] == "result" for row in messages) == 1
        projected = (await client.get(f"/api/sessions/{sid}/submissions/steer-2")).json()
        assert projected["execution"]["state"] == "unknown" and projected.get("outcome") is None
    async with boot():
        restored = await db.read_session_result(sid, request_id)
        assert restored.missing == (live.missing if marked else "input_unconfirmed")
        assert restored.reply_text() == ""


async def test_private_settings_preparation_masks_original_credentials(acp_peer, monkeypatch, caplog):
    from server.harness import RunConfig
    from server.harness.antigravity_mcp import AntigravityAskSettings
    from tests.harness_profiles import native_submission

    marker = "synthetic-private-settings-route"
    monkeypatch.setattr("server.mcp_identity.mint", lambda *args, **kwargs: marker)
    monkeypatch.setattr(settings, "antigravity_mcp_bwrap_binary", "/unused-for-test")
    seen = []
    create = AntigravityDriver.__init__

    def capture(driver, profile):
        create(driver, profile)
        seen.append(driver.mcp_input_binding.challenge)

    async def refuse(private, **kwargs):
        raise ValueError(f"Private configuration refused {private.entry.credential} {seen[-1]}")

    monkeypatch.setattr(AntigravityDriver, "__init__", capture)
    monkeypatch.setattr(AntigravityAskSettings, "prepare", refuse)
    run = get_harness("antigravity-cli").create_run(RunConfig(session_id="original", mcp_servers=["ask"]))
    native_submission(run, "original-request", "original-attempt")
    try:
        with pytest.raises(ValueError, match="Private configuration refused") as caught:
            await run.start("test", str(acp_peer))
        detail = run.format_exception(caught.value)
        assert "Private configuration refused" in detail
        for value in (marker, seen[-1]):
            assert value in str(caught.value) and value not in detail and value not in caplog.text
    finally:
        await run.stop()


@pytest.mark.parametrize("phase", ["construction", "encoding"])
async def test_opening_prompt_failure_protects_unwritten_challenge(acp_installation, monkeypatch, caplog, phase):
    boot, db, work, agent_id = acp_installation
    build, encode = antigravity_acp._prompt_params, antigravity_acp.encode_frame
    seen = []

    def refuse():
        raise ValueError(f"Opening {phase} failed {seen[-1]}") from RuntimeError(f"Opening cause {seen[-1]}")

    def prompt(session_id, text, challenge=None):
        if challenge and challenge != antigravity_acp.CHALLENGE_RESERVE:
            seen.append(challenge)
            if phase == "construction":
                refuse()
        return build(session_id, text, challenge)

    def encoded(**frame):
        if seen and frame.get("method") == "session/prompt":
            refuse()
        return encode(**frame)

    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        monkeypatch.setattr(antigravity_acp, "_prompt_params", prompt)
        monkeypatch.setattr(antigravity_acp, "encode_frame", encoded)
        frames = await _turn(address, sid, "main", "Opening failure")
        challenge, = seen
        assert frames[-1]["content"]["status"] == "failed"
        assert f"Opening {phase} failed [redacted]" in frames[-1]["message"]
        assert not any("prompt" in entry for entry in _wire(work))
        for copy in (frames, await db.load_messages(sid), caplog.text):
            assert challenge not in str(copy)
        for path in ("message-export", "transcript-export"):
            response = await client.get(f"/api/sessions/{sid}/{path}")
            assert response.status_code == 200
            assert f"Opening {phase} failed" in response.text and challenge not in response.text


async def test_unwritten_steer_challenges_are_protected_only_during_encoding(acp_installation, monkeypatch, caplog):
    boot, _, work, agent_id = acp_installation
    managers = []
    seen = []
    build = antigravity_acp._prompt_params

    def prompt(session_id, text, challenge=None):
        seen.append(challenge)
        if text == "construction":
            raise ValueError(f"Prompt failed {challenge}")
        return build(session_id, text, challenge)

    def encode(**frame):
        raise ValueError(f"Encoding failed {seen[-1]}") from RuntimeError(f"Cause {seen[-1]}")

    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering tail-continues")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            run = managers[0].sessions[sid]._run.backend
            with monkeypatch.context() as patch:
                patch.setattr(antigravity_acp, "_prompt_params", prompt)
                patch.setattr(antigravity_acp, "encode_frame", encode)
                for i, text in enumerate(["construction", "encoding"] * 3):
                    with pytest.raises(SteerNotAccepted, match="failed") as caught:
                        await run.steer(text, input_id=f"unwritten-{i}", target=run.active_input_target)
                    challenge = seen[-1]
                    assert challenge and not run.recognizes_mcp_input_challenge(challenge)
                    assert challenge not in run.format_exception(caught.value) and challenge not in caplog.text
                    assert run.format_diagnostic((challenge,)) == challenge
            assert "Cause [redacted]" in caplog.text
            await _steer(managers[0], sid, "first", "First correction")
            await _events(socket, lambda event: event.get("tool_use_id", "").endswith(":opening-returned"))
            await _steer(managers[0], sid, "second", "Second correction")
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert [entry["prompt"] for entry in _wire(work) if "prompt" in entry][-2:] == [
            "First correction", "Second correction",
        ]


async def test_steer_during_invocation_survives_opening_response_and_history_load(acp_installation):
    """AGY 1.5.31 steer_new, steer_resume and steer_session_load, with the actual input bindings."""
    boot, db, work, agent_id = acp_installation
    (work / "fixture-agent-version").write_text("1.5.31")
    prompts, identities, attempts = [], [], []
    calls = ["call_157444975451812941", "call_4703399015007641320"]
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        for number, call in enumerate(calls):
            start, steer = f"start-{number}", f"steer-{number}"
            goal, correction = "fixture steer during invocation", f"Include marker {number}"
            prompts.extend([goal, correction])
            await _send(socket, sid, start, goal)
            prefix = await _events(socket, lambda event: event.get("acp_subagent_invocation")
                                   and event["status"] == "running" or event.get("terminal"))
            assert prefix[-1]["tool_use_id"].endswith(":" + call)
            await _send(socket, sid, steer, correction)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            terminal = frames[-1]
            assert terminal["content"]["status"] == "success"
            attempts.append(terminal["attempt_id"])
            updated, = [event for event in frames if event.get("acp_subagent_invocation")]
            assert updated["tool_use_id"] == prefix[-1]["tool_use_id"] and updated["status"] == "unknown"
            assert updated["attempt_id"] == terminal["attempt_id"]
            result = await db.read_session_result(sid, terminal["request_id"])
            assert result.reply_text() == f"Applied: {correction}"
            for key in (start, steer):
                receipt = (await client.get(f"/api/sessions/{sid}/submissions/{key}")).json()
                proof, = receipt["execution"]["native_inputs"]
                assert receipt["execution"]["execution_owner_request_id"] == terminal["request_id"]
                assert (proof["thread_id"], proof["attempt_id"], proof["stop_reason"]) == (
                    NATIVE_SESSION, terminal["attempt_id"], "end_turn",
                )
                assert proof["input_id"] == receipt["request_id"]
                identities.append((receipt["request_id"], proof["rpc_id"]))
        assert attempts[0] != attempts[1]
        assert len({rpc for _, rpc in identities}) == 4
        assert len([row for row in await db.load_messages(sid) if row["type"] == "result"]) == 2

    async with boot(previous_writers_retired=True) as (client, _):
        copied = await client.post(f"/api/sessions/{sid}/duplicate", json={})
        assert copied.status_code == 201, copied.text
        assert copied.json()["acp_history_unverified"] == []
        members = await db.read_acp_history_members(sid, NATIVE_SESSION, None)
        assert set(members) == {key for key, _ in identities}
        assert all(member.installation.state == "confirmed" for member in members.values())
    wire = _wire(work)
    assert [frame["method"] for frame in wire if frame.get("method") in {
        "session/new", "session/resume", "session/load",
    }] == ["session/new", "session/resume", "session/load"]
    assert [(frame["prompt"], frame["rpc"]) for frame in wire if "prompt" in frame] == list(
        zip(prompts, [rpc for _, rpc in identities], strict=True)
    )
    assert [frame["loaded_call"] for frame in wire if "loaded_call" in frame] == calls


@pytest.mark.parametrize("steer_first", [True, False], ids=["before-reply", "after-reply"])
async def test_acp_permission_and_correction_keep_their_own_rpcs(acp_installation, monkeypatch, steer_first):
    boot, db, work, agent_id = acp_installation
    request = work / "request-permission"
    if steer_first:
        # The steer writer holds the shared lock while saving send intent.
        # Let the real permission reply join the writer queue at that point.
        queued = asyncio.Event()
        enqueue = HarnessRun.queue_native_reply
        record = db.record_native_input

        def queue_reply(run, original, *args, **kwargs):
            admitted = enqueue(run, original, *args, **kwargs)
            if admitted and original.request_id == "tool-permission":
                queued.set()
            return admitted

        async def after_intent(sid, request_id, evidence, **kwargs):
            await record(sid, request_id, evidence, **kwargs)
            if evidence.kind == "steer" and evidence.is_send_marker:
                request.touch()
                await asyncio.wait_for(queued.wait(), 3)

        monkeypatch.setattr(HarnessRun, "queue_native_reply", queue_reply)
        monkeypatch.setattr(db, "record_native_input", after_intent)
    else:
        request.touch()

    async def wait_for_reply():
        async with asyncio.timeout(3):
            while not any("permission_reply" in frame for frame in _wire(work)):
                await asyncio.sleep(.01)

    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering permission")
        prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
        if not steer_first:
            await wait_for_reply()
        await _send(socket, sid, "correction", "Continue reviewing")
        try:
            prefix += await _events(socket, lambda event: event["type"] == "tool_use"
                                    and event["tool_use_id"].endswith(":opening-returned"))
            if steer_first:
                await wait_for_reply()
            assert not any(event.get("terminal") for event in prefix)
            assert (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
        finally:
            (work / "release-steering").touch()
        events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert events[-1]["content"]["status"] == "success"
        wire = _wire(work)
        opening, correction = [frame for frame in wire if "prompt" in frame]
        permission, = [frame for frame in wire if "permission_reply" in frame]
        assert permission["permission_reply"] == "tool-permission"
        assert permission["answer"] == {"outcome": {"outcome": "cancelled"}}
        assert (wire.index(correction) < wire.index(permission)) is steer_first
        assert correction["prompt"] == "Continue reviewing" and correction["rpc"] != opening["rpc"]
        for key, frame in (("main", opening), ("correction", correction)):
            receipt = (await client.get(f"/api/sessions/{sid}/submissions/{key}")).json()
            proof, = receipt["execution"]["native_inputs"]
            assert (proof["rpc_id"], proof["stop_reason"]) == (frame["rpc"], "end_turn")
            assert receipt["execution"]["execution_owner_request_id"] == events[-1]["request_id"]
        result, = [row for row in await db.load_messages(sid) if row["type"] == "result"]
        fact, = result["tool_input"]["native_response_evidence"]["current"]
        assert (fact["rpc_id"], fact["protocol_action"], fact["delivery"]) == ("tool-permission", "cancelled", "drained")


async def test_acp_accepts_later_steer_after_opening_reply_and_uses_write_order(
    acp_installation,
):
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering tail-continues")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            await _steer(managers[0], sid, "first", "Same correction")
            frames = await _events(socket, lambda event: (
                event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
            ))
            assert not any(frame.get("terminal") for frame in frames)
            await _steer(managers[0], sid, "second", "Same correction")
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering tail-continues", "Same correction", "Same correction",
        ]


@pytest.mark.parametrize("limit", [None, "retention", "pending"], ids=["target-ends", "retention-full", "pending-full"])
async def test_acp_later_steer_stays_unsent_if_its_target_ends_or_retention_is_full(
    acp_installation, monkeypatch, limit,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    managers = []
    marking, release, responded = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reserved, assign, committed, write = (asyncio.Event() for _ in range(4))
    record, receive = db.record_native_input, AntigravityDriver.receive_frame
    tail_rpc = None

    async def hold_later_marker(session_id, request_id, evidence, **kwargs):
        await record(session_id, request_id, evidence, **kwargs)
        if limit and evidence.kind == "steer":
            if evidence.write_order is None and not reserved.is_set():
                reserved.set()
                await assign.wait()
            if evidence.is_send_marker and not committed.is_set():
                committed.set()
                await write.wait()
        if evidence.write_order == 2 and evidence.state == "unknown":
            marking.set()
            await release.wait()

    def observe_tail(driver, io, frame, **kwargs):
        output = receive(driver, io, frame, **kwargs)
        if tail_rpc is not None and frame.get("id") == tail_rpc:
            responded.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_tail)
    monkeypatch.setattr(db, "record_native_input", hold_later_marker)
    if limit == "retention":
        assert antigravity_acp.MAX_ACP_STEER_WRITE_ORDER == 255  # plus the opening prompt
        monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
    elif limit == "pending":
        from server.sessions import owner_runtime
        monkeypatch.setattr(owner_runtime, "_MAX_PENDING_STEERS", 1)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "first", "Written first")
        action = f"steer_{limit}_limit" if limit else "steer"
        if limit:
            try:
                await asyncio.wait_for(reserved.wait(), 5)
                assert (await client.get(f"/api/sessions/{sid}")).json()["input_action"] == action
                assign.set()
                await asyncio.wait_for(committed.wait(), 5)
                detail = (await client.get(f"/api/sessions/{sid}")).json()
                assert detail["input_action"] == detail["dispatch_state"]["input_action"] == action
                later = await manager.start_message(sid, "Later input", client_request_id="later", steerable=True)
                assert later.disposition == "accepted"
                queued = (await _events(socket, lambda event: event["type"] == "queued"
                                        and event["request_id"] == later.request_id))[-1]
                assert [f["prompt"] for f in _wire(work) if "prompt" in f] == ["fixture steering tail-continues"]
            finally:
                assign.set()
                write.set()
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        tail_rpc = (await db.get_client_submission(sid, "first"))["native_inputs"][0]["rpc_id"]
        if not limit:
            detail = (await client.get(f"/api/sessions/{sid}")).json()
            assert detail["input_action"] == detail["dispatch_state"]["input_action"] == action
            later = await manager.start_message(sid, "Later input", client_request_id="later", steerable=True)
        assert detail["can_steer"] == (limit is None)
        assert later.disposition == ("accepted" if limit else "steered")
        try:
            if limit:
                async with asyncio.timeout(5):
                    while ((row := await db.get_client_submission(sid, "later"))["execution_state"] != "pending"
                           or row["receipt"]["disposition"] != "accepted"):
                        await asyncio.sleep(.01)
                assert row["native_inputs"] == []
                reason = f"steer_{limit}_limit"
                projected = (await client.get(f"/api/sessions/{sid}/submissions/later")).json()
                assert (projected["request_id"], projected["disposition"], projected["execution"]["reason_code"]) == (
                    later.request_id, "accepted", reason,
                )
                assert queued["reason_code"] == reason
                assert queued["dispatch_state"]["input_action"] == "queued"
                assert queued["dispatch_state"]["revision"] > detail["dispatch_state"]["revision"]
                item, = queued["dispatch_state"]["items"]
                assert (item["request_id"], item["reason_code"]) == (later.request_id, reason)
            else:
                await asyncio.wait_for(marking.wait(), 5)
            (work / "release-steering").touch()
            await asyncio.wait_for(responded.wait(), 5)
        finally:
            release.set()
            (work / "release-steering").touch()
        assert (await _complete(later)).outcome.status == "success"
        row = await db.get_client_submission(sid, "later")
        assert row["request_id"] == later.request_id and row["reason_code"] is None
        assert [(item["kind"], item["state"]) for item in row["native_inputs"]] == (
            [("start", "accepted")] if limit else [("steer", "rejected"), ("start", "accepted")]
        )
        sent = [frame for frame in _wire(work) if "prompt" in frame]
        assert [frame["prompt"] for frame in sent] == [
            "fixture steering tail-continues", "Written first", "Later input",
        ]
        assert sent[0]["pid"] == sent[1]["pid"] != sent[2]["pid"]
        if limit == "retention":
            await _send(socket, sid, "next", "fixture steering tail-continues")
            await _events(socket, lambda event: event["type"] == "status" and event.get("input_action") == "steer")
            next_steer = await _steer(manager, sid, "fresh", "New attempt")
            await _complete(next_steer)
            saved = await db.get_client_submission(sid, "fresh")
            assert saved["native_inputs"][0]["write_order"] == 1
            fresh = [f for f in _wire(work) if f.get("prompt") == "New attempt"]
            assert len(fresh) == 1 and fresh[0]["pid"] != sent[0]["pid"]


async def test_acp_retention_requeues_all_waiting_steers_with_their_original_reason(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    entered, release = asyncio.Event(), asyncio.Event()
    steer = AntigravityDriver.steer

    async def hold_first_refusal(driver, io, text, **kwargs):
        if text == "First overflow":
            entered.set()
            await release.wait()
        return await steer(driver, io, text, **kwargs)

    monkeypatch.setattr(AntigravityDriver, "steer", hold_first_refusal)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "written", "Written first")
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        first = await _steer(manager, sid, "overflow-1", "First overflow")
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = await _steer(manager, sid, "overflow-2", "Second overflow")
            # Force a refusal after both reservations passed admission.
            monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
            release.set()
            first_notice = (await _events(socket, lambda event: event["type"] == "queued"
                                           and event["request_id"] == first.request_id))[-1]
            reason = "steer_retention_limit"
            for key, receipt in (("overflow-1", first), ("overflow-2", second)):
                row = (await client.get(f"/api/sessions/{sid}/submissions/{key}")).json()
                assert (row["request_id"], row["disposition"], row["execution"]["state"],
                        row["execution"]["reason_code"]) == (receipt.request_id, "accepted", "pending", reason)
                assert (await db.get_client_submission(sid, key))["native_inputs"] == []
            assert [(item["request_id"], item["reason_code"]) for item in first_notice["dispatch_state"]["items"]] == [
                (first.request_id, reason), (second.request_id, reason),
            ]
            second_notice = (await _events(socket, lambda event: event["type"] == "queued"
                                            and event["request_id"] == second.request_id))[-1]
            assert first_notice["reason_code"] == second_notice["reason_code"] == reason
        finally:
            release.set()
            (work / "release-steering").touch()
        for receipt in (first, second):
            completion = await _complete(receipt)
            assert completion.request_id == receipt.request_id and completion.outcome.status == "success"
        sent = [frame for frame in _wire(work) if "prompt" in frame]
        assert [frame["prompt"] for frame in sent] == [
            "fixture steering tail-continues", "Written first", "First overflow", "Second overflow",
        ]
        assert sent[0]["pid"] == sent[1]["pid"] and len({frame["pid"] for frame in sent}) == 3


@pytest.mark.parametrize("cut", ["before-transaction", "during-commit", "commit-busy", "rollback-busy"])
async def test_acp_retention_requeue_takeover_uses_the_committed_submissions(
    acp_installation, monkeypatch, cut,
):
    boot, db, work, agent_id = acp_installation
    committed = cut in {"during-commit", "commit-busy"}
    (work / "hold-tail-response").touch()
    attempting, release_steer = asyncio.Event(), asyncio.Event()
    cancelling, release_commit = asyncio.Event(), asyncio.Event()
    steer, requeue, commit = AntigravityDriver.steer, db.requeue_unaccepted_input, db.conn.commit
    requeue_owner = None

    async def hold_first_refusal(driver, io, text, **kwargs):
        if text == "First overflow":
            attempting.set()
            await release_steer.wait()
        return await steer(driver, io, text, **kwargs)

    async def hold_requeue(*args, **kwargs):
        nonlocal requeue_owner
        assert kwargs["reason_code"] == "steer_retention_limit"
        requeue_owner = asyncio.current_task()
        if cut == "before-transaction":
            cancelling.set()
            await release_commit.wait()
        return await requeue(*args, **kwargs)

    execute = Transaction.execute

    async def hold_requeue_update(transaction, sql, parameters=()):
        if (asyncio.current_task() is requeue_owner
                and sql.startswith("UPDATE client_submissions SET reason_code=?,receipt=")):
            assert db.conn.in_transaction
            cancelling.set()
            await release_commit.wait()
        return await execute(transaction, sql, parameters)

    async def hold_commit():
        await commit()
        if requeue_owner is not None and db._write_owner is requeue_owner:
            cancelling.set()
            await release_commit.wait()

    monkeypatch.setattr(AntigravityDriver, "steer", hold_first_refusal)
    monkeypatch.setattr(db, "requeue_unaccepted_input", hold_requeue)
    if committed:
        monkeypatch.setattr(db.conn, "commit", hold_commit)
    if cut == "rollback-busy":
        monkeypatch.setattr(Transaction, "execute", hold_requeue_update)
        withdraw_waiting = db.settle_ended_queued_steers
        waiting_busy_once = True

        async def withdraw_after_contention(*args, **kwargs):
            nonlocal waiting_busy_once
            if waiting_busy_once:
                waiting_busy_once = False
                raise DatabaseBusy("First waiting-steer settlement could not acquire the database")
            return await withdraw_waiting(*args, **kwargs)

        monkeypatch.setattr(db, "settle_ended_queued_steers", withdraw_after_contention)
    if cut.endswith("-busy"):
        read_requeued = db.requeued_steer_reasons
        busy_once = True

        async def read_after_contention(*args):
            nonlocal busy_once
            if busy_once:
                busy_once = False
                raise DatabaseBusy("First takeover read could not acquire the database")
            return await read_requeued(*args)

        monkeypatch.setattr(db, "requeued_steer_reasons", read_after_contention)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        written = await _steer(manager, sid, "written", "Written first")
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        first = await _steer(manager, sid, "overflow-1", "First overflow")
        try:
            await asyncio.wait_for(attempting.wait(), 5)
            second = await _steer(manager, sid, "overflow-2", "Second overflow")
            ordinary = await manager.start_message(sid, "Ordinary queued input", client_request_id="ordinary")
            monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
            release_steer.set()
            await asyncio.wait_for(cancelling.wait(), 5)
            owner = manager._session_owners[id(manager.get_session(sid))]
            owner.task.cancel()
            await asyncio.sleep(0)
        finally:
            release_commit.set()
            release_steer.set()
        await asyncio.gather(owner.task, return_exceptions=True)
        async with asyncio.timeout(5):
            while owner.state_cleanup is None:
                await asyncio.sleep(.01)
            await asyncio.shield(owner.state_cleanup)
        reason = "steer_retention_limit"
        rows = [(await client.get(f"/api/sessions/{sid}/submissions/{key}")).json()
                for key in ("overflow-1", "overflow-2", "ordinary")]
        assert [row["request_id"] for row in rows] == [first.request_id, second.request_id, ordinary.request_id]
        overflow_states = ([("accepted", "pending", reason)] * 2 if committed else [
            ("steered", "withdrawn", "session_owner_ended"),
            ("steered", "withdrawn", "session_owner_ended"),
        ])
        assert [(row["disposition"], row["execution"]["state"], row["execution"]["reason_code"]) for row in rows] == [
            *overflow_states, ("accepted", "pending", None),
        ]
        written_row = (await client.get(f"/api/sessions/{sid}/submissions/written")).json()
        assert (written_row["request_id"], written_row["execution"]["state"],
                written_row["execution"]["delivery_state"]) == (written.request_id, "unknown", "unknown")
        snapshot = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["dispatch_state"]
        assert snapshot["paused"]
        assert [(item["request_id"], item.get("reason_code")) for item in snapshot["items"]] == [
            *([(first.request_id, reason), (second.request_id, reason)] if committed else []),
            (ordinary.request_id, None),
        ]
        await _events(socket, lambda event: event.get("dispatch_state") == snapshot)
        if committed:
            for receipt in (first, second):
                completion = await _complete(receipt)
                assert (completion.state, completion.request_id, completion.outcome) == (
                    "unavailable", receipt.request_id, None,
                )
        else:
            for receipt in (first, second):
                completion = await _complete(receipt)
                assert (completion.state, completion.request_id, completion.outcome) == (
                    "withdrawn", receipt.request_id, None,
                )
            assert rows[1]["execution"]["native_inputs"] == []
            assert rows[1]["execution"]["recoverable_input"]
            saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert {item["request_id"] for item in saved} == {first.request_id, second.request_id, written.request_id}
        if cut == "rollback-busy":
            user_id = manager.get_session(sid).user_id
            assert (await client.post(f"/api/sessions/{sid}/archive?replace=false")).status_code == 204
            archived = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert any(item["request_id"] == second.request_id and item["execution"]["recoverable_input"] for item in archived)
            await manager.unarchive_session(sid, user_id)
            reopened = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["dispatch_state"]
            assert second.request_id not in {item["request_id"] for item in reopened["items"]}
            recovered = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            saved_second = next(item for item in recovered if item["request_id"] == second.request_id)
            assert saved_second["preview"] == "Second overflow" and saved_second["execution"]["recoverable_input"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering tail-continues", "Written first",
        ]


@pytest.mark.parametrize("committed", [True, False])
async def test_acp_failed_owner_recovers_steer_admission_during_cancellation(
    acp_installation, monkeypatch, committed,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    entered, release = asyncio.Event(), asyncio.Event()
    admit, commit = db.admit_client_submission, db.conn.commit
    admitting = None

    async def watch_admission(session_id, client_id, *args, **kwargs):
        nonlocal admitting
        if client_id == "waiting":
            assert kwargs["receipt"]["disposition"] == "steered"
            admitting = asyncio.current_task()
            if not committed:
                entered.set()
                await release.wait()
        return await admit(session_id, client_id, *args, **kwargs)

    async def hold_commit():
        await commit()
        if admitting is not None and db._write_owner is admitting:
            entered.set()
            await release.wait()

    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        monkeypatch.setattr(db, "admit_client_submission", watch_admission)
        monkeypatch.setattr(db.conn, "commit", hold_commit)
        sending = asyncio.create_task(_steer(manager, sid, "waiting", "Saved during failed admission"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            owner.task.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(SessionOwnerUnavailable):
            await asyncio.wait_for(sending, 5)
        paused = (await _events(socket, lambda event: event.get("dispatch_state", {}).get("paused")))[-1]
        await manager.close_session_owners()
        assert not any("retained input" in blocker for blocker in manager.drain_blockers())
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        if committed:
            item, = saved
            assert item["client_request_id"] == "waiting"
            assert (item["execution"]["state"], item["execution"]["reason_code"],
                    item["execution"]["recoverable_input"]) == ("withdrawn", "session_owner_ended", True)
            await _events(socket, lambda event: (
                event.get("dispatch_state", {}).get("revision", 0) > paused["dispatch_state"]["revision"]
            ))
        else:
            assert saved == []
            assert (await client.get(f"/api/sessions/{sid}/submissions/waiting")).status_code == 404
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering tail-continues"]


@pytest.mark.parametrize(("cause", "state", "target", "cut"), [
    ("user", "withdrawn", "waiting", "commit"),
    ("shutdown", "shutdown", "waiting", "commit"),
    ("user", "withdrawn", "preparing", "commit"),
    ("shutdown", "shutdown", "preparing", "commit"),
    ("shutdown", "shutdown", "preparing", "commit-busy"),
    ("shutdown", "shutdown", "preparing", "rollback-busy"),
])
async def test_acp_failed_owner_recovers_unwritten_steer_cancellation(
    acp_installation, monkeypatch, cause, state, target, cut,
):
    boot, db, work, agent_id = acp_installation
    preparing, release_preparation = asyncio.Event(), asyncio.Event()
    withdrawal_cut, release_withdrawal = asyncio.Event(), asyncio.Event()
    locked, lock_timed_out, unlock = asyncio.Event(), asyncio.Event(), asyncio.Event()
    capture, complete, commit = fork_helpers.capture_git_anchor, db.complete_client_submission, db.conn.commit
    fetch_one, transaction = Transaction.fetch_one, db.transaction
    withdraw_owner = None

    async def hold_preparation(*args, **kwargs):
        preparing.set()
        await release_preparation.wait()
        return await capture(*args, **kwargs)

    async def track_withdrawal(session_id, request_id, **kwargs):
        nonlocal withdraw_owner
        if request_id == cancelled_input.request_id and withdraw_owner is None:
            assert kwargs["state"] == "withdrawn" and kwargs["reason"] == state
            withdraw_owner = asyncio.current_task()
        return await complete(session_id, request_id, **kwargs)

    async def hold_commit():
        await commit()
        if withdraw_owner is not None and db._write_owner is withdraw_owner:
            withdrawal_cut.set()
            await release_withdrawal.wait()

    async def hold_withdrawal_update(tx, sql, parameters=()):
        row = await fetch_one(tx, sql, parameters)
        if (asyncio.current_task() is withdraw_owner
                and sql.startswith("UPDATE client_submissions AS i SET execution_state=CASE")):
            assert db.conn.in_transaction and row[0] == "withdrawn"
            withdrawal_cut.set()
            await release_withdrawal.wait()
        return row

    async def hold_storage_lock():
        async with transaction():
            locked.set()
            await unlock.wait()

    @asynccontextmanager
    async def bound_takeover_lock(*, write=True, **options):
        nonlocal holder
        contended = write and asyncio.current_task() is owner.state_cleanup and holder is None
        if contended:
            holder = asyncio.create_task(hold_storage_lock())
            await locked.wait()
            options["lock_timeout"] = .03
        try:
            async with transaction(write=write, **options) as tx:
                yield tx
        except DatabaseBusy:
            if contended:
                lock_timed_out.set()
            raise

    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_preparation)
        first = await _steer(manager, sid, "first", "First preparing")
        holder = None
        try:
            await asyncio.wait_for(preparing.wait(), 5)
            waiting = await _steer(manager, sid, "waiting", "Cancel before write")
            cancelled_input, other_input = (waiting, first) if target == "waiting" else (first, waiting)
            monkeypatch.setattr(db, "complete_client_submission", track_withdrawal)
            if cut == "rollback-busy":
                monkeypatch.setattr(Transaction, "fetch_one", hold_withdrawal_update)
            else:
                monkeypatch.setattr(db.conn, "commit", hold_commit)
            cancelling = asyncio.create_task(manager.cancel_request(sid, cancelled_input.request_id, cause=cause))
            await asyncio.wait_for(withdrawal_cut.wait(), 5)
            if cut.endswith("-busy"):
                monkeypatch.setattr(db, "transaction", bound_takeover_lock)
            owner.task.cancel()
            await asyncio.sleep(0)
            release_withdrawal.set()
            release_preparation.set()
            if cut.endswith("-busy"):
                await asyncio.wait_for(lock_timed_out.wait(), 5)
            paused = (await _events(socket, lambda event: event.get("dispatch_state", {}).get("paused")))[-1]
        finally:
            release_withdrawal.set()
            release_preparation.set()
            unlock.set()
            if holder is not None:
                await holder
        with pytest.raises(SessionOwnerUnavailable):
            await asyncio.wait_for(cancelling, 5)
        await manager.close_session_owners()

        other = await _complete(other_input)
        assert (other.state, other.request_id) == ("withdrawn", other_input.request_id)
        expected_reason = "session_owner_ended" if cut == "rollback-busy" else state
        expected_state = "withdrawn" if cut == "rollback-busy" else state
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        original, = [item for item in saved if item["request_id"] == cancelled_input.request_id]
        assert (original["execution"]["state"], original["execution"]["reason_code"],
                original["execution"]["recoverable_input"]) == ("withdrawn", expected_reason, True)
        completion = await _complete(cancelled_input)
        assert (completion.state, completion.reason, completion.request_id) == (
            expected_state, expected_reason, cancelled_input.request_id,
        )
        snapshot = manager.dispatch_snapshot(sid)
        assert snapshot["paused"] and snapshot["items"] == []
        assert snapshot["revision"] > paused["dispatch_state"]["revision"]
        await _events(socket, lambda event: event.get("dispatch_state") == snapshot)
        assert not any("retained input" in blocker for blocker in manager.drain_blockers())
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering tail-continues"]


async def test_acp_keeps_first_reason_if_tools_change_after_a_route_mismatch(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=["bg"])
    monkeypatch.setattr(antigravity_acp, "_mcp_servers", lambda servers: [])
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        try:
            run = managers[0].get_session(sid)._run.backend
            assert (run.steering_reason, run.steering_failure_stage) == ("route_mismatch", "negotiation")
            await db.update_agent(agent_id, mcp_servers=[])
            async with asyncio.timeout(3):
                while (detail := (await client.get(f"/api/sessions/{sid}")).json())["input_action"] != "configuration_changed":
                    await asyncio.sleep(.01)
            assert not detail["can_steer"] and detail["input_reason"] == "route_mismatch"
            assert run.steering_failure_stage == "negotiation"
        finally:
            (work / "release-steering").touch()
        await _events(socket, lambda event: event.get("terminal"))


async def test_acp_http_admission_uses_only_the_assembled_routes(acp_installation, monkeypatch):
    from fastapi import FastAPI

    from server.routers import bg_tasks, schedules

    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=["bg"])
    managers, entries = [], []
    render = antigravity_acp._mcp_servers

    def record(servers):
        entries[:] = servers
        return render(servers)

    monkeypatch.setattr(antigravity_acp, "_mcp_servers", record)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        try:
            bg, = entries
            assert bg.key == "bg"
            scope = verify(bg.credential, transport_only=True)
            assert scope is not None and scope.session_id == sid
            gate = mcp_input_gate(scope)
            assert gate and not gate.opening_input_seen
            headers = {"Authorization": f"Bearer {bg.credential}"}
            summaries = []
            list_summaries = bg_tasks.bg_task_manager.list_task_summaries

            async def record_list(session_id):
                summaries.append(session_id)
                return await list_summaries(session_id)

            monkeypatch.setattr(bg_tasks.bg_task_manager, "list_task_summaries", record_list)
            async with httpx.AsyncClient(headers=headers) as http, streamable_http_client(
                bg.url, http_client=http,
            ) as (read, write, _), ClientSession(read, write) as peer:
                await peer.initialize()
                result = await peer.call_tool("list", {gate.binding.field: gate.binding.challenge})
                assert not result.isError and gate.opening_input_seen and gate.effects_settled
                assert result.content[0].text == "No background tasks in this session yet."
                assert summaries == [sid]
            initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"},
            }}
            transport = {**headers, "Accept": "application/json, text/event-stream"}
            response = await client.post("/mcp/schedule/mcp", headers=transport, json=initialize)
            assert response.status_code == 401
            # The CLI transport must not act as the host tool's REST callback.
            api = FastAPI()
            api.include_router(schedules.session_router)
            api.dependency_overrides[get_session_manager] = lambda: managers[0]
            monkeypatch.setattr(schedules, "_db", db)
            rows_read = []

            load_schedules = db.load_schedules

            async def record_schedules(user_id, *, agent_id):
                rows_read.append((user_id, agent_id))
                return await load_schedules(user_id, agent_id=agent_id)

            monkeypatch.setattr(db, "load_schedules", record_schedules)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://fixture") as rest:
                url = f"/api/sessions/{sid}/schedules"
                assert (await rest.get(url, headers=client.headers)).status_code == 200
                assert (await rest.get(url, headers=headers)).status_code == 401
            assert rows_read == [(scope.user_id, agent_id)]
            assert (await client.get(f"/api/sessions/{sid}/bg-task-summaries", headers=headers)).status_code == 401
            assert summaries == [sid]
            # Same claims with the callback signature never own this transport.
            callback = mint(sid, scope.installation_id, scope.user_id, scope.wiki_task_id, scope.run_lease_id, scope.work_id)
            assert verify(callback) == scope
            internal = {**transport, "Authorization": f"Bearer {callback}"}
            assert (await client.post(bg.url, headers=internal, json=initialize)).status_code == 401
            opened = await client.post(bg.url, headers=transport, json=initialize)
            assert opened.status_code == 200
            session = {"Mcp-Session-Id": opened.headers["mcp-session-id"]}
            assert (await client.delete(bg.url, headers=internal | session)).status_code == 401
        finally:
            await managers[0].interrupt(sid)
        assert gate.sealed and not scope_is_live(scope)
        assert (await client.post(bg.url, headers=transport, json=initialize)).status_code == 401
        assert (await client.delete(bg.url, headers=internal | session)).status_code == 401
        assert (await client.delete(bg.url, headers=transport | session)).status_code == 200


async def test_acp_steer_input_uses_its_own_http_token_before_ack(
    acp_installation, caplog, monkeypatch,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    caplog.set_level(logging.INFO, logger="server.harness.run")
    caplog.set_level(logging.INFO, logger="server.mcp_http")
    input_written = McpInputGate.input_written
    write = asyncio.StreamWriter.write
    registered_tokens = set()
    registered_before_write = []

    def record_registration(gate, owner, attempt, input_id, challenge=None):
        input_written(gate, owner, attempt, input_id, challenge)
        registered_tokens.add(gate.binding.challenge if challenge is None else challenge)

    def record_write(writer, data):
        if data.startswith(b'{"jsonrpc":"2.0",'):
            frame = json.loads(data)
            if frame.get("method") == "session/prompt":
                _, binding = frame["params"]["prompt"]
                _, _, value = binding["text"].partition("octopus_input_token=")
                token = value.split(".", 1)[0]
                registered_before_write.append(token in registered_tokens)
        write(writer, data)

    monkeypatch.setattr(McpInputGate, "input_written", record_registration)
    monkeypatch.setattr(asyncio.StreamWriter, "write", record_write)
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering input-tools")
            events = await _events(socket, lambda event: event["type"] == "assistant_delta")
            steer = await _steer(managers[0], sid, "steer", "Read the current list")
            async with asyncio.timeout(5):
                for key in ("main", "steer"):
                    while True:
                        proofs = (await db.get_client_submission(sid, key))["native_inputs"]
                        if any(proof["stop_reason"] == "end_turn" for proof in proofs):
                            break
                        await asyncio.sleep(.01)
            (work / "release-after-input-group").touch()
            events += await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert registered_before_write == [True, True]
        card = next(event for event in events if event["type"] == "subagent")
        detail = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert detail.status_code == 200
        child_messages = detail.json()["messages"]
        child_text = "".join(row["content"] for row in child_messages if row["type"] == "text"
                             and not (row.get("tool_input") or {}).get("acp_session_message"))
        assert child_text == "Opening [redacted] steer [redacted]."
        wire = _wire(work)
        assert any(frame.get("distinct_steer_token") is True for frame in wire)
        assert {frame["mcp"]: frame["accepted"] for frame in wire if frame.get("mcp")} == {
            "steer before ACK": True, "opening still live": True,
            "opening after its ACK": True,
            "opening after both ACKs": True, "steer after both ACKs": True,
            "foreign challenge": False, "missing challenge": False,
        }
        messages = await db.load_messages(sid)
        for session, rows in ((NATIVE_SESSION, messages), ("input-observer", child_messages)):
            patches = {}
            for row in rows:
                if patch := (row.get("tool_input") or {}).get("acp_session_message"):
                    if row["runtime_metadata"]["record"]["source"]["session_id"] != session:
                        continue
                    identifier = patch["message_id"]
                    patches[identifier] = patches.get(identifier, "") + row["content"]
            redacted = patches == {
                "open-note": "Opening [redacted] steer [redacted].", "new-note": "New [redacted].",
            }
            assert redacted, f"{session} message streams did not preserve the expected redacted text"
        saved_text = "".join(row["content"] for row in messages if row["role"] == "assistant" and row["type"] == "text")
        assert "Before [redacted] after." in saved_text
        assert "before [redacted] after." in caplog.text
        proof, = (await db.get_submission_for_request(sid, steer.request_id))["native_inputs"]
        assert (proof["state"], proof["stop_reason"], proof["write_order"]) == ("accepted", "end_turn", 1)
        audit = [line for line in caplog.messages if line.startswith("mcp/bg: input authorization")]
        assert [line.split(" input=", 1)[1].split(" tool=", 1)[0] for line in audit] == [
            f"{steer.request_id} purpose=steer",
            f"{proof['owner_request_id']} purpose=opening",
            f"{proof['owner_request_id']} purpose=opening",
            f"{proof['owner_request_id']} purpose=opening",
            f"{steer.request_id} purpose=steer",
        ]
        assert all(f" attempt={proof['attempt_id']} " in line and " source=" not in line for line in audit)


async def test_acp_http_input_authority_depends_on_whether_child_transport_is_isolated(
    acp_installation, monkeypatch, caplog,
):
    boot, db, work, agent_id = acp_installation
    other_account, _ = await create_account(db, username="other-mcp-owner")
    (work / "hold-input-tools").touch()
    caplog.set_level(logging.INFO, logger="server.mcp_http")
    activate = HarnessRun.activate_mcp_steer
    challenges = []
    managers = []

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        isolated_sid = await _conversation(client, work, agent_id)
        manager = managers[0]
        await _send(socket, sid, "main", "fixture steering input-tools")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta" and frame["session_id"] == sid)
        steer = await _steer(manager, sid, "steer", "Read the current list")
        await _send(socket, isolated_sid, "independent", "fixture steering reservation")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta" and frame["session_id"] == isolated_sid)
        try:
            async with asyncio.timeout(5):
                while not challenges:
                    await asyncio.sleep(.01)
            challenge, = challenges
            # A separately leased caller and one that inherits the root
            # transport model the two recipes without claiming CLI isolation.
            async with _ticket_tools(client, manager.get_session(isolated_sid)) as isolated:
                assert not (await isolated("list")).isError
                assert (await isolated("list", octopus_input_token=challenge)).isError
            chat = manager.get_session(sid)
            run = chat._run.backend
            other_scope = mint(sid, user_id=other_account["id"], run_lease_id=run.run_lease_id, transport_only=True)
            wrong_owner = await client.post("/mcp/ask_agent/mcp", headers={"Authorization": f"Bearer {other_scope}"},
                                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert wrong_owner.status_code == 401
            async with _ticket_tools(client, chat) as inherited:
                assert not (await inherited("list", octopus_input_token=challenge)).isError
                run.bind_turn_deadline(time.monotonic() - 1)
                expired = await inherited("list", octopus_input_token=challenge)
                assert expired.isError and "does not belong to an active permitted input" in str(expired.content)
            audit, = [line for line in caplog.messages if line.startswith("mcp/ask_agent: input authorization")
                      and f"input={steer.request_id} " in line]
            assert "purpose=steer" in audit and "source=" not in audit
        finally:
            await manager.interrupt(sid)
            await manager.interrupt(isolated_sid)


async def test_acp_stop_revokes_both_http_inputs_while_steer_drain_is_blocked(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-input-tools").touch()
    write, activate = HarnessRun.write_steering_input, HarnessRun.activate_mcp_steer
    entered, release = asyncio.Event(), asyncio.Event()
    tokens = []
    managers = []

    def capture_token(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        tokens.append(challenge)

    async def hold_steer_drain(run, scope, data, **kwargs):
        assert run._process is not None and run._process.stdin is not None
        with monkeypatch.context() as patch:
            async def hold():
                entered.set()
                await release.wait()

            patch.setattr(run._process.stdin, "drain", hold)
            await write(run, scope, data, **kwargs)

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture_token)
    monkeypatch.setattr(HarnessRun, "write_steering_input", hold_steer_drain)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering input-tools")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        chat = manager.get_session(sid)
        run = chat._run.backend
        bearer = mint(sid, user_id=chat.user_id, run_lease_id=run.run_lease_id,
                      wiki_task_id=chat._run.wiki_task_id, transport_only=True)
        scope = verify(bearer, transport_only=True)
        gate = mcp_input_gate(scope)
        assert scope is not None and gate is not None
        await _steer(manager, sid, "steer", "Read the current list before Stop")
        stop = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            async with asyncio.timeout(5):
                while not any(frame.get("mcp") == "missing challenge" for frame in _wire(work)):
                    await asyncio.sleep(.01)
            calls = {frame["mcp"]: frame["accepted"] for frame in _wire(work) if "mcp" in frame}
            assert calls["steer before ACK"] and calls["opening still live"]
            stop = asyncio.create_task(manager.interrupt(sid))
            async with asyncio.timeout(5):
                while scope_is_live(scope):
                    await asyncio.sleep(.01)
            assert gate.sealed and not release.is_set() and len(tokens) == 1
            async with httpx.AsyncClient(headers={
                "Authorization": f"Bearer {bearer}",
                "Accept": "application/json, text/event-stream",
            }) as http:
                for token in (gate.binding.challenge, *tokens):
                    response = await http.post(str(client.base_url.join("/mcp/bg/mcp")), json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "list", "arguments": {gate.binding.field: token}},
                    })
                    assert response.status_code in {401, 403}
        finally:
            release.set()
            if stop is not None:
                assert await asyncio.wait_for(stop, 5)
        frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        proof, = (await db.get_client_submission(sid, "steer"))["native_inputs"]
        assert (proof["write_order"], proof["state"], proof["stop_reason"]) == (1, "accepted", "cancelled")
    async with boot():
        resumed = await db.get_client_submission(sid, "steer")
        assert resumed["native_inputs"] == [proof]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering input-tools", "Read the current list before Stop",
        ]


@pytest.mark.parametrize("scenario", ["lost", "disconnect", "eof"])
async def test_acp_steer_without_response_keeps_its_original_order_and_never_replays(
    acp_installation, monkeypatch, scenario,
):
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 1)
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", f"fixture steering {scenario}")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            receipts = [await _steer(managers[0], sid, "first", "First correction")]
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "First correction")
            if scenario == "disconnect":
                receipts.append(await _steer(managers[0], sid, "second", "Second correction"))
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "failed"
        if scenario == "lost":
            assert "timeout" in frames[-1]["code"]
        for receipt in receipts:
            assert (await _complete(receipt)).state == "unavailable"
            row = await db.get_submission_for_request(sid, receipt.request_id)
            assert row["execution_state"] == "unknown" and row["native_inputs"][0]["state"] == "unknown"
        wire = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        expected = [f"fixture steering {scenario}", "First correction"]
        if scenario == "disconnect":
            expected.append("Second correction")
        assert wire == expected
        assert [message["content"] for message in await db.load_messages(sid) if message["role"] == "user"] == expected


async def test_acp_covered_text_group_only_suppresses_delivery_notices(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    await db.update_agent(agent_id, mcp_servers=[])
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering group-answer-text")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        base = f"/api/sessions/{sid}"
        await _send(socket, sid, "middle", "First correction")
        await _events(socket, lambda event: event.get("content") == "First correction")
        pending, = (await client.get(f"{base}/submissions")).json()["items"]
        assert pending["client_request_id"] == "middle" and pending["execution"]["state"] == "running"
        revision = (await client.get(f"{base}?view=browser")).json()["dispatch_state"]["revision"]
        await _steer(managers[0], sid, "tail", "Second correction")
        events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert events[-1]["content"]["status"] == "success"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        settled = (await _events(socket, lambda event: event["type"] == "dispatch_state"
                                 and event["dispatch_state"]["active_request_id"] is None))[-1]
        assert settled["dispatch_state"]["revision"] > revision
        for key in ("main", "middle", "tail"):
            row = await db.get_client_submission(sid, key)
            assert (row["delivery_state"], row["execution_state"], row["reason_code"]) == (
                "unknown", "unknown", "input_acceptance_unknown",
            )
        assert (await client.get(f"{base}/submissions")).json() == {"items": [], "next_cursor": None}
        for key in ("main", "middle", "tail"):
            status = (await client.get(f"{base}/submissions/{key}")).json()
            assert status["state"] == status["execution"]["state"] == "unknown"
            assert status["execution"]["delivery_state"] == "unknown"
            assert not status["execution"]["recoverable_input"]
            assert status["execution"]["native_inputs"][0]["state"] == "unknown"
            assert (status["outcome"] is not None) == (key == "main")
            assert not status["message"] and not status["code"]
            closed = (await client.post(f"{base}/submission/close-handoff", params={"client_id": key})).json()
            assert closed == status
        prompt = "fixture steering group-answer-text"
        repeat = (await client.post(f"{base}/submissions", json={
            "client_request_id": "main", "content": prompt, "expected_backend": "antigravity-cli",
        })).json()
        await _send(socket, sid, "main", prompt)
        duplicate = (await _events(socket, lambda event: event["type"] == "submission"
                                   and event.get("client_request_id") == "main"))[-1]
        for receipt in (repeat, duplicate):
            assert receipt["state"] == receipt["execution"]["state"] == "unknown", receipt
            assert not receipt.get("message") and not receipt.get("code")
        assert "delivery unknown" not in (await client.get(f"{base}/handoff-draft")).json()["prompt"]

        # A slow optional proof must leave time to read unrelated notices.
        from server.db import sessions

        expired_during_audit = False

        async def slow_audit(tx, session_id, expired, **kwargs):
            nonlocal expired_during_audit
            async with asyncio.timeout(1):
                while not expired():
                    await asyncio.sleep(.002)
            expired_during_audit = True
            return set()

        async with db.transaction(write=True) as tx:
            await tx.execute("INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,delivery_state) "
                             "VALUES(?,'other','other','independent-request','unknown')", (sid,))
        with monkeypatch.context() as patch:
            patch.setattr(sessions, "read_quiet_deliveries", slow_audit)
            draft = (await client.get(f"{base}/handoff-draft")).json()["prompt"]
            assert expired_during_audit and "independent-request" in draft
            assert draft.count("delivery unknown") == 4
        async with db.transaction(write=True) as tx:
            await tx.execute("DELETE FROM client_submissions WHERE session_id=? AND client_id='other'", (sid,))

    async with boot() as (client, _):
        url = f"{base}/submissions"
        assert (await client.get(url)).json()["items"] == []
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        fields, outcome = saved["tool_input"], saved["content"]
        body = outcome["final_answer"]["message_seqs"][0]
        async with db.transaction(write=True) as tx:
            original_body, = await tx.fetch_one("SELECT content FROM messages WHERE session_id=? AND seq=?", (sid, body))
            await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                             (json.dumps("x" * (1024 * 1024)), sid, body))
        assert len((await client.get(url)).json()["items"]) == 3
        assert "delivery unknown" in (await client.get(f"{base}/handoff-draft")).json()["prompt"]
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?", (original_body, sid, body))
        for column, path, value in (
            ("tool_input", "$.acp_input_group.coverage", "invalidated"),
            ("tool_input", "$.acp_resume_exit.observations_complete", False),
            ("tool_input", "$.acp_resume_exit.effects_settled", False),
            ("tool_input", "$.acp_resume_exit.steer_tail.rpc_id", "another-rpc"),
            ("tool_input", "$.acp_resume_exit", None),
            ("content", "$.status", "failed"),
            ("content", "$.recording_integrity", "incomplete"),
            ("content", "$.final_answer.message_seqs", [0]),
        ):
            async with db.transaction(write=True) as tx:
                await tx.execute(f"UPDATE messages SET {column}=json_set({column},?,json(?)) "
                                 "WHERE session_id=? AND type='result'", (path, json.dumps(value), sid))
            items = (await client.get(url)).json()["items"]
            assert [item["client_request_id"] for item in items] == ["tail", "middle", "main"], path
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=?,content=? WHERE session_id=? AND type='result'",
                                 (json.dumps(fields), json.dumps(outcome), sid))

        original = await db.get_client_submission(sid, "middle")
        assert not original["dismissed"] and original["execution_state"] == "unknown"
        for reason, error in ((None, None), (None, -32603), ("cancelled", None)):
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,"
                                 "'$[0].stop_reason',?,'$[0].response_error_code',?) "
                                 "WHERE session_id=? AND client_id='middle'", (reason, error, sid))
            assert len((await client.get(url)).json()["items"]) == 3
            assert (await client.get(f"{url}/middle")).json()["state"] == "unknown"
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE client_submissions SET native_inputs=? WHERE session_id=? AND client_id='middle'",
                             (json.dumps(original["native_inputs"]), sid))

        # The same request has an unresolved attempt elsewhere. Its current
        # group's quiet steer must not fill this page or hide the older risk.
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE client_submissions SET native_inputs=json_insert(native_inputs,'$[#]',"
                             "json_set(json_extract(native_inputs,'$[0]'),'$.attempt_id','earlier',"
                             "'$.thread_id','another-root','$.stop_reason',NULL)) "
                             "WHERE session_id=? AND client_id='main'", (sid,))
        for key in ("old", "hidden", "replaced", "replacement"):
            await db.admit_client_submission(sid, key, key, key, payload={"content": key, "attachment_ids": []},
                                             receipt={"accepted": True}, recovery_of="replaced" if key == "replacement" else None)
            await db.complete_client_submission(sid, key, owner=key, state="done" if key == "replacement" else "withdrawn")
        assert await db.dismiss_client_submission(sid, "hidden")
        first = (await client.get(url, params={"limit": 1})).json()
        assert [row["client_request_id"] for row in first["items"]] == ["old"]
        assert first["next_cursor"] is not None
        second = (await client.get(url, params={"limit": 1, "before": first["next_cursor"]})).json()
        assert [row["client_request_id"] for row in second["items"]] == ["main"]
        assert second["next_cursor"] is None
        assert (await client.get(f"{url}/main")).json()["state"] == "unknown"
        prompt = (await client.get(f"{base}/handoff-draft")).json()["prompt"]
        assert "attempt `earlier`" in prompt and prompt.count("delivery unknown") == 1


async def test_acp_answer_and_resume_require_the_same_tail(acp_installation):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering group-answer-after-tool")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        middle = await _steer(managers[0], sid, "middle", "First correction")
        tail = await _steer(managers[0], sid, "tail", "Second correction")
        events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        request = events[-1]["request_id"]
        assert (await db.read_session_result(sid, request)).reply_text() == "Final answer."
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")["tool_input"]
        earlier = saved["acp_resume_exit"]["steer_tail"] | {
            "input_id": middle.request_id, "write_order": 1,
            "rpc_id": (await db.get_client_submission(sid, "middle"))["native_inputs"][0]["rpc_id"],
        }
        assert saved["acp_answer_group"]["tail_input_id"] == tail.request_id
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "WITH RECURSIVE ids(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM ids WHERE n<4200) "
                "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state) "
                "SELECT ?,'unused-'||n,'unused','unused-'||n,'withdrawn' FROM ids", (sid,),
            )
        clean = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
        assert not clean.read_budget_exceeded and clean.risk is None
        async with db.transaction(write=True) as tx:
            link = await tx.fetch_one("SELECT seq,tool_input FROM messages WHERE session_id=? AND role='user' "
                                      "AND json_extract(tool_input,'$.request_context.request_id')=?", (sid, middle.request_id))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.native_steer_group') "
                             "WHERE session_id=? AND seq=?", (sid, link[0]))
        assert (await db.read_session_result(sid, request)).missing == "answer_reference_invalid"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (link[1], sid, link[0]))
        for path, value in (("$.acp_resume_exit.steer_tail", earlier),
                            ("$.acp_resume_exit.steer_tail.rpc_id", "unrelated"),
                            ("$.acp_input_group.rpc_id", "another-opening"),
                            ("$.acp_answer_group.tail_input_id", middle.request_id)):
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=json_set(?,?,json(?)) "
                                 "WHERE session_id=? AND terminal_request_id=?",
                                 (json.dumps(saved), path, json.dumps(value), sid, request))
            result = await db.read_session_result(sid, request)
            assert result.outcome.status == "success" and result.missing == "answer_reference_invalid", path
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
            if path != "$.acp_input_group.rpc_id":
                for suffix in ("?view=browser", "/messages?view=browser&before_seq=10000"):
                    response = await client.get(f"/api/sessions/{sid}{suffix}")
                    assert response.status_code == 200, (path, response.text[:200])
                    rows = response.json()["messages"]
                    assert any(row["role"] == "user" for row in rows)
                    assert any(row["type"] == "tool_use" for row in rows)
                    outcome = next(row["content"] for row in rows if row["type"] == "result")
                    assert outcome["status"] == "success" and outcome["recording_integrity"] == "incomplete"
                    assert not outcome.get("final_answer")


@pytest.mark.parametrize(("scenario", "answer", "acp_installation"), [
    ("after-tool", "Final answer.", "portable"),
    ("across-opening", "Before opening response. Final answer.", None),
    ("tail-rejected", "Final answer.", None),
    ("observed", "Final answer.", None),
    ("live-handoff", "Original segment. Tail segment.", None),
    ("eof-opening", None, None),
    ("eof-middle", None, None),
    ("eof-tail", None, None),
    ("eof-cancelled", None, None),
    ("eof-after-cancel", None, None),
    ("middle-error", None, None),
    ("observed-refusal", None, None),
    ("proof-failed", None, None),
], indirect=["acp_installation"])
async def test_acp_group_result_uses_the_last_tool_and_effective_tail(
    acp_installation, monkeypatch, scenario, answer,
):
    boot, db, work, agent_id = acp_installation
    if scenario.startswith("eof-"):
        # Exercise EOF with a missing response after delivery, independently
        # of a broken pipe during the final steer write.
        write = HarnessRun.write_steering_input
        drained = 0
        (work / "hold-group-eof").touch()

        async def observe_drain(run, scope, data, **kwargs):
            nonlocal drained
            await write(run, scope, data, **kwargs)
            drained += 1
            if drained == (3 if scenario == "eof-after-cancel" else 2):
                (work / "release-group-eof").touch()

        monkeypatch.setattr(HarnessRun, "write_steering_input", observe_drain)
    if scenario == "proof-failed":
        persist = db.record_native_input

        async def reject_member_response(session_id, request_id, evidence, **kwargs):
            if evidence.kind == "steer" and evidence.write_order == 1 and evidence.stop_reason == "end_turn":
                raise ValueError("Fixture could not commit the first steer response")
            return await persist(session_id, request_id, evidence, **kwargs)

        monkeypatch.setattr(db, "record_native_input", reject_member_response)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        recipe = "marked " if scenario.startswith("observed") or scenario == "proof-failed" else ""
        opening = f"fixture steering {recipe}group-answer-{scenario}"
        await _send(socket, sid, "main", opening)
        events = await _events(socket, lambda event: event["type"] == "assistant_delta")
        first = await _steer(managers[0], sid, "first", "First correction")
        tail = await _steer(managers[0], sid, "tail", "Second correction")
        later = ["Third correction"] if scenario == "eof-after-cancel" else []
        if later:
            await _steer(managers[0], sid, "later", later[0])
        events += await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        result = events[-1]
        request_id = result["request_id"]
        if scenario.startswith("eof-"):
            assert (work / "release-group-eof").exists()
        assert [row["prompt"] for row in _wire(work) if "prompt" in row] == [
            opening, "First correction", "Second correction", *later,
        ]
        assert [event["content"] for event in events if event["type"] == "user_message"][-2-len(later):] == [
            "First correction", "Second correction", *later,
        ]
        assert (await db.get_submission_for_request(sid, first.request_id))["native_inputs"][0]["write_order"] == 1
        last = await db.get_submission_for_request(sid, tail.request_id)
        assert last["native_inputs"][0]["write_order"] == 2
        if scenario == "tail-rejected":
            assert last["execution_state"] == "withdrawn"
        elif scenario == "observed":
            assert last["delivery_state"] == "confirmed"
        elif scenario == "live-handoff":
            assert (await db.get_client_submission(sid, "main"))["delivery_state"] == "unknown"
            assert (await db.get_submission_for_request(sid, first.request_id))["delivery_state"] == "confirmed"
            assert last["delivery_state"] == "unknown"
        live = LiveReply(request_id, backend=BACKEND)
        for event in events:
            live.observe(event)
        if answer is None:
            assert not result["content"]["final_answer"]
            if scenario == "observed-refusal":
                assert result["content"]["recording_integrity"] == "complete"
                saved_terminal = next(row for row in await db.load_messages(sid) if row["type"] == "result")
                assert saved_terminal["tool_input"]["acp_resume_exit"]["steer_writes"] == {
                    first.request_id: 1, tail.request_id: 2,
                }
                assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
            else:
                assert result["content"]["recording_integrity"] == "incomplete"
                issue = "native_input_recording_failed" if scenario == "proof-failed" else "native_input_group_incomplete"
                assert result["content"]["recording_issues"][issue] >= 1
            if scenario in {"eof-cancelled", "eof-after-cancel"}:
                assert result["content"]["status"] == ("failed" if later else "interrupted")
                assert last["native_inputs"][0]["stop_reason"] == "cancelled"
                assert (await db.get_client_submission(sid, "first"))["native_inputs"][0]["stop_reason"] is None
                if later:
                    assert (await db.get_client_submission(sid, "later"))["delivery_state"] == "unknown"
                assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
            if scenario == "proof-failed":
                saved = await db.read_session_result(sid, request_id)
                assert saved.outcome is not None and saved.outcome.status == "failed"
                assert saved.missing is None
            messages = await db.load_messages(sid)
            assert "Final answer." in "".join(row["content"] for row in messages
                                             if row["role"] == "assistant" and row["type"] == "text")
            return
        assert result["content"]["status"] == "success"
        assert live.missing is None and "".join(live.fragments).strip() == answer
        final = result["content"]["final_answer"]
        assert final["message_seqs"]

    async with boot():
        restored = await db.read_session_result(sid, request_id)
        assert restored.missing is None and restored.reply_text() == answer
        assert list(restored.message_seqs) == final["message_seqs"]
        assert restored.outcome.activity.model_dump() == result["content"]["activity"]
        assert restored.outcome.activity.attempt_id == final["attempt_id"]
        unconfirmed = await db.read_session_result(sid, first.request_id)
        assert unconfirmed.missing == "input_unconfirmed"

    async with boot() as (client, _):
        page = await client.get(f"/api/sessions/{sid}/messages", params={"view": "browser", "before_seq": 10000})
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert page.is_success and exported.is_success
        assert "".join(
            row["content"] for row in exported.json()["messages"] if row["seq"] in final["message_seqs"]
        ).strip() == answer
        group = {
            "request_id": request_id,
            "attempt_id": final["attempt_id"],
            "input_group_id": final["source"]["input_group_id"],
        }
        for rows in (events, page.json()["messages"], exported.json()["messages"]):
            corrections = [row for row in rows if row.get("content") in ("First correction", "Second correction")]
            assert len(corrections) == 2
            assert all(row["tool_input"]["native_steer_group"] == group for row in corrections)
        if scenario == "after-tool":
            duplicate = await client.post(f"/api/sessions/{sid}/duplicate", json={})
            assert duplicate.status_code == 201, duplicate.text
            copied = duplicate.json()["id"]
            assert await db.get_submission_for_request(copied, request_id) is None
            copied_result = await db.read_session_result(copied, request_id)
            assert copied_result.missing is None and copied_result.reply_text() == answer
            assert copied_result.message_seqs == restored.message_seqs
            assert (await db.read_session_result(copied, first.request_id)).missing == "input_unconfirmed"
            imported = await client.post("/api/sessions/import", json={
                "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                "messages": exported.json()["messages"],
            })
            assert imported.status_code == 201, imported.text
            imported_id = imported.json()["id"]
            imported_result = await db.read_session_result(imported_id, request_id)
            assert imported_result.reply_text() == answer and imported_result.message_seqs == restored.message_seqs
            assert imported_result.outcome.activity == restored.outcome.activity
            imported_fork = await client.post(f"/api/sessions/{imported.json()['id']}/duplicate", json={})
            assert imported_fork.status_code == 201, imported_fork.text
            imported_copy = await db.read_session_result(imported_fork.json()["id"], request_id)
            assert imported_copy.reply_text() == answer and imported_copy.message_seqs == restored.message_seqs
            retained = exported.json()["messages"]
            another_request = "second-opening"
            duplicate_group = json.loads(
                json.dumps(retained).replace(request_id, another_request)
                .replace(final["attempt_id"], "second-attempt")
                .replace(final["source"]["connection_generation"], "second-connection")
                .replace(final["source"]["root_session_id"], "second-root")
                .replace(first.request_id, "second-first-input").replace(tail.request_id, "second-tail-input"),
            )
            for row in duplicate_group:
                row["seq"] += len(retained)
                if row.get("terminal_request_id") == another_request:
                    row["content"]["final_answer"]["message_seqs"] = [seq + len(retained) for seq in final["message_seqs"]]
            two_groups = await client.post("/api/sessions/import", json={
                "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                "messages": retained + duplicate_group,
            })
            assert two_groups.status_code == 201, two_groups.text
            two_groups_id = two_groups.json()["id"]
            assert (await db.read_session_result(two_groups_id, request_id)).reply_text() == answer
            assert (await db.read_session_result(two_groups_id, another_request)).reply_text() == answer
            correction = next(row for row in retained if row["content"] == "First correction")
            assert correction["tool_input"]["request_context"]["request_id"] == first.request_id
            correction["tool_input"]["native_steer_group"] = {
                "request_id": "foreign-request", "attempt_id": "foreign-attempt", "input_group_id": "foreign-opening",
            }
            wrong_member = await client.post("/api/sessions/import", json={
                "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                "messages": retained,
            })
            assert wrong_member.status_code == 400, wrong_member.text
            missing_member = exported.json()["messages"]
            exported_terminal = next(row for row in missing_member if row.get("terminal_request_id") == request_id)
            del exported_terminal["tool_input"]["acp_answer_group"]["steer_writes"][first.request_id]
            rejected_group = await client.post("/api/sessions/import", json={
                "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                "messages": missing_member,
            })
            assert rejected_group.status_code == 400, rejected_group.text
            stored_link = next(row for row in imported.json()["messages"] if row["content"] == "First correction")
            assert stored_link["tool_input"]["native_steer_group"]["input_id"] == first.request_id
            assert "request_context" not in stored_link["tool_input"]
            assert "copied_input" not in stored_link["tool_input"]
            assert await db.get_submission_for_request(imported_id, first.request_id) is None
            assert (await db.read_session_result(imported_id, first.request_id)).outcome is None
            retained_export = await client.get(f"/api/sessions/{imported_id}/message-export")
            assert retained_export.is_success, retained_export.text
            retained_rows = retained_export.json()["messages"]
            reimported = await client.post("/api/sessions/import", json={
                "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                "messages": retained_rows,
            })
            assert reimported.status_code == 201, reimported.text
            assert (await db.read_session_result(reimported.json()["id"], request_id)).reply_text() == answer
            member_cases = [(None, False), (12, False), ("", False), (tail.request_id, False), (tail.request_id, True)]
            for input_id, omit in member_cases:
                rows = retained_export.json()["messages"]
                member = next(row for row in rows if row["content"] == "First correction")
                member["tool_input"]["native_steer_group"]["input_id"] = input_id
                if omit:
                    outcome = next(row for row in rows if row.get("terminal_request_id") == request_id)
                    del outcome["tool_input"]["acp_answer_group"]["steer_writes"][first.request_id]
                rejected = await client.post("/api/sessions/import", json={
                    "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                    "messages": rows,
                })
                assert rejected.status_code == 400, rejected.text
            for row in retained_rows:
                if (link := (row.get("tool_input") or {}).get("native_steer_group")) is not None:
                    link.pop("input_id")
            legacy_typed = await client.post("/api/sessions/import", json={
                "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                "messages": retained_rows,
            })
            assert legacy_typed.status_code == 201, legacy_typed.text
            assert (await db.read_session_result(legacy_typed.json()["id"], request_id)).reply_text() == answer
            legacy_fields = [
                {"imported_acp_answer_group": True},
                {"acp_answer_group": {"custom": True},
                 "acp_group_opening": {"version": 1, "owner_session_id": "legacy note", "custom": True}},
            ]
            legacy = await client.post("/api/sessions/import", json={
                "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND,
                "messages": [{"role": "system", "type": "result", "content": "Old reply", "tool_input": fields}
                             for fields in legacy_fields],
            })
            assert legacy.status_code == 201, legacy.text
            assert [row["tool_input"] for row in await db.load_messages(legacy.json()["id"])] == legacy_fields
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
        assert verify_main(stored) == CURRENT_VERSION

    if scenario == "after-tool":
        for affected in (sid, copied, imported_id, imported_fork.json()["id"]):
            async with db.transaction(write=True) as tx:
                correction = await tx.fetch_one(
                    "SELECT seq,tool_input FROM messages WHERE session_id=? "
                    "AND role='user' AND json_type(tool_input,'$.native_steer_group')='object' ORDER BY seq LIMIT 1",
                    (affected,),
                )
                assert correction is not None
                await tx.execute(
                    "UPDATE messages SET tool_input=json_set(tool_input,'$.native_steer_group.input_group_id','wrong-opening') "
                    "WHERE session_id=? AND seq=?", (affected, correction[0]),
                )
            result = await db.read_session_result(affected, request_id)
            if affected in (sid, copied):
                async with boot() as (client, _):
                    response = await client.get(f"/api/sessions/{affected}?view=browser")
                    assert response.status_code == 200, response.text[:200]
                    rows = response.json()["messages"]
                    assert any(row["content"] == "First correction" for row in rows)
                    assert any(row["type"] == "tool_use" for row in rows)
                    outcome = next(row["content"] for row in rows if row["type"] == "result")
                    assert outcome["status"] == "success" and not outcome.get("final_answer")
                assert result.missing == "answer_reference_invalid" and result.outcome.status == "success"
                if affected == sid:
                    assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
            else:
                # Imported history has no independent original opening receipt.
                assert result.missing == "input_unconfirmed" and result.outcome is None
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP group answer opening"):
                    verify_main(stored)
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                 (correction[1], affected, correction[0]))
        account_id = (await db.get_agent(agent_id))["user_id"]
        two_groups_snapshot = (await db.read_message_export(two_groups_id, account_id, limit=1)).snapshot
        async with db.transaction(write=False) as tx:
            link = await tx.fetch_one(
                "SELECT seq,tool_input FROM messages WHERE session_id=? AND role='user' "
                "AND json_type(tool_input,'$.native_steer_group')='object' ORDER BY seq LIMIT 1",
                (two_groups_id,),
            )
        assert link is not None
        ambiguous = link[1].replace('"input_group_id":', '"input_group_id":"wrong-rpc","input_group_id":', 1)
        oversized = link[1].rstrip()[:-1] + ', "extra_number":' + '9' * 10000 + '}'
        deep = link[1].rstrip()[:-1] + ', "extra_detail":' + '[' * 1100 + '0' + ']' * 1100 + '}'
        for damaged in (ambiguous, oversized, deep):
            assert damaged != link[1]
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (damaged, two_groups_id, link[0]))
            assert (await db.read_session_result(two_groups_id, request_id)).missing == "input_unconfirmed"
            assert (await db.read_session_result(two_groups_id, another_request)).reply_text() == answer
            with pytest.raises(RuntimeRecordError):
                await db.read_message_export(
                    two_groups_id, account_id, snapshot=two_groups_snapshot, after_seq=final["message_seqs"][-1], limit=2,
                )
            newest = await db.read_message_export(
                two_groups_id, account_id, snapshot=two_groups_snapshot, after_seq=duplicate_group[-1]["seq"] - 1,
            )
            assert [row.terminal_request_id for row in newest.messages] == [another_request]
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP group answer opening"):
                    verify_main(stored)
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (link[1], two_groups_id, link[0]))
        snapshot = (await db.read_message_export(imported_id, account_id, limit=1)).snapshot
        async with db.transaction(write=False) as tx:
            stored_inputs = await tx.fetch_one("SELECT tool_input FROM messages WHERE session_id=? AND seq=?",
                                               (imported_id, stored_link["seq"]))
            stored_roster = await tx.fetch_one("SELECT tool_input FROM messages WHERE session_id=? AND terminal_request_id=?",
                                               (imported_id, request_id))
        assert stored_inputs is not None and stored_roster is not None
        for input_id, omit in member_cases:
            fields = json.loads(stored_inputs[0])
            fields["native_steer_group"]["input_id"] = input_id
            roster = json.loads(stored_roster[0])
            if omit:
                del roster["acp_answer_group"]["steer_writes"][first.request_id]
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                 (json.dumps(fields), imported_id, stored_link["seq"]))
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                                 (json.dumps(roster), imported_id, request_id))
            verdict = await db.read_session_result(imported_id, request_id)
            assert verdict.missing == "answer_reference_invalid" and verdict.outcome.status == "success"
            with pytest.raises(RuntimeRecordError):
                await db.read_message_export(imported_id, account_id, snapshot=snapshot,
                                             after_seq=exported_terminal["seq"] - 1, limit=1)
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
                    verify_main(stored)
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                 (stored_inputs[0], imported_id, stored_link["seq"]))
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                                 (stored_roster[0], imported_id, request_id))
        for affected in (imported_id, imported_fork.json()["id"]):
            async with db.transaction(write=True) as tx:
                saved_roster = await tx.fetch_one(
                    "SELECT tool_input FROM messages WHERE session_id=? AND terminal_request_id=?", (affected, request_id),
                )
                assert saved_roster is not None
                fields = json.loads(saved_roster[0])
                del fields["acp_answer_group"]["steer_writes"][first.request_id]
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                                 (json.dumps(fields), affected, request_id))
            omitted = await db.read_session_result(affected, request_id)
            assert omitted.missing == "answer_reference_invalid" and omitted.outcome.status == "success"
            with pytest.raises(RuntimeRecordError):
                await db.load_messages(affected, limit=1, newest_first=True)
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
                    verify_main(stored)
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                                 (saved_roster[0], affected, request_id))
        for field in ("request_id", "attempt_id", "duplicate"):
            async with db.transaction(write=False) as tx:
                correction = await tx.fetch_one(
                    "SELECT seq,tool_input FROM messages WHERE session_id=? "
                    "AND role='user' AND json_type(tool_input,'$.native_steer_group')='object' ORDER BY seq LIMIT 1",
                    (imported_id,),
                )
            assert correction is not None
            inputs = json.loads(correction[1])
            link = inputs["native_steer_group"]
            if field == "duplicate":
                encoded = json.dumps(inputs).replace(
                    json.dumps(link), json.dumps(link)[:-1] + ', "input_group_id": "wrong-opening"}',
                )
            else:
                link[field] = "wrong-" + field
                encoded = json.dumps(inputs)
            async with boot() as (client, _):
                exported_rows = exported.json()["messages"]
                member = next(row for row in exported_rows if row["seq"] == correction[0])
                member["tool_input"] = None
                import_body = json.dumps({
                    "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND,
                    "typed_transcript": True, "messages": exported_rows,
                })
                original = json.dumps(member)
                assert import_body.count(original) == 1
                import_body = import_body.replace(original, original.replace('"tool_input": null', f'"tool_input": {encoded}', 1))
                rejected = await client.post("/api/sessions/import", content=import_body,
                                             headers={"Content-Type": "application/json"})
                assert rejected.status_code == 400, rejected.text
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                 (encoded, imported_id, correction[0]))
            assert (await db.read_session_result(imported_id, request_id)).missing == "input_unconfirmed"
            with pytest.raises(RuntimeRecordError):
                await db.read_message_export(imported_id, account_id, snapshot=snapshot, after_seq=final["message_seqs"][-1])
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP group answer opening"):
                    verify_main(stored)
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                 (correction[1], imported_id, correction[0]))
        async with db.transaction(write=True) as tx:
            progress = await tx.fetch_one(
                "SELECT seq,runtime_metadata FROM messages WHERE session_id=? AND type='text' AND role='assistant' "
                "AND json_type(runtime_metadata,'$.record.source.connection_generation')='text' ORDER BY seq LIMIT 1",
                (imported_id,),
            )
            assert progress is not None and progress[0] not in final["message_seqs"]
            await tx.execute(
                "UPDATE messages SET runtime_metadata=json_set(runtime_metadata,'$.record.source.connection_generation','wrong') "
                "WHERE session_id=? AND seq=?", (imported_id, progress[0]),
            )
        assert (await db.read_session_result(imported_id, request_id)).missing == "input_unconfirmed"
        with pytest.raises(RuntimeRecordError):
            await db.load_messages(imported_id, limit=1, newest_first=True)
        with pytest.raises(RuntimeRecordError):
            await db.read_message_export(imported_id, account_id, snapshot=snapshot, after_seq=final["message_seqs"][-1])
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET runtime_metadata=? WHERE session_id=? AND seq=?",
                             (progress[1], imported_id, progress[0]))
        backup = work / "full-backup.sqlite"
        archive = work.parent / "account.zip"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
        owner = (await db.get_agent(agent_id))["user_id"]
        export_account(settings.model_copy(), owner, archive, home=work.parent)
        migrated = import_account(archive, home=work.parent / "account-import")
        with closing(sqlite3.connect(migrated.db_path)) as stored:
            assert verify_main(stored) == CURRENT_VERSION
            for table in ("sessions", "messages", "client_submissions"):
                assert stored.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        restored_db = Database(str(backup))
        try:
            await restored_db.initialize()
            backup_result = await restored_db.read_session_result(sid, request_id)
            assert backup_result.reply_text() == answer and backup_result.message_seqs == restored.message_seqs
            assert backup_result.outcome.activity == restored.outcome.activity
        finally:
            await restored_db.close()

        for claimed_tail, position, erase_owner in (
            (tail.request_id, 2, False), (first.request_id, 1, False), (tail.request_id, 2, True),
        ):
            async with db.transaction(write=True) as tx:
                if erase_owner:
                    raw = await tx.fetch_one("SELECT native_inputs FROM client_submissions WHERE request_id=?", (first.request_id,))
                    assert raw is not None
                    receipts = json.loads(raw[0])
                    item = json.dumps(receipts[0])
                    ambiguous = json.dumps(receipts).replace(item, item[:-1] + ', "owner_request_id":"foreign-request"}', 1)
                    await tx.execute("UPDATE client_submissions SET execution_owner=NULL,native_inputs=? WHERE request_id=?",
                                     (ambiguous, first.request_id))
                await tx.execute(
                    "UPDATE messages SET tool_input=json_set(tool_input,'$.acp_answer_group.tail_input_id',?,"
                    "'$.acp_answer_group.steer_writes',json_object(?,?)) WHERE session_id=? AND terminal_request_id=?",
                    (claimed_tail, claimed_tail, position, sid, request_id),
                )
            rejected = await db.read_session_result(sid, request_id)
            assert rejected.missing == "answer_reference_invalid" and rejected.outcome.status == "success"
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
                    verify_main(stored)
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE client_submissions SET execution_owner=?,native_inputs=? WHERE request_id=?",
                             (request_id, raw[0], first.request_id))
            await tx.execute(
                "UPDATE messages SET tool_input=json_set(tool_input,'$.acp_answer_group.tail_input_id',?,"
                "'$.acp_answer_group.steer_writes',json_object(?,1,?,2)) WHERE session_id=? AND terminal_request_id=?",
                (tail.request_id, first.request_id, tail.request_id, sid, request_id),
            )
            await tx.execute(
                "UPDATE messages SET tool_input=json_set(tool_input,'$.acp_answer_group.owner_session_id',?) "
                "WHERE session_id=? AND terminal_request_id=?", (copied, sid, request_id),
            )
        assert (await db.read_session_result(sid, request_id)).missing is not None
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
                verify_main(stored)
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE messages SET tool_input=json_set(tool_input,'$.acp_answer_group.owner_session_id',?) "
                "WHERE session_id=? AND terminal_request_id=?", (sid, sid, request_id),
            )
            copied_inputs = await tx.fetch_all(
                "SELECT seq,tool_input FROM messages WHERE session_id=? AND role='user'", (copied,),
            )
        for mutation in (
            ("'$.copied_input.delivery_state'", "AND json_extract(tool_input,'$.copied_input.request_id')=?"),
            ("'$.copied_input'", "AND json_extract(tool_input,'$.copied_input.request_id')=?"),
            ("'$.copied_input','$.request_context'", ""),
        ):
            paths, scope = mutation
            async with db.transaction(write=True) as tx:
                await tx.execute(
                    f"UPDATE messages SET tool_input=json_remove(tool_input,{paths}) WHERE session_id=? AND role='user' {scope}",
                    (copied, request_id) if scope else (copied,),
                )
            assert (await db.read_session_result(copied, request_id)).missing == "input_unconfirmed"
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
                with pytest.raises(RuntimeError, match="invalid ACP group answer opening"):
                    verify_main(stored)
            async with db.transaction(write=True) as tx:
                for seq, fields in copied_inputs:
                    await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (fields, copied, seq))
        async with db.transaction(write=True) as tx:
            copied_terminal = await tx.fetch_one(
                "SELECT tool_input FROM messages WHERE session_id=? AND terminal_request_id=?", (copied, request_id),
            )
            await tx.execute(
                "UPDATE messages SET tool_input=json_remove(tool_input,'$.copied_input') WHERE session_id=? AND role='user' "
                "AND json_extract(tool_input,'$.request_context.request_id')=?", (copied, first.request_id),
            )
            await tx.execute(
                "UPDATE messages SET tool_input=json_set(tool_input,'$.acp_answer_group.steer_writes',json_object(?,2)) "
                "WHERE session_id=? AND terminal_request_id=?", (tail.request_id, copied, request_id),
            )
        assert (await db.read_session_result(copied, request_id)).missing == "answer_reference_invalid"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
                verify_main(stored)
        async with db.transaction(write=True) as tx:
            for seq, fields in copied_inputs:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (fields, copied, seq))
            await tx.execute(
                "UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                (copied_terminal[0], copied, request_id),
            )
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE messages SET runtime_metadata=json_remove(runtime_metadata,'$.record.source.connection_generation') "
                "WHERE session_id=? AND terminal_request_id=?", (sid, request_id),
            )
        assert (await db.read_session_result(sid, request_id)).missing is not None
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE messages SET runtime_metadata=json_set(runtime_metadata,'$.record.source.connection_generation',?) "
                "WHERE session_id=? AND terminal_request_id=?",
                (final["source"]["connection_generation"], sid, request_id),
            )
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=json_remove(native_inputs,'$[0].stop_reason') "
                "WHERE session_id=? AND request_id=?", (sid, first.request_id),
            )
        rejected = await db.read_session_result(sid, request_id)
        assert rejected.missing == "answer_reference_invalid" and rejected.outcome.status == "success"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
                verify_main(stored)
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].stop_reason','end_turn') "
                "WHERE session_id=? AND request_id=?", (sid, first.request_id),
            )
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].rpc_id','wrong-opening') "
                "WHERE session_id=? AND request_id=?", (sid, request_id),
            )
        assert (await db.read_session_result(sid, request_id)).missing == "input_unconfirmed"
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as stored:
            with pytest.raises(RuntimeError, match="invalid ACP group answer opening"):
                verify_main(stored)


@pytest.mark.parametrize(("scenario", "status", "state", "error_code", "answer"), [
    ("tail-error", "failed", "unknown", -32603, None),
    ("tail-invalid-before-error", "failed", "unknown", -32601, None),
    ("tail-rejected", "success", "rejected", -32601, "Original saved answer"),
    ("tail-rejected-empty", "success", "rejected", -32601, ""),
])
async def test_acp_tail_error_only_falls_back_when_the_method_was_rejected(
    acp_installation, scenario, status, state, error_code, answer,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", f"fixture steering {scenario}")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            correction = await _steer(managers[0], sid, "correction", "Original correction")
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == status
        assert (frames[-1]["content"]["final_answer"] is not None) == (answer is not None)
        opening_request_id = frames[-1]["request_id"]
        if answer is not None:
            live = LiveReply(opening_request_id, backend=BACKEND)
            for event in prefix + frames:
                live.observe(event)
            assert live.missing is None and "".join(live.fragments).strip() == answer
            visible = await db.load_messages(sid)
            assert any("Unattributed text after A." in str(row["content"]) for row in visible)
        row = await db.get_submission_for_request(sid, correction.request_id)
        assert row["native_inputs"][0]["response_error_code"] == error_code
        assert row["native_inputs"][0]["state"] == state

    async with boot() as (client, _):
        projected = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()
        assert projected["execution"]["state"] == ("unknown" if state == "unknown" else "withdrawn")
        if answer is not None:
            restored = await db.read_session_result(sid, opening_request_id)
            assert restored.missing is None and restored.reply_text() == answer
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            f"fixture steering {scenario}", "Original correction",
        ]


@pytest.mark.parametrize("mode", [
    "registered-unknown", "registered-observed", "registered-duplicate", "registered-late-tool", "registered-saturated",
])
async def test_acp_steer_response_still_correlates_after_registration(
    acp_installation, mode,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    duplicate = mode == "registered-duplicate"
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering marked {mode}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        correction = await _steer(managers[0], sid, "correction", "Original correction")
        try:
            async with asyncio.timeout(5):
                while (not (inputs := (await db.get_client_submission(sid, "correction"))["native_inputs"])
                       or inputs[0]["stop_reason"] is None):
                    await asyncio.sleep(.01)
            proof, = inputs
            assert proof["state"] == ("accepted" if mode == "registered-observed" else "unknown")
            url = f"/api/sessions/{sid}/submissions/correction"
            before = (await client.get(url)).json()
            assert before["request_id"] == correction.request_id
            assert before["execution"]["native_inputs"] == [proof]
            assert (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
            (work / "release-second-response").touch()
            await _events(socket, lambda event: event["type"] == "assistant_delta" and "After second" in str(event))
            assert (await client.get(f"/api/sessions/{sid}")).json()["can_steer"] is duplicate
            assert (await client.get(url)).json()["execution"]["native_inputs"] == [proof]
        finally:
            (work / "release-second-response").touch()
            (work / "release-root-response").touch()
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == ("success" if duplicate else "failed")
        stored, = (await db.get_submission_for_request(sid, correction.request_id))["native_inputs"]
        assert stored == proof
        if not duplicate:
            saved = next(row["content"] for row in await db.load_messages(sid) if row["type"] == "result")
            if mode == "registered-saturated":
                assert len(saved["recording_locations"]) == 8
                assert saved["recording_issues"].get("conflicting_steer_method_not_found") == 1
            else:
                assert any(item.get("response_error_code") == -32601 and item.get("write_order") == proof["write_order"]
                           for item in saved["recording_locations"])
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        if mode == "registered-late-tool":
            assert any(frame.get("mcp") == "after conflict" and frame["accepted"] for frame in _wire(work))
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            f"fixture steering marked {mode}", "Original correction",
        ]
    if mode == "registered-observed":
        async with boot() as (client, _):
            restored = (await client.get(url)).json()
            assert restored["request_id"] == correction.request_id
            assert restored["execution"]["native_inputs"] == [proof]
            assert not restored["execution"]["recoverable_input"]
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
            assert [frame["rpc"] for frame in _wire(work) if frame.get("prompt") == "Original correction"] == [
                proof["rpc_id"],
            ]


@pytest.mark.parametrize("mode", [
    "term", "kill", "handled", "eof-before-term", "abnormal", "confirmed", "residual", "inherited-stdout",
])
async def test_acp_interrupted_exit_cannot_complete_a_dispatch_refusal(
    acp_installation, short_process_shutdown, monkeypatch, mode,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    (work / "force-peer-exit").write_text(mode)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-rejected")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        run = managers[0].get_session(sid)._run.backend
        terminate = run_module.signal_process_group
        signals = []

        def observe_signal(proc, sig):
            signals.append((run.connection is None, proc.returncode))
            return terminate(proc, sig)

        monkeypatch.setattr(run_module, "signal_process_group", observe_signal)
        correction = await _steer(managers[0], sid, "correction", "Original correction")
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]["content"]
        assert any(frame.get("held_close") == mode for frame in _wire(work))
        phases = {entry["phase"] for entry in run.retirement_phases}
        assert ("term_exit" in phases) == (mode != "abnormal")
        if mode in {"residual", "inherited-stdout"}:
            # Both leaders exited normally. Only the redirected worker
            # allowed the original protocol reader to finish before TERM.
            assert signals[0] == (mode == "residual", 0)
            assert run.connection is None and run.process_exit_code == 0
        else:
            assert ("kill_exit" in phases) == (mode == "kill")
        if mode == "eof-before-term":
            assert signals == [(True, None)] and run.process_exit_code == 0
        assert run.retirement_state == "proven" and run.collection_error is None
        confirmed = mode in {"confirmed", "residual"}
        saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()
        assert saved["request_id"] == correction.request_id
        assert saved["execution"]["recoverable_input"] is confirmed
        proof, = saved["execution"]["native_inputs"]
        assert (proof["state"], proof["response_error_code"]) == ("rejected" if confirmed else "unknown", -32601)
        opening, = (await db.get_client_submission(sid, "main"))["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("accepted" if confirmed else "unknown", "end_turn")
        assert terminal["status"] == ("success" if confirmed else "failed")
        assert (terminal["final_answer"] is not None) == confirmed
        if not confirmed:
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        assert sum(frame.get("prompt") == "Original correction" for frame in _wire(work)) == 1


@pytest.mark.parametrize("mode", ["registered-refused", "registered-close", "registered-unclean"])
async def test_acp_conflict_after_dispatch_refusal_blocks_recovery_and_opening_answer(
    acp_installation, mode,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering {mode}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        correction = await _steer(managers[0], sid, "correction", "Original correction")
        try:
            async with asyncio.timeout(5):
                while (not (inputs := (await db.get_client_submission(sid, "correction"))["native_inputs"])
                       or inputs[0]["response_error_code"] is None):
                    await asyncio.sleep(.01)
            assert inputs[0]["response_error_code"] == -32601
            assert not (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
        finally:
            (work / "release-second-response").touch()
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()
        assert saved["request_id"] == correction.request_id
        assert saved["execution"]["state"] == "unknown" and not saved["execution"]["recoverable_input"]
        proof, = (await db.get_submission_for_request(sid, correction.request_id))["native_inputs"]
        assert (proof["state"], proof["response_error_code"]) == ("unknown", -32601)
        opening, = (await db.get_client_submission(sid, "main"))["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("unknown", "end_turn")
        assert terminal["content"]["status"] == "failed" and terminal["content"]["final_answer"] is None
        stored = next(row["content"] for row in await db.load_messages(sid) if row["type"] == "result")
        issue = "unconfirmed_steer_refusal" if mode == "registered-unclean" else "conflicting_steer_response"
        assert stored["recording_issues"][issue] == 1
        assert stored.get("final_answer") is None
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            f"fixture steering {mode}", "Original correction",
        ]


@pytest.mark.parametrize(("mode", "revoked"), [
    ("tail-conflict", False), ("tail-conflict-first", False), ("tail-duplicate", False), ("tail-duplicate", True),
])
async def test_acp_dispatch_refusal_requires_consistent_responses(
    acp_installation, monkeypatch, mode, revoked,
):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    await db.save_connector_installation(
        installation_id="fixture-github", user_id=owner, kind="github", auth_type="oauth", label="Fixture",
        secret_encrypted="fixture", external_account_id="1", created_at="2026-01-01", scopes=["read"],
    )
    await db.set_owned_agent_connector(agent_id, "fixture-github", True, owner)
    if not revoked:
        await db.update_connector_installation("fixture-github", needs_reconnect=True)
    managers, challenges = [], []
    entered, release = asyncio.Event(), asyncio.Event()
    activate = HarnessRun.activate_mcp_steer

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)

    async def hold_authorization():
        entered.set()
        await release.wait()
        await authorize()

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering {mode}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        correction = await _steer(managers[0], sid, "correction", "Original correction")
        async with asyncio.timeout(5):
            while not challenges:
                await asyncio.sleep(.01)
        chat = managers[0].get_session(sid)
        gate = mcp_input_gate(verify(mint(sid, user_id=chat.user_id, run_lease_id=chat._run.backend.run_lease_id)))
        assert gate is not None
        authorize = gate.authorize
        monkeypatch.setattr(gate, "authorize", hold_authorization)
        token = mint(sid, "fixture-github", owner, run_lease_id=chat._run.backend.run_lease_id, transport_only=True)
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http, streamable_http_client(
            str(client.base_url.join("/mcp/github/mcp")), http_client=http,
        ) as (read, write, _), ClientSession(read, write) as tools:
            await tools.initialize()
            pending = asyncio.create_task(tools.call_tool("list_repos", {gate.binding.field: challenges[0]}))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                (work / "release-steer-response").touch()
                # Hold A open to distinguish a revoked token from a sealed run.
                await _events(socket, lambda event: event["type"] == "assistant_delta" and "After both" in str(event))
                assert gate.recognizes_challenge(challenges[0])
                if revoked:
                    await db.update_connector_installation("fixture-github", needs_reconnect=True)
            finally:
                (work / "release-root-response").touch()
                release.set()
            assert (await pending).isError and not gate.input_seen(correction.request_id)
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        rejected = mode == "tail-duplicate" and not revoked
        proof, = (await db.get_submission_for_request(sid, correction.request_id))["native_inputs"]
        assert (proof["state"], proof["response_error_code"]) == ("rejected" if rejected else "unknown", -32601)
        assert terminal["content"]["status"] == ("success" if rejected else "failed")
        saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()["execution"]
        assert saved["state"] == ("withdrawn" if rejected else "unknown")
        assert ((await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None) == rejected


@pytest.mark.parametrize(("response", "timing"), [
    (response, timing)
    for response in ("success", "method-error", "denied")
    for timing in ("authorize-first", "pending-at-rpc")
] + [("success", "after-rpc"), ("refusal", "after-rpc"),
     ("method-error", "overlapping"), ("method-error", "next-authorization"), ("denied", "next-authorization"),
     ("ordinary-error", "next-authorization"), ("timeout", "next-authorization"), ("timeout", "overlapping"),
     ("conflict", "overlapping"),
     ("revoked", "authorize-first"), ("revoked-rejected", "authorize-first"),
     ("revoked-rejected", "pending-at-rpc"), ("timeout", "pending-at-rpc")])
async def test_acp_steer_response_and_http_authorization_settle_the_same_registered_input(
    acp_installation, monkeypatch, caplog, response, timing,
):
    boot, db, work, agent_id = acp_installation
    entered, release, received, written = (asyncio.Event() for _ in range(4))
    managers, challenges = [], []
    activate, receive = HarnessRun.activate_mcp_steer, AntigravityDriver.receive_frame
    steer_rpc = None
    caplog.set_level(logging.INFO)

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)
        written.set()

    def observe(driver, run, frame, **kwargs):
        output = receive(driver, run, frame, **kwargs)
        if steer_rpc is not None and frame.get("id") == steer_rpc:
            received.set()
        return output

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe)
    scenario = {
        "success": "tail-authorization",
        "refusal": "tail-authorization-refusal",
        "method-error": "tail-authorization-rejected",
        "ordinary-error": "tail-authorization-error",
        "conflict": "tail-authorization-conflict",
        "denied": "tail-authorization-rejected",
        "revoked": "tail-authorization",
        "revoked-rejected": "tail-authorization-rejected",
        "timeout": "tail-authorization-rejected",
    }[response]
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering marked {scenario}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        correction = await _steer(manager, sid, "correction", "Original correction")
        await asyncio.wait_for(written.wait(), 5)
        chat = manager.get_session(sid)
        challenge, = challenges
        steer_rpc = (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["rpc_id"]
        token = mint(sid, user_id=chat.user_id, run_lease_id=chat._run.backend.run_lease_id)
        gate = mcp_input_gate(verify(token))
        assert gate is not None
        authorize = gate.authorize
        two_calls = timing in {"overlapping", "next-authorization"}
        second_entered, allow_second = asyncio.Event(), asyncio.Event()

        async def wait_to_authorize():
            if two_calls and entered.is_set():
                second_entered.set()
                await allow_second.wait()
            else:
                entered.set()
                await release.wait()
                if response in {"timeout", "conflict"}:
                    raise DatabaseBusy("Authorization deadline")
                if two_calls:
                    raise PermissionError
            if response == "denied":
                raise PermissionError
            await authorize()

        monkeypatch.setattr(gate, "authorize", wait_to_authorize)
        from server.mcp_servers import ask_agent
        tool_entries = []
        base = ask_agent._api_base

        def enter_list():
            tool_entries.append("list")
            return base()

        monkeypatch.setattr(ask_agent, "_api_base", enter_list)
        async with _ticket_tools(client, chat) as call:
            invalid = await call(f"unknown-{challenge}", octopus_input_token=challenge)
            assert invalid.isError and challenge not in invalid.model_dump_json()
            assert challenge not in caplog.text and not entered.is_set()
            if timing == "after-rpc":
                (work / "release-steer-response").touch()
                await asyncio.wait_for(received.wait(), 5)
                async with asyncio.timeout(5):
                    while (proof := (await db.get_client_submission(sid, "correction"))["native_inputs"][0])["stop_reason"] is None:
                        await asyncio.sleep(.01)
                assert (proof["state"], proof["stop_reason"]) == (
                    "unknown", "refusal" if response == "refusal" else "end_turn",
                )
            revoked = response in {"revoked", "revoked-rejected"}
            if revoked and timing == "authorize-first":
                await db.update_agent(agent_id, mcp_servers=[])
            authorized = asyncio.create_task(call("list", octopus_input_token=challenge))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                if timing in {"pending-at-rpc", "next-authorization", "overlapping"}:
                    (work / "release-steer-response").touch()
                    await asyncio.wait_for(received.wait(), 5)
                    if scenario == "tail-authorization-rejected":
                        async with asyncio.timeout(5):
                            while (row := await db.get_client_submission(sid, "correction"))["native_inputs"][0]["response_error_code"] is None:
                                await asyncio.sleep(.01)
                        proof, = row["native_inputs"]
                        assert (proof["state"], proof["response_error_code"]) == ("unknown", -32601)
                        assert gate.recognizes_challenge(challenge)
                        await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
                        followup = await manager.start_message(
                            sid, "Queue after the native dispatcher closes steering",
                            client_request_id="next-after-dispatcher", steerable=True,
                        )
                        assert followup.disposition == "accepted"
                        if response == "denied" and timing == "pending-at-rpc":
                            later = await manager.start_message(
                                sid, "Follow the queued input", client_request_id="after-queue", steerable=True,
                            )
                            assert later.disposition == "accepted"
                            queued = (await _events(socket, lambda event: event["type"] == "queued"
                                                    and event["request_id"] == later.request_id))[-1]
                            detail = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
                            assert detail["can_steer"] is False
                            for state in (queued["dispatch_state"], detail["dispatch_state"]):
                                assert state["input_action"] == "queued"
                                assert [item["request_id"] for item in state["items"]] == [
                                    followup.request_id, later.request_id,
                                ]
                            assert await manager.cancel_request(sid, later.request_id)
                        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
                            f"fixture steering marked {scenario}", "Original correction",
                        ]
                        assert await manager.cancel_request(sid, followup.request_id)
                    else:
                        proof, = (await db.get_client_submission(sid, "correction"))["native_inputs"]
                        assert proof["stop_reason"] is proof["response_error_code"] is None
                    if revoked:
                        await db.update_agent(agent_id, mcp_servers=[])
                if two_calls:
                    # Start the second call on either side of the first denial,
                    # before the response waiter can acquire the output lock.
                    async with chat._run.backend._driver_output_lock:
                        if timing == "next-authorization":
                            release.set()
                            assert (await authorized).isError
                        second = asyncio.create_task(call("list", octopus_input_token=challenge))
                        await asyncio.wait_for(second_entered.wait(), 5)
                        if timing == "overlapping" and response != "conflict":
                            release.set()
                            assert (await authorized).isError
                    if response == "conflict":
                        # Both checks are pending when the contradiction arrives.
                        received.clear()
                        (work / "release-second-response").touch()
                        await asyncio.wait_for(received.wait(), 5)
                        release.set()
                        assert (await authorized).isError
                    authorized = second
                    await db.update_agent(agent_id, mcp_servers=["ask_agent"])
                    assert gate.recognizes_challenge(challenge)
                    if response == "ordinary-error":
                        # The next tool authorization cannot change a generic RPC failure.
                        async with asyncio.timeout(3):
                            while (proof := (await db.get_client_submission(sid, "correction"))["native_inputs"][0])["response_error_code"] is None:
                                await asyncio.sleep(.01)
                        assert (proof["state"], proof["response_error_code"]) == ("unknown", -32603)
                    if response in {"timeout", "conflict"}:
                        # The first check already lost the evidence needed for
                        # exclusion. The second cannot hold the group open.
                        (work / "release-root-response").touch()
                        async with asyncio.timeout(3):
                            while not gate.sealed:
                                await asyncio.sleep(.01)
                        assert not authorized.done()
                    allow_second.set()
                release.set()
                blocked = response in {"denied", "timeout", "conflict"} or revoked
                assert (await authorized).isError == blocked
                assert tool_entries == ([] if blocked else ["list"])
                if revoked:
                    assert not gate.input_seen(correction.request_id)
                (work / "release-steer-response").touch()
                await asyncio.wait_for(received.wait(), 5)
                if timing == "after-rpc":
                    async with asyncio.timeout(5):
                        while (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["state"] != "accepted":
                            await asyncio.sleep(.01)
                if response == "denied":
                    async with asyncio.timeout(5):
                        while gate.recognizes_challenge(challenge):
                            await asyncio.sleep(.01)
                        while (row := await db.get_client_submission(sid, "correction"))["native_inputs"][0]["response_error_code"] is None:
                            await asyncio.sleep(.01)
                    proof, = row["native_inputs"]
                    assert (proof["state"], proof["response_error_code"]) == ("unknown", -32601)
                    monkeypatch.setattr(gate, "authorize", authorize)
                    assert not gate.recognizes_challenge(challenge)
                    assert (await call("list", octopus_input_token=challenge)).isError
            finally:
                allow_second.set()
                release.set()
                (work / "release-root-response").touch()
        frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        successful = response in {"success", "denied", "revoked"}
        assert frames[-1]["content"]["status"] == ("success" if successful else "failed")
        if response == "refusal":
            assert frames[-1]["content"]["native_stop_reason"] == "refusal"
            saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()
            accepted, = saved["execution"]["native_inputs"]
            assert (accepted["state"], accepted["rpc_id"], accepted["stop_reason"]) == ("accepted", steer_rpc, "refusal")
            assert not saved["execution"]["recoverable_input"]
        proof, = (await db.get_submission_for_request(sid, correction.request_id))["native_inputs"]
        assert (proof["state"], proof["stop_reason"], proof["response_error_code"]) == {
            "success": ("accepted", "end_turn", None),
            "refusal": ("accepted", "refusal", None),
            "method-error": ("unknown", None, -32601),
            "ordinary-error": ("unknown", None, -32603),
            "denied": ("rejected", None, -32601),
            "revoked": ("unknown", "end_turn", None),
            "revoked-rejected": ("unknown", None, -32601),
            "timeout": ("unknown", None, -32601),
            "conflict": ("unknown", None, -32601),
        }[response]
        assert challenge not in caplog.text
        assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
        # Successful completion alone cannot cover a change to the MCP
        # configuration during authorization of a written steering input.
        if successful and (revoked or two_calls):
            result, = [row for row in await db.load_messages(sid) if row["type"] == "result"]
            assert result["tool_input"]["acp_input_group"]["coverage"] == "invalidated"
            assert assessment.risk == "input_unconfirmed"
        else:
            assert (assessment.risk is None) == successful, assessment
        if scenario == "tail-authorization-rejected":
            saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()
            assert saved["request_id"] == correction.request_id
            assert saved["execution"]["state"] == ("withdrawn" if response == "denied" else "unknown")
            if response == "denied":
                assert saved["execution"]["recoverable_input"]
            assert [item["prompt"] for item in _wire(work) if "prompt" in item] == [
                f"fixture steering marked {scenario}", "Original correction",
            ]


@pytest.mark.parametrize("reason", ["refusal", "max_tokens", "stop"])
async def test_acp_excluded_steer_preserves_opening_response_without_product_success(
    acp_installation, reason,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering tail-rejected-{reason}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        await _steer(managers[0], sid, "correction", "Original correction")
        if reason == "stop":
            async with asyncio.timeout(5):
                while not any(frame.get("prompt") == "Original correction" for frame in _wire(work)):
                    await asyncio.sleep(.01)
            assert await managers[0].interrupt(sid)
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == ("interrupted" if reason == "stop" else "failed")
        opening, = (await db.get_client_submission(sid, "main"))["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("accepted", "end_turn" if reason == "stop" else reason)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_input_group') "
                             "WHERE session_id=? AND terminal_request_id IS NOT NULL", (sid,))
            await tx.execute("UPDATE client_submissions SET native_inputs=json_remove(native_inputs,'$[0].steer_contract') "
                             "WHERE session_id=?", (sid,))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None


@pytest.mark.parametrize("variant", [
    "legacy", "lost-declarations", "lost-link", "receipt-only", "conflicting-native-owner", "conflicting-execution-owner",
])
async def test_acp_opening_answer_requires_its_original_steer_evidence(
    acp_installation, variant,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-rejected")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        steer = await _steer(managers[0], sid, "correction", "Original correction")
        request = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]["request_id"]
        async with db.transaction(write=True) as tx:
            if variant != "lost-link":
                await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_input_group') "
                                 "WHERE session_id=? AND terminal_request_id=?", (sid, request))
            if variant in {"lost-declarations", "receipt-only", "conflicting-native-owner", "conflicting-execution-owner"}:
                await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
                                 "WHERE session_id=? AND terminal_request_id=?", (sid, request))
                await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','unknown') "
                                 "WHERE session_id=? AND request_id=?", (sid, steer.request_id))
                if variant == "conflicting-native-owner":
                    await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,"
                                     "'$[0].owner_request_id','other') WHERE session_id=? AND request_id=?",
                                     (sid, steer.request_id))
                elif variant == "conflicting-execution-owner":
                    await tx.execute("UPDATE client_submissions SET execution_owner='other' "
                                     "WHERE session_id=? AND request_id=?", (sid, steer.request_id))
            if variant != "lost-declarations":
                await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.native_steer_group') "
                                 "WHERE session_id=? AND role='user'", (sid,))
                if variant == "legacy":
                    # The exit-only writer also predates history installations.
                    await tx.execute("UPDATE client_submissions SET payload=json_remove(payload,'$.acp_history_installation'),"
                                     "native_inputs=json_remove(native_inputs,'$[0].steer_contract') "
                                     "WHERE session_id=?", (sid,))
        saved = await db.read_session_result(sid, request)
        if variant == "legacy":
            assert saved.reply_text() == "Original saved answer"
            exported = await client.get(f"/api/sessions/{sid}/message-export")
            imported = await client.post("/api/sessions/import", json={
                "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
                "messages": exported.json()["messages"],
            })
            assert imported.status_code == 201, imported.text
            sid = imported.json()["id"]
            assert await db.get_submission_for_request(sid, request) is None
            assert (await db.read_session_result(sid, request)).reply_text() == "Original saved answer"
        else:
            assert saved.outcome.status == "success" and saved.missing == "answer_reference_invalid"
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        page = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["messages"]
        assert any(row["content"] == "Original saved answer" for row in page)
        outcome = next(row["content"] for row in page if row["type"] == "result")
        assert outcome["status"] == "success" and bool(outcome.get("final_answer")) == (variant == "legacy")
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
            if variant == "legacy":
                assert verify_main(source) == CURRENT_VERSION
            else:
                with pytest.raises(RuntimeError):
                    verify_main(source)


async def test_acp_resume_rejects_exit_missing_its_rejected_steer_write(acp_installation):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-rejected")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        steer = await _steer(managers[0], sid, "correction", "Original correction")
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        proof = saved["tool_input"]["acp_resume_exit"]
        assert terminal["content"]["status"] == "success"
        assert proof["steer_writes"] == {steer.request_id: 1} and "steer_tail" not in proof
        evidence, = (await db.get_submission_for_request(sid, steer.request_id))["native_inputs"]
        assert (evidence["state"], evidence["response_error_code"]) == ("rejected", -32601)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        assert (await db.read_session_result(sid, terminal["request_id"])).reply_text()
        fields = saved["tool_input"]
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        copied = await client.post(f"/api/sessions/{sid}/duplicate", json={})
        imported = await client.post("/api/sessions/import", json={
            "agent_id": agent_id, "working_dir": str(work), "backend": BACKEND, "typed_transcript": True,
            "messages": exported.json()["messages"],
        })
        for fork in (copied, imported):
            assert fork.status_code == 201, fork.text
            result = await db.read_session_result(fork.json()["id"], terminal["request_id"])
            assert result.reply_text() == "Original saved answer", result
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
            assert verify_main(source) == CURRENT_VERSION
        async with db.transaction(write=True) as tx:
            linked = await tx.fetch_one("SELECT seq,tool_input FROM messages WHERE session_id=? AND role='user' "
                                        "AND json_extract(tool_input,'$.request_context.request_id')=?",
                                        (sid, steer.request_id))
            assert linked
            await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.native_steer_group.input_group_id',"
                             "'another-opening') WHERE session_id=? AND seq=?", (sid, linked[0]))
        contested = await db.read_session_result(sid, terminal["request_id"])
        assert contested.outcome.status == "success" and contested.missing == "answer_reference_invalid"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as source:
            with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
                verify_main(source)
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", (linked[1], sid, linked[0]))
        for mutation in ("json_remove(?,'$.acp_input_group')", "json_remove(?,'$.acp_resume_exit.steer_writes')",
                         "json_set(?,'$.acp_resume_exit.stop_reason','cancelled')"):
            async with db.transaction(write=True) as tx:
                await tx.execute(f"UPDATE messages SET tool_input={mutation} WHERE session_id=? AND terminal_request_id=?",
                                 (json.dumps(fields), sid, terminal["request_id"]))
            bad = await db.read_session_result(sid, terminal["request_id"])
            assert bad.outcome.status == "success" and bad.missing == "answer_reference_invalid", mutation
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
            page = (await client.get(f"/api/sessions/{sid}?view=browser")).json()
            outcome = next(row["content"] for row in page["messages"] if row["type"] == "result")
            assert outcome["status"] == "success" and not outcome.get("final_answer")
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                             (json.dumps(fields), sid, terminal["request_id"]))
        # An opening-only answer depends on the rejected steer just as a
        # multi-input answer depends on its last effective write.
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','unknown') "
                             "WHERE session_id=? AND client_id='correction'", (sid,))
        contested = await db.read_session_result(sid, terminal["request_id"])
        assert contested.outcome.status == "success" and contested.missing == "answer_reference_invalid"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','rejected') "
                             "WHERE session_id=? AND client_id='correction'", (sid,))
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit.steer_writes') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "retirement_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        with pytest.raises(RuntimeError, match="invalid ACP group answer opening or member"):
            verify_main(backup)


@pytest.mark.parametrize("cut", ["stop-before-response", "disconnect-after-response"])
async def test_acp_interrupted_authorization_survives_gate_seal(
    acp_installation, monkeypatch, cut,
):
    boot, db, work, agent_id = acp_installation
    managers, challenges = [], []
    entered, release = asyncio.Event(), asyncio.Event()
    activate = HarnessRun.activate_mcp_steer

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    stop = cut == "stop-before-response"
    mode = "tail-rejected-stop" if stop else "tail-authorization-disconnect"
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering {mode}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        correction = await _steer(manager, sid, "correction", "Original correction")
        async with asyncio.timeout(5):
            while not challenges:
                await asyncio.sleep(.01)
        chat = manager.get_session(sid)
        run = chat._run.backend
        gate = mcp_input_gate(verify(mint(sid, user_id=chat.user_id, run_lease_id=run.run_lease_id)))
        assert gate is not None
        authorize = gate.authorize

        async def hold_authorization():
            entered.set()
            await release.wait()
            await authorize()

        monkeypatch.setattr(gate, "authorize", hold_authorization)
        async with _ticket_tools(client, chat) as call:
            pending = asyncio.create_task(call("list", octopus_input_token=challenges[0]))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                if stop:
                    assert await manager.interrupt(sid)
                else:
                    (work / "release-steer-response").touch()
                    async with asyncio.timeout(5):
                        while (await db.get_client_submission(sid, "main"))["native_inputs"][0]["stop_reason"] is None:
                            await asyncio.sleep(.01)
                    # The reader sees EOF before it can publish the final parser output.
                    async with run._driver_output_lock:
                        (work / "exit-peer").touch()
                        async with asyncio.timeout(5):
                            while run.connection is not None:
                                await asyncio.sleep(.01)
                        assert gate.sealed
                        release.set()
                        assert (await pending).isError
                assert gate.sealed and not gate.recognizes_challenge(challenges[0])
            finally:
                release.set()
                (work / "exit-peer").touch()
            assert (await pending).isError and not gate.input_seen(correction.request_id)
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == ("interrupted" if stop else "failed")
        steer, = (await db.get_submission_for_request(sid, correction.request_id))["native_inputs"]
        assert (steer["state"], steer["response_error_code"]) == ("unknown", -32601)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            f"fixture steering {mode}", "Original correction",
        ]
    async with boot(previous_writers_retired=True) as (client, _):
        url = f"/api/sessions/{sid}"
        restored = (await client.get(f"{url}/submissions/correction")).json()
        assert restored["request_id"] == correction.request_id
        assert restored["disposition"] == "steered"
        execution = restored["execution"]
        assert execution["execution_owner_request_id"] == terminal["request_id"]
        assert execution["state"] == "unknown" and not execution["recoverable_input"]
        assert execution["native_inputs"] == [steer]
        assert not (await client.get(url)).json()["dispatch_state"]["items"]
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        assert [frame["rpc"] for frame in _wire(work) if frame.get("prompt") == "Original correction"] == [
            steer["rpc_id"],
        ]


@pytest.mark.parametrize("ending", [
    "eof", "retirement_timeout", "collection_eof", "collection_lock", "denied_before_timeout",
    "denied_before_eof", "collection_conflict", "retirement_conflict",
    "collection_registered", "retirement_registered",
])
async def test_acp_stop_retires_pending_steer_response_observation(
    acp_installation, monkeypatch, ending,
):
    boot, db, work, agent_id = acp_installation
    entered, release, received, eof, release_response = (asyncio.Event() for _ in range(5))
    reader_held, reader_cancelled, response_delivering = (asyncio.Event() for _ in range(3))
    managers, challenges, response_tasks = [], [], []
    retirement_failed = asyncio.Event()
    fatal = []
    registered = ending.endswith("_registered")
    conflict = registered or ending.endswith("_conflict")
    if conflict:
        (work / ("conflict-before-opening" if registered else "hold-conflict")).touch()
    settled = ending.startswith("denied_before_") or conflict
    forced_timeout = ending.startswith("retirement_") or ending == "denied_before_timeout"
    collection_timeout = ending.startswith("collection_")
    activate, receive = HarnessRun.activate_mcp_steer, AntigravityDriver.receive_frame
    original_eof = AntigravityDriver.connection_eof
    resolve = AntigravityDriver._resolve_steer_authorization

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)

    def observe(driver, run, frame, **kwargs):
        matched_steer = (driver._connection.generation, frame.get("id")) in driver._steers
        output = receive(driver, run, frame, **kwargs)
        if matched_steer and "error" in frame:
            received.set()
        return output

    async def hold_response(driver, run, correlation, steer, pending):
        response_tasks.append(asyncio.current_task())
        await release_response.wait()
        await resolve(driver, run, correlation, steer, pending)

    async def time_out_retirement():
        async with asyncio.timeout(0):
            await asyncio.Future()

    def observe_fatal(error, *, diagnostic):
        fatal.append((error, diagnostic))
        retirement_failed.set()

    def close(driver, run, *, clean):
        output = original_eof(driver, run, clean=clean)
        eof.set()
        return output

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe)
    monkeypatch.setattr(AntigravityDriver, "connection_eof", close)
    monkeypatch.setattr(AntigravityDriver, "_resolve_steer_authorization", hold_response)
    if forced_timeout:
        monkeypatch.setattr(db.health, "fail", observe_fatal)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-authorization-eof")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "correction", "Only a reservation on the peer")
        async with asyncio.timeout(5):
            while not challenges:
                await asyncio.sleep(.01)
        chat = manager.get_session(sid)
        run = chat._run.backend
        stop_process = run._stop_process
        if forced_timeout:
            monkeypatch.setattr(run, "_stop_process", time_out_retirement)
        if collection_timeout or conflict:
            opening_rpc = (await db.get_client_submission(sid, "main"))["native_inputs"][0]["rpc_id"]
            steer_rpc = (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["rpc_id"]
            handle_line = run._handle_line
            deliver = run.deliver_driver_output

            async def hold_reader_after_opening(line):
                frame = json.loads(line)
                if conflict and frame.get("id") == steer_rpc and "result" in frame:
                    reader_held.set()
                    try:
                        await handle_line(line)
                    finally:
                        reader_cancelled.set()
                    return
                await handle_line(line)
                if not conflict and frame.get("id") == opening_rpc:
                    reader_held.set()
                    try:
                        await asyncio.Future()
                    finally:
                        reader_cancelled.set()

            async def track_response_delivery(produce, **kwargs):
                if asyncio.current_task() in response_tasks:
                    response_delivering.set()
                await deliver(produce, **kwargs)

            monkeypatch.setattr(run, "_handle_line", hold_reader_after_opening)
            monkeypatch.setattr(run, "deliver_driver_output", track_response_delivery)
            monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .1)
        token = mint(sid, user_id=chat.user_id, run_lease_id=run.run_lease_id)
        gate = mcp_input_gate(verify(token))
        assert gate is not None
        authorize = gate.authorize

        async def wait_to_authorize():
            entered.set()
            await release.wait()
            if settled:
                raise PermissionError
            await authorize()

        monkeypatch.setattr(gate, "authorize", wait_to_authorize)
        try:
            async with _ticket_tools(client, chat) as call:
                pending_call = asyncio.create_task(call("list", octopus_input_token=challenges[0]))
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    (work / "release-steer-response").touch()
                    await asyncio.wait_for(received.wait(), 5)
                    if not registered:
                        (work / "release-root-response").touch()
                        async with asyncio.timeout(5):
                            while (opening := (await db.get_client_submission(sid, "main"))["native_inputs"][0])["stop_reason"] is None:
                                await asyncio.sleep(.01)
                        assert (opening["state"], opening["stop_reason"]) == ("unknown", "end_turn")
                    if settled:
                        release.set()
                        assert (await pending_call).isError
                    if registered:
                        release_response.set()
                        await asyncio.wait_for(asyncio.shield(response_tasks[0]), 5)
                        assert not gate.sealed and not gate.recognizes_challenge(challenges[0])
                    if collection_timeout and not conflict:
                        await asyncio.wait_for(reader_held.wait(), 5)
                    if conflict:
                        async with run._driver_output_lock:
                            (work / "release-conflict").touch()
                            await asyncio.wait_for(reader_held.wait(), 5)
                            assert await manager.interrupt(sid)
                            if forced_timeout:
                                with pytest.raises(TimeoutError):
                                    await asyncio.wait_for(run.wait_retirement(), 5)
                            else:
                                await asyncio.wait_for(reader_cancelled.wait(), 5)
                    elif ending == "collection_lock":
                        # Stop wakes the authorization waiter. Keep its delivery
                        # queued on the original lock through the reader cutoff.
                        async with run._driver_output_lock:
                            release_response.set()
                            assert await manager.interrupt(sid)
                            await asyncio.wait_for(response_delivering.wait(), 5)
                            await asyncio.wait_for(reader_cancelled.wait(), 5)
                    else:
                        assert await manager.interrupt(sid)
                    if forced_timeout:
                        if not conflict:
                            with pytest.raises(TimeoutError):
                                await asyncio.wait_for(run.wait_retirement(), 5)
                        assert run.retirement_state == "failed" and not eof.is_set()
                    else:
                        await asyncio.wait_for(run.wait_retirement(), 5)
                        assert run.retirement_state == "proven" and eof.is_set()
                    assert gate.sealed
                    response_task, = response_tasks
                    response_joined = response_task.done() and response_task.cancelled() is not registered
                finally:
                    release.set()
                assert (await pending_call).isError
        finally:
            release_response.set()
            await asyncio.gather(*response_tasks, return_exceptions=True)
            if forced_timeout:
                await stop_process()
                await asyncio.wait_for(retirement_failed.wait(), 5)
        assert response_joined, "retirement did not join the original steer response"
        opening, = (await db.get_client_submission(sid, "main"))["native_inputs"]
        steer, = (await db.get_client_submission(sid, "correction"))["native_inputs"]
        complete = ending == "denied_before_eof"
        assert (steer["state"], steer["response_error_code"]) == ("rejected" if complete else "unknown", -32601)
        assert (opening["state"], opening["stop_reason"]) == ("accepted" if complete else "unknown", None if registered else "end_turn")
        if forced_timeout:
            assert run.collection_error is not None and run.collection_error.error_code == "native_retirement_failed"
            # The Run proved the original TimeoutError above. The Owner's
            # shared retirement task reports only the sanitized failure.
            (error, (key, diagnostic)), = fatal
            assert isinstance(error, RuntimeError) and str(error) == "TimeoutError"
            assert key == "OCTOPUS_AGY_ATTEMPT"
            detail = json.loads(diagnostic)
            assert detail["session_id"] == sid and detail["resource_state"] == "failed"
            return
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()
        assert saved["execution"]["recoverable_input"] is complete
        if not complete:
            assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
        if collection_timeout:
            assert reader_cancelled.is_set()
            assert run.collection_error is not None and run.collection_error.error_code == "native_collection_incomplete"
            return
        assert terminal["content"]["status"] == "interrupted"


async def test_acp_clean_group_resumes_from_its_own_responses_after_backup(
    acp_installation, tmp_path,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering marked resume-group")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        first = await _steer(managers[0], sid, "first", "First correction")
        async with asyncio.timeout(5):
            while not any(frame.get("mcp") == "group input 1" and frame["accepted"] for frame in _wire(work)):
                await asyncio.sleep(.01)
        last = await _steer(managers[0], sid, "last", "Last correction")
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "success" and terminal["content"]["final_answer"] is None
        original = await db.get_client_submission(sid, "main")
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        proof = saved["tool_input"]["acp_resume_exit"]
        assert proof["rpc_id"] == original["native_inputs"][0]["rpc_id"]
        assert (proof["steer_tail"]["input_id"], proof["steer_tail"]["write_order"]) == (last.request_id, 2)
        assert proof["steer_writes"] == {first.request_id: 1, last.request_id: 2}
        assert proof["observations_complete"] and proof["effects_settled"] and proof["host_dispatched"]
        first_rpc = (await db.get_submission_for_request(sid, first.request_id))["native_inputs"][0]["rpc_id"]
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200
        imported = await client.post("/api/sessions/import", json={
            "name": "Copied input group", "working_dir": str(work), "backend": BACKEND,
            "agent_id": agent_id, "typed_transcript": True, "messages": exported.json()["messages"],
        })
        assert imported.status_code == 201, imported.text
        copy_id = imported.json()["id"]
        assert await db.get_submission_for_request(copy_id, original["request_id"]) is None

    earlier_tail = proof["steer_tail"] | {"input_id": first.request_id, "rpc_id": first_rpc, "write_order": 1}
    mutations = [
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].write_order',2) WHERE request_id=?",
         (first.request_id,), "invalid current native input evidence"),
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].write_order',256) WHERE request_id=?",
         (first.request_id,), "invalid current native input evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (first.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (last.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (original["request_id"],), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','rejected',"
         "'$[0].acceptance_source',NULL) WHERE request_id=?",
         (last.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_resume_exit.steer_tail',json(?)) "
         "WHERE session_id=? AND terminal_request_id=?",
         (json.dumps(earlier_tail), sid, original["request_id"]), "invalid ACP resume exit evidence"),
    ]
    deletions = [
        ("DELETE FROM client_submissions WHERE request_id=?", (original["request_id"],), "invalid ACP resume exit evidence"),
        ("DELETE FROM client_submissions WHERE request_id IN (?,?,?)",
         (original["request_id"], first.request_id, last.request_id), "invalid ACP resume exit evidence"),
    ]

    restore_path = tmp_path / "restored-group.sqlite"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(restore_path)) as target:
        source.backup(target)
        assert verify_main(target) == CURRENT_VERSION
        for statement, params, error in [*mutations, *deletions]:
            target.execute(statement, params)
            with pytest.raises(RuntimeError, match=error):
                verify_main(target)
            target.rollback()

    restored = Database(str(restore_path))
    await restored.initialize()
    try:
        assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with boot(database=restored) as (_, address):
            events = await _turn(address, sid, "next", "fixture tools")
            assert events[-1]["content"]["status"] == "success"
            assert [row["description"] for row in await restored.list_bg_tasks_for_session(sid)] == ["current tool"]
        async with restored.transaction(write=False) as tx:
            inputs = await tx.fetch_all("SELECT request_id,native_inputs FROM client_submissions WHERE session_id=?", (sid,))
            fields = (await tx.fetch_one("SELECT tool_input FROM messages WHERE session_id=? AND terminal_request_id=?",
                                         (sid, original["request_id"])))[0]
        for statement, params, _ in mutations:
            async with restored.transaction(write=True) as tx:
                await tx.execute(statement, params)
            assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
            async with restored.transaction(write=True) as tx:
                await tx.execute_many("UPDATE client_submissions SET native_inputs=? WHERE request_id=?",
                                      [(raw, request) for request, raw in inputs])
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                                 (fields, sid, original["request_id"]))
        for statement, params, _ in deletions:
            async with restored.transaction(write=True) as tx:
                await tx.execute(statement, params)
            assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    finally:
        await restored.close()


async def test_acp_last_unwritten_reservation_requeues_then_releases_terminal(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, release, main_responded = asyncio.Event(), asyncio.Event(), asyncio.Event()
    output_held, release_output, rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    record, receive, emit = db.record_native_input, AntigravityDriver.receive_frame, HarnessRun.emit_event
    main_rpc = None

    async def hold_reservation(session, request, evidence, **kwargs):
        await record(session, request, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.state == "unknown":
            reserved.set()
            await release.wait()
        elif evidence.kind == "steer" and evidence.state == "rejected":
            rejected.set()

    def observe_response(driver, run, frame, **kwargs):
        result = receive(driver, run, frame, **kwargs)
        if main_rpc is not None and frame.get("id") == main_rpc:
            main_responded.set()
        return result

    async def hold_output(run, event):
        if event.type == "tool_use" and (event.tool_use_id or "").endswith(":before-terminal"):
            output_held.set()
            await release_output.wait()
        await emit(run, event)

    monkeypatch.setattr(db, "record_native_input", hold_reservation)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_response)
    monkeypatch.setattr(HarnessRun, "emit_event", hold_output)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            main_rpc = (await db.get_client_submission(sid, "main"))["native_inputs"][0]["rpc_id"]
            withheld = await _steer(managers[0], sid, "steer", "Original order")
            try:
                await asyncio.wait_for(reserved.wait(), 3)
                (work / "release-steering").touch()
                await asyncio.wait_for(main_responded.wait(), 3)
                await asyncio.wait_for(output_held.wait(), 3)
                later = await managers[0].start_message(sid, "Later input", client_request_id="later", steerable=True)
                assert later.disposition == "accepted"
                release.set()
                await asyncio.wait_for(rejected.wait(), 3)
                assert withheld.completion is None
            finally:
                release.set()
                release_output.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert any(event["type"] == "tool_use" for event in frames)
        assert frames[-1]["content"]["status"] == "success"
        assert (await _complete(withheld)).outcome.status == "success"
        assert (await _complete(later)).outcome.status == "success"
        proofs = (await db.get_client_submission(sid, "steer"))["native_inputs"]
        assert [(proof["kind"], proof["state"]) for proof in proofs] == [("steer", "rejected"), ("start", "accepted")]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering reservation", "Original order", "Later input",
        ]


async def test_acp_pending_budget_and_required_output_under_subscriber_pressure(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    blocked, release = asyncio.Event(), asyncio.Event()
    provider_ended = asyncio.Event()
    emit_terminal = HarnessRun.emit_terminal

    async def observe_terminal(run, event):
        await emit_terminal(run, event)
        provider_ended.set()

    monkeypatch.setattr(HarnessRun, "emit_terminal", observe_terminal)

    def observe_manager(manager):
        managers.append(manager)
        broadcast = manager._broadcast

        async def slow_subscriber(data, *args, **kwargs):
            if data.get("type") == "user_message" and data.get("content") == "Correction 1":
                blocked.set()
                await release.wait()
            return await broadcast(data, *args, **kwargs)

        monkeypatch.setattr(manager, "_broadcast", slow_subscriber)

    async with boot(observe_manager) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering capacity")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            try:
                receipts = [await _steer(managers[0], sid, "first", "Correction 1")]
                await asyncio.wait_for(blocked.wait(), 3)
                for number in range(2, 9):
                    receipts.append(await _steer(managers[0], sid, f"correction-{number}", f"Correction {number}"))
                assert managers[0].dispatch_snapshot(sid)["input_action"] == "steer_pending_limit"
                overflow = await managers[0].start_message(sid, "Queued overflow", client_request_id="overflow", steerable=True)
                assert overflow.disposition == "accepted"
                async with asyncio.timeout(5):
                    while len([frame for frame in _wire(work) if "prompt" in frame]) < 9:
                        await asyncio.sleep(.01)
                assert overflow.completion is None
                (work / "release-steering").touch()
                await asyncio.wait_for(provider_ended.wait(), 5)
            finally:
                release.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame["type"] == "tool_use" and frame["tool_use_id"].endswith(":after-preview") for frame in frames)
        for receipt in receipts:
            assert (await _complete(receipt)).state == "unavailable"
        assert (await _complete(overflow)).outcome.status == "success"
        messages = await db.load_messages(sid)
        assert [row["content"] for row in messages if row["role"] == "user"] == [
            "fixture steering capacity", *(f"Correction {n}" for n in range(1, 9)), "Queued overflow",
        ]


@pytest.mark.parametrize("timing", ["before pending", "after terminal", "owner failed"])
async def test_acp_explicit_rejection_preserves_receipt_and_restart_recovery(
    acp_installation, monkeypatch, timing,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    provider_ended = asyncio.Event()
    write, emit, record_terminal = HarnessRun.write_steering_input, HarnessRun.emit_terminal, db.record_terminal
    complete = db.complete_client_submission
    writes = 0
    captured_run = None
    head = "a" * 40
    completion_failed = False

    async def capture_anchor(_working_dir, **_scope):
        return head, True, None

    async def observed_write(run, scope, data, **kwargs):
        nonlocal writes, captured_run, head
        await write(run, scope, data, **kwargs)
        writes += 1
        if writes == 2:
            captured_run = run
            head = "d" * 40
            if timing == "before pending":
                await asyncio.wait_for(provider_ended.wait(), 3)
                await _commit_acp_proof(db, run, sid, "second", "rejected")

    async def observed_terminal(run, event):
        await emit(run, event)
        provider_ended.set()

    async def record_with_late_proof(**message):
        restored = await record_terminal(**message)
        if timing != "before pending":
            assert captured_run is not None
            await _commit_acp_proof(db, captured_run, sid, "second", "rejected")
        return restored

    async def complete_with_owner_failure(session, request, **kwargs):
        nonlocal completion_failed
        state = await complete(session, request, **kwargs)
        if timing == "owner failed" and state == "withdrawn" and not completion_failed:
            completion_failed = True
            raise RuntimeError("Fixture Owner stops after the original steer completion commits")
        return state

    monkeypatch.setattr(HarnessRun, "write_steering_input", observed_write)
    monkeypatch.setattr(HarnessRun, "emit_terminal", observed_terminal)
    monkeypatch.setattr(db, "record_terminal", record_with_late_proof)
    monkeypatch.setattr(db, "complete_client_submission", complete_with_owner_failure)
    monkeypatch.setattr(fork_helpers, "capture_git_anchor", capture_anchor)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            head = "b" * 40
            first = await _steer(managers[0], sid, "first", "Same correction")
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "Same correction")
            head = "c" * 40
            second = await _steer(managers[0], sid, "second", "Same correction")
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert events[-1]["content"]["status"] == "success"
        assert (await _complete(first)).state == "unavailable"
        completion = await _complete(second)
        assert completion.state == "withdrawn" and completion.outcome is None
        assert managers[0].session_owner_failed(sid) is (timing == "owner failed")
        first_row, second_row = [await db.get_client_submission(sid, key) for key in ("first", "second")]
        assert first_row["execution_owner"] == second_row["execution_owner"] == completion.request_id
        assert first_row["native_inputs"][0]["state"] == "unknown"
        assert second_row["execution_state"] == "withdrawn" and second_row["delivery_state"] == "none"
        assert second_row["native_inputs"][0]["state"] == "rejected"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering", "Same correction", "Same correction",
        ]
        assert [row["git_head"] for row in await db.load_messages(sid) if row["content"] == "Same correction"] == [
            "b" * 40, "c" * 40,
        ]
    async with boot() as (client, _):
        inputs = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        recovered = next(item["execution"] for item in inputs if item["client_request_id"] == "second")
        assert recovered["state"] == "withdrawn" and recovered["recoverable_input"]


async def test_acp_stop_keeps_independent_late_proofs_and_interrupted_outcome(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    emit = HarnessRun.emit_terminal

    async def observed_terminal(run, event):
        assert run.native_end_reason == "user_stop"
        await _commit_acp_proof(db, run, sid, "first", "rejected")
        await _commit_acp_proof(db, run, sid, "second", "accepted")
        await emit(run, event)

    monkeypatch.setattr(HarnessRun, "emit_terminal", observed_terminal)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering marked stop")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            receipts = []
            for key in ("first", "second", "third"):
                receipts.append(await _steer(managers[0], sid, key, key))
                await _events(socket, lambda event, key=key: event["type"] == "user_message" and event.get("content") == key)
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        rejected, accepted, unknown = [await _complete(receipt) for receipt in receipts]
        assert (rejected.state, accepted.state, unknown.state) == ("withdrawn", "completed", "unavailable")
        assert accepted.outcome.status == "interrupted" and rejected.outcome is unknown.outcome is None
        assert [(await db.get_client_submission(sid, key))["native_inputs"][0]["state"]
                for key in ("main", "first", "second", "third")] == ["accepted", "rejected", "accepted", "unknown"]
        assert [frame["method"] for frame in _wire(work) if frame.get("method") == "session/cancel"] == ["session/cancel"]
        assert sum(row["type"] == "result" for row in await db.load_messages(sid)) == 1


@pytest.mark.parametrize("action", ["cancel input", "stop turn"])
async def test_acp_steer_claim_before_native_reservation_survives_cancellation(
    acp_installation, monkeypatch, action,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    claimed, release = asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor

    async def hold_claim(*args, **kwargs):
        claimed.set()
        await release.wait()
        return await capture(*args, **kwargs)

    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            start = await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_claim)
            correction = await _steer(managers[0], sid, "correction", "Unwritten correction")
            try:
                await asyncio.wait_for(claimed.wait(), 3)
                assert (await db.get_client_submission(sid, "correction"))["execution_state"] == "running"
                if action == "cancel input":
                    assert await managers[0].cancel_request(sid, correction.request_id)
                    assert (await _complete(correction)).state == "withdrawn"
                    (work / "release-steering").touch()
                else:
                    await _stop(socket, sid, start)
                    await _events(socket, lambda event: event["type"] == "dispatch_state" and event["dispatch_state"]["paused"])
            finally:
                release.set()
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        row = await db.get_client_submission(sid, "correction")
        assert row["native_inputs"] == [] and row["delivery_state"] == "none"
        assert row["execution_state"] == ("withdrawn" if action == "cancel input" else "pending")
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]


async def test_acp_stop_commits_observed_opening_proof_with_missing_steer_reply(
    acp_installation,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering marked stop-missing")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            correction = await _steer(managers[0], sid, "correction", "Leave this ACK unanswered")
            await _events(socket, lambda event: event["type"] == "tool_use"
                          and event["tool_use_id"].endswith(":after-main-response"))
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert (await _complete(correction)).state == "unavailable"
        main = await db.get_client_submission(sid, "main")
        steer = await db.get_client_submission(sid, "correction")
        assert (main["execution_state"], main["native_inputs"][0]["state"]) == ("done", "accepted")
        assert (steer["execution_state"], steer["native_inputs"][0]["state"]) == ("unknown", "unknown")
        assert steer["payload"]["acp_history_installation"]["state"] == "unknown"
        assert not any("load_mcp_servers" in frame for frame in _wire(work))


@pytest.mark.parametrize(("leave_other", "stop_first"), [(False, False), (True, False), (False, True)])
async def test_acp_failed_owner_with_unwritten_preparation_claim_releases_saved_input(
    acp_installation, monkeypatch, leave_other, stop_first,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    claimed, release = asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor

    async def hold_claim(*args, **kwargs):
        claimed.set()
        await release.wait()
        return await capture(*args, **kwargs)

    async with boot(managers.append) as (client, address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_claim)
            correction = await _steer(manager, sid, "correction", "Recover the unwritten correction")
            try:
                await asyncio.wait_for(claimed.wait(), 3)
                before = await db.get_client_submission(sid, "correction")
                assert before["execution_state"] == "running" and before["native_inputs"] == []
                other = await manager.start_message(sid, "Keep other pending work") if leave_other else None
                if stop_first:
                    await _stop(socket, sid, prefix)
                    await _events(socket, lambda event: event["type"] == "dispatch_state"
                                  and event["dispatch_state"]["paused"])
                owner = manager._session_owners[id(manager.get_session(sid))]
                owner.task.cancel()
                await asyncio.gather(owner.task, return_exceptions=True)
                assert correction.completion is None
            finally:
                release.set()
            completion = await _complete(correction)
            await manager.close_session_owners()
            assert [item["request_id"] for item in manager.dispatch_snapshot(sid)["items"]] == (
                [other.request_id] if other is not None else []
            )
            assert any("retained input" in blocker for blocker in manager.drain_blockers()) is leave_other
        assert completion.state == "withdrawn" and completion.outcome is None
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        row = next(item for item in saved if item["client_request_id"] == "correction")
        assert row["execution"]["state"] == "withdrawn" and row["execution"]["recoverable_input"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering stop"]
    async with boot() as (client, _):
        saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()["execution"]
        assert saved["state"] == "withdrawn" and saved["recoverable_input"]


async def test_acp_failed_owner_waits_for_steer_writer_to_prove_it_never_sent(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def hold_process_record(*args):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    async with boot(managers.append) as (client, address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(db, "note_submission_process", hold_process_record)
            correction = await _steer(manager, sid, "correction", "Never reaches the native pipe")
            try:
                await asyncio.wait_for(entered.wait(), 3)
                manager._session_owners[id(manager.get_session(sid))].task.cancel()
                await asyncio.wait_for(cancelled.wait(), 3)
                assert correction.completion is None
            finally:
                release.set()
            completion = await _complete(correction)
        assert completion.state == "withdrawn" and completion.request_id == correction.request_id
        row = await db.get_client_submission(sid, "correction")
        assert (row["execution_state"], row["delivery_state"], row["native_inputs"]) == ("withdrawn", "none", [])
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering stop"]


@pytest.mark.parametrize("phase", ["execute", "commit"])
async def test_acp_failed_owner_cancels_steer_during_write_transaction(
    acp_installation, monkeypatch, phase,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    entered, release = asyncio.Event(), asyncio.Event()
    check = owner_runtime.require_application_writable
    operation = getattr(db.conn, phase)
    guard = None

    async def observe_guard(tx, session_id):
        nonlocal guard
        guard = tx
        await check(tx, session_id)

    async def hold_acknowledgment(*args, **kwargs):
        # Hold the actual driver's reply before stdin (authority query)
        # or after stdin (commit), while the transaction shields the wait.
        result = await operation(*args, **kwargs)
        if guard is not None and not entered.is_set():
            entered.set()
            await release.wait()
        return result

    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering stop")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        session = managers[0].get_session(sid)
        owner = managers[0]._session_owners[id(session)]
        run = session._run.backend
        group = run.process_group_id
        assert group is not None and group_exists(group)
        monkeypatch.setattr(owner_runtime, "require_application_writable", observe_guard)
        monkeypatch.setattr(db.conn, phase, hold_acknowledgment)
        correction = await _steer(managers[0], sid, "correction", "Check the write boundary")
        try:
            await asyncio.wait_for(entered.wait(), 3)
            owner.task.cancel()
            async with asyncio.timeout(3):
                while guard.cancelled is None:
                    await asyncio.sleep(.01)
            assert correction.completion is None
        finally:
            release.set()
        completion = await _complete(correction)
        row = await db.get_client_submission(sid, "correction")
        assert completion.input_request_id == row["request_id"] == correction.request_id
        assert run.retirement_state == "proven" and not group_exists(group)
        prompts = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        proof, = row["native_inputs"]
        assert proof["kind"] == "steer" and proof["rpc_id"] and proof["write_order"] == 1
        if phase == "execute":
            assert prompts == ["fixture steering stop"]
            assert (completion.state, row["execution_state"], row["delivery_state"]) == ("withdrawn", "withdrawn", "none")
            assert proof["state"] == "rejected"
        else:
            assert prompts == ["fixture steering stop", "Check the write boundary"]
            assert (completion.state, row["execution_state"], row["delivery_state"]) == ("unavailable", "unknown", "unknown")
            assert proof["state"] == "unknown"


async def test_acp_stop_keeps_nonoverlapping_main_proof_when_rejection_commit_is_held(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, release_reservation = asyncio.Event(), asyncio.Event()
    rejected, release_rejection = asyncio.Event(), asyncio.Event()
    root_replied, closed = asyncio.Event(), asyncio.Event()
    record = db.record_native_input
    receive, eof = AntigravityDriver.receive_frame, AntigravityDriver.connection_eof
    root_rpc = None

    async def hold_proofs(session, request, evidence, **kwargs):
        await record(session, request, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.state == "unknown":
            reserved.set()
            await release_reservation.wait()
        elif evidence.kind == "steer" and evidence.state == "rejected":
            rejected.set()
            await release_rejection.wait()

    def observe_reply(driver, run, frame, **kwargs):
        output = receive(driver, run, frame, **kwargs)
        if root_rpc is not None and frame.get("id") == root_rpc:
            root_replied.set()
        return output

    def observe_eof(driver, run, *, clean):
        output = eof(driver, run, clean=clean)
        closed.set()
        return output

    monkeypatch.setattr(db, "record_native_input", hold_proofs)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_reply)
    monkeypatch.setattr(AntigravityDriver, "connection_eof", observe_eof)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            root_rpc = (await db.get_client_submission(sid, "main"))["native_inputs"][0]["rpc_id"]
            await _steer(managers[0], sid, "correction", "Unwritten reservation")
            try:
                await asyncio.wait_for(reserved.wait(), 3)
                (work / "release-steering").touch()
                await asyncio.wait_for(root_replied.wait(), 3)
                release_reservation.set()
                await asyncio.wait_for(rejected.wait(), 3)
                await _stop(socket, sid, prefix)
                await asyncio.wait_for(closed.wait(), 3)
            finally:
                release_reservation.set()
                release_rejection.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        main = await db.get_client_submission(sid, "main")
        assert (main["execution_state"], main["native_inputs"][0]["state"]) == ("done", "accepted")
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]


async def test_acp_failed_owner_closes_pending_notices_after_retiring(
    acp_installation, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reentrant_close = asyncio.get_running_loop().create_future()

    def fail_recording(manager):
        managers.append(manager)
        persist = manager._persist_message

        async def fail_after_wire(session, message, **kwargs):
            if message.content == "Unrecordable after write":
                raise RuntimeError("Fixture Owner failed before recording its second correction")
            return await persist(session, message, **kwargs)

        async def close_from_final_notice(event):
            if reentrant_close.done() or event["type"] != "dispatch_state" or not event["dispatch_state"]["paused"]:
                return
            try:
                async with asyncio.timeout(.5):
                    await manager.close_session_owners()
            except (RuntimeError, TimeoutError) as error:
                reentrant_close.set_result(error)

        monkeypatch.setattr(manager, "_persist_message", fail_after_wire)
        manager.on_broadcast("reenter-failed-owner-closure", close_from_final_notice)

    async with boot(fail_recording) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            first = await _steer(managers[0], sid, "first", "First correction")
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "First correction")
            before = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert before[0]["execution"]["state"] == "running"
            revision = managers[0].dispatch_snapshot(sid)["revision"]
            second = await _steer(managers[0], sid, "second", "Unrecordable after write")
            for receipt in (first, second):
                assert (await _complete(receipt)).state == "unavailable"
            await _events(socket, lambda event: event["type"] == "dispatch_state"
                          and event["dispatch_state"]["paused"] and event["dispatch_state"]["revision"] > revision)
        assert managers[0].session_owner_failed(sid)
        error = await asyncio.wait_for(reentrant_close, 3)
        assert isinstance(error, RuntimeError) and "outside its subscribers" in str(error)
        notices = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        assert {row["client_request_id"]: row["execution"]["state"] for row in notices} == {
            "first": "unknown", "second": "unknown",
        }
        assert not [row for row in await db.load_messages(sid) if row["type"] == "result"]


@pytest.mark.parametrize("phase", ["before", "commit"])
async def test_stop_during_acp_reservation_leaves_prompt_unsent(acp_installation, monkeypatch, phase):
    boot, db, work, agent_id = acp_installation
    record, commit = db.record_native_input, db.conn.commit
    entered, release = asyncio.Event(), asyncio.Event()
    writer = None
    managers = []

    async def watch_reservation(session, request, evidence, **kwargs):
        nonlocal writer
        if writer is None and evidence.state == "unknown":
            writer = asyncio.current_task()
            if phase == "before":
                entered.set()
                await release.wait()
        await record(session, request, evidence, **kwargs)

    async def gated_commit():
        target = phase == "commit" and writer is not None and db._write_owner is writer and not entered.is_set()
        await commit()
        if target:
            entered.set()
            await release.wait()

    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        monkeypatch.setattr(db, "record_native_input", watch_reservation)
        monkeypatch.setattr(db.conn, "commit", gated_commit)
        async with connect(address) as socket:
            await _send(socket, sid, "stop-before-write", "Must stay unsent")
            stop = None
            try:
                await asyncio.wait_for(entered.wait(), 3)
                # Exercise the Owner's Stop after ingress authorization. WS
                # token revalidation itself waits for the database writer.
                stop = asyncio.create_task(managers[0].interrupt(sid))
                assert writer is not None
                async with asyncio.timeout(3):
                    while not writer.cancelling():
                        await asyncio.sleep(.01)
            finally:
                release.set()
                if stop is not None:
                    assert await stop
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello"]
        proof, = (await db.get_client_submission(sid, "stop-before-write"))["native_inputs"]
        assert proof["state"] == ("rejected" if phase == "commit" else "not_sent")
        assert proof["acceptance_source"] is None
        frames = await _turn(address, sid, "after-stop", "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False, True]


async def test_uncertain_native_history_preserves_tool_gate_after_repeated_restart(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "conflict", "fixture executor RPC error")
        assert frames[-1]["content"]["status"] == "failed", frames
        proof, = (await db.get_client_submission(sid, "conflict"))["native_inputs"]
        assert proof["state"] == "unknown" and proof["acceptance_source"] is None and proof["rpc_id"]
    async with boot() as (_, address):
        assert (await _turn(address, sid, "retry-text", "Only text"))[-1]["content"]["status"] == "success"
    async with boot() as (_, address):
        frames = await _turn(address, sid, "replay", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success", frames
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False]
        assert not await db.list_bg_tasks_for_session(sid)
        results = [frame for frame in frames if frame["type"] == "tool_result"]
        assert len(results) == 2 and all(frame["runtime_metadata"]["receipt"] is None for frame in results)


async def test_acp_rejects_colliding_mounted_tools_before_writing_prompt(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    list_tools = mcp_http.mounted_tool_names

    async def inventory(url):
        if url.endswith("/mcp/ask/mcp"):
            return ("agent_shared",)
        if url.endswith("/mcp/ask_agent/mcp"):
            return ("shared",)
        return await list_tools(url)

    monkeypatch.setattr(mcp_http, "mounted_tool_names", inventory)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "collision", "Cannot execute with ambiguous tools")
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        assert "Ambiguous Antigravity MCP tool name: mcp_ask_agent_shared" in frames[-1]["content"]["message"]
        proof, = (await db.get_client_submission(sid, "collision"))["native_inputs"]
        assert proof["state"] == "not_sent" and proof["rpc_id"] is None
    assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))


async def test_stop_between_authenticated_http_mcp_request_and_dispatch_prevents_effect(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = db.require_run_authority
    entered, release = asyncio.Event(), asyncio.Event()
    tool_scope = None

    async def authorize(*args):
        nonlocal tool_scope
        await original(*args)
        if (scope := current_scope()) is not None and scope.run_lease_id is not None:
            tool_scope = scope
            entered.set()
            await release.wait()

    monkeypatch.setattr(db, "require_run_authority", authorize)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "mcp-stop", "fixture tools")
            try:
                frames = await _events(socket, lambda event: event["type"] == "attempt_started")
                await asyncio.wait_for(entered.wait(), 5)
                assert tool_scope is not None and scope_is_live(tool_scope)
                await _stop(socket, sid, frames)
                async with asyncio.timeout(5):
                    while scope_is_live(tool_scope):
                        await asyncio.sleep(0)
            finally:
                release.set()
            suffix = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert suffix[-1]["content"]["status"] == "interrupted"
        assert not await db.list_bg_tasks_for_session(sid)
        assert all(not (event.get("runtime_metadata") or {}).get("receipt") for event in suffix)


async def test_acp_eof_closes_mcp_admission_before_awaiting_trailing_output(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    authorize, deliver = db.require_run_authority, HarnessRun._deliver_output
    authorization_entered, release_tool = asyncio.Event(), asyncio.Event()
    trailing_output, release_tail = asyncio.Event(), asyncio.Event()
    tool_scope = None

    async def hold_tool(*args):
        nonlocal tool_scope
        await authorize(*args)
        if (scope := current_scope()) is not None and scope.run_lease_id is not None:
            tool_scope = scope
            authorization_entered.set()
            await release_tool.wait()

    async def hold_tail(run, output, context):
        if any(event.type == "text" and event.content == "Text held through EOF" for event in output.events):
            assert context is not None
            trailing_output.set()
            await release_tail.wait()
        await deliver(run, output, context)

    monkeypatch.setattr(db, "require_run_authority", hold_tool)
    monkeypatch.setattr(HarnessRun, "_deliver_output", hold_tail)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        turn = asyncio.create_task(_turn(address, sid, "mcp-eof", "fixture tool at EOF"))
        try:
            await asyncio.wait_for(authorization_entered.wait(), 5)
            assert tool_scope is not None and scope_is_live(tool_scope)
            (work / "close-mcp-stdout").touch()
            await asyncio.wait_for(trailing_output.wait(), 5)
            release_tool.set()
            async with asyncio.timeout(5):
                while (call := next((entry for entry in _wire(work) if entry.get("mcp") == "tool at EOF"), None)) is None:
                    await asyncio.sleep(.01)
            assert not call["accepted"]
            assert not scope_is_live(tool_scope)
            assert await db.list_bg_tasks_for_session(sid) == []
        finally:
            release_tool.set()
            release_tail.set()
            await turn
        frames = turn.result()
        assert frames[-1]["content"]["status"] == "failed"
        assert any(event["type"] == "assistant_text" and event["content"] == "Text held through EOF" for event in frames)


@pytest.mark.parametrize(("operation", "reservation_committed"), [
    ("cancel", False), ("cancel", True), ("archive", False), ("delete", False),
])
async def test_schedule_stop_respects_the_acp_send_reservation(
    acp_installation, monkeypatch, operation, reservation_committed,
):
    from functools import partial

    from fastapi import FastAPI

    from server import monitor
    from server.routers import schedules as schedule_routes
    from server.scheduler import ScheduleRunner
    from tests.schedule_support import dispatch_schedule, save_schedule

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, proceed, stopping, allow_exit = (asyncio.Event() for _ in range(4))
    withdrawing, allow_withdrawal, busy = (asyncio.Event() for _ in range(3))
    process = None
    record, stop_process = db.record_native_input, HarnessRun._stop_process
    withdraw = db.withdraw_unsent_schedule_input

    async def hold_at_reservation(session_id, request_id, evidence, **options):
        nonlocal process
        if evidence.kind == "start" and evidence.state == "unknown":
            process = options["process_group"]
            if reservation_committed:
                await record(session_id, request_id, evidence, **options)
            reserved.set()
            await proceed.wait()
            if reservation_committed:
                return
        return await record(session_id, request_id, evidence, **options)

    async def hold_original_exit(run):
        if process is not None and run.process_group_id == process:
            stopping.set()
            await allow_exit.wait()
        await stop_process(run)

    async def hold_first_withdrawal(*args, **kwargs):
        if withdrawing.is_set():
            return await withdraw(*args, **kwargs)
        withdrawing.set()
        await allow_withdrawal.wait()
        try:
            return await withdraw(*args, **kwargs)
        except DatabaseBusy:
            busy.set()
            raise

    monkeypatch.setattr(db, "record_native_input", hold_at_reservation)
    monkeypatch.setattr(HarnessRun, "_stop_process", hold_original_exit)
    if operation != "cancel":
        monkeypatch.setattr(db, "withdraw_unsent_schedule_input", hold_first_withdrawal)
    async with boot(managers.append) as (client, _address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        runner = ScheduleRunner(manager, db)
        schedule_id = "acp-cancel-before-prompt"
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent_id, name="Scheduled work", prompt="Run schedule",
                            interval_seconds=3600, origin_session_id=sid, created_at="2026-01-01T00:00:00+00:00")
        api = FastAPI()
        api.include_router(schedule_routes.router)
        api.dependency_overrides[get_session_manager] = lambda: manager
        monkeypatch.setattr(schedule_routes, "_db", db)
        monkeypatch.setattr(schedule_routes, "_runner", runner)
        firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        click = None
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://schedule",
                                         headers=client.headers) as schedules:
                await asyncio.wait_for(reserved.wait(), 5)
                assert process is not None and group_exists(process)
                active, = (await schedules.get("/api/schedules")).json()
                if operation == "cancel":
                    click = asyncio.create_task(schedules.post(f"/api/schedules/{schedule_id}/active-fire/cancel", json={
                        "fire_id": active["active_fire_id"], "request_id": active["active_request_id"],
                    }))
                else:
                    if operation == "archive":
                        click = asyncio.create_task(client.post(f"/api/sessions/{sid}/archive?replace=false"))
                    else:
                        click = asyncio.create_task(client.delete(f"/api/sessions/{sid}"))
                    await asyncio.wait_for(withdrawing.wait(), 3)
                    async with db.transaction(write=True):
                        with monkeypatch.context() as contention:
                            contention.setattr(db, "transaction", partial(db.transaction, lock_timeout=0.05))
                            allow_withdrawal.set()
                            await asyncio.wait_for(busy.wait(), 3)
                await asyncio.wait_for(stopping.wait(), 5)
                if operation != "cancel":
                    await asyncio.wait_for(asyncio.shield(firing), 3)
                    owner = manager._session_owners[id(manager.sessions[sid])]
                    assert not owner.failed and not click.done()
                    original = await db.get_submission_for_request(sid, active["active_request_id"])
                    reason = "archived" if operation == "archive" else "deleted"
                    assert (original["execution_state"], original["reason_code"]) == ("withdrawn", reason)
                    allow_exit.set()
                elif reservation_committed:
                    pending, = (await schedules.get("/api/schedules")).json()
                    assert pending["active_fire_id"] == active["active_fire_id"]
                    assert not click.done()
                    allow_exit.set()
                response = await asyncio.wait_for(asyncio.shield(click), 3)
                assert response.status_code == 204, response.text
                await asyncio.wait_for(asyncio.shield(firing), 3)
                snapshot, = (await schedules.get("/api/schedules")).json()
                assert snapshot["active_fire_id"] is None
                assert snapshot["last_completed_fire_id"] == active["active_fire_id"]
                if operation == "cancel":
                    assert snapshot["last_run_outcome"] == snapshot["last_run_reason"] == "cancelled_before_start"
                else:
                    assert snapshot["last_run_outcome"] == "withdrawn" and snapshot["last_run_reason"] == reason
                    assert snapshot["last_completed_at"] == original["withdrawn_at"]
                    assert snapshot["last_run_session_available"] is (operation == "archive")
                assert snapshot["last_completed_at"] is not None and snapshot["last_run_session_id"] == sid
                if operation == "cancel" and not reservation_committed:
                    assert group_exists(process)
                assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))
        finally:
            allow_withdrawal.set()
            allow_exit.set()
            proceed.set()
            if click is not None:
                await asyncio.wait_for(asyncio.gather(click, return_exceptions=True), 5)
            await asyncio.wait_for(firing, 5)
            await manager.await_session_execution(sid, timeout=5)
            await runner.shutdown()
        assert not group_exists(process)
        assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))
        if not reservation_committed:
            sample, = _attempt_metrics(metrics, sid)
            assert sample.detail["resource_state"] == "proven"
            assert sample.detail["terminal_recording"] == "none"
            outcome, = [row for row in metrics if isinstance(row, monitor.RequestOutcome) and row.session_id == sid]
            assert (outcome.request_id, outcome.outcome) == (active["active_request_id"], "not_executed")


async def test_acp_silence_expires_using_the_limit_captured_before_child_progress(acp_installation, monkeypatch):
    from server import monitor

    observations = []
    monkeypatch.setattr(monitor, "record", observations.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 1)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 1)
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "child-deadline", "fixture child activity deadline after root")
        try:
            await _events(socket, lambda event: event.get("task_id") == "deadline-child")
            monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
            await asyncio.sleep(.55)
            (work / "release-child-progress").touch()
            await _events(socket, lambda event: event.get("tool") == "investigate")
            await asyncio.sleep(.55)
            detail = (await client.get(f"/api/sessions/{sid}")).json()
            assert detail["status"] == "running"
            async with asyncio.timeout(2.5):
                frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "failed"
            assert frames[-1]["content"]["code"] == "turn_timeout"
            assert not any(frames[-1]["content"]["recovery"].values())
            assert "1s" in frames[-1]["content"]["message"]
            await managers[0].await_session_execution(sid)
            metric, = _attempt_metrics(observations, sid)
            assert metric.ok is False and metric.error_code == "turn_timeout"
            assert metric.detail["idle_policy_source"] == "global"
            assert metric.detail["idle_limit_ms"] == 1000
            assert metric.detail["end_reason"] == "idle"
            assert metric.detail["last_activity_scope"] == "child"
            assert metric.detail["acp_session_observed"] and metric.detail["acp_child_observation_enabled"]
        finally:
            (work / "finish-activity-fixture").touch()


@pytest.mark.parametrize("policy", ["ordinary", "recoverable", "expire"])
async def test_acp_idle_retry_freezes_the_previous_attempt(acp_installation, acp_deadline_clock, monkeypatch, policy):
    # Exercise the shared retry path with a recoverable pre-write stall.
    # The ordinary AGY profile does not retry submitted prompts.
    harness = get_harness(BACKEND)
    if policy != "ordinary":
        monkeypatch.setattr(harness, "profile", replace(harness.profile, retry_unwritten_transient_only=False))
    monkeypatch.setattr(settings, "turn_idle_max_retries", 1)
    expire_during_retry = policy == "expire"
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", 30)
    boot, _, work, agent_id = acp_installation
    managers = []
    stalled = asyncio.Event()
    write = HarnessRun.write_business_input
    original = None

    async def stall_first(run, *args, **kwargs):
        nonlocal original
        if original is None:
            original = run
            stalled.set()
            await asyncio.Future()
        return await write(run, *args, **kwargs)

    monkeypatch.setattr(HarnessRun, "write_business_input", stall_first)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        manager = managers[0]
        retry = manager._surface_idle_retry

        async def record_retry(*args, **kwargs):
            frame = await retry(*args, **kwargs)
            if expire_during_retry:
                acp_deadline_clock.offset = 31
            return frame

        monkeypatch.setattr(manager, "_surface_idle_retry", record_retry)
        await _send(socket, sid, "retry", "Try again")
        await asyncio.wait_for(stalled.wait(), 3)
        monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 301)
        acp_deadline_clock.offset = 11
        manager._session_owners[id(manager.get_session(sid))].wake()
        frames = await _events(socket, lambda f: f["type"] == "result" and f.get("terminal"))
        starts = [f for f in frames if f["type"] == "attempt_started"]
        if policy == "ordinary":
            outcome = frames[-1]["content"]
            assert len(starts) == 1 and outcome["code"] == "turn_timeout"
            assert not original.input_may_have_run and not any(outcome["recovery"].values())
            return
        recovery, = [f["content"] for f in frames if f.get("code") == "turn_timeout_retry"]
        previous = recovery["activity"]
        assert previous["idle_limit_seconds"] == 10 and previous["attempt_id"] == starts[0]["attempt_id"]
        assert previous.get("last_activity_at") is None and recovery["phase"] == "retrying"
        outcome = frames[-1]["content"]
        if expire_during_retry:
            assert len(starts) == 1 and outcome["watchdog"]["reason"] == "overall"
            assert outcome["activity"] == {**previous, "last_activity_at": None, "last_activity_scope": None}
        else:
            assert len(starts) == 2 and outcome["status"] == "success"
            assert outcome["activity"]["attempt_id"] == starts[1]["attempt_id"] != previous["attempt_id"]
            assert outcome["activity"]["idle_limit_seconds"] == 301 and outcome["activity"]["last_activity_at"]
        original._activity()
        for suffix in ("?view=browser", "/messages?view=browser&before_seq=10000"):
            rows = (await client.get(f"/api/sessions/{sid}{suffix}")).json()["messages"]
            assert [r["content"]["activity"] for r in rows if r["type"] == "result"] == [outcome["activity"]]
            assert any(r["type"] == "recovery" and r["content"] == recovery for r in rows)


async def test_acp_start_and_stop_survive_a_large_pending_queue(acp_installation, monkeypatch):
    from server.browser_messages import EVENT_BYTES, encode_browser_event

    boot, _, work, agent_id = acp_installation
    preparing, release = asyncio.Event(), asyncio.Event()
    prepare = OwnerRuntime._prepare_input

    async def hold_preparation(*args):
        preparing.set()
        await release.wait()
        return await prepare(*args)

    monkeypatch.setattr(OwnerRuntime, "_prepare_input", hold_preparation)
    managers = []
    async with boot(managers.append) as (client, address), connect(address, max_queue=None) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "large-queue", "fixture root progress")
        try:
            await asyncio.wait_for(preparing.wait(), 3)
            for index in range(64):
                await managers[0].start_message(sid, "🟢" * 975, client_request_id=f"pending-{index}")
        finally:
            release.set()
        prefix = await _events(socket, lambda f: f["type"] == "attempt_started")
        start = prefix[-1]
        assert len(encode_browser_event(start).encode()) < 1024
        pending = next(frame for frame in reversed(prefix) if len(frame.get("dispatch_state", {}).get("items", [])) == 64)
        assert len(encode_browser_event(pending).encode()) > EVENT_BYTES * .95
        await _stop(socket, sid, prefix)
        frames = await _events(socket, lambda f: f["type"] == "result" and f.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert frames[-1]["attempt_id"] == start["attempt_id"]


async def test_acp_progress_reaches_open_browser_without_watchdog(acp_installation, monkeypatch):
    monkeypatch.setattr(settings, "turn_idle_timeout_by_backend", {BACKEND: 0})
    boot, _, work, agent_id = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "browser-progress", "fixture root progress")
        prefix = await _events(socket, lambda f: f["type"] == "dispatch_state"
                               and f["dispatch_state"].get("activity", {}).get("last_activity_at"))
        first = prefix[-1]["dispatch_state"]
        assert first["activity"]["idle_limit_seconds"] == 0
        (work / "next-activity").touch()
        later = (await _events(socket, lambda f: f["type"] == "dispatch_state" and
                 f["dispatch_state"].get("activity", {}).get("last_activity_at") not in
                 (None, first["activity"]["last_activity_at"])))[-1]["dispatch_state"]
        assert later["revision"] > first["revision"]
        assert later["activity"] == (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]["activity"]
        start = next(f for f in prefix if f["type"] == "attempt_started")
        assert "dispatch_state" not in start
        assert start["dispatch_order"]["revision"] <= first["revision"]
        await _stop(socket, sid, prefix)
        final = (await _events(socket, lambda f: f.get("terminal")))[-1]["content"]
        assert final["status"] == "interrupted" and final["activity"] == later["activity"]


@pytest.mark.parametrize("resume_progress", [True, False])
async def test_acp_root_idle_observation_survives_reconnect_and_timeout(
    acp_installation, acp_deadline_clock, monkeypatch, resume_progress,
):
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 300)
    monkeypatch.setattr(settings, "turn_idle_timeout_by_backend", {BACKEND: 1800})
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    boot, _, work, agent_id = acp_installation
    managers = []
    noise = asyncio.Event()
    receive = AntigravityDriver._receive_update

    def observed(driver, io, params, **kwargs):
        output = receive(driver, io, params, **kwargs)
        if params["update"].get("used") == 41:
            noise.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "_receive_update", observed)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        if not resume_progress:
            await _send(socket, sid, "before-idle", "Hello")
            opening = await _events(socket, lambda f: f["type"] == "result" and f.get("terminal"))
            assert opening[-1]["content"]["status"] == "success"
            (work / "idle-history").touch()
        await _send(socket, sid, "idle-root", "fixture root idle")
        prefix = await _events(socket, lambda f: f["type"] == "tool_result")
        start = next(f for f in prefix if f["type"] == "attempt_started")
        owner = managers[0]._session_owners[id(managers[0].get_session(sid))]
        monkeypatch.setattr(settings, "turn_idle_timeout_by_backend", {})
        acp_deadline_clock.offset = 301
        owner.wake()
        warned = (await _events(socket, lambda f: (f.get("dispatch_state") or {}).get("idle_warning")))[-1]["dispatch_state"]
        first = warned["activity"]
        assert start["dispatch_order"]["generation"] == warned["generation"]
        assert first["attempt_id"] == start["attempt_id"] and first["idle_policy_source"] == "backend"
        assert first["idle_limit_seconds"] == 1800 and first["warning_seconds"] == 300
        assert first["coverage"] == "root" and first["unconfirmed_calls"] == 1
        assert first["last_activity_scope"] == "root" and first["last_activity_at"]
        (work / "idle-noise").touch()
        await asyncio.wait_for(noise.wait(), 2)
        (work / "unrelated-file").touch()
        await client.get("/api/sessions")
        assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == warned
        (work / "idle-name").touch()
        named = (await _events(socket, lambda f: (f.get("dispatch_state") or {}).get(
            "activity", {}).get("unconfirmed_calls") == 2))[-1]["dispatch_state"]
        assert named["idle_warning"] == warned["idle_warning"]
        assert named["activity"] == {**first, "unconfirmed_calls": 2}
        last = named["activity"]
        if resume_progress:
            (work / "idle-progress").touch()
            cleared = (await _events(socket, lambda f: (d := f.get("dispatch_state")) and
                                     d["revision"] > warned["revision"] and not d.get("idle_warning")))[-1]["dispatch_state"]
            last = cleared["activity"]
            assert last["last_activity_at"] != first["last_activity_at"]
            assert last["unconfirmed_calls"] == 2
        acp_deadline_clock.offset = 2102 if resume_progress else 1801
        owner.wake()
        terminal = (await _events(socket, lambda f: f["type"] == "result" and f.get("terminal")))[-1]["content"]
        assert terminal["watchdog"]["reason"] == "idle" and terminal["watchdog"]["limit_seconds"] == 1800
        assert terminal["activity"] == last
        for suffix in ("?view=browser", "/messages?view=browser&before_seq=10000"):
            rows = (await client.get(f"/api/sessions/{sid}{suffix}")).json()["messages"]
            if not resume_progress:
                assert any(r["type"] == "tool_patch" and "late detail" in str(r["content"]) for r in rows)
            assert [r["content"]["activity"] for r in rows if r["type"] == "result"
                    and r["content"]["request_id"] == start["request_id"]] == [terminal["activity"]]


@pytest.mark.parametrize("stop_while_recording", [False, True])
async def test_acp_warning_tracks_quiet_windows_after_the_main_reply(acp_installation, monkeypatch, stop_while_recording):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=4, idle_warning_seconds=1))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    boot, _, work, agent_id = acp_installation
    managers = []
    parsed_progress = asyncio.Event()
    receive = AntigravityDriver._receive_update

    def observe_progress(driver, io, params, **options):
        output = receive(driver, io, params, **options)
        if output.activity and params["update"].get("toolCallId") == "investigate":
            parsed_progress.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "_receive_update", observe_progress)

    def warning(frame):
        return (frame.get("dispatch_state") or {}).get("idle_warning")

    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "quiet-windows", "fixture child activity deadline after root")

        @asynccontextmanager
        async def hold_owner(owner):
            read_context = manager._read_context_owned
            reading, release = asyncio.Event(), asyncio.Event()

            async def hold_context(session):
                reading.set()
                await release.wait()
                return await read_context(session)

            with monkeypatch.context() as patch:
                patch.setattr(manager, "_read_context_owned", hold_context)
                owner.refresh_context()
                try:
                    await asyncio.wait_for(reading.wait(), 3)
                    yield
                finally:
                    release.set()

        try:
            prefix = await _events(socket, warning)
            first = warning(prefix[-1])
            assert first["idle_seconds"] >= 1
            assert first == {
                "attempt_id": next(frame["attempt_id"] for frame in prefix if frame["type"] == "attempt_started"),
                "after_seconds": 1, "in_flight": "Child · Fixture investigator",
                "idle_seconds": first["idle_seconds"], "idle_limit_seconds": 4, "idle_policy_source": "profile",
            }
            snapshot = (await client.get(f"/api/sessions/{sid}")).json()
            assert snapshot["dispatch_state"]["idle_warning"] == first
            assert all(row["type"] != "notice" for row in snapshot["messages"])
            owner = manager._session_owners[id(manager.get_session(sid))]
            async with hold_owner(owner):
                (work / "release-child-progress").touch()
                await asyncio.wait_for(parsed_progress.wait(), 3)
                admitted = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert admitted["revision"] > snapshot["dispatch_state"]["revision"]
                assert admitted.get("idle_warning") is None
                async with asyncio.timeout(1):
                    cleared = await _events(socket, lambda frame: frame.get("dispatch_state") == admitted)
            (work / "release-child-noise").touch()
            second = await _events(socket, warning)
            latest = warning(second[-1])
            assert latest["idle_seconds"] >= 1
            assert latest == {**first, "idle_seconds": latest["idle_seconds"], "in_flight": "Tool · investigate"}
            revisions = [frame["dispatch_state"]["revision"] for frame in (prefix[-1], cleared[-1], second[-1])]
            assert revisions[0] < revisions[1] < revisions[2]
            if stop_while_recording:
                stopping = None
                try:
                    async with hold_owner(owner):
                        stopping = asyncio.create_task(manager.interrupt(sid))
                        async with asyncio.timeout(3):
                            while not owner.stop_waiting:
                                await asyncio.sleep(0)
                        sealed = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                        assert sealed["revision"] > revisions[2]
                        assert sealed.get("idle_warning") is None
                        async with asyncio.timeout(1):
                            await _events(socket, lambda frame: frame.get("dispatch_state") == sealed)
                finally:
                    if stopping is not None:
                        assert await asyncio.wait_for(stopping, 3)
        finally:
            (work / "finish-activity-fixture").touch()
        terminal = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert terminal[-1]["content"]["status"] == ("interrupted" if stop_while_recording else "success")
        assert not (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"].get("idle_warning")


@pytest.mark.parametrize("operation", ["admit", "withdraw"])
async def test_acp_warning_clear_uses_confirmed_dispatch_while_storage_waits(
    acp_installation, acp_deadline_clock, monkeypatch, operation,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    monkeypatch.setattr(settings, "turn_idle_timeout_by_backend", {})
    boot, db, work, agent_id = acp_installation
    managers = []
    saving, release_save = asyncio.Event(), asyncio.Event()
    querying, release_query = asyncio.Event(), asyncio.Event()

    async with boot(managers.append, with_applications=True) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "quiet-original", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        queued = None
        if operation == "withdraw":
            queued = await manager.start_message(sid, "Wait in queue")
            await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == queued.request_id)

        monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 300)
        acp_deadline_clock.offset = 302
        owner.wake()
        before = (await _events(socket, lambda frame: (frame.get("dispatch_state") or {}).get("idle_warning")))[-1]["dispatch_state"]
        warning = before["idle_warning"]
        assert warning["after_seconds"] == 300 and warning["idle_seconds"] > 300
        assert warning["idle_limit_seconds"] == 1800 and warning["idle_policy_source"] == "profile"
        query = db.get_applications_for_session

        async def gate_app_query(*args, **kwargs):
            querying.set()
            await release_query.wait()
            return await query(*args, **kwargs)

        monkeypatch.setattr(db, "get_applications_for_session", gate_app_query)

        def gate(method):
            async def gated(*args, **kwargs):
                saving.set()
                await release_save.wait()
                if operation == "withdraw":
                    raise DatabaseBusy("Fixture held the withdrawal before commit")
                return await method(*args, **kwargs)
            return gated

        if operation == "admit":
            monkeypatch.setattr(db, "admit_client_submission", gate(db.admit_client_submission))
            change = asyncio.create_task(manager.start_message(sid, "New queued input"))
        else:
            monkeypatch.setattr(owner.runtime, "_persist_completion", gate(owner.runtime._persist_completion))
            change = asyncio.create_task(manager.cancel_request(sid, queued.request_id))
        try:
            await asyncio.wait_for(saving.wait(), 3)
            (work / "release-child-progress").touch()
            async with asyncio.timeout(2):
                while (snapshot := manager.dispatch_snapshot(sid)).get("idle_warning"):
                    await asyncio.sleep(.01)
            assert snapshot["revision"] > before["revision"]
            assert snapshot["items"] == before["items"]
            assert snapshot["activity"]["last_activity_scope"] == "child"
            assert snapshot["activity"]["last_activity_at"] != before["activity"]["last_activity_at"]
            assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == snapshot
            async with asyncio.timeout(1):
                cleared = await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
            assert "_dispatch_observation" not in cleared[-1]
            assert not querying.is_set()
            if operation == "withdraw":
                assert not queued._completion.done()
        finally:
            release_query.set()
            release_save.set()
            (work / "finish-activity-fixture").touch()
            if operation == "withdraw":
                with pytest.raises(SessionOwnerUnavailable, match="before confirming"):
                    await change
            else:
                queued = await change
        if operation == "admit":
            frames = await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == queued.request_id)
            admitted = frames[-1]["dispatch_state"]
            assert querying.is_set()
            assert admitted["revision"] > snapshot["revision"]
            assert not admitted.get("idle_warning")
            assert [item["request_id"] for item in admitted["items"]] == [queued.request_id]


@pytest.mark.parametrize("blocked", ["second_withdrawal", "application_publication", "interleaved_queue", "rest_reconnect"])
async def test_acp_reminder_respects_durable_queue_and_visible_clearance(
    acp_installation, acp_deadline_clock, monkeypatch, blocked,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=25, idle_warning_seconds=5))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    boot, db, work, agent_id = acp_installation
    entered, release = asyncio.Event(), asyncio.Event()
    managers = []
    async with boot(managers.append, with_applications=True) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "warning-before-blocked-dispatch", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        acp_deadline_clock.offset = 6
        owner.wake()
        first = await _events(socket, lambda frame: (frame.get("dispatch_state") or {}).get("idle_warning"))

        async def wait_snapshot(*, warning, after=0):
            async with asyncio.timeout(3):
                while True:
                    snapshot = manager.dispatch_snapshot(sid)
                    if snapshot["revision"] > after and bool(snapshot.get("idle_warning")) == warning:
                        return snapshot
                    await asyncio.sleep(.01)

        reset = None
        try:
            if blocked == "second_withdrawal":
                q1 = await manager.start_message(sid, "First queued input")
                await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == q1.request_id)
                q2 = await manager.start_message(sid, "Second queued input")
                await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == q2.request_id)
                persist = owner.runtime._persist_completion

                async def gate_withdrawal(completion, *args, **kwargs):
                    if completion.input_request_id == q2.request_id:
                        entered.set()
                        await release.wait()
                    return await persist(completion, *args, **kwargs)

                monkeypatch.setattr(owner.runtime, "_persist_completion", gate_withdrawal)
                reset = asyncio.create_task(client.post(f"/api/sessions/{sid}/reset"))
            else:
                query = db.get_applications_for_session

                async def gate_query(*args, **kwargs):
                    entered.set()
                    await release.wait()
                    return await query(*args, **kwargs)

                monkeypatch.setattr(db, "get_applications_for_session", gate_query)
                await manager.start_message(sid, "Queued publication before clearance")
            await asyncio.wait_for(entered.wait(), 3)
            (work / "release-child-progress").touch()
            clear = await wait_snapshot(warning=False)
            assert clear["revision"] > first[-1]["dispatch_state"]["revision"]
            if reset is not None:
                first_input = await db.get_submission_for_request(sid, q1.request_id)
                second_input = await db.get_submission_for_request(sid, q2.request_id)
                assert first_input["execution_state"] == "withdrawn"
                assert second_input["execution_state"] == "pending"
                assert q1._completion.done() and not q2._completion.done()
                assert [item["request_id"] for item in clear["items"]] == [q2.request_id]
                assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == clear
                await _events(socket, lambda frame: frame.get("dispatch_state") == clear)
            else:
                acp_deadline_clock.offset = 12
                owner.wake()
                warning = await wait_snapshot(warning=True, after=clear["revision"])
                if blocked == "interleaved_queue":
                    queued = await manager.start_message(sid, "A queue frame that carries the second warning")
                    async with asyncio.timeout(3):
                        while (queued_frame := next((
                            item.event for item, _ in owner.publisher._entries
                            if item.event["type"] == "queued" and item.event["request_id"] == queued.request_id
                        ), None)) is None:
                            await asyncio.sleep(.01)
                    assert queued_frame["dispatch_state"]["idle_warning"] == warning["idle_warning"]
                    (work / "release-second-child-progress").touch()
                    second_clear = await wait_snapshot(warning=False, after=queued_frame["dispatch_state"]["revision"])
                    assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == second_clear
                if blocked == "rest_reconnect":
                    async with connect(address) as reconnect:
                        detail = (await client.get(f"/api/sessions/{sid}")).json()
                        assert detail["dispatch_state"] == warning
                        (work / "release-second-child-progress").touch()
                        second_clear = await wait_snapshot(warning=False, after=warning["revision"])
                        acp_deadline_clock.offset = 18
                        owner.wake()
                        warning = await wait_snapshot(warning=True, after=second_clear["revision"])
                        release.set()
                        frames = await _events(reconnect, lambda frame: frame.get("dispatch_state") == warning)
                        states = [frame["dispatch_state"] for frame in frames if "dispatch_state" in frame]
                        assert second_clear in states[:-1]
                if blocked == "interleaved_queue":
                    acp_deadline_clock.offset = 18
                    owner.wake()
                    warning = await wait_snapshot(warning=True, after=second_clear["revision"])
                release.set()
                frames = await _events(socket, lambda frame: frame.get("dispatch_state") == warning)
                snapshots = [frame["dispatch_state"] for frame in frames if "dispatch_state" in frame]
                if blocked == "interleaved_queue":
                    observations = [frame for frame in frames if frame.get("type") == "queued"]
                    queued_notice = next(frame for frame in observations if frame["request_id"] == queued.request_id)
                    assert queued_notice["dispatch_state"] == second_clear
                    assert queued_notice["content"] == queued_frame["content"]
                    assert queued_frame["dispatch_state"] not in snapshots
                    assert second_clear in snapshots[:-1]
                elif blocked != "rest_reconnect":
                    assert clear in snapshots[:-1]
        finally:
            release.set()
            (work / "finish-activity-fixture").touch()
            if reset is not None:
                assert (await reset).status_code == 200


@pytest.mark.parametrize("phase", ["withdraw_commit", "admit_commit", "after_admit", "archive_withdraw_commit", "condition_after_contention"])
async def test_acp_owner_failure_reconciles_only_committed_queue_changes(acp_installation, monkeypatch, phase):
    from server.db.base import DatabaseBusy
    from server.sessions.owner import SessionOwnerUnavailable

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    entered, release = asyncio.Event(), asyncio.Event()
    checking, reconciled = asyncio.Event(), asyncio.Event()
    publishing, published = asyncio.Event(), asyncio.Event()
    withdraw = phase in {"withdraw_commit", "archive_withdraw_commit"}
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "owner-failure-queue", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        first = await manager.start_message(sid, "First pending request")
        second = (first if phase == "condition_after_contention" else
                  await manager.start_message(sid, "Second pending request"))
        before = (await _events(socket, lambda frame: frame.get("type") == "queued"
                                and frame.get("request_id") == second.request_id))[-1]["dispatch_state"]
        expected_before = list(dict.fromkeys([first.request_id, second.request_id]))
        assert [item["request_id"] for item in before["items"]] == expected_before

        if phase == "after_admit":
            async def hold_previous_work(*, withdraw_returns):
                entered.set()
                await release.wait()

            monkeypatch.setattr(owner.runtime, "_withdraw_batch_work", hold_previous_work)
        else:
            execute, commit = db.conn.execute, db.conn.commit
            prefix = "UPDATE client_submissions AS i SET execution_state=CASE" if withdraw else (
                "INSERT INTO client_submissions"
            )
            selected = False

            async def observe_sql(sql, *args, **kwargs):
                nonlocal selected
                cursor = await execute(sql, *args, **kwargs)
                if db._write_owner is owner.task and sql.startswith(prefix):
                    selected = True
                return cursor

            async def hold_commit():
                nonlocal selected
                if selected:
                    selected = False
                    entered.set()
                    await release.wait()
                await commit()

            monkeypatch.setattr(db.conn, "execute", observe_sql)
            monkeypatch.setattr(db.conn, "commit", hold_commit)
        if phase == "archive_withdraw_commit":
            read = db.ended_queue_inputs

            async def hold_reconciliation(*args, **kwargs):
                checking.set()
                await reconciled.wait()
                return await read(*args, **kwargs)

            async def hold_failed_owner_publication(event):
                if event.get("_dispatch_observation") and event["dispatch_state"]["paused"]:
                    publishing.set()
                    await published.wait()

            monkeypatch.setattr(db, "ended_queue_inputs", hold_reconciliation)
            manager.on_broadcast("hold-failed-owner-observation", hold_failed_owner_publication)
        elif phase == "condition_after_contention":
            read = db.ended_queue_inputs

            async def read_with_contention(*args, **kwargs):
                if not checking.is_set():
                    checking.set()
                    raise DatabaseBusy("Controlled failure to acquire the queue read")
                await reconciled.wait()
                return await read(*args, **kwargs)

            monkeypatch.setattr(db, "ended_queue_inputs", read_with_contention)
        submit = (manager.reset_session(sid) if withdraw else
                  manager.start_message(sid, "New pending request", client_request_id="cancelled-admission"))
        command = asyncio.create_task(submit)
        archive = None
        try:
            await asyncio.wait_for(entered.wait(), 4)
            owner.task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(SessionOwnerUnavailable):
                await asyncio.wait_for(command, 4)
            await asyncio.gather(owner.task, return_exceptions=True)
            if phase == "archive_withdraw_commit":
                await asyncio.wait_for(checking.wait(), 4)
                await asyncio.wait_for(publishing.wait(), 4)
                archive = asyncio.create_task(manager.archive_session(sid, replace=False))
                async with asyncio.timeout(4):
                    while owner.session._archive_reservation is None:
                        await asyncio.sleep(.01)
                assert manager.get_session(sid) is owner.session, "Archive read dispatch before queue reconciliation"
                reconciled.set()
                await asyncio.wait_for(archive, 4)
                states = await _events(socket, lambda frame: frame.get("type") == "session_archived")
                archived = states[-1]["dispatch_state"]
                assert archived["paused"]
                assert [item["request_id"] for item in archived["items"]] == [second.request_id]
                assert manager.get_session(sid) is None
                assert not owner.cleanup.done()
                published.set()
                await asyncio.wait_for(asyncio.shield(owner.cleanup), 5)
                assert owner.session._dispatch_revision == archived["revision"]
                return
            if phase == "condition_after_contention":
                await asyncio.wait_for(checking.wait(), 4)
                archive = asyncio.create_task(manager.archive_session(sid, replace=False, only_request_id=first.request_id))
                reconciled.set()
                await asyncio.wait_for(archive, 4)
                assert manager.get_session(sid) is owner.session
            await asyncio.wait_for(asyncio.shield(owner.cleanup), 5)

            expected = [second.request_id]
            first_row = await db.get_submission_for_request(sid, first.request_id)
            second_row = await db.get_submission_for_request(sid, second.request_id)
            assert second_row["execution_state"] == "pending"
            if withdraw:
                assert first_row["execution_state"] == "withdrawn"
            else:
                assert first_row["execution_state"] == "pending"
                new = await db.get_client_submission(sid, "cancelled-admission")
                assert new["execution_state"] == "pending"
                expected = [*expected_before, new["request_id"]]
            snapshot = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
            assert snapshot["paused"] and snapshot["revision"] > before["revision"]
            assert [item["request_id"] for item in snapshot["items"]] == expected
            await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
        finally:
            release.set()
            reconciled.set()
            published.set()
            (work / "finish-activity-fixture").touch()
            await asyncio.gather(command, return_exceptions=True)
            if archive is not None:
                await asyncio.gather(archive, return_exceptions=True)


@pytest.mark.parametrize(("progress_at", "limited_budget", "success", "overall"), [
    (6, None, True, 0),
    (12, None, False, 0),
    (6, "display", True, 0),
    (6, "identities", False, 0),
    (6, None, False, 11),
])
async def test_acp_activity_keeps_its_time_while_the_owner_is_recording(
    acp_installation, acp_deadline_clock, monkeypatch, progress_at, limited_budget, success, overall,
):
    from server import monitor
    from server.harness import _agy_acp_children

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", overall)
    if limited_budget == "display":
        monkeypatch.setattr(_agy_acp_children, "_DETAIL_COUNT", 0)
    boot, _, work, agent_id = acp_installation
    managers = []
    recording, resume_recording = asyncio.Event(), asyncio.Event()
    parsed_root, parsed_progress, parsed_end = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_update = AntigravityDriver._receive_update
    original_frame = AntigravityDriver.receive_frame

    def observe_frame(driver, io, obj, **kwargs):
        root_response = obj.get("id") == driver._prompt_id and "stopReason" in obj.get("result", {})
        output = original_frame(driver, io, obj, **kwargs)
        if root_response:
            parsed_root.set()
        return output

    def observe_update(driver, io, params, **options):
        output = original_update(driver, io, params, **options)
        update = params["update"]
        if update.get("sessionUpdate") == "tool_call" and update.get("toolCallId") == "investigate":
            parsed_progress.set()
        if update.get("sessionId") == "deadline-child" and update.get("state", {}).get("state") == "idle":
            parsed_end.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "_receive_update", observe_update)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_frame)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        record = manager._handle_stream_event

        async def record_with_gate(session, attempt, event):
            if event.subagent is not None and event.subagent.task_id == "deadline-child" and not recording.is_set():
                if limited_budget == "identities":
                    monkeypatch.setattr(attempt.backend._driver._children.tools, "_max_count", 0)
                recording.set()
                await resume_recording.wait()
            return await record(session, attempt, event)

        monkeypatch.setattr(manager, "_handle_stream_event", record_with_gate)
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "child-while-recording", "fixture child activity deadline after root")
        try:
            await asyncio.wait_for(recording.wait(), 3)
            # The root response is also progress. Isolate the child updates
            # before advancing the fixture clock.
            await asyncio.wait_for(parsed_root.wait(), 3)
            acp_deadline_clock.offset = progress_at
            (work / "release-child-progress").touch()
            await asyncio.wait_for(parsed_progress.wait(), 3)
            before_end = manager.dispatch_snapshot(sid)["activity"]
            acp_deadline_clock.offset = 12
            (work / "finish-activity-fixture").touch()
            await asyncio.wait_for(parsed_end.wait(), 3)
            if overall:
                assert before_end["last_activity_scope"] == "child"
                assert manager.dispatch_snapshot(sid)["activity"] == before_end
        finally:
            resume_recording.set()
        frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        outcome = frames[-1]["content"]
        if overall:
            assert outcome["watchdog"]["reason"] == "overall" and outcome["recovery"]["idle"] == 0
            assert outcome["activity"] == before_end
            assert before_end["coverage"] == "root_and_child" and before_end["unconfirmed_calls"] is None
        if success:
            assert outcome["status"] == "success"
        else:
            assert outcome["status"] == "failed" and outcome["code"] == "turn_timeout"
        await manager.await_session_execution(sid)
        sample, = _attempt_metrics(metrics, sid)
        assert sample.detail["activity_coverage_limited"] is (limited_budget == "identities")
        assert sample.detail["observations_intact"]


@pytest.mark.parametrize("waiting", [False, True])
async def test_acp_control_timeout_is_independent_of_child_progress_and_questions(
    acp_installation, acp_deadline_clock, monkeypatch, waiting,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "rpc", "fixture child activity deadline")
        prefix = await _events(socket, lambda f: f.get("task_id") == "deadline-child")
        manager = managers[0]
        run = manager.get_session(sid)._run.backend
        if waiting:
            first = await manager.create_pending_question(sid, [{"question": "First?"}])
            second = await manager.create_pending_question(sid, [{"question": "Second?"}])
            assert first and second and await manager.answer_question(sid, first, [{"text": "Yes"}])
        (work / "hold-config-response").touch()
        monkeypatch.setattr(antigravity_acp, "CONTROL_TIMEOUT", .6)
        written = asyncio.Event()
        loop = asyncio.get_running_loop()
        started = loop.time()
        rpc = asyncio.create_task(run._driver._request(run, "session/set_config_option", {
            "sessionId": NATIVE_SESSION, "configId": "model", "value": "fixture",
        }, on_write=written.set))
        try:
            await asyncio.wait_for(written.wait(), 2)
            acp_deadline_clock.offset = 6
            (work / "release-child-progress").touch()
            await _events(socket, lambda f: f.get("tool") == "investigate")
            latest = manager.dispatch_snapshot(sid)["activity"]
            acp_deadline_clock.offset = 12
            (work / "release-second-child-progress").touch()
            async with asyncio.timeout(2):
                while manager.dispatch_snapshot(sid)["activity"] == latest:
                    await asyncio.sleep(.01)
            done, _ = await asyncio.wait({rpc}, timeout=2)
            assert rpc in done
            with pytest.raises(TimeoutError):
                await rpc
            assert loop.time() - started >= .59
            snapshot = (await client.get(f"/api/sessions/{sid}")).json()
            assert snapshot["dispatch_state"]["activity"]["last_activity_scope"] == "child"
            assert not snapshot["dispatch_state"].get("idle_warning")
            if waiting:
                assert [q["question_id"] for q in snapshot["pending_questions"]] == [second]
                await _stop(socket, sid, prefix)
            else:
                (work / "finish-activity-fixture").touch()
            result = (await _events(socket, lambda f: f["type"] == "result" and f.get("terminal")))[-1]["content"]
            assert result["status"] == ("interrupted" if waiting else "success")
            assert not result.get("watchdog")
            if waiting:
                await manager.await_session_execution(sid)
                saved = await db.get_committed_terminal(sid, result["request_id"])
                assert saved["status"] == "interrupted" and saved["activity"] == result["activity"]
                await run.deliver_driver_output(lambda: run._driver.receive_frame(run, {
                    "jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "deadline-child",
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Late"}}},
                }))
                assert await db.get_committed_terminal(sid, result["request_id"]) == saved
                assert [row["content"] for row in await db.load_messages(sid) if row["type"] == "result"] == [saved]
        finally:
            rpc.cancel()
            await asyncio.gather(rpc, return_exceptions=True)
            (work / "finish-activity-fixture").touch()


@pytest.mark.parametrize("ending", ["resume", "overall", "disconnect"])
async def test_acp_human_questions_pause_only_the_attempt_clock(
    acp_installation, acp_deadline_clock, monkeypatch, ending,
):
    from server import monitor

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=10, idle_warning_seconds=3))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    monkeypatch.setattr(settings, "turn_max_seconds", 30 if ending == "overall" else 0)
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", 0)
    boot, _, work, agent_id = acp_installation
    managers = []

    def warning(frame):
        return (frame.get("dispatch_state") or {}).get("idle_warning")

    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "waiting-questions", "fixture child activity deadline after root")
        try:
            await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
            owner = manager._session_owners[id(manager.get_session(sid))]
            acp_deadline_clock.offset = 4
            owner.wake()
            shown = (await _events(socket, warning))[-1]
            persist = owner.questions._persist
            writing, release = asyncio.Event(), asyncio.Event()

            async def hold_first_write(*args, **kwargs):
                writing.set()
                await release.wait()
                return await persist(*args, **kwargs)

            monkeypatch.setattr(owner.questions, "_persist", hold_first_write)
            question = asyncio.create_task(manager.create_pending_question(sid, [{"question": "First check?"}]))
            try:
                await asyncio.wait_for(writing.wait(), 3)
                snapshot = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert snapshot.get("idle_warning") is None
                assert snapshot["revision"] > shown["dispatch_state"]["revision"]
                async with asyncio.timeout(1):
                    await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
            finally:
                release.set()
                q1 = await question
            q2 = await manager.create_pending_question(sid, [{"question": "Second check?"}])
            assert q1 is not None and q2 is not None
            assert await manager.answer_question(sid, q1, [{"text": "First answer"}])
            monkeypatch.setattr(settings, "turn_max_seconds", 0)
            acp_deadline_clock.offset = 40
            if ending == "overall":
                owner.wake()
            elif ending == "disconnect":
                (work / "disconnect-activity-fixture").touch()
            else:
                owner.wake()
                snapshot = (await client.get(f"/api/sessions/{sid}")).json()
                assert [question["question_id"] for question in snapshot["pending_questions"]] == [q2]
                assert snapshot["dispatch_state"].get("idle_warning") is None
                assert await manager.answer_question(sid, q2, [{"text": "Second answer"}])
                acp_deadline_clock.offset = 44
                owner.wake()
                assert warning((await _events(socket, warning))[-1])["after_seconds"] == 3
                (work / "finish-activity-fixture").touch()
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        finally:
            if ending != "disconnect":
                (work / "finish-activity-fixture").touch()
        outcome = terminal["content"]
        if ending == "overall":
            assert outcome["code"] == "turn_timeout"
            assert "30s maximum duration" in outcome["message"]
        elif ending == "disconnect":
            assert outcome["status"] == "failed" and outcome["provider_code"] == "native_collection_incomplete", outcome
            assert outcome["code"] is None
        else:
            assert outcome["status"] == "success"
        await manager.await_session_execution(sid)
        metric, = _attempt_metrics(metrics, sid)
        assert metric.detail["idle_suspended"] is (ending != "resume")
        snapshot = (await client.get(f"/api/sessions/{sid}")).json()
        assert snapshot["pending_questions"] == [] and snapshot["dispatch_state"].get("idle_warning") is None


async def test_acp_unattended_question_cannot_extend_a_scheduled_attempt(
    acp_installation, acp_deadline_clock, monkeypatch,
):
    from server import monitor
    from server.scheduler import ScheduleRunner
    from tests.schedule_support import dispatch_schedule, save_schedule

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    boot, db, _, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (_, address), connect(address) as socket:
        manager = managers[0]
        runner = ScheduleRunner(manager, db)
        schedule_id = "acp-unattended-idle"
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent_id, name="Watch child",
                            prompt="fixture child activity deadline after root", interval_seconds=60,
                            created_at="2026-01-01T00:00:00+00:00")
        await runner.initialize(paused=True)
        firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        try:
            started = (await _events(socket, lambda frame: frame.get("task_id") == "deadline-child"))[-1]
            sid, request_id = started["session_id"], started["request_id"]
            assert (await db.get_schedule_definition(schedule_id))["last_completed_at"] is None
            acp_deadline_clock.offset = 6
            await manager.create_pending_question(sid, [{"question": "Who can decide?"}])
            closed = (await _events(socket, lambda frame: frame["type"] == "question_closed"))[-1]
            assert closed["reason"] == "needs_input"
            acp_deadline_clock.offset = 12
            manager._session_owners[id(manager.get_session(sid))].wake()
            await asyncio.wait_for(firing, 4)
            row = await db.get_schedule_definition(schedule_id)
            assert row["last_run_session_id"] == sid and row["last_completed_at"] is not None
            saved = await db.read_session_result(sid, request_id)
            assert saved.outcome.code == "turn_timeout"
            assert "10s without validated activity" in saved.outcome.message
            metric, = _attempt_metrics(metrics, sid)
            assert metric.error_code == saved.outcome.code
            assert metric.detail["request_source"] == "schedule" and metric.detail["end_reason"] == "idle"
        finally:
            if not firing.done():
                firing.cancel()
                await asyncio.gather(firing, return_exceptions=True)
            await runner.shutdown()
