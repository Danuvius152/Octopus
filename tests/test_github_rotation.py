"""GitHub tool → host routes → on-disk grant → controlled OAuth and resource HTTP."""

import asyncio
import json
import sqlite3
import time
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
import pytest

from server import deps
from server.config import Settings, settings
from server.connector_manager import ConnectorManager
from server.connectors.github import GitHubOAuthProvider
from server.connectors.grants import grant_stamp
from server.crypto import decrypt
from server.database import Database
from server.main import app
from server.mcp_servers.connectors import github
from server.oauth_providers import OAuthTokenSet
from server.portability import PATH_SETTINGS, export_account, import_account
from server.routers import connectors as routes
from server.users import UserManager
from tests.accounts import create_account
from tests.callback_api import start_callback_api
from tests.connector_runtime import (
    capture_rejected_secret,
    connector_entry,
    connector_run,
)
from tests.connector_runtime import metrics as metrics


class GitHub:
    def __init__(self, path, client, monkeypatch):
        self.path = path
        self.client = client
        self.monkeypatch = monkeypatch
        self.submitted = []
        self.resources = []
        self.receipts = []

    async def open(self):
        self.db = Database(str(self.path))
        await self.db.initialize()
        self.manager = ConnectorManager(self.db)
        routes.set_manager(self.manager)
        users = UserManager(self.db)
        deps.set_user_manager(users)
        if not hasattr(self, "owner"):
            account, bearer = await create_account(self.db)
            self.owner = account["id"]
            await self.manager.set_client_creds("github", "cid", "secret")
        else:
            bearer = await users.issue_token(self.owner)
        self.client.headers["Authorization"] = f"Bearer {bearer}"

    async def enable(self):
        agent = await self.db.get_system_agent(self.owner)
        await self.manager.set_agent_connector(agent["id"], self.iid, True, self.owner)

    async def call(self, operation="list_repos", *args):
        agent = await self.db.get_system_agent(self.owner)
        async with connector_run(self.db, agent) as entries:
            entry = next(item for item in entries if item.installation_id == self.iid)
            with connector_entry(entry, operation):
                return await getattr(github, operation)(*args)

    async def install(self, token="old", refresh="original", expiry=None, scopes=None):
        grant = OAuthTokenSet(token, refresh, expiry if expiry is not None else time.time() + 10,
                              scopes=scopes if scopes is not None else ["repo", "read:org"])
        return await self.manager.complete_install(kind="github", user_id=self.owner, token_set=grant)

    async def row(self):
        return await self.db.get_connector_installation(self.iid, self.owner)

    async def grant(self):
        row = await self.row()
        assert row["external_account_id"] == "45"
        blob = await self.db.get_connector_secret(self.iid)
        assert blob
        return blob, grant_stamp(row, blob, None)

    async def assert_blocked(self, original, stamp):
        assert not self.manager.drain_blockers()
        assert await self.grant() == (original, stamp)
        assert await self.db.connector_grant_state(self.iid, self.owner, stamp) == "rotation_unconfirmed"
        row = await self.row()
        assert row["last_refresh_error_code"] == "github_rotation_unconfirmed" and not row["needs_reconnect"]

    async def reconnect(self, code):
        start = await self.client.post("/api/connectors/oauth/start",
                                       json={"kind": "github", "installation_id": self.iid})
        query = parse_qs(urlparse(start.json()["authorize_url"]).query)
        assert query["scope"] == ["repo read:org offline_access"]
        params = {"state": query["state"][0], "code": code} if code else {
            "state": query["state"][0], "error": "access_denied",
        }
        await self.client.get("/api/connectors/oauth/callback", params=params)
        return (await self.client.get("/api/connectors/oauth/status/" + start.json()["login_id"])).json()

    async def refresh(self):
        raise httpx.RemoteProtocolError("peer closed after rotation")

    async def resource(self, request):
        return httpx.Response(200, json=[])

    async def http(self, request):
        if request.url.host == "github.com":
            assert request.url.path == "/login/oauth/access_token" and request.method == "POST"
            form = parse_qs(request.content.decode())
            if "code" in form:
                code = form["code"][0]
                body = {**pair(2), "access_token": code}
                if code == "broken":
                    del body["refresh_token"]
                return httpx.Response(200, json=body)
            self.submitted.extend(form["refresh_token"])
            assert form == {"client_id": ["cid"], "client_secret": ["secret"],
                            "grant_type": ["refresh_token"], "refresh_token": [self.submitted[-1]]}
            return await self.refresh()
        assert request.url.host == "api.github.com"
        if request.url.path == "/user":
            if request.headers["Authorization"] == "Bearer other":
                return httpx.Response(200, json={"id": 99, "login": "octocat"})
            return httpx.Response(200, json={"id": 45, "login": "octocat"})
        self.resources.append(request.headers["Authorization"])
        return await self.resource(request)


@pytest.fixture
async def gh(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "_manager", None)
    monkeypatch.setattr(deps, "_user_manager", None)
    loop = asyncio.get_running_loop()
    actual = httpx.AsyncClient
    async with actual(transport=httpx.ASGITransport(app=app), base_url="http://host") as client:
        peer = GitHub(tmp_path / "test.db", client, monkeypatch)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: actual(**kw, transport=httpx.MockTransport(peer.http)))
        await peer.open()
        try:
            peer.iid = (await peer.install())["id"]
            monkeypatch.setenv("OCTOPUS_API_BASE", "http://host")
            await peer.enable()

            def callback(method, url, **kw):
                kw.pop("timeout")
                result = asyncio.run_coroutine_threadsafe(client.request(method, url, **kw), loop).result(5)
                if method == "POST":
                    peer.receipts.append(result.json())
                return result

            monkeypatch.setattr(httpx, "get", lambda url, **kw: callback("GET", url, **kw))
            monkeypatch.setattr(httpx, "post", lambda url, **kw: callback("POST", url, **kw))
            yield peer
        finally:
            await peer.db.close()


HOST_MARKER = "synthetic-host-credential-5f4e7c13"


@pytest.fixture
async def loopback(monkeypatch):
    """Real callback and OAuth sockets. Only GitHub resource HTTP stays in memory."""
    for field in ("master_key", "github_oauth_client_secret", "gmail_oauth_client_secret"):
        monkeypatch.setattr(settings, field, HOST_MARKER)
        monkeypatch.setenv(f"OCTOPUS_{field.upper()}", HOST_MARKER)
    # Only inherit the private test paths. BaseSettings normally also reads host credentials.
    source = Settings.model_construct(**{name: getattr(settings, name) for name in PATH_SETTINGS})
    for name, value in source.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(routes, "_manager", None)
    monkeypatch.setattr(deps, "_user_manager", None)
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "127.0.0.1,localhost")
    api = await start_callback_api(routes.router, mcp=False)
    base = f"http://127.0.0.1:{api.port}"
    monkeypatch.setattr(settings, "port", api.port)
    handle = httpx.AsyncHTTPTransport.handle_async_request
    pending = set()

    async def dispatch(transport, request):
        if request.url.host == "127.0.0.1":
            return await handle(transport, request)
        assert request.url.host == "api.github.com"
        return await peer.http(request)

    async def exchange(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            method, *lines = head.decode().strip().split("\r\n")
            assert method == "POST /login/oauth/access_token HTTP/1.1"
            headers = httpx.Headers(line.split(": ", 1) for line in lines)
            body = await reader.readexactly(int(headers["content-length"]))
            token, = parse_qs(body.decode())["refresh_token"]
            peer.submitted.append(token)
            if token != peer.valid:
                payload = {"error": "bad_refresh_token"}
            else:
                payload = pair(len(peer.submitted))
                peer.valid = payload["refresh_token"]
                await asyncio.sleep(peer.delay)
                if peer.drop:
                    return
            data = json.dumps(payload).encode()
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def accept(reader, writer):
        pending.add(asyncio.create_task(exchange(reader, writer)))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", dispatch)
    try:
        async with await asyncio.start_server(accept, "127.0.0.1", 0) as server, httpx.AsyncClient(base_url=base) as client:
            peer = GitHub(Path(settings.db_path), client, monkeypatch)
            peer.source = source
            peer.valid, peer.delay, peer.drop = "original", 0, False
            peer.port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(GitHubOAuthProvider, "token_url", f"http://127.0.0.1:{peer.port}/login/oauth/access_token")
            await peer.open()
            try:
                peer.iid = (await peer.install())["id"]
                await peer.enable()
                yield peer
            finally:
                await peer.db.close()
    finally:
        await api.stop()
        await asyncio.gather(*pending)


async def test_lost_rotation_survives_next_tool_restart_and_account_move(loopback, tmp_path, monkeypatch):
    gh = loopback
    original, stamp = await gh.grant()
    gh.drop = True

    async def check_tool():
        output = await gh.call()
        await gh.assert_blocked(original, stamp)
        assert gh.valid == "refresh-1" and gh.submitted == ["original"] and gh.resources == []
        assert "rotation" in output and "unconfirmed" in output and "reconnect" in output

    await check_tool()
    await check_tool()
    await gh.db.close()
    await gh.open()
    await check_tool()
    await gh.db.close()

    archive = tmp_path / "account.zip"
    export_account(gh.source, gh.owner, archive, home=gh.path.parent)
    with zipfile.ZipFile(archive) as package:
        assert all(HOST_MARKER.encode() not in package.read(name) for name in package.namelist())
    target = import_account(archive, home=tmp_path / "destination")
    assert HOST_MARKER not in target.model_dump_json()
    assert HOST_MARKER not in Path(target.master_key_file).read_text()
    assert HOST_MARKER not in Path(target.db_path + ".import.env").read_text()
    # The account moves, but its scoped tools still call the same test server.
    for name, value in target.model_dump(exclude={"port"}).items():
        monkeypatch.setattr(settings, name, value)
    gh.path = Path(target.db_path)
    await gh.open()
    await check_tool()
    await gh.db.close()
    await gh.open()
    await check_tool()
    assert (await gh.install("replacement", "other", time.time() + 3600))["id"] == gh.iid
    assert await gh.db.connector_grant_state(gh.iid, gh.owner, stamp) == "obsolete"
    assert not (await gh.call()).startswith("Error:")
    assert gh.resources == ["Bearer replacement"] and gh.submitted == ["original"]


def pair(n):
    return {"access_token": f"access-{n}", "refresh_token": f"refresh-{n}", "expires_in": 3600,
            "refresh_token_expires_in": 15897600, "scope": "read:org, repo offline_access repo"}


async def test_window_concurrent_waiters_and_two_committed_rotations(gh, monkeypatch):
    from types import SimpleNamespace

    from server import connector_manager
    from server.connectors import github as provider

    now = int(time.time())
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(connector_manager, "time", clock)
    monkeypatch.setattr(provider, "time", clock)
    await gh.install(expiry=now + 301)

    async def rotate():
        if len(set(gh.submitted)) != len(gh.submitted):
            return httpx.Response(400, json={"error": "bad_refresh_token"})
        return httpx.Response(200, json=pair(len(gh.submitted)))

    gh.refresh = rotate
    for _ in range(2):
        await gh.call()
        now += 1
    assert gh.submitted == [] and gh.resources == ["Bearer old"] * 2
    for n in (1, 2):
        gh.resources.clear()
        outputs = await asyncio.gather(*(gh.call() for _ in range(4)))
        assert not any(output.startswith("Error:") for output in outputs)
        assert gh.submitted == ["original", "refresh-1"][:n]
        assert gh.resources == [f"Bearer access-{n}"] * 4
        row = await gh.row()
        assert row["token_expires_at"] and not row["needs_reconnect"] and row["last_refresh_error_code"] is None
        assert sorted(row["scopes"]) == ["read:org", "repo"]
        await gh.db.close()
        await gh.open()
        now += 3601


@pytest.mark.parametrize("status,body,hint", [
    (200, {"error": "incorrect_client_credentials"}, "configuration"),
    (401, {"error": "incorrect_client_credentials"}, "configuration"),
    (403, {"error": "application_suspended"}, "suspended"),
    (200, {"error": "application_suspended"}, "suspended"),
    (403, {"error": "access_denied"}, "permission"),
    (429, {"error": "bad_refresh_token"}, "temporary"),
    (502, {"error": "bad_refresh_token"}, "temporary"),
    (200, {"error": "raw-private"}, "unknown"),
    (200, None, "incomplete"),
    (200, {"access_token": "only"}, "incomplete"),
    (200, {**pair(1), "error": "bad_refresh_token"}, "incomplete"),
    *[(200, {**pair(1), field: value}, "incomplete") for field, value in (
        ("access_token", "old"), ("refresh_token", "original"), ("access_token", " "),
        ("refresh_token", None), ("scope", []), ("expires_in", False), ("expires_in", -1),
        ("expires_in", 0), ("expires_in", "oops"), ("refresh_token_expires_in", -1),
    )],
])
async def test_unknown_consumption_blocks_reuse(gh, status, body, hint, caplog):
    original, stamp = await gh.grant()

    async def refresh():
        if body is None:
            return httpx.Response(status, text="raw-private")
        return httpx.Response(status, json={**body, "error_description": "raw-private"})

    gh.refresh = refresh
    first = await gh.call()
    assert hint in first.lower() and "unconfirmed" in first and "reconnect" in first
    await gh.assert_blocked(original, stamp)
    await gh.db.close()
    await gh.open()
    second = await gh.call()
    assert "unconfirmed" in second and gh.submitted == ["original"] and not gh.resources
    await gh.assert_blocked(original, stamp)
    assert "raw-private" not in first + second + caplog.text


@pytest.mark.parametrize("failure", [ConnectionRefusedError, TimeoutError])
async def test_connect_failure_sends_nothing_until_a_new_call(loopback, monkeypatch, failure):
    gh = loopback
    original, stamp = await gh.grant()
    connect = anyio.connect_tcp
    attempts = []

    async def dial(*args, **kwargs):
        if kwargs.get("remote_port") == gh.port:
            attempts.append(gh.port)
            if len(attempts) == 1:
                raise failure("simulated TCP connection failure")
        return await connect(*args, **kwargs)

    monkeypatch.setattr(anyio, "connect_tcp", dial)
    first = await gh.call()
    assert "temporary" in first and "unconfirmed" not in first
    assert attempts == [gh.port] and not gh.submitted and not gh.resources and gh.valid == "original"
    assert not gh.manager.drain_blockers()
    assert await gh.grant() == (original, stamp)
    assert await gh.db.connector_grant_state(gh.iid, gh.owner, stamp) == "current"
    assert (await gh.row())["last_refresh_error_code"] is None
    assert await gh.call() == "[]"
    assert attempts == [gh.port, gh.port] and gh.submitted == ["original"] and gh.resources == ["Bearer access-1"]
    assert not gh.manager.drain_blockers()


@pytest.mark.parametrize("failure", [httpx.WriteError, httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_uncertain_transport_never_reuses_original(gh, failure, caplog):
    async def refresh():
        if len(gh.submitted) == 1:
            raise failure("raw-private")
        return httpx.Response(200, json=pair(1))

    gh.refresh = refresh
    first = await gh.call()
    assert "temporary" in first and not gh.resources
    assert "unconfirmed" in first
    assert (await gh.row())["last_refresh_error_code"] == "github_rotation_unconfirmed"
    await gh.call()
    assert not gh.resources and gh.submitted == ["original"]
    assert "raw-private" not in caplog.text + first


@pytest.mark.parametrize("drop", [False, True])
async def test_slow_rotation_finishes_inside_callback_read_deadline(loopback, monkeypatch, drop):
    gh = loopback
    # Scale only the callback read deadline and the provider delay by 1/10.
    gh.delay, gh.drop = 1.1, drop
    send = httpx.HTTPTransport.handle_request
    deadlines = []

    def accelerated(transport, request):
        budget = request.extensions["timeout"]
        deadlines.append(budget["read"])
        budget["read"] /= 10
        return send(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", accelerated)
    output = await gh.call()
    if drop:
        assert "unconfirmed" in output and "reconnect" in output and not gh.resources
    else:
        assert output == "[]" and gh.resources == ["Bearer access-1"]
    assert len(deadlines) == 1 and deadlines[0] > 20
    assert gh.submitted == ["original"] and gh.valid == "refresh-1"


async def test_exchange_deadline_preserves_uncertain_grant(gh, monkeypatch):
    from server.connectors import github as provider

    async def stall():
        await asyncio.Event().wait()

    gh.refresh = stall
    monkeypatch.setattr(provider, "GITHUB_REFRESH_SECONDS", 0.1)
    output = await asyncio.wait_for(gh.call(), 3)
    assert "temporary" in output and "unconfirmed" in output and "reconnect" in output
    assert "unconfirmed" in await gh.call()
    assert gh.submitted == ["original"] and not gh.resources


async def test_callback_timeout_does_not_claim_a_rotation_outcome(gh, monkeypatch):
    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("private-diagnostic")

    monkeypatch.setattr(httpx, "get", timeout)
    output = await gh.call()
    assert "timed out" in output and "Connectors" in output and "private-diagnostic" not in output
    assert "rejected" not in output and not gh.resources


@pytest.mark.parametrize("status", [200, 400, 401])
async def test_explicit_bad_refresh_token_requires_reconnect(gh, status):
    async def refresh():
        return httpx.Response(status, json={"error": "bad_refresh_token"})

    gh.refresh = refresh
    assert "reconnect" in await gh.call()
    assert "http_401" in await gh.call()
    row = await gh.row()
    assert row["needs_reconnect"] and row["last_refresh_error_code"] == "bad_refresh_token"
    assert gh.submitted == ["original"] and not gh.resources


@pytest.mark.parametrize("order", ["lost", "blocked", "first", "replace", "delete"])
async def test_original_401_only_rejects_current_unmarked_grant(gh, order, monkeypatch, metrics):
    from types import SimpleNamespace

    from server import connector_manager

    now = time.time()
    await gh.install(expiry=now + 310)
    monkeypatch.setattr(connector_manager, "time", SimpleNamespace(time=lambda: now))
    sent, reject = asyncio.Event(), asyncio.Event()
    rotating, finish = asyncio.Event(), asyncio.Event()

    async def reject_resource(request):
        sent.set()
        await reject.wait()
        return httpx.Response(401)

    async def denied():
        rotating.set()
        await finish.wait()
        return httpx.Response(400, json={"error": "bad_refresh_token"})

    gh.resource = reject_resource
    call = asyncio.create_task(gh.call())
    renewal = None
    try:
        await asyncio.wait_for(sent.wait(), 3)
        now += 100
        if order == "lost":
            assert "unconfirmed" in await gh.call()
        elif order == "blocked":
            gh.refresh = denied
            renewal = asyncio.create_task(gh.call())
            await asyncio.wait_for(rotating.wait(), 3)
        elif order == "replace":
            await gh.install("replacement", "new", now + 3600)
        elif order == "delete":
            await gh.manager.delete_installation(gh.iid, gh.owner)
        before = await gh.row()
        reject.set()
        output = await asyncio.wait_for(call, 3)
        expected = {"first": "applied", "replace": "obsolete"}.get(order, "rotation_unconfirmed")
        if order == "delete":
            assert gh.receipts == [{"detail": "Invalid token"}]
            assert "could not be confirmed" in output
        else:
            assert gh.receipts == [{"disposition": expected}]
        if order == "first":
            assert "http_401" in await gh.call()
        else:
            assert await gh.row() == before
        if order != "delete" and expected == "rotation_unconfirmed":
            assert "rejected" in output and "unconfirmed" in output and "reconnect" in output
            await metrics.drain()
            events = await (await metrics.conn.execute(
                "SELECT kind,error_code FROM events WHERE kind LIKE 'connector%' AND error_code != 'token'")).fetchall()
            assert events == [("connector_call", "auth")]
            if renewal:
                finish.set()
                assert "reconnect" in await renewal
                assert (await gh.row())["last_refresh_error_code"] == "bad_refresh_token"
            else:
                await gh.db.close()
                await gh.open()
                assert "unconfirmed" in await gh.call()
                rows = (await gh.client.get("/api/connectors")).json()
                assert rows[0]["last_refresh_error_code"] == "github_rotation_unconfirmed"
        assert gh.resources == ["Bearer old"]
        assert gh.submitted == (["original"] if order in {"lost", "blocked"} else [])
    finally:
        reject.set()
        finish.set()
        await asyncio.gather(call, *([renewal] if renewal else []), return_exceptions=True)


async def test_only_same_identity_reauthorization_recovers(gh):
    agent = await gh.db.get_system_agent(gh.owner)
    await gh.manager.set_agent_connector(agent["id"], gh.iid, True, gh.owner)
    assert "unconfirmed" in await gh.call()
    await gh.manager.update_installation(gh.iid, gh.owner, label="edited", enable_by_default=True)
    for code in ("", "broken", "other"):
        assert (await gh.reconnect(code))["status"] != "success"
        assert "unconfirmed" in await gh.call()
    assert (await gh.reconnect("fresh"))["installation_id"] == gh.iid
    assert (await gh.row())["enable_by_default"]
    assert [i.id for i in await gh.manager.enabled_installations_for_agent(agent["id"])] == [gh.iid]
    await gh.call()
    assert gh.resources == ["Bearer fresh"] and gh.submitted == ["original"]


@pytest.mark.parametrize("unusable", [None, "", "  ", "bad token"])
async def test_legacy_and_expired_without_refresh(gh, unusable):
    agent = await gh.db.get_system_agent(gh.owner)
    await gh.manager.set_agent_connector(agent["id"], gh.iid, True, gh.owner)
    await gh.install("legacy", None, 0)
    await gh.call()
    await gh.install("expired", unusable, time.time() - 1)
    assert "reconnect" in await gh.call()
    row, = (await gh.client.get("/api/connectors")).json()
    assert row["needs_reconnect"] and row["id"] == gh.iid
    assert gh.resources == ["Bearer legacy"] and not gh.submitted
    assert (await gh.reconnect("fresh"))["installation_id"] == gh.iid
    assert not (await gh.row())["needs_reconnect"]
    assert [i.id for i in await gh.manager.enabled_installations_for_agent(agent["id"])] == [gh.iid]
    assert await gh.call() == "[]"
    assert gh.resources == ["Bearer legacy", "Bearer fresh"] and not gh.submitted


@pytest.mark.parametrize("lost", [False, True])
async def test_list_masks_only_the_original_rotation_and_notifies_its_account(gh, lost, monkeypatch):
    from server.session_manager import session_manager

    started, release = asyncio.Event(), asyncio.Event()
    notices, others = [], []

    async def notify(message):
        notices.append((message, (await gh.manager.list_installations(gh.owner))[0]))

    async def other(message):
        others.append(message)

    async def refresh():
        started.set()
        await release.wait()
        if lost:
            raise httpx.ReadTimeout("closed")
        return httpx.Response(200, json=pair(1))

    gh.refresh = refresh
    session_manager.on_broadcast("rotation", notify, gh.owner)
    session_manager.on_broadcast("other-rotation", other, "unrelated")
    pending = asyncio.create_task(gh.call())
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert (await gh.row())["last_refresh_error_code"] == "github_rotation_unconfirmed"
        rows = (await gh.client.get("/api/connectors")).json()
        assert not rows[0]["needs_reconnect"] and rows[0]["last_refresh_error_code"] is None
        assert not notices
        reading, resume = asyncio.Event(), asyncio.Event()
        load = gh.db.load_connector_installations

        async def hold_list(*args, **kwargs):
            rows = await load(*args, **kwargs)
            if not reading.is_set():
                reading.set()
                await resume.wait()
            return rows

        monkeypatch.setattr(gh.db, "load_connector_installations", hold_list)
        late = asyncio.create_task(gh.client.get("/api/connectors"))
        try:
            await asyncio.wait_for(reading.wait(), 3)
            release.set()
            await asyncio.wait_for(pending, 3)
            assert not others and notices == [({"type": "connector_installations_changed"}, await gh.row())]
            if lost:
                entered, unblock = asyncio.Event(), asyncio.Event()
                original = UserManager.data_key_for

                async def hold_later(*args, **kwargs):
                    entered.set()
                    await unblock.wait()
                    return await original(*args, **kwargs)

                monkeypatch.setattr(UserManager, "data_key_for", hold_later)
                later = asyncio.create_task(gh.call())
                try:
                    await asyncio.wait_for(entered.wait(), 3)
                    fresh = (await gh.client.get("/api/connectors")).json()
                    assert fresh[0]["last_refresh_error_code"] == "github_rotation_unconfirmed"
                finally:
                    unblock.set()
                    await later
        finally:
            resume.set()
            observed = (await late).json()[0]
        current = await gh.row()
        assert observed["last_refresh_error_code"] == current["last_refresh_error_code"]
        assert observed["token_expires_at"] == current["token_expires_at"]
        assert gh.submitted == ["original"]
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        session_manager.remove_broadcast("rotation")
        session_manager.remove_broadcast("other-rotation")


async def test_host_callback_losing_its_run_cannot_reserve_rotation(gh, monkeypatch):
    from server.mcp_identity import revoke_run, verify
    from tests.sqlite_support import gate_sql

    before = await gh.row()
    stamp = await gh.grant()
    agent = await gh.db.get_system_agent(gh.owner)
    async with connector_run(gh.db, agent) as entries:
        entry, = entries
        ready, release = gate_sql(monkeypatch, gh.db, lambda sql: sql.startswith(
            "UPDATE connector_installations SET last_refresh_error_code="))
        with connector_entry(entry, "list_repos"):
            call = asyncio.create_task(github.list_repos())
        try:
            await asyncio.wait_for(ready.wait(), 3)
            revoke_run(verify(entry.credential).run_lease_id)
        finally:
            release.set()
        assert "http_401" in await call
    assert await gh.row() == before and await gh.grant() == stamp
    assert not gh.submitted and not gh.resources


async def test_reservation_commit_precedes_send_and_backup_preserves_it(gh, monkeypatch, tmp_path):
    blocked, release = asyncio.Event(), asyncio.Event()
    commit = gh.db.conn.commit

    async def pause_commit():
        cursor = await gh.db.conn.execute("SELECT last_refresh_error_code FROM connector_installations")
        async with cursor:
            if (await cursor.fetchone())[0] == "github_rotation_unconfirmed":
                blocked.set()
                await release.wait()
        await commit()

    monkeypatch.setattr(gh.db.conn, "commit", pause_commit)
    call = asyncio.create_task(gh.manager.get_access_token(gh.iid, gh.owner))
    try:
        await asyncio.wait_for(blocked.wait(), 3)
        assert not gh.submitted
        with closing(sqlite3.connect(gh.path)) as before:
            assert before.execute("SELECT last_refresh_error_code FROM connector_installations").fetchone() == (None,)
    finally:
        release.set()
        await asyncio.gather(call, return_exceptions=True)
    assert gh.submitted == ["original"]
    backup = tmp_path / "backup.db"
    with closing(sqlite3.connect(backup)) as target:
        await gh.db.conn.backup(target)
    await gh.db.close()
    gh.path = backup
    await gh.open()
    assert "unconfirmed" in await gh.call()
    assert gh.submitted == ["original"] and not gh.resources


@pytest.mark.parametrize("cut", ["before-send", "before-save", "after-save"])
async def test_untrusted_commit_stops_generation_then_recovers_from_disk(gh, monkeypatch, cut):
    from server.service_health import ServiceUnavailable

    class ProcessExit(Exception):
        pass

    def stop(code):
        assert code == 70
        raise ProcessExit()

    monkeypatch.setattr(gh.db.health, "_exit_process", stop)
    original, stamp = await gh.grant()
    commit = gh.db.conn.commit
    attempted = None

    async def lose_ack():
        nonlocal attempted
        cursor = await gh.db.conn.execute(
            "SELECT last_refresh_error_code, secret_encrypted FROM connector_installations "
            "JOIN connector_installation_secrets ON installation_id=id WHERE id=?", (gh.iid,),
        )
        async with cursor:
            marker, encrypted = await cursor.fetchone()
            reserved = marker == "github_rotation_unconfirmed"
        if cut == "before-send" and reserved:
            await commit()
            raise OSError("lost preparation acknowledgment")
        if gh.submitted and not reserved:
            attempted = encrypted
            if cut == "after-save":
                await commit()
            raise OSError("lost authorization acknowledgment")
        await commit()

    async def refresh():
        return httpx.Response(200, json=pair(1))

    gh.refresh = refresh
    monkeypatch.setattr(gh.db.conn, "commit", lose_ack)
    try:
        with pytest.raises(ProcessExit):
            await gh.manager.get_access_token(gh.iid, gh.owner)
        assert gh.db.health.state == "fatal"
        assert not gh.manager.drain_blockers()
        with pytest.raises(ServiceUnavailable):
            await gh.manager.get_access_token(gh.iid, gh.owner)
    finally:
        # Simulate process loss, bypassing normal close on untrusted storage.
        await gh.db.conn.close()
        await gh.open()
    if cut == "after-save":
        saved, current = await gh.grant()
        assert saved == attempted and saved != original
        assert await gh.db.connector_grant_state(gh.iid, gh.owner, stamp) == "obsolete"
        assert await gh.db.connector_grant_state(gh.iid, gh.owner, current) == "current"
        assert (await gh.row())["last_refresh_error_code"] is None
        key = await UserManager(gh.db).data_key_for(gh.owner)
        tokens = json.loads(decrypt(saved, key))
        assert (tokens["access_token"], tokens["refresh_token"]) == ("access-1", "refresh-1")
        assert await gh.call() == "[]"
        assert gh.resources == ["Bearer access-1"]
    else:
        await gh.assert_blocked(original, stamp)
        assert "unconfirmed" in await gh.call() and not gh.resources
    assert not gh.manager.drain_blockers()
    assert gh.submitted == ([] if cut == "before-send" else ["original"])


@pytest.mark.parametrize("change", ["reconnect", "delete"])
async def test_waiter_does_not_deliver_a_superseded_shared_token(gh, monkeypatch, change):
    checking, allow = asyncio.Event(), asyncio.Event()
    read = gh.db.connector_grant_state

    async def hold_delivery(*args):
        checking.set()
        await allow.wait()
        return await read(*args)

    async def refresh():
        return httpx.Response(200, json=pair(1))

    gh.refresh = refresh
    monkeypatch.setattr(gh.db, "connector_grant_state", hold_delivery)
    call = asyncio.create_task(gh.call())
    try:
        await asyncio.wait_for(checking.wait(), 3)
        if change == "delete":
            await gh.manager.delete_installation(gh.iid, gh.owner)
        else:
            await gh.install("replacement", "another", time.time() + 3600)
    finally:
        allow.set()
        output = await call
    assert output.startswith("Error:") and gh.submitted == ["original"] and not gh.resources


@pytest.mark.parametrize("change", ["cancel-one", "cancel-all", "disable", "replace", "delete", "save-failure"])
async def test_rotation_owner_survives_waiters_and_checks_authority(gh, change, monkeypatch, caplog):
    entered, release = asyncio.Event(), asyncio.Event()

    async def refresh():
        entered.set()
        await release.wait()
        return httpx.Response(200, json=pair(1))

    gh.refresh = refresh
    waiters = [asyncio.create_task(gh.manager.get_access_token(gh.iid, gh.owner)) for _ in range(2)]
    stopping = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        waiters[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiters[0]
        if change in ("cancel-all", "save-failure"):
            waiters[1].cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiters[1]
            if change == "save-failure":
                original, stamp = await gh.grant()
                async with gh.db.transaction() as tx:
                    await tx.execute("CREATE TRIGGER refuse BEFORE UPDATE ON connector_installation_secrets "
                                     "BEGIN SELECT RAISE(ABORT, 'refused'); END")
                rejected = capture_rejected_secret(monkeypatch, gh.db.conn, gh.iid, original)
            stopping = asyncio.create_task(gh.db.close() if change == "save-failure" else gh.manager.shutdown())
            await asyncio.sleep(0)
            assert not stopping.done() and gh.manager.drain_blockers()
        elif change == "disable":
            await gh.db.update_user_field(gh.owner, disabled_at="now")
        elif change == "delete":
            await gh.db.delete_connector_installation(gh.iid)
        elif change == "replace":
            # Another writer has replaced the grant without taking the old manager's lock.
            other = ConnectorManager(gh.db)
            await other.complete_install(kind="github", user_id=gh.owner,
                                         token_set=OAuthTokenSet("replacement", None, 0))
    finally:
        release.set()
        _, result = await asyncio.gather(*waiters, return_exceptions=True)
        if stopping is not None:
            if change == "save-failure":
                with pytest.raises(RuntimeError, match="connection kept open") as failed:
                    await stopping
                assert "during shutdown" in str(failed.value.__cause__)
            else:
                await stopping
    assert gh.submitted == ["original"] and not gh.manager.drain_blockers()
    if change == "cancel-one":
        assert result["access_token"] == "access-1"
    elif change == "cancel-all":
        await gh.db.close()
        await gh.open()
        assert (await gh.manager.get_access_token(gh.iid, gh.owner))["access_token"] == "access-1"
    else:
        assert isinstance(result, BaseException)
        if change == "replace":
            assert (await gh.manager.get_access_token(gh.iid, gh.owner))["access_token"] == "replacement"
        elif change == "delete":
            assert await gh.row() is None
        elif change == "save-failure":
            await gh.assert_blocked(original, stamp)
            assert len(rejected) == 1 and "sqlite3.IntegrityError: refused" in caplog.text
            assert all(blob[32:64] not in caplog.text for blob in (original, rejected[0]))
        else:
            assert (await gh.row())["last_refresh_error_code"] == "github_rotation_unconfirmed"


async def test_local_configuration_failure_keeps_next_call_eligible(gh):
    await gh.manager.set_client_creds("github", "cid", "  ")
    assert "configuration" in await gh.call()
    assert not gh.manager.drain_blockers()
    assert not gh.submitted and (await gh.row())["last_refresh_error_code"] is None
    await gh.manager.set_client_creds("github", "cid", "secret")
    assert "unconfirmed" in await gh.call()
    assert gh.submitted == ["original"]


@pytest.mark.parametrize("operation", ["list_repos", "create_issue", "comment"])
async def test_resource_attempts_after_rotation(gh, operation):
    async def refresh():
        return httpx.Response(200, json=pair(1))

    async def busy(request):
        return httpx.Response(503, headers={"Retry-After": "0"})

    gh.refresh, gh.resource = refresh, busy
    args = {"list_repos": (), "create_issue": ("org/project", "title"), "comment": ("org/project", 1, "body")}
    output = await gh.call(operation, *args[operation])
    if operation != "list_repos":
        assert "outcome_unknown" in output
    assert gh.submitted == ["original"]
    assert gh.resources == ["Bearer access-1"] * (3 if operation == "list_repos" else 1)


@pytest.mark.parametrize("operation,status", [("list_repos", 403), ("create_issue", 422), ("comment", 404)])
async def test_github_rejection_does_not_publish_provider_content(gh, metrics, caplog, operation, status):
    async def refresh():
        return httpx.Response(200, json=pair(1))

    async def rejected(request):
        return httpx.Response(status, text=f"private-diagnostic {request.headers['Authorization']}")

    gh.refresh, gh.resource = refresh, rejected
    args = {"list_repos": (), "create_issue": ("org/project", "title"), "comment": ("org/project", 1, "body")}
    output = await gh.call(operation, *args[operation])
    assert gh.resources == ["Bearer access-1"] and gh.submitted == ["original"]
    await metrics.drain()
    events = await (await metrics.conn.execute("SELECT kind, error_code, detail FROM events")).fetchall()
    assert [(kind, code) for kind, code, _ in events if kind.startswith("connector")] == [("connector_call", "http")]
    for secret in ("private-diagnostic", "access-1", "refresh-1"):
        assert secret not in output + caplog.text + repr(events)
    assert "rejected" in output and f"HTTP {status}" in output and "outcome_unknown" not in output


@pytest.mark.parametrize("reauthorize", [False, True])
async def test_failed_local_save_respects_current_grant(gh, monkeypatch, caplog, reauthorize):
    from server.session_manager import session_manager

    old, refresh_token, new, rotated = (word * 24 for word in (
        "previous-access-", "previous-refresh-", "replacement-access-", "replacement-refresh-",
    ))
    assert (await gh.install(old, refresh_token))["id"] == gh.iid
    original, stamp = await gh.grant()

    async def refresh():
        return httpx.Response(200, json={**pair(1), "access_token": new, "refresh_token": rotated})

    gh.refresh = refresh
    async with gh.db.transaction() as tx:
        await tx.execute("CREATE TRIGGER refuse AFTER UPDATE ON connector_installation_secrets "
                         "BEGIN SELECT RAISE(ABORT, 'rotation save refused'); END")
    rejected = capture_rejected_secret(monkeypatch, gh.db.conn, gh.iid, old, refresh_token, new, rotated, original)

    async def check_tool():
        output = await gh.call()
        assert "unconfirmed" in output and "reconnect" in output
        await gh.assert_blocked(original, stamp)
        assert gh.submitted == [refresh_token] and not gh.resources
        return output

    if reauthorize:
        # The installation lock is released before notification and waiter delivery.
        notifying, resume = asyncio.Event(), asyncio.Event()

        async def pause_notice(message):
            if not notifying.is_set():
                notifying.set()
                await resume.wait()

        session_manager.on_broadcast("failed-save", pause_notice, gh.owner)
        pending = asyncio.create_task(gh.call())
        try:
            await asyncio.wait_for(notifying.wait(), 3)
            assert gh.manager.drain_blockers()
            assert await gh.db.connector_grant_state(gh.iid, gh.owner, stamp) == "rotation_unconfirmed"
            async with gh.db.transaction() as tx:
                await tx.execute("DROP TRIGGER refuse")
            assert (await gh.reconnect("fresh"))["installation_id"] == gh.iid
        finally:
            session_manager.remove_broadcast("failed-save")
            resume.set()
            outputs = await pending
        assert "unknown" in outputs and "reconnect" not in outputs
        assert not gh.resources and not gh.manager.drain_blockers()
        assert await gh.db.connector_grant_state(gh.iid, gh.owner, stamp) == "obsolete"
        assert await gh.call() == "[]"
        assert gh.resources == ["Bearer fresh"] and gh.submitted == [refresh_token]
    else:
        outputs = await check_tool()
        outputs += await check_tool()
        await gh.db.close()
        await gh.open()
        outputs += await check_tool()
    assert len(rejected) == 1 and rejected[0] != original
    diagnostic = "\n".join(record.getMessage() for record in caplog.records
                           if record.name == "server.connector_manager")
    assert "sqlite3.IntegrityError: rotation save refused" in diagnostic
    for value in (old, refresh_token, new, rotated, original, rejected[0]):
        for fragment in (value[:24], value[len(value) // 2:][:24], value[-24:]):
            assert fragment not in outputs + caplog.text
