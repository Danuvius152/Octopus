"""Personal usage through the controlled Claude process and committed WAL snapshot."""
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from server import monitor
from server.config import settings
from server.harness.claude_code import ClaudeDriver
from server.harness.run import HarnessRun
from server.monitor import MetricsStore
from server.routers.sessions import get_submission_status, submit_input
from server.routers.usage import summary
from server.submission_models import ClientSubmissionRequest
from tests.claude_runtime import MODEL, SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.session_runtime import wait_dispatch_idle


@pytest.fixture
async def usage(tmp_path, monkeypatch, claude_runtime):
    manager, _, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "product.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    store = MetricsStore(settings.metrics_db_path)
    await store.initialize()
    monkeypatch.setattr(monitor, "monitor", store)

    async def report():
        await store.drain()
        return await summary({"id": session.user_id}, manager, "UTC", group="model")

    try:
        yield manager, session, store, report
    finally:
        await store.stop()


async def complete(manager, session, receipt):
    assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)


def result(input_id, index, ordinary, read, output, thinking=0):
    # 2.1.358 stream-json fields, with a requested alias and actual provider model.
    part = dict(inputTokens=ordinary, cacheReadInputTokens=read, cacheCreationInputTokens=0,
                outputTokens=output, thinkingTokens=thinking, canonicalModel=MODEL)
    return dict(type="result", subtype="success", session_id=SID, uuid=f"result-{index}",
                user_message_uuid=input_id, user_message_uuids=[input_id], result_index=index,
                num_turns=1, duration_ms=321, duration_api_ms=250, ttft_ms=40,
                usage=dict(input_tokens=ordinary, cache_read_input_tokens=read,
                           cache_creation_input_tokens=0, output_tokens=output),
                model_usage_since_last_result={"haiku": part})


async def test_two_native_increments_never_add_cumulative_or_preview(usage, tmp_path):
    manager, session, store, report = usage
    first = await manager.start_message(session.id, "First")
    a = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    root = result(a, 0, 11803, 0, 2)
    inject(tmp_path, root)
    await complete(manager, session, first)
    second = await manager.start_message(session.id, "Second")
    previous, current = await inputs(tmp_path, 2)
    assert previous["pid"] == current["pid"]
    next_root = result(current["input"]["uuid"], 1, 167, 11648, 73, 70)
    next_root["modelUsage"] = {"haiku": {"inputTokens": 11970, "outputTokens": 75}}
    next_root["written_at"] = datetime.now(UTC).isoformat()
    inject(tmp_path, root, {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
           {"type": "stream_event", "session_id": SID,
                            "event": {"type": "message_delta", "usage": {"output_tokens": 500}}}, next_root)
    await complete(manager, session, second)
    data = await report()
    row = data.overview[1]
    assert row.total_tokens == 11805 + 11888
    assert (row.input_tokens, row.cache_read_tokens, row.output_tokens, row.reasoning_tokens) == (23618, 11648, 75, 70)
    assert (row.turn_ms, row.first_output_ms) == (321, 40)
    speed, = row.speeds
    assert speed.weighted is speed.latest is speed.latest_at is None
    assert row.scopes == ["model_increment"]
    coverage, = row.coverage
    assert (coverage.unit, coverage.observed, coverage.timed) == ("model_item", 2, None)
    assert [(g.label, g.total_tokens) for g in data.groups] == [(MODEL, 23693)]
    assert list(await store.conn.execute_fetchall(
        "SELECT completed_at,total_tokens FROM usage_observations WHERE request_id=? AND unit='result'",
        (second.request_id,))) == [(datetime.fromisoformat(next_root["written_at"]).timestamp(), 11888)]


async def test_invalid_model_label_keeps_both_results_in_one_batch(usage, tmp_path):
    manager, session, store, report = usage
    for index in range(2):
        receipt = await manager.start_message(session.id, f"input {index}")
        current = (await inputs(tmp_path, index + 1))[-1]
        frame = result(current["input"]["uuid"], index, 10, 0, index + 1)
        if index:
            frame["model_usage_since_last_result"]["haiku"]["canonicalModel"] = "broken-\ud800"
        inject(tmp_path, frame)
        await complete(manager, session, receipt)
    data = await report()
    assert data.overview[1].total_tokens == 23
    assert {g.label: g.total_tokens for g in data.groups} == {MODEL: 11, "Unknown model": 12}
    assert not store.health.failed_batches


def child_capture(input_id):
    path = Path(__file__).resolve().parents[1] / "docs/reference/claude-context-compact-2.1.319.json"
    capture = next(item for item in json.loads(path.read_text())["captures"]
                   if item["scenario"] == "forwarded_child_usage")
    frames = [record["frame"] for record in capture["intervals"][0]["records"] if record["direction"] == "server"]
    for frame in frames:
        frame["session_id"] = SID
        if frame.get("user_message_uuid"):
            frame.update(user_message_uuid=input_id, user_message_uuids=[input_id])
    return frames


def child_frames(input_id):
    frames = child_capture(input_id)
    main, notification = [frame for frame in frames if frame["type"] == "result"]
    call = next(frame for frame in frames if frame["type"] == "assistant" and frame.get("user_message_uuid"))
    return call, next(f for f in frames if f.get("subtype") == "task_started"), main, notification


@pytest.mark.parametrize("same_message", [True, False])
async def test_agent_call_in_later_block_of_bound_message(usage, tmp_path, same_message):
    # Claude Code 2.1.358 sends input UUIDs on the first assistant block only.
    manager, session, store, report = usage
    first = await manager.start_message(session.id, "First")
    inject(tmp_path, result((await inputs(tmp_path, 1))[0]["input"]["uuid"], 0, 13964, 0, 2))
    await complete(manager, session, first)
    second = await manager.start_message(session.id, "Start background Agent")
    previous, current = await inputs(tmp_path, 2)
    assert previous["pid"] == current["pid"]
    input_id = current["input"]["uuid"]
    call, start, _, notice = child_frames(input_id)
    first_block = dict(call, uuid="thinking", message=dict(call["message"], id="response",
                       content=[{"type": "thinking", "thinking": "Working"}]))
    del call["user_message_uuid"], call["user_message_uuids"]
    call["message"]["id"] = "response" if same_message else "different"
    root = result(input_id, 1, 619, 28032, 168, 50)
    root["subagent_stats"] = {"started_in_background": 1}
    extra = result(input_id, 2, 8170, 14464, 1236, 578)
    del extra["user_message_uuid"], extra["user_message_uuids"]
    extra["origin"] = notice["origin"]
    extra["usage"].update(input_tokens=1183, output_tokens=2)
    inject(tmp_path, first_block, call, start, root, extra, extra)
    await complete(manager, session, second)
    await manager.stop_all_held_processes()
    row = (await report()).overview[1]
    # The notification includes its 15,649-token main loop and 8,221 child tokens.
    assert row.total_tokens == (66655 if same_message else 42785)
    assert row.scopes == (["model_increment"] if same_message else ["main_only", "model_increment"])
    assert dict(await store.conn.execute_fetchall(
        "SELECT request_id, SUM(total_tokens) FROM usage_observations GROUP BY request_id"
    )) == {first.request_id: 13966, second.request_id: 52689 if same_message else 28819}


@pytest.mark.parametrize(("mode", "expected"), [("linked", 108), ("unlinked", 81), ("main", 54),
                                                ("before_b", 81), ("after_b", 81)])
async def test_captured_child_and_notification_intervals(usage, tmp_path, mode, expected):
    manager, session, store, report = usage
    first = await manager.start_message(session.id, "Run Agent")
    call, start, main, notification = child_frames((await inputs(tmp_path, 1))[0]["input"]["uuid"])
    if mode == "main":
        del main["model_usage_since_last_result"]
    if mode == "unlinked":
        del notification["origin"]["runId"]
    isolated = mode not in ("before_b", "after_b")
    inject(tmp_path, call, start, main, *([notification, notification] if isolated else []))
    await complete(manager, session, first)
    if isolated:
        await manager.stop_all_held_processes()
    if mode == "main":
        initial = (await report()).overview[1]
        assert (initial.total_tokens, initial.cache_pct, initial.scopes) == (1386, 50, ["main_only"])
    second = await manager.start_message(session.id, "Follow-up")
    b = (await inputs(tmp_path, 2))[1]["input"]["uuid"]
    root = result(b, 0 if isolated else 2 if mode == "before_b" else 1, 8, 0, 2)
    if isolated:
        inject(tmp_path, root)
    else:
        root["model_usage_since_last_result"]["haiku"]["outputTokens"] = 29
        if mode == "before_b":
            inject(tmp_path, notification, notification, root)
        else:
            notification["result_index"] = 2
            inject(tmp_path, root, notification)
    await complete(manager, session, second)
    await manager.stop_all_held_processes()
    row = (await report()).overview[1]
    assert row.output_tokens == expected + 2
    assert row.turn_ms == 321
    if not isolated:
        assert row.scopes == ["main_only", "model_increment"]
    assert list(await store.conn.execute_fetchall(
        "SELECT request_id, SUM(output_tokens) FROM usage_observations GROUP BY request_id ORDER BY MIN(completed_at)"
    )) == [(first.request_id, expected), (second.request_id, 2)]
    if mode == "main":
        assert row.scopes == ["main_only", "model_increment"]
        assert row.total_tokens == 1386 + 10


@pytest.mark.parametrize("original_main_only", [True, False])
async def test_cold_replay_cannot_change_the_scope_or_add_another_model(usage, tmp_path, original_main_only):
    manager, session, store, report = usage
    for i, main_only in enumerate((original_main_only, not original_main_only), 1):
        receipt = await manager.start_message(session.id, "Resume")
        wire = await inputs(tmp_path, i)
        root = result(wire[-1]["input"]["uuid"], 0, 8, 0, 2)
        parts = root["model_usage_since_last_result"]
        if main_only:
            del root["model_usage_since_last_result"]
        else:
            del root["duration_ms"], root["ttft_ms"]
            parts["alias"] = parts["haiku"]
            parts["second"] = dict(parts["haiku"], canonicalModel="claude-haiku-5-5")
        inject(tmp_path, root)
        await complete(manager, session, receipt)
        await manager.stop_all_held_processes()
        if i == 1:
            original = receipt.request_id
            await store.drain()
    assert wire[0]["pid"] != wire[1]["pid"]
    data = await report()
    assert data.overview[1].total_tokens == (10 if original_main_only else 20)
    assert data.overview[1].coverage[0].observed == (1 if original_main_only else 2)
    assert list(await store.conn.execute_fetchall(
        "SELECT DISTINCT request_id FROM usage_observations")) == [(original,)]
    if not original_main_only:
        rows = await store.conn.execute_fetchall("SELECT model, source_identity FROM usage_observations")
        assert len(rows) == 2 and all(model in identity for model, identity in rows)
        assert data.overview[1].turn_ms is None


async def test_only_turn_timing_does_not_create_token_or_speed_coverage(usage, tmp_path):
    manager, session, _, report = usage
    request = await manager.start_message(session.id, "Clock")
    frame = result((await inputs(tmp_path, 1))[0]["input"]["uuid"], 0, 8, 0, 2)
    del frame["usage"], frame["model_usage_since_last_result"]
    inject(tmp_path, frame)
    await complete(manager, session, request)
    row = (await report()).overview[1]
    assert (row.status, row.turn_ms, row.total_tokens, row.coverage, row.speeds) == ("partial", 321, None, [], [])


@pytest.mark.parametrize("increment", [True, False])
@pytest.mark.parametrize("split", [True, False])
async def test_cache_creation_ttl_and_actual_model(usage, tmp_path, increment, split):
    manager, session, _, report = usage
    first = await manager.start_message(session.id, "Usage")
    a = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    call, _, main, _ = child_frames(a)
    model = "claude-opus-4-6"
    call["message"].update(model=model, content=[])
    main["usage"].pop("cache_creation")
    if split:
        main["usage"]["cache_creation"] = dict(ephemeral_5m_input_tokens=400, ephemeral_1h_input_tokens=44)
    if increment:
        part = dict(canonicalModel=model, inputTokens=222, cacheReadInputTokens=666,
                    cacheCreationInputTokens=444, outputTokens=54, thinkingTokens=20)
        if split:
            part.update(cacheCreationEphemeral5mInputTokens=400, cacheCreationEphemeral1hInputTokens=44)
        main["model_usage_since_last_result"] = {"haiku": part}
    else:
        del main["model_usage_since_last_result"]
    inject(tmp_path, call, main)
    await complete(manager, session, first)
    row, = (await report()).groups
    assert (row.label, row.total_tokens, row.cache_pct, row.cache_write_tokens) == (model, 1386, 50, 444)
    assert row.usd == ("0.005733000" if split else None)
    assert row.coverage[0].priced == int(split)
    if not split:
        assert row.unpriced_reasons == ["Cache write durations not recorded"]


async def test_untracked_background_cannot_spill_into_next_root(usage, tmp_path):
    manager, session, _, report = usage
    first = await manager.start_message(session.id, "No native run evidence")
    _, _, main, notice = child_frames((await inputs(tmp_path, 1))[0]["input"]["uuid"])
    inject(tmp_path, main)
    await complete(manager, session, first)
    second = await manager.start_message(session.id, "Overlapping")
    b = (await inputs(tmp_path, 2))[1]["input"]["uuid"]
    root = result(b, 1, 8, 0, 2)
    root["model_usage_since_last_result"]["haiku"]["outputTokens"] = 29
    inject(tmp_path, root, dict(notice, result_index=2))
    await complete(manager, session, second)
    await manager.stop_all_held_processes()
    row = (await report()).overview[1]
    assert (row.output_tokens, row.scopes) == (83, ["main_only", "model_increment"])


@pytest.mark.parametrize("evidence", ["bound", "unbound", "unmatched", "incomplete", "standard"])
async def test_multi_model_billing_needs_proof_of_which_item_covers_fast_main(usage, tmp_path, evidence):
    manager, session, _, report = usage
    request = await manager.start_message(session.id, "Fast")
    call, start, main, _ = child_frames((await inputs(tmp_path, 1))[0]["input"]["uuid"])
    main["usage"]["speed"] = "standard" if evidence == "standard" else "fast"
    call["message"]["model"] = "claude-opus-4-6"
    if evidence in ("unbound", "standard"):
        del call["user_message_uuid"], call["user_message_uuids"]
    elif evidence == "unmatched":
        call["message"]["model"] = "unknown-provider-model"
    elif evidence == "incomplete":
        # The bound Haiku item cannot contain the main loop's full counts.
        call["message"]["model"] = "claude-haiku-5-5"
    main["model_usage_since_last_result"] = {
        "opus": dict(canonicalModel="claude-opus-4-6", inputTokens=222, cacheReadInputTokens=666,
                     cacheCreationInputTokens=444, outputTokens=54, cacheCreationEphemeral5mInputTokens=400,
                     cacheCreationEphemeral1hInputTokens=44),
        "haiku": dict(canonicalModel="claude-haiku-5-5", inputTokens=13, cacheReadInputTokens=10,
                      cacheCreationInputTokens=0, outputTokens=2),
    }
    inject(tmp_path, call, start, main)
    await complete(manager, session, request)
    data = await report()
    root, child = data.groups
    row = data.overview[1]
    assert (root.total_tokens, child.total_tokens, row.total_tokens) == (1386, 25, 1411)
    if evidence == "standard":
        assert (row.usd, row.standard_usd, row.coverage[0].priced) == ("0.005735400", "0.005735400", 2)
    elif evidence == "bound":
        assert root.usd is None
        assert root.unpriced_reasons == ["Service tier absent from the local price catalog at collection time"]
        assert (child.label, child.usd, child.standard_usd) == ("claude-haiku-5-5", "0.000002400", "0.000002400")
        assert row.coverage[0].priced == 1
    else:
        assert root.usd is child.usd is row.usd is row.standard_usd is None
        assert (row.coverage[0].observed, row.coverage[0].priced) == (2, 0)
        for reading in (root, child, row):
            assert reading.unpriced_reasons == ["Could not determine which model used the service tier"]


async def test_combined_model_with_fast_root_has_no_proven_common_price(usage, tmp_path):
    manager, session, _, report = usage
    request = await manager.start_message(session.id, "Fast root with child")
    root = result((await inputs(tmp_path, 1))[0]["input"]["uuid"], 0, 13, 10, 2)
    root["usage"]["speed"] = "fast"
    root["model_usage_since_last_result"]["haiku"].update(canonicalModel="claude-haiku-5-5", outputTokens=21)
    inject(tmp_path, root)
    await complete(manager, session, request)
    row, = (await report()).groups
    assert (row.total_tokens, row.usd, row.standard_usd) == (44, None, None)


async def test_matching_root_can_supply_missing_ttl_and_reasoning_for_one_model(usage, tmp_path):
    manager, session, _, report = usage
    request = await manager.start_message(session.id, "One model")
    root = result((await inputs(tmp_path, 1))[0]["input"]["uuid"], 0, 222, 666, 54)
    root["usage"].update(cache_creation_input_tokens=444, output_tokens_details={"thinking_tokens": 15},
                         cache_creation={"ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": 44})
    item = root["model_usage_since_last_result"]["haiku"]
    del item["thinkingTokens"]
    item.update(canonicalModel="claude-opus-4-6", cacheCreationInputTokens=444)
    inject(tmp_path, root)
    await complete(manager, session, request)
    row, = (await report()).groups
    assert (row.usd, row.standard_usd, row.reasoning_tokens) == ("0.005733000", "0.005733000", 15)


@pytest.mark.parametrize("old_index", [0, 7])
async def test_unbound_history_and_invalid_session_do_not_claim_current_measurement(usage, tmp_path, old_index):
    manager, session, _, report = usage
    first = await manager.start_message(session.id, "First")
    a = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    root = result(a, 0, 8, 0, 2)
    inject(tmp_path, dict(root, session_id="other-session"), dict(root, parent_tool_use_id="child"),
           result("old-input", old_index, 100, 20, 40), root)
    await complete(manager, session, first)
    row = (await report()).overview[1]
    assert (row.total_tokens, row.scopes, row.turn_ms) == (10, ["model_increment"], 321)


@pytest.mark.parametrize("arrival", ["missing_start", "late_start", "late_call", "late_both", "late_child",
                                     "unlabelled_call", "unlabelled_after_write"])
async def test_unresolved_agent_call_outlives_the_opening_input(usage, tmp_path, monkeypatch, arrival):
    manager, session, store, report = usage
    first = await manager.start_message(session.id, "Start a child")
    call, start, main, notification = child_frames((await inputs(tmp_path, 1))[0]["input"]["uuid"])
    del main["subagent_stats"]
    if arrival.startswith("unlabelled"):
        del call["user_message_uuid"], call["user_message_uuids"]
    early = [call] if arrival in ("missing_start", "late_start", "unlabelled_call") else []
    late = [] if early else [call]
    if arrival in ("late_start", "late_both"):
        late.append(start)
    if arrival == "late_child":
        call["parent_tool_use_id"] = "earlier-agent"
        call["message"]["content"] = [{"type": "text", "text": "Completed previous child"}]
    inject(tmp_path, *early, main)
    await complete(manager, session, first)
    second = await manager.start_message(session.id, "Continue")
    previous, current = await inputs(tmp_path, 2)
    assert previous["pid"] == current["pid"]
    root = result(current["input"]["uuid"], 1, 8, 0, 2)
    root["model_usage_since_last_result"]["haiku"]["outputTokens"] = 29
    owner = manager._session_owners[id(session)]
    changes = []
    read = HarnessRun._handle_line

    async def observe(run, line):
        if json.loads(line).get("uuid") not in {frame["uuid"] for frame in late}:
            return await read(run, line)
        clock = owner.runtime.current.attempt.clock
        before = clock.baseline
        await read(run, line)
        changes.append(clock.baseline - before)

    monkeypatch.setattr(HarnessRun, "_handle_line", observe)
    inject(tmp_path, *late, root, dict(notification, result_index=2))
    await complete(manager, session, second)
    await manager.stop_all_held_processes()
    if arrival != "unlabelled_after_write":
        assert changes == [0] * len(late)
    row = (await report()).overview[1]
    assert (row.output_tokens, row.scopes) == (83, ["main_only", "model_increment"])
    assert dict(await store.conn.execute_fetchall(
        "SELECT request_id, SUM(output_tokens) FROM usage_observations GROUP BY request_id"
    )) == {first.request_id: 81, second.request_id: 2}


async def observe_between_inputs(tmp_path, monkeypatch, *frames):
    # Wait for the driver to consume the last frame before even submitting B.
    received = asyncio.Event()
    observations = []
    receive = ClaudeDriver.receive_frame

    def capture(driver, io, obj, **kwargs):
        out = receive(driver, io, obj, **kwargs)
        if obj.get("uuid") == frames[0]["uuid"]:
            observations.append(out)
        if obj.get("uuid") == frames[-1]["uuid"]:
            received.set()
        return out

    with monkeypatch.context() as patch:
        patch.setattr(ClaudeDriver, "receive_frame", capture)
        inject(tmp_path, *frames)
        await asyncio.wait_for(received.wait(), 3)
    out, = observations
    return out


@pytest.mark.parametrize("mode", ["replay", "during_b", "foreground", "foreground_patch", "foreground_late",
                                   "foreground_running", "waiting", "foreground_late_run", "foreground_progress_run",
                                   "foreground_conflict", "background_late_run", "background_late_waiting",
                                   "foreground_late_tool", "background_late_tool"])
async def test_task_settlement_across_three_inputs(usage, tmp_path, monkeypatch, mode):
    manager, session, _, _ = usage
    first = await manager.start_message(session.id, "Start child")
    wire, = await inputs(tmp_path, 1)
    frames = child_capture(wire["input"]["uuid"])
    root, notice = [frame for frame in frames if frame["type"] == "result"]
    terminal = next(frame for frame in frames if frame.get("subtype") == "task_notification")
    foreground = mode.startswith("foreground")
    settled = mode in ("replay", "during_b", "background_late_run", "background_late_tool")
    start = next(frame for frame in frames if frame.get("subtype") == "task_started")
    if foreground:
        start["is_backgrounded"] = False
        root["subagent_stats"]["started_in_background"] = 0
    # Exercise the captured child response and both forms of terminal update.
    initial = [f for f in frames[:frames.index(root)] if f["type"] == "assistant"
               or f.get("subtype") in ("task_started", "task_updated", "task_notification")]
    if mode == "foreground_patch":
        initial.remove(terminal)
    if mode == "foreground_late":
        response = next(f for f in initial if f.get("agent_id"))
        initial.remove(response)
        initial.append(response)
    if mode == "foreground_running":
        initial = [f for f in initial if f.get("subtype") not in ("task_updated", "task_notification")]
    if mode in ("foreground_late_run", "foreground_progress_run", "background_late_run", "background_late_waiting"):
        del start["run_id"]
        if mode == "foreground_progress_run":
            initial.insert(initial.index(start) + 1, dict(terminal, subtype="task_progress", status="running",
                                                         uuid="first-run"))
            for f in initial:
                if f.get("subtype") in ("task_updated", "task_notification"):
                    del f["run_id"]
    if mode == "foreground_conflict":
        initial = [f for f in initial if f.get("subtype") != "task_updated"]
        terminal["run_id"] = "different-run"
    if mode.endswith("_late_tool"):
        # The status patch completes the task before the notification fills
        # in the spawning tool. The written input already proves the start.
        del start["tool_use_id"]
        start["user_message_uuid"] = wire["input"]["uuid"]
    inject(tmp_path, *initial, root)
    await complete(manager, session, first)
    if settled:
        out = await observe_between_inputs(tmp_path, monkeypatch, notice)
        assert out.observations[0].identity[0] == first.request_id
    if mode == "replay":
        replay = await observe_between_inputs(tmp_path, monkeypatch, terminal)
        assert not replay.activity and replay.observations[0].identity[0] == first.request_id

    pending = mode in ("foreground_running", "waiting", "foreground_conflict", "background_late_waiting")
    await check_following_inputs(usage, tmp_path, wire, first, settled=settled, pending=pending,
                                 replay=terminal if mode == "during_b" else None)


async def check_following_inputs(usage, tmp_path, wire, first, *, settled, pending, replay=None):
    manager, session, store, report = usage
    outputs = {first.request_id: 108 if settled else 81}
    for turn in (1, 2):
        receipt = await manager.start_message(session.id, "Continue")
        current = (await inputs(tmp_path, turn + 1))[-1]
        assert current["pid"] == wire["pid"]
        following = result(current["input"]["uuid"], turn + int(settled), 8, 0, 2)
        following["model_usage_since_last_result"]["haiku"]["outputTokens"] = 4
        inject(tmp_path, *([replay] if replay and turn == 1 else []), following)
        await complete(manager, session, receipt)
        outputs[receipt.request_id] = 2 if pending else 4
    row = (await report()).overview[1]
    assert dict(await store.conn.execute_fetchall(
        "SELECT request_id, SUM(output_tokens) FROM usage_observations GROUP BY request_id"
    )) == outputs
    assert row.scopes == (["main_only", "model_increment"] if pending else ["model_increment"])


@pytest.mark.parametrize("mode", ["foreground", "before_notice", "after_notice", "other_tool", "other_task", "other_run",
                                   "task_only_replay", "task_only_unknown"])
async def test_task_replay_after_summary_eviction(usage, tmp_path, monkeypatch, mode):
    manager, session, _, _ = usage
    monkeypatch.setattr("server.harness.claude_code._MAX_TRACKED_TASKS", 1)
    first = await manager.start_message(session.id, "Two tasks")
    wire, = await inputs(tmp_path, 1)
    a = wire["input"]["uuid"]
    call, start, main, notice = child_frames(a)
    background = mode in ("before_notice", "after_notice")
    if not background:
        del start["run_id"]
        start["is_backgrounded"] = False
        main["subagent_stats"]["started_in_background"] = 0
    done = dict(type="system", subtype="task_notification", session_id=SID, uuid="first-done", status="completed",
                task_id=start["task_id"], tool_use_id=start["tool_use_id"])
    if mode.startswith("task_only"):
        del done["tool_use_id"]
    # Evict the summary while the parser still retains the original input's sources.
    second_start = dict(type="system", subtype="task_started", session_id=SID, uuid="second-start",
                        user_message_uuid=a, task_id="second", tool_use_id="second-tool", is_backgrounded=False)
    second_done = dict(done, uuid="second-done", task_id="second", tool_use_id="second-tool")
    inject(tmp_path, call, start, done, second_start, second_done, main)
    await complete(manager, session, first)
    if mode == "after_notice":
        await observe_between_inputs(tmp_path, monkeypatch, notice)
    conflict = mode.startswith("other_") or mode == "task_only_unknown"
    if mode == "task_only_unknown":
        done = dict(done, uuid="other-progress", subtype="task_progress", status="running")
    elif conflict:
        done = dict(done, uuid="new-progress", subtype="task_progress", status="running", user_message_uuid=a)
        done[{"other_tool": "tool_use_id", "other_task": "task_id", "other_run": "run_id"}[mode]] = "other"
    out = await observe_between_inputs(tmp_path, monkeypatch, done)
    assert not out.activity and out.observations[0].identity[0] == first.request_id
    if mode == "before_notice":
        await observe_between_inputs(tmp_path, monkeypatch, notice)
    await check_following_inputs(usage, tmp_path, wire, first, settled=background, pending=conflict)


@pytest.mark.parametrize("mode", ["uncovered", "replay", "fallback", "covered", "unlabelled", "covered_unlabelled"])
async def test_child_output_between_inputs_belongs_to_the_native_result_interval(usage, tmp_path, monkeypatch, mode):
    manager, session, store, report = usage
    first = await manager.start_message(session.id, "First")
    a = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    call, start, main, notification = child_frames(a)
    clock = manager._session_owners[id(session)].runtime.current.attempt.clock
    covered = mode in ("covered", "covered_unlabelled")
    if not covered:
        del main["subagent_stats"]
    if mode == "fallback":
        del main["model_usage_since_last_result"]
    inject(tmp_path, *([call, start] if covered else []), main)
    await complete(manager, session, first)
    baseline = clock.baseline

    child = dict(type="assistant", session_id=SID, uuid="between-inputs", user_message_uuid=a,
                 parent_tool_use_id=start["tool_use_id"], agent_id=start["task_id"],
                 message=dict(model=MODEL, id="late", content=[dict(type="text", text="Previous child")]))
    if mode.endswith("unlabelled"):
        # The forwarded follow-up in the capture has neither an input UUID nor a parent tool.
        del child["user_message_uuid"], child["agent_id"]
        child["parent_tool_use_id"] = None
    frames = [child]
    if mode == "replay":
        frames.append(main)
    if covered:
        frames.append(notification)
    out = await observe_between_inputs(tmp_path, monkeypatch, *frames)
    assert clock.baseline == baseline
    if not mode.endswith("unlabelled"):
        assert not out.activity and not out.end_of_stream
        assert out.observations[0].identity[0] == first.request_id

    second = await manager.start_message(session.id, "Continue")
    previous, current = await inputs(tmp_path, 2)
    assert previous["pid"] == current["pid"]
    root = result(current["input"]["uuid"], 2 if covered else 1, 8, 0, 2)
    if not covered:
        root["model_usage_since_last_result"]["haiku"]["outputTokens"] = 29
    inject(tmp_path, root, *([] if covered else [dict(notification, result_index=2)]))
    await complete(manager, session, second)
    await manager.stop_all_held_processes()
    first_output = 108 if covered else 54 if mode == "fallback" else 81
    assert (await report()).overview[1].output_tokens == first_output + 2
    rows = await store.conn.execute_fetchall(
        "SELECT request_id, SUM(output_tokens), scope FROM usage_observations WHERE unit='result' GROUP BY request_id, scope"
    )
    assert sorted(rows) == sorted([
        (first.request_id, first_output, "main_only" if mode == "fallback" else "model_increment"),
        (second.request_id, 2, "model_increment" if covered else "main_only"),
    ])


@pytest.mark.parametrize(("clue", "order"), [
    ("progress", "before_root"), ("assistant", "before_root"),
    ("progress", "before_notice"), ("assistant", "before_notice"),
    ("progress", "own_notice"), ("assistant", "own_notice"),
    ("competing_start", "before_notice"), ("progress", "no_start"),
])
async def test_notification_only_releases_its_own_child(usage, tmp_path, monkeypatch, clue, order):
    manager, session, store, report = usage
    first = await manager.start_message(session.id, "Two children")
    a = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    clock = manager._session_owners[id(session)].runtime.current.attempt.clock
    call, start, main, notice = child_frames(a)
    other = dict(type="system", subtype="task_progress", uuid="progress-y", session_id=SID,
                 user_message_uuid=a, task_id="task-y", run_id="run-y", tool_use_id="tool-y", status="running")
    response = dict(type="assistant", uuid="response-y", session_id=SID, user_message_uuid=a,
                    parent_tool_use_id="tool-y", agent_id="task-y",
                    message=dict(model=MODEL, id="message-y", content=[dict(type="text", text="Still running")]))
    evidence = other if clue == "progress" else response
    if clue == "competing_start":
        # Reused task and tool aliases cannot prove this competing run's owner.
        evidence = dict(start, uuid="start-y", run_id="run-y")
    early = order == "before_root"
    inject(tmp_path, call, start, *([evidence] if early else []), main)
    await complete(manager, session, first)
    baseline = clock.baseline
    frames = [notice] if early else [evidence, notice]
    resolved = order == "own_notice"
    if resolved:
        frames.append(dict(other, subtype="task_started", uuid="start-y", is_backgrounded=True))
    if resolved or order == "no_start":
        frames.append(dict(notice, uuid="notice-y", result_index=2, origin=dict(notice["origin"], runId="run-y")))
    out = await observe_between_inputs(tmp_path, monkeypatch, *frames)
    assert not out.activity and not out.end_of_stream
    if clue == "competing_start":
        assert not out.observations
    else:
        assert out.observations[0].identity[0] == first.request_id
    assert clock.baseline == baseline
    second = await manager.start_message(session.id, "Continue")
    previous, current = await inputs(tmp_path, 2)
    assert previous["pid"] == current["pid"]
    root = result(current["input"]["uuid"], 3 if resolved or order == "no_start" else 2, 8, 0, 2)
    if not resolved:
        root["model_usage_since_last_result"]["haiku"]["outputTokens"] = 29
    inject(tmp_path, root)
    await complete(manager, session, second)
    await manager.stop_all_held_processes()
    # An unbound competitor also prevents attributing X's complete delta.
    expected = 81 if clue == "competing_start" else 135 if resolved else 108
    assert (await report()).overview[1].output_tokens == expected + 2
    rows = await store.conn.execute_fetchall(
        "SELECT request_id, SUM(output_tokens), scope FROM usage_observations WHERE unit='result' GROUP BY request_id, scope"
    )
    assert sorted(rows) == sorted([(first.request_id, expected, "model_increment"),
                                   (second.request_id, 2, "model_increment" if resolved else "main_only")])


@pytest.mark.parametrize("first_clue", ["task_started", "child_output"])
async def test_unrouted_child_work_on_reused_connection_precludes_broad_counts(usage, tmp_path, first_clue):
    manager, session, _, report = usage
    first = await manager.start_message(session.id, "Start")
    _, start, main, _ = child_frames((await inputs(tmp_path, 1))[0]["input"]["uuid"])
    del main["subagent_stats"]
    inject(tmp_path, main)
    await complete(manager, session, first)
    second = await manager.start_message(session.id, "Continue")
    current = (await inputs(tmp_path, 2))[1]["input"]["uuid"]
    root = result(current, 1, 8, 0, 2)
    root["model_usage_since_last_result"]["haiku"]["outputTokens"] = 29
    child = dict(type="assistant", session_id=SID, uuid="child-output", parent_tool_use_id=start["tool_use_id"],
                 agent_id=start["task_id"], message=dict(model=MODEL, id="late", content=[dict(type="text", text="child")]))
    inject(tmp_path, start if first_clue == "task_started" else child, root)
    await complete(manager, session, second)
    row = (await report()).overview[1]
    assert (row.output_tokens, row.scopes) == (83, ["main_only", "model_increment"])


@pytest.mark.parametrize("damage", ["gap", "reset", "conflict", "partial", "unknown_origin", "ambiguous_model"])
async def test_only_bound_main_survives_uncertain_range(usage, tmp_path, damage):
    manager, session, _, report = usage
    first = await manager.start_message(session.id, "Original")
    a = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    inject(tmp_path, result(a, 0, 2, 0, 1))
    await complete(manager, session, first)
    second = await manager.start_message(session.id, "Next")
    b = (await inputs(tmp_path, 2))[1]["input"]["uuid"]
    root = result(b, 1, 8, 0, 2)
    parts = root["model_usage_since_last_result"]
    if damage == "gap":
        root["result_index"] = 4
    elif damage == "reset":
        root["result_index"] = 0
    elif damage == "conflict":
        parts["same"] = dict(parts["haiku"], outputTokens=77)
    elif damage == "partial":
        parts["haiku"]["inputTokens"] = False
    elif damage == "unknown_origin":
        root["origin"] = {"kind": "other"}
    else:
        parts["haiku"]["canonicalModel"] = "haiku"
    inject(tmp_path, root)
    await complete(manager, session, second)
    row = (await report()).overview[1]
    if damage == "unknown_origin":
        assert (row.total_tokens, row.scopes) == (3, ["model_increment"])
    else:
        assert (row.total_tokens, row.scopes) == (13, ["main_only", "model_increment"])


async def test_eof_cold_resume_and_fork_do_not_replay_usage(usage, tmp_path):
    manager, session, store, report = usage
    first = await manager.start_message(session.id, "First")
    a = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    root = result(a, 0, 8, 0, 2)
    inject(tmp_path, root)
    await complete(manager, session, first)

    resumed = await manager.start_message(session.id, "Interrupted")
    b = (await inputs(tmp_path, 2))[1]["input"]["uuid"]
    call, start, _, notification = child_frames(b)
    inject(tmp_path, call, start, {"__close_stdout": True})
    _, old, new = await inputs(tmp_path, 3)
    assert old["pid"] != new["pid"] and "--resume" in new["argv"]
    assert "Check existing files and tool outcomes" in new["input"]["message"]["content"]
    assert (await report()).overview[1].total_tokens == 10
    current = result(new["input"]["uuid"], 0, 13, 0, 3)
    current["uuid"] = "after-eof"
    inject(tmp_path, root, notification, current)
    await complete(manager, session, resumed)
    await manager.stop_all_held_processes()
    assert (await report()).overview[1].total_tokens == 26
    history = await manager.db.load_messages(session.id)
    rewind = next(m["seq"] for m in history if m["content"] == "Interrupted")
    fork = await manager.fork_session(session.id, rewind, user_id=session.user_id)
    assert fork.fork_needs_replay and await manager.db.load_messages(fork.id)
    assert (await report()).overview[1].total_tokens == 26
    assert dict(await store.conn.execute_fetchall(
        "SELECT request_id, SUM(total_tokens) FROM usage_observations GROUP BY request_id"
    )) == {first.request_id: 10, resumed.request_id: 16}


async def test_failed_root_keeps_consumption_but_crash_reset_does_not(usage, tmp_path):
    manager, session, _, report = usage
    for i in (1, 2):
        request = await manager.start_message(session.id, "Failed")
        a = (await inputs(tmp_path, i))[-1]["input"]["uuid"]
        frame = result(a, 0, 8, 0, 2)
        frame.update(uuid=f"error-{i}", is_error=True, subtype="error_during_execution",
                     result="Native failure", num_turns=1 if i == 1 else 0)
        if i == 2:
            frame["usage"].update(input_tokens=0, output_tokens=0)
        inject(tmp_path, frame)
        assert (await asyncio.wait_for(request.wait(), 3)).outcome.status == "failed"
        await wait_dispatch_idle(manager, session.id)
    row = (await report()).overview[1]
    assert (row.total_tokens, row.coverage[0].observed) == (10, 1)


async def test_synthetic_compact_with_nonzero_model_increment_is_never_usage(usage, tmp_path):
    manager, session, _, report = usage
    first = await manager.start_message(session.id, "First")
    a = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    inject(tmp_path, result(a, 0, 8, 0, 2))
    await complete(manager, session, first)
    command = ClientSubmissionRequest.model_validate({"client_request_id": "compact-usage",
        "expected_backend": "claude-code", "operation": {"kind": "compact"}})
    assert (await submit_input(manager, session.id, command, user_id=session.user_id))["accepted"]
    b = (await inputs(tmp_path, 2))[-1]["input"]["uuid"]
    synthetic = result(b, 0, 50, 0, 54)
    synthetic.update(uuid="synthetic", num_turns=0, local_command="compact", duration_ms=900)
    inject(tmp_path, {"type": "command_lifecycle", "session_id": SID, "command_uuid": b, "state": "started"},
           {"type": "system", "subtype": "compact_boundary", "session_id": SID, "uuid": "boundary",
            "compact_metadata": {"trigger": "manual", "pre_tokens": 90000, "post_tokens": 123}}, synthetic)
    await wait_dispatch_idle(manager, session.id)
    receipt = await get_submission_status(manager, session.id, "compact-usage", user_id=session.user_id)
    assert receipt["outcome"]["status"] == "success"
    row = (await report()).overview[1]
    assert (row.total_tokens, row.turn_ms, row.coverage[0].observed) == (10, 321, 1)
