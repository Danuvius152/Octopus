"""A private CLI settings input owned by one subprocess invocation."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .managed_process import ManagedProcesses
    from .profile import PreparedExecutable


class PrivateLaunchSettings(Protocol):
    async def prepare(self, *, deadline: float | None,
                      track_retirement: Callable[[asyncio.Future[None]], None],
                      processes: ManagedProcesses | None) -> None: ...
    def materialize(self, argv: list[str], *, working_dir: str, executable: PreparedExecutable | None = None) -> list[str]: ...
    def confirm_launch(self, process: asyncio.subprocess.Process,
                       admit: Callable[[Callable[[], None]], Awaitable[None]]) -> Coroutine[Any, Any, None] | None: ...
    def close(self) -> None: ...


@dataclass
class PrivateSettings:
    argument_index: int
    values: dict[str, Any] = field(repr=False)
    _directory: Path | None = field(default=None, init=False, repr=False)

    async def prepare(self, *, deadline: float | None,
                      track_retirement: Callable[[asyncio.Future[None]], None],
                      processes: ManagedProcesses | None) -> None:
        """The supplied settings need no host reads before launch."""

    def confirm_launch(self, process: asyncio.subprocess.Process,
                       admit: Callable[[Callable[[], None]], Awaitable[None]]) -> None:
        """The one-shot settings need no launch handshake."""

    def materialize(self, argv: list[str], *, working_dir: str | None = None,
                    executable: PreparedExecutable | None = None) -> list[str]:
        """Called only after spawn authorization; rendering remains pure."""
        directory = self._directory = Path(tempfile.mkdtemp(prefix="octopus-cli-settings-"))
        path = directory / "settings.json"
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(self.values, stream)
            result = list(argv)
            result[self.argument_index] = str(path)
            return result
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._directory is not None:
            shutil.rmtree(self._directory)
            self._directory = None
