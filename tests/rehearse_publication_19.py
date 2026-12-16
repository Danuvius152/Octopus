"""Use the pinned OCTOPUS_TEST_FORMAT_18_SOURCE and its separately prepared
OCTOPUS_TEST_STANDALONE_18_SOURCE with scripts/standalone-18-quiesce.patch.
"""

import http.client
import json
import os
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from scripts import publish_main_19 as publisher
from server import service_installation as installation
from tests.installation_settings import finished_release as finished_release
from tests.installation_settings import installation_settings

_SERVICE = """
import asyncio, json, os, sys
from pathlib import Path
sys.stdout = sys.stderr
import httpx
from server import service_installation as installation
from server.config import settings
expected = json.loads(input())
if os.environ["OCTOPUS_ENV_FILE"] != os.devnull:
    assert settings.model_dump(mode="json") == expected
else:
    for key, value in expected.items():
        setattr(settings, key, value)
installation._verify_service = lambda profile: None
from server.main import app, session_manager
from server.database import Database
from tests.accounts import create_account

async def run():
    token = None
    if hasattr(settings, "research_dir"):
        database = Database(settings.db_path)
        await database.initialize()
        try:
            account, token = await create_account(database)
        finally:
            await database.close()
        root = Path(settings.users_root) / account["id"] / "research"
        root.mkdir(exist_ok=True)
        (root / "evidence.json").write_bytes(b'{"saved":true}')
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if token:
            from server.research import manager
            from server.research.orchestrator import ResearchReport
            started, release = asyncio.Event(), asyncio.Event()
            async def report(question, **kwargs):
                started.set()
                await release.wait()
                return ResearchReport(question, "# Retain me", [], [], [], 0, 0)
            manager.run_research = report
            agent = await session_manager.db.get_system_agent(account["id"])
            session = await session_manager.create_session(agent["id"], "Archived report")
            await session_manager.interrupt(session.id)
            research = manager.research_manager
            async def check_busy():
                busy = await client.post("/api/installation/quiesce",
                    json={"request_id": "e475a667-85a2-4c67-b6e1-50678a10c351"},
                    headers={"Authorization": "Bearer " + token})
                assert busy.status_code == 409
                assert any(reason.startswith("research:") for reason in busy.json()["blockers"])
                assert app.state.installation_owner.offline_request is None

            registered, persist = asyncio.Event(), asyncio.Event()
            launch = research._start_job
            async def held_launch(*args):
                registered.set()
                await persist.wait()
                await launch(*args)
            research._start_job = held_launch
            pending = asyncio.create_task(research.start(session.id, "Retain me"))
            try:
                await asyncio.wait_for(registered.wait(), 5)
                async with session_manager.db.transaction(write=False) as tx:
                    assert not await tx.fetch_one("SELECT id FROM research_jobs")
                await check_busy()
            finally:
                research._start_job = launch
                persist.set()
            task = await pending
            try:
                await asyncio.wait_for(started.wait(), 5)
                await check_busy()
            finally:
                release.set()
            await research._task(task["id"])
            assert session_manager.dispatch_snapshot(session.id)["paused"]
            await session_manager.archive_session(session.id, replace=False)
            await research.wait_for_idle()
        else:
            from server.sessions.client_submissions import submission_status
            database = session_manager.db
            async with database.transaction(write=False) as tx:
                sid, client_id = await tx.fetch_one("SELECT session_id,client_id FROM client_submissions")
            saved = await submission_status(session_manager, sid, client_id)
            assert saved["execution"]["reason_code"] == "archived"
            assert not saved["execution"]["recoverable_input"]
        print(json.dumps((await client.get("/ready")).json()), file=sys.__stdout__, flush=True)
        while request := await asyncio.to_thread(sys.stdin.readline):
            request = request.strip()
            if request == "stop":
                break
            if request == "test-admin" and token:
                print(json.dumps(token), file=sys.__stdout__, flush=True)
                continue
            if request.startswith("/"):
                response = await client.get(request)
            else:
                response = await client.post("/api/installation/quiesce", json={"request_id": request},
                                             headers={"Authorization": "Bearer " + token})
            print(json.dumps([response.status_code, response.json()]), file=sys.__stdout__, flush=True)
asyncio.run(run())
"""


@contextmanager
def serving(source, cwd, values, monkeypatch, *, managed_env=None):
    env = dict(os.environ, PYTHONPATH=str(source), OCTOPUS_ENV_FILE=os.devnull)
    if managed_env is not None:
        # Start from the published file alone, without inherited overrides.
        assert managed_env.is_file()
        env = {key: value for key, value in env.items() if not key.startswith("OCTOPUS_")}
        env["OCTOPUS_ENV_FILE"] = str(managed_env)
    if "research_dir" in values and cwd != source:
        env["OCTOPUS_STANDALONE_HANDOFF_ID"] = "e475a667-85a2-4c67-b6e1-50678a10c351"
    with subprocess.Popen([sys.executable, "-B", "-c", _SERVICE], env=env, cwd=cwd,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        def send(value):
            print(value, file=process.stdin, flush=True)

        try:
            send(json.dumps(values))
            process.ready = receive(process)
            assert process.ready == {"status": "ready"}
            with monkeypatch.context() as system:
                system.setenv("TEST_MAIN_PID", str(process.pid))
                yield process, send
        finally:
            if process.poll() is None:
                try:
                    send("stop")
                    assert process.wait(timeout=30) == 0
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()


def receive(process):
    assert select.select([process.stdout], [], [], 45)[0], "Service did not reply"
    line = process.stdout.readline()
    assert line, process.wait(timeout=5)
    return json.loads(line)


@contextmanager
def standalone(release, cwd, values, *, handoff_id=None):
    env = dict(os.environ, PYTHONPATH=str(release), OCTOPUS_ENV_FILE=os.devnull)
    if handoff_id:
        env["OCTOPUS_STANDALONE_HANDOFF_ID"] = handoff_id
    for key, value in values.items():
        env["OCTOPUS_" + key.upper()] = (value if isinstance(value, str)
                                         else "" if value is None else json.dumps(value))
    command = ([str(release / ".venv/bin/octopus"), "serve"] if handoff_id else
               [sys.executable, "-m", "uvicorn", "server.main:app", "--host", "127.0.0.1",
                "--port", str(values["port"])])
    with tempfile.TemporaryFile() as log, subprocess.Popen(
        command, cwd=cwd, env=env, stderr=log,
    ) as process:
        try:
            deadline = time.monotonic() + 45
            while process.poll() is None and time.monotonic() < deadline:
                with closing(http.client.HTTPConnection("127.0.0.1", values["port"], timeout=3)) as client:
                    try:
                        client.request("GET", "/ready")
                        response = client.getresponse()
                    except ConnectionRefusedError:
                        time.sleep(.1)
                        continue
                    process.ready = json.loads(response.read())
                    assert response.status == 200 and process.ready == {"status": "ready"}
                    yield process, log
                    return
            raise AssertionError(f"Uvicorn did not become ready: {process.poll()}")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    assert process.wait(timeout=30) in (0, -signal.SIGTERM)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()


@pytest.fixture
def live_source(finished_release, tmp_path, monkeypatch, managed):
    source = Path(os.environ["OCTOPUS_TEST_FORMAT_18_SOURCE" if managed else
                             "OCTOPUS_TEST_STANDALONE_18_SOURCE"]).resolve(strict=True)
    config, _ = installation_settings(tmp_path)
    assert Path(config.db_path) == finished_release
    config.master_key = ""
    Path(config.master_key_file).write_text("original-test-key")
    storage = tmp_path / "custom"
    old = tmp_path / "legacy"
    if managed:
        storage.mkdir()
        old.symlink_to(storage)
        (storage / "report.md").write_bytes(b"Original report")
        (storage / "synthesis-failure.json").write_bytes(b"{}")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "provider-codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "provider-claude"))
    systemctl = tmp_path / "systemctl"
    systemctl.write_text("""#!/bin/sh
if [ -n "$TEST_MAIN_PID" ] && [ -d /proc/$TEST_MAIN_PID ]; then
    echo MainPID=$TEST_MAIN_PID
    echo ActiveState=active
else
    echo MainPID=0
    echo ActiveState=inactive
    echo LoadState=masked
    echo ControlGroup=
fi
echo Job=$TEST_JOB
""")
    systemctl.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    if managed:
        config.user_label = "first\u2028second\u0085third"
        config.antigravity_cli_binary = "agy"
        config.antigravity_mcp_bwrap_binary = None
        config.turn_idle_timeout_by_backend = {"antigravity-cli": 1800}
    values = config.model_dump(mode="json") | {
        "research_dir": str(old), "research_job_timeout_seconds": 421, "research_max_concurrent_jobs": 3,
    }
    if managed:
        subprocess.run([sys.executable, "-E", "-B", "-c", """
import json, sys
from server.config import Settings
from server.service_installation import configure_service
configure_service(Settings(_env_file=None, **json.load(sys.stdin)), unit="octopus.service", manager="user")
"""], input=json.dumps(values).encode(), cwd=source, check=True)
        # Earlier installations predate the two binary settings. The operator
        # appended a compact JSON override after the generated assignments.
        env = installation.environment_path(config)
        omitted = (b"OCTOPUS_ANTIGRAVITY_CLI_BINARY=", b"OCTOPUS_ANTIGRAVITY_MCP_BWRAP_BINARY=",
                   b"OCTOPUS_TURN_IDLE_TIMEOUT_BY_BACKEND=")
        env.write_bytes(b"".join(line for line in env.read_bytes().splitlines(keepends=True)
                                 if not line.startswith(omitted))
                        + b"""OCTOPUS_TURN_IDLE_TIMEOUT_BY_BACKEND='{"antigravity-cli":1800}'\n""")
        with pytest.raises(installation.InstallationError, match="research_dir"):
            installation.read_service_profile(config)
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    if not managed:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            config.port = values["port"] = probe.getsockname()[1]
        values.update(db_path=finished_release.name, research_dir=old.name)
    with serving(source, source if managed else tmp_path, values, monkeypatch) as (writer, send):
        if managed:
            yield root, config, old, source, values, writer, send
            return
        send(str(uuid.uuid4()))
        assert receive(writer)[0] == 409
        send("test-admin")
        token = receive(writer)
    request = str(uuid.uuid4())
    with standalone(source, tmp_path, values, handoff_id=request) as (writer, log):
        writer.handoff_id = request
        writer.test_admin = token
        yield root, config, old, source, values, writer, log


def _post(config, writer, path, payload):
    with closing(http.client.HTTPConnection("127.0.0.1", config.port, timeout=5)) as client:
        client.request("POST", path, json.dumps(payload), headers={
            "Authorization": "Bearer " + writer.test_admin, "Content-Type": "application/json",
        })
        response = client.getresponse()
        return response.status, json.loads(response.read())


@pytest.mark.parametrize("managed", [False])
@pytest.mark.parametrize("still_running", [True, False], ids=["pending", "exited"])
def test_cancel_after_term(live_source, still_running, monkeypatch):
    root, config, _, source, values, writer, log = live_source
    request = writer.handoff_id
    publisher.freeze(root, source, values, writer.pid, request, None)
    assert _post(config, writer, "/api/installation/quiesce", {"request_id": request}) == (
        200, {"status": "stopping", "request_id": request})
    terminate, wait = writer.terminate, writer.wait

    def cancel_after_term():
        if still_running:
            # Hold the real CLI alive with TERM pending until the first retry.
            writer.send_signal(signal.SIGSTOP)
            _, status = os.waitpid(writer.pid, os.WUNTRACED)
            assert os.WIFSTOPPED(status)
        terminate()
        raise KeyboardInterrupt

    def stop():
        publisher.stop_standalone(root, writer, log, prior_handoff_complete=True)

    with monkeypatch.context() as retry:
        try:
            retry.setattr(writer, "terminate", cancel_after_term)
            with pytest.raises(KeyboardInterrupt):
                stop()
            retry.setattr(writer, "terminate", lambda: pytest.fail("duplicate TERM"))
            accepted = (root / "accepted.json").read_bytes()
            if still_running:
                assert writer.poll() is None
                with monkeypatch.context() as waiting:
                    waiting.setattr(writer, "wait", lambda timeout: wait(timeout=0))
                    with pytest.raises(subprocess.TimeoutExpired):
                        stop()
        finally:
            if still_running:
                writer.send_signal(signal.SIGCONT)
        assert wait(timeout=30) in (0, -signal.SIGTERM)
        assert not (root / "retired.json").exists()
        stop()
    assert (root / "accepted.json").read_bytes() == accepted
    retired = json.loads((root / "retired.json").read_bytes())
    assert retired["shutdown_complete"] and retired["returncode"] == writer.returncode
    assert retired["request_id"] == request


@pytest.fixture
def handoff(live_source, managed, tmp_path, monkeypatch):
    root, config, old, source, values, writer, send = live_source
    request = str(uuid.uuid4()) if managed else writer.handoff_id
    if managed:
        env = installation.environment_path(config)
        before = env.read_bytes()
        env.write_bytes(before.replace(b'":1800}', b'":1801}'))
        with pytest.raises(RuntimeError, match="Source environment"):
            publisher.freeze(root, source, values, writer.pid, request, tmp_path)
        env.write_bytes(before)
    with pytest.raises(RuntimeError, match="writer"):
        publisher.freeze(root, source, dict(values, db_path=config.db_path, research_dir=str(old)),
                         os.getpid(), request, tmp_path if managed else None)
    assert not list(root.iterdir())
    publisher.freeze(root, source, values, writer.pid, request, tmp_path if managed else None)
    if managed:
        send(request)
        status, response = receive(writer)
        assert status == 200, response
        publisher.confirm_quiesce(root, response)
        with pytest.raises(RuntimeError, match="writer"):
            publisher.confirm_retirement(root)
        send("stop")
        assert writer.wait(timeout=30) == 0
        publisher.confirm_retirement(root)
    else:
        assert _post(config, writer, "/api/installation/quiesce", {"request_id": str(uuid.uuid4())})[0] == 409
        with pytest.raises(RuntimeError, match="seal"):
            publisher.stop_standalone(root, writer, send, prior_handoff_complete=True)
        assert writer.poll() is None and not (root / "accepted.json").exists()
        assert _post(config, writer, "/api/installation/quiesce", {"request_id": request}) == (
            200, {"status": "stopping", "request_id": request})
        with pytest.raises(RuntimeError, match="seal"):
            publisher._writer(config, source, writer.pid, None, sealed_request=str(uuid.uuid4()))
        with pytest.raises(RuntimeError, match="shutdown log"), tempfile.TemporaryFile() as other:
            publisher.stop_standalone(root, writer, other, prior_handoff_complete=True)
        # Only the isolated source fixture changes this row. A committed running
        # task must prevent the owner from even signalling the live service.
        with closing(sqlite3.connect(config.db_path)) as db:
            job, status, completed = db.execute("SELECT id,status,completed_at FROM research_jobs").fetchone()
            db.execute("UPDATE research_jobs SET status='running', completed_at=NULL WHERE id=?", (job,))
            db.commit()
            with pytest.raises(RuntimeError, match="unresolved"):
                publisher.stop_standalone(root, writer, send, prior_handoff_complete=True)
            assert writer.poll() is None and not (root / "accepted.json").exists()
            db.execute("UPDATE research_jobs SET status=?, completed_at=? WHERE id=?", (status, completed, job))
            db.commit()
        checked = []
        verify = publisher.upgrade.verify_settlement

        def race(db):
            verify(db)
            assert writer.poll() is None
            assert _post(config, writer, "/api/sessions/late/research", {"question": "Too late"}) == (
                503, {"detail": "Installation is stopping"})
            checked.append(True)

        link = os.link

        def interrupt_receipt(src, dst, **kwargs):
            if Path(dst) == root / "retired.json":
                raise OSError("exit receipt interrupted")
            return link(src, dst, **kwargs)

        with monkeypatch.context() as after_scan:
            after_scan.setattr(publisher.upgrade, "verify_settlement", race)
            after_scan.setattr(os, "link", interrupt_receipt)
            with pytest.raises(OSError, match="exit receipt interrupted"):
                publisher.stop_standalone(root, writer, send, prior_handoff_complete=True)
        assert checked == [True]
        assert writer.poll() in (0, -signal.SIGTERM) and not (root / "retired.json").exists()
        with pytest.raises(FileNotFoundError, match="retired.json"):
            publisher.publish(root)
        with closing(sqlite3.connect(config.db_path)) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (18,)
        accepted_bytes = (root / "accepted.json").read_bytes()
        fsync = os.fsync

        def interrupt_sync(fd):
            if (root / "retired.json").exists() and os.path.samestat(root.stat(), os.fstat(fd)):
                raise OSError("exit directory sync interrupted")
            fsync(fd)

        with monkeypatch.context() as retry:
            retry.setattr(writer, "terminate", lambda: pytest.fail("duplicate TERM"))
            with tempfile.TemporaryFile() as other, pytest.raises(RuntimeError, match="shutdown log"):
                publisher.stop_standalone(root, writer, other, prior_handoff_complete=True)
            assert not (root / "retired.json").exists()
            with monkeypatch.context() as interrupted:
                interrupted.setattr(os, "fsync", interrupt_sync)
                with pytest.raises(OSError, match="exit directory sync interrupted"):
                    publisher.stop_standalone(root, writer, send, prior_handoff_complete=True)
            retired_bytes = (root / "retired.json").read_bytes()
            publisher.stop_standalone(root, writer, send, prior_handoff_complete=True)
            assert (root / "retired.json").read_bytes() == retired_bytes
        assert (root / "accepted.json").read_bytes() == accepted_bytes
        accepted = publisher._read(root / "accepted.json")
        assert accepted["response"] == {"status": "stopping", "offline_request": request}
        retired = publisher._read(root / "retired.json")
        assert retired["shutdown_complete"] and retired["returncode"] == writer.returncode
    return root, config, old


@pytest.mark.parametrize("managed", [True, False])
def test_publication_reentry(handoff, managed, monkeypatch):
    root, config, old = handoff
    env = installation.environment_path(config)
    registry = installation.profile_path(config)
    database = Path(config.db_path)
    receipt = installation.publication_start_path(database)
    if managed:
        before = env.read_bytes()
        # Even an equivalent edit between freeze and lock invalidates the plan.
        env.write_bytes(before.replace(b'":1800}', b'": 1800}'))
        with pytest.raises(RuntimeError, match="frozen"):
            publisher.publish(root)
        assert not receipt.exists() and not (root / "snapshot").exists()
        env.write_bytes(before)
        with monkeypatch.context() as busy:
            busy.setenv("TEST_JOB", "pending")
            with pytest.raises(subprocess.CalledProcessError):
                publisher.publish(root)
        assert not receipt.exists()
    # The reader holds the WAL open after an already committed source write.
    with closing(sqlite3.connect(database)) as keeper:
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        keeper.execute("UPDATE users SET username='in-wal'")
        keeper.commit()
        assert Path(str(database) + "-wal").stat().st_size
        def interrupted(*args):
            # A second owner must not enter during the source/target handoff.
            with pytest.raises(installation.InstallationError, match="already owned"):
                installation.InstallationOwner(config).acquire_offline()
            raise OSError("interrupted after commit")

        with monkeypatch.context() as stop:
            stop.setattr(publisher, "_finish_files", interrupted)
            with pytest.raises(OSError, match="interrupted after commit"):
                publisher.publish(root)
        assert keeper.execute("PRAGMA user_version").fetchone() == (19,)
        assert json.loads(receipt.read_bytes())["pending"]
    original = database.stat()

    def rename_user(name):
        with closing(sqlite3.connect(database)) as db:
            db.execute("UPDATE users SET username=?", (name,))
            db.commit()

    rename_user("unapproved-before-start")
    with pytest.raises(RuntimeError, match="retained format-18 facts"):
        publisher.publish(root)
    assert json.loads(receipt.read_bytes())["pending"]
    rename_user("in-wal")
    if managed:
        plan = publisher._read(root / "plan.json")
        assert publisher._prefix(config, plan, 19) == 0
        real_sync = installation._sync_directory
        for index, path in enumerate((env, registry), start=1):
            def sync(directory, path=path):
                if directory == database.parent and path.read_text() == plan["target"][path.name]:
                    raise OSError("directory sync interrupted")
                real_sync(directory)

            with monkeypatch.context() as stop:
                stop.setattr(installation, "_sync_directory", sync)
                with pytest.raises(OSError, match="directory sync interrupted"):
                    publisher.publish(root)
            assert publisher._prefix(config, plan, 19) == index
            assert path.stat().st_mode & 0o777 == 0o600
        original_env = env.read_bytes()
        assert original_env == b"".join(line for line in before.splitlines(keepends=True)
                                        if not line.startswith(b"OCTOPUS_RESEARCH_"))
        env.write_bytes(original_env + b"# drift\n")
        with pytest.raises(RuntimeError, match="frozen"):
            publisher.publish(root)
        env.write_bytes(original_env)
        target = old.resolve()
        old.unlink()
        old.symlink_to(root)
        with pytest.raises(RuntimeError, match="ownership changed"):
            publisher.publish(root)
        old.unlink()
        old.symlink_to(target)
        marker = old / ".octopus-installation"
        original_marker = marker.read_bytes()
        marker.write_text("elsewhere")
        with pytest.raises(RuntimeError, match="ownership changed"):
            publisher.publish(root)
        marker.write_bytes(original_marker)
    digest = publisher.publish(root)
    saved = json.loads(receipt.read_bytes())
    receipt.write_text(json.dumps(saved | {"boot_id": "previous-boot"}))
    assert publisher.publish(root) == digest
    assert json.loads(receipt.read_bytes())["boot_id"] == saved["boot_id"]
    assert not json.loads(receipt.read_bytes())["pending"]
    assert os.path.samestat(database.stat(), original)
    assert (installation.read_service_profile(config) is not None) is managed
    assert os.path.lexists(old) is managed
    assert env.exists() is managed and registry.exists() is managed
    with tarfile.open(root / "snapshot" / "reports.tar") as archive:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            user, = db.execute("SELECT id FROM users").fetchone()
        assert archive.extractfile(f"accounts/{user}/research/evidence.json").read() == b'{"saved":true}'
        if managed:
            assert archive.extractfile("legacy/report.md").read() == (old / "report.md").read_bytes()
            assert archive.extractfile("legacy/synthesis-failure.json").read() == b"{}"
            assert (old / ".octopus-installation").read_text().strip() == str(registry)
    # A writable probe can checkpoint WAL and change the sealed storage stamp.
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT username FROM users").fetchone() == ("in-wal",)
    assert json.loads(receipt.read_bytes())["database_files"] == list(installation._publication_database_stamp(database))
    release = publisher.upgrade.RELEASE
    target = config.model_dump(mode="json")

    def start():
        if managed:
            return serving(release, release, target, monkeypatch, managed_env=env)
        return standalone(release, release, target)

    with start() as (candidate, _):
        with pytest.raises(RuntimeError, match="ready"):
            publisher.accept_candidate(root, candidate.pid, {"status": "starting"})
        assert publisher.accept_candidate(root, candidate.pid, candidate.ready) == digest
    rename_user("new-write")
    assert publisher.publish(root) == digest
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT username FROM users").fetchone() == ("new-write",)
    with start() as (candidate, _):
        publisher.accept_candidate(root, candidate.pid, candidate.ready)
        plan = publisher._read(root / "plan.json")
        result = {"candidate": str(release), "pid_after": candidate.pid, "pid_before": plan["writer"]["pid"],
                  "candidate_verified": True, "storage_current": True, "deployed": True, "main_format": 19,
                  "handoff_request_id": plan["request_id"], "converted_baseline_sha256": digest}
        if managed:
            with pytest.raises(RuntimeError, match="acceptance"):
                publisher.finish(root, result, pid=candidate.pid, ready=candidate.ready)
            result["credential_cleanup"] = {"db_path": str(database), "revoked": True,
                                            "fresh_connection_revocation_confirmed": True, "raw_credential_removed": True}
    acceptance = (root / "admission.json").read_bytes()
    assert receipt.exists()
    previous = publisher._read(receipt) | {"boot_id": "old-boot"}
    receipt.write_text(json.dumps(previous | {"verification_digest": "0" * 64}))
    with pytest.raises(RuntimeError, match="receipt changed"):
        publisher.rebind_offline(root, result)
    receipt.write_text(json.dumps(previous))
    publisher.rebind_offline(root, result)
    assert publisher._read(receipt)["boot_id"] != "old-boot"
    with start() as (candidate, _):
        assert result["pid_after"] != candidate.pid
        with pytest.raises(RuntimeError, match="ready"):
            publisher.finish(root, result, pid=candidate.pid, ready={"status": "starting"})
        real_sync = publisher._sync_directory

        def fail_after_removal(directory):
            if directory == database.parent and not receipt.exists():
                raise OSError("interrupted before retirement")
            real_sync(directory)

        with monkeypatch.context() as interrupt:
            interrupt.setattr(publisher, "_sync_directory", fail_after_removal)
            with pytest.raises(OSError, match="before retirement"):
                publisher.finish(root, result, pid=candidate.pid, ready=candidate.ready)
        assert not receipt.exists()
        assert not (root / "retirement-ready.json").exists()
    publisher.rebind_offline(root, result)
    assert not receipt.exists()
    with start() as (candidate, _):
        publisher.finish(root, result, pid=candidate.pid, ready=candidate.ready)
        assert (root / "retirement-ready.json").exists()
        publisher.finish(root, result, pid=candidate.pid, ready=candidate.ready)
        assert (root / "admission.json").read_bytes() == acceptance
    # A later start cannot depend on the retired checkout or the recovery files.
    root.rename(root.with_name("retained-backup"))
    with serving(release, release, target, monkeypatch, managed_env=env if managed else None):
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT username FROM users").fetchone() == ("new-write",)
