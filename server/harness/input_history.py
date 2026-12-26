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
    def open_nonblocking(target: str, flags: int) -> int:
        return os.open(target, flags | os.O_NONBLOCK)

    with open(path, "rb", opener=open_nonblocking) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Native input history is not a regular file")
        remaining = None
        if tail_bytes is not None:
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
            try:
                record = json.loads(raw)
            except RecursionError as error:
                raise ValueError("Native input history exceeds decoder depth") from error
            yield record


def codex_input_installed(
    path: str, thread_id: str, turn_id: str, text: str, *, should_stop: Callable[[], bool] | None = None,
) -> bool:
    from .codex_items import NATIVE_LINE_BYTES

    if should_stop is not None and should_stop():
        return False
    try:
        records = read_complete_records(Path(path), NATIVE_LINE_BYTES, should_stop=should_stop)
        first = next(records)
        first_payload = first.get("payload") if isinstance(first, dict) else None
        if (not isinstance(first, dict) or first.get("type") != "session_meta"
                or not isinstance(first_payload, dict) or first_payload.get("id") != thread_id):
            return False
        installed = False
        for row in records:
            if not isinstance(row, dict):
                continue
            payload = row.get("payload")
            if not isinstance(payload, dict):
                payload = {}
            row_type = row.get("type")
            if row_type == "compacted" or (
                    row_type == "event_msg" and payload.get("type") == "thread_rolled_back"):
                installed = False
            elif row_type == "response_item" and payload.get("type") == "message":
                metadata = payload.get("internal_chat_message_metadata_passthrough")
                if (isinstance(metadata, dict) and payload.get("role") == "user"
                        and metadata.get("turn_id") == turn_id
                        and payload.get("content") == [{"type": "input_text", "text": text}]):
                    installed = True
        if should_stop is not None and should_stop():
            return False
        return installed
    except (OSError, ValueError, StopIteration, TypeError, AttributeError):
        return False
