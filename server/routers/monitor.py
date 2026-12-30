"""Administrator-only instance health and diagnostic reports.

The Monitor page requests /health. Operators can query /overview and the
individual diagnostic reports separately. Each request opens its own metrics
snapshot. The usage router owns account-scoped consumption and quota reads.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Annotated, Literal

import aiosqlite
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict

from .. import monitor
from ..config import settings
from ..db.schema import UnsupportedMainStorage
from ..deps import AdminUser, ReadOnlyAdmin, SessionMgr
from ..models import BackendKind, MeasurementStatus
from ..monitor import query, read_snapshot
from ..monitor.files import installed_metrics_path
from ..monitor.store import CollectionHealth, FailureKind
from ..sessions.ownership import DispatchHealth

router = APIRouter(prefix="/api/monitor", tags=["monitor"])
_READ_ERRORS = (aiosqlite.Error, OSError, ValueError, UnsupportedMainStorage)


@asynccontextmanager
async def _connect() -> AsyncIterator[aiosqlite.Connection]:
    try:
        path = await asyncio.to_thread(installed_metrics_path, settings)
        async with read_snapshot(path, settings.metrics_retention_days) as snapshot:
            yield snapshot.conn
    except _READ_ERRORS as error:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Metrics unavailable") from error


@router.get("/overview")
async def overview(_operator: AdminUser, window: str = Query("24h")):
    async with _connect() as conn:
        return await query.overview(conn, window)


type HealthWindow = Literal["1h", "24h", "7d", "30d"]
_SECONDS = {"1h": 3600, "24h": 86400, "7d": 604800, "30d": 2592000}


class HealthOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    window: HealthWindow = "24h"
    failures: bool = False
    resources: bool = False
    connectors: bool = False


class RequestSummary(BaseModel):
    backend: BackendKind | None
    decided: int
    success: int
    failed: int
    failure_pct: float | None
    interrupted: int
    not_executed: int
    record_failed: int
    unconfirmed: int
    observed_time: int
    timed: int
    p50_ms: float | None
    p95_ms: float | None


class RequestFailures(BaseModel):
    backend: BackendKind | None
    kind: FailureKind
    n: int
    last_seen: float


class ConnectorHealth(BaseModel):
    installation: str | None
    n: int
    ok_n: int
    success_pct: float | None
    avg_ms: float | None
    max_ms: float | None
    last_seen: float | None
    legacy_failure_samples: int


class ResourceReading(BaseModel):
    status: MeasurementStatus
    value: float | None
    sampled_at: float | None
    limited: bool


class MonitorHealth(BaseModel):
    admission: Literal["ready", "starting", "stopping", "fatal"]
    dispatch: DispatchHealth
    collection: CollectionHealth | None
    collecting: bool
    window: HealthWindow
    as_of: float
    available_from: float | None
    status: MeasurementStatus
    requests: list[RequestSummary]
    failures: list[RequestFailures] | None
    connectors: list[ConnectorHealth] | None
    resources: dict[str, ResourceReading]


def _reading(gauge: query.Gauge | None) -> ResourceReading:
    if gauge is None:
        return ResourceReading(status=MeasurementStatus.missing, value=None, sampled_at=None, limited=False)
    state = (MeasurementStatus.stale if gauge.stale else MeasurementStatus.unavailable if gauge.value is None
             else MeasurementStatus.partial if gauge.limited else MeasurementStatus.measured)
    return ResourceReading(status=state, value=gauge.value, sampled_at=gauge.sampled_at, limited=gauge.limited)


@router.get("/health", response_model=MonitorHealth)
async def health(
    request: Request, response: Response, _operator: ReadOnlyAdmin, session_manager: SessionMgr,
    options: Annotated[HealthOptions, Query()],
) -> MonitorHealth:
    response.headers["Cache-Control"] = "no-store"
    metrics = query.ALL_GAUGES if options.resources else query.CORE_GAUGES
    available: float | None = None
    rows: list[RequestSummary] = []
    failures: list[RequestFailures] | None = None
    connectors: list[ConnectorHealth] | None = None
    gauges: dict[str, query.Gauge] | None = None
    state = MeasurementStatus.unavailable
    end = time.time()
    # Keep independent readings from the same snapshot if one report fails.
    try:
        path = await asyncio.to_thread(installed_metrics_path, settings)
        async with read_snapshot(path, settings.metrics_retention_days) as snapshot:
            conn, end = snapshot.conn, snapshot.as_of
            start = end - _SECONDS[options.window]
            available = max(snapshot.available_from, start)
            with suppress(*_READ_ERRORS):
                rows = [RequestSummary(**row) for row in await query.request_summary(conn, available, end)]
                state = (MeasurementStatus.partial if available > start else MeasurementStatus.measured
                         if rows else MeasurementStatus.missing)
            if options.failures:
                with suppress(*_READ_ERRORS):
                    failures = [RequestFailures(**row) for row in await query.request_failures(conn, available, end)]
            if options.connectors:
                with suppress(*_READ_ERRORS):
                    connectors = [ConnectorHealth(**row) for row in await query.connector_window(conn, start, end)]
            with suppress(*_READ_ERRORS):
                gauges = await query.current_resources(conn, end, metrics)
    except _READ_ERRORS:
        if gauges is None:
            with suppress(*_READ_ERRORS):
                gauges = await query.current_resources(None, end, metrics) or None
    store = monitor.monitor
    service = getattr(request.app.state, "service_health", None)
    return MonitorHealth(
        admission=service.state if service is not None else "starting", dispatch=session_manager.dispatch_health(),
        collecting=store is not None and store.available, collection=store.health if store is not None else None,
        window=options.window, as_of=end, available_from=available,
        status=state, requests=rows, failures=failures, connectors=connectors,
        resources={name: _reading(gauges.get(name)) if gauges is not None else ResourceReading(
            status=MeasurementStatus.unavailable, value=None, sampled_at=None, limited=False,
        ) for name in metrics},
    )


@router.get("/{report}")
async def report(
    report: str, _operator: AdminUser, window: str = Query("7d")
):
    fn = query.REPORTS.get(report)
    if fn is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"Unknown report {report!r}. Available: {', '.join(sorted(query.REPORTS))}",
        )
    async with _connect() as conn:
        window, _ = query.report_window(window)
        return {"report": report, "window": window, "rows": await fn(conn, window)}
