"""Real proxy/process boundaries for original-target admission and retirement."""

import asyncio
import os
import signal
import socket
import subprocess
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock

import anyio
import httpx
import pytest
from anyio._backends._asyncio import AsyncIOBackend
from fastapi import HTTPException
from starlette.requests import ClientDisconnect, Request

from server import app_backends
from server.app_backend_sockets import Ownership, probe_ipv4_ownership, socket_ownership
from server.app_backends import BackendCapacityError, BackendSupervisor
from server.routers import applications as route
from tests.app_proxy import application, write_backend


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


async def post_effect():
    async def send(message):
        pass

    release = asyncio.Event()
    release.set()
    request = request_for(asyncio.Event(), release)
    response = await route.proxy_application_api(request, "a", "effect")
    await response(request.scope, request.receive, send)
    assert response.status_code == 200


@pytest.fixture
def child_proxy(proxy):
    supervisor, directory = proxy
    script = directory / "start.sh"
    script.rename(directory / "worker.sh")
    script.write_text('#!/bin/sh\n./worker.sh &\nwait "$!"\n')
    script.chmod(0o700)
    return supervisor, directory


@pytest.mark.parametrize("fault", [None, PermissionError, FileNotFoundError, ProcessLookupError])
async def test_unrelated_pid_cannot_disqualify_a_child_server(child_proxy, monkeypatch, fault):
    supervisor, directory = child_proxy
    unrelated = os.getpid()
    scandir, getpgid = os.scandir, os.getpgid
    queried = []

    def unrelated_first(path="."):
        if path != "/proc":
            return scandir(path)
        with scandir(path) as entries:
            return nullcontext(sorted(entries, key=lambda entry: entry.name != str(unrelated)))

    def lookup(pid):
        if pid == unrelated:
            queried.append(pid)
            if fault:
                raise fault()
        return getpgid(pid)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", unrelated_first)
            patch.setattr(os, "getpgid", lookup)
            state = await supervisor.ensure_running("a", str(directory))
            assert state.state == app_backends.RUNNING, state.error
            assert queried
            queried.clear()
            leader = state.process
            await post_effect()
            assert queried
            assert (directory / "received").read_bytes() == b"original effect"
        (directory / "received").unlink()
        await post_effect()
        assert (directory / "received").read_bytes() == b"original effect"
        assert supervisor.get("a").process is leader and leader.returncode is None
    finally:
        await supervisor.shutdown()


async def test_closed_peer_preserves_concurrent_request(proxy, monkeypatch):
    supervisor, directory = proxy
    write_backend(directory, r"""
import os, socket, time
from pathlib import Path
with socket.socket() as listener:
    listener.bind(("127.0.0.1", int(os.environ["PORT"])))
    listener.listen()
    listener.accept()[0].close()  # readiness probe
    with listener.accept()[0] as active:
        data = b""
        while not data.endswith(b"original effect"):
            chunk = active.recv(4096)
            if not chunk:
                raise RuntimeError("request aborted")
            data += chunk
        Path("active").touch()
        listener.accept()[0].close()
        while not Path("release").exists():
            time.sleep(.01)
        active.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    time.sleep(60)
""")
    connect = anyio.connect_tcp
    sends = []

    async def closed_before_verification(**kwargs):
        stream = await connect(**kwargs)
        with pytest.raises(anyio.EndOfStream):
            await stream.receive()
        stream.send = AsyncMock(wraps=stream.send)
        sends.append(stream.send)
        return stream

    active = asyncio.create_task(post_effect())
    try:
        async with asyncio.timeout(5):
            while not (directory / "active").exists():
                await asyncio.sleep(.01)
            leader = supervisor.get("a").process
            monkeypatch.setattr(anyio, "connect_tcp", closed_before_verification)
            with pytest.raises(HTTPException) as refused:
                await post_effect()
            assert refused.value.status_code == 503
            (send,) = sends
            send.assert_not_called()
            (directory / "release").touch()
            await active
            assert supervisor.get("a").process is leader and leader.returncode is None
    finally:
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)
        await supervisor.shutdown()


async def test_ipv4_proxy_without_ipv6_table(proxy, monkeypatch):
    supervisor, directory = proxy
    original = Path.open
    fault = FileNotFoundError

    def open_table(path, *args, **kwargs):
        if path == Path("/proc/net/tcp6"):
            raise fault()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_table)
    try:
        state = await supervisor.ensure_running("a", str(directory))
        assert state.state == app_backends.RUNNING, state.error
        leader = state.process
        fault = PermissionError
        with pytest.raises(HTTPException) as refused:
            await post_effect()
        assert refused.value.status_code == 503
        assert not (directory / "received").exists()
        fault = FileNotFoundError
        await post_effect()
        assert (directory / "received").read_bytes() == b"original effect"
        assert supervisor.get("a").process is leader and leader.returncode is None
    finally:
        await supervisor.shutdown()


@pytest.mark.parametrize("unreadable", ["table", "owner"])
async def test_unverified_connection_closes_before_dispatch_and_allows_recovery(child_proxy, monkeypatch, unreadable):
    supervisor, directory = child_proxy
    scandir, getpgid, connect = os.scandir, os.getpgid, anyio.connect_tcp
    connections = []

    def scan(path="."):
        if path == "/proc":
            raise PermissionError()
        return scandir(path)

    def lookup(pid):
        group = getpgid(pid)
        if group == leader.pid:
            raise PermissionError()
        return group

    async def capture(**kwargs):
        stream = await connect(**kwargs)
        stream.send = AsyncMock(wraps=stream.send)
        connections.append((stream.extra(anyio.abc.SocketAttribute.raw_socket), stream.send))
        return stream

    try:
        state = await supervisor.ensure_running("a", str(directory))
        leader = state.process
        with monkeypatch.context() as patch:
            patch.setattr(anyio, "connect_tcp", capture)
            if unreadable == "table":
                patch.setattr(os, "scandir", scan)
            else:
                patch.setattr(os, "getpgid", lookup)
            with pytest.raises(HTTPException) as refused:
                await asyncio.wait_for(post_effect(), 3)
            assert refused.value.status_code == 503
        (raw, send), = connections
        send.assert_not_called()
        assert raw.fileno() == -1
        assert leader.returncode is None
        assert state.state == app_backends.RUNNING
        assert not (directory / "received").exists()
        await post_effect()
        assert (directory / "received").read_bytes() == b"original effect"
        assert supervisor.get("a").process is leader
    finally:
        await supervisor.shutdown()


@pytest.mark.parametrize("fault", [FileNotFoundError, PermissionError, ProcessLookupError])
def test_inherited_socket_requires_positive_group_evidence(monkeypatch, fault):
    with socket.socket() as listener, socket.socket() as client:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        client.connect(listener.getsockname())
        port = listener.getsockname()[1]
        local = client.getsockname()[1]
        with listener.accept()[0] as peer, peer.dup() as duplicate, subprocess.Popen(
            ["sleep", "30"], pass_fds=(peer.fileno(), duplicate.fileno()), start_new_session=True,
        ) as leader:
            try:
                getpgid, readlink = os.getpgid, os.readlink
                with monkeypatch.context() as patch:
                    patch.setattr(os, "getpgid", lambda pid: os.getpgrp() if pid == leader.pid else getpgid(pid))
                    assert socket_ownership(leader.pid, port, client_port=local) is Ownership.UNKNOWN

                links = {f"/proc/{leader.pid}/fd/{fd}" for fd in (peer.fileno(), duplicate.fileno())}
                visited = set()
                deny_all = True

                def read(path, *args, **kwargs):
                    if path in links:
                        visited.add(path)
                        if deny_all or len(visited) == 1:
                            raise fault()
                    return readlink(path, *args, **kwargs)

                monkeypatch.setattr(os, "readlink", read)
                assert socket_ownership(leader.pid, port, client_port=local) is Ownership.UNKNOWN
                assert visited == links
                deny_all = False
                visited.clear()
                assert socket_ownership(leader.pid, port, client_port=local) is Ownership.OWNED
                assert visited == links
            finally:
                leader.terminate()


def test_worker_disappearing_during_recheck_does_not_hide_another_holder(monkeypatch):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with subprocess.Popen(["sleep", "30"], process_group=0) as leader:
            worker = {"process_group": leader.pid, "pass_fds": (listener.fileno(),)}
            with subprocess.Popen(["sleep", "30"], **worker) as first, subprocess.Popen(
                ["sleep", "30"], **worker,
            ) as second:
                getpgid = os.getpgid
                seen = set()
                failed = False

                def lookup(pid):
                    nonlocal failed
                    if pid in (first.pid, second.pid):
                        if pid in seen and not failed:
                            failed = True
                            raise ProcessLookupError()
                        seen.add(pid)
                    return getpgid(pid)

                try:
                    monkeypatch.setattr(os, "getpgid", lookup)
                    assert socket_ownership(leader.pid, listener.getsockname()[1]) is Ownership.OWNED
                    assert failed and seen == {first.pid, second.pid}
                finally:
                    first.terminate()
                    second.terminate()
                    leader.terminate()


@pytest.mark.skipif(not Path("/proc/net/tcp6").exists(), reason="Requires an IPv6 listener")
def test_ipv6_only_listener_cannot_accept_deferred_ipv4_connection():
    with socket.socket() as listener, socket.socket(socket.AF_INET6) as other:
        listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_DEFER_ACCEPT, 30)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        other.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        other.bind(("::", port))
        other.listen()
        with subprocess.Popen(["sleep", "30"], pass_fds=(other.fileno(),), start_new_session=True) as foreign:
            other.close()
            try:
                with socket.create_connection(listener.getsockname()) as client:
                    local = client.getsockname()[1]
                    assert socket_ownership(os.getpgrp(), port, client_port=local) is Ownership.OWNED
            finally:
                foreign.terminate()


def test_same_port_listener_does_not_prove_connection_ownership():
    with socket.socket() as first, socket.socket() as second, socket.socket() as client:
        first.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        first.bind(("127.0.0.1", 0))
        first.listen()
        address = first.getsockname()
        client.connect(address)
        port, local = address[1], client.getsockname()[1]
        assert socket_ownership(os.getpgrp(), port, client_port=local) is Ownership.PENDING
        with first.accept()[0]:
            assert socket_ownership(os.getpgrp(), port, client_port=local) is Ownership.OWNED
            # Add a second group only after accept so the exact peer is deterministic.
            second.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            second.setsockopt(socket.IPPROTO_TCP, socket.TCP_DEFER_ACCEPT, 30)
            second.bind(address)
            second.listen()
            with subprocess.Popen(["sleep", "30"], pass_fds=(second.fileno(),), start_new_session=True) as other:
                second.close()
                try:
                    assert socket_ownership(other.pid, port) is Ownership.UNKNOWN
                    assert socket_ownership(other.pid, port, client_port=local) is Ownership.UNKNOWN
                    first.setsockopt(socket.IPPROTO_TCP, socket.TCP_DEFER_ACCEPT, 30)
                    with socket.create_connection(address) as delayed:
                        pending = delayed.getsockname()[1]
                        assert socket_ownership(other.pid, port, client_port=pending) is Ownership.UNKNOWN
                        assert socket_ownership(os.getpgrp(), port, client_port=pending) is Ownership.UNKNOWN
                finally:
                    other.terminate()


async def test_foreign_listener_does_not_establish_readiness_or_lose_its_port(proxy, monkeypatch):
    supervisor, directory = proxy
    write_backend(directory, "import time; time.sleep(60)")
    received = []

    async def stranger(reader, writer):
        received.append(await reader.read())
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(stranger, "127.0.0.1", 0) as peer:
        port = peer.sockets[0].getsockname()[1]
        monkeypatch.setattr(app_backends, "_free_port", lambda: port)
        try:
            state = await asyncio.wait_for(supervisor.ensure_running("a", str(directory)), 3)
            assert state.state == app_backends.FAILED and "port" in state.error
            assert state.process is None and state.port is None and not supervisor.drain_blockers()
            assert peer.is_serving()
            async with asyncio.timeout(2):
                while not received:
                    await asyncio.sleep(.01)
            assert received == [b""]
        finally:
            await supervisor.shutdown()


@pytest.mark.parametrize("defer_accept", [0, 30])
async def test_proxy_checks_the_connected_peer_when_child_listener_is_replaced(proxy, defer_accept):
    supervisor, directory = proxy
    write_backend(directory, f"""
import os, socket, time
from pathlib import Path
if os.fork():
    os.wait()
    Path("closed").touch()
    time.sleep(60)
else:
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_DEFER_ACCEPT, {defer_accept})
        listener.bind(("127.0.0.1", int(os.environ["PORT"])))
        listener.listen()
        while True:
            conn, _ = listener.accept()
            with conn:
                if conn.recv(4096):
                    conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok")
                    break
""")
    release = asyncio.Event()
    release.set()
    received = asyncio.get_running_loop().create_future()

    async def stranger(reader, writer):
        data = await reader.read(4096)
        received.set_result(data)
        if data:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def send(message):
        pass

    try:
        request = request_for(asyncio.Event(), release)
        response = await route.proxy_application_api(request, "a", "effect")
        await response(request.scope, request.receive, send)
        assert response.status_code == 200
        state = supervisor.get("a")
        leader = state.process
        async with asyncio.timeout(3):
            while not (directory / "closed").exists():
                await asyncio.sleep(.01)
        assert leader.returncode is None
        async with await asyncio.start_server(stranger, "127.0.0.1", state.port) as peer:
            peer.sockets[0].setsockopt(socket.IPPROTO_TCP, socket.TCP_DEFER_ACCEPT, defer_accept)
            with pytest.raises(HTTPException) as refused:
                await route.proxy_application_api(request_for(asyncio.Event(), release), "a", "effect")
            assert refused.value.status_code == 503
            assert await asyncio.wait_for(received, 3) == b""
            await asyncio.wait_for(leader.wait(), 3)
            assert peer.is_serving()
            assert state.state == app_backends.FAILED
    finally:
        await supervisor.shutdown()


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
    supervisor, directory = proxy
    # Keep a second reference to the actual accepted socket across leader
    # exit. Redirecting the connection would fail peer verification earlier.
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    peer.bind(b"")
    peer.settimeout(3)
    write_backend(directory, f"""
import http.server, os, socket
class Handler(http.server.BaseHTTPRequestHandler):
 def setup(self):
  super().setup()
  if getattr(self.server, 'served', False):
   with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as copy:
    copy.connect({peer.getsockname()!r})
    socket.send_fds(copy, [b'x'], [self.connection.fileno()])
 def do_POST(self):
  self.rfile.read(int(self.headers['Content-Length']))
  self.server.served = True
  self.send_response(200)
  self.send_header('Content-Length', '2')
  self.end_headers()
  self.wfile.write(b'ok')
http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), Handler).serve_forever()
""")
    release = asyncio.Event()
    release.set()
    request = request_for(asyncio.Event(), release)
    captured = await route.proxy_application_api(request, "a", "effect")
    state = supervisor.get("a")
    writing, resume = asyncio.Event(), asyncio.Event()
    messages = []
    connect = anyio.connect_tcp
    checkpoint = AsyncIOBackend.checkpoint

    async def before_write():
        if not writing.is_set():
            writing.set()
            await resume.wait()
        await checkpoint()

    async def gated_connect(**kwargs):
        stream = await connect(**kwargs)
        monkeypatch.setattr(AsyncIOBackend, "checkpoint", staticmethod(before_write))
        return stream

    async def send(message):
        messages.append(message)

    monkeypatch.setattr(anyio, "connect_tcp", gated_connect)
    with peer:
        waiting = asyncio.create_task(route.proxy_application_api(request_for(asyncio.Event(), release), "a", "effect"))
        try:
            await asyncio.wait_for(writing.wait(), 3)
            _, (fd,), _, _ = await asyncio.to_thread(socket.recv_fds, peer, 1, 1)
            with socket.socket(fileno=fd) as reader:
                reader.settimeout(3)
                state.process.kill()
                async with asyncio.timeout(3):
                    while state.state != app_backends.FAILED:
                        await asyncio.sleep(.01)
                resume.set()
                assert await asyncio.to_thread(reader.recv, 4096) == b""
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


def test_ipv6_only_wildcard_with_foreign_ipv4_listener_never_establishes_readiness(monkeypatch):
    from pathlib import Path

    from server import app_backend_sockets as mod

    port = 43210
    addr_hex = f"{mod._LOOPBACK}:{port:04X}"
    wild4_hex = f"{'0' * 8}:{port:04X}"
    wild6_hex = f"{'0' * 32}:{port:04X}"
    local_hex = f"{mod._LOOPBACK}:{55555:04X}"
    tcp_table = f"  0: {addr_hex} 00000000:0000 0A 0000:0000 00:00 00000000 1000 0 111 1\n"
    tcp6_table = f"  0: {wild6_hex} {'0' * 32}:0000 0A 0000:0000 00:00 00000000 1000 0 222 1\n"
    tcp_with_conn = (
        tcp_table
        + f"  1: {addr_hex} {local_hex} 01 0000:0000 00:00 00000000 1000 0 111 1\n"
    )
    # Test both tcp-first and reversed listener order inside the same table.
    tcp_reversed = (
        f"  1: {addr_hex} {local_hex} 01 0000:0000 00:00 00000000 1000 0 111 1\n"
        + f"  0: {wild4_hex} 00000000:0000 0A 0000:0000 00:00 00000000 1000 0 111 1\n"
    )

    class _FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def getsockname(self):
            return ("127.0.0.1", 55555)

    def fake_owner(pgid: int, inode: str) -> Ownership:
        return Ownership.OWNED if inode == "222" else Ownership.CONFLICT

    monkeypatch.setattr(mod, "_owner", fake_owner)
    monkeypatch.setattr(socket, "create_connection", lambda *_args, **_kwargs: _FakeSock())
    for tcp_text in (tcp_with_conn, tcp_reversed):
        def fake_open(self, mode="r", _tcp=tcp_text):
            import io
            return io.StringIO(_tcp if self.name == "tcp" else tcp6_table)

        monkeypatch.setattr(Path, "open", fake_open)
        # Static IPv4 readiness rejects foreign IPv4 even though pgid owns [::].
        assert socket_ownership(999, port) is Ownership.CONFLICT
        # Active IPv4 probe rejects foreign IPv4 listener regardless of row order.
        assert probe_ipv4_ownership(999, port) is Ownership.CONFLICT


def test_multi_listener_ownership_is_order_independent(monkeypatch):
    from pathlib import Path

    from server import app_backend_sockets as mod

    port = 43211
    addr_hex = f"{mod._LOOPBACK}:{port:04X}"
    table_ab = (
        f"  0: {addr_hex} 00000000:0000 0A 0000:0000 00:00 00000000 1000 0 101 1\n"
        f"  1: {addr_hex} 00000000:0000 0A 0000:0000 00:00 00000000 1000 0 202 1\n"
    )
    table_ba = (
        f"  0: {addr_hex} 00000000:0000 0A 0000:0000 00:00 00000000 1000 0 202 1\n"
        f"  1: {addr_hex} 00000000:0000 0A 0000:0000 00:00 00000000 1000 0 101 1\n"
    )
    monkeypatch.setattr(mod, "_owner", lambda _pgid, inode: Ownership.OWNED if inode == "101" else Ownership.CONFLICT)
    for text in (table_ab, table_ba):
        def fake_open(self, mode="r", _text=text):
            import io
            return io.StringIO(_text if self.name == "tcp" else "")

        monkeypatch.setattr(Path, "open", fake_open)
        assert socket_ownership(999, port) is Ownership.UNKNOWN


def test_probe_ipv4_ownership_handles_real_listener_morphologies():
    import time

    def _wait_ready(pgid: int, port: int) -> Ownership:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            result = probe_ipv4_ownership(pgid, port)
            if result is Ownership.OWNED:
                return result
            time.sleep(0.02)
        return probe_ipv4_ownership(pgid, port) or Ownership.UNKNOWN

    # 1. Pure IPv4 listen-only (no accept loop).
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert _wait_ready(os.getpgrp(), s.getsockname()[1]) is Ownership.OWNED

    # 2. Pure IPv4 wildcard 0.0.0.0.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))
        s.listen()
        assert _wait_ready(os.getpgrp(), s.getsockname()[1]) is Ownership.OWNED

    # 3. IPv4 TCP_DEFER_ACCEPT.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_DEFER_ACCEPT, 30)
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert _wait_ready(os.getpgrp(), s.getsockname()[1]) is Ownership.OWNED

    # 4. Dual-stack IPv6 [::] (IPV6_V6ONLY=0).
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        s.bind(("::", 0))
        s.listen()
        assert _wait_ready(os.getpgrp(), s.getsockname()[1]) is Ownership.OWNED

    # 5. IPv6-only [::] (IPV6_V6ONLY=1) must NOT pass IPv4 readiness.
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind(("::", 0))
        s.listen()
        assert probe_ipv4_ownership(os.getpgrp(), s.getsockname()[1]) is None

    # 6. Immediate FIN server.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]

        def accept_and_close():
            conn, _ = srv.accept()
            conn.close()

        import threading
        t = threading.Thread(target=accept_and_close, daemon=True)
        t.start()
        try:
            assert _wait_ready(os.getpgrp(), port) is Ownership.OWNED
        finally:
            t.join(timeout=1)
