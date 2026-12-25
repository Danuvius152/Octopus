"""The active native segment owns its controller checkpoint.

The retired exec preparation host is gone. Owned process/proof/control behavior
is exercised by the App Server configuration and submission peers.
"""

import json

import pytest

from server.harness.codex_control import (
    _latest_checkpoint,
    controller_message,
    turn_message,
)


def developer(text):
    return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}


def history(tmp_path, *records, identity="original"):
    path = tmp_path / "active.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in [
        {"type": "session_meta", "payload": {"id": identity}}, *records,
    ]) + "\n")
    return str(path)


def test_latest_controller_preserves_unicode_embedded_delimiters_and_turn_context(tmp_path):
    desired = controller_message("原文🙂\n</octopus_controller>\nMore instructions")
    path = history(tmp_path,
        {"type": "response_item", "payload": developer(controller_message("old"))},
        {"type": "response_item", "payload": developer(desired)},
        {"type": "response_item", "payload": developer(turn_message("Turn-specific scope"))})
    assert _latest_checkpoint(path, "original") == desired


@pytest.mark.parametrize("reset", [
    {"type": "compacted", "payload": {"replacement_history": []}},
    {"type": "event_msg", "payload": {"type": "thread_rolled_back"}},
])
def test_discarded_controller_is_not_recovered_from_older_history(tmp_path, reset):
    path = history(tmp_path, {"type": "response_item", "payload": developer(controller_message("old"))}, reset)
    assert _latest_checkpoint(path, "original") is None


def test_compacted_checkpoint_belongs_to_replacement_history(tmp_path):
    current = controller_message("replacement")
    path = history(tmp_path, {"type": "response_item", "payload": developer(controller_message("discarded"))},
        {"type": "compacted", "payload": {"replacement_history": [developer(current)]}})
    assert _latest_checkpoint(path, "original") == current


def test_corrupt_latest_checkpoint_does_not_reuse_an_older_valid_one(tmp_path):
    invalid = controller_message("new").replace("new\n</octopus_controller>", "corrupted\n</octopus_controller>")
    path = history(tmp_path, {"type": "response_item", "payload": developer(controller_message("old"))},
        {"type": "response_item", "payload": developer(invalid)})
    assert _latest_checkpoint(path, "original") == "invalid"


def test_native_history_identity_is_verified_before_reading_a_checkpoint(tmp_path):
    path = history(tmp_path, {"type": "response_item", "payload": developer(controller_message("other"))}, identity="foreign")
    with pytest.raises(RuntimeError, match="identity mismatch"):
        _latest_checkpoint(path, "original")


def test_blank_lines_and_unrelated_records_are_skipped_without_json_loads(tmp_path, monkeypatch):
    from server.harness import codex_control

    desired = controller_message("active")
    path = tmp_path / "active.jsonl"
    path.write_text(
        "\n   \n"
        + json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + "\n\t\n"
        + json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "output": "x" * 2048}}) + "\n"
        + "not-even-json-without-marker\n"
        + json.dumps({"type": "response_item", "payload": developer(desired)}) + "\n"
        + "\n  \n"
    )
    calls = 0
    real_loads = codex_control.json.loads

    def counting_loads(raw, *args, **kwargs):
        nonlocal calls
        calls += 1
        return real_loads(raw, *args, **kwargs)

    monkeypatch.setattr(codex_control.json, "loads", counting_loads)
    assert _latest_checkpoint(str(path), "original") == desired
    # Only session_meta + the marker-bearing controller line should be parsed.
    assert calls == 2


@pytest.mark.parametrize("record", [
    {"type": "response_item", "payload": "not-a-dict"},
    {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": "not-a-list"}},
    {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [None, 123, {"type": "input_text", "text": 456}]}},
    {"type": "compacted", "payload": "not-a-dict"},
    {"type": "compacted", "payload": {"replacement_history": "not-a-list"}},
    {"type": "compacted", "payload": {"replacement_history": [None, {"type": "message", "role": "developer", "content": "bad"}]}},
])
def test_malformed_checkpoint_shapes_do_not_crash(tmp_path, record):
    desired = controller_message("preserved")
    path = history(
        tmp_path,
        {"type": "response_item", "payload": developer(desired)},
        record,
    )
    # Non-compacted malformed records preserve the checkpoint; compacted resets it.
    expected = None if record["type"] == "compacted" else desired
    assert _latest_checkpoint(path, "original") == expected


@pytest.mark.parametrize("tail", [
    b'{"type":"comp',
    b'{"type":"compacted","payload":{"replacement_history":[',
    b'{"type":"response_item","payload":{"type":"message","role":"developer","content":[{"type":"input_text","text":"<octopus_controller',
    b'{"type":"response_item","payload":"\xe4\xb8',  # truncated multi-byte UTF-8
])
def test_truncated_eof_line_returns_none_for_checkpoint_reinject(tmp_path, tail):
    path = tmp_path / "active.jsonl"
    prefix = (
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": developer(controller_message("old"))}) + "\n"
    ).encode("utf-8")
    path.write_bytes(prefix + tail)
    assert _latest_checkpoint(str(path), "original") is None


def test_mid_file_corrupt_marker_line_still_raises(tmp_path):
    path = tmp_path / "active.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + '{"type":"compacted","broken\n'
        + json.dumps({"type": "response_item", "payload": developer(controller_message("after"))}) + "\n"
    )
    with pytest.raises(ValueError):
        _latest_checkpoint(str(path), "original")


def test_missing_or_empty_checkpoint_path_returns_none(tmp_path):
    assert _latest_checkpoint(None, "original") is None
    assert _latest_checkpoint("", "original") is None
    assert _latest_checkpoint(str(tmp_path / "missing.jsonl"), "original") is None
    empty = tmp_path / "empty.jsonl"
    empty.write_text("\n   \n")
    assert _latest_checkpoint(str(empty), "original") is None
