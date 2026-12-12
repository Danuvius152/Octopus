"""The release selector and the effective ACP session parameters."""

import asyncio
import fcntl
import hashlib
import os
import subprocess
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server import mcp_http
from server.config import settings
from server.harness import antigravity_steering, get_harness
from server.harness._agy_acp_codec import AcpCapabilities
from server.harness._agy_mcp_config import file_revision
from server.harness.antigravity_acp import AntigravityDriver, _session_params
from server.harness.antigravity_execution import (
    STEER_CONFIG,
    AcpConfigObservation,
    AcpReleaseProcess,
    _read_config,
    identify_release_process,
    observe_release_configuration,
    release_executable_digest,
)
from server.harness.antigravity_models import ACP_ARGS
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.antigravity_steering import (
    AcpMcpRoute,
    AcpSteerRelease,
    bound_mcp_routes,
)
from server.harness.driver_host import DirectAcpLaunch
from server.harness.events import HarnessPreparationError
from server.harness.profile import McpServerEntry, PreparedExecutable, TurnContext
from server.harness.run import HarnessRun
from tests.agy_acp_support import (
    BACKEND,
    _complete,
    _conversation,
    _events,
    _send,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer

FOLLOWUP = "release selector follow-up"
TAIL = "release selector tail"


async def test_default_catalog_covers_only_the_measured_bg_opening():
    profile = get_harness(BACKEND).profile
    driver = profile.new_driver(profile)
    assert isinstance(driver, AntigravityDriver)
    assert not driver.can_steer
    release, = driver._steer_releases
    assert release.session_method == "session/new"
    assert release.platform == "linux-x86_64"
    assert release.executable_sha256 == "1cb441ddb6f4dd38e8c3a1e1bf1e11b9509da7a2deac5d1e9bba9de27111a608"
    assert release.sealed_login_view and release.auto_updates_disabled
    assert release.config_sha256 == (None,) * len(STEER_CONFIG)
    assert release.arguments == ACP_ARGS
    assert (release.model, release.effort) == ("gemini-4-hydrogen", "low")
    assert release.configuration == {"model": release.model, "thought_level": release.effort, "mode": "default"}
    assert release.client_capabilities == {"session": {"compaction": {}}}
    url = f"http://127.0.0.1:{settings.port}/mcp/bg/mcp"
    entries = [McpServerEntry("bg", url=url, credential="synthetic")]
    context = TurnContext("", "/tmp", None, "synthetic", None, None, None, entries, None)
    params = _session_params(context, "/tmp", eager_builtins=True)
    identities = {f"mcp_bg_{tool}": ("bg", tool) for tool in await mcp_http.mounted_tool_names(url)}
    assert bound_mcp_routes(params, entries, identities) == release.mcp_routes


def test_release_wire_keeps_the_connector_lazy_and_binds_its_actual_route():
    loopback = f"http://127.0.0.1:{settings.port}"
    entries = [
        McpServerEntry("bg", url=f"{loopback}/mcp/bg/mcp", credential="synthetic"),
        McpServerEntry("fixture_abc123", url=f"{loopback}/mcp/fixture/mcp", credential="synthetic", installation_id="abc12345"),
    ]
    identities = {"mcp_bg_list": ("bg", "list"), "mcp_fixture_abc123_lookup": ("fixture_abc123", "lookup")}
    context = TurnContext("", "/tmp", None, "synthetic", None, None, None, entries, None)
    params = _session_params(context, "/tmp", eager_builtins=True)
    assert params["_meta"]["antigravity"]["eagerMcpServers"] == ["bg"]
    assert bound_mcp_routes(params, entries, identities) == (
        AcpMcpRoute("bg", "/mcp/bg/mcp", "builtin-eager", ("list",), None),
        AcpMcpRoute("fixture", "/mcp/fixture/mcp", "connector-lazy", ("lookup",), None),
    )
    params["_meta"]["antigravity"]["eagerMcpServers"].append("fixture_abc123")
    assert bound_mcp_routes(params, entries, identities) is None


async def test_release_process_verifies_the_running_object_and_mcp_config(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    changed = asyncio.Event()
    observation = observe_release_configuration(str(home), str(work), changed.set)
    assert observation is not None
    launch = DirectAcpLaunch(os.getpid(), (), str(home), False, observation)
    running = Path("/proc/self/exe")
    with running.open("rb") as stream:
        expected = hashlib.file_digest(stream, "sha256").hexdigest()
    executable = PreparedExecutable(str(running.resolve()), file_revision(running.stat()))
    try:
        result = identify_release_process(launch, executable, str(work))
        assert result is not None and result.executable_sha256 == expected and result.verify()
        staged = work / "different-executable"
        staged.write_bytes(b"the launch path does not prove what owns the pipe")
        assert result.verify() and not changed.is_set()
        assert identify_release_process(
            launch, PreparedExecutable(str(staged), file_revision(staged.stat())), str(work),
        ) is None
        host_mcp = home / ".gemini" / "config" / "mcp_config.json"
        host_mcp.parent.mkdir(parents=True)
        host_mcp.write_text('{"mcpServers":{}}')
        assert not result.verify() and changed.is_set()
    finally:
        observation.close()


async def test_release_preselection_does_not_wait_for_a_fifo_writer(tmp_path):
    path = tmp_path / "replaced-cli"
    path.write_bytes(b"fixture executable")
    prepared = PreparedExecutable(str(path), file_revision(path.stat()))
    path.unlink()
    os.mkfifo(path)
    digest = asyncio.create_task(asyncio.to_thread(release_executable_digest, path, prepared))
    try:
        assert await asyncio.wait_for(asyncio.shield(digest), 1) is None
    finally:
        # Let a regression in blocking open exit without keeping the loop alive.
        if not digest.done():
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            try:
                await asyncio.wait_for(digest, 2)
            finally:
                os.close(fd)


async def test_release_observation_refuses_mutable_settings_at_launch(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    host_config = home / ".gemini" / "config" / "mcp_config.json"
    host_config.parent.mkdir(parents=True)
    host_config.write_text('{"mcpServers":{}}')
    work.mkdir()
    observation = observe_release_configuration(str(home), str(work), lambda: None)
    if observation is not None:
        observation.close()
    assert observation is None


@pytest.mark.parametrize("relative", [
    "repo/.agents/hooks.json", "repo/.agents/agents.json", "repo/.agents/plugins/example",
    "repo/.agent/agents/example", "repo/.gemini/config.json", "repo/src/.agents/mcp_config.json",
    "home/.gemini/config/plugins.json", "home/.gemini/config/plugins/example",
])
async def test_release_observation_refuses_uncovered_customizations_at_launch(tmp_path, relative):
    home = tmp_path / "home"
    work = tmp_path / "repo/src"
    home.mkdir()
    work.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(work.parent)], check=True)
    setting = tmp_path / relative
    setting.parent.mkdir(parents=True)
    setting.write_text("{}")
    observation = observe_release_configuration(str(home), str(work), lambda: None)
    if observation is not None:
        observation.close()
    assert observation is None


@pytest.mark.parametrize("depth", [60, 150])
async def test_deep_release_observation_subscribes_to_each_path_once(tmp_path, monkeypatch, depth):
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    work = repo.joinpath(*(["d"] * depth))
    home.mkdir()
    work.mkdir(parents=True)
    observed_paths = []
    change = asyncio.Event()
    init = AcpConfigObservation.__init__

    def count_watches(observer, on_change):
        init(observer, on_change)
        add_watch = observer.add_watch

        def record(fd, path, mask):
            observed_paths.append(path)
            return add_watch(fd, path, mask)

        observer.add_watch = record

    monkeypatch.setattr(AcpConfigObservation, "__init__", count_watches)
    observation = observe_release_configuration(str(home), str(work), change.set)
    assert observation is not None
    try:
        assert len(observed_paths) == len(set(observed_paths))
        assert os.fsencode(repo) in observed_paths
        assert os.fsencode(work) in observed_paths
        entry = repo / ".agents"
        entry.mkdir()
        entry.rmdir()
        await asyncio.wait_for(change.wait(), 3)
        assert not observation.confirm()
    finally:
        observation.close()


def test_release_settings_read_accepts_a_kernel_sealed_inode():
    content = b'{"mcpServers":{}}'
    with os.fdopen(os.memfd_create("octopus-fixture-config", os.MFD_ALLOW_SEALING), "w+b") as stream:
        stream.write(content)
        stream.flush()
        fcntl.fcntl(stream, fcntl.F_ADD_SEALS, fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK)
        saved = _read_config(Path(f"/proc/self/fd/{stream.fileno()}"), None, None, require_immutable=True)
        assert saved.digest == hashlib.sha256(content).digest()


@pytest.mark.parametrize(("case", "method"), [
    ("approved", "session/new"), ("approved", "session/resume"),
    ("late-launch-drift", "session/new"),
    ("after-group-drift", "session/new"),
    ("initial-host-drift", "session/new"), ("host-configuration-aba", "session/new"),
    ("host-directory-permissions-aba", "session/new"), ("cli-path-changed", "session/new"),
    ("host-login-changed", "session/new"), ("mutable-host-login", "session/new"), ("late-login-drift", "session/new"),
    ("unlisted", "session/new"), ("newer", "session/new"), ("different-mcp", "session/new"),
    ("unverified-launch", "session/new"),
    ("host-agent", "session/new"), ("project-hooks", "session/new"),
    ("project-agent-aba", "session/new"), ("host-hooks-aba", "session/new"),
    ("discovery-parent-manifest", "session/new"), ("discovery-host-plugin", "session/new"),
])
async def test_release_catalog_matches_the_wire_before_allowing_steer(acp_installation, monkeypatch, case, method):
    boot, db, work, agent_id = acp_installation
    qualified = case in {"approved", "late-launch-drift", "after-group-drift", "late-login-drift"}
    await db.update_agent(agent_id, mcp_servers=["bg"], model="fixture", reasoning_effort="low")
    if case == "newer":
        (work / "fixture-agent-version").write_text("1.5.29")
    if case == "late-launch-drift":
        (work / "change-qualified-launch-before-tail").touch()
    harness = get_harness(BACKEND)
    managers = []
    calls = []
    platform = os.uname()
    fingerprint = (None,) * len(STEER_CONFIG)
    monkeypatch.delenv("AGY_CLI_DISABLE_AUTO_UPDATE", raising=False)
    discovery_case = case in {"discovery-parent-manifest", "discovery-host-plugin"}
    session_dir = work / "src" if discovery_case else work
    revoked_in_run = case in {
        "project-agent-aba", "host-hooks-aba",
        "host-configuration-aba", "host-directory-permissions-aba", "cli-path-changed", "host-login-changed",
    } or discovery_case
    live_config = revoked_in_run or case in {
        "initial-host-drift", "mutable-host-login", "late-login-drift", "host-agent", "project-hooks",
    }
    home = work.parent / "native-home"
    host_config = home / ".gemini" / "config" / "mcp_config.json"
    approved_config = b'{"mcpServers":{}}'
    if live_config:
        host_config.parent.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
    if discovery_case:
        session_dir.mkdir()
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        (work / ".agents").mkdir()
    host_login = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    if case in {"host-login-changed", "mutable-host-login", "late-login-drift"}:
        host_login.parent.mkdir()
    if case == "host-agent":
        agents = host_config.parent / "agents"
        agents.mkdir()
        (agents / "other.md").write_text("---\nname: other\nmodel: pro\n---\nFixture")
    if case in {"project-hooks", "project-agent-aba"}:
        (work / ".agents").mkdir(exist_ok=True)
    if case == "project-hooks":
        (work / ".agents/hooks.json").write_text("{}")
    if case == "mutable-host-login":
        host_login.write_text("synthetic login material")
    if case == "initial-host-drift":
        host_config.write_bytes(b'{"fixture":"earlier configuration"}')
        fingerprint = (*fingerprint[:-1], hashlib.sha256(approved_config).hexdigest())
        request = AntigravityDriver._request

        async def replace_after_initialize(driver, io, method, params, **kwargs):
            reply = await request(driver, io, method, params, **kwargs)
            if method == "initialize":
                host_config.write_bytes(approved_config)
            return reply

        monkeypatch.setattr(AntigravityDriver, "_request", replace_after_initialize)
    if case == "late-login-drift":
        finalize = AntigravityDriver._maybe_finalize

        def change_login_before_group_end(driver, io, **kwargs):
            if driver._written_steers and driver._prompt_group_finished():
                host_login.write_text("synthetic login material added before the matching group end")
            return finalize(driver, io, **kwargs)

        monkeypatch.setattr(AntigravityDriver, "_maybe_finalize", change_login_before_group_end)
    if case == "after-group-drift":
        finalize = AntigravityDriver._maybe_finalize
        verify_binding = HarnessRun.verify_execution_binding
        ended_run = None

        def change_executable_after_group(driver, io, **kwargs):
            nonlocal ended_run
            output = finalize(driver, io, **kwargs)
            if driver._steer_interval_covered:
                ended_run = io
            return output

        def verify_until_group_ends(run, working_dir):
            if run is ended_run:
                raise HarnessPreparationError.pre_send("Fixture executable changed", "executable_changed")
            return verify_binding(run, working_dir)

        monkeypatch.setattr(AntigravityDriver, "_maybe_finalize", change_executable_after_group)
        monkeypatch.setattr(HarnessRun, "verify_execution_binding", verify_until_group_ends)

    def measure(launch, executable, cwd):
        calls.append(launch)
        assert launch.arguments == ACP_ARGS and str(session_dir) == cwd
        assert executable.path == str(work.parent / "agy")
        if live_config:
            assert launch.home == str(home)
            interpreter = Path(f"/proc/{launch.pid}/exe")
            measured = identify_release_process(
                launch, PreparedExecutable(str(interpreter.resolve()), file_revision(interpreter.stat())), cwd,
            )
            return replace(measured, executable_sha256="a" * 64) if measured is not None else None
        return AcpReleaseProcess(
            "b" * 64 if case in {"unlisted", "newer"} else "a" * 64, fingerprint,
            lambda: not (work / "qualified-launch-changed").exists(),
        )

    if case != "unverified-launch":
        monkeypatch.setattr(antigravity_steering, "identify_release_process", measure)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        namespace = "/mcp/bg/mcp"
        tools = tuple(sorted(await mcp_http.mounted_tool_names(f"http://127.0.0.1{namespace}")))
        route = AcpMcpRoute("bg", namespace, "builtin-eager", tools, None)
        if case == "different-mcp":
            route = replace(route, tools=())
        release = AcpSteerRelease(
            "controlled-release", "a" * 64, f"{platform.sysname.lower()}-{platform.machine}", ACP_ARGS, False,
            fingerprint, AcpCapabilities(close=True, load=True, resume=True, http_mcp=True, append_system_prompt=True),
            {"session": {"compaction": {}}}, method, "fixture", "low",
            {"model": "fixture", "thought_level": "low"}, (route,),
        )
        monkeypatch.setattr(harness, "profile", replace(
            harness.profile, new_driver=partial(AntigravityDriver, steer_releases=(release,)),
        ))
        assert not harness.profile.can_steer
        sid = await _conversation(client, session_dir, agent_id)
        if method == "session/resume":
            await _send(socket, sid, "first", "Prepare native history")
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        opening_prompt = "fixture steering group-answer-live-handoff" if qualified else "fixture steering reservation"
        await _send(socket, sid, "opening", opening_prompt)
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        if qualified or revoked_in_run:
            assert (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
        if discovery_case:
            await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is True)
            committed, proceed = asyncio.Event(), asyncio.Event()
            record_input = db.record_native_input

            async def hold_send_marker(session_id, request_id, evidence, **kwargs):
                await record_input(session_id, request_id, evidence, **kwargs)
                if evidence.kind == "steer" and evidence.is_send_marker:
                    committed.set()
                    await proceed.wait()

            monkeypatch.setattr(db, "record_native_input", hold_send_marker)
            steering = await managers[0].start_message(sid, FOLLOWUP, client_request_id="followup", steerable=True)
            try:
                assert steering.disposition == "steered"
                await asyncio.wait_for(committed.wait(), 3)
                setting = (work / ".agents/agents.json" if case == "discovery-parent-manifest"
                           else host_config.parent / "plugins.json")
                setting.write_text("{}")
                setting.unlink()
                assert not (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
                await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
            finally:
                proceed.set()
                (session_dir / "release-steering").touch()
            assert (await _complete(steering)).outcome.status == "success"
            saved = await db.get_client_submission(sid, "followup")
            assert saved["request_id"] == steering.request_id
            assert saved["native_inputs"][-1]["kind"] == "start"
            opening, followup = [frame for frame in _wire(session_dir) if "prompt" in frame]
            assert opening["prompt"] == opening_prompt and followup["prompt"] == FOLLOWUP
            assert opening["pid"] != followup["pid"]
            return
        if revoked_in_run:
            await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is True)
            if case == "host-configuration-aba":
                host_config.write_bytes(approved_config)
                host_config.unlink()
            elif case == "project-agent-aba":
                agents = work / ".agents/agents"
                agents.mkdir()
                agents.rmdir()
            elif case == "host-hooks-aba":
                hooks = host_config.parent / "hooks.json"
                hooks.write_text("{}")
                hooks.unlink()
            elif case == "host-directory-permissions-aba":
                original_mode = host_config.parent.stat().st_mode & 0o777
                host_config.parent.chmod(0o600)
                host_config.parent.chmod(original_mode)
            elif case == "host-login-changed":
                host_login.write_text("different synthetic login material")
            else:
                executable = work.parent / "agy"
                replacement = executable.with_name("approved-peer-replacement")
                replacement.write_bytes(executable.read_bytes())
                replacement.chmod(0o700)
                replacement.replace(executable)
            await _events(socket, lambda event: event["type"] == "status" and event.get("can_steer") is False)
            assert not (await client.get(f"/api/sessions/{sid}")).json()["can_steer"]
        steering = await managers[0].start_message(sid, FOLLOWUP, client_request_id="followup", steerable=True)
        assert steering.disposition == ("steered" if qualified else "accepted")
        if qualified:
            tail = await managers[0].start_message(sid, TAIL, client_request_id="tail", steerable=True)
            assert tail.disposition == "steered"
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
            assert terminal["content"]["status"] == "success"
            rows = await db.load_messages(sid)
            assert any("Tail segment." in row["content"] for row in rows
                       if row["role"] == "assistant" and isinstance(row["content"], str))
            result = await db.read_session_result(sid, terminal["request_id"])
            assert result.missing is None
            assert result.reply_text() == "Original segment. Tail segment."
            assert list(result.message_seqs) == terminal["content"]["final_answer"]["message_seqs"]
            group, = [row["tool_input"]["acp_input_group"] for row in rows
                      if "acp_input_group" in (row["tool_input"] or {})]
            expected_coverage = "invalidated" if case in {"late-launch-drift", "late-login-drift"} else "covered"
            assert group["coverage"] == expected_coverage
            assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
            assert assessment.risk == (None if expected_coverage == "covered" else "input_unconfirmed"), assessment
        else:
            (work / "release-steering").touch()
            assert (await _complete(steering)).outcome.status == "success"
        frames = _wire(work)
        opening, = [frame for frame in frames if frame.get("prompt") == opening_prompt]
        followup, = [frame for frame in frames if frame.get("prompt") == FOLLOWUP]
        assert (opening["pid"] == followup["pid"]) is qualified
        eager, = [frame["eager_mcp"] for frame in frames if frame["pid"] == opening["pid"] and "eager_mcp" in frame]
        assert eager == (["bg"] if qualified or revoked_in_run else None)
        assert len(calls) == (0 if case == "unverified-launch" else 1)
