"""Public command entry and owner-invoked outcome/event conversion helpers.

SessionOwner owns runtime transitions. Captured preparation, Harness I/O and
publication tasks report their original results without mutating Session.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from .. import fork_helpers
from .. import monitor as _monitor
from ..agent_configuration import AgentConfigurationError
from ..config import settings
from ..credential_bindings import CredentialBindingError
from ..db.applications import ApplicationDeleting, BuildAdmission
from ..db.base import DatabaseBusy
from ..db.schedules import (
    ScheduleAdmission,
    ScheduleChangedError,
    ScheduleFire,
    ScheduleOriginChanged,
)
from ..diagnostics import exception_diagnostic, safe_diagnostic
from ..fork_git import (
    drain_git_executions,
    git_executions_pending,
    require_rewind_worktree,
    retiring_git_executions,
)
from ..harness import (
    HarnessEvent,
    HarnessRun,
    RunConfig,
    get_harness,
)
from ..harness.events import HarnessPreparationError
from ..harness.harness import classify_failure
from ..harness.model_settings import (
    ModelAdmission,
    NativeModelEvidence,
    effective_settings,
    model_settings_for,
    settings_with_sources,
)
from ..models import (
    MessageContent,
    MessageRole,
    RuntimeMetadata,
    ThinkingPreview,
    TurnRecovery,
)
from ..monitor import Event as _MonEvent
from ..native_output import missing_recorded_final_outputs
from ..runtime_records import RuntimeRecord, is_answer_root
from ..service_health import ServiceUnavailable
from ..session_operations import (
    ConversationHandoffSource,
    ResumeAssessment,
    is_managed_terminal_return,
    source_submission_client_id,
)
from .base import (
    _BACKEND_RETIRE_TIMEOUT,
    _DELTA_FLUSH_SECONDS,
    CompactRequest,
    PendingQuestion,
    QueuedPrompt,
    Session,
    SessionManagerBase,
    SessionRequest,
    _split_tool_list,
    logger,
)
from .events import hidden_record_frame, prepare_stream_observation, unbound_answer_text
from .observation import RequestObservation
from .owner import RetainResultNotice, SessionOwner, SessionOwnerUnavailable
from .owner_runtime import (
    CancelRequest,
    CloseExecution,
    CloseWork,
    IdleEvent,
    Interrupt,
    RecoveryDismissed,
    Reset,
    Resume,
    RetireProcess,
    Submit,
    WorkRetirement,
)
from .runtime_types import (
    AdmissionIntegrityError,
    PreviousWriterUnconfirmed,
    QuotaExceeded,
    SessionAdmissionBusy,
    SessionAdmissionClosed,
    SessionMailboxFull,
    WorkPhase,
    _Attempt,
    _Decision,
    _Turn,
)
from .schedule_fires import observed_schedule_receipt, schedule_admission_replies
from .submission import (
    RequestCompletion,
    ReturnAdmission,
    ReturnBody,
    ReturnRefused,
    ReturnSkipped,
    ReturnTarget,
    ReturnUnconfirmed,
    SubmissionReceipt,
    observed_input_receipt,
)

if TYPE_CHECKING:
    from ..bg_tasks import BgTaskRecord
    from ..knowledge import AdmittedRequest, KnowledgeContext


def _is_acp_root_text(event: HarnessEvent) -> bool:
    source = event.answer_source
    return (source is not None and source.kind == "acp" and is_answer_root(source)
            and event.answer_group is not None and event.observation_work is None)


class TurnsMixin(SessionManagerBase):

    async def dismiss_recoverable_input(self, session_id: str, client_id: str) -> bool:
        """Keep the confirmed recovery edit available after runtime retirement."""

        if not await self.input_database().dismiss_client_submission(session_id, client_id):
            return False
        session = self.sessions.get(session_id)
        if session is not None:
            owner = self._session_owners.get(id(session))
            if owner is not None and not owner.failed and not owner.sealed:
                try:
                    await owner.call_runtime(RecoveryDismissed(client_id))
                except Exception:
                    # The edit is already committed. A dying original runtime
                    # cannot veto it or be replaced to publish a projection.
                    logger.warning("Saved-input dismissal committed; original Owner notification failed session=%s client=%s",
                                   session_id, client_id, exc_info=True)
        return True

    def dispatch_snapshot(self, session_id: str) -> dict[str, Any]:
        return self._session_dispatch_snapshot(self.sessions[session_id])

    def _session_dispatch_snapshot(self, session: Session) -> dict[str, Any]:
        return deepcopy(session._dispatch_projection if session._dispatch_projection is not None
                        else self._project_dispatch(session))

    def _project_dispatch(self, session: Session) -> dict[str, Any]:
        inline_returns = {item.request_id for item in session._steer_queue
                          if is_managed_terminal_return(item.source, item.delivery_id)}
        waiting = sorted((
            *session._pending_queue,
            *(item for item in session._steer_queue if item.request_id in inline_returns),
        ), key=lambda item: item.order)
        owner = self._session_owners.get(id(session))
        if owner is not None:
            action, reason = owner.runtime.input_decision()
        else:
            action, reason = ("paused" if session._dispatch_paused else "send"), None
        snapshot = {
            "generation": self._dispatch_generation,
            "input_action": action,
            **({"input_reason": reason} if reason is not None else {}),
            "revision": session._dispatch_revision,
            "paused": session._dispatch_paused,
            "active_request_id": (
                session._run.request.request_id if session._run.request else None
            ),
            "active_operation": session._run.request.operation if session._run.request else None,
            "items": [{
                "request_id": item.request_id, "source": item.source, "operation": item.operation,
                "summary": item.summary, "priority": item.priority,
                **({"reason_code": "managed_return_inline"} if item.request_id in inline_returns else
                   {"reason_code": item.reason_code} if item.reason_code is not None else {}),
            } for item in waiting],
        }
        return snapshot

    def _dispatch_event(
        self, session: Session, *, observation: Literal["warning", "activity", "owner_failed"] | None = None,
    ) -> dict[str, Any]:
        # Observation changes revise the confirmed projection, even if an
        # unfinished command was working on other dispatch fields.
        # Only replace top-level fields. A token must not copy the pending queue.
        snapshot = (dict(session._dispatch_projection) if observation and session._dispatch_projection is not None
                    else self._project_dispatch(session))
        if observation == "owner_failed":
            snapshot["paused"] = True
            snapshot["input_action"] = "paused"
            snapshot.pop("input_reason", None)
        session._dispatch_revision += 1
        snapshot["revision"] = session._dispatch_revision
        owner = self._session_owners.get(id(session))
        snapshot.pop("stop_target", None)
        snapshot.pop("stop_status", None)
        if owner is not None:
            owner.runtime.project_stop(snapshot)
        settlement = session._run.settlement
        activity = settlement.activity if settlement else None
        if (observation != "owner_failed" and settlement and activity is not None
                and snapshot["active_request_id"] == settlement.request_id
                and activity.attempt_id == session._run.question_attempt_id):
            snapshot["activity"] = activity.model_dump()
        else:
            snapshot.pop("activity", None)
        if (warning := session._run.idle_warning) is not None:
            snapshot["idle_warning"] = warning.model_dump()
        else:
            snapshot.pop("idle_warning", None)
        session._dispatch_projection = snapshot
        return {
            "type": "dispatch_state", "session_id": session.id,
            "dispatch_state": snapshot,
            **({"_dispatch_observation": observation} if observation is not None else {}),
        }


    async def _recovery_frame(
        self, session: Session, *, code: str, message: str,
        phase: Literal["diagnostic", "retrying", "recovered"] = "retrying",
        attempt: int | None = None, maximum: int | None = None,
        delay: float | None = None,
        source: tuple[HarnessRun, HarnessEvent] | None = None,
        resume: ResumeAssessment | None = None,
    ) -> dict[str, Any]:
        settlement = session._run.settlement
        metadata = provider_error = None
        if source is not None:
            backend, event = source
            code = backend.format_diagnostic((code,)) or "backend_diagnostic"
            message = backend.format_diagnostic((message,)) or "Backend notification"
            if event.runtime_metadata:
                metadata = RuntimeMetadata.model_validate(event.runtime_metadata)
            if event.error_details is not None:
                provider_error = backend.format_provider_error(event.error_details)
        payload = TurnRecovery(
            kind="recovery",
            activity=settlement.activity if settlement else None,
            request_id=settlement.request_id if settlement else "untracked",
            phase=phase, code=code, message=safe_diagnostic(message) or "Backend notification",
            attempt=attempt, maximum=maximum, delay=delay,
        )
        if resume is not None:
            payload.risk = resume.risk
            payload.blocking_request_id = resume.blocking_request_id
            payload.blocking_attempt_id = resume.blocking_attempt_id
            payload.missing_evidence = resume.missing_evidence
            payload.read_budget_exceeded = resume.read_budget_exceeded
        stored = MessageContent(role=MessageRole.system, type="recovery", content=payload.model_dump(mode="json", exclude_unset=True),
            runtime_metadata=metadata)
        if settlement and settlement.attempt_id:
            stored.tool_input = {"attempt_context": {"request_id": settlement.request_id,
                                                      "attempt_id": settlement.attempt_id}}
        if provider_error is not None:
            stored.tool_input = {**(stored.tool_input or {}), "provider_error": provider_error}
        seq = await self._persist_message(session, stored)
        return self._tag_persisted(
            {"type": "recovery", "session_id": session.id,
             "request_id": payload.request_id, "content": stored.content,
             "attempt_id": settlement.attempt_id if settlement else None,
             "message": payload.message, "code": code, "terminal": False,
             "retrying": phase == "retrying"}, seq, stored,
        )

    @staticmethod
    def _tag_persisted(
        event: dict[str, Any], seq: int | None, msg: MessageContent
    ) -> dict[str, Any]:
        """Say which stored row a WS event is.

        `seq` is what a reconnecting client dedupes against its snapshot;
        `created_at` is what lets it show the message's time straight away
        instead of only after a refetch. Both come from the same persist, so
        they are attached in the same place.
        """
        if seq is not None:
            event["seq"] = seq
        if msg.created_at:
            event["created_at"] = msg.created_at
        if msg.runtime_metadata:
            event["runtime_metadata"] = msg.runtime_metadata.model_dump()
        return event

    async def _persist_message(
        self,
        session: Session,
        msg: MessageContent,
        *,
        git_head: str | None = None,
        git_status_clean: bool | None = None,
        git_ignored_baseline: str | None = None,
        sequence: int | None = None,
    ) -> int | None:
        """Persist and return the assigned seq.

        Callers tag broadcast/yield events with this seq so clients can
        dedupe against the snapshot returned by GET /api/sessions/{id}
        after a reconnect.

        `git_head` / `git_status_clean` are the turn-start anchor captured for
        user-message rows (session-rewind.md §5.6.3); None elsewhere.
        """
        self._require_session_writer(session)
        assert self.db is not None
        seq = session._next_message_seq if sequence is None else sequence
        session._next_message_seq = max(session._next_message_seq, seq + 1)
        # Decided here rather than in the DB layer so the caller's own
        # MessageContent carries it onto the WS event as well as into the row.
        msg.created_at = msg.created_at or datetime.now(UTC).isoformat()
        request_context = (msg.tool_input or {}).get("request_context", {})
        request_id = request_context.get("request_id") if isinstance(request_context, dict) else None
        record = (
            partial(self.db.record_request, request_id=request_id)
            if msg.role == MessageRole.user and isinstance(request_id, str)
            and isinstance(request_context.get("knowledge"), dict)
            else self.db.append_message
        )
        await record(
            session_id=session.id,
            seq=seq,
            role=msg.role.value,
            type=msg.type,
            content=msg.content,
            tool_name=msg.tool_name,
            tool_input=msg.tool_input,
            tool_use_id=msg.tool_use_id,
            is_error=msg.is_error,
            session_id_ref=msg.session_id,
            cost=msg.cost,
            attachments=[a.model_dump() for a in msg.attachments] if msg.attachments else None,
            git_head=git_head,
            git_status_clean=git_status_clean,
            git_ignored_baseline=git_ignored_baseline,
            created_at=msg.created_at,
            runtime_metadata=msg.runtime_metadata.model_dump() if msg.runtime_metadata else None,
        )
        session._message_count += 1
        return seq


    def _own_task(self, task: asyncio.Task[Any]) -> None:
        self._owned_tasks.add(task)

        def observed(done: asyncio.Task[Any]) -> None:
            self._owned_tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                error = done.exception()
                assert error is not None
                if isinstance(error, SessionAdmissionBusy):
                    return  # A typed pre-admission refusal goes back to its caller.
                logger.error("Session-owned task %s failed error=%s\n%s", done.get_name(), type(error).__name__,
                             exception_diagnostic(error, secrets=(settings.auth_token,)))

        task.add_done_callback(observed)


    @staticmethod
    def _new_receipt(session: Session, queued: SessionRequest, disposition: str = "accepted") -> SubmissionReceipt:
        future: asyncio.Future[RequestCompletion] = asyncio.get_running_loop().create_future()
        session._request_completions[queued.request_id] = future
        loop = asyncio.get_running_loop()
        observation = RequestObservation(queued.request_id, queued.work_id, loop.create_future(),
            _schedule_withdrawal=loop.create_future() if queued.source == "schedule" else None)
        session._request_observations[queued.request_id] = observation
        return SubmissionReceipt(disposition, queued.request_id, future, observation, operation=queued.operation)  # type: ignore[arg-type]

    def _finish_receipt(self, session: Session, completion: RequestCompletion) -> None:
        future = session._request_completions.pop(completion.input_request_id, None)
        if future is None or future.done():
            return
        future.set_result(completion)
        # Register the original observer operations synchronously, before
        # drain can see a done receipt without its consumer handoff.
        for callback in tuple(self._completion_callbacks.values()):
            self._own_task(asyncio.create_task(
                callback(session.id, completion), name=f"request-completion-{session.id}",
            ))



    async def _retire_backend(self, session: Session, backend: HarnessRun, *, reason: str = "process_ended") -> asyncio.Task[None]:
        owner = self._session_owners.get(id(session)) or self._session_owner(session)
        failed = await self._failed_owner_retirement(owner)
        if failed is not None:
            return failed
        try:
            return await owner.call_runtime(RetireProcess(backend, reason))
        except SessionOwnerUnavailable:
            failed = await self._failed_owner_retirement(owner)
            if failed is None:
                raise
            return failed

    async def _await_backend_retirement(self, session: Session, *, timeout: float | None = None) -> None:
        owner = self._session_owners.get(id(session))
        failed = await self._failed_owner_retirement(owner) if owner is not None else None
        tasks = (failed,) if failed is not None else tuple(resource.task for resource in session._run.retirements.values())
        if not tasks:
            return
        limit = _BACKEND_RETIRE_TIMEOUT if timeout is None else min(_BACKEND_RETIRE_TIMEOUT, max(0.0, timeout))
        _, pending = await asyncio.wait(tasks, timeout=limit)
        if pending:
            raise RuntimeError("Previous backend retirement remains unconfirmed")
        for task in tasks:
            await asyncio.shield(task)

    def close_admission(self) -> None:
        """Seal new session requests while original completions settle."""
        self._admission_closed = True
        self._return_shutdown.set()
        for notification in tuple(self._notification_tasks):
            notification.cancel()

    async def drain_turns(self, timeout: float = 5.0) -> int:
        return await self.drain_turns_until(asyncio.get_running_loop().time() + max(0, timeout))

    async def drain_turns_until(self, deadline: float) -> int:
        self.close_admission()
        # The application shutdown writer takes over completion observers
        # that still need the transaction lock.
        self.completion_storage_admission.close()
        active = sum(owner.runtime.current is not None for owner in self._session_owners.values())
        with retiring_git_executions():
            await self._join_drain(deadline)
        return active

    async def _shutdown_original(self, owner: SessionOwner) -> None:
        try:
            if owner.sealed:
                await owner.close()
            else:
                await owner.call_runtime(CloseExecution("shutdown"))
            execution = owner.runtime.current
            if execution is not None:
                await asyncio.shield(execution.completed)
            await self._await_backend_retirement(owner.session)
            # Shutdown can overtake an archive whose outcome the owner
            # has yet to consume.
            if owner.runtime._auto_archive_operation is not None:
                await owner.wait_idle()
        except (Exception, asyncio.CancelledError):
            observer = asyncio.current_task()
            if not owner.failed or (observer is not None and observer.cancelling()):
                raise
            if owner.failed_during_shutdown:
                # Cleanup can retire the writer but cannot confirm a failed
                # shutdown write. Report its original error to this drain.
                owner.task.result()
            # The drain joins the original failure handoff on its next pass.

    async def _join_drain(self, deadline: float) -> None:
        current = asyncio.current_task()
        loop = asyncio.get_running_loop()
        closed: set[SessionOwner] = set()
        joined: set[SessionOwner] = set()
        failures: dict[str, list[BaseException]] = {}

        def failure_cause() -> BaseException | None:
            # A shutdown write and the same owner's cleanup can fail independently.
            errors = [error for group in failures.values() for error in group]
            if len(errors) > 1:
                return BaseExceptionGroup(f"Session cleanup is unconfirmed: {', '.join(failures)}", errors)
            return errors[0] if errors else None

        observers = {asyncio.create_task(self.join_mcp_question_calls()): "MCP questions"}
        try:
            while True:
                # A completion can start another archive, fail a previously
                # idle owner or launch Git. Recheck before declaring quiescence.
                for owner in self._session_owners.values():
                    label = f"session {owner.session.id}"
                    if owner.failed and owner not in joined:
                        joined.add(owner)
                        observers[asyncio.create_task(owner.join_failed_cleanup())] = label
                    elif not owner.failed and owner not in closed:
                        closed.add(owner)
                        observers[asyncio.create_task(self._shutdown_original(owner))] = label
                if (git_executions_pending() and "Git execution" not in failures
                        and "Git execution" not in observers.values()):
                    observers[asyncio.create_task(drain_git_executions(deadline=deadline))] = "Git execution"

                # Wait directly on original tasks. Only the observers belong
                # to this call, and the drain itself can be an owned task.
                owned = {task for task in self._owned_tasks if task is not current and not task.done()}
                if not observers and not owned:
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    unresolved = set(failures) | set(observers.values()) | {task.get_name() for task in owned}
                    message = f"Session cleanup is unconfirmed: {', '.join(sorted(unresolved))}"
                    raise TimeoutError(message) from failure_cause()
                done, _ = await asyncio.wait(
                    observers.keys() | owned, timeout=remaining, return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done & observers.keys():
                    label = observers.pop(task)
                    try:
                        task.result()
                    except (Exception, asyncio.CancelledError) as error:
                        failures.setdefault(label, []).append(error)
        finally:
            for task in observers:
                task.cancel()
            if observers:
                await asyncio.gather(*observers, return_exceptions=True)
        if failures:
            cause = failure_cause()
            if len(failures) == 1 and isinstance(cause, Exception):
                raise cause
            raise RuntimeError(f"Session cleanup is unconfirmed: {', '.join(failures)}") from cause

    def running_turns_for(self, user_id: str | None) -> int:
        return sum(1 for session in self.sessions.values()
                   if session.user_id == user_id and self.session_is_executing(session))

    def _wake_turn_waiters(self, released: Session) -> None:
        """All eligible peers recheck quota at claim, including paused priority inputs."""
        if released.user_id is None or settings.max_concurrent_turns_per_user <= 0:
            return
        for owner in self._session_owners.values():
            session = owner.session
            if (session is not released and session.user_id == released.user_id
                    and session._pending_queue and not owner.runtime.busy
                    and self.sessions.get(session.id) is session and self._eligible_request(session) is not None):
                owner.wake()

    def _check_turn_quota(self, session: Session) -> None:
        """Refuse a turn that would put an account over its cap (§8).

        Checked before the busy/idle split rather than after, so it applies to
        the message that *starts* a turn and not to one queued behind a turn
        that is already running — a queue is one CLI process however long it
        gets, and refusing to queue would make the cap feel like data loss.

        A single-user install is unaffected: `user_id` is None there, and a cap
        on "everybody's sessions" is not what this is for.
        """
        cap = settings.max_concurrent_turns_per_user
        if cap <= 0 or session.user_id is None:
            return
        if self.session_is_executing(session):
            return  # this one is already counted; the message will queue
        if session._run.retirements:
            return  # Rejected before spawn; the existing writer owns this slot.
        if self.running_turns_for(session.user_id) >= cap:
            raise QuotaExceeded(
                f"You already have {cap} turns running. Wait for one to finish, "
                "or interrupt it."
            )

    def _eligible_request(self, session: Session) -> int | None:
        if session._admission_closed or session.agent_id in self._closed_agents:
            return None
        first = None
        for i, item in enumerate(session._pending_queue):
            if session._dispatch_paused and not item.priority:
                continue
            if item.operation == "compact":
                return i
            if first is None or (item.ticket_batch_candidate_for and session._pending_queue[first].batch_return):
                first = i
        return first


    async def _closed_admission_receipt(
        self, session: Session, identity: str | None, payload: dict[str, Any], *,
        request_id: str | None = None, schedule: ScheduleAdmission | None = None,
    ) -> SubmissionReceipt:
        from ..submission_models import SubmissionConflict
        from .client_submissions import input_digest

        if identity:
            row = await self.input_database().get_client_submission(session.id, identity)
            if row is not None:
                if (row["payload_sha256"] != input_digest(payload)
                        or schedule is not None and not schedule.matches_input(row)):
                    raise SubmissionConflict("This submission identity already belongs to different input.")
                return observed_input_receipt(row, session)
        return SubmissionReceipt.closed(request_id or uuid.uuid4().hex, "shutdown")

    async def start_message(
        self, session_id: str, prompt: str, attachment_ids: list[str] | None = None, *,
        steerable: bool = False, wiki_mode: str | None = None, source: str = "human",
        delivery_id: str | None = None, work_id: str | None = None,
        question_session_id: str | None = None, question_id: str | None = None,
        request_id: str | None = None, trusted_request: str | None = None,
        knowledge_context: KnowledgeContext | None = None,
        client_request_id: str | None = None, recovery_of_client_id: str | None = None,
        schedule: ScheduleAdmission | None = None, return_parent: AdmittedRequest | None = None,
        expected_backend: str | None = None,
        before_submit: Callable[[], None] | None = None,
        handoff_source: ConversationHandoffSource | None = None,
        expected_wiki_registration: tuple[str, str] | None = None,
        build: BuildAdmission | None = None,
    ) -> SubmissionReceipt:
        self.input_database()
        session = self.sessions.get(session_id)
        if session is None:
            raise SessionAdmissionClosed(f"Session {session_id} not found")
        if self._admission_closed:
            identity = client_request_id or (source_submission_client_id(source, delivery_id) if delivery_id else request_id)
            payload: dict[str, Any] = {"content": prompt, "attachment_ids": list(attachment_ids or []), "wiki_mode": wiki_mode}
            if recovery_of_client_id:
                payload["recovery_of_client_id"] = recovery_of_client_id
            if handoff_source is not None:
                payload["handoff_source"] = handoff_source.model_dump()
            return await self._closed_admission_receipt(
                session, identity, payload, request_id=request_id, schedule=schedule,
            )
        from .client_submissions import _files

        if session.user_id is None:
            raise ValueError("The session has no attachment owner")
        files = await asyncio.to_thread(_files, session_id, list(attachment_ids or []), user_id=session.user_id)
        # File preparation can outlive the captured session. No request has
        # entered its owner yet, so retirement here is a confirmed refusal.
        if self.sessions.get(session_id) is not session:
            raise SessionAdmissionClosed(f"Session {session_id} is no longer live")
        queued = QueuedPrompt(
            prompt, list(attachment_ids or []), wiki_mode=wiki_mode, source=source,
            delivery_id=delivery_id, work_id=work_id, question_session_id=question_session_id,
            question_id=question_id, trusted_request=trusted_request, knowledge_context=knowledge_context,
            request_id=request_id or uuid.uuid4().hex,
            handoff_source=handoff_source,
            build_directory=build.directory if build is not None else None,
        )
        owner = self._session_owners.get(id(session)) or self._session_owner(session)
        if before_submit is not None:
            # Submit has no waiting path before its mailbox registration.
            before_submit()
        return await owner.call_runtime(Submit(queued, steerable, client_request_id, tuple(files), recovery_of_client_id,
                                              schedule, return_parent=return_parent, expected_backend=expected_backend,
                                              expected_wiki_registration=expected_wiki_registration, build=build))

    async def start_compact(
        self, session_id: str, *, client_request_id: str, expected_backend: str | None = None,
    ) -> SubmissionReceipt:
        self.input_database()
        session = self.sessions.get(session_id)
        if session is None:
            raise SessionAdmissionClosed(f"Session {session_id} not found")
        if self._admission_closed:
            return await self._closed_admission_receipt(session, client_request_id, {"kind": "compact"})
        owner = self._session_owners.get(id(session)) or self._session_owner(session)
        return await owner.call_runtime(Submit(CompactRequest(), client_id=client_request_id, expected_backend=expected_backend))

    async def source_receipt(self, source: str, delivery_id: str, *, session_id: str | None = None) -> tuple[str, SubmissionReceipt] | None:
        """Confirm the original acceptance even after its target or caller retires."""
        database = self.input_database()
        row = await database.get_source_submission(source, delivery_id, session_id=session_id)
        if row is None:
            return None
        session_id = row["session_id"]
        receipt = (observed_schedule_receipt(self, row) if source == "schedule"
                   else observed_input_receipt(row, self.sessions.get(session_id)))
        return session_id, receipt

    async def admit_return(
        self, target: ReturnTarget, *, prepare: Callable[[], Awaitable[ReturnBody | ReturnSkipped]],
        wait_for_lifecycle: bool = True, before_submit: Callable[[], None] | None = None,
    ) -> ReturnAdmission:
        """Own the complete receipt-first handoff; the source owns retry policy.

        Preparation is pure, may repeat across callers, and holds no mailbox,
        lifecycle lock or transaction. Wake-up and input COMMIT stay separate.
        """
        session = self.sessions.get(target.session_id)
        dispatch_changed = (session.ticket_return_change() if session is not None and target.owned is not None
                            and target.owned.return_binding.context.origin.session_id == target.session_id else None)
        agent_closed: asyncio.Event | None = None

        async def observe() -> SubmissionReceipt | ReturnUnconfirmed | None:
            try:
                existing = await self.source_receipt(target.source, target.delivery_id, session_id=target.session_id)
                return existing[1] if existing is not None and existing[1].accepted else None
            except (SessionOwnerUnavailable, SessionMailboxFull, TimeoutError, ConnectionError) as error:
                return ReturnUnconfirmed(error)

        async def reconcile(result: ReturnRefused | ReturnUnconfirmed) -> ReturnAdmission:
            observation = await observe()
            if isinstance(observation, ReturnUnconfirmed):
                # Keep the original uncertain handoff's cause when observation
                # fails too. No lookup failure permits a new submission.
                return result if isinstance(result, ReturnUnconfirmed) else observation
            if observation is None and isinstance(result, ReturnRefused) and result.retryable:
                return replace(result, shutdown=self._return_shutdown, dispatch_changed=dispatch_changed,
                               agent_closed=agent_closed)
            return observation or result

        def watch_agent(agent_id: str | None) -> None:
            nonlocal agent_closed
            if agent_id in self._closed_agents:
                raise SessionAdmissionClosed("Agent admission is closed")
            if agent_closed is None:
                agent_closed = self._agent_admissions.setdefault(agent_id, asyncio.Event())

        async def eligibility() -> ReturnRefused | None:
            try:
                if before_submit is not None:
                    before_submit()
                observation = await self._task_return_eligibility(
                    target.owned, session_id=target.session_id, work_id=target.work_id, on_agent_bound=watch_agent,
                )
                return observation if isinstance(observation, ReturnRefused) else None
            except (SessionAdmissionClosed, ApplicationDeleting) as error:
                return ReturnRefused("admission_closed", error)
            except (SessionAdmissionBusy, DatabaseBusy) as error:
                return ReturnRefused("busy", error)

        try:
            existing = await observe()
            if existing is not None:
                return existing
            refusal = await eligibility()
        except (SessionOwnerUnavailable, SessionMailboxFull, TimeoutError, ConnectionError) as error:
            return ReturnUnconfirmed(error)
        if refusal is not None:
            return await reconcile(refusal)

        try:
            body = await prepare()
        except DatabaseBusy as error:
            return await reconcile(ReturnRefused("busy", error))
        try:
            existing = await observe()
            if existing is not None:
                return existing
            if isinstance(body, ReturnSkipped):
                return ReturnRefused("source_withdrawn")
            refusal = await eligibility()
            if refusal is not None:
                return await reconcile(refusal)
            resolved = await self._restore_task_return(target.owned, session_id=target.session_id, work_id=target.work_id,
                                                      wait_for_lifecycle=wait_for_lifecycle)
            if resolved is None:
                return await reconcile(ReturnRefused("destination_unavailable"))
            # Restoration may wait for another lifecycle command. Revalidate
            # the captured binding before handing off to the original Owner.
            refusal = await eligibility()
            if refusal is not None:
                return await reconcile(refusal)
            destination, context = resolved

            def check_source() -> None:
                assert target.owned is not None
                watch_agent(destination.agent_id)
                self._require_task_return(target.owned, target.session_id, target.owned.return_binding.reference.user_id)
                if before_submit is not None:
                    before_submit()

            receipt = await self.start_message(
                target.session_id, body.prompt, source=target.source, delivery_id=target.delivery_id,
                work_id=target.work_id, knowledge_context=context, steerable=body.question_id is None,
                question_session_id=body.question_session_id, question_id=body.question_id,
                return_parent=target.owned.return_binding if target.owned else None,
                before_submit=check_source,
            )
            if receipt.accepted:
                return receipt
            result: ReturnRefused | ReturnUnconfirmed = ReturnRefused("admission_closed")
        except (SessionMailboxFull, QuotaExceeded) as error:
            result = ReturnRefused("capacity", error)
        except (SessionAdmissionBusy, DatabaseBusy) as error:
            result = ReturnRefused("busy", error)
        except (SessionAdmissionClosed, ApplicationDeleting) as error:
            result = ReturnRefused("admission_closed", error)
        except AgentConfigurationError as error:
            result = ReturnRefused("destination_unavailable", error)
        except (SessionOwnerUnavailable, TimeoutError, ConnectionError) as error:
            logger.warning("Return acknowledgment unavailable source=%s delivery=%s\n%s",
                           target.source, target.delivery_id, exception_diagnostic(error))
            result = ReturnUnconfirmed(error)
        return await reconcile(result)

    async def start_one_shot(self, schedule: dict[str, Any], prompt: str, context: KnowledgeContext, *,
                             registration_open: Callable[[], bool] | None = None) -> tuple[str, SubmissionReceipt]:
        """Use the original date delivery through rearming and target changes."""
        fire = ScheduleFire.once(schedule["id"], schedule["run_at"])
        return await self.start_schedule_fire(fire, schedule, prompt, context, registration_open=registration_open)

    async def start_schedule_fire(
        self, fire: ScheduleFire, schedule: dict[str, Any], prompt: str, context: KnowledgeContext, *,
        registration_open: Callable[[], bool] | None = None,
    ) -> tuple[str, SubmissionReceipt]:
        """Prepare the target; Owner commits it with the original input and schedule change."""
        from ..submission_models import SubmissionConflict

        async def original_receipt() -> tuple[str, SubmissionReceipt] | None:
            existing = await self.source_receipt("schedule", fire.delivery_id)
            if existing is not None and existing[1].request_id != fire.request_id and schedule["run_at"] is None:
                # A date delivery can also identify a consumed legacy one-shot.
                raise SubmissionConflict("This delivery belongs to another schedule request")
            return existing

        existing = await original_receipt()
        if existing is not None:
            return existing
        origin_id = schedule.get("origin_session_id")
        relationship = self._session_relationship(origin_id) if isinstance(origin_id, str) else None
        if relationship is not None and await relationship.wait_for_pending_changes():
            raise ScheduleOriginChanged("The schedule origin relationship settled; reread its binding")
        version = relationship.version if relationship is not None else None
        origin = self.sessions.get(origin_id) if isinstance(origin_id, str) else None

        def validate_origin() -> None:
            if (isinstance(origin_id, str) and relationship is not None
                    and (relationship.version != version or self.sessions.get(origin_id) is not origin)):
                raise ScheduleOriginChanged("The schedule origin relationship changed during admission")

        def validate_admission() -> None:
            if registration_open is not None and not registration_open():
                raise ScheduleChangedError("The schedule registration has been replaced or closed")
            validate_origin()
            if (self._admission_closed or schedule["agent_id"] in self._closed_agents
                    or origin is not None and (origin._admission_closed or self.session_deleting(origin.id))):
                raise ScheduleChangedError("The schedule's destination admission closed")
            require_lifetime()

        async def admit_temporary() -> tuple[str, SubmissionReceipt]:
            candidate = await self._create_session(schedule["agent_id"], origin="schedule", persist=False)
            owner = self._session_owner(candidate)
            try:
                request = QueuedPrompt(prompt, [], source="schedule", delivery_id=fire.delivery_id,
                                       request_id=fire.request_id, knowledge_context=context)
                receipt = await owner.call_runtime(Submit(request, schedule=admission))
                return candidate.id, receipt
            finally:
                if candidate.id not in self.sessions:
                    if owner.failed:
                        # The Agent operation still owns this possibly committed
                        # target. Keep it registered through the failed Owner's
                        # queue check, including retries after lock contention.
                        await self._join_session_owner_commands(candidate, timeout=None)
                    else:
                        await owner.close()

        try:
            if relationship is not None:
                # The binding may have changed before we captured the phase,
                # including when the old ID has since been restored.
                current = await self.input_database().get_schedule_definition(schedule["id"])
                validate_origin()
                if current is None:
                    raise ScheduleChangedError("Schedule disappeared before target preparation")
                if current["origin_session_id"] != origin_id:
                    raise ScheduleOriginChanged("The schedule was rebound before target preparation")
            # Capture the binding before preparing either destination. A deletion
            # can clear the stored selection while this command waits for SQLite.
            user_id = context.origin.user_id
            agent = await self.input_database().get_agent(schedule["agent_id"], user_id)
            if agent is None or agent["archived"] or agent["user_id"] != user_id:
                raise SessionAdmissionClosed("Schedule Agent unavailable")
            backend = origin.backend if origin else agent["backend"]
            credential_id = effective_settings(origin or {"backend": backend}, agent)["credential_id"]
            credential_use, require_lifetime = await self.prepare_schedule_credential(
                credential_id, backend=backend, user_id=user_id,
            )
            admission = ScheduleAdmission(fire, schedule, validate_admission, credential_id, credential_use)
            if origin is not None:
                receipt = await self.start_message(
                    origin.id, prompt, source="schedule", delivery_id=fire.delivery_id, request_id=fire.request_id,
                    knowledge_context=context, schedule=admission,
                )
                if not receipt.accepted:
                    validate_origin()
                return origin.id, receipt
            return await self._run_agent_operation(schedule["agent_id"], admit_temporary)
        except (AdmissionIntegrityError, AgentConfigurationError, ApplicationDeleting, CredentialBindingError,
                DatabaseBusy, PreviousWriterUnconfirmed, QuotaExceeded, SessionAdmissionBusy, SessionAdmissionClosed,
                SessionMailboxFull):
            # No input was accepted. A phase that began during preparation
            # can change the target and with it the reason for this refusal.
            validate_origin()
            raise
        except (ScheduleChangedError, SubmissionConflict):
            existing = await original_receipt()
            if existing is None:
                raise
            return existing

    async def wait_for_schedule_admission(self, delivery_id: str) -> None:
        """Join original submitted commands before treating an empty lookup as final."""
        while replies := schedule_admission_replies(self, delivery_id):
            await asyncio.gather(*(asyncio.shield(reply) for reply in replies), return_exceptions=True)
        self.input_database().health.require_healthy()

    async def await_session_execution(self, session_id: str, *, timeout: float | None = None) -> None:
        """Wait on captured execution/retirement resources, never a driver flag."""
        session = self.sessions.get(session_id)
        if session is None:
            return
        owner = self._session_owners.get(id(session))
        current = owner.runtime.current if owner is not None else None
        async def wait() -> None:
            if current is not None:
                await asyncio.shield(current.retired)
            await self._await_backend_retirement(session)
        if timeout is None:
            await wait()
        else:
            async with asyncio.timeout(timeout):
                await wait()

    def active_request_retirement(self, session_id: str, request_id: str) -> asyncio.Future[None] | None:
        """Return the original resource barrier while this exact request is still owned."""
        session = self.sessions.get(session_id)
        owner = self._session_owners.get(id(session)) if session is not None else None
        if owner is not None and request_id in owner.ended_input_ids:
            # All failed receipts, including queued ones, share the original
            # writer's cleanup. Archive joins this task before removing it.
            assert owner.resource_cleanup is not None
            return owner.resource_cleanup
        current = owner.runtime.current if owner is not None else None
        if current is not None and current.request.request_id == request_id:
            return current.retired
        return None

    def session_is_executing(self, session: Session) -> bool:
        owner = self._session_owners.get(id(session))
        return owner is not None and owner.runtime.busy




    async def resume_dispatch(self, session_id: str, *, resume_queue: bool = True) -> bool:
        session = self.sessions.get(session_id)
        return bool(session is not None and await self._session_owner(session).call_runtime(Resume(resume_queue)))

    def work_phase(self, session_id: str, work_id: str, request_ids: set[str]) -> WorkPhase | None:
        """Read only dispatch facts belonging to these admitted inputs."""
        session = self.sessions.get(session_id)
        if session is None or not request_ids:
            return None
        owner = self._session_owners.get(id(session))
        if owner is None or owner.failed:
            return None
        current = owner.runtime.current
        snapshot = session._dispatch_projection
        if snapshot is None:
            return None
        if (current and current.request.work_id == work_id
                and current.request.request_id == snapshot["active_request_id"]
                and (current.request.request_id in request_ids or any(
                    current.inline_dispatch_states.get(key) == "accepted" for key in request_ids))):
            # Retirement can still drain captured output in the stream phase.
            if (current.interrupted or current.settlement.outcome is not None
                    or current.phase == "stream" and current.retirement is not None
                    or current.finishing):
                return "finishing"
            if any(q.wait_mode != "optional" and q.answer_target != "none"
                   and q.work_id == work_id and q.request_id == current.request.request_id
                   and q.attempt_id == current.settlement.attempt_id for q in self.get_pending_questions(session_id)):
                return "waiting_answer"
            return "executing" if current.phase == "stream" else "starting"
        visible = {item["request_id"] for item in snapshot["items"]}
        for index, item in enumerate(session._pending_queue):
            if item.work_id != work_id or item.request_id not in request_ids or item.request_id not in visible:
                continue
            if snapshot["paused"] and not item.priority:
                return "queued_paused"
            if owner.runtime.busy or index != self._eligible_request(session):
                return "queued_busy"
            try:
                self._check_turn_quota(session)
            except QuotaExceeded:
                return "queued_quota"
            return "queued"
        return None

    def has_pending_or_active_work(self, session_id: str, work_id: str) -> bool:
        """Whether dispatch accepted this work before its caller stopped waiting."""
        session = self.sessions.get(session_id)
        if session is None:
            return False
        current = session._run.request
        return (current is not None and current.work_id == work_id) or any(
            request.work_id == work_id for request in (*session._pending_queue, *session._steer_queue)
        )

    def work_has_resources(self, work_id: str) -> bool:
        """Original work's queued, preparing, held or retiring resources.

        Absence is not a retirement proof. Callers also need their successful
        close_work receipt (or its durable domain-owned acknowledgment).
        """
        return any(owner.runtime.owns_work(work_id) for owner in tuple(self._session_owners.values()))

    def session_has_resources(self, session_id: str, request_ids: set[str] | None = None) -> bool:
        """Conservative legacy scope where no original work identity was saved."""
        session = self.sessions.get(session_id)
        if session is None:
            return False
        requests = (*session._pending_queue, *session._steer_queue,
                    *((session._run.request,) if session._run.request else ()))
        return (any(request_ids is None or request.request_id in request_ids for request in requests)
                or bool(session._run.retirements))

    async def close_work(self, work_id: str) -> WorkRetirement:
        from ..mcp_identity import close_work
        close_work(work_id)
        owners = tuple(owner for owner in self._session_owners.values() if owner.runtime.owns_work(work_id))
        references = await asyncio.gather(*(self._close_original_work(owner, work_id) for owner in owners))
        return WorkRetirement(tuple(resource for reference in references for resource in reference.resources))

    async def _close_original_work(self, owner: SessionOwner, work_id: str) -> WorkRetirement:
        retirement = await self._failed_owner_retirement(owner)
        if retirement is None:
            try:
                return await owner.call_runtime(CloseWork(work_id))
            except SessionOwnerUnavailable:
                retirement = await self._failed_owner_retirement(owner)
                if retirement is None:
                    raise
        return WorkRetirement((retirement,))

    async def finish_work_cancellation(self, affected: list[WorkRetirement]) -> None:
        await asyncio.gather(*(asyncio.shield(resource) for reference in affected for resource in reference.resources))

    async def retain_result_notice(self, session_id: str, delivery_id: str, content: str) -> bool:
        """Save one visible material-only notice without admitting new work."""
        session = self.sessions.get(session_id)
        if session is None:
            return False
        return await self._session_owner(session).call(RetainResultNotice(delivery_id, content))

    async def deliver_bg_result(self, rec: BgTaskRecord) -> ReturnAdmission:
        """Adapt original BG material; admission and retry have separate owners."""
        from ..bg_tasks import render_delivery_prompt
        from ..knowledge import decode_owned

        async def prepare() -> ReturnBody | ReturnSkipped:
            if rec.delivery_disposition is not None:
                return ReturnSkipped("The source has stopped new submission; observe its original receipt only")
            return ReturnBody(render_delivery_prompt(rec))

        owned = decode_owned(rec.knowledge_context)
        if owned is not None and rec._return_attempt_id is not None:
            owned = replace(owned, return_binding=replace(owned.return_binding, attempt_id=rec._return_attempt_id))
        result = await self.admit_return(
            ReturnTarget(rec.session_id, "bg", f"bg:{rec.id}", rec.work_id, owned),
            prepare=prepare, wait_for_lifecycle=False, before_submit=rec._return_retry.require_open,
        )
        if (isinstance(result, ReturnRefused) and result.reason in {"binding_unavailable", "admission_closed"}
                and rec.delivery_disposition is None):
            try:
                await self.retain_result_notice(
                    rec.session_id, f"bg:{rec.id}",
                    f"Background task {rec.id}: output retained in the task record. "
                    "The original request contract is missing, closed or could not be verified; no automatic continuation was started.",
                )
            except ServiceUnavailable:
                raise
            except Exception:
                logger.exception("Background task %s auxiliary delivery notice failed", rec.id)
        return result



    async def interrupt(self, session_id: str) -> bool:
        _monitor.record(_MonEvent(kind="turn_interrupt", session_id=session_id))
        session = self.sessions.get(session_id)
        if session is None:
            return False
        owner = self._session_owners.get(id(session)) or self._session_owner(session)
        return bool(await owner.call_runtime(Interrupt()))

    async def cancel_request(
        self, session_id: str, request_id: str, *, cause: Literal["user", "shutdown"] = "user",
        schedule_fire: ScheduleFire | None = None,
    ) -> bool:
        session = self.sessions.get(session_id)
        if session is None:
            return False
        owner = self._session_owners.get(id(session)) or self._session_owner(session)
        cancelled, original_retirement = await owner.call_runtime(CancelRequest(request_id, cause, schedule_fire=schedule_fire))
        if original_retirement is not None and not owner.publisher.in_callback():
            await asyncio.shield(original_retirement)
        return bool(cancelled)

    async def reset_session(self, session_id: str) -> None:
        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session {session_id} not found")
        owner = self._session_owners.get(id(session)) or self._session_owner(session)
        await owner.call_runtime(Reset())
        if not owner.publisher.in_callback():
            await self.await_session_execution(session_id)

    # ------------------------------------------------------------------ #
    # One CLI invocation: acquire a process, start it, retire it
    # ------------------------------------------------------------------ #






    @staticmethod
    def _turn_ended_cleanly(attempt: _Attempt) -> bool:
        """Whether the CLI process is worth keeping for the next turn.

        Only a turn that ended the way a turn is supposed to — a clean
        `result`, nothing tripped, nothing to retry. A watchdog timeout, an
        error or an interrupt all leave the CLI in a state we would rather not
        inherit, so those shut it down and the next turn spawns fresh.
        """
        return (
            attempt.backend.can_reuse
            and attempt.result is not None
            and not attempt.failed
            and attempt.timeout is None
        )


    # ------------------------------------------------------------------ #
    # One event off the stream
    # ------------------------------------------------------------------ #

    def _flush_attempt_delta(self, session: Session, attempt: _Attempt) -> dict[str, Any] | None:
        frame = self._flush_text_deltas(session.id, attempt.delta_buf, attempt.delta_metadata)
        if frame is not None:
            session._run.root_text.tag_delta(frame)
        return frame

    def _coalesce_delta(
        self, session: Session, attempt: _Attempt, event: HarnessEvent
    ) -> dict[str, Any] | None:
        """Buffer a token delta, emitting a frame at most every flush window."""
        flushed = None
        if attempt.delta_metadata != event.runtime_metadata:
            flushed = self._flush_attempt_delta(session, attempt)
            attempt.delta_metadata = event.runtime_metadata
        if event.content:
            if _is_acp_root_text(event):
                assert event.runtime_metadata is not None
                run = session._run
                run.root_text.open(event.runtime_metadata["request_id"], attempt.attempt_id)
                run.root_text.append(event.content, visible=run.question_attempt_id == attempt.attempt_id)
            attempt.delta_buf.append(event.content)
        if flushed is not None:
            return flushed
        now = time.monotonic()
        if now - attempt.delta_last_flush < _DELTA_FLUSH_SECONDS:
            return None
        attempt.delta_last_flush = now
        return self._flush_attempt_delta(session, attempt)

    async def _remember_resume_id(self, session: Session, resume_id: str | None) -> None:
        """Persist the engine-side conversation id this session resumes from."""
        get_harness(session.backend).validate_resume_id(resume_id)
        if resume_id is not None and session._run.request and session._run.request.source == "handoff":
            # An opening handoff records its native binding with input evidence.
            return
        if session.claude_session_id == resume_id:
            return
        owner = self._require_session_writer(session)
        if self.db:
            from dataclasses import replace

            from ..context_models import align_context
            from .context import read_session_context_target

            async with self._configuration_boundary(session):
                target = await read_session_context_target(self.db, replace(session, claude_session_id=resume_id))
                state = align_context(session.context_state, target) if target is not None else session.context_state
                await self.db.update_session_field(session.id, claude_session_id=resume_id,
                    context_state=state.model_dump_json() if state else None)
                if state != session.context_state:
                    session.context_state = state
                    if owner is not None:
                        owner.runtime.context_changed()
        session.claude_session_id = resume_id
        if owner is not None and (execution := owner.runtime.current) is not None and execution.input_history is not None:
            # An in-flight projection cannot overwrite this later Owner commit.
            execution.input_history_dirty = True

    async def _note_question_request(
        self, session: Session, question_id: str, tool_input: dict[str, Any] | None, *, attempt_id: str,
    ) -> PendingQuestion | None:
        """Track pending question state for reconnect re-render."""
        return await self._record_native_question(
            session, question_id, (tool_input or {}).get("questions") or [], attempt_id=attempt_id,
        )

    async def _handle_result_event(
        self, session: Session, attempt: _Attempt, event: HarnessEvent
    ) -> None:
        """The turn said it was done: record it and settle the session."""
        attempt.result = event
        _monitor.record(_MonEvent(
            kind="turn",
            session_id=session.id,
            agent_id=session.agent_id,
            backend=session.backend,
            duration_ms=event.duration_ms,
            ok=not event.is_error,
            detail={"cost": event.cost, "num_turns": event.num_turns,
                    "duration_scope": "attempt", "attempt_id": attempt.attempt_id,
                    "request_id": session._run.settlement.request_id if session._run.settlement else None},
        ))
        # Shut the steering window first: past this point the CLI is idle, and
        # a frame written now would start a fresh turn rather than steer this
        # one.
        session._steer_open = False
        # Update the resume id in case the CLI reissued a different one
        # mid-stream.
        if event.session_id:
            attempt.conversation_id = event.session_id
            await self._remember_resume_id(session, event.session_id)

    @staticmethod
    def _capture_failure(attempt: _Attempt, event: HarnessEvent) -> None:
        """Accept an owned error or failed root result, never a tool or stderr."""
        if attempt.native_interrupted:
            return
        if event.error_code:
            attempt.error_code = event.error_code
        if event.type == "error" and event.content:
            attempt.error_diagnostic += event.content + "\n"
        failure = event.failure
        if failure == "unclassified":
            detail = (event.error_details or {}).get("additionalDetails")
            # Legacy streams can emit the owned error separately and then an
            # empty failure marker. An explicit driver verdict always replaces it.
            if (attempt.failure != "unclassified" and not attempt.backend.profile.native_input_transport
                    and not event.content and not detail and not event.error_code):
                return
            failure = classify_failure(attempt.backend.profile,
                (event.content, detail if isinstance(detail, str) else None), code=event.error_code)
        attempt.failure = failure

    async def _handle_stream_event(
        self, session: Session, attempt: _Attempt, event: HarnessEvent
    ) -> list[dict[str, Any]]:
        """One harness event → the WS frames it produces, in order.

        The dispatch the whole loop reduces to. The event vocabulary is
        normalized and enumerated in `harness/events.py`, so this branches on a
        contract rather than on whatever a CLI happened to print.
        """
        if event.type == "model_measurement":
            # HarnessRun owns measurement delivery, including after business completion.
            return []
        if event.type == "native_completion":
            if event.answer_source is not None and event.answer_group is not None:
                attempt.retired_answer_scope = event
            expected = event.raw or {}
            if not expected:
                return []
            assert self.db is not None and session._run.settlement is not None
            assert event.runtime_metadata is not None
            rows = await self.db.load_committed_request_messages(session.id, session._run.settlement.request_id)
            references = set(attempt.answer_rows)
            missing = missing_recorded_final_outputs(attempt.backend.profile.backend, rows,
                references=references, attempt_id=attempt.attempt_id, root=event.runtime_metadata["native"], expected=expected)
            if missing:
                gap_detail = f"Completed final answers declared by the native summary were not saved with their original references: {missing}"
                attempt.backend.note_protocol_issue("native_final_missing", gap_detail)
                return [await self._recovery_frame(session, code="native_final_missing", phase="diagnostic",
                                                   message=gap_detail, source=(attempt.backend, event))]
            return []
        if event.type == "collection_error":
            # This reliable queue-external diagnostic never replaces the
            # provider's root terminal or grants credential invalidation.
            return [await self._recovery_frame(
                session, code=event.error_code or "native_collection_incomplete", phase="diagnostic",
                message=event.content or "Native records could not be collected", source=(attempt.backend, event),
            )]
        if (event.type == "subagent" and session._run.backend is not attempt.backend
                and not (event.runtime_metadata or {}).get("native") and not attempt.backend.captures_retirement_output):
            return []
        if event.type == "context_observation":
            await self._accept_context(session, attempt, event)
            return []
        if event.type == "config_options":
            # These observations characterize the current native execution.
            # Saving Octopus model overrides remains a configuration operation.
            return []
        if event.type == "command_observations_closed":
            closed_frames: list[dict[str, Any]] = []
            if event.content:
                for closure in attempt.acp_commands.close(event.content):
                    closed_frames.extend(await self._handle_stream_event(session, attempt, closure))
            return closed_frames
        from ..harness.tool_identity import ToolIdentityTracker
        tracker = getattr(attempt.backend, "_tool_identity_tracker", None)
        if tracker is None:
            tracker = ToolIdentityTracker()
            attempt.backend._tool_identity_tracker = tracker
        request_id = session._run.settlement.request_id if session._run.settlement else None
        tracker.normalize(event, request_id or "untracked", attempt.attempt_id)
        if not prepare_stream_observation(event, request_id, attempt.attempt_id):
            return []
        if event.type in {"text", "text_delta"} and event.answer_source is not None:
            assert session._run.settlement is not None
            purpose: Literal["final_answer", "progress"] | None = None
            if event.type == "text":
                purpose = "final_answer" if event.text_purpose == "root_final" else "progress"
            record = RuntimeRecord(version=1, source=event.answer_source, text_purpose=purpose)
            event.runtime_metadata = RuntimeMetadata(
                request_id=session._run.settlement.request_id, attempt_id=attempt.attempt_id, record=record,
            ).model_dump()
        if event.type == "text_delta":
            flushed = self._coalesce_delta(session, attempt, event)
            return [flushed] if flushed is not None else []

        frames: list[dict[str, Any]] = []
        # Anything else ends the current delta run: flush it first so the
        # partial text can never arrive after the completed block that
        # supersedes it.
        flushed = self._flush_attempt_delta(session, attempt)
        if flushed is not None:
            attempt.delta_last_flush = time.monotonic()
            frames.append(flushed)
        if unbound_answer_text(event, source_required=attempt.backend.profile.requires_native_answer_source):
            return frames

        # session_started arrives on the CLI's init event, before any tool
        # work. Persist the resume id immediately so the recovery path can use
        # it even if the bug suppresses `result`. Internal event — never
        # persisted or broadcast.
        if event.type == "session_started" and event.session_id:
            attempt.conversation_id = event.session_id
            await self._remember_resume_id(session, event.session_id)
            return frames

        # Publish App Server state to the cache with its committed row sequence.
        native_card = (event.subagent if event.type == "subagent" and event.subagent and event.subagent.card_id
                       and (event.runtime_metadata or {}).get("native") else None)
        if event.type == "subagent" and event.subagent is not None and native_card is None:
            self._record_subagent(session, event.subagent, host=attempt.backend.run_lease_id)

        if event.type == "tool_use":
            attempt.saw_tool_use = True

        # Persist whichever message shape this event maps to. The returned seq
        # goes onto the WS event so reconnecting clients can dedupe against
        # their snapshot.
        if event.type == "result":
            await self._handle_result_event(session, attempt, event)
            if event.is_error:
                self._capture_failure(attempt, event)
                if (event.runtime_metadata or {}).get("native") and (event.content or event.error_details):
                    frames.append(await self._recovery_frame(
                        session, code=event.error_code or "backend_diagnostic", phase="diagnostic",
                        message=event.content or "Backend notification", source=(attempt.backend, event),
                    ))
            return frames
        if event.type == "error":
            # Native notifications (including internal retries and children)
            # are diagnostics. Only the bound root terminal selects failure.
            if not (event.runtime_metadata or {}).get("native"):
                self._capture_failure(attempt, event)
            frames.append(await self._recovery_frame(
                session, code=event.error_code or "backend_diagnostic", phase="diagnostic",
                message=event.content or "Backend notification", source=(attempt.backend, event),
            ))
            return frames
        pending_question = None
        if event.type == "question_request" and event.tool_use_id:
            # Keep the native frame in this reader's ordered prefix until the
            # complete runtime stream moves to the publisher. Registration and
            # its deadline belong to the question owner already.
            pending_question = await self._note_question_request(
                session, event.tool_use_id, event.tool_input, attempt_id=attempt.attempt_id,
            )
        msg_content = self._event_to_message_content(event)
        msg_seq: int | None = None
        block = None
        if msg_content is not None:
            if event.type == "text" and event.text_purpose != "child":
                if _is_acp_root_text(event):
                    assert msg_content.runtime_metadata is not None
                    block = session._run.root_text.open(msg_content.runtime_metadata.request_id, attempt.attempt_id)
                    msg_content.tool_input = {**(msg_content.tool_input or {}), "root_block_seq": block.block_seq}
                msg_content.tool_input = {**(msg_content.tool_input or {}), "attempt_context": {
                    "request_id": session._run.settlement.request_id if session._run.settlement else "untracked",
                    "attempt_id": attempt.attempt_id,
                }}
            if pending_question is not None:
                msg_content.tool_input = {
                    **(msg_content.tool_input or {}),
                    "deadline": pending_question.deadline,
                    "request_id": pending_question.request_id,
                    "attempt_id": pending_question.attempt_id,
                    "work_id": pending_question.work_id,
                    "interaction_policy": pending_question.interaction_policy, "wait_mode": pending_question.wait_mode,
                }
            msg_seq = await self._persist_message(session, msg_content)
            if block is not None and msg_seq is not None:
                session._run.root_text.commit(block, msg_seq)
            if native_card is not None:
                self._record_subagent(session, replace(native_card, status_seq=msg_seq))
            if (msg_seq is not None and event.answer_group is not None
                    and msg_content.runtime_metadata and msg_content.runtime_metadata.record):
                attempt.answer_rows[msg_seq] = event.answer_group, msg_content.runtime_metadata
        # Translate into the WS message shape the front-end expects.
        ws_event = self._event_to_ws_message(session.id, event)
        work = event.observation_work.card_id if event.observation_work is not None else None
        if ws_event is not None and event.type == "thinking_delta":
            session._run.thinking_previews[work] = ThinkingPreview.model_validate(ws_event)
        if event.type == "thinking" and msg_seq is not None:
            preview = session._run.thinking_previews.get(work)
            if preview is not None and preview.runtime_metadata.attempt_id == attempt.attempt_id and (
                (event.tool_input or {}).get("thinking_block_id") == preview.tool_input.thinking_block_id
            ):
                session._run.thinking_previews.pop(work, None)
        if ws_event is not None and pending_question is not None:
            ws_event.update(
                deadline=pending_question.deadline,
                request_id=pending_question.request_id,
                attempt_id=pending_question.attempt_id,
                work_id=pending_question.work_id,
                interaction_policy=pending_question.interaction_policy, wait_mode=pending_question.wait_mode,
            )
        if ws_event is not None and msg_content is not None:
            if block is not None:
                ws_event["tool_input"] = msg_content.tool_input
            self._tag_persisted(ws_event, msg_seq, msg_content)
        elif msg_content is not None:
            ws_event = hidden_record_frame(session.id, msg_seq, msg_content)
        if ws_event is not None:
            frames.append(ws_event)
        if msg_content is not None and msg_seq is not None:
            for observation in attempt.acp_commands.committed(msg_content, msg_seq):
                frames.extend(await self._handle_stream_event(session, attempt, observation))
        return frames

    # ------------------------------------------------------------------ #
    # What a finished attempt means: stop, or run the CLI again
    # ------------------------------------------------------------------ #

    async def _timeout_decision(
        self, session: Session, turn: _Turn, attempt: _Attempt
    ) -> _Decision | None:
        """The logical deadline bounds preparation and continuation alike."""
        if attempt.timeout is None:
            return None
        reason, limit = attempt.timeout
        maximum = max(0, settings.turn_idle_max_retries)
        recovery = turn.settlement.recovery
        next_prompt = self._recovery_prompt(turn, attempt, idle=True)
        if (
            reason == "idle"
            and turn.settlement.interruption_cause is None
            and recovery["idle"] < maximum
            and next_prompt is not None
            and not turn.settlement.overall_expired_at(time.monotonic())
        ):
            return _Decision.again(next_prompt)
        return _Decision.stop(
            await self._surface_turn_timeout(
                session, reason=reason, limit=limit, backend=turn.harness.backend,
                retries=recovery["idle"], idle_policy_source=attempt.clock.policy.source,
            )
        )

    @staticmethod
    def _recovery_prompt(turn: _Turn, attempt: _Attempt, *, idle: bool = False) -> str | None:
        """No output is never evidence of no effect.

        A preparation refusal proves no input submission. Otherwise only a
        captured conversation and the adapter's continuation contract permit
        another input, with no exactly-once claim for external operations.
        """
        if (turn.operation == "compact" or turn.settlement.interruption_cause is not None
                or turn.settlement.overall_expired_at(time.monotonic())):
            return None
        # A late terminal can prove idle expiry without a watchdog cancellation.
        # Only a locally requested interruption can consume the idle retry budget.
        if attempt.native_interrupted and not (idle and attempt.clock.cancel_requested):
            return None
        native = attempt.backend.profile.native_input_transport
        if turn.harness.profile.retry_unwritten_transient_only and (attempt.backend.input_may_have_run
                or attempt.failure_code not in turn.harness.profile.transient_error_codes):
            return None
        if native and (attempt.preparation_failed or attempt.backend.native_terminal_status == "failed"):
            if attempt.failure != "transient":
                # Known nonrecoverable facts veto every recovery path, including
                # a preparation refusal whose close crossed the idle deadline.
                return None
        if not attempt.backend.input_may_have_run:
            return attempt.prompt
        if attempt.backend.retirement_state != "proven":
            return None
        if native:
            root = attempt.backend.observed_root
            if (root is None or root.attempt_id != attempt.attempt_id or root.thread_id != turn.continuation_id
                    or attempt.backend.native_terminal_status == "completed"
                    or attempt.backend.protocol_issues):
                return None
        if not (turn.harness.profile.can_continue and turn.continuation_id):
            return None
        prefix = "The previous attempt stopped after a period without backend activity. " if idle else ""
        return prefix + (
            "Continue the user's unfinished request from this conversation. "
            "Check existing files and tool outcomes before repeating operations: "
            "interrupted tools may already have changed things. Keep existing "
            "delegations and background jobs; do not duplicate them."
        )

    async def _auth_decision(
        self, session: Session, turn: _Turn, attempt: _Attempt
    ) -> _Decision | None:
        """Stop on attributed rejection; conditionally revoke adopted material.

        Only the original resolver evidence can match the current authorization.
        Obsolete or unproven adoption keeps the current login unchanged.
        """
        if attempt.failure != "auth":
            return None
        return _Decision.stop(
            await self._surface_auth_expiry(
                session, cred_id=turn.cred_id, backend=turn.harness.backend,
                use=attempt.credential.use if attempt.credential else None,
            )
        )

    async def _stale_session_decision(
        self, session: Session, turn: _Turn, attempt: _Attempt
    ) -> _Decision | None:
        """Lost history permits fresh preparation only before submission."""
        recovery = turn.settlement.recovery
        if not (
            session.claude_session_id
            and recovery["stale_session"] < 1
            and attempt.failure == "stale_session"
        ):
            return None
        if attempt.backend.input_may_have_run or turn.continuation_id is not None:
            return _Decision.stop({
                "code": "recovery_unproven",
                "message": "Native conversation history is unavailable. The request may have changed external state; "
                           "automatic replay was stopped. Inspect existing effects before continuing.",
            })
        recovery["stale_session"] += 1
        logger.warning(
            "Session %s: resume id is gone from the engine; "
            "clearing it and starting a fresh conversation",
            session.id,
        )
        await self._remember_resume_id(session, None)
        # The product retains the transcript. Both lost-history recovery and
        # fork replay use only the segment following its last ticket handoff.
        replayed = 0
        omitted = 0
        recovery_prompt = attempt.prompt
        if self.db:
            from .handoff import recheck_replay_scope

            history = [
                MessageContent(**m) for m in await self.db.load_messages(session.id)
            ]
            history = await recheck_replay_scope(self.db, history, user_id=session.user_id)
            recovery_prompt, replayed, omitted = fork_helpers.build_lost_history_replay(attempt.prompt, history)
        return _Decision.again(
            recovery_prompt,
            await self._surface_stale_session(
                session,
                backend=turn.harness.backend,
                replayed=replayed,
                omitted=omitted,
            ),
        )

    async def _transient_decision(
        self, session: Session, turn: _Turn, attempt: _Attempt
    ) -> _Decision | None:
        """Transient classification supplies a budget, never replay permission."""
        if attempt.failure != "transient":
            return None
        recovery = turn.settlement.recovery
        next_prompt = self._recovery_prompt(turn, attempt)
        can_retry = recovery["transient"] < self._MAX_TRANSIENT_RETRIES and next_prompt is not None
        if not can_retry:
            return _Decision.stop(
                await self._surface_transient_exhausted(
                    session,
                    backend=turn.harness.backend,
                    attempts=recovery["transient"],
                )
            )

        recovery["transient"] += 1
        delay = self._TRANSIENT_RETRY_BASE_DELAY * (2 ** (recovery["transient"] - 1))
        logger.warning(
            "Session %s: transient backend error; retrying in "
            "%.1fs (attempt %d/%d, resume=%s)",
            session.id,
            delay,
            recovery["transient"],
            self._MAX_TRANSIENT_RETRIES,
            bool(turn.continuation_id),
        )
        assert next_prompt is not None
        return _Decision.again(
            next_prompt,
            await self._surface_transient_retry(
                session,
                attempt=recovery["transient"],
                max_attempts=self._MAX_TRANSIENT_RETRIES,
                delay=delay,
            ),
            delay=delay,
        )

    async def _premature_exit_decision(
        self, session: Session, turn: _Turn, attempt: _Attempt
    ) -> _Decision:
        """Whether to respawn after the CLI's premature-exit bug.

        The signature is: the CLI exited without a `result` event AFTER
        emitting a `tool_use`. Anything else — a clean turn, an immediate crash
        with no tool use, a turn we've already retried once — is left alone.
        This is the last word on an attempt, so it always decides.
        """
        if attempt.result is not None:
            return _Decision.stop()
        if not turn.harness.premature_exit_recovery:
            # Codex opts out of this Claude-specific premature-exit workaround;
            # its other recovery still follows the common evidence contract.
            return _Decision.stop()
        recovery = turn.settlement.recovery
        if recovery["premature_exit"] >= self._MAX_RECOVERY_ATTEMPTS:
            logger.warning(
                "Session %s: CLI premature-exit retry budget exhausted; "
                "giving up on this turn", session.id
            )
            return _Decision.stop()
        if not attempt.saw_tool_use:
            return _Decision.stop()
        next_prompt = self._recovery_prompt(turn, attempt)
        if not attempt.backend.input_may_have_run or next_prompt is None:
            return _Decision.stop()

        recovery["premature_exit"] += 1
        logger.warning(
            "Session %s: detected CLI premature-exit after tool_use; "
            "continuing the original conversation (attempt %d/%d)",
            session.id, recovery["premature_exit"], self._MAX_RECOVERY_ATTEMPTS,
        )
        marker_event = await self._recovery_frame(
            session, code="premature_exit", message="(auto-resumed after CLI exited mid-turn)",
            attempt=recovery["premature_exit"], maximum=self._MAX_RECOVERY_ATTEMPTS,
        )
        return _Decision.again(next_prompt, marker_event)

    @staticmethod
    def _preparation_stop(attempt: _Attempt) -> _Decision:
        message = attempt.failure_message if attempt.backend.profile.report_preparation_detail else None
        return _Decision.stop({"code": "preparation_failed", **({"message": safe_diagnostic(message)} if message else {})})

    async def _after_attempt(
        self, session: Session, turn: _Turn, attempt: _Attempt
    ) -> _Decision:
        """Settle hard stops before selecting any recovery budget."""
        # Credential rejection is a separate effect even if protocol ownership
        # failure must determine the outcome of the original request.
        # An interruption can carry a diagnostic. Keep it out of provider
        # recovery while preserving recording checks and local deadlines.
        provider_failed = attempt.failed and not attempt.native_interrupted
        auth = await self._auth_decision(session, turn, attempt) if provider_failed else None
        issues = attempt.backend.protocol_issues
        if issues.get("fatal_protocol_error"):
            collection = getattr(attempt.backend, "collection_error", None)
            detail = attempt.backend.format_diagnostic((collection.content,)) if collection and collection.content else None
            return _Decision.stop({"code": "protocol_failed", "message":
                ("The model turn completed, but required protocol records could not be validated."
                 if attempt.result is not None and not attempt.result.is_error else
                 "Backend protocol ownership could not be established; execution stopped.")
                + (f" {detail}" if detail else "")})
        if auth is not None:
            return auth
        if provider_failed and attempt.failure == "refused":
            return self._preparation_stop(attempt) if attempt.preparation_failed else _Decision.stop()
        if session.fork_needs_replay and attempt.backend.input_may_have_run:
            # A pending projection cannot undo a deadline sealed before Stop.
            # The interruption also rules out an idle retry.
            if turn.settlement.interruption_cause == "user" and session._pending_input_history is not None:
                timeout = await self._timeout_decision(session, turn, attempt)
                if timeout is not None:
                    return timeout
            return _Decision.stop({"code": "replay_installation_unknown", "message":
                "History replay installation is unknown; inspect this original input and existing effects "
                "before continuing. Automatic recovery was stopped."})
        if turn.operation == "compact":
            # Maintenance observes deadlines but never sends a chat continuation.
            return await self._timeout_decision(session, turn, attempt) or _Decision.stop({"code": "compact_unconfirmed"}
                if attempt.backend.compact_result.unconfirmed else {})

        from .mcp_questions import resolved_input_gap
        if issues and (attempt.failed or attempt.timeout is not None or attempt.backend.profile.native_input_transport):
            if not turn.settlement.protocol_issues and resolved_input_gap(attempt):
                return _Decision.stop({"code": "input_cancelled_recording_gap"})
            return _Decision.stop({"code": "protocol_incomplete"})

        decision = await self._timeout_decision(session, turn, attempt)
        if decision is not None:
            return decision
        if (not provider_failed or turn.settlement.interruption_cause is not None
                or turn.settlement.overall_expired_at(time.monotonic())):
            return _Decision.stop()
        if not turn.harness.profile.retry_unwritten_transient_only:
            decision = await self._stale_session_decision(session, turn, attempt)
            if decision is not None:
                return decision
        decision = await self._transient_decision(session, turn, attempt)
        if decision is not None:
            return decision
        if attempt.preparation_failed:
            return self._preparation_stop(attempt)
        return await self._premature_exit_decision(session, turn, attempt)

    async def _load_agent(self, session: Session) -> dict[str, Any] | None:
        """Fetch the session's owning agent row (or None for legacy/no-DB)."""
        if self.db is None or not session.agent_id:
            return None
        return await self.db.get_agent(session.agent_id, session.user_id)

    async def _load_connectors(
        self, agent: dict[str, Any] | None
    ) -> list[tuple[Any, Any]]:
        """The agent's enabled connectors as (ConnectorBase, installation)
        tuples — loaded fresh each turn (same live-reference contract as the
        agent itself). Kinds no longer registered are skipped."""
        if self.db is None or agent is None:
            return []
        from ..connectors.base import ConnectorInstallation
        from ..connectors.custom import resolve_connector

        rows = await self.db.get_enabled_connectors_for_agent(agent["id"])
        out: list[tuple[Any, Any]] = []
        for row in rows:
            connector = await resolve_connector(self.db, row["kind"])
            if connector is not None:
                out.append((connector, ConnectorInstallation.from_row(row)))
        return out

    def _make_run(
        self,
        session: Session,
        agent: dict[str, Any] | None = None,
        connectors: list[tuple[Any, Any]] | None = None,
    ) -> HarnessRun:
        """Build the per-turn run for a session via its harness. Single seam
        the run loop calls (and tests monkeypatch); dispatches on
        `session.backend` through the registry — no kind branching here."""
        run = get_harness(session.backend).create_run(
            self._run_config(session, agent, connectors)
        )
        return run

    async def _handle_idle_event(
        self, session_id: str, event: HarnessEvent, *, backend: HarnessRun | None = None,
        request_id: str | None = None, attempt_id: str | None = None,
        run_lease_id: str | None = None, work_id: str | None = None,
    ) -> None:
        session = self.sessions.get(session_id)
        if session is None or backend is None:
            return
        owner = self._session_owners.get(id(session))
        if owner is None or owner.failed:
            return
        context = event.runtime_metadata or {}
        await owner.call_runtime(IdleEvent(
            backend, event, context.get("request_id") or request_id,
            context.get("attempt_id") or attempt_id,
            run_lease_id or getattr(backend, "run_lease_id", None), work_id or getattr(backend, "work_id", None),
        ))



    def _run_config(
        self,
        session: Session,
        agent: dict[str, Any] | None = None,
        connectors: list[tuple[Any, Any]] | None = None,
    ) -> RunConfig:
        """Build the per-turn RunConfig from the (freshly-loaded) agent. The
        agent supplies the system prompt, model, built-in MCP set, and tool
        allow/deny policy (agent-refactor.md §5.2). The harness this is handed
        to (`get_harness(session.backend).create_run(config)`) renders it the
        way its profile dictates — no backend-kind branching here."""
        system_prompt: str | None = None
        mcp_servers: list[str] | None = None
        tool_allow: list[str] | None = None
        tool_deny: list[str] | None = None
        if agent:
            system_prompt = agent.get("system_prompt") or None
            servers = agent.get("mcp_servers")
            mcp_servers = list(servers) if servers is not None else None
            tool_allow = _split_tool_list(agent.get("tool_allow"))
            tool_deny = _split_tool_list(agent.get("tool_deny"))
        # `/model` — a per-session override, applied after the agent's so it
        # wins. Both unset means the backend picks, which is the default.
        effective, sources = settings_with_sources(session, agent)

        # Managed preparation provisions the Agent's canonical memory directory
        # outside the Owner. The profile controls how that path reaches the
        # runtime (docs/implemented/memory.md).
        memory_dir: str | None = None
        if session.agent_id:
            from .. import agent_memory

            memory_dir = str(
                agent_memory.agent_memory_dir(session.agent_id, session.user_id)
            )

        # Fork first-turn note (session-rewind.md §5.6.4): present while
        # the fork's ephemeral fork_metadata is set (i.e. before its first
        # result clears it). Delivered as trusted turn context rather than
        # stable controller rules. The replay block lives in the user channel.
        fork_note: str | None = None
        if session.fork_metadata:
            try:
                fork_note = json.loads(session.fork_metadata).get("first_turn_note")
            except (json.JSONDecodeError, AttributeError):
                fork_note = None

        subagents = (agent or {}).get("subagents") or []
        if not isinstance(subagents, list):
            subagents = []

        from ..knowledge import render

        knowledge_instructions = render(session._run.knowledge_context, original=False)

        database, user_id = self.db, session.user_id
        credential_id, backend = effective["credential_id"], session.backend
        profile = get_harness(backend).profile
        binds_directory = profile.binds_working_directory

        async def authorize_spawn() -> None:
            assert database is not None, "Execution requires its admitted input database"
            try:
                await database.require_run_authority(user_id, credential_id, backend)
            except ValueError as error:
                if profile.capture_execution_binding is None:
                    raise
                raise HarnessPreparationError.pre_send(
                    "The account or selected credential no longer authorizes this input.", "configuration_changed",
                ) from error
            current = self.sessions.get(session.id, session)
            if not binds_directory:
                require_rewind_worktree(session.working_dir, current.rewind_binding)

        async def discover_native_defaults(
            working_dir: str, directory: os.stat_result, require_live: ModelAdmission, timeout: float,
        ) -> NativeModelEvidence | None:
            assert database is not None
            catalog = await model_settings_for(
                database, backend, credential_id, user_id, working_dir=working_dir,
                model="", native_defaults_only=True,
                expected_cwd=directory, require_live=require_live, timeout=timeout,
            )
            return catalog.native_evidence

        return RunConfig(
            session_id=session.id,
            credential_id=credential_id,
            user_id=session.user_id,
            wiki_task_id=session._run.wiki_task_id,
            wiki_mode=session._run.wiki_mode,
            question_target=session.question_target,
            work_id=session._run.work_id,
            system_prompt=system_prompt,
            turn_instructions=knowledge_instructions,
            model=effective["model"],
            reasoning_effort=effective["reasoning_effort"],
            service_tier=effective["service_tier"],
            setting_sources=sources,
            mcp_servers=mcp_servers,
            tool_allow=tool_allow,
            tool_deny=tool_deny,
            connectors=connectors or [],
            memory_dir=memory_dir,
            fork_note=fork_note,
            subagents=subagents,
            authorize_spawn=authorize_spawn,
            discover_native_defaults=discover_native_defaults,
        )
