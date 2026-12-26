"""Webhook notifier — POST JSON to a URL.

Each delivery uses a five-second HTTP client timeout and reports its outcome
with the notifier ID. Endpoint URLs and raw transport errors are private.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import ssl
import time
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpcore
import httpx

from ..config import settings
from ..transport_logging import suppress_http_client_logs
from ..url_validation import URLValidationError, has_control_char, parse_http_url
from .base import NotifierBase, NotifierEvent

logger = logging.getLogger(__name__)


class WebhookURLValidationError(ValueError):
    """Raised when a webhook target URL fails safety validation."""


@dataclass(frozen=True)
class _ResolvedWebhookTarget:
    url: str
    scheme: str
    hostname: str
    port: int
    allow_private: bool
    pinned_addresses: tuple[str, ...]


_HTTPCORE_EXCEPTION_MAP: tuple[tuple[type[Exception], type[httpx.HTTPError]], ...] = (
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.TimeoutException, httpx.TimeoutException),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.ProxyError, httpx.ProxyError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.ProtocolError, httpx.ProtocolError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
)


@contextmanager
def _map_httpcore_exceptions() -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        for source, target in _HTTPCORE_EXCEPTION_MAP:
            if isinstance(exc, source):
                raise target(str(exc)) from exc
        raise


class _PinnedResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream: AsyncIterable[bytes]) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        with _map_httpcore_exceptions():
            async for chunk in self._stream:
                yield chunk

    async def aclose(self) -> None:
        aclose = getattr(self._stream, "aclose", None)
        if aclose is not None:
            with _map_httpcore_exceptions():
                await aclose()


_DEPRECATED_6TO4_ANYCAST = ipaddress.IPv4Network("192.88.99.0/24")


class _PinnedAddressBackend(httpcore.AsyncNetworkBackend):
    """Dial only pre-validated IP addresses for the approved target origin."""

    def __init__(self, target: _ResolvedWebhookTarget, deadline: float) -> None:
        self._deadline = deadline
        self._expected_host = target.hostname.lower()
        self._expected_port = target.port
        self._addresses = target.pinned_addresses
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host.lower() != self._expected_host or port != self._expected_port or not self._addresses:
            raise httpcore.ConnectError("Webhook target does not match approved destination")
        # Client and TLS context setup also consume the original DNS/TCP budget.
        deadline = self._deadline
        if timeout is not None:
            deadline = min(deadline, time.monotonic() + timeout)
        last_error: Exception | None = None
        for address in self._addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if isinstance(last_error, httpcore.ConnectTimeout):
                    raise last_error
                raise httpcore.ConnectTimeout("Webhook connection timed out")
            try:
                return await self._backend.connect_tcp(
                    host=address,
                    port=port,
                    timeout=remaining,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                last_error = error
        if last_error is not None:
            raise last_error
        raise httpcore.ConnectError("Webhook connection failed")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Unix sockets are not supported for public webhooks")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


def _default_port(scheme: str, port: int | None) -> int:
    return port or (443 if scheme == "https" else 80)


class _PinnedPublicHTTPTransport(httpx.AsyncBaseTransport):
    """HTTP transport pinned to one validated target and its approved IPs."""

    def __init__(self, *, target: _ResolvedWebhookTarget, ssl_context: ssl.SSLContext, deadline: float) -> None:
        self._target = target
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=1,
            max_keepalive_connections=0,
            retries=0,
            network_backend=_PinnedAddressBackend(target, deadline),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        scheme = request.url.scheme.lower()
        host = request.url.raw_host.decode("ascii").lower()
        port = _default_port(scheme, request.url.port)
        if (scheme, host, port) != (self._target.scheme, self._target.hostname, self._target.port):
            raise httpx.ConnectError("Webhook request origin does not match approved destination")
        if not isinstance(request.stream, httpx.AsyncByteStream):
            raise httpx.LocalProtocolError("Webhook request stream must be async")
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with _map_httpcore_exceptions():
            resp = await self._pool.handle_async_request(core_request)
        if not isinstance(resp.stream, AsyncIterable):
            raise httpx.ProtocolError("Webhook response stream must be async")
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_PinnedResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        with _map_httpcore_exceptions():
            await self._pool.aclose()


def _unwrap_ipv4_mapped(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    return ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None else ip


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    check = _unwrap_ipv4_mapped(ip)
    return (
        not check.is_global
        or check.is_loopback
        or check.is_link_local
        or check.is_private
        or check.is_multicast
        or check.is_unspecified
        or check.is_reserved
        or (isinstance(check, ipaddress.IPv4Address) and check in _DEPRECATED_6TO4_ANYCAST)
        or (isinstance(check, ipaddress.IPv6Address) and check.is_site_local)
    )


def _is_local_hostname(hostname: str) -> bool:
    normalized = hostname.rstrip(".").lower()
    return normalized in {"localhost", "localhost.localdomain"} or normalized.endswith(".localhost")


async def _validate_and_resolve_webhook_url(
    url: str,
    *,
    allow_private: bool | None = None,
    require_resolution: bool = False,
    resolution_timeout: float | None = None,
) -> _ResolvedWebhookTarget:
    """Validate a webhook URL and, for public mode, pin approved IP addresses."""
    try:
        parsed_url = parse_http_url(url, label="Webhook URL", allow_query=True, allow_fragment=True)
    except URLValidationError as error:
        raise WebhookURLValidationError(str(error)) from error
    cleaned = parsed_url.url
    scheme = parsed_url.scheme
    hostname = parsed_url.authority.hostname
    target_port = _default_port(scheme, parsed_url.authority.port)

    allow_local = settings.allow_private_webhooks if allow_private is None else allow_private
    if allow_local:
        return _ResolvedWebhookTarget(cleaned, scheme, hostname, target_port, True, ())

    if _is_local_hostname(hostname):
        raise WebhookURLValidationError("Webhook URL must not target local addresses")
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        timeout = WebhookNotifier.TIMEOUT_SECONDS if resolution_timeout is None else resolution_timeout
        try:
            infos = await asyncio.wait_for(
                asyncio.to_thread(socket.getaddrinfo, hostname, target_port, type=socket.SOCK_STREAM),
                timeout=timeout,
            )
        except TimeoutError as error:
            if require_resolution:
                raise httpx.ConnectTimeout("Webhook DNS resolution timed out") from error
            return _ResolvedWebhookTarget(cleaned, scheme, hostname, target_port, False, ())
        except socket.gaierror:
            if require_resolution:
                raise
            return _ResolvedWebhookTarget(cleaned, scheme, hostname, target_port, False, ())
        if not infos:
            if require_resolution:
                raise socket.gaierror(socket.EAI_NODATA, "Webhook URL resolved to no addresses")
            return _ResolvedWebhookTarget(cleaned, scheme, hostname, target_port, False, ())
        approved: list[str] = []
        seen: set[str] = set()
        for info in infos:
            raw_addr = str(info[4][0])
            if "%" in raw_addr:
                raise WebhookURLValidationError("Webhook URL must not resolve to a private or local address")
            try:
                resolved_ip = ipaddress.ip_address(raw_addr)
            except ValueError as error:
                raise WebhookURLValidationError("Webhook URL must not resolve to a private or local address") from error
            if _is_blocked_ip(resolved_ip):
                raise WebhookURLValidationError("Webhook URL must not resolve to a private or local address")
            connect_ip = str(_unwrap_ipv4_mapped(resolved_ip))
            if connect_ip not in seen:
                seen.add(connect_ip)
                approved.append(connect_ip)
        return _ResolvedWebhookTarget(cleaned, scheme, hostname, target_port, False, tuple(approved))

    if _is_blocked_ip(literal_ip):
        raise WebhookURLValidationError("Webhook URL must not target a private or local address")
    return _ResolvedWebhookTarget(
        cleaned, scheme, hostname, target_port, False, (str(_unwrap_ipv4_mapped(literal_ip)),),
    )


async def validate_webhook_url(
    url: str, *, allow_private: bool | None = None, require_resolution: bool = False,
) -> str:
    """Validate a webhook URL before saving or sending."""
    target = await _validate_and_resolve_webhook_url(
        url, allow_private=allow_private, require_resolution=require_resolution,
    )
    return target.url


async def validate_webhook_config(
    config: dict[str, Any], *, allow_private: bool | None = None, require_resolution: bool = False,
) -> None:
    """Validate webhook config URL when present and non-empty."""
    if "url" not in config or config["url"] is None:
        return
    raw_url = config["url"]
    if not isinstance(raw_url, str):
        raise WebhookURLValidationError("Webhook URL must be a string")
    if has_control_char(raw_url):
        raise WebhookURLValidationError("Webhook URL must not be empty or contain control characters")
    if not raw_url.strip(" "):
        return
    await validate_webhook_url(raw_url, allow_private=allow_private, require_resolution=require_resolution)


def _delivery_error_category(error: Exception) -> str:
    if isinstance(error, (WebhookURLValidationError, httpx.InvalidURL, httpx.UnsupportedProtocol)):
        return "invalid_url"
    if isinstance(error, socket.gaierror):
        return "network_error"
    if isinstance(error, httpx.TimeoutException):
        return "timeout"
    if isinstance(error, httpx.NetworkError):
        return "network_error"
    if isinstance(error, httpx.ProtocolError):
        return "protocol_error"
    if isinstance(error, httpx.RequestError):
        return "transport_error"
    return "send_error"


class WebhookNotifier(NotifierBase):
    type = "webhook"

    TIMEOUT_SECONDS = 5.0

    async def send(self, event: NotifierEvent) -> None:
        received_status: int | None = None

        async def remember_status(response: httpx.Response) -> None:
            nonlocal received_status
            # HTTPX runs response hooks before redirect handling and body reads.
            received_status = response.status_code

        try:
            url = self.config.get("url") or ""
            if not isinstance(url, str):
                raise WebhookURLValidationError("Webhook URL must be a string")
            url = url.strip(" ")
            if not url:
                logger.warning(
                    "Webhook %s event=%s method=POST error=missing_url has no URL configured",
                    self.id, event.type,
                )
                return
            deadline = time.monotonic() + self.TIMEOUT_SECONDS
            target = await _validate_and_resolve_webhook_url(
                url,
                require_resolution=True,
                resolution_timeout=self.TIMEOUT_SECONDS,
            )

            with suppress_http_client_logs():
                client_kwargs: dict[str, Any] = {
                    "timeout": self.TIMEOUT_SECONDS,
                    "follow_redirects": False,
                    "event_hooks": {"response": [remember_status]},
                }
                if not target.allow_private:
                    remaining_connect = deadline - time.monotonic()
                    if remaining_connect <= 0:
                        raise httpx.ConnectTimeout("Webhook delivery timed out before connecting")
                    ssl_context = httpx.create_ssl_context(verify=True, trust_env=True)
                    client_kwargs["transport"] = _PinnedPublicHTTPTransport(
                        target=target, ssl_context=ssl_context, deadline=deadline,
                    )
                    client_kwargs["trust_env"] = False
                    client_kwargs["timeout"] = httpx.Timeout(self.TIMEOUT_SECONDS, connect=remaining_connect)
                async with httpx.AsyncClient(**client_kwargs) as client:
                    response = await client.post(target.url, json=event.to_payload())
        except Exception as error:
            logger.warning(
                "Webhook %s event=%s method=POST status=%s error=%s",
                self.id, event.type, received_status, _delivery_error_category(error),
            )
            return
        if response.status_code >= 400:
            logger.warning(
                "Webhook %s event=%s method=POST status=%d error=http_status",
                self.id, event.type, response.status_code,
            )
        else:
            logger.info(
                "Webhook %s event=%s method=POST status=%d",
                self.id, event.type, response.status_code,
            )
