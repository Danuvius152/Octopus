"""Run-private settings for the Antigravity native ask server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..process_groups import stdio_mcp_command
from ._agy_mcp_config import (
    EXECUTABLE_CHANGED,
    LAUNCH_MOUNTED,
    LAUNCH_PERMIT,
    LAUNCH_VERIFIED,
    MIGRATION_REQUIRED,
    NativeConfigMigrationRequired,
    check_bridge,
    config_revision,
    file_revision,
    inspect_config,
)
from .antigravity_execution import (
    AcpExecutionObservation,
    executable_changed,
    process_matches,
)
from .events import HarnessDeadlineExceeded, HarnessPreparationError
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


def _write_private_json(path: Path, value: dict) -> tuple[bytes, tuple[int, ...]]:
    data = json.dumps(value).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        return data, file_revision(os.fstat(fd))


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
        self._bridge_revision: tuple[int, ...] | None = None
        self._executable: PreparedExecutable | None = None
        self._cwd: Path | None = None
        self.pid: int | None = None
        self.script_fd: int | None = None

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
                      read: Callable[[Callable[[], Any]], Awaitable[Any]]) -> None:
        now = time.monotonic()
        self._prepare_by = now + _SETTINGS_PREPARATION_TIMEOUT
        if deadline is not None:
            self._prepare_by = min(self._prepare_by, deadline)
        try:
            async with asyncio.timeout_at(self._prepare_by):
                directory, config = await read(inspect_config)
                self._prepared = Path(directory), config
        except NativeConfigMigrationRequired as error:
            raise HarnessPreparationError(_MIGRATION_MESSAGE, error_code=_UNAVAILABLE) from error
        except TimeoutError as error:
            if deadline is not None and time.monotonic() >= deadline:
                raise HarnessDeadlineExceeded("The original turn deadline passed") from error
            raise HarnessPreparationError("Antigravity MCP settings preparation timed out.", error_code=_UNAVAILABLE) from error
        except (OSError, ValueError, RecursionError) as error:
            raise HarnessPreparationError("Antigravity could not read its native MCP settings.",
                                          error_code=_UNAVAILABLE) from error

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
            for key in self._acp_keys:
                config["mcpServers"].pop(key, None)
            self._cwd = Path(working_dir).resolve()
            self._executable = executable
            self._directory = tempfile.TemporaryDirectory(prefix="octopus-agy-mcp-")
            private_root = Path(self._directory.name)
            gemini_dir = private_root / "gemini"
            (gemini_dir / "config").mkdir(parents=True, mode=0o700)
            app_data = os.path.relpath(Path.home() / ".gemini/antigravity-cli", gemini_dir)
            guard = private_root / "guard.json"
            overlay = private_root / "overlay"
            overlay.mkdir(mode=0o700)
            entry: dict[str, object]
            if self._timeout < 0:
                # The stdio child bounds connection preparation on every connection.
                bridge_config = private_root / "ask.json"
                route, self._bridge_revision = _write_private_json(bridge_config, {
                    "url": self.entry.url, "bearer": self.entry.credential,
                    "setup_timeout": _NATIVE_CONNECTION_TIMEOUT,
                })
                # AGY can start the relay long after launch. Bind the exact
                # bytes in the verified MCP entry without exposing the bearer.
                command, args = stdio_mcp_command(sys.executable, [
                    str(Path(__file__).with_name("_agy_ask_stdio.py")), str(bridge_config),
                    hashlib.sha256(route).hexdigest(),
                ])
                entry = {"command": command, "args": args}
            else:
                entry = {"serverUrl": self.entry.url, "headers": {"Authorization": f"Bearer {self.entry.credential}"}}
            config["mcpServers"][self.entry.key] = dict(entry, timeoutSeconds=self._timeout)
            merged = overlay / "mcp_config.json"
            data, _ = _write_private_json(merged, config)
            _write_private_json(guard, {
                "directory": str(native_dir), "cwd": str(self._cwd), "revision": config_revision(original),
                "deadline": self._prepare_by, "executable": executable.path, "uid": os.geteuid(),
                "executable_revision": executable.revision, "interpreter": executable.interpreter,
                "bridge_revision": self._bridge_revision,
                "size": len(data), "digest": hashlib.sha256(data).hexdigest(),
            })
        except (OSError, ValueError, RecursionError) as exc:
            self.close()
            raise HarnessPreparationError("Antigravity could not prepare its private MCP settings.",
                                          error_code=_UNAVAILABLE) from exc
        return [sys.executable, "-I", str(_SETTINGS_CHECK), str(guard),
                wrapper, "--dev-bind", "/", "/", "--overlay-src", str(native_dir),
                "--overlay-src", str(overlay), "--tmp-overlay", str(gemini_dir / "config"),
                "--", executable.path, *argv[1:], "--gemini-dir", str(gemini_dir), "--app-data-dir", app_data]

    def observe_config(self, observer: AcpExecutionObservation) -> None:
        assert self.pid is not None and self._directory is not None
        observer.mounted(self.pid, Path(self._directory.name), stdio=self._bridge_revision is not None)

    async def confirm_launch(self, process: asyncio.subprocess.Process,
                             admit: Callable[[Callable[[], None]], Awaitable[None]]) -> None:
        assert self._prepare_by is not None and process.stdout is not None and process.stdin is not None
        assert self._executable is not None and self._cwd is not None and self._directory is not None
        try:
            async with asyncio.timeout_at(self._prepare_by):
                mounted = await process.stdout.readline()
                if mounted == EXECUTABLE_CHANGED:
                    raise executable_changed(before_mount=True)
                if mounted == MIGRATION_REQUIRED:
                    raise HarnessPreparationError(_MIGRATION_MESSAGE, error_code=_UNAVAILABLE)
                if not mounted.startswith(LAUNCH_MOUNTED):
                    raise ValueError
                pid, fd = map(int, mounted.removeprefix(LAUNCH_MOUNTED).split())
                root = Path(f"/proc/{pid}")
                config = Path(self._directory.name) / "gemini/config"
                if (pid <= 0 or fd < 3 or os.getpgid(pid) != process.pid
                        or not (root / "cwd").samefile(self._cwd)
                        or (root / "root" / config.relative_to("/")).samefile(config)
                        or not (root / "fd" / str(fd)).samefile(self._executable.path)):
                    raise ValueError
                self.pid = pid
                self.script_fd = fd if self._executable.interpreter else None

                def write_permit() -> None:
                    assert self._prepare_by is not None and process.stdin is not None
                    if time.monotonic() >= self._prepare_by:
                        raise TimeoutError
                    check_bridge(config.parent.parent, self._bridge_revision)
                    process.stdin.write(LAUNCH_PERMIT)

                await admit(write_permit)
                verified = await process.stdout.readline()
                if verified == EXECUTABLE_CHANGED:
                    raise executable_changed(before_mount=True)
                if verified == MIGRATION_REQUIRED:
                    raise HarnessPreparationError(_MIGRATION_MESSAGE, error_code=_UNAVAILABLE)
                if verified != LAUNCH_VERIFIED:
                    raise ValueError
                # A final helper message precedes exec. Confirm the actual peer
                # before the caller installs readers or writes initialize.
                while not process_matches(self._executable, process.pid, pid, self._cwd, self.script_fd):
                    if process.returncode is not None or process.stdout.at_eof():
                        raise executable_changed(before_mount=True)
                    await asyncio.sleep(.002)
        except TimeoutError as error:
            raise HarnessPreparationError("Antigravity MCP launch verification timed out.", error_code=_UNAVAILABLE) from error
        except (OSError, ValueError) as error:
            raise HarnessPreparationError(
                "Antigravity MCP settings changed before mount or could not verify private MCP settings in the launch mount.",
                error_code=_UNAVAILABLE,
            ) from error

    def close(self) -> None:
        self._prepared = None
        self._bridge_revision = None
        self._prepare_by = None
        if self._directory is not None:
            self._directory.cleanup()
            self._directory = None
