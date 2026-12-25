"""Webhook notifier — POST JSON to a URL.

Each delivery uses a five-second HTTP client timeout and reports its outcome
with the notifier ID. Endpoint URLs and raw transport errors are private.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config import settings
from ..transport_logging import suppress_http_client_logs
from .base import NotifierBase, NotifierEvent

logger = logging.getLogger(__name__)


class WebhookURLValidationError(ValueError):
    """Raised when a webhook target URL fails safety validation."""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    check = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None else ip
    return (
        check.is_loopback
        or check.is_link_local
        or check.is_private
        or check.is_multicast
        or check.is_unspecified
        or check.is_reserved
    )


def _is_local_hostname(hostname: str) -> bool:
    normalized = hostname.rstrip(".").lower()
    return normalized in {"localhost", "localhost.localdomain"} or normalized.endswith(".localhost")


async def validate_webhook_url(
    url: str, *, allow_private: bool | None = None, require_resolution: bool = False,
) -> str:
    """Validate a webhook URL before saving or sending."""
    if not isinstance(url, str):
        raise WebhookURLValidationError("Webhook URL must be a string")
    if any(ch in "\r\n\t" or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise WebhookURLValidationError("Webhook URL must not be empty or contain control characters")
    cleaned = url.strip(" ")
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise WebhookURLValidationError("Webhook URL must not be empty or contain control characters")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise WebhookURLValidationError("Webhook URL must use http or https")
    if not parsed.hostname:
        raise WebhookURLValidationError("Webhook URL must include a host")
    try:
        port = parsed.port
    except ValueError as error:
        raise WebhookURLValidationError("Webhook URL has an invalid port") from error
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise WebhookURLValidationError("Webhook URL must not contain embedded credentials")

    allow_local = settings.allow_private_webhooks if allow_private is None else allow_private
    if not allow_local:
        hostname = parsed.hostname
        if _is_local_hostname(hostname):
            raise WebhookURLValidationError("Webhook URL must not target local addresses")
        try:
            literal_ip = ipaddress.ip_address(hostname)
        except ValueError:
            target_port = port or (443 if scheme == "https" else 80)
            try:
                infos = await asyncio.to_thread(
                    socket.getaddrinfo, hostname, target_port, type=socket.SOCK_STREAM,
                )
            except socket.gaierror:
                if require_resolution:
                    raise
                return cleaned
            for info in infos:
                raw_ip = str(info[4][0]).split("%", 1)[0]
                if _is_blocked_ip(ipaddress.ip_address(raw_ip)):
                    raise WebhookURLValidationError("Webhook URL must not resolve to a private or local address")
        else:
            if _is_blocked_ip(literal_ip):
                raise WebhookURLValidationError("Webhook URL must not target a private or local address")
    return cleaned


async def validate_webhook_config(
    config: dict[str, Any], *, allow_private: bool | None = None, require_resolution: bool = False,
) -> None:
    """Validate webhook config URL when present and non-empty."""
    if "url" not in config or config["url"] is None:
        return
    raw_url = config["url"]
    if not isinstance(raw_url, str):
        raise WebhookURLValidationError("Webhook URL must be a string")
    if not raw_url.strip():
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
            url = url.strip()
            if not url:
                logger.warning(
                    "Webhook %s event=%s method=POST error=missing_url has no URL configured",
                    self.id, event.type,
                )
                return
            url = await validate_webhook_url(url, require_resolution=True)

            with suppress_http_client_logs():
                async with httpx.AsyncClient(
                    timeout=self.TIMEOUT_SECONDS,
                    follow_redirects=False,
                    event_hooks={"response": [remember_status]},
                ) as client:
                    response = await client.post(url, json=event.to_payload())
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
