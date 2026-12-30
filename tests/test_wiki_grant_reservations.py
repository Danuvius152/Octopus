"""Unused creation paths can be released without losing uncertain outputs."""

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from server.wiki.jobs import WikiJobs
from tests import wiki_api as wiki_api
from tests.accounts import create_account
from tests.test_service_runtime import installation_settings
from tests.test_wiki_grant_v2 import assigned, proposed, publish

client = wiki_api.client


def reservations(jobs, job_id):
    with jobs.store.connect() as db:
        return {row["id"]: dict(row) for row in db.execute("SELECT * FROM wiki_path_reservations WHERE job_id=?", (job_id,))}


async def test_cancel_releases_unused_path_and_retry_reacquires_the_original_reservation(client, tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    old, _ = await proposed(client, root, paths=["Library/new.md"], key="original")
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    identifier = old["items"][0]["reservation_id"]
    cancelled = await client.post(f"/api/wiki/jobs/{old['id']}/cancel", headers=client.headers)
    assert cancelled.status_code == 200, cancelled.text
    await jobs.settle_cancelled(old["id"], wiki_api.session_manager)
    assert reservations(jobs, old["id"])[identifier]["state"] == "released"
    other, _ = await proposed(client, root, paths=["Library/new.md"], key="another")
    conflict = await client.post(f"/api/wiki/jobs/{old['id']}/retry", headers=client.headers)
    assert conflict.status_code == 409
    assert jobs.get(old["id"])["status"] == "cancelled"
    assert reservations(jobs, old["id"])[identifier]["state"] == "released"
    assert (await client.post(f"/api/wiki/jobs/{other['id']}/cancel", headers=client.headers)).status_code == 200
    await jobs.settle_cancelled(other["id"], wiki_api.session_manager)
    retried = await client.post(f"/api/wiki/jobs/{old['id']}/retry", headers=client.headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["id"] == old["id"] and retried.json()["items"][0]["reservation_id"] == identifier
    assert retried.json()["grant"]["allowed_new_paths"] == ["Library/new.md"]
    assert reservations(jobs, old["id"])[identifier]["state"] == "reserved"
    assert not (root / "Library/new.md").exists()


async def test_cancel_does_not_release_a_live_assignment_or_allow_its_late_publish(client, tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    job, config = await proposed(client, root, paths=["Library/new.md"])
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    item = job["items"][0]
    async with assigned(job, config, client=client) as (headers, _):
        cancelled = await client.post(f"/api/wiki/jobs/{job['id']}/cancel", headers=client.headers)
        assert cancelled.status_code == 200
        assert reservations(jobs, job["id"])[item["reservation_id"]]["state"] == "reserved"
        late = await publish(client, headers, item["path"], item["reservation_id"])
        assert late.status_code == 403 and not (root / item["path"]).exists()
        retried = await client.post(f"/api/wiki/jobs/{job['id']}/retry", headers=client.headers)
        assert retried.status_code == 409
    assert (await client.post(f"/api/wiki/jobs/{job['id']}/cancel", headers=client.headers)).status_code == 200
    await jobs.settle_cancelled(job["id"], None)
    assert reservations(jobs, job["id"])[item["reservation_id"]]["state"] == "released"
    with jobs.store.connect() as db:
        assert db.execute("SELECT count(*) FROM operation_receipts WHERE job_id=?", (job["id"],)).fetchone()[0] == 0


async def _uncertain_reservation_process(config_file, evidence_file, phase, also_unstarted):
    """Run the real publication fault or its HTTP checks in a fresh process."""
    from httpx import ASGITransport, AsyncClient

    from server import deps
    from server.config import settings
    from server.database import Database
    from server.deps import get_session_manager
    from server.main import app
    from server.session_manager import SessionManager
    from server.users import UserManager
    from server.wiki.registry import registry

    config_file, evidence_file = Path(config_file), Path(evidence_file)
    for name, value in json.loads(config_file.read_text()).items():
        setattr(settings, name, value)
    os.environ["CODEX_HOME"] = str(config_file.parent / "default-codex")
    os.environ["CLAUDE_CONFIG_DIR"] = str(config_file.parent / "default-claude")
    root = config_file.parent / "vault"
    root.mkdir(exist_ok=True)
    database = Database(settings.db_path)
    await database.initialize()
    if phase == "publish":
        await create_account(database, extra_roots=[config_file.parent])
    else:
        deps.set_user_manager(UserManager(database))
    owner = await database.get_system_agent()
    assert owner is not None
    bearer = await deps.get_user_manager().issue_token(owner["user_id"])
    manager = SessionManager()
    await manager.initialize(database)
    wiki_api.session_manager = manager
    app.dependency_overrides[get_session_manager] = lambda: manager
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {bearer}"}) as http:
            if phase == "publish":
                await _prepare_uncertain_reservation(http, root, evidence_file, also_unstarted)
                raise AssertionError("An unconfirmed file effect returned without exit70")
            await _check_uncertain_reservation(http, root, evidence_file, also_unstarted)
    finally:
        registry.close()
        await database.close()
        app.dependency_overrides.pop(get_session_manager, None)


async def _prepare_uncertain_reservation(http, root, evidence_file, also_unstarted):
    from server.wiki import history as history_module

    paths = ["Library/uncertain.md", *(["Library/unstarted.md"] if also_unstarted else [])]
    job, config = await proposed(http, root, paths=paths)
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    item = job["items"][0]
    atomic = history_module.atomic

    def fail_before_replace(path, raw, **kwargs):
        if path == root / item["path"]:
            before = reservations(jobs, job["id"])[item["reservation_id"]]
            with jobs.store.connect() as db:
                receipts = [dict(row) for row in db.execute(
                    "SELECT * FROM operation_receipts WHERE job_id=?", (job["id"],)
                )]
            assert len(receipts) == 1 and receipts[0]["change_id"] == before["change_id"]
            proposal_digest = hashlib.sha256(raw).hexdigest()
            assert proposal_digest == before["output_revision"]
            blob = history_module.WikiHistory(jobs.store).blobs / proposal_digest
            assert hashlib.sha256(blob.read_bytes()).hexdigest() == proposal_digest
            evidence_file.write_text(json.dumps({
                "job": jobs.get(job["id"]), "before": before, "receipt": receipts[0], "proposal_digest": proposal_digest,
                "state": str(jobs.store.state),
            }))
            raise OSError("injected failure after the durable prepare")
        return atomic(path, raw, **kwargs)

    async with assigned(job, config, client=http) as (headers, _):
        history_module.atomic = fail_before_replace
        try:
            await publish(http, headers, item["path"], item["reservation_id"])
        finally:
            history_module.atomic = atomic


async def _check_uncertain_reservation(http, root, evidence_file, also_unstarted):
    evidence = json.loads(evidence_file.read_text())
    job, before = evidence["job"], evidence["before"]
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    item = job["items"][0]
    assert reservations(jobs, job["id"])[item["reservation_id"]] == before
    assert before["state"] in {"prepared", "blocked"} and before["change_id"]
    # Registry opening already completed this generation's recovery before
    # exposing jobs.store; it must never apply the retained proposal.
    with jobs.store.connect() as db:
        original_status = db.execute("SELECT status FROM changes WHERE id=?", (before["change_id"],)).fetchone()[0]
    # Reopening classifies the missing file against the retained preimage;
    # cancellation must preserve that classification and the original proposal.
    assert original_status == "interrupted"
    assert (await http.post(f"/api/wiki/jobs/{job['id']}/cancel", headers=http.headers)).status_code == 200
    await jobs.settle_cancelled(job["id"], wiki_api.session_manager)
    assert reservations(jobs, job["id"])[item["reservation_id"]] == before
    with jobs.store.connect() as db:
        assert db.execute("SELECT status FROM changes WHERE id=?", (before["change_id"],)).fetchone()[0] == original_status
    if also_unstarted:
        assert reservations(jobs, job["id"])[job["items"][1]["reservation_id"]]["state"] == "released"
    conflict = await http.post("/api/wiki/maintain", headers=http.headers, json={
        "idempotency_key": "must-not-steal", "creation": {"purpose": "requested_knowledge_page", "paths": [item["path"]]}})
    assert conflict.status_code == 409
    retried = await http.post(f"/api/wiki/jobs/{job['id']}/retry", headers=http.headers)
    assert retried.status_code == 409, retried.text
    retained = jobs.get(job["id"])
    assert retained["status"] == "cancelled" and retained["settlement_phase"] == "attention"
    assert retained["items"][0]["status"] == "unknown"
    assert retained["attempt"] == job["attempt"]
    if also_unstarted:
        assert reservations(jobs, job["id"])[job["items"][1]["reservation_id"]]["state"] == "released"
    after = reservations(jobs, job["id"])[item["reservation_id"]]
    assert (after["document_id"], after["change_id"]) == (before["document_id"], before["change_id"])
    assert not (root / item["path"]).exists()


@pytest.mark.parametrize("also_unstarted", [False, True])
def test_cancel_keeps_an_uncertain_prepared_path_and_retry_never_recreates_it(tmp_path, also_unstarted):
    config, config_file = installation_settings(tmp_path / "installation")
    evidence_file = tmp_path / "original-preparation.json"
    program = """
import asyncio,sys
from tests.test_wiki_grant_reservations import _uncertain_reservation_process
asyncio.run(_uncertain_reservation_process(sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[4]=='True'))
print('operation returned',flush=True)
"""
    original_account = None
    for phase in ("publish", "verify", "verify"):
        result = subprocess.run(
            [sys.executable, "-c", program, str(config_file), str(evidence_file), phase, str(also_unstarted)],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == (70 if phase == "publish" else 0), result.stdout + result.stderr
        assert ("operation returned" in result.stdout) == (phase != "publish")
        assert evidence_file.is_file(), result.stderr
        evidence = json.loads(evidence_file.read_text())
        before = evidence["before"]
        state = Path(evidence["state"])
        assert state.is_relative_to(Path(config.users_root))
        assert not (Path(config.wiki_dir) / "index.sqlite3").exists()
        with sqlite3.connect(f"file:{config.db_path}?mode=ro", uri=True) as account_reader:
            account = account_reader.execute("SELECT id,dek_wrapped FROM users").fetchall()
            assert len(account) == 1 and account[0][1]
            if original_account is None:
                original_account = account
            assert account == original_account
        with sqlite3.connect(f"file:{state / 'index.sqlite3'}?mode=ro", uri=True) as reader:
            reader.row_factory = sqlite3.Row
            change = reader.execute(
                "SELECT status,before_hash,after_hash FROM changes WHERE id=?", (before["change_id"],)
            ).fetchone()
            assert tuple(change) == (
                "prepared" if phase == "publish" else "interrupted", None, before["output_revision"],
            )
            assert [dict(row) for row in reader.execute(
                "SELECT * FROM operation_receipts WHERE job_id=?", (evidence["job"]["id"],)
            )] == [evidence["receipt"]]
        blob = state / "blobs" / evidence["proposal_digest"]
        assert hashlib.sha256(blob.read_bytes()).hexdigest() == evidence["proposal_digest"]


async def test_verification_rejects_unrelated_reservation_release(client, tmp_path, monkeypatch):
    from server.wiki import jobs as module
    from server.wiki.store import WikiError

    root = tmp_path / "vault"
    root.mkdir()
    job, config = await proposed(client, root, paths=["Library/done.md", "Library/later.md"])
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    first, _ = job["items"]
    async with assigned(job, config, client=client) as (headers, _):
        assert (await publish(client, headers, first["path"], first["reservation_id"])).status_code == 200
    jobs.update(job["id"], status="failed", session_id=None)
    offload = module._io

    async def release_before_commit(function, *args, **kwargs):
        if function == jobs._commit_verification:
            assert await offload(jobs.release_unused, job["id"]) == 1
        return await offload(function, *args, **kwargs)

    monkeypatch.setattr(module, "_io", release_before_commit)
    with pytest.raises(WikiError, match="authority changed"):
        await jobs.verify(job["id"], wiki_api.session_manager)
    assert jobs.get(job["id"])["items"] == job["items"]


@pytest.mark.parametrize("prepared", [False, True])
async def test_verify_unrecorded_creation_preserves_untouched_reservation(client, tmp_path, monkeypatch, prepared):
    from server.wiki import grants

    root = tmp_path / "vault"
    root.mkdir()
    job, config = await proposed(client, root, paths=["Library/created.md", "Library/unstarted.md"])
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    first, second = job["items"]
    async with assigned(job, config, client=client) as (headers, _):
        with monkeypatch.context() as patch:
            if prepared:
                patch.setattr(grants, "settle_creation", lambda *args: None)
            created = await publish(client, headers, first["path"], first["reservation_id"])
            assert created.status_code == 200, created.text
    failed = jobs.update(job["id"], status="failed", session_id=None)
    assert reservations(jobs, job["id"])[first["reservation_id"]]["state"] == ("prepared" if prepared else "bound")
    for _ in range(2):
        checked = await jobs.verify(job["id"], wiki_api.session_manager)
        done, pending = checked["items"]
        assert done["status"] == "done" and done["index_complete"]
        assert done["receipt_id"] == failed["receipts"][0]["id"]
        assert pending == second and pending["status"] == "pending"
        assert reservations(jobs, job["id"])[second["reservation_id"]]["state"] == "reserved"
        assert checked["receipts"] == failed["receipts"]


@pytest.mark.parametrize("changed", [False, "edited", "deleted-after-refresh", "edited-after-refresh",
                                     "replaced-after-refresh", "deleted-before-stat", "deleted-before-open"])
async def test_cold_creation_verifies_each_output_before_releasing_unused(client, tmp_path, monkeypatch, changed):
    from server.wiki import grants
    from server.wiki.registry import registry

    root = tmp_path / "vault"
    root.mkdir()
    paths = ["Library/first.md", "Library/second.md", "Library/unstarted.md"]
    job, config = await proposed(client, root, paths=paths)
    owner = (await wiki_api.session_manager.db.get_system_agent())["user_id"]
    async with assigned(job, config, client=client) as (headers, _):
        with monkeypatch.context() as patch:
            if changed:
                patch.setattr(grants, "settle_creation", lambda *args: None)
            for item in job["items"][:2]:
                created = await publish(client, headers, item["path"], item["reservation_id"])
                assert created.status_code == 200, created.text
    receipts = WikiJobs(owner).get(job["id"])["receipts"]
    if changed == "edited":
        (root / paths[0]).write_text("# Later edit\nKeep my revision.\n")
    for attempt in range(2):
        registry.close()
        registry._recovery_results.clear()
        registry.resume_access()
        jobs = WikiJobs(owner)
        assert jobs.next_queued() is None
        if changed and changed != "edited" and not attempt:
            refresh = jobs.store.refresh
            first = root / paths[0]

            def refresh_then_change(refresh=refresh, first=first):
                refresh()
                if changed == "deleted-after-refresh":
                    first.unlink()
                elif changed == "replaced-after-refresh":
                    with first.open("rb") as old:
                        first.unlink()
                        first.write_bytes(old.read())
                        assert first.stat().st_ino != os.fstat(old.fileno()).st_ino
                elif changed in {"deleted-before-stat", "deleted-before-open"}:
                    is_file = Path.is_file
                    open_file = os.open

                    def remove_after_check(path):
                        found = is_file(path)
                        if found and path == first:
                            first.unlink()
                        return found

                    def remove_before_open(path, *args, **kwargs):
                        if path == first and first.exists():
                            first.unlink()
                        return open_file(path, *args, **kwargs)

                    if changed == "deleted-before-stat":
                        monkeypatch.setattr(Path, "is_file", remove_after_check)
                    else:
                        monkeypatch.setattr(os, "open", remove_before_open)
                else:
                    first.write_text("# Later edit\nKeep my revision.\n")

            monkeypatch.setattr(jobs.store, "refresh", refresh_then_change)
        checked = await jobs.verify(job["id"], wiki_api.session_manager)
        assert checked["receipts"] == receipts
        assert [i["status"] for i in checked["items"]] == ["unknown" if changed else "done", "done", "pending"]
        assert checked["items"][2] == job["items"][2]
        states = reservations(jobs, job["id"])
        assert [states[i["reservation_id"]]["state"] for i in job["items"]] == [
            "prepared" if changed else "bound", "bound", "reserved"]
        if changed:
            assert [d["doc_id"] for d in checked["grant"]["selected_documents"]] == [
                states[job["items"][1]["reservation_id"]]["document_id"]]
        if changed == "replaced-after-refresh":
            assert jobs.store.read(paths[0])["id"] != states[job["items"][0]["reservation_id"]]["document_id"]
    cancelled = await client.post(f"/api/wiki/jobs/{job['id']}/cancel", headers=client.headers)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    await jobs.settle_cancelled(job["id"], wiki_api.session_manager)
    stopped = jobs.get(job["id"])
    assert stopped["receipts"] == receipts
    if changed:
        assert stopped["items"][0]["status"] == "unknown"
    states = reservations(jobs, job["id"])
    assert [states[i["reservation_id"]]["state"] for i in job["items"]] == [
        "prepared" if changed else "bound", "bound", "released"]
    next_job = jobs.maintain("reuse-unstarted", "", "Another page", [], None, [], "human",
                             creation={"purpose": "requested_knowledge_page", "paths": paths[2:]})
    assert next_job["items"][0]["reservation_id"] != job["items"][2]["reservation_id"]


async def test_partial_completion_releases_only_unused_targets_and_keeps_bound_identity(client, tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    job, config = await proposed(client, root, paths=["Library/created.md", "Library/unstarted.md"])
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    first, second = job["items"]
    async with assigned(job, config, client=client) as (headers, _):
        created = await publish(client, headers, first["path"], first["reservation_id"])
        assert created.status_code == 200, created.text
    assert jobs.recover_creation(job["id"], first) and first["status"] == "done"
    second.update(status="attention", error="The requested second output was not started")
    jobs.update(job["id"], status="completed_with_attention", items=[first, second], session_id=None)
    assert jobs.release_unused(job["id"]) == 1
    state = reservations(jobs, job["id"])
    assert state[first["reservation_id"]]["state"] == "bound"
    assert state[second["reservation_id"]]["state"] == "released"
    retried = await client.post(f"/api/wiki/jobs/{job['id']}/retry", headers=client.headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["items"][0] == first
    assert retried.json()["grant"]["allowed_new_paths"] == [second["path"]]
    assert jobs.store.read(first["path"])["id"] == first["doc"]


async def test_cancel_before_assignment_keeps_the_reservation_until_worker_retirement(client, tmp_path):
    import asyncio
    from types import SimpleNamespace

    from server.wiki.jobs import WikiWorker

    root = tmp_path / "vault"
    root.mkdir()
    job, _ = await proposed(client, root, paths=["Library/new.md"])
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    assert jobs.next_queued() == job["id"]
    ready, finish = asyncio.Event(), asyncio.Event()
    archived = []

    async def create_session(*args, **kwargs):
        ready.set()
        await finish.wait()
        return SimpleNamespace(id="not-yet-assigned", user_id=(await wiki_api.session_manager.db.get_system_agent())["user_id"])

    async def archive(session_id, **kwargs):
        archived.append(session_id)

    worker = WikiWorker()
    worker.manager = SimpleNamespace(db=wiki_api.session_manager.db, create_session=create_session, archive_session=archive)
    execution = asyncio.create_task(worker.process(jobs, job["id"]))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        cancelled = await client.post(f"/api/wiki/jobs/{job['id']}/cancel", headers=client.headers)
        assert cancelled.status_code == 200
        assert reservations(jobs, job["id"])[job["items"][0]["reservation_id"]]["state"] == "reserved"
        denied = await client.post(f"/api/wiki/jobs/{job['id']}/retry", headers=client.headers)
        assert denied.status_code == 409
    finally:
        finish.set()
        await asyncio.wait_for(execution, 3)
    assert archived == ["not-yet-assigned"]
    assert reservations(jobs, job["id"])[job["items"][0]["reservation_id"]]["state"] == "released"


async def test_revocation_after_preparation_blocks_the_original_creation(client, tmp_path, monkeypatch):
    from server.mcp_identity import verify
    from server.wiki.registry import registry
    from server.wiki.tasks import tasks

    root = tmp_path / "vault"
    root.mkdir()
    job, config = await proposed(client, root, paths=["Library/new.md"])
    item = job["items"][0]
    async with assigned(job, config, client=client) as (headers, task):
        jobs = WikiJobs(task.user_id)
        entered, release = wiki_api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO changes"),
                                                  committed=True)
        pending = asyncio.create_task(publish(client, headers, item["path"], item["reservation_id"]))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            scope = verify(headers["Authorization"].removeprefix("Bearer "))
            assert scope is not None
            tasks.close(scope.wiki_task_id)
        finally:
            release.set()
            result = await asyncio.wait_for(pending, 5)
        assert result.status_code == 403, result.text
        assert not (root / item["path"]).exists()
        reserved = reservations(jobs, job["id"])[item["reservation_id"]]
        assert reserved["state"] == "blocked"
        receipt, = jobs.get(job["id"])["receipts"]
        assert receipt["change_id"] == reserved["change_id"] and receipt["status"] == "rejected"
    registry.close()
    cold = WikiJobs(jobs.user_id)
    assert reservations(cold, job["id"])[item["reservation_id"]] == reserved
    assert cold.get(job["id"])["receipts"] == [receipt]
    assert not (root / item["path"]).exists()


@pytest.mark.parametrize("revoke", [False, True])
async def test_new_registration_readmission_reacquires_the_same_released_path(client, tmp_path, monkeypatch, revoke):
    from server.wiki.registry import registry

    root = tmp_path / "vault"
    root.mkdir()
    job, _ = await proposed(client, root, paths=["Library/new.md"])
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    assert (await client.post(f"/api/wiki/jobs/{job['id']}/cancel", headers=client.headers)).status_code == 200
    await jobs.settle_cancelled(job["id"], wiki_api.session_manager)
    old = reservations(jobs, job["id"])
    assert next(iter(old.values()))["state"] == "released"
    registry.configure((await wiki_api.session_manager.db.get_system_agent())["user_id"], root, "new-curator")
    if revoke:
        from server import deps

        entered, release = wiki_api.hold_wiki_sql(monkeypatch, lambda sql: sql.startswith("INSERT INTO wiki_grant_readmissions"))
    pending = asyncio.create_task(client.post(f"/api/wiki/jobs/{job['id']}/readmit", headers=client.headers, json={
        "creation": {"purpose": "requested_knowledge_page", "paths": ["Library/new.md"]}}))
    if revoke:
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await deps.get_user_manager().revoke_token(client.headers["Authorization"].removeprefix("Bearer "))
        finally:
            release.set()
            denied = await asyncio.wait_for(pending, 5)
        assert denied.status_code == 403, denied.text
        current = WikiJobs(jobs.user_id)
        assert reservations(current, job["id"]) == old
        assert current.get(job["id"])["status"] == "cancelled"
        return
    accepted = await pending
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["grant"]["allowed_new_paths"] == ["Library/new.md"]
    assert accepted.json()["items"][0]["reservation_id"] == next(iter(old))
    assert accepted.json()["items"][0]["status"] == "pending"


async def test_block_ungranted_preserves_cancelled_and_completed_jobs(client, tmp_path):
    from server.wiki import grants

    root = tmp_path / "vault"
    root.mkdir()
    cancelled_job, _ = await proposed(client, root, paths=["Library/cancelled.md"], key="cancelled-key")
    completed_job, _ = await proposed(client, root, paths=["Library/completed.md"], key="completed-key")
    queued_job, _ = await proposed(client, root, paths=["Library/queued.md"], key="queued-key")
    jobs = WikiJobs((await wiki_api.session_manager.db.get_system_agent())["user_id"])
    assert (await client.post(f"/api/wiki/jobs/{cancelled_job['id']}/cancel", headers=client.headers)).status_code == 200
    jobs.update(completed_job["id"], status="completed")

    # Simulate a stale registration so all three jobs are ungranted.
    stale_reg = dict(jobs.registration, registration_generation="other-generation")
    with jobs.store.connect() as db:
        grants.block_ungranted(db, stale_reg)
        assert db.in_transaction

    assert jobs.get(cancelled_job["id"])["status"] == "cancelled"
    assert jobs.get(completed_job["id"])["status"] == "completed"
    assert jobs.get(queued_job["id"])["status"] == "failed"

    # Also verify SQL guard rejects overwriting a job cancelled concurrently
    # between SELECT and UPDATE inside block_ungranted.
    race_job, _ = await proposed(client, root, paths=["Library/race.md"], key="race-key")
    original_review_required = grants.review_required

    class RaceConnection:
        def __init__(self, inner):
            self._inner = inner

        @property
        def in_transaction(self):
            return self._inner.in_transaction

        def execute(self, sql, params=()):
            if sql.startswith("UPDATE jobs SET status='failed'"):
                self._inner.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (race_job["id"],))
            return self._inner.execute(sql, params)

    with jobs.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        grants.block_ungranted(RaceConnection(db), stale_reg)
    assert grants.review_required is original_review_required
    assert jobs.get(race_job["id"])["status"] == "cancelled"
    assert jobs.get(race_job["id"])["settlement_phase"] == "pending"
