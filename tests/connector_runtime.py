"""Controlled host/provider HTTP and clocks for real connector wrapper tests."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import httpx._api
import pytest

from server.mcp_servers.connectors import _shared, github


def patch_resource(monkeypatch, handler):
    """Expose the actual HTTPX provider request to the tool projection fixtures."""
    client = httpx.AsyncClient

    def build(**options):
        def dispatch(request):
            return handler(
                request.method, str(request.url.copy_with(query=None)),
                headers=request.headers, params=dict(request.url.params),
                json=json.loads(request.content) if request.content else None,
                follow_redirects=options.get("follow_redirects"),
            )

        return client(**options, transport=httpx.MockTransport(dispatch))

    monkeypatch.setattr(httpx, "AsyncClient", build)


@asynccontextmanager
async def connector_run(db, agent, *, input_gate=None):
    """Capture the same Agent selection and HTTP routes as a session Run."""
    from server.db.tool_grants import ToolGrant
    from server.harness.assembly import select_mcp_servers
    from server.mcp_identity import register_run, revoke_run

    sid, lease = uuid4().hex, uuid4().hex
    owner = agent["user_id"]
    grant = ToolGrant(db, agent["id"], owner, frozenset(), lambda: None, lambda: True)
    await db.capture_run_agent(grant)
    entries = select_mcp_servers(
        [], grant.connectors, {}, sid, owner, run_lease_id=lease, transport_only=input_gate is not None,
    ).entries
    routes = frozenset((urlsplit(e.url).path, e.installation_id) for e in entries)
    register_run(lease, sid, owner, None, input_gate=input_gate, tools=grant, input_routes=routes)
    try:
        yield entries
    finally:
        revoke_run(lease)


@contextmanager
def connector_entry(entry, name="request"):
    """Enter a selected host tool for tests that control the loopback hop."""
    from server.mcp_identity import (
        entered_tool,
        reset_current_scope,
        set_current_scope,
        verify,
    )

    marker = set_current_scope(verify(entry.credential))
    try:
        with entered_tool(urlsplit(entry.url).path.split("/")[-2], name):
            yield
    finally:
        reset_current_scope(marker)


def capture_rejected_secret(monkeypatch, connection, installation_id, *secrets):
    """Attach the rejected encrypted value and synthetic context to a real SQLite write failure."""
    execute = connection.execute
    rejected = []

    async def with_context(sql, parameters=()):
        try:
            return await execute(sql, parameters)
        except sqlite3.IntegrityError as error:
            encrypted, = (value for value in parameters if value != installation_id)
            rejected.append(encrypted)
            error.add_note(" ".join((*secrets, encrypted)))
            raise

    monkeypatch.setattr(connection, "execute", with_context)
    return rejected


@pytest.fixture
async def metrics(tmp_path, monkeypatch):
    import server.monitor

    store = server.monitor.MetricsStore(str(tmp_path / "metrics.db"))
    await store.initialize()
    monkeypatch.setattr(server.monitor, "monitor", store)
    yield store
    await store.stop()


@pytest.fixture
def connector_tool(request):
    """Resolve the tool when the case runs, including after a namespace reload."""
    namespace, name = request.param
    return getattr(namespace, name)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 0.0

        def __init__(self):
            self.waits = []

        def monotonic(self):
            return self.now

        def time(self):
            return 1_700_000_000 + self.now

        async def sleep(self, delay):
            self.waits.append(delay)
            self.now += delay

    clock = Clock()
    monkeypatch.setattr(_shared, "time", clock)
    monkeypatch.setattr(github, "time", clock)
    monkeypatch.setattr(_shared, "asyncio", SimpleNamespace(sleep=clock.sleep, timeout=asyncio.timeout))
    return clock


@pytest.fixture
def provider_transport(monkeypatch):
    """Only replace host/provider HTTP; token resolution and policy stay real."""
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://host.invalid")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "host-token")
    monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "installation-original")
    original_sync, original_async = httpx.Client, httpx.AsyncClient

    def install(handler, *, token_handler=None):
        reconnects = []

        def route(request):
            if request.url.host == "host.invalid":
                if request.url.path.endswith("/token"):
                    if token_handler is not None:
                        return token_handler(request)
                    return httpx.Response(200, json={
                        "access_token": "provider-token", "grant_stamp": "original-grant",
                        "api_base": "https://custom.invalid/v1",
                    })
                assert request.url.path.endswith("/mark-needs-reconnect")
                assert request.content == b'{"grant_stamp":"original-grant"}'
                reconnects.append(request)
                return httpx.Response(200, json={"disposition": "applied"})
            assert request.headers["Authorization"] == "Bearer provider-token"
            return handler(request)

        transport = httpx.MockTransport(route)
        monkeypatch.setattr(httpx, "Client", lambda **kw: original_sync(**{**kw, "transport": transport}))
        monkeypatch.setattr(httpx._api, "Client", httpx.Client)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original_async(**{**kw, "transport": transport}))
        return reconnects

    return install
