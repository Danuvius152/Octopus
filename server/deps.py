"""Request-scoped dependencies.

`session_manager = SessionManager()` is created at import and was imported
directly by 18 modules, which meant test isolation depended on resetting a
global by hand and the object could not be instantiated twice in one process
(docs/post-mortems/2026-09-25-polish-pass.md).

The singleton stays — every background path (the scheduler, the delegation
manager, the bridges) genuinely wants the one live instance, and removing it
would churn the whole codebase for nothing. What changes is how a *request*
reaches it: routers declare `session_manager: SessionMgr` and FastAPI resolves
it, so a test can substitute its own with `app.dependency_overrides` instead of
monkeypatching a module attribute in each router, and nothing in the request
path is bound to a particular instance any more.

The parameter is deliberately named `session_manager`, the same as the global it
replaces: the name was already right, and reusing it means no call site inside
a route had to change — the same argument the `Database` and `SessionManager`
splits made for keeping one object with the same method names.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal
from urllib.parse import unquote

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .application_resources import ApplicationDataRecord
from .auth import verify_token
from .credential_use import CredentialUse
from .mcp_identity import McpScope, scope_is_authorized
from .mcp_identity import verify as verify_mcp_scope
from .question_resolution import AnswerSource
from .sessions import SessionManager
from .sessions import session_manager as _singleton
from .users import TokenActivity, UserManager, records_activity, token_digest
from .workspace import decode_extra_roots


def get_session_manager() -> SessionManager:
    """The session manager this request should use."""
    return _singleton


# What a router annotates a parameter with. `Annotated` rather than a default,
# so the parameter has no default value and can sit first in a signature
# regardless of what follows it.
SessionMgr = Annotated[SessionManager, Depends(get_session_manager)]


# ---------------------------------------------------------------------------
# Who is asking (multi-tenancy.md §5.1)
# ---------------------------------------------------------------------------
#
# There are ~100 routes. Writing `WHERE user_id = ?` into each of them is how
# multi-tenant systems leak: it only has to be forgotten once, by anyone, ever,
# and the bug is invisible until someone sees another account's data.
#
# So the scoping lives here instead. A route asks for `CurrentUser` and gets an
# authenticated account or a 401; it asks for `Ctx` and gets that account
# *together with* the managers already bound to it. A route that wants another
# user's rows has to go out of its way rather than merely forget something.

_user_manager: UserManager | None = None


def set_user_manager(manager: UserManager | None) -> None:
    """Bound at startup, like the other managers (`main.py`)."""
    global _user_manager
    _user_manager = manager


def get_user_manager() -> UserManager:
    if _user_manager is None:  # pragma: no cover - startup wiring bug
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "accounts are not available"
        )
    return _user_manager


UserMgr = Annotated[UserManager, Depends(get_user_manager)]





async def owner_is_available(user_id: str | None) -> bool:
    """Runtime capabilities consult the same current account rows as bearers."""
    from .users import owner_is_available as available

    if _user_manager is None:
        return False
    return await available(_user_manager.db, user_id)




_bearer = HTTPBearer(auto_error=False)

# Annotated rather than `= Depends(...)` defaults, which is the style this
# module already states in its docstring — and the reason it is not on the
# B008 ignore list the routers are on.
_BearerCreds = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
_QueryToken = Annotated[str | None, Query()]


APP_TOKEN_COOKIE = "octopus_app_token"


_UNSET: Any = object()


def _explicit_bearer_token(
    request: Request,
    creds: HTTPAuthorizationCredentials | None,
) -> str | None:
    """Return the Bearer credential when explicitly presented, or None if absent.

    Returns ``""`` for empty, whitespace-only, or malformed (for example
    tab-delimited) Bearer headers so callers reject them without falling back.
    """
    if creds is not None and creds.scheme.lower() == "bearer":
        return creds.credentials.strip()
    auth = (request.headers.get("authorization") or "").strip()
    if not auth:
        return None
    if auth[:6].lower() == "bearer" and (len(auth) == 6 or auth[6].isspace()):
        return auth[7:].strip() if auth[6:7] == " " else ""
    return None


def presented_token(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = None,
    query_token: str | None = _UNSET,
) -> str:
    """The bearer this request carries, from any of the three places one can
    travel: the header, `?token=` (a WebSocket or iframe cannot set headers)
    and the percent-encoded application cookie.

    An explicit Bearer header always wins: an empty, whitespace-only, malformed
    or invalid Bearer value is returned directly without falling back to
    lower-priority sources."""
    bearer_token = _explicit_bearer_token(request, creds)
    if bearer_token is not None:
        return bearer_token
    if query_token is _UNSET:
        from_query = request.query_params.get("token")
        if from_query:
            return from_query
    elif query_token:
        return query_token
    return unquote(request.cookies.get(APP_TOKEN_COOKIE) or "")


def _presented(
    request: Request,
    creds: HTTPAuthorizationCredentials | None,
    query_token: str | None,
) -> str:
    return presented_token(request, creds, query_token)


async def _resolve_account_token(
    request: Request | None,
    manager: UserManager,
    token: str,
    *,
    touch: TokenActivity = True,
) -> dict[str, Any] | None:
    if not token:
        return None
    cache: dict[tuple[int, str], tuple[dict[str, Any] | None, bool, UserManager]] | None = None
    key: tuple[int, str] | None = None
    if request is not None:
        cache = getattr(request.state, "_resolved_account_tokens", None)
        if cache is None:
            cache = {}
            request.state._resolved_account_tokens = cache
        key = (id(manager), token_digest(token))
        cached = cache.get(key)
        if cached is not None and cached[2] is manager:
            user, touched, _ = cached
            if touched or not records_activity(touch, user):
                return user
    user = await manager.resolve_token(token, touch=touch)
    if cache is not None and key is not None:
        cache[key] = (user, records_activity(touch, user), manager)
    return user


@dataclass(frozen=True)
class AccountAuthentication:
    """The account and bearer digest established by one authentication."""

    user: dict[str, Any]
    token_hash: str


async def authenticated_account(
    request: Request,
    manager: UserMgr,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> AccountAuthentication:
    """The account and credential this request authenticated with, or 401.

    One failure for every way a bearer can be no good — unknown, revoked,
    expired, belonging to a disabled account — because a reply that
    distinguished them would tell an attacker which.
    """
    return await _authenticate_account(request, manager, _presented(request, creds, token))


async def _authenticate_account(
    request: Request, manager: UserManager, presented: str, *, touch: TokenActivity = True,
) -> AccountAuthentication:
    user = await _resolve_account_token(request, manager, presented, touch=touch)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return AccountAuthentication(user, token_digest(presented))


AuthenticatedAccount = Annotated[AccountAuthentication, Depends(authenticated_account)]


async def header_account(request: Request, manager: UserMgr, creds: _BearerCreds) -> AccountAuthentication:
    """Bind a write to the account credential explicitly sent in Authorization."""
    return await _authenticate_account(request, manager, _explicit_bearer_token(request, creds) or "")


HeaderAccount = Annotated[AccountAuthentication, Depends(header_account)]


async def current_user(authentication: AuthenticatedAccount) -> dict[str, Any]:
    """Project the authenticated account for existing account-only routes."""
    return authentication.user


CurrentUser = Annotated[dict, Depends(current_user)]


async def current_user_without_query_token(request: Request, manager: UserMgr, creds: _BearerCreds) -> dict[str, Any]:
    """Use the same account authentication without advertising or resolving a URL bearer."""
    return await current_user(await authenticated_account(request, manager, creds))


CurrentUserNoQuery = Annotated[dict, Depends(current_user_without_query_token)]


async def header_account_id(user: CurrentUser, _: Annotated[str, Depends(verify_token)]) -> str:
    """Resolve the account first, then require a valid Authorization header.

    CurrentUser alone permits a query or cookie. The header guard alone also
    accepts runtime scopes. Routes forwarding the bearer reuse this guard
    through FastAPI's dependency cache.
    """
    return user["id"]


HeaderAccountId = Annotated[str | None, Depends(header_account_id)]


async def scope_user_id(
    request: Request,
    manager: UserMgr,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> str | None:
    """Resolve a current account for both human and authorized runtime requests."""
    presented = _presented(request, creds, token)
    user = await _resolve_account_token(request, manager, presented)
    if user is not None:
        return user["id"]
    # A host tool calls back as its session's owner (§7). Only the callback
    # signature is valid here, even when the transport has the same scope.
    scope = verify_mcp_scope(presented)
    if (scope is not None and scope.user_id is not None and scope.installation_id is None
            and await scope_is_authorized(scope)):
        target = request.path_params.get("session_id")
        if target is not None and target != scope.session_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
        return scope.user_id
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")


ScopeUser = Annotated[str | None, Depends(scope_user_id)]


@dataclass(frozen=True)
class Principal:
    user_id: str | None
    credential_kind: Literal["account", "mcp"]
    scope: McpScope | None = None

    def answer_source(self) -> AnswerSource:
        if self.credential_kind == "account":
            return AnswerSource("account", user_id=self.user_id)
        scope = self.scope
        return AnswerSource("agent", user_id=self.user_id,
            session_id=scope.session_id if scope else None, work_id=scope.work_id if scope else None,
            run_lease_id=scope.run_lease_id if scope else None)


async def _account_for_bearer(token: str, *, request: Request | None = None) -> dict[str, Any] | None:
    if _user_manager is None:
        return None
    return await _resolve_account_token(request, _user_manager, token, touch=False)


async def resolve_principal(token: str, *, request: Request | None = None) -> Principal | None:
    """Validate once, read only. Runtime scopes keep their live authority checks."""
    if not token:
        return None
    user = await _account_for_bearer(token, request=request)
    if user is not None:
        return Principal(user["id"], "account")
    scope = verify_mcp_scope(token)
    if scope is not None and scope.user_id is not None:
        return Principal(scope.user_id, "mcp", scope) if await scope_is_authorized(scope) else None
    return None


async def resolve_socket_access(token: str, session_id: str | None) -> tuple[Principal | None, str | None]:
    """Browser connection identity and frame ownership share the final DB read."""
    if _user_manager is None:
        return None, None
    user, owner = await _user_manager.resolve_socket_access(token, session_id)
    return (Principal(user["id"], "account") if user is not None else None), owner


async def scope_user_id_for(token: str) -> tuple[bool, str | None]:
    """Browser viewers may use an account credential, never a tool callback."""
    user = await _account_for_bearer(token)
    return (True, user["id"]) if user is not None else (False, None)


async def data_key_for(user_id: str | None) -> str:
    """Resolve stored secrets through the bound current account service."""
    return await get_user_manager().data_key_for(user_id)


async def viewer_token(
    request: Request,
    creds: _BearerCreds,
    token: _QueryToken = None,
) -> str:
    """Read the credential without authorizing a queued file operation yet."""
    return _presented(request, creds, token)


ViewerToken = Annotated[str, Depends(viewer_token)]


@dataclass(frozen=True)
class ViewerAuthority:
    user_id: str
    extra_roots: list[str]
    applications: tuple[ApplicationDataRecord, ...] = ()


async def resolve_viewer_authority(token: str) -> ViewerAuthority | None:
    """Resolve the credential and its account's directory grants together."""
    if not token or _user_manager is None:
        return None
    db = _user_manager.db
    account = await db.get_viewer_account(token_digest(token))
    if account is not None:
        user, applications = account
        return ViewerAuthority(user["id"], decode_extra_roots(user.get("extra_roots")), applications)
    return None


async def resolve_viewer_run_authority(
    token: str, user_id: str, credential_id: str | None, backend: str,
    credential_use: CredentialUse | None,
) -> ViewerAuthority | None:
    """Authorize a viewer's model launch against contemporaneous grants and credentials."""
    if not token or _user_manager is None:
        return None
    user = await _user_manager.db.get_viewer_run_user(
        user_id, credential_id, backend, token_hash=token_digest(token),
        credential_use=credential_use,
    )
    if user is None:
        return None
    return ViewerAuthority(user_id, decode_extra_roots(user.get("extra_roots")))


async def viewer_user_id(token: ViewerToken) -> str | None:
    """Authenticate and scope viewer requests before entering the route."""
    allowed, user_id = await scope_user_id_for(token)
    if not allowed:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return user_id


ViewerUser = Annotated[str | None, Depends(viewer_user_id)]


async def require_admin(user: CurrentUser) -> dict[str, Any]:
    if not user.get("is_admin"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admins only")
    return user


AdminUser = Annotated[dict, Depends(require_admin)]


async def admin_write_account(request: Request, manager: UserMgr, creds: _BearerCreds) -> AccountAuthentication:
    """Resolve the header without recording member activity. The caller must enforce the role."""
    return await _authenticate_account(request, manager, _explicit_bearer_token(request, creds) or "", touch="admin")


AdminWriteAccount = Annotated[AccountAuthentication, Depends(admin_write_account)]


async def header_admin(authentication: AdminWriteAccount) -> AccountAuthentication:
    await require_admin(authentication.user)
    return authentication


HeaderAdmin = Annotated[AccountAuthentication, Depends(header_admin)]


async def read_only_account(request: Request, manager: UserMgr, creds: _BearerCreds) -> AccountAuthentication:
    """Periodic reads must not renew account activity."""
    token = presented_token(request, creds)
    user = await _resolve_account_token(request, manager, token, touch=False)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return AccountAuthentication(user, token_digest(token))


ReadOnlyAccount = Annotated[AccountAuthentication, Depends(read_only_account)]


async def read_only_admin(request: Request, manager: UserMgr, creds: _BearerCreds) -> dict[str, Any]:
    return await require_admin((await read_only_account(request, manager, creds)).user)


ReadOnlyAdmin = Annotated[dict, Depends(read_only_admin)]
