"""Two real loopback providers observe which generation's credentials are sent."""

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server.connector_manager import ConnectorError, ConnectorManager
from server.connectors.errors import ConnectorTokenError
from server.database import Database
from server.oauth_providers import OAuthTokenSet
from server.routers import connectors
from tests.accounts import create_account


class ProviderPeer:
    def __init__(self, loop):
        self.requests = []
        self.error_body = None
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.release.set()
        peer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                peer.requests.append((self.path, fields))
                loop.call_soon_threadsafe(peer.entered.set)
                if not peer.release.wait(5):
                    self.send_error(504)
                    return
                body = json.dumps({"access_token": "rotated", "refresh_token": "rotated-refresh", "expires_in": 3600}).encode()
                if peer.error_body is not None:
                    body = peer.error_body
                    self.send_response(400)
                else:
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # The client can stop reading at its deadline or byte limit.

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=.01), daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    async def close(self):
        self.release.set()
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()
        self.thread.join()


@pytest.fixture
async def http_definitions(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    db = Database(str(tmp_path / "definitions.db"))
    await db.initialize()
    owner, bearer = await create_account(db)
    manager = ConnectorManager(db)
    monkeypatch.setattr(connectors, "_manager", manager)
    old, replacement = (ProviderPeer(asyncio.get_running_loop()) for _ in range(2))
    app = FastAPI()
    app.include_router(connectors.router)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers={"Authorization": "Bearer " + bearer}) as client:
            yield client, manager, owner, old, replacement
    finally:
        await asyncio.gather(old.close(), replacement.close())
        await db.close()


async def create(client, peer, generation):
    response = await client.post("/api/connectors/custom", json={
        "kind": "http-kind", "display_name": "HTTP provider", "authorize_url": peer.url + "/authorize",
        "token_url": peer.url + "/token", "api_base": peer.url + "/api", "scopes": [], "pkce": False,
        "client_id": generation + "-id", "client_secret": generation + "-secret",
    })
    assert response.status_code == 201, response.text


async def begin(client):
    response = await client.post("/api/connectors/oauth/start", json={"kind": "http-kind"})
    assert response.status_code == 201, response.text
    login_id = response.json()["login_id"]
    login = connectors._require_manager().logins.get(login_id)
    return login_id, {"code": "original", "state": f"{login_id}:{login.state}"}


@pytest.mark.parametrize("failure", ["oversized", "timeout"])
async def test_token_transport_failure_preserves_grant_and_allows_retry(http_definitions, monkeypatch, caplog, failure):
    client, manager, owner, peer, _ = http_definitions
    await create(client, peer, "old")
    login_id, params = await begin(client)
    installation = await manager.complete_install(kind="http-kind", user_id=owner["id"],
        token_set=OAuthTokenSet("old-access", "old-refresh", time.time() - 1))
    iid = installation["id"]
    peer.error_body = b'{"error":"invalid_grant","error_description":"private-detail"}'
    if failure == "oversized":
        peer.error_body = peer.error_body.ljust(1024 * 1024 + 1)
    else:
        monkeypatch.setattr("server.connectors.custom._TIMEOUT", 0.5)
        peer.release.clear()

    page = await client.get("/api/connectors/oauth/callback", params=params)
    assert "Connection failed" in page.text
    receipt = await client.get(f"/api/connectors/oauth/status/{login_id}")
    assert receipt.json()["status"] == "error"
    with pytest.raises(ConnectorTokenError) as error:
        await manager.get_access_token(iid, owner["id"])
    assert error.value.kind == "temporary"
    assert len(peer.requests) == 2
    for secret in ("private-detail", "old-secret", "old-refresh"):
        assert secret not in page.text + receipt.text + str(error.value) + caplog.text

    peer.error_body = None
    peer.release.set()
    result = await asyncio.wait_for(manager.get_access_token(iid, owner["id"]), 3)
    assert result["access_token"] == "rotated"
    assert peer.requests[-1][1]["refresh_token"] == ["old-refresh"]
    assert (await client.delete(f"/api/connectors/{iid}")).status_code == 204


@pytest.fixture
def held_token_response(monkeypatch):
    reading = asyncio.Event()
    requests = []

    class HeldBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error":"invalid_grant"}'
            reading.set()
            await asyncio.Event().wait()

    response = httpx.Response(400, stream=HeldBody())

    def respond(request):
        requests.append(request)
        return response

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: AsyncClient(transport=transport, **kw))
    return reading, response, requests


async def test_cancel_callback_during_token_read_consumes_state(http_definitions, held_token_response, monkeypatch):
    client, manager, _, peer, _ = http_definitions
    monkeypatch.setattr("server.connectors.custom._TIMEOUT", 0.5)
    await create(client, peer, "old")
    login_id, params = await begin(client)
    reading, response, requests = held_token_response
    callback = asyncio.create_task(client.get("/api/connectors/oauth/callback", params=params))
    try:
        await asyncio.wait_for(reading.wait(), 3)
    finally:
        callback.cancel()
        with pytest.raises(asyncio.CancelledError):
            await callback
    assert manager.drain_blockers() and not response.is_closed
    await asyncio.wait_for(manager.shutdown(), 3)
    assert not manager.drain_blockers()
    assert response.is_closed
    assert (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()["status"] == "error"
    assert "Connection failed" in (await client.get("/api/connectors/oauth/callback", params=params)).text
    assert len(requests) == 1
    assert (await client.get("/api/connectors")).json() == []


async def test_cancel_refresh_waiter_keeps_installation_locked_until_timeout(
    http_definitions, held_token_response, monkeypatch,
):
    client, manager, owner, peer, _ = http_definitions
    await create(client, peer, "old")
    installation = await manager.complete_install(kind="http-kind", user_id=owner["id"],
        token_set=OAuthTokenSet("old-access", "old-refresh", time.time() - 1))
    iid = installation["id"]
    original = await manager.db.get_connector_secret(iid)
    assert original
    reading, response, requests = held_token_response
    monkeypatch.setattr("server.connectors.custom._TIMEOUT", 0.5)
    waiter = asyncio.create_task(manager.get_access_token(iid, owner["id"]))
    try:
        await asyncio.wait_for(reading.wait(), 3)
    finally:
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    update = asyncio.create_task(manager.update_installation(iid, owner["id"], label="updated"))
    await asyncio.sleep(0)
    assert not update.done() and not response.is_closed
    row = await asyncio.wait_for(update, 3)
    assert response.is_closed and len(requests) == 1
    assert row["label"] == "updated" and not row["needs_reconnect"]
    assert await manager.db.get_connector_secret(iid) == original


async def test_deleted_pending_never_posts_new_secret_to_old_http_provider(http_definitions):
    client, _, _, old, replacement = http_definitions
    await create(client, old, "old")
    login_id, params = await begin(client)
    assert (await client.delete("/api/connectors/custom/http-kind")).status_code == 204
    await create(client, replacement, "new")
    assert "Connection failed" in (await client.get("/api/connectors/oauth/callback", params=params)).text
    assert old.requests == replacement.requests == []
    assert (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()["status"] == "error"
    _, current = await begin(client)
    assert "Connected" in (await client.get("/api/connectors/oauth/callback", params=current)).text
    assert old.requests == []
    assert len(replacement.requests) == 1
    path, fields = replacement.requests[0]
    assert path == "/token" and fields["client_id"] == ["new-id"] and fields["client_secret"] == ["new-secret"]


@pytest.mark.parametrize("operation", ["callback", "refresh"])
async def test_inflight_http_request_keeps_old_credentials_and_cannot_bind_replacement(http_definitions, operation):
    client, manager, owner, old, replacement = http_definitions
    await create(client, old, "old")
    old.release.clear()
    if operation == "callback":
        login_id, params = await begin(client)
        work = asyncio.create_task(client.get("/api/connectors/oauth/callback", params=params))
    else:
        installation = await manager.complete_install(kind="http-kind", user_id=owner["id"],
            token_set=OAuthTokenSet("old-access", "old-refresh", time.time() + 1))
        work = asyncio.create_task(manager.get_access_token(installation["id"], owner["id"]))
    try:
        await asyncio.wait_for(old.entered.wait(), 3)
        assert (await client.delete("/api/connectors/custom/http-kind")).status_code == 204
        await create(client, replacement, "new")
        assert len(old.requests) == 1 and replacement.requests == []
        path, fields = old.requests[0]
        assert path == "/token" and fields["client_id"] == ["old-id"] and fields["client_secret"] == ["old-secret"]
        if operation == "refresh":
            assert fields["refresh_token"] == ["old-refresh"]
        old.release.set()
        if operation == "callback":
            assert "Connection failed" in (await work).text
            assert (await client.get(f"/api/connectors/oauth/status/{login_id}")).json()["status"] == "error"
        else:
            with pytest.raises(ConnectorError):
                await work
            assert await manager.db.get_connector_secret(installation["id"]) is None
        assert (await client.get("/api/connectors")).json() == []
        assert replacement.requests == []
    finally:
        old.release.set()
        await asyncio.gather(work, return_exceptions=True)


@pytest.mark.parametrize(("field", "bad_url"), [
    ("authorize_url", "javascript:alert(1)"),
    ("authorize_url", "file:///etc/passwd"),
    ("authorize_url", "https://user:pass@provider.test/authorize"),
    ("authorize_url", "https://provider.test/authorize#frag"),
    ("authorize_url", "https://provider.test:99999/authorize"),
    ("token_url", "ftp://provider.test/token"),
    ("token_url", "https://user:pass@provider.test/token"),
    ("token_url", "https://provider.test/token#frag"),
    ("api_base", "https://provider.test/api?x=1"),
    ("api_base", "https://provider.test/api#frag"),
    ("api_base", "https://user:pass@provider.test/api"),
    ("api_base", "https:///no-host"),
    ("api_base", "https://provider.test/api\n"),
    ("authorize_url", "https://[::1/auth"),
    ("authorize_url", "https://[::1]x/auth"),
    ("authorize_url", "https://[not-ipv6]/auth"),
    ("authorize_url", "https://provider.test:/auth"),
    ("authorize_url", "https://provider.test:0/auth"),
    ("authorize_url", "https://a..b/auth"),
    ("authorize_url", "https://.provider.test/auth"),
    ("authorize_url", "https://bad!host/auth"),
    ("authorize_url", "https://provider.test/auth\t"),
    ("token_url", "https://[::1/token"),
    ("token_url", "https://provider.test:0/token"),
    ("api_base", "https://provider.test:/api"),
    ("api_base", "https://a..b/api"),
])
async def test_create_custom_connector_rejects_invalid_urls(http_definitions, field, bad_url):
    client, manager, _, _, _ = http_definitions
    payload = {
        "kind": "bad-url", "display_name": "Bad",
        "authorize_url": "https://provider.test/authorize",
        "token_url": "https://provider.test/token",
        "api_base": "https://provider.test/api",
        "scopes": [], "pkce": False, "client_id": "cid", "client_secret": "csec",
        field: bad_url,
    }
    response = await client.post("/api/connectors/custom", json=payload)
    assert response.status_code == 400, response.text
    assert await manager.db.get_custom_connector("bad-url") is None


@pytest.mark.parametrize(("kind", "base"), [
    ("ipv4-kind", "http://192.0.2.10:8080"),
    ("ipv6-kind", "https://[2001:db8::1]:8443"),
    ("single-label", "http://intranet:9000"),
    ("idna-kind", "https://bücher.test:8443"),
])
async def test_create_custom_connector_accepts_valid_host_forms(http_definitions, kind, base):
    client, manager, _, _, _ = http_definitions
    response = await client.post("/api/connectors/custom", json={
        "kind": kind, "display_name": kind,
        "authorize_url": f"{base}/authorize",
        "token_url": f"{base}/token",
        "api_base": f"{base}/api",
        "scopes": [], "pkce": False, "client_id": "cid", "client_secret": "csec",
    })
    assert response.status_code == 201, response.text
    assert await manager.db.get_custom_connector(kind) is not None
