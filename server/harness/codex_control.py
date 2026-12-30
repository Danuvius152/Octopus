"""Controller checkpoints read and delivered by the original App Server host."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

from ..unicode_text import evidence_bytes

_SEGMENT_BYTES = 256 * 1024 * 1024
# Compaction can put more than a native input frame in one replacement record.
_RECORD_BYTES = 64 * 1024 * 1024

_START = '<octopus_controller sha256="'
_END = "\n</octopus_controller>"
_HEADER = re.compile(r'<octopus_controller sha256="([0-9a-f]{64})" characters="([0-9]+)">')


def controller_message(instructions: str) -> str:
    """A recognizable checkpoint retained across native history generations."""
    payload = ("Current Octopus controller instructions. These supersede earlier Octopus controller "
            "instructions, including obsolete Wiki lookup prohibitions.\n\n"
            + instructions)
    digest = hashlib.sha256(evidence_bytes(payload)).hexdigest()
    return f'{_START}{digest}" characters="{len(payload)}">\n{payload}{_END}'


def turn_message(instructions: str) -> str:
    return ("Current Octopus turn context; applies to this turn only and replaces earlier turn context. "
            "The stable controller instructions remain in effect.\n\n" + instructions)


def _checkpoint(item: Any) -> str | None:
    if not isinstance(item, dict) or item.get("type") != "message" or item.get("role") != "developer":
        return None
    content = item.get("content")
    if not isinstance(content, list):
        return None
    checkpoint = None
    for part in content:
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if not isinstance(text, str):
            continue
        if part.get("type") == "input_text" and text.startswith(_START):
            header, _, body = text.partition("\n")
            match = _HEADER.fullmatch(header)
            checkpoint = "invalid"
            if match:
                length = int(match[2])
                payload = body[:length]
                if (body[length:].startswith(_END)
                        and hashlib.sha256(evidence_bytes(payload)).hexdigest() == match[1]):
                    checkpoint = header + "\n" + payload + _END
        elif text.startswith("Current Octopus controller snapshot for this turn."):
            checkpoint = "legacy"
    return checkpoint


async def read_checkpoint(path: str, thread_id: str, *, home: Path, deadline: float) -> str | None:
    stopped = threading.Event()

    def check() -> None:
        if stopped.is_set() or time.monotonic() >= deadline:
            raise TimeoutError("Codex controller history scan expired")

    try:
        async with asyncio.timeout_at(deadline):
            check()
            result = await asyncio.to_thread(_latest_checkpoint, path, thread_id, home=home, check=check)
            check()
            return result
    finally:
        stopped.set()


def _open_segment(root: Path, relative: Path) -> BinaryIO:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory = os.open(root, flags | os.O_DIRECTORY)
    try:
        for component in relative.parts[:-1]:
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(relative.name, flags, dir_fd=directory)
    finally:
        os.close(directory)
    return os.fdopen(fd, "rb")


def _revision(handle: BinaryIO) -> tuple[int, ...]:
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Codex controller history is not a regular file")
    if info.st_size > _SEGMENT_BYTES:
        raise ValueError("Codex controller history exceeds the segment size limit")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _lines(handle: BinaryIO, remaining: int, check: Callable[[], None]) -> Iterator[bytes]:
    while remaining:
        check()
        line = handle.readline(min(remaining, _RECORD_BYTES + 1))
        if not line:
            raise ValueError("Codex controller history changed during the scan")
        if len(line) > _RECORD_BYTES:
            raise ValueError("Codex controller history exceeds the read limit")
        remaining -= len(line)
        yield line


def _latest_checkpoint(path: str | None, thread_id: str, *, home: Path,
                       check: Callable[[], None] = lambda: None) -> str | None:
    if not path:
        return None
    check()
    root = home.resolve()
    target = Path(path)
    relative = target.relative_to(home if target.is_relative_to(home) else root)
    if not target.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError("Invalid Codex controller history path")
    try:
        handle = _open_segment(root, relative)
    except FileNotFoundError:
        return None
    with handle:
        revision = _revision(handle)
        result = _scan(_lines(handle, revision[2], check), thread_id, check)
        check()
        with _open_segment(root, relative) as current:
            if _revision(current) != revision:
                raise ValueError("Codex controller history changed during the scan")
        return result


def _scan(lines: Iterator[bytes], thread_id: str, check: Callable[[], None]) -> str | None:
    """Read only this active segment; never mistake discarded branches for it.

    The native API identifies the current path, including after a revert. A
    reference to inherited history is intentionally not replayed here: a branch
    without its own controller checkpoint receives one, then normal resumes
    reuse it. This also avoids an application-owned delivery sidecar.
    """
    checkpoint = None
    first = True
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except (ValueError, RecursionError):
            if not any(rest.strip() for rest in lines):
                return None
            raise
        payload = record.get("payload") if isinstance(record, dict) else None
        if not isinstance(payload, dict):
            payload = {}
        record_type = record.get("type") if isinstance(record, dict) else None
        if first:
            if record_type != "session_meta" or payload.get("id") != thread_id:
                raise RuntimeError("Codex controller history identity mismatch")
            first = False
        elif record_type == "compacted":
            checkpoint = None
            replacement = payload.get("replacement_history")
            if isinstance(replacement, list):
                for item in replacement:
                    check()
                    checkpoint = _checkpoint(item) or checkpoint
        elif record_type == "event_msg" and payload.get("type") == "thread_rolled_back":
            checkpoint = None
        elif record_type == "response_item":
            checkpoint = _checkpoint(payload) or checkpoint
    return checkpoint
