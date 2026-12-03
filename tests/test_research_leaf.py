"""Leaf success requires a provider terminal, even when partial JSON parses."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys

import pytest

from server.harness import Harness, get_harness
from server.research.leaf import LeafRetirementError, run_web_leaf
from server.research.schemas import parse_search
from tests.claude_runtime import PEER
from tests.harness_profiles import process_profile
from tests.native_app_server import until


async def test_unowned_claude_leaf_keeps_echoed_input_terminal_and_cost(tmp_path):
    profile = process_profile(get_harness("claude-code").profile, binary=sys.executable,
        build_turn_argv=lambda context: (
            [sys.executable, "-u", str(PEER), str(tmp_path)], {"cwd": context.working_dir}))
    result = await run_web_leaf(Harness(profile), prompt="Read synthetic source",
        working_dir=str(tmp_path), credential=None, model=None, timeout=.5)
    assert result.error is None
    assert result.text == "Native answer" and result.cost == .002


@pytest.mark.parametrize("cancel", [False, True], ids=["success", "cancel"])
async def test_codex_web_leaf_uses_real_exec_parser_and_retires(tmp_path, monkeypatch, cancel, _hermetic_execution_boundary):
    peer = tmp_path / "codex"
    home = tmp_path / "codex-home"
    home.mkdir()
    started = tmp_path / "exec-invocation.json"
    payload = '[{"claim":"Verified by the fixture","url":"https://example.test/source"}]'
    records = [
        {"type": "thread.started", "thread_id": "web-1"}, {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": payload}},
        {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 8}},
    ]
    peer.write_text(f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "assert not sys.stdin.read()\n"
        f"marker = Path({str(started)!r})\n"
        "marker.with_suffix('.tmp').write_text(json.dumps({"
        "'argv': sys.argv[1:], 'cwd': os.getcwd(), 'home': os.environ['CODEX_HOME'], 'pid': os.getpid()}))\n"
        "marker.with_suffix('.tmp').replace(marker)\n"
        f"{'time.sleep(60)' if cancel else ''}\n"
        f"for frame in {records!r}:\n"
        "    print(json.dumps(frame), flush=True)\n")
    peer.chmod(0o700)
    _hermetic_execution_boundary.allow_fake_executable(peer)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_HOME", str(home))
    operation = asyncio.create_task(run_web_leaf(get_harness("codex"), prompt="Check the source",
        working_dir=str(tmp_path), credential=None, model="fixture-model"))
    try:
        await until(started.exists)
    except BaseException:
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        raise
    launch = json.loads(started.read_text())
    if cancel:
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation, 6)
    else:
        result = await asyncio.wait_for(operation, 6)
        assert result.error is None and result.text == payload
        findings, truncated = parse_search(result.text, angle="fixture angle", max_findings=1)
        assert [(item.claim, item.url, item.angle) for item in findings] == [
            ("Verified by the fixture", "https://example.test/source", "fixture angle")]
        assert not truncated
    argv = launch["argv"]
    assert argv[:2] == ["exec", "--json"] and argv[-2:] == ["--", "Check the source"]
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert "mcp_servers={}" in argv and "tools.web_search=true" in argv
    assert launch["cwd"] == str(tmp_path) and launch["home"] == str(home)
    with pytest.raises(ProcessLookupError):
        os.killpg(launch["pid"], 0)


@pytest.mark.parametrize("ending", ["zero_exit", "error_exit", "success"])
async def test_leaf_eof_keeps_partial_but_requires_success_terminal(tmp_path, ending):
    partial = '[{"claim":"partial claim","url":"https://example.test"}]'
    records = [{"type": "assistant", "message": {"content": [{"type": "text", "text": partial}]}}]
    if ending == "success":
        records.append({"type": "result", "subtype": "success", "result": partial})
    script = "import sys; " + "; ".join(f"print({json.dumps(json.dumps(record))}, flush=True)" for record in records)
    if ending == "error_exit":
        script += "; sys.exit(7)"
    profile = process_profile(
        get_harness("claude-code").profile, binary=sys.executable,
        build_turn_argv=lambda ctx: ([sys.executable, "-c", script], {"cwd": ctx.working_dir}),
        activity_observer=None,
    )
    result = await run_web_leaf(
        Harness(profile), prompt="Read the synthetic provider", working_dir=str(tmp_path), credential=None, model=None,
    )
    assert "partial claim" in result.text
    assert (result.error is None) is (ending == "success")


async def test_successful_leaf_retains_original_run_when_retirement_fails(tmp_path, monkeypatch):
    processes = []
    spawn = asyncio.create_subprocess_exec
    killpg = os.killpg

    async def capture_spawn(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        processes.append(process)
        return process

    def refuse_signal(pgid, sig):
        raise OSError("original process retirement refused")

    records = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "original result"}]}},
        {"type": "result", "subtype": "success", "result": "original result"},
    ]
    script = "import time; " + "; ".join(f"print({json.dumps(json.dumps(record))}, flush=True)" for record in records)
    script += "; time.sleep(60)"
    profile = process_profile(
        get_harness("claude-code").profile, binary=sys.executable, activity_observer=None,
        build_turn_argv=lambda ctx: ([sys.executable, "-c", script], {"cwd": ctx.working_dir}),
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_spawn)
    monkeypatch.setattr(os, "killpg", refuse_signal)
    try:
        with pytest.raises(LeafRetirementError) as caught:
            await run_web_leaf(Harness(profile), prompt="q", working_dir=str(tmp_path), credential=None, model=None)
        assert caught.value.result.text == "original result"
        assert caught.value.result.error is None
        assert caught.value.run.run_lease_id
        assert "original process retirement refused" in str(caught.value.__cause__)
    finally:
        for process in processes:
            if process.returncode is None:
                killpg(process.pid, signal.SIGKILL)
            await asyncio.wait_for(process.wait(), 3)
