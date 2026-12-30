"""Phase 2: the CLAUDE_CODE profile is a faithful port of the legacy
ClaudeCodeBackend — turn argv (asserted *equal* to the old backend's
build_args), event normalization, and the one-shot call.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from server.harness import RunConfig, assembly, get_harness
from server.harness.claude_code import (
    ClaudeEventParser,
    build_oneshot_argv,
    build_turn_argv,
    parse_oneshot_stdout,
)
from server.harness.events import HarnessCredential, HarnessOneshotError
from server.harness.profile import OneShotContext, TurnContext
from tests.harness_profiles import claude_config


@pytest.mark.parametrize("oneshot", [False, True])
@pytest.mark.parametrize("auth_type,selected", [
    ("api_key", "ANTHROPIC_API_KEY"), ("oauth", "CLAUDE_CODE_OAUTH_TOKEN"),
])
def test_selected_credential_overrides_all_host_auth_sources(tmp_path, monkeypatch, oneshot, auth_type, selected):
    names = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
             "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "ANTHROPIC_CUSTOM_HEADERS")
    for name in names:
        monkeypatch.setenv(name, "host-credential")
    secret = 'selected-"secret'
    credential = HarnessCredential(backend="claude-code", auth_type=auth_type, secret=secret)
    if oneshot:
        argv, kw = build_oneshot_argv(OneShotContext(prompt="hello", credential=credential))
    else:
        ctx = _assemble_ctx(prompt="hello", wd=tmp_path, resume=None, credential=credential)
        argv, kw = build_turn_argv(ctx)
    overlay = claude_config(argv, kw, "--settings")
    assert overlay["apiKeyHelper"] == ""
    expected = {name: secret if name == selected else "" for name in names}
    assert overlay["env"] == expected
    assert {name: kw["env"][name] for name in names} == expected
    assert "selected" not in str(argv) + repr(kw["private_settings"])
    assert argv[argv.index("--settings") + 1] == "<private-settings>"
    if oneshot:
        assert argv.index("--settings") < argv.index("--")


@pytest.mark.parametrize("oneshot", [False, True])
def test_host_default_keeps_auth_configuration(tmp_path, monkeypatch, oneshot):
    import os

    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-credential")
    if oneshot:
        argv, kw = build_oneshot_argv(OneShotContext(prompt="hello"))
    else:
        argv, kw = build_turn_argv(_assemble_ctx(prompt="hello", wd=tmp_path, resume=None, credential=None))
    assert "--settings" not in argv
    assert kw["env"]["ANTHROPIC_AUTH_TOKEN"] == os.environ["ANTHROPIC_AUTH_TOKEN"]


@pytest.mark.parametrize("effort", [None, "low", "medium", "high", "xhigh", "max"])
@pytest.mark.parametrize("oneshot", [False, True])
def test_effort_overrides_only_child_environment(tmp_path, monkeypatch, effort, oneshot):
    import os

    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
    if oneshot:
        argv, kw = build_oneshot_argv(OneShotContext(prompt="hello", reasoning_effort=effort))
    else:
        argv, kw = build_turn_argv(TurnContext(
            prompt="hello", working_dir=str(tmp_path), resume_id="original-thread",
            system_prompt="", reasoning_effort=effort, model=None,
            tool_allow=None, tool_deny=None, mcp_servers=[], credential=None,
        ))
        assert argv[argv.index("--resume") + 1] == "original-thread"
    assert kw["env"]["CLAUDE_CODE_EFFORT_LEVEL"] == (effort or "max")
    assert os.environ["CLAUDE_CODE_EFFORT_LEVEL"] == "max"
    if effort:
        assert argv[argv.index("--effort") + 1] == effort
        if oneshot:
            assert argv.index("--effort") < argv.index("--")
    else:
        assert "--effort" not in argv


def test_effort_catalog_covers_aliases_and_custom_models():
    catalog = get_harness("claude-code").profile.model_settings(None)
    for model in [None, "opus", "sonnet", "haiku", "deepseek-flash"]:
        assert catalog.efforts_for(model) == ["low", "medium", "high", "xhigh", "max"]
    assert catalog.default_reasoning_effort is None


def _assemble_ctx(
    *, prompt, wd, resume, credential, model=None, mcp_servers=None,
    tool_allow=None, tool_deny=None, persona=None, connectors=(),
) -> TurnContext:
    config = RunConfig(
        model=model, mcp_servers=mcp_servers, system_prompt=persona,
        tool_allow=tool_allow, tool_deny=tool_deny, connectors=list(connectors),
    )
    return assembly.assemble_turn(get_harness("claude-code").profile, config, prompt, wd, resume, credential)


def test_turn_argv_full_config(tmp_path):
    """A rich config renders the expected `claude --print` command (VM0 shape)
    + the oauth credential env. (The faithful-port-vs-legacy equivalence was
    proven during the migration; this is the standing snapshot.)"""
    ctx = _assemble_ctx(
        prompt="hello", wd=str(tmp_path), resume="resume-1",
        credential=HarnessCredential(backend="claude-code", auth_type="oauth", secret="tok-xyz"),
        model="claude-opus-4-7", mcp_servers=["bg", "ask"],
        tool_deny=["Write"], persona="PERSONA",
    )
    argv, kw = build_turn_argv(ctx)

    assert argv[0] == "claude"
    assert {"--print", "--output-format=stream-json", "--verbose",
            "--dangerously-skip-permissions",
            # Token deltas: without this the UI can't paint until a block is
            # finished (inline-steering.md §3).
            "--include-partial-messages"} <= set(argv)
    assert argv[argv.index("--model") + 1] == "claude-opus-4-7"
    assert "--allowedTools" not in argv
    assert argv[argv.index("--disallowedTools") + 1] == "AskUserQuestion,Write"
    assert argv[argv.index("--resume") + 1] == "resume-1"
    # The prompt is NOT in argv under STREAM_JSON — it's written to stdin as a
    # JSON frame, which is the same channel a mid-turn steer will use
    # (inline-steering.md §6).
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert "hello" not in argv
    assert "--" not in argv
    cfg = claude_config(argv, kw)["mcpServers"]
    assert set(cfg) == {"bg", "ask"}  # only the selected built-ins
    # …and nothing the host has configured for itself: an agent's tool surface
    # is exactly what Octopus gave it, or the per-agent MCP toggles are a lie
    # (and every turn pays for handshakes nobody asked for).
    assert "--strict-mcp-config" in argv
    ap = argv[argv.index("--append-system-prompt") + 1]
    assert ap.startswith("PERSONA") and "Octopus in-app tools" in ap
    assert kw["cwd"] == str(tmp_path)
    assert kw["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-xyz"


def test_turn_argv_api_key_and_minimal(tmp_path):
    ctx = _assemble_ctx(
        prompt="p", wd=str(tmp_path), resume=None,
        credential=HarnessCredential(backend="claude-code", auth_type="api_key", secret="sk-ant-1"),
    )
    argv, kw = build_turn_argv(ctx)
    assert argv[0] == "claude"
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert "p" not in argv  # the prompt goes to stdin, not argv
    assert "--resume" not in argv  # no resume id
    assert "--allowedTools" not in argv  # no allow list
    assert kw["env"]["ANTHROPIC_API_KEY"] == "sk-ant-1"
    # AskUserQuestion is always disabled so the model uses mcp__ask__user.
    di = argv.index("--disallowedTools")
    assert argv[di + 1] == "AskUserQuestion"


# --------------------------------------------------------------------------- #
# Streamed token deltas (inline-steering.md §4 S1)
# --------------------------------------------------------------------------- #


def _delta(text):
    """One `content_block_delta` envelope, exactly as the CLI emits it."""
    return {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
    }


def test_text_deltas_become_text_delta_events():
    p = ClaudeEventParser()
    out = p.parse(_delta("hel"))
    assert [(e.type, e.content) for e in out.events] == [("text_delta", "hel")]


def test_stream_envelope_frames_carry_nothing():
    """Only content_block_delta has new characters; the rest of the streaming
    envelope describes structure the completed `assistant` event already gives
    us, so it must not produce events."""
    p = ClaudeEventParser()
    for frame in (
        "message_start",
        "content_block_start",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ):
        assert p.parse({"type": "stream_event", "event": {"type": frame}}).events == []


def test_thinking_deltas_are_not_streamed():
    """Thinking is persisted but never broadcast, so streaming it would put
    text on screen that the finished turn then hides."""
    p = ClaudeEventParser()
    out = p.parse(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "hmm"},
            },
        }
    )
    assert out.events == []


def test_empty_delta_is_dropped():
    p = ClaudeEventParser()
    assert p.parse(_delta("")).events == []


def test_deltas_do_not_end_the_stream():
    """A delta must never look terminal — the turn is still running."""
    p = ClaudeEventParser()
    assert p.parse(_delta("x")).end_of_stream is False


# --------------------------------------------------------------------------- #
# Event normalization
# --------------------------------------------------------------------------- #


def test_parser_full_turn():
    p = ClaudeEventParser()

    out = p.parse({"type": "system", "subtype": "init", "session_id": "abc"})
    assert [e.type for e in out.events] == ["session_started"]
    assert out.events[0].session_id == "abc"
    assert out.end_of_stream is False

    out = p.parse(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "text", "text": "   "},  # whitespace-only: skipped
                    {"type": "thinking", "thinking": "hmm"},
                    {"type": "tool_use", "name": "Read", "input": {"file": "x"}, "id": "t1"},
                ]
            },
        }
    )
    assert [e.type for e in out.events] == ["text", "thinking", "tool_use"]
    assert out.events[2].tool_name == "Read" and out.events[2].tool_use_id == "t1"

    out = p.parse(
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok", "is_error": False}]},
        }
    )
    assert out.events[0].type == "tool_result" and out.events[0].content == "ok"

    out = p.parse({"type": "result", "total_cost_usd": 0.01, "num_turns": 2})
    assert out.end_of_stream is True
    assert out.events[0].type == "result"
    assert out.events[0].session_id == "abc"  # falls back to captured init id
    assert out.events[0].cost == 0.01


def test_parser_ignores_control_and_unknown():
    p = ClaudeEventParser()
    for kind in ("control_request", "control_response", "rate_limit_event", "stream_event", "mystery"):
        assert p.parse({"type": kind}).events == []


def test_parser_api_retry_401_is_a_fatal_auth_error():
    """The CLI retries a rejected credential 10 times with exponential
    backoff — ~10 minutes of nothing. Cut it short: a 401 retry becomes an
    auth error that ends the stream, so the session manager's reactive
    auth-expiry path fires instead of the idle watchdog
    (harness-credential-reauth.md §4)."""
    p = ClaudeEventParser()
    out = p.parse(
        {
            "type": "system",
            "subtype": "api_retry",
            "attempt": 1,
            "max_retries": 10,
            "retry_delay_ms": 564,
            "error_status": 401,
            "error": "authentication_failed",
        }
    )
    assert [e.type for e in out.events] == ["error"]
    assert out.events[0].is_error is True
    assert out.end_of_stream is True
    assert out.events[0].failure == "auth"
    assert "failure" not in vars(out.events[0])


def test_parser_api_retry_transient_stays_quiet():
    """429/5xx retries are the CLI's own business — it recovers most of the
    time, and the terminal failure (if any) falls through to the
    transient-retry path. Surfacing them would spam the transcript."""
    p = ClaudeEventParser()
    for status, reason in ((429, "rate_limit_error"), (500, "api_error"), (529, "overloaded_error")):
        out = p.parse(
            {"type": "system", "subtype": "api_retry", "error_status": status, "error": reason}
        )
        assert out.events == []
        assert out.end_of_stream is False


# --------------------------------------------------------------------------- #
# One-shot
# --------------------------------------------------------------------------- #


def test_oneshot_argv_and_parse(tmp_path):
    argv, kw = build_oneshot_argv(
        OneShotContext(
            prompt="parse this", model="claude-opus-4-7",
            credential=HarnessCredential(backend="claude-code", auth_type="api_key", secret="sk-1"),
            working_dir=str(tmp_path),
        )
    )
    settings_index = argv.index("--settings")
    assert argv[:settings_index] + argv[settings_index + 2:] == [
        "claude", "--print", "--output-format=json", "--safe-mode", "--tools", "",
        "--model", "claude-opus-4-7", "--", "parse this",
    ]
    assert kw["cwd"] == str(tmp_path)
    assert kw["env"]["ANTHROPIC_API_KEY"] == "sk-1"

    assert parse_oneshot_stdout('{"result":"the answer"}') == "the answer"
    assert parse_oneshot_stdout('{"result":""}') == ""
    with pytest.raises(HarnessOneshotError) as ei:
        parse_oneshot_stdout("not json")
    assert ei.value.code == "bad_output"


def test_a_namespace_that_failed_to_connect_is_reported():
    """The init event lists every MCP server with its status, and a namespace
    that failed to connect used to leave no trace on our side — the only
    evidence was the model saying the tool was unavailable, in prose, inside its
    reply. These namespaces are served by this very process, so a connection
    failure is ours to know about."""
    p = ClaudeEventParser()
    out = p.parse(
        {
            "type": "system",
            "subtype": "init",
            "session_id": "abc",
            "mcp_servers": [
                {"name": "bg", "status": "connected"},
                {"name": "ask", "status": "failed"},
                {"name": "schedule", "status": "needs-auth"},
            ],
        }
    )
    # The run logs this note with credentials masked; the event is unchanged.
    assert [e.type for e in out.events] == ["session_started"]
    assert len(out.diagnostics) == 1
    level, message = out.diagnostics[0]
    assert level == logging.WARNING
    assert "not connected" in message and "count=2" in message
    assert "ask=failed" in message and "schedule=needs-auth" in message


def test_all_namespaces_connected_produce_no_warning():
    p = ClaudeEventParser()
    out = p.parse(
        {
            "type": "system",
            "subtype": "init",
            "session_id": "abc",
            "mcp_servers": [{"name": "bg", "status": "connected"}],
        }
    )
    assert out.diagnostics == []


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", ".hidden", "id*", "a\x00b", "a..b"])
def test_build_turn_argv_rejects_unsafe_resume_id(tmp_path, bad_id):
    ctx = _assemble_ctx(prompt="hello", wd=tmp_path, resume=bad_id, credential=None)
    with pytest.raises(ValueError, match="Unsafe"):
        build_turn_argv(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["../escape", "a/b", ".hidden", "id*", "a\x00b", "a..b"])
async def test_claude_driver_begin_input_rejects_unsafe_resume_id(bad_id):
    from server.harness.claude_code import ClaudeDriver

    driver = ClaudeDriver(get_harness("claude-code").profile)
    with pytest.raises(ValueError, match="Unsafe"):
        await driver.begin_input(None, bad_id, operation="message")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", ".hidden", "id*", "a\x00b"])
def test_claude_driver_and_parser_reject_unsafe_session_id(bad_id):
    from server.harness.claude_code import ClaudeDriver

    driver = ClaudeDriver(get_harness("claude-code").profile)
    init_frame = {"type": "system", "subtype": "init", "session_id": bad_id}
    out_init = driver.receive(init_frame)
    assert out_init.events == []
    assert driver._session_id is None

    result_frame = {"type": "result", "subtype": "success", "session_id": bad_id, "result": "ok"}
    out_res = driver.receive(result_frame)
    assert out_res.events == []
    assert driver._session_id is None

    parser = ClaudeEventParser()
    p_init = parser.parse(init_frame)
    assert p_init.events == []
    assert parser._captured_session_id is None
    p_res = parser.parse(result_frame)
    assert len(p_res.events) == 1 and p_res.events[0].session_id is None


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", ".hidden", "id*", "a\x00b"])
def test_claude_driver_installed_input_history_ignores_unsafe_session_id(tmp_path, monkeypatch, bad_id):
    import json

    from server.harness import claude_code as cc
    from server.harness.claude_code import ClaudeDriver

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    working_dir = "/proj/wd"
    proj = cc._claude_project_dir(working_dir)
    proj.mkdir(parents=True, exist_ok=True)
    # Seed a matching file at the traversal target to prove it is never opened.
    traversed = proj.parent / "escape.jsonl"
    traversed.write_text(
        json.dumps({
            "type": "user",
            "uuid": "in-1",
            "sessionId": bad_id,
            "isSidechain": False,
            "message": {"role": "user", "content": "hello"},
        }) + "\n",
        encoding="utf-8",
    )

    driver = ClaudeDriver(get_harness("claude-code").profile)
    driver._session_id = bad_id
    driver._history_opening = ("in-1", "hello", working_dir)

    opened = False
    real_open = Path.open

    def guard_open(self, *args, **kwargs):
        nonlocal opened
        opened = True
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard_open)
    assert driver.installed_input_history() is None
    assert opened is False


_LEADING_HYPHEN_IDS = ["-p", "--resume", "--dangerously-skip-permissions", "-abc", "-"]


@pytest.mark.parametrize("bad_id", _LEADING_HYPHEN_IDS)
def test_build_turn_argv_rejects_leading_hyphen_resume_id(tmp_path, bad_id):
    ctx = _assemble_ctx(prompt="hello", wd=tmp_path, resume=bad_id, credential=None)
    with pytest.raises(ValueError, match="Unsafe"):
        build_turn_argv(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", _LEADING_HYPHEN_IDS)
async def test_claude_driver_begin_input_rejects_leading_hyphen_resume_id(bad_id):
    from server.harness.claude_code import ClaudeDriver

    driver = ClaudeDriver(get_harness("claude-code").profile)
    with pytest.raises(ValueError, match="Unsafe"):
        await driver.begin_input(None, bad_id, operation="message")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_id", _LEADING_HYPHEN_IDS)
def test_claude_driver_and_parser_reject_leading_hyphen_session_id(bad_id):
    from server.harness.claude_code import ClaudeDriver

    driver = ClaudeDriver(get_harness("claude-code").profile)
    init_frame = {"type": "system", "subtype": "init", "session_id": bad_id}
    assert driver.receive(init_frame).events == []
    assert driver._session_id is None

    result_frame = {"type": "result", "subtype": "success", "session_id": bad_id, "result": "ok"}
    assert driver.receive(result_frame).events == []
    assert driver._session_id is None

    parser = ClaudeEventParser()
    assert parser.parse(init_frame).events == []
    assert parser._captured_session_id is None
    p_res = parser.parse(result_frame)
    assert len(p_res.events) == 1 and p_res.events[0].session_id is None


@pytest.mark.parametrize("bad_id", _LEADING_HYPHEN_IDS)
def test_claude_driver_installed_input_history_ignores_leading_hyphen_id(tmp_path, monkeypatch, bad_id):
    from server.harness import claude_code as cc
    from server.harness.claude_code import ClaudeDriver

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    working_dir = "/proj/wd-hyphen"
    proj = cc._claude_project_dir(working_dir)
    proj.mkdir(parents=True, exist_ok=True)
    driver = ClaudeDriver(get_harness("claude-code").profile)
    driver._session_id = bad_id
    driver._history_opening = ("in-1", "hello", working_dir)

    opened = False
    real_open = Path.open

    def guard_open(self, *args, **kwargs):
        nonlocal opened
        opened = True
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard_open)
    assert driver.installed_input_history() is None
    assert opened is False


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", _LEADING_HYPHEN_IDS)
async def test_claude_harness_run_start_refuses_leading_hyphen_without_spawn(tmp_path, monkeypatch, bad_id):
    spawned = []

    async def forbid_spawn(*args, **kwargs):
        spawned.append((args, kwargs))
        raise AssertionError("subprocess must not be spawned for unsafe resume_id")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbid_spawn)
    harness = get_harness("claude-code")
    run = harness.create_run()
    with pytest.raises(ValueError, match="Unsafe"):
        await run.start("hello", str(tmp_path), resume_id=bad_id)
    assert spawned == []


@pytest.mark.asyncio
@pytest.mark.parametrize("good_id", ["_valid_id", "valid_id_123"])
async def test_claude_accepts_underscore_session_ids(tmp_path, good_id):
    from server.harness.claude_code import ClaudeDriver

    ctx = _assemble_ctx(prompt="hello", wd=tmp_path, resume=good_id, credential=None)
    argv, _ = build_turn_argv(ctx)
    idx = argv.index("--resume")
    assert argv[idx + 1] == good_id

    driver = ClaudeDriver(get_harness("claude-code").profile)
    await driver.begin_input(None, good_id, operation="message")  # type: ignore[arg-type]
    assert driver._session_id == good_id

    parser = ClaudeEventParser()
    out = parser.parse({"type": "system", "subtype": "init", "session_id": good_id})
    assert out.events[0].session_id == good_id
    assert parser._captured_session_id == good_id

    driver2 = ClaudeDriver(get_harness("claude-code").profile)
    driver2.receive({"type": "system", "subtype": "init", "session_id": good_id})
    assert driver2._session_id == good_id


def test_claude_oneshot_rejects_non_dict_json():
    from server.harness.claude_code import parse_oneshot_stdout
    from server.harness.harness import HarnessOneshotError

    for payload in ("null", "[]", "123", '"text"'):
        with pytest.raises(HarnessOneshotError) as exc:
            parse_oneshot_stdout(payload)
        assert exc.value.code == "bad_output"


def test_malformed_stream_fields_leave_the_next_message_and_terminal_readable():
    parser = ClaudeEventParser()
    for frame in (
        {"type": "assistant", "message": None},
        {"type": "user", "message": None},
        {"type": "assistant", "message": {"content": None}},
        {"type": "assistant", "message": {"content": [None, {"type": "text", "text": 3}]}},
        {"type": "stream_event", "event": ["invalid"]},
        {"type": "stream_event", "event": {"type": "content_block_delta", "delta": 1}},
    ):
        output = parser.parse(frame)
        assert not output.events and not output.end_of_stream
    mixed = parser.parse({"type": "assistant", "message": {"content": [None, {"type": "text", "text": "kept"}]}})
    assert mixed.protocol_issue == "malformed_content_block"
    assert [event.content for event in mixed.events] == ["kept"]
    assert parser.parse(_delta("ok")).events[0].content == "ok"
    assert parser.parse({"type": "result", "subtype": "success", "result": "ok"}).end_of_stream
