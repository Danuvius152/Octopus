"""Resolve owned credentials; shared refresh work outlives individual waiters."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ..config import settings
from ..credential_bindings import (
    CredentialBindingError,
    CredentialReconnectRequired,
    require_storable_credential,
    validate_credential_binding,
)
from ..credential_use import CredentialUse
from ..crypto import decrypt_async, encrypt
from ..diagnostics import diagnostic_text, exception_diagnostic
from ..harness import HarnessCredential, get_harness
from ..harness.model_settings import effective_settings
from ..models import CredentialStatus
from ..oauth_errors import OAuthRefreshError, RefreshErrorCode
from ..oauth_providers import OAuthTokenSet, get_provider
from ..users import UserError, UserManager
from .base import (
    Session,
    SessionManagerBase,
    logger,
)


def _oauth_access_valid(expiry: object, minimum_lifetime: int) -> bool:
    return isinstance(expiry, (int, float)) and expiry > time.time() + minimum_lifetime


def _oauth_refresh_token(bundle: dict[str, Any]) -> str | None:
    token = bundle.get("refresh_token")
    return token if isinstance(token, str) and token else None


class CredentialsMixin(SessionManagerBase):

    async def _account_data_key(self, user_id: str | None) -> str:
        assert self.db is not None
        try:
            return await UserManager(self.db).data_key_for(user_id)
        except UserError as error:
            if error.status_code not in {404, 500}:
                raise
            raise CredentialBindingError("Account is unavailable") from None
        except ValueError:
            raise CredentialBindingError("Account is unavailable") from None

    async def read_credential_for_validation(self, cred_id: str | None, *, backend: str,
                                             user_id: str | None) -> HarnessCredential | None:
        """Replay sizing only needs the saved launch representation."""
        credential, _ = await self._credential_snapshot(cred_id, backend=backend, user_id=user_id)
        return credential

    async def prepare_schedule_credential(
        self, cred_id: str | None, *, backend: str, user_id: str | None,
    ) -> tuple[CredentialUse | None, Callable[[], None]]:
        """Keep only non-secret evidence through the Owner and SQLite waits."""
        credential, expiry = await self._credential_snapshot(cred_id, backend=backend, user_id=user_id)
        if credential and credential.home_dir:
            path = os.path.join(credential.home_dir, "auth.json")
            if not await asyncio.to_thread(os.path.isfile, path):
                raise CredentialBindingError("Credential has no completed login")

        def require_lifetime() -> None:
            if expiry is not None and not _oauth_access_valid(expiry, self._OAUTH_REFRESH_LEEWAY_SEC):
                raise CredentialBindingError("Credential cannot be refreshed. Reconnect it before sending new work.")

        require_lifetime()
        return credential.use if credential else None, require_lifetime

    async def _credential_snapshot(
        self, cred_id: str | None, *, backend: str, user_id: str | None,
    ) -> tuple[HarnessCredential | None, float | None]:
        """Read launch data and the expiry of an OAuth token that cannot refresh.

        This snapshot grants no execution authority. Normal input preparation
        still resolves current credentials and checks authorization at send.
        """
        if not cred_id:
            if cred_id is not None:
                require_storable_credential(backend)
            return None, None
        assert self.db is not None
        await validate_credential_binding(self.db, cred_id, backend, user_id)
        if get_harness(backend).profile.credential_style == "home_dir":
            credential = await self.resolve_credential_by_id(cred_id, backend=backend, user_id=user_id, require_auth=False)
            return credential, None
        key = await self._account_data_key(user_id)
        row = await self.db.get_credential(cred_id, user_id)
        if row is None or row["user_id"] != user_id or row["backend"] != backend:
            raise CredentialBindingError("Credential not found")
        if not isinstance(row["secret_encrypted"], str):
            raise CredentialBindingError("Credential launch data is missing. Reconnect it before sending new work.")
        expiry = None
        try:
            secret = await decrypt_async(row["secret_encrypted"], key)
            auth_type = "api_key"
            if row["auth_type"] == "oauth" and secret.startswith("{"):
                bundle = json.loads(secret)
                access_token = bundle.get("access_token") if isinstance(bundle, dict) else None
                if not isinstance(access_token, str):
                    raise ValueError("Missing stored access token")
                if _oauth_refresh_token(bundle) is None:
                    value = bundle.get("expires_at_epoch")
                    expiry = value if isinstance(value, (int, float)) else 0
                secret = access_token
                auth_type = "oauth"
        except ValueError as error:
            raise CredentialBindingError("Credential launch data could not be read. Reconnect it before continuing.") from error
        return HarnessCredential(backend=backend, auth_type=auth_type, secret=secret, use=CredentialUse.from_row(row)), expiry

    async def _resolve_credential(
        self, session: Session, agent: dict[str, Any] | None, harness
    ) -> HarnessCredential | None:
        """Look up the effective credential and resolve it for `harness`.

        The stored default source decides whether to inherit the Agent binding.
        The harness's profile
        `credential_style` picks the shape: `env_secret` decrypts the secret
        (refreshing an OAuth bundle if near expiry); `home_dir` resolves the
        CODEX_HOME directory. Returns None when nothing's attached / resolvable.
        """
        cred_id = effective_settings(session, agent)["credential_id"]
        return await self.resolve_credential_by_id(
            cred_id, backend=harness.profile.backend, context=f"session {session.id}", user_id=session.user_id,
        )

    async def resolve_credential_by_id(
        self,
        cred_id: str | None,
        *,
        backend: str,
        context: str = "",
        require_auth: bool = True,
        user_id: str | None = None,
    ) -> HarnessCredential | None:
        """Resolve an owned backend binding; an explicit invalid id never falls
        back to the host identity. Only an absent binding returns the default.

        Artifact lookup still validates owner/backend, but does not require an
        active account authentication: historical rollouts must remain cleanable.
        Execution additionally checks current authority here and at actual spawn.
        """
        if not cred_id:
            if cred_id is not None:
                require_storable_credential(backend)
            return None
        if self.db is None:
            raise CredentialBindingError("Credential not found")
        await validate_credential_binding(self.db, cred_id, backend, user_id)
        if require_auth:
            await self.db.require_run_authority(user_id, cred_id, backend)
        style = get_harness(backend).profile.credential_style
        if style == "home_dir":
            from ..codex_login import codex_home_for

            home = codex_home_for(cred_id)
            if require_auth and not os.path.exists(os.path.join(home, "auth.json")):
                raise CredentialBindingError("Credential has no completed login. Choose an active credential.")
            return HarnessCredential(backend=backend, auth_type="oauth", home_dir=home)

        if style != "env_secret":
            raise CredentialBindingError("This backend does not resolve stored secret credentials")
        if not require_auth:
            # Secret-backed (Claude): no per-credential on-disk artifact store to
            # locate, so artifact copy/cleanup needs no credential.
            return None

        if self._credential_refresh_closed:
            raise CredentialBindingError("Credential resolution is closing")
        identity = (user_id, cred_id)
        operation = self._credential_refreshes.get(identity)
        if operation is None:
            operation = asyncio.create_task(self._resolve_owned_secret(cred_id, backend, user_id))
            self._credential_refreshes[identity] = operation

            def finished(task):
                if self._credential_refreshes.get(identity) is task:
                    del self._credential_refreshes[identity]
                # All waiters may have cancelled; the owner still observes failure.
                if not task.cancelled():
                    task.exception()

            operation.add_done_callback(finished)
        resolved = await asyncio.shield(operation)
        # A concurrent rejection can also leave the shared resolution empty.
        await self.db.require_run_authority(user_id, cred_id, backend)
        if resolved is None:
            raise CredentialBindingError("Credential could not be resolved. Choose an active credential.")
        return resolved

    async def drain_credential_refreshes(self) -> None:
        self._credential_refresh_closed = True
        while self._credential_refreshes:
            await asyncio.shield(asyncio.gather(*tuple(self._credential_refreshes.values()), return_exceptions=True))

    async def _resolve_owned_secret(self, cred_id, backend, user_id):
        secret_key = await self._account_data_key(user_id)
        await self.db.require_run_authority(user_id, cred_id, backend)
        row = await self.db.get_credential(cred_id, user_id)
        if row is None or row["user_id"] != user_id or row["backend"] != backend:
            raise CredentialBindingError("Credential not found")
        return await self._resolve_secret_credential(cred_id, row, secret_key)

    async def _resolve_secret_credential(
        self, cred_id: str, row: dict[str, Any], secret_key: str, *, refresh: bool = True,
    ) -> HarnessCredential | None:
        """Read and refresh with the caller's captured account DEK."""
        if row.get("needs_reconnect"):
            logger.warning(
                "Credential %s is in needs_reconnect state (%s)",
                cred_id,
                row.get("last_refresh_error_code"),
            )
            return None
        try:
            plaintext = await decrypt_async(row["secret_encrypted"], secret_key)
        except ValueError:
            logger.warning(
                "Could not decrypt credential %s",
                cred_id,
            )
            return None

        # OAuth-token bundle (Pro/Max subscriber path): the secret is a
        # JSON blob, not a bare key. Refresh if close to expiry, then use
        # the access_token as the runtime secret.
        if row["auth_type"] == "oauth" and plaintext.startswith("{"):
            return await self._refresh_oauth_if_needed(
                credential_id=cred_id,
                backend=row["backend"],
                bundle_json=plaintext,
                secret_key=secret_key,
                captured=row,
                refresh=refresh,
            )

        # Either auth_type=api_key OR legacy auth_type=oauth where the
        # stored secret is the long-lived sk-ant- key from mint_api_key.
        # Both flow through ANTHROPIC_API_KEY at the backend.
        return HarnessCredential(
            backend=row["backend"],
            auth_type="api_key",
            secret=plaintext,
            use=CredentialUse.from_row(row),
        )

    async def _refresh_oauth_if_needed(
        self,
        *,
        credential_id: str,
        backend: str,
        bundle_json: str,
        secret_key: str,
        captured: dict[str, Any],
        refresh: bool,
    ) -> HarnessCredential | None:
        """Refresh once, conditionally commit, then resolve the current authority."""
        assert self.db is not None  # Owned refreshes drain before this binding closes.
        try:
            bundle = json.loads(bundle_json)
        except json.JSONDecodeError:
            logger.warning(
                "Credential %s: stored OAuth bundle isn't valid JSON",
                credential_id,
            )
            return None

        if not isinstance(bundle, dict):
            return None
        access_token = bundle.get("access_token")
        if not isinstance(access_token, str):
            logger.warning(
                "Credential %s: OAuth bundle missing access_token",
                credential_id,
            )
            return None

        minimum_lifetime = self._OAUTH_REFRESH_LEEWAY_SEC if refresh else 0
        if _oauth_access_valid(bundle.get("expires_at_epoch"), minimum_lifetime):
            return HarnessCredential(backend=backend, auth_type="oauth", secret=access_token,
                                     use=CredentialUse.from_row(captured))

        if not refresh:
            raise CredentialBindingError("Credential changed during refresh; try the current credential again.")

        failure: Exception | None = None
        fields: dict[str, Any] = {}
        refresh_token = _oauth_refresh_token(bundle)
        if refresh_token is None:
            failure = OAuthRefreshError("OAuth bundle has no refresh token", RefreshErrorCode.refresh_token_other, reconnect=True)
        else:
            try:
                provider = get_provider(backend)
                new_ts: OAuthTokenSet = await provider.refresh_access_token(refresh_token)
            except Exception as error:
                # Neither the waiter nor a future Run owns these old tokens.
                secrets = (settings.auth_token, access_token, refresh_token)
                logger.error("Credential %s: OAuth refresh failed\n%s", credential_id,
                             exception_diagnostic(error, secrets=secrets))
                message = diagnostic_text(str(error), secrets=secrets)
                failure = (OAuthRefreshError(message, error.code, reconnect=error.reconnect)
                           if isinstance(error, OAuthRefreshError) else RuntimeError(message))
            else:
                new_bundle = {
                    "access_token": new_ts.access_token, "refresh_token": new_ts.refresh_token,
                    "expires_at_epoch": new_ts.expires_at_epoch, "scopes": list(new_ts.scopes),
                    "token_type": new_ts.token_type,
                }
                fields = {
                    "secret_encrypted": encrypt(json.dumps(new_bundle, separators=(",", ":")), secret_key),
                    "token_expires_at": datetime.fromtimestamp(new_ts.expires_at_epoch, tz=UTC).isoformat(),
                    "needs_reconnect": False, "last_refresh_error_code": None,
                }
        if isinstance(failure, OAuthRefreshError) and failure.reconnect:
            fields = {"status": CredentialStatus.needs_reconnect.value, "needs_reconnect": True,
                      "last_refresh_error_code": failure.code.value}
        committed = await self.db.commit_credential_refresh(captured, **fields)
        if failure is not None and committed:
            if isinstance(failure, OAuthRefreshError) and failure.reconnect:
                raise CredentialReconnectRequired(
                    "Credential refresh failed. Reconnect it before sending new work."
                ) from failure
            raise CredentialBindingError("Credential refresh failed; try again later.") from failure
        # This also validates a replacement after a late provider success/failure.
        await self.db.require_run_authority(captured["user_id"], credential_id, backend)
        current = await self.db.get_credential(credential_id, captured["user_id"])
        if current is None or current["user_id"] != captured["user_id"]:
            raise CredentialBindingError("Credential not found")
        return await self._resolve_secret_credential(credential_id, current, secret_key, refresh=False)
