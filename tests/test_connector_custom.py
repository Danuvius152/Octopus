"""Custom (user-defined) connectors (connectors.md custom-connectors): the
generic OAuth provider, CustomConnector, resolve_connector merge, and the
manager's create/delete."""

from __future__ import annotations

import asyncio
import datetime as dt
import gzip
import json
import logging
import time
import zlib

import httpx
import pytest

from server.connector_manager import ConnectorError, ConnectorManager
from server.connectors.base import ConnectorInstallation
from server.connectors.custom import (
    CustomConnector,
    GenericOAuthProvider,
    resolve_connector,
)
from server.connectors.errors import ConnectorTokenError
from server.database import Database
from server.oauth_providers import OAuthTokenSet
from tests.accounts import create_account


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.initialize()
    yield d
    await d.close()


def _row(**over):
    base = dict(
        kind="linear",
        display_name="Linear",
        authorize_url="https://linear.app/oauth/authorize",
        token_url="https://api.linear.app/oauth/token",
        scopes=["read", "write"],
        pkce=True,
        api_base="https://api.linear.app/graphql",
    )
    base.update(over)
    return base


@pytest.fixture(params=["exchange", "refresh"])
def grant(request):
    return request.param


@pytest.fixture
def token_request(grant, monkeypatch):
    client = httpx.AsyncClient
    provider = CustomConnector(_row(token_url="https://provider.test/token?key=private-query")).oauth

    async def send(response, *, header_delay=0):
        async def respond(request):
            if header_delay:
                await asyncio.sleep(header_delay)
            return response

        transport = httpx.MockTransport(respond)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(**kw, transport=transport))
        if grant == "refresh":
            return await provider.refresh(client_id="cid", client_secret="csec", refresh_token="old")
        return await provider.exchange_code(
            client_id="cid", client_secret="csec", code="c", redirect_uri="r", code_verifier="v", state="s",
        )

    return send


# --- generic OAuth provider ------------------------------------------------


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("encoding", ["identity", "gzip", "deflate"])
async def test_token_response_decoded_limit(token_request, grant, status, encoding):
    payload = b'{"access_token":"ok"}' if status == 200 else b'{"error":"invalid_grant"}'

    def response(size):
        data = payload.ljust(size)
        if encoding == "gzip":
            data = gzip.compress(data)
        elif encoding == "deflate":
            data = zlib.compress(data)
        return httpx.Response(status, headers={"Content-Encoding": encoding}, stream=httpx.ByteStream(data))

    limit = 1024 * 1024
    if status == 200:
        assert (await token_request(response(limit))).access_token == "ok"
    else:
        with pytest.raises(ConnectorTokenError) as refusal:
            await token_request(response(limit))
        assert refusal.value.kind == ("reconnect" if grant == "refresh" else "permission")

    oversized = response(limit + 1)
    with pytest.raises(ConnectorTokenError) as failure:
        await token_request(oversized)
    assert failure.value.kind == "temporary"
    assert oversized.is_closed


async def test_incomplete_gzip_refusal_is_temporary(token_request):
    data = gzip.compress(b'{"error":"invalid_grant"}')[:-1]
    response = httpx.Response(400, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(data))
    with pytest.raises(ConnectorTokenError) as failure:
        await token_request(response)
    assert failure.value.kind == "temporary"
    assert response.is_closed


async def test_token_deadline_spans_headers_and_body(token_request, monkeypatch):
    monkeypatch.setattr("server.connectors.custom._TIMEOUT", 0.2)

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"access_token":'
            await asyncio.sleep(0.13)
            yield b'"ok"}'

    fast = httpx.Response(200, stream=SlowBody())
    assert (await token_request(fast)).access_token == "ok"
    slow = httpx.Response(200, stream=SlowBody())
    with pytest.raises(ConnectorTokenError) as failure:
        await token_request(slow, header_delay=0.13)
    assert failure.value.kind == "temporary"
    assert slow.is_closed


async def test_cancel_token_read_closes_response(token_request):
    reading = asyncio.Event()

    class HeldBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"access_token":'
            reading.set()
            await asyncio.Event().wait()

    response = httpx.Response(200, stream=HeldBody())
    task = asyncio.create_task(token_request(response))
    try:
        await asyncio.wait_for(reading.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert response.is_closed


def test_generic_authorize_url_pkce():
    p = GenericOAuthProvider(
        kind="x", authorize_url="https://x/auth", token_url="t",
        default_scopes=["a", "b"], pkce=True,
    )
    url = p.build_authorize_url(
        client_id="cid", redirect_uri="https://app/cb", code_challenge="chal", state="s"
    )
    assert "client_id=cid" in url and "response_type=code" in url
    assert "scope=a+b" in url
    assert "code_challenge=chal" in url and "code_challenge_method=S256" in url


def test_generic_authorize_url_no_pkce_and_existing_query():
    p = GenericOAuthProvider(
        kind="x", authorize_url="https://x/auth?foo=1", token_url="t",
        default_scopes=[], pkce=False,
    )
    url = p.build_authorize_url(
        client_id="cid", redirect_uri="https://app/cb", code_challenge="chal", state="s"
    )
    assert "code_challenge" not in url
    assert "&client_id=cid" in url  # appended with & since URL already has ?


@pytest.mark.parametrize("duration", [3600, "3600"])
async def test_generic_token_response(token_request, duration):
    now = time.time()
    ts = await token_request(httpx.Response(200, json={
        "access_token": "at", "refresh_token": "rt", "expires_in": duration,
        "scope": "read,write offline", "token_type": "bearer",
    }))
    assert ts.access_token == "at" and ts.refresh_token == "rt"
    assert ts.scopes == ["read", "write", "offline"] and ts.token_type == "bearer"
    assert now + 3600 <= ts.expires_at_epoch <= time.time() + 3600


async def test_generic_optional_fields(token_request, grant):
    ts = await token_request(httpx.Response(200, json={"access_token": "at2"}))
    assert ts.access_token == "at2" and ts.expires_at_epoch == 0
    assert ts.scopes == [] and ts.token_type == "Bearer"
    assert ts.refresh_token == ("old" if grant == "refresh" else None)


async def test_generic_keeps_token_url_and_provider_phrase_out_of_logs(token_request, caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    response = httpx.Response(400, json={"error": "invalid_client"},
                              extensions={"reason_phrase": b"private-phrase"})
    with pytest.raises(ConnectorTokenError) as failed:
        await token_request(response)
    assert response.request.url.params["key"] == "private-query"
    assert (failed.value.kind, failed.value.code) == ("configuration", "invalid_client")
    logging.getLogger("httpx").info("unrelated request")
    assert "unrelated request" in caplog.text
    assert "private-query" not in caplog.text and "private-phrase" not in caplog.text


@pytest.mark.parametrize("body", [
    [], {}, {"access_token": []}, {"access_token": ""}, {"access_token": " "},
    {"access_token": "bad\nheader"}, {"access_token": "汉"},
    *[{"access_token": "private-response", key: value} for key, values in (
        ("refresh_token", [None, "", [], "  ", "\ud800"]),
        ("token_type", [None, [], "", "Basic"]),
        ("scope", [None, [], False, "\ud800", "a\0b"]),
        ("expires_in", [None, [], False, True, 0, "0", -1, "-2", 1.5, "", "1.5", "bad", 10**12, "9" * 5000]),
        ("error", [None, False, ""]),
    ) for value in values],
])
async def test_generic_rejects_malformed_token_response(token_request, body):
    response = httpx.Response(200, content=json.dumps(body))
    with pytest.raises(ConnectorTokenError) as failed:
        await token_request(response)
    assert (failed.value.kind, failed.value.code) == ("unknown", "invalid_response")
    assert "private-response" not in str(failed.value)


async def test_generic_exchange_accepts_created_but_refresh_requires_ok(token_request, grant):
    response = httpx.Response(201, json={"access_token": "at", "scope": ""})
    if grant == "exchange":
        ts = await token_request(response)
        assert ts.access_token == "at" and ts.scopes == []
    else:
        with pytest.raises(ConnectorTokenError) as failed:
            await token_request(response)
        assert failed.value.kind == "unknown"


@pytest.mark.parametrize("status,content", [
    (200, b'{"access_token":"private-value", "access_token":"other"}'),
    (400, b'{"error":"invalid_client", "error":"invalid_grant"}'),
    (200, b'{"access_token":"private-value"'),
])
async def test_generic_ambiguous_or_incomplete_response_is_unknown(token_request, status, content):
    with pytest.raises(ConnectorTokenError) as failed:
        await token_request(httpx.Response(status, content=content))
    assert failed.value.kind == "unknown" and "private-value" not in str(failed.value)


@pytest.mark.parametrize("extension", [b"NaN", b"Infinity", b"-Infinity", b'"\xed\xa0\x80"'])
async def test_generic_rejects_invalid_json_even_in_extensions(token_request, extension):
    raw = b'{"access_token":"private-access","extra":[' + extension + b']}'
    with pytest.raises(ConnectorTokenError) as failed:
        await token_request(httpx.Response(200, content=raw))
    assert (failed.value.kind, failed.value.code) == ("unknown", "invalid_response")


async def test_generic_accepts_utf8_extensions_with_bom(token_request):
    raw = '{"access_token":"at","extra":["中文",1.5,null]}'.encode("utf-8-sig")
    assert (await token_request(httpx.Response(200, content=raw))).access_token == "at"


# --- CustomConnector -------------------------------------------------------


def test_custom_connector_shape():
    c = CustomConnector(_row())
    assert c.kind == "linear" and c.display_name == "Linear"
    assert c.is_custom is True and c.tools == ("request",)
    assert c.mcp_module == "server.mcp_servers.connectors.custom"
    inst = ConnectorInstallation(id="abcdef123456", kind="linear", label="Linear")
    entry = c.mcp_entry(inst, {"OCTOPUS_API_BASE": "x", "PYTHONPATH": "p"})
    assert entry["args"] == ["-m", "server.mcp_servers.connectors.custom"]
    assert entry["env"]["OCTOPUS_INSTALLATION_ID"] == "abcdef123456"
    assert "OCTOPUS_CONNECTOR_API_BASE" not in entry["env"]
    assert c.mcp_key(inst) == "linear_abcdef"


@pytest.mark.asyncio
async def test_custom_connector_identity_is_display_name():
    ext, label = await CustomConnector(_row()).fetch_external_identity(
        OAuthTokenSet("at", None, 0.0)
    )
    assert ext == "" and label == "Linear"


# --- resolve_connector (built-in vs custom vs none) -----------------------


@pytest.mark.asyncio
async def test_resolve_connector(db):
    assert (await resolve_connector(db, "github")).kind == "github"
    assert await resolve_connector(db, "ghost") is None
    now = dt.datetime.now(dt.UTC).isoformat()
    await db.create_custom_connector(
        kind="linear", display_name="Linear", authorize_url="a", token_url="t",
        scopes=["x"], pkce=True, api_base="https://api.linear.app",
        client_id="cid", client_secret_encrypted="ciphertext", now=now,
    )
    c = await resolve_connector(db, "linear")
    assert isinstance(c, CustomConnector) and c.kind == "linear"


# --- manager create / delete ----------------------------------------------


@pytest.mark.asyncio
async def test_manager_create_and_delete_custom(db):
    m = ConnectorManager(db)
    await m.create_custom_connector(
        kind="Linear",  # mixed case → lowercased
        display_name="Linear",
        authorize_url="https://l/auth",
        token_url="https://l/tok",
        scopes=["read"],
        pkce=True,
        api_base="https://api.linear.app",
        client_id="cid",
        client_secret="csec",
    )
    cat = {c["kind"]: c for c in await m.catalog()}
    assert cat["linear"]["custom"] is True
    assert cat["linear"]["available"] is True  # creds stored during create
    assert await m.resolve_client_creds("linear") == ("cid", "csec")

    # Duplicate, built-in collision, and bad slug all rejected.
    for kind in ("linear", "github", "Bad Slug!"):
        with pytest.raises(ConnectorError):
            await m.create_custom_connector(
                kind=kind, display_name="x", authorize_url="a", token_url="t",
                scopes=[], pkce=False, api_base="b", client_id="i", client_secret="s",
            )

    # Delete tears down definition + creds.
    await m.delete_custom_connector("linear")
    assert await resolve_connector(db, "linear") is None
    assert await m.resolve_client_creds("linear") is None
    with pytest.raises(ConnectorError):
        await m.delete_custom_connector("linear")


@pytest.mark.asyncio
async def test_delete_custom_cascades_installations(db):
    owner, _ = await create_account(db)
    m = ConnectorManager(db)
    await m.create_custom_connector(
        kind="linear", display_name="Linear", authorize_url="https://l/auth", token_url="https://l/tok",
        scopes=[], pkce=False, api_base="https://api.linear.app",
        client_id="cid", client_secret="csec",
    )
    inst = await m.complete_install(
        kind="linear", token_set=OAuthTokenSet("at", "rt", time.time() + 3600), user_id=owner["id"],
    )
    assert inst["user_id"] == owner["id"]
    assert await m.get_installation(inst["id"]) is not None
    await m.delete_custom_connector("linear")
    # Installation of that kind is gone too.
    assert await m.get_installation(inst["id"]) is None
