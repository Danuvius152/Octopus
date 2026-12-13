"""The sealed login launch boundary uses an authorized process and history."""

import asyncio
import errno
import fcntl
import hashlib
import os
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from scripts.pytest_capabilities import require
from server import mcp_http
from server.harness import get_harness
from server.harness._agy_acp_codec import AcpCapabilities
from server.harness._agy_mcp_config import file_revision
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_execution import STEER_CONFIG
from server.harness.antigravity_login_view import (
    AntigravityLoginView,
    AntigravityLoginWrapperExited,
)
from server.harness.antigravity_models import ACP_ARGS
from server.harness.antigravity_steering import AcpMcpRoute, AcpSteerRelease
from server.harness.events import HarnessPreparationError
from server.harness.profile import PreparedExecutable
from server.harness.run import HarnessRun
from server.process_groups import group_exists, group_has_live_members_after_kill
from tests.agy_acp_support import (
    BACKEND,
    _complete,
    _conversation,
    _events,
    _send,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.hermetic_guard import install


@pytest.fixture(scope="module")
def bwrap():
    require("pidfd")
    require("mount")
    wrapper = shutil.which("bwrap", path=os.defpath)
    assert wrapper
    return wrapper


def _native_home(home: Path) -> Path:
    native = home / ".gemini/antigravity-cli"
    native.mkdir(parents=True)
    for name in ("brain", "conversations"):
        (native / name).mkdir()
    (native / "installation_id").write_text("synthetic installation")
    (native / "antigravity-oauth-token").write_text("synthetic private bytes")
    return native


@pytest.mark.parametrize("options", [
    ("-I", "-W", "ignore"), ("-I", "-B", "--"), ("--",),
    ("-IBX", "dev", "--check-hash-based-pycs", "default"),
])
def test_offline_login_rejects_unregistered_python_script_after_options(tmp_path, monkeypatch, options):
    marker = tmp_path / "started"
    script = tmp_path / "peer.py"
    script.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    with monkeypatch.context() as patch:
        guard = install(patch)
        with pytest.raises(AssertionError, match="model CLI"):
            subprocess.run([sys.executable, *options, script, *ACP_ARGS], check=True, timeout=3)
        assert guard.pop() and not marker.exists()


@pytest.mark.parametrize("arguments", [ACP_ARGS, ("--label", *ACP_ARGS)])
def test_offline_login_allows_python_diagnostic_arguments(arguments):
    command = [sys.executable, "-c", "import sys; print(*sys.argv[1:])", *arguments]
    assert subprocess.check_output(command, timeout=3, text=True).strip() == " ".join(arguments)


async def test_offline_login_checks_the_final_command_before_spawn(tmp_path, monkeypatch, _hermetic_execution_boundary):
    _native_home(tmp_path)
    wrapper = tmp_path / "unavailable-bwrap"
    marker = tmp_path / "started"
    wrapper.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    wrapper.chmod(0o700)
    script = tmp_path / "peer.py"
    script.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    python = Path(sys.executable).resolve()
    direct = [str(python), "-I", str(script), *ACP_ARGS]
    view = AntigravityLoginView(str(wrapper), tmp_path)
    try:
        wrapped = view.materialize(direct, working_dir=str(tmp_path),
                                   executable=PreparedExecutable(str(python), file_revision(python.stat())))
        holder = wrapped[wrapped.index("--") + 1:]
        prefix = wrapped[:-len(direct)]
        fake = tmp_path / "registered"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o700)
        _hermetic_execution_boundary.allow_fake_executable(fake)
        with monkeypatch.context() as patch:
            guard = install(patch)
            guard.allow_fake_executable(fake)
            for argv in (
                wrapped, direct, [*holder[:3], "exec", *holder[4:]],
                [*direct, "--", *holder[:5], str(fake)],
                [*prefix, str(tmp_path / "cat")],
                [*prefix, str(python), "-I", str(script), str(fake)],
                [*prefix, str(python), "-I", fake.name],
                [*prefix, str(python), str(fake)],
                [*prefix, str(python), "-I", "-c", "pass", str(fake)],
            ):
                with pytest.raises(AssertionError, match="model CLI"):
                    subprocess.run(argv, cwd=tmp_path, timeout=3)
                assert guard.pop() and not marker.exists()
        subprocess.run(["git", "diff", "--", holder[2]], cwd=Path(__file__).resolve().parents[1], check=True)
        assert subprocess.check_output(["printf", "%s", *ACP_ARGS]) == "".join(ACP_ARGS).encode()
        subprocess.run([*prefix, str(fake)], check=True, timeout=3)
        assert marker.exists()
        _hermetic_execution_boundary.allow_fake_executable(script)
        for argv in (wrapped, direct):
            marker.unlink()
            subprocess.run(argv, check=True, timeout=3)
            assert marker.exists()
    finally:
        view.close()


@pytest.mark.parametrize("change", [None, "revoked", "cwd", "history", "holder", "high-fd"])
async def test_sealed_view_verifies_launch_and_retires_with_its_holder(
    tmp_path, bwrap, change, monkeypatch, _hermetic_execution_boundary,
):
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    if change == "high-fd":
        require("high-fd")
    if change is None:
        long_scratch = tmp_path / ("long-check-directory-" + "a" * 110)
        long_scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(long_scratch))
    home = tmp_path / "home"
    native = _native_home(home)
    work = tmp_path / "work"
    work.mkdir()
    executable = Path(shutil.which("cat", path=os.defpath) or "/bin/cat").resolve(strict=True)
    _hermetic_execution_boundary.allow_fake_executable(executable)
    invalidated = asyncio.Event()
    view = AntigravityLoginView(bwrap, home, invalidated.set)
    await view.prepare(deadline=None, track_retirement=lambda _: None, processes=None)
    argv = view.materialize([str(executable)], working_dir=str(work),
                            executable=PreparedExecutable(str(executable), file_revision(executable.stat())))
    unrelated = None
    if change is None:
        assert view._channel is not None
        unrelated = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        unrelated.connect(view._channel.getsockname())
    if change == "cwd":
        work.rename(tmp_path / "original")
        work.mkdir()
    process = await asyncio.create_subprocess_exec(
        *argv, pass_fds=view.spawn_fds, start_new_session=True, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    view.finish_spawn()

    if change == "high-fd":
        pidfd_open = os.pidfd_open

        def open_above_select_limit(pid):
            fd = pidfd_open(pid)
            try:
                if limits[0] != resource.RLIM_INFINITY and limits[0] < 1026:
                    resource.setrlimit(resource.RLIMIT_NOFILE, (1026, limits[1]))
                return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 1024)
            finally:
                resource.setrlimit(resource.RLIMIT_NOFILE, limits)
                os.close(fd)

        monkeypatch.setattr(os, "pidfd_open", open_above_select_limit)

    async def admit(permit):
        if change == "revoked":
            raise HarnessPreparationError.pre_send("Fixture revoked the launch", "configuration_changed")
        if change == "history":
            (native / "conversations").rename(native / "old-conversations")
            (native / "conversations").mkdir()
        permit()

    try:
        if change in {"cwd", "history", "revoked"}:
            with pytest.raises(HarnessPreparationError):
                await view.confirm_launch(process, admit)
            assert view.pid is None and not view.verify()
            assert await asyncio.wait_for(process.stdout.read(), 3) == b""
        else:
            await view.confirm_launch(process, admit)
            assert view.pid != process.pid and view.verify()
            if unrelated is not None:
                unrelated.setblocking(False)
                assert unrelated.recvmsg(1, socket.CMSG_SPACE(4))[:2] == (b"", [])
            mounted_native = Path(f"/proc/{view.pid}/root") / native.relative_to("/")
            login_entry = mounted_native / "antigravity-oauth-token"
            with pytest.raises(OSError) as readonly:
                login_entry.unlink()
            assert readonly.value.errno == errno.EROFS
            for name in ("bin", "mcp"):
                (mounted_native / name / "synthetic-runtime-file").write_text("only this Run observes this file")
                assert not (native / name).exists()
            assert view.verify()
            process.stdin.write(b"ordinary protocol data\n")
            await process.stdin.drain()
            assert await asyncio.wait_for(process.stdout.readline(), 3) == b"ordinary protocol data\n"
            if change == "holder":
                assert view._holder is not None
                os.kill(view._holder, signal.SIGKILL)
            else:
                process.stdin.close()
            await asyncio.wait_for(invalidated.wait(), 3)
            assert not view.verify()
    finally:
        if unrelated is not None:
            unrelated.close()
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
        await asyncio.wait_for(process.communicate(), 3)
        view.close()
    assert not view.spawn_fds and view.pid is None


@pytest.mark.parametrize("case", [
    "approved", "revoked", "unlisted", "different-config", "different-routes", "wrapper-unavailable", "wrapper-revoked",
    "updates-disabled", "update-mismatch", "wrapper-unregistered",
    "wrapper-backpressure", "restricted-resume", "history-at-open", "history-at-prompt",
    "history-aba", "history-aba-in-group", "stop-after-permit",
])
async def test_sealed_view_uses_the_owner_launch_guard(acp_installation, monkeypatch, tmp_path, bwrap, case):
    boot, db, work, agent_id = acp_installation
    owner = (await db.get_agent(agent_id))["user_id"]
    home = tmp_path / "home"
    native = _native_home(home)
    monkeypatch.setenv("AGY_CLI_DISABLE_AUTO_UPDATE", "true" if case in {"updates-disabled", "update-mismatch"} else "false")
    if case.startswith("wrapper-"):
        wrapper = tmp_path / "unavailable-bwrap"
        if case == "wrapper-backpressure":
            # Fill StreamReader's buffer past the pause threshold before exiting.
            wrapper.write_text("#!/bin/sh\nhead -c 8388609 /dev/zero >&2\nexit 17\n")
            monkeypatch.setattr("server.harness.antigravity_login_view._PREPARATION_SECONDS", 3.0)
        else:
            wrapper.write_text("#!/bin/sh\nexit 1\n")
        wrapper.chmod(0o700)
        which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: (
            str(wrapper) if name == "bwrap" else which(name, *args, **kwargs)
        ))
    monkeypatch.setenv("HOME", str(home))
    group_case = case == "history-aba-in-group"
    restricted_resume = case == "restricted-resume"
    use_mcp = group_case or restricted_resume
    await db.update_agent(agent_id, model="fixture", reasoning_effort="low", mcp_servers=["bg"] if use_mcp else [])
    executable = str(Path(sys.executable).resolve())
    arguments = ("-I", str(work.parent / "agy"), *ACP_ARGS)
    current = os.uname()
    digest = hashlib.sha256(Path(executable).read_bytes()).hexdigest() if case != "unlisted" else "0" * 64
    capabilities = AcpCapabilities(close=True, load=True, resume=True, http_mcp=True, append_system_prompt=True)
    release = AcpSteerRelease(
        "fixture-private-login", digest,
        f"{current.sysname.lower()}-{current.machine}", arguments, case == "updates-disabled",
        (None,) * len(STEER_CONFIG), capabilities, {"session": {"compaction": {}}}, "session/new", "fixture", "low", {}, (),
        sealed_login_view=True,
    )
    if case == "different-config":
        release = replace(release, config_sha256=("0" * 64, *release.config_sha256[1:]))
    if case == "different-routes":
        release = replace(release, mcp_routes=(AcpMcpRoute("bg", "/mcp/bg/mcp", "builtin-eager", ("list",), None),))
    if use_mcp:
        tools = tuple(sorted(await mcp_http.mounted_tool_names("http://127.0.0.1/mcp/bg/mcp")))
        release = replace(release, configuration={"model": "fixture", "thought_level": "low"},
                          mcp_routes=(AcpMcpRoute("bg", "/mcp/bg/mcp", "builtin-eager", tools, None),))
    if restricted_resume:
        release = replace(release, session_method="session/resume")
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(
        harness.profile, turn_binary=lambda: executable,
        build_turn_argv=lambda ctx: ([executable, *arguments], {"cwd": ctx.working_dir}),
        new_driver=partial(AntigravityDriver, steer_releases=(release,)),
    ))
    reservations = []
    retry_guard = None
    before_retry = []
    permit_sent = asyncio.Event()
    confirm = AntigravityLoginView.confirm_launch

    async def confirm_after_authority_change(view, process, admit):
        nonlocal retry_guard
        reservations.append((view, process.pid))

        async def after_ready(permit):
            if case == "revoked":
                await db.update_user_field(owner, extra_roots="[]")
            await admit(permit)
            if case == "stop-after-permit":
                permit_sent.set()
                await asyncio.Future()

        try:
            await confirm(view, process, after_ready)
        except AntigravityLoginWrapperExited:
            if case == "wrapper-unregistered":
                # A fresh boundary has no registration for the script being retried.
                before_retry.extend(_wire(work))
                retry_guard = install(monkeypatch)
            if case == "wrapper-revoked":
                await db.update_user_field(owner, extra_roots="[]")
            if case == "wrapper-backpressure":
                assert view._login is None
            raise

    monkeypatch.setattr(AntigravityLoginView, "confirm_launch", confirm_after_authority_change)

    def replace_history():
        path = native / "conversations"
        saved = path.rename(native / "original-conversations")
        path.mkdir()
        if case in {"history-aba", "history-aba-in-group"}:
            path.rmdir()
            saved.rename(path)

    frames_at_open = 0
    if case == "history-at-open":
        control = HarnessRun.write_active_control

        async def change_session_directory(run, scope, data, **kwargs):
            nonlocal frames_at_open
            if callable(data):
                frames_at_open = len(_wire(work))
                replace_history()
            await control(run, scope, data, **kwargs)

        monkeypatch.setattr(HarnessRun, "write_active_control", change_session_directory)
    elif case in {"history-at-prompt", "history-aba"}:
        record = db.record_native_input

        async def change_after_marker(session_id, request_id, evidence, **kwargs):
            await record(session_id, request_id, evidence, **kwargs)
            if evidence.is_send_marker:
                replace_history()

        monkeypatch.setattr(db, "record_native_input", change_after_marker)

    history_changed = case.startswith("history-") and not group_case
    launch_dir = work
    if case == "stop-after-permit":
        launch_dir = work.joinpath(*(["d"] * 150))
        launch_dir.mkdir(parents=True)
    managers = []
    if restricted_resume:
        async with boot() as (client, address):
            sid = await _conversation(client, work, agent_id)
            original = await _turn(address, sid, "original", "fixture refusal after unobserved tool")
            assert original[-1]["content"]["native_stop_reason"] == "refusal"
        frames_before_resume = len(_wire(work))
    async with boot(managers.append, mcp=use_mcp) as (client, address):
        if not restricted_resume:
            sid = await _conversation(client, launch_dir, agent_id)
        async with asyncio.timeout(8):
            if group_case:
                async with connect(address, close_timeout=0.2) as ws:
                    await _send(ws, sid, "opening", "fixture steering reservation")
                    await _events(ws, lambda event: event["type"] == "assistant_delta")
                    await _events(ws, lambda event: event["type"] == "status" and event.get("can_steer") is True)
                    replace_history()
                    await _events(ws, lambda event: event["type"] == "status" and event.get("can_steer") is False)
                    queued = await managers[0].start_message(sid, "queued correction", client_request_id="correction",
                                                             steerable=True)
                    assert queued.disposition == "accepted"
                    assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]
                    (work / "release-steering").touch()
                    assert (await _complete(queued)).outcome.status == "success"
            elif case == "stop-after-permit":
                pending = asyncio.create_task(_turn(address, sid, "sealed-launch", "fixture response"))
                try:
                    await permit_sent.wait()
                    run = managers[0].get_session(sid)._run.backend
                    assert await managers[0].interrupt(sid)
                    assert (await pending)[-1]["content"]["status"] == "interrupted"
                    assert run.retirement_state == "proven"
                finally:
                    if not pending.done():
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
            else:
                events = await _turn(address, sid, "sealed-launch", "fixture response")
        if group_case:
            prompts = [frame for frame in _wire(work) if "prompt" in frame]
            assert [frame["prompt"] for frame in prompts] == ["fixture steering reservation", "queued correction"]
            assert prompts[0]["pid"] != prompts[1]["pid"]
            for view, pgid in reservations:
                assert view.pid is None and not group_exists(pgid)
            return
        if case == "stop-after-permit":
            (view, pgid), = reservations
            # The test runner can still own an inert orphan after group kill.
            assert view.pid is None and not group_has_live_members_after_kill(pgid)
            assert not any("prompt" in frame for frame in _wire(launch_dir))
            return
        outcome = events[-1]["content"]
        if case == "wrapper-unregistered":
            assert outcome["status"] == "failed" and retry_guard and "model CLI" in retry_guard[0]
            assert _wire(work) == before_retry
            return
        assert outcome["status"] == ("failed" if case in {"revoked", "wrapper-revoked"} or history_changed else "success"), outcome
        if history_changed:
            assert outcome["provider_code"] == "agy_login_view_unavailable"
            assert outcome["error_details"] == {"phase": "pre_send"}
        if case in {"history-at-prompt", "history-aba"}:
            proof, = (await db.get_client_submission(sid, "sealed-launch"))["native_inputs"]
            assert proof["state"] == "rejected"
        if restricted_resume:
            assert any(event.get("code") == "resume_tools_restricted" for event in events)
            assert not reservations
            proof, = (await db.get_client_submission(sid, "sealed-launch"))["native_inputs"]
            assert proof.get("steer_contract") is None
            resumed = _wire(work)[frames_before_resume:]
            assert any(frame.get("method") == "session/resume" for frame in resumed)
            assert [frame["eager_mcp"] for frame in resumed if "eager_mcp" in frame] == [None]
            assert [frame["prompt"] for frame in resumed if "prompt" in frame] == ["fixture response"]
            return
    if case in {"unlisted", "different-config", "different-routes", "update-mismatch"}:
        assert not reservations
    else:
        (view, pgid), = reservations
        assert view.pid is None and not group_exists(pgid)
    frames = _wire(work)
    if case in {"revoked", "wrapper-revoked"} or history_changed:
        if not history_changed:
            assert view._login is None
        assert not any("prompt" in frame for frame in frames)
        if case == "history-at-open":
            assert frames_at_open
            assert not any(frame.get("method") in {"session/new", "session/resume"} for frame in frames[frames_at_open:])
    else:
        assert [frame["prompt"] for frame in frames if "prompt" in frame] == ["fixture response"]
