"""Per-input accounting through a retained Harness host, independent of wire format."""
import asyncio
import json
from datetime import UTC, datetime
from time import time

import pytest

from server import monitor
from server.harness import HarnessEvent, RunConfig, get_harness
from server.harness.codex_metrics import CodexResponseMetrics
from server.monitor import MetricsStore, query
from server.usage.measurement import Measurement, UsageBinding
from tests.claude_runtime import SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.session_runtime import wait_dispatch_idle


@pytest.fixture
async def store(tmp_path, monkeypatch):
    metrics = MetricsStore(str(tmp_path / "usage.db"))
    await metrics.initialize()
    monkeypatch.setattr(monitor, "monitor", metrics)
    try:
        yield metrics
    finally:
        await metrics.stop()


async def test_late_measurement_uses_original_writer_across_host_reuse(claude_runtime, tmp_path, store):
    manager, _, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text(json.dumps({"hold": True}))

    async def complete(receipt, index):
        inject(tmp_path, {"type": "result", "session_id": SID, "subtype": "success", "uuid": f"terminal-{index}"})
        assert (await asyncio.wait_for(receipt.wait(), 3)).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)

    first = await manager.start_message(session.id, "First")
    await inputs(tmp_path, 1)
    run = session._run.backend
    original = run.capture_observation(run.capture_business_input())
    await complete(first, 1)
    second = await manager.start_message(session.id, "Second")
    await inputs(tmp_path, 2)
    assert session._run.backend is run
    current = run.capture_observation(run.capture_business_input())
    assert original.identity[0] == first.request_id and current.identity[0] == second.request_id
    assert original.identity[1] != current.identity[1]

    def report(writer, key, tokens, *, identity=None):
        request, attempt = identity or writer.identity
        event = HarnessEvent(
            type="model_measurement", raw={"kind": "test_result", "completed_at": time()},
            measurement=Measurement(source_identity=key, unit="result", total_tokens=tokens),
        )
        run.record_measurement(event, request_id=request, attempt_id=attempt, origin=writer)
        return event

    emitted = report(current, "B", 200)
    await run.emit_event(emitted)
    report(original, "A", 100)
    report(current, "A", 123)
    report(original, "wrong-input", 99, identity=current.identity)
    await complete(second, 2)
    await store.drain()
    assert list(await store.conn.execute_fetchall(
        "SELECT request_id, attempt_id, total_tokens FROM usage_observations ORDER BY source_identity"
    )) == [(*original.identity, 100), (*current.identity, 200)]
    # The stream path cannot offer a second diagnostic or consult the live session.
    assert list(await store.conn.execute_fetchall(
        "SELECT COUNT(*) FROM events WHERE kind='test_result'"
    )) == [(3,)]


@pytest.mark.parametrize("tier, stored_tier, status, cost", [
    ("default", "default", "exact", 1_010_000),
    ("standard", "standard", "unpriced", None),
    (None, None, "standard_estimate", 1_010_000),
    ("new-tier", "new-tier", "unpriced", None),
    pytest.param("x" * 101, None, "unpriced", None, id="oversize-tier"),
    pytest.param({}, None, "unpriced", None, id="malformed-tier"),
])
async def test_astra_63_response_evidence_overrides_requested_fast_and_model_selection(
    store, tier, stored_tier, status, cost,
):
    model = "gpt-6.3-astra"
    timestamp = datetime.now(UTC).isoformat()
    for request, selection in (("automatic", None), ("manual", model)):
        binding = UsageBinding("alice", None, "codex", "session", request, "attempt")
        run = get_harness("codex").create_run(RunConfig(
            session_id=binding.session_id, user_id="alice", model=selection, service_tier="fast",
        ))
        run.bind_tool_context(request, binding.attempt_id, usage=binding)
        metrics = CodexResponseMetrics("thread", request, 0)
        records = [
            ("event_msg", {"type": "task_started", "turn_id": request}),
            ("turn_context", {"turn_id": request, "model": selection, "service_tier": "fast"}),
            ("turn_context", {"turn_id": request, "service_tier": {}}),
            ("token_usage_record", {"response_id": "r", "model": model, "service_tier": tier,
                                    "usage": {"input_tokens": 100, "cached_input_tokens": 25,
                                              "cache_write_input_tokens": 0, "output_tokens": 10}}),
        ]
        for kind, payload in records:
            line = json.dumps({"type": kind, "timestamp": timestamp, "payload": payload})
            metrics.feed_line(line.encode(), time())
        event, = metrics.finish()
        run.record_measurement(event, request_id=request, attempt_id=binding.attempt_id)
    await store.drain()
    assert list(await store.conn.execute_fetchall(
        "SELECT request_id, model, service_tier, pricing_status, cost_nanousd "
        "FROM usage_observations ORDER BY request_id"
    )) == [
        ("automatic", model, stored_tier, status, cost),
        ("manual", model, stored_tier, status, cost),
    ]
    turns = await query.codex_turns(store.conn)
    assert {row["request_id"]: row["service_tier"] for row in turns} == {"automatic": "fast", "manual": "fast"}


async def test_shared_login_does_not_merge_owners_or_reassign_replayed_evidence(store):
    completed = time()

    def submit(account, native, inputs, when, *, attributed=True):
        binding = UsageBinding(account, None, "codex", f"session-{account}", f"request-{account}", f"attempt-{account}")
        run = get_harness("codex").create_run(RunConfig(
            session_id=binding.session_id, user_id=account, credential_id="shared-login",
        ))
        run.bind_tool_context(binding.request_id, binding.attempt_id, usage=binding if attributed else None)
        run.record_measurement(HarnessEvent(
            type="model_measurement", raw={"kind": "test_response", "completed_at": when},
            measurement=Measurement(source_identity=native, unit="response", model="gpt-5.4",
                                    input_tokens=inputs, cache_read_tokens=0, output_tokens=0),
        ), request_id=binding.request_id, attempt_id=binding.attempt_id)

    submit("alice", "a", 100, completed)
    submit("alice", "a", 100, completed)
    submit("bob", "a", 300, completed + 1)
    submit("bob", "b", 200, completed)
    submit("bob", "oversize-price", 2**60, completed)
    submit("alice", "legacy", 90, completed, attributed=False)
    await store.drain()
    assert store.health.failed_batches == 0
    assert list(await store.conn.execute_fetchall(
        "SELECT user_id, agent_id, total_tokens, completed_at, cost_nanousd, unpriced_reason "
        "FROM usage_observations ORDER BY source_identity"
    )) == [
        ("alice", None, 100, completed, 250_000, None),
        ("bob", None, 200, completed, 500_000, None),
        ("bob", None, 2**60, completed, None, "cost_out_of_range"),
    ]
    assert list(await store.conn.execute_fetchall(
        "SELECT COUNT(*) FROM events WHERE kind='test_response'"
    )) == [(6,)]
