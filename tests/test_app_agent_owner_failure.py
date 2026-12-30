"""App execution accounting outlives an unavailable receipt until retirement."""

from __future__ import annotations

import asyncio

import pytest
from starlette.requests import ClientDisconnect, Request

from server import app_agent as app_agent_mod
from server.app_agent import AppAgentError
from server.applications import app_scope_token
from server.harness import HarnessEvent
from server.routers import applications as routes
from server.runtime_records import ClaudeAnswerSource
from server.sessions.owner import SessionOwnerUnavailable
from tests import test_app_agent as app_fixtures
from tests.fake_run import FakeRunBase, model_run_factory
from tests.test_applications import application_model

aam = app_fixtures.aam
am = app_fixtures.am
apps_root = app_fixtures.apps_root
db = app_fixtures.db
mgr = app_fixtures.mgr


async def test_owner_lost_after_committing_first_app_input_preserves_original_for_review(
    aam, am, db, mgr, monkeypatch,
):
    entered, release, starts = application_model(mgr, monkeypatch, entrypoint_exists=False)
    row = await app_fixtures._make_app(am, db)
    await asyncio.wait_for(entered.wait(), 3)
    release.set()
    await mgr.await_session_execution(row["session_id"], timeout=5)
    starts.clear()
    admit = db.admit_client_submission
    committed = []

    async def lose_ack(session_id, client_id, digest, request_id, **kwargs):
        await admit(session_id, client_id, digest, request_id, **kwargs)
        committed.append((session_id, request_id))
        raise asyncio.CancelledError

    monkeypatch.setattr(db, "admit_client_submission", lose_ack)
    with pytest.raises(AppAgentError) as failure:
        await aam.ask(row, message="retain this exact request")
    (session_id, request_id), = committed
    await mgr.drain_turns(timeout=5)
    assert await db.session_has_inputs(session_id)
    assert [c["id"] for c in aam.list_conversations(row["id"])] == [session_id]
    assert not starts and not aam.drain_blockers()
    recovery = failure.value.recovery
    assert recovery and recovery["conversation_id"] == session_id and recovery["request_id"] == request_id
    assert recovery["status_url"].endswith(request_id)


async def test_failed_owner_receipt_keeps_app_counted_until_original_backend_retires(
    aam, am, db, mgr, monkeypatch,
):
    build_entered, build_release, _ = application_model(mgr, monkeypatch, entrypoint_exists=False)
    row = await app_fixtures._make_app(am, db)
    await asyncio.wait_for(build_entered.wait(), 3)
    build_release.set()
    await mgr.await_session_execution(row["session_id"], timeout=5)
    monkeypatch.setattr(app_agent_mod, "MAX_ACTIVE_TURNS_PER_APP", 1)

    entered, stream_release = asyncio.Event(), asyncio.Event()
    stopping, stop_release = asyncio.Event(), asyncio.Event()
    starts = []

    class HeldRun(FakeRunBase):
        async def _start(self, prompt, working_dir, resume_id=None, credential=None):
            starts.append(prompt)
            entered.set()

        async def _stream(self):
            await stream_release.wait()
            yield HarnessEvent(type="result", is_error=False)

        async def _stop_process(self):
            stopping.set()
            await stop_release.wait()

    monkeypatch.setattr(mgr, "_make_run", model_run_factory(lambda *args, **kwargs: HeldRun()))
    read_notice = db.has_delivery_notice

    async def fail_original_owner(session_id, delivery_id):
        found = await read_notice(session_id, delivery_id)
        if delivery_id == "fail-original-app-owner":
            raise RuntimeError("Original app owner failed before backend retirement")
        return found

    monkeypatch.setattr(db, "has_delivery_notice", fail_original_owner)
    waiting = asyncio.create_task(aam.ask(row, message="Keep counted while the failed owner retires"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        conversation = aam.list_conversations(row["id"])[0]
        turn = aam._turns[conversation["id"]]
        with pytest.raises(SessionOwnerUnavailable):
            await mgr.retain_result_notice(turn.session_id, "fail-original-app-owner", "Unconfirmed material")
        await asyncio.wait_for(stopping.wait(), 3)
        with pytest.raises(AppAgentError) as response:
            await asyncio.wait_for(waiting, 3)
        assert response.value.status_code == 502
        assert "owner" in response.value.message.lower()
        assert aam._turns.get(turn.session_id) is turn
        assert aam.list_conversations(row["id"])[0]["running"]
        status = await aam.get_request_status(row["id"], turn.session_id, turn.request_id)
        assert status["state"] == "unknown" and status["waiting_for_input"] is False
        assert turn.observer is not None and not turn.observer.done()
        with pytest.raises(AppAgentError) as refused:
            await aam.begin_turn(row, message="Still over the execution cap")
        assert refused.value.status_code == 429
        assert len(starts) == 1

        stop_release.set()
        await asyncio.wait_for(asyncio.shield(turn.observer), 3)
        assert not aam._turns
        assert not aam.list_conversations(row["id"])[0]["running"]
        assert len(starts) == 1
    finally:
        stop_release.set()
        stream_release.set()
        await asyncio.gather(waiting, return_exceptions=True)
        await mgr.drain_turns(timeout=5)


@pytest.mark.parametrize("phase", ["header_failure", "before_body_cancel", "body_failure", "disconnect", "normal"])
@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
async def test_app_chat_response_detaches_observation_while_original_execution_keeps_capacity(
    aam, am, db, mgr, monkeypatch, phase, asgi_version,
):
    build_entered, build_release, _ = application_model(mgr, monkeypatch, entrypoint_exists=False)
    row = await app_fixtures._make_app(am, db)
    await asyncio.wait_for(build_entered.wait(), 3)
    build_release.set()
    await mgr.await_session_execution(row["session_id"], timeout=5)
    monkeypatch.setattr(app_agent_mod, "MAX_ACTIVE_TURNS_PER_APP", 1)
    entered, stream_release = asyncio.Event(), asyncio.Event()
    stopping, stop_release = asyncio.Event(), asyncio.Event()
    starts = []

    class HeldRun(FakeRunBase):
        async def _start(self, prompt, working_dir, resume_id=None, credential=None):
            starts.append(prompt)
            entered.set()

        async def _stream(self):
            await stream_release.wait()
            source = ClaudeAnswerSource(kind="claude", session_id="app-chat-stream", message_id="native-reply")
            yield HarnessEvent(type="session_started", session_id=source.session_id)
            yield HarnessEvent(type="text", content="Original SSE reply", answer_source=source, answer_group=1)
            yield HarnessEvent(type="result", is_error=False, session_id=source.session_id,
                               answer_source=source, answer_group=1)

        async def interrupt(self):
            stream_release.set()

        async def _stop_process(self):
            stopping.set()
            await stop_release.wait()

    monkeypatch.setattr(mgr, "_make_run", model_run_factory(lambda *args, **kwargs: HeldRun()))
    monkeypatch.setattr(routes, "_manager", am)
    monkeypatch.setattr(routes, "app_agent_manager", aam)
    scope = {
        "type": "http", "method": "POST", "path": f"/apps/{row['id']}/agent/chat",
        "headers": [(b"x-octopus-app-token", app_scope_token(row["id"]).encode())],
        "asgi": {"version": "3.0", "spec_version": asgi_version},
    }
    response = await routes.app_agent_chat(Request(scope), row["id"], routes.AppAgentTurnRequest(message="Keep the original work"))
    turn = next(iter(aam._turns.values()))
    disconnected = asyncio.Event()
    first_frame_sent = asyncio.Event()

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    headers_sent = asyncio.Event()
    messages = []

    async def controlled_send(message):
        messages.append(message)
        if message["type"] == "http.response.start":
            headers_sent.set()
            if phase == "header_failure":
                raise OSError("controlled header send failure")
            if phase == "before_body_cancel":
                await asyncio.Event().wait()
        else:
            first_frame_sent.set()
            if phase in {"body_failure", "normal"}:
                stream_release.set()
                if phase == "body_failure" and b"Original SSE reply" in message.get("body", b""):
                    raise OSError("controlled body send failure")

    responding = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        responding = asyncio.create_task(response(scope, receive, controlled_send))
        if phase == "before_body_cancel":
            await asyncio.wait_for(headers_sent.wait(), 3)
            responding.cancel()
            with pytest.raises(asyncio.CancelledError):
                await responding
            assert len(messages) == 1
        elif phase == "disconnect":
            await asyncio.wait_for(first_frame_sent.wait(), 3)
            disconnected.set()
            await asyncio.wait_for(responding, 3)
            assert len(messages) == 2
        elif phase == "normal":
            await asyncio.wait_for(stopping.wait(), 3)
            assert aam._turns.get(turn.session_id) is turn
            with pytest.raises(AppAgentError) as refused:
                await aam.begin_turn(row, message="Execution has not retired")
            assert refused.value.status_code == 429
            stop_release.set()
            await asyncio.wait_for(responding, 3)
            assert messages[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
        else:
            with pytest.raises(ClientDisconnect if asgi_version == "2.4" else OSError):
                await asyncio.wait_for(responding, 3)
        stream = turn.stream
        assert stream is not None and stream.closed
        assert not stream._waiting and stream._sending is None and stream._pending_bytes == 0
        turn.close_stream()  # Repeated cleanup remains harmless.
        if phase != "normal":
            assert aam._turns.get(turn.session_id) is turn
            with pytest.raises(AppAgentError) as refused:
                await aam.begin_turn(row, message="Still above execution capacity")
            assert refused.value.status_code == 429
            stream_release.set()
            await asyncio.wait_for(stopping.wait(), 3)
            assert stream.closed and not stream._waiting and stream._sending is None and stream._pending_bytes == 0
            assert aam._turns.get(turn.session_id) is turn
            assert turn.observer is not None and not turn.observer.done()
            stop_release.set()
        await asyncio.wait_for(asyncio.shield(turn.observer), 3)
        result = await aam.get_request_status(row["id"], turn.session_id, turn.request_id)
        assert result["state"] == "completed" and result["reply"] == "Original SSE reply"
        assert not aam._turns and len(starts) == 1
    finally:
        stream_release.set()
        stop_release.set()
        if responding is not None:
            if not responding.done():
                responding.cancel()
            await asyncio.gather(responding, return_exceptions=True)
        await mgr.drain_turns(timeout=5)
