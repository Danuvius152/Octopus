"""The application bridge consumes the main API's parameter contract."""

import asyncio
import fcntl
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

import anyio
import pytest

from server.applications import ApplicationManager, app_scope_token
from server.routers import applications as app_routes
from server.wiki.curation import WikiCuration
from server.wiki.history import WikiHistory
from server.wiki.jobs import WikiJobs
from server.wiki.registry import registry
from server.wiki.store import revision
from server.workspace import paths_for
from tests import wiki_api as api
from tests.test_wiki_maintenance_state import client as client
from tests.test_wiki_maintenance_state import prepare

CONTENT_OPERATIONS = ["document", "restore", "snapshot/restore", "publish", "organize", "restructure", "revise"]
ADMISSION_OPERATIONS = ["maintain", "maintain-batch", "curate", "maintenance-selections"]
CONTROL_OPERATIONS = ["cancel", "retry", "verify"]


@pytest.fixture
async def bound(client, tmp_path, monkeypatch):
    root, config, jobs = await prepare(client, tmp_path, {
        "Library/note.md": "# Note\nCurrent words.\n", "Assets/raw.md": "# Asset\nCurrent words.\n",
    })
    manager = ApplicationManager()
    manager.bind(api.session_manager, api.session_manager.db)
    monkeypatch.setattr(app_routes, "_manager", manager)
    directory = paths_for(jobs.user_id).applications / "parameters"
    directory.mkdir(parents=True)
    (directory / "index.html").write_text("<p>App</p>")
    now = datetime.now(UTC).isoformat()
    await api.session_manager.db.save_application(
        app_id="parameters", name="Parameters", app_dir=str(directory),
        created_at=now, updated_at=now, agent_id=config["curator_agent_id"],
        user_id=jobs.user_id,
    )
    result = await client.put("/api/wiki/config", headers=client.headers,
                              json={"root": str(root), "curator_agent_id": config["curator_agent_id"], "app_id": "parameters"})
    assert result.status_code == 200, result.text
    jobs = WikiJobs(jobs.user_id)
    jobs.store.refresh()
    try:
        yield client, jobs, {"Authorization": "Bearer " + app_scope_token("parameters")}
    finally:
        manager.shutdown()


def human_mutations(jobs, operations):
    history = WikiHistory(jobs.store)
    path = "Library/note.md"
    original = jobs.store.path(path).read_bytes()
    changed = history.write(path, b"# Current\nCurrent editable words.\n", revision(original), "human", "prepare restore")
    return {operation: mutation_request(operation, history, path, original, changed) for operation in operations}


def human_mutation(jobs, operation):
    return human_mutations(jobs, (operation,))[operation]


def mutation_request(operation, history, path, original, changed):
    if operation == "document":
        return "PUT", {"path": path, "content": "# New\nAuthorized edit.\n", "expected_revision": changed["revision"], "reason": "Edit"}
    if operation == "restore":
        return "POST", {"change_id": changed["change_id"], "expected_revision": changed["revision"], "side": "before"}
    if operation == "snapshot/restore":
        from tests.test_wiki_history import legacy_snapshot

        snapshot = legacy_snapshot(history, {path: original})
        return "POST", {"snapshot_id": snapshot["id"], "paths": [path], "expected_revisions": {path: changed["revision"]}}
    if operation == "publish":
        return "POST", {"path": "Wiki/sources/request.md", "content": "# Request\nAuthorized source summary.\n",
                        "expected_revision": None, "reason": "Publish", "kind": "source",
                        "sources": [{"doc": path, "revision": changed["revision"], "location": "全文"}]}
    if operation == "organize":
        return "POST", {"path": path, "expected_revision": changed["revision"],
                        "key_note": "Protected opening points.", "reason": "Organize"}
    if operation == "restructure":
        blocks = WikiCuration(history.store).blocks(path)["blocks"]
        return "POST", {"path": path, "expected_revision": changed["revision"], "order": [part["id"] for part in blocks],
                        "additions": [{"before": len(blocks), "content": "Authorized structure addition.", "sources": []}],
                        "reason": "Restructure"}
    assert operation == "revise"
    return "POST", {"doc": path, "expected_revision": changed["revision"], "operation": "no_change", "reason": "Verified current words"}


def mutation_evidence(jobs):
    with jobs.store.connect() as db:
        return {str(path.relative_to(jobs.store.root)): path.read_bytes()
                for path in jobs.store.root.rglob("*") if path.is_file()}, [
            [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("changes", "operation_receipts")
        ]


async def admission_body(client, headers, operation):
    if operation == "maintain":
        return {"idempotency_key": "request", "paths": ["Library/note.md"]}
    if operation == "curate":
        return {"idempotency_key": "request"}
    if operation == "maintenance-selections":
        return {"directory": "Library", "limit": 1}
    selected = await client.post("/apps/parameters/wiki/maintenance-selections", headers=headers,
                                 json={"directory": "Library", "limit": 1})
    assert selected.status_code == 200, selected.text
    return {"selection_id": selected.json()["id"], "ordinals": [0]}


def control_body(jobs, operation):
    job = jobs.maintain("control-target", "", "Review", ["Library/note.md"], None, [], "human")
    if operation != "cancel":
        jobs.update(job["id"], status="failed")
    return f"jobs/{job['id']}/{operation}", {"operation_id": "original-control", "expected_attempt": 0,
                                            "expected_vault_id": jobs.registration["vault_id"]}


def admission_evidence(jobs):
    with jobs.store.connect() as db:
        return [[tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in (
            "jobs", "job_requests", "wiki_job_grants", "wiki_job_subscribers", "maintenance_selections",
            "maintenance_selection_items", "job_selection_evidence", "wiki_job_controls")]


async def test_external_save_during_last_database_check_is_preserved(bound, monkeypatch):
    from server.wiki import history

    client, jobs, _ = bound
    method, body = human_mutation(jobs, "document")
    target = jobs.store.path(body["path"])
    original = history.atomic
    saved = b"# Concurrent human save\n"
    edited = False

    def atomic(path, raw, **options):
        nonlocal edited
        if path != target:
            return original(path, raw, **options)
        connect = jobs.store.connect

        def external_edit(*args, **kwargs):
            nonlocal edited
            if not edited:
                target.write_bytes(saved)
                edited = True
            return connect(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(jobs.store, "connect", external_edit)
            return original(path, raw, **options)

    monkeypatch.setattr(history, "atomic", atomic)
    before = mutation_evidence(jobs)[1][0]
    response = await client.request(method, "/api/wiki/document", json=body)
    assert edited and response.status_code == 409, response.text
    assert target.read_bytes() == saved
    changes = mutation_evidence(jobs)[1][0][len(before):]
    assert changes and all(row[6] == "conflict" for row in changes)


@pytest.mark.parametrize("operation", CONTENT_OPERATIONS + ["delete", "confirm_sources"])
async def test_revoked_bearer_cannot_finish_prepared_content(bound, monkeypatch, operation):
    from server import deps

    client, jobs, _ = bound
    if operation == "delete":
        created = WikiHistory(jobs.store).write("Library/new.md", b"# Keep me", None, "human", "create")
        method, operation = "POST", "restore"
        body = {"change_id": created["change_id"], "expected_revision": created["revision"], "side": "before"}
    elif operation == "confirm_sources":
        source = jobs.store.read("Library/note.md")
        summary = jobs.store.root / "summary.md"
        summary.write_text("---\ntype: Synthesis\nsources:\n  - {resource: Library/note.md, revision: '"
                           + source["revision"] + "', location: L2-L2}\n---\n# Summary\nCurrent facts.\n")
        target = jobs.store.read("summary.md")
        method, operation = "POST", "revise"
        body = {"doc": target["id"], "expected_revision": target["revision"], "operation": "confirm_sources",
                "checks": [{"resource": "Library/note.md", "doc": source["id"],
                            "revision": source["revision"], "location": "L2-L2"}], "reason": "Rechecked"}
    else:
        method, body = human_mutation(jobs, operation)
    files, records = mutation_evidence(jobs)
    receipt_only = operation == "revise"
    table = "operation_receipts" if receipt_only else "changes"
    entered, release = api.hold_wiki_sql(
        monkeypatch, lambda sql: sql.startswith("INSERT INTO " + table), committed=not receipt_only,
    )
    pending = asyncio.create_task(client.request(method, "/api/wiki/" + operation, json=body))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
    finally:
        release.set()
        response = await asyncio.wait_for(pending, 5)
    assert response.status_code == 403, response.text
    after, evidence = mutation_evidence(jobs)
    assert after == files
    if receipt_only:
        assert evidence == records
    else:
        assert evidence[0][:-1] == records[0]
        assert evidence[0][-1][6] == "rejected"


@pytest.mark.parametrize("same_bytes", [True, False])
async def test_no_change_refuses_replaced_document_inside_receipt(bound, monkeypatch, same_bytes):
    client, jobs, _ = bound
    method, body = human_mutation(jobs, "revise")
    path = jobs.store.path("Library/note.md")
    before = mutation_evidence(jobs)[1]
    entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO operation_receipts"))
    request = asyncio.create_task(client.request(method, "/api/wiki/revise", json=body))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        replacement = path.with_suffix(".tmp")
        replacement.write_bytes(path.read_bytes() if same_bytes else b"external")
        replacement.replace(path)
    finally:
        release.set()
        response = await request
    assert response.status_code == 409, response.text
    assert mutation_evidence(jobs)[1] == before


async def test_app_owner_cannot_revive_the_request_during_registration_lookup(bound, monkeypatch):
    from server import deps

    client, jobs, headers = bound
    method, body = human_mutation(jobs, "document")
    original = registry.config
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def slow_lookup(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, "config", slow_lookup)
    url = "/apps/parameters/wiki/document"
    before = mutation_evidence(jobs)
    request = asyncio.create_task(client.request(method, url, headers=headers, json=body))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await deps.get_user_manager().set_disabled(jobs.user_id, True)
        await deps.get_user_manager().set_disabled(jobs.user_id, False)
    finally:
        release.set()
        response = await request
    assert response.status_code == 401, response.text
    assert mutation_evidence(jobs) == before
    assert (await client.request(method, url, headers=headers, json=body)).status_code == 200


@pytest.mark.parametrize("keep", [True, False])
async def test_app_account_bearer_observes_bulk_revocation(bound, monkeypatch, keep):
    from server import deps
    from server.users import token_digest

    client, jobs, _ = bound
    manager = deps.get_user_manager()
    token = client.headers["Authorization"].removeprefix("Bearer ")
    other = await manager.issue_token(jobs.user_id)
    method, body = human_mutation(jobs, "document")
    before = jobs.store.path(body["path"]).read_bytes()
    entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO changes"), committed=True)
    pending = asyncio.create_task(client.request(method, "/apps/parameters/wiki/document", json=body))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await manager.db.revoke_all_tokens(jobs.user_id, at=datetime.now(UTC).isoformat(),
                                           keep=token_digest(token if keep else other))
    finally:
        release.set()
        response = await asyncio.wait_for(pending, 5)
    assert response.status_code == (200 if keep else 401), response.text
    assert jobs.store.path(body["path"]).read_bytes() == (body["content"].encode() if keep else before)


async def test_expiry_during_conflict_rolls_back_the_proposal(bound, monkeypatch):
    from server.db import base

    client, jobs, _ = bound
    method, body = human_mutation(jobs, "document")
    body["expected_revision"] = "0" * 64
    before = mutation_evidence(jobs)
    entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO changes"))
    pending = asyncio.create_task(client.request(method, "/api/wiki/document", json=body))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        monkeypatch.setattr(base, "is_expired", lambda _: True)
    finally:
        release.set()
        response = await asyncio.wait_for(pending, 5)
    assert response.status_code == 403, response.text
    assert mutation_evidence(jobs) == before


async def test_revoked_curate_replay_cannot_subscribe_or_wake(bound, monkeypatch):
    from server import deps
    from server.wiki.jobs import worker

    client, jobs, headers = bound
    body = {"idempotency_key": "curate-repeat", "scope": "Review current documents"}
    wakes = []
    monkeypatch.setattr(worker, "wake", wakes.append)
    first = await client.post("/api/wiki/curate", json=body)
    assert first.status_code == 200 and first.json()["status"] == "queued"
    wakes.clear()

    def subscriptions():
        with jobs.store.connect() as db:
            return [list(map(tuple, db.execute(f"SELECT * FROM {table} ORDER BY rowid")))
                    for table in ("wiki_job_subscribers", "wiki_job_deliveries")]

    before = subscriptions()
    entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO wiki_job_deliveries"))
    pending = asyncio.create_task(client.post("/apps/parameters/wiki/curate", headers=headers, json=body))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await deps.get_user_manager().set_disabled(jobs.user_id, True)
        await deps.get_user_manager().set_disabled(jobs.user_id, False)
    finally:
        release.set()
        result = await pending
    assert result.status_code == 401, result.text
    assert subscriptions() == before and not wakes


@pytest.mark.parametrize("operation", ADMISSION_OPERATIONS + CONTROL_OPERATIONS)
async def test_disabled_app_owner_cannot_commit_admission_or_control(bound, monkeypatch, operation):
    from server import deps

    client, jobs, headers = bound
    if operation in CONTROL_OPERATIONS:
        endpoint, body = control_body(jobs, operation)
        table = "wiki_job_controls"
    else:
        endpoint, body = operation, await admission_body(client, headers, operation)
        table = "maintenance_selections" if operation == "maintenance-selections" else "jobs"
    before = admission_evidence(jobs)
    entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO " + table))
    pending = asyncio.create_task(client.post(f"/apps/parameters/wiki/{endpoint}", headers=headers, json=body))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await deps.get_user_manager().set_disabled(jobs.user_id, True)
        await deps.get_user_manager().set_disabled(jobs.user_id, False)
    finally:
        release.set()
        result = await asyncio.wait_for(pending, 5)
    assert result.status_code == 401, result.text
    assert admission_evidence(jobs) == before


@pytest.mark.parametrize("managed", [False, True])
async def test_revoked_first_registration_cannot_claim_vault(client, tmp_path, monkeypatch, managed):
    from server import deps, service_installation

    root = tmp_path / "new"
    root.mkdir()
    agent = await api.session_manager.db.get_system_agent()
    if managed:
        monkeypatch.setattr(service_installation, "read_service_profile", lambda config: object())
    original = service_installation._check_installation_range
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def held(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == root:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(4)
        return result

    monkeypatch.setattr(service_installation, "_check_installation_range", held)
    request = asyncio.create_task(client.put("/api/wiki/config", json={
        "root": str(root), "curator_agent_id": agent["id"]}))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
    finally:
        release.set()
        result = await request
    assert result.status_code == 403, result.text
    assert not list(root.iterdir())
    state = registry.state(agent["user_id"])
    assert not (state / "index.sqlite3").exists() and not (state / "config.json").exists()


async def test_configure_rejects_a_bearer_revoked_during_root_lookup(bound, monkeypatch):
    from server import deps

    client, jobs, _ = bound
    original = api.session_manager._owner_extra_roots

    async def lookup(user_id):
        roots = await original(user_id)
        await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
        return roots

    monkeypatch.setattr(api.session_manager, "_owner_extra_roots", lookup)
    result = await client.put("/api/wiki/config", json={
        "root": str(jobs.store.root), "curator_agent_id": jobs.registration["curator_agent_id"],
    })
    assert result.status_code == 403, result.text
    assert registry.config(jobs.user_id) == jobs.registration


@pytest.mark.parametrize("operation", ADMISSION_OPERATIONS + CONTROL_OPERATIONS)
@pytest.mark.parametrize("committed", [False, True])
async def test_app_effect_retains_commit_and_handoff_after_http_cancellation(bound, monkeypatch, operation, committed):
    client, jobs, headers = bound
    if operation in CONTROL_OPERATIONS:
        endpoint, body = control_body(jobs, operation)
        table = "wiki_job_controls"
    else:
        endpoint, body = operation, await admission_body(client, headers, operation)
        table = "maintenance_selections" if operation == "maintenance-selections" else "jobs"
    entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO " + table), committed=committed)
    deleting = asyncio.Event()
    delete = app_routes._get_manager().delete_application

    async def observe_delete(*args, **kwargs):
        deleting.set()
        await delete(*args, **kwargs)

    monkeypatch.setattr(app_routes._get_manager(), "delete_application", observe_delete)
    pending = asyncio.create_task(client.post(f"/apps/parameters/wiki/{endpoint}", headers=headers, json=body))
    deletion = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        pending.cancel()
        deletion = asyncio.create_task(client.delete("/api/applications/parameters", headers=client.headers,
                                                    params={"keep_files": "true"}))
        await asyncio.wait_for(deleting.wait(), 3)
        assert not deletion.done(), "App deletion escaped an original commit/handoff"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 3)
        deleted = await asyncio.wait_for(deletion, 3)
        assert deleted.status_code == 204, deleted.text
        with jobs.store.connect() as db:
            if operation == "maintenance-selections":
                assert db.execute("SELECT count(*) FROM maintenance_selections").fetchone()[0] == 1
                assert db.execute("SELECT count(*) FROM maintenance_selection_items").fetchone()[0] == 1
            else:
                assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
                assert db.execute("SELECT count(*) FROM wiki_job_grants").fetchone()[0] == 1
                if operation in CONTROL_OPERATIONS:
                    assert db.execute("SELECT count(*) FROM wiki_job_controls").fetchone()[0] == 1
                    status = db.execute("SELECT status FROM jobs").fetchone()[0]
                    assert status == {"cancel": "cancelled", "retry": "queued", "verify": "completed_with_attention"}[operation]
                elif operation == "maintain-batch":
                    assert db.execute("SELECT count(*) FROM job_selection_evidence").fetchone()[0] == 1
        if operation == "cancel":
            job_id = endpoint.split("/")[1]
            await jobs.settle_cancelled(job_id, None)
            assert jobs.get(job_id)["settlement_phase"] == "confirmed"
        assert registry.config(jobs.user_id) == jobs.registration
    finally:
        release.set()
        await asyncio.gather(pending, *([deletion] if deletion else []), return_exceptions=True)


@pytest.mark.parametrize("operation", ADMISSION_OPERATIONS + CONTROL_OPERATIONS)
@pytest.mark.parametrize("change", ["rebind", "aba", "same", "delete"])
async def test_original_app_admission_eligibility_survives_body_wait(bound, operation, change):
    client, jobs, headers = bound
    if operation in CONTROL_OPERATIONS:
        endpoint, body = control_body(jobs, operation)
    else:
        endpoint, body = operation, await admission_body(client, headers, operation)
    before = admission_evidence(jobs)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_body():
        entered.set()
        await release.wait()
        yield json.dumps(body).encode()

    pending = asyncio.create_task(client.post(f"/apps/parameters/wiki/{endpoint}",
        headers={**headers, "Content-Type": "application/json"}, content=delayed_body()))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if change == "delete":
            deleted = await client.delete("/api/applications/parameters", headers=client.headers, params={"keep_files": "true"})
            assert deleted.status_code == 204, deleted.text
        else:
            registry.configure(jobs.user_id, jobs.store.root, jobs.registration["curator_agent_id"],
                               "parameters" if change == "same" else "another-app")
            if change == "aba":
                registry.configure(jobs.user_id, jobs.store.root, jobs.registration["curator_agent_id"], "parameters")
        release.set()
        response = await asyncio.wait_for(pending, 3)
        current = WikiJobs(jobs.user_id)
        if change == "same":
            assert response.status_code == 200, response.text
            assert admission_evidence(current) != before
            if operation == "cancel":
                # The HTTP receipt may precede cleanup. Keep the original
                # installation alive until its cancellation owner exits.
                job_id = response.json()["id"]
                await current.settle_cancelled(job_id, None)
                assert current.get(job_id)["settlement_phase"] == "confirmed"
        else:
            assert response.status_code in {403, 404, 409}, response.text
            assert admission_evidence(current) == before
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("keep_files", [False, True])
@pytest.mark.parametrize("phase", ["complete", "retiring", "files"])
async def test_app_deletion_rejects_unadmitted_body_without_wiki_effects(bound, monkeypatch, keep_files, phase):
    client, jobs, headers = bound
    requests = human_mutations(jobs, CONTENT_OPERATIONS)
    before = mutation_evidence(jobs)
    registration = registry.config(jobs.user_id)
    entered = {operation: asyncio.Event() for operation in requests}
    release = {operation: asyncio.Event() for operation in requests}
    deleting, finish_delete = asyncio.Event(), asyncio.Event()
    database = api.session_manager.db
    set_deletion = database.set_application_deletion

    async def hold_deletion(identifier, state):
        await set_deletion(identifier, state)
        if state["phase"] == phase:
            deleting.set()
            await finish_delete.wait()

    monkeypatch.setattr(database, "set_application_deletion", hold_deletion)

    async def delayed_body(operation, body):
        entered[operation].set()
        await release[operation].wait()
        yield json.dumps(body).encode()

    pending = {
        operation: asyncio.create_task(client.request(
            method, f"/apps/parameters/wiki/{operation}",
            headers={**headers, "Content-Type": "application/json"}, content=delayed_body(operation, body),
        ))
        for operation, (method, body) in requests.items()
    }
    deletion = None
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered.values())), 3)
        deletion = asyncio.create_task(client.delete("/api/applications/parameters", headers=client.headers,
                                                    params={"keep_files": str(keep_files).lower()}))
        if phase == "complete":
            deleted = await asyncio.wait_for(deletion, 3)
            assert deleted.status_code == 204, deleted.text
        else:
            await asyncio.wait_for(deleting.wait(), 3)
        for operation, (method, body) in requests.items():
            fresh = await client.request(method, f"/apps/parameters/wiki/{operation}", headers=headers, json=body)
            assert fresh.status_code in {404, 409}, (operation, fresh.text)
            assert mutation_evidence(jobs) == before, operation
            release[operation].set()
            response = await asyncio.wait_for(pending[operation], 3)
            assert response.status_code in {404, 409}, (operation, response.text)
            assert mutation_evidence(jobs) == before, operation
            assert registry.config(jobs.user_id) == registration, operation
        finish_delete.set()
        deleted = await asyncio.wait_for(deletion, 3)
        assert deleted.status_code == 204, deleted.text
    finally:
        for event in release.values():
            event.set()
        finish_delete.set()
        await asyncio.gather(*pending.values(), *([deletion] if deletion else []), return_exceptions=True)


@pytest.mark.parametrize("operation", CONTENT_OPERATIONS)
@pytest.mark.parametrize("rebind", [False, True])
async def test_retired_app_request_cannot_write_after_body_wait_even_when_rebound(bound, operation, rebind):
    client, jobs, headers = bound
    method, body = human_mutation(jobs, operation)
    before = mutation_evidence(jobs)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_body():
        entered.set()
        await release.wait()
        yield json.dumps(body).encode()

    pending = asyncio.create_task(client.request(method, f"/apps/parameters/wiki/{operation}",
        headers={**headers, "Content-Type": "application/json"}, content=delayed_body()))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        root = jobs.store.root
        registry.configure(jobs.user_id, root, jobs.registration["curator_agent_id"], "another-app")
        if rebind:
            registry.configure(jobs.user_id, root, jobs.registration["curator_agent_id"], "parameters")
        release.set()
        response = await asyncio.wait_for(pending, 3)
        assert response.status_code in {403, 409}, response.text
        assert mutation_evidence(WikiJobs(jobs.user_id)) == before
        # Rebinding grants new requests authority, never the old request.
        registry.configure(jobs.user_id, root, jobs.registration["curator_agent_id"], "parameters")
        fresh = await client.request(method, f"/apps/parameters/wiki/{operation}", headers=headers, json=body)
        assert fresh.status_code == 200, fresh.text
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("operation", CONTENT_OPERATIONS)
async def test_same_configuration_save_preserves_original_content_caller(bound, operation):
    client, jobs, headers = bound
    method, body = human_mutation(jobs, operation)
    before = mutation_evidence(jobs)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_body():
        entered.set()
        await release.wait()
        yield json.dumps(body).encode()

    pending = asyncio.create_task(client.request(method, f"/apps/parameters/wiki/{operation}",
        headers={**headers, "Content-Type": "application/json"}, content=delayed_body()))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        saved = registry.configure(jobs.user_id, jobs.store.root, jobs.registration["curator_agent_id"], "parameters")
        assert saved == jobs.registration
        release.set()
        response = await asyncio.wait_for(pending, 3)
        assert response.status_code == 200, response.text
        assert mutation_evidence(jobs) != before
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("cancel", ["none", "asyncio", "anyio"])
@pytest.mark.parametrize("keep_files", [False, True])
async def test_app_deletion_waits_for_admitted_file_effect_after_waiter_cancellation(bound, monkeypatch, cancel, keep_files):
    client, jobs, headers = bound
    method, body = human_mutation(jobs, "document")
    entered, deleting, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    destination = jobs.store.path("Library/note.md")
    replace = os.replace
    delete = app_routes._get_manager().delete_application
    scope = None

    def held_effect(source, target, *args, **kwargs):
        if Path(target) == destination:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "Admitted file effect was never released"
        return replace(source, target, *args, **kwargs)

    async def observe_delete(*args, **kwargs):
        deleting.set()
        await delete(*args, **kwargs)

    async def request():
        nonlocal scope
        with anyio.CancelScope() as scope:
            response = await client.request(method, "/apps/parameters/wiki/document", headers=headers, json=body)
        cancelled.set()
        return response if not scope.cancel_called else None

    monkeypatch.setattr(os, "replace", held_effect)
    monkeypatch.setattr(app_routes._get_manager(), "delete_application", observe_delete)
    pending = asyncio.create_task(request())
    deletion = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if cancel == "asyncio":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        elif cancel == "anyio":
            scope.cancel()
            await asyncio.wait_for(cancelled.wait(), 3)
        deletion = asyncio.create_task(client.delete("/api/applications/parameters", headers=client.headers,
                                                    params={"keep_files": str(keep_files).lower()}))
        await asyncio.wait_for(deleting.wait(), 3)
        assert not deletion.done()
        assert destination.read_text() == "# Current\nCurrent editable words.\n"
        release.set()
        deleted = await asyncio.wait_for(deletion, 3)
        assert deleted.status_code == 204, deleted.text
        assert destination.read_text() == body["content"]
        with jobs.store.connect() as db:
            assert db.execute("SELECT count(*) FROM operation_receipts").fetchone()[0] == 2
        assert registry.config(jobs.user_id) == jobs.registration
        if cancel == "none":
            assert (await pending).status_code == 200
    finally:
        release.set()
        await asyncio.gather(pending, *([deletion] if deletion else []), return_exceptions=True)


@pytest.mark.parametrize("operation", CONTENT_OPERATIONS)
@pytest.mark.parametrize("rebind", [False, True])
async def test_app_mutation_rechecks_registration_after_real_history_lock_wait(bound, monkeypatch, operation, rebind):
    client, jobs, headers = bound
    method, body = human_mutation(jobs, operation)
    before = mutation_evidence(jobs)
    history = WikiHistory(jobs.store)
    lock_path = history.state / "vault.lock"
    flock = fcntl.flock
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()

    def observe_flock(handle, flags):
        if flags == fcntl.LOCK_EX and getattr(handle, "name", None) == str(lock_path):
            loop.call_soon_threadsafe(entered.set)
        return flock(handle, flags)

    with lock_path.open("a+b") as handle:
        flock(handle, fcntl.LOCK_EX)
        monkeypatch.setattr(fcntl, "flock", observe_flock)
        pending = asyncio.create_task(client.request(method, f"/apps/parameters/wiki/{operation}", headers=headers, json=body))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait_for(asyncio.to_thread(registry.configure, jobs.user_id, jobs.store.root,
                jobs.registration["curator_agent_id"], "another-app"), 3)
            if rebind:
                await asyncio.wait_for(asyncio.to_thread(registry.configure, jobs.user_id, jobs.store.root,
                    jobs.registration["curator_agent_id"], "parameters"), 3)
            assert not pending.done()
        finally:
            flock(handle, fcntl.LOCK_UN)
            response = await asyncio.wait_for(pending, 3)
    assert response.status_code in {403, 409}, response.text
    assert mutation_evidence(WikiJobs(jobs.user_id)) == before


@pytest.mark.parametrize("operation", CONTENT_OPERATIONS)
async def test_protected_human_mutation_finishes_before_rebinding_can_commit(bound, monkeypatch, operation):
    client, jobs, headers = bound
    original = jobs.store.path("Library/note.md").read_bytes()
    method, body = human_mutation(jobs, operation)
    entered, changing = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    replace = os.replace
    destination = jobs.store.root / body.get("path", "Library/note.md")
    account = registry._account_lock(jobs.user_id)

    def held_effect(source, target, *args, **kwargs):
        if Path(target).resolve() == destination:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "Original protected write did not resume"
        return replace(source, target, *args, **kwargs)

    def rebind():
        # Probe the real lock from the competing thread. No authorization or
        # effect boundary is replaced; configure itself must wait on this lock.
        acquired = account.acquire(blocking=False)
        if acquired:
            account.release()
        assert not acquired, "The file effect escaped its registration protection"
        loop.call_soon_threadsafe(changing.set)
        return registry.configure(jobs.user_id, jobs.store.root, jobs.registration["curator_agent_id"], "another-app")

    monkeypatch.setattr(os, "replace", held_effect)
    if operation == "revise":
        entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO operation_receipts"))
    pending = asyncio.create_task(client.request(method, f"/apps/parameters/wiki/{operation}", headers=headers, json=body))
    change = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        change = asyncio.create_task(asyncio.to_thread(rebind))
        await asyncio.wait_for(changing.wait(), 3)
        assert not change.done()
        release.set()
        response, config = await asyncio.wait_for(asyncio.gather(pending, change), 5)
        assert response.status_code == 200, response.text
        assert config["app_id"] == "another-app"
        if operation in {"document", "restore", "snapshot/restore"}:
            expected = body["content"].encode() if operation == "document" else original
            assert destination.read_bytes() == expected
        elif operation == "revise":
            assert not response.json()["changed"] and response.json()["receipt_id"]
        else:
            expected_text = {"publish": "Authorized source summary.", "organize": "Protected opening points.",
                             "restructure": "Authorized structure addition."}[operation]
            assert expected_text in destination.read_text()
        before_refusal = mutation_evidence(WikiJobs(jobs.user_id))
        history = WikiHistory(registry.store(jobs.user_id)).history("Library/note.md")["items"]
        assert history and all(row["status"] == "applied" for row in history)
        refused = await client.request(method, f"/apps/parameters/wiki/{operation}", headers=headers, json=body)
        assert refused.status_code == 403
        assert mutation_evidence(WikiJobs(jobs.user_id)) == before_refusal
    finally:
        release.set()
        await asyncio.gather(pending, *([change] if change else []), return_exceptions=True)


@pytest.mark.parametrize("operation", ["maintain", "maintain-batch", "curate"])
async def test_admitted_wiki_worker_continues_after_app_deletion(bound, monkeypatch, operation):
    from server.wiki import jobs as jobs_module
    from server.wiki.jobs import WikiWorker
    from tests.fake_run import capture_model_runs

    client, jobs, headers = bound
    body = await admission_body(client, headers, operation)
    runs = capture_model_runs(api.session_manager, monkeypatch, hold=True)
    worker = WikiWorker()
    monkeypatch.setattr(jobs_module, "worker", worker)
    await worker.start(api.session_manager)
    try:
        accepted = await client.post(f"/apps/parameters/wiki/{operation}", headers=headers, json=body)
        assert accepted.status_code == 200, accepted.text
        job_id = accepted.json()["jobs"][0]["id"] if operation == "maintain-batch" else accepted.json()["id"]
        async with asyncio.timeout(3):
            while not runs:
                await asyncio.sleep(0)
        original = runs[0]
        original_worker = worker.tasks[jobs.user_id]
        deleted = await asyncio.wait_for(client.delete("/api/applications/parameters", headers=client.headers,
                                                       params={"keep_files": "true"}), 3)
        assert deleted.status_code == 204, deleted.text
        assert api.session_manager.get_session(original.session_id) is not None
        assert not original.release.is_set(), "App deletion retired the independent Wiki execution"
        original.release.set()
        await asyncio.wait_for(asyncio.shield(original_worker), 3)
        current = jobs.get(job_id)
        assert current["status"] == "completed_with_attention"  # The controlled model publishes no receipt.
        assert current["grant"]["registration_generation"] == jobs.registration["registration_generation"]
        terminal = await api.session_manager.db.get_committed_terminal(original.session_id, original.request_id)
        assert terminal["status"] == "success"
        assert registry.config(jobs.user_id) == jobs.registration
        assert len(runs) == 1
    finally:
        for run in runs:
            run.release.set()
        await worker.stop()


@pytest.mark.parametrize("window", ["before-settlement", "before-registration", "after-settlement", "after-claim", "before-commit"])
async def test_verification_keeps_original_dispatch_across_retry(bound, monkeypatch, window):
    from server.wiki import jobs as module
    from tests.fake_run import capture_model_runs

    client, jobs, headers = bound
    runs = capture_model_runs(api.session_manager, monkeypatch)
    job = jobs.maintain("verify-retry", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    job_id = job["id"]
    jobs.mark_cancelled(job_id)
    await jobs.settle_cancelled(job_id, None)
    original = jobs.get(job_id)
    assert original["settlement_phase"] == "confirmed"
    settle, offload = WikiJobs.settle_cancelled, module._io
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause():
        entered.set()
        await release.wait()

    async def settlement(self, *args, **kwargs):
        if window == "before-settlement":
            await pause()
        await settle(self, *args, **kwargs)
        if window in {"after-settlement", "after-claim"}:
            await pause()

    async def offload_commit(function, *args, **kwargs):
        if window == "before-commit" and getattr(function, "__func__", None) is WikiJobs._commit_verification:
            await pause()
        result = await offload(function, *args, **kwargs)
        if window == "before-registration" and any(getattr(arg, "__func__", None) is WikiJobs._capture_dispatch for arg in args):
            await pause()
        return result

    monkeypatch.setattr(WikiJobs, "settle_cancelled", settlement)
    monkeypatch.setattr(module, "_io", offload_commit)
    pending = asyncio.create_task(client.post(
        f"/apps/parameters/wiki/jobs/{job_id}/verify", headers=headers,
        json={"operation_id": "old-verify", "expected_attempt": original["attempt"]},
    ))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        assert jobs.retry(job_id)["status"] == "queued"
        if window == "after-claim":
            assert jobs.next_queued() == job_id
            jobs.update(job_id, status="failed", error="Successor failed")
        else:
            # Requeue changes dispatch immediately, but not the attempt until claim.
            assert jobs.mark_cancelled(job_id)["attempt"] == original["attempt"]
            if window == "before-commit":
                await settle(jobs, job_id, None)
        successor = jobs.get(job_id)
        if window == "before-commit":
            assert jobs.verification_input(successor) == jobs.verification_input(original)
        before = admission_evidence(jobs)
    finally:
        release.set()
        response = await pending
    assert response.status_code == 409, response.text
    assert jobs.get(job_id) == successor
    assert admission_evidence(jobs) == before
    assert not runs


async def test_verify_cannot_start_cancellation_settlement_after_revocation(bound, monkeypatch):
    from server import deps
    from server.wiki.store import WikiStore

    client, jobs, _ = bound
    job = jobs.maintain("verify-cancel", "", "Review", ["Library/note.md"], None, [], "human")
    job = jobs.mark_cancelled(job["id"])
    before = admission_evidence(jobs)
    refresh = WikiStore.refresh
    loop = asyncio.get_running_loop()

    def revoke_after_refresh(store):
        refresh(store)
        revoke = deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
        asyncio.run_coroutine_threadsafe(revoke, loop).result(timeout=5)

    monkeypatch.setattr(WikiStore, "refresh", revoke_after_refresh)
    result = await client.post(f"/api/wiki/jobs/{job['id']}/verify", json={
        "operation_id": "verify-cancel", "expected_attempt": job["attempt"]})
    assert result.status_code == 403, result.text
    assert jobs.get(job["id"])["settlement_phase"] == job["settlement_phase"]
    assert admission_evidence(jobs) == before


async def test_verify_rechecks_cancelled_owner_before_settling_items(bound, monkeypatch):
    from server import deps
    from server.wiki.jobs import WikiWorker

    client, jobs, headers = bound
    job = jobs.maintain("cancel-verify", "", "Create", [], None, [], "human",
                        creation={"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]})
    job = jobs.mark_cancelled(job["id"])
    before = admission_evidence(jobs)
    entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("UPDATE jobs SET items="))
    pending = asyncio.create_task(client.post(f"/api/wiki/jobs/{job['id']}/verify", json={
        "operation_id": "recheck", "expected_attempt": job["attempt"]}))
    worker = WikiWorker()
    try:
        await asyncio.wait_for(entered.wait(), 3)
        stopping = asyncio.create_task(worker.stop())
        await asyncio.sleep(0)
        assert worker._stopping and not stopping.done()
        await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
    finally:
        release.set()
        result = await pending
    assert result.status_code == 403, result.text
    await asyncio.wait_for(stopping, 3)
    assert not worker.drain_blockers()
    assert admission_evidence(jobs) == before
    current = jobs.get(job["id"])
    assert current["settlement_phase"] == "pending"
    assert current["grant"]["reservations"][0]["state"] == "reserved"
    key = (str(jobs.store.state), job["id"], job["attempt"])
    response = await client.post(f"/apps/parameters/wiki/jobs/{job['id']}/cancel", headers=headers,
                                 json={"operation_id": "accepted-cancel", "expected_attempt": job["attempt"]})
    assert response.status_code == 200, response.text
    if stopping := WikiWorker.cancellations.get(key):
        await asyncio.wait_for(asyncio.shield(stopping), 3)
    settled = jobs.get(job["id"])
    assert settled["settlement_phase"] == "confirmed"
    assert settled["grant"]["reservations"][0]["state"] == "released"
    assert key not in WikiWorker.cancellations


async def retired_execution(jobs, monkeypatch, phase):
    from server.wiki import job_execution
    from server.wiki.jobs import worker
    from tests.fake_run import capture_model_runs

    manager = api.session_manager
    runs = capture_model_runs(manager, monkeypatch)
    session = await manager.create_session(jobs.registration["curator_agent_id"])
    receipt = await manager.start_message(session.id, "Complete the original execution")
    assert (await receipt.wait()).outcome.status == "success"
    await manager.await_session_execution(session.id)
    job = jobs.maintain("verify-target", "", "Review", ["Library/note.md"], None, [], "human")
    running = jobs.update(job["id"], status="running")
    reference = job_execution.prepare(jobs, running, running["items"], session.id, receipt.request_id)
    job_execution.transition(jobs, job["id"], reference, phase, retired=True, recording_state="pending")
    jobs.update(job["id"], status="interrupted")
    monkeypatch.setattr(worker, "manager", manager)
    return session, running, runs


@pytest.mark.parametrize(("window", "action", "failed"), [
    ("owner", "retry", False), ("write", "retry", False), ("commit", "retry", False),
    ("commit", "readmit", False), ("commit", "other-job", False),
    ("owner", "retry", True), ("commit", "retry", True), ("commit", "other-job", True),
])
async def test_verify_archive_is_scoped_to_original_dispatch(bound, monkeypatch, window, action, failed):
    from server.db.transaction import Transaction
    from tests.session_runtime import fail_destination_owner

    client, jobs, headers = bound
    manager = api.session_manager
    # Once verification records the terminal, an accepted, retired request
    # with unfinished work permits retry. An unknown item would still block it.
    session, job, runs = await retired_execution(jobs, monkeypatch, "accepted")
    if failed:
        owner = await fail_destination_owner(manager, session, monkeypatch)
        await owner.state_cleanup
    target_id = job["id"]
    if action == "readmit":
        registry.configure(jobs.user_id, jobs.store.root, "new-curator", "parameters")
        jobs = WikiJobs(jobs.user_id)
    elif action == "other-job":
        other = jobs.maintain("other", "", "Review", ["Library/note.md"], None, [], "human")
        target_id = jobs.update(other["id"], status="failed")["id"]
    entered, release = asyncio.Event(), asyncio.Event()
    closed = []
    retire_resources = manager._retire_archive_resources

    async def after_close(original_session):
        closed.append(original_session.id)
        await retire_resources(original_session)

    monkeypatch.setattr(manager, "_retire_archive_resources", after_close)
    target, method = {
        "owner": (manager, "_close_original_execution"),
        "write": (manager.db, "update_session_field"),
        "commit": (Transaction, "execute"),
    }[window]
    original = getattr(target, method)

    async def held(*args, **kwargs):
        if window == "commit":
            result = await original(*args, **kwargs)
            if args[1].startswith("UPDATE sessions SET archived = ?") and args[2][-1] == session.id:
                entered.set()
                await release.wait()
            return result
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, method, held)
    pending = asyncio.create_task(client.post(
        f"/apps/parameters/wiki/jobs/{job['id']}/verify", headers=headers,
        json={"operation_id": "verify-original", "expected_attempt": job["attempt"]},
    ))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        if action == "readmit":
            successor = await registry.run_sync(jobs.readmit, target_id, ["Library/note.md"])
        else:
            successor = await registry.run_sync(jobs.retry, target_id)
        assert successor["status"] == "queued"
    finally:
        release.set()
        response = await asyncio.wait_for(pending, 4)
    assert len(runs) == 1
    assert jobs.get(target_id) == successor
    archived = (await manager.db.get_session_binding(session.id))["archived"]
    with jobs.store.connect() as db:
        receipt = db.execute("SELECT 1 FROM wiki_job_controls WHERE job_id=? AND operation_id=?",
                             (job["id"], "verify-original")).fetchone()
    if action == "other-job":
        assert response.status_code == 200, response.text
        assert archived and receipt and manager.get_session(session.id) is None
    else:
        assert response.status_code == 409, response.text
        assert closed == ([] if window == "owner" else [session.id])
        assert not archived and not receipt
        assert manager.get_session(session.id) is session
        assert session._admission_closed is failed


@pytest.mark.parametrize("change", ["rebind", "aba", "disable", "archive", "transition", "archive-write", "archive-owner",
                                    "archive-owner-aba", "archive-write-aba"])
async def test_verify_rechecks_original_binding_before_recovering_prior_execution(bound, monkeypatch, change):
    client, jobs, headers = bound
    manager = api.session_manager
    session, job, runs = await retired_execution(jobs, monkeypatch, "unknown")
    entered, release = asyncio.Event(), asyncio.Event()
    retirement_threads = []
    original_release = jobs.store.release_events

    def retire():
        retirement_threads.append(threading.get_ident())
        original_release()

    monkeypatch.setattr(jobs.store, "release_events", retire)
    phase = change.removesuffix("-aba")
    target, lookup = {
        "archive": (manager.db, "blocked_writer"),
        "archive-write": (manager.db, "update_session_field"),
        "archive-owner": (manager, "_close_original_execution"),
    }.get(phase, (manager.db, "get_committed_terminal"))
    original = getattr(target, lookup)

    async def held_lookup(*args, **kwargs):
        if phase in {"archive-write", "archive-owner"}:
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        result = await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    if change == "transition":
        entered, release = api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("UPDATE jobs SET items="))
    else:
        monkeypatch.setattr(target, lookup, held_lookup)
    before = admission_evidence(jobs)
    pending = asyncio.create_task(client.post(f"/apps/parameters/wiki/jobs/{job['id']}/verify", headers=headers,
        json={"operation_id": "verify-original", "expected_attempt": job["attempt"]}))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        rebound = change == "rebind" or change.endswith("aba")
        if not rebound:
            await manager.db.set_user_disabled(jobs.user_id, at=datetime.now(UTC).isoformat())
        else:
            registry.configure(jobs.user_id, jobs.store.root, jobs.registration["curator_agent_id"], "another-app")
            if change.endswith("aba"):
                registry.configure(jobs.user_id, jobs.store.root, jobs.registration["curator_agent_id"], "parameters")
        release.set()
        response = await asyncio.wait_for(pending, 3)
        # A captured Store can retire during the main-database wait; its
        # existing 503 is a refusal, never authority to reacquire for effects.
        assert response.status_code in ({403, 409, 503} if rebound else {401}), response.text
        assert len(runs) == 1
        if rebound:
            assert retirement_threads and threading.get_ident() not in retirement_threads
        current = WikiJobs(jobs.user_id)
        assert not (await manager.db.get_session_binding(session.id))["archived"]
        assert manager.get_session(session.id) is session
        if change.startswith("archive"):
            assert not session._admission_closed
            # Preceding authorized recovery is durable, not a control receipt.
            assert admission_evidence(current)[-1] == before[-1]
            return
        assert admission_evidence(current) == before
        assert current.get(job["id"])["items"][0]["worker_request"]["phase"] == "unknown"
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


async def test_unrelated_app_can_commit_while_an_original_app_file_effect_waits(bound, tmp_path, monkeypatch):
    from tests.accounts import create_account

    client, jobs, headers = bound
    method, body = human_mutation(jobs, "document")
    database = api.session_manager.db
    other, token = await create_account(database, username="other-app-owner", extra_roots=[tmp_path])
    directory = paths_for(other["id"]).applications / "unrelated"
    directory.mkdir(parents=True)
    now = datetime.now(UTC).isoformat()
    await database.save_application(app_id="unrelated", name="Other App", app_dir=str(directory),
                                    created_at=now, updated_at=now, user_id=other["id"])
    agent = await database.get_system_agent(other["id"])
    root = tmp_path / "other-vault"
    root.mkdir()
    (root / "note.md").write_text("# Other\nIndependent current words.\n")
    configured = await client.put("/api/wiki/config", headers={"Authorization": "Bearer " + token}, json={
        "root": str(root), "curator_agent_id": agent["id"], "app_id": "unrelated"})
    assert configured.status_code == 200, configured.text
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    replace = os.replace
    destination = jobs.store.path("Library/note.md")

    def held_effect(source, target, *args, **kwargs):
        if Path(target) == destination:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "Original effect was not released"
        return replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", held_effect)
    pending = asyncio.create_task(client.request(method, "/apps/parameters/wiki/document", headers=headers, json=body))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        accepted = await asyncio.wait_for(client.put("/apps/unrelated/wiki/document", headers={
            "Authorization": "Bearer " + app_scope_token("unrelated")}, json={
                "path": "note.md", "content": "# Other\nIndependent new words.\n",
                "expected_revision": revision((root / "note.md").read_bytes()), "reason": "Independent edit"}), 3)
        assert accepted.status_code == 200, accepted.text
        assert (root / "note.md").read_text() == "# Other\nIndependent new words.\n"
        assert not pending.done()
        release.set()
        assert (await pending).status_code == 200
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


async def test_app_cancel_uses_the_original_job_and_rejects_stale_target_without_effects(bound):
    client, jobs, headers = bound
    original = jobs.maintain("original", "", "Review", ["Library/note.md"], None, [], "human")
    other = jobs.maintain("other", "", "Review", ["Library/note.md"], None, [], "human")
    for body in ({"expected_attempt": 9}, {"expected_vault_id": "another-vault"}, {"expected_attempt": True}):
        for base, auth in (("/api/wiki", client.headers), ("/apps/parameters/wiki", headers)):
            rejected = await client.post(f"{base}/jobs/{original['id']}/cancel", headers=auth, json=body)
            assert rejected.status_code == (422 if body.get("expected_attempt") is True else 409), rejected.text
            assert jobs.get(original["id"])["status"] == "queued"
    accepted = await client.post(f"/apps/parameters/wiki/jobs/{original['id']}/cancel", headers=headers,
                                 json={"expected_attempt": original["attempt"], "expected_vault_id": jobs.registration["vault_id"]})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["id"] == original["id"]
    assert jobs.get(original["id"])["status"] == "cancelled"
    assert jobs.get(other["id"])["status"] == "queued"
    verified = await client.post(f"/apps/parameters/wiki/jobs/{original['id']}/verify", headers=headers,
                                 json={"expected_attempt": original["attempt"],
                                       "expected_vault_id": jobs.registration["vault_id"]})
    assert verified.status_code == 200, verified.text
    assert verified.json()["id"] == original["id"]
    assert verified.json()["settlement_phase"] == "confirmed"
    retried = await client.post(f"/apps/parameters/wiki/jobs/{original['id']}/retry", headers=headers,
                                json={"expected_vault_id": jobs.registration["vault_id"]})
    assert retried.status_code == 200 and retried.json()["id"] == original["id"], retried.text
    assert jobs.get(original["id"])["status"] == "queued"


async def test_app_keeps_its_operation_allowlist_and_empty_path_validation(bound, monkeypatch):
    # The optional static mount otherwise answers partial API matches before 405/307.
    monkeypatch.setattr(api.app.router, "routes", [r for r in api.app.routes if r.name != "spa"])
    client, jobs, headers = bound
    before = admission_evidence(jobs)
    for method, operation, app_status, public_status in [
        ("GET", "jobs//details?limit=0", 422, 404),
        ("GET", "jobs/x/outputs/", 422, 404),
        ("GET", "jobs/unknown/outputs/missing?attempt=0", 404, 404),
        ("GET", "jobs/unknown/cancel", 404, 405),
        ("POST", "jobs/unknown/readmit", 404, 422),
        ("GET", "maintenance-selections/", 404, 307),
        ("PUT", "config", 404, 422),
        ("GET", "guide", 404, 422),
        ("GET", "recovery", 404, 200),
    ]:
        for base, auth, status in (("/apps/parameters/wiki", headers, app_status),
                                   ("/api/wiki", client.headers, public_status)):
            response = await client.request(method, f"{base}/{operation}", headers=auth)
            assert response.status_code == status, (method, operation, response.text)
    assert admission_evidence(jobs) == before


async def test_app_and_main_batch_media_types(bound):
    client, _, headers = bound
    raw = b'{"items":[{"doc":"Library/note.md"}]}'
    for media, app_status, public_status in [
        (None, 200, 422), ("Application/JSON; charset=UTF-8", 200, 200),
        ("application/wiki+json", 200, 200), ("text/plain", 422, 422),
    ]:
        for base, auth, status in (("/apps/parameters/wiki", headers, app_status),
                                   ("/api/wiki", client.headers, public_status)):
            request_headers = dict(auth)
            if media:
                request_headers["Content-Type"] = media
            response = await client.post(f"{base}/read-many", content=raw, headers=request_headers)
            assert response.status_code == status, (media, response.text)
            if status == 200:
                assert "Current words." in response.text


async def test_app_and_main_api_parse_boolean_aliases_and_invalid_values_identically(bound):
    client, _, headers = bound
    # Read-only variants share the same account, vault and application binding.
    for value in ["true", "false", "1", "0", "on", "OFF", "yes", "invalid"]:
        params = {"include_assets": value}
        main = await client.get("/api/wiki/documents", headers=client.headers, params=params)
        bridged = await client.get("/apps/parameters/wiki/documents", headers=headers, params=params)
        assert main.status_code == bridged.status_code, (value, main.text, bridged.text)
        if main.status_code == 200:
            assert [row["path"] for row in main.json()["items"]] == [row["path"] for row in bridged.json()["items"]], value
        else:
            assert main.status_code == 422, value


async def test_shared_query_defaults_types_and_bounds_match_the_main_route(bound):
    client, jobs, headers = bound
    for operation, params in [
        ("read", {}), ("read", {"doc": "Library/note.md", "length": "0"}),
        ("read", {"doc": "Library/note.md", "length": "24001"}),
        ("read", {"doc": "Library/note.md", "view": "unknown"}),
        ("documents", {"offset": "-1"}), ("documents", {"limit": "101"}),
        ("documents", {"limit": "1.0"}), ("search", {"query": "Note", "intent": "unknown"}),
        ("jobs", {"limit": "101"}), ("jobs", {"limit": "1"}),
    ]:
        main = await client.get(f"/api/wiki/{operation}", headers=client.headers, params=params)
        bridged = await client.get(f"/apps/parameters/wiki/{operation}", headers=headers, params=params)
        assert main.status_code == bridged.status_code, (operation, params, main.text, bridged.text)
        assert main.status_code in {200, 422}, (operation, params, main.text)
        assert jobs.list()["items"] == [], (operation, params)


@pytest.mark.parametrize("operation", ["verify", "cancel", "retry"])
async def test_job_control_body_contract_matches_without_rejected_effects(bound, monkeypatch, operation):
    client, _, headers = bound
    calls = []

    def control(self, job_id, *args, **kwargs):
        calls.append(job_id)
        return {"id": job_id}

    async def async_control(self, job_id, *args, **kwargs):
        return control(self, job_id, *args, **kwargs)

    monkeypatch.setattr(WikiJobs, operation, control if operation == "retry" else async_control)
    for body, valid in [
        ("", True), ("null", True), ("{}", True),
        ('{"expected_attempt":0}', True), ('{"expected_attempt":true}', False),
        ('{"expected_attempt":-1}', False), ('{"expected_attempt":"one"}', False),
        ('{"unexpected":1}', False), ('{"operation_id":""}', False),
        ('[]', False), ('false', False), ('"text"', False), ('{', False),
    ]:
        expected = 200 if valid and (operation != "verify" or body not in {"", "null"}) else 422
        expected_calls = ["original"] if expected == 200 else []
        for base, auth in (("/api/wiki", client.headers), ("/apps/parameters/wiki", headers)):
            calls.clear()
            response = await client.post(
                f"{base}/jobs/original/{operation}", headers={**auth, "Content-Type": "application/json"}, content=body,
            )
            assert response.status_code == expected, (base, body, response.text)
            assert calls == expected_calls, (base, body, calls)


@pytest.mark.parametrize("rebind", [False, True])
async def test_app_batch_read_keeps_binding_across_body_wait(bound, rebind):
    client, jobs, headers = bound
    entered, release = asyncio.Event(), asyncio.Event()
    body = {"items": [{"doc": "Library/note.md"}]}
    url = "/apps/parameters/wiki/read-many"

    async def delayed_body():
        entered.set()
        await release.wait()
        yield json.dumps(body).encode()

    async with api.entry(client) as (mcp, task):
        mixed = {**mcp, "X-Octopus-App-Token": app_scope_token("parameters")}
        pending = asyncio.create_task(client.post(url, headers=mixed, content=delayed_body()))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            args = jobs.user_id, jobs.store.root, jobs.registration["curator_agent_id"]
            await asyncio.wait_for(asyncio.to_thread(registry.configure, *args, None), 3)
            if rebind:
                await asyncio.wait_for(asyncio.to_thread(registry.configure, *args, "parameters"), 3)
        finally:
            release.set()
            response = await asyncio.wait_for(pending, 3)
        assert response.status_code in {403, 409}, response.text
        assert "Current words." not in response.text
        assert not task.reads
    if not rebind:
        registry.configure(*args, "parameters")
    fresh = await client.post(url, headers=headers, json=body)
    assert fresh.status_code == 200 and "Current words." in fresh.text, fresh.text


@pytest.mark.parametrize("operation", ["read", "maintenance-status", "config", "maintenance-selections"])
@pytest.mark.parametrize("rebind", [False, True])
async def test_app_get_keeps_original_binding(bound, monkeypatch, operation, rebind):
    client, jobs, headers = bound
    url = "/apps/parameters/wiki/" + operation
    if operation == "maintenance-selections":
        selection = await admission_body(client, headers, "maintain-batch")
        url += "/" + selection["selection_id"]
    params = {"doc": "Library/note.md"} if operation in ("read", "maintenance-status") else {}
    entered, release = asyncio.Event(), asyncio.Event()
    run = registry.run_sync

    async def pause_dispatch(function, *args, **kwargs):
        if function != registry.config and not entered.is_set():
            entered.set()
            await release.wait()
        return await run(function, *args, **kwargs)

    stable = await client.get(url, params=params, headers=headers)
    assert stable.status_code == 200, stable.text
    if operation == "maintenance-status":
        assert stable.json()["items"][0]["current"]["path"] == "Library/note.md"
    if operation == "maintenance-selections":
        assert stable.json()["items"][0]["path"] == "Library/note.md"
    async with api.entry(client) as (mcp, task):
        mixed = {**mcp, "X-Octopus-App-Token": app_scope_token("parameters")}
        monkeypatch.setattr(registry, "run_sync", pause_dispatch)
        pending = asyncio.create_task(client.get(url, params=params, headers=mixed))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            args = jobs.user_id, jobs.store.root, jobs.registration["curator_agent_id"]
            await asyncio.wait_for(asyncio.to_thread(registry.configure, *args, "other" if rebind else None), 3)
            if rebind:
                await asyncio.wait_for(asyncio.to_thread(registry.configure, *args, "parameters"), 3)
        finally:
            release.set()
            response = await asyncio.wait_for(pending, 3)
        assert response.status_code == (409 if rebind else 403), response.text
        if rebind:
            # The original caller rejects before a selection can check its own generation.
            assert "retry with the current binding" in response.text
        assert "Current words." not in response.text
        assert not task.reads


async def test_bound_app_ignores_unrelated_task(bound):
    client, jobs, headers = bound
    base = "/apps/parameters/wiki/"
    doc = {"doc": "Library/note.md"}
    async with api.entry(client) as (mcp, task):
        mixed = {**mcp, "X-Octopus-App-Token": app_scope_token("parameters")}
        for auth in (headers, client.headers, mixed):
            read = await client.get(base + "read", params=doc, headers=auth)
            assert read.status_code == 200 and "Current words." in read.text
            batch = await client.post(base + "read-many", json={"items": [doc]}, headers=auth)
            assert batch.status_code == 200 and "Current words." in batch.text
            assert not task.reads
        info = await client.get(base + "info", headers=mixed)
        assert info.json()["mode"] == "human"
        selection = await admission_body(client, mixed, "maintain-batch")
        frozen = await client.get(base + "maintenance-selections/" + selection["selection_id"], headers=headers)
        assert frozen.status_code == 200, frozen.text
        status = await client.get(base + "maintenance-status", params=doc, headers=mixed)
        assert status.status_code == 200, status.text
        method, body = human_mutation(jobs, "document")
        write = await client.request(method, base + "document", headers=mixed, json=body)
        assert write.status_code == 200, write.text
        history = await client.get(base + "history", params={"path": doc["doc"]}, headers=mixed)
        latest = history.json()["items"][0]
        assert latest["actor"] == "human" and latest["reason"] == body["reason"]
        assert not task.reads
        direct = await client.get("/api/wiki/read", params=doc, headers=mcp)
        assert direct.status_code == 200 and task.reads
        denied = await client.get("/api/wiki/config", headers=mcp)
        assert denied.status_code == 403


@pytest.mark.parametrize("kind", ["human", "app"])
async def test_app_maintenance_uses_authenticated_actor(bound, monkeypatch, kind):
    from server.wiki.jobs import worker

    client, jobs, headers = bound
    monkeypatch.setattr(worker, "wake", lambda *_: None)
    auth = client.headers if kind == "human" else headers
    selection = await admission_body(client, auth, "maintain-batch")
    path = "maintenance-selections/" + selection["selection_id"]
    human = await client.get("/api/wiki/" + path)
    app = await client.get("/apps/parameters/wiki/" + path, headers=headers)
    own, other = (human, app) if kind == "human" else (app, human)
    assert own.status_code == 200 and own.json()["items"][0]["path"] == "Library/note.md", own.text
    assert other.status_code == 403
    accepted = await client.post("/apps/parameters/wiki/maintain", headers=auth,
                                 json=await admission_body(client, auth, "maintain"))
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["payload"]["actor"] == ("human" if kind == "human" else "app:parameters")
    with jobs.store.connect() as db:
        rows = db.execute("SELECT kind, client_id FROM wiki_job_subscribers WHERE job_id=?",
                          (accepted.json()["id"],)).fetchall()
    assert list(map(tuple, rows)) == [(kind, "" if kind == "human" else "parameters")]


async def test_app_read_rechecks_bearer_before_return(bound, monkeypatch):
    from server import deps
    from server.wiki import reading

    client, _, _ = bound
    original = reading.read
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def delayed(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(reading, "read", delayed)
    pending = asyncio.create_task(client.get("/apps/parameters/wiki/read", params={"doc": "Library/note.md"}))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
    finally:
        release.set()
        response = await asyncio.wait_for(pending, 5)
    assert response.status_code == 401
    assert "Current words." not in response.text


async def test_app_image_returns_bytes_alongside_shared_reader(bound):
    client, jobs, headers = bound
    content = b"\x89PNG\r\n\x1a\noriginal"
    jobs.store.path("Library/sample.png").write_bytes(content)
    with WikiHistory(jobs.store).locked(shared=True):
        pending = asyncio.create_task(client.get("/apps/parameters/wiki/image", headers=headers,
                                                 params={"path": "Library/sample.png"}))
        done, _ = await asyncio.wait([pending], timeout=3)
    response = await asyncio.wait_for(pending, 3)
    assert done and response.status_code == 200 and response.content == content


@pytest.mark.parametrize("checked", [False, True])
async def test_account_replays_app_attributed_request_without_new_subscription(bound, monkeypatch, checked):
    from server.wiki.jobs import worker

    client, jobs, headers = bound
    wakes = []
    monkeypatch.setattr(worker, "wake", wakes.append)
    base = "/apps/parameters/wiki/"
    body = await admission_body(client, headers, "maintain")
    if checked:
        selected = await client.post(base + "maintenance-selections", json={"limit": 1}, headers=headers)
        item = selected.json()["items"][0]
        body.update(idempotency_key=item["review"]["review_key"], review=item["review"],
                    selection_id=selected.json()["id"], selection_ordinal=item["ordinal"])
    # The previous App route persisted this same actor for both credentials.
    original = await client.post(base + "maintain", headers=headers, json=body)
    assert original.status_code == 200, original.text
    assert wakes == [jobs.user_id]
    wakes.clear()
    before = admission_evidence(jobs)
    replay = await client.post(base + "maintain", json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == original.json()["id"]
    assert replay.json()["payload"]["actor"] == "app:parameters"
    if checked:
        empty = await client.post(base + "maintain", json=body | {"target": ""})
        assert empty.status_code == 200 and empty.json()["id"] == original.json()["id"], empty.text
    changed = body | ({"review": body["review"] | {"path": "Library/other.md"}, "paths": ["Library/other.md"]}
                      if checked else {"scope": "different intent"})
    # An unmatched selection still belongs to the App. Ordinary key conflicts return 409.
    assert (await client.post(base + "maintain", json=changed)).status_code == (403 if checked else 409)
    assert (await client.post("/api/wiki/maintain", json=body)).status_code in {403, 409}
    assert admission_evidence(jobs) == before
    assert not wakes


async def test_account_batch_replay_requires_every_original_selection_receipt(bound, monkeypatch):
    from server.wiki.jobs import worker

    client, jobs, headers = bound
    wakes = []
    monkeypatch.setattr(worker, "wake", wakes.append)
    for name in ("second", "third"):
        jobs.store.path(f"Library/{name}.md").write_text(f"# {name}\n")
    jobs.store.refresh()
    base = "/apps/parameters/wiki/"
    selection = await client.post(base + "maintenance-selections", json={"limit": 3}, headers=headers)
    assert selection.status_code == 200 and len(selection.json()["items"]) == 3, selection.text
    body = {"selection_id": selection.json()["id"], "ordinals": [0, 1]}
    url = base + "maintain-batch"
    original = await client.post(url, headers=headers, json=body)
    assert original.status_code == 200, original.text
    assert wakes == [jobs.user_id]
    wakes.clear()
    before = admission_evidence(jobs)
    mixed = await client.post(url, json=body | {"ordinals": [0, 2]})
    assert mixed.status_code == 403 and mixed.json()["code"] == "selection_scope_mismatch"
    assert admission_evidence(jobs) == before
    assert not wakes
    replay = await client.post(url, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["selected_items"] == [item | {"reused": True} for item in original.json()["selected_items"]]
    assert admission_evidence(jobs) == before
    assert not wakes
