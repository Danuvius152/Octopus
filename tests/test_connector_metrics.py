"""Logical resource results cross real provider wrappers and metrics storage."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from server.mcp_identity import observe_call_effect
from server.mcp_servers.connectors import _shared, custom, github, gmail
from server.monitor import Event, query
from tests.connector_runtime import clock as clock
from tests.connector_runtime import connector_tool as connector_tool
from tests.connector_runtime import metrics as metrics
from tests.connector_runtime import provider_transport as provider_transport


async def test_token_failure_then_recovery_counts_both_resource_results(provider_transport, metrics):
    tokens = [httpx.Response(503), httpx.Response(200, json={
        "access_token": "provider-token", "grant_stamp": "original-grant",
    })]
    resources = []
    provider_transport(
        lambda request: resources.append(request) or httpx.Response(200, json={"labels": []}),
        token_handler=lambda request: tokens.pop(0),
    )
    assert "Error:" in await gmail.list_labels()
    assert await gmail.list_labels() == "[]"
    assert len(resources) == 1
    await metrics.drain()
    row, = await query.connectors(metrics.conn)
    assert (row["n"], row["ok_n"]) == (2, 1)
    events = await (await metrics.conn.execute(
        "SELECT ok, error_code, detail, duration_ms FROM events ORDER BY rowid"
    )).fetchall()
    assert [(event[0], event[1]) for event in events] == [(0, "token"), (1, None)]
    assert all('"unit": "logical_resource_v1"' in event[2] and event[3] >= 0 for event in events)


WRITES = {
    "create_draft": (gmail, {"to": "reader@example.com"}, "reader@example.com", "Gmail Drafts"),
    "send_draft": (gmail, {"draft_id": "original-draft"}, "original-draft", "Gmail Sent"),
    "label": (gmail, {"message_id": "m1", "label_ids": ["A", "B"]}, "m1", "Gmail message 'm1'"),
    "unlabel": (gmail, {"message_id": "m1", "label_ids": ["A", "B"]}, "m1", "Gmail message 'm1'"),
    "create_issue": (github, {"repo": "o/n", "title": "New issue"}, "New issue", "https://github.com/o/n/issues"),
    "comment": (github, {"repo": "o/n", "number": 7, "body": "Reply"}, "number=7", "https://github.com/o/n/issues/7"),
}


async def check_write(provider_transport, metrics, name, response, *, code=None, expected=None, **overrides):
    namespace, arguments, identity, target = WRITES[name]
    methods = []
    provider_transport(lambda request: methods.append(request.method) or response)
    with observe_call_effect() as effect:
        result = await namespace.mcp.call_tool(name, arguments | overrides)
    blocks = result[0] if isinstance(result, tuple) else result
    output = "".join(block.text for block in blocks)
    assert methods == ["POST"]
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [
        (int(code is None), code),
    ]
    if code is None:
        assert effect.outcome is None
        assert json.loads(output) == expected
    else:
        assert effect.outcome == "unknown"
        assert output.startswith("Error: ")
        failure = json.loads(output.removeprefix("Error: "))
        assert failure["outcome"] == "outcome_unknown" and failure["reason"]
        assert name in failure["operation"] and identity in failure["operation"]
        assert target in failure["next_step"] and "Do not repeat" in failure["next_step"]


@pytest.mark.parametrize("name", WRITES)
@pytest.mark.parametrize("content,code", [
    (b"", "resource_decode"), (b"{}", "resource_decode"), (b"[]", "resource_decode"),
    (b"{", "json_decode"),
])
async def test_unreadable_write_receipt(provider_transport, metrics, name, content, code):
    await check_write(provider_transport, metrics, name, httpx.Response(200, content=content), code=code)


@pytest.mark.parametrize("content,code", [
    pytest.param(b"[" * 100_000, "json_decode", id="excessive-nesting"),
    (b'{"id":"message","extra":NaN}', "json_decode"),
    pytest.param(b'{"id":"sent","extra":"\xed\xa0\x80"}', "json_decode", id="invalid-utf8"),
    (b'{"id":"\\ud800"}', "resource_decode"),
])
async def test_unusable_gmail_receipt_text(provider_transport, metrics, content, code):
    await check_write(provider_transport, metrics, "send_draft", httpx.Response(200, content=content), code=code)


@pytest.mark.parametrize("name", WRITES)
async def test_write_without_authorization_never_reaches_provider(provider_transport, metrics, name):
    namespace, arguments, _, _ = WRITES[name]
    calls = []
    provider_transport(
        lambda request: calls.append(request) or httpx.Response(200),
        token_handler=lambda request: httpx.Response(403, json={"detail": {"kind": "permission"}}),
    )
    output = await getattr(namespace, name)(**arguments)
    assert "permission" in output and "outcome_unknown" not in output
    assert calls == []
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [(0, "token")]


@pytest.mark.parametrize("name", ["create_draft", "send_draft"])
@pytest.mark.parametrize("body", [{"message": {"id": "nested"}}, {"id": "  "}, {"id": 1}])
async def test_gmail_requires_top_level_id(provider_transport, metrics, name, body):
    await check_write(provider_transport, metrics, name, httpx.Response(200, json=body), code="resource_decode")


@pytest.mark.parametrize("name", ["label", "unlabel"])
@pytest.mark.parametrize("body", [
    {"id": "m1"}, {"id": "m1", "labelIds": "AB"}, {"id": "m1", "labelIds": ["A"]},
    {"id": "m1", "labelIds": ["A", "B", 3]}, {"id": "m1", "labelIds": [" "]},
    {"id": "other", "labelIds": ["A", "B"]}, {"id": "other", "labelIds": []},
])
async def test_unconfirmed_label_change(provider_transport, metrics, name, body):
    await check_write(provider_transport, metrics, name, httpx.Response(200, json=body), code="resource_decode")


ISSUE = "https://github.com/O/N/issues/7"
COMMENT = ISSUE + "#issuecomment-42"
PR_COMMENT = "https://github.com/o/n/pull/7#issuecomment-42"


@pytest.mark.parametrize("name,path", [
    ("create_issue", "issues/7"),
    ("comment", "issues/7#issuecomment-42"),
    ("comment", "pull/7#issuecomment-42"),
])
async def test_managed_account_write_receipt(provider_transport, metrics, name, path):
    url = f"https://github.com/mona-cat_octo/demo/{path}"
    body = {"html_url": url, "number": 7} if name == "create_issue" else {"html_url": url, "id": 42}
    expected = {"created": True, "url": url}
    if name == "create_issue":
        expected["number"] = 7
    await check_write(provider_transport, metrics, name, httpx.Response(201, json=body),
                      expected=expected, repo="mona-cat_octo/demo")


@pytest.mark.parametrize("body", [
    {"number": 7}, {"html_url": ISSUE}, {"number": 7, "html_url": 7},
    {"number": True, "html_url": "https://github.com/o/n/issues/1"},
    {"number": 0, "html_url": "https://github.com/o/n/issues/0"},
    {"number": 7.0, "html_url": ISSUE}, {"number": 8, "html_url": ISSUE},
    {"number": 7, "html_url": "https://github.com/o/other/issues/7"},
    {"number": 7, "html_url": "https://github.com/o/n/pull/7"},
    {"number": 7, "html_url": "https://github.com.evil.invalid/o/n/issues/7"},
])
async def test_unconfirmed_issue(provider_transport, metrics, body):
    await check_write(provider_transport, metrics, "create_issue", httpx.Response(201, json=body), code="resource_decode")


@pytest.mark.parametrize("body", [
    {"id": 42}, {"html_url": False}, {"html_url": ISSUE},
    {"html_url": COMMENT, "id": 41}, {"html_url": COMMENT, "id": 42.0},
    {"html_url": ISSUE + "#issuecomment-0"}, {"html_url": ISSUE + "#issuecomment-4٢"},
    {"html_url": ISSUE + "#issuecomment-42/other"}, {"html_url": "https://[invalid"},
    {"html_url": "https://github.com/o/other/pull/7#issuecomment-42"},
    {"html_url": "https://github.com/o/n/issues/77#issuecomment-42"},
    {"html_url": "https://github.com@evil.invalid/o/n/issues/7#issuecomment-42"},
])
async def test_unconfirmed_comment(provider_transport, metrics, body):
    await check_write(provider_transport, metrics, "comment", httpx.Response(201, json=body), code="resource_decode")


@pytest.mark.parametrize("name,body,expected", [
    ("create_draft", {"id": "draft"}, {"draft_id": "draft", "to": "reader@example.com", "subject": ""}),
    ("send_draft", {"id": "sent-message"}, {"sent": True, "message_id": "sent-message"}),
    ("label", {"id": "m1", "labelIds": ["B", "C", "A"]}, {"id": "m1", "labels": ["B", "C", "A"]}),
    ("unlabel", {"id": "m1", "labelIds": []}, {"id": "m1", "labels": []}),
    ("create_issue", {"number": 7, "html_url": ISSUE}, {"created": True, "number": 7, "url": ISSUE}),
    ("comment", {"html_url": COMMENT, "id": 42}, {"created": True, "url": COMMENT}),
    ("comment", {"html_url": PR_COMMENT}, {"created": True, "url": PR_COMMENT}),
])
async def test_confirmed_write_receipt(provider_transport, metrics, name, body, expected):
    await check_write(provider_transport, metrics, name, httpx.Response(200, json=body), expected=expected)


@pytest.mark.parametrize("connector_tool,arguments,body", [
    pytest.param((github, "get_file"), {"repo": "owner/name", "path": "file"}, {"encoding": "base64", "content": "a"}, id="get_file"),
    pytest.param((gmail, "get"), {"message_id": "original"}, {"payload": {"mimeType": "text/plain", "body": {"data": "a"}}}, id="get"),
    pytest.param((gmail, "search"), {"query": "original"}, {"messages": [{}]}, id="search"),
], indirect=["connector_tool"])
async def test_resource_decode_failure_is_the_only_sample(provider_transport, metrics, connector_tool, arguments, body):
    requests = []
    provider_transport(lambda request: requests.append(request) or httpx.Response(200, json=body))
    assert "Error:" in await connector_tool(**arguments)
    assert len(requests) == 1
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [(0, "resource_decode")]


async def test_gmail_external_body_decode_failure_belongs_to_its_resource(provider_transport, metrics):
    def resource(request):
        if request.url.path.endswith("/attachments/body"):
            return httpx.Response(200, json={"size": 1, "data": "_w"})
        return httpx.Response(200, json={"id": "m1", "payload": {
            "mimeType": "text/plain", "body": {"attachmentId": "body", "size": 1},
        }})

    provider_transport(resource)
    assert "could not decode message body" in await gmail.get("m1")
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events ORDER BY ok")).fetchall() == [
        (0, "resource_decode"), (1, None),
    ]


@pytest.mark.parametrize("external", [False, True])
async def test_gmail_unrepresentable_body_fails_in_its_resource(provider_transport, metrics, external):
    inline = {"size": 5, "data": "KzJBQS0"}  # UTF-7 +2AA- decodes to an isolated surrogate.

    def resource(request):
        if request.url.path.endswith("/attachments/body"):
            return httpx.Response(200, json=inline)
        return httpx.Response(200, json={"id": "m1", "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "Content-Type", "value": "text/plain; charset=utf-7"}],
            "body": {"attachmentId": "body", "size": 5} if external else inline,
        }})

    provider_transport(resource)
    assert "could not decode message body" in await gmail.get("m1")
    await metrics.drain()
    rows = await (await metrics.conn.execute("SELECT ok, error_code FROM events ORDER BY ok")).fetchall()
    assert rows == [(0, "resource_decode")] + ([(1, None)] if external else [])


@pytest.mark.parametrize("outcome", ["success", "cancelled", "inline_decode"])
async def test_gmail_message_and_external_body_account_for_their_own_work(provider_transport, metrics, clock, outcome):
    entered = asyncio.Event()

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Future()
            yield b"unreachable"

    def resource(request):
        if request.url.path.endswith("/attachments/body"):
            clock.now += 8
            if outcome == "cancelled":
                return httpx.Response(200, stream=SlowBody())
            return httpx.Response(200, json={"size": 0} if outcome == "inline_decode" else {"size": 1, "data": "YQ"})
        clock.now += .01
        part = {"mimeType": "text/plain", "body": {"attachmentId": "body"}}
        if outcome == "inline_decode":
            part = {"mimeType": "multipart/alternative", "parts": [
                part, {"mimeType": "text/html", "body": {"data": "_w"}},
            ]}
        return httpx.Response(200, json={"id": "m1", "payload": part})

    provider_transport(resource)
    if outcome == "cancelled":
        task = asyncio.create_task(gmail.get("m1"))
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await gmail.get("m1")
        assert ("Error:" in result) == (outcome == "inline_decode")
    await metrics.drain()
    rows = await (await metrics.conn.execute("SELECT ok, error_code, duration_ms FROM events ORDER BY duration_ms")).fetchall()
    assert [row[:2] for row in rows] == [
        (0, "resource_decode") if outcome == "inline_decode" else (1, None),
        (0, "cancelled") if outcome == "cancelled" else (1, None),
    ]
    assert [row[2] for row in rows] == pytest.approx([10, 8_000])


async def test_custom_text_that_looks_like_an_error_is_success(provider_transport, metrics):
    provider_transport(lambda request: httpx.Response(200, text="Error: legitimate resource text"))
    assert await custom.request("GET", "/items") == "Error: legitimate resource text"
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [(1, None)]


async def test_custom_bad_path_has_no_resource_or_metric(provider_transport, metrics):
    calls = []
    provider_transport(lambda request: calls.append(request) or httpx.Response(200),
                       token_handler=lambda request: calls.append(request) or httpx.Response(503))
    assert "path must be relative" in await custom.request("POST", "../elsewhere")
    assert calls == []
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT COUNT(*) FROM events")).fetchone() == (0,)


@pytest.mark.parametrize("to,draft,expected", [
    (None, None, [(0, "resource_decode")]),
    ("chosen@example.com", {"id": "draft"}, [(1, None), (1, None)]),
    ("chosen@example.com", {}, [(1, None), (0, "resource_decode")]),
])
async def test_reply_metadata_and_draft_have_separate_outcomes(provider_transport, metrics, to, draft, expected):
    methods = []
    parent = {"id": "original", "threadId": "thread", "payload": {"headers": [
        {"name": "Message-ID", "value": "<parent@example.com>"},
        {"name": "Subject", "value": "Original subject"},
        {"name": "Reply-To", "value": "undisclosed-recipients:;"},
    ]}}

    def resource(request):
        methods.append(request.method)
        return httpx.Response(200, json=parent if request.method == "GET" else draft)

    provider_transport(resource)
    output = await gmail.create_draft(to=to, body="Reply", in_reply_to_message_id="original")
    assert ("Error:" in output) == (not draft)
    assert ("outcome_unknown" in output) == (draft == {})
    assert methods == (["GET"] if to is None else ["GET", "POST"])
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events ORDER BY rowid")).fetchall() == expected


async def test_reply_subject_conflict_keeps_the_successful_get_sample(provider_transport, metrics):
    provider_transport(lambda request: httpx.Response(200, json={
        "id": "original", "threadId": "thread", "payload": {"headers": [
            {"name": "Message-ID", "value": "<parent@example.com>"},
            {"name": "Subject", "value": "Original subject"},
        ]},
    }))
    output = await gmail.create_draft(to="chosen@example.com", subject="Different", in_reply_to_message_id="original")
    assert "Subject must match" in output
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [(1, None)]


@pytest.mark.parametrize("provider", ["github", "gmail", "custom"])
@pytest.mark.parametrize("case,code,attempts", [
    ("401", "auth", 1), ("404", "http", 1), ("503", "retry_exhausted", 3),
    ("budget", "budget", 1), ("transport", "transport", 1), ("json", "json_decode", 1),
])
async def test_each_failed_resource_has_one_finite_category(provider_transport, metrics, clock, provider, case, code, attempts):
    calls = []

    def resource(request):
        calls.append(request)
        if case == "transport":
            raise httpx.ReadError("synthetic transport failure")
        if case == "json":
            return httpx.Response(200, text="not JSON")
        return httpx.Response(503 if case == "budget" else int(case),
                              headers={"Retry-After": "60"} if case == "budget" else {})

    provider_transport(resource)
    if provider == "github":
        output = await github.list_repos()
    elif provider == "gmail":
        output = await gmail.list_labels()
    else:
        output = await custom.request("GET", "/items")
    text_fallback = provider == "custom" and case == "json"
    assert ("Error:" in output) != text_fallback
    assert len(calls) == attempts
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [
        (1, None) if text_fallback else (0, code),
    ]


@pytest.mark.parametrize("provider", ["github", "gmail", "custom"])
async def test_write_503_is_http_failure_without_retry_exhaustion(provider_transport, metrics, provider):
    calls = []
    provider_transport(lambda request: calls.append(request) or httpx.Response(503))
    if provider == "github":
        output = await github.create_issue("owner/name", "Original")
    elif provider == "gmail":
        output = await gmail.send_draft("original")
    else:
        output = await custom.request("POST", "/items")
    assert "outcome_unknown" in output and len(calls) == 1
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [(0, "http")]


async def test_retry_success_duration_includes_token_body_and_backoff(provider_transport, metrics, clock):
    calls = []

    def token(request):
        clock.now += .2
        return httpx.Response(200, json={"access_token": "provider-token", "grant_stamp": "original-grant"})

    def resource(request):
        calls.append(request)
        clock.now += .3
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"labels": []})

    provider_transport(resource, token_handler=token)
    assert await gmail.list_labels() == "[]"
    assert len(calls) == 2 and clock.waits == [1.0]
    await metrics.drain()
    event, = await (await metrics.conn.execute("SELECT ok, error_code, duration_ms, detail FROM events")).fetchall()
    assert event[:2] == (1, None)
    assert event[2] == pytest.approx(1800)
    assert "provider-token" not in event[3] and "host.invalid" not in event[3]


async def test_search_counts_list_and_each_detail_as_separate_resources(provider_transport, metrics):
    calls = []

    def resource(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "one"}, {"id": "two"}]})
        if request.url.path.endswith("/one"):
            return httpx.Response(200, json={"id": "one", "snippet": "resource content"})
        return httpx.Response(404)

    provider_transport(resource)
    output = await gmail.search("original")
    assert '"complete": false' in output and "resource content" in output and "two" in output
    assert len(calls) == 3
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events ORDER BY rowid")).fetchall() == [
        (1, None), (1, None), (0, "http"),
    ]


async def test_cancelled_write_records_original_installation_without_replay(provider_transport, metrics, monkeypatch):
    entered, closed = asyncio.Event(), asyncio.Event()
    calls = []

    class PendingBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Future()
            yield b"unreachable"

        async def aclose(self):
            closed.set()

    provider_transport(lambda request: calls.append(request) or httpx.Response(200, stream=PendingBody()))
    task = asyncio.create_task(gmail.send_draft("original"))
    await asyncio.wait_for(entered.wait(), 2)
    monkeypatch.setenv("OCTOPUS_INSTALLATION_ID", "replacement")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set() and len(calls) == 1
    await metrics.drain()
    event, = await (await metrics.conn.execute("SELECT ok, error_code, detail FROM events")).fetchall()
    assert event[:2] == (0, "cancelled")
    assert "installation-original" in event[2] and "replacement" not in event[2]


@pytest.mark.parametrize("failure_at", ["record", "storage"])
async def test_metrics_failure_cannot_change_or_repeat_resource(provider_transport, metrics, monkeypatch, failure_at):
    calls = []
    provider_transport(lambda request: calls.append(request) or httpx.Response(200, json={"labels": []}))
    if failure_at == "record":
        def fail_record(event):
            raise OSError("synthetic queue failure")
        monkeypatch.setattr(metrics, "record", fail_record)
    else:
        async def fail_write(*args, **kwargs):
            raise OSError("synthetic disk failure")
        monkeypatch.setattr(metrics.conn, "executemany", fail_write)
    assert await gmail.list_labels() == "[]"
    assert await metrics.drain() == 0
    assert len(calls) == 1


async def test_unexpected_decoder_defect_propagates_and_records_internal(provider_transport, metrics, monkeypatch):
    provider_transport(lambda request: httpx.Response(200, json={"labels": []}))

    def broken_decoder(value):
        # Inject a programming defect, rather than malformed provider data.
        raise RuntimeError("synthetic decoder defect")

    monkeypatch.setattr(gmail, "_labels", broken_decoder)
    with pytest.raises(RuntimeError, match="synthetic decoder defect"):
        await gmail.list_labels()
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [(0, "internal")]


async def test_resource_body_deadline_is_budget_failure_not_caller_cancellation(provider_transport, metrics, monkeypatch):
    closed = asyncio.Event()
    calls = []

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.Future()
            yield b"unreachable"

        async def aclose(self):
            closed.set()

    monkeypatch.setattr(_shared, "RESOURCE_CALL_BUDGET_SECONDS", .02)
    provider_transport(lambda request: calls.append(request) or httpx.Response(200, stream=SlowBody()))
    output = await custom.request("POST", "/original")
    assert "outcome_unknown" in output and "budget" in output
    assert len(calls) == 1 and closed.is_set()
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [(0, "budget")]


async def test_provider_results_reach_authenticated_api_and_cli_with_legacy_samples(
    provider_transport, metrics, monkeypatch, capsys,
):
    from fastapi import FastAPI

    from server import deps
    from server.cli import do_monitor
    from server.config import settings
    from server.database import Database
    from server.routers.monitor import router
    from tests.accounts import create_account

    responses = [httpx.Response(401), httpx.Response(200, json={"labels": []}),
                 httpx.Response(200, json={"labels": []})]
    provider_transport(lambda request: responses.pop(0))
    assert "reconnect" in await gmail.list_labels()
    assert await gmail.list_labels() == await gmail.list_labels() == "[]"
    for installation, count in (("installation-original", 11), ("legacy-only", 7)):
        for _ in range(count):
            metrics.record(Event(kind="connector_call", ok=False, duration_ms=999_999,
                                 detail={"installation_id": installation}))
    await metrics.drain()
    monkeypatch.setattr(settings, "db_path", str(Path(metrics._db_path).with_name("main.db")))
    monkeypatch.setattr(settings, "metrics_db_path", metrics._db_path)
    monkeypatch.setattr(deps, "_user_manager", None)
    database = Database(":memory:")
    await database.initialize()
    try:
        _, token = await create_account(database)
        app = FastAPI()
        app.include_router(router)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/api/monitor/connectors")).status_code == 401
            headers = {"Authorization": "Bearer " + token}
            response = await client.get("/api/monitor/connectors?window=1h", headers=headers)
            assert response.status_code == 200, response.text
            rows = response.json()["rows"]
            measured, legacy = rows
            assert (measured["installation"], measured["n"], measured["ok_n"],
                    measured["success_pct"], measured["legacy_failure_samples"]) == ("installation-original", 3, 2, 66.7, 11)
            assert measured["last_seen"] is not None and 0 <= measured["avg_ms"] <= measured["max_ms"] < 999_999
            assert (legacy["n"], legacy["ok_n"], legacy["success_pct"], legacy["last_seen"]) == (0, 0, None, None)
            overview = (await client.get("/api/monitor/overview?window=1h", headers=headers)).json()
            assert overview["connectors"] == rows
            assert overview["counts_unit"] == "event_samples"
            count, = overview["counts"]
            assert (count["kind"], count["n"], count["failures"]) == ("connector_call", 21, 19)
        for report in ("connectors", "overview"):
            with pytest.raises(SystemExit) as exit_info:
                await asyncio.to_thread(do_monitor, SimpleNamespace(report=report, since="1h"))
            assert exit_info.value.code == 0
            output = capsys.readouterr().out
            assert "logical resource requests" in output and "legacy_failure_samples" in output
            line = next(line for line in output.splitlines() if line.strip().startswith("installation-original"))
            assert line.split()[1:4] == ["3", "2", "66.7"] and line.split()[-1] == "11"
            old = next(line for line in output.splitlines() if line.strip().startswith("legacy-only"))
            assert old.split()[1:] == ["0", "0", "-", "-", "-", "-", "7"]
            if report == "overview":
                assert "event samples" in output and "top error event samples" in output
    finally:
        await database.close()
