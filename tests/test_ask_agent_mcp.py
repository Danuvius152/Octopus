"""Check delegation tool validation, loopback requests and REST admission responses."""

from __future__ import annotations

from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from mcp.server.fastmcp import Context

from server.database import Database
from server.delegations import (
    DELEGATION_ADMISSION_HEADER,
    DELEGATION_CALL_ID_HEADER,
    DelegationError,
)
from server.harness.tool_identity import decode_receipt
from server.mcp_identity import observe_call_effect
from server.mcp_servers.ask_agent import ask_agent
from server.routers import delegations
from tests.accounts import create_account


def _successful_reply(status, request_headers, **fields):
    body = {
        "delegation_id": "d1",
        "sub_session_id": "d1",
        "parent_session_id": "s",
        "target_agent_id": "agent-1",
        "target_agent_name": "Vera",
        "request": "r",
        "work_id": "work-01",
        "state": "running",
        "created_at": "2026-12-11T00:00:00+00:00",
        "finished_at": None,
        "error": None,
        "terminal_disposition": None,
        "terminal_delivery_error": None,
        "recording_state": "committed",
        **fields,
    }
    return httpx.Response(status, json=body, headers={DELEGATION_CALL_ID_HEADER: request_headers[DELEGATION_CALL_ID_HEADER]})


def _call(tool: str, **kwargs):
    """Invoke a FastMCP-wrapped tool function directly. Pattern lifted
    from tests/test_bg_tasks.py — FastMCP versions differ in whether
    they expose the raw callable or a `.fn` attribute. The parameter
    is named `tool` (not `name`) because the `ask_agent` tool itself
    takes a `name=` kwarg and `_call("ask_agent", name=...)` would
    otherwise collide."""
    from server.mcp_servers import ask_agent as srv

    fn = getattr(srv, tool)
    try:
        return fn(**kwargs)
    except TypeError:
        return fn.fn(**kwargs)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# ask_agent
# ---------------------------------------------------------------------------


async def test_ask_agent_misconfigured(monkeypatch):
    monkeypatch.delenv("OCTOPUS_API_BASE", raising=False)
    monkeypatch.delenv("OCTOPUS_SESSION_ID", raising=False)
    monkeypatch.delenv("OCTOPUS_AUTH_TOKEN", raising=False)
    out = await ask_agent(ctx=Context(), name="Vera", request="r")
    assert "misconfigured" in out.lower()


async def test_ask_agent_rejects_empty_request(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    out = await ask_agent(ctx=Context(), name="Vera", request="   ")
    assert "request" in out.lower() and "non-empty" in out.lower()


async def test_ask_agent_rejects_when_neither_id_provided(monkeypatch):
    """The merged `ask` tool requires exactly one of `name` or
    `delegation_id`. Neither set is an error."""
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    out = await ask_agent(ctx=Context(), request="r")
    assert "exactly one" in out.lower()
    # Whitespace-only ids count as not-set.
    out = await ask_agent(ctx=Context(), name="   ", delegation_id="   ", request="r")
    assert "exactly one" in out.lower()


async def test_ask_agent_rejects_when_both_ids_provided(monkeypatch):
    """Both set is also an error — can't simultaneously start fresh
    and continue the same delegation."""
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    out = await ask_agent(ctx=Context(), name="Vera", delegation_id="d1", request="r")
    assert "exactly one" in out.lower()


async def test_ask_agent_success(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    posted: dict = {}

    async def fake_post(self, url, *, json, headers):
        posted["url"] = url
        posted["body"] = json
        posted["headers"] = headers
        return _successful_reply(201, headers,
            delegation_id="abcd1234", sub_session_id="abcd1234", work_id="first-work", request="review the dashboard",
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    out = await ask_agent(
        ctx=Context(),
        name="vera",
        request="review the dashboard",
        files=["a.tsx", "b.tsx"],
    )
    # Request shape goes to /sessions/{sid}/delegations under the
    # OCTOPUS_SESSION_ID env, with auth header.
    assert posted["url"].endswith("/api/sessions/s/delegations")
    assert posted["body"] == {
        "agent_name": "vera",
        "request": "review the dashboard",
        "files": ["a.tsx", "b.tsx"],
    }
    assert posted["headers"]["Authorization"] == "Bearer t"
    # Tool's return text quotes the delegation id and target name so
    # the model can cite them back to the user.
    assert "abcd1234" in out
    assert "Vera" in out
    assert "agent-reply:Vera" in out
    assert "independent" in out and "release" in out and "read" in out
    receipt = decode_receipt("mcp__ask_agent__ask", out, False)
    assert receipt and receipt.delegation_id == "abcd1234" and receipt.work_id == "first-work"


async def test_ask_agent_omits_files_when_none(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    posted: dict = {}

    async def fake_post(self, url, *, json, headers):  # noqa: ARG001
        posted["body"] = json
        return _successful_reply(201, headers)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    await ask_agent(ctx=Context(), name="Vera", request="r")
    # `files` key is omitted entirely when the caller didn't pass any —
    # cleaner over the wire than an empty list.
    assert "files" not in posted["body"]


async def test_ask_agent_404_passes_through(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    class R:
        status_code = 404
        text = "No agent named 'ghost'"

        def json(self):
            return {}

    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=R()))
    out = await ask_agent(ctx=Context(), name="ghost", request="r")
    assert "ghost" in out.lower()


async def test_ask_agent_409_surfaced_with_reason(monkeypatch):
    """Cycle/depth/self errors come back as 409 with a server-side
    explanation — the tool should pass the reason through so the
    model can decide what to do next."""
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    class R:
        status_code = 409
        text = "Cycle rejected: target agent already in the caller chain"

        def json(self):
            return {}

    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=R()))
    out = await ask_agent(ctx=Context(), name="Octo", request="r")
    assert "cycle" in out.lower()


@pytest.mark.parametrize("mode", [{"name": "Vera"}, {"delegation_id": "original-delegation"}])
@pytest.mark.parametrize("status", [None, 302, 408, 500, 503])
async def test_ask_agent_unknown_write_outcome(monkeypatch, mode, status):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    retry_advice = "start a fresh delegation"
    if status is None:
        post = AsyncMock(side_effect=httpx.ReadTimeout(retry_advice))
    else:
        post = AsyncMock(return_value=httpx.Response(status, json={"detail": retry_advice}))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    with observe_call_effect() as effect:
        out = await ask_agent(ctx=Context(), request="r", **mode)

    assert effect.outcome == "unknown"
    assert "unconfirmed" in out
    assert "rejected" not in out and retry_advice not in out
    assert ("ReadTimeout" if status is None else f"HTTP {status}") in out
    assert decode_receipt("mcp__ask_agent__ask", out, False) is None
    post.assert_awaited_once()
    if "delegation_id" in mode:
        assert "`original-delegation`" in out
        assert "new round" in out
    else:
        assert "No round identity was returned" in out
        assert "original parent session and call record" in out
        assert "absence from the recent list" in out


@pytest.mark.parametrize(("mode", "status"), [({"name": "Vera"}, 201), ({"delegation_id": "d1"}, 200)])
@pytest.mark.parametrize(("state", "reason"), [
    ("completed", None),
    ("failed", "Worker stopped on an error"),
    ("cancelled", "Child request suppressed"),
    ("interrupted", "Server restarted"),
])
async def test_ask_agent_preserves_terminal_work_receipt(monkeypatch, mode, status, state, reason):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    async def fake_post(self, url, *, json, headers):
        return _successful_reply(
            status, headers, work_id="work-02", state=state, error=reason, terminal_disposition="stopped",
            terminal_delivery_error="Parent work closed before delivery",
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    with observe_call_effect() as effect:
        out = await ask_agent(ctx=Context(), request="r", **mode)

    assert effect.outcome is None
    assert f"Work state: `{state}`" in out
    if reason:
        assert reason in out
    assert "delivery: `stopped`" in out
    assert "Parent work closed before delivery" in out
    assert "running" not in out and "will arrive" not in out
    assert "review passed" not in out.lower()
    receipt = decode_receipt("mcp__ask_agent__ask", out, False)
    assert receipt and receipt.delegation_id == "d1" and receipt.work_id == "work-02"


@pytest.mark.parametrize("invalid_fields", [
    {"parent_session_id": "another-parent"}, {"sub_session_id": "another-child"},
    {"delegation_id": "another-child", "sub_session_id": "another-child"},
    {"work_id": "unknown"}, {"work_id": " "}, {"work_id": 123},
    {"state": "unknown"}, {"recording_state": "unconfirmed"}, {"request": "unrelated brief"},
])
async def test_ask_agent_retains_unknown_for_inconsistent_success_receipt(monkeypatch, invalid_fields):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    async def fake_post(self, url, *, json, headers):
        return _successful_reply(200, headers, **invalid_fields)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    with observe_call_effect() as effect:
        out = await ask_agent(ctx=Context(), delegation_id="d1", request="r")

    assert effect.outcome == "unknown" and "is unconfirmed" in out
    assert decode_receipt("mcp__ask_agent__ask", out, False) is None


# ---------------------------------------------------------------------------
# cancel_agent_task
# ---------------------------------------------------------------------------


def test_cancel_agent_task_404(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    class R:
        status_code = 404
        text = ""

    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    out = _call("cancel_agent_task", delegation_id="d1")
    assert "No delegation" in out


def test_cancel_agent_task_success(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    posted: dict = {}

    class R:
        status_code = 200

        def json(self):
            return {"state": "cancelled"}

    def fake_post(url, json=None, headers=None, timeout=None):  # noqa: ARG001
        posted["url"] = url
        posted["body"] = json
        return R()

    monkeypatch.setattr(httpx, "post", fake_post)
    out = _call(
        "cancel_agent_task", delegation_id="d1", reason="user stopped"
    )
    assert posted["url"].endswith(
        "/api/sessions/s/delegations/d1/cancel"
    )
    assert posted["body"] == {"reason": "user stopped"}
    assert "cancelled" in out


# ---------------------------------------------------------------------------
# list_agent_tasks
# ---------------------------------------------------------------------------


def test_list_agent_tasks_retains_early_active_work(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    rows = [{"delegation_id": "d", "work_id": str(i), "state": "completed"} for i in range(25)]
    rows.append({"delegation_id": "early", "work_id": "active", "state": "running"})
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json=rows))
    out = _call("list_agent_tasks")
    assert len(out.splitlines()) == 27
    assert "work_id=active" in out.splitlines()[-1]


def test_list_agent_tasks_empty(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    class R:
        status_code = 200

        def json(self):
            return []

    monkeypatch.setattr(httpx, "get", lambda *a, **k: R())
    out = _call("list_agent_tasks")
    assert "No delegations" in out


# ---------------------------------------------------------------------------
# ask_agent (continuation mode — delegation_id passed instead of name)
# ---------------------------------------------------------------------------


async def test_ask_agent_continue_routes_to_follow_up_endpoint(monkeypatch):
    """When `delegation_id` is set (and `name` is not), `ask` posts
    to the /follow-up endpoint and frames the return text as a
    continuation."""
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    posted: dict = {}

    async def fake_post(self, url, *, json, headers):  # noqa: ARG001
        posted["url"] = url
        posted["body"] = json
        return _successful_reply(
            200, headers, work_id="second-work", request="round 2", target_agent_name="Vera. work_id=display-only.\nReviewer",
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    out = await ask_agent(
        ctx=Context(),
        delegation_id="d1",
        request="round 2",
    )
    assert posted["url"].endswith(
        "/api/sessions/s/delegations/d1/follow-up"
    )
    assert posted["body"] == {"request": "round 2"}
    # No `agent_name` / `files` keys in the body for continuation mode.
    assert "agent_name" not in posted["body"]
    assert "files" not in posted["body"]
    # The return text frames it as a continuation, not a fresh ask.
    assert "Continued delegation" in out
    assert "Vera" in out
    assert "previous round" in out
    assert "agent-reply:Vera" in out
    receipt = decode_receipt("mcp__ask_agent__ask", out, False)
    assert receipt and receipt.delegation_id == "d1" and receipt.work_id == "second-work"


@pytest.mark.parametrize("follow_up", [False, True], ids=["new", "follow-up"])
@pytest.mark.parametrize(("status", "outcome", "new_status", "follow_up_status", "follow_up_header"), [
    (400, "rejected", 400, 400, None),
    (401, "rejected", 401, 401, None),
    (403, "rejected", 403, 403, None),
    (404, "rejected", 404, 404, "rejected"),
    (409, "rejected", 409, 409, "rejected"),
    (422, "rejected", 422, 422, None),
    (429, "rejected", 429, 429, None),
    (400, "unknown", 503, 503, None),
    (404, "unknown", 503, 404, None),
    (409, "unknown", 503, 409, None),
])
async def test_ask_agent_route_admission(
    monkeypatch, follow_up, status, outcome, new_status, follow_up_status, follow_up_header,
):
    app = FastAPI()
    app.include_router(delegations.router)
    responses = []

    async def observe(response):
        responses.append(response)

    client = partial(httpx.AsyncClient, transport=httpx.ASGITransport(app=app), event_hooks={"response": [observe]})
    monkeypatch.setattr(httpx, "AsyncClient", client)
    reason = "Fixture refused the round"
    error = DelegationError(reason, status_code=status, admission_uncertain=outcome == "unknown")
    method = "follow_up_delegation" if follow_up else "start_delegation"
    monkeypatch.setattr(delegations.delegation_manager, method, AsyncMock(side_effect=error))
    db = Database(":memory:")
    try:
        await db.initialize()
        _, token = await create_account(db)
        monkeypatch.setenv("OCTOPUS_API_BASE", "http://test")
        monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
        monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", token)
        mode = {"delegation_id": "d1"} if follow_up else {"name": "Vera"}
        with observe_call_effect() as effect:
            out = await ask_agent(ctx=Context(), request="r", **mode)
    finally:
        await db.close()

    response, = responses
    expected_status = follow_up_status if follow_up else new_status
    assert response.status_code == expected_status
    assert response.headers.get(DELEGATION_ADMISSION_HEADER) == (follow_up_header if follow_up else None)
    assert effect.outcome == outcome
    assert f"HTTP {expected_status}" in out
    assert (reason in out) is (outcome == "rejected")
    assert ("is unconfirmed" in out) is (outcome == "unknown")
    assert decode_receipt("mcp__ask_agent__ask", out, False) is None


async def test_ask_agent_continue_404_preserves_confirmed_rejection(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    reason = "Original requesting session is no longer live"
    response = httpx.Response(404, headers={DELEGATION_ADMISSION_HEADER: "rejected"}, json={"detail": reason})
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=response))
    out = await ask_agent(ctx=Context(), delegation_id="ghost", request="r")
    assert reason in out
    assert "different parent" not in out
    assert "start fresh" not in out.lower()


async def test_ask_agent_continue_409_still_running(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    response = httpx.Response(
        409, headers={DELEGATION_ADMISSION_HEADER: "rejected"},
        text="Delegation 'd1' is still running; wait for its reply",
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=response))
    out = await ask_agent(ctx=Context(), delegation_id="d1", request="round 2")
    assert "Cannot continue" in out
    assert "still running" in out
    assert "fresh delegation" not in out


@pytest.mark.parametrize("reason", [
    "Child session 'd1' is gone and can't be reused; start a fresh delegation",
    "A delegation's purpose cannot change; start a fresh delegation",
])
async def test_ask_agent_preserves_authoritative_replacement_reason(monkeypatch, reason):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    response = httpx.Response(409, headers={DELEGATION_ADMISSION_HEADER: "rejected"}, json={"detail": reason})
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=response))

    with observe_call_effect() as effect:
        out = await ask_agent(ctx=Context(), delegation_id="d1", request="r")

    assert effect.outcome == "rejected"
    assert reason in out
    assert "`d1`" in out
    assert out.count("start a fresh delegation") == 1


@pytest.mark.parametrize("status", [404, 409])
async def test_ask_agent_continue_without_rejection_header_is_unconfirmed(monkeypatch, status):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    reason = "Child session 'd1' is gone and can't be reused; start a fresh delegation"
    response = httpx.Response(status, json={"detail": reason})
    post = AsyncMock(return_value=response)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    with observe_call_effect() as effect:
        out = await ask_agent(ctx=Context(), delegation_id="d1", request="r")

    assert effect.outcome == "unknown"
    assert "unconfirmed" in out
    assert "`d1`" in out
    assert f"HTTP {status}" in out
    assert "new round" in out
    assert "latest" in out
    assert "start a fresh delegation" not in out
    assert decode_receipt("mcp__ask_agent__ask", out, False) is None
    post.assert_awaited_once()


async def test_ask_agent_continue_misconfigured(monkeypatch):
    monkeypatch.delenv("OCTOPUS_API_BASE", raising=False)
    monkeypatch.delenv("OCTOPUS_SESSION_ID", raising=False)
    monkeypatch.delenv("OCTOPUS_AUTH_TOKEN", raising=False)
    out = await ask_agent(ctx=Context(), delegation_id="d1", request="round 2")
    assert "misconfigured" in out.lower()


# ---------------------------------------------------------------------------
# answer_agent_question
# ---------------------------------------------------------------------------


def test_answer_agent_question_misconfigured(monkeypatch):
    monkeypatch.delenv("OCTOPUS_API_BASE", raising=False)
    monkeypatch.delenv("OCTOPUS_SESSION_ID", raising=False)
    monkeypatch.delenv("OCTOPUS_AUTH_TOKEN", raising=False)
    out = _call(
        "answer_agent_question", delegation_id="d1", choice="A"
    )
    assert "misconfigured" in out.lower()


def test_answer_agent_question_rejects_empty(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    assert "non-empty" in _call(
        "answer_agent_question", delegation_id="   ", choice="A"
    )
    assert "non-empty" in _call(
        "answer_agent_question", delegation_id="d1", choice="   "
    )


def test_answer_agent_question_success(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    posted: dict = {}

    class R:
        status_code = 200

        def json(self):
            return {"ok": True}

    def fake_post(url, json=None, headers=None, timeout=None):  # noqa: ARG001
        posted["url"] = url
        posted["body"] = json
        return R()

    monkeypatch.setattr(httpx, "post", fake_post)
    out = _call(
        "answer_agent_question", delegation_id="d1", choice="Yes"
    )
    assert posted["url"].endswith(
        "/api/sessions/s/delegations/d1/answer"
    )
    assert posted["body"] == {"choice": "Yes"}
    assert "Answered" in out
    assert "Yes" in out


def test_answer_agent_question_404(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    class R:
        status_code = 404
        text = ""

    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    out = _call(
        "answer_agent_question", delegation_id="d-gone", choice="A"
    )
    assert "No delegation" in out


def test_answer_agent_question_409(monkeypatch):
    """No pending question / human raced: 409 with reason text passes
    through so the parent's model can choose to give up or retry."""
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    class R:
        status_code = 409
        text = "Question already answered by another path"

    monkeypatch.setattr(httpx, "post", lambda *a, **k: R())
    out = _call(
        "answer_agent_question", delegation_id="d1", choice="A"
    )
    assert "Cannot answer" in out
    assert "already answered" in out


def test_list_agent_tasks_summary(monkeypatch):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")

    class R:
        status_code = 200

        def json(self):
            return [
                {
                    "delegation_id": "d1",
                    "target_agent_name": "Vera",
                    "work_id": "work-02",
                    "state": "failed",
                    "error": "current error",
                    "terminal_disposition": "stopped",
                    "terminal_delivery_error": "original parent closed",
                },
                {
                    "delegation_id": "d1",
                    "target_agent_name": "Vera",
                    "work_id": "work-01",
                    "state": "failed",
                    "error": None,
                },
            ]

    monkeypatch.setattr(httpx, "get", lambda *a, **k: R())
    out = _call("list_agent_tasks")
    current, previous = out.splitlines()[1:]
    assert all("d1" in line and "Vera" in line and "failed" in line for line in (current, previous))
    assert "work_id=work-02" in current and "work_id=work-01" in previous
    assert "current error" in current and "return=stopped" in current and "original parent closed" in current


@pytest.mark.parametrize("delegation_id", [".", "..", "../bg-tasks/t1/cancel", "d/extra", "d?x=1", "d#frag", "d\\x", "d\n"])
async def test_ask_agent_tools_reject_unsafe_delegation_id_without_http(monkeypatch, delegation_id):
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://x")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", "s")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    called = []

    async def fake_async_post(self, url, **kwargs):
        called.append(url)
        raise AssertionError("unexpected async loopback call")

    def fake_sync_post(url, **kwargs):
        called.append(url)
        raise AssertionError("unexpected sync loopback call")

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_async_post)
    monkeypatch.setattr(httpx, "post", fake_sync_post)

    with observe_call_effect(None) as effect:
        out = await ask_agent(ctx=Context(), delegation_id=delegation_id, request="r")
    assert out.startswith("Error:") and effect.outcome == "rejected"

    with observe_call_effect(None) as effect:
        out = _call("cancel_agent_task", delegation_id=delegation_id)
    assert out.startswith("Error:") and effect.outcome == "rejected"

    with observe_call_effect(None) as effect:
        out = _call("answer_agent_question", delegation_id=delegation_id, choice="A")
    assert out.startswith("Error:") and effect.outcome == "rejected"

    assert called == []
