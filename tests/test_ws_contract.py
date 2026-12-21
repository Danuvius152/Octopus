"""Real producer samples shared with the browser decoder, outside HTTP OpenAPI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from server.applications import ApplicationManager
from server.browser_messages import event_view
from server.database import Database
from server.harness.events import HarnessEvent, SubagentUpdate
from server.models import TurnOutcome
from server.routers.agents import _publish
from server.sessions import SessionManager
from server.sessions.client_submissions import submit_client_message
from server.sessions.commands import process_command
from server.sessions.lifecycle import SessionArchiveFailed
from server.sessions.presentation import session_info
from tests.accounts import create_account
from tests.fake_run import FakeRunBase, model_run_factory

SAMPLES = Path(__file__).parents[1] / "web/src/lib/wsProducerFixtures.json"


async def test_python_producers_match_the_browser_samples(tmp_path, request, monkeypatch):
    """Exercise original constructors, with only identities/time normalized.

    Harness stdout events, original input/control receipts, full management
    rows use their own production boundaries. The Owner
    structured outcome additionally has the independent recordingReplay check.
    """
    db = Database(":memory:")
    await db.initialize()
    user, _ = await create_account(db, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(db)
    agent = await db.get_system_agent(user["id"])
    session = await manager.create_session(agent["id"], "Contract session", str(tmp_path), backend="codex")
    samples = {}
    release = asyncio.Event()
    paused_projection = asyncio.Event()

    async def capture(event):
        if event["type"] in {"status", "dispatch_state"}:
            if event.get("session_id") != session.id or paused_projection.is_set():
                return
            frame = event_view(event)
            view = frame.get("dispatch_state", frame)
            if view.get("input_action") != "paused" or view.get("active_request_id") is not None:
                return
            if frame["type"] == "status" and frame["status"] != "idle":
                return
            samples[frame["type"]] = frame
            if "status" in samples and "dispatch_state" in samples:
                status = samples["status"]
                dispatch = samples["dispatch_state"]["dispatch_state"]
                if status["revision"] == dispatch["revision"]:
                    paused_projection.set()
            return
        samples[event["type"]] = event

    manager.on_broadcast("ws-contract", capture)
    apps = ApplicationManager()
    apps.bind(manager, db)
    try:
        for event in (
            HarnessEvent(type="text_delta", content="Streaming text"),
            HarnessEvent(type="text", content="Complete text"),
            HarnessEvent(type="tool_use", tool_name="read_file", tool_input={"path": "README.md"}, tool_use_id="tool"),
            HarnessEvent(type="tool_result", tool_use_id="tool", content="File text"),
            HarnessEvent(type="subagent", subagent=SubagentUpdate(task_id="child", name="Helper")),
            HarnessEvent(type="question_request", tool_use_id="question", tool_input={"questions": [{"question": "Directory?"}]}),
            HarnessEvent(type="result", session_id="native-thread", content="Legacy result"),
        ):
            frame = manager._event_to_ws_message(session.id, event)
            assert frame is not None
            samples[frame["type"]] = frame

        # Stop on the original public pre-execution notification, before any
        # provider preparation. The real ledger and Owner construct the reply.
        paused = asyncio.Event()

        async def stop_before_execution(event):
            if event.get("type") == "dequeued" and event.get("session_id") == session.id:
                snapshot = event["dispatch_state"]
                samples["command_receipt"] = await process_command(manager, {
                    "type": "interrupt", "session_id": session.id, "client_command_id": "command",
                    "request_id": event["request_id"], "attempt_id": None, "generation": snapshot["generation"],
                    "stop_target": snapshot["stop_target"],
                }, user["id"])
                paused.set()

        manager.on_broadcast("pause-contract-input", stop_before_execution)
        response = await submit_client_message(manager, session.id, "Retained original input", [], "submission",
                                               wiki_mode=None, expected_backend=session.backend)
        await asyncio.wait_for(paused.wait(), 3)
        await manager.await_session_execution(session.id, timeout=3)
        await asyncio.wait_for(paused_projection.wait(), 3)
        status = samples["status"]
        dispatch = samples["dispatch_state"]["dispatch_state"]
        assert status["generation"] == dispatch["generation"]
        assert status["revision"] == dispatch["revision"]
        assert status["input_action"] == dispatch["input_action"] == "paused"
        assert dispatch["paused"] and not status["can_steer"]
        assert all("_dispatch_observation" not in samples[key] for key in ("status", "dispatch_state"))
        manager.remove_broadcast("pause-contract-input")
        samples["submission"] = {"type": "submission", **response}
        assert samples["command_receipt"]["accepted"] is True

        await manager.update_session_configuration(session.id, {"expected_backend": session.backend, "expected_configuration_version": session.configuration_version, "model": "context-model"}, user["id"])

        await _publish(manager, "agent_updated", agent)
        await db.save_application(app_id="application", name="Contract application", app_dir=str(tmp_path),
                                  agent_id=agent["id"], user_id=user["id"], created_at="now", updated_at="now")
        await apps._broadcast_application("application_updated", await db.get_application("application"))

        # This is the actual restore constructor, including its SessionInfo.
        await manager.archive_session(session.id, replace=False)
        await manager.unarchive_session(session.id, user["id"])
        session = manager.sessions[session.id]
        assert samples["session_unarchived"]["session"] == session_info(session, has_inputs=True).model_dump()
        class DiagnosticRun(FakeRunBase):
            async def _start(self, *args, **kwargs):
                self.alive = True

            async def _stream(self):
                yield HarnessEvent(type="error", error_code="backend_diagnostic", content="Original provider diagnostic")
                yield HarnessEvent(type="result")

            def is_alive(self):
                return self.alive

            async def _stop_process(self):
                self.alive = False

        # Restoring now establishes the real Owner before exposing live state.
        # Produce its diagnostic through execution, rather than writing beside it.
        monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: DiagnosticRun()))
        diagnostic = await manager.start_message(session.id, "Observe provider diagnostic", source="human")
        await asyncio.wait_for(diagnostic.wait(), 3)
        await manager.await_session_execution(session.id, timeout=3)
        assert samples["recovery"]["code"] == "backend_diagnostic"

        # A real competing terminal row exercises the Owner's failure producer.
        # Only the model transport is simulated; admission, SQLite conflict,
        # notification and retirement remain the production path.
        entered = asyncio.Event()

        class ConflictRun(FakeRunBase):
            async def _start(self, *args, **kwargs):
                self.alive = True
                entered.set()

            async def _stream(self):
                await release.wait()
                yield HarnessEvent(type="result")

            def is_alive(self):
                return self.alive

            async def _stop_process(self):
                self.alive = False
                release.set()

        monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: ConflictRun()))
        receipt = await manager.start_message(session.id, "Conflicting original outcome", request_id="conflict-request")
        await asyncio.wait_for(entered.wait(), 3)
        _, next_seq, _ = await db.message_sequence_state(session.id)
        await db.record_terminal(request_id=receipt.request_id, session_id=session.id, seq=next_seq,
                                 role="system", type="result", is_error=True, created_at="now",
                                 content=TurnOutcome(request_id=receipt.request_id, status="failed").model_dump())
        release.set()
        completion = await asyncio.wait_for(receipt.wait(), 3)
        assert completion.state == "recording_failed"
        await manager.await_session_execution(session.id, timeout=3)
        assert "dispatch_state" not in samples["recording_failed"]

        legacy_archive = samples["session_archived"]
        archive_source = await manager.create_session(agent["id"], "Partial archive", str(tmp_path), backend="codex")

        async def refuse_schedule_rebinding(_old, _new):
            raise ValueError("Schedule rebinding storage refused")

        with monkeypatch.context() as archive_patch:
            archive_patch.setattr(db, "repoint_schedules_origin", refuse_schedule_rebinding)
            with pytest.raises(SessionArchiveFailed) as failure:
                await manager.archive_session(archive_source.id)
        partial_archive = samples["session_archived"]
        assert partial_archive["archive_result"] == failure.value.result.model_dump()
        assert partial_archive["new_session_id"] in manager.sessions
        samples["session_archived_partial"] = partial_archive
        samples["session_archived"] = legacy_archive

        replacements = {session.id: "session", agent["id"]: "agent", user["id"]: "owner", str(tmp_path): "/work",
                        archive_source.id: "archive-source", partial_archive["new_session_id"]: "archive-successor"}

        def stable(value, key=""):
            if key == "duration_ms" and isinstance(value, (int, float)):
                return 1
            if isinstance(value, dict):
                return {name: stable(item, name) for name, item in value.items()}
            if isinstance(value, list):
                return [stable(item, key) for item in value]
            if isinstance(value, str):
                if value and key in {"created_at", "updated_at", "completed_at", "started_at", "injected_at", "observed_at"}:
                    return "2026-01-01T00:00:00+00:00"
                if value and key in {"generation", "request_id", "active_request_id", "execution_owner_request_id", "work_id", "attempt_id"}:
                    return {"generation": "service", "work_id": "work", "attempt_id": "attempt"}.get(key, "request")
                return replacements.get(value, value)
            return value

        actual = stable(samples)
        # The previous diagnostic can retire in one or several Owner passes.
        # Preserve the ordering and identity of this request's three revisions.
        queued = actual["queued"]["dispatch_state"]
        dequeued = actual["dequeued"]["dispatch_state"]
        started = actual["attempt_started"]["dispatch_order"]
        assert queued["revision"] < dequeued["revision"] < started["revision"]
        assert dequeued["stop_target"]["revision"] == dequeued["revision"]
        queued["revision"], dequeued["revision"], started["revision"] = 1, 2, 3
        dequeued["stop_target"]["revision"] = 2
        if request.config.getoption("--update-ws-fixtures"):
            SAMPLES.write_text(json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        assert actual == json.loads(SAMPLES.read_text())
    finally:
        release.set()
        apps.shutdown()
        await db.close()
