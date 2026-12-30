"""The persistence layer.

`Database` was a single 2,600-line class with 94 methods covering ten
unrelated subjects — sessions, agents, schedules, credentials, connectors,
background tasks, applications, notifiers, and its own
connection lifecycle. It is now one file per subject
(docs/post-mortems/2026-09-25-polish-pass.md).

**Composition, not decomposition of the interface.** `Database` still presents
every method as one object, so not a single call site changed — `db.save_session`
is still `db.save_session`. A repository-object split (`db.sessions.save(...)`)
would have touched 200+ call sites to buy the same file-level separation, and
churn on that scale is where regressions come from.

Each mixin inherits `DatabaseBase` rather than declaring the attributes it
borrows, so the type checker knows exactly what a mixin may touch and a typo
is an error rather than an AttributeError at runtime.
"""

from __future__ import annotations

from collections.abc import Callable
from threading import Event
from typing import Any

from ..application_resources import ApplicationDataRecord
from ..credential_use import CredentialUse
from .agents import AgentsMixin
from .applications import ApplicationsMixin
from .base import DatabaseBase
from .bg_tasks import BgTasksMixin
from .client_submissions import ClientSubmissionsMixin
from .connectors import ConnectorsMixin
from .credentials import CredentialsMixin, QuotaAccess
from .notifiers import NotifiersMixin
from .schedules import SchedulesMixin
from .sessions import SessionsMixin
from .transaction import Transaction
from .users import UsersMixin, active_token_user
from .wiki_jobs import WikiJobsMixin


class Database(
    ClientSubmissionsMixin,
    SessionsMixin,
    AgentsMixin,
    SchedulesMixin,
    CredentialsMixin,
    ConnectorsMixin,
    BgTasksMixin,
    ApplicationsMixin,
    NotifiersMixin,
    UsersMixin,
    WikiJobsMixin,
    DatabaseBase,
):
    """SQLite persistence (aiosqlite, WAL, FK cascade).

    The mixins are listed in the order a reader is likely to want them, and
    `DatabaseBase` last so it sits at the end of the MRO — every mixin already
    inherits it, so this only fixes the order, it does not add a base.
    """

    async def quota_credentials(self, user_id: str, token_hash: str) -> QuotaAccess | None:
        """Subscribe under the DB lock so file I/O needs no trailing SQL wait."""
        async with self.transaction(write=False) as tx:
            bearer = await self._get_token_user(tx, token_hash)
            user = active_token_user(bearer)
            if bearer is None or user is None or user["id"] != user_id:
                return None
            rows = await tx.fetch_all(
                f"SELECT {self._CREDENTIAL_COLS} FROM backend_credentials c "
                "LEFT JOIN credential_secrets s ON s.credential_id = c.id "
                "WHERE c.user_id = ? AND c.backend = 'codex' AND c.status = 'active' "
                "AND c.needs_reconnect = 0 ORDER BY c.created_at, c.id", (user_id,),
            )
            access = QuotaAccess(user_id, token_hash, bearer["expires_at"])
            access.rows = [self._row_to_credential(row) for row in rows]
            access.changed = {row["id"]: Event() for row in access.rows}
            self.account_access.add(access)
        return access if access.current() else None

    async def get_viewer_account(self, token_hash: str) -> tuple[dict[str, Any], tuple[ApplicationDataRecord, ...]] | None:
        """Read account viewer grants and application addresses in the bearer snapshot."""
        async with self.transaction(write=False) as tx:
            bearer = await self._get_token_user(tx, token_hash)
            user = active_token_user(bearer)
            if user is None:
                return None
            addresses = await tx.fetch_all(
                "SELECT app_dir, deletion IS NOT NULL FROM applications WHERE user_id = ? ORDER BY created_at, id",
                (user["id"],),
            )
        if active_token_user(bearer) is None:
            return None
        return user, tuple(ApplicationDataRecord(app_dir, bool(deleting)) for app_dir, deleting in addresses)

    async def get_viewer_run_user(
        self, user_id: str, credential_id: str | None, backend: str, *, token_hash: str | None,
        credential_use: CredentialUse | None,
    ) -> dict[str, Any] | None:
        """Read viewer grants and captured model authority in one committed view.

        Without a bearer digest, the caller must separately verify the runtime lease.
        """
        async with self.transaction(write=False) as tx:
            grant = await self.viewer_run_grant_in(tx, user_id, token_hash)
            if grant() is not None:
                await self._require_active_credential(tx, user_id, credential_id, backend, use=credential_use)
        return grant()

    async def viewer_run_grant_in(
        self, tx: Transaction, user_id: str, token_hash: str | None,
    ) -> Callable[[], dict[str, Any] | None]:
        """Keep the transaction's account snapshot, checking expiry at use."""
        bearer = await self._get_token_user(tx, token_hash) if token_hash is not None else None
        owner = await self._get_user(tx, user_id) if token_hash is None else None

        def current() -> dict[str, Any] | None:
            user = owner if token_hash is None else active_token_user(bearer)
            return user if user and user["id"] == user_id and not user["disabled_at"] else None

        return current


__all__ = ["Database", "DatabaseBase"]
