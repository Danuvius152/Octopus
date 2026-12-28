"""Backend admission counts original lifecycles, including startup/retirement."""

import asyncio
import shlex
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from server import app_backends
from server.app_backends import FAILED, RUNNING, BackendCapacityError, BackendSupervisor
from server.routers import applications as route
from server.service_health import ServiceUnavailable
from server.wiki import app_bridge
from tests.app_proxy import paused_observer, write_backend


def _app(root: Path, name: str, *, ready: bool = False, hold_stop: bool = False) -> Path:
    app = root / name
    app.mkdir()
    code = (
        "import os,time,signal\nfrom pathlib import Path\n"
        "Path('started').write_text(str(os.getpid()))\n"
        + (
            "def stop(*args):\n"
            " Path('stopping').touch()\n"
            " while not Path('retire').exists(): time.sleep(.01)\n"
            " raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM,stop)\n"
            if hold_stop else ""
        ) +
        "while not Path('ready').exists(): time.sleep(.01)\n"
        "import http.server\n"
        "http.server.HTTPServer(('127.0.0.1',int(os.environ['PORT'])),"
        "http.server.BaseHTTPRequestHandler).serve_forever()\n"
    )
    script = app / "start.sh"
    script.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-c", code]) + "\n")
    script.chmod(0o700)
    if ready:
        (app / "ready").touch()
    return app


async def _wait(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.mark.parametrize("original", ["absent", "running", "starting"])
async def test_delayed_rebuild_cannot_retire_a_replacement_backend(tmp_path, short_process_shutdown, original):
    app = _app(tmp_path, "rebuild", ready=original == "running")
    supervisor = BackendSupervisor()
    starting = replacement = None
    try:
        if original == "running":
            await supervisor.ensure_running("rebuild", str(app))
        elif original == "starting":
            starting = asyncio.create_task(supervisor.ensure_running("rebuild", str(app)))
            await _wait(lambda: (app / "started").exists())
        captured = await supervisor.pause_for_build("rebuild", str(app))
        supervisor.reopen_after_build("rebuild", str(app), token=captured, invalidate_install=True)
        if starting:
            await asyncio.gather(starting, return_exceptions=True)
        (app / "ready").unlink(missing_ok=True)
        (app / "started").unlink(missing_ok=True)
        replacement = asyncio.create_task(supervisor.ensure_running("rebuild", str(app)))
        await _wait(lambda: (app / "started").exists())
        state = supervisor.get("rebuild")
        process = state.process
        supervisor.reopen_after_build("rebuild", str(app), token=captured, invalidate_install=True)
        assert process.returncode is None and state.process is process and not replacement.done()
        (app / "ready").touch()
        assert (await asyncio.wait_for(replacement, 3)).state == RUNNING
    finally:
        await supervisor.shutdown()
        await asyncio.gather(*(task for task in (starting, replacement) if task is not None), return_exceptions=True)


async def test_build_pause_cancels_original_blocked_install_without_waiting_for_its_lock(
    tmp_path, short_process_shutdown,
):
    app = _app(tmp_path, "install-rebuild", ready=True)
    install = app / "install.sh"
    install.write_text("#!/bin/sh\ntouch installing\nwhile :; do sleep 1; done\n")
    install.chmod(0o700)
    supervisor = BackendSupervisor()
    starting = asyncio.create_task(supervisor.ensure_running("install-rebuild", str(app)))
    try:
        await _wait(lambda: (app / "installing").exists())
        process = supervisor.get("install-rebuild").process
        token = await asyncio.wait_for(supervisor.pause_for_build("install-rebuild", str(app)), 2)
        supervisor.reopen_after_build("install-rebuild", str(app), token=token, invalidate_install=True)
        assert starting.cancelled() and process.returncode is not None
        assert not supervisor.get("install-rebuild").installed and not supervisor.drain_blockers()
    finally:
        await supervisor.shutdown()
        await asyncio.gather(starting, return_exceptions=True)


async def test_rebuild_invalidates_installation_after_the_backend_stops(tmp_path, short_process_shutdown):
    app = _app(tmp_path, "stopped-before-rebuild", ready=True)
    supervisor = BackendSupervisor()
    try:
        state = await supervisor.ensure_running("stopped-before-rebuild", str(app))
        await supervisor.stop("stopped-before-rebuild")
        assert state.installed
        token = await supervisor.pause_for_build("stopped-before-rebuild", str(app))
        install = app / "install.sh"
        install.write_text("#!/bin/sh\ntouch rebuilt-install\n")
        install.chmod(0o700)

        supervisor.reopen_after_build("stopped-before-rebuild", str(app), token=token, invalidate_install=True)
        assert (await supervisor.ensure_running("stopped-before-rebuild", str(app))).state == RUNNING
        assert (app / "rebuilt-install").is_file()
    finally:
        await supervisor.shutdown()


async def test_build_pause_stops_a_reused_backend_before_install_invalidation(tmp_path, short_process_shutdown):
    app = _app(tmp_path, "same-startup")
    supervisor = BackendSupervisor()
    starting = asyncio.create_task(supervisor.ensure_running("same-startup", str(app)))
    try:
        await _wait(lambda: (app / "started").exists())
        (app / "ready").touch()
        state = await asyncio.wait_for(starting, 3)
        process = state.process
        # A quick ensure reuses the same resource rather than changing identity.
        assert await supervisor.ensure_running("same-startup", str(app)) is state
        token = await supervisor.pause_for_build("same-startup", str(app))
        assert process.returncode is not None and state.process is None and state.installed
        supervisor.reopen_after_build("same-startup", str(app), token=token, invalidate_install=True)
        assert process.returncode is not None and state.process is None and not state.installed
    finally:
        await supervisor.shutdown()
        await asyncio.gather(starting, return_exceptions=True)


@pytest.mark.parametrize("removed", [True, False])
@pytest.mark.parametrize("active_use", [True, False])
async def test_invalid_start_script_retires_original_process_readers_and_use(
    tmp_path, monkeypatch, short_process_shutdown, removed, active_use,
):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    app = _app(tmp_path, "invalidated", ready=True)
    other = _app(tmp_path, "other", ready=True)
    supervisor = BackendSupervisor()
    state = await supervisor.ensure_running("invalidated", str(app))
    process, port, readers = state.process, state.port, state._readers[:]
    use_started = asyncio.Event()

    async def consumer():
        use = await supervisor.acquire("invalidated", str(app))
        use.add_cleanup(use.abort)  # Wiki cleanup also waits for original process exit.
        use_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await use.finish()

    request = asyncio.create_task(consumer()) if active_use else None
    script = app / "start.sh"
    original = script.read_bytes()
    try:
        if request:
            await use_started.wait()
        if removed:
            script.unlink()
        else:
            script.chmod(0o600)
        result = await asyncio.wait_for(supervisor.ensure_running("invalidated", str(app)), 3)
        assert result.state == app_backends.ABSENT
        assert process.returncode is not None and all(reader.done() for reader in readers)
        assert not app_backends._port_accepts(port)
        assert state.process is None and not state._uses and not state.installed
        assert (await supervisor.ensure_running("other", str(other))).state == RUNNING
        await supervisor.stop("other")
        script.write_bytes(original)
        script.chmod(0o700)
        restarted = await supervisor.ensure_running("invalidated", str(app))
        assert restarted.state == RUNNING and restarted.process is not process and restarted.installed
    finally:
        await supervisor.shutdown()
        if request:
            await asyncio.gather(request, return_exceptions=True)


async def test_fifth_proxy_is_unavailable_while_four_real_backends_are_starting(
    tmp_path, monkeypatch, short_process_shutdown,
):
    supervisor = BackendSupervisor()
    apps = [_app(tmp_path, f"app-{i}") for i in range(5)]
    starts = [asyncio.create_task(supervisor.ensure_running(f"app-{i}", str(apps[i]))) for i in range(4)]
    body_reads = []

    async def authorized(*args):
        return {"id": "app-4", "app_dir": str(apps[4])}

    async def receive():
        body_reads.append(True)
        return {"type": "http.request", "body": b"effect", "more_body": False}

    request = Request({
        "type": "http", "method": "POST", "path": "/apps/app-4/api/save",
        "headers": [], "query_string": b"",
    }, receive)
    monkeypatch.setattr(route, "backend_supervisor", supervisor)
    monkeypatch.setattr(route, "_application_for_request", authorized)
    try:
        await _wait(lambda: all((app / "started").exists() for app in apps[:4]))
        with pytest.raises(HTTPException) as refused:
            await asyncio.wait_for(route.proxy_application_api(request, "app-4", "save"), .5)
        assert refused.value.status_code == 503
        assert not (apps[4] / "started").exists()
        assert not body_reads
        state = supervisor.get("app-4")
        assert state is not None and state.failed_at is None and state.error is None
    finally:
        await supervisor.shutdown()
        await asyncio.gather(*starts, return_exceptions=True)


@pytest.mark.parametrize("failure", ["process", "use"])
async def test_invalid_script_keeps_slot_until_original_retirement_is_confirmed(
    tmp_path, monkeypatch, short_process_shutdown, failure,
):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    monkeypatch.setattr(app_backends, "_TASK_DRAIN_SECONDS", .03)
    app, other = _app(tmp_path, "app", ready=True), _app(tmp_path, "other", ready=True)
    supervisor = BackendSupervisor()
    state = await supervisor.ensure_running("app", str(app))
    process = state.process
    real_wait = app_backends.wait_group_exit
    cleanup_entered, release = asyncio.Event(), asyncio.Event()

    async def unconfirmed(*args, **kwargs):
        raise TimeoutError("original group exit unknown")

    async def cleanup():
        cleanup_entered.set()
        await release.wait()

    use = None
    if failure == "process":
        monkeypatch.setattr(app_backends, "wait_group_exit", unconfirmed)
    else:
        use = await supervisor.acquire("app", str(app))
        use.detach()
        use.add_cleanup(cleanup)
    (app / "start.sh").chmod(0o600)
    try:
        async def authorized(*args):
            return {"id": "app", "app_dir": str(app)}

        monkeypatch.setattr(route, "backend_supervisor", supervisor)
        monkeypatch.setattr(route, "_application_for_request", authorized)
        request = Request({"type": "http", "method": "GET", "path": "/apps/app/api/info",
                           "headers": [], "query_string": b""})
        with pytest.raises(HTTPException) as unavailable:
            await route.proxy_application_api(request, "app", "info")
        assert unavailable.value.status_code == 503
        admission = unavailable.value.__cause__
        assert isinstance(admission, BackendCapacityError)
        reason = "process exit unconfirmed" if failure == "process" else "request cleanup unconfirmed"
        assert reason in str(admission.__cause__)
        assert state.process is process and state._retiring and id(state) in supervisor._slots
        with pytest.raises(BackendCapacityError):
            await supervisor.ensure_running("other", str(other))
        if use:
            assert cleanup_entered.is_set() and not use.retired
            release.set()
            await use.finish()
        monkeypatch.setattr(app_backends, "wait_group_exit", real_wait)
        await supervisor.stop("app")
        assert state.process is None and not state._uses and id(state) not in supervisor._slots
        with pytest.raises(HTTPException) as absent:
            await route.proxy_application_api(request, "app", "info")
        assert absent.value.status_code == 404
    finally:
        release.set()
        monkeypatch.setattr(app_backends, "wait_group_exit", real_wait)
        await supervisor.shutdown()


async def test_cancelled_invalid_script_observer_preserves_retirement_and_restored_script(
    tmp_path, monkeypatch, short_process_shutdown,
):
    monkeypatch.setattr(app_backends, "_TERM_TIMEOUT_SECONDS", 3)
    app = _app(tmp_path, "app", ready=True, hold_stop=True)
    supervisor = BackendSupervisor()
    state = await supervisor.ensure_running("app", str(app))
    process = state.process
    script = app / "start.sh"
    script.chmod(0o600)
    observer = asyncio.create_task(supervisor.ensure_running("app", str(app)))
    try:
        await _wait((app / "stopping").exists)
        retirement = state._retirement
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        assert retirement is state._retirement and not retirement.done() and state._retiring
        script.chmod(0o700)
        (app / "retire").touch()
        await asyncio.wait_for(asyncio.shield(retirement), 3)
        assert process.returncode is not None and not state.installed
        restarted = await supervisor.ensure_running("app", str(app))
        assert restarted.state == RUNNING and restarted.process is not process
    finally:
        (app / "retire").touch()
        await supervisor.shutdown()
        await asyncio.gather(observer, return_exceptions=True)


@pytest.mark.parametrize("failure", ["spawn", "exit", "timeout"])
async def test_failed_start_releases_its_slot(tmp_path, monkeypatch, short_process_shutdown, failure):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    monkeypatch.setattr(app_backends, "READY_TIMEOUT_S", .1)
    failed = _app(tmp_path, "failed")
    script = failed / "start.sh"
    if failure == "spawn":
        script.write_text("#!/nonexistent/interpreter\n")
    elif failure == "exit":
        script.write_text("#!/bin/sh\nexit 7\n")
    replacement = _app(tmp_path, "replacement", ready=True)
    supervisor = BackendSupervisor()
    try:
        state = await supervisor.ensure_running("failed", str(failed))
        assert state.state == FAILED and state.failed_at is not None
        # The replacement gets time for real port readiness.
        monkeypatch.setattr(app_backends, "READY_TIMEOUT_S", 3)
        started = await supervisor.ensure_running("replacement", str(replacement))
        assert started.state == RUNNING
        assert state.process is None
    finally:
        await supervisor.shutdown()


async def test_cancelled_late_spawn_keeps_slot_until_original_process_retires(
    tmp_path, monkeypatch, short_process_shutdown,
):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    first = _app(tmp_path, "first")
    second = _app(tmp_path, "second", ready=True)
    spawned, release = asyncio.Event(), asyncio.Event()
    real_spawn = app_backends._spawn_backend
    processes = []

    async def spawn(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        processes.append(process)
        if len(processes) == 1:
            spawned.set()
            await release.wait()
        return process

    monkeypatch.setattr(app_backends, "_spawn_backend", spawn)
    supervisor = BackendSupervisor()
    starting = asyncio.create_task(supervisor.ensure_running("first", str(first)))
    try:
        await asyncio.wait_for(spawned.wait(), 3)
        starting.cancel()
        await asyncio.sleep(0)
        starting.cancel()
        with pytest.raises(BackendCapacityError):
            await supervisor.ensure_running("second", str(second))
        assert not (second / "started").exists()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await starting
        assert processes[0].returncode is not None
        assert (await supervisor.ensure_running("second", str(second))).state == RUNNING
    finally:
        release.set()
        await supervisor.shutdown()
        await asyncio.gather(starting, return_exceptions=True)


@pytest.mark.parametrize("peer_exits_first", [False, True])
async def test_shutdown_joins_idle_proxy_close(tmp_path, monkeypatch, peer_exits_first):
    supervisor = BackendSupervisor()
    app = _app(tmp_path, "idle", ready=True)
    # Keep the peers independent of the supervised process so its exit
    # cannot produce the EOF that must come from the original client.
    peers, streams = [], []
    closing, release = asyncio.Event(), asyncio.Event()
    shutdown = None

    async def respond(reader, writer):
        peers.append((reader, writer))
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nx")
        await writer.drain()

    def pause_close(close):
        async def paused():
            closing.set()
            await release.wait()
            await close()
        return paused

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    async with server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
        try:
            use = await supervisor.acquire("idle", str(app))
            transport = use.proxy_transport()
            try:
                # Hold both bodies open until the second connection exists.
                responses = [await transport.handle_async_request(httpx.Request("GET", url)) for _ in range(2)]
                for response in responses:
                    assert await response.aread() == b"x"
                    streams.append(response.extensions["network_stream"])
                assert len(peers) == 2
                sockets = [stream.get_extra_info("socket") for stream in streams]
                assert all(sock.fileno() >= 0 for sock in sockets)
                if peer_exits_first:
                    peers[0][1].close()
                    await peers[0][1].wait_closed()
                for stream in streams:
                    monkeypatch.setattr(stream, "aclose", pause_close(stream.aclose))
            finally:
                await use.finish()

            monkeypatch.setattr(app_backends, "IDLE_TIMEOUT_S", 0)
            monkeypatch.setattr(app_backends, "REAP_INTERVAL_S", 0)
            supervisor.start_reaper()
            await asyncio.wait_for(closing.wait(), 3)
            reaper = supervisor._reaper
            shutdown = asyncio.create_task(supervisor.shutdown())
            await asyncio.wait_for(asyncio.gather(reaper, return_exceptions=True), 2)
            assert reaper.cancelled() and not shutdown.done()
            assert supervisor.drain_blockers()
            release.set()
            await asyncio.wait_for(shutdown, 3)
            assert supervisor.describe("idle", str(app))["state"] == app_backends.STOPPED
            assert all(sock.fileno() == -1 for sock in sockets)
            online = peers[1:] if peer_exits_first else peers
            for reader, _ in online:
                assert await asyncio.wait_for(reader.read(1), 1) == b""
        finally:
            release.set()
            # Server exit waits for all peers. Initiate every close before
            # awaiting fallible cleanup and preserve the original failure.
            server.close()
            for _, writer in peers:
                writer.close()
            results = await asyncio.gather(
                shutdown if shutdown is not None else supervisor.shutdown(),
                *(stream.aclose() for stream in streams),
                *(writer.wait_closed() for _, writer in peers),
                return_exceptions=True,
            )
            if sys.exception() is None:
                for result in results:
                    if isinstance(result, BaseException):
                        raise result


@pytest.mark.parametrize("failure", ["failed", "cancelled", "timed out"])
@pytest.mark.parametrize("trigger", ["evict", "crash"])
async def test_eviction_and_stop_share_original_proxy_close(tmp_path, monkeypatch, failure, trigger):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    first = _app(tmp_path, "first", ready=True)
    second = _app(tmp_path, "second", ready=True)
    supervisor = BackendSupervisor()
    release = asyncio.Event()
    signals, attempts = [], []
    killpg = app_backends.os.killpg

    def signal_group(pid, sig):
        if sig and pid == process.pid:
            signals.append(sig)
        return killpg(pid, sig)

    async def close():
        attempts.append(asyncio.current_task())
        await original_close()
        # A second close of the now empty pool would appear to succeed.
        if len(attempts) == 1:
            if failure == "failed":
                raise OSError("lost close receipt")
            if failure == "cancelled":
                raise asyncio.CancelledError
            await asyncio.wait_for(release.wait(), 2)

    try:
        use = await supervisor.acquire("first", str(first))
        process = use.target.process
        pool = use.proxy_transport()
        await use.finish()
        original_close = pool.aclose
        monkeypatch.setattr(pool, "aclose", close)
        monkeypatch.setattr(app_backends.os, "killpg", signal_group)
        monkeypatch.setattr(app_backends, "_TASK_DRAIN_SECONDS", .15)
        if trigger == "crash":
            process.kill()
            await process.wait()
        target = first if trigger == "crash" else second
        with pytest.raises(BackendCapacityError, match="retirement unconfirmed"):
            await asyncio.wait_for(supervisor.ensure_running(target.name, str(target)), 3)
        if trigger == "crash":
            with pytest.raises(BackendCapacityError):
                await supervisor.acquire("first", str(first))
        assert process.returncode is not None and signals
        original_signals = signals.copy()
        with pytest.raises(RuntimeError, match=f"proxy pool close {failure}"):
            await supervisor.stop("first")
        assert supervisor.get("first").process is process
        assert supervisor.describe("first", str(first))["state"] != app_backends.STOPPED
        assert any("proxy pool" in reason for reason in supervisor.drain_blockers())
        with pytest.raises(BackendCapacityError, match="retiring"):
            await supervisor.ensure_running("second", str(second))
        assert not (second / "started").exists()
        if failure == "timed out":
            release.set()
            await supervisor.stop("first")
            assert not supervisor.drain_blockers()
            assert (await supervisor.ensure_running("second", str(second))).state == RUNNING
        else:
            with pytest.raises(RuntimeError, match=f"shutdown incomplete: .*proxy pool close {failure}"):
                await supervisor.shutdown()
        assert len(attempts) == 1 and signals == original_signals
    finally:
        release.set()
        await asyncio.gather(supervisor.shutdown(), return_exceptions=True)


@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
async def test_failed_crash_output_proof_retains_slot_and_group_exit_for_stop(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    app = _app(tmp_path, "original", ready=True)
    other = _app(tmp_path, "other", ready=True)
    supervisor = BackendSupervisor()
    state = await supervisor.ensure_running("original", str(app))
    process = state.process
    signals = []
    killpg = app_backends.os.killpg

    def record_signal(pid, sig):
        if sig and pid == process.pid:
            signals.append(sig)
        return killpg(pid, sig)

    async def lost_receipt(proc):
        assert proc is process
        raise failure()

    monkeypatch.setattr(app_backends.os, "killpg", record_signal)
    try:
        with monkeypatch.context() as fault:
            fault.setattr(app_backends, "drain_process_pipes", lost_receipt)
            process.kill()
            await process.wait()
            for _ in range(2):
                with pytest.raises(BackendCapacityError):
                    await supervisor.acquire("original", str(app))
            with pytest.raises(BackendCapacityError):
                await supervisor.ensure_running("other", str(other))
            assert state.process is process and supervisor.drain_blockers()
            assert not (other / "started").exists()
        before_stop = signals.copy()
        await supervisor.stop("original")
        assert signals == before_stop
        assert not supervisor.drain_blockers() and state.process is None
        assert (await supervisor.ensure_running("other", str(other))).state == RUNNING
    finally:
        await supervisor.shutdown()


async def test_status_reports_leader_exit_before_inherited_output_pipe_drains(tmp_path, monkeypatch):
    monkeypatch.setattr(app_backends, "_TERM_TIMEOUT_SECONDS", 1)
    write_backend(tmp_path, """
import os, signal, socket, time
from pathlib import Path
Path('starts').open('a').write('start\\n')
listener = socket.socket()
listener.bind(('127.0.0.1', int(os.environ['PORT'])))
listener.listen()
while not Path('exit').exists(): time.sleep(.01)
if not os.fork():
    listener.close()
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path('inherited').touch()
    while not Path('release').exists(): time.sleep(.01)
    print('delayed output')
    os._exit(0)
while not Path('inherited').exists(): time.sleep(.01)
print('known final line')
os._exit(23)
""")
    supervisor = BackendSupervisor()

    def status():
        return supervisor.describe("app", str(tmp_path))

    try:
        state = await supervisor.ensure_running("app", str(tmp_path))
        assert status()["state"] == RUNNING
        reader, = state._readers
        (tmp_path / "exit").touch()
        await _wait(lambda: status()["state"] == FAILED)
        assert "exited 23" in status()["error"]
        assert any("known final line" in line for line in status()["log_tail"])
        assert not reader.done()
        (tmp_path / "release").touch()
        await _wait(lambda: not supervisor.drain_blockers())
        assert any("delayed output" in line for line in status()["log_tail"])
        assert status()["state"] == FAILED and status()["port"] is None
        assert (tmp_path / "starts").read_text() == "start\n"
    finally:
        (tmp_path / "release").touch()
        await supervisor.shutdown()


async def test_crash_backoff_counts_ready_uptime_and_starts_at_repeated_exit(tmp_path, monkeypatch):
    app = _app(tmp_path, "retry", ready=True)
    supervisor = BackendSupervisor()
    now = 0.0

    class Clock:
        @staticmethod
        def monotonic():
            return now

    monkeypatch.setattr(app_backends, "time", Clock)

    async def start():
        state = await supervisor.ensure_running("retry", str(app))
        assert state.state == RUNNING
        return state.process

    async def crash(process):
        process.kill()
        await _wait(lambda: supervisor.describe("retry", str(app))["state"] == FAILED)
        await _wait(lambda: not supervisor.drain_blockers())

    try:
        await crash(await start())
        now = 3600
        # The process notification precedes the stability boundary. Defer
        # adjudication until after it, then let request admission see it.
        with monkeypatch.context() as delay:
            delay.setattr(supervisor, "_watch_exit", paused_observer)
            retry = await start()
            now += 29.98
            retry.kill()
            await asyncio.wait_for(retry.wait(), 3)
            now = 3630.02
            assert (await supervisor.ensure_running("retry", str(app))).state == FAILED
        now += 29.5
        assert (await supervisor.ensure_running("retry", str(app))).state == FAILED
        assert (app / "started").read_text() == str(retry.pid)
        script = app / "start.sh"
        script.chmod(0o600)
        assert (await supervisor.ensure_running("retry", str(app))).state == app_backends.ABSENT
        script.chmod(0o700)
        assert (await supervisor.ensure_running("retry", str(app))).state == FAILED
        now += .5
        stable = await start()
        now += 30
        await crash(stable)
        await crash(await start())
        assert (await supervisor.ensure_running("retry", str(app))).state == FAILED
        token = await supervisor.pause_for_build("retry", str(app))
        supervisor.reopen_after_build("retry", str(app), token=token, invalidate_install=True)
        await crash(await start())
        assert await start() is not stable
        now += 30
        await supervisor.stop("retry")
        await crash(await start())
        assert await start() is not retry
    finally:
        await supervisor.shutdown()


@pytest.mark.parametrize("control", ["stop", "rebuild", "delete", "shutdown", "script", "capacity", None])
async def test_lazy_restart_keeps_crashed_instance_until_proxy_closes(tmp_path, monkeypatch, control):
    app = _app(tmp_path, "crash", ready=True)
    supervisor = BackendSupervisor()
    closing, release = asyncio.Event(), asyncio.Event()
    waiting = []

    async def close():
        closing.set()
        await asyncio.wait_for(release.wait(), 3)
        await original_close()

    try:
        use = await supervisor.acquire("crash", str(app))
        process, pool = use.target.process, use.proxy_transport()
        await use.finish()
        original_close = pool.aclose
        monkeypatch.setattr(pool, "aclose", close)
        process.kill()
        await asyncio.wait_for(process.wait(), 3)
        waiting = [asyncio.create_task(supervisor.acquire("crash", str(app))) for _ in range(3)]
        await asyncio.wait_for(closing.wait(), 3)
        assert supervisor.get("crash") is use.state
        waiting[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting[0]
        assert supervisor.drain_blockers()
        assert all(not task.done() for task in waiting[1:])
        assert not use.state.lock.locked() and not use.state._admission.locked()
        if control == "capacity":
            monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
            other = _app(tmp_path, "other", ready=True)
            async with use.state._admission:
                release.set()
                await _wait(lambda: use.state.process is None)
                competing = await supervisor.acquire("other", str(other))
            try:
                for task in waiting[1:]:
                    with pytest.raises(BackendCapacityError, match="capacity is unavailable"):
                        await task
                assert supervisor.get("crash") is use.state
                assert (app / "started").read_text() == str(process.pid)
            finally:
                await competing.finish()
            replacement = await supervisor.acquire("crash", str(app))
            try:
                assert replacement.target.process is not process
                assert (app / "started").read_text() == str(replacement.target.process.pid)
            finally:
                await replacement.finish()
            return
        if control == "script":
            (app / "start.sh").chmod(0o600)
            release.set()
            for task in waiting[1:]:
                with pytest.raises(app_backends.BackendAbsentError):
                    await task
            assert use.state.process is None and not supervisor.drain_blockers()
            assert (app / "started").read_text() == str(process.pid)
            return
        if control is None:
            release.set()
            first, second = await asyncio.wait_for(asyncio.gather(*waiting[1:]), 3)
            assert first.target.process is second.target.process is not process
            assert first.state.process is first.target.process and first.state.state == RUNNING
            await first.finish()
            await second.finish()
            return
        if control == "delete":
            supervisor.close_application("crash")
        if control == "rebuild":
            stop = supervisor.pause_for_build("crash", str(app))
        elif control == "shutdown":
            stop = supervisor.shutdown()
        else:
            stop = supervisor.stop("crash")
        stopping = asyncio.create_task(stop)
        await asyncio.sleep(0)
        release.set()
        token = await asyncio.wait_for(stopping, 3)
        for task in waiting[1:]:
            with pytest.raises(BackendCapacityError):
                await task
        assert use.state.process is None
        if control in ("shutdown", "delete"):
            return
        if control == "rebuild":
            supervisor.reopen_after_build("crash", str(app), token=token, invalidate_install=True)
            assert use.state.state == app_backends.STOPPED
        replacement = await supervisor.acquire("crash", str(app))
        try:
            assert replacement.target.process is not process
            assert replacement.proxy_transport() is not pool
        finally:
            await replacement.finish()
    finally:
        release.set()
        await asyncio.gather(*waiting, return_exceptions=True)
        await supervisor.shutdown()


@pytest.mark.parametrize("trigger", ["lru", "idle"])
async def test_reclaim_skips_exited_instance_sealed_for_deletion(tmp_path, monkeypatch, trigger):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 2)
    supervisor = BackendSupervisor()
    try:
        sealed = await supervisor.ensure_running("sealed", str(_app(tmp_path, "sealed", ready=True)))
        idle = await supervisor.ensure_running("idle", str(_app(tmp_path, "idle", ready=True)))
        original = sealed.process
        supervisor.close_application("sealed")
        original.kill()
        await asyncio.wait_for(original.wait(), 3)
        if trigger == "lru":
            other = await supervisor.ensure_running("other", str(_app(tmp_path, "other", ready=True)))
            assert other.state == RUNNING
        else:
            monkeypatch.setattr(app_backends, "IDLE_TIMEOUT_S", 0)
            assert await supervisor.reap_idle() == 1
        assert idle.process is None and idle.state == app_backends.STOPPED
        assert sealed.process is original and id(sealed) in supervisor._slots
        assert sealed.error is None
        await supervisor.stop("sealed")
        assert sealed.state == app_backends.STOPPED and sealed.process is None
    finally:
        await supervisor.shutdown()


@pytest.mark.parametrize("failure", ["local", "storage"])
async def test_idle_scan_continues_only_after_local_retirement_failure(tmp_path, monkeypatch, caplog, failure):
    monkeypatch.setattr(app_backends, "IDLE_TIMEOUT_S", 0)
    supervisor = BackendSupervisor()
    real_wait = app_backends.wait_group_exit

    async def check_exit(pid, **kwargs):
        if pid == original.pid:
            if failure == "storage":
                raise ServiceUnavailable("storage unavailable")
            raise TimeoutError("group exit unknown")
        await real_wait(pid, **kwargs)

    try:
        first = await supervisor.ensure_running("first", str(_app(tmp_path, "first", ready=True)))
        second = await supervisor.ensure_running("second", str(_app(tmp_path, "second", ready=True)))
        original = first.process
        monkeypatch.setattr(app_backends, "wait_group_exit", check_exit)
        if failure == "storage":
            monkeypatch.setattr(app_backends, "REAP_INTERVAL_S", 0)
            supervisor.start_reaper()
            with pytest.raises(ServiceUnavailable, match="storage unavailable"):
                await asyncio.wait_for(supervisor._reaper, 3)
            assert second.state == RUNNING
        else:
            assert await supervisor.reap_idle() == 1
            assert any("first" in record.message and "idle" in record.message for record in caplog.records)
            assert second.state == app_backends.STOPPED and second.process is None
        assert first.process is original and supervisor.drain_blockers()
    finally:
        monkeypatch.setattr(app_backends, "wait_group_exit", real_wait)
        await supervisor.shutdown()


async def test_failed_retirement_does_not_release_capacity(tmp_path, monkeypatch, short_process_shutdown):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    first = _app(tmp_path, "first", ready=True)
    second = _app(tmp_path, "second", ready=True)
    supervisor = BackendSupervisor()
    real_wait = app_backends.wait_group_exit

    async def unconfirmed(*args, **kwargs):
        raise TimeoutError("group exit unknown")

    try:
        await supervisor.ensure_running("first", str(first))
        monkeypatch.setattr(app_backends, "wait_group_exit", unconfirmed)
        with pytest.raises(RuntimeError, match="exit unconfirmed"):
            await supervisor.stop("first")
        with pytest.raises(BackendCapacityError, match="retiring"):
            await supervisor.ensure_running("second", str(second))
        assert not (second / "started").exists()
        monkeypatch.setattr(app_backends, "wait_group_exit", real_wait)
        await supervisor.stop("first")
        assert (await supervisor.ensure_running("second", str(second))).state == RUNNING
    finally:
        monkeypatch.setattr(app_backends, "wait_group_exit", real_wait)
        await supervisor.shutdown()


async def test_concurrent_lru_admission_never_overlaps_retiring_process_groups(
    tmp_path, monkeypatch, short_process_shutdown,
):
    from server.process_groups import group_has_live_members_after_kill

    monkeypatch.setattr(app_backends, "MAX_RUNNING", 2)
    apps = {name: _app(tmp_path, name, ready=True) for name in ("a", "b", "c", "d")}
    real_spawn = app_backends._spawn_backend
    processes, observed_live = [], []

    async def spawn(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        processes.append(process)
        observed_live.append(sum(group_has_live_members_after_kill(proc.pid) for proc in processes))
        return process

    monkeypatch.setattr(app_backends, "_spawn_backend", spawn)
    supervisor = BackendSupervisor()
    try:
        a = await supervisor.ensure_running("a", str(apps["a"]))
        b = await supervisor.ensure_running("b", str(apps["b"]))
        await supervisor.ensure_running("a", str(apps["a"]))
        c = await supervisor.ensure_running("c", str(apps["c"]))
        assert c.state == RUNNING and a.state == RUNNING
        assert b.process is None, "The least recently used original lifecycle must retire first"
        await supervisor.stop("c")
        await supervisor.ensure_running("b", str(apps["b"]))
        results = await asyncio.wait_for(asyncio.gather(
            supervisor.ensure_running("c", str(apps["c"])),
            supervisor.ensure_running("d", str(apps["d"])),
        ), 5)
        assert all(result.state == RUNNING for result in results)
        assert max(observed_live) == 2
    finally:
        await supervisor.shutdown()
    assert all(not group_has_live_members_after_kill(proc.pid) for proc in processes)


async def test_same_application_shares_one_start(tmp_path, monkeypatch, short_process_shutdown):
    app = _app(tmp_path, "shared")
    supervisor = BackendSupervisor()
    real_spawn = app_backends._spawn_backend
    processes = []

    async def spawn(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(app_backends, "_spawn_backend", spawn)
    starts = [asyncio.create_task(supervisor.ensure_running("shared", str(app))) for _ in range(5)]
    try:
        await _wait((app / "started").exists)
        (app / "ready").touch()
        results = await asyncio.wait_for(asyncio.gather(*starts), 3)
        assert len(processes) == 1
        assert all(result.state == RUNNING and result.pid == processes[0].pid for result in results)
    finally:
        await supervisor.shutdown()
        await asyncio.gather(*starts, return_exceptions=True)


@pytest.mark.parametrize("cancel_during_proxy_close", [False, True])
async def test_same_application_shares_admission_while_lru_victim_retires(
    tmp_path, monkeypatch, short_process_shutdown, cancel_during_proxy_close,
):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 2)
    monkeypatch.setattr(app_backends, "_TERM_TIMEOUT_SECONDS", 3)
    a_dir = _app(tmp_path, "a", ready=True, hold_stop=not cancel_during_proxy_close)
    b_dir = _app(tmp_path, "b", ready=True)
    c_dir = _app(tmp_path, "c", ready=True)
    supervisor = BackendSupervisor()
    starts = []
    second_entered = asyncio.Event()
    closing, release = asyncio.Event(), asyncio.Event()

    async def hold_close():
        closing.set()
        await asyncio.wait_for(release.wait(), 3)
        await close()

    async def open_again():
        second_entered.set()
        return await supervisor.ensure_running("c", str(c_dir))

    try:
        use = await supervisor.acquire("a", str(a_dir))
        pool = use.proxy_transport()
        await use.finish()
        if cancel_during_proxy_close:
            close = pool.aclose
            monkeypatch.setattr(pool, "aclose", hold_close)
        b = await supervisor.ensure_running("b", str(b_dir))
        original_b = b.process
        starts.append(asyncio.create_task(supervisor.ensure_running("c", str(c_dir))))
        if cancel_during_proxy_close:
            await asyncio.wait_for(closing.wait(), 3)
        else:
            await _wait((a_dir / "stopping").exists)
        starts.append(asyncio.create_task(open_again()))
        await second_entered.wait()
        if cancel_during_proxy_close:
            starts[0].cancel()
            # Deliver cancellation while A still holds the slot.
            asyncio.get_running_loop().call_soon(release.set)
            with pytest.raises(asyncio.CancelledError):
                await starts[0]
            second = await asyncio.wait_for(starts[1], 5)
        else:
            (a_dir / "retire").touch()
            first, second = await asyncio.wait_for(asyncio.gather(*starts), 5)
            assert first is second
        assert second.state == RUNNING
        assert b.state == RUNNING and b.process is original_b
        assert original_b is not None and original_b.returncode is None
    finally:
        release.set()
        (a_dir / "retire").touch()
        await supervisor.shutdown()
        await asyncio.gather(*starts, return_exceptions=True)


async def test_installation_does_not_take_a_running_backend_slot(tmp_path, monkeypatch, short_process_shutdown):
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    installing = _app(tmp_path, "installing")
    install = installing / "install.sh"
    install.write_text("#!/bin/sh\necho installing > installing\nexec sleep 60\n")
    install.chmod(0o700)
    ready = _app(tmp_path, "ready", ready=True)
    supervisor = BackendSupervisor()
    starting = asyncio.create_task(supervisor.ensure_running("installing", str(installing)))
    try:
        await _wait((installing / "installing").exists)
        assert (await supervisor.ensure_running("ready", str(ready))).state == RUNNING
        assert not (installing / "started").exists()
    finally:
        await supervisor.shutdown()
        await asyncio.gather(starting, return_exceptions=True)


async def test_mutation_readmission_capacity_refusal_never_forwards_the_body(tmp_path, monkeypatch):
    attempts, forwarded, finished = [], [], []
    real_client = httpx.AsyncClient
    supervisor = BackendSupervisor()
    directory = _app(tmp_path, "app", ready=True)
    ensure = supervisor.ensure_running
    require = supervisor.require_running
    refuse = False

    async def authorized(*args):
        return {"id": "app", "app_dir": str(directory)}

    async def running(*args):
        attempts.append(True)
        return await ensure(*args)

    class Mutation:
        async def finish(self):
            finished.append(True)

        async def abort(self, app_id):
            pytest.fail("A refused request must not abort an application writer")

    async def begin(*args):
        nonlocal refuse
        refuse = True
        return Mutation()

    def upstream(request):
        forwarded.append(request)
        return httpx.Response(200)

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(upstream), **kwargs)

    async def receive():
        return {"type": "http.request", "body": b"effect", "more_body": False}

    request = Request({
        "type": "http", "method": "POST", "path": "/apps/app/api/save",
        "headers": [], "query_string": b"",
    }, receive)
    monkeypatch.setattr(route, "_application_for_request", authorized)
    monkeypatch.setattr(route, "backend_supervisor", supervisor)
    monkeypatch.setattr(supervisor, "ensure_running", running)
    def refuse_readmission(*args, **kwargs):
        if refuse:
            raise BackendCapacityError("Application backend capacity is unavailable")
        return require(*args, **kwargs)
    monkeypatch.setattr(supervisor, "require_running", refuse_readmission)
    monkeypatch.setattr(app_bridge, "begin", begin)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    try:
        with pytest.raises(HTTPException) as refused:
            await route.proxy_application_api(request, "app", "save")
        assert refused.value.status_code == 503
        assert len(attempts) == 1 and finished == [True] and forwarded == []
    finally:
        await supervisor.shutdown()
