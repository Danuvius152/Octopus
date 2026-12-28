"""API list prices are frozen when the original measurement is queued."""
from dataclasses import replace
from time import time

from server.monitor import MetricsStore, UsageObservation, read_snapshot
from server.usage.pricing import Catalog, Rates, Tariff, price


def observation(**changes):
    return replace(UsageObservation(
        source_identity="response", user_id="alice", agent_id="alpha", backend="codex",
        session_id="session", request_id="request", attempt_id="attempt", unit="response",
        completed_at=time(), model="test", input_tokens=100_000, output_tokens=0,
        cache_read_tokens=0, cache_write_tokens=0,
    ), **changes)


async def test_response_tier_and_prices_are_frozen_even_after_catalog_change(tmp_path):
    standard = Tariff(Rates(1000, 100, 4000))
    fast = Tariff(Rates(2000, 200, 8000))
    catalog = Catalog("v1", {"codex": "https://example.org"}, {
        ("codex", "test", "standard"): standard, ("codex", "test", "fast"): fast,
        ("codex", "other", "standard"): standard,
    })
    path = tmp_path / "metrics.db"
    store = MetricsStore(str(path))
    await store.initialize()
    try:
        samples = [observation(source_identity=str(i), service_tier=tier, model=model)
                   for i, (tier, model) in enumerate([
                       ("priority", "test"), ("default", "test"), (None, "test"), ("fast", "other"),
                   ])]
        for sample in samples:
            store.record(price(sample, catalog))
        await store.drain()
        new = replace(catalog, version="v2", tariffs={("codex", "test", "standard"): fast})
        for sample in samples:
            store.record(price(replace(sample, user_id="bob", agent_id=None, completed_at=time()), new))
        await store.drain()
        async with read_snapshot(path, 30) as view:
            assert list(await view.conn.execute_fetchall(
                "SELECT pricing_status, cost_nanousd, unpriced_reason FROM usage_observations ORDER BY source_identity"
            )) == [
                ("exact", 200_000_000, None), ("exact", 100_000_000, None),
                ("standard_estimate", 100_000_000, None), ("unpriced", None, "unsupported_tier"),
            ]
            assert list(await view.conn.execute_fetchall(
                "SELECT user_id, catalog_version, price_source, COUNT(cost_nanousd), SUM(cost_nanousd) "
                "FROM usage_observations GROUP BY user_id, catalog_version, price_source"
            )) == [("alice", "v1", "https://example.org", 3, 400_000_000)]
    finally:
        await store.stop()


def test_per_request_context_threshold_cannot_be_applied_to_a_model_aggregate():
    catalog = Catalog("v1", {"codex": "https://example.org"}, {
        ("codex", "test", "standard"): Tariff(Rates(1000, 100, 4000), 100_000, Rates(2000, 200, 6000)),
        ("codex", "test", "fast"): Tariff(Rates(2000, 200, 8000), 100_000),
    })
    first, second = [observation(input_tokens=60_000, source_identity=str(i)) for i in range(2)]
    assert [price(row, catalog).cost_nanousd for row in (first, second)] == [60_000_000, 60_000_000]
    assert price(observation(), catalog).cost_nanousd == 100_000_000
    long = observation(input_tokens=120_000, output_tokens=1)
    assert price(long, catalog).cost_nanousd == 240_006_000
    assert price(replace(long, service_tier="fast"), catalog).cost_nanousd is None
    merged = price(replace(long, unit="result"), catalog, aggregate=True)
    assert merged.input_tokens == 120_000 and merged.unpriced_reason == "unknown_context_band"
    assert merged.cost_nanousd is None


def test_disjoint_writes_are_priced_once_only_when_ttl_evidence_suffices():
    row = observation(backend="claude-code", unit="result", model="claude-opus-4-6",
                      input_tokens=1332, output_tokens=54, reasoning_tokens=20, cache_read_tokens=666,
                      cache_write_tokens=444, cache_write_5m_tokens=400, cache_write_1h_tokens=44)
    assert price(row).cost_nanousd == 5_733_000
    flat = replace(row, cache_write_5m_tokens=None, cache_write_1h_tokens=None)
    assert price(flat).unpriced_reason == "missing_write_split"
    assert price(replace(row, cache_write_1h_tokens=43)).cost_nanousd is None
    assert price(replace(row, cache_write_tokens=None)).cost_nanousd == 5_733_000
    assert price(replace(flat, cache_write_tokens=None)).cost_nanousd is None
    assert price(replace(flat, cache_write_tokens=0)).cost_nanousd == 5_013_000


def test_haiku_model_item_needs_a_provable_input_band():
    row = observation(backend="claude-code", unit="result", model="claude-haiku-5-5",
                      input_tokens=23, cache_read_tokens=10, cache_write_tokens=0, output_tokens=2)
    assert price(row).cost_nanousd == 2400
    assert price(replace(row, input_tokens=100_001)).unpriced_reason == "unknown_context_band"
    assert price(replace(row, model="haiku")).cost_nanousd is None


def test_astra_63_prices_the_entire_response_by_input_including_cache_reads():
    # At the short limit: 270k uncached, 2k cached, 100 output including reasoning.
    # One more uncached token switches all three prices to the long band.
    row = observation(model="gpt-6.3-astra", input_tokens=272_000, cache_read_tokens=2_000,
                      output_tokens=100, reasoning_tokens=40, cache_write_tokens=0)
    for tier, status, short, long in (
        (None, "standard_estimate", 2_164_800_000, 4_327_616_000),
        ("default", "exact", 2_164_800_000, 4_327_616_000),
        ("priority", "exact", 4_329_600_000, 8_655_232_000),
        ("fast", "exact", 4_329_600_000, 8_655_232_000),
    ):
        for inputs, expected in ((272_000, short), (272_001, long)):
            result = price(replace(row, input_tokens=inputs, service_tier=tier))
            assert (result.pricing_status, result.cost_nanousd) == (status, expected)


def test_astra_63_needs_consistent_counts_and_write_lifetime_evidence():
    row = observation(model="gpt-6.3-astra", input_tokens=100, cache_read_tokens=25)
    for changes, reason in (
        ({"cache_write_tokens": None}, "missing_counts"),
        ({"cache_write_tokens": None, "cache_write_5m_tokens": 0, "cache_write_1h_tokens": 0}, "missing_counts"),
        ({"cache_write_tokens": 1}, "missing_write_split"),
        ({"cache_write_tokens": 76}, "conflicting_counts"),
        ({"total_tokens": 99}, "conflicting_counts"),
        ({"output_tokens": 10, "reasoning_tokens": 11}, "conflicting_counts"),
        ({"service_tier": "ultrafast"}, "unsupported_tier"),
    ):
        result = price(replace(row, **changes))
        assert (result.pricing_status, result.cost_nanousd, result.unpriced_reason) == ("unpriced", None, reason)


def test_catalog_selects_explicit_models_tiers_and_integer_rates_only():
    row = observation(model="gpt-5.4-2026-03-05", input_tokens=100, cache_read_tokens=25, output_tokens=10)
    assert price(row).cost_nanousd == 343_750
    assert price(replace(row, service_tier="fast")).cost_nanousd == 687_500
    assert price(replace(row, model="gpt-5.5", service_tier="priority")).cost_nanousd == 1_718_750
    assert price(replace(row, cache_write_tokens=1)).cost_nanousd is None
    for invalid in (-1, 3.5, True, 2**63):
        assert price(replace(row, output_tokens=invalid)).cost_nanousd is None
        assert price(replace(row, cache_read_tokens=invalid)).cost_nanousd is None
    assert price(replace(row, total_tokens=333)).cost_nanousd is None
    for model in ("gpt-5.4-preview", "gpt-6.3-astra-fictional", "gemini-4-hydrogen", None):
        assert price(replace(row, model=model)).pricing_status == "unpriced"
