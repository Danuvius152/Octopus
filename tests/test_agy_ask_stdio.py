import asyncio
import hashlib
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "server/harness/_agy_ask_stdio.py"


@pytest.mark.parametrize("scenario", ["initialize", "tools/list", "tool-result", "tool-headers", "tool-eof",
                                      "tool-reuse", "tool-discover", "tool-surrogate", "reconnect"])
async def test_stdio_separates_connection_from_tool_wait(tmp_path, scenario):
    held = asyncio.Event()
    disconnected = asyncio.Event()
    retired = asyncio.Event()
    get_count = 0
    tool_calls = []

    async def http(reader, writer):
        nonlocal get_count
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            verb = head.split(b" ", 1)[0]
            headers = {name.lower(): value.strip() for line in head.splitlines()[1:] if b":" in line
                       for name, value in [line.split(b":", 1)]}
            assert headers[b"authorization"] == b"Bearer fixture"
            if verb == b"GET":
                get_count += 1
                if get_count == 1:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                                 b"Content-Length: 0\r\n\r\n")
                    await writer.drain()
                    return
                assert headers[b"mcp-session-id"] == b"original"
                held.set()
                await reader.read()
                disconnected.set()
                return
            if verb == b"DELETE":
                assert headers[b"mcp-session-id"] == b"original"
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
                retired.set()
                return
            size = int(headers.get(b"content-length", 0))
            request = json.loads(await reader.readexactly(size))
            if request["method"] == "notifications/initialized":
                writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            if scenario in {"tool-reuse", "tool-discover"} and request["method"] == "tools/list":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
                await writer.drain()
                await reader.read()
                return
            if request["method"] == scenario:
                held.set()
                await reader.read()
                disconnected.set()
                return
            if request["method"] == "tools/call":
                tool_calls.append(request["id"])
                held.set()
                if scenario == "tool-headers":
                    await reader.read()
                    disconnected.set()
                    return
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
                await writer.drain()
                await asyncio.sleep(.75)
                if scenario == "tool-eof":
                    return
                result = {"content": [{"type": "text", "text": "original answer"}]}
                data = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
                writer.write(b"event: message\ndata: " + data + b"\n\n")
                await writer.drain()
                return
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "test", "version": "1"}}
            content = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            session = b"Mcp-Session-Id: original\r\n"
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                         + session + f"Content-Length: {len(content)}\r\n\r\n".encode() + content)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(http, "127.0.0.1", 0) as listener:
        config = tmp_path / "ask.json"
        config.write_text(json.dumps({
            "url": f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/mcp",
            "bearer": "fixture",
            "setup_timeout": .5,
        }))
        worker = await asyncio.create_subprocess_exec(
            sys.executable, str(_SCRIPT), str(config), hashlib.sha256(config.read_bytes()).hexdigest(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            assert worker.stdin is not None and worker.stdout is not None

            async def send(identifier, method, params):
                frame = {"jsonrpc": "2.0", "method": method, "params": params}
                if identifier is not None:
                    frame["id"] = identifier
                worker.stdin.write(json.dumps(frame).encode() + b"\n")
                await worker.stdin.drain()

            async with asyncio.timeout(6):
                await send(1, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                             "clientInfo": {"name": "test", "version": "1"}})
                if scenario != "initialize":
                    opened = json.loads(await worker.stdout.readline())
                    assert opened["id"] == 1 and "result" in opened
                    if scenario == "reconnect":
                        await send(None, "notifications/initialized", {})
                    elif scenario.startswith("tool-"):
                        if scenario == "tool-surrogate":
                            await send(9, "tools/call", {"name": "user", "arguments": {"question": "坏\ud800"}})
                            rejected = json.loads(await worker.stdout.readline())
                            assert rejected["id"] == 9 and rejected["error"]["code"] == -32600
                            assert not tool_calls
                        if scenario in {"tool-reuse", "tool-discover"}:
                            await send(2, "tools/list", {})
                        if scenario == "tool-discover":
                            await send(2, "server/discover", {})
                            unsupported = json.loads(await worker.stdout.readline())
                            assert unsupported["id"] == 2 and unsupported["error"]["code"] == -32601
                        await send(3 if scenario == "tool-discover" else 2, "tools/call", {"name": "user", "arguments": {}})
                    else:
                        await send(2, "tools/list", {})
                await held.wait()
                if scenario in {"tool-result", "tool-reuse", "tool-discover", "tool-surrogate"}:
                    result = json.loads(await worker.stdout.readline())
                    assert result["id"] == (3 if scenario == "tool-discover" else 2)
                    assert result["result"]["content"] == [{"type": "text", "text": "original answer"}]
                    worker.stdin.close()
                elif scenario != "tool-eof":
                    await disconnected.wait()
                    if scenario == "reconnect":
                        assert get_count >= 2 and worker.returncode is None
                        worker.stdin.close()
                if scenario != "initialize":
                    await retired.wait()
                assert await worker.stdout.read() == b""
                assert await worker.wait() == 0
                assert tool_calls == ([3] if scenario == "tool-discover" else [2] if scenario.startswith("tool-") else [])
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()
