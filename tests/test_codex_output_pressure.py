"""Multiplexed handoff preserves necessary facts under disposable preview load."""

import json
from collections import deque

import pytest

from server.harness import HarnessEvent, get_harness
from server.harness.codex_items import ItemObservation
from server.harness.codex_output import CodexNativeOutput
from server.sessions.events import EventsMixin


def event(kind, content, source="root"):
    return HarnessEvent(type=kind, content=content, runtime_metadata={"source": source})


def assert_accounted(run):
    sizes = [len(json.dumps(value, ensure_ascii=True, default=vars)) for value, _ in run._event_queue]
    assert [size for _, size in run._event_queue] == sizes
    assert run._event_bytes == sum(sizes)


async def test_thread_labels_cannot_replay_future_steps_turns_or_roles_into_an_earlier_slot():
    run = get_harness("codex").create_run()
    roles = {}
    output = CodexNativeOutput("request", "attempt", "root", "turn", roles=roles)
    run._driver._output = output

    async def publish(method, params):
        for event in output.observe(method, params):
            await run.emit_event(event)

    try:
        for turn in ("first", "second", "active"):
            await publish("turn/started", {"threadId": "child", "turn": {"id": turn}})
        await publish("turn/completed", {"threadId": "other", "turn": {"id": "second", "status": "completed"}})
        await publish("item/completed", {"threadId": "root", "turnId": "turn", "item": {
            "type": "subAgentActivity", "kind": "started", "id": "creation",
            "agentThreadId": "child", "agentPath": "/root/child"}})
        await run.emit_event(event("text", "boundary"))
        progress = output.progress(output.source("child", "active", "step"),
            ItemObservation("commandExecution"), {"type": "commandExecution"}, None)
        assert progress is not None
        await run.emit_event(progress)
        roles["child", "root"] = "reviewer"
        for value in output.refresh_role("child", "root"):
            await run.emit_event(value)
        await publish("turn/started", {"threadId": "child", "turn": {"id": "new"}})
        await run.emit_event(event("text", "end"))
        assert_accounted(run)
        stream = run.stream()
        observed = []
        async for value in stream:
            if value.content == "end":
                break
            card = value.subagent
            if card and card.agent_path:
                assert card.task_id == "child" and card.parent_thread_id == "root"
                observed.append((card.native_turn_id, card.name, card.steps))
            elif value.content:
                observed.append(value.content)
        assert observed == [
            ("first", "", []), ("second", "", []), "boundary",
            ("active", "", ["Command"]),
            ("first", "reviewer", []), ("second", "reviewer", []), ("active", "reviewer", ["Command"]),
            ("new", "reviewer", []),
        ]
        assert not run._event_queue and run._event_bytes == 0
        await stream.aclose()
    finally:
        await run.stop()


async def test_frozen_thread_label_bounds_saved_and_live_paths_before_the_root_result():
    run = get_harness("codex").create_run()
    output = CodexNativeOutput("request", "attempt", "root", "turn")
    run._driver._output = output
    turns = [f"round-{i}" for i in range(257)]
    original = {}
    try:
        for turn in turns:
            card, = output.observe("turn/completed", {"threadId": "child", "turn": {"id": turn, "status": "completed"}})
            original[turn] = card.subagent.card_id
        path = "/root/" + '多😀"\\' * 8192 + "/worker"
        label, = output.observe("item/completed", {"threadId": "root", "turnId": "turn", "item": {
            "type": "subAgentActivity", "kind": "started", "id": "creation",
            "agentThreadId": "child", "agentPath": path}})
        await run.emit_event(event("text", "Root answer"))
        await run.emit_event(HarnessEvent(type="result"))
        # Retirement takes over after the creation receipt, before the
        # reader has admitted its accompanying observation.
        run._pending_driver_batch = deque([(label, None)])
        await run.stop()
        received = [value async for value in run.stream()]
        assert received[0].content == "Root answer"
        assert [value.type for value in received[-2:]] == ["native_completion", "result"]
        assert run.collection_error is None
        cards = received[1:-2]
        assert len(cards) == len(turns)
        for turn, value in zip(turns, cards, strict=True):
            saved = EventsMixin._event_to_message_content(value).tool_input
            live = EventsMixin._event_to_ws_message("session", value)
            assert live["agent_path"] == saved["agent_path"]
            for row in (saved, live):
                assert row["native_turn_id"] == turn and row["card_id"] == original[turn]
                assert row["status"] == "completed" and row["parent_thread_id"] == "root"
                assert len(json.dumps(row["agent_path"])) <= 512
                assert row["agent_path"].startswith("/root/") and row["agent_path"].endswith("/worker")
    finally:
        await run.stop()


@pytest.mark.parametrize("limit", ["count", "bytes"])
async def test_necessary_handoff_reclaims_only_queued_previews_when_needed(monkeypatch, limit):
    from server.harness import run as run_module

    monkeypatch.setattr(run_module, "_EVENT_BUFFER_COUNT", 4 if limit == "count" else 256)
    # Four equal-sized events fit; a fifth does not, along either dimension.
    sample = event("text_delta", "p" * 100)
    sample_size = len(json.dumps(sample, ensure_ascii=True, default=vars))
    monkeypatch.setattr(run_module, "_EVENT_BUFFER_BYTES", 1024 * 1024 if limit == "count" else 4 * sample_size)
    run = get_harness("codex").create_run()
    values = [event("text", "a" * 100), sample, event("text", "b" * 100, "leaf"),
              event("text_delta", "q" * 100, "leaf")]
    try:
        for value in values:
            await run.emit_event(value)
            assert_accounted(run)
        # The necessary event that already fits did not opportunistically
        # erase previews. Incoming preview must never concatenate or fail.
        assert [value for value, _ in run._event_queue] == values
        await run.emit_event(event("text_delta", "discard" * 100))
        assert [value for value, _ in run._event_queue] == values
        assert run.collection_error is None
        assert_accounted(run)
        required = event("text", "c" * 100, "root")
        await run.emit_event(required)
        assert_accounted(run)
        stream = run.stream()
        observed = [await anext(stream) for _ in range(3)]
        assert [(value.content, value.runtime_metadata) for value in observed] == [
            (value.content, value.runtime_metadata) for value in (values[0], values[2], required)]
        assert run._event_bytes == 0 and not run._event_queue
        await stream.aclose()
    finally:
        await run.stop()


async def test_single_oversized_preview_yields_to_a_legal_oversized_necessary_fact(monkeypatch):
    from server.harness import run as run_module

    monkeypatch.setattr(run_module, "_EVENT_BUFFER_BYTES", 1024)
    run = get_harness("codex").create_run()
    try:
        await run.emit_event(event("text_delta", "discard" * 1000))
        assert not run._event_queue and run._event_bytes == 0 and run.collection_error is None
        required = event("text", "complete" * 1000)
        required.raw = {"retained": "诊断😀" * 1000}
        await run.emit_event(required)
        assert_accounted(run)
        assert run._event_bytes > 1024 and run.collection_error is None
        stream = run.stream()
        assert await anext(stream) is required
        assert run._event_bytes == 0
        await stream.aclose()
    finally:
        await run.stop()


async def test_reclaiming_previews_cannot_hide_a_genuine_necessary_overflow(monkeypatch):
    from server.harness import run as run_module

    first, second = event("text", "a" * 100), event("text", "b" * 100, "leaf")
    preview = event("text_delta", "p" * 100)
    budget = sum(len(json.dumps(value, default=vars)) for value in (first, second, preview))
    monkeypatch.setattr(run_module, "_EVENT_BUFFER_BYTES", budget)
    run = get_harness("codex").create_run()
    try:
        for value in (first, preview, second):
            await run.emit_event(value)
        await run.emit_event(event("text", "necessary" * 1000))
        assert run.collection_error.error_code == "native_output_overflow"
        assert [value for value, _ in run._event_queue] == [first, second]
        assert_accounted(run)
        await run.stop()
        accepted = [value async for value in run.stream()]
        assert [(value.type, value.content) for value in accepted[:2]] == [("text", "a" * 100), ("text", "b" * 100)]
        assert [value.type for value in accepted[2:]] == ["collection_error"]
        assert run._event_bytes == 0
    finally:
        await run.stop()
