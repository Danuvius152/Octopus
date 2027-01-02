"""REST endpoints for connectors (connectors.md §5.5).

Accounts own installations and Agents select them. Only the host connector
adapter can fetch a token or report rejection for its selected installation.

The OAuth callback is the one UNauthenticated route here: the third party
redirects the user's browser to it, so it can't carry our bearer; the `state`
parameter (login_id + random half) is the trust anchor instead.
"""

from __future__ import annotations

import asyncio
import logging
from html import escape
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..config import settings
from ..connector_manager import (
    ConnectorBindingOperationsFull,
    ConnectorBindingOperationUnavailable,
    ConnectorConflictError,
    ConnectorError,
    ConnectorManager,
)
from ..connectors.errors import ConnectorTokenError, callback_failure
from ..connectors.oauth import ConnectorLoginClosed, ConnectorLoginError, PendingLogin
from ..deps import HeaderAccountId, HeaderAdmin
from ..mcp_identity import ConnectorCallback, verify_connector
from ..models import (
    AgentConnectorBindingsResponse,
    AgentConnectorReservation,
    AgentConnectorSettlement,
    AgentConnectorsResponse,
    ApplyAgentConnectorRequest,
    ConnectorAffectedAgent,
    ConnectorCatalogEntry,
    ConnectorInstallationInfo,
    ConnectorOAuthCancelRequest,
    ConnectorOAuthClientInfo,
    ConnectorOAuthStartRequest,
    ConnectorOAuthStartResponse,
    ConnectorOAuthStatusResponse,
    ConnectorRejectionRequest,
    ConnectorRejectionResponse,
    ConnectorTokenResponse,
    CustomConnectorCreateRequest,
    CustomConnectorImpactResponse,
    ReserveAgentConnectorRequest,
    SetAgentConnectorsRequest,
    SetConnectorOAuthClientRequest,
    ToggleAgentConnectorRequest,
    UpdateConnectorRequest,
)
from ..url_validation import parse_authority

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/connectors", tags=["connectors"])
# Agent-scoped enable routes share the /api/agents space (FastAPI merges
# routers on the same prefix; the deeper /connectors paths don't collide with
# the agents router's /{agent_id}).
agent_router = APIRouter(prefix="/api/agents", tags=["connectors"])

_manager: ConnectorManager | None = None


def set_manager(mgr: ConnectorManager) -> None:
    global _manager
    _manager = mgr


def _require_manager() -> ConnectorManager:
    if _manager is None:
        raise HTTPException(status_code=503, detail="connectors not initialized")
    return _manager


def _http_error(e: ConnectorError) -> HTTPException:
    if isinstance(e, ConnectorConflictError):
        return HTTPException(status_code=409, detail=str(e))
    msg = str(e).lower()
    code = 404 if ("not found" in msg or "unknown" in msg) else 400
    return HTTPException(status_code=code, detail=str(e))


def _to_info(row: dict) -> ConnectorInstallationInfo:
    return ConnectorInstallationInfo.model_validate({
        "id": row["id"], "kind": row["kind"], "label": row["label"],
        "auth_type": row.get("auth_type") or "oauth", "external_account_id": row.get("external_account_id"),
        "scopes": row.get("scopes") or [], "enable_by_default": bool(row.get("enable_by_default", False)),
        "needs_reconnect": bool(row.get("needs_reconnect", False)),
        "token_expires_at": row.get("token_expires_at"), "last_refresh_error_code": row.get("last_refresh_error_code"),
        "created_at": row["created_at"],
    })


def _first_forwarded(value: str | None) -> str:
    if not value:
        return ""
    return value.split(",", 1)[0].strip(" ")


def _public_base(request: Request) -> str:
    """Explicit public base first, otherwise the browser-facing request base.

    Preserve the existing forwarding-header behavior for remote/tunnel users
    who have no server configuration access, taking only the first validated
    hop value and falling back independently for scheme and host without ever
    re-incorporating a rejected Host header.
    """
    if settings.public_base_url:
        return settings.public_base_url
    forwarded_proto = _first_forwarded(request.headers.get("x-forwarded-proto")).lower()
    request_proto = request.scope.get("scheme", "http").lower()
    proto = forwarded_proto if forwarded_proto in {"http", "https"} else request_proto
    if proto not in {"http", "https"}:
        raise ConnectorError("Could not determine a valid public origin")
    forwarded_host = parse_authority(_first_forwarded(request.headers.get("x-forwarded-host")))
    raw_host = request.headers.get("host")
    request_host = parse_authority(raw_host.strip(" ")) if raw_host is not None else None
    host = forwarded_host.authority if forwarded_host is not None else (
        request_host.authority if request_host is not None else None
    )
    if host is None and raw_host is None:
        server = request.scope.get("server")
        if isinstance(server, (tuple, list)) and len(server) == 2 and isinstance(server[0], str):
            server_host, server_port = server
            bracketed = f"[{server_host}]" if ":" in server_host else server_host
            default_port = 80 if proto == "http" else 443
            if isinstance(server_port, int) and server_port != default_port:
                candidate = f"{bracketed}:{server_port}"
            else:
                candidate = bracketed
            parsed_server = parse_authority(candidate)
            host = parsed_server.authority if parsed_server is not None else None
    if host is None:
        raise ConnectorError("Could not determine a valid public origin")
    return f"{proto}://{host}"


def _callback_page(title: str, body: str, *, auto_close: bool = True) -> HTMLResponse:
    title, body = escape(title), escape(body)
    close = "<script>setTimeout(function(){window.close()},800)</script>" if auto_close else ""
    return HTMLResponse(
        f"""<!doctype html><html><head><meta charset="utf-8">
<title>{title}</title></head>
<body style="font-family:system-ui;padding:2rem;text-align:center">
<h2>{title}</h2><p>{body}</p>
{close}
</body></html>"""
    )


# --- catalog + installations ----------------------------------------------


@router.get("/catalog", response_model=list[ConnectorCatalogEntry])
async def list_catalog(_account: HeaderAccountId):
    """What this install can connect to — the kinds and whether each one has an
    OAuth client registered. Install-level and the same for everybody, which is
    why it carries no account scope: you cannot decide whether to connect GitHub
    without being told this box has a GitHub app."""
    return [ConnectorCatalogEntry(**e) for e in await _require_manager().catalog()]


@router.get("/{kind}/oauth-client", response_model=ConnectorOAuthClientInfo)
async def get_oauth_client(
    kind: str, request: Request, _account: HeaderAccountId
):
    # Readable by any account: you cannot decide whether to connect GitHub
    # without knowing whether this install has a GitHub app registered. The
    # secret itself is never in the response.
    try:
        return ConnectorOAuthClientInfo(
            **await _require_manager().client_config(kind, _public_base(request))
        )
    except ConnectorError as e:
        raise _http_error(e)


@router.put("/{kind}/oauth-client", response_model=ConnectorOAuthClientInfo)
async def set_oauth_client(
    kind: str,
    req: SetConnectorOAuthClientRequest,
    request: Request,
    _operator: HeaderAdmin,
):
    """The operator's, not an account's: an OAuth client is this install's
    registration with the provider, shared by everybody (multi-tenancy.md §5).
    An admin once accounts exist; the token-holder before then."""
    mgr = _require_manager()
    try:
        public_base = _public_base(request)
        await mgr.set_client_creds(kind, req.client_id, req.client_secret)
        return ConnectorOAuthClientInfo(
            **await mgr.client_config(kind, public_base)
        )
    except ConnectorError as e:
        raise _http_error(e)


@router.delete("/{kind}/oauth-client", status_code=status.HTTP_204_NO_CONTENT)
async def delete_oauth_client(kind: str, _operator: HeaderAdmin):
    try:
        await _require_manager().clear_client_creds(kind)
    except ConnectorError as error:
        raise _http_error(error)


# --- custom (user-defined) connectors -------------------------------------


@router.post(
    "/custom",
    response_model=ConnectorCatalogEntry,
    status_code=status.HTTP_201_CREATED,
)
async def create_custom_connector(
    req: CustomConnectorCreateRequest, _operator: HeaderAdmin
):
    """The operator's, for the same reason as the OAuth client: a connector
    *kind* is install-level configuration, keyed by the kind alone."""
    try:
        entry = await _require_manager().create_custom_connector(**req.model_dump())
    except ConnectorError as e:
        raise _http_error(e)
    return ConnectorCatalogEntry(**entry)


@router.get("/custom/{kind}/impact", response_model=CustomConnectorImpactResponse)
async def get_custom_connector_impact(
    kind: str,
    response: Response,
    _operator: HeaderAdmin,
    version: str = Query(...),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        impact = await _require_manager().custom_connector_impact(kind, version)
    except ConnectorError as e:
        raise _http_error(e)
    return CustomConnectorImpactResponse(**impact)


@router.delete("/custom/{kind}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_custom_connector(
    kind: str,
    _operator: HeaderAdmin,
    version: str | None = Query(default=None),
):
    try:
        await _require_manager().delete_custom_connector(kind, version=version)
    except ConnectorError as e:
        raise _http_error(e)


@router.get("", response_model=list[ConnectorInstallationInfo])
async def list_installations(
    user_id: HeaderAccountId = None
):
    rows = await _require_manager().list_installations(user_id)
    return [_to_info(r) for r in rows]


# --- OAuth install flow ----------------------------------------------------


@router.post(
    "/oauth/start",
    response_model=ConnectorOAuthStartResponse,
    status_code=status.HTTP_201_CREATED,
)
async def oauth_start(
    req: ConnectorOAuthStartRequest,
    request: Request,
    user_id: HeaderAccountId = None,
):
    mgr = _require_manager()
    connector = await mgr.get(req.kind)
    if connector is None:
        raise HTTPException(status_code=404, detail=f"unknown connector: {req.kind}")
    try:
        if req.installation_id is not None:
            await mgr.require_reconnect_target(connector, req.installation_id, user_id)
        creds = await mgr.resolve_authorization_creds(connector)
        if creds is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{req.kind} is not configured — add its OAuth client id and "
                    "secret first (Set up)"
                ),
            )
        redirect_uri = f"{_public_base(request)}/api/connectors/oauth/callback"
    except ConnectorError as error:
        raise _http_error(error)
    # The account is remembered on the pending login here, where the request is
    # authenticated — the provider's redirect below carries no bearer of ours.
    try:
        pl = mgr.logins.start(
            connector=connector,
            client_id=creds[0],
            redirect_uri=redirect_uri,
            requested_label=req.label,
            user_id=user_id,
            target_installation_id=req.installation_id,
        )
    except ConnectorLoginClosed as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ConnectorLoginError as error:
        return JSONResponse({"code": "connector_login_capacity", "detail": str(error)}, status_code=429)
    return ConnectorOAuthStartResponse(login_id=pl.login_id, authorize_url=pl.authorize_url)


@router.get("/oauth/callback")
async def oauth_callback(
    code: str | None = Query(default=None),
    state: str = Query(default=""),
    error: str | None = Query(default=None),
):
    """Third-party browser redirect lands here. No bearer — `state` is the
    CSRF anchor. Leave invalid links open so restart guidance stays visible."""
    manager = _require_manager()
    try:
        return await manager.logins.run_callback(state, lambda pl: _finish_callback(manager, pl, code, error))
    except ConnectorLoginError as e:
        title = {"success": "Connected", "processing": "Connection in progress", "cancelled": "Connection cancelled"}.get(
            e.status.value if e.status is not None else "", "Connection failed",
        )
        return _callback_page(title, str(e), auto_close=e.status is not None)


async def _finish_callback(
    manager: ConnectorManager, pl: PendingLogin, code: str | None, error: str | None,
) -> HTMLResponse:
    if error is not None:
        provider = "GitHub" if pl.connector.kind == "github" else "Provider"
        message = f"{provider} authorization was not completed"
        manager.logins.mark_error(pl.login_id, message)
        return _callback_page("Connection cancelled", message)
    if not code:
        manager.logins.mark_error(pl.login_id, "no authorization code")
        return _callback_page("Connection failed", "No authorization code returned.")

    try:
        connector = pl.connector
        creds = await manager.resolve_authorization_creds(connector)
        if creds is None:
            manager.logins.mark_error(pl.login_id, "OAuth client not configured")
            return _callback_page("Connection failed", "OAuth client not configured.")
        await manager.require_available_owner(pl.user_id)
        if pl.target_installation_id is not None:
            await manager.require_reconnect_target(connector, pl.target_installation_id, pl.user_id)
        if pl.status.value != "processing":
            return _callback_page("Connection cancelled", pl.message or "Local connection cancelled")
        token_set = await connector.oauth.exchange_code(
            client_id=creds[0],
            client_secret=creds[1],
            code=code,
            redirect_uri=pl.redirect_uri,
            code_verifier=pl.verifier,
            state=pl.state,
        )
        inst = await manager.logins.complete_install(pl.login_id, manager, token_set)
    except asyncio.CancelledError:
        # Before binding, the callback itself owns the remote operation. Once
        # binding starts, complete_install settles it before cancellation exits;
        # mark_error preserves any already-confirmed success or cancellation.
        manager.logins.mark_error(pl.login_id, "Connection interrupted; start a new connection")
        raise
    except Exception as e:  # exchange / identity / persistence failure
        message = callback_failure(e)
        logger.warning("connector oauth callback failed: %s (%s)", message, type(e).__name__)
        manager.db.health.require_healthy()
        manager.logins.mark_error(pl.login_id, message)
        if pl.status.value == "cancelled":
            return _callback_page("Connection cancelled", pl.message or "Local connection cancelled")
        return _callback_page("Connection failed", "Could not complete sign-in.")

    return _callback_page(
        "Connected", f"{connector.display_name} ({inst['label']}) is connected."
    )


@router.get(
    "/oauth/status/{login_id}", response_model=ConnectorOAuthStatusResponse
)
async def oauth_status(
    login_id: str, user_id: HeaderAccountId = None
):
    pl = _require_manager().logins.get(login_id)
    # Scoped as well as unguessable: an id nobody can guess is a reason this has
    # never been exploited, not a reason it is authorised (multi-tenancy.md §7).
    if pl is None or pl.user_id != user_id:
        raise HTTPException(status_code=404, detail="unknown or expired login")
    return ConnectorOAuthStatusResponse(
        status=pl.status.value,
        installation_id=pl.installation_id,
        message=pl.message,
    )


@router.post("/oauth/cancel", response_model=ConnectorOAuthStatusResponse)
async def oauth_cancel(
    req: ConnectorOAuthCancelRequest,
    user_id: HeaderAccountId = None,
):
    pl = _require_manager().logins.get(req.login_id)
    if pl is None or pl.user_id != user_id:
        raise HTTPException(status_code=404, detail="unknown or expired login")
    result = await _require_manager().logins.cancel(req.login_id)
    assert result is not None
    return ConnectorOAuthStatusResponse(status=result.status.value, installation_id=result.installation_id, message=result.message)


# --- installation management ----------------------------------------------


@router.patch("/{installation_id}", response_model=ConnectorInstallationInfo)
async def update_installation(
    installation_id: str,
    req: UpdateConnectorRequest,
    user_id: HeaderAccountId = None,
):
    fields = req.model_dump(exclude_unset=True)
    try:
        row = await _require_manager().update_installation(
            installation_id, user_id, **fields
        )
    except ConnectorError as e:
        raise _http_error(e)
    return _to_info(row)


@router.get("/{installation_id}/agents", response_model=list[ConnectorAffectedAgent])
async def list_installation_agents(
    installation_id: str,
    response: Response,
    user_id: HeaderAccountId = None,
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        rows = await _require_manager().list_installation_agents(installation_id, user_id)
    except ConnectorError as e:
        raise _http_error(e)
    return [ConnectorAffectedAgent(**r) for r in rows]


@router.delete("/{installation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_installation(
    installation_id: str, user_id: HeaderAccountId = None
):
    try:
        await _require_manager().delete_installation(installation_id, user_id)
    except ConnectorError as e:
        raise _http_error(e)


# --- internal routes (only the connector MCP subprocess calls these) -------


async def connector_callback(
    request: Request, installation_id: str, credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer()),
) -> ConnectorCallback:
    callback = verify_connector(credentials.credentials, request.method, installation_id, _require_manager().db)
    if callback is None or not await callback.authorized():
        raise HTTPException(401, "Invalid token")
    return callback


@router.get("/{installation_id}/token", response_model=ConnectorTokenResponse)
async def get_token(
    installation_id: str, callback: ConnectorCallback = Depends(connector_callback),
):
    try:
        out = await _require_manager().get_access_token(installation_id, callback.scope.user_id, callback=callback)
    except ConnectorTokenError as error:
        if error.code == "callback_retired":
            raise HTTPException(401, "Invalid token") from error
        codes = {"temporary": 503, "reconnect": 409, "unavailable": 404,
                 "configuration": 400, "permission": 403, "unknown": 502}
        raise HTTPException(status_code=codes[error.kind], detail={
            "kind": error.kind, "code": error.code, "message": str(error),
        })
    except ConnectorError as e:
        raise _http_error(e)
    # Refresh belongs to the installation. Each waiter must still be authorized.
    if not await callback.authorized():
        raise HTTPException(401, "Invalid token")
    return ConnectorTokenResponse(**out)


@router.post(
    "/{installation_id}/mark-needs-reconnect",
    response_model=ConnectorRejectionResponse,
)
async def mark_needs_reconnect(
    installation_id: str,
    body: ConnectorRejectionRequest,
    callback: ConnectorCallback = Depends(connector_callback),
):
    try:
        disposition = await _require_manager().mark_needs_reconnect(
            installation_id, body.grant_stamp, user_id=callback.scope.user_id, before_commit=callback.check,
        )
        return ConnectorRejectionResponse(disposition=disposition)
    except PermissionError as exc:
        raise HTTPException(401, "Invalid token") from exc
    except ConnectorError as e:
        raise _http_error(e)


# --- agent-scoped enablement ----------------------------------------------


@agent_router.get(
    "/{agent_id}/connectors", response_model=AgentConnectorBindingsResponse
)
async def list_agent_connectors(
    agent_id: str,
    user_id: HeaderAccountId = None,
):
    try:
        ids, pending = await _require_manager().get_agent_connector_bindings(agent_id, user_id)
    except ConnectorError as error:
        raise _http_error(error)
    return AgentConnectorBindingsResponse(installation_ids=ids, pending_operations=pending)


@agent_router.put(
    "/{agent_id}/connectors", response_model=AgentConnectorsResponse
)
async def set_agent_connectors(
    agent_id: str,
    req: SetAgentConnectorsRequest,
    user_id: HeaderAccountId = None,
):
    try:
        ids = await _require_manager().replace_agent_connectors(
            agent_id, req.installation_ids, user_id
        )
    except ConnectorError as e:
        raise _http_error(e)
    return AgentConnectorsResponse(installation_ids=ids)


@agent_router.patch(
    "/{agent_id}/connectors/{installation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def toggle_agent_connector(
    agent_id: str,
    installation_id: str,
    req: ToggleAgentConnectorRequest | ApplyAgentConnectorRequest,
    user_id: HeaderAccountId = None,
):
    mgr = _require_manager()
    try:
        if isinstance(req, ApplyAgentConnectorRequest):
            await mgr.apply_agent_connector(agent_id, installation_id, req.operation_id, req.intent_id, user_id)
        else:
            await mgr.set_agent_connector(agent_id, installation_id, req.enabled, user_id)
    except ConnectorBindingOperationUnavailable as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    except ConnectorError as e:
        raise _http_error(e)


@agent_router.post(
    "/{agent_id}/connectors/{installation_id}/operations",
    response_model=AgentConnectorReservation,
    response_model_exclude_none=True,
)
async def reserve_agent_connector(
    agent_id: str,
    installation_id: str,
    req: ReserveAgentConnectorRequest,
    user_id: HeaderAccountId = None,
):
    try:
        operation_id, disposition, enabled = await _require_manager().reserve_agent_connector(
            agent_id, installation_id, req.enabled, req.intent_id, user_id,
        )
    except ConnectorBindingOperationsFull as error:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(error)) from error
    except ConnectorError as error:
        raise _http_error(error)
    settlement = (
        AgentConnectorSettlement(disposition=disposition, enabled=enabled)
        if disposition == "applied" or disposition == "retired" else None
    )
    return AgentConnectorReservation(
        operation_id=operation_id, reserved=disposition == "reserved", settlement=settlement,
    )


@agent_router.post(
    "/{agent_id}/connectors/{installation_id}/operations/{operation_id}/settle",
    response_model=AgentConnectorSettlement,
)
async def settle_agent_connector(
    agent_id: str,
    installation_id: str,
    operation_id: UUID,
    user_id: HeaderAccountId = None,
):
    try:
        disposition, enabled = await _require_manager().settle_agent_connector(
            agent_id, installation_id, operation_id, user_id,
        )
    except ConnectorError as error:
        raise _http_error(error)
    return AgentConnectorSettlement(disposition=disposition, enabled=enabled)
