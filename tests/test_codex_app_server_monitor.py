"""Native accounting through the original Owner and public Monitor reports."""

import asyncio
import os
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server import monitor
from server.config import settings
from server.monitor import MetricsStore, query
from server.routers.monitor import router
from server.sessions.client_submissions import submit_client_message
from tests import native_app_server as native_tests
from tests.accounts import create_account
from tests.native_app_server import (
    ROOT,
    child_end,
    child_start,
    inject,
    item,
    start_output,
    terminal,
    until,
    wait_until,
)
from tests.session_runtime import wait_dispatch_idle

native_runtime = native_tests.native_runtime
codex_catalog_peer = native_tests.codex_catalog_peer


@pytest.fixture
async def metrics(tmp_path, monkeypatch, request):
    from server.monitor import store as store_module

    monkeypatch.setattr(store_module, "_QUEUE_MAX", getattr(request, "param", 4096))
    (tmp_path / "native-metrics-enabled").touch()
    store = MetricsStore(str(tmp_path / "metrics.db"))
    await store.initialize()
    monkeypatch.setattr(monitor, "monitor", store)
    try:
        yield store
    finally:
        await store.stop()


def response(thread, turn, identifier, output):
    return {"__rollout": {"thread": thread, "type": "token_usage_record", "payload": {
        "thread_id": thread, "turn_id": turn, "response_id": identifier,
        "usage": {"input_tokens": 100, "cached_input_tokens": 25,
                  "output_tokens": output, "reasoning_output_tokens": 2,
                  "total_tokens": 100 + output}}}}


async def test_response_identity_counts_children_and_followup_without_counting_snapshots(
    native_runtime, metrics, tmp_path,
):
    manager, database, session, _, _, events = native_runtime
    receipt = await start_output(native_runtime)
    root = response(ROOT, "turn-1", "response-root", 10)
    payload = root["__rollout"]["payload"]
    payload["model"] = "gpt-5.4"
    payload["usage"]["cache_write_input_tokens"] = 0
    child = response("child", "first", "response-child", 7)
    child["__rollout"]["payload"].update(model="gpt-5.4-mini", service_tier="default")
    snapshot = {"method": "thread/tokenUsage/updated", "params": {
        "threadId": ROOT, "turnId": "old-history-turn", "tokenUsage": {
            "total": {"totalTokens": 1000}, "last": {"totalTokens": 100},
            "modelContextWindow": 100000}}}
    original_agent = session.agent_id
    session.agent_id, session.model = None, "changed-after-start"
    inject(tmp_path, snapshot, child_start("child", "first"),
           {"__rollout": {"thread": ROOT, "type": "turn_context", "payload": {
               "turn_id": "turn-1", "model": "requested", "service_tier": "priority"}}},
           root, root,
           child, child, child_end("child", "first"), child_start("child", "second"),
           response("child", "second", "response-child", 3), child_end("child", "second"),
           item(ROOT, "turn-1", "answer", "Final answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    overview = await query.overview(metrics.conn)
    assert sum(row["responses"] for row in overview["codex"]) == 3
    assert sum(row["output_tokens"] for row in overview["codex"]) == 20
    missing = next(row for row in overview["codex"] if row["model"] == "unknown")
    assert missing["weighted_tps"] is None and missing["coverage_pct"] == 0
    assert {row["request_id"] for row in overview["codex_turns"]} == {receipt["request_id"]}
    assert (await database.read_session_result(session.id, receipt["request_id"])).fragments == ("Final answer",)
    assert not any(event.get("type") == "model_measurement" for event in events)
    assert original_agent
    assert list(await metrics.conn.execute_fetchall(
        "SELECT user_id, agent_id, backend, session_id, request_id, COUNT(DISTINCT attempt_id) "
        "FROM usage_observations GROUP BY user_id, agent_id, backend, session_id, request_id"
    )) == [(session.user_id, original_agent, "codex", session.id, receipt["request_id"], 1)]
    assert list(await metrics.conn.execute_fetchall(
        "SELECT unit, scope, model, input_tokens, output_tokens, total_tokens, cache_read_tokens, "
        "cache_write_tokens, reasoning_tokens, service_tier, pricing_status, cost_nanousd, completed_at > 0 "
        "FROM usage_observations ORDER BY output_tokens DESC"
    )) == [
        ("response", "root", "gpt-5.4", 100, 10, 110, 25, 0, 2, None, "standard_estimate", 343750, 1),
        ("response", "child", "gpt-5.4-mini", 100, 7, 107, 25, None, 2, "default", "exact", 89625, 1),
        ("response", "child", None, 100, 3, 103, 25, None, 2, None, "unpriced", None, 1),
    ]


async def test_usage_reports_native_turn_clocks_after_response_flush(native_runtime, metrics, tmp_path, monkeypatch):
    from server.deps import get_user_manager
    from server.routers.usage import router as usage

    manager, _, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    inject(tmp_path, item(ROOT, "turn-1", "answer", "Answer"), response(ROOT, "turn-1", "r", 10),
           {"__rollout": {"thread": ROOT, "type": "response_item", "payload": {"type": "function_call_output"}}},
           {"__rollout": {"thread": ROOT, "type": "event_msg", "payload": {
               "type": "task_complete", "turn_id": "turn-1", "time_to_first_token_ms": 210, "duration_ms": 70000}}},
           terminal())
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    app = FastAPI()
    app.include_router(usage)
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "product.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    token = await get_user_manager().issue_token(session.user_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": "Bearer " + token}) as client:
        summary = (await client.get("/api/usage/summary?tz=UTC&group=agent")).json()
    (elapsed,), = await metrics.conn.execute_fetchall("SELECT duration_ms FROM events WHERE kind='codex_response'")
    assert elapsed > 0
    for row in (summary["overview"][0], summary["groups"][0]):
        assert row["total_tokens"] == 110 and row["coverage"] == [
            dict(unit="response", observed=1, totals=1, cached=1, timed=1, priced=0,
                 parts={"input": 1, "output": 1, "read": 1, "reasoning": 1})]
        assert row["speeds"][0]["weighted"] == pytest.approx(10000 / elapsed)
        assert (row["first_output_ms"], row["turn_ms"]) == (210, 70000)


@pytest.mark.parametrize("reasoning, retained, status, cost, usd", [
    (10, 10, "exact", 1_010_000, "0.001010000"),
    (11, None, "unpriced", None, None),
])
async def test_astra_reasoning_conflict_preserves_output_and_time_without_charging(
    native_runtime, metrics, tmp_path, monkeypatch, reasoning, retained, status, cost, usd,
):
    from server.routers.usage import summary

    manager, _, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    frame = response(ROOT, "turn-1", "astra", 10)
    payload = frame["__rollout"]["payload"]
    payload.update(model="gpt-6.3-astra", service_tier="default")
    payload["usage"].update(cache_write_input_tokens=0, reasoning_output_tokens=reasoning)
    inject(tmp_path, item(ROOT, "turn-1", "answer", "Answer"), frame, terminal())
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    assert list(await metrics.conn.execute_fetchall(
        "SELECT output_tokens, reasoning_tokens, response_ms > 0, pricing_status, cost_nanousd "
        "FROM usage_observations WHERE unit='response'"
    )) == [(10, retained, 1, status, cost)]
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "product.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    row = (await summary({"id": session.user_id}, manager, "UTC")).overview[0]
    assert (row.total_tokens, row.output_tokens, row.reasoning_tokens, row.usd) == (110, 10, retained, usd)
    coverage, = row.coverage
    assert (coverage.observed, coverage.timed, coverage.priced) == (1, 1, int(cost is not None))


async def test_bad_counts_do_not_poison_good_records_or_erase_independent_timing(native_runtime, metrics, tmp_path):
    manager, _, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    records = []
    for i, counts in enumerate([
        {"input_tokens": 100, "cached_input_tokens": 101, "output_tokens": 20, "reasoning_output_tokens": 4},
        {"total_tokens": 123, "input_tokens": True, "output_tokens": -1},
        {"input_tokens": 10, "output_tokens": 5, "total_tokens": 30},
        {"input_tokens": 50, "output_tokens": 5, "cached_input_tokens": 0, "cache_write_input_tokens": 4,
         "reasoning_output_tokens": 6, "total_tokens": 2**64},
        {"input_tokens": 2**63, "output_tokens": 0.5, "cache_write_input_tokens": -1},
        {"input_tokens": 40, "output_tokens": 6, "cached_input_tokens": 2, "cache_write_input_tokens": 2**64},
    ]):
        records.extend([
            {"__rollout": {"thread": ROOT, "type": "response_item", "payload": {"type": "function_call"}}},
            {"__rollout": {"thread": ROOT, "type": "token_usage_record", "payload": {
                "thread_id": ROOT, "turn_id": "turn-1", "response_id": str(i), "model": "gpt-5.4", "usage": counts}}},
            {"__rollout": {"thread": ROOT, "type": "response_item", "payload": {"type": "function_call_output"}}},
        ])
    inject(tmp_path, *records, terminal())
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    assert metrics.health.failed_batches == 0
    assert list(await metrics.conn.execute_fetchall(
        "SELECT total_tokens, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, "
        "pricing_status FROM usage_observations WHERE catalog_version IS NOT NULL AND price_source IS NOT NULL "
        "AND unpriced_reason IS NOT NULL ORDER BY total_tokens"
    )) == [
        (46, 40, 6, 2, None, None, "unpriced"),
        (55, 50, 5, 0, 4, None, "unpriced"),
        (120, 100, 20, None, None, 4, "unpriced"),
        (123, None, None, None, None, None, "unpriced"),
    ]
    assert list(await metrics.conn.execute_fetchall(
        "SELECT total_tokens FROM usage_observations WHERE total_tokens IN (55, 120) "
        "AND response_ms > 0 ORDER BY total_tokens"
    )) == [(55,), (120,)]


@pytest.mark.parametrize("partial, expected", [
    ({"total_tokens": 123, "output_tokens": -1}, (123, None, None, None)),
    ({"cached_input_tokens": 4, "cache_write_input_tokens": 2}, (None, 4, 2, None)),
    ({"reasoning_output_tokens": 3}, (None, None, None, 3)),
    ({"cached_input_tokens": 0}, (None, 0, None, None)),
])
async def test_partial_usage_preserves_independent_counts_without_changing_diagnostics(
    native_runtime, metrics, tmp_path, partial, expected,
):
    manager, _, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    extra = response(ROOT, "turn-1", "partial", 0)
    extra["__rollout"]["payload"]["usage"] = partial
    inject(tmp_path,
           {"__rollout": {"thread": ROOT, "type": "response_item", "payload": {"type": "function_call"}}},
           response(ROOT, "turn-1", "timed", 10),
           {"__rollout": {"thread": ROOT, "type": "response_item", "payload": {"type": "function_call_output"}}},
           extra, terminal())
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    assert list(await metrics.conn.execute_fetchall(
        "SELECT total_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, input_tokens, "
        "response_ms, cost_nanousd, pricing_status FROM usage_observations WHERE output_tokens IS NULL"
    )) == [(*expected, None, None, None, "unpriced")]
    model, = await query.codex(metrics.conn)
    turn, = await query.codex_turns(metrics.conn)
    assert (model["responses"], model["timed_responses"], model["coverage_pct"]) == (1, 1, 100)
    assert (turn["responses"], turn["timed_responses"], turn["output_tokens"]) == (1, 1, 10)


async def test_model_update_during_preparation_keeps_origin_and_prices_response_evidence(
    native_runtime, metrics, tmp_path, monkeypatch, codex_catalog_peer,
):
    from server.agent_manager import AgentManager
    from server.sessions import owner_runtime

    manager, database, session, mode, starts, _ = native_runtime
    original = owner_runtime.validate_claimed_attachments
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused(*args):
        entered.set()
        await release.wait()
        await original(*args)

    monkeypatch.setattr(owner_runtime, "validate_claimed_attachments", paused)
    mode[0] = "control_output"
    agent_id = session.agent_id
    receipt = await manager.start_message(session.id, "Pause during preparation")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await AgentManager(database).update_agent(agent_id, user_id=session.user_id, model="fixture-old")
    finally:
        release.set()
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    assert starts[-1].model == "fixture-old"
    frame = response(ROOT, "turn-1", "actual", 10)
    frame["__rollout"]["payload"].update(model="gpt-5.4", service_tier="default")
    inject(tmp_path, frame, terminal())
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    assert list(await metrics.conn.execute_fetchall(
        "SELECT request_id, agent_id, model, pricing_status FROM usage_observations"
    )) == [(receipt.request_id, agent_id, "gpt-5.4", "exact")]


async def test_retry_keeps_both_consumptions_with_distinct_attempts(native_runtime, metrics, tmp_path, monkeypatch):
    manager, _, session, _, _, _ = native_runtime
    monkeypatch.setattr(manager, "_TRANSIENT_RETRY_BASE_DELAY", .001)
    receipt = await start_output(native_runtime)
    first = session._run.backend.active_turn
    failed = terminal("failed")
    failed["params"]["turn"]["error"] = {"message": "Busy", "codexErrorInfo": "serverOverloaded"}
    inject(tmp_path, response(ROOT, "turn-1", "first", 13), failed)
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None
                and session._run.backend.active_turn.attempt_id != first.attempt_id)
    second = session._run.backend.active_turn
    inject(tmp_path, response(second.thread_id, second.turn_id, "second", 17),
           {"method": "turn/completed", "params": {"threadId": second.thread_id,
               "turn": {"id": second.turn_id, "status": "completed"}}})
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    assert list(await metrics.conn.execute_fetchall(
        "SELECT request_id, attempt_id, agent_id, output_tokens FROM usage_observations ORDER BY output_tokens"
    )) == [(receipt["request_id"], first.attempt_id, session.agent_id, 13),
           (receipt["request_id"], second.attempt_id, session.agent_id, 17)]


async def test_cold_resume_does_not_recount_completed_responses(native_runtime, metrics, tmp_path):
    manager, _, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    inject(tmp_path, response(ROOT, "turn-1", "first", 10), terminal())
    await wait_dispatch_idle(manager, session.id)
    (tmp_path / "native-injections.jsonl").unlink()
    await submit_client_message(manager, session.id, "Continue", [], "next", wiki_mode=None)
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    inject(tmp_path, response(ROOT, "turn-2", "second", 20), {"method": "turn/completed", "params": {
        "threadId": ROOT, "turn": {"id": "turn-2", "status": "completed"}}})
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    rows = await query.codex(metrics.conn)
    assert sum(row["responses"] for row in rows) == 2
    assert sum(row["output_tokens"] for row in rows) == 30
    assert list(await metrics.conn.execute_fetchall(
        "SELECT COUNT(DISTINCT request_id), COUNT(*), SUM(output_tokens) FROM usage_observations"
    )) == [(2, 2, 30)]
    runs = await query.codex_runs(metrics.conn)
    assert {row["preparation_mode"] for row in runs} == {"new", "resume"}
    assert all(row["spawn_ms"] >= 0 and row["metrics_collection_complete"] == 1 for row in runs)


async def test_response_before_delayed_start_ack_uses_the_eventually_accepted_root(
    native_runtime, metrics, tmp_path, monkeypatch,
):
    from tests.native_app_server import wire_frames

    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 3)
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "control_delayed_ack"
    receipt = await submit_client_message(manager, session.id, "Delayed proof", [], "delayed-proof", wiki_mode=None)
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    request, = [frame for frame in wire_frames(tmp_path) if frame.get("method") == "turn/start"]
    progress = item(ROOT, "turn-1", "progress-before-ack", "Generated before acceptance proof")
    progress["params"]["item"]["phase"] = "commentary"
    inject(tmp_path, progress, response(ROOT, "turn-1", "completed-before-ack", 13),
           {"__rollout": {"thread": ROOT, "type": "response_item", "payload": {"type": "function_call_output"}}})
    # The provider has completed; allow an ordinary metadata poll while the
    # original start waiter is still open, without manufacturing a root proof.
    await asyncio.sleep(.35)
    inject(tmp_path, {"id": request["id"], "result": {"turn": {"id": "turn-1"}}},
           item(ROOT, "turn-1", "final", "Accepted root answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "success"
    await metrics.drain()
    normal = await query.codex_turns(metrics.conn)
    assert sum(row["output_tokens"] for row in normal) == 13, normal
    assert not await query.codex_anomalies(metrics.conn)
    assert list(await metrics.conn.execute_fetchall(
        "SELECT scope, request_id, output_tokens FROM usage_observations"
    )) == [("root", receipt["request_id"], 13)]


async def test_existing_child_observer_waits_for_followup_turn_association(
    native_runtime, metrics, tmp_path, monkeypatch,
):
    from server.harness.codex_activity import CodexActivityObserver

    observed = asyncio.Event()
    attach = CodexActivityObserver.set_event_handler

    def attach_barrier(observer, handler):
        def receive(events):
            if any(event.raw.get("native_turn_id") == "followup" for event in events):
                observed.set()
            return handler(events)
        attach(observer, receive)

    monkeypatch.setattr(CodexActivityObserver, "set_event_handler", attach_barrier)
    manager, database, session, _, _, _ = native_runtime
    receipt = await start_output(native_runtime)
    inject(tmp_path, child_start("child", "first"), response("child", "first", "first-response", 7),
           item("child", "first", "first-answer", "First child answer"), child_end("child", "first"))
    async with asyncio.timeout(3):
        while not await query.codex_turns(metrics.conn):
            await metrics.drain()
            await asyncio.sleep(.01)
    # The same source is already watching. Only the rollout announces the
    # next round; its native protocol notification is deliberately held back.
    inject(tmp_path,
        {"__rollout": {"thread": "child", "type": "event_msg",
                       "payload": {"type": "task_started", "turn_id": "followup"}}},
        {"__rollout": {"thread": "child", "type": "response_item",
                       "payload": {"type": "message", "role": "assistant"}}},
        response("child", "followup", "second-response", 13),
        {"__rollout": {"thread": "child", "type": "response_item",
                       "payload": {"type": "function_call_output"}}})
    await asyncio.wait_for(observed.wait(), 3)
    await metrics.drain()
    assert list(await metrics.conn.execute_fetchall("SELECT output_tokens FROM usage_observations")) == [(7,)]
    inject(tmp_path, child_start("child", "followup"), response("child", "followup", "second-response", 13),
           child_end("child", "followup"),
           item(ROOT, "turn-1", "answer", "Root answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    assert (await database.read_session_result(session.id, receipt["request_id"])).outcome.status == "success"
    await metrics.drain()
    normal = await query.codex_turns(metrics.conn)
    assert sum(row["output_tokens"] for row in normal) == 20, normal
    assert sum(row["child_responses"] for row in normal) == 2
    assert not await query.codex_anomalies(metrics.conn)
    assert list(await metrics.conn.execute_fetchall(
        "SELECT scope, COUNT(*), SUM(output_tokens) FROM usage_observations GROUP BY scope"
    )) == [("child", 2, 20)]


@pytest.mark.parametrize("limit, retained", [("count", 2), ("bytes", 0)])
async def test_unassociated_usage_capacity_loss_does_not_change_business_result(
    native_runtime, metrics, tmp_path, monkeypatch, limit, retained,
):
    from server.harness import codex_app_server
    from server.harness.codex_activity import CodexActivityObserver
    from tests.native_app_server import wire_frames

    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 3)
    if limit == "count":
        monkeypatch.setattr(codex_app_server, "_METRICS_PENDING_COUNT", 2)
    else:
        # Diagnostic detail alone fits, the combined response evidence does not.
        monkeypatch.setattr(codex_app_server, "_METRICS_PENDING_BYTES", 650)
    observed = asyncio.Event()
    attach = CodexActivityObserver.set_event_handler

    def attach_barrier(observer, handler):
        def receive(events):
            if any(event.raw.get("response_id") == "pending-7" for event in events):
                observed.set()
            return handler(events)
        attach(observer, receive)

    monkeypatch.setattr(CodexActivityObserver, "set_event_handler", attach_barrier)
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "control_delayed_ack"
    receipt = await submit_client_message(manager, session.id, "Delayed bounded usage", [], "bounded-usage", wiki_mode=None)
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    request, = [frame for frame in wire_frames(tmp_path) if frame.get("method") == "turn/start"]
    for index in range(8):
        inject(tmp_path, response(ROOT, "turn-1", f"pending-{index}", 1),
               {"__rollout": {"thread": ROOT, "type": "response_item", "payload": {"type": "function_call_output"}}})
    await asyncio.wait_for(observed.wait(), 3)
    inject(tmp_path, {"id": request["id"], "result": {"turn": {"id": "turn-1"}}},
           item(ROOT, "turn-1", "answer", "Still completes"), terminal())
    await wait_dispatch_idle(manager, session.id)
    result = await database.read_session_result(session.id, receipt["request_id"])
    assert result.outcome.status == "success" and result.fragments == ("Still completes",)
    await metrics.drain()
    report, = await query.codex_runs(metrics.conn)
    assert report["resource_state"] == "proven" and report["metrics_capacity_drops"] == 8 - retained
    assert sum(row["output_tokens"] for row in await query.codex(metrics.conn)) == retained
    assert list(await metrics.conn.execute_fetchall("SELECT COUNT(*) FROM usage_observations")) == [(retained,)]


async def test_completed_response_usage_survives_unfinished_child_and_abnormal_root(
    native_runtime, metrics, tmp_path,
):
    manager, _, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    inject(tmp_path, child_start(), response("child", "child-turn", "partial-child", 7),
           {"method": "turn/started", "params": {"threadId": ROOT,
                "turn": {"id": "unaccepted-root", "status": "inProgress"}}},
           response(ROOT, "unaccepted-root", "abnormal", 10),
           {"method": "turn/completed", "params": {"threadId": ROOT,
                "turn": {"id": "unaccepted-root", "status": "completed"}}})
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    rows = await query.codex(metrics.conn)
    assert sum(row["responses"] for row in rows) == 1
    assert sum(row["output_tokens"] for row in rows) == 7
    anomalous, = await query.codex_anomalies(metrics.conn)
    assert anomalous["native_turn_id"] == "unaccepted-root" and anomalous["output_tokens"] == 10
    assert list(await metrics.conn.execute_fetchall("SELECT scope, output_tokens FROM usage_observations")) == [
        ("child", 7),
    ]


async def test_native_monitor_separates_provider_counters_from_attempt_phases(native_runtime, metrics, tmp_path, monkeypatch):
    manager, database, session, _, _, _ = native_runtime
    receipt = await start_output(native_runtime)
    snapshot = {"method": "thread/tokenUsage/updated", "params": {
        "threadId": ROOT, "turnId": "turn-1", "tokenUsage": {
            "total": {"inputTokens": 900, "cachedInputTokens": 400, "outputTokens": 90,
                      "reasoningOutputTokens": 60, "totalTokens": 990},
            "last": {"inputTokens": 100, "outputTokens": 10}, "modelContextWindow": 100000}}}
    inject(tmp_path, snapshot, snapshot, child_start(), response("child", "child-turn", "child", 7),
           item(ROOT, "turn-1", "final", "Root answer"), terminal())
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    _, token = await create_account(database, username="monitor-operator")
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "main.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"Authorization": "Bearer " + token}) as client:
        report = await client.get("/api/monitor/overview")
        assert report.status_code == 200
        overview = report.json()
        diagnostics = {}
        for name in ("codex_runs", "codex_retirement", "codex_native_usage", "codex_steers"):
            assert name not in overview
            report = await client.get(f"/api/monitor/{name}")
            assert report.status_code == 200
            diagnostics[name] = report.json()["rows"]
    run, = diagnostics["codex_runs"]
    assert run["request_id"] == receipt["request_id"]
    assert run["root_turns"] == 1 and run["child_turns"] == 1 and run["resource_state"] == "proven"
    assert run["preparation_ms"] >= 0 and run["root_active_ms"] >= 0 and run["retirement_ms"] >= 0
    phases = {row["phase"]: row for row in diagnostics["codex_retirement"]}
    assert phases["protocol_interrupt"]["grace_ms"] == 500
    assert phases["graceful_exit"]["grace_ms"] == 2000
    assert phases["pipe_drain"]["grace_ms"] == 2000
    assert all(row["request_id"] == receipt["request_id"] and row["elapsed_ms"] >= 0
               for row in phases.values())
    counter, = diagnostics["codex_native_usage"]
    assert counter["total_tokens"] == 990 and counter["output_tokens"] == 90
    assert sum(row["output_tokens"] for row in overview["codex"]) == 7


@pytest.mark.parametrize("metrics", [4], indirect=True)
async def test_metrics_pressure_does_not_fill_business_output(native_runtime, metrics, tmp_path, monkeypatch):
    from server.harness import run as run_module

    monkeypatch.setattr(run_module, "_EVENT_BUFFER_COUNT", 2)
    manager, database, session, _, _, _ = native_runtime
    receipt = await start_output(native_runtime)
    inject(tmp_path, *(response(ROOT, "turn-1", f"response-{i}", 10) for i in range(32)),
           item(ROOT, "turn-1", "answer", "Still completes"), terminal())
    await wait_dispatch_idle(manager, session.id)
    assert metrics.dropped > 0
    assert (await database.read_session_result(session.id, receipt["request_id"])).outcome.status == "success"


async def test_usage_notifications_and_rollout_polls_cannot_extend_idle(native_runtime, metrics, tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    from server.harness import run as run_module
    from server.sessions import owner_runtime, runtime_types

    clock = SimpleNamespace(offset=0.0, time=time.time)
    clock.monotonic = lambda: time.monotonic() + clock.offset
    for module in (owner_runtime, runtime_types, run_module):
        monkeypatch.setattr(module, "time", clock)
    manager, _, session, mode, starts, events = native_runtime
    mode[0] = "control_output"
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 0)
    receipt = await manager.start_message(session.id, "Keep the original idle clock")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    progress = item(ROOT, "turn-1", "progress", "Work started")
    progress["params"]["item"]["phase"] = "commentary"
    inject(tmp_path, progress)
    await until(lambda: any(event.get("content") == "Work started" for event in events))

    async def received_noise():
        await metrics.drain()
        return (sum(row["responses"] for row in await query.codex(metrics.conn)) == 1
                and len(await query.codex_native_usage(metrics.conn)) == 1)

    clock.offset = 6
    inject(tmp_path, response(ROOT, "turn-1", "metered-response", 10),
           {"__rollout": {"thread": ROOT, "type": "response_item", "payload": {"type": "function_call_output"}}},
           {"method": "thread/tokenUsage/updated", "params": {"threadId": ROOT,
            "turnId": "turn-1", "tokenUsage": {"total": {"totalTokens": 10}, "last": {}}}})
    await wait_until(received_noise)
    clock.offset = 12
    manager._session_owners[id(session)].wake()
    completion = await asyncio.wait_for(receipt.wait(), 3)
    assert completion.outcome.status == "failed" and completion.outcome.code == "turn_timeout"
    assert len(starts) == 1


async def test_unsolicited_root_before_business_start_keeps_only_diagnostic_usage(native_runtime, metrics, tmp_path):
    manager, database, session, mode, _, _ = native_runtime
    mode[0] = "early_root"
    receipt = await manager.start_message(session.id, "Never sent")
    completion = await asyncio.wait_for(receipt.wait(), 3)
    assert completion.outcome.status == "failed"
    assert not (tmp_path / "native-business.jsonl").exists()
    await metrics.drain()
    diagnostic, = await query.codex_anomalies(metrics.conn)
    assert diagnostic["scope"] == "unbound" and diagnostic["output_tokens"] == 9
    assert await query.codex(metrics.conn) == []
    assert not await metrics.conn.execute_fetchall("SELECT 1 FROM usage_observations")


async def test_invalid_child_terminal_cannot_admit_early_rollout(native_runtime, metrics, tmp_path):
    manager, database, session, _, _, _ = native_runtime
    receipt = await start_output(native_runtime)
    rejected = child_end()
    rejected["params"]["turn"]["status"] = "invalid"
    inject(tmp_path,
           {"__rollout": {"thread": "child", "type": "event_msg",
                          "payload": {"type": "task_started", "turn_id": "child-turn"}}},
           response("child", "child-turn", "rejected", 19), rejected)
    await wait_dispatch_idle(manager, session.id)
    assert (await database.read_session_result(session.id, receipt["request_id"])).outcome.status == "failed"
    await metrics.drain()
    assert not await metrics.conn.execute_fetchall("SELECT 1 FROM usage_observations")
    diagnostic, = await query.codex_anomalies(metrics.conn)
    assert diagnostic["scope"] == "unbound" and diagnostic["output_tokens"] == 19


async def test_refused_foreign_round_of_known_child_is_diagnostic(native_runtime, metrics, tmp_path):
    manager, _, session, _, _, _ = native_runtime
    await start_output(native_runtime)
    foreign = child_start("child", "foreign")
    foreign["params"]["turn"]["rootTurnId"] = "another-root"
    inject(tmp_path, child_start("child", "accepted"), response("child", "accepted", "ok", 7),
           child_end("child", "accepted"), foreign, response("child", "foreign", "foreign", 11))
    await wait_dispatch_idle(manager, session.id)
    await metrics.drain()
    assert sum(row["output_tokens"] for row in await query.codex(metrics.conn)) == 7
    diagnostic, = await query.codex_anomalies(metrics.conn)
    assert diagnostic["native_turn_id"] == "foreign" and diagnostic["output_tokens"] == 11
    assert list(await metrics.conn.execute_fetchall("SELECT output_tokens FROM usage_observations")) == [(7,)]


async def test_delegated_session_and_parent_return_keep_their_own_usage_after_deletion(
    native_runtime, metrics, tmp_path,
):
    from server.agent_manager import AgentManager
    from server.delegations import DelegationManager

    manager, database, parent, mode, _, _ = native_runtime
    mode[0] = "control_output"
    worker = await AgentManager(database).create_agent(name="Worker", backend="codex", user_id=parent.user_id)
    delegations = DelegationManager()
    delegations.bind(manager, database)
    try:
        work = await delegations.start_delegation(parent_session_id=parent.id, agent_name="Worker", request="Review")
        child = manager.get_session(work.delegation_id)
        await until(lambda: child._run.backend is not None and child._run.backend.active_turn is not None)
        child_request = manager.dispatch_snapshot(child.id)["active_request_id"]
        inject(tmp_path, response(ROOT, "turn-1", "worker", 11),
               item(ROOT, "turn-1", "review", "Review complete"), terminal())
        await wait_dispatch_idle(manager, child.id)
        await until(lambda: parent._run.backend is not None and parent._run.backend.active_turn is not None)
        returned = await database.get_source_submission("delegation", f"agent-terminal:{work.work_id}", session_id=parent.id)
        assert work.state == "completed"
        assert returned["payload"]["operation"]["content"].endswith(
            f"[agent-reply:Worker delegation={child.id}]\nReview complete")
        assert manager.dispatch_snapshot(parent.id)["active_request_id"] == returned["request_id"] != child_request
        active = parent._run.backend.active_turn
        inject(tmp_path, response(active.thread_id, active.turn_id, "parent", 17),
               item(active.thread_id, active.turn_id, "reply", "Review received"),
               {"method": "turn/completed", "params": {"threadId": active.thread_id,
                   "turn": {"id": active.turn_id, "status": "completed"}}})
        await wait_dispatch_idle(manager, parent.id)
        assert (await database.read_session_result(parent.id, returned["request_id"])).reply_text() == "Review received"
        assert await manager.delete_session(child.id)
        await metrics.drain()
        assert list(await metrics.conn.execute_fetchall(
            "SELECT agent_id, session_id, request_id, output_tokens FROM usage_observations ORDER BY output_tokens"
        )) == [(worker["id"], child.id, child_request, 11), (parent.agent_id, parent.id, returned["request_id"], 17)]
    finally:
        delegations.shutdown()


async def test_normal_model_ttft_excludes_anomalous_and_unbound_turns(metrics):
    from server.monitor import Event

    metrics.record(Event(kind="codex_response", duration_ms=1000, detail={
        "model": "shared", "output_tokens": 10, "scope": "root", "response_id": "normal",
        "native_thread_id": ROOT, "native_turn_id": "normal"}))
    for scope, latency in (("root", 20), ("anomalous_root", 9000), ("unbound", 99000)):
        metrics.record(Event(kind="codex_turn_latency", duration_ms=latency, detail={
            "model": "shared", "scope": scope, "native_thread_id": ROOT, "native_turn_id": scope}))
    await metrics.drain()
    normal, = await query.codex(metrics.conn)
    assert normal["avg_turn_ttft_ms"] == 20


@pytest.mark.parametrize("phase", ["active", "preparation"])
async def test_native_retirement_cutoff_includes_a_stalled_supplementary_file_read(native_runtime, metrics, tmp_path, monkeypatch, phase):
    from server.harness import codex_activity, codex_app_server

    entered, release = threading.Event(), threading.Event()
    held = set()
    read = os.read
    source = tmp_path / "codex-home" / "sessions" / f"rollout-{ROOT}.jsonl"

    def hold_source(fd, size):
        if Path(f"/proc/self/fd/{fd}").resolve() == source:
            held.add(Path(f"/proc/self/fd/{fd}"))
            entered.set()
            assert release.wait(3), "test did not release its supplementary file read"
        return read(fd, size)

    manager, database, session, _, _, _ = native_runtime
    if phase == "preparation":
        monkeypatch.setattr(codex_app_server, "_METRICS_CLOSE_GRACE", .05)
        monkeypatch.setattr(codex_activity.os, "read", hold_source)
    receipt = await start_output(native_runtime)
    run = session._run.backend
    # The active case begins after ordinary preparation. Its short retirement
    # budget must not expire the healthy initial read under suite contention.
    monkeypatch.setattr(codex_app_server, "_METRICS_CLOSE_GRACE", .05)
    monkeypatch.setattr(codex_activity.os, "read", hold_source)
    waiting = asyncio.create_task(manager.await_session_execution(session.id, timeout=4))
    try:
        await until(entered.is_set)
        inject(tmp_path, response(ROOT, "turn-1", "past-cutoff", 17),
               item(ROOT, "turn-1", "answer", "Saved before collection cutoff"), terminal())
        await asyncio.wait_for(asyncio.shield(waiting), .6)
        assert run.retirement_state == "proven" and not release.is_set()
        result = await database.read_session_result(session.id, receipt["request_id"])
        assert result.outcome.status == "success"
        await metrics.drain()
        report, = await query.codex_runs(metrics.conn)
        assert report["metrics_collection_complete"] == 0
    finally:
        release.set()
        await waiting
        await until(lambda: all(descriptor.resolve() != source for descriptor in held))
    await metrics.drain()
    assert await query.codex(metrics.conn) == []


@pytest.mark.parametrize("failure", ["close", "finish"])
async def test_supplementary_observer_failure_closes_other_sources_without_changing_exit_proof(
    native_runtime, metrics, tmp_path, monkeypatch, failure,
):
    from server.harness import codex_app_server
    from server.harness.codex_activity import CodexActivityObserver

    closed = []

    class FailingSource(CodexActivityObserver):
        def __init__(self, *args, **kwargs):
            self.declared_thread = kwargs["native_thread_id"]
            super().__init__(*args, **kwargs)

        async def close(self, **kwargs):
            complete = await super().close(**kwargs)
            closed.append(self.declared_thread)
            if self.declared_thread == ROOT and failure == "close":
                raise OSError("source close failed after descriptor retirement")
            return complete

        def finish_metrics(self):
            if self.declared_thread == ROOT and failure == "finish":
                raise ValueError("supplementary response finalization unavailable")
            return super().finish_metrics()

    monkeypatch.setattr(codex_app_server, "CodexActivityObserver", FailingSource)
    manager, database, session, _, _, _ = native_runtime
    receipt = await start_output(native_runtime)
    run = session._run.backend
    inject(tmp_path, child_start(), response("child", "child-turn", "child", 7),
           item(ROOT, "turn-1", "answer", "Actual root result"), terminal())
    await wait_dispatch_idle(manager, session.id)
    assert set(closed) == {ROOT, "child"}
    assert run.retirement_state == "proven"
    assert (await database.read_session_result(session.id, receipt["request_id"])).outcome.status == "success"
    await metrics.drain()
    report, = await query.codex_runs(metrics.conn)
    assert report["resource_state"] == "proven" and report["metrics_collection_complete"] == 0
