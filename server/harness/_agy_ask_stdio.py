"""Connect one native AGY stdio peer to its original mounted Octopus ask."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import stat
import sys
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import TYPE_CHECKING

import httpx
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp import types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.message import SessionMessage

if TYPE_CHECKING or __package__:
    from .rpc_frames import valid_method, valid_response
else:  # AGY starts this file directly.
    from rpc_frames import valid_method, valid_response


class _AskResponseStream(httpx.AsyncByteStream):
    def __init__(self, original: httpx.AsyncByteStream, stopped: asyncio.Event) -> None:
        self._original = original
        self._stopped = stopped

    async def __aiter__(self) -> AsyncIterator[bytes]:
        # The SDK closes an SSE response as soon as it reads the terminal RPC.
        # Reaching EOF here means the response ended before that point.
        try:
            async for chunk in self._original:
                yield chunk
        except Exception:
            self._stopped.set()
            raise
        self._stopped.set()

    async def aclose(self) -> None:
        await self._original.aclose()


class _AskHttpTransport(httpx.AsyncHTTPTransport):
    def __init__(self, setup_timeout: float, stopped: asyncio.Event) -> None:
        super().__init__(trust_env=False)
        self._setup_timeout = setup_timeout
        self._stopped = stopped

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # Bound HTTP preparation through the response headers. After that an
        # ask POST can legitimately wait for the original human answer.
        async with asyncio.timeout(self._setup_timeout):
            response = await super().handle_async_request(request)
        if request.method == "POST" and response.headers.get("content-type", "").lower().startswith("text/event-stream"):
            assert isinstance(response.stream, httpx.AsyncByteStream)
            response.stream = _AskResponseStream(response.stream, self._stopped)
        return response


async def _write(writer: asyncio.StreamWriter, message: types.JSONRPCMessage) -> None:
    writer.write(message.model_dump_json(by_alias=True, exclude_none=True).encode() + b"\n")
    await writer.drain()


async def _relay(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    incoming: MemoryObjectReceiveStream[SessionMessage | Exception],
    outgoing: MemoryObjectSendStream[SessionMessage],
    setup_timeout: float,
    stopped: asyncio.Event,
) -> None:
    loop = asyncio.get_running_loop()
    deadlines: dict[types.RequestId, asyncio.TimerHandle] = {}

    async def from_agy() -> None:
        try:
            while line := await reader.readline():
                raw = json.loads(line)
                # The SDK can parse a request with an invalid id as a notification.
                if not isinstance(raw, dict) or not (valid_method(raw) or valid_response(raw)):
                    raise ValueError("Malformed AGY ask frame")
                request = "method" in raw and "id" in raw
                if request:
                    previous = deadlines.pop(raw["id"], None)
                    if previous is not None:
                        previous.cancel()
                try:
                    # Python object validation accepts lone surrogates which
                    # the SDK's UTF-8 HTTP transport cannot subsequently send.
                    message = types.JSONRPCMessage.model_validate_json(line)
                except ValueError:
                    if not request:
                        raise ValueError("Malformed AGY ask frame") from None
                    error = {"jsonrpc": "2.0", "id": raw["id"],
                             "error": {"code": -32600, "message": "Invalid Request"}}
                    writer.write(json.dumps(error).encode() + b"\n")
                    await writer.drain()
                    continue
                frame = message.root
                if isinstance(frame, types.JSONRPCRequest):
                    if frame.method == "server/discover":
                        # The private ask endpoint uses standard MCP initialization.
                        await _write(writer, types.JSONRPCMessage(types.JSONRPCError(
                            jsonrpc="2.0", id=frame.id,
                            error=types.ErrorData(code=-32601, message="Method not found"),
                        )))
                        continue
                    if frame.method != "tools/call":
                        deadlines[frame.id] = loop.call_later(setup_timeout, stopped.set)
                elif isinstance(frame, types.JSONRPCNotification) and frame.method == "notifications/roots/list_changed":
                    # Ask has no roots capability and AGY sends this before initialize.
                    continue
                await outgoing.send(SessionMessage(message))
        finally:
            stopped.set()

    async def from_octopus() -> None:
        try:
            async for result in incoming:
                if isinstance(result, Exception):
                    return
                await _write(writer, result.message)
                response = result.message.root
                if isinstance(response, (types.JSONRPCResponse, types.JSONRPCError)):
                    deadline = deadlines.pop(response.id, None)
                    if deadline is not None:
                        deadline.cancel()
        finally:
            stopped.set()

    loop.add_signal_handler(signal.SIGTERM, stopped.set)
    try:
        async with asyncio.TaskGroup() as tasks:
            reading = tasks.create_task(from_agy())
            writing = tasks.create_task(from_octopus())
            await stopped.wait()
            reading.cancel()
            writing.cancel()
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        for deadline in deadlines.values():
            deadline.cancel()


async def run(url: str, bearer: str, setup_timeout: float) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=2**22)
    input_pipe, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    try:
        output_pipe, output_protocol = await loop.connect_write_pipe(
            lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()), sys.stdout.buffer,
        )
        writer = asyncio.StreamWriter(output_pipe, output_protocol, None, loop)
        try:
            stopped = asyncio.Event()
            options = httpx.Timeout(setup_timeout, read=None)
            async with httpx.AsyncClient(
                timeout=options, headers={"Authorization": f"Bearer {bearer}", "X-Octopus-AGY-Ask-Relay": "1"},
                trust_env=False,
                transport=_AskHttpTransport(setup_timeout, stopped),
            ) as client:
                session_id = None
                try:
                    async with streamable_http_client(url, http_client=client, terminate_on_close=False) as (
                        incoming, outgoing, get_session_id,
                    ):
                        try:
                            await _relay(reader, writer, incoming, outgoing, setup_timeout, stopped)
                        finally:
                            session_id = get_session_id()
                except* TimeoutError:
                    # Expired POST preparation closes this peer's stdio after
                    # the SDK cancels its streams and we retire its HTTP session.
                    pass
                finally:
                    if session_id is not None:
                        with suppress(TimeoutError, httpx.HTTPError):
                            async with asyncio.timeout(1):
                                await client.delete(url, headers={"Mcp-Session-Id": session_id})
        finally:
            writer.close()
    finally:
        input_pipe.close()


def _load_route(path: str, digest: str) -> dict:
    # Read once. A delayed relay must never open a connection using a
    # different route from the one carried by the mounted MCP entry.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
            raise ValueError("invalid private ask route")
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("private ask route changed")
    return json.loads(data)


if __name__ == "__main__":
    config = _load_route(*sys.argv[1:])
    asyncio.run(run(**config))
