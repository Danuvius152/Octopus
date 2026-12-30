"""App Server rollout measurements through the thread-bound observer."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from server.harness.codex_activity import CodexActivityObserver
from server.harness.events import HarnessEvent

THREAD = "01a13969-6a7f-7dc0-8b8f-8b5655bebbb3"
TURN = "01a13969-6ab4-7d50-bc30-9949a44e0578"
STARTED = datetime(2026, 10, 14, 7, 56, 12, tzinfo=UTC).timestamp()


def row(seconds, kind, payload):
    return {"timestamp": datetime.fromtimestamp(STARTED + seconds, UTC).isoformat(),
            "type": kind, "payload": payload}


def response(identifier):
    return [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(1, "token_usage_record", {"response_id": identifier, "usage": {"output_tokens": 10}}),
        row(2, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ]


def append_rows(path: Path, records: list[dict]) -> None:
    with path.open("a") as stream:
        for record in records:
            stream.write(json.dumps(record) + "\n")


@pytest.fixture
async def native_source(tmp_path):
    path = tmp_path / "sessions" / f"rollout-probe-{THREAD}.jsonl"
    path.parent.mkdir()
    append_rows(path, [{"type": "session_meta", "payload": {"id": THREAD}}])
    events: list[HarnessEvent] = []
    observer = CodexActivityObserver(
        {"CODEX_HOME": str(tmp_path)}, native_thread_id=THREAD, started_at=STARTED, wall_clock=lambda: STARTED + 200,
    )
    observer.set_event_handler(events.extend)
    try:
        yield path, observer, events
    finally:
        await observer.close()


async def test_collaboration_rollout_only_publishes_identified_usage(native_source):
    path, observer, events = native_source
    fixture = Path(__file__).parent / "fixtures" / "codex-native-observations-0.162.1.json"
    records = json.loads(fixture.read_text())["records"]
    assert records[0]["payload"]["id"] == THREAD
    append_rows(path, [
        *records[1:],
        row(30, "event_msg", {"type": "token_count", "info": {"last_token_usage": {"output_tokens": 99}}}),
        row(31, "response_item", {"type": "function_call_output"}),
        row(32, "token_usage_record", {"response_id": "known", "usage": {"output_tokens": 7}}),
        row(33, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    measurement, = events
    assert measurement.type == "model_measurement"
    assert measurement.raw["response_id"] == "known"
    assert measurement.raw["output_tokens"] == 7


async def test_native_metrics_wait_for_lazily_created_first_rollout(tmp_path):
    started = datetime.now(UTC).timestamp()
    path = tmp_path / "sessions" / f"rollout-{THREAD}.jsonl"
    events = []
    observer = CodexActivityObserver(
        {"CODEX_HOME": str(tmp_path)}, native_thread_id=THREAD, rollout_path=str(path), started_at=started,
    )
    observer.set_event_handler(events.extend)
    try:
        # thread/start returns a path before the first input creates the file.
        await observer.start()
        path.parent.mkdir()
        stamp = datetime.now(UTC).isoformat()
        append_rows(path, [
            {"type": "session_meta", "payload": {"id": THREAD}},
            {"timestamp": stamp, "type": "event_msg", "payload": {"type": "task_started", "turn_id": TURN}},
            {"timestamp": stamp, "type": "token_usage_record", "payload": {"thread_id": THREAD,
                "turn_id": TURN, "response_id": "first-response", "usage": {"output_tokens": 7}}},
            {"timestamp": stamp, "type": "event_msg", "payload": {"type": "task_complete", "turn_id": TURN}},
        ])
        await observer.poll_once()
        assert observer.metrics_status == "verified"
        assert [event.raw["output_tokens"] for event in events] == [7]
    finally:
        await observer.close()


@pytest.mark.asyncio
async def test_response_metrics_exclude_long_tool_execution_even_when_usage_arrives_late(native_source):
    path, observer, events = native_source

    def usage(seconds, output, reasoning):
        return row(seconds, "token_usage_record", {
            "response_id": f"response-{seconds}",
            "usage": {"input_tokens": 10000, "output_tokens": output, "reasoning_output_tokens": reasoning},
        })

    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(0, "turn_context", {"turn_id": TURN, "model": "gpt-test", "effort": "high"}),
        row(1, "response_item", {"type": "message", "role": "user", "content": "PRIVATE_PROMPT"}),
        row(3, "response_item", {"type": "reasoning", "text": "PRIVATE_REASONING"}),
        row(5, "response_item", {"type": "function_call", "name": "shell", "arguments": "PRIVATE_ARGUMENTS"}),
        row(185, "response_item", {"type": "function_call_output", "output": "PRIVATE_TOOL_OUTPUT"}),
        usage(185.001, 100, 40),
        row(189, "response_item", {"type": "message", "role": "assistant", "content": "PRIVATE_ANSWER"}),
        usage(189.001, 80, 20),
        row(190, "event_msg", {"type": "task_complete", "turn_id": TURN,
                              "duration_ms": 190000, "time_to_first_token_ms": 2000}),
    ])
    await observer.poll_once()
    measurements = [event for event in events if event.type == "model_measurement"]
    responses = [event for event in measurements if event.raw["kind"] == "codex_response"]
    assert len(responses) == 2
    assert [event.duration_ms for event in responses] == [4000, 4000]
    assert [event.raw["output_tokens"] for event in responses] == [100, 80]
    assert [event.raw["reasoning_tokens"] for event in responses] == [40, 20]
    assert all(event.raw["model"] == "gpt-test" for event in measurements)
    assert all("PRIVATE_" not in repr(event.raw) for event in measurements)


async def test_bad_reasoning_count_keeps_the_independent_output_window(native_source):
    path, observer, events = native_source
    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(1, "response_item", {"type": "message", "role": "user"}),
        row(3, "response_item", {"type": "function_call"}),
        row(12, "response_item", {"type": "function_call_output"}),
        row(13, "token_usage_record", {"response_id": "late", "usage": {
            "input_tokens": 50, "output_tokens": 5, "total_tokens": 55, "reasoning_output_tokens": 6,
        }}),
        row(14, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    response_event, = events
    assert response_event.raw["completed_at"] == STARTED + 3
    assert response_event.measurement.response_ms == 2000
    assert response_event.duration_ms is None and response_event.raw["timing_status"] == "invalid_usage"


async def test_stale_wrong_thread_and_post_close_usage_cannot_change_measurements(native_source):
    path, observer, events = native_source
    foreign = response("foreign")
    foreign[1]["payload"]["thread_id"] = "other"
    append_rows(path, [
        row(-1, "event_msg", {"type": "task_started", "turn_id": TURN}),
        *response("stale")[1:], *foreign, *response("original"), *response("original"),
    ])
    await observer.poll_once()
    observer.invalidate()
    append_rows(path, response("late"))
    await observer.drain_observations()
    assert [event.raw["response_id"] for event in events] == ["original"]


@pytest.mark.asyncio
async def test_normal_retirement_drains_an_existing_prefix_larger_than_one_poll(native_source):
    path, observer, events = native_source
    noise = {"type": "response_item", "payload": {
        "type": "reasoning", "text": "PRIVATE_NATIVE_REASONING" * 1000,
    }}
    append_rows(path, [noise] * 70 + response("tail"))
    await observer.drain_observations()
    assert [event.raw["response_id"] for event in events] == ["tail"]
    assert all("PRIVATE_NATIVE_REASONING" not in repr(event) for event in events)


@pytest.mark.asyncio
async def test_final_drain_does_not_follow_a_concurrent_appender(native_source, monkeypatch):
    path, observer, events = native_source
    append_rows(path, response("prefix"))
    real_read = os.read
    inode = path.stat().st_ino
    matching_reads = 0

    def read_with_appender(fd, count):
        nonlocal matching_reads
        data = real_read(fd, count)
        if os.fstat(fd).st_ino == inode:
            matching_reads += 1
            # The header read precedes snapshot capture; the actual cursor
            # read follows it. This models another writer at the OS seam.
            if matching_reads == 2:
                append_rows(path, response("after-snapshot"))
        return data

    monkeypatch.setattr(os, "read", read_with_appender)
    await observer.drain_observations()
    assert [event.raw["response_id"] for event in events] == ["prefix"]
    await observer.poll_once()
    assert [event.raw["response_id"] for event in events] == ["prefix", "after-snapshot"]


@pytest.mark.asyncio
async def test_observation_projection_failure_is_a_redacted_fallback(native_source, caplog):
    path, observer, events = native_source

    def unavailable_projection(_events):
        raise RuntimeError("PRIVATE_PROJECTION_DETAILS")

    observer.set_event_handler(unavailable_projection)
    append_rows(path, response("before-close"))
    await observer.poll_once()
    assert events == []
    assert "native_projection_failed" in caplog.text
    assert "PRIVATE_PROJECTION_DETAILS" not in caplog.text


@pytest.mark.asyncio
async def test_modern_usage_before_items_and_legacy_duplicate_are_one_response(native_source):
    path, observer, events = native_source

    counts = {"input_tokens": 3000, "output_tokens": 60, "reasoning_output_tokens": 40}
    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(0, "turn_context", {"turn_id": TURN, "model": "gpt-modern"}),
        row(1, "response_item", {"type": "message", "role": "user"}),
        row(4, "token_usage_record", {"response_id": "response-1", "usage": counts}),
        row(4.001, "response_item", {"type": "reasoning"}),
        row(5, "response_item", {"type": "function_call"}),
        row(6, "event_msg", {"type": "token_count", "info": {"last_token_usage": counts}}),
        row(90, "response_item", {"type": "function_call_output"}),
        row(92, "token_usage_record", {"response_id": "response-2", "usage": counts}),
        row(94, "response_item", {"type": "message", "role": "assistant"}),
        row(95, "token_usage_record", {"response_id": "response-2", "usage": counts}),
        row(95, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    responses = [event for event in events if event.raw.get("kind") == "codex_response"]
    assert [event.raw["response_id"] for event in responses] == ["response-1", "response-2"]
    assert [event.duration_ms for event in responses] == [4000, 4000]
    assert [event.raw["output_tokens"] for event in responses] == [60, 60]


@pytest.mark.asyncio
async def test_legacy_snapshot_then_modern_carrier_do_not_create_phantom_response(native_source):
    path, observer, events = native_source

    counts = {"output_tokens": 60, "reasoning_output_tokens": 40}
    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(1, "response_item", {"type": "message", "role": "user"}),
        row(5, "response_item", {"type": "message", "role": "assistant"}),
        row(5.001, "event_msg", {"type": "token_count", "info": {"last_token_usage": counts}}),
        row(5.002, "token_usage_record", {"response_id": "response-1", "usage": counts}),
        row(6, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    responses = [event for event in events if event.raw.get("kind") == "codex_response"]
    assert len(responses) == 1
    assert responses[0].duration_ms == 4000


@pytest.mark.parametrize("field", ["last_token_usage", "total_token_usage"])
async def test_duplicate_snapshot_key_invalidates_timing_but_keeps_identified_usage(native_source, field):
    path, observer, events = native_source
    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(1, "response_item", {"type": "message", "role": "user"}),
        row(5, "response_item", {"type": "message", "role": "assistant"}),
    ])
    # Write the wire record directly so a dict cannot collapse the duplicate key.
    with path.open("a") as stream:
        stream.write(
            '{"timestamp":"2026-10-14T07:56:17.001Z","type":"event_msg",'
            '"payload":{"type":"token_count","info":{"' + field + '":'
            '{"output_tokens":99,"output_tokens":100}}}}\n'
        )
    append_rows(path, [
        row(5.002, "token_usage_record", {"response_id": "response-1", "usage": {"output_tokens": 60}}),
        row(6, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    response_event, = events
    assert response_event.raw["response_id"] == "response-1"
    assert response_event.raw["output_tokens"] == 60
    assert response_event.duration_ms is None
    assert response_event.raw["timing_status"] == "missing_boundary"


@pytest.mark.asyncio
async def test_usage_between_reasoning_and_answer_waits_for_last_generated_item(native_source):
    path, observer, events = native_source

    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(1, "response_item", {"type": "message", "role": "user"}),
        row(2, "response_item", {"type": "reasoning"}),
        row(3, "token_usage_record", {"response_id": "response-middle", "usage": {"output_tokens": 60}}),
        row(5, "response_item", {"type": "message", "role": "assistant"}),
        row(6, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    responses = [event for event in events if event.raw.get("kind") == "codex_response"]
    assert len(responses) == 1
    assert responses[0].duration_ms == 4000
    assert responses[0].raw["completed_at"] == STARTED + 5


@pytest.mark.asyncio
async def test_legacy_snapshot_after_tool_result_cannot_invalidate_next_response(native_source):
    path, observer, events = native_source

    def usage(seconds, output):
        return row(seconds, "token_usage_record", {
            "response_id": f"response-{seconds}", "usage": {"output_tokens": output},
        })

    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(1, "response_item", {"type": "message", "role": "user"}),
        row(5, "response_item", {"type": "function_call"}), usage(6, 60),
        row(90, "response_item", {"type": "function_call_output"}),
        row(90.001, "event_msg", {"type": "token_count", "info": {"last_token_usage": {"output_tokens": 60}}}),
        row(94, "response_item", {"type": "message", "role": "assistant"}), usage(94.001, 80),
        row(95, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    responses = [event for event in events if event.raw.get("kind") == "codex_response"]
    assert [(event.raw["output_tokens"], event.duration_ms) for event in responses] == [(60, 4000), (80, 4000)]


@pytest.mark.parametrize("timestamp", [
    {}, {"timestamp": None}, {"timestamp": "invalid"}, {"timestamp": "2026-10-14T07:56:18"},
    {"timestamp": "2026-10-14T07:59:33Z"}, {"timestamp": "2099-01-01T00:00:00Z"},
])
async def test_bad_timestamp_discards_pending_tool_boundary_but_keeps_counts(native_source, timestamp):
    path, observer, events = native_source

    def usage(t, name):
        return row(t, "token_usage_record", {"response_id": name, "usage": {"output_tokens": t}})

    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(1, "response_item", {"type": "function_call"}),
        usage(2, "before"),
        row(3, "response_item", {"type": "function_call_output"}),
        row(4, "response_item", {"type": "function_call"}),
        row(5, "response_item", {"type": "function_call_output"}),
        usage(6, "late"),
        {**timestamp, "type": "response_item", "payload": {"type": "reasoning"}},
        row(8, "response_item", {"type": "reasoning"}),
        usage(9, "after"),
        row(10, "response_item", {"type": "message", "role": "user"}),
    ])
    await observer.drain_observations()
    assert [(e.raw["response_id"], e.duration_ms) for e in events] == [
        ("before", 1000), ("late", None), ("after", None),
    ]
    append_rows(path, [
        row(12, "response_item", {"type": "message", "role": "assistant"}),
        {"timestamp": None, "type": "response_item", "payload": {"type": "reasoning", "turn_id": "other"}},
        usage(13, "next"),
        row(14, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    assert observer.metrics_status == "verified"
    assert [(e.measurement.output_tokens, e.measurement.response_ms) for e in events] == [
        (2, 1000), (6, None), (9, None), (13, 2000),
    ]


@pytest.mark.asyncio
async def test_null_timestamp_row_does_not_drop_batch_or_disable_observer(native_source):
    path, observer, events = native_source
    append_rows(path, [
        row(0, "event_msg", {"type": "task_started", "turn_id": TURN}),
        row(1, "token_usage_record", {"response_id": "r1", "usage": {"output_tokens": 11}}),
        {"timestamp": None, "type": "response_item", "payload": {"type": "reasoning"}},
        row(2, "token_usage_record", {"response_id": "r2", "usage": {"output_tokens": 22}}),
    ])
    await observer.drain_observations()
    assert observer.metrics_status == "verified"
    assert [(event.raw["response_id"], event.raw["output_tokens"]) for event in events] == [("r1", 11)]
    append_rows(path, [
        row(3, "token_usage_record", {"response_id": "r3", "usage": {"output_tokens": 33}}),
        row(4, "event_msg", {"type": "task_complete", "turn_id": TURN}),
    ])
    await observer.drain_observations()
    assert observer.metrics_status == "verified"
    assert [(event.raw["response_id"], event.raw["output_tokens"]) for event in events] == [
        ("r1", 11), ("r2", 22), ("r3", 33),
    ]
