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


def test_blank_lines_are_skipped_and_all_valid_records_are_parsed(tmp_path, monkeypatch):
    from server.harness import codex_control

    desired = controller_message("active")
    path = tmp_path / "active.jsonl"
    path.write_text(
        "\n   \n"
        + json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + "\n\t\n"
        + json.dumps({"type": "response_item", "payload": {"type": "function_call_output", "output": "x" * 2048}}) + "\n"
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
    # All non-blank lines (session_meta, unrelated record, checkpoint) are parsed.
    assert calls == 3


def test_latest_checkpoint_streams_large_file_with_bounded_memory(tmp_path):
    import tracemalloc

    desired = controller_message("active")
    large = tmp_path / "large-active.jsonl"
    filler = "y" * 3500
    rows = [
        {"type": "session_meta", "payload": {"id": "original"}},
        {"type": "response_item", "payload": developer(desired)},
        *[
            {"type": "response_item", "payload": {"type": "function_call_output", "output": filler}}
            for _ in range(1500)
        ],
    ]
    data = ("\n".join(json.dumps(r) for r in rows) + "\n").encode("utf-8")
    large.write_bytes(data)
    assert len(data) > 5 * 1024 * 1024
    tracemalloc.start()
    try:
        assert _latest_checkpoint(str(large), "original") == desired
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < len(data) // 4


@pytest.mark.parametrize("escaped_reset", [
    r'{"type":"\u0063ompacted","payload":{"replacement_history":[]}}',
    r'{"type":"event_msg","payload":{"type":"\u0074hread_rolled_back"}}',
])
def test_unicode_escaped_reset_and_post_reset_checkpoint(tmp_path, escaped_reset):
    old = controller_message("old")
    new = controller_message("new")
    path = tmp_path / "escaped-reset.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": developer(old)}) + "\n"
        + escaped_reset + "\n"
    )
    assert _latest_checkpoint(str(path), "original") is None

    escaped_new_text = json.dumps(new).replace("octopus_controller", r"\u006fctopus_controller").replace("<", r"\u003c")
    escaped_new_line = (
        '{"type":"response_item","payload":{"type":"message","role":"developer",'
        f'"content":[{{"type":"input_text","text":{escaped_new_text}}}]}}}}'
    )
    after = tmp_path / "escaped-after.jsonl"
    after.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": developer(old)}) + "\n"
        + escaped_reset + "\n"
        + escaped_new_line + "\n"
    )
    assert _latest_checkpoint(str(after), "original") == new


def test_unicode_escaped_legacy_and_compacted_replacement_checkpoint(tmp_path):
    replacement = controller_message("replaced")
    escaped_legacy = (
        '{"type":"response_item","payload":{"type":"message","role":"developer",'
        r'"content":[{"type":"input_text","text":"\u0043urrent Octopus controller snapshot for this turn."}]}}'
    )
    legacy_path = tmp_path / "escaped-legacy.jsonl"
    legacy_path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + escaped_legacy + "\n"
    )
    assert _latest_checkpoint(str(legacy_path), "original") == "legacy"

    escaped_replacement = (
        json.dumps({"type": "compacted", "payload": {"replacement_history": [developer(replacement)]}})
        .replace('"compacted"', r'"\u0063ompacted"')
        .replace("octopus_controller", r"\u006fctopus_controller")
    )
    compacted_path = tmp_path / "escaped-compacted.jsonl"
    compacted_path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": developer(controller_message("old"))}) + "\n"
        + escaped_replacement + "\n"
    )
    assert _latest_checkpoint(str(compacted_path), "original") == replacement


def test_complete_last_line_without_trailing_newline_is_parsed(tmp_path):
    old = controller_message("old")
    new = controller_message("new")
    path = tmp_path / "no-eol-checkpoint.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": developer(old)}) + "\n"
        + json.dumps({"type": "response_item", "payload": developer(new)})
    )
    assert _latest_checkpoint(str(path), "original") == new

    reset_path = tmp_path / "no-eol-reset.jsonl"
    reset_path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": developer(old)}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "thread_rolled_back"}})
    )
    assert _latest_checkpoint(str(reset_path), "original") is None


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
    b"not-json-no-marker",  # markerless corrupt tail without newline
    b"not-json-no-marker\n",  # markerless corrupt tail with newline
    b"not-json-no-marker\n\n   \n",  # markerless corrupt tail followed only by blank lines
    b"\xff\xfe\n",  # invalid UTF-8 with newline
])
def test_truncated_eof_line_returns_none_for_checkpoint_reinject(tmp_path, tail):
    path = tmp_path / "active.jsonl"
    prefix = (
        json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n"
        + json.dumps({"type": "response_item", "payload": developer(controller_message("old"))}) + "\n"
    ).encode("utf-8")
    path.write_bytes(prefix + tail)
    assert _latest_checkpoint(str(path), "original") is None


@pytest.mark.parametrize("corrupt_line", [
    b'{"type":"compacted","broken\n',
    b"not-even-json-without-marker\n",
    b"\xff\xfe\n",
])
def test_mid_file_corrupt_line_raises(tmp_path, corrupt_line):
    path = tmp_path / "active.jsonl"
    prefix = (json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n").encode("utf-8")
    suffix = (json.dumps({"type": "response_item", "payload": developer(controller_message("after"))}) + "\n").encode("utf-8")
    path.write_bytes(prefix + corrupt_line + suffix)
    with pytest.raises((ValueError, UnicodeError)):
        _latest_checkpoint(str(path), "original")


def test_compacted_line_exceeding_native_line_bytes_is_parsed(tmp_path):
    from server.harness.codex_items import NATIVE_LINE_BYTES

    current = controller_message("large-replacement")
    # Construct a single valid compacted line strictly larger than NATIVE_LINE_BYTES
    # (~46.67 MiB) with multiple messages plus a valid controller checkpoint.
    chunk = "a" * 10_000_000
    replacement = [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": chunk}]}
        for _ in range(5)
    ] + [developer(current)]
    compacted_line = json.dumps({"type": "compacted", "payload": {"replacement_history": replacement}})
    assert len(compacted_line.encode("utf-8")) > NATIVE_LINE_BYTES
    path = tmp_path / "huge-compacted.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "session_meta", "payload": {"id": "original"}}) + "\n")
        handle.write(json.dumps({"type": "response_item", "payload": developer(controller_message("old"))}) + "\n")
        handle.write(compacted_line + "\n")
    assert _latest_checkpoint(str(path), "original") == current


def test_missing_or_empty_checkpoint_path_returns_none(tmp_path):
    assert _latest_checkpoint(None, "original") is None
    assert _latest_checkpoint("", "original") is None
    assert _latest_checkpoint(str(tmp_path / "missing.jsonl"), "original") is None
    empty = tmp_path / "empty.jsonl"
    empty.write_text("\n   \n")
    assert _latest_checkpoint(str(empty), "original") is None
