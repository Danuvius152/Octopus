"""Natural handoff exercises real owners behind the public control endpoint."""

from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server import codex_login, deps, main, oauth_login
from server.app_agent import AppAgentManager
from server.app_backends import BackendSupervisor
from server.bg_tasks import BgTaskManager
from server.config import settings
from server.database import Database
from server.delegations import DelegationManager
from server.harness import (
    Harness,
    HarnessOneshotError,
    OneshotAdapter,
    OneShotContext,
    get_harness,
)
from server.harness.registry import _REGISTRY
from server.installation_admission import InstallationAdmission
from server.service_health import ServiceHealth
from server.sessions import SessionManager
from server.usage.quotas import Quotas
from server.users import token_digest
from server.wiki import app_bridge, job_events, job_notifications
from server.wiki import jobs as wiki_jobs
from server.wiki.registry import WikiRegistry
from server.wiki.store import WikiError
from tests.accounts import create_account


@pytest.fixture
async def installation(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "installation.sqlite3"))
    await db.initialize()
    admin, token = await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    monkeypatch.setattr(main, "session_manager", manager)
    for name, factory in (("bg_task_manager", BgTaskManager),
                          ("delegation_manager", DelegationManager), ("app_agent_manager", AppAgentManager),
                          ("backend_supervisor", BackendSupervisor)):
        monkeypatch.setattr(main, name, factory())
    monkeypatch.setattr(codex_login, "codex_login_manager", codex_login.CodexLoginManager())
    monkeypatch.setattr(oauth_login, "oauth_login_manager", oauth_login.OAuthLoginManager())

    class InstallationWorker(wiki_jobs.WikiWorker):
        # A separate installation owns separate cancellation records. Retain
        # the original class's failed owners for their original test/fixture.
        executing = {}
        cancellations = {}

    worker = InstallationWorker()
    monkeypatch.setattr(wiki_jobs, "worker", worker)
    registry = WikiRegistry()
    registry_module = importlib.import_module("server.wiki.registry")
    monkeypatch.setattr(registry_module, "registry", registry)
    monkeypatch.setattr(wiki_jobs, "registry", registry)
    monkeypatch.setattr(job_notifications, "registry", registry)
    monkeypatch.setattr(app_bridge, "registry", registry)
    application = FastAPI()
    application.add_middleware(InstallationAdmission)
    application.add_api_route("/api/installation/quiesce", main.quiesce_installation, methods=["POST"])
    application.add_api_route("/ready", main.readiness)
    health = ServiceHealth()
    health.open_admission()
    application.state.service_health = health
    application.state.installation_owner = SimpleNamespace(profile=object(), offline_request=None)
    agent = await db.get_system_agent()
    session = await manager.create_session(agent["id"], "Original installation")
    try:
        async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
            client.headers["Authorization"] = f"Bearer {token}"
            yield SimpleNamespace(client=client, app=application, manager=manager, session=session,
                                  admin=deps.AccountAuthentication(admin, token_digest(token)),
                                  registry=registry, worker=worker, db=db)
    finally:
        try:
            await registry.stop()
        finally:
            await db.close()


async def test_handoff_waits_for_browser_restore_after_http_waiter_leaves(installation):
    from server.routers.sessions import router

    manager, client = installation.manager, installation.client
    sid = installation.session.id
    installation.app.include_router(router)
    installation.app.dependency_overrides[deps.get_session_manager] = lambda: manager
    await manager.archive_session(sid, replace=False)
    path = f"/api/sessions/{sid}"
    generation = (await client.get(path + "/restoration")).json()["service_generation"]
    identity = {"operation_id": uuid4().hex, "service_generation": generation}
    request = {"request_id": str(uuid4())}
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_publication(event):
        if event["type"] == "session_unarchived":
            entered.set()
            await release.wait()

    manager.on_broadcast("hold-restore", hold_publication)
    waiter = asyncio.create_task(client.post(path + "/unarchive", json=identity))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        refused = await client.post("/api/installation/quiesce", json=request)
        assert refused.status_code == 409
        assert "sessions: owned operation" in refused.json()["blockers"]
        assert installation.app.state.installation_owner.offline_request is None
    finally:
        release.set()
        await asyncio.gather(waiter, return_exceptions=True)
        manager.remove_broadcast("hold-restore")
    proof = await client.post(path + "/unarchive", json=identity)
    assert proof.json()["state"] == "finished"
    accepted = await client.post("/api/installation/quiesce", json=request)
    assert accepted.status_code == 200
    assert accepted.json() == {"status": "stopping", **request}
    assert installation.app.state.installation_owner.offline_request == request["request_id"]


async def test_handoff_waits_for_an_admitted_lifecycle_operation_outside_its_short_lock(installation):
    running = installation
    request_id = str(uuid4())
    users = deps.get_user_manager()
    member = await users.create_user(username="member", password="password1")
    token = await users.issue_token(member["id"])
    legacy = running.client.build_request("POST", "/api/installation/quiesce", json={"request_id": request_id})
    legacy.url = legacy.url.copy_add_param("token", legacy.headers.pop("Authorization").removeprefix("Bearer "))
    assert (await running.client.send(legacy)).status_code == 401
    denied = await running.client.post("/api/installation/quiesce", json={"request_id": request_id},
                                       headers={"Authorization": f"Bearer {token}"})
    assert denied.status_code == 403
    assert running.app.state.installation_owner.offline_request is None
    assert (await running.client.get("/ready")).json() == {"status": "ready"}
    async with running.manager.agent_operation(running.session.agent_id):
        response = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
        assert response.status_code == 409
        assert (await running.client.get("/ready")).json() == {"status": "ready"}
        assert not running.manager._admission_closed
    response = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
    assert response.status_code == 200


async def test_handoff_recovers_the_original_question_receipt_after_child_delete(
    installation, monkeypatch, short_process_shutdown,
):
    from server.agent_manager import AgentManager
    from tests.harness_profiles import process_profile, session_turn_argv

    running = installation
    manager, parent = running.manager, running.session
    delegations = main.delegation_manager
    delegations.bind(manager, running.db)
    monkeypatch.setattr("server.delegations.delegation_manager", delegations)
    await AgentManager(running.db).create_agent(name="Worker", backend="codex", user_id=parent.user_id)
    await manager.interrupt(parent.id)
    started = asyncio.Event()
    profile = get_harness("codex").profile

    def argv(context):
        started.set()
        event = json.dumps({"type": "thread.started", "thread_id": "test"})
        code = f"import time; print({event!r}, flush=True); time.sleep(30)"
        return [sys.executable, "-u", "-c", code], {"cwd": context.working_dir}

    harness = Harness(process_profile(profile, build_turn_argv=session_turn_argv(profile, argv)))
    monkeypatch.setitem(_REGISTRY, "codex", harness)
    rec = await delegations.start_delegation(parent_session_id=parent.id, agent_name="Worker", request="Original child")
    await asyncio.wait_for(started.wait(), 3)
    failing, reading, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    lookup = manager.source_receipt
    reads = []

    async def observe(source, delivery_id, **kwargs):
        if delivery_id.startswith("agent-question:"):
            if not failing.is_set():
                failing.set()
                raise RuntimeError("Original question receipt read failed")
            reads.append((source, delivery_id, kwargs["session_id"]))
            reading.set()
            await release.wait()
        return await lookup(source, delivery_id, **kwargs)

    monkeypatch.setattr(manager, "source_receipt", observe)
    request = {"request_id": str(uuid4())}
    try:
        question_id = await manager.create_pending_question(rec.delegation_id, [{"question": "Original decision"}])
        await asyncio.wait_for(failing.wait(), 3)
        with pytest.raises(RuntimeError, match="cleanup failed"):
            await delegations.confirm_recording()
        # Cancel owns the independent terminal return. Remove its queued
        # input from the paused parent before isolating the receipt blocker.
        await delegations.cancel_delegation(rec.delegation_id, work_id=rec.work_id)
        terminal = await lookup("delegation", f"agent-terminal:{rec.work_id}", session_id=parent.id)
        assert terminal is not None and await manager.cancel_request(parent.id, terminal[1].request_id)
        assert await manager.delete_session(rec.delegation_id)
        assert await running.db.get_session_binding(rec.delegation_id) is None
        refused = await running.client.post("/api/installation/quiesce", json=request)
        assert refused.status_code == 409
        await asyncio.wait_for(reading.wait(), 2)
        again = await running.client.post("/api/installation/quiesce", json=request)
        assert again.status_code == 409
        assert running.app.state.installation_owner.offline_request is None
        release.set()
        try:
            async with asyncio.timeout(3):
                while True:
                    response = await running.client.post("/api/installation/quiesce", json=request)
                    if response.status_code == 200:
                        break
                    assert response.status_code == 409
                    await asyncio.sleep(0.01)
        except TimeoutError:
            pytest.fail(f"Quiesce still blocked after receipt recovery: {response.json()}")
        assert response.json() == {"status": "stopping", **request}
        assert reads == [("delegation", f"agent-question:{rec.work_id}:{question_id}", parent.id)]
    finally:
        release.set()
        monkeypatch.setattr(manager, "source_receipt", lookup)
        if manager.get_session(rec.delegation_id) is not None:
            await manager.delete_session(rec.delegation_id)
        await delegations.confirm_recording()


async def test_handoff_observes_original_oauth_task_then_seals_login_admission(installation, monkeypatch):
    from server.harness.login import OAuthCompletion
    from server.oauth_credentials import OAuthCredentials
    from tests.oauth_provider import patch_provider

    running = installation
    manager = oauth_login.oauth_login_manager
    provider = patch_provider(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    exchange = provider.exchange_code

    async def paused(**kwargs):
        entered.set()
        await release.wait()
        return await exchange(**kwargs)

    monkeypatch.setattr(provider, "exchange_code", paused)
    login = await manager.start(user_id=running.session.user_id)
    request = OAuthCompletion(running.session.user_id, login.id, "code", "Personal")
    waiter = asyncio.create_task(manager.complete(request, OAuthCredentials(running.db)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 409
        assert any("oauth login" in blocker for blocker in response.json()["blockers"])
        release.set()
        result = await manager.complete(request, OAuthCredentials(running.db))
        assert await running.db.get_credential(result.id, running.session.user_id)
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 200
        with pytest.raises(RuntimeError, match="admission is closed"):
            await manager.start(user_id=running.session.user_id)
    finally:
        release.set()
        await asyncio.gather(waiter, return_exceptions=True)
        await manager.shutdown()


@pytest.mark.parametrize("interruption", ["cancel", "cancel_twice", "execution_timeout"])
async def test_oneshot_unknown_keeps_original_process_in_handoff_drain(
    installation, tmp_path, monkeypatch, interruption, short_process_shutdown,
):
    from dataclasses import replace

    from server import process_groups
    from server.harness.private_settings import PrivateSettings

    running = installation
    spawn = asyncio.create_subprocess_exec
    wait_group_exit = process_groups.wait_group_exit
    created = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    timed_out = interruption == "execution_timeout"

    async def late_handle(*argv, **kwargs):
        process = await spawn(*argv, **kwargs)
        created.set_result((process, Path(argv[3])))
        if not timed_out:
            await release.wait()
        return process

    async def late_exit(pid, **kwargs):
        await wait_group_exit(pid, **kwargs)
        await release.wait()

    def argv(ctx):
        return [sys.executable, "-c", "import time; time.sleep(60)", "settings"], {
            "cwd": str(tmp_path), "private_settings": PrivateSettings({3: {"env": {}}}),
        }

    monkeypatch.setattr(asyncio, "create_subprocess_exec", late_handle)
    monkeypatch.setattr(process_groups, "wait_group_exit", late_exit)
    harness = Harness(replace(get_harness("codex").profile, binary=sys.executable,
        oneshot=OneshotAdapter.strict(argv, str)))
    monkeypatch.setitem(_REGISTRY, "codex", harness)
    calling = asyncio.create_task(harness.run_oneshot(OneShotContext(prompt="original"), timeout=0 if timed_out else 90))
    process, settings_path = await asyncio.wait_for(created, 2)
    try:
        if timed_out:
            with pytest.raises(HarnessOneshotError) as failed:
                await asyncio.wait_for(calling, 3)
            assert failed.value.code == "exit_unconfirmed"
            assert process.returncode is not None
        else:
            calling.cancel("first cancellation")
            await asyncio.sleep(0)
            if interruption == "cancel_twice":
                calling.cancel("second cancellation")
            with pytest.raises(asyncio.CancelledError, match="first cancellation"):
                async with asyncio.timeout(3):
                    await calling
            assert process.returncode is None
        assert settings_path.is_file()
        refused = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert refused.status_code == 409
        assert any("harness" in reason for reason in refused.json()["blockers"])
        release.set()
        await asyncio.wait_for(process.wait(), 2)
        async with asyncio.timeout(2):
            while harness.drain_blockers():
                await asyncio.sleep(0)
        assert not settings_path.parent.exists()
        accepted = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert accepted.status_code == 200
        with pytest.raises(Exception, match="closing|shutting down"):
            await harness.run_oneshot(OneShotContext(prompt="too late"))
    finally:
        release.set()
        if process.returncode is None:
            process.kill()
        await process.wait()
        await asyncio.gather(calling, return_exceptions=True)


@pytest.mark.parametrize("failure", ["exit_proof", "private_configuration"])
async def test_failed_oneshot_cleanup_remains_a_handoff_blocker(installation, tmp_path, monkeypatch, failure):
    from dataclasses import replace

    from server import process_groups
    from server.harness.private_settings import PrivateSettings

    private = PrivateSettings({3: {"env": {"SYNTHETIC_KEY": "test-only"}}})
    close = private.close
    if failure == "exit_proof":
        async def reject_exit(*args, **kwargs):
            raise RuntimeError("exit proof unavailable")
        monkeypatch.setattr(process_groups, "wait_group_exit", reject_exit)
    else:
        def reject_close():
            raise RuntimeError("private configuration cleanup failed")
        monkeypatch.setattr(private, "close", reject_close)

    harness = Harness(replace(get_harness("codex").profile, binary=sys.executable,
        oneshot=OneshotAdapter.strict(lambda ctx: (
            [sys.executable, "-c", "print('finished')", "settings"],
            {"cwd": str(tmp_path), "private_settings": private},
        ), lambda output: output),))
    monkeypatch.setitem(_REGISTRY, "codex", harness)
    try:
        with pytest.raises(HarnessOneshotError) as failed:
            await harness.run_oneshot(OneShotContext(prompt="original"))
        assert failed.value.code == "exit_unconfirmed"
        refused = await installation.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert refused.status_code == 409
        assert any("harness" in reason for reason in refused.json()["blockers"])
        with pytest.raises(RuntimeError, match="exit proof|private configuration"):
            await harness.shutdown()
    finally:
        close()


@pytest.mark.parametrize("resource", ["configuration", "database", "question"])
async def test_original_owner_exposes_configuration_writer_and_question_obligations(installation, resource):
    running = installation

    @asynccontextmanager
    async def hold():
        if resource == "configuration":
            async with running.db.configuration_lock:
                yield
        elif resource == "database":
            async with running.db.transaction():
                yield
        else:
            question = await running.manager.create_pending_question(running.session.id, [{"question": "Original pending question"}])
            try:
                yield
            finally:
                await running.manager.close_pending_question(running.session.id, question)

    request_id = str(uuid4())
    if resource == "database":
        # Observe the drain gate after authentication while the test owns the DB lock.
        running.app.dependency_overrides[deps.admin_write_account] = lambda: running.admin
    async with hold():
        response = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
        assert response.status_code == 409
        assert (await running.client.get("/ready")).json() == {"status": "ready"}
    async with asyncio.timeout(2):
        while True:
            response = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
            if response.status_code == 200:
                break
            await asyncio.sleep(0)


async def test_handoff_waits_for_original_notice_publication_after_its_commit(installation):
    running = installation
    entered, release = asyncio.Event(), asyncio.Event()

    async def publish(event):
        if event.get("type") == "delivery_notice":
            entered.set()
            await release.wait()

    running.manager.on_broadcast("held-notice", publish)
    notice = asyncio.create_task(running.manager.retain_result_notice(running.session.id, "notice", "Original result"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 409
    finally:
        release.set()
        await notice


async def test_handoff_waits_for_an_already_scheduled_sync_before_it_borrows_a_store(installation, tmp_path, monkeypatch):
    running = installation
    root = tmp_path / "vault"
    root.mkdir()
    running.registry.configure(None, root, "curator")
    store = running.registry.store(None)
    synchronize = store.synchronize
    entered, release = threading.Event(), threading.Event()

    def held_sync():
        entered.set()
        assert release.wait(5)
        return synchronize()

    monkeypatch.setattr(store, "synchronize", held_sync)
    running.registry.start_reconciler()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert store._users == 0
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 409
        assert (await running.client.get("/ready")).json()["status"] == "ready"
    finally:
        release.set()


async def test_wiki_attention_only_blocks_handoff_until_retirement(installation, tmp_path, monkeypatch):
    from server.routers import wiki
    from server.wiki import job_execution

    running = installation
    user = running.session.user_id
    monkeypatch.setattr(wiki_jobs, "WikiWorker", type(running.worker))
    monkeypatch.setattr(job_execution, "registry", running.registry)
    running.app.include_router(wiki.router)
    running.app.dependency_overrides[deps.scope_user_id] = lambda: user
    running.app.dependency_overrides[wiki.verify_token] = lambda: "owner"
    root = tmp_path / "vault"
    root.mkdir()
    running.registry.configure(user, root, "curator")
    jobs = wiki_jobs.WikiJobs(user)
    job = jobs.maintain("attention", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    current = jobs.update(job["id"], status="running")
    ref = job_execution.prepare(jobs, current, current["items"], "worker", "request")
    details = f"/api/wiki/jobs/{job['id']}/details"
    request = {"request_id": str(uuid4())}
    await jobs.cancel(job["id"], None)
    await asyncio.gather(*running.worker.cancellations.values())
    assert (await running.client.get(details)).json()["settlement_phase"] == "attention"
    refused = await running.client.post("/api/installation/quiesce", json=request)
    assert refused.status_code == 409
    assert "wiki worker: curator, queued wake or cancellation cleanup" in refused.json()["blockers"]
    job_execution.transition(jobs, job["id"], ref, "unknown", retired=True)
    await jobs.verify(job["id"], None)
    assert (await running.client.get(details)).json()["settlement_phase"] == "attention"
    accepted = await running.client.post("/api/installation/quiesce", json=request)
    assert accepted.status_code == 200, accepted.text


async def test_quiesce_rejects_an_outbox_commit_after_the_disk_observation(installation, tmp_path, monkeypatch):
    from tests.test_wiki_job_events import enqueue

    running = installation
    root = tmp_path / "vault"
    root.mkdir()
    running.registry.configure(running.session.user_id, root, "curator")
    jobs = wiki_jobs.WikiJobs(running.session.user_id)
    job = enqueue(jobs)
    original = job_notifications.drain_blockers
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()

    def pause_after_read():
        assert threading.get_ident() != loop_thread
        result = original()
        assert not result
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return result

    monkeypatch.setattr(job_notifications, "drain_blockers", pause_after_read)
    request = asyncio.create_task(running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with jobs.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job_events.subscribe(db, job["id"], job_events.Requester(jobs.user_id, "human"))
        jobs.update(job["id"], status="completed")
    finally:
        release.set()
        response = await request
    assert response.status_code == 409, response.text
    assert running.app.state.installation_owner.offline_request is None
    assert original() == ("unacknowledged notification",)


async def test_terminal_wiki_job_keeps_unacked_delivery_owned_between_receiver_attempts(installation, tmp_path, monkeypatch):
    from tests.test_wiki_job_events import enqueue

    running = installation
    root = tmp_path / "vault"
    root.mkdir()
    running.registry.configure(running.session.user_id, root, "curator")
    jobs = wiki_jobs.WikiJobs(running.session.user_id)
    job = enqueue(jobs)
    with jobs.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        job_events.subscribe(db, job["id"], job_events.Requester(jobs.user_id, "human"))
    jobs.update(job["id"], status="completed")
    request_id = str(uuid4())
    response = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
    assert response.status_code == 409

    receive = running.db.receive_wiki_job_notice

    async def failed_receive(*args, **kwargs):
        raise RuntimeError("Temporary receive failure")

    monkeypatch.setattr(running.db, "receive_wiki_job_notice", failed_receive)
    with pytest.raises(RuntimeError, match="Temporary receive"):
        await job_notifications.dispatch(jobs, running.manager)
    # No receiver task is currently running; the original durable ACK is missing.
    response = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
    assert response.status_code == 409
    monkeypatch.setattr(running.db, "receive_wiki_job_notice", receive)
    await job_notifications.dispatch(jobs, running.manager)
    response = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
    assert response.status_code == 200


async def test_a_partial_seal_never_publishes_a_success_receipt(installation, monkeypatch):
    running = installation
    request_id = str(uuid4())

    def failed_gate():
        raise RuntimeError("Second producer gate failed")

    monkeypatch.setattr(running.worker, "begin_shutdown", failed_gate)
    # Transport turns the real endpoint failure into its HTTP response.
    async with AsyncClient(transport=ASGITransport(app=running.app, raise_app_exceptions=False), base_url="http://test") as client:
        response = await client.post("/api/installation/quiesce", json={"request_id": request_id},
                                     headers=running.client.headers)
        assert response.status_code == 500
        ready = await client.get("/ready")
    assert ready.status_code == 503
    assert ready.json() == {"status": "stopping"}
    assert running.app.state.installation_owner.offline_request is None
    assert running.manager._admission_closed


async def test_success_receipt_can_be_retrieved_only_by_its_original_request(installation):
    running = installation
    running.app.state.quotas = Quotas(running.db)
    request_id = str(uuid4())
    first = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
    assert first.status_code == 200
    assert running.app.state.quotas.closing
    second = await running.client.post("/api/installation/quiesce", json={"request_id": request_id})
    assert second.status_code == 200
    assert first.json() == second.json() == {"status": "stopping", "request_id": request_id}
    ready = await running.client.get("/ready")
    assert ready.json() == {"status": "stopping", "offline_request": request_id}
    other = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
    assert other.status_code == 409


@pytest.mark.parametrize("boundary", ["registry", "store"])
async def test_handoff_refuses_contended_thread_admission_without_waiting(installation, tmp_path, boundary):
    running = installation
    root = tmp_path / "vault"
    root.mkdir()
    running.registry.configure(None, root, "curator")
    store = running.registry.store(None)
    entered, release = threading.Event(), threading.Event()
    lock = running.registry._lock if boundary == "registry" else store._lifecycle

    def held_boundary():
        with lock:
            entered.set()
            release.wait(3)

    thread = asyncio.create_task(asyncio.to_thread(held_boundary))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        start = time.monotonic()
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 409
        assert time.monotonic() - start < .5
    finally:
        release.set()
        await thread


async def test_sealed_wiki_refuses_ordinary_work_and_shutdown_still_receives_final_changes(installation, tmp_path):
    running = installation
    root = tmp_path / "vault"
    root.mkdir()
    note = root / "note.md"
    note.write_text("# Before\nOriginal bytes.\n")
    running.registry.configure(None, root, "curator")
    store = running.registry.store(None)
    response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
    assert response.status_code == 200
    with pytest.raises(WikiError, match="admission"):
        store.read("note.md")
    with pytest.raises(WikiError, match="admission"):
        await running.registry.run_sync(store.synchronize)
    note.write_text("# Final\nFinal observer synchronization is still owned.\n")
    await running.registry.stop()
    with closing(sqlite3.connect(store.db_path)) as db:
        assert db.execute("SELECT title FROM documents WHERE path='note.md'").fetchone()[0] == "Final"


async def test_a_cancelled_sync_waiter_keeps_its_original_thread_owned(installation):
    running = installation
    entered, release = threading.Event(), threading.Event()

    def original_operation():
        entered.set()
        assert release.wait(5)

    waiting = asyncio.create_task(running.registry.run_sync(original_operation))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        waiting.cancel()
        await asyncio.sleep(0)
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 409
        assert not waiting.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
    assert response.status_code == 200


async def test_shutdown_crossing_reconcile_deadline_finishes_original_sync_and_closes_resources(installation, tmp_path, monkeypatch):
    running = installation
    root = tmp_path / "vault"
    root.mkdir()
    running.registry.configure(None, root, "curator")
    store = running.registry.store(None)
    synchronize = store.synchronize
    entered, release = threading.Event(), threading.Event()

    def held_sync():
        entered.set()
        assert release.wait(5)
        return synchronize()

    monkeypatch.setattr(store, "synchronize", held_sync)
    monkeypatch.setattr(settings, "wiki_reconcile_seconds", 0)
    running.registry.start_reconciler()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        stopping = asyncio.create_task(running.registry.stop())
        await asyncio.sleep(0)
        release.set()
        await stopping
        assert store._retired and store._events_released
        assert running.registry.idle
    finally:
        release.set()


async def test_failed_app_bridge_cleanup_remains_a_handoff_blocker(installation, tmp_path, monkeypatch):
    running = installation
    root = tmp_path / "viewer.data" / "vaults" / "notes" / "repo"
    root.mkdir(parents=True)
    (root / "note.md").write_text("# Preserved\nOriginal content.\n")
    running.registry.configure(running.session.user_id, root, "curator", "viewer")
    row = {"id": "viewer", "app_dir": str(tmp_path / "viewer"), "user_id": running.session.user_id}
    mutation = await app_bridge.begin(row, "POST", "save", {"vault": "notes"}, json.dumps({"path": "note.md"}).encode())
    assert mutation is not None
    finish = mutation._finish

    def failed_cleanup():
        raise RuntimeError("Original journal cleanup failed")

    monkeypatch.setattr(mutation, "_finish", failed_cleanup)
    with pytest.raises(RuntimeError, match="journal cleanup"):
        await mutation.finish()
    response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
    assert response.status_code == 409
    assert any("journal" in reason for reason in response.json()["blockers"])
    # Explicit original journal recovery confirms the effect before handoff.
    monkeypatch.setattr(mutation, "_finish", finish)
    mutation.history.recover()
    response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
    assert response.status_code == 200


async def test_quiesce_blocks_on_blocked_wiki_account_and_recovery_gate_or_handle(installation, tmp_path):
    running = installation
    user_id = running.session.user_id
    root = tmp_path / "wiki-vault"
    root.mkdir()
    running.registry.configure(user_id, root, "curator")
    state = running.registry.state(user_id)

    # 1. Account in _blocked blocks quiesce.
    running.registry.block(user_id)
    try:
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 409
        assert any("transition" in reason or "wiki" in reason.lower() for reason in response.json()["blockers"])
    finally:
        running.registry.unblock(user_id)

    # 2. Active RecoveryManager handle blocks quiesce.
    recoveries = running.registry.recoveries()
    key = recoveries.key(user_id)
    recoveries._handles[key] = object()
    try:
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 409
        assert any("recovery" in reason.lower() for reason in response.json()["blockers"])
    finally:
        recoveries._handles.pop(key, None)

    # 3. Held RecoveryManager.gate blocks quiesce.
    entered, release = threading.Event(), threading.Event()
    def hold_gate():
        with recoveries.gate(user_id):
            entered.set()
            assert release.wait(5)

    holder = threading.Thread(target=hold_gate)
    holder.start()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        response = await running.client.post("/api/installation/quiesce", json={"request_id": str(uuid4())})
        assert response.status_code == 409
        assert any("recovery" in reason.lower() for reason in response.json()["blockers"])
    finally:
        release.set()
        holder.join(timeout=5)

    # 4. Notifications and app bridge drain blockers inspect _blocked accounts.
    journal = state / "external-change.json"
    journal.write_text(json.dumps({"id": "pending", "phase": "prepared"}))
    running.registry.block(user_id)
    try:
        assert app_bridge.drain_blockers()
        with closing(sqlite3.connect(state / "index.sqlite3")) as db, db:
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO jobs(id,request_key,payload_hash,payload,status,items,created_at,updated_at) "
                       "VALUES('j1','k1','h1','{}','queued','[]','2026-01-01','2026-01-01')")
            db.execute("INSERT INTO wiki_job_subscribers(id,job_id,owner,kind,target,request_id,client_id,created_at) "
                       "VALUES('s1','j1',?,'human','t1','r1','', '2026-01-01')", (user_id,))
        assert job_notifications.drain_blockers()
    finally:
        journal.unlink(missing_ok=True)
        running.registry.unblock(user_id)

    # 5. Nested handoff_guard -> begin_shutdown succeeds once idle, and
    # RecoveryManager._require_open rejects admission afterwards.
    with running.registry.handoff_guard():
        running.registry.begin_shutdown()
    with pytest.raises(WikiError) as failure:
        with recoveries.gate(user_id):
            pytest.fail("Recovery gate opened after admission was sealed")
    assert failure.value.status == 503


async def test_stop_all_held_processes_retires_remaining_sessions_after_timeout(installation, monkeypatch):
    from server.sessions import processes as processes_mod

    running = installation
    manager = running.manager
    agent = await running.db.get_system_agent()
    s1 = running.session
    s2 = await manager.create_session(agent["id"], "Second held")
    s3 = await manager.create_session(agent["id"], "Third held")

    monkeypatch.setattr(processes_mod, "_HELD_STOP_TIMEOUT", 0.15)
    for idx, sess in enumerate((s1, s2, s3), start=1):
        sess._run.backend = SimpleNamespace(name=f"backend-{idx}")
        sess._run.held_since = time.monotonic()

    retired: list[str] = []
    hang = asyncio.Event()

    async def fake_retire(session, backend, *, reason="process_ended"):
        retired.append(session.id)
        if session.id == s1.id:
            await hang.wait()

    async def fake_await_retirement(session, *, timeout=None):
        if session.id == s1.id:
            await hang.wait()

    monkeypatch.setattr(manager, "_retire_backend", fake_retire)
    monkeypatch.setattr(manager, "_await_backend_retirement", fake_await_retirement)

    try:
        with pytest.raises(RuntimeError, match="Held process retirement remains unconfirmed") as exc_info:
            await manager.stop_all_held_processes()
        assert s1.id in str(exc_info.value)
        assert set(retired) == {s1.id, s2.id, s3.id}
    finally:
        hang.set()
        for sess in (s1, s2, s3):
            sess._run.backend = None
            sess._run.held_since = None


async def test_stop_all_held_processes_runs_concurrently_and_aggregates_failures(installation, monkeypatch):
    from server.sessions import processes as processes_mod

    running = installation
    manager = running.manager
    agent = await running.db.get_system_agent()
    s1 = running.session
    s2 = await manager.create_session(agent["id"], "Healthy held")
    s3 = await manager.create_session(agent["id"], "Second hanging held")

    timeout = 0.15
    monkeypatch.setattr(processes_mod, "_HELD_STOP_TIMEOUT", timeout)
    for idx, sess in enumerate((s1, s2, s3), start=1):
        sess._run.backend = SimpleNamespace(name=f"backend-{idx}")
        sess._run.held_since = time.monotonic()

    retired: list[str] = []
    hang = asyncio.Event()

    async def fake_retire(session, backend, *, reason="process_ended"):
        retired.append(session.id)
        if session.id in {s1.id, s3.id}:
            await hang.wait()

    async def fake_await_retirement(session, *, timeout=None):
        if session.id in {s1.id, s3.id}:
            await hang.wait()

    monkeypatch.setattr(manager, "_retire_backend", fake_retire)
    monkeypatch.setattr(manager, "_await_backend_retirement", fake_await_retirement)

    try:
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="Held process retirement remains unconfirmed") as exc_info:
            await manager.stop_all_held_processes()
        elapsed = time.monotonic() - started
        message = str(exc_info.value)
        assert s1.id in message and s3.id in message
        assert set(retired) == {s1.id, s2.id, s3.id}
        assert elapsed < timeout * 2, f"Expected concurrent shutdown (< {timeout * 2:.2f}s), took {elapsed:.2f}s"
    finally:
        hang.set()
        for sess in (s1, s2, s3):
            sess._run.backend = None
            sess._run.held_since = None


async def test_drain_turns_from_owned_task_does_not_spin_and_waits_for_peer(installation):
    manager = installation.manager
    peer_finished = asyncio.Event()

    async def peer():
        await asyncio.sleep(0.05)
        peer_finished.set()

    peer_task = asyncio.create_task(peer(), name="peer-owned-task")
    manager._own_task(peer_task)

    async def caller():
        return await manager.drain_turns(timeout=1.0)

    caller_task = asyncio.create_task(caller(), name="caller-owned-task")
    manager._own_task(caller_task)

    active = await asyncio.wait_for(caller_task, timeout=1.0)
    assert active == 0
    assert peer_finished.is_set()
    assert peer_task.done()


async def test_start_compact_after_admission_closed_returns_closed_or_idempotent_receipt(installation):
    from server.sessions.client_submissions import input_digest
    from server.submission_models import SubmissionConflict

    manager = installation.manager
    session = installation.session
    db = installation.db

    # Persist an existing compact submission and an existing message submission
    # before closing admission so we can verify idempotency and conflict checks.
    await db.admit_client_submission(
        session.id, "existing-compact", input_digest({"kind": "compact"}), "req-existing-compact",
        payload={"operation": {"kind": "compact"}, "source": "human", "delivery_id": None,
                 "work_id": None, "order": 1, "question_session_id": None, "question_id": None,
                 "native_session_id": None},
        receipt={"accepted": True, "disposition": "accepted"},
    )
    await db.admit_client_submission(
        session.id, "existing-msg",
        input_digest({"content": "hello", "attachment_ids": [], "wiki_mode": None}),
        "req-existing-msg",
        payload={"operation": {"kind": "message", "content": "hello", "attachment_ids": [], "wiki_mode": None},
                 "source": "human", "delivery_id": None, "work_id": None, "order": 2,
                 "question_session_id": None, "question_id": None},
        receipt={"accepted": True, "disposition": "accepted"},
    )

    manager.close_admission()
    assert id(session) not in manager._session_owners

    # 1. New compact after shutdown closure is refused without creating an owner.
    closed_receipt = await manager.start_compact(session.id, client_request_id="new-compact")
    assert closed_receipt.accepted is False
    assert closed_receipt.disposition == "closed"
    completion = await closed_receipt.wait()
    assert completion.state == "shutdown" and completion.reason == "shutdown"
    assert id(session) not in manager._session_owners

    # 2. Existing compact returns idempotent receipt without creating an owner.
    existing_receipt = await manager.start_compact(session.id, client_request_id="existing-compact")
    assert existing_receipt.accepted is True
    assert existing_receipt.request_id == "req-existing-compact"
    assert id(session) not in manager._session_owners

    # 3. Conflicting existing client_request_id raises SubmissionConflict.
    with pytest.raises(SubmissionConflict):
        await manager.start_compact(session.id, client_request_id="existing-msg")
    assert id(session) not in manager._session_owners


@pytest.mark.parametrize("stage", ["oversized", "refresh", "save", "receipt", "commit"])
async def test_connector_handoff_after_browser_leaves(installation, monkeypatch, stage):
    import httpx

    from server.connector_manager import ConnectorManager
    from server.connectors.oauth import ConnectorLoginClosed
    from server.oauth_providers import OAuthTokenSet
    from server.routers import connectors

    app, client, db = installation.app, installation.client, installation.db
    manager = ConnectorManager(db)
    app.state.connector_manager = manager
    monkeypatch.setattr(connectors, "_manager", manager)
    app.include_router(connectors.router)
    owner = installation.session.user_id
    app.dependency_overrides[deps.header_account_id] = lambda: owner
    await manager.create_custom_connector(
        kind="handoff", display_name="Test", client_id="id", client_secret="secret", pkce=False,
        authorize_url="https://example.org/auth", token_url="https://example.org/token",
        scopes=[], api_base="https://example.org/api",
    )
    original = await manager.complete_install(
        kind="handoff", user_id=owner, token_set=OAuthTokenSet("old", "refresh", time.time() - 1),
    )
    iid = original["id"]
    start = {"kind": "handoff", "installation_id": iid}
    path = "/api/connectors/oauth/"
    request = {"request_id": str(uuid4())}

    async def link():
        response = await client.post(path + "start", json=start)
        assert response.status_code == 201, response.text
        login = manager.logins.get(response.json()["login_id"])
        return login, {"code": "abc", "state": f"{login.login_id}:{login.state}"}

    idle, unused = await link()
    assert not manager.drain_blockers()
    login, params = await link()
    entered, release = asyncio.Event(), asyncio.Event()
    calls, saves = [], []
    persist = db.authorize_connector_installation

    commit = db.conn.commit
    cancel = None

    async def hold_ack():
        await commit()
        if saves and not entered.is_set():
            entered.set()
            await release.wait()

    if stage == "commit":
        # Authentication would wait for the very commit this test releases after the response.
        app.dependency_overrides[deps.admin_write_account] = lambda: installation.admin
        monkeypatch.setattr(db.conn, "commit", hold_ack)

    async def save(**kwargs):
        saves.append(kwargs["expected_existing_id"])
        if stage == "save":
            entered.set()
            await release.wait()
        result = await persist(**kwargs)
        if stage == "receipt":
            entered.set()
            await release.wait()
        return result

    async def respond(req):
        calls.append(req.url)
        if stage in {"oversized", "refresh"}:
            entered.set()
            await release.wait()
        if stage == "oversized":
            return httpx.Response(400, stream=httpx.ByteStream(b'{"error":"invalid_grant"}'.ljust(1024 * 1024 + 1)))
        return httpx.Response(200, stream=httpx.ByteStream(
            b'{"access_token":"new","refresh_token":"new-refresh","expires_in":3600}'))

    monkeypatch.setattr(db, "authorize_connector_installation", save)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: AsyncClient(transport=httpx.MockTransport(respond), **kw))
    waiter = asyncio.create_task(manager.get_access_token(iid, owner) if stage == "refresh"
                                 else client.get(path + "callback", params=params))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        refused = await client.post("/api/installation/quiesce", json=request)
        assert refused.status_code == 409
        assert any(reason.startswith("connectors:") for reason in refused.json()["blockers"])
        assert manager.logins.get(idle.login_id) is idle and idle.status.value == "pending"
        if stage == "commit":
            assert db.drain_blockers() and login.status.value == "processing"
            cancel = asyncio.create_task(manager.logins.cancel(login.login_id))
            monkeypatch.setattr("server.connector_manager._REFRESH_SHUTDOWN_SECONDS", .01)
            monkeypatch.setattr(main, "app", app)
            with pytest.raises(RuntimeError, match="cleanup unconfirmed: connectors"):
                await main._shutdown_service(db, {"connectors"}, None, None, None, None)
            assert not cancel.done() and manager.drain_blockers() and db.drain_blockers()
        elif stage in {"save", "receipt"}:
            monkeypatch.setattr("server.connector_manager._REFRESH_SHUTDOWN_SECONDS", .01)
            with pytest.raises(RuntimeError, match="connection kept open"):
                await db.close()
            assert await db.get_connector_installation(iid)
            assert manager.drain_blockers()
    finally:
        release.set()
        await asyncio.gather(waiter, return_exceptions=True)
        if cancel is not None:
            assert await asyncio.wait_for(cancel, 2) is login
    async with asyncio.timeout(3):
        while manager.drain_blockers():
            await asyncio.sleep(.005)
    assert len(calls) == 1
    if stage == "refresh":
        assert (await manager.get_access_token(iid, owner))["access_token"] == "new"
    elif stage == "oversized":
        assert login.status.value == "error"
    else:
        assert login.status.value == "success" and login.installation_id == iid
    assert saves == ([iid] if stage in {"save", "receipt", "commit"} else [])
    assert [row["id"] for row in await manager.list_installations(user_id=owner)] == [iid]
    if stage == "commit":
        await db.close()
        assert db._conn is None
        return
    assert (await client.post("/api/installation/quiesce", json=request)).status_code == 200
    with pytest.raises(ConnectorLoginClosed):
        manager.logins.resolve_callback(unused["state"])
    with pytest.raises(ConnectorLoginClosed):
        manager.logins.start(connector=idle.connector, client_id="id", redirect_uri=idle.redirect_uri)
    assert (await client.post(path + "start", json=start)).status_code == 503
    page = await client.get(path + "callback", params=unused)
    assert page.status_code == 503 and "start a new connection" in page.text.lower()
    assert len(calls) == 1
