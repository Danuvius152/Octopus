"""Regression tests for Codex native input history scanning and safety."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from server.harness import input_history
from server.harness.codex_app_server import AppServerDriver
from server.harness.input_history import codex_input_installed, read_complete_records
from server.submission_models import CodexNativeInputEvidence


def _write_history(path: Path, *records: dict, thread_id: str = "thread-1") -> None:
    lines = [{"type": "session_meta", "payload": {"id": thread_id}}, *records]
    path.write_text("\n".join(json.dumps(row) for row in lines) + "\n")


def _user_input(turn_id: str, text: str) -> dict:
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
            "internal_chat_message_metadata_passthrough": {"turn_id": turn_id},
        },
    }


def test_read_complete_records_and_codex_input_installed_reject_fifo_without_blocking(tmp_path):
    fifo = tmp_path / "pipe.jsonl"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="regular file"):
        list(read_complete_records(fifo, 4096))
    assert codex_input_installed(str(fifo), "thread-1", "turn-1", "hello") is False


def test_codex_input_installed_passes_should_stop_and_never_confirms_truncated_scan(tmp_path):
    path = tmp_path / "history.jsonl"
    _write_history(
        path,
        _user_input("turn-1", "hello"),
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "x"}},
        {"type": "compacted", "payload": {"replacement_history": []}},
    )
    checks = 0

    def stop_after_match() -> bool:
        nonlocal checks
        checks += 1
        # Stop after session_meta + matching user message, before compacted.
        return checks >= 4

    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello", should_stop=stop_after_match) is False
    assert checks >= 4

    # Already stopped before reading anything returns False immediately.
    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello", should_stop=lambda: True) is False


def test_app_server_driver_forwards_should_stop_to_codex_input_installed(tmp_path, monkeypatch):
    path = tmp_path / "history.jsonl"
    _write_history(path, _user_input("turn-1", "hello"))
    driver = AppServerDriver.__new__(AppServerDriver)
    driver._input = CodexNativeInputEvidence(
        attempt_id="attempt-1",
        input_id="input-1",
        kind="start",
        rpc_id="rpc-1",
        connection_generation="gen-1",
        thread_id="thread-1",
        turn_id="turn-1",
        state="accepted",
        acceptance_source="start_response",
    )
    driver._input_history_path = str(path)
    driver._input_history_prompt = "hello"
    received = {}
    original = input_history.codex_input_installed

    def spy(history_path, thread_id, turn_id, text, *, should_stop=None):
        received["should_stop"] = should_stop
        return original(history_path, thread_id, turn_id, text, should_stop=should_stop)

    monkeypatch.setattr(input_history, "codex_input_installed", spy)
    sentinel = lambda: False  # noqa: E731
    assert driver.installed_input_history(should_stop=sentinel) == "thread-1"
    assert received["should_stop"] is sentinel


def test_codex_input_installed_prefilters_unrelated_lines_and_honors_resets(tmp_path, monkeypatch):
    path = tmp_path / "history.jsonl"
    _write_history(
        path,
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "a" * 4096}},
        _user_input("turn-other", "hello"),
        _user_input("turn-1", "hello"),
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "b" * 4096}},
    )
    calls = 0
    real_loads = input_history.json.loads

    def counting_loads(raw, *args, **kwargs):
        nonlocal calls
        calls += 1
        return real_loads(raw, *args, **kwargs)

    monkeypatch.setattr(input_history.json, "loads", counting_loads)
    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello") is True
    # Only session_meta + matching turn-1 line should be decoded.
    assert calls == 2

    # Non-ASCII turn_id must still match without breaking ASCII marker optimization.
    unicode_path = tmp_path / "unicode.jsonl"
    _write_history(
        unicode_path,
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "c" * 1024}},
        _user_input("轮次-1", "hello"),
    )
    assert codex_input_installed(str(unicode_path), "thread-1", "轮次-1", "hello") is True

    # Reset events clear installed state.
    for reset in (
        {"type": "compacted", "payload": {"replacement_history": []}},
        {"type": "event_msg", "payload": {"type": "thread_rolled_back"}},
    ):
        reset_path = tmp_path / f"reset-{reset['type']}.jsonl"
        _write_history(reset_path, _user_input("turn-1", "hello"), reset)
        assert codex_input_installed(str(reset_path), "thread-1", "turn-1", "hello") is False


def test_codex_input_installed_rejects_incomplete_or_malformed_lines(tmp_path):
    path = tmp_path / "incomplete.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}) + "\n"
        + json.dumps(_user_input("turn-1", "hello")) + "\n"
        + '{"type":"compacted"'
    )
    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello") is False
