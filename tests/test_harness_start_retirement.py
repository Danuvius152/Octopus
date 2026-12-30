"""Startup retirement through the original Harness APIs and real OS pipes."""

import asyncio
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.pytest_capabilities import REQUIREMENTS, reason
from server.harness import (
    Harness,
    HarnessOneshotError,
    OneShotContext,
    RunConfig,
    get_harness,
)
from server.harness.private_settings import PrivateSettings
from server.mcp_identity import close_work
from server.process_groups import (
    group_exists,
    group_has_live_members_after_kill,
    wait_group_exit,
)
from tests.harness_profiles import oneshot_with_builder, process_profile


@pytest.mark.skipif(not REQUIREMENTS["linux-procfs"].available(), reason=reason("linux-procfs"))
async def test_group_exit_accepts_only_exited_members_then_an_empty_group():
    with subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True) as child:
        # Keep the sole member waitable so PID 1 and subreaper timing cannot
        # collapse this case into the empty-group control below.
        await asyncio.to_thread(os.waitid, os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        assert group_exists(child.pid)
        await wait_group_exit(child.pid, timeout=1, after_kill=True)
    assert not group_exists(child.pid)
    await wait_group_exit(child.pid, timeout=1)


@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
async def test_cancelled_oneshot_drains_output_from_a_late_process_handle(tmp_path, monkeypatch, pipe):
    original_spawn = asyncio.create_subprocess_exec
    spawned = asyncio.get_running_loop().create_future()
    release_handle = asyncio.Event()

    async def delayed_handle(*argv, **kwargs):
        process = await original_spawn(*argv, **kwargs)
        spawned.set_result(process)
        await release_handle.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_handle)
    descriptor = 1 if pipe == "stdout" else 2
    script = f"import os,time\nfor _ in range(192): os.write({descriptor}, b'x'*65536)\ntime.sleep(60)"
    profile = process_profile(
        get_harness("codex").profile,
        oneshot=oneshot_with_builder(get_harness("codex").profile, lambda ctx: ([sys.executable, "-c", script], {"cwd": str(tmp_path)})),
    )
    harness = Harness(profile)
    invocation = asyncio.create_task(harness.run_oneshot(OneShotContext(prompt="late output")))
    process = await asyncio.wait_for(spawned, 3)
    try:
        async with asyncio.timeout(5):
            # Observe actual asyncio pipe backpressure. Some hosts hide the
            # kernel wait channel, so /proc/wchan cannot establish this fact.
            while not getattr(process, pipe)._paused:
                await asyncio.sleep(.01)
        invocation.cancel("stop original work")
        await asyncio.sleep(0)
        assert harness.drain_blockers(), "The pending spawn must retain its original owner."
        release_handle.set()
        with pytest.raises(asyncio.CancelledError, match="stop original work"):
            async with asyncio.timeout(3):
                await invocation
        assert process.returncode is not None
        assert not group_has_live_members_after_kill(process.pid)
        assert process.stdout.at_eof() and process.stderr.at_eof()
        await asyncio.wait_for(process.wait(), 1)
        assert not harness.drain_blockers()
        await harness.shutdown()
    finally:
        if not invocation.done():
            invocation.cancel()
            await asyncio.sleep(0)
        release_handle.set()
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
        # On a regression, release transport backpressure so the test's real
        # child and original retirement operation can still finish.
        for stream in (process.stdout, process.stderr):
            while await stream.read(65536):
                pass
        await process.wait()
        await asyncio.gather(invocation, return_exceptions=True)


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
@pytest.mark.parametrize("stop_at", ["start_waiter", "retirement", "closed_work", "retire_then_cancel"])
async def test_run_retires_a_backpressured_process_before_normal_readers(
    tmp_path, monkeypatch, backend, pipe, stop_at,
):
    original_spawn = asyncio.create_subprocess_exec
    spawned = asyncio.get_running_loop().create_future()
    release_handle = asyncio.Event()

    async def delayed_handle(*argv, **kwargs):
        process = await original_spawn(*argv, **kwargs)
        spawned.set_result(process)
        await release_handle.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_handle)
    descriptor = 1 if pipe == "stdout" else 2
    script = f"import os,time\nfor _ in range(192): os.write({descriptor}, b'x'*65536)\ntime.sleep(60)"
    profile = process_profile(
        get_harness(backend).profile,
        build_turn_argv=lambda ctx: ([sys.executable, "-c", script], {"cwd": str(tmp_path)}),
    )
    run = Harness(profile).create_run(RunConfig(work_id=f"late-{tmp_path.name}"))
    starting = asyncio.create_task(run.start("late output", str(tmp_path)))
    process = await asyncio.wait_for(spawned, 3)
    try:
        async with asyncio.timeout(5):
            while not getattr(process, pipe)._paused:
                await asyncio.sleep(.01)
        if stop_at in {"retirement", "retire_then_cancel"}:
            run.retire()
            await asyncio.sleep(0)  # The original retirement now owns the pending spawn.
        if stop_at in {"start_waiter", "retire_then_cancel"}:
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
        elif stop_at == "closed_work":
            close_work(run.work_id)
        assert run.retirement_state == "pending"
        release_handle.set()
        async with asyncio.timeout(6):
            with pytest.raises(asyncio.CancelledError):
                await starting
            await run.stop()
        assert run.retirement_state == "proven"
        assert not run.is_alive()
        assert process.returncode is not None
        assert not group_has_live_members_after_kill(process.pid)
        assert process.stdout.at_eof() and process.stderr.at_eof()
        await asyncio.wait_for(process.wait(), 1)
    finally:
        if not starting.done():
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
        release_handle.set()
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
        for stream in (process.stdout, process.stderr):
            while await stream.read(65536):
                pass
        await process.wait()
        await asyncio.gather(run.stop(), return_exceptions=True)


@pytest.mark.parametrize("kind", ["oneshot", "run"])
@pytest.mark.parametrize("timing", ["ordinary", "cancelled"])
@pytest.mark.parametrize("failure", ["missing_binary", "vanished_cwd", "transport"])
async def test_definitive_spawn_failure_does_not_become_retirement_failure(
    tmp_path, monkeypatch, kind, timing, failure, caplog,
):
    original_spawn = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()
    cwd = tmp_path / "working"
    argv = [str(tmp_path / "missing")] if failure == "missing_binary" else [sys.executable, "-c", "pass"]

    async def controlled_spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        if failure == "transport":
            raise RuntimeError("OS launch transport unavailable")
        return await original_spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", controlled_spawn)
    profile = process_profile(
        get_harness("codex").profile,
        build_turn_argv=lambda ctx: (argv, {"cwd": str(cwd)}),
        oneshot=oneshot_with_builder(get_harness("codex").profile, lambda ctx: (argv, {"cwd": str(cwd)})),
    )
    harness = Harness(profile)
    run = harness.create_run()
    invocation = asyncio.create_task(
        harness.run_oneshot(OneShotContext(prompt="failed start")) if kind == "oneshot"
        else run.start("failed start", str(cwd)),
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if failure == "vanished_cwd":
            cwd.rmdir()  # Remove it after prepare_spawn, at the real OS boundary.
        if timing == "cancelled":
            invocation.cancel("cancel launch")
            await asyncio.sleep(0)
            if kind == "run":
                await asyncio.gather(invocation, return_exceptions=True)
                assert run.retirement_state == "pending"
            else:
                assert harness.drain_blockers()
        release.set()
        expected = (asyncio.CancelledError,) if timing == "cancelled" else (FileNotFoundError, HarnessOneshotError, RuntimeError)
        with pytest.raises(expected) as raised:
            async with asyncio.timeout(3):
                await invocation
        assert "retirement" not in str(raised.value), "A completed failed launch has no process to reap."
        if kind == "run":
            await asyncio.wait_for(run.stop(), 2)
            assert run.retirement_state == "proven"
        else:
            assert not harness.drain_blockers()
            await harness.shutdown()
        if failure == "transport":
            assert "OS launch transport unavailable" in caplog.text
    finally:
        release.set()
        await asyncio.gather(invocation, return_exceptions=True)
        if kind == "run":
            await asyncio.gather(run.stop(), return_exceptions=True)


@pytest.mark.parametrize("kind", ["oneshot", "run"])
async def test_failed_launch_still_exposes_private_settings_cleanup_failure(tmp_path, monkeypatch, kind):
    original_spawn = asyncio.create_subprocess_exec
    private = PrivateSettings({1: {"test": True}})
    captured = []

    async def fail_with_unremovable_settings(*argv, **kwargs):
        directory = Path(argv[1]).parent
        captured.append(directory)
        directory.chmod(0o500)  # Real unlink failure, independent of spawn failure.
        return await original_spawn(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_with_unremovable_settings)

    def render(ctx):
        return [str(tmp_path / "missing"), "settings-placeholder"], {"private_settings": private}

    profile = process_profile(get_harness("codex").profile, build_turn_argv=render, oneshot=oneshot_with_builder(get_harness("codex").profile, render))
    harness = Harness(profile)
    run = harness.create_run()
    try:
        if kind == "oneshot":
            with pytest.raises(HarnessOneshotError) as failed:
                await harness.run_oneshot(OneShotContext(prompt="cleanup failure"))
            assert failed.value.code == "exit_unconfirmed"
        else:
            with pytest.raises((RuntimeError, PermissionError)):
                await run.start("cleanup failure", str(tmp_path))
        assert captured and captured[0].exists()
        if kind == "oneshot":
            assert harness.drain_blockers()
            with pytest.raises(PermissionError):
                await harness.shutdown()
        else:
            with pytest.raises(PermissionError):
                await run.stop()
            assert run.retirement_state == "failed"
    finally:
        for directory in captured:
            directory.chmod(0o700)
            shutil.rmtree(directory)
        if kind == "run":
            await asyncio.gather(run.stop(), return_exceptions=True)


async def test_resource_free_launch_does_not_hide_input_history_recording_failure(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def failed_spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        raise FileNotFoundError("definitive OS launch failure")

    async def failed_record(identity, possibly_sent):
        assert identity is None and not possibly_sent
        raise OSError("input history recording failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", failed_spawn)
    profile = process_profile(
        get_harness("claude-code").profile,
        build_turn_argv=lambda ctx: ([sys.executable], {"cwd": str(tmp_path)}),
    )
    run = Harness(profile).create_run()
    run.bind_input_history_recorder(failed_record)
    starting = asyncio.create_task(run.start("recording failure", str(tmp_path)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
        release.set()
        with pytest.raises(OSError, match="input history recording failed"):
            await asyncio.wait_for(run.stop(), 2)
        assert run.retirement_state == "failed"
    finally:
        release.set()
        await asyncio.gather(starting, run.stop(), return_exceptions=True)


async def test_late_run_keeps_failed_process_exit_responsibility(tmp_path, monkeypatch, short_process_shutdown):
    original_spawn, original_kill = asyncio.create_subprocess_exec, os.killpg
    spawned = asyncio.get_running_loop().create_future()
    release_handle = asyncio.Event()

    async def delayed_handle(*argv, **kwargs):
        process = await original_spawn(*argv, **kwargs)
        spawned.set_result(process)
        await release_handle.wait()
        return process

    def withheld_kill(pgid, sig):
        if sig == 0:
            return original_kill(pgid, sig)
        # OS-boundary fault: the captured group remains alive. Exit proof
        # still runs against the real process and cannot use the sent signal.

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_handle)
    monkeypatch.setattr(os, "killpg", withheld_kill)
    profile = process_profile(
        get_harness("codex").profile,
        build_turn_argv=lambda ctx: ([sys.executable, "-c", "import time;time.sleep(60)"], {}),
    )
    run = Harness(profile).create_run()
    starting = asyncio.create_task(run.start("exit failure", str(tmp_path)))
    process = await asyncio.wait_for(spawned, 2)
    try:
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
        release_handle.set()
        # The withheld signal leaves both pipes open after the group check
        # fails. Let the independent two-second drain finish as well.
        async with asyncio.timeout(4):
            with pytest.raises(TimeoutError):
                await run.stop()
        assert run.retirement_state == "failed"
        assert "pipe_drain" in [phase["phase"] for phase in run.retirement_phases]
        assert process.returncode is None
        assert group_has_live_members_after_kill(process.pid)
        with pytest.raises(TimeoutError):
            await run.stop()  # A later observer cannot manufacture successful retirement.
    finally:
        release_handle.set()
        original_kill(process.pid, signal.SIGKILL)
        await process.communicate()
        await asyncio.gather(starting, run.stop(), return_exceptions=True)


@pytest.mark.parametrize("kind", ["oneshot", "run"])
@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
async def test_late_handle_retires_descendant_pipes_after_the_leader_has_exited(tmp_path, monkeypatch, kind, pipe):
    original_spawn = asyncio.create_subprocess_exec
    spawned = asyncio.get_running_loop().create_future()
    release_handle = asyncio.Event()

    async def delayed_handle(*argv, **kwargs):
        process = await original_spawn(*argv, **kwargs)
        spawned.set_result(process)
        await release_handle.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_handle)
    descriptor = 1 if pipe == "stdout" else 2
    script = (
        "import os,time\n"
        "if os.fork(): os._exit(0)\n"
        f"for _ in range(192): os.write({descriptor}, b'x'*65536)\n"
        "time.sleep(60)\n"
    )
    def render(ctx):
        return [sys.executable, "-c", script], {"cwd": str(tmp_path)}
    profile = process_profile(get_harness("codex").profile, build_turn_argv=render, oneshot=oneshot_with_builder(get_harness("codex").profile, render))
    harness = Harness(profile)
    run = harness.create_run()
    starting = asyncio.create_task(
        harness.run_oneshot(OneShotContext(prompt="exited leader")) if kind == "oneshot"
        else run.start("exited leader", str(tmp_path)),
    )
    process = await asyncio.wait_for(spawned, 3)
    try:
        async with asyncio.timeout(5):
            while process.returncode is None or not getattr(process, pipe)._paused:
                await asyncio.sleep(.01)
        assert process.returncode == 0
        assert group_has_live_members_after_kill(process.pid), "The descendant still owns the pipe's write end."
        starting.cancel()
        await asyncio.sleep(0)
        release_handle.set()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(3):
                await starting
        if kind == "run":
            await asyncio.wait_for(run.stop(), 3)
            assert run.retirement_state == "proven"
        else:
            assert not harness.drain_blockers()
        assert process.stdout.at_eof() and process.stderr.at_eof()
        assert not group_has_live_members_after_kill(process.pid)
        await asyncio.wait_for(process.wait(), 1)
    finally:
        if not starting.done():
            starting.cancel()
            await asyncio.sleep(0)
        release_handle.set()
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        for stream in (process.stdout, process.stderr):
            while await stream.read(65536):
                pass
        await process.wait()
        await asyncio.gather(starting, return_exceptions=True)
        if kind == "run":
            await asyncio.gather(run.stop(), return_exceptions=True)


async def test_busy_executor_cannot_hold_run_readers_and_settings(tmp_path, monkeypatch, short_process_shutdown):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    ready = tmp_path / "private-path"
    script = ("import pathlib,signal,sys,time\n"
              "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
              f"pathlib.Path({str(ready)!r}).write_text(sys.argv[1])\n"
              "time.sleep(60)")
    settings = PrivateSettings({3: {"test": True}})

    def render(ctx):
        return [sys.executable, "-c", script, "settings"], {"private_settings": settings}

    run = Harness(process_profile(get_harness("claude-code").profile, build_turn_argv=render)).create_run()
    await run.start("test", str(tmp_path))
    pgid = run.process_group_id
    release = threading.Event()
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    try:
        async with asyncio.timeout(2):
            while not ready.exists() or not ready.read_text():
                await asyncio.sleep(.01)
        private = Path(ready.read_text())
        assert private.exists()
        with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as busy:
            pool.submit(release.wait, 5)
            busy.setattr(loop, "run_in_executor", lambda executor, fn, *args: submit(executor or pool, fn, *args))
            try:
                # SIGKILL must still happen. A queued group proof cannot
                # establish retirement, but it must leave cleanup runnable.
                async with asyncio.timeout(2):
                    with pytest.raises(TimeoutError):
                        await run.stop()
                assert run.retirement_state == "failed"
                assert not group_has_live_members_after_kill(pgid)
                phases = {phase["phase"] for phase in run.retirement_phases}
                assert {"reader_exit", "pipe_drain"} <= phases
                assert not private.parent.exists()
            finally:
                release.set()
    finally:
        if group_exists(pgid):
            os.killpg(pgid, signal.SIGKILL)
        await asyncio.gather(run.stop(), return_exceptions=True)


@pytest.mark.parametrize("kind", ["oneshot", "run"])
@pytest.mark.parametrize("denied", [True, False])
async def test_retirement_cleans_files_and_pipes_even_when_signal_denied(tmp_path, monkeypatch, kind, denied):
    original_spawn, original_kill = asyncio.create_subprocess_exec, os.killpg
    spawned = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    settings = PrivateSettings({3: {"test": True}})

    async def deliver_late(*argv, **kwargs):
        process = await original_spawn(*argv, **kwargs)
        spawned.set_result((process, Path(argv[3])))
        await release.wait()
        return process

    def render(ctx):
        return [sys.executable, "-c", "print('buffered')", "settings"], {"private_settings": settings}

    attempts = []

    def signal_group(pid, sig):
        if pid == process.pid:
            attempts.append(sig)
        if denied and sig and pid == process.pid:
            raise PermissionError("signal denied")
        return original_kill(pid, sig)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", deliver_late)
    base = get_harness("claude-code").profile
    harness = Harness(process_profile(base, build_turn_argv=render, oneshot=oneshot_with_builder(base, render)))
    run = harness.create_run()
    caller = asyncio.create_task(harness.run_oneshot(OneShotContext(prompt="test")) if kind == "oneshot"
                                 else run.start("test", str(tmp_path)))
    process, path = await asyncio.wait_for(spawned, 2)
    try:
        await asyncio.wait_for(process.wait(), 2)
        assert path.exists() and not process.stdout.at_eof()
        monkeypatch.setattr(os, "killpg", signal_group)
        caller.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        stop = run.stop() if kind == "run" else harness.shutdown()
        if denied:
            with pytest.raises(PermissionError, match="signal denied"):
                await stop
            assert 0 in attempts[attempts.index(signal.SIGKILL) + 1:]
            assert run.retirement_state == "failed" if kind == "run" else harness.drain_blockers()
        else:
            await stop
        assert process.stdout.at_eof() and process.stderr.at_eof()
        assert not path.parent.exists()
    finally:
        release.set()
        await asyncio.gather(caller, return_exceptions=True)
        if path.parent.exists():
            settings.close()


async def test_live_denied_group_keeps_signal_error_after_pipe_deadline(tmp_path, monkeypatch):
    from server import process_groups

    settings = PrivateSettings({3: {"test": True}})
    ready = tmp_path / "started"
    script = ("import os,sys,time,pathlib\n"
              f"pathlib.Path({str(ready)!r}).write_text(f'{{os.getpid()}} {{sys.argv[1]}}')\n"
              "time.sleep(60)")

    def render(ctx):
        return [sys.executable, "-c", script, "settings"], {"private_settings": settings}

    def denied(pid, sig):
        if sig and pid == group:
            raise PermissionError("group still running")
        return killpg(pid, sig)

    base = get_harness("claude-code").profile
    harness = Harness(process_profile(base, oneshot=oneshot_with_builder(base, render)))
    caller = asyncio.create_task(harness.run_oneshot(OneShotContext(prompt="test")))
    killpg = os.killpg
    monkeypatch.setattr(process_groups, "PIPE_DRAIN_TIMEOUT", .05)
    async with asyncio.timeout(2):
        while not ready.exists() or not ready.read_text():
            await asyncio.sleep(.01)
    pid, private = ready.read_text().split(" ", 1)
    group = int(pid)
    try:
        monkeypatch.setattr(os, "killpg", denied)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 1)
        with pytest.raises(PermissionError, match="group still running"):
            await harness.shutdown(timeout=.5)
        assert group_exists(group) and harness.drain_blockers()
        assert not Path(private).parent.exists()
    finally:
        killpg(group, signal.SIGKILL)
        await wait_group_exit(group, timeout=2, after_kill=True)
        settings.close()


async def test_failed_wait_receipt_still_drains_buffered_pipes():
    from server.process_groups import drain_process_pipes

    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import sys;print(1);print(2,file=sys.stderr)",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
    )
    await proc.wait()

    async def lost_receipt():
        raise OSError("wait receipt unavailable")

    proc.wait = lost_receipt
    with pytest.raises(OSError, match="wait receipt unavailable"):
        await drain_process_pipes(proc)
    assert proc.stdout.at_eof() and proc.stderr.at_eof()
