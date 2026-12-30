"""Account-only usage history and current subscription readings."""
import asyncio
from collections.abc import Callable, Coroutine
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from .. import monitor
from ..config import settings
from ..db.schema import UnsupportedMainStorage
from ..deps import CurrentUserNoQuery, ReadOnlyAccount, UserMgr
from ..models import BackendKind
from ..monitor import read_snapshot
from ..monitor.files import installed_metrics_path
from ..usage.query import Group, UsageSummary, Window, summarize
from ..usage.quotas import Caller, QuotaRefresh, QuotaRequest, Quotas, QuotaSnapshot


class UsageError(BaseModel):
    detail: str


class _UsageRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()
        allowed = {field.alias for field in self.dependant.query_params}

        async def private(request: Request) -> Response:
            params = request.query_params
            try:
                if params.keys() - allowed or len(params.multi_items()) != len(params):
                    raise HTTPException(422, "Unexpected or repeated usage parameter")
                response = await handle(request)
            except RequestValidationError:
                response = JSONResponse({"detail": "Invalid usage parameters"}, status_code=422)
            except (aiosqlite.Error, OSError):
                response = JSONResponse({"detail": "Usage temporarily unavailable"}, status_code=503)
            except HTTPException as error:
                response = JSONResponse({"detail": error.detail}, status_code=error.status_code, headers=error.headers)
            response.headers["Cache-Control"] = "no-store"
            return response

        return private


router = APIRouter(prefix="/api/usage", tags=["usage"], route_class=_UsageRoute)


@router.get("/quotas", response_model=QuotaSnapshot, responses={code: {"model": UsageError} for code in (401, 422, 503)})
async def quotas(request: Request, account: ReadOnlyAccount) -> QuotaSnapshot:
    service: Quotas = request.app.state.quotas
    result = await service.snapshot(Caller(account.user["id"], account.token_hash))
    if result is None:
        raise HTTPException(401, "Invalid token")
    return result


@router.post("/quotas/refresh", response_model=QuotaRefresh, responses={code: {"model": UsageError} for code in (401, 422, 503)})
async def refresh_quotas(request: Request, account: ReadOnlyAccount, body: QuotaRequest) -> QuotaRefresh:
    service: Quotas = request.app.state.quotas
    result = await service.refresh(Caller(account.user["id"], account.token_hash), body.mode)
    if result is None:
        raise HTTPException(401, "Invalid token")
    return result


@router.get("/summary", response_model=UsageSummary, responses={code: {"model": UsageError} for code in (401, 422, 503)})
async def summary(
    user: CurrentUserNoQuery, manager: UserMgr,
    tz: str, window: Window = "7d", group: Group = "backend", backend: BackendKind | None = None,
) -> UsageSummary:
    if tz in {"localtime", "posixrules", "Factory"} or tz.startswith(("posix/", "right/")):
        raise HTTPException(422, "Unknown time zone")
    try:
        zone = ZoneInfo(tz)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise HTTPException(422, "Unknown time zone")
    agents = None
    if group == "agent":
        try:
            agents = await manager.db.account_agent_names(user["id"])
        except (aiosqlite.Error, OSError, RuntimeError, ValueError):
            pass  # Absence is evidence of deletion only after a complete account read.
    try:
        path = await asyncio.to_thread(installed_metrics_path, settings)
        async with read_snapshot(path, settings.metrics_retention_days) as snapshot:
            store = monitor.monitor
            limited = store is None or not store.available
            if store:
                health = store.health
                limited |= any((health.dropped, health.failed_batches, health.uncertain_commits))
            return await summarize(snapshot, user["id"], window, zone, group, backend, agents, limited)
    except (aiosqlite.Error, OSError, ValueError, UnsupportedMainStorage) as error:
        raise HTTPException(503, "Usage temporarily unavailable") from error
