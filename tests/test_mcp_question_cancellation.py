"""Original tools/call cancellation crosses mounted MCP, REST and QuestionOwner."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp import types as mcp_types
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import McpError
from mcp.shared.session import RequestResponder

from server import mcp_http
from server.config import settings
from server.deps import get_session_manager
from server.mcp_identity import mint, revoke_run
from server.routers.questions import router
from tests.callback_api import start_callback_api
from tests.test_ask_mcp import pending_question
from tests.test_ask_mcp import served_ask as served_ask
from tests.test_question_run_scope import begin_run
from tests.test_question_run_scope import question_runtime as question_runtime


@pytest.mark.parametrize(("drop_delete", "count"), [(False, 1), (True, 1), (False, 2)])
async def test_agy_ask_post_stream_loss_retires_the_original_relay_calls(
    question_runtime, monkeypatch, tmp_path, drop_delete, count,
):
    manager, session, client, _events, _starts = question_runtime
    token, _scope = await begin_run(question_runtime)
    api = await start_callback_api(router, overrides={get_session_manager: lambda: manager},
                                   readiness_token=mint("callback-api-readiness", user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    streaming, cut = asyncio.Event(), asyncio.Event()
    deleted_sessions = []
    lost_delete = asyncio.Event()
    original_send = mcp_http._ScopeMiddleware._log_bad_request

    if drop_delete:
        handle = StreamableHTTPSessionManager.handle_request

        async def lose_cleanup(manager, scope, receive, send):
            if scope["method"] == "DELETE":
                lost_delete.set()
                await send({"type": "http.response.start", "status": 503, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
            await handle(manager, scope, receive, send)

        monkeypatch.setattr(StreamableHTTPSessionManager, "handle_request", lose_cleanup)

    def intercept(middleware, scope, headers, send):
        forward = original_send(middleware, scope, headers, send)
        if middleware.name != "ask":
            return forward
        if scope["method"] == "DELETE":
            deleted_sessions.append(headers[b"mcp-session-id"].decode())
        if scope["method"] != "POST" or streaming.is_set():
            return forward
        ended = False

        async def truncate(message):
            nonlocal ended
            if ended:
                return
            await forward(message)
            if scope.get("octopus.ask_response_done") is not None and message["type"] == "http.response.start" and any(
                key.lower() == b"content-type" and value.startswith(b"text/event-stream")
                for key, value in message["headers"]
            ):
                # Initialization notifications may still be in flight.
                # Cut only the first tool stream after every RPC is waiting.
                streaming.set()
                await cut.wait()
                ended = True
                # The original question is live when the HTTP peer loses its result stream.
                await forward({"type": "http.response.body", "body": b"", "more_body": False})

        return truncate

    monkeypatch.setattr(mcp_http._ScopeMiddleware, "_log_bad_request", intercept)
    config = tmp_path / "ask.json"
    config.write_text(json.dumps({"url": f"http://127.0.0.1:{api.port}/mcp/ask/mcp",
                                  "bearer": token, "setup_timeout": 3}))
    script = Path(__file__).resolve().parents[1] / "server/harness/_agy_ask_stdio.py"
    worker = StdioServerParameters(command=sys.executable, args=[
        str(script), str(config), hashlib.sha256(config.read_bytes()).hexdigest(),
    ])
    try:
        async with stdio_client(worker) as (read, write), ClientSession(read, write) as mcp:
            await mcp.initialize()
            owner = manager._session_owners[id(session)]
            requests = {}
            calls = {}
            try:
                for index in range(count):
                    rpc = mcp._request_id
                    requests[rpc] = asyncio.create_task(mcp.call_tool("user", {
                        "questions": [{"question": f"Which marker for {index}?"}],
                    }))
                    async with asyncio.timeout(3):
                        while True:
                            call = next((item for item in owner.questions.mcp_calls.values()
                                         if item.identity["rpc_id"] == rpc), None)
                            if call and call.pending and call.pending.waiters:
                                break
                            await asyncio.sleep(.01)
                    calls[call.pending.question_id] = call
                    await asyncio.wait_for(streaming.wait(), 2)
                assert len(calls) == count and not any(request.done() for request in requests.values())
                session_id, = {call.identity["mcp_session_id"] for call in calls.values()}
                cut.set()
                async with asyncio.timeout(5):
                    for request in requests.values():
                        with pytest.raises(McpError, match="Connection closed"):
                            await request
                    for call in calls.values():
                        await call.consumed.wait()
                assert deleted_sessions == [session_id]
                assert lost_delete.is_set() == drop_delete
                assert session._run.backend.is_alive()
                history = (await client.get(f"/api/sessions/{session.id}")).json()["messages"]
                for qid, call in calls.items():
                    assert call.pending.waiters_released.is_set() and not call.pending.waiters
                    assert call.task.done() and call.cleanup_complete and call.id not in owner.questions.mcp_calls
                    asked, closed = [entry for entry in history if entry.get("tool_use_id") == qid]
                    assert (asked["type"], closed["type"]) == ("question_request", "question_closed")
                    assert asked["tool_input"]["mcp_call"]["rpc_id"] == call.identity["rpc_id"]
                    assert closed["tool_input"]["reason"] == call.close_reason == "cancelled"
                    resolution = closed["tool_input"]["question_resolution"]
                    assert resolution["question_id"] == qid and resolution["disposition"] == "closed"
                    assert resolution["request_id"] == call.pending.request_id == call.request_id
                    assert resolution["attempt_id"] == call.pending.attempt_id
            finally:
                cut.set()
                for request in requests.values():
                    request.cancel()
                await asyncio.gather(*requests.values(), return_exceptions=True)
                for pending in manager.get_pending_questions(session.id):
                    await manager.close_pending_question(session.id, pending.question_id)
    finally:
        await api.stop()


@pytest.mark.parametrize("transport", ["ordinary", "relay", "relay_with_cancel"])
async def test_ask_post_disconnect_keeps_the_other_rpc_alive(question_runtime, monkeypatch, transport):
    from server.mcp_servers import ask as ask_server

    relay = transport != "ordinary"
    manager, session, client, _events, _starts = question_runtime
    token, _scope = await begin_run(question_runtime)
    api = await start_callback_api(router, overrides={get_session_manager: lambda: manager},
                                   readiness_token=mint("callback-api-readiness", user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    disconnected = asyncio.Event()
    resume_handler = asyncio.Event()
    runner_finished, sdk_cancelled = asyncio.Event(), asyncio.Event()
    original = None
    handle = StreamableHTTPSessionManager.handle_request

    async def observe(mcp_manager, scope, receive, send):
        try:
            await handle(mcp_manager, scope, receive, send)
        finally:
            if b"x-test-abandoned-response" in dict(scope["headers"]):
                disconnected.set()

    monkeypatch.setattr(StreamableHTTPSessionManager, "handle_request", observe)
    if transport == "relay_with_cancel":
        wait = asyncio.wait
        cancel = RequestResponder.cancel

        async def hold_after_runner(tasks):
            result = await wait(tasks)
            if original is not None and tasks == (original.task,):
                runner_finished.set()
                with anyio.CancelScope(shield=True):
                    await resume_handler.wait()
            return result

        async def observe_cancel(responder):
            await cancel(responder)
            if responder.request_id == 1:
                sdk_cancelled.set()

        monkeypatch.setattr(ask_server, "asyncio", SimpleNamespace(**(vars(asyncio) | {"wait": hold_after_runner})))
        monkeypatch.setattr(RequestResponder, "cancel", observe_cancel)
    url = f"http://127.0.0.1:{api.port}/mcp/ask/mcp"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    if relay:
        headers["X-Octopus-AGY-Ask-Relay"] = "1"

    def ask(rpc_id, question):
        return {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
                "params": {"name": "user", "arguments": {"questions": [{"question": question}]}}}

    try:
        async with httpx.AsyncClient(headers=headers, timeout=5) as http:
            initialized = await http.post(url, json={"jsonrpc": "2.0", "id": 0, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "ask-disconnect-test", "version": "1"}}})
            assert initialized.status_code == 200
            http.headers["Mcp-Session-Id"] = initialized.headers["Mcp-Session-Id"]
            http.headers["Mcp-Protocol-Version"] = "2025-03-26"
            notification = await http.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            assert notification.status_code == 202
            other_call = None
            try:
                async with http.stream("POST", url, headers={"X-Test-Abandoned-Response": "1"},
                                       json=ask(1, "Abandoned stream?")) as stream:
                    assert stream.status_code == 200
                    abandoned = await pending_question(manager, session)
                    owner = manager._session_owners[id(session)]
                    original, = owner.questions.mcp_calls.values()
                    other_call = asyncio.create_task(http.post(url, json=ask(2, "This stream stays connected?")))
                    async with asyncio.timeout(3):
                        while len(manager.get_pending_questions(session.id)) != 2 or not all(
                            question.waiters for question in manager.get_pending_questions(session.id)
                        ):
                            await asyncio.sleep(.01)
                    other, = [q for q in manager.get_pending_questions(session.id) if q is not abandoned]
                await asyncio.wait_for(disconnected.wait(), 2)
                if transport == "relay_with_cancel":
                    await asyncio.wait_for(runner_finished.wait(), 3)
                    cancelled = await http.post(url, json={"jsonrpc": "2.0", "method": "notifications/cancelled",
                                                          "params": {"requestId": 1, "reason": "Model cancelled"}})
                    assert cancelled.status_code == 202
                    await asyncio.wait_for(sdk_cancelled.wait(), 3)
                    resume_handler.set()
                if relay:
                    await asyncio.wait_for(original.consumed.wait(), 3)
                    assert abandoned.resolution["disposition"] == "closed"
                    assert abandoned.waiters_released.is_set()
                listed = await http.post(url, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
                assert listed.status_code == 200 and '"tools"' in listed.text
                assert not other_call.done()
                assert manager.has_pending_question(session.id, abandoned.question_id) is not relay
                reply = await client.post(f"/api/sessions/{session.id}/questions/{other.question_id}/answer",
                                          json={"answers": [{"text": "Second stream still open"}]})
                assert reply.status_code == 200
                result = await asyncio.wait_for(other_call, 3)
                assert result.status_code == 200 and "Second stream still open" in result.text
                if not relay:
                    assert manager.has_pending_question(session.id, abandoned.question_id)
            finally:
                resume_handler.set()
                for pending in manager.get_pending_questions(session.id):
                    await manager.close_pending_question(session.id, pending.question_id)
                if other_call is not None:
                    other_call.cancel()
                    await asyncio.gather(other_call, return_exceptions=True)
                await http.delete(url)
    finally:
        await api.stop()


@pytest.mark.parametrize("handoff", [
    "waiting", "create-receipt", "queued-create", "waiter-release", "cleanup-failure", "retired-bearer", "relay-cancel",
])
async def test_cancelled_mcp_call_closes_its_question_while_original_turn_is_alive(question_runtime, monkeypatch, handoff):
    manager, session, client, events, _starts = question_runtime
    token, scope = await begin_run(question_runtime)
    api = await start_callback_api(router, overrides={get_session_manager: lambda: manager},
                                   readiness_token=mint("callback-api-readiness", user_id=session.user_id))
    monkeypatch.setattr(settings, "port", api.port)
    owner = manager._session_owners[id(session)]
    entered, release = asyncio.Event(), asyncio.Event()
    if handoff == "create-receipt":
        persist = manager._persist_message
        async def hold_receipt(session, message):
            result = await persist(session, message)
            if message.type == "question_request":
                entered.set()
                await release.wait()
            return result
        monkeypatch.setattr(manager, "_persist_message", hold_receipt)
    if handoff == "queued-create":
        create = owner.questions._create
        async def hold_create(command):
            entered.set()
            await release.wait()
            return await create(command)
        monkeypatch.setattr(owner.questions, "_create", hold_create)
        post = httpx.AsyncClient.post
        async def short_post(self, url, **kwargs):
            if url.endswith("/questions"):
                kwargs["timeout"] = .05
            return await post(self, url, **kwargs)
        monkeypatch.setattr(httpx.AsyncClient, "post", short_post)
    original = call = None
    try:
        headers = {"Authorization": f"Bearer {token}"}
        if handoff == "relay-cancel":
            headers["X-Octopus-AGY-Ask-Relay"] = "1"
        async with httpx.AsyncClient(headers=headers, timeout=10) as transport:
            async with streamable_http_client(f"http://127.0.0.1:{api.port}/mcp/ask/mcp", http_client=transport) as (read, write, get_session_id):
                async with ClientSession(read, write) as mcp:
                    initialized = await mcp.initialize()
                    rpc_id = mcp._request_id
                    metadata = {"callId": "supplied-native-call", "threadId": "supplied-thread"} if handoff == "waiting" else None
                    calling = asyncio.create_task(mcp.call_tool("user", {"questions": [{"question": "Original live receiver?"}]}, meta=metadata))
                    try:
                        if handoff in {"create-receipt", "queued-create"}:
                            await asyncio.wait_for(entered.wait(), 2)
                        async with asyncio.timeout(3):
                            while not owner.questions.mcp_calls:
                                await asyncio.sleep(.01)
                        call, = owner.questions.mcp_calls.values()
                        if handoff != "queued-create":
                            async with asyncio.timeout(3):
                                while not (questions := manager.get_pending_questions(session.id)):
                                    await asyncio.sleep(.01)
                            original, = questions
                        if handoff in {"waiter-release", "cleanup-failure"}:
                            async with asyncio.timeout(2):
                                while not original.waiters:
                                    await asyncio.sleep(.01)
                            released = original.waiters_released.wait
                            async def wait_release():
                                entered.set()
                                await release.wait()
                                if handoff == "cleanup-failure":
                                    raise RuntimeError("original waiter release unconfirmed")
                                await released()
                            monkeypatch.setattr(original.waiters_released, "wait", wait_release)
                        if handoff == "retired-bearer":
                            revoke_run(scope.run_lease_id)
                            response = await transport.delete(f"http://127.0.0.1:{api.port}/mcp/ask/mcp", headers={
                                "mcp-session-id": get_session_id(), "mcp-protocol-version": initialized.protocolVersion,
                            })
                            assert response.status_code == 200
                            calling.cancel()
                            await asyncio.gather(calling, return_exceptions=True)
                        else:
                            await mcp.send_notification(mcp_types.ClientNotification(mcp_types.CancelledNotification(
                                method="notifications/cancelled", params=mcp_types.CancelledNotificationParams(requestId=rpc_id),
                            )))
                            with pytest.raises(McpError, match="Request cancelled"):
                                await calling
                        if handoff not in {"waiting", "retired-bearer", "relay-cancel"}:
                            if handoff in {"waiter-release", "cleanup-failure"}:
                                await asyncio.wait_for(entered.wait(), 2)
                            else:
                                await asyncio.sleep(.08)
                            assert not call.task.done()
                            assert call.id in owner.questions.mcp_calls
                            assert (await mcp.list_tools()).tools  # SDK cancellation already replied.
                            release.set()
                        if handoff == "queued-create":
                            await asyncio.gather(call.task, return_exceptions=True)
                            assert call.creation.done() and call.pending is None
                            assert not manager.get_pending_questions(session.id)
                            assert not [event for event in events if event["type"] == "question_request"]
                            assert call.id not in owner.questions.mcp_calls
                            return
                        async with asyncio.timeout(2):
                            while manager.has_pending_question(session.id, original.question_id):
                                await asyncio.sleep(.01)
                        if handoff == "cleanup-failure":
                            from server.sessions.owner import SessionOwnerUnavailable
                            await asyncio.gather(owner.task, return_exceptions=True)
                            with pytest.raises(SessionOwnerUnavailable):
                                await manager.answer_question(session.id, original.question_id, [{"text": "too late"}])
                        else:
                            assert not await manager.answer_question(session.id, original.question_id, [{"text": "too late"}])
                        if handoff != "cleanup-failure":
                            assert session._run.backend.is_alive()
                            assert session._run.question_attempt_id == original.attempt_id
                        history = await client.get(f"/api/sessions/{session.id}")
                        closed = [message for message in history.json()["messages"] if message["type"] == "question_closed"]
                        assert len(closed) == 1 and closed[0]["tool_use_id"] == original.question_id
                        requested, = [message for message in history.json()["messages"] if message["type"] == "question_request"]
                        evidence = requested["tool_input"]["mcp_call"]
                        assert evidence["rpc_id"] == rpc_id and evidence["scope"]["run_lease_id"] == scope.run_lease_id
                        assert evidence["server"] == "ask" and evidence["tool"] == "user"
                        assert evidence["metadata"] == metadata
                        if handoff == "cleanup-failure":
                            await asyncio.gather(call.task, return_exceptions=True)
                            assert "MCP question call cleanup" in owner.drain_blockers()
                            with pytest.raises(RuntimeError, match="cleanup is unconfirmed"):
                                await manager.drain_turns(timeout=3)
                            with pytest.raises(RuntimeError, match="cleanup is unconfirmed"):
                                await manager.close_session_owners()
                            assert await manager.db.load_messages(session.id)
                            monkeypatch.setattr(original.waiters_released, "wait", released)
                            await call.finish("cancelled")
                            # The production owner failed closed above. After
                            # asserting its retained blockers, release only this
                            # isolated fixture's repaired resource for teardown.
                            owner.questions.mcp_calls.pop(call.id)
                        else:
                            await asyncio.gather(call.task, return_exceptions=True)
                            await asyncio.wait_for(call.consumed.wait(), 2)
                            assert call.error is None and call.id not in owner.questions.mcp_calls
                    finally:
                        release.set()
                        calling.cancel()
                        await asyncio.gather(calling, return_exceptions=True)
                        # Keep the failing baseline teardown finite: cancelling
                        # a synchronous SDK tool otherwise retains its worker.
                        if original is not None and manager.has_pending_question(session.id, original.question_id):
                            await manager.close_pending_question(session.id, original.question_id)
    finally:
        await api.stop()


@pytest.mark.parametrize("barrier", ["close-persist", "waiter-release"])
async def test_mcp_cancellation_cannot_interrupt_cleanup_already_started_by_communication_failure(served_ask, monkeypatch, barrier):
    async with served_ask() as (mcp, manager, session, _client):
        fail_poll, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        get = httpx.AsyncClient.get
        async def refuse_poll(self, url, **kwargs):
            if str(url).endswith("/answer"):
                await fail_poll.wait()
                return httpx.Response(401, text="original observer refused")
            return await get(self, url, **kwargs)
        monkeypatch.setattr(httpx.AsyncClient, "get", refuse_poll)
        rpc_id = mcp._request_id
        calling = asyncio.create_task(mcp.call_tool("user", {"questions": [{"question": "Already cleaning up?"}]}))
        pending = await pending_question(manager, session)
        owner = manager._session_owners[id(session)]
        call, = owner.questions.mcp_calls.values()
        backend = session._run.backend
        if barrier == "close-persist":
            persist = manager._persist_message
            async def hold_close(session, message):
                if message.type == "question_closed":
                    entered.set()
                    await release.wait()
                return await persist(session, message)
            monkeypatch.setattr(manager, "_persist_message", hold_close)
        else:
            released = pending.waiters_released.wait
            async def hold_release():
                entered.set()
                await release.wait()
                await released()
            monkeypatch.setattr(pending.waiters_released, "wait", hold_release)
        try:
            fail_poll.set()
            await asyncio.wait_for(entered.wait(), 2)
            assert call.cancelled and call.task.cancelling() == 0
            await mcp.send_notification(mcp_types.ClientNotification(mcp_types.CancelledNotification(
                method="notifications/cancelled", params=mcp_types.CancelledNotificationParams(requestId=rpc_id),
            )))
            with pytest.raises(McpError, match="Request cancelled"):
                await calling
            done, _ = await asyncio.wait({call.task}, timeout=.05)
            assert not done and call.error is None
            release.set()
            await asyncio.gather(call.task, return_exceptions=True)
            await asyncio.wait_for(call.consumed.wait(), 2)
            assert call.error is None and call.id not in owner.questions.mcp_calls
            assert not owner.failed and backend.is_alive()
            rows = await manager.db.load_messages(session.id)
            closed, = [row for row in rows if row["type"] == "question_closed"]
            assert closed["tool_use_id"] == pending.question_id
            assert closed["tool_input"]["reason"] == "communication_failure"
        finally:
            release.set()
            calling.cancel()
            await asyncio.gather(calling, call.task, return_exceptions=True)
            if call.error is not None:
                await asyncio.gather(owner.task, return_exceptions=True)
                await call.finish("communication_failure")


async def test_archive_cannot_retire_original_owner_before_failed_mcp_cleanup_is_observed(served_ask, monkeypatch):
    async with served_ask() as (mcp, manager, session, client):
        rpc_id = mcp._request_id
        calling = asyncio.create_task(mcp.call_tool("user", {"questions": [{"question": "Retirement boundary?"}]}))
        pending = await pending_question(manager, session)
        owner = manager._session_owners[id(session)]
        call, = owner.questions.mcp_calls.values()
        entered, release = asyncio.Event(), asyncio.Event()
        released = pending.waiters_released.wait
        async def fail_release():
            entered.set()
            await release.wait()
            raise RuntimeError("original waiter release unconfirmed after archive began")
        monkeypatch.setattr(pending.waiters_released, "wait", fail_release)
        archive = None
        try:
            await mcp.send_notification(mcp_types.ClientNotification(mcp_types.CancelledNotification(
                method="notifications/cancelled", params=mcp_types.CancelledNotificationParams(requestId=rpc_id),
            )))
            with pytest.raises(McpError, match="Request cancelled"):
                await calling
            await asyncio.wait_for(entered.wait(), 2)
            archive = asyncio.create_task(manager.archive_session(session.id, replace=False))
            await asyncio.wait({archive}, timeout=.2)
            assert manager._session_owners.get(id(session)) is owner and not owner.task.done(), (
                "archive retired the original owner while MCP cleanup was unconfirmed")
            release.set()
            await asyncio.gather(call.task, archive, return_exceptions=True)
            assert manager._session_owners.get(id(session)) is owner and call.error is not None
            with pytest.raises(RuntimeError, match="cleanup is unconfirmed"):
                await manager.close_session_owners()
        finally:
            release.set()
            if archive is not None:
                await asyncio.gather(archive, return_exceptions=True)
            monkeypatch.setattr(pending.waiters_released, "wait", released)
            await call.finish("cancelled")
            # The failed owner cannot acknowledge this test-only repair.
            owner.questions.mcp_calls.pop(call.id)
