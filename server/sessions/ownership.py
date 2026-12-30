"""Install the original Session owner and supervise its actual lifetime."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from functools import partial
from math import isfinite

from .. import monitor
from ..config import settings
from ..db.base import DatabaseAdmissionExpired, DatabaseBusy
from ..diagnostics import exception_diagnostic
from ..fork_git import git_executions_pending
from ..service_health import ServiceHealth
from .base import _BACKEND_RETIRE_TIMEOUT, Session, SessionManagerBase, logger
from .owner import SessionOwner, SessionOwnerUnavailable
from .owner_runtime import EndedOwnerInputs, ReleaseArchive, ReserveFork


def _agy_fatal_diagnostic(event: monitor.Event) -> tuple[str, str]:
    details = {"session_id": event.session_id, "error_code": event.error_code, **(event.detail or {})}
    record = {}
    # Bound the encoded values separately so a provider error cannot crowd
    # the original identities and retirement evidence out of the datagram.
    for key in (
        "session_id", "request_id", "attempt_id", "error_code", "end_reason", "native_stop_reason",
        "resource_state", "owner_failed", "idle_policy_source", "idle_limit_ms", "idle_warning_ms",
        "overall_limit_ms", "idle_suspended", "timeout_limit_seconds", "last_activity_scope",
        "last_activity_age_ms", "observations_intact", "activity_coverage_limited",
        "acp_session_observed", "acp_child_observation_enabled",
        "cancel_requested", "terminal_recording", "recording_integrity",
    ):
        if key not in details:
            continue
        value = details[key]
        if (isinstance(value, str) and len(value) > 62
                or isinstance(value, int) and value.bit_length() > 190
                or isinstance(value, float) and not isfinite(value)
                or value is not None and not isinstance(value, (str, int, float))):
            value = "oversized"
        record[key] = value if len(json.dumps(value)) <= 64 else "oversized"
    return "OCTOPUS_AGY_ATTEMPT", json.dumps(record, separators=(",", ":"))


@dataclass(frozen=True)
class DispatchHealth:
    active: int
    waiting: int
    paused: int
    unconfirmed: int


class OwnershipMixin(SessionManagerBase):
    def dispatch_health(self) -> DispatchHealth:
        """One synchronous view. Never acquire an Owner or copy message summaries."""
        active = waiting = paused = unconfirmed = 0
        for session in self.sessions.values():
            owner = self._session_owners.get(id(session))
            if owner is not None and owner.failed:
                # The last published ID outlives the original resources.
                execution = owner.runtime.current
                if execution is not None and execution.request.operation == "message":
                    retired = execution.retired
                    if not retired.done() and (owner.resource_cleanup is None or not owner.resource_cleanup.done()):
                        active += 1
                    elif not retired.done() or retired.cancelled() or retired.exception() is not None:
                        unconfirmed += 1
                continue
            snapshot = session._dispatch_projection
            if snapshot is None:
                continue
            current = snapshot["active_request_id"]
            if current and snapshot["active_operation"] == "message":
                active += 1
            if session._admission_closed:
                continue
            blocked = False
            for item in snapshot["items"]:
                if (item["request_id"] == current or item["operation"] != "message"
                        or item.get("reason_code") == "managed_return_inline"):
                    continue
                if snapshot["paused"] and not item["priority"]:
                    blocked = True
                else:
                    waiting += 1
            paused += blocked
        return DispatchHealth(active, waiting, paused, unconfirmed)

    def has_unretired_writer(self, session_id: str) -> bool:
        """Observe the original Owner and any resources retained during takeover."""
        live = self.sessions.get(session_id)
        if self.session_deleting(session_id) or (live is not None and (
                live._run.request is not None or live._run.backend is not None or live._run.retirements
                or live._forking or live._archive_reservation is not None)):
            return True
        return any(
            owner.session.id == session_id and (
                owner.runtime.busy or owner.resource_cleanup is not None and not owner.resource_cleanup.done()
            )
            for owner in self._session_owners.values()
        )

    def drain_blockers(self) -> tuple[str, ...]:
        """Derive current responsibilities without creating or waking owners."""
        blockers = [f"session {owner.session.id}: {reason}"
                    for owner in self._session_owners.values() for reason in owner.drain_blockers()]
        if any(not task.done() for task in self._owned_tasks):
            blockers.append("owned operation")
        if git_executions_pending():
            blockers.append("Git execution")
        if self._agent_lifecycle_lock.locked() or any(self._agent_operations.values()) or self._agent_lifecycle_tasks:
            blockers.append("agent lifecycle")
        if self.db is None or self.db.configuration_lock.locked():
            blockers.append("configuration")
        if any(not task.done() for task in self._credential_refreshes.values()):
            blockers.append("credential refresh")
        for session in self.sessions.values():
            if id(session) not in self._session_owners and (
                session._pending_queue or session._steer_queue or session._forking
                or session._archive_reservation is not None or session._run.retirements
            ):
                blockers.append(f"session {session.id}: retained lifecycle")
        return tuple(blockers)

    def session_owner_failed(self, session_id: str) -> bool:
        """Independent returns retain the original failure across explicit restoration."""
        return any(
            original.session.id == session_id and original.failed
            for original in self._session_owners.values()
        )



    def _session_owner(self, session: Session) -> SessionOwner:
        if session._archive_reservation is not None:
            raise SessionOwnerUnavailable("Session archive is in progress; retry this delivery later")
        owner = self._session_owners.get(id(session))
        if owner is not None:
            if owner.session is not session:
                raise SessionOwnerUnavailable("The original Session owner has not finished cleanup")
            owner.require_available()
            return owner
        owner = SessionOwner(self, session)
        self._session_owners[id(session)] = owner
        owner.task.add_done_callback(lambda task: self._owner_ended(owner, task))
        return owner

    def _require_session_writer(self, session: Session) -> SessionOwner | None:
        """Capture the existing writer without applying new-work admission."""
        owner = self._session_owners.get(id(session))
        if owner is not None and owner.session is not session:
            raise SessionOwnerUnavailable("The original Session owner has not finished cleanup")
        if owner is not None and owner.failed:
            raise SessionOwnerUnavailable("Session owner failed; retained input requires review")
        if owner is not None and asyncio.current_task() is not owner.task:
            raise RuntimeError("Only the original Session owner may change live runtime state")
        return owner

    def _owner_ended(self, owner: SessionOwner, task: asyncio.Task[None]) -> None:
        if not owner.failed:
            if self._session_owners.get(id(owner.session)) is owner:
                self._session_owners.pop(id(owner.session))
            return
        session = owner.session
        session._admission_closed = True
        session._dispatch_paused = True
        session._steer_open = False
        session._run.idle_warning = None
        session._run.root_text.retire()
        if self.sessions.get(session.id) is session:
            projection = owner.manager._dispatch_event(session, observation="owner_failed")
            owner.publisher.offer_dispatch_observation(projection, session.user_id)
        error = SessionOwnerUnavailable("Session owner failed; retained input requires review")
        ended_inputs = owner.runtime.end_completions()
        owner.ended_input_ids = ended_inputs.request_ids
        for question in session._questions.values():
            if question.state == "pending":
                question.state = "closed"
            question.ready.set()
            if question.timer is not None:
                question.timer.cancel()
        cause: BaseException = error if task.cancelled() else task.exception() or error
        diagnostic_backend = next((
            resource.backend for resource in session._run.retirements.values()
            if resource.task.done() and not resource.task.cancelled() and resource.task.exception() is cause
        ), None)
        execution = owner.runtime.current
        if diagnostic_backend is not None:
            detail = diagnostic_backend.format_exception(cause)
        elif execution is not None:
            detail = execution.format_exception(cause)
        elif session._run.backend is not None:
            detail = session._run.backend.format_exception(cause)
        else:
            detail = exception_diagnostic(cause, secrets=(settings.auth_token,))
        logger.error("Session owner failed session=%s error=%s\n%s", session.id, type(cause).__name__, detail)
        owner.resource_cleanup = asyncio.create_task(self._retire_failed_owner(owner), name=f"owner-resources-{session.id}")
        self._own_task(owner.resource_cleanup)
        owner.state_cleanup = asyncio.create_task(self._settle_failed_owner_state(owner, ended_inputs),
                                                  name=f"owner-state-{session.id}")
        owner.cleanup = asyncio.create_task(self._cleanup_failed_owner(owner), name=f"owner-cleanup-{session.id}")
        self._own_task(owner.cleanup)

    def _session_removed(self, session: Session) -> None:
        owner = self._session_owners.get(id(session))
        if owner is not None:
            owner.seal()
            # A failed writer keeps its execution for diagnosis. Removing
            # the live session releases its slot without another _finish.
            if owner.runtime.busy:
                owner.manager._wake_turn_waiters(session)

    def _forget_deleted_owners(self, session_id: str) -> None:
        """Permanent deletion ends the need for archived writer and return proofs."""
        def release(owner: SessionOwner) -> None:
            key = id(owner.session)
            if self._session_owners.get(key) is owner and owner.failed and not owner.drain_blockers():
                del self._session_owners[key]

        def after_handoff(owner: SessionOwner, _task: asyncio.Task[None]) -> None:
            # A subscriber may have initiated this deletion. Never join it here.
            if owner.cleanup is not None and not owner.cleanup.done():
                owner.cleanup.add_done_callback(lambda _: release(owner))
            else:
                release(owner)

        for owner in tuple(self._session_owners.values()):
            if owner.session.id != session_id:
                continue
            if owner.cleanup is None:
                # Registered after _owner_ended, including a failure while sealing.
                owner.task.add_done_callback(partial(after_handoff, owner))
            else:
                after_handoff(owner, owner.task)

    async def _join_session_owner_commands(self, session: Session, *, timeout: float | None = _BACKEND_RETIRE_TIMEOUT) -> None:
        owner = self._session_owners.get(id(session))
        if owner is not None:
            async with asyncio.timeout(timeout):
                if owner.failed:
                    await self._join_failed_owner_state(owner)
                else:
                    try:
                        await owner.wait_commands()
                    except SessionOwnerUnavailable:
                        if not owner.failed:
                            raise
                        await self._join_failed_owner_state(owner)

    async def _join_failed_owner_state(self, owner: SessionOwner) -> None:
        await self._failed_owner_retirement(owner)
        assert owner.state_cleanup is not None
        await asyncio.shield(owner.state_cleanup)

    async def _failed_owner_retirement(self, owner: SessionOwner) -> asyncio.Task[None] | None:
        if not owner.failed:
            return None
        # Include the original task's callback handoff. No successor writer
        # or publisher join is needed to confirm these original resources.
        await owner.wait_failure_handoff()
        if owner.resource_cleanup is None:
            raise RuntimeError("Original Session resource cleanup has not been registered")
        return owner.resource_cleanup

    async def _retire_failed_owner(self, owner: SessionOwner) -> None:
        failure = None
        try:
            async with asyncio.timeout(_BACKEND_RETIRE_TIMEOUT):
                await owner.runtime.cleanup()
        except BaseException as error:
            failure = error
        if failure is None:
            app_mgr = self._application_manager
            if app_mgr is not None:
                app_mgr.cancel_write_waiter_for_session(owner.session.id)
                execution = owner.runtime.current
                if execution is not None and execution.app_write_holder is not None:
                    holder = execution.app_write_holder
                    execution.app_write_holder = None
                    try:
                        await app_mgr.release_write_holder(holder)
                    except Exception:
                        logger.exception("Failed releasing app write lease for failed owner session=%s", owner.session.id)
            if (event := owner.runtime.failed_attempt_event()) is not None:
                monitor.record(event)
            return
        health = self.db.health if self.db else ServiceHealth()
        diagnostic = None
        try:
            if (event := owner.runtime.failed_attempt_event()) is not None:
                diagnostic = _agy_fatal_diagnostic(event)
        finally:
            if diagnostic is None:
                health.fail(failure)
            else:
                health.fail(failure, diagnostic=diagnostic)

    async def _release_session_reservation(
        self, owner: SessionOwner, command: ReleaseArchive | ReserveFork,
    ) -> None:
        """Release the original lifecycle claim across writer handoff."""
        try:
            if not owner.failed:
                await owner.call_runtime(command)
                return
        except SessionOwnerUnavailable:
            if not owner.failed:
                raise
        await self._failed_owner_retirement(owner)
        session = owner.session
        if isinstance(command, ReleaseArchive):
            if session._archive_reservation is command.reservation:
                session._archive_reservation = None
        else:
            assert not command.reserve
            session._forking = False
            session._fork_history_source = None
        # Failure admission stays closed; releasing the original claim does
        # not create a writer or discard any unconfirmed resource.

    async def _settle_failed_owner_state(self, owner: SessionOwner, ended_inputs: EndedOwnerInputs) -> None:
        """Publish the confirmed state before lifecycle can remove this session."""
        assert owner.resource_cleanup is not None
        session = owner.session
        recover_terminal = False
        try:
            try:
                await owner.runtime.confirm_ended_terminal(ended_inputs)
            except (DatabaseBusy, DatabaseAdmissionExpired):
                recover_terminal = True
            finally:
                await asyncio.shield(owner.resource_cleanup)
            requeued = await owner.runtime.recover_ended_steer_requeue(ended_inputs)
            try:
                if recover_terminal:
                    await owner.runtime.confirm_ended_terminal(ended_inputs, lock_timeout=5.0)
                settled = await owner.runtime.settle_ended_inputs(ended_inputs, requeued)
            except (DatabaseBusy, DatabaseAdmissionExpired):
                owner.runtime.finish_terminal_observation(ended_inputs)
                settled = False
                logger.warning("Original input settlement remains unconfirmed after lock contention session=%s", session.id)
            while True:
                try:
                    reconciled = await owner.runtime.reconcile_ended_queue(ended_inputs, requeued)
                    break
                except (DatabaseBusy, DatabaseAdmissionExpired):
                    # Neither refusal ran domain SQL. Keep the same
                    # takeover responsible for both the read and its revision.
                    logger.warning("Original queue is awaiting storage session=%s", session.id)
                    await asyncio.sleep(.1)
            if (settled or reconciled) and self.sessions.get(session.id) is session:
                owner.publisher.seal_with_final(owner.manager._dispatch_event(session), session.user_id)
        finally:
            owner.runtime.finish_unconfirmed_ended_requests(ended_inputs)

    async def _cleanup_failed_owner(self, owner: SessionOwner) -> None:
        # A subscriber can be waiting for archive or deletion. The lifecycle
        # joins the original committed facts, leaving subscriber I/O here.
        assert owner.state_cleanup is not None
        try:
            await asyncio.shield(owner.state_cleanup)
            archive = owner.runtime._auto_archive_operation
            if archive is not None:
                try:
                    await asyncio.shield(archive.operation)
                except Exception as error:
                    # The caller and original owner retain the refusal. It
                    # carries no outstanding write for shutdown to confirm.
                    if error is not archive.refusal or owner.task.cancelled() or owner.task.exception() is not error:
                        raise
        finally:
            await owner.publisher.close()

    async def close_session_owners(self, deadline: float | None = None) -> None:
        """Join original publishers after other producers have drained."""
        if any(owner.publisher.in_callback() for owner in self._session_owners.values()):
            raise RuntimeError("Owner publication drain must run outside its subscribers")
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + _BACKEND_RETIRE_TIMEOUT
        async with asyncio.timeout_at(deadline):
            await self.join_mcp_question_calls()
            while True:
                owners = tuple(self._session_owners.values())
                for owner in owners:
                    if owner.failed:
                        await owner.join_failed_cleanup()
                if (tuple(self._session_owners.values()) != owners
                        or any(owner.failed and (owner.cleanup is None or not owner.cleanup.done())
                               for owner in owners)):
                    continue
                live = tuple(owner for owner in owners if not owner.failed)
                if all(owner.idle for owner in live):
                    # No callback remains which can derive another command.
                    # Seal all owners in this event-loop turn, then join them.
                    for owner in live:
                        owner.seal()
                    await asyncio.gather(*(owner.close() for owner in live))
                    return
                waiting = await asyncio.gather(
                    *(owner.wait_idle() for owner in live), return_exceptions=True,
                )
                for result in waiting:
                    if isinstance(result, BaseException) and not isinstance(result, SessionOwnerUnavailable):
                        raise result
                # An owner may fail while these waits are in flight. Re-enter
                # the same loop to join its original callback and cleanup.
