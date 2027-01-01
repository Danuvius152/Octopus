"""Backend credentials and their split-out secrets.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from threading import Event
from typing import Any, Literal

from ..credential_use import CredentialUse
from .base import AccountAccess, DatabaseBase
from .transaction import Transaction
from .users import owner_is_available


class CredentialOwnerUnavailable(ValueError):
    """The original deletion was refused before changing a binding."""


@dataclass(eq=False, repr=False)
class QuotaAccess(AccountAccess):
    """Observe the selected publications only until their file read returns."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    changed: dict[str, Event] = field(default_factory=dict)


class CredentialsMixin(DatabaseBase):

    def quota_readers(self, credential_id: str) -> list[Event]:
        return [access.changed[credential_id] for access in tuple(self.account_access)
                if isinstance(access, QuotaAccess) and credential_id in access.changed]

    async def require_run_authority(self, user_id: str | None, credential_id: str | None, backend: str) -> None:
        """Check the account and captured credential in one committed view."""
        async with self.transaction(write=False) as tx:
            await self.require_run_authority_in(tx, user_id, credential_id, backend)

    async def require_run_authority_in(
        self, tx: Transaction, user_id: str | None, credential_id: str | None, backend: str,
        *, use: CredentialUse | None = None,
    ) -> None:
        if not await owner_is_available(tx, user_id):
            from ..credential_bindings import CredentialBindingError

            raise CredentialBindingError("Account is unavailable")
        await self._require_active_credential(tx, user_id, credential_id, backend, use=use)

    async def _require_active_credential(
        self, tx: Transaction, user_id: str | None, credential_id: str | None, backend: str,
        *, use: CredentialUse | None = None,
    ) -> None:
        if credential_id is not None:
            from ..credential_bindings import (
                CredentialBindingError,
                CredentialReconnectRequired,
                require_storable_credential,
            )

            require_storable_credential(backend)
        if credential_id:
            credential = await self._get_credential(tx, credential_id, user_id)
            if credential is None or credential.get("user_id") != user_id or credential["backend"] != backend:
                raise CredentialBindingError("Credential is unavailable. Choose an active credential before sending new work.")
            if credential.get("needs_reconnect"):
                raise CredentialReconnectRequired(
                    "Credential is unavailable. Reconnect it or choose an active credential before sending new work."
                )
            if credential.get("status") != "active":
                raise CredentialBindingError("Credential is unavailable. Choose an active credential before sending new work.")
            if use is not None and (not credential["secret_encrypted"] or CredentialUse.from_row(credential) != use):
                raise ValueError("Credential changed. Try the conversation search again.")

    def _row_to_credential(self, row: sqlite3.Row) -> dict[str, Any]:
        record = self._CREDENTIAL_COLS.read(row)
        record.update(status=record["status"] or "active", needs_reconnect=bool(record["needs_reconnect"]))
        return record

    async def save_credential(
        self,
        credential_id: str,
        backend: str,
        label: str,
        auth_type: str,
        secret_encrypted: str,
        created_at: str,
        user_id: str | None = None,
        token_expires_at: str | None = None,
        require_available_owner: bool = False,
    ) -> None:
        async with self.transaction(write=True) as tx:
            if require_available_owner and not await owner_is_available(tx, user_id):
                raise ValueError("Account is unavailable")
            await self._save_credential(tx, credential_id, backend, label, auth_type, secret_encrypted,
                                        created_at, user_id, token_expires_at)

    async def _save_credential(
        self, tx: Transaction, credential_id: str, backend: str, label: str, auth_type: str,
        secret_encrypted: str, created_at: str, user_id: str | None, token_expires_at: str | None = None,
    ) -> None:
        from ..credential_bindings import require_storable_credential

        require_storable_credential(backend)
        await tx.execute(
            "INSERT INTO backend_credentials "
            "(id, backend, label, auth_type, created_at, "
            " status, needs_reconnect, user_id, token_expires_at) "
            "VALUES (?, ?, ?, ?, ?, 'active', 0, ?, ?)",
            (
                credential_id,
                backend,
                label,
                auth_type,
                created_at,
                user_id,
                token_expires_at,
            ),
        )
        await tx.execute(
            "INSERT OR REPLACE INTO credential_secrets "
            "(credential_id, secret_encrypted) VALUES (?, ?)",
            (credential_id, secret_encrypted),
        )

    async def load_credentials(
        self, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Every sign-in, or only one account's (multi-tenancy.md §5).

        `user_id=None` is "no scoping asked for" — the scheduler resolving a
        credential for somebody's fire, and the pre-accounts install.
        """
        async with self.transaction(write=False) as tx:
            sql = (
                f"SELECT {self._CREDENTIAL_COLS} FROM backend_credentials c "
                "LEFT JOIN credential_secrets s ON s.credential_id = c.id"
            )
            params: list[Any] = []
            if user_id is not None:
                sql += " WHERE c.user_id = ?"
                params.append(user_id)
            cursor = await tx.execute(sql + " ORDER BY c.created_at", params)
            rows = await cursor.fetchall()
            return [self._row_to_credential(row) for row in rows]

    async def get_credential(
        self, credential_id: str, user_id: str | None = None
    ) -> dict[str, Any] | None:
        """One sign-in — `None` for "belongs to someone else" as much as for
        "does not exist", which a caller must not be able to tell apart."""
        async with self.transaction(write=False) as tx:
            return await self._get_credential(tx, credential_id, user_id)

    async def _get_credential(
        self, tx: Transaction, credential_id: str, user_id: str | None = None
    ) -> dict[str, Any] | None:
        sql = (
            f"SELECT {self._CREDENTIAL_COLS} FROM backend_credentials c "
            "LEFT JOIN credential_secrets s ON s.credential_id = c.id "
            "WHERE c.id = ?"
        )
        params: list[Any] = [credential_id]
        if user_id is not None:
            sql += " AND c.user_id = ?"
            params.append(user_id)
        cursor = await tx.execute(sql, params)
        row = await cursor.fetchone()
        if row is None:
            return None
        return self._row_to_credential(row)

    async def reauthorize_credential(
        self, credential_id: str, *, user_id: str | None, backend: str,
        **fields: Any,
    ) -> dict[str, Any] | None:
        """Check the target and replace its secret under the same write owner.

        OAuth exchange happens outside storage. Deletion or account adoption
        during that await must not turn a validated target into an unscoped
        write. None here names the install owner, not an unfiltered query.
        """
        from ..credential_bindings import require_storable_credential

        require_storable_credential(backend)
        async with self.transaction(write=True) as tx:
            if not await owner_is_available(tx, user_id):
                return None
            existing = await self._get_credential(tx, credential_id, user_id)
            if (existing is None or existing["user_id"] != user_id
                    or existing["backend"] != backend):
                return None
            await self._update_credential(tx, credential_id, **fields)
            return await self._get_credential(tx, credential_id, user_id)

    async def update_credential(self, credential_id: str, **fields: Any) -> None:
        async with self.transaction(write=True) as tx:
            return await self._update_credential(tx, credential_id, **fields)

    async def commit_credential_refresh(self, captured: dict[str, Any], **fields: Any) -> bool:
        """A provider result may only change the still-authorized secret it used."""
        async with self.transaction(write=True) as tx:
            current = await self._get_credential(tx, captured["id"], captured["user_id"])
            identity = ("id", "user_id", "backend", "auth_type", "secret_encrypted", "status", "needs_reconnect")
            if (current is None or any(current[key] != captured[key] for key in identity)
                    or current["status"] != "active" or current["needs_reconnect"]
                    or not await owner_is_available(tx, captured["user_id"])):
                return False
            await self._update_credential(tx, captured["id"], **fields)
            return True

    async def reject_credential_use(self, use: CredentialUse) -> Literal["applied", "obsolete", "gone"]:
        """Only the adopted material can invalidate this account's current login."""
        async with self.transaction(write=True) as tx:
            current = await self._get_credential(tx, use.credential_id, use.user_id)
            if (current is None or current["user_id"] != use.user_id
                    or not await owner_is_available(tx, use.user_id)):
                return "gone"
            if CredentialUse.from_row(current) != use:
                return "obsolete"
            await self._update_credential(tx, use.credential_id,
                status="needs_reconnect", needs_reconnect=True,
                last_refresh_error_code="invalid_credentials")
            return "applied"

    async def _update_credential(self, tx: Transaction, credential_id: str, **fields: Any) -> None:
        meta_allowed = {
            "auth_type",
            "label",
            "status",
            "token_expires_at",
            "needs_reconnect",
            "last_refresh_error_code",
        }
        # Nullable columns need to be writable to NULL (e.g. clearing a
        # stale `last_refresh_error_code` after a successful refresh).
        # Callers that want to leave a column alone should just not pass it.
        nullable_meta = {"token_expires_at", "last_refresh_error_code"}
        meta_updates = {
            k: v
            for k, v in fields.items()
            if k in meta_allowed and (v is not None or k in nullable_meta)
        }
        if "needs_reconnect" in meta_updates and meta_updates["needs_reconnect"] is not None:
            meta_updates["needs_reconnect"] = int(bool(meta_updates["needs_reconnect"]))

        secret_value = fields.get("secret_encrypted")
        if secret_value is not None or meta_updates.keys() & {"status", "auth_type", "needs_reconnect"}:
            tx.revocations.update(self.quota_readers(credential_id))

        if meta_updates:
            set_clause = ", ".join(f"{k} = ?" for k in meta_updates)
            values = list(meta_updates.values()) + [credential_id]
            await tx.execute(
                f"UPDATE backend_credentials SET {set_clause} WHERE id = ?",
                values,
            )

        if secret_value is not None:
            await tx.execute(
                "INSERT OR REPLACE INTO credential_secrets "
                "(credential_id, secret_encrypted) VALUES (?, ?)",
                (credential_id, secret_value),
            )


    async def delete_credential(self, credential_id: str) -> bool:
        async with self.transaction(write=True) as tx:
            deleted, _ = await self._delete_credential(tx, credential_id)
            return deleted

    async def delete_owned_credential(
        self, credential_id: str, user_id: str | None,
    ) -> tuple[dict[str, Any], dict[str, int]] | None:
        async with self.transaction(write=True) as tx:
            if not await owner_is_available(tx, user_id):
                raise CredentialOwnerUnavailable("Account is unavailable")
            row = await self._get_credential(tx, credential_id, user_id)
            if row is None or row["user_id"] != user_id:
                return None
            _, unbound = await self._delete_credential(tx, credential_id)
            return row, unbound

    async def _delete_credential(self, tx: Transaction, credential_id: str) -> tuple[bool, dict[str, int]]:
        tx.revocations.update(self.quota_readers(credential_id))
        await tx.execute("UPDATE agents SET context_settings_revision=context_settings_revision+1 WHERE credential_id=?", (credential_id,))
        # Session bindings predate the credential FK. Clear them in the
        # deletion's transaction, so a rejected delete leaves defaults
        # intact just like the agent FK does.
        unbound = await tx.fetch_all(
            "UPDATE sessions SET credential_id=NULL, configuration_version=configuration_version+1 "
            "WHERE credential_id=? RETURNING id, configuration_version", (credential_id,),
        )
        # ON DELETE CASCADE on credential_secrets handles the secret row.
        cursor = await tx.execute(
            "DELETE FROM backend_credentials WHERE id = ?", (credential_id,)
        )
        return cursor.rowcount > 0, {session_id: version for session_id, version in unbound}
