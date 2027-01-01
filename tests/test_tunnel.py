"""Tests for CloudflareTunnel subprocess manager."""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import MagicMock, patch

import pytest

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


def _mock_process_with_lines(lines: list[bytes], *, on_stderr: bool = True):
    """Create a mock process whose stderr (or stdout) yields the given lines."""
    mock = MagicMock()
    mock.returncode = None
    line_iter = iter(lines)

    async def readline():
        try:
            return next(line_iter)
        except StopIteration:
            return b""

    async def empty_readline():
        await asyncio.sleep(100)
        return b""

    if on_stderr:
        mock.stderr = MagicMock()
        mock.stderr.readline = readline
        mock.stdout = MagicMock()
        mock.stdout.readline = empty_readline
    else:
        mock.stdout = MagicMock()
        mock.stdout.readline = readline
        mock.stderr = MagicMock()
        mock.stderr.readline = empty_readline

    mock.terminate = MagicMock()
    mock.kill = MagicMock()

    async def wait():
        mock.returncode = 0

    mock.wait = wait
    return mock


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


class TestCloudflaredStartSuccess:
    @pytest.mark.asyncio
    async def test_parses_url_from_stderr(self):
        tunnel = CloudflareTunnel(port=8000)
        mock_process = _mock_process_with_lines([
            b"2024-01-01T00:00:00Z INF Starting tunnel\n",
            b"2024-01-01T00:00:00Z INF +-------------------------------------------+\n",
            b"2024-01-01T00:00:00Z INF |  https://test-tunnel-abc.trycloudflare.com  |\n",
            b"2024-01-01T00:00:00Z INF +-------------------------------------------+\n",
        ])

        with patch("server.tunnel.shutil.which", return_value="/usr/bin/cloudflared"):
            with patch(
                "server.tunnel.asyncio.create_subprocess_exec",
                return_value=mock_process,
            ):
                result = await tunnel.start(timeout=5.0)

        assert result == "https://test-tunnel-abc.trycloudflare.com"
        assert tunnel.url == "https://test-tunnel-abc.trycloudflare.com"
        await tunnel.stop()

    @pytest.mark.asyncio
    async def test_timeout_when_no_url_found(self):
        tunnel = CloudflareTunnel(port=8000)

        mock_process = MagicMock()
        mock_process.returncode = None
        mock_process.stderr = MagicMock()
        mock_process.stdout = MagicMock()
        mock_process.terminate = MagicMock()
        mock_process.kill = MagicMock()

        async def wait():
            mock_process.returncode = 0

        mock_process.wait = wait

        # Simulate both streams blocking forever (no URL)
        async def readline():
            await asyncio.sleep(100)
            return b""

        mock_process.stderr.readline = readline
        mock_process.stdout.readline = readline

        with patch("server.tunnel.shutil.which", return_value="/usr/bin/cloudflared"):
            with patch(
                "server.tunnel.asyncio.create_subprocess_exec",
                return_value=mock_process,
            ):
                result = await tunnel.start(timeout=0.2)

        assert result is None
        assert tunnel.url is None


# --- Stop tests ---


class TestCloudflaredStop:
    @pytest.mark.asyncio
    async def test_terminates_process(self):
        tunnel = CloudflareTunnel(port=8000)

        mock_process = MagicMock()
        mock_process.returncode = None
        mock_process.terminate = MagicMock()
        mock_process.kill = MagicMock()

        async def wait():
            mock_process.returncode = 0

        mock_process.wait = wait
        tunnel._process = mock_process

        await tunnel.stop()

        mock_process.terminate.assert_called_once()
        assert tunnel._process is None
        assert tunnel.url is None

    @pytest.mark.asyncio
    async def test_kills_if_terminate_hangs(self):
        tunnel = CloudflareTunnel(port=8000)

        mock_process = MagicMock()
        mock_process.returncode = None
        mock_process.terminate = MagicMock()
        mock_process.kill = MagicMock()

        call_count = 0

        async def wait():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Inject the timeout outcome; the stdlib deadline is not the
                # contract under test. stop() must still kill and join once.
                raise TimeoutError
            else:
                mock_process.returncode = -9

        mock_process.wait = wait
        tunnel._process = mock_process

        await tunnel.stop()

        mock_process.terminate.assert_called_once()
        mock_process.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_noop_when_not_started(self):
        tunnel = CloudflareTunnel(port=8000)
        await tunnel.stop()  # Should not raise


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
