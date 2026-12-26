"""Request identity uses the app's dependency wiring and real account tokens."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server import deps
from server.database import Database
from server.users import UserManager


@pytest.fixture
async def identities():
    database = Database(":memory:")
    await database.initialize()
    users = UserManager(database)
    app = FastAPI()

    @app.get("/current")
    async def current(user: deps.CurrentUser):
        return {"user_id": user["id"]}

    @app.get("/scope")
    async def scope(user_id: deps.ScopeUser):
        return {"user_id": user_id}

    # This is the sole override; account resolution and MCP authorization stay real.
    app.dependency_overrides[deps.get_user_manager] = lambda: users
    try:
        owner = await users.create_user(username="request-owner", password="test-password")
        token = await users.issue_token(owner["id"])
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://identity") as client:
            yield client, users, owner, token
    finally:
        await database.close()


@pytest.mark.parametrize("presentation", ["header", "query", "cookie"])
async def test_both_identity_dependencies_use_the_same_manager_override(identities, presentation):
    client, _users, owner, token = identities
    request = {
        "header": {"headers": {"Authorization": "Bearer " + token}},
        "query": {"params": {"token": token}},
        "cookie": {"headers": {"Cookie": "octopus_app_token=" + token}},
    }[presentation]
    responses = [await client.get(path, **request) for path in ("/current", "/scope")]
    assert [response.status_code for response in responses] == [200, 200]
    assert [response.json() for response in responses] == [{"user_id": owner["id"]}] * 2


@pytest.mark.parametrize("refusal", ["missing", "invalid", "revoked", "disabled"])
async def test_the_override_does_not_bypass_account_authority(identities, refusal):
    client, users, owner, token = identities
    if refusal == "revoked":
        await users.revoke_token(token)
    elif refusal == "disabled":
        await users.set_disabled(owner["id"], True)
    elif refusal == "invalid":
        token = "invalid-account-token"
    headers = {} if refusal == "missing" else {"Authorization": "Bearer " + token}
    for path in ("/current", "/scope"):
        response = await client.get(path, headers=headers)
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid token"}


@pytest.mark.parametrize("auth_header", [
    "Bearer",
    "Bearer ",
    "Bearer    ",
    "Bearer\t",
    "  Bearer   ",
    "bearer   ",
    "Bearer invalid-token",
])
async def test_explicit_bearer_never_falls_back_to_query_or_cookie(identities, auth_header):
    from fastapi import Request

    client, _users, _owner, token = identities
    headers = {"Authorization": auth_header, "Cookie": "octopus_app_token=" + token}
    params = {"token": token}
    for path in ("/current", "/scope"):
        response = await client.get(path, headers=headers, params=params)
        assert response.status_code == 401, (path, auth_header, response.text)
        assert response.json() == {"detail": "Invalid token"}
    raw_request = Request({
        "type": "http",
        "headers": [(b"authorization", auth_header.encode("latin-1")), (b"cookie", f"octopus_app_token={token}".encode("latin-1"))],
        "query_string": f"token={token}".encode("latin-1"),
    })
    expected = "invalid-token" if "invalid-token" in auth_header else ""
    assert deps.presented_token(raw_request) == expected


async def test_valid_bearer_wins_and_absent_or_non_bearer_keeps_fallback(identities):
    from fastapi import Request

    client, users, owner, owner_token = identities
    peer = await users.create_user(username="request-peer", password="test-password")
    peer_token = await users.issue_token(peer["id"])
    # Valid Bearer overrides lower-priority query and cookie from another account.
    for path in ("/current", "/scope"):
        response = await client.get(
            path,
            headers={"Authorization": "Bearer " + owner_token, "Cookie": "octopus_app_token=" + peer_token},
            params={"token": peer_token},
        )
        assert response.status_code == 200
        assert response.json() == {"user_id": owner["id"]}
    # Absent, empty, or non-Bearer Authorization keeps query -> cookie fallback.
    for headers in (
        {"Cookie": "octopus_app_token=" + owner_token},
        {"Authorization": "", "Cookie": "octopus_app_token=" + owner_token},
        {"Authorization": "Basic dXNlcjpwYXNz", "Cookie": "octopus_app_token=" + owner_token},
    ):
        for path in ("/current", "/scope"):
            by_query = await client.get(path, headers=headers, params={"token": peer_token})
            assert by_query.status_code == 200
            assert by_query.json() == {"user_id": peer["id"]}
            by_cookie = await client.get(path, headers=headers)
            assert by_cookie.status_code == 200
            assert by_cookie.json() == {"user_id": owner["id"]}
    req_empty = Request({
        "type": "http",
        "headers": [(b"authorization", b""), (b"cookie", f"octopus_app_token={owner_token}".encode("latin-1"))],
        "query_string": b"token=",
    })
    assert deps.presented_token(req_empty) == owner_token
    # Tab-delimited Bearer headers are rejected by both framework and direct extraction without fallback.
    tab_header = f"Bearer\t{owner_token}"
    for path in ("/current", "/scope"):
        tab_resp = await client.get(
            path,
            headers={"Authorization": tab_header, "Cookie": "octopus_app_token=" + owner_token},
            params={"token": owner_token},
        )
        assert tab_resp.status_code == 401
    tab_req = Request({
        "type": "http",
        "headers": [(b"authorization", tab_header.encode("latin-1")), (b"cookie", f"octopus_app_token={owner_token}".encode("latin-1"))],
        "query_string": f"token={owner_token}".encode("latin-1"),
    })
    assert deps.presented_token(tab_req) == ""
