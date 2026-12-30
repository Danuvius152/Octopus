"""Committed material notices keep one ordered subscriber prefix."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server.database import Database
from server.deps import get_session_manager
from server.routers.sessions import router
from server.sessions import SessionManager, publication
from server.sessions.publication import SessionPublisher
from tests.accounts import create_account


async def test_hidden_positions_have_a_bounded_byte_budget_and_share_delivery_order(monkeypatch):
    position = {"type": "hidden_record", "seq": 1, "record_type": "thinking", "role": "assistant"}
    body = {"type": "assistant_text", "content": "Visible"}
    monkeypatch.setattr(publication, "_MAX_PUBLICATION_BYTES", publication.publication_bytes(position))
    delivered = []
    ready = asyncio.Event()

    async def broadcast(event, **_):
        delivered.append(event)
        if event == body:
            ready.set()

    publisher = SessionPublisher(broadcast, lambda: None, lambda _marker, error: str(error))
    try:
        assert publisher.offer(position, None) is not None
        assert publisher.offer({**position, "seq": 2}, None) is None
        assert publisher.offer(body, None) is not None
        await asyncio.wait_for(ready.wait(), 2)
        assert not publisher.can_offer(position)
        assert len(publisher.take_completed()) == 2
        assert publisher.offer({**position, "seq": 3}, None) is not None
    finally:
        await publisher.close()
    assert delivered == [position, body, {**position, "seq": 3}]


async def test_publication_keeps_latest_clearance_ahead_of_new_warnings():
    gate = asyncio.Event()
    published = []

    async def broadcast(event, **_):
        await gate.wait()
        published.append(event)

    publisher = SessionPublisher(broadcast, lambda: None, lambda _marker, error: str(error))

    def snapshot(revision, *, warning=False, event_type="dispatch_state"):
        state = {"revision": revision}
        if warning:
            state["idle_warning"] = {"attempt_id": "original"}
        return {"type": event_type, "dispatch_state": state}

    try:
        earlier = {"type": "ordinary-prefix"}
        assert publisher.offer(earlier, None) is not None
        deferred = snapshot(1, warning=True, event_type="queued")
        publisher.offer_dispatch_observation(snapshot(1, warning=True), None)
        publisher.offer_dispatch_observation(snapshot(2), None)
        assert publisher.offer(deferred, None) is not None
        for revision in range(3, 50):
            publisher.offer_dispatch_observation(snapshot(revision, warning=bool(revision % 2)), None)
        cleared = snapshot(50)
        publisher.offer_dispatch_observation(cleared, None)
        latest = snapshot(51, warning=True)
        publisher.offer_dispatch_observation(latest, None)
    finally:
        gate.set()
        await publisher.close()
    assert published == [earlier, deferred, cleared, latest]
    assert publisher.dispatch_clearance.snapshot == cleared["dispatch_state"]


@pytest.fixture
async def notices(tmp_path):
    database = Database(str(tmp_path / "notices.sqlite3"))
    await database.initialize()
    _, bearer = await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], "Material", str(tmp_path))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_session_manager] = lambda: manager
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": "Bearer " + bearer},
        ) as client:
            yield manager, session, client
    finally:
        await database.close()


async def test_material_notice_subscribers_receive_independent_payloads(notices):
    manager, session, client = notices
    received = asyncio.get_running_loop().create_future()

    async def edit(event):
        if event["type"] == "delivery_notice":
            event["tool_input"]["delivery_id"] = "edited"
            event["content"] = "changed"

    async def observe(event):
        if event["type"] == "delivery_notice":
            received.set_result((event["tool_input"]["delivery_id"], event["content"]))

    manager.on_broadcast("edit", edit)
    manager.on_broadcast("observe", observe, user_id=session.user_id)
    assert await manager.retain_result_notice(session.id, "original", "Saved")
    assert await asyncio.wait_for(received, 2) == ("original", "Saved")
    detail = await client.get(f"/api/sessions/{session.id}")
    assert [row["content"] for row in detail.json()["messages"]] == ["Saved"]


async def test_reentrant_material_notice_finishes_original_subscriber_prefix(notices):
    manager, session, client = notices
    observed = []
    finished = asyncio.Event()

    async def submit_later_notice(event):
        if event.get("type") != "delivery_notice":
            return
        delivery_id = event["tool_input"]["delivery_id"]
        observed.append(("first", delivery_id))
        if delivery_id == "original":
            assert await manager.retain_result_notice(session.id, "later", "Later material")

    async def receive(event):
        if event.get("type") != "delivery_notice":
            return
        delivery_id = event["tool_input"]["delivery_id"]
        observed.append(("second", delivery_id))
        if delivery_id == "later":
            finished.set()

    manager.on_broadcast("submit-later", submit_later_notice)
    manager.on_broadcast("receive-notices", receive)
    assert await manager.retain_result_notice(session.id, "original", "Original material")
    await asyncio.wait_for(finished.wait(), 3)

    assert observed == [
        ("first", "original"), ("second", "original"),
        ("first", "later"), ("second", "later"),
    ]
    response = await client.get(f"/api/sessions/{session.id}")
    assert response.status_code == 200
    assert [message["content"] for message in response.json()["messages"]] == [
        "Original material", "Later material",
    ]


async def test_cancelled_notice_waiter_does_not_cancel_committed_publication(notices):
    manager, session, client = notices
    entered, release, received = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = []

    async def hold_original_publication(event):
        if event.get("type") == "delivery_notice":
            entered.set()
            await release.wait()

    async def receive(event):
        if event.get("type") == "delivery_notice":
            observed.append(event["content"])
            received.set()

    manager.on_broadcast("hold-notice", hold_original_publication)
    manager.on_broadcast("receive-notice", receive)
    waiter = asyncio.create_task(
        manager.retain_result_notice(session.id, "kept", "Keep committed material"),
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        response = await client.get(f"/api/sessions/{session.id}")
        assert response.status_code == 200
        assert [message["content"] for message in response.json()["messages"]] == [
            "Keep committed material",
        ]
        release.set()
        await asyncio.wait_for(received.wait(), 3)
        assert observed == ["Keep committed material"]
        assert await manager.retain_result_notice(session.id, "kept", "No duplicate")
        assert observed == ["Keep committed material"]
    finally:
        release.set()
        await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.parametrize("pressure", ["bytes", "count"])
async def test_material_notice_capacity_refuses_before_commit_then_allows_retry(notices, pressure):
    manager, session, client = notices
    entered, release, drained, retried = (
        asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
    )
    expected_count = 1 if pressure == "bytes" else 256
    original = "L" * (1024 * 1024 + 32) if pressure == "bytes" else "Original material"
    delivered = []

    async def hold_first(event):
        if (event.get("type") == "delivery_notice"
                and event["tool_input"]["delivery_id"] == "pending-0"):
            entered.set()
            await release.wait()

    async def receive(event):
        if event.get("type") != "delivery_notice":
            return
        delivery_id = event["tool_input"]["delivery_id"]
        delivered.append(delivery_id)
        if delivery_id == "retry":
            retried.set()
        elif len(delivered) == expected_count:
            drained.set()

    manager.on_broadcast("hold-capacity", hold_first)
    manager.on_broadcast("receive-capacity", receive)
    try:
        # A single legal large notice may occupy an empty publisher alone.
        assert await manager.retain_result_notice(session.id, "pending-0", original)
        await asyncio.wait_for(entered.wait(), 3)
        for index in range(1, expected_count):
            assert await manager.retain_result_notice(session.id, f"pending-{index}", "Queued material")

        with pytest.raises(ValueError, match="notification capacity is full"):
            await manager.retain_result_notice(session.id, "retry", "Retry after capacity")
        response = await client.get(f"/api/sessions/{session.id}")
        assert response.status_code == 200
        detail = response.json()
        assert detail["message_count"] == expected_count
        assert all(message["tool_input"]["delivery_id"] != "retry" for message in detail["messages"])
        assert delivered == []

        release.set()
        await asyncio.wait_for(drained.wait(), 3)
        assert delivered == [f"pending-{index}" for index in range(expected_count)]
        assert await manager.retain_result_notice(session.id, "retry", "Retry after capacity")
        await asyncio.wait_for(retried.wait(), 3)
        assert delivered[-1] == "retry"
        response = await client.get(f"/api/sessions/{session.id}")
        assert response.status_code == 200
        detail = response.json()
        assert detail["message_count"] == expected_count + 1
        assert detail["messages"][-1]["content"] == "Retry after capacity"
    finally:
        release.set()
