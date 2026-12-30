"""Owner recovery keeps unknown history closed and the live intake observable."""

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.mcp_identity import mint
from server.wiki.registry import WikiRegistry, registry
from server.wiki.store import WikiError, WikiStore
from server.wiki.tasks import tasks
from tests import wiki_api as wiki_api

client = wiki_api.client


@pytest.fixture
async def uncertain(client, tmp_path):
    root = tmp_path / "vault"
    (root / "Library").mkdir(parents=True)
    path = root / "Library/note.md"
    path.write_bytes(b"# Original\nKeep this argument and its conditions.\n")
    config = await wiki_api.configure(client, root)
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    store = registry.store(owner)
    original = store.read("Library/note.md")
    with store.connect() as db:
        db.execute("UPDATE filesystem_state SET uncertain='Isolated missing-event history' WHERE singleton=1")
    yield client, root, store, original, config
    if getattr(registry, "_recoveries", None) is not None:
        registry._recoveries.close()


def sql(store, statement, parameters=()):
    with sqlite3.connect(store.db_path) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(statement, parameters)]


async def plan(client, retain=()):
    response = await client.post("/api/wiki/recovery/plan", headers=client.headers, json={"retain": list(retain)})
    assert response.status_code == 200, response.text
    return response.json()


async def approve(client, result):
    response = await client.post(f"/api/wiki/recovery/{result['recovery_id']}/approve", headers=client.headers,
                                 json={"plan_hash": result["plan_hash"]})
    assert response.status_code == 200, response.text
    return response.json()


async def apply(client, result):
    return await client.post(f"/api/wiki/recovery/{result['recovery_id']}/apply", headers=client.headers,
                             json={"plan_hash": result["plan_hash"]})


async def finish(client, result):
    for _ in range(12):
        response = await apply(client, result)
        assert response.status_code == 200, response.text
        if response.json()["phase"] == "complete":
            return response.json()
    raise AssertionError("The bounded synthetic recovery did not reach its durable receipt")


@pytest.mark.parametrize("status", ["running", "interrupted"])
async def test_cold_recovery_classifies_missing_material_before_claim(client, tmp_path, status):
    from server.wiki.jobs import WikiJobs

    root = tmp_path / "vault"
    root.mkdir()
    await wiki_api.configure(client, root)
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    jobs = WikiJobs(owner)
    job = jobs.maintain("recovery-ingest", "# Input\nMaterial.\n", "Review", [], "Library/input.md", [], "human")
    assert jobs.next_queued() == job["id"]
    doc = jobs.ingest(job["id"])
    original = jobs.update(job["id"], status=status)
    with jobs.store.connect() as db:
        db.execute("UPDATE filesystem_state SET uncertain='cold event loss' WHERE singleton=1")
    registry.close()
    registry._recovery_results.clear()
    registry.resume_access()
    with pytest.raises(WikiError):
        registry.store(owner)
    result = await plan(client, [{"doc": doc["id"], "path": doc["path"], "expected_revision": doc["revision"]}])
    await approve(client, result)
    await finish(client, result)
    jobs = WikiJobs(owner)
    assert jobs.next_queued() is None
    checked = await jobs.verify(job["id"], wiki_api.session_manager)
    assert checked["receipts"] == original["receipts"]
    item, = checked["items"]
    assert item["doc"] == doc["id"] and item["status"] == "pending" and item["index_complete"]


@pytest.mark.parametrize("operation", ["export", "plan", "approve", "apply"])
async def test_recovery_refuses_revoked_owner_before_publication(uncertain, operation, monkeypatch):
    from server import deps

    client, _, store, _, _ = uncertain
    url, body = f"/api/wiki/recovery/{operation}", {}
    if operation in {"approve", "apply"}:
        result = await plan(client)
        if operation == "apply":
            await approve(client, result)
        url = f"/api/wiki/recovery/{result['recovery_id']}/{operation}"
        body = {"plan_hash": result["plan_hash"]}
    folder = store.state / "recovery-exports"
    if operation == "export":
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        fsync = os.fsync

        def hold(fd):
            fsync(fd)
            if Path(f"/proc/self/fd/{fd}").resolve().parent == folder:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)

        monkeypatch.setattr(os, "fsync", hold)
    else:
        field = {"plan": "plan_hash", "approve": "approved_hash", "apply": "mapping_receipt"}[operation]
        entered, release = wiki_api.hold_wiki_sql(
            monkeypatch, lambda sql: sql.startswith("UPDATE filesystem_recoveries SET") and field + "=?" in sql,
        )
    pending = asyncio.create_task(client.post(url, json=body))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
    finally:
        release.set()
        response = await asyncio.wait_for(pending, 5)
    assert response.status_code == 403, response.text
    assert not list(folder.glob("*.json"))
    if operation != "export":
        assert sql(store, f"SELECT {field} FROM filesystem_recoveries") == [{field: None}]


async def test_recovery_keeps_an_undecodable_html_as_one_stable_error(uncertain):
    client, root, _, _, _ = uncertain
    bad = root / "Library/bad.html"
    bad.write_bytes(b"\xff")
    result = await plan(client)
    await approve(client, result)
    assert (await finish(client, result))["phase"] == "complete"
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    current = registry.store(owner)
    state = current.index_state()
    assert state["index_status"] == "partial" and state["index_error_count"] == 1
    assert state["index_errors"][0]["path"] == "Library/bad.html"
    failed = current.read("Library/bad.html")
    assert failed["quality"] == "error" and failed["index_epoch"] == state["index_epoch"]
    assert bad.read_bytes() == b"\xff"
    bad.write_text("<p>Recovered</p>")
    assert current.read(failed["id"])["content"] == "Recovered"
    assert current.index_state()["index_status"] == "ready"


async def test_inspection_and_evidence_export_work_without_constructing_the_uncertain_store(uncertain):
    client, root, store, original, _ = uncertain
    before = sql(store, "SELECT * FROM filesystem_state")
    denied = await client.get("/api/wiki/read", params={"doc": original["id"]}, headers=client.headers)
    assert denied.status_code == 503
    response = await client.get("/api/wiki/recovery", headers=client.headers)
    assert response.status_code == 200, response.text
    assert response.json()["filesystem"]["uncertain"] == before[0]["uncertain"]
    exported = await client.post("/api/wiki/recovery/export", headers=client.headers)
    assert exported.status_code == 200, exported.text
    receipt = exported.json()
    raw = Path(receipt["path"]).read_bytes()
    assert len(raw) == receipt["bytes"] and hashlib.sha256(raw).hexdigest() == receipt["sha256"]
    assert json.loads(raw)["filesystem"] == before[0]
    assert sql(store, "SELECT * FROM filesystem_state") == before
    assert (root / original["path"]).read_bytes() == b"# Original\nKeep this argument and its conditions.\n"


async def test_model_scope_never_receives_owner_recovery_or_approval(uncertain):
    client, _, _, _, config = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    session = SimpleNamespace(id="recovery-model", user_id=owner, agent_id=config["curator_agent_id"])
    token = tasks.open(session, "maintain")
    headers = {"Authorization": "Bearer " + mint(session.id, user_id=session.user_id, wiki_task_id=token)}
    try:
        for method, path, body in (("GET", "/api/wiki/recovery", None),
                                   ("POST", "/api/wiki/recovery/export", None),
                                   ("POST", "/api/wiki/recovery/plan", {"retain": []})):
            response = await client.request(method, path, headers=headers, json=body)
            assert response.status_code == 403, response.text
    finally:
        tasks.close(token)


async def test_default_plan_requires_approval_and_ends_old_identity_without_editing_bytes(uncertain):
    client, root, store, original, _ = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    raw = (root / original["path"]).read_bytes()
    result = await plan(client)
    assert result["phase"] == "prepared" and result["files_count"] == 1
    entry = result["files"][0]
    assert entry["document_id"] != original["id"] and entry["revision"] == original["revision"]
    refused = await apply(client, result)
    assert refused.status_code == 409
    assert sql(store, "SELECT path FROM document_identities WHERE id=?", (original["id"],)) == [{"path": original["path"]}]
    await approve(client, result)
    complete = await finish(client, result)
    assert complete["completion_receipt"] and complete["mapping_receipt"]
    repeated = await apply(client, result)
    assert repeated.status_code == 200 and repeated.json()["completion_receipt"] == complete["completion_receipt"]
    current = registry.store(owner).read(original["path"])
    assert current["id"] == entry["document_id"]
    assert sql(store, "SELECT path FROM document_identities WHERE id=?", (original["id"],)) == [{"path": None}]
    with pytest.raises(WikiError) as gone:
        registry.store(owner).read(original["id"])
    assert gone.value.status == 404 and (root / original["path"]).read_bytes() == raw


async def test_changed_plan_and_wrong_approval_do_not_mutate_identity(uncertain):
    client, root, store, original, _ = uncertain
    result = await plan(client)
    wrong = await client.post(f"/api/wiki/recovery/{result['recovery_id']}/approve", headers=client.headers,
                              json={"plan_hash": "0" * 64})
    assert wrong.status_code == 409
    await approve(client, result)
    edited = b"# Human edit\nA new condition, after the plan.\n"
    (root / original["path"]).write_bytes(edited)
    refused = await apply(client, result)
    assert refused.status_code == 409, refused.text
    assert sql(store, "SELECT path FROM document_identities WHERE id=?", (original["id"],)) == [{"path": original["path"]}]
    assert (root / original["path"]).read_bytes() == edited
    assert sql(store, "SELECT uncertain FROM filesystem_state")[0]["uncertain"]


async def test_intake_remains_live_while_normal_store_writer_drains(uncertain, monkeypatch):
    client, root, store, _, _ = uncertain
    from server.wiki.event_inbox import EventInbox

    persisted = threading.Event()
    receive = EventInbox.receive

    def observe_receive(self, records, *args, **kwargs):
        result = receive(self, records, *args, **kwargs)
        if any(event.get("path") == "Library/new.md" for event in records):
            persisted.set()
        return result

    monkeypatch.setattr(EventInbox, "receive", observe_receive)
    held, release, draining = threading.Event(), threading.Event(), threading.Event()
    original_block = registry.block

    def hold_writer():
        with store.operation():
            held.set()
            assert release.wait(10)

    def observe_block(owner):
        draining.set()
        return original_block(owner)

    thread = threading.Thread(target=hold_writer)
    thread.start()
    assert await asyncio.to_thread(held.wait, 5)
    monkeypatch.setattr(registry, "block", observe_block)
    pending = asyncio.create_task(plan(client))
    try:
        assert await asyncio.to_thread(draining.wait, 5)
        (root / "Library/new.md").write_bytes(b"# New while draining\n")
        assert await asyncio.to_thread(persisted.wait, 4)
        received = sql(store, "SELECT payload FROM filesystem_inbox WHERE status='pending'")
        assert any(record.get("path") == "Library/new.md" for row in received for record in json.loads(row["payload"])["records"])
        assert not store.events._closed and not pending.done()
        release.set()
        result = await pending
        assert result["files_count"] == 2 and not store.events._closed
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await asyncio.to_thread(thread.join, 5)
        assert not thread.is_alive()


@pytest.mark.parametrize("stage", ["before", "install", "published"])
async def test_cold_admission_requires_publication_after_completion(uncertain, stage):
    _, root, store, original, config = uncertain
    store.close()
    code = """
import os, sys
from pathlib import Path
from server.config import settings
from server.wiki.registry import WikiRegistry
settings.wiki_dir = sys.argv[1]
registry = WikiRegistry()
manager = registry.recoveries()
plan = manager.plan(None)
args = None, plan["recovery_id"], plan["plan_hash"]
manager.approve(*args)
def crash(*args):
    path = Path(sys.argv[2])
    raw = path.read_bytes()
    path.unlink()
    path.write_bytes(raw)
    os._exit(17)
if sys.argv[3] == "before":
    registry.publish_recovery = crash
elif sys.argv[3] == "install":
    class InterruptInstallation(dict):
        def __setitem__(self, key, store):
            crash()
    registry._stores = InterruptInstallation()
for _ in range(10):
    if manager.apply(*args)["phase"] == "complete":
        os._exit(0)
raise AssertionError("handoff never reached")
"""
    result = await asyncio.to_thread(subprocess.run, [
        sys.executable, "-c", code, str(store.state), str(root / original["path"]), stage,
    ], capture_output=True, text=True, timeout=20)
    assert result.returncode == (0 if stage == "published" else 17), result.stderr
    receipt = sql(store, "SELECT * FROM filesystem_recoveries")[0]
    assert receipt["phase"] == "complete" and receipt["completion_receipt"]
    if stage == "published":
        opened = WikiStore(root, store.state, config["vault_id"])
        try:
            assert opened.read(original["path"])["id"] == json.loads(receipt["plan"])["files"][0]["document_id"]
        finally:
            opened.close()
    else:
        with pytest.raises(WikiError, match="recovery"):
            WikiStore(root, store.state, config["vault_id"])
        owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
        manager = registry.recoveries()
        with pytest.raises(WikiError, match="recovery"):
            manager.apply(owner, receipt["id"], receipt["plan_hash"])
        assert manager.plan(owner)["recovery_id"] != receipt["id"]


async def test_cold_handoff_stays_closed_after_uncertainty_clear_before_takeover(uncertain):
    client, root, store, original, config = uncertain
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    result = await plan(client)
    await approve(client, result)
    for _ in range(8):
        response = await apply(client, result)
        assert response.status_code == 200, response.text
        if response.json()["phase"] == "handoff":
            break
    else:
        raise AssertionError("Expected the persisted handoff stage")
    before = sql(store, "SELECT * FROM filesystem_recoveries")
    assert sql(store, "SELECT uncertain FROM filesystem_state") == [{"uncertain": None}]
    registry.close()
    fresh = WikiRegistry()
    try:
        for open_store in (lambda: fresh.store(owner), lambda: WikiStore(root, store.state, config["vault_id"])):
            with pytest.raises(WikiError, match="recovery") as closed:
                open_store()
            assert closed.value.status == 503
        assert sql(store, "SELECT * FROM filesystem_recoveries") == before
        assert sql(store, "SELECT id FROM document_identities WHERE path=?", (original["path"],))[0]["id"] == result["files"][0]["document_id"]
    finally:
        fresh.close()
