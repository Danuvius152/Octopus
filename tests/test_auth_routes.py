"""Signing in, joining by invite, and the admin surface (multi-tenancy.md §3).

The route layer, where `tests/test_users.py` covers the rules underneath. What
is worth pinning here is what only exists once there is an HTTP boundary: that
a bearer is required, that the throttle actually bites, that an admin route is
closed to a normal account, and that the one way to lock everybody out — an
admin disabling themselves — is refused.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request
from fastapi.security import HTTPBearer
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import Headers

from server import deps
from server.agent_manager import AgentManager
from server.applications import app_scope_token
from server.database import Database
from server.main import app
from server.mcp_identity import mint
from server.routers import agents as agents_router
from server.routers import auth as auth_router
from server.session_manager import session_manager
from server.users import UserError, UserManager, token_digest


@pytest.fixture
async def client(tmp_path, monkeypatch):
    from server import crypto
    from server.config import settings

    # A master key of this test's own, so a DEK minted here cannot be wrapped
    # with the developer's real one.
    monkeypatch.setattr(settings, "master_key", "test-master-key")
    crypto._MASTER_CACHE.clear()

    db = Database(":memory:")
    await db.initialize()
    session_manager.sessions.clear()
    session_manager._admission_closed = False
    await session_manager.initialize(db)
    # The routes these tests reach through, bound the way main.py binds them.
    agents_router.set_manager(AgentManager(db))
    users = UserManager(db)
    deps.set_user_manager(users)
    monkeypatch.setattr(auth_router, "_login_throttle", auth_router._LoginThrottle())

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, users, db
    await db.close()
    session_manager.sessions.clear()
    session_manager._admission_closed = False


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _credential(source: str, token: str) -> dict:
    # Explicit server-side cookie admission, independent of browser cookie Path.
    return {
        "query": {"params": {"token": token}},
        "cookie": {"headers": {"Cookie": f"octopus_app_token={token}"}},
    }[source]


_ADMIN_WRITES = {
    ("POST", "/installation/quiesce"): {"request_id": "a5421ec0-ac46-4e1a-b429-d47fa571af90"},
    ("POST", "/auth/users/{user_id}/workspace-edits"): {"flow_id": "edit"},
    ("POST", "/auth/users/{user_id}/workspace-edits/confirm"): {
        "flow_id": "edit", "service_generation": "first", "sequence": 1,
    },
    ("PUT", "/auth/users/{user_id}/extra-roots"): {
        "flow_id": "edit", "service_generation": "first", "sequence": 1, "extra_roots": [],
    },
    ("POST", "/auth/invites"): {},
    ("DELETE", "/auth/invites/{code}"): None,
    ("POST", "/auth/users/{user_id}/disabled"): {"disabled": True},
    ("PUT", "/connectors/{kind}/oauth-client"): {"client_id": "id", "client_secret": "secret"},
    ("DELETE", "/connectors/{kind}/oauth-client"): None,
    ("POST", "/connectors/custom"): {
        "kind": "linear", "display_name": "Linear", "authorize_url": "https://l/auth",
        "client_id": "id", "client_secret": "secret",
        "token_url": "https://l/token", "api_base": "https://api.linear.app", "scopes": ["read"],
    },
    ("DELETE", "/connectors/custom/{kind}"): None,
}
_ACCOUNT_WRITES = {
    ("POST", "/auth/logout"): None,
    ("POST", "/auth/password"): {"current_password": "password1", "new_password": "password2"},
    ("POST", "/schedules/{schedule_id}/active-fire/cancel"): {"fire_id": "fire", "request_id": "request"},
}


def test_sensitive_writes_do_not_advertise_query_tokens():
    paths = app.openapi()["paths"]
    for method, path in _ADMIN_WRITES | _ACCOUNT_WRITES:
        operation = paths["/api" + path][method.lower()]
        assert not any(p["name"] == "token" for p in operation.get("parameters", ())), path


async def test_sensitive_writes_require_current_header_and_original_role(client):
    c, users, db = client
    admin = await users.create_user(username="operator", password="password1", is_admin=True)
    member = await users.create_user(username="member", password="password1")
    token = await users.issue_token(admin["id"])
    other = await users.issue_token(member["id"])
    activity = (await db.get_token_user(token_digest(other)))["last_seen_at"]
    revoked = await users.issue_token(admin["id"])
    await users.revoke_token(revoked)
    invites = "/api/auth/invites"
    created = await c.post(invites, headers=_bearer(token), json={})
    assert (await db.get_token_user(token_digest(token)))["last_seen_at"] is not None
    assert created.status_code == 200
    code = created.json()["code"]
    legacy = {"Cookie": f"octopus_app_token={token}"}
    before = (await c.get(invites, headers=_bearer(token))).json()
    for (method, path), payload in (_ADMIN_WRITES | _ACCOUNT_WRITES).items():
        url = "/api" + path.format(user_id=member["id"], code=code, kind="linear", schedule_id="plan")
        for options in (
            {}, _credential("query", token), _credential("cookie", token),
            {"headers": legacy | _bearer("invalid"), "params": {"token": token}},
            {"headers": legacy | _bearer(revoked), "params": {"token": token}},
        ):
            response = await c.request(method, url, json=payload, **options)
            assert response.status_code == 401, (method, path, response.status_code)
        if (method, path) in _ADMIN_WRITES:
            response = await c.request(method, url, json=payload, headers=legacy | _bearer(other),
                                       params={"token": token})
            assert response.status_code == 403, (method, path, response.status_code)
            assert (await db.get_token_user(token_digest(other)))["last_seen_at"] == activity, path
    assert (await c.get(invites, headers=_bearer(token))).json() == before
    assert (await c.get("/api/auth/identity", headers=_bearer(other))).status_code == 200
    assert (await c.post("/api/auth/login", json={"username": "operator", "password": "password1"})).status_code == 200
    assert (await c.delete(f"{invites}/{code}", headers=_bearer(token))).status_code == 204
    assert (await c.get(invites, headers=_bearer(token))).json() != before


async def test_reads_keep_query_and_cookie_access_with_the_same_scope(client, tmp_path, monkeypatch):
    from server.config import settings
    from server.monitor import Event, MetricsStore

    c, users, db = client
    admin = await users.create_user(username="operator", password="password1", is_admin=True)
    member = await users.create_user(username="member", password="password1")
    token = await users.issue_token(admin["id"])
    other = await users.issue_token(member["id"])
    agent = await db.get_system_agent(member["id"])
    session = await session_manager.create_session(agent["id"])
    assert (await c.post("/api/auth/invites", headers=_bearer(token), json={})).status_code == 200
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "main.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    store = MetricsStore(settings.metrics_db_path, retention_days=30)
    await store.initialize()
    try:
        store.record(Event(kind="turn", ok=False, error_code="test"))
        await store.drain()
        presence = f"/api/sessions/{session.id}/presence"
        for path in ("/api/auth/invites", "/api/auth/users", "/api/monitor/overview", "/api/monitor/errors", presence):
            for credential in (token, other):
                expected = await c.get(path, headers=_bearer(credential))
                if path == presence:
                    assert expected.status_code == 200
                    assert expected.json()["archived"] is (False if credential == other else None)
                else:
                    assert expected.status_code == (200 if credential == token else 403), path
                for source in ("query", "cookie"):
                    result = await c.get(path, **_credential(source, credential))
                    assert result.status_code == expected.status_code, (path, source)
                    assert result.json() == expected.json(), (path, source)
    finally:
        await store.stop()


async def test_concurrent_password_changes_accept_only_one_old_password_proof(client):
    c, users, _db = client
    user = await users.create_user(username="archer", password="password1")
    tokens = [await users.issue_token(user["id"]) for _ in range(2)]
    passwords = ["first-new-password", "second-new-password"]
    responses = await asyncio.gather(*(
        c.post("/api/auth/password", headers=_bearer(token), json={
            "current_password": "password1", "new_password": password,
        }) for token, password in zip(tokens, passwords, strict=True)
    ))
    assert sorted(response.status_code for response in responses) == [204, 409]
    winner = next(index for index, response in enumerate(responses) if response.status_code == 204)
    logged_in = await c.post("/api/auth/login", json={"username": "archer", "password": passwords[winner]})
    assert logged_in.status_code == 200
    assert (await c.post("/api/auth/login", json={
        "username": "archer", "password": passwords[1 - winner],
    })).status_code == 401
    assert (await c.get("/api/auth/identity", headers=_bearer(tokens[winner]))).status_code == 200
    assert (await c.get("/api/auth/identity", headers=_bearer(tokens[1 - winner]))).status_code == 401


async def test_admin_disable_restore_does_not_restore_old_bearers(client):
    c, users, _db = client
    admin = await users.create_user(username="operator", password="password1", is_admin=True)
    account = await users.create_user(username="archer", password="password1")
    headers = _bearer(await users.issue_token(admin["id"]))
    tokens = [await users.issue_token(account["id"], kind=kind) for kind in ("session", "pat")]
    for disabled in (True, False):
        response = await c.post(f"/api/auth/users/{account['id']}/disabled", headers=headers, json={"disabled": disabled})
        assert response.status_code == 200
        for token in tokens:
            assert (await c.get("/api/auth/identity", headers=_bearer(token))).status_code == 401
    assert (await c.post("/api/auth/login", json={"username": "archer", "password": "password1"})).status_code == 200


@pytest.mark.parametrize("change", ["revoke", "disable", "disable_restore"])
async def test_password_commit_uses_entry_identity_and_current_account_state(client, monkeypatch, change):
    c, users, db = client
    user = await users.create_user(username="archer", password="password1")
    bearer = await users.issue_token(user["id"])
    entered, release = asyncio.Event(), asyncio.Event()
    execute, commit = db.conn.execute, db.conn.commit
    proof_read = False

    async def observed_execute(sql, parameters=()):
        nonlocal proof_read
        cursor = await execute(sql, parameters)
        if "FROM users WHERE username = ?" in sql:
            proof_read = True
        return cursor

    async def gated_commit():
        nonlocal proof_read
        if proof_read:
            proof_read = False
            entered.set()
            await release.wait()
        await commit()

    with monkeypatch.context() as patch:
        patch.setattr(db.conn, "execute", observed_execute)
        patch.setattr(db.conn, "commit", gated_commit)
        changing = asyncio.create_task(c.post("/api/auth/password", headers=_bearer(bearer), json={
            "current_password": "password1", "new_password": "changed-password",
        }))
        mutations = []
        try:
            await asyncio.wait_for(entered.wait(), 2)
            mutations.append(asyncio.create_task(
                users.revoke_token(bearer) if change == "revoke" else users.set_disabled(user["id"], True)
            ))
            if change == "disable_restore":
                mutations.append(asyncio.create_task(users.set_disabled(user["id"], False)))
            await asyncio.sleep(0)  # Queue the real writers before the proof reader returns.
            release.set()
            await asyncio.gather(*mutations)
            response = await changing
        finally:
            release.set()
            await asyncio.gather(changing, *mutations, return_exceptions=True)
    assert response.status_code == (409 if change == "disable" else 204)
    assert await users.resolve_token(bearer) is None
    if change == "disable":
        await users.set_disabled(user["id"], False)
    logged_in = await c.post("/api/auth/login", json={
        "username": "archer", "password": "password1" if change == "disable" else "changed-password",
    })
    assert logged_in.status_code == 200


# ---------------------------------------------------------------------------
# Signing in
# ---------------------------------------------------------------------------


async def test_workspace_seal_rejects_a_late_put_and_adopts_the_next_list(client, tmp_path):
    c, users, db = client
    admin = await users.create_user(username="operator", password="password1", is_admin=True)
    headers = _bearer(await users.issue_token(admin["id"]))
    roots = [str(tmp_path / name) for name in ("a", "b")]
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    await db.update_user_field(admin["id"], extra_roots=json.dumps(roots))
    base = f"/api/auth/users/{admin['id']}"
    opened = await c.post(f"{base}/workspace-edits", headers=headers, json={"flow_id": "late-put"})
    assert opened.status_code == 200
    flow = {key: opened.json()[key] for key in ("flow_id", "service_generation")}
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_body():
        entered.set()
        await release.wait()
        yield json.dumps({**flow, "sequence": 1, "extra_roots": roots[1:]}).encode()

    writing = asyncio.create_task(c.put(f"{base}/extra-roots", headers={**headers, "Content-Type": "application/json"}, content=held_body()))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (await c.get("/api/auth/workspace", headers=headers)).json()["extra_roots"] == roots
        seal = await c.post(f"{base}/workspace-edits/confirm", headers=headers, json={**flow, "sequence": 1})
        assert seal.status_code == 200
        assert seal.json()["sealed_through"] == 1
        assert seal.json()["workspace"]["extra_roots"] == roots
        assert (await c.put(f"{base}/extra-roots", headers=headers,
                            json={**flow, "sequence": 2, "extra_roots": roots[:1]})).status_code == 200
        release.set()
        late = await writing
    finally:
        release.set()
        await asyncio.gather(writing, return_exceptions=True)
    assert late.status_code == 409
    assert (await c.get("/api/auth/workspace", headers=headers)).json()["extra_roots"] == roots[:1]
    repeated = await c.post(f"{base}/workspace-edits/confirm", headers=headers, json={**flow, "sequence": 1})
    assert repeated.json()["sealed_through"] >= 2
    assert repeated.json()["workspace"]["extra_roots"] == roots[:1]


async def test_workspace_confirmation_waits_for_the_original_cancelled_commit(client, tmp_path, monkeypatch):
    c, users, db = client
    admin = await users.create_user(username="operator", password="password1", is_admin=True)
    headers = _bearer(await users.issue_token(admin["id"]))
    roots = [str(tmp_path / name) for name in ("a", "b")]
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    await db.update_user_field(admin["id"], extra_roots=json.dumps(roots))
    base = f"/api/auth/users/{admin['id']}"
    opened = (await c.post(f"{base}/workspace-edits", headers=headers, json={"flow_id": "cancelled-commit"})).json()
    flow = {key: opened[key] for key in ("flow_id", "service_generation")}
    entered, release = asyncio.Event(), asyncio.Event()
    execute, commit = db.conn.execute, db.conn.commit
    updating = False

    async def observed_execute(sql, parameters=()):
        nonlocal updating
        cursor = await execute(sql, parameters)
        if sql.startswith("UPDATE users SET extra_roots="):
            updating = True
        return cursor

    async def gated_commit():
        nonlocal updating
        if updating:
            updating = False
            entered.set()
            await release.wait()
        await commit()

    with monkeypatch.context() as patch:
        patch.setattr(db.conn, "execute", observed_execute)
        patch.setattr(db.conn, "commit", gated_commit)
        writing = asyncio.create_task(c.put(f"{base}/extra-roots", headers=headers,
                                            json={**flow, "sequence": 1, "extra_roots": roots[1:]}))
        confirmation = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            writing.cancel()
            await asyncio.sleep(0)
            writing.cancel()
            confirmation = asyncio.create_task(c.post(f"{base}/workspace-edits/confirm", headers=headers,
                                                       json={**flow, "sequence": 1}))
            await asyncio.sleep(0)
            assert not writing.done(), "cancellation discarded the original commit acknowledgment"
            assert not confirmation.done(), "confirmation overtook the still-running original commit"
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await writing
            result = await confirmation
        finally:
            release.set()
            await asyncio.gather(writing, *([confirmation] if confirmation else []), return_exceptions=True)
    assert result.status_code == 200
    assert result.json()["workspace"]["extra_roots"] == roots[1:]
    assert result.json()["sealed_through"] == 1
    next_write = await c.put(f"{base}/extra-roots", headers=headers, json={**flow, "sequence": 2, "extra_roots": []})
    assert next_write.json()["extra_roots"] == []
    assert (await c.put(f"{base}/extra-roots", headers=headers,
                        json={**flow, "sequence": 1, "extra_roots": roots[1:]})).status_code == 409


@pytest.mark.parametrize("change", ["revoke", "disable", "demote"])
async def test_workspace_permission_is_rechecked_in_the_authorization_write_transaction(client, monkeypatch, change):
    c, users, db = client
    admin = await users.create_user(username="operator", password="password1", is_admin=True)
    bearer = await users.issue_token(admin["id"])
    headers = _bearer(bearer)
    base = f"/api/auth/users/{admin['id']}"
    opened = (await c.post(f"{base}/workspace-edits", headers=headers, json={"flow_id": "permission-change"})).json()
    flow = {key: opened[key] for key in ("flow_id", "service_generation")}
    entered, release = asyncio.Event(), asyncio.Event()
    execute, commit = db.conn.execute, db.conn.commit
    proof_read = False

    async def observed_execute(sql, parameters=()):
        nonlocal proof_read
        cursor = await execute(sql, parameters)
        if "FROM auth_tokens AS t JOIN users AS u" in sql and not entered.is_set():
            proof_read = True
        return cursor

    async def gated_commit():
        nonlocal proof_read
        if proof_read:
            proof_read = False
            entered.set()
            await release.wait()
        await commit()

    with monkeypatch.context() as patch:
        patch.setattr(db.conn, "execute", observed_execute)
        patch.setattr(db.conn, "commit", gated_commit)
        writing = asyncio.create_task(c.put(f"{base}/extra-roots", headers=headers,
                                            json={**flow, "sequence": 1, "extra_roots": []}))
        mutation = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            mutation = asyncio.create_task(users.revoke_token(bearer) if change == "revoke" else
                                           users.set_disabled(admin["id"], True) if change == "disable" else
                                           db.update_user_field(admin["id"], is_admin=0))
            await asyncio.sleep(0)
            release.set()
            await mutation
            result = await writing
        finally:
            release.set()
            await asyncio.gather(writing, *([mutation] if mutation else []), return_exceptions=True)
    assert result.status_code == (403 if change == "demote" else 401)


@pytest.mark.parametrize("previous_writers_retired", [False, True])
async def test_workspace_generation_change_needs_actual_writer_retirement_proof(client, previous_writers_retired):
    c, users, db = client
    admin = await users.create_user(username="operator", password="password1", is_admin=True)
    headers = _bearer(await users.issue_token(admin["id"]))
    base = f"/api/auth/users/{admin['id']}"
    opened = (await c.post(f"{base}/workspace-edits", headers=headers, json={"flow_id": "old-generation"})).json()
    flow = {key: opened[key] for key in ("flow_id", "service_generation")}
    # This flag is supplied only by InstallationOwner's managed retirement
    # proof at real startup. A new random generation alone is insufficient.
    deps.set_user_manager(UserManager(db, previous_writers_retired=previous_writers_retired))
    assert (await c.put(f"{base}/extra-roots", headers=headers,
                        json={**flow, "sequence": 1, "extra_roots": []})).status_code == 409
    confirmation = await c.post(f"{base}/workspace-edits/confirm", headers=headers, json={**flow, "sequence": 1})
    if not previous_writers_retired:
        assert confirmation.status_code == 409
        return
    receipt = confirmation.json()
    assert receipt["previous_generation_retired"] is True
    assert receipt["service_generation"] != flow["service_generation"]
    assert receipt["sealed_through"] == 1
    assert receipt["workspace"]["extra_roots"] == []
    new_flow = {key: receipt[key] for key in ("flow_id", "service_generation")}
    assert (await c.put(f"{base}/extra-roots", headers=headers,
                        json={**new_flow, "sequence": 2, "extra_roots": []})).status_code == 200


async def test_workspace_flow_is_bound_to_operator_and_target_and_legacy_put_cannot_bypass_it(client):
    c, users, _db = client
    first = await users.create_user(username="first", password="password1", is_admin=True)
    second = await users.create_user(username="second", password="password1", is_admin=True)
    headers = _bearer(await users.issue_token(first["id"]))
    other_headers = _bearer(await users.issue_token(second["id"]))
    base = f"/api/auth/users/{first['id']}"
    opened = (await c.post(f"{base}/workspace-edits", headers=headers, json={"flow_id": "bound-flow"})).json()
    flow = {key: opened[key] for key in ("flow_id", "service_generation")}
    for actor, target in ((other_headers, first["id"]), (headers, second["id"])):
        for suffix, body, method in (("workspace-edits/confirm", {**flow, "sequence": 1}, c.post),
                                     ("extra-roots", {**flow, "sequence": 1, "extra_roots": []}, c.put)):
            response = await method(f"/api/auth/users/{target}/{suffix}", headers=actor, json=body)
            assert response.status_code == 403
    assert (await c.put(f"{base}/extra-roots", headers=headers, json={"extra_roots": []})).status_code == 422
    assert (await c.post("/api/auth/users/missing/workspace-edits", headers=headers, json={"flow_id": "missing-target"})).status_code == 404


@pytest.mark.asyncio
async def test_login_returns_a_bearer_that_works(client):
    c, users, _db = client
    await users.create_user(username="archer", password="password1")

    res = await c.post(
        "/api/auth/login", json={"username": "archer", "password": "password1"}
    )
    assert res.status_code == 200
    body = res.json()
    assert body["username"] == "archer" and body["token"]

    who = await c.get("/api/auth/identity", headers=_bearer(body["token"]))
    assert who.status_code == 200
    assert who.json()["label"] == "archer"


@pytest.mark.asyncio
async def test_identity_needs_a_bearer_and_the_password_is_not_one(client):
    c, users, _db = client
    await users.create_user(username="archer", password="password1")

    assert (await c.get("/api/auth/identity")).status_code == 401
    assert (
        await c.get("/api/auth/identity", headers=_bearer("password1"))
    ).status_code == 401


@pytest.mark.asyncio
async def test_a_wrong_password_is_401_and_eventually_429(client):
    """The throttle is the reply to swapping a 256-bit token for something a
    person chose. Without it the login route is an offline attack with a
    network hop in front of it."""
    c, users, _db = client
    await users.create_user(username="archer", password="password1")

    for _ in range(8):
        res = await c.post(
            "/api/auth/login", json={"username": "archer", "password": "wrong"}
        )
        assert res.status_code == 401

    blocked = await c.post(
        "/api/auth/login", json={"username": "archer", "password": "wrong"}
    )
    assert blocked.status_code == 429
    # Even the right password waits: otherwise the throttle is a hint that the
    # guess was close.
    right = await c.post(
        "/api/auth/login", json={"username": "archer", "password": "password1"}
    )
    assert right.status_code == 429


def test_server_preserves_transport_peer_for_login(monkeypatch):
    from server import main

    observed = {}
    monkeypatch.setattr(main.uvicorn, "run", lambda app, **options: observed.update(options))
    main.run()
    assert observed.get("proxy_headers") is False


async def test_login_only_uses_forwarded_sources_through_configured_proxies(client, monkeypatch):
    from server.config import Settings, settings

    c, users, _ = client

    async def reject(username, password):
        raise UserError("Wrong username or password", status_code=401)

    monkeypatch.setattr(users, "authenticate", reject)
    monkeypatch.delenv("OCTOPUS_TRUSTED_PROXIES", raising=False)
    assert not Settings(_env_file=None).trusted_proxies
    monkeypatch.setenv("OCTOPUS_TRUSTED_PROXIES", '["127.0.0.1", "10.0.0.0/24"]')

    async def login(*hops, connection=c):
        result = await connection.post("/api/auth/login", headers=[("X-Forwarded-For", hop) for hop in hops],
                                       json={"username": "archer", "password": "wrong"})
        return result.status_code

    for _ in range(8):
        assert await login() == 401
    assert await login("192.0.2.1") == 429
    monkeypatch.setattr(settings, "trusted_proxies", Settings(_env_file=None).trusted_proxies)
    assert await login("192.0.2.1, broken") == 429
    assert await login("192.0.2.1, fe80::1%zone") == 429
    assert await login("10.0.0.1") == 429
    for i in range(8):
        assert await login(f"192.0.2.{i}, 2001:db8::1", "10.0.0.2") == 401
    assert await login("2001:0db8::1") == 429
    assert await login("192.0.2.1") == 401
    # An untrusted peer cannot select the exhausted account/source pair.
    transport = ASGITransport(app=app, client=("192.0.2.2", 123))
    async with AsyncClient(transport=transport, base_url="http://test") as direct:
        assert await login("2001:db8::1", connection=direct) == 401


async def test_source_budget_counts_distinct_accounts_and_reservations(client, monkeypatch):
    c, users, _ = client
    now = 1000.0
    monkeypatch.setattr(auth_router, "time", SimpleNamespace(monotonic=lambda: now))
    entered, release = asyncio.Event(), asyncio.Event()
    owner = await users.create_user(username="shared", password="password1")

    async def authenticate(username, password):
        if password == "correct":
            return owner
        if password == "waiting":
            entered.set()
            await release.wait()
        raise UserError("Wrong username or password", status_code=401)

    async def login(username, password="wrong"):
        return await c.post("/api/auth/login", json={"username": username, "password": password})

    monkeypatch.setattr(users, "authenticate", authenticate)
    for i in range(63):
        assert (await login(f"user{i}")).status_code == 401
    assert (await login("shared", "correct")).status_code == 200
    pending = asyncio.create_task(login("pending", "waiting"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (await login("other")).status_code == 429
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    assert (await login("other")).status_code == 401
    assert (await login("shared", "correct")).status_code == 429
    now += 300
    assert (await login("shared", "correct")).status_code == 200


async def test_source_capacity_preserves_failures_and_reservations_until_expiry(client, monkeypatch):
    _, users, _ = client
    monkeypatch.setattr(auth_router, "_MAX_SOURCES", 2)
    now = 1000.0
    monkeypatch.setattr(auth_router, "time", SimpleNamespace(monotonic=lambda: now))
    entered = asyncio.Queue()
    release = asyncio.Event()

    async def authenticate(username, password):
        if password == "waiting":
            entered.put_nowait(username)
            await release.wait()
        raise UserError("Wrong username or password", status_code=401)

    async def login(address, password="wrong"):
        transport = ASGITransport(app=app, client=(address, 123))
        async with AsyncClient(transport=transport, base_url="http://test") as connection:
            result = await connection.post("/api/auth/login", json={"username": "archer", "password": password})
            return result.status_code

    monkeypatch.setattr(users, "authenticate", authenticate)
    first, second, third = "192.0.2.1", "192.0.2.2", "192.0.2.3"
    for _ in range(7):
        assert await login(first) == 401
    pending = [asyncio.create_task(login(address, "waiting")) for address in (first, second)]
    try:
        for _ in pending:
            await asyncio.wait_for(entered.get(), 2)
        assert await login(third) == 429
        pending[1].cancel()
        await asyncio.gather(pending[1], return_exceptions=True)
        now += 10
        for _ in range(8):
            assert await login(second) == 401
        assert await login(third) == 429
        assert await login(second) == 429
        assert await login(first) == 429
        now += 299
        assert await login(third) == 429
        now += 1
        assert await login(third) == 401
        assert set(auth_router._login_throttle._attempts) == {first, third}
    finally:
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)


async def test_password_check_holds_login_capacity_across_expiry(client, monkeypatch):
    c, users, _ = client
    user = await users.create_user(username="archer", password="password1")
    token = await users.issue_token(user["id"])
    monkeypatch.setattr(auth_router, "_MAX_SOURCES", 1)
    monkeypatch.setattr(auth_router, "_MAX_FAILURES", 2)
    monkeypatch.setattr(auth_router, "_MAX_SOURCE_FAILURES", 3)
    now = 1000.0
    monkeypatch.setattr(auth_router, "time", SimpleNamespace(monotonic=lambda: now))
    entered = asyncio.Event()
    authenticate = users.authenticate

    async def check(username, password):
        if password == "hold":
            entered.set()
            await asyncio.Event().wait()
        return await authenticate(username, password)

    async def login(password, *, connection=c, username="archer"):
        response = await connection.post("/api/auth/login", json={"username": username, "password": password})
        return response.status_code

    monkeypatch.setattr(users, "authenticate", check)
    assert await login("wrong") == 401
    pending = asyncio.create_task(c.post(
        "/api/auth/password", headers=_bearer(token),
        json={"current_password": "hold", "new_password": "password2"},
    ))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert await login("password1") == 429
        now += 300
        transport = ASGITransport(app=app, client=("192.0.2.7", 123))
        async with AsyncClient(transport=transport, base_url="http://test") as other:
            assert await login("password1", connection=other) == 429
        assert await login("wrong") == 401
        assert await login("password1") == 429
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    assert await login("password1") == 200
    assert await login("wrong") == 401
    assert await login("wrong") == 401
    # Successful login cleared the account failures but did not reset the source.
    assert await login("wrong", username="another") == 429


async def test_login_budget_counts_in_flight_attempts_per_username_and_address(client, monkeypatch):
    c, users, _db = client
    entered: asyncio.Queue[None] = asyncio.Queue()
    release = asyncio.Event()

    async def reject_login(username, password):
        if password == "wait-for-verification":
            entered.put_nowait(None)
            await release.wait()
        raise UserError("Wrong username or password", status_code=401)

    monkeypatch.setattr(users, "authenticate", reject_login)
    pending = [asyncio.create_task(c.post("/api/auth/login", json={
        "username": "archer", "password": "wait-for-verification",
    })) for _ in range(8)]
    try:
        async with asyncio.timeout(2):
            for _ in pending:
                await entered.get()
            probe = {"username": " ARCHER ", "password": "wrong"}
            blocked = await c.post("/api/auth/login", json=probe)
            assert blocked.status_code == 429
            assert blocked.json() == {"detail": "Too many attempts — wait a few minutes and try again"}
            other_name = await c.post("/api/auth/login", json={**probe, "username": "other"})
            assert other_name.status_code == 401
            transport = ASGITransport(app=app, client=("127.0.0.2", 123))
            async with AsyncClient(transport=transport, base_url="http://test") as other_client:
                other_address = await other_client.post("/api/auth/login", json=probe)
            assert other_address.status_code == 401
            release.set()
            assert [response.status_code for response in await asyncio.gather(*pending)] == [401] * 8
            assert (await c.post("/api/auth/login", json=probe)).status_code == 429
    finally:
        release.set()
        await asyncio.gather(*pending, return_exceptions=True)


async def test_login_budget_success_and_cancellation_preserve_other_reservations(client, monkeypatch):
    c, users, _db = client
    await users.create_user(username="archer", password="password1")
    authenticate = users.authenticate
    entered: asyncio.Queue[None] = asyncio.Queue()
    finish_success, finish_failures = asyncio.Event(), asyncio.Event()

    async def validate(username, password):
        if password == "password1":
            entered.put_nowait(None)
            await finish_success.wait()
            return await authenticate(username, password)
        if password == "wait-for-verification":
            entered.put_nowait(None)
            await finish_failures.wait()
        raise UserError("Wrong username or password", status_code=401)

    async def sign_in(password):
        return await c.post("/api/auth/login", json={"username": "archer", "password": password})

    monkeypatch.setattr(users, "authenticate", validate)
    assert (await sign_in("wrong")).status_code == 401
    success = asyncio.create_task(sign_in("password1"))
    failures = [asyncio.create_task(sign_in("wait-for-verification")) for _ in range(6)]
    try:
        async with asyncio.timeout(2):
            for _ in range(7):
                await entered.get()
            assert (await sign_in("wrong")).status_code == 429

            finish_success.set()
            assert (await success).status_code == 200
            # Six verifications remain in flight and the previous failure was cleared.
            for _ in range(2):
                assert (await sign_in("wrong")).status_code == 401
            assert (await sign_in("wrong")).status_code == 429

            failures[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await failures[0]
            assert (await sign_in("wrong")).status_code == 401
            assert (await sign_in("wrong")).status_code == 429

            finish_failures.set()
            assert [response.status_code for response in await asyncio.gather(*failures[1:])] == [401] * 5
            assert (await sign_in("wrong")).status_code == 429
    finally:
        finish_success.set()
        finish_failures.set()
        await asyncio.gather(success, *failures, return_exceptions=True)


async def test_login_budget_expires_on_schedule_and_reclaims_idle_keys(client, monkeypatch):
    c, users, _db = client
    now = 1_000.0
    monkeypatch.setattr(auth_router, "time", SimpleNamespace(monotonic=lambda: now))
    entered, release = asyncio.Event(), asyncio.Event()

    async def reject_login(username, password):
        if password == "wait-for-verification":
            entered.set()
            await release.wait()
        raise UserError("Wrong username or password", status_code=401)

    async def sign_in(username, password="wrong"):
        return await c.post("/api/auth/login", json={"username": username, "password": password})

    monkeypatch.setattr(users, "authenticate", reject_login)
    for _ in range(8):
        assert (await sign_in("idle")).status_code == 401
    assert (await sign_in("mixed")).status_code == 401

    pending = asyncio.create_task(sign_in("archer", "wait-for-verification"))
    try:
        async with asyncio.timeout(2):
            await entered.wait()
            for _ in range(7):
                assert (await sign_in("archer")).status_code == 401
            now = 1_299.999
            assert (await sign_in("idle")).status_code == 429
            assert (await sign_in("archer")).status_code == 429
            assert (await sign_in("mixed")).status_code == 401

            now = 1_300.0
            assert (await sign_in("other")).status_code == 401
            # Reclamation concerns the cache's lifetime, which HTTP status alone cannot show.
            assert all(name != "idle" for _, name in auth_router._login_throttle._attempts["127.0.0.1"].failures)
            for _ in range(7):
                assert (await sign_in("archer")).status_code == 401
            assert (await sign_in("archer")).status_code == 429

            release.set()
            assert (await pending).status_code == 401
            assert (await sign_in("archer")).status_code == 429

            for _ in range(7):
                assert (await sign_in("mixed")).status_code == 401
            assert (await sign_in("mixed")).status_code == 429
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_successful_login_clears_the_count(client):
    c, users, _db = client
    await users.create_user(username="archer", password="password1")
    for _ in range(3):
        await c.post(
            "/api/auth/login", json={"username": "archer", "password": "wrong"}
        )
    ok = await c.post(
        "/api/auth/login", json={"username": "archer", "password": "password1"}
    )
    assert ok.status_code == 200
    for _ in range(5):
        assert (
            await c.post(
                "/api/auth/login", json={"username": "archer", "password": "wrong"}
            )
        ).status_code == 401


@pytest.mark.parametrize("change", ["password", "disable", "delete"])
async def test_login_rechecks_password_proof_when_committing_token(client, monkeypatch, change):
    c, users, db = client
    user = await users.create_user(username="archer", password="password1")
    await c.post("/api/auth/login", json={"username": "archer", "password": "wrong"})
    verified, release = asyncio.Event(), asyncio.Event()
    authenticate = users.authenticate

    async def paused(username, password):
        observed = await authenticate(username, password)
        verified.set()
        await release.wait()
        return observed

    monkeypatch.setattr(users, "authenticate", paused)
    pending = asyncio.create_task(c.post(
        "/api/auth/login", json={"username": "archer", "password": "password1"}
    ))
    try:
        await asyncio.wait_for(verified.wait(), 2)
        if change == "password":
            await users.set_password(user["id"], "changed-password")
        elif change == "disable":
            await users.set_disabled(user["id"], True)
        else:
            async with db.transaction(write=True) as tx:
                await tx.execute("DELETE FROM users WHERE id = ?", (user["id"],))
        release.set()
        response = await asyncio.wait_for(pending, 2)
        assert response.status_code == 401
        assert "token" not in response.json()
        assert await db.list_tokens(user["id"]) == []
        if change == "disable":
            await users.set_disabled(user["id"], False)
            assert await db.list_tokens(user["id"]) == []
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)

    async def reject_login(username, password):
        raise UserError("Wrong username or password", status_code=401)

    monkeypatch.setattr(users, "authenticate", reject_login)
    bad_credentials = {"username": "archer", "password": "wrong"}
    # The initial bad password and the rejected proof both spent a failure.
    for _ in range(6):
        assert (await c.post("/api/auth/login", json=bad_credentials)).status_code == 401
    assert (await c.post("/api/auth/login", json=bad_credentials)).status_code == 429


@pytest.mark.asyncio
async def test_logout_revokes_only_this_device(client):
    c, users, _db = client
    user = await users.create_user(username="archer", password="password1")
    credentials = {"username": "archer", "password": "password1"}
    here_login = await c.post("/api/auth/login", json=credentials)
    elsewhere_login = await c.post("/api/auth/login", json=credentials)
    assert here_login.status_code == elsewhere_login.status_code == 200
    here = here_login.json()["token"]
    elsewhere = elsewhere_login.json()["token"]
    assert here != elsewhere

    assert (await c.post("/api/auth/logout", headers=_bearer(here))).status_code == 204
    assert (await c.get("/api/auth/identity", headers=_bearer(here))).status_code == 401
    identity = await c.get("/api/auth/identity", headers=_bearer(elsewhere))
    assert identity.status_code == 200
    assert identity.json()["user_id"] == user["id"]


async def test_logout_waits_for_revocation_commit_before_acknowledging(client, monkeypatch):
    c, users, db = client
    user = await users.create_user(username="archer", password="password1")
    token = await users.issue_token(user["id"])
    entered, release = asyncio.Event(), asyncio.Event()
    execute, commit = db.conn.execute, db.conn.commit
    revoking = False

    async def observed_execute(sql, parameters=()):
        nonlocal revoking
        cursor = await execute(sql, parameters)
        if "UPDATE auth_tokens SET revoked_at" in sql:
            revoking = True
        return cursor

    async def gated_commit():
        if revoking:
            entered.set()
            await release.wait()
        await commit()

    with monkeypatch.context() as patch:
        patch.setattr(db.conn, "execute", observed_execute)
        patch.setattr(db.conn, "commit", gated_commit)
        pending = asyncio.create_task(c.post("/api/auth/logout", headers=_bearer(token)))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert not pending.done()
            release.set()
            response = await pending
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
    assert response.status_code == 204
    assert (await c.get("/api/auth/identity", headers=_bearer(token))).status_code == 401


@pytest.mark.asyncio
async def test_changing_a_password_needs_the_current_one(client):
    """An authenticated request is not enough: a bearer left on a shared
    machine must not be able to take the account over."""
    c, users, _db = client
    user = await users.create_user(username="archer", password="password1")
    token = await users.issue_token(user["id"])

    wrong = await c.post(
        "/api/auth/password",
        json={"current_password": "nope", "new_password": "a-new-password"},
        headers=_bearer(token),
    )
    assert wrong.status_code == 403
    assert (await c.get("/api/auth/identity", headers=_bearer(token))).status_code == 200

    elsewhere = await users.issue_token(user["id"])
    ok = await c.post(
        "/api/auth/password",
        json={"current_password": "password1", "new_password": "a-new-password"},
        headers=_bearer(token),
    )
    assert ok.status_code == 204
    # The tab that changed it stays in; the password really changed.
    assert (await c.get("/api/auth/identity", headers=_bearer(token))).status_code == 200
    assert (await c.get("/api/auth/identity", headers=_bearer(elsewhere))).status_code == 401
    assert (await c.post(
        "/api/auth/login", json={"username": "archer", "password": "password1"}
    )).status_code == 401
    assert (
        await c.post(
            "/api/auth/login", json={"username": "archer", "password": "a-new-password"}
        )
    ).status_code == 200


@pytest.mark.parametrize("operation", ["logout", "password"])
@pytest.mark.parametrize("with_header", [True, False])
async def test_credential_changes_require_the_header_even_with_other_credentials(client, operation, with_header):
    c, users, _db = client
    user = await users.create_user(username="archer", password="password1")
    header, elsewhere = [await users.issue_token(user["id"]) for _ in range(2)]
    peers = [await users.create_user(username=name, password="password1") for name in ("second", "third")]
    query, cookie = [await users.issue_token(peer["id"]) for peer in peers]
    headers = {"Cookie": f"octopus_app_token={cookie}"}
    if with_header:
        headers.update(_bearer(header))
    payload = {"current_password": "password1", "new_password": "changed-password"}
    response = await c.post(
        f"/api/auth/{operation}", headers=headers, params={"token": query},
        json=payload if operation == "password" else None,
    )
    assert response.status_code == (204 if with_header else 401)
    if with_header:
        assert response.content == b""
    for token in (header, query, cookie, elsewhere):
        revoked = header if operation == "logout" else elsewhere
        remains_valid = not with_header or token != revoked
        identity = await c.get("/api/auth/identity", headers=_bearer(token))
        assert identity.status_code == (200 if remains_valid else 401)


@pytest.fixture
async def account_dependency_users(monkeypatch):
    from server.config import settings

    monkeypatch.setattr(settings, "master_key", "test-master-key")
    db = Database(":memory:")
    await db.initialize()
    try:
        # The dependency resolves bearers without provisioning account workspaces or passwords.
        for name in ("owner", "peer"):
            await db.create_user(
                user_id=name, username=name, password_hash="unused",
                created_at="2020-01-01T00:00:00+00:00",
            )
        yield UserManager(db)
    finally:
        await db.close()


async def _credential_to_refuse(users: UserManager, owner_id: str, refusal: str) -> str:
    if refusal == "invalid":
        return "invalid-account-token"
    if refusal == "mcp":
        return mint("account-only-refusal", user_id=owner_id)
    if refusal == "app":
        return app_scope_token("owned-app")

    selected = await users.issue_token(owner_id)
    inactive_at = "2000-01-01T00:00:00+00:00"
    if refusal == "expired":
        async with users.db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE auth_tokens SET expires_at = ? WHERE token_hash = ?",
                (inactive_at, token_digest(selected)),
            )
    elif refusal == "revoked":
        await users.revoke_token(selected)
    elif refusal == "disabled":
        # Keep the token unrevoked so this case requires the account availability check.
        await users.db.update_user_field(owner_id, disabled_at=inactive_at)
    else:
        raise AssertionError(f"Unknown refusal: {refusal}")
    return selected


def _selected_credential_request(
    source: str, selected: str, valid: str,
) -> tuple[dict[str, str], dict[str, str]]:
    headers = {"Cookie": f"octopus_app_token={selected if source == 'cookie' else valid}"}
    params = {}
    if source == "header":
        headers.update(_bearer(selected))
        params["token"] = valid
    elif source == "query":
        params["token"] = selected
    return headers, params


@pytest.mark.parametrize("source", ["header", "query", "cookie"])
@pytest.mark.parametrize("refusal", ["invalid", "expired", "revoked", "disabled", "mcp", "app"])
async def test_account_dependency_refuses_bad_selected_credentials_without_fallback(
    account_dependency_users, source, refusal,
):
    users = account_dependency_users
    selected = await _credential_to_refuse(users, "owner", refusal)
    valid = await users.issue_token("peer")
    headers, params = _selected_credential_request(source, selected, valid)
    request = Request({"type": "http", "headers": Headers(headers).raw})
    creds = await HTTPBearer(auto_error=False)(request)

    with pytest.raises(HTTPException) as error:
        await deps.authenticated_account(request, users, creds, params.get("token"))
    assert (error.value.status_code, error.value.detail) == (401, "Invalid token")


@pytest.mark.parametrize(("operation", "source", "refusal"), [
    ("logout", "header", "mcp"),
    ("logout", "query", "invalid"),
    ("logout", "cookie", "app"),
    ("password", "header", "app"),
    ("password", "query", "mcp"),
    ("password", "cookie", "invalid"),
])
async def test_credential_changes_refuse_bad_selected_credentials_without_fallback(client, operation, source, refusal):
    c, users, _db = client
    owner = await users.create_user(username="owner", password="password1")
    peer = await users.create_user(username="peer", password="password1")
    selected = await _credential_to_refuse(users, owner["id"], refusal)
    valid = await users.issue_token(peer["id"])
    if refusal == "mcp":
        assert (await c.get("/api/auth/identity", headers=_bearer(selected))).status_code == 401

    headers, params = _selected_credential_request(source, selected, valid)
    response = await c.post(
        f"/api/auth/{operation}", headers=headers, params=params,
        json={"current_password": "password1", "new_password": "changed-password"},
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid token"}
    assert (await c.get("/api/auth/identity", headers=_bearer(valid))).status_code == 200
    assert (await c.post("/api/auth/login", json={
        "username": "peer", "password": "password1",
    })).status_code == 200


# ---------------------------------------------------------------------------
# Joining
# ---------------------------------------------------------------------------


async def test_invites_accept_unlimited_lifetime_and_reject_unrepresentable_inputs(client):
    from server.config import settings

    c, _, db = client
    setup = await c.post("/api/auth/setup", headers=_bearer(settings.auth_token),
                         json={"username": "archer", "password": "password1"})
    headers = _bearer(setup.json()["token"])
    for ttl, uses in [(None, 1), (0, 2**63 - 1), (1, 2)]:
        response = await c.post("/api/auth/invites", headers=headers, json={"ttl_days": ttl, "max_uses": uses})
        assert response.status_code == 200
        assert (response.json()["expires_at"] is None) == (ttl != 1)
        assert response.json()["max_uses"] == uses
    original = await db.list_invites()
    for values in ({"ttl_days": -1}, {"ttl_days": 10**8}, {"ttl_days": 10**30}, {"ttl_days": False},
                   {"max_uses": 0}, {"max_uses": 2**63}, {"max_uses": True}, {"max_uses": 1.5}):
        response = await c.post("/api/auth/invites", headers=headers, json=values)
        assert response.status_code in (400, 422), values
    assert await db.list_invites() == original


@pytest.mark.asyncio
async def test_registration_needs_an_invite_and_signs_you_in(client, monkeypatch):
    from server.config import settings

    c, users, _db = client
    # Setup and invitation redemption do not spend the password-check budget.
    monkeypatch.setattr(auth_router, "_MAX_SOURCES", 0)
    credentials = {"username": "archer", "password": "password1"}
    assert (await c.post("/api/auth/login", json=credentials)).status_code == 429
    setup = await c.post(
        "/api/auth/setup", headers=_bearer(settings.auth_token),
        json=credentials,
    )
    assert setup.status_code == 200 and setup.json()["is_admin"] is True
    admin_token = setup.json()["token"]

    made = await c.post(
        "/api/auth/invites", json={"max_uses": 1}, headers=_bearer(admin_token)
    )
    assert made.status_code == 200
    code = made.json()["code"]

    no_code = await c.post(
        "/api/auth/register",
        json={"invite_code": "nope", "username": "vera", "password": "password2"},
    )
    assert no_code.status_code == 403

    joined = await c.post(
        "/api/auth/register",
        json={"invite_code": code, "username": "vera", "password": "password2"},
    )
    assert joined.status_code == 200
    assert joined.json()["is_admin"] is False
    assert (
        await c.get("/api/auth/identity", headers=_bearer(joined.json()["token"]))
    ).json()["label"] == "vera"

    # Single use.
    assert (
        await c.post(
            "/api/auth/register",
            json={"invite_code": code, "username": "pete", "password": "password3"},
        )
    ).status_code == 403


@pytest.fixture
async def competing_accounts(client, monkeypatch):
    c, users, db = client
    admin = await users.create_user(username="operator", password="password1", is_admin=True)
    lookup = db.get_user_by_username
    readers = asyncio.Barrier(2)
    prechecks = []

    async def check_together(username):
        existing = await lookup(username)
        if username == "vera":
            # Wait outside the read transaction so both callers see the free name.
            prechecks.append(existing)
            await asyncio.wait_for(readers.wait(), 5)
        return existing

    monkeypatch.setattr(db, "get_user_by_username", check_together)
    return c, users, db, admin, prechecks


@pytest.mark.parametrize(("other_name", "uses", "status", "detail"), [
    ("vera", 2, 409, "That username is taken"),
    ("VeRa", 2, 409, "That username is taken"),
    ("vera", 1, 403, "That invite code has been used"),
])
async def test_concurrent_registration_for_one_name(competing_accounts, other_name, uses, status, detail):
    c, users, db, admin, prechecks = competing_accounts
    invite = await users.create_invite(created_by=admin["id"], max_uses=uses)
    responses = await asyncio.gather(*(
        c.post("/api/auth/register", json={
            "invite_code": invite["code"], "username": name, "password": "password2",
        }) for name in ("vera", other_name)
    ), return_exceptions=True)
    for response in responses:
        if isinstance(response, BaseException):
            raise response
    assert prechecks == [None, None]
    joined, refused = sorted(responses, key=lambda response: response.status_code)
    assert (joined.status_code, refused.status_code) == (200, status)
    assert refused.json()["detail"] == detail
    assert (await db.get_invite(invite["code"]))["used_count"] == uses
    assert {(row["id"], row["username"]) for row in await db.list_users()} == {
        (admin["id"], "operator"), (joined.json()["user_id"], "vera"),
    }
    identity = await c.get("/api/auth/identity", headers=_bearer(joined.json()["token"]))
    assert identity.json()["label"] == "vera"


@pytest.mark.parametrize("other_name", ["vera", "VeRa"])
async def test_concurrent_create_user_for_one_name(competing_accounts, other_name):
    _c, users, db, admin, prechecks = competing_accounts
    results = await asyncio.gather(*(
        users.create_user(username=name, password="password2") for name in ("vera", other_name)
    ), return_exceptions=True)
    assert prechecks == [None, None]
    winner, = [result for result in results if isinstance(result, dict)]
    refused, = [result for result in results if isinstance(result, UserError)]
    assert (refused.status_code, refused.message) == (409, "That username is taken")
    assert {(row["id"], row["username"]) for row in await db.list_users()} == {
        (admin["id"], "operator"), (winner["id"], "vera"),
    }
    assert (await users.create_user(username="pete", password="password3"))["username"] == "pete"


@pytest.mark.parametrize("entry", ["setup", "register"])
async def test_account_disabled_between_creation_and_issuance_returns_explicit_refusal(client, monkeypatch, entry):
    from server.config import settings

    c, users, db = client
    payload = {"username": "new-owner", "password": "new-account-password"}
    if entry == "register":
        admin = await users.create_user(username="operator", password="password1", is_admin=True)
        invite = await users.create_invite(created_by=admin["id"])
        payload["invite_code"] = invite["code"]
    entered, release = asyncio.Event(), asyncio.Event()
    execute, commit = db.conn.execute, db.conn.commit
    created = []

    async def observed_execute(sql, parameters=()):
        cursor = await execute(sql, parameters)
        if sql.startswith("INSERT INTO users"):
            created.append(parameters[0])
        return cursor

    async def gated_commit():
        if created and not entered.is_set():
            entered.set()
            await release.wait()
        await commit()

    with monkeypatch.context() as patch:
        patch.setattr(db.conn, "execute", observed_execute)
        patch.setattr(db.conn, "commit", gated_commit)
        registering = asyncio.create_task(c.post(f"/api/auth/{entry}", json=payload, headers=_bearer(settings.auth_token)))
        disabling = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            disabling = asyncio.create_task(users.set_disabled(created[0], True))
            await asyncio.sleep(0)
            release.set()
            await disabling
            response = await registering
        finally:
            release.set()
            await asyncio.gather(registering, *([disabling] if disabling else []), return_exceptions=True)
    assert response.status_code == 403
    assert (await db.get_user(created[0]))["disabled_at"]
    assert await db.list_tokens(created[0]) == []
    if entry == "register":
        assert (await db.get_invite(invite["code"]))["used_count"] == 1


async def test_retained_invite_cannot_create_the_first_account(client, monkeypatch):
    from pathlib import Path

    from server.config import settings

    c, users, db = client
    monkeypatch.setattr(settings, "master_key", "")
    invite = await users.create_invite(created_by=None)
    before = await db.list_invites()
    assert not Path(settings.master_key_file).exists()
    assert not Path(settings.users_root).exists()
    response = await c.post("/api/auth/register", json={
        "invite_code": invite["code"], "username": "first-invite", "password": "registered-password",
    })
    assert response.status_code == 409
    assert await db.list_invites() == before
    assert await db.list_users() == []
    assert await db.load_agents(include_archived=True) == []
    async with db.transaction(write=False) as tx:
        assert await tx.fetch_one("SELECT COUNT(*) FROM auth_tokens") == (0,)
    assert not Path(settings.master_key_file).exists()
    assert not Path(settings.users_root).exists()


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_routes_are_closed_to_a_normal_account(client):
    c, users, _db = client
    normal = await users.create_user(username="vera", password="password2")
    token = await users.issue_token(normal["id"])

    for method, path in (
        ("post", "/api/auth/invites"),
        ("get", "/api/auth/invites"),
        ("get", "/api/auth/users"),
    ):
        res = await getattr(c, method)(
            path, headers=_bearer(token), **({"json": {}} if method == "post" else {})
        )
        assert res.status_code == 403, f"{method} {path} let a normal account in"


@pytest.mark.asyncio
async def test_an_admin_cannot_disable_themselves(client):
    """The one way to end up with a site nobody can administer."""
    c, users, _db = client
    admin = await users.create_user(
        username="archer", password="password1", is_admin=True
    )
    token = await users.issue_token(admin["id"])

    res = await c.post(
        f"/api/auth/users/{admin['id']}/disabled",
        json={"disabled": True},
        headers=_bearer(token),
    )
    assert res.status_code == 400


@pytest.mark.asyncio
async def test_disabling_an_account_ends_its_sessions_now(client):
    c, users, _db = client
    admin = await users.create_user(
        username="archer", password="password1", is_admin=True
    )
    admin_token = await users.issue_token(admin["id"])
    victim = await users.create_user(username="vera", password="password2")
    victim_token = await users.issue_token(victim["id"])
    assert (
        await c.get("/api/auth/identity", headers=_bearer(victim_token))
    ).status_code == 200

    res = await c.post(
        f"/api/auth/users/{victim['id']}/disabled",
        json={"disabled": True},
        headers=_bearer(admin_token),
    )
    assert res.status_code == 200 and res.json()["disabled_at"]
    assert (
        await c.get("/api/auth/identity", headers=_bearer(victim_token))
    ).status_code == 401, "a disabled account kept its bearer"


# ---------------------------------------------------------------------------
# Setup proof is never an ordinary account credential.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_proof_cannot_open_business_before_accounts(client):
    from server.config import settings

    c, _users, _db = client
    res = await c.get("/api/sessions", headers=_bearer(settings.auth_token))
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_setup_proof_does_not_invent_an_operator_identity(client):
    from server.config import settings

    c, _users, _db = client
    res = await c.get("/api/auth/identity", headers=_bearer(settings.auth_token))
    assert res.status_code == 401
    assert settings.auth_token not in res.text


async def test_setup_proof_has_no_installation_administrator_authority(client):
    from server.config import settings

    http, users, _ = client
    response = await http.put("/api/auth/users/missing/extra-roots", headers=_bearer(settings.auth_token),
                              json={"extra_roots": []})
    assert response.status_code == 401
    assert await users.db.count_users() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "wrong-install-token"])
async def test_identity_rejects_missing_or_invalid_bearer_before_accounts(client, token):
    c, _users, _db = client
    res = await c.get("/api/auth/identity", headers=_bearer(token) if token else {})
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_setup_proof_cannot_open_business_after_account_creation_either(client):
    from server.config import settings

    c, users, _db = client
    assert (
        await c.get("/api/sessions", headers=_bearer(settings.auth_token))
    ).status_code == 401
    assert (
        await c.get("/api/auth/identity", headers=_bearer(settings.auth_token))
    ).status_code == 401

    await users.create_user(username="archer", password="password1")

    for path in ("/api/sessions", "/api/auth/identity"):
        assert (
            await c.get(path, headers=_bearer(settings.auth_token))
        ).status_code == 401, "the global token outlived the first account"


@pytest.mark.asyncio
async def test_a_session_bearer_opens_the_ordinary_routes(client):
    """The replacement works on the surface the global token used to open,
    which is what makes retiring it possible rather than theoretical."""
    c, users, _db = client
    user = await users.create_user(username="archer", password="password1")
    token = await users.issue_token(user["id"])

    assert (await c.get("/api/sessions", headers=_bearer(token))).status_code == 200
    assert (await c.get("/api/agents", headers=_bearer(token))).status_code == 200


@pytest.mark.asyncio
async def test_a_personal_access_token_works_where_a_session_does(client):
    """What scripts and the CLI use once the global token is gone (§3.1)."""
    c, users, _db = client
    user = await users.create_user(username="archer", password="password1")
    pat = await users.issue_token(user["id"], kind="pat", label="a script")

    assert (await c.get("/api/sessions", headers=_bearer(pat))).status_code == 200


@pytest.mark.parametrize("credential", ["missing", "wrong", "setup", "ownerless"])
async def test_workspace_requires_current_business_identity_before_setup(client, credential):
    from server.config import settings
    from server.mcp_identity import mint

    c, _users, _db = client
    tokens = {"wrong": "wrong-workspace-token", "setup": settings.auth_token,
              "ownerless": mint("retained-workspace-session")}
    headers = {} if credential == "missing" else _bearer(tokens[credential])
    response = await c.get("/api/auth/workspace", headers=headers)
    assert response.status_code == 401, response.text
    assert "workspace" not in response.json() and "confined" not in response.json()


async def test_workspace_reports_only_the_signed_in_accounts_roots(client):
    from server.workspace import paths_for

    c, users, _db = client
    owner = await users.create_user(username="workspace-owner", password="password1")
    token = await users.issue_token(owner["id"])
    response = await c.get("/api/auth/workspace", headers=_bearer(token))
    assert response.status_code == 200, response.text
    assert response.json() == {"workspace": str(paths_for(owner["id"]).workspace),
                               "extra_roots": [], "confined": True}


@pytest.mark.asyncio
async def test_an_extra_root_can_be_opened_and_closed_after_the_upgrade(
    client, tmp_path, monkeypatch
):
    """The gap this closes: `extra_roots` was written once, by the upgrade, and
    nothing could change it afterwards. Clone a repository the day after and
    every session in it is refused, with no way to allow it short of editing
    the database by hand."""
    from server.config import settings

    c, users, _db = client
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    admin = await users.create_user(username="archer", password="password1", is_admin=True)
    token = await users.issue_token(admin["id"])
    repo = tmp_path / "a-new-repo"
    repo.mkdir()
    base = f"/api/auth/users/{admin['id']}"
    edits = f"{base}/workspace-edits"
    registration = {"flow_id": "open-close"}
    legacy = _credential("query", token)
    assert (await c.post(edits, json=registration, **legacy)).status_code == 401
    # A refused registration must not reserve this ID against another target.
    peer = await users.create_user(username="peer", password="password1")
    other = await c.post(f"/api/auth/users/{peer['id']}/workspace-edits", json=registration, headers=_bearer(token))
    assert other.status_code == 200
    registration = {"flow_id": "repo"}
    flow = (await c.post(edits, json=registration, headers=_bearer(token))).json()
    identity = {key: flow[key] for key in ("flow_id", "service_generation")}
    sequence = {**identity, "sequence": 1}
    update = {**sequence, "extra_roots": [str(repo)]}
    assert (await c.post(f"{edits}/confirm", json=sequence, **legacy)).status_code == 401
    assert (await c.put(f"{base}/extra-roots", json=update, **legacy)).status_code == 401
    receipt = (await c.post(edits, json=registration, headers=_bearer(token))).json()
    assert receipt["sealed_through"] == 0 and receipt["workspace"]["extra_roots"] == []
    opened = await c.put(f"{base}/extra-roots", json=update, headers=_bearer(token))
    assert opened.status_code == 200, opened.text
    assert opened.json()["extra_roots"] == [str(repo.resolve())]
    confirmed = await c.post(f"{edits}/confirm", json=sequence, headers=_bearer(token))
    assert confirmed.status_code == 200 and confirmed.json()["sealed_through"] == 1

    # And it is what `confine` now consults.
    from server.workspace import confine

    assert confine(str(repo / "src"), user_id=admin["id"], extra_roots=[str(repo)])

    seen = await c.get("/api/auth/workspace", headers=_bearer(token))
    assert seen.json() == {
        "workspace": str(tmp_path / "users" / admin["id"] / "workspace"),
        "extra_roots": [str(repo.resolve())],
        "confined": True,
    }

    closed = await c.put(
        f"/api/auth/users/{admin['id']}/extra-roots",
        json={**identity, "sequence": 2, "extra_roots": []},
        headers=_bearer(token),
    )
    assert closed.json()["extra_roots"] == []


@pytest.mark.asyncio
async def test_an_extra_root_that_would_switch_confinement_off_is_refused(
    client, tmp_path
):
    """`/` and `/home` do not open a repository — they turn the boundary off
    while leaving it looking on."""
    c, users, _db = client
    admin = await users.create_user(username="archer", password="password1", is_admin=True)
    token = await users.issue_token(admin["id"])

    flow = (await c.post(f"/api/auth/users/{admin['id']}/workspace-edits", json={"flow_id": "invalid-path"}, headers=_bearer(token))).json()
    identity = {key: flow[key] for key in ("flow_id", "service_generation")}
    for sequence, bad in enumerate(("/", "/home", "relative/path", str(tmp_path / "does-not-exist")), start=1):
        res = await c.put(
            f"/api/auth/users/{admin['id']}/extra-roots",
            json={**identity, "sequence": sequence, "extra_roots": [bad]},
            headers=_bearer(token),
        )
        assert res.status_code == 400, f"{bad!r} answered {res.status_code}"


@pytest.mark.asyncio
async def test_an_account_cannot_open_its_own_hole_in_the_confinement(client):
    """An extra root is a hole in the boundary, so it is the operator's to
    punch. An account that could punch its own would make the boundary
    advisory."""
    c, users, _db = client
    await users.create_user(username="archer", password="password1", is_admin=True)
    vera = await users.create_user(username="vera", password="password2")
    token = await users.issue_token(vera["id"])

    res = await c.put(
        f"/api/auth/users/{vera['id']}/extra-roots",
        json={"extra_roots": ["/tmp"]},
        headers=_bearer(token),
    )
    assert res.status_code == 403, res.text


@pytest.mark.asyncio
async def test_change_password_throttles_repeated_wrong_current_password(client):
    c, users, _db = client
    user = await users.create_user(username="archer", password="password1")
    token = await users.issue_token(user["id"])

    for _ in range(8):
        res = await c.post(
            "/api/auth/password",
            headers=_bearer(token),
            json={"current_password": "wrong", "new_password": "a-new-password"},
        )
        assert res.status_code == 403
    blocked = await c.post(
        "/api/auth/password",
        headers=_bearer(token),
        json={"current_password": "password1", "new_password": "a-new-password"},
    )
    assert blocked.status_code == 429
    # A different spelling at the login endpoint still spends the same budget.
    login = await c.post("/api/auth/login", json={"username": "Archer", "password": "password1"})
    assert login.status_code == 429


@pytest.mark.asyncio
async def test_percent_encoded_app_cookie_authenticates_account_routes(client, monkeypatch):
    from urllib.parse import quote

    c, users, _db = client
    user = await users.create_user(username="cookie-user", password="password1", is_admin=True)
    special_token = "tok@with+special=chars"
    monkeypatch.setattr("server.users.new_token", lambda: special_token)
    issued = await users.issue_token(user["id"])
    assert issued == special_token

    res = await c.get(
        "/api/auth/invites",
        headers={"Cookie": f"octopus_app_token={quote(special_token, safe='')}"},
    )
    assert res.status_code == 200, res.text


@pytest.mark.asyncio
async def test_account_id_dependency_alone_requires_the_account_header(client):
    """A new route needs only its ID annotation to enforce both requirements."""
    from fastapi import FastAPI

    _, users, _ = client
    owner = await users.create_user(username="owner", password="password1")
    bearer = await users.issue_token(owner["id"])
    api = FastAPI()

    @api.get("/owner")
    async def owner_id(user_id: deps.HeaderAccountId):
        return user_id

    async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as http:
        assert (await http.get("/owner", params={"token": bearer})).status_code == 401
        result = await http.get("/owner", headers=_bearer(bearer))
        assert result.status_code == 200 and result.json() == owner["id"]


@pytest.mark.asyncio
async def test_account_identity_requires_an_account_in_the_authorization_header(client):
    c, users, db = client
    user = await users.create_user(username="archer", password="password1")
    token = await users.issue_token(user["id"])
    other = await users.create_user(username="other", password="password2")
    alternate = await users.issue_token(other["id"])
    digest = token_digest(alternate)
    stale = "2000-01-01T00:00:00+00:00"
    for source in ("cookie", "query"):
        for header in ({}, {"Authorization": ""}, {"Authorization": "Basic abc"}):
            await db.touch_token(digest, at=stale)
            options = _credential(source, alternate)
            options.setdefault("headers", {}).update(header)
            result = await c.get("/api/auth/identity", **options)
            assert result.status_code == 401
            assert result.json() == {"detail": "Not authenticated"}
            assert result.headers["WWW-Authenticate"] == "Bearer"
            # Account resolution still records activity before the stricter gate.
            assert (await db.get_token_user(digest))["last_seen_at"] != stale

    params = {"token": alternate}
    cookie = {"Cookie": f"octopus_app_token={alternate}"}
    await db.touch_token(digest, at=stale)
    for bad in ("", "invalid", mint("identity-check", user_id=user["id"])):
        result = await c.get("/api/auth/identity", params=params, headers=cookie | _bearer(bad))
        assert result.status_code == 401 and result.json() == {"detail": "Invalid token"}
        assert "WWW-Authenticate" not in result.headers
    result = await c.get("/api/auth/identity", params=params, headers=cookie | _bearer(token))
    assert result.status_code == 200 and result.json()["user_id"] == user["id"]
    assert (await db.get_token_user(digest))["last_seen_at"] == stale


@pytest.mark.asyncio
async def test_account_route_with_verify_token_queries_auth_tokens_once(client):
    c, users, db = client
    user = await users.create_user(username="single-lookup", password="password1")
    token = await users.issue_token(user["id"])
    statements: list[str] = []
    await db.conn.set_trace_callback(statements.append)
    try:
        res = await c.get("/api/auth/identity", headers=_bearer(token))
    finally:
        await db.conn.set_trace_callback(None)
    assert res.status_code == 200
    assert res.json()["user_id"] == user["id"]
    token_reads = [s for s in statements if "auth_tokens" in s.lower() and s.lstrip().upper().startswith("SELECT")]
    assert len(token_reads) == 1, token_reads


@pytest.mark.asyncio
async def test_header_guard_runs_once_and_passes_the_original_bearer(client, monkeypatch):
    from unittest.mock import AsyncMock

    from server import auth, mcp_identity
    from server.routers import backends, questions

    c, users, db = client
    user = await users.create_user(username="caller", password="password1")
    agent = await db.get_system_agent(user["id"])
    session = await session_manager.create_session(agent["id"])
    token = await users.issue_token(user["id"])
    other = await users.issue_token(user["id"])
    allowed = AsyncMock(wraps=auth._allowed)
    monkeypatch.setattr(auth, "_allowed", allowed)

    def observe_token(presented):
        assert presented == token
        raise HTTPException(409, "reached consumer")

    async def observe(*args, **kwargs):
        observe_token(kwargs.get("bearer", kwargs.get("account_bearer")))

    async def observe_principal(presented):
        observe_token(presented)

    manager = agents_router._get_manager()
    monkeypatch.setattr(manager, "create_agent", observe)
    monkeypatch.setattr(manager, "update_agent", observe)
    monkeypatch.setattr(session_manager, "create_session", observe)
    monkeypatch.setattr(session_manager, "update_session_configuration", observe)
    monkeypatch.setattr(backends, "model_settings_for", observe)
    monkeypatch.setattr(questions, "resolve_principal", observe_principal)
    monkeypatch.setattr(mcp_identity, "verify", observe_token)
    base = f"/api/sessions/{session.id}"
    for method, path, body in (
        ("POST", "/api/agents", {"name": "New"}),
        ("PATCH", f"/api/agents/{agent['id']}", {"name": "Updated"}),
        ("POST", f"/api/agents/{agent['id']}/sessions", {}),
        ("POST", "/api/sessions", {"agent_id": agent["id"]}),
        ("PATCH", "/api/sessions/example", {"name": "Updated"}),
        ("GET", "/api/backends/codex/models", None),
        ("POST", f"{base}/questions/example/answer", {"answers": [{"text": "yes"}]}),
        ("DELETE", f"{base}/questions/example", None),
        ("GET", f"{base}/wiki-jobs", None),
    ):
        allowed.reset_mock()
        result = await c.request(method, path, headers=_bearer(token), params={"token": other}, json=body)
        assert result.status_code == 409 and result.json() == {"detail": "reached consumer"}, path
        allowed.assert_awaited_once()


@pytest.mark.asyncio
async def test_request_token_cache_keeps_overridden_user_manager_isolated(client):
    from server import deps
    from server.main import app
    from server.users import UserManager

    c, users, db = client
    owner = await users.create_user(username="primary", password="password1")
    token = await users.issue_token(owner["id"])

    class RejectingUserManager(UserManager):
        async def resolve_token(self, token: str, *, touch: bool = True):
            return None

    rejecting = RejectingUserManager(db)
    try:
        for override, bound in ((lambda: rejecting, users), (lambda: users, rejecting)):
            app.dependency_overrides[deps.get_user_manager] = override
            deps.set_user_manager(bound)
            res = await c.get("/api/auth/identity", headers=_bearer(token))
            assert res.status_code == 401
    finally:
        deps.set_user_manager(users)
        app.dependency_overrides.pop(deps.get_user_manager, None)


@pytest.mark.parametrize("auth_header", [
    "Bearer",
    "Bearer ",
    "Bearer    ",
    "Bearer\t",
    "Bearer invalid-token",
])
@pytest.mark.asyncio
async def test_blank_or_invalid_bearer_rejects_framework_and_direct_routes_without_fallback(client, auth_header):
    from fastapi import HTTPException
    from starlette.datastructures import Headers
    from starlette.requests import Request

    from server import deps

    c, users, _db = client
    owner = await users.create_user(username="bearer-owner", password="password1")
    valid = await users.issue_token(owner["id"])
    headers = {"Authorization": auth_header, "Cookie": f"octopus_app_token={valid}"}
    params = {"token": valid}

    # Direct dependency call.
    request = Request({
        "type": "http",
        "headers": Headers(headers).raw,
        "query_string": f"token={valid}".encode("latin-1"),
    })
    creds = await HTTPBearer(auto_error=False)(request)
    with pytest.raises(HTTPException) as exc:
        await deps.authenticated_account(request, users, creds, valid)
    assert (exc.value.status_code, exc.value.detail) == (401, "Invalid token")

    # Account route and real Wiki route (ScopeUser + verify_token).
    for path in ("/api/auth/identity", "/api/wiki/config"):
        response = await c.get(path, headers=headers, params=params)
        assert response.status_code in (401, 403), (path, auth_header, response.status_code, response.text)

    # Direct extraction for /apps/{app_id}/* and /apps/{app_id}/wiki/*.
    from urllib.parse import quote

    from server.applications import app_scope_token
    from server.routers import applications as apps_mod

    app_id = "app-bearer-test"
    row = {"id": app_id, "user_id": owner["id"], "deletion": None}

    class FakeAppMgr(apps_mod.ApplicationManager):
        async def get_application(self, aid, uid):
            if aid != app_id or (uid is not None and uid != owner["id"]):
                raise apps_mod.ApplicationError("Application not found")
            return row

    orig_mgr = apps_mod._manager
    apps_mod._manager = FakeAppMgr()
    apps_mod._manager.db = _db
    try:
        app_req = Request({
            "type": "http",
            "headers": Headers({"Authorization": auth_header, "Cookie": f"octopus_app_token={quote(valid, safe='')}"}).raw,
            "query_string": f"token={valid}".encode("latin-1"),
        })
        with pytest.raises(HTTPException) as app_exc:
            await apps_mod._application_for_request(app_req, app_id)
        assert app_exc.value.status_code == 401

        # App-scoped header credential still works when Authorization has no valid bearer.
        scoped_req = Request({
            "type": "http",
            "headers": Headers({"X-Octopus-App-Token": app_scope_token(app_id)}).raw,
            "query_string": b"",
        })
        assert await apps_mod._application_for_request(scoped_req, app_id) == row

        # No-Bearer percent-encoded cookie still works on /apps/*.
        cookie_req = Request({
            "type": "http",
            "headers": Headers({"Cookie": f"octopus_app_token={quote(valid, safe='')}"}).raw,
            "query_string": b"",
        })
        assert await apps_mod._application_for_request(cookie_req, app_id) == row
    finally:
        apps_mod._manager = orig_mgr


async def test_setup_proof_ascii_boundaries_and_config_validation(client, monkeypatch):
    from server.config import settings

    c, _users, _db = client
    body = {"username": "operator", "password": "password123"}

    # Unconfigured token -> 503
    monkeypatch.setattr(settings, "auth_token", "")
    assert (await c.post("/api/auth/setup", json=body, headers=_bearer("anything"))).status_code == 503

    # Non-ASCII configured token -> 503 (never 500 TypeError)
    monkeypatch.setattr(settings, "auth_token", "t\u00e9st-setup-token")
    assert (await c.post("/api/auth/setup", json=body, headers=_bearer("anything"))).status_code == 503

    # Raw ASGI latin-1 non-ASCII Bearer header -> 401 (never 500 TypeError)
    monkeypatch.setattr(settings, "auth_token", "valid-ascii-setup-token")

    async def raw_header_app(scope, receive, send):
        scope["headers"] = [
            (k, b"Bearer \xe9" if k.lower() == b"authorization" else v)
            for k, v in scope["headers"]
        ]
        await app(scope, receive, send)

    async with AsyncClient(transport=ASGITransport(app=raw_header_app), base_url="http://test") as raw_client:
        res = await raw_client.post("/api/auth/setup", json=body, headers={"Authorization": "placeholder"})
        assert res.status_code == 401, res.text

    # Valid ASCII setup proof -> 200
    ok = await c.post("/api/auth/setup", json=body, headers=_bearer("valid-ascii-setup-token"))
    assert ok.status_code == 200, ok.text
