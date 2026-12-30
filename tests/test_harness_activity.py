"""Execution activity at the Harness boundary is independent of display output."""
from __future__ import annotations

import asyncio
import json

import pytest

from server.harness.codex_activity import CodexActivityObserver
from server.harness.run import HarnessRun
from tests.codex_jsonl import CODEX_JSONL as CODEX
from tests.codex_jsonl import CodexEventParser


@pytest.mark.asyncio
async def test_empty_reasoning_updates_activity_without_display():
    run = HarnessRun(CODEX)
    ticks: list[float | None] = []
    token = run.bind_activity(ticks.append)
    await run._handle_line(json.dumps({
        "type": "item.completed",
        "item": {"id": "item_0", "type": "reasoning", "text": ""},
    }))
    assert len(ticks) == 1
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(anext(run.stream()), 0.01)
    run.unbind_activity(token)


def _child_rollout(thread):
    stamp = "1970-01-01T00:01:41Z"
    rows = [
        {"type": "session_meta", "payload": {"id": thread}},
        {"timestamp": stamp, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn"}},
        {"timestamp": stamp, "type": "token_usage_record",
         "payload": {"response_id": "fresh", "usage": {"output_tokens": 7}}},
        {"timestamp": stamp, "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn"}},
    ]
    return "".join(json.dumps(row) + "\n" for row in rows)


@pytest.mark.parametrize("store_size", [None, 0, 3000])
async def test_terminal_discovery_collects_a_late_child_rollout(tmp_path, caplog, store_size):
    thread = "018f0000-1111-4222-8333-444444444444"
    root = tmp_path / "sessions"
    if store_size is not None:
        root.mkdir()
        for index in range(store_size):
            (root / f"unrelated-{index}.jsonl").touch()
    events = []
    observer = CodexActivityObserver(
        {"CODEX_HOME": str(tmp_path)}, native_thread_id=thread, wall_clock=lambda: 101.0, monotonic=lambda: 11.0,
    )
    observer.set_event_handler(events.extend)
    try:
        for _ in range(6):
            await observer.poll_once()
        root.mkdir(exist_ok=True)
        (root / f"rollout-late-{thread}.jsonl").write_text(_child_rollout(thread))
        await observer.drain_observations()
        assert [event.raw["response_id"] for event in events] == ["fresh"]
        assert observer.metrics_status == "verified"
        assert "rollout_missing" not in caplog.text
    finally:
        await observer.close()


async def test_terminal_discovery_reports_its_limit_without_adopting_an_unverified_match(tmp_path, caplog, monkeypatch):
    from contextlib import contextmanager

    from server.harness import codex_activity

    thread = "018f0000-1111-4222-8333-444444444444"
    root = tmp_path / "sessions"
    root.mkdir()
    for index in range(100):
        (root / f"unrelated-{index}.jsonl").touch()
    events = []
    observer = CodexActivityObserver({"CODEX_HOME": str(tmp_path)}, native_thread_id=thread, wall_clock=lambda: 101.0)
    observer.set_event_handler(events.extend)
    await observer.poll_once()
    path = root / f"rollout-late-{thread}.jsonl"
    path.write_text(_child_rollout(thread))
    scan = codex_activity.os.scandir

    @contextmanager
    def candidate_first(directory):
        with scan(directory) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name != path.name))

    monkeypatch.setattr(codex_activity.os, "scandir", candidate_first)
    monkeypatch.setattr(codex_activity, "_FINAL_DISCOVERY_ENTRIES", 8)
    await observer.drain_observations()
    await observer.close()
    assert events == []
    assert "rollout_discovery_limit" in caplog.text
    assert "rollout_missing" not in caplog.text


@pytest.mark.asyncio
async def test_noise_retired_generation_and_terminal_cannot_update_clock():
    run = HarnessRun(CODEX)
    first: list[float | None] = []
    second: list[float | None] = []
    old = run.bind_activity(first.append)
    current = run.bind_activity(second.append)
    run.unbind_activity(old)
    for obj in ({"type": "unknown"}, {"type": "item.completed", "item": {"id": "x", "type": "unknown"}}):
        await run._handle_line(json.dumps(obj))
    assert first == second == []
    await run._handle_line(json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "reasoning"}}))
    assert first == [] and len(second) == 1
    await run._handle_line('{"type":"turn.completed"}')
    count = len(second)
    await run._handle_line(json.dumps({"type": "item.completed", "item": {"id": "item_1", "type": "reasoning"}}))
    assert len(second) == count
    run.unbind_activity(current)


@pytest.mark.asyncio
async def test_duplicate_stdout_records_do_not_grant_activity():
    run = HarnessRun(CODEX)
    ticks: list[float | None] = []
    run.bind_activity(ticks.append)
    obj = {"type": "item.completed", "item": {"id": "item_0", "type": "reasoning", "text": "readable"}}
    await run._handle_line(json.dumps(obj))
    await run._handle_line(json.dumps(obj))
    assert len(ticks) == 1


def test_stdout_activity_survives_long_attempt_and_accepts_old_tool_completion():
    parser = CodexEventParser()
    command = {"id": "item_0", "type": "command_execution", "command": "sleep 10"}
    assert parser.parse({"type": "item.started", "item": command}).activity is True
    fresh = 0
    for index in range(1, 5001):
        result = parser.parse({"type": "item.completed", "item": {
            "id": f"item_{index}", "type": "reasoning", "text": "",
        }})
        fresh += result.activity is True
    assert fresh == 5000
    completed = {"type": "item.completed", "item": {**command, "exit_code": 0}}
    assert parser.parse(completed).activity is True
    assert parser.parse(completed).activity is False
    assert parser.parse({"type": "item.started", "item": command}).activity is False
    assert parser.parse({"type": "item.completed", "item": {
        "id": "item_1", "type": "reasoning", "text": "",
    }}).activity is False


def test_unversioned_updates_cannot_renew_stdout_activity():
    parser = CodexEventParser()
    item = {"id": "item_0", "type": "todo_list", "items": []}
    assert parser.parse({"type": "item.started", "item": item}).activity is True
    for status in ("pending", "done", "pending"):
        changed = {**item, "items": [{"text": "plan", "completed": status == "done"}]}
        assert parser.parse({"type": "item.updated", "item": changed}).activity is False
    completed = {"type": "item.completed", "item": item}
    assert parser.parse(completed).activity is True
    assert parser.parse(completed).activity is False


def test_repeated_startup_and_malformed_items_cannot_refresh_activity():
    parser = CodexEventParser()
    startup = {"type": "thread.started", "thread_id": "018f0000-1111-7222-8333-444444444444"}
    assert parser.parse(startup).activity is True
    assert parser.parse(startup).activity is False
    assert parser.parse({"type": "turn.started"}).activity is True
    assert parser.parse({"type": "turn.started"}).activity is False
    assert parser.parse({"type": "item.completed", "item": {
        "id": "item_0", "type": ["unknown"],
    }}).activity is False


def test_unknown_stdout_identity_falls_back_without_exposing_payload(caplog):
    parser = CodexEventParser()
    result = parser.parse({"type": "item.completed", "item": {
        "id": "future-format", "type": "agent_message", "text": "private reply",
    }})
    assert result.activity is None
    assert [event.content for event in result.events] == ["private reply"]
    assert "identity unsupported" in caplog.text and "private reply" not in caplog.text
    assert parser.parse({"type": "item.completed", "item": {
        "id": "item_0", "type": "reasoning", "text": "",
    }}).activity is True


@pytest.mark.parametrize("watch", [False, True])
async def test_native_discovery_continues_across_large_fork_store(tmp_path, caplog, watch):
    thread = "018f0000-1111-4222-8333-444444444444"
    root = tmp_path / "sessions"
    root.mkdir()
    for index in range(1500):
        (root / f"unrelated-{index}.jsonl").touch()
    (root / f"rollout-fork-{thread}.jsonl").write_text(_child_rollout(thread))
    ready = asyncio.Event()
    responses = []

    def receive(events):
        responses.extend(event.raw["response_id"] for event in events)
        ready.set()

    observer = CodexActivityObserver({"CODEX_HOME": str(tmp_path)}, native_thread_id=thread,
                                     started_at=100.0, wall_clock=lambda: 140.0)
    observer.set_event_handler(receive)
    try:
        if watch:
            observer.start_live()
            await asyncio.wait_for(ready.wait(), 2)
        else:
            await observer.poll_once()
            assert not responses
            await observer.poll_once()
        assert responses == ["fresh"]
        assert observer.metrics_status == "verified"
        assert caplog.text == ""
    finally:
        await observer.close()


@pytest.mark.asyncio
async def test_process_diagnostics_remain_local_and_do_not_publish_activity_metadata(tmp_path):
    import os
    import sys
    from dataclasses import replace

    thread = "018f0000-1111-7222-8333-444444444444"
    turn = "018f0000-5555-7666-8777-888888888888"
    prefix = f'2026-10-14T00:00:00Z INFO codex.exec{{otel.kind="internal" thread.id="{thread}"}}: codex_exec: '
    script = (
        "import sys,json; "
        f"print({prefix + 'private init metadata'!r},file=sys.stderr); "
        f"print({prefix + 'Sent prompt with event ID: ' + turn!r},file=sys.stderr); "
        "print('2026-10-14T00:00:00Z WARN codex_exec: private warning',file=sys.stderr); "
        "print('private warning continuation',file=sys.stderr); "
        "print('2026-10-14T00:00:00Z ERROR codex_exec: existing error',file=sys.stderr); "
        f"print({json.dumps({'type': 'thread.started', 'thread_id': thread})!r}); "
        "print('{\"type\":\"turn.completed\"}')"
    )
    profile = replace(CODEX, build_turn_argv=lambda _: (
        [sys.executable, "-c", script], {"env": {**os.environ, "CODEX_HOME": str(tmp_path)}}
    ))
    run = HarnessRun(profile)
    await run.start("synthetic prompt", str(tmp_path))
    try:
        events = [event async for event in run.stream()]
    finally:
        await run.stop()
    assert "private init metadata" in run.stderr_text
    assert run.stderr_text.endswith("2026-10-14T00:00:00Z ERROR codex_exec: existing error")
    assert all("private" not in (event.content or "") for event in events)


@pytest.mark.asyncio
async def test_native_wrong_header_falls_back_with_redacted_warning(tmp_path, caplog):
    thread = "018f0000-1111-7222-8333-444444444444"
    path = tmp_path / "sessions" / f"rollout-test-{thread}.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "private-invalid-identity"}}) + "\n")
    observer = CodexActivityObserver({"CODEX_HOME": str(tmp_path)}, native_thread_id=thread)
    await observer.poll_once()
    assert observer.metrics_status == "rollout_identity_mismatch"
    assert "rollout_identity_mismatch" in caplog.text
    assert "private-invalid-identity" not in caplog.text and str(tmp_path) not in caplog.text
    await observer.close()


@pytest.mark.asyncio
async def test_native_observer_refuses_sessions_symlink(tmp_path, caplog):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (home / "sessions").symlink_to(outside, target_is_directory=True)
    observer = CodexActivityObserver({"CODEX_HOME": str(home)}, native_thread_id="child")
    await observer.poll_once()
    assert observer.metrics_status == "rollout_root_symlink"
    assert "rollout_root_symlink" in caplog.text
    assert str(outside) not in caplog.text
    await observer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("complete_line", [True, False])
async def test_oversize_activity_metadata_falls_back_with_redacted_warning(tmp_path, caplog, complete_line):
    thread = "018f0000-1111-7222-8333-444444444444"
    turn = "018f0000-5555-7666-8777-888888888888"
    path = tmp_path / "sessions" / f"rollout-test-{thread}.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": thread}}) + "\n")
    events = []
    observer = CodexActivityObserver({"CODEX_HOME": str(tmp_path)}, native_thread_id=thread, wall_clock=lambda: 101.0)
    observer.set_event_handler(events.extend)
    await observer.poll_once()
    row = {"type": "event_msg", "payload": {"type": "item_completed", "thread_id": thread,
           "turn_id": turn, "item": {"type": "Reasoning", "id": "large_item",
           "summary": ["private-oversize-metadata" + "x" * (300 * 1024)]},
           "started_at_ms": 100000, "completed_at_ms": 100000}}
    with path.open("a") as f:
        f.write(json.dumps(row) + ("\n" if complete_line else ""))
    await observer.poll_once()
    assert events == []
    assert "activity_line_limit" in caplog.text
    assert "private-oversize-metadata" not in caplog.text and str(path) not in caplog.text
    await observer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("complete_line", [True, False])
async def test_oversize_unrelated_native_body_remains_safely_skipped(tmp_path, caplog, complete_line):
    thread = "018f0000-1111-7222-8333-444444444444"
    path = tmp_path / "sessions" / f"rollout-test-{thread}.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": thread}}) + "\n")
    events = []
    observer = CodexActivityObserver({"CODEX_HOME": str(tmp_path)}, native_thread_id=thread, wall_clock=lambda: 101.0)
    observer.set_event_handler(events.extend)
    await observer.poll_once()
    body = {"type": "response_item", "payload": {"type": "reasoning", "encrypted_content": "x" * (300 * 1024)}}
    with path.open("a") as f:
        f.write(json.dumps(body) + ("\n" if complete_line else ""))
    await observer.poll_once()
    assert events == [] and caplog.text == ""
    with path.open("a") as f:
        f.write(("" if complete_line else "\n") + _child_rollout(thread).split("\n", 1)[1])
    await observer.poll_once()
    assert [event.raw["response_id"] for event in events] == ["fresh"]
    assert caplog.text == ""
    await observer.close()


async def test_oversized_rollout_identity_stops_polling_without_trusting_later_lines(tmp_path, caplog):
    thread = "018f0000-1111-4222-8333-444444444444"
    root = tmp_path / "sessions"
    root.mkdir()
    path = root / f"rollout-identity-{thread}.jsonl"
    path.write_text("x" * (256 * 1024 + 1) + "\n" + _child_rollout(thread))
    observer = CodexActivityObserver({"CODEX_HOME": str(tmp_path)}, native_thread_id=thread, rollout_path=str(path))
    try:
        await observer.poll_once()
        assert observer.metrics_status == "rollout_header_limit"
        await observer.poll_once()
        assert caplog.text.count("rollout_header_limit") == 1
    finally:
        await observer.close()
