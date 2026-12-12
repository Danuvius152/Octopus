"""Signed rejection diagnoses distinguish lifecycle reasons without payloads."""

import httpx
import pytest

from server import deps, mcp_identity
from server.database import Database
from server.mcp_http import _ScopeMiddleware
from server.users import UserManager


@pytest.fixture
async def active_account():
    db = Database(":memory:")
    await db.initialize()
    users = UserManager(db)
    deps.set_user_manager(users)
    try:
        yield await users.create_user(username="owner", password="test-password")
    finally:
        await db.close()


@pytest.mark.parametrize("reason", ["missing_bearer", "invalid_signature", "closed_work", "missing_run_lease", "retired_run_lease", "mismatched_run_lease", "owner_unavailable", "live"])
async def test_rejection_reason_keeps_authority_and_logs_only_verified_correlation(monkeypatch, caplog, reason, active_account):
    monkeypatch.setattr(mcp_identity, "_run_leases", {})
    monkeypatch.setattr(mcp_identity, "_closed_works", set())
    session, lease, work, owner = "signed-session", "signed-run", "signed-work", active_account["id"]
    token = mcp_identity.mint(session, user_id=owner, run_lease_id=lease, work_id=work)
    if reason == "missing_bearer":
        token = None
    elif reason == "invalid_signature":
        token = "unverified-caller.unverified-install.unverified-user." + "0" * 64
    elif reason == "closed_work":
        mcp_identity.close_work(work)
    elif reason == "missing_run_lease":
        token = mcp_identity.mint(session, user_id=owner, work_id=work)
    elif reason == "mismatched_run_lease":
        mcp_identity.register_run(lease, "another-session", "another-owner", work)
    elif reason == "owner_unavailable":
        token = mcp_identity.mint(session)
    elif reason == "live":
        mcp_identity.register_run(lease, session, owner, work)
    reached = []

    async def downstream(scope, receive, send):
        reached.append(mcp_identity.current_scope())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = _ScopeMiddleware(downstream, "test")
    headers = {"Authorization": "Bearer " + token} if token else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/mcp", headers=headers, content="SECRET-TOOL-ARGUMENTS")
    assert response.status_code == (200 if reason == "live" else 401)
    assert len(reached) == (1 if reason == "live" else 0)
    assert mcp_identity.current_scope() is None
    if reason != "live":
        assert "reason=" + reason in caplog.text
        if reason not in {"missing_bearer", "invalid_signature"}:
            assert "session=" + session in caplog.text
    assert "SECRET-TOOL-ARGUMENTS" not in caplog.text
    assert "unverified-caller" not in caplog.text
    if token:
        assert token not in caplog.text


async def test_input_lease_requires_the_selected_mount_and_installation(active_account, monkeypatch):
    monkeypatch.setattr(mcp_identity, "_run_leases", {})
    owner = active_account["id"]

    async def authorize():
        pytest.fail("Mount selection must precede tool dispatch")

    gate = mcp_identity.McpInputGate(mcp_identity.McpInputBinding("input", "fixture"), authorize)
    routes = frozenset({("/mcp/bg/mcp", None), ("/mcp/custom/mcp", "selected")})
    mcp_identity.register_run("run", "session", owner, None, input_gate=gate, input_routes=routes)
    mcp_identity.register_run("empty", "session", owner, None, input_gate=gate)
    reached = []

    async def downstream(scope, receive, send):
        reached.append(mcp_identity.current_scope().installation_id)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def status(namespace, installation=None, lease="run", *, transport_only=True):
        app = _ScopeMiddleware(downstream, namespace)
        token = mcp_identity.mint("session", installation, owner, run_lease_id=lease, transport_only=transport_only)
        assert mcp_identity.verify(token, transport_only=not transport_only) is None
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/mcp", headers={"Authorization": f"Bearer {token}"})
            return response.status_code

    assert await status("bg", lease="empty") == 401
    assert await status("custom") == 401
    assert await status("custom", "different") == 401
    assert await status("bg", "selected") == 401
    assert await status("custom", "selected") == 200
    assert await status("bg") == 200
    gate.seal()
    assert await status("bg", transport_only=False) == 401
    mcp_identity.register_run("legacy", "session", owner, None)
    assert await status("bg", lease="legacy") == 401
    assert await status("bg", lease="legacy", transport_only=False) == 200
    assert reached == ["selected", None, None]


async def test_non_ascii_header_signature_is_rejected_by_the_mounted_namespace():
    from server.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/mcp/bg/mcp", headers=[(b"authorization", b"Bearer session..." + b"\xff" * 64)])
    assert response.status_code == 401
