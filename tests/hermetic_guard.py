"""The hermetic tier must never pay a model or reach the live callback API."""

import os
import re
import shutil
import socket
import subprocess
from pathlib import Path

import httpx

_CLI_NAMES = {"claude", "codex", "agy"}
_HARNESS = Path(__file__).resolve().parents[1] / "server/harness"
_AGY_LAUNCH_CHECK = str(_HARNESS / "_agy_mcp_config.py")
_CODEX_TEXT_WORKER = str(_HARNESS / "codex_text.py")
_CLI_VIOLATION = "Hermetic test attempted a real model CLI; replace its execution boundary or mark the test real"


def _executable_path(command, cwd, env):
    directory = Path(os.fsdecode(cwd)) if cwd is not None else Path.cwd()
    if os.path.dirname(command):
        return (directory / command).resolve()
    search = os.pathsep.join(str(directory / path) for path in os.get_exec_path(env))
    found = shutil.which(command, path=search)
    return Path(found).resolve() if found else None


class Guard(list):
    """Violations plus explicitly registered executable test doubles."""

    def __init__(self):
        super().__init__()
        self.fake_executables = set()

    def allow_fake_executable(self, path):
        self.fake_executables.add(Path(path).resolve())


def install(monkeypatch):
    from server.config import settings

    violations = Guard()
    spawn = subprocess.Popen.__init__
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    http = httpx.HTTPTransport.handle_request
    async_http = httpx.AsyncHTTPTransport.handle_async_request

    def forbidden(message):
        violations.append(message)
        raise AssertionError(message)

    def guarded_spawn(self, args, *positional, **kwargs):
        argv = [os.fsdecode(args)] if isinstance(args, (str, bytes, os.PathLike)) else list(map(os.fsdecode, args))
        command = argv[0]
        executable = os.fsdecode(kwargs.get("executable") or command)
        shell = kwargs.get("shell") or os.path.basename(executable) in {"sh", "bash", "zsh"}
        configured = {settings.codex_app_server_binary, os.path.expanduser(settings.antigravity_cli_binary)}
        names = _CLI_NAMES | {name for name in configured if not os.path.dirname(name)}
        agy_mount_launch = len(argv) > 3 and argv[2] == _AGY_LAUNCH_CHECK and "--" in argv[4:-1]
        codex_text_launch = len(argv) > 6 and argv[2] == _CODEX_TEXT_WORKER and argv[5] == "--codex"
        if agy_mount_launch:
            # The native settings check invokes the mount helper with the selected CLI after --.
            executable = argv[argv.index("--", 4) + 1]
        elif codex_text_launch:
            executable = argv[6]
        is_cli = agy_mount_launch or codex_text_launch or os.path.basename(executable) in names
        paths = {name for name in configured if os.path.dirname(name)}
        if shell and any(re.search(r"(?:^|[/\s'\"])" + re.escape(name) + r"(?:[\s'\"\x00]|$)", " ".join(argv))
                         for name in names | paths):
            forbidden(_CLI_VIOLATION)
        if is_cli or paths:
            resolved = _executable_path(executable, kwargs.get("cwd"), kwargs.get("env"))
            if (is_cli or any(resolved == Path(path).resolve() for path in paths)) and resolved not in violations.fake_executables:
                forbidden(_CLI_VIOLATION)
        return spawn(self, args, *positional, **kwargs)

    def checked(method, self, address):
        if isinstance(address, tuple) and len(address) >= 2 and address[1] == 8000:
            forbidden("Hermetic test attempted the production callback port 8000; use an isolated callback server")
        return method(self, address)

    def check_url(request):
        if request.url.port == 8000:
            forbidden("Hermetic test attempted the production callback port 8000; use an isolated callback server")

    def guarded_http(self, request):
        check_url(request)
        return http(self, request)

    async def guarded_async_http(self, request):
        check_url(request)
        return await async_http(self, request)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_spawn)
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: checked(connect, self, address))
    monkeypatch.setattr(socket.socket, "connect_ex", lambda self, address: checked(connect_ex, self, address))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded_http)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded_async_http)
    return violations
