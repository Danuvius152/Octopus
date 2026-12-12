"""The actual Wiki MCP result must fit even when HTTP metadata is very large."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult

from server import mcp_http
from server.database import Database
from server.mcp_identity import (
    McpInputBinding,
    McpInputGate,
    mint,
    register_run,
    reset_current_scope,
    revoke_run,
    set_current_scope,
    verify,
)
from server.mcp_servers import wiki
from server.wiki.tasks import tasks
from tests.accounts import create_account


@pytest.fixture
def authorized_task():
    session = SimpleNamespace(id="model-envelope", user_id=None, agent_id="fixture-agent")
    task_id = tasks.open(session, "read")
    context = set_current_scope(verify(mint(session.id, wiki_task_id=task_id)))
    try:
        yield
    finally:
        tasks.close(task_id)
        reset_current_scope(context)


async def invoke(tool, arguments):
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=tool, arguments=arguments))
    actual = await wiki.mcp._mcp_server.request_handlers[CallToolRequest](request)
    assert isinstance(actual.root, CallToolResult)
    return actual.root


async def test_mounted_wiki_keeps_the_final_result_budget():
    server = wiki.TaskWiki("mounted-wiki-budget", stateless_http=True, json_response=True)
    calls = []
    contend = False
    locked, release = asyncio.Event(), asyncio.Event()
    db = Database(":memory:")

    @server.tool()
    async def oversized(octopus_input_token: str | None = None) -> dict:
        assert octopus_input_token is None
        calls.append("oversized")
        return {"content": "甲" * 36_000}

    async def hold_db_lock():
        async with db.transaction():
            locked.set()
            await release.wait()

    async def authorize():
        if not contend:
            return
        # The HTTP bearer check has already read the database. Contend only
        # with the later input-authorization transaction.
        writer = asyncio.create_task(hold_db_lock())
        try:
            await locked.wait()
            async with db.transaction(write=False, timeout=.05):
                pytest.fail("Authorization acquired the held transaction lock")
        finally:
            release.set()
            await writer

    servers = {"wiki": server}
    mcp_http.mount_all(FastAPI(), servers)
    app = FastAPI()
    mcp_http.mount_all(app, servers)
    await db.initialize()
    binding = McpInputBinding("octopus_input_token", "fixture-input-token")
    admission = McpInputGate(binding, authorize)
    session = "mounted-wiki"
    lease = "mounted-wiki-lease"
    try:
        owner, _ = await create_account(db)
        register_run(lease, session, owner["id"], None, input_gate=admission,
                     input_routes=frozenset({("/mcp/wiki/mcp", None)}))
        async with mcp_http.lifespan(app, servers), AsyncClient(
            transport=ASGITransport(app=app), base_url="http://127.0.0.1:8001",
            headers={"Accept": "application/json, text/event-stream"},
        ) as client:
            async def call(arguments, *, run_lease_id=None, expected_status=200):
                bearer = mint(session, user_id=owner["id"], run_lease_id=run_lease_id,
                              transport_only=run_lease_id is not None)
                response = await asyncio.wait_for(client.post("/mcp/wiki/mcp", json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "oversized", "arguments": arguments},
                }, headers={"Authorization": f"Bearer {bearer}"}), 3)
                assert response.status_code == expected_status, response.text[:120]
                if expected_status != 200:
                    return None
                body = response.json()
                assert "error" not in body, body.get("error")
                return CallToolResult.model_validate(body["result"])

            legacy = await call({})
            await call({binding.field: binding.challenge}, run_lease_id="unregistered-lease", expected_status=401)
            denied = await call({}, run_lease_id=lease)
            assert denied.isError and calls == ["oversized"]
            premature = await call({binding.field: binding.challenge}, run_lease_id=lease)
            assert premature.isError and not admission.opening_input_seen and calls == ["oversized"]
            admission.input_written("opening", "attempt", "opening")
            contend = True
            busy = await call({binding.field: binding.challenge}, run_lease_id=lease)
            assert busy.isError and "transaction lock" in busy.content[0].text
            assert not admission.opening_input_seen and calls == ["oversized"]
            assert db.health.cause is None
            contend = False
            acp = await call({binding.field: binding.challenge}, run_lease_id=lease)
            assert admission.opening_input_seen and calls == ["oversized", "oversized"]
            for result in (legacy, acp):
                assert result.isError
                assert json.loads(result.content[0].text)["code"] == "response_too_large"
                assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 32768
    finally:
        revoke_run(lease)
        await db.close()


@pytest.mark.parametrize("tool,arguments,payload", [
    ("search", {"query": "资料", "view": "compact"}, {
        "items": [{"id": "source-id", "path": "Library/source.md",
                   "revision": "a" * 64, "title": "甲" * 36000}],
        "total": 1, "next_offset": None, "next_cursor": None,
    }),
    ("search", {"query": "资料", "view": "full"}, {
        "items": [{"id": "source-id", "path": "Library/source.md",
                   "revision": "a" * 64, "metadata": {
                       "body_sections": [{"title": "章😀" * 18000}],
                   }}],
        "total": 1, "next_offset": None, "next_cursor": None,
    }),
    ("list_documents", {"directory": "Library", "view": "compact"}, {
        "items": [{"id": "source-id", "title": "甲" * 36000}],
        "total": 1, "next_offset": None, "next_cursor": None,
    }),
    ("list_documents", {"directory": "Library", "view": "full"}, {
        "items": [{"id": "source-id", "metadata": {"description": "甲" * 36000}}],
        "total": 1, "next_offset": None, "next_cursor": None,
    }),
    ("graph", {"doc": "source-id"}, {
        "nodes": [{"id": "source-id", "title": "甲" * 36000}],
        "edges": [], "total": 0, "next_offset": None, "next_cursor": None,
    }),
    ("maintenance_status", {"doc": "source-id"}, {
        "ready": True, "items": [{"doc": "source-id", "error": "故障😀" * 18000}],
        "total": 1, "next_cursor": None,
    }),
    ("read", {"doc": "source-id", "view": "full"}, {
        "id": "source-id", "revision": "a" * 64,
        "start": 0, "end": 24000, "next_start": None, "content": "甲😀" * 12000,
    }),
    ("read_many", {"items": [{"doc": "source-id"}], "view": "full"}, {
        "items": [{"doc": "source-id", "start": 0, "end": 24000}],
        "ranges": [{"content": "甲😀" * 12000}],
    }),
    ("blocks", {"doc": "source-id"}, {
        "id": "source-id", "blocks": [{"id": "0", "content": "甲😀" * 12000}],
        "total": 1, "next_offset": None,
    }),
], ids=["search-compact", "search-full", "documents-compact", "documents-full",
        "graph", "maintenance", "read-full", "read-many-full", "raw-blocks"])
async def test_final_dispatch_enforces_budget_even_if_an_upstream_projection_is_missed(
    monkeypatch, authorized_task, tool, arguments, payload,
):
    # Exercise the registered tool and installed SDK converter. The synthetic
    # upstream result deliberately skips service fitting: a final guard must
    # still protect clients when a future endpoint misses its projection.
    monkeypatch.setattr(wiki, "call", lambda *args, **kwargs: payload)
    actual = await invoke(tool, arguments)
    assert len(actual.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 32768
    value = json.loads(actual.content[0].text)
    if value.get("code") == "response_too_large":
        assert value.get("error") and value.get("hint")
    else:
        assert value


@pytest.mark.parametrize("request_key", ["exact-request-key", "巨大键😀" * 10000])
async def test_jobs_export_decision_uses_wrapped_bytes_and_retains_artifact_with_large_key(monkeypatch, authorized_task, request_key):
    from server.wiki import evidence

    payload = {
        "id": "job-id", "request_key": request_key, "status": "running",
        "session_id": "worker-id", "created_at": "2026-10-17T00:00:00+00:00",
        "updated_at": "2026-10-17T00:00:00+00:00", "items": [], "receipts": [],
        "payload": {"request": {"scope": 'escaped\\"' * 3500}}, "error": None,
    }
    if request_key == "exact-request-key":
        assert len(json.dumps(payload, ensure_ascii=False).encode()) < 48 * 1024
    exports = []

    def capture(scope, result):
        exports.append(result)
        return {"path": "/synthetic/private/jobs.json", "bytes": 12345,
                "sha256": "a" * 64, "format": "application/json"}

    monkeypatch.setattr(wiki, "call", lambda *args, **kwargs: payload)
    monkeypatch.setattr(evidence, "capture_jobs", capture)
    actual = await invoke("jobs", {"job_id": "job-id", "view": "full"})
    assert len(actual.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 32768
    value = json.loads(actual.content[0].text)
    assert exports == [payload]
    assert value["summary"]["id"] == "job-id"
    if request_key == "exact-request-key":
        assert value["summary"]["request_key"] == request_key
    else:
        assert value["summary"]["summary_omitted"] and "request_key" not in value["summary"]
    assert value["artifact"]["sha256"] == "a" * 64


async def test_large_invalid_argument_is_bounded_under_the_actual_fastmcp_validation_mode(authorized_task):
    # FastMCP 1.30 sets low-level validate_input=False. Its Pydantic argument
    # error already abbreviates this particular value; retain that control.
    actual = await invoke("search", {"query": "source", "limit": "x" * 33000})
    assert actual.isError
    assert len(actual.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 32768


async def test_sdk_exception_result_is_bounded_outside_the_tool_return_converter(monkeypatch, authorized_task):
    def fail(*args, **kwargs):
        raise RuntimeError("failure details 😀" * 3000)

    monkeypatch.setattr(wiki, "call", fail)
    actual = await invoke("search", {"query": "source"})
    assert actual.isError
    assert len(actual.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 32768


def test_wiki_dictionary_tools_pin_the_pre_receipt_unstructured_output_contract():
    assert all(tool.output_schema is None for tool in wiki.mcp._tool_manager._tools.values())
