"""Read-only App Server measurements for a protocol-bound native thread.

Only verified rollout metadata reaches Monitor. Polling never signals activity.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import time
from collections.abc import Awaitable, Callable, Generator, Mapping
from datetime import UTC, datetime, timedelta
from inspect import isawaitable
from pathlib import Path
from typing import Any
from uuid import UUID

from .codex_metrics import CodexResponseMetrics, rollout_timestamp
from .events import HarnessEvent

logger = logging.getLogger(__name__)
_METADATA = re.compile(rb'^\s*\{\s*(?:"timestamp"\s*:\s*(?P<timestamp>"[^"\\]*")\s*,\s*)?(?:"ordinal"\s*:\s*\d+\s*,\s*)?"type"\s*:\s*"(?P<type>session_meta|event_msg|response_item)"')
_ITEM_COMPLETION = re.compile(rb'\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*"item_completed"')
_TURN_STARTED = re.compile(rb'\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*"task_started"')
_MAX_LINE = 256 * 1024
_MAX_READ = 1024 * 1024
_DISCOVERY_BATCH_SIZE = 1024
_FINAL_DISCOVERY_ENTRIES = 64 * 1024


class CodexActivityObserver:
    """An owned incremental cursor; polling alone never produces activity."""

    def __init__(
        self, env: Mapping[str, str], *, native_thread_id: str,
        wall_clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        rollout_path: str | None = None,
        started_at: float | None = None,
    ) -> None:
        self._root = Path(env.get("CODEX_HOME") or Path.home() / ".codex").resolve() / "sessions"
        self._wall = wall_clock
        self._monotonic = monotonic
        self._started = wall_clock() if started_at is None else started_at
        self._native_metrics: dict[str, CodexResponseMetrics] = {}
        self._thread = native_thread_id
        self._path: Path | None = Path(rollout_path) if rollout_path is not None else None
        self._discovery: Generator[None, None, Path | None] | None = None
        self._retry_discovery_at = 0.0
        self._inode: tuple[int, int] | None = None
        self._offset = 0
        self._partial = b""
        self._skipping_line = False
        self._closed = False
        self._disabled = False
        self._warning: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._read_task: asyncio.Task[tuple[list[HarnessEvent], int | None]] | None = None
        self._cursor_lock = asyncio.Lock()
        self._event_handler: Callable[[list[HarnessEvent]], Awaitable[None] | None] | None = None
        self._native_turn: str | None = None
        self._metrics: CodexResponseMetrics | None = None

    def set_event_handler(self, handler: Callable[[list[HarnessEvent]], Awaitable[None] | None]) -> None:
        """Attach the current run's metadata-only normalized observation sink."""
        self._event_handler = handler

    def _disable(self, code: str) -> None:
        self._disabled = True
        if self._warning is None:
            self._warning = code
            # Codes only: no thread, pathname, diagnostic or native body.
            logger.warning("Codex supplementary metadata unavailable (%s)", code)

    def _discover(self, *, final: bool = False) -> Path | None:
        if self._root.is_symlink():
            self._disable("rollout_root_symlink")
            return None
        if not final and self._monotonic() < self._retry_discovery_at:
            return None
        if not self._root.is_dir():
            # A child thread can be announced before its first rollout exists.
            self._retry_discovery_at = self._monotonic() + 1.0
            return None
        if self._discovery is None:
            self._discovery = self._find_rollout()
        # A final convergence has no later poll. Finish discovery within one
        # finite entry budget, including the ambiguity check after a match.
        # Ordinary polling keeps its incremental batch size.
        budget = _FINAL_DISCOVERY_ENTRIES if final else _DISCOVERY_BATCH_SIZE
        for _ in range(budget):
            try:
                next(self._discovery)
            except StopIteration as done:
                self._discovery = None
                if isinstance(done.value, Path):
                    return done.value
                self._retry_discovery_at = self._monotonic() + 1.0
                return None
        if final and not self._closed and not self._disabled:
            self._disable("rollout_discovery_limit")
            if self._discovery is not None:
                self._discovery.close()
                self._discovery = None
        return None

    def _find_rollout(self) -> Generator[None, None, Path | None]:
        # UUIDv7 carries the native thread's creation date. It is only a
        # bounded directory hint; the file/header/turn checks still establish
        # ownership. Adjacent UTC dates cover the CLI's local-date partition.
        try:
            identifier = UUID(self._thread)
        except ValueError:
            identifier = None
        scopes: list[tuple[list[Path], int]] = []
        if identifier is not None and identifier.version == 7:
            born = datetime.fromtimestamp((identifier.int >> 80) / 1000, UTC)
            candidates = [self._root / (born + timedelta(days=offset)).strftime("%Y/%m/%d")
                          for offset in (-1, 0, 1)]
            scopes.append((candidates, 0))
        # Native fork copies may use UUIDv4 and a copy-date directory.
        scopes.append(([self._root], 3))
        for directories, max_depth in scopes:
            pending = [(directory, 0) for directory in directories if directory.exists()]
            found = None
            while pending:
                directory, depth = pending.pop()
                if directory.is_symlink() or any(parent.is_symlink() for parent in directory.parents
                                                  if parent != self._root.parent):
                    self._disable("rollout_directory_symlink")
                    return None
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if self._closed or self._disabled:
                            return None
                        if not entry.is_symlink():
                            if entry.is_dir(follow_symlinks=False) and depth < max_depth:
                                pending.append((Path(entry.path), depth + 1))
                            elif (entry.is_file(follow_symlinks=False)
                                  and entry.name.endswith(f"-{self._thread}.jsonl")):
                                if found is not None:
                                    self._disable("rollout_identity_ambiguous")
                                    return None
                                found = Path(entry.path)
                        yield None
            if found is not None:
                return found
        return None

    def _open(self, *, final: bool = False) -> int | None:
        if self._path is None:
            self._path = self._discover(final=final)
        if self._path is None:
            return None
        # Open each component relative to captured directory descriptors. This
        # also rejects a parent replaced by a symlink between discovery/read.
        directory_fd = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            relative = self._path.relative_to(self._root)
            for component in relative.parts[:-1]:
                next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                  dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = next_fd
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            self._disable("rollout_not_regular")
            return None
        inode = (info.st_dev, info.st_ino)
        if self._inode is not None and (inode != self._inode or info.st_size < self._offset):
            os.close(fd)
            self._disable("rollout_replaced")
            return None
        if self._inode is None:
            raw_header = os.read(fd, _MAX_LINE + 1)
            if b"\n" not in raw_header:
                os.close(fd)
                if len(raw_header) > _MAX_LINE:
                    self._disable("rollout_header_limit")
                return None
            header = raw_header.split(b"\n", 1)[0]
            obj = self._decode_metadata(header)
            payload = obj.get("payload") if obj else None
            if not obj or obj.get("type") != "session_meta" or not isinstance(payload, dict) or payload.get("id") != self._thread:
                os.close(fd)
                self._disable("rollout_identity_mismatch")
                return None
            self._inode = inode
        os.lseek(fd, self._offset, os.SEEK_SET)
        return fd

    def _decode_metadata(self, line: bytes) -> dict[str, Any] | None:
        envelope = _METADATA.match(line)
        if envelope is None:
            if re.search(rb'"type"\s*:\s*"item_completed"', line):
                self._disable("activity_envelope")
            return None
        if envelope["type"] == b"response_item":
            return None
        if envelope["type"] == b"event_msg":
            # Neither chat-like messages nor reasoning bodies are decoded.
            suffix = line[envelope.end():]
            if not (_ITEM_COMPLETION.match(suffix) or _TURN_STARTED.match(suffix)):
                if re.search(rb'"type"\s*:\s*"item_completed"', suffix):
                    self._disable("activity_envelope")
                return None
        try:
            obj = json.loads(line)
        except (ValueError, UnicodeError):
            self._disable("activity_json")
            return None
        return obj if isinstance(obj, dict) else None

    def _record_header(self, obj: dict[str, Any]) -> None:
        if obj.get("type") != "event_msg" or obj.get("payload", {}).get("type") != "task_started":
            return
        try:
            if rollout_timestamp(obj.get("timestamp"), self._wall()) < self._started:
                return
        except (ValueError, OverflowError):
            return
        value = obj["payload"].get("turn_id")
        self._native_turn = value if isinstance(value, str) else None

    def _discard_large_line(self, prefix: bytes) -> None:
        if self._metrics is not None:
            self._metrics.missing_boundary()
        envelope = _METADATA.match(prefix)
        if (envelope is not None and envelope["type"] == b"event_msg"
                and _ITEM_COMPLETION.match(prefix[envelope.end():])):
            self._disable("activity_line_limit")

    def _read(
        self, *, baseline: bool = False, drain: bool = False, boundary: int | None = None,
    ) -> tuple[list[HarnessEvent], int | None]:
        if self._closed or self._disabled:
            return [], boundary
        fd = None
        try:
            fd = self._open(final=drain)
            if fd is None:
                return [], boundary
            if baseline:
                self._offset = os.lseek(fd, 0, os.SEEK_END)
                return [], None
            # Capture final EOF once, then deliver each bounded read before
            # advancing again. Neither a large prefix nor later appenders may
            # turn downstream backpressure into an unbounded projection list.
            if drain and boundary is None:
                boundary = os.fstat(fd).st_size
            batch_end = self._offset + _MAX_READ
            if boundary is not None:
                batch_end = min(batch_end, boundary)
            events: list[HarnessEvent] = []
            while self._offset < batch_end and not self._closed and not self._disabled:
                data = os.read(fd, min(_MAX_READ, batch_end - self._offset))
                if not data:
                    break
                self._offset += len(data)
                pieces = (self._partial + data).split(b"\n")
                self._partial = pieces.pop()
                for line in pieces:
                    if self._skipping_line:
                        self._skipping_line = False
                        continue
                    if len(line) > _MAX_LINE:
                        self._discard_large_line(line[:512])
                        continue
                    obj = self._decode_metadata(line)
                    if obj is not None:
                        self._record_header(obj)
                    if self._native_turn:
                        if self._native_turn not in self._native_metrics:
                            if len(self._native_metrics) >= 16384:
                                self._disable("metrics_turn_limit")
                                break
                            self._native_metrics[self._native_turn] = CodexResponseMetrics(
                                self._thread, self._native_turn, self._started,
                            )
                        self._metrics = self._native_metrics[self._native_turn]
                        events.extend(self._metrics.feed_line(line, self._wall()))
                if len(self._partial) > _MAX_LINE:
                    self._discard_large_line(self._partial[:512])
                    self._partial = b""
                    self._skipping_line = True
            return events, boundary
        except FileNotFoundError:
            # A new thread advertises its path before the first input creates
            # the rollout. No verified cursor exists yet: wait for that file,
            # preserving the secure header/open checks on the next poll.
            if self._inode is not None or drain:
                self._disable("rollout_missing")
            return [], boundary
        except (OSError, ValueError):
            self._disable("rollout_read")
            return [], boundary
        finally:
            if fd is not None:
                os.close(fd)

    async def _read_owned(
        self, *, baseline: bool = False, drain: bool = False, boundary: int | None = None,
    ) -> tuple[list[HarnessEvent], int | None]:
        # The caller owns the cursor lock through both read and delivery. A
        # cancelled waiter must still join its captured worker before the
        # next poll advances that cursor.
        if self._read_task is not None:
            await asyncio.shield(self._read_task)
        task = asyncio.create_task(asyncio.to_thread(
            self._read, baseline=baseline, drain=drain, boundary=boundary,
        ))
        self._read_task = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self._read_task is task:
                self._read_task = None

    async def start(self) -> None:
        # Capture existing history before the root turn is submitted.
        async with self._cursor_lock:
            await self._read_owned(baseline=True)
        self.start_live()

    def start_live(self) -> None:
        """A protocol-bound new child already has a finite fresh prefix."""
        if not self._closed and not self._disabled and self._task is None:
            self._task = asyncio.create_task(self._watch(), name="codex-native-activity")

    async def poll_once(self) -> None:
        await self._poll()

    async def drain_observations(self) -> None:
        """Converge verified metadata to a finite EOF before normal retirement."""
        await self._poll(drain=True)

    async def _poll(self, *, drain: bool = False) -> None:
        # In particular, terminal drain cannot overtake a watch poll whose
        # records have been read but are waiting for the measurement sink.
        async with self._cursor_lock:
            boundary = None
            while not self._closed and not self._disabled:
                previous_offset = self._offset
                try:
                    events, boundary = await self._read_owned(drain=drain, boundary=boundary)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self._disable("observer_failed")
                    return
                if events and not self._closed and not self._disabled and self._event_handler is not None:
                    try:
                        delivery = self._event_handler(events)
                        if isawaitable(delivery):
                            await delivery
                    except Exception:
                        self._disable("native_projection_failed")
                if (not drain or boundary is None or self._offset >= boundary
                        or self._offset <= previous_offset):
                    return

    async def _watch(self) -> None:
        while not self._closed and not self._disabled:
            await self.poll_once()
            await asyncio.sleep(0.25)

    def invalidate(self, reason: str | None = None) -> None:
        self._closed = True
        if reason is not None:
            self._disable(reason)

    def finish_metrics(self) -> list[HarnessEvent]:
        return [event for metrics in self._native_metrics.values() for event in metrics.finish()]

    @property
    def metrics_status(self) -> str:
        return self._warning or ("verified" if self._inode is not None else "unavailable")

    def _close_discovery(self) -> None:
        if self._discovery is not None:
            self._discovery.close()
            self._discovery = None

    def _read_finished(self, task: asyncio.Task) -> None:
        # A timed-out supplementary filesystem call cannot be cancelled by
        # cancelling its waiter. The original observer retains this task until
        # the worker's own finally closes its descriptor. Closed observers never
        # publish that late result or touch another attempt.
        if not task.cancelled():
            task.exception()
        if self._read_task is task:
            self._read_task = None
        self._close_discovery()

    def _watch_finished(self, task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()
        if self._task is task:
            self._task = None
        if self._read_task is None:
            self._close_discovery()

    async def close(self, *, deadline: float | None = None) -> bool:
        self.invalidate()
        complete = True
        if self._task is not None:
            watcher = self._task
            watcher.cancel()
            if deadline is None:
                await asyncio.gather(watcher, return_exceptions=True)
            else:
                await asyncio.wait({watcher}, timeout=max(0, deadline - asyncio.get_running_loop().time()))
            if watcher.done():
                self._watch_finished(watcher)
            else:
                complete = False
                watcher.add_done_callback(self._watch_finished)
        if self._read_task is not None:
            reader = self._read_task
            if deadline is None:
                await asyncio.shield(reader)
            else:
                await asyncio.wait({reader}, timeout=max(0, deadline - asyncio.get_running_loop().time()))
            if reader.done():
                self._read_finished(reader)
            else:
                complete = False
                reader.add_done_callback(self._read_finished)
        if self._read_task is None and self._task is None:
            self._close_discovery()
        if not complete:
            self.invalidate("supplementary_read_cutoff")
        return complete
