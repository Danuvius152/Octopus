"""Personal history through the account API and real WAL store."""
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server import deps, monitor
from server.config import settings
from server.database import Database
from server.monitor import MetricsStore, UsageObservation
from server.monitor import store as storage
from server.usage import pricing
from tests.accounts import create_account

URL = "/api/usage/summary"
END = datetime.fromisoformat("2026-11-02T04:45Z").timestamp()


def sample(owner, key, *, at=END - 1, backend="codex", unit="response", agent=None, **fields):
    return UsageObservation(user_id=owner, agent_id=agent, backend=backend, unit=unit,
                            source_identity="secret-" + key, completed_at=at, session_id="secret-session",
                            request_id="secret-request", attempt_id="secret-attempt", **fields)


@pytest.fixture
async def history(tmp_path, monkeypatch):
    from server.routers.usage import router

    app = FastAPI()
    app.include_router(router)
    database = Database(":memory:")
    await database.initialize()
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "app.db"))
    monkeypatch.setattr(settings, "metrics_db_path", str(tmp_path / "metrics.db"))
    store = MetricsStore(settings.metrics_db_path)
    monkeypatch.setattr(monitor, "monitor", store)
    clock = SimpleNamespace(time=lambda: END - 40 * 86400)
    monkeypatch.setattr(storage, "time", clock)
    await store.initialize()
    clock.time = lambda: END
    try:
        user, token = await create_account(database)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers={"Authorization": "Bearer " + token}, params={"tz": "UTC"}) as client:
            yield client, store, user["id"]
    finally:
        await store.stop()
        await database.close()


@pytest.mark.parametrize(("last_read", "ratio", "available"), [(None, 26, 2), (0, 13, 3)])
async def test_weighted_response_metrics_and_coverage(history, last_read, ratio, available):
    client, store, owner = history
    for i, (inputs, read, output, ms) in enumerate([
        (100, 80, 100, 2000), (900, 180, 200, 10000), (1000, last_read, 50, None),
    ]):
        store.record(sample(owner, str(i), at=END - 3 + i, input_tokens=inputs, output_tokens=output,
                            cache_read_tokens=read, response_ms=ms, total_tokens=inputs + output,
                            pricing_status="standard_estimate" if i < 2 else "unpriced",
                            cost_nanousd=490 if i < 2 else None))
    await store.drain()
    response = await client.get(URL)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    summary = response.json()
    assert summary["window"] == "7d"
    codex, claude, agy = summary["overview"]
    assert [r["backend"] for r in (codex, claude, agy)] == ["codex", "claude-code", "antigravity-cli"]
    assert claude["total_tokens"] is None and agy["usd"] is None
    assert codex["total_tokens"] == 2350 and codex["cache_pct"] == ratio
    assert codex["usd"] == codex["standard_usd"] == "0.000000980"
    assert codex["speeds"] == [dict(backend="codex", weighted=25, latest=20, latest_at=END - 2,
                                    latest_ambiguous=False)]
    assert codex["coverage"] == [dict(unit="response", observed=3, totals=3, cached=available, timed=2, priced=2,
                                      parts={"input": 3, "output": 3, "read": available})]


def instant(text):
    return datetime.fromisoformat(text).timestamp()


async def test_installation_refusals_are_uncacheable_and_usage_recovers(history, monkeypatch):
    from server.main import app

    client, store, owner = history
    store.record(sample(owner, "visible", total_tokens=20))
    await store.drain()
    health = SimpleNamespace(state="starting")
    monkeypatch.setattr(app.state, "service_health", health, raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers=client.headers, params={"tz": "UTC"}) as main:
        for phase in ("starting", "stopping", "fatal"):
            health.state = phase
            res = await main.get(URL)
            assert res.status_code == 503 and res.headers.get("cache-control") == "no-store"
        health.state = "ready"
        recovered = await main.get(URL)
        assert recovered.status_code == 200 and recovered.json()["overview"][0]["total_tokens"] == 20


async def test_usage_cannot_assume_application_paths_from_another_format(history):
    import sqlite3
    from contextlib import closing

    client, _, _ = history
    with closing(sqlite3.connect(settings.db_path)) as db:
        db.execute("CREATE TABLE applications(app_dir TEXT)")
        db.execute("PRAGMA user_version=999")
    response = await client.get(URL)
    assert response.status_code == 503 and response.headers["cache-control"] == "no-store"


async def test_reports_recheck_layout_after_successful_reads(history, tmp_path, monkeypatch):
    import asyncio
    import json

    from server.cli import do_monitor
    from server.routers.monitor import router

    client, store, owner = history
    store.record(sample(owner, "visible", total_tokens=20))
    await store.drain()
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "accounts"))
    state = tmp_path / "accounts" / "other" / "wiki"
    state.mkdir(parents=True)
    app = FastAPI()
    app.include_router(router)
    args = SimpleNamespace(report="resources", since="24h")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=client.headers) as admin:
        async def check(safe):
            response = await client.get(URL)
            expected = 200 if safe else 503
            assert response.status_code == expected
            assert (await admin.get("/api/monitor/resources")).status_code == expected
            health = (await admin.get("/api/monitor/health")).json()
            assert (health["status"] != "unavailable") == safe
            if safe:
                assert response.json()["overview"][0]["total_tokens"] == 20
            with pytest.raises(SystemExit) as result:
                await asyncio.to_thread(do_monitor, args)
            assert result.value.code == (0 if safe else 1)

        await check(True)
        journal = tmp_path / "metrics.db-journal"
        journal.symlink_to(tmp_path / "absent")
        await check(False)
        journal.unlink()
        await check(True)
        registration = state / "config.json"
        registration.write_text(json.dumps(dict(root=str(journal / "vault"), curator_agent_id="a", vault_id="a" * 32)))
        await check(False)
        registration.unlink()
        await check(True)


async def test_usage_gaps_are_private_windowed_and_never_contribute_samples(history):
    client, store, owner = history
    for key, account, scope, at in (
        ("current", owner, "unverified_version", END - 10),
        ("foreign", "someone-else", "missing_usage", END - 10),
        ("older", owner, "invalid_usage", END - 86401),
    ):
        store.record(sample(account, key, at=at, backend="antigravity-cli", unit="gap", scope=scope, model="unpriced"))
    await store.drain()
    for group in ("backend", "model", "agent"):
        data = (await client.get(URL, params={"window": "24h", "group": group})).json()
        if group == "model":
            assert not data["groups"]
            continue
        row, = data["groups"]
        assert row["status"] == "unsupported"
        assert row["collection_issues"] == ["Prompt usage is unverified for this AGY version."]
        assert not row["coverage"] and not row["speeds"] and not row["unpriced_reasons"]
        assert all(b["total_tokens"] is b["usd"] is None and not b["coverage"] for b in data["buckets"])
    longer = (await client.get(URL, params={"window": "7d", "backend": "codex"})).json()
    assert len(longer["overview"][2]["collection_issues"]) == 2
    assert not longer["groups"]


async def test_unpriced_history_distinguishes_missing_evidence_from_local_catalog_gaps(history):
    client, store, owner = history
    for reason, model, tier in (("missing_model", None, None), ("unknown_model", "unlisted", None),
                                ("unsupported_tier", "known", "fast")):
        store.record(sample(owner, reason, model=model, service_tier=tier, total_tokens=10, unpriced_reason=reason))
    await store.drain()
    summary = (await client.get(URL)).json()
    for row in (summary["overview"][0], summary["groups"][0]):
        assert row["total_tokens"] == 30 and row["usd"] is None
        assert set(row["unpriced_reasons"]) == {
            "Model not recorded",
            "Model absent from the local price catalog at collection time",
            "Service tier absent from the local price catalog at collection time",
        }


async def test_astra_catalog_change_preserves_historical_prices_and_gaps_on_replay(history):
    client, store, owner = history
    old_version = "2026-12-27.2"
    assert pricing.CATALOG.version != old_version
    model = "gpt-6.3-astra"
    counts = dict(input_tokens=100, cache_read_tokens=25, cache_write_tokens=0,
                  output_tokens=10, total_tokens=110, service_tier="default")
    store.record(sample(owner, "a", **counts, model="gpt-5.4", catalog_version=old_version,
                        pricing_status="exact", cost_nanousd=343_750))
    store.record(sample(owner, "b", **counts, model=model, catalog_version=old_version,
                        pricing_status="unpriced", unpriced_reason="unknown_model"))
    await store.drain()
    for key in ("b", "c"):
        store.record(pricing.price(sample(owner, key, **counts, model=model)))
    await store.drain()

    row = (await client.get(URL)).json()["overview"][0]
    assert row["usd"] == "0.001353750"
    assert row["coverage"][0]["observed"] == 3 and row["coverage"][0]["priced"] == 2
    assert row["unpriced_reasons"] == ["Model absent from the local price catalog at collection time"]
    assert list(await store.conn.execute_fetchall(
        "SELECT catalog_version, cost_nanousd, unpriced_reason FROM usage_observations ORDER BY source_identity"
    )) == [
        (old_version, 343_750, None), (old_version, None, "unknown_model"), (pricing.CATALOG.version, 1_010_000, None),
    ]


async def test_claude_history_keeps_unattributed_and_unlisted_tiers_distinct_on_refresh(history):
    client, store, owner = history
    for model, tier in (("unattributed", None), ("unlisted-tier", "fast")):
        store.record(sample(owner, model, backend="claude-code", unit="result", scope="model_increment",
                            model=model, service_tier=tier, total_tokens=10, unpriced_reason="unsupported_tier"))
    store.record(sample(owner, "priced", backend="claude-code", unit="result", scope="model_increment",
                        model="priced", total_tokens=5, pricing_status="standard_estimate", cost_nanousd=490))
    await store.drain()
    unattributed = "Could not determine which model used the service tier"
    unlisted = "Service tier absent from the local price catalog at collection time"
    for group in ("backend", "agent", "model"):
        summary = (await client.get(URL, params={"group": group})).json()
        rows = summary["groups"]
        if group == "model":
            assert {row["label"]: row["unpriced_reasons"] for row in rows} == {
                "unattributed": [unattributed], "unlisted-tier": [unlisted], "priced": [],
            }
        else:
            combined, = rows
            assert set(combined["unpriced_reasons"]) == {unattributed, unlisted}
        overview = summary["overview"][1]
        assert set(overview["unpriced_reasons"]) == {unattributed, unlisted}
        assert overview["usd"] == overview["standard_usd"] == "0.000000490"
        coverage, = overview["coverage"]
        assert (overview["total_tokens"], coverage["observed"], coverage["priced"]) == (25, 3, 1)


async def test_equal_bucket_prices_identify_the_standard_estimate(history):
    client, store, owner = history
    for i, price in enumerate(("exact", "standard_estimate")):
        store.record(sample(owner, price, at=END - 3601 + i * 3600, total_tokens=10,
                            cost_nanousd=490, pricing_status=price))
    await store.drain()
    exact, estimate = (await client.get(URL, params={"window": "24h"})).json()["buckets"][-2:]
    assert exact["coverage"] == estimate["coverage"]
    assert exact["usd"] == estimate["usd"] == "0.000000490"
    assert exact["standard_usd"] is None and estimate["standard_usd"] == estimate["usd"]


async def test_equal_totals_keep_reasoning_counts_and_repeated_reading_times(history):
    client, store, owner = history
    for available, hour in enumerate(("05", "06"), start=1):
        at = instant(f"2026-11-01T{hour}:30Z")
        for i in range(3):
            store.record(sample(owner, f"{hour}-{i}", model=hour, at=at, input_tokens=10, output_tokens=5,
                                reasoning_tokens=0 if i < available else None, response_ms=1000))
    await store.drain()
    data = (await client.get(URL, params={"group": "model", "tz": "America/New_York"})).json()
    for row in data["groups"]:
        coverage, = row["coverage"]
        assert coverage["totals"] == coverage["observed"] == 3
        assert coverage["parts"]["reasoning"] == {"05": 1, "06": 2}[row["label"]]
        assert row["speeds"][0]["latest_ambiguous"] is True
    assert len(data["groups"]) == 2


@pytest.mark.parametrize(("end", "hours"), [("2026-03-09T03:45Z", 23), ("2026-11-02T04:45Z", 25)])
async def test_calendar_hours_and_exclusive_end(history, end, hours):
    client, store, owner = history
    cutoff = instant(end)
    storage.time.time = lambda: cutoff
    await store.conn.execute("UPDATE store_meta SET enabled_at=?, pruned_before=NULL", (cutoff - 10 * 86400,))
    await store.conn.commit()
    start = cutoff - hours * 3600 + 900
    for i, at in enumerate((start - 1, start + 3600, start + 7200, cutoff)):
        store.record(sample(owner, str(i), at=at, total_tokens=10 + i))
    await store.drain()
    opts = {"window": "today", "tz": "America/New_York"}
    data = (await client.get(URL, params=opts)).json()
    assert (data["start_utc"], data["end_utc"]) == (start, cutoff)
    buckets = data["buckets"]
    assert len(buckets) == hours and buckets[-1]["partial"] and not buckets[0]["partial"]
    assert buckets[-1]["end_utc"] == cutoff
    assert [b["start_utc"] for b in buckets] == list(range(int(start), int(cutoff), 3600))
    assert [b["total_tokens"] for b in buckets[:3]] == [None, 11, 12]
    if hours == 25:
        assert [b["offset_seconds"] for b in buckets[1:3]] == [-14400, -18000]
    assert data["overview"][0]["total_tokens"] == 23
    rolling = (await client.get(URL, params={**opts, "window": "24h"})).json()
    assert rolling["start_utc"] == cutoff - 86400
    assert len(rolling["buckets"]) == 25 and rolling["buckets"][0]["partial"]
    storage.time.time = lambda: cutoff + 3600
    week = (await client.get(URL, params={**opts, "window": "7d"})).json()
    yesterday, today = week["buckets"][-2:]
    assert yesterday["end_utc"] - yesterday["start_utc"] == hours * 3600
    assert yesterday["total_tokens"] == 36 and today["total_tokens"] is None


async def test_short_retention_before_sweep_and_later_enablement(history, monkeypatch):
    client, store, owner = history
    monkeypatch.setattr(settings, "metrics_retention_days", 3)
    store.record(sample(owner, "old", at=END - 3 * 86400 - 1, total_tokens=100))
    await store.drain()
    data = (await client.get(URL)).json()
    assert data["truncated_by"] == "retention" and data["start_utc"] == END - 3 * 86400
    assert data["buckets"][0]["partial"] and data["overview"][0]["status"] == "missing"
    await store.conn.execute("UPDATE store_meta SET enabled_at=?", (END - 60,))
    await store.conn.commit()
    data = (await client.get(URL)).json()
    assert data["truncated_by"] == "enabled" and data["start_utc"] == END - 60
    assert len(data["buckets"]) == 1 and data["buckets"][0]["partial"]
    for tz in ("Europe/Invalid", "../UTC", "/etc/localtime", "UTC\x00"):
        assert (await client.get(URL, params={"tz": tz})).status_code == 422


async def test_private_for_administrators_and_members(history):
    from server.applications import app_scope_token
    from server.mcp_identity import mint

    client, store, admin = history
    manager = deps.get_user_manager()
    member = await manager.create_user(username="member", password="a-safe-local-test-password")
    bearer = await manager.issue_token(member["id"])
    store.record(sample(admin, "admin", model="alpha", total_tokens=100))
    store.record(sample(member["id"], "member", model="beta", total_tokens=200))
    await store.drain()
    for token, own, other, amount in ((None, "alpha", "beta", 100), (bearer, "beta", "alpha", 200)):
        headers = {"Authorization": "Bearer " + token} if token else {}
        response = await client.get(URL, params={"group": "model"}, headers=headers)
        assert response.status_code == 200
        assert all(k not in response.text for k in (other, "secret-", admin, member["id"], "test-owner"))
        data = response.json()
        assert data["overview"][0]["total_tokens"] == data["buckets"][-1]["total_tokens"] == amount
        group, = data["groups"]
        assert group["label"] == own and group["total_tokens"] == amount
        assert (await client.get(URL, params={"user_id": admin}, headers=headers)).status_code == 422
    for token in (app_scope_token("example"), mint("session"), mint("session", run_lease_id="lease")):
        assert (await client.get(URL, headers={"Authorization": "Bearer " + token})).status_code == 401
    for key, value in (("window", "all"), ("since", "1"), ("group", "user"), ("backend", "all")):
        assert (await client.get(URL, params={key: value})).status_code == 422


async def test_agent_groups_preserve_ownership_units_and_independent_clocks(history, monkeypatch):
    client, store, owner = history
    database = deps.get_user_manager().db
    for agent in ("a", "b"):
        await database.save_agent(agent_id=agent, name="Same", created_at="now", updated_at="now", user_id=owner)
        if agent == "a":
            await database.archive_agent("a")
    for key, output in (("z", 500), ("y", 200)):
        store.record(sample(owner, key, agent="a", input_tokens=0, cache_read_tokens=1, output_tokens=output,
                            response_ms=10000, turn_ms=70000, first_output_ms=2500))
    store.record(sample(owner, "zero", agent="a", input_tokens=0, cache_read_tokens=0, output_tokens=0, response_ms=0))
    store.record(sample(owner, "r", agent="a", backend="claude-code", unit="result", scope="main_only",
                        total_tokens=20, response_ms=1000, output_tokens=10))
    store.record(sample(owner, "p", agent="a", backend="antigravity-cli", unit="prompt", total_tokens=30))
    store.record(sample(owner, "b", agent="b", total_tokens=1))
    store.record(sample(owner, "d", agent="gone", total_tokens=2))
    store.record(sample(owner, "u", total_tokens=0, unpriced_reason="secret-value"))
    await store.drain()
    response = await client.get(URL, params={"group": "agent"})
    assert "secret-" not in response.text
    data = response.json()
    groups = {row["total_tokens"]: row for row in data["groups"]}
    assert len(groups) == 4 and groups[0]["label"] == "Unknown Agent" and groups[2]["label"] == "Deleted Agent"
    mixed = groups[750]
    assert mixed["label"] == groups[1]["label"] == "Same"
    assert mixed["cache_pct"] is None and mixed["turn_ms"] == 70000 and mixed["first_output_ms"] == 2500
    coverage = {c["unit"]: c for c in mixed["coverage"]}
    assert coverage["response"] == dict(unit="response", observed=3, timed=2, cached=1, totals=3, priced=0,
                                        parts={"input": 3, "output": 3, "read": 1})
    assert coverage["result"]["timed"] is coverage["prompt"]["timed"] is None
    assert "main_only" in mixed["scopes"]
    speeds = {s["backend"]: s for s in mixed["speeds"]}
    assert speeds["codex"] == dict(backend="codex", weighted=35, latest=50, latest_at=END - 1, latest_ambiguous=False)
    assert speeds["claude-code"]["weighted"] is None
    params = {"group": "model", "backend": "claude-code"}
    focused = (await client.get(URL, params=params)).json()
    assert focused["overview"] == data["overview"]
    assert focused["buckets"][-1]["total_tokens"] == 20
    result, = focused["groups"]
    assert result["label"] == "Unknown model" and result["backend"] == "claude-code"

    async def unavailable(*args):
        raise TimeoutError()

    monkeypatch.setattr(database, "account_agent_names", unavailable)
    unknown = (await client.get(URL, params={"group": "agent"})).json()
    assert len(unknown["groups"]) == 4 and all(row["label"] == "Unknown Agent" for row in unknown["groups"])


async def test_reopening_includes_late_prices_and_reads_the_current_database(history, monkeypatch, tmp_path):
    client, store, owner = history
    store.record(sample(owner, "new", at=END - 60, total_tokens=3,
                        pricing_status="exact", cost_nanousd=9_000_000_000_000_000_000))
    await store.drain()
    first = (await client.get(URL)).json()
    assert first["overview"][0]["usd"] == "9000000000.000000000"
    store.record(sample(owner, "late", at=END - 6 * 3600, total_tokens=4,
                        pricing_status="exact", cost_nanousd=1))
    await store.drain()
    utc = (await client.get(URL)).json()
    local = (await client.get(URL, params={"tz": "Asia/Taipei"})).json()
    assert utc["overview"][0]["usd"] == local["overview"][0]["usd"] == "9000000000.000000001"
    assert utc["buckets"][-1]["total_tokens"] == 3
    assert local["buckets"][-1]["total_tokens"] == 7

    await store.stop()
    (tmp_path / "metrics.db").rename(tmp_path / "old.db")
    replacement = MetricsStore(settings.metrics_db_path)
    monkeypatch.setattr(monitor, "monitor", replacement)
    monkeypatch.setattr(storage.time, "time", lambda: END - 60)
    await replacement.initialize()
    try:
        monkeypatch.setattr(storage.time, "time", lambda: END)
        replacement.record(sample(owner, "new", total_tokens=0))
        await replacement.drain()
        current = (await client.get(URL)).json()["overview"][0]
        assert current["total_tokens"] == 0 and current["usd"] is None
    finally:
        await replacement.stop()


async def test_committed_snapshot_ignores_a_write_during_the_read(history, monkeypatch):
    import aiosqlite

    client, store, owner = history
    store.record(sample(owner, "first", total_tokens=1))
    await store.drain()
    read = aiosqlite.Connection.execute_fetchall
    wrote = False

    async def concurrent(connection, sql, *args, **kwargs):
        nonlocal wrote
        rows = await read(connection, sql, *args, **kwargs)
        if "FROM store_meta" in sql and not wrote:
            wrote = True
            store.record(sample(owner, "second", total_tokens=2))
            await store.drain()
        return rows

    monkeypatch.setattr(aiosqlite.Connection, "execute_fetchall", concurrent)
    for expected in (1, 3):
        data = (await client.get(URL)).json()
        assert wrote
        for row in (data["overview"][0], data["groups"][0], data["buckets"][-1]):
            assert row["total_tokens"] == expected


async def test_half_hour_shift_keeps_both_occurrences_of_0145(history):
    client, store, owner = history
    cutoff = instant("2026-04-04T16:00Z")
    storage.time.time = lambda: cutoff
    await store.conn.execute("UPDATE store_meta SET enabled_at=?, pruned_before=NULL", (cutoff - 86400,))
    await store.conn.commit()
    for i, t in enumerate(("2026-04-04T14:45Z", "2026-04-04T15:15Z"), 1):
        store.record(sample(owner, str(i), at=instant(t), total_tokens=i))
    await store.drain()
    data = (await client.get(URL, params={"tz": "Australia/Lord_Howe", "window": "today"})).json()
    assert [(b["total_tokens"], b["offset_seconds"]) for b in data["buckets"] if b["total_tokens"]] == [
        (1, 39600), (2, 37800),
    ]
    assert (await client.get(URL, params={"tz": "localtime"})).status_code == 422


async def test_usage_rejects_ambiguous_queries_and_never_caches_errors(history, monkeypatch):
    from server.users import token_digest

    client, store, owner = history
    manager = deps.get_user_manager()
    bearer = await manager.issue_token(owner)
    digest = token_digest(bearer)
    await manager.db.touch_token(digest, at="2026-01-01T00:00:00+00:00")
    for params in ({"window": ["bad", "7d"]}, {"tz": ["UTC", "UTC"]}, {"token": bearer},
                   {"window": bearer}, {"tz": "No/SuchZone"}, {"user_id": owner}):
        headers = {"Authorization": ""} if "token" in params else {}
        res = await client.get(URL, params=params, headers=headers)
        assert res.status_code == 422 and res.headers["cache-control"] == "no-store"
        assert isinstance(res.json()["detail"], str) and bearer not in res.text and owner not in res.text
    assert (await manager.db.get_token(digest))["last_seen_at"] == "2026-01-01T00:00:00+00:00"
    rejected = await client.get(URL, headers={"Authorization": "Bearer invalid", "Cookie": f"octopus_app_token={bearer}"})
    assert rejected.status_code == 401 and rejected.headers["cache-control"] == "no-store"
    with monkeypatch.context() as patch:
        patch.setattr(settings, "metrics_db_path", settings.db_path)
        unavailable = await client.get(URL)
        assert unavailable.status_code == 503 and unavailable.headers["cache-control"] == "no-store"
        assert settings.db_path not in unavailable.text
    assert (await client.get(URL)).status_code == 200


async def test_thirty_days_includes_first_local_midnight_unless_pruned(history, monkeypatch):
    client, store, owner = history
    first = instant("2026-10-03T04:00Z")
    store.record(sample(owner, "expired", at=first - 1, total_tokens=100))
    store.record(sample(owner, "first", at=first, total_tokens=20))
    await store.drain()
    params = {"window": "30d", "tz": "America/New_York"}
    clipped = (await client.get(URL, params=params)).json()
    assert clipped["start_utc"] == END - 30 * 86400 and clipped["buckets"][0]["partial"]
    assert clipped["truncated_by"] == "retention" and clipped["overview"][0]["total_tokens"] is None
    monkeypatch.setattr(settings, "metrics_retention_days", 31)
    data = (await client.get(URL, params=params)).json()
    assert len(data["buckets"]) == 30 and data["start_utc"] == first
    assert data["buckets"][0]["total_tokens"] == data["overview"][0]["total_tokens"] == 20


async def test_model_parts_are_not_results_and_subtotals_preserve_coverage(history):
    client, store, owner = history
    for model in ("alpha", "beta"):
        store.record(sample(owner, model, agent="a", backend="claude-code", model=model, unit="result",
                            scope="model_increment", input_tokens=10, output_tokens=2,
                            cache_read_tokens=0, cache_write_tokens=0, reasoning_tokens=1,
                            pricing_status="exact", cost_nanousd=490))
    store.record(sample(owner, "whole", agent="a", backend="claude-code", unit="result", scope="main_only",
                        total_tokens=6, turn_ms=2500))
    store.record(sample(owner, "prompt", agent="a", backend="antigravity-cli", unit="prompt", total_tokens=5))
    await store.drain()
    data = (await client.get(URL, params={"group": "agent"})).json()
    claude = data["overview"][1]
    mixed, = data["groups"]
    assert claude["total_tokens"] == 30 and mixed["total_tokens"] == 35
    for row in (claude, mixed, data["buckets"][-1]):
        coverage = {c["unit"]: c for c in row["coverage"]}
        assert coverage["model_item"]["observed"] == coverage["model_item"]["priced"] == 2
        assert coverage["result"]["observed"] == 1 and coverage["result"]["priced"] == 0
        assert row["usd"] == "0.000000980"
    assert mixed["turn_ms"] == 2500 and mixed["input_tokens"] == 20
    assert coverage["model_item"]["parts"] == {"input": 2, "output": 2, "read": 2, "write": 2, "reasoning": 2}
    assert coverage["result"]["parts"] == coverage["prompt"]["parts"] == {}
    assert coverage["prompt"]["observed"] == 1
    models = (await client.get(URL, params={"group": "model", "backend": "claude-code"})).json()["groups"]
    assert sorted((row["label"], row["coverage"][0]["unit"]) for row in models) == [
        ("Unknown model", "result"), ("alpha", "model_item"), ("beta", "model_item")]


async def test_real_agent_named_like_a_missing_label(history):
    client, store, owner = history
    await deps.get_user_manager().db.save_agent(
        agent_id="exists", name="Deleted Agent", user_id=owner, created_at="now", updated_at="now")
    for agent in ("exists", "removed"):
        store.record(sample(owner, agent, agent=agent, total_tokens=1))
    await store.drain()
    groups = (await client.get(URL, params={"group": "agent"})).json()["groups"]
    assert sorted((g["label"], g["label_status"]) for g in groups) == [
        ("Deleted Agent", "deleted"), ("Deleted Agent", "named")]


@pytest.mark.parametrize(("read", "write", "reason", "priced"), [
    (80, 40, None, False), (80, 40, "unknown_model", False),
    (101, 1, None, False), (1, 101, "unknown_model", False),
    (101, None, "invalid_writes", False), (80, 40, None, True),
])
async def test_historical_cache_conflict_preserves_price_and_totals(history, read, write, reason, priced):
    client, store, owner = history
    store.record(sample(owner, "old", input_tokens=100, output_tokens=10, cache_read_tokens=read,
                        cache_write_tokens=write, unpriced_reason=reason, pricing_status="exact" if priced else "unpriced",
                        cost_nanousd=123 if priced else None))
    await store.drain()
    data = (await client.get(URL)).json()
    for row in (data["overview"][0], data["groups"][0]):
        assert row["total_tokens"] == 110
        assert row["cache_read_tokens"] is row["cache_write_tokens"] is row["cache_pct"] is None
        assert row["coverage"][0]["cached"] == 0
        assert "Conflicting token counts" in row["unpriced_reasons"]
        assert row["usd"] == ("0.000000123" if priced else None)


@pytest.mark.parametrize("priced", [False, True])
async def test_legacy_invalid_writes_cannot_prove_a_conflict(history, priced):
    client, store, owner = history
    # Both a negative write count and a count larger than the input lost their original value.
    store.record(sample(owner, "legacy", input_tokens=100, output_tokens=10, cache_read_tokens=20,
                        cache_write_tokens=None, unpriced_reason="invalid_writes",
                        pricing_status="exact" if priced else "unpriced", cost_nanousd=123 if priced else None))
    store.record(sample(owner, "valid", input_tokens=50, output_tokens=5, cache_read_tokens=25,
                        cache_write_tokens=0, pricing_status="exact", cost_nanousd=100))
    await store.drain()
    data = (await client.get(URL)).json()
    for row in (data["overview"][0], data["groups"][0]):
        assert row["unpriced_reasons"] == ["Invalid cache write count. Cannot determine whether counts conflict."]
        assert row["cache_read_tokens"] == 25 and row["cache_write_tokens"] == 0
        assert row["cache_pct"] == 50 and row["coverage"][0]["cached"] == 1
        assert row["total_tokens"] == 165 and row["coverage"][0]["priced"] == (2 if priced else 1)
        assert row["usd"] == ("0.000000223" if priced else "0.000000100")


@pytest.mark.parametrize(("reads", "writes"), [(101, None), (101, 0), (None, 101), (4, 101), (80, 40)])
def test_new_conflict_drops_the_entire_cache_breakdown(reads, writes):
    from server.usage.measurement import Measurement, UsageBinding, observation

    measured = observation(
        UsageBinding("user", "agent", "codex", "session", "request", "attempt"),
        Measurement(unit="response", source_identity="bad", input_tokens=100, output_tokens=10,
                    cache_read_tokens=reads, cache_write_tokens=writes,
                    cache_write_5m_tokens=1, cache_write_1h_tokens=2, unpriced_reason="unknown_model"),
        END - 1,
    )
    assert measured is not None and measured.total_tokens == 110
    assert measured.unpriced_reason == "conflicting_counts"
    assert measured.cache_read_tokens is measured.cache_write_tokens is None
    assert measured.cache_write_5m_tokens is measured.cache_write_1h_tokens is None


async def test_malformed_write_without_a_known_count_keeps_independent_reads(history):
    client, store, owner = history
    store.record(sample(owner, "invalid", input_tokens=40, output_tokens=6,
                        cache_read_tokens=2, unpriced_reason="invalid_counts"))
    await store.drain()
    row = (await client.get(URL)).json()["overview"][0]
    assert row["cache_read_tokens"] == 2 and row["cache_pct"] == 5
    assert row["unpriced_reasons"] == ["Invalid token counts"]


async def test_conflicting_cache_counts_are_excluded_from_summary_and_cache_pct(history):
    from server.usage.measurement import Measurement, UsageBinding, observation

    client, store, owner = history
    measured = observation(
        UsageBinding(owner, "agent-a", "codex", "session-a", "request-a", "attempt-a"),
        Measurement(
            unit="response", source_identity="obs-conflicting", scope="root",
            model="gpt-5.4-2026-03-05", input_tokens=100, output_tokens=10,
            cache_read_tokens=80, cache_write_tokens=40,
        ),
        END - 5,
    )
    assert measured is not None
    assert measured.cache_read_tokens is None and measured.cache_write_tokens is None
    assert measured.unpriced_reason == "conflicting_counts"
    store.record(measured)
    # Also verify pre-existing historical rows stored before the measurement fix.
    store.record(sample(owner, "hist-conflict", agent="agent-a", input_tokens=100, output_tokens=10,
                        cache_read_tokens=80, cache_write_tokens=40))
    store.record(sample(owner, "valid-cache", agent="agent-b", input_tokens=100, output_tokens=10,
                        cache_read_tokens=50, cache_write_tokens=50))
    for key, reads, writes in (("less", 10, 5), ("zero", 0, None), ("missing", None, 0), ("over", 9, 101)):
        store.record(sample(owner, key, input_tokens=100, output_tokens=10,
                            cache_read_tokens=reads, cache_write_tokens=writes))
    await store.drain()
    data = (await client.get(URL, params={"group": "agent"})).json()
    codex = data["overview"][0]
    assert codex["input_tokens"] == 700 and codex["output_tokens"] == 70 and codex["total_tokens"] == 770
    assert codex["cache_read_tokens"] == 60
    assert codex["cache_write_tokens"] == 55
    assert codex["cache_pct"] == 20.0
    assert codex["coverage"][0]["cached"] == 3
    assert codex["coverage"][0]["parts"]["write"] == 3
    assert "Conflicting token counts" in codex["unpriced_reasons"]
