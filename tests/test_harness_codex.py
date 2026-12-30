"""Phase 3: the CODEX profile is a faithful port of the legacy CodexBackend —
turn argv (asserted *equal* to the old backend's build_args), event
normalization and the model-only one-shot transport.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from server.config import settings
from server.harness import RunConfig, assembly, available_backends, get_harness
from server.harness.codex import (
    build_oneshot_argv,
    parse_oneshot_stdout,
)
from server.harness.codex_app_server import build_argv as build_turn_argv
from server.harness.events import HarnessCredential
from server.harness.profile import OneShotContext
from server.harness.spawn import prepare_spawn
from tests.codex_jsonl import CodexEventParser


def _assemble_ctx(*, prompt, wd, resume, credential, model=None, mcp_servers=None, persona=None):
    config = RunConfig(
        model=model, mcp_servers=mcp_servers, system_prompt=persona,
    )
    return assembly.assemble_turn(get_harness("codex").profile, config, prompt, wd, resume, credential)


@pytest.mark.parametrize("selection", ["configured", "missing", "default", "nonexecutable"])
def test_discovery_and_ordinary_prepare_select_the_same_configured_executable(tmp_path, monkeypatch, selection):
    from server.harness import codex_app_server, spawn

    path_dir = tmp_path / "path"
    path_dir.mkdir()
    configured = tmp_path / "configured-codex"
    generic = path_dir / "codex"
    if selection != "configured":
        generic.write_text("#!/bin/sh\nexit 0\n")
        generic.chmod(0o755)
    if selection in {"configured", "nonexecutable"}:
        configured.write_text("#!/bin/sh\nexit 1\n")
        configured.chmod(0o755 if selection == "configured" else 0o644)
    chosen = "codex" if selection == "default" else str(configured)
    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.setattr(spawn, "fallback_path_dirs", lambda: [])
    monkeypatch.setattr(settings, "codex_app_server_binary", chosen)
    harness = get_harness("codex")
    assert ("codex" in available_backends()) is (selection in {"configured", "default"})
    context = _assemble_ctx(prompt="hello", wd=str(tmp_path), resume=None, credential=None, mcp_servers=[])
    invocation = harness.create_run()
    argv, kwargs = invocation.build_argv("hello", str(tmp_path))
    assert argv[0] == chosen
    # A later configuration change must not change this captured invocation.
    monkeypatch.setattr(settings, "codex_app_server_binary", "another-codex")
    prepared, _ = prepare_spawn(argv, kwargs)
    expected = str(generic) if selection == "default" else str(configured)
    assert prepared[0] == expected
    assert codex_app_server.build_argv(context)[0][0] == "another-codex"


def test_turn_argv_full_config(tmp_path, monkeypatch):
    """A rich config renders the expected `codex exec --json` command + the
    CODEX_HOME credential dir. (Faithful-port equivalence vs the legacy backend
    was proven during the migration; this is the standing snapshot.)"""
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "ambient-test-login")
    home = str(tmp_path / "codexhome")
    ctx = _assemble_ctx(
        prompt="hello", wd=str(tmp_path), resume="resume-1",
        credential=HarnessCredential(backend="codex", auth_type="oauth", home_dir=home),
        model="gpt-5.5", mcp_servers=["ask"], persona="PERSONA",
    )
    argv, kw = build_turn_argv(ctx)
    joined = " ".join(argv)

    assert argv[:2] == ["codex", "app-server"]
    assert "features.goals=false" in argv
    # Only the selected built-ins are rendered as -c overrides.
    assert "mcp_servers.ask.command=" in joined
    assert "mcp_servers.bg.command=" not in joined
    # Effective model, controller, permissions and exact history now travel in
    # the native RPCs, verified by test_codex_app_server_configuration.py.
    assert "hello" not in argv and "resume-1" not in argv
    assert kw["env"]["CODEX_HOME"] == home
    assert kw["env"].get("CODEX_ACCESS_TOKEN") is None


def test_turn_argv_new_turn_and_no_home(tmp_path):
    ctx = _assemble_ctx(
        prompt="p", wd=str(tmp_path), resume=None,
        credential=HarnessCredential(backend="codex", auth_type="oauth", home_dir=None),
    )
    argv, kw = build_turn_argv(ctx)
    assert argv[:2] == ["codex", "app-server"]
    assert "resume" not in argv  # new turn
    assert "p" not in argv
    assert kw["env"].get("CODEX_HOME") == os.environ.get("CODEX_HOME")  # inherit ambient home


# --------------------------------------------------------------------------- #
# Event normalization
# --------------------------------------------------------------------------- #


def test_parser_thread_items_and_completion():
    p = CodexEventParser()

    out = p.parse({"type": "thread.started", "thread_id": "th-1"})
    assert out.events[0].type == "session_started" and out.events[0].session_id == "th-1"

    out = p.parse({"type": "turn.started"})
    assert out.events == [] and out.end_of_stream is False

    out = p.parse({"type": "item.completed", "item": {"type": "agent_message", "text": "hello"}})
    assert out.events[0].type == "text" and out.events[0].content == "hello"

    out = p.parse({
        "type": "item.started",
        "item": {"type": "mcp_tool_call", "id": "i1", "server": "bg", "tool": "run", "arguments": {"command": "ls"}},
    })
    assert out.events[0].type == "tool_use" and out.events[0].tool_name == "mcp__bg__run"

    out = p.parse({"type": "turn.completed", "usage": {"input_tokens": 5}})
    assert out.end_of_stream is True
    assert out.events[0].type == "result" and out.events[0].session_id == "th-1"


def test_parser_turn_failed_and_error():
    p = CodexEventParser()
    out = p.parse({"type": "turn.failed", "error": {"message": "boom"}})
    assert out.end_of_stream is True
    assert out.events[0].type == "result" and out.events[0].is_error and out.events[0].content == "boom"

    out = p.parse({"type": "error", "message": "bad"})
    assert out.events[0].type == "error" and out.events[0].is_error
    assert out.end_of_stream is False  # a stray error doesn't end the turn


def test_parser_command_execution():
    p = CodexEventParser()
    out = p.parse({"type": "item.started", "item": {"type": "command_execution", "id": "c1", "command": "ls"}})
    assert out.events[0].type == "tool_use" and out.events[0].tool_name == "Bash"
    out = p.parse({"type": "item.completed", "item": {"type": "command_execution", "id": "c1", "output": "files", "exit_code": 0}})
    assert out.events[0].type == "tool_result" and out.events[0].is_error is False


# --------------------------------------------------------------------------- #
# One-shot (D2)
# --------------------------------------------------------------------------- #


def test_oneshot_argv(tmp_path, monkeypatch):
    monkeypatch.setattr("server.harness.spawn.which_with_fallback", lambda name: "/fake/bin/codex")
    home = str(tmp_path / "h")
    argv, kw = build_oneshot_argv(
        OneShotContext(
            prompt="parse this", model="gpt-5.5",
            credential=HarnessCredential(backend="codex", auth_type="oauth", home_dir=home),
            working_dir=str(tmp_path),
        )
    )
    assert argv[1] == "-I" and Path(argv[2]).name == "codex_text.py"
    assert "exec" not in argv and "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert kw["cwd"] == str(tmp_path)
    assert kw["control_argv"] == ["/fake/bin/codex", "app-server"]
    assert argv[argv.index("--model") + 1] == "gpt-5.5"
    assert argv[-2:] == ["--", "parse this"]
    assert argv[argv.index("--tier") + 1] == "default"
    assert kw["env"]["CODEX_HOME"] == home


def test_oneshot_extracts_only_the_completed_text_envelope():
    assert parse_oneshot_stdout(json.dumps({"text": '{"name":"x"}'})) == '{"name":"x"}'
    assert parse_oneshot_stdout("garbage\n{not json") == ""  # nothing extractable
    assert parse_oneshot_stdout('{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}') == ""


def test_toml_basic_string_escapes_del():
    from server.harness.codex import _toml_basic_string

    assert _toml_basic_string("a\x7fb") == '"a\\u007fb"'


@pytest.mark.parametrize("frame", [
    {"id": True, "result": {}}, {"id": 1.0, "result": {}}, {"id": 1, "result": []},
    {"id": 1, "result": {}, "error": {}}, {"id": 1, "method": "notice", "result": {}},
    {"method": "notice", "params": []},
])
async def test_quota_and_acp_do_not_consume_malformed_envelopes(frame):
    import asyncio
    from types import SimpleNamespace

    from server.harness import _agy_acp_codec, quota

    with pytest.raises(_agy_acp_codec.AcpProtocolError):
        _agy_acp_codec.require_envelope({"jsonrpc": "2.0", **frame})

    class Sink:
        def write(self, data):
            writes.append(json.loads(data))

        async def drain(self):
            pass

    writes = []
    reader = asyncio.StreamReader()
    for response in [frame, {"id": 1, "result": {}}]:
        reader.feed_data(json.dumps(response).encode() + b"\n")
    reader.feed_eof()
    with pytest.raises(ValueError):
        await quota.codex_read(SimpleNamespace(stdin=Sink(), stdout=reader), None)
    assert [request["method"] for request in writes] == ["initialize"]


@pytest.mark.asyncio
async def test_codex_rpc_receive_handles_unhashable_id_and_non_dict_error():
    from server.harness.codex_rpc import (
        NativeProtocolError,
        NativeRpcError,
        RpcConnection,
    )

    conn = RpcConnection()
    req = conn.request("test/method", {})
    with req:
        conn.receive({"id": ["unhashable"], "result": {}}, format_error=lambda err: err)
        conn.receive({"id": req.identifier, "error": "boom"}, format_error=lambda err: err)
        with pytest.raises(NativeProtocolError, match="Malformed native RPC error"):
            await req.response
    assert NativeRpcError("bad", diagnostic={}).provider_error == {"message": None}  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [{"result": []}, {"error": {"code": -32602}, "result": {}}, {"result": {}, "params": {}}])
async def test_invalid_response_only_fails_its_own_waiter(bad):
    from server.harness.codex_rpc import NativeProtocolError, RpcConnection

    connection = RpcConnection()
    with connection.request("one", {}) as first, connection.request("two", {}) as second:
        connection.receive({"id": first.identifier, **bad}, format_error=dict)
        with pytest.raises(NativeProtocolError, match="Malformed"):
            await first.response
        assert not second.response.done()
        connection.receive({"id": second.identifier, "result": {"ok": True}}, format_error=dict)
        assert await second.response == {"ok": True}


def test_native_wire_escapes_only_invalid_utf8_and_counts_emitted_bytes(monkeypatch):
    from server.harness import _agy_acp_codec, codex_rpc

    params = {"text": "中🙂\ud800尾"}
    for module, limit, encode in (
        (codex_rpc, "FRAME_LIMIT_BYTES", lambda: codex_rpc.encode_frame("id", "turn/start", params)),
        (_agy_acp_codec, "FRAME_LIMIT", lambda: _agy_acp_codec.encode_frame(method="session/prompt", params=params)),
    ):
        wire = encode()
        assert b"\\ud800" in wire and "中🙂".encode() in wire and json.loads(wire)["params"] == params
        monkeypatch.setattr(module, limit, len(wire) - 1)
        with pytest.raises(ValueError, match="limit"):
            encode()
