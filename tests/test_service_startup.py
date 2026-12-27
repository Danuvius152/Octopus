"""The public ASGI lifespan owns storage before recovering or producing work."""

import asyncio
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from server import main
from server.config import settings
from server.database import Database
from server.deps import get_session_manager
from server.knowledge import encode, for_account
from server.service_installation import (
    InstallationError,
    InstallationOwner,
    configure_service,
)
from server.sessions import SessionManager
from server.wiki.registry import registry
from tests import test_api as api
from tests.accounts import create_account
from tests.test_service_shutdown import service as service
from tests.test_service_shutdown import synthetic_cli

client = api.client


@pytest.mark.parametrize("collision", ["dotenv", "renamed-dotenv", "directory", "sidecar"])
async def test_metrics_cannot_take_configuration_or_future_directories(service, tmp_path, monkeypatch, collision):
    from server import monitor
    from server.config import Settings

    metrics = Path(settings.metrics_db_path)
    if collision.endswith("dotenv"):
        env = tmp_path / "selected.env"
        env.touch()
        config = Settings(_env_file=env, **settings.model_dump())
        monkeypatch.setattr(settings, "_dotenv_sources", config.dotenv_sources)
        if collision == "dotenv":
            monkeypatch.setattr(settings, "metrics_db_path", str(env))
        else:
            env.rename(metrics)
    else:
        parent = metrics if collision == "directory" else Path(str(metrics) + "-wal")
        monkeypatch.setattr(settings, "attachments_dir", str(parent / "uploads"))
    async with main.app.router.lifespan_context(main.app):
        assert monitor.monitor is not None and not monitor.monitor.available
        if collision.endswith("dotenv"):
            assert Path(settings.metrics_db_path).read_bytes() == b""
        else:
            Path(settings.attachments_dir).mkdir(parents=True, exist_ok=True)
            assert not metrics.is_file()


async def test_looping_metrics_path_does_not_block_ordinary_files(service, tmp_path, monkeypatch):
    from server import monitor
    from server.monitor.files import is_metrics_file

    metrics = Path(settings.metrics_db_path)
    metrics.symlink_to(metrics)
    ordinary = tmp_path / "ordinary"
    ordinary.write_text("ordinary")
    resolve = Path.resolve

    def resolve_on_python312(path, *args, **kwargs):
        if path == metrics:
            raise RuntimeError("Symlink loop")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_on_python312)
    async with main.app.router.lifespan_context(main.app):
        assert monitor.monitor is not None and not monitor.monitor.available
        assert not is_metrics_file(ordinary)
        assert is_metrics_file(metrics)
        assert metrics.is_symlink()


async def test_spa_protects_metrics_and_aliases(tmp_path, monkeypatch):
    from fastapi import FastAPI

    dist = tmp_path / "dist"
    dist.mkdir()
    metrics = dist / "old.db"
    metrics.write_bytes(b"private bytes")
    monkeypatch.setattr(settings, "metrics_db_path", str(metrics))
    (dist / "index.html").write_text("ordinary")
    (dist / "alias.js").hardlink_to(metrics)
    (dist / "404.html").hardlink_to(metrics)
    application = FastAPI()
    application.mount("/", main.CheckedStaticFiles(directory=str(dist), html=True))
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        index = await client.get("/")
        assert index.text == "ordinary"
        cached = await client.get("/", headers={"If-None-Match": index.headers["etag"]})
        assert cached.status_code == 304 and cached.headers["etag"] == index.headers["etag"]
        for url in ("/old.db", "/alias.js", "/missing"):
            response = await client.get(url, headers={"Range": "bytes=0-6"})
            assert response.status_code == 404 and b"private" not in response.content
            conditional = await client.get(url, headers={"If-None-Match": "*"})
            assert conditional.status_code == 404 and "etag" not in conditional.headers
        metrics.unlink()
        metrics.symlink_to(metrics)
        assert (await client.get("/")).text == "ordinary"


@pytest.mark.parametrize("fault", ["corrupt", "prune", "mixed", "app", "wiki", "not-directory"])
async def test_unavailable_metrics_preserve_login_and_chat(service, tmp_path, monkeypatch, fault):
    from server import monitor

    path = Path(settings.metrics_db_path)
    if fault in {"mixed", "app", "wiki"}:
        database = Database(settings.db_path)
        await database.initialize()
        try:
            owner, _ = await create_account(database, extra_roots=[tmp_path])
            if fault == "wiki":
                registration = registry.state(owner["id"]) / "config.json"
                registration.parent.mkdir(parents=True, exist_ok=True)
                registration.write_text('{"root":')
            if fault == "app":
                await database.save_application(app_id="legacy", name="App", app_dir=str(tmp_path),
                                                status="ready", created_at="time", updated_at="time",
                                                user_id=owner["id"])
        finally:
            await database.close()
        path = (Path(settings.users_root) / owner["id"] if fault == "mixed" else tmp_path) / "legacy.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(settings, "metrics_db_path", str(path))
        with sqlite3.connect(path) as legacy:
            legacy.execute("CREATE TABLE legacy(value TEXT)")
        legacy.close()
        original = path.read_bytes()
    elif fault == "not-directory":
        blocker = path.parent / "ordinary"
        blocker.write_text("ordinary")
        monkeypatch.setattr(settings, "metrics_db_path", str(blocker / ".." / path.name))
    elif fault == "corrupt":
        path.write_bytes(b"unreadable metrics")
    else:
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE samples(ts REAL, metric TEXT, value REAL, labels TEXT)")
            db.execute("INSERT INTO samples VALUES (0, 'old', 0, NULL)")
            db.execute("CREATE TRIGGER keep_samples BEFORE DELETE ON samples "
                       "BEGIN SELECT RAISE(ABORT, 'cleanup failed'); END")
        db.close()
    synthetic_cli(monkeypatch, [], (
        "print('{\"type\":\"thread.started\",\"thread_id\":\"test-thread\"}', flush=True)\n"
        "print('{\"type\":\"turn.completed\",\"usage\":{}}', flush=True)\n"
        "for line in sys.stdin: pass\n"
    ))
    main.app.include_router(main.auth_router.router)
    async with main.app.router.lifespan_context(main.app):
        assert monitor.monitor is not None and not monitor.monitor.available
        if fault in {"mixed", "app", "wiki"}:
            user = owner
        else:
            user, _ = await create_account(service.db, extra_roots=[tmp_path])
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
            login = await client.post("/api/auth/login", json={
                "username": user["username"], "password": "owned-test-password",
            })
            assert login.status_code == 200, login.text
        agent = await service.db.get_system_agent()
        session = await service.create_session(agent["id"], "chat", str(tmp_path), backend="codex")
        receipt = await service.start_message(session.id, "finish")
        assert (await asyncio.wait_for(receipt.wait(), 5)).outcome.status == "success"
        assert main.app.state.service_health.state == "ready"
        assert monitor.monitor.health.started_at > 0
    assert monitor.monitor is None
    if fault == "wiki":
        assert registration.read_text() == '{"root":'
    if fault == "not-directory":
        assert not path.exists() and blocker.read_text() == "ordinary"
    if fault == "corrupt":
        assert path.read_bytes() == b"unreadable metrics"
    elif fault in {"mixed", "app", "wiki"}:
        assert path.read_bytes() == original
        assert not list(path.parent.glob("legacy.db-*"))


async def test_default_working_directory_does_not_exclude_instance_metrics(service, tmp_path, monkeypatch):
    from server import monitor

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "default_working_dir", ".")
    monkeypatch.setattr(settings, "db_path", "octopus.db")
    monkeypatch.setattr(settings, "metrics_db_path", "octopus-metrics.db")
    async with main.app.router.lifespan_context(main.app):
        assert monitor.monitor is not None and monitor.monitor.available
        assert (tmp_path / "octopus-metrics.db").is_file()


async def test_startup_logs_effective_watchdogs_and_global_override(service, monkeypatch, caplog):
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 300)
    monkeypatch.setattr(settings, "turn_idle_timeout_by_backend", {})
    monkeypatch.setattr(settings, "turn_max_seconds", -1)
    caplog.set_level("INFO", logger=main.__name__)
    async with main.app.router.lifespan_context(main.app):
        assert "backend=antigravity-cli idle_limit_seconds=300 idle_warning_seconds=None" in caplog.text
        assert "idle_policy_source=global overall_limit_seconds=0" in caplog.text
        assert "OCTOPUS_TURN_IDLE_TIMEOUT_SECONDS=300 overrides the 1800s idle profile for antigravity-cli" in caplog.text


async def test_direct_asgi_refuses_a_second_owner_before_creating_the_database(service):
    owner = InstallationOwner(settings)
    owner.acquire()
    try:
        with pytest.raises(InstallationError, match="already owned"):
            async with main.app.router.lifespan_context(main.app):
                pass
        assert not Path(settings.db_path).exists()
    finally:
        owner.close()


async def test_readiness_exposes_recovery_and_shutdown_without_claiming_a_dead_process(client, monkeypatch):
    from server.service_health import ServiceHealth

    health = ServiceHealth()
    monkeypatch.setattr(api.app.state, "service_health", health, raising=False)
    assert (await client.get("/health")).status_code == 200
    pending = await client.get("/ready")
    assert pending.status_code == 503 and pending.json()["status"] == "starting"
    health.open_admission()
    ready = await client.get("/ready")
    assert ready.status_code == 200 and ready.json()["status"] == "ready"
    health.begin_shutdown()
    assert (await client.get("/api/monitor/health")).status_code == 503
    stopped = await client.get("/ready")
    assert stopped.status_code == 503 and stopped.json()["status"] == "stopping"
    assert (await client.get("/health")).status_code == 200


async def test_incomplete_fork_scan_failure_prevents_service_startup(service, monkeypatch):
    async def fail_scan(database):
        assert database.health.state == "starting"
        raise sqlite3.OperationalError("incomplete fork scan failed")

    monkeypatch.setattr(Database, "load_incomplete_forks", fail_scan)
    main.app.add_api_route("/ready", main.readiness)
    with pytest.raises(sqlite3.OperationalError, match="incomplete fork scan failed"):
        async with main.app.router.lifespan_context(main.app):
            pytest.fail("service started without recovering incomplete forks")

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        assert (await client.get("/ready")).status_code == 503


@pytest.mark.parametrize("startup_wait", ["metrics", "tunnel"])
async def test_service_rechecks_undelivered_forks_after_startup_waits(service, tmp_path, monkeypatch, startup_wait):
    db = Database(settings.db_path)
    await db.initialize()
    source = SessionManager()
    try:
        user, _ = await create_account(db)
        agent = await db.get_system_agent(user["id"])
        await source.initialize(db)
        parent = await source.create_session(agent["id"], "Source")
        finish = db.finish_full_copy_fork

        async def lose_ack(*args):
            await finish(*args)
            raise asyncio.CancelledError

        monkeypatch.setattr(db, "finish_full_copy_fork", lose_ack)
        for label in ("Intact copy", "Redirected copy"):
            with pytest.raises(asyncio.CancelledError):
                await source.duplicate_session(parent.id, label=label, user_id=user["id"])
        rows = {row["name"]: row for row in await db.load_sessions()}
    finally:
        await db.close()

    redirected = rows["Redirected copy"]
    intact = rows["Intact copy"]
    copy = Path(redirected["working_dir"])
    store_factory = main.MetricsStore
    observed = []

    def replace_copy():
        observed.append((
            main.app.state.service_health.state,
            service.get_session(redirected["id"], user["id"]),
            service.get_session(intact["id"], user["id"]),
        ))
        copy.rename(tmp_path / "original-copy")
        copy.mkdir()
        (copy / "keep.txt").write_text("Unrelated data")

    def replace_before_metrics_initialization(*args):
        replace_copy()
        return store_factory(*args)

    class TestTunnel:
        def __init__(self, *, port):
            self.port = port

        async def start(self):
            await asyncio.sleep(0)
            replace_copy()
            return None

        async def stop(self):
            pass

    if startup_wait == "metrics":
        monkeypatch.setattr(main, "MetricsStore", replace_before_metrics_initialization)
    else:
        monkeypatch.setattr(settings, "enable_tunnel", True)
        monkeypatch.setattr(main, "CloudflareTunnel", TestTunnel)
    async with main.app.router.lifespan_context(main.app):
        assert main.app.state.service_health.state == "ready"
        assert service.get_session(intact["id"], user["id"]) is not None
        assert service.get_session(redirected["id"], user["id"]) is None
        assert observed == [("starting", None, None)]
        assert (copy / "keep.txt").read_text() == "Unrelated data"
        saved = {row["id"]: row for row in await service.db.load_sessions()}
        assert json.loads(saved[redirected["id"]]["fork_metadata"])["copy_delivery_pending"] is True
        assert not await service.db.load_incomplete_forks()


async def test_due_schedules_wait_for_the_service_recovery_gate(service, tmp_path, monkeypatch):
    starts = []
    synthetic_cli(monkeypatch, starts)
    db = Database(settings.db_path)
    await db.initialize()
    user, _ = await create_account(db)
    agent = await db.get_system_agent()
    await db.update_agent(agent["id"], backend="codex")
    now = datetime.now(UTC)
    context = for_account(session_id="schedule-entry", request_id="due-at-startup",
                          user_id=user["id"], prompt="Run after recovery")
    await db.save_schedule(
        schedule_id="due-at-startup", agent_id=agent["id"], name="Startup gate",
        prompt="Run after recovery", created_at=now.isoformat(),
        run_at=(now + timedelta(seconds=.3)).isoformat(), knowledge_context=encode(context),
    )
    await db.close()
    # Keep a real startup storage operation pending. The application must not
    # dispatch a due fire while any later initialization is still blocked.
    lock = sqlite3.connect(settings.metrics_db_path)
    lock.execute("BEGIN EXCLUSIVE")
    entered, stop = asyncio.Event(), asyncio.Event()

    async def serve():
        async with main.app.router.lifespan_context(main.app):
            entered.set()
            await stop.wait()

    owner = asyncio.create_task(serve())
    try:
        await asyncio.sleep(.7)
        assert not entered.is_set(), "the storage lock did not hold startup"
        assert starts == [], "a schedule dispatched before startup recovery completed"
        lock.rollback()
        await asyncio.wait_for(entered.wait(), 5)
        async with asyncio.timeout(5):
            while not starts:
                await asyncio.sleep(.01)
        assert len(starts) == 1
    finally:
        lock.close()
        stop.set()
        await owner


@pytest.mark.parametrize(("config", "verified_binding"), [
    ('{"invalid":', False),
    ('{"root":"/unavailable-test-vault","curator_agent_id":"curator","vault_id":"00000000-0000-0000-0000-000000000001"}', True),
])
async def test_invalid_wiki_registration_keeps_the_workbench_and_diagnostic_endpoint_available(
    service, config, verified_binding,
):
    from server import monitor

    db = Database(settings.db_path)
    await db.initialize()
    user, bearer = await create_account(db)
    await db.close()
    path = registry.state(user["id"]) / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text(config)
    main.app.add_api_route("/ready", main.readiness)
    main.app.include_router(main.wiki_router.router)
    main.app.add_exception_handler(main.WikiError, main._wiki_error)
    async with main.app.router.lifespan_context(main.app):
        assert monitor.monitor is not None and monitor.monitor.available == verified_binding
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
            assert (await client.get("/ready")).status_code == 200
            diagnostic = await client.get("/api/wiki/config", headers={"Authorization": f"Bearer {bearer}"})
            assert diagnostic.status_code == 503
            assert "registration is invalid" in diagnostic.json()["detail"]
            assert path.read_text() == config


@pytest.mark.parametrize("overlap", ["vault", "state", "lock", "lock-route"])
async def test_managed_wiki_registration_does_not_claim_antigravity_home(service, tmp_path, monkeypatch, overlap):
    home = tmp_path / "host"
    monkeypatch.setenv("HOME", str(home))
    vault = tmp_path / "provider-state" / "notes"
    vault.mkdir(parents=True)
    home.mkdir()
    # This ASGI fixture does not run in a dedicated systemd cgroup.
    monkeypatch.setattr("server.service_installation._verify_service", lambda profile: None)
    db = Database(settings.db_path)
    await db.initialize()
    try:
        user, bearer = await create_account(db, extra_roots=[vault.parent])
        curator = await db.get_system_agent(user["id"])
    finally:
        await db.close()
    state = registry.state(user["id"])
    protected = {"vault": vault, "state": state, "lock": home / ".gemini", "lock-route": home / "native-login"}[overlap]
    protected.mkdir(parents=True, exist_ok=True)
    lock = state / "config.lock"
    if overlap == "lock":
        state.mkdir(parents=True)
        lock.symlink_to(protected / "lock-target")
    elif overlap == "lock-route":
        (home / ".gemini").symlink_to(lock / ".." / os.path.relpath(protected, state), target_is_directory=True)
    else:
        (home / ".gemini").symlink_to(protected, target_is_directory=True)
    login = protected / "login.json"
    login.write_bytes(b'{"retained":"host-fixture"}')
    configure_service(settings, unit="octopus-wiki-test.service", manager="user")
    main.app.include_router(main.wiki_router.router)
    main.app.add_exception_handler(main.WikiError, main._wiki_error)
    monkeypatch.setitem(main.app.dependency_overrides, get_session_manager, lambda: service)
    async with main.app.router.lifespan_context(main.app):
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
            response = await client.put("/api/wiki/config", headers={"Authorization": f"Bearer {bearer}"},
                                        json={"root": str(vault), "curator_agent_id": curator["id"]})
    if overlap == "lock":
        assert response.status_code == 503, response.text
        assert "registration lock unavailable" in response.json()["detail"]
        assert lock.readlink() == protected / "lock-target"
    else:
        assert response.status_code == 409, response.text
        assert "host Antigravity home" in response.json()["detail"]
    assert list(protected.iterdir()) == [login]
    assert login.read_bytes() == b'{"retained":"host-fixture"}'
    assert not (state / "config.json").exists()
    assert not lock.exists()
    assert not (vault / ".octopus-vault").exists()


@pytest.mark.parametrize("managed", [False, True], ids=["standalone", "managed"])
@pytest.mark.parametrize("path_error", ["symlink-loop", "non-directory"])
async def test_wiki_config_with_an_unresolvable_host_antigravity_home(service, tmp_path, monkeypatch, managed, path_error):
    home = tmp_path / "host"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("server.service_installation._verify_service", lambda profile: None)
    vault = tmp_path / "vault"
    vault.mkdir()
    db = Database(settings.db_path)
    await db.initialize()
    try:
        user, bearer = await create_account(db, extra_roots=[vault])
        curator = await db.get_system_agent(user["id"])
    finally:
        await db.close()
    if managed:
        configure_service(settings, unit="octopus-wiki-test.service", manager="user")
    main.app.include_router(main.wiki_router.router)
    main.app.add_exception_handler(main.WikiError, main._wiki_error)
    monkeypatch.setitem(main.app.dependency_overrides, get_session_manager, lambda: service)
    headers = {"Authorization": f"Bearer {bearer}"}
    async with main.app.router.lifespan_context(main.app):
        async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
            initial = await client.put("/api/wiki/config", headers=headers,
                                       json={"root": str(vault), "curator_agent_id": curator["id"]})
            assert initial.status_code == 200, initial.text
            if path_error == "symlink-loop":
                (home / ".gemini").symlink_to(".gemini")
            else:
                (home / "component").write_text("ordinary file")
                (home / ".gemini").symlink_to("component/../login")
            response = await client.get("/api/wiki/config", headers=headers)
    if managed:
        assert response.status_code == 503, response.text
        assert "Cannot resolve the host Antigravity home" in response.json()["detail"]
    else:
        assert response.status_code == 200, response.text
        assert response.json() == initial.json()
