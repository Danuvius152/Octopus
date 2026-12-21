"""Correlate controls with a specific execution target and receipt."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..acp_form import validate_form_answer_numbers
from ..question_resolution import UNKNOWN_SOURCE, AnswerSource, QuestionAnswerInvalid
from .owner_questions import AnswerQuestion, SnoozeQuestion

if TYPE_CHECKING:
    from . import SessionManager
    from .base import Session


@dataclass(frozen=True)
class CorrelatedControl:
    data: dict[str, Any]
    user_id: str | None
    source: AnswerSource = AnswerSource()


def command_digest(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def process_command(manager: SessionManager, data: dict[str, Any], user_id: str | None, *,
                          source: AnswerSource = UNKNOWN_SOURCE, wire: str | None = None) -> dict[str, Any]:
    sid = data.get("session_id")
    session = manager.get_session(sid) if isinstance(sid, str) else None
    refused = {"type": "command_receipt", "client_command_id": data.get("client_command_id"),
               "session_id": sid, "operation": data.get("type"), "accepted": False}
    if session is None or session.user_id != user_id:
        return {**refused, "code": "not_found", "message": "Session not found"}
    answers = data.get("answers")
    if (wire is not None and data.get("type") == "answer_question" and isinstance(answers, dict)
            and answers.get("kind") == "acp_form" and answers.get("action") == "accept"):
        try:
            validate_form_answer_numbers(wire)
        except QuestionAnswerInvalid as error:
            return {**refused, "code": "invalid_command", "message": str(error)}
    return await manager._session_owner(session).call_runtime(CorrelatedControl(dict(data), user_id, source))


def current_interrupt(manager: SessionManager, session: Session, data: dict[str, Any], user_id: str | None) -> bool:
    """Validate the captured Stop target without awaiting its storage/publication."""
    identifier = data.get("client_command_id")
    if (data.get("type") != "interrupt" or data.get("session_id") != session.id or session.user_id != user_id
            or not isinstance(identifier, str) or not identifier or len(identifier) > 128
            or identifier in session._command_receipts or "request_id" not in data or "attempt_id" not in data):
        return False
    owner = manager._session_owners.get(id(session))
    if owner is None or manager.get_session(session.id) is not session or owner.control_conflicts(data):
        return False
    snapshot = session._dispatch_projection or {}
    target = snapshot.get("stop_target")
    if (not target or data.get("generation") != snapshot["generation"]
            or data["request_id"] != target["request_id"] or data["attempt_id"] != target["attempt_id"]
            or not owner.runtime.stop_current()):
        return False
    if "stop_target" not in data:
        if target["kind"] != "request":
            return False
        # A retry can repeat the initial (request, null) pair. Legacy clicks
        # in that interval need a snapshot from this appearance of the target.
        execution = owner.runtime.current
        if target["attempt_id"] is None and execution and execution.attempt:
            revision = data.get("revision")
            return type(revision) is int and target["revision"] <= revision <= snapshot["revision"]
        return True
    supplied = data["stop_target"]
    return isinstance(supplied, dict) and type(supplied.get("revision")) is int and supplied == target


async def _process_owned_command(manager: SessionManager, session: Session, data: dict[str, Any], user_id: str | None,
                                 source: AnswerSource = UNKNOWN_SOURCE, *,
                                 interrupt: Callable[[], Awaitable[bool]] | None = None) -> dict[str, Any]:
    command_id, sid, operation = data.get("client_command_id"), data.get("session_id"), data.get("type")
    response = {"type": "command_receipt", "client_command_id": command_id, "session_id": sid, "operation": operation, "accepted": False}
    if not isinstance(command_id, str) or not command_id or len(command_id) > 128 or not isinstance(sid, str):
        return {**response, "code": "invalid_command", "message": "Invalid command identity"}
    current = manager.get_session(sid)
    if current is None or current.user_id != user_id:
        return {**response, "code": "not_found", "message": "Session not found"}
    session = current
    digest = command_digest(data)
    previous = session._command_receipts.get(command_id)
    if previous:
        return previous[1] if previous[0] == digest else {**response, "code": "command_conflict", "message": "Command identity was reused for a different operation"}
    owner = manager._session_owners.get(id(session))
    if owner is not None and owner.control_conflicts(data):
        return {**response, "code": "command_conflict", "message": "Command identity is owned by a different in-flight operation"}
    stale = {**response, "code": "stale_command", "message": "The execution target changed. Refresh this conversation before trying again."}
    if operation not in ("interrupt", "answer_question", "snooze_question", "cancel_compact"):
        result = {**response, "code": "invalid_command", "message": "Unsupported command"}
    elif operation == "cancel_compact":
        from .owner_runtime import CancelRequest

        request_id = data.get("request_id")
        if (not isinstance(request_id, str) or not request_id
                or data.get("generation") != manager.dispatch_snapshot(sid)["generation"]):
            result = stale
        else:
            runtime = manager._session_owners[id(session)].runtime
            execution = runtime.current
            if (execution is not None and execution.request.request_id == request_id
                    and execution.request.operation == "compact"):
                result = {**response, "code": "already_started", "message": "Compaction already started. Use Stop to interrupt it."}
            else:
                cancelled, _ = await runtime.handle(CancelRequest(request_id, pending_only=True))
                result = {**response, "accepted": True} if cancelled else stale
    elif (manager.get_session(sid) is not session or "request_id" not in data or "attempt_id" not in data
          or "generation" in data and data["generation"] != manager.dispatch_snapshot(sid)["generation"]):
        result = stale
    elif operation == "interrupt":
        if interrupt is None:
            result = stale
        else:
            from .. import monitor
            monitor.record(monitor.Event(kind="turn_interrupt", session_id=sid))
            await interrupt()
            result = {**response, "accepted": True}
    else:
        question_id = data.get("question_id")
        pending = session._questions.get(question_id) if isinstance(question_id, str) else None
        if pending is not None and pending.state != "pending":
            pending = None
        answers = data.get("answers")
        if pending is None or data["request_id"] != pending.request_id or data["attempt_id"] != pending.attempt_id:
            result = stale
        else:
            try:
                question_command = (SnoozeQuestion(pending.question_id, source) if operation == "snooze_question" else
                                    AnswerQuestion(pending.question_id, answers, source, command_id))
                ok = await manager._session_owners[id(session)].questions.handle(question_command)
            except QuestionAnswerInvalid as error:
                result = {**response, "code": "invalid_command", "message": str(error)}
            else:
                result = {**response, "accepted": True} if ok else stale
    session._command_receipts[command_id] = (digest, result)
    while len(session._command_receipts) > 256:
        session._command_receipts.pop(next(iter(session._command_receipts)))
    return result
