"""Run-private settings for the Antigravity native ask server."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from ._agy_mcp_config import (
    EXECUTABLE_CHANGED,
    LAUNCH_MOUNTED,
    LAUNCH_PERMIT,
    LAUNCH_READY,
    LAUNCH_VERIFIED,
    MIGRATION_REQUIRED,
    config_revision,
)
from .antigravity_execution import (
    AcpExecutionObservation,
    ObservationMountUnavailable,
    executable_changed,
)
from .events import HarnessDeadlineExceeded, HarnessPreparationError
from .managed_process import ManagedExecutionTimeout, ManagedProcesses
from .profile import (
    MCP_ANSWER_GRACE_SECONDS,
    McpServerEntry,
    PreparedExecutable,
    TurnContext,
)

_NATIVE_CONNECTION_TIMEOUT = 300
_SETTINGS_PREPARATION_TIMEOUT = 15.0
_UNAVAILABLE = "agy_mcp_settings_unavailable"
_SETTINGS_CHECK = Path(__file__).with_name("_agy_mcp_config.py")
_MIGRATION_MESSAGE = (
    "Complete Antigravity's native configuration migration in the service account "
    "before enabling its private MCP settings."
)


def _write_private_json(path: Path, value: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(value, stream)


class AntigravityAskSettings:
    def __init__(self, wrapper: str, entry: McpServerEntry, timeout: int, *,
                 acp_keys: frozenset[str] = frozenset()) -> None:
        self._wrapper = wrapper
        self._acp_keys = acp_keys
        self.entry = entry
        self._timeout = timeout
        self._prepared: tuple[Path, dict] | None = None
        self._prepare_by: float | None = None
        self._directory: tempfile.TemporaryDirectory[str] | None = None
        self.observation: AcpExecutionObservation | None = None

    @classmethod
    def for_turn(cls, wrapper: str | None, context: TurnContext) -> AntigravityAskSettings | None:
        if not wrapper:
            return None
        entry = next((entry for entry in context.mcp_servers
                      if entry.key == "ask" and entry.is_http and entry.tool_timeout_seconds is not None), None)
        if entry is None:
            return None
        assert entry.tool_timeout_seconds is not None
        limits = [entry.tool_timeout_seconds] if entry.tool_timeout_seconds else []
        if context.turn_deadline is not None:
            remaining = max(0, math.ceil(context.turn_deadline - time.monotonic()))
            limits.append(remaining + MCP_ANSWER_GRACE_SECONDS)
        timeout = max(_NATIVE_CONNECTION_TIMEOUT, min(limits)) if limits else -1
        return cls(wrapper, entry, timeout, acp_keys=frozenset(
            server.key for server in context.mcp_servers if server is not entry
        ))

    @property
    def materialized(self) -> bool:
        return self._directory is not None

    async def prepare(self, *, deadline: float | None,
                      track_retirement: Callable[[asyncio.Future[None]], None],
                      processes: ManagedProcesses | None) -> None:
        async def collect(process: asyncio.subprocess.Process) -> tuple[Path, dict]:
            data, _ = await process.communicate()
            if process.returncode != 0:
                if data == MIGRATION_REQUIRED:
                    raise HarnessPreparationError(_MIGRATION_MESSAGE, error_code=_UNAVAILABLE)
                raise HarnessPreparationError("Antigravity could not read its native MCP settings.", error_code=_UNAVAILABLE)
            directory, config = json.loads(data)
            return Path(directory), config

        now = time.monotonic()
        self._prepare_by = now + _SETTINGS_PREPARATION_TIMEOUT
        if deadline is not None:
            self._prepare_by = min(self._prepare_by, deadline)
        timeout = max(0, self._prepare_by - now)
        if processes is None:
            raise RuntimeError("Antigravity MCP preparation requires a Harness short-process owner")
        try:
            with processes.admit(timeout) as operation:
                track_retirement(operation.retired)
                self._prepared = await processes.run(operation, [sys.executable, "-I", str(_SETTINGS_CHECK)], {}, collect,
                                                      authorize=None, diagnostic_secrets=())
        except ManagedExecutionTimeout as error:
            if deadline is not None and time.monotonic() >= deadline:
                raise HarnessDeadlineExceeded("The original turn deadline passed") from error
            raise HarnessPreparationError("Antigravity MCP settings preparation timed out.", error_code=_UNAVAILABLE) from error

    def materialize(self, argv: list[str], *, working_dir: str, executable: PreparedExecutable | None = None) -> list[str]:
        wrapper = shutil.which(self._wrapper)
        if wrapper is None:
            raise HarnessPreparationError("The configured Antigravity MCP mount helper is unavailable.",
                                          error_code=_UNAVAILABLE)
        if executable is None:
            raise executable_changed(before_mount=True)
        try:
            if self._prepared is None or self._prepare_by is None:
                raise ValueError("the Antigravity MCP settings were not prepared")
            native_dir, original = self._prepared
            config = {**original, "mcpServers": dict(original.get("mcpServers", {}))}
            # A fallback launch must preserve the same namespace ownership.
            for key in self._acp_keys:
                config["mcpServers"].pop(key, None)
            work = Path(working_dir).resolve()
            self._directory = tempfile.TemporaryDirectory(prefix="octopus-agy-mcp-")
            private_root = Path(self._directory.name)
            gemini_dir = private_root / "gemini"
            (gemini_dir / "config").mkdir(parents=True, mode=0o700)
            app_data = os.path.relpath(Path.home() / ".gemini/antigravity-cli", gemini_dir)
            guard = private_root / "guard.json"
            _write_private_json(guard, {
                "observe": self.observation is not None,
                "directory": str(native_dir), "cwd": str(work), "revision": config_revision(original),
                "deadline": self._prepare_by, "executable": executable.path,
                "executable_revision": executable.revision,
            })
            overlay = private_root / "overlay"
            overlay.mkdir(mode=0o700)
            entry: dict[str, object]
            if self._timeout < 0:
                # The stdio child bounds connection preparation on every connection.
                bridge_config = private_root / "ask.json"
                _write_private_json(bridge_config, {
                    "url": self.entry.url, "bearer": self.entry.credential,
                    "setup_timeout": _NATIVE_CONNECTION_TIMEOUT,
                })
                entry = {"command": sys.executable,
                         "args": [str(Path(__file__).with_name("_agy_ask_stdio.py")), str(bridge_config)]}
            else:
                entry = {"serverUrl": self.entry.url, "headers": {"Authorization": f"Bearer {self.entry.credential}"}}
            config["mcpServers"][self.entry.key] = dict(entry, timeoutSeconds=self._timeout)
            _write_private_json(overlay / "mcp_config.json", config)
        except (OSError, ValueError) as exc:
            self.close()
            raise HarnessPreparationError("Antigravity could not prepare its private MCP settings.",
                                          error_code=_UNAVAILABLE) from exc
        return [sys.executable, "-I", str(_SETTINGS_CHECK), str(guard),
                wrapper, "--dev-bind", "/", "/", "--overlay-src", str(native_dir),
                "--overlay-src", str(overlay), "--tmp-overlay", str(gemini_dir / "config"),
                "--", executable.path, *argv[1:], "--gemini-dir", str(gemini_dir), "--app-data-dir", app_data]

    def observe_mount(self, argv: list[str]) -> list[str]:
        assert self._directory is not None and self._prepared is not None and self.observation is not None
        return self.observation.mount(argv, private=(Path(self._directory.name), self._prepared[0]))

    async def confirm_launch(self, process: asyncio.subprocess.Process,
                             admit: Callable[[Callable[[], None]], Awaitable[None]]) -> None:
        assert self._prepare_by is not None and process.stdout is not None and process.stdin is not None
        try:
            async with asyncio.timeout_at(self._prepare_by):
                ready = await process.stdout.readline()
                if ready == EXECUTABLE_CHANGED:
                    raise executable_changed(before_mount=True)
                if ready == MIGRATION_REQUIRED:
                    raise HarnessPreparationError(_MIGRATION_MESSAGE, error_code=_UNAVAILABLE)
                if ready != LAUNCH_READY:
                    raise HarnessPreparationError("Antigravity MCP settings changed before mount or could not be verified.",
                                                  error_code=_UNAVAILABLE)
                def write_permit() -> None:
                    assert self._prepare_by is not None and process.stdin is not None
                    if time.monotonic() >= self._prepare_by:
                        raise TimeoutError
                    process.stdin.write(LAUNCH_PERMIT)

                await admit(write_permit)
                mounted = await process.stdout.readline()
                if not mounted and self.observation is not None and self.observation.copies:
                    raise ObservationMountUnavailable
                if mounted == EXECUTABLE_CHANGED:
                    raise executable_changed(before_mount=True)
                if mounted == MIGRATION_REQUIRED:
                    raise HarnessPreparationError(_MIGRATION_MESSAGE, error_code=_UNAVAILABLE)
                if mounted != LAUNCH_MOUNTED:
                    raise HarnessPreparationError(
                        "Antigravity could not verify its private MCP settings in the launch mount.",
                        error_code=_UNAVAILABLE,
                    )
                if self.observation is not None:
                    await self.observation.confirm_launch(process, admit)
                    if await process.stdout.readline() != LAUNCH_VERIFIED:
                        raise executable_changed(before_mount=True)
        except TimeoutError as error:
            raise HarnessPreparationError("Antigravity MCP launch verification timed out.", error_code=_UNAVAILABLE) from error

    def discard_mount(self) -> None:
        self.observation = None
        if self._directory is not None:
            self._directory.cleanup()
            self._directory = None

    def close(self) -> None:
        self._prepared = None
        self._prepare_by = None
        self.discard_mount()
