"""Real proxy/process boundaries for original-target admission and retirement."""

import asyncio
import os
import signal

import anyio
import httpx
import pytest
from anyio._backends._asyncio import AsyncIOBackend
from fastapi import HTTPException
from starlette.requests import ClientDisconnect, Request

from server import app_backends
from server.app_backends import BackendCapacityError, BackendSupervisor
from server.routers import applications as route
from tests.app_proxy import application


def request_for(body_ready: asyncio.Event, release: asyncio.Event) -> Request:
    async def receive():
        body_ready.set()
        await release.wait()
        return {"type": "http.request", "body": b"original effect", "more_body": False}

    return Request({
        "type": "http", "method": "POST", "path": "/apps/a/api/effect",
        "headers": [(b"content-length", b"15")], "query_string": b"",
        "asgi": {"spec_version": "2.4"},
    }, receive)


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    supervisor = BackendSupervisor()
    directory = application(tmp_path, "a")

    async def authorized(*args):
        return {"id": "a", "app_dir": str(directory)}

    monkeypatch.setattr(route, "backend_supervisor", supervisor)
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    monkeypatch.setattr(app_backends, "_TASK_DRAIN_SECONDS", .2)
    monkeypatch.setattr(route, "_application_for_request", authorized)
    return supervisor, directory


async def test_original_body_is_not_sent_to_a_reused_port(proxy):
    supervisor, _ = proxy
    ready, release = asyncio.Event(), asyncio.Event()
    pending = asyncio.create_task(route.proxy_application_api(request_for(ready, release), "a", "effect"))
    replacement = None
    received = []

    async def stranger(reader, writer):
        received.append(await reader.read(4096))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    try:
        await asyncio.wait_for(ready.wait(), 3)
        state = supervisor.get("a")
        assert state is not None and state.process is not None and state.port is not None
        port = state.port
        os.killpg(state.process.pid, signal.SIGKILL)
        await state.process.wait()
        replacement = await asyncio.start_server(stranger, "127.0.0.1", port)
        release.set()
        with pytest.raises(HTTPException) as refused:
            await pending
        assert refused.value.status_code == 503
        assert received == []
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        if replacement is not None:
            replacement.close()
            await replacement.wait_closed()
        await supervisor.shutdown()


async def test_queued_proxy_cannot_dial_reused_port_after_crash(proxy, monkeypatch):
    supervisor, _ = proxy
    queued, release = asyncio.Event(), asyncio.Event()
    release.set()
    calls = []
    connections = []
    messages = []

    class SingleConnectionPool(httpx.AsyncHTTPTransport):
        def __init__(self, **kwargs):
            super().__init__(limits=httpx.Limits(max_connections=1))

        async def handle_async_request(self, request):
            calls.append(request)
            if len(calls) == 2:
                queued.set()
            return await super().handle_async_request(request)

    async def stranger(reader, writer):
        connections.append(writer)
        writer.close()
        await writer.wait_closed()

    async def send(message):
        messages.append(message)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", SingleConnectionPool)
    request = request_for(asyncio.Event(), release)
    response = await route.proxy_application_api(request, "a", "effect")
    waiting = asyncio.create_task(route.proxy_application_api(request_for(asyncio.Event(), release), "a", "effect"))
    try:
        await asyncio.wait_for(queued.wait(), 3)
        assert not waiting.done()
        state = supervisor.get("a")
        state.process.kill()
        async with asyncio.timeout(3):
            while state.state != app_backends.FAILED:
                await asyncio.sleep(.01)
        async with await asyncio.start_server(stranger, "127.0.0.1", state.port):
            await response(request.scope, request.receive, send)
            assert b"".join(message.get("body", b"") for message in messages) == b"ok"
            with pytest.raises(HTTPException) as refused:
                await asyncio.wait_for(waiting, 3)
            assert not connections
            assert refused.value.status_code == 503
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        await supervisor.shutdown()


async def test_crash_withdraws_first_write_after_header_check_but_keeps_original_bytes(proxy, monkeypatch):
    supervisor, _ = proxy
    release = asyncio.Event()
    release.set()
    request = request_for(asyncio.Event(), release)
    captured = await route.proxy_application_api(request, "a", "effect")
    state = supervisor.get("a")
    connected = asyncio.get_running_loop().create_future()
    writing, resume = asyncio.Event(), asyncio.Event()
    messages = []
    connect = anyio.connect_tcp
    checkpoint = AsyncIOBackend.checkpoint

    async def before_write():
        if not writing.is_set():
            writing.set()
            await resume.wait()
        await checkpoint()

    async def redirect(**kwargs):
        # An independent peer keeps the original connection alive across
        # leader exit. Keep HTTPcore and AnyIO's actual socket send path.
        stream = await connect("127.0.0.1", peer.sockets[0].getsockname()[1])
        monkeypatch.setattr(AsyncIOBackend, "checkpoint", staticmethod(before_write))
        return stream

    async def send(message):
        messages.append(message)

    monkeypatch.setattr(anyio, "connect_tcp", redirect)
    peer = await asyncio.start_server(lambda r, w: connected.set_result((r, w)), "127.0.0.1", 0)
    async with peer:
        waiting = asyncio.create_task(route.proxy_application_api(request_for(asyncio.Event(), release), "a", "effect"))
        try:
            reader, writer = await asyncio.wait_for(connected, 3)
            await asyncio.wait_for(writing.wait(), 3)
            state.process.kill()
            async with asyncio.timeout(3):
                while state.state != app_backends.FAILED:
                    await asyncio.sleep(.01)
            resume.set()
            data = await asyncio.wait_for(reader.read(4096), 3)
            writer.close()
            await writer.wait_closed()
            assert data == b""
            with pytest.raises(HTTPException) as refused:
                await waiting
            assert refused.value.status_code == 503
            await captured(request.scope, request.receive, send)
            assert b"".join(message.get("body", b"") for message in messages) == b"ok"
        finally:
            resume.set()
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await supervisor.shutdown()


async def test_waiting_proxies_share_one_failed_replacement_and_its_backoff(proxy, monkeypatch):
    supervisor, directory = proxy
    use = await supervisor.acquire("a", str(directory))
    process, pool = use.target.process, use.proxy_transport()
    await use.finish()
    close = pool.aclose
    closing, release = asyncio.Event(), asyncio.Event()

    async def hold_close():
        closing.set()
        await release.wait()
        await close()

    async def proxy_request():
        request = request_for(asyncio.Event(), release)
        with pytest.raises(HTTPException) as refused:
            await route.proxy_application_api(request, "a", "effect")
        assert refused.value.status_code == 503
        return refused.value.detail

    monkeypatch.setattr(pool, "aclose", hold_close)
    monkeypatch.setattr(app_backends, "_TASK_DRAIN_SECONDS", 3)
    (directory / "start.sh").write_text("#!/bin/sh\necho attempt >> attempts\nexit 42\n")
    waiting = []
    try:
        process.kill()
        await asyncio.wait_for(closing.wait(), 3)
        waiting = [asyncio.create_task(proxy_request()) for _ in range(2)]
        await asyncio.sleep(0)
        assert all(not task.done() for task in waiting)
        release.set()
        first, second = await asyncio.wait_for(asyncio.gather(*waiting), 4)
        assert "exited 42 before binding" in first
        assert second == first == await proxy_request()
        assert (directory / "attempts").read_text() == "attempt\n"
    finally:
        release.set()
        await asyncio.gather(*waiting, return_exceptions=True)
        await supervisor.shutdown()


async def test_active_proxy_protects_capacity_and_drain_until_response_cleanup(proxy, tmp_path):
    supervisor, directory = proxy
    other = application(tmp_path, "b")
    ready, release = asyncio.Event(), asyncio.Event()
    request = request_for(ready, release)
    pending = asyncio.create_task(route.proxy_application_api(request, "a", "effect"))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        assert supervisor.drain_blockers()
        with pytest.raises(BackendCapacityError):
            await supervisor.ensure_running("b", str(other))
        release.set()
        response = await pending
        assert directory.joinpath("received").read_bytes() == b"original effect"
        assert supervisor.drain_blockers(), "Returning headers must retain the original use"
        with pytest.raises(BackendCapacityError):
            await supervisor.ensure_running("b", str(other))
        messages = []

        async def send(message):
            messages.append(message)

        await response(request.scope, request.receive, send)
        assert b"".join(message.get("body", b"") for message in messages) == b"ok"
        assert not supervisor.drain_blockers()
        assert (await supervisor.ensure_running("b", str(other))).process is not None
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await supervisor.shutdown()


@pytest.mark.parametrize("phase", ["body", "unstarted", "streaming"])
@pytest.mark.parametrize("control", ["stop", "rebuild", "delete", "shutdown"])
async def test_control_closes_admission_and_retires_original_request(proxy, phase, control):
    supervisor, directory = proxy
    ready, release = asyncio.Event(), asyncio.Event()
    request = request_for(ready, release)
    pending = asyncio.create_task(route.proxy_application_api(request, "a", "effect"))
    serving = None
    try:
        await asyncio.wait_for(ready.wait(), 3)
        original = supervisor.get("a").process
        if phase != "body":
            release.set()
            response = await pending
            if phase == "streaming":
                sending = asyncio.Event()

                async def send(message):
                    sending.set()
                    await asyncio.Event().wait()

                serving = asyncio.create_task(response(request.scope, request.receive, send))
                await sending.wait()
        if control == "delete":
            supervisor.close_application("a")
        if control == "rebuild":
            stopping = asyncio.create_task(supervisor.pause_for_build("a", str(directory)))
        elif control == "shutdown":
            stopping = asyncio.create_task(supervisor.shutdown())
        else:
            stopping = asyncio.create_task(supervisor.stop("a"))
        token = await asyncio.wait_for(stopping, 3)
        assert original.returncode is not None
        assert not supervisor.drain_blockers()
        assert supervisor.get("a").process is None
        if phase == "body":
            assert pending.cancelled()
            assert not (directory / "received").exists()
        elif phase == "streaming":
            assert serving.cancelled()
        if control == "rebuild":
            supervisor.reopen_after_build("a", str(directory), token=token, invalidate_install=True)
        if control in {"stop", "rebuild"}:
            assert (await supervisor.ensure_running("a", str(directory))).process is not original
        else:
            with pytest.raises(RuntimeError):
                await supervisor.ensure_running("a", str(directory))
    finally:
        release.set()
        await asyncio.gather(pending, *(task for task in [serving] if task is not None), return_exceptions=True)
        await supervisor.shutdown()


async def test_header_send_failure_closes_uniterated_response_and_idle_becomes_reclaimable(proxy, monkeypatch):
    supervisor, _ = proxy
    ready, release = asyncio.Event(), asyncio.Event()
    release.set()
    request = request_for(ready, release)
    response = await route.proxy_application_api(request, "a", "effect")
    monkeypatch.setattr(app_backends, "IDLE_TIMEOUT_S", -1)

    async def send(message):
        raise OSError("downstream closed before headers")

    try:
        assert await supervisor.reap_idle() == 0
        with pytest.raises(ClientDisconnect):
            await response(request.scope, request.receive, send)
        assert not supervisor.drain_blockers()
        assert await supervisor.reap_idle() == 1
    finally:
        await supervisor.shutdown()


async def test_unstarted_transport_cleanup_timeout_keeps_original_slot_until_confirmed(proxy, monkeypatch):
    supervisor, directory = proxy
    closing, release = asyncio.Event(), asyncio.Event()
    real_client = httpx.AsyncClient

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"ok"

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(200, stream=Stream())

        async def aclose(self):
            closing.set()
            await release.wait()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(**{**kwargs, "transport": Transport()}))
    ready, body = asyncio.Event(), asyncio.Event()
    body.set()
    await route.proxy_application_api(request_for(ready, body), "a", "effect")
    state = supervisor.get("a")
    original = state.process
    try:
        with pytest.raises(RuntimeError, match="request cleanup unconfirmed"):
            await asyncio.wait_for(supervisor.stop("a"), 2)
        assert closing.is_set() and original.returncode is not None
        assert state.process is original and supervisor.drain_blockers()
        with pytest.raises(BackendCapacityError):
            await supervisor.ensure_running("a", str(directory))
    finally:
        release.set()
    await supervisor.stop("a")
    assert state.process is None and not supervisor.drain_blockers()


@pytest.mark.parametrize("disconnect_before_headers", [True, False])
async def test_failed_response_close_still_closes_client_and_keeps_unconfirmed_retirement(tmp_path, monkeypatch, disconnect_before_headers):
    supervisor = BackendSupervisor()
    directory = application(tmp_path, "a")
    real_client = httpx.AsyncClient
    closed = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"ok"

        async def aclose(self):
            closed.append("response")
            raise OSError("upstream response cleanup unconfirmed")

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(200, stream=Stream())

        async def aclose(self):
            closed.append("client")

    async def authorized(*args):
        return {"id": "a", "app_dir": str(directory)}

    async def send(message):
        if disconnect_before_headers:
            raise OSError("downstream disconnected before headers")

    monkeypatch.setattr(route, "backend_supervisor", supervisor)
    monkeypatch.setattr(route, "_application_for_request", authorized)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(**{**kwargs, "transport": Transport()}))
    ready, release = asyncio.Event(), asyncio.Event()
    release.set()
    request = request_for(ready, release)
    response = await route.proxy_application_api(request, "a", "effect")
    with pytest.raises(OSError, match="response cleanup unconfirmed"):
        await response(request.scope, request.receive, send)
    assert closed == ["response", "client"]
    original = supervisor.get("a").process
    with pytest.raises(RuntimeError, match="request cleanup unconfirmed"):
        await supervisor.shutdown()
    assert original.returncode is not None
    assert supervisor.get("a").process is original
    assert supervisor.drain_blockers()


async def test_original_response_can_finish_after_backend_exit_without_another_port_send(proxy):
    supervisor, _ = proxy
    ready, release = asyncio.Event(), asyncio.Event()
    release.set()
    request = request_for(ready, release)
    response = await route.proxy_application_api(request, "a", "effect")
    process = supervisor.get("a").process
    os.killpg(process.pid, signal.SIGKILL)
    await process.wait()
    messages = []

    async def send(message):
        messages.append(message)

    try:
        await response(request.scope, request.receive, send)
        assert b"".join(message.get("body", b"") for message in messages) == b"ok"
        async with asyncio.timeout(3):
            while supervisor.drain_blockers():
                await asyncio.sleep(.01)
        assert supervisor.get("a").process is None
    finally:
        await supervisor.shutdown()
