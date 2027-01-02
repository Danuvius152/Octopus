"""Account authentication, passwords, revocable bearers and first setup.

`GET /identity` is here for the same reason it exists at all — the sidebar used
to render the token as the account handle, so the credential was on screen for
anyone who could see the screen. It answers with a label instead.
"""

from __future__ import annotations

import hmac
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from ipaddress import ip_address

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..config import settings
from ..deps import (
    AdminUser,
    HeaderAccount,
    HeaderAccountId,
    HeaderAdmin,
    UserMgr,
)
from ..models import (
    AuthStateResponse,
    ExtraRootsRequest,
    IdentityResponse,
    InviteCreateRequest,
    InviteInfo,
    LoginRequest,
    LoginResponse,
    PasswordChangeRequest,
    RegisterRequest,
    SetupRequest,
    UserDisabledRequest,
    UserInfo,
    WorkspaceEditReceipt,
    WorkspaceFlowRequest,
    WorkspaceInfo,
    WorkspaceSequenceRequest,
)
from ..users import UserError, normalize_username
from ..workspace_edits import workspace_info

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])


def _login_source(request: Request) -> str:
    peer = request.client.host if request.client else "?"
    trusted = settings.trusted_proxies
    if not trusted:
        return peer
    try:
        address = ip_address(peer)
        if not any(address in network for network in trusted):
            return peer
        for line in reversed(request.headers.getlist("x-forwarded-for")):
            for part in reversed(line.split(",")):
                if "%" in part:
                    return peer
                hop = ip_address(part.strip(" \t"))
                if not any(hop in network for network in trusted):
                    return str(hop)
    except ValueError:
        # Never step past a malformed hop into a less trusted prefix.
        return peer
    return peer


_WINDOW_SECONDS = 300.0
_MAX_FAILURES = 8
_MAX_SOURCE_FAILURES = 64
_MAX_SOURCES = 4096


@dataclass
class _LoginAttempts:
    # A cleared account failure still counts against the shared source.
    failures: list[tuple[float, str | None]] = field(default_factory=list)
    in_flight: list[str] = field(default_factory=list)


class _LoginThrottle:
    """Process-local failure budget owned by the login route's event loop."""

    def __init__(self) -> None:
        self._attempts: dict[str, _LoginAttempts] = {}
        self._next_sweep = float("inf")

    def _reclaim_expired(self, now: float) -> None:
        if now < self._next_sweep:
            return
        self._next_sweep = float("inf")
        for key, attempts in list(self._attempts.items()):
            if attempts.in_flight:
                continue
            expiry = attempts.failures[-1][0] + _WINDOW_SECONDS
            if expiry <= now:
                del self._attempts[key]
            else:
                self._next_sweep = min(self._next_sweep, expiry)

    @contextmanager
    def attempt(self, username: str, request: Request) -> Iterator[None]:
        key = _login_source(request)
        # All valid usernames fit in 32 characters. Never retain arbitrarily
        # long invalid input in the failure window.
        account = normalize_username(username)[:33]
        now = time.monotonic()
        self._reclaim_expired(now)
        if key not in self._attempts and len(self._attempts) >= _MAX_SOURCES:
            # Evicting a live failure window would reset both budgets.
            raise self._limited()
        attempts = self._attempts.setdefault(key, _LoginAttempts())
        attempts.failures = [(t, name) for t, name in attempts.failures if now - t < _WINDOW_SECONDS]
        failures = sum(name == account for _, name in attempts.failures)
        if (len(attempts.failures) + len(attempts.in_flight) >= _MAX_SOURCE_FAILURES
                or failures + attempts.in_flight.count(account) >= _MAX_FAILURES):
            raise self._limited()

        # Admission and settlement have no await points. Only validation and
        # token issuance run while this request holds a reservation.
        attempts.in_flight.append(account)
        try:
            yield
        except UserError:
            attempts.failures.append((time.monotonic(), account))
            raise
        else:
            attempts.failures = [(t, None if name == account else name) for t, name in attempts.failures]
        finally:
            attempts.in_flight.remove(account)
            if not attempts.in_flight:
                if attempts.failures:
                    self._next_sweep = min(self._next_sweep, attempts.failures[-1][0] + _WINDOW_SECONDS)
                else:
                    del self._attempts[key]

    @staticmethod
    def _limited() -> HTTPException:
        return HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many attempts — wait a few minutes and try again",
        )


_login_throttle = _LoginThrottle()


@router.get("/state", response_model=AuthStateResponse)
async def auth_state(users: UserMgr) -> AuthStateResponse:
    """Whether this install has accounts yet.

    Unauthenticated, deliberately and narrowly: the sign-in screen cannot ask
    the right question without it, and the answer — "has anybody set this box
    up" — is already implied by whether the sign-in screen works at all.
    """
    return AuthStateResponse(accounts_exist=await users.db.count_users() > 0)


def verify_setup_proof(credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))) -> None:
    """A proof for setup only; it never resolves to a business principal."""
    if not settings.auth_token:
        raise HTTPException(503, "Setup proof is not configured")
    if not settings.auth_token.isascii():
        raise HTTPException(503, "Setup proof configuration is invalid")
    if (credentials is None or not credentials.credentials.isascii()
            or not hmac.compare_digest(credentials.credentials, settings.auth_token)):
        raise HTTPException(401, "Invalid setup proof")


@router.post("/setup", response_model=LoginResponse)
async def setup(req: SetupRequest, users: UserMgr, _: None = Depends(verify_setup_proof)) -> LoginResponse:
    try:
        user = await users.setup(username=req.username, password=req.password)
        token = await users.issue_token(user["id"])
    except UserError as error:
        raise HTTPException(error.status_code, error.message) from error
    return LoginResponse(token=token, user_id=user["id"], username=user["username"], is_admin=user["is_admin"])




@router.post("/login", response_model=LoginResponse)
async def login(req: LoginRequest, request: Request, users: UserMgr) -> LoginResponse:
    """Sign in and receive a session bearer.

    The password is never a bearer: it is spent here, once, for a token that
    can be revoked without changing it.
    """
    try:
        with _login_throttle.attempt(req.username, request):
            user, token = await users.login(req.username, req.password)
    except UserError as e:
        raise HTTPException(e.status_code, e.message) from e

    logger.info("login: %s", user["username"])
    return LoginResponse(
        token=token,
        user_id=user["id"],
        username=user["username"],
        is_admin=user["is_admin"],
    )


@router.post("/register", response_model=LoginResponse)
async def register(req: RegisterRequest, users: UserMgr) -> LoginResponse:
    """Create an account against an invite code, and sign it in.

    Signed in on success because the alternative is asking someone to type the
    password they just chose, which teaches nothing and only loses people.
    """
    try:
        user = await users.register(
            invite_code=req.invite_code,
            username=req.username,
            password=req.password,
        )
        token = await users.issue_token(user["id"])
    except UserError as e:
        raise HTTPException(e.status_code, e.message) from e

    logger.info("registered: %s", user["username"])
    return LoginResponse(
        token=token,
        user_id=user["id"],
        username=user["username"],
        is_admin=user["is_admin"],
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(users: UserMgr, authentication: HeaderAccount) -> None:
    """Revoke the bearer this request came with — this device only."""
    await users.revoke_token_hash(authentication.token_hash)


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    req: PasswordChangeRequest, request: Request, users: UserMgr, authentication: HeaderAccount,
) -> None:
    """Change your own password, which signs your other devices out.

    The current password is required even though the request is already
    authenticated: a bearer left behind on a shared machine must not be enough
    to take the account over.
    """
    try:
        with _login_throttle.attempt(authentication.user["username"], request):
            verified_user = await users.authenticate(authentication.user["username"], req.current_password)
    except UserError as e:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Current password is wrong"
        ) from e

    try:
        await users.change_own_password(
            verified_user, req.new_password, keep_token_hash=authentication.token_hash,
        )
    except UserError as e:
        raise HTTPException(e.status_code, e.message) from e


@router.get("/identity", response_model=IdentityResponse)
async def identity(
    users: UserMgr,
    user_id: HeaderAccountId = None,
) -> IdentityResponse:
    """The current account's sidebar label."""
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")

    user = await users.db.get_user(user_id)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    return IdentityResponse(
        label=user["username"], user_id=user["id"], is_admin=user["is_admin"]
    )


@router.get("/workspace", response_model=WorkspaceInfo)
async def workspace(
    users: UserMgr, user_id: HeaderAccountId = None,
) -> WorkspaceInfo:
    """Where this account may work.

    The UI needs it to explain a refusal: "that path is outside your workspace"
    is only actionable if you can see what the workspace *is* and what else has
    been opened up.
    """
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    row = await users.db.get_user(user_id)
    return workspace_info(user_id, (row or {}).get("extra_roots"))


@router.post("/users/{user_id}/workspace-edits", response_model=WorkspaceEditReceipt)
async def open_workspace_edit(user_id: str, req: WorkspaceFlowRequest, users: UserMgr,
                              authentication: HeaderAdmin) -> WorkspaceEditReceipt:
    try:
        return await users.workspace_edits.open(authentication.user["id"], authentication.token_hash, user_id, req.flow_id)
    except UserError as error:
        raise HTTPException(error.status_code, error.message) from error


@router.post("/users/{user_id}/workspace-edits/confirm", response_model=WorkspaceEditReceipt)
async def confirm_workspace_edit(user_id: str, req: WorkspaceSequenceRequest, users: UserMgr,
                                 authentication: HeaderAdmin) -> WorkspaceEditReceipt:
    try:
        return await users.workspace_edits.confirm(authentication.user["id"], authentication.token_hash, user_id,
                                                   req.flow_id, req.service_generation, req.sequence)
    except UserError as error:
        raise HTTPException(error.status_code, error.message) from error


@router.put("/users/{user_id}/extra-roots", response_model=WorkspaceInfo)
async def set_extra_roots(
    user_id: str,
    req: ExtraRootsRequest,
    users: UserMgr,
    authentication: HeaderAdmin,
) -> WorkspaceInfo:
    """Open a path outside an account's workspace to it, or close one.

    The operator's, not the account holder's, and deliberately: an extra root
    is a hole in the confinement, so an account that could punch its own would
    make the confinement advisory. On an install with one person that is the
    same person — which is the point of the affordance (§6), not a hole in it.

    The list is replaced whole, and every entry is vetted by `normalise_root`;
    what is stored is the resolved path, so a symlink cannot change what an
    approved root means afterwards.
    """
    try:
        return await users.workspace_edits.replace(authentication.user["id"], authentication.token_hash, user_id,
                                                   req.flow_id, req.service_generation, req.sequence, req.extra_roots)
    except UserError as error:
        raise HTTPException(error.status_code, error.message) from error


# ---------------------------------------------------------------------------
# Admin: who may join, and who may stay
# ---------------------------------------------------------------------------


@router.post("/invites", response_model=InviteInfo)
async def create_invite(
    req: InviteCreateRequest, users: UserMgr, admin: HeaderAdmin
) -> InviteInfo:
    try:
        invite = await users.create_invite(
            created_by=admin.user["id"], max_uses=req.max_uses, ttl_days=req.ttl_days
        )
    except UserError as e:
        raise HTTPException(e.status_code, e.message) from e
    return InviteInfo(**invite)


@router.get("/invites", response_model=list[InviteInfo])
async def list_invites(users: UserMgr, _admin: AdminUser) -> list[InviteInfo]:
    return [InviteInfo(**row) for row in await users.db.list_invites()]


@router.delete("/invites/{code}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invite(code: str, users: UserMgr, _admin: HeaderAdmin) -> None:
    await users.db.revoke_invite(code, at=datetime.now(UTC).isoformat())


@router.get("/users", response_model=list[UserInfo])
async def list_users(users: UserMgr, _admin: AdminUser) -> list[UserInfo]:
    return [UserInfo(**row) for row in await users.db.list_users()]


@router.post("/users/{user_id}/disabled", response_model=UserInfo)
async def set_user_disabled(
    user_id: str, req: UserDisabledRequest, users: UserMgr, admin: HeaderAdmin
) -> UserInfo:
    """Disable or restore an account.

    An admin cannot disable themselves: the one way to end up with a site
    nobody can administer is to allow it.
    """
    if user_id == admin.user["id"]:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "You cannot disable your own account"
        )
    try:
        await users.set_disabled(user_id, req.disabled)
    except UserError as e:
        raise HTTPException(e.status_code, e.message) from e
    row = await users.db.get_user(user_id)
    assert row is not None
    return UserInfo(**row)
