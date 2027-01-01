"""Sapphire query selection and Wiki protection at the application HTTP boundary."""

import asyncio
import fcntl
import gzip
import json
import shlex
import sys
import uuid
import zlib
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from starlette.middleware.cors import CORSMiddleware

from server import deps
from server.app_backends import BackendCapacityError, backend_supervisor
from server.applications import ApplicationManager, app_scope_token
from server.database import Database
from server.main import app
from server.routers import applications as app_router
from server.routers import wiki as wiki_router
from server.session_manager import SessionManager
from server.users import UserManager
from server.wiki import app_bridge
from server.wiki.registry import WikiRegistry

# An isolated, real HTTP backend. Its query and revision selection match the
# supported Sapphire server; it also reports the protection present at dispatch.
_BACKEND = r'''
import fcntl
import hashlib
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlsplit

data = Path(os.environ["APP_DATA_DIR"])
state = Path((data / "test-state").read_text())
(data / "started").write_text("started")

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.respond(404 if urlsplit(self.path).path == "/api/missing" else 200, {"ordinary": True})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length", "0")))
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        vault = query.get("vault", [""])[0]
        journal = state / "external-change.json"
        with (state / "vault.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = False
            except BlockingIOError:
                locked = True
        observed = {
            "vault": vault, "locked": locked,
            "journal": json.loads(journal.read_text()) if journal.exists() else None,
            "path": self.path, "body": raw.hex(),
            "authorization": self.headers.get("authorization"),
            "cookie": self.headers.get("cookie"),
        }
        (data / "dispatched").write_text(json.dumps(observed))
        vaults = json.loads((data / "registry.json").read_text())["vaults"]
        endpoint = parsed.path.removeprefix("/api/").strip("/")
        if endpoint != "save" or not any(v["id"] == vault for v in vaults):
            return self.respond(404, {"observed": observed})
        body = json.loads(raw)
        path = data / "vaults" / vault / "repo" / body["path"]
        expected = body.get("revision")
        if expected is None:
            return self.respond(400, {"observed": observed})
        if (path.exists() and expected != hashlib.sha256(path.read_bytes()).hexdigest()) or (not path.exists() and expected):
            return self.respond(409, {"observed": observed})
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name("." + path.name + ".sapphire-tmp")
        temporary.write_bytes(body["content"].encode())
        temporary.replace(path)
        self.respond(200, {"revision": hashlib.sha256(path.read_bytes()).hexdigest(), "observed": observed})

    def respond(self, status, payload):
        wire = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        if urlsplit(self.path).path == "/api/missing":
            self.send_header("Cache-Control", "public")
            self.send_header("Cache-Control", "max-age=600")
            self.send_header("Access-Control-Allow-Origin", "https://upstream-one.example")
            self.send_header("Access-Control-Allow-Origin", "https://upstream-two.example")
            self.send_header("Vary", "*")
        cookie_action = parse_qs(urlsplit(self.path).query).get("cookie-action")
        if cookie_action:
            if "X-Octopus-App-Token" in self.headers:
                self.send_header("X-Saw-Credential", "yes")
            self.send_header("Set-Cookie", "octopus_app_token=bad; Path=/apps")
            self.send_header("Set-Cookie", " \tOcToPuS_App_Token \t=; Max-Age=0; Path=/")
            self.send_header("Connection", "X-Drop, keep-alive")
            self.send_header("Connection", "x-OTHER")
            self.send_header("X-Drop", "local")
            self.send_header("X-Other", "other")
            for key, value in self.headers.items():
                if key.lower().startswith("x-in-"):
                    self.send_header("X-Seen", key.lower() + "=" + value)
            expiry = ("Wed, 01 Jan 2020 00:00:00 GMT" if cookie_action == ["clear"]
                      else "Thu, 01 Jan 2099 00:00:00 GMT")
            self.send_header("Set-Cookie", f"theme=dark; Expires={expiry}; Path=/")
            self.send_header("X-App-Tag", "café, first")
            self.send_header("Vary", "Accept-Language")
            self.send_header("Set-Cookie", f"density=compact; Expires={expiry}; Path=/")
            self.send_header("X-App-Tag", "second")
            self.send_header("Vary", "Origin" if cookie_action == ["set"] else "Accept")
            self.send_header("Connection", "close")
            self.send_header("Keep-Alive", "timeout=5")
            self.send_header("Trailer", "X-Checksum")
            self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)

    def log_message(self, *args):
        pass

HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
'''


@pytest.fixture
async def sapphire_proxy(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "octopus.db"))
    await db.initialize()
    users = UserManager(db)
    deps.set_user_manager(users)
    owner = await users.create_user(username="owner", password="test-password")
    token = await users.issue_token(owner["id"])
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    manager = ApplicationManager()
    manager.bind(SessionManager(), db)
    monkeypatch.setattr(app_router, "_manager", manager)
    registry = WikiRegistry()
    monkeypatch.setattr(app_bridge, "registry", registry)
    monkeypatch.setattr(wiki_router, "registry", registry)
    app_id = uuid.uuid4().hex
    app_dir = tmp_path / "sapphire"
    app_dir.mkdir()
    data = tmp_path / "sapphire.data"
    root = data / "vaults" / "obv" / "repo"
    root.mkdir(parents=True)
    original = "# 原文\r\nExact source bytes.\r\n".encode()
    (root / "note.md").write_bytes(original)
    (data / "registry.json").write_text(json.dumps({"vaults": [{"id": "obv"}]}))
    now = datetime.now(UTC).isoformat()
    await db.save_application(
        app_id=app_id, name="Sapphire", app_dir=str(app_dir),
        user_id=owner["id"], created_at=now, updated_at=now,
    )
    registry.configure(owner["id"], root, "curator", app_id)
    state = registry.state(owner["id"])
    (data / "test-state").write_text(str(state))
    (app_dir / "server.py").write_text(_BACKEND)
    start = app_dir / "start.sh"
    start.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} server.py\n")
    start.chmod(0o700)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield {
                "client": client, "headers": headers, "token": token, "db": db,
                "users": users, "owner": owner["id"], "id": app_id,
                "root": root, "data": data, "state": state, "original": original,
                "base": f"/apps/{app_id}",
            }
    finally:
        await backend_supervisor.stop(app_id)
        registry.close()
        manager.shutdown()
        await db.close()


@pytest.mark.parametrize(("managed", "endpoint"), [
    pytest.param(False, "data", id="ordinary"),
    pytest.param(False, "data%3F/", id="ordinary-encoded-punctuation"),
    pytest.param(True, "save", id="wiki"),
    pytest.param(True, "save;v=1", id="wiki-path-parameters"),
])
async def test_proxy_preserves_repeated_response_fields_and_applies_each_cookie(sapphire_proxy, managed, endpoint):
    ctx = sapphire_proxy
    path = f"{ctx['base']}/api/{endpoint}"
    starts = []

    async def capture(scope, receive, send):
        async def capture_send(message):
            if message["type"] == "http.response.start":
                starts.append(list(message["headers"]))
            await send(message)

        await app(scope, receive, capture_send)

    async with AsyncClient(
        transport=ASGITransport(app=capture),
        base_url="http://test",
        headers={**ctx["headers"], "Accept-Encoding": "gzip"},
    ) as client:
        fields_in = [
            ("X-Octopus-App-Token", app_scope_token(uuid.uuid4().hex)),
            ("Connection", "keep-alive, X-In-Drop"), ("x-in-ok", "first"),
            ("x-in-drop", "local"), ("x-in-other", "other"),
            ("Connection", "X-IN-OTHER"), ("x-in-second", "two"), ("x-in-ok", "last"),
        ]
        revision = (await client.get("/api/wiki/read", params={"doc": "note.md"})).json()["revision"] if managed else None
        for action, expiry, cookies in (
            ("set", b"Thu, 01 Jan 2099 00:00:00 GMT", {"theme": "dark", "density": "compact"}),
            ("clear", b"Wed, 01 Jan 2020 00:00:00 GMT", {}),
        ):
            if managed:
                response = await client.post(
                    path, params={"vault": "obv", "cookie-action": action}, headers=fields_in,
                    json={"path": "note.md", "content": f"# {action}\n" + "body\n" * 300, "revision": revision},
                )
            else:
                response = await client.get(path, params={"cookie-action": action}, headers=fields_in)
            assert response.status_code == 200, response.text
            if managed:
                revision = response.json()["revision"]
                observed = response.json()["observed"]
                assert observed["locked"] and observed["journal"]["reason"] == "save"
                assert observed["path"].split("?")[0] == f"/api/{endpoint}"
                assert len(response.content) > 1024
                assert response.headers["content-length"] == str(len(response.content))
            else:
                assert "content-length" not in response.headers
            raw = starts[-1]
            assert "x-saw-credential" not in response.headers
            assert response.headers.get_list("x-seen") == ["x-in-ok=first", "x-in-second=two", "x-in-ok=last"]
            assert "x-drop" not in response.headers and "x-other" not in response.headers
            fields = [
                (b"set-cookie", b"theme=dark; Expires=" + expiry + b"; Path=/"),
                (b"x-app-tag", b"caf\xe9, first"),
                (b"vary", b"Accept-Language"),
                (b"set-cookie", b"density=compact; Expires=" + expiry + b"; Path=/"),
                (b"x-app-tag", b"second"),
                (b"vary", b"Origin" if action == "set" else b"Accept"),
            ]
            if action == "clear":
                fields.append((b"vary", b"Origin"))
            assert [(key, value) for key, value in raw if key in {b"set-cookie", b"x-app-tag", b"vary"}] == fields
            assert not {b"connection", b"keep-alive", b"trailer", b"content-encoding"}.intersection(
                key for key, _ in raw
            )
            assert dict(client.cookies) == cookies


@pytest.mark.parametrize("endpoint", ["save", "ordinary"])
async def test_proxy_stops_chunked_upload_before_dispatch(sapphire_proxy, monkeypatch, endpoint):
    ctx = sapphire_proxy
    monkeypatch.setattr(app_router, "MAX_PROXY_REQUEST_BYTES", 8)
    chunks = iter([b"12345678", b"9", b"unread"])

    async def upload():
        for chunk in chunks:
            yield chunk

    response = await ctx["client"].post(
        f"{ctx['base']}/api/{endpoint}?vault=obv", headers=ctx["headers"], content=upload(),
    )
    assert response.status_code == 413
    assert list(chunks) == [b"unread"]
    assert not (ctx["data"] / "dispatched").exists()
    assert not (ctx["state"] / "external-change.json").exists()
    assert not backend_supervisor.drain_blockers()


async def test_proxy_preserves_service_cors_and_404_cache_policy(sapphire_proxy, monkeypatch):
    ctx = sapphire_proxy
    client, path = ctx["client"], ctx["base"] + "/api/missing"
    allowed = "https://allowed.example"
    denied = "https://unlisted.example"
    cors = next(middleware for middleware in app.user_middleware if issubclass(middleware.cls, CORSMiddleware))
    monkeypatch.setitem(cors.kwargs, "allow_origins", [allowed])
    monkeypatch.setattr(app, "middleware_stack", None)

    for origin, status in ((allowed, 200), (denied, 400)):
        preflight = await client.options(path, headers={
            "Origin": origin, "Access-Control-Request-Method": "GET",
        })
        assert preflight.status_code == status
        assert preflight.headers.get("access-control-allow-origin") == (allowed if origin == allowed else None)
    assert not (ctx["data"] / "started").exists()

    for origin, expected in (
        (allowed, [allowed]),
        (denied, ["https://upstream-one.example", "https://upstream-two.example"]),
    ):
        response = await client.get(path, headers={**ctx["headers"], "Origin": origin})
        assert response.status_code == 404
        assert response.headers.get_list("cache-control") == ["no-store"]
        assert response.headers.get_list("access-control-allow-origin") == expected
        assert response.headers.get_list("vary") == ["*"]


async def test_client_construction_failure_releases_original_wiki_write(sapphire_proxy, monkeypatch):
    ctx = sapphire_proxy
    client, headers = ctx["client"], ctx["headers"]
    url = ctx["base"] + "/api/save?vault=obv"
    original = (await client.get("/api/wiki/read", headers=headers, params={"doc": "note.md"})).json()
    body = {"path": "note.md", "content": "# Recovered write\n", "revision": original["revision"]}
    journal = ctx["state"] / "external-change.json"
    registry = app_bridge.registry
    original_use = None

    def fail_construction(**kwargs):
        nonlocal original_use
        state = backend_supervisor.get(ctx["id"])
        original_use, = state._uses
        assert original_use.target.process is state.process
        assert state.process is not None and state.process.returncode is None
        assert journal.is_file()
        assert registry.drain_blockers() == ("Wiki Store still owns operations or observer cleanup",)
        raise RuntimeError("HTTP client construction failed")

    try:
        with monkeypatch.context() as failure:
            failure.setattr(httpx, "AsyncClient", fail_construction)
            with pytest.raises(RuntimeError, match="HTTP client construction failed"):
                await client.post(url, headers=headers, json=body)
        assert original_use is not None and original_use.retired
        process = original_use.target.process
        assert backend_supervisor.get(ctx["id"]).process is process
        assert process.returncode is None
        assert not (ctx["data"] / "dispatched").exists()
        assert (ctx["root"] / "note.md").read_bytes() == ctx["original"]
        assert not app_bridge.drain_blockers()
        assert not journal.exists()
        assert not registry.drain_blockers()
        assert not backend_supervisor.drain_blockers()
        with (ctx["state"] / "vault.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        response = await asyncio.wait_for(client.post(url, headers=headers, json=body), 4)
        assert response.status_code == 200, response.text
        assert response.json()["observed"]["locked"] is True
        assert backend_supervisor.get(ctx["id"]).process is process
        assert (ctx["root"] / "note.md").read_text() == body["content"]
    finally:
        # Retire the original owner even if an assertion exposes a leaked mutation.
        await app_bridge.shutdown(user_id=ctx["owner"])
        app_bridge.reopen(user_id=ctx["owner"])


async def test_stale_save_after_move_retains_draft_without_recreating_identity(sapphire_proxy):
    ctx = sapphire_proxy
    client, headers = ctx["client"], ctx["headers"]
    store = app_bridge.registry.store(ctx["owner"])
    original = store.read("note.md")
    (ctx["root"] / "note.md").rename(ctx["root"] / "moved.md")
    store.synchronize()
    draft = "# Keep my draft"
    response = await client.post(ctx["base"] + "/api/save?vault=obv", headers=headers,
                                json={"path": "note.md", "content": draft, "revision": original["revision"]})
    assert response.status_code == 409
    changes = await client.get("/api/wiki/history", headers=headers, params={"path": "note.md"})
    conflict, = changes.json()["items"]
    assert conflict["status"] == "conflict" and conflict["proposed_content"] == draft
    assert not (ctx["root"] / "note.md").exists()
    assert store.read("moved.md")["id"] == original["id"]
    with store.connect() as db:
        assert not db.execute("SELECT 1 FROM document_identities WHERE path='note.md'").fetchone()
    assert not (ctx["state"] / "external-change.json").exists()


async def test_encoded_letters_keep_sapphire_unknown_endpoint_unmanaged(sapphire_proxy):
    ctx = sapphire_proxy
    app_bridge.registry.close()
    target = "/api/s%61ve;v=1?vault=obv"
    response = await ctx["client"].post(
        ctx["base"] + target, headers=ctx["headers"],
        json={"path": "new.md", "revision": "", "content": "unexpected"},
    )
    assert response.status_code == 404
    observed = response.json()["observed"]
    assert observed["path"] == target
    assert not observed["locked"] and observed["journal"] is None
    assert not app_bridge.registry._stores
    assert not (ctx["root"] / "new.md").exists()


async def test_ambiguous_managed_write_paths_never_dispatch(sapphire_proxy):
    ctx = sapphire_proxy
    app_bridge.registry.close()
    for endpoint in ("save", "upload", "rename", "delete", "restore", "git"):
        for suffix in (f"/{endpoint}", f"{endpoint}/", f"%2F{endpoint}%2f/", f"{endpoint}/;v=1"):
            response = await ctx["client"].post(
                f"{ctx['base']}/api/{suffix}?vault=obv", headers=ctx["headers"],
                json={"path": "new.md", "revision": "", "content": "unexpected"},
            )
            assert response.status_code == 400, (suffix, response.text)
            assert not (ctx["data"] / "dispatched").exists()
    assert not (ctx["root"] / "new.md").exists()
    assert not app_bridge.registry._stores
    assert not (ctx["state"] / "external-change.json").exists()
    assert not app_bridge.drain_blockers() and not app_bridge.registry.drain_blockers()
    assert not backend_supervisor.drain_blockers()
    assert not backend_supervisor.get(ctx["id"])._uses


@pytest.mark.parametrize("vaults", [
    ["obv", "invalid"], ["", "obv", "invalid"],
    ["obv", "", "invalid", ""], ["obv", "obv"], ["", "obv", ""],
])
async def test_repeated_vault_cannot_bypass_wiki_lock_or_journal(sapphire_proxy, vaults):
    ctx = sapphire_proxy
    client, headers = ctx["client"], ctx["headers"]
    original = (await client.get(
        "/api/wiki/read", headers=headers, params={"doc": "note.md"}
    )).json()
    pairs = [
        ("vault", vaults[0]), ("tag", "first"), ("token", "discarded-first"),
        *[("vault", value) for value in vaults[1:]],
        ("tag", ""), ("token", "discarded-last"),
        ("Token", "ordinary-value"), ("path", "unrelated.md"),
    ]
    raw = json.dumps({
        "path": "note.md", "content": "# 修改\nExact new bytes.\n",
        "revision": original["revision"],
    }, ensure_ascii=False, indent=2).encode()
    response = await client.post(
        ctx["base"] + "/api/save?" + urlencode(pairs), headers=headers, content=raw,
    )
    assert response.status_code == 200, response.text
    observed = response.json()["observed"]
    assert observed["vault"] == "obv"
    assert observed["locked"] is True
    assert observed["journal"]["paths"] == ["note.md"]
    assert observed["journal"]["reason"] == "save"
    assert observed["body"] == raw.hex()
    assert observed["authorization"] is None and observed["cookie"] is None
    assert parse_qsl(urlsplit(observed["path"]).query, keep_blank_values=True) == [
        (key, value) for key, value in pairs if key != "token"
    ]
    current = (await client.get(
        "/api/wiki/read", headers=headers, params={"doc": original["id"]}
    )).json()
    assert current["id"] == original["id"]
    assert current["content"] == "# 修改\nExact new bytes.\n"
    assert (ctx["root"] / "note.md").read_bytes() == "# 修改\nExact new bytes.\n".encode()
    changes = (await client.get(
        "/api/wiki/history", headers=headers, params={"path": "note.md"}
    )).json()["items"]
    assert len(changes) == 1
    assert changes[0]["before_hash"] == original["revision"]
    assert changes[0]["after_hash"] == current["revision"]
    assert (ctx["state"] / "blobs" / original["revision"]).read_bytes() == ctx["original"]
    assert not (ctx["state"] / "external-change.json").exists()

    # A stale save still rejects the overwrite and retains the proposed draft.
    draft = "# 过期草稿\nDo not overwrite the new version.\n"
    stale = await client.post(
        ctx["base"] + "/api/save?" + urlencode(pairs), headers=headers,
        json={"path": "note.md", "content": draft, "revision": original["revision"]},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["observed"]["locked"] is True
    assert stale.json()["observed"]["journal"]["paths"] == ["note.md"]
    assert (ctx["root"] / "note.md").read_bytes() == "# 修改\nExact new bytes.\n".encode()
    changes = (await client.get(
        "/api/wiki/history", headers=headers, params={"path": "note.md"}
    )).json()["items"]
    assert len(changes) == 2
    conflict = next(change for change in changes if change["status"] == "conflict")
    assert conflict["before_hash"] == current["revision"]
    assert (ctx["state"] / "blobs" / conflict["after_hash"]).read_bytes() == draft.encode()
    assert not (ctx["state"] / "external-change.json").exists()


@pytest.mark.parametrize("query", [
    "", "vault", "vault=", "vault=&vault=", "Vault=obv&vault=",
    "vault=invalid&vault=obv", "vault=&vault=invalid&vault=obv",
    "vault=%20&vault=obv",
])
async def test_missing_blank_or_invalid_first_vault_does_not_write(sapphire_proxy, query):
    ctx = sapphire_proxy
    response = await ctx["client"].post(
        ctx["base"] + "/api/save?" + query, headers=ctx["headers"],
        json={"path": "note.md", "content": "must not write", "revision": ""},
    )
    assert response.status_code == 404, response.text
    observed = response.json()["observed"]
    assert observed["locked"] is False
    assert observed["journal"] is None
    assert (ctx["root"] / "note.md").read_bytes() == ctx["original"]
    changes = await ctx["client"].get(
        "/api/wiki/history", headers=ctx["headers"], params={"path": "note.md"}
    )
    assert changes.status_code == 200, changes.text
    assert changes.json()["items"] == []
    assert not (ctx["state"] / "external-change.json").exists()


@pytest.mark.parametrize("vault", [".", "..", "./obv", "../vaults/obv", "other\\obv", "alias", "other", "obv\0"])
async def test_unsafe_vault_never_reaches_the_backend(sapphire_proxy, vault):
    ctx = sapphire_proxy
    vaults = ctx["data"] / "vaults"
    (vaults / "alias").symlink_to(vaults / "obv", target_is_directory=True)
    (vaults / "other").mkdir()
    (vaults / "other" / "repo").symlink_to(ctx["root"], target_is_directory=True)
    response = await ctx["client"].post(
        ctx["base"] + "/api/save", params={"vault": vault}, headers=ctx["headers"],
        json={"path": "note.md", "content": "must not write", "revision": ""},
    )
    assert response.status_code == 400, response.text
    assert "vault" in response.json()["detail"].lower()
    assert (ctx["root"] / "note.md").read_bytes() == ctx["original"]
    assert not (ctx["state"] / "external-change.json").exists()


async def test_other_app_write_requires_known_binding_with_pending_journal(sapphire_proxy, tmp_path):
    from tests.app_proxy import write_backend

    ctx = sapphire_proxy
    directory = tmp_path / "ordinary"
    directory.mkdir()
    write_backend(directory, """
import http.server, os
from pathlib import Path
class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Path("received").write_bytes(body)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.path.encode())
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
""")
    app_id = uuid.uuid4().hex
    now = datetime.now(UTC).isoformat()
    await ctx["db"].save_application(
        app_id=app_id, name="Ordinary", app_dir=str(directory),
        user_id=ctx["owner"], created_at=now, updated_at=now,
    )
    journal = ctx["state"] / "external-change.json"
    journal.write_bytes(b"retained")
    url = f"/apps/{app_id}/api/save/?vault=obv"
    try:
        response = await ctx["client"].post(url, headers=ctx["headers"], content=b"first")
        assert response.status_code == 200
        assert (directory / "received").read_bytes() == b"first"
        ctx["root"].rename(tmp_path / "offline")
        response = await ctx["client"].post(url, headers=ctx["headers"], content=b"still independent")
        assert response.status_code == 200 and response.text == "/api/save/?vault=obv"
        assert (directory / "received").read_bytes() == b"still independent"
        managed = await ctx["client"].post(
            ctx["base"] + "/api/save?vault=obv", headers=ctx["headers"],
            json={"path": "new.md", "revision": "", "content": "unexpected"},
        )
        assert managed.status_code == 503
        assert not (ctx["data"] / "dispatched").exists()
        (ctx["state"] / "config.json").unlink()
        response = await ctx["client"].post(url, headers=ctx["headers"], content=b"second")
        assert response.status_code == 409
        assert (directory / "received").read_bytes() == b"still independent"
        assert journal.read_bytes() == b"retained"
    finally:
        await backend_supervisor.stop(app_id)


@pytest.mark.parametrize("journal", ["external-change.json", "external-withdrawal.json", None])
async def test_missing_registration_requires_no_pending_external_journal(sapphire_proxy, journal):
    ctx = sapphire_proxy
    (ctx["state"] / "config.json").unlink()
    if journal:
        (ctx["state"] / journal).write_bytes(b"retained")
    response = await ctx["client"].post(
        ctx["base"] + "/api/save?vault=obv", headers=ctx["headers"],
        json={"path": "new.md", "content": "unregistered", "revision": ""},
    )
    target = ctx["root"] / "new.md"
    if journal:
        assert response.status_code == 409 and not target.exists()
        assert (ctx["state"] / journal).read_bytes() == b"retained"
    else:
        assert response.status_code == 200 and target.read_bytes() == b"unregistered"


@pytest.mark.parametrize("offline", [False, True])
async def test_independent_vault_can_share_a_registered_parent_name(sapphire_proxy, tmp_path, monkeypatch, offline):
    ctx = sapphire_proxy
    independent = WikiRegistry()
    monkeypatch.setattr(app_bridge, "registry", independent)
    monkeypatch.setattr(independent, "state", lambda owner: tmp_path / "independent-state")
    outside = tmp_path / "independent" / "obv" / "repo"
    outside.mkdir(parents=True)
    try:
        independent.configure(ctx["owner"], outside, "curator", ctx["id"])
        if offline:
            outside = outside.rename(tmp_path / "offline")
        response = await ctx["client"].post(
            ctx["base"] + "/api/save?vault=obv", headers=ctx["headers"],
            json={"path": "new.md", "content": "independent", "revision": ""},
        )
        assert response.status_code == 200, response.text
        assert (ctx["root"] / "new.md").read_bytes() == b"independent"
        assert not (outside / "new.md").exists()
    finally:
        independent.close()


@pytest.mark.parametrize(("endpoint", "query"), [
    ("save", "vault=other&vault=obv"), ("save/", "vault=&vault=other&vault=obv"),
])
async def test_other_vault_first_keeps_its_own_target(sapphire_proxy, endpoint, query):
    ctx = sapphire_proxy
    other = ctx["data"] / "vaults" / "other" / "repo"
    other.mkdir(parents=True)
    (ctx["data"] / "registry.json").write_text(json.dumps({
        "vaults": [{"id": "obv"}, {"id": "other"}],
    }))
    response = await ctx["client"].post(
        f"{ctx['base']}/api/{endpoint}?{query}", headers=ctx["headers"],
        json={"path": "note.md", "content": "other vault", "revision": ""},
    )
    assert response.status_code == 200, response.text
    observed = response.json()["observed"]
    assert observed["vault"] == "other"
    assert observed["path"] == f"/api/{endpoint}?{query}"
    assert observed["locked"] is False
    assert observed["journal"] is None
    assert (other / "note.md").read_bytes() == b"other vault"
    assert (ctx["root"] / "note.md").read_bytes() == ctx["original"]
    changes = await ctx["client"].get(
        "/api/wiki/history", headers=ctx["headers"], params={"path": "note.md"}
    )
    assert changes.json()["items"] == []


async def test_authentication_and_account_scope_precede_backend_start_and_dispatch(sapphire_proxy):
    ctx = sapphire_proxy
    other = await ctx["users"].create_user(username="other", password="test-password")
    token = await ctx["users"].issue_token(other["id"])
    url = ctx["base"] + "/api/save?vault=obv&vault=invalid"
    body = {"path": "note.md", "content": "forbidden", "revision": ""}
    for headers, expected in [
        ({}, 401),
        ({"Authorization": "Bearer invalid"}, 401),
        ({"Authorization": "Bearer " + token}, 404),
    ]:
        denied = await ctx["client"].post(url, headers=headers, json=body)
        assert denied.status_code == expected, denied.text
    assert not (ctx["data"] / "started").exists()
    assert not (ctx["data"] / "dispatched").exists()
    assert not (ctx["state"] / "external-change.json").exists()

    # The same ownership check also protects an already-running backend.
    allowed = await ctx["client"].post(url, headers=ctx["headers"], json=body)
    assert allowed.status_code == 409, allowed.text
    dispatched = (ctx["data"] / "dispatched").read_bytes()
    denied = await ctx["client"].post(
        url, headers={"Authorization": "Bearer " + token}, json=body,
    )
    assert denied.status_code == 404, denied.text
    assert (ctx["data"] / "dispatched").read_bytes() == dispatched
    assert (ctx["root"] / "note.md").read_bytes() == ctx["original"]


async def test_waiting_mutation_refuses_a_backend_stopped_before_its_lock(sapphire_proxy):
    ctx = sapphire_proxy
    state = await backend_supervisor.ensure_running(ctx["id"], str(ctx["data"]).removesuffix(".data"))
    started = (ctx["data"] / "started").stat().st_mtime_ns
    with (ctx["state"] / "vault.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = asyncio.create_task(ctx["client"].post(
            ctx["base"] + "/api/save?vault=obv", headers=ctx["headers"],
            json={"path": "note.md", "content": "must not send", "revision": ""},
        ))
        stopping = None
        try:
            async with asyncio.timeout(2):
                while not app_bridge._preparations:
                    await asyncio.sleep(0)
            stopping = asyncio.create_task(backend_supervisor.stop(ctx["id"]))
            async with asyncio.timeout(3):
                while not pending.cancelling():
                    await asyncio.sleep(0)
            assert not stopping.done(), "Stop must join the admitted writer's original lock cleanup"
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert stopping is not None
        await asyncio.wait_for(stopping, 3)
    assert state.state == "stopped"
    assert (ctx["data"] / "started").stat().st_mtime_ns == started
    assert not (ctx["data"] / "dispatched").exists()
    assert (ctx["root"] / "note.md").read_bytes() == ctx["original"]
    assert not (ctx["state"] / "external-change.json").exists()


async def test_body_wait_cannot_rebind_original_mutation_to_a_restarted_backend(sapphire_proxy):
    ctx = sapphire_proxy
    entered, release = asyncio.Event(), asyncio.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await release.wait()
            yield json.dumps({"path": "note.md", "content": "must not send", "revision": ""}).encode()

    waiting = asyncio.create_task(ctx["client"].post(ctx["base"] + "/api/save?vault=obv",
        headers=ctx["headers"], content=Body()))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        original = backend_supervisor.get(ctx["id"])
        old_process = original.process
        await backend_supervisor.stop(ctx["id"])
        replacement = await backend_supervisor.ensure_running(ctx["id"], original.app_dir)
        assert replacement is original and replacement.process is not old_process
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert replacement.state == "running", "refusal must not abort the replacement writer"
        assert not (ctx["data"] / "dispatched").exists()
        assert (ctx["root"] / "note.md").read_bytes() == ctx["original"]
    finally:
        release.set()
        await asyncio.gather(waiting, return_exceptions=True)


async def test_waiting_mutation_refuses_an_exited_backend_even_if_its_port_is_reused(sapphire_proxy):
    ctx = sapphire_proxy
    state = await backend_supervisor.ensure_running(ctx["id"], str(ctx["data"]).removesuffix(".data"))
    process = state.process
    assert process is not None
    bodies = []

    async def other_service(reader, writer):
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = next(int(line.split(b":", 1)[1]) for line in header.split(b"\r\n")
                          if line.lower().startswith(b"content-length:"))
            bodies.append(await reader.readexactly(length))
            writer.write(b"HTTP/1.1 409 Conflict\r\nContent-Length: 2\r\n\r\n{}")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    trap = None
    with (ctx["state"] / "vault.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = asyncio.create_task(ctx["client"].post(ctx["base"] + "/api/save?vault=obv",
            headers=ctx["headers"], json={"path": "note.md", "content": "private body", "revision": ""}))
        try:
            async with asyncio.timeout(3):
                while not app_bridge._preparations:
                    await asyncio.sleep(0)
            process.terminate()
            await asyncio.wait_for(process.wait(), 3)
            async with asyncio.timeout(3):
                while state.state != "failed":
                    await asyncio.sleep(.01)
            assert state.process is process
            trap = await asyncio.start_server(other_service, "127.0.0.1", state.port)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        try:
            refused = await asyncio.wait_for(pending, 3)
            assert refused.status_code == 503, refused.text
            assert bodies == [], "the retired backend's port now belongs to another service"
            assert not (ctx["data"] / "dispatched").exists()
            assert (ctx["root"] / "note.md").read_bytes() == ctx["original"]
            assert not (ctx["state"] / "external-change.json").exists()
        finally:
            if trap is not None:
                trap.close()
                await trap.wait_closed()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("terminal", ["done", "unrecognized", "exit"])
async def test_async_mutation_keeps_its_original_job_after_http_waiter_cancellation(sapphire_proxy, monkeypatch, terminal):
    ctx = sapphire_proxy
    polled, release = asyncio.Event(), asyncio.Event()
    forwarded = app_bridge.forward
    clients, closed = [], []
    real_client = httpx.AsyncClient
    original_use = original_target = follower = None
    document = ctx["root"] / "note.md"
    journal = ctx["state"] / "external-change.json"

    async def backend(request):
        if request.url.path == "/api/git":
            return httpx.Response(202, json={"id": "original-job"})
        assert request.url.path == "/api/jobs/original-job"
        assert original_use.owner is asyncio.current_task()
        assert request.url.port == original_target.port
        document.write_text("# Original async effect\n")
        polled.set()
        await release.wait()
        return httpx.Response(200, json={"id": "original-job", "status": "running" if terminal == "exit" else terminal})

    class Client(real_client):
        async def aclose(self):
            closed.append(self)
            await super().aclose()

    def client(**kwargs):
        owned = Client(transport=httpx.MockTransport(backend), **kwargs)
        clients.append(owned)
        return owned

    async def disconnect_before_receipt_delivery(row, use, request):
        nonlocal original_use, original_target, follower
        original_use = use
        original_target = use.target
        receipt = await forwarded(row, use, request)
        assert receipt.status_code == 202
        follower = use.owner
        await asyncio.Event().wait()

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(app_bridge, "forward", disconnect_before_receipt_delivery)
    waiting = asyncio.create_task(ctx["client"].post(ctx["base"] + "/api/git?vault=obv",
        headers=ctx["headers"], json={"action": "sync"}))
    try:
        await asyncio.wait_for(polled.wait(), 3)
        state = backend_supervisor.get(ctx["id"])
        process = state.process
        waiting.cancel("client disconnected after job transfer")
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert tuple(app_bridge._pending) == (follower,) and original_use.owner is follower
        assert not original_use.retired and original_use.target is original_target and original_target.process is process
        assert not clients[0].is_closed and state.process is process
        assert journal.exists()
        with (ctx["state"] / "vault.lock").open("a+b") as probe:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if terminal == "exit":
            process.terminate()
            await asyncio.wait_for(process.wait(), 3)
        release.set()
        if terminal == "exit":
            with pytest.raises(BackendCapacityError):
                await asyncio.wait_for(asyncio.shield(follower), 5)
        else:
            await asyncio.wait_for(asyncio.shield(follower), 5)
        if terminal != "done":
            async with asyncio.timeout(3):
                while backend_supervisor.drain_blockers():
                    await asyncio.sleep(.01)
            assert process.returncode is not None
            assert state.process is None
        assert closed == clients and len(clients) == 1
        assert original_use.retired and not app_bridge.drain_blockers()
        assert not backend_supervisor.drain_blockers() and not app_bridge.registry.drain_blockers()
        assert not journal.exists()
        assert document.read_text() == "# Original async effect\n"
        changes = (await ctx["client"].get("/api/wiki/history", headers=ctx["headers"], params={"path": "note.md"})).json()["items"]
        assert [change["status"] for change in changes] == ["applied"]
        assert state.state == {"done": "running", "exit": "failed", "unrecognized": "stopped"}[terminal]
    finally:
        release.set()
        if not waiting.done():
            waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        if app_bridge._pending:
            await app_bridge.shutdown()


@pytest.mark.parametrize("collision", [False, True])
async def test_managed_job_accepts_stacked_initial_and_raw_deflate_poll(sapphire_proxy, monkeypatch, collision):
    ctx = sapphire_proxy
    real_client = httpx.AsyncClient
    calls = []

    class Stream(httpx.AsyncByteStream):
        def __init__(self, data):
            self.data = data

        async def __aiter__(self):
            yield self.data[:1]
            yield self.data[1:]

    def encode_raw(data):
        if collision:
            return b"\x78\x9c\x00\x63\xff" + data.ljust(156) + b"\x01\x00\x00\xff\xff"
        return zlib.compress(data, wbits=-15)

    def backend(request):
        calls.append(request.method)
        if request.method == "POST":
            if collision:
                return httpx.Response(202, headers={"Content-Encoding": "deflate"},
                                      stream=Stream(encode_raw(b'{"id":"job"}')))
            body = zlib.compress(gzip.compress(b'{"id":"job"}'))
            return httpx.Response(202, headers=[("Content-Encoding", "gzip"), ("Content-Encoding", "deflate")],
                                  stream=Stream(body))
        return httpx.Response(200, headers={"Content-Encoding": "deflate"},
                              stream=Stream(encode_raw(b'{"status":"done"}')))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(backend), **kw))
    result = await ctx["client"].post(ctx["base"] + "/api/git?vault=obv", headers=ctx["headers"], json={"action": "sync"})
    assert result.status_code == 202 and result.json() == {"id": "job"}
    assert "content-encoding" not in result.headers
    async with asyncio.timeout(4):
        while app_bridge._pending:
            await asyncio.sleep(.01)
    assert calls == ["POST", "GET"]
    assert backend_supervisor.get(ctx["id"]).state == "running"
    assert not app_bridge.drain_blockers()


@pytest.mark.parametrize("poll", [False, True])
@pytest.mark.parametrize("fault", ["overflow", "missing-trailer"])
async def test_managed_response_limits_decoded_bytes_and_retires_stream(sapphire_proxy, monkeypatch, poll, fault):
    ctx = sapphire_proxy
    real_client = httpx.AsyncClient
    requests, events = [], []
    monkeypatch.setattr(app_bridge, "MAX_RECEIPT_BYTES", 64)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            receipt = b'{"status":"done"}' if poll else b'{"id":"job"}'
            if fault == "missing-trailer":
                yield gzip.compress(receipt)[:-8]
                return
            yield gzip.compress(receipt.ljust(65))
            events.append("overread")
            yield b"more"

        async def aclose(self):
            events.append("closed")

    def backend(request):
        requests.append(request.method)
        if poll and request.method == "POST":
            return httpx.Response(202, json={"id": "job"})
        if len(requests) == 3:
            assert events == ["closed"]
            return httpx.Response(200, json={"status": "done"})
        return httpx.Response(200 if poll else 202, headers={"Content-Encoding": "gzip"}, stream=Stream())

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(backend), **kw))
    result = await ctx["client"].post(ctx["base"] + "/api/git?vault=obv", headers=ctx["headers"], json={"action": "sync"})
    if poll:
        assert result.status_code == 202
        async with asyncio.timeout(4):
            while app_bridge._pending:
                await asyncio.sleep(.01)
        assert requests == ["POST", "GET", "GET"]
    else:
        assert result.status_code == 502
        assert backend_supervisor.get(ctx["id"]).state == "stopped"
        assert requests == ["POST"]
    assert events == ["closed"]
    assert not (ctx["state"] / "external-change.json").exists()
    assert not app_bridge.drain_blockers()


@pytest.mark.parametrize("receipt", [{}, {"id": "../another-job"}, []])
async def test_invalid_async_receipt_stops_original_writer_and_keeps_its_effects(sapphire_proxy, monkeypatch, receipt):
    ctx = sapphire_proxy
    real_client = httpx.AsyncClient

    async def backend(request):
        (ctx["root"] / "note.md").write_text("# Effect before invalid receipt\n")
        return httpx.Response(202, json=receipt)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(backend), **kwargs))
    result = await ctx["client"].post(ctx["base"] + "/api/git?vault=obv", headers=ctx["headers"], json={"action": "sync"})
    assert result.status_code == 502, result.text
    assert backend_supervisor.get(ctx["id"]).state == "stopped"
    assert (ctx["root"] / "note.md").read_text() == "# Effect before invalid receipt\n"
    assert not (ctx["state"] / "external-change.json").exists()
    assert not app_bridge._pending


async def test_ordinary_proxy_reuses_instance_transport_without_leaking_visitor_state(sapphire_proxy, monkeypatch):
    ctx = sapphire_proxy
    first = await ctx["client"].get(
        ctx["base"] + "/api/ordinary?cookie-action=set",
        headers={**ctx["headers"], "Cookie": "visitor=first"},
    )
    assert first.status_code == 200
    assert len(first.headers.get_list("set-cookie")) == 2
    state = backend_supervisor.get(ctx["id"])
    assert state is not None and state._proxy_transport is not None
    original_transport = state._proxy_transport
    closed = []
    real_aclose = original_transport.aclose

    async def spy_aclose():
        closed.append(original_transport)
        return await real_aclose()

    monkeypatch.setattr(original_transport, "aclose", spy_aclose)

    # Second visitor shares the same instance-scoped transport without cookie carryover.
    second = await ctx["client"].get(ctx["base"] + "/api/ordinary", headers=ctx["headers"])
    assert second.status_code == 200
    assert state._proxy_transport is original_transport
    assert not closed

    # Stopping the backend closes the old transport; a new start creates a fresh one.
    await backend_supervisor.stop(ctx["id"])
    assert closed == [original_transport]
    assert state._proxy_transport is None
    third = await ctx["client"].get(ctx["base"] + "/api/ordinary", headers=ctx["headers"])
    assert third.status_code == 200
    assert state._proxy_transport is not None and state._proxy_transport is not original_transport
