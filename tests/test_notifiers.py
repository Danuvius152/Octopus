"""Tests for the notifier framework — DB CRUD, manager, webhook."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from server.database import Database
from server.notifiers import NotifierEvent, NotifierManager
from server.notifiers.webhook import WebhookNotifier

# ---------------------------------------------------------------------------
# database CRUD
# ---------------------------------------------------------------------------


@pytest.fixture
async def db():
    d = Database(":memory:")
    await d.initialize()
    yield d
    await d.close()


def _now() -> str:
    return datetime.now(UTC).isoformat()


@pytest.mark.asyncio
async def test_save_and_load_notifier(db):
    await db.save_notifier(
        notifier_id="n-1",
        type="webhook",
        label="My hook",
        config={"url": "https://example.com/hook"},
        created_at=_now(),
    )
    rows = await db.load_notifiers()
    assert len(rows) == 1
    assert rows[0]["id"] == "n-1"
    assert rows[0]["type"] == "webhook"
    assert rows[0]["label"] == "My hook"
    assert rows[0]["config"] == {"url": "https://example.com/hook"}
    assert rows[0]["enabled"] is True


@pytest.mark.asyncio
async def test_update_notifier(db):
    await db.save_notifier("n-2", "webhook", "Old", {"url": "x"}, _now())
    await db.update_notifier(
        "n-2", label="New", config={"url": "y"}, enabled=False
    )
    rows = await db.load_notifiers()
    assert rows[0]["label"] == "New"
    assert rows[0]["config"] == {"url": "y"}
    assert rows[0]["enabled"] is False


@pytest.mark.asyncio
async def test_delete_notifier(db):
    await db.save_notifier("n-3", "webhook", "L", {"url": "x"}, _now())
    assert await db.delete_notifier("n-3") is True
    assert await db.delete_notifier("n-3") is False
    rows = await db.load_notifiers()
    assert rows == []


# ---------------------------------------------------------------------------
# manager dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_operator_events_reach_all_enabled_targets(db, monkeypatch):
    await db.save_notifier("a", "webhook", "A", {"url": "https://a"}, _now(), user_id="u-1")
    await db.save_notifier("b", "webhook", "B", {"url": "https://b"}, _now(), user_id="u-2")
    await db.save_notifier("old", "webhook", "Old", {"url": "https://old"}, _now())
    await db.save_notifier("off", "webhook", "Off", {"url": "https://off"}, _now(), enabled=False)
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE notifiers SET enabled = 2 WHERE id = 'old'")
    mgr = NotifierManager()
    mgr.set_db(db)

    sent: list[tuple[str, NotifierEvent]] = []

    async def fake_send(self, event):
        sent.append((self.id, event))

    monkeypatch.setattr(WebhookNotifier, "send", fake_send)

    event = NotifierEvent(
        type="session_idle", title="t", message="m", session_id="s1"
    )
    await mgr.fire(event)

    sent_ids = sorted(s[0] for s in sent)
    assert sent_ids == ["a", "b", "old"]
    assert all(s[1].type == "session_idle" for s in sent)


@pytest.mark.asyncio
async def test_manager_swallows_per_notifier_exceptions(db, monkeypatch, caplog):
    """One bad target must not poison the rest."""
    await db.save_notifier("good", "webhook", "G", {"url": "https://g"}, _now())
    await db.save_notifier("bad", "webhook", "B", {"url": "https://b"}, _now())
    mgr = NotifierManager()
    mgr.set_db(db)

    sent: list[str] = []

    async def maybe_raise(self, event):
        if self.id == "bad":
            try:
                raise ValueError("synthetic-cause-query")
            except ValueError as cause:
                raise RuntimeError("synthetic-wrapper-userinfo") from cause
        sent.append(self.id)

    monkeypatch.setattr(WebhookNotifier, "send", maybe_raise)
    await mgr.fire(NotifierEvent(type="x", title="t", message="m"))
    assert sent == ["good"]
    assert "synthetic-cause-query" not in caplog.text
    assert "synthetic-wrapper-userinfo" not in caplog.text
    assert "Notifier bad (webhook) event=x error=send_error" in caplog.text


# ---------------------------------------------------------------------------
# webhook target
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG], ids=["info", "debug"])
@pytest.mark.asyncio
async def test_webhook_delivery_logs_are_safe_per_target(db, monkeypatch, caplog, level):
    real_client = httpx.AsyncClient

    def loopback_client(**kwargs):
        return real_client(trust_env=False, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", loopback_client)
    delivered = {}
    webhook_waiting = asyncio.Event()
    release_webhook = asyncio.Event()

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await reader.readline()
            if request_line.startswith(b"GET /unrelated "):
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            headers = await reader.readuntil(b"\r\n\r\n")
            content_length = next(
                int(value) for name, _, value in (line.partition(b":") for line in headers.splitlines())
                if name.lower() == b"content-length"
            )
            target = request_line.split()[1].split(b"?")[0].removeprefix(b"/synthetic-path-").decode()
            delivered[target] = json.loads(await reader.readexactly(content_length))
            if target == "disconnected":
                return
            if target == "accepted":
                webhook_waiting.set()
                await release_webhook.wait()
            status, response_length = {
                "accepted": (b"204 No Content", b"0"),
                "rejected": (b"403 Forbidden", b"0"),
                "partial": (b"502 Bad Gateway", b"10"),
                "redirect": (b"302 Found", b"0"),
            }[target]
            response_headers = b"X-Trace: synthetic-transport-header\r\n"
            if target == "redirect":
                response_headers += b"Location: http://127.0.0.1:synthetic-location\r\n"
            writer.write(
                b"HTTP/1.1 " + status + b"\r\nContent-Length: " + response_length + b"\r\n"
                b"Connection: close\r\n" + response_headers + b"\r\n"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        targets = ("accepted", "rejected", "disconnected", "partial", "redirect")
        for target in targets:
            url = f"http://127.0.0.1:{port}/synthetic-path-{target}?key=synthetic-query"
            await db.save_notifier(target, "webhook", target, {"url": url}, _now())
        manager = NotifierManager()
        manager.set_db(db)

        from server.config import settings

        monkeypatch.setattr(settings, "allow_private_webhooks", True)
        caplog.set_level(level)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(manager.fire(NotifierEvent(type="session_idle", title="Idle", message="Done")))
            try:
                await asyncio.wait_for(webhook_waiting.wait(), timeout=5)
                async with httpx.AsyncClient(timeout=5) as client:
                    assert (await client.get(f"http://127.0.0.1:{port}/unrelated")).status_code == 204
            finally:
                release_webhook.set()

    assert set(delivered) == set(targets)
    assert all(payload["type"] == "session_idle" for payload in delivered.values())
    assert not any(secret in caplog.text for secret in (
        "synthetic-path", "synthetic-query", "synthetic-userinfo", "synthetic-password",
        "synthetic-transport-header", "synthetic-location",
    ))
    assert "Webhook accepted event=session_idle method=POST status=204" in caplog.text
    assert "Webhook rejected event=session_idle method=POST status=403 error=http_status" in caplog.text
    assert "Webhook disconnected event=session_idle method=POST status=None error=protocol_error" in caplog.text
    assert "Webhook partial event=session_idle method=POST status=502 error=protocol_error" in caplog.text
    assert "Webhook redirect event=session_idle method=POST status=302 error=protocol_error" in caplog.text
    assert f"GET http://127.0.0.1:{port}/unrelated" in caplog.text


@pytest.mark.asyncio
async def test_webhook_posts_json(monkeypatch):
    """WebhookNotifier issues a pinned POST with the event payload as JSON."""
    import socket

    import httpcore

    from server.config import settings

    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    posted: dict = {}

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = (await reader.readline()).decode("latin-1").strip()
            headers = await reader.readuntil(b"\r\n\r\n")
            content_length = next(
                int(v) for line in headers.splitlines()
                for k, _, v in [line.partition(b":")] if k.lower() == b"content-length"
            )
            body = await reader.readexactly(content_length)
            posted["method"], posted["path"], _ = request_line.split(" ", 2)
            posted["headers"] = headers.decode("latin-1")
            posted["json"] = json.loads(body)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        real_connect_tcp = httpcore.AnyIOBackend.connect_tcp

        async def route_test_ip(self, host, port, timeout=None, local_address=None, socket_options=None):
            dest = "127.0.0.1" if host == "93.184.216.34" else host
            return await real_connect_tcp(
                self, dest, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
            )

        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", route_test_ip)

        n = WebhookNotifier(
            id="w-1", label="L", config={"url": f"http://example.com:{port}/wh"},
        )
        await n.send(
            NotifierEvent(
                type="session_idle",
                title="Hi",
                message="Done.",
                session_id="s-1",
                session_name="My session",
            )
        )

    assert posted["method"] == "POST"
    assert posted["path"] == "/wh"
    assert f"Host: example.com:{port}\r\n" in posted["headers"]
    assert posted["json"]["type"] == "session_idle"
    assert posted["json"]["session_id"] == "s-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://93.184.216.34/hook",
    "http://synthetic-userinfo:synthetic-password@93.184.216.34/hook",
    "http://127.0.0.1/hook",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1/hook",
    "http://[::1]/hook",
    "http://[::ffff:127.0.0.1]/hook",
    "http://0.0.0.0/hook",
    "http://224.0.0.1/hook",
    "http://localhost/hook",
    "http://100.64.0.1/hook",
    "http://100.127.255.254/hook",
    "http://192.88.99.1/hook",
    "http://[::ffff:100.64.0.1]/hook",
    "http://[fec0::1]/hook",
])
async def test_webhook_blocks_disallowed_urls_before_http(monkeypatch, caplog, url):
    called = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: called.append(kwargs))
    caplog.set_level(logging.WARNING)
    n = WebhookNotifier(id="w-blocked", label="Blocked", config={"url": url})
    await n.send(NotifierEvent(type="session_idle", title="t", message="m"))
    assert called == []
    assert "error=invalid_url" in caplog.text
    assert "synthetic-userinfo" not in caplog.text
    assert "synthetic-password" not in caplog.text


@pytest.mark.asyncio
async def test_webhook_blocks_hostname_resolving_to_private_ip(monkeypatch, caplog):
    import socket

    called = []
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
        ],
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: called.append(kwargs))
    caplog.set_level(logging.WARNING)
    await WebhookNotifier(id="w-dns", label="DNS", config={"url": "https://rebind.example/wh"}).send(
        NotifierEvent(type="session_idle", title="t", message="m")
    )
    assert called == []
    assert "error=invalid_url" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolved_ips",
    [
        ["93.184.216.34", "100.64.0.1"],
        ["93.184.216.34", "::ffff:100.64.0.1"],
        ["93.184.216.34", "fec0::1"],
        ["fe80::1%eth0"],
    ],
    ids=["cgnat", "ipv4-mapped-cgnat", "ipv6-site-local", "scoped-link-local"],
)
async def test_webhook_blocks_hostname_resolving_to_non_global_ip(monkeypatch, caplog, resolved_ips):
    import socket

    import httpcore

    dialed = []

    async def spy_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        dialed.append((host, port))
        raise httpcore.ConnectError("unexpected dial")

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", spy_connect)
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in resolved_ips
        ],
    )
    caplog.set_level(logging.WARNING)
    await WebhookNotifier(id="w-dns-ng", label="DNS", config={"url": "https://rebind.example/wh"}).send(
        NotifierEvent(type="session_idle", title="t", message="m")
    )
    assert dialed == []
    assert "error=invalid_url" in caplog.text


@pytest.mark.asyncio
async def test_webhook_blocks_empty_dns_resolution(monkeypatch, caplog):
    import socket

    import httpcore

    dialed = []

    async def spy_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        dialed.append((host, port))
        raise httpcore.ConnectError("unexpected dial")

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", spy_connect)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, type=0: [])
    caplog.set_level(logging.WARNING)
    await WebhookNotifier(id="w-empty-dns", label="Empty", config={"url": "https://empty.example/wh"}).send(
        NotifierEvent(type="session_idle", title="t", message="m")
    )
    assert dialed == []
    assert "error=network_error" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("domain", "expected"), [
    ("hooks.example.com", "hooks.example.com"),
    ("faß.test", "xn--fa-hia.test"),
])
async def test_public_webhook_pins_resolved_ip_and_ignores_env_proxy(monkeypatch, domain, expected):
    import socket

    import httpcore

    received: list[str] = []
    proxy_hits: list[bytes] = []
    dialed: list[tuple[str, int]] = []
    lookup_count = 0

    async def target_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            received.append(headers.decode("latin-1"))
            content_length = next(
                int(v) for line in headers.splitlines()[1:]
                for k, _, v in [line.partition(b":")] if k.lower() == b"content-length"
            )
            await reader.readexactly(content_length)
            writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def proxy_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            proxy_hits.append(await reader.readline())
            writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with (
        await asyncio.start_server(target_handler, "127.0.0.1", 0) as target_srv,
        await asyncio.start_server(proxy_handler, "127.0.0.1", 0) as proxy_srv,
    ):
        target_port = target_srv.sockets[0].getsockname()[1]
        proxy_port = proxy_srv.sockets[0].getsockname()[1]
        real_connect_tcp = httpcore.AnyIOBackend.connect_tcp

        async def recording_connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            dialed.append((host, port))
            dest = "127.0.0.1" if host == "93.184.216.34" else host
            return await real_connect_tcp(
                self, dest, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
            )

        def rebinding_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            nonlocal lookup_count
            assert host == expected
            lookup_count += 1
            ip = "93.184.216.34" if lookup_count == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", recording_connect_tcp)
        monkeypatch.setattr(socket, "getaddrinfo", rebinding_getaddrinfo)
        for env_name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(env_name, f"http://127.0.0.1:{proxy_port}")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)

        notifier = WebhookNotifier(
            id="w-pin", label="Pin",
            config={"url": f"http://{domain}:{target_port}/hook"},
        )
        await notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))

    assert lookup_count == 1
    assert dialed == [("93.184.216.34", target_port)]
    assert proxy_hits == []
    assert len(received) == 1
    assert f"Host: {expected}:{target_port}\r\n" in received[0]


def _make_ca_and_leaf(tmp_path, label: str, dns_name: str, issuer=None):
    """Create a self-signed CA (or reuse issuer) and a leaf cert for dns_name in tmp_path."""
    import shutil
    import subprocess
    from datetime import timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = datetime.now(UTC)
    if issuer is None:
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        ca_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Octopus Test CA {label}")])
        ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(ca_subject)
            .issuer_name(ca_subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=7))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(ca_ski, critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        ca_file = tmp_path / f"ca-{label}.pem"
        ca_file.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
        ca_dir = tmp_path / f"ca-dir-{label}"
        ca_dir.mkdir(exist_ok=True)
        openssl = shutil.which("openssl")
        if openssl is None:
            pytest.fail("openssl binary is required to build SSL_CERT_DIR subject hashes")
        subject_hash = subprocess.check_output(
            [openssl, "x509", "-in", str(ca_file), "-subject_hash", "-noout"], text=True,
        ).strip()
        (ca_dir / f"{subject_hash}.0").write_bytes(ca_file.read_bytes())
        issuer_key, issuer_subject = ca_key, ca_subject
    else:
        ca_file, ca_dir, issuer_key, issuer_subject = issuer

    import ipaddress

    try:
        san_entry: x509.GeneralName = x509.IPAddress(ipaddress.ip_address(dns_name))
    except ValueError:
        san_entry = x509.DNSName(dns_name)

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns_name)])
    issuer_ski = x509.SubjectKeyIdentifier.from_public_key(issuer_key.public_key())
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_subject)
        .issuer_name(issuer_subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([san_entry]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(issuer_ski), critical=False)
        .sign(issuer_key, hashes.SHA256())
    )

    cert_file = tmp_path / f"leaf-{label}-{dns_name}.pem"
    key_file = tmp_path / f"leaf-{label}-{dns_name}.key"
    cert_file.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    return ca_file, ca_dir, cert_file, key_file, (ca_file, ca_dir, issuer_key, issuer_subject)


def _make_server_ssl_context(cert_file, key_file, sni_log: list[str | None] | None = None):
    import ssl

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    if sni_log is not None:
        ctx.sni_callback = lambda _sock, server_name, _ctx: sni_log.append(server_name) or None
    return ctx


def _clear_proxy_and_ca_env(monkeypatch) -> None:
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        "SSL_CERT_FILE", "SSL_CERT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)


async def _start_webhook_server(ssl_ctx=None, status: bytes = b"204 No Content", extra_headers: bytes = b"", disconnect: bool = False, delay: float = 0.0):
    posts: list[str] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            content_length = next(
                int(v) for line in headers.splitlines()[1:]
                for k, _, v in [line.partition(b":")] if k.lower() == b"content-length"
            )
            await reader.readexactly(content_length)
            posts.append(headers.decode("latin-1"))
            if delay:
                await asyncio.sleep(delay)
            if disconnect:
                return
            writer.write(
                b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n" + extra_headers + b"Connection: close\r\n\r\n"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=ssl_ctx)
    return server, posts


@pytest.mark.asyncio
async def test_webhook_blocks_dns_gaierror_with_zero_dials(monkeypatch, caplog):
    import socket

    import httpcore

    from server.config import settings

    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    dialed = []

    async def spy_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        dialed.append((host, port))
        raise httpcore.ConnectError("unexpected dial")

    def failing_gai(host, port, type=0):
        raise socket.gaierror(socket.EAI_NONAME, "name resolution failed")

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", spy_connect)
    monkeypatch.setattr(socket, "getaddrinfo", failing_gai)
    caplog.set_level(logging.WARNING)
    await WebhookNotifier(id="w-gai", label="GAI", config={"url": "https://missing.example/wh"}).send(
        NotifierEvent(type="session_idle", title="t", message="m")
    )
    assert dialed == []
    assert "error=network_error" in caplog.text


@pytest.mark.asyncio
async def test_public_https_pins_ip_preserves_sni_host_and_verifies_cert(tmp_path, monkeypatch, caplog):
    import socket

    import httpcore

    from server.config import settings

    _clear_proxy_and_ca_env(monkeypatch)
    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    ca_file, _ca_dir, good_cert, good_key, issuer = _make_ca_and_leaf(tmp_path, "tls", "hooks.example.com")
    _ca_file2, _ca_dir2, wrong_cert, wrong_key, _ = _make_ca_and_leaf(
        tmp_path, "wrong", "wrong.example.com", issuer=issuer,
    )
    sni_seen: list[str | None] = []
    good_srv, good_posts = await _start_webhook_server(_make_server_ssl_context(good_cert, good_key, sni_seen))
    bad_srv, bad_posts = await _start_webhook_server(_make_server_ssl_context(wrong_cert, wrong_key))
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))

    dialed: list[tuple[str, int]] = []
    lookup_count = 0
    real_connect_tcp = httpcore.AnyIOBackend.connect_tcp

    async def route_test_ip(self, host, port, timeout=None, local_address=None, socket_options=None):
        dialed.append((host, port))
        dest = "127.0.0.1" if host == "93.184.216.34" else host
        return await real_connect_tcp(
            self, dest, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
        )

    def rebinding_gai(host, port, type=0):
        nonlocal lookup_count
        lookup_count += 1
        ip = "93.184.216.34" if lookup_count == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", route_test_ip)
    monkeypatch.setattr(socket, "getaddrinfo", rebinding_gai)
    caplog.set_level(logging.DEBUG)

    async with good_srv, bad_srv:
        good_port = good_srv.sockets[0].getsockname()[1]
        bad_port = bad_srv.sockets[0].getsockname()[1]
        notifier = WebhookNotifier(
            id="w-https", label="HTTPS",
            config={"url": f"https://hooks.example.com:{good_port}/secret-path?token=supersecret"},
        )
        # First send pins 93.184.216.34, preserves SNI and Host header, delivers once.
        await notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
        assert lookup_count == 1
        assert dialed == [("93.184.216.34", good_port)]
        assert sni_seen == ["hooks.example.com"]
        assert len(good_posts) == 1
        assert f"Host: hooks.example.com:{good_port}\r\n" in good_posts[0]

        # Second send re-resolves to 127.0.0.1 and is blocked with zero new dials.
        caplog.clear()
        await notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
        assert lookup_count == 2
        assert dialed == [("93.184.216.34", good_port)]
        assert "error=invalid_url" in caplog.text

        # Mismatched certificate hostname fails TLS verification.
        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
        )
        caplog.clear()
        bad_notifier = WebhookNotifier(
            id="w-mismatch", label="Mismatch",
            config={"url": f"https://hooks.example.com:{bad_port}/secret-path?token=supersecret"},
        )
        await bad_notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
        assert bad_posts == []
        assert "error=network_error" in caplog.text

    assert "secret-path" not in caplog.text
    assert "supersecret" not in caplog.text


@pytest.mark.asyncio
async def test_public_https_ca_trust_env_precedence_and_invalid_file(tmp_path, monkeypatch, caplog):
    import socket

    import certifi
    import httpcore

    from server.config import settings

    _clear_proxy_and_ca_env(monkeypatch)
    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    ca_a, _dir_a, cert_a, key_a, _ = _make_ca_and_leaf(tmp_path, "a", "hooks.example.com")
    ca_b, dir_b, cert_b, key_b, _ = _make_ca_and_leaf(tmp_path, "b", "hooks.example.com")
    real_connect_tcp = httpcore.AnyIOBackend.connect_tcp
    dialed: list[tuple[str, int]] = []

    async def route_test_ip(self, host, port, timeout=None, local_address=None, socket_options=None):
        dialed.append((host, port))
        dest = "127.0.0.1" if host == "93.184.216.34" else host
        return await real_connect_tcp(
            self, dest, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
        )

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", route_test_ip)
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    srv_a, posts_a = await _start_webhook_server(_make_server_ssl_context(cert_a, key_a))
    srv_b, posts_b = await _start_webhook_server(_make_server_ssl_context(cert_b, key_b))
    event = NotifierEvent(type="session_idle", title="t", message="m")
    caplog.set_level(logging.WARNING)

    async with srv_a, srv_b:
        port_a = srv_a.sockets[0].getsockname()[1]
        port_b = srv_b.sockets[0].getsockname()[1]
        hook_a = WebhookNotifier(id="ca-a", label="A", config={"url": f"https://hooks.example.com:{port_a}/hook"})
        hook_b = WebhookNotifier(id="ca-b", label="B", config={"url": f"https://hooks.example.com:{port_b}/hook"})

        # Default (no env vars): self-signed CA fails; certifi.where fallback succeeds.
        await hook_a.send(event)
        assert posts_a == []
        monkeypatch.setattr(certifi, "where", lambda: str(ca_a))
        await hook_a.send(event)
        assert len(posts_a) == 1

        # SSL_CERT_FILE only: trusts CA A, rejects CA B.
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_a))
        await hook_a.send(event)
        await hook_b.send(event)
        assert len(posts_a) == 2 and posts_b == []

        # SSL_CERT_DIR only (with SSL_CERT_FILE empty): trusts CA B, rejects CA A.
        monkeypatch.setenv("SSL_CERT_FILE", "")
        monkeypatch.setenv("SSL_CERT_DIR", str(dir_b))
        await hook_a.send(event)
        await hook_b.send(event)
        assert len(posts_a) == 2 and len(posts_b) == 1

        # Both set: SSL_CERT_FILE (CA A) takes precedence over SSL_CERT_DIR (CA B).
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_a))
        monkeypatch.setenv("SSL_CERT_DIR", str(dir_b))
        await hook_a.send(event)
        await hook_b.send(event)
        assert len(posts_a) == 3 and len(posts_b) == 1

        # Invalid SSL_CERT_FILE (missing & corrupt) fails like httpx.AsyncClient(trust_env=True) with zero dials.
        for bad_path in (tmp_path / "missing-ca.pem", tmp_path / "corrupt-ca.pem"):
            if bad_path.name == "corrupt-ca.pem":
                bad_path.write_text("not a pem certificate")
            monkeypatch.setenv("SSL_CERT_FILE", str(bad_path))
            with pytest.raises((FileNotFoundError, OSError)):
                httpx.create_ssl_context(verify=True, trust_env=True)
            dialed.clear()
            caplog.clear()
            await hook_a.send(event)
            assert dialed == []
            assert "error=send_error" in caplog.text
            assert str(bad_path) not in caplog.text


@pytest.mark.asyncio
async def test_public_direct_failure_does_not_fallback_to_proxy(monkeypatch, caplog):
    import socket

    import httpcore

    from server.config import settings

    _clear_proxy_and_ca_env(monkeypatch)
    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    proxy_hits: list[bytes] = []

    async def proxy_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            proxy_hits.append(await reader.readline())
            writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(proxy_handler, "127.0.0.1", 0) as proxy_srv:
        proxy_port = proxy_srv.sockets[0].getsockname()[1]

        async def refuse_direct(self, host, port, timeout=None, local_address=None, socket_options=None):
            raise httpcore.ConnectError("unreachable direct")

        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", refuse_direct)
        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
        caplog.set_level(logging.WARNING)
        await WebhookNotifier(id="w-noproxy", label="NP", config={"url": "http://hooks.example.com:8080/hook"}).send(
            NotifierEvent(type="session_idle", title="t", message="m")
        )

    assert proxy_hits == []
    assert "error=network_error" in caplog.text


@pytest.mark.asyncio
async def test_private_webhook_keeps_proxy_and_tls_verification(tmp_path, monkeypatch, caplog):
    from server.config import settings

    _clear_proxy_and_ca_env(monkeypatch)
    monkeypatch.setattr(settings, "allow_private_webhooks", True)
    proxy_hits: list[str] = []

    async def proxy_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            proxy_hits.append((await reader.readline()).decode("latin-1").strip())
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    ca_file, _ca_dir, cert_file, key_file, _ = _make_ca_and_leaf(tmp_path, "priv", "127.0.0.1")
    tls_srv, tls_posts = await _start_webhook_server(_make_server_ssl_context(cert_file, key_file))

    async with await asyncio.start_server(proxy_handler, "127.0.0.1", 0) as proxy_srv, tls_srv:
        proxy_port = proxy_srv.sockets[0].getsockname()[1]
        tls_port = tls_srv.sockets[0].getsockname()[1]
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
        await WebhookNotifier(id="w-priv-proxy", label="PP", config={"url": "http://127.0.0.1:9999/hook"}).send(
            NotifierEvent(type="session_idle", title="t", message="m")
        )
        await WebhookNotifier(id="w-idna", label="IDNA", config={"url": "http://faß.test/hook"}).send(
            NotifierEvent(type="session_idle", title="t", message="m")
        )
        assert proxy_hits == ["POST http://127.0.0.1:9999/hook HTTP/1.1", "POST http://xn--fa-hia.test/hook HTTP/1.1"]

        # Private HTTPS still verifies TLS and honors SSL_CERT_FILE.
        monkeypatch.delenv("HTTP_PROXY", raising=False)
        caplog.set_level(logging.WARNING)
        tls_hook = WebhookNotifier(id="w-priv-tls", label="PT", config={"url": f"https://127.0.0.1:{tls_port}/hook"})
        await tls_hook.send(NotifierEvent(type="session_idle", title="t", message="m"))
        assert tls_posts == []
        assert "error=network_error" in caplog.text
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
        await tls_hook.send(NotifierEvent(type="session_idle", title="t", message="m"))
        assert len(tls_posts) == 1


@pytest.mark.asyncio
async def test_public_webhook_multi_address_failover_only_before_request(monkeypatch, caplog):
    import socket

    import httpcore

    from server.config import settings

    _clear_proxy_and_ca_env(monkeypatch)
    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    real_connect_tcp = httpcore.AnyIOBackend.connect_tcp
    good_srv, good_posts = await _start_webhook_server()
    drop_srv, drop_posts = await _start_webhook_server(disconnect=True)
    hang_srv, hang_posts = await _start_webhook_server(delay=1.5)
    dialed: list[str] = []

    async with good_srv, drop_srv, hang_srv:
        good_port = good_srv.sockets[0].getsockname()[1]
        drop_port = drop_srv.sockets[0].getsockname()[1]
        hang_port = hang_srv.sockets[0].getsockname()[1]

        # 1. Failover succeeds when the first IP refuses TCP before any request is sent.
        async def fail_first_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
            dialed.append(host)
            if host == "93.184.216.34":
                raise httpcore.ConnectError("connection refused")
            return await real_connect_tcp(
                self, "127.0.0.1", port, timeout=timeout, local_address=local_address, socket_options=socket_options,
            )

        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", fail_first_connect)
        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda host, port, type=0: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", port)),
            ],
        )
        await WebhookNotifier(id="w-fo", label="FO", config={"url": f"http://hooks.example.com:{good_port}/hook"}).send(
            NotifierEvent(type="session_idle", title="t", message="m")
        )
        assert dialed == ["93.184.216.34", "93.184.216.35"]
        assert len(good_posts) == 1

        # 2. Does NOT retry or switch after TCP connects and server disconnects mid-POST.
        dialed.clear()
        caplog.clear()

        async def route_both(self, host, port, timeout=None, local_address=None, socket_options=None):
            dialed.append(host)
            return await real_connect_tcp(
                self, "127.0.0.1", port, timeout=timeout, local_address=local_address, socket_options=socket_options,
            )

        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", route_both)
        caplog.set_level(logging.WARNING)
        await WebhookNotifier(id="w-drop", label="Drop", config={"url": f"http://hooks.example.com:{drop_port}/hook"}).send(
            NotifierEvent(type="session_idle", title="t", message="m")
        )
        assert dialed == ["93.184.216.34"]
        assert len(drop_posts) == 1
        assert "error=protocol_error" in caplog.text

        # 3. Does NOT retry or switch after read timeout on an accepted POST.
        dialed.clear()
        caplog.clear()
        notifier = WebhookNotifier(id="w-hang", label="Hang", config={"url": f"http://hooks.example.com:{hang_port}/hook"})
        monkeypatch.setattr(notifier, "TIMEOUT_SECONDS", 0.2)
        await notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
        assert dialed == ["93.184.216.34"]
        assert len(hang_posts) == 1
        assert "error=timeout" in caplog.text


@pytest.mark.asyncio
async def test_public_webhook_blocks_redirects_and_redacts_logs(monkeypatch, caplog):
    import socket

    import httpcore

    from server.config import settings

    _clear_proxy_and_ca_env(monkeypatch)
    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    redirect_srv, redirect_posts = await _start_webhook_server()
    async with redirect_srv:
        redirect_port = redirect_srv.sockets[0].getsockname()[1]
        origin_srv, origin_posts = await _start_webhook_server(
            status=b"302 Found",
            extra_headers=f"Location: http://127.0.0.1:{redirect_port}/redirect-secret\r\n".encode(),
        )
        async with origin_srv:
            origin_port = origin_srv.sockets[0].getsockname()[1]
            real_connect_tcp = httpcore.AnyIOBackend.connect_tcp

            async def route_test_ip(self, host, port, timeout=None, local_address=None, socket_options=None):
                dest = "127.0.0.1" if host == "93.184.216.34" else host
                return await real_connect_tcp(
                    self, dest, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
                )

            monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", route_test_ip)
            monkeypatch.setattr(
                socket, "getaddrinfo",
                lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
            )
            caplog.set_level(logging.DEBUG)
            await WebhookNotifier(
                id="w-redir", label="Redir",
                config={"url": f"http://hooks.example.com:{origin_port}/secret-path?token=supersecret"},
            ).send(NotifierEvent(type="session_idle", title="t", message="m"))

    assert len(origin_posts) == 1
    assert redirect_posts == []
    assert "Webhook w-redir event=session_idle method=POST status=302" in caplog.text
    for secret in ("secret-path", "supersecret", "redirect-secret"):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_public_webhook_preparation_consumes_connect_budget(monkeypatch, caplog):
    import socket
    from types import SimpleNamespace

    import httpcore

    from server.notifiers import webhook

    _clear_proxy_and_ca_env(monkeypatch)
    monkeypatch.setattr(webhook.settings, "allow_private_webhooks", False)
    now = 100.0
    monkeypatch.setattr(webhook, "time", SimpleNamespace(monotonic=lambda: now))
    dialed = []

    def resolve(host, port, type=0):
        nonlocal now
        now += 4.9
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    create_context = httpx.create_ssl_context

    def prepare(**kwargs):
        nonlocal now
        now += 0.2
        return create_context(**kwargs)

    async def connect(self, host, **kwargs):
        dialed.append(host)
        raise httpcore.ConnectError("unexpected dial")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx, "create_ssl_context", prepare)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    notifier = WebhookNotifier(id="w-budget", label="Budget", config={"url": "https://slow.example/hook"})
    await notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
    assert now > 105
    assert dialed == []
    assert "error=timeout" in caplog.text


@pytest.mark.asyncio
async def test_public_webhook_dns_and_connect_timeouts(monkeypatch, caplog):
    import socket
    import time

    import httpcore

    from server.config import settings

    _clear_proxy_and_ca_env(monkeypatch)
    monkeypatch.setattr(settings, "allow_private_webhooks", False)
    dialed: list[str] = []

    def slow_gai(host, port, type=0):
        time.sleep(0.5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    async def spy_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        dialed.append(host)
        raise httpcore.ConnectError("unexpected dial")

    monkeypatch.setattr(socket, "getaddrinfo", slow_gai)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", spy_connect)
    caplog.set_level(logging.WARNING)
    dns_notifier = WebhookNotifier(id="w-dnsto", label="DNSTO", config={"url": "https://slow.example/hook"})
    monkeypatch.setattr(dns_notifier, "TIMEOUT_SECONDS", 0.1)
    await dns_notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
    assert dialed == []
    assert "error=timeout" in caplog.text

    # Connect timeout is shared across multiple dead candidate IPs.
    caplog.clear()
    connect_attempts: list[float | None] = []

    async def hanging_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        connect_attempts.append(timeout)
        await asyncio.sleep(0.25)
        raise httpcore.ConnectTimeout("timed out")

    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.36", port)),
        ],
    )
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", hanging_connect)
    conn_notifier = WebhookNotifier(id="w-connto", label="CONNTO", config={"url": "http://dead.example/hook"})
    monkeypatch.setattr(conn_notifier, "TIMEOUT_SECONDS", 0.2)
    await conn_notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
    assert len(connect_attempts) == 1
    assert connect_attempts[0] is not None and connect_attempts[0] <= 0.2
    assert "error=timeout" in caplog.text


@pytest.mark.asyncio
async def test_webhook_allows_private_target_only_when_opted_in(monkeypatch):
    from server.config import settings

    posted = []
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda req: posted.append(str(req.url)) or httpx.Response(204)),
            **kwargs,
        ),
    )
    notifier = WebhookNotifier(id="w-local", label="Local", config={"url": "http://127.0.0.1:9999/hook"})
    await notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
    assert posted == []
    monkeypatch.setattr(settings, "allow_private_webhooks", True)
    await notifier.send(NotifierEvent(type="session_idle", title="t", message="m"))
    assert posted == ["http://127.0.0.1:9999/hook"]


@pytest.mark.asyncio
async def test_webhook_skips_when_no_url(caplog):
    n = WebhookNotifier(id="w", label="L", config={})
    await n.send(NotifierEvent(type="x", title="t", message="m"))
    # No exception, just a logged warning.
    assert any("no URL" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_session_manager_fires_idle_notification(monkeypatch):
    """When a session's queue drains, the wired notifier_manager is called."""
    from server.session_manager import Session, SessionManager

    sm = SessionManager()
    fake_mgr = AsyncMock()
    sm.set_notifier_manager(fake_mgr)

    # The webhook belongs to this owner, including when dispatch is paused.
    session = Session(id="s-1", name="My session", working_dir="/tmp", user_id="u-1")
    await sm._fire_session_idle_notification(session)

    fake_mgr.fire.assert_awaited_once()
    fired_event = fake_mgr.fire.call_args.args[0]
    assert fired_event.type == "session_idle"
    assert fired_event.session_id == "s-1"
    assert fired_event.session_name == "My session"
    assert fake_mgr.fire.call_args.args[1] == "u-1"
