"""ACP wire evidence through the Owner, retirement and personal usage report."""
import asyncio
import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from websockets.asyncio.client import connect

from server import monitor
from server.config import settings
from server.harness import antigravity_acp
from server.harness.run import HarnessRun
from server.monitor import MetricsStore
from server.routers.usage import router, summary
from server.usage import COLLECTION_ISSUES
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _conversation,
    _events,
    _rewind_at_latest_user,
    _send,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer


@pytest.fixture
async def usage(acp_installation, tmp_path, monkeypatch):
    boot, db, work, agent = acp_installation
    (work / "fixture-agent-version").write_text("1.6.4")
    owner = (await db.get_agent(agent))["user_id"]
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "product.sqlite"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    store = MetricsStore(settings.metrics_db_path)
    await store.initialize()
    monkeypatch.setattr(monitor, "monitor", store)
    managers = []

    async def report():
        await store.drain()
        return await summary({"id": owner}, managers[0], "UTC", group="model")

    try:
        async with boot(managers.append) as (client, address):
            sid = await _conversation(client, work, agent)
            yield work, address, sid, client, report
    finally:
        await store.stop()


async def test_only_root_total_survives_context_notification(usage):
    _, address, sid, _, report = usage
    frames = await _turn(address, sid, "total", "fixture context usage")
    assert frames[-1]["content"]["status"] == "success"
    row = (await report()).overview[2]
    assert row.total_tokens == 59443
    assert row.input_tokens is row.output_tokens is row.cache_pct is row.reasoning_tokens is None
    speed, = row.speeds
    assert speed.weighted is speed.latest is speed.latest_at is None
    coverage, = row.coverage
    assert (coverage.unit, coverage.observed, coverage.timed, coverage.cached) == ("prompt", 1, None, 0)
    assert coverage.parts == {}


@pytest.mark.parametrize("version", ["1.5.22", "", "1.6.4 "])
async def test_snapshot_shaped_reply_without_verified_version_is_not_an_increment(usage, version):
    work, address, sid, _, report = usage
    (work / "fixture-agent-version").write_text(version)
    frames = await _turn(address, sid, "snapshot", "fixture replay context usage")
    assert frames[-1]["content"]["status"] == "success"
    row = (await report()).overview[2]
    assert not row.coverage and row.total_tokens is None
    assert row.status == "unsupported" and row.collection_issues


async def test_empty_window_missing_usage_and_conflict_have_distinct_explanations(usage):
    _, _, _, _, report = usage
    empty = (await report()).overview[2]
    assert empty.status == "missing" and not empty.collection_issues
    missing = (await prompt_usage(usage, {}, request="missing")).overview[2]
    assert len(missing.collection_issues) == 1 and not missing.coverage
    replay = {"result": {"stopReason": "end_turn", "usage": {"totalTokens": 8}}}
    conflict = (await prompt_usage(usage, {"totalTokens": 9}, tail=[replay], request="conflict")).overview[2]
    assert len(conflict.collection_issues) == 2 and not conflict.coverage
    data = await prompt_usage(usage, {"totalTokens": 10})
    mixed = data.overview[2]
    assert mixed.status == "partial" and mixed.collection_issues == conflict.collection_issues
    assert mixed.total_tokens == 10 and mixed.coverage[0].observed == 1
    assert sum(c.observed for bucket in data.buckets for c in bucket.coverage) == 1
    group, = data.groups
    assert not group.collection_issues and group.total_tokens == 10


async def test_pre_write_rejection_has_no_prompt_observation(usage):
    work, address, sid, _, report = usage
    (work / "missing-chat-capability").write_text("protocol")
    frames = await _turn(address, sid, "prewrite", "fixture context usage")
    assert frames[-1]["content"]["status"] == "failed"
    assert not any("prompt" in item for item in _wire(work))
    assert (await report()).overview[2].status == "missing"


async def test_missing_total_followed_by_conflicting_result_is_ambiguous(usage):
    replay = {"result": {"stopReason": "end_turn", "usage": {"totalTokens": 8}}}
    data = await prompt_usage(usage, {}, tail=[replay])
    assert data.overview[2].collection_issues == [COLLECTION_ISSUES["invalid_usage"]]
    assert not data.overview[2].coverage


async def test_input_cleanup_failure_preserves_completed_prompt(usage, acp_installation, monkeypatch):
    _, address, sid, _, report = usage
    record = HarnessRun.record_installed_input
    failure = RuntimeError("Fixture input cleanup failed after EOF")
    fatal = asyncio.get_running_loop().create_future()

    async def fail_after_eof(run, **kwargs):
        await record(run, **kwargs)
        if run.process_exit_code is not None and isinstance(run._driver, antigravity_acp.AntigravityDriver):
            assert run._driver._retirement_close_confirmed and run._driver._stdout_eof_clean
            raise failure

    def observe(error, *, diagnostic):
        fatal.set_result((error, json.loads(diagnostic[1])))

    monkeypatch.setattr(HarnessRun, "record_installed_input", fail_after_eof)
    monkeypatch.setattr(acp_installation[1].health, "fail", observe)
    async with connect(address) as socket:
        await _send(socket, sid, "failed-retirement", "fixture context usage")
        error, detail = await asyncio.wait_for(fatal, 5)
    assert error is failure and detail["resource_state"] == "failed"
    assert detail["native_stop_reason"] == "end_turn"
    row = (await report()).overview[2]
    assert row.total_tokens == 59443 and row.coverage[0].observed == 1
    assert not row.collection_issues


async def test_incomplete_observation_leaves_one_unlabelled_gap(usage):
    _, address, sid, _, report = usage
    frames = await _turn(address, sid, "incomplete", "fixture partial terminal")
    assert frames[-1]["content"]["status"] == "failed"
    data = await report()
    assert data.overview[2].collection_issues == [COLLECTION_ISSUES["incomplete_prompt"]]
    row, = await monitor.monitor.conn.execute_fetchall(
        "SELECT unit,model,total_tokens,cost_nanousd FROM usage_observations WHERE session_id=?", (sid,))
    assert tuple(row) == ("gap", None, None, None)
    assert not data.groups


async def prompt_usage(usage, counts, *, request="sample", reason="end_turn", status="success", **plan):
    work, address, sid, _, report = usage
    result = {"stopReason": reason, "usage": counts}
    (work / "prompt-usage.json").write_text(json.dumps({"result": result, **plan}))
    frames = await _turn(address, sid, request, "fixture prompt usage")
    assert frames[-1]["content"]["status"] == status
    return await report()


@pytest.mark.parametrize("change", ["repeat", "metadata", "total", "type", "presence", "stop", "error", "absent"])
async def test_late_root_after_close_cannot_replace_the_first_result(usage, change):
    counts = {"totalTokens": 59443}
    original = {"result": {"stopReason": "end_turn", "usage": counts}}
    replay = {
        "repeat": original,
        "metadata": {"result": {"stopReason": "end_turn", "_meta": {"trace": 2},
                                "usage": {**counts, "_meta": {"trace": 3}}}},
        "type": {"result": {"stopReason": "end_turn", "usage": {"totalTokens": 59443.0}}},
        "presence": {"result": {"stopReason": "end_turn", "usage": {**counts, "cachedReadTokens": 0}}},
        "total": {"result": {"stopReason": "end_turn", "usage": {"totalTokens": 59444}}},
        "stop": {"result": {"stopReason": "cancelled", "usage": counts}},
        "error": {"error": {"code": -32603, "message": "Late error"}},
        "absent": {"result": {"stopReason": "end_turn"}},
    }[change]
    data = await prompt_usage(usage, counts, tail=[original, replay, original])
    wire = _wire(usage[0])
    rpc, = [item["rpc"] for item in wire if "prompt" in item]
    assert [item["usage_replay"] for item in wire if "usage_replay" in item] == [rpc] * 3
    row = data.overview[2]
    if change in {"repeat", "metadata"}:
        assert row.total_tokens == 59443 and row.coverage[0].observed == 1
    else:
        assert row.total_tokens is None and not row.coverage


def breakdown(ordinary, read, write, output, thought, total):
    return dict(inputTokens=ordinary, cachedReadTokens=read, cachedWriteTokens=write,
                outputTokens=output, thoughtTokens=thought, totalTokens=total)


async def test_exclusive_prompt_counts_include_cache_and_never_add_thought_twice(usage):
    data = await prompt_usage(usage, breakdown(2288, 7053, 0, 24, 22, 9365))
    row = data.overview[2]
    assert (row.total_tokens, row.input_tokens, row.output_tokens) == (9365, 9341, 24)
    assert (row.cache_read_tokens, row.cache_write_tokens, row.reasoning_tokens) == (7053, 0, 22)
    assert row.cache_pct == pytest.approx(75.51, abs=.01)
    assert row.usd is None and row.unpriced_reasons == ["Model absent from the local price catalog at collection time"]
    assert row.coverage[0].timed is None


async def test_equal_total_does_not_excuse_conflicting_parts(usage):
    replay = {"result": {"stopReason": "end_turn", "usage": breakdown(2289, 7052, 0, 24, 22, 9365)}}
    data = await prompt_usage(usage, breakdown(2288, 7053, 0, 24, 22, 9365), tail=[replay])
    assert not data.overview[2].coverage


@pytest.mark.parametrize(("reason", "status"), [("max_tokens", "failed"), ("cancelled", "interrupted")])
async def test_proved_consumption_survives_unsuccessful_prompt(usage, reason, status):
    data = await prompt_usage(usage, breakdown(20, 10, 5, 3, 1, 38), reason=reason, status=status)
    row = data.overview[2]
    assert (row.total_tokens, row.input_tokens, row.cache_write_tokens) == (38, 35, 5)
    assert row.cache_pct == pytest.approx(100 * 10 / 35)


async def test_no_close_capability_uses_existing_eof_with_partial_counts(usage):
    work = usage[0]
    (work / "no-close-capability").touch()
    data = await prompt_usage(usage, {"totalTokens": 8, "inputTokens": 5, "outputTokens": 3})
    row = data.overview[2]
    assert row.total_tokens == 8 and row.input_tokens is row.cache_pct is None
    assert [item["method"] for item in _wire(work) if item.get("method")] == [
        "initialize", "session/new", "session/prompt",
    ]


@pytest.mark.parametrize("mode", ["abnormal", "handled", "truncated", "clean", "refused"])
async def test_incomplete_close_does_not_publish_provisional_counts(usage, short_process_shutdown, mode):
    work, address, sid, _, report = usage
    if mode == "truncated":
        (work / "history-close-partial").touch()
    else:
        (work / "force-peer-exit").write_text(mode)
    frames = await _turn(address, sid, "shutdown", "fixture context usage")
    wire = _wire(work)
    assert any(item.get("method") == "session/close" for item in wire)
    if mode != "truncated":
        assert any(item.get("held_close") == mode for item in wire)
        assert frames[-1]["content"]["status"] == "success"
    row = (await report()).overview[2]
    assert not row.coverage and row.status == "unavailable" and row.collection_issues


@pytest.mark.parametrize("counts", [
    breakdown(2288, 7053, 0, 24, 22, 9366),
    breakdown(2288, -1, 0, 24, 22, 9365),
    breakdown(2288, 7053, False, 24, 22, 9365),
    breakdown(2288, 7053, 0, 24, 25, 9365),
    {"totalTokens": 10, "inputTokens": 8, "thoughtTokens": 4},
    {"totalTokens": 10, "inputTokens": 8, "outputTokens": 4},
    {"totalTokens": True}, {"totalTokens": -1}, {"totalTokens": 2**63},
])
async def test_untrustworthy_prompt_total_is_not_counted(usage, counts):
    assert not (await prompt_usage(usage, counts)).overview[2].coverage


@pytest.mark.parametrize("during", ["compaction", "close-compaction"])
async def test_live_compaction_disqualifies_the_entire_prompt(usage, during):
    data = await prompt_usage(usage, {"totalTokens": 33}, during=during)
    assert not data.overview[2].coverage


@pytest.mark.parametrize(("reason", "status"), [
    ("end_turn", "failed"), ("max_tokens", "failed"), ("cancelled", "interrupted"),
])
async def test_eof_with_unfinished_foreground_work_does_not_prove_complete_group(usage, monkeypatch, reason, status):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    (usage[0] / "no-close-capability").touch()
    data = await prompt_usage(usage, {"totalTokens": 33}, during="pending-child", reason=reason, status=status)
    assert not data.overview[2].coverage


@pytest.mark.parametrize("during", ["changed-model", "duplicate-model"])
async def test_uncertain_model_preserves_counts_without_a_model_label(usage, during):
    data = await prompt_usage(usage, {"totalTokens": 33}, during=during)
    assert data.overview[2].total_tokens == 33
    group, = data.groups
    assert group.label_status == "unknown" and group.usd is None


@pytest.mark.parametrize("identifier", ["private-registered-value-4891", "broken-\ud800", "owner@example.org"])
async def test_unsafe_model_keeps_usage_and_other_samples_in_same_batch(usage, acp_installation, monkeypatch, identifier):
    work, address, sid, client, report = usage
    monkeypatch.setattr(settings, "auth_token", "registered-value-4891")
    frames = await _turn(address, sid, "normal", "fixture context usage")
    assert frames[-1]["content"]["status"] == "success"
    (work / "fixture-model-options.json").write_text(json.dumps([{"value": identifier, "name": "Extra"}]))
    (work / "use-last-model").touch()
    other = await _conversation(client, work, acp_installation[3])
    frames = await _turn(address, other, "unsafe", "fixture context usage")
    assert frames[-1]["content"]["status"] == "success"
    assert [item["model"] for item in _wire(work) if "prompt" in item] == ["fixture", identifier]
    data = await report()
    assert data.overview[2].total_tokens == 118886
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=client.headers) as api:
        response = await api.get("/api/usage/summary", params={"tz": "UTC", "group": "model"})
    assert response.status_code == 200
    assert identifier not in response.text
    assert sorted(row["label_status"] for row in response.json()["groups"]) == ["named", "unknown"]
    stored, = await monitor.monitor.conn.execute_fetchall(
        "SELECT model FROM usage_observations WHERE session_id=?", (other,))
    assert stored[0] is None
    assert sorted(row.label_status for row in data.groups) == ["named", "unknown"]
    assert identifier not in data.model_dump_json()
    assert not monitor.monitor.health.failed_batches


async def test_usage_identity_does_not_copy_secrets_from_native_session_ids(usage, monkeypatch):
    work, _, sid, _, _ = usage
    secret = "fixture-registered-key-1702"
    monkeypatch.setattr(settings, "auth_token", secret)
    (work / "native-root-id").write_text("opaque-" + secret)
    assert (await prompt_usage(usage, {"totalTokens": 3})).overview[2].total_tokens == 3
    key, = await monitor.monitor.conn.execute_fetchall(
        "SELECT source_identity FROM usage_observations WHERE session_id=?", (sid,))
    assert secret not in key[0]


async def test_steered_group_counts_neither_opening_nor_tail(usage):
    work, address, sid, _, report = usage
    async with connect(address) as socket:
        await _send(socket, sid, "opening", "fixture steering usage")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        await _send(socket, sid, "correction", "Second input")
        frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "success"
    prompts = [item for item in _wire(work) if "prompt" in item]
    assert len(prompts) == 2 and prompts[0]["pid"] == prompts[1]["pid"]
    assert (await report()).overview[2].status == "missing"


async def test_cold_resume_switches_models_without_recounting_old_rpc_or_child(usage, monkeypatch):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    work, _, sid, client, _ = usage
    hydrogen = "gemini-4-hydrogen"
    (work / "fixture-model-options.json").write_text(json.dumps([{"value": hydrogen, "name": "Hydrogen"}]))
    (work / "fixture-host-model").write_text(hydrogen)
    first = breakdown(13170, 0, 0, 23, 21, 13193)
    data = await prompt_usage(usage, first, request="first")
    assert data.overview[2].total_tokens == 13193
    opening, = [item for item in _wire(work) if "prompt" in item]
    assert opening["model"] == hydrogen and opening["effort"] == "low"
    changed = await client.patch(f"/api/sessions/{sid}", json={
        "expected_backend": BACKEND, "expected_configuration_version": 0,
        "model": "fixture-next", "reasoning_effort": "low",
    })
    assert changed.status_code == 200, changed.text
    (work / "replay-public-compaction").touch()
    prior = {"id": opening["rpc"], "result": {"stopReason": "end_turn", "usage": first}}
    data = await prompt_usage(usage, breakdown(2307, 10976, 0, 415, 377, 13698), request="second", prior=prior)
    assert data.overview[2].total_tokens == 26891
    second, original = data.groups
    assert (original.label, original.total_tokens, original.usd) == (hydrogen, 13193, None)
    assert (second.label, second.total_tokens, second.reasoning_tokens) == ("fixture-next", 13698, 377)
    assert second.cache_pct == pytest.approx(100 * 10976 / 13283)
    _, resumed = [item for item in _wire(work) if "prompt" in item]
    assert resumed["pid"] != opening["pid"] and resumed["model"] == "fixture-next"
    rows = await monitor.monitor.conn.execute_fetchall(
        "SELECT source_identity,pricing_status FROM usage_observations WHERE session_id=? ORDER BY completed_at", (sid,))
    identities = [json.loads(key) for key, _ in rows]
    assert [key[2] for key in identities] == [opening["rpc"], resumed["rpc"]]
    assert identities[0][:2] == identities[1][:2]
    assert all(key[0] == BACKEND and key[1] and key[1] != NATIVE_SESSION for key in identities)
    assert [status for _, status in rows] == ["unpriced", "unpriced"]


async def test_manual_compact_never_contributes_a_prompt(usage):
    work, address, sid, client, report = usage
    (work / "advertise-compact").touch()
    (work / "compact-prompt-result").write_text("usage")
    await prompt_usage(usage, {"totalTokens": 35})
    async with connect(address) as socket:
        response = await client.post(f"/api/sessions/{sid}/submissions", json={
            "expected_backend": BACKEND, "operation": {"kind": "compact"}, "client_request_id": "compact",
        })
        assert response.json()["accepted"]
        terminal = (await _events(socket, lambda e: e["type"] == "result" and e.get("terminal")))[-1]
        assert terminal["content"]["compact"]["request_returned"]
    row = (await report()).overview[2]
    assert row.total_tokens == 35 and not row.collection_issues


async def _rewound_usage(usage, db):
    work, address, parent, client, report = usage
    for key in ("retained", "replaced"):
        assert (await _turn(address, parent, key, key))[-1]["content"]["status"] == "success"
    child = await _rewind_at_latest_user(client, db, parent)
    return work, address, child, client, report


@pytest.mark.parametrize("replayed_total", [33, 34])
async def test_private_history_load_still_checks_original_root_replies(usage, acp_installation, replayed_total):
    child_usage = await _rewound_usage(usage, acp_installation[1])
    work = child_usage[0]
    reply = {"stopReason": "end_turn", "usage": {"totalTokens": replayed_total}}
    data = await prompt_usage(child_usage, {"totalTokens": 33}, load=reply)
    rpc, = [item["rpc"] for item in _wire(work) if "fixture prompt usage" in item.get("prompt", "")]
    assert any(item.get("usage_at_load") == rpc for item in _wire(work))
    assert data.overview[2].total_tokens == (33 if replayed_total == 33 else None)


@pytest.mark.parametrize("ending", ["normal-exit", "term-after-refusal", "before-ack", "load-truncated"])
async def test_private_history_failure_keeps_only_sealed_usage(
    usage, acp_installation, short_process_shutdown, monkeypatch, ending,
):
    db = acp_installation[1]
    work, address, child, _, report = await _rewound_usage(usage, db)
    result = {"stopReason": "end_turn", "usage": {"totalTokens": 59443}}
    (work / "prompt-usage.json").write_text(json.dumps({"result": result}))
    if ending == "before-ack":
        (work / "force-peer-exit").write_text("eof-before-term")
    elif ending == "load-truncated":
        (work / "history-load-damaged").write_bytes(b'{"jsonrpc":')
    else:
        (work / "refuse-load").touch()
    runs = []
    interrupt = antigravity_acp.AntigravityDriver.interrupt

    async def observe_retirement(driver, io):
        runs.append(io)
        if ending == "term-after-refusal":
            # The original close already succeeded. Hold only the cleanup
            # close so the peer closes stdout but needs TERM to exit.
            (work / "force-peer-exit").write_text("eof-before-term")
        await interrupt(driver, io)

    monkeypatch.setattr(antigravity_acp.AntigravityDriver, "interrupt", observe_retirement)
    outcome = (await _turn(address, child, "opening", "fixture prompt usage"))[-1]["content"]
    assert outcome["status"] == "failed" and outcome["code"] == "replay_installation_unknown"
    wire = _wire(work)
    assert any(frame.get("method") == "session/load" for frame in wire) == (ending != "before-ack")
    session, = await db.load_sessions(session_id=child)
    assert session["fork_needs_replay"]
    run, = runs
    assert run.retirement_state == "proven"
    data = await report()
    row = data.overview[2]
    if ending == "term-after-refusal":
        assert run.process_exit_code == 0 and any(p["phase"] == "term_exit" for p in run.retirement_phases)
        assert any(frame.get("held_close") == "eof-before-term" for frame in wire)
    sealed = ending in {"normal-exit", "term-after-refusal"}
    if sealed:
        assert outcome["native_stop_reason"] == "end_turn"
        errors = [(item.get("tool_input") or {}).get("provider_error") for item in await db.load_messages(child)]
        assert any(e and e["method"] == "session/load" and e["code"] == -32002 for e in errors)
        assert row.total_tokens == 59443 and row.coverage[0].observed == 1
    else:
        assert row.total_tokens is None and not row.coverage
    stored, = await monitor.monitor.conn.execute_fetchall(
        "SELECT unit, scope FROM usage_observations WHERE session_id=?", (child,))
    assert tuple(stored) == (("prompt", None) if sealed else ("gap", "incomplete_prompt"))
