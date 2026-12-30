"""One browser connection owns its bounded queue and every socket write.

The session bus only offers frames. A slow transport can end its connection,
but cannot hold result recording, Stop, or an internal business subscriber.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from fastapi import WebSocket, WebSocketDisconnect

from . import deps
from .browser_messages import EVENT_BYTES, encode_browser_event

if TYPE_CHECKING:
    from .sessions import SessionManager
    from .sessions.publication import DispatchClearance

logger = logging.getLogger(__name__)
MAX_PENDING_FRAMES = 256
MAX_PENDING_BYTES = 1024 * 1024
SEND_TIMEOUT_SECONDS = 10.0
CLOSE_TIMEOUT_SECONDS = 1.0
TOKEN_ACTIVITY_INTERVAL_SECONDS = 60.0
BUSY_INTERVAL_SECONDS = 10.0
_connections: set[SocketDelivery] = set()


@dataclass(frozen=True)
class _Frame:
    text: str
    size: int  # Bytes charged to the business queue, zero for an internal signal.
    session_id: str | None
    warning_revision: tuple[str, int] | None
    warning_source: DispatchClearance | None
    execution_boundary: bool
    activity_order: tuple[str, str, str, dict | None, int] | None


class SocketDelivery:
    def __init__(self, ws: WebSocket, manager: SessionManager, key: str,
                 token: str, principal: deps.Principal) -> None:
        self.ws = ws
        self.manager = manager
        self.key = key
        self.token = token
        self.principal = principal
        self._queue: deque[_Frame] = deque()
        self._signal: _Frame | None = None
        self._handling = False
        self._busy_timer: asyncio.TimerHandle | None = None
        self._pending_frames = 0
        self._pending_bytes = 0
        self._wake = asyncio.Event()
        self.closed = asyncio.Event()
        self._closing = False
        self._close_code = 1000
        self._close_reason = ""
        self._last_activity: float | None = None
        self._writer: asyncio.Task | None = None
        self._writer_started = False

    def start(self) -> None:
        _connections.add(self)
        self._writer = asyncio.create_task(self._write(), name=f"websocket-writer:{self.key}")

    def offer(
        self, message: dict, *, session_scoped: bool = True, warning_source: DispatchClearance | None = None,
        activity_update: bool = False,
    ) -> None:
        """Bounded, synchronous admission; never awaits a socket or database."""
        if self._closing:
            return
        try:
            text = encode_browser_event(message)
        except (TypeError, ValueError):
            logger.exception("WebSocket frame could not be encoded")
            self.request_close(1011, "Reconnect to synchronize")
            return
        size = len(text.encode("utf-8"))
        sid = (message.get("session_id") or message.get("old_session_id")) if session_scoped else None
        snapshot = message.get("dispatch_state")
        warning_revision = (snapshot["generation"], snapshot["revision"]) if snapshot and snapshot.get("idle_warning") else None
        order = None
        if activity_update and isinstance(sid, str) and snapshot and (activity := snapshot.get("activity")):
            order = (snapshot["generation"], snapshot["active_request_id"], activity["attempt_id"],
                     snapshot.get("idle_warning"), snapshot["revision"])
            # Counts can change within one warning. An actual warning change,
            # clearance, queue change or terminal still separates samples.
            for pending in reversed(self._queue):
                if pending.session_id != sid or not pending.execution_boundary:
                    continue
                previous = pending.activity_order
                if previous and previous[:-1] == order[:-1] and previous[-1] < order[-1]:
                    self._queue.remove(pending)
                    self._pending_frames -= 1
                    self._pending_bytes -= pending.size
                break
        if (size > EVENT_BYTES
                or self._pending_frames + 1 > MAX_PENDING_FRAMES
                or self._pending_bytes + size > MAX_PENDING_BYTES):
            self.request_close(1013, "Reconnect to synchronize")
            return
        boundary = snapshot is not None or message.get("type") in ("attempt_started", "result", "recovery", "recording_failed")
        self._queue.append(_Frame(text, size, sid if isinstance(sid, str) else None,
                                  warning_revision, warning_source if warning_revision is not None else None, boundary, order))
        self._pending_frames += 1
        self._pending_bytes += size
        self._wake.set()

    def _offer_signal(self, message: dict) -> None:
        # One fixed-size slot outside business capacity, drained after receipts.
        # Only the newest probe can still have a live observer in this tab.
        self._signal = _Frame(encode_browser_event(message), 0, None, None, None, False, None)
        self._wake.set()

    def pong(self, probe_id: int) -> None:
        if not self._closing:
            self._offer_signal({"type": "pong", "probe_id": probe_id})

    def _report_busy(self) -> None:
        # The serial reader cannot see a ping behind a long command. Give the
        # writer a chance to report that wait even without account broadcasts.
        self._busy_timer = None
        if self._closing or not self._handling:
            return
        if self._signal is None and not self._pending_frames:
            self._offer_signal({"type": "reader_busy"})
        self._busy_timer = asyncio.get_running_loop().call_later(BUSY_INTERVAL_SECONDS, self._report_busy)

    def _clear_pending(self) -> None:
        if self._busy_timer is not None:
            self._busy_timer.cancel()
            self._busy_timer = None
        self._signal = None
        self._queue.clear()
        self._pending_frames = self._pending_bytes = 0

    def request_close(self, code: int = 1000, reason: str = "") -> None:
        if self._closing:
            return
        self._closing = True
        self._close_code, self._close_reason = code, reason
        self.manager.remove_broadcast(self.key)
        self._clear_pending()
        self._wake.set()
        self.closed.set()
        if (self._writer_started and self._writer is not None
                and self._writer is not asyncio.current_task() and not self._writer.done()):
            self._writer.cancel()

    async def authorized(self) -> bool:
        current = await deps.resolve_principal(self.token)
        if self._closing:
            return False
        if current != self.principal:
            self.request_close(4001, "Unauthorized")
            return False
        return True

    async def _delivery_decision(self, frame: _Frame) -> Literal["send", "drop", "close"]:
        current, owner = await deps.resolve_socket_access(self.token, frame.session_id)
        if self._closing:
            return "close"
        if current != self.principal:
            self.request_close(4001, "Unauthorized")
            return "close"
        if frame.session_id is not None and owner != self.principal.user_id:
            if owner is not None:
                logger.error("Dropped cross-account WebSocket frame session=%s account=%s owner=%s",
                             frame.session_id, self.principal.user_id, owner)
            return "drop"
        return "send"

    def _current_warning_frame(self, frame: _Frame) -> str | None:
        if frame.warning_revision is None or frame.warning_source is None:
            return frame.text
        generation, revision = frame.warning_revision
        clearance = frame.warning_source.snapshot
        if clearance is None or clearance["generation"] != generation or clearance["revision"] <= revision:
            return frame.text
        # Use the actual committed clearance, with its own revision. The
        # enclosing event still reports its original admission or transition.
        message = json.loads(frame.text)
        message["dispatch_state"] = clearance
        text = encode_browser_event(message)
        size = len(text.encode("utf-8"))
        if size > EVENT_BYTES or self._pending_bytes - frame.size + size > MAX_PENDING_BYTES:
            self.request_close(1013, "Reconnect to synchronize")
            return None
        return text

    async def record_activity(self) -> None:
        if self.principal.credential_kind != "account" or deps._user_manager is None:
            return
        now = time.monotonic()
        if self._last_activity is None or now - self._last_activity >= TOKEN_ACTIVITY_INTERVAL_SECONDS:
            self._last_activity = now
            await deps._user_manager.record_token_activity(self.token)

    async def receive(self) -> str | None:
        """Wake the receiver when its writer fails, even if ASGI is still waiting."""
        self._handling = False
        receive = asyncio.create_task(self.ws.receive_text())
        closing = asyncio.create_task(self.closed.wait())
        try:
            done, _ = await asyncio.wait({receive, closing}, return_when=asyncio.FIRST_COMPLETED)
            if closing in done:
                return None
            raw = receive.result()
            self._handling = True
            if self._busy_timer is None:
                self._busy_timer = asyncio.get_running_loop().call_later(BUSY_INTERVAL_SECONDS, self._report_busy)
            return raw
        finally:
            for task in (receive, closing):
                if not task.done():
                    task.cancel()
            await asyncio.gather(receive, closing, return_exceptions=True)

    async def aclose(self, code: int = 1000, reason: str = "") -> None:
        self.request_close(code, reason)
        if self._writer is not None:
            await asyncio.shield(self._writer)

    async def _write(self) -> None:
        self._writer_started = True
        try:
            while not self._closing:
                await self._wake.wait()
                while not self._closing:
                    if self._queue:
                        frame = self._queue.popleft()
                    elif self._signal is not None:
                        frame, self._signal = self._signal, None
                    else:
                        break
                    decision = await self._delivery_decision(frame)
                    if decision == "close":
                        return
                    if decision == "send" and (text := self._current_warning_frame(frame)) is not None:
                        await asyncio.wait_for(self.ws.send_text(text), SEND_TIMEOUT_SECONDS)
                    # request_close owns the complete reset when it interrupts
                    # an in-flight operation. Otherwise this frame releases once.
                    if not self._closing and frame.size:
                        self._pending_frames -= 1
                        self._pending_bytes -= frame.size
                self._wake.clear()
        except asyncio.CancelledError:
            pass  # The connection owner interrupted an in-flight send.
        except TimeoutError:
            self.request_close(1013, "Reconnect to synchronize")
        except (WebSocketDisconnect, RuntimeError):
            self.request_close()
        except Exception:
            logger.exception("WebSocket writer failed")
            self.request_close(1011, "Reconnect to synchronize")
        finally:
            # This coroutine is the sole sender, including its close frame.
            self._closing = True
            self.manager.remove_broadcast(self.key)
            self._clear_pending()
            self.closed.set()
            try:
                await asyncio.wait_for(
                    self.ws.close(code=self._close_code, reason=self._close_reason),
                    CLOSE_TIMEOUT_SECONDS,
                )
            except (TimeoutError, WebSocketDisconnect, RuntimeError):
                pass
            except Exception:
                logger.debug("WebSocket close failed", exc_info=True)
            finally:
                _connections.discard(self)


async def shutdown_connections() -> None:
    """Drain each connection's sender before the application's DB goes away."""
    owners = list(_connections)
    for owner in owners:
        owner.request_close(1012, "Service restarting")
    if owners:
        await asyncio.gather(*(owner.aclose() for owner in owners))
