"""Affirmative native storage evidence, independent of business results."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any


def read_complete_records(
    path: Path, line_limit: int, *, tail_bytes: int | None = None, should_stop: Callable[[], bool] | None = None,
) -> Iterator[dict[str, Any]]:
    def open_nonblocking(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NONBLOCK)

    with open(path, "rb", opener=open_nonblocking if tail_bytes is not None else None) as handle:
        remaining = None
        if tail_bytes is not None:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Native input history is not a regular file")
            remaining = min(info.st_size, tail_bytes)
            offset = info.st_size - remaining
            if offset:
                handle.seek(offset - 1)
                if handle.read(1) != b"\n":
                    while remaining > 0:
                        if should_stop is not None and should_stop():
                            return
                        partial = handle.readline(min(remaining, 64 * 1024))
                        remaining -= len(partial)
                        if not partial or partial.endswith(b"\n"):
                            break
        while (remaining is None or remaining > 0) and (should_stop is None or not should_stop()):
            size = line_limit + 1 if remaining is None else min(line_limit + 1, remaining)
            raw = handle.readline(size)
            if not raw:
                break
            if len(raw) > line_limit or not raw.endswith(b"\n"):
                raise ValueError("Incomplete native input history")
            if remaining is not None:
                remaining -= len(raw)
            yield json.loads(raw)


def codex_input_installed(path: str, thread_id: str, turn_id: str, text: str) -> bool:
    from .codex_items import NATIVE_LINE_BYTES

    try:
        records = read_complete_records(Path(path), NATIVE_LINE_BYTES)
        first = next(records)
        if first.get("type") != "session_meta" or first.get("payload", {}).get("id") != thread_id:
            return False
        installed = False
        for row in records:
            payload = row.get("payload", {})
            if row.get("type") == "compacted" or (
                    row.get("type") == "event_msg" and payload.get("type") == "thread_rolled_back"):
                installed = False
            elif row.get("type") == "response_item" and payload.get("type") == "message":
                metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
                if (payload.get("role") == "user" and metadata.get("turn_id") == turn_id
                        and payload.get("content") == [{"type": "input_text", "text": text}]):
                    installed = True
        return installed
    except (OSError, ValueError, StopIteration, TypeError, AttributeError):
        return False
