"""Join provider evidence to the Owner's original execution before queueing."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..monitor import UsageObservation
from . import COLLECTION_ISSUES, ObservationUnit, count
from .pricing import price


@dataclass(frozen=True)
class UsageOwner:
    user_id: str
    agent_id: str | None
    backend: str
    session_id: str
    request_id: str


@dataclass(frozen=True)
class UsageBinding(UsageOwner):
    attempt_id: str


@dataclass(frozen=True, kw_only=True)
class Measurement:
    """One increment. Input includes reads and writes, output includes reasoning."""
    source_identity: str
    unit: ObservationUnit
    scope: str | None = None
    model: str | None = None
    service_tier: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    cache_write_5m_tokens: int | None = None
    cache_write_1h_tokens: int | None = None
    reasoning_tokens: int | None = None
    response_ms: float | None = None
    first_output_ms: float | None = None
    turn_ms: float | None = None
    unpriced_reason: str | None = None

    def has_counts(self) -> bool:
        """A standalone cache or reasoning count is evidence, including an explicit zero."""
        return any(count(value) is not None for value in (
            self.input_tokens, self.output_tokens, self.total_tokens, self.reasoning_tokens,
            self.cache_read_tokens, self.cache_write_tokens, self.cache_write_5m_tokens, self.cache_write_1h_tokens,
        ))


def observation(binding: UsageBinding, measurement: Measurement, completed_at: float) -> UsageObservation | None:
    """Reject contradictory totals. Preserve independent counts and timing on subset conflicts."""
    if (not binding.user_id or not measurement.source_identity
            or not isinstance(completed_at, (int, float))
            or isinstance(completed_at, bool) or not math.isfinite(completed_at) or completed_at <= 0):
        return None
    if measurement.unit == "gap":
        if measurement.scope not in COLLECTION_ISSUES:
            return None
        return UsageObservation(**vars(binding), completed_at=completed_at, source_identity=measurement.source_identity,
                                unit="gap", scope=measurement.scope)
    if measurement.unit == "turn":
        # A native completion may arrive after every response has been written.
        # It has its own completion time and never contributes tokens or price.
        if measurement.first_output_ms is None and measurement.turn_ms is None:
            return None
        return UsageObservation(**vars(binding), completed_at=completed_at, source_identity=measurement.source_identity,
                                unit="turn", scope=measurement.scope, first_output_ms=measurement.first_output_ms,
                                turn_ms=measurement.turn_ms)
    if not measurement.has_counts():
        return None
    inputs, output = count(measurement.input_tokens), count(measurement.output_tokens)
    total = count(measurement.total_tokens)
    if inputs is not None and output is not None:
        if total is not None and inputs + output != total:
            return None
        total = count(inputs + output)
    reads, writes = count(measurement.cache_read_tokens), count(measurement.cache_write_tokens)
    if inputs is not None:
        if reads is not None and reads > inputs:
            reads = None
        if writes is not None and writes > inputs:
            writes = None
    reason = measurement.unpriced_reason
    reasoning = count(measurement.reasoning_tokens)
    if reasoning is not None and output is not None and reasoning > output:
        reason = reason or "conflicting_counts"
        reasoning = None
    elapsed = measurement.response_ms
    if output is None or elapsed is None or not 0 < elapsed < 1e12:
        elapsed = None
    invalid_writes = measurement.cache_write_tokens is not None and writes is None
    sample = UsageObservation(
        **vars(binding), completed_at=completed_at, source_identity=measurement.source_identity,
        unit=measurement.unit, scope=measurement.scope, model=measurement.model, service_tier=measurement.service_tier,
        input_tokens=inputs, output_tokens=output, total_tokens=total, reasoning_tokens=reasoning, response_ms=elapsed,
        cache_read_tokens=reads, cache_write_tokens=writes,
        first_output_ms=measurement.first_output_ms, turn_ms=measurement.turn_ms,
        cache_write_5m_tokens=count(measurement.cache_write_5m_tokens),
        cache_write_1h_tokens=count(measurement.cache_write_1h_tokens),
        unpriced_reason="invalid_writes" if invalid_writes else reason,
    )
    return price(sample)
