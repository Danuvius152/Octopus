"""The Codex one-shot model boundary has no executable tool surface."""

import base64
import json
import sys

import httpx
import pytest

from server.harness import codex_text


def native_token(label, account="synthetic-account"):
    payload = base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": {"chatgpt_account_id": account}}).encode()).decode().rstrip("=")
    return f"{label}.{payload}.synthetic-signature"


def test_unbound_native_keystore_needs_no_auth_file_or_file_export(tmp_path, monkeypatch):
    requests = []
    token = native_token("keyring-only")

    async def native(binary, home, method, params):
        requests.append((binary, home, method, params))
        return {"authMethod": "chatgpt", "authToken": token}

    monkeypatch.setattr(codex_text, "native", native)
    assert codex_text.credentials("synthetic-codex", tmp_path) == (token, "synthetic-account")
    assert requests == [("synthetic-codex", tmp_path, "getAuthStatus", {"includeToken": True, "refreshToken": False})]
    assert list(tmp_path.iterdir()) == []


def stream(*events):
    return "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()


def test_text_request_contains_only_user_input_and_no_tools():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=stream({"type": "response.completed", "response": {
            "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": '{"answer":42}'}]}]}}))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        text = codex_text.complete(client, token="synthetic-token", account="synthetic-account",
                                   prompt="Parse the answer", model="synthetic-model", effort="low", tier="priority")
    assert text == '{"answer":42}'
    assert len(requests) == 1
    payload = json.loads(requests[0].content)
    assert payload["tools"] == [] and payload["tool_choice"] == "none"
    assert payload["input"] == [{"role": "user", "content": [{"type": "input_text", "text": "Parse the answer"}]}]
    assert payload["model"] == "synthetic-model" and payload["reasoning"] == {"effort": "low"}
    assert payload["service_tier"] == "priority"
    assert requests[0].headers["Authorization"] == "Bearer synthetic-token"
    assert requests[0].headers["ChatGPT-Account-Id"] == "synthetic-account"


@pytest.mark.parametrize("terminal", [
    {"type": "response.failed"},
    {"type": "response.incomplete"},
    {"type": "error"},
    {"type": []},
    {"type": "response.output_item.added", "item": None},
    {"type": "response.output_item.done", "item": {"type": []}},
    {"type": "response.completed", "response": {"status": "completed"}},
    {"type": "response.completed", "response": {"status": "failed", "output": []}},
    {"type": "response.output_item.done", "item": {"type": "function_call", "name": "exec_command", "arguments": "ignored"}},
])
def test_partial_text_or_tool_requests_cannot_become_success(terminal):
    final = {"type": "response.completed", "response": {"status": "completed", "output": [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "pretend success"}]}]}}
    data = stream({"type": "response.output_text.delta", "delta": "partial text"}, terminal, final)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))) as client:
        with pytest.raises(ValueError):
            codex_text.complete(client, token="synthetic", account="synthetic", prompt="x", model="synthetic")


@pytest.mark.parametrize("output", [
    None, {}, [], [None], [{"type": []}], [{"type": "function_call"}],
    [{"type": "message", "content": []}],
    *[[{"type": "message", "role": "assistant", "content": content}] for content in (
        None, {}, [], [None], [{}], [{"type": "output_text"}], [{"type": "output_text", "text": 42}],
        [{"type": "output_text", "text": "private-response"}, {"type": "refusal"}],
    )],
])
def test_complete_rejects_malformed_output_as_a_whole(output):
    data = stream({"type": "response.completed", "response": {"status": "completed", "output": output}})
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))) as client:
        with pytest.raises(ValueError) as error:
            codex_text.complete(client, token="synthetic-token", account=None, prompt="x", model="synthetic")
    assert "private-response" not in str(error.value)


def test_complete_joins_all_assistant_fragments_and_skips_reasoning():
    data = stream({"type": "response.completed", "response": {"status": "completed", "output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "one"}, {"type": "output_text", "text": "二"}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "three"}]},
    ]}})
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))) as client:
        assert codex_text.complete(client, token="synthetic", account=None, prompt="x", model="m") == "one\n二\nthree"


def test_excessively_nested_terminal_fails_like_other_invalid_json():
    data = b'data: {"type":"response.completed","response":' + b'[' * 100_000 + b']' * 100_000 + b'}\n\n'
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))) as client:
        with pytest.raises(ValueError):
            codex_text.complete(client, token="synthetic", account=None, prompt="x", model="m")


def test_stream_without_completed_response_rejects_partial_text():
    data = stream({"type": "response.output_text.delta", "delta": "partial text"})
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))) as client:
        with pytest.raises(ValueError, match="before completion"):
            codex_text.complete(client, token="synthetic", account="synthetic", prompt="x", model="synthetic")


def test_text_completion_accepts_multiline_sse_data_and_heartbeats():
    data = b': heartbeat\r\nevent: response.completed\r\ndata:{"type":"response.completed",\r\ndata: "response":{"status":"completed","output":[{"type":"message","role":"assistant",\r\ndata: "content":[{"type":"output_text","text":"complete"}]}]}}\r\n\r\n'
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))) as client:
        assert codex_text.complete(client, token="synthetic", account=None, prompt="x", model="synthetic") == "complete"


@pytest.mark.parametrize("newline", [b"\r", b"\n", b"\r\n"])
def test_text_completion_tolerates_split_sse_delimiters_and_unicode(newline):
    text = "文�\u2028end"
    payload = json.dumps({"status": "completed", "output": [{"type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": text}]}]}, ensure_ascii=False).encode()
    wire = newline.join([b": ping", b'data: {"type":"response.completed",', b'data: "response":' + payload + b"}", b"", b""])

    def respond(request):
        return httpx.Response(200, content=(bytes([byte]) for byte in wire))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert codex_text.complete(client, token="synthetic", account=None, prompt="x", model="synthetic") == text


def test_native_opaque_subscription_token_does_not_invent_an_account_header(tmp_path, monkeypatch):
    async def native(*args):
        return {"authMethod": "chatgpt", "authToken": "opaque-synthetic-token"}

    monkeypatch.setattr(codex_text, "native", native)
    token, account = codex_text.credentials("synthetic-codex", tmp_path)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=stream({"type": "response.completed", "response": {
            "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "legacy login"}]}]}}))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert codex_text.complete(client, token=token, account=account, prompt="x", model="synthetic") == "legacy login"
    assert requests[0].headers["Authorization"] == "Bearer opaque-synthetic-token"
    assert "ChatGPT-Account-Id" not in requests[0].headers


def test_expired_login_is_refreshed_by_native_codex_before_retry(tmp_path, monkeypatch):
    calls, authorization = [], []
    current = {"token": "old-synthetic-token"}

    async def native(binary, home, method, params):
        calls.append((binary, home, method, params))
        if params["refreshToken"]:
            current["token"] = "new-synthetic-token"
        return {"authMethod": "chatgpt", "authToken": current["token"]}

    def respond(request):
        authorization.append(request.headers["Authorization"])
        if len(authorization) == 1:
            return httpx.Response(401)
        return httpx.Response(200, content=stream({"type": "response.completed", "response": {
            "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "renewed"}]}]}}))

    monkeypatch.setattr(codex_text, "native", native)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = codex_text.resolve_and_complete(client, home=tmp_path, binary="synthetic-codex", prompt="x", model="synthetic")
    assert result == "renewed"
    assert authorization == ["Bearer old-synthetic-token", "Bearer new-synthetic-token"]
    assert calls == [("synthetic-codex", tmp_path, "getAuthStatus", {"includeToken": True, "refreshToken": flag})
                     for flag in (False, False, True)]
    assert current["token"] == "new-synthetic-token"
    assert list(tmp_path.iterdir()) == []


def test_missing_options_use_native_effective_project_config_and_catalog(tmp_path, monkeypatch):
    requests = []

    async def native(binary, home, method, params):
        requests.append((method, params))
        if method == "config/read":
            return {"config": {"model": "project-model", "model_reasoning_effort": None}}
        return {"data": [{"model": "project-model", "isDefault": False, "defaultReasoningEffort": "high"},
                         {"model": "other-model", "isDefault": True, "defaultReasoningEffort": "low"}], "nextCursor": None}

    monkeypatch.setattr(codex_text, "native", native)
    model, effort = codex_text.effective_options("synthetic", tmp_path, str(tmp_path / "project"), None, None)
    assert (model, effort) == ("project-model", "high")
    assert requests[0] == ("config/read", {"includeLayers": False, "cwd": str(tmp_path / "project")})


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_http_failures_have_one_bounded_native_refresh_and_no_general_retry(tmp_path, monkeypatch, status):
    requests, refreshed = [], []

    async def native(binary, home, method, params):
        refreshed.append(params["refreshToken"])
        return {"authMethod": "chatgpt", "authToken": "synthetic-token"}

    def respond(request):
        requests.append(request)
        return httpx.Response(status)

    monkeypatch.setattr(codex_text, "native", native)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(httpx.HTTPStatusError) as error:
            codex_text.resolve_and_complete(client, home=tmp_path, binary="synthetic", prompt="x", model="synthetic")
    assert error.value.response.status_code == status
    assert len(requests) == (2 if status == 401 else 1)
    assert refreshed == ([False, False, True] if status == 401 else [False])


def test_concurrent_reauthorization_takes_precedence_without_another_refresh(tmp_path, monkeypatch):
    authorization = []
    current = {"token": "old-token"}

    async def native(binary, home, method, params):
        assert not params["refreshToken"], "The captured login was already replaced"
        return {"authMethod": "chatgpt", "authToken": current["token"]}

    def respond(request):
        authorization.append(request.headers["Authorization"])
        if len(authorization) == 1:
            current["token"] = "reauthorized-token"
            return httpx.Response(401)
        return httpx.Response(200, content=stream({"type": "response.completed", "response": {
            "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "current login"}]}]}}))

    monkeypatch.setattr(codex_text, "native", native)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert codex_text.resolve_and_complete(client, home=tmp_path, binary="synthetic", prompt="x", model="synthetic") == "current login"
    assert authorization == ["Bearer old-token", "Bearer reauthorized-token"]


@pytest.mark.parametrize("supplied,configured,expected", [
    ((None, None), {}, ("catalog-default", "low")),
    (("explicit", None), {"model": "project-model", "model_reasoning_effort": "medium"}, ("explicit", "medium")),
    ((None, "high"), {"model": "project-model", "model_reasoning_effort": "low"}, ("project-model", "high")),
    (("explicit", "low"), {"model": "project-model"}, ("explicit", "low")),
])
def test_option_precedence_and_native_default(tmp_path, monkeypatch, supplied, configured, expected):
    async def native(binary, home, method, params):
        if method == "config/read":
            return {"config": configured}
        return {"data": [{"model": "catalog-default", "isDefault": True, "defaultReasoningEffort": "low"}], "nextCursor": None}

    monkeypatch.setattr(codex_text, "native", native)
    assert codex_text.effective_options("synthetic", tmp_path, str(tmp_path), *supplied) == expected


@pytest.mark.parametrize("data", [None, [], {}, {"authMethod": "apikey", "authToken": "synthetic"},
                                  {"authMethod": "chatgpt", "authToken": ""}, {"authMethod": "chatgpt", "authToken": []}])
def test_invalid_or_api_key_login_cannot_start_subscription_request(tmp_path, monkeypatch, data):
    async def native(*args):
        return data

    monkeypatch.setattr(codex_text, "native", native)
    with pytest.raises(ValueError):
        codex_text.credentials("synthetic-codex", tmp_path)


def test_effective_options_paginates_with_include_hidden(tmp_path, monkeypatch):
    requests = []

    async def native(binary, home, method, params):
        requests.append((method, dict(params)))
        if method == "config/read":
            return {"config": {"model": "hidden-model", "model_reasoning_effort": None}}
        if params.get("cursor") is None:
            return {"data": [{"model": "other-model", "isDefault": False, "defaultReasoningEffort": "low"}],
                    "nextCursor": "page-2"}
        return {"data": [{"model": "hidden-model", "hidden": True, "isDefault": False, "defaultReasoningEffort": "xhigh"}],
                "nextCursor": None}

    monkeypatch.setattr(codex_text, "native", native)
    assert codex_text.effective_options("synthetic", tmp_path, str(tmp_path), None, None) == ("hidden-model", "xhigh")
    assert requests == [
        ("config/read", {"includeLayers": False, "cwd": str(tmp_path)}),
        ("model/list", {"includeHidden": True}),
        ("model/list", {"includeHidden": True, "cursor": "page-2"}),
    ]


@pytest.mark.parametrize("cursors", [["",], ["p1", "p1"]])
def test_effective_options_rejects_empty_or_cyclic_model_cursor(tmp_path, monkeypatch, cursors):
    index = 0

    async def native(binary, home, method, params):
        nonlocal index
        if method == "config/read":
            return {"config": {}}
        cursor = cursors[min(index, len(cursors) - 1)]
        index += 1
        return {"data": [{"model": "m1", "isDefault": False, "defaultReasoningEffort": "low"}], "nextCursor": cursor}

    monkeypatch.setattr(codex_text, "native", native)
    with pytest.raises(codex_text.NativeProtocolError, match="invalid cursor"):
        codex_text.effective_options("synthetic", tmp_path, str(tmp_path), None, None)


def test_effective_options_reuses_single_control_connection_and_closes_stdin(tmp_path):
    import sys

    counter = tmp_path / "spawns.txt"
    stdin_eof = tmp_path / "stdin-eof.txt"
    control = tmp_path / "fake-codex"
    control.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"with open({str(counter)!r}, 'a') as f: f.write('1\\n')\n"
        "for line in sys.stdin:\n"
        "  req = json.loads(line)\n"
        "  if 'id' not in req: continue\n"
        "  m = req['method']\n"
        "  if m == 'initialize': res = {}\n"
        "  elif m == 'config/read': res = {'config': {'model': 'hidden-m', 'model_reasoning_effort': None}}\n"
        "  elif m == 'model/list':\n"
        "    if req['params'].get('cursor') is None:\n"
        "      assert req['params'].get('includeHidden') is True\n"
        "      res = {'data': [{'model': 'filler', 'padding': 'x' * (1200 * 1024)}], 'nextCursor': 'p2'}\n"
        "    else:\n"
        "      res = {'data': [{'model': 'hidden-m', 'defaultReasoningEffort': 'medium'}], 'nextCursor': None}\n"
        "  else: res = {}\n"
        "  sys.stdout.write(json.dumps({'id': req['id'], 'result': res}) + '\\n')\n"
        "  sys.stdout.flush()\n"
        f"pathlib.Path({str(stdin_eof)!r}).write_text('eof')\n"
    )
    control.chmod(0o700)
    assert codex_text.effective_options(str(control), tmp_path, str(tmp_path), None, None) == ("hidden-m", "medium")
    assert counter.read_text().splitlines() == ["1"]
    assert stdin_eof.read_text() == "eof"


@pytest.mark.parametrize("bare_name", [False, True], ids=["absolute", "service-path"])
async def test_control_session_finds_sibling_interpreter_with_minimal_path(tmp_path, monkeypatch, bare_name):
    import os
    from pathlib import Path

    service = tmp_path / "service"
    fallback = tmp_path / ".local/bin"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(service) if bare_name else "/usr/bin")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other"))
    monkeypatch.setenv("OPENAI_API_KEY", "ambient")
    parent = dict(os.environ)
    home = tmp_path / "selected"
    home.mkdir()
    script = (
        "#!/usr/bin/env control-python\n"
        "import json, os, sys\n"
        "assert sys.argv[1:] == ['app-server']\n"
        "for method in ('initialize', 'initialized', 'config/read'):\n"
        "    req = json.loads(sys.stdin.readline())\n"
        "    assert req['method'] == method\n"
        "    if method == 'initialized': continue\n"
        "    result = dict(home=os.environ['CODEX_HOME'], key='OPENAI_API_KEY' in os.environ,\n"
        "                  cwd=os.getcwd(), pid=os.getpid(), binary=sys.argv[0])\n"
        "    print(json.dumps({'id': req['id'], 'result': result}), flush=True)\n"
        "sys.stdin.read()\n"
    )
    directories = (service, fallback) if bare_name else (service,)
    for directory in directories:
        directory.mkdir(parents=True)
        (directory / "control-python").symlink_to(sys.executable)
        control = directory / "fake-codex"
        control.write_text(script)
        control.chmod(0o700)
    expected = service / "fake-codex"
    async with codex_text.control_session(expected.name if bare_name else str(expected), home) as request:
        reply = await request("config/read", {})
        assert reply["binary"] == str(expected)
        assert reply["home"] == str(home)
        assert not reply["key"]
        assert os.environ == parent
    assert os.environ == parent
    assert not Path(reply["cwd"]).exists()
    with pytest.raises(ProcessLookupError):
        os.killpg(reply["pid"], 0)


def test_control_session_closes_stdin_on_error(tmp_path):
    import asyncio
    import sys

    stdin_eof = tmp_path / "stdin-eof.txt"
    control = tmp_path / "fake-codex-err"
    control.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "for line in sys.stdin:\n"
        "  req = json.loads(line)\n"
        "  if 'id' not in req: continue\n"
        "  if req['method'] == 'initialize':\n"
        "    sys.stdout.write(json.dumps({'id': req['id'], 'result': {}}) + '\\n')\n"
        "  else:\n"
        "    sys.stdout.write(json.dumps({'id': req['id'], 'error': {'code': -1, 'message': 'boom'}}) + '\\n')\n"
        "  sys.stdout.flush()\n"
        f"pathlib.Path({str(stdin_eof)!r}).write_text('eof')\n"
    )
    control.chmod(0o700)

    async def run():
        async with codex_text.control_session(str(control), tmp_path) as request:
            await request("config/read", {"includeLayers": False, "cwd": str(tmp_path)})

    with pytest.raises(ValueError, match="control request failed"):
        asyncio.run(run())
    assert stdin_eof.read_text() == "eof"


def test_control_session_cancellation_still_terminates_and_waits_for_child(tmp_path):
    import asyncio
    import os
    import sys

    started = tmp_path / "started.txt"
    pid_file = tmp_path / "pid.txt"
    control = tmp_path / "fake-codex-cancel"
    control.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "req = json.loads(sys.stdin.readline())\n"
        "sys.stdout.write(json.dumps({'id': req['id'], 'result': {}}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        f"pathlib.Path({str(started)!r}).write_text('ready')\n"
        "time.sleep(30)\n"
    )
    control.chmod(0o700)

    async def run():
        async with codex_text.control_session(str(control), tmp_path):
            while not started.exists():
                await asyncio.sleep(0.01)
            await asyncio.sleep(30)

    async def cancel_inside_finally():
        task = asyncio.create_task(run())
        while not started.exists():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_inside_finally())
    pid = int(pid_file.read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        pass
    else:
        pytest.fail(f"Control child {pid} survived cancellation")


def _write_ignoring_control(tmp_path, name, *, started, pid_file, cwd_file, sigterm_seen=None, flood=False):
    control = tmp_path / name
    sigterm_setup = (
        f"def on_term(signum, frame):\n"
        f"    pathlib.Path({str(sigterm_seen)!r}).write_text('term')\n"
        f"signal.signal(signal.SIGTERM, on_term)\n"
        if sigterm_seen is not None
        else "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    )
    control.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, signal, sys, time\n"
        f"{sigterm_setup}"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        f"pathlib.Path({str(cwd_file)!r}).write_text(os.getcwd())\n"
        "req = json.loads(sys.stdin.readline())\n"
        "sys.stdout.write(json.dumps({'id': req['id'], 'result': {}}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.readline()\n"
        f"pathlib.Path({str(started)!r}).write_text('ready')\n"
        f"if {flood}: os.write(1, b'x' * 1048576)\n"
        "while True:\n"
        "    time.sleep(0.5)\n"
    )
    control.chmod(0o700)
    return control


def _assert_pid_reaped(pid: int) -> None:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    pytest.fail(f"Control child {pid} survived cancellation and reap")


@pytest.mark.parametrize("flood", [False, True], ids=["quiet", "stdout-pressure"])
def test_control_session_sigterm_ignoring_child_repeated_cancel_reaps_before_rmdir(tmp_path, monkeypatch, flood):
    import asyncio
    import pathlib

    started = tmp_path / "started.txt"
    sigterm_seen = tmp_path / "sigterm.txt"
    monkeypatch.setattr(codex_text, "FRAME_LIMIT_BYTES", 4096)
    pid_file = tmp_path / "pid.txt"
    cwd_file = tmp_path / "cwd.txt"
    control = _write_ignoring_control(
        tmp_path,
        "fake-codex-ignore-term",
        started=started,
        pid_file=pid_file,
        cwd_file=cwd_file,
        sigterm_seen=sigterm_seen,
        flood=flood,
    )

    async def scenario():
        processes = []
        create = asyncio.create_subprocess_exec

        async def capture(*args, **kwargs):
            proc = await create(*args, **kwargs)
            processes.append(proc)
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)

        async def run():
            async with codex_text.control_session(str(control), tmp_path):
                while not started.exists():
                    await asyncio.sleep(0.01)
                await asyncio.sleep(30)

        task = asyncio.create_task(run())
        while not started.exists():
            await asyncio.sleep(0.01)
        cwd_path = pathlib.Path(cwd_file.read_text())
        pid = int(pid_file.read_text())

        # Enter cleanup and wait until SIGTERM is observed (inside 2s grace period).
        task.cancel()
        deadline = asyncio.get_running_loop().time() + 3
        while not sigterm_seen.exists():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("child never received SIGTERM")
            await asyncio.sleep(0.01)

        # Repeatedly cancel while child is alive and ignoring SIGTERM.
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "control_session exited before reaping SIGTERM-ignoring child"
        assert cwd_path.exists(), "temp directory removed while child was still running"

        done, _ = await asyncio.wait({task}, timeout=5)
        if not done:
            # Release the pipe on failure so loop shutdown can finish.
            await processes[0].stdout.read()
        assert done, "control cleanup still waiting for unread stdout"
        with pytest.raises(asyncio.CancelledError):
            await task

        _assert_pid_reaped(pid)
        assert not cwd_path.exists()

    asyncio.run(scenario())


def test_control_session_repeated_cancel_during_final_wait_reaps_before_rmdir(tmp_path, monkeypatch):
    import asyncio
    import pathlib
    import tempfile

    started = tmp_path / "started.txt"
    pid_file = tmp_path / "pid.txt"
    cwd_file = tmp_path / "cwd.txt"
    control = _write_ignoring_control(
        tmp_path,
        "fake-codex-final-wait",
        started=started,
        pid_file=pid_file,
        cwd_file=cwd_file,
    )

    cleanup_observations: list[tuple[int | None, bool]] = []
    real_tempdir = tempfile.TemporaryDirectory
    created_procs: list[asyncio.subprocess.Process] = []
    final_wait_entered = asyncio.Event()
    allow_final_wait = asyncio.Event()
    real_create = asyncio.create_subprocess_exec

    class ObservingTempDir(real_tempdir):
        def __exit__(self, exc_type, exc, tb):
            proc = created_procs[0] if created_procs else None
            cleanup_observations.append((proc.returncode if proc else None, pathlib.Path(self.name).exists()))
            return super().__exit__(exc_type, exc, tb)

    async def observing_spawn(*args, **kwargs):
        proc = await real_create(*args, **kwargs)
        created_procs.append(proc)
        real_wait = proc.wait

        async def gated_wait():
            result = await real_wait()
            if result < 0:
                final_wait_entered.set()
                await allow_final_wait.wait()
            return result

        proc.wait = gated_wait
        return proc

    monkeypatch.setattr(tempfile, "TemporaryDirectory", ObservingTempDir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", observing_spawn)

    async def scenario():
        async def run():
            async with codex_text.control_session(str(control), tmp_path):
                while not started.exists():
                    await asyncio.sleep(0.01)
                await asyncio.sleep(30)

        task = asyncio.create_task(run())
        while not started.exists():
            await asyncio.sleep(0.01)
        cwd_path = pathlib.Path(cwd_file.read_text())
        pid = int(pid_file.read_text())

        task.cancel()
        await asyncio.wait_for(final_wait_entered.wait(), 5)
        # Repeatedly cancel while blocked inside the final post-SIGKILL proc.wait().
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "control_session exited before final proc.wait() completed"
        assert cwd_path.exists(), "temp directory removed before final proc.wait() completed"

        allow_final_wait.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

        assert cleanup_observations and cleanup_observations[0][0] is not None
        assert not cwd_path.exists()
        _assert_pid_reaped(pid)

    asyncio.run(scenario())


async def test_control_session_retires_inherited_pipe_after_leader_exit(tmp_path):
    import os
    import signal

    from server.process_groups import group_has_live_members_after_kill

    control = tmp_path / "helper"
    record = tmp_path / "pids"
    control.write_text(
        f"#!{sys.executable}\n"
        "import os,sys,subprocess,pathlib\n"
        "sys.stdin.readline()\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(record)!r}).write_text(f'{{os.getpid()}} {{os.getpgrp()}} {{child.pid}}')\n"
        "print('{\"id\":1,\"result\":{}}',flush=True)\n"
        "sys.stdin.read()\n"
    )
    control.chmod(0o700)
    try:
        async with codex_text.control_session(str(control), tmp_path):
            pid, group, child = map(int, record.read_text().split())
        assert pid == group
        assert not group_has_live_members_after_kill(group)
    finally:
        if record.exists():
            try:
                os.kill(int(record.read_text().split()[-1]), signal.SIGKILL)
            except ProcessLookupError:
                pass


async def test_control_wait_errors_do_not_skip_group_or_pipe_cleanup(monkeypatch):
    import asyncio
    import os
    import signal

    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)",
        stdout=asyncio.subprocess.PIPE, start_new_session=True,
    )
    wait = proc.wait

    async def failed_wait():
        raise OSError("lost receipt")

    try:
        assert await asyncio.wait_for(proc.stdout.readexactly(1), 2) == b"r"
        monkeypatch.setattr(proc, "wait", failed_wait)
        with pytest.raises(OSError, match="lost receipt"):
            await codex_text._reap_control_process(proc)
        assert proc.returncode is not None and proc.stdout.at_eof()
    finally:
        if proc.returncode is None:
            os.killpg(proc.pid, signal.SIGKILL)
        await wait()


async def test_control_session_signal_denial_survives_drain_timeout(tmp_path, monkeypatch):
    import asyncio
    import os
    import signal

    from server.harness import get_harness

    control = tmp_path / "denied"
    control.write_text(
        f"#!{sys.executable}\n"
        "import os,sys,time\n"
        "sys.stdin.readline()\n"
        "print('{\"id\":1,\"result\":{}}',flush=True)\n"
        "print('{\"id\":2,\"result\":{\"pid\":%s}}' % os.getpid(),flush=True)\n"
        "time.sleep(60)\n"
    )
    control.chmod(0o700)
    original = os.killpg
    attempts = []

    def deny(group, sig):
        if group == pid:
            attempts.append(sig)
        if group == pid and sig:
            raise PermissionError("control refused")
        return original(group, sig)

    monkeypatch.setattr(codex_text, "PIPE_DRAIN_TIMEOUT", .05)
    pid = None
    try:
        with pytest.raises(PermissionError, match="control refused"):
            async with codex_text.control_session(str(control), tmp_path) as request:
                pid = (await request("config/read", {}))["pid"]
                monkeypatch.setattr(os, "killpg", deny)
        assert 0 in attempts[attempts.index(signal.SIGTERM) + 1:]
        assert os.getpgid(pid) == pid
        owner = get_harness("codex")
        assert owner.drain_blockers()
        with pytest.raises(PermissionError, match="control refused"):
            await owner.shutdown()
    finally:
        if pid is not None:
            original(pid, signal.SIGKILL)
            async with asyncio.timeout(2):
                while os.path.exists(f"/proc/{pid}"):
                    await asyncio.sleep(.01)


@pytest.mark.parametrize("delay", ["brief", "lost_wait", "late_spawn"])
async def test_cancelled_direct_control_owns_late_handle_and_bounds_wait(tmp_path, monkeypatch, delay):
    import asyncio
    from pathlib import Path

    from server.harness import get_harness, harness

    control = tmp_path / "late"
    control.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.read()\n")
    control.chmod(0o700)
    create = asyncio.create_subprocess_exec
    created = asyncio.get_running_loop().create_future()
    deliver = asyncio.Event()
    monkeypatch.setattr(codex_text, "PIPE_DRAIN_TIMEOUT", .1)
    if delay == "late_spawn":
        monkeypatch.setattr(harness, "BACKEND_RETIRE_TIMEOUT", .1)

    async def delayed(*args, **kwargs):
        proc = await create(*args, **kwargs)
        if delay == "lost_wait":
            async def wait():
                await asyncio.Event().wait()
            proc.wait = wait
        created.set_result((proc, Path(kwargs["cwd"])))
        await deliver.wait()
        return proc

    async def run():
        async with codex_text.control_session(str(control), tmp_path):
            pytest.fail("cancelled startup admitted a request")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
    task = asyncio.create_task(run())
    proc, cwd = await asyncio.wait_for(created, 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    owner = get_harness("codex")
    try:
        if delay == "late_spawn":
            done, _ = await asyncio.wait({task}, timeout=1)
            assert done and task.cancelled() and cwd.exists()
            with pytest.raises(RuntimeError, match="unconfirmed"):
                await owner.shutdown(timeout=.05)
            assert owner.drain_blockers()
    finally:
        deliver.set()
        if delay == "late_spawn":
            await owner.shutdown()
    done, _ = await asyncio.wait({task}, timeout=2)
    assert done and proc.returncode is not None and not cwd.exists()
    with pytest.raises(asyncio.CancelledError):
        await task
    if delay == "lost_wait":
        assert owner.drain_blockers()
        with pytest.raises(TimeoutError):
            await owner.shutdown()
    else:
        assert not owner.drain_blockers()


@pytest.mark.parametrize("bad", [{"id": True}, {"id": 1.0}, {"id": 1, "method": "unknown"}])
async def test_control_never_accepts_an_alias_for_its_response(bad):
    import asyncio

    class Sink:
        def write(self, data):
            pass

        async def drain(self):
            pass

    reader = asyncio.StreamReader()
    reader.feed_data(json.dumps({**bad, "result": {"wrong": True}}).encode() + b"\n")
    reader.feed_eof()
    with pytest.raises(ValueError):
        await codex_text.control_request(codex_text.ControlStreams(Sink(), reader), 1, "initialize", {})
