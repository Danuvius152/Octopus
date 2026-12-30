"""A single pass over the account's observations in a committed metrics snapshot."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal, NamedTuple
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from ..models import BackendKind, MeasurementStatus
from ..monitor.store import MetricsSnapshot
from . import COLLECTION_ISSUES, ObservationUnit, cache_conflict, count

type Window = Literal["today", "24h", "7d", "30d"]
type Group = Literal["backend", "model", "agent"]
type Unit = Literal["response", "result", "model_item", "prompt"]
type LabelStatus = Literal["named", "unknown", "deleted"]
type UsagePart = Literal["input", "output", "read", "write", "reasoning"]
BACKENDS = (BackendKind.codex, BackendKind.claude_code, BackendKind.antigravity_cli)


class _SummaryInput(NamedTuple):
    agent_id: str | None
    backend: str
    completed_at: float
    unit: ObservationUnit
    scope: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    reasoning_tokens: int | None
    response_ms: float | None
    first_output_ms: float | None
    turn_ms: float | None
    service_tier: str | None
    pricing_status: str
    cost_nanousd: int | None
    unpriced_reason: str | None


_COLUMNS = ", ".join(_SummaryInput._fields)
_PRICING_REASONS = {
    "missing_model": "Model not recorded",
    "unknown_model": "Model absent from the local price catalog at collection time",
    "unsupported_tier": "Service tier absent from the local price catalog at collection time",
    "missing_counts": "Missing token breakdown",
    "invalid_counts": "Invalid token counts",
    "invalid_writes": "Invalid cache write count. Cannot determine whether counts conflict.",
    "conflicting_counts": "Conflicting token counts",
    "missing_write_split": "Cache write durations not recorded",
    "unsupported_writes": "No applicable cache write price",
    "unknown_context_band": "Per-request input size unknown",
    "unsupported_context_band": "No price for this input size",
}


class Coverage(BaseModel):
    unit: Unit
    parts: dict[UsagePart, int]
    observed: int = 0
    totals: int = 0
    cached: int = 0
    timed: int | None = None
    priced: int = 0


class Speed(BaseModel):
    backend: BackendKind
    weighted: float | None
    latest: float | None
    latest_at: float | None
    latest_ambiguous: bool


class UsageRow(BaseModel):
    backend: BackendKind | None
    label: str | None
    label_status: LabelStatus | None
    status: MeasurementStatus
    total_tokens: int | None
    input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    cache_pct: float | None
    usd: str | None
    standard_usd: str | None
    coverage: list[Coverage]
    speeds: list[Speed]
    scopes: list[str]
    collection_issues: list[str]
    unpriced_reasons: list[str]
    turn_ms: float | None
    first_output_ms: float | None


class UsageBucket(BaseModel):
    start_utc: float
    end_utc: float
    offset_seconds: int
    partial: bool
    total_tokens: int | None
    usd: str | None
    standard_usd: str | None
    coverage: list[Coverage]


class UsageSummary(BaseModel):
    window: Window
    group: Group
    collection_limited: bool
    tz: str
    start_utc: float
    end_utc: float
    truncated_by: Literal["enabled", "retention"] | None
    overview: list[UsageRow]
    groups: list[UsageRow]
    buckets: list[UsageBucket]


def _next_hour(left: int, zone: ZoneInfo) -> int:
    # Walk in UTC to the next local hour or offset change, whichever comes
    # first. Some zones repeat only part of an hour (e.g. Lord Howe).
    local = datetime.fromtimestamp(left, zone)
    right = left + 3600 - local.minute * 60 - local.second
    if datetime.fromtimestamp(right - 1, zone).utcoffset() != local.utcoffset():
        while right - left > 1:
            mid = (left + right) // 2
            if datetime.fromtimestamp(mid, zone).utcoffset() == local.utcoffset():
                left = mid
            else:
                right = mid
    return right


def _buckets(start: float, end: float, zone: ZoneInfo, hourly: bool) -> list[UsageBucket]:
    day = datetime.fromtimestamp(start, zone).date()
    left = int(datetime.combine(day, time.min, zone).timestamp())
    result = []
    while left < end:
        if hourly:
            right = _next_hour(left, zone)
        else:
            day += timedelta(days=1)
            right = int(datetime.combine(day, time.min, zone).timestamp())
        lo, hi = max(start, left), min(end, right)
        if lo < hi:
            offset = datetime.fromtimestamp(lo, zone).utcoffset()
            assert offset is not None
            result.append(UsageBucket(start_utc=lo, end_utc=hi, offset_seconds=int(offset.total_seconds()),
                                      partial=lo != left or hi != right, total_tokens=None, usd=None,
                                      standard_usd=None, coverage=[]))
        left = right
    return result


@dataclass
class _Responses:
    output: int = 0
    elapsed: float = 0
    latest: float | None = None
    latest_at: float | None = None

    def add(self, tokens: int, ms: float, at: float) -> None:
        self.output += tokens
        self.elapsed += ms
        self.latest = tokens * 1000 / ms
        self.latest_at = at

    def speed(self, backend: BackendKind, zone: ZoneInfo) -> Speed:
        local = datetime.fromtimestamp(self.latest_at, zone) if self.latest_at is not None else None
        ambiguous = local is not None and local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()
        return Speed(backend=backend, weighted=self.output * 1000 / self.elapsed if self.elapsed else None,
                     latest=self.latest, latest_at=self.latest_at, latest_ambiguous=ambiguous)


def _usd(nanos: int | None) -> str | None:
    # Decimal text keeps even large sums exact across JSON and JavaScript.
    return None if nanos is None else f"{nanos // 10**9}.{nanos % 10**9:09d}"


class _Aggregate:
    def __init__(self) -> None:
        self.sums: Counter[str] = Counter()
        self.units: dict[Unit, Coverage] = {}
        self.responses: defaultdict[BackendKind, _Responses] = defaultdict(_Responses)
        self.scopes: set[str] = set()
        self.issues: set[str] = set()
        self.unpriced: set[str] = set()
        self.turn_ms: float | None = None
        self.first_output_ms: float | None = None

    def add(self, row: _SummaryInput, backend: BackendKind) -> None:
        if row.unit == "gap":
            if row.scope is not None and row.scope in COLLECTION_ISSUES:
                self.issues.add(row.scope)
            return
        if row.scope in ("root", "child", "main_only", "model_increment"):
            self.scopes.add(row.scope)
        if row.turn_ms is not None and row.turn_ms >= 0:
            self.turn_ms = row.turn_ms
        if row.first_output_ms is not None and row.first_output_ms >= 0:
            self.first_output_ms = row.first_output_ms
        if row.unit == "turn":
            return
        responses = self.responses[backend]
        # A single native result can carry multiple per-model increments.
        unit: Unit = "model_item" if row.unit == "result" and row.scope == "model_increment" else row.unit
        if unit not in self.units:
            self.units[unit] = Coverage(unit=unit, parts={}, timed=0 if unit == "response" else None)
        coverage = self.units[unit]
        coverage.observed += 1
        inputs, output = count(row.input_tokens), count(row.output_tokens)
        total = inputs + output if inputs is not None and output is not None else count(row.total_tokens)
        read = count(row.cache_read_tokens)
        write = count(row.cache_write_tokens)
        cache_issue = None
        if cache_conflict(inputs, read, write):
            cache_issue = "conflicting_counts"
        elif row.unpriced_reason == "invalid_writes":
            # Older collectors discarded both malformed and excessive write counts.
            cache_issue = "invalid_writes"
        if cache_issue:
            read = write = None
        if read is not None and inputs is not None:
            self.sums["cache_inputs"] += inputs
            self.sums["hits"] += read
            coverage.cached += 1
        if total is not None:
            coverage.totals += 1
            self.sums["total"] += total
        parts: dict[UsagePart, int | None] = {
            "input": inputs, "output": output, "read": read,
            "write": write, "reasoning": count(row.reasoning_tokens),
        }
        for key, value in parts.items():
            if value is not None:
                self.sums[key] += value
                coverage.parts[key] = coverage.parts.get(key, 0) + 1
        if coverage.timed is not None and output is not None and row.response_ms is not None and 0 < row.response_ms < 1e12:
            responses.add(output, row.response_ms, row.completed_at)
            coverage.timed += 1
        cost = count(row.cost_nanousd)
        if cost is not None and row.pricing_status in ("exact", "standard_estimate"):
            self.sums["cost"] += cost
            coverage.priced += 1
            if row.pricing_status == "standard_estimate":
                self.sums["standard"] += cost
            if not cache_issue:
                return
        if cache_issue:
            self.unpriced.add(_PRICING_REASONS[cache_issue])
        elif row.unpriced_reason == "unsupported_tier" and unit == "model_item" and row.service_tier is None:
            # Claude also records this reason before pricing when the main loop cannot be matched to a model.
            self.unpriced.add("Could not determine which model used the service tier")
        else:
            self.unpriced.add(_PRICING_REASONS.get(row.unpriced_reason or "", "No applicable price or breakdown"))

    def result(self, backend: BackendKind | None, zone: ZoneInfo, label: str | None = None,
               label_status: LabelStatus | None = None) -> UsageRow:
        sums = self.sums
        reported = {part for c in self.units.values() for part in c.parts}
        partial = any(c.parts.get(part, 0) < c.observed for c in self.units.values() for part in reported)
        status = MeasurementStatus.measured if self.units else MeasurementStatus.missing
        if not self.units and (self.turn_ms is not None or self.first_output_ms is not None):
            status = MeasurementStatus.partial
        if partial or any(c.observed != n for c in self.units.values()
                          for n in (c.totals, c.cached, c.timed, c.priced) if n is not None):
            status = MeasurementStatus.partial
        if self.issues:
            if status != MeasurementStatus.missing:
                status = MeasurementStatus.partial
            elif self.issues == {"unverified_version"}:
                status = MeasurementStatus.unsupported
            else:
                status = MeasurementStatus.unavailable
        return UsageRow(
            collection_issues=[COLLECTION_ISSUES[key] for key in sorted(self.issues)],
            label_status=label_status,
            label=label, scopes=sorted(self.scopes), unpriced_reasons=sorted(self.unpriced),
            turn_ms=self.turn_ms, first_output_ms=self.first_output_ms,
            backend=backend, status=status, total_tokens=sums.get("total"), input_tokens=sums.get("input"),
            output_tokens=sums.get("output"), reasoning_tokens=sums.get("reasoning"),
            cache_read_tokens=sums.get("read"), cache_write_tokens=sums.get("write"),
            cache_pct=100 * sums["hits"] / sums["cache_inputs"] if sums["cache_inputs"] else None,
            usd=_usd(sums.get("cost")), standard_usd=_usd(sums.get("standard")),
            coverage=list(self.units.values()), speeds=[r.speed(b, zone) for b, r in self.responses.items()],
        )


async def summarize(
    snapshot: MetricsSnapshot, user_id: str, window: Window, zone: ZoneInfo, group: Group,
    focus: BackendKind | None, agents: dict[str, str] | None, collection_limited: bool,
) -> UsageSummary:
    end = snapshot.as_of
    midnight = datetime.fromtimestamp(end, zone).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    days = {"today": 1, "7d": 7, "30d": 30}
    requested = end - 86400 if window == "24h" else (midnight - timedelta(days=days[window] - 1)).timestamp()
    start = min(end, max(requested, snapshot.available_from))
    truncated: Literal["enabled", "retention"] | None = None
    if snapshot.available_from > requested:
        truncated = "enabled" if snapshot.available_from == snapshot.enabled_at else "retention"
    buckets = _buckets(start, end, zone, window in ("today", "24h"))
    keys = [b.start_utc for b in buckets]
    trend = [_Aggregate() for _ in buckets]
    overview = {b: _Aggregate() for b in BACKENDS}
    grouped: defaultdict[tuple[BackendKind | None, str | None], _Aggregate] = defaultdict(_Aggregate)
    # Stable tie order makes the last timed response deterministic for every grouping.
    async with snapshot.conn.execute(
        f"SELECT {_COLUMNS} FROM usage_observations WHERE user_id=? AND completed_at>=? AND completed_at<? "
        "ORDER BY completed_at, source_identity", (user_id, start, end),
    ) as cursor:
        async for record in cursor:
            row = _SummaryInput(*record)
            backend = BackendKind(row.backend)
            overview[backend].add(row, backend)
            if focus and backend != focus:
                continue
            if group == "agent":
                grouped[None, row.agent_id].add(row, backend)
            if row.unit in ("turn", "gap"):
                continue  # Neither carries a response model or trend value.
            trend[bisect_right(keys, row.completed_at) - 1].add(row, backend)
            if group == "model":
                grouped[backend, row.model].add(row, backend)
    for bucket, aggregate in zip(buckets, trend, strict=True):
        bucket.total_tokens = aggregate.sums.get("total")
        bucket.usd = _usd(aggregate.sums.get("cost"))
        bucket.standard_usd = _usd(aggregate.sums.get("standard"))
        bucket.coverage = list(aggregate.units.values())
    rows = [a.result(b, zone) for b, a in overview.items()]
    groups = []
    if group == "backend":
        groups = [r for r in rows if r.status != MeasurementStatus.missing and (not focus or r.backend == focus)]
    for (kind, identity), aggregate in grouped.items():
        label_status: LabelStatus
        if group == "model":
            label = identity or "Unknown model"
            label_status = "named" if identity else "unknown"
        elif not identity or agents is None:
            label, label_status = "Unknown Agent", "unknown"
        elif identity not in agents:
            label, label_status = "Deleted Agent", "deleted"
        else:
            label, label_status = agents[identity], "named"
        groups.append(aggregate.result(kind, zone, label, label_status))
    groups.sort(key=lambda item: item.total_tokens if item.total_tokens is not None else -1, reverse=True)
    return UsageSummary(window=window, tz=zone.key, start_utc=start, end_utc=end, truncated_by=truncated,
                        group=group, groups=groups, collection_limited=collection_limited, buckets=buckets, overview=rows)
