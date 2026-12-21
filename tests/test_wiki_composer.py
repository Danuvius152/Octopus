"""Composer feedback and cancellation must agree with the trusted WS boundary."""

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from server.deps import get_session_manager
from server.routers.sessions import router
from server.wiki.tasks import explicit_mode
from tests.test_ws_delivery import connection, hold_model_runs, receipt_frame
from tests.test_ws_delivery import runtime as runtime

CASES = json.loads(
    (Path(__file__).parent / "fixtures/wiki-command-cases.json").read_text()
)


@pytest.mark.parametrize("case", CASES)
def test_wiki_command_cases(case):
    if case.get("verifyPath"):
        # The envelope alone cannot confirm an exact filename.
        assert explicit_mode(case["message"]) == "maintain"
        return
    if case["mode"] == "rewrite":
        with pytest.raises(ValueError, match="first line"):
            explicit_mode(case["message"])
        return
    assert explicit_mode(case["message"]) == case["mode"]


@pytest.mark.parametrize("case", CASES)
def test_read_cancels_maintenance_and_keeps_shared_lookup(case):
    assert explicit_mode(case["message"], "read") == "read"


async def submit_composer(runtime, monkeypatch, tmp_path, message, selection, *, rewrite=False):
    manager, db, bearer = runtime
    agent = await db.get_system_agent()
    session = await manager.create_session(agent['id'], 'Wiki composer', str(tmp_path), backend='codex')
    starts = hold_model_runs(manager, monkeypatch)
    payload = {'type': 'send_message', 'session_id': session.id, 'content': message,
               "expected_backend": "codex", 'client_request_id': 'wiki-composer-input'}
    if selection is not None:
        payload['wiki_mode'] = selection
    try:
        async with connection(manager, bearer) as browser:
            await browser[0].put({'type': 'websocket.receive', 'text': json.dumps(payload)})
            receipt = await receipt_frame(browser[1], 'submission')
            if rewrite:
                assert receipt['accepted'] is False and 'first line' in receipt['message'], receipt
                assert await db.get_client_submission(session.id, 'wiki-composer-input') is None
                assert not manager.dispatch_snapshot(session.id)["items"] and starts.empty()
                return
            assert receipt['accepted'] is True, receipt
            assert receipt['client_request_id'] == 'wiki-composer-input'
            return receipt['input']
    finally:
        await manager.interrupt(session.id)
        await manager.await_session_execution(session.id, timeout=2)


@pytest.mark.parametrize("message", [c["message"] for c in CASES if c["mode"] == "rewrite"])
async def test_websocket_rejects_split_command_before_admission(runtime, monkeypatch, tmp_path, message):
    await submit_composer(runtime, monkeypatch, tmp_path, message, None, rewrite=True)


@pytest.mark.parametrize("case", [c for c in CASES if c.get("verifyPath") and c["mode"] == "maintain"])
async def test_websocket_confirms_literal_path_before_acceptance(runtime, monkeypatch, tmp_path, case):
    from server.wiki.registry import registry

    _, db, _ = runtime
    agent = await db.get_system_agent()
    vault = tmp_path / "vault"
    message = case["message"]
    path = vault / message.splitlines()[0].split(" ", 2 if message.startswith("/wiki ") else 1)[-1]
    path.parent.mkdir(parents=True)
    path.write_text("# Selected\n")
    registry.configure(agent["user_id"], vault, agent["id"])
    accepted = await submit_composer(runtime, monkeypatch, tmp_path, message, None)
    assert accepted["wiki_mode"] == "maintain" and accepted["content"] == message


async def test_websocket_cancelled_maintenance_keeps_shared_lookup(runtime, monkeypatch, tmp_path):
    message = "/wiki /wiki maintain 的用法是什么？"
    accepted = await submit_composer(runtime, monkeypatch, tmp_path, message, 'read')
    assert accepted['content'] == message and accepted['wiki_mode'] == 'read'


@pytest.mark.parametrize("transport", ["http", "ws"])
@pytest.mark.parametrize("selection", [None, "read"])
@pytest.mark.parametrize("message", ["/wiki 维护一下知识库", "/wiki 维护本地知识库", "/wiki 如何维护知识库？"])
async def test_source_only_input_preserves_raw_semantics_and_explicit_read_control(
    runtime, monkeypatch, tmp_path, transport, selection, message,
):
    if transport == "ws":
        accepted = await submit_composer(runtime, monkeypatch, tmp_path, message, selection)
    else:
        manager, db, bearer = runtime
        agent = await db.get_system_agent()
        session = await manager.create_session(agent["id"], "HTTP Wiki intent", str(tmp_path), backend="codex")
        hold_model_runs(manager, monkeypatch)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_session_manager] = lambda: manager
        payload = {"content": message, "expected_backend": "codex", "client_request_id": "wiki-http-input"}
        if selection is not None:
            payload["wiki_mode"] = selection
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                                   headers={"Authorization": "Bearer " + bearer}) as api:
                response = await api.post(f"/api/sessions/{session.id}/submissions", json=payload)
                assert response.status_code == 200, response.text
                assert response.json()["accepted"] is True
                accepted = response.json()["input"]
        finally:
            await manager.interrupt(session.id)
            await manager.await_session_execution(session.id, timeout=2)
    assert accepted["content"] == message
    assert accepted["wiki_mode"] == ("read" if selection == "read" else "auto")


@pytest.mark.parametrize("command", ["/wiki维护", "/wiki 维护"])
@pytest.mark.parametrize("selection", [None, "auto", "read"])
async def test_websocket_chinese_maintenance_uses_trusted_intent_and_respects_cancellation(
    runtime, monkeypatch, tmp_path, command, selection,
):
    message = command + " Library/projects/current.md"
    accepted = await submit_composer(runtime, monkeypatch, tmp_path, message, selection)
    assert accepted['content'] == message
    assert accepted['wiki_mode'] == ('read' if selection == 'read' else 'maintain')


@pytest.mark.parametrize("message", ["/wiki maintain\ufeff", "\ufeff/wiki维护 Library/a.md", "/wiki维护\ufeff"])
async def test_bom_command_admission_uses_current_mode(runtime, monkeypatch, tmp_path, message):
    result = await submit_composer(runtime, monkeypatch, tmp_path, message, None)
    assert result["content"] == message and result["wiki_mode"] == "maintain"
