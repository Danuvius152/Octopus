"""Discovery and text preparation share one authorized process boundary."""

import asyncio
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from server import process_groups
from server.db.base import DatabaseBusy
from server.harness import (
    Harness,
    HarnessOneshotError,
    OneshotAdapter,
    OneShotContext,
    get_harness,
)
from server.harness.model_settings import ModelOption, ModelSettings
from server.harness.private_settings import PrivateSettings
from server.harness.profile import PARSER_TEXT, PreparedOneshot
from server.process_groups import group_exists


async def _probe_catalog(credential, working_dir, model, run_probe):
    async def read(process):
        out, _ = await process.communicate()
        return out.decode().strip()

    offered = await run_probe([sys.executable, "-c", "print('candidate')"], {}, read)
    return ModelSettings(models=[ModelOption(offered, offered, service_tier_support="unsupported")])


def discovery_harness(*, shared=False):
    identity = (lambda _: "fixture-runtime") if shared else None
    return Harness(replace(get_harness("codex").profile, discover_model_settings=_probe_catalog,
                           model_discovery_identity=identity))


async def test_discovery_requires_a_probe_authorizer():
    harness = discovery_harness()
    with pytest.raises(HarnessOneshotError) as error:
        await harness.discover_model_settings()
    assert error.value.code == "unauthorized"
    assert not harness.drain_blockers()

    async def authorize():
        return None

    catalog = await harness.discover_model_settings(authorize_spawn=authorize)
    assert [(item.id, item.reasoning_effort_support, item.service_tier_support) for item in catalog.models] == [
        ("candidate", "unknown", "unsupported"),
    ]
    assert not harness.drain_blockers()


async def test_explicit_refresh_prevents_older_authority_from_refilling_discovery_cache():
    original_started = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def discover(credential, working_dir, model, run_probe):
        nonlocal count
        count += 1
        effort = "high"
        if count == 1:
            original_started.set()
            await release.wait()
            effort = "low"
        return ModelSettings(reasoning_efforts=[effort])

    profile = replace(discovery_harness(shared=True).profile, discover_model_settings=discover)
    harness = Harness(profile)
    before = asyncio.create_task(harness.discover_model_settings(scope="workspace", flight_authority="older"))
    try:
        await asyncio.wait_for(original_started.wait(), 2)
        revised = await harness.discover_model_settings(scope="workspace", flight_authority="newer", refresh=True)
        assert revised.reasoning_efforts == ["high"]
    finally:
        release.set()
    assert (await before).reasoning_efforts == ["low"]
    cached = await harness.discover_model_settings(scope="workspace", flight_authority="reader")
    assert cached.reasoning_efforts == ["high"]
    assert count == 2


@pytest.mark.parametrize("invalidate", ["cancel", "shutdown"])
@pytest.mark.parametrize("shared", [False, True])
async def test_probe_cancelled_during_authorization_never_submits_spawn(monkeypatch, invalidate, shared):
    entered, release = asyncio.Event(), asyncio.Event()
    harness = discovery_harness(shared=shared)
    launches = []
    spawn = asyncio.create_subprocess_exec

    async def notice_launch(*argv, **options):
        launches.append(argv)
        return await spawn(*argv, **options)

    async def authorize():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", notice_launch)
    waiting = asyncio.create_task(harness.discover_model_settings(authorize_spawn=authorize, scope="fixture"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if invalidate == "shutdown":
            harness.begin_shutdown()
        else:
            waiting.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiting, 3)
        await harness.shutdown()
        assert not launches
        assert not harness.drain_blockers()
    finally:
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        await harness.shutdown()


async def test_discovery_shutdown_retires_a_process_after_its_handle_arrives(monkeypatch):
    harness = discovery_harness()
    real_spawn = asyncio.create_subprocess_exec
    captured = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def late_handle(*argv, **options):
        process = await real_spawn(sys.executable, "-c", "import time; time.sleep(30)", **options)
        captured.set_result(process)
        await release.wait()
        return process

    async def authorize():
        return None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", late_handle)
    discover = asyncio.create_task(harness.discover_model_settings(authorize_spawn=authorize))
    try:
        process = await asyncio.wait_for(captured, 2)
        harness.begin_shutdown()
        assert harness.drain_blockers()
        assert group_exists(process.pid)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(discover, 3)
        await harness.shutdown()
        assert not group_exists(process.pid)
        assert not harness.drain_blockers()
    finally:
        release.set()
        await asyncio.gather(discover, return_exceptions=True)
        await harness.shutdown()


@pytest.mark.parametrize("shared", [False, True])
async def test_discovery_deadline_never_releases_a_late_authorization_to_spawn(monkeypatch, shared):
    entered, release, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    harness = discovery_harness(shared=shared)
    launches = []
    spawn = asyncio.create_subprocess_exec

    async def notice_launch(*argv, **options):
        launches.append(argv)
        return await spawn(*argv, **options)

    async def authorize():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        returned.set()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", notice_launch)
    waiting = asyncio.create_task(harness.discover_model_settings(authorize_spawn=authorize, timeout=0.2, scope="fixture"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(HarnessOneshotError) as error:
            await asyncio.wait_for(waiting, 1)
        assert error.value.code == "timeout"
        assert not harness.drain_blockers()
        release.set()
        await asyncio.wait_for(returned.wait(), 2)
        assert not launches
    finally:
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        await harness.shutdown()


async def test_cancelled_spawn_result_cannot_prove_a_submitted_process_retired(monkeypatch):
    spawn = asyncio.create_subprocess_exec
    child = None

    async def lose_handle(*argv, **options):
        nonlocal child
        child = await spawn(sys.executable, "-c", "import time; time.sleep(30)", **options)
        raise asyncio.CancelledError

    async def authorize():
        return None

    harness = discovery_harness()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lose_handle)
    try:
        with pytest.raises(RuntimeError, match="retirement remains unconfirmed"):
            await harness.discover_model_settings(authorize_spawn=authorize)
        assert child is not None and group_exists(child.pid)
        assert harness.drain_blockers()
    finally:
        if child is not None:
            child.kill()
            await child.communicate()


async def test_directory_cleanup_failure_after_start_waits_for_process_retirement(tmp_path, monkeypatch):
    harness = discovery_harness()
    spawn = asyncio.create_subprocess_exec
    wait_group_exit = process_groups.wait_group_exit
    exit_check, release = asyncio.Event(), asyncio.Event()
    child = None

    async def spawn_child(*argv, **options):
        nonlocal child
        child = await spawn(sys.executable, "-c", "import time; time.sleep(30)", **options)
        return child

    @contextmanager
    def directory():
        descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield descriptor
        finally:
            os.close(descriptor)
            assert child is not None and group_exists(child.pid)
            assert harness.drain_blockers()
            raise OSError("directory cleanup failed")

    async def authorize():
        return directory()

    async def hold_exit_check(*args, **kwargs):
        exit_check.set()
        await release.wait()
        await wait_group_exit(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_child)
    monkeypatch.setattr(process_groups, "wait_group_exit", hold_exit_check)
    waiting = asyncio.create_task(harness.discover_model_settings(working_dir=str(tmp_path), authorize_spawn=authorize))
    try:
        await asyncio.wait_for(exit_check.wait(), 1)
        assert harness.drain_blockers() and not waiting.done()
        release.set()
        with pytest.raises(OSError, match="directory cleanup failed"):
            await asyncio.wait_for(waiting, 2)
        assert child is not None and not group_exists(child.pid)
        assert not harness.drain_blockers()
    finally:
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        if child is not None and child.returncode is None:
            child.kill()
            await child.communicate()


@pytest.mark.parametrize("prepared", [False, True])
async def test_oneshot_distinguishes_authorization_wait_failure_from_output_timeout(prepared):
    outage = DatabaseBusy("database authorization wait exceeded")

    async def prepare(ctx, probe):
        return PreparedOneshot(lambda launch: True)

    async def busy():
        raise outage

    async def authorized():
        return None

    strict = OneshotAdapter.strict(lambda ctx: ([sys.executable, "-c", "import time; time.sleep(30)"], {}), str)
    adapter = replace(strict, prepare=prepare) if prepared else strict
    harness = Harness(replace(get_harness("codex").profile, oneshot=adapter))
    with pytest.raises(DatabaseBusy) as failure:
        await harness.run_oneshot(OneShotContext("prompt", authorize_spawn=busy))
    assert failure.value is outage
    with pytest.raises(HarnessOneshotError) as timeout:
        await harness.run_oneshot(OneShotContext("prompt", authorize_spawn=authorized), timeout=0.2)
    assert timeout.value.code == "timeout"
    assert not harness.drain_blockers()


async def test_prepared_oneshot_requires_explicit_cwd_authorization_before_creating_it(tmp_path):
    model_cwd = tmp_path / "unapproved"
    marker = tmp_path / "model-started"
    verified = []

    async def authorize():
        return None

    def verify(launch):
        verified.append(launch)
        return True

    async def prepare(ctx, probe):
        return PreparedOneshot(verify)

    def build(ctx, prepared):
        script = f"from pathlib import Path; Path({str(marker)!r}).touch(); print('ok')"
        return [sys.executable, "-c", script], {"cwd": ctx.working_dir}

    adapter = OneshotAdapter("permission_denied_headless", build, str.strip, prepare)
    harness = Harness(replace(get_harness("codex").profile, oneshot=adapter))
    ctx = OneShotContext("prompt", working_dir=str(model_cwd), authorize_spawn=authorize, accepted_isolations=PARSER_TEXT)
    with pytest.raises(HarnessOneshotError) as failure:
        await harness.run_oneshot(ctx)
    assert failure.value.code == "unauthorized"
    assert not model_cwd.exists() and not marker.exists() and not verified
    assert not harness.drain_blockers()


async def test_strict_oneshot_keeps_its_output_budget_after_authorization():
    entered, release = asyncio.Event(), asyncio.Event()

    async def authorize():
        entered.set()
        await release.wait()

    adapter = OneshotAdapter.strict(lambda ctx: ([sys.executable, "-c", "print('ok')"], {}), str.strip)
    harness = Harness(replace(get_harness("codex").profile, oneshot=adapter))
    waiting = asyncio.create_task(harness.run_oneshot(OneShotContext("prompt", authorize_spawn=authorize), timeout=0.2))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.sleep(0.25)
        assert not waiting.done()
        release.set()
        assert await asyncio.wait_for(waiting, 2) == "ok"
    finally:
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        await harness.shutdown()


@pytest.mark.parametrize("outcome", ["strict_policy", "premise_drift", "executable_override", "classified", "success"])
async def test_headless_recipe_is_checked_at_final_spawn_and_classified_after_retirement(tmp_path, monkeypatch, outcome):
    marker = tmp_path / "spawned"
    evidence = []
    authorizations = []
    processes = []
    spawn = asyncio.create_subprocess_exec

    @contextmanager
    def bound_directory():
        descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield descriptor
        finally:
            os.close(descriptor)

    async def authorize():
        authorizations.append(None)
        return bound_directory()

    async def observe_spawn(*argv, **options):
        process = await spawn(*argv, **options)
        processes.append(process)
        return process

    def verify(launch):
        assert Path(launch.cwd).samefile(tmp_path)
        assert launch.argv[0] == sys.executable
        assert str(Path(sys.executable).parent) in launch.environment["PATH"].split(os.pathsep)
        settings = Path(launch.private_settings_path)
        assert settings.stat().st_mode & 0o777 == 0o600
        assert json.loads(settings.read_text()) == {"synthetic": True}
        evidence.append(settings)
        return launch.environment["RECIPE"] == "approved"

    async def prepare(ctx, probe):
        await _probe_catalog(ctx.credential, ctx.working_dir, ctx.model, probe)
        return PreparedOneshot(verify)

    def build(ctx, prepared):
        assert prepared is not None
        options = {
            "cwd": ctx.working_dir, "private_settings": PrivateSettings(3, {"synthetic": True}),
            "env": {"PATH": "/bin", "RECIPE": "drift" if outcome == "premise_drift" else "approved"},
        }
        if outcome == "executable_override":
            options["executable"] = "/bin/true"
        script = (f"from pathlib import Path; Path({str(marker)!r}).touch(); print('ok'); "
                  f"raise SystemExit({int(outcome == 'classified')})")
        return [sys.executable, "-c", script, "settings"], options

    def classify(exit_code, stdout, stderr):
        assert len(processes) == 2 and all(not group_exists(process.pid) for process in processes)
        assert all(not path.parent.exists() for path in evidence)
        return "auth_required" if exit_code else None

    adapter = OneshotAdapter("permission_denied_headless", build, str.strip, prepare, classify)
    harness = Harness(replace(get_harness("codex").profile, oneshot=adapter))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", observe_spawn)
    ctx = OneShotContext("prompt", working_dir=str(tmp_path), authorize_spawn=authorize)
    if outcome != "strict_policy":
        ctx = replace(ctx, accepted_isolations=PARSER_TEXT)
    if outcome == "success":
        assert await harness.run_oneshot(ctx) == "ok"
    else:
        with pytest.raises(HarnessOneshotError) as error:
            await harness.run_oneshot(ctx)
        assert error.value.code == {
            "strict_policy": "unsupported", "premise_drift": "isolation_unavailable",
            "executable_override": "isolation_unavailable", "classified": "auth_required",
        }[outcome]
    assert marker.exists() == (outcome in {"success", "classified"})
    assert len(authorizations) == {"strict_policy": 0, "executable_override": 1}.get(outcome, 2)
    assert all(not path.parent.exists() for path in evidence)
    assert not harness.drain_blockers()
