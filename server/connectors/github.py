"""GitHub OAuth App with optional single-use refresh tokens."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TypeGuard
from urllib.parse import urlencode

import httpx

from ..oauth_providers import OAuthTokenSet
from .base import ConnectorBase
from .errors import ConnectorTokenError
from .registry import register

_API_BASE = "https://api.github.com"
_TIMEOUT = 15.0
# HTTPX timeouts apply separately to connection, writes and successive reads.
# Bound the entire exchange as well, leaving time for the manager to settle it.
GITHUB_REFRESH_SECONDS = 20.0


def business_scopes(values: list[str]) -> list[str]:
    scopes = (scope for value in values for scope in value.replace(",", " ").split())
    return list(dict.fromkeys(scope for scope in scopes if scope != "offline_access"))


@dataclass
class GitHubTokens(OAuthTokenSet):
    scope_omitted: bool = False


class RotationNotSent(ConnectorTokenError):
    """No refresh request reached GitHub. Only a new call may try again."""


def _token(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value) and value.isascii() and value.isprintable() and " " not in value


def _duration(value: object) -> bool:
    # Positive integer seconds, representable as a UTC timestamp.
    return type(value) is int and 0 < value < 253402300799 - time.time()


def _tokens(response: httpx.Response, *, rotating: bool) -> GitHubTokens:
    status = response.status_code
    if status == 429 or status >= 500:
        raise ConnectorTokenError("GitHub token service temporarily unavailable", kind="temporary", code="service")
    try:
        body = response.json()
    except (ValueError, RecursionError):
        body = None
    incomplete = ConnectorTokenError("Incomplete GitHub token response", kind="unknown", code="invalid_response")
    if not isinstance(body, dict):
        raise incomplete
    if status != 200 or "error" in body:
        if (status != 200 and not 400 <= status < 500) or "access_token" in body or "refresh_token" in body:
            raise incomplete
        error = body.get("error")
        if rotating and error == "bad_refresh_token":
            raise ConnectorTokenError("GitHub refresh token was rejected", kind="reconnect", code=error)
        if error == "incorrect_client_credentials":
            raise ConnectorTokenError("Check GitHub OAuth client configuration", kind="configuration", code=error)
        if error == "application_suspended":
            raise ConnectorTokenError("GitHub OAuth application suspended", kind="unavailable", code=error)
        if status == 403 or error == "access_denied":
            raise ConnectorTokenError("GitHub permission denied", kind="permission", code="access_denied")
        if not rotating and error == "bad_verification_code":
            raise ConnectorTokenError("GitHub authorization code invalid or expired", kind="unknown", code=error)
        raise ConnectorTokenError("GitHub token request failed", kind="unknown", code="token_error")

    access, refresh = body.get("access_token"), body.get("refresh_token")
    scope, kind = body.get("scope", ""), body.get("token_type", "bearer")
    if not _token(access) or not isinstance(scope, str) or not isinstance(kind, str) or kind.lower() != "bearer":
        raise incomplete
    expires_at = 0.0
    if rotating or {"expires_in", "refresh_token", "refresh_token_expires_in"} & body.keys():
        if (not _token(refresh) or refresh == access or not _duration(body.get("expires_in"))
                or not _duration(body.get("refresh_token_expires_in"))):
            raise incomplete
        expires_at = time.time() + body["expires_in"]
    return GitHubTokens(access, refresh, expires_at, business_scopes([scope]), kind, scope_omitted="scope" not in body)


class GitHubOAuthProvider:
    kind = "github"
    authorize_url = "https://github.com/login/oauth/authorize"
    token_url = "https://github.com/login/oauth/access_token"
    default_scopes = ["repo", "read:org", "offline_access"]
    pkce = False  # GitHub OAuth Apps authenticate with a client secret

    @staticmethod
    def usable_refresh_token(value: object) -> TypeGuard[str]:
        return _token(value)

    @staticmethod
    def validate_client(client_id: str, client_secret: str) -> None:
        if not all(_token(value) for value in (client_id, client_secret)):
            raise ConnectorTokenError("Check GitHub OAuth client configuration", kind="configuration", code="client_missing")

    def build_authorize_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str | None,
        state: str,
    ) -> str:
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.default_scopes),
            "state": state,
            "allow_signup": "false",
        }
        return f"{self.authorize_url}?{urlencode(params)}"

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
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(
                self.token_url,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                headers={"Accept": "application/json"},
            )
        return _tokens(resp, rotating=False)

    async def refresh(
        self, *, client_id: str, client_secret: str, refresh_token: str
    ) -> GitHubTokens:
        try:
            async with asyncio.timeout(GITHUB_REFRESH_SECONDS), httpx.AsyncClient(timeout=_TIMEOUT) as client:
                # One POST, no retries or redirects. Only failure to establish
                # this first connection proves that the token was never sent.
                try:
                    response = await client.post(
                        self.token_url,
                        data={"client_id": client_id, "client_secret": client_secret,
                              "grant_type": "refresh_token", "refresh_token": refresh_token},
                        headers={"Accept": "application/json"},
                    )
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    raise RotationNotSent("Could not connect to GitHub", kind="temporary", code="connect") from None
        except (httpx.HTTPError, TimeoutError):
            raise ConnectorTokenError("GitHub transport failed", kind="temporary", code="transport") from None
        tokens = _tokens(response, rotating=True)
        if refresh_token in (tokens.access_token, tokens.refresh_token):
            raise ConnectorTokenError("Incomplete GitHub token rotation", kind="unknown", code="invalid_response")
        return tokens


class GitHubConnector(ConnectorBase):
    kind = "github"
    display_name = "GitHub"
    category = "dev"
    allows_multiple = True
    oauth = GitHubOAuthProvider()
    tools = (
        "search_issues",
        "get_issue",
        "get_pr",
        "list_repos",
        "get_file",
        "search_code",
        "create_issue",
        "comment",
    )
    blurb_intro = (
        "Read and act on the linked GitHub account: search issues/PRs, read "
        "repos and files, search code, open issues, and comment. Creating "
        "issues/comments writes to GitHub — say what you're about to do first."
    )
    setup_url = "https://github.com/settings/developers"
    setup_steps = (
        "Open GitHub → Settings → Developer settings → OAuth Apps → New OAuth App.",
        "Set 'Authorization callback URL' to the redirect URI above.",
        "Register the app, then click 'Generate a new client secret'.",
        "Paste the Client ID and secret below.",
        "Authorize repo, read:org and offline_access. Expiring tokens refresh when tools run. "
        "Reconnect an existing installation with the same GitHub account to upgrade a legacy token "
        "or recover from rejected or unconfirmed rotation.",
    )

    async def fetch_external_identity(self, token_set: OAuthTokenSet):
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.get(
                f"{_API_BASE}/user",
                headers={
                    "Authorization": f"Bearer {token_set.access_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
        resp.raise_for_status()
        data = resp.json()
        numeric_id = data.get("id")
        if type(numeric_id) is not int or numeric_id <= 0:
            raise ValueError("GitHub account ID must be a positive integer")
        login = data["login"]
        # login can be renamed; the numeric id is the stable account key.
        return str(numeric_id), login


register(GitHubConnector())
