"""The hermetic tier must never pay a model or reach the live callback API."""

import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import httpx

_CLI_NAMES = {"claude", "codex", "agy"}
_HARNESS = Path(__file__).resolve().parents[1] / "server/harness"
_AGY_LAUNCH_CHECK = str(_HARNESS / "_agy_mcp_config.py")
_AGY_LOGIN_HOLDER = str(_HARNESS / "_agy_login_holder.py")
_PYTHON = Path(sys.executable).resolve()
_CODEX_TEXT_WORKER = str(_HARNESS / "codex_text.py")
_CLI_VIOLATION = "Hermetic test attempted a real model CLI; replace its execution boundary or mark the test real"


def _executable_path(command, cwd, env):
    directory = Path(os.fsdecode(cwd)) if cwd is not None else Path.cwd()
    if os.path.dirname(command):
        return (directory / command).resolve()
    search = os.pathsep.join(str(directory / path) for path in os.get_exec_path(env))
    found = shutil.which(command, path=search)
    return Path(found).resolve() if found else None


def _python_script(arguments):
    """Return the script and its arguments, stopping at Python's execution mode."""
    words = iter(arguments)
    for word in words:
        if word == "--":
            return list(words)
        if not word.startswith("-") or word == "-":
            return [word, *words]
        if word == "--check-hash-based-pycs":
            next(words, None)
        elif not word.startswith("--"):
            # In a cluster the first value-taking flag consumes the rest of
            # the word or the next word. -c and -m end option parsing entirely.
            flag = re.search("[cmWX]", word)
            if flag and flag.group() in {"c", "m"}:
                return []
            if flag and flag.end() == len(word):
                next(words, None)
    return []


def _login_target(executable, argv, cwd, env):
    if "acp" not in argv and _AGY_LOGIN_HOLDER not in argv:
        return None
    # Only the mount entry can introduce a holder after --. A direct peer may
    # itself receive -- and arbitrary data after its ACP arguments.
    launch = [executable, *argv[1:]]
    if argv[1:4] == ["--dev-bind", "/", "/"] or os.path.basename(executable) == "bwrap":
        if "--" not in argv:
            return None
        launch = argv[argv.index("--") + 1:]
    if not launch:
        return None
    acp = ["acp", "--process-per-session", "--dangerously-skip-permissions"]
    if launch[1:4] == acp:
        return launch
    if not (os.path.basename(launch[0]).startswith("python") or launch[1:2] == ["-I"]
            or _executable_path(launch[0], cwd, env) == _PYTHON):
        return None
    script = _python_script(launch[1:])
    if script[:1] == [_AGY_LOGIN_HOLDER]:
        if (not os.path.isabs(launch[0]) or Path(launch[0]).resolve() != _PYTHON
                or launch[1:3] != ["-I", _AGY_LOGIN_HOLDER] or script[1:2] not in (["hold"], ["exec"])):
            return []
        return script[3:]
    # Wrapper failure retries the original peer without the holder.
    return launch if script[1:3] == acp[:2] else None


class Guard(list):
    """Violations plus explicitly registered executable test doubles."""

    def __init__(self):
        super().__init__()
        self.fake_executables = set()

    def allow_fake_executable(self, path):
        self.fake_executables.add(Path(path).resolve())

    def allows_login_command(self, command):
        # The holder uses execv after changing directory in the mount namespace.
        if not command or not os.path.isabs(command[0]):
            return False
        target = Path(command[0]).resolve()
        if target == _PYTHON:
            return (len(command) >= 3 and command[1] == "-I" and os.path.isabs(command[2])
                    and Path(command[2]).resolve() in self.fake_executables)
        return target in self.fake_executables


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
        login = None if is_cli else _login_target(executable, argv, kwargs.get("cwd"), kwargs.get("env"))
        if login is not None and not violations.allows_login_command(login):
            forbidden(_CLI_VIOLATION)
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
