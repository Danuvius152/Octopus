"""Tests for the /api/connectors routes (connectors.md §5.5 / §8): auth,
in-app OAuth-client config, catalog availability, the OAuth install flow,
installation CRUD, the internal token route, and agent-scoped enable routes."""

from __future__ import annotations

import asyncio
import time
from html.parser import HTMLParser
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator

from server import connector_manager as connector_manager_mod
from server.agent_manager import AgentManager
from server.connector_manager import ConnectorManager
from server.connectors.base import ConnectorBase
from server.connectors.registry import KIND_REGISTRY, register
from server.database import Database
from server.main import app
from server.oauth_providers import OAuthTokenSet
from server.routers import agents as agents_mod
from server.routers import connectors as connectors_mod
from server.session_manager import session_manager
from tests.accounts import create_account
from tests.connector_runtime import connector_entry, connector_run


class FakeProvider:
    kind = "fakekind"
    authorize_url = "https://fake/auth"
    token_url = "https://fake/token"
    default_scopes = ["s"]
    pkce = True

    def build_authorize_url(self, *, client_id, redirect_uri, code_challenge, state):
        return f"{self.authorize_url}?client_id={client_id}&state={state}"

    async def exchange_code(
        self, *, client_id, client_secret, code, redirect_uri, code_verifier, state
    ):
        return OAuthTokenSet("at-" + code, "rt", time.time() + 3600, scopes=["s"])

    async def refresh(self, *, client_id, client_secret, refresh_token):
        return OAuthTokenSet("at2", refresh_token, time.time() + 3600)


class FakeConnector(ConnectorBase):
    kind = "fakekind"
    display_name = "Fake"
    category = "test"
    allows_multiple = True
    oauth = FakeProvider()
    tools = ("search",)

    async def fetch_external_identity(self, token_set):
        return ("ext-1", "me@example.com")


@pytest.fixture
async def client():
    db = Database(":memory:")
    await db.initialize()
    _, bearer = await create_account(db)
    session_manager.sessions.clear()
    session_manager._admission_closed = False
    await session_manager.initialize(db)
    agents_mod.set_manager(AgentManager(db))
    connectors_mod.set_manager(ConnectorManager(db))

    saved = dict(KIND_REGISTRY)
    KIND_REGISTRY.clear()
    register(FakeConnector())

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test",
                           headers={"Authorization": f"Bearer {bearer}"}) as c:
        yield c

    KIND_REGISTRY.clear()
    KIND_REGISTRY.update(saved)
    await db.close()


async def _configure(client, kind="fakekind"):
    r = await client.put(
        f"/api/connectors/{kind}/oauth-client",
        json={"client_id": "cid", "client_secret": "csec"},
        headers=client.headers,
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _start(client, kind="fakekind", **body):
    return await client.post(
        "/api/connectors/oauth/start", json={"kind": kind, **body}, headers=client.headers
    )


@pytest.mark.parametrize(("body", "diagnostic"), [
    ({"error": "bad_verification_code", "error_description": "private-response"}, "Authorization code invalid or expired"),
    ({"access_token": "private-response", "expires_in": 60}, "Incomplete token response"),
])
async def test_github_callback_preserves_safe_failure_category(client, monkeypatch, caplog, body, diagnostic):
    import httpx

    from server.connectors.github import GitHubConnector

    register(GitHubConnector())
    await _configure(client, "github")
    login_id = (await _start(client, "github")).json()["login_id"]
    pending = connectors_mod._require_manager().logins.get(login_id)

    def provider(request):
        assert request.url == "https://github.com/login/oauth/access_token"
        return httpx.Response(200, json=body)

    actual = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: actual(**kw, transport=httpx.MockTransport(provider)))
    page = await client.get("/api/connectors/oauth/callback", params={
        "code": "private-code", "state": f"{login_id}:{pending.state}",
    })
    status = await client.get(f"/api/connectors/oauth/status/{login_id}")
    cancel = await client.post("/api/connectors/oauth/cancel", json={"login_id": login_id})
    assert status.json() == cancel.json() and status.json()["status"] == "error"
    assert diagnostic in status.json()["message"] and diagnostic in caplog.text
    for secret in ("private-response", "private-code", pending.state):
        assert secret not in page.text + status.text + cancel.text + caplog.text + repr(pending)


@pytest.mark.parametrize("reconnect", [False, True])
async def test_github_rename_keeps_original_installation_and_agent_authorization(client, monkeypatch, reconnect):
    import httpx

    from server.config import settings
    from server.connectors.github import GitHubConnector

    register(GitHubConnector())
    await _configure(client, "github")
    identities = {"before": (91001, "before"), "renamed": (91001, "renamed"), "other": (91002, "other")}

    def provider(request):
        if request.url == "https://github.com/login/oauth/access_token":
            from urllib.parse import parse_qs

            code = parse_qs(request.content.decode())["code"][0]
            return httpx.Response(200, json={"access_token": "access-" + code, "scope": "repo"})
        assert request.url == "https://api.github.com/user"
        code = request.headers["Authorization"].removeprefix("Bearer access-")
        numeric_id, login = identities[code]
        return httpx.Response(200, json={"id": numeric_id, "login": login})

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: actual_client(
        **kwargs, transport=httpx.MockTransport(provider)))

    async def authorize(code, installation_id=None):
        body = {} if installation_id is None else {"installation_id": installation_id}
        response = await _start(client, "github", **body)
        assert response.status_code == 201, response.text
        login_id = response.json()["login_id"]
        pending = connectors_mod._require_manager().logins.get(login_id)
        page = await client.get("/api/connectors/oauth/callback", params={
            "code": code, "state": f"{login_id}:{pending.state}",
        })
        receipt = (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()
        return page, receipt

    page, first = await authorize("before")
    assert "Connected" in page.text and first["status"] == "success"
    selected = first["installation_id"]
    manager = connectors_mod._require_manager()
    original = await manager.db.get_connector_installation(selected)
    owner = original["user_id"]
    agent = await manager.db.get_system_agent(owner)
    await manager.set_agent_connector(agent["id"], selected, True, owner)
    assert (await client.patch(f"/api/connectors/{selected}", json={"enable_by_default": True})).status_code == 200

    if reconnect:
        monkeypatch.setattr(settings, "github_oauth_client_id", None)
        monkeypatch.setattr(settings, "github_oauth_client_secret", None)
        assert (await client.delete("/api/connectors/github/oauth-client")).status_code == 204
        missing = await _start(client, "github", installation_id=selected)
        assert missing.status_code == 400
        assert "add its OAuth client id and secret" in missing.json()["detail"]
        await _configure(client, "github")

    page, renamed = await authorize("renamed", selected if reconnect else None)
    assert "Connected" in page.text and renamed["status"] == "success"
    assert renamed["installation_id"] == selected
    rows = (await client.get("/api/connectors")).json()
    assert len(rows) == 1 and rows[0]["id"] == selected and rows[0]["label"] == "renamed"
    assert rows[0]["created_at"] == original["created_at"] and rows[0]["enable_by_default"] is True
    assert rows[0]["external_account_id"] == "91001"
    enabled = await manager.enabled_installations_for_agent(agent["id"])
    assert [row.id for row in enabled] == [selected]
    assert (await manager.get_access_token(enabled[0].id, owner))["access_token"] == "access-renamed"

    page, refused = await authorize("other", selected)
    assert "Connection failed" in page.text and refused["status"] == "error"
    assert refused["installation_id"] is None
    assert (await manager.get_access_token(selected, owner))["access_token"] == "access-renamed"
    page, other = await authorize("other")
    assert "Connected" in page.text and other["status"] == "success"
    assert other["installation_id"] != selected
    assert {row["id"] for row in (await client.get("/api/connectors")).json()} == {selected, other["installation_id"]}


async def _create_custom(client, kind="linear", *, expected_status=201, **overrides):
    response = await client.post("/api/connectors/custom", json={
        "kind": kind, "display_name": kind.title(), "authorize_url": "https://provider.test/authorize",
        "token_url": "https://provider.test/token", "scopes": ["read"], "pkce": True,
        "api_base": "https://provider.test/api", "client_id": "cid", "client_secret": "csec",
        **overrides,
    })
    assert response.status_code == expected_status, response.text
    return response


@pytest.fixture
async def custom_grant(client, monkeypatch):
    from urllib.parse import parse_qs

    import httpx

    await _create_custom(client, client_secret="private-client")
    requests = []
    responses = [httpx.Response(201, json={
        "access_token": "old-access", "refresh_token": "old-refresh", "scope": "read", "expires_in": "60",
    })]

    def provider(request):
        assert request.method == "POST" and request.url == "https://provider.test/token"
        requests.append(parse_qs(request.content.decode()))
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: AsyncClient(**kw, transport=httpx.MockTransport(provider)))
    login_id = (await _start(client, "linear")).json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    page = await client.get("/api/connectors/oauth/callback", params={
        "code": "first", "state": f"{login_id}:{login.state}",
    })
    assert "Connected" in page.text
    status = (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()
    assert status["status"] == "success" and len(requests) == 1
    return status["installation_id"], responses, requests


@pytest.mark.parametrize("http_status,body,diagnostic", [
    (200, {"access_token": "private-access", "refresh_token": None}, "Incomplete token response"),
    (200, {"error": "private-error", "error_description": "private-description"}, "unknown"),
    (400, {"error": "invalid_grant"}, "permission"),
    (503, {"error": "invalid_grant"}, "temporary"),
])
async def test_custom_reconnect_preserves_grant_on_invalid_exchange(
    client, custom_grant, caplog, http_status, body, diagnostic,
):
    import httpx

    iid, responses, requests = custom_grant
    db = connectors_mod._require_manager().db
    before = await db.get_connector_installation(iid), await db.get_connector_secret(iid)
    responses.append(httpx.Response(http_status, json=body))
    login_id = (await _start(client, "linear", installation_id=iid)).json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    params = {"code": "private-code", "state": f"{login_id}:{login.state}"}
    page = await client.get("/api/connectors/oauth/callback", params=params)
    replay = await client.get("/api/connectors/oauth/callback", params=params)
    status = await client.get(f"/api/connectors/oauth/status/{login_id}")
    assert "Connection failed" in page.text
    assert status.json()["status"] == "error" and status.json()["installation_id"] is None
    assert diagnostic in status.json()["message"] and diagnostic in caplog.text
    assert len(requests) == 2 and requests[-1]["code"] == ["private-code"]
    assert before == (await db.get_connector_installation(iid), await db.get_connector_secret(iid))
    output = page.text + replay.text + status.text + caplog.text + repr(login)
    assert "private-" not in output and login.state not in output


@pytest.mark.parametrize("status,body,http_status,kind,code", [
    (200, {"access_token": "private-access", "expires_in": "private-duration"}, 502, "unknown", "invalid_response"),
    (200, {"error": "private-error", "error_description": "private-description"}, 502, "unknown", "refresh_failed"),
    (400, {"error": "invalid_grant", "access_token": "private-access"}, 502, "unknown", "invalid_response"),
    (401, {"error": "invalid_grant", "refresh_token": "private-refresh"}, 502, "unknown", "invalid_response"),
    pytest.param(400, b'{"error":"invalid_grant","extra":NaN}', 502, "unknown", "refresh_failed", id="malformed-number"),
    pytest.param(400, b'{"error":"invalid_grant","extra":"\xed\xa0\x80"}', 502, "unknown", "refresh_failed", id="malformed-utf8"),
    pytest.param(429, b'{"error":"invalid_grant","extra":Infinity}', 503, "temporary", "refresh_failed", id="malformed-429"),
    pytest.param(503, b'{"error":"invalid_grant","extra":"\xed\xa0\x80"}', 503, "temporary", "refresh_failed", id="malformed-503"),
    (400, {"error": "invalid_grant"}, 409, "reconnect", "invalid_grant"),
    (401, {"error": "invalid_grant"}, 409, "reconnect", "invalid_grant"),
    (400, {"error": "invalid_client"}, 400, "configuration", "invalid_client"),
    (403, {"error": "access_denied"}, 403, "permission", "access_denied"),
    (429, None, 503, "temporary", "refresh_failed"),
    (503, {"error": "invalid_grant"}, 503, "temporary", "invalid_grant"),
    (None, None, 503, "temporary", "transport"),
])
async def test_custom_refresh_failure_reaches_tool_once(
    client, custom_grant, monkeypatch, caplog, status, body, http_status, kind, code,
):
    import httpx

    from server.mcp_servers.connectors import custom

    iid, responses, requests = custom_grant
    manager = connectors_mod._require_manager()
    agent = await manager.db.get_system_agent()
    await manager.set_agent_connector(agent["id"], iid, True, agent["user_id"])
    before = await manager.db.get_connector_installation(iid)
    encrypted = await manager.db.get_connector_secret(iid)
    if status is None:
        responses.append(httpx.RemoteProtocolError("illegal header line: private-provider"))
    elif isinstance(body, bytes):
        responses.append(httpx.Response(status, content=body))
    else:
        responses.append(httpx.Response(status, json=body) if body else httpx.Response(status, text="private-page"))
    loop = asyncio.get_running_loop()
    callbacks = []

    def callback(url, **kwargs):
        response = asyncio.run_coroutine_threadsafe(client.get(url, **kwargs), loop).result(3)
        callbacks.append(response)
        return response

    monkeypatch.setattr(httpx, "get", callback)
    async with connector_run(manager.db, agent) as entries:
        with connector_entry(entries[0]):
            result = await custom.request("GET", "/items")
    response, = callbacks
    assert response.status_code == http_status
    detail = response.json()["detail"]
    assert (detail["kind"], detail["code"]) == (kind, code)
    assert kind in result and "private-" not in result + response.text + caplog.text
    assert len(requests) == 2 and requests[-1]["refresh_token"] == ["old-refresh"]
    assert await manager.db.get_connector_secret(iid) == encrypted
    after = await manager.db.get_connector_installation(iid)
    if kind == "reconnect":
        assert after["needs_reconnect"] and after["last_refresh_error_code"] == "invalid_grant"
    else:
        assert after == before


async def test_custom_refresh_preserves_then_rotates_grant(custom_grant):
    import httpx

    iid, responses, requests = custom_grant
    manager = connectors_mod._require_manager()
    owner = (await manager.db.get_system_agent())["user_id"]
    for token, update in (("a", {}), ("b", {"refresh_token": "new-refresh", "scope": "write"}), ("c", {})):
        responses.append(httpx.Response(200, json={"access_token": token, "expires_in": "60", **update}))
        assert (await manager.get_access_token(iid, owner))["access_token"] == token
    assert [r["refresh_token"][0] for r in requests[1:]] == ["old-refresh", "old-refresh", "new-refresh"]
    assert (await manager.db.get_connector_installation(iid))["scopes"] == ["write"]


@pytest.mark.parametrize(("public_base", "request_base", "forwarded", "expected_base"), [
    ("https://public.test", "http://internal.test:8000", {}, "https://public.test"),
    (None, "https://remote.test", {}, "https://remote.test"),
    ("", "https://remote.test", {}, "https://remote.test"),
    (" \t ", "https://remote.test", {}, "https://remote.test"),
    ("https://public.test///", "http://internal.test:8000", {}, "https://public.test"),
    (" HTTPS://PUBLIC.test:443/ ", "http://internal.test:8000", {}, "https://public.test"),
    ("https://public.test:8443/octopus/", "http://internal.test:8000", {}, "https://public.test:8443/octopus"),
    ("http://[::1]:9000/octopus/", "http://internal.test:8000", {}, "http://[::1]:9000/octopus"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test:8443", "X-Forwarded-Proto": "https"}, "https://proxy.test:8443"),
    ("", "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test", "X-Forwarded-Proto": "https"}, "https://proxy.test"),
    (None, "http://internal.test:8000", {"X-Forwarded-Host": "proxy.test"}, "http://proxy.test"),
    ("https://public.test/", "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test", "X-Forwarded-Proto": "http"}, "https://public.test"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test:8443, internal.local", "X-Forwarded-Proto": "https, http"}, "https://proxy.test:8443"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "[::1]:8443, internal.local", "X-Forwarded-Proto": "https, http"}, "https://[::1]:8443"),
    (None, "https://internal.test:8443",
     {"X-Forwarded-Host": "evil.test/path", "X-Forwarded-Proto": "javascript"}, "https://internal.test:8443"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "user@evil.test", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "evil.test?a=1", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "evil.test#frag", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "evil.test:99999", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    pytest.param(None, "http://internal.test:8000",
                 {"X-Forwarded-Host": "[::1]:" + "9" * 5000, "X-Forwarded-Proto": "https"},
                 "https://internal.test:8000", id="oversized-port"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "intranet", "X-Forwarded-Proto": "https"}, "https://intranet"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "192.0.2.10:8443", "X-Forwarded-Proto": "https"}, "https://192.0.2.10:8443"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "[2001:db8::1]:8443", "X-Forwarded-Proto": "https"}, "https://[2001:db8::1]:8443"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "[::1", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "[::1]extra", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "[not-ipv6]", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test:", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "[::1]:", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test:0", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test:+80", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test:8_0", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "a..b", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": ".proxy.test", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test..", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "bad!host", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test;evil", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "http://internal.test:8000",
     {"X-Forwarded-Host": "proxy.test\t", "X-Forwarded-Proto": "https"}, "https://internal.test:8000"),
    (None, "https://internal.test:8443",
     {"X-Forwarded-Host": "proxy.test", "X-Forwarded-Proto": "javascript"}, "https://proxy.test"),
])
async def test_public_origin_is_fixed_through_setup_authorize_and_exchange(
    client, monkeypatch, public_base, request_base, forwarded, expected_base,
):
    from urllib.parse import parse_qs, urlsplit

    import httpx

    from server.config import Settings, settings

    configured = Settings(_env_file=None, public_base_url=public_base)
    monkeypatch.setattr(settings, "public_base_url", configured.public_base_url)
    client.base_url = request_base
    client.headers.update(forwarded)
    await _create_custom(client)
    expected = expected_base + "/api/connectors/oauth/callback"
    setup = await _configure(client, "linear")
    assert setup["redirect_uri"] == expected
    displayed = await client.get("/api/connectors/linear/oauth-client")
    assert displayed.status_code == 200 and displayed.json()["redirect_uri"] == expected

    started = await _start(client, "linear")
    assert started.status_code == 201, started.text
    login_id = started.json()["login_id"]
    authorize = parse_qs(urlsplit(started.json()["authorize_url"]).query)
    assert authorize["redirect_uri"] == [expected]
    exchanges = []

    def provider(request):
        assert request.url == "https://provider.test/token"
        fields = parse_qs(request.content.decode())
        exchanges.append(fields)
        return httpx.Response(200, json={"access_token": "origin-access", "scope": "read"})

    actual_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: actual_client(
        **kwargs, transport=httpx.MockTransport(provider)))
    # A callback may arrive through another host or after configuration changes.
    # Its original login must retain the URI that was sent to authorize.
    monkeypatch.setattr(settings, "public_base_url", "https://changed.test")
    page = await client.get("http://callback-internal.test/api/connectors/oauth/callback", params={
        "code": "original", "state": authorize["state"][0],
    }, headers={"X-Forwarded-Host": "callback-proxy.test", "X-Forwarded-Proto": "http"})
    assert "Connected" in page.text
    assert len(exchanges) == 1 and exchanges[0]["redirect_uri"] == [expected]
    receipt = (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()
    assert receipt["status"] == "success"
    installations = (await client.get("/api/connectors")).json()
    assert [row["id"] for row in installations] == [receipt["installation_id"]]
    owner = (await client.get("/api/auth/identity")).json()["user_id"]
    token = await connectors_mod._require_manager().get_access_token(receipt["installation_id"], owner)
    assert token["access_token"] == "origin-access"


@pytest.mark.parametrize("stage", ["exchange", "identity"])
@pytest.mark.parametrize("recreate", [False, True])
async def test_deleted_custom_definition_rejects_original_callback(client, monkeypatch, stage, recreate):
    from server.connectors.custom import CustomConnector, GenericOAuthProvider

    await _create_custom(client)
    started = await _start(client, "linear")
    assert started.status_code == 201
    login_id = started.json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def exchange(self, **kwargs):
        if stage == "exchange":
            entered.set()
            await release.wait()
        return OAuthTokenSet("old-access", "old-refresh", time.time() + 3600)

    async def identity(self, token_set):
        if stage == "identity":
            entered.set()
            await release.wait()
        return "", "Original connection"

    monkeypatch.setattr(GenericOAuthProvider, "exchange_code", exchange)
    monkeypatch.setattr(CustomConnector, "fetch_external_identity", identity)
    callback = asyncio.create_task(client.get("/api/connectors/oauth/callback", params={
        "code": "original", "state": f"{login_id}:{login.state}",
    }))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (await client.delete("/api/connectors/custom/linear")).status_code == 204
        if recreate:
            await _create_custom(client)
        release.set()
        page = await asyncio.wait_for(callback, 3)
        assert "Connection failed" in page.text
        status = await client.get(f"/api/connectors/oauth/status/{login_id}")
        assert status.json()["status"] == "error" and status.json()["installation_id"] is None
        assert (await client.get("/api/connectors")).json() == []
        db = connectors_mod._require_manager().db
        async with db.transaction(write=False) as tx:
            assert await tx.fetch_one("SELECT COUNT(*) FROM connector_installation_secrets") == (0,)
    finally:
        release.set()
        await asyncio.gather(callback, return_exceptions=True)


async def test_pending_login_keeps_definition_from_before_client_configuration_read(client, monkeypatch):
    from server.connectors.custom import GenericOAuthProvider

    await _create_custom(client)
    db = connectors_mod._require_manager().db
    execute, commit = db.conn.execute, db.conn.commit
    entered, release = asyncio.Event(), asyncio.Event()
    reading_client = False

    async def gated_execute(sql, parameters=()):
        nonlocal reading_client
        cursor = await execute(sql, parameters)
        if "FROM connector_oauth_clients WHERE kind = ?" in sql and not entered.is_set():
            reading_client = True
        return cursor

    async def gated_commit():
        if reading_client and not entered.is_set():
            entered.set()
            await release.wait()
        await commit()

    async def exchange(self, **kwargs):
        return OAuthTokenSet("old-access", "old-refresh", time.time() + 3600)

    monkeypatch.setattr(GenericOAuthProvider, "exchange_code", exchange)
    with monkeypatch.context() as patch:
        patch.setattr(db.conn, "execute", gated_execute)
        patch.setattr(db.conn, "commit", gated_commit)
        starting = asyncio.create_task(_start(client, "linear"))
        deleting = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            deleting = asyncio.create_task(client.delete("/api/connectors/custom/linear"))
            await asyncio.sleep(0)
            release.set()
            started, deleted = await asyncio.gather(starting, deleting)
            assert started.status_code == 201 and deleted.status_code == 204
        finally:
            release.set()
            await asyncio.gather(starting, *([deleting] if deleting else []), return_exceptions=True)
    await _create_custom(client)
    login_id = started.json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    page = await client.get("/api/connectors/oauth/callback", params={"code": "old", "state": f"{login_id}:{login.state}"})
    assert "Connection failed" in page.text
    assert (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()["status"] == "error"
    assert (await client.get("/api/connectors")).json() == []


async def test_old_callback_cannot_send_rebuilt_client_credentials_to_original_endpoint(client, monkeypatch):
    from server.connectors.custom import GenericOAuthProvider

    await _create_custom(client)
    started = await _start(client, "linear")
    login_id = started.json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    assert (await client.delete("/api/connectors/custom/linear")).status_code == 204
    await _create_custom(client, token_url="https://replacement.test/token", client_id="replacement-id", client_secret="replacement-secret")
    calls = []

    async def exchange(self, **kwargs):
        calls.append((self.token_url, kwargs["client_id"], kwargs["client_secret"]))
        return OAuthTokenSet("old-access", "old-refresh", time.time() + 3600)

    monkeypatch.setattr(GenericOAuthProvider, "exchange_code", exchange)
    page = await client.get("/api/connectors/oauth/callback", params={"code": "old", "state": f"{login_id}:{login.state}"})
    assert "Connection failed" in page.text
    assert calls == [], "A rejected old login must never send the replacement's secret to its old endpoint"


async def _install(client, code="abc"):
    """Configure the OAuth client, then run the full OAuth flow."""
    await _configure(client)
    r = await _start(client)
    assert r.status_code == 201, r.text
    login_id = r.json()["login_id"]
    raw_state = connectors_mod._require_manager().logins.get(login_id).state
    cb = await client.get(
        "/api/connectors/oauth/callback",
        params={"code": code, "state": f"{login_id}:{raw_state}"},
    )
    assert cb.status_code == 200
    insts = (await client.get("/api/connectors", headers=client.headers)).json()
    return insts[-1], login_id


async def test_two_first_oauth_callbacks_commit_one_installation_and_both_succeed(client, monkeypatch):
    await _configure(client)
    started = [await _start(client) for _ in range(2)]
    login_ids = [response.json()["login_id"] for response in started]
    logins = [connectors_mod._require_manager().logins.get(login_id) for login_id in login_ids]
    both = asyncio.Event()
    calls = 0

    async def identity(connector, token_set):
        nonlocal calls
        calls += 1
        if calls == 2:
            both.set()
        await both.wait()
        return "same-provider-account", "Shared account"

    monkeypatch.setattr(FakeConnector, "fetch_external_identity", identity)
    pages = await asyncio.wait_for(asyncio.gather(*(
        client.get("/api/connectors/oauth/callback", params={"code": str(index), "state": f"{login_ids[index]}:{login.state}"})
        for index, login in enumerate(logins)
    )), 3)
    assert all(page.status_code == 200 and "is connected" in page.text for page in pages)
    statuses = [(await client.get(f"/api/connectors/oauth/status/{login_id}")).json() for login_id in login_ids]
    assert all(status["status"] == "success" for status in statuses)
    assert statuses[0]["installation_id"] == statuses[1]["installation_id"]
    installations = (await client.get("/api/connectors")).json()
    assert len(installations) == 1
    assert installations[0]["id"] == statuses[0]["installation_id"]
    assert "secret_encrypted" not in installations[0] and "access_token" not in installations[0]


async def _new_agent(client, name="Researcher"):
    r = await client.post("/api/agents", json={"name": name}, headers=client.headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_oauth_callback_redacts_external_errors_and_pending_secrets(client):
    class Page(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.scripts = 0
            self.text = []

        def handle_starttag(self, tag, attrs):
            if tag == "script":
                self.scripts += 1

        def handle_data(self, data):
            self.text.append(data)

    await _configure(client)
    started = await _start(client)
    login_id = started.json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    state = login.state
    payload = f'</p><script>alert(1)</script>{state} private-token private-code'
    response = await client.get("/api/connectors/oauth/callback", params={
        "state": f"{login_id}:{state}", "error": payload,
    }, headers={"Authorization": ""})
    assert response.status_code == 200
    page = Page()
    page.feed(response.text)
    assert page.scripts == 1  # only the fixed window.close script
    status = (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()
    assert status["status"] == "error"
    assert "authorization was not completed" in status["message"]
    assert status["message"] in "".join(page.text)
    for secret in (state, login.verifier, "private-token", "private-code"):
        assert secret not in response.text + repr(status) + repr(login)
    # Invalid state must still be refused before accepting provider errors.
    rejected = await client.get("/api/connectors/oauth/callback", params={"state": "invalid", "error": payload})
    assert payload not in rejected.text


async def test_oauth_callback_non_ascii_state_returns_mismatch_page_and_preserves_login(client):
    await _configure(client)
    started = await _start(client)
    login_id = started.json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    bad = await client.get("/api/connectors/oauth/callback", params={"code": "abc", "state": f"{login_id}:\u00e9"})
    assert bad.status_code == 200
    assert "state mismatch" in bad.text
    assert login.status.value == "pending"
    good = await client.get("/api/connectors/oauth/callback", params={"code": "abc", "state": f"{login_id}:{login.state}"})
    assert good.status_code == 200
    assert "Connected" in good.text
    replay = await client.get("/api/connectors/oauth/callback", params={"code": "abc", "state": f"{login_id}:{login.state}"})
    assert "already been consumed" in replay.text


async def test_custom_http_mcp_uses_each_owned_installations_definition_concurrently(client, monkeypatch):
    import json

    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from server.config import settings
    from server.connectors.base import ConnectorInstallation
    from server.harness.assembly import select_mcp_servers
    from server.mcp_identity import mint
    from tests.callback_api import start_callback_api

    manager = connectors_mod._require_manager()
    owner = (await manager.db.get_system_agent())["user_id"]
    other, _ = await create_account(manager.db, username="other-connector-owner")
    agent = await manager.db.get_system_agent(owner)
    expected = []
    installations = []
    for kind, host in [("custom-a", "a"), ("custom-b", "b")]:
        base = f"https://{host}.example.invalid/v1"
        await manager.create_custom_connector(
            kind=kind, display_name=kind, authorize_url="https://oauth.invalid/auth",
            token_url="https://oauth.invalid/token", scopes=[], pkce=True,
            api_base=base, client_id="id", client_secret="secret",
        )
        installation = await manager.complete_install(
            kind=kind, token_set=OAuthTokenSet(f"token-{host}", None, 0), user_id=owner,
        )
        await manager.set_agent_connector(agent["id"], installation["id"], True, owner)
        installations.append(installation)
        expected.append((f"{base}/items", f"Bearer token-{host}"))

    destinations = []

    send = httpx.AsyncHTTPTransport.handle_async_request

    async def upstream(transport, request):
        if request.url.host in {"a.example.invalid", "b.example.invalid"}:
            destinations.append((str(request.url), request.headers["Authorization"]))
            return httpx.Response(200, json={"ok": True}, request=request)
        return await send(transport, request)

    monkeypatch.delenv("OCTOPUS_CONNECTOR_API_BASE", raising=False)
    monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "wrong-process-installation")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    api = await start_callback_api(
        connectors_mod.router, readiness_token=mint("readiness", user_id=owner),
    )
    monkeypatch.setattr(settings, "port", api.port)

    async def call(entry, *, check_encoding=False):
        http_client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {entry.credential}"}, timeout=10,
        )
        async with streamable_http_client(
            f"http://127.0.0.1:{api.port}/mcp/custom/mcp", http_client=http_client,
        ) as (read, write, session_id):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                result = await session.call_tool("request", {"method": "GET", "path": "/items"})
                if check_encoding:
                    # The SDK client cannot emit a lone surrogate. Send its JSON
                    # escape on the same initialized HTTP transport.
                    response = await http_client.post(entry.url, headers={
                        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                        "mcp-session-id": session_id(), "mcp-protocol-version": initialized.protocolVersion,
                    }, content=json.dumps({
                        "jsonrpc": "2.0", "id": 42, "method": "tools/call",
                        "params": {"name": "request", "arguments": {
                            "method": "POST", "path": "/items", "body": {"key": "\ud800"},
                        }},
                    }))
                    assert response.status_code == 200
                    assert "Invalid UTF-8" in response.text and "not sent" in response.text
                return result.content[0].text

    try:
        async with connector_run(manager.db, agent) as entries:
            outputs = await asyncio.gather(*(call(entry, check_encoding=i == 0) for i, entry in enumerate(entries)))
        assert all('"ok": true' in output for output in outputs)
        assert sorted(destinations) == sorted(expected)
        # Standalone diagnostics cannot read a token or contact its provider
        # even with an owned account and an installation claim.
        stolen = select_mcp_servers([], [(await manager.get(installations[0]["kind"]), ConnectorInstallation(
            id=installations[0]["id"], kind=installations[0]["kind"], label="other",
        ))], {}, "other-session", other["id"]).entries[0]
        assert "requires an active Run" in await call(stolen)
        assert len(destinations) == 2
    finally:
        await api.stop()


# --- auth + catalog --------------------------------------------------------


async def test_runtime_bearer_cannot_manage_its_own_account(client):
    from server.mcp_identity import mint

    agent = (await client.get("/api/agents")).json()[0]
    owner = (await client.get("/api/auth/identity")).json()["user_id"]
    headers = {"Authorization": f"Bearer {mint('session', user_id=owner)}"}
    for path in (
        "agents", "credentials", "notifiers", "applications", "backends", "auth/identity",
        "connectors", "connectors/catalog", "connectors/fakekind/oauth-client",
        f"agents/{agent['id']}/connectors", "sessions", "schedules", f"agents/{agent['id']}/schedules",
        "sessions/session/files/meta?path=a", "sessions/session/attachments/a",
    ):
        response = await client.get(f"/api/{path}", headers=headers)
        assert response.status_code == 401, (path, response.status_code)
    denied = await client.post("/api/connectors/oauth/start", json={"kind": "fakekind"}, headers=headers)
    assert denied.status_code == 401


@pytest.mark.asyncio
async def test_requires_auth(client):
    client.headers.clear()
    assert (await client.get("/api/connectors")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_catalog_lists_registered_kinds(client):
    cat = {
        c["kind"]: c
        for c in (await client.get("/api/connectors/catalog", headers=client.headers)).json()
    }
    assert cat["fakekind"]["display_name"] == "Fake"
    assert cat["fakekind"]["available"] is False  # not configured yet


# --- in-app OAuth client config -------------------------------------------


async def _reject_cookie_write(client, method, path, payload=None):
    request = client.build_request(method, path, json=payload)
    bearer = request.headers.pop("Authorization").removeprefix("Bearer ")
    request.headers["Cookie"] = f"octopus_app_token={bearer}"
    assert (await client.send(request)).status_code == 401


@pytest.mark.asyncio
async def test_oauth_client_set_get_delete(client):
    g = await client.get("/api/connectors/fakekind/oauth-client", headers=client.headers)
    assert g.status_code == 200
    assert g.json()["configured"] is False
    assert g.json()["redirect_uri"].endswith("/api/connectors/oauth/callback")
    assert "client_secret" not in g.json()  # secret never returned

    path = "/api/connectors/fakekind/oauth-client"
    await _reject_cookie_write(client, "PUT", path, {"client_id": "cid", "client_secret": "csec"})
    assert (await client.get(path)).json() == g.json()
    p = await _configure(client)
    assert p["configured"] is True and p["client_id"] == "cid" and p["source"] == "db"

    # Catalog availability flips on.
    cat = {
        c["kind"]: c
        for c in (await client.get("/api/connectors/catalog", headers=client.headers)).json()
    }
    assert cat["fakekind"]["available"] is True

    await _reject_cookie_write(client, "DELETE", path)
    assert (await client.get(path)).json()["client_id"] == "cid"
    d = await client.delete(
        "/api/connectors/fakekind/oauth-client", headers=client.headers
    )
    assert d.status_code == 204
    g2 = await client.get("/api/connectors/fakekind/oauth-client", headers=client.headers)
    assert g2.json()["configured"] is False

    # Unknown kind.
    assert (
        await client.get("/api/connectors/ghost/oauth-client", headers=client.headers)
    ).status_code == 404


@pytest.mark.parametrize("bad_host", [
    pytest.param("proxy.test:" + "9" * 5000, id="oversized-port"),
    "[::1",
    "evil.test:0",
    "evil.test:",
    "evil.test/path",
    "evil.test\t",
    "a..b",
])
async def test_invalid_request_host_returns_400_without_writing_or_starting_oauth(client, bad_host):
    from starlette.datastructures import Headers
    from starlette.requests import Request

    await _configure(client)
    # Direct resolver check covers CRLF / raw headers that httpx refuses to send.
    raw_headers = Headers({"host": "evil.test\r\n" if bad_host == "evil.test\t" else bad_host}).raw
    raw_req = Request({"type": "http", "scheme": "http", "path": "/", "headers": raw_headers})
    with pytest.raises(connector_manager_mod.ConnectorError):
        connectors_mod._public_base(raw_req)

    # HTTP routes reject bad Host before reading/writing OAuth config or creating a login.
    bad_headers = {**client.headers, "Host": bad_host}
    g = await client.get("/api/connectors/fakekind/oauth-client", headers=bad_headers)
    assert g.status_code == 400, (bad_host, g.status_code, g.text)
    assert bad_host.strip() not in g.text

    p = await client.put(
        "/api/connectors/fakekind/oauth-client",
        json={"client_id": "overwritten", "client_secret": "overwritten-sec"},
        headers=bad_headers,
    )
    assert p.status_code == 400, (bad_host, p.status_code, p.text)
    after = await client.get("/api/connectors/fakekind/oauth-client", headers=client.headers)
    assert after.status_code == 200
    assert after.json()["client_id"] == "cid"

    pending_before = dict(connectors_mod._require_manager().logins._pending)
    s = await client.post("/api/connectors/oauth/start", json={"kind": "fakekind"}, headers=bad_headers)
    assert s.status_code == 400, (bad_host, s.status_code, s.text)
    assert connectors_mod._require_manager().logins._pending == pending_before


# --- custom connectors -----------------------------------------------------


@pytest.mark.asyncio
async def test_create_and_delete_custom_connector(client):
    payload = {
        "kind": "linear",
        "display_name": "Linear",
        "authorize_url": "https://l/auth",
        "token_url": "https://l/tok",
        "scopes": ["read"],
        "pkce": True,
        "api_base": "https://api.linear.app",
        "client_id": "cid",
        "client_secret": "csec",
    }
    await _reject_cookie_write(client, "POST", "/api/connectors/custom", payload)
    assert all(row["kind"] != "linear" for row in (await client.get("/api/connectors/catalog")).json())
    r = await client.post("/api/connectors/custom", json=payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kind"] == "linear" and body["custom"] is True
    assert body["available"] is True  # creds set during create

    cat = {
        c["kind"]: c
        for c in (await client.get("/api/connectors/catalog", headers=client.headers)).json()
    }
    await _reject_cookie_write(client, "DELETE", "/api/connectors/custom/linear")
    assert cat["linear"] in (await client.get("/api/connectors/catalog")).json()
    assert cat["linear"]["custom"] is True

    assert (
        await client.delete("/api/connectors/custom/linear", headers=client.headers)
    ).status_code == 204
    cat = {
        c["kind"]: c
        for c in (await client.get("/api/connectors/catalog", headers=client.headers)).json()
    }
    assert "linear" not in cat
    assert (
        await client.delete("/api/connectors/custom/ghost", headers=client.headers)
    ).status_code == 404


# --- OAuth install flow ----------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_start_unknown_kind(client):
    assert (await _start(client, kind="ghost")).status_code == 404


@pytest.mark.asyncio
async def test_oauth_start_unconfigured_kind(client):
    # Registered but no OAuth client set → cannot start.
    assert (await _start(client)).status_code == 400


@pytest.mark.asyncio
async def test_oauth_flow_installs_and_reports_success(client):
    inst, login_id = await _install(client)
    assert inst["kind"] == "fakekind"
    assert inst["label"] == "me@example.com"
    assert inst["external_account_id"] == "ext-1"
    st = await client.get(
        f"/api/connectors/oauth/status/{login_id}", headers=client.headers
    )
    assert st.status_code == 200
    assert st.json()["status"] == "success"
    assert st.json()["installation_id"] == inst["id"]


async def test_reconnect_cannot_replace_selected_external_account_with_another(client, monkeypatch):
    async def identity(self, token_set):
        return token_set.access_token, "Account " + token_set.access_token

    monkeypatch.setattr(FakeConnector, "fetch_external_identity", identity)
    first, _ = await _install(client, "first")
    second, _ = await _install(client, "second")
    before = (await client.get("/api/connectors")).json()
    started = await _start(client, installation_id=first["id"])
    assert started.status_code == 201
    login_id = started.json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    page = await client.get("/api/connectors/oauth/callback", params={
        "code": "second", "state": f"{login_id}:{login.state}"})
    assert "Connection failed" in page.text
    status = (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()
    assert status["status"] == "error" and status["installation_id"] is None
    assert (await client.get("/api/connectors")).json() == before
    manager = connectors_mod._require_manager()
    owner = (await client.get("/api/auth/identity")).json()["user_id"]
    assert (await manager.get_access_token(first["id"], owner))["access_token"] == "at-first"
    assert (await manager.get_access_token(second["id"], owner))["access_token"] == "at-second"


@pytest.mark.parametrize("prior", ["cancelled", "expired", "consumed"])
async def test_oauth_callback_cannot_exchange_after_flow_closed(client, monkeypatch, prior):
    await _configure(client)
    started = await _start(client)
    login_id = started.json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    params = {"code": "abc", "state": f"{login_id}:{login.state}"}
    calls = []
    exchange = FakeProvider.exchange_code

    async def counted(provider, **kwargs):
        calls.append(kwargs["code"])
        return await exchange(provider, **kwargs)

    monkeypatch.setattr(FakeProvider, "exchange_code", counted)
    if prior == "cancelled":
        await client.post("/api/connectors/oauth/cancel", json={"login_id": login_id})
    elif prior == "expired":
        monkeypatch.setattr(connectors_mod._require_manager().logins, "_now", lambda: login.created_at + 901)
    else:
        await client.get("/api/connectors/oauth/callback", params=params)
    before = len(calls)
    await client.get("/api/connectors/oauth/callback", params=params)
    assert len(calls) == before
    rows = (await client.get("/api/connectors")).json()
    assert len(rows) == (1 if prior == "consumed" else 0)


@pytest.mark.parametrize("stage", ["exchange", "identity", "commit", "commit_disconnected", "commit_rollback"])
async def test_oauth_cancel_and_binding_choose_one_result(client, monkeypatch, stage):
    await _configure(client)
    login_id = (await _start(client)).json()["login_id"]
    logins = connectors_mod._require_manager().logins
    login = logins.get(login_id)
    cancelling = asyncio.Event()
    cancel_login = logins.cancel

    async def observe_cancel(lid):
        cancelling.set()
        return await cancel_login(lid)

    monkeypatch.setattr(logins, "cancel", observe_cancel)
    entered, release = asyncio.Event(), asyncio.Event()
    if stage == "exchange":
        host, name = FakeProvider, "exchange_code"
    elif stage == "identity":
        host, name = FakeConnector, "fetch_external_identity"
    else:
        host, name = connectors_mod._require_manager().db, "authorize_connector_installation"
    if stage == "commit_rollback":
        async with host.transaction(write=True) as tx:
            await tx.execute("CREATE TRIGGER refuse_install BEFORE INSERT ON connector_installations "
                             "BEGIN SELECT RAISE(ABORT, 'rejected'); END")
    original = getattr(host, name)

    async def held(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(host, name, held)
    callback = asyncio.create_task(client.get("/api/connectors/oauth/callback", params={
        "code": "abc", "state": f"{login_id}:{login.state}",
    }))
    cancel = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        cancel = asyncio.create_task(client.post("/api/connectors/oauth/cancel", json={"login_id": login_id}))
        if stage.startswith("commit"):
            if stage == "commit_disconnected":
                callback.cancel()
            await asyncio.wait_for(cancelling.wait(), 2)
            assert not cancel.done(), "Cancellation cannot precede the binding commit acknowledgment"
        else:
            response = await asyncio.wait_for(cancel, 2)
            assert response.status_code == 200 and response.json()["status"] == "cancelled"
        release.set()
        pages = await asyncio.wait_for(asyncio.gather(callback, return_exceptions=True), 3)
        response = await cancel
        expected = "success" if stage.startswith("commit") else "cancelled"
        if stage == "commit_rollback":
            expected = "error"
        assert response.json()["status"] == expected
        assert (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()["status"] == expected
        assert len((await client.get("/api/connectors")).json()) == (1 if expected == "success" else 0)
        if stage == "commit_disconnected":
            assert isinstance(pages[0], asyncio.CancelledError)
        else:
            assert ("is connected" in pages[0].text) is (stage == "commit")
    finally:
        release.set()
        await asyncio.gather(callback, *([cancel] if cancel else []), return_exceptions=True)


async def test_claimed_callback_crosses_ttl_and_concurrent_repeat_never_exchanges(client, monkeypatch):
    await _configure(client)
    login_id = (await _start(client)).json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    params = {"code": "abc", "state": f"{login_id}:{login.state}"}
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    exchange = FakeProvider.exchange_code

    async def held(provider, **kwargs):
        calls.append(kwargs["code"])
        entered.set()
        await release.wait()
        return await exchange(provider, **kwargs)

    monkeypatch.setattr(FakeProvider, "exchange_code", held)
    callback = asyncio.create_task(client.get("/api/connectors/oauth/callback", params=params))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        monkeypatch.setattr(connectors_mod._require_manager().logins, "_now", lambda: login.created_at + 901)
        await _start(client)  # GC must not retire a timely claimed callback.
        duplicate = await asyncio.wait_for(client.get("/api/connectors/oauth/callback", params=params), 2)
        assert "processing" in duplicate.text
        release.set()
        assert "is connected" in (await callback).text
        assert calls == ["abc"]
        assert (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()["status"] == "success"
    finally:
        release.set()
        await callback


async def test_oauth_binding_rechecks_account_inside_persistence(client, monkeypatch):
    await _configure(client)
    login_id = (await _start(client)).json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    manager = connectors_mod._require_manager()
    persist = manager.db.authorize_connector_installation

    async def revoke_before_commit(**kwargs):
        await manager.db.update_user_field(login.user_id, disabled_at="2026-10-27T00:00:00Z")
        return await persist(**kwargs)

    monkeypatch.setattr(manager.db, "authorize_connector_installation", revoke_before_commit)
    await client.get("/api/connectors/oauth/callback", params={"code": "abc", "state": f"{login_id}:{login.state}"})
    assert await manager.list_installations(user_id=login.user_id) == []
    assert login.status.value == "error"


@pytest.mark.parametrize("revoke_at", ["before_callback", "after_exchange"])
async def test_revoked_oauth_account_cannot_start_next_remote_operation(client, monkeypatch, revoke_at):
    await _configure(client)
    login_id = (await _start(client)).json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    manager = connectors_mod._require_manager()
    exchanges, identities = [], []
    exchange = FakeProvider.exchange_code
    identity = FakeConnector.fetch_external_identity

    async def revoke():
        await manager.db.update_user_field(login.user_id, disabled_at="2026-10-27T00:00:00Z")

    async def counted_exchange(provider, **kwargs):
        exchanges.append(kwargs["code"])
        token_set = await exchange(provider, **kwargs)
        if revoke_at == "after_exchange":
            await revoke()
        return token_set

    async def counted_identity(connector, token_set):
        identities.append(token_set.access_token)
        return await identity(connector, token_set)

    monkeypatch.setattr(FakeProvider, "exchange_code", counted_exchange)
    monkeypatch.setattr(FakeConnector, "fetch_external_identity", counted_identity)
    if revoke_at == "before_callback":
        await revoke()
    await client.get("/api/connectors/oauth/callback", params={
        "code": "abc", "state": f"{login_id}:{login.state}",
    })
    assert exchanges == ([] if revoke_at == "before_callback" else ["abc"])
    assert identities == []
    assert login.status.value == "error"
    assert await manager.list_installations(user_id=login.user_id) == []


@pytest.mark.parametrize("stage", ["exchange", "identity"])
@pytest.mark.parametrize("cancel_first", [False, True])
async def test_disconnected_callback_retains_claim_until_provider_returns(client, monkeypatch, stage, cancel_first):
    await _configure(client)
    login_id = (await _start(client)).json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    entered, release = asyncio.Event(), asyncio.Event()
    host, name = ((FakeProvider, "exchange_code") if stage == "exchange"
                  else (FakeConnector, "fetch_external_identity"))
    original = getattr(host, name)
    calls = []

    async def held(*args, **kwargs):
        calls.append(stage)
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(host, name, held)
    params = {"code": "abc", "state": f"{login_id}:{login.state}"}
    callback = asyncio.create_task(client.get("/api/connectors/oauth/callback", params=params))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if cancel_first:
            cancelled = await client.post("/api/connectors/oauth/cancel", json={"login_id": login_id})
            assert cancelled.json()["status"] == "cancelled"
        callback.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(callback, 2)
        manager = connectors_mod._require_manager()
        assert manager.drain_blockers()
        monkeypatch.setattr(connectors_mod._require_manager().logins, "_now", lambda: login.created_at + 901)
        assert (await _start(client)).status_code == 201
        assert connectors_mod._require_manager().logins.get(login_id) is login
        release.set()
        await asyncio.wait_for(manager.shutdown(), 2)
        assert not manager.drain_blockers()
        expected = "cancelled" if cancel_first else "success"
        assert (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()["status"] == expected
        assert len((await client.get("/api/connectors")).json()) == (0 if cancel_first else 1)
        await client.get("/api/connectors/oauth/callback", params=params)
        assert calls == [stage], "Interrupted callbacks remain consumed"
        assert login.finished_at is not None
    finally:
        release.set()
        callback.cancel()
        await asyncio.gather(callback, return_exceptions=True)


async def test_failed_callback_is_consumed_and_new_flow_can_connect(client, monkeypatch):
    await _configure(client)
    exchange = FakeProvider.exchange_code
    calls = []

    async def fail_once(provider, **kwargs):
        calls.append(kwargs["code"])
        if len(calls) == 1:
            raise ValueError("Remote exchange failed")
        return await exchange(provider, **kwargs)

    monkeypatch.setattr(FakeProvider, "exchange_code", fail_once)
    first = (await _start(client)).json()["login_id"]
    login = connectors_mod._require_manager().logins.get(first)
    params = {"code": "original", "state": f"{first}:{login.state}"}
    await client.get("/api/connectors/oauth/callback", params=params)
    await client.get("/api/connectors/oauth/callback", params=params)
    assert calls == ["original"] and login.status.value == "error"
    second = (await _start(client)).json()["login_id"]
    next_login = connectors_mod._require_manager().logins.get(second)
    await client.get("/api/connectors/oauth/callback", params={"code": "new", "state": f"{second}:{next_login.state}"})
    assert calls == ["original", "new"] and next_login.status.value == "success"
    assert len((await client.get("/api/connectors")).json()) == 1


@pytest.mark.asyncio
async def test_oauth_callback_rejects_bad_state(client):
    await _configure(client)
    r = await _start(client)
    login_id = r.json()["login_id"]
    cb = await client.get(
        "/api/connectors/oauth/callback",
        params={"code": "abc", "state": f"{login_id}:tampered"},
    )
    assert cb.status_code == 200  # HTML page either way
    assert "failed" in cb.text.lower()
    assert (await client.get("/api/connectors", headers=client.headers)).json() == []


@pytest.mark.asyncio
async def test_oauth_status_unknown_login(client):
    r = await client.get("/api/connectors/oauth/status/nope", headers=client.headers)
    assert r.status_code == 404


# --- installation management ----------------------------------------------


@pytest.mark.asyncio
async def test_patch_and_delete_installation(client):
    inst, _ = await _install(client)
    iid = inst["id"]
    p = await client.patch(
        f"/api/connectors/{iid}",
        json={"label": "Work", "enable_by_default": True},
        headers=client.headers,
    )
    assert p.status_code == 200
    assert p.json()["label"] == "Work"
    assert p.json()["enable_by_default"] is True

    assert (await client.delete(f"/api/connectors/{iid}", headers=client.headers)).status_code == 204
    assert (await client.delete(f"/api/connectors/{iid}", headers=client.headers)).status_code == 404


@pytest.mark.asyncio
async def test_internal_callbacks_refuse_account_and_unrelated_runtime_bearers(client):
    from server.deps import get_user_manager
    from server.mcp_identity import mint

    inst, _ = await _install(client, code="xyz")
    owner = (await client.get("/api/auth/identity")).json()["user_id"]
    iid = inst["id"]
    token = await connectors_mod._require_manager().get_access_token(iid, owner)
    pat = await get_user_manager().issue_token(owner, kind="pat")
    before = (await client.get("/api/connectors")).json()
    for headers in (
        client.headers,
        {"Authorization": f"Bearer {pat}"},
        {"Authorization": "Bearer " + mint("session", user_id=owner)},
        {"Authorization": "Bearer " + mint("diagnostic", iid, owner)},
    ):
        response = await client.get(f"/api/connectors/{iid}/token", headers=headers)
        assert response.status_code == 401 and "at-xyz" not in response.text
        rejected = await client.post(f"/api/connectors/{iid}/mark-needs-reconnect", headers=headers,
                                     json={"grant_stamp": token["grant_stamp"]})
        assert rejected.status_code == 401
    assert (await client.get("/api/connectors")).json() == before


@pytest.mark.asyncio
async def test_mark_needs_reconnect_route(client):
    inst, _ = await _install(client)
    from server.mcp_identity import connector_bearer

    manager = connectors_mod._require_manager()
    agent = await manager.db.get_system_agent()
    iid = inst["id"]
    await manager.set_agent_connector(agent["id"], iid, True, agent["user_id"])
    async with connector_run(manager.db, agent) as entries:
        with connector_entry(entries[0], "search"):
            read = {"Authorization": f"Bearer {connector_bearer('GET')}"}
            reject = {"Authorization": f"Bearer {connector_bearer('POST')}"}
        url = f"/api/connectors/{iid}"
        assert (await client.get(url + "/token", headers=reject)).status_code == 401
        assert (await client.get(url + "/token", headers={
            "Authorization": f"Bearer {entries[0].credential}",
        })).status_code == 401
        token = (await client.get(url + "/token", headers=read)).json()
        assert token["access_token"] == "at-abc"
        body = {"grant_stamp": token["grant_stamp"]}
        assert (await client.post(url + "/mark-needs-reconnect", json=body, headers=read)).status_code == 401
        r = await client.post(url + "/mark-needs-reconnect", json=body, headers=reject)
    assert r.status_code == 200 and r.json() == {"disposition": "applied"}
    rows = (await client.get("/api/connectors", headers=client.headers)).json()
    assert rows[0]["needs_reconnect"] is True
    assert rows[0]["last_refresh_error_code"] == "auth_rejected"


@pytest.mark.parametrize("loss", ["deleted", "null_dek", "empty_dek"])
async def test_token_route_maps_post_precheck_account_or_key_loss_to_404(
    client, monkeypatch, caplog, loss,
):
    from server.mcp_identity import connector_bearer
    from server.users import UserManager

    manager = connectors_mod._require_manager()
    await _configure(client)
    started = await _start(client)
    login_id = started.json()["login_id"]
    raw_state = connectors_mod._require_manager().logins.get(login_id).state
    expired_exchange = FakeProvider.exchange_code
    refreshes = 0

    async def short_exchange(self, **kwargs):
        return OAuthTokenSet("at-exp", "rt-exp", time.time() - 10, scopes=["s"])

    async def counted_refresh(self, **kwargs):
        nonlocal refreshes
        refreshes += 1
        return await expired_exchange(self, **kwargs)

    monkeypatch.setattr(FakeProvider, "exchange_code", short_exchange)
    monkeypatch.setattr(FakeProvider, "refresh", counted_refresh)
    cb = await client.get("/api/connectors/oauth/callback", params={"code": "abc", "state": f"{login_id}:{raw_state}"})
    assert cb.status_code == 200
    inst = (await client.get("/api/connectors")).json()[-1]
    iid = inst["id"]
    agent = await manager.db.get_system_agent()
    owner_row = await manager.db.get_user(agent["user_id"])
    owner_username = owner_row["username"]
    await manager.set_agent_connector(agent["id"], iid, True, agent["user_id"])

    real_data_key_for = UserManager.data_key_for

    async def lose_account_then_read(self, user_id):
        if loss == "deleted":
            async with self.db.transaction(write=True) as tx:
                await tx.execute("DELETE FROM users WHERE id = ?", (user_id,))
        else:
            value = None if loss == "null_dek" else ""
            async with self.db.transaction(write=True) as tx:
                await tx.execute("UPDATE users SET dek_wrapped = ? WHERE id = ?", (value, user_id))
        return await real_data_key_for(self, user_id)

    async with connector_run(manager.db, agent) as entries:
        with connector_entry(entries[0], "search"):
            read = {"Authorization": f"Bearer {connector_bearer('GET')}"}
        monkeypatch.setattr(UserManager, "data_key_for", lose_account_then_read)
        response = await client.get(f"/api/connectors/{iid}/token", headers=read)
    assert response.status_code == 404, response.text
    assert response.json() == {
        "detail": {
            "kind": "unavailable",
            "code": "account_unavailable",
            "message": "Account is unavailable",
        }
    }
    assert refreshes == 0
    assert owner_username not in response.text
    assert "has no data key" not in response.text
    assert "no such account" not in response.text
    assert owner_username not in caplog.text
    assert "has no data key" not in caplog.text
    if loss != "deleted":
        current = await manager.db.get_connector_installation(iid)
        assert current["needs_reconnect"] is False


# --- agent-scoped enablement ----------------------------------------------


def test_agent_connector_patch_schema_distinguishes_legacy_and_prepared_requests():
    schema = app.openapi()
    patch = schema["paths"]["/api/agents/{agent_id}/connectors/{installation_id}"]["patch"]
    body = patch["requestBody"]["content"]["application/json"]["schema"]
    request = Draft202012Validator({**body, "components": schema["components"]})
    prepared = {"operation_id": str(uuid4()), "intent_id": str(uuid4())}

    assert request.is_valid({"enabled": True, "legacy_metadata": {"ignored": True}})
    assert request.is_valid(prepared)
    assert not request.is_valid({**prepared, "enabled": True})
    assert not request.is_valid({"enabled": True, "operation_id": None})
    assert not request.is_valid({"operation_id": prepared["operation_id"]})


async def _reserve_binding(client, binding, enabled, *, intent_id=None):
    response = await client.post(f"{binding}/operations", json={
        "enabled": enabled, "intent_id": intent_id or str(uuid4()),
    })
    assert response.status_code == 200, response.text
    return response.json()


async def _apply_binding(client, binding, operation_id, intent_id):
    return await client.patch(binding, json={"operation_id": operation_id, "intent_id": intent_id})


async def test_retry_of_retired_agent_binding_intent_returns_original_receipt(client):
    installation, _ = await _install(client)
    agent_id = await _new_agent(client)
    selection = f"/api/agents/{agent_id}/connectors"
    binding = f"{selection}/{installation['id']}"
    intent_id = str(uuid4())
    original = await _reserve_binding(client, binding, True, intent_id=intent_id)
    assert (await client.patch(binding, json={"enabled": False})).status_code == 204
    retry = await _reserve_binding(client, binding, True, intent_id=intent_id)
    assert retry == {
        "operation_id": original["operation_id"], "reserved": False,
        "settlement": {"disposition": "retired", "enabled": False},
    }
    assert (await client.get(selection)).json() == {"installation_ids": [], "pending_operations": {}}


async def test_late_preparation_replays_original_receipt_after_opposite_binding_write(client):
    installation, _ = await _install(client)
    agent_id = await _new_agent(client)
    selection = f"/api/agents/{agent_id}/connectors"
    binding = f"{selection}/{installation['id']}"
    original_intent, reversal_intent = str(uuid4()), str(uuid4())
    original = await _reserve_binding(client, binding, True, intent_id=original_intent)
    assert (await _apply_binding(client, binding, original["operation_id"], original_intent)).status_code == 204
    reversal = await _reserve_binding(client, binding, False, intent_id=reversal_intent)
    assert (await _apply_binding(client, binding, reversal["operation_id"], reversal_intent)).status_code == 204
    retry = await _reserve_binding(client, binding, True, intent_id=original_intent)
    assert retry == {
        "operation_id": original["operation_id"], "reserved": False,
        "settlement": {"disposition": "applied", "enabled": False},
    }
    assert (await client.get(selection)).json() == {"installation_ids": [], "pending_operations": {}}


async def test_conflicting_agent_binding_intent_can_check_but_cannot_submit_another_intent(client):
    installation, _ = await _install(client)
    agent_id = await _new_agent(client)
    selection = f"/api/agents/{agent_id}/connectors"
    binding = f"{selection}/{installation['id']}"
    original_intent, other_intent = str(uuid4()), str(uuid4())
    original = await _reserve_binding(client, binding, True, intent_id=original_intent)
    operation_id = original["operation_id"]
    changed_intent = await client.post(f"{binding}/operations", json={"enabled": False, "intent_id": original_intent})
    assert changed_intent.status_code == 400
    assert await _reserve_binding(client, binding, False, intent_id=other_intent) == {
        "operation_id": operation_id, "reserved": False,
    }
    assert (await client.patch(binding, json={"operation_id": operation_id})).status_code == 422
    assert (await _apply_binding(client, binding, operation_id, other_intent)).status_code == 409
    assert (await client.get(selection)).json() == {
        "installation_ids": [], "pending_operations": {installation["id"]: operation_id},
    }
    receipt = await client.post(f"{binding}/operations/{operation_id}/settle")
    assert receipt.json() == {"disposition": "retired", "enabled": False}


async def test_agent_binding_settlement_retires_a_delayed_write_before_reversal(client):
    installation, _ = await _install(client)
    agent_id = await _new_agent(client)
    selection = f"/api/agents/{agent_id}/connectors"
    binding = f"{selection}/{installation['id']}"

    async def reserve(enabled, intent_id):
        reservation = await _reserve_binding(client, binding, enabled, intent_id=intent_id)
        assert reservation["reserved"] is True
        return reservation["operation_id"]

    original_intent, reversal_intent = str(uuid4()), str(uuid4())
    original = await reserve(True, original_intent)
    release = asyncio.Event()

    async def delayed_write():
        await release.wait()
        return await _apply_binding(client, binding, original, original_intent)

    delayed = asyncio.create_task(delayed_write())
    try:
        observed = (await client.get(selection)).json()
        assert observed["installation_ids"] == []
        assert observed["pending_operations"] == {installation["id"]: original}
        receipt = await client.post(f"{binding}/operations/{original}/settle")
        assert receipt.json() == {"disposition": "retired", "enabled": False}
        reversal = await reserve(False, reversal_intent)
        assert (await _apply_binding(client, binding, reversal, reversal_intent)).status_code == 204
    finally:
        release.set()
        late = await delayed

    assert late.status_code == 409
    assert (await client.get(selection)).json() == {"installation_ids": [], "pending_operations": {}}


async def test_agent_binding_settlement_keeps_the_receipt_when_commit_waiter_is_cancelled(client, monkeypatch):
    installation, _ = await _install(client)
    agent_id = await _new_agent(client)
    binding = f"/api/agents/{agent_id}/connectors/{installation['id']}"
    intent_id = str(uuid4())
    operation_id = (await _reserve_binding(client, binding, True, intent_id=intent_id))["operation_id"]

    db = connectors_mod._require_manager().db
    commit = db.conn.commit
    committed, deliver = asyncio.Event(), asyncio.Event()

    async def hold_write_commit():
        await commit()
        if await db.conn.execute_fetchall(
            "SELECT 1 FROM agent_connectors WHERE agent_id = ? AND installation_id = ?",
            (agent_id, installation["id"]),
        ):
            committed.set()
            await deliver.wait()

    with monkeypatch.context() as patch:
        patch.setattr(db.conn, "commit", hold_write_commit)
        pending = asyncio.create_task(_apply_binding(client, binding, operation_id, intent_id))
        try:
            await asyncio.wait_for(committed.wait(), 5)
        finally:
            pending.cancel()
            deliver.set()
            with pytest.raises(asyncio.CancelledError):
                await pending

    check = f"{binding}/operations/{operation_id}/settle"
    assert (await client.post(check)).json() == {"disposition": "applied", "enabled": True}
    assert (await client.patch(binding, json={"enabled": False})).status_code == 204
    assert (await _apply_binding(client, binding, operation_id, intent_id)).status_code == 204
    assert (await client.post(check)).json() == {"disposition": "applied", "enabled": False}


@pytest.mark.parametrize("retirement", ["patch", "put", "new_manager"])
async def test_agent_binding_reservation_survives_late_prepare_and_retires_at_the_writer_boundary(client, retirement):
    installation, _ = await _install(client)
    agent_id = await _new_agent(client)
    selection = f"/api/agents/{agent_id}/connectors"
    binding = f"{selection}/{installation['id']}"
    intent_id = str(uuid4())
    first = await _reserve_binding(client, binding, True, intent_id=intent_id)
    operation_id = first["operation_id"]
    assert first["reserved"] is True
    assert await _reserve_binding(client, binding, True, intent_id=intent_id) == first
    assert await _reserve_binding(client, binding, False) == {"operation_id": operation_id, "reserved": False}
    assert (await client.patch(binding, json={
        "operation_id": operation_id, "intent_id": intent_id, "enabled": True,
    })).status_code == 422

    if retirement == "patch":
        assert (await client.patch(binding, json={"enabled": False})).status_code == 204
    elif retirement == "put":
        assert (await client.put(selection, json={"installation_ids": []})).status_code == 200
    else:
        connectors_mod.set_manager(ConnectorManager(connectors_mod._require_manager().db))
    assert (await _apply_binding(client, binding, operation_id, intent_id)).status_code == 409
    assert (await client.post(f"{binding}/operations/{operation_id}/settle")).json() == {
        "disposition": "unavailable" if retirement == "new_manager" else "retired", "enabled": False,
    }


async def test_agent_binding_receipts_are_scoped_to_the_original_account_agent_and_installation(client):
    installation, _ = await _install(client)
    agent_id = await _new_agent(client)
    other_agent_id = await _new_agent(client, "Second Agent")
    binding = f"/api/agents/{agent_id}/connectors/{installation['id']}"
    intent_id = str(uuid4())
    operation_id = (await _reserve_binding(client, binding, True, intent_id=intent_id))["operation_id"]
    check = f"{binding}/operations/{operation_id}/settle"

    db = connectors_mod._require_manager().db
    _, other_bearer = await create_account(db, username="another")
    assert (await client.post(check, headers={"Authorization": f"Bearer {other_bearer}"})).status_code == 404
    assert (await client.post(check.replace(agent_id, other_agent_id))).json() == {
        "disposition": "unavailable", "enabled": False,
    }
    assert (await client.post(check.replace(installation["id"], "different"))).status_code == 404
    assert (await _apply_binding(client, binding, operation_id, intent_id)).status_code == 204
    assert (await client.post(check)).json() == {"disposition": "applied", "enabled": True}


@pytest.mark.parametrize("applied", [False, True])
async def test_agent_binding_expired_operation_id_cannot_be_used(client, monkeypatch, applied):
    if not applied:
        monkeypatch.setattr(connector_manager_mod, "_BINDING_OPERATION_SECONDS", 0)
    installation, _ = await _install(client)
    agent_id = await _new_agent(client)
    selection = f"/api/agents/{agent_id}/connectors"
    binding = f"{selection}/{installation['id']}"
    intent_id = str(uuid4())
    operation_id = (await _reserve_binding(client, binding, True, intent_id=intent_id))["operation_id"]
    if applied:
        monkeypatch.setattr(connector_manager_mod, "_BINDING_OPERATION_SECONDS", 0)
        assert (await _apply_binding(client, binding, operation_id, intent_id)).status_code == 204
    assert (await client.get(selection)).json() == {
        "installation_ids": [installation["id"]] if applied else [], "pending_operations": {},
    }
    assert (await _apply_binding(client, binding, operation_id, intent_id)).status_code == 409
    assert (await client.post(f"{binding}/operations/{operation_id}/settle")).json() == {
        "disposition": "unavailable", "enabled": applied,
    }


@pytest.mark.asyncio
async def test_agent_enable_disable_and_replace(client):
    inst, _ = await _install(client)
    agent_id = await _new_agent(client)

    g = await client.get(f"/api/agents/{agent_id}/connectors", headers=client.headers)
    assert g.json()["installation_ids"] == []

    t = await client.patch(
        f"/api/agents/{agent_id}/connectors/{inst['id']}",
        json={"enabled": True, "legacy_metadata": {"ignored": True}},
        headers=client.headers,
    )
    assert t.status_code == 204
    g = await client.get(f"/api/agents/{agent_id}/connectors", headers=client.headers)
    assert g.json()["installation_ids"] == [inst["id"]]

    p = await client.put(
        f"/api/agents/{agent_id}/connectors",
        json={"installation_ids": []},
        headers=client.headers,
    )
    assert p.status_code == 200
    assert p.json()["installation_ids"] == []


@pytest.mark.asyncio
async def test_agent_enable_unknown_installation(client):
    agent_id = await _new_agent(client)
    t = await client.patch(
        f"/api/agents/{agent_id}/connectors/ghost",
        json={"enabled": True},
        headers=client.headers,
    )
    assert t.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["http", "unexpected", "domain", "external"])
async def test_oauth_callback_sanitizes_internal_errors(client, monkeypatch, caplog, failure_kind):
    import logging

    import httpx

    from server.connectors.errors import ConnectorError

    await _configure(client)

    async def fail_exchange(provider, **kwargs):
        if failure_kind == "http":
            req = httpx.Request("POST", "https://provider.example/token?client_secret=super-secret")
            resp = httpx.Response(502, request=req)
            raise httpx.HTTPStatusError("bad gateway", request=req, response=resp)
        if failure_kind == "domain":
            raise ConnectorError("Account is unavailable")
        if failure_kind == "external":
            raise ConnectorError(f"{kwargs['state']} {kwargs['code']} super-secret")
        raise RuntimeError("sqlite path=/secret/db.sqlite")

    monkeypatch.setattr(FakeProvider, "exchange_code", fail_exchange)
    login_id = (await _start(client)).json()["login_id"]
    login = connectors_mod._require_manager().logins.get(login_id)
    with caplog.at_level(logging.WARNING, logger=connectors_mod.__name__):
        page = await client.get("/api/connectors/oauth/callback", params={"code": "paste-private", "state": f"{login_id}:{login.state}"})
    status = await client.get(f"/api/connectors/oauth/status/{login_id}")
    cancel = await client.post("/api/connectors/oauth/cancel", json={"login_id": login_id})
    assert status.json() == cancel.json() and status.json()["status"] == "error"
    for secret in ("super-secret", "paste-private", login.state):
        assert secret not in page.text + status.text + caplog.text + repr(login)
    assert "/secret/db.sqlite" not in caplog.text and "/secret/db.sqlite" not in (login.message or "")
    if failure_kind == "http":
        assert login.message == "Provider returned HTTP 502"
    elif failure_kind == "domain":
        assert login.message == "Account is unavailable"
    else:
        assert login.message == "Could not complete sign-in."


async def test_old_link_after_restart_guides_user_to_start_again(client):
    await _configure(client)
    manager = connectors_mod._require_manager()
    login = manager.logins.get((await _start(client)).json()["login_id"])
    connectors_mod.set_manager(ConnectorManager(manager.db))
    page = await client.get("/api/connectors/oauth/callback", params={
        "code": "old", "state": f"{login.login_id}:{login.state}",
    })
    assert "start a new connection" in page.text.lower() and "window.close" not in page.text
    assert (await client.get("/api/connectors")).json() == []


async def test_login_capacity_refuses_new_link_without_displacing_first(client):
    await _configure(client)
    for group in range(4):
        responses = await asyncio.gather(*(_start(client) for _ in range(8)))
        assert all(r.status_code == 201 for r in responses)
        if group == 0:
            first = responses[0].json()["login_id"]
    refused = await _start(client)
    assert refused.status_code == 429 and refused.json()["code"] == "connector_login_capacity"
    assert (await client.get(f"/api/connectors/oauth/status/{first}")).json()["status"] == "pending"


async def test_installation_agents_endpoint_sorting_scoping_and_no_store(client):
    manager = connectors_mod._require_manager()
    db = manager.db
    user_a = (await db.get_system_agent())["user_id"]
    _, bearer_b = await create_account(db, username="other-connector-user")
    inst = await manager.complete_install(
        kind="fakekind",
        token_set=OAuthTokenSet("at-a", "rt-a", time.time() + 3600, scopes=["s"]),
        requested_label="Primary",
        user_id=user_a,
    )
    inst_id = inst["id"]

    # Empty bindings
    empty = await client.get(f"/api/connectors/{inst_id}/agents")
    assert empty.status_code == 200
    assert empty.headers.get("cache-control") == "private, no-store"
    assert empty.json() == []

    # Bind active + archived agents and verify sorting (archived ASC, name ASC, id ASC)
    agent_mgr = AgentManager(db)
    a_z = await agent_mgr.create_agent(name="Zebra", backend="codex", user_id=user_a)
    a_a = await agent_mgr.create_agent(name="Alpha", backend="codex", user_id=user_a)
    a_arch = await agent_mgr.create_agent(name="ArchiveMe", backend="codex", user_id=user_a)
    await db.archive_agent(a_arch["id"])
    for agent in (a_z, a_a, a_arch):
        await manager.set_agent_connector(agent["id"], inst_id, True, user_a)

    resp = await client.get(f"/api/connectors/{inst_id}/agents")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "private, no-store"
    assert resp.json() == [
        {"id": a_a["id"], "name": "Alpha", "archived": False},
        {"id": a_z["id"], "name": "Zebra", "archived": False},
        {"id": a_arch["id"], "name": "ArchiveMe", "archived": True},
    ]

    # Missing & cross-account return 404
    assert (await client.get("/api/connectors/does-not-exist/agents")).status_code == 404
    cross = await client.get(f"/api/connectors/{inst_id}/agents", headers={"Authorization": f"Bearer {bearer_b}"})
    assert cross.status_code == 404


async def test_custom_connector_impact_and_version_conflict_protection(client):
    manager = connectors_mod._require_manager()
    db = manager.db
    user_a = (await db.get_system_agent())["user_id"]
    user_b, bearer_b = await create_account(db, username="member-impact")
    await db.update_user_field(user_b["id"], is_admin=0)

    created = (await _create_custom(client, kind="linear")).json()
    v1 = created["definition_version"]
    assert isinstance(v1, str) and v1

    for uid in (user_a, user_b["id"]):
        await manager.complete_install(
            kind="linear",
            token_set=OAuthTokenSet("at", "rt", time.time() + 3600, scopes=["read"]),
            requested_label="Linear",
            user_id=uid,
        )

    # Admin sees cross-account total 2 with private no-store header
    impact = await client.get(f"/api/connectors/custom/linear/impact?version={v1}")
    assert impact.status_code == 200
    assert impact.headers.get("cache-control") == "private, no-store"
    assert impact.json() == {"kind": "linear", "definition_version": v1, "installation_count": 2}

    # Non-admin cannot read global impact
    forbidden = await client.get(
        f"/api/connectors/custom/linear/impact?version={v1}",
        headers={"Authorization": f"Bearer {bearer_b}"},
    )
    assert forbidden.status_code == 403

    # Blank or stale version rejected with 409 at both impact and DELETE
    assert (await client.get("/api/connectors/custom/linear/impact?version=")).status_code == 409
    assert (await client.get("/api/connectors/custom/linear/impact?version=stale")).status_code == 409
    assert (await client.delete("/api/connectors/custom/linear?version=")).status_code == 409
    assert (await client.delete("/api/connectors/custom/linear?version=stale")).status_code == 409

    # Recreate same kind (delete old v1, create v2) and verify stale v1 DELETE cannot touch v2
    assert (await client.delete(f"/api/connectors/custom/linear?version={v1}")).status_code == 204
    recreated = (await _create_custom(client, kind="linear")).json()
    v2 = recreated["definition_version"]
    assert v2 != v1
    await manager.complete_install(
        kind="linear",
        token_set=OAuthTokenSet("at2", "rt2", time.time() + 3600, scopes=["read"]),
        requested_label="Linear New",
        user_id=user_a,
    )
    assert (await client.delete(f"/api/connectors/custom/linear?version={v1}")).status_code == 409
    assert len(await manager.list_installations(user_a)) == 1
    assert (await client.delete(f"/api/connectors/custom/linear?version={v2}")).status_code == 204
    assert await manager.list_installations(user_a) == []

    # Legacy DELETE without version stays compatible
    await _create_custom(client, kind="linear")
    assert (await client.delete("/api/connectors/custom/linear")).status_code == 204


async def test_catalog_checks_completeness_with_zero_decryptions_and_no_env_fallback(client, monkeypatch):
    from server.config import settings
    from server.connectors.github import GitHubConnector

    register(GitHubConnector())
    await _configure(client, "fakekind")
    await _configure(client, "github")
    await _create_custom(client, kind="linear")
    manager = connectors_mod._require_manager()
    # Corrupt the DB secret for github while setting valid env fallback
    await manager.db.set_connector_oauth_client("github", "db-cid", "not-valid-fernet-ciphertext", "2026-01-01T00:00:00Z")
    monkeypatch.setattr(settings, "github_oauth_client_id", "env-cid")
    monkeypatch.setattr(settings, "github_oauth_client_secret", "env-csec")

    decrypt_calls = 0

    async def spy_decrypt(*args, **kwargs):
        nonlocal decrypt_calls
        decrypt_calls += 1
        raise AssertionError("catalog must not decrypt stored secrets")

    monkeypatch.setattr(connector_manager_mod, "decrypt_async", spy_decrypt)
    cat = await client.get("/api/connectors/catalog")
    assert cat.status_code == 200
    assert decrypt_calls == 0
    by_kind = {item["kind"]: item for item in cat.json()}
    assert by_kind["github"]["available"] is True
    assert by_kind["fakekind"]["available"] is True
    assert by_kind["linear"]["available"] is True

    # Clicking connect on corrupted github fails explicitly instead of falling back to env
    async def real_fail_decrypt(*args, **kwargs):
        raise ValueError("Invalid Fernet token")

    monkeypatch.setattr(connector_manager_mod, "decrypt_async", real_fail_decrypt)
    start = await _start(client, "github")
    assert start.status_code == 400
    assert "corrupted" in start.json()["detail"].lower()
