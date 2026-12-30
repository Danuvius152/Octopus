"""Quota access through real account grants and controlled native processes."""

import asyncio
import base64
import json
import os
import sqlite3
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server import codex_login, deps
from server.applications import app_scope_token
from server.config import settings
from server.database import Database
from server.mcp_identity import mint
from server.users import token_digest
from tests.accounts import create_account

URL = "/api/usage/quotas"
REFRESH = URL + "/refresh"


@pytest.fixture
def quota_app():
    return FastAPI()


@pytest.fixture
async def quotas(tmp_path, monkeypatch, _hermetic_execution_boundary, quota_app):
    from server.routers.usage import router
    from server.usage.quotas import Quotas

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setattr(settings, "codex_home_dir", str(tmp_path / "credentials"))
    for name in ("CODEX_ACCESS_TOKEN", "OPENAI_ACCESS_TOKEN", "CODEX_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    app = quota_app
    app.include_router(router)
    db = Database(":memory:")
    app.state.quotas = Quotas(db)
    await db.initialize()
    monkeypatch.setattr(codex_login, "codex_login_manager", codex_login.CodexLoginManager(db))
    cli = tmp_path / "quota"
    cli.write_text(f"#!{sys.executable}\n" + Path(__file__).with_name("_fixtures").joinpath("quota_cli.py").read_text())
    cli.chmod(0o700)
    _hermetic_execution_boundary.allow_fake_executable(cli)
    monkeypatch.setattr(settings, "codex_app_server_binary", str(cli))
    monkeypatch.setattr(settings, "antigravity_cli_binary", str(cli))
    try:
        user, token = await create_account(db)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers={"Authorization": "Bearer " + token}) as client:
            yield client, user["id"], token
    finally:
        await app.state.quotas.shutdown()
        await db.close()


async def test_local_quota_access_is_private_and_does_not_touch_token(quotas):
    client, owner, token = quotas
    db = deps.get_user_manager().db
    other, _ = await create_account(db, username="other-owner")
    for key, backend, label, account in [
        ("private-id", "codex", "Work", owner), ("other-id", "codex", "Foreign", other["id"]),
        ("irrelevant", "claude-code", "Claude", owner), ("hidden", "codex", "Disabled", owner),
    ]:
        await db.save_credential(key, backend, label, "oauth", "private-cipher", "2026", account)
    await db.update_credential("hidden", status="disabled")
    at = "2026-01-01T00:00:00+00:00"
    await db.touch_token(token_digest(token), at=at)
    res = await client.get(URL)
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    assert (await db.get_token(token_digest(token)))["last_seen_at"] == at
    assert [(r["backend"], r["label"], r["shared"]) for r in res.json()["sources"]] == [
        ("codex", None, True), ("antigravity-cli", None, True), ("codex", "Work", False),
    ]
    assert all(not r["windows"] and not r["can_refresh"] for r in res.json()["sources"])
    assert not any(value in res.text for value in (owner, "private-", "Foreign", "Claude", "Disabled"))
    for params in ({"user_id": owner}, {"token": token}, {"credential": "private-id"}):
        assert (await client.get(URL, params=params)).status_code == 422
    for bearer in (app_scope_token("app"), mint("session"), mint("session", run_lease_id="lease")):
        denied = await client.get(URL, headers={"Authorization": "Bearer " + bearer})
        assert denied.status_code == 401 and denied.headers["cache-control"] == "no-store"

def codex(home, account="account-secret", token="access"):
    home.mkdir(parents=True, exist_ok=True)
    claims = {"https://api.openai.com/auth": {"chatgpt_user_id": "user-secret", "chatgpt_plan_type": "plus"}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    (home / "auth.json").write_text(json.dumps({"tokens": {
        "login_owner_id": "owner-secret", "account_id": account, "access_token": token, "id_token": f"x.{payload}.x",
    }}))
    limits = {"accountId": account, "ordinaryUsageAllowed": None,
              "rateLimits": {"primary": {"usedPercent": 90}},
              "rateLimitsByLimitId": {"codex": {"primary": {"usedPercent": 40, "windowDurationMins": 300}},
                                      "extra": {"primary": {"usedPercent": 25}}}}
    response = {"account": {"userId": "user-secret", "account": {"type": "chatgpt", "planType": "plus",
                            "workspaceName": "private", "email": "private@example.com"}}, "limits": limits}
    (home / "reply").write_text(json.dumps(response))
    return response


def agy(home):
    path = home / ".gemini/antigravity-cli/antigravity-oauth-token"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("host-secret")
    (home / "reply").write_text(json.dumps({"command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini", "buckets": [{"id": "secret", "name": "Pro", "window": "weekly", "remaining_fraction": 1}]}
    ]}}}))
    return path


async def sources(client):
    response = await client.get(URL)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert "secret" not in response.text and "private" not in response.text
    return response.json()["sources"]


async def refresh(client, mode="manual", **kwargs):
    return await client.post(REFRESH, json={"mode": mode}, **kwargs)


@asynccontextmanager
async def slow_lookup(monkeypatch, tmp_path, request):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    original = Path.stat
    first = True

    def slow_stat(path, *args, **kwargs):
        nonlocal first
        info = original(path, *args, **kwargs)
        if path == tmp_path / "quota" and first:
            # The binary lookup follows the old login observation.
            first = False
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "quota lookup blocked the event loop"
        return info

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", slow_stat)
        old = asyncio.create_task(request)
        try:
            await asyncio.wait_for(entered.wait(), 2)
            yield old
        finally:
            release.set()
            await asyncio.gather(old, return_exceptions=True)


@pytest.mark.parametrize("entry", ["snapshot", "refresh"])
async def test_slow_login_observation_cannot_discard_a_new_subscription(
    quotas, quota_app, tmp_path, monkeypatch, entry,
):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    request = sources(client) if entry == "snapshot" else refresh(client, "open")
    async with slow_lookup(monkeypatch, tmp_path, request) as old:
        codex(home, account="successor")
        assert (await refresh(client)).json()["operations"][0]["status"] == "complete"
        current = (await sources(client))[0]
        assert current["windows"]
    result = await old
    if entry == "snapshot":
        assert result[0] == current or not result[0]["can_refresh"]
    else:
        assert result.json() == {"operations": []}
    assert (await sources(client))[0] == current
    assert (tmp_path / "starts").read_text().splitlines() == [str(home)]
    assert not quota_app.state.quotas.drain_blockers()


@pytest.mark.parametrize("change", ["auth", "config", "revoke", "republish", "shutdown", "cancel"])
async def test_slow_quota_lookup_rechecks_authority_and_files(quotas, quota_app, tmp_path, monkeypatch, change):
    client, owner, token = quotas
    home = await explicit(owner)
    config = home / "config.toml"
    config.write_text('profile="work"\n[profiles.work]\ncli_auth_credentials_store="file"\n')
    await refresh(client)
    assert (await sources(client))[-1]["windows"]
    service = quota_app.state.quotas
    request = refresh(client) if change in ("shutdown", "cancel") else client.get(URL)
    async with slow_lookup(monkeypatch, tmp_path, request) as old:
        if change == "auth":
            codex(home, account="new")
        elif change == "config":
            config.write_text('cli_auth_credentials_store="keyring"')
        elif change == "republish":
            await service.db.update_credential("one", secret_encrypted="replacement")
        elif change == "revoke":
            await deps.get_user_manager().revoke_token(token)
        elif change == "shutdown":
            service.begin_shutdown()
        else:
            old.cancel()
    if change == "cancel":
        assert old.cancelled()
    elif change == "shutdown":
        assert [op["status"] for op in old.result().json()["operations"]] == ["busy"]
    elif change == "revoke":
        assert old.result().status_code == 401
    else:
        assert all(not s["windows"] for s in old.result().json()["sources"])
        assert not (await sources(client))[-1]["windows"]
    assert (tmp_path / "starts").read_text().splitlines() == [str(home)]
    assert not service.drain_blockers()


async def test_get_without_sample_supersedes_delayed_refresh_before_admission(quotas, tmp_path, monkeypatch):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    delivered = asyncio.Event()
    release = asyncio.Event()
    thread = asyncio.to_thread

    async def delay_return(func, *args, **kwargs):
        result = await thread(func, *args, **kwargs)
        if asyncio.current_task() is old and not delivered.is_set():
            delivered.set()
            await release.wait()
        return result

    monkeypatch.setattr(asyncio, "to_thread", delay_return)
    old = asyncio.create_task(refresh(client))
    try:
        await asyncio.wait_for(delivered.wait(), 2)
        codex(home, account="new")
        row = (await sources(client))[0]
        assert row["can_refresh"] and not row["windows"]
    finally:
        release.set()
        result = await old
    assert result.json()["operations"] == []
    assert (await refresh(client)).json()["operations"][0]["status"] == "complete"
    assert (tmp_path / "starts").read_text().splitlines() == [str(home)]


@pytest.mark.parametrize("phase", ["get", "admission", "launch", "publish", "api_key"])
async def test_subscription_changed_before_delivery_without_another_get(
    quotas, quota_app, tmp_path, monkeypatch, phase,
):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    auth = home / "auth.json"
    if phase in ("get", "api_key"):
        await refresh(client)
        previous = (await sources(client))[0]
        assert previous["windows"]
    if phase == "api_key":
        auth.write_text('{"auth_mode":"apikey"}')
        # Warm the native file cache without changing the public quota state.
        from server.harness.quota import file_login, revision
        assert file_login(auth, revision(auth)) is None
    old = asyncio.to_thread
    reads = 0
    replaced = False
    at = {"launch": 2, "publish": 3}.get(phase, 1)
    db = quota_app.state.quotas.db
    original = db.quota_credentials

    async def count_scope(*args):
        nonlocal reads
        reads += 1
        if phase == "publish" and reads == 4:
            # The receipt must not erase evidence of an obsolete publication.
            codex(home)
        return await original(*args)

    async def replace_after_read(func, *args, **kwargs):
        nonlocal replaced
        result = await old(func, *args, **kwargs)
        if reads == at and not replaced:
            replaced = True
            codex(home, account="account-secret" if phase == "api_key" else "other")
        return result

    monkeypatch.setattr(db, "quota_credentials", count_scope)
    monkeypatch.setattr(asyncio, "to_thread", replace_after_read)
    if phase in ("get", "api_key"):
        row = (await sources(client))[0]
        assert not row["windows"] and row["reason"] == "unverified"
    else:
        assert (await refresh(client)).json()["operations"] == []
    assert replaced
    if phase == "api_key":
        assert (await sources(client))[0]["windows"] == previous["windows"]
    else:
        assert not (await sources(client))[0]["windows"]
    assert (tmp_path / "starts").exists() == (phase in ("get", "api_key", "publish"))
    if phase == "admission":
        assert (await sources(client))[0]["retry_after"] == 0


async def test_replacement_during_other_provider_lookup_only_hides_changed_source(quotas, tmp_path, monkeypatch):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    material = agy(tmp_path)
    await refresh(client)
    before = await sources(client)
    assert all(row["windows"] for row in before)
    original = Path.stat
    changed = False

    def switch(path, *args, **kwargs):
        nonlocal changed
        if path == material and not changed:
            changed = True
            codex(home, account="other")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", switch)
    first, second = await sources(client)
    assert changed and not first["windows"] and not first["can_refresh"]
    assert second["windows"] == before[1]["windows"]


@pytest.mark.parametrize("shared_binary", [False, True])
async def test_quota_shared_watch_dispatches_to_every_affected_source(quotas, tmp_path, monkeypatch, shared_binary):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    agy(tmp_path)
    thread = asyncio.to_thread

    async def replace_after_read(func, *args, **kwargs):
        result = await thread(func, *args, **kwargs)
        if shared_binary:
            (tmp_path / "quota").touch()
        else:
            home.rename(tmp_path / "old")
        return result

    with monkeypatch.context() as edge:
        edge.setattr(asyncio, "to_thread", replace_after_read)
        first, second = await sources(client)
    assert not first["can_refresh"]
    assert second["can_refresh"] == (not shared_binary)
    if not shared_binary:
        (tmp_path / "old").rename(home)
    assert all(row["can_refresh"] for row in await sources(client))


async def test_token_rotation_during_read_preserves_the_verified_subscription(quotas, tmp_path, monkeypatch):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    await refresh(client)
    previous = (await sources(client))[0]
    async with slow_lookup(monkeypatch, tmp_path, sources(client)) as delayed:
        codex(home, token="rotated")
    assert not (await delayed)[0]["windows"]
    assert (await sources(client))[0]["windows"] == previous["windows"]
    codex(home, account="other")
    assert not (await sources(client))[0]["windows"]
    codex(home)
    assert not (await sources(client))[0]["windows"]


@pytest.mark.parametrize("phase", ["launch", "publish", "receipt"])
async def test_slow_disk_cannot_keep_a_quota_slot_or_post_after_timeout(
    quotas, quota_app, tmp_path, clock, monkeypatch, phase,
):
    from server.usage import quotas as service

    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    monkeypatch.setattr(service, "PROBE_SECONDS", .45)
    state = quota_app.state.quotas
    original = state.db.quota_credentials
    lookup = Path.stat
    block = threading.Event()
    release = threading.Event()
    entered = threading.Event()
    reads = 0

    async def mark_phase(*args):
        nonlocal reads
        reads += 1
        if reads == {"launch": 2, "publish": 3, "receipt": 4}[phase]:
            block.set()
        return await original(*args)

    def slow(path, *args, **kwargs):
        if path == tmp_path / "quota" and block.is_set():
            entered.set()
            assert release.wait(5)
        return lookup(path, *args, **kwargs)

    monkeypatch.setattr(state.db, "quota_credentials", mark_phase)
    monkeypatch.setattr(Path, "stat", slow)
    try:
        post = await asyncio.wait_for(refresh(client), 2)
        assert entered.is_set()
        assert post.status_code == 503 or post.json()["operations"] == []
        assert not state.drain_blockers()
        assert (tmp_path / "starts").exists() == (phase != "launch")
    finally:
        release.set()
    assert bool((await sources(client))[0]["windows"]) == (phase == "receipt")
    clock[0] += 16
    assert (await refresh(client)).json()["operations"][0]["status"] == "complete"
    assert len((tmp_path / "starts").read_text().splitlines()) == (1 if phase == "launch" else 2)


async def test_quota_batch_shares_one_instance_and_isolates_watch_failure(quotas, tmp_path, monkeypatch):
    import errno

    from server.harness.path_observation import PathObservation

    client, owner, _ = quotas
    codex(tmp_path / ".codex")
    agy(tmp_path)
    homes = [await explicit(owner, key) for key in ("one", "two", "three")]
    opened = 0
    initialize = PathObservation.__init__
    watch = PathObservation.watch

    def limited(instance):
        nonlocal opened
        opened += 1
        if opened > 1:
            raise OSError(errno.EMFILE, "instance limit")
        initialize(instance)

    def exhausted(instance, path):
        if path == homes[1] / "auth.json":
            raise OSError(errno.ENOSPC, "watch limit")
        watch(instance, path)

    monkeypatch.setattr(PathObservation, "__init__", limited)
    with monkeypatch.context() as edge:
        edge.setattr(PathObservation, "watch", exhausted)
        rows = await sources(client)
        assert opened == 1 and len(rows) == 5
        assert all(row["can_refresh"] for row in rows[:2])
        assert sum(row["can_refresh"] for row in rows[2:]) == 2
    opened = 0
    assert all(row["can_refresh"] for row in await sources(client))
    assert opened == 1


async def test_cancelled_quota_reader_retires_file_watches_off_loop(quotas, tmp_path, monkeypatch):
    from server.usage import quotas as service

    client, _, _ = quotas
    codex(tmp_path / ".codex")
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(service, "_watch_slots", slots)
    loop_thread = threading.get_ident()
    closed = {}
    close = os.close

    def record(fd):
        try:
            if os.readlink(f"/proc/self/fd/{fd}") == "anon_inode:inotify":
                closed[fd] = threading.get_ident()
        finally:
            close(fd)

    monkeypatch.setattr(os, "close", record)
    async with slow_lookup(monkeypatch, tmp_path, sources(client)) as delayed:
        inode = (tmp_path / ".codex/auth.json").stat().st_ino
        outstanding = set()
        for path in Path("/proc/self/fdinfo").iterdir():
            try:
                if f" ino:{inode:x} " in path.read_text():
                    outstanding.add(int(path.name))
            except FileNotFoundError:
                continue
        assert outstanding
        delayed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delayed
        busy = await client.get(URL)
        assert busy.status_code == 503 and busy.headers["cache-control"] == "no-store"
    assert await asyncio.to_thread(slots.acquire, timeout=2)
    slots.release()
    assert outstanding <= closed.keys()
    assert loop_thread not in closed.values()
    assert (await sources(client))[0]["can_refresh"]


async def test_slow_read_cannot_invalidate_new_probe(quotas, quota_app, tmp_path, monkeypatch):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    hold = home / "hold"
    hold.touch()
    try:
        async with slow_lookup(monkeypatch, tmp_path, sources(client)) as old:
            codex(home, account="new")
            active = asyncio.create_task(refresh(client))
            await wait_starts(tmp_path, 1)
        assert not (await old)[0]["windows"]
    finally:
        hold.unlink()
    assert (await active).json()["operations"][0]["status"] == "complete"
    assert (await sources(client))[0]["windows"]
    assert len((tmp_path / "starts").read_text().splitlines()) == 1
    assert not quota_app.state.quotas.drain_blockers()


async def test_quota_config_and_launch_path_do_not_block_loop(quotas, tmp_path, monkeypatch):
    import glob

    client, owner, _ = quotas
    home = await explicit(owner)
    (home / "config.toml").write_text('cli_auth_credentials_store="file"')
    loop_thread = threading.get_ident()
    scan = glob.glob
    opened = os.open
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    files = set()

    def check_open(path, flags, *args, **kwargs):
        if path in (home / "auth.json", home / "config.toml"):
            assert threading.get_ident() != loop_thread
            files.add(path.name)
        return opened(path, flags, *args, **kwargs)

    def slow_scan(pattern, *args, **kwargs):
        if ".nvm" in pattern:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        return scan(pattern, *args, **kwargs)

    monkeypatch.setattr(glob, "glob", slow_scan)
    monkeypatch.setattr(os, "open", check_open)
    operation = asyncio.create_task(refresh(client))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not (tmp_path / "starts").exists()
        assert (await sources(client))[-1]["can_refresh"]
    finally:
        release.set()
        response = await operation
    assert files == {"auth.json", "config.toml"}
    assert response.json()["operations"][0]["status"] == "complete"


async def test_complete_native_read_only_and_login_continuity(quotas, tmp_path, monkeypatch):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    material = agy(tmp_path)
    monkeypatch.setenv("AGY_SERVER", "shared-old-login")
    monkeypatch.setenv("GOOGLE_API_KEY", "other")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "other-model")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "setup-only")
    monkeypatch.setenv("OCTOPUS_GITHUB_OAUTH_CLIENT_SECRET", "oauth-only")
    assert all(row["can_refresh"] for row in await sources(client))
    starts = tmp_path / "starts"
    assert not starts.exists()
    post = await refresh(client, "open")
    assert post.status_code == 200 and post.headers["cache-control"] == "no-store"
    assert "windows" not in post.text and "secret" not in post.text
    first, second = await sources(client)
    assert [w["remaining_pct"] for w in first["windows"]] == [60, 75]
    assert first["ordinary_allowed"] is None
    assert second["windows"][0]["remaining_pct"] == 100 and second["windows"][0]["reset_at"] is None
    assert (await refresh(client, "open")).status_code == 200
    assert len(starts.read_text().splitlines()) == 2
    codex(home, token="rotated")
    assert (await sources(client))[0] == first
    material.write_text("changed")
    codex(home, account="other")
    assert all(not row["windows"] for row in await sources(client))


@pytest.fixture
def clock(monkeypatch):
    from server.harness import quota
    from server.usage import quotas

    now = [1800000000]
    monkeypatch.setattr(quotas, "time", lambda: now[0])
    monkeypatch.setattr(quotas, "monotonic", lambda: now[0])
    monkeypatch.setattr(quota, "time", lambda: now[0])
    return now


async def explicit(owner, key="one"):
    db = deps.get_user_manager().db
    await db.save_credential(key, "codex", "Work", "oauth", "publication-" + key, "2026", owner)
    home = Path(codex_login.codex_home_for(key))
    codex(home)
    return home


async def wait_starts(root, count):
    async with asyncio.timeout(4):
        path = root / "starts"
        while not path.exists() or len(path.read_text().splitlines()) < count:
            await asyncio.sleep(.01)


async def test_refresh_parameters_and_authority(quotas):
    client, owner, _ = quotas
    for body in ({"mode": "manual", "account": owner}, {"mode": "periodic"}, {}, {"mode": "open", "path": "/"}):
        response = await client.post(REFRESH, json=body)
        assert response.status_code == 422 and response.headers["cache-control"] == "no-store"
    for bearer in (app_scope_token("app"), mint("session"), mint("session", run_lease_id="lease")):
        assert (await refresh(client, headers={"Authorization": "Bearer " + bearer})).status_code == 401


@pytest.mark.parametrize("exit_mode", ["revoke", "cancel"])
async def test_shared_probe_keeps_the_other_caller_and_private_subscriptions_separate(quotas, tmp_path, exit_mode):
    client, owner, token = quotas
    db = deps.get_user_manager().db
    other, bearer = await create_account(db, username="other-owner")
    headers = {"Authorization": "Bearer " + bearer}
    home = await explicit(other["id"])
    material = agy(tmp_path)
    hold = tmp_path / "hold"
    hold.touch()
    first = asyncio.create_task(refresh(client))
    await wait_starts(tmp_path, 1)
    joined = asyncio.create_task(refresh(client, headers=headers))
    # The second account's independent probe proves its POST was admitted.
    await wait_starts(tmp_path, 2)
    if exit_mode == "cancel":
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    else:
        await deps.get_user_manager().revoke_token(token)
    hold.unlink()
    second = await joined
    assert [v["status"] for v in second.json()["operations"]] == ["complete", "complete"]
    assert sorted((tmp_path / "starts").read_text().splitlines()) == sorted([str(tmp_path), str(home)])
    if exit_mode == "revoke":
        assert (await first).status_code == (await client.get(URL)).status_code == 401
    client.headers.update(headers)
    rows = await sources(client)
    assert len(rows) == 3 and rows[1]["windows"] and rows[2]["windows"]
    client.headers["Authorization"] = "Bearer " + await deps.get_user_manager().issue_token(owner)
    assert len(await sources(client)) == 2
    material.unlink()
    assert not (await sources(client))[1]["windows"]


@pytest.mark.parametrize("change", ["revoke", "republish", "reconnect", "replace_agy"])
@pytest.mark.parametrize("failed", [False, True])
async def test_late_success_or_error_cannot_return_or_publish(quotas, tmp_path, change, failed):
    client, owner, token = quotas
    manager = deps.get_user_manager()
    if change == "replace_agy":
        path = agy(tmp_path)
        home = tmp_path
    else:
        home = await explicit(owner)
    (home / "hold").touch()
    if failed:
        (home / "fail").touch()
    operation = asyncio.create_task(refresh(client))
    await wait_starts(tmp_path, 1)
    if change == "revoke":
        await manager.revoke_token(token)
    elif change == "replace_agy":
        path.write_text("new")
    elif change == "reconnect":
        await manager.db.update_credential("one", needs_reconnect=True)
    else:
        await manager.db.update_credential("one", secret_encrypted="same-account-new-publication")
    (home / "hold").unlink()
    post = await operation
    if change == "revoke":
        assert post.status_code == 401
        client.headers["Authorization"] = "Bearer " + await manager.issue_token(owner)
    else:
        assert post.json() == {"operations": []}
    if change == "reconnect":
        assert len(await sources(client)) == 2
    else:
        row = (await sources(client))[-1]
        assert not row["windows"] and row["reason"] is None and row["needs_refresh"]


async def test_freshness_cooldown_reset_and_empty_replacement(quotas, tmp_path, clock):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    reply = codex(home)
    (home / "notify-only").touch()
    assert (await refresh(client, "open")).json()["operations"][0]["status"] == "failed"
    assert not (await sources(client))[0]["windows"]
    clock[0] += 14
    assert (await refresh(client, "open")).json()["operations"] == [{"status": "cooldown", "retry_after": 1}]
    (home / "notify-only").unlink()
    clock[0] += 1
    await refresh(client)
    sample = clock[0]
    clock[0] += 299
    assert (await refresh(client, "open")).json()["operations"] == []
    assert (await sources(client))[0]["status"] == "measured"
    clock[0] += 1
    assert (await sources(client))[0]["status"] == "stale"
    (home / "fail").touch()
    await refresh(client, "open")
    old = (await sources(client))[0]
    assert old["reason"] == "failed" and old["sampled_at"] == sample and old["windows"][0]["remaining_pct"] == 60
    (home / "fail").unlink()
    clock[0] += 15
    pools = reply["limits"]["rateLimitsByLimitId"]
    del pools["extra"]
    pools["codex"]["primary"]["resetsAt"] = clock[0] + 3
    (home / "reply").write_text(json.dumps(reply))
    await refresh(client)
    assert len((await sources(client))[0]["windows"]) == 1
    clock[0] += 3
    reset = (await sources(client))[0]
    assert reset["status"] == "expired" and not reset["windows"]
    clock[0] += 12
    await refresh(client)
    clock[0] += 15
    reply["limits"]["rateLimitsByLimitId"] = {}
    (home / "reply").write_text(json.dumps(reply))
    await refresh(client)
    cleared = (await sources(client))[0]
    assert not cleared["windows"] and cleared["reason"] == "not_provided"
    assert len((tmp_path / "starts").read_text().splitlines()) == 6


@pytest.mark.parametrize("switch", [False, True])
async def test_quota_read_timeout_retries_only_the_same_sample_on_open(
    quotas, tmp_path, clock, monkeypatch, quota_app, switch,
):
    from server.usage import quotas as service

    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    await refresh(client)
    previous = (await sources(client))[0]
    assert previous["status"] == "measured"
    clock[0] += 15
    hold = home / "hold-limits"
    hold.touch()
    with monkeypatch.context() as edge:
        edge.setattr(service, "PROBE_SECONDS", .6)
        post = asyncio.create_task(refresh(client))
        try:
            async with asyncio.timeout(2):
                while not (home / "limits-requested").exists():
                    await asyncio.sleep(.01)
            if switch:
                codex(home, account="other")
                assert (await sources(client))[0]["status"] == "missing"
            result = await asyncio.wait_for(post, 3)
        finally:
            hold.unlink()
            await asyncio.gather(post, return_exceptions=True)
    assert not quota_app.state.quotas.drain_blockers()
    current = (await sources(client))[0]
    if switch:
        assert result.json()["operations"] == []
        assert current["status"] == "missing" and current["reason"] is None and not current["windows"]
    else:
        assert result.json()["operations"][0]["status"] == "failed"
        assert current["status"] == "stale" and current["reason"] == "failed"
        assert current["sampled_at"] == previous["sampled_at"] and current["windows"] == previous["windows"]
    assert current["needs_refresh"]
    clock[0] += 14
    assert (await refresh(client, "open")).json()["operations"] == [{"status": "cooldown", "retry_after": 1}]
    clock[0] += 1
    assert (await refresh(client, "open")).json()["operations"][0]["status"] == "complete"
    fresh = (await sources(client))[0]
    assert fresh["status"] == "measured" and fresh["sampled_at"] == clock[0]
    assert (await refresh(client, "open")).json()["operations"] == []
    assert (tmp_path / "starts").read_text().splitlines() == [str(home)] * 3


async def time_out_quota_read(client, home):
    hold = home / "hold-limits"
    marker = home / "limits-requested"
    marker.unlink(missing_ok=True)
    hold.touch()
    try:
        receipt = await asyncio.wait_for(refresh(client), 3)
        assert marker.exists() and receipt.json()["operations"][0]["status"] == "failed"
    finally:
        hold.unlink()


async def test_consecutive_quota_timeouts_preserve_each_callers_retry(quotas, tmp_path, clock, monkeypatch):
    from server.usage import quotas as service

    client, _, first = quotas
    db = deps.get_user_manager().db
    _, second = await create_account(db, username="second-owner")
    _, third = await create_account(db, username="third-owner")
    home = tmp_path / ".codex"
    codex(home)
    await refresh(client)
    previous = (await sources(client))[0]
    assert previous["status"] == "measured"
    with monkeypatch.context() as edge:
        edge.setattr(service, "PROBE_SECONDS", .6)
        for token in (first, second):
            clock[0] += 15
            client.headers["Authorization"] = "Bearer " + token
            assert (await sources(client))[0]["status"] == "measured"
            await time_out_quota_read(client, home)
            assert (await sources(client))[0]["status"] == "stale"

    clock[0] += 15
    for token in (third, second, first):
        client.headers["Authorization"] = "Bearer " + token
        row = (await sources(client))[0]
        assert row["windows"] == previous["windows"] and row["sampled_at"] == previous["sampled_at"]
        if token == third:
            assert row["status"] == "measured" and row["reason"] is None
            assert (await refresh(client, "open")).json()["operations"] == []
        else:
            assert row["status"] == "stale" and row["reason"] == "failed" and row["needs_refresh"]
    assert (await refresh(client, "open")).json()["operations"][0]["status"] == "complete"
    for token in (first, second, third):
        client.headers["Authorization"] = "Bearer " + token
        fresh = (await sources(client))[0]
        assert fresh["status"] == "measured" and fresh["sampled_at"] == clock[0]
        assert not fresh["needs_refresh"] and fresh["reason"] is None
    assert (tmp_path / "starts").read_text().splitlines() == [str(home)] * 4


@pytest.mark.parametrize("prior_timeout", [False, True])
@pytest.mark.parametrize("conflict", ["userId", "accountId"])
async def test_quota_identity_conflict_precedes_slow_retirement(
    quotas, tmp_path, clock, monkeypatch, quota_app, conflict, prior_timeout,
):
    from server import process_groups
    from server.usage import quotas as service

    client, _, token = quotas
    home = tmp_path / ".codex"
    reply = codex(home)
    await refresh(client)
    assert (await sources(client))[0]["windows"]
    clock[0] += 15
    _, other = await create_account(deps.get_user_manager().db, username="other-owner")
    monkeypatch.setattr(service, "PROBE_SECONDS", .5)
    if prior_timeout:
        await time_out_quota_read(client, home)
        assert (await sources(client))[0]["status"] == "stale"
        clock[0] += 15
    reply["account" if conflict == "userId" else "limits"][conflict] = "other"
    (home / "reply").write_text(json.dumps(reply))
    entered, release = asyncio.Event(), asyncio.Event()
    original = process_groups.wait_group_exit

    async def delay(pid, **kwargs):
        await original(pid, **kwargs)
        entered.set()
        await release.wait()

    monkeypatch.setattr(process_groups, "wait_group_exit", delay)
    post = asyncio.create_task(refresh(client))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        during = (await sources(client))[0]
        client.headers["Authorization"] = "Bearer " + other
        other_during = (await sources(client))[0]
        client.headers["Authorization"] = "Bearer " + token
        assert quota_app.state.quotas.drain_blockers()
        await asyncio.sleep(.55)
    finally:
        release.set()
        receipt = await post
    assert receipt.json()["operations"][0]["status"] == "failed"
    assert not quota_app.state.quotas.drain_blockers()
    client.headers["Authorization"] = "Bearer " + other
    other_after = (await sources(client))[0]
    client.headers["Authorization"] = "Bearer " + token
    for row in (other_during, other_after, during, (await sources(client))[0]):
        assert not row["windows"] and row["reason"] == "unverified"
    codex(home, account="new")
    assert (await sources(client))[0]["status"] == "missing"
    clock[0] += 15
    assert (await refresh(client)).json()["operations"][0]["status"] == "complete"
    assert (await sources(client))[0]["windows"]


@pytest.mark.parametrize("conflict", ["userId", "accountId", "routing", "plan", "nonfile", "api", "user_then_eof"])
async def test_conflicting_or_missing_identity_hides_previous_value(quotas, tmp_path, clock, conflict):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    reply = codex(home)
    await refresh(client)
    assert (await sources(client))[0]["windows"]
    clock[0] += 15
    if conflict == "nonfile":
        (home / "config.toml").write_text('cli_auth_credentials_store="auto"')
    elif conflict == "api":
        (home / "auth.json").write_text('{"auth_mode":"apikey","OPENAI_API_KEY":"secret"}')
    elif conflict == "plan":
        reply["account"]["account"]["planType"] = "enterprise"
    elif conflict == "routing":
        reply["account"]["workspaceRouting"] = {"chatgptAccountId": "elsewhere"}
    elif conflict == "accountId":
        reply["limits"]["accountId"] = "other"
    elif conflict == "user_then_eof":
        reply["account"]["userId"] = "different"
        (home / "notify-only").touch()
    else:
        reply["account"]["userId"] = None
    (home / "reply").write_text(json.dumps(reply))
    await refresh(client)
    row = (await sources(client))[0]
    assert not row["windows"] and row["reason"] == ("api_key" if conflict == "api" else "unverified")


async def test_publication_digest_survives_rename_and_rollback_only(quotas, clock, monkeypatch, tmp_path):
    client, owner, _ = quotas
    db = deps.get_user_manager().db
    home = await explicit(owner)
    await refresh(client)
    await db.update_credential("one", label="New label")
    codex(home, token="rotated")
    original = db.conn.execute

    def reject(sql, parameters=()):
        if sql.startswith("UPDATE backend_credentials SET"):
            raise sqlite3.IntegrityError("known rollback")
        return original(sql, parameters)

    # Use the actual committer, including file replacement, compensation
    # and re-encryption of the same permanent directory.
    async def publish():
        manager = codex_login.codex_login_manager
        login = await manager.start("New label", reauth_credential_id="one", user_id=owner)
        await asyncio.wait_for(asyncio.shield(login._task), 3)
        return login.state

    script = ("import os,pathlib,shutil; "
              "shutil.copyfile(pathlib.Path('..')/'one'/'auth.json', pathlib.Path(os.environ['CODEX_HOME'])/'auth.json')")
    monkeypatch.setattr(codex_login, "build_codex_login_argv", lambda: [sys.executable, "-c", script])
    with monkeypatch.context() as edge:
        edge.setattr(db.conn, "execute", reject)
        async with slow_lookup(monkeypatch, tmp_path, sources(client)) as old:
            assert await publish() == codex_login.CodexLoginState.error
        assert not any(row["windows"] for row in await old)
    row = (await sources(client))[-1]
    assert row["label"] == "New label" and row["windows"]
    async with slow_lookup(monkeypatch, tmp_path, refresh(client)) as late:
        assert await publish() == codex_login.CodexLoginState.success
    assert (await late).json()["operations"] == []
    assert not (await sources(client))[-1]["windows"]
    assert (await refresh(client)).json()["operations"][0]["status"] == "cooldown"
    clock[0] += 15
    await refresh(client)
    assert (await sources(client))[-1]["windows"]


@pytest.mark.parametrize("failed_proof", [False, True])
async def test_timeout_preserves_both_slots_and_deletion_until_exit(quotas, tmp_path, clock, monkeypatch, failed_proof):
    from server import process_groups
    from server.harness import Harness, get_harness, registry
    from server.harness.managed_process import ProbeExitError
    from server.usage import quotas as service

    client, owner, _ = quotas
    harness = Harness(get_harness("codex").profile)
    monkeypatch.setitem(registry._REGISTRY, "codex", harness)
    assert service.PROBE_SECONDS == 10
    monkeypatch.setattr(service, "PROBE_SECONDS", .5)
    monkeypatch.setattr(codex_login, "_REAP_TIMEOUT_SECONDS", .01)
    for key in ("a", "b"):
        home = await explicit(owner, key)
        (home / "hold").touch()
    release = asyncio.Event()
    original = process_groups.wait_group_exit
    exits = []

    async def delay(pid, **kwargs):
        await original(pid, **kwargs)
        exits.append(pid)
        await release.wait()
        if failed_proof:
            raise RuntimeError("unconfirmed")

    async def forbidden():
        pytest.fail("Deletion overlapped a quota probe")

    manager = codex_login.codex_login_manager
    with monkeypatch.context() as edge:
        edge.setattr(process_groups, "wait_group_exit", delay)
        try:
            result = (await refresh(client)).json()
            assert [op["status"] for op in result["operations"]] == ["failed", "failed"]
            await explicit(owner, "c")
            assert len(exits) == 2 and harness.drain_blockers() and manager.drain_blockers()
            clock[0] += 16
            assert [op["status"] for op in (await refresh(client)).json()["operations"]] == ["busy"] * 3
            with pytest.raises(ProbeExitError):
                await manager.delete_credential("a", owner, forbidden)
            assert len((tmp_path / "starts").read_text().splitlines()) == 2
        finally:
            release.set()
    if failed_proof:
        with pytest.raises(RuntimeError, match="unconfirmed"):
            await harness.shutdown()
        assert manager.drain_blockers()
        assert [op["status"] for op in (await refresh(client)).json()["operations"]] == ["exit_failed"] * 3
        assert all(row["exit_failed"] and not row["busy"] and not row["can_refresh"]
                   for row in (await sources(client))[2:])
    else:
        async with asyncio.timeout(2):
            while harness.drain_blockers() or manager.drain_blockers():
                await asyncio.sleep(.01)
        for path in (tmp_path / "credentials").glob("*/hold"):
            path.unlink()
        result = (await refresh(client)).json()["operations"]
        assert [op["status"] for op in result] == ["pending", "pending", "busy"]
        await wait_for_windows(client, 2)
        await wait_for_windows(client, 3)
        assert len((tmp_path / "starts").read_text().splitlines()) == 4


@pytest.mark.parametrize("failed", [False, True])
async def test_same_account_publication_waits_for_quota_writer(quotas, tmp_path, clock, monkeypatch, failed):
    from server.harness import HarnessOneshotError

    client, owner, _ = quotas
    manager = codex_login.codex_login_manager
    home = await explicit(owner)
    await refresh(client)
    assert (await sources(client))[-1]["windows"]
    clock[0] += 15
    (home / "hold").touch()
    if failed:
        (home / "fail").touch()
    operation = asyncio.create_task(refresh(client))
    await wait_starts(tmp_path, 2)
    script = ("import pathlib; p = pathlib.Path('auth.json'); "
              "p.write_text(pathlib.Path('../one/auth.json').read_text().replace('access\"', 'new-token\"'))")
    monkeypatch.setattr(codex_login, "build_codex_login_argv", lambda: [sys.executable, "-c", script])
    login = await manager.start("Work", reauth_credential_id="one", user_id=owner)
    try:
        async with asyncio.timeout(3):
            while login.phase == codex_login.CodexLoginPhase.authorizing:
                await asyncio.sleep(.01)
        assert login.phase == codex_login.CodexLoginPhase.publishing
        assert not (await sources(client))[-1]["windows"]
        with pytest.raises(HarnessOneshotError):
            manager.require_catalog_login("one")
        assert "new-token" not in (home / "auth.json").read_text()
    finally:
        (home / "hold").unlink()
        await asyncio.wait_for(asyncio.shield(login._task), 3)
    assert (await operation).json() == {"operations": []}
    assert login.state == codex_login.CodexLoginState.success
    assert "new-token" in (home / "auth.json").read_text()
    row = (await sources(client))[-1]
    assert not row["windows"] and row["reason"] is None

@pytest.mark.parametrize("alias", ["file", "directory", "hardlink"])
async def test_shared_login_never_follows_another_accounts_credential(quotas, tmp_path, alias):
    client, owner, _ = quotas
    private = await explicit(owner)
    _, other = await create_account(deps.get_user_manager().db, username="second")
    client.headers["Authorization"] = "Bearer " + other
    host = tmp_path / ".codex"
    if alias == "directory":
        host.symlink_to(private, target_is_directory=True)
    else:
        codex(host)
        (host / "auth.json").unlink()
        if alias == "file":
            (host / "auth.json").symlink_to(private / "auth.json")
        else:
            (host / "auth.json").hardlink_to(private / "auth.json")
    rows = await sources(client)
    assert len(rows) == 2 and not rows[0]["can_refresh"]
    assert (await refresh(client)).json() == {"operations": []}
    assert not (tmp_path / "starts").exists()
    assert not (await sources(client))[0]["windows"]


@pytest.mark.parametrize("phase", ["get", "spawn", "publish"])
async def test_database_lock_timeout_returns_private_unavailable(quotas, tmp_path, monkeypatch, phase):
    from server.db.base import DatabaseBusy

    client, _, _ = quotas
    codex(tmp_path / ".codex")
    db = deps.get_user_manager().db
    original = db.quota_credentials
    fail_at = {"get": 1, "spawn": 2, "publish": 3}[phase]
    attempts = 0

    async def locked(*args):
        nonlocal attempts
        attempts += 1
        if attempts == fail_at:
            raise DatabaseBusy("lock deadline")
        return await original(*args)

    with monkeypatch.context() as edge:
        edge.setattr(db, "quota_credentials", locked)
        response = await client.get(URL) if phase == "get" else await refresh(client)
    assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"detail": "Usage temporarily unavailable"}
    assert (tmp_path / "starts").exists() == (phase == "publish")
    row = (await sources(client))[0]
    assert not row["windows"] and row["reason"] is None


async def test_codex_individual_limits_use_their_own_resets_and_ignore_unlimited(quotas, tmp_path, clock):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    reply = codex(home)
    personal = {"limit": "100.00", "used": "75", "remainingPercent": 25, "resetsAt": clock[0]+5}
    reply["limits"]["rateLimitsByLimitId"] = {
        "cap": {"limitName": "Work", "individualLimit": personal},
        "other": {"primary": {"usedPercent": 40, "resetsAt": clock[0]+30},
                  "individualLimit": {**personal, "limit": "unlimited", "remainingPercent": 100}},
    }
    (home / "reply").write_text(json.dumps(reply))
    await refresh(client)
    windows = (await sources(client))[0]["windows"]
    assert [(w["remaining_pct"], w["reset_at"]) for w in windows] == [(25, clock[0]+5), (60, clock[0]+30)]
    assert windows[0]["window"] == "Individual limit"
    clock[0] += 5
    assert (await sources(client))[0]["windows"] == windows[1:]


@pytest.mark.parametrize("bad", [
    "command", "group", "bucket", "pool", "limit", "window", "plan", "mixed", "missing", "personal", "percent",
])
async def test_malformed_quota_reply_cannot_replace_verified_numbers(quotas, tmp_path, clock, bad):
    client, _, _ = quotas
    if bad in ("command", "group", "bucket"):
        index = 1
        home = tmp_path
        agy(home)
        response = json.loads((home / "reply").read_text())
        groups = response["command"]["data"]["groups"]
        groups[0]["buckets"][0]["remaining_fraction"] = .25
        if bad == "command":
            response["command"] = []
        elif bad == "group":
            groups.append({"name": [], "buckets": []})
        else:
            groups[0]["buckets"][0]["name"] = 1
    else:
        index = 0
        home = tmp_path / ".codex"
        response = codex(home)
        pools = response["limits"]["rateLimitsByLimitId"]
        pools["codex"]["primary"]["usedPercent"] = 80
        pools["extra"] = {
            "pool": {"rateLimitReachedType": []},
            "limit": {"individualLimit": {"limit": "unlimited", "remainingPercent": True}},
            "window": {"secondary": []},
            "plan": {"planType": {}},
            "mixed": {"planType": "other"},
            "missing": {},
            "personal": {"individualLimit": {"limit": "10", "remainingPercent": 50}},
            "percent": {"primary": {"usedPercent": False}},
        }[bad]
        if bad == "mixed":
            pools["codex"]["primary"] = []
        if bad == "missing":
            response["limits"] = {"accountId": "account-secret"}
    await refresh(client)
    previous = (await sources(client))[index]
    assert previous["windows"]
    clock[0] += 15
    (home / "reply").write_text(json.dumps(response))
    assert (await refresh(client)).json()["operations"][0]["status"] == "failed"
    row = (await sources(client))[index]
    if bad in ("command", "plan", "mixed"):
        assert row["reason"] == "unverified" and not row["windows"]
    else:
        assert row["status"] == "stale" and row["windows"] == previous["windows"]
        assert row["sampled_at"] == previous["sampled_at"]


async def test_codex_single_pool_and_nullable_windows(quotas, tmp_path):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    reply = codex(home)
    del reply["limits"]["rateLimitsByLimitId"]
    reply["limits"]["rateLimits"].update(secondary=None, individualLimit=None, spendControlReached=None)
    (home / "reply").write_text(json.dumps(reply))
    await refresh(client)
    assert [w["remaining_pct"] for w in (await sources(client))[0]["windows"]] == [10]


async def test_agy_bucket_id_is_scoped_to_its_native_group(quotas, tmp_path):
    client, _, _ = quotas
    agy(tmp_path)
    data = json.loads((tmp_path / "reply").read_text())
    groups = data["command"]["data"]["groups"]
    bucket = groups[0]["buckets"][0]
    groups[0]["buckets"].append(bucket)
    groups.append({"name": "Other group", "buckets": [{**bucket, "remaining_fraction": .25}]})
    (tmp_path / "reply").write_text(json.dumps(data))
    await refresh(client)
    windows = (await sources(client))[1]["windows"]
    assert [(w["pool"], w["remaining_pct"]) for w in windows] == [("Gemini · Pro", 100), ("Other group · Pro", 25)]


@pytest.mark.parametrize("first", ["catalog", "quota"])
async def test_codex_catalog_and_quota_share_home_exit_proof(quotas, tmp_path, monkeypatch, clock, first):
    from server import process_groups
    from server.harness import Harness, HarnessCredential, get_harness, registry
    from server.harness.managed_process import ProbeExitError

    client, owner, _ = quotas
    harness = Harness(get_harness("codex").profile)
    monkeypatch.setitem(registry._REGISTRY, "codex", harness)
    home = await explicit(owner)
    release = asyncio.Event()
    original = process_groups.wait_group_exit
    exits = []

    async def delay_one(pid, **kwargs):
        await original(pid, **kwargs)
        exits.append(pid)
        if len(exits) == 1:
            await release.wait()

    async def authorize():
        return None

    async def catalog(path):
        return await harness.discover_model_settings(
            HarnessCredential("codex", "oauth", home_dir=str(path)), authorize_spawn=authorize)

    monkeypatch.setattr(process_groups, "wait_group_exit", delay_one)
    try:
        if first == "catalog":
            with pytest.raises(ProbeExitError):
                await catalog(home)
            other = await explicit(owner, "second")
            assert [op["status"] for op in (await refresh(client)).json()["operations"]] == ["busy", "pending"]
            await wait_for_windows(client, 3)
            assert (tmp_path / "starts").read_text().splitlines() == [str(other)]
        else:
            await refresh(client)
            assert harness.drain_blockers()
            with pytest.raises(ProbeExitError):
                await catalog(home)
            other = await explicit(owner, "second")
            assert (await catalog(other)).default_model == "example"
            assert (tmp_path / "catalogs").read_text().splitlines() == [str(other)]
    finally:
        release.set()
        async with asyncio.timeout(3):
            while harness.drain_blockers():
                await asyncio.sleep(.01)
    if first == "catalog":
        # A blocked admission must not consume a new cooldown.
        assert (await refresh(client, "open")).json()["operations"][0]["status"] == "complete"
        assert (tmp_path / "starts").read_text().splitlines() == [str(other), str(home)]
    else:
        assert (await catalog(home)).default_model == "example"


async def wait_for_windows(client, index):
    async with asyncio.timeout(4):
        while not (await sources(client))[index]["windows"]:
            await asyncio.sleep(.01)


async def test_busy_target_returns_before_merged_probes_and_accepted_work_survives(quotas, tmp_path):
    client, owner, _ = quotas
    a, b = await explicit(owner, "a"), await explicit(owner, "b")
    for home in (a, b):
        (home / "hold").touch()
    first = asyncio.create_task(refresh(client))
    await wait_starts(tmp_path, 2)
    await explicit(owner, "c")
    try:
        response = await asyncio.wait_for(refresh(client), 1)
        assert [op["status"] for op in response.json()["operations"]] == ["pending", "pending", "busy"]
        assert not first.done() and (await sources(client))[-1]["busy"]
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        (a / "hold").unlink()
        await wait_for_windows(client, 2)
        assert not (await sources(client))[3]["windows"]
    finally:
        for home in (a, b):
            (home / "hold").unlink(missing_ok=True)
        await asyncio.gather(first, return_exceptions=True)
    await wait_for_windows(client, 3)
    assert len((tmp_path / "starts").read_text().splitlines()) == 2
    assert not (await sources(client))[-1]["windows"]


@pytest.mark.parametrize("entry", ["quota", "catalog"])
async def test_codex_home_alias_moves_during_authorization(quotas, tmp_path, monkeypatch, clock, entry):
    from server.harness import get_harness

    client, _, _ = quotas
    alias, first, second = (tmp_path / name for name in (".codex", "first", "second"))
    codex(first)
    codex(second)
    alias.symlink_to(first)

    async def switch():
        alias.unlink()
        alias.symlink_to(second)

    if entry == "catalog":
        catalog = await get_harness("codex").discover_model_settings(authorize_spawn=switch)
        assert catalog.default_model == "example"
        assert (tmp_path / "catalogs").read_text().splitlines() == [str(first)]
        return

    db = deps.get_user_manager().db
    original = db.quota_credentials
    calls = 0

    async def change_before_launch(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            await switch()
        return await original(*args)

    monkeypatch.setattr(db, "quota_credentials", change_before_launch)
    assert (await refresh(client)).json()["operations"] == []
    assert not (tmp_path / "starts").exists()
    assert not (await sources(client))[0]["windows"]
    clock[0] += 15
    assert (await refresh(client)).json()["operations"][0]["status"] == "complete"
    assert (tmp_path / "starts").read_text().splitlines() == [str(second)]
    alias.unlink()
    alias.symlink_to(first)
    assert not (await sources(client))[0]["windows"]


async def wait_drained(service):
    async with asyncio.timeout(4):
        while service.drain_blockers():
            await asyncio.sleep(.01)


async def test_sealing_refresh_leaves_the_admitted_probe_to_finish(quotas, quota_app, tmp_path):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    hold = home / "hold"
    hold.touch()
    first = asyncio.create_task(refresh(client))
    try:
        await wait_starts(tmp_path, 1)
        service = quota_app.state.quotas
        service.begin_shutdown()
        refused = await asyncio.wait_for(refresh(client), 1)
        assert [op["status"] for op in refused.json()["operations"]] == ["busy"]
        assert service.drain_blockers() and not first.done()
    finally:
        hold.unlink()
        result = await first
    assert [op["status"] for op in result.json()["operations"]] == ["complete"]
    assert not service.drain_blockers()
    assert len((tmp_path / "starts").read_text().splitlines()) == 1


@pytest.mark.parametrize("revoked", [False, True])
async def test_cooldown_precedes_slow_probe_and_pending_keeps_drain_guard(
    quotas, quota_app, tmp_path, clock, revoked,
):
    from types import SimpleNamespace
    from uuid import uuid4

    from server.main import quiesce_installation
    from server.service_health import ServiceHealth

    path = "/api/installation/quiesce"
    quota_app.add_api_route(path, quiesce_installation, methods=["POST"])
    quota_app.state.installation_owner = SimpleNamespace(profile=object(), offline_request=None)
    quota_app.state.service_health = ServiceHealth()
    quota_app.state.service_health.open_admission()
    client, owner, token = quotas
    codex(tmp_path / ".codex")
    await refresh(client)
    clock[0] += 14
    home = await explicit(owner)
    hold = home / "hold"
    hold.touch()
    service = quota_app.state.quotas
    try:
        result = await asyncio.wait_for(refresh(client), 1)
        assert result.json()["operations"] == [
            {"status": "pending", "retry_after": 15}, {"status": "cooldown", "retry_after": 1},
        ]
        await wait_starts(tmp_path, 2)
        drain = await client.post(path, json={"request_id": str(uuid4())})
        assert drain.status_code == 409 and "quotas: subscription probe" in drain.json()["blockers"]
        if revoked:
            await deps.get_user_manager().revoke_token(token)
            assert (await client.get(URL)).status_code == 401
    finally:
        hold.unlink()
        await wait_drained(service)
    if revoked:
        client.headers["Authorization"] = "Bearer " + await deps.get_user_manager().issue_token(owner)
    row = (await sources(client))[2]
    assert bool(row["windows"]) == (not revoked)
    assert row["reason"] is None
    assert len((tmp_path / "starts").read_text().splitlines()) == 2


async def test_pending_first_read_warning_is_private_and_ends_on_account_change(
    quotas, quota_app, tmp_path, monkeypatch,
):
    from server.db.base import DatabaseBusy

    client, owner, token = quotas
    db = deps.get_user_manager().db
    _, other = await create_account(db, username="other-owner")
    private = await explicit(owner)
    await refresh(client)
    home = tmp_path / ".codex"
    codex(home)
    request = asyncio.current_task()
    original = db.quota_credentials
    release = asyncio.Event()

    async def locked(*args):
        if asyncio.current_task() is not request:
            await release.wait()
            raise DatabaseBusy("lock deadline")
        return await original(*args)

    with monkeypatch.context() as edge:
        edge.setattr(db, "quota_credentials", locked)
        try:
            async with asyncio.timeout(2):
                result = await refresh(client)
            assert [op["status"] for op in result.json()["operations"]] == ["pending", "cooldown"]
        finally:
            release.set()
            await wait_drained(quota_app.state.quotas)
    row = (await sources(client))[0]
    assert row["reason"] == "failed" and not row["windows"] and row["sampled_at"] is None
    client.headers["Authorization"] = "Bearer " + other
    assert (await sources(client))[0]["status"] == "missing"
    client.headers["Authorization"] = "Bearer " + token
    codex(home, account="other")
    assert (await sources(client))[0]["status"] == "missing"
    codex(home)
    assert (await sources(client))[0]["status"] == "missing"
    assert (tmp_path / "starts").read_text().splitlines() == [str(private)]


@pytest.mark.parametrize("phase", ["spawn", "publish"])
@pytest.mark.parametrize("timeout", ["database", "probe"])
async def test_pending_authorization_timeout_only_warns_its_verified_caller(
    quotas, quota_app, tmp_path, clock, monkeypatch, phase, timeout,
):
    from server.db.base import DatabaseBusy
    from server.usage import quotas as service

    client, owner, token = quotas
    db = deps.get_user_manager().db
    _, other = await create_account(db, username="other-owner")
    home = tmp_path / ".codex"
    reply = codex(home)
    await refresh(client)
    previous = (await sources(client))[0]
    clock[0] += 14
    await explicit(owner)
    await refresh(client, "open")
    clock[0] += 1
    reply["limits"]["rateLimitsByLimitId"]["codex"]["primary"]["usedPercent"] = 88
    original = db.quota_credentials
    request = asyncio.current_task()
    release = asyncio.Event()
    checks = 0

    async def locked(*args):
        nonlocal checks
        if asyncio.current_task() is not request:
            checks += 1
            if checks == (1 if phase == "spawn" else 2):
                await release.wait()
                if timeout == "probe":
                    await asyncio.Event().wait()
                raise DatabaseBusy("lock deadline")
        return await original(*args)

    codex(home, account="obsolete")
    async with slow_lookup(monkeypatch, tmp_path, sources(client)) as old:
        codex(home)
        (home / "reply").write_text(json.dumps(reply))
        monkeypatch.setattr(db, "quota_credentials", locked)
        if timeout == "probe":
            monkeypatch.setattr(service, "PROBE_SECONDS", .6)
        try:
            async with asyncio.timeout(2):
                result = await refresh(client)
            assert [op["status"] for op in result.json()["operations"]] == ["pending", "cooldown"]
        finally:
            release.set()
            await wait_drained(quota_app.state.quotas)
    monkeypatch.setattr(db, "quota_credentials", original)
    assert not (await old)[0]["windows"]
    assert len((tmp_path / "starts").read_text().splitlines()) == (2 if phase == "spawn" else 3)
    row = (await sources(client))[0]
    assert row["reason"] == "failed" and row["status"] == "stale"
    assert row["sampled_at"] == previous["sampled_at"] and row["windows"] == previous["windows"]
    client.headers["Authorization"] = "Bearer " + other
    assert (await sources(client))[0]["reason"] is None
    client.headers["Authorization"] = "Bearer " + token
    assert (await sources(client))[0]["reason"] == "failed"
    clock[0] += 15
    await refresh(client, "open")
    fresh = (await sources(client))[0]
    assert fresh["reason"] is None and fresh["windows"][0]["remaining_pct"] == 12


@pytest.mark.parametrize("data", [
    None, {}, {"command": None}, {"command": {"name": "usage", "data": []}},
    {"command": {"name": "usage", "data": {"groups": [None]}}},
])
def test_malformed_agy_envelope_is_rejected(data):
    from server.harness.quota import agy_read

    with pytest.raises(ValueError):
        agy_read(data, 1)


@pytest.mark.parametrize("bad", [None, {}, {"reset_time": 1}, {"id": " "}, {"window": {}},
                                 {"remaining_fraction": True}, {"remaining_fraction": float("nan")}])
def test_malformed_agy_bucket_is_rejected(bad):
    from server.harness.quota import agy_read

    valid = {"name": "Pro", "id": "p", "window": "weekly", "remaining_fraction": 1}
    group = {"name": "Work", "buckets": [valid, {**valid, **bad} if bad else bad]}
    with pytest.raises(ValueError):
        agy_read({"command": {"name": "usage", "data": {"groups": [group]}}}, 1)


@pytest.mark.parametrize("bad", ["number", "blank", "profile", "unknown", "link"])
async def test_invalid_login_material_does_not_admit_a_probe(quotas, tmp_path, bad):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home, token={"number": 123, "blank": "  "}.get(bad, "valid"))
    config = home / "config.toml"
    if bad == "profile":
        config.write_text('profile = "work"\n[profiles.work]\n[profiles]\nother = 1\n')
    if bad == "unknown":
        config.write_text('profile = "missing"\n')
    if bad == "link":
        other = tmp_path / "other.toml"
        other.write_text("")
        config.symlink_to(other)
    source = (await sources(client))[0]
    assert not source["can_refresh"] and source["reason"] == "unverified"
    assert (await refresh(client)).json() == {"operations": []}
    assert not (tmp_path / "starts").exists()


@pytest.mark.parametrize("file", ["auth.json", "config.toml"])
def test_quota_rejects_fifo_substitution_at_open(tmp_path, monkeypatch, file):
    from server.harness import quota

    codex(tmp_path)
    (tmp_path / "config.toml").write_text("")
    path = tmp_path / file
    read = quota.file_login if file == "auth.json" else quota.file_storage
    original = os.open

    def swap(filename, flags, *args, **kwargs):
        if filename == path:
            assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW
            path.unlink()
            os.mkfifo(path)
        return original(filename, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(quota.Unverified):
        read(path, quota.revision(path))
    assert path.is_fifo()


@pytest.mark.parametrize("file", ["auth.json", "config.toml"])
def test_quota_rejects_path_replacement_during_read(tmp_path, monkeypatch, file):
    from server.harness import quota

    codex(tmp_path)
    (tmp_path / "config.toml").write_text('cli_auth_credentials_store = "file"')
    path = tmp_path / file
    read = quota.file_login if file == "auth.json" else quota.file_storage
    version = quota.revision(path)
    original = os.fstat
    replacement = tmp_path / "replacement"
    replacement.write_bytes(path.read_bytes())

    def replace(fd):
        info = original(fd)
        if info.st_ino == version[1] and replacement.exists():
            replacement.replace(path)
        return info

    monkeypatch.setattr(os, "fstat", replace)
    with pytest.raises(quota.Unverified):
        read(path, version)
    assert read(path, quota.revision(path))


def test_quota_file_storage_checks_types_and_revision(tmp_path):
    from server.harness import quota

    config = tmp_path / "config.toml"
    config.write_text('profiles = "not-a-table"\n')
    version = quota.revision(config)
    with pytest.raises(quota.Unverified):
        quota.file_storage(config, version)

    bad_profile = tmp_path / "bad_profile.toml"
    bad_profile.write_text('profile = ["list"]\n')
    with pytest.raises(quota.Unverified):
        quota.file_storage(bad_profile, quota.revision(bad_profile))

    changed = tmp_path / "changed.toml"
    changed.write_text('cli_auth_credentials_store = "file"\n')
    stale_version = quota.revision(changed)
    changed.write_text('cli_auth_credentials_store = "keyring"\n')
    with pytest.raises(quota.Unverified):
        quota.file_storage(changed, stale_version)
