"""Local API list prices. One USD per million tokens is 1,000 nanodollars per token."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from ..monitor import UsageObservation
from . import count


@dataclass(frozen=True)
class Rates:
    """Integer nanodollars per token."""
    input: int
    read: int
    output: int
    write_5m: int | None = None
    write_1h: int | None = None


@dataclass(frozen=True)
class Tariff:
    rates: Rates
    max_input: int | None = None
    long: Rates | None = None
    requires_30m_12h_split: bool = False


@dataclass(frozen=True)
class Catalog:
    version: str
    sources: Mapping[str, str]
    tariffs: Mapping[tuple[str, str, str], Tariff]


def _catalog() -> Catalog:
    # Exact API IDs only. No requested CLI defaults, prefixes or inferred speed multipliers.
    tariffs: dict[tuple[str, str, str], Tariff] = {}

    def codex(models: tuple[str, ...], standard: Tariff, fast: Tariff | None = None) -> None:
        for model in models:
            tariffs["codex", model, "standard"] = standard
            if fast is not None:
                tariffs["codex", model, "fast"] = fast

    codex(("gpt-5.4", "gpt-5.4-2026-03-05"),
          Tariff(Rates(2500, 250, 15000), 272_000, Rates(5000, 500, 22500)),
          Tariff(Rates(5000, 500, 30000), 272_000))
    codex(("gpt-5.5",), Tariff(Rates(5000, 500, 30000), 272_000, Rates(10000, 1000, 45000)),
          Tariff(Rates(12500, 1250, 75000), 272_000))
    codex(("gpt-5.4-mini",), Tariff(Rates(750, 75, 4500)), Tariff(Rates(1500, 150, 9000)))
    codex(("gpt-5.4-nano",), Tariff(Rates(200, 20, 1250)))
    codex(("gpt-5.2",), Tariff(Rates(1750, 175, 14000)), Tariff(Rates(3500, 350, 28000)))
    codex(("gpt-5.1",), Tariff(Rates(1250, 125, 10000)), Tariff(Rates(2500, 250, 20000)))
    # These models price 30m and 12h writes separately. A flat positive write
    # count cannot establish their split, even for a known context band.
    codex(("gpt-6.2-astra", "gpt-6.3-astra"),
          Tariff(Rates(8000, 400, 40000), 272_000, Rates(16000, 800, 60000), True),
          Tariff(Rates(16000, 800, 80000), 272_000, Rates(32000, 1600, 120000), True))
    codex(("gpt-6.1-sol", "gpt-6.2-sol"),
          Tariff(Rates(2000, 100, 10000), 272_000, Rates(4000, 200, 15000), True),
          Tariff(Rates(4000, 200, 20000), 272_000, Rates(8000, 400, 30000), True))
    codex(("gpt-6.1-terra",),
          Tariff(Rates(1000, 50, 5000), 272_000, Rates(2000, 100, 7500), True),
          Tariff(Rates(2000, 100, 10000), 272_000, Rates(4000, 200, 15000), True))
    for model in ("claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-opus-5"):
        tariffs["claude-code", model, "standard"] = Tariff(Rates(5000, 500, 25000, 6250, 10000))
    for model in ("claude-haiku-4-5", "claude-haiku-4-5-20251001"):
        tariffs["claude-code", model, "standard"] = Tariff(Rates(1000, 100, 5000, 1250, 2000))
    tariffs["claude-code", "claude-haiku-5-5", "standard"] = Tariff(
        Rates(100, 10, 500, 125, 200), 100_000, Rates(500, 50, 2500, 625, 1000))
    return Catalog("2026-12-28.1", {
        "codex": "https://developers.openai.com/api/docs/pricing",
        "claude-code": "https://platform.claude.com/docs/en/about-claude/pricing",
        "antigravity-cli": "https://ai.google.dev/gemini-api/docs/pricing",
    }, tariffs)


CATALOG = _catalog()
_CODEX_TIERS = {"default": "standard", "priority": "fast", "fast": "fast"}


def price(sample: UsageObservation, catalog: Catalog = CATALOG, *, aggregate: bool = False) -> UsageObservation:
    if sample.catalog_version is not None:
        return sample
    sample = replace(sample, catalog_version=catalog.version, price_source=catalog.sources.get(sample.backend))

    def unavailable(reason: str) -> UsageObservation:
        return replace(sample, pricing_status="unpriced", unpriced_reason=reason, cost_nanousd=None)

    if sample.unpriced_reason:
        return unavailable(sample.unpriced_reason)
    if not sample.model:
        return unavailable("missing_model")
    key = sample.backend, sample.model
    tier = sample.service_tier
    if tier is None:
        actual: str | None = "standard"
    elif sample.backend == "codex":
        actual = _CODEX_TIERS.get(tier)
    else:
        actual = tier
    tariff = catalog.tariffs.get((*key, actual)) if actual else None
    if tariff is None:
        return unavailable("unsupported_tier" if (*key, "standard") in catalog.tariffs else "unknown_model")
    inputs, reads, output = sample.input_tokens, sample.cache_read_tokens, sample.output_tokens
    if inputs is None or reads is None or output is None:
        return unavailable("missing_counts")
    if any(value is not None and count(value) is None for value in (
        inputs, reads, output, sample.reasoning_tokens,
        sample.cache_write_tokens, sample.cache_write_5m_tokens, sample.cache_write_1h_tokens,
    )):
        return unavailable("invalid_counts")
    if sample.total_tokens is not None and sample.total_tokens != inputs + output:
        return unavailable("conflicting_counts")
    if sample.reasoning_tokens is not None and sample.reasoning_tokens > output:
        return unavailable("conflicting_counts")
    rates = tariff.rates
    # A sum within the lower band proves every request is within it.
    if tariff.max_input is not None and inputs > tariff.max_input:
        if aggregate or sample.unit == "result":
            return unavailable("unknown_context_band")
        if tariff.long is None:
            return unavailable("unsupported_context_band")
        rates = tariff.long
    writes = sample.cache_write_tokens
    short, hourly = sample.cache_write_5m_tokens, sample.cache_write_1h_tokens
    if tariff.requires_30m_12h_split and writes is None:
        return unavailable("missing_counts")
    if short is not None and hourly is not None:
        if writes is not None and writes != short + hourly:
            return unavailable("conflicting_writes")
        writes = short + hourly
    if writes is None:
        if rates.write_5m is not None or short is not None or hourly is not None:
            return unavailable("missing_counts")
        # No separate cache creation category for this tariff.
        writes = 0
    if reads + writes > inputs or (short or 0) + (hourly or 0) > writes:
        return unavailable("conflicting_counts")
    cost = (inputs - reads - writes) * rates.input + reads * rates.read + output * rates.output
    if writes:
        if tariff.requires_30m_12h_split:
            return unavailable("missing_write_split")
        if rates.write_5m is None or rates.write_1h is None:
            return unavailable("unsupported_writes")
        if rates.write_5m == rates.write_1h:
            cost += writes * rates.write_5m
        elif short is None or hourly is None:
            return unavailable("missing_write_split")
        else:
            cost += short * rates.write_5m + hourly * rates.write_1h
    if not 0 <= cost < 2**63:
        return unavailable("cost_out_of_range")
    return replace(sample, cost_nanousd=cost, unpriced_reason=None,
                   pricing_status="standard_estimate" if tier is None else "exact")
