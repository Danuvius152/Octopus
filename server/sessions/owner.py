"""Session commands and their ordered I/O, without a second state store."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from ..config import settings
from ..db.base import DatabaseBusy
from ..diagnostics import exception_diagnostic
from ..harness import BackendForkNotSupported, HarnessRun
from ..harness.events import event_payload_size
from ..models import MessageContent, MessageRole
from .base import (
    BackendRetirement,
    ForkError,
    PendingInput,
    Session,
    SessionManagerBase,
    logger,
)
from .commands import CorrelatedControl, command_digest
from .owner_questions import (
    CreateQuestion,
    OwnerQuestions,
    QuestionCommand,
    QuestionPublished,
    QuestionResult,
    question_command_bytes,
)
from .owner_runtime import (
    AdmittedStop,
    ApplyTicketBatchInstruction,
    CancelRequest,
    CloseExecution,
    CloseWork,
    IdleEvent,
    IdlePublication,
    Interrupt,
    OwnerRuntime,
    PublicationOrigin,
    RuntimeCommand,
    Submit,
)
from .publication import SessionPublisher
from .runtime_types import QuotaExceeded
from .runtime_types import SessionMailboxFull as SessionMailboxFull
from .runtime_types import SessionOwnerUnavailable as SessionOwnerUnavailable

if TYPE_CHECKING:
    from . import SessionManager


@dataclass(frozen=True)
class RetainResultNotice:
    delivery_id: str
    content: str


@dataclass
class _NoticeCommand:
    notice: RetainResultNotice
    reply: asyncio.Future[bool]
    size: int


@dataclass
class _QuestionCommand:
    command: QuestionCommand
    reply: asyncio.Future[QuestionResult]
    size: int


@dataclass
class _RuntimeCommand:
    command: RuntimeCommand
    reply: asyncio.Future
    size: int
    stop: AdmittedStop | None = None


@dataclass(frozen=True)
class _NoticeDiagnostic:
    backend: HarnessRun | None


@dataclass
class _ObservationCapacity:
    limit: int
    count: int = 0
    size: int = 0


class SessionOwner:
    """Own command handoff and the Session fields used by those commands."""

    def __init__(self, manager: SessionManagerBase, session: Session) -> None:
        self.manager = cast("SessionManager", manager)
        self.session = session
        self._wake = asyncio.Event()
        self._context_refresh = asyncio.Event()
        self._commands: deque[_NoticeCommand | _QuestionCommand | _RuntimeCommand] = deque()
        self._command_bytes = 0
        self._controls: deque[_QuestionCommand | _RuntimeCommand] = deque()
        self._control_count = self._control_bytes = 0
        self._observation_output = _ObservationCapacity(64)
        self._observation_progress = _ObservationCapacity(16)
        self._observation_ends = _ObservationCapacity(32)
        self._observation_tool_results = _ObservationCapacity(32)
        self._observation_notices = _ObservationCapacity(16)
        self._control_space = asyncio.Event()
        self._control_space.set()
        self._control_burst = 0
        self._closing = False
        self._shutdown_reply: asyncio.Future[Any] | None = None
        self._current: _NoticeCommand | _QuestionCommand | _RuntimeCommand | None = None
        self._preparing: _RuntimeCommand | None = None
        self._idle = asyncio.Event()
        self._idle.set()
        self._commands_drained = asyncio.Event()
        self._commands_drained.set()
        self.publisher = SessionPublisher(manager._broadcast, self._wake.set, self._publication_error)
        self.questions = OwnerQuestions(self)
        self.runtime = OwnerRuntime(self)
        self.task = asyncio.create_task(self._run(), name=f"session-owner-{session.id}")
        self.cleanup: asyncio.Task[None] | None = None
        self.resource_cleanup: asyncio.Task[None] | None = None
        # Explicit archive retires the failed writer's retained queue. Keep
        # the original receipt membership, never reconstruct it from storage.
        self.ended_input_ids: tuple[str, ...] = ()
        self.state_cleanup: asyncio.Task[None] | None = None

    @property
    def failed(self) -> bool:
        return self.task.done() and (self.task.cancelled() or self.task.exception() is not None)

    @property
    def failed_during_shutdown(self) -> bool:
        """The owner exited while executing the accepted shutdown command."""
        return self.failed and self._current is not None and self._current.reply is self._shutdown_reply

    @property
    def sealed(self) -> bool:
        return self._closing

    def require_available(self) -> None:
        if self._closing or self.task.done():
            raise SessionOwnerUnavailable("Session owner is unavailable; retained input requires review")

    async def call(self, notice: RetainResultNotice) -> bool:
        self.require_available()
        size = len(json.dumps((notice.delivery_id, notice.content), ensure_ascii=True).encode("ascii"))
        if len(self._commands) >= 256 or (
            self._commands and self._command_bytes + size > 1024 * 1024
        ):
            raise SessionMailboxFull("Session command capacity is full; retry this delivery later")
        reply: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        # The envelope, rather than its HTTP/BG waiter, owns this result.
        reply.add_done_callback(self._observe_reply)
        self._commands.append(_NoticeCommand(notice, reply, size))
        self._command_bytes += size
        self._idle.clear()
        self._commands_drained.clear()
        self._wake.set()
        return await asyncio.shield(reply)

    async def call_question(self, command: QuestionCommand) -> QuestionResult:
        """Question controls retain entry independently of ordinary commands.

        Capacity waiting precedes command handoff. Once an envelope is owned,
        disconnecting its caller cannot cancel the transition or its notices.
        """
        self.require_available()
        size = question_command_bytes(command)
        if isinstance(command, CreateQuestion):
            if len(self._commands) >= 256 or (self._commands and self._command_bytes + size > 1024 * 1024):
                raise SessionMailboxFull("Session command capacity is full; retry this question later")
        else:
            while self._control_full(size):
                self._control_space.clear()
                await self._control_space.wait()
                self.require_available()
        reply: asyncio.Future[QuestionResult] = asyncio.get_running_loop().create_future()
        reply.add_done_callback(self._observe_reply)
        envelope = _QuestionCommand(command, reply, size)
        if isinstance(command, CreateQuestion):
            if command.call_id is not None:
                call = self.questions.mcp_calls.get(command.call_id)
                if call is None or call.scope != command.scope or call.creation is not None:
                    raise ValueError("Original MCP question call is unavailable")
                call.creation = reply
            self._commands.append(envelope)
            self._command_bytes += size
        else:
            self._controls.append(envelope)
            self._control_count += 1
            self._control_bytes += size
        self._idle.clear()
        self._commands_drained.clear()
        self._wake.set()
        return await asyncio.shield(reply)

    def wake(self) -> None:
        self._wake.set()

    def refresh_context(self) -> None:
        """A lossy wake hint; durable configuration versions decide validity."""
        if not self._closing and not self.task.done():
            self._context_refresh.set()
            self._wake.set()

    def take_failed_preparation(self) -> asyncio.Task[Any] | None:
        """Transfer the unfinished mailbox read to original resource cleanup."""
        if self._preparing is None:
            return None
        command = self._preparing.command
        assert self.failed and isinstance(command, Submit) and command.entry is not None
        self._preparing = None
        return command.entry

    def control_conflicts(self, data: dict[str, Any]) -> bool:
        """The first original envelope owns its ID before a receipt can commit."""
        for entry in (self._current, *self._controls):
            if (isinstance(entry, _RuntimeCommand) and isinstance(entry.command, CorrelatedControl)
                    and entry.command.data.get("client_command_id") == data.get("client_command_id")):
                return command_digest(entry.command.data) != command_digest(data)
        return False

    def schedule_replies(self, delivery_id: str) -> tuple[asyncio.Future, ...]:
        """The original schedule commands still capable of committing."""
        return tuple(entry.reply for entry in (self._current, self._preparing, *self._commands)
                     if isinstance(entry, _RuntimeCommand) and isinstance(entry.command, Submit)
                     and entry.command.schedule is not None and entry.command.request.delivery_id == delivery_id
                     and not entry.reply.done())

    async def call_runtime(self, command: RuntimeCommand) -> Any:
        if asyncio.current_task() is self.task:
            return await self.runtime.handle(command, stop=self.runtime.admit_stop(command))
        self.require_available()
        shutdown = isinstance(command, CloseExecution) and command.reason == "shutdown"
        if shutdown and self._shutdown_reply is not None:
            return await asyncio.shield(self._shutdown_reply)
        size = ((len(command.request.prompt.encode("utf-8")) + len(command.request.attachment_ids) * 64
                 if command.request.operation == "message" else 128)
                if isinstance(command, Submit) else
                len(json.dumps((command.data, command.source.details()), ensure_ascii=True).encode("ascii")) + 128
                if isinstance(command, CorrelatedControl) else 128)
        if isinstance(command, Submit) and command.handoff:
            pointers = command.handoff[1]
            size += len(pointers.model_dump_json(include={"answered_progress_questions", "human_scope"},
                                                 exclude_defaults=True).encode("utf-8"))
        if isinstance(command, ApplyTicketBatchInstruction):
            size += len(command.message.encode("utf-8"))
        ordinary = isinstance(command, Submit)
        stop: AdmittedStop | None = None
        if ordinary:
            if len(self._commands) >= 256 or (self._commands and self._command_bytes + size > 1024 * 1024):
                raise SessionMailboxFull("Session command capacity is full; retry this input later")
        else:
            urgent = isinstance(command, (Interrupt, CloseExecution, CloseWork))
            stop = self.runtime.admit_stop(command)
            if not urgent and stop is None:
                while self._control_full(size):
                    self._control_space.clear()
                    await self._control_space.wait()
                    self.require_available()
                stop = self.runtime.admit_stop(command)
        reply = asyncio.get_running_loop().create_future()
        reply.add_done_callback(self._observe_reply)
        envelope = _RuntimeCommand(command, reply, size, stop=stop)
        if shutdown:
            # Timeouts and later database hooks join the same command even
            # after it leaves the mailbox and starts changing live state.
            self._shutdown_reply = reply
        if ordinary:
            self._commands.append(envelope)
            self._command_bytes += size
        else:
            self._controls.append(envelope)
            self._control_count += 1
            self._control_bytes += size
        self._idle.clear()
        self._commands_drained.clear()
        self._wake.set()
        return await asyncio.shield(reply)

    def offer_observation(self, command: IdleEvent) -> bool:
        """Accept a captured observation without making the native reader await publication."""
        if self._closing or self.task.done():
            return False
        capacity = self._observation_capacity(command)
        if capacity.count >= capacity.limit:
            return False
        size = event_payload_size(command.event)
        # A single bounded native frame can occupy an empty slot on its own.
        if capacity.count and capacity.size + size > 1024 * 1024:
            return False
        reply = asyncio.get_running_loop().create_future()
        reply.add_done_callback(self._observe_reply)
        self._controls.append(_RuntimeCommand(command, reply, size))
        capacity.count += 1
        capacity.size += size
        self._idle.clear()
        self._commands_drained.clear()
        self._wake.set()
        return True

    def _control_full(self, size: int) -> bool:
        return self._control_count >= 256 or bool(self._control_count and self._control_bytes + size > 1024 * 1024)

    def _observation_capacity(self, command: IdleEvent) -> _ObservationCapacity:
        event = command.event
        if event.type == "delivery_notice":
            return self._observation_notices
        if event.subagent is not None and event.subagent.status in {"running", "unknown"}:
            return self._observation_progress
        if event.subagent is not None:
            return self._observation_ends
        if event.type == "tool_result":
            return self._observation_tool_results
        return self._observation_output

    def release_observation(self, command: IdleEvent, size: int) -> None:
        capacity = self._observation_capacity(command)
        capacity.count -= 1
        capacity.size -= size

    def has_queued_observations(self, backend: HarnessRun) -> bool:
        return any(isinstance(entry, _RuntimeCommand) and isinstance(entry.command, IdleEvent)
                   and entry.command.captured and entry.command.backend is backend for entry in self._controls)

    @staticmethod
    def _observe_reply(reply: asyncio.Future) -> None:
        if not reply.cancelled():
            reply.exception()

    def _admitted_stop(self) -> _RuntimeCommand | None:
        return next((entry for entry in self._controls if isinstance(entry, _RuntimeCommand) and entry.stop is not None), None)

    def _urgent_control(self) -> _RuntimeCommand | None:
        return next(
            (entry for entry in self._controls
             if isinstance(entry, _RuntimeCommand) and isinstance(entry.command, (CloseExecution, CloseWork))),
            None,
        )

    @property
    def stop_waiting(self) -> bool:
        return self._admitted_stop() is not None

    def input_claim_blocked(self, pending: PendingInput) -> bool:
        return any(isinstance(entry, _RuntimeCommand) and (
            entry.stop is not None or isinstance(entry.command, CancelRequest)
            and entry.command.request_id == pending.request_id
            and (not entry.command.pending_only or pending.operation == "compact")
        ) for entry in self._controls)

    def seal(self) -> None:
        """Close is independent of ordinary capacity and drains handed-off work."""
        self._closing = True
        self._wake.set()

    async def close(self) -> None:
        self.seal()
        # A subscriber may seal its owner but cannot join its own publication.
        if not self.publisher.in_callback():
            await asyncio.shield(self.task)

    async def wait_failure_handoff(self) -> asyncio.Task[None]:
        # gather() may return synchronously for a done task. Queue our
        # acknowledgement behind Manager's original registration callback.
        if self.cleanup is None:
            registered = asyncio.Event()
            self.task.add_done_callback(lambda _: registered.set())
            await registered.wait()
        if self.cleanup is None:
            raise RuntimeError("Original Session cleanup has not been registered")
        return self.cleanup

    async def join_failed_cleanup(self) -> None:
        cleanup = await self.wait_failure_handoff()
        await asyncio.shield(cleanup)
        # A refused archive can still have a return admitted during Stop.
        # Explicit retirement may subsequently resolve that live obligation.
        if self.runtime._auto_archive_operation is not None and (reasons := self.drain_blockers()):
            raise RuntimeError(f"Session {self.session.id} cleanup is unconfirmed: {', '.join(reasons)}")

    @property
    def idle(self) -> bool:
        return (self._current is None and self._preparing is None and not self._commands and not self._controls
                and not self._context_refresh.is_set()
                and not self.questions.has_waiting_notifications and self.publisher.idle
                and self.runtime.idle)

    def drain_blockers(self) -> tuple[str, ...]:
        """Observe this original writer; a held idle host retires at shutdown."""
        session = self.session
        live = self.manager.sessions.get(session.id) is session
        if self.questions.mcp_calls:
            return ("MCP question call cleanup",)
        if live and (session._pending_queue or session._steer_queue):
            return ("retained input",)
        if live and (session._forking or session._archive_reservation is not None):
            return ("session lifecycle",)
        if self.failed:
            for cleanup in (self.resource_cleanup, self.state_cleanup, self.cleanup, self.publisher.task):
                if cleanup is None or not cleanup.done() or cleanup.cancelled() or cleanup.exception() is not None:
                    return ("failed owner cleanup",)
            return ()
        if not self.idle or any(question.state == "pending" for question in session._questions.values()):
            return ("command, execution, question or publication",)
        return ()

    async def wait_idle(self) -> None:
        while not self.idle:
            if self.failed:
                raise SessionOwnerUnavailable("Session owner failed during publication drain")
            await self._idle.wait()

    async def wait_commands(self) -> None:
        """A row can retire after its original commands, before subscriber I/O."""
        while self._current is not None or self._preparing is not None or self._commands or self._controls:
            if self.failed:
                raise SessionOwnerUnavailable("Session owner failed before its commands retired")
            await self._commands_drained.wait()

    async def _retain(self, notice: RetainResultNotice) -> bool:
        session, manager = self.session, self.manager
        if manager.sessions.get(session.id) is not session:
            return False
        if notice.delivery_id in session._delivery_notice_ids:
            return True
        if manager.db and await manager.db.has_delivery_notice(session.id, notice.delivery_id):
            session._delivery_notice_ids.add(notice.delivery_id)
            return True

        message = MessageContent(
            role=MessageRole.system, type="delivery_notice", content=notice.content,
            tool_input={"delivery_id": notice.delivery_id}, created_at=datetime.now(UTC).isoformat(),
        )
        event = manager._tag_persisted({
            "type": "delivery_notice", "session_id": session.id,
            "content": message.content, "tool_input": message.tool_input,
        }, session._next_message_seq if manager.db else None, message)
        # Only this owner offers notifications, so a successful capacity check
        # remains valid across the bounded database operation below.
        if self.questions.has_waiting_notifications or not self.publisher.can_offer(event):
            raise SessionMailboxFull("Session notification capacity is full; retry this delivery later")
        seq = await manager._persist_message(session, message)
        manager._tag_persisted(event, seq, message)
        publication = self.publisher.offer(event, session.user_id, marker=_NoticeDiagnostic(session._run.backend))
        assert publication is not None, "Owner publication reservation was lost"
        session._delivery_notice_ids.add(notice.delivery_id)
        return True

    @staticmethod
    def _publication_error(captured: object | None, error: BaseException) -> str:
        if isinstance(captured, PublicationOrigin):
            return captured.diagnostic.format_exception(error)
        if isinstance(captured, (_NoticeDiagnostic, QuestionPublished, BackendRetirement, IdleEvent)) and captured.backend is not None:
            return captured.backend.format_exception(error)
        return exception_diagnostic(error, secrets=(settings.auth_token,))

    async def _run(self) -> None:
        try:
            while True:
                self._wake.clear()
                self.questions.consume_mcp_calls()
                failed_call = next((call for call in self.questions.mcp_calls.values() if call.error is not None), None)
                if failed_call is not None:
                    raise RuntimeError(f"Original MCP question call {failed_call.id} cleanup is unconfirmed") from failed_call.error
                for publication in self.publisher.take_completed():
                    self.runtime.published(publication)
                    if isinstance(publication.marker, QuestionPublished):
                        self.questions.published(publication.marker)
                    if publication.error is not None:
                        detail = self._publication_error(publication.marker, publication.error)
                        logger.error(
                            "Session notice delivery failed session=%s error=%s\n%s",
                            self.session.id, type(publication.error).__name__,
                            detail,
                        )
                # The accepted Stop already sealed this host. Apply its
                # original control before interpreting responses caused by that
                # retirement; otherwise an early EOF/refusal can steal outcome
                # selection while the Owner was recording an answer.
                if not self.stop_waiting:
                    if self._context_refresh.is_set():
                        self._context_refresh.clear()
                        await self.manager._read_context_owned(self.session)
                    if not self.stop_waiting:
                        await self.questions.deadlines()
                        self.questions.flush_notifications()
                        await self.runtime.advance()
                self.questions.flush_notifications()
                self.runtime.flush_ready()
                admitted_stop = self._admitted_stop()
                urgent_control = admitted_stop or self._urgent_control()
                control = urgent_control or next((entry for entry in self._controls
                                if not isinstance(entry, _RuntimeCommand) or self.runtime.can_handle(entry.command)), None)
                # One ordinary command may be in flight alongside controls.
                # It keeps its place ahead of the bounded waiting queue.
                ready = (self.runtime.can_handle(self._preparing.command)
                         if self._preparing is not None else bool(self._commands))
                if control is not None or ready:
                    current: _NoticeCommand | _QuestionCommand | _RuntimeCommand
                    captured_observation = False
                    if control is not None and (urgent_control is not None or not ready or self._control_burst < 8):
                        self._controls.remove(control)
                        current = self._current = control
                        captured_observation = (isinstance(current, _RuntimeCommand)
                            and isinstance(current.command, IdleEvent) and current.command.captured)
                        if not captured_observation:
                            self._control_count -= 1
                            self._control_bytes -= current.size
                            self._control_space.set()
                        self._control_burst += 1
                    else:
                        if self._preparing is not None:
                            current = self._current = self._preparing
                            self._preparing = None
                        else:
                            current = self._current = self._commands.popleft()
                            self._command_bytes -= current.size
                        self._control_burst = 0
                    try:
                        if isinstance(current, _RuntimeCommand):
                            try:
                                result = await self.runtime.handle(current.command, stop=current.stop)
                            except (ValueError, BackendForkNotSupported, ForkError, QuotaExceeded) as error:
                                if not current.reply.done():
                                    current.reply.set_exception(error)
                            else:
                                if isinstance(result, Submit):
                                    assert self._preparing is None and result.entry is not None
                                    current.command = result
                                    result.entry.add_done_callback(self._observe_reply)
                                    self._preparing = current
                                    self._current = None
                                    continue
                                if isinstance(result, IdlePublication):
                                    result.reply = current.reply
                                    if captured_observation:
                                        result.observation_bytes = current.size
                                        captured_observation = False  # The pending publication now retains the budget.
                                elif not current.reply.done():
                                    current.reply.set_result(result)
                        elif isinstance(current, _QuestionCommand):
                            try:
                                result = await self.questions.handle(current.command)
                            except ValueError as error:
                                if not current.reply.done():
                                    current.reply.set_exception(error)
                            else:
                                if not current.reply.done():
                                    current.reply.set_result(result)
                        else:
                            sequence = self.session._next_message_seq
                            try:
                                retained = await self._retain(current.notice)
                            except DatabaseBusy as error:
                                # This Owner reserved the sequence, but no notice
                                # transaction began and no publication was offered.
                                self.manager.input_database().health.require_healthy()
                                self.session._next_message_seq = sequence
                                if not current.reply.done():
                                    current.reply.set_exception(error)
                            else:
                                if not current.reply.done():
                                    current.reply.set_result(retained)
                    except SessionMailboxFull as error:
                        if not current.reply.done():
                            current.reply.set_exception(error)
                    if captured_observation:
                        assert isinstance(current, _RuntimeCommand) and isinstance(current.command, IdleEvent)
                        self.release_observation(current.command, current.size)
                    self._current = None
                    if self._preparing is None and not self._commands and not self._controls:
                        self._commands_drained.set()
                    continue
                if self.idle:
                    self._idle.set()
                if (self._closing and self._preparing is None and self.publisher.idle
                        and self.runtime.idle and not self.questions.mcp_calls):
                    await self.publisher.close()
                    return
                await self._wake.wait()
        finally:
            self._closing = True
            self._idle.set()
            self._commands_drained.set()
            self._control_space.set()
            unavailable = SessionOwnerUnavailable("Session owner ended before confirming this command")
            self.runtime.end_reports(unavailable)
            remaining = ([item for item in (self._current, self._preparing) if item is not None]
                         + list(self._controls) + list(self._commands))
            for command in remaining:
                if not command.reply.done():
                    command.reply.set_exception(unavailable)
            self._commands.clear()
            self._controls.clear()
            self._command_bytes = 0
            self._control_count = self._control_bytes = 0
