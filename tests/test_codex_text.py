"""The Codex one-shot model boundary has no executable tool surface."""

import base64
import json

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


def test_stream_without_completed_response_rejects_partial_text():
    data = stream({"type": "response.output_text.delta", "delta": "partial text"})
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))) as client:
        with pytest.raises(ValueError, match="before completion"):
            codex_text.complete(client, token="synthetic", account="synthetic", prompt="x", model="synthetic")


def test_text_completion_accepts_multiline_sse_data_and_heartbeats():
    data = b': heartbeat\r\nevent: response.completed\r\ndata:{"type":"response.completed",\r\ndata: "response":{"status":"completed","output":[{"type":"message","role":"assistant",\r\ndata: "content":[{"type":"output_text","text":"complete"}]}]}}\r\n\r\n'
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=data))) as client:
        assert codex_text.complete(client, token="synthetic", account=None, prompt="x", model="synthetic") == "complete"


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
