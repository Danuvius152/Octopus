"""All real compact entry points keep diagnostic samples bounded upstream."""

import asyncio
import json
import sqlite3
import threading
from contextlib import asynccontextmanager, contextmanager

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from server.config import settings
from server.deps import get_session_manager
from server.main import _wiki_error
from server.mcp_identity import mint, register_run, revoke_run, verify
from server.mcp_result import result_bytes
from server.routers.wiki import router
from server.wiki import WikiError
from server.wiki.jobs import WikiJobs
from server.wiki.registry import registry
from server.wiki.tasks import tasks
from tests import wiki_api as wiki_api
from tests.callback_api import start_callback_api
from tests.wiki_job_runtime import active_worker, worker_callback

client = wiki_api.client
ENTRIES = ("search", "documents", "read", "read-many", "info", "graph")


def write_vault(root):
    root.mkdir()
    (root / "note.md").write_text("# Needle\nHealthy evidence.\n")
    for number in range(5):
        (root / f"broken-{number}.md").write_text("---\ntags: [broken\n---\n# Invalid metadata\n")


@pytest.fixture
async def diagnostic_client(client, tmp_path):
    root = tmp_path / "vault"
    write_vault(root)
    config = await wiki_api.configure(client, root)
    manager = wiki_api.session_manager
    session = await manager.create_session(config["curator_agent_id"], "Diagnostic consumers", str(tmp_path))
    token = tasks.open(session, "read")
    store = registry.store(session.user_id)
    store.refresh()
    headers = {"Authorization": "Bearer " + mint(session.id, user_id=session.user_id, wiki_task_id=token)}
    try:
        yield client, store, headers
    finally:
        tasks.close(token)


async def request_entry(client, headers, entry, view):
    if entry == "read-many":
        return await client.post("/api/wiki/read-many", headers=headers,
                                 json={"items": [{"doc": "note.md", "length": 10}], "view": view})
    params = {"query": "Needle"} if entry == "search" else {"doc": "note.md"} if entry in {"read", "graph"} else {}
    if entry != "graph":
        params["view"] = view
    return await client.get("/api/wiki/" + entry, headers=headers, params=params)


@pytest.mark.parametrize("entry", ENTRIES)
async def test_compact_and_full_health_agree_through_real_http(diagnostic_client, entry):
    client, _, headers = diagnostic_client
    compact = await request_entry(client, headers, entry, "compact")
    assert compact.status_code == 200, compact.text
    value = compact.json()
    assert value["index_error_count"] == 5
    assert len(value["index_errors"]) == 3
    assert value["index_errors_truncated"] is True
    assert value["index_status"] == "partial"
    full = await request_entry(client, client.headers, entry, "full")
    assert full.status_code == 200, full.text
    original = full.json()
    assert original["index_error_count"] == 5
    assert len(original["index_errors"]) == 5
    assert value["index_errors"] == original["index_errors"][:3]
    assert original["index_status"] == value["index_status"]


async def test_unlisted_system_failure_still_blocks_maintenance_and_remains_in_full_info(diagnostic_client):
    client, store, headers = diagnostic_client
    with store.connect() as db:
        db.execute("UPDATE index_state SET error='Index unavailable' WHERE singleton=1")
    compact = await request_entry(client, headers, "info", "compact")
    assert compact.status_code == 200, compact.text
    value = compact.json()
    assert value["index_error_count"] == 6 and len(value["index_errors"]) == 3
    assert all(item["path"] for item in value["index_errors"])
    assert value["index_status"] == "unavailable" and value["index_errors_truncated"]
    full = await client.get("/api/wiki/info", headers=client.headers)
    assert full.status_code == 200, full.text
    assert full.json()["index_error_count"] == 6
    assert full.json()["index_errors"][-1] == {"path": "", "error": "Index unavailable"}
    maintenance = await client.get("/api/wiki/maintenance-status", headers=client.headers)
    assert maintenance.status_code == 200, maintenance.text
    assert maintenance.json()["index_error_count"] == 6
    assert maintenance.json()["index_status"] == "unavailable"
    assert maintenance.json()["ready"] is False


async def test_info_mcp_schema_and_real_calls_default_to_compact_with_full_opt_in(diagnostic_client, monkeypatch):
    client, _, headers = diagnostic_client
    manager = wiki_api.session_manager
    bearer = headers["Authorization"].removeprefix("Bearer ")
    api = await start_callback_api(router, overrides={get_session_manager: lambda: manager},
                                   exception_handlers={WikiError: _wiki_error}, readiness_token=bearer)
    monkeypatch.setattr(settings, "port", api.port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{api.port}", headers=headers) as http:
            async with streamable_http_client(f"http://127.0.0.1:{api.port}/mcp/wiki/mcp", http_client=http) as (read, write, _):
                async with ClientSession(read, write) as peer:
                    await peer.initialize()
                    schema = next(tool.inputSchema for tool in (await peer.list_tools()).tools if tool.name == "info")
                    assert schema["properties"]["view"]["default"] == "compact"
                    assert set(schema["properties"]["view"]["enum"]) == {"compact", "full"}
                    for arguments, count in [({}, 3), ({"view": "full"}, 5)]:
                        result = await peer.call_tool("info", arguments)
                        assert not result.isError, result
                        value = json.loads(result.content[0].text)
                        assert value["index_error_count"] == 5
                        assert len(value["index_errors"]) == count
                        assert bool(value.get("index_errors_truncated")) == (count == 3)
                    assert (await peer.call_tool("info", {"view": "invalid"})).isError
        full = await client.get("/api/wiki/info", headers=client.headers)
        assert full.status_code == 200 and len(full.json()["index_errors"]) == 5
    finally:
        await api.stop()


@pytest.mark.parametrize("recreated", [False, True])
async def test_restore_deletion_invalidates_the_next_error_page(diagnostic_client, monkeypatch, recreated):
    import os

    client, store, _ = diagnostic_client
    created = await client.put("/api/wiki/document", json={
        "path": "a.md", "content": "---\ntags: [bad\n---\n# A\n",
        "expected_revision": None, "reason": "Check restoration",
    })
    assert created.status_code == 200, created.text
    url = "/api/wiki/index-errors"
    first = (await client.get(url, params={"limit": 1})).json()
    assert first["items"][0]["path"] == "a.md"
    if recreated:
        fsync = os.fsync

        def external_save(descriptor):
            fsync(descriptor)
            path = store.root / "a.md"
            if os.path.samestat(os.fstat(descriptor), store.root.stat()) and not path.exists():
                path.write_text("# External replacement\n")

        monkeypatch.setattr(os, "fsync", external_save)
    restored = await client.post("/api/wiki/restore", json={
        "change_id": created.json()["change_id"], "expected_revision": created.json()["revision"],
        "side": "before",
    })
    assert restored.status_code == 200, restored.text
    assert (store.root / "a.md").exists() == recreated
    assert restored.json()["index_epoch"] > first["index_epoch"]
    stale = await client.get(url, params={"cursor": first["next_cursor"]})
    assert stale.status_code == 409 and "restart" in stale.text
    restarted = (await client.get(url)).json()
    assert restarted["index_epoch"] > first["index_epoch"]
    assert [i["path"] for i in restarted["items"]] == [f"broken-{i}.md" for i in range(5)]


async def test_error_cursor_detects_source_changes_with_identical_text_and_epoch(diagnostic_client, monkeypatch):
    client, store, headers = diagnostic_client
    url = "/api/wiki/index-errors"

    async def read_page(**params):
        result = await client.get(url, headers=headers, params=params)
        assert result.status_code == 200, result.text
        return result.json()

    previous = await read_page(limit=1)
    epoch = previous["index_epoch"]
    # Inject the inbox observation after sync. On a subsequent sync the
    # inbox itself can generate a second, differently worded index error.
    synchronize = store.synchronize

    monkeypatch.setattr(store, "synchronize", lambda: None)
    for index, filesystem in [("same", None), (None, "same"), ("same", "same"), (None, None)]:
        with store.connect() as db:
            db.execute("UPDATE index_state SET error=?", (index,))
            db.execute("UPDATE filesystem_state SET uncertain=?", (filesystem,))
        stale = await client.get(url, headers=headers, params={"cursor": previous["next_cursor"]})
        assert stale.status_code == 409 and "restart" in stale.text and "unknown" in stale.text
        previous = await read_page(limit=1)
        assert previous["index_epoch"] == epoch
        if index and filesystem:
            second = await read_page(cursor=previous["next_cursor"])
            a, b = previous["items"][0], second["items"][0]
            assert a["path"] == b["path"] == "" and a["error"] == b["error"] == "same"
            assert a["id"] < b["id"]
            assert second["coverage_unknown"] and second["next_cursor"] is None
            assert len(second["items"]) == 6

    monkeypatch.setattr(store, "synchronize", synchronize)
    (store.root / "broken-0.md").rename(store.root / "renamed.md")
    stale = await client.get(url, headers=headers, params={"cursor": previous["next_cursor"]})
    assert stale.status_code == 409 and "restart" in stale.text
    moved = await read_page(limit=1)
    assert moved["index_epoch"] > epoch
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    registry.configure(owner, store.root, "replacement-curator")
    stale = await client.get(url, headers=headers, params={"cursor": moved["next_cursor"]})
    assert stale.status_code == 409 and "restart" in stale.text
    assert (await read_page())["registration_generation"] != moved["registration_generation"]


@asynccontextmanager
async def wiki_peer(port, headers):
    async with httpx.AsyncClient(headers=headers) as http:
        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp/wiki/mcp", http_client=http) as (read, write, _):
            async with ClientSession(read, write) as peer:
                await peer.initialize()
                yield peer


async def test_index_errors_reach_unsampled_originals_beyond_full_envelope(client, tmp_path, monkeypatch):
    monkeypatch.setattr("server.wiki.store.MAX_DOCUMENT_BYTES", 512)
    root = tmp_path / "vault"
    (root / "Library").mkdir(parents=True)
    note = "Library/note.md"
    (root / note).write_text("# Note")
    paths = [f"Library/同题{'资料' * 35}{i:03}.txt" for i in range(90)]
    for path in paths:
        (root / path).write_bytes(b"x" * 513)
    config = await wiki_api.configure(client, root)
    async with worker_callback(config, [note], client=client) as (worker, host):
        monkeypatch.setattr(settings, "port", host.port)
        async with wiki_peer(host.port, worker.headers) as peer:
            async def call(name, **arguments):
                result = await peer.call_tool(name, arguments)
                size = result_bytes(result)
                assert size <= 32768
                value = json.loads(result.content[0].text)
                if "items" in value:
                    assert value["response_bytes"] == size
                return value

            old = await call("index_errors")
            assert old["next_cursor"]
            with registry.store(worker.task.user_id).connect() as db:
                db.execute("UPDATE index_state SET error='Vault diagnostic'")
            stale = await call("index_errors", cursor=old["next_cursor"])
            assert stale["status"] == 409 and "restart" in stale["hint"] and "items" not in stale
            sample = await call("info")
            assert sample["index_epoch"] == old["index_epoch"]
            assert sample["index_error_count"] == 91 and len(sample["index_errors"]) == 3
            assert (await call("info", view="full"))["code"] == "response_too_large"
            full = (await client.get("/api/wiki/info")).json()
            expected = sorted((row["path"], row["error"]) for row in full["index_errors"])
            assert [path for path, _ in expected] == ["", *paths]
            seen, cursor = [], None
            for _ in range(len(expected)):
                page = await call("index_errors", cursor=cursor)
                assert page["index_error_count"] == len(expected)
                assert page["returned_count"] == len(page["items"]) > 0
                seen.extend(page["items"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
                assert page["next_offset"] == len(seen)
            assert cursor is None and len(page["items"]) < len(seen)
            assert [(item["path"], item["error"]) for item in seen] == expected
            assert len({item["id"] for item in seen}) == len(seen)
            assert all(item["resource_error"] == "document_too_large" for item in seen[1:])


async def test_index_errors_mounted_roles_and_expired_cursors(diagnostic_client, monkeypatch):
    client, _, headers = diagnostic_client
    manager = wiki_api.session_manager
    config = (await client.get("/api/wiki/config")).json()
    session = await manager.create_session(config["curator_agent_id"], "Ordinary lookup")
    api = await start_callback_api(router, overrides={get_session_manager: lambda: manager},
                                   exception_handlers={WikiError: _wiki_error},
                                   readiness_token=mint(session.id, user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    auto = tasks.open(session, "auto")
    explicit = verify(headers["Authorization"].removeprefix("Bearer ")).wiki_task_id

    async def check_reader(peer, token):
        names = {t.name for t in (await peer.list_tools()).tools}
        assert "index_errors" in names and "organize" not in names
        first = await peer.call_tool("index_errors", {"limit": 1})
        assert not first.isError and result_bytes(first) <= 32768
        cursor = json.loads(first.content[0].text)["next_cursor"]
        assert cursor and not tasks.active[token].reads
        tasks.close(token)
        assert not (await peer.list_tools()).tools
        denied = json.loads((await peer.call_tool("index_errors", {"cursor": cursor})).content[0].text)
        assert denied["status"] == 403 and "items" not in denied and "next_cursor" not in denied

    try:
        bearer = mint(session.id, user_id=session.user_id, wiki_task_id=auto)
        async with wiki_peer(api.port, {"Authorization": "Bearer " + bearer}) as peer:
            await check_reader(peer, auto)
        async with wiki_peer(api.port, headers) as peer:
            await check_reader(peer, explicit)
        async with active_worker(config, ["note.md"], client=client) as worker:
            async with wiki_peer(api.port, worker.headers) as peer:
                assert {"index_errors", "organize"} <= {t.name for t in (await peer.list_tools()).tools}
                page = json.loads((await peer.call_tool("index_errors", {"limit": 1})).content[0].text)
                WikiJobs(worker.task.user_id).mark_cancelled(worker.task.job_id)
                names = {t.name for t in (await peer.list_tools()).tools}
                assert "index_errors" in names and "organize" not in names
                rest = await peer.call_tool("index_errors", {"cursor": page["next_cursor"]})
                assert json.loads(rest.content[0].text)["returned_count"] == 4 and not worker.task.reads
    finally:
        tasks.close(auto)
        await api.stop()


@pytest.mark.parametrize("revoke", ["logout", "task", "lease"])
async def test_index_errors_recheck_during_delivery(diagnostic_client, monkeypatch, revoke):
    client, store, headers = diagnostic_client
    scope = verify(headers["Authorization"].removeprefix("Bearer "))
    lease = "index-errors-test"
    if revoke == "logout":
        headers = client.headers
    elif revoke == "lease":
        register_run(lease, scope.session_id, scope.user_id, None, input_routes=frozenset({("/mcp/wiki/mcp", None)}))
        headers = {"Authorization": "Bearer " + mint(scope.session_id, user_id=scope.user_id,
                                                     wiki_task_id=scope.wiki_task_id, run_lease_id=lease)}
    ready, release = threading.Event(), threading.Event()
    read = store.index_errors

    def paused(*args, **kwargs):
        page = read(*args, **kwargs)
        ready.set()
        assert release.wait(10)
        return page

    try:
        url = "/api/wiki/index-errors"
        cursor = (await client.get(url, params={"limit": 1}, headers=headers)).json()["next_cursor"]
        monkeypatch.setattr(store, "index_errors", paused)
        request = asyncio.create_task(client.get(url, params={"cursor": cursor}, headers=headers))
        assert await asyncio.to_thread(ready.wait, 5)
        if revoke == "logout":
            assert (await client.post("/api/auth/logout")).status_code == 204
        elif revoke == "task":
            tasks.close(scope.wiki_task_id)
        else:
            revoke_run(lease)
    finally:
        release.set()
        if revoke == "lease":
            revoke_run(lease)
    result = await request
    assert result.status_code in (401, 403) and "items" not in result.json() and "next_cursor" not in result.json()


async def test_logout_while_error_page_waits_for_registration(diagnostic_client, monkeypatch):
    client, store, headers = diagnostic_client
    owner = verify(headers["Authorization"].removeprefix("Bearer ")).user_id
    url = "/api/wiki/index-errors"
    cursor = (await client.get(url, params={"limit": 1})).json()["next_cursor"]
    read, lock = store.index_errors, registry.registration_lock
    ready, release, waiting = threading.Event(), threading.Event(), threading.Event()

    def paused(*args, **kwargs):
        result = read(*args, **kwargs)
        ready.set()
        assert release.wait(10)
        return result

    def entering(user_id):
        waiting.set()
        return lock(user_id)

    monkeypatch.setattr(store, "index_errors", paused)
    request = asyncio.create_task(client.get(url, params={"cursor": cursor}))
    try:
        assert await asyncio.to_thread(ready.wait, 5)
        with lock(owner, shared=False):
            monkeypatch.setattr(registry, "registration_lock", entering)
            release.set()
            assert await asyncio.to_thread(waiting.wait, 5)
            assert (await client.post("/api/auth/logout")).status_code == 204
    finally:
        release.set()
    denied = await request
    assert denied.status_code == 401 and "items" not in denied.json() and "next_cursor" not in denied.json()


async def test_current_original_limit_supersedes_retained_frontmatter_warning(client, tmp_path, monkeypatch):
    monkeypatch.setattr("server.wiki.store.MAX_DOCUMENT_BYTES", 512)
    root = tmp_path / "vault"
    root.mkdir()
    note = root / "broken.md"
    note.write_text("---\ntags: [broken\n---\n# Invalid metadata\n")
    await wiki_api.configure(client, root)
    url = "/api/wiki/index-errors"
    previous, = (await client.get(url)).json()["items"]
    note.write_text("x" * 513)
    page = (await client.get(url)).json()
    current, = page["items"]
    assert page["index_error_count"] == 1 and page["next_cursor"] is None
    assert current["id"] == previous["id"] and current["path"] == previous["path"]
    assert current["resource_error"] == "document_too_large"
    assert "512-byte document limit" in current["error"] and previous["error"] not in current["error"]
    for view in ("compact", "full"):
        info = (await client.get("/api/wiki/info", params={"view": view})).json()
        assert info["index_errors"] == [{"path": note.name, "error": current["error"]}]


async def test_index_errors_missing_vault_is_not_a_complete_list(diagnostic_client):
    client, store, headers = diagnostic_client
    url = "/api/wiki/index-errors"
    cursor = (await client.get(url, headers=headers, params={"limit": 1})).json()["next_cursor"]
    store.root.rename(store.root.with_name("unavailable"))
    denied = await client.get(url, headers=headers, params={"cursor": cursor})
    assert denied.status_code == 503 and "incomplete" in denied.json()["hint"]
    assert "items" not in denied.json() and "next_cursor" not in denied.json()


async def test_error_cursor_cannot_cross_accounts_with_matching_epoch(diagnostic_client, tmp_path):
    from tests.accounts import create_account

    client, _, _ = diagnostic_client
    url = "/api/wiki/index-errors"
    page = (await client.get(url, params={"limit": 1})).json()
    db = wiki_api.session_manager.db
    owner, token = await create_account(db, username="another-reader", extra_roots=[tmp_path])
    agent = (await db.load_agents(user_id=owner["id"]))[0]
    headers = {"Authorization": "Bearer " + token}
    root = tmp_path / "second"
    write_vault(root)
    configured = await client.put("/api/wiki/config", headers=headers,
                                  json={"root": str(root), "curator_agent_id": agent["id"]})
    assert configured.status_code == 200, configured.text
    local = (await client.get(url, headers=headers)).json()
    assert local["vault_id"] != page["vault_id"] and local["index_epoch"] == page["index_epoch"]
    denied = await client.get(url, params={"cursor": page["next_cursor"]}, headers=headers)
    assert denied.status_code == 409 and "items" not in denied.json()


@pytest.mark.parametrize("entry", ["search", "documents"])
async def test_catalog_watch_failure_delivers_retained_results_and_durable_gap(diagnostic_client, monkeypatch, entry):
    client, store, headers = diagnostic_client
    monkeypatch.setattr(store.events, "_add_watch", lambda directory: -1)
    (store.root / "unobserved").mkdir()
    response = await request_entry(client, headers, entry, "full")
    assert response.status_code == 200, response.text
    value = response.json()
    assert any(item["path"] == "note.md" for item in value["items"])
    assert value["index_status"] == "unavailable" and value["pending_changes"]
    assert any("watch unavailable" in row["error"] for row in value["index_errors"] if not row["path"])
    assert store.index_state()["index_errors"] == value["index_errors"]


async def test_index_errors_watch_failure_preserves_gap_before_reading_retained_state(diagnostic_client, monkeypatch):
    client, store, headers = diagnostic_client
    url = "/api/wiki/index-errors"
    first = (await client.get(url, headers=headers, params={"limit": 1})).json()
    monkeypatch.setattr(store.events, "_add_watch", lambda directory: -1)
    (store.root / "unobserved").mkdir()
    refused = await client.get(url, headers=headers, params={"cursor": first["next_cursor"]})
    assert refused.status_code == 503 and "incomplete" in refused.json()["hint"]
    retained = (await client.get(url, headers=headers)).json()
    assert retained["coverage_unknown"] and retained["index_status"] == "unavailable"
    assert any("watch unavailable" in item["error"] for item in retained["items"] if not item["path"])


@pytest.mark.wiki_perf
async def test_compact_entry_points_never_materialize_full_error_rows(diagnostic_client, monkeypatch):
    client, store, headers = diagnostic_client
    for number in range(5, 50):
        (store.root / f"broken-{number}.md").write_text("---\ntags: [broken\n---\n# Invalid metadata\n")
    store.refresh()
    connect = store.connect
    returned = []

    @contextmanager
    def observe_rows():
        with connect() as db:
            def row(cursor, values):
                if tuple(column[0] for column in cursor.description) == ("path", "metadata"):
                    returned.append(values[0])
                return sqlite3.Row(cursor, values)
            db.row_factory = row
            yield db

    monkeypatch.setattr(store, "connect", observe_rows)
    for entry in ENTRIES:
        returned.clear()
        response = await request_entry(client, headers, entry, "compact")
        assert response.status_code == 200, response.text
        assert response.json()["index_error_count"] == 50
        assert len(response.json()["index_errors"]) == 3
        assert len(returned) == 3, (entry, returned)
