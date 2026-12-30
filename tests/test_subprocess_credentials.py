"""Credentials at the OS boundary, using only synthetic logins."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import traceback
from dataclasses import replace

import pytest

from server.harness import (
    Harness,
    HarnessOneshotError,
    OneShotContext,
    RunConfig,
    get_harness,
)
from server.harness.antigravity_models import discovery_identity
from server.harness.codex_history_driver import HistoryDriver
from server.harness.events import HarnessPreparationError
from server.harness.spawn import prepare_spawn
from tests.harness_profiles import native_submission, oneshot_with_builder

MODEL = {
    "claude-code": {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CUSTOM_HEADERS",
                    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR"},
    "codex": {"OPENAI_API_KEY", "OPENAI_ACCESS_TOKEN", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"},
    "antigravity-cli": {"GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"},
}
PRIVATE = {"OCTOPUS_MASTER_KEY", "octopus_auth_token", "OCTOPUS_GMAIL_OAUTH_CLIENT_SECRET",
           "OCTOPUS_GITHUB_OAUTH_CLIENT_SECRET", "OCTOPUS_APP_TOKEN", "OCTOPUS_MCP_BEARER_STALE",
           "OCTOPUS_API_BASE", "OCTOPUS_SESSION_ID", "OCTOPUS_INSTALLATION_ID"}
HOST = PRIVATE.union(*MODEL.values())


@pytest.fixture
def host(monkeypatch, tmp_path):
    for key in HOST:
        monkeypatch.setenv(key, f"example-{key}")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    monkeypatch.setenv("SSL_CERT_FILE", "/example/ca.pem")
    for binary in ("claude", "codex", "agy"):
        (tmp_path / binary).symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)


def check_environment(env, backend=None):
    assert env is not None
    assert HOST.intersection(env) == MODEL.get(backend, set())
    assert env["HTTPS_PROXY"] == "http://proxy.invalid"
    assert env["SSL_CERT_FILE"] == "/example/ca.pem"
    assert os.environ["PATH"] in env["PATH"]


@pytest.mark.parametrize("backend", MODEL)
def test_turn_inherits_only_current_login_and_binds_current_callback(host, tmp_path, backend):
    run = get_harness(backend).create_run(RunConfig(session_id="s1", mcp_servers=["bg"]))
    argv, options = run.build_argv("hello", str(tmp_path))
    _, launch = prepare_spawn(argv, options)
    check_environment(launch["env"], backend)
    if backend == "codex":
        from server.mcp_identity import verify

        assert verify(launch["env"]["OCTOPUS_MCP_BEARER_BG"]).session_id == "s1"


@pytest.mark.parametrize("backend", ["codex", "claude-code"])
def test_text_inherits_only_current_login(host, backend):
    adapter = get_harness(backend).profile.oneshot
    argv, options = adapter.build_argv(OneShotContext(prompt="hello"), None)
    _, launch = prepare_spawn(argv, options)
    check_environment(launch["env"], backend)


@pytest.mark.parametrize("options", [False, True])
def test_unbound_spawn_has_no_credentials(host, options):
    _, launch = prepare_spawn(["sh"], {"env": os.environ.copy()} if options else {})
    check_environment(launch["env"])


def test_empty_environment_does_not_restore_unrelated_host_variables(host):
    _, launch = prepare_spawn(["sh"], {"env": {}})
    assert set(launch["env"]) == {"PATH"}


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
def test_sessionless_stdio_isolated_from_model_login(host, tmp_path, monkeypatch, backend):
    from server.harness import assembly

    (tmp_path / "inspect_environment.py").write_text(
        "import json, os\nprint(json.dumps(sorted(os.environ)))\n")
    monkeypatch.setitem(assembly._BUILTIN_MODULES, "bg", "inspect_environment")
    entry, = assembly.select_mcp_servers(["bg"], [], assembly.build_callback_env(None)).entries
    assert set(entry.env) == {"OCTOPUS_API_BASE", "PYTHONPATH"}
    run = get_harness(backend).create_run(RunConfig(mcp_servers=["bg"]))
    _, launch = prepare_spawn(*run.build_argv("hello", str(tmp_path)))
    check_environment(launch["env"], backend)
    keys = json.loads(subprocess.check_output([entry.command, *entry.args], cwd=tmp_path,
                                             env={**launch["env"], **entry.env}))
    assert HOST.intersection(keys) == {"OCTOPUS_API_BASE"}


@pytest.mark.parametrize("explicit", [True, False], ids=["installation", "cwd"])
def test_sessionless_mcp_cannot_load_setup_proof_from_dotenv(tmp_path, monkeypatch, explicit):
    from server.harness import assembly

    dotenv = tmp_path / ("installation.env" if explicit else ".env")
    monkeypatch.setattr("server.harness.spawn.which_with_fallback", lambda _: sys.executable)
    dotenv.write_text("OCTOPUS_AUTH_TOKEN=fixture-setup-only\n")
    if explicit:
        monkeypatch.setenv("OCTOPUS_ENV_FILE", str(dotenv))
    else:
        monkeypatch.delenv("OCTOPUS_ENV_FILE", raising=False)
    entry, = assembly.select_mcp_servers(["bg"], [], assembly.build_callback_env(None)).entries
    run = get_harness("claude-code").create_run(RunConfig(mcp_servers=["bg"]))
    _, launch = prepare_spawn(*run.build_argv("hello", str(tmp_path)))
    # Import the generated module with the actual command environment and
    # inspect its callback before it starts waiting on the stdio transport.
    inspect = (
        "import importlib, json, sys; module = importlib.import_module(sys.argv[1]); "
        "print(json.dumps(bool(module._host.bearer())))"
    )
    assert entry.args[-2:] == ["-m", "server.mcp_servers.bg"]
    command = [entry.command, *entry.args[:-2], "-c", inspect, entry.args[-1]]
    authorized = subprocess.check_output(command, cwd=tmp_path, env={**launch["env"], **entry.env})
    assert not json.loads(authorized)


def test_discovery_identity_tracks_only_inherited_login(host, tmp_path, monkeypatch):
    initial = discovery_identity("agy", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "changed-elsewhere")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "changed-service")
    assert discovery_identity("agy", str(tmp_path)) == initial
    monkeypatch.setenv("GOOGLE_API_KEY", "changed-here")
    assert discovery_identity("agy", str(tmp_path)) != initial


@pytest.fixture
def launches(host, monkeypatch):
    observed = []

    async def unavailable(*args, **kwargs):
        observed.append(kwargs.get("env"))
        raise OSError("synthetic launch refusal")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", unavailable)
    return observed


@pytest.mark.parametrize("backend", ["codex", "antigravity-cli"])
async def test_catalog_probe_uses_backend_login(launches, tmp_path, monkeypatch, backend):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    async def authorize():
        return None

    await get_harness(backend).discover_model_settings(authorize_spawn=authorize)
    env, = launches
    check_environment(env, backend)


async def test_device_login_has_no_ambient_credentials(launches, tmp_path, monkeypatch):
    from server.codex_login import CodexLoginManager
    from server.config import settings

    monkeypatch.setattr(settings, "codex_home_dir", str(tmp_path))
    manager = CodexLoginManager()
    try:
        with pytest.raises(RuntimeError, match="synthetic launch refusal"):
            await manager.start("device")
    finally:
        await manager.shutdown()
    env, = launches
    assert type(env) is dict  # uvloop rejects dict subclasses at process creation.
    check_environment(env)
    assert env["CODEX_HOME"].startswith(str(tmp_path))


async def test_text_control_uses_requested_home(launches, tmp_path):
    from server.harness.codex_text import control_session

    with pytest.raises(OSError, match="synthetic"):
        async with control_session("codex", tmp_path):
            pytest.fail("launch refused")
    env, = launches
    check_environment(env)
    assert env["CODEX_HOME"] == str(tmp_path)


async def test_tunnel_has_no_credentials(launches, tmp_path):
    from server.tunnel import CloudflareTunnel

    (tmp_path / "cloudflared").symlink_to(sys.executable)
    assert await CloudflareTunnel(8000).start() is None
    env, = launches
    assert type(env) is dict
    check_environment(env)


async def test_git_execution_and_layout_inspection_have_no_credentials(host, tmp_path, monkeypatch):
    from server.fork_git import run_git
    from server.sessions.fork_git_layout import require_independent_git_layout

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    observed = []
    popen = subprocess.Popen

    def observe(*args, **kwargs):
        observed.append(kwargs.get("env"))
        return popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", observe)
    assert (await run_git(str(tmp_path), "rev-parse", "--show-toplevel")).returncode == 0
    assert observed
    count = len(observed)
    require_independent_git_layout(tmp_path, tmp_path)
    assert len(observed) > count
    for env in observed:
        check_environment(env)


@pytest.mark.parametrize("backend,history", [("codex", False), ("antigravity-cli", False), ("codex", True)])
async def test_native_launch_masks_only_inherited_literals(host, tmp_path, monkeypatch, caplog, backend, history):
    caplog.set_level(logging.INFO)
    original = get_harness(backend).profile
    keys = sorted(MODEL[backend] - {"GOOGLE_APPLICATION_CREDENTIALS"})
    values = [f'opaque-"value-{i}' for i in range(len(keys))]
    for name, value in zip(keys, values, strict=True):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "other-region")
    script = ("import os,sys; print('peer east', *(os.environ[k] for k in "
              f"{keys!r}), 'other-region', file=sys.stderr); sys.exit(1)")

    def render(context):
        _, options = original.build_turn_argv(context)
        return [sys.executable, "-c", script], options

    if history:
        async def operation(driver):
            pytest.fail("disconnected history host accepted an operation")
        original = replace(original, new_driver=lambda profile: HistoryDriver(profile, str(tmp_path), operation))
    harness = Harness(replace(original, build_turn_argv=render, capture_execution_binding=None))
    run = harness.create_run(RunConfig(mcp_servers=[]))
    native_submission(run, "request", "attempt")
    try:
        from server.harness.codex_rpc import NativeProtocolError

        with pytest.raises(NativeProtocolError if history else HarnessPreparationError):
            await asyncio.wait_for(run.start("hi", str(tmp_path)), 3)
    finally:
        await run.stop()
    detail = "peer east " + " ".join(values) + " other-region"
    for text in (run.stderr_text, caplog.text, run.format_exception(ValueError(json.dumps(detail))),
                 run.format_provider_error({"detail": detail})["detail"]):
        assert "peer east" in text and "other-region" in text
        assert "[redacted]" in text and "opaque-" not in text


@pytest.mark.parametrize("backend", ["codex", "claude-code"])
@pytest.mark.parametrize("phase", ["launch", "stderr", "retirement"])
async def test_oneshot_diagnostics_use_the_bound_environment(host, tmp_path, monkeypatch, caplog, backend, phase):
    profile = get_harness(backend).profile
    key = "OPENAI_API_KEY" if backend == "codex" else "ANTHROPIC_API_KEY"
    monkeypatch.setenv(key, 'opaque-"one')
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "Authorization: Bearer opaque-two\nX-Region: west")
    monkeypatch.setenv("GOOGLE_API_KEY", "visible-region")
    detail = 'refused west visible-region opaque-"one'
    if backend == "claude-code":
        detail += " opaque-two"

    def build(context):
        _, options = profile.oneshot.build_argv(context, None)
        options.pop("control_argv", None)
        return [sys.executable, "-c", f"import sys; print({detail!r}, file=sys.stderr); sys.exit(9)"], options

    if phase == "launch":
        async def refuse(*args, **kwargs):
            raise OSError(detail)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    elif phase == "retirement":
        from server import process_groups

        wait = process_groups.wait_group_exit

        async def report_after_exit(*args, **kwargs):
            await wait(*args, **kwargs)
            raise OSError(json.dumps(detail))
        monkeypatch.setattr(process_groups, "wait_group_exit", report_after_exit)
    harness = Harness(replace(profile, oneshot=oneshot_with_builder(profile, build)))
    with pytest.raises(HarnessOneshotError) as caught:
        await harness.run_oneshot(OneShotContext(prompt="hello", working_dir=str(tmp_path)))
    assert caught.value.code == {"launch": "process_failed", "stderr": "failed", "retirement": "exit_unconfirmed"}[phase]
    assert "refused west visible-region [redacted]" in caplog.text
    assert "opaque-" not in caplog.text
    if phase == "retirement":
        assert "short process retirement failed" in caplog.text
        assert harness.drain_blockers()
        with pytest.raises(OSError, match="refused west visible-region") as shutdown:
            await harness.shutdown()
        assert "opaque-" not in "".join(traceback.format_exception(shutdown.value))
    assert "opaque-" not in "".join(traceback.format_exception(caught.value))
