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
from server.harness import harness as harness_module
from server.harness.model_settings import ModelOption, ModelSettings
from server.harness.private_settings import PrivateSettings
from server.harness.profile import PARSER_TEXT, PreparedOneshot
from server.process_groups import group_exists


async def _read_probe_catalog(run_probe):
    async def read(process):
        out, _ = await process.communicate()
        return out.decode().strip()

    offered = await run_probe([sys.executable, "-c", "print('candidate')"], {}, read)
    return ModelSettings(models=[ModelOption(offered, offered, service_tier_support="unsupported")])


async def _probe_catalog(credential, working_dir, model, run_probe, authorize):
    return await _read_probe_catalog(run_probe)


def discovery_harness(*, shared=False):
    identity = (lambda _, *, executable=None, env=None: "fixture-runtime") if shared else None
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


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, 4 * 1024 * 1024 + 1])
async def test_probe_rejects_invalid_stream_limits_before_authorization(limit):
    async def authorize():
        pytest.fail("Invalid limits must not reach launch authorization")

    async def discover(credential, working_dir, model, probe, authorize):
        return await probe([sys.executable, "-c", "pass"], {}, lambda process: process.wait(), stream_limit=limit)

    harness = Harness(replace(discovery_harness().profile, discover_model_settings=discover))
    with pytest.raises(HarnessOneshotError) as error:
        await harness.discover_model_settings(authorize_spawn=authorize)
    assert error.value.code == "configuration"
    assert not harness.drain_blockers()


async def test_probe_stream_limit_applies_only_to_the_requesting_process():
    async def authorize():
        return None

    async def read(process):
        return await process.stdout.readline()

    async def discover(credential, working_dir, model, probe, authorize):
        argv = [sys.executable, "-c", "print('x' * 65537)"]
        assert len(await probe(argv, {}, read, stream_limit=4 * 1024 * 1024)) == 65538
        with pytest.raises(ValueError):
            await probe(argv, {}, read)
        return ModelSettings()

    harness = Harness(replace(discovery_harness().profile, discover_model_settings=discover))
    await harness.discover_model_settings(authorize_spawn=authorize)
    assert not harness.drain_blockers()


async def test_explicit_refresh_prevents_older_authority_from_refilling_discovery_cache():
    original_started = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def discover(credential, working_dir, model, run_probe, authorize):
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


async def test_antigravity_complete_refusal_supersedes_earlier_acp_launch_even_when_requested_first():
    entered, release = asyncio.Event(), asyncio.Event()
    probes = 0

    async def discover(credential, working_dir, model, run_probe, authorize):
        nonlocal probes
        probes += 1
        refused = probes == 1

        async def collect(process):
            assert await process.wait() == 0
            return ModelSettings(
                models=[ModelOption("host", "Host"), ModelOption("target", "Target")],
                models_verified=True, selected_model_verified=not refused,
                default_model="host", default_reasoning_effort="low",
                catalog_error="Antigravity could not verify the selected model." if refused else None,
            )

        return await run_probe([sys.executable, "-c", "pass"], {}, collect, interactive=True)

    async def wait_for_authorization():
        entered.set()
        await release.wait()

    async def authorize():
        return None

    profile = replace(get_harness("antigravity-cli").profile, discover_model_settings=discover,
                      model_discovery_identity=lambda _, *, executable=None, env=None: "host-revision")
    harness = Harness(profile)
    query = {"scope": "workspace", "model": "target"}
    pending = asyncio.create_task(harness.discover_model_settings(
        **query, refresh=True, flight_authority="directory", authorize_spawn=wait_for_authorization,
    ))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        approved = await harness.discover_model_settings(
            **query, refresh=True, flight_authority="draft", authorize_spawn=authorize,
        )
        assert approved.check_current().selected_model_verified is True
    finally:
        release.set()
        refused = await pending
    assert refused.check_current().selected_model_verified is False
    with pytest.raises(HarnessOneshotError, match="model directory changed"):
        approved.check_current()
    saved = await harness.discover_model_settings(**query, cached_only=True)
    assert saved.check_current().selected_model_verified is False
    assert probes == 2


async def test_antigravity_complete_refusal_stays_current_when_newer_refresh_only_returns_candidates():
    entered, release = asyncio.Event(), asyncio.Event()
    probes = 0

    async def discover(credential, working_dir, model, run_probe, authorize):
        nonlocal probes
        probes += 1
        offered = [ModelOption("host", "Host"), ModelOption("target", "Target")]
        if probes == 3:
            return ModelSettings(models=offered, models_verified=False, catalog_error="Host login unavailable")
        refused = probes == 2
        if refused:
            entered.set()
            await release.wait()
        return ModelSettings(
            models=offered, models_verified=True, selected_model_verified=not refused,
            default_model="host", default_reasoning_effort="low",
            catalog_error="Antigravity could not verify the selected model." if refused else None,
        )

    profile = replace(get_harness("antigravity-cli").profile, discover_model_settings=discover)
    harness = Harness(profile)
    query = {"scope": "workspace", "model": "target"}
    approved = (await harness.discover_model_settings(**query)).check_current()
    assert approved.selected_model_verified is True
    pending = asyncio.create_task(harness.discover_model_settings(**query, refresh=True, flight_authority="directory"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        candidates = await harness.discover_model_settings(**query, refresh=True, flight_authority="draft")
        assert candidates.check_current().models_verified is False
    finally:
        release.set()
        refused = await pending
    assert refused.check_current().selected_model_verified is False
    with pytest.raises(HarnessOneshotError, match="model directory changed"):
        approved.check_current()
    saved = await harness.discover_model_settings(**query, cached_only=True)
    assert saved.check_current().selected_model_verified is False
    assert probes == 3


async def test_antigravity_late_probe_cannot_republish_a_rejection_evicted_from_the_directory():
    entered = asyncio.Event()
    release = asyncio.Event()
    target_requests = 0

    async def discover(credential, working_dir, model, run_probe, authorize):
        nonlocal target_requests
        verified = True
        if model == "target":
            target_requests += 1
            verified = target_requests == 1
            if verified:
                entered.set()
                await release.wait()
        return ModelSettings(
            models=[ModelOption("fixture", "Fixture")], default_model="fixture",
            default_reasoning_effort="low", models_verified=True, selected_model_verified=verified,
            catalog_error=None if verified else "Antigravity could not verify the selected model.",
        )

    profile = replace(get_harness("antigravity-cli").profile, discover_model_settings=discover)
    harness = Harness(profile)
    old = asyncio.create_task(harness.discover_model_settings(scope="workspace", model="target", flight_authority="first"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        result = await harness.discover_model_settings(scope="workspace", model="target", flight_authority="second")
        assert result.selected_model_verified is False
        for index in range(harness_module._MODEL_CACHE_SIZE):
            await harness.discover_model_settings(scope="workspace", model=f"other-{index}")
    finally:
        release.set()
    delayed = await old
    with pytest.raises(HarnessOneshotError, match="model directory changed"):
        delayed.check_current()
    latest = await harness.discover_model_settings(scope="workspace", model="target")
    assert latest.selected_model_verified is False
    assert target_requests == 3


async def test_antigravity_probe_cannot_republish_old_host_defaults_after_other_scope_eviction():
    entered = asyncio.Event()
    release = asyncio.Event()

    async def discover(credential, working_dir, model, run_probe, authorize, *, defaults_only=False):
        effort = "high"
        if model == "old-target":
            effort = "low"
            entered.set()
            await release.wait()
        return ModelSettings(
            models=[ModelOption("fixture", "Fixture")], default_model="fixture",
            default_reasoning_effort=effort, models_verified=True, selected_model_verified=True,
        )

    profile = replace(get_harness("antigravity-cli").profile, discover_model_settings=discover)
    harness = Harness(profile)
    old = asyncio.create_task(harness.discover_model_settings(scope="workspace", model="old-target"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        newer = await harness.discover_model_settings(scope="workspace", model="new-target")
        assert newer.default_reasoning_effort == "high"
        for index in range(harness_module._MODEL_CACHE_SIZE):
            await harness.discover_model_settings(scope=f"other-{index}", model="new-target")
    finally:
        release.set()
    delayed = await old
    with pytest.raises(HarnessOneshotError, match="native model defaults changed"):
        delayed.check_current()
    resume = await harness.discover_model_settings(scope="workspace", model="", native_defaults_only=True)
    assert resume.native_evidence is not None and resume.native_evidence.defaults.reasoning_effort == "high"


async def test_catalog_and_bound_defaults_share_probe_capacity_and_release_it_on_cancel(tmp_path):
    started = asyncio.Queue()
    release = asyncio.Event()
    cancelled = asyncio.Event()

    async def discover(credential, working_dir, model, run_probe, authorize, *, defaults_only=False):
        started.put_nowait(defaults_only)
        try:
            await release.wait()
        except asyncio.CancelledError:
            if defaults_only:
                cancelled.set()
            raise
        return ModelSettings(default_model="fixture", default_reasoning_effort="low")

    profile = replace(get_harness("antigravity-cli").profile, discover_model_settings=discover,
                      turn_binary=lambda: sys.executable)
    harness = Harness(profile)
    binding = profile.capture_execution_binding(str(tmp_path), sys.executable)

    async def bound(scope):
        return await harness.discover_model_settings(
            scope=scope, working_dir=str(tmp_path), model="", native_defaults_only=True, execution_binding=binding,
        )

    catalogues = [asyncio.create_task(harness.discover_model_settings(scope=f"catalog-{index}")) for index in range(31)]
    cold = asyncio.create_task(bound("original-cold"))
    replacement = None
    try:
        async with asyncio.timeout(3):
            modes = [await started.get() for _ in range(32)]
            assert sum(modes) == 1
            with pytest.raises(HarnessOneshotError, match="Model discovery is busy"):
                await harness.discover_model_settings(scope="another-catalog")
            with pytest.raises(HarnessOneshotError, match="Model discovery is busy"):
                await bound("another-cold")
            cold.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cold
            await cancelled.wait()
            # Let the original producer's completion callback release the slot.
            await asyncio.sleep(0)
            replacement = asyncio.create_task(bound("another-cold"))
            assert await started.get() is True
    finally:
        release.set()
        await asyncio.gather(*catalogues, cold, *([replacement] if replacement is not None else []), return_exceptions=True)
    result = await replacement
    assert result.native_evidence is not None and result.native_evidence.defaults.model == "fixture"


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
        with pytest.raises(RuntimeError, match="retirement remains unconfirmed"):
            await harness.shutdown(timeout=0)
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


@pytest.mark.parametrize("failure", [ProcessLookupError, PermissionError])
async def test_probe_group_signal_failure_controls_shutdown_proof(monkeypatch, failure):
    harness = discovery_harness()
    killpg = os.killpg
    signals = []

    def signal_group(pgid, sig):
        if not sig:
            return killpg(pgid, sig)
        signals.append(pgid)
        raise failure("group signal failed")

    async def authorize():
        return None

    monkeypatch.setattr(os, "killpg", signal_group)
    discovery = harness.discover_model_settings(authorize_spawn=authorize)
    if failure is ProcessLookupError:
        assert (await discovery).models[0].id == "candidate"
        await harness.shutdown()
        assert not harness.drain_blockers()
    else:
        with pytest.raises(HarnessOneshotError) as error:
            await discovery
        assert error.value.code == "exit_failed"
        with pytest.raises(PermissionError, match="group signal failed"):
            await harness.shutdown()
        assert harness.drain_blockers()
    assert len(signals) == 1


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
        with pytest.raises(HarnessOneshotError) as failed:
            await harness.discover_model_settings(authorize_spawn=authorize)
        assert failed.value.code == "exit_failed"
        assert child is not None and group_exists(child.pid)
        assert harness.drain_blockers()
    finally:
        if child is not None:
            child.kill()
            await child.communicate()


@pytest.mark.parametrize("cancel_at", ["collect", "retire"])
async def test_probe_observer_cancellation_survives_failed_retirement(monkeypatch, cancel_at):
    entered = asyncio.Event()
    release = asyncio.Event()
    exit_group = process_groups.wait_group_exit

    async def fail(pid, **kwargs):
        await exit_group(pid, **kwargs)
        entered.set()
        await release.wait()
        raise RuntimeError("exit failed")

    async def discover(credential, working_dir, model, probe, authorize):
        async def collect(process):
            await process.wait()
            if cancel_at == "collect":
                entered.set()
                await release.wait()
            return ModelSettings()

        return await probe([sys.executable, "-c", "pass"], {}, collect)

    async def authorize():
        return None

    monkeypatch.setattr(process_groups, "wait_group_exit", fail)
    harness = Harness(replace(discovery_harness().profile, discover_model_settings=discover))
    request = asyncio.create_task(harness.discover_model_settings(authorize_spawn=authorize))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        request.cancel("reader left")
        release.set()
        with pytest.raises(asyncio.CancelledError, match="reader left"):
            await request
        with pytest.raises(RuntimeError, match="exit failed"):
            await harness.shutdown()
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)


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
        await _read_probe_catalog(probe)
        return PreparedOneshot(verify)

    def build(ctx, prepared):
        assert prepared is not None
        options = {
            "cwd": ctx.working_dir, "private_settings": PrivateSettings({3: {"synthetic": True}}),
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
