"""One-shot worker admission, wire protocol and retirement through Harness."""

import asyncio
import json
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.harness import HarnessCredential, HarnessOneshotError, OneShotContext
from server.harness.codex import CODEX, build_oneshot_argv
from server.harness.harness import Harness
from server.showme_ai import resolve_showme_reference
from tests.harness_profiles import oneshot_with_builder


@pytest.fixture
def text_backend():
    state = SimpleNamespace(status=200, events=[{"type": "response.completed", "response": {
        "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "completed text"}]}]}}], requests=[],
        started=threading.Event(), release=threading.Event(), stall=False, wire=None)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(state.status)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            state.started.set()
            if state.stall:
                state.release.wait(10)
            try:
                wire = state.wire
                if wire is None:
                    wire = "".join("data: " + json.dumps(event) + "\n\n" for event in state.events).encode()
                self.wfile.write(wire)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}/responses"
    finally:
        state.release.set()
        server.shutdown()
        server.server_close()
        thread.join()


def worker_harness(endpoint, *, classify_failure=None):
    # Substitute only the external HTTP endpoint in the child. The production
    # worker, argv isolation, stdout parser and common lifecycle all stay real.
    launcher = (
        "import importlib.util,sys;path=sys.argv.pop(1);"
        "spec=importlib.util.spec_from_file_location('text_worker',path);"
        "worker=importlib.util.module_from_spec(spec);spec.loader.exec_module(worker);"
        f"worker.RESPONSES_URL={endpoint!r};raise SystemExit(worker.main())"
    )

    def argv(context):
        args, kwargs = build_oneshot_argv(context)
        return args[:2] + ["-c", launcher] + args[2:], kwargs

    adapter = replace(oneshot_with_builder(CODEX, argv), classify_failure=classify_failure)
    return Harness(replace(CODEX, oneshot=adapter))


@pytest.fixture
def text_context(tmp_path, monkeypatch):
    home = tmp_path / "login"
    home.mkdir()
    control = tmp_path / "native-keystore"
    control.write_text(f"#!{sys.executable}\n" +
        "import json,sys\n" +
        "for line in sys.stdin:\n" +
        " request=json.loads(line)\n" +
        " if 'id' in request:\n" +
        "  result={'authMethod':'chatgpt','authToken':'synthetic-token'} if request['method']=='getAuthStatus' else {}\n" +
        "  print(json.dumps({'id':request['id'],'result':result}),flush=True)\n")
    control.chmod(0o700)
    monkeypatch.setattr("server.harness.spawn.which_with_fallback", lambda name: str(control))
    monkeypatch.setenv("CODEX_HOME", str(home))
    return OneShotContext(prompt="x", model="synthetic-model", reasoning_effort="low", service_tier="fast",
                          working_dir=str(tmp_path),
                          credential=HarnessCredential(backend="codex", auth_type="oauth", home_dir=str(home)))


@pytest.mark.parametrize("bound", [True, False])
async def test_public_oneshot_consumes_completed_text_and_maps_fast_tier(text_backend, text_context, bound, monkeypatch):
    state, endpoint = text_backend
    forbidden = {"ANTHROPIC_AUTH_TOKEN", "OCTOPUS_GMAIL_OAUTH_CLIENT_SECRET", "OCTOPUS_MCP_BEARER_STALE"}
    for key in forbidden:
        monkeypatch.setenv(key, "unrelated")
    monkeypatch.setenv("OPENAI_API_KEY", "native-login")
    launches = []
    spawn = asyncio.create_subprocess_exec

    async def observe(*args, **kwargs):
        launches.append(kwargs["env"].copy())
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe)
    if not bound:
        text_context = replace(text_context, credential=None)
    assert await worker_harness(endpoint).run_oneshot(text_context) == "completed text"
    assert len(launches) == 2  # App Server control and text worker.
    for env in launches:
        assert forbidden.isdisjoint(env)
        assert env.get("OPENAI_API_KEY") == (None if bound else "native-login")
        assert env["CODEX_HOME"] == str(Path(text_context.working_dir) / "login")
    assert len(state.requests) == 1
    assert state.requests[0]["tools"] == [] and state.requests[0]["tool_choice"] == "none"
    assert state.requests[0]["service_tier"] == "priority"


@pytest.mark.parametrize(("encoded", "expected"), [
    (b"\xff", None),
    (br"\ud800", None),
    (br"\ud800" + b"\xff", None),
    ("�".encode(), "�"),
    (br"\ud800\udcff", "\U000100ff"),
], ids=["invalid-byte", "surrogate", "mixed", "replacement", "valid-pair"])
async def test_showme_checks_paths_from_codex_sse_bytes(text_backend, text_context, encoded, expected):
    state, endpoint = text_backend
    directory = Path(text_context.working_dir)
    for marker in ("�", "\U000100ff"):
        (directory / f"report{marker}.md").write_text("real file")
    event, = state.events
    event["response"]["output"][0]["content"][0]["text"] = '{"path":"report@.md"}'
    state.wire = b"data: " + json.dumps(event).encode().replace(b"@", encoded) + b"\r\n\r\n"

    result = await resolve_showme_reference("the report", harness=worker_harness(endpoint),
        credential=text_context.credential, model=text_context.model, reasoning_effort=text_context.reasoning_effort,
        working_dir=str(directory), messages=[])
    assert len(state.requests) == 1
    if expected is None:
        assert result.path is None and result.message
    else:
        assert result.path == f"report{expected}.md"


async def test_codex_sse_display_replaces_each_damaged_character(text_backend, text_context):
    state, endpoint = text_backend
    event, = state.events
    event["response"]["output"][0]["content"][0]["text"] = "start@middle#end"
    payload = json.dumps(event).encode().replace(b"@", b"\xff").replace(b"#", br"\ud800" + b"\xff")
    state.wire = b"data: " + payload + b"\n\n"
    assert await worker_harness(endpoint).run_oneshot(text_context) == "start�middle��end"


@pytest.mark.parametrize("bad_event", [
    {"type": "response.completed"},
    {"type": "response.completed", "response": ["private-response"]},
    *[{"type": "response.completed", "response": {"status": "completed", "output": [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "private-response"}]},
        bad_item,
    ]}} for bad_item in (
        {"type": []},
        {"type": "message", "role": "assistant"},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": 42}]},
    )],
])
async def test_malformed_completion_exits_without_publishing_text_or_diagnostics(
    text_backend, text_context, caplog, bad_event,
):
    state, endpoint = text_backend
    state.events = [{"type": "response.output_text.delta", "delta": "private-response"}, bad_event]
    failures = []

    def observe(returncode, stdout, stderr):
        failures.append((returncode, stdout, stderr))

    with pytest.raises(HarnessOneshotError) as error:
        await worker_harness(endpoint, classify_failure=observe).run_oneshot(text_context)
    assert error.value.code == "failed"
    assert len(state.requests) == 1
    assert failures == [(1, "", "Codex text request failed: ValueError\n")]
    assert all(value not in caplog.text for value in ("private-response", "synthetic-token", "Traceback"))


@pytest.mark.parametrize("kind", ["http", "eof", "incomplete"])
async def test_worker_failure_never_delivers_partial_success(text_backend, text_context, kind):
    state, endpoint = text_backend
    state.events = [{"type": "response.output_text.delta", "delta": "partial"}]
    if kind == "http":
        state.status = 500
    elif kind == "incomplete":
        state.events.append({"type": "response.incomplete"})
    with pytest.raises(HarnessOneshotError) as error:
        await worker_harness(endpoint).run_oneshot(text_context)
    assert error.value.code == "failed"
    assert len(state.requests) == 1


async def test_denied_admission_does_not_start_the_text_request(text_backend, text_context):
    state, endpoint = text_backend

    async def denied():
        raise ValueError("The owning request was revoked")

    with pytest.raises(HarnessOneshotError) as error:
        await worker_harness(endpoint).run_oneshot(replace(text_context, authorize_spawn=denied))
    assert error.value.code == "unauthorized"
    assert state.requests == []


async def test_missing_codex_reports_not_found_before_starting_worker(text_context, monkeypatch):
    monkeypatch.setattr("server.harness.spawn.which_with_fallback", lambda name: None)

    async def unexpected_spawn(*args, **kwargs):
        pytest.fail("Missing native CLI must be reported before starting a worker")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_spawn)
    with pytest.raises(HarnessOneshotError) as error:
        await Harness(CODEX).run_oneshot(text_context)
    assert error.value.code == "not_found"


async def test_http_stall_times_out_under_common_harness_ownership(text_backend, text_context):
    state, endpoint = text_backend
    state.stall = True
    with pytest.raises(HarnessOneshotError) as error:
        await worker_harness(endpoint).run_oneshot(text_context, timeout=2)
    assert state.started.is_set()
    assert error.value.code == "timeout"


async def test_cancelled_worker_retires_native_control_and_its_descendant(text_backend, text_context, tmp_path, monkeypatch):
    _, endpoint = text_backend
    control = tmp_path / "native-control"
    ready = tmp_path / "control-pids.json"
    control.write_text(f"#!{sys.executable}\n" +
        "import json,os,signal,subprocess,sys,time\n" +
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" +
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n" +
        f"open({str(ready)!r},'w').write(json.dumps([os.getpid(),child.pid]))\n" +
        "time.sleep(30)\n")
    control.chmod(0o700)
    monkeypatch.setattr("server.harness.spawn.which_with_fallback", lambda name: str(control))
    task = asyncio.create_task(worker_harness(endpoint).run_oneshot(replace(text_context, model=None)))
    try:
        async with asyncio.timeout(3):
            while not ready.exists() or not ready.read_text():
                await asyncio.sleep(.01)
        pids = json.loads(ready.read_text())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for pid in pids:
            # After SIGKILL the gate's subreaper may still own an exited
            # descendant's PID. No living process may survive cancellation.
            try:
                state = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[0]
            except FileNotFoundError:
                continue
            assert state in {"Z", "X"}, f"Native control process {pid} survived cancellation"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_repeatedly_cancelled_worker_still_retires_sigterm_ignoring_control_group(
    text_backend, text_context, tmp_path, monkeypatch,
):
    _, endpoint = text_backend
    control = tmp_path / "native-control-repeat"
    ready = tmp_path / "control-repeat-pids.json"
    control.write_text(
        f"#!{sys.executable}\n"
        "import json,os,signal,subprocess,sys,time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "child=subprocess.Popen([sys.executable,'-c','import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(30)'])\n"
        f"open({str(ready)!r},'w').write(json.dumps([os.getpid(),child.pid]))\n"
        "time.sleep(30)\n"
    )
    control.chmod(0o700)
    monkeypatch.setattr("server.harness.spawn.which_with_fallback", lambda name: str(control))
    task = asyncio.create_task(worker_harness(endpoint).run_oneshot(replace(text_context, model=None)))
    try:
        async with asyncio.timeout(3):
            while not ready.exists() or not ready.read_text():
                await asyncio.sleep(0.01)
        pids = json.loads(ready.read_text())
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        for pid in pids:
            try:
                state = (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[0]
            except FileNotFoundError:
                continue
            assert state in {"Z", "X"}, f"Native control process {pid} survived repeated cancellation"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_worker_reuses_single_control_connection_across_options_auth_and_large_model_page(
    text_backend, text_context, tmp_path, monkeypatch,
):
    state, endpoint = text_backend
    counter = tmp_path / "control-spawns.txt"
    stdin_eof = tmp_path / "control-eof.txt"
    control = tmp_path / "native-reused"
    control.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"with open({str(counter)!r}, 'a') as f: f.write('1\\n')\n"
        "for line in sys.stdin:\n"
        "  req = json.loads(line)\n"
        "  if 'id' not in req: continue\n"
        "  m = req['method']\n"
        "  if m == 'initialize': res = {}\n"
        "  elif m == 'config/read': res = {'config': {'model': 'hidden-model', 'model_reasoning_effort': None}}\n"
        "  elif m == 'model/list':\n"
        "    if req['params'].get('cursor') is None:\n"
        "      assert req['params'].get('includeHidden') is True\n"
        "      res = {'data': [{'model': 'filler', 'pad': 'x' * (1200 * 1024)}], 'nextCursor': 'page2'}\n"
        "    else:\n"
        "      res = {'data': [{'model': 'hidden-model', 'defaultReasoningEffort': 'high'}], 'nextCursor': None}\n"
        "  elif m == 'getAuthStatus':\n"
        "    res = {'authMethod': 'chatgpt', 'authToken': 'synthetic-token'}\n"
        "  else: res = {}\n"
        "  sys.stdout.write(json.dumps({'id': req['id'], 'result': res}) + '\\n')\n"
        "  sys.stdout.flush()\n"
        f"pathlib.Path({str(stdin_eof)!r}).write_text('eof')\n"
    )
    control.chmod(0o700)
    monkeypatch.setattr("server.harness.spawn.which_with_fallback", lambda name: str(control))
    ctx = replace(text_context, model=None, reasoning_effort=None)
    assert await worker_harness(endpoint).run_oneshot(ctx) == "completed text"
    assert counter.read_text().splitlines() == ["1"]
    assert stdin_eof.read_text() == "eof"
    assert state.requests[0]["model"] == "hidden-model"
    assert state.requests[0]["reasoning"] == {"effort": "high"}


async def test_cancel_during_second_spawn_retires_first_group_and_owns_late_handle(text_context, monkeypatch, tmp_path):
    import os

    (tmp_path / "native-keystore").write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    original = asyncio.create_subprocess_exec
    processes = []
    submitted, deliver = asyncio.Event(), asyncio.Event()
    control_dir = None

    async def delay_second(*args, **kwargs):
        nonlocal control_dir
        proc = await original(*args, **kwargs)
        processes.append(proc)
        if len(processes) == 1:
            control_dir = Path(kwargs["cwd"])
        else:
            submitted.set()
            await deliver.wait()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delay_second)
    harness = worker_harness("http://127.0.0.1:1/unused")
    task = asyncio.create_task(harness.run_oneshot(text_context))
    try:
        await asyncio.wait_for(submitted.wait(), 1)
        first, second = processes
        assert os.getpgid(first.pid) == first.pid
        assert os.getpgid(second.pid) == second.pid
        assert control_dir.is_dir()
        task.cancel("shutdown")
        await asyncio.wait_for(first.wait(), 1)
        task.cancel("again")
        # Only the worker's handle is outstanding. Its delivery cannot
        # gate cleanup of the retired control group's private directory.
        async with asyncio.timeout(1):
            while control_dir.exists():
                await asyncio.sleep(.01)
        assert not task.done() and harness.drain_blockers()
        deliver.set()
        with pytest.raises(asyncio.CancelledError, match="shutdown"):
            await asyncio.wait_for(task, 2)
        assert second.returncode is not None and not harness.drain_blockers()
    finally:
        deliver.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await harness.shutdown()


async def test_control_launch_does_not_authorize_a_revoked_worker(text_backend, text_context, monkeypatch):
    state, endpoint = text_backend
    created = []
    original = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        process = await original(*args, **kwargs)
        created.append(process)
        return process

    async def authorize():
        if created:
            raise ValueError("authorization withdrawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    harness = worker_harness(endpoint)
    with pytest.raises(HarnessOneshotError) as error:
        await harness.run_oneshot(replace(text_context, authorize_spawn=authorize))
    assert error.value.code == "unauthorized"
    assert len(created) == 1 and created[0].returncode is not None
    assert not harness.drain_blockers() and not state.requests


async def test_text_deadline_includes_first_control_spawn(text_context, monkeypatch):
    started, deliver = asyncio.Event(), asyncio.Event()
    create = asyncio.create_subprocess_exec
    captured = []

    async def late_handle(*args, **kwargs):
        proc = await create(*args, **kwargs)
        captured.append((proc, Path(kwargs["cwd"])))
        started.set()
        await deliver.wait()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", late_handle)
    harness = Harness(CODEX)
    task = asyncio.create_task(harness.run_oneshot(text_context, timeout=.1))
    try:
        await asyncio.wait_for(started.wait(), 2)
        # Allow the separate two-second confirmation window to expire.
        done, _ = await asyncio.wait({task}, timeout=3)
        assert done and harness.drain_blockers()
        assert captured[0][1].is_dir()
        with pytest.raises(HarnessOneshotError) as failure:
            await task
        assert failure.value.code == "exit_unconfirmed"
    finally:
        deliver.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await harness.shutdown()
    (control, directory), = captured
    assert control.returncode is not None and not directory.exists()
    assert not harness.drain_blockers()


async def test_shutdown_waits_for_second_authorization_to_release_launch_resources(text_context, monkeypatch, tmp_path):
    import contextlib
    import os

    first = asyncio.get_running_loop().create_future()
    create = asyncio.create_subprocess_exec
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    directories = []

    @contextlib.contextmanager
    def directory():
        fd = os.open(tmp_path, os.O_DIRECTORY)
        directories.append(fd)
        try:
            yield fd
        finally:
            os.close(fd)
            directories.remove(fd)

    async def authorize():
        if first.done():
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
        return directory()

    async def record(*args, **kwargs):
        assert not first.done(), "a revoked worker cannot launch"
        proc = await create(*args, **kwargs)
        first.set_result(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    harness = Harness(CODEX)
    task = asyncio.create_task(harness.run_oneshot(replace(text_context, authorize_spawn=authorize)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.wait_for(cancelled.wait(), 2)
        await asyncio.wait_for(first.result().wait(), 1)
        with pytest.raises(RuntimeError, match="unconfirmed"):
            await harness.shutdown(timeout=.1)
        assert harness.drain_blockers()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await harness.shutdown()
    assert not directories and not harness.drain_blockers()
