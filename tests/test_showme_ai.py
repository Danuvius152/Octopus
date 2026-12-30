from __future__ import annotations

import json
import sys
from dataclasses import replace

import pytest

from server.harness import Harness, get_harness
from server.harness.profile import PARSER_TEXT
from server.showme_ai import (
    _bare_path_fallback,
    _format_messages,
    extract_json,
    resolve_showme_reference,
)
from tests.claude_runtime import SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.harness_profiles import oneshot_with_builder
from tests.native_app_server import ROOT, terminal, until
from tests.native_app_server import inject as inject_native
from tests.native_app_server import native_runtime as native_runtime


class FakeHarness:
    def __init__(self, out: str):
        self.out = out
        self.calls = []

    async def run_oneshot(self, ctx):
        self.calls.append(ctx)
        return self.out


async def _run(harness: FakeHarness, text: str = "this file", messages=None, **kwargs):
    return await resolve_showme_reference(
        text,
        harness=harness,
        model="m",
        credential=None,
        working_dir=kwargs.pop("working_dir", "/tmp/wd"),
        messages=messages if messages is not None else [],
        session_name=kwargs.pop("session_name", "Demo"),
        **kwargs,
    )


# --- Saved tool paths ---


async def _resolve_saved_file(messages, path, damaged):
    async def choose(context):
        if str(path) in context.prompt:
            return json.dumps({"path": str(path)})
        return '{"message":"Which file?"}'

    result = await _run(FakeHarness(""), messages=messages, runner=choose)
    if damaged:
        assert result.path is None and result.message == "Which file?"
    else:
        assert result.path == str(path)


@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("rename", [False, True])
async def test_showme_localizes_only_lossless_codex_patch_paths(native_runtime, tmp_path, damaged, rename):
    manager, db, session, mode, _, _ = native_runtime
    path = tmp_path / "report�.md"
    path.write_text("a real file")
    target = str(path).replace("�", "\ud800") if damaged else str(path)
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Apply patch")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    change = {"path": "old.md" if rename else target, "diff": "+text",
              "kind": {"type": "update", "move_path": target if rename else None}}
    for phase, status in [("started", "inProgress"), ("completed", "completed")]:
        inject_native(tmp_path, {"method": f"item/{phase}", "params": {
            "threadId": ROOT, "turnId": "turn-1", "item": {
                "id": "patch", "type": "fileChange", "status": status, "changes": [change]}}})
    inject_native(tmp_path, terminal())
    assert (await receipt.wait()).outcome.status == "success"
    await _resolve_saved_file(await db.load_messages(session.id), path, damaged)


@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("tool", ["Write", "Read"])
async def test_showme_does_not_reintroduce_damaged_claude_arguments(claude_runtime, tmp_path, damaged, tool):
    manager, db, session, _, _ = claude_runtime
    path = tmp_path / "report�.md"
    path.write_text("a real file")
    target = str(path).replace("�", "\ud800") if damaged else str(path)
    (tmp_path / "claude-plan.json").write_text('{"hold":true}')
    receipt = await manager.start_message(session.id, "Inspect the report")
    source = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    inject(tmp_path, {"type": "assistant", "session_id": SID, "user_message_uuid": source,
        "message": {"id": "request", "content": [{"type": "tool_use", "name": tool, "id": "file",
                                                  "input": {"file_path": target, "path": target}}]}},
        {"type": "result", "session_id": SID, "user_message_uuid": source, "subtype": "success", "is_error": False})
    assert (await receipt.wait()).outcome.status == "success"
    await _resolve_saved_file(await db.load_messages(session.id), path, damaged)


# --- Robust JSON extraction ---


def test_extract_json_bare_object():
    assert extract_json('{"path":"x.md"}') == {"path": "x.md"}


def test_extract_json_strips_markdown_fence_with_lang_tag():
    assert extract_json('```json\n{"path":"x.md"}\n```') == {"path": "x.md"}


def test_extract_json_strips_bare_markdown_fence():
    assert extract_json('```\n{"path":"x.md"}\n```') == {"path": "x.md"}


def test_extract_json_tolerates_surrounding_prose():
    # The defining real-CLI failure mode: Claude adds context before/after.
    raw = 'Looking at the conversation, the file is:\n\n{"path":"README.md"}\n\nHope that helps!'
    assert extract_json(raw) == {"path": "README.md"}


def test_extract_json_returns_none_for_no_object():
    assert extract_json("just prose, no json here at all") is None
    assert extract_json("") is None
    assert extract_json("{ not valid json") is None


@pytest.mark.asyncio
async def test_json_object_in_prose_resolves():
    harness = FakeHarness(
        'Looking at the conversation:\n\n{"path":"docs/plan.md"}\n\nDone.'
    )
    result = await _run(
        harness,
        messages=[{"role": "user", "type": "text", "content": "open the plan"}],
    )
    assert result.path == "docs/plan.md"


@pytest.mark.asyncio
async def test_clarification_message_passes_through():
    harness = FakeHarness('{"message":"Which file do you mean?"}')
    result = await _run(harness, session_name=None)
    assert result.path is None
    assert result.message == "Which file do you mean?"


async def test_showme_does_not_open_a_damaged_path_decoded_from_model_json():
    result = await _run(FakeHarness(r'{"path":"report\ud800.md"}'))
    assert result.path is None and result.message
    question = await _run(FakeHarness(r'{"message":"Which report\udfff?"}'))
    assert question.message == "Which report�?"


@pytest.mark.parametrize(("backend", "field"), [("claude-code", "result"), ("codex", "text")])
@pytest.mark.parametrize("case", ["outer", "inner", "literal", "bytes", "question", "unrelated"])
async def test_showme_checks_native_path_before_oneshot_display(tmp_path, backend, field, case):
    (tmp_path / "report�.md").write_text("a real file")
    reply = {
        "outer": '{"path":"report\ud800.md"}',
        "inner": r'{"path":"report\ud800.md"}',
        "literal": '{"path":"report�.md"}',
        "bytes": '{"path":"report@.md"}',
        "question": '{"message":"Which report\ud800?"}',
        "unrelated": '{"path":"report�.md","detail":"bad\ud800"}',
    }[case]
    wire = json.dumps({field: reply}).encode().replace(b"@", b"\xff")

    def launch(ctx):
        emit = "import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1]))"
        return [sys.executable, "-c", emit, wire.hex()], {"cwd": ctx.working_dir}

    profile = get_harness(backend).profile
    harness = Harness(replace(profile, oneshot=oneshot_with_builder(profile, launch)))
    result = await resolve_showme_reference("this report", harness=harness, model=None, credential=None,
                                            working_dir=str(tmp_path), messages=[])
    if case in ("literal", "unrelated"):
        assert result.path == "report�.md"
    else:
        assert result.path is None and result.message
        if case == "question":
            assert result.message == "Which report�?"


@pytest.mark.asyncio
@pytest.mark.parametrize("injected", [False, True])
async def test_showme_parser_receives_structured_acp_paths(injected):
    harness = FakeHarness('{"path":"docs/plan.md"}')
    result = await _run(harness, messages=[
        {"type": "tool_use", "tool_name": "read_file", "tool_input": {
            "Path": "/reports/draft.md", "_acp": {"kind": "read", "status": "pending"},
        }},
        {"type": "tool_use", "tool_name": "inspect", "tool_input": {
            "path": "/reports/ambiguous.md", "_acp": {"ambiguous_paths": True},
        }},
        {"type": "tool_result", "tool_name": "read_file", "tool_input": {"_acp": {
            "kind": "read", "status": "completed", "locations": [{"path": "/reports/final.md"}],
        }}, "content": "file contents are not a path claim"},
        {"type": "tool_progress", "tool_name": "edit_file", "tool_input": {"_acp": {
            "kind": "edit", "status": "in_progress", "locations": [{"path": "/reports/unfinished.txt"}],
        }}, "content": "progress details stay in the transcript"},
    ], **({"runner": harness.run_oneshot} if injected else {}))
    assert result.path == "docs/plan.md"
    ctx, = harness.calls
    assert ctx.accepted_isolations == PARSER_TEXT
    assert "Assistant used read_file with path='/reports/draft.md'" in ctx.prompt
    assert "Assistant used read_file with path='/reports/final.md'" in ctx.prompt
    assert "Assistant used edit_file with path='/reports/unfinished.txt'" in ctx.prompt
    assert "file contents" not in ctx.prompt
    assert "progress details" not in ctx.prompt
    assert "ambiguous.md" not in ctx.prompt


# --- prompt includes double-check instruction ---


@pytest.mark.asyncio
async def test_prompt_contains_double_check_instruction():
    harness = FakeHarness('{"path":"README.md"}')
    await _run(harness)
    assert harness.calls, "model should have been called"
    prompt = harness.calls[0].prompt
    assert "double-check" in prompt


# --- Bare-path fallback ---


def test_bare_path_fallback_accepts_filename():
    assert _bare_path_fallback("README.md") == "README.md"


def test_bare_path_fallback_accepts_relative_path():
    assert _bare_path_fallback("docs/plan.md") == "docs/plan.md"


def test_bare_path_fallback_strips_trailing_lines():
    # Model says the path then adds a confirmation sentence.
    out = "README.md\nThat's the readme file."
    assert _bare_path_fallback(out) == "README.md"


def test_bare_path_fallback_rejects_prose():
    assert _bare_path_fallback("The README is at README.md") is None
    assert _bare_path_fallback("I'm not sure which file") is None


def test_bare_path_fallback_rejects_without_extension():
    # "README" alone is too ambiguous — could be a misread token.
    assert _bare_path_fallback("README") is None


@pytest.mark.asyncio
async def test_bare_token_response_resolves_as_path():
    # `claude --print` very commonly replies with just the path token.
    harness = FakeHarness("README.md")
    result = await _run(harness)
    assert result.path == "README.md"


# --- Unrecoverable response ---


@pytest.mark.asyncio
async def test_unrecoverable_response_returns_friendly_message():
    harness = FakeHarness("I'm not sure which file you mean — try giving the path.")
    result = await _run(harness)
    assert result.path is None
    assert result.message  # generic fallback


# --- _format_messages helper ---


def test_format_messages_includes_tool_use_with_path():
    out = _format_messages(
        [
            {"role": "user", "type": "text", "content": "show me the plan"},
            {
                "role": "assistant",
                "type": "tool_use",
                "tool_name": "Read",
                "tool_input": {"path": "docs/plan.md"},
            },
        ]
    )
    assert "User: show me the plan" in out
    assert "Read" in out
    assert "docs/plan.md" in out


def test_format_messages_skips_tool_use_without_path():
    out = _format_messages(
        [{"role": "assistant", "type": "tool_use", "tool_name": "Bash", "tool_input": {"command": "ls"}}]
    )
    assert out == ""
