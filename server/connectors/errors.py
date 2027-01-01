"""Token failures retain provider facts through the internal callback boundary."""

from typing import Literal

import httpx

TokenFailureKind = Literal["temporary", "reconnect", "unavailable", "configuration", "permission", "unknown"]


class ConnectorError(Exception):
    """Connector business-rule violation."""


class ConnectorTokenError(ConnectorError):
    def __init__(self, message: str, *, kind: TokenFailureKind, code: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.code = code


def callback_failure(error: BaseException) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"Provider returned HTTP {error.response.status_code}"
    if isinstance(error, ConnectorTokenError):
        if error.code == "bad_verification_code":
            return "Authorization code invalid or expired. Start a new connection."
        if error.code == "invalid_response":
            return "Incomplete token response from the provider."
        return f"Provider token request failed ({error.kind})"
    # Domain errors can wrap an arbitrary provider or storage exception.
    if isinstance(error, ConnectorError) and str(error) in {
        "Account is unavailable",
        "connector installation not found",
        "Custom connector definition was deleted; start a new connection",
        "Custom connector definition no longer exists",
    }:
        return str(error)
    return "Could not complete sign-in."


def token_failure_kind(status: int, code: str, *, refreshing: bool) -> TokenFailureKind:
    if status == 429 or status >= 500:
        return "temporary"
    if status in {400, 401} and code == "invalid_grant":
        return "reconnect" if refreshing else "permission"
    if code in {"invalid_client", "unauthorized_client", "unsupported_grant_type", "invalid_scope"}:
        return "configuration"
    if status == 403:
        return "permission"
    return "unknown"


class ConnectorRefreshError(ConnectorTokenError):
    def __init__(self, status: int, code: str) -> None:
        kind = token_failure_kind(status, code, refreshing=True)
        super().__init__(f"Token refresh HTTP {status} ({code})", kind=kind, code=code)
        self.status = status


def refresh_body(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if response.status_code != 200 or body.get("error"):
        code = body.get("error")
        raise ConnectorRefreshError(response.status_code, code if isinstance(code, str) else "refresh_failed")
    return body
