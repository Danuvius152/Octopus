"""Quota access through real account grants and controlled native processes."""

import asyncio
import base64
import json
import sqlite3
import sys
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


async def test_complete_native_read_only_and_login_continuity(quotas, tmp_path, monkeypatch):
    client, _, _ = quotas
    home = tmp_path / ".codex"
    codex(home)
    material = agy(tmp_path)
    monkeypatch.setenv("AGY_SERVER", "shared-old-login")
    monkeypatch.setenv("GOOGLE_API_KEY", "other")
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


async def test_publication_digest_survives_rename_and_rollback_only(quotas, clock, monkeypatch):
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
        assert await publish() == codex_login.CodexLoginState.error
    row = (await sources(client))[-1]
    assert row["label"] == "New label" and row["windows"]
    assert await publish() == codex_login.CodexLoginState.success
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


@pytest.mark.parametrize("phase", ["spawn", "publish"])
async def test_pending_authorization_timeout_only_warns_its_verified_caller(
    quotas, quota_app, tmp_path, clock, monkeypatch, phase,
):
    from server.db.base import DatabaseBusy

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
    (home / "reply").write_text(json.dumps(reply))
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
