"""Public tools retain uncertain effects without replaying provider writes."""

import asyncio
import base64
import gzip
import json
import tracemalloc
import zlib
from datetime import UTC, datetime
from email.utils import format_datetime
from functools import partial

import httpx
import pytest

from server.mcp_identity import observe_call_effect
from server.mcp_servers.connectors import _shared, custom, github, gmail
from tests.connector_runtime import clock as clock
from tests.connector_runtime import connector_tool as connector_tool
from tests.connector_runtime import metrics as metrics
from tests.connector_runtime import provider_transport as provider_transport

WRITES = [
    pytest.param((github, "create_issue"), {"repo": "owner/project", "title": "Original issue"}, id="issue"),
    pytest.param((github, "comment"), {"repo": "owner/project", "number": 7, "body": "Original comment"}, id="comment"),
    pytest.param((gmail, "create_draft"), {"to": "reader@example.com", "subject": "Original subject", "body": "Original text"}, id="draft"),
    pytest.param((gmail, "send_draft"), {"draft_id": "original-draft"}, id="send"),
    pytest.param((gmail, "label"), {"message_id": "original-message", "label_ids": ["STARRED"]}, id="label"),
    pytest.param((gmail, "unlabel"), {"message_id": "original-message", "label_ids": ["STARRED"]}, id="unlabel"),
    pytest.param((custom, "request"), {"method": "POST", "path": "/items", "body": {"title": "Original item"}}, id="custom-post"),
    pytest.param((custom, "request"), {"method": "PUT", "path": "/items/original"}, id="custom-put"),
    pytest.param((custom, "request"), {"method": "DELETE", "path": "/items/original"}, id="custom-delete"),
]

READS = [
    pytest.param((github, "list_repos"), {}, id="github"),
    pytest.param((gmail, "list_labels"), {}, id="gmail"),
    pytest.param((custom, "request"), {"method": "GET", "path": "/items"}, id="custom"),
]


class Body(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.remaining = list(chunks)
        self.closed = False

    async def __aiter__(self):
        while self.remaining:
            yield self.remaining.pop(0)

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("connector_tool,arguments", READS, indirect=["connector_tool"])
@pytest.mark.parametrize("encoding", ["gzip", "deflate", "identity", "raw", "gzip, deflate"])
async def test_provider_limits_stream_after_decoding(provider_transport, monkeypatch, connector_tool, arguments, encoding):
    monkeypatch.setattr(_shared, "MAX_RESPONSE_BYTES", 128)
    encode = {
        "gzip": gzip.compress, "deflate": zlib.compress, "identity": bytes,
        "raw": lambda body: zlib.compress(body, wbits=-15),
        "gzip, deflate": lambda body: zlib.compress(gzip.compress(body)),
    }[encoding]
    streams = []

    def provider(request):
        body = b'{"labels":[]}' if request.url.host == "gmail.googleapis.com" else b'[]'
        wire = encode(body.ljust(128 + len(streams)))
        stream = Body(wire[:1], wire[1:], *([b"unread"] if streams else []))
        streams.append(stream)
        return httpx.Response(200, headers={"Content-Encoding": "deflate" if encoding == "raw" else encoding}, stream=stream)

    provider_transport(provider)
    assert await connector_tool(**arguments) == "[]"
    assert "byte budget" in await connector_tool(**arguments)
    assert len(streams) == 2 and all(stream.closed for stream in streams)
    assert streams[1].remaining == [b"unread"]


def _ambiguous_deflate(high, body=b'{"id":"job"}'):
    # A non-final stored block whose padding and LEN mimic a zlib header.
    header = bytes([0x78, 0x9c, high, 0x63, 255 - high])
    return header + body.ljust(156 + 256 * high) + b"\x01\x00\x00\xff\xff"


@pytest.mark.parametrize("high", [0, 10])  # The second zlib interpretation produces bytes before failing.
@pytest.mark.parametrize("split", [False, True])
async def test_deflate_header_collision_preserves_receipt(provider_transport, monkeypatch, high, split):
    wire = _ambiguous_deflate(high)
    monkeypatch.setattr(_shared, "MAX_RESPONSE_BYTES", len(zlib.decompress(wire, -15)))
    stream = Body(*(bytes([x]) for x in wire)) if split else Body(wire)
    calls = []

    def committed(request):
        calls.append(request)
        return httpx.Response(200, headers={"Content-Encoding": "deflate"}, stream=stream)

    provider_transport(committed)
    assert json.loads(await custom.request("POST", "/items", body={})) == {"id": "job"}
    assert len(calls) == 1 and stream.closed and not stream.remaining


@pytest.mark.parametrize("split", [False, True])
async def test_raw_deflate_fits_even_when_wrapped_interpretation_exceeds_limit(provider_transport, monkeypatch, split):
    wire = _ambiguous_deflate(10, b"[]")
    monkeypatch.setattr(_shared, "MAX_RESPONSE_BYTES", 2716)
    stream = Body(wire[:5], wire[5:500], wire[500:-5], wire[-5:]) if split else Body(wire)
    provider_transport(lambda request: httpx.Response(200, headers={"Content-Encoding": "deflate"}, stream=stream))
    assert await custom.request("GET", "/items") == "[]"
    assert stream.closed and not stream.remaining


@pytest.mark.parametrize("truncated", [False, True])
async def test_deflate_probe_does_not_accept_oversized_or_incomplete_raw_write(provider_transport, monkeypatch, truncated):
    wire = _ambiguous_deflate(10, b"[]")
    monkeypatch.setattr(_shared, "MAX_RESPONSE_BYTES", 2716 if truncated else 2715)
    stream = Body(wire[:500], wire[500:-5], wire[-5:-1] if truncated else wire[-5:])
    calls = []

    def committed(request):
        calls.append(request)
        return httpx.Response(200, headers={"Content-Encoding": "deflate"}, stream=stream)

    provider_transport(committed)
    output = await custom.request("POST", "/items", body={})
    assert "outcome_unknown" in output and stream.closed and len(calls) == 1
    assert stream.remaining == ([] if truncated else [wire[-5:]])


@pytest.mark.parametrize("overflow", [False, True])
async def test_ambiguous_wrapped_deflate_obeys_output_budget(provider_transport, monkeypatch, overflow):
    # Here 78 9c 00 63 ff is a real zlib header followed by a stored block.
    data = b'{"id":"job"}'.ljust(0xff63)
    header = b"\x78\x9c\x00\x63\xff\x9c\x00"
    trailer = b"\x01\x00\x00\xff\xff" + zlib.adler32(data).to_bytes(4, "big")
    monkeypatch.setattr(_shared, "MAX_RESPONSE_BYTES", len(data) - int(overflow))
    stream = Body(header[:4], header[4:], data, trailer)
    provider_transport(lambda request: httpx.Response(200, headers={"Content-Encoding": "deflate"}, stream=stream))
    output = await custom.request("POST", "/items", body={})
    if overflow:
        assert "outcome_unknown" in output and "byte budget" in output
        assert stream.remaining == [trailer]
    else:
        assert json.loads(output) == {"id": "job"} and not stream.remaining
    assert stream.closed


@pytest.mark.parametrize("wire", [
    _ambiguous_deflate(0)[:-1],
    zlib.compress(b"{}")[:-1],
    zlib.compress(b"{}")[:-4] + bytes(4),
])
async def test_incomplete_or_corrupt_deflate_receipt_stays_unknown(provider_transport, wire):
    stream = Body(wire[:1], wire[1:])
    provider_transport(lambda request: httpx.Response(200, headers={"Content-Encoding": "deflate"}, stream=stream))
    output = await custom.request("POST", "/items", body={})
    assert "outcome_unknown" in output and "encoding" in output and stream.closed


@pytest.mark.parametrize("encoding", ["gzip", "gzip, deflate"])
async def test_compressed_write_error_preserves_only_bounded_diagnostic(provider_transport, encoding):
    reason = "Invalid record: ".ljust(300, "拒")
    wire = gzip.compress((reason + "omitted" * 200).encode())
    stream = Body(zlib.compress(wire) if "," in encoding else wire, b"unread")
    calls = []

    def reject(request):
        calls.append(request)
        return httpx.Response(400, headers={"Content-Encoding": encoding}, stream=stream)

    provider_transport(reject)
    with observe_call_effect() as effect:
        output = await custom.request("POST", "/items", body={})
    failure = json.loads(output.removeprefix("Error: "))
    assert failure["reason"] == f"HTTP 400: {reason}"
    assert failure["outcome"] == "outcome_unknown" and effect.outcome == "unknown"
    assert len(calls) == 1 and stream.closed and stream.remaining == [b"unread"]


async def test_intermediate_expansion_is_bounded_even_for_small_final_message(provider_transport, monkeypatch):
    monkeypatch.setattr(_shared, "MAX_RESPONSE_BYTES", 128)
    # A valid gzip member with a long original-name field expands to just {}.
    member = gzip.compress(b"{}")
    name = b"a" * 100_000 + b"\x00"
    inner = member[:3] + b"\x08" + member[4:10] + name + member[10:]
    assert gzip.decompress(inner) == b"{}"
    stream = Body(zlib.compress(inner), b"unread")
    provider_transport(lambda request: httpx.Response(200, headers={"Content-Encoding": "gzip, deflate"}, stream=stream))
    assert "byte budget" in await custom.request("GET", "/items")
    assert stream.closed and stream.remaining == [b"unread"]


async def test_head_uses_representation_headers_without_a_compressed_body(provider_transport):
    stream = Body()
    provider_transport(lambda request: httpx.Response(
        200, headers={"Content-Encoding": "gzip", "Content-Length": "50000"}, stream=stream,
    ))
    assert await custom.request("HEAD", "/items") == ""
    assert stream.closed


@pytest.mark.parametrize("wire,reason", [
    (gzip.compress(b"{}")[:-2], "encoding"),
    (gzip.compress(b"{}") + gzip.compress(b"x" * 128), "byte budget"),
])
async def test_compressed_receipt_requires_complete_bounded_members(provider_transport, monkeypatch, wire, reason):
    monkeypatch.setattr(_shared, "MAX_RESPONSE_BYTES", 128)
    stream = Body(wire)
    provider_transport(lambda request: httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream))
    output = await custom.request("POST", "/items", body={})
    assert "outcome_unknown" in output and reason in output and stream.closed


@pytest.mark.parametrize("connector_tool,arguments", WRITES, indirect=["connector_tool"])
async def test_oversized_write_receipt_is_unknown_without_replay(provider_transport, monkeypatch, connector_tool, arguments):
    monkeypatch.setattr(_shared, "MAX_RESPONSE_BYTES", 64)
    streams = []

    def committed(request):
        stream = Body(gzip.compress(b"{}".ljust(100_000)), b"unread")
        streams.append(stream)
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream)

    provider_transport(committed)
    output = await connector_tool(**arguments)
    assert "outcome_unknown" in output and "byte budget" in output
    assert len(streams) == 1 and streams[0].closed and streams[0].remaining == [b"unread"]


@pytest.mark.parametrize("connector_tool,arguments", [WRITES[0], WRITES[2], WRITES[6]], indirect=["connector_tool"])
async def test_local_request_budget_refuses_before_effect(provider_transport, monkeypatch, connector_tool, arguments, metrics):
    calls = []
    provider_transport(lambda request: calls.append(request) or httpx.Response(200, json={}),
                       token_handler=lambda request: calls.append(request) or httpx.Response(503))
    monkeypatch.setattr(_shared, "MAX_REQUEST_BYTES", 16)
    output = await connector_tool(**arguments)
    assert not calls
    assert "request byte budget" in output and "outcome_unknown" not in output
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT COUNT(*) FROM events")).fetchone() == (0,)


@pytest.mark.parametrize("connector_tool,arguments", [
    pytest.param((github, "create_issue"), {"repo": "a/b", "title": "\ud800"}, id="title"),
    pytest.param((github, "comment"), {"repo": "a/b", "number": 1, "body": "x" * 4096 + "\udfff"}, id="comment"),
    pytest.param((gmail, "create_draft"), {"to": "a@example.org", "body": "\ud800"}, id="draft"),
    pytest.param((gmail, "send_draft"), {"draft_id": "\udfff"}, id="send"),
    pytest.param((gmail, "label"), {"message_id": "m", "label_ids": ["\ud800"]}, id="label"),
    pytest.param((gmail, "unlabel"), {"message_id": "m", "label_ids": ["x" * 4096 + "\udfff"]}, id="unlabel"),
    pytest.param((custom, "request"), {"method": "POST", "path": "/x", "body": [{"\ud800": 1}]}, id="key"),
    pytest.param((custom, "request"), {"method": "PUT", "path": "/x", "body": {"x": ["x" * 4096 + "\udfff"]}}, id="value"),
], indirect=["connector_tool"])
async def test_invalid_request_text_is_local(provider_transport, monkeypatch, connector_tool, arguments, metrics):
    monkeypatch.setattr(_shared, "MAX_REQUEST_BYTES", 8192)
    calls = []

    def unexpected(request):
        calls.append(request)
        return httpx.Response(400)

    provider_transport(unexpected, token_handler=unexpected)
    output = await connector_tool(**arguments)
    assert not calls
    assert "UTF-8" in output and "not sent" in output and "outcome_unknown" not in output
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT COUNT(*) FROM events")).fetchone() == (0,)


async def test_invalid_reply_thread_only_reads_metadata(provider_transport, metrics):
    calls = []

    def token(request):
        calls.append("token")
        return httpx.Response(200, json={"access_token": "provider-token", "grant_stamp": "original-grant"})

    def metadata(request):
        calls.append(request.method)
        return httpx.Response(200, content=json.dumps({
            "id": "m", "threadId": "\ud800", "payload": {"headers": [
                {"name": "Message-ID", "value": "<one@example.org>"},
                {"name": "Subject", "value": "Hello"},
            ]},
        }))

    provider_transport(metadata, token_handler=token)
    output = await gmail.create_draft(to="a@example.org", body="text", in_reply_to_message_id="m")
    assert "UTF-8" in output and "not sent" in output
    assert calls == ["token", "GET"]
    await metrics.drain()
    assert await (await metrics.conn.execute("SELECT ok, error_code FROM events")).fetchall() == [(1, None)]


@pytest.mark.parametrize("tool", ["custom", "comment", "create_draft", "label"])
async def test_budget_refusal_does_not_expand_large_input(provider_transport, monkeypatch, tool):
    monkeypatch.setattr(_shared, "MAX_REQUEST_BYTES", 1024)
    calls = []
    provider_transport(lambda req: calls.append(req) or httpx.Response(200))
    value = "\0" * (1024 * 1024)
    call = {
        "custom": lambda: custom.request("POST", "/x", body={"nested": [value]}),
        "comment": lambda: github.comment("owner/name", 1, value),
        "create_draft": lambda: gmail.create_draft(to="a@example.org", body=value),
        "label": lambda: gmail.label("m", [value]),
    }[tool]
    tracemalloc.start()
    try:
        result = await call()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "request byte budget" in result and not calls
    assert peak < len(value)


@pytest.mark.parametrize("tool", ["custom", "github", "gmail"])
async def test_json_request_counts_actual_escapes_and_utf8(provider_transport, monkeypatch, tool):
    text = "\x00" * 3000 + "中" * 1096 + "文😀"
    encoded = b'\\u0000' * 3000 + ("中" * 1096 + "文😀").encode()
    if tool == "github":
        send = partial(github.comment, "a/b", 7, text)
        wire = b'{"body":"' + encoded + b'"}'
        receipt = {"html_url": "https://github.com/a/b/issues/7#issuecomment-42"}
        expected = {"created": True, "url": receipt["html_url"]}
    elif tool == "gmail":
        send = partial(gmail.send_draft, text)
        wire = b'{"id":"' + encoded + b'"}'
        receipt = {"id": "sent"}
        expected = {"sent": True, "message_id": "sent"}
    else:
        send = partial(custom.request, "POST", "/x", body={"x": [text]})
        wire = b'{"x":["' + encoded + b'"]}'
        receipt = {}
        expected = {}
    calls = []
    provider_transport(lambda req: calls.append(req.content) or httpx.Response(200, json=receipt))
    monkeypatch.setattr(_shared, "MAX_REQUEST_BYTES", len(wire) - 1)
    assert "not sent" in await send()
    monkeypatch.setattr(_shared, "MAX_REQUEST_BYTES", len(wire))
    assert json.loads(await send()) == expected
    assert calls == [wire]


async def test_github_closes_rate_limit_stream_before_backoff_and_bounds_body_hint(provider_transport, clock):
    first = Body(b"not needed")
    second = Body(gzip.compress(b"secondary rate limit".ljust(300)), b"unread")
    responses = [
        httpx.Response(403, headers={"Retry-After": "2"}, stream=first),
        httpx.Response(403, headers={"Content-Encoding": "gzip"}, stream=second),
    ]

    def resource(request):
        if len(responses) == 1:
            assert first.closed and first.remaining == [b"not needed"]
        return responses.pop(0)

    provider_transport(resource)
    result = await github.list_repos()
    assert "rate_limited" in result and "secondary" not in result
    assert clock.waits == [2.0] and second.closed and second.remaining == [b"unread"]


@pytest.mark.parametrize("connector_tool,arguments", WRITES, indirect=["connector_tool"])
async def test_committed_write_with_503_is_not_replayed(provider_transport, connector_tool, arguments):
    effects = []

    def committed(request):
        effects.append((request.method, str(request.url), request.content))
        return httpx.Response(503, headers={"Retry-After": "0"})

    provider_transport(committed)
    output = await connector_tool(**arguments)
    assert len(effects) == 1
    assert "outcome_unknown" in output
    assert "Original" in output or "original" in output
    assert "Check" in output or "check" in output


@pytest.mark.parametrize("path,encoded", [
    ("README.md", b"README.md"),
    ("目录/space #?%.txt", b"%E7%9B%AE%E5%BD%95/space%20%23%3F%25.txt"),
    ("dir/%2F-%2e%2e.txt", b"dir/%252F-%252e%252e.txt"),
    ("%2e%2e/file", b"%252e%252e/file"),
])
async def test_github_file_keeps_raw_filename_and_ref_meaning(provider_transport, path, encoded):
    requests = []
    ref = "feature/中 #?%+&"

    def resource(request):
        requests.append(request)
        assert request.url.host == "api.github.com"
        assert request.url.raw_path.split(b"?", 1)[0] == b"/repos/owner/re.po-s_1/contents/" + encoded
        assert dict(request.url.params) == {"ref": ref}
        assert request.url.query == b"ref=feature%2F%E4%B8%AD+%23%3F%25%2B%26"
        return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(b"correct resource").decode()})

    provider_transport(resource)
    assert await github.get_file(repo="owner/re.po-s_1", path=path, ref=ref) == "correct resource"
    assert len(requests) == 1


@pytest.mark.parametrize("repo,path", [
    ("", "file"), ("owner", "file"), ("/name", "file"),
    ("owner/", "file"), ("owner/name/extra", "file"),
    ("./name", "file"), ("owner/..", "file"),
    ("owner/name", "/absolute"), ("owner/name", "//host/file"),
    ("owner/name", "."), ("owner/name", ".."),
    ("owner/name", "./file"), ("owner/name", "src/../file"),
    ("owner/name", "src/./file"), ("owner/name", "src//file"),
    ("owner/name", "src/"),
])
async def test_github_file_rejects_ambiguous_inputs_without_requesting_a_resource(provider_transport, repo, path):
    requests = []

    def resource(request):
        requests.append(request)
        return httpx.Response(200, json={})

    provider_transport(resource)
    result = await github.get_file(repo=repo, path=path)
    assert result.startswith("Error:") and ("repo" in result or "path" in result)
    assert requests == []


@pytest.mark.parametrize("path", ["", "src"])
async def test_github_file_keeps_root_and_directory_listings(provider_transport, path):
    def resource(request):
        assert request.url.raw_path == b"/repos/owner/name/contents/" + path.encode()
        return httpx.Response(200, json=[{"name": "child.txt", "type": "file"}])

    provider_transport(resource)
    result = await github.get_file(repo="owner/name", path=path)
    assert '"name": "child.txt"' in result and '"type": "file"' in result


@pytest.mark.parametrize("status", [401, 302, 400, 403, 404, 422])
async def test_custom_write_keeps_uncertain_effect_separate_from_authorization(provider_transport, status):
    effects = []

    def committed(request):
        effects.append(str(request.url))
        return httpx.Response(status, headers={"Location": "https://other.invalid/items"})

    provider_transport(committed)
    with observe_call_effect() as effect:
        output = await custom.request("POST", "/original-operation", body={"value": "original"})
    assert effect.outcome == "unknown"
    assert effects == ["https://custom.invalid/v1/original-operation"]
    assert "outcome_unknown" in output
    assert "original-operation" in output
    if status == 401:
        assert "reconnect" in output
    if status == 302:
        assert "redirect refused" in output


@pytest.mark.parametrize("connector_tool,arguments", READS, indirect=["connector_tool"])
async def test_retry_after_exceeding_budget_returns_without_shortening_wait(provider_transport, clock, connector_tool, arguments):
    requests = []

    def limited(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "60"})

    provider_transport(limited)
    output = await connector_tool(**arguments)
    assert len(requests) == 1
    assert clock.waits == []
    assert "rate_limited" in output
    assert "60" in output and "budget" in output


@pytest.mark.parametrize("headers,message", [
    ({"Retry-After": "60"}, "secondary rate limit"),
    ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000060"}, "API rate limit exceeded"),
    ({}, "You have exceeded a secondary rate limit"),
])
async def test_github_403_rate_limit_is_not_permission_rejection(provider_transport, clock, headers, message):
    requests = []

    def limited(request):
        requests.append(request)
        return httpx.Response(403, headers=headers, json={"message": message})

    provider_transport(limited)
    output = await github.list_repos()
    assert len(requests) == 1
    assert clock.waits == []
    assert "rate_limited" in output and "60" in output and "budget" in output
    assert "rejected" not in output


@pytest.mark.parametrize("connector_tool,arguments", WRITES, indirect=["connector_tool"])
@pytest.mark.parametrize("fault", ["transport", "429"])
async def test_unknown_write_keeps_original_identity_on_other_failures(provider_transport, connector_tool, arguments, fault):
    effects = []

    def committed(request):
        effects.append((str(request.url), request.content))
        if fault == "transport":
            raise httpx.ReadError("response lost after commit", request=request)
        return httpx.Response(429, headers={"Retry-After": "60"})

    provider_transport(committed)
    output = await connector_tool(**arguments)
    assert len(effects) == 1
    assert "outcome_unknown" in output and "Do not repeat" in output


@pytest.mark.parametrize("connector_tool,arguments", READS, indirect=["connector_tool"])
@pytest.mark.parametrize("date_header", [False, True])
async def test_safe_read_respects_seconds_and_http_date_then_recovers(provider_transport, clock, connector_tool, arguments, date_header):
    requests = []
    header = format_datetime(datetime.fromtimestamp(clock.time() + 12, UTC), usegmt=True) if date_header else "12"

    def resource(request):
        requests.append((clock.now, request.extensions["timeout"]["read"]))
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": header})
        body = {"labels": []} if request.url.host == "gmail.googleapis.com" else []
        return httpx.Response(200, json=body)

    provider_transport(resource)
    assert await connector_tool(**arguments) == "[]"
    assert requests == [(0.0, 30.0), (12.0, 18.0)]
    assert clock.waits == [12.0]


@pytest.mark.parametrize("connector_tool,arguments", READS, indirect=["connector_tool"])
async def test_network_and_backoff_share_one_budget(provider_transport, clock, connector_tool, arguments):
    requests = []

    def resource(request):
        requests.append(clock.now)
        clock.now += 10
        return httpx.Response(503, headers={"Retry-After": "6"})

    provider_transport(resource)
    output = await connector_tool(**arguments)
    assert requests == [0.0, 16.0]
    assert clock.waits == [6.0]
    assert "required wait 6s" in output and "budget (4s)" in output


@pytest.mark.parametrize("connector_tool,arguments", READS, indirect=["connector_tool"])
async def test_safe_reads_have_at_most_three_attempts(provider_transport, clock, connector_tool, arguments):
    requests = []

    def resource(request):
        requests.append(clock.now)
        return httpx.Response(503)

    provider_transport(resource)
    output = await connector_tool(**arguments)
    assert requests == [0.0, 1.0, 3.0]
    assert clock.waits == [1.0, 2.0]
    assert "three attempts exhausted" in output


@pytest.mark.parametrize("connector_tool,arguments", READS, indirect=["connector_tool"])
async def test_late_wakeup_cannot_send_another_request(provider_transport, clock, monkeypatch, connector_tool, arguments):
    requests = []

    async def late_sleep(delay):
        clock.now += 31

    monkeypatch.setattr(_shared.asyncio, "sleep", late_sleep)
    provider_transport(lambda request: requests.append(request) or httpx.Response(503))
    output = await connector_tool(**arguments)
    assert len(requests) == 1
    assert "budget exhausted during wait" in output


@pytest.mark.parametrize("connector_tool,arguments", READS, indirect=["connector_tool"])
async def test_transport_errors_still_fail_without_retry(provider_transport, clock, connector_tool, arguments):
    requests = []

    def resource(request):
        requests.append(request)
        raise httpx.ConnectError("connection unavailable", request=request)

    provider_transport(resource)
    output = await connector_tool(**arguments)
    assert len(requests) == 1 and clock.waits == []
    assert "connection unavailable" in output and "outcome_unknown" not in output


@pytest.mark.parametrize("connector_tool,arguments", WRITES[:4], indirect=["connector_tool"])
async def test_documented_builtin_rejection_is_distinct_from_unknown(provider_transport, connector_tool, arguments):
    requests = []
    provider_transport(lambda request: requests.append(request) or httpx.Response(400, json={"error": "invalid input"}))
    output = await connector_tool(**arguments)
    assert len(requests) == 1
    assert "rejected" in output and "outcome_unknown" not in output


@pytest.mark.parametrize("padding,expected", [(0, "rejected"), (400, "rate_limited"), (70000, "could not determine")])
async def test_github_403_classification_needs_complete_negative_evidence(provider_transport, padding, expected):
    tail = b"secondary rate limit" if padding else b"permission denied"
    stream = Body(b'{"message":"' + b"x" * padding, tail + b'"}')
    calls = []

    def denied(request):
        calls.append(request)
        return httpx.Response(403, stream=stream)

    provider_transport(denied)
    with observe_call_effect() as effect:
        result = await github.create_issue("o/n", "issue")
    assert len(calls) == 1 and stream.closed
    assert expected in result and "HTTP 403" in result
    assert (effect.outcome == "unknown") == bool(padding)
    assert ("Do not repeat" in result) == bool(padding)
    if padding == 70000:
        assert stream.remaining


async def test_github_unreadable_403_does_not_prove_permission_rejection(provider_transport):
    stream = Body(b"private diagnostic")
    calls = []

    def provider(request):
        calls.append(request)
        return httpx.Response(403, headers={"Content-Encoding": "gzip"}, stream=stream)

    provider_transport(provider)
    output = await github.create_issue("o/n", "issue")
    assert len(calls) == 1 and stream.closed
    assert "HTTP 403" in output and "outcome_unknown" in output
    assert "private diagnostic" not in output and "rejected" not in output


async def test_github_read_recovers_after_primary_limit_reset(provider_transport, clock):
    requests = []

    def resource(request):
        requests.append(clock.now)
        if len(requests) == 1:
            return httpx.Response(403, headers={
                "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000012", "Retry-After": "8",
            })
        return httpx.Response(200, json=[])

    provider_transport(resource)
    assert await github.list_repos() == "[]"
    assert requests == [0.0, 12.0] and clock.waits == [12.0]


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_resource_deadline_cancels_body_read_and_closes_response(provider_transport, monkeypatch, method):
    started, closed = asyncio.Event(), asyncio.Event()
    requests = []

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            yield b'{"unfinished":'
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    provider_transport(lambda request: requests.append(request) or httpx.Response(200, stream=SlowBody()))
    monkeypatch.setattr(_shared, "RESOURCE_CALL_BUDGET_SECONDS", 0.05)
    output = await asyncio.wait_for(custom.request(method, "/original-item"), timeout=1)
    assert started.is_set() and closed.is_set()
    assert len(requests) == 1
    assert "budget" in output
    assert ("outcome_unknown" in output) == (method == "POST")


async def test_cancelled_write_retires_response_without_retry(provider_transport):
    started, closed = asyncio.Event(), asyncio.Event()
    requests = []

    class PendingBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self):
            closed.set()

    provider_transport(lambda request: requests.append(request) or httpx.Response(200, stream=PendingBody()))
    task = asyncio.create_task(custom.request("POST", "/original-item"))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set() and len(requests) == 1


@pytest.mark.parametrize("header", ["bad-date", "-1", "1.5", "NaN", "inf", ""])
async def test_invalid_retry_hint_uses_bounded_read_backoff(provider_transport, clock, header):
    requests = []

    def resource(request):
        requests.append(clock.now)
        return httpx.Response(503, headers={"Retry-After": header}) if len(requests) == 1 else httpx.Response(200, json=[])

    provider_transport(resource)
    assert await github.list_repos() == "[]"
    assert requests == [0.0, 1.0]


async def test_large_unknown_write_retains_bounded_reconciliation_message(provider_transport):
    requests = []
    provider_transport(lambda request: requests.append(request) or httpx.Response(503))
    output = await custom.request("POST", "/original-operation", body={"text": "x" * 100_000})
    assert len(requests) == 1
    assert len(output.encode()) < 33_000
    assert "outcome_unknown" in output and "Check" in output and "Do not repeat" in output


@pytest.mark.parametrize("consumer,name,arguments", [
    (github, "create_issue", {"repo": "owner/project", "title": "Original issue"}),
    (gmail, "send_draft", {"draft_id": "original-draft"}),
    (custom, "request", {"method": "POST", "path": "/original-item"}),
])
async def test_mcp_consumer_receives_unknown_write_result(provider_transport, consumer, name, arguments):
    requests = []
    provider_transport(lambda request: requests.append(request) or httpx.Response(503))
    result = await consumer.mcp.call_tool(name, arguments)
    blocks = result[0] if isinstance(result, tuple) else result
    output = "".join(block.text for block in blocks)
    assert len(requests) == 1
    assert "outcome_unknown" in output and "Do not repeat" in output
