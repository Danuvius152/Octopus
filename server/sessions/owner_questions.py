"""Concrete question commands, handled only by their original Session owner."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from ..acp_form import AcpFormAccept, AcpFormAnswer, AcpFormInfo, validate_form_answer
from ..config import settings
from ..harness import HarnessRun
from ..harness.events import AcpFormQuestionRef, HarnessEvent, NativeQuestionRef
from ..mcp_identity import McpScope, require_live_scope, session_tool_is_current
from ..models import MessageContent, MessageRole
from ..question_resolution import (
    SYSTEM_SOURCE,
    AnswerSource,
    format_answers,
    question_close_text,
    structured_answers,
    validate_answers,
)
from ..unicode_text import display_identifier, display_json
from .base import PendingQuestion
from .mcp_questions import McpQuestionCall
from .publication import Publication
from .runtime_types import AttemptClock, SessionMailboxFull
from .submission import SubmissionReceipt

if TYPE_CHECKING:
    from .owner import SessionOwner

_MAX_NATIVE_QUESTIONS = 64


class QuestionClosedError(ValueError):
    """A long-poll targets a question that no longer accepts an answer."""


@dataclass(frozen=True)
class CreateQuestion:
    questions: list[dict[str, Any]]
    attempt_id: str | None = None
    scope: McpScope | None = None
    call_id: str | None = None


@dataclass(frozen=True)
class RegisterNativeQuestion:
    question_id: str
    attempt_id: str
    questions: list[dict[str, Any]]
    backend: HarnessRun | None = None
    event: HarnessEvent | None = None


@dataclass(frozen=True)
class AnswerQuestion:
    question_id: str
    answers: object  # OwnerQuestions validates the raw answer before using it.
    source: AnswerSource = AnswerSource()
    client_command_id: str | None = None


@dataclass(frozen=True)
class SnoozeQuestion:
    question_id: str
    source: AnswerSource


@dataclass(frozen=True)
class CloseQuestion:
    question_id: str
    reason: str
    source: AnswerSource = SYSTEM_SOURCE


@dataclass(frozen=True)
class CaptureQuestion:
    question_id: str


@dataclass(frozen=True)
class AttachQuestionParent:
    question_id: str
    parent_session_id: str
    receipt: SubmissionReceipt


@dataclass(frozen=True)
class BeginQuestionAttempt:
    attempt_id: str
    clock: AttemptClock


@dataclass(frozen=True)
class EndQuestionAttempt:
    attempt_id: str | None
    reason: str
    captured: tuple[PendingQuestion, ...]


@dataclass(frozen=True)
class CloseSessionQuestions:
    reason: str
    captured: tuple[PendingQuestion, ...]


QuestionCommand = (CreateQuestion | RegisterNativeQuestion | AnswerQuestion | CloseQuestion | CaptureQuestion
                   | SnoozeQuestion | AttachQuestionParent | BeginQuestionAttempt | EndQuestionAttempt | CloseSessionQuestions)
QuestionResult = bool | PendingQuestion | None


def question_command_bytes(command: QuestionCommand) -> int:
    """Account captured input, rather than stringify referenced live records."""
    if isinstance(command, (CreateQuestion, RegisterNativeQuestion)):
        payload: object = command.questions
    elif isinstance(command, AnswerQuestion):
        payload = (command.question_id, command.answers, command.source.details(), command.client_command_id)
    elif isinstance(command, CloseQuestion):
        payload = (command.question_id, command.reason, command.source.details())
    elif isinstance(command, CaptureQuestion):
        payload = command.question_id
    elif isinstance(command, SnoozeQuestion):
        payload = (command.question_id, command.source.details())
    elif isinstance(command, AttachQuestionParent):
        payload = (command.question_id, command.parent_session_id, command.receipt.request_id)
    elif isinstance(command, BeginQuestionAttempt):
        payload = command.attempt_id
    else:
        # End/close transport references to the original records, whose
        # bodies are already owned by the Session, not another form copy.
        return len(command.captured) * 8 + len(command.reason.encode("utf-8"))
    return len(json.dumps(payload, ensure_ascii=True).encode("ascii"))


@dataclass
class QuestionNotification:
    """One of the question's bounded, ordered notification slots."""

    event: dict[str, Any]
    order: int
    backend: HarnessRun | None
    publication: Publication | None = None

    @property
    def completed(self) -> bool:
        return self.publication is not None and (
            self.publication.delivered or self.publication.error is not None
        )


@dataclass(frozen=True)
class QuestionPublished:
    record: PendingQuestion
    notification: QuestionNotification

    @property
    def backend(self) -> HarnessRun | None:
        return self.notification.backend


class OwnerQuestions:
    """State transitions invoked by SessionOwner, never by timer/subscriber I/O."""

    def __init__(self, owner: SessionOwner) -> None:
        self.owner = owner
        self._notice_order = 0
        self.mcp_calls: dict[str, McpQuestionCall] = {}

    def consume_mcp_calls(self) -> None:
        """Only Owner retires registry entries after runner and waiter cleanup."""
        if asyncio.current_task() is not self.owner.task:
            raise RuntimeError("Only the original Session owner may consume MCP cleanup")
        for identifier, call in tuple(self.mcp_calls.items()):
            if not call.cleanup_complete or call.error is not None or call.task is None or not call.task.done():
                continue
            receipt = call.cleanup_receipt()
            if receipt is not None and call.attempt is not None and len(call.attempt.input_cleanup) < 8:
                call.attempt.input_cleanup.append(receipt)
            del self.mcp_calls[identifier]
            call.consumed.set()

    async def handle(self, command: QuestionCommand) -> QuestionResult:
        if isinstance(command, (CreateQuestion, RegisterNativeQuestion)):
            return await self._create(command)
        if isinstance(command, AnswerQuestion):
            pending = self.owner.session._questions.get(command.question_id)
            if pending is None or pending.state != "pending":
                return False
            if pending.form is not None and not self._account_owns_form(command.source):
                return False
            if not self._may_answer(pending, command.source):
                return False
            form_answer = validate_form_answer(pending.form, command.answers) if pending.form is not None else None
            answers = validate_answers(pending.questions, command.answers) if form_answer is None else None
            if not pending.is_current(self.owner.session._run.question_attempt_id):
                await self._close(pending, self.closure_reason(pending))
                return False
            if await self._expire(pending):
                return False
            if isinstance(form_answer, AcpFormAccept):
                content = json.dumps(form_answer.content, ensure_ascii=False)
                return await self._answer(pending, content, auto=False, source=command.source,
                                          form_answer=form_answer, client_command_id=command.client_command_id)
            if form_answer is not None:
                reason = "declined" if form_answer.action == "decline" else "user_cancelled"
                return await self._close(pending, reason, source=command.source, form_answer=form_answer,
                                         client_command_id=command.client_command_id)
            assert answers is not None
            return await self._answer(pending, format_answers(pending.questions, answers), auto=False,
                source=command.source, answers=structured_answers(pending.questions, answers),
                client_command_id=command.client_command_id)
        if isinstance(command, SnoozeQuestion):
            pending = self.owner.session._questions.get(command.question_id)
            return await self._snooze(pending, command.source) if pending is not None else False
        if isinstance(command, CloseQuestion):
            pending = self.owner.session._questions.get(command.question_id)
            if (pending is not None and pending.form is not None
                    and command.source.kind != "system" and not self._account_owns_form(command.source)):
                return False
            return await self._close(pending, command.reason, source=command.source) if pending is not None else False
        if isinstance(command, AttachQuestionParent):
            pending = self.owner.session._questions.get(command.question_id)
            if (pending is None or pending.state != "pending" or pending.answer_target != "parent"
                    or command.parent_session_id != self.owner.session.parent_session_id or not command.receipt.accepted):
                return False
            if pending.parent_receipt is None:
                pending.parent_receipt = command.receipt
                command.receipt._completion.add_done_callback(lambda _done: self.owner.wake())
            return pending.parent_receipt.request_id == command.receipt.request_id
        if isinstance(command, CaptureQuestion):
            pending = self.owner.session._questions.get(command.question_id)
            if pending is not None and pending.state == "pending":
                if not pending.is_current(self.owner.session._run.question_attempt_id):
                    await self._close(pending, self.closure_reason(pending))
                else:
                    await self._expire(pending)
            return pending if pending is not None and pending.state != "closed" else None
        if isinstance(command, BeginQuestionAttempt):
            session = self.owner.session
            captured = tuple(record for record in session._questions.values()
                             if record.attempt_id == session._run.question_attempt_id)
            await self._end(captured, session._run.question_attempt_id, "attempt_ended")
            session._run.question_attempt_id = command.attempt_id
            session._run.question_clock = command.clock
            return None
        if isinstance(command, EndQuestionAttempt):
            await self._end(command.captured, command.attempt_id, command.reason)
            return None
        if isinstance(command, CloseSessionQuestions):
            for pending in command.captured:
                if self._owned(pending):
                    await self._close(pending, command.reason)
                    pending.retirement_requested = True
                    self._retire_if_finished(pending)
            return None
        raise AssertionError(f"Unrecognized question command: {type(command).__name__}")

    def _owned(self, pending: PendingQuestion) -> bool:
        return self.owner.session._questions.get(pending.question_id) is pending

    def _account_owns_form(self, source: AnswerSource) -> bool:
        return source.kind == "account" and source.user_id == self.owner.session.user_id

    def closure_reason(self, pending: PendingQuestion) -> str:
        """Explain the original wait's observed end without replacing its result."""
        session, backend = self.owner.session, pending.backend
        if pending.attempt_id != session._run.question_attempt_id:
            return "attempt_ended"
        clock = session._run.question_clock
        if clock is not None and (tripped := clock.timeout):
            return "hard_cap" if tripped[0] == "overall" else "idle_timeout"
        if backend is not None and (backend.captures_retirement_output or pending.form is not None):
            if backend.native_end_reason in {"user_stop", "parent_stop"}:
                return "parent_stopped" if pending.form is not None else "interrupted"
            if backend.native_end_reason == "service_shutdown":
                return "service_shutdown"
            status = backend.native_terminal_status
            if status in {"completed", "failed", "interrupted"}:
                return {"completed": "execution_completed", "failed": "execution_failed",
                        "interrupted": "native_interrupted"}[status]
            if pending.native_ref is not None and backend.question_admission_open and not backend.question_open(pending.native_ref):
                return "native_resolved"
            if backend.native_end_reason == "parent_error":
                return "execution_failed"
        return "attempt_ended"

    async def _create(self, command: CreateQuestion | RegisterNativeQuestion) -> PendingQuestion | None:

        session, manager = self.owner.session, self.owner.manager
        call = None
        if isinstance(command, CreateQuestion) and command.call_id is not None:
            call = self.mcp_calls.get(command.call_id)
            if call is None or call.scope != command.scope:
                raise ValueError("Original MCP question call is unavailable")
            if call.cancelled:
                return None
        if manager.sessions.get(session.id) is not session:
            return None
        if manager._admission_closed or session._admission_closed:
            raise ValueError("Session admission is closed")
        if isinstance(command, CreateQuestion) and command.scope is not None:
            require_live_scope(command.scope, session.id)
            if (command.scope.user_id != session.user_id or session._run.settlement is None
                    or command.scope.work_id != session._run.settlement.work_id
                    or session._run.question_attempt_id is None):
                raise ValueError("Model run is no longer active")
        native_event = command.event if isinstance(command, RegisterNativeQuestion) else None
        native_ref = native_event.native_question if native_event is not None else None
        event_input = (native_event.tool_input or {}) if native_event is not None else {}
        form = AcpFormInfo.model_validate(event_input["form"]) if isinstance(native_ref, AcpFormQuestionRef) else None
        if command.attempt_id is not None and command.attempt_id != session._run.question_attempt_id and native_ref is None:
            return None
        if native_ref is not None:
            retained = [record for record in session._questions.values() if record.native_ref is not None]
            payload = sum(len(json.dumps([record.questions, record.form.model_dump() if record.form else None,
                                         record.answer], ensure_ascii=True).encode()) for record in retained)
            incoming = len(json.dumps(event_input or command.questions, ensure_ascii=True).encode())
            if len(retained) >= _MAX_NATIVE_QUESTIONS or payload + incoming > 1024 * 1024:
                assert isinstance(command, RegisterNativeQuestion) and command.backend is not None
                command.backend.fail_stream("native_question_overflow", "Retained native questions exceeded capacity")
                return None
        question_id = command.question_id if isinstance(command, RegisterNativeQuestion) else uuid.uuid4().hex[:16]
        if (existing := session._questions.get(question_id)) is not None:
            return existing
        timeout = settings.ask_user_question_timeout_seconds
        context = session._run.knowledge_context
        interaction_policy = context.interaction_policy if context is not None else None
        wait_mode: Literal["blocking", "optional", "mcp"] = (
            "blocking" if native_ref is not None and native_ref.blocking else "optional" if native_ref else "mcp")
        if form is not None:
            timeout = timeout if "ask_user_question_timeout_seconds" in settings.model_fields_set else 0
        elif interaction_policy == "human" and wait_mode == "blocking":
            timeout = 0
        elif interaction_policy == "human" and wait_mode == "optional":
            timeout = 120
        answer_target = session.question_target
        if interaction_policy == "unattended":
            if form is not None:
                answer_target = "none"
            timeout = 0
        pending = PendingQuestion(
            question_id=question_id, questions=command.questions,
            deadline=(datetime.now(UTC) + timedelta(seconds=timeout)).isoformat() if timeout > 0 else None,
            expires_at=time.monotonic() + timeout if timeout > 0 else None,
            request_id=native_ref.request_id if native_ref else session._run.settlement.request_id if session._run.settlement else None,
            attempt_id=native_ref.attempt_id if native_ref else session._run.question_attempt_id,
            work_id=session._run.settlement.work_id if session._run.settlement else None,
            backend=command.backend if isinstance(command, RegisterNativeQuestion) and command.backend is not None else
                session._run.backend,
            native_ref=native_ref, form=form,
            interaction_policy=interaction_policy, wait_mode=wait_mode,
            snoozed=False if interaction_policy == "human" and wait_mode == "optional" else None,
            answer_target=answer_target,
        )
        details: dict[str, Any] = {
            "questions": pending.questions, "deadline": pending.deadline,
            "request_id": pending.request_id, "attempt_id": pending.attempt_id, "work_id": pending.work_id,
            "interaction_policy": pending.interaction_policy, "wait_mode": pending.wait_mode,
            "snoozed": pending.snoozed,
            "answer_target": pending.answer_target,
        }
        if isinstance(native_ref, AcpFormQuestionRef):
            assert form is not None
            details["form"] = form.model_dump(mode="json")
            details["native_question"] = {**event_input["native_question"], "request_id": native_ref.request_id,
                                           "attempt_id": native_ref.attempt_id}
        elif native_ref is not None:
            details["native_question"] = display_json(asdict(native_ref))
            details["native_question"]["question_ids"] = tuple(display_identifier(key) for key in native_ref.question_ids)
        if call is not None:
            details["mcp_call"] = {"scope": asdict(call.scope), **call.identity}
        event = {"type": "question_request", "session_id": session.id, "question_id": question_id, **details}
        if (isinstance(command, CreateQuestion)
                and (self.has_waiting_notifications or not self.owner.publisher.can_offer(event))):
            raise SessionMailboxFull("Session notification capacity is full; retry this question later")
        session._questions[question_id] = pending
        pending.waiters_released.set()
        if call is not None:
            call.pending = pending
        clock = session._run.question_clock
        if (clock is not None and pending.answer_target == "human" and pending.wait_mode != "optional"
                and pending.is_current(session._run.question_attempt_id) and clock.pause(question_id)):
            self.owner.runtime.clear_idle_warning(pending.attempt_id)
        if isinstance(command, CreateQuestion) or pending.native_ref is not None:
            message = MessageContent(role=MessageRole.assistant, type="question_request",
                                     tool_name="AskUserQuestion", tool_use_id=question_id, tool_input=details)
            await self._persist(pending, message, event, kind="request")
        if pending.expires_at is not None:
            pending.timer = asyncio.create_task(
                asyncio.sleep(max(0.0, pending.expires_at - time.monotonic())),
                name=f"question-deadline-{session.id}-{question_id}",
            )
            # The task owns only time. Its original record remains the fact;
            # the callback neither mutates it nor starts an enqueue task.
            pending.timer.add_done_callback(lambda _done: self.owner.wake())
        if (pending.backend is not None and (pending.backend.captures_retirement_output or pending.form is not None)
                and not pending.is_current(session._run.question_attempt_id)):
            await self._close(pending, self.closure_reason(pending))
        elif pending.answer_target == "none":
            await self._close(pending, "needs_input")
        return pending

    async def _persist(
        self, pending: PendingQuestion, message: MessageContent, event: dict[str, Any], *,
        kind: Literal["request", "snooze", "resolution"] = "resolution",
    ) -> None:
        manager, session = self.owner.manager, self.owner.session
        try:
            seq = await manager._persist_message(session, message)
        except ValueError as error:
            # A recording failure after claim is not a rejected answer. Let
            # the established Owner failure/cleanup boundary contain it.
            raise RuntimeError("Question recording failed") from error
        manager._tag_persisted(event, seq, message)
        if kind == "request":
            pending.message_seq = seq
            event["message_seq"] = seq
        self._notice_order += 1
        notice = QuestionNotification(event, self._notice_order, pending.backend or session._run.backend)
        if kind == "request":
            pending.request_publication = notice
        elif kind == "snooze":
            pending.snooze_publication = notice
        else:
            pending.publication = notice
        self.flush_notifications()

    async def _snooze(self, pending: PendingQuestion, source: AnswerSource) -> bool:
        session = self.owner.session
        if (not self._owned(pending) or pending.state != "pending" or pending.interaction_policy != "human"
                or pending.wait_mode != "optional" or source.kind != "account" or source.user_id != session.user_id):
            return False
        if not pending.is_current(session._run.question_attempt_id):
            await self._close(pending, self.closure_reason(pending))
            return False
        if await self._expire(pending):
            return False
        if pending.snoozed:
            return True
        # One original interaction claim removes the effective deadline as
        # well as its wakeup, so all reads and later answers see the same fact.
        pending.snoozed = True
        pending.deadline = None
        pending.expires_at = None
        timer, pending.timer = pending.timer, None
        if timer is not None and not timer.done():
            timer.cancel()
        clock = session._run.question_clock
        if clock is not None and clock.pause(pending.question_id):
            self.owner.runtime.clear_idle_warning(pending.attempt_id)
        details = {"request_id": pending.request_id, "attempt_id": pending.attempt_id,
                   "deadline": None, "snoozed": True, "interaction_policy": pending.interaction_policy,
                   "wait_mode": pending.wait_mode}
        message = MessageContent(role=MessageRole.system, type="question_snoozed", tool_use_id=pending.question_id,
            content="Automatic question expiry paused while you answer.", tool_input=details)
        event = {"type": "question_snoozed", "session_id": session.id, "question_id": pending.question_id,
                 "questions": pending.questions, **details}
        await self._persist(pending, message, event, kind="snooze")
        return True

    async def _end(self, captured: tuple[PendingQuestion, ...], attempt_id: str | None, reason: str) -> None:
        session = self.owner.session
        if session._run.question_attempt_id == attempt_id:
            session._run.question_attempt_id = None
            # A stopped reader can still commit its finite tail. Retain its
            # identity and offsets only until that reader finishes.
            session._run.root_text.prefix.clear()
            session._run.question_clock = None
            if session._dispatch_projection and "activity" in session._dispatch_projection:
                self.owner.manager._dispatch_event(session, observation="activity")
        for pending in captured:
            if self._owned(pending):
                self._retain_prefix(pending)
                await self._close(pending, reason)
                self._retain_prefix(pending)
                pending.retirement_requested = True
                self._retire_if_finished(pending)

    def _claim(self, pending: PendingQuestion, state: str) -> bool:
        if not self._owned(pending) or pending.state != "pending":
            return False
        assert state in {"answered", "closed"}
        pending.state = "answered" if state == "answered" else "closed"
        timer, pending.timer = pending.timer, None
        if timer is not None and not timer.done():
            timer.cancel()
        session = self.owner.session
        clock = session._run.question_clock
        if clock is not None and pending.attempt_id == session._run.question_attempt_id:
            clock.resume(pending.question_id)
        return True

    def _resolution(self, pending: PendingQuestion, disposition: str, source: AnswerSource,
                    *, answers: list[dict[str, Any]] | None = None, form_answer: AcpFormAnswer | None = None,
                    client_command_id: str | None = None) -> dict[str, Any]:
        resolution: dict[str, Any] = {"version": 1, "question_id": pending.question_id, "request_id": pending.request_id,
                "attempt_id": pending.attempt_id, "work_id": pending.work_id,
                "disposition": disposition, "source": source.details(), "answers": answers}
        if form_answer is not None:
            resolution["form_answer"] = form_answer.model_dump(mode="json")
        if client_command_id is not None:
            resolution["client_command_id"] = client_command_id
        return resolution

    async def _answer(self, pending: PendingQuestion, answer: str, *, auto: bool,
                      source: AnswerSource = SYSTEM_SOURCE, answers: list[dict[str, Any]] | None = None,
                      client_command_id: str | None = None, form_answer: AcpFormAccept | None = None) -> bool:
        if pending.native_ref is not None:
            assert pending.backend is not None
            retained = sum(len(json.dumps([record.questions, record.answer], ensure_ascii=True).encode())
                           for record in self.owner.session._questions.values() if record.native_ref is not None)
            if retained + len(json.dumps(answer, ensure_ascii=True).encode()) > 1024 * 1024:
                pending.backend.fail_stream("native_question_overflow", "Retained native answers exceeded capacity")
                await self._close(pending, "response_overflow")
                return False
        if not self._claim(pending, "answered"):
            return False
        message = MessageContent(role=MessageRole.user, type="question_answer",
            tool_use_id=pending.question_id, content=answer,
            tool_input={"question_resolution": self._resolution(pending, "expired" if auto else "answered", source,
                answers=answers, form_answer=form_answer, client_command_id=client_command_id)})
        event: dict[str, Any] = {
            "type": "question_answer", "session_id": self.owner.session.id,
            "question_id": pending.question_id, "content": answer, "tool_input": message.tool_input,
        }
        if auto:
            event["auto"] = True
        await self._persist(pending, message, event)
        if isinstance(pending.native_ref, AcpFormQuestionRef):
            assert pending.backend is not None and form_answer is not None
            pending.backend.reply_form_question(pending.native_ref, {"action": form_answer.action, "content": form_answer.content})
        elif isinstance(pending.native_ref, NativeQuestionRef):
            assert pending.backend is not None
            # A system expiry records an empty answer list, while the native
            # adapter's unanswered response is None (wire answers={}).
            pending.backend.reply_question(pending.native_ref, None if auto else answers)
        pending.answer = answer
        pending.resolution = message.tool_input["question_resolution"] if message.tool_input else None
        pending.ready.set()
        return True

    def _may_answer(self, pending: PendingQuestion, source: AnswerSource) -> bool:
        child = self.owner.session
        if source.delegation_id is not None and (
            source.delegation_id != child.id or source.delegation_work_id != pending.work_id
            or source.parent_session_id != child.parent_session_id
        ):
            return False
        if source.kind == "agent" and source.delegation_id is not None:
            parent = self.owner.manager.get_session(source.session_id, source.user_id) if source.session_id else None
            if parent is None or parent.id != child.parent_session_id:
                return False
            scope = McpScope(parent.id, user_id=source.user_id, run_lease_id=source.run_lease_id, work_id=source.work_id)
            if not session_tool_is_current(scope, "ask_agent", "answer"):
                return False
            if pending.answer_target == "parent":
                request = parent._run.request
                return (request is not None and request.operation == "message"
                        and request.work_id == source.work_id
                        and request.question_session_id == child.id and request.question_id == pending.question_id
                        and (pending.parent_receipt is None or pending.parent_receipt.request_id == request.request_id))
        return pending.answer_target == "human"

    async def _close(self, pending: PendingQuestion, reason: str, *, source: AnswerSource = SYSTEM_SOURCE,
                     form_answer: AcpFormAnswer | None = None, client_command_id: str | None = None) -> bool:
        if not self._claim(pending, "closed"):
            return False
        if pending.form is not None and reason == "interrupted":
            reason = "parent_stopped"
        human = question_close_text(reason)
        if reason == "needs_input":
            human = ("This unattended work needs a user decision. No answer or new authorization was received. "
                     "Report the completed work and missing decision, stop dependent steps, and continue only independent authorized work. "
                     "The user can explicitly continue with a new input; do not reopen or replay this request.")
            question_text = (pending.form.message if pending.form is not None else
                             "\n".join(str(question.get("question", "")) for question in pending.questions))
            human += "\n\nMissing decision:\n" + question_text
        message = MessageContent(role=MessageRole.system, type="question_closed", content=human,
            tool_use_id=pending.question_id, tool_input={"reason": reason,
                "question_resolution": self._resolution(pending, "closed", source, form_answer=form_answer,
                                                        client_command_id=client_command_id)})
        event = {
            "type": "question_closed", "session_id": self.owner.session.id,
            "question_id": pending.question_id, "message": human, "reason": reason, "tool_input": message.tool_input,
        }
        await self._persist(pending, message, event)
        if isinstance(pending.native_ref, AcpFormQuestionRef):
            assert pending.backend is not None
            pending.backend.reply_form_question(pending.native_ref, {"action": form_answer.action if form_answer else "cancel"},
                                                reason=reason)
        elif isinstance(pending.native_ref, NativeQuestionRef):
            assert pending.backend is not None
            pending.backend.reply_question(pending.native_ref, None)
        pending.answer = human
        pending.resolution = message.tool_input["question_resolution"] if message.tool_input else None
        pending.ready.set()
        pending.retirement_requested = True
        self._retire_if_finished(pending)
        return True

    async def _expire(self, pending: PendingQuestion) -> bool:
        if (pending.state != "pending" or pending.expires_at is None
                or time.monotonic() < pending.expires_at):
            return False
        if not pending.is_current(self.owner.session._run.question_attempt_id):
            return await self._close(pending, self.closure_reason(pending))
        if pending.form is not None:
            return await self._close(pending, "expired")
        return await self._answer(pending, self.owner.manager.AUTO_ANSWER_TEXT, auto=True,
            answers=[] if pending.interaction_policy == "human" and pending.wait_mode == "optional" else None)

    async def deadlines(self) -> None:
        backend = self.owner.session._run.backend
        execution = self.owner.runtime.current
        if backend is None and execution is not None and execution.attempt is not None:
            backend = execution.attempt.backend
        if backend is not None:
            event = backend.take_question()
            if event is not None:
                assert event.native_question is not None
                event.tool_input = display_json(event.tool_input)
                await self._create(RegisterNativeQuestion(event.tool_use_id or "", event.native_question.attempt_id,
                    (event.tool_input or {})["questions"], backend, event))
                self.owner.wake()
        for pending in tuple(self.owner.session._questions.values()):
            if (pending.backend is not None and (pending.backend.captures_retirement_output or pending.form is not None)
                    and pending.state == "pending" and not pending.is_current(self.owner.session._run.question_attempt_id)):
                await self._close(pending, self.closure_reason(pending))
                self.owner.wake()
                return
        for pending in tuple(self.owner.session._questions.values()):
            if (pending.state == "pending" and pending.answer_target == "parent"
                    and pending.request_publication is None
                    and (pending.parent_receipt is None or pending.parent_receipt._completion.done())):
                await self._close(pending, "needs_input")
                self.owner.wake()
                return
            timer = pending.timer
            if timer is not None and timer.done() and not timer.cancelled():
                pending.timer = None
                await self._expire(pending)
                # Each real timer keeps its own fact. Process one before
                # giving queued controls their next turn, rather than make
                # a simultaneous deadline batch delay Interrupt/Close.
                self.owner.wake()
                return

    @property
    def has_waiting_notifications(self) -> bool:
        return any(notice is not None and notice.publication is None
                   for pending in self.owner.session._questions.values()
                   for notice in pending.notifications)

    def capture_prefix(self, request_id: str) -> tuple[QuestionNotification, ...]:
        """The original request's finite notifications, derived from its records."""
        return tuple(notice for pending in self.owner.session._questions.values()
                     if pending.request_id == request_id
                     for notice in pending.notifications
                     if notice is not None)

    def flush_notifications(self) -> None:
        waiting = sorted(
            ((notice.order, pending, notice)
             for pending in self.owner.session._questions.values()
             for notice in pending.notifications
             if notice is not None and notice.publication is None),
            key=lambda item: item[0],
        )
        for _order, pending, notice in waiting:
            publication = self.owner.publisher.offer(
                notice.event, self.owner.session.user_id, marker=QuestionPublished(pending, notice),
            )
            if publication is None:
                break
            notice.publication = publication

    def published(self, marker: QuestionPublished) -> None:
        if self._owned(marker.record):
            if marker.notification.publication is not None and marker.notification.publication.error is not None:
                self._retain_prefix(marker.record)
            if marker.record.request_publication is marker.notification:
                marker.record.request_publication = None
            if marker.record.snooze_publication is marker.notification:
                marker.record.snooze_publication = None
            if marker.record.publication is marker.notification:
                marker.record.publication = None
            self._retire_if_finished(marker.record)

    def _retain_prefix(self, pending: PendingQuestion) -> None:
        """The original request retains unfinished/failed notification evidence."""
        session = self.owner.session
        settlement = session._run.settlement
        if (settlement is None or pending.request_id != settlement.request_id
                or settlement.request_id not in session._request_completions):
            return
        for notice in pending.notifications:
            if notice is not None and (
                not notice.completed or (notice.publication is not None and notice.publication.error is not None)
            ) and all(previous is not notice for previous in settlement.question_prefix):
                settlement.question_prefix += (notice,)

    def _retire_if_finished(self, pending: PendingQuestion) -> None:
        if (pending.retirement_requested and self._owned(pending)
                and all(notice is None or notice.completed
                        for notice in pending.notifications)):
            self.owner.session._questions.pop(pending.question_id)
