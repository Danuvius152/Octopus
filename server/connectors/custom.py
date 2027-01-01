"""Custom (user-defined) connectors (connectors.md custom-connectors).

A custom connector is defined entirely from the browser — its OAuth endpoints,
scopes, and API base — and stored in the DB (no server code). `GenericOAuth
Provider` drives the standard OAuth2 flow from those fields, and a single
generic MCP server (`server.mcp_servers.connectors.custom`) exposes one
authenticated `request` tool scoped to the connector's API base.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import httpx

from ..http_body import read_body
from ..oauth_providers import OAuthTokenSet
from ..transport_logging import suppress_http_client_logs
from .base import ConnectorBase
from .errors import ConnectorRefreshError, ConnectorTokenError, token_failure_kind
from .registry import get_connector as _get_builtin

_TIMEOUT = 15.0
_TOKEN_BODY_LIMIT = 1024 * 1024
_OAUTH_ERRORS = {
    "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client", "unsupported_grant_type",
    "invalid_scope", "access_denied", "server_error", "temporarily_unavailable",
}


def _invalid_response() -> ConnectorTokenError:
    return ConnectorTokenError("Invalid OAuth token response", kind="unknown", code="invalid_response")


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # Last-key-wins could turn conflicting errors into a permanent grant rejection.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate OAuth response field")
    return fields


def _token_body(status: int, content: bytes, *, refreshing: bool) -> dict[str, Any]:
    def reject_constant(_: str) -> None:
        raise ValueError("Invalid JSON constant in OAuth response")

    try:
        # Decoding bytes inside json.loads would accept UTF-8 encoded surrogates.
        body = json.loads(content.decode("utf-8-sig"), object_pairs_hook=_unique_fields,
                          parse_constant=reject_constant)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        body = {}
    success = status == 200 if refreshing else 200 <= status < 300
    if success and "error" not in body:
        return body

    # Only an unambiguous refusal can invalidate the stored grant. Temporary
    # HTTP failures take precedence even when the body is contradictory.
    if status != 429 and status < 500 and ("access_token" in body or "refresh_token" in body):
        raise _invalid_response()
    error = body.get("error")
    if success and (not isinstance(error, str) or not error.strip()):
        raise _invalid_response()
    code = error if isinstance(error, str) and error in _OAUTH_ERRORS else None
    if refreshing:
        raise ConnectorRefreshError(status, code or "refresh_failed")
    code = code or "exchange_failed"
    raise ConnectorTokenError(
        f"Token exchange HTTP {status} ({code})", kind=token_failure_kind(status, code, refreshing=False), code=code,
    )


def _expires_at(value: object) -> float:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            value = int(value)
        except ValueError:
            raise _invalid_response() from None
    if type(value) is not int or value <= 0:
        raise _invalid_response()
    try:
        epoch = time.time() + value
        # Installation and refresh both persist the UTC representation.
        datetime.fromtimestamp(epoch, tz=UTC)
    except (ValueError, OverflowError, OSError):
        raise _invalid_response() from None
    return epoch


class GenericOAuthProvider:
    """Standard OAuth2 provider built from a custom-connector definition.

    Handles the common shapes: form-encoded token request, JSON response
    (Accept: application/json), space- or comma-separated scopes, optional
    PKCE, and the refresh-token grant.
    """

    def __init__(
        self,
        *,
        kind: str,
        authorize_url: str,
        token_url: str,
        default_scopes: list[str],
        pkce: bool,
    ) -> None:
        self.kind = kind
        self.authorize_url = authorize_url
        self.token_url = token_url
        self.default_scopes = list(default_scopes)
        self.pkce = pkce

    def build_authorize_url(
        self, *, client_id: str, redirect_uri: str, code_challenge: str | None, state: str
    ) -> str:
        params: dict[str, str] = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
        }
        if self.default_scopes:
            params["scope"] = " ".join(self.default_scopes)
        if self.pkce and code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        sep = "&" if "?" in self.authorize_url else "?"
        return f"{self.authorize_url}{sep}{urlencode(params)}"

    async def exchange_code(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str | None,
        state: str,
    ) -> OAuthTokenSet:
        data = {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
        if code_verifier:
            data["code_verifier"] = code_verifier
        return await self._request_tokens(data)

    async def refresh(
        self, *, client_id: str, client_secret: str, refresh_token: str
    ) -> OAuthTokenSet:
        return await self._request_tokens({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        })

    async def _request_tokens(self, data: dict[str, str]) -> OAuthTokenSet:
        try:
            with suppress_http_client_logs():
                deadline = asyncio.get_running_loop().time() + _TIMEOUT
                async with asyncio.timeout_at(deadline), httpx.AsyncClient(timeout=_TIMEOUT) as client:
                    headers = {"Accept": "application/json", "Accept-Encoding": "gzip, deflate"}
                    async with client.stream("POST", self.token_url, data=data, headers=headers) as response:
                        content = await read_body(response, _TOKEN_BODY_LIMIT)
                        # Buffered reads and decompression need not yield to the timeout callback.
                        if asyncio.get_running_loop().time() >= deadline:
                            raise TimeoutError
        except (httpx.HTTPError, TimeoutError):
            # Protocol errors can quote untrusted response headers in the traceback.
            raise ConnectorTokenError("Token request transport failed", kind="temporary", code="transport") from None
        body = _token_body(response.status_code, content, refreshing=data["grant_type"] == "refresh_token")

        # The resource client always builds an ASCII Bearer header. Refresh
        # tokens, in contrast, are opaque values sent in a UTF-8 form.
        access = body.get("access_token")
        token_type = body.get("token_type", "Bearer")
        refresh = body.get("refresh_token", data.get("refresh_token"))
        scope = body.get("scope", "")
        if (not isinstance(access, str) or not access or not access.isascii()
                or not access.isprintable() or " " in access
                or not isinstance(token_type, str) or token_type.lower() != "bearer"
                or not isinstance(scope, str) or not scope.isprintable()):
            raise _invalid_response()
        if "refresh_token" in body and (
            not isinstance(refresh, str) or not refresh.strip() or not refresh.isprintable()
        ):
            raise _invalid_response()
        return OAuthTokenSet(
            access_token=access,
            refresh_token=refresh,
            expires_at_epoch=_expires_at(body["expires_in"]) if "expires_in" in body else 0.0,
            scopes=scope.replace(",", " ").split(),
            token_type=token_type,
        )


class CustomConnector(ConnectorBase):
    """A connector backed by a DB definition rather than code. Exposes one
    generic `request` tool scoped to its API base."""

    category = "custom"
    allows_multiple = True
    tools = ("request",)
    is_custom = True

    def __init__(self, row: dict[str, Any]) -> None:
        # Attached by the live ConnectorManager, never reconstructed from slug.
        self.definition_identity: object | None = None
        self.kind = row["kind"]
        self.display_name = row["display_name"]
        self.api_base = str(row["api_base"]).rstrip("/")
        self.oauth = GenericOAuthProvider(
            kind=row["kind"],
            authorize_url=row["authorize_url"],
            token_url=row["token_url"],
            default_scopes=row.get("scopes") or [],
            pkce=bool(row.get("pkce")),
        )
        self.blurb_intro = (
            f"Authenticated HTTP access to {self.display_name} at "
            f"{self.api_base}. Call request(method, path, query?, body?) — path "
            "is relative to that base."
        )

    @property
    def mcp_module(self) -> str:
        return "server.mcp_servers.connectors.custom"

    async def fetch_external_identity(self, token_set):
        # No known profile endpoint for an arbitrary API; label by name.
        return "", self.display_name


async def resolve_connector(db, kind: str) -> ConnectorBase | None:
    """A connector by kind: a built-in (code) connector, else a CustomConnector
    built from its DB definition, else None."""
    builtin = _get_builtin(kind)
    if builtin is not None:
        return builtin
    row = await db.get_custom_connector(kind)
    return CustomConnector(row) if row else None
