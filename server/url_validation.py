"""Shared authority and HTTP(S) URL validation helpers."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class URLValidationError(ValueError):
    """Raised when an HTTP(S) URL or authority fails syntax validation."""


@dataclass(frozen=True)
class ParsedAuthority:
    authority: str
    hostname: str
    port: int | None


@dataclass(frozen=True)
class ParsedHttpURL:
    url: str
    scheme: str
    authority: ParsedAuthority


def _parse_port(port_str: str) -> int | None:
    if not port_str or not port_str.isascii() or not port_str.isdigit():
        return None
    try:
        port = int(port_str)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def _is_valid_host(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        pass
    if not host or host == "." or host.endswith(".."):
        return False
    dns = host[:-1] if host.endswith(".") else host
    if not 1 <= len(dns) <= 253:
        return False
    labels = dns.split(".")
    if not all(_DNS_LABEL_RE.match(label) for label in labels):
        return False
    return not labels[-1].isdigit()


def has_control_char(value: str) -> bool:
    """Return True if ``value`` contains any ASCII control character."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def parse_authority(value: str) -> ParsedAuthority | None:
    """Parse a strict ``host[:port]`` authority without userinfo or delimiters."""
    if not value or has_control_char(value) or any(ch.isspace() or ch in "@/\\?#" for ch in value):
        return None
    if value.startswith("["):
        close = value.find("]")
        if close <= 1:
            return None
        host_part = value[1:close]
        rest = value[close + 1 :]
        if "[" in host_part or "]" in host_part or "%" in host_part or "[" in rest or "]" in rest:
            return None
        try:
            ipaddress.IPv6Address(host_part)
        except ValueError:
            return None
        if rest == "":
            port = None
        elif rest.startswith(":"):
            port = _parse_port(rest[1:])
            if port is None:
                return None
        else:
            return None
    else:
        if "[" in value or "]" in value:
            return None
        if ":" in value:
            host_part, _, port_str = value.partition(":")
            if ":" in port_str:
                return None
            port = _parse_port(port_str)
            if port is None:
                return None
        else:
            host_part, port = value, None
    try:
        parsed = urlsplit(f"http://{value}")
        parsed_hostname = parsed.hostname
        parsed_port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or parsed.netloc != value
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed_hostname != host_part.lower()
        or parsed_port != port
    ):
        return None
    hostname = host_part.lower()
    if not value.startswith("["):
        if not hostname.isascii():
            try:
                # Use the same IDNA mapping as the HTTP client for DNS and TLS.
                hostname = httpx.URL(host=hostname).raw_host.decode("ascii")
            except httpx.InvalidURL:
                return None
            value = hostname + value[len(host_part):]
        if not _is_valid_host(hostname):
            return None
    return ParsedAuthority(value, hostname, port)


def parse_http_url(
    url: str,
    *,
    label: str = "URL",
    allow_query: bool = True,
    allow_fragment: bool = True,
) -> ParsedHttpURL:
    """Validate an absolute HTTP(S) URL under a single parsing error boundary."""
    if not isinstance(url, str):
        raise URLValidationError(f"{label} must be a string")
    if has_control_char(url):
        raise URLValidationError(f"{label} must not be empty or contain control characters")
    cleaned = url.strip(" ")
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise URLValidationError(f"{label} must not be empty or contain control characters")
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.hostname
        _ = parsed.port
    except ValueError as error:
        raise URLValidationError(f"{label} is not a valid HTTP(S) URL") from error
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise URLValidationError(f"{label} must use http or https")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise URLValidationError(f"{label} must not contain embedded credentials")
    authority = parse_authority(parsed.netloc)
    if authority is None:
        raise URLValidationError(f"{label} has an invalid host or port")
    if not allow_fragment and (parsed.fragment or "#" in cleaned):
        raise URLValidationError(f"{label} must not contain a fragment")
    if not allow_query and (parsed.query or "?" in cleaned):
        raise URLValidationError(f"{label} must not contain a query string")
    return ParsedHttpURL(cleaned, scheme, authority)
