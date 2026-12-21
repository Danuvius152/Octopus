"""Shared practical redaction boundaries across diagnostics and ACP streams."""

import json
import time
from itertools import cycle

import pytest

from server.diagnostics import (
    DiagnosticStream,
    compose_diagnostic,
    diagnostic_data,
    diagnostic_text,
    header_secrets,
    sensitive_name,
)
from server.harness.antigravity_redaction import AcpOutputRedactor
from server.harness.events import HarnessEvent


def _copies(text: str, extra_widths: tuple[tuple[int, ...], ...] = ()):
    yield "whole", diagnostic_text(text)
    yield "display", compose_diagnostic([text], secrets=())
    for widths in ((len(text),), (1,), (7, 131, 3, 1, 19), *extra_widths):
        log, acp = DiagnosticStream(), AcpOutputRedactor(())
        logged: list[str] = []
        events: list[HarnessEvent] = []
        offset = 0
        for width in cycle(widths):
            if offset >= len(text):
                break
            piece = text[offset:offset + width]
            logged.extend(log.feed(piece))
            batch = acp.feed(HarnessEvent(type="text_delta", content=piece))
            assert batch is not None
            events.extend(batch)
            offset += width
        logged.extend(log.feed("", final=True))
        events.extend(acp.finish(complete=True))
        yield ("log", widths), "".join(logged)
        yield ("acp", widths), "".join(event.content or "" for event in events)


@pytest.mark.parametrize("sample", [
    "datadogApiKey=MARK region=east",
    "DATADOGAPIKEY=MARK region=east",
    "X-Vendor-Api-Key: MARK region=east",
    "X-Client-Secret: MARK region=east",
    "api key = MARK region=east",
    "api  key = MARK region=east",
    "API\tkey=MARK region=east",
    "client secret = MARK region=east",
    "sk-access-token=MARK region=east",
    "sk-MARK region=east",
    "ghp_MARK region=east",
    "github_pat_MARK region=east",
    "https://user:MARK@gateway.local/v1 region=east",
    "Proxy-Authorization: Basic MARK\nregion=east",
    "Authorization: Bearer MARK\nregion=east",
    "Authorization: Basic MARK== region=east",
    "Proxy-Authorization: Bearer MARK region=east",
    "Authorization: Token MARK\nregion=east",
    'Authorization: Digest username="alice", response="MARK"\nregion=east',
    'Proxy-Authorization: Digest username="alice", response="MARK"\nregion=east',
    'Cookie: "a=b"; session=MARK\nregion=east',
    "X-Vendor_Set_Cookie: mode=dark; session_id=MARK\nregion=east",
    json.dumps({"datadogApiKey": "MARK", "region": "east"}),
    json.dumps({"DATADOGAPIKEY": "MARK", "region": "east"}),
    json.dumps({"X-Vendor-Api-Key": "MARK", "region": "east"}),
    json.dumps({"api key": "MARK", "region": "east"}),
    json.dumps({"Authorization": "Token MARK", "region": "east"}),
    json.dumps({"Cookie": "mode=dark; session=MARK", "region": "east"}),
    json.dumps({"X-Service-Cookie": "session=MARK", "region": "east"}),
    json.dumps({"detail": "error Authorization: Token MARK", "region": "east"}),
    json.dumps({"detail": "Authorization: Basic MARK== region=east", "count": 47}),
    json.dumps({"detail": 'Authorization: Basic "MARK" region=east', "count": 47}),
    json.dumps({"detail": 'Proxy-Authorization: Bearer "MARK" region=east', "count": 47}),
    json.dumps({"detail": "Authorization: Bearer MARK\nregion=east", "count": 47}),
    json.dumps({"detail": 'Authorization: Digest response="MARK"', "region": "east"}),
])
def test_shared_rules_mask_marker_and_preserve_context(sample):
    marker = "synthetic-shared-42-" * 6
    text = sample.replace("MARK", marker)
    for surface, copy in _copies(text):
        assert copy is not None
        assert "synthetic-shared-42-" not in copy, (surface, sample, copy)
        assert "[redacted]" in copy, (surface, sample, copy)
        assert "east" in copy, (surface, sample, copy)


@pytest.mark.parametrize("sample", [
    json.dumps([["Cookie", "mode=dark; session=MARK"], ["region", "east"]]),
    json.dumps([["Authorization", "Token MARK"], ["region", "east"]]),
    json.dumps([["X-Vendor-Api-Key", "MARK"], ["region", "east"]]),
    json.dumps({"headers": [{"name": "Cookie", "value": "session=MARK"}], "region": "east"}),
    json.dumps({"headers": [{"key": "X-Client-Secret", "value": "MARK"}], "region": "east"}),
    json.dumps({"detail": "Cookie: session=MARK\neast", "region": "west"}),
    json.dumps({"detail": "Authorization: Token MARK\neast", "region": "west"}),
    json.dumps({"detail": "Authorization: Token MARK", "region": "east"}),
    json.dumps({"detail": 'Cookie: "a=b"; session=MARK', "region": "east"}),
    json.dumps({"detail": 'Authorization: Basic "MARK" visible suffix', "region": "east"}),
])
def test_diagnostic_text_and_stream_mask_serialized_header_shapes(sample):
    marker = "synthetic-pair-91-" * 16
    text = sample.replace("MARK", marker)
    def stream_copy(width):
        stream = DiagnosticStream()
        logged = []
        for start in range(0, len(text), width):
            batch = stream.feed(text[start:start + width])
            assert "synthetic-pair-91-" not in "".join(batch)
            logged.extend(batch)
        return "".join(logged + stream.feed("", final=True))

    for copy in (diagnostic_text(text), compose_diagnostic([text], secrets=()), stream_copy(23), stream_copy(len(text))):
        assert copy is not None
        assert "synthetic-pair-91-" not in copy, (sample, copy)
        assert "[redacted]" in copy and "east" in copy, (sample, copy)
        if "visible suffix" in sample:
            assert "visible suffix" in copy, (sample, copy)
    # In ACP prose streaming, embedded JSON headers still never leak the marker.
    if '"detail":' in sample:
        acp = AcpOutputRedactor(())
        batch = acp.feed(HarnessEvent(type="text_delta", content=text))
        assert batch is not None
        rendered = "".join(e.content or "" for e in [*batch, *acp.finish(complete=True)])
        assert "synthetic-pair-91-" not in rendered and "[redacted]" in rendered
        if "visible suffix" in sample:
            assert "visible suffix" in rendered


@pytest.mark.parametrize("pair", [["Cookie", "MARK"], {"name": "Cookie", "value": "MARK"}])
def test_stderr_resumes_the_enclosing_message_after_a_long_header_pair(pair):
    header = json.dumps(pair).replace("MARK", "synthetic-long-" * 600)
    raw = json.dumps({"message": header + "\nCookie: sid=synthetic-next\nregion=east"})
    stream = DiagnosticStream()
    chunks = [stream.feed(raw[:8192]), stream.feed(raw[8192:]), stream.feed("", final=True)]
    for batch in chunks:
        assert "synthetic-" not in "".join(batch)
    logged = "".join(part for batch in chunks for part in batch)
    for copy in (logged, diagnostic_text(raw), compose_diagnostic([raw], secrets=())):
        assert copy is not None
        assert json.loads(copy)["message"] == json.dumps(pair).replace("MARK", "[redacted]") + (
            "\nCookie: [redacted]\nregion=east"
        )


def test_missing_acp_auth_value_preserves_the_next_event():
    acp = AcpOutputRedactor(())
    events = []
    for kind, text in (("text_delta", "Authorization: Basic"), ("text_delta", "\n"), ("thinking", "count=47")):
        batch = acp.feed(HarnessEvent(type=kind, content=text))
        assert batch is not None
        events.extend(batch)
    events.extend(acp.finish(complete=True))
    assert [(e.type, e.content) for e in events][-2:] == [("text_delta", "\n"), ("thinking", "count=47")]


def test_non_pair_arrays_and_normal_fields_are_preserved():
    sample = json.dumps({
        "tags": ["x-token", 47, "region", "east"],
        "columns": ["Cookie", "region", "count"],
        "reason": "token",
        "count": 47,
        "region": "east",
        "path": "/api/v1/sessions",
    })
    assert diagnostic_text(sample) == sample
    assert diagnostic_text(diagnostic_text(sample)) == sample


def test_structured_diagnostic_data_handles_any_key_order_and_vendor_names():
    marker = "synthetic-structured-" * 20
    payload = {
        "datadogApiKey": marker,
        "DATADOGAPIKEY": marker,
        "X-Vendor-Api-Key": marker,
        "client secret": marker,
        "headers": [
            ["Cookie", f"session={marker}"],
            ["Vendor+Authorization", f"Token {marker}"],
            ["Region", "east"],
            {"value": marker, "name": "Cookie", "count": 47},
            {"key": "X-Client-Secret", "value": marker},
            {"name": "Region", "value": "east", "count": 47},
        ],
        "retry_count": 3,
    }
    safe = diagnostic_data(payload, secrets=())
    assert "synthetic-structured-" not in json.dumps(safe)
    assert safe["datadogApiKey"] == "[redacted]"
    assert safe["DATADOGAPIKEY"] == "[redacted]"
    assert safe["X-Vendor-Api-Key"] == "[redacted]"
    assert safe["client secret"] == "[redacted]"
    assert safe["headers"][0] == ["Cookie", "[redacted]"]
    assert safe["headers"][1] == ["Vendor+Authorization", "[redacted]"]
    assert safe["headers"][2] == ["Region", "east"]
    assert safe["headers"][3] == {"value": "[redacted]", "name": "Cookie", "count": 47}
    assert safe["headers"][4] == {"key": "X-Client-Secret", "value": "[redacted]"}
    assert safe["headers"][5] == {"name": "Region", "value": "east", "count": 47}
    assert safe["retry_count"] == 3
    # Original object stays untouched for internal classification.
    assert payload["datadogApiKey"] == marker
    assert payload["headers"][3]["value"] == marker


def test_sensitive_name_and_header_secrets():
    for key in (
        "api_key", "api key", "X-Vendor-Api-Key", "datadogApiKey", "DATADOGAPIKEY",
        "Authorization", "Proxy-Authorization", "Vendor+Authorization",
        "Cookie", "Set-Cookie", "X-Vendor-Set-Cookie", "client secret", "X-Client-Secret",
    ):
        assert sensitive_name(key), key
    for key in ("region", "count", "retry_count", "status", "name", "value", "code", "notauthorization", "tokenized"):
        assert not sensitive_name(key), key

    extracted = list(header_secrets(
        "Authorization: Token tok-123\n"
        "Proxy-Authorization: Basic basic-456\n"
        "X-Vendor-Api-Key: key-789\n"
        "X-Region: east\n"
    ))
    assert extracted == ["Token tok-123", "tok-123", "Basic basic-456", "basic-456", "key-789"]


def test_diagnostic_text_is_idempotent_with_redacted_placeholder():
    samples = [
        'Authorization: Basic "secret" visible suffix',
        "Authorization: Token secret\nregion=east",
        'Cookie: "a=b"; session=secret\nregion=east',
        '{"detail": "Authorization: Bearer \\"secret\\" visible suffix", "region": "east"}',
    ]
    for sample in samples:
        once = diagnostic_text(sample)
        assert diagnostic_text(once) == once


def test_hot_path_throughput_for_clean_logs_and_acp_streams():
    # Normal stderr with /api/v1 paths must stay on the fast path.
    line = "2026-12-17 03:00:00 INFO [worker] request id=req-12345 status=200 path=/api/v1/sessions\n"
    payload = line * (1024 * 1024 // len(line))
    t0 = time.perf_counter()
    stream = DiagnosticStream(("secret_install_token_1234567890",))
    out = []
    for i in range(0, len(payload), 8192):
        out.extend(stream.feed(payload[i:i + 8192]))
    out.extend(stream.feed("", final=True))
    stderr_elapsed = time.perf_counter() - t0
    assert "".join(out) == payload
    assert stderr_elapsed < 1.0, f"1 MiB clean stderr took {stderr_elapsed:.3f}s"

    # Normal ACP JSON streaming with "value" keys must not stall or trigger speculative parsing.
    chunks = ['{"status": "ok", ', '"value": "hello\\nworld", ', '"meta": {"count": 123}}\n'] * 1000
    t1 = time.perf_counter()
    redactor = AcpOutputRedactor(("secret_install_token_1234567890",))
    emitted: list[str] = []
    for chunk in chunks:
        batch = redactor.feed(HarnessEvent(type="text_delta", content=chunk), text_overhead=32)
        assert batch is not None
        emitted.extend(event.content or "" for event in batch)
    emitted.extend(event.content or "" for event in redactor.finish(complete=True))
    acp_elapsed = time.perf_counter() - t1
    assert "".join(emitted) == "".join(chunks)
    assert acp_elapsed < 1.0, f"3000 ACP JSON chunks took {acp_elapsed:.3f}s"
