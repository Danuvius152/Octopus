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


def test_codex_input_installed_streams_all_lines_without_prefilter(tmp_path, monkeypatch):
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
    # Every line is decoded by JSON semantics rather than skipped by raw bytes.
    assert calls == 5

    # Non-ASCII turn_id must match identically.
    unicode_path = tmp_path / "unicode.jsonl"
    _write_history(
        unicode_path,
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "c" * 1024}},
        _user_input("轮次-1", "hello"),
    )
    assert codex_input_installed(str(unicode_path), "thread-1", "轮次-1", "hello") is True

    # Reset events clear installed state; a valid matching input after reset restores it.
    for reset in (
        {"type": "compacted", "payload": {"replacement_history": []}},
        {"type": "event_msg", "payload": {"type": "thread_rolled_back"}},
    ):
        reset_path = tmp_path / f"reset-{reset['type']}.jsonl"
        _write_history(reset_path, _user_input("turn-1", "hello"), reset)
        assert codex_input_installed(str(reset_path), "thread-1", "turn-1", "hello") is False
        reinstalled_path = tmp_path / f"reinstalled-{reset['type']}.jsonl"
        _write_history(reinstalled_path, _user_input("turn-1", "hello"), reset, _user_input("turn-1", "hello"))
        assert codex_input_installed(str(reinstalled_path), "thread-1", "turn-1", "hello") is True


def test_codex_input_installed_streams_large_file_with_bounded_memory(tmp_path):
    import tracemalloc

    path = tmp_path / "large-history.jsonl"
    filler = "x" * 3500
    rows = [
        {"type": "session_meta", "payload": {"id": "thread-1"}},
        _user_input("turn-1", "hello"),
        *[
            {"type": "response_item", "payload": {"type": "function_call_output", "output": filler}}
            for _ in range(1500)
        ],
    ]
    data = ("\n".join(json.dumps(r) for r in rows) + "\n").encode("utf-8")
    path.write_bytes(data)
    assert len(data) > 5 * 1024 * 1024
    tracemalloc.start()
    try:
        assert codex_input_installed(str(path), "thread-1", "turn-1", "hello") is True
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < len(data) // 4


@pytest.mark.parametrize("escaped_line", [
    r'{"type":"\u0063ompacted","payload":{"replacement_history":[]}}',
    r'{"type":"event_msg","payload":{"type":"\u0074hread_rolled_back"}}',
    r'{"\u0074ype":"\u0063ompacted","payload":{}}',
])
def test_codex_input_installed_honors_unicode_escaped_resets(tmp_path, escaped_line):
    path = tmp_path / "escaped-reset.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}) + "\n"
        + json.dumps(_user_input("turn-1", "hello")) + "\n"
        + escaped_line + "\n"
    )
    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello") is False

    # A valid matching input after an escaped reset must be accepted.
    after_path = tmp_path / "escaped-reset-then-input.jsonl"
    after_path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}) + "\n"
        + json.dumps(_user_input("turn-1", "hello")) + "\n"
        + escaped_line + "\n"
        + json.dumps(_user_input("turn-1", "hello")) + "\n"
    )
    assert codex_input_installed(str(after_path), "thread-1", "turn-1", "hello") is True


def test_codex_input_installed_honors_unicode_escaped_keys_and_turn_id(tmp_path):
    escaped_input = (
        r'{"type":"response_item","payload":{"type":"message","role":"user",'
        r'"content":[{"type":"input_text","text":"hello"}],'
        r'"\u0069nternal_chat_message_metadata_passthrough":{"\u0074urn_id":"\u0074urn-1"}}}'
    )
    path = tmp_path / "escaped-input.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}) + "\n"
        + escaped_input + "\n"
    )
    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello") is True


@pytest.mark.parametrize("bad_record", [
    b"\n",
    b'{"type":"response_item","payload":{"type":"noop"}}',  # valid JSON without newline
    b'{"type":"response_item","payload":"\xe4\xb8"}\n',  # corrupt UTF-8 with newline
    b'{"type":"response_item","payload":"\xe4\xb8',  # corrupt UTF-8 without newline
    b"not-json-at-all\n",  # markerless corrupt JSON with newline (tail)
])
def test_codex_input_installed_rejects_blank_unterminated_and_corrupt_lines(tmp_path, bad_record):
    prefix = (
        json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}) + "\n"
        + json.dumps(_user_input("turn-1", "hello")) + "\n"
    ).encode("utf-8")
    path = tmp_path / "bad.jsonl"
    path.write_bytes(prefix + bad_record)
    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello") is False


def test_codex_input_installed_rejects_mid_file_markerless_corrupt_and_identity_mismatch(tmp_path):
    mid = tmp_path / "mid-corrupt.jsonl"
    mid.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}) + "\n"
        + json.dumps(_user_input("turn-1", "hello")) + "\n"
        + "not-json-no-marker\n"
        + json.dumps({"type": "response_item", "payload": {"type": "noop"}}) + "\n"
    )
    assert codex_input_installed(str(mid), "thread-1", "turn-1", "hello") is False

    wrong_id = tmp_path / "wrong-id.jsonl"
    _write_history(wrong_id, _user_input("turn-1", "hello"), thread_id="thread-other")
    assert codex_input_installed(str(wrong_id), "thread-1", "turn-1", "hello") is False

    wrong_type = tmp_path / "wrong-type.jsonl"
    wrong_type.write_text(
        json.dumps({"type": "other", "payload": {"id": "thread-1"}}) + "\n"
        + json.dumps(_user_input("turn-1", "hello")) + "\n"
    )
    assert codex_input_installed(str(wrong_type), "thread-1", "turn-1", "hello") is False


@pytest.mark.parametrize("position", ["first", "body", "tail"])
def test_codex_input_installed_rejects_oversized_lines(tmp_path, monkeypatch, position):
    from server.harness import codex_items

    monkeypatch.setattr(codex_items, "NATIVE_LINE_BYTES", 256)
    huge = "x" * 300
    if position == "first":
        rows = [
            {"type": "session_meta", "payload": {"id": "thread-1", "pad": huge}},
            _user_input("turn-1", "hello"),
        ]
    elif position == "body":
        rows = [
            {"type": "session_meta", "payload": {"id": "thread-1"}},
            {"type": "response_item", "payload": {"type": "noop", "pad": huge}},
            _user_input("turn-1", "hello"),
        ]
    else:
        rows = [
            {"type": "session_meta", "payload": {"id": "thread-1"}},
            _user_input("turn-1", "hello"),
            {"type": "response_item", "payload": {"type": "noop", "pad": huge}},
        ]
    path = tmp_path / f"oversized-{position}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello") is False


def test_codex_input_installed_rejects_incomplete_or_malformed_lines(tmp_path):
    path = tmp_path / "incomplete.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "thread-1"}}) + "\n"
        + json.dumps(_user_input("turn-1", "hello")) + "\n"
        + '{"type":"compacted"'
    )
    assert codex_input_installed(str(path), "thread-1", "turn-1", "hello") is False
