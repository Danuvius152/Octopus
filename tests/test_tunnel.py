"""Tests for CloudflareTunnel subprocess manager."""

from __future__ import annotations

import asyncio
import os
import sys
from unittest.mock import patch

import pytest

from server import tunnel as tunnel_mod
from server.process_groups import group_has_live_members_after_kill
from server.tunnel import _TUNNEL_URL_RE, CloudflareTunnel

# --- Regex tests ---


class TestTunnelUrlRegex:
    def test_matches_standard_url(self):
        line = (
            "2024-01-01T00:00:00Z INF |  "
            "https://some-random-words.trycloudflare.com  |"
        )
        match = _TUNNEL_URL_RE.search(line)
        assert match is not None
        assert match.group(1) == "https://some-random-words.trycloudflare.com"

    def test_matches_bare_url(self):
        line = "https://abc-def-ghi.trycloudflare.com"
        match = _TUNNEL_URL_RE.search(line)
        assert match is not None
        assert match.group(1) == "https://abc-def-ghi.trycloudflare.com"

    def test_no_match_on_unrelated_line(self):
        line = "2024-01-01T00:00:00Z INF Starting tunnel"
        assert _TUNNEL_URL_RE.search(line) is None

    def test_no_match_on_different_domain(self):
        line = "https://example.com/some-path"
        assert _TUNNEL_URL_RE.search(line) is None

    def test_matches_with_numbers_in_subdomain(self):
        line = "https://abc-123-def-456.trycloudflare.com"
        match = _TUNNEL_URL_RE.search(line)
        assert match is not None
        assert match.group(1) == "https://abc-123-def-456.trycloudflare.com"


# --- Not-installed / OS error tests ---


class TestCloudflaredNotInstalled:
    @pytest.mark.asyncio
    async def test_returns_none_when_not_installed(self):
        tunnel = CloudflareTunnel(port=8000)
        with patch("server.tunnel.shutil.which", return_value=None):
            result = await tunnel.start()
        assert result is None
        assert tunnel.url is None

    @pytest.mark.asyncio
    async def test_returns_none_on_os_error(self):
        tunnel = CloudflareTunnel(port=8000)
        with patch("server.tunnel.shutil.which", return_value="/usr/bin/cloudflared"):
            with patch(
                "server.tunnel.asyncio.create_subprocess_exec",
                side_effect=OSError("exec failed"),
            ):
                result = await tunnel.start()
        assert result is None


# --- Successful start tests ---


_TUNNEL_URL = "https://isolated.trycloudflare.com"


async def _until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.fixture
async def cloudflared(tmp_path, monkeypatch):
    # Keep the real subprocess pipes, with stdin as a test-only control channel.
    executable = tmp_path / "cloudflared"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "for command in sys.stdin:\n"
        "    action, fd = command.split()\n"
        "    if action == 'close': os.close(int(fd))\n"
        f"    if action == 'url': os.write(int(fd), b'{_TUNNEL_URL}\\n')\n"
        "    if action == 'drain':\n"
        "        for _ in range(512): os.write(int(fd), b'x' * 1024 + b'\\n')\n"
        f"        open({str(tmp_path / 'drained')!r}, 'w').close()\n"
        "    if action == 'ignore_term':\n"
        "        import signal\n"
        "        signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"        open({str(tmp_path / 'ignored')!r}, 'w').close()\n"
        "    if action == 'spawn_holder':\n"
        "        import subprocess\n"
        "        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL, stdout=1, stderr=2)\n"
        f"        open({str(tmp_path / 'holder_pid')!r}, 'w').write(str(child.pid))\n"
        "    if action == 'exit':\n"
        "        sys.exit(0)\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    spawn = asyncio.create_subprocess_exec
    tunnel = CloudflareTunnel(8000)
    process = start = None

    async def begin(timeout=4, *, prefill=None):
        nonlocal start
        launched = asyncio.get_running_loop().create_future()

        async def launch(*args, **kwargs):
            nonlocal process
            process = await spawn(*args, stdin=asyncio.subprocess.PIPE, **kwargs)
            if prefill is not None:
                await prefill(process)
            launched.set_result(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        start = asyncio.create_task(tunnel.start(timeout))
        # The observer may time out or leave without cancelling publication.
        await asyncio.wait({start, launched}, timeout=4, return_when=asyncio.FIRST_COMPLETED)
        if start.done():
            start.result()
        assert launched.done(), "cloudflared did not launch"
        return tunnel, start, launched.result()

    try:
        yield begin
    finally:
        if start is not None:
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
        await tunnel.stop()
        # During prefill the child still belongs to the fixture.
        if process is not None and process.returncode is None:
            process.stdin.close()
            await process.wait()


@pytest.mark.parametrize("closed", [1, 2])
async def test_tunnel_accepts_url_after_other_pipe_closes(cloudflared, closed, tmp_path):
    tunnel, start, process = await cloudflared()
    pipe = process.stdout if closed == 1 else process.stderr
    process.stdin.write(f"close {closed}\n".encode())
    await _until(pipe.at_eof)
    assert not start.done()
    process.stdin.write(f"url {3 - closed}\n".encode())
    assert await start == tunnel.url == _TUNNEL_URL
    process.stdin.write(f"drain {3 - closed}\n".encode())
    await _until((tmp_path / "drained").exists)
    await tunnel.stop()
    assert process.returncode is not None
    assert tunnel.url is None


async def test_tunnel_drains_both_pipes_after_start(cloudflared, tmp_path):
    tunnel, start, process = await cloudflared()
    process.stdin.write(b"url 2\n")
    assert await start == _TUNNEL_URL
    marker = tmp_path / "drained"
    for fd in (1, 2):
        process.stdin.write(f"drain {fd}\n".encode())
        await _until(marker.exists)
        marker.unlink()
    await tunnel.stop()
    assert process.returncode is not None


@pytest.mark.parametrize("closed", [1, 2])
async def test_tunnel_prefers_url_to_simultaneous_eof(cloudflared, closed):
    async def prefill(process):
        # Hold launch until both startup readers can finish without suspending.
        process.stdin.write(f"url {3 - closed}\nclose {closed}\n".encode())
        pipe = process.stdout if closed == 1 else process.stderr
        await _until(pipe.at_eof)

    tunnel, start, process = await cloudflared(prefill=prefill)
    assert await start == tunnel.url == _TUNNEL_URL
    await tunnel.stop()
    assert process.returncode is not None


@pytest.mark.parametrize("ending", ["both_eof", "cancel", "timeout"])
async def test_tunnel_retires_startup(cloudflared, ending):
    before = asyncio.all_tasks()
    loop = asyncio.get_running_loop()
    timeout = 1.0 if ending == "timeout" else 10.0
    tunnel, start, process = await cloudflared(timeout)
    began = loop.time()
    if ending == "timeout":
        # Spend most of the original budget before closing one pipe.
        await asyncio.sleep(0.65)
    process.stdin.write(b"close 1\n")
    await _until(process.stdout.at_eof)
    assert not start.done()
    if ending == "cancel":
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
    elif ending == "both_eof":
        process.stdin.write(b"close 2\n")
        assert await asyncio.wait_for(start, 2) is None
    else:
        assert await asyncio.wait_for(start, 1) is None
        assert 0.95 <= loop.time() - began < 1.5
    assert tunnel.url is None
    assert process.returncode is not None
    assert not (asyncio.all_tasks() - before)


# --- Real subprocess process-group retirement tests ---


def _assert_pid_exited(pid: int) -> None:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:
        state = stat.read().rsplit(")", 1)[1].split()[0]
    assert state in {"Z", "X"}, f"pid {pid} still alive in state {state}"


async def test_tunnel_runs_in_own_process_group_and_escalates_sigterm(cloudflared, tmp_path, monkeypatch):
    monkeypatch.setattr(tunnel_mod, "_STOP_GRACE_TIMEOUT", 0.15)
    tunnel, start, process = await cloudflared()
    assert os.getpgid(process.pid) == process.pid
    process.stdin.write(b"url 2\nignore_term 0\n")
    assert await start == _TUNNEL_URL
    await _until((tmp_path / "ignored").exists)
    await asyncio.wait_for(tunnel.stop(), timeout=3)
    assert process.returncode is not None
    assert not group_has_live_members_after_kill(process.pid)
    assert tunnel.url is None


async def test_tunnel_stop_kills_descendant_holding_pipes_after_leader_exit(cloudflared, tmp_path):
    tunnel, start, process = await cloudflared()
    process.stdin.write(b"url 2\nspawn_holder 0\n")
    assert await start == _TUNNEL_URL
    holder_file = tmp_path / "holder_pid"
    await _until(holder_file.exists)
    holder_pid = int(holder_file.read_text())
    process.stdin.write(b"exit 0\n")
    await _until(lambda: process.returncode is not None)
    # Leader exited, descendant still holds stdout/stderr open.
    await asyncio.wait_for(tunnel.stop(), timeout=10)
    assert not group_has_live_members_after_kill(process.pid)
    _assert_pid_exited(holder_pid)
    assert tunnel.url is None


async def test_tunnel_cancel_startup_kills_descendant_holding_pipes(cloudflared, tmp_path):
    before = asyncio.all_tasks()
    tunnel, start, process = await cloudflared(timeout=10.0)
    process.stdin.write(b"spawn_holder 0\n")
    holder_file = tmp_path / "holder_pid"
    await _until(holder_file.exists)
    holder_pid = int(holder_file.read_text())
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(start, timeout=10)
    assert not group_has_live_members_after_kill(process.pid)
    _assert_pid_exited(holder_pid)
    assert tunnel.url is None
    assert not (asyncio.all_tasks() - before)


async def test_tunnel_unconfirmed_retirement_blocks_restart_until_stop_succeeds(cloudflared, monkeypatch):
    tunnel, start, process = await cloudflared(timeout=0.3)
    real_wait = tunnel_mod.wait_group_exit
    fail = True

    async def failing_wait(pgid, *, timeout, after_kill=False):
        if fail:
            raise TimeoutError("group exit unconfirmed")
        await real_wait(pgid, timeout=timeout, after_kill=after_kill)

    monkeypatch.setattr(tunnel_mod, "wait_group_exit", failing_wait)
    with pytest.raises(TimeoutError, match="group exit unconfirmed"):
        await asyncio.wait_for(start, timeout=4)
    assert tunnel._process is process
    with pytest.raises(RuntimeError, match="unconfirmed"):
        await tunnel.start(timeout=1.0)
    fail = False
    await asyncio.wait_for(tunnel.stop(), timeout=4)
    assert tunnel._process is None
    assert not group_has_live_members_after_kill(process.pid)


async def test_tunnel_stop_noop_when_not_started():
    tunnel = CloudflareTunnel(port=8000)
    await tunnel.stop()


# --- CLI / Config tests ---


class TestCliTunnelFlag:
    def test_serve_with_tunnel_flag(self):
        from server.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(["serve", "--tunnel"])
        assert args.tunnel is True

    def test_serve_without_tunnel_flag(self):
        from server.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(["serve"])
        assert args.tunnel is None

    def test_tunnel_flag_sets_env_var(self, monkeypatch, tmp_path):
        """--tunnel sets OCTOPUS_ENABLE_TUNNEL env var so it survives uvicorn reload."""
        import os
        from unittest.mock import patch as _patch

        from server.cli import build_parser, do_serve
        from tests.test_service_runtime import installation_settings

        monkeypatch.delenv("OCTOPUS_ENABLE_TUNNEL", raising=False)
        config, _ = installation_settings(tmp_path / "installation")
        monkeypatch.setattr("server.config.settings", config)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))

        parser = build_parser()
        args = parser.parse_args(["serve", "--tunnel"])

        # Keep real profile detection while preventing the isolated server start.
        with _patch("server.main.run") as run:
            do_serve(args)
        run.assert_called_once_with()

        assert os.environ.get("OCTOPUS_ENABLE_TUNNEL") == "true"

        # Cleanup
        monkeypatch.delenv("OCTOPUS_ENABLE_TUNNEL", raising=False)


class TestConfigEnableTunnel:
    def test_default_is_false(self, monkeypatch):
        monkeypatch.delenv("OCTOPUS_ENABLE_TUNNEL", raising=False)
        from server.config import Settings

        s = Settings(auth_token="test")
        assert s.enable_tunnel is False
