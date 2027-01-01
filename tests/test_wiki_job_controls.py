"""Control the displayed attempt without turning a subscription into authority."""

import asyncio
import threading
from contextlib import contextmanager
from uuid import uuid4

import pytest

from server.db.tool_grants import ToolGrant
from server.mcp_identity import (
    mint,
    register_run,
    reset_current_scope,
    revoke_run,
    set_current_scope,
    verify,
    work_is_open,
)
from server.mcp_servers.wiki import mcp
from server.wiki import job_execution
from server.wiki.jobs import WikiJobs
from server.wiki.store import WikiError
from server.wiki.tasks import tasks
from tests import wiki_api as wiki_api
from tests.test_wiki_job_events import enqueue
from tests.wiki_job_runtime import client as client
from tests.wiki_job_runtime import jobs as jobs


async def test_stale_attempt_or_vault_does_not_cancel_current_work(jobs, client):
    job = enqueue(jobs)
    running = jobs.update(job["id"], status="running")
    for control in ({"expected_attempt": job["attempt"]}, {"expected_vault_id": "different-vault"}):
        response = await client.post(f"/api/wiki/jobs/{job['id']}/cancel", json=control, headers=client.headers)
        assert response.status_code == 409, response.text
        current = jobs.get(job["id"])
        assert current["status"] == "running" and current["state_version"] == running["state_version"]


async def test_completed_retry_is_idempotent_and_checks_displayed_vault(jobs, client):
    job = enqueue(jobs)
    done = jobs.update(job["id"], status="completed")
    body = {"expected_attempt": done["attempt"], "expected_vault_id": jobs.registration["vault_id"]}
    response = await client.post(f"/api/wiki/jobs/{job['id']}/retry", json=body, headers=client.headers)
    assert response.status_code == 200, response.text
    assert response.json()["state_version"] == done["state_version"]


async def test_read_only_turn_cannot_control_or_discover_control_tools(jobs, client, tmp_path):
    job = enqueue(jobs)
    session = await wiki_api.session_manager.create_session(jobs.registration["curator_agent_id"], "Read only", str(tmp_path))
    token = tasks.open(session, "read")
    bearer = mint(session.id, user_id=session.user_id, wiki_task_id=token)
    scope_token = set_current_scope(verify(bearer))
    try:
        names = {tool.name for tool in await mcp.list_tools()}
        assert not names & {"cancel_job", "retry_job"}
        for action in ("cancel", "retry"):
            response = await client.post(f"/api/wiki/jobs/{job['id']}/{action}", json={}, headers={"Authorization": "Bearer " + bearer})
            assert response.status_code == 403, response.text
        assert jobs.get(job["id"])["status"] == "queued"
    finally:
        reset_current_scope(scope_token)
        tasks.close(token)


async def test_worker_controls_only_own_job_and_gets_bounded_result(jobs, client, tmp_path):
    job = enqueue(jobs)
    other = jobs.maintain("another", "", "Other review", ["Library/note.md"], None, [], "human")
    session = await wiki_api.session_manager.create_session(jobs.registration["curator_agent_id"], "Worker", str(tmp_path))
    jobs.update(job["id"], status="running", session_id=session.id)
    tasks.assign(session.id, job["id"], job["items"], registration=jobs.registration)
    token = tasks.open(session, "maintain")
    bearer = mint(session.id, user_id=session.user_id, wiki_task_id=token)
    try:
        denied = await client.post(f"/api/wiki/jobs/{other['id']}/cancel", json={}, headers={"Authorization": "Bearer " + bearer})
        assert denied.status_code == 403, denied.text
        assert jobs.get(other["id"])["status"] == "queued"
        own = await client.post(f"/api/wiki/jobs/{job['id']}/cancel", json={}, headers={"Authorization": "Bearer " + bearer})
        assert own.status_code == 200, own.text
        assert set(own.json()) == {"id", "status", "state_version", "attempt", "settlement_phase", "progress"}
        assert own.json()["settlement_phase"] == "pending"
    finally:
        tasks.close(token)
        tasks.unassign(session.id)
    await jobs.settle_cancelled(job["id"], wiki_api.session_manager)


@pytest.mark.parametrize("failure", ["tool_withdrawn", "rollback"])
async def test_self_cancel_checks_tool_and_commits_before_closing_worker(jobs, client, tmp_path, monkeypatch, failure):
    db = wiki_api.session_manager.db
    agent_id = jobs.registration["curator_agent_id"]
    session = await wiki_api.session_manager.create_session(agent_id, "Worker", str(tmp_path))
    job = jobs.update(enqueue(jobs)["id"], status="running")
    ref = job_execution.prepare(jobs, job, job["items"], session.id, uuid4().hex)
    work_id = ref["work_id"]
    before = jobs.get(job["id"])
    tasks.assign(session.id, job["id"], job["items"], registration=jobs.registration)
    token = tasks.open(session, "maintain")
    grant = ToolGrant(db, agent_id, session.user_id, frozenset({"wiki"}), lambda: None, lambda: True)
    await db.capture_run_agent(grant)
    lease = uuid4().hex
    register_run(lease, session.id, session.user_id, work_id, tools=grant,
                 input_routes=frozenset({("/mcp/wiki/mcp", None)}))
    bearer = mint(session.id, user_id=session.user_id, wiki_task_id=token, run_lease_id=lease, work_id=work_id)
    url = f"/api/wiki/jobs/{job['id']}/cancel"
    body = {"operation_id": "self-cancel", "expected_attempt": before["attempt"]}
    headers = {"Authorization": f"Bearer {bearer}"}
    entered, release = threading.Event(), threading.Event()
    try:
        with monkeypatch.context() as patch:
            if failure == "tool_withdrawn":
                mark = WikiJobs._commit_cancel

                def pause(*args, **kwargs):
                    entered.set()
                    assert release.wait(5)
                    return mark(*args, **kwargs)

                patch.setattr(WikiJobs, "_commit_cancel", pause)
                pending = asyncio.create_task(client.post(url, headers=headers, json=body))
                try:
                    assert await asyncio.to_thread(entered.wait, 3)
                    await db.update_agent(agent_id, tool_deny="mcp__wiki__cancel_job")
                finally:
                    release.set()
                denied = await pending
                status = 403
            else:
                connect = jobs.store.connect

                @contextmanager
                def refuse_commit():
                    with connect() as conn:
                        yield conn
                        if conn.in_transaction and conn.execute("SELECT 1 FROM jobs WHERE id=? AND status='cancelled'",
                                                                (job["id"],)).fetchone():
                            raise WikiError("Cancelled admission rolled back", 503)

                patch.setattr(jobs.store, "connect", refuse_commit)
                denied = await client.post(url, headers=headers, json=body)
                status = 503
        assert denied.status_code == status, denied.text
        assert work_is_open(work_id) and jobs.get(job["id"]) == before
        with jobs.store.connect() as conn:
            assert conn.execute("SELECT 1 FROM wiki_job_controls WHERE job_id=?", (job["id"],)).fetchone() is None
        if failure == "tool_withdrawn":
            await db.update_agent(agent_id, tool_deny="")
        accepted = await client.post(url, headers=headers, json=body)
        assert accepted.status_code == 200 and accepted.json()["status"] == "cancelled"
        assert not work_is_open(work_id)
    finally:
        revoke_run(lease)
        tasks.close(token)
        tasks.unassign(session.id)
    job_execution.transition(jobs, job["id"], ref, "unknown", retired=True)
    await jobs.settle_cancelled(job["id"], wiki_api.session_manager)


async def test_each_queued_cancellation_finishes_without_a_settlement_poller(jobs):
    first = enqueue(jobs)
    identifiers = [first["id"]]
    # Several independent jobs exercise concurrent settlement; volume is not
    # part of the cancellation contract.
    for index in range(2):
        identifiers.append(jobs.maintain(f"pending-{index}", "", "Review", ["Library/note.md"], None, [], "human")["id"])
    await asyncio.gather(*(jobs.cancel(job_id, None) for job_id in identifiers))
    await asyncio.gather(*(jobs.settle_cancelled(job_id, None) for job_id in identifiers))
    assert all(jobs.get(job_id)["settlement_phase"] == "confirmed" for job_id in identifiers)
