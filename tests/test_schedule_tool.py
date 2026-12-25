"""Session-scoped schedule routes — the surface an agent's schedule tool
drives (schedule-tool.md §4).

`/api/sessions/{sid}/schedules` differs from `/api/schedules` in two ways
that matter and are tested here: the agent is *derived* from the session
(never passed, so an agent can't act for another one), and the recurrence is
stated outright and validated rather than parsed out of English.
"""

from datetime import UTC

import httpx
import pytest

from server.routers import schedules as schedules_mod
from server.session_manager import session_manager
from tests.fake_run import capture_model_runs
from tests.schedule_support import call_tool, schedule_job
from tests.schedule_support import client as client
from tests.schedule_support import create_session as _session


async def test_tools_describe_the_saved_destination_relative_to_each_caller(client, monkeypatch):
    first, second = await _session(client), await _session(client)
    monkeypatch.setenv("OCTOPUS_API_BASE", "http://test")
    monkeypatch.setenv("OCTOPUS_AUTH_TOKEN", "t")
    monkeypatch.setenv("OCTOPUS_SESSION_ID", first)
    body = {"prompt": "check", "run_at": "2030-01-01T18:00Z", "timezone": "Asia/Taipei"}
    created = await client.post(f"/api/sessions/{first}/schedules", json=body)
    assert created.status_code == 201
    identifier = created.json()["id"]
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: created)
    confirmation = call_tool("create_schedule", **body)
    assert "fires into this conversation" in confirmation
    assert "2030-01-02 at 02:00:00+08:00" in confirmation and "Asia/Taipei" in confirmation

    monkeypatch.setenv("OCTOPUS_SESSION_ID", second)
    url = f"/api/sessions/{second}/schedules"
    separate = await client.post(url, json={"prompt": "poll", "interval_seconds": 600, "in_session": False})
    assert separate.status_code == 201
    listed = await client.get(url)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: listed)
    summary = call_tool("list_schedules")
    assert f"another conversation ({first})" in summary and "fires in its own session" in summary
    assert "this conversation" not in summary
    changed = await client.patch(f"{url}/{identifier}", json={"enabled": False})
    assert changed.json()["origin_session_id"] == first
    monkeypatch.setattr(httpx, "patch", lambda *a, **kw: changed)
    update = call_tool("update_schedule", schedule_id=identifier, enabled=False)
    assert f"another conversation ({first})" in update and "this conversation" not in update
    assert "2030-01-02 at 02:00:00+08:00" in update


async def _other_agents_schedule(client) -> str:
    """A schedule owned by a different agent — the thing this session must
    not be able to see or touch."""
    agent = await client.post(
        "/api/agents", json={"name": "Someone Else"}, headers=client.headers
    )
    assert agent.status_code == 201
    resp = await client.post(
        f"/api/agents/{agent.json()['id']}/schedules",
        json={"name": "theirs", "prompt": "not yours", "interval_seconds": 600},
        headers=client.headers,
    )
    assert resp.status_code == 201
    return resp.json()["id"]


# --- create ---------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_create_cron_schedule_for_this_session(client):
    sid = await _session(client)
    resp = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={
            "prompt": "check the build and report failures",
            "name": "Morning build check",
            "cron": "0 9 * * 1-5",
            "timezone": "America/Los_Angeles",
        },
        headers=client.headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["cron"] == "0 9 * * 1-5"
    assert data["timezone"] == "America/Los_Angeles"
    assert data["recurrence_label"] == "Weekdays at 09:00"
    assert data["interval_seconds"] is None
    assert data["enabled"] is True
    # Derived, not passed: the schedule belongs to this session's agent...
    sess = (await client.get(f"/api/sessions/{sid}", headers=client.headers)).json()
    assert data["agent_id"] == sess["agent_id"]
    # ...and by default its fires land back in this conversation.
    assert data["origin_session_id"] == sid
    # Registered with the runner, so it has a next fire time.
    assert data["next_run_at"]


@pytest.mark.asyncio
async def test_create_interval_schedule_outside_this_session(client):
    sid = await _session(client)
    resp = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "poll the queue", "interval_seconds": 900, "in_session": False},
        headers=client.headers,
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["interval_seconds"] == 900
    assert data["recurrence_label"] == "Every 15m"
    # in_session=False → each fire gets a throwaway session instead.
    assert data["origin_session_id"] is None
    # The name falls back to the first line of the prompt.
    assert data["name"] == "poll the queue"


@pytest.mark.asyncio
async def test_create_one_time_schedule(client):
    from datetime import datetime, timedelta

    sid = await _session(client)
    when = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    resp = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "remind me about the release", "run_at": when},
        headers=client.headers,
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["run_at"] and data["cron"] is None and data["interval_seconds"] is None
    assert data["recurrence_label"].startswith("Once on ")


@pytest.mark.asyncio
async def test_create_rejects_two_recurrences(client):
    sid = await _session(client)
    resp = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "cron": "0 9 * * *", "interval_seconds": 600},
        headers=client.headers,
    )
    assert resp.status_code == 422
    assert "exactly one" in resp.json()["detail"]


async def test_agent_schedule_surface_rejects_unrepresentable_intervals(client):
    sid = await _session(client)
    path = f"/api/sessions/{sid}/schedules"
    rejected = await client.post(path, json={"prompt": "Check status", "interval_seconds": 2**63})
    assert rejected.status_code == 422 and (await client.get(path)).json() == []
    created = await client.post(path, json={"prompt": "Check status", "interval_seconds": 3600})
    assert created.status_code == 201
    before = (await client.get(path)).json()
    rejected = await client.patch(f"{path}/{created.json()['id']}", json={"interval_seconds": 2**40})
    assert rejected.status_code == 422
    assert (await client.get(path)).json() == before


@pytest.mark.asyncio
async def test_create_rejects_no_recurrence(client):
    sid = await _session(client)
    resp = await client.post(
        f"/api/sessions/{sid}/schedules", json={"prompt": "x"}, headers=client.headers
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_rejects_a_too_short_interval(client):
    """The floor is our message, not a pydantic constraint dump — the caller
    is a model that has to know what to pass instead."""
    sid = await _session(client)
    resp = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "interval_seconds": 5},
        headers=client.headers,
    )
    assert resp.status_code == 422
    assert "60" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_rejects_an_unknown_timezone(client):
    sid = await _session(client)
    resp = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "cron": "0 9 * * *", "timezone": "PST"},
        headers=client.headers,
    )
    assert resp.status_code == 422
    assert "IANA" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_on_an_unknown_session_is_404(client):
    resp = await client.post(
        "/api/sessions/nope/schedules",
        json={"prompt": "x", "interval_seconds": 600},
        headers=client.headers,
    )
    assert resp.status_code == 404


# --- list ------------------------------------------------------------------ #


@pytest.mark.asyncio
async def test_list_is_scoped_to_this_agent(client):
    sid = await _session(client)
    await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "mine", "interval_seconds": 600},
        headers=client.headers,
    )
    theirs = await _other_agents_schedule(client)

    resp = await client.get(f"/api/sessions/{sid}/schedules", headers=client.headers)
    assert resp.status_code == 200
    ids = [r["id"] for r in resp.json()]
    assert theirs not in ids
    assert len(ids) == 1
    # The unscoped admin route still sees both.
    everything = (await client.get("/api/schedules", headers=client.headers)).json()
    assert len(everything) == 2


# --- update ---------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_pause_and_resume(client):
    sid = await _session(client)
    created = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "interval_seconds": 600},
        headers=client.headers,
    )
    sched_id = created.json()["id"]

    paused = await client.patch(
        f"/api/sessions/{sid}/schedules/{sched_id}",
        json={"enabled": False},
        headers=client.headers,
    )
    assert paused.status_code == 200
    assert paused.json()["enabled"] is False
    # A paused schedule has no job, so no next fire.
    assert paused.json()["next_run_at"] is None

    resumed = await client.patch(
        f"/api/sessions/{sid}/schedules/{sched_id}",
        json={"enabled": True},
        headers=client.headers,
    )
    assert resumed.json()["enabled"] is True
    assert resumed.json()["next_run_at"]


@pytest.mark.asyncio
async def test_switching_recurrence_clears_the_old_one(client):
    """The bug this guards: an interval schedule given a cron would keep its
    interval column and fire on whichever the runner read first."""
    sid = await _session(client)
    created = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "interval_seconds": 600},
        headers=client.headers,
    )
    sched_id = created.json()["id"]

    resp = await client.patch(
        f"/api/sessions/{sid}/schedules/{sched_id}",
        json={"cron": "0 7 * * *", "timezone": "Asia/Shanghai"},
        headers=client.headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["cron"] == "0 7 * * *"
    assert data["interval_seconds"] is None
    assert data["timezone"] == "Asia/Shanghai"
    assert data["recurrence_label"] == "Every day at 07:00"

    # And it survives a reload — the columns really were rewritten.
    rows = (await client.get(f"/api/sessions/{sid}/schedules", headers=client.headers)).json()
    assert rows[0]["interval_seconds"] is None and rows[0]["cron"] == "0 7 * * *"


@pytest.mark.asyncio
async def test_timezone_alone_moves_an_existing_cron(client):
    sid = await _session(client)
    created = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "cron": "0 9 * * *", "timezone": "America/Los_Angeles"},
        headers=client.headers,
    )
    sched_id = created.json()["id"]
    resp = await client.patch(
        f"/api/sessions/{sid}/schedules/{sched_id}",
        json={"timezone": "Asia/Shanghai"},
        headers=client.headers,
    )
    assert resp.status_code == 200
    assert resp.json()["cron"] == "0 9 * * *"
    assert resp.json()["timezone"] == "Asia/Shanghai"


@pytest.mark.asyncio
async def test_update_rejects_two_recurrences(client):
    sid = await _session(client)
    created = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "interval_seconds": 600},
        headers=client.headers,
    )
    resp = await client.patch(
        f"/api/sessions/{sid}/schedules/{created.json()['id']}",
        json={"cron": "0 9 * * *", "interval_seconds": 900},
        headers=client.headers,
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_cannot_touch_another_agents_schedule(client):
    sid = await _session(client)
    theirs = await _other_agents_schedule(client)

    patched = await client.patch(
        f"/api/sessions/{sid}/schedules/{theirs}",
        json={"enabled": False},
        headers=client.headers,
    )
    assert patched.status_code == 404
    deleted = await client.delete(
        f"/api/sessions/{sid}/schedules/{theirs}", headers=client.headers
    )
    assert deleted.status_code == 404
    # Still there, still running.
    everything = (await client.get("/api/schedules", headers=client.headers)).json()
    assert [r["id"] for r in everything] == [theirs]
    assert everything[0]["enabled"] is True


# --- delete ---------------------------------------------------------------- #


async def test_deleting_an_auto_archived_run_removes_history_and_preserves_the_schedule(client, monkeypatch):
    origin = await _session(client)
    runs = capture_model_runs(session_manager, monkeypatch)
    created = await client.post(f"/api/sessions/{origin}/schedules", json={
        "prompt": "Check the queue", "interval_seconds": 3600, "in_session": False,
    })
    assert created.status_code == 201, created.text
    schedule_id = created.json()["id"]
    runner = schedules_mod._runner
    job = schedule_job(runner, schedule_id)
    assert job is not None
    await job.func(*job.args)

    before, = (await client.get("/api/schedules")).json()
    run_id = before["last_run_session_id"]
    path = f"/api/sessions/{run_id}"
    listed = (await client.get("/api/sessions", params={"include_archived": "true"})).json()
    assert any(row["id"] == run_id and row["archived"] and row["origin"] == "schedule" for row in listed)
    assert (await client.get(path)).status_code == 200
    assert (await client.delete(path, params={"archived_only": "true"})).status_code == 204
    after, = (await client.get("/api/schedules")).json()
    assert (after["id"], after["enabled"], after["prompt"]) == (schedule_id, True, before["prompt"])
    assert after["last_run_session_id"] == run_id
    assert after["next_run_at"] and after["next_run_at"] == before["next_run_at"]
    assert (await client.get(f"/api/sessions/{after['last_run_session_id']}")).status_code == 404

    assert schedule_job(runner, schedule_id) is job
    await job.func(*job.args)
    next_run, = (await client.get("/api/schedules")).json()
    assert len(runs) == 2 and next_run["last_run_session_id"] == runs[1].session_id != run_id


@pytest.mark.asyncio
async def test_delete(client):
    sid = await _session(client)
    created = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "interval_seconds": 600},
        headers=client.headers,
    )
    sched_id = created.json()["id"]
    resp = await client.delete(
        f"/api/sessions/{sid}/schedules/{sched_id}", headers=client.headers
    )
    assert resp.status_code == 204
    assert (await client.get("/api/schedules", headers=client.headers)).json() == []
    # Gone from the runner too, not just the table.
    assert schedules_mod._runner.next_run_at(sched_id) is None


@pytest.mark.asyncio
async def test_auth_required(client):
    sid = await _session(client)
    assert (await client.get(f"/api/sessions/{sid}/schedules", headers={"Authorization": ""})).status_code in (401, 403)


# --- the change reaches open clients --------------------------------------- #


@pytest.mark.asyncio
async def test_every_mutation_broadcasts(client, monkeypatch):
    """A schedule an agent sets for itself has to show up in the UI without a
    reload — the browser only refetches when it is told the list moved."""
    seen: list[tuple[dict, str | None]] = []

    async def capture(payload, *, user_id=None):
        seen.append((payload, user_id))

    monkeypatch.setattr(session_manager, "_broadcast", capture)

    sid = await _session(client)
    owner_user_id = (await client.get("/api/auth/identity", headers=client.headers)).json()["user_id"]
    created = await client.post(
        f"/api/sessions/{sid}/schedules",
        json={"prompt": "x", "interval_seconds": 600},
        headers=client.headers,
    )
    sched_id = created.json()["id"]
    await client.patch(
        f"/api/sessions/{sid}/schedules/{sched_id}",
        json={"enabled": False},
        headers=client.headers,
    )
    await client.delete(f"/api/sessions/{sid}/schedules/{sched_id}", headers=client.headers)

    changes = [(p["type"], uid) for p, uid in seen if p.get("type") == "schedules_changed"]
    assert changes == [("schedules_changed", owner_user_id)] * 3
