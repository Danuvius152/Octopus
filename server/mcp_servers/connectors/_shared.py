"""Shared plumbing for connector MCP servers (connectors.md §5.3).

Each shared connector namespace calls back to the host for the current
installation's token. The host owns token refresh and persistence; a namespace
serves multiple installations and must not retain their bearer tokens. Results
are capped so a large payload can't trip the CLI premature-exit bug
(docs/post-mortems/2026-05-18-bg-pipeline-hardening.md §2).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from asyncio import CancelledError
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx

from ...connectors.errors import ConnectorTokenError, TokenFailureKind
from ...connectors.grants import ROTATION_GUIDANCE, GrantDisposition
from ...mcp_identity import note_call_effect
from .. import _host

logger = logging.getLogger(__name__)

# Hard cap per tool result. Above this the CLI may silently drop the
# tool_result event; we truncate and tell the model to narrow/paginate.
MAX_RESULT_BYTES = 32 * 1024
_HTTP_ERROR_CHARS = 300
_HTTP_TIMEOUT = 10.0
RESOURCE_CALL_BUDGET_SECONDS = 30.0

FailureCode = Literal[
    "token", "auth", "configuration", "http", "budget", "retry_exhausted",
    "transport", "json_decode", "resource_decode", "cancelled", "internal",
]


@dataclass(frozen=True)
class RequestFailure:
    message: str
    code: FailureCode


class ResourceDecodeError(ValueError):
    """A provider resource cannot supply the fields this call needs."""

    code: FailureCode = "resource_decode"


class ResourceBudgetError(ResourceDecodeError):
    """A resource cannot fit within the operation's read budget."""

    code: FailureCode = "budget"


def object_data(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ResourceDecodeError("expected a resource object")
    return value


def array_data(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ResourceDecodeError("expected a resource array")
    return value


def text_data(value: Any) -> str:
    if not isinstance(value, str):
        raise ResourceDecodeError("expected resource text")
    return value


def _write_receipt_json(response: httpx.Response) -> Any:
    def reject_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant: {value}")

    try:
        # json.loads(bytes) accepts UTF-8 encodings of isolated surrogates.
        return json.loads(response.content.decode("utf-8-sig"), parse_constant=reject_constant)
    except RecursionError as error:
        raise ValueError("write receipt exceeds JSON nesting limit") from error


def decode_response(
    response: httpx.Response, project: Callable[[Any], Any], *, provider: str, write: bool,
) -> tuple[Any, RequestFailure | None]:
    """Accept JSON and the resource projection together, with finite failures.

    Wrappers still own the original write's operation and reconciliation hint.
    Unexpected decoder exceptions propagate to the resource finalizer.
    """
    try:
        if not response.content:
            data = {}
        else:
            data = _write_receipt_json(response) if write else response.json()
    except ValueError:
        return {}, RequestFailure(f"Invalid {provider} JSON response", "json_decode")
    try:
        return project(data), None
    except ResourceDecodeError as error:
        reason = f"Invalid {provider} resource response: {error}" if error.code == "resource_decode" else str(error)
        return {}, RequestFailure(reason, error.code)


@dataclass
class ResourceResult:
    # A wrapper must explicitly accept a fully decoded result. An unexpected
    # exception still propagates, with one failed sample rather than success.
    error_code: FailureCode | None = "internal"
    _independent_seconds: float = 0.0
    _independent_failure: BaseException | None = None

    @contextmanager
    def independent_call(self) -> Iterator[None]:
        """Keep an independently monitored call out of this resource's sample."""
        start = time.monotonic()
        try:
            yield
        except (CancelledError, Exception) as error:
            self._independent_failure = error
            raise
        finally:
            self._independent_seconds += time.monotonic() - start


@contextmanager
def logical_resource(ctx: ConnectorContext) -> Iterator[ResourceResult]:
    """One lossy terminal sample, including token preparation and decoding."""
    from ...mcp_identity import current_scope

    installation = ctx.installation_id
    scope = current_scope()
    session = scope.session_id if scope else None
    start = time.monotonic()
    result = ResourceResult()
    try:
        yield result
    except (CancelledError, Exception) as error:
        if result._independent_failure is not error:
            result.error_code = "cancelled" if isinstance(error, CancelledError) else "internal"
        raise
    finally:
        try:
            from ...monitor import Event, record

            record(Event(
                kind="connector_call", session_id=session,
                duration_ms=max(0.0, time.monotonic() - start - result._independent_seconds) * 1000,
                ok=result.error_code is None, error_code=result.error_code,
                detail={"installation_id": installation, "unit": "logical_resource_v1"},
            ))
        except Exception:
            # Telemetry must never change the result or replay a resource call.
            logger.debug("connector metric dropped", exc_info=True)


def request_failure(reason: str, *, retry_safe: bool, operation: str, check: str) -> str:
    """Preserve the original write and its reconciliation target for the caller."""
    if not retry_safe:
        note_call_effect("unknown")
    # Bound fields separately so long tool arguments cannot hide the outcome
    # or the check target. Even JSON escaping control characters stays <32 KiB.
    return "Error: " + to_text({
        "outcome": "failed" if retry_safe else "outcome_unknown",
        "operation": truncate(operation, cap=1024),
        "reason": truncate(reason, cap=1024),
        "next_step": truncate(check, cap=1024) + ("" if retry_safe else " Do not repeat the write before checking its result."),
    })


def response_failure(
    response: httpx.Response, *, retry_safe: bool, operation: str, check: str,
    rejected_statuses: frozenset[int] = frozenset(),
) -> str | None:
    """Only a provider's documented pre-effect rejection can reject a write."""
    status = response.status_code
    if 200 <= status < 300:
        return None
    reason = f"HTTP {status}"
    if response.text:
        reason += f": {response.text[:_HTTP_ERROR_CHARS]}"
    if 300 <= status < 400:
        reason = f"HTTP {status}: upstream redirect refused; check the original API target."
    if status in rejected_statuses:
        return f"Error: rejected: {reason}"
    return request_failure(reason, retry_safe=retry_safe, operation=operation, check=check)


def retry_after(response: httpx.Response) -> float | None:
    """HTTP delay-seconds or HTTP-date; an invalid hint supplies no deadline."""
    value = response.headers.get("Retry-After", "").strip()
    if value.isascii() and value.isdigit():
        try:
            return float(value)
        except OverflowError:
            return math.inf
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return max(0.0, date.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return None


def retry_delay(response: httpx.Response, attempt: int) -> float | None:
    if response.status_code != 429 and response.status_code < 500:
        return None
    delay = retry_after(response)
    return max(float(2**attempt), delay) if delay is not None else float(2**attempt)


async def _read_error_preview(response: httpx.Response, limit: int) -> httpx.Response:
    # Allow four bytes per UTF-8 character. Count only complete characters
    # so a split character does not end the preview.
    cap = min(limit, 4 * _HTTP_ERROR_CHARS)
    encoding = response.encoding or "utf-8"
    preview = bytearray()
    text = ""
    async for chunk in response.aiter_bytes():
        preview.extend(chunk[:cap - len(preview)])
        try:
            text = preview.decode(encoding, errors="ignore")
        except (LookupError, UnicodeError):
            # An unusable diagnostic charset cannot change an HTTP rejection.
            return httpx.Response(response.status_code)
        if len(preview) == cap or len(text) >= _HTTP_ERROR_CHARS:
            break
    # Some provider charsets can decode to isolated surrogates.
    detail = text[:_HTTP_ERROR_CHARS].encode("utf-8", errors="replace")
    return httpx.Response(response.status_code, content=detail)


async def _read_bounded_response(
    response: httpx.Response, limit: int, *, include_error_detail: bool,
) -> httpx.Response:
    identity = response.headers.get("Content-Encoding", "").strip().lower() in ("", "identity")
    if not response.is_success:
        # Retry decisions already used the headers. A 401 needs only the grant
        # callback, and an encoded error must not hide the original HTTP status.
        if include_error_detail and response.is_client_error and response.status_code != 401 and identity:
            return await _read_error_preview(response, limit)
        return httpx.Response(response.status_code)
    if not identity:
        raise ResourceDecodeError("bounded resource response must use identity encoding")
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > limit:
            raise ResourceBudgetError(f"resource response byte budget ({limit} bytes) exhausted")
        body.extend(chunk)
    return httpx.Response(response.status_code, content=bytes(body))


async def request_with_retry(
    method: str, url: str, *, retry_safe: bool, operation: str, check: str,
    delay_for_response: Callable[[httpx.Response, int], float | None] = retry_delay,
    max_response_bytes: int | None = None,
    include_error_detail: bool | None = None,
    **kwargs: Any,
) -> tuple[httpx.Response | None, RequestFailure | None]:
    """One resource budget includes response bodies, all attempts and backoff.

    Host token/rejection callbacks retain their separate existing timeout. Use
    the host loop: closing a per-call asyncio.run would wait for DNS threads.
    """
    deadline = time.monotonic() + RESOURCE_CALL_BUDGET_SECONDS
    if include_error_detail is None:
        include_error_detail = max_response_bytes is None
    reason = f"resource call budget ({RESOURCE_CALL_BUDGET_SECONDS:g}s) exhausted"
    code: FailureCode = "budget"
    if max_response_bytes is not None:
        headers = httpx.Headers(kwargs.get("headers"))
        headers["Accept-Encoding"] = "identity"
        kwargs["headers"] = headers
    try:
        async with asyncio.timeout(RESOURCE_CALL_BUDGET_SECONDS):
            async with httpx.AsyncClient(follow_redirects=False) as client:
                for attempt in range(3):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if max_response_bytes is None:
                        response = await client.request(method, url, timeout=remaining, **kwargs)
                        delay = delay_for_response(response, attempt)
                        if delay is None:
                            # The retry policy may inspect a rate-limit body. Keep
                            # only the status for callers that prohibit disclosure.
                            if not include_error_detail and not 200 <= response.status_code < 300:
                                return httpx.Response(response.status_code), None
                            return response, None
                    else:
                        async with client.stream(method, url, timeout=remaining, **kwargs) as response:
                            delay = delay_for_response(response, attempt)
                            if delay is None:
                                return await _read_bounded_response(
                                    response, max_response_bytes, include_error_detail=include_error_detail,
                                ), None
                    limited = response.status_code in {403, 429}
                    reason = f"{'rate_limited' if limited else 'upstream_unavailable'}: HTTP {response.status_code}; retry delay at least {delay:g}s"
                    if not retry_safe:
                        code = "http"
                        break
                    remaining = deadline - time.monotonic()
                    if delay >= remaining:
                        reason += f"; required wait {delay:g}s exceeds remaining resource call budget ({max(0.0, remaining):g}s)"
                        break
                    if attempt == 2:
                        reason += "; three attempts exhausted"
                        code = "retry_exhausted"
                        break
                    await asyncio.sleep(delay)
                    if time.monotonic() >= deadline:
                        reason += "; resource call budget exhausted during wait"
                        break
    except TimeoutError:
        reason = f"resource call budget ({RESOURCE_CALL_BUDGET_SECONDS:g}s) exhausted"
        code = "budget"
    except ResourceDecodeError as error:
        reason = str(error)
        code = error.code
    except httpx.HTTPError as error:
        # Preserve the old direct-failure behavior for transport errors. An
        # unsafe write may already have taken effect before any such error.
        if include_error_detail:
            reason = f"request failed: {error}"
        elif isinstance(error, httpx.ConnectError):
            reason = "connection unavailable"
        else:
            reason = "resource transport failed"
        code = "transport"
    return None, RequestFailure(request_failure(reason, retry_safe=retry_safe, operation=operation, check=check), code)


class ConnectorContext:
    """Reads the host callback env and brokers the installation's token.

    Callback identity is resolved on every call, including the legacy
    environment-based diagnostic path.
    """

    def __init__(self, *, token_read_timeout: float = _HTTP_TIMEOUT) -> None:
        self._token_timeout = httpx.Timeout(_HTTP_TIMEOUT, read=token_read_timeout)

    # Resolved per call from the request's verified scope and from settings.
    # These used to read the process environment, which worked when each
    # installation had its own sidecar; served in-process one module handles
    # every installation, so the installation has to come from the call
    # (polish-2026-09.md §4 B1).
    @property
    def api_base(self) -> str | None:
        return _host.resolve("OCTOPUS_API_BASE")

    @property
    def auth_token(self) -> str | None:
        return _host.resolve("OCTOPUS_AUTH_TOKEN")

    @property
    def installation_id(self) -> str | None:
        scope = _host.scope()
        return scope.installation_id if scope else _host.resolve("OCTOPUS_INSTALLATION_ID")

    def ready(self) -> bool:
        return bool(self.api_base and self.auth_token and self.installation_id)

    def _headers(self, method: str) -> dict[str, str]:
        from ...mcp_identity import connector_bearer

        token = connector_bearer(method) if _host.scope() else self.auth_token
        if not token:
            raise ConnectorTokenError("Connector tool requires an active Run", kind="permission", code="run_required")
        return {"Authorization": f"Bearer {token}"}

    def token_info(self) -> dict[str, Any]:
        """Read token and definition together, scoped to the same installation."""
        if not self.ready():
            logger.error("connector MCP misconfigured: missing callback env")
            raise ConnectorTokenError("Connector callback is not configured", kind="configuration", code="callback_missing")
        try:
            r = httpx.get(
                f"{self.api_base}/api/connectors/{self.installation_id}/token",
                headers=self._headers("GET"),
                timeout=self._token_timeout,
            )
        except httpx.ReadTimeout:
            raise ConnectorTokenError(
                "Token lookup timed out. Check the installation in Octopus Connectors before retrying",
                kind="temporary", code="callback_timeout",
            ) from None
        except httpx.HTTPError as e:
            logger.warning("token fetch failed: %s", e)
            raise ConnectorTokenError("Connector token service is temporarily unavailable", kind="temporary", code="transport") from e
        if r.status_code != 200:
            logger.warning("token fetch HTTP %s", r.status_code)
            try:
                detail = r.json().get("detail")
            except (ValueError, AttributeError):
                detail = None
            kinds: tuple[TokenFailureKind, ...] = ("temporary", "reconnect", "unavailable", "configuration", "permission", "unknown")
            if isinstance(detail, dict) and detail.get("kind") in kinds:
                raise ConnectorTokenError(detail.get("message") or "Connector token resolution failed",
                                          kind=detail["kind"], code=detail.get("code") or "unknown")
            kind: TokenFailureKind = "temporary" if r.status_code == 429 or r.status_code >= 500 else "unavailable"
            raise ConnectorTokenError(f"Connector token service HTTP {r.status_code}", kind=kind, code=f"http_{r.status_code}")
        try:
            body = r.json()
            if (not isinstance(body, dict) or not isinstance(body.get("access_token"), str)
                    or not isinstance(body.get("grant_stamp"), str)):
                raise ValueError("Incomplete token snapshot")
        except ValueError as error:
            raise ConnectorTokenError("Invalid token service response", kind="unknown", code="invalid_response") from error
        return body

    def mark_needs_reconnect(self, stamp: str) -> GrantDisposition | None:
        if not self.ready():
            return None
        try:
            response = httpx.post(
                f"{self.api_base}/api/connectors/{self.installation_id}"
                "/mark-needs-reconnect",
                json={"grant_stamp": stamp},
                headers=self._headers("POST"),
                timeout=_HTTP_TIMEOUT,
            )
            if response.status_code == 200:
                disposition = response.json().get("disposition")
                if disposition in {"applied", "obsolete", "gone", "rotation_unconfirmed"}:
                    return disposition
        except ConnectorTokenError:
            return None
        except (ValueError, AttributeError) as error:
            logger.warning("Invalid connector rejection receipt: %s", error)
        except httpx.HTTPError as e:
            logger.warning("mark-needs-reconnect failed: %s", e)
        return None

    def rejection_message(self, info: dict[str, Any]) -> str:
        disposition = self.mark_needs_reconnect(info["grant_stamp"])
        if disposition == "rotation_unconfirmed":
            return f"Error: the API rejected this request. {ROTATION_GUIDANCE}"
        if disposition == "applied":
            return "Error: the API rejected the current connector authorization. Ask the user to reconnect it in Octopus."
        if disposition == "obsolete":
            return "Error: the API rejected the authorization used by this call. The connector authorization has since changed; its current sign-in was left unchanged."
        if disposition == "gone":
            return "Error: the API rejected this call's authorization. The installation or account is no longer available."
        return "Error: the API rejected this call's authorization. Updating the connector state could not be confirmed."


def token_failure_message(error: ConnectorTokenError) -> str:
    if error.kind == "reconnect":
        return f"Error: {error}. Ask the user to reconnect this connector in Octopus."
    return f"Error: connector token {error.kind} ({error.code}): {error}"


def truncate(text: str, cap: int = MAX_RESULT_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= cap:
        return text
    head = raw[:cap].decode("utf-8", "ignore")
    return (
        f"{head}\n…[truncated {len(raw) - cap} bytes — narrow your query or "
        "request a specific item]"
    )


def to_text(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, indent=2, default=str, ensure_ascii=False)
