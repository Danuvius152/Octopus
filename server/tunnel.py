"""Cloudflare Tunnel subprocess manager for Octopus."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
from collections.abc import AsyncIterator

from .aio import complete_cleanup, drain_cancelled
from .process_groups import (
    PIPE_DRAIN_TIMEOUT,
    child_environment,
    confirm_group_and_drain,
    drain_process_pipes,
    observe_signal_failure,
    signal_process_group,
    wait_group_exit,
)

logger = logging.getLogger(__name__)

_STOP_GRACE_TIMEOUT = 5.0
_STOP_KILL_TIMEOUT = 3.0

# Regex to capture the trycloudflare.com URL from cloudflared output.
# cloudflared outputs lines like:
#   2024-01-01T00:00:00Z INF |  https://xxx-yyy-zzz.trycloudflare.com  |
_TUNNEL_URL_RE = re.compile(r"(https://[a-zA-Z0-9-]+\.trycloudflare\.com)")


async def _output_lines(stream: asyncio.StreamReader) -> AsyncIterator[str]:
    while True:
        try:
            line = await stream.readline()
        except ValueError:
            # StreamReader discarded an overlong line. Keep draining.
            continue
        except OSError:
            logger.exception("Failed to read cloudflared output")
            return
        if not line:
            return
        if decoded := line.decode("utf-8", errors="replace").strip():
            yield decoded


class CloudflareTunnel:
    """Manages a cloudflared tunnel subprocess.

    Usage:
        tunnel = CloudflareTunnel(port=8000)
        url = await tunnel.start()  # Returns the public URL or None
        ...
        await tunnel.stop()
    """

    def __init__(self, port: int) -> None:
        self._port = port
        self._process: asyncio.subprocess.Process | None = None
        self._url: str | None = None
        self._monitor_task: asyncio.Task | None = None
        self._group_retired = False
        self._retirement_error: BaseException | None = None

    @property
    def url(self) -> str | None:
        """The public tunnel URL, or None if not yet resolved."""
        return self._url

    async def start(self, timeout: float = 60.0) -> str | None:
        """Start cloudflared and wait for the tunnel URL.

        Returns the public URL on success, or None if:
        - cloudflared is not installed
        - the URL could not be parsed within the timeout
        - the process exited unexpectedly

        External cancellation propagates after subprocess cleanup.
        """
        if self._retirement_error is not None:
            raise RuntimeError(
                "Previous cloudflared tunnel cleanup remains unconfirmed"
            ) from self._retirement_error
        if self._process is not None:
            raise RuntimeError("Cloudflare tunnel is already running or awaiting cleanup")

        if not shutil.which("cloudflared"):
            logger.error(
                "cloudflared is not installed. "
                "Install it from https://developers.cloudflare.com/cloudflare-one/"
                "connections/connect-networks/downloads/ "
                "or disable the tunnel with OCTOPUS_ENABLE_TUNNEL=false"
            )
            return None

        try:
            self._process = await asyncio.create_subprocess_exec(
                "cloudflared",
                "tunnel",
                "--url",
                f"http://localhost:{self._port}",
                env=dict(child_environment(os.environ)),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as e:
            logger.error("Failed to start cloudflared: %s", e)
            return None
        self._group_retired = False

        url = None
        try:
            url = await asyncio.wait_for(self._read_until_url(), timeout)
        except TimeoutError:
            logger.error("Timed out waiting for cloudflared tunnel URL (%.0fs)", timeout)
        else:
            if url:
                self._url = url
                return url
            logger.error("Both cloudflared streams ended without a tunnel URL")
        finally:
            if url:
                # Startup readers have retired. Keep both pipes flowing even
                # during shutdown: a paused pipe can delay Process.wait().
                self._monitor_task = asyncio.create_task(self._monitor_output(self._process))
            else:
                await complete_cleanup(self.stop())
        return None

    async def _read_until_url(self) -> str | None:
        assert self._process is not None
        assert self._process.stderr is not None
        assert self._process.stdout is not None

        async def read_stream(stream: asyncio.StreamReader) -> str | None:
            async for decoded in _output_lines(stream):
                logger.info("cloudflared: %s", decoded)
                if match := _TUNNEL_URL_RE.search(decoded):
                    return match.group(1)
            return None

        tasks = {
            asyncio.create_task(read_stream(self._process.stderr)),
            asyncio.create_task(read_stream(self._process.stdout)),
        }
        pending = tasks
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if url := task.result():
                        return url
            return None
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _monitor_output(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None
        assert process.stderr is not None

        async def drain(stream: asyncio.StreamReader) -> None:
            async for decoded in _output_lines(stream):
                logger.debug("cloudflared: %s", decoded)

        await asyncio.gather(drain(process.stdout), drain(process.stderr))
        if process.returncode:
            logger.warning("cloudflared exited with code %d", process.returncode)

    async def stop(self) -> None:
        """Terminate the cloudflared process group within bounded deadlines."""
        process = self._process
        if process is None:
            await drain_cancelled(self._monitor_task, "cloudflared output")
            self._monitor_task = None
            self._url = None
            return

        async def stop_group() -> None:
            if self._group_retired:
                return
            logger.info("Stopping cloudflared tunnel...")
            async with observe_signal_failure(process.pid):
                signaled = signal_process_group(process, signal.SIGTERM)
            if signaled:
                try:
                    await wait_group_exit(process.pid, timeout=_STOP_GRACE_TIMEOUT)
                except TimeoutError:
                    logger.warning("cloudflared did not exit in time, killing process group...")
                else:
                    self._group_retired = True
                    return
            async with observe_signal_failure(process.pid):
                killed = signal_process_group(process, signal.SIGKILL)
            await wait_group_exit(process.pid, timeout=_STOP_KILL_TIMEOUT, after_kill=killed)
            self._group_retired = True

        async def drain() -> None:
            await drain_cancelled(self._monitor_task, "cloudflared output")
            self._monitor_task = None
            try:
                async with asyncio.timeout(PIPE_DRAIN_TIMEOUT):
                    await drain_process_pipes(process)
            except TimeoutError as error:
                raise RuntimeError("cloudflared output pipes or exit did not finish in time") from error

        try:
            await confirm_group_and_drain(stop_group(), drain())
        except BaseException as error:
            self._retirement_error = error
            raise
        self._retirement_error = None
        self._process = None
        self._url = None
        self._group_retired = False
