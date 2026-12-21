"""Opt-in natural questions through the ordinary authenticated WebSocket entry.

No delegation or forced Wiki mode. A registration file is required before any
model request; answers remain subject to separate semantic review.
"""

import asyncio
import json
import logging
import secrets
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from server import deps
from server.agent_manager import AgentManager
from server.aio import complete_cleanup
from server.bg_tasks import BgTaskManager
from server.config import settings
from server.database import Database
from server.deps import get_session_manager
from server.diagnostics import exception_diagnostic
from server.main import _wiki_error
from server.mcp_identity import mint
from server.routers import bg_tasks
from server.routers.sessions import router as sessions_router
from server.routers.wiki import router as wiki_router
from server.routers.ws import router as ws_router
from server.sessions import SessionManager
from server.wiki import WikiError, registry
from tests.accounts import create_account
from tests.callback_api import start_callback_api
from tests.wiki_delivery import WikiDelivery, received_calls
from tests.wiki_query_evidence import (
    cancel_input,
    collect_evaluation,
    copy_registered_sources,
    evaluation_background,
    guarded_credential,
    load_registration,
    observe_invocations,
    observe_model_measurements,
    record_event,
    recorded_answer,
    retire_background,
)

pytestmark = [pytest.mark.real, pytest.mark.real_codex, pytest.mark.knowledge_eval]
logger = logging.getLogger(__name__)


@dataclass
class OrdinaryChatProbe:
    manager: SessionManager
    agent_id: str
    root: Path
    working_dir: Path
    port: int
    token: str = field(repr=False)
    credential_id: str = ""
    background: BgTaskManager | None = None
    linked_returns: list[dict] = field(default_factory=list)
    user_id: str | None = None
    answer_ref: dict | None = None
    call_trace: list[dict] = field(default_factory=list)
    client_receipts: list[dict] = field(default_factory=list)
    usage_observations: list[dict] = field(default_factory=list)
    last_events: list[dict] = field(default_factory=list)
    terminal_times: dict[int, float] = field(default_factory=dict)
    last_session_id: str | None = None
    last_request_id: str | None = None
    input_context: dict = field(default_factory=dict)
    cleanup_failures: list[dict] = field(default_factory=list)
    model_observations: list[dict] = field(default_factory=list)

    @property
    def deliveries(self):
        return received_calls(self)

    def record_cleanup_failure(self, phase, error):
        diagnostic = exception_diagnostic(error, secrets=(self.token,))
        self.cleanup_failures.append({'phase': phase, 'diagnostic': diagnostic})
        logger.error('Ordinary Wiki chat %s cleanup failed:\n%s', phase, diagnostic)

    async def ask(self, question):
        self.answer_ref = None
        self.linked_returns.clear()
        self.call_trace.clear()
        self.client_receipts.clear()
        self.usage_observations.clear()
        self.last_events.clear()
        self.terminal_times.clear()
        self.cleanup_failures.clear()
        self.model_observations.clear()
        self.input_context['rendered_attempt_profiles'] = []
        self.input_context.pop("execution_failure_diagnostic", None)
        self.input_context.pop("original_answer_ref", None)
        self.input_context["submission_notification"] = False
        self.last_session_id = None
        self.last_request_id = None
        session = await self.manager.create_session(
            self.agent_id, "Chat", str(self.working_dir),
            credential_id=self.credential_id, origin="user", backend="codex",
        )
        self.last_session_id = session.id
        client_id = uuid.uuid4().hex
        outcome = None

        async def reconcile():
            row = await self.manager.db.get_client_submission(session.id, client_id)
            if row and (row.get("receipt") or {}).get("accepted"):
                self.last_request_id = row["request_id"]

        try:
            async with asyncio.timeout(240):
                async with connect(f"ws://127.0.0.1:{self.port}/ws?token={self.token}", max_size=16 * 1024 * 1024) as socket:
                    await socket.send(json.dumps({"type": "send_message", "session_id": session.id,
                                                  "content": question, "expected_backend": session.backend, "client_request_id": client_id}))
                    async def receive():
                        event = json.loads(await socket.recv())
                        if event.get("session_id") == session.id:
                            record_event(self, event)
                            return event
                        return {}

                    while outcome is None:
                        event = await receive()
                        if event.get("type") == "submission" and event.get("client_request_id") == client_id:
                            if event.get("accepted") is not True:
                                raise RuntimeError("ordinary chat submission rejected")
                            self.input_context["submission_notification"] = True
                            await reconcile()
                            assert self.last_request_id == event["request_id"], "submission mismatch"
                        elif event.get("type") == "result" and self.last_request_id is None:
                            await reconcile()
                        if self.last_request_id and event.get("type") in {"result", "submission"}:
                            saved = await self.manager.db.read_session_result(session.id, self.last_request_id)
                            matching = [item for item in self.last_events if item.get("type") == "result"
                                        and item.get("terminal") is True and item.get("request_id") == saved.request_id]
                            assert len(matching) <= 1, "duplicate terminal outcome"
                            outcome = matching[0] if matching else None
                    answer = await recorded_answer(self, receive=receive)
                await self.manager.await_session_execution(session.id)
        except BaseException as error:
            async def retire_request(original_failure=error):
                try:
                    if self.last_request_id is None:
                        await reconcile()
                    if self.last_request_id is not None:
                        await cancel_input(self, self.last_request_id)
                    else:
                        # This isolated evaluation session has no other work;
                        # its admission ACK may not have reached the WebSocket.
                        await self.manager.interrupt(session.id)
                        await self.manager.await_session_execution(session.id)
                    await retire_background(self)
                except Exception as cleanup_error:
                    self.record_cleanup_failure('request', cleanup_error)
                    original_failure.add_note('Original chat request cleanup failed; see cleanup_failures.')

            try:
                await complete_cleanup(retire_request())
            except asyncio.CancelledError:
                pass
            self.input_context['execution_failure_diagnostic'] = exception_diagnostic(error, secrets=(self.token,))
            if isinstance(error, (asyncio.CancelledError, AssertionError)):
                raise
            # A WebSocket URL contains the short-lived test-host token.
            message = str(error).replace(self.token, "<redacted>")
            raise RuntimeError(f"{type(error).__name__}: {message}") from None
        assert not any(call["operation"] in {"maintain", "organize", "publish", "revise", "restructure"} for call in self.call_trace), "a query attempted knowledge maintenance"
        return answer


@pytest.fixture
async def ordinary_chat_probe(tmp_path, monkeypatch, request):
    configured = request.config.getoption("wiki_chat_registration")
    assert configured, "--wiki-chat-registration is required before running any ordinary-chat model request"
    registration = load_registration(configured)
    root = copy_registered_sources(registration, tmp_path / 'registered-sources')
    credential_id = registration["credential_id"]
    assert isinstance(credential_id, str) and credential_id
    monkeypatch.setattr(settings, "wiki_dir", str(tmp_path / "wiki-state"))
    monkeypatch.setattr(settings, "agents_dir", str(tmp_path / "agents"))
    monkeypatch.setattr(settings, "users_root", str(tmp_path / "users"))
    monkeypatch.setattr(settings, "auth_token", secrets.token_urlsafe(32))
    monkeypatch.setattr(deps, "_user_manager", None)
    # Keep this fixture's observer handles separate from other test registries.
    monkeypatch.setattr(registry, "_stores", OrderedDict())
    monkeypatch.setattr(registry, "_retired_stores", {})
    work = tmp_path / "ordinary-work"
    work.mkdir()
    db = Database(":memory:")
    await db.initialize()
    owner, bearer = await create_account(db, extra_roots=[root, work])
    await db.save_credential(
        credential_id, "codex", "Registered evaluation home", "oauth", "",
        "2026-10-24T00:00:00+00:00", user_id=owner["id"],
    )
    manager = SessionManager()
    await manager.initialize(db)
    api, probe, failure = None, None, None
    background = None
    try:
        background = await evaluation_background(manager, monkeypatch, registration)
        # Directory-backed credential resolution reads no provider secrets here.
        # Refuse fallback to an unrelated default CLI login.
        credential = await manager.resolve_credential_by_id(credential_id, backend="codex", user_id=owner["id"])
        assert credential is not None, "selected credential home is unavailable; default-login fallback forbidden"
        monkeypatch.setattr(manager, "_resolve_credential", guarded_credential(manager, credential_id, credential.home_dir))
        agent = await AgentManager(db).create_agent(
            name="Assistant", backend="codex", system_prompt="",
            **registration['profile'], mcp_servers=["bg"] if background else [],
            user_id=owner["id"],
        )
        curator = await db.get_system_agent(owner["id"])
        registry.configure(owner["id"], root, curator["id"])
        probe = OrdinaryChatProbe(manager, agent["id"], root, work, 0, bearer, credential_id, user_id=owner["id"])
        probe.background = background
        extra = [bg_tasks.router] if background else []
        api = await start_callback_api(
            ws_router, sessions_router, wiki_router, *extra, websocket=True,
            middleware=lambda app: app.add_middleware(WikiDelivery, probe=probe),
            overrides={get_session_manager: lambda: manager}, exception_handlers={WikiError: _wiki_error},
            readiness_token=mint("callback-api-readiness", user_id=owner["id"]),
        )
        monkeypatch.setattr(settings, "port", api.port)
        probe.port = api.port
        probe.input_context = {
            "background": bool(background), "transport": "authenticated WS send_message", "origin": "user", "parent_session_id": None,
            "forced_wiki_mode": False, "per_question_evaluator_prompt": False,
            "persona": "empty; normal framework/shared guides still supplied",
            "agent_name": "Assistant", "session_title": "Chat",
            "configured_profile": '/'.join(registration['profile'][key] for key in ('model', 'reasoning_effort', 'service_tier')),
            "credential_id": credential_id,
            "source_manifest_sha256": registration["source_manifest_sha256"],
            "environment": "isolated owned account and bearer, registered fixed corpus; production data not used",
            "blind": False, "filesystem_isolation": "fresh cwd and memory; unrestricted process filesystem access is not a blind-test guarantee",
            "extra_cli_availability_model_probe": False,
        }
        observe_invocations(monkeypatch, probe)
        observe_model_measurements(monkeypatch, probe)
        yield probe, registration
    except BaseException as error:
        failure = error
        raise
    finally:
        async def close_resources():
            if background:
                await background.shutdown()
            await manager.drain_turns()
            await manager.drain_credential_refreshes()
            await manager.stop_all_held_processes()
            if api:
                await api.stop()
            registry.close()
            await db.close()
        try:
            await complete_cleanup(close_resources())
        except asyncio.CancelledError:
            if failure is None:
                raise
        except Exception as cleanup_error:
            if probe is not None:
                probe.record_cleanup_failure('fixture', cleanup_error)
            else:
                logger.error('Ordinary chat setup cleanup failed:\n%s', exception_diagnostic(cleanup_error, secrets=(bearer,)))
            if failure is None:
                raise
            failure.add_note('Chat fixture cleanup failed; see cleanup_failures.')


async def test_registered_natural_questions_use_ordinary_chat(ordinary_chat_probe, request):
    probe, registration = ordinary_chat_probe
    configured = request.config.getoption("knowledge_eval_output")
    assert configured, "--knowledge-eval-output must retain ordinary-chat evidence"
    output = Path(configured)
    for item in registration["questions"]:
        path = await collect_evaluation(probe, item["question"], case_id=item["id"], output=output,
                                        expected_sources=item.get("sources"))
        request.node.user_properties.append(("knowledge_evidence", str(path)))
