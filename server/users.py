"""Accounts: passwords, bearers, invites — the rules, in one place.

`server/db/users.py` stores rows; this decides what a row is allowed to be.
Everything policy-shaped lives here so there is exactly one answer to "is this
password good enough", "is this bearer still valid", "may this code be used",
rather than one answer per call site (multi-tenancy.md §3).

Two choices worth stating, because both are load-bearing and neither is
obvious:

**scrypt from the standard library**, not argon2id. argon2id would be the
textbook pick, and it would add a dependency for a difference that does not
matter at this scale: scrypt is memory-hard, `hashlib` has it, and the stored
format carries its own parameters so the cost can be raised later without
invalidating a single existing password. A dependency that has to be installed,
pinned, audited and kept current is not free, and this is the kind of place
where "already in the standard library" wins.

**Only the digest of a bearer is stored.** The token is 256 bits of
`secrets.token_urlsafe`, so a plain SHA-256 is enough — there is no dictionary
to attack, which is what a slow KDF defends against. What it buys is that
reading the table hands over nothing usable, and under this version's isolation
model (§2) that table is readable by anyone who can run an agent.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

import anyio.to_thread

from .aio import complete_cleanup
from .crypto import new_dek, unwrap_dek, unwrap_dek_async, wrap_dek
from .db.users import active_token_user
from .db.users import owner_is_available as _owner_is_available
from .expiry import is_expired

if TYPE_CHECKING:
    from .database import Database
    from .db.transaction import Transaction

# scrypt cost. ~17 MB and tens of milliseconds per attempt — enough to make
# offline guessing expensive, little enough that a login feels instant.
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_DKLEN = 32

# Four scrypt operations use about 68 MB. Admission stays cancellable; after
# admission the slot belongs to the computation until its worker finishes.
_PASSWORD_CAPACITY = anyio.CapacityLimiter(4)
# Only this helper borrows these worker tokens, so the default AnyIO pool
# cannot add a second, cancellation-shielded queue after admission.
_PASSWORD_WORKERS = anyio.CapacityLimiter(4)


async def _password_work[T](function: Callable[..., T], *args: Any) -> T:
    async with _PASSWORD_CAPACITY:
        result = await complete_cleanup(anyio.to_thread.run_sync(
            function, *args, limiter=_PASSWORD_WORKERS,
        ))
        # AnyIO cancellation may have stayed pending inside the shield. Do not
        # spend a cancelled computation's result in an account transaction.
        await anyio.lowlevel.checkpoint_if_cancelled()
        return result

# A signed-in browser holds this in localStorage and is not asked to log in
# again until it lapses. Thirty days is the "remember me" window: long enough
# that day-to-day use never sees the login screen, finite so a forgotten
# session does not live for ever. Changing a password or disabling the account
# still revokes every session at once (set_password / set_disabled), so the
# window is not a way around either.
SESSION_TTL = timedelta(days=30)
TOKEN_TOUCH_INTERVAL_SECONDS = 60

_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{2,31}$")
MIN_PASSWORD_LENGTH = 8

# Names that would collide with a route segment or read as someone official.
_RESERVED_USERNAMES = frozenset(
    {"admin", "root", "octopus", "api", "apps", "mcp", "ws", "health", "system"}
)


class UserError(Exception):
    """A rejected account operation, with the status the route should send.

    The manager decides what went wrong and how bad it is; the router translates.
    """

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """`scrypt$n$r$p$salt$hash`, self-describing so the cost can move later."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_DKLEN,
    )
    b64 = lambda raw: base64.b64encode(raw).decode("ascii")  # noqa: E731
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time, and False rather than an exception on a malformed hash —
    a corrupt row must fail the login, not 500 the route."""
    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt_b64),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(base64.b64decode(hash_b64)),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, base64.b64decode(hash_b64))


# A hash of nothing in particular, used to spend the same time on a username
# that does not exist as on one that does (see `authenticate`).
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


# ---------------------------------------------------------------------------
# Bearers
# ---------------------------------------------------------------------------


type TokenActivity = bool | Literal["admin"]


def records_activity(touch: TokenActivity, user: dict[str, Any] | None) -> bool:
    """A denied administrative write must not renew a member's activity."""
    return touch is True or (touch == "admin" and user is not None and bool(user["is_admin"]))


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _require_valid_invite(invite: dict[str, Any] | None) -> None:
    if invite is None or invite["revoked_at"] is not None:
        raise UserError("That invite code is not valid", status_code=403)
    if is_expired(invite["expires_at"]):
        raise UserError("That invite code has expired", status_code=403)
    if invite["used_count"] >= invite["max_uses"]:
        raise UserError("That invite code has been used", status_code=403)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def normalize_username(raw: str) -> str:
    return (raw or "").strip().lower()


def validate_username(raw: str) -> str:
    name = normalize_username(raw)
    if not _USERNAME_RE.match(name):
        raise UserError(
            "A username is 3–32 characters, starts with a letter, and uses "
            "only lowercase letters, digits, - and _"
        )
    if name in _RESERVED_USERNAMES:
        raise UserError(f"'{name}' is reserved")
    return name


def validate_password(password: str, *, username: str = "") -> None:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise UserError(
            f"A password needs at least {MIN_PASSWORD_LENGTH} characters"
        )
    if username and password.strip().lower() == username.strip().lower():
        raise UserError("A password cannot be the username")


# ---------------------------------------------------------------------------
# The manager
# ---------------------------------------------------------------------------


async def owner_is_available(db: Database, user_id: str | None) -> bool:
    """Current account authority shared with runtime capabilities."""
    async with db.transaction(write=False) as tx:
        return await _owner_is_available(tx, user_id)


class UserManager:
    """Accounts against a `Database`. Constructed per app, like AgentManager."""

    def __init__(self, db: Any, *, previous_writers_retired: bool = False) -> None:
        from .workspace_edits import WorkspaceEdits

        self.db = db
        self.workspace_edits = WorkspaceEdits(db, previous_writers_retired=previous_writers_retired)

    # -- accounts -----------------------------------------------------------

    def prepare_user(
        self, *, username: str, password: str, is_admin: bool
    ) -> dict[str, Any]:
        """Validate and prepare the hash and durable wrapped key before SQL."""
        name = validate_username(username)
        validate_password(password, username=name)
        return {
            "user_id": uuid.uuid4().hex[:12], "username": name,
            "password_hash": hash_password(password), "created_at": _now(),
            "is_admin": is_admin, "dek_wrapped": wrap_dek(new_dek()),
        }

    async def _insert(self, prepared: dict[str, Any]) -> dict[str, Any]:
        try:
            user = await self.db.create_user(**prepared)
        except sqlite3.IntegrityError as error:
            # Another creator can claim the name after either entry point's precheck.
            if (
                getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
                and str(error) == "UNIQUE constraint failed: users.username"
            ):
                raise UserError("That username is taken", status_code=409) from error
            raise
        await self._ensure_directories(user["id"])
        return user

    async def _ensure_directories(self, user_id: str) -> None:
        from .agent_memory import ensure_agent_dirs
        from .workspace import paths_for

        paths_for(user_id).ensure()
        for agent_id in await self.db.list_account_agent_ids(user_id):
            ensure_agent_dirs(agent_id, user_id)

    async def setup(self, *, username: str, password: str) -> dict[str, Any]:
        """One first account; the write transaction arbitrates across connections."""
        async def require_empty(tx: Transaction) -> None:
            if await tx.fetch_one("SELECT 1 FROM users LIMIT 1") is not None:
                raise UserError("This installation already has an account", status_code=409)
            if await self.db._has_setup_data(tx):
                raise UserError("Setup requires an empty installation; retained business data needs operator verification", status_code=409)
            self._require_empty_setup_files()

        # Reject retained inputs before preparing a key, then recheck under the
        # write transaction that decides which competing first account wins.
        async with self.db.transaction(write=False) as tx:
            await require_empty(tx)
        prepared = await _password_work(partial(
            self.prepare_user, username=username, password=password, is_admin=True,
        ))
        async with self.db.transaction(write=True) as tx:
            await require_empty(tx)
            user = await self.db._create_account(tx, **prepared)
        await self._ensure_directories(user["id"])
        return user

    @staticmethod
    def _require_empty_setup_files() -> None:
        from .account_baseline import (
            RetainedLegacyInstallation,
            require_empty_account_resources,
        )
        from .config import settings

        try:
            require_empty_account_resources(settings)
        except RetainedLegacyInstallation as error:
            raise UserError("Setup requires empty account resources; retained files need operator verification", status_code=409) from error
        except OSError as error:
            raise UserError("Setup resources are unavailable; retained files need operator verification", status_code=503) from error

    async def create_user(
        self, *, username: str, password: str, is_admin: bool = False
    ) -> dict[str, Any]:
        prepared = await _password_work(partial(
            self.prepare_user, username=username, password=password, is_admin=is_admin,
        ))
        if await self.db.get_user_by_username(prepared["username"]) is not None:
            raise UserError("That username is taken", status_code=409)
        return await self._insert(prepared)

    def data_key(self, user: dict[str, Any], *, key: str | None = None) -> str:
        """The key this user's secrets are encrypted with.

        Unwrapped on demand rather than held: the master key is already in
        memory, so caching the plaintext DEK would only widen what a heap dump
        gives away. New ciphertexts use fast HKDF-SHA256 (`v2:`); legacy
        PBKDF2 blobs unwrap in a worker thread via `unwrap_dek_async`.
        A caller holding a SQL transaction supplies its captured master key.
        """
        wrapped = user.get("dek_wrapped")
        if not wrapped:
            raise UserError(
                f"user {user.get('username')!r} has no data key", status_code=500
            )
        return unwrap_dek(wrapped, key=key)

    async def data_key_for(self, user_id: str | None) -> str:
        """Resolve the owning account's stable DEK; never an installation proof."""
        if user_id is None:
            raise UserError("A current account is required for stored secrets", status_code=401)
        user = await self.db.get_user(user_id)
        if user is None:
            raise UserError("no such account", status_code=404)
        wrapped = user.get("dek_wrapped")
        if not wrapped:
            raise UserError(
                f"user {user.get('username')!r} has no data key", status_code=500
            )
        return await unwrap_dek_async(wrapped)

    async def authenticate(self, username: str, password: str) -> dict[str, Any]:
        """The user, or `UserError(401)` — never which half was wrong.

        An unknown username still pays for a hash. Without that, "no such user"
        returns in a millisecond while a wrong password takes fifty, and the
        login route becomes a way to enumerate who has an account here.
        """
        user = await self.db.get_user_by_username(normalize_username(username))
        if user is None:
            await _password_work(verify_password, password, _DUMMY_HASH)
            raise UserError("Wrong username or password", status_code=401)
        if not await _password_work(verify_password, password, user["password_hash"]):
            raise UserError("Wrong username or password", status_code=401)
        if user["disabled_at"]:
            raise UserError("This account is disabled", status_code=403)
        from .workspace import paths_for

        # Complete directory provisioning after a committed account creation.
        # Agent memory keeps its existing first-use/recovery owner.
        paths_for(user["id"]).ensure()
        return user

    async def login(self, username: str, password: str) -> tuple[dict[str, Any], str]:
        """Verify outside the write transaction, then commit that exact proof."""
        user = await self.authenticate(username, password)
        token = new_token()
        issued = await self.db.store_login_token(
            user_id=user["id"], password_hash=user["password_hash"],
            token_hash=token_digest(token), created_at=_now(),
            expires_at=(datetime.now(UTC) + SESSION_TTL).isoformat(),
        )
        if not issued:
            raise UserError("Wrong username or password", status_code=401)
        return user, token

    async def set_password(
        self, user_id: str, password: str, *, keep_token_hash: str | None = None
    ) -> int:
        """Change a password and sign the other devices out.

        Returns how many bearers were revoked. `keep_token_hash` spares the one
        making the request, so changing your password does not log you out of
        the tab you changed it in — while a stolen session elsewhere dies,
        which is usually the reason someone is changing it.
        """
        user = await self.db.get_user(user_id)
        if user is None:
            raise UserError("No such user", status_code=404)
        validate_password(password, username=user["username"])
        password_hash = await _password_work(hash_password, password)
        revoked = await self.db.change_password(
            user_id, password_hash, at=_now(), keep=keep_token_hash
        )
        if revoked is None:
            raise UserError("No such user", status_code=404)
        return revoked

    async def change_own_password(
        self, verified_user: dict[str, Any], password: str, *, keep_token_hash: str | None = None,
    ) -> int:
        """Spend the exact entry password proof while the account is available.

        Later bearer revocation does not withdraw an admitted request. The
        exclusion below only spares a bearer; it never clears a revocation.
        """
        validate_password(password, username=verified_user["username"])
        password_hash = await _password_work(hash_password, password)
        revoked = await self.db.change_password(
            verified_user["id"], password_hash, at=_now(), keep=keep_token_hash,
            expected_password_hash=verified_user["password_hash"],
        )
        if revoked is None:
            raise UserError("Password proof is no longer current or account is unavailable", status_code=409)
        return revoked

    async def set_disabled(self, user_id: str, disabled: bool) -> None:
        if not await self.db.set_user_disabled(user_id, at=_now() if disabled else None):
            raise UserError("No such user", status_code=404)

    # -- bearers ------------------------------------------------------------

    async def issue_token(
        self, user_id: str, *, kind: str = "session", label: str | None = None
    ) -> str:
        """Mint a bearer and return it. This is the only moment it exists in
        readable form — the row keeps a digest."""
        if kind not in ("session", "pat"):
            raise UserError(f"Unknown token kind: {kind}")
        token = new_token()
        expires = (
            (datetime.now(UTC) + SESSION_TTL).isoformat() if kind == "session" else None
        )
        issued = await self.db.store_token(
            token_hash=token_digest(token),
            user_id=user_id,
            kind=kind,
            created_at=_now(),
            expires_at=expires,
            label=label,
        )
        if not issued:
            raise UserError("This account is unavailable", status_code=403)
        return token

    async def resolve_token(self, token: str, *, touch: TokenActivity = True) -> dict[str, Any] | None:
        """The user this bearer belongs to, or None.

        None covers every way a bearer can be no good — unknown, revoked,
        expired, or belonging to a disabled account — because a caller that
        distinguished them would be telling an attacker which.
        """
        if not token:
            return None
        digest = token_digest(token)
        row = await self.db.get_token_user(digest)
        user = active_token_user(row)
        if user is None:
            return None
        if records_activity(touch, user):
            now = datetime.now(UTC)
            cutoff = now - timedelta(seconds=TOKEN_TOUCH_INTERVAL_SECONDS)
            last_seen_raw = row.get("last_seen_at") if row is not None else None
            fresh = False
            if isinstance(last_seen_raw, str):
                try:
                    last_seen = datetime.fromisoformat(last_seen_raw)
                    if last_seen.tzinfo is None:
                        last_seen = last_seen.replace(tzinfo=UTC)
                    fresh = cutoff < last_seen <= now
                except ValueError:
                    fresh = False
            if not fresh:
                await self.db.touch_token(digest, at=now.isoformat(), if_older_than=cutoff.isoformat())
        return user

    async def resolve_socket_access(self, token: str, session_id: str | None) -> tuple[dict[str, Any] | None, str | None]:
        """Current account and frame owner from one committed read, without activity writes."""
        row = await self.db.get_token_user(token_digest(token), session_id=session_id) if token else None
        return active_token_user(row), row["session_owner"] if row is not None else None

    async def record_token_activity(self, token: str) -> None:
        """Activity bookkeeping, after the caller has validated its bearer."""
        await self.db.touch_token(token_digest(token), at=_now())

    async def revoke_token(self, token: str) -> None:
        await self.revoke_token_hash(token_digest(token))

    async def revoke_token_hash(self, token_hash: str) -> None:
        """Revoke the credential captured by account authentication."""
        await self.db.revoke_token(token_hash, at=_now())

    # -- invites ------------------------------------------------------------

    async def create_invite(
        self, *, created_by: str | None, max_uses: int = 1, ttl_days: int | None = 14
    ) -> dict[str, Any]:
        if type(max_uses) is not int or not 1 <= max_uses < 2**63:
            raise UserError("Invite uses must be a positive signed 64-bit integer")
        if ttl_days is not None and (type(ttl_days) is not int or ttl_days < 0):
            raise UserError("Invite lifetime must be a nonnegative number of whole days")
        try:
            expires = (datetime.now(UTC) + timedelta(days=ttl_days)).isoformat() if ttl_days else None
        except OverflowError:
            raise UserError("Invite expiry is outside the supported date range") from None
        return await self.db.create_invite(
            code=secrets.token_urlsafe(9),
            created_by=created_by,
            created_at=_now(),
            expires_at=expires,
            max_uses=max_uses,
        )

    async def register(
        self, *, invite_code: str, username: str, password: str
    ) -> dict[str, Any]:
        """Create a subsequent account against an invite, or raise.

        The code is checked before the name is validated so a wrong code cannot
        be used to probe which usernames are taken. A fresh check under the
        write transaction decides whether to consume a use. The claim commits
        before account creation, so a failure after the claim costs a use.
        """
        if not await self.db.count_users():
            raise UserError("Complete first-account setup before registering", status_code=409)
        code = (invite_code or "").strip()
        _require_valid_invite(await self.db.get_invite(code))

        prepared = await _password_work(partial(
            self.prepare_user, username=username, password=password, is_admin=False,
        ))
        if await self.db.get_user_by_username(prepared["username"]) is not None:
            raise UserError("That username is taken", status_code=409)

        async with self.db.transaction(write=True) as tx:
            if not await self.db._claim_invite(tx, code):
                _require_valid_invite(await self.db._get_invite(tx, code))
                # The row stayed stable under the write lock. Only the clock
                # could make the later explanation see a usable invite.
                raise UserError("That invite code has expired", status_code=403)
        return await self._insert(prepared)
