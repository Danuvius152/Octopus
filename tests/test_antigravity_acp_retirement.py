"""ACP completion and process retirement preserve original protocol evidence."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace

import pytest
from websockets.asyncio.client import connect

from server.config import settings
from server.db.schema import CURRENT_VERSION
from server.harness import (
    RunConfig,
    antigravity_acp,
    get_harness,
)
from server.harness import run as run_module
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.events import (
    EVENT_BUFFER_BYTES,
    HarnessDeadlineExceeded,
    HarnessEvent,
    NativeFramePosition,
    event_payload_size,
)
from server.harness.run import HarnessRun
from server.process_groups import group_exists
from server.sessions import owner_runtime
from server.sessions.runtime_types import SessionOwnerUnavailable
from server.storage_verification import verify_main
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _conversation,
    _events,
    _send,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_deadline_clock as acp_deadline_clock
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


async def test_stop_retires_the_original_acp_worker_group_before_next_writer(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "held", "fixture hold")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            host = next(frame for frame in _wire(work) if "worker" in frame)
            assert group_exists(host["pid"])
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "interrupted", frames
        assert not group_exists(host["pid"])
        methods = [frame.get("method") for frame in _wire(work) if frame["pid"] == host["pid"]]
        assert methods[-2:] == ["session/cancel", "session/close"]
        assert (await _turn(address, sid, "next", "Next input"))[-1]["content"]["status"] == "success"
        assert (await db.get_client_submission(sid, "held"))["native_inputs"][0]["state"] == "unknown"


async def test_prompt_can_outlive_control_rpc_timeout(acp_installation, monkeypatch):
    boot, _, work, agent_id = acp_installation
    monkeypatch.setattr("server.harness.antigravity_acp.CONTROL_TIMEOUT", .4)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "slow", "fixture slow response")
        assert frames[-1]["content"]["status"] == "success", frames[-1]


async def test_acp_config_updates_reach_managed_observations_before_prompt(acp_peer):
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture-next", reasoning_effort="high", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(5):
            await run.start("Run with selected options", str(work))
            events = [event async for event in run.stream()]
    finally:
        await run.stop()
    options = [event.raw["configOptions"] for event in events if event.type == "config_options"]
    assert {option["id"]: option["currentValue"] for option in options[-1]} == {
        "model": "fixture-next", "thought_level": "high",
    }
    methods = [frame["method"] for frame in _wire(work) if frame.get("method")]
    assert methods[2:5] == ["session/set_config_option", "session/set_config_option", "session/prompt"]


async def test_paused_acp_stream_preserves_sealed_thinking_and_terminal(acp_peer):
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture thinking pressure", str(work))
            while run.native_terminal_status is None and run.collection_error is None:
                await asyncio.sleep(.01)
            assert run.collection_error is None
            events = [event async for event in run.stream()]
        thinking = [event.content for event in events if event.type == "thinking"]
        assert "".join(thinking) == "reasoning notes " * (8 * 140)
        assert events[-1].type == "result" and not events[-1].is_error
    finally:
        await run.stop()


@pytest.mark.parametrize(("ending", "marker", "openings", "patches"), [
    ("eof", '"toolCallId": "deferred-first", "status": "completed"', 128, 128),
    ("late-name", '"toolCallId": "deferred-first", "status": "completed"', 128, 128),
    ("communication", '"messageId": "delayed"', 86, 85),
    ("compaction", '"compactionId": "delayed"', 85, 85),
], ids=["tool-at-eof", "tool-after-name", "message-at-eof", "compaction-at-eof"])
async def test_acp_deferred_record_points_to_its_original_frame_at_queue_limit(
    acp_peer, monkeypatch, ending, marker, openings, patches,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    original_positions = []
    handle_line = run._handle_line

    async def record(_):
        pass

    async def observe_frame(line):
        await handle_line(line)
        if marker in line:
            original_positions.append((run.stdout_frame_position.line, len(line.encode())))

    run.bind_input_recorder(record)
    monkeypatch.setattr(run, "_handle_line", observe_frame)
    try:
        async with asyncio.timeout(8):
            await run.start(f"fixture deferred queue origin {ending}", str(acp_peer))
            # Leave the real shared handoff undrained until it rejects a record.
            while run.collection_error is None:
                await asyncio.sleep(.01)
            events = [event async for event in run.stream()]
            await run.wait_retirement()
        location, = [item for item in run.protocol_locations if item["kind"] == "native_output_overflow"]
        assert location["capacity"] == "queue_count"
        assert location["queue_count"] == location["limit_count"] == 256
        assert location["queue_bytes"] + location["event_bytes"] <= location["limit_bytes"]
        origin, = original_positions
        assert (location["line"], location["wire_bytes"]) == origin
        assert sum(item.type == "tool_use" for item in events[:256]) == openings
        assert sum(item.type == "tool_patch" for item in events[:256]) == patches
        failure, = [event for event in events if event.error_code == "native_output_overflow"]
        assert events.index(failure) >= 256
        prompt, = [item for item in _wire(acp_peer) if "prompt" in item]
        assert not group_exists(prompt["pid"])
    finally:
        await run.stop()


@pytest.mark.parametrize(("prompt", "diagnostic", "capacity"), [
    ("fixture partial terminal", "native_protocol_failed", None),
    ('fixture invalid stop reason "error"', "native_protocol_failed", None),
    ("fixture invalid stop reason []", "native_protocol_failed", None),
    ("fixture oversized tool", "native_output_overflow", "tool_memory"),
    ("fixture redaction pressure", "native_output_overflow", "redactor"),
    ("fixture oversized result at EOF", "native_output_overflow", "tool_memory"),
    ("fixture oversized terminal envelope", "native_output_overflow", "single_event"),
])
async def test_invalid_acp_stdout_cannot_settle_success(acp_installation, prompt, diagnostic, capacity):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "invalid-output", prompt)
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        assert any(event.get("code") == diagnostic for event in frames)
        if capacity is not None:
            terminal = frames[-1]["content"]
            assert terminal["recording_integrity"] == "incomplete"
            location, = [entry for entry in terminal["recording_locations"] if entry["kind"] == diagnostic]
            assert location["capacity"] == capacity
            assert location["first_collection_error"] == diagnostic
            if capacity == "single_event":
                assert location["event_bytes"] > location["limit_bytes"] == 1024 * 1024
                assert location["native_terminal_before_overflow"]
                native, = [item for item in _wire(work) if "oversized_terminal_bytes" in item]
                assert location["wire_bytes"] == native["oversized_terminal_bytes"]
            elif capacity == "redactor":
                assert location["redactor_count"] == location["limit_count"]
            else:
                assert location["resident_tool_bytes"] + location["incoming_tool_bytes"] > location["limit_bytes"]
        if prompt == "fixture redaction pressure":
            assert "opaque-pressure-value" not in json.dumps([frames, await db.load_messages(sid)])
        if prompt == "fixture oversized result at EOF":
            assert any(event["type"] == "tool_use" for event in frames)
            assert not any(event["type"] == "tool_result" for event in frames)
            assert not any(row["type"] == "tool_result" for row in await db.load_messages(sid))


async def test_redaction_can_resolve_the_last_slot_without_consuming_the_pending_secret(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "redactor-boundary", "fixture redaction below limit")
        terminal = frames[-1]
        assert terminal["content"]["status"] == "success", terminal
        result = await db.read_session_result(sid, terminal["request_id"])
        assert result.fragments == ("[redacted]", "\nRetained safe suffix.")


@pytest.mark.parametrize("extra", [0, 1])
async def test_acp_tool_identity_has_its_own_byte_limit(acp_peer, extra):
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("request", "attempt")
    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(8):
            await run.start(f"fixture tool identity bytes {extra}", str(acp_peer))
            events = [event async for event in run.stream()]
            await run.wait_retirement()
        if extra:
            location, = [item for item in run.protocol_locations if item["kind"] == "native_output_overflow"]
            assert (location["capacity"], location["tool_index"]) == ("tool_memory", "identity")
            assert location["incoming_tool_bytes"] == location["limit_bytes"] + extra
            assert not any(event.type == "tool_use" for event in events)
        else:
            assert run.protocol_issues == {}
            tool, = [event for event in events if event.type == "tool_use"]
            _, native_call_id = tool.tool_use_id.split(":", 1)
            assert len(native_call_id) + len(NATIVE_SESSION) == 256 * 1024
    finally:
        await run.stop()


async def test_acp_keeps_structured_output_close_to_the_tool_residency_limit(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "tool-limit", "fixture tool below residency limit")
        assert frames[-1]["content"]["status"] == "success", frames[-1]
        assert frames[-1]["content"]["recording_integrity"] == "complete"
        patch, = [row["content"] for row in await db.load_messages(sid)
                  if row["type"] == "tool_patch" and "raw_output" in row["content"]]
        assert patch["raw_output"] == {"data": "x" * (1024 * 1024 - 8192)}


async def test_acp_classifies_an_oversized_structured_event_by_its_final_envelope(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "tool-frame-limit", "fixture tool event above its frame limit")
        terminal = frames[-1]["content"]
        assert terminal["recording_integrity"] == "incomplete"
        location, = [entry for entry in terminal["recording_locations"] if entry["kind"] == "native_output_overflow"]
        frame, = [item for item in _wire(work) if "oversized_tool_event_bytes" in item]
        assert location["capacity"] == "single_event"
        assert location["wire_bytes"] == frame["oversized_tool_event_bytes"]
        assert location["event_bytes"] > location["limit_bytes"] == EVENT_BUFFER_BYTES
        assert location["resident_tool_bytes"] <= EVENT_BUFFER_BYTES
        rows = await db.load_messages(sid)
        assert any(row["type"] == "tool_use" for row in rows)
        assert all(row["type"] not in {"tool_patch", "tool_result"} for row in rows)
        assert not group_exists(frame["pid"])


async def test_acp_terminal_retires_process_before_waiting_for_proof_commit(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = db.record_native_input
    observed, release = asyncio.Event(), asyncio.Event()

    async def record(session, request, evidence, **kwargs):
        if evidence.state == "accepted":
            observed.set()
            await release.wait()
        return await original(session, request, evidence, **kwargs)

    monkeypatch.setattr(db, "record_native_input", record)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        running = asyncio.create_task(_turn(address, sid, "pending-proof", "Prove cleanup ordering"))
        try:
            await asyncio.wait_for(observed.wait(), 3)
            async with asyncio.timeout(2):
                while (close := next((event for event in _wire(work) if event.get("method") == "session/close"), None)) is None:
                    await asyncio.sleep(.01)
                while group_exists(close["pid"]):
                    await asyncio.sleep(.01)
            assert not running.done()
            assert (await db.get_client_submission(sid, "pending-proof"))["native_inputs"][0]["state"] == "unknown"
            assert not any(event.get("method") == "session/cancel" for event in _wire(work))
            async with connect(address) as socket:
                await _send(socket, sid, "next-after-proof", "Wait for the committed proof")
                submitted = (await _events(socket, lambda event: event["type"] == "submission"))[-1]
                assert submitted["accepted"]
                # Exceed the real 2s pipe capture budget while leaving the SQLite
                # operation free to commit when its original barrier releases.
                await asyncio.sleep(2.1)
                assert not running.done()
                assert [event["prompt"] for event in _wire(work) if "prompt" in event] == ["Prove cleanup ordering"]
                release.set()
                next_turn = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")
                    and event["content"]["request_id"] == submitted["request_id"])
        finally:
            release.set()
            terminal = (await running)[-1]
        assert terminal["content"]["status"] == "success"
        assert (await db.get_client_submission(sid, "pending-proof"))["native_inputs"][0]["state"] == "accepted"
        assert next_turn[-1]["content"]["status"] == "success"


@pytest.mark.parametrize("history_confirmed", [True, False])
async def test_acp_freeze_keeps_a_dequeued_terminal_until_history_proof_finishes(acp_peer, monkeypatch, history_confirmed):
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    proof_started, freeze_seen = asyncio.Event(), asyncio.Event()
    recorded = []
    admit, freeze = run._admit_event, run._freeze_retirement_prefix

    async def record_input(_):
        pass

    async def record_history(native_id, may_have_run):
        if asyncio.current_task() is run._stdout_task:
            proof_started.set()
            await asyncio.Future()
        recorded.append((native_id, may_have_run))

    def scan_history():
        return NATIVE_SESSION if history_confirmed or not freeze_seen.is_set() else None

    async def observe_result(event):
        if event.type == "result":
            run.bind_input_history_recorder(record_history)
        await admit(event)

    def observe_freeze():
        if proof_started.is_set() and not freeze_seen.is_set():
            assert not run._pending_driver_batch
            freeze_seen.set()
        freeze()

    monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
    monkeypatch.setattr(run, "_freeze_retirement_prefix", observe_freeze)
    monkeypatch.setattr(run, "_admit_event", observe_result)
    monkeypatch.setattr(run._driver, "installed_input_history", scan_history)
    run.bind_input_recorder(record_input)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture proof before failed retirement", str(acp_peer))
            await proof_started.wait()
            run.retire("user_stop")
            events = [event async for event in run.stream()]
            await run.wait_retirement()
        assert freeze_seen.is_set()
        assert recorded == ([(NATIVE_SESSION, True)] if history_confirmed else [])
        assert [event.content for event in events if event.type == "text"] == ["Answer considered by the Owner."]
        assert [event.native_stop_reason for event in events if event.type == "result"] == (
            ["end_turn"] if history_confirmed else []
        )
        prompt, = [item for item in _wire(acp_peer) if "prompt" in item]
        assert not group_exists(prompt["pid"])
    finally:
        await run.stop()


@pytest.mark.parametrize("response", ["end_turn", "cancelled"])
async def test_acp_opening_proof_write_failure_keeps_backup_readable_and_resume_restricted(acp_installation, monkeypatch, response):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        record = db.record_native_input
        failed = False

        async def fail_one_response(session, request, evidence, **kwargs):
            nonlocal failed
            if not failed and evidence.kind == "start" and evidence.stop_reason == response:
                failed = True
                raise RuntimeError("Fixture lost the opening proof write")
            await record(session, request, evidence, **kwargs)

        monkeypatch.setattr(db, "record_native_input", fail_one_response)
        if response == "cancelled":
            async with connect(address) as socket:
                await _send(socket, sid, "original", "fixture wait for resume assessment stop")
                prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
                await _stop(socket, sid, prefix)
                terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert terminal["content"]["status"] == "interrupted"
        else:
            terminal = (await _turn(address, sid, "original", "Prove incomplete opening"))[-1]
            assert terminal["content"]["status"] == "failed"
        assert failed
        assert terminal["content"]["recording_integrity"] == "incomplete"
        original = await db.get_client_submission(sid, "original")
        opening, = original["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("unknown", None)
        proof = next(row for row in await db.load_messages(sid) if row["type"] == "result")["tool_input"]["acp_resume_exit"]
        assert (proof["owner_session_id"], proof["stop_reason"]) == (sid, response)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        assert verify_main(backup) == CURRENT_VERSION


async def test_acp_complete_success_cannot_keep_its_exit_after_losing_the_opening_response(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        terminal = (await _turn(address, sid, "original", "Prove a complete opening"))[-1]
        assert terminal["content"]["status"] == "success" and terminal["content"]["recording_integrity"] == "complete"
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','unknown',"
                "'$[0].stop_reason',NULL,'$[0].acceptance_source',NULL) WHERE session_id=? AND request_id=?",
                (sid, terminal["request_id"]),
            )
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
            verify_main(backup)


@pytest.mark.parametrize("closure", ["stop", "revocation", "deadline"])
async def test_acp_config_waiting_for_write_lock_cannot_outlive_authority(acp_peer, closure):
    work = acp_peer
    bound, release = asyncio.Event(), asyncio.Event()
    authorized = True
    evidence = []

    async def check():
        if not authorized:
            raise PermissionError("fixture authorization revoked")

    async def record(item):
        evidence.append(item)
        if item.thread_id is not None:
            bound.set()
            await release.wait()

    run = get_harness(BACKEND).create_run(RunConfig(model="different-model", mcp_servers=[], authorize_spawn=check))
    run.bind_tool_context("input", "attempt")
    run.bind_input_recorder(record)
    starting = asyncio.create_task(run.start("Should stay unwritten", str(work)))
    try:
        await asyncio.wait_for(bound.wait(), 3)
        # Hold the original writer while the validated ACP config frame queues.
        async with run._write_lock:
            release.set()
            await asyncio.sleep(0)
            if closure == "stop":
                run.close_admission()
            elif closure == "revocation":
                authorized = False
            else:
                run.bind_turn_deadline(time.monotonic() - 1)
        expected = {"stop": RuntimeError, "revocation": PermissionError, "deadline": HarnessDeadlineExceeded}[closure]
        with pytest.raises(expected):
            await asyncio.wait_for(starting, 3)
    finally:
        release.set()
        await run.stop()
        await asyncio.gather(starting, return_exceptions=True)
    assert [frame["method"] for frame in _wire(work) if frame.get("method")] == ["initialize", "session/new", "session/close"]
    assert all(item.state == "not_sent" and item.rpc_id is None for item in evidence)


@pytest.mark.parametrize("prompt,expected", [("fixture permission", "success"), ("fixture unknown request", "failed")])
async def test_acp_server_requests_fail_closed(acp_installation, prompt, expected):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "policy", prompt)
        assert frames[-1]["content"]["status"] == expected, frames
        if expected == "success":
            assert any(frame.get("response") == {"outcome": {"outcome": "cancelled"}} for frame in _wire(work))
        else:
            assert any(frame.get("code") == -32601 for frame in _wire(work))


@pytest.mark.parametrize("may_have_written", [False, True], ids=["not-written", "may-have-written"])
async def test_acp_records_reply_failure_alongside_the_original_protocol_failure(
    acp_installation, monkeypatch, may_have_written,
):
    boot, db, work, agent_id = acp_installation
    fail, write_frame = HarnessRun.fail_stream, HarnessRun._write_control_frame

    def expire_after_protocol_failure(run, code, detail, **kwargs):
        fail(run, code, detail, **kwargs)
        if code == "native_protocol_failed":
            run._retirement_control_until = asyncio.get_running_loop().time()

    async def hold_error_reply_drain(run, data, **kwargs):
        frame = json.loads(data)
        if frame.get("id") != 12 or frame.get("error", {}).get("code") != -32601:
            await write_frame(run, data, **kwargs)
            return
        stdin = run._process.stdin

        async def block_drain():
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(stdin, "drain", block_drain)
            await write_frame(run, data, **kwargs)

    if may_have_written:
        monkeypatch.setattr(HarnessRun, "_write_control_frame", hold_error_reply_drain)
    else:
        monkeypatch.setattr(HarnessRun, "fail_stream", expire_after_protocol_failure)

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "policy", "fixture unknown request")
        dispatch = await db.get_client_submission(sid, "policy")
        saved = await db.get_committed_terminal(sid, dispatch["request_id"])
        assert frames[-1]["content"]["status"] == "failed"
        assert saved["recording_issues"]["native_protocol_failed"] == 1
        assert saved["recording_issues"]["native_response_failed"] == 1
        locations = [loc for loc in saved["recording_locations"] if loc["kind"] == "native_response_failed"]
        assert [location["reply_may_have_written"] for location in locations] == [may_have_written]
        diagnostics = [frame.get("code") for frame in frames if frame["type"] == "recovery"]
        assert "native_protocol_failed" in diagnostics and "native_response_failed" not in diagnostics
    assert any(frame.get("code") == -32601 for frame in _wire(work)) == may_have_written


async def test_acp_saves_reply_write_counts_when_diagnostic_locations_fill(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    write_frame, queue_reply = HarnessRun._write_control_frame, HarnessRun.queue_native_reply
    reply_owner = None
    refused = []
    last_id = 84

    async def hold_written_reply(run, data, **kwargs):
        nonlocal reply_owner
        frame = json.loads(data)
        if frame.get("id") != 12 or frame.get("error", {}).get("code") != -32601:
            await write_frame(run, data, **kwargs)
            return
        reply_owner = run
        process = run._process
        assert process is not None and process.stdin is not None and process.stdout is not None
        burst = "".join(json.dumps({"jsonrpc": "2.0", "id": request_id,
                                   "method": "session/request_permission", "params": {"sessionId": NATIVE_SESSION}}) + "\n"
                        for request_id in range(13, last_id + 1))

        async def block_drain():
            process.stdout.feed_data(burst.encode())
            await asyncio.Event().wait()

        with monkeypatch.context() as patch:
            patch.setattr(process.stdin, "drain", block_drain)
            await write_frame(run, data, **kwargs)

    def close_after_burst(run, request, data, *, terminal):
        queued = queue_reply(run, request, data, terminal=terminal)
        if run is reply_owner:
            if not queued:
                refused.append(request.request_id)
            if request.request_id == last_id:
                run._retirement_control_until = asyncio.get_running_loop().time()
        return queued

    monkeypatch.setattr(HarnessRun, "_write_control_frame", hold_written_reply)
    monkeypatch.setattr(HarnessRun, "queue_native_reply", close_after_burst)

    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "saturated-replies", "fixture unknown request")
        dispatch = await db.get_client_submission(sid, "saturated-replies")
        saved = await db.get_committed_terminal(sid, dispatch["request_id"])

    assert reply_owner is not None and reply_owner.retirement_state == "proven"
    assert not reply_owner._question_replies
    assert refused == list(range(76, last_id + 1))
    assert frames[-1]["content"]["status"] == "failed"
    diagnostics = [frame["code"] for frame in frames if frame["type"] == "recovery" and "code" in frame]
    assert "native_protocol_failed" in diagnostics and "native_response_failed" not in diagnostics
    assert sum(frame.get("code") == -32601 for frame in _wire(work)) == 1
    assert not any(frame.get("response") == {"outcome": {"outcome": "cancelled"}} for frame in _wire(work))
    locations = saved["recording_locations"]
    assert len(locations) == 8 and locations[0]["kind"] == "native_protocol_failed"
    assert all(location["reply_may_have_written"] is False for location in locations[1:])
    assert saved["recording_issues"]["native_response_failed"] == 73
    assert saved["recording_issues"]["native_response_failed_not_written"] == 72
    assert saved["recording_issues"]["native_response_failed_may_have_written"] == 1


async def test_acp_repeated_permission_frame_after_reply_is_not_answered_twice(acp_installation):
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "permission-replay", "fixture repeated permission")
        assert frames[-1]["content"]["status"] == "success", frames
        assert [frame["permission_reply"] for frame in _wire(work) if "permission_reply" in frame] == [12, 13]


async def test_provider_auth_refusal_uses_host_sign_in_guidance(acp_installation):
    boot, db, work, agent_id = acp_installation
    (work / "auth-required").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "login", "Hello")
        terminal = frames[-1]["content"]
        assert terminal["code"] == terminal["provider_code"] == "auth_error", frames
        assert "running agy as the account that runs the Octopus service" in terminal["message"]
        assert "Authentication required" in terminal["message"]
        assert not [frame for frame in _wire(work) if frame.get("method") == "session/prompt"]
        assert (await db.get_client_submission(sid, "login"))["native_inputs"][0]["state"] == "not_sent"


async def test_generic_rpc_error_preserves_code_without_exposing_structured_credential(acp_installation):
    boot, _, work, agent_id = acp_installation
    (work / "unavailable").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        first = await _turn(address, sid, "unavailable", "Hello", match_request=True)
        second = await _turn(address, sid, "still-unavailable", "Try again", match_request=True)
        outcomes = [frames[-1]["content"] for frames in (first, second)]
        for outcome in outcomes:
            assert outcome["code"] == "preparation_failed" and outcome["provider_code"] == "-32000"
            assert outcome["message"].count("Workspace unavailable") == 1
        assert outcomes[0]["request_id"] != outcomes[1]["request_id"]
        assert outcomes[0]["message"] == outcomes[1]["message"]
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200, exported.text
        messages = exported.json()["messages"]
        assert [row["content"] for row in messages if row["type"] == "result"] == outcomes
        visible = json.dumps([first, second, messages])
        assert "Workspace unavailable" in visible and "Retry from a workspace" in visible
        assert "fixture-opaque-provider-value-391a" not in visible
        assert not any(event.get("method") == "session/prompt" for event in _wire(work))


async def test_acp_answer_selection_keeps_redacting_the_original_stream(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    (work / "credential-split-at-answer").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "split-at-answer", "fixture standard child tools")
        assert frames[-1]["content"]["status"] == "success"
        saved = await db.load_messages(sid)
        assert "fake-fixture-credential" not in json.dumps([frames, saved])
        assert any("Safe suffix." in str(row["content"]) for row in saved)
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == "[redacted]"


@pytest.mark.parametrize("close", [True, False])
@pytest.mark.parametrize(("context", "answer"), [
    ("plain", "Run auth"), ("thinking", "key"), ("late", "Run auth"),
    ("split", "Run [redacted]"),
])
async def test_acp_normal_answer_is_independent_of_close_ack(acp_installation, monkeypatch, close, context, answer):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    if not close:
        (work / "no-close-capability").touch()
    if context in {"late", "split"}:
        seal = AntigravityDriver._seal_answer
        stop = HarnessRun._stop_process

        def selected(driver):
            events = seal(driver)
            (work / "answer-selected").touch()
            return events

        async def wait_for_written_tail(run):
            async with asyncio.timeout(4):
                while not (work / "wrote-answer-tail").exists():
                    await asyncio.sleep(.01)
            await stop(run)

        monkeypatch.setattr(AntigravityDriver, "_seal_answer", selected)
        monkeypatch.setattr(HarnessRun, "_stop_process", wait_for_written_tail)
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "answer-close", f"fixture answer without close: {context}")
        assert frames[-1]["content"]["status"] == "success"
        assert "fixture-across-boundary" not in json.dumps([frames, await db.load_messages(sid)])
        assert (await db.read_session_result(sid, frames[-1]["request_id"])).reply_text() == answer


@pytest.mark.parametrize("child_state", ["running", "idle"])
async def test_acp_root_response_at_eof_requires_child_completion(acp_installation, monkeypatch, child_state):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "root-then-child-eof", f"fixture root response then child EOF {child_state}")
        terminal = frames[-1]
        idle = child_state == "idle"
        assert terminal["content"]["status"] == ("success" if idle else "failed")
        assert terminal["content"]["native_stop_reason"] == "end_turn"
        result = await db.read_session_result(sid, terminal["request_id"])
        assert result.reply_text() == "Root answer preserved."
        cards = [frame for frame in frames if frame.get("task_id") == "eof-child"]
        assert cards[-1]["status"] == ("completed" if idle else "unknown")
        assert cards[-1]["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"
        if not idle:
            thought, = [row for row in await db.load_messages(sid) if row["type"] == "thinking"]
            assert thought["content"] == "Child work about [redacted]"


@pytest.mark.parametrize("stop_reason", ["end_turn", "max_tokens", "max_turn_requests"])
async def test_acp_eof_closes_observations_with_the_last_proved_disposition(acp_installation, monkeypatch, stop_reason):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "child-eof", f"fixture standard child EOF {stop_reason}")
        assert frames[-1]["content"]["status"] == "failed"
        cards = [event for event in frames if event["type"] == "subagent"]
        first, restarted = [event for event in cards if event["task_id"] == "first-child"
                            and event["runtime_metadata"]["record"]["observation"]["observation_status"] == "open"]
        second = next(event for event in cards if event["task_id"] == "second-child")
        assert len({event["card_id"] for event in (first, restarted, second)}) == 3
        assert (first["name"], first["description"]) == ("First work", "Previous assignment")
        assert (restarted["name"], restarted["description"]) == ("ACP child session", "")
        second_status = "completed" if stop_reason == "end_turn" else "failed"
        second_states = [event["status"] for event in frames if event.get("task_id") == "second-child"]
        assert second_states == [second_status, "unknown", second_status]
        for opening, status, reason, title, description in (
            (first, "cancelled", "cancelled", "First work", "Previous assignment"),
            (restarted, "unknown", None, "ACP child session", ""),
            (second, second_status, stop_reason, "Second work", ""),
        ):
            closed, = [event for event in cards if event["card_id"] == opening["card_id"]
                       and event["runtime_metadata"]["record"]["observation"]["observation_status"] == "closed"]
            assert (closed["status"], closed.get("stop_reason")) == (status, reason)
            detail_url = f"/api/sessions/{sid}/native-details/{opening['seq']}"
            response = await client.get(detail_url)
            assert response.status_code == 200, response.text
            detail = response.json()
            child = detail["child"]
            assert child["card_id"] == opening["card_id"]
            assert (child["name"], child["status"], child.get("stop_reason")) == (title, status, reason)
            assert child["description"] == description
            assert [row["content"] for row in detail["messages"]] == (["Still running"] if opening is restarted else [])
            observation = child["runtime_metadata"]["record"]["observation"]
            assert observation["observation_status"] == "closed"


async def test_acp_root_response_waits_for_original_questions_and_follow_up(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "late-questions", "fixture standard child questions after reply")
        assert frames[-1]["content"]["status"] == "success"
        assert any(event["type"] == "tool_patch" and event["content"].get("raw_output") == "Child processed reply"
                   for event in frames)
        assert any(event.get("content") == "Root processed reply" for event in frames)
        responses = [i for i, frame in enumerate(_wire(work)) if frame.get("response") == {"outcome": {"outcome": "cancelled"}}]
        assert len(responses) == 2
        assert max(responses) < next(i for i, frame in enumerate(_wire(work)) if frame.get("method") == "session/close")


async def test_acp_cleared_child_state_does_not_release_normal_completion(acp_installation, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "state-gap", "fixture child loses state after root response")
            prefix = await _events(socket, lambda event: event.get("task_id") == "state-gap-child"
                                   and event.get("status") == "unknown")
            run = managers[0].get_session(sid)._run.backend
            try:
                assert not run._driver.completion_candidate
                assert run.admission_closed_at is None
                assert not any(frame.get("method") == "session/close" for frame in _wire(work))
            finally:
                (work / "release-child-idle").touch()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert all(event["type"] != "result" for event in prefix)
        assert any(event.get("task_id") == "state-gap-child" and event.get("status") == "completed" for event in frames)
        assert frames[-1]["content"]["status"] == "success"


@pytest.mark.parametrize("close", [True, False], ids=["negotiated", "absent"])
async def test_acp_stop_answers_original_requests_while_parent_closes(acp_installation, monkeypatch, close):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, _, work, agent_id = acp_installation
    if not close:
        (work / "no-close-capability").touch()
    async with boot(mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "retirement-requests", "fixture standard retirement requests")
            prefix = await _events(socket, lambda event: event.get("content") == "Ready for retirement")
            await _stop(socket, sid, prefix)
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert terminal["content"]["status"] == "interrupted"
        wire = _wire(work)
        assert [frame["session"] for frame in wire if frame.get("method") == "session/close"] == ([NATIVE_SESSION] if close else [])
        assert [(frame["disposition_request"], frame["disposition"]) for frame in wire if "disposition_request" in frame] == [
            (140, {"outcome": {"outcome": "cancelled"}}), (141, {"action": "cancel"}),
        ]


async def test_acp_eof_records_an_original_response_that_could_not_start(acp_installation, monkeypatch):
    from server.runtime_record_reads import RuntimeRecordError

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append, mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "disconnected-response", "fixture response followed by EOF")
            await _events(socket, lambda event: event.get("task_id") == "disconnected-child")
            run = managers[0].get_session(sid)._run.backend
            assert run is not None
            async with run._write_lock:
                (work / "release-request-before-eof").touch()
                async with asyncio.timeout(5):
                    while run.connection is not None:
                        await asyncio.sleep(.01)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        terminal = frames[-1]["content"]
        assert terminal["status"] == "failed" and terminal["recording_issues"]["native_response_failed_not_written"] == 1
        rows = await db.load_messages(sid, include_terminal_identity=True)
        result, = [row for row in rows if row["type"] == "result"]
        evidence = result["tool_input"]["native_response_evidence"]
        fact, = evidence["current"]
        assert (fact["rpc_id"], fact["session_id"], fact["local_choice"], fact["protocol_action"], fact["delivery"]) == (
            147, "disconnected-child", "cancelled", None, "not_written",
        )
        assert evidence["version"] == 1 and fact["attempt_id"] == result["tool_input"]["attempt_context"]["attempt_id"]
        assert not any(frame.get("response") is not None for frame in _wire(work))
        payload = {"name": "Raw response evidence", "working_dir": str(work), "backend": BACKEND,
                   "typed_transcript": True, "messages": rows}
        copied = await client.post("/api/sessions/import", json=payload)
        assert copied.status_code == 201, copied.text
        copied_id = copied.json()["id"]
        copied_rows = await db.load_messages(copied_id, include_terminal_identity=True)
        copied_terminal, = [row for row in copied_rows if row["type"] == "result"]
        assert copied_terminal["tool_input"]["native_response_evidence"] == evidence

        form = {**fact, "method": "elicitation/create", "local_choice": "unsupported", "delivery": "drained"}
        conflicting = [{**form, "protocol_action": action} for action in ("error", "cancel")]
        other_key = "0" * 64 if fact["rpc_key"] != "0" * 64 else "1" * 64
        conflicting_id = [conflicting[0], {**conflicting[1], "rpc_key": other_key}]
        prior = {"request_id": terminal["request_id"], "attempt_id": "previous-attempt",
                 "replies": [{**reply, "attempt_id": "previous-attempt", "connection_generation": "previous-connection"}
                             for reply in conflicting]}
        for invalid in (
            {**evidence, "current": [{**fact, "attempt_id": "another-attempt"}]},
            {**evidence, "current": [{**fact, "protocol_action": "cancelled"}]},
            {**evidence, "current": conflicting},
            {**evidence, "current": conflicting_id},
            {**evidence, "prior": [prior]},
            {**evidence, "prior": [{**prior, "replies": [prior["replies"][0], {**prior["replies"][1], "rpc_key": other_key}]}]},
        ):
            wrong_inputs = {**result["tool_input"], "native_response_evidence": invalid}
            rejected = await client.post("/api/sessions/import", json={
                **payload, "messages": [{**row, "tool_input": wrong_inputs} if row is result else row for row in rows],
            })
            assert rejected.status_code == 400 and rejected.json()["detail"] == "invalid_runtime_record", rejected.text
            values = (json.dumps(wrong_inputs), copied_id, result["seq"])
            with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
                assert verify_main(reader) == CURRENT_VERSION
                reader.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", values)
                with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                    verify_main(reader)
                reader.rollback()
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?", values)
            try:
                with pytest.raises(RuntimeRecordError):
                    await db.load_messages(copied_id)
                assert (await db.read_session_result(copied_id, terminal["request_id"])).missing == "answer_reference_invalid"
            finally:
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=?",
                                     (json.dumps(result["tool_input"]), copied_id, result["seq"]))

        duplicate_status = '{"status":"success",' + json.dumps(result["content"])[1:]
        with closing(sqlite3.connect(work.parent / "product.sqlite")) as reader:
            reader.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                           (duplicate_status, copied_id, result["seq"]))
            with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
                verify_main(reader)
            reader.rollback()
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                             (duplicate_status, copied_id, result["seq"]))
        try:
            with pytest.raises(RuntimeRecordError):
                await db.get_committed_terminal(copied_id, terminal["request_id"])
            with pytest.raises(RuntimeRecordError):
                await db.load_messages(copied_id)
        finally:
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                                 (json.dumps(result["content"]), copied_id, result["seq"]))


async def test_acp_failed_retirement_closes_cards_before_waiting_on_publication(acp_installation, monkeypatch):
    from server import monitor
    from server.sessions import publication

    metrics, diagnostics = [], []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    publication_entered, release_publication = asyncio.Event(), asyncio.Event()
    force_failure, cleanup_failed = asyncio.Event(), asyncio.Event()
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")

    async def fail_retirement(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            await force_failure.wait()
            raise failure

    def observe_fatal(error, *, diagnostic):
        assert error is failure
        key, detail = diagnostic
        assert key == "OCTOPUS_AGY_ATTEMPT"
        diagnostics.append(json.loads(detail))
        cleanup_failed.set()

    async def block_publication(frame):
        if frame["type"] == "attempt_started":
            # The opening status and submission need their normal capacity.
            # Apply backpressure only to this attempt's stream.
            monkeypatch.setattr(publication, "_MAX_PUBLICATIONS", 1)
        if frame.get("task_id") == "first-child" and not publication_entered.is_set():
            publication_entered.set()
            await release_publication.wait()

    monkeypatch.setattr(HarnessRun, "_stop_process", fail_retirement)
    monkeypatch.setattr(db.health, "fail", observe_fatal)
    async with boot(lambda manager: manager.on_broadcast("slow subscriber", block_publication),
                    mcp=False) as (client, address):
        sid = await _conversation(client, work, agent_id)
        try:
            async with connect(address) as socket:
                await _send(socket, sid, "retirement-with-pending-publication", "fixture standard child EOF")
                started = (await _events(socket, lambda frame: frame["type"] == "attempt_started"
                                         or frame.get("accepted") is False))[-1]
                assert started["type"] == "attempt_started", started
                await asyncio.wait_for(publication_entered.wait(), 4)
                force_failure.set()
                await asyncio.wait_for(cleanup_failed.wait(), 4)
                assert not release_publication.is_set()
                assert not [event for event in metrics if event.kind == "antigravity_attempt"]
                detail, = diagnostics
                assert detail["owner_failed"] and detail["resource_state"] == "failed"
                assert detail["request_id"] == started["request_id"]
                assert detail["attempt_id"] == started["attempt_id"]
                rows = await db.load_messages(sid)
                states = {}
                for row in rows:
                    if row["type"] == "native_subagent":
                        record = row["runtime_metadata"]["record"]
                        states[record["source"]["session_id"]] = record["observation"]
                assert (states["first-child"]["status"], states["first-child"]["observation_status"]) == ("unknown", "closed")
                assert (states["second-child"]["status"], states["second-child"]["observation_status"]) == (
                    "completed", "closed",
                )
        finally:
            force_failure.set()
            release_publication.set()


@pytest.mark.parametrize(
    ("cross_overall", "retirement_fails", "expected"),
    [
        ("never", True, ("idle", 10)),
        ("before_close", False, ("overall", 30)),
        ("before_close", True, ("overall", 30)),
        ("while_retiring", False, ("idle", 10)),
        ("while_retiring", True, ("idle", 10)),
    ],
)
async def test_acp_retirement_preserves_deadline_at_close(
    acp_installation, acp_deadline_clock, monkeypatch, cross_overall, retirement_fails, expected,
):
    from server import monitor

    samples, diagnostics = [], []
    monkeypatch.setattr(monitor, "record", samples.append)
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", 30)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    failed = asyncio.Event()
    original_stop = HarnessRun._stop_process
    stop_on_timeout = owner_runtime.OwnerRuntime._stop_timed_out_attempt
    failure = RuntimeError("Fixture could not confirm original group retirement")
    watchdog = []

    async def stop(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            if cross_overall == "while_retiring":
                assert execution.attempt.clock.closed_at < execution.settlement.overall_deadline
                acp_deadline_clock.offset = execution.settlement.overall_deadline + 1 - time.monotonic()
            if retirement_fails:
                raise failure

    async def close_at_boundary(runtime, active, reason):
        watchdog.append(reason)
        if cross_overall == "before_close":
            acp_deadline_clock.offset = active.settlement.overall_deadline + 1 - time.monotonic()
        await stop_on_timeout(runtime, active, reason)

    def fatal(error, *, diagnostic):
        # The Owner shares a sanitized exception with cross-session waiters.
        assert isinstance(error, RuntimeError) and str(error) == str(failure)
        assert diagnostic[0] == "OCTOPUS_AGY_ATTEMPT"
        diagnostics.append(json.loads(diagnostic[1]))
        failed.set()

    monkeypatch.setattr(HarnessRun, "_stop_process", stop)
    monkeypatch.setattr(owner_runtime.OwnerRuntime, "_stop_timed_out_attempt", close_at_boundary)
    monkeypatch.setattr(db.health, "fail", fatal)
    managers = []
    async with boot(managers.append, mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "idle-with-failed-retirement", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        execution = owner.runtime.current
        acp_deadline_clock.offset = execution.attempt.clock.idle_deadline + 1 - time.monotonic()
        owner.wake()
        def attempts():
            return [event for event in samples if event.kind == "antigravity_attempt" and event.session_id == sid]

        if retirement_fails:
            await asyncio.wait_for(failed.wait(), 4)
            assert not attempts()
            detail, = diagnostics
            assert detail["error_code"] == "turn_timeout" and detail["resource_state"] == "failed"
            assert detail["idle_policy_source"] == "global"
            assert detail["cancel_requested"] is True
            assert detail["terminal_recording"] == "unconfirmed"
            assert await db.get_committed_terminal(sid, execution.request.request_id) is None
            assert any(row["type"] == "text" and row["role"] == "assistant"
                       for row in await db.load_messages(sid))
            with pytest.raises(SessionOwnerUnavailable):
                await manager.start_message(sid, "Later input", client_request_id="after-failed-retirement")
            assert sum(frame.get("method") == "session/prompt" for frame in _wire(work)) == 1
        else:
            frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            outcome = frames[-1]["content"]
            assert outcome["code"] == "turn_timeout"
            assert outcome["watchdog"]["reason"] == expected[0]
            assert outcome["watchdog"]["limit_seconds"] == expected[1]
            assert outcome["watchdog"]["idle_policy_source"] == "global"
            assert outcome["watchdog"]["cancel_requested"] is True
            assert outcome["watchdog"]["retirement"] == "proven"
            snapshot = (await client.get(f"/api/sessions/{sid}")).json()
            saved = next(row["content"] for row in snapshot["messages"] if row["type"] == "result")
            assert saved["watchdog"] == outcome["watchdog"]
            assert saved["recording_integrity"] == outcome["recording_integrity"]
            sample, = attempts()
            detail = sample.detail
            assert detail["resource_state"] == "proven"
        assert watchdog == [("idle", 10)]
        assert (detail["end_reason"], detail["timeout_limit_seconds"]) == expected


async def test_stop_after_watchdog_seals_attempt_preserves_timeout(acp_installation, acp_deadline_clock, monkeypatch):
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    monkeypatch.setattr(settings, "turn_idle_timeout_by_backend", {})
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 2)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    retiring, release = asyncio.Event(), asyncio.Event()
    stop_process = HarnessRun._stop_process

    async def hold_retirement(run):
        if isinstance(run._driver, AntigravityDriver):
            retiring.set()
            await release.wait()
        await stop_process(run)

    monkeypatch.setattr(HarnessRun, "_stop_process", hold_retirement)
    async with boot(managers.append, mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "late-stop", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        execution = owner.runtime.current
        monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 300)
        acp_deadline_clock.offset = execution.attempt.clock.idle_deadline + 1 - time.monotonic()
        owner.wake()
        try:
            await asyncio.wait_for(retiring.wait(), 3)
            assert execution.attempt.clock.closed_at is not None
            assert execution.settlement.outcome is None
            assert await asyncio.wait_for(manager.interrupt(sid), 3)
        finally:
            release.set()
        frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        outcome = frames[-1]["content"]
        assert (outcome["status"], outcome["code"]) == ("failed", "turn_timeout")
        assert outcome["watchdog"]["reason"] == "idle"
        assert (outcome["watchdog"]["limit_seconds"], outcome["watchdog"]["idle_policy_source"]) == (1800, "profile")
        assert outcome["watchdog"]["retirement"] == "proven"
        assert outcome["recovery"]["idle"] == 0
        await manager.await_session_execution(sid)
        assert sum(frame.get("method") == "session/prompt" for frame in _wire(work)) == 1
        assert sum(row["type"] == "result" for row in await db.load_messages(sid)) == 1

        await _send(socket, sid, "after-policy-change", "fixture hold")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta")
        fresh = owner.runtime.current.attempt
        assert fresh.attempt_id != execution.attempt.attempt_id
        acp_deadline_clock.offset = fresh.clock.baseline + 301 - time.monotonic()
        owner.wake()
        frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        assert not any((frame.get("dispatch_state") or {}).get("idle_warning") for frame in frames)
        watchdog = frames[-1]["content"]["watchdog"]
        assert (watchdog["reason"], watchdog["limit_seconds"], watchdog["idle_policy_source"]) == ("idle", 300, "global")


@pytest.mark.parametrize(
    "ending", ["proven", "failed", "owner_cancelled", "stop_proven", "stop_failed", "stop_after_eof"],
)
async def test_acp_deadline_reason_survives_late_eof_and_retirement(
    acp_installation, acp_deadline_clock, monkeypatch, ending,
):
    from server import monitor

    retirement_fails = ending in {"failed", "owner_cancelled", "stop_failed", "stop_after_eof"}
    stop_on_open_attempt = ending in {"stop_proven", "stop_failed"}
    accepted_stop = stop_on_open_attempt or ending == "stop_after_eof"
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    blocked, release, fatal = asyncio.Event(), asyncio.Event(), asyncio.Event()
    diagnostics, samples = [], []
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")

    async def stop(run):
        await original_stop(run)
        if retirement_fails and isinstance(run._driver, AntigravityDriver):
            raise failure

    def observe_fatal(error, *, diagnostic):
        assert error is failure
        key, detail = diagnostic
        assert key == "OCTOPUS_AGY_ATTEMPT"
        diagnostics.append(json.loads(detail))
        fatal.set()

    monkeypatch.setattr(HarnessRun, "_stop_process", stop)
    monkeypatch.setattr(db.health, "fail", observe_fatal)
    monkeypatch.setattr(monitor, "record", samples.append)
    async with boot(managers.append, mcp=False) as (client, address), connect(address) as socket:
        manager = managers[0]
        handle = manager._handle_stream_event

        async def hold_observation(session, attempt, event):
            if event.subagent is not None and event.subagent.task_id == "deadline-child" and not blocked.is_set():
                blocked.set()
                await release.wait()
            return await handle(session, attempt, event)

        monkeypatch.setattr(manager, "_handle_stream_event", hold_observation)
        sid = await _conversation(client, work, agent_id)
        try:
            await _send(socket, sid, "late-acp-eof", "fixture child activity deadline after root")
            await asyncio.wait_for(blocked.wait(), 3)
            owner = manager._session_owners[id(manager.get_session(sid))]
            attempt = owner.runtime.current.attempt
            run = attempt.backend
            driver = run._driver
            async with asyncio.timeout(3):
                while driver._main_stop_reason != "end_turn":
                    await asyncio.sleep(.01)
            acp_deadline_clock.offset = 12
            if not stop_on_open_attempt:
                (work / "finish-activity-fixture").touch()
                async with asyncio.timeout(3):
                    while driver._children.get("deadline-child").foreground_pending:
                        await asyncio.sleep(.01)
                (work / "disconnect-activity-fixture").touch()
                async with asyncio.timeout(3):
                    while run.retirement_state != ("failed" if retirement_fails else "proven"):
                        await asyncio.sleep(.01)
            stopping = None
            if accepted_stop:
                was_closed = attempt.clock.closed_at
                stopping = asyncio.create_task(manager.interrupt(sid))
                async with asyncio.timeout(3):
                    while not owner.stop_waiting:
                        await asyncio.sleep(.01)
                if was_closed is not None:
                    assert attempt.clock.closed_at == was_closed
                else:
                    assert run.native_end_reason == "user_stop"
            assert attempt.clock.idle_expired_at(attempt.clock.closed_at)
            if ending == "owner_cancelled" or accepted_stop:
                owner.task.cancel()
                await asyncio.gather(owner.task, return_exceptions=True)
            if stopping is not None:
                with pytest.raises(SessionOwnerUnavailable):
                    await stopping
        finally:
            release.set()

        if retirement_fails:
            await asyncio.wait_for(fatal.wait(), 4)
            detail, = diagnostics
            assert detail["resource_state"] == "failed"
            assert detail["native_stop_reason"] == "end_turn"
            assert detail["attempt_id"] == attempt.attempt_id
            expected = ("native_retirement_failed", "native_retirement_failed", None) if stop_on_open_attempt else (
                "turn_timeout", "idle", 10
            )
            assert (detail["error_code"], detail["end_reason"], detail["timeout_limit_seconds"]) == expected
        elif stop_on_open_attempt:
            await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 4)
            sample, = [event for event in samples if event.kind == "antigravity_attempt" and event.session_id == sid]
            assert sample.error_code == sample.detail["end_reason"] == "session_owner_failed"
            assert sample.detail["resource_state"] == "proven" and sample.detail["timeout_limit_seconds"] is None
        else:
            frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
            assert frames[-1]["content"]["code"] == "turn_timeout"


@pytest.mark.parametrize("resource_state", ["proven", "failed", "unconfirmed"])
async def test_acp_owner_failure_reports_original_resource_retirement(acp_installation, monkeypatch, resource_state):
    from server import monitor
    from server.sessions import ownership

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    working, release = asyncio.Event(), asyncio.Event()
    boot, db, work, agent_id = acp_installation
    original_stop = HarnessRun._stop_process
    failure = RuntimeError("Fixture could not confirm original group retirement")
    fatal, diagnostics = [], []
    if resource_state == "unconfirmed":
        monkeypatch.setattr(ownership, "_BACKEND_RETIRE_TIMEOUT", 1.5)

    async def gate_retirement(run):
        await original_stop(run)
        if isinstance(run._driver, AntigravityDriver):
            working.set()
            await release.wait()
            if resource_state == "failed":
                raise failure

    monkeypatch.setattr(HarnessRun, "_stop_process", gate_retirement)
    def observe_fatal(error, *, diagnostic):
        fatal.append(error)
        diagnostics.append(json.loads(diagnostic[1]))

    monkeypatch.setattr(db.health, "fail", observe_fatal)
    managers = []
    async with boot(managers.append, mcp=False) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "owner-failure-with-active-acp", "fixture child activity deadline after root")
        frames = await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        started = next(frame for frame in frames if frame["type"] == "attempt_started")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        run = owner.runtime.current.attempt.backend
        async with asyncio.timeout(2):
            while run._driver._main_stop_reason != "end_turn":
                await asyncio.sleep(.01)
        owner.task.cancel()
        try:
            await asyncio.wait_for(working.wait(), 3)
            assert not [event for event in metrics if event.kind == "antigravity_attempt"]
            if resource_state == "proven":
                paused = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert paused["paused"]
                await _events(socket, lambda frame: frame.get("dispatch_state") == paused)
            if resource_state == "unconfirmed":
                await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 3)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.shield(owner.resource_cleanup), 3)
        samples = [event.detail for event in metrics if event.kind == "antigravity_attempt"]
        if resource_state == "proven":
            assert not diagnostics
            detail, = samples
        else:
            assert not samples
            detail, = diagnostics
        assert detail["request_id"] == started["request_id"]
        assert detail["attempt_id"] == started["attempt_id"]
        assert detail["resource_state"] == resource_state and detail["owner_failed"]
        assert detail["native_stop_reason"] == "end_turn"
        if resource_state == "unconfirmed":
            await asyncio.wait_for(run.wait_retirement(), 2)
            assert len(fatal) == 1 and isinstance(fatal[0], TimeoutError)
        else:
            assert fatal == ([failure] if resource_state == "failed" else [])


@pytest.mark.parametrize("proof_finishes", [True, False])
async def test_acp_failed_retirement_joins_matched_input_proof_without_waiting_for_eof(
    acp_peer, monkeypatch, proof_finishes, caplog,
):
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    run.bind_completion_owner()
    observed, release, retiring = asyncio.Event(), asyncio.Event(), asyncio.Event()
    accepted = []
    original_stop = run._stop_process

    async def record(evidence):
        if evidence.state == "accepted":
            observed.set()
            await release.wait()
            accepted.append(evidence)

    async def fail_before_reader_join():
        retiring.set()
        raise RuntimeError("Fixture could not join the original reader")

    run.bind_input_recorder(record)
    monkeypatch.setattr(run, "_stop_process", fail_before_reader_join)
    if not proof_finishes:
        monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture proof before failed retirement", str(work))
            while not run._driver.completion_candidate:
                await asyncio.sleep(0)
            run.retire("user_stop")
            await retiring.wait()
            assert observed.is_set() and not run._stream_closed
            if proof_finishes:
                release.set()
            events = [event async for event in run.stream()]
            assert [proof.stop_reason for proof in accepted] == (["end_turn"] if proof_finishes else [])
            assert run.protocol_issues.get("native_input_recording_failed", 0) == (0 if proof_finishes else 1)
            assert events[-1].error_code == "native_retirement_failed"
            for _ in range(2):
                with pytest.raises(RuntimeError, match="Fixture could not join"):
                    await run.stop()
            assert caplog.text.count("RuntimeError: Fixture could not join the original reader") == 1
            assert run._stdout_task is not None and not run._stdout_task.done()
    finally:
        release.set()
        await original_stop()


@pytest.mark.parametrize("batch_pending,collection_timeout", [(False, False), (True, False), (True, True)])
async def test_acp_failed_retirement_freezes_cards_while_the_pipe_is_still_open(
    acp_peer, monkeypatch, batch_pending, collection_timeout,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    original_stop = run._stop_process
    parsed, release_batch = asyncio.Event(), asyncio.Event()

    async def record(_):
        pass

    async def fail_before_reader_join():
        raise RuntimeError("Fixture could not join the original reader")

    run.bind_tool_context("request", "attempt")
    run.bind_input_recorder(record)
    if collection_timeout:
        monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
    else:
        monkeypatch.setattr(run, "_stop_process", fail_before_reader_join)
    if batch_pending:
        emit = run.emit_event

        async def block_batch_after_body(event):
            await emit(event)
            if event.text_purpose == "child" and event.content == "Before cutoff auth":
                parsed.set()
                await release_batch.wait()

        monkeypatch.setattr(run, "emit_event", block_batch_after_body)
    try:
        async with asyncio.timeout(5):
            await run.start("fixture retirement batch cutoff" if batch_pending else "fixture retirement cutoff", str(work))
            opening = run.stream()
            while (event := await anext(opening)).subagent is None:
                pass
            assert event.subagent.task_id == "before-cutoff" and event.subagent.status == "running"
            if batch_pending:
                await parsed.wait()
            else:
                while (event := await anext(opening)).content != "Reader reached cutoff fixture.":
                    pass
            run.retire("user_stop")
            if collection_timeout:
                await run.wait_retirement()
            else:
                with pytest.raises(RuntimeError, match="could not join the original reader"):
                    await run.wait_retirement()
            while not run._stream_closed:
                await asyncio.sleep(0)
            if not collection_timeout:
                assert run._stdout_task is not None and not run._stdout_task.done()
                first_late_line = run._stdout_line_number + 1
                (work / "release-after-cutoff").touch()
                release_batch.set()
                while run._stdout_line_number < first_late_line + 1:
                    await asyncio.sleep(.01)
            remaining = [event async for event in opening]
            bodies = [event for event in remaining if event.text_purpose == "child"]
            assert [event.content for event in bodies] == (
                ["Before cutoff auth", ". Released."] if batch_pending else ["Before cutoff [redacted]"]
            )
            tool, = [event for event in remaining if event.type == "tool_use"]
            assert tool.tool_name == "Before cutoff tool" and tool.identity_checked
            closure = [event for event in remaining if event.subagent is not None]
            assert [(item.subagent.task_id, item.work_observation.status) for item in closure] == [("before-cutoff", "unknown")]
            failure, = [event for event in remaining if event.error_code == (
                "native_collection_incomplete" if collection_timeout else "native_retirement_failed"
            )]
            assert remaining.index(bodies[0]) < remaining.index(tool) < remaining.index(closure[0]) < remaining.index(failure)
    finally:
        release_batch.set()
        await original_stop()


async def test_acp_retirement_persists_large_escaped_root_fragments_before_the_terminal(acp_peer, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work = acp_peer
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    async def record(_):
        pass

    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(8):
            await run.start("fixture large retirement body", str(work))
            events = [event async for event in run.stream()]
            await run.wait_retirement()
        assert "".join(event.content or "" for event in events if event.type == "text") == (
            "Retained prefix." + "🎋" * 65000 + "🎈" * 65000
        )
        assert [(event.tool_patch or {}).get("raw_output") for event in events if event.type == "tool_patch"] == ["Retained tool output"]
        assert events[-1].type == "result" and not events[-1].is_error
        assert run.protocol_issues == {}
    finally:
        await run.stop()


@pytest.mark.parametrize(("source_length", "kind", "prompt"), [
    (261_830, "text", "fixture one scalar below the saved frame limit"),
    (523_707, "thinking", "fixture one thought below the saved frame limit"),
], ids=["without-preview", "without-truncation-flag"])
async def test_acp_accepts_root_output_by_the_actual_saved_envelope(acp_peer, source_length, kind, prompt):
    work = acp_peer
    (work / "native-root-id").write_text("R" * source_length)
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))

    async def record(_):
        pass

    run.bind_tool_context("request", "attempt")
    run.bind_input_recorder(record)
    try:
        async with asyncio.timeout(8):
            await run.start(prompt, str(work))
            events = [event async for event in run.stream()]
            await run.wait_retirement()
        saved, = [event for event in events if event.type == kind]
        assert saved.content == "🎋"
        assert EVENT_BUFFER_BYTES == 1024 * 1024
        assert EVENT_BUFFER_BYTES - 64 < event_payload_size(saved) <= EVENT_BUFFER_BYTES
        if kind == "text":
            assert event_payload_size(replace(saved, type="text_delta")) > EVENT_BUFFER_BYTES
            assert not any(event.type == "text_delta" for event in events)
            assert events[-1].type == "result" and not events[-1].is_error
        else:
            # The terminal itself repeats the root identity once more than the
            # thinking envelope. The separately accepted thinking survives it.
            truncated = replace(saved, tool_input={**(saved.tool_input or {}), "thinking_truncated": True})
            assert event_payload_size(truncated) > EVENT_BUFFER_BYTES
            assert events[-1].error_code == "native_output_overflow"
            assert events.index(saved) < len(events) - 1
    finally:
        await run.stop()


@pytest.mark.parametrize(("ending", "kind"), [
    ("later", "text"), ("eof", "text"), ("eof", "thinking"), ("freeze", "text"),
], ids=["later", "eof", "thinking-at-eof", "freeze"])
async def test_acp_delayed_single_event_overflow_points_to_the_original_wire_frame(acp_peer, monkeypatch, ending, kind):
    (acp_peer / "native-root-id").write_text("R" * (524_000 if kind == "thinking" else 261_900))
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    run.bind_tool_context("request", "attempt")
    original_position = []
    ready_to_freeze = asyncio.Event()
    handle_line = run._handle_line

    async def record(_):
        pass

    async def observe_frame(line):
        await handle_line(line)
        if '"text": "AccessToken"' in line:
            original_position.append((run.stdout_frame_position.line, len(line.encode())))
        if ending == "freeze" and '"sessionUpdate": "fixture_retirement_boundary"' in line:
            ready_to_freeze.set()
            await asyncio.Future()

    run.bind_input_recorder(record)
    monkeypatch.setattr(run, "_handle_line", observe_frame)
    monkeypatch.setattr(run_module, "_NATIVE_COLLECTION_GRACE", .05)
    try:
        async with asyncio.timeout(8):
            await run.start(f"fixture deferred oversized root {ending} {kind}", str(acp_peer))
            if ending == "freeze":
                await ready_to_freeze.wait()
                run.retire("user_stop")
            events = [event async for event in run.stream()]
            await run.wait_retirement()
        location, = [entry for entry in run.protocol_locations if entry["kind"] == "native_output_overflow"]
        origin, = original_position
        assert location["capacity"] == "single_event"
        assert location["event_bytes"] > location["limit_bytes"] == EVENT_BUFFER_BYTES
        if ending == "freeze":
            assert location["first_collection_error"] == "native_collection_incomplete"
        assert (location["line"], location["wire_bytes"]) == origin
        assert not any(event.type in {"text", "thinking"} for event in events)
        prompt, = [item for item in _wire(acp_peer) if "prompt" in item]
        assert not group_exists(prompt["pid"])
    finally:
        await run.stop()


@pytest.mark.parametrize(("extra", "previous_failure"), [(-1, None), (0, None), (1, None), (1, "native_collection_incomplete")])
async def test_acp_handoff_measures_the_complete_event_at_the_single_event_boundary(extra, previous_failure):
    run = get_harness(BACKEND).create_run(RunConfig(model="fixture", mcp_servers=[]))
    event = HarnessEvent(type="text", content="", answer_group=12345)
    event.content = "A" * (EVENT_BUFFER_BYTES - event_payload_size(event) + extra)
    event.frame_position = NativeFramePosition(line=41, wire_bytes=EVENT_BUFFER_BYTES + 256)
    if previous_failure:
        run.fail_stream(previous_failure, "Fixture earlier collection error")
    await run.emit_event(event)
    await run.stop()
    admitted = [item async for item in run.stream()]
    if extra > 0:
        failure, = admitted
        assert failure.error_code == (previous_failure or "native_output_overflow")
        location, = [item for item in run.protocol_locations if item["kind"] == "native_output_overflow"]
        assert location["capacity"] == "single_event"
        assert location["first_collection_error"] == failure.error_code
        assert location["event_bytes"] == EVENT_BUFFER_BYTES + extra
        assert (location["line"], location["wire_bytes"]) == (41, EVENT_BUFFER_BYTES + 256)
    else:
        assert admitted == [event]
        assert run.protocol_issues == {}
