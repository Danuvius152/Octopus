"""Wiki HTTP 202 retains original process and journal responsibility."""

import asyncio
import fcntl
import gc
import json
import os
import signal
import threading
import weakref
from pathlib import Path

import anyio
import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from server import app_backends
from server.app_backends import BackendCapacityError, BackendSupervisor
from server.routers import applications as route
from server.wiki import app_bridge
from server.wiki.store import WikiError
from tests.app_proxy import application, paused_observer, write_backend
from tests.test_wiki_history import sapphire as sapphire


@pytest.fixture
def bridge_backend(sapphire, monkeypatch):
    row, history = sapphire
    directory = Path(row["app_dir"])
    write_backend(directory, """
import http.server, json, os, threading, time
from pathlib import Path
class Handler(http.server.BaseHTTPRequestHandler):
 def reply(self, code, payload):
  data = b'not a receipt' if Path('invalid-receipt').exists() and code == 202 else json.dumps(payload).encode()
  self.send_response(code)
  self.send_header('Content-Length', str(len(data)))
  self.end_headers()
  if Path('hold-receipt').exists() and code == 202:
   self.wfile.write(data[:1])
   self.wfile.flush()
   Path('receipt-started').touch()
   while not Path('release-receipt').exists(): time.sleep(.01)
   data = data[1:]
  self.wfile.write(data)
 def do_POST(self):
  self.rfile.read(int(self.headers.get('Content-Length', 0)))
  Path('mutations').open('a').write('once\\n')
  def work():
   while not Path('complete').exists(): time.sleep(.01)
   Path(os.environ['APP_DATA_DIR'], 'vaults/obv/repo/note.md').write_text('committed effect')
   if Path('crash').exists(): os._exit(23)
   Path('done').touch()
  threading.Thread(target=work, daemon=True).start()
  self.reply(202, {'id':'original-job'})
 def do_GET(self):
  if self.path == '/api/bytes':
   self.reply(200, 'original bytes')
   return
  Path('polls').open('a').write('poll\\n')
  self.reply(200, {'id':'original-job', 'status':'done' if Path('done').exists() else 'running'})
 def log_message(self, *args): pass
http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), Handler).serve_forever()
""")
    supervisor = BackendSupervisor()

    async def authorized(*args):
        return row

    monkeypatch.setattr(route, "backend_supervisor", supervisor)
    monkeypatch.setattr(route, "_application_for_request", authorized)
    monkeypatch.setattr(app_backends, "MAX_RUNNING", 1)
    return supervisor, row, history


@pytest.fixture
async def bridge(bridge_backend):
    supervisor, row, history = bridge_backend
    try:
        yield supervisor, row, history
    finally:
        await supervisor.shutdown()
        await app_bridge.shutdown()
        app_bridge.reopen()


async def dispatch(row):
    body = json.dumps({"action": "sync"}).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request({
        "type": "http", "method": "POST", "path": f"/apps/{row['id']}/api/git",
        "headers": [(b"content-length", str(len(body)).encode())], "query_string": b"vault=obv",
    }, receive)
    return await route.proxy_application_api(request, row["id"], "git")


async def wait_until(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(.01)


async def test_202_handoff_protects_capacity_and_drain_until_effect_and_journal_finish(bridge, tmp_path):
    supervisor, row, history = bridge
    directory = Path(row["app_dir"])
    response = await dispatch(row)
    assert response.status_code == 202
    await wait_until(lambda: (directory / "polls").exists())
    assert supervisor.drain_blockers() and app_bridge.drain_blockers()
    with pytest.raises(BackendCapacityError):
        await supervisor.ensure_running("other", str(application(tmp_path, "other")))
    assert history.store.path("note.md").read_bytes() == b"original"
    (directory / "complete").touch()
    await wait_until(lambda: not supervisor.drain_blockers() and not app_bridge.drain_blockers())
    assert history.store.read("note.md")["content"] == "committed effect"
    assert len(history.history("note.md")["items"]) == 1
    assert (directory / "mutations").read_text() == "once\n"
    assert not (history.state / "external-change.json").exists()


@pytest.mark.parametrize(("first", "streaming"), [
    ("observer", False), ("wiki", True), ("proxy", False), ("stop", True),
])
async def test_crashed_writer_reconciles_while_captured_response_remains_readable(
    bridge, monkeypatch, tmp_path, first, streaming,
):
    supervisor, row, history = bridge
    directory = Path(row["app_dir"])
    app_id = row["id"]
    (directory / "crash").touch()
    if first in {"wiki", "proxy"}:
        monkeypatch.setattr(supervisor, "_watch_exit", paused_observer)
    poll, resume_poll = asyncio.Event(), asyncio.Event()
    sending, resume_send = asyncio.Event(), asyncio.Event()
    proving, confirm = asyncio.Event(), asyncio.Event()
    send_upstream = httpx.AsyncClient.send
    group_exit = app_backends.wait_group_exit
    events = []

    async def hold_poll(client, request, **kwargs):
        result = await send_upstream(client, request, **kwargs)
        if request.url.path.startswith("/api/jobs/"):
            poll.set()
            await resume_poll.wait()
        return result

    async def hold_proof(pid, **kwargs):
        await group_exit(pid, **kwargs)
        events.append(("group", pid))
        proving.set()
        await confirm.wait()

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    messages = []

    async def send(message):
        if message.get("body"):
            sending.set()
            await resume_send.wait()
        messages.append(message)

    async def unavailable():
        with pytest.raises(HTTPException) as refused:
            await route.proxy_application_api(request, app_id, "bytes")
        assert refused.value.status_code == 503

    monkeypatch.setattr(httpx.AsyncClient, "send", hold_poll)
    monkeypatch.setattr(app_backends, "wait_group_exit", hold_proof)
    request = Request({
        "type": "http", "method": "GET", "path": f"/apps/{app_id}/api/bytes",
        "headers": [], "query_string": b"", "asgi": {"spec_version": "2.4"},
    }, receive)
    serving = stopping = None
    try:
        assert (await dispatch(row)).status_code == 202
        await asyncio.wait_for(poll.wait(), 4)
        response = await route.proxy_application_api(request, app_id, "bytes")
        state = supervisor.get(app_id)
        process, pool = state.process, state._proxy_transport
        close = pool.aclose

        async def close_pool():
            await close()
            events.append(("closed", process.pid))

        monkeypatch.setattr(pool, "aclose", close_pool)
        if streaming:
            serving = asyncio.create_task(response(request.scope, request.receive, send))
            await asyncio.wait_for(sending.wait(), 4)
        (directory / "complete").touch()
        await wait_until(lambda: process.returncode == 23)
        if first == "wiki":
            resume_poll.set()
        if first == "proxy":
            await unavailable()
        await asyncio.wait_for(proving.wait(), 4)
        assert state.state == app_backends.FAILED
        resume_poll.set()
        journal = history.state / "external-change.json"
        assert journal.exists()
        with (history.state / "vault.lock").open("a+b") as probe:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        await asyncio.wait_for(unavailable(), 1)
        if first == "stop":
            stopping = asyncio.create_task(supervisor.stop(app_id))
            await asyncio.sleep(0)
        confirm.set()
        await wait_until(lambda: not app_bridge.drain_blockers())
        assert history.store.read("note.md")["content"] == "committed effect"
        assert len(history.history("note.md")["items"]) == 1
        assert not journal.exists()
        with (history.state / "vault.lock").open("a+b") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (directory / "mutations").read_text() == "once\n"
        assert (directory / "polls").read_text() == "poll\n"
        if stopping:
            await asyncio.wait_for(stopping, 4)
            assert serving.cancelled()
        else:
            await unavailable()
            assert state.process is process and state._proxy_transport is pool
            assert events == [("group", process.pid)]
            with pytest.raises(BackendCapacityError):
                await supervisor.ensure_running("other", str(application(tmp_path, "other")))
            resume_send.set()
            await (serving or response(request.scope, request.receive, send))
            assert b"".join(message.get("body", b"") for message in messages) == b'"original bytes"'
        await wait_until(lambda: not supervisor.drain_blockers())
        assert state.process is None and id(state) not in supervisor._slots
        assert events == [("group", process.pid), ("closed", process.pid)]
        assert sum("exited 23" in line for line in state.log) == 1
    finally:
        resume_send.set()
        resume_poll.set()
        confirm.set()
        await asyncio.gather(*(task for task in (serving, stopping) if task), return_exceptions=True)


@pytest.mark.parametrize("phase", ["before-headers", "observer", "stop", "late-receipt"])
async def test_interrupted_wiki_write_returns_503_even_when_crash_proof_fails(
    bridge_backend, monkeypatch, tmp_path, phase,
):
    supervisor, row, history = bridge_backend
    directory = Path(row["app_dir"])
    journal = history.state / "external-change.json"
    connect = anyio.connect_tcp
    connected = []
    writes = []
    sent_headers = phase != "before-headers"
    exited = asyncio.Event()
    failed, resume = asyncio.Event(), asyncio.Event()
    forward = app_bridge.forward

    async def hold_receipt(*args):
        try:
            return await forward(*args)
        except RuntimeError:
            # The route still owns the first HTTP result even when active
            # control has already completed the remaining cleanup.
            failed.set()
            await asyncio.wait_for(resume.wait(), 4)
            raise

    settled = []
    finish = app_bridge.WikiHistory.finish_external

    def settle(writer, entry):
        settled.append(entry["id"])
        return finish(writer, entry)

    monkeypatch.setattr(app_bridge.WikiHistory, "finish_external", settle)

    async def exit_after_connect(**kwargs):
        stream = await connect(**kwargs)
        process = supervisor.get(row["id"]).process
        connected.append(process)
        send = stream.send

        async def write(item):
            await send(item)
            writes.append(item)
            process.kill()
            if phase == "stop":
                await process.wait()
                exited.set()
            # Stop or the observer interrupts before the body can be sent.
            await asyncio.wait_for(asyncio.Event().wait(), 3)

        stream.send = write
        if not sent_headers:
            process.kill()
            await process.wait()
        return stream

    async def fail_proof(*args, **kwargs):
        raise TimeoutError("unconfirmed original group")

    try:
        with monkeypatch.context() as fault:
            if phase == "late-receipt":
                fault.setattr(app_bridge, "forward", hold_receipt)
            if phase in {"before-headers", "stop"}:
                fault.setattr(supervisor, "_watch_exit", paused_observer)
            fault.setattr(anyio, "connect_tcp", exit_after_connect)
            fault.setattr(app_backends, "wait_group_exit", fail_proof)
            pending = asyncio.create_task(dispatch(row))
            if phase == "stop":
                await asyncio.wait_for(exited.wait(), 3)
                with pytest.raises(RuntimeError, match="process exit unconfirmed"):
                    await supervisor.stop(row["id"])
                assert supervisor.get(row["id"]).state == app_backends.RUNNING
            if phase == "late-receipt":
                await asyncio.wait_for(failed.wait(), 3)
            else:
                with pytest.raises(HTTPException) as refused:
                    await pending
                assert refused.value.status_code == 503
            with pytest.raises(HTTPException) as later:
                await dispatch(row)
            assert later.value.status_code == 503
            state = supervisor.get(row["id"])
            if sent_headers:
                assert len(writes) == 1 and writes[0].startswith(b"POST ")
                assert state._uses and journal.exists() and app_bridge.drain_blockers()
                assert not settled
                intent = json.loads(journal.read_bytes())["id"]
                use, = state._uses
                with (history.state / "vault.lock").open("a+b") as probe:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                await wait_until(lambda: state._retirement is not None and state._retirement.done())
                assert not writes and not state._uses
                assert not journal.exists() and not app_bridge.drain_blockers()
            assert connected == [state.process] and state.process.returncode is not None
            assert not (directory / "mutations").exists()
            assert supervisor.drain_blockers() and id(state) in supervisor._slots
            assert history.store.path("note.md").read_text() == "original"
            with pytest.raises(BackendCapacityError):
                await supervisor.ensure_running("other", str(application(tmp_path, "other")))
        await supervisor.stop(row["id"])
        if phase == "late-receipt":
            resume.set()
            with pytest.raises(HTTPException) as refused:
                await pending
            assert refused.value.status_code == 503
        if sent_headers:
            assert use.retired and settled == [intent]
        assert len(settled) == 1 and not journal.exists()
        assert not app_bridge.drain_blockers() and not supervisor.drain_blockers()
        assert state.process is None and id(state) not in supervisor._slots
        with (history.state / "vault.lock").open("a+b") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        resume.set()
        await supervisor.shutdown()
    assert len(settled) == 1


async def test_stop_timeout_retains_crashed_writer_until_original_journal_finishes(bridge, monkeypatch, tmp_path):
    supervisor, row, history = bridge
    directory = Path(row["app_dir"])
    journal = history.state / "external-change.json"
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    finish = app_bridge.WikiHistory.finish_external
    settled = []

    def hold_journal(writer, entry):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        result = finish(writer, entry)
        settled.append(entry["id"])
        return result

    monkeypatch.setattr(app_bridge.WikiHistory, "finish_external", hold_journal)
    (directory / "crash").touch()
    assert (await dispatch(row)).status_code == 202
    state = supervisor.get(row["id"])
    original = state.process
    use, = state._uses
    await wait_until(lambda: (directory / "polls").exists())
    try:
        (directory / "complete").touch()
        await asyncio.wait_for(entered.wait(), 4)
        intent = json.loads(journal.read_bytes())["id"]
        assert original.returncode == 23 and state.state == app_backends.FAILED
        with monkeypatch.context() as short:
            short.setattr(app_backends, "_TASK_DRAIN_SECONDS", .05)
            with pytest.raises(RuntimeError, match="request cleanup unconfirmed"):
                await supervisor.stop(row["id"])
        assert not use.retired and state.process is original
        assert supervisor.drain_blockers() and app_bridge.drain_blockers() and journal.is_file()
        with (history.state / "vault.lock").open("a+b") as probe:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(HTTPException) as refused:
            await dispatch(row)
        assert refused.value.status_code == 503
        with pytest.raises(BackendCapacityError):
            await supervisor.ensure_running("other", str(application(tmp_path, "other")))
    finally:
        release.set()
    await supervisor.stop(row["id"])
    await wait_until(lambda: not app_bridge.drain_blockers())
    assert use.retired and not supervisor.drain_blockers() and state.process is None
    assert settled == [intent] and not journal.exists()
    assert history.store.read("note.md")["content"] == "committed effect"
    assert len(history.history("note.md")["items"]) == 1
    assert (directory / "mutations").read_text() == "once\n"


@pytest.mark.parametrize("failure", ["proof", "cancelled-proof", "proof-and-close", "journal", "settlement"])
async def test_unconfirmed_crash_keeps_original_wiki_writer_and_capacity(bridge_backend, monkeypatch, tmp_path, failure):
    supervisor, row, history = bridge_backend
    directory = Path(row["app_dir"])
    journal = history.state / "external-change.json"
    (directory / "crash").touch()
    monkeypatch.setattr(app_bridge, "_pending", {})
    proof_failed = failure in {"proof", "cancelled-proof", "proof-and-close"}
    recoverable = proof_failed and failure != "proof-and-close"
    closes = []
    close = httpx.AsyncClient.aclose

    async def fail_close(client):
        closes.append(client)
        await close(client)
        raise OSError("client close unconfirmed")

    attempts = []
    finish = app_bridge.WikiHistory.finish_external

    def settle(writer, entry):
        attempts.append(entry["id"])
        if failure == "settlement":
            raise OSError("journal settlement failed")
        return finish(writer, entry)

    monkeypatch.setattr(app_bridge.WikiHistory, "finish_external", settle)

    async def fail_proof(*args, **kwargs):
        if failure == "cancelled-proof":
            raise asyncio.CancelledError
        raise TimeoutError("process group unconfirmed")

    try:
        assert (await dispatch(row)).status_code == 202
        await wait_until(lambda: (directory / "polls").exists())
        follower, = app_bridge._pending
        state = supervisor.get(row["id"])
        original = state.process
        use, = state._uses
        intent = json.loads(journal.read_bytes())["id"]
        with monkeypatch.context() as fault:
            if proof_failed:
                fault.setattr(app_backends, "wait_group_exit", fail_proof)
                if failure == "proof-and-close":
                    fault.setattr(httpx.AsyncClient, "aclose", fail_close)
            elif failure == "journal":
                changed = json.loads(journal.read_bytes())
                changed["id"] = "a-different-intent"
                journal.write_text(json.dumps(changed))
            (directory / "complete").touch()
            await wait_until(follower.done)
            expected = {"journal": WikiError, "settlement": OSError}.get(failure, RuntimeError)
            assert isinstance(follower.exception(), expected)
            assert state.process is original and original.returncode == 23
            assert supervisor.drain_blockers() and app_bridge.drain_blockers()
            assert journal.exists()
            if proof_failed:
                assert not attempts
                with (history.state / "vault.lock").open("a+b") as probe:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(HTTPException) as refused:
                await dispatch(row)
            assert refused.value.status_code == 503
            with pytest.raises(BackendCapacityError):
                await supervisor.ensure_running("other", str(application(tmp_path, "other")))
            assert (directory / "mutations").read_text() == "once\n"
        if recoverable:
            await supervisor.stop(row["id"])
            assert use.retired and state.process is None and id(state) not in supervisor._slots
            assert not app_bridge.drain_blockers() and not supervisor.drain_blockers()
            assert follower not in app_bridge._pending
            assert attempts == [intent] and not journal.exists()
            assert history.store.read("note.md")["content"] == "committed effect"
            assert len(history.history("note.md")["items"]) == 1
        else:
            with pytest.raises(RuntimeError, match="request cleanup unconfirmed"):
                await supervisor.stop(row["id"])
            assert not use.retired and follower in app_bridge._pending
            assert journal.exists() == (failure != "proof-and-close")
    finally:
        if recoverable:
            await supervisor.shutdown()
        else:
            with pytest.raises(RuntimeError, match="request cleanup unconfirmed"):
                await supervisor.shutdown()
            assert state.process is original and id(state) in supervisor._slots
            assert state._process_retirement.result() is None
    assert attempts == ([] if failure == "journal" else [intent])
    assert len(closes) == (1 if failure == "proof-and-close" else 0)
    assert (directory / "mutations").read_text() == "once\n"


@pytest.mark.parametrize("trigger", ["stop", "cancel", "lost-target", "script-deleted", "script-unexecutable"])
async def test_follower_exit_keeps_original_target_and_never_replays_mutation(bridge, trigger):
    supervisor, row, history = bridge
    directory = Path(row["app_dir"])
    assert (await dispatch(row)).status_code == 202
    await wait_until(lambda: (directory / "polls").exists())
    follower = next(task for task in app_bridge._pending if task.get_name() == "wiki-app-original-job")
    state = supervisor.get(row["id"])
    original, port = state.process, state.port
    replacement = None
    received = []

    async def stranger(reader, writer):
        received.append(await reader.read(4096))
        writer.close()
        await writer.wait_closed()

    try:
        if trigger == "stop":
            await asyncio.wait_for(supervisor.stop(row["id"]), 4)
        elif trigger.startswith("script-"):
            script = directory / "start.sh"
            if trigger == "script-deleted":
                script.unlink()
            else:
                script.chmod(0o600)
            result = await asyncio.wait_for(supervisor.ensure_running(row["id"], str(directory)), 4)
            assert result.state == app_backends.ABSENT and not result._uses
            assert not app_backends._port_accepts(port)
            assert not app_bridge.drain_blockers()
        elif trigger == "cancel":
            follower.cancel()
        else:
            os.killpg(original.pid, signal.SIGKILL)
            await original.wait()
            replacement = await asyncio.start_server(stranger, "127.0.0.1", port)
        await wait_until(lambda: not supervisor.drain_blockers())
        assert follower.done()
        assert original.returncode is not None
        assert received == []
        assert (directory / "mutations").read_text() == "once\n"
        assert history.store.path("note.md").read_bytes() == b"original"
        assert not (history.state / "external-change.json").exists()
    finally:
        if replacement is not None:
            replacement.close()
            await replacement.wait_closed()


@pytest.mark.parametrize("trigger", ["disconnect", "stop"])
async def test_partial_mutation_receipt_keeps_original_cleanup_without_stop_wait_cycle(bridge, monkeypatch, trigger):
    supervisor, row, history = bridge
    directory = Path(row["app_dir"])
    (directory / "hold-receipt").touch()
    stopping, confirm_exit = asyncio.Event(), asyncio.Event()
    stop_process = supervisor._stop_process

    async def hold_before_process_exit(state):
        stopping.set()
        await confirm_exit.wait()
        await stop_process(state)

    monkeypatch.setattr(supervisor, "_stop_process", hold_before_process_exit)
    pending = asyncio.create_task(dispatch(row))
    stop = None
    journal = history.state / "external-change.json"
    try:
        await wait_until(lambda: (directory / "receipt-started").exists())
        original = supervisor.get(row["id"]).process
        if trigger == "disconnect":
            pending.cancel()
        else:
            stop = asyncio.create_task(supervisor.stop(row["id"]))
        await asyncio.wait_for(stopping.wait(), 4)
        assert original.returncode is None
        assert not pending.done()
        assert journal.exists()
        assert supervisor.drain_blockers() and app_bridge.drain_blockers()
        assert app_bridge.registry.drain_blockers() == ("Wiki Store still owns operations or observer cleanup",)
        with (history.state / "vault.lock").open("a+b") as probe:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        confirm_exit.set()
        if stop is not None:
            await asyncio.wait_for(stop, 4)
    result = (await asyncio.gather(pending, return_exceptions=True))[0]
    assert isinstance(result, BaseException)
    await wait_until(lambda: not supervisor.drain_blockers() and not app_bridge.drain_blockers())
    assert original.returncode is not None
    assert not app_bridge.registry.drain_blockers()
    assert (directory / "mutations").read_text() == "once\n"
    assert history.store.read("note.md")["content"] == "original"
    assert not journal.exists()


@pytest.mark.parametrize("failure", ["effect", "client-close"])
async def test_sync_mutation_retains_only_unconfirmed_cleanup(sapphire, monkeypatch, failure):
    row, history = sapphire
    supervisor = BackendSupervisor()
    directory = Path(row["app_dir"])
    write_backend(directory, "import http.server,os; http.server.HTTPServer(('127.0.0.1',int(os.environ['PORT'])),http.server.BaseHTTPRequestHandler).serve_forever()")
    journal = history.state / "external-change.json"
    document = history.store.path("note.md")
    real_read = Path.read_bytes
    real_client = httpx.AsyncClient
    dispatched = close_attempted = False
    original_use = failed_cleanup = None

    async def authorized(*args):
        return row

    def read_bytes(path):
        if dispatched and failure == "effect" and path == document:
            raise OSError("effect unconfirmed")
        return real_read(path)

    async def backend(request):
        nonlocal dispatched, original_use, failed_cleanup
        assert request.method == "POST"
        assert journal.is_file()
        original_use, = supervisor.get(row["id"])._uses
        close_client, retire_effect = original_use._cleanups
        failed_cleanup = retire_effect if failure == "effect" else close_client
        document.write_text("original backend effect")
        dispatched = True
        return httpx.Response(200, json={})

    class Transport(httpx.MockTransport):
        async def aclose(self):
            nonlocal close_attempted
            close_attempted = True
            assert journal.exists() is (failure == "effect")
            assert not app_bridge.registry.drain_blockers()
            with (history.state / "vault.lock").open("a+b") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if failure == "client-close":
                raise OSError("client-close unconfirmed")
            await super().aclose()

    monkeypatch.setattr(route, "backend_supervisor", supervisor)
    monkeypatch.setattr(route, "_application_for_request", authorized)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=Transport(backend), **kwargs))
    try:
        with pytest.raises(OSError, match=f"{failure} unconfirmed"):
            await dispatch(row)
        assert close_attempted
        assert not original_use.retired and original_use._cleanups == [failed_cleanup]
        assert supervisor.drain_blockers()
        assert app_bridge.drain_blockers() == (("unconfirmed external-change journal",) if failure == "effect" else ())
        assert real_read(document) == b"original backend effect"
        if failure == "client-close":
            assert history.history("note.md")["items"][0]["status"] == "applied"
    finally:
        # The synthetic transport has no socket to leak. The real process
        # exits while its unconfirmed cleanup registration remains visible.
        with pytest.raises(RuntimeError, match="request cleanup unconfirmed"):
            await supervisor.shutdown()
    assert supervisor.get(row["id"]).process.returncode is not None


@pytest.mark.parametrize("failure", ["receipt", "handoff"])
async def test_unaccepted_follower_handoff_confirms_process_and_journal_retirement(bridge, monkeypatch, failure):
    supervisor, row, history = bridge
    directory = Path(row["app_dir"])
    if failure == "receipt":
        (directory / "invalid-receipt").touch()
        expected = WikiError
    else:
        def refuse_handoff(*args):
            raise RuntimeError("Follower handoff rejected")

        monkeypatch.setattr(app_bridge.AppMutation, "follow_job", refuse_handoff)
        expected = RuntimeError
    with pytest.raises(expected):
        await dispatch(row)
    await wait_until(lambda: not supervisor.drain_blockers() and not app_bridge.drain_blockers())
    assert supervisor.get(row["id"]).process is None
    assert (directory / "mutations").read_text() == "once\n"
    assert history.store.read("note.md")["content"] == "original"
    assert not (history.state / "external-change.json").exists()


async def test_failed_poll_response_close_survives_a_later_done_receipt(sapphire, monkeypatch):
    row, history = sapphire
    supervisor = BackendSupervisor()
    directory = Path(row["app_dir"])
    write_backend(directory, "import http.server,os; http.server.HTTPServer(('127.0.0.1',int(os.environ['PORT'])),http.server.BaseHTTPRequestHandler).serve_forever()")
    monkeypatch.setattr(app_bridge, "_pending", {})
    real_client = httpx.AsyncClient
    polls = 0
    closes = []

    class Stream(httpx.AsyncByteStream):
        def __init__(self, payload, number):
            self.payload, self.number = payload, number

        async def __aiter__(self):
            yield json.dumps(self.payload).encode()

        async def aclose(self):
            closes.append(self.number)
            if self.number == 1:
                raise OSError("Original poll close unconfirmed")

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            nonlocal polls
            if request.method == "POST":
                return httpx.Response(202, stream=Stream({"id": "original-job"}, 0))
            polls += 1
            if polls >= 2:
                history.store.path("note.md").write_text("confirmed job effect")
            return httpx.Response(200, stream=Stream({"id": "original-job", "status": "running" if polls == 1 else "done"}, polls))

        async def aclose(self):
            closes.append("client")

    async def authorized(*args):
        return row

    monkeypatch.setattr(route, "backend_supervisor", supervisor)
    monkeypatch.setattr(route, "_application_for_request", authorized)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=Transport(), **kwargs))
    assert (await dispatch(row)).status_code == 202
    follower = next(iter(app_bridge._pending))
    await asyncio.wait_for(asyncio.gather(follower, return_exceptions=True), 3)
    try:
        assert supervisor.drain_blockers(), "A later done receipt cannot retire an unconfirmed original response close"
        assert app_bridge.drain_blockers()
        assert polls == 2 and closes == [0, 1, 2, "client"]
        assert history.store.read("note.md")["content"] == "confirmed job effect"
    finally:
        # The fault owns no real network handles; keep the unconfirmed use and
        # journal diagnosis intact while retiring this probe's actual process.
        with pytest.raises(RuntimeError, match="request cleanup unconfirmed"):
            await supervisor.shutdown()
    assert supervisor.get(row["id"]).process.returncode is not None


async def test_closed_poll_responses_are_released_while_original_job_use_remains_active(bridge, monkeypatch):
    supervisor, row, history = bridge
    real_client = httpx.AsyncClient
    held, release = asyncio.Event(), asyncio.Event()
    responses = []
    polls = 0

    async def backend(request):
        nonlocal polls
        if request.method == "POST":
            return httpx.Response(202, json={"id": "original-job"})
        polls += 1
        if polls == 4:
            held.set()
            await release.wait()
            history.store.path("note.md").write_text("final effect")
        response = httpx.Response(200, json={"id": "original-job", "status": "done" if polls == 4 else "running"})
        responses.append(weakref.ref(response))
        return response

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(backend), **kwargs))
    assert (await dispatch(row)).status_code == 202
    try:
        await asyncio.wait_for(held.wait(), 3)
        gc.collect()
        assert len(responses) == 3 and all(reference() is None for reference in responses[:2])
        assert supervisor.drain_blockers() and app_bridge.drain_blockers()
    finally:
        release.set()
    await wait_until(lambda: not supervisor.drain_blockers() and not app_bridge.drain_blockers())
    assert history.store.read("note.md")["content"] == "final effect"
