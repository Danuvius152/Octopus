"""Tests for the JSONL parser that converts Claude Code sessions to Octopus format."""

import json
import tempfile
from pathlib import Path

import pytest

from server.jsonl_parser import (
    _consolidate_messages,
    _convert_line,
    parse_jsonl_file,
    parse_jsonl_lines,
)
from server.models import MessageContent, MessageRole

pytestmark = pytest.mark.pure_rules


def _make_line(type_: str, role: str, content, session_id: str = "sess-1", **extra):
    data = {
        "type": type_,
        "sessionId": session_id,
        "cwd": "/home/user/project",
        "timestamp": "2026-01-01T00:00:00Z",
        "message": {"role": role, "content": content},
        **extra,
    }
    return json.dumps(data)


@pytest.mark.parametrize("reverse_starts", [False, True])
def test_jsonl_keeps_an_unattributed_result_with_multiple_possible_starts(reverse_starts):
    metadata = {"request_id": "request", "attempt_id": "attempt", "tool_call_id": "call"}
    starts = [{"type": "tool_use", "id": "raw", "name": "Read"}, {"type": "tool_use", "name": "Read"}]
    if reverse_starts:
        starts.reverse()
    result = {"type": "tool_result", "content": "Keep this answer"}
    messages = parse_jsonl_lines([
        _make_line("assistant", "assistant", starts, octopusRuntime=metadata),
        _make_line("user", "user", [result], octopusRuntime=metadata),
    ]).messages
    assert [(msg.type, msg.content) for msg in messages] == [
        ("tool_use", None), ("tool_use", None), ("tool_result", "Keep this answer"),
    ]


def test_jsonl_folds_a_paired_result_into_its_only_start_without_raw_id():
    metadata = {"request_id": "request", "attempt_id": "attempt", "tool_call_id": "call"}
    messages = parse_jsonl_lines([
        _make_line("assistant", "assistant", [{"type": "tool_use", "name": "Read"}], octopusRuntime=metadata),
        _make_line("user", "user", [{"type": "tool_result", "content": "Known answer"}], octopusRuntime=metadata),
    ]).messages
    assert [(msg.type, msg.content) for msg in messages] == [("tool_use", "Known answer")]


class TestConvertLine:
    def test_user_text_string(self):
        data = json.loads(_make_line("user", "user", "hello"))
        result = _convert_line(data)
        assert result is not None
        assert len(result) == 1
        assert result[0].role == MessageRole.user
        assert result[0].type == "text"
        assert result[0].content == "hello"

    def test_user_text_block(self):
        data = json.loads(
            _make_line("user", "user", [{"type": "text", "text": "hello block"}])
        )
        result = _convert_line(data)
        assert result is not None
        assert len(result) == 1
        assert result[0].role == MessageRole.user
        assert result[0].content == "hello block"

    def test_assistant_text_block(self):
        data = json.loads(
            _make_line(
                "assistant", "assistant", [{"type": "text", "text": "I can help"}]
            )
        )
        result = _convert_line(data)
        assert result is not None
        assert len(result) == 1
        assert result[0].role == MessageRole.assistant
        assert result[0].type == "text"
        assert result[0].content == "I can help"

    def test_assistant_tool_use(self):
        data = json.loads(
            _make_line(
                "assistant",
                "assistant",
                [
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "input": {"file_path": "/foo.py"},
                        "id": "toolu_123",
                    }
                ],
            )
        )
        result = _convert_line(data)
        assert result is not None
        assert len(result) == 1
        assert result[0].role == MessageRole.assistant
        assert result[0].type == "tool_use"
        assert result[0].tool_name == "Read"
        assert result[0].tool_input == {"file_path": "/foo.py"}
        assert result[0].tool_use_id == "toolu_123"

    def test_assistant_mixed_blocks(self):
        data = json.loads(
            _make_line(
                "assistant",
                "assistant",
                [
                    {"type": "text", "text": "Let me read that."},
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "input": {"file_path": "/f.py"},
                        "id": "toolu_456",
                    },
                ],
            )
        )
        result = _convert_line(data)
        assert result is not None
        assert len(result) == 2
        assert result[0].type == "text"
        assert result[1].type == "tool_use"

    def test_tool_result(self):
        data = json.loads(
            _make_line(
                "user",
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_123",
                        "content": "file contents here",
                    }
                ],
            )
        )
        result = _convert_line(data)
        assert result is not None
        assert len(result) == 1
        assert result[0].role == MessageRole.tool
        assert result[0].type == "tool_result"
        assert result[0].tool_use_id == "toolu_123"
        assert result[0].content == "file contents here"
        assert result[0].is_error is None

    def test_tool_result_with_error(self):
        data = json.loads(
            _make_line(
                "user",
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_err",
                        "content": "Permission denied",
                        "is_error": True,
                    }
                ],
            )
        )
        result = _convert_line(data)
        assert result is not None
        assert result[0].is_error is True

    def test_skip_queue_operation(self):
        data = {"type": "queue-operation", "data": {}}
        assert _convert_line(data) is None

    def test_skip_unknown_type(self):
        data = {"type": "file-history-snapshot", "snapshot": {}}
        assert _convert_line(data) is None

    def test_skip_progress(self):
        data = {"type": "progress", "sessionId": "abc"}
        assert _convert_line(data) is None

    def test_assistant_thinking_skipped(self):
        """Thinking blocks should be skipped (not text or tool_use)."""
        data = json.loads(
            _make_line(
                "assistant",
                "assistant",
                [{"type": "thinking", "thinking": "hmm..."}],
            )
        )
        assert parse_jsonl_lines([json.dumps(data)]).messages == []


class TestExtractMetadata:
    def test_basic_metadata(self):
        lines = [
            _make_line("user", "user", "hello world", session_id="sid-1")
        ]
        meta = parse_jsonl_lines(lines).metadata
        assert meta.session_id == "sid-1"
        assert meta.cwd == "/home/user/project"
        assert meta.first_user_message == "hello world"
        assert meta.timestamp == "2026-01-01T00:00:00Z"

    def test_skips_non_message_lines(self):
        lines = [
            '{"type": "file-history-snapshot", "snapshot": {}}',
            _make_line("user", "user", "first msg", session_id="s1"),
        ]
        meta = parse_jsonl_lines(lines).metadata
        assert meta.session_id == "s1"
        assert meta.first_user_message == "first msg"


class TestFindPrimarySessionId:
    def test_uses_hint_when_present(self):
        lines = [
            _make_line("user", "user", "stray", session_id="other"),
            _make_line("user", "user", "main1", session_id="target"),
            _make_line("assistant", "assistant", [{"type": "text", "text": "r"}], session_id="target"),
        ]
        assert parse_jsonl_lines(lines, session_id_hint="target").metadata.session_id == "target"

    def test_falls_back_to_most_common(self):
        lines = [
            _make_line("user", "user", "stray", session_id="rare"),
            _make_line("user", "user", "a", session_id="common"),
            _make_line("assistant", "assistant", [{"type": "text", "text": "b"}], session_id="common"),
            _make_line("assistant", "assistant", [{"type": "text", "text": "c"}], session_id="common"),
        ]
        assert parse_jsonl_lines(lines, session_id_hint=None).metadata.session_id == "common"

    def test_hint_not_in_file_uses_most_common(self):
        lines = [
            _make_line("user", "user", "a", session_id="actual"),
            _make_line("assistant", "assistant", [{"type": "text", "text": "b"}], session_id="actual"),
        ]
        assert parse_jsonl_lines(lines, session_id_hint="nonexistent").metadata.session_id == "actual"


class TestConsolidateMessages:
    def test_merges_consecutive_assistant_text(self):
        msgs = [
            MessageContent(role=MessageRole.assistant, type="text", content="Part 1"),
            MessageContent(role=MessageRole.assistant, type="text", content="Part 2"),
        ]
        result = _consolidate_messages(msgs)
        assert len(result) == 1
        assert result[0].content == "Part 1\n\nPart 2"

    def test_merges_consecutive_user_text(self):
        msgs = [
            MessageContent(role=MessageRole.user, type="text", content="Q1"),
            MessageContent(role=MessageRole.user, type="text", content="Q2"),
        ]
        result = _consolidate_messages(msgs)
        assert len(result) == 1
        assert "Q1" in result[0].content
        assert "Q2" in result[0].content

    def test_does_not_merge_different_roles(self):
        msgs = [
            MessageContent(role=MessageRole.user, type="text", content="Q"),
            MessageContent(role=MessageRole.assistant, type="text", content="A"),
        ]
        result = _consolidate_messages(msgs)
        assert len(result) == 2

    def test_folds_tool_result_into_tool_use(self):
        msgs = [
            MessageContent(
                role=MessageRole.assistant, type="tool_use",
                tool_name="Read", tool_input={"path": "/f"}, tool_use_id="t1",
            ),
            MessageContent(
                role=MessageRole.tool, type="tool_result",
                content="file data here", tool_use_id="t1",
            ),
        ]
        result = _consolidate_messages(msgs)
        assert len(result) == 1
        assert result[0].type == "tool_use"
        assert result[0].tool_name == "Read"
        assert result[0].content == "file data here"

    def test_folds_error_tool_result(self):
        msgs = [
            MessageContent(
                role=MessageRole.assistant, type="tool_use",
                tool_name="Bash", tool_input={"cmd": "rm"}, tool_use_id="t2",
            ),
            MessageContent(
                role=MessageRole.tool, type="tool_result",
                content="Permission denied", tool_use_id="t2", is_error=True,
            ),
        ]
        result = _consolidate_messages(msgs)
        assert len(result) == 1
        assert "[error]" in result[0].content

    def test_empty_input(self):
        assert _consolidate_messages([]) == []

    def test_full_turn_consolidation(self):
        """A realistic turn: text + tool_use + tool_result + text merges cleanly."""
        msgs = [
            MessageContent(role=MessageRole.assistant, type="text", content="Let me check."),
            MessageContent(
                role=MessageRole.assistant, type="tool_use",
                tool_name="Read", tool_input={"path": "/f"}, tool_use_id="t1",
            ),
            MessageContent(
                role=MessageRole.tool, type="tool_result",
                content="contents", tool_use_id="t1",
            ),
            MessageContent(role=MessageRole.assistant, type="text", content="Found it!"),
        ]
        result = _consolidate_messages(msgs)
        # text, tool_use (with result folded in), text
        assert len(result) == 3
        assert result[0].type == "text"
        assert result[0].content == "Let me check."
        assert result[1].type == "tool_use"
        assert result[1].content == "contents"
        assert result[2].type == "text"
        assert result[2].content == "Found it!"


class TestParseJsonlLines:
    @pytest.mark.parametrize("content, valid", [
        pytest.param([None], False, id="null-member"),
        pytest.param([{"type": "text", "text": "ok"}, {"type": "text", "text": 42}], False, id="bad-tail"),
        pytest.param([{"type": "image", "source": {"type": "url"}}], False, id="missing-url"),
        pytest.param([{"type": "image", "source": {"type": "content", "content": "wrong"}}], False, id="wrong-source"),
        pytest.param([{"type": "image", "source": {"type": "base64", "media_type": False, "data": "YQ=="}}],
                     False, id="boolean-media-type"),
        pytest.param([{"type": "image", "source": {"type": "base64", "data": "YQ=="}}],
                     False, id="missing-media-type"),
        pytest.param([{"type": "image", "source": {"type": "base64", "media_type": "application/pdf", "data": "YQ=="}}],
                     False, id="non-image-media-type"),
        pytest.param([{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YQ=="}}],
                     True, id="base64-image"),
        pytest.param([{"type": "tool_use", "id": "t", "name": "Read"}], False, id="tool-in-document"),
        pytest.param("plain", True, id="string"),
        pytest.param([{"type": "text", "text": "page"}], True, id="text-block"),
        pytest.param([{"type": "image", "source": {"type": "url", "url": "https://example.org/1.png"}}],
                     True, id="image-block"),
    ])
    @pytest.mark.parametrize("entry", ["session", "result"])
    def test_document_source_must_be_valid_before_selection_or_pairing(self, content, valid, entry):
        document = {"type": "document", "source": {"type": "content", "content": content}}
        if entry == "session":
            parsed = parse_jsonl_lines([
                _make_line("user", "user", [document], session_id="hint", cwd="/document"),
                _make_line("user", "user", "other", session_id="other", cwd="/other"),
            ], session_id_hint="hint")
            assert parsed.metadata.session_id == ("hint" if valid else "other")
            assert parsed.metadata.cwd == ("/document" if valid else "/other")
            assert [m.content for m in parsed.messages] == ([] if valid else ["other"])
        else:
            result = {"type": "tool_result", "tool_use_id": "t"}
            parsed = parse_jsonl_lines([
                _make_line("assistant", "assistant", [{"type": "tool_use", "id": "t", "name": "Read"}]),
                _make_line("user", "user", [{**result, "content": [document]}]),
                _make_line("user", "user", [{**result, "content": "later"}]),
            ])
            expected = [("tool_use", str([document])), ("tool_result", "later")] if valid else [("tool_use", "later")]
            assert [(m.type, m.content) for m in parsed.messages] == expected

    @pytest.mark.parametrize("bad", [None, {"type": "tool_result", "tool_use_id": 42, "content": "bad"}])
    def test_damaged_neighbor_preserves_the_user_boundary_and_valid_blocks(self, bad):
        result = parse_jsonl_lines([
            _make_line("assistant", "assistant", [{"type": "tool_use", "name": "Read", "id": "t"}]),
            _make_line("user", "user", [bad, {"type": "text", "text": "next question"}]),
            _make_line("user", "user", [{"type": "tool_result", "tool_use_id": "t", "content": "later"}, bad]),
        ])
        assert result.metadata.first_user_message == "next question"
        assert [(m.type, m.content) for m in result.messages] == [
            ("tool_use", None), ("text", "next question"), ("tool_result", "later"),
        ]

    @pytest.mark.parametrize("empty", [{}, {"content": None}], ids=["omitted", "null"])
    @pytest.mark.parametrize("raw_id", ["t", None])
    def test_empty_result_closes_its_call_before_a_later_result(self, empty, raw_id):
        row = {} if raw_id else {"octopusRuntime": {"request_id": "r", "attempt_id": "a", "tool_call_id": "c"}}
        start = {"type": "tool_use", "id": raw_id, "name": "Read", "input": {}}
        result = {"type": "tool_result", "tool_use_id": raw_id}
        parsed = parse_jsonl_lines([
            _make_line("assistant", "assistant", [start], **row),
            _make_line("user", "user", [{**result, **empty}], **row),
            _make_line("user", "user", [{**result, "content": "later"}], **row),
        ])
        assert [(m.type, m.tool_use_id, m.content) for m in parsed.messages] == [
            ("tool_use", raw_id, None), ("tool_result", raw_id, "later"),
        ]

    @pytest.mark.parametrize("hint", [None, "bad"])
    @pytest.mark.parametrize("role, block", [
        ("user", {"type": "tool_result"}),
        ("user", {"type": "tool_result", "tool_use_id": None}),
        ("user", {"type": "tool_result", "content": None}),
        ("assistant", {"type": "tool_use", "name": "Read"}),
        ("assistant", {"type": "tool_use", "name": "Read", "id": None}),
        ("assistant", {"type": "tool_use", "name": "Read", "input": {}}),
    ])
    def test_incomplete_unidentified_tool_cannot_determine_the_session(self, role, block, hint):
        bad = _make_line(role, role, [block], session_id="bad", cwd="/wrong", timestamp="wrong")
        parsed = parse_jsonl_lines([
            bad, bad, bad,
            _make_line(role, role, [block], cwd="/wrong", timestamp="wrong"),
            _make_line("user", "user", "kept"),
        ], session_id_hint=hint)
        assert parsed.metadata.session_id == "sess-1"
        assert parsed.metadata.cwd == "/home/user/project"
        assert parsed.metadata.timestamp == "2026-01-01T00:00:00Z"
        assert parsed.metadata.first_user_message == "kept"
        assert [m.content for m in parsed.messages] == ["kept"]

    @pytest.mark.parametrize("raw_id", ["t", None])
    def test_preserves_explicit_null_result_from_writer(self, tmp_path, raw_id):
        from server.jsonl_writer import write_jsonl_file

        path = tmp_path / "session.jsonl"
        write_jsonl_file(path, [
            MessageContent(role=MessageRole.assistant, type="tool_use", tool_name="Read"),
            MessageContent(role=MessageRole.tool, type="tool_result", tool_use_id=raw_id),
        ], "session", "/test")
        start, result = parse_jsonl_file(path).messages
        assert (start.type, start.tool_use_id, start.tool_input) == ("tool_use", None, {})
        assert (result.type, result.tool_use_id, result.content) == ("tool_result", raw_id, None)

    @pytest.mark.parametrize("role, block", [
        ("assistant", {"type": "thinking", "thinking": "private"}),
        ("assistant", {"type": "redacted_thinking", "data": "opaque"}),
        ("user", {"type": "image", "source": {"type": "url", "url": "https://example.org/1.png"}}),
        ("user", {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "plain text"}}),
        ("user", {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "YQ=="}}),
    ])
    def test_valid_non_displayed_message_still_identifies_the_hinted_session(self, role, block):
        result = parse_jsonl_lines([
            _make_line(role, role, [block]),
            _make_line("user", "user", "from another conversation", session_id="stray"),
        ], session_id_hint="sess-1")
        assert result.metadata.session_id == "sess-1"
        assert result.messages == []

    @pytest.mark.parametrize("hint", [None, "bad"])
    @pytest.mark.parametrize("block", [
        {"type": "thinking", "thinking": 42},
        {"type": "thinking"},
        {"type": "redacted_thinking", "data": []},
        {"type": "image", "source": {"type": "url"}},
        {"type": "document", "source": {"type": ["text"], "data": "wrong"}},
        {"type": "document", "source": {"type": "text", "media_type": False, "data": "wrong"}},
        {"type": "document", "source": {"type": "base64", "media_type": "image/png", "data": "YQ=="}},
        {"type": "unknown"},
        {"type": "tool_use", "name": "Read", "input": {"nested": [float("inf")]}},
    ])
    def test_unusable_blocks_cannot_identify_a_session_or_supply_metadata(self, hint, block):
        bad = _make_line("assistant", "assistant", [block], session_id="bad", cwd="/wrong", timestamp="wrong")
        result = parse_jsonl_lines([
            bad, bad, bad,
            _make_line("assistant", "assistant", [block], cwd="/wrong", timestamp="wrong"),
            _make_line("user", "user", "kept"),
        ], session_id_hint=hint)
        assert result.metadata.session_id == "sess-1"
        assert result.metadata.cwd == "/home/user/project"
        assert result.metadata.timestamp == "2026-01-01T00:00:00Z"
        assert [m.content for m in result.messages] == ["kept"]

    @pytest.mark.parametrize("damage", [
        {"tool_use_id": 1}, {"content": 1}, {"content": [None]},
        {"content": [{"type": "search_result", "title": "title", "source": "source", "content": [None]}]},
        {"content": [{"type": "tool_reference", "tool_name": 42}]},
        {"content": [{"type": "tool_use", "name": "Read", "id": "nested"}]},
        {"content": [{"type": "browser_state", "tabs": [None]}]},
        {"content": [{"type": "browser_state", "tabs": [], "state_changes": [{"type": "tab_opened"}]}]},
        {"content": [{"type": "text", "text": "invalid", "metadata": [float("nan")]}]},
        {"content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": 123}}]},
        {"content": [{"type": "thinking", "thinking": 42}]},
        {"content": [{"type": "text", "text": 42}]}, {"is_error": "false"},
        {"octopusRuntime": {}}, {"octopusRuntime": []},
        {"octopusRuntime": {"request_id": "r", "attempt_id": "a", "record": {
            "version": 1, "source": {"kind": "claude", "session_id": "sess-1"},
        }}},
    ])
    def test_invalid_result_cannot_claim_a_valid_tool_call(self, damage):
        bad = {"type": "tool_result", "tool_use_id": "t", "content": "wrong", **damage}
        blocks = [{"type": "text", "text": "real result"}]
        messages = parse_jsonl_lines([
            _make_line("assistant", "assistant", [{"type": "tool_use", "id": "t", "name": "Read"}]),
            _make_line("user", "user", [bad]),
            _make_line("user", "user", [{"type": "tool_result", "tool_use_id": "t", "content": blocks}]),
            _make_line("user", "user", [{"type": "tool_result", "tool_use_id": "other", "content": blocks}]),
        ]).messages
        assert [(m.type, m.tool_use_id, m.content) for m in messages] == [
            ("tool_use", "t", str(blocks)), ("tool_result", "other", blocks),
        ]

    @pytest.mark.parametrize("part", [
        {"type": "search_result", "title": "title", "source": "source", "content": [{"type": "text", "text": "ok"}]},
        {"type": "tool_reference", "tool_name": "Read"},
        {"type": "browser_state", "tabs": [{"tab_id": "1", "active": True, "title": "", "url": ""}],
         "state_changes": [{"type": "tab_opened", "tab_id": "1"},
                           {"type": "download_started", "url": "https://example.org", "download_id": "d"}]},
    ])
    def test_valid_structured_results_still_pair(self, part):
        parsed = parse_jsonl_lines([
            _make_line("assistant", "assistant", [{"type": "tool_use", "id": "t", "name": "Lookup"}]),
            _make_line("user", "user", [{"type": "tool_result", "tool_use_id": "t", "content": [part]}]),
            _make_line("user", "user", [{"type": "tool_result", "tool_use_id": "other", "content": [part]}]),
        ])
        assert [(m.type, m.content) for m in parsed.messages] == [
            ("tool_use", str([part])[:200]), ("tool_result", [part]),
        ]

    def test_valid_start_survives_a_damaged_sibling_and_pairs_by_versioned_identity(self):
        runtime = {"request_id": "r", "attempt_id": "a", "tool_call_id": "t", "record": {
            "version": 1, "source": {"kind": "claude", "session_id": "sess-1"},
        }}
        start = {"type": "tool_use", "name": "Read"}
        messages = parse_jsonl_lines([
            _make_line("assistant", "assistant", [start, {"type": "text", "text": 42}], octopusRuntime=runtime),
            _make_line("user", "user", [{"type": "tool_result", "content": "matched"}], octopusRuntime=runtime),
        ]).messages
        assert [(m.type, m.content) for m in messages] == [("tool_use", "matched")]

    def test_invalid_opening_cannot_claim_a_result(self):
        start = {"type": "tool_use", "id": "t", "name": "Read"}
        messages = parse_jsonl_lines([
            _make_line("user", "assistant", [start]),
            _make_line("assistant", "assistant", [{**start, "name": []}, {"type": "text", "text": 42}]),
            _make_line("assistant", "assistant", [{**start, "input": "bad"}]),
            _make_line("assistant", "assistant", [{**start, "input": None}]),
            _make_line("assistant", "assistant", [{"type": "tool_use", "id": "t"}]),
            _make_line("user", "user", [{"type": "tool_result", "tool_use_id": "t", "content": "unpaired"}]),
        ]).messages
        assert [(m.type, m.content) for m in messages] == [("tool_result", "unpaired")]

    def test_only_valid_messages_choose_the_session_and_supply_metadata(self):
        bad_message = {"type": "user", "sessionId": "bad", "cwd": "/bad", "timestamp": "bad"}
        lines = [
            "null", "3", '"text"', "[]", "{broken", "9" * 5000,
            *(json.dumps({**bad_message, "message": value}) for value in (None, 5, "x", [], {})),
            _make_line("user", "user", "wrong ID", session_id=["bad"]),
            _make_line("user", "user", [{"type": "text", "text": []}], cwd="/bad", timestamp="bad"),
            _make_line("user", "user", "question", timestamp="2026-01-01T08:00:00Z"),
            _make_line("user", "user", "other", session_id="stray"),
            json.dumps({**bad_message, "message": None}),
            _make_line("assistant", "assistant", [{"type": "text", "text": "reply"}],
                       timestamp="2026-01-01T08:00:01Z"),
        ]
        result = parse_jsonl_lines(lines, session_id_hint="bad")
        assert result.metadata.session_id == "sess-1"
        assert result.metadata.cwd == "/home/user/project"
        assert result.metadata.timestamp == "2026-01-01T08:00:00Z"
        assert result.metadata.first_user_message == "question"
        assert [(m.role, m.content, m.created_at) for m in result.messages] == [
            ("user", "question", "2026-01-01T08:00:00Z"),
            ("assistant", "reply", "2026-01-01T08:00:01Z"),
        ]

    def test_full_conversation(self):
        lines = [
            _make_line("user", "user", "hello"),
            _make_line(
                "assistant",
                "assistant",
                [{"type": "text", "text": "Hi there!"}],
            ),
            _make_line(
                "assistant",
                "assistant",
                [
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "input": {"path": "/f"},
                        "id": "t1",
                    }
                ],
            ),
            _make_line(
                "user",
                "user",
                [{"type": "tool_result", "tool_use_id": "t1", "content": "data"}],
            ),
            _make_line(
                "assistant",
                "assistant",
                [{"type": "text", "text": "Done!"}],
            ),
        ]
        result = parse_jsonl_lines(lines)
        assert result.metadata.session_id == "sess-1"
        # After consolidation: user, assistant text, tool_use (with result), assistant text
        assert len(result.messages) == 4
        assert result.messages[0].role == MessageRole.user
        assert result.messages[1].role == MessageRole.assistant
        assert result.messages[1].type == "text"
        assert result.messages[2].role == MessageRole.assistant
        assert result.messages[2].type == "tool_use"
        assert result.messages[2].content == "data"  # tool_result folded in
        assert result.messages[3].role == MessageRole.assistant
        assert result.messages[3].content == "Done!"

    def test_empty_input(self):
        result = parse_jsonl_lines([])
        assert result.messages == []
        assert result.metadata.session_id is None

    def test_filters_by_session_id(self):
        """Messages from a different sessionId (sidechains) are excluded."""
        lines = [
            _make_line("user", "user", "stray msg", session_id="other-sess"),
            _make_line("user", "user", "main msg", session_id="main-sess"),
            _make_line(
                "assistant",
                "assistant",
                [{"type": "text", "text": "reply"}],
                session_id="main-sess",
            ),
        ]
        # main-sess has 2 messages vs other-sess's 1, so it wins
        result = parse_jsonl_lines(lines)
        assert result.metadata.session_id == "main-sess"
        assert len(result.messages) == 2

    def test_filename_hint_overrides_count(self):
        """When called with a hint, it uses that session ID even if fewer messages."""
        lines = [
            _make_line("user", "user", "stray1", session_id="many"),
            _make_line("user", "user", "stray2", session_id="many"),
            _make_line("user", "user", "stray3", session_id="many"),
            _make_line("user", "user", "target msg", session_id="target"),
        ]
        result = parse_jsonl_lines(lines, session_id_hint="target")
        assert result.metadata.session_id == "target"
        assert len(result.messages) == 1

    def test_bad_json_skipped(self):
        lines = [
            "not valid json{{{",
            _make_line("user", "user", "good line"),
        ]
        result = parse_jsonl_lines(lines)
        assert len(result.messages) == 1


class TestParseJsonlFile:
    def test_file_io(self):
        lines = [
            _make_line("user", "user", "from file"),
            _make_line(
                "assistant",
                "assistant",
                [{"type": "text", "text": "response"}],
            ),
        ]
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".jsonl", delete=False
        ) as f:
            for line in lines:
                f.write(line + "\n")
            path = f.name

        try:
            result = parse_jsonl_file(path)
            assert len(result.messages) == 2
            assert result.metadata.session_id == "sess-1"
        finally:
            Path(path).unlink()

    def test_empty_file(self):
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".jsonl", delete=False
        ) as f:
            path = f.name

        try:
            result = parse_jsonl_file(path)
            assert result.messages == []
        finally:
            Path(path).unlink()

    def test_filename_used_as_session_hint(self, tmp_path):
        """The filename stem should be used to resolve the correct session."""
        lines = [
            _make_line("user", "user", "stray", session_id="other-id"),
            _make_line("user", "user", "real msg", session_id="target-id"),
            _make_line(
                "assistant",
                "assistant",
                [{"type": "text", "text": "reply"}],
                session_id="target-id",
            ),
        ]
        path = tmp_path / "target-id.jsonl"
        path.write_text("\n".join(lines) + "\n")

        result = parse_jsonl_file(path)
        assert result.metadata.session_id == "target-id"
        assert len(result.messages) == 2


class TestImportedTimes:
    """An imported transcript keeps the times it actually ran at.

    `octopus handoff` imports a conversation that happened hours or days ago.
    Every JSONL line carries its own timestamp, so stamping the import time
    instead would make the hover time say "all of this happened just now" —
    the same invented-timestamp problem that rows older than the column avoid
    by showing nothing at all.
    """

    def test_each_message_carries_its_own_lines_timestamp(self):
        lines = [
            _make_line("user", "user", "morning question",
                       timestamp="2026-01-01T09:00:00Z"),
            _make_line("assistant", "assistant", [{"type": "text", "text": "answer"}],
                       timestamp="2026-01-01T09:00:07Z"),
        ]
        result = parse_jsonl_lines(lines)
        assert [m.created_at for m in result.messages] == [
            "2026-01-01T09:00:00Z",
            "2026-01-01T09:00:07Z",
        ]

    def test_consolidation_keeps_the_time_of_the_block_it_started(self):
        # Two consecutive assistant texts merge into one message; the merged
        # block began when its first part did.
        lines = [
            _make_line("assistant", "assistant", [{"type": "text", "text": "part one"}],
                       timestamp="2026-01-01T10:00:00Z"),
            _make_line("assistant", "assistant", [{"type": "text", "text": "part two"}],
                       timestamp="2026-01-01T10:00:30Z"),
        ]
        result = parse_jsonl_lines(lines)
        assert len(result.messages) == 1
        assert result.messages[0].created_at == "2026-01-01T10:00:00Z"

    def test_a_tool_use_consolidated_with_its_result_keeps_its_time(self):
        lines = [
            _make_line(
                "assistant", "assistant",
                [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}],
                timestamp="2026-01-01T11:00:00Z",
            ),
            _make_line(
                "user", "user",
                [{"type": "tool_result", "tool_use_id": "t1", "content": "data"}],
                timestamp="2026-01-01T11:00:02Z",
            ),
        ]
        result = parse_jsonl_lines(lines)
        tool = next(m for m in result.messages if m.type == "tool_use")
        assert tool.created_at == "2026-01-01T11:00:00Z"

    def test_a_line_without_a_timestamp_leaves_it_unset(self):
        # Then the persist path stamps "now", which is the best available answer.
        data = json.loads(_make_line("user", "user", "no time"))
        del data["timestamp"]
        result = parse_jsonl_lines([json.dumps(data)])
        assert result.messages[0].created_at is None
