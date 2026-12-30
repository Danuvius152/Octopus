"""Private credential settings follow the actual subprocess lifetime."""

import asyncio
import json
import os
import stat
import struct
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from server.harness import (
    Harness,
    HarnessCredential,
    HarnessOneshotError,
    OneShotContext,
    RunConfig,
    get_harness,
)
from server.harness.events import HarnessDeadlineExceeded
from server.harness.private_settings import PrivateSettings
from server.harness.profile import McpServerEntry
from server.harness.spawn import prepare_spawn
from tests.harness_profiles import oneshot_with_builder


@pytest.fixture
def settings_harness(tmp_path):
    evidence = tmp_path / "settings-path"
    script = tmp_path / "cli.py"
    script.write_text(
        "import json,sys,time\nfrom pathlib import Path\n"
        "path=Path(sys.argv[sys.argv.index('--settings')+1])\n"
        "settings=json.loads(path.read_text())\n"
        "assert settings['env']['ANTHROPIC_API_KEY']=='selected-key'\n"
        "assert settings['env']['ANTHROPIC_AUTH_TOKEN']==''\n"
        "if '--input-format' in sys.argv:\n"
        "    mcp=Path(sys.argv[sys.argv.index('--mcp-config')+1])\n"
        "    assert mcp.parent==path.parent and mcp!=path\n"
        "    assert json.loads(mcp.read_text())=={'mcpServers':{}}\n"
        f"Path({str(evidence)!r}).write_text(str(path))\n"
        "if '--hang' in sys.argv: time.sleep(30)\n"
        "print(json.dumps({'type':'result','is_error':False,'session_id':'settings-thread','result':'OK'}),flush=True)\n"
        "if '--input-format' in sys.argv: sys.stdin.read()\n"
    )
    original = get_harness("claude-code").profile

    def wrap(render):
        def argv(context):
            args, kwargs = render(context)
            return [sys.executable, str(script), *args[1:]], kwargs
        return argv

    assert original.oneshot is not None
    adapter = original.oneshot
    profile = replace(original, binary=sys.executable,
                      build_turn_argv=wrap(original.build_turn_argv),
                      oneshot=oneshot_with_builder(original, wrap(lambda ctx: adapter.build_argv(ctx, None))))
    return Harness(profile), evidence


def _credential():
    return HarnessCredential(backend="claude-code", auth_type="api_key", secret="selected-key")


@pytest.mark.parametrize("explicit", [False, True])
async def test_large_mcp_files_are_private_and_cleaned_on_spawn_failure(tmp_path, monkeypatch, explicit):
    profile = get_harness("claude-code").profile
    payload = "private-mcp-值" * 20000
    observed = []

    def render(context):
        context.mcp_servers.extend([
            McpServerEntry("local", command="example", env={"API_KEY": payload}),
            McpServerEntry("remote", url="https://example.invalid/mcp", credential=payload),
        ])
        argv, options = profile.build_turn_argv(context)
        return [sys.executable, *argv[1:]], options

    async def refuse(*argv, **kwargs):
        assert "private-mcp-" not in str(argv) and "selected-key" not in str(argv)
        path = Path(argv[argv.index("--mcp-config") + 1])
        observed.append(path)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        servers = json.loads(path.read_text())["mcpServers"]
        assert servers["local"]["env"] == {"API_KEY": payload}
        assert servers["remote"]["headers"]["Authorization"] == f"Bearer {payload}"
        if explicit:
            settings = Path(argv[argv.index("--settings") + 1])
            assert settings.parent == path.parent and settings != path
            assert stat.S_IMODE(settings.stat().st_mode) == 0o600
            assert json.loads(settings.read_text())["env"]["ANTHROPIC_API_KEY"] == "selected-key"
        else:
            assert "--settings" not in argv
        raise OSError("synthetic refusal")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    harness = Harness(replace(profile, build_turn_argv=render))
    config = RunConfig(mcp_servers=[])
    harness.validate_configuration(config)
    run = harness.create_run(config)
    try:
        with pytest.raises(OSError, match="synthetic refusal"):
            await run.start("hi", str(tmp_path), credential=_credential() if explicit else None)
    finally:
        await run.stop()
    assert len(observed) == 1 and not observed[0].parent.exists()


async def _settings_path(evidence):
    async with asyncio.timeout(3):
        while not evidence.exists():
            await asyncio.sleep(.01)
    path = Path(evidence.read_text())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    return path


async def test_streaming_settings_persist_until_retirement(settings_harness, tmp_path):
    harness, evidence = settings_harness
    run = harness.create_run(RunConfig(mcp_servers=[]))
    try:
        await run.start("hello", str(tmp_path), credential=_credential())
        path = await _settings_path(evidence)
        assert [event.type async for event in run.stream()] == ["result"]
        assert path.exists(), "a held CLI can reread its settings"
        assert len(list(path.parent.iterdir())) == 2
    finally:
        await run.stop()
    assert not path.parent.exists()


@pytest.mark.parametrize("cancel", [False, True])
async def test_oneshot_settings_cleanup_on_exit_and_cancel(settings_harness, tmp_path, cancel):
    harness, evidence = settings_harness
    task = asyncio.create_task(harness.run_oneshot(OneShotContext(
        prompt="--hang" if cancel else "hello", credential=_credential(), working_dir=str(tmp_path),
    )))
    if cancel:
        path = await _settings_path(evidence)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await task == "OK"
        path = Path(evidence.read_text())
    assert not path.parent.exists()


@pytest.mark.parametrize("oneshot", [False, True])
async def test_settings_cleanup_when_os_spawn_fails(settings_harness, tmp_path, monkeypatch, oneshot, caplog):
    harness, _evidence = settings_harness
    observed = []

    async def fail(*args, **kwargs):
        path = Path(args[args.index("--settings") + 1])
        assert json.loads(path.read_text())["env"]["ANTHROPIC_API_KEY"] == "selected-key"
        observed.append(path)
        raise OSError("synthetic spawn failure")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    if oneshot:
        with pytest.raises(HarnessOneshotError) as caught:
            await harness.run_oneshot(OneShotContext(prompt="hello", credential=_credential()))
        assert caught.value.code == "process_failed"
        assert "OSError: synthetic spawn failure" in caplog.text
        assert not harness.drain_blockers(), "a failed launch with cleaned settings has no remaining writer"
    else:
        run = harness.create_run(RunConfig(mcp_servers=[]))
        with pytest.raises(OSError, match="synthetic"):
            await run.start("hello", str(tmp_path), credential=_credential())
        await run.stop()
    assert observed and all(not path.parent.exists() for path in observed)


@pytest.mark.parametrize("cancel", [False, True])
async def test_oneshot_final_settings_budget_is_configuration_error(settings_harness, monkeypatch, caplog, cancel):
    from server.harness import launch_limits

    harness, _evidence = settings_harness
    authorized, release = asyncio.Event(), asyncio.Event()

    async def authorize():
        authorized.set()
        await release.wait()

    context = OneShotContext(prompt="hello", credential=_credential(), authorize_spawn=authorize)
    assert harness.profile.oneshot is not None
    argv, kwargs = harness.profile.oneshot.build_argv(context, None)
    kwargs.pop("private_settings")
    argv, kwargs = prepare_spawn(argv, kwargs)
    env = kwargs["env"]
    # The placeholder fits exactly; the real path must exceed the same budget.
    budget = (len(argv) + len(env) + 2) * struct.calcsize("P")
    budget += sum(len(os.fsencode(arg)) + 1 for arg in argv)
    budget += sum(len(os.fsencode(f"{key}={value}")) + 1 for key, value in env.items())
    monkeypatch.setattr(launch_limits, "launch_limits", lambda: (1024 * 1024, budget))
    observed = []
    materialize = PrivateSettings.materialize

    def capture(settings, args):
        rendered = materialize(settings, args)
        observed.append(Path(rendered[rendered.index("--settings") + 1]))
        return rendered

    async def forbidden_spawn(*_args, **_kwargs):
        pytest.fail("final configuration refusal must precede OS submission")

    monkeypatch.setattr(PrivateSettings, "materialize", capture)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_spawn)
    task = asyncio.create_task(harness.run_oneshot(context))
    await asyncio.wait_for(authorized.wait(), 3)
    if cancel:
        task.cancel()
        await asyncio.sleep(0)
    release.set()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert observed == []
    else:
        with pytest.raises(HarnessOneshotError, match="Combined arguments/environment") as error:
            await task
        assert error.value.code == "configuration"
        assert observed and all(not path.parent.exists() for path in observed)
    await asyncio.sleep(0)
    assert "retirement failed" not in caplog.text


@pytest.mark.parametrize("oneshot", [False, True])
async def test_cancelled_late_spawn_keeps_settings_until_process_retired(settings_harness, tmp_path, monkeypatch, oneshot):
    harness, evidence = settings_harness
    original = asyncio.create_subprocess_exec
    release = asyncio.Event()

    async def delayed(*args, **kwargs):
        process = await original(*args, **kwargs)
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
    run = harness.create_run(RunConfig(mcp_servers=[]))
    task = asyncio.create_task(
        harness.run_oneshot(OneShotContext(prompt="--hang", credential=_credential(), working_dir=str(tmp_path)))
        if oneshot else run.start("hello", str(tmp_path), credential=_credential())
    )
    path = await _settings_path(evidence)
    task.cancel()
    await asyncio.sleep(0)
    assert path.exists(), "a late process handle still owns its credential input"
    assert len(list(path.parent.iterdir())) == (1 if oneshot else 2)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    if not oneshot:
        await run.stop()
    assert not path.parent.exists()


async def test_oneshot_io_failure_retires_process_and_settings(settings_harness, tmp_path, monkeypatch, caplog):
    harness, evidence = settings_harness
    spawn = asyncio.create_subprocess_exec

    async def fail(size):
        await _settings_path(evidence)
        raise OSError("synthetic pipe failure selected-key west")

    async def broken_stdout(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        monkeypatch.setattr(process.stdout, "readexactly", fail)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", broken_stdout)
    with pytest.raises(HarnessOneshotError) as caught:
        await harness.run_oneshot(OneShotContext(prompt="--hang", credential=_credential(), working_dir=str(tmp_path)))
    assert caught.value.code == "process_failed"
    assert "OSError: synthetic pipe failure [redacted] west" in caplog.text
    assert "selected-key" not in caplog.text
    assert not Path(evidence.read_text()).parent.exists()


async def test_deadline_after_authorization_retires_both_files(settings_harness, tmp_path, monkeypatch):
    harness, _ = settings_harness
    observed = []
    write = PrivateSettings.materialize

    def capture(private, args, **kwargs):
        argv = write(private, args, **kwargs)
        for flag in ("--settings", "--mcp-config"):
            path = Path(argv[argv.index(flag) + 1])
            assert path.exists()
            observed.append(path)
        return argv

    async def authorize():
        run.bind_turn_deadline(0)

    monkeypatch.setattr(PrivateSettings, "materialize", capture)
    run = harness.create_run(RunConfig(mcp_servers=[], authorize_spawn=authorize))
    try:
        with pytest.raises(HarnessDeadlineExceeded):
            await run.start("hello", str(tmp_path), credential=_credential())
    finally:
        await run.stop()
    assert len(observed) == 2 and all(not path.parent.exists() for path in observed)


@pytest.mark.parametrize("oneshot", [False, True])
async def test_authorization_refusal_creates_no_settings(settings_harness, tmp_path, monkeypatch, oneshot):
    harness, _evidence = settings_harness

    async def denied():
        raise ValueError("credential revoked before spawn")

    def unexpected(*_args):
        pytest.fail("authorization must precede materializing private credentials")

    monkeypatch.setattr(PrivateSettings, "materialize", unexpected)
    run = harness.create_run(RunConfig(mcp_servers=[], authorize_spawn=denied))
    try:
        with pytest.raises(Exception, match="credential revoked"):
            if oneshot:
                await harness.run_oneshot(OneShotContext(prompt="hello", credential=_credential(), authorize_spawn=denied))
            else:
                await run.start("hello", str(tmp_path), credential=_credential())
    finally:
        await run.stop()


async def test_cancelled_settings_before_submission_does_not_block_shutdown(settings_harness, monkeypatch):
    harness, _ = settings_harness
    materialize = PrivateSettings.materialize
    paths = []

    def cancel(settings, argv):
        result = materialize(settings, argv)
        paths.append(Path(result[result.index("--settings") + 1]))
        raise asyncio.CancelledError

    monkeypatch.setattr(PrivateSettings, "materialize", cancel)
    with pytest.raises(asyncio.CancelledError):
        await harness.run_oneshot(OneShotContext(prompt="hello", credential=_credential()))
    assert paths and not paths[0].parent.exists()
    assert not harness.drain_blockers()
    await harness.shutdown()


async def test_schedule_parser_masks_one_shot_settings_write_error(settings_harness, tmp_path, monkeypatch, caplog):
    from server.schedule_ai import ScheduleParseError, parse_schedule_text

    harness, _ = settings_harness

    def refuse(values, stream):
        raise OSError("write failure west " + values["env"]["ANTHROPIC_API_KEY"])

    monkeypatch.setattr(json, "dump", refuse)
    with pytest.raises(ScheduleParseError, match="Couldn't reach the AI"):
        await parse_schedule_text("remind me tomorrow", harness=harness, credential=_credential(), working_dir=str(tmp_path))
    assert "OSError: write failure west [redacted]" in caplog.text
    assert "selected-key" not in caplog.text
    assert not harness.drain_blockers()


def test_partial_settings_write_rolls_back(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    settings = PrivateSettings({1: {"env": {"ANTHROPIC_API_KEY": "selected-key"}}, 2: {"mcpServers": {}}})
    dump = json.dump

    def failed_write(values, stream):
        if "env" in values:
            return dump(values, stream)
        raise OSError("synthetic settings write failure")

    monkeypatch.setattr(json, "dump", failed_write)
    with pytest.raises(OSError, match="synthetic settings write failure"):
        settings.materialize(["claude", "<settings>", "<mcp-config>"])
    assert list(tmp_path.iterdir()) == []
