"""Acceptance failures must stay failures even when the test command exits zero."""

import base64
import copy
import errno
import hashlib
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import codex_live, usage_live
from scripts.check_runner import subreaper
from scripts.codex_live_evidence import coverage as read_coverage
from scripts.codex_live_evidence import receipt_digest

pytestmark = pytest.mark.gate_selftest


def test_live_retry_follows_the_selected_account_and_configuration(tmp_path, monkeypatch, live_checkout):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    auth = tmp_path / "auth.json"
    config = tmp_path / "config.toml"
    config.write_text('model="chosen"')
    def login(owner="one", user="first", plan="pro", account="a", access="renewed"):
        claims = {"https://api.openai.com/auth": {"chatgpt_user_id": user, "chatgpt_plan_type": plan}}
        data = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
            "account_id": account, "login_owner_id": owner, "access_token": access, "id_token": f"x.{data}.y",
        }}))

    login(access="old")
    first = codex_live.release_inputs()
    assert first
    monkeypatch.setenv("HTTPS_PROXY", "http://localhost:8002")
    monkeypatch.setenv("https_proxy", "http://localhost:8003")
    assert codex_live.release_inputs() == first
    login()
    assert codex_live.release_inputs() == first
    config.write_text('model="chosen"\nservice_tier="fast"')
    assert codex_live.release_inputs() != first
    config.write_text('model="chosen"')
    for change in ({"account": "b"}, {"owner": "two"}, {"user": "second"}, {"plan": "free"}):
        login(**change)
        assert codex_live.release_inputs() != first, change
    login(owner=None)
    opaque = codex_live.release_inputs()
    login(owner=None, access="unknown")
    assert codex_live.release_inputs() != opaque


@pytest.fixture
def clean_pytest_selection(monkeypatch):
    for selector in codex_live.PYTEST_SELECTION_ENVIRONMENT:
        monkeypatch.delenv(selector, raising=False)


def test_execute_reports_progress_during_a_quiet_child_and_retains_its_exit(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(codex_live, "PROGRESS_INTERVAL_SECONDS", 0.04)
    log = tmp_path / "pytest.log"
    code = codex_live.execute(
        [sys.executable, "-c", "import time; time.sleep(0.2); print('child output'); raise SystemExit(7)"],
        env=os.environ.copy(), log=log, cwd=tmp_path,
    )
    assert code == 7
    output = capsys.readouterr().out
    assert "Still running pytest" in output and "child output" not in output
    assert log.read_text() == "child output\n"


def test_execute_reaps_the_child_when_the_start_message_cannot_be_written(tmp_path, monkeypatch):
    popen = codex_live.subprocess.Popen
    children = []

    def capture_child(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    def broken_output(*args, **kwargs):
        raise BrokenPipeError("output closed")

    monkeypatch.setattr(codex_live.subprocess, "Popen", capture_child)
    monkeypatch.setattr(codex_live, "print", broken_output, raising=False)
    try:
        with pytest.raises(BrokenPipeError):
            codex_live.execute([sys.executable, "-c", "import time; time.sleep(30)"],
                               env=os.environ.copy(), log=tmp_path / "pytest.log", cwd=tmp_path)
        assert len(children) == 1 and children[0].returncode is not None
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=2)


@pytest.mark.parametrize("provider", ["codex", "claude-code", "antigravity-cli"])
@pytest.mark.parametrize("outcome", ["unconfirmed", "retired", "not-started", "interrupted"])
def test_live_home_cleanup_requires_retirement(tmp_path, monkeypatch, provider, outcome):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OCTOPUS_E2E_USAGE_PROVIDER", provider)
    for name in ["auth.json", "settings.json", ".gemini/antigravity-cli/antigravity-oauth-token"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    output = tmp_path / "evidence"
    execute = codex_live.execute
    retire = codex_live.GateChildren.retire
    homes = []

    def controlled(argv, **kwargs):
        env = kwargs["env"]
        homes.append(Path(env["CODEX_HOME" if provider == "codex" else "HOME"]))
        assert Path(env["OCTOPUS_E2E_LIVE_RUNTIME"]) == homes[-1].parent
        if outcome == "not-started":
            raise OSError("before dispatch")
        return execute([sys.executable, "-c", "pass"], **kwargs)

    def simulate_retirement_failure(owner):
        retire(owner)  # Actually reap the test child before withholding confirmation.
        assert owner.process.returncode == 0
        owner.retirement_confirmed = False
        raise OSError("unconfirmed retirement")

    def interrupt_wait(*args):
        raise codex_live.Interrupted(15)

    monkeypatch.setattr(codex_live, "execute", controlled)
    if outcome == "unconfirmed":
        monkeypatch.setattr(codex_live.GateChildren, "retire", simulate_retirement_failure)
    if outcome == "interrupted":
        monkeypatch.setattr(codex_live.GateChildren, "wait", interrupt_wait)
    previous = subreaper()
    try:
        if provider == "codex":
            args = SimpleNamespace(codex_home=tmp_path, output=output, model=None,
                                   service_tier=None, upstream_proxy=None, suite="browser", pytest_target=None)
            if outcome == "interrupted":
                with pytest.raises(codex_live.Interrupted) as stopped:
                    codex_live.run(args)
                status = 128 + stopped.value.signum
            else:
                status = codex_live.run(args)
        else:
            status = usage_live.run(provider, output)
    finally:
        subreaper(previous)
    # No provider traffic was generated, including on a clean child exit.
    assert status == (143 if outcome == "interrupted" else 1)
    result = json.loads((output / "result.json").read_bytes())
    assert result["passed"] is False
    browser = result["execution"]["browser"]
    assert browser["dispatched"] is (outcome != "not-started")
    if browser["dispatched"]:
        assert browser["retired"] is (outcome != "unconfirmed")
    home, = homes
    if outcome == "unconfirmed":
        assert home.is_dir()
        assert result["temporary_directory"] == str(home.parent)
    else:
        assert not home.parent.exists()
        assert "temporary_directory" not in result


@pytest.mark.usefixtures("clean_pytest_selection")
def test_codex_version_probe_retirement_protects_the_same_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "auth.json").write_text("{}")
    monkeypatch.setattr(codex_live, "executable_paths", lambda: {"codex": sys.executable})
    monkeypatch.setattr(codex_live, "execute", lambda *a, **kw: pytest.fail("Suite must not start"))
    retire = codex_live.GateChildren.retire

    def fail_after_probe(owner):
        retire(owner)
        assert owner.process.args == [sys.executable, "--version"]
        owner.retirement_confirmed = False
        raise OSError("unconfirmed probe retirement")

    monkeypatch.setattr(codex_live.GateChildren, "retire", fail_after_probe)
    output = tmp_path / "evidence"
    args = SimpleNamespace(codex_home=tmp_path, output=output, model=None,
                           service_tier=None, upstream_proxy=None, suite="pytest", pytest_target=None)
    previous = subreaper()
    try:
        assert codex_live.run(args) == 1
    finally:
        subreaper(previous)
    result = json.loads((output / "result.json").read_bytes())
    assert not result["execution"] and not result["passed"]
    assert (Path(result["temporary_directory"]) / "selected").is_dir()
    assert result["probes"][0]["retired"] is False


@pytest.mark.parametrize("interrupt", [False, True])
def test_direct_live_retires_detached_descendant_before_settlement(tmp_path, matrix, interrupt):
    pid = tmp_path / "descendant"
    case = tmp_path / "checkout/tests/test_live.py"
    case.write_text(f"""
import os, signal, subprocess, sys, pytest, time
from pathlib import Path
@pytest.mark.real
@pytest.mark.real_codex
def test_live():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    Path({str(pid)!r}).write_text(str(process.pid))
    if {interrupt!r}:
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(30)
""")
    path = run_matrix(matrix, "retired", expected=143 if interrupt else 0)
    assert not Path("/proc", pid.read_text()).exists()
    if interrupt:
        interrupted = json.loads(path.read_bytes())
        assert interrupted["state"] == "interrupted" and interrupted["exit_code"] == 143
        assert interrupted["gates"][0]["retired"] is True and interrupted["inputs_changed"] is None
        rejected, = coverage(path)["rejected"]
        assert "interrupted" in rejected["reason"] and "143" in rejected["reason"]
    else:
        assert coverage(path, passed=True)["passed"]


def _receive_headers(connection):
    connection.settimeout(2)
    headers = b""
    while not headers.endswith(b"\r\n\r\n"):
        block = connection.recv(1)
        assert block, "CONNECT closed before its headers completed"
        headers += block
    return headers


def test_file_store_configuration_preserves_tables_and_host_configuration(tmp_path):
    source = tmp_path / "config.toml"
    original = 'model="selected-model"\ncli_auth_credentials_store="auto"\n[features]\nexample=true\n'
    source.write_text(original)
    config = tomllib.loads(codex_live.isolated_config(source))
    assert config["cli_auth_credentials_store"] == "file"
    assert config["model"] == "selected-model" and config["features"]["example"]
    assert config["model_reasoning_effort"] == "low"
    assert source.read_text() == original


@pytest.mark.parametrize("original", [
    '"model_reasoning_effort" = "high"\n"cli_auth_credentials_store" = "auto"\n',
    "'model_reasoning_effort' = 'high'\n'cli_auth_credentials_store' = 'auto'\n",
    'developer_instructions = """Keep these instructions:\nmodel_reasoning_effort = "high"\n[not_a_table]\n"""\n',
    "developer_instructions = '''Keep these instructions:\nmodel_reasoning_effort = 'high'\n[not_a_table]\n'''\n",
])
@pytest.mark.parametrize("model,service_tier", [(None, None), ("test-model", "fast")])
def test_configuration_overrides_preserve_all_other_toml_values(tmp_path, original, model, service_tier):
    source = tmp_path / "config.toml"
    original += 'model = "selected-model"\n[features]\nexample = true\nplugins = true\n'
    source.write_text(original)
    expected = tomllib.loads(original)
    expected.update(cli_auth_credentials_store="file", model_reasoning_effort="low")
    expected["features"]["plugins"] = False
    if model:
        expected["model"] = model
    if service_tier:
        expected["service_tier"] = service_tier
    assert tomllib.loads(codex_live.isolated_config(source, model=model, service_tier=service_tier)) == expected
    assert source.read_text() == original


def test_isolated_configuration_preserves_toml_tables_arrays_and_scalar_types(tmp_path):
    source = tmp_path / "config.toml"
    original = r'''
"model\u005freasoning_effort" = "high"
"key.with.dots" = "Unicode 中文, control \u007f, quote \", slash \\, newline \n"
count = 4
ratio = 0.25
unlimited = inf
negative = -inf
unknown = nan
timestamp = 2026-11-13T20:00:00.123456+08:00
local_timestamp = 2026-11-13T20:00:00
day = 2026-11-13
clock = 20:00:00.125
matrix = [[1, 2], [3, 4]]
mixed = [1, "text", false, { "quoted.key" = "value" }]
[empty]
[profiles."name.with.dots"]
model_reasoning_effort = "high"
enabled = true
[[entries]]
name = "first"
[[entries]]
name = "second"
'''
    source.write_text(original)
    expected = tomllib.loads(original)
    expected.update(cli_auth_credentials_store="file", model_reasoning_effort="low")
    expected["features"] = {"plugins": False}
    result = tomllib.loads(codex_live.isolated_config(source))
    assert math.isnan(result.pop("unknown")) and math.isnan(expected.pop("unknown"))
    assert result == expected
    assert source.read_text() == original


@pytest.mark.parametrize("host", ["auth.openai.com", "AUTH.OPENAI.COM.", "nested.auth.openai.com"])
def test_authentication_connect_never_reaches_upstream(tmp_path, host):
    # An upstream listener would accept immediately if the guard forwarded it.
    with socket.socket() as upstream:
        upstream.bind(("127.0.0.1", 0))
        upstream.listen()
        upstream.settimeout(.1)
        with codex_live.proxy_server(f"http://127.0.0.1:{upstream.getsockname()[1]}", tmp_path / "audit") as proxy:
            with socket.create_connection(proxy.server_address, timeout=2) as client:
                client.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
                assert b"403" in client.recv(1024)
            with pytest.raises(TimeoutError):
                upstream.accept()
            assert proxy.records == [{"method": "CONNECT", "host": host.lower().rstrip("."),
                                      "port": 443, "outcome": "authentication_blocked"}]


def test_tunnel_forwards_opaque_bytes_and_logs_only_authority(tmp_path):
    with socket.socket() as upstream:
        upstream.bind(("127.0.0.1", 0))
        upstream.listen()
        upstream.settimeout(2)

        def echo():
            connection, _ = upstream.accept()
            with connection:
                headers = _receive_headers(connection)
                assert headers.startswith(b"CONNECT models.example:443 ")
                connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                connection.sendall(connection.recv(1024))

        thread = threading.Thread(target=echo)
        thread.start()
        audit = tmp_path / "audit"
        with codex_live.proxy_server(f"http://127.0.0.1:{upstream.getsockname()[1]}", audit) as proxy:
            with socket.create_connection(proxy.server_address, timeout=2) as client:
                client.sendall(b"CONNECT models.example:443 HTTP/1.1\r\n\r\n")
                headers = _receive_headers(client)
                assert b"200" in headers
                client.sendall(b"opaque-secret-payload")
                assert client.recv(1024) == b"opaque-secret-payload"
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert "opaque-secret" not in audit.read_text()
        assert json.loads(audit.read_text())["host"] == "models.example"


def test_network_failure_stops_further_upstream_dials(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)

        def refuse_first_tunnel():
            connection, _ = listener.accept()
            with connection:
                _receive_headers(connection)
                connection.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")

        thread = threading.Thread(target=refuse_first_tunnel)
        thread.start()
        try:
            address = f"http://127.0.0.1:{listener.getsockname()[1]}"
            with codex_live.proxy_server(address, tmp_path / "audit") as proxy:
                request = b"CONNECT models.example:443 HTTP/1.1\r\n\r\n"
                with socket.create_connection(proxy.server_address, timeout=2) as client:
                    client.sendall(request)
                    assert client.recv(1024) == b""
                assert proxy.summary()["errors"] == 1
                with socket.create_connection(proxy.server_address, timeout=2) as client:
                    try:
                        client.sendall(request)
                    except (BrokenPipeError, ConnectionResetError):
                        pass  # The proxy may already have closed the socket.
                    listener.settimeout(.1)
                    with pytest.raises(TimeoutError):
                        listener.accept()
                assert proxy.summary()["errors"] == 1
        finally:
            thread.join(timeout=3)
            assert not thread.is_alive()


def test_first_audit_error_closes_active_tunnel_and_blocks_an_admitted_handler(tmp_path, monkeypatch):
    hold, reached, resume, retired = (threading.Event() for _ in range(4))
    getaddrinfo = socket.getaddrinfo
    handler = codex_live.AuditProxy.process_request_thread

    def hold_before_dial(host, port, *args, **kwargs):
        if port == upstream_port and hold.is_set():
            reached.set()
            assert resume.wait(3)
        return getaddrinfo(host, port, *args, **kwargs)

    def observe_retirement(self, request, client_address):
        handler(self, request, client_address)
        if client_address == pending_address:
            retired.set()

    monkeypatch.setattr(socket, "getaddrinfo", hold_before_dial)
    monkeypatch.setattr(codex_live.AuditProxy, "process_request_thread", observe_retirement)
    pending_address = None
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        upstream_port = listener.getsockname()[1]
        address = f"http://127.0.0.1:{upstream_port}"
        with codex_live.proxy_server(address, tmp_path / "audit") as proxy:
            with socket.create_connection(proxy.server_address, timeout=2) as active:
                active.sendall(b"CONNECT active.example:443 HTTP/1.1\r\n\r\n")
                upstream, _ = listener.accept()
                with upstream:
                    _receive_headers(upstream)
                    upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    assert b"200" in _receive_headers(active)
                    active.sendall(b"x")
                    assert upstream.recv(1) == b"x"
                    with socket.create_connection(proxy.server_address, timeout=2) as pending:
                        pending_address = pending.getsockname()
                        hold.set()
                        pending.sendall(b"CONNECT pending.example:443 HTTP/1.1\r\n\r\n")
                        try:
                            assert reached.wait(2)
                            with socket.create_connection(proxy.server_address, timeout=2) as blocked:
                                blocked.sendall(b"CONNECT auth.openai.com:443 HTTP/1.1\r\n\r\n")
                                assert b"403" in _receive_headers(blocked)
                            assert active.recv(1) == b""
                            assert upstream.recv(1) == b""
                        finally:
                            resume.set()
                        assert retired.wait(2)
                        listener.settimeout(.1)
                        with pytest.raises(TimeoutError):
                            listener.accept()
                    assert [row["outcome"] for row in proxy.records] == ["forwarded", "authentication_blocked"]


def test_stopped_proxy_blocks_counted_payload_even_before_socket_shutdown(tmp_path, monkeypatch):
    waiting_to_send, release = threading.Event(), threading.Event()
    send = codex_live.AuditProxy.send

    def hold_payload(self, connection, data, *, timeout):
        if data == b"held payload":
            waiting_to_send.set()
            assert release.wait(3)
        return send(self, connection, data, timeout=timeout)

    monkeypatch.setattr(codex_live.AuditProxy, "send", hold_payload)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with codex_live.proxy_server(address, tmp_path / "audit") as proxy:
            with socket.create_connection(proxy.server_address, timeout=2) as client:
                client.sendall(b"CONNECT models.example:443 HTTP/1.1\r\n\r\n")
                upstream, _ = listener.accept()
                with upstream:
                    _receive_headers(upstream)
                    upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    assert b"200" in _receive_headers(client)
                    client.sendall(b"held payload")
                    try:
                        assert waiting_to_send.wait(2)
                        with monkeypatch.context() as deferred:
                            deferred.setattr(proxy, "_shutdown", lambda connections: None)
                            proxy.record("other.example", 443, "proxy_error")
                        assert proxy.byte_counts() == (len(b"held payload"), 0)
                    finally:
                        release.set()
                    assert upstream.recv(64) == b""
    assert proxy.byte_counts() == (len(b"held payload"), 0)


def test_recognized_authentication_is_recorded_before_freeze_after_first_error(tmp_path, monkeypatch):
    recognized, release, freezing, frozen = (threading.Event() for _ in range(4))
    record_locked = codex_live.AuditProxy._record_locked
    block_authentication = codex_live.AuditProxy.block_authentication

    def simulate_prior_first_error(self, host, port, method, client):
        self.record("other.example", 443, "proxy_error", client=client)
        return block_authentication(self, host, port, method, client)

    def hold_record(self, host, port, outcome, method, client):
        if outcome == "authentication_blocked":
            recognized.set()
            assert release.wait(3)
        return record_locked(self, host, port, outcome, method, client)

    monkeypatch.setattr(codex_live.AuditProxy, "block_authentication", simulate_prior_first_error)
    monkeypatch.setattr(codex_live.AuditProxy, "_record_locked", hold_record)
    with codex_live.proxy_server(None, tmp_path / "audit") as proxy:
        def freeze_audit():
            freezing.set()
            proxy.finish_audit()
            frozen.set()

        thread = threading.Thread(target=freeze_audit)
        with socket.create_connection(proxy.server_address, timeout=2) as client:
            client.sendall(b"CONNECT auth.openai.com:443 HTTP/1.1\r\n\r\n")
            assert recognized.wait(2)
            thread.start()
            try:
                assert freezing.wait(2)
                assert not frozen.wait(0.05)
            finally:
                release.set()
                thread.join(timeout=2)
            assert frozen.is_set()
            assert proxy.summary()["authentication_attempts"] == 1
            assert proxy.summary()["stop_reason"] == "proxy_error"
    assert [row["outcome"] for row in proxy.records] == ["proxy_error", "authentication_blocked"]


def test_upstream_falls_back_when_first_address_cannot_make_a_socket(tmp_path, monkeypatch):
    with socket.socket() as listener, codex_live.proxy_server(None, tmp_path / "audit") as proxy:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        address = listener.getsockname()
        with socket.create_connection(proxy.server_address, timeout=2) as client:
            create_socket = socket.socket

            def getaddrinfo(*args, **kwargs):
                return [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", address[1], 0, 0)),
                        (socket.AF_INET, socket.SOCK_STREAM, 0, "", address)]

            def create_supported_socket(family=socket.AF_INET, *args, **kwargs):
                if family == socket.AF_INET6:
                    raise OSError(errno.EAFNOSUPPORT, "IPv6 unsupported")
                return create_socket(family, *args, **kwargs)

            monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
            monkeypatch.setattr(socket, "socket", create_supported_socket)
            client.sendall(f"CONNECT 127.0.0.1:{address[1]} HTTP/1.1\r\n\r\n".encode())
            with listener.accept()[0]:
                assert b"200" in _receive_headers(client)
    assert proxy.summary()["errors"] == 0


def test_slow_upstream_handshake_gets_a_new_read_timeout_after_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_live, "UPSTREAM_TIMEOUT", 1.0)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        upstream_address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with codex_live.proxy_server(upstream_address, tmp_path / "audit") as proxy:
            with socket.create_connection(proxy.server_address, timeout=2) as client:
                client.sendall(b"CONNECT models.example:443 HTTP/1.1\r\n\r\n")
                with listener.accept()[0] as upstream:
                    _receive_headers(upstream)
                    for part in (b"HTTP/1.1 ", b"200 ", b"OK\r\n", b"\r\n"):
                        time.sleep(0.35)
                        upstream.sendall(part)
                    assert b"200" in _receive_headers(client)
    assert proxy.summary()["errors"] == 0


def test_client_backpressure_waits_without_upstream_timeout(tmp_path, monkeypatch):
    sender, receiver = socket.socketpair()
    with sender, receiver, codex_live.proxy_server(None, tmp_path / "audit") as proxy:
        receiver.settimeout(2)
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        buffered = 0
        with pytest.raises(BlockingIOError):
            while True:
                buffered += sender.send(b"a" * 4096, socket.MSG_DONTWAIT)

        wait = codex_live.wait_for_socket
        waits = []

        def release_after_wait(connection, deadline, *, write=False):
            waits.append((deadline, write))
            assert receiver.recv(buffered, socket.MSG_WAITALL) == b"a" * buffered
            wait(connection, deadline, write=write)

        monkeypatch.setattr(codex_live, "wait_for_socket", release_after_wait)
        assert proxy.send(sender, b"resumed", timeout=None)
        assert receiver.recv(7, socket.MSG_WAITALL) == b"resumed"
        assert waits == [(None, True)]


@pytest.mark.parametrize("excess_direction", ["client", "upstream"])
def test_tunnel_budget_counts_both_directions_and_refuses_excess(tmp_path, excess_direction):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        audit = tmp_path / "audit"
        with codex_live.proxy_server(address, audit, max_bytes=5) as proxy:
            with socket.create_connection(proxy.server_address, timeout=2) as client:
                client.sendall(b"CONNECT models.example:443 HTTP/1.1\r\n\r\n")
                upstream, _ = listener.accept()
                with upstream:
                    _receive_headers(upstream)
                    upstream.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    assert b"200" in _receive_headers(client)
                    client.sendall(b"abc")
                    assert upstream.recv(3, socket.MSG_WAITALL) == b"abc"
                    upstream.sendall(b"de")
                    assert client.recv(2, socket.MSG_WAITALL) == b"de"
                    sender = client if excess_direction == "client" else upstream
                    sender.sendall(b"f")
                    assert client.recv(1) == upstream.recv(1) == b""
        summary = proxy.summary()
        assert summary["bytes_from_client"] == 3 + (excess_direction == "client")
        assert summary["bytes_from_upstream"] == 2 + (excess_direction == "upstream")
        assert summary["max_bytes"] == 5
        assert summary["stop_reason"] == "budget_exceeded" and summary["errors"] == 1
        assert [json.loads(line)["outcome"] for line in audit.read_text().splitlines()] == [
            "forwarded", "budget_exceeded",
        ]


@pytest.mark.parametrize("endpoint,outcome", [("client", "client_closed"), ("upstream", "proxy_error"),
                                             ("client_write", "client_closed"), ("upstream_write", "proxy_error")])
def test_established_tunnel_reset_is_attributed_to_its_actual_endpoint(tmp_path, monkeypatch, endpoint, outcome):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        accepted, release, settled = {}, threading.Event(), threading.Event()
        write_phase = threading.Event()
        select = codex_live.select.select

        def ready_for_write(read, write, exceptional, timeout):
            ready = select(read, write, exceptional, timeout)
            if write_phase.is_set() and len(read) == 2:
                # Exercise the legal readiness order which receives one side's
                # data before noticing that the destination peer has closed.
                source, destination = (read[1], read[0]) if endpoint == "client_write" else read
                reset = codex_live.select.poll()
                reset.register(destination, codex_live.select.POLLERR | codex_live.select.POLLHUP)
                assert reset.poll(1500), "The destination socket must have received the reset before the write"
                return select([source], write, exceptional, timeout)
            return ready

        if endpoint.endswith("_write"):
            monkeypatch.setattr(codex_live.select, "select", ready_for_write)

        def upstream():
            connection, _ = listener.accept()
            accepted["socket"] = connection
            with connection:
                _receive_headers(connection)
                connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                connection.sendall(connection.recv(1024))
                if release.wait(3) and endpoint == "client_write":
                    connection.sendall(b"reply")

        record = codex_live.AuditProxy.record

        def observe(self, host, port, result, **kwargs):
            accepting = record(self, host, port, result, **kwargs)
            if result != "forwarded":
                settled.set()
            return accepting

        monkeypatch.setattr(codex_live.AuditProxy, "record", observe)
        thread = threading.Thread(target=upstream)
        thread.start()
        try:
            with codex_live.proxy_server(f"http://127.0.0.1:{listener.getsockname()[1]}", tmp_path / "audit") as proxy:
                with socket.create_connection(proxy.server_address, timeout=2) as client:
                    client.sendall(b"CONNECT models.example:443 HTTP/1.1\r\n\r\n")
                    header = _receive_headers(client)
                    assert b"200" in header
                    client.sendall(b"opaque")
                    assert client.recv(1024) == b"opaque"
                    if endpoint.endswith("_write"):
                        write_phase.set()
                    closing = client if endpoint.startswith("client") else accepted["socket"]
                    closing.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    closing.close()
                    if endpoint == "client_write":
                        release.set()
                    elif endpoint == "upstream_write":
                        client.sendall(b"request")
                    assert settled.wait(2), "The peer reset must reach the original tunnel handler"
                assert proxy.records == [
                    {"method": "CONNECT", "host": "models.example", "port": 443, "outcome": "forwarded"},
                    {"method": "CONNECT", "host": "models.example", "port": 443, "outcome": outcome},
                ]
        finally:
            release.set()
            thread.join(timeout=3)
            assert not thread.is_alive()


@pytest.mark.parametrize("failure", ["upstream_handshake", "client_ack"])
def test_failed_connect_never_counts_as_a_forwarded_or_client_closed_tunnel(tmp_path, monkeypatch, failure):
    arrived, release, settled = threading.Event(), threading.Event(), threading.Event()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)

        def upstream():
            connection, _ = listener.accept()
            with connection:
                _receive_headers(connection)
                arrived.set()
                if release.wait(3) and failure == "client_ack":
                    connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                else:
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))

        record = codex_live.AuditProxy.record

        def observe(self, host, port, outcome, **kwargs):
            accepting = record(self, host, port, outcome, **kwargs)
            if outcome == "proxy_error":
                settled.set()
            return accepting

        monkeypatch.setattr(codex_live.AuditProxy, "record", observe)
        thread = threading.Thread(target=upstream)
        thread.start()
        try:
            with codex_live.proxy_server(f"http://127.0.0.1:{listener.getsockname()[1]}", tmp_path / "audit") as proxy:
                with socket.create_connection(proxy.server_address, timeout=2) as client:
                    client.sendall(b"CONNECT models.example:443 HTTP/1.1\r\n\r\n")
                    assert arrived.wait(2)
                    if failure == "client_ack":
                        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                        client.close()
                    release.set()
                    assert settled.wait(2)
                assert proxy.records == [{"method": "CONNECT", "host": "models.example", "port": 443, "outcome": "proxy_error"}]
        finally:
            release.set()
            thread.join(timeout=3)
            assert not thread.is_alive()


def test_browser_report_rejects_hidden_failures(tmp_path):
    browser = tmp_path / "browser.json"
    browser.write_text(json.dumps({"stats": {"expected": 1, "unexpected": 0, "skipped": 0, "flaky": 0},
                                   "errors": [{"message": "teardown failed"}]}))
    assert not codex_live.accepted(codex_live.browser_summary(browser))


@pytest.mark.parametrize("provider", ["antigravity-cli", "claude-code", "codex"])
def test_codex_browser_isolates_usage_providers(tmp_path, monkeypatch, provider):
    login = tmp_path / "login"
    login.mkdir()
    (login / "auth.json").write_text("selected")
    monkeypatch.setenv("OCTOPUS_E2E_USAGE_PROVIDER", provider)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "other-provider")
    observed = []

    def browser(argv, *, env, log, cwd, proxy):
        observed.append((env.get("OCTOPUS_E2E_USAGE_PROVIDER"), Path(env["CLAUDE_CONFIG_DIR"]).exists(),
                         "ANTHROPIC_AUTH_TOKEN" in env, "codex-app-server.spec.ts" in argv))
        proxy.record("models.example", 443, "forwarded")
        Path(env["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps({
            "stats": {"expected": 1, "unexpected": 0, "skipped": 0, "flaky": 0}, "errors": [],
        }))
        return 0

    monkeypatch.setattr(codex_live, "execute", browser)
    args = SimpleNamespace(codex_home=str(login), output=str(tmp_path / "evidence"), model=None,
                           service_tier=None, upstream_proxy=None, suite="browser", pytest_target=None)
    assert codex_live.run(args) == 0
    assert observed == [("codex" if provider == "codex" else None, False, False, True)]


@pytest.mark.parametrize("failure", [
    "none", "client_closed", "only_client_closed", "source_changed", "all_skipped", "auth_attempt",
    "late_audit_error", "no_network", "command_failed", "summary_output_closed", "lost_audit",
])
@pytest.mark.usefixtures("clean_pytest_selection")
def test_runner_applies_hard_success_conditions_and_preserves_evidence(tmp_path, monkeypatch, capsys, failure, live_checkout):
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "ambient-test-login")
    source = tmp_path / "source"
    source.mkdir()
    (source / "auth.json").write_text("stand-in-login")
    (source / "config.toml").write_text('cli_auth_credentials_store="auto"\n')
    execute = codex_live.execute

    def no_child(*args, **kwargs):
        pytest.fail("A latched audit failure must prevent launching the browser")

    (live_checkout / "tests/test_live.py").write_text(
        'import pytest\n@pytest.mark.real\n@pytest.mark.real_codex\ndef test_live():\n'
        + ('    pytest.skip()\n' if failure == "all_skipped" else '    pass\n')
    )

    def stand_in(argv, *, env, log, cwd, proxy):
        if "pytest" not in argv:
            monkeypatch.setattr(codex_live.subprocess, "Popen", no_child)
            if failure == "late_audit_error":
                proxy.record("models.example", 443, "proxy_error")
            return execute(argv, env=env, log=log, cwd=cwd, proxy=proxy)
        assert "pytest" in argv and "-x" in argv
        home = codex_live.Path(env["CODEX_HOME"])
        assert "CODEX_ACCESS_TOKEN" not in env
        assert (home / "auth.json").resolve() == source / "auth.json"
        assert tomllib.loads((home / "config.toml").read_text())["cli_auth_credentials_store"] == "file"
        assert env["HTTPS_PROXY"] == env["https_proxy"]
        assert execute(argv, env=env, log=log, cwd=cwd, proxy=proxy) == 0
        if failure == "source_changed":
            (source / "auth.json").write_text("changed-by-child")
        if failure not in ("no_network", "only_client_closed"):
            if failure == "auth_attempt":
                proxy.record("auth.openai.com", 443, "authentication_blocked")
            else:
                proxy.record("models.example", 443, "forwarded")
        if failure in ("client_closed", "only_client_closed"):
            proxy.record("models.example", 443, "client_closed")
        if failure == "lost_audit":
            proxy.audit.unlink()
        return 1 if failure == "command_failed" else 0

    monkeypatch.setattr(codex_live, "execute", stand_in)
    args = SimpleNamespace(codex_home=str(source), output=str(tmp_path / "evidence"), model=None,
                           service_tier=None, upstream_proxy=None,
                           suite="all" if failure in ("auth_attempt", "late_audit_error") else "pytest", pytest_target=None)
    passed = failure in ("none", "client_closed", "summary_output_closed")
    if failure == "summary_output_closed":
        def broken_summary(message, **kwargs):
            if message.startswith("Codex tunnel usage (run)"):
                raise BrokenPipeError("output closed")

        monkeypatch.setattr(codex_live, "print", broken_summary, raising=False)
        with pytest.raises(BrokenPipeError):
            codex_live.run(args)
    else:
        assert codex_live.run(args) == (0 if passed else 1)
        terminal = capsys.readouterr().out
        outcome = "passed" if passed else "failed"
        assert f"Codex live {outcome}" in terminal
        assert str(tmp_path / "evidence/result.json") in terminal
        assert '"execution"' not in terminal and str(source) not in terminal
    result = json.loads((tmp_path / "evidence/result.json").read_text())
    assert result["passed"] is passed
    assert result["selected_login_unchanged"] is (failure != "source_changed")
    assert (tmp_path / "evidence/pytest.log").is_file()
    assert "Codex tunnel usage (pytest)" in (tmp_path / "evidence/pytest.log").read_text()
    assert set(result["execution"]) == ({"pytest", "browser"} if failure == "late_audit_error" else {"pytest"})
    if failure == "none":
        assert (source / "auth.json").read_text() == "stand-in-login"
    if failure == "auth_attempt":
        assert result["network"]["stop_reason"] == "authentication_blocked"
    if failure == "late_audit_error":
        assert result["network"]["stop_reason"] == "proxy_error"
        assert result["execution"]["browser"]["dispatched"] is False


def test_existing_evidence_directory_is_not_reused(tmp_path):
    (tmp_path / "auth.json").write_text("stand-in")
    with pytest.raises(FileExistsError):
        codex_live.run(SimpleNamespace(codex_home=str(tmp_path), output=str(tmp_path)))


@pytest.fixture
def live_checkout(tmp_path, monkeypatch, clean_pytest_selection, _hermetic_execution_boundary):
    source = tmp_path / "login"
    source.mkdir()
    (source / "auth.json").write_text("stand-in")
    (source / "codex").symlink_to(sys.executable)
    _hermetic_execution_boundary.allow_fake_executable(source / "codex")
    monkeypatch.setenv("PATH", str(source) + os.pathsep + os.environ["PATH"])
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".venv").symlink_to(codex_live.ROOT / ".venv", target_is_directory=True)
    (checkout / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["real", "real_codex", "codex_bin", "real_claude", "knowledge_eval", "wiki_perf"]\n'
    )
    (checkout / "conftest.py").write_text(
        'def pytest_addoption(parser):\n    parser.addoption("--run-real", action="store_true")\n'
    )
    (checkout / "tests").mkdir()
    (checkout / "scripts").symlink_to(codex_live.ROOT / "scripts", target_is_directory=True)
    monkeypatch.setattr(codex_live, "ROOT", checkout)
    return checkout


@pytest.fixture(scope="module")
def cli_builds(tmp_path_factory):
    """Compile two offline version probes once, using the project's Bun toolchain."""
    root = tmp_path_factory.mktemp("live-cli")
    builds = {}
    for version in ("0.177.4", "0.174.0"):
        source = root / "version.js"
        source.write_text(f'console.log("codex-cli {version}")\n')
        builds[version] = root / f"codex-{version}"
        subprocess.run(["bun", "build", "--compile", source, "--outfile", builds[version]], cwd=root, check=True)
    return builds


@pytest.fixture
def matrix(live_checkout, tmp_path, monkeypatch, cli_builds):
    """Both real CLI entry points, with a local provider and audit boundary."""
    root = live_checkout
    scripts = root / "scripts"
    source = scripts.resolve()
    scripts.unlink()
    shutil.copytree(source, scripts, ignore=shutil.ignore_patterns("__pycache__"))
    (root / "web").mkdir()
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "baseline"], cwd=root, check=True)
    login = tmp_path / "login"
    binary = login / "codex"
    binary.unlink()
    binary.symlink_to(cli_builds["0.177.4"])
    monkeypatch.setenv("CODEX_HOME", str(login))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OCTOPUS_CODEX_APP_SERVER_BINARY", raising=False)
    (root / "tests/test_live.py").write_text(f"""
import pytest, subprocess
from pathlib import Path
@pytest.mark.real
@pytest.mark.real_codex
@pytest.mark.parametrize("i", range(20))
def test_live(i):
    assert subprocess.check_output(["codex", "--version"]).startswith(b"codex-cli ")
    assert i != 17 or not Path({str(tmp_path / 'fail')!r}).exists()
""")
    entry = tmp_path / "live.py"
    entry.write_text(f"""
import sys, json
from pathlib import Path
sys.path.insert(0, {str(Path(codex_live.__file__).parents[1])!r})
from scripts import codex_live
codex_live.ROOT = Path({str(root)!r})
execute = codex_live.execute
mode = Path({str(tmp_path / 'browser-mode')!r})
fault = mode.read_text() if mode.exists() else "test"
def rotate():
    source = Path({str(tmp_path / 'login/auth.json')!r})
    login = json.loads(source.read_bytes())
    login["tokens"]["access_token"] = "fixture-replacement"
    source.write_text(json.dumps(login))
if fault == "between" and "browser" in sys.argv:
    rotate()
def controlled(argv, **kwargs):
    if "pytest" not in argv:
        if fault == "login-change":
            rotate()
        if fault == "blocked":
            kwargs["proxy"].record("browser.example", 443, "proxy_error")
            return execute([sys.executable, "-c", "raise AssertionError"], **kwargs)
        if fault == "wait-error":
            from unittest.mock import patch
            with patch.object(codex_live.GateChildren, "wait", side_effect=OSError("browser wait failed")):
                return execute([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
        if fault != "silent":
            kwargs["proxy"].record("browser.example", 443, "forwarded")
        if fault != "missing":
            Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(
                {{"stats": {{"expected": 1, "unexpected": int(fault == "test"), "skipped": 0, "flaky": 0}}, "errors": []}}))
        code = execute([sys.executable, "-c", "raise SystemExit(%d)" % int(fault == "test")], **kwargs)
        if fault == "unknown-retirement":
            kwargs["proxy"].owner.retirement_confirmed = False
        if fault == "proxy":
            kwargs["proxy"].record("browser.example", 443, "proxy_error")
        if fault == "append":
            from unittest.mock import patch
            with patch.object(Path, "open", side_effect=OSError("cannot append")):
                kwargs["proxy"].record("browser.example", 443, "forwarded")
        return code
    elif not Path({str(tmp_path / 'no-network')!r}).exists():
        kwargs["proxy"].record("models.example", 443, "forwarded")
    return execute(argv, **kwargs)
codex_live.execute = controlled
raise SystemExit(codex_live.main())
""")
    driver = scripts / "codex_live.py"
    driver.write_text(driver.read_text().replace("    raise SystemExit(main())",
                      f"    import runpy\n    runpy.run_path({str(entry)!r})"))
    return entry


def run_matrix(entry, name, *, joint=False, nodes=(), expected=0, suite="pytest", browser=True):
    output = entry.parent / name
    root = entry.parent / "checkout"
    if joint:
        command = ["./scripts/check.sh", "--release", "--gate", "codex-live-pytest",
                   *(["--gate", "codex-live-browser"] if browser else []), "--output", str(output),
                   *(f"--codex-live-target={node}" for node in nodes)]
    else:
        command = [sys.executable, str(entry), "--output", str(output), "--suite", suite,
                   *(f"--pytest-target={node}" for node in nodes)]
    assert subprocess.run(command, cwd=root if joint else entry.parent).returncode == expected
    return output / "results.json"


def coverage(*paths, passed=False):
    process = subprocess.run([sys.executable, "-B", "-m", "scripts.codex_live_evidence", *paths],
                             cwd=Path(codex_live.__file__).parents[1], capture_output=True, text=True)
    assert process.returncode == int(not passed), (process.stdout, process.stderr)
    return json.loads(process.stdout)


@pytest.mark.parametrize("joint_first", [True, False])
def test_rebuild_live_coverage_across_entries(tmp_path, matrix, monkeypatch, joint_first):
    auth = tmp_path / "login/auth.json"
    tokens = {"login_owner_id": "fixture", "account_id": "one", "access_token": "old"}
    auth.write_text(json.dumps({"tokens": tokens}))
    failure = tmp_path / "fail"
    failure.touch()
    first = run_matrix(matrix, "first", joint=joint_first, expected=1)
    nodes = [f"tests/test_live.py::test_live[{i}]" for i in range(20)]
    saved = first.read_bytes()
    original = json.loads(saved)["gates"][0]
    assert original["live_nodes"] == {"passed": nodes[:17], "failed": nodes[17:18],
                                     "skipped": [], "unexecuted": nodes[18:]}
    partial = coverage(first)
    assert partial["missing"] == nodes[17:] and partial["reused"] == nodes[:17]
    failure.unlink()
    auth.write_text(json.dumps({"tokens": {**tokens, "access_token": "refreshed"}}))
    monkeypatch.setenv("HTTPS_PROXY", "http://localhost:8042")
    second = run_matrix(matrix, "second", joint=not joint_first, nodes=nodes[17:], expected=int(not joint_first))
    combined = coverage(first, second, passed=True)
    assert combined["passed"] and combined["missing"] == []
    assert combined["reused"] == nodes[:17] and combined["supplemented"] == nodes[17:]
    assert combined["sources"] == {node: str(first if i < 17 else second) for i, node in enumerate(nodes)}
    assert first.read_bytes() == saved
    assert coverage(first, second, second)["rejected"]


def test_direct_all_settles_pytest_separately_from_browser(tmp_path, matrix):
    output = tmp_path / "all"
    assert subprocess.run([sys.executable, matrix, "--output", output], cwd=tmp_path).returncode == 1
    result = json.loads((output / "result.json").read_text())
    assert result["suites"]["browser"]["failed"] == 1
    assert result["suites"]["pytest"]["passed"] == 20
    receipt = json.loads((output / "results.json").read_bytes())
    live, browser = receipt["gates"]
    assert receipt["exit_code"] == 1 and receipt["inputs_changed"] is False
    assert live["status"] == "passed" and browser["status"] == "failed"
    assert live["retired"] is True and live["live_files"]["pytest.xml"]
    binary = tmp_path / "login/codex"
    cli = live["executables"]["codex"]
    assert cli["path"] == str(binary) and cli["resolved"] == str(binary.resolve())
    assert cli["version"] == "0.177.4" and cli["sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()
    assert coverage(output / "results.json", passed=True)["runs"][0]["browser"] == "failed"


def test_browser_cannot_supply_missing_pytest_tunnel(tmp_path, matrix):
    (tmp_path / "no-network").touch()
    path = run_matrix(matrix, "no-tunnel", suite="all", expected=1)
    assert coverage(path)["rejected"]
    assert "browser" not in json.loads(path.with_name("result.json").read_bytes())["execution"]


@pytest.mark.parametrize("joint", [False, True])
def test_sealed_pytest_survives_browser_dispatch_block(tmp_path, matrix, joint):
    (tmp_path / "browser-mode").write_text("blocked")
    path = run_matrix(matrix, "blocked", suite="all", expected=1, joint=joint)
    receipt = json.loads(path.read_bytes())
    browser = receipt["gates"][1]
    assert receipt["exit_code"] == 1 and browser["status"] == ("failed" if joint else "not-run")
    assert coverage(path, passed=True)["runs"][0]["browser"] == "not-run"
    details = json.loads(Path(browser["report"]).read_bytes())
    assert details["execution"]["browser"]["dispatched"] is False
    assert details["network"]["stop_reason"] == "proxy_error"


@pytest.mark.parametrize("part", ["prefix", "suffix"])
def test_direct_rechecks_sealed_audit_at_commit(tmp_path, matrix, part):
    (tmp_path / "browser-mode").write_text("blocked")
    matrix.write_text(matrix.read_text().replace("raise SystemExit(codex_live.main())", f"""
import os
sync = os.fsync
def change_audit(fd):
    sync(fd)
    proposal = Path("/proc/self/fd", str(fd)).resolve()
    if proposal.name.startswith(".results-"):
        os.fsync = sync
        audit = proposal.with_name("network.jsonl")
        if {part!r} == "prefix":
            audit.write_bytes(audit.read_bytes().replace(b"models.example", b"edited.example"))
        else:
            with audit.open("ab") as stream:
                stream.write(b"partial browser append")
os.fsync = change_audit
raise SystemExit(codex_live.main())
"""))
    path = run_matrix(matrix, "sealed", suite="all", expected=1)
    receipt = json.loads(path.read_bytes())
    live, browser = receipt["gates"]
    assert browser["status"] == "not-run" and live["returncode"] == 0
    audit = path.with_name("network.jsonl").read_bytes()
    if part == "prefix":
        assert b"edited.example" in audit
        assert live["status"] == "failed" and live["rerun"] == {"scope": "full"}
        assert "audit" in live["evidence_error"] and "audit" in coverage(path)["rejected"][0]["reason"]
    else:
        assert audit.endswith(b"partial browser append")
        assert live["status"] == "passed" and live["rerun"] is None
        assert coverage(path, passed=True)["runs"][0]["browser"] == "not-run"


def test_dispatched_browser_requires_retirement(tmp_path, matrix):
    (tmp_path / "browser-mode").write_text("unknown-retirement")
    path = run_matrix(matrix, "unsettled", suite="all", expected=1)
    assert "browser retirement" in coverage(path)["rejected"][0]["reason"]


@pytest.mark.parametrize("joint", [True, False])
def test_browser_wait_error_keeps_observed_dispatch_and_exit(tmp_path, matrix, joint):
    (tmp_path / "browser-mode").write_text("wait-error")
    path = run_matrix(matrix, "wait-error", joint=joint, suite="all", expected=1)
    browser = json.loads(path.read_bytes())["gates"][1]
    report = Path(browser["report"])
    observed = json.loads(report.read_bytes())["execution"]["browser"]
    assert browser["status"] == "failed" and observed["dispatched"] is True
    assert browser["retired"] is True and observed["retired"] is True
    assert type(observed["exit_code"]) is int
    if joint:
        assert browser["returncode"] == 1 and browser["execution_error"] is None
        assert browser["browser_files"]["result.json"] == hashlib.sha256(report.read_bytes()).hexdigest()
        inner = browser["browser_execution"]
        assert inner["dispatched"] is True and inner["retired"] is True
        assert inner["exit_code"] == observed["exit_code"] and "browser wait failed" in inner["execution_error"]
    else:
        assert browser["returncode"] == observed["exit_code"]
        assert "browser wait failed" in browser["execution_error"]
    assert "browser wait failed" in coverage(path)["rejected"][0]["reason"]


@pytest.mark.parametrize("when", ["between", "login-change"])
def test_joint_browser_detects_same_account_change_during_execution(tmp_path, matrix, when):
    auth = tmp_path / "login/auth.json"
    auth.write_text(json.dumps({"tokens": {"login_owner_id": "fixture", "account_id": "one", "access_token": "old"}}))
    before = codex_live.selected_login(auth)
    (tmp_path / "browser-mode").write_text(when)
    path = run_matrix(matrix, when, joint=True, expected=1)
    assert before == codex_live.selected_login(auth)
    receipt = json.loads(path.read_bytes())
    live, browser = receipt["gates"]
    assert "fixture-replacement" in auth.read_text() and "fixture-replacement" not in path.read_text()
    for gate in (live, browser):
        native = json.loads(Path(gate["report"]).read_bytes())
        assert native["selected_login_unchanged"] is (gate is live or when == "between")
        if when == "between":
            assert gate["returncode"] == 0
    assert receipt["codex_login_unchanged"] is False
    assert receipt["inputs_changed"] is True and live["rerun"] == {"scope": "full"}
    assert "inputs changed" in coverage(path)["rejected"][0]["reason"]


def test_missing_login_does_not_block_independent_gate(tmp_path, matrix, monkeypatch):
    from scripts import check_runner

    root = tmp_path / "checkout"
    output = tmp_path / "release"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "deleted"))
    gates = [g for g in check_runner.release_gates(root, supervisor=False, codex_full=True)
             if g.report == "codex-live"]
    gates.append(check_runner.Gate("independent", "independent", (sys.executable, "-c", "print('ran')"),
                                   root, "offline"))
    assert check_runner.run_checks(root, gates, output) == 1
    path = output / "results.json"
    receipt = json.loads(path.read_bytes())
    live, browser, independent = receipt["gates"]
    assert independent["status"] == "passed" and independent["returncode"] == 0
    assert (output / "independent.log").read_text().strip() == "ran"
    assert receipt["state"] == "complete" and receipt["inputs_changed"] is None
    for gate in (live, browser):
        assert gate["status"] == "failed" and gate["returncode"] is None
        assert "login" in gate["evidence_error"] and "deleted" in gate["evidence_error"]
    assert live["rerun"] == {"scope": "full"}
    assert "login" in coverage(path)["rejected"][0]["reason"]


def test_joint_browser_selection_requires_wrapper_proof(tmp_path, matrix):
    without = run_matrix(matrix, "pytest-only", joint=True, browser=False)
    assert coverage(without, passed=True)["runs"][0]["browser"] == "not-selected"
    incomplete = json.loads(without.read_bytes())
    assert incomplete.pop("codex_login_unchanged") is True
    incomplete["live_receipt_sha256"] = receipt_digest(incomplete)
    without.write_text(json.dumps(incomplete))
    assert "login" in read_coverage([without])["rejected"][0]["reason"]
    path = run_matrix(matrix, "both", joint=True, expected=1)
    receipt = json.loads(path.read_bytes())
    browser = receipt["gates"][1]
    browser.update(status="not-run", returncode=None)
    del browser["browser_execution"], browser["browser_files"]
    receipt["live_receipt_sha256"] = receipt_digest(receipt)
    path.write_text(json.dumps(receipt))
    assert read_coverage([path])["rejected"]
    receipt["gates"].pop()
    receipt.update(success=True, exit_code=0)
    receipt["live_receipt_sha256"] = receipt_digest(receipt)
    path.write_text(json.dumps(receipt))
    assert read_coverage([path])["rejected"]


def test_joint_browser_failure_rechecks_supervision_before_reuse(tmp_path, matrix):
    path = run_matrix(matrix, "assertion", joint=True, expected=1)
    receipt = json.loads(path.read_bytes())
    browser = receipt["gates"][1]
    assert browser["returncode"] == 1 and browser["status"] == "failed"
    assert coverage(path, passed=True)["runs"][0]["browser"] == "failed"
    report = Path(browser["report"])
    content = report.read_bytes()
    for field, value in (("live_inputs_changed", True), ("selected_login_unchanged", False),
                         ("selected_login_unchanged", None)):
        details = json.loads(content)
        if value is None:
            del details[field]
        else:
            details[field] = value
        report.write_text(json.dumps(details))
        altered = copy.deepcopy(receipt)
        altered["gates"][1]["browser_files"]["result.json"] = hashlib.sha256(report.read_bytes()).hexdigest()
        altered["live_receipt_sha256"] = receipt_digest(altered)
        path.write_text(json.dumps(altered))
        assert read_coverage([path])["rejected"], field
    path.write_text(json.dumps(receipt))
    report.unlink()
    assert read_coverage([path])["rejected"]
    report.write_bytes(content + b" ")
    assert read_coverage([path])["rejected"]
    report.write_bytes(content)
    assert browser["browser_execution"]["execution_error"] is None
    for field, value in (("status", "not-run"), ("retired", False), ("returncode", 0),
                         ("execution_error", "wrapper failed")):
        altered = copy.deepcopy(receipt)
        altered["gates"][1][field] = value
        altered["live_receipt_sha256"] = receipt_digest(altered)
        path.write_text(json.dumps(altered))
        assert read_coverage([path])["rejected"], field
    for field, value in (("exit_code", None), ("retired", False), ("dispatched", False),
                         ("execution_error", "supervision failed")):
        altered = copy.deepcopy(receipt)
        altered["gates"][1]["browser_execution"][field] = value
        altered["live_receipt_sha256"] = receipt_digest(altered)
        path.write_text(json.dumps(altered))
        assert read_coverage([path])["rejected"], field


def test_browser_exit_is_required_even_when_receipt_hashes_agree(tmp_path, matrix):
    path = run_matrix(matrix, "browser", suite="all", expected=1)
    report = path.with_name("result.json")
    receipt = json.loads(path.read_bytes())
    details = json.loads(report.read_bytes())
    for value in (None, False, "missing"):
        if value == "missing":
            del details["execution"]["browser"]["exit_code"]
            value = None
        else:
            details["execution"]["browser"]["exit_code"] = value
        report.write_text(json.dumps(details))
        live, browser = receipt["gates"]
        browser["returncode"] = value
        live["live_files"]["result.json"] = hashlib.sha256(report.read_bytes()).hexdigest()
        receipt["live_receipt_sha256"] = receipt_digest(receipt)
        path.write_text(json.dumps(receipt))
        assert "browser exit" in read_coverage([path])["rejected"][0]["reason"]


@pytest.mark.parametrize("mode", ["silent", "missing", "proxy", "append", "ok", "joint"])
def test_browser_evidence_is_independent_of_pytest(tmp_path, matrix, mode):
    (tmp_path / "browser-mode").write_text(mode)
    success = mode in {"ok", "joint"}
    receipt = run_matrix(matrix, "both", joint=mode == "joint", suite="all", expected=int(not success))
    run, = coverage(receipt, passed=True)["runs"]
    assert run["browser"] == ("passed" if success else "failed")
    if mode == "append":
        network = json.loads(receipt.with_name("result.json").read_bytes())["network"]
        assert network["stop_reason"] == "audit_write_error" and "sha256" not in network
        audit = receipt.with_name("network.jsonl")
        audit.write_bytes(audit.read_bytes().replace(b"models.example", b"altered.example"))
        assert coverage(receipt)["rejected"]
    if success:
        browser = Path(json.loads(receipt.read_bytes())["gates"][1]["report"]).with_name("browser.json")
        audit = browser.with_name("network.jsonl")
        original = audit.read_bytes()
        audit.write_bytes(original.replace(b"browser.example", b"other.example"))
        assert coverage(receipt, passed=True)["runs"][0]["browser"] == "unverified"
        audit.write_bytes(original)
        browser.write_bytes(browser.read_bytes() + b" ")
        assert coverage(receipt, passed=True)["runs"][0]["browser"] == "unverified"
        browser.unlink()
        assert coverage(receipt, passed=True)["runs"][0]["browser"] == "unverified"


def test_collection_cannot_replace_selected_cli(tmp_path, matrix):
    root = tmp_path / "checkout"
    alternate = tmp_path / "other-bin"
    alternate.mkdir()
    (alternate / "codex").write_text("#!/bin/sh\necho codex-cli 0.174.0\n")
    (alternate / "codex").chmod(0o700)
    (root / "tests/test_extra.py").write_text(
        f'import os\nos.environ["PATH"] = {str(alternate)!r} + os.pathsep + os.environ["PATH"]\n')
    case = root / "tests/test_live.py"
    case.write_text(case.read_text().replace('.startswith(b"codex-cli ")', '.strip() == b"codex-cli 0.177.4"'))
    receipt = run_matrix(matrix, "collection")
    assert coverage(receipt, passed=True)["passed"]


def test_direct_live_rejects_output_inside_sources_before_launch(tmp_path, matrix):
    output = tmp_path / "checkout/new-reports"
    assert subprocess.run([sys.executable, matrix, "--output", output], cwd=tmp_path).returncode != 0
    assert not output.exists()


def test_direct_live_does_not_import_host_bytecode(tmp_path, matrix, monkeypatch):
    import py_compile

    root = tmp_path / "checkout"
    stale = tmp_path / "stale"
    source = root / "helper.py"
    source.write_text("value = False\n")
    py_compile.compile(str(source), cfile=str(stale / source.parent.relative_to("/") / f"helper.{sys.implementation.cache_tag}.pyc"),
                       invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH, doraise=True)
    source.write_text("value = True\n")
    (root / "tests/test_live.py").write_text(
        'import helper, pytest\n@pytest.mark.real\n@pytest.mark.real_codex\ndef test_live(): assert helper.value\n')
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(stale))
    assert coverage(run_matrix(matrix, "fresh"), passed=True)["passed"]


@pytest.mark.parametrize(("edited", "pytest_exit"), [
    ("source", 0), ("source", 1), ("cli", 0), ("catalog", 0), ("login", 0), ("login", 1),
])
def test_direct_input_change_during_receipt_sync(tmp_path, matrix, cli_builds, edited, pytest_exit):
    if pytest_exit:
        (tmp_path / "fail").touch()
    auth = tmp_path / "login/auth.json"
    auth.write_text(json.dumps({"tokens": {"login_owner_id": "fixture", "account_id": "one", "access_token": "old"}}))
    before = codex_live.selected_login(auth)
    matrix.write_text(matrix.read_text().replace("raise SystemExit(codex_live.main())", f"""
import os
sync = os.fsync
def edit_at_sync(fd):
    sync(fd)
    if Path("/proc/self/fd", str(fd)).resolve().name.startswith(".results-"):
        os.fsync = sync
        login = Path({str(tmp_path / "login")!r})
        if {edited!r} == "source":
            with (codex_live.ROOT / "tests/test_live.py").open("a") as file:
                file.write("# changed")
        elif {edited!r} == "cli":
            (login / "codex").unlink()
            (login / "codex").symlink_to({str(cli_builds["0.174.0"])!r})
        elif {edited!r} == "catalog":
            (login / "models_cache.json").write_text("[]")
        else:
            rotate()
os.fsync = edit_at_sync
raise SystemExit(codex_live.main())
"""))
    path = run_matrix(matrix, "during-sync", expected=1)
    assert ("fixture-replacement" in auth.read_text()) is (edited == "login")
    assert before == codex_live.selected_login(auth)
    receipt = json.loads(path.read_bytes())
    assert receipt["inputs_changed"] is True and receipt["codex_login_unchanged"] is (edited != "login")
    assert receipt["exit_code"] == 1 and receipt["success"] is False
    live, = receipt["gates"]
    assert live["status"] == "failed" and live["returncode"] == pytest_exit and live["retired"] is True
    assert live["rerun"] == {"scope": "full"}
    result = coverage(path)
    assert "inputs changed" in result["rejected"][0]["reason"] and result["reused"] == []


@pytest.mark.parametrize("edited", [
    "checkout/tests/test_live.py", "login/config.toml", "cli", "priority", "same-file", "catalog",
])
def test_direct_live_rechecks_source_after_final_environment_probe(tmp_path, matrix, cli_builds, edited):
    if edited == "same-file":
        binary = tmp_path / "login/codex"
        binary.unlink()
        shutil.copy2(cli_builds["0.177.4"], binary)
    matrix.write_text(matrix.read_text().replace("raise SystemExit(codex_live.main())", f"""
from scripts import check_runner
probe = check_runner.inspect_environment
def edit_during_final_probe(*args, **kwargs):
    if Path(sys.argv[sys.argv.index("--output")+1], "result.json").is_file():
        binary = Path({str(tmp_path / "login/codex")!r})
        if {edited!r} == "cli":
            binary.unlink()
            binary.symlink_to({str(cli_builds["0.174.0"])!r})
        elif {edited!r} == "priority":
            alternate = Path.home() / ".local/bin/codex"
            alternate.parent.mkdir(parents=True, exist_ok=True)
            alternate.symlink_to({str(cli_builds["0.174.0"])!r})
        elif {edited!r} == "same-file":
            with binary.open("ab") as file:
                file.write(b"changed payload")
        elif {edited!r} == "catalog":
            binary.with_name("models_cache.json").write_text("[]")
        else:
            with Path({str(tmp_path / edited)!r}).open("a") as file:
                file.write("# changed")
    return probe(*args, **kwargs)
check_runner.inspect_environment = edit_during_final_probe
raise SystemExit(codex_live.main())
"""))
    receipt = run_matrix(matrix, "changed", expected=1)
    details = json.loads(receipt.read_bytes())
    assert details["inputs_changed"] is True
    assert "inputs changed" in coverage(receipt)["rejected"][0]["reason"]
    assert details["gates"][0]["status"] == "failed" and details["gates"][0]["returncode"] == 0
    assert details["codex_login_unchanged"] is (edited != "login/config.toml")


def test_joint_cli_replaced_during_final_probe(tmp_path, matrix, monkeypatch, cli_builds, _hermetic_execution_boundary):
    from scripts import check_runner

    root = tmp_path / "checkout"
    output = tmp_path / "joint"
    probe = check_runner.inspect_environment
    binary = tmp_path / "login/codex"
    for executable in cli_builds.values():
        _hermetic_execution_boundary.allow_fake_executable(executable)

    def replace_during_probe(*args, **kwargs):
        ready = any(json.loads(p.read_bytes()).get("codex_login_unchanged") for p in output.glob(".results-*"))
        if ready and binary.resolve() == cli_builds["0.177.4"]:
            binary.unlink()
            binary.symlink_to(cli_builds["0.174.0"])
        return probe(*args, **kwargs)

    monkeypatch.setattr(check_runner, "inspect_environment", replace_during_probe)
    gates = [g for g in check_runner.release_gates(root, supervisor=False, codex_full=True)
             if g.id == "codex-live-pytest"]
    assert check_runner.run_checks(root, gates, output, cold=True, publish_ledger=True) == 1
    assert binary.resolve() == cli_builds["0.174.0"]
    path = output / "results.json"
    receipt = json.loads(path.read_bytes())
    assert receipt["inputs_changed"] is True and receipt["gates"][0]["returncode"] == 0
    assert "inputs changed" in coverage(path)["rejected"][0]["reason"]


def test_unverified_dispatch_wrapper_cannot_supply_cli_identity(tmp_path, matrix):
    binary = tmp_path / "login/codex"
    other = tmp_path / "payload"
    binary.rename(other)
    binary.write_text(f'#!/bin/sh\nexec "{other}" "$@"\n')
    binary.chmod(0o700)
    receipt = run_matrix(matrix, "wrapper", expected=1)
    assert coverage(receipt)["rejected"]


def test_supplements_require_the_same_cli_content_and_remaining_scope(tmp_path, matrix, cli_builds):
    binary = tmp_path / "login/codex"
    binary.unlink()
    shutil.copy2(cli_builds["0.177.4"], binary)
    (tmp_path / "fail").touch()
    original = run_matrix(matrix, "original", expected=1)
    (tmp_path / "fail").unlink()
    targets = [f"tests/test_live.py::test_live[{i}]" for i in range(17, 20)]
    managed = tmp_path / ".local/bin/codex"
    managed.parent.mkdir(parents=True)
    managed.symlink_to(cli_builds["0.174.0"])
    other = run_matrix(matrix, "other", joint=True, nodes=targets, expected=1)
    cli = json.loads(other.read_bytes())["gates"][0]["executables"]["codex"]
    assert cli["path"] == str(managed) and cli["version"] == "0.174.0"
    assert "executables" in coverage(original, other)["rejected"][0]["reason"]
    managed.unlink()
    size = binary.stat().st_size
    with binary.open("ab") as stream:
        stream.write(b"// revision\n")
    replaced = run_matrix(matrix, "replaced", nodes=targets)
    assert (json.loads(original.read_bytes())["gates"][0]["live_inputs_sha256"]
            != json.loads(replaced.read_bytes())["gates"][0]["live_inputs_sha256"])
    assert "executables" in coverage(original, replaced)["rejected"][0]["reason"]
    with binary.open("rb+") as stream:
        stream.truncate(size)
    short = run_matrix(matrix, "short", nodes=targets[:2])
    assert coverage(original, short)["missing"] == targets[2:]
    wide = run_matrix(matrix, "wide", nodes=["tests/test_live.py"])
    assert coverage(original, wide)["rejected"]
    source = tmp_path / "checkout/tests/test_live.py"
    source.write_text(source.read_text() + "\n")
    drift = run_matrix(matrix, "drift", nodes=targets)
    assert coverage(original, drift)["rerun"] == {"scope": "full"}


def test_node_launcher_cannot_certify_an_unused_package_binary(tmp_path, matrix, cli_builds):
    binary = tmp_path / "login/codex"
    binary.unlink()
    launcher = binary.parent / "package/bin/codex.js"
    decoy = binary.parent / "package/vendor/linux/codex/codex"
    launcher.parent.mkdir(parents=True)
    decoy.parent.mkdir(parents=True)
    decoy.symlink_to(sys.executable)
    launcher.write_text(
        '#!/usr/bin/env node\n'
        f'require("node:child_process").execFileSync({json.dumps(str(cli_builds["0.177.4"]))}, '
        '["--version"], {stdio: "inherit"})\n')
    launcher.chmod(0o700)
    binary.symlink_to(launcher)
    receipt = run_matrix(matrix, "node", expected=1)
    assert "Unverified Codex executable identity" in receipt.with_name("pytest.log").read_text()
    assert coverage(receipt)["rejected"]


def native_matrix(tmp_path):
    test = tmp_path / "checkout/tests/test_live.py"
    test.write_text("import os\n" + test.read_text().replace(
        "@pytest.mark.real_codex", "@pytest.mark.real_codex\n@pytest.mark.native_codex"
    ).replace('["codex",', '[os.environ["OCTOPUS_CODEX_APP_SERVER_BINARY"],'))
    unused = tmp_path / "login/codex"
    unused.unlink()
    unused.write_text("#!/bin/sh\nexit 42\n")
    unused.chmod(0o700)
    return unused


def test_direct_rechecks_replacement_after_optional_cli_change(tmp_path, matrix, monkeypatch, cli_builds):
    unused = native_matrix(tmp_path)
    unused.unlink()
    unused.symlink_to(cli_builds["0.177.4"])
    monkeypatch.setenv("OCTOPUS_CODEX_APP_SERVER_BINARY", str(cli_builds["0.177.4"]))
    matrix.write_text(matrix.read_text().replace("raise SystemExit(codex_live.main())", f"""
import os
sync = os.fsync
def edit_at_sync(fd):
    sync(fd)
    if Path("/proc/self/fd", str(fd)).resolve().name.startswith(".results-"):
        unused = Path({str(unused)!r})
        if unused.exists():
            unused.unlink()
        else:
            os.fsync = sync
            with (codex_live.ROOT / "tests/test_live.py").open("a") as file:
                file.write("# changed at second sync")
os.fsync = edit_at_sync
raise SystemExit(codex_live.main())
"""))
    path = run_matrix(matrix, "optional", nodes=["tests/test_live.py::test_live[0]"], expected=1)
    receipt = json.loads(path.read_bytes())
    live, = receipt["gates"]
    assert live["returncode"] == 0 and set(live["executables"]) == {"native"}
    assert (tmp_path / "checkout/tests/test_live.py").read_text().endswith("# changed at second sync")
    assert receipt["inputs_changed"] is True and "inputs changed" in coverage(path)["rejected"][0]["reason"]


def test_native_selection_uses_checkout_settings_despite_unverified_path_cli(tmp_path, matrix, monkeypatch, cli_builds):
    root = tmp_path / "checkout"
    monkeypatch.setenv("OCTOPUS_ENV_FILE", ".env")
    (tmp_path / ".env").write_text("OCTOPUS_CODEX_APP_SERVER_BINARY=wrong\n")
    (root / ".env").write_text("OCTOPUS_CODEX_APP_SERVER_BINARY=./app\n")
    payload = root / "app"
    payload.symlink_to(cli_builds["0.174.0"])
    native_matrix(tmp_path)
    receipt = run_matrix(matrix, "native", nodes=["tests/test_live.py::test_live[0]"])
    proof = json.loads(receipt.read_bytes())["gates"][0]["executables"]["native"]
    assert proof["resolved"] == str(payload.resolve()) and proof["version"] == "0.174.0"
    assert proof["sha256"] == hashlib.sha256(payload.read_bytes()).hexdigest()
    assert coverage(receipt, passed=True)["passed"]
    payload.unlink()
    missing = run_matrix(matrix, "missing", nodes=["tests/test_live.py::test_live[0]"], expected=1)
    assert_blocked_selection(missing, ["tests/test_live.py::test_live[0]"], "native")


def assert_blocked_selection(path, nodes, role):
    row = json.loads(path.read_bytes())["gates"][0]
    assert role in row["evidence_error"] and row["live_nodes"]["unexecuted"] == nodes
    assert json.loads(Path(row["report"]).with_name("pytest-execution.json").read_bytes())["phases"] == {}
    rejected, = coverage(path)["rejected"]
    assert role in rejected["reason"] and rejected["unexecuted"] == nodes
    for name in ("result.json", "pytest-selection.json", "pytest-execution.json"):
        native = Path(row["report"]).with_name(name)
        original = native.read_bytes()
        native.unlink()
        assert "unexecuted" not in read_coverage([path])["rejected"][0]
        native.write_bytes(original + b" ")
        assert "unexecuted" not in read_coverage([path])["rejected"][0]
        native.write_bytes(original)
        assert row["live_files"][name] == hashlib.sha256(original).hexdigest()
    assert read_coverage([path])["rejected"][0]["unexecuted"] == nodes


def test_native_supplement_ignores_unused_cli_change(tmp_path, matrix, monkeypatch, cli_builds):
    monkeypatch.setenv("OCTOPUS_CODEX_APP_SERVER_BINARY", str(cli_builds["0.174.0"]))
    binary = native_matrix(tmp_path)
    failure = tmp_path / "fail"
    failure.touch()
    first = run_matrix(matrix, "original", expected=1)
    failure.unlink()
    binary.unlink()
    binary.symlink_to(cli_builds["0.177.4"])
    nodes = [f"tests/test_live.py::test_live[{i}]" for i in range(17, 20)]
    second = run_matrix(matrix, "retry", joint=True, nodes=nodes, expected=1)
    assert coverage(first, second, passed=True)["supplemented"] == nodes


def test_native_retry_still_verifies_original_mixed_roles(tmp_path, matrix, monkeypatch, cli_builds):
    monkeypatch.setenv("OCTOPUS_CODEX_APP_SERVER_BINARY", str(cli_builds["0.174.0"]))
    binary = native_matrix(tmp_path)
    binary.unlink()
    binary.symlink_to(cli_builds["0.177.4"])
    case = tmp_path / "checkout/tests/test_live.py"
    case.write_text(case.read_text().replace("range(20)", "[pytest.param(0, marks=pytest.mark.codex_bin), 17]")
                    .replace("def test_live(i):", 'def test_live(i):\n    if i == 0: subprocess.check_call(["codex", "--version"])'))
    failure = tmp_path / "fail"
    failure.touch()
    first = run_matrix(matrix, "original", expected=1)
    failure.unlink()
    binary.unlink()
    binary.symlink_to(cli_builds["0.174.0"])
    nodes = ["tests/test_live.py::test_live[17]"]
    changed = run_matrix(matrix, "changed", nodes=nodes)
    assert "executables" in coverage(first, changed)["rejected"][0]["reason"]
    binary.unlink()
    binary.symlink_to(cli_builds["0.177.4"])
    fixed = run_matrix(matrix, "fixed", nodes=nodes)
    assert coverage(first, fixed, passed=True)["supplemented"] == nodes


def test_history_transport_roles_follow_real_parameters(tmp_path, matrix, monkeypatch, cli_builds):
    import ast

    # Collect the product module's actual marks and parameters. Only the
    # offline version check is permitted to run in place of the live bodies.
    module = Path(__file__).with_name("test_codex_app_server_real.py")
    names = ["test_live_native_start_and_precise_resume", "test_live_old_and_native_history_fork_continue_independently"]
    lines = ["import os, pytest, subprocess"]
    for item in ast.parse(module.read_text()).body:
        if isinstance(item, ast.Assign) and ast.unparse(item.targets[0]) == "pytestmark":
            lines.append(ast.unparse(item))
        if isinstance(item, ast.AsyncFunctionDef) and item.name in names:
            lines.extend("@" + ast.unparse(mark) for mark in item.decorator_list)
            lines.append(f"def {item.name}(first_transport):")
            lines.append('    subprocess.check_call([os.environ["OCTOPUS_CODEX_APP_SERVER_BINARY"], "--version"])')
    (tmp_path / "checkout/tests/test_live.py").write_text("\n".join(lines))
    monkeypatch.setenv("OCTOPUS_CODEX_APP_SERVER_BINARY", str(cli_builds["0.174.0"]))
    binary = tmp_path / "login/codex"
    binary.unlink()
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    for index, name in enumerate(names):
        node = f"tests/test_live.py::{name}[exec]"
        path = run_matrix(matrix, f"exec-{index}", nodes=[node], expected=1, joint=bool(index))
        assert_blocked_selection(path, [node], "codex")
    nodes = [f"tests/test_live.py::{name}[app-server]" for name in names]
    assert coverage(run_matrix(matrix, "app", nodes=nodes), passed=True)["passed"]


def test_live_reconstruction_rejects_incomplete_or_substituted_evidence(tmp_path, matrix, monkeypatch):
    (tmp_path / "fail").touch()
    path = run_matrix(matrix, "first", expected=1)
    original = path.read_bytes()
    receipt = json.loads(original)
    live = receipt["gates"][0]

    def forbidden(*args, **kwargs):
        pytest.fail("Reconciliation may not start a child or rewrite a file")

    with monkeypatch.context() as guard:
        guard.setattr(subprocess, "Popen", forbidden)
        guard.setattr(Path, "write_text", forbidden)
        guard.setattr(Path, "write_bytes", forbidden)
        assert len(read_coverage([path])["reused"]) == 17
    assert path.read_bytes() == original
    for outer, field, value in [
        (True, "state", "incomplete"), (True, "inputs_changed", None), (True, "inputs_changed", True),
        (True, "exit_code", 0), (True, "evidence_errors", ["missing"]), (True, "env_sha256", ""),
        (True, "live_receipt_sha256", None), (False, "retired", None), (False, "returncode", 0),
        (False, "evidence_error", "missing"), (False, "execution_error", "unsettled"),
        (False, "executables", {}), (False, "live_scope_checked", False), (False, "live_scope", {}),
        (False, "live_nodes", {}), (False, "live_sources", []), (False, "live_files", {}),
    ]:
        altered = copy.deepcopy(receipt)
        subject = altered if outer else altered["gates"][0]
        if value is None:
            del subject[field]
        else:
            subject[field] = value
        path.write_text(json.dumps(altered))
        assert read_coverage([path])["rejected"], field
    path.write_bytes(original)
    for name in ("pytest.xml", "pytest.log", "pytest-execution.json", "pytest-selection.json",
                 "pytest-execution-failures.jsonl", "network.jsonl", "result.json"):
        file = Path(live["report"]).with_name(name)
        data = file.read_bytes()
        file.unlink()
        assert read_coverage([path])["rejected"], name
        file.write_bytes(data + b" ")
        assert read_coverage([path])["rejected"], name
        file.write_bytes(data)
    path.unlink()
    assert read_coverage([path])["rejected"]
    assert read_coverage([Path(live["report"])])["rejected"]


def test_coverage_accepts_single_pass_receipt_and_rejects_confirmation_blocked_receipt(tmp_path, monkeypatch, matrix):
    path = run_matrix(matrix, "single-pass", expected=0)
    receipt = json.loads(path.read_text())
    assert receipt["codex_login_unchanged"] is True
    assert receipt["gates"][0]["live_scope_checked"] is True
    assert receipt["live_receipt_sha256"]
    assert not read_coverage([path])["rejected"]

    blocked = copy.deepcopy(receipt)
    blocked["success"] = False
    blocked["exit_code"] = 1
    blocked["evidence_errors"] = ["Could not verify selected Codex login"]
    blocked["blockers"] = {"codex-live-pytest": ["Could not verify selected Codex login"]}
    blocked["gates"][0].update(status="failed", evidence_error="Could not verify selected Codex login")
    blocked["live_receipt_sha256"] = receipt_digest(blocked)
    blocked_path = tmp_path / "blocked-results.json"
    blocked_path.write_text(json.dumps(blocked))
    assert read_coverage([blocked_path])["rejected"]


@pytest.mark.parametrize("failure", ["sixth", "gap", "skip", "teardown", "empty"])
def test_full_live_matrix_preserves_only_a_verified_ordered_prefix(tmp_path, monkeypatch, live_checkout, failure):
    path = "tests/test_matrix.py"
    (live_checkout / path).write_text(
        'import pytest\n'
        'pytestmark = [pytest.mark.real, pytest.mark.real_codex]\n'
        '@pytest.fixture(autouse=True)\ndef cleanup():\n    yield\n'
        f'    assert {failure != "teardown"}\n'
        '@pytest.mark.parametrize("index", range(20), ids=lambda n: f"item::[{n}]")\n'
        'def test_live(index):\n'
        f'    if {failure == "skip"}: pytest.skip()\n'
        '    assert index != 5\n' if failure != "empty" else "def test_offline(): pass\n"
    )
    execute = codex_live.execute

    def controlled(argv, *, env, log, cwd, proxy):
        proxy.record("models.example", 443, "forwarded")
        code = execute(argv, env=env, log=log, cwd=cwd, proxy=proxy)
        if failure == "gap":
            for name in ("pytest-selection.json", "pytest-execution.json"):
                file = log.parent / name
                data = json.loads(file.read_text())
                ids = data["selected"] if "selected" in data else data["collections"]["serial"]
                ids.insert(1, ids.pop(10))
                file.write_text(json.dumps(data))
        return code

    monkeypatch.setattr(codex_live, "execute", controlled)
    args = SimpleNamespace(codex_home=tmp_path / "login", output=tmp_path / "evidence", model=None,
                           service_tier=None, upstream_proxy=None, suite="pytest", pytest_target=None)
    assert codex_live.run(args) == 1
    result = json.loads((args.output / "result.json").read_text())
    assert result["selection"]["pytest"] == {"scope": "full", "targets": []}
    if failure == "sixth":
        ids = [f"{path}::test_live[item::[{i}]]" for i in range(20)]
        assert result["suites"]["pytest"]["nodes"] == {
            "passed": ids[:5], "failed": ids[5:6], "unexecuted": ids[6:], "skipped": [],
        }
    elif failure == "gap":
        assert "prefix" in result["errors"][0]
    elif failure == "skip":
        assert result["suites"]["pytest"]["skipped"] == 20
    elif failure == "teardown":
        assert not result["suites"]["pytest"]["clean_teardown"]
    elif failure == "empty":
        assert "no selected tests" in result["errors"][0]


@pytest.mark.parametrize("outcome", ["skip", "fail"])
def test_question_setup_before_fixture_preserves_the_matrix(tmp_path, live_checkout, monkeypatch, outcome):
    path = "tests/test_probe.py"
    (live_checkout / path).write_text(
        'import pytest\n'
        'pytestmark = [pytest.mark.real, pytest.mark.real_codex]\n'
        'def test_prior(): pass\n'
        '@pytest.fixture\ndef probe():\n'
        f'    pytest.{outcome}("capability unavailable")\n'
        '@pytest.fixture\ndef native_question_evidence(probe):\n'
        '    pytest.fail("must not reach question observation")\n'
        'def test_question(native_question_evidence): pass\n'
        'def test_later(): pass\n'
    )
    execute = codex_live.execute

    def controlled(argv, *, env, log, cwd, proxy):
        proxy.record("models.example", 443, "forwarded")
        return execute(argv, env=env, log=log, cwd=cwd, proxy=proxy)

    monkeypatch.setattr(codex_live, "execute", controlled)
    args = SimpleNamespace(codex_home=tmp_path / "login", output=tmp_path / "evidence", model=None,
                           service_tier=None, upstream_proxy=None, suite="pytest", pytest_target=None)
    assert codex_live.run(args) == 1
    result = json.loads((args.output / "result.json").read_text())
    summary = result["suites"]["pytest"]
    question, prior, later = [f"{path}::test_{name}" for name in ("question", "prior", "later")]
    assert summary["questions"] == {question: {"request": "unknown", "writeback": "unknown",
                                              "persistence": "unknown", "retirement": "unknown"}}
    assert summary["nodes"] == {
        "passed": [prior, later] if outcome == "skip" else [prior],
        "failed": [] if outcome == "skip" else [question],
        "skipped": [question] if outcome == "skip" else [],
        "unexecuted": [] if outcome == "skip" else [later],
    }


@pytest.mark.parametrize("fault", ["missing-record", "drop-failed", "retirement", "drop-passed", "drop-both"])
def test_question_evidence_matches_native_collection_and_wire_stages(tmp_path, live_checkout, monkeypatch, fault):
    path = "tests/test_question.py"
    passed = fault in {"drop-passed", "drop-both"}
    stages = dict.fromkeys(("request", "writeback", "persistence", "retirement"), "passed")
    if not passed:
        stages.update(persistence="failed", retirement="unknown")
    (live_checkout / path).write_text(
        'import pytest\n'
        'pytestmark = [pytest.mark.real, pytest.mark.real_codex]\n'
        '@pytest.fixture\ndef native_question_evidence(request):\n'
        '    yield\n'
        f'    request.node.user_properties.append(("octopus.codex.question", {json.dumps(stages)!r}))\n'
        f'def test_question(native_question_evidence): assert {passed}, "question_request missing"\n'
        'def test_later(native_question_evidence): pass\n'
    )
    execute = codex_live.execute

    def controlled(argv, *, env, log, cwd, proxy):
        proxy.record("models.example", 443, "forwarded")
        code = execute(argv, env=env, log=log, cwd=cwd, proxy=proxy)
        selection = log.parent / "pytest-selection.json"
        data = json.loads(selection.read_text())
        if fault.startswith("drop-"):
            del data["questions"][f"{path}::test_question"]
        if fault == "drop-both":
            import xml.etree.ElementTree as ET
            junit = log.with_suffix(".xml")
            tree = ET.parse(junit)
            properties = tree.find(".//testcase/properties")
            properties.remove(properties.find("property[@name='octopus.codex.question']"))
            tree.write(junit)
        if fault == "retirement":
            data["questions"][f"{path}::test_question"]["retirement"] = "passed"
        selection.write_text(json.dumps(data))
        return code

    monkeypatch.setattr(codex_live, "execute", controlled)
    args = SimpleNamespace(codex_home=tmp_path / "login", output=tmp_path / "evidence", model=None,
                           service_tier=None, upstream_proxy=None, suite="pytest", pytest_target=None)
    assert codex_live.run(args) == 1
    result = json.loads((args.output / "result.json").read_text())
    if fault == "missing-record":
        questions = result["suites"]["pytest"]["questions"]
        assert questions[f"{path}::test_question"] == {
            "request": "passed", "writeback": "passed", "persistence": "failed", "retirement": "unknown",
        }
        assert set(questions[f"{path}::test_later"].values()) == {"unknown"}
    else:
        assert "question evidence" in result["errors"][0] and not result["suites"]


@pytest.mark.parametrize("selection", ["overlap", "deselected", "unknown-node", "bad-import", "substitution", "full-substitution"])
def test_real_pytest_certifies_all_targets_without_masking_native_errors(
    tmp_path, monkeypatch, selection, live_checkout,
):
    checkout = live_checkout
    source = tmp_path / "login"
    (checkout / "tests/test_capability.py").write_text(
        'import pytest\n'
        '@pytest.mark.real\n@pytest.mark.real_codex\n'
        'def test_eligible(): print("eligible capability executed")\n'
        'def test_offline(): pytest.fail("must be deselected")\n'
    )
    execute = codex_live.execute

    def execute_local_pytest(argv, *, env, log, cwd, proxy):
        proxy.record("models.example", 443, "forwarded")
        code = execute(argv, env=env, log=log, cwd=cwd, proxy=proxy)
        if selection.endswith("substitution"):
            report = log.with_suffix(".xml")
            xml = report.read_text()
            assert 'name="test_eligible"' in xml
            report.write_text(xml.replace('name="test_eligible"', 'name="test_other"'))
        return code

    monkeypatch.setattr(codex_live, "execute", execute_local_pytest)
    target = "tests/test_capability.py"
    eligible = f"{target}::test_eligible"
    deselected = f"{target}::test_offline"
    targets = [] if selection == "full-substitution" else [target, eligible]
    other = "tests/test_other.py"
    if selection == "deselected":
        targets.append(deselected)
    elif selection == "unknown-node":
        (checkout / other).write_text("def test_present(): pass\n")
        targets.append(f"{other}::test_misspelled")
    elif selection == "bad-import":
        (checkout / other).write_text("import octopus_missing_live_fixture\n")
        targets.append(other)
    output = tmp_path / "evidence"
    args = SimpleNamespace(codex_home=str(source), output=str(output), model=None, service_tier=None,
                           upstream_proxy=None, suite="pytest", pytest_target=targets + targets)
    assert codex_live.run(args) == int(selection != "overlap")
    result = json.loads((output / "result.json").read_text())
    assert result["selection"] == {"pytest": {"scope": "targets" if targets else "full", "targets": targets}}
    report = output / "pytest-selection.json"
    log = (output / "pytest.log").read_text()
    if selection.endswith("substitution"):
        assert "JUnit" in result["errors"][0]
    elif selection in {"overlap", "deselected"}:
        selected = json.loads(report.read_text())
        assert selected["selected"] == [eligible]
        assert selected["unmatched_targets"] == ([deselected] if selection == "deselected" else [])
    else:
        assert not report.exists()
        expected = "not found:" if selection == "unknown-node" else "No module named 'octopus_missing_live_fixture'"
        assert expected in log
    if selection == "deselected":
        assert deselected in result["errors"][0]
        assert "test_eligible PASSED" not in log
    elif selection == "overlap":
        assert result["suites"]["pytest"]["passed"] == 1


@pytest.mark.parametrize("selector", codex_live.PYTEST_SELECTION_ENVIRONMENT)
@pytest.mark.usefixtures("clean_pytest_selection")
def test_direct_live_pytest_refuses_selection_overrides(tmp_path, monkeypatch, selector):
    (tmp_path / "auth.json").write_text("stand-in-login")
    monkeypatch.setenv(selector, "unapproved")

    def no_child(*args, **kwargs):
        pytest.fail("Selection overrides must be rejected before pytest starts")

    monkeypatch.setattr(codex_live, "execute", no_child)
    output = tmp_path / "evidence"
    args = SimpleNamespace(codex_home=str(tmp_path), output=str(output), model=None,
                           service_tier=None, upstream_proxy=None, suite="pytest", pytest_target=None)
    assert codex_live.run(args) == 1
    result = json.loads((output / "result.json").read_text())
    assert not result["passed"] and result["execution"] == {}
    assert selector in result["errors"][0]


@pytest.mark.usefixtures("clean_pytest_selection")
def test_runner_cannot_pass_while_a_started_proxy_handshake_is_unsettled(tmp_path, monkeypatch, live_checkout):
    source = tmp_path / "source"
    source.mkdir()
    (source / "auth.json").write_text("stand-in-login")
    clients = []
    (live_checkout / "tests/test_live.py").write_text(
        'import pytest\n@pytest.mark.real\n@pytest.mark.real_codex\ndef test_live(): pass\n'
    )
    execute = codex_live.execute
    held, release = threading.Event(), threading.Event()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)

        def upstream():
            for index in range(2):
                connection, _ = listener.accept()
                with connection:
                    _receive_headers(connection)
                    if index == 0:
                        connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                        connection.sendall(connection.recv(1024))
                    else:
                        held.set()
                        release.wait(5)

        def completed_suite(argv, *, env, log, cwd, proxy):
            assert execute(argv, env=env, log=log, cwd=cwd, proxy=proxy) == 0
            thread.start()
            address = codex_live.urlsplit(env["HTTPS_PROXY"])
            for index in range(2):
                client = socket.create_connection((address.hostname, address.port), timeout=2)
                clients.append(client)
                client.sendall(b"CONNECT models.example:443 HTTP/1.1\r\n\r\n")
                if index == 0:
                    headers = _receive_headers(client)
                    assert b"200" in headers
                    client.sendall(b"metered")
                    assert client.recv(7, socket.MSG_WAITALL) == b"metered"
                    client.close()
            assert held.wait(2), "The second CONNECT is blocked in the real upstream handshake"
            return 0

        monkeypatch.setattr(codex_live, "execute", completed_suite)
        thread = threading.Thread(target=upstream)
        try:
            args = SimpleNamespace(codex_home=str(source), output=str(tmp_path / "evidence"), model=None,
                                   service_tier=None, suite="pytest", pytest_target=None,
                                   upstream_proxy=f"http://127.0.0.1:{listener.getsockname()[1]}")
            assert codex_live.run(args) == 1
            result = json.loads((tmp_path / "evidence/result.json").read_text())
            assert not result["passed"] and result["network"]["unsettled"] > 0
            assert result["suites"]["pytest"]["passed"] == 1
            assert result["execution"]["pytest"]["network_bytes"] == {
                "bytes_from_client": 7, "bytes_from_upstream": 7,
            }
            assert "7 bytes up, 7 bytes down" in (tmp_path / "evidence/pytest.log").read_text()
        finally:
            release.set()
            for client in clients:
                client.close()
            if thread.ident is not None:
                thread.join(timeout=3)
            assert not thread.is_alive()
