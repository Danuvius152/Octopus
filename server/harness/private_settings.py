"""Private CLI settings inputs owned by one subprocess invocation."""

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
    from .profile import PreparedExecutable


class PrivateLaunchSettings(Protocol):
    async def prepare(self, *, deadline: float | None,
                      read: Callable[[Callable[[], Any]], Awaitable[Any]]) -> None: ...
    def materialize(self, argv: list[str], *, working_dir: str, executable: PreparedExecutable | None = None) -> list[str]: ...
    def confirm_launch(self, process: asyncio.subprocess.Process,
                       admit: Callable[[Callable[[], None]], Awaitable[None]]) -> Coroutine[Any, Any, None] | None: ...
    def close(self) -> None: ...


@dataclass
class PrivateSettings:
    # Keep exact positions. Arbitrary user arguments can equal flags or placeholders.
    files: dict[int, dict[str, Any]] = field(repr=False)
    _directory: Path | None = field(default=None, init=False, repr=False)

    async def prepare(self, *, deadline: float | None,
                      read: Callable[[Callable[[], Any]], Awaitable[Any]]) -> None:
        """The supplied settings need no host reads before launch."""

    def confirm_launch(self, process: asyncio.subprocess.Process,
                       admit: Callable[[Callable[[], None]], Awaitable[None]]) -> None:
        """The one-shot settings need no launch handshake."""

    def materialize(self, argv: list[str], *, working_dir: str | None = None,
                    executable: PreparedExecutable | None = None) -> list[str]:
        """Called only after spawn authorization; rendering remains pure."""
        directory = self._directory = Path(tempfile.mkdtemp(prefix="octopus-cli-settings-"))
        try:
            result = list(argv)
            for number, (index, values) in enumerate(self.files.items()):
                path = directory / f"settings-{number}.json"
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(values, stream)
                result[index] = str(path)
            return result
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._directory is not None:
            shutil.rmtree(self._directory)
            self._directory = None
