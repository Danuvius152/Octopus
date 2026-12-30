"""One native connection's wire identities and response waiters, without I/O policy."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from .rpc_frames import valid_response

# Reserve native identity metadata inside HarnessRun's 4 MiB JSONL budget.
FRAME_LIMIT_BYTES = 4 * 1024 * 1024 - 4096
RPC_TIMEOUT = 20.0
# Fixed-width correlation IDs also bound pure first-input capacity estimates,
# independently of how many model/list pages precede the business input.
RPC_ID_PLACEHOLDER = "octopus:" + "0" * 32


class NativeProtocolError(RuntimeError):
    pass


@asynccontextmanager
async def rpc_budget() -> AsyncIterator[Callable[[], None]]:
    """One clock for lock, write, drain and acknowledgement."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RPC_TIMEOUT

    def check() -> None:
        # An uncontended lock or a synchronous guard need not yield to timers.
        if loop.time() >= deadline:
            raise TimeoutError("Codex RPC deadline expired")

    async with asyncio.timeout_at(deadline):
        check()
        yield check
        check()


async def list_models(request: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]) -> AsyncIterator[dict[str, Any]]:
    """Include saved, hidden models. A partial list cannot establish capabilities."""
    params: dict[str, Any] = {"includeHidden": True}
    cursors: set[str] = set()
    while True:
        page = await request("model/list", params)
        if not isinstance(page.get("data"), list):
            raise NativeProtocolError("Invalid Codex model list")
        for item in page["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("model"), str) or not item["model"]:
                raise NativeProtocolError("Invalid Codex model entry")
            yield item
        cursor = page.get("nextCursor")
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise NativeProtocolError("Codex model catalog returned an invalid cursor")
        cursors.add(cursor)
        params = {"includeHidden": True, "cursor": cursor}


class NativeRpcError(NativeProtocolError):
    """Retain the exact RPC error alongside its typed provider facts."""

    def __init__(self, error: dict[str, Any], *, diagnostic: dict[str, Any]) -> None:
        safe_error = error if isinstance(error, dict) else {}
        self.error = safe_error
        details = safe_error.get("data")
        self.provider_error = {**(details if isinstance(details, dict) else {}), "message": safe_error.get("message")}
        super().__init__(json.dumps(diagnostic))


def frame_fingerprint(frame: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(frame, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def encode_frame(identifier: str, method: str, params: dict[str, Any]) -> bytes:
    line = json.dumps({"id": identifier, "method": method, "params": params}, ensure_ascii=False)
    data = (line + "\n").encode(errors="backslashreplace")
    if len(data) > FRAME_LIMIT_BYTES:
        advice = ". Shorten the new input before retrying." if method == "turn/start" else ""
        raise ValueError(f"Codex JSONL {method} uses {len(data)} bytes; limit is {FRAME_LIMIT_BYTES} bytes{advice}")
    return data


@dataclass(frozen=True)
class RpcRequest:
    identifier: str
    data: bytes
    response: asyncio.Future[dict[str, Any]]
    _connection: RpcConnection

    def __enter__(self) -> RpcRequest:
        return self

    def __exit__(self, *_: Any) -> None:
        self._connection._release(self)


class RpcConnection:
    def __init__(self) -> None:
        self.generation = uuid.uuid4().hex
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._closed = False

    def request(self, method: str, params: dict[str, Any]) -> RpcRequest:
        if self._closed:
            raise NativeProtocolError("Native connection is closed")
        identifier = f"octopus:{uuid.uuid4().hex}"
        data = encode_frame(identifier, method, params)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[identifier] = future
        return RpcRequest(identifier, data, future, self)

    def _release(self, request: RpcRequest) -> None:
        self._pending.pop(request.identifier, None)
        if request.response.done() and not request.response.cancelled():
            request.response.exception()

    def waiting(self, identifier: str) -> bool:
        return identifier in self._pending

    def resolve(self, identifier: str, result: dict[str, Any]) -> None:
        future = self._pending.get(identifier)
        if future is not None and not future.done():
            future.set_result(result)

    def reject(self, identifier: str, error: BaseException) -> None:
        future = self._pending.get(identifier)
        if future is not None and not future.done():
            future.set_exception(error)

    def receive(self, frame: dict[str, Any], *, format_error: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        identifier = frame.get("id")
        if not isinstance(identifier, str) or identifier not in self._pending:
            return
        if not valid_response(frame):
            kind = "error" if "error" in frame else "response"
            self.reject(identifier, NativeProtocolError(f"Malformed native RPC {kind}"))
        elif "error" in frame:
            error = frame["error"]
            self.reject(identifier, NativeRpcError(error, diagnostic=format_error(error)))
        else:
            self.resolve(identifier, frame["result"])

    def reject_all(self, error: BaseException, *, exclude: set[str] | None = None) -> None:
        for identifier in self._pending:
            if not exclude or identifier not in exclude:
                self.reject(identifier, error)

    def close(self, error: BaseException, *, exclude: set[str] | None = None) -> None:
        self._closed = True
        self.reject_all(error, exclude=exclude)
